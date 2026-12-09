"""Codex CLI command construction, process-group lifecycle, and run/session state."""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass, field
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Callable
import uuid

from .config import (
    ALLOWED_SANDBOXES,
    KILL_GRACE_SECONDS,
    MAX_RUNS_RETAINED,
    MAX_SESSIONS_RETAINED,
    MAX_STDERR_BYTES,
    MAX_STDOUT_BYTES,
    RECURSION_ENV_VAR,
    ServerConfig,
    UUID_RE,
    augmented_path,
    build_env,
    parse_bool_arg,
    parse_model_arg,
    parse_reasoning_effort,
    parse_timeout_arg,
    resolve_codex_bin,
    stat_id,
    validate_directory,
)
from .events import RunState, StreamEventAccumulator


@dataclass(slots=True)
class SessionRecord:
    session_id: str
    cwd: str
    additional_dirs: tuple[str, ...]
    sandbox: str
    model: str | None
    lock: threading.Lock = field(default_factory=threading.Lock)


class BridgeState:
    """Encapsulates active runs, session policy bindings, and concurrency limits."""

    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self.sessions: OrderedDict[str, SessionRecord] = OrderedDict()
        self.runs: dict[str, RunState] = {}
        self.run_order: deque[str] = deque()
        self.req_to_run: dict[Any, RunState] = {}
        self.semaphore = threading.BoundedSemaphore(config.max_concurrent_runs)
        self.shutdown_event = threading.Event()

    def register_run(self, run: RunState, req_id: Any | None = None) -> None:
        with self._lock:
            self.runs[run.run_id] = run
            self.run_order.append(run.run_id)
            if len(self.run_order) > MAX_RUNS_RETAINED:
                for rid in list(self.run_order):
                    if len(self.run_order) <= MAX_RUNS_RETAINED:
                        break
                    candidate = self.runs.get(rid)
                    if candidate is not None and candidate.done_event.is_set():
                        self.run_order.remove(rid)
                        self.runs.pop(rid, None)
            if req_id is not None:
                self.req_to_run[req_id] = run

    def clear_request(self, req_id: Any) -> None:
        with self._lock:
            self.req_to_run.pop(req_id, None)

    def register_session(self, record: SessionRecord) -> None:
        with self._lock:
            self.sessions[record.session_id] = record
            self.sessions.move_to_end(record.session_id)
            while len(self.sessions) > MAX_SESSIONS_RETAINED:
                self.sessions.popitem(last=False)

    def get_session(self, session_id: str) -> SessionRecord | None:
        with self._lock:
            record = self.sessions.get(session_id)
            if record is not None:
                self.sessions.move_to_end(session_id)
            return record

    def get_run(self, run_id: str) -> RunState | None:
        with self._lock:
            return self.runs.get(run_id)

    def get_run_for_request(self, req_id: Any) -> RunState | None:
        with self._lock:
            return self.req_to_run.get(req_id)

    def active_run_count(self) -> int:
        with self._lock:
            return sum(1 for r in self.runs.values() if r.is_active())

    def select_runs(
        self, run_id: Any = None, *, allow_fallback: bool
    ) -> tuple[list[RunState], RunState | None]:
        with self._lock:
            ordered = [self.runs[rid] for rid in reversed(self.run_order) if rid in self.runs]
        selected = None
        if isinstance(run_id, str) and run_id.strip():
            target = run_id.strip()
            selected = next((r for r in ordered if r.run_id == target), None)
        elif allow_fallback and ordered:
            selected = next((r for r in ordered if r.is_active()), ordered[0])
        return ordered, selected

    def cancel_run(self, run: RunState) -> None:
        run.cancel_event.set()
        proc = run.get_proc()
        if proc is not None:
            terminate_process_group(proc)

    def shutdown_runs(self) -> None:
        self.shutdown_event.set()
        with self._lock:
            runs = list(self.runs.values())
        for run in runs:
            if not run.done_event.is_set():
                self.cancel_run(run)


def _pgroup_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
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


def _drain_stdout(
    pipe: Any, acc: StreamEventAccumulator, on_activity: Callable[[], None] | None = None
) -> None:
    total_bytes = 0
    truncated = False
    buf = bytearray()
    reader = getattr(pipe, "read1", pipe.read)
    try:
        while True:
            chunk = reader(8192)
            if not chunk:
                break
            if on_activity is not None:
                on_activity()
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
                    truncated = True
                    acc.mark_truncated()
            else:
                truncated = True
                acc.mark_truncated()
        if buf:
            text = bytes(buf).decode("utf-8", errors="replace")
            if truncated:
                acc.mark_truncated(partial_trailing=True)
            else:
                try:
                    json.loads(text)
                    acc.feed_line(text)
                except (json.JSONDecodeError, ValueError, RecursionError):
                    acc.mark_partial_trailing()
                    acc.feed_line(text)
    finally:
        try:
            pipe.close()
        except OSError:
            pass


def _drain_stderr(
    pipe: Any, out: dict[str, Any], on_activity: Callable[[], None] | None = None
) -> None:
    buf = bytearray()
    truncated = False
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                break
            if on_activity is not None:
                on_activity()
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


def _git_status_short(cwd: str) -> str | None:
    git_bin = shutil.which("git", path=augmented_path())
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
        return proc.stdout if proc.returncode == 0 else None
    except Exception:
        return None


def _git_diff_stat(cwd: str) -> str | None:
    git_bin = shutil.which("git", path=augmented_path())
    if not git_bin:
        return None
    status_out = _git_status_short(cwd)
    if status_out is None:
        return None
    status_lines = [ln for ln in status_out.splitlines() if ln.strip()]
    try:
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


def _build_codex_cmd(
    *,
    codex_bin: str,
    cwd: str,
    sandbox: str,
    model: str | None,
    additional_dirs: list[str],
    skip_git: bool,
    ignore_user_config: bool,
    effort_cfg: str | None,
    auth_mode: str = "subscription",
    session_id: str | None = None,
) -> list[str]:
    cmd = [codex_bin, "exec", "-C", cwd, "-s", sandbox]
    for d in additional_dirs:
        cmd.extend(["--add-dir", d])
    if session_id is not None:
        cmd.append("resume")
    if model is not None:
        cmd.extend(["-m", model])
    cmd.extend(["-c", 'approval_policy="never"', "--json"])
    if auth_mode == "subscription":
        cmd.extend(["-c", 'model_provider="openai"'])
    if skip_git:
        cmd.append("--skip-git-repo-check")
    if ignore_user_config:
        cmd.append("--ignore-user-config")
    if effort_cfg:
        cmd.extend(["-c", effort_cfg])
    cmd.append("--")
    if session_id is not None:
        cmd.append(session_id)
    cmd.append("-")
    return cmd


def _parse_common_options(
    args: dict[str, Any],
    *,
    default_model: str | None,
    config: ServerConfig,
) -> tuple[dict[str, Any] | None, str | None]:
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return None, "`prompt` must be a non-empty string."

    model, err = parse_model_arg(args, default_model)
    if err:
        return None, err

    effort_cfg, err = parse_reasoning_effort(args, default=config.default_reasoning_effort)
    if err:
        return None, err

    skip_git, err = parse_bool_arg(args, "skip_git_repo_check", True)
    if err or skip_git is None:
        return None, err or "Invalid `skip_git_repo_check`."

    timeout_seconds, err = parse_timeout_arg(
        args, default=config.default_timeout, maximum=config.max_timeout
    )
    if err or timeout_seconds is None:
        return None, err or "Invalid `timeout_seconds`."

    codex_bin = resolve_codex_bin()
    if not codex_bin:
        return None, "Codex CLI binary not found on PATH or standard install locations."

    return {
        "prompt": prompt,
        "model": model,
        "effort_cfg": effort_cfg,
        "skip_git": skip_git,
        "timeout_seconds": timeout_seconds,
        "codex_bin": codex_bin,
    }, None


def _make_run(
    *,
    kind: str,
    model: str | None,
    cwd: str,
    sandbox: str,
    prompt: str,
    timeout_seconds: int,
    additional_dirs: list[str],
    session_id_hint: str | None = None,
    on_progress: Callable[[int, str], None] | None = None,
) -> RunState:
    run_holder: list[RunState] = []

    def _on_event(ev: dict[str, Any]) -> None:
        if on_progress is not None and (not run_holder or not run_holder[0].done_event.is_set()):
            on_progress(ev["seq"], f"[{ev['kind']}] {ev['summary']}")

    run = RunState(
        run_id=uuid.uuid4().hex[:12],
        kind=kind,
        model=model or "default",
        cwd=cwd,
        sandbox=sandbox,
        prompt_preview=prompt.strip().splitlines()[0][:240],
        timeout_seconds=timeout_seconds,
        additional_dirs=tuple(additional_dirs),
        session_id_hint=session_id_hint,
        acc=StreamEventAccumulator(on_event=_on_event),
    )
    run_holder.append(run)
    return run


def build_execute_spec(
    args: dict[str, Any],
    *,
    config: ServerConfig,
    on_progress: Callable[[int, str], None] | None = None,
) -> tuple[RunState | None, list[str] | None, str | None]:
    cwd, err = validate_directory(args.get("cwd"), "cwd")
    if err or cwd is None:
        return None, None, err or "Invalid `cwd`."

    sandbox = args.get("sandbox", "workspace-write")
    if not isinstance(sandbox, str) or sandbox not in ALLOWED_SANDBOXES:
        return (
            None,
            None,
            f"Invalid or disallowed `sandbox`: {sandbox!r} (allowed: {', '.join(ALLOWED_SANDBOXES)}).",
        )

    validated_add_dirs: list[str] = []
    additional_dirs_raw = args.get("additional_dirs")
    if additional_dirs_raw is not None:
        if not isinstance(additional_dirs_raw, list):
            return None, None, "`additional_dirs` must be an array of absolute directory paths."
        for idx, d in enumerate(additional_dirs_raw):
            vdir, derr = validate_directory(d, f"additional_dirs[{idx}]")
            if derr or vdir is None:
                return None, None, derr or f"Invalid additional_dirs[{idx}]."
            validated_add_dirs.append(vdir)

    common, err = _parse_common_options(args, default_model=config.default_model, config=config)
    if err or common is None:
        return None, None, err or "Invalid arguments."

    cmd = _build_codex_cmd(
        codex_bin=common["codex_bin"],
        cwd=cwd,
        sandbox=sandbox,
        model=common["model"],
        additional_dirs=validated_add_dirs,
        skip_git=common["skip_git"],
        ignore_user_config=config.ignore_user_config,
        effort_cfg=common["effort_cfg"],
        auth_mode=config.auth_mode,
    )
    run = _make_run(
        kind="execute",
        model=common["model"],
        cwd=cwd,
        sandbox=sandbox,
        prompt=common["prompt"],
        timeout_seconds=common["timeout_seconds"],
        additional_dirs=validated_add_dirs,
        on_progress=on_progress,
    )
    return run, cmd, None


def build_reply_spec(
    args: dict[str, Any],
    *,
    state: BridgeState,
    on_progress: Callable[[int, str], None] | None = None,
) -> tuple[RunState | None, list[str] | None, SessionRecord | None, str | None]:
    session_id_raw = args.get("session_id")
    if not isinstance(session_id_raw, str) or not UUID_RE.match(session_id_raw.strip()):
        return None, None, None, "`session_id` must be a valid session UUID returned by `codex_execute`."
    session_id = session_id_raw.strip()

    record = state.get_session(session_id)
    if record is None:
        return (
            None,
            None,
            None,
            f"Unknown or foreign `session_id`: {session_id}. `codex_reply` can only resume sessions created by this bridge.",
        )

    cwd, err = validate_directory(record.cwd, "session.cwd")
    if err or cwd is None:
        return None, None, None, err or "Session `cwd` is no longer valid."

    if args.get("cwd") is not None:
        caller_cwd, caller_err = validate_directory(args["cwd"], "cwd")
        if caller_err or caller_cwd is None:
            return None, None, None, caller_err or "Invalid `cwd`."
        if stat_id(caller_cwd) != stat_id(cwd):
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

    common, err = _parse_common_options(args, default_model=record.model, config=state.config)
    if err or common is None:
        return None, None, None, err or "Invalid arguments."

    cmd = _build_codex_cmd(
        codex_bin=common["codex_bin"],
        cwd=cwd,
        sandbox=record.sandbox,
        model=common["model"],
        additional_dirs=validated_add_dirs,
        skip_git=common["skip_git"],
        ignore_user_config=state.config.ignore_user_config,
        effort_cfg=common["effort_cfg"],
        auth_mode=state.config.auth_mode,
        session_id=session_id,
    )
    run = _make_run(
        kind="reply",
        model=common["model"],
        cwd=cwd,
        sandbox=record.sandbox,
        prompt=common["prompt"],
        timeout_seconds=common["timeout_seconds"],
        additional_dirs=validated_add_dirs,
        session_id_hint=session_id,
        on_progress=on_progress,
    )
    return run, cmd, record, None


def _format_exec_prompt(prompt: str, sandbox: str, is_reply: bool) -> str:
    cleaned = prompt.strip()
    if is_reply:
        return cleaned
    if sandbox == "read-only":
        guard = (
            "[Targeted executor (read-only): work from the provided files/context without broad repo scans, "
            "do not edit files, and report findings concisely.]"
        )
    else:
        guard = (
            "[Targeted executor (workspace-write): work from the provided files/context without broad repo scans, "
            "keep diffs minimal and idiomatic, run only targeted checks, and stop after 2 failed fix attempts on a blocker.]"
        )
    return f"{guard}\n\n{cleaned}"


def execute_run(
    state: BridgeState,
    run: RunState,
    cmd: list[str],
    *,
    prompt: str,
    require_session_id: bool,
    session_lock: threading.Lock | None = None,
    req_id: Any | None = None,
) -> None:
    def _run_body() -> None:
        if run.cancel_event.is_set() or state.shutdown_event.is_set():
            run.acc.add_error("Execution cancelled before starting.")
            run.mark_finished("cancelled")
            return

        if os.environ.get(RECURSION_ENV_VAR) == "1":
            run.acc.add_error(f"Refusing nested execution: {RECURSION_ENV_VAR} is already set.")
            run.mark_finished("failed")
            return

        codex_bin = cmd[0]
        if not (os.path.isfile(codex_bin) and os.access(codex_bin, os.X_OK)):
            run.acc.add_error(f"Codex CLI binary is missing or not executable: {codex_bin}")
            run.mark_finished("failed")
            return

        if not state.semaphore.acquire(blocking=False):
            run.acc.add_error(
                f"Concurrency limit reached ({state.config.max_concurrent_runs} active Codex runs). "
                "Retry once a run finishes."
            )
            run.mark_finished("failed")
            return

        proc: subprocess.Popen[bytes] | None = None
        stderr_box: dict[str, Any] = {"text": "", "truncated": False}
        timed_out = False
        idle_timed_out = False
        cancelled = False
        before_read_status = _git_status_short(run.cwd) if run.sandbox == "read-only" else None
        idle_timeout = state.config.idle_timeout

        try:
            start_mono = time.monotonic()
            last_activity = [start_mono]

            def _touch_activity() -> None:
                last_activity[0] = time.monotonic()

            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=run.cwd,
                env=build_env(state.config.auth_mode),
                start_new_session=True,
            )
            run.mark_running(proc)

            stdout_t = threading.Thread(
                target=_drain_stdout, args=(proc.stdout, run.acc, _touch_activity), daemon=True
            )
            stderr_t = threading.Thread(
                target=_drain_stderr, args=(proc.stderr, stderr_box, _touch_activity), daemon=True
            )
            stdout_t.start()
            stderr_t.start()

            assert proc.stdin is not None
            wire_prompt = _format_exec_prompt(prompt, run.sandbox, is_reply=(run.kind == "reply"))
            try:
                proc.stdin.write(wire_prompt.encode("utf-8"))
                proc.stdin.close()
            except BrokenPipeError:
                pass

            deadline = start_mono + run.timeout_seconds
            while True:
                if run.cancel_event.is_set() or state.shutdown_event.is_set():
                    cancelled = True
                    terminate_process_group(proc)
                    break
                if proc.poll() is not None:
                    break
                now = time.monotonic()
                if now >= deadline:
                    timed_out = True
                    terminate_process_group(proc)
                    break
                if idle_timeout > 0 and (now - last_activity[0]) >= idle_timeout:
                    idle_timed_out = True
                    terminate_process_group(proc)
                    break
                time.sleep(0.05)

            if run.cancel_event.is_set() or state.shutdown_event.is_set():
                cancelled = True

            stdout_t.join(timeout=5.0)
            stderr_t.join(timeout=5.0)
            exit_code = proc.poll()
            stderr_tail = stderr_box["text"][-3000:]
            stderr_truncated = bool(stderr_box["truncated"])
        except Exception as exc:
            if proc is not None:
                terminate_process_group(proc)
            run.acc.add_error(f"Failed to invoke Codex CLI: {exc}")
            run.mark_finished("failed")
            return
        finally:
            state.semaphore.release()

        read_only_violated = False
        git_diff_stat: str | None = None
        if run.sandbox == "workspace-write" and not cancelled:
            git_diff_stat = _git_diff_stat(run.cwd)
        elif run.sandbox == "read-only" and before_read_status is not None:
            after_read_status = _git_status_short(run.cwd)
            if after_read_status is not None and after_read_status != before_read_status:
                read_only_violated = True
                git_diff_stat = _git_diff_stat(run.cwd)

        snap = run.acc.snapshot()
        sid = snap["session_id"]
        if run.kind == "execute" and isinstance(sid, str) and UUID_RE.match(sid):
            state.register_session(
                SessionRecord(
                    session_id=sid,
                    cwd=run.cwd,
                    additional_dirs=run.additional_dirs,
                    sandbox=run.sandbox,
                    model=None if run.model == "default" else run.model,
                )
            )

        if cancelled:
            run.acc.add_error("Execution cancelled by client or server shutdown.")
            terminal_status = "cancelled"
        elif idle_timed_out:
            run.acc.add_error(f"Idle stall: no stdout/stderr output for {idle_timeout}s.")
            terminal_status = "timed_out"
        elif timed_out:
            run.acc.add_error(f"Timed out after {run.timeout_seconds}s.")
            terminal_status = "timed_out"
        elif read_only_violated:
            run.acc.add_error("Read-only integrity violation: working tree changed during read-only run.")
            terminal_status = "failed"
        elif (
            exit_code == 0
            and snap["turn_completed"]
            and not snap["turn_failed"]
            and not snap["errors"]
            and (not require_session_id or bool(sid))
        ):
            terminal_status = "success"
        elif exit_code == 0 and not snap["turn_completed"]:
            run.acc.add_error("Codex exited 0 without emitting a terminal turn.completed event.")
            terminal_status = "incomplete"
        elif exit_code == 0 and require_session_id and not sid:
            run.acc.add_error("Codex exited 0 without emitting a valid thread_id.")
            terminal_status = "incomplete"
        else:
            terminal_status = "failed"

        run.mark_finished(
            terminal_status,
            exit_code=exit_code,
            git_diff_stat=git_diff_stat,
            stderr_tail=stderr_tail,
            stderr_truncated=stderr_truncated,
        )

    try:
        if session_lock is not None:
            with session_lock:
                _run_body()
        else:
            _run_body()
    finally:
        if req_id is not None:
            state.clear_request(req_id)
