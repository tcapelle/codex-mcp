# codex-mcp (`astra-executor` Antigravity Plugin)

Global Antigravity plugin and hardened zero-dependency Python MCP stdio bridge that pairs **Gemini 4** (planning, orchestration, code review) with **OpenAI Astra** (`gpt-6.2-astra`) as a delegated code executor via the local OpenAI Codex CLI (`codex exec --json` / `codex exec resume --json`).

> OpenAI removed `codex mcp-server` from newer Codex CLI releases in favor of `codex app-server` (a non-MCP protocol). This repository provides a small, auditable, stdlib-only MCP bridge with strict security guardrails.

## Installation (Antigravity Global Plugin)

1. Ensure [uv](https://docs.astral.sh/uv/) and OpenAI Codex CLI (`codex`) are installed on your `PATH` (e.g. `~/.local/bin`) and Codex is authenticated (`codex login`).
2. Clone into Antigravity's global plugins directory:
   ```bash
   git clone https://github.com/tcapelle/codex-mcp.git ~/.gemini/config/plugins/astra-executor
   ```
3. Antigravity automatically discovers the plugin (`astra-executor`) and launches the MCP server via `/bin/sh ${PLUGIN_ROOT}/server/run.sh ${PLUGIN_ROOT}` (which adds `~/.local/bin` and Homebrew to `PATH` and `exec`s `uv run --quiet --frozen`). On first use, approve `astra_execute` once from a main chat session (select **Always allow** if desired) so background `astra-executor` subagents can run without permission-prompt timeouts.

## Components

- **MCP Server (`server/astra_mcp_server.py`)**: Zero-dependency Python 3 stdio MCP server (protocol `2025-06-18` default, plus `2024-11-05`) exposing:
  - `astra_execute` / `astra_reply`: Synchronous Astra turns streaming live MCP `notifications/progress` and returning both Markdown (`content`) and typed JSON (`structuredContent`) with reasoning highlights, command logs (including failed stdout/stderr tails), file changes, and `git diff --stat`.
  - `astra_start` / `astra_status` / `astra_cancel`: Non-blocking background execution for long tasks (>150s) with incremental event polling (`since_seq`, `wait_seconds`) and instant process-group cancellation.
  - `open_astra_monitor`: Opens the persistent **Astra Monitor** dashboard in Antigravity's side pane (`aux_pane`) or sidebar (`global`).
  - `astra_health`: Verifies `codex` binary executability, `--version` exit status, active runs, and guardrails.
- **Interactive MCP App UI (`ui/astra_app.html`, source in `ui/src/app.ts`)**: Self-contained `@modelcontextprotocol/ext-apps` HTML resource (`ui://astra-executor/app.html`) that replaces raw JSON tool blobs with a live-updating Astra activity timeline, token/cache meter, collapsible command output, clickable file chips (opening directly in Antigravity's side pane), and a Cancel button.
- **Custom Subagent (`agents/astra-executor.md`)**: Delegate-only background subagent (`subagent: true`, `mainAgent: false`, `model: flash`, `inheritMcp: true`) for parallel or isolated (`Workspace: "share"` / `"branch"`) execution.
- **Skill (`skills/astra-orchestration/SKILL.md`)**: Teaches Gemini 4 the 4-phase Plan → Delegate → Review → Integrate workflow with simplicity and anti-test-spiral review checks.

## Security & Reliability Guardrails

- **Session-to-policy binding**: `astra_reply` rejects unknown/foreign session IDs and explicitly passes the session's bound `-C`, `-s`, and `--add-dir` flags before `resume`.
- **Fail-closed sandbox & approvals**: Only `read-only` and `workspace-write` sandboxes are allowed (`danger-full-access` is rejected) with `-c approval_policy="never"`.
- **Filesystem-identity path validation**: Compares directories and ancestors by `(st_dev, st_ino)` (safe on case-insensitive macOS APFS and symlinks), rejects `/`, `$HOME`, sensitive directories (`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.codex`, `~/.gemini/config`, `/etc`, `/System`, `/Library`), and rejects broad writable ancestors containing them (while permitting Antigravity worktrees under `~/.gemini/antigravity/worktrees`).
- **Process lifecycle & bounded resources**: Launches Codex in its own process group (`start_new_session=True`), handles MCP `notifications/cancelled`, terminates process groups on cancel/timeout/EOF, caps concurrency (`ASTRA_MAX_CONCURRENT_RUNS=4`) and streamed stdout/stderr bytes, and requires a terminal `turn.completed` JSONL event before reporting `SUCCESS`.
- **Environment allowlist & recursion guard**: Passes only allowlisted environment variables to Codex, plus a secondary `ASTRA_MCP_ACTIVE=1` recursion check.

## Environment Variables (`mcp_config.json`)

| Variable | Default | Description |
| --- | --- | --- |
| `ASTRA_DEFAULT_MODEL` | `gpt-6.2-astra` | Default model slug when callers omit `model`. |
| `CODEX_BIN` | auto-discovered | Explicit path to `codex` binary (otherwise resolved from `PATH` and standard bin dirs). |
| `ASTRA_ALLOWED_ROOTS` | *(unset)* | Optional colon-separated list of absolute root directories permitted for `cwd` and `additional_dirs`. |
| `ASTRA_DEFAULT_TIMEOUT` | `150` | Default per-call timeout in seconds (fits under Antigravity's 180s MCP timeout). |
| `ASTRA_MAX_TIMEOUT` | `900` | Maximum caller-requested `timeout_seconds`. |
| `ASTRA_MAX_CONCURRENT_RUNS` | `4` | Maximum concurrent Codex subprocesses. |
| `ASTRA_IGNORE_USER_CONFIG` | `0` | Set to `1` to pass `--ignore-user-config` to Codex for stricter isolation. |

## Development & Tests

Managed with [`uv`](https://docs.astral.sh/uv/) via `pyproject.toml` and `uv.lock`:

```bash
uv run python -m unittest discover -s tests -v
```
