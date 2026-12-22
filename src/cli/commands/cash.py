"""`mino cash` resource commands (read-only cash, MMF, and pending balance inspection)."""
from __future__ import annotations

import argparse
from decimal import Decimal
from typing import Any, Mapping, Optional

from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.operation_state_store import OperationStateStore
from src.domain.holding_values import canonical_holding_number
from src.domain.mmf_transit import adjustments_by_currency
from src.models import AssetType, FUTU_PENDING_ASSET_ID
from src.storage.sqlite.connection import parse_strict_decimal

from ..formatting import render_csv, render_table
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import add_read_account_scope_args, resolve_read_account_scope
from . import CommandResult


def _fmt_opt_dec(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return canonical_holding_number(value)


def _read_local_verified_mmf_transit(account_id: str) -> dict[str, Decimal]:
    """Read local confirmed MMF in-transit adjustments strictly read-only without creating DBs or hitting OpenD."""
    op_path = OperationStateStore.resolve_db_path_read_only()
    if not op_path.is_file():
        return {}
    evidence = FutuSyncEvidenceStore().latest(account_id) or {}
    metadata = evidence.get("source_metadata") or {}
    cash_write = evidence.get("cash_write") or {}
    snapshot = evidence.get("source_snapshot_id")
    fingerprint = metadata.get("account_fingerprint")
    if (
        not evidence.get("success")
        or evidence.get("account") != account_id
        or not snapshot
        or cash_write.get("snapshot_id") != snapshot
        or cash_write.get("status") != "verified"
        or not fingerprint
    ):
        return {}
    try:
        store = OperationStateStore(db_path=op_path, read_only=True)
        transfers = store.read_mmf_transfers(
            account=account_id,
            broker_account=str(fingerprint),
            balance_snapshot_id=str(snapshot),
        )
        reconciled = store.read_mmf_reconciled_totals(
            account=account_id,
            broker_account=str(fingerprint),
            balance_snapshot_id=str(snapshot),
        )
        by_ccy = adjustments_by_currency(transfers, reconciled)
        return {
            str(ccy).upper(): parse_strict_decimal(adj.in_transit, field_name="in_transit")
            for ccy, adj in by_ccy.items()
            if adj.in_transit != 0
        }
    except Exception:
        return {}


def _render_cash_balance_table(envelope: Mapping[str, Any]) -> str:
    data = envelope.get("data") or {}
    balances = data.get("balances") or []
    headers = ("ACCOUNT", "BROKER", "CCY", "CASH", "MMF", "PENDING", "OBSERVED_AT")
    rows = [
        [
            b["account_id"],
            b["broker"],
            b["currency"],
            b["cash"],
            b["mmf"],
            b["pending"],
            b["observed_at"],
        ]
        for b in balances
    ]
    return render_table(
        headers,
        rows,
        right_align_columns=(3, 4, 5),
        empty_message="(no cash/MMF/pending balances)",
    )


def _render_cash_balance_csv(envelope: Mapping[str, Any]) -> str:
    balances = (envelope.get("data") or {}).get("balances") or []
    headers = ("account_id", "broker", "currency", "cash", "mmf", "pending", "observed_at")
    rows = [
        [
            b["account_id"],
            b["broker"],
            b["currency"],
            b["cash"],
            b["mmf"],
            b["pending"],
            b["observed_at"],
        ]
        for b in balances
    ]
    return render_csv(headers, rows)


def _cmd_cash_balance(args: argparse.Namespace, service: Any) -> CommandResult:
    scope = resolve_read_account_scope(args, service)
    broker_filter = str(args.broker).strip() if args.broker is not None else None
    currency_filter = str(args.currency).strip().upper() if args.currency is not None else None

    manual_svc = service.manual_holding_service()
    buckets: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _ensure_bucket(acc_id: str, broker: str, ccy: str) -> dict[str, Any]:
        key = (acc_id, broker, ccy)
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "account_id": acc_id,
                "broker": broker,
                "currency": ccy,
                "cash": None,
                "mmf": None,
                "pending": None,
                "observed_at": None,
            }
            buckets[key] = bucket
        return bucket

    for account_id in scope.accounts:
        res = manual_svc.list_account_holdings(account_id, include_zero=False)
        for row in res.get("holdings") or []:
            asset_type = str(row.get("asset_type") or "").strip().lower()
            asset_id = str(row.get("asset_id") or "").strip().upper()
            if asset_type == AssetType.CASH.value:
                kind = "cash"
            elif asset_type == AssetType.MMF.value:
                kind = "mmf"
            elif asset_id == FUTU_PENDING_ASSET_ID:
                kind = "pending"
            else:
                continue

            broker = str(row.get("broker") or "")
            ccy = str(row.get("currency") or "").strip().upper()
            if broker_filter is not None and broker.strip() != broker_filter:
                continue
            if currency_filter is not None and ccy != currency_filter:
                continue

            qty = parse_strict_decimal(row["quantity"], field_name="quantity")
            bucket = _ensure_bucket(account_id, broker, ccy)
            bucket[kind] = qty if bucket[kind] is None else (bucket[kind] + qty)
            obs = (
                row.get("online_sync_at_utc")
                or row.get("manual_snapshot_at_utc")
                or row.get("updated_at_utc")
            )
            if obs and (bucket["observed_at"] is None or str(obs) > str(bucket["observed_at"])):
                bucket["observed_at"] = str(obs)

        # Include verified local MMF in-transit records (strictly read-only, never hits network)
        transit_by_ccy = _read_local_verified_mmf_transit(account_id)
        for ccy, transit_amt in sorted(transit_by_ccy.items()):
            if broker_filter is not None and broker_filter != "富途":
                continue
            if currency_filter is not None and ccy != currency_filter:
                continue
            bucket = _ensure_bucket(account_id, "富途", ccy)
            bucket["pending"] = (
                transit_amt if bucket["pending"] is None else (bucket["pending"] + transit_amt)
            )

    balances: list[dict[str, Any]] = []
    totals_raw: dict[str, dict[str, Optional[Decimal]]] = {}
    for key in sorted(buckets):
        b = buckets[key]
        ccy = b["currency"]
        tot = totals_raw.setdefault(ccy, {"cash": None, "mmf": None, "pending": None})
        for field in ("cash", "mmf", "pending"):
            if b[field] is not None:
                tot[field] = b[field] if tot[field] is None else (tot[field] + b[field])
        balances.append({
            "account_id": b["account_id"],
            "broker": b["broker"],
            "currency": ccy,
            "cash": _fmt_opt_dec(b["cash"]),
            "mmf": _fmt_opt_dec(b["mmf"]),
            "pending": _fmt_opt_dec(b["pending"]),
            "observed_at": b["observed_at"],
        })

    totals_by_currency = {
        ccy: {
            "cash": _fmt_opt_dec(vals["cash"]),
            "mmf": _fmt_opt_dec(vals["mmf"]),
            "pending": _fmt_opt_dec(vals["pending"]),
        }
        for ccy, vals in sorted(totals_raw.items())
    }

    return CommandResult(
        data={
            "accounts": list(scope.accounts),
            "count": len(balances),
            "balances": balances,
            "totals_by_currency": totals_by_currency,
            "buying_power_note": (
                "Cash, MMF, and pending buckets are reported separately from recorded holdings; "
                "totals do not represent broker buying power."
            ),
        },
        meta={
            "command": "mino cash balance",
            "scope_mode": scope.mode,
            **({"group_id": scope.group_id} if scope.group_id else {}),
        },
        table_renderer=_render_cash_balance_table,
        csv_renderer=_render_cash_balance_csv,
    )


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource("cash", "Inspect recorded cash, MMF, and pending transit balances (read-only).")
    registry.register_command(
        CommandSchema(
            resource="cash",
            action="balance",
            description="Read recorded cash, MMF, and pending balances separately without network calls or writes.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", description="Single account ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("accounts", ("--accounts",), "string", description="Comma-separated account IDs.", mutually_exclusive_group="account_scope"),
                ParameterSpec("group", ("--group",), "string", description="Account group ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("all", ("--all",), "boolean", default=False, description="Include all active accounts.", mutually_exclusive_group="account_scope"),
                ParameterSpec("broker", ("--broker",), "string", description="Filter by broker name."),
                ParameterSpec("currency", ("--currency",), "string", description="Filter by currency code."),
            ),
            response_schema={
                "type": "object",
                "required": ["accounts", "count", "balances", "totals_by_currency"],
            },
            examples=(
                "mino cash balance --account demo --json",
                "mino cash balance --group grp-core --currency USD --format csv",
            ),
        )
    )


def register_cash_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "cash",
        parents=[shared_parent],
        help="Inspect cash, MMF, and pending balances.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    p_bal = sub.add_parser("balance", parents=[shared_parent], help="Show separated cash, MMF, and pending balances.")
    add_read_account_scope_args(p_bal)
    p_bal.add_argument("--broker", default=None, help="Filter by broker name.")
    p_bal.add_argument("--currency", default=None, help="Filter by currency code.")
    p_bal.set_defaults(handler=_cmd_cash_balance)
