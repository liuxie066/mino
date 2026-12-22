"""`mino quality` resource commands (strictly read-only status & local self-check)."""
from __future__ import annotations

import argparse
from typing import Any, Mapping, Optional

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
    if raw is None or not str(raw).strip():
        return list(VALID_QUALITY_DOMAINS)
    parts = [part.strip().lower() for part in str(raw).split(",") if part.strip()]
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


def _build_domain_checks(
    acc_report: Mapping[str, Any],
    *,
    domains: list[str],
    checked_at_utc: str,
    quality_artifact: Optional[Mapping[str, Any]],
    cal_meta: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], bool]:
    account_id = str(acc_report["account_id"])
    raw_gaps = list(acc_report.get("gaps") or [])
    normalized_gaps = [_normalize_offline_gap(g, cal_meta) for g in raw_gaps]
    has_unverified_weekday_gap = any(g.get("code") == "UNVERIFIED_WEEKDAY_GAP" for g in normalized_gaps)

    by_domain: dict[str, list[dict[str, Any]]] = {d: [] for d in VALID_QUALITY_DOMAINS}
    for gap in normalized_gaps:
        dom = _classify_gap_domain(str(gap.get("code") or ""))
        by_domain.setdefault(dom, []).append(gap)

    artifact_ts = (
        quality_artifact.get("generated_at")
        or quality_artifact.get("checked_at_utc")
        or quality_artifact.get("published_at")
        if isinstance(quality_artifact, Mapping)
        else None
    )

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
            last_ok = artifact_ts
        else:
            last_ok = checked_at_utc

        if blockers:
            status = "blocked"
        elif warnings:
            status = "stale"
        elif dom == "nav" and acc_report.get("latest_nav_date") is None:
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
    return checks, has_unverified_weekday_gap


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


def _cmd_quality_status(args: argparse.Namespace, service: Any) -> CommandResult:
    scope = resolve_read_account_scope(args, service)
    domains = _parse_domains_filter(args.domains)
    run_date = parse_iso_date(args.as_of, flag_name="--as-of") if args.as_of else None

    # Strictly read-only & offline: uses local configured holidays only, NEVER connects OpenD
    # and NEVER calls refresh_quality_status().
    offline_cal, cal_meta = build_offline_calendar()
    quality_artifact = service.quality_status()
    sync_report = service.sync_status_service(calendar=offline_cal).get_status(
        accounts=list(scope.accounts) if scope.accounts else None,
        run_date=run_date,
    )
    checked_at = str(sync_report.get("checked_at_utc") or "")

    checks: list[dict[str, Any]] = []
    any_unverified_gap = False
    for acc_rep in sync_report.get("accounts") or []:
        acc_checks, acc_unverified = _build_domain_checks(
            acc_rep,
            domains=domains,
            checked_at_utc=checked_at,
            quality_artifact=quality_artifact,
            cal_meta=cal_meta,
        )
        checks.extend(acc_checks)
        any_unverified_gap = any_unverified_gap or acc_unverified

    any_blocked = any(c["status"] == "blocked" for c in checks)
    any_degraded = any(c["status"] in {"stale", "unavailable"} for c in checks)
    overall_status = "partial" if (any_blocked or any_degraded) else "ok"

    warnings: list[dict[str, Any]] = []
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
            "expected_nav_date": sync_report.get("expected_nav_date"),
            "checked_at_utc": checked_at,
            "quality_artifact_present": quality_artifact is not None,
            "checks": checks,
            "summary": sync_report.get("summary"),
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
    scope = resolve_read_account_scope(args, service)
    run_date = parse_iso_date(args.as_of, flag_name="--as-of") if args.as_of else None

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

    offline_cal, cal_meta = build_offline_calendar()
    sync_report = service.sync_status_service(calendar=offline_cal).get_status(
        accounts=list(scope.accounts) if scope.accounts else None,
        run_date=run_date,
    )
    checked_at = str(sync_report.get("checked_at_utc") or "")
    checks: list[dict[str, Any]] = []
    any_unverified_gap = False
    for acc_rep in sync_report.get("accounts") or []:
        acc_checks, acc_unverified = _build_domain_checks(
            acc_rep,
            domains=list(VALID_QUALITY_DOMAINS),
            checked_at_utc=checked_at,
            quality_artifact=None,
            cal_meta=cal_meta,
        )
        checks.extend(acc_checks)
        any_unverified_gap = any_unverified_gap or acc_unverified

    all_blockers = [
        {"account_id": c["account_id"], "domain": c["domain"], **b}
        for c in checks
        for b in c["blockers"]
    ]
    status = "ok" if (db_readable and not all_blockers) else "partial"

    warnings: list[dict[str, Any]] = []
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
            "expected_nav_date": sync_report.get("expected_nav_date"),
            "checked_at_utc": checked_at,
            "blockers": all_blockers,
            "checks": checks,
            "summary": sync_report.get("summary"),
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
