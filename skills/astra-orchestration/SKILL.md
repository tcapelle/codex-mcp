---
name: astra-orchestration
description: >-
  Workflow for using Gemini 4 as planner and orchestrator while delegating
  implementation and coding execution to OpenAI Astra via the astra-executor
  subagent or astra-executor_astra-executor-codex MCP tools. Activate when the
  user wants Gemini 4 to plan/review and Astra to execute.
---

# Gemini 4 (Orchestrator) + OpenAI Astra (Executor) Workflow

Use **Gemini 4** for codebase exploration, architectural planning, task decomposition, diff review, and final synthesis. Delegate concrete code execution, multi-file edits, debugging, and test iteration to **OpenAI Astra** (configured via `ASTRA_DEFAULT_MODEL`, defaulting to `gpt-6.2-astra`).

## Choosing the Delegation Mode

Pick the cleanest mechanism for the task:

1. **Background / parallel subagents (`invoke_subagent`) — Preferred for multi-step or parallel work**
   - Invoke `TypeName: "astra-executor"`, giving each subagent a distinct `Role` and a self-contained brief.
   - Use `Workspace: "inherit"` for sequential changes in the current workspace.
   - Use `Workspace: "share"` (or `"branch"`) when fanning out multiple `astra-executor` subagents in parallel so they edit isolated working copies without clobbering each other.
   - Continue an existing subagent's Astra session with `send_message` instead of launching a new subagent.
   - *First-time approval tip*: If `astra_execute` has not been approved in Antigravity yet, call it once directly from the main chat so the MCP permission prompt appears in the main UI (where the user can choose **Always allow**), avoiding hidden approval timeouts in background subagents.
2. **Direct MCP calls (`astra_execute` / `astra_reply`) — Lowest latency for tight single-threaded loops**
   - Call `astra_execute(prompt=..., cwd=<abs-workspace-path>, sandbox="workspace-write")` directly from Gemini 4 (omit `model` to use `ASTRA_DEFAULT_MODEL` unless overriding).
   - Send review feedback or failing test output back on the same thread with `astra_reply(session_id=..., prompt=...)`.
   - For long-running tasks (>150s) or when you want to inspect incremental progress mid-flight, use `astra_start` → `astra_status(run_id=..., wait_seconds=20, since_seq=...)` (and `astra_cancel` if Astra goes off track).
   - Every run renders an interactive **Astra Run Card** inline in Antigravity, and you can open the persistent **Astra Monitor** side-pane tab via `open_astra_monitor`.
3. **Programmatic fan-out (`run_workflow`) — Large multi-module pipelines**
   - Use `agent(..., type_name="astra-executor", workspace="share")` inside `parallel(...)` or `pipeline(...)` when fanning out across many files or modules.

## 4-Phase Orchestration Loop

### Phase 1: Explore & Plan (Gemini 4)
- Read the relevant files and understand constraints, conventions, and existing tests.
- Split the task into concrete, independent execution units with non-overlapping file ownership when running in parallel.
- Write a crisp **Execution Brief** for each unit containing:
  - **Objective**: What exact behavior or fix is required.
  - **Scope & Files**: Exact paths to read/modify and what NOT to touch.
  - **Constraints**: Coding style, API contracts, edge cases. Explicitly tell Astra to keep the implementation simple, avoid overly defensive boilerplate for internal invariants, and avoid bloated/speculative test suites.
  - **Verification**: Exact test/build/lint commands Astra must run and pass.

### Phase 2: Delegate to OpenAI Astra
- Send the Execution Brief to `astra-executor` (or directly via `astra_execute`).
- Use `sandbox: "workspace-write"` for edits/tests, or `sandbox: "read-only"` for audits/second-opinion reviews.
- Pass `reasoning_effort: "high"` (or `"xhigh"`) for complex architecture or hard debugging tasks.
- Keep individual execution steps scoped so they finish comfortably within the bridge's timeout (default `150s` to fit under Antigravity's `180s` MCP call timeout); split large tasks across `astra_reply` turns if needed.

### Phase 3: Review & Verify (Gemini 4)
- Inspect the resulting diff (`git diff` / `read_file`) and verify acceptance criteria independently.
- **Enforce simplicity and signal-to-noise** on every diff before accepting:
  - **Simple over clever**: Reject premature abstractions, extra indirection, unused hooks/options, or sprawling diffs that touch code outside the brief.
  - **Not overly defensive**: Validate at real external boundaries, not internal call sites. Flag and remove redundant `try/except`, impossible-state guards, silent fallbacks that hide bugs, or repetitive type/null checks for already-typed internal code.
  - **No test creation spirals**: Keep tests targeted to the actual behavior change and real regression risks. Push back on redundant permutations, mock-heavy tautologies, testing framework/stdlib internals, or endless "add one more test" follow-up turns. Once the behavior is verified and existing tests pass, stop iterating.
- If real bugs remain—or if the diff needs trimming for over-engineering or test bloat—send one focused review note back to the **same** Astra session (`send_message` to the subagent or `astra_reply` with its `session_id`) so Astra fixes it with full prior context.

### Phase 4: Integrate & Summarize (Gemini 4)
- If parallel subagents used `share`/`branch` workspaces, integrate their changes cleanly and run a final verification pass.
- Report the plan, Astra's changes, verification results, and any open follow-ups concisely to the user.

## Troubleshooting

- Run `astra_health` to confirm the local `codex` binary is executable and reports its version.
- If `astra_execute` fails with an auth error, ask the user to run `codex login` in their terminal.
- If a background `astra-executor` subagent times out on an MCP permission prompt, invoke `astra_execute` once directly from the main chat so the user can approve it.
