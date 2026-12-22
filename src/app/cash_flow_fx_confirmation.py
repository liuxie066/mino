"""Single authority for matching local FX evidence to a cash-flow row."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional

from src.domain.cash_flow_contracts import normalize_cash_flow_rate_source


ALLOWED_FX_EVIDENCE_TYPES = frozenset({"provider", "manual_supplement"})
_MAX_PRIOR_QUOTE_LOOKBACK_DAYS = 14


def _valid_prior_quote_date_binding(
    *,
    actual_rate_date: str,
    expected_flow_date: str,
    evidence_type: str,
    confirmation: Dict[str, Any],
) -> bool:
    if evidence_type != "provider":
        return False
    meta = confirmation.get("confirmation")
    if not isinstance(meta, dict):
        return False
    if meta.get("used_prior_quote_date") is not True:
        return False
    if str(meta.get("flow_date") or "") != expected_flow_date:
        return False
    if str(meta.get("quote_date") or "") != actual_rate_date:
        return False
    fetched_at = str(meta.get("fetched_at") or "").strip()
    if not fetched_at:
        return False
    try:
        datetime.fromisoformat(fetched_at.replace("Z", "+00:00"))
        flow_d = date.fromisoformat(expected_flow_date)
        quote_d = date.fromisoformat(actual_rate_date)
    except ValueError:
        return False
    delta_days = (flow_d - quote_d).days
    return 0 < delta_days <= _MAX_PRIOR_QUOTE_LOOKBACK_DAYS


def evaluate_cash_flow_fx_confirmation(
    row: Dict[str, Any],
    confirmation: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Return a structured exact-match decision for one foreign cash-flow row."""

    record_id = str(row.get("record_id") or "").strip()
    if not confirmation:
        return {
            "valid": False,
            "reason_code": "fx_confirmation_missing",
            "record_id": record_id,
            "confirmation_id": None,
        }
    confirmation_id = str(confirmation.get("confirmation_id") or "").strip() or None
    evidence_type = str(
        confirmation.get("exchange_rate_evidence_type") or ""
    ).strip()
    comparisons = {
        "record_id": (
            str(confirmation.get("record_id") or "").strip(),
            record_id,
        ),
        "generated_fingerprint": (
            str(
                confirmation.get("generated_fingerprint")
                or confirmation.get("source_hash")
                or ""
            ),
            str(
                row.get("generated_fingerprint")
                or row.get("source_hash")
                or ""
            ),
        ),
    }
    for field, (actual, expected) in comparisons.items():
        if not expected or actual != expected:
            return {
                "valid": False,
                "reason_code": "fx_confirmation_stale",
                "mismatch_field": field,
                "record_id": record_id,
                "confirmation_id": confirmation_id,
            }
    actual_rate_date = str(confirmation.get("exchange_rate_date") or "")
    expected_flow_date = str(row.get("flow_date") or "")
    if not expected_flow_date or (
        actual_rate_date != expected_flow_date
        and not _valid_prior_quote_date_binding(
            actual_rate_date=actual_rate_date,
            expected_flow_date=expected_flow_date,
            evidence_type=evidence_type,
            confirmation=confirmation,
        )
    ):
        return {
            "valid": False,
            "reason_code": "fx_confirmation_stale",
            "mismatch_field": "exchange_rate_date",
            "record_id": record_id,
            "confirmation_id": confirmation_id,
        }
    try:
        confirmation_rate = Decimal(str(confirmation.get("exchange_rate")))
        row_rate = Decimal(str(row.get("exchange_rate")))
        confirmation_cny = Decimal(str(confirmation.get("cny_amount")))
        row_cny = Decimal(str(row.get("cny_amount")))
        numeric_matches = (
            confirmation_rate.is_finite()
            and row_rate.is_finite()
            and confirmation_rate > 0
            and row_rate > 0
            and confirmation_cny.is_finite()
            and row_cny.is_finite()
            and confirmation_rate == row_rate
            and confirmation_cny == row_cny
        )
    except (InvalidOperation, TypeError, ValueError):
        numeric_matches = False
    if not numeric_matches:
        return {
            "valid": False,
            "reason_code": "fx_confirmation_stale",
            "mismatch_field": "exchange_rate_or_cny_amount",
            "record_id": record_id,
            "confirmation_id": confirmation_id,
        }
    try:
        normalize_cash_flow_rate_source(
            confirmation.get("exchange_rate_source")
        )
    except ValueError:
        source_is_traceable = False
    else:
        source_is_traceable = True
    if (
        not source_is_traceable
        or evidence_type not in ALLOWED_FX_EVIDENCE_TYPES
    ):
        return {
            "valid": False,
            "reason_code": "fx_confirmation_stale",
            "mismatch_field": "evidence_authority",
            "record_id": record_id,
            "confirmation_id": confirmation_id,
        }
    return {
        "valid": True,
        "reason_code": "fx_confirmation_valid",
        "record_id": record_id,
        "confirmation_id": confirmation_id,
    }


def frozen_fx_confirmation_identity(
    confirmation: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Return only stable evidence facts allowed in semantic receipt identity."""

    if not confirmation:
        return {"state": "no_confirmation"}
    meta = confirmation.get("confirmation")
    extra: Dict[str, Any] = {}
    if isinstance(meta, dict) and meta.get("used_prior_quote_date") is True:
        extra = {
            "flow_date": meta.get("flow_date"),
            "quote_date": meta.get("quote_date"),
            "used_prior_quote_date": True,
        }
    return {
        "state": "confirmation",
        "confirmation_id": confirmation.get("confirmation_id"),
        "record_id": confirmation.get("record_id"),
        "generated_fingerprint": (
            confirmation.get("generated_fingerprint")
            or confirmation.get("source_hash")
        ),
        "exchange_rate": confirmation.get("exchange_rate"),
        "cny_amount": confirmation.get("cny_amount"),
        "exchange_rate_date": confirmation.get("exchange_rate_date"),
        "exchange_rate_source": confirmation.get("exchange_rate_source"),
        "exchange_rate_evidence_type": confirmation.get(
            "exchange_rate_evidence_type"
        ),
        **extra,
    }


__all__ = [
    "ALLOWED_FX_EVIDENCE_TYPES",
    "evaluate_cash_flow_fx_confirmation",
    "frozen_fx_confirmation_identity",
]
