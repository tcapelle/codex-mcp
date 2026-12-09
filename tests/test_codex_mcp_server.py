"""Focused unit and stdio integration tests for the Codex MCP bridge."""

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVER_DIR = REPO_ROOT / "server"
SERVER_PATH = SERVER_DIR / "codex_mcp_server.py"

if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from codex_bridge.config import ServerConfig, build_env, validate_directory  # noqa: E402
from codex_bridge.events import parse_codex_jsonl  # noqa: E402
from codex_bridge.mcp_server import McpServer  # noqa: E402


def write_fake_codex(directory: Path, body: str) -> Path:
    script = directory / "fake_codex.py"
    script.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


class TestValidationAndGuardrails(unittest.TestCase):
    def setUp(self) -> None:
        self.server = McpServer(ServerConfig.from_env())
        self.tmpdir = tempfile.TemporaryDirectory()
        self.work = Path(self.tmpdir.name).resolve() / "workspace"
        self.work.mkdir()

    def tearDown(self) -> None:
        os.environ.pop("CODEX_ALLOWED_ROOTS", None)
        os.environ.pop("CODEX_MCP_ACTIVE", None)
        self.tmpdir.cleanup()

    def test_directory_validation_blocks_sensitive_and_ancestors(self) -> None:
        for bad in ["/", os.path.expanduser("~"), "/etc", "relative/path"]:
            resolved, err = validate_directory(bad)
            self.assertIsNone(resolved)
            self.assertIsNotNone(err, f"Expected error for {bad}")

        home_parent = os.path.dirname(os.path.realpath(os.path.expanduser("~")))
        if home_parent and home_parent != "/":
            resolved, err = validate_directory(home_parent)
            self.assertIsNone(resolved)
            self.assertIsNotNone(err)

        if os.path.isdir("/ETC"):
            resolved, err = validate_directory("/ETC")
            self.assertIsNone(resolved)
            self.assertIsNotNone(err)

        resolved, err = validate_directory(str(self.work))
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.realpath(str(self.work)))

    def test_allowed_roots_enforced_and_fail_closed(self) -> None:
        os.environ["CODEX_ALLOWED_ROOTS"] = ":::"
        resolved, err = validate_directory(str(self.work))
        self.assertIsNone(resolved)
        self.assertIn("no valid directories", err or "")

        other = Path(self.tmpdir.name).resolve() / "other"
        other.mkdir()
        os.environ["CODEX_ALLOWED_ROOTS"] = str(other)
        resolved, err = validate_directory(str(self.work))
        self.assertIsNone(resolved)
        self.assertIn("outside CODEX_ALLOWED_ROOTS", err or "")

        os.environ["CODEX_ALLOWED_ROOTS"] = str(self.work)
        resolved, err = validate_directory(str(self.work))
        self.assertIsNone(err)

    def test_strict_input_validation_and_foreign_session(self) -> None:
        res = self.server.tool_codex_execute(
            1, {"prompt": "hi", "cwd": str(self.work), "sandbox": "danger-full-access"}, None
        )
        self.assertTrue(res["isError"])
        self.assertIn("disallowed", res["content"][0]["text"])

        res = self.server.tool_codex_execute(
            1, {"prompt": "hi", "cwd": str(self.work), "reasoning_effort": 'high"\nfoo="bar'}, None
        )
        self.assertTrue(res["isError"])

        res = self.server.tool_codex_reply(
            1, {"session_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124", "prompt": "hi"}, None
        )
        self.assertTrue(res["isError"])
        self.assertIn("Unknown or foreign", res["content"][0]["text"])

    def test_jsonl_telemetry_and_env_allowlist(self) -> None:
        os.environ["SUPER_SECRET_TOKEN_XYZ"] = "do-not-leak"
        os.environ["OPENAI_API_KEY"] = "sk-should-be-stripped-in-subscription-mode"
        os.environ["CODEX_API_KEY"] = "sk-also-stripped"
        try:
            sub_env = build_env("subscription")
            self.assertNotIn("SUPER_SECRET_TOKEN_XYZ", sub_env)
            self.assertNotIn("OPENAI_API_KEY", sub_env)
            self.assertNotIn("CODEX_API_KEY", sub_env)
            self.assertEqual(sub_env.get("CODEX_MCP_ACTIVE"), "1")

            api_env = build_env("api-key")
            self.assertEqual(api_env.get("OPENAI_API_KEY"), "sk-should-be-stripped-in-subscription-mode")
            self.assertEqual(api_env.get("CODEX_API_KEY"), "sk-also-stripped")
        finally:
            os.environ.pop("SUPER_SECRET_TOKEN_XYZ", None)
            os.environ.pop("OPENAI_API_KEY", None)
            os.environ.pop("CODEX_API_KEY", None)

        events = [
            {"type": "thread.started", "thread_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124"},
            {"type": "item.completed", "item": {"type": "reasoning", "text": "Checking tests"}},
            {
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "command": "pytest -q",
                    "exit_code": 1,
                    "status": "completed",
                    "aggregated_output": "AssertionError: boom",
                },
            },
            {"type": "item.completed", "item": {"type": "agent_message", "text": "Fixed\u2028it"}},
            {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}},
        ]
        parsed = parse_codex_jsonl("\n".join(json.dumps(e) for e in events) + "\n")
        self.assertEqual(parsed["reasoning"], ["Checking tests"])
        self.assertEqual(parsed["failed_commands"], 1)
        self.assertIn("AssertionError: boom", parsed["commands_run"][0]["output_tail"])
        self.assertEqual(parsed["final_message"], "Fixed\u2028it")
        self.assertTrue(parsed["turn_completed"])


class TestStdioProtocolIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name).resolve()
        self.work = self.root / "repo"
        self.work.mkdir()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _spawn(self, fake_codex: Path, extra_env: dict[str, str] | None = None) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["CODEX_BIN"] = str(fake_codex)
        env.pop("CODEX_DEFAULT_MODEL", None)
        env.pop("CODEX_DEFAULT_REASONING_EFFORT", None)
        env.pop("CODEX_AUTH_MODE", None)
        env.pop("CODEX_IDLE_TIMEOUT", None)
        env["SECRET_SHOULD_NOT_LEAK"] = "topsecret"
        env["OPENAI_API_KEY"] = "sk-poisoned-parent-key"
        if extra_env:
            env.update(extra_env)
        return subprocess.Popen(
            [sys.executable, str(SERVER_PATH)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def _send(self, proc: subprocess.Popen[str], obj: object) -> None:
        assert proc.stdin
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def _read_until_id(self, proc: subprocess.Popen[str], req_id: int) -> tuple[dict, list[dict]]:
        assert proc.stdout
        notifications: list[dict] = []
        while True:
            msg = json.loads(proc.stdout.readline())
            if msg.get("id") == req_id:
                return msg, notifications
            notifications.append(msg)

    def test_sync_progress_structured_output_monitor_and_resources(self) -> None:
        fake = write_fake_codex(
            self.root,
            """
import json, os, sys
if "--version" in sys.argv:
    print("codex-cli 0.167.2-mock")
    sys.exit(0)
assert "SECRET_SHOULD_NOT_LEAK" not in os.environ
assert "OPENAI_API_KEY" not in os.environ
assert 'model_provider="openai"' in sys.argv
prompt = sys.stdin.read()
sid = "01a255eb-1fbd-7e80-9b29-ef66c2dac124"
if "resume" in sys.argv:
    r_idx = sys.argv.index("resume")
    assert "-C" in sys.argv[:r_idx] and "-s" in sys.argv[:r_idx]
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "RESUMED:" + prompt}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3}}), flush=True)
    sys.exit(0)
assert "-m" in sys.argv and sys.argv[sys.argv.index("-m") + 1] == "gpt-6.2-astra"
assert 'model_reasoning_effort="high"' in sys.argv
print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
print(json.dumps({"type": "item.started", "item": {"type": "command_execution", "command": "ls -la"}}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "command": "ls -la", "exit_code": 0, "status": "completed", "aggregated_output": "ok"}}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "EXEC:" + prompt}}), flush=True)
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 4}}), flush=True)
""",
        )

        proc = self._spawn(fake)
        try:
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "t", "version": "1"},
                    },
                },
            )
            init, _ = self._read_until_id(proc, 1)
            self.assertIn("resources", init["result"]["capabilities"])
            self.assertNotIn("logging", init["result"]["capabilities"])

            # Verify streamlined codex tool list & MCP annotations
            self._send(proc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
            tlist, _ = self._read_until_id(proc, 2)
            tools_by_name = {t["name"]: t for t in tlist["result"]["tools"]}
            self.assertEqual(
                set(tools_by_name),
                {
                    "codex_execute",
                    "codex_reply",
                    "open_codex_monitor",
                    "codex_health",
                    "codex_app_snapshot",
                    "codex_app_cancel",
                },
            )
            self.assertTrue(tools_by_name["codex_health"]["annotations"]["readOnlyHint"])
            self.assertTrue(tools_by_name["open_codex_monitor"]["annotations"]["readOnlyHint"])
            self.assertFalse(tools_by_name["codex_execute"]["annotations"]["readOnlyHint"])

            # Resources list + read MCP App UI
            self._send(proc, {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}})
            rlist, _ = self._read_until_id(proc, 3)
            self.assertEqual(rlist["result"]["resources"][0]["uri"], "ui://codex-executor/app.html")
            self.assertEqual(rlist["result"]["resources"][0]["mimeType"], "text/html;profile=mcp-app")

            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "resources/read",
                    "params": {"uri": "ui://codex-executor/app.html"},
                },
            )
            rread, _ = self._read_until_id(proc, 4)
            self.assertIn("<!doctype html>", rread["result"]["contents"][0]["text"].lower())

            # Sync execute with progressToken -> emits notifications/progress + structuredContent
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_execute",
                        "arguments": {"prompt": "hello", "cwd": str(self.work), "sandbox": "read-only"},
                        "_meta": {"progressToken": "tok-1"},
                    },
                },
            )
            ex, notes = self._read_until_id(proc, 5)
            self.assertFalse(ex["result"]["isError"])
            self.assertTrue(any(n.get("method") == "notifications/progress" for n in notes))
            sc = ex["result"]["structuredContent"]
            self.assertEqual(sc["status"], "success")
            self.assertIn("Targeted executor (read-only)", sc["final_message"])
            self.assertTrue(sc["final_message"].endswith("hello"))
            self.assertEqual(sc["total_commands"], 1)

            # Stateful reply on bound session
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_reply",
                        "arguments": {"session_id": sc["session_id"], "prompt": "next"},
                    },
                },
            )
            rep, _ = self._read_until_id(proc, 6)
            self.assertFalse(rep["result"]["isError"])
            self.assertEqual(rep["result"]["structuredContent"]["final_message"], "RESUMED:next")

            # Monitor returns both recorded runs
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {"name": "open_codex_monitor", "arguments": {}},
                },
            )
            mon, _ = self._read_until_id(proc, 7)
            self.assertEqual(mon["result"]["structuredContent"]["mode"], "monitor")
            self.assertEqual(len(mon["result"]["structuredContent"]["runs"]), 2)
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=10)

    def test_in_flight_cancellation_via_notification_and_ui(self) -> None:
        fake = write_fake_codex(
            self.root,
            """
import json, sys, time
print(json.dumps({"type": "thread.started", "thread_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124"}), flush=True)
print(json.dumps({"type": "turn.started"}), flush=True)
time.sleep(20)
""",
        )
        proc = self._spawn(fake)
        try:
            self._send(
                proc,
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            )
            self._read_until_id(proc, 1)

            # 1) Cancel via MCP notifications/cancelled
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_execute",
                        "arguments": {"prompt": "slow 1", "cwd": str(self.work), "sandbox": "read-only"},
                    },
                },
            )
            time.sleep(0.25)
            self._send(
                proc,
                {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}},
            )
            res2, _ = self._read_until_id(proc, 2)
            self.assertTrue(res2["result"]["isError"])
            self.assertEqual(res2["result"]["structuredContent"]["status"], "cancelled")

            # 2) Cancel via UI-only codex_app_cancel while execute is running
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_execute",
                        "arguments": {"prompt": "slow 2", "cwd": str(self.work), "sandbox": "read-only"},
                    },
                },
            )
            time.sleep(0.25)
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "codex_app_snapshot", "arguments": {"monitor": True}},
                },
            )
            snap, _ = self._read_until_id(proc, 4)
            active_run = snap["result"]["structuredContent"]["active_run"]
            self.assertIsNotNone(active_run)
            self.assertEqual(active_run["status"], "running")

            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "codex_app_cancel", "arguments": {"run_id": active_run["run_id"]}},
                },
            )
            responses = {}
            while len(responses) < 2:
                msg = json.loads(proc.stdout.readline())
                if msg.get("id") in (3, 5):
                    responses[msg["id"]] = msg
            self.assertEqual(responses[3]["result"]["structuredContent"]["status"], "cancelled")
            self.assertEqual(responses[5]["result"]["structuredContent"]["status"], "cancelled")
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=10)

    def test_idle_timeout_and_readonly_git_tripwire(self) -> None:
        # Initialize a clean git repo to test read-only tripwire
        subprocess.run(["git", "-C", str(self.work), "init", "-q"], check=True)
        (self.work / "tracked.txt").write_text("clean\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.work), "add", "tracked.txt"], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                str(self.work),
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.com",
                "commit",
                "-q",
                "-m",
                "init",
            ],
            check=True,
        )

        # 1) Read-only integrity tripwire catches file mutation
        dirty_fake = write_fake_codex(
            self.root,
            """
import json, pathlib, sys
pathlib.Path("tracked.txt").write_text("mutated\\n", encoding="utf-8")
print(json.dumps({"type": "thread.started", "thread_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124"}), flush=True)
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "done"}}), flush=True)
print(json.dumps({"type": "turn.completed"}), flush=True)
""",
        )
        proc = self._spawn(dirty_fake)
        try:
            self._send(
                proc,
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            )
            self._read_until_id(proc, 1)
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_execute",
                        "arguments": {"prompt": "audit", "cwd": str(self.work), "sandbox": "read-only"},
                    },
                },
            )
            res, _ = self._read_until_id(proc, 2)
            self.assertTrue(res["result"]["isError"])
            sc = res["result"]["structuredContent"]
            self.assertEqual(sc["status"], "failed")
            self.assertTrue(any("Read-only integrity violation" in e for e in sc["errors"]))
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=10)

        # 2) Idle-stall timeout kills silent hung process before wall-clock timeout
        hung_fake = write_fake_codex(self.root, "import time\ntime.sleep(20)\n")
        proc2 = self._spawn(hung_fake, extra_env={"CODEX_IDLE_TIMEOUT": "1"})
        try:
            self._send(
                proc2,
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            )
            self._read_until_id(proc2, 1)
            self._send(
                proc2,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "codex_execute",
                        "arguments": {
                            "prompt": "hang",
                            "cwd": str(self.work),
                            "sandbox": "read-only",
                            "timeout_seconds": 30,
                        },
                    },
                },
            )
            res2, _ = self._read_until_id(proc2, 2)
            self.assertTrue(res2["result"]["isError"])
            sc2 = res2["result"]["structuredContent"]
            self.assertEqual(sc2["status"], "timed_out")
            self.assertTrue(any("Idle stall" in e for e in sc2["errors"]))
        finally:
            for stream in (proc2.stdin, proc2.stdout, proc2.stderr):
                if stream:
                    stream.close()
            proc2.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
