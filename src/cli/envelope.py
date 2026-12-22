"""Unified JSON response envelope and exact Decimal serialization for Mino CLI."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from enum import Enum
import json
from math import isfinite
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from src.domain.holding_values import canonical_holding_number
from src.storage.sqlite.connection import parse_strict_decimal


ENVELOPE_VERSION = "1.0"
VALID_STATUSES = frozenset({"ok", "partial", "unavailable", "error"})


def utc_timestamp_iso() -> str:
    """Return canonical UTC RFC3339 timestamp with trailing 'Z'."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def to_decimal_str(value: Any, *, field_name: str = "number") -> Optional[str]:
    """Convert a financial number to an exact canonical decimal string, or None when missing.

    Never routes through float; finite Decimals, ints, and decimal strings are
    formatted losslessly via ``canonical_holding_number``.
    """
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if isinstance(value, float):
        if not isfinite(value):
            return None
        return canonical_holding_number(Decimal(str(value)))
    parsed = parse_strict_decimal(value, field_name=field_name)
    return canonical_holding_number(parsed)


def normalize_json_value(value: Any) -> Any:
    """Recursively normalize Python values for lossless JSON serialization."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, Decimal):
        return canonical_holding_number(value) if value.is_finite() else None
    if isinstance(value, float):
        if not isfinite(value):
            return None
        return canonical_holding_number(Decimal(str(value)))
    if isinstance(value, Enum):
        return normalize_json_value(value.value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): normalize_json_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [normalize_json_value(item) for item in value]
    return str(value)


def ok_envelope(
    data: Any,
    *,
    meta: Optional[Mapping[str, Any]] = None,
    warnings: Optional[Sequence[Any]] = None,
    status: str = "ok",
) -> dict[str, Any]:
    """Build a unified success response envelope."""
    resolved_status = status if status in VALID_STATUSES else "ok"
    merged_meta: dict[str, Any] = {"timestamp_utc": utc_timestamp_iso()}
    if meta:
        merged_meta.update(meta)
    return normalize_json_value({
        "version": ENVELOPE_VERSION,
        "success": True,
        "status": resolved_status,
        "data": data,
        "meta": merged_meta,
        "warnings": list(warnings or ()),
        "error": None,
    })


def error_envelope(
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: Optional[Mapping[str, Any]] = None,
    status: str = "error",
    meta: Optional[Mapping[str, Any]] = None,
    warnings: Optional[Sequence[Any]] = None,
    data: Any = None,
) -> dict[str, Any]:
    """Build a unified error response envelope."""
    resolved_status = status if status in VALID_STATUSES else "error"
    merged_meta: dict[str, Any] = {"timestamp_utc": utc_timestamp_iso()}
    if meta:
        merged_meta.update(meta)
    error_obj: dict[str, Any] = {
        "code": str(code),
        "message": str(message),
        "retryable": bool(retryable),
    }
    if details:
        error_obj["details"] = dict(details)
    return normalize_json_value({
        "version": ENVELOPE_VERSION,
        "success": False,
        "status": resolved_status,
        "data": data,
        "meta": merged_meta,
        "warnings": list(warnings or ()),
        "error": error_obj,
    })


def json_dumps(payload: Any, *, indent: int = 2) -> str:
    """Serialize payload as UTF-8 JSON with lossless Decimal handling."""
    return json.dumps(
        normalize_json_value(payload),
        ensure_ascii=False,
        indent=indent,
    )
