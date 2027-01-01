import hmac
import json
import os
import tempfile
from typing import Any, List, Optional, Tuple

HARD_PAPER_ONLY: bool = True

DEFAULT_CORS_ORIGINS: List[str] = [
    "http://localhost:8888",
    "http://127.0.0.1:8888",
]

ALLOWED_ENV_KEYS = frozenset({
    "DELTA_API_KEY",
    "DELTA_API_SECRET",
    "COINDCX_API_KEY",
    "COINDCX_API_SECRET",
    "LIVE_TRADING_ENABLED",
    "PUSHKAR_API_TOKEN",
    "CORS_ALLOWED_ORIGINS",
    "PUSHKAR_ENABLE_DOCS",
    "PORT",
    "HOST",
})

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def is_paper_only() -> bool:
    """Server-side hard PAPER-only lock. Cannot be unlocked via API or .env."""
    return HARD_PAPER_ONLY


def atomic_write_text(path: str, content: str, mode: int = 0o600) -> None:
    """Atomically write UTF-8 text via temp file + fsync + os.replace."""
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        os.replace(tmp_path, abs_path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


def atomic_write_json(path: str, payload: Any, indent: int = 2, mode: int = 0o600) -> None:
    """Atomically serialize and write JSON data."""
    serialized = json.dumps(payload, indent=indent)
    atomic_write_text(path, serialized, mode=mode)


def sanitize_csv_cell(value: Any) -> Any:
    """
    Neutralize spreadsheet formula injection (CSV/Excel/Sheets).
    Numeric values (int/float, excluding bool) are preserved untouched.
    """
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    text = str(value)
    if not text:
        return text
    if text.startswith(_CSV_FORMULA_PREFIXES) or text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def contains_control_or_newline(value: str) -> bool:
    """Return True if value contains CR, LF, NUL, or other ASCII control characters."""
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def validate_env_value(field_name: str, value: Optional[str]) -> Optional[str]:
    """Validate a value destined for .env to prevent newline/control injection."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Invalid type for {field_name}; expected string.")
    if contains_control_or_newline(value):
        raise ValueError(
            f"Invalid characters in {field_name}: newlines and control characters are not allowed."
        )
    return value


def parse_cors_origins(raw: Optional[str]) -> List[str]:
    """Parse explicit CORS allow-list; wildcard '*' is strictly rejected."""
    if not raw or not raw.strip():
        return list(DEFAULT_CORS_ORIGINS)
    origins: List[str] = []
    for item in raw.split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        if origin == "*":
            raise ValueError("Wildcard CORS origin '*' is not permitted.")
        origins.append(origin)
    return origins or list(DEFAULT_CORS_ORIGINS)


def constant_time_token_equals(provided: str, expected: str) -> bool:
    """Constant-time token comparison safe for arbitrary UTF-8 strings."""
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def verify_api_tokens(
    expected_token: Optional[str],
    x_api_token: Optional[str],
    authorization: Optional[str],
) -> Tuple[bool, int, str]:
    """
    Validate API authentication using X-API-Token and/or Authorization: Bearer.
    Fails closed (HTTP 503) if expected_token is not configured.
    If both headers are provided, both must match expected_token.
    """
    expected = (expected_token or "").strip()
    if not expected:
        return (
            False,
            503,
            "API authentication token (PUSHKAR_API_TOKEN) is not configured on the server.",
        )

    candidates: List[str] = []
    has_x_api_token = False

    if x_api_token is not None:
        if not x_api_token.strip():
            return (False, 401, "Empty X-API-Token header.")
        candidates.append(x_api_token.strip())
        has_x_api_token = True

    if authorization is not None:
        parts = authorization.strip().split(None, 1)
        scheme = parts[0].lower() if parts else ""
        if scheme == "basic":
            # Basic Auth belongs to the reverse-proxy perimeter (e.g. Caddy).
            # When forwarded alongside X-API-Token, ignore it and verify X-API-Token.
            # Basic Auth alone never grants access to protected FastAPI endpoints.
            if not has_x_api_token:
                return (
                    False,
                    401,
                    "Authentication required. Provide X-API-Token or Authorization: Bearer <token>.",
                )
        elif scheme == "bearer":
            if len(parts) != 2 or not parts[1].strip():
                return (False, 401, "Invalid Authorization header. Expected 'Bearer <token>'.")
            candidates.append(parts[1].strip())
        else:
            return (False, 401, "Invalid Authorization header. Expected 'Bearer <token>'.")

    if not candidates:
        return (
            False,
            401,
            "Authentication required. Provide X-API-Token or Authorization: Bearer <token>.",
        )

    for candidate in candidates:
        if not constant_time_token_equals(candidate, expected):
            return (False, 401, "Invalid API authentication token.")

    return (True, 200, "Authenticated")
