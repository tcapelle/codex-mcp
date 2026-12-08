#!/usr/bin/env python3
"""Hardened zero-dependency MCP stdio server wrapping OpenAI Codex CLI for Astra execution.

Exposes three MCP tools over newline-delimited JSON-RPC 2.0:
  - astra_execute: Start a new OpenAI Astra session via `codex exec --json`.
  - astra_reply:   Continue a bridge-issued session via `codex exec ... resume --json`.
  - astra_health:  Verify local Codex CLI executability, version, and configured defaults.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any

SERVER_NAME = "astra-executor-codex"
SERVER_VERSION = "1.1.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = {"2024-11-05", "2025-03-26", "2025-06-18"}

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
MAX_COMMANDS_RETAINED = 30
MAX_FILE_CHANGES_RETAINED = 50
MAX_NON_JSON_RETAINED = 20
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
    if val < minimum or val > maximum:
        return default
    return val


DEFAULT_TIMEOUT = _parse_positive_int_env("ASTRA_DEFAULT_TIMEOUT", 150, minimum=5, maximum=900)
MAX_TIMEOUT = _parse_positive_int_env("ASTRA_MAX_TIMEOUT", 900, minimum=DEFAULT_TIMEOUT, maximum=3600)
MAX_CONCURRENT_RUNS = _parse_positive_int_env("ASTRA_MAX_CONCURRENT_RUNS", 4, minimum=1, maximum=32)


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
    if anc_id is None:
        return False
    return anc_id in _ancestor_ids(candidate)


def _is_strict_ancestor(candidate: str, target: str) -> bool:
    cand_id = _stat_id(candidate)
    if cand_id is None or not os.path.exists(target):
        return False
    target_ancs = _ancestor_ids(target)
    return cand_id in target_ancs[1:]


HOME_REAL = os.path.realpath(os.path.expanduser("~"))
GEMINI_DIR = os.path.realpath(os.path.join(HOME_REAL, ".gemini"))
ALLOWED_GEMINI_WORKTREES = os.path.realpath(
    os.path.join(HOME_REAL, ".gemini", "antigravity", "worktrees")
)

BLOCKED_EXACT_DIRS = (
    os.path.realpath("/"),
    HOME_REAL,
)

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
        is_gemini_entry = _stat_id(blocked) == _stat_id(GEMINI_DIR)
        if is_gemini_entry and in_allowed_worktrees:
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
        expanded = os.path.realpath(os.path.expanduser(configured))
        return expanded
    search_parts: list[str] = []
    existing_path = os.environ.get("PATH", "")
    for part in existing_path.split(":"):
        if part and part not in search_parts:
            search_parts.append(part)
    for extra in STANDARD_BIN_DIRS:
        if extra and extra not in search_parts and os.path.isdir(extra):
            search_parts.append(extra)
    return shutil.which("codex", path=":".join(search_parts))


def build_env() -> dict[str, str]:
    env: dict[str, str] = {}
    for key in ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val

    existing = env.get("PATH", "")
    parts = [p for p in existing.split(":") if p]
    for extra in STANDARD_BIN_DIRS:
        if extra and extra not in parts and os.path.isdir(extra):
            parts.append(extra)
    env["PATH"] = ":".join(parts)
    env["NO_COLOR"] = "1"
    env[RECURSION_ENV_VAR] = "1"
    return env


@dataclass
class SessionRecord:
    session_id: str
    cwd: str
    additional_dirs: tuple[str, ...]
    sandbox: str
    model: str
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class ActiveRun:
    req_id: Any
    proc: subprocess.Popen[bytes]
    cancel_event: threading.Event


write_lock = threading.Lock()
state_lock = threading.Lock()
session_registry: dict[str, SessionRecord] = {}
active_runs: dict[Any, ActiveRun] = {}
run_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_RUNS)
worker_threads: set[threading.Thread] = set()
shutdown_event = threading.Event()
connection_initialized = False
negotiated_protocol_version = DEFAULT_PROTOCOL_VERSION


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


class StreamEventAccumulator:
    """Incrementally parses LF-delimited Codex JSONL output with bounded memory."""

    def __init__(self) -> None:
        self.session_id: str | None = None
        self.turn_started: bool = False
        self.turn_completed: bool = False
        self.turn_failed: bool = False
        self.final_message: str = ""
        self.message_count: int = 0
        self.commands_run: deque[dict[str, Any]] = deque(maxlen=MAX_COMMANDS_RETAINED)
        self.total_commands: int = 0
        self.failed_commands: int = 0
        self.file_changes: deque[Any] = deque(maxlen=MAX_FILE_CHANGES_RETAINED)
        self.total_file_changes: int = 0
        self.errors: list[str] = []
        self.usage: dict[str, Any] | None = None
        self.non_json_lines: deque[str] = deque(maxlen=MAX_NON_JSON_RETAINED)
        self.total_non_json_lines: int = 0
        self.stdout_truncated: bool = False
        self.partial_trailing_record: bool = False

    def feed_line(self, raw_line: str) -> None:
        line = raw_line.rstrip("\r").strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            self.total_non_json_lines += 1
            self.non_json_lines.append(line[:500])
            return

        if not isinstance(event, dict):
            self.total_non_json_lines += 1
            self.non_json_lines.append(line[:500])
            return

        etype = event.get("type")
        if etype == "thread.started":
            tid = event.get("thread_id")
            if isinstance(tid, str) and UUID_RE.match(tid.strip()):
                self.session_id = tid.strip()
        elif etype == "turn.started":
            self.turn_started = True
        elif etype == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict):
                return
            itype = item.get("type")
            if itype == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    self.message_count += 1
                    self.final_message = text.strip()
            elif itype == "command_execution":
                self.total_commands += 1
                exit_code = item.get("exit_code")
                if isinstance(exit_code, int) and exit_code != 0:
                    self.failed_commands += 1
                self.commands_run.append(
                    {
                        "command": str(item.get("command") or "")[:300],
                        "exit_code": exit_code,
                        "status": item.get("status"),
                    }
                )
            elif itype == "file_change":
                changes = item.get("changes")
                if isinstance(changes, list):
                    for ch in changes:
                        self.total_file_changes += 1
                        self.file_changes.append(ch)
                else:
                    self.total_file_changes += 1
                    self.file_changes.append(item)
            elif itype == "error":
                msg = item.get("message") or item.get("text") or json.dumps(item)
                if len(self.errors) < 50:
                    self.errors.append(str(msg)[:1000])
        elif etype == "turn.completed":
            self.turn_completed = True
            if isinstance(event.get("usage"), dict):
                self.usage = event["usage"]
        elif etype in ("turn.failed", "error"):
            if etype == "turn.failed":
                self.turn_failed = True
            err_obj = event.get("error")
            if isinstance(err_obj, dict):
                msg = str(err_obj.get("message") or json.dumps(err_obj))
            elif event.get("message"):
                msg = str(event["message"])
            else:
                msg = json.dumps(event)
            if len(self.errors) < 50:
                self.errors.append(msg[:1000])

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turn_started": self.turn_started,
            "turn_completed": self.turn_completed,
            "turn_failed": self.turn_failed,
            "final_message": self.final_message,
            "message_count": self.message_count,
            "commands_run": list(self.commands_run),
            "total_commands": self.total_commands,
            "failed_commands": self.failed_commands,
            "file_changes": list(self.file_changes),
            "total_file_changes": self.total_file_changes,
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
    return acc.to_dict()


def format_execution_report(
    *,
    ok: bool,
    status_label: str,
    model: str,
    cwd: str,
    sandbox: str,
    exit_code: int | None,
    elapsed_s: float,
    parsed: dict[str, Any],
    stderr_text: str,
    stderr_truncated: bool,
) -> str:
    lines: list[str] = []
    lines.append(
        f"Status: {status_label} (exit_code={exit_code}, turn_completed={parsed.get('turn_completed')}, "
        f"elapsed={elapsed_s:.1f}s)"
    )
    lines.append(f"Model: {model}")
    if parsed.get("session_id"):
        lines.append(f"Session ID: {parsed['session_id']}")
    lines.append(f"CWD: {cwd}")
    lines.append(f"Sandbox: {sandbox}")

    usage = parsed.get("usage")
    if isinstance(usage, dict):
        lines.append(
            "Usage: "
            f"input={usage.get('input_tokens', 0)}, "
            f"cached={usage.get('cached_input_tokens', 0)}, "
            f"output={usage.get('output_tokens', 0)}, "
            f"reasoning={usage.get('reasoning_output_tokens', 0)}"
        )

    if parsed.get("failed_commands"):
        lines.append(
            f"Warning: {parsed['failed_commands']} of {parsed.get('total_commands', 0)} "
            "command(s) exited non-zero during this turn."
        )

    file_changes = parsed.get("file_changes") or []
    total_fc = parsed.get("total_file_changes", len(file_changes))
    if file_changes:
        header = "\n### File Changes"
        if total_fc > len(file_changes):
            header += f" (showing last {len(file_changes)} of {total_fc})"
        lines.append(header)
        for fc in file_changes:
            if isinstance(fc, dict):
                path = fc.get("path") or fc.get("file") or json.dumps(fc)
                kind = fc.get("kind") or fc.get("type") or "modified"
                lines.append(f"- [{kind}] {path}")
            else:
                lines.append(f"- {fc}")

    commands_run = parsed.get("commands_run") or []
    total_cmd = parsed.get("total_commands", len(commands_run))
    if commands_run:
        header = "\n### Commands Executed"
        if total_cmd > len(commands_run):
            header += f" (showing last {len(commands_run)} of {total_cmd})"
        lines.append(header)
        for cmd in commands_run:
            lines.append(
                f"- `{cmd.get('command')}` (exit={cmd.get('exit_code')}, status={cmd.get('status')})"
            )

    errors = parsed.get("errors") or []
    if errors:
        lines.append("\n### Errors")
        for err in errors:
            lines.append(f"- {err}")

    if parsed.get("stdout_truncated"):
        lines.append(f"\n### Truncation Notice\n- stdout exceeded {MAX_STDOUT_BYTES} byte cap; tail events omitted.")
    if parsed.get("partial_trailing_record"):
        lines.append("- Final stdout JSONL record was truncated before newline.")

    final_message = parsed.get("final_message") or ""
    lines.append("\n### Astra Response")
    lines.append(final_message if final_message else "(no final assistant message emitted)")

    non_json = parsed.get("non_json_lines") or []
    if not ok and non_json:
        total_nj = parsed.get("total_non_json_lines", len(non_json))
        lines.append(f"\n### Non-JSON Stdout Diagnostics (showing last {len(non_json)} of {total_nj})")
        lines.extend(non_json)

    if not ok and stderr_text.strip():
        tail = stderr_text.strip()[-3000:]
        suffix = " (truncated)" if stderr_truncated else ""
        lines.append(f"\n### Stderr (tail{suffix})")
        lines.append(tail)

    return "\n".join(lines)


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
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
    try:
        while True:
            chunk = pipe.read(8192)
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
                except json.JSONDecodeError:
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


def run_codex(
    cmd: list[str],
    *,
    req_id: Any,
    prompt: str,
    cwd: str,
    timeout_seconds: int,
    model: str,
    sandbox: str,
    require_session_id: bool,
) -> tuple[str, bool, dict[str, Any]]:
    if os.environ.get(RECURSION_ENV_VAR) == "1":
        return "Refusing nested execution: ASTRA_MCP_ACTIVE is already set (recursion guard).", True, {}

    codex_bin = cmd[0]
    if not (os.path.isfile(codex_bin) and os.access(codex_bin, os.X_OK)):
        return f"Codex CLI binary is missing or not executable: {codex_bin}", True, {}
    if not os.path.isdir(cwd):
        return f"Working directory does not exist: {cwd}", True, {}

    acquired = run_semaphore.acquire(blocking=False)
    if not acquired:
        return (
            f"Concurrency limit reached ({MAX_CONCURRENT_RUNS} active Astra runs). "
            "Wait for an active run to finish and retry.",
            True,
            {},
        )

    cancel_event = threading.Event()
    start = time.monotonic()
    proc: subprocess.Popen[bytes] | None = None
    acc = StreamEventAccumulator()
    stderr_box: dict[str, Any] = {"text": "", "truncated": False}
    timed_out = False
    cancelled = False

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=build_env(),
            start_new_session=True,
        )
        with state_lock:
            active_runs[req_id] = ActiveRun(req_id=req_id, proc=proc, cancel_event=cancel_event)

        stdout_t = threading.Thread(target=_drain_stdout, args=(proc.stdout, acc), daemon=True)
        stderr_t = threading.Thread(target=_drain_stderr, args=(proc.stderr, stderr_box), daemon=True)
        stdout_t.start()
        stderr_t.start()

        assert proc.stdin is not None
        try:
            proc.stdin.write(prompt.encode("utf-8"))
            proc.stdin.close()
        except BrokenPipeError:
            pass

        deadline = start + timeout_seconds
        while True:
            if cancel_event.is_set() or shutdown_event.is_set():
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

        if cancel_event.is_set() or shutdown_event.is_set():
            cancelled = True

        stdout_t.join(timeout=5.0)
        stderr_t.join(timeout=5.0)
        exit_code = proc.poll()
    except Exception as exc:
        if proc is not None:
            _terminate_process_group(proc)
        return f"Failed to invoke Codex CLI: {exc}", True, {}
    finally:
        with state_lock:
            active_runs.pop(req_id, None)
        run_semaphore.release()

    elapsed = time.monotonic() - start
    parsed = acc.to_dict()
    if cancelled:
        parsed["errors"].append("Execution cancelled by client or server shutdown.")
    elif timed_out:
        parsed["errors"].append(f"Timed out after {timeout_seconds}s.")

    ok = (
        not cancelled
        and not timed_out
        and exit_code == 0
        and parsed["turn_completed"]
        and not parsed["turn_failed"]
        and not parsed["errors"]
        and (not require_session_id or bool(parsed["session_id"]))
    )

    if cancelled:
        status_label = "CANCELLED"
    elif timed_out:
        status_label = "TIMED_OUT"
    elif ok:
        status_label = "SUCCESS"
    elif exit_code == 0 and not parsed["turn_completed"]:
        parsed["errors"].append("Codex exited 0 without emitting a terminal turn.completed event.")
        status_label = "INCOMPLETE"
    elif exit_code == 0 and require_session_id and not parsed["session_id"]:
        parsed["errors"].append("Codex exited 0 without emitting a valid thread_id.")
        status_label = "INCOMPLETE"
    else:
        status_label = "FAILED"

    text = format_execution_report(
        ok=ok,
        status_label=status_label,
        model=model,
        cwd=cwd,
        sandbox=sandbox,
        exit_code=exit_code,
        elapsed_s=elapsed,
        parsed=parsed,
        stderr_text=stderr_box["text"],
        stderr_truncated=stderr_box["truncated"],
    )
    return text, not ok, parsed


def _parse_bool_arg(args: dict[str, Any], key: str, default: bool) -> tuple[bool | None, str | None]:
    if key not in args or args[key] is None:
        return default, None
    val = args[key]
    if not isinstance(val, bool):
        return None, f"`{key}` must be a boolean."
    return val, None


def _parse_timeout_arg(args: dict[str, Any]) -> tuple[int | None, str | None]:
    if "timeout_seconds" not in args or args["timeout_seconds"] is None:
        return DEFAULT_TIMEOUT, None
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
        allowed = ", ".join(REASONING_EFFORT_CONFIG.keys())
        return None, f"`reasoning_effort` must be one of: {allowed}."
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


def tool_astra_execute(req_id: Any, args: dict[str, Any]) -> tuple[str, bool]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return "`prompt` must be a non-empty string.", True

    cwd, cwd_err = validate_directory(args.get("cwd"), "cwd")
    if cwd_err or cwd is None:
        return cwd_err or "Invalid `cwd`.", True

    model, model_err = _parse_model_arg(args, DEFAULT_MODEL)
    if model_err or model is None:
        return model_err or "Invalid `model`.", True

    sandbox_raw = args.get("sandbox", "workspace-write")
    if not isinstance(sandbox_raw, str) or sandbox_raw not in ALLOWED_SANDBOXES:
        return (
            f"Invalid or disallowed `sandbox`: {sandbox_raw!r} (allowed: {', '.join(ALLOWED_SANDBOXES)}).",
            True,
        )
    sandbox = sandbox_raw

    effort_cfg, effort_err = _parse_reasoning_effort(args)
    if effort_err:
        return effort_err, True

    skip_git, skip_err = _parse_bool_arg(args, "skip_git_repo_check", True)
    if skip_err or skip_git is None:
        return skip_err or "Invalid `skip_git_repo_check`.", True

    timeout_seconds, timeout_err = _parse_timeout_arg(args)
    if timeout_err or timeout_seconds is None:
        return timeout_err or "Invalid `timeout_seconds`.", True

    additional_dirs_raw = args.get("additional_dirs")
    validated_add_dirs: list[str] = []
    if additional_dirs_raw is not None:
        if not isinstance(additional_dirs_raw, list):
            return "`additional_dirs` must be an array of absolute directory paths.", True
        for idx, d in enumerate(additional_dirs_raw):
            vdir, derr = validate_directory(d, f"additional_dirs[{idx}]")
            if derr or vdir is None:
                return derr or f"Invalid additional_dirs[{idx}].", True
            validated_add_dirs.append(vdir)

    codex_bin = resolve_codex_bin()
    if not codex_bin:
        return "Codex CLI binary not found on PATH or standard install locations.", True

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

    text, is_error, parsed = run_codex(
        cmd,
        req_id=req_id,
        prompt=prompt,
        cwd=cwd,
        timeout_seconds=timeout_seconds,
        model=model,
        sandbox=sandbox,
        require_session_id=True,
    )

    sid = parsed.get("session_id")
    if isinstance(sid, str) and UUID_RE.match(sid):
        with state_lock:
            session_registry[sid] = SessionRecord(
                session_id=sid,
                cwd=cwd,
                additional_dirs=tuple(validated_add_dirs),
                sandbox=sandbox,
                model=model,
            )

    return text, is_error


def tool_astra_reply(req_id: Any, args: dict[str, Any]) -> tuple[str, bool]:
    session_id_raw = args.get("session_id")
    if not isinstance(session_id_raw, str) or not UUID_RE.match(session_id_raw.strip()):
        return "`session_id` must be a valid session UUID returned by `astra_execute`.", True
    session_id = session_id_raw.strip()

    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return "`prompt` must be a non-empty string.", True

    with state_lock:
        record = session_registry.get(session_id)
    if record is None:
        return (
            f"Unknown or foreign `session_id`: {session_id}. "
            "`astra_reply` can only resume sessions created by this bridge.",
            True,
        )

    cwd, cwd_err = validate_directory(record.cwd, "session.cwd")
    if cwd_err or cwd is None:
        return cwd_err or "Session `cwd` is no longer valid.", True

    if "cwd" in args and args["cwd"] is not None:
        caller_cwd, caller_err = validate_directory(args["cwd"], "cwd")
        if caller_err or caller_cwd is None:
            return caller_err or "Invalid `cwd`.", True
        if _stat_id(caller_cwd) != _stat_id(cwd):
            return (
                f"`cwd` ({caller_cwd}) does not match the directory bound to session {session_id} ({cwd}).",
                True,
            )

    validated_add_dirs: list[str] = []
    for idx, d in enumerate(record.additional_dirs):
        vdir, derr = validate_directory(d, f"session.additional_dirs[{idx}]")
        if derr or vdir is None:
            return derr or f"Session additional_dir[{idx}] is no longer valid.", True
        validated_add_dirs.append(vdir)

    model, model_err = _parse_model_arg(args, record.model)
    if model_err or model is None:
        return model_err or "Invalid `model`.", True

    effort_cfg, effort_err = _parse_reasoning_effort(args)
    if effort_err:
        return effort_err, True

    skip_git, skip_err = _parse_bool_arg(args, "skip_git_repo_check", True)
    if skip_err or skip_git is None:
        return skip_err or "Invalid `skip_git_repo_check`.", True

    timeout_seconds, timeout_err = _parse_timeout_arg(args)
    if timeout_err or timeout_seconds is None:
        return timeout_err or "Invalid `timeout_seconds`.", True

    codex_bin = resolve_codex_bin()
    if not codex_bin:
        return "Codex CLI binary not found on PATH or standard install locations.", True

    cmd = [
        codex_bin,
        "exec",
        "-C",
        cwd,
        "-s",
        record.sandbox,
    ]
    for d in validated_add_dirs:
        cmd.extend(["--add-dir", d])
    cmd.extend(
        [
            "resume",
            "-m",
            model,
            "-c",
            'approval_policy="never"',
            "--json",
        ]
    )
    if skip_git:
        cmd.append("--skip-git-repo-check")
    if _ignore_user_config_enabled():
        cmd.append("--ignore-user-config")
    if effort_cfg:
        cmd.extend(["-c", effort_cfg])
    cmd.extend(["--", session_id, "-"])

    with record.lock:
        text, is_error, _parsed = run_codex(
            cmd,
            req_id=req_id,
            prompt=prompt,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            model=model,
            sandbox=record.sandbox,
            require_session_id=False,
        )
    return text, is_error


def tool_astra_health(_req_id: Any, _args: dict[str, Any]) -> tuple[str, bool]:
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

    healthy = executable and version_ok and roots_err is None and not recursion_blocked
    info = {
        "healthy": healthy,
        "codex_bin": codex_bin,
        "codex_exists": exists,
        "codex_executable": executable,
        "codex_version": version,
        "configured_default_model": DEFAULT_MODEL,
        "default_timeout_seconds": DEFAULT_TIMEOUT,
        "max_timeout_seconds": MAX_TIMEOUT,
        "max_concurrent_runs": MAX_CONCURRENT_RUNS,
        "ignore_user_config": _ignore_user_config_enabled(),
        "allowed_roots": allowed_roots,
        "allowed_roots_error": roots_err,
        "recursion_guard_active": recursion_blocked,
    }
    return json.dumps(info, indent=2), not healthy


TOOLS = [
    {
        "name": "astra_execute",
        "description": (
            "Run a new code-execution, refactoring, debugging, or verification task with "
            f"OpenAI Astra (configured default: {DEFAULT_MODEL}) via the local Codex CLI. "
            "Returns a session_id bound to the validated workspace and sandbox so you can "
            "continue the same stateful thread with astra_reply."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": (
                        "Complete execution brief: objective, exact file paths, constraints, "
                        "acceptance criteria, and verification commands for Astra to run."
                    ),
                },
                "cwd": {
                    "type": "string",
                    "description": "Absolute path to the workspace or worktree directory.",
                },
                "model": {
                    "type": "string",
                    "description": f"Optional OpenAI model slug override (default: {DEFAULT_MODEL}).",
                    "default": DEFAULT_MODEL,
                },
                "sandbox": {
                    "type": "string",
                    "enum": ["read-only", "workspace-write"],
                    "description": "Codex sandbox policy (default: workspace-write; danger-full-access is disallowed).",
                    "default": "workspace-write",
                },
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh"],
                    "description": "Optional reasoning effort override for Astra.",
                },
                "additional_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional additional writable absolute directories (--add-dir).",
                },
                "skip_git_repo_check": {
                    "type": "boolean",
                    "description": "Allow running outside a standard git repo check (default: true).",
                    "default": True,
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TIMEOUT,
                    "description": f"Execution timeout in seconds (default: {DEFAULT_TIMEOUT}, max: {MAX_TIMEOUT}).",
                    "default": DEFAULT_TIMEOUT,
                },
            },
            "required": ["prompt", "cwd"],
        },
    },
    {
        "name": "astra_reply",
        "description": (
            "Continue an existing bridge-issued OpenAI Astra session using the session_id "
            "returned by astra_execute. Enforces the original workspace and sandbox policy."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {
                    "type": "string",
                    "description": "Session/thread UUID previously returned by astra_execute.",
                },
                "prompt": {
                    "type": "string",
                    "description": "Follow-up instructions, review findings, or failing test logs.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional absolute working directory; if provided, must match the session's bound cwd.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional OpenAI model slug override (defaults to the session's model).",
                },
                "reasoning_effort": {
                    "type": "string",
                    "enum": ["low", "medium", "high", "xhigh"],
                    "description": "Optional reasoning effort override for this turn.",
                },
                "skip_git_repo_check": {
                    "type": "boolean",
                    "description": "Allow running outside a standard git repo check (default: true).",
                    "default": True,
                },
                "timeout_seconds": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": MAX_TIMEOUT,
                    "description": f"Execution timeout in seconds (default: {DEFAULT_TIMEOUT}, max: {MAX_TIMEOUT}).",
                    "default": DEFAULT_TIMEOUT,
                },
            },
            "required": ["session_id", "prompt"],
        },
    },
    {
        "name": "astra_health",
        "description": "Verify the local Codex CLI binary executability, version, guardrails, and configured default model.",
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]

TOOL_HANDLERS = {
    "astra_execute": tool_astra_execute,
    "astra_reply": tool_astra_reply,
    "astra_health": tool_astra_health,
}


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
        text, is_error = handler(req_id, arguments)
        send_result(
            req_id,
            {
                "content": [{"type": "text", "text": text}],
                "isError": is_error,
            },
        )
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
        run = active_runs.get(target_id)
    if run is not None:
        run.cancel_event.set()
        _terminate_process_group(run.proc)


def dispatch_single(msg: Any) -> None:
    global connection_initialized, negotiated_protocol_version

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
        elif method == "notifications/initialized":
            with state_lock:
                connection_initialized = True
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
            negotiated_protocol_version = proto
            connection_initialized = True
        send_result(
            req_id,
            {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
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
        send_result(req_id, {"resources": []})
        return

    if method == "prompts/list":
        send_result(req_id, {"prompts": []})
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
        runs = list(active_runs.values())
        workers = list(worker_threads)
    for run in runs:
        run.cancel_event.set()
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
                # Drain remainder of oversized line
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
            except json.JSONDecodeError as exc:
                send_error(None, -32700, f"Parse error: {exc}")
                continue

            if isinstance(payload, list):
                with state_lock:
                    proto = negotiated_protocol_version
                if proto != "2025-03-26" or len(payload) == 0:
                    send_error(None, -32600, "Invalid Request: JSON-RPC batching is not enabled for this protocol version.")
                    continue
                for item in payload:
                    dispatch_single(item)
                continue

            dispatch_single(payload)
    finally:
        shutdown_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
