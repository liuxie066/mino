"""Pure identity contracts for durable holdings reconciliation cases."""

from __future__ import annotations

import hashlib
from typing import Any, Mapping

from ._json import canonical_json as _canonical_json


PRECONDITION_CONTRACT_VERSION = "holdings-precondition.v2"
PRECONDITION_EXACT = "exact"
PRECONDITION_REJECT = "reject"

_V2_PREFIX = f"{PRECONDITION_CONTRACT_VERSION}:"
_ASSET_TYPE_DEPENDENT_FIELDS = frozenset({"currency", "asset_class"})


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def build_case_precondition(
    *,
    record_id: str,
    identity: Mapping[str, Any],
    field: str,
    current: Any,
    canonical_record: Mapping[str, Any],
) -> dict[str, str]:
    """Build the field-specific v2 precondition digest."""

    authority_inputs = (
        {"asset_type": canonical_record.get("asset_type")}
        if field in _ASSET_TYPE_DEPENDENT_FIELDS
        else {}
    )
    payload = {
        "record_id": record_id,
        "identity": dict(identity),
        "field": field,
        "current": current,
        "authority_inputs": authority_inputs,
    }
    return {"case_precondition_digest": f"{_V2_PREFIX}{_digest(payload)}"}


def confirmation_scope(case: Mapping[str, Any]) -> str:
    return _digest(
        {
            "case_key": case["case_key"],
            "case_precondition_digest": case["case_precondition_digest"],
            "authority_id": case.get("authority_id"),
            "policy_version": case["policy_version"],
        }
    )


def classify_precondition_transition(
    stored: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> str:
    """Classify one same-key transition without mutating durable state."""

    stored_digest = str(stored.get("case_precondition_digest") or "").strip()
    candidate_digest = str(candidate.get("case_precondition_digest") or "").strip()
    return (
        PRECONDITION_EXACT
        if stored_digest and stored_digest == candidate_digest
        else PRECONDITION_REJECT
    )


__all__ = [
    "PRECONDITION_CONTRACT_VERSION",
    "PRECONDITION_EXACT",
    "PRECONDITION_REJECT",
    "build_case_precondition",
    "classify_precondition_transition",
    "confirmation_scope",
]
