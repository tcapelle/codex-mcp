#!/usr/bin/env python3
"""Entrypoint for the zero-dependency Codex MCP stdio server."""

from pathlib import Path
import sys

SERVER_DIR = str(Path(__file__).resolve().parent)
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from codex_bridge.mcp_server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
