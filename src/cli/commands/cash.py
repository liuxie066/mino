"""`mino cash` resource commands (read-only cash, MMF, and pending balance inspection)."""
from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import json
import sqlite3
from typing import Any, Mapping, Optional

from src.app.futu_balance_sync_service import FutuOpenApiBalanceProvider
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.operation_state_store import OperationStateStore
from src.domain.holding_values import canonical_holding_number
from src.domain.mmf_transit import adjustments_by_currency
from src.models import AssetType, FUTU_PENDING_ASSET_ID
from src.storage.sqlite.connection import NumericDomainError, parse_strict_decimal

from ..formatting import render_csv, render_table
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import add_read_account_scope_args, resolve_read_account_scope
from . import CommandResult


_DEGRADABLE_SQLITE_PRIMARY_CODES = frozenset({
    sqlite3.SQLITE_PERM,
    sqlite3.SQLITE_BUSY,
    sqlite3.SQLITE_LOCKED,
    sqlite3.SQLITE_IOERR,
    sqlite3.SQLITE_CORRUPT,
    sqlite3.SQLITE_CANTOPEN,
    sqlite3.SQLITE_NOTADB,
})


def _is_degradable_sqlite_storage_error(exc: sqlite3.DatabaseError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if not isinstance(code, int):
        return False
    return (code & 0xFF) in _DEGRADABLE_SQLITE_PRIMARY_CODES


def _fmt_opt_dec(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    return canonical_holding_number(value)


def _read_local_verified_mmf_transit_evidence(
    account_id: str,
) -> tuple[dict[str, Decimal], Optional[str], Optional[str]]:
    """Read local confirmed MMF in-transit adjustments strictly read-only without creating DBs or hitting OpenD."""
    op_path = OperationStateStore.resolve_db_path_read_only()
    if not op_path.is_file():
        return {}, None, None
    evidence_store = FutuSyncEvidenceStore()
    try:
        evidence = evidence_store.latest(account_id)
        latest_cash_write = evidence_store.cash_write(account_id)
    except (OSError, json.JSONDecodeError, ValueError):
        return {}, None, None
    if not isinstance(evidence, Mapping):
        return {}, None, None
    metadata = evidence.get("source_metadata")
    cash_write = evidence.get("cash_write")
    snapshot = evidence.get("source_snapshot_id")
    if (
        evidence.get("success") is not True
        or evidence.get("account") != account_id
        or not isinstance(snapshot, str)
        or not snapshot.strip()
        or not isinstance(metadata, Mapping)
        or not isinstance(cash_write, Mapping)
        or cash_write.get("snapshot_id") != snapshot
        or cash_write.get("status") != "verified"
        or cash_write.get("fund_assets") is None
        or ("account" in cash_write and cash_write.get("account") != account_id)
        or ("broker" in cash_write and cash_write.get("broker") != "富途")
    ):
        return {}, None, None
    if latest_cash_write is not None and (
        not isinstance(latest_cash_write, Mapping)
        or latest_cash_write.get("snapshot_id") != snapshot
        or latest_cash_write.get("status") != "verified"
        or ("account" in latest_cash_write and latest_cash_write.get("account") != account_id)
        or ("broker" in latest_cash_write and latest_cash_write.get("broker") != "富途")
    ):
        return {}, None, None
    fingerprint = metadata.get("account_fingerprint")
    if not isinstance(fingerprint, str) or not fingerprint.strip():
        return {}, None, None
    if "source_snapshot_id" in metadata and metadata.get("source_snapshot_id") != snapshot:
        return {}, None, None

    try:
        provider = FutuOpenApiBalanceProvider.from_account(account_id)
    except ValueError:
        return {}, None, None
    if (
        fingerprint != provider.account_fingerprint
        or metadata.get("trd_env") != provider.trd_env
        or (
            "profile_fingerprint" in metadata
            and metadata.get("profile_fingerprint") != provider.profile_fingerprint
        )
    ):
        return {}, None, None

    try:
        store = OperationStateStore(db_path=op_path, read_only=True)
        has_stale_active, superseded_receipt_ids = store.classify_mmf_transfer_snapshots(
            account=account_id,
            broker_account=fingerprint,
            balance_snapshot_id=snapshot,
        )
        if has_stale_active:
            return {}, None, None
        transfers = [
            item
            for item in store.read_mmf_transfers(
                account=account_id,
                broker_account=fingerprint,
                balance_snapshot_id=snapshot,
            )
            if item.receipt_id not in superseded_receipt_ids
        ]
        by_ccy = adjustments_by_currency(
            transfers,
            account=account_id,
            broker_account=fingerprint,
            balance_snapshot_id=snapshot,
        )
        result = {
            str(ccy).upper(): parse_strict_decimal(amt, field_name="in_transit")
            for ccy, amt in by_ccy.items()
            if amt != 0
        }
    except sqlite3.DatabaseError as exc:
        if not _is_degradable_sqlite_storage_error(exc):
            raise
        return {}, None, None
    except (OSError, ValueError, InvalidOperation, NumericDomainError):
        return {}, None, None

    observed_at = cash_write.get("observed_at_utc") or metadata.get("observed_at_utc")
    observed_str = str(observed_at) if observed_at else None
    return result, snapshot, observed_str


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

    mmf_transit_rows: list[dict[str, Any]] = []
    mmf_totals_raw: dict[str, Decimal] = {}

    for account_id in scope.accounts:
        res = manual_svc.list_account_holdings(account_id, include_zero=False)
        has_account_level_futu_pending = False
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
            if kind == "pending" and broker.strip() == "富途":
                pending_qty = parse_strict_decimal(row["quantity"], field_name="quantity")
                if pending_qty != 0:
                    has_account_level_futu_pending = True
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

        # Include verified local MMF in-transit records (strictly read-only, never hits network).
        # Account-level CNY-FUTU-PENDING already aggregates Futu pending assets, so never add
        # per-transfer MMF transit on top of it in the pending bucket; always report it separately.
        if broker_filter is None or broker_filter == "富途":
            transit_by_ccy, transit_snapshot_id, transit_observed_at = (
                _read_local_verified_mmf_transit_evidence(account_id)
            )
        else:
            transit_by_ccy, transit_snapshot_id, transit_observed_at = {}, None, None
        for ccy, transit_amt in sorted(transit_by_ccy.items()):
            if broker_filter is not None and broker_filter != "富途":
                continue
            if currency_filter is not None and ccy != currency_filter:
                continue
            included_in_pending = not has_account_level_futu_pending
            mmf_transit_rows.append({
                "account_id": account_id,
                "broker": "富途",
                "currency": ccy,
                "in_transit": _fmt_opt_dec(transit_amt),
                "snapshot_id": transit_snapshot_id,
                "observed_at": transit_observed_at,
                "included_in_pending": included_in_pending,
            })
            mmf_totals_raw[ccy] = (
                transit_amt if ccy not in mmf_totals_raw else (mmf_totals_raw[ccy] + transit_amt)
            )
            if included_in_pending:
                bucket = _ensure_bucket(account_id, "富途", ccy)
                bucket["pending"] = (
                    transit_amt if bucket["pending"] is None else (bucket["pending"] + transit_amt)
                )
                if transit_observed_at and (
                    bucket["observed_at"] is None
                    or str(transit_observed_at) > str(bucket["observed_at"])
                ):
                    bucket["observed_at"] = str(transit_observed_at)

    mmf_transit_rows.sort(key=lambda item: (item["account_id"], item["broker"], item["currency"]))
    mmf_transit_totals_by_currency = {
        ccy: _fmt_opt_dec(val)
        for ccy, val in sorted(mmf_totals_raw.items())
    }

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
            "mmf_transit": mmf_transit_rows,
            "mmf_transit_totals_by_currency": mmf_transit_totals_by_currency,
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
