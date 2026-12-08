"""Focused unit and integration tests for server/astra_mcp_server.py."""

from __future__ import annotations

import importlib.util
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
SERVER_PATH = REPO_ROOT / "server" / "astra_mcp_server.py"


def load_server_module():
    spec = importlib.util.spec_from_file_location("astra_mcp_server_test", SERVER_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def write_fake_codex(directory: Path, body: str) -> Path:
    script = directory / "fake_codex.py"
    script.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script


class TestValidationAndGuardrails(unittest.TestCase):
    def setUp(self) -> None:
        self.srv = load_server_module()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.work = Path(self.tmpdir.name).resolve() / "workspace"
        self.work.mkdir()

    def tearDown(self) -> None:
        os.environ.pop("ASTRA_ALLOWED_ROOTS", None)
        os.environ.pop("ASTRA_MCP_ACTIVE", None)
        self.tmpdir.cleanup()

    def test_directory_validation_blocks_sensitive_and_ancestors(self) -> None:
        for bad in ["/", os.path.expanduser("~"), "/etc", "relative/path"]:
            resolved, err = self.srv.validate_directory(bad)
            self.assertIsNone(resolved)
            self.assertIsNotNone(err, f"Expected error for {bad}")

        home_parent = os.path.dirname(os.path.realpath(os.path.expanduser("~")))
        if home_parent and home_parent != "/":
            resolved, err = self.srv.validate_directory(home_parent)
            self.assertIsNone(resolved)
            self.assertIsNotNone(err)

        if os.path.isdir("/ETC"):
            resolved, err = self.srv.validate_directory("/ETC")
            self.assertIsNone(resolved)
            self.assertIsNotNone(err)

        resolved, err = self.srv.validate_directory(str(self.work))
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.realpath(str(self.work)))

    def test_allowed_roots_enforced_and_fail_closed(self) -> None:
        os.environ["ASTRA_ALLOWED_ROOTS"] = ":::"
        resolved, err = self.srv.validate_directory(str(self.work))
        self.assertIsNone(resolved)
        self.assertIn("no valid directories", err or "")

        other = Path(self.tmpdir.name).resolve() / "other"
        other.mkdir()
        os.environ["ASTRA_ALLOWED_ROOTS"] = str(other)
        resolved, err = self.srv.validate_directory(str(self.work))
        self.assertIsNone(resolved)
        self.assertIn("outside ASTRA_ALLOWED_ROOTS", err or "")

        os.environ["ASTRA_ALLOWED_ROOTS"] = str(self.work)
        resolved, err = self.srv.validate_directory(str(self.work))
        self.assertIsNone(err)

    def test_strict_input_validation_and_foreign_session(self) -> None:
        res = self.srv.tool_astra_execute(
            1, {"prompt": "hi", "cwd": str(self.work), "sandbox": "danger-full-access"}, None
        )
        self.assertTrue(res["isError"])
        self.assertIn("disallowed", res["content"][0]["text"])

        res = self.srv.tool_astra_execute(
            1, {"prompt": "hi", "cwd": str(self.work), "reasoning_effort": 'high"\nfoo="bar'}, None
        )
        self.assertTrue(res["isError"])

        res = self.srv.tool_astra_reply(
            1, {"session_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124", "prompt": "hi"}, None
        )
        self.assertTrue(res["isError"])
        self.assertIn("Unknown or foreign", res["content"][0]["text"])

    def test_jsonl_telemetry_and_env_allowlist(self) -> None:
        os.environ["SUPER_SECRET_TOKEN_XYZ"] = "do-not-leak"
        try:
            env = self.srv.build_env()
            self.assertNotIn("SUPER_SECRET_TOKEN_XYZ", env)
            self.assertEqual(env.get("ASTRA_MCP_ACTIVE"), "1")
        finally:
            os.environ.pop("SUPER_SECRET_TOKEN_XYZ", None)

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
        parsed = self.srv.parse_codex_jsonl("\n".join(json.dumps(e) for e in events) + "\n")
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

    def _spawn(self, fake_codex: Path) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["CODEX_BIN"] = str(fake_codex)
        env["ASTRA_DEFAULT_MODEL"] = "gpt-6.2-astra"
        env["SECRET_SHOULD_NOT_LEAK"] = "topsecret"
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

    def test_sync_progress_structured_output_and_resources(self) -> None:
        fake = write_fake_codex(
            self.root,
            """
import json, os, sys
if "--version" in sys.argv:
    print("codex-cli 0.167.2-mock")
    sys.exit(0)
assert "SECRET_SHOULD_NOT_LEAK" not in os.environ
prompt = sys.stdin.read()
sid = "01a255eb-1fbd-7e80-9b29-ef66c2dac124"
if "resume" in sys.argv:
    r_idx = sys.argv.index("resume")
    assert "-C" in sys.argv[:r_idx] and "-s" in sys.argv[:r_idx]
    print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "RESUMED:" + prompt}}), flush=True)
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3}}), flush=True)
    sys.exit(0)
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
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
                },
            )
            init, _ = self._read_until_id(proc, 1)
            self.assertIn("resources", init["result"]["capabilities"])

            # Resources list + read MCP App UI
            self._send(proc, {"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}})
            rlist, _ = self._read_until_id(proc, 2)
            self.assertEqual(rlist["result"]["resources"][0]["uri"], "ui://astra-executor/app.html")
            self.assertEqual(rlist["result"]["resources"][0]["mimeType"], "text/html;profile=mcp-app")

            self._send(
                proc,
                {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "ui://astra-executor/app.html"}},
            )
            rread, _ = self._read_until_id(proc, 3)
            self.assertIn("<!doctype html>", rread["result"]["contents"][0]["text"].lower())

            # Sync execute with progressToken -> emits notifications/progress + structuredContent
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "astra_execute",
                        "arguments": {"prompt": "hello", "cwd": str(self.work), "sandbox": "read-only"},
                        "_meta": {"progressToken": "tok-1"},
                    },
                },
            )
            ex, notes = self._read_until_id(proc, 4)
            self.assertFalse(ex["result"]["isError"])
            self.assertTrue(any(n.get("method") == "notifications/progress" for n in notes))
            sc = ex["result"]["structuredContent"]
            self.assertEqual(sc["status"], "success")
            self.assertEqual(sc["final_message"], "EXEC:hello")
            self.assertEqual(sc["total_commands"], 1)

            # Stateful reply on bound session
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "astra_reply",
                        "arguments": {"session_id": sc["session_id"], "prompt": "next"},
                    },
                },
            )
            rep, _ = self._read_until_id(proc, 5)
            self.assertFalse(rep["result"]["isError"])
            self.assertEqual(rep["result"]["structuredContent"]["final_message"], "RESUMED:next")
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=10)

    def test_async_start_status_and_cancel(self) -> None:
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

            # Start async run
            self._send(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "astra_start",
                        "arguments": {"prompt": "long task", "cwd": str(self.work), "sandbox": "read-only"},
                    },
                },
            )
            started, _ = self._read_until_id(proc, 2)
            self.assertFalse(started["result"]["isError"])
            run_id = started["result"]["structuredContent"]["run_id"]

            # Poll status while running
            time.sleep(0.2)
            self._send(
                proc,
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "astra_status", "arguments": {"run_id": run_id}}},
            )
            st, _ = self._read_until_id(proc, 3)
            self.assertEqual(st["result"]["structuredContent"]["status"], "running")

            # Cancel via astra_cancel
            self._send(
                proc,
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "astra_cancel", "arguments": {"run_id": run_id}}},
            )
            canc, _ = self._read_until_id(proc, 4)
            self.assertEqual(canc["result"]["structuredContent"]["status"], "cancelled")
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
