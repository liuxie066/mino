"""Pure domain contract, cursor codec, deduplication, and redaction for Mino incidents."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
import re
from typing import Any, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo


INCIDENT_SCHEMA_VERSION = "mino.incidents.v1"
PRODUCT_NAME = "mino"
DEFAULT_INSTANCE_ID = "mino-local"
CURSOR_VERSION = "v1"
DEFAULT_INCIDENTS_LIMIT = 100
MAX_INCIDENTS_LIMIT = 500
MAX_FINGERPRINT_LENGTH = 128

BEIJING_TZ = ZoneInfo("Asia/Shanghai")

SEVERITY_VALUES: tuple[str, ...] = ("critical", "high", "medium", "low")
SEVERITY_RANK: dict[str, int] = {
    "critical": 4,
    "high": 3,
    "medium": 2,
    "low": 1,
}

SAFE_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
SAFE_REASON_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
SAFE_INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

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


def sanitize_request_id(value: Any) -> Optional[str]:
    """Validate a sync request ID against the safe whitelist regex."""
    if value is None:
        return None
    text = str(value).strip()
    if not text or not SAFE_REQUEST_ID_RE.fullmatch(text):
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


def compute_incident_fingerprint(category: str, error_code: str, scope_key: str) -> str:
    """Compute a deterministic, redacted deduplication fingerprint."""
    canonical = json.dumps(
        [
            PRODUCT_NAME,
            CURSOR_VERSION,
            str(category).strip().lower(),
            str(error_code).strip().upper(),
            str(scope_key).strip().lower(),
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

    @property
    def fingerprint(self) -> str:
        if self.fingerprint_override:
            return self.fingerprint_override
        return compute_incident_fingerprint(self.category, self.error_code, self.scope_key)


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
    since_cursor: Optional[str] = None,
    limit: int = DEFAULT_INCIDENTS_LIMIT,
) -> dict[str, Any]:
    """Aggregate candidates by fingerprint, filter by cursor, slice, and project contract fields."""
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1 or limit > MAX_INCIDENTS_LIMIT:
        raise ValueError(f"limit must be an integer between 1 and {MAX_INCIDENTS_LIMIT}")

    resolved_instance = sanitize_instance_id(instance) or DEFAULT_INSTANCE_ID
    parsed_cursor: Optional[tuple[datetime, str]] = None
    canonical_since: Optional[str] = None
    if since_cursor is not None:
        parsed_cursor = decode_cursor(since_cursor)
        canonical_since = encode_cursor(parsed_cursor[0], parsed_cursor[1])

    grouped: dict[str, list[IncidentCandidate]] = {}
    for item in candidates:
        if item.severity not in SEVERITY_RANK:
            continue
        grouped.setdefault(item.fingerprint, []).append(item)

    aggregated: list[tuple[datetime, str, dict[str, Any]]] = []
    for fp, items in grouped.items():
        # Primary representative: highest severity, then latest occurred_at, then most specific readback cmd.
        primary = max(
            items,
            key=lambda c: (
                SEVERITY_RANK[c.severity],
                c.occurred_at_utc,
                _readback_specificity(c.suggested_readback_cmd),
                c.source,
            ),
        )
        first_seen = min(c.first_seen_at_utc for c in items)
        latest_occurred = max(c.occurred_at_utc for c in items)
        if first_seen > latest_occurred:
            first_seen = latest_occurred
        total_occurrences = sum(max(1, int(c.occurrence_count)) for c in items)
        best_cmd = max(
            (c.suggested_readback_cmd for c in items),
            key=lambda cmd: (_readback_specificity(cmd), len(cmd)),
        )
        safe_acc = sanitize_account(primary.account)
        if safe_acc is None:
            for c in items:
                safe_acc = sanitize_account(c.account)
                if safe_acc is not None:
                    break
        summary = _format_aggregated_summary(primary.summary, total_occurrences)
        event: dict[str, Any] = {
            "product": PRODUCT_NAME,
            "instance": resolved_instance,
            "severity": primary.severity,
            "error_code": primary.error_code,
            "fingerprint": fp,
            "summary": summary,
            "occurred_at": format_utc_microseconds(latest_occurred),
            "first_seen_at": format_utc_microseconds(first_seen),
            "occurrence_count": total_occurrences,
            "source": primary.source,
            "account": safe_acc,
            "suggested_readback_cmd": best_cmd,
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
