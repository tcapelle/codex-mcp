---
name: codex-orchestration
description: >-
  Workflow for using Gemini as planner and orchestrator while delegating
  implementation and coding execution to OpenAI Codex CLI via the codex-executor
  subagent or codex-executor_codex MCP tools. Activate when the user wants
  Gemini to plan/review and Codex to execute.
---

# Gemini (Orchestrator) + OpenAI Codex (Executor) Workflow

Use **Gemini** for codebase exploration, architectural planning, task decomposition, diff review, and final synthesis. Delegate concrete code execution, multi-file edits, debugging, and test iteration to **OpenAI Codex CLI** (using Codex's configured model, `CODEX_DEFAULT_MODEL`, or an explicit per-call `model` override).

## Choosing the Delegation Mode

Pick the cleanest mechanism for the task:

1. **Background / parallel subagents (`invoke_subagent`) — Preferred for multi-step or parallel work**
   - Invoke `TypeName: "codex-executor"`, giving each subagent a distinct `Role` and a self-contained brief.
   - Use `Workspace: "inherit"` for sequential changes in the current workspace.
   - Use `Workspace: "share"` (or `"branch"`) when fanning out multiple `codex-executor` subagents in parallel so they edit isolated working copies without clobbering each other.
   - Continue an existing subagent's Codex session with `send_message` instead of launching a new subagent.
   - *First-time approval tip*: If `codex_execute` has not been approved in Antigravity yet, call it once directly from the main chat so the MCP permission prompt appears in the main UI (where the user can choose **Always allow**), avoiding hidden approval timeouts in background subagents.
2. **Direct MCP calls (`codex_execute` / `codex_reply`) — Lowest latency for tight single-threaded loops**
   - Call `codex_execute(prompt=..., cwd=<abs-workspace-path>, sandbox="workspace-write")` directly from Gemini (omit `model` unless overriding).
   - Send review feedback or failing test output back on the same thread with `codex_reply(session_id=..., prompt=...)`.
   - Every run renders an interactive **Codex Run Card** inline in Antigravity, and you can open the persistent **Codex Monitor** side-pane tab via `open_codex_monitor`.
3. **Programmatic fan-out (`run_workflow`) — Large multi-module pipelines**
   - Use `agent(..., type_name="codex-executor", workspace="share")` inside `parallel(...)` or `pipeline(...)` when fanning out across many files or modules.

## 4-Phase Orchestration Loop

### Phase 1: Explore & Plan (Gemini)
- Read the relevant files and understand constraints, conventions, and existing tests.
- Split the task into concrete, independent execution units with non-overlapping file ownership when running in parallel.
- Write a crisp **Execution Brief** for each unit containing:
  - **Objective**: What exact behavior or fix is required.
  - **Scope & Files**: Exact paths to read/modify and what NOT to touch.
  - **Constraints**: Coding style, API contracts, edge cases. Explicitly tell Codex to keep the implementation simple, avoid overly defensive boilerplate for internal invariants, and avoid bloated/speculative test suites.
  - **Verification**: Exact test/build/lint commands Codex must run and pass.

### Phase 2: Delegate to Codex
- Send the Execution Brief to `codex-executor` (or directly via `codex_execute`).
- Use `sandbox: "workspace-write"` for edits/tests, or `sandbox: "read-only"` for audits/second-opinion reviews.
- Pass `reasoning_effort: "high"` (or `"xhigh"`) for complex architecture or hard debugging tasks.
- Keep individual execution steps scoped so they finish comfortably within the bridge's timeout (default `150s` to fit under Antigravity's `180s` MCP call timeout); split large tasks across `codex_reply` turns if needed.

### Phase 3: Review & Verify (Gemini)
- Inspect the resulting diff (`git diff` / `read_file`) and verify acceptance criteria independently.
- **Enforce simplicity and signal-to-noise** on every diff before accepting:
  - **Simple over clever**: Reject premature abstractions, extra indirection, unused hooks/options, or sprawling diffs that touch code outside the brief.
  - **Not overly defensive**: Validate at real external boundaries, not internal call sites. Flag and remove redundant `try/except`, impossible-state guards, silent fallbacks that hide bugs, or repetitive type/null checks for already-typed internal code.
  - **No test creation spirals**: Keep tests targeted to the actual behavior change and real regression risks. Push back on redundant permutations, mock-heavy tautologies, testing framework/stdlib internals, or endless "add one more test" follow-up turns. Once the behavior is verified and existing tests pass, stop iterating.
- If real bugs remain—or if the diff needs trimming for over-engineering or test bloat—send one focused review note back to the **same** Codex session (`send_message` to the subagent or `codex_reply` with its `session_id`) so Codex fixes it with full prior context.

### Phase 4: Integrate & Summarize (Gemini)
- If parallel subagents used `share`/`branch` workspaces, integrate their changes cleanly and run a final verification pass.
- Report the plan, Codex's changes, verification results, and any open follow-ups concisely to the user.

## Troubleshooting

- Run `codex_health` to confirm the local `codex` binary is executable and reports its version.
- If `codex_execute` fails with an auth error, ask the user to run `codex login` in their terminal.
- If a background `codex-executor` subagent times out on an MCP permission prompt, invoke `codex_execute` once directly from the main chat so the user can approve it.
