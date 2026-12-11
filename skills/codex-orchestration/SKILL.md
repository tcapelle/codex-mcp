---
name: codex-orchestration
description: >-
  Workflow for using Gemini as planner and orchestrator while delegating
  implementation and coding execution to OpenAI Codex CLI via the codex-executor
  subagent or codex-executor_codex MCP tools. Activate when the user wants
  Gemini to plan/review and Codex to execute.
---

# Gemini (Orchestrator) + Codex (Executor)

**Gemini** owns exploration, planning, diff review, and integration. **Codex** executes tight, surgical briefs.

## Delegation Modes
- **Direct (`codex_execute` / `codex_reply`)**: Lowest latency for single-threaded loops.
- **Subagents (`invoke_subagent`, `TypeName: "codex-executor"`)**: Preferred for parallel or background units (`Workspace: "share"` for parallel edits so worktrees don't collide; `send_message` to continue an existing subagent's session). If `codex_execute` hasn't been approved yet, call it once directly from the main chat first.

## Workflow

1. **Explore & Plan (Gemini)**
   - Read the relevant files, trace call sites, and understand conventions *before* delegating — never hand Codex an open-ended discovery brief.
   - Split work into tight units (1–4 files, <150s each) with non-overlapping file ownership when parallelized.
   - Give each unit a self-contained brief:
     - **Objective**: Exact behavior or fix required.
     - **Context & Files**: Exact paths, relevant symbols/line ranges/signatures, and what not to touch.
     - **Targeted Verification**: Narrow test/lint command covering only the changed code (run full suites in step 4).

2. **Delegate (Codex)**
   - Default sandbox is `workspace-write` (use `read-only` for audits/reviews).
   - Server defaults to `gpt-6.3-astra` at `high` effort. Pass `reasoning_effort: "medium"` and/or `model: "gpt-6.2-sol"` for mechanical edits or quick `codex_reply` review fixes to avoid over-verifying inside the 150s timeout.

3. **Review & Verify (Gemini)**
   - Inspect `git diff` and enforce high signal-to-noise before accepting:
     - **Simple over clever**: Reject extra indirection, premature abstractions, or out-of-scope edits.
     - **Not overly defensive**: Validate at external boundaries only — cut redundant `try/except`, impossible-state guards, and silent fallbacks.
     - **No test spirals**: Keep tests focused on real behavior and regression risks; stop once verified.
   - Send **one** focused follow-up on the same thread (`codex_reply` or `send_message`) if fixes or trimming are needed.

4. **Integrate & Summarize (Gemini)**
   - Merge any `share` worktree changes, run final verification, and report concisely. On a 150s timeout, either send one short `codex_reply` (`reasoning_effort: "medium"`) if nearly done or split into smaller briefs. Run `codex_health` if auth or CLI errors occur.
