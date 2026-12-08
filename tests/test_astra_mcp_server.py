"""Unit and integration tests for server/astra_mcp_server.py."""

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

        # Broad parent of $HOME (e.g., /Users on macOS) is an ancestor of blocked subtrees
        home_parent = os.path.dirname(os.path.realpath(os.path.expanduser("~")))
        if home_parent and home_parent != "/":
            resolved, err = self.srv.validate_directory(home_parent)
            self.assertIsNone(resolved)
            self.assertIsNotNone(err)

        # Case-variant check on case-insensitive volumes (e.g., /ETC on APFS)
        if os.path.isdir("/ETC"):
            resolved, err = self.srv.validate_directory("/ETC")
            self.assertIsNone(resolved)
            self.assertIsNotNone(err)

        # Normal temp workspace is allowed
        resolved, err = self.srv.validate_directory(str(self.work))
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.realpath(str(self.work)))

    def test_allowed_roots_enforced_and_fail_closed(self) -> None:
        os.environ["ASTRA_ALLOWED_ROOTS"] = ":::"
        resolved, err = self.srv.validate_directory(str(self.work))
        self.assertIsNone(resolved)
        self.assertIn("no valid directories", err or "")

        os.environ["ASTRA_ALLOWED_ROOTS"] = "relative/dir"
        resolved, err = self.srv.validate_directory(str(self.work))
        self.assertIsNone(resolved)
        self.assertIn("absolute path", err or "")

        other = Path(self.tmpdir.name).resolve() / "other"
        other.mkdir()
        os.environ["ASTRA_ALLOWED_ROOTS"] = str(other)
        resolved, err = self.srv.validate_directory(str(self.work))
        self.assertIsNone(resolved)
        self.assertIn("outside ASTRA_ALLOWED_ROOTS", err or "")

        os.environ["ASTRA_ALLOWED_ROOTS"] = str(self.work)
        resolved, err = self.srv.validate_directory(str(self.work))
        self.assertIsNone(err)
        self.assertEqual(resolved, os.path.realpath(str(self.work)))

    def test_strict_input_validation(self) -> None:
        msg, is_err = self.srv.tool_astra_execute(
            1, {"prompt": "hi", "cwd": str(self.work), "sandbox": "danger-full-access"}
        )
        self.assertTrue(is_err)
        self.assertIn("disallowed", msg)

        msg, is_err = self.srv.tool_astra_execute(
            1, {"prompt": "hi", "cwd": str(self.work), "skip_git_repo_check": "false"}
        )
        self.assertTrue(is_err)
        self.assertIn("boolean", msg)

        for bad_timeout in [0, -5, True, "10", 99999]:
            msg, is_err = self.srv.tool_astra_execute(
                1, {"prompt": "hi", "cwd": str(self.work), "timeout_seconds": bad_timeout}
            )
            self.assertTrue(is_err, f"Expected failure for timeout={bad_timeout!r}")

        msg, is_err = self.srv.tool_astra_execute(
            1, {"prompt": "hi", "cwd": str(self.work), "reasoning_effort": 'high"\nfoo="bar'}
        )
        self.assertTrue(is_err)
        self.assertIn("reasoning_effort", msg)

        msg, is_err = self.srv.tool_astra_execute(
            1, {"prompt": "hi", "cwd": str(self.work), "model": "--bad-flag"}
        )
        self.assertTrue(is_err)
        self.assertIn("model", msg)

    def test_reply_rejects_foreign_or_invalid_session(self) -> None:
        msg, is_err = self.srv.tool_astra_reply(1, {"session_id": "--last", "prompt": "hi"})
        self.assertTrue(is_err)
        self.assertIn("UUID", msg)

        msg, is_err = self.srv.tool_astra_reply(
            1,
            {"session_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124", "prompt": "hi"},
        )
        self.assertTrue(is_err)
        self.assertIn("Unknown or foreign", msg)

    def test_env_allowlist_strips_unrelated_secrets(self) -> None:
        os.environ["SUPER_SECRET_TOKEN_XYZ"] = "do-not-leak"
        try:
            env = self.srv.build_env()
            self.assertNotIn("SUPER_SECRET_TOKEN_XYZ", env)
            self.assertEqual(env.get("ASTRA_MCP_ACTIVE"), "1")
            self.assertEqual(env.get("NO_COLOR"), "1")
        finally:
            os.environ.pop("SUPER_SECRET_TOKEN_XYZ", None)

    def test_jsonl_parser_lf_splitting_and_completion(self) -> None:
        # Unicode line separator inside a JSON string must not break parsing
        ev1 = json.dumps({"type": "thread.started", "thread_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124"})
        ev2 = json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "a\u2028b"}})
        ev3 = json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 2}})
        parsed = self.srv.parse_codex_jsonl(f"{ev1}\n{ev2}\n{ev3}\n")
        self.assertEqual(parsed["session_id"], "01a255eb-1fbd-7e80-9b29-ef66c2dac124")
        self.assertEqual(parsed["final_message"], "a\u2028b")
        self.assertTrue(parsed["turn_completed"])


class TestStdioProtocolIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tmpdir.name).resolve()
        self.work = self.root / "repo"
        self.work.mkdir()
        self.other = self.root / "other"
        self.other.mkdir()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _spawn(self, fake_codex: Path, extra_env: dict[str, str] | None = None) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env["CODEX_BIN"] = str(fake_codex)
        env["ASTRA_DEFAULT_MODEL"] = "gpt-6.2-astra"
        env["SECRET_SHOULD_NOT_LEAK"] = "topsecret"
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

    def _rpc(self, proc: subprocess.Popen[str], obj: object) -> dict | None:
        assert proc.stdin and proc.stdout
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()
        if isinstance(obj, dict) and "id" in obj:
            line = proc.stdout.readline()
            return json.loads(line)
        return None

    def test_protocol_envelope_lifecycle_and_stateful_session(self) -> None:
        fake = write_fake_codex(
            self.root,
            """
import json, os, sys
if "--version" in sys.argv:
    print("codex-cli 0.167.2-mock")
    sys.exit(0)
assert "SECRET_SHOULD_NOT_LEAK" not in os.environ, "secret leaked!"
prompt = sys.stdin.read()
sid = "01a255eb-1fbd-7e80-9b29-ef66c2dac124"
if "resume" in sys.argv:
    # Verify -C and -s precede resume
    r_idx = sys.argv.index("resume")
    assert "-C" in sys.argv[:r_idx] and "-s" in sys.argv[:r_idx], f"Missing overrides before resume: {sys.argv}"
    assert "--" in sys.argv[r_idx:], f"Missing -- separator: {sys.argv}"
    print(json.dumps({"type": "thread.started", "thread_id": sid}))
    print(json.dumps({"type": "turn.started"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "RESUMED:" + prompt}}))
    print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3}}))
    sys.exit(0)
if "INCOMPLETE_TEST" in prompt:
    print(json.dumps({"type": "thread.started", "thread_id": sid}))
    sys.exit(0)
print(json.dumps({"type": "thread.started", "thread_id": sid}))
print(json.dumps({"type": "turn.started"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "EXEC:" + prompt}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 4}}))
""",
        )

        proc = self._spawn(fake)
        try:
            assert proc.stdin and proc.stdout
            # Malformed JSON -> -32700
            proc.stdin.write("{not-json\n")
            proc.stdin.flush()
            resp = json.loads(proc.stdout.readline())
            self.assertEqual(resp["error"]["code"], -32700)

            # Tool call before initialize -> -32002
            resp = self._rpc(
                proc,
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "astra_health", "arguments": {}}},
            )
            self.assertEqual(resp["error"]["code"], -32002)

            # ID-less initialize (notification) must NOT emit a response; verify by sending ping next
            proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
                + "\n"
            )
            proc.stdin.flush()
            resp = self._rpc(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
            self.assertEqual(resp["id"], 2)

            # Proper initialize
            init = self._rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
                },
            )
            self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
            self._rpc(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

            # Batch array rejected on 2025-06-18
            proc.stdin.write(json.dumps([{"jsonrpc": "2.0", "id": 4, "method": "ping"}]) + "\n")
            proc.stdin.flush()
            batch_err = json.loads(proc.stdout.readline())
            self.assertEqual(batch_err["error"]["code"], -32600)

            # Unknown tool -> -32602
            unk = self._rpc(
                proc,
                {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}},
            )
            self.assertEqual(unk["error"]["code"], -32602)

            # Health passes
            health = self._rpc(
                proc,
                {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "astra_health", "arguments": {}}},
            )
            self.assertFalse(health["result"]["isError"])
            self.assertIn("codex-cli 0.167.2-mock", health["result"]["content"][0]["text"])

            # Incomplete run (exit 0, no turn.completed) -> isError=True
            inc = self._rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "astra_execute",
                        "arguments": {"prompt": "INCOMPLETE_TEST", "cwd": str(self.work), "sandbox": "read-only"},
                    },
                },
            )
            self.assertTrue(inc["result"]["isError"])
            self.assertIn("INCOMPLETE", inc["result"]["content"][0]["text"])

            # Valid execute
            ex = self._rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "astra_execute",
                        "arguments": {"prompt": "hello", "cwd": str(self.work), "sandbox": "read-only"},
                    },
                },
            )
            self.assertFalse(ex["result"]["isError"])
            self.assertIn("EXEC:hello", ex["result"]["content"][0]["text"])

            # Reply with mismatched cwd -> rejected
            bad_rep = self._rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "astra_reply",
                        "arguments": {
                            "session_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124",
                            "prompt": "follow up",
                            "cwd": str(self.other),
                        },
                    },
                },
            )
            self.assertTrue(bad_rep["result"]["isError"])
            self.assertIn("does not match", bad_rep["result"]["content"][0]["text"])

            # Valid reply
            rep = self._rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 10,
                    "method": "tools/call",
                    "params": {
                        "name": "astra_reply",
                        "arguments": {
                            "session_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124",
                            "prompt": "follow up",
                        },
                    },
                },
            )
            self.assertFalse(rep["result"]["isError"])
            self.assertIn("RESUMED:follow up", rep["result"]["content"][0]["text"])
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=10)

    def test_timeout_preserves_partial_session_id_and_cancellation_stops_run(self) -> None:
        fake = write_fake_codex(
            self.root,
            """
import json, sys, time
print(json.dumps({"type": "thread.started", "thread_id": "01a255eb-1fbd-7e80-9b29-ef66c2dac124"}), flush=True)
print(json.dumps({"type": "turn.started"}), flush=True)
time.sleep(30)
""",
        )
        proc = self._spawn(fake)
        try:
            self._rpc(
                proc,
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            )
            # 1) Timeout preserves session ID
            res = self._rpc(
                proc,
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "astra_execute",
                        "arguments": {
                            "prompt": "slow",
                            "cwd": str(self.work),
                            "sandbox": "read-only",
                            "timeout_seconds": 1,
                        },
                    },
                },
            )
            text = res["result"]["content"][0]["text"]
            self.assertTrue(res["result"]["isError"])
            self.assertIn("TIMED_OUT", text)
            self.assertIn("01a255eb-1fbd-7e80-9b29-ef66c2dac124", text)

            # 2) Cancellation terminates in-flight run quickly
            assert proc.stdin and proc.stdout
            t0 = time.monotonic()
            proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "astra_execute",
                            "arguments": {
                                "prompt": "slow2",
                                "cwd": str(self.work),
                                "sandbox": "read-only",
                                "timeout_seconds": 25,
                            },
                        },
                    }
                )
                + "\n"
            )
            proc.stdin.flush()
            time.sleep(0.3)
            proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 3}}) + "\n"
            )
            proc.stdin.flush()
            cancel_res = json.loads(proc.stdout.readline())
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 6.0)
            self.assertTrue(cancel_res["result"]["isError"])
            self.assertIn("CANCELLED", cancel_res["result"]["content"][0]["text"])
        finally:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            proc.wait(timeout=10)


if __name__ == "__main__":
    unittest.main()
