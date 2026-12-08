#!/usr/bin/env python3
"""Hardened zero-dependency MCP stdio server wrapping OpenAI Codex CLI for Astra execution.

Features:
  - Synchronous execution (`astra_execute`, `astra_reply`) with live MCP progress & log notifications
  - Non-blocking background execution (`astra_start`, `astra_status`, `astra_cancel`) for long runs
  - Rich Codex JSONL telemetry (reasoning, commands + failure output, file changes, git diff --stat)
  - Structured JSON outputs (`structuredContent`) alongside concise Markdown (`content`)
  - Antigravity MCP App UI resource (`ui://astra-executor/app.html`) with live inline & side-pane monitor
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Callable
import uuid

SERVER_NAME = "astra-executor-codex"
SERVER_VERSION = "1.2.1"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-06-18"}

APP_URI = "ui://astra-executor/app.html"
APP_MIME = "text/html;profile=mcp-app"
PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_APP_HTML_PATH = PLUGIN_ROOT / "ui" / "astra_app.html"

DEFAULT_MODEL = os.environ.get("ASTRA_DEFAULT_MODEL", "gpt-6.2-astra").strip() or "gpt-6.2-astra"
RECURSION_ENV_VAR = "ASTRA_MCP_ACTIVE"

ALLOWED_SANDBOXES = ("read-only", "workspace-write")
REASONING_EFFORT_CONFIG: dict[str, str] = {
    "low": 'model_reasoning_effort="low"',
    "medium": 'model_reasoning_effort="medium"',
    "high": 'model_reasoning_effort="high"',
    "xhigh": 'model_reasoning_effort="xhigh"',
}

UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

MAX_INPUT_LINE_BYTES = 4 * 1024 * 1024
MAX_STDOUT_BYTES = 16 * 1024 * 1024
MAX_STDERR_BYTES = 256 * 1024
MAX_COMMANDS_RETAINED = 40
MAX_FILE_CHANGES_RETAINED = 60
MAX_TIMELINE_RETAINED = 200
MAX_REASONING_RETAINED = 25
MAX_NON_JSON_RETAINED = 20
MAX_RUNS_RETAINED = 50
KILL_GRACE_SECONDS = 3.0

ENV_ALLOWLIST = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "CODEX_HOME",
    "OPENAI_API_KEY",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
)

STANDARD_BIN_DIRS = (
    os.path.expanduser("~/.local/bin"),
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
)


def _parse_positive_int_env(name: str, default: int, *, minimum: int = 1, maximum: int = 3600) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return val if minimum <= val <= maximum else default


DEFAULT_TIMEOUT = _parse_positive_int_env("ASTRA_DEFAULT_TIMEOUT", 150, minimum=5, maximum=900)
MAX_TIMEOUT = _parse_positive_int_env("ASTRA_MAX_TIMEOUT", 900, minimum=DEFAULT_TIMEOUT, maximum=3600)
MAX_CONCURRENT_RUNS = _parse_positive_int_env("ASTRA_MAX_CONCURRENT_RUNS", 4, minimum=1, maximum=32)


def _augmented_path(base_path: str | None = None) -> str:
    raw = os.environ.get("PATH", "") if base_path is None else base_path
    parts: list[str] = [p for p in raw.split(":") if p]
    for extra in STANDARD_BIN_DIRS:
        if extra and extra not in parts and os.path.isdir(extra):
            parts.append(extra)
    return ":".join(parts)


def _stat_id(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _ancestor_ids(path: str) -> list[tuple[int, int]]:
    ids: list[tuple[int, int]] = []
    cur = os.path.realpath(path)
    while True:
        sid = _stat_id(cur)
        if sid is not None:
            ids.append(sid)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ids


def _is_same_or_descendant(candidate: str, ancestor: str) -> bool:
    anc_id = _stat_id(ancestor)
    return anc_id is not None and anc_id in _ancestor_ids(candidate)


def _is_strict_ancestor(candidate: str, target: str) -> bool:
    cand_id = _stat_id(candidate)
    if cand_id is None or not os.path.exists(target):
        return False
    return cand_id in _ancestor_ids(target)[1:]


HOME_REAL = os.path.realpath(os.path.expanduser("~"))
GEMINI_DIR = os.path.realpath(os.path.join(HOME_REAL, ".gemini"))
ALLOWED_GEMINI_WORKTREES = os.path.realpath(
    os.path.join(HOME_REAL, ".gemini", "antigravity", "worktrees")
)

BLOCKED_EXACT_DIRS = (os.path.realpath("/"), HOME_REAL)
BLOCKED_SUBTREES = (
    os.path.realpath(os.path.join(HOME_REAL, ".ssh")),
    os.path.realpath(os.path.join(HOME_REAL, ".gnupg")),
    os.path.realpath(os.path.join(HOME_REAL, ".aws")),
    os.path.realpath(os.path.join(HOME_REAL, ".codex")),
    GEMINI_DIR,
    os.path.realpath(os.path.join(HOME_REAL, ".config")),
    os.path.realpath("/etc"),
    os.path.realpath("/System"),
    os.path.realpath("/Library"),
)


def parse_allowed_roots() -> tuple[list[str] | None, str | None]:
    raw = os.environ.get("ASTRA_ALLOWED_ROOTS")
    if raw is None or not raw.strip():
        return None, None
    roots: list[str] = []
    for entry in raw.split(":"):
        part = entry.strip()
        if not part:
            continue
        expanded = os.path.expanduser(part)
        if not os.path.isabs(expanded):
            return None, f"ASTRA_ALLOWED_ROOTS entry must be an absolute path: {part}"
        resolved = os.path.realpath(expanded)
        if not os.path.isdir(resolved):
            return None, f"ASTRA_ALLOWED_ROOTS entry is not an existing directory: {resolved}"
        roots.append(resolved)
    if not roots:
        return None, "ASTRA_ALLOWED_ROOTS is set but contains no valid directories."
    return roots, None


def validate_directory(raw_path: Any, label: str = "cwd") -> tuple[str | None, str | None]:
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None, f"`{label}` must be a non-empty absolute path string."
    expanded = os.path.expanduser(raw_path.strip())
    if not os.path.isabs(expanded):
        return None, f"`{label}` must be an absolute path: {raw_path}"
    resolved = os.path.realpath(expanded)
    if not os.path.isdir(resolved):
        return None, f"`{label}` directory does not exist: {resolved}"

    cand_id = _stat_id(resolved)
    if cand_id is None:
        return None, f"`{label}` cannot be stat'd: {resolved}"

    for exact in BLOCKED_EXACT_DIRS:
        if _stat_id(exact) == cand_id:
            return None, f"`{label}` cannot be a root or home directory: {resolved}"

    in_allowed_worktrees = _is_same_or_descendant(resolved, ALLOWED_GEMINI_WORKTREES)
    for blocked in BLOCKED_SUBTREES:
        if not os.path.exists(blocked):
            continue
        if _stat_id(blocked) == _stat_id(GEMINI_DIR) and in_allowed_worktrees:
            continue
        if _is_same_or_descendant(resolved, blocked):
            return None, f"`{label}` points inside a restricted directory ({blocked}): {resolved}"
        if _is_strict_ancestor(resolved, blocked):
            return (
                None,
                f"`{label}` is a broad ancestor containing restricted directory ({blocked}): {resolved}",
            )

    allowed_roots, roots_err = parse_allowed_roots()
    if roots_err:
        return None, roots_err
    if allowed_roots is not None:
        if not any(_is_same_or_descendant(resolved, root) for root in allowed_roots):
            return None, f"`{label}` is outside ASTRA_ALLOWED_ROOTS: {resolved}"

    return resolved, None


def resolve_codex_bin() -> str | None:
    configured = os.environ.get("CODEX_BIN", "").strip()
    if configured:
        return os.path.realpath(os.path.expanduser(configured))
    return shutil.which("codex", path=_augmented_path())


def build_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["PATH"] = _augmented_path(env.get("PATH", ""))
    env["NO_COLOR"] = "1"
    env[RECURSION_ENV_VAR] = "1"
    return env


def _git_diff_stat(cwd: str) -> str | None:
    git_bin = shutil.which("git", path=_augmented_path())
    if not git_bin:
        return None
    try:
        proc = subprocess.run(
            [git_bin, "-C", cwd, "status", "--short"],
            text=True,
            capture_output=True,
            env=build_env(),
            timeout=5,
        )
        if proc.returncode != 0:
            return None
        status_lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        diff_proc = subprocess.run(
            [git_bin, "-C", cwd, "diff", "--stat"],
            text=True,
            capture_output=True,
            env=build_env(),
            timeout=5,
        )
        diff_stat = diff_proc.stdout.strip() if diff_proc.returncode == 0 else ""
        if diff_stat:
            return diff_stat[:3000]
        if status_lines:
            return "\n".join(status_lines[:40])
        return ""
    except Exception:
        return None


@dataclass
class SessionRecord:
    session_id: str
    cwd: str
    additional_dirs: tuple[str, ...]
    sandbox: str
    model: str
    lock: threading.Lock = field(default_factory=threading.Lock)


class StreamEventAccumulator:
    """Incrementally parses LF-delimited Codex JSONL output with bounded memory and live timeline."""

    def __init__(self, on_event: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._lock = threading.Lock()
        self._on_event = on_event
        self.seq: int = 0
        self.session_id: str | None = None
        self.turn_started: bool = False
        self.turn_completed: bool = False
        self.turn_failed: bool = False
        self.final_message: str = ""
        self.intermediate_messages: deque[str] = deque(maxlen=15)
        self.message_count: int = 0
        self.reasoning: deque[str] = deque(maxlen=MAX_REASONING_RETAINED)
        self.commands_run: deque[dict[str, Any]] = deque(maxlen=MAX_COMMANDS_RETAINED)
        self.active_command: str | None = None
        self.total_commands: int = 0
        self.failed_commands: int = 0
        self.file_changes: deque[dict[str, Any]] = deque(maxlen=MAX_FILE_CHANGES_RETAINED)
        self.total_file_changes: int = 0
        self.todo_items: list[dict[str, Any]] = []
        self.timeline: deque[dict[str, Any]] = deque(maxlen=MAX_TIMELINE_RETAINED)
        self.errors: list[str] = []
        self.usage: dict[str, Any] | None = None
        self.non_json_lines: deque[str] = deque(maxlen=MAX_NON_JSON_RETAINED)
        self.total_non_json_lines: int = 0
        self.stdout_truncated: bool = False
        self.partial_trailing_record: bool = False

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
                emitted = self._record_event("turn", "Astra turn started", status="in_progress")
            elif etype == "item.started":
                item = event.get("item")
                if isinstance(item, dict):
                    itype = item.get("type")
                    if itype == "command_execution":
                        cmd_str = str(item.get("command") or "")[:300]
                        self.active_command = cmd_str
                        emitted = self._record_event("command", cmd_str, status="in_progress")
                    elif itype == "file_change":
                        emitted = self._record_event("file_change", "Applying file edits…", status="in_progress")
                    elif itype == "mcp_tool_call":
                        tool = item.get("tool") or item.get("name") or "mcp_tool"
                        emitted = self._record_event("tool", f"MCP tool: {tool}", status="in_progress")
                    elif itype == "web_search":
                        q = str(item.get("query") or "")[:200]
                        emitted = self._record_event("web_search", f"Searching: {q}", status="in_progress")
            elif etype == "item.completed":
                item = event.get("item")
                if isinstance(item, dict):
                    itype = item.get("type")
                    if itype == "agent_message":
                        text = item.get("text")
                        if isinstance(text, str) and text.strip():
                            cleaned = text.strip()
                            if self.final_message:
                                self.intermediate_messages.append(self.final_message[:600])
                            self.message_count += 1
                            self.final_message = cleaned
                            first_line = cleaned.splitlines()[0][:180]
                            emitted = self._record_event("message", first_line)
                    elif itype == "reasoning":
                        text = item.get("text")
                        if isinstance(text, str) and text.strip():
                            summary = text.strip()
                            self.reasoning.append(summary[:600])
                            emitted = self._record_event("reasoning", summary.splitlines()[0][:200], detail=summary)
                    elif itype == "command_execution":
                        self.total_commands += 1
                        self.active_command = None
                        cmd_str = str(item.get("command") or "")[:300]
                        exit_code = item.get("exit_code")
                        raw_out = item.get("aggregated_output")
                        out_tail = str(raw_out).strip()[-1800:] if isinstance(raw_out, str) and raw_out.strip() else ""
                        if isinstance(exit_code, int) and exit_code != 0:
                            self.failed_commands += 1
                        entry = {
                            "command": cmd_str,
                            "exit_code": exit_code,
                            "status": item.get("status"),
                            "output_tail": out_tail,
                        }
                        self.commands_run.append(entry)
                        emitted = self._record_event(
                            "command",
                            cmd_str,
                            status="failed" if isinstance(exit_code, int) and exit_code != 0 else "completed",
                            detail=out_tail or None,
                            exit_code=exit_code if isinstance(exit_code, int) else None,
                        )
                    elif itype == "file_change":
                        changes = item.get("changes")
                        raw_list = changes if isinstance(changes, list) else [item]
                        for ch in raw_list:
                            self.total_file_changes += 1
                            if isinstance(ch, dict):
                                path = str(ch.get("path") or ch.get("file") or "")
                                kind = str(ch.get("kind") or ch.get("type") or "modified")
                                fc_rec = {"path": path, "kind": kind}
                                self.file_changes.append(fc_rec)
                                emitted = self._record_event("file_change", f"{kind}: {path}", path=path or None)
                            else:
                                self.file_changes.append({"path": str(ch), "kind": "modified"})
                                emitted = self._record_event("file_change", str(ch))
                    elif itype == "todo_list":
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
                            emitted = self._record_event("plan", f"Plan checklist: {done}/{len(self.todo_items)} done")
                    elif itype == "error":
                        msg = str(item.get("message") or item.get("text") or json.dumps(item))[:1000]
                        if len(self.errors) < 50:
                            self.errors.append(msg)
                        emitted = self._record_event("error", msg, status="failed")
            elif etype == "turn.completed":
                self.turn_completed = True
                self.active_command = None
                if isinstance(event.get("usage"), dict):
                    self.usage = event["usage"]
                emitted = self._record_event("turn", "Astra turn completed")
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

    def summary_counts(self) -> dict[str, Any]:
        with self._lock:
            return {
                "session_id": self.session_id,
                "total_commands": self.total_commands,
                "total_file_changes": self.total_file_changes,
                "active_command": self.active_command,
            }

    def snapshot(self, since_seq: int = 0) -> dict[str, Any]:
        with self._lock:
            timeline_list = [ev for ev in self.timeline if ev["seq"] > since_seq]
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
                "timeline": timeline_list,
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


@dataclass
class RunState:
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

    def elapsed(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, round(end - self.started_at, 1))

    def to_structured(self, *, since_seq: int = 0, compact: bool = False) -> dict[str, Any]:
        snap = self.acc.snapshot(since_seq=since_seq)
        sid = snap["session_id"] or self.session_id_hint
        timeline = snap["timeline"]
        final_msg = snap["final_message"]
        if compact:
            # Keep persisted CallToolResult comfortably below Antigravity's 1 MiB trajectory cap
            timeline = [
                {k: (v[:400] if k == "detail" and isinstance(v, str) else v) for k, v in ev.items()}
                for ev in timeline[-60:]
            ]
            if len(final_msg) > 65536:
                final_msg = final_msg[:65536] + "\n… [truncated in structuredContent; open Astra Monitor for full output]"
        return {
            "run_id": self.run_id,
            "kind": self.kind,
            "status": self.status,
            "model": self.model,
            "cwd": self.cwd,
            "sandbox": self.sandbox,
            "session_id": sid,
            "prompt_preview": self.prompt_preview,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_s": self.elapsed(),
            "exit_code": self.exit_code,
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
            "git_diff_stat": self.git_diff_stat,
            "timeline": timeline,
            "last_seq": snap["seq"],
            "errors": snap["errors"],
            "final_message": final_msg,
            "stdout_truncated": snap["stdout_truncated"],
            "partial_trailing_record": snap["partial_trailing_record"],
            "stderr_tail": self.stderr_tail if self.status not in ("running", "success") else "",
        }

    def to_summary_row(self) -> dict[str, Any]:
        counts = self.acc.summary_counts()
        return {
            "run_id": self.run_id,
            "kind": self.kind,
            "status": self.status,
            "model": self.model,
            "cwd": self.cwd,
            "sandbox": self.sandbox,
            "session_id": counts["session_id"] or self.session_id_hint,
            "prompt_preview": self.prompt_preview,
            "elapsed_s": self.elapsed(),
            "total_commands": counts["total_commands"],
            "total_file_changes": counts["total_file_changes"],
            "active_command": counts["active_command"],
            "started_at": self.started_at,
        }


write_lock = threading.Lock()
state_lock = threading.Lock()
session_registry: dict[str, SessionRecord] = {}
run_registry: dict[str, RunState] = {}
run_order: deque[str] = deque()
req_to_run: dict[Any, RunState] = {}
run_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_RUNS)
worker_threads: set[threading.Thread] = set()
shutdown_event = threading.Event()
connection_initialized = False


def log_err(msg: str) -> None:
    sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
    sys.stderr.flush()


def send_message(payload: Any) -> None:
    line = json.dumps(payload, ensure_ascii=False)
    with write_lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()


def send_result(req_id: Any, result: Any) -> None:
    send_message({"jsonrpc": "2.0", "id": req_id, "result": result})


def send_error(req_id: Any, code: int, message: str, data: Any = None) -> None:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    send_message({"jsonrpc": "2.0", "id": req_id, "error": err})


def send_progress(progress_token: Any, progress: int, message: str) -> None:
    if progress_token is None:
        return
    send_message(
        {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {
                "progressToken": progress_token,
                "progress": progress,
                "message": message[:300],
            },
        }
    )


def send_log(level: str, data: Any) -> None:
    send_message(
        {
            "jsonrpc": "2.0",
            "method": "notifications/message",
            "params": {"level": level, "logger": SERVER_NAME, "data": data},
        }
    )


def _register_run(run: RunState, req_id: Any | None = None) -> None:
    with state_lock:
        run_registry[run.run_id] = run
        run_order.append(run.run_id)
        if len(run_order) > MAX_RUNS_RETAINED:
            # Evict only completed runs so active jobs stay visible in the monitor
            for rid in list(run_order):
                if len(run_order) <= MAX_RUNS_RETAINED:
                    break
                candidate = run_registry.get(rid)
                if candidate is not None and candidate.done_event.is_set():
                    run_order.remove(rid)
                    run_registry.pop(rid, None)
        if req_id is not None:
            req_to_run[req_id] = run


def format_run_markdown(data: dict[str, Any]) -> str:
    lines: list[str] = []
    status_upper = str(data.get("status") or "unknown").upper()
    lines.append(
        f"Status: {status_upper} (run_id={data['run_id']}, exit_code={data.get('exit_code')}, "
        f"turn_completed={data.get('turn_completed')}, elapsed={data.get('elapsed_s', 0):.1f}s)"
    )
    lines.append(f"Model: {data['model']}")
    if data.get("session_id"):
        lines.append(f"Session ID: {data['session_id']}")
    lines.append(f"CWD: {data['cwd']}")
    lines.append(f"Sandbox: {data['sandbox']}")

    usage = data.get("usage")
    if isinstance(usage, dict):
        lines.append(
            "Usage: "
            f"input={usage.get('input_tokens', 0)}, "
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
        for r in reasoning[-6:]:
            lines.append(f"- {r.splitlines()[0][:200]}")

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
                lines.append("  ```text\n  " + cmd["output_tail"][-600:].replace("\n", "\n  ") + "\n  ```")

    errors = data.get("errors") or []
    if errors:
        lines.append("\n### Errors")
        for err in errors:
            lines.append(f"- {err}")

    if data.get("stdout_truncated"):
        lines.append(f"\n### Truncation Notice\n- stdout exceeded {MAX_STDOUT_BYTES} byte cap; tail events omitted.")
    if data.get("partial_trailing_record"):
        lines.append("- Final stdout JSONL record was truncated before newline.")

    if data.get("status") == "running":
        lines.append(
            f"\nRun is active in background (`run_id={data['run_id']}`). "
            "Call `astra_status` to stream incremental events or wait for completion."
        )
    else:
        final_message = data.get("final_message") or ""
        lines.append("\n### Astra Response")
        lines.append(final_message if final_message else "(no final assistant message emitted)")

    if data.get("stderr_tail"):
        lines.append("\n### Stderr (tail)")
        lines.append(data["stderr_tail"][-2500:])

    return "\n".join(lines)


def _pgroup_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    pgid = proc.pid
    if proc.poll() is not None and not _pgroup_alive(pgid):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _pgroup_alive(pgid):
            return
        time.sleep(0.05)
    if proc.poll() is None or _pgroup_alive(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


def _drain_stdout(pipe: Any, acc: StreamEventAccumulator) -> None:
    total_bytes = 0
    buf = bytearray()
    reader = getattr(pipe, "read1", pipe.read)
    try:
        while True:
            chunk = reader(8192)
            if not chunk:
                break
            if total_bytes < MAX_STDOUT_BYTES:
                keep = chunk[: MAX_STDOUT_BYTES - total_bytes]
                total_bytes += len(keep)
                buf.extend(keep)
                while True:
                    nl = buf.find(b"\n")
                    if nl == -1:
                        break
                    line_bytes = bytes(buf[:nl])
                    del buf[: nl + 1]
                    acc.feed_line(line_bytes.decode("utf-8", errors="replace"))
                if len(keep) < len(chunk):
                    acc.stdout_truncated = True
            else:
                acc.stdout_truncated = True
        if buf:
            text = bytes(buf).decode("utf-8", errors="replace")
            if acc.stdout_truncated:
                acc.partial_trailing_record = True
            else:
                try:
                    json.loads(text)
                    acc.feed_line(text)
                except (json.JSONDecodeError, ValueError, RecursionError):
                    acc.partial_trailing_record = True
                    acc.feed_line(text)
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def _drain_stderr(pipe: Any, out: dict[str, Any]) -> None:
    buf = bytearray()
    truncated = False
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            if len(buf) < MAX_STDERR_BYTES:
                keep = chunk[: MAX_STDERR_BYTES - len(buf)]
                buf.extend(keep)
                if len(keep) < len(chunk):
                    truncated = True
            else:
                truncated = True
    finally:
        try:
            pipe.close()
        except OSError:
            pass
    out["text"] = bytes(buf).decode("utf-8", errors="replace")
    out["truncated"] = truncated


def _execute_run(
    run: RunState,
    cmd: list[str],
    *,
    prompt: str,
    require_session_id: bool,
    session_lock: threading.Lock | None = None,
    req_id: Any | None = None,
) -> None:
    def _run_body() -> None:
        if run.cancel_event.is_set() or shutdown_event.is_set():
            run.acc.add_error("Execution cancelled before starting.")
            run.finished_at = time.time()
            run.status = "cancelled"
            run.done_event.set()
            return

        if os.environ.get(RECURSION_ENV_VAR) == "1":
            run.acc.add_error("Refusing nested execution: ASTRA_MCP_ACTIVE is already set.")
            run.finished_at = time.time()
            run.status = "failed"
            run.done_event.set()
            return

        codex_bin = cmd[0]
        if not (os.path.isfile(codex_bin) and os.access(codex_bin, os.X_OK)):
            run.acc.add_error(f"Codex CLI binary is missing or not executable: {codex_bin}")
            run.finished_at = time.time()
            run.status = "failed"
            run.done_event.set()
            return

        acquired = run_semaphore.acquire(blocking=False)
        if not acquired:
            run.acc.add_error(
                f"Concurrency limit reached ({MAX_CONCURRENT_RUNS} active Astra runs). Retry once a run finishes."
            )
            run.finished_at = time.time()
            run.status = "failed"
            run.done_event.set()
            return

        proc: subprocess.Popen[bytes] | None = None
        stderr_box: dict[str, Any] = {"text": "", "truncated": False}
        timed_out = False
        cancelled = False

        try:
            run.status = "running"
            run.started_at = time.time()
            start_mono = time.monotonic()
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=run.cwd,
                env=build_env(),
                start_new_session=True,
            )
            run.proc = proc

            stdout_t = threading.Thread(target=_drain_stdout, args=(proc.stdout, run.acc), daemon=True)
            stderr_t = threading.Thread(target=_drain_stderr, args=(proc.stderr, stderr_box), daemon=True)
            stdout_t.start()
            stderr_t.start()

            assert proc.stdin is not None
            try:
                proc.stdin.write(prompt.encode("utf-8"))
                proc.stdin.close()
            except BrokenPipeError:
                pass

            deadline = start_mono + run.timeout_seconds
            while True:
                if run.cancel_event.is_set() or shutdown_event.is_set():
                    cancelled = True
                    _terminate_process_group(proc)
                    break
                if proc.poll() is not None:
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    _terminate_process_group(proc)
                    break
                time.sleep(0.05)

            if run.cancel_event.is_set() or shutdown_event.is_set():
                cancelled = True

            stdout_t.join(timeout=5.0)
            stderr_t.join(timeout=5.0)
            run.exit_code = proc.poll()
            run.stderr_tail = stderr_box["text"][-3000:]
            run.stderr_truncated = stderr_box["truncated"]
        except Exception as exc:
            if proc is not None:
                _terminate_process_group(proc)
            run.acc.add_error(f"Failed to invoke Codex CLI: {exc}")
            run.finished_at = time.time()
            run.status = "failed"
            run.done_event.set()
            return
        finally:
            run_semaphore.release()

        if run.sandbox == "workspace-write" and not cancelled:
            run.git_diff_stat = _git_diff_stat(run.cwd)

        snap = run.acc.snapshot()
        sid = snap["session_id"]
        if run.kind == "execute" and isinstance(sid, str) and UUID_RE.match(sid):
            with state_lock:
                session_registry[sid] = SessionRecord(
                    session_id=sid,
                    cwd=run.cwd,
                    additional_dirs=run.additional_dirs,
                    sandbox=run.sandbox,
                    model=run.model,
                )

        if cancelled:
            run.acc.add_error("Execution cancelled by client or server shutdown.")
            terminal_status = "cancelled"
        elif timed_out:
            run.acc.add_error(f"Timed out after {run.timeout_seconds}s.")
            terminal_status = "timed_out"
        elif (
            run.exit_code == 0
            and snap["turn_completed"]
            and not snap["turn_failed"]
            and not snap["errors"]
            and (not require_session_id or bool(sid))
        ):
            terminal_status = "success"
        elif run.exit_code == 0 and not snap["turn_completed"]:
            run.acc.add_error("Codex exited 0 without emitting a terminal turn.completed event.")
            terminal_status = "incomplete"
        elif run.exit_code == 0 and require_session_id and not sid:
            run.acc.add_error("Codex exited 0 without emitting a valid thread_id.")
            terminal_status = "incomplete"
        else:
            terminal_status = "failed"

        run.finished_at = time.time()
        run.status = terminal_status
        run.done_event.set()

    try:
        if session_lock is not None:
            with session_lock:
                _run_body()
        else:
            _run_body()
    finally:
        if req_id is not None:
            with state_lock:
                req_to_run.pop(req_id, None)


def _parse_bool_arg(args: dict[str, Any], key: str, default: bool) -> tuple[bool | None, str | None]:
    if key not in args or args[key] is None:
        return default, None
    val = args[key]
    if not isinstance(val, bool):
        return None, f"`{key}` must be a boolean."
    return val, None


def _parse_timeout_arg(args: dict[str, Any], default: int = DEFAULT_TIMEOUT) -> tuple[int | None, str | None]:
    if "timeout_seconds" not in args or args["timeout_seconds"] is None:
        return default, None
    val = args["timeout_seconds"]
    if isinstance(val, bool) or not isinstance(val, int):
        return None, "`timeout_seconds` must be an integer."
    if val < 1 or val > MAX_TIMEOUT:
        return None, f"`timeout_seconds` must be between 1 and {MAX_TIMEOUT}."
    return val, None


def _parse_reasoning_effort(args: dict[str, Any]) -> tuple[str | None, str | None]:
    if "reasoning_effort" not in args or args["reasoning_effort"] is None:
        return None, None
    val = args["reasoning_effort"]
    if not isinstance(val, str) or val not in REASONING_EFFORT_CONFIG:
        return None, f"`reasoning_effort` must be one of: {', '.join(REASONING_EFFORT_CONFIG)}."
    return REASONING_EFFORT_CONFIG[val], None


def _parse_model_arg(args: dict[str, Any], default_model: str) -> tuple[str | None, str | None]:
    if "model" not in args or args["model"] is None:
        return default_model, None
    val = args["model"]
    if not isinstance(val, str) or not val.strip():
        return None, "`model` must be a non-empty string."
    cleaned = val.strip()
    if cleaned.startswith("-") or any(c.isspace() for c in cleaned):
        return None, f"Invalid `model` value: {cleaned}"
    return cleaned, None


def _ignore_user_config_enabled() -> bool:
    return os.environ.get("ASTRA_IGNORE_USER_CONFIG", "").strip().lower() in ("1", "true", "yes")


def _build_execute_spec(
    args: dict[str, Any],
    *,
    progress_token: Any = None,
    default_timeout: int = DEFAULT_TIMEOUT,
) -> tuple[RunState | None, list[str] | None, str | None]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None, None, "`prompt` must be a non-empty string."

    cwd, cwd_err = validate_directory(args.get("cwd"), "cwd")
    if cwd_err or cwd is None:
        return None, None, cwd_err or "Invalid `cwd`."

    model, model_err = _parse_model_arg(args, DEFAULT_MODEL)
    if model_err or model is None:
        return None, None, model_err or "Invalid `model`."

    sandbox = args.get("sandbox", "workspace-write")
    if not isinstance(sandbox, str) or sandbox not in ALLOWED_SANDBOXES:
        return None, None, f"Invalid or disallowed `sandbox`: {sandbox!r} (allowed: {', '.join(ALLOWED_SANDBOXES)})."

    effort_cfg, effort_err = _parse_reasoning_effort(args)
    if effort_err:
        return None, None, effort_err

    skip_git, skip_err = _parse_bool_arg(args, "skip_git_repo_check", True)
    if skip_err or skip_git is None:
        return None, None, skip_err or "Invalid `skip_git_repo_check`."

    timeout_seconds, timeout_err = _parse_timeout_arg(args, default=default_timeout)
    if timeout_err or timeout_seconds is None:
        return None, None, timeout_err or "Invalid `timeout_seconds`."

    additional_dirs_raw = args.get("additional_dirs")
    validated_add_dirs: list[str] = []
    if additional_dirs_raw is not None:
        if not isinstance(additional_dirs_raw, list):
            return None, None, "`additional_dirs` must be an array of absolute directory paths."
        for idx, d in enumerate(additional_dirs_raw):
            vdir, derr = validate_directory(d, f"additional_dirs[{idx}]")
            if derr or vdir is None:
                return None, None, derr or f"Invalid additional_dirs[{idx}]."
            validated_add_dirs.append(vdir)

    codex_bin = resolve_codex_bin()
    if not codex_bin:
        return None, None, "Codex CLI binary not found on PATH or standard install locations."

    cmd = [
        codex_bin,
        "exec",
        "-m",
        model,
        "-C",
        cwd,
        "-s",
        sandbox,
        "-c",
        'approval_policy="never"',
        "--json",
    ]
    if skip_git:
        cmd.append("--skip-git-repo-check")
    if _ignore_user_config_enabled():
        cmd.append("--ignore-user-config")
    if effort_cfg:
        cmd.extend(["-c", effort_cfg])
    for d in validated_add_dirs:
        cmd.extend(["--add-dir", d])
    cmd.extend(["--", "-"])

    run_holder: list[RunState] = []

    def _on_event(ev: dict[str, Any]) -> None:
        if progress_token is not None and (not run_holder or not run_holder[0].done_event.is_set()):
            send_progress(progress_token, ev["seq"], f"[{ev['kind']}] {ev['summary']}")

    run = RunState(
        run_id=uuid.uuid4().hex[:12],
        kind="execute",
        model=model,
        cwd=cwd,
        sandbox=sandbox,
        prompt_preview=prompt.strip().splitlines()[0][:240],
        timeout_seconds=timeout_seconds,
        additional_dirs=tuple(validated_add_dirs),
        acc=StreamEventAccumulator(on_event=_on_event),
    )
    run_holder.append(run)
    return run, cmd, None


def _build_reply_spec(
    args: dict[str, Any],
    *,
    progress_token: Any = None,
    default_timeout: int = DEFAULT_TIMEOUT,
) -> tuple[RunState | None, list[str] | None, SessionRecord | None, str | None]:
    session_id_raw = args.get("session_id")
    if not isinstance(session_id_raw, str) or not UUID_RE.match(session_id_raw.strip()):
        return None, None, None, "`session_id` must be a valid session UUID returned by `astra_execute`."
    session_id = session_id_raw.strip()

    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None, None, None, "`prompt` must be a non-empty string."

    with state_lock:
        record = session_registry.get(session_id)
    if record is None:
        return (
            None,
            None,
            None,
            f"Unknown or foreign `session_id`: {session_id}. `astra_reply` can only resume sessions created by this bridge.",
        )

    cwd, cwd_err = validate_directory(record.cwd, "session.cwd")
    if cwd_err or cwd is None:
        return None, None, None, cwd_err or "Session `cwd` is no longer valid."

    if "cwd" in args and args["cwd"] is not None:
        caller_cwd, caller_err = validate_directory(args["cwd"], "cwd")
        if caller_err or caller_cwd is None:
            return None, None, None, caller_err or "Invalid `cwd`."
        if _stat_id(caller_cwd) != _stat_id(cwd):
            return (
                None,
                None,
                None,
                f"`cwd` ({caller_cwd}) does not match the directory bound to session {session_id} ({cwd}).",
            )

    validated_add_dirs: list[str] = []
    for idx, d in enumerate(record.additional_dirs):
        vdir, derr = validate_directory(d, f"session.additional_dirs[{idx}]")
        if derr or vdir is None:
            return None, None, None, derr or f"Session additional_dir[{idx}] is no longer valid."
        validated_add_dirs.append(vdir)

    model, model_err = _parse_model_arg(args, record.model)
    if model_err or model is None:
        return None, None, None, model_err or "Invalid `model`."

    effort_cfg, effort_err = _parse_reasoning_effort(args)
    if effort_err:
        return None, None, None, effort_err

    skip_git, skip_err = _parse_bool_arg(args, "skip_git_repo_check", True)
    if skip_err or skip_git is None:
        return None, None, None, skip_err or "Invalid `skip_git_repo_check`."

    timeout_seconds, timeout_err = _parse_timeout_arg(args, default=default_timeout)
    if timeout_err or timeout_seconds is None:
        return None, None, None, timeout_err or "Invalid `timeout_seconds`."

    codex_bin = resolve_codex_bin()
    if not codex_bin:
        return None, None, None, "Codex CLI binary not found on PATH or standard install locations."

    cmd = [codex_bin, "exec", "-C", cwd, "-s", record.sandbox]
    for d in validated_add_dirs:
        cmd.extend(["--add-dir", d])
    cmd.extend(["resume", "-m", model, "-c", 'approval_policy="never"', "--json"])
    if skip_git:
        cmd.append("--skip-git-repo-check")
    if _ignore_user_config_enabled():
        cmd.append("--ignore-user-config")
    if effort_cfg:
        cmd.extend(["-c", effort_cfg])
    cmd.extend(["--", session_id, "-"])

    run_holder: list[RunState] = []

    def _on_event(ev: dict[str, Any]) -> None:
        if progress_token is not None and (not run_holder or not run_holder[0].done_event.is_set()):
            send_progress(progress_token, ev["seq"], f"[{ev['kind']}] {ev['summary']}")

    run = RunState(
        run_id=uuid.uuid4().hex[:12],
        kind="reply",
        model=model,
        cwd=cwd,
        sandbox=record.sandbox,
        prompt_preview=prompt.strip().splitlines()[0][:240],
        timeout_seconds=timeout_seconds,
        additional_dirs=tuple(validated_add_dirs),
        session_id_hint=session_id,
        acc=StreamEventAccumulator(on_event=_on_event),
    )
    run_holder.append(run)
    return run, cmd, record, None


def _make_tool_response(text: str, *, is_error: bool, structured: dict[str, Any] | None = None) -> dict[str, Any]:
    if len(text) > 120000:
        text = text[:120000] + "\n… [truncated; inspect full output via Astra Monitor]"
    res: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }
    if structured is not None:
        res["structuredContent"] = structured
    return res


def tool_astra_execute(req_id: Any, args: dict[str, Any], progress_token: Any) -> dict[str, Any]:
    run, cmd, err = _build_execute_spec(args, progress_token=progress_token)
    if err or run is None or cmd is None:
        return _make_tool_response(err or "Invalid arguments.", is_error=True)
    _register_run(run, req_id=req_id)
    _execute_run(run, cmd, prompt=args["prompt"], require_session_id=True, req_id=req_id)
    structured = run.to_structured(compact=True)
    return _make_tool_response(
        format_run_markdown(structured),
        is_error=structured["status"] != "success",
        structured=structured,
    )


def tool_astra_reply(req_id: Any, args: dict[str, Any], progress_token: Any) -> dict[str, Any]:
    run, cmd, record, err = _build_reply_spec(args, progress_token=progress_token)
    if err or run is None or cmd is None or record is None:
        return _make_tool_response(err or "Invalid arguments.", is_error=True)
    _register_run(run, req_id=req_id)
    _execute_run(
        run,
        cmd,
        prompt=args["prompt"],
        require_session_id=False,
        session_lock=record.lock,
        req_id=req_id,
    )
    structured = run.to_structured(compact=True)
    return _make_tool_response(
        format_run_markdown(structured),
        is_error=structured["status"] != "success",
        structured=structured,
    )


def tool_astra_start(_req_id: Any, args: dict[str, Any], _progress_token: Any) -> dict[str, Any]:
    if args.get("session_id"):
        run, cmd, record, err = _build_reply_spec(args, default_timeout=MAX_TIMEOUT)
        if err or run is None or cmd is None or record is None:
            return _make_tool_response(err or "Invalid arguments.", is_error=True)
        require_sid = False
        sess_lock = record.lock
    else:
        run, cmd, err = _build_execute_spec(args, default_timeout=MAX_TIMEOUT)
        if err or run is None or cmd is None:
            return _make_tool_response(err or "Invalid arguments.", is_error=True)
        require_sid = True
        sess_lock = None

    _register_run(run)

    def _bg() -> None:
        try:
            _execute_run(run, cmd, prompt=args["prompt"], require_session_id=require_sid, session_lock=sess_lock)
        finally:
            with state_lock:
                worker_threads.discard(threading.current_thread())

    t = threading.Thread(target=_bg, daemon=False)
    with state_lock:
        worker_threads.add(t)
    t.start()
    structured = run.to_structured(compact=True)
    is_err = structured["status"] in ("failed", "cancelled", "timed_out", "incomplete")
    return _make_tool_response(format_run_markdown(structured), is_error=is_err, structured=structured)


def tool_astra_status(_req_id: Any, args: dict[str, Any], _progress_token: Any) -> dict[str, Any]:
    run_id = args.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        return _make_tool_response("`run_id` must be a non-empty string.", is_error=True)

    since_seq = args.get("since_seq", 0)
    if isinstance(since_seq, bool) or not isinstance(since_seq, int) or since_seq < 0:
        return _make_tool_response("`since_seq` must be a non-negative integer.", is_error=True)

    wait_seconds = args.get("wait_seconds", 0)
    if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, int) or wait_seconds < 0 or wait_seconds > 120:
        return _make_tool_response("`wait_seconds` must be an integer between 0 and 120.", is_error=True)

    with state_lock:
        run = run_registry.get(run_id.strip())
    if run is None:
        return _make_tool_response(f"Unknown `run_id`: {run_id}", is_error=True)

    if wait_seconds > 0 and not run.done_event.is_set():
        run.done_event.wait(timeout=wait_seconds)

    structured = run.to_structured(since_seq=since_seq, compact=True)
    is_err = structured["status"] in ("failed", "cancelled", "timed_out", "incomplete")
    return _make_tool_response(format_run_markdown(structured), is_error=is_err, structured=structured)


def tool_astra_cancel(_req_id: Any, args: dict[str, Any], _progress_token: Any) -> dict[str, Any]:
    run_id = args.get("run_id")
    if not isinstance(run_id, str) or not run_id.strip():
        return _make_tool_response("`run_id` must be a non-empty string.", is_error=True)
    with state_lock:
        run = run_registry.get(run_id.strip())
    if run is None:
        return _make_tool_response(f"Unknown `run_id`: {run_id}", is_error=True)

    if run.done_event.is_set():
        structured = run.to_structured(compact=True)
        return _make_tool_response(
            f"Run `{run.run_id}` already finished (status={structured['status']}).",
            is_error=False,
            structured=structured,
        )

    run.cancel_event.set()
    if run.proc is not None:
        _terminate_process_group(run.proc)
    finished = run.done_event.wait(timeout=5.0)
    structured = run.to_structured(compact=True)
    msg = (
        f"Cancelled run `{run.run_id}` (status={structured['status']})."
        if finished
        else f"Cancellation requested for `{run.run_id}` (current status={structured['status']})."
    )
    return _make_tool_response(msg, is_error=False, structured=structured)


def _select_runs(run_id: Any, *, allow_fallback: bool) -> tuple[list[RunState], RunState | None]:
    with state_lock:
        ordered = [run_registry[rid] for rid in reversed(run_order) if rid in run_registry]
    selected = None
    if isinstance(run_id, str) and run_id.strip():
        selected = next((r for r in ordered if r.run_id == run_id.strip()), None)
    elif allow_fallback and ordered:
        selected = next((r for r in ordered if r.status in ("running", "queued")), ordered[0])
    return ordered, selected


def tool_open_astra_monitor(_req_id: Any, args: dict[str, Any], _progress_token: Any) -> dict[str, Any]:
    ordered, selected = _select_runs(args.get("run_id"), allow_fallback=True)
    payload = {
        "mode": "monitor",
        "runs": [r.to_summary_row() for r in ordered[:25]],
        "active_run": selected.to_structured(compact=True) if selected else None,
    }
    summary = (
        f"Astra Monitor: {len(ordered)} recorded run(s)"
        + (f", active/latest `{selected.run_id}` ({selected.status})." if selected else ".")
    )
    return _make_tool_response(summary, is_error=False, structured=payload)


def tool_astra_app_snapshot(_req_id: Any, args: dict[str, Any], _progress_token: Any) -> dict[str, Any]:
    allow_fallback = bool(args.get("monitor", False))
    ordered, selected = _select_runs(args.get("run_id"), allow_fallback=allow_fallback)
    payload = {
        "runs": [r.to_summary_row() for r in ordered[:25]],
        "active_run": selected.to_structured(compact=False) if selected else None,
    }
    return _make_tool_response("ok", is_error=False, structured=payload)


def tool_astra_health(_req_id: Any, _args: dict[str, Any], _progress_token: Any) -> dict[str, Any]:
    codex_bin = resolve_codex_bin()
    exists = bool(codex_bin and os.path.isfile(codex_bin))
    executable = bool(codex_bin and exists and os.access(codex_bin, os.X_OK))
    version_ok = False
    version = "unknown"

    if executable and codex_bin:
        try:
            proc = subprocess.run(
                [codex_bin, "--version"],
                text=True,
                capture_output=True,
                env=build_env(),
                timeout=15,
            )
            version_ok = proc.returncode == 0
            version = (proc.stdout or proc.stderr).strip() or f"exit_code={proc.returncode}"
        except Exception as exc:
            version = f"error: {exc}"

    allowed_roots, roots_err = parse_allowed_roots()
    recursion_blocked = os.environ.get(RECURSION_ENV_VAR) == "1"
    with state_lock:
        active_count = sum(1 for r in run_registry.values() if r.status in ("running", "queued"))
    healthy = executable and version_ok and roots_err is None and not recursion_blocked
    info = {
        "healthy": healthy,
        "server_version": SERVER_VERSION,
        "codex_bin": codex_bin,
        "codex_exists": exists,
        "codex_executable": executable,
        "codex_version": version,
        "configured_default_model": DEFAULT_MODEL,
        "default_timeout_seconds": DEFAULT_TIMEOUT,
        "max_timeout_seconds": MAX_TIMEOUT,
        "max_concurrent_runs": MAX_CONCURRENT_RUNS,
        "active_runs": active_count,
        "ignore_user_config": _ignore_user_config_enabled(),
        "allowed_roots": allowed_roots,
        "allowed_roots_error": roots_err,
        "recursion_guard_active": recursion_blocked,
        "ui_app_available": _app_html_path().is_file(),
    }
    return _make_tool_response(json.dumps(info, indent=2), is_error=not healthy, structured=info)


INLINE_UI_META = {"ui": {"resourceUri": APP_URI}}
MONITOR_UI_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Astra Monitor"},
            {"type": "global", "title": "Astra Monitor"},
        ]
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}

TOOLS = [
    {
        "name": "astra_execute",
        "title": "Run Astra Execution",
        "description": (
            "Run a code-execution, refactoring, debugging, or review task with OpenAI Astra "
            f"(configured default: {DEFAULT_MODEL}) via the local Codex CLI. Streams live progress "
            "and returns reasoning highlights, command logs, git diff --stat, session_id, and structuredContent."
        ),
        "_meta": INLINE_UI_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Execution brief: objective, exact files, constraints, and verification commands.",
                },
                "cwd": {"type": "string", "description": "Absolute path to the workspace directory."},
                "model": {
                    "type": "string",
                    "description": f"Optional OpenAI model slug override (default: {DEFAULT_MODEL}).",
                    "default": DEFAULT_MODEL,
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write"],
                    "description": "Codex sandbox policy (default: workspace-write).",
                    "default": "workspace-write",
                },
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh"],
                    "description": "Optional reasoning effort override.",
                },
                "additional_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional additional writable absolute directories.",
                },
                "skip_git_repo_check": {"type": "boolean", "default": True},
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TIMEOUT,
                    "default": DEFAULT_TIMEOUT,
                },
            },
            "required": ["prompt", "cwd"],
        },
    },
    {
        "name": "astra_reply",
        "title": "Continue Astra Session",
        "description": (
            "Continue a bridge-issued Astra session by session_id, enforcing its bound workspace and sandbox."
        ),
        "_meta": INLINE_UI_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description": "Session UUID returned by astra_execute/astra_start."},
                "prompt": {"type": "string", "description": "Follow-up instructions or review feedback."},
                "cwd": {"type": "string", "description": "Optional absolute cwd (must match the session's bound cwd)."},
                "model": {"type": "string", "description": "Optional model override."},
                "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh"]},
                "skip_git_repo_check": {"type": "boolean", "default": True},
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TIMEOUT,
                    "default": DEFAULT_TIMEOUT,
                },
            },
            "required": ["session_id", "prompt"],
        },
    },
    {
        "name": "astra_start",
        "title": "Start Async Astra Run",
        "description": (
            "Start a non-blocking Astra run in the background and return run_id immediately. "
            "Ideal for long tasks (>150s) or when Gemini 4 wants to monitor progress incrementally via astra_status. "
            "Pass session_id to resume an existing bridge session asynchronously."
        ),
        "_meta": INLINE_UI_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "description": "Execution brief or follow-up prompt."},
                "cwd": {"type": "string", "description": "Absolute workspace path (required for new sessions)."},
                "session_id": {"type": "string", "description": "Optional existing session UUID to resume."},
                "model": {"type": "string", "default": DEFAULT_MODEL},
                "sandbox": {"type": "string", "enum": ["read-only", "workspace-write"], "default": "workspace-write"},
                "reasoning_effort": {"type": "string", "enum": ["low", "medium", "high", "xhigh"]},
                "additional_dirs": {"type": "array", "items": {"type": "string"}},
                "skip_git_repo_check": {"type": "boolean", "default": True},
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TIMEOUT,
                    "default": MAX_TIMEOUT,
                },
            },
            "required": ["prompt"],
        },
    },
    {
        "name": "astra_status",
        "title": "Check Astra Run Status",
        "description": (
            "Inspect live progress, incremental timeline events, commands, file changes, or final result of an async run_id."
        ),
        "_meta": INLINE_UI_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "description": "run_id returned by astra_start."},
                "since_seq": {"type": "integer", "minimum": 0, "default": 0, "description": "Only include timeline events after this seq."},
                "wait_seconds": {
                    "type": "integer",
                    "minimum": 0,
                    "maximum": 120,
                    "default": 0,
                    "description": "Optionally wait up to N seconds for the run to finish before returning.",
                },
            },
            "required": ["run_id"],
        },
    },
    {
        "name": "astra_cancel",
        "title": "Cancel Astra Run",
        "description": "Cancel an in-flight Astra run by run_id and terminate its process group.",
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string"}},
            "required": ["run_id"],
        },
    },
    {
        "name": "open_astra_monitor",
        "title": "Astra Monitor",
        "description": "Open the interactive Astra Monitor UI showing active and recent Astra runs, live commands, and diffs.",
        "_meta": MONITOR_UI_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string", "description": "Optional run_id to focus in the monitor."},
            },
        },
    },
    {
        "name": "astra_health",
        "title": "Astra Health Check",
        "description": "Verify local Codex CLI executability, version, active runs, and guardrails.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "astra_app_snapshot",
        "description": "App-only live snapshot poller for the Astra Executor UI.",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "monitor": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "astra_app_cancel",
        "description": "App-only cancel button handler for the Astra Executor UI.",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "properties": {"run_id": {"type": "string"}},
            "required": ["run_id"],
        },
    },
]

TOOL_HANDLERS = {
    "astra_execute": tool_astra_execute,
    "astra_reply": tool_astra_reply,
    "astra_start": tool_astra_start,
    "astra_status": tool_astra_status,
    "astra_cancel": tool_astra_cancel,
    "open_astra_monitor": tool_open_astra_monitor,
    "astra_health": tool_astra_health,
    "astra_app_snapshot": tool_astra_app_snapshot,
    "astra_app_cancel": tool_astra_cancel,
}


def _app_html_path() -> Path:
    override = os.environ.get("ASTRA_APP_HTML", "").strip()
    return Path(os.path.expanduser(override)) if override else DEFAULT_APP_HTML_PATH


def _read_app_html() -> tuple[str | None, str | None]:
    path = _app_html_path()
    if not path.is_file():
        return None, f"MCP App UI file not found: {path}"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"Failed to read MCP App UI: {exc}"
    if not text.strip():
        return None, f"MCP App UI file is empty: {path}"
    return text, None


def _valid_request_id(val: Any) -> bool:
    return isinstance(val, (str, int)) and not isinstance(val, bool)


def handle_tool_call(req_id: Any, params: dict[str, Any]) -> None:
    try:
        name = params.get("name")
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(name, str) or not name:
            send_error(req_id, -32602, "Tool `name` must be a non-empty string.")
            return
        if not isinstance(arguments, dict):
            send_error(req_id, -32602, "Tool `arguments` must be a JSON object.")
            return
        handler = TOOL_HANDLERS.get(name)
        if handler is None:
            send_error(req_id, -32602, f"Unknown tool: {name}")
            return
        meta = params.get("_meta")
        progress_token = meta.get("progressToken") if isinstance(meta, dict) else None
        result = handler(req_id, arguments, progress_token)
        send_result(req_id, result)
    except Exception as exc:
        log_err(f"Unhandled exception in worker for req_id={req_id!r}: {exc}")
        send_error(req_id, -32603, f"Internal server error: {exc}")


def handle_cancellation(params: Any) -> None:
    if not isinstance(params, dict):
        return
    target_id = params.get("requestId")
    if not _valid_request_id(target_id):
        return
    with state_lock:
        run = req_to_run.get(target_id)
    if run is not None:
        run.cancel_event.set()
        proc = run.proc
        if proc is not None:
            threading.Thread(target=_terminate_process_group, args=(proc,), daemon=True).start()


def dispatch_single(msg: Any) -> None:
    global connection_initialized

    if not isinstance(msg, dict):
        send_error(None, -32600, "Invalid Request: expected a JSON object.")
        return

    if msg.get("jsonrpc") != "2.0":
        req_id = msg.get("id") if _valid_request_id(msg.get("id")) else None
        send_error(req_id, -32600, "Invalid Request: `jsonrpc` must be '2.0'.")
        return

    method = msg.get("method")
    if not isinstance(method, str) or not method:
        req_id = msg.get("id") if _valid_request_id(msg.get("id")) else None
        send_error(req_id, -32600, "Invalid Request: `method` must be a non-empty string.")
        return

    has_id = "id" in msg
    req_id = msg.get("id")
    if has_id and not _valid_request_id(req_id):
        send_error(None, -32600, "Invalid Request: `id` must be a string or integer.")
        return

    params = msg.get("params")
    if params is not None and not isinstance(params, dict):
        if has_id:
            send_error(req_id, -32602, "Invalid params: expected a JSON object.")
        return
    params_dict: dict[str, Any] = params or {}

    if not has_id:
        if method == "notifications/cancelled":
            handle_cancellation(params_dict)
        return

    if method == "initialize":
        client_version = params_dict.get("protocolVersion")
        if not isinstance(client_version, str) or not client_version.strip():
            send_error(req_id, -32602, "Invalid params: `protocolVersion` is required.")
            return
        proto = (
            client_version
            if client_version in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        with state_lock:
            connection_initialized = True
        send_result(
            req_id,
            {
                "protocolVersion": proto,
                "capabilities": {"tools": {}, "resources": {}, "logging": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )
        return

    if method == "ping":
        send_result(req_id, {})
        return

    with state_lock:
        is_ready = connection_initialized
    if not is_ready:
        send_error(req_id, -32002, "Server not initialized. Call `initialize` first.")
        return

    if method == "tools/list":
        send_result(req_id, {"tools": TOOLS})
        return

    if method == "resources/list":
        resources = []
        if _app_html_path().is_file():
            resources.append(
                {
                    "uri": APP_URI,
                    "name": "Astra Executor Monitor",
                    "description": "Live interactive UI for OpenAI Astra runs, commands, reasoning, and file diffs.",
                    "mimeType": APP_MIME,
                    "_meta": {"ui": {"prefersBorder": False}},
                }
            )
        send_result(req_id, {"resources": resources})
        return

    if method == "resources/read":
        uri = params_dict.get("uri")
        if uri != APP_URI:
            send_error(req_id, -32602, f"Unknown resource URI: {uri}")
            return
        html, err = _read_app_html()
        if err or html is None:
            send_error(req_id, -32603, err or "Failed to load UI resource.")
            return
        send_result(
            req_id,
            {
                "contents": [
                    {
                        "uri": APP_URI,
                        "mimeType": APP_MIME,
                        "text": html,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            },
        )
        return

    if method == "prompts/list":
        send_result(req_id, {"prompts": []})
        return

    if method == "logging/setLevel":
        send_result(req_id, {})
        return

    if method == "tools/call":
        def _runner() -> None:
            try:
                handle_tool_call(req_id, params_dict)
            finally:
                with state_lock:
                    worker_threads.discard(threading.current_thread())

        worker = threading.Thread(target=_runner, daemon=False)
        with state_lock:
            worker_threads.add(worker)
        worker.start()
        return

    send_error(req_id, -32601, f"Method not found: {method}")


def shutdown_all() -> None:
    shutdown_event.set()
    with state_lock:
        runs = list(run_registry.values())
        workers = list(worker_threads)
    for run in runs:
        if not run.done_event.is_set():
            run.cancel_event.set()
            if run.proc is not None:
                _terminate_process_group(run.proc)
    for worker in workers:
        worker.join(timeout=5.0)


def main() -> int:
    try:
        while True:
            raw_bytes = sys.stdin.buffer.readline(MAX_INPUT_LINE_BYTES + 1)
            if not raw_bytes:
                break
            if len(raw_bytes) > MAX_INPUT_LINE_BYTES and not raw_bytes.endswith(b"\n"):
                while True:
                    chunk = sys.stdin.buffer.readline(65536)
                    if not chunk or chunk.endswith(b"\n"):
                        break
                send_error(None, -32600, f"Request exceeds maximum line size ({MAX_INPUT_LINE_BYTES} bytes).")
                continue
            line = raw_bytes.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except (json.JSONDecodeError, ValueError, RecursionError) as exc:
                send_error(None, -32700, f"Parse error: {exc}")
                continue

            if isinstance(payload, list):
                send_error(None, -32600, "Invalid Request: JSON-RPC batching is not supported.")
                continue

            dispatch_single(payload)
    finally:
        shutdown_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
