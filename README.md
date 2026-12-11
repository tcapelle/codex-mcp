# codex-mcp (`codex-executor` Antigravity Plugin)

Global Antigravity plugin and hardened zero-dependency Python MCP stdio bridge that pairs **Gemini** (planning, orchestration, code review) with the local **OpenAI Codex CLI** (`codex exec --json` / `codex exec resume --json`) as a delegated code executor — model-agnostic so you can switch Codex models anytime.

> OpenAI removed `codex mcp-server` from newer Codex CLI releases in favor of `codex app-server` (a non-MCP protocol). This repository provides a small, auditable, stdlib-only MCP bridge with strict security guardrails.

## Installation (Antigravity Global Plugin)

1. Ensure [uv](https://docs.astral.sh/uv/) and OpenAI Codex CLI (`codex`) are installed on your `PATH` (e.g. `~/.local/bin`) and Codex is authenticated (`codex login`).
2. Clone into Antigravity's global plugins directory:
   ```bash
   git clone https://github.com/tcapelle/codex-mcp.git ~/.gemini/config/plugins/codex-executor
   ```
3. Antigravity automatically discovers the plugin (`codex-executor`) and launches the MCP server via `/bin/sh ${PLUGIN_ROOT}/server/run.sh ${PLUGIN_ROOT}` (which adds `~/.local/bin` and Homebrew to `PATH` and `exec`s `uv run --quiet --frozen`). On first use, approve `codex_execute` once from a main chat session (select **Always allow** if desired) so background `codex-executor` subagents can run without permission-prompt timeouts.

## Components

- **MCP Server (`server/codex_mcp_server.py` + `server/codex_bridge/`)**: Zero-dependency Python 3 stdio MCP server (protocol `2025-06-18` default, plus `2024-11-05`), split into four small modules (`config.py`, `events.py`, `runner.py`, `mcp_server.py`) exposing:
  - `codex_execute` / `codex_reply`: Synchronous Codex turns streaming live MCP `notifications/progress` and returning both Markdown (`content`) and typed JSON (`structuredContent`) with reasoning highlights, command logs (including failed stdout/stderr tails), file changes, and `git diff --stat`.
  - `open_codex_monitor`: Opens the persistent **Codex Monitor** dashboard in Antigravity's side pane (`aux_pane`) or sidebar (`global`).
  - `codex_health`: Verifies `codex` binary executability, `--version` exit status, active runs, and guardrails.
  - UI-only internal tools (`codex_app_snapshot`, `codex_app_cancel`) backing live polling and the Cancel button in the MCP App UI.
- **Interactive MCP App UI (`ui/codex_app.html`, source in `ui/src/app.ts`)**: Self-contained `@modelcontextprotocol/ext-apps` HTML resource (`ui://codex-executor/app.html`) that replaces raw JSON tool blobs with a live-updating Codex activity timeline, token/cache meter, collapsible command output, clickable file chips (opening directly in Antigravity's side pane), and a Cancel button.
- **Custom Subagent (`agents/codex-executor.md`)**: Delegate-only background subagent (`subagent: true`, `mainAgent: false`, `model: flash`, `inheritMcp: true`) for parallel or isolated (`Workspace: "share"` / `"branch"`) execution.
- **Skill (`skills/codex-orchestration/SKILL.md`)**: Teaches Gemini the 4-phase Plan → Delegate → Review → Integrate workflow with simplicity and anti-test-spiral review checks.

## Security & Reliability Guardrails

- **Session-to-policy binding**: `codex_reply` rejects unknown/foreign session IDs and explicitly passes the session's bound `-C`, `-s`, and `--add-dir` flags before `resume`.
- **Fail-closed sandbox, read-only tripwire & approvals**: Only `read-only` and `workspace-write` sandboxes are allowed (`danger-full-access` is rejected) with `-c approval_policy="never"`. `read-only` runs snapshot `git status --short` before and after execution and fail if the working tree changed.
- **Filesystem-identity path validation**: Compares directories and ancestors by `(st_dev, st_ino)` (safe on case-insensitive macOS APFS and symlinks), rejects `/`, `$HOME`, sensitive directories (`~/.ssh`, `~/.gnupg`, `~/.aws`, `~/.codex`, `~/.gemini`, `/etc`, `/System`, `/Library`), and rejects broad writable ancestors containing them (while permitting Antigravity worktrees under `~/.gemini/antigravity/worktrees`).
- **Process lifecycle & bounded resources**: Launches Codex in its own process group (`start_new_session=True`), handles MCP `notifications/cancelled`, enforces both wall-clock (`CODEX_DEFAULT_TIMEOUT=150`) and idle-stall (`CODEX_IDLE_TIMEOUT=120`) timeouts, terminates process groups on cancel/timeout/EOF, caps concurrency (`CODEX_MAX_CONCURRENT_RUNS=8`) and streamed stdout/stderr bytes, and requires a terminal `turn.completed` JSONL event before reporting `SUCCESS`.
- **Subscription-first auth & environment allowlist**: Defaults to `CODEX_AUTH_MODE=subscription`, stripping `OPENAI_API_KEY`, `CODEX_API_KEY`, and `OPENAI_BASE_URL` and passing `-c model_provider="openai"` so shell API keys cannot silently bill your API card (set `CODEX_AUTH_MODE=api-key` to opt into API billing). Passes only allowlisted environment variables to Codex, plus a secondary `CODEX_MCP_ACTIVE=1` recursion check.

## Environment Variables (`mcp_config.json`)

| Variable | Default | Description |
| --- | --- | --- |
| `CODEX_DEFAULT_MODEL` | `gpt-6.3-astra` | Default model slug when callers omit `model`. |
| `CODEX_DEFAULT_REASONING_EFFORT` | `high` | Default reasoning effort (`low`, `medium`, `high`, `xhigh`) when callers omit `reasoning_effort`. |
| `CODEX_AUTH_MODE` | `subscription` | `subscription` (strips `OPENAI_API_KEY`/`CODEX_API_KEY`/`OPENAI_BASE_URL` and forces `model_provider="openai"`) or `api-key`. |
| `CODEX_BIN` | auto-discovered | Explicit path to `codex` binary (otherwise resolved from `PATH` and standard bin dirs). |
| `CODEX_ALLOWED_ROOTS` | *(unset)* | Optional colon-separated list of absolute root directories permitted for `cwd` and `additional_dirs`. |
| `CODEX_DEFAULT_TIMEOUT` | `150` | Default per-call timeout in seconds (fits under Antigravity's 180s MCP timeout). |
| `CODEX_MAX_TIMEOUT` | `900` | Maximum caller-requested `timeout_seconds`. |
| `CODEX_IDLE_TIMEOUT` | `120` | Idle stall timeout in seconds with zero stdout/stderr output (`0` disables). |
| `CODEX_MAX_CONCURRENT_RUNS` | `8` | Maximum concurrent Codex subprocesses. |
| `CODEX_IGNORE_USER_CONFIG` | `0` | Set to `1` to pass `--ignore-user-config` to Codex for stricter isolation. |

## Development & Tests

Managed with [`uv`](https://docs.astral.sh/uv/) via `pyproject.toml` and `uv.lock`:

```bash
uv run python -m unittest discover -s tests -v
```
