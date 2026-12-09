"""Codex JSONL event accumulator, thread-safe RunState, and Markdown formatting."""

from collections import deque
from dataclasses import dataclass, field
import json
import subprocess
import threading
import time
from typing import Any, Callable

from .config import (
    MAX_COMMANDS_RETAINED,
    MAX_FILE_CHANGES_RETAINED,
    MAX_NON_JSON_RETAINED,
    MAX_REASONING_RETAINED,
    MAX_STDOUT_BYTES,
    MAX_TIMELINE_RETAINED,
    UUID_RE,
)


class StreamEventAccumulator:
    """Incrementally parses LF-delimited Codex JSONL output with bounded memory."""

    def __init__(self, on_event: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._on_event = on_event
        self.seq = 0
        self.session_id: str | None = None
        self.turn_started = False
        self.turn_completed = False
        self.turn_failed = False
        self.final_message = ""
        self.intermediate_messages: deque[str] = deque(maxlen=15)
        self.message_count = 0
        self.reasoning: deque[str] = deque(maxlen=MAX_REASONING_RETAINED)
        self.commands_run: deque[dict[str, Any]] = deque(maxlen=MAX_COMMANDS_RETAINED)
        self.active_command: str | None = None
        self.total_commands = 0
        self.failed_commands = 0
        self.file_changes: deque[dict[str, Any]] = deque(maxlen=MAX_FILE_CHANGES_RETAINED)
        self.total_file_changes = 0
        self.todo_items: list[dict[str, Any]] = []
        self.timeline: deque[dict[str, Any]] = deque(maxlen=MAX_TIMELINE_RETAINED)
        self.errors: list[str] = []
        self.usage: dict[str, Any] | None = None
        self.non_json_lines: deque[str] = deque(maxlen=MAX_NON_JSON_RETAINED)
        self.total_non_json_lines = 0
        self.stdout_truncated = False
        self.partial_trailing_record = False

    def _record_event(
        self,
        kind: str,
        summary: str,
        *,
        status: str = "completed",
        detail: str | None = None,
        exit_code: int | None = None,
        path: str | None = None,
    ) -> dict[str, Any]:
        self.seq += 1
        ev: dict[str, Any] = {
            "seq": self.seq,
            "ts": round(time.time(), 2),
            "kind": kind,
            "status": status,
            "summary": summary[:300],
        }
        if detail:
            ev["detail"] = detail[:2000]
        if exit_code is not None:
            ev["exit_code"] = exit_code
        if path:
            ev["path"] = path
        self.timeline.append(ev)
        return ev

    def _handle_item_started(self, item: dict[str, Any]) -> dict[str, Any] | None:
        match item.get("type"):
            case "command_execution":
                cmd_str = str(item.get("command") or "")[:300]
                self.active_command = cmd_str
                return self._record_event("command", cmd_str, status="in_progress")
            case "file_change":
                return self._record_event("file_change", "Applying file edits…", status="in_progress")
            case "mcp_tool_call":
                tool = item.get("tool") or item.get("name") or "mcp_tool"
                return self._record_event("tool", f"MCP tool: {tool}", status="in_progress")
            case "web_search":
                query = str(item.get("query") or "")[:200]
                return self._record_event("web_search", f"Searching: {query}", status="in_progress")
            case _:
                return None

    def _handle_item_completed(self, item: dict[str, Any]) -> dict[str, Any] | None:
        itype = item.get("type")
        if itype == "agent_message":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                cleaned = text.strip()
                if self.final_message:
                    self.intermediate_messages.append(self.final_message[:600])
                self.message_count += 1
                self.final_message = cleaned
                return self._record_event("message", cleaned.splitlines()[0][:180])
            return None

        if itype == "reasoning":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                summary = text.strip()
                self.reasoning.append(summary[:600])
                return self._record_event("reasoning", summary.splitlines()[0][:200], detail=summary)
            return None

        if itype == "command_execution":
            self.total_commands += 1
            self.active_command = None
            cmd_str = str(item.get("command") or "")[:300]
            exit_code = item.get("exit_code")
            raw_out = item.get("aggregated_output")
            out_tail = (
                str(raw_out).strip()[-1800:]
                if isinstance(raw_out, str) and raw_out.strip()
                else ""
            )
            failed = isinstance(exit_code, int) and exit_code != 0
            if failed:
                self.failed_commands += 1
            self.commands_run.append(
                {
                    "command": cmd_str,
                    "exit_code": exit_code,
                    "status": item.get("status"),
                    "output_tail": out_tail,
                }
            )
            return self._record_event(
                "command",
                cmd_str,
                status="failed" if failed else "completed",
                detail=out_tail or None,
                exit_code=exit_code if isinstance(exit_code, int) else None,
            )

        if itype == "file_change":
            changes = item.get("changes")
            raw_list = changes if isinstance(changes, list) else [item]
            emitted: dict[str, Any] | None = None
            for ch in raw_list:
                self.total_file_changes += 1
                if isinstance(ch, dict):
                    path = str(ch.get("path") or ch.get("file") or "")
                    kind = str(ch.get("kind") or ch.get("type") or "modified")
                    self.file_changes.append({"path": path, "kind": kind})
                    emitted = self._record_event("file_change", f"{kind}: {path}", path=path or None)
                else:
                    self.file_changes.append({"path": str(ch), "kind": "modified"})
                    emitted = self._record_event("file_change", str(ch))
            return emitted

        if itype == "todo_list":
            items = item.get("items")
            if isinstance(items, list):
                self.todo_items = [
                    {
                        "text": str(it.get("text") or "")[:200],
                        "completed": bool(it.get("completed", False)),
                    }
                    for it in items[:30]
                    if isinstance(it, dict)
                ]
                done = sum(1 for it in self.todo_items if it["completed"])
                return self._record_event("plan", f"Plan checklist: {done}/{len(self.todo_items)} done")
            return None

        if itype == "error":
            msg = str(item.get("message") or item.get("text") or json.dumps(item))[:1000]
            if len(self.errors) < 50:
                self.errors.append(msg)
            return self._record_event("error", msg, status="failed")

        return None

    def feed_line(self, raw_line: str) -> None:
        line = raw_line.rstrip("\r").strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, ValueError, RecursionError):
            with self._lock:
                self.total_non_json_lines += 1
                self.non_json_lines.append(line[:500])
            return

        if not isinstance(event, dict):
            with self._lock:
                self.total_non_json_lines += 1
                self.non_json_lines.append(line[:500])
            return

        emitted: dict[str, Any] | None = None
        with self._lock:
            etype = event.get("type")
            if etype == "thread.started":
                tid = event.get("thread_id")
                if isinstance(tid, str) and UUID_RE.match(tid.strip()):
                    self.session_id = tid.strip()
                    emitted = self._record_event("session", f"Thread started ({self.session_id[:8]}…)")
            elif etype == "turn.started":
                self.turn_started = True
                emitted = self._record_event("turn", "Codex turn started", status="in_progress")
            elif etype == "item.started" and isinstance(event.get("item"), dict):
                emitted = self._handle_item_started(event["item"])
            elif etype == "item.completed" and isinstance(event.get("item"), dict):
                emitted = self._handle_item_completed(event["item"])
            elif etype == "turn.completed":
                self.turn_completed = True
                self.active_command = None
                if isinstance(event.get("usage"), dict):
                    self.usage = event["usage"]
                emitted = self._record_event("turn", "Codex turn completed")
            elif etype in ("turn.failed", "error"):
                if etype == "turn.failed":
                    self.turn_failed = True
                self.active_command = None
                err_obj = event.get("error")
                if isinstance(err_obj, dict):
                    msg = str(err_obj.get("message") or json.dumps(err_obj))[:1000]
                elif event.get("message"):
                    msg = str(event["message"])[:1000]
                else:
                    msg = json.dumps(event)[:1000]
                if len(self.errors) < 50:
                    self.errors.append(msg)
                emitted = self._record_event("error", msg, status="failed")

        if emitted is not None and self._on_event is not None:
            try:
                self._on_event(emitted)
            except Exception:
                pass

    def add_error(self, msg: str) -> None:
        with self._lock:
            if len(self.errors) < 50:
                self.errors.append(msg[:1000])

    def mark_truncated(self, *, partial_trailing: bool = False) -> None:
        with self._lock:
            self.stdout_truncated = True
            if partial_trailing:
                self.partial_trailing_record = True

    def mark_partial_trailing(self) -> None:
        with self._lock:
            self.partial_trailing_record = True

    def summary_counts(self) -> dict[str, Any]:
        with self._lock:
            return {
                "session_id": self.session_id,
                "total_commands": self.total_commands,
                "total_file_changes": self.total_file_changes,
                "active_command": self.active_command,
            }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "seq": self.seq,
                "session_id": self.session_id,
                "turn_started": self.turn_started,
                "turn_completed": self.turn_completed,
                "turn_failed": self.turn_failed,
                "final_message": self.final_message,
                "intermediate_messages": list(self.intermediate_messages),
                "message_count": self.message_count,
                "reasoning": list(self.reasoning),
                "active_command": self.active_command,
                "commands_run": list(self.commands_run),
                "total_commands": self.total_commands,
                "failed_commands": self.failed_commands,
                "file_changes": list(self.file_changes),
                "total_file_changes": self.total_file_changes,
                "todo_items": list(self.todo_items),
                "timeline": list(self.timeline),
                "usage": self.usage,
                "errors": list(self.errors),
                "non_json_lines": list(self.non_json_lines),
                "total_non_json_lines": self.total_non_json_lines,
                "stdout_truncated": self.stdout_truncated,
                "partial_trailing_record": self.partial_trailing_record,
            }


def parse_codex_jsonl(stdout_text: str) -> dict[str, Any]:
    acc = StreamEventAccumulator()
    for line in stdout_text.split("\n"):
        acc.feed_line(line)
    return acc.snapshot()


@dataclass(slots=True)
class RunState:
    """Thread-safe container for an in-flight or completed Codex run."""

    run_id: str
    kind: str
    model: str
    cwd: str
    sandbox: str
    prompt_preview: str
    timeout_seconds: int
    additional_dirs: tuple[str, ...] = ()
    status: str = "queued"
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    exit_code: int | None = None
    git_diff_stat: str | None = None
    stderr_tail: str = ""
    stderr_truncated: bool = False
    session_id_hint: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    proc: subprocess.Popen[bytes] | None = None
    acc: StreamEventAccumulator = field(default_factory=StreamEventAccumulator)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def mark_running(self, proc: subprocess.Popen[bytes]) -> None:
        with self._lock:
            self.status = "running"
            self.started_at = time.time()
            self.proc = proc

    def get_proc(self) -> subprocess.Popen[bytes] | None:
        with self._lock:
            return self.proc

    def is_active(self) -> bool:
        with self._lock:
            return self.status in ("running", "queued")

    def mark_finished(
        self,
        status: str,
        *,
        exit_code: int | None = None,
        git_diff_stat: str | None = None,
        stderr_tail: str = "",
        stderr_truncated: bool = False,
    ) -> None:
        with self._lock:
            self.exit_code = exit_code
            self.git_diff_stat = git_diff_stat
            self.stderr_tail = stderr_tail
            self.stderr_truncated = stderr_truncated
            self.finished_at = time.time()
            self.status = status
        self.done_event.set()

    def _elapsed_locked(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, round(end - self.started_at, 1))

    def to_structured(self, *, compact: bool = False) -> dict[str, Any]:
        snap = self.acc.snapshot()
        with self._lock:
            status = self.status
            started_at = self.started_at
            finished_at = self.finished_at
            elapsed_s = self._elapsed_locked()
            exit_code = self.exit_code
            git_diff_stat = self.git_diff_stat
            stderr_tail = self.stderr_tail if status not in ("running", "success") else ""

        timeline = snap["timeline"]
        final_msg = snap["final_message"]
        if compact:
            # Keep persisted CallToolResult comfortably below Antigravity's 1 MiB cap.
            timeline = [
                {k: (v[:400] if k == "detail" and isinstance(v, str) else v) for k, v in ev.items()}
                for ev in timeline[-60:]
            ]
            if len(final_msg) > 65536:
                final_msg = (
                    final_msg[:65536]
                    + "\n… [truncated in structuredContent; open Codex Monitor for full output]"
                )

        return {
            "run_id": self.run_id,
            "kind": self.kind,
            "status": status,
            "model": self.model,
            "cwd": self.cwd,
            "sandbox": self.sandbox,
            "session_id": snap["session_id"] or self.session_id_hint,
            "prompt_preview": self.prompt_preview,
            "started_at": started_at,
            "finished_at": finished_at,
            "elapsed_s": elapsed_s,
            "exit_code": exit_code,
            "turn_completed": snap["turn_completed"],
            "active_command": snap["active_command"],
            "usage": snap["usage"],
            "reasoning": snap["reasoning"],
            "intermediate_messages": snap["intermediate_messages"],
            "commands_run": snap["commands_run"],
            "total_commands": snap["total_commands"],
            "failed_commands": snap["failed_commands"],
            "file_changes": snap["file_changes"],
            "total_file_changes": snap["total_file_changes"],
            "todo_items": snap["todo_items"],
            "git_diff_stat": git_diff_stat,
            "timeline": timeline,
            "last_seq": snap["seq"],
            "errors": snap["errors"],
            "final_message": final_msg,
            "stdout_truncated": snap["stdout_truncated"],
            "partial_trailing_record": snap["partial_trailing_record"],
            "stderr_tail": stderr_tail,
        }

    def to_summary_row(self) -> dict[str, Any]:
        counts = self.acc.summary_counts()
        with self._lock:
            status = self.status
            elapsed_s = self._elapsed_locked()
            started_at = self.started_at
        return {
            "run_id": self.run_id,
            "kind": self.kind,
            "status": status,
            "model": self.model,
            "cwd": self.cwd,
            "sandbox": self.sandbox,
            "session_id": counts["session_id"] or self.session_id_hint,
            "prompt_preview": self.prompt_preview,
            "elapsed_s": elapsed_s,
            "total_commands": counts["total_commands"],
            "total_file_changes": counts["total_file_changes"],
            "active_command": counts["active_command"],
            "started_at": started_at,
        }


def format_run_markdown(data: dict[str, Any]) -> str:
    lines = [
        f"Status: {str(data.get('status') or 'unknown').upper()} "
        f"(run_id={data['run_id']}, exit_code={data.get('exit_code')}, "
        f"turn_completed={data.get('turn_completed')}, elapsed={data.get('elapsed_s', 0):.1f}s)",
        f"Model: {data['model']}",
    ]
    if data.get("session_id"):
        lines.append(f"Session ID: {data['session_id']}")
    lines.append(f"CWD: {data['cwd']}")
    lines.append(f"Sandbox: {data['sandbox']}")

    usage = data.get("usage")
    if isinstance(usage, dict):
        lines.append(
            f"Usage: input={usage.get('input_tokens', 0)}, "
            f"cached={usage.get('cached_input_tokens', 0)}, "
            f"output={usage.get('output_tokens', 0)}, "
            f"reasoning={usage.get('reasoning_output_tokens', 0)}"
        )

    if data.get("active_command"):
        lines.append(f"Active command: `{data['active_command']}`")

    if data.get("failed_commands"):
        lines.append(
            f"Warning: {data['failed_commands']} of {data.get('total_commands', 0)} "
            "command(s) exited non-zero during this turn."
        )

    reasoning = data.get("reasoning") or []
    if reasoning:
        lines.append("\n### Reasoning Highlights")
        for item in reasoning[-6:]:
            lines.append(f"- {item.splitlines()[0][:200]}")

    file_changes = data.get("file_changes") or []
    total_fc = data.get("total_file_changes", len(file_changes))
    if file_changes:
        hdr = "\n### File Changes"
        if total_fc > len(file_changes):
            hdr += f" (showing last {len(file_changes)} of {total_fc})"
        lines.append(hdr)
        for fc in file_changes:
            lines.append(f"- [{fc.get('kind', 'modified')}] {fc.get('path', '')}")

    if data.get("git_diff_stat"):
        lines.append("\n### Git Diff Stat")
        lines.append("```text\n" + data["git_diff_stat"] + "\n```")

    commands_run = data.get("commands_run") or []
    total_cmd = data.get("total_commands", len(commands_run))
    if commands_run:
        hdr = "\n### Commands Executed"
        if total_cmd > len(commands_run):
            hdr += f" (showing last {len(commands_run)} of {total_cmd})"
        lines.append(hdr)
        for cmd in commands_run:
            lines.append(
                f"- `{cmd.get('command')}` (exit={cmd.get('exit_code')}, status={cmd.get('status')})"
            )
            if isinstance(cmd.get("exit_code"), int) and cmd["exit_code"] != 0 and cmd.get("output_tail"):
                tail = cmd["output_tail"][-600:].replace("\n", "\n  ")
                lines.append(f"  ```text\n  {tail}\n  ```")

    errors = data.get("errors") or []
    if errors:
        lines.append("\n### Errors")
        for err in errors:
            lines.append(f"- {err}")

    if data.get("stdout_truncated"):
        lines.append(
            f"\n### Truncation Notice\n- stdout exceeded {MAX_STDOUT_BYTES} byte cap; tail events omitted."
        )
    if data.get("partial_trailing_record"):
        lines.append("- Final stdout JSONL record was truncated before newline.")

    if data.get("status") in ("running", "queued"):
        lines.append(f"\nRun `{data['run_id']}` is currently {data['status']}.")
    else:
        final_message = data.get("final_message") or ""
        lines.append("\n### Codex Response")
        lines.append(final_message if final_message else "(no final assistant message emitted)")

    if data.get("stderr_tail"):
        lines.append("\n### Stderr (tail)")
        lines.append(data["stderr_tail"][-2500:])

    return "\n".join(lines)
