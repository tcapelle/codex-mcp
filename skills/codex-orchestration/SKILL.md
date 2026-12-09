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
- **Gemini owns all exploration**: Read the relevant files, trace call sites, and understand constraints, conventions, and existing tests *before* delegating. Never hand Codex a vague brief that forces it to search or explore the repository.
- Split the task into tight, concrete execution units (typically 1–4 files per turn, with non-overlapping file ownership when running in parallel) so each unit finishes comfortably inside the 150s timeout.
- Write a self-contained **Execution Brief** for each unit containing:
  - **Objective**: Exact behavior or fix required.
  - **Context & Files**: Exact paths to read/modify, relevant symbol names / line ranges / signatures you already found, and what NOT to touch.
  - **Constraints**: Coding style, API contracts, edge cases. Tell Codex to work directly from the provided files (no broad repo searches), stop and report back after at most 2 failed fix attempts on a blocker, keep the implementation simple, avoid overly defensive boilerplate for internal invariants, and avoid bloated/speculative test suites.
  - **Targeted Verification**: Fast, narrow test/lint commands covering only the changed code (e.g. a single test file or case). Save full-repo test suites for Phase 4.

### Phase 2: Delegate to Codex
- Send the Execution Brief to `codex-executor` (or directly via `codex_execute`).
- Use `sandbox: "workspace-write"` for edits/tests, or `sandbox: "read-only"` for audits/second-opinion reviews.
- Right-size `model` & `reasoning_effort`: the server defaults to `gpt-6.2-astra` at `high` (best for non-trivial logic, architecture, and hard debugging). For straightforward mechanical edits or quick `codex_reply` review/test-fix loops, pass `reasoning_effort: "medium"` and/or `model: "gpt-6.2-sol"` so Codex does not over-verify and burn the 150s timeout budget.
- Keep every call scoped to finish well under `150s`; split larger tasks across sequential `codex_reply` turns or parallel `codex-executor` subagents instead of raising timeouts.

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
- If a run hits the `150s` execution timeout, check the returned activity log: usually Codex spent time exploring unspecified files or running a slow full-repo test suite. If edits are nearly done, resume once via `codex_reply` with the returned `session_id` (and `reasoning_effort: "medium"`); otherwise tighten the brief with exact file/symbol context and split into smaller steps.
