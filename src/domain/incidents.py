"""Pure domain contract, cursor codec, deduplication, and redaction for Mino incidents."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import math
import re
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

from src.version import (
    DEFAULT_APP_VERSION,
    sanitize_app_version,
)


INCIDENT_SCHEMA_VERSION = "mino.incidents.v1"
PRODUCT_NAME = "mino"
DEFAULT_INSTANCE_ID = "mino-local"
CURSOR_VERSION = "v1"
DEFAULT_INCIDENTS_LIMIT = 100
MAX_INCIDENTS_LIMIT = 500
MAX_FINGERPRINT_LENGTH = 128
MAX_ERROR_REASON_LENGTH = 200
MAX_JSON_DECODE_DEPTH = 3

BEIJING_TZ = ZoneInfo("Asia/Shanghai")

SEVERITY_VALUES: tuple[str, ...] = ("critical", "high", "medium", "low")
SEVERITY_RANK: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}
INCIDENT_STATE_VALUES: tuple[str, ...] = ("active", "resolved")

SAFE_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
SAFE_REASON_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
SAFE_INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[(?:[0-9;]*m|[0-9;]+[HfABCDJK])")
_REAL_LINE_SPLIT_RE = re.compile(r"\r\n|\n|\r")
_UNICODE_HSPACE_RE = re.compile(r"[^\S\r\n]+")
# Match any URI scheme (http, https, postgresql, redis, mysql, mongodb+srv, file, ws, etc.)
_URI_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]{1,20}://[^\s'\"<>)\]]+")
_BEARER_BASIC_RE = re.compile(r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{4,}", re.IGNORECASE)
# Linear candidate matcher for "Token <val>" (opaque credential check done in O(len) Python to avoid backtracking).
_TOKEN_SCHEME_CANDIDATE_RE = re.compile(r"\b[Tt][Oo][Kk][Ee][Nn]\s+([A-Za-z0-9._~+/=-]+)")
# Linear-scanner key/delimiter definitions (strict O(N) single pass, run BEFORE URI/path/token
# passes so secret headers/KVs fail closed intact without regex backtracking).
def _reject_json_constant(constant: str) -> Any:
    raise ValueError(f"non-standard JSON constant not allowed: {constant}")


_KV_ASSIGN_OPS: frozenset[str] = frozenset("=:：")
_STRICT_JSON_DECODER = json.JSONDecoder(parse_constant=_reject_json_constant)
_MAX_EMBEDDED_JSON_DECODES = 16
# Complement container opener matcher: only allows `{ident}` template placeholders and
# `[tag]` log prefixes; every other `{` or `[` is treated as a strict JSON container.
_JSON_OPENER_RE = re.compile(
    r"\{(?![A-Za-z_][A-Za-z0-9_.-]{0,63}\})|\[(?![A-Za-z0-9_.:+-]{1,64}\])"
)
# Right-side punctuation after an embedded JSON replacement that does not need an inserted space.
_JSON_REPL_SAFE_RIGHT_CHARS: frozenset[str] = frozenset(";,.:!?)]}，；。：！？）］｝")
_QUOTE_CLOSE_MAP: dict[str, str] = {
    '"': '"',
    "'": "'",
    "“": "”",
    "‘": "’",
}
_HTTP_SECRET_HEADER_KEYS: frozenset[str] = frozenset({
    "authorization",
    "proxy-authorization",
    "cookie",
    "set-cookie",
    "x-api-key",
    "x-auth-key",
    "x-auth-token",
    "x-access-token",
    "x-refresh-token",
    "x-secret-key",
})
_SECRET_OR_ID_KEYS: frozenset[str] = frozenset({
    "app_secret",
    "app-secret",
    "client_secret",
    "client-secret",
    "secret",
    "password",
    "passwd",
    "pwd",
    "api_key",
    "api-key",
    "apikey",
    "access_key",
    "access-key",
    "auth_key",
    "auth-key",
    "access_token",
    "access-token",
    "tenant_access_token",
    "tenant-access-token",
    "app_access_token",
    "app-access-token",
    "user_access_token",
    "user-access-token",
    "refresh_token",
    "refresh-token",
    "read_token",
    "read-token",
    "auth_token",
    "auth-token",
    "token",
    "private_key",
    "private-key",
    "credential",
    "credentials",
    "acc_id",
    "account_id",
    "trd_acc",
    "user_id",
    "open_id",
    "union_id",
    "chat_id",
    "email",
    "phone",
    "mobile",
})
_SECRET_KEY_SINGLE_SEGMENTS: frozenset[str] = frozenset({
    "secret",
    "password",
    "passwd",
    "pwd",
    "cookie",
    "cookies",
    "credential",
    "credentials",
    "apikey",
    "passphrase",
    "authorization",
})
_SECRET_KEY_ADJACENT_PAIRS: frozenset[tuple[str, str]] = frozenset({
    ("private", "key"),
    ("api", "key"),
    ("access", "key"),
    ("auth", "key"),
    ("signing", "key"),
    ("encryption", "key"),
    ("master", "key"),
    ("session", "key"),
})
_SECRET_TOKEN_PREFIXES: frozenset[str] = frozenset({
    "access",
    "refresh",
    "auth",
    "id",
    "session",
    "bearer",
    "csrf",
    "bot",
    "oauth",
    "read",
    "write",
    "api",
    "client",
    "user",
    "app",
    "tenant",
})
_FINANCIAL_KEYS: frozenset[str] = frozenset({
    "total_value",
    "signed_amount",
    "amount",
    "balance",
    "cash_value",
    "quantity",
    "avg_cost",
    "nav",
    "pnl",
    "price",
})
_ENV_SECRET_SUBSTRS: tuple[str, ...] = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "PWD",
    "API_KEY",
    "APIKEY",
    "CREDENTIAL",
    "COOKIE",
    "PRIVATE_KEY",
    "ACCESS_KEY",
    "AUTH_KEY",
)
_CURRENCY_SYMBOLS: frozenset[str] = frozenset("$¥￥€£")
_CURRENCY_CODES: frozenset[str] = frozenset({"cny", "usd", "hkd", "eur", "gbp", "jpy"})
_SIGN_CHARS: frozenset[str] = frozenset({"+", "-", "\u2212"})
_DECIMAL_POINTS: frozenset[str] = frozenset({".", "\uff0e"})
_GROUP_COMMAS: frozenset[str] = frozenset({",", "\uff0c"})
_OPEN_PARENS: frozenset[str] = frozenset({"(", "\uff08"})
_CLOSE_PARENS: frozenset[str] = frozenset({")", "\uff09"})
_MAGNITUDE_SUFFIXES: frozenset[str] = frozenset("KkMmBb")
_EMAIL_LOCAL_CHARS: frozenset[str] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._%+-"
)
_EMAIL_DOMAIN_CHARS: frozenset[str] = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789.-"
)
_CURRENCY_CODE_PATTERN = r"(?:CNY|USD|HKD|EUR|GBP|JPY)"
_SIGN_PATTERN = r"[-+\u2212]"
_FINANCIAL_NUM_CORE = (
    r"(?:\d+(?:[,\uff0c]\d+|[^\S\r\n]\d{3}(?!\d))*"
    r"(?:[.\uff0e]\d+(?:[eE][-+\u2212]?\d+)?|[.\uff0e][eE][-+\u2212]?\d+|(?:[eE][-+\u2212]?\d+)?)"
    r"|[.\uff0e]\d+(?:[eE][-+\u2212]?\d+)?)"
    r"(?:[KkMmBb](?![A-Za-z0-9_]))?"
)
_FINANCIAL_NUM_CORE_SIGNED = rf"(?:{_SIGN_PATTERN}[^\S\r\n]*)?{_FINANCIAL_NUM_CORE}"
_FINANCIAL_NUM_ATOM = (
    rf"(?:{_CURRENCY_CODE_PATTERN}(?![A-Za-z_])[^\S\r\n]*"
    rf"(?:[\(\uff08][^\S\r\n]*{_FINANCIAL_NUM_CORE_SIGNED}[^\S\r\n]*[\)\uff09]|{_FINANCIAL_NUM_CORE_SIGNED})|"
    rf"(?:{_SIGN_PATTERN}[^\S\r\n]*)?(?:[$¥￥€£][^\S\r\n]*"
    rf"(?:[\(\uff08][^\S\r\n]*{_FINANCIAL_NUM_CORE_SIGNED}[^\S\r\n]*[\)\uff09]|{_FINANCIAL_NUM_CORE_SIGNED})|{_FINANCIAL_NUM_CORE})"
    rf"(?:[^\S\r\n]*{_CURRENCY_CODE_PATTERN}(?![A-Za-z0-9_]))?)"
)
_FINANCIAL_NUM_BODY = (
    rf"(?:[\(\uff08][^\S\r\n]*{_FINANCIAL_NUM_ATOM}[^\S\r\n]*[\)\uff09]"
    rf"(?:[^\S\r\n]*{_CURRENCY_CODE_PATTERN}(?![A-Za-z0-9_]))?|"
    rf"{_FINANCIAL_NUM_ATOM})"
)
_FINANCIAL_UNQUOTED_VAL_RE = re.compile(_FINANCIAL_NUM_BODY, re.IGNORECASE)
_FINANCIAL_VAL_RE = re.compile(
    rf"(?:\\*[\"'“‘][^\S\r\n]*{_FINANCIAL_NUM_BODY}[^\S\r\n]*\\*[\"'”’]|{_FINANCIAL_NUM_BODY})",
    re.IGNORECASE,
)
_JWT_RE = re.compile(
    r"(?:(?<=^)|(?<=[^A-Za-z0-9]))eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?:\.[A-Za-z0-9_-]{4,})?"
)
# Prefixed secrets/IDs: uses non-alnum left boundary so underscore-joined tokens (e.g. req_t_...,
# req_u_..., req_bascn..., req_ghp_...) are always caught; un-underscored Feishu prefixes
# (bascn/tbl/fld/rec) require at least one digit or uppercase letter so normal English words
# like "recovered" or "reconciliation" are never redacted.
_PREFIXED_TOKEN_RE = re.compile(
    r"(?:(?<=^)|(?<=[^A-Za-z0-9]))"
    r"(?:(?:sk|pk|ghp|gho|ghu|ghs|ghr|glpat|xox[baprs]|cli|bascn|tbl|fld|rec|ou|oc|ft|t|u)_[A-Za-z0-9_-]{4,}|"
    r"(?:sk|ghp|gho|glpat|xox[baprs]|t|u)-[A-Za-z0-9_-]{4,}|"
    r"(?:AKIA|ASIA)[0-9A-Z]{12,}(?![A-Za-z0-9])|"
    r"(?:bascn|tbl|fld|rec)(?=[A-Za-z0-9]*[0-9A-Z])[A-Za-z0-9]{6,}(?![A-Za-z0-9]))"
)
_SENSITIVE_REQUEST_ID_SUBSTR_RE = re.compile(
    r"(?:secret|token|password|passwd|api_key|apikey|bearer|credential)",
    re.IGNORECASE,
)
_PHONE_RE = re.compile(
    r"(?:(?<=^)|(?<=[^A-Za-z0-9_])|(?<=(?<![A-Za-z0-9_])(?:CNY|USD|HKD|EUR|GBP|JPY)))"
    r"(?:\+?\d{1,3}[-.\s]?)?(?:1[3-9]\d{9}|\d{3}[-.\s]\d{3,4}[-.\s]\d{4})"
    r"(?=$|[^A-Za-z0-9_]|(?:CNY|USD|HKD|EUR|GBP|JPY)(?=$|[^A-Za-z0-9_]))",
    re.IGNORECASE,
)
# Sensitive root paths allow spaces within path segments up to clear punctuation delimiters.
_WINDOWS_PATH_RE = re.compile(r"\b[A-Za-z]:\\[^\n\r\t'\",;:)\]}]+")
_REL_HOME_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s'\"(\[=:,]))(?:~|\.\.)/[^\n\r\t'\",;:)\]}]+")
_UNIX_SENSITIVE_ROOT_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s'\"(\[=:,]))/"
    r"(?:etc|var|opt|home|Users|tmp|private|Volumes|root|srv|run)/[^\n\r\t'\",;:)\]}]+"
)
_UNIX_GENERIC_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s'\"(\[=:,]))/(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]+"
)
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b")
_LONG_DIGITS_RE = re.compile(r"\b\d{8,}\b")
_LONG_HEX_RE = re.compile(r"\b[0-9a-fA-F]{32,}\b")
_CONSECUTIVE_REDACTED_RE = re.compile(r"\[REDACTED\](?:\s*\[REDACTED\])+")

_JSON_SAFE_DIAGNOSTIC_KEYS = frozenset({
    "error",
    "message",
    "reason",
    "detail",
    "details",
    "error_code",
    "reason_code",
    "code",
    "status",
    "stage",
    "check_id",
    "dataset_id",
})
_JSON_SENSITIVE_KEY_EXACT = _HTTP_SECRET_HEADER_KEYS | frozenset({
    "password",
    "passwd",
    "pwd",
    "secret",
    "app_secret",
    "app-secret",
    "client_secret",
    "client-secret",
    "token",
    "access_token",
    "access-token",
    "tenant_access_token",
    "tenant-access-token",
    "app_access_token",
    "app-access-token",
    "user_access_token",
    "user-access-token",
    "refresh_token",
    "refresh-token",
    "read_token",
    "read-token",
    "auth_token",
    "auth-token",
    "api_key",
    "api-key",
    "apikey",
    "x_api_key",
    "access_key",
    "access-key",
    "auth_key",
    "auth-key",
    "x_auth_key",
    "x_auth_token",
    "x_access_token",
    "x_refresh_token",
    "x_secret_key",
    "proxy_authorization",
    "set_cookie",
    "private_key",
    "private-key",
    "credential",
    "credentials",
    "account_id",
    "acc_id",
    "trd_acc",
    "user_id",
    "open_id",
    "union_id",
    "chat_id",
    "email",
    "phone",
    "mobile",
    "balance",
    "total_value",
    "signed_amount",
    "amount",
    "cash_value",
    "quantity",
    "avg_cost",
    "nav",
    "pnl",
    "price",
    "holdings",
    "positions",
})

EVENT_ALLOWED_KEYS: tuple[str, ...] = (
    "product",
    "instance",
    "severity",
    "error_code",
    "fingerprint",
    "summary",
    "occurred_at",
    "first_seen_at",
    "occurrence_count",
    "source",
    "account",
    "suggested_readback_cmd",
    "app_version",
    "error_reason",
    "state",
)


class IncidentCursorError(ValueError):
    """Raised when an incremental incident cursor is malformed or invalid."""

    code = "INVALID_CURSOR"
    status_code = 400

    def __init__(self, message: str = "invalid incident cursor") -> None:
        self.details: dict[str, Any] = {}
        super().__init__(f"{self.code}: {message}")


def normalize_timestamp_to_utc(
    value: Any,
    *,
    naive_tz: ZoneInfo = BEIJING_TZ,
) -> Optional[datetime]:
    """Parse an ISO8601 timestamp or datetime into a timezone-aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value).strip()
        if not raw:
            return None
        candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            dt = datetime.fromisoformat(candidate)
        except ValueError:
            dt = None
            for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
                try:
                    dt = datetime.strptime(raw, fmt)
                    break
                except ValueError:
                    continue
            if dt is None:
                return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=naive_tz)
    return dt.astimezone(UTC)


def format_utc_microseconds(dt: datetime) -> str:
    """Format a datetime as canonical fixed-width 6-digit microsecond UTC RFC3339."""
    utc_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def utc_day_start(dt: datetime) -> datetime:
    """Return 00:00:00.000000Z of the UTC calendar day for dt."""
    utc_dt = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return datetime(utc_dt.year, utc_dt.month, utc_dt.day, tzinfo=UTC)


def sanitize_account(value: Any) -> Optional[str]:
    """Validate a logical Mino account ID against the safe whitelist regex."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or not SAFE_ACCOUNT_RE.fullmatch(text):
        return None
    return text


def sanitize_scan_scope(raw_scope: Any) -> str:
    """Whitelist cash-flow scan scope to 'all', 'account:<safe_account>', or 'scoped'."""
    raw = str(raw_scope or "").strip()
    if raw.lower() in {"", "all", "*"}:
        return "all"
    candidate = raw[len("account:"):] if raw.lower().startswith("account:") else raw
    safe_acc = sanitize_account(candidate)
    if safe_acc:
        return f"account:{safe_acc}"
    return "scoped"


def sanitize_request_id(value: Any) -> Optional[str]:
    """Validate a sync request ID against the safe whitelist regex and reject secret/token shapes."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or not SAFE_REQUEST_ID_RE.fullmatch(text):
        return None
    if (
        _PREFIXED_TOKEN_RE.search(text)
        or _JWT_RE.search(text)
        or _LONG_HEX_RE.search(text)
        or _SENSITIVE_REQUEST_ID_SUBSTR_RE.search(text)
    ):
        return None
    return text


def sanitize_reason_code(value: Any, *, fallback: str) -> str:
    """Validate an uppercase machine reason code, falling back safely if invalid."""
    if value is None:
        return fallback
    text = str(value).strip().upper()
    if not text or not SAFE_REASON_CODE_RE.fullmatch(text):
        return fallback
    return text


def sanitize_instance_id(value: Any) -> Optional[str]:
    """Validate an instance identifier against the safe whitelist regex."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or not SAFE_INSTANCE_RE.fullmatch(text):
        return None
    return text


def sanitize_incident_state(value: Any) -> Optional[str]:
    """Validate lifecycle state ('active' or 'resolved')."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in INCIDENT_STATE_VALUES:
        return text
    return None


_CAMEL_TO_SNAKE_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


def _camel_to_snake_lower(raw: str) -> str:
    """Split camelCase/PascalCase boundaries into snake_case lowercase without altering hyphens."""
    return _CAMEL_TO_SNAKE_RE.sub("_", raw).lower()


def _is_env_secret_key(raw_key: str) -> bool:
    """Single source of truth for uppercase environment-variable secret key names."""
    if not raw_key or "-" in raw_key or not raw_key.isupper():
        return False
    return any(sub in raw_key for sub in _ENV_SECRET_SUBSTRS)


_HYPHEN_NEGATION_PREFIXES: tuple[str, ...] = ("non-", "no-", "not-")


def _is_secret_key_name(key_raw: str) -> bool:
    """Single source of truth for secret/credential/ID key names across KV and JSON paths.

    Splits camelCase, PascalCase, snake_case, and hyphenated kebab-case names into lowercase
    word segments and matches sensitive segments, adjacent key pairs, and token prefixes
    while explicitly excluding non-target/negated controls (``X-Cookie``, ``non-*``/``no-*``/
    ``not-*``, ``tokenCount``/``token-count``/``token_count``).
    """
    key_lower = key_raw.lower()
    if key_lower in _HTTP_SECRET_HEADER_KEYS or key_lower in _SECRET_OR_ID_KEYS:
        return True
    if key_lower == "x-cookie" or key_lower.startswith(_HYPHEN_NEGATION_PREFIXES):
        return False
    if _is_env_secret_key(key_raw):
        return True
    snake = _camel_to_snake_lower(key_raw).replace("-", "_")
    if snake in _SECRET_OR_ID_KEYS:
        return True
    parts = [p for p in snake.split("_") if p]
    if not parts:
        return False
    if any(p in _SECRET_KEY_SINGLE_SEGMENTS for p in parts):
        return True
    if parts[-1] == "token":
        return True
    for idx in range(len(parts) - 1):
        a, b = parts[idx], parts[idx + 1]
        if (a, b) in _SECRET_KEY_ADJACENT_PAIRS:
            return True
        if b == "token" and a in _SECRET_TOKEN_PREFIXES:
            return True
    return False


_KEY_PATH_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


def _is_sensitive_json_key(key: str) -> bool:
    raw = str(key or "").strip()
    if not raw:
        return True
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in raw):
        return True
    if raw[0] in ("[", "."):
        return True
    for base in _KEY_PATH_TOKEN_RE.findall(raw):
        norm = base.lower()
        snake = _camel_to_snake_lower(base).replace("-", "_")
        if norm in _JSON_SAFE_DIAGNOSTIC_KEYS or snake in _JSON_SAFE_DIAGNOSTIC_KEYS:
            continue
        if norm == "x-cookie" or norm.startswith(_HYPHEN_NEGATION_PREFIXES):
            continue
        if _is_secret_key_name(base) or norm in _JSON_SENSITIVE_KEY_EXACT or snake in _JSON_SENSITIVE_KEY_EXACT:
            return True
    return False


def _extract_safe_json_diagnostics(obj: Any, *, depth: int = 0) -> list[str]:
    """Recursively project only non-sensitive diagnostic values from structured JSON payloads."""
    if depth > 4 or obj is None:
        return []
    if isinstance(obj, Mapping):
        parts: list[str] = []
        for raw_key, raw_val in obj.items():
            key_str = str(raw_key or "").strip()
            if _is_sensitive_json_key(key_str):
                continue
            if key_str.lower() in _JSON_SAFE_DIAGNOSTIC_KEYS:
                if isinstance(raw_val, (str, int, float)) and not isinstance(raw_val, bool):
                    val_str = str(raw_val).strip()
                    if val_str:
                        parts.append(val_str)
                elif isinstance(raw_val, (Mapping, list)):
                    parts.extend(_extract_safe_json_diagnostics(raw_val, depth=depth + 1))
            elif isinstance(raw_val, (Mapping, list)):
                parts.extend(_extract_safe_json_diagnostics(raw_val, depth=depth + 1))
        return parts
    if isinstance(obj, list):
        parts = []
        for item in obj[:10]:
            parts.extend(_extract_safe_json_diagnostics(item, depth=depth + 1))
        return parts
    return []


def _is_kv_left_boundary(text: str, pos: int) -> bool:
    """Universal complement left boundary: any non-identifier character (or start).

    A standalone ``[`` is self-delimiting so subscripted paths after numeric prefixes
    (e.g. ``0["token"]=DUMMY``, ``row 0["balance"]=123.45``) are recognized.
    A hyphen ``-`` blocks the boundary ONLY when immediately preceded by an ASCII identifier
    character (compound names like ``X-Cookie``, ``set-cookie``, ``non-secret``), while a
    standalone hyphen (e.g. ``[warn]-Cookie:``, `` -Cookie:``, ``--Cookie:``) acts as a delimiter.
    """
    if pos == 0:
        return True
    if pos < len(text) and text[pos] == "[":
        return True
    ch = text[pos - 1]
    if _is_ascii_ident_char(ch):
        return False
    if ch == "-":
        return not (pos >= 2 and _is_ascii_ident_char(text[pos - 2]))
    return True


def _is_ascii_ident_char(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "_"


def _scan_compound_ident_end(text: str, start: int) -> int:
    """Scan an ASCII identifier allowing internal single hyphens flanked by ident chars."""
    n = len(text)
    j = start
    while j < n:
        c = text[j]
        if _is_ascii_ident_char(c):
            j += 1
        elif c == "-" and j > start and j + 1 < n and _is_ascii_ident_char(text[j + 1]):
            j += 1
        else:
            break
    return j


_MAX_SUBSCRIPT_HORIZ_SPACES = 64
_MAX_KV_KEY_PATH_CHARS = 256


def _is_horiz_space(ch: str) -> bool:
    return ch.isspace() and ch not in "\r\n"


def _skip_horiz_spaces_fwd(text: str, pos: int) -> int:
    n = len(text)
    j = pos
    steps = 0
    while j < n and _is_horiz_space(text[j]) and steps < _MAX_SUBSCRIPT_HORIZ_SPACES:
        j += 1
        steps += 1
    return j


def _scan_kv_key_bracket_end(text: str, open_pos: int, max_end: int) -> Optional[int]:
    """Linearly scan a single ``[...]`` subscript up to ``max_end`` (no newlines), respecting
    plain quotes (``'...'``/``"..."``), paired backslash-escaped quotes (``\\'...\\'``/``\\"...\\"``),
    inner escaped quotes, and nested brackets."""
    limit = min(len(text), max_end)
    j = open_pos + 1
    in_quote: Optional[str] = None
    quote_bs = 0
    depth = 1
    while j < limit:
        c = text[j]
        if c in "\r\n":
            return None
        if in_quote is not None:
            if c == "\\":
                bs_end = j
                while bs_end < limit and text[bs_end] == "\\":
                    bs_end += 1
                bs_count = bs_end - j
                if bs_end < limit and text[bs_end] == in_quote:
                    if (quote_bs == 0 and bs_count % 2 == 0) or (quote_bs >= 1 and bs_count == quote_bs):
                        in_quote = None
                    j = bs_end + 1
                    continue
                if bs_end < limit and text[bs_end] in "\r\n":
                    return None
                j = bs_end
                continue
            if c == in_quote and quote_bs == 0:
                in_quote = None
            j += 1
            continue
        if c == "\\":
            bs_end = j
            while bs_end < limit and text[bs_end] == "\\":
                bs_end += 1
            if bs_end < limit and text[bs_end] in ("'", '"'):
                in_quote = text[bs_end]
                quote_bs = bs_end - j
                j = bs_end + 1
                continue
            j = bs_end
            continue
        if c in ("'", '"'):
            in_quote = c
            quote_bs = 0
            j += 1
            continue
        if c == "[":
            depth += 1
            j += 1
            continue
        if c == "]":
            depth -= 1
            if depth == 0:
                return j + 1
        j += 1
    return None


def _is_path_segment_char(ch: str) -> bool:
    """UAX #31 identifier continue character (including combining marks & ZWNJ/ZWJ) plus hyphen."""
    return ch in ("-", "\u200c", "\u200d") or ("a" + ch).isidentifier()


def _is_key_root_start(ch: str) -> bool:
    """UAX #31 identifier start character (guarantees ``_is_path_segment_char(ch)`` is True)."""
    return ch == "_" or ch.isidentifier()


def _scan_key_root_end(text: str, start: int) -> int:
    """Scan a Unicode or ASCII key root allowing internal single hyphens flanked by ident chars."""
    n = len(text)
    j = start
    while j < n:
        c = text[j]
        if c != "-" and _is_path_segment_char(c):
            j += 1
        elif (
            c == "-"
            and j > start
            and j + 1 < n
            and text[j + 1] != "-"
            and _is_path_segment_char(text[j + 1])
        ):
            j += 1
        else:
            break
    return j


_SAFE_QUOTED_SUBSCRIPT_TOKEN_RE = re.compile(
    r"\[[^\S\r\n]{0,16}(?:"
    r"'[A-Za-z0-9_.:+-]{1,64}'|"
    r'"[A-Za-z0-9_.:+-]{1,64}"|'
    r"\\'[A-Za-z0-9_.:+-]{1,64}\\'|"
    r'\\"[A-Za-z0-9_.:+-]{1,64}\\"'
    r")[^\S\r\n]{0,16}\]"
)


def _skip_kv_key_path_suffix(text: str, pos: int) -> int:
    """Linearly skip a bounded key path suffix (``[...]`` subscripts and ``.segment``/``."segment"``
    dot segments) allowing bounded horizontal whitespace (no newlines) before brackets and after
    dots, in O(1) bounded work (<= _MAX_KV_KEY_PATH_CHARS)."""
    n = len(text)
    max_end = min(n, pos + _MAX_KV_KEY_PATH_CHARS)
    j = pos
    while j < max_end:
        k = _skip_horiz_spaces_fwd(text, j)
        if k >= max_end:
            break
        ch = text[k]
        if ch == "[":
            end_b = _scan_kv_key_bracket_end(text, k, max_end)
            if end_b is None:
                break
            j = end_b
            continue
        if ch == ".":
            seg_start = _skip_horiz_spaces_fwd(text, k + 1)
            if seg_start >= max_end:
                break
            if text[seg_start] in _QUOTE_CLOSE_MAP:
                close_q = _QUOTE_CLOSE_MAP[text[seg_start]]
                q_end = seg_start + 1
                while q_end < max_end and text[q_end] not in "\r\n":
                    if text[q_end] == "\\" and q_end + 1 < max_end:
                        q_end += 2
                        continue
                    if text[q_end] == close_q:
                        j = q_end + 1
                        break
                    q_end += 1
                else:
                    break
                continue
            if _is_path_segment_char(text[seg_start]):
                seg_end = seg_start + 1
                while seg_end < max_end and _is_path_segment_char(text[seg_end]):
                    seg_end += 1
                j = seg_end
                continue
        break
    return j


_KV_ROOT_ESCAPE_RE = re.compile(r"\\{1,2}u[0-9A-Fa-f]{4}")


def _decode_kv_quoted_inner(inner: str, quote_char: str) -> Optional[str]:
    """Safely decode JSON-style escape sequences inside a bounded quoted key/subscript literal."""
    if quote_char == "'":
        buf: list[str] = []
        idx = 0
        m = len(inner)
        while idx < m:
            c = inner[idx]
            if c == "\\" and idx + 1 < m:
                nxt = inner[idx + 1]
                if nxt == "'":
                    buf.append("'")
                else:
                    buf.append("\\")
                    buf.append(nxt)
                idx += 2
                continue
            if c == '"':
                buf.append('\\"')
            else:
                buf.append(c)
            idx += 1
        candidate = "".join(buf)
    else:
        candidate = inner
    try:
        decoded = _STRICT_JSON_DECODER.decode('"' + candidate + '"')
    except Exception:
        return None
    if not isinstance(decoded, str):
        return None
    # One bounded extra pass for double-escaped literals like `\"\\u0074oken\"`.
    if "\\" in decoded and decoded != candidate:
        try:
            decoded2 = _STRICT_JSON_DECODER.decode('"' + decoded + '"')
            if isinstance(decoded2, str):
                decoded = decoded2
        except Exception:
            pass
    return decoded


def _extract_kv_path_tokens(
    path_text: str,
    *,
    outer_quote: Optional[str] = None,
) -> list[str]:
    """Extract ASCII/hyphenated tokens from a bounded KV key path, decoding escaped quoted segments."""
    tokens = _KEY_PATH_TOKEN_RE.findall(path_text)
    if "\\" not in path_text:
        return tokens
    extra: list[str] = []
    if outer_quote in ('"', "'"):
        decoded_outer = _decode_kv_quoted_inner(path_text, outer_quote)
        if decoded_outer:
            extra.extend(_KEY_PATH_TOKEN_RE.findall(decoded_outer))
    m = len(path_text)
    idx = 0
    while idx < m:
        c = path_text[idx]
        bs_count = 0
        if c == "\\":
            bs_end = idx
            while bs_end < m and path_text[bs_end] == "\\":
                bs_end += 1
            if bs_end < m and path_text[bs_end] in ('"', "'"):
                bs_count = bs_end - idx
                q_char = path_text[bs_end]
                inner_start = bs_end + 1
            else:
                idx = bs_end
                continue
        elif c in ('"', "'"):
            q_char = c
            inner_start = idx + 1
        else:
            idx += 1
            continue

        k = inner_start
        closed_at: Optional[int] = None
        while k < m:
            ck = path_text[k]
            if ck == "\\":
                be = k
                while be < m and path_text[be] == "\\":
                    be += 1
                bc = be - k
                if be < m and path_text[be] == q_char:
                    if (bs_count == 0 and bc % 2 == 0) or (bs_count >= 1 and bc == bs_count):
                        closed_at = k if bs_count >= 1 else be
                        idx = be + 1
                        break
                    k = be + 1
                    continue
                k = be
                continue
            if ck == q_char and bs_count == 0:
                closed_at = k
                idx = k + 1
                break
            k += 1
        if closed_at is None:
            break
        raw_inner = path_text[inner_start:closed_at]
        if "\\" in raw_inner:
            decoded = _decode_kv_quoted_inner(raw_inner, q_char)
            if decoded:
                extra.extend(_KEY_PATH_TOKEN_RE.findall(decoded))
    if extra:
        tokens.extend(extra)
    return tokens


def _scan_quoted_key_root_end(text: str, start: int, limit: int) -> int:
    """Scan a quoted key root allowing inline ``\\uHHHH`` / ``\\\\uHHHH`` escapes without spaces."""
    j = start
    while j < limit:
        c = text[j]
        if c == "\\":
            m_esc = _KV_ROOT_ESCAPE_RE.match(text, j)
            if m_esc is not None and m_esc.end() <= limit:
                j = m_esc.end()
                continue
            break
        if c != "-" and _is_path_segment_char(c):
            j += 1
        elif (
            c == "-"
            and j > start
            and j + 1 < limit
            and text[j + 1] != "-"
            and (_is_path_segment_char(text[j + 1]) or _KV_ROOT_ESCAPE_RE.match(text, j + 1) is not None)
        ):
            j += 1
        else:
            break
    return j


def _try_parse_kv_header_at(text: str, pos: int) -> Optional[tuple[str, int]]:
    """Deterministic O(1)-bounded parser for sensitive Authorization/KV headers at ``pos``.

    Supports Unicode/ASCII key roots, optional backslash-escaped or plain ASCII/CJK quotes
    around the key name (with optional bounded horizontal whitespace inside quotes), optional
    bounded path suffixes (``[...]`` subscripts and ``.segment``/``."segment"`` dot segments),
    unified token extraction via ``_KEY_PATH_TOKEN_RE`` (with safe decoding of escaped quoted
    segments like ``0["\\u0074oken"]``), and assignment operators ``=``, ``:``, and fullwidth ``：``.
    """
    n = len(text)
    win_end = min(n, pos + _MAX_KV_KEY_PATH_CHARS + 64)
    window = text[pos:win_end]
    if "=" not in window and ":" not in window and "：" not in window:
        return None

    j = pos
    key_close_quote: Optional[str] = None
    bs_start = j
    while j < n and text[j] == "\\":
        j += 1
    if j < n and text[j] in _QUOTE_CLOSE_MAP:
        key_close_quote = _QUOTE_CLOSE_MAP[text[j]]
        j += 1
        j = _skip_horiz_spaces_fwd(text, j)
    elif j > bs_start:
        return None

    ident_start = j
    if j >= n:
        return None
    if key_close_quote is not None:
        root_limit = min(n, ident_start + _MAX_KV_KEY_PATH_CHARS)
        j = _scan_quoted_key_root_end(text, ident_start, root_limit)
        if j == ident_start:
            return None
    elif _is_key_root_start(text[j]):
        j = _scan_key_root_end(text, ident_start)
    elif text[j] == "[":
        end_b = _scan_kv_key_bracket_end(text, j, min(n, j + _MAX_KV_KEY_PATH_CHARS))
        if end_b is None:
            return None
        j = end_b
    else:
        return None

    quoted_inner_end: Optional[int] = None
    if key_close_quote is not None:
        j = _skip_kv_key_path_suffix(text, j)
        quoted_inner_end = j
        j = _skip_horiz_spaces_fwd(text, j)
        while j < n and text[j] == "\\":
            j += 1
        if j >= n or text[j] != key_close_quote:
            return None
        j += 1
        j = _skip_kv_key_path_suffix(text, j)
    else:
        j = _skip_kv_key_path_suffix(text, j)
    path_end = j

    while j < n and text[j].isspace():
        j += 1
    if j >= n or text[j] not in _KV_ASSIGN_OPS:
        return None
    j += 1
    while j < n and text[j].isspace():
        j += 1

    path_text = text[ident_start:path_end]
    if quoted_inner_end is not None and key_close_quote in ('"', "'"):
        inner_tokens = _extract_kv_path_tokens(
            text[ident_start:quoted_inner_end], outer_quote=key_close_quote
        )
        tail_tokens = (
            _extract_kv_path_tokens(text[quoted_inner_end:path_end])
            if path_end > quoted_inner_end
            else []
        )
        tokens = inner_tokens + tail_tokens
    else:
        tokens = _extract_kv_path_tokens(path_text)
    if any(_is_secret_key_name(tok) for tok in tokens):
        return ("secret", j)
    if any(
        tok.lower() in _FINANCIAL_KEYS or _camel_to_snake_lower(tok) in _FINANCIAL_KEYS
        for tok in tokens
    ):
        return ("financial", j)
    return None


def _consume_kv_value(text: str, hdr: tuple[str, int]) -> Optional[int]:
    """Deterministically consume a sensitive header/KV assignment in O(1) / O(len).

    - All secret headers, secret KVs, env secrets, and sensitive ID assignments
      (``kind == "secret"``) fail closed to end-of-string (``len(text)``) once any
      value content follows the assignment operator, preserving all safe diagnostic
      prefixes before the assignment.
    - Financial keys (``kind == "financial"``) match numeric/currency values only so
      non-numeric diagnostics like ``price=unavailable`` remain intact.
    """
    n = len(text)
    kind, val_start = hdr
    if val_start >= n:
        return None
    if kind == "secret":
        return n
    if kind == "financial":
        fm = _FINANCIAL_VAL_RE.match(text, val_start)
        if fm is not None:
            end_pos = fm.end()
            matched_str = text[val_start:end_pos]
            if len(matched_str) >= 3 and matched_str[-3:].lower() in _CURRENCY_CODES:
                right_end = _scan_following_amount_end(text, end_pos, allow_currency_symbol=True)
                if right_end is not None:
                    end_pos = right_end
            return end_pos
        # Handle quoted numeric/currency financial values carrying unit suffixes (e.g. "123.45元")
        # or truncated without a closing quote (e.g. " 1.2e5 -> fail-closed to EOF), while
        # preserving non-numeric quoted diagnostics like `a["price"]="unavailable"`.
        q_pos = val_start
        while q_pos < n and text[q_pos] == "\\":
            q_pos += 1
        quote_bs = q_pos - val_start
        if q_pos < n and text[q_pos] in _QUOTE_CLOSE_MAP:
            close_q = _QUOTE_CLOSE_MAP[text[q_pos]]
            inner_start = _skip_horiz_spaces_fwd(text, q_pos + 1)
            starts_financial_val = _FINANCIAL_UNQUOTED_VAL_RE.match(text, inner_start) is not None
            if not starts_financial_val and inner_start < n and text[inner_start] in _OPEN_PARENS:
                after_open = _skip_horiz_spaces_fwd(text, inner_start + 1)
                starts_financial_val = _FINANCIAL_UNQUOTED_VAL_RE.match(text, after_open) is not None
            if starts_financial_val:
                j = inner_start
                while j < n:
                    c = text[j]
                    if c == "\\":
                        bs_end = j
                        while bs_end < n and text[bs_end] == "\\":
                            bs_end += 1
                        bs_count = bs_end - j
                        if bs_end < n and text[bs_end] == close_q:
                            if (quote_bs == 0 and bs_count % 2 == 0) or (quote_bs >= 1 and bs_count == quote_bs):
                                return bs_end + 1
                            j = bs_end + 1
                            continue
                        j = bs_end
                        continue
                    if c == close_q and quote_bs == 0:
                        return j + 1
                    j += 1
                return n
        return None
    return None


def _redact_sensitive_assignments_linear_with_flag(text: str) -> tuple[str, bool]:
    """Strict O(N) single-pass deterministic scanner for secret headers and sensitive KV pairs.

    Returns ``(redacted_text, truncated_to_eof)`` where ``truncated_to_eof`` is ``True`` when a
    ``kind == "secret"`` assignment failed closed to end-of-string.
    """
    n = len(text)
    out: list[str] = []
    truncated_to_eof = False
    phone_spans: Optional[list[tuple[int, int]]] = None
    phone_idx = 0

    def _extend_over_overlapping_phones(val_start: int, end_pos: int) -> int:
        nonlocal phone_spans, phone_idx
        if end_pos >= n:
            return end_pos
        if phone_spans is None:
            phone_spans = _collect_phone_spans(text)
        n_phones = len(phone_spans)
        while phone_idx < n_phones and phone_spans[phone_idx][1] <= val_start:
            phone_idx += 1
        while phone_idx < n_phones and phone_spans[phone_idx][0] < end_pos:
            if phone_spans[phone_idx][1] > end_pos:
                end_pos = phone_spans[phone_idx][1]
            phone_idx += 1
        return end_pos

    i = 0
    while i < n:
        ch = text[i]
        # Fast-skip contiguous backslash runs in O(run_len) total; only parse when immediately before a quote.
        if ch == "\\":
            bs_end = i
            while bs_end < n and text[bs_end] == "\\":
                bs_end += 1
            if _is_kv_left_boundary(text, i) and bs_end < n and text[bs_end] in _QUOTE_CLOSE_MAP:
                hdr = _try_parse_kv_header_at(text, i)
                if hdr is not None:
                    end_pos = _consume_kv_value(text, hdr)
                    if end_pos is not None and end_pos > i:
                        if hdr[0] == "financial":
                            end_pos = _extend_over_overlapping_phones(hdr[1], end_pos)
                        out.append("[REDACTED]")
                        if hdr[0] == "secret" and end_pos >= n:
                            truncated_to_eof = True
                        i = end_pos
                        continue
            out.append(text[i:bs_end])
            i = bs_end
            continue

        if _is_kv_left_boundary(text, i) and (_is_key_root_start(ch) or ch in _QUOTE_CLOSE_MAP or ch == "["):
            hdr = _try_parse_kv_header_at(text, i)
            if hdr is not None:
                end_pos = _consume_kv_value(text, hdr)
                if end_pos is not None and end_pos > i:
                    if hdr[0] == "financial":
                        end_pos = _extend_over_overlapping_phones(hdr[1], end_pos)
                    out.append("[REDACTED]")
                    if hdr[0] == "secret" and end_pos >= n:
                        truncated_to_eof = True
                    i = end_pos
                    continue
            # Identifier did not start a sensitive assignment: skip entire root word in O(word_len).
            if _is_key_root_start(ch):
                word_end = max(i + 1, _scan_key_root_end(text, i))
                out.append(text[i:word_end])
                i = word_end
                continue

        # Non-boundary alphanumeric/underscore run: advance across entire compound word at once.
        if _is_ascii_ident_char(ch):
            word_end = _scan_compound_ident_end(text, i)
            out.append(text[i:word_end])
            i = word_end
            continue

        out.append(ch)
        i += 1
    return "".join(out), truncated_to_eof


def _redact_sensitive_assignments_linear(text: str) -> str:
    """Strict O(N) single-pass deterministic scanner for secret headers and sensitive KV pairs."""
    return _redact_sensitive_assignments_linear_with_flag(text)[0]


def _looks_like_opaque_token(val: str) -> bool:
    """Return True iff ``val`` looks like an opaque credential (len >= 6 with digit/symbol/mixed-case)."""
    if len(val) < 6:
        return False
    has_lower = False
    has_upper = False
    for ch in val:
        if ("0" <= ch <= "9") or ch in "_+/=-":
            return True
        if "a" <= ch <= "z":
            has_lower = True
        elif "A" <= ch <= "Z":
            has_upper = True
        if has_lower and has_upper:
            return True
    return False


def _redact_token_scheme_linear(text: str) -> str:
    """O(N) non-backtracking redactor for ``Token <opaque-credential>`` preserving ``token expired``."""
    if "token" not in text.lower():
        return text
    return _TOKEN_SCHEME_CANDIDATE_RE.sub(
        lambda m: "[REDACTED]" if _looks_like_opaque_token(m.group(1)) else m.group(0),
        text,
    )


def _redact_emails_linear(text: str) -> str:
    """O(N) `@`-anchored email redactor (O(1) skip when no `@` is present; zero regex backtracking)."""
    if "@" not in text:
        return text
    n = len(text)
    out: list[str] = []
    emitted = 0
    min_left = 0
    search_pos = 0
    while search_pos < n:
        at_idx = text.find("@", search_pos)
        if at_idx == -1:
            break
        # Scan left for local-part bounded by min_left (guarantees O(N) total left movement)
        left = at_idx
        while left > min_left and text[left - 1] in _EMAIL_LOCAL_CHARS:
            left -= 1
        # Enforce word boundary on start of local part (matches \b[A-Za-z0-9._%+-]+)
        while left < at_idx and not _is_ascii_ident_char(text[left]):
            left += 1
        if left > 0 and _is_ascii_ident_char(text[left - 1]):
            min_left = at_idx + 1
            search_pos = at_idx + 1
            continue

        # Scan right for domain-part
        right = at_idx + 1
        while right < n and text[right] in _EMAIL_DOMAIN_CHARS:
            right += 1
        while right > at_idx + 1 and text[right - 1] in (".", "-"):
            right -= 1

        local = text[left:at_idx]
        domain = text[at_idx + 1 : right]
        dot_idx = domain.rfind(".")
        tld = domain[dot_idx + 1 :] if dot_idx > 0 else ""
        valid_email = (
            bool(local)
            and dot_idx > 0
            and not domain.startswith(".")
            and len(tld) >= 2
            and tld.isascii()
            and tld.isalpha()
            and (right == n or not _is_ascii_ident_char(text[right]))
        )
        if valid_email:
            out.append(text[emitted:left])
            out.append("[REDACTED]")
            emitted = right
            min_left = right
            search_pos = right
        else:
            min_left = at_idx + 1
            search_pos = at_idx + 1

    if emitted == 0:
        return text
    out.append(text[emitted:])
    return "".join(out)


def _starts_number_at(text: str, pos: int) -> bool:
    n = len(text)
    if pos >= n:
        return False
    c = text[pos]
    if c.isdecimal():
        return True
    return c in _DECIMAL_POINTS and pos + 1 < n and text[pos + 1].isdecimal()


def _scan_number_span(text: str, pos: int) -> int:
    """Scan a numeric literal supporting Unicode decimal digits (e.g. fullwidth ``１２３．４５``),
    ASCII/fullwidth comma & space 3-digit grouping, leading-dot decimals (``.45``), trailing-dot
    scientific notation (``1.e+05``), Unicode minus exponent signs, and magnitude suffixes
    (``K``/``M``/``B`` at word-end boundary) in O(len)."""
    n = len(text)
    if pos >= n:
        return pos
    i = pos
    consumed_exp = False
    if text[i].isdecimal():
        i += 1
        while i < n:
            if text[i].isdecimal():
                i += 1
            elif text[i] in _GROUP_COMMAS and i + 1 < n and text[i + 1].isdecimal():
                i += 2
            elif (
                text[i].isspace()
                and text[i] not in "\r\n"
                and i + 3 < n
                and text[i + 1].isdecimal()
                and text[i + 2].isdecimal()
                and text[i + 3].isdecimal()
                and (i + 4 == n or not text[i + 4].isdecimal())
            ):
                i += 4
            else:
                break
        if i + 1 < n and text[i] in _DECIMAL_POINTS and text[i + 1].isdecimal():
            i += 2
            while i < n and text[i].isdecimal():
                i += 1
        elif i + 1 < n and text[i] in _DECIMAL_POINTS and text[i + 1] in ("e", "E"):
            exp_j = i + 2
            if exp_j < n and text[exp_j] in _SIGN_CHARS:
                exp_j += 1
            if exp_j < n and text[exp_j].isdecimal():
                i = exp_j + 1
                while i < n and text[i].isdecimal():
                    i += 1
                consumed_exp = True
    elif text[i] in _DECIMAL_POINTS and i + 1 < n and text[i + 1].isdecimal():
        i += 2
        while i < n and text[i].isdecimal():
            i += 1
    else:
        return pos
    if not consumed_exp and i < n and text[i] in ("e", "E"):
        exp_j = i + 1
        if exp_j < n and text[exp_j] in _SIGN_CHARS:
            exp_j += 1
        if exp_j < n and text[exp_j].isdecimal():
            i = exp_j + 1
            while i < n and text[i].isdecimal():
                i += 1
    if i < n and text[i] in _MAGNITUDE_SUFFIXES and (i + 1 == n or not _is_ascii_ident_char(text[i + 1])):
        i += 1
    return i


def _scan_following_amount_end(text: str, pos: int, *, allow_currency_symbol: bool = False) -> Optional[int]:
    """Scan an optional horizontal-spaced numeric amount (including sign, ASCII/fullwidth
    accounting parentheses, fullwidth digits/punctuation, and K/M/B suffixes) right after a
    currency symbol or code."""
    n = len(text)
    j = pos
    while j < n and text[j].isspace() and text[j] not in "\r\n":
        j += 1
    opened_paren = False
    if j < n and text[j] in _OPEN_PARENS:
        opened_paren = True
        j += 1
        while j < n and text[j].isspace() and text[j] not in "\r\n":
            j += 1
    if allow_currency_symbol and j < n and text[j] in _CURRENCY_SYMBOLS:
        j += 1
        while j < n and text[j].isspace() and text[j] not in "\r\n":
            j += 1
    if j < n and text[j] in _SIGN_CHARS:
        j += 1
        while j < n and text[j].isspace() and text[j] not in "\r\n":
            j += 1
    num_end = _scan_number_span(text, j)
    if num_end <= j:
        return None
    if num_end < n and _is_ascii_ident_char(text[num_end]):
        return None
    if opened_paren:
        k = num_end
        while k < n and text[k].isspace() and text[k] not in "\r\n":
            k += 1
        if k < n and text[k] in _CLOSE_PARENS:
            return k + 1
    return num_end


def _collect_currency_amount_spans(text: str) -> list[tuple[int, int]]:
    """Strict O(N) single-pass collector returning sorted, non-overlapping currency amount spans."""
    n = len(text)
    spans: list[tuple[int, int]] = []
    i = 0
    while i < n:
        ch = text[i]
        # Form 0: Accounting parenthesized currency amounts (ASCII or fullwidth parens):
        # `($123.45)`, `(USD 1,234.56)`, `(1,234.56 USD)`, `(1,234.56) USD`, `（1,234.56） USD`
        if ch in _OPEN_PARENS:
            k = i + 1
            while k < n and text[k].isspace() and text[k] not in "\r\n":
                k += 1
            matched_end: Optional[int] = None
            if k < n and text[k] in _CURRENCY_SYMBOLS:
                end_a = _scan_following_amount_end(text, k + 1)
                if end_a is not None:
                    c_pos = end_a
                    while c_pos < n and text[c_pos].isspace() and text[c_pos] not in "\r\n":
                        c_pos += 1
                    matched_end = c_pos + 1 if (c_pos < n and text[c_pos] in _CLOSE_PARENS) else end_a
            elif k + 3 <= n and text[k : k + 3].lower() in _CURRENCY_CODES and (
                k + 3 == n or not _is_ascii_ident_char(text[k + 3])
            ):
                end_a = _scan_following_amount_end(text, k + 3, allow_currency_symbol=True)
                if end_a is not None:
                    c_pos = end_a
                    while c_pos < n and text[c_pos].isspace() and text[c_pos] not in "\r\n":
                        c_pos += 1
                    matched_end = c_pos + 1 if (c_pos < n and text[c_pos] in _CLOSE_PARENS) else end_a
            elif k < n and (text[k] in _SIGN_CHARS or _starts_number_at(text, k)):
                num_k = k
                if text[num_k] in _SIGN_CHARS:
                    num_k += 1
                    while num_k < n and text[num_k].isspace() and text[num_k] not in "\r\n":
                        num_k += 1
                if _starts_number_at(text, num_k):
                    num_end = _scan_number_span(text, num_k)
                    if num_end > num_k:
                        p = num_end
                        while p < n and text[p].isspace() and text[p] not in "\r\n":
                            p += 1
                        if p < n and text[p] in _CLOSE_PARENS:
                            after_p = p + 1
                            while after_p < n and text[after_p].isspace() and text[after_p] not in "\r\n":
                                after_p += 1
                            if (
                                after_p + 3 <= n
                                and text[after_p : after_p + 3].lower() in _CURRENCY_CODES
                                and (after_p + 3 == n or not _is_ascii_ident_char(text[after_p + 3]))
                            ):
                                code_end = after_p + 3
                                right_end = _scan_following_amount_end(text, code_end, allow_currency_symbol=True)
                                matched_end = right_end if right_end is not None else code_end
                        elif (
                            p + 3 <= n
                            and text[p : p + 3].lower() in _CURRENCY_CODES
                            and (p + 3 == n or not _is_ascii_ident_char(text[p + 3]))
                        ):
                            c_pos = p + 3
                            while c_pos < n and text[c_pos].isspace() and text[c_pos] not in "\r\n":
                                c_pos += 1
                            matched_end = c_pos + 1 if (c_pos < n and text[c_pos] in _CLOSE_PARENS) else p + 3
            if matched_end is not None:
                spans.append((i, matched_end))
                i = matched_end
                continue
            i += 1
            continue

        # Form 1: Symbol prefix ($ / ¥ / ￥ / € / £) + optional whitespace/paren/sign + number
        if ch in _CURRENCY_SYMBOLS:
            end_a = _scan_following_amount_end(text, i + 1)
            if end_a is not None:
                spans.append((i, end_a))
                i = end_a
                continue
            i += 1
            continue

        # Form 2: Currency code prefix (CNY/USD/HKD/EUR/GBP/JPY) + optional whitespace/paren/sign + number
        if ("A" <= ch <= "Z") or ("a" <= ch <= "z"):
            word_start = i
            word_end = i + 1
            while word_end < n and _is_ascii_ident_char(text[word_end]):
                word_end += 1
            if (
                word_end - word_start == 3
                and (word_start == 0 or not _is_ascii_ident_char(text[word_start - 1]))
                and text[word_start:word_end].lower() in _CURRENCY_CODES
            ):
                end_a = _scan_following_amount_end(text, word_end, allow_currency_symbol=True)
                if end_a is not None:
                    spans.append((word_start, end_a))
                    i = end_a
                    continue
            if (
                word_end - word_start >= 4
                and (word_start == 0 or not _is_ascii_ident_char(text[word_start - 1]))
                and text[word_start : word_start + 3].lower() in _CURRENCY_CODES
                and text[word_start + 3].isdecimal()
            ):
                num_end = _scan_number_span(text, word_start + 3)
                if num_end > word_start + 3 and (num_end == n or not _is_ascii_ident_char(text[num_end])):
                    spans.append((word_start, num_end))
                    i = num_end
                    continue
            i = word_end
            continue

        # Form 3: Optional +/-/− (+ optional horizontal space) + number + optional whitespace + currency code suffix
        # (and if currency code is sandwiched between left & right amounts like `HTTP 500 USD −1.e+05`,
        # also consume the following right-side amount).
        is_sign = False
        num_start = i
        if ch in _SIGN_CHARS:
            k = i + 1
            while k < n and text[k].isspace() and text[k] not in "\r\n":
                k += 1
            if _starts_number_at(text, k):
                is_sign = True
                num_start = k
            else:
                i = k
                continue
        if _starts_number_at(text, i) or is_sign:
            left_ok = i == 0 or not _is_ascii_ident_char(text[i - 1])
            if not left_ok:
                # Attached to an identifier/date token (e.g. `2026-12-26 100 USD`): skip only the
                # contiguous non-space numeric span so a following space-separated amount is scanned.
                skip_end = num_start + 1
                while skip_end < n and (
                    text[skip_end].isdecimal()
                    or text[skip_end] in _DECIMAL_POINTS
                    or text[skip_end] in _GROUP_COMMAS
                ):
                    skip_end += 1
                i = skip_end
                continue
            num_end = _scan_number_span(text, num_start)
            if num_end > num_start:
                j = num_end
                while j < n and text[j].isspace() and text[j] not in "\r\n":
                    j += 1
                if j + 3 <= n and text[j : j + 3].lower() in _CURRENCY_CODES:
                    code_end = j + 3
                    if code_end == n or not _is_ascii_ident_char(text[code_end]):
                        right_end = _scan_following_amount_end(text, code_end, allow_currency_symbol=True)
                        end_span = right_end if right_end is not None else code_end
                        spans.append((i, end_span))
                        i = end_span
                        continue
            # Consume entire contiguous numeric span at once -> strictly O(N) on '1,'*N!
            i = num_end
            continue

        i += 1
    return spans


def _collect_phone_spans(text: str) -> list[tuple[int, int]]:
    """Collect sorted phone spans, extending over any immediately attached standalone 3-letter currency code."""
    n = len(text)
    spans: list[tuple[int, int]] = []
    for m in _PHONE_RE.finditer(text):
        s, e = m.start(), m.end()
        if (
            e + 3 <= n
            and text[e : e + 3].lower() in _CURRENCY_CODES
            and (e + 3 == n or not _is_ascii_ident_char(text[e + 3]))
        ):
            code_end = e + 3
            right_end = _scan_following_amount_end(text, code_end, allow_currency_symbol=True)
            e = right_end if right_end is not None else code_end
        spans.append((s, e))
    return spans


def _redact_currency_and_phone_linear(text: str) -> str:
    """Merge overlapping currency-amount and phone-number spans in strict O(N) two-pointer order."""
    cur_spans = _collect_currency_amount_spans(text)
    phone_spans = _collect_phone_spans(text)
    if not cur_spans and not phone_spans:
        return text
    merged: list[tuple[int, int]] = []
    ia = 0
    ib = 0
    na = len(cur_spans)
    nb = len(phone_spans)
    while ia < na or ib < nb:
        if ib >= nb or (ia < na and cur_spans[ia][0] <= phone_spans[ib][0]):
            s, e = cur_spans[ia]
            ia += 1
        else:
            s, e = phone_spans[ib]
            ib += 1
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    out: list[str] = []
    last = 0
    for s, e in merged:
        if s > last:
            out.append(text[last:s])
        out.append("[REDACTED]")
        last = e
    if last < len(text):
        out.append(text[last:])
    return "".join(out)


_MAX_NON_FINITE_SCAN_NODES = 4096


def contains_non_finite_float(obj: Any) -> bool:
    """Iteratively detect non-finite floats (NaN/Infinity/-Infinity) in nested JSON structures.

    Uses an explicit stack with a bounded node visit budget so cyclic or huge structures never
    raise RecursionError or exceed bounded work (failing closed on budget overflow).
    """
    if isinstance(obj, float):
        return not math.isfinite(obj)
    if not isinstance(obj, (Mapping, list, tuple)):
        return False
    stack: list[Any] = [obj]
    visited = 0
    while stack:
        cur = stack.pop()
        visited += 1
        if visited > _MAX_NON_FINITE_SCAN_NODES:
            return True
        if isinstance(cur, Mapping):
            for k, v in cur.items():
                if isinstance(k, float) and not math.isfinite(k):
                    return True
                if isinstance(v, float):
                    if not math.isfinite(v):
                        return True
                elif isinstance(v, (Mapping, list, tuple)):
                    stack.append(v)
        elif isinstance(cur, (list, tuple)):
            for item in cur:
                if isinstance(item, float):
                    if not math.isfinite(item):
                        return True
                elif isinstance(item, (Mapping, list, tuple)):
                    stack.append(item)
    return False


def _redact_plain_reason_text(text: str) -> Optional[str]:
    text = _ANSI_ESCAPE_RE.sub("", text)
    text = _UNICODE_HSPACE_RE.sub(" ", text)
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", text)
    text = _redact_sensitive_assignments_linear(text)
    for pattern in (
        _URI_RE,
        _BEARER_BASIC_RE,
    ):
        text = pattern.sub("[REDACTED]", text)
    text = _redact_token_scheme_linear(text)
    for pattern in (
        _JWT_RE,
        _PREFIXED_TOKEN_RE,
    ):
        text = pattern.sub("[REDACTED]", text)
    text = _redact_emails_linear(text)
    text = _redact_currency_and_phone_linear(text)
    for pattern in (
        _WINDOWS_PATH_RE,
        _REL_HOME_PATH_RE,
        _UNIX_SENSITIVE_ROOT_PATH_RE,
        _UNIX_GENERIC_PATH_RE,
        _IPV4_RE,
    ):
        text = pattern.sub("[REDACTED]", text)
    for pattern in (
        _LONG_DIGITS_RE,
        _LONG_HEX_RE,
    ):
        text = pattern.sub("[REDACTED]", text)

    # Drop lone UTF-16 surrogates (e.g. from JSON \ud83d) before whitespace/residual checks
    # so JSONResponse / UTF-8 serialization never raises UnicodeEncodeError.
    text = text.encode("utf-8", errors="ignore").decode("utf-8")
    text = re.sub(r"\s+", " ", text).strip()
    text = _CONSECUTIVE_REDACTED_RE.sub("[REDACTED]", text).strip()

    residual = re.sub(r"\[REDACTED\]", "", text)
    residual = re.sub(r"[\s,.;:!?()\[\]{}\-/|'\"`\\“”‘’「」『』（）【】，。；：！？、]+", "", residual)
    if not residual:
        return None

    if len(text) > MAX_ERROR_REASON_LENGTH:
        text = text[: MAX_ERROR_REASON_LENGTH - 3].rstrip() + "..."
    return text


def _sanitize_json_diagnostic_leaves(obj: Any, *, depth: int) -> Optional[str]:
    if contains_non_finite_float(obj):
        return None
    raw_parts = _extract_safe_json_diagnostics(obj)
    if not raw_parts:
        return None
    sanitized_parts: list[str] = []
    for part in raw_parts:
        cleaned = _sanitize_error_reason_inner(part, depth=depth + 1)
        if cleaned:
            sanitized_parts.append(cleaned)
    if not sanitized_parts:
        return None
    return _redact_plain_reason_text("; ".join(sanitized_parts))


_TRACEBACK_HEADER = "Traceback (most recent call last):"


def _iter_real_line_spans(text: str) -> list[tuple[int, int, int]]:
    """Split ``text`` strictly on ``\\r\\n``, ``\\n``, or ``\\r`` (never ``\\x0b``/``\\x0c``)."""
    spans: list[tuple[int, int, int]] = []
    pos = 0
    for match in _REAL_LINE_SPLIT_RE.finditer(text):
        spans.append((pos, match.start(), match.end()))
        pos = match.end()
    if pos < len(text) or not spans:
        spans.append((pos, len(text), len(text)))
    return spans


def _extract_traceback_parts(text: str) -> Optional[tuple[str, str]]:
    """Locate standalone Traceback headers using real line endings only and return lossless
    ``(prefix_slice, exc_slice)`` raw slices of ``text`` (or ``None`` if no Traceback header).

    - Never uses ``str.splitlines()`` so ``\\x0b``/``\\x0c`` are preserved verbatim.
    - Never drops ANSI-only lines or modifies raw characters inside ``prefix_slice`` / ``exc_slice``.
    - Strips ``File "..."`` stack frames and their indented source/caret lines after the last
      standalone ``Traceback (most recent call last):`` header.
    """
    spans = _iter_real_line_spans(text)
    tb_indices = [
        idx
        for idx, (s, e, _) in enumerate(spans)
        if _ANSI_ESCAPE_RE.sub("", text[s:e]).strip() == _TRACEBACK_HEADER
    ]
    if not tb_indices:
        return None
    first_tb = tb_indices[0]
    last_tb = tb_indices[-1]
    prefix_slice = text[: spans[first_tb][0]]

    idx = last_tb + 1
    n_spans = len(spans)
    while idx < n_spans:
        s, e, _ = spans[idx]
        line = text[s:e]
        if not line.strip():
            idx += 1
            continue
        clean = _ANSI_ESCAPE_RE.sub("", line).strip()
        if clean.startswith('File "'):
            idx += 1
            while idx < n_spans:
                ns, ne, _ = spans[idx]
                next_line = text[ns:ne]
                if not next_line.strip():
                    idx += 1
                    continue
                if next_line[:1] in (" ", "\t") and not _ANSI_ESCAPE_RE.sub("", next_line).lstrip().startswith('File "'):
                    idx += 1
                    continue
                break
            continue
        break
    exc_slice = text[spans[idx][0] :] if idx < n_spans else ""
    return (prefix_slice, exc_slice)


def _find_kv_covering(
    text: str,
    target_pos: int,
    *,
    match_val_start: bool,
    allowed_kinds: tuple[str, ...] = ("secret",),
) -> Optional[tuple[str, int]]:
    """Search a bounded same-line window before ``target_pos`` using ``_try_parse_kv_header_at``.

    - ``match_val_start=True``: returns ``(kind, val_start)`` iff a matching KV header ends right at ``target_pos``.
    - ``match_val_start=False``: returns ``(kind, val_start)`` iff a matching KV header's key path spans across ``target_pos``.
    """
    win_start = max(0, target_pos - (_MAX_KV_KEY_PATH_CHARS + 64))
    nl = max(text.rfind("\n", win_start, target_pos), text.rfind("\r", win_start, target_pos))
    if nl >= 0:
        win_start = nl + 1

    k = win_start
    while k < target_pos:
        ch = text[k]
        if ch == "\\":
            bs_end = k
            while bs_end < target_pos and text[bs_end] == "\\":
                bs_end += 1
            if _is_kv_left_boundary(text, k) and bs_end < target_pos and text[bs_end] in _QUOTE_CLOSE_MAP:
                hdr = _try_parse_kv_header_at(text, k)
                if hdr is not None and hdr[0] in allowed_kinds:
                    if (match_val_start and hdr[1] == target_pos) or (not match_val_start and hdr[1] > target_pos):
                        return hdr
            k = bs_end
            continue
        if _is_kv_left_boundary(text, k) and (_is_key_root_start(ch) or ch in _QUOTE_CLOSE_MAP or ch == "["):
            hdr = _try_parse_kv_header_at(text, k)
            if hdr is not None and hdr[0] in allowed_kinds:
                if (match_val_start and hdr[1] == target_pos) or (not match_val_start and hdr[1] > target_pos):
                    return hdr
            if _is_key_root_start(ch):
                k = min(target_pos, max(k + 1, _scan_key_root_end(text, k)))
                continue
        k += 1
    return None


def _is_preceded_by_secret_kv_assign(text: str, pos: int) -> bool:
    """Return True if ``pos`` is immediately preceded (ignoring whitespace) by a secret KV assignment."""
    j = pos - 1
    while j >= 0 and text[j].isspace():
        j -= 1
    if j < 0 or text[j] not in _KV_ASSIGN_OPS:
        return False
    return _find_kv_covering(text, pos, match_val_start=True, allowed_kinds=("secret",)) is not None


def _filter_embedded_json_linear_with_flag(text: str, *, depth: int) -> tuple[str, bool]:
    """Linear single-pass scanner for embedded JSON objects/arrays in free-form text.

    Returns ``(filtered_text, truncated_to_eof)`` where ``truncated_to_eof`` is ``True`` when
    a truncated/malformed JSON container or decode-cap overflow failed closed to end-of-string.
    """
    n = len(text)
    first_match = _JSON_OPENER_RE.search(text, 0)
    if first_match is None:
        return text, False

    out: list[str] = []
    truncated_to_eof = False
    pos = 0
    decode_attempts = 0
    next_match: Optional[re.Match[str]] = first_match
    while pos < n:
        if next_match is None:
            out.append(text[pos:])
            break
        cand = next_match.start()
        if cand > pos:
            out.append(text[pos:cand])

        # Skip genuine ANSI CSI sequences (\x1b[...m) outside JSON containers; a raw \x1b before
        # a real JSON array like \x1b["DUMMY" does not match _ANSI_ESCAPE_RE and still fails closed.
        if text[cand] == "[" and cand > 0 and text[cand - 1] == "\x1b":
            ansi_m = _ANSI_ESCAPE_RE.match(text, cand - 1)
            if ansi_m is not None:
                out.append(text[cand : ansi_m.end()])
                pos = ansi_m.end()
                next_match = _JSON_OPENER_RE.search(text, pos)
                continue

        # Preserve bounded subscripts/paths on secret & financial KV assignments (e.g. token['']=DUMMY,
        # headers["Authorization"]=DUMMY, get()["token"]=DUMMY, a ["balance"]=123.45,
        # \u037a ["balance"]=123.45, get()["price"]=unavailable) so the subsequent KV scanner redacts
        # them cleanly instead of mangling `[...]`.
        if text[cand] == "[":
            covered = _find_kv_covering(
                text,
                cand,
                match_val_start=False,
                allowed_kinds=("secret", "financial"),
            )
            if covered is None and _is_kv_left_boundary(text, cand):
                direct_hdr = _try_parse_kv_header_at(text, cand)
                if direct_hdr is not None and direct_hdr[0] in ("secret", "financial"):
                    covered = direct_hdr
            if covered is not None:
                cov_kind, cov_val_start = covered
                if cov_kind == "secret":
                    out.append(text[cand:])
                    break
                # Financial KV only redacts its numeric value, not to EOF; preserve the key+op
                # segment up to `cov_val_start` and keep scanning any JSON after it.
                out.append(text[cand:cov_val_start])
                pos = cov_val_start
                next_match = _JSON_OPENER_RE.search(text, pos)
                continue
            # Preserve non-secret single-token quoted key subscripts (e.g. `headers["X-Cookie"]=keep_me`,
            # `0["non-secret"]=keep_me`, `数据["X-Cookie"]=keep_me`) when immediately attached to a
            # key/numeric/call prefix and followed by a KV assignment operator.
            if cand > 0 and (_is_path_segment_char(text[cand - 1]) or text[cand - 1] in ("]", ")")):
                safe_sub = _SAFE_QUOTED_SUBSCRIPT_TOKEN_RE.match(text, cand)
                if safe_sub is not None:
                    after_sub = _skip_kv_key_path_suffix(text, safe_sub.end())
                    after_ws = _skip_horiz_spaces_fwd(text, after_sub)
                    if after_ws < n and text[after_ws] in _KV_ASSIGN_OPS:
                        out.append(text[cand : safe_sub.end()])
                        pos = safe_sub.end()
                        next_match = _JSON_OPENER_RE.search(text, pos)
                        continue

        # Never expand JSON objects/arrays assigned to a secret KV (e.g. token={"message":"..."}).
        # Leave the tail intact so the subsequent fail-closed KV scanner redacts from the key to EOF.
        if _is_preceded_by_secret_kv_assign(text, cand):
            out.append(text[cand:])
            break

        def _emit_redacted_at(idx: int) -> None:
            if idx > 0 and text[idx - 1] == "\x1b":
                out.append(" [REDACTED]")
            else:
                out.append("[REDACTED]")

        if decode_attempts >= _MAX_EMBEDDED_JSON_DECODES:
            _emit_redacted_at(cand)
            truncated_to_eof = True
            break

        decode_attempts += 1
        try:
            parsed, end_idx = _STRICT_JSON_DECODER.raw_decode(text, cand)
        except Exception:
            # Unconditional fail-closed on truncated/malformed JSON containers.
            _emit_redacted_at(cand)
            truncated_to_eof = True
            break

        replacement = _sanitize_json_diagnostic_leaves(parsed, depth=depth) or "[REDACTED]"
        if (
            cand > 0
            and (
                (text[cand - 1] == "\x1b" and replacement.startswith("["))
                or (_is_ascii_ident_char(text[cand - 1]) and replacement and _is_ascii_ident_char(replacement[0]))
            )
        ):
            out.append(" ")
        out.append(replacement)
        if (
            end_idx < n
            and not text[end_idx].isspace()
            and text[end_idx] not in _JSON_REPL_SAFE_RIGHT_CHARS
        ):
            out.append(" ")
        pos = end_idx
        next_match = _JSON_OPENER_RE.search(text, pos)

    return "".join(out), truncated_to_eof


def _filter_embedded_json_linear(text: str, *, depth: int) -> str:
    return _filter_embedded_json_linear_with_flag(text, depth=depth)[0]


def _sanitize_error_reason_inner(value: Any, *, depth: int) -> Optional[str]:
    if value is None:
        return None
    if depth > MAX_JSON_DECODE_DEPTH:
        # Exceeded bounded decode depth: fail closed on any structured JSON container or quoted JSON string.
        raw_str = str(value)
        stripped_over = raw_str.strip()
        if (
            _JSON_OPENER_RE.search(stripped_over) is not None
            or (len(stripped_over) >= 2 and stripped_over.startswith('"') and stripped_over.endswith('"'))
        ):
            return None
        return _redact_plain_reason_text(raw_str)

    if isinstance(value, (Mapping, list)):
        return _sanitize_json_diagnostic_leaves(value, depth=depth)

    text = str(value)
    stripped = text.strip()
    if not stripped:
        return None

    # 1. Decode structured JSON strictly on the unmodified raw string (rejecting raw ESC/ANSI,
    #    raw \n/\t control chars, and NaN/Infinity constants) BEFORE Traceback stripping so JSON
    #    payloads containing Traceback markers inside sensitive fields never bypass filtering.
    looks_like_json_container = _JSON_OPENER_RE.match(stripped) is not None
    looks_like_json_string = len(stripped) >= 2 and stripped.startswith('"') and stripped.endswith('"')
    if looks_like_json_container or looks_like_json_string:
        try:
            parsed_json = _STRICT_JSON_DECODER.decode(stripped)
        except Exception:
            return None
        if isinstance(parsed_json, str):
            return _sanitize_error_reason_inner(parsed_json, depth=depth + 1)
        if isinstance(parsed_json, (dict, list)):
            return _sanitize_json_diagnostic_leaves(parsed_json, depth=depth)

    # 2. Strip standalone Traceback frames using lossless real-newline slicing. Propagate explicit
    #    truncated_to_eof flags from both strict JSON filtering and secret KV scanning on prefix_raw
    #    so neither a malformed container nor a secret assignment in the prefix can ever re-append exc_raw.
    tb_parts = _extract_traceback_parts(text)
    if tb_parts is not None:
        prefix_raw, exc_raw = tb_parts
        if prefix_raw.strip():
            filtered_prefix, json_truncated = _filter_embedded_json_linear_with_flag(prefix_raw, depth=depth)
            if json_truncated:
                return _redact_plain_reason_text(filtered_prefix)
            prefix_plain = re.sub(
                r"[\x00-\x1f\x7f]+",
                " ",
                _UNICODE_HSPACE_RE.sub(" ", _ANSI_ESCAPE_RE.sub("", filtered_prefix)),
            )
            _, secret_truncated = _redact_sensitive_assignments_linear_with_flag(prefix_plain)
            if secret_truncated:
                return _redact_plain_reason_text(filtered_prefix)
            prefix_cleaned = _redact_plain_reason_text(filtered_prefix)
            exc_cleaned = (
                _sanitize_error_reason_inner(exc_raw, depth=depth + 1)
                if exc_raw.strip()
                else None
            )
            if prefix_cleaned and exc_cleaned:
                return _redact_plain_reason_text(f"{prefix_cleaned} {exc_cleaned}")
            return prefix_cleaned or exc_cleaned
        if not exc_raw.strip():
            return None
        return _sanitize_error_reason_inner(exc_raw, depth=depth + 1)

    # 3. Linearly filter all embedded JSON objects/arrays strictly BEFORE stripping ANSI or control chars.
    text = _filter_embedded_json_linear(text, depth=depth)

    # 4. Strip ANSI escapes, normalize Unicode horizontal whitespace & control chars, then redact.
    return _redact_plain_reason_text(text)


def sanitize_error_reason(value: Any) -> Optional[str]:
    """Produce a concise, strictly redacted root-cause summary (or None if unavailable/empty).

    Recursively decodes up to 3 layers of JSON-encoded strings/objects, filters structured
    payloads to safe diagnostic fields (failing closed on unparseable sensitive blobs), and
    strips tracebacks, control characters, credentials/tokens, env secret assignments, URIs,
    broker/Feishu IDs, financial amounts, filesystem paths (including spaces), IP addresses,
    emails, and phone numbers.
    """
    return _sanitize_error_reason_inner(value, depth=0)


_RESERVED_ACCOUNT_SCOPE_MARKERS: frozenset[str] = frozenset({"all", "global", "scoped", "unknown"})


def isolate_account_scope_key(scope_key: str, account: Optional[str]) -> str:
    """Isolate explicit account names that collide with reserved markers (all/global/scoped/unknown).

    - When ``account is None`` or ``account.lower()`` is not a reserved marker, returns
      ``scope_key`` unchanged (100% legacy fingerprint compatibility for global scopes and
      normal accounts like ``alice``, ``lx``, ``Alice``).
    - When ``account`` is a reserved marker, namespaces the leading account token with
      ``account/`` (forbidden in ``SAFE_ACCOUNT_RE``) while preserving any ``:<suffix>``
      (e.g. ``global:2026-12-26`` -> ``account/global:2026-12-26``).
    """
    if account is None or account.lower() not in _RESERVED_ACCOUNT_SCOPE_MARKERS:
        return scope_key
    if scope_key == account:
        return f"account/{account}"
    if scope_key.startswith(f"{account}:"):
        return f"account/{scope_key}"
    return f"account/{account}:{scope_key}"


def compute_incident_fingerprint(
    category: str,
    error_code: str,
    scope_key: str,
    *,
    case_sensitive_scope: bool = False,
) -> str:
    """Compute a deterministic, redacted deduplication fingerprint."""
    norm_scope = str(scope_key).strip() if case_sensitive_scope else str(scope_key).strip().lower()
    canonical = json.dumps(
        [
            PRODUCT_NAME,
            CURSOR_VERSION,
            str(category).strip().lower(),
            str(error_code).strip().upper(),
            norm_scope,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]
    return f"sha256:{digest}"


def encode_cursor(ts_utc: datetime, fingerprint: str) -> str:
    """Encode an opaque, URL-safe, versioned incremental cursor."""
    payload = json.dumps(
        {
            "fp": str(fingerprint),
            "ts": format_utc_microseconds(ts_utc),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{CURSOR_VERSION}:{encoded}"


def decode_cursor(raw: str) -> tuple[datetime, str]:
    """Strictly decode and validate a v1 incident cursor; fail closed on any anomaly."""
    if not isinstance(raw, str):
        raise IncidentCursorError("cursor must be a string")
    text = raw.strip()
    if not text or text != raw:
        raise IncidentCursorError("cursor must not be empty or contain surrounding whitespace")
    prefix = f"{CURSOR_VERSION}:"
    if not text.startswith(prefix):
        raise IncidentCursorError(f"cursor must start with '{prefix}'")
    token = text[len(prefix):]
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]+", token):
        raise IncidentCursorError("cursor payload is not valid base64url")
    padding = "=" * ((4 - len(token) % 4) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode((token + padding).encode("ascii"))
        parsed = json.loads(decoded_bytes.decode("utf-8"))
    except Exception as exc:
        raise IncidentCursorError("cursor payload could not be decoded") from exc
    if not isinstance(parsed, dict) or set(parsed.keys()) != {"ts", "fp"}:
        raise IncidentCursorError("cursor payload must contain exact keys 'ts' and 'fp'")
    ts_raw = parsed.get("ts")
    fp_raw = parsed.get("fp")
    if not isinstance(ts_raw, str) or not isinstance(fp_raw, str):
        raise IncidentCursorError("cursor 'ts' and 'fp' must be strings")
    if len(fp_raw) > MAX_FINGERPRINT_LENGTH or any(ord(ch) < 32 for ch in fp_raw):
        raise IncidentCursorError("cursor 'fp' is invalid")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", ts_raw):
        raise IncidentCursorError("cursor 'ts' must be a UTC RFC3339 timestamp ending in 'Z'")
    ts_utc = normalize_timestamp_to_utc(ts_raw)
    if ts_utc is None:
        raise IncidentCursorError("cursor 'ts' is not a valid calendar timestamp")
    return ts_utc, fp_raw


EMPTY_BASELINE_CURSOR: str = encode_cursor(datetime(1970, 1, 1, tzinfo=UTC), "")


@dataclass(frozen=True)
class IncidentCandidate:
    """Internal candidate incident before fingerprint deduplication and cursor slicing."""

    category: str
    error_code: str
    scope_key: str
    severity: str
    occurred_at_utc: datetime
    first_seen_at_utc: datetime
    source: str
    account: Optional[str]
    summary: str
    suggested_readback_cmd: str
    occurrence_count: int = 1
    fingerprint_override: Optional[str] = None
    state: str = "active"
    error_reason: Optional[str] = None

    @property
    def fingerprint(self) -> str:
        if self.fingerprint_override:
            return self.fingerprint_override
        fp_scope = isolate_account_scope_key(self.scope_key, self.account)
        return compute_incident_fingerprint(
            self.category,
            self.error_code,
            fp_scope,
            case_sensitive_scope=self.account is not None,
        )


def _format_aggregated_summary(base_summary: str, total_occurrences: int) -> str:
    if total_occurrences <= 1:
        return base_summary
    if base_summary.endswith("."):
        return f"{base_summary[:-1]} ({total_occurrences} occurrences)."
    return f"{base_summary} ({total_occurrences} occurrences)."


def _readback_specificity(cmd: str) -> int:
    score = 0
    if "--request-id " in cmd:
        score += 3
    if "--account " in cmd:
        score += 2
    if "quality status" not in cmd:
        score += 1
    return score


def aggregate_and_slice_incidents(
    candidates: Iterable[IncidentCandidate],
    *,
    instance: str,
    app_version: str = DEFAULT_APP_VERSION,
    since_cursor: Optional[str] = None,
    limit: int = DEFAULT_INCIDENTS_LIMIT,
    include_resolved: bool = False,
) -> dict[str, Any]:
    """Aggregate candidates by fingerprint, filter by cursor, slice, and project contract fields.

    Aggregation invariant:
    - Within each fingerprint group, active candidates take precedence over resolved ones.
    - ``occurred_at``, ``error_reason``, ``summary``, ``suggested_readback_cmd``, ``source``,
      and ``error_code`` all come coherently from the single winning representative chosen
      by latest observation timestamp (breaking ties deterministically by readback specificity,
      non-empty reason, severity, and source).
    - Only ``severity`` (max), ``occurrence_count`` (sum), and ``first_seen_at`` (min) are
      aggregated across the group.
    - ``include_resolved`` (default False) is strictly consistent across baseline and paginated
      cursor pulls so baseline pagination never mixes in historical resolved records.
    """
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_INCIDENTS_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_INCIDENTS_LIMIT}")

    resolved_instance = sanitize_instance_id(instance) or DEFAULT_INSTANCE_ID
    resolved_app_version = sanitize_app_version(app_version)
    parsed_cursor: Optional[tuple[datetime, str]] = None
    canonical_since: Optional[str] = None
    if since_cursor is not None:
        parsed_cursor = decode_cursor(since_cursor)
        canonical_since = encode_cursor(parsed_cursor[0], parsed_cursor[1])

    grouped: dict[str, list[tuple[IncidentCandidate, str, Optional[str]]]] = {}
    for item in candidates:
        if item.severity not in SEVERITY_RANK:
            continue
        norm_state = sanitize_incident_state(item.state)
        if norm_state is None:
            continue
        sanitized_reason = sanitize_error_reason(item.error_reason) if norm_state == "active" else None
        grouped.setdefault(item.fingerprint, []).append((item, norm_state, sanitized_reason))

    aggregated: list[tuple[datetime, str, dict[str, Any]]] = []
    for fp, entries in grouped.items():
        active_entries = [e for e in entries if e[1] == "active"]
        if active_entries:
            resolved_state = "active"
            effective_entries = active_entries
        else:
            if not include_resolved:
                continue
            resolved_state = "resolved"
            effective_entries = entries

        items = [e[0] for e in effective_entries]
        # Winning representative: strictly latest observation time first so occurred_at,
        # error_reason, summary, and suggested_readback_cmd always come from one coherent record.
        winner, _, winner_reason = max(
            effective_entries,
            key=lambda e: (
                e[0].occurred_at_utc,
                _readback_specificity(e[0].suggested_readback_cmd),
                1 if e[2] else 0,
                SEVERITY_RANK[e[0].severity],
                e[0].source,
            ),
        )
        max_severity = max((c.severity for c in items), key=lambda s: SEVERITY_RANK[s])
        latest_occurred = winner.occurred_at_utc
        first_seen = min(c.first_seen_at_utc for c in items)
        if first_seen > latest_occurred:
            first_seen = latest_occurred
        total_occurrences = sum(max(1, int(c.occurrence_count)) for c in items)
        best_reason: Optional[str] = None if resolved_state == "resolved" else winner_reason

        safe_acc = sanitize_account(winner.account)
        if safe_acc is None:
            for c in items:
                safe_acc = sanitize_account(c.account)
                if safe_acc is not None:
                    break
        summary = _format_aggregated_summary(winner.summary, total_occurrences)
        event: dict[str, Any] = {
            "product": PRODUCT_NAME,
            "instance": resolved_instance,
            "severity": max_severity,
            "error_code": winner.error_code,
            "fingerprint": fp,
            "summary": summary,
            "occurred_at": format_utc_microseconds(latest_occurred),
            "first_seen_at": format_utc_microseconds(first_seen),
            "occurrence_count": total_occurrences,
            "source": winner.source,
            "account": safe_acc,
            "suggested_readback_cmd": winner.suggested_readback_cmd,
            "app_version": resolved_app_version,
            "error_reason": best_reason,
            "state": resolved_state,
        }
        # Enforce strict whitelist projection.
        projected = {key: event[key] for key in EVENT_ALLOWED_KEYS}
        aggregated.append((latest_occurred, fp, projected))

    aggregated.sort(key=lambda row: (row[0], row[1]))

    if parsed_cursor is not None:
        cursor_ts, cursor_fp = parsed_cursor
        filtered = [row for row in aggregated if (row[0], row[1]) > (cursor_ts, cursor_fp)]
    else:
        filtered = aggregated

    page = filtered[:limit]
    has_more = len(filtered) > len(page)

    if page:
        last_ts, last_fp, _ = page[-1]
        next_cursor = encode_cursor(last_ts, last_fp)
    elif canonical_since is not None:
        next_cursor = canonical_since
    else:
        next_cursor = EMPTY_BASELINE_CURSOR

    incidents = [row[2] for row in page]
    return {
        "schema_version": INCIDENT_SCHEMA_VERSION,
        "product": PRODUCT_NAME,
        "instance": resolved_instance,
        "read_only": True,
        "since": canonical_since,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "count": len(incidents),
        "incidents": incidents,
    }


def is_valid_event_keys(event: Mapping[str, Any]) -> bool:
    return tuple(event.keys()) == EVENT_ALLOWED_KEYS
