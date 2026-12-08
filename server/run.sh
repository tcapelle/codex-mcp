#!/bin/sh
set -eu

PLUGIN_ROOT="${1:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)}"
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$HOME/.cargo/bin:${PATH:-/usr/bin:/bin}"

if ! command -v uv >/dev/null 2>&1; then
  echo "[astra-executor-codex] uv not found on PATH ($PATH). Install uv from https://docs.astral.sh/uv/" >&2
  exit 127
fi

exec uv run --quiet --frozen --project "$PLUGIN_ROOT" python "$PLUGIN_ROOT/server/astra_mcp_server.py"
