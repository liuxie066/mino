"""`mino performance` resource commands (nav, return, drawdown, attribution)."""
from __future__ import annotations

import argparse
from typing import Any, Mapping

from src.app.performance_query_service import PerformanceQueryService

from ..formatting import render_csv, render_key_values, render_table
from ..runtime import build_offline_calendar
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import (
    VALID_PERIODS,
    add_time_scope_args,
    add_write_account_arg,
    require_single_account,
    resolve_time_scope,
)
from . import CommandResult


_FREQUENCIES: tuple[str, ...] = ("daily", "monthly")
_ATTR_GROUPS: tuple[str, ...] = ("asset", "asset_type", "currency")


def _render_nav_table(envelope: Mapping[str, Any]) -> str:
    points = (envelope.get("data") or {}).get("points") or []
    headers = ("DATE", "TOTAL_ASSETS", "UNITS", "NAV_PER_UNIT", "FINALITY")
    rows = [
        [p["date"], p["total_assets"], p["units"], p["nav_per_unit"], p["finality"]]
        for p in points
    ]
    return render_table(headers, rows, right_align_columns=(1, 2, 3), empty_message="(no NAV observations)")


def _render_nav_csv(envelope: Mapping[str, Any]) -> str:
    points = (envelope.get("data") or {}).get("points") or []
    headers = ("date", "total_assets", "units", "nav_per_unit", "finality")
    return render_csv(headers, [[p.get(h) for h in headers] for p in points])


def _offline_perf_service(service: Any) -> tuple[PerformanceQueryService, dict[str, Any]]:
    cal, cal_meta = build_offline_calendar()
    return (
        PerformanceQueryService(
            storage=service.storage,
            calendar=cal,
            calendar_meta=cal_meta,
        ),
        cal_meta,
    )


def _calendar_warnings(res: Mapping[str, Any], cal_meta: Mapping[str, Any]) -> tuple[Any, ...]:
    warnings: list[dict[str, Any]] = []
    gaps = res.get("gaps") or ()
    unverified = [g for g in gaps if g.get("code") == "UNVERIFIED_WEEKDAY_GAP"]
    if unverified:
        warnings.append(
            {
                "code": "OFFLINE_CALENDAR_UNVERIFIED",
                "calendar_basis": cal_meta.get("calendar_basis"),
                "calendar_verified": False,
                "message": cal_meta.get("note"),
            }
        )
    cal_invalid = [g for g in gaps if g.get("code") == "NAV_CALENDAR_CONFIG_INVALID"]
    if cal_invalid:
        warnings.append(
            {
                "code": "NAV_CALENDAR_CONFIG_INVALID",
                "calendar_basis": cal_meta.get("calendar_basis"),
                "calendar_verified": False,
                "message": cal_invalid[0].get("message") or cal_meta.get("note"),
            }
        )
    return tuple(warnings)


def _cmd_perf_nav(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    tscope = resolve_time_scope(args)
    qsvc, cal_meta = _offline_perf_service(service)
    res = qsvc.get_nav_series(
        account_id,
        start_date=tscope.start_date,
        end_date=tscope.end_date,
        frequency=args.frequency,
    )
    status = res.pop("status")
    effective_verified = bool(res.get("calendar_verified", cal_meta.get("calendar_verified", False)))
    return CommandResult(
        data=res,
        meta={
            "command": "mino performance nav",
            "account_id": account_id,
            "frequency": args.frequency,
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": effective_verified,
        },
        warnings=_calendar_warnings(res, cal_meta),
        status=status,
        table_renderer=_render_nav_table,
        csv_renderer=_render_nav_csv,
    )


def _cmd_perf_return(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    tscope = resolve_time_scope(args)
    qsvc, cal_meta = _offline_perf_service(service)
    res = qsvc.get_period_return(
        account_id,
        start_date=tscope.start_date,
        end_date=tscope.end_date,
        period=tscope.period,
    )
    status = res.pop("status")
    effective_verified = bool(res.get("calendar_verified", cal_meta.get("calendar_verified", False)))
    return CommandResult(
        data=res,
        meta={
            "command": "mino performance return",
            "account_id": account_id,
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": effective_verified,
        },
        warnings=_calendar_warnings(res, cal_meta),
        status=status,
        table_renderer=lambda env: render_key_values(
            [(k, v) for k, v in (env.get("data") or {}).items() if k not in {"gaps", "reconciliation"}]
        ),
    )


def _cmd_perf_drawdown(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    tscope = resolve_time_scope(args)
    qsvc, cal_meta = _offline_perf_service(service)
    res = qsvc.get_drawdown(
        account_id,
        start_date=tscope.start_date,
        end_date=tscope.end_date,
    )
    status = res.pop("status")
    effective_verified = bool(res.get("calendar_verified", cal_meta.get("calendar_verified", False)))
    return CommandResult(
        data=res,
        meta={
            "command": "mino performance drawdown",
            "account_id": account_id,
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": effective_verified,
        },
        warnings=_calendar_warnings(res, cal_meta),
        status=status,
        table_renderer=lambda env: render_key_values(
            [(k, v) for k, v in (env.get("data") or {}).items() if k != "gaps"]
        ),
    )


def _cmd_perf_attribution(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    tscope = resolve_time_scope(args)
    qsvc, cal_meta = _offline_perf_service(service)
    res = qsvc.get_attribution(
        account_id,
        start_date=tscope.start_date,
        end_date=tscope.end_date,
        period=tscope.period,
        group_by=args.group_by,
    )
    status = res.pop("status")
    effective_verified = bool(res.get("calendar_verified", cal_meta.get("calendar_verified", False)))
    return CommandResult(
        data=res,
        meta={
            "command": "mino performance attribution",
            "account_id": account_id,
            "group_by": args.group_by,
            "calendar_basis": cal_meta["calendar_basis"],
            "calendar_verified": effective_verified,
        },
        warnings=_calendar_warnings(res, cal_meta),
        status=status,
        table_renderer=lambda env: render_key_values([
            ("account_id", (env.get("data") or {}).get("account_id")),
            ("group_by", (env.get("data") or {}).get("group_by")),
            ("pnl", (env.get("data") or {}).get("pnl")),
            ("unexplained", (env.get("data") or {}).get("unexplained")),
            ("sufficient_evidence", ((env.get("data") or {}).get("coverage") or {}).get("sufficient")),
            ("missing_evidence", ((env.get("data") or {}).get("coverage") or {}).get("missing_evidence")),
        ]),
    )


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource("performance", "Single-account NAV series, period return, drawdown, and evidence-gated attribution.")
    time_params = (
        ParameterSpec("from", ("--from",), "date", description="Range start date (YYYY-MM-DD)."),
        ParameterSpec("to", ("--to",), "date", description="Range end date (YYYY-MM-DD)."),
        ParameterSpec("period", ("--period",), "string", enum=VALID_PERIODS, description="Relative period window."),
    )
    registry.register_command(
        CommandSchema(
            resource="performance",
            action="nav",
            description="Persisted daily or monthly NAV series without fabricating weekend or missing-day points.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Single account ID."),
                *time_params,
                ParameterSpec("frequency", ("--frequency",), "string", default="daily", enum=_FREQUENCIES, description="daily or monthly (last valid point per month)."),
            ),
            response_schema={"type": "object", "required": ["account_id", "frequency", "count", "points", "gaps"]},
            examples=("mino performance nav --account demo --period ytd --frequency monthly --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="performance",
            action="return",
            description="Exact-Decimal period return, PnL bridge, drawdown, and reconciliation for one account.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Single account ID."),
                *time_params,
            ),
            response_schema={
                "type": "object",
                "required": [
                    "account_id",
                    "anchor_date",
                    "end_date",
                    "opening_assets",
                    "net_external_flow",
                    "closing_assets",
                    "pnl",
                    "return_rate",
                    "max_drawdown",
                    "peak_date",
                    "trough_date",
                    "reconciliation",
                    "gaps",
                ],
            },
            examples=("mino performance return --account demo --from 2026-07-01 --to 2026-08-01 --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="performance",
            action="drawdown",
            description="Unit-NAV drawdown statistics including peak, trough, recovery, and current drawdown.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Single account ID."),
                *time_params,
            ),
            response_schema={
                "type": "object",
                "required": [
                    "account_id",
                    "max_drawdown",
                    "peak_date",
                    "peak_nav",
                    "trough_date",
                    "trough_nav",
                    "recovery_date",
                    "current_drawdown",
                    "points_evaluated",
                ],
            },
            examples=("mino performance drawdown --account demo --period 1y --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="performance",
            action="attribution",
            description="Evidence-gated PnL attribution; returns unavailable and unexplained when trade/dividend/fee/FX-lot evidence is incomplete.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Single account ID."),
                *time_params,
                ParameterSpec("group_by", ("--group-by",), "string", required=True, enum=_ATTR_GROUPS, description="Attribution grouping dimension."),
            ),
            response_schema={"type": "object", "required": ["account_id", "group_by", "pnl", "unexplained", "contributions", "coverage"]},
            examples=("mino performance attribution --account demo --period mtd --group-by asset --json",),
        )
    )


def register_performance_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "performance",
        parents=[shared_parent],
        help="Single-account NAV series, period return, drawdown, and attribution.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    p_nav = sub.add_parser("nav", parents=[shared_parent], help="Query persisted NAV series.")
    add_write_account_arg(p_nav, required=True)
    add_time_scope_args(p_nav)
    p_nav.add_argument("--frequency", choices=_FREQUENCIES, default="daily", help="daily or monthly.")
    p_nav.set_defaults(handler=_cmd_perf_nav)

    p_ret = sub.add_parser("return", parents=[shared_parent], help="Compute period return and PnL bridge.")
    add_write_account_arg(p_ret, required=True)
    add_time_scope_args(p_ret)
    p_ret.set_defaults(handler=_cmd_perf_return)

    p_dd = sub.add_parser("drawdown", parents=[shared_parent], help="Compute unit-NAV drawdown.")
    add_write_account_arg(p_dd, required=True)
    add_time_scope_args(p_dd)
    p_dd.set_defaults(handler=_cmd_perf_drawdown)

    p_attr = sub.add_parser("attribution", parents=[shared_parent], help="Evidence-gated PnL attribution.")
    add_write_account_arg(p_attr, required=True)
    add_time_scope_args(p_attr)
    p_attr.add_argument("--group-by", required=True, choices=_ATTR_GROUPS, help="Attribution dimension.")
    p_attr.set_defaults(handler=_cmd_perf_attribution)
