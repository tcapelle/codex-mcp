"""Minimal zero-dependency MCP stdio JSON-RPC 2.0 server."""

import json
import os
import subprocess
import sys
import threading
from typing import Any

from .config import (
    APP_MIME,
    APP_URI,
    DEFAULT_PROTOCOL_VERSION,
    MAX_INPUT_LINE_BYTES,
    RECURSION_ENV_VAR,
    SERVER_NAME,
    SERVER_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    ServerConfig,
    build_env,
    inspect_codex_auth,
    parse_allowed_roots,
    resolve_codex_bin,
    stripped_api_env_vars,
)
from .events import format_run_markdown
from .runner import (
    BridgeState,
    build_execute_spec,
    build_reply_spec,
    execute_run,
    terminate_process_group,
)

INLINE_UI_META = {"ui": {"resourceUri": APP_URI}}
MONITOR_UI_META = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Codex Monitor"},
            {"type": "global", "title": "Codex Monitor"},
        ]
    },
}
APP_ONLY_META = {"ui": {"visibility": ["app"]}}


READ_ONLY_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
EXEC_ANNOTATIONS = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
LOCAL_WRITE_ANNOTATIONS = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}


def build_tool_definitions(config: ServerConfig) -> list[dict[str, Any]]:
    model_prop: dict[str, Any] = {
        "type": "string",
        "description": f"Optional model slug override (default: {config.default_model}).",
        "default": config.default_model,
    }
    effort_prop: dict[str, Any] = {
        "type": "string",
        "enum": ["low", "medium", "high", "xhigh"],
        "description": f"Optional reasoning effort override (default: {config.default_reasoning_effort}).",
        "default": config.default_reasoning_effort,
    }

    return [
        {
            "name": "codex_execute",
            "title": "Run Codex Execution",
            "description": (
                "Run a code-execution, refactoring, debugging, or review task via the local OpenAI Codex CLI. "
                "Streams live progress and returns reasoning highlights, command logs, git diff --stat, "
                "session_id, and structuredContent."
            ),
            "_meta": INLINE_UI_META,
            "annotations": EXEC_ANNOTATIONS,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Execution brief: objective, exact files, constraints, and verification commands.",
                    },
                    "cwd": {"type": "string", "description": "Absolute path to the workspace directory."},
                    "model": model_prop,
                    "sandbox": {
                        "type": "string",
                        "enum": ["read-only", "workspace-write"],
                        "description": "Codex sandbox policy (default: workspace-write).",
                        "default": "workspace-write",
                    },
                    "reasoning_effort": effort_prop,
                    "additional_dirs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional additional writable absolute directories.",
                    },
                    "skip_git_repo_check": {"type": "boolean", "default": True},
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": config.max_timeout,
                        "default": config.default_timeout,
                    },
                },
                "required": ["prompt", "cwd"],
            },
        },
        {
            "name": "codex_reply",
            "title": "Continue Codex Session",
            "description": (
                "Continue a bridge-issued Codex session by session_id, enforcing its bound workspace and sandbox."
            ),
            "_meta": INLINE_UI_META,
            "annotations": EXEC_ANNOTATIONS,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "session_id": {"type": "string", "description": "Session UUID returned by codex_execute."},
                    "prompt": {"type": "string", "description": "Follow-up instructions or review feedback."},
                    "cwd": {"type": "string", "description": "Optional absolute cwd (must match the session's bound cwd)."},
                    "model": {"type": "string", "description": "Optional model override."},
                    "reasoning_effort": effort_prop,
                    "skip_git_repo_check": {"type": "boolean", "default": True},
                    "timeout_seconds": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": config.max_timeout,
                        "default": config.default_timeout,
                    },
                },
                "required": ["session_id", "prompt"],
            },
        },
        {
            "name": "open_codex_monitor",
            "title": "Codex Monitor",
            "description": "Open the interactive Codex Monitor UI showing active and recent Codex runs, live commands, and diffs.",
            "_meta": MONITOR_UI_META,
            "annotations": READ_ONLY_ANNOTATIONS,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "string", "description": "Optional run_id to focus in the monitor."},
                },
            },
        },
        {
            "name": "codex_health",
            "title": "Codex Health Check",
            "description": "Verify local Codex CLI executability, version, subscription auth, active runs, and guardrails.",
            "annotations": READ_ONLY_ANNOTATIONS,
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "codex_app_snapshot",
            "description": "App-only live snapshot poller for the Codex Executor UI.",
            "_meta": APP_ONLY_META,
            "annotations": READ_ONLY_ANNOTATIONS,
            "inputSchema": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "string"},
                    "monitor": {"type": "boolean", "default": False},
                },
            },
        },
        {
            "name": "codex_app_cancel",
            "description": "App-only cancel button handler for the Codex Executor UI.",
            "_meta": APP_ONLY_META,
            "annotations": LOCAL_WRITE_ANNOTATIONS,
            "inputSchema": {
                "type": "object",
                "properties": {"run_id": {"type": "string"}},
                "required": ["run_id"],
            },
        },
    ]


def _make_tool_response(
    text: str, *, is_error: bool, structured: dict[str, Any] | None = None
) -> dict[str, Any]:
    if len(text) > 120000:
        text = text[:120000] + "\n… [truncated; inspect full output via Codex Monitor]"
    res: dict[str, Any] = {
        "content": [{"type": "text", "text": text}],
        "isError": is_error,
    }
    if structured is not None:
        res["structuredContent"] = structured
    return res


def _valid_request_id(val: Any) -> bool:
    return isinstance(val, str | int) and not isinstance(val, bool)


class McpServer:
    """Stateful MCP stdio server wrapping BridgeState."""

    def __init__(self, config: ServerConfig | None = None) -> None:
        self.config = config or ServerConfig.from_env()
        self.state = BridgeState(self.config)
        self.tools = build_tool_definitions(self.config)
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._worker_threads: set[threading.Thread] = set()
        self._initialized = False
        self._handlers = {
            "codex_execute": self.tool_codex_execute,
            "codex_reply": self.tool_codex_reply,
            "open_codex_monitor": self.tool_open_codex_monitor,
            "codex_health": self.tool_codex_health,
            "codex_app_snapshot": self.tool_codex_app_snapshot,
            "codex_app_cancel": self.tool_codex_app_cancel,
        }

    # --- JSON-RPC transport helpers ---

    def _log_err(self, msg: str) -> None:
        sys.stderr.write(f"[{SERVER_NAME}] {msg}\n")
        sys.stderr.flush()

    def _send(self, payload: Any) -> None:
        line = json.dumps(payload, ensure_ascii=False)
        with self._write_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    def _send_result(self, req_id: Any, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _send_error(self, req_id: Any, code: int, message: str, data: Any = None) -> None:
        err: dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        self._send({"jsonrpc": "2.0", "id": req_id, "error": err})

    def _progress_callback(self, progress_token: Any):
        if progress_token is None:
            return None

        def _emit(seq: int, message: str) -> None:
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": progress_token,
                        "progress": seq,
                        "message": message[:300],
                    },
                }
            )

        return _emit

    # --- Tool handlers ---

    def tool_codex_execute(
        self, req_id: Any, args: dict[str, Any], progress_token: Any
    ) -> dict[str, Any]:
        run, cmd, err = build_execute_spec(
            args, config=self.config, on_progress=self._progress_callback(progress_token)
        )
        if err or run is None or cmd is None:
            return _make_tool_response(err or "Invalid arguments.", is_error=True)
        self.state.register_run(run, req_id=req_id)
        execute_run(self.state, run, cmd, prompt=args["prompt"], require_session_id=True, req_id=req_id)
        structured = run.to_structured(compact=True)
        return _make_tool_response(
            format_run_markdown(structured),
            is_error=structured["status"] != "success",
            structured=structured,
        )

    def tool_codex_reply(
        self, req_id: Any, args: dict[str, Any], progress_token: Any
    ) -> dict[str, Any]:
        run, cmd, record, err = build_reply_spec(
            args, state=self.state, on_progress=self._progress_callback(progress_token)
        )
        if err or run is None or cmd is None or record is None:
            return _make_tool_response(err or "Invalid arguments.", is_error=True)
        self.state.register_run(run, req_id=req_id)
        execute_run(
            self.state,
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

    def tool_open_codex_monitor(
        self, _req_id: Any, args: dict[str, Any], _progress_token: Any
    ) -> dict[str, Any]:
        ordered, selected = self.state.select_runs(args.get("run_id"), allow_fallback=True)
        payload = {
            "mode": "monitor",
            "runs": [r.to_summary_row() for r in ordered[:25]],
            "active_run": selected.to_structured(compact=True) if selected else None,
        }
        summary = f"Codex Monitor: {len(ordered)} recorded run(s)" + (
            f", active/latest `{selected.run_id}` ({payload['active_run']['status']})."
            if selected and payload["active_run"]
            else "."
        )
        return _make_tool_response(summary, is_error=False, structured=payload)

    def tool_codex_app_snapshot(
        self, _req_id: Any, args: dict[str, Any], _progress_token: Any
    ) -> dict[str, Any]:
        ordered, selected = self.state.select_runs(
            args.get("run_id"), allow_fallback=bool(args.get("monitor", False))
        )
        payload = {
            "runs": [r.to_summary_row() for r in ordered[:25]],
            "active_run": selected.to_structured(compact=False) if selected else None,
        }
        return _make_tool_response("ok", is_error=False, structured=payload)

    def tool_codex_app_cancel(
        self, _req_id: Any, args: dict[str, Any], _progress_token: Any
    ) -> dict[str, Any]:
        run_id = args.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            return _make_tool_response("`run_id` must be a non-empty string.", is_error=True)
        run = self.state.get_run(run_id.strip())
        if run is None:
            return _make_tool_response(f"Unknown `run_id`: {run_id}", is_error=True)

        if run.done_event.is_set():
            structured = run.to_structured(compact=True)
            return _make_tool_response(
                f"Run `{run.run_id}` already finished (status={structured['status']}).",
                is_error=False,
                structured=structured,
            )

        self.state.cancel_run(run)
        finished = run.done_event.wait(timeout=5.0)
        structured = run.to_structured(compact=True)
        msg = (
            f"Cancelled run `{run.run_id}` (status={structured['status']})."
            if finished
            else f"Cancellation requested for `{run.run_id}` (current status={structured['status']})."
        )
        return _make_tool_response(msg, is_error=False, structured=structured)

    def tool_codex_health(
        self, _req_id: Any, _args: dict[str, Any], _progress_token: Any
    ) -> dict[str, Any]:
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
        sub_ok, sub_note = inspect_codex_auth()
        stripped_vars = stripped_api_env_vars() if self.config.auth_mode == "subscription" else []
        healthy = executable and version_ok and roots_err is None and not recursion_blocked
        info = {
            "healthy": healthy,
            "server_version": SERVER_VERSION,
            "codex_bin": codex_bin,
            "codex_exists": exists,
            "codex_executable": executable,
            "codex_version": version,
            "configured_default_model": self.config.default_model,
            "configured_default_reasoning_effort": self.config.default_reasoning_effort,
            "auth_mode": self.config.auth_mode,
            "subscription_auth_ok": sub_ok,
            "subscription_auth_note": sub_note,
            "stripped_api_env_vars": stripped_vars,
            "default_timeout_seconds": self.config.default_timeout,
            "max_timeout_seconds": self.config.max_timeout,
            "idle_timeout_seconds": self.config.idle_timeout,
            "max_concurrent_runs": self.config.max_concurrent_runs,
            "active_runs": self.state.active_run_count(),
            "ignore_user_config": self.config.ignore_user_config,
            "allowed_roots": allowed_roots,
            "allowed_roots_error": roots_err,
            "recursion_guard_active": recursion_blocked,
            "ui_app_available": self.config.app_html_path.is_file(),
        }
        return _make_tool_response(json.dumps(info, indent=2), is_error=not healthy, structured=info)

    # --- Protocol dispatch ---

    def _read_app_html(self) -> tuple[str | None, str | None]:
        path = self.config.app_html_path
        if not path.is_file():
            return None, f"MCP App UI file not found: {path}"
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            return None, f"Failed to read MCP App UI: {exc}"
        if not text.strip():
            return None, f"MCP App UI file is empty: {path}"
        return text, None

    def _handle_tool_call(self, req_id: Any, params: dict[str, Any]) -> None:
        try:
            name = params.get("name")
            arguments = params.get("arguments")
            if arguments is None:
                arguments = {}
            if not isinstance(name, str) or not name:
                self._send_error(req_id, -32602, "Tool `name` must be a non-empty string.")
                return
            if not isinstance(arguments, dict):
                self._send_error(req_id, -32602, "Tool `arguments` must be a JSON object.")
                return
            handler = self._handlers.get(name)
            if handler is None:
                self._send_error(req_id, -32602, f"Unknown tool: {name}")
                return
            meta = params.get("_meta")
            progress_token = meta.get("progressToken") if isinstance(meta, dict) else None
            result = handler(req_id, arguments, progress_token)
            self._send_result(req_id, result)
        except Exception as exc:
            self._log_err(f"Unhandled exception in worker for req_id={req_id!r}: {exc}")
            self._send_error(req_id, -32603, f"Internal server error: {exc}")

    def _handle_cancellation(self, params: dict[str, Any]) -> None:
        target_id = params.get("requestId")
        if not _valid_request_id(target_id):
            return
        run = self.state.get_run_for_request(target_id)
        if run is not None:
            run.cancel_event.set()
            proc = run.get_proc()
            if proc is not None:
                threading.Thread(target=terminate_process_group, args=(proc,), daemon=True).start()

    def dispatch(self, msg: Any) -> None:
        if not isinstance(msg, dict):
            self._send_error(None, -32600, "Invalid Request: expected a JSON object.")
            return
        if msg.get("jsonrpc") != "2.0":
            req_id = msg.get("id") if _valid_request_id(msg.get("id")) else None
            self._send_error(req_id, -32600, "Invalid Request: `jsonrpc` must be '2.0'.")
            return

        method = msg.get("method")
        if not isinstance(method, str) or not method:
            req_id = msg.get("id") if _valid_request_id(msg.get("id")) else None
            self._send_error(req_id, -32600, "Invalid Request: `method` must be a non-empty string.")
            return

        has_id = "id" in msg
        req_id = msg.get("id")
        if has_id and not _valid_request_id(req_id):
            self._send_error(None, -32600, "Invalid Request: `id` must be a string or integer.")
            return

        params = msg.get("params")
        if params is not None and not isinstance(params, dict):
            if has_id:
                self._send_error(req_id, -32602, "Invalid params: expected a JSON object.")
            return
        params_dict: dict[str, Any] = params or {}

        if not has_id:
            if method == "notifications/cancelled":
                self._handle_cancellation(params_dict)
            return

        if method == "initialize":
            client_version = params_dict.get("protocolVersion")
            if not isinstance(client_version, str) or not client_version.strip():
                self._send_error(req_id, -32602, "Invalid params: `protocolVersion` is required.")
                return
            proto = (
                client_version
                if client_version in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            with self._state_lock:
                self._initialized = True
            self._send_result(
                req_id,
                {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )
            return

        if method == "ping":
            self._send_result(req_id, {})
            return

        with self._state_lock:
            is_ready = self._initialized
        if not is_ready:
            self._send_error(req_id, -32002, "Server not initialized. Call `initialize` first.")
            return

        if method == "tools/list":
            self._send_result(req_id, {"tools": self.tools})
            return

        if method == "resources/list":
            resources = []
            if self.config.app_html_path.is_file():
                resources.append(
                    {
                        "uri": APP_URI,
                        "name": "Codex Executor Monitor",
                        "description": "Live interactive UI for Codex CLI runs, commands, reasoning, and file diffs.",
                        "mimeType": APP_MIME,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                )
            self._send_result(req_id, {"resources": resources})
            return

        if method == "resources/read":
            uri = params_dict.get("uri")
            if uri != APP_URI:
                self._send_error(req_id, -32602, f"Unknown resource URI: {uri}")
                return
            html, err = self._read_app_html()
            if err or html is None:
                self._send_error(req_id, -32603, err or "Failed to load UI resource.")
                return
            self._send_result(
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
            self._send_result(req_id, {"prompts": []})
            return

        if method == "tools/call":
            def _runner() -> None:
                try:
                    self._handle_tool_call(req_id, params_dict)
                finally:
                    with self._state_lock:
                        self._worker_threads.discard(threading.current_thread())

            worker = threading.Thread(target=_runner, daemon=False)
            with self._state_lock:
                self._worker_threads.add(worker)
            worker.start()
            return

        self._send_error(req_id, -32601, f"Method not found: {method}")

    def shutdown(self) -> None:
        self.state.shutdown_runs()
        with self._state_lock:
            workers = list(self._worker_threads)
        for worker in workers:
            worker.join(timeout=5.0)

    def serve_stdio(self) -> int:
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
                    self._send_error(
                        None,
                        -32600,
                        f"Request exceeds maximum line size ({MAX_INPUT_LINE_BYTES} bytes).",
                    )
                    continue
                line = raw_bytes.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    payload = json.loads(line)
                except (json.JSONDecodeError, ValueError, RecursionError) as exc:
                    self._send_error(None, -32700, f"Parse error: {exc}")
                    continue

                if isinstance(payload, list):
                    self._send_error(None, -32600, "Invalid Request: JSON-RPC batching is not supported.")
                    continue

                self.dispatch(payload)
        finally:
            self.shutdown()
        return 0


def main() -> int:
    return McpServer().serve_stdio()
