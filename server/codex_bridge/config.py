"""Configuration, environment allowlisting, and input/path validation."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
from typing import Any, Self

SERVER_NAME = "codex-mcp"
SERVER_VERSION = "1.3.0"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({"2024-11-05", "2025-06-18"})

APP_URI = "ui://codex-executor/app.html"
APP_MIME = "text/html;profile=mcp-app"
PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_APP_HTML_PATH = PLUGIN_ROOT / "ui" / "codex_app.html"

RECURSION_ENV_VAR = "CODEX_MCP_ACTIVE"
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
MAX_SESSIONS_RETAINED = 200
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

API_KEY_ENV_VARS = ("OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL")
ALLOWED_AUTH_MODES = ("subscription", "api-key")

STANDARD_BIN_DIRS = (
    os.path.expanduser("~/.local/bin"),
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
)


def _parse_positive_int_env(
    name: str, default: int, *, minimum: int = 1, maximum: int = 3600
) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
    except ValueError:
        return default
    return val if minimum <= val <= maximum else default


@dataclass(frozen=True, slots=True)
class ServerConfig:
    default_model: str
    default_reasoning_effort: str
    auth_mode: str
    default_timeout: int
    max_timeout: int
    idle_timeout: int
    max_concurrent_runs: int
    ignore_user_config: bool
    app_html_path: Path

    @classmethod
    def from_env(cls) -> Self:
        default_timeout = _parse_positive_int_env(
            "CODEX_DEFAULT_TIMEOUT", 150, minimum=5, maximum=900
        )
        max_timeout = _parse_positive_int_env(
            "CODEX_MAX_TIMEOUT", 900, minimum=default_timeout, maximum=3600
        )
        idle_timeout = _parse_positive_int_env(
            "CODEX_IDLE_TIMEOUT", 120, minimum=0, maximum=3600
        )
        max_concurrent = _parse_positive_int_env(
            "CODEX_MAX_CONCURRENT_RUNS", 8, minimum=1, maximum=32
        )
        model = os.environ.get("CODEX_DEFAULT_MODEL", "gpt-6.2-astra").strip() or "gpt-6.2-astra"
        raw_effort = os.environ.get("CODEX_DEFAULT_REASONING_EFFORT", "high").strip().lower()
        effort = raw_effort if raw_effort in REASONING_EFFORT_CONFIG else "high"
        raw_auth = os.environ.get("CODEX_AUTH_MODE", "subscription").strip().lower()
        auth_mode = raw_auth if raw_auth in ALLOWED_AUTH_MODES else "subscription"
        ignore_cfg = os.environ.get("CODEX_IGNORE_USER_CONFIG", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        html_override = os.environ.get("CODEX_APP_HTML", "").strip()
        app_html = (
            Path(os.path.expanduser(html_override)) if html_override else DEFAULT_APP_HTML_PATH
        )
        return cls(
            default_model=model,
            default_reasoning_effort=effort,
            auth_mode=auth_mode,
            default_timeout=default_timeout,
            max_timeout=max_timeout,
            idle_timeout=idle_timeout,
            max_concurrent_runs=max_concurrent,
            ignore_user_config=ignore_cfg,
            app_html_path=app_html,
        )


def augmented_path(base_path: str | None = None) -> str:
    raw = os.environ.get("PATH", "") if base_path is None else base_path
    parts = [p for p in raw.split(":") if p]
    for extra in STANDARD_BIN_DIRS:
        if extra and extra not in parts and os.path.isdir(extra):
            parts.append(extra)
    return ":".join(parts)


def resolve_codex_bin() -> str | None:
    configured = os.environ.get("CODEX_BIN", "").strip()
    if configured:
        return os.path.realpath(os.path.expanduser(configured))
    return shutil.which("codex", path=augmented_path())


def stripped_api_env_vars() -> list[str]:
    """Return names (never values) of conflicting API-key env vars present in parent env."""
    return [k for k in API_KEY_ENV_VARS if os.environ.get(k, "").strip()]


def inspect_codex_auth() -> tuple[bool, str]:
    """Check ~/.codex/auth.json for ChatGPT subscription OAuth tokens without exposing secrets."""
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    auth_path = Path(os.path.expanduser(codex_home)) / "auth.json" if codex_home else Path.home() / ".codex" / "auth.json"
    if not auth_path.is_file():
        return False, f"missing {auth_path} (run: codex login)"
    try:
        import json

        doc = json.loads(auth_path.read_text(encoding="utf-8"))
    except Exception:
        return False, f"unreadable {auth_path} (run: codex login)"
    if not isinstance(doc, dict):
        return False, f"invalid {auth_path} (run: codex login)"
    mode = str(doc.get("auth_mode") or "").strip().lower()
    tokens = doc.get("tokens")
    has_tokens = isinstance(tokens, dict) and bool(
        str(tokens.get("access_token") or "").strip()
        or str(tokens.get("refresh_token") or "").strip()
    )
    if mode in ("apikey", "api_key", "api-key"):
        return False, f"{auth_path} is in apikey mode (run: codex login for ChatGPT subscription)"
    if mode == "chatgpt" or has_tokens:
        return True, f"verified ({mode or 'oauth'} OAuth, {auth_path})"
    return False, f"no ChatGPT OAuth tokens in {auth_path} (run: codex login)"


def build_env(auth_mode: str = "subscription") -> dict[str, str]:
    env = {k: os.environ[k] for k in ENV_ALLOWLIST if k in os.environ}
    if auth_mode == "api-key":
        for k in API_KEY_ENV_VARS:
            if k in os.environ:
                env[k] = os.environ[k]
    env["PATH"] = augmented_path(env.get("PATH", ""))
    env["NO_COLOR"] = "1"
    env[RECURSION_ENV_VAR] = "1"
    return env


def stat_id(path: str) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _ancestor_ids(path: str) -> list[tuple[int, int]]:
    ids: list[tuple[int, int]] = []
    cur = os.path.realpath(path)
    while True:
        sid = stat_id(cur)
        if sid is not None:
            ids.append(sid)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ids


def _is_same_or_descendant(candidate: str, ancestor: str) -> bool:
    anc_id = stat_id(ancestor)
    return anc_id is not None and anc_id in _ancestor_ids(candidate)


def _is_strict_ancestor(candidate: str, target: str) -> bool:
    cand_id = stat_id(candidate)
    if cand_id is None or not os.path.exists(target):
        return False
    return cand_id in _ancestor_ids(target)[1:]


def _restricted_paths() -> tuple[tuple[str, ...], tuple[str, ...], str, str]:
    home = os.path.realpath(os.path.expanduser("~"))
    gemini_dir = os.path.realpath(os.path.join(home, ".gemini"))
    worktrees_dir = os.path.realpath(os.path.join(home, ".gemini", "antigravity", "worktrees"))
    exact = (os.path.realpath("/"), home)
    subtrees = (
        os.path.realpath(os.path.join(home, ".ssh")),
        os.path.realpath(os.path.join(home, ".gnupg")),
        os.path.realpath(os.path.join(home, ".aws")),
        os.path.realpath(os.path.join(home, ".codex")),
        gemini_dir,
        os.path.realpath(os.path.join(home, ".config")),
        os.path.realpath("/etc"),
        os.path.realpath("/System"),
        os.path.realpath("/Library"),
    )
    return exact, subtrees, gemini_dir, worktrees_dir


def parse_allowed_roots() -> tuple[list[str] | None, str | None]:
    raw = os.environ.get("CODEX_ALLOWED_ROOTS")
    if raw is None or not raw.strip():
        return None, None
    roots: list[str] = []
    for entry in raw.split(":"):
        part = entry.strip()
        if not part:
            continue
        expanded = os.path.expanduser(part)
        if not os.path.isabs(expanded):
            return None, f"CODEX_ALLOWED_ROOTS entry must be an absolute path: {part}"
        resolved = os.path.realpath(expanded)
        if not os.path.isdir(resolved):
            return None, f"CODEX_ALLOWED_ROOTS entry is not an existing directory: {resolved}"
        roots.append(resolved)
    if not roots:
        return None, "CODEX_ALLOWED_ROOTS is set but contains no valid directories."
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

    cand_id = stat_id(resolved)
    if cand_id is None:
        return None, f"`{label}` cannot be stat'd: {resolved}"

    blocked_exact, blocked_subtrees, gemini_dir, worktrees_dir = _restricted_paths()
    for exact in blocked_exact:
        if stat_id(exact) == cand_id:
            return None, f"`{label}` cannot be a root or home directory: {resolved}"

    in_worktrees = _is_same_or_descendant(resolved, worktrees_dir)
    gemini_id = stat_id(gemini_dir)
    for blocked in blocked_subtrees:
        if not os.path.exists(blocked):
            continue
        if stat_id(blocked) == gemini_id and in_worktrees:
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
            return None, f"`{label}` is outside CODEX_ALLOWED_ROOTS: {resolved}"

    return resolved, None


def parse_bool_arg(args: dict[str, Any], key: str, default: bool) -> tuple[bool | None, str | None]:
    val = args.get(key)
    if val is None:
        return default, None
    if not isinstance(val, bool):
        return None, f"`{key}` must be a boolean."
    return val, None


def parse_timeout_arg(
    args: dict[str, Any], *, default: int, maximum: int
) -> tuple[int | None, str | None]:
    val = args.get("timeout_seconds")
    if val is None:
        return default, None
    if isinstance(val, bool) or not isinstance(val, int):
        return None, "`timeout_seconds` must be an integer."
    if not (1 <= val <= maximum):
        return None, f"`timeout_seconds` must be between 1 and {maximum}."
    return val, None


def parse_reasoning_effort(
    args: dict[str, Any], default: str | None = None
) -> tuple[str | None, str | None]:
    val = args.get("reasoning_effort")
    if val is None:
        return (REASONING_EFFORT_CONFIG[default] if default else None), None
    if not isinstance(val, str) or val not in REASONING_EFFORT_CONFIG:
        return None, f"`reasoning_effort` must be one of: {', '.join(REASONING_EFFORT_CONFIG)}."
    return REASONING_EFFORT_CONFIG[val], None


def parse_model_arg(
    args: dict[str, Any], default_model: str | None
) -> tuple[str | None, str | None]:
    val = args.get("model")
    if val is None:
        return default_model, None
    if not isinstance(val, str) or not val.strip():
        return None, "`model` must be a non-empty string."
    cleaned = val.strip()
    if cleaned.startswith("-") or any(c.isspace() for c in cleaned):
        return None, f"Invalid `model` value: {cleaned}"
    return cleaned, None
