"""`mino snapshot` resource commands (list, get, compare historical holdings snapshots)."""
from __future__ import annotations

import argparse
from typing import Any, Mapping

from src.app.snapshot_query_service import SnapshotQueryService

from ..formatting import render_csv, render_table
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import (
    VALID_PERIODS,
    add_time_scope_args,
    add_write_account_arg,
    require_single_account,
    resolve_time_scope,
)
from . import CommandResult


def _render_snapshot_list_table(envelope: Mapping[str, Any]) -> str:
    snaps = (envelope.get("data") or {}).get("snapshots") or []
    headers = ("SNAPSHOT_ID", "DATE", "FINALITY", "HOLDINGS", "COVERAGE", "CAPTURED_AT")
    rows = [
        [s["snapshot_id"], s["date"], s["finality"], s["holding_count"], s["coverage"], s["captured_at"]]
        for s in snaps
    ]
    return render_table(headers, rows, right_align_columns=(3,), empty_message="(no snapshots)")


def _render_snapshot_list_csv(envelope: Mapping[str, Any]) -> str:
    snaps = (envelope.get("data") or {}).get("snapshots") or []
    headers = ("snapshot_id", "date", "captured_at", "finality", "holding_count", "coverage")
    return render_csv(headers, [[s.get(h) for h in headers] for s in snaps])


def _render_snapshot_get_table(envelope: Mapping[str, Any]) -> str:
    holdings = (envelope.get("data") or {}).get("holdings") or []
    headers = ("BROKER", "ASSET_ID", "NAME", "QTY", "PRICE", "FX_RATE", "MARKET_VALUE", "CCY")
    rows = [
        [
            h["broker"],
            h["asset_id"],
            h.get("asset_name"),
            h["quantity"],
            h["price"],
            h["fx_rate"],
            h["market_value"],
            h["currency"],
        ]
        for h in holdings
    ]
    return render_table(headers, rows, right_align_columns=(3, 4, 5, 6), empty_message="(empty snapshot)")


def _render_snapshot_get_csv(envelope: Mapping[str, Any]) -> str:
    holdings = (envelope.get("data") or {}).get("holdings") or []
    headers = ("broker", "asset_id", "asset_name", "quantity", "price", "fx_rate", "market_value", "currency")
    return render_csv(headers, [[h.get(h_col) for h_col in headers] for h in holdings])


def _render_snapshot_compare_table(envelope: Mapping[str, Any]) -> str:
    data = envelope.get("data") or {}
    rows: list[list[Any]] = []
    for item in data.get("added") or []:
        rows.append(["ADDED", item["broker"], item["asset_id"], "0", item["quantity"], item["quantity"], item["market_value"]])
    for item in data.get("removed") or []:
        rows.append(["REMOVED", item["broker"], item["asset_id"], item["quantity"], "0", None, item["market_value"]])
    for item in data.get("changed") or []:
        rows.append(["CHANGED", item["broker"], item["asset_id"], item["before_qty"], item["after_qty"], item["delta_qty"], item["delta_value"]])
    for item in data.get("unmatched") or []:
        rows.append(["UNMATCHED", item.get("broker"), item.get("asset_id") or item.get("normalized_asset_id"), None, None, None, item.get("reason")])
    return render_table(
        ("KIND", "BROKER", "ASSET_ID", "BEFORE_QTY", "AFTER_QTY", "DELTA_QTY", "DELTA_VALUE/REASON"),
        rows,
        right_align_columns=(3, 4, 5, 6),
        empty_message="(no snapshot differences)",
    )


def _cmd_snapshot_list(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    tscope = resolve_time_scope(args)
    qsvc = SnapshotQueryService(storage=service.storage)
    res = qsvc.list_snapshots(
        account_id,
        start_date=tscope.start_date,
        end_date=tscope.end_date,
    )
    return CommandResult(
        data=res,
        meta={"command": "mino snapshot list", "account_id": account_id},
        table_renderer=_render_snapshot_list_table,
        csv_renderer=_render_snapshot_list_csv,
    )


def _cmd_snapshot_get(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    qsvc = SnapshotQueryService(storage=service.storage)
    res = qsvc.get_snapshot(
        account_id,
        args.snapshot_id,
        broker=args.broker,
        asset_id=args.asset_id,
    )
    status = "partial" if res.get("missing_fields") else "ok"
    return CommandResult(
        data=res,
        meta={"command": "mino snapshot get", "account_id": account_id},
        status=status,
        table_renderer=_render_snapshot_get_table,
        csv_renderer=_render_snapshot_get_csv,
    )


def _cmd_snapshot_compare(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    qsvc = SnapshotQueryService(storage=service.storage)
    res = qsvc.compare_snapshots(
        account_id,
        before_ref=args.before,
        after_ref=args.after,
        broker=args.broker,
        asset_id=args.asset_id,
    )
    status = "partial" if res.get("unmatched") else "ok"
    return CommandResult(
        data=res,
        meta={"command": "mino snapshot compare", "account_id": account_id},
        status=status,
        table_renderer=_render_snapshot_compare_table,
    )


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource("snapshot", "List, inspect, and compare persisted historical holdings_snapshot records.")
    registry.register_command(
        CommandSchema(
            resource="snapshot",
            action="list",
            description="List historical valuation snapshots from holdings_snapshot (never mixes import receipts).",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
                ParameterSpec("from", ("--from",), "date", description="Range start date (YYYY-MM-DD)."),
                ParameterSpec("to", ("--to",), "date", description="Range end date (YYYY-MM-DD)."),
                ParameterSpec("period", ("--period",), "string", enum=VALID_PERIODS, description="Relative period window."),
            ),
            response_schema={"type": "object", "required": ["account_id", "count", "snapshots"]},
            examples=("mino snapshot list --account demo --period 3m --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="snapshot",
            action="get",
            description="Read one historical snapshot strictly as persisted (never backfills today's prices).",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
                ParameterSpec("snapshot_id", ("--snapshot-id",), "string", required=True, description="Snapshot ID (snap:<acct>:YYYY-MM-DD) or YYYY-MM-DD."),
                ParameterSpec("broker", ("--broker",), "string", description="Filter by broker name."),
                ParameterSpec("asset_id", ("--asset-id",), "string", description="Filter by asset ID."),
            ),
            response_schema={"type": "object", "required": ["snapshot_id", "date", "total_assets", "currency", "holdings", "missing_fields"]},
            examples=("mino snapshot get --account demo --snapshot-id 2026-08-01 --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="snapshot",
            action="compare",
            description="Compare two persisted snapshots by (account_id, broker, asset_id) without asserting trades.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
                ParameterSpec("before", ("--before",), "string", required=True, description="Before snapshot ID or YYYY-MM-DD."),
                ParameterSpec("after", ("--after",), "string", required=True, description="After snapshot ID or YYYY-MM-DD."),
                ParameterSpec("broker", ("--broker",), "string", description="Filter by broker name."),
                ParameterSpec("asset_id", ("--asset-id",), "string", description="Filter by asset ID."),
            ),
            response_schema={"type": "object", "required": ["added", "removed", "changed", "unmatched"]},
            examples=("mino snapshot compare --account demo --before 2026-07-31 --after 2026-08-01 --json",),
        )
    )


def register_snapshot_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "snapshot",
        parents=[shared_parent],
        help="Inspect and compare persisted historical holding snapshots.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    p_list = sub.add_parser("list", parents=[shared_parent], help="List historical holding snapshots.")
    add_write_account_arg(p_list, required=True)
    add_time_scope_args(p_list)
    p_list.set_defaults(handler=_cmd_snapshot_list)

    p_get = sub.add_parser("get", parents=[shared_parent], help="Get one historical holding snapshot.")
    add_write_account_arg(p_get, required=True)
    p_get.add_argument("--snapshot-id", required=True, help="Snapshot ID or YYYY-MM-DD.")
    p_get.add_argument("--broker", default=None, help="Filter by broker name.")
    p_get.add_argument("--asset-id", default=None, help="Filter by asset ID.")
    p_get.set_defaults(handler=_cmd_snapshot_get)

    p_cmp = sub.add_parser("compare", parents=[shared_parent], help="Compare two historical holding snapshots.")
    add_write_account_arg(p_cmp, required=True)
    p_cmp.add_argument("--before", required=True, help="Before snapshot ID or YYYY-MM-DD.")
    p_cmp.add_argument("--after", required=True, help="After snapshot ID or YYYY-MM-DD.")
    p_cmp.add_argument("--broker", default=None, help="Filter by broker name.")
    p_cmp.add_argument("--asset-id", default=None, help="Filter by asset ID.")
    p_cmp.set_defaults(handler=_cmd_snapshot_compare)
