"""`mino quality` resource commands (strictly read-only status & local self-check)."""
from __future__ import annotations

import argparse
from datetime import UTC, date, datetime
from typing import Any, Mapping, Optional

from src import config
from src.app.quality.nav_freshness import latest_required_nav_window

from ..formatting import render_csv, render_table
from ..runtime import CliError, build_offline_calendar
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import add_read_account_scope_args, parse_iso_date, resolve_read_account_scope
from . import CommandResult


VALID_QUALITY_DOMAINS: tuple[str, ...] = (
    "holdings",
    "cash",
    "prices",
    "fx",
    "nav",
    "cash_flows",
)

_DOMAIN_AFFECTED_METRICS: dict[str, list[str]] = {
    "holdings": ["valuation.overview", "valuation.allocation", "snapshot"],
    "cash": ["cash.balance", "valuation.overview"],
    "prices": ["valuation.overview", "valuation.detail"],
    "fx": ["valuation.overview", "cash_flow.cny_summary", "performance.return"],
    "nav": ["performance.nav", "performance.return", "performance.drawdown"],
    "cash_flows": ["cash.balance", "performance.return", "nav"],
}


def _parse_domains_filter(raw: Optional[str]) -> list[str]:
    if raw is None:
        return list(VALID_QUALITY_DOMAINS)
    text = str(raw).strip()
    parts = [part.strip().lower() for part in text.split(",") if part.strip()]
    if not parts:
        raise CliError(
            "INVALID_ARGUMENTS",
            f"--domains must specify at least one domain from {', '.join(VALID_QUALITY_DOMAINS)}",
            exit_code=2,
        )
    deduped = list(dict.fromkeys(parts))
    invalid = [d for d in deduped if d not in VALID_QUALITY_DOMAINS]
    if invalid:
        raise CliError(
            "INVALID_ARGUMENTS",
            f"unsupported --domains value(s): {', '.join(invalid)}; expected subset of {', '.join(VALID_QUALITY_DOMAINS)}",
            exit_code=2,
        )
    return deduped


def _classify_gap_domain(gap_code: str) -> str:
    code = str(gap_code or "").upper()
    if "FX" in code:
        return "fx"
    if "EFFECT" in code or "COMPENSATION" in code or "CASH_FLOW" in code:
        return "cash_flows"
    if "NAV" in code or code == "UNVERIFIED_WEEKDAY_GAP":
        return "nav"
    if "PRICE" in code:
        return "prices"
    if "CASH" in code:
        return "cash"
    return "holdings"


def _normalize_offline_gap(gap: Mapping[str, Any], cal_meta: Mapping[str, Any]) -> dict[str, Any]:
    """Never assert an unverified offline weekday gap as a confirmed missing-NAV warning/blocker."""
    code = str(gap.get("code") or "")
    if code == "NAV_BEHIND_BUSINESS_DAY" and not bool(cal_meta.get("calendar_verified", False)):
        details = dict(gap.get("details") or {})
        return {
            "code": "UNVERIFIED_WEEKDAY_GAP",
            "original_code": "NAV_BEHIND_BUSINESS_DAY",
            "severity": "info",
            "confirmed": False,
            "message": (
                f"latest NAV date {details.get('latest_nav_date')} precedes offline heuristic weekday "
                f"{details.get('expected_nav_date')}; without an authoritative 3-market holiday schedule, "
                "this may be a market-wide holiday and is not asserted as a confirmed missing-NAV blocker"
            ),
            "details": {
                **details,
                "calendar_basis": cal_meta.get("calendar_basis"),
                "calendar_verified": False,
            },
        }
    return dict(gap)


_EVIDENCE_REF_ID_KEYS: tuple[str, ...] = (
    "evidence_id",
    "id",
    "ref",
    "path",
    "uri",
    "run_id",
    "hash",
)


def _dataset_has_complete_evidence(ds: Mapping[str, Any]) -> bool:
    """Return True only when a trusted dataset explicitly proves complete non-empty evidence_refs."""
    if ds.get("required_evidence_complete") is not True:
        return False
    refs = ds.get("evidence_refs")
    if not isinstance(refs, list) or len(refs) == 0:
        return False
    return any(
        isinstance(ref, Mapping)
        and any(
            isinstance(ref.get(k), str) and bool(ref.get(k).strip())
            for k in _EVIDENCE_REF_ID_KEYS
        )
        for ref in refs
    )


def _artifact_domain_last_ok(
    quality_artifact: Optional[Mapping[str, Any]],
    *,
    account_id: str,
    domain: str,
) -> Optional[str]:
    if not isinstance(quality_artifact, Mapping):
        return None
    datasets = quality_artifact.get("datasets")
    if not isinstance(datasets, list):
        return None
    target_ds_id = "pm.prices" if domain == "prices" else "pm.fx"
    for ds in datasets:
        if not isinstance(ds, Mapping):
            continue
        if str(ds.get("dataset_id") or "").strip() != target_ds_id:
            continue
        scope = ds.get("scope") if isinstance(ds.get("scope"), Mapping) else {}
        if str(scope.get("account") or "").strip() != account_id:
            continue
        if str(ds.get("status") or "").strip().lower() == "trusted" and _dataset_has_complete_evidence(ds):
            as_of = ds.get("as_of_utc") or quality_artifact.get("observed_at_utc")
            return str(as_of) if as_of else None
        return None
    return None


def _artifact_nav_expected_date(
    quality_artifact: Optional[Mapping[str, Any]],
    *,
    account_id: str,
    offline_cal: Any,
) -> Optional[str]:
    if not isinstance(quality_artifact, Mapping) or offline_cal is None:
        return None
    datasets = quality_artifact.get("datasets")
    nav_ds: Optional[Mapping[str, Any]] = None
    if isinstance(datasets, list):
        for ds in datasets:
            if not isinstance(ds, Mapping):
                continue
            if str(ds.get("dataset_id") or "").strip() != "pm.nav":
                continue
            scope = ds.get("scope") if isinstance(ds.get("scope"), Mapping) else {}
            if str(scope.get("account") or "").strip() == account_id:
                nav_ds = ds
                break
    if nav_ds is not None:
        ext = nav_ds.get("extensions")
        pm_ext = ext.get("pm") if isinstance(ext, Mapping) else None
        raw_exp = pm_ext.get("expected_nav_date") if isinstance(pm_ext, Mapping) else None
        if isinstance(raw_exp, str):
            text = raw_exp.strip()
            if len(text) == 10:
                try:
                    parsed = date.fromisoformat(text)
                except ValueError:
                    parsed = None
                if parsed is not None and parsed.isoformat() == text:
                    return text
    raw_obs = (
        (nav_ds.get("as_of_utc") if nav_ds is not None else None)
        or quality_artifact.get("observed_at_utc")
    )
    if not raw_obs:
        return None
    try:
        obs_dt = datetime.fromisoformat(str(raw_obs).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if obs_dt.tzinfo is None:
        return None
    window = latest_required_nav_window(obs_dt.astimezone(UTC))
    return offline_cal.previous_business_day(before=window.run_day).isoformat()


def _artifact_nav_blockers(
    quality_artifact: Optional[Mapping[str, Any]],
    *,
    account_id: str,
    nav_up_to_date: bool,
) -> list[dict[str, Any]]:
    if not isinstance(quality_artifact, Mapping):
        return []
    datasets = quality_artifact.get("datasets")
    if not isinstance(datasets, list):
        return []
    blockers: list[dict[str, Any]] = []
    for ds in datasets:
        if not isinstance(ds, Mapping):
            continue
        ds_id = str(ds.get("dataset_id") or "").strip()
        if ds_id not in {"pm.nav", "pm.nav_history"}:
            continue
        scope = ds.get("scope") if isinstance(ds.get("scope"), Mapping) else {}
        if str(scope.get("account") or "").strip() != account_id:
            continue
        ds_status = str(ds.get("status") or "").strip().lower()
        if ds_status not in {"untrusted", "unavailable"}:
            continue
        reasons = ds.get("reason_codes") if isinstance(ds.get("reason_codes"), list) else []
        code = str(reasons[0]) if reasons else ds_status.upper()
        if code == "NAV_EVIDENCE_STALE" and nav_up_to_date:
            continue
        ds_checks = ds.get("checks") if isinstance(ds.get("checks"), list) else []
        first_msg = (
            ds_checks[0].get("message")
            if ds_checks and isinstance(ds_checks[0], Mapping)
            else None
        )
        freshness = ds.get("freshness") if isinstance(ds.get("freshness"), Mapping) else {}
        entry: dict[str, Any] = {
            "code": code,
            "severity": "blocker",
            "dataset_id": ds_id,
            "status": ds_status,
            "message": str(first_msg or f"Dataset {ds_id} is {ds_status} ({code})."),
        }
        if freshness.get("expected_by_utc"):
            entry["expected_by_utc"] = freshness["expected_by_utc"]
        blockers.append(entry)
    return blockers


def _reconcile_summary_with_merged_accounts(
    summary_payload: Any,
    *,
    account_states: list[dict[str, Any]],
) -> Any:
    if not isinstance(summary_payload, Mapping):
        return summary_payload
    if not any(state.get("artifact_nav_merged") for state in account_states):
        return summary_payload
    updated = dict(summary_payload)
    updated["fresh_account_count"] = sum(
        1 for state in account_states if state["valuation_freshness"] == "fresh"
    )
    updated["stale_account_count"] = sum(
        1 for state in account_states if state["valuation_freshness"] == "stale"
    )
    updated["blocked_account_count"] = sum(
        1 for state in account_states if state["valuation_freshness"] == "blocked"
    )
    updated["disabled_account_count"] = sum(
        1 for state in account_states if state["valuation_freshness"] == "disabled"
    )
    updated["total_gaps"] = sum(int(state["gap_count"]) for state in account_states)
    updated["total_blockers"] = sum(int(state["blocker_count"]) for state in account_states)
    return updated


def _build_domain_checks(
    acc_report: Mapping[str, Any],
    *,
    domains: list[str],
    checked_at_utc: str,
    quality_artifact: Optional[Mapping[str, Any]],
    cal_meta: Mapping[str, Any],
    query_expected_nav_date: Optional[str] = None,
    offline_cal: Any = None,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
    account_id = str(acc_report["account_id"])
    raw_gaps = list(acc_report.get("gaps") or [])
    normalized_gaps = [_normalize_offline_gap(g, cal_meta) for g in raw_gaps]

    by_domain: dict[str, list[dict[str, Any]]] = {d: [] for d in VALID_QUALITY_DOMAINS}
    for gap in normalized_gaps:
        dom = _classify_gap_domain(str(gap.get("code") or ""))
        by_domain.setdefault(dom, []).append(gap)

    artifact_expected_nav_date = (
        _artifact_nav_expected_date(
            quality_artifact,
            account_id=account_id,
            offline_cal=offline_cal,
        )
        if "nav" in domains
        else None
    )
    include_artifact_nav = bool(
        "nav" in domains
        and query_expected_nav_date
        and artifact_expected_nav_date == str(query_expected_nav_date).strip()
    )
    artifact_nav_merged = False

    if (
        include_artifact_nav
        and str(acc_report.get("status") or "active") == "active"
        and bool(acc_report.get("nav_enabled", True))
    ):
        artifact_nav_blockers = _artifact_nav_blockers(
            quality_artifact,
            account_id=account_id,
            nav_up_to_date=bool(acc_report.get("nav_up_to_date", False)),
        )
        if artifact_nav_blockers:
            nav_gaps = by_domain.setdefault("nav", [])
            if any(b.get("code") == "NAV_EVIDENCE_STALE" for b in artifact_nav_blockers):
                nav_gaps[:] = [
                    g for g in nav_gaps if g.get("code") != "UNVERIFIED_WEEKDAY_GAP"
                ]
            existing_codes = {str(g.get("code") or "") for g in nav_gaps}
            for blocker in artifact_nav_blockers:
                if str(blocker.get("code") or "") not in existing_codes:
                    nav_gaps.append(blocker)
                    existing_codes.add(str(blocker.get("code") or ""))
                    artifact_nav_merged = True

    has_unverified_weekday_gap = any(
        g.get("code") == "UNVERIFIED_WEEKDAY_GAP"
        for dom_list in by_domain.values()
        for g in dom_list
    )

    if artifact_nav_merged:
        all_account_gaps = [g for dom_list in by_domain.values() for g in dom_list]
        merged_blocker_count = sum(1 for g in all_account_gaps if g.get("severity") == "blocker")
        merged_warning_count = sum(1 for g in all_account_gaps if g.get("severity") == "warning")
        acc_status = str(acc_report.get("status") or "active")
        nav_enabled = bool(acc_report.get("nav_enabled", True))
        if acc_status == "archived" or not nav_enabled:
            merged_freshness = "disabled"
        elif merged_blocker_count > 0:
            merged_freshness = "blocked"
        elif merged_warning_count > 0:
            merged_freshness = "stale"
        else:
            merged_freshness = "fresh"
        account_state = {
            "artifact_nav_merged": True,
            "valuation_freshness": merged_freshness,
            "gap_count": len(all_account_gaps),
            "blocker_count": merged_blocker_count,
        }
    else:
        account_state = {
            "artifact_nav_merged": False,
            "valuation_freshness": str(acc_report.get("valuation_freshness") or "fresh"),
            "gap_count": len(raw_gaps),
            "blocker_count": int(acc_report.get("blocker_count") or 0),
        }

    checks: list[dict[str, Any]] = []
    for dom in domains:
        dom_gaps = by_domain.get(dom, [])
        blockers = [g for g in dom_gaps if g.get("severity") == "blocker"]
        warnings = [g for g in dom_gaps if g.get("severity") == "warning"]

        if dom == "holdings":
            last_ok = acc_report.get("online_sync_at_utc") or acc_report.get("manual_snapshot_at_utc")
        elif dom == "cash":
            last_ok = acc_report.get("online_sync_at_utc") or acc_report.get("manual_snapshot_at_utc")
        elif dom == "nav":
            last_ok = acc_report.get("latest_nav_date")
        elif dom in {"prices", "fx"}:
            last_ok = _artifact_domain_last_ok(quality_artifact, account_id=account_id, domain=dom)
        else:
            last_ok = checked_at_utc

        if blockers:
            status = "blocked"
        elif warnings:
            status = "stale"
        elif dom == "nav" and acc_report.get("latest_nav_date") is None:
            status = "unavailable"
        elif dom in {"prices", "fx"} and last_ok is None:
            status = "unavailable"
        else:
            status = "ok"

        checks.append({
            "account_id": account_id,
            "domain": dom,
            "status": status,
            "observed_at": checked_at_utc,
            "last_success_at": last_ok,
            "gaps": dom_gaps,
            "blockers": blockers,
            "affected_metrics": _DOMAIN_AFFECTED_METRICS[dom] if (blockers or warnings or status == "unavailable") else [],
        })
    return checks, has_unverified_weekday_gap, account_state


def _render_quality_checks_table(envelope: Mapping[str, Any]) -> str:
    checks = (envelope.get("data") or {}).get("checks") or []
    headers = ("ACCOUNT", "DOMAIN", "STATUS", "GAPS", "BLOCKERS", "LAST_SUCCESS_AT")
    rows = [
        [c["account_id"], c["domain"], c["status"], len(c["gaps"]), len(c["blockers"]), c["last_success_at"]]
        for c in checks
    ]
    return render_table(headers, rows, right_align_columns=(3, 4), empty_message="(no quality checks)")


def _render_quality_checks_csv(envelope: Mapping[str, Any]) -> str:
    checks = (envelope.get("data") or {}).get("checks") or []
    headers = ("account_id", "domain", "status", "observed_at", "last_success_at", "gap_count", "blocker_count", "affected_metrics")
    rows = [
        [
            c["account_id"],
            c["domain"],
            c["status"],
            c["observed_at"],
            c["last_success_at"],
            len(c["gaps"]),
            len(c["blockers"]),
            c["affected_metrics"],
        ]
        for c in checks
    ]
    return render_csv(headers, rows)


_ARTIFACT_DATASET_TO_DOMAIN: dict[str, str] = {
    "pm.account_mapping": "holdings",
    "pm.futu_snapshot": "holdings",
    "pm.holdings_quantity": "holdings",
    "pm.cost_basis": "holdings",
    "pm.futu_sync": "holdings",
    "pm.pending_asset": "holdings",
    "pm.total_assets": "holdings",
    "pm.cash_aggregate": "cash",
    "pm.fund_mmf": "cash",
    "pm.cash_like_assets": "cash",
    "pm.prices": "prices",
    "pm.fx": "fx",
    "pm.nav": "nav",
    "pm.nav_history": "nav",
}


def _build_missing_account_checks(
    account_id: str,
    *,
    domains: list[str],
    observed_at: str,
    code: str,
    message: str,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for dom in domains:
        gap = {
            "code": code,
            "severity": "warning",
            "account_id": account_id,
            "domain": dom,
            "message": message,
        }
        checks.append({
            "account_id": account_id,
            "domain": dom,
            "status": "unavailable",
            "observed_at": observed_at,
            "last_success_at": None,
            "gaps": [gap],
            "blockers": [],
            "affected_metrics": _DOMAIN_AFFECTED_METRICS[dom],
        })
    return checks


def _configured_local_accounts() -> list[str]:
    """Return explicitly configured local account IDs (never synthetic defaults)."""
    candidates: list[str] = []
    for key in ("quality.accounts", "nav.accounts"):
        val, source = config.get_with_source(key, None)
        if source == "default" or val in (None, ""):
            continue
        if isinstance(val, str):
            raw = val.split(",")
        elif isinstance(val, (list, tuple, set)):
            raw = list(val)
        else:
            continue
        for item in raw:
            text = str(item or "").strip()
            if text and text not in candidates:
                candidates.append(text)
    if not candidates:
        val, source = config.get_with_source("account", None)
        if source != "default" and val not in (None, ""):
            text = str(val).strip()
            if text:
                candidates.append(text)
    return candidates


def _resolve_non_sqlite_scope(args: argparse.Namespace) -> tuple[str, tuple[str, ...]]:
    """Validate read account scope purely from CLI flags without touching service.storage."""
    single = getattr(args, "account", None)
    multi = getattr(args, "accounts", None)
    group_id = getattr(args, "group", None)
    all_flag = bool(getattr(args, "all_accounts", False))

    provided = [
        flag
        for flag, active in (
            ("--account", single is not None),
            ("--accounts", multi is not None),
            ("--group", group_id is not None),
            ("--all", all_flag),
        )
        if active
    ]
    if len(provided) > 1:
        raise CliError(
            "INVALID_SCOPE",
            f"account scope flags are mutually exclusive; got {', '.join(provided)}",
            exit_code=2,
            details={"flags": provided},
        )
    if group_id is not None:
        raise CliError(
            "UNSUPPORTED_STORAGE_BACKEND",
            "account group lookup requires the SQLite primary storage backend",
            exit_code=1,
            status="unavailable",
        )
    if single is not None:
        cleaned = str(single).strip()
        if not cleaned:
            raise CliError("INVALID_SCOPE", "--account must be non-empty", exit_code=2)
        return "account", (cleaned,)
    if multi is not None:
        parts = [item.strip() for item in str(multi).split(",") if item.strip()]
        deduped = tuple(dict.fromkeys(parts))
        if not deduped:
            raise CliError(
                "INVALID_SCOPE",
                "--accounts must contain at least one account ID",
                exit_code=2,
            )
        return "accounts", deduped
    return "all", ()


def _build_artifact_fallback_checks(
    quality_artifact: Mapping[str, Any],
    *,
    accounts: tuple[str, ...],
    domains: list[str],
) -> tuple[list[dict[str, Any]], list[str], str, list[dict[str, Any]]]:
    """Project local quality/status.v1.json datasets into domain checks without remote storage calls.

    - Unknown dataset IDs are NEVER mapped to holdings; they emit UNKNOWN_QUALITY_DATASET warning.
    - Trusted datasets with required_evidence_complete=false or empty evidence_refs are marked
      ``unavailable`` (QUALITY_EVIDENCE_INCOMPLETE), NEVER ``ok``.
    - Missing accounts or missing domain evidence are always marked ``unavailable`` with explicit
      gaps/warnings and are NEVER reported as ``ok`` or silent empty ``checks=[]``.
    """
    datasets = quality_artifact.get("datasets") if isinstance(quality_artifact.get("datasets"), list) else []
    observed_at = str(
        quality_artifact.get("observed_at_utc")
        or quality_artifact.get("generated_at")
        or quality_artifact.get("checked_at_utc")
        or ""
    )

    artifact_accounts: list[str] = []
    seen_acc: set[str] = set()
    for ds in datasets:
        if not isinstance(ds, Mapping):
            continue
        scope = ds.get("scope") if isinstance(ds.get("scope"), Mapping) else {}
        acc = str(scope.get("account") or "").strip()
        if acc and acc not in seen_acc:
            seen_acc.add(acc)
            artifact_accounts.append(acc)

    explicit_accounts = bool(accounts)
    target_accounts = (
        list(accounts)
        if explicit_accounts
        else (artifact_accounts or _configured_local_accounts())
    )
    allowed_accounts = set(target_accounts)

    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    warnings: list[dict[str, Any]] = []
    unknown_dataset_ids: set[str] = set()
    for ds in datasets:
        if not isinstance(ds, Mapping):
            continue
        scope = ds.get("scope") if isinstance(ds.get("scope"), Mapping) else {}
        raw_acc = str(scope.get("account") or "").strip()
        if raw_acc not in allowed_accounts:
            continue
        canonical_acc = raw_acc
        ds_id = str(ds.get("dataset_id") or "").strip()
        dom = _ARTIFACT_DATASET_TO_DOMAIN.get(ds_id)
        if dom is None:
            if ds_id and ds_id not in unknown_dataset_ids:
                unknown_dataset_ids.add(ds_id)
                warnings.append({
                    "code": "UNKNOWN_QUALITY_DATASET",
                    "dataset_id": ds_id,
                    "message": f"Ignored unmapped dataset {ds_id!r} in local quality/status.v1.json.",
                })
            continue
        grouped.setdefault((canonical_acc, dom), []).append(ds)

    checks: list[dict[str, Any]] = []
    for acc in target_accounts:
        acc_has_any = any((acc, dom) in grouped for dom in VALID_QUALITY_DOMAINS)
        if not acc_has_any:
            warnings.append({
                "code": "ACCOUNT_NOT_IN_QUALITY_ARTIFACT",
                "account_id": acc,
                "message": f"Requested account {acc!r} has no mapped datasets in local quality/status.v1.json.",
            })
            checks.extend(
                _build_missing_account_checks(
                    acc,
                    domains=domains,
                    observed_at=observed_at,
                    code="ACCOUNT_QUALITY_EVIDENCE_MISSING",
                    message=f"Account {acc!r} was not found in local quality/status.v1.json.",
                )
            )
            continue

        for dom in domains:
            ds_items = grouped.get((acc, dom), [])
            if not ds_items:
                gap_entry = {
                    "code": "QUALITY_DOMAIN_EVIDENCE_MISSING",
                    "severity": "warning",
                    "domain": dom,
                    "message": f"No dataset evidence for account {acc!r} domain {dom!r} in local quality/status.v1.json.",
                }
                checks.append({
                    "account_id": acc,
                    "domain": dom,
                    "status": "unavailable",
                    "observed_at": observed_at,
                    "last_success_at": None,
                    "gaps": [gap_entry],
                    "blockers": [],
                    "affected_metrics": _DOMAIN_AFFECTED_METRICS[dom],
                })
                continue

            dom_gaps: list[dict[str, Any]] = []
            blockers: list[dict[str, Any]] = []
            has_incomplete_evidence = False
            last_ok: Optional[str] = None
            for ds in ds_items:
                ds_id = str(ds.get("dataset_id") or "")
                ds_status = str(ds.get("status") or "").strip().lower()
                if ds_status == "trusted":
                    if not _dataset_has_complete_evidence(ds):
                        has_incomplete_evidence = True
                        dom_gaps.append({
                            "code": "QUALITY_EVIDENCE_INCOMPLETE",
                            "severity": "warning",
                            "dataset_id": ds_id,
                            "status": "unavailable",
                            "message": f"Dataset {ds_id!r} is marked trusted without complete evidence_refs.",
                        })
                        continue
                    as_of = ds.get("as_of_utc")
                    if as_of and (last_ok is None or str(as_of) > last_ok):
                        last_ok = str(as_of)
                    continue
                reasons = ds.get("reason_codes") if isinstance(ds.get("reason_codes"), list) else []
                code = str(reasons[0]) if reasons else f"{ds_status.upper() or 'UNHEALTHY'}"
                severity = "blocker" if ds_status in {"untrusted", "unavailable"} else "warning"
                gap_entry = {
                    "code": code,
                    "severity": severity,
                    "dataset_id": ds_id,
                    "status": ds_status,
                }
                dom_gaps.append(gap_entry)
                if severity == "blocker":
                    blockers.append(gap_entry)

            if blockers:
                dom_status = "blocked"
            elif has_incomplete_evidence:
                dom_status = "unavailable"
            elif dom_gaps:
                dom_status = "stale"
            else:
                dom_status = "ok"

            checks.append({
                "account_id": acc,
                "domain": dom,
                "status": dom_status,
                "observed_at": observed_at,
                "last_success_at": last_ok,
                "gaps": dom_gaps,
                "blockers": blockers,
                "affected_metrics": _DOMAIN_AFFECTED_METRICS[dom] if dom_gaps else [],
            })
    return checks, target_accounts, observed_at, warnings


def _detect_storage_backend_without_init(service: Any) -> str:
    existing_storage = getattr(service, "_storage", None)
    if existing_storage is not None:
        return str(getattr(existing_storage, "backend_name", "unknown"))
    return config.get_storage_backend()


def _run_non_sqlite_artifact_quality(
    *,
    args: argparse.Namespace,
    service: Any,
    domains: list[str],
    run_date: Any,
    cal_meta: Mapping[str, Any],
    storage_backend: str,
    command_name: str,
    fallback_warning_code: str,
    include_storage_meta: bool = False,
) -> CommandResult:
    scope_mode, requested_accounts = _resolve_non_sqlite_scope(args)
    quality_artifact = service.quality_status()
    if not isinstance(quality_artifact, Mapping):
        raise CliError(
            "QUALITY_ARTIFACT_UNAVAILABLE",
            "local quality/status.v1.json artifact is absent for non-SQLite backend",
            exit_code=1,
            status="unavailable",
        )

    checks, resolved_accounts, checked_at, extra_warnings = _build_artifact_fallback_checks(
        quality_artifact,
        accounts=requested_accounts,
        domains=domains,
    )
    if not resolved_accounts:
        raise CliError(
            "QUALITY_ACCOUNTS_UNAVAILABLE",
            "no accounts could be determined from local quality/status.v1.json or local configuration",
            exit_code=1,
            status="unavailable",
        )

    warnings: list[dict[str, Any]] = [
        {
            "code": fallback_warning_code,
            "message": "Read quality data strictly from local quality/status.v1.json without remote Feishu calls.",
        },
        *extra_warnings,
    ]
    if run_date is not None:
        artifact_date = checked_at[:10] if len(checked_at) >= 10 else ""
        if artifact_date and artifact_date != run_date.isoformat():
            warnings.append({
                "code": "QUALITY_ARTIFACT_AS_OF_MISMATCH",
                "requested_as_of": run_date.isoformat(),
                "artifact_observed_date": artifact_date,
                "message": (
                    f"Local quality artifact was observed on {artifact_date}, "
                    f"which differs from requested --as-of {run_date.isoformat()}."
                ),
            })

    all_blockers = [
        {"account_id": c["account_id"], "domain": c["domain"], **b}
        for c in checks
        for b in c["blockers"]
    ]
    any_blocked = any(c["status"] == "blocked" for c in checks)
    any_degraded = any(c["status"] in {"stale", "unavailable"} for c in checks)
    overall_status = "partial" if (any_blocked or any_degraded) else "ok"

    data: dict[str, Any] = {
        "read_only": True,
        "calendar_basis": cal_meta["calendar_basis"],
        "calendar_verified": False,
        "accounts": resolved_accounts,
        "domains": domains,
        "expected_nav_date": run_date.isoformat() if run_date is not None else None,
        "checked_at_utc": checked_at,
        "quality_artifact_present": True,
        "checks": checks,
        "summary": quality_artifact.get("summary"),
    }
    if include_storage_meta:
        data["storage"] = {
            "backend": storage_backend,
            "readable": False,
            "quick_check": "not_applicable",
            "schema_version": None,
            "write_seq": None,
        }
        data["blockers"] = all_blockers
        # Non-SQLite check cannot inspect local SQLite DB -> never claim ok when storage readability is not applicable.
        overall_status = "partial"

    return CommandResult(
        data=data,
        meta={
            "command": command_name,
            "scope_mode": scope_mode,
            "read_only": True,
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": False,
        },
        warnings=tuple(warnings),
        status=overall_status,
        table_renderer=_render_quality_checks_table,
        csv_renderer=_render_quality_checks_csv,
    )


def _cmd_quality_status(args: argparse.Namespace, service: Any) -> CommandResult:
    domains = _parse_domains_filter(args.domains)
    run_date = parse_iso_date(args.as_of, flag_name="--as-of") if args.as_of else None

    # Strictly read-only & offline: uses local configured holidays only, NEVER connects OpenD
    # and NEVER calls refresh_quality_status().
    offline_cal, cal_meta = build_offline_calendar()
    storage_backend = _detect_storage_backend_without_init(service)

    # Non-SQLite backends (e.g. Feishu) never construct FeishuStorage or perform remote discovery.
    if storage_backend != "sqlite":
        return _run_non_sqlite_artifact_quality(
            args=args,
            service=service,
            domains=domains,
            run_date=run_date,
            cal_meta=cal_meta,
            storage_backend=storage_backend,
            command_name="mino quality status",
            fallback_warning_code="QUALITY_STATUS_ARTIFACT_FALLBACK",
            include_storage_meta=False,
        )

    quality_artifact = service.quality_status()
    warnings: list[dict[str, Any]] = []
    scope = resolve_read_account_scope(args, service)
    sync_svc = service.sync_status_service(calendar=offline_cal)
    if run_date is not None:
        effective_run_date = run_date
    else:
        now_utc = sync_svc.now_utc_factory()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        effective_run_date = latest_required_nav_window(now_utc).run_day
    sync_report = sync_svc.get_status(
        accounts=list(scope.accounts) if scope.accounts else None,
        run_date=effective_run_date,
    )

    checks: list[dict[str, Any]] = []
    any_unverified_gap = False
    checked_at = str(sync_report.get("checked_at_utc") or "")
    expected_nav_date = sync_report.get("expected_nav_date")
    summary_payload = sync_report.get("summary")

    returned_accounts: set[str] = set()
    account_states: list[dict[str, Any]] = []
    for acc_rep in sync_report.get("accounts") or []:
        returned_accounts.add(str(acc_rep["account_id"]))
        acc_checks, acc_unverified, acc_state = _build_domain_checks(
            acc_rep,
            domains=domains,
            checked_at_utc=checked_at,
            quality_artifact=quality_artifact,
            cal_meta=cal_meta,
            query_expected_nav_date=expected_nav_date,
            offline_cal=offline_cal,
        )
        checks.extend(acc_checks)
        account_states.append(acc_state)
        any_unverified_gap = any_unverified_gap or acc_unverified
    summary_payload = _reconcile_summary_with_merged_accounts(
        summary_payload,
        account_states=account_states,
    )

    # Never report silent ok/empty when explicitly requested accounts do not exist in storage.
    if scope.mode in {"account", "accounts"}:
        for req_acc in scope.accounts:
            if req_acc not in returned_accounts:
                warnings.append({
                    "code": "ACCOUNT_NOT_FOUND",
                    "account_id": req_acc,
                    "message": f"Requested account {req_acc!r} was not found in local portfolio storage.",
                })
                checks.extend(
                    _build_missing_account_checks(
                        req_acc,
                        domains=domains,
                        observed_at=checked_at,
                        code="ACCOUNT_NOT_FOUND_IN_STORAGE",
                        message=f"Account {req_acc!r} was not found in local portfolio storage.",
                    )
                )

    if not checks:
        warnings.append({
            "code": "NO_ACCOUNTS_IN_STORAGE",
            "message": "No accounts found in local portfolio storage.",
        })
        overall_status = "unavailable"
    else:
        any_blocked = any(c["status"] == "blocked" for c in checks)
        any_degraded = any(c["status"] in {"stale", "unavailable"} for c in checks)
        overall_status = "partial" if (any_blocked or any_degraded) else "ok"

    if any_unverified_gap:
        warnings.append({
            "code": "OFFLINE_CALENDAR_UNVERIFIED",
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": False,
            "message": cal_meta["note"],
        })

    return CommandResult(
        data={
            "read_only": True,
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": False,
            "accounts": list(scope.accounts),
            "domains": domains,
            "expected_nav_date": expected_nav_date,
            "checked_at_utc": checked_at,
            "quality_artifact_present": quality_artifact is not None,
            "checks": checks,
            "summary": summary_payload,
        },
        meta={
            "command": "mino quality status",
            "scope_mode": scope.mode,
            "read_only": True,
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": False,
        },
        warnings=tuple(warnings),
        status=overall_status,
        table_renderer=_render_quality_checks_table,
        csv_renderer=_render_quality_checks_csv,
    )


def _cmd_quality_check(args: argparse.Namespace, service: Any) -> CommandResult:
    """Pure read-only local storage & freshness self-check (zero writes, zero network/OpenD)."""
    run_date = parse_iso_date(args.as_of, flag_name="--as-of") if args.as_of else None
    offline_cal, cal_meta = build_offline_calendar()
    storage_backend = _detect_storage_backend_without_init(service)

    if storage_backend != "sqlite":
        return _run_non_sqlite_artifact_quality(
            args=args,
            service=service,
            domains=list(VALID_QUALITY_DOMAINS),
            run_date=run_date,
            cal_meta=cal_meta,
            storage_backend=storage_backend,
            command_name="mino quality check",
            fallback_warning_code="QUALITY_CHECK_ARTIFACT_FALLBACK",
            include_storage_meta=True,
        )

    scope = resolve_read_account_scope(args, service)
    storage = service.storage
    backend = str(getattr(storage, "backend_name", "unknown"))
    db_readable = False
    quick_check = "not_applicable"
    schema_version = None
    write_seq = None

    if backend == "sqlite" and hasattr(storage, "connection_manager"):
        with storage.connection_manager.read_connection() as conn:
            qc_row = conn.execute("PRAGMA quick_check").fetchone()
            quick_check = str(qc_row[0]) if qc_row else "unknown"
            ver_row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
            seq_row = conn.execute("SELECT value FROM db_meta WHERE key = 'write_seq'").fetchone()
            schema_version = int(ver_row["v"]) if ver_row and ver_row["v"] is not None else None
            write_seq = int(seq_row["value"]) if seq_row and seq_row["value"] is not None else None
            db_readable = quick_check == "ok"

    quality_artifact = service.quality_status()
    sync_svc = service.sync_status_service(calendar=offline_cal)
    if run_date is not None:
        effective_run_date = run_date
    else:
        now_utc = sync_svc.now_utc_factory()
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=UTC)
        effective_run_date = latest_required_nav_window(now_utc).run_day
    sync_report = sync_svc.get_status(
        accounts=list(scope.accounts) if scope.accounts else None,
        run_date=effective_run_date,
    )
    checked_at = str(sync_report.get("checked_at_utc") or "")
    expected_nav_date = sync_report.get("expected_nav_date")
    checks: list[dict[str, Any]] = []
    any_unverified_gap = False
    returned_accounts: set[str] = set()
    account_states: list[dict[str, Any]] = []
    for acc_rep in sync_report.get("accounts") or []:
        returned_accounts.add(str(acc_rep["account_id"]))
        acc_checks, acc_unverified, acc_state = _build_domain_checks(
            acc_rep,
            domains=list(VALID_QUALITY_DOMAINS),
            checked_at_utc=checked_at,
            quality_artifact=quality_artifact,
            cal_meta=cal_meta,
            query_expected_nav_date=expected_nav_date,
            offline_cal=offline_cal,
        )
        checks.extend(acc_checks)
        account_states.append(acc_state)
        any_unverified_gap = any_unverified_gap or acc_unverified
    summary_payload = _reconcile_summary_with_merged_accounts(
        sync_report.get("summary"),
        account_states=account_states,
    )

    warnings: list[dict[str, Any]] = []
    if scope.mode in {"account", "accounts"}:
        for req_acc in scope.accounts:
            if req_acc not in returned_accounts:
                warnings.append({
                    "code": "ACCOUNT_NOT_FOUND",
                    "account_id": req_acc,
                    "message": f"Requested account {req_acc!r} was not found in local portfolio storage.",
                })
                checks.extend(
                    _build_missing_account_checks(
                        req_acc,
                        domains=list(VALID_QUALITY_DOMAINS),
                        observed_at=checked_at,
                        code="ACCOUNT_NOT_FOUND_IN_STORAGE",
                        message=f"Account {req_acc!r} was not found in local portfolio storage.",
                    )
                )

    all_blockers = [
        {"account_id": c["account_id"], "domain": c["domain"], **b}
        for c in checks
        for b in c["blockers"]
    ]
    if not checks:
        warnings.append({
            "code": "NO_ACCOUNTS_IN_STORAGE",
            "message": "No accounts found in local portfolio storage.",
        })
        status = "unavailable"
    else:
        any_blocked = any(c["status"] == "blocked" for c in checks)
        any_degraded = any(c["status"] in {"stale", "unavailable"} for c in checks)
        status = (
            "ok"
            if (db_readable and not all_blockers and not any_blocked and not any_degraded)
            else "partial"
        )

    if any_unverified_gap:
        warnings.append({
            "code": "OFFLINE_CALENDAR_UNVERIFIED",
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": False,
            "message": cal_meta["note"],
        })

    return CommandResult(
        data={
            "read_only": True,
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": False,
            "storage": {
                "backend": backend,
                "readable": db_readable,
                "quick_check": quick_check,
                "schema_version": schema_version,
                "write_seq": write_seq,
            },
            "accounts": list(scope.accounts),
            "expected_nav_date": expected_nav_date,
            "checked_at_utc": checked_at,
            "blockers": all_blockers,
            "checks": checks,
            "summary": summary_payload,
        },
        meta={
            "command": "mino quality check",
            "scope_mode": scope.mode,
            "read_only": True,
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": False,
        },
        warnings=tuple(warnings),
        status=status,
        table_renderer=_render_quality_checks_table,
        csv_renderer=_render_quality_checks_csv,
    )


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource("quality", "Strictly read-only data quality status and local freshness/integrity self-checks.")
    registry.register_command(
        CommandSchema(
            resource="quality",
            action="status",
            description="Read-only quality status per account and domain using offline local calendar (never refreshes quality or connects OpenD).",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", description="Single account ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("accounts", ("--accounts",), "string", description="Comma-separated account IDs.", mutually_exclusive_group="account_scope"),
                ParameterSpec("group", ("--group",), "string", description="Account group ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("all", ("--all",), "boolean", default=False, description="Include all active accounts.", mutually_exclusive_group="account_scope"),
                ParameterSpec("as_of", ("--as-of",), "date", description="Evaluation date (YYYY-MM-DD)."),
                ParameterSpec("domains", ("--domains",), "string", description="Comma-separated domains subset of holdings,cash,prices,fx,nav,cash_flows."),
            ),
            response_schema={"type": "object", "required": ["read_only", "calendar_basis", "calendar_verified", "accounts", "domains", "checks"]},
            examples=("mino quality status --all --json", "mino quality status --account demo --domains holdings,nav --json"),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="quality",
            action="check",
            description="Pure read-only local SQLite readability, freshness, and gap self-check using offline local calendar (zero writes, zero network/OpenD).",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", description="Single account ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("accounts", ("--accounts",), "string", description="Comma-separated account IDs.", mutually_exclusive_group="account_scope"),
                ParameterSpec("group", ("--group",), "string", description="Account group ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("all", ("--all",), "boolean", default=False, description="Include all active accounts.", mutually_exclusive_group="account_scope"),
                ParameterSpec("as_of", ("--as-of",), "date", description="Evaluation date (YYYY-MM-DD)."),
            ),
            response_schema={"type": "object", "required": ["read_only", "calendar_basis", "calendar_verified", "storage", "accounts", "checks", "blockers"]},
            examples=("mino quality check --all --json",),
        )
    )


def register_quality_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "quality",
        parents=[shared_parent],
        help="Read-only data quality status and local self-check.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    p_st = sub.add_parser("status", parents=[shared_parent], help="Show read-only data quality status.")
    add_read_account_scope_args(p_st)
    p_st.add_argument("--as-of", default=None, help="Evaluation date (YYYY-MM-DD).")
    p_st.add_argument("--domains", default=None, help="Comma-separated domains filter.")
    p_st.set_defaults(handler=_cmd_quality_status)

    p_ck = sub.add_parser("check", parents=[shared_parent], help="Run read-only local storage and gap self-check.")
    add_read_account_scope_args(p_ck)
    p_ck.add_argument("--as-of", default=None, help="Evaluation date (YYYY-MM-DD).")
    p_ck.set_defaults(handler=_cmd_quality_check)
