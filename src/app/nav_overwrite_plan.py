"""Deterministic overwrite preview plan, SHA-256 digest, and revision audit helpers for NAV."""
from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
import hashlib
import json
from typing import Any, Mapping, Optional

from src.domain.holding_values import canonical_holding_number


def _canon_dec(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return canonical_holding_number(value) if value.is_finite() else None
    try:
        dec = Decimal(str(value))
    except Exception:
        return None
    return canonical_holding_number(dec) if dec.is_finite() else None


def _dec_delta(proposed: Optional[str], existing: Optional[str]) -> Optional[str]:
    if proposed is None or existing is None:
        return None
    return canonical_holding_number(Decimal(proposed) - Decimal(existing))


def _record_summary(record: Any) -> Optional[dict[str, Any]]:
    if record is None:
        return None
    details = dict(getattr(record, "details", None) or {})
    finality = details.get("finality") if isinstance(details.get("finality"), Mapping) else {}
    return {
        "record_id": getattr(record, "record_id", None),
        "nav": _canon_dec(getattr(record, "nav", None)),
        "total_value": _canon_dec(getattr(record, "total_value", None)),
        "cash_value": _canon_dec(getattr(record, "cash_value", None)),
        "stock_value": _canon_dec(getattr(record, "stock_value", None)),
        "shares": _canon_dec(getattr(record, "shares", None)),
        "finality_status": str(finality.get("status") or "") or None,
        "finality_writer": str(finality.get("writer") or "") or None,
    }


def _sha256_canonical(payload: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_nav_overwrite_plan(
    *,
    account: str,
    nav_date: date,
    writer: str,
    finality_status: str,
    existing: Any,
    proposed_nav_record: Any,
    snapshot_plan_digest: Optional[str] = None,
    cash_flow_fingerprint: Optional[str] = None,
) -> dict[str, Any]:
    """Build a deterministic NAV overwrite preview plan and SHA-256 confirmation hash."""
    existing_summary = _record_summary(existing)
    proposed_summary = {
        "nav": _canon_dec(getattr(proposed_nav_record, "nav", None)),
        "total_value": _canon_dec(getattr(proposed_nav_record, "total_value", None)),
        "cash_value": _canon_dec(getattr(proposed_nav_record, "cash_value", None)),
        "stock_value": _canon_dec(getattr(proposed_nav_record, "stock_value", None)),
        "shares": _canon_dec(getattr(proposed_nav_record, "shares", None)),
        "snapshot_plan_digest": str(snapshot_plan_digest) if snapshot_plan_digest else None,
        "cash_flow_fingerprint": str(cash_flow_fingerprint) if cash_flow_fingerprint else None,
    }
    hash_basis = {
        "version": 1,
        "account": str(account),
        "nav_date": nav_date.isoformat(),
        "writer": str(writer),
        "finality_status": str(finality_status),
        "existing": existing_summary,
        "proposed": proposed_summary,
    }
    plan_sha256 = _sha256_canonical(hash_basis)
    diff: Optional[dict[str, Optional[str]]] = None
    if existing_summary is not None:
        diff = {
            "nav_delta": _dec_delta(proposed_summary["nav"], existing_summary["nav"]),
            "total_value_delta": _dec_delta(proposed_summary["total_value"], existing_summary["total_value"]),
            "cash_value_delta": _dec_delta(proposed_summary["cash_value"], existing_summary["cash_value"]),
            "stock_value_delta": _dec_delta(proposed_summary["stock_value"], existing_summary["stock_value"]),
            "shares_delta": _dec_delta(proposed_summary["shares"], existing_summary["shares"]),
        }
    return {
        "plan_sha256": plan_sha256,
        "account": str(account),
        "nav_date": nav_date.isoformat(),
        "writer": str(writer),
        "finality_status": str(finality_status),
        "exists": existing_summary is not None,
        "requires_reason": existing_summary is not None,
        "existing": existing_summary,
        "proposed": proposed_summary,
        "diff": diff,
    }


def build_nav_revision_record(
    *,
    reason: str,
    writer: str,
    finality_status: str,
    existing: Any,
    proposed_nav_record: Any,
    plan_sha256: str,
    revised_at_utc: Optional[str] = None,
) -> dict[str, Any]:
    """Build an auditable revision record when modifying an existing historical NAV row."""
    cleaned_reason = str(reason or "").strip()
    if not cleaned_reason:
        raise ValueError("NAV revision requires a non-empty --reason")
    timestamp = revised_at_utc or datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return {
        "reason": cleaned_reason,
        "revised_at_utc": timestamp,
        "source": str(writer),
        "finality_status": str(finality_status),
        "plan_sha256": str(plan_sha256),
        "previous": _record_summary(existing),
        "result": {
            "nav": _canon_dec(getattr(proposed_nav_record, "nav", None)),
            "total_value": _canon_dec(getattr(proposed_nav_record, "total_value", None)),
            "cash_value": _canon_dec(getattr(proposed_nav_record, "cash_value", None)),
            "stock_value": _canon_dec(getattr(proposed_nav_record, "stock_value", None)),
            "shares": _canon_dec(getattr(proposed_nav_record, "shares", None)),
        },
    }


__all__ = [
    "build_nav_overwrite_plan",
    "build_nav_revision_record",
]
