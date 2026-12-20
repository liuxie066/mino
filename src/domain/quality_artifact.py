"""Pure local quality artifact reader and shared dataset rendering."""
from __future__ import annotations
import hashlib
import json
from pathlib import Path
from typing import Any

EXACT_COST_POLICY_VERSION = "quality-policy-v2-exact-cost"

def _consumers(dataset_id: str) -> list[str]:
    if dataset_id == "pm.cost_basis":
        return ["cost_report", "pnl_report"]
    return ["official_nav", "portfolio_report"]

def _dataset(
    *,
    dataset_id: str,
    account: str,
    status: str,
    observed_at: str,
    reason_code: str,
    evidence_refs: list[dict[str, Any]],
    blocked_consumers: list[str],
    usable_for: list[str] | None = None,
    blocked_by: list[str] | None = None,
    check_ids: list[str] | None = None,
    freshness: dict[str, Any] | None = None,
) -> dict[str, Any]:
    check_id = {
        "pm.account_mapping": "PM-ACC-001",
        "pm.futu_snapshot": "PM-SRC-001",
        "pm.holdings_quantity": "PM-POS-001",
        "pm.cost_basis": "PM-COST-001",
        "pm.cash_aggregate": "PM-CASH-001",
        "pm.fund_mmf": "PM-MMF-001",
        "pm.cash_like_assets": "PM-CASHLIKE-001",
        "pm.futu_sync": "PM-SYNC-001",
        "pm.prices": "PM-PRICE-001",
        "pm.fx": "PM-FX-001",
        "pm.nav": "PM-NAV-001",
        "pm.nav_history": "PM-NAV-002",
    }[dataset_id]
    resolved_check_ids = check_ids or [check_id]
    check_status = "pass" if status == "trusted" else ("warn" if status == "partial" else "fail")
    return {
        "dataset_id": dataset_id,
        "scope": {"account": account},
        "status": status,
        "as_of_utc": observed_at,
        "required_evidence_complete": status == "trusted" and bool(evidence_refs),
        "freshness": freshness or {
            "status": "fresh" if evidence_refs else "unknown",
            "observed_at_utc": observed_at,
        },
        "checks": [{
            "check_id": resolved_check_id,
            "status": check_status,
            "severity": "info" if status == "trusted" else "blocking",
            "scope": {"account": account},
            "observed_at_utc": observed_at,
            "reason_code": reason_code,
            "message": f"{dataset_id} status is {status}.",
            "evidence_refs": evidence_refs,
        } for resolved_check_id in resolved_check_ids],
        "evidence_refs": evidence_refs,
        "usable_for": usable_for or [],
        "blocked_consumers": blocked_consumers,
        "blocked_by": blocked_by or ([] if status == "trusted" else resolved_check_ids),
        "reason_codes": [] if status == "trusted" else [reason_code],
    }

def _incident(dataset: dict[str, Any], observed_at: str) -> dict[str, Any]:
    identity = json.dumps(
        [dataset["dataset_id"], dataset["scope"], dataset["reason_codes"]],
        sort_keys=True,
        separators=(",", ":"),
    )
    fingerprint = hashlib.sha256(identity.encode()).hexdigest()
    return {
        "incident_id": f"pm-{fingerprint[:24]}",
        "fingerprint": fingerprint,
        "subject_id": dataset["dataset_id"],
        "scope": dataset["scope"],
        "state": "new",
        "severity": "blocking",
        "reason_code": dataset["reason_codes"][0],
        "first_seen_at_utc": observed_at,
        "last_seen_at_utc": observed_at,
        "occurrence_count": 1,
        "preexisting": False,
        "blocked_consumers": dataset["blocked_consumers"],
        "evidence_refs": dataset["evidence_refs"],
    }

def read_quality_artifact(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    producer = payload.get('producer') or {}
    if (producer.get('service') == 'portfolio-management'
            and producer.get('policy_version') != EXACT_COST_POLICY_VERSION):
        # A cached pre-upgrade artifact cannot establish the new cost proof.
        # Keep other datasets and the file itself unchanged; reads stay local.
        # Reuse the producer's renderer, including checks and incident
        # identity, instead of returning a half-degraded cached view.
        incidents = payload.setdefault('incidents', [])
        for dataset in payload.get('datasets', ()):
            if dataset.get('dataset_id') == 'pm.cost_basis' and dataset.get('status') == 'trusted':
                observed_at = dataset.get('as_of_utc') or payload.get('observed_at_utc', '')
                dataset.update(_dataset(
                    dataset_id='pm.cost_basis', account=(dataset.get('scope') or {}).get('account', ''),
                    status='unavailable', observed_at=observed_at,
                    reason_code='EXACT_COST_PROOF_VERSION_REQUIRED',
                    evidence_refs=dataset.get('evidence_refs', []),
                    blocked_consumers=_consumers('pm.cost_basis'),
                    freshness=dataset.get('freshness'),
                ))
                incidents[:] = [item for item in incidents if not (
                    item.get('subject_id') == 'pm.cost_basis' and item.get('scope') == dataset['scope'])]
                incidents.append(_incident(
                    dataset, payload.get('observed_at_utc') or observed_at))
        counts = (payload.get('summary') or {}).get('dataset_counts')
        if isinstance(counts, dict):
            for status in counts:
                counts[status] = sum(item.get('status') == status for item in payload.get('datasets', ()))
        if isinstance(payload.get('summary'), dict):
            payload['summary']['blocking_consumers'] = sorted({
                consumer for item in payload.get('datasets', ()) for consumer in item.get('blocked_consumers', ())
            })
    return payload
