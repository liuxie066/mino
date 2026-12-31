"""`mino cash-flow` resource commands (CRUD, FX confirmation, and holding effects)."""
from __future__ import annotations

import argparse
from datetime import date
from decimal import Decimal
from typing import Any, Mapping, Optional

from src.app.cash_flow_api_service import CashFlowApiError
from src.app.cash_flow_effect_service import _PROTECTED_INFLIGHT_STATES
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.cash_flow_fx_confirmation import (
    ALLOWED_FX_EVIDENCE_TYPES,
    evaluate_cash_flow_fx_confirmation,
)
from src.app.operation_state import OperationStateStore
from src.domain.cash_flow_contracts import (
    CompletedCashFlowFacts,
    cash_flow_generated_fingerprint,
)
from src.domain.holding_values import canonical_holding_number
from src.storage.sqlite.connection import parse_strict_decimal

from ..envelope import to_decimal_str
from ..formatting import render_csv, render_key_values, render_table
from ..runtime import CliError
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import (
    VALID_PERIODS,
    add_read_account_scope_args,
    add_time_scope_args,
    add_write_account_arg,
    parse_iso_date,
    require_single_account,
    resolve_read_account_scope,
    resolve_time_scope,
)
from . import CommandResult


CLI_ACTOR = "mino_cli"
_BUSINESS_EFFECT_ACTIONS: tuple[str, ...] = ("apply_delta", "already_reflected")
_EFFECT_ACTIONS: tuple[str, ...] = ("apply_delta", "already_reflected", "accept_current", "restore")
_FX_EVIDENCE_TYPES: tuple[str, ...] = tuple(sorted(ALLOWED_FX_EVIDENCE_TYPES))


def _resolve_write_mode(args: Any) -> tuple[bool, bool]:
    explicit_preview = bool(getattr(args, "preview", False))
    explicit_apply = bool(getattr(args, "apply", False))
    if explicit_preview and explicit_apply:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--preview and --apply are mutually exclusive",
            exit_code=2,
        )
    return (not explicit_apply), bool(getattr(args, "confirm", False))


def _parse_cli_decimal(raw: Any, *, field_name: str) -> Decimal:
    text = str(raw or "").strip()
    if not text:
        raise CliError(
            "INVALID_ARGUMENTS",
            f"--{field_name.replace('_', '-')} must be a non-empty decimal number",
            exit_code=2,
            details={"field": field_name},
        )
    return parse_strict_decimal(text, field_name=field_name)


def _readonly_op_store() -> Optional[OperationStateStore]:
    db_path = OperationStateStore.resolve_db_path_read_only()
    if not db_path.exists():
        return None
    return OperationStateStore(db_path=db_path, read_only=True)


def _readonly_effect_store() -> Optional[CashFlowEffectStore]:
    db_path = CashFlowEffectStore.resolve_db_path()
    if not db_path.exists():
        return None
    return CashFlowEffectStore(db_path=db_path, read_only=True)


def _derive_fx_status(
    raw_record: Any,
    op_store: Optional[OperationStateStore],
) -> str:
    fields = raw_record.canonical_fields()
    currency = str(fields.get("currency") or "").strip().upper()
    if currency == "CNY":
        return "not_applicable"
    completed, _ = CompletedCashFlowFacts.validate(raw_record)
    if completed is None:
        return "pending_fx"
    if op_store is None:
        return "unconfirmed"
    conf = op_store.latest_fx_confirmation(raw_record.record_id)
    fp = cash_flow_generated_fingerprint(completed)
    evaluation = evaluate_cash_flow_fx_confirmation(
        {
            "record_id": raw_record.record_id,
            "flow_date": completed.flow_date.isoformat(),
            "generated_fingerprint": fp,
            "exchange_rate": completed.exchange_rate,
            "cny_amount": completed.cny_amount,
        },
        conf,
    )
    return "confirmed" if evaluation.get("valid") else "unconfirmed"


def _format_cash_flow_item(
    item: Mapping[str, Any],
    *,
    fx_status: str,
    updated_at_utc: Optional[str] = None,
) -> dict[str, Any]:
    latest_effect = item.get("latest_effect")
    return {
        "record_id": str(item["record_id"]),
        "account_id": str(item.get("account") or ""),
        "flow_date": str(item.get("flow_date") or "")[:10] or None,
        "broker": item.get("broker"),
        "amount": to_decimal_str(item.get("amount"), field_name="amount"),
        "currency": str(item.get("currency") or "").strip().upper() or None,
        "exchange_rate": to_decimal_str(item.get("exchange_rate"), field_name="exchange_rate"),
        "amount_cny": to_decimal_str(item.get("cny_amount"), field_name="cny_amount"),
        "flow_type": item.get("flow_type"),
        "fx_status": fx_status,
        "effect_status": (str(latest_effect["state"]) if isinstance(latest_effect, Mapping) else None),
        "effect_id": (str(latest_effect["effect_id"]) if isinstance(latest_effect, Mapping) else None),
        "remark": item.get("remark"),
        "updated_at_utc": updated_at_utc,
    }


def _updated_at_map_for_account(service: Any, account_id: str) -> dict[str, str]:
    if getattr(service.storage, "backend_name", None) != "sqlite":
        return {}
    with service.storage.connection_manager.read_connection() as conn:
        rows = conn.execute(
            "SELECT record_id, updated_at_utc FROM cash_flow WHERE account = ?",
            (account_id,),
        ).fetchall()
    return {str(r["record_id"]): str(r["updated_at_utc"]) for r in rows}


def _derive_effect_actions_and_blockers(eff: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    state = str(eff.get("state") or "")
    mode = str(eff.get("mode") or "")
    kind = str(eff.get("effect_kind") or "cash_flow")
    blockers: list[str] = []
    if eff.get("last_error"):
        blockers.append(str(eff["last_error"]))

    if state in {"applied", "record_only", "superseded", "no_op"}:
        return [], blockers
    if state in _PROTECTED_INFLIGHT_STATES:
        blockers.append(f"effect is in protected state '{state}'")
        return [], blockers
    if kind == "cash_holding_external_change":
        return ["accept_current", "restore"], blockers
    if mode in {"futu_managed", "futu_auto"}:
        return [], blockers
    return ["apply_delta", "already_reflected"], blockers


def _effect_source_amount(eff: Mapping[str, Any]) -> Optional[str]:
    source = eff.get("source") or {}
    raw_amount = source.get("amount")
    if raw_amount is None:
        raw_amount = source.get("signed_amount")
    if raw_amount is None:
        raw_amount = eff.get("signed_amount")
    return to_decimal_str(raw_amount, field_name="delta")


def _format_effect_summary(eff: Mapping[str, Any]) -> dict[str, Any]:
    source = eff.get("source") or {}
    allowed_actions, blockers = _derive_effect_actions_and_blockers(eff)
    return {
        "effect_id": str(eff["effect_id"]),
        "record_id": str(eff["record_id"]),
        "account_id": str(eff.get("account") or source.get("account") or ""),
        "version": int(eff.get("version") or 1),
        "status": str(eff.get("state") or ""),
        "mode": eff.get("mode"),
        "currency": source.get("currency") or eff.get("currency"),
        "delta": _effect_source_amount(eff),
        "broker": source.get("broker") or eff.get("broker"),
        "flow_date": source.get("flow_date") or eff.get("flow_date"),
        "preview_hash": eff.get("preview_hash"),
        "allowed_actions": allowed_actions,
        "blockers": blockers,
    }


def _build_futu_posting(args: Any) -> Optional[dict[str, Any]]:
    ref = getattr(args, "posting_reference", None)
    at = getattr(args, "posting_at", None)
    posted_date = getattr(args, "posted_date", None)
    arrival_confirmed = bool(getattr(args, "arrival_confirmed", False))

    if at is not None:
        if posted_date is not None:
            raise CliError(
                "INVALID_ARGUMENTS",
                "--posting-at and --posted-date cannot be combined",
                exit_code=2,
            )
        if not str(ref or "").strip() or not str(at).strip():
            raise CliError(
                "INVALID_ARGUMENTS",
                "--posting-reference and --posting-at must be provided together as non-empty values",
                exit_code=2,
            )
        return {"reference": str(ref).strip(), "posted_at": str(at).strip()}

    if posted_date is not None:
        parsed_date = parse_iso_date(posted_date, flag_name="--posted-date").isoformat()
        payload: dict[str, Any] = {
            "posted_date": parsed_date,
            "arrival_confirmed": arrival_confirmed,
        }
        if ref is not None and str(ref).strip():
            payload["reference"] = str(ref).strip()
        return payload

    if arrival_confirmed:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--arrival-confirmed requires --posted-date",
            exit_code=2,
        )
    if ref is not None:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--posting-reference requires --posting-at or --posted-date",
            exit_code=2,
        )
    return None


def _resolve_business_effect_action(args: Any) -> Optional[str]:
    raw = getattr(args, "effect_action", None)
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--action cannot be empty; omit --action for pure Futu effects or choose apply_delta / already_reflected for manual effects",
            exit_code=2,
        )
    if cleaned not in _BUSINESS_EFFECT_ACTIONS:
        raise CliError(
            "INVALID_ARGUMENTS",
            f"unsupported --action {raw!r}; business entry accepts apply_delta or already_reflected",
            exit_code=2,
        )
    return cleaned


def _build_effect_target_changes(res: Mapping[str, Any]) -> tuple[list[dict[str, Any]], Optional[str]]:
    target_rows = res.get("target_rows")
    changes: list[dict[str, Any]] = []
    if isinstance(target_rows, list) and target_rows:
        for row in target_rows:
            if not isinstance(row, Mapping):
                continue
            ident = row.get("identity") or {}
            before = row.get("before") or {}
            target = row.get("target") or {}
            before_qty = parse_strict_decimal(before.get("quantity", 0), field_name="before_quantity")
            target_qty_raw = row.get("target_quantity")
            if target_qty_raw is None:
                target_qty_raw = target.get("quantity", 0)
            target_qty = parse_strict_decimal(target_qty_raw, field_name="target_quantity")
            actual_delta = target_qty - before_qty
            changes.append({
                "account_id": str(ident.get("account") or target.get("account") or ""),
                "broker": str(ident.get("broker") or target.get("broker") or ""),
                "asset_id": str(ident.get("asset_id") or target.get("asset_id") or ""),
                "currency": str(target.get("currency") or before.get("currency") or ""),
                "before_quantity": canonical_holding_number(before_qty),
                "actual_delta": canonical_holding_number(actual_delta),
                "target_quantity": canonical_holding_number(target_qty),
                "source_delta": to_decimal_str(row.get("delta"), field_name="source_delta"),
                "target_source": row.get("target_source"),
            })
    elif res.get("mode") == "record_only":
        return [], "0"

    if not changes:
        return [], "0" if res.get("mode") == "record_only" else None
    if len(changes) == 1:
        return changes, changes[0]["actual_delta"]
    return changes, None


def _pending_receipts_status() -> dict[str, Any]:
    store = _readonly_effect_store()
    pending_count = 0
    if store is not None:
        try:
            pending_count = len(store.list_pending_receipts(limit=1000))
        except Exception:
            pending_count = 0
    return {
        "dispatched": False,
        "pending_count": pending_count,
        "dispatch_command": "mino admin audit receipts dispatch --confirm",
        "note": "single-effect confirmation does not dispatch receipts; use batch dispatch or scan with separate authorization",
    }


def _render_effect_preview_table(envelope: Mapping[str, Any]) -> str:
    data = envelope.get("data") or {}
    changes = data.get("target_changes") or []
    headers = ("ACCOUNT", "BROKER", "CCY", "BEFORE", "ACTUAL_DELTA", "TARGET")
    rows = [
        [
            c["account_id"],
            c["broker"],
            c["currency"],
            c["before_quantity"],
            c["actual_delta"],
            c["target_quantity"],
        ]
        for c in changes
    ]
    tbl = render_table(
        headers,
        rows,
        right_align_columns=(3, 4, 5),
        empty_message="(no balance target changes; record-only)",
    )
    meta_lines = render_key_values([
        ("effect_id", data.get("effect_id")),
        ("account_id", data.get("account_id")),
        ("action", data.get("action")),
        ("mode", data.get("mode")),
        ("source_amount", data.get("source_amount")),
        ("actual_delta", data.get("actual_delta")),
        ("preview_hash", data.get("preview_hash")),
    ])
    return f"{meta_lines}\n\n{tbl}"


# ========== Renderers ==========


def _render_cf_list_table(envelope: Mapping[str, Any]) -> str:
    flows = (envelope.get("data") or {}).get("flows") or []
    headers = ("RECORD_ID", "ACCOUNT", "DATE", "BROKER", "AMOUNT", "CCY", "RATE", "CNY", "FX", "EFFECT")
    rows = [
        [
            f["record_id"],
            f["account_id"],
            f["flow_date"],
            f["broker"],
            f["amount"],
            f["currency"],
            f["exchange_rate"],
            f["amount_cny"],
            f["fx_status"],
            f["effect_status"],
        ]
        for f in flows
    ]
    return render_table(headers, rows, right_align_columns=(4, 6, 7), empty_message="(no cash flows)")


def _render_cf_list_csv(envelope: Mapping[str, Any]) -> str:
    flows = (envelope.get("data") or {}).get("flows") or []
    headers = (
        "record_id",
        "account_id",
        "flow_date",
        "broker",
        "amount",
        "currency",
        "exchange_rate",
        "amount_cny",
        "fx_status",
        "effect_status",
        "remark",
        "updated_at_utc",
    )
    rows = [[f.get(h) for h in headers] for f in flows]
    return render_csv(headers, rows)


def _render_effect_list_table(envelope: Mapping[str, Any]) -> str:
    effects = (envelope.get("data") or {}).get("effects") or []
    headers = ("EFFECT_ID", "RECORD_ID", "VER", "STATUS", "CCY", "DELTA", "ALLOWED_ACTIONS")
    rows = [
        [
            e["effect_id"],
            e["record_id"],
            e["version"],
            e["status"],
            e["currency"],
            e["delta"],
            ",".join(e["allowed_actions"]),
        ]
        for e in effects
    ]
    return render_table(headers, rows, right_align_columns=(2, 5), empty_message="(no cash-flow effects)")


def _render_effect_list_csv(envelope: Mapping[str, Any]) -> str:
    effects = (envelope.get("data") or {}).get("effects") or []
    headers = ("effect_id", "record_id", "account_id", "version", "status", "currency", "delta", "allowed_actions", "blockers")
    rows = [[e.get(h) for h in headers] for e in effects]
    return render_csv(headers, rows)


# ========== Cash-Flow Command Handlers ==========


def _cmd_cf_list(args: argparse.Namespace, service: Any) -> CommandResult:
    scope = resolve_read_account_scope(args, service)
    time_scope = resolve_time_scope(args)
    broker_filter = str(args.broker).strip() if args.broker is not None else None
    currency_filter = str(args.currency).strip().upper() if args.currency is not None else None
    direction_filter = str(args.direction).strip().lower() if args.direction is not None else None

    cf_svc = service.cash_flow_api_service()
    op_store = _readonly_op_store()

    flows: list[dict[str, Any]] = []
    totals_by_ccy_raw: dict[str, dict[str, Any]] = {}
    cny_total = Decimal("0")
    unconfirmed_fx_count = 0
    missing_cny_count = 0

    for account_id in scope.accounts:
        raw_by_id = {
            r.record_id: r for r in service.storage.get_raw_cash_flows(account=account_id)
        }
        updated_map = _updated_at_map_for_account(service, account_id)
        listed = cf_svc.list_cash_flows(account=account_id)
        for item in listed.get("cash_flows") or []:
            rid = str(item["record_id"])
            raw_rec = raw_by_id.get(rid)
            fx_status = _derive_fx_status(raw_rec, op_store) if raw_rec is not None else "unknown"
            shaped = _format_cash_flow_item(
                item,
                fx_status=fx_status,
                updated_at_utc=updated_map.get(rid),
            )
            if broker_filter is not None and str(shaped["broker"] or "").strip() != broker_filter:
                continue
            if currency_filter is not None and shaped["currency"] != currency_filter:
                continue
            if shaped["flow_date"] is not None:
                try:
                    fd = date.fromisoformat(shaped["flow_date"])
                except ValueError:
                    fd = None
            else:
                fd = None
            if time_scope.start_date is not None and (fd is None or fd < time_scope.start_date):
                continue
            if time_scope.end_date is not None and (fd is None or fd > time_scope.end_date):
                continue

            amt_dec = parse_strict_decimal(shaped["amount"], field_name="amount") if shaped["amount"] is not None else None
            if direction_filter == "in" and (amt_dec is None or amt_dec <= 0):
                continue
            if direction_filter == "out" and (amt_dec is None or amt_dec >= 0):
                continue

            flows.append(shaped)
            ccy = shaped["currency"] or "UNKNOWN"
            bucket = totals_by_ccy_raw.setdefault(
                ccy,
                {"inflow": Decimal("0"), "outflow": Decimal("0"), "net": Decimal("0"), "count": 0},
            )
            bucket["count"] += 1
            if amt_dec is not None:
                bucket["net"] += amt_dec
                if amt_dec > 0:
                    bucket["inflow"] += amt_dec
                elif amt_dec < 0:
                    bucket["outflow"] += amt_dec

            if shaped["amount_cny"] is None:
                missing_cny_count += 1
            elif fx_status in {"unconfirmed", "pending_fx"}:
                unconfirmed_fx_count += 1
            else:
                cny_total += parse_strict_decimal(shaped["amount_cny"], field_name="amount_cny")

    flows.sort(key=lambda row: (str(row.get("flow_date") or ""), str(row["record_id"])), reverse=True)
    totals_by_currency = {
        ccy: {
            "inflow": canonical_holding_number(vals["inflow"]),
            "outflow": canonical_holding_number(vals["outflow"]),
            "net": canonical_holding_number(vals["net"]),
            "count": vals["count"],
        }
        for ccy, vals in sorted(totals_by_ccy_raw.items())
    }

    cny_complete = unconfirmed_fx_count == 0 and missing_cny_count == 0
    return CommandResult(
        data={
            "accounts": list(scope.accounts),
            "count": len(flows),
            "flows": flows,
            "totals_by_currency": totals_by_currency,
            "cny_summary": {
                "confirmed_total_cny": canonical_holding_number(cny_total),
                "complete": cny_complete,
                "unconfirmed_fx_count": unconfirmed_fx_count,
                "missing_cny_count": missing_cny_count,
            },
        },
        meta={
            "command": "mino cash-flow list",
            "scope_mode": scope.mode,
            **({"group_id": scope.group_id} if scope.group_id else {}),
        },
        status="ok" if cny_complete else "partial",
        table_renderer=_render_cf_list_table,
        csv_renderer=_render_cf_list_csv,
    )


def _cmd_cf_get(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    record_id = str(args.record_id or "").strip()
    if not record_id:
        raise CliError("INVALID_ARGUMENTS", "--record-id is required", exit_code=2)

    cf_svc = service.cash_flow_api_service()
    listed = cf_svc.list_cash_flows(account=account_id)
    op_store = _readonly_op_store()
    raw_by_id = {r.record_id: r for r in service.storage.get_raw_cash_flows(account=account_id)}
    updated_map = _updated_at_map_for_account(service, account_id)

    for item in listed.get("cash_flows") or []:
        if str(item["record_id"]) == record_id:
            raw_rec = raw_by_id.get(record_id)
            fx_status = _derive_fx_status(raw_rec, op_store) if raw_rec is not None else "unknown"
            shaped = _format_cash_flow_item(
                item,
                fx_status=fx_status,
                updated_at_utc=updated_map.get(record_id),
            )
            return CommandResult(
                data=shaped,
                meta={"command": "mino cash-flow get", "account_id": account_id},
                table_renderer=lambda env: render_key_values(list((env.get("data") or {}).items())),
            )

    raise CashFlowApiError(
        f"cash_flow record not found in account {account_id!r}: {record_id!r}",
        code="CASH_FLOW_NOT_FOUND",
        status_code=404,
        details={"account_id": account_id, "record_id": record_id},
    )


def _cmd_cf_create(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, confirm = _resolve_write_mode(args)
    flow_date = parse_iso_date(args.flow_date, flag_name="--date").isoformat()
    amount_dec = _parse_cli_decimal(args.amount, field_name="amount")
    operation_id = str(args.operation_id or "").strip()
    if not operation_id:
        raise CliError("INVALID_ARGUMENTS", "--operation-id is required", exit_code=2)

    currency = str(args.currency or "").strip().upper()
    rate_dec = (
        _parse_cli_decimal(args.exchange_rate, field_name="exchange_rate")
        if args.exchange_rate is not None
        else None
    )
    rate_date = (
        parse_iso_date(args.rate_date, flag_name="--rate-date").isoformat()
        if args.rate_date is not None
        else None
    )
    evidence_type = args.evidence_type
    if currency != "CNY" and rate_dec is not None and not evidence_type:
        evidence_type = "manual_supplement"

    cf_svc = service.cash_flow_api_service()
    res = cf_svc.create_cash_flow(
        account=account_id,
        broker=args.broker,
        flow_date=flow_date,
        amount=amount_dec,
        currency=currency,
        remark=args.remark,
        exchange_rate=rate_dec,
        rate_date=rate_date,
        rate_source=args.rate_source,
        exchange_rate_evidence_type=evidence_type,
        client_request_id=operation_id,
        dry_run=dry_run,
        confirm=confirm,
        actor=CLI_ACTOR,
    )

    if res["dry_run"]:
        cf = res["cash_flow"]
        fx_status = "not_applicable" if cf["currency"] == "CNY" else "will_confirm"
        data = {
            "action": "create",
            "mode": "preview",
            "dry_run": True,
            "applied": False,
            "replayed": bool(res.get("replayed", False)),
            "record_id": res.get("record_id"),
            "account_id": cf["account"],
            "broker": cf["broker"],
            "flow_date": cf["flow_date"],
            "amount": cf["amount"],
            "currency": cf["currency"],
            "exchange_rate": cf["exchange_rate"],
            "amount_cny": cf["cny_amount"],
            "fx_status": fx_status,
            "effect_status": None,
            "effect_id": None,
            "client_operation_id": operation_id,
            "request_digest": res.get("request_digest"),
        }
    else:
        eff = res.get("effect") or {}
        fx_status = (
            "not_applicable"
            if currency == "CNY"
            else ("confirmed" if res.get("fx_confirmation") else "unconfirmed")
        )
        # Re-read the committed row to report exact persisted fields
        raw_rows = service.storage.get_raw_cash_flows(record_id=res["record_id"])
        fields = raw_rows[0].canonical_fields() if raw_rows else {}
        data = {
            "action": "create",
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "replayed": bool(res.get("replayed", False)),
            "record_id": res["record_id"],
            "account_id": account_id,
            "broker": fields.get("broker") or args.broker,
            "flow_date": fields.get("flow_date") or flow_date,
            "amount": to_decimal_str(fields.get("amount", amount_dec), field_name="amount"),
            "currency": currency,
            "exchange_rate": to_decimal_str(fields.get("exchange_rate", rate_dec), field_name="exchange_rate"),
            "amount_cny": to_decimal_str(fields.get("cny_amount"), field_name="amount_cny"),
            "fx_status": fx_status,
            "effect_status": eff.get("state") or res.get("discovery_status"),
            "effect_id": eff.get("effect_id"),
            "discovery_status": res.get("discovery_status"),
            "client_operation_id": operation_id,
            "request_digest": res.get("request_digest"),
            **({"write_seq": int(res["write_seq"])} if res.get("write_seq") is not None else {}),
        }

    return CommandResult(
        data=data,
        meta={"command": "mino cash-flow create", "dry_run": bool(res["dry_run"])},
        table_renderer=lambda env: render_key_values(list((env.get("data") or {}).items())),
    )


def _cmd_cf_update(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, confirm = _resolve_write_mode(args)
    record_id = str(args.record_id or "").strip()
    expected_updated_at = str(args.expected_updated_at or "").strip()
    if not record_id or not expected_updated_at:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--record-id and --expected-updated-at are required",
            exit_code=2,
        )
    if not dry_run and not confirm:
        raise CashFlowApiError(
            "updating a cash flow with --apply requires explicit --confirm",
            code="CONFIRMATION_REQUIRED",
            status_code=400,
        )

    cf_svc = service.cash_flow_api_service()
    cf_svc._require_sqlite_storage()
    with service.storage.connection_manager.read_connection() as conn:
        row = conn.execute("SELECT * FROM cash_flow WHERE record_id = ?", (record_id,)).fetchone()
    if row is None or str(row["account"]) != account_id:
        raise CashFlowApiError("cash_flow not found", code="CASH_FLOW_NOT_FOUND", status_code=404)
    before = dict(row)
    if str(before["updated_at_utc"]) != expected_updated_at:
        raise CashFlowApiError("version conflict", code="CASH_FLOW_VERSION_CONFLICT", status_code=409)

    eff_store = _readonly_effect_store()
    if eff_store is not None:
        latest_eff = eff_store.get_latest_for_record(record_id, effect_kind="cash_flow")
        if latest_eff and latest_eff.get("state") in _PROTECTED_INFLIGHT_STATES:
            raise CashFlowApiError("effect in progress", code="EFFECT_APPLYING_IN_PROGRESS", status_code=409)

    fields = {
        "broker": args.broker if args.broker is not None else before["broker"],
        "flow_date": (
            parse_iso_date(args.flow_date, flag_name="--date").isoformat()
            if args.flow_date is not None
            else str(before["flow_date"])
        ),
        "amount": (
            _parse_cli_decimal(args.amount, field_name="amount")
            if args.amount is not None
            else parse_strict_decimal(before["amount"], field_name="amount")
        ),
        "currency": (
            str(args.currency).strip().upper()
            if args.currency is not None
            else str(before["currency"]).strip().upper()
        ),
        "remark": args.remark if args.remark is not None else before.get("remark"),
        "exchange_rate": (
            _parse_cli_decimal(args.exchange_rate, field_name="exchange_rate")
            if args.exchange_rate is not None
            else (
                parse_strict_decimal(before["exchange_rate"], field_name="exchange_rate")
                if before.get("exchange_rate") not in (None, "")
                else None
            )
        ),
        "rate_date": (
            parse_iso_date(args.rate_date, flag_name="--rate-date").isoformat()
            if args.rate_date is not None
            else None
        ),
        "rate_source": args.rate_source,
        "exchange_rate_evidence_type": args.evidence_type,
    }
    if fields["currency"] != "CNY" and fields["exchange_rate"] is not None and not fields["exchange_rate_evidence_type"]:
        fields["exchange_rate_evidence_type"] = "manual_supplement"

    if dry_run:
        prepared = cf_svc._prepare_create_request(account=account_id, **fields)
        return CommandResult(
            data={
                "action": "update",
                "mode": "preview",
                "dry_run": True,
                "applied": False,
                "account_id": account_id,
                "record_id": record_id,
                "before": {
                    "broker": before["broker"],
                    "flow_date": before["flow_date"],
                    "amount": to_decimal_str(before["amount"], field_name="amount"),
                    "currency": before["currency"],
                    "exchange_rate": to_decimal_str(before.get("exchange_rate"), field_name="exchange_rate"),
                    "amount_cny": to_decimal_str(before.get("cny_amount"), field_name="amount_cny"),
                    "remark": before.get("remark"),
                    "updated_at_utc": before["updated_at_utc"],
                },
                "after": {
                    "broker": prepared["canonical_broker"],
                    "flow_date": prepared["flow_date"].isoformat(),
                    "amount": canonical_holding_number(prepared["amount"]),
                    "currency": prepared["currency"],
                    "exchange_rate": canonical_holding_number(prepared["exchange_rate"]),
                    "amount_cny": canonical_holding_number(prepared["cny_amount"]),
                    "remark": prepared["remark"],
                },
            },
            meta={"command": "mino cash-flow update", "dry_run": True},
        )

    res = cf_svc.update_cash_flow(
        record_id,
        account=account_id,
        expected_updated_at_utc=expected_updated_at,
        actor=CLI_ACTOR,
        reason=args.reason or "mino_cash_flow_update",
        **fields,
    )
    return CommandResult(
        data={
            "action": "update",
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "account_id": account_id,
            "record_id": record_id,
            "cash_flow": res.get("cash_flow"),
            "discovery_status": res.get("discovery_status"),
            "write_seq": int(res["write_seq"]),
        },
        meta={"command": "mino cash-flow update", "dry_run": False},
    )


def _cmd_cf_delete(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, confirm = _resolve_write_mode(args)
    record_id = str(args.record_id or "").strip()
    expected_updated_at = str(args.expected_updated_at or "").strip()
    if not record_id or not expected_updated_at:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--record-id and --expected-updated-at are required",
            exit_code=2,
        )

    cf_svc = service.cash_flow_api_service()
    cf_svc._require_sqlite_storage()
    with service.storage.connection_manager.read_connection() as conn:
        row = conn.execute("SELECT * FROM cash_flow WHERE record_id = ?", (record_id,)).fetchone()
    if row is None or str(row["account"]) != account_id:
        raise CashFlowApiError("cash_flow not found", code="CASH_FLOW_NOT_FOUND", status_code=404)
    before = dict(row)
    if str(before["updated_at_utc"]) != expected_updated_at:
        raise CashFlowApiError("version conflict", code="CASH_FLOW_VERSION_CONFLICT", status_code=409)

    if dry_run:
        # Mirror write-path inflight-effect guard in preview without creating an absent effects DB.
        eff_db_path = CashFlowEffectStore.resolve_db_path()
        if eff_db_path.is_file():
            eff_store = CashFlowEffectStore(db_path=eff_db_path, read_only=True)
            latest_eff = eff_store.get_latest_for_record(record_id, effect_kind="cash_flow")
            if latest_eff and latest_eff.get("state") in _PROTECTED_INFLIGHT_STATES:
                raise CashFlowApiError("effect in progress", code="EFFECT_APPLYING_IN_PROGRESS", status_code=409)
        return CommandResult(
            data={
                "action": "delete",
                "mode": "preview",
                "dry_run": True,
                "applied": False,
                "account_id": account_id,
                "record_id": record_id,
                "before": {
                    "broker": before["broker"],
                    "flow_date": before["flow_date"],
                    "amount": to_decimal_str(before["amount"], field_name="amount"),
                    "currency": before["currency"],
                    "amount_cny": to_decimal_str(before.get("cny_amount"), field_name="amount_cny"),
                    "updated_at_utc": before["updated_at_utc"],
                },
                "after": None,
            },
            meta={"command": "mino cash-flow delete", "dry_run": True},
        )

    res = cf_svc.delete_cash_flow(
        record_id,
        account=account_id,
        expected_updated_at_utc=expected_updated_at,
        confirm=confirm,
        actor=CLI_ACTOR,
        reason=args.reason or "mino_cash_flow_delete",
    )
    return CommandResult(
        data={
            "action": "delete",
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "deleted": True,
            "account_id": account_id,
            "record_id": record_id,
            "discovery_status": res.get("discovery_status"),
            "write_seq": int(res["write_seq"]),
        },
        meta={"command": "mino cash-flow delete", "dry_run": False},
    )


def _cmd_cf_confirm_fx(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, confirm = _resolve_write_mode(args)
    record_id = str(args.record_id or "").strip()
    if not record_id:
        raise CliError("INVALID_ARGUMENTS", "--record-id is required", exit_code=2)

    # Strict account ownership check BEFORE invoking confirm_fx
    raw_rows = service.storage.get_raw_cash_flows(record_id=record_id)
    if not raw_rows or str(raw_rows[0].canonical_fields().get("account") or "") != account_id:
        raise CashFlowApiError(
            f"cash_flow record not found in account {account_id!r}: {record_id!r}",
            code="CASH_FLOW_NOT_FOUND",
            status_code=404,
            details={"account_id": account_id, "record_id": record_id},
        )

    rate_dec = _parse_cli_decimal(args.exchange_rate, field_name="exchange_rate")
    rate_date = parse_iso_date(args.rate_date, flag_name="--rate-date").isoformat()
    cf_svc = service.cash_flow_api_service()
    res = cf_svc.confirm_fx(
        record_id,
        exchange_rate=rate_dec,
        rate_date=rate_date,
        rate_source=args.rate_source,
        exchange_rate_evidence_type=args.evidence_type or "manual_supplement",
        dry_run=dry_run,
        confirm=confirm,
        actor=CLI_ACTOR,
    )
    data = {
        "action": "confirm-fx",
        "mode": "preview" if res["dry_run"] else "applied",
        "dry_run": bool(res["dry_run"]),
        "applied": bool(res["applied"]),
        "account_id": account_id,
        "record_id": record_id,
        "exchange_rate": res["exchange_rate"],
        "amount_cny": res["cny_amount"],
        "rate_date": res["exchange_rate_date"],
        "rate_source": res["exchange_rate_source"],
        "evidence_type": res["exchange_rate_evidence_type"],
        **({"needs_reconcile": bool(res["needs_reconcile"])} if "needs_reconcile" in res else {}),
        **({"fx_confirmation": res["fx_confirmation"]} if "fx_confirmation" in res else {}),
    }
    return CommandResult(
        data=data,
        meta={"command": "mino cash-flow confirm-fx", "dry_run": bool(res["dry_run"])},
        table_renderer=lambda env: render_key_values(list((env.get("data") or {}).items())),
    )


# ========== Effect Subcommand Handlers ==========


def _cmd_effect_list(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    store = _readonly_effect_store()
    if store is None:
        return CommandResult(
            data={
                "account_id": account_id,
                "effects_store_initialized": False,
                "count": 0,
                "effects": [],
            },
            meta={"command": "mino cash-flow effect list", "account_id": account_id},
            table_renderer=_render_effect_list_table,
            csv_renderer=_render_effect_list_csv,
        )

    states_filter: Optional[set[str]] = None
    if args.state:
        states_filter = {part.strip() for part in str(args.state).split(",") if part.strip()}
    raw_effects = store.list_effects(
        account=account_id,
        latest_only=not bool(args.all_versions),
        states=states_filter,
    )
    record_filter = str(args.record_id).strip() if args.record_id else None
    effects: list[dict[str, Any]] = []
    for eff in raw_effects:
        if eff.get("effect_kind") != "cash_flow":
            continue
        if record_filter is not None and str(eff.get("record_id") or "") != record_filter:
            continue
        effects.append(_format_effect_summary(eff))

    return CommandResult(
        data={
            "account_id": account_id,
            "effects_store_initialized": True,
            "count": len(effects),
            "effects": effects,
        },
        meta={"command": "mino cash-flow effect list", "account_id": account_id},
        table_renderer=_render_effect_list_table,
        csv_renderer=_render_effect_list_csv,
    )


def _cmd_effect_show(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    effect_id = str(args.effect_id or "").strip()
    if not effect_id:
        raise CliError("INVALID_ARGUMENTS", "--effect-id is required", exit_code=2)
    store = _readonly_effect_store()
    if store is None:
        raise CashFlowApiError(
            f"cash-flow effect not found: {effect_id}",
            code="EFFECT_NOT_FOUND",
            status_code=404,
            details={"account_id": account_id, "effect_id": effect_id},
        )
    eff = store.get_effect(effect_id)
    if eff is None or str(eff.get("account") or "") != account_id or eff.get("effect_kind") != "cash_flow":
        raise CashFlowApiError(
            f"cash-flow effect not found in account {account_id!r}: {effect_id!r}",
            code="EFFECT_NOT_FOUND",
            status_code=404,
            details={"account_id": account_id, "effect_id": effect_id},
        )
    summary = _format_effect_summary(eff)
    summary["before"] = eff.get("before")
    summary["targets"] = eff.get("targets")
    summary["warnings"] = list(eff.get("warnings") or [])
    summary["confirmation"] = eff.get("confirmation")
    return CommandResult(
        data=summary,
        meta={"command": "mino cash-flow effect show", "account_id": account_id},
        table_renderer=lambda env: render_key_values(
            [(k, v) for k, v in (env.get("data") or {}).items() if k not in {"before", "targets", "confirmation"}]
        ),
    )


def _cmd_effect_preview(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    effect_id = str(args.effect_id or "").strip()
    action = _resolve_business_effect_action(args)
    futu_posting = _build_futu_posting(args)

    cf_svc = service.cash_flow_api_service()
    res = cf_svc.preview_effect(
        effect_id,
        expected_account=account_id,
        external_action=action,
        historical_apply=bool(args.historical_apply),
        futu_posting=futu_posting,
        entry_surface="business",
    )
    eff_store = _readonly_effect_store()
    eff = eff_store.get_effect(effect_id) if eff_store is not None else {}
    source = (eff or {}).get("source") or {}
    allowed_actions, blockers = _derive_effect_actions_and_blockers(eff or {"state": "previewed"})
    target_changes, actual_delta = _build_effect_target_changes(res)
    source_amount = _effect_source_amount(eff or {})
    affected_accounts = sorted(
        {c["account_id"] for c in target_changes if c.get("account_id")}
        or {account_id}
    )
    return CommandResult(
        data={
            "effect_id": effect_id,
            "record_id": (eff or {}).get("record_id") or res.get("record_id"),
            "account_id": account_id,
            "account_verified": True,
            "affected_accounts": affected_accounts,
            "action": action,
            "mode": res.get("mode"),
            "status": "previewed",
            "before": res.get("befores") or res.get("before"),
            "delta": source_amount,
            "delta_meaning": "legacy_source_cash_flow_amount",
            "source_amount": source_amount,
            "actual_delta": actual_delta,
            "target_changes": target_changes,
            "after": res.get("targets"),
            "currency": source.get("currency") or (eff or {}).get("currency"),
            "preview_hash": res.get("preview_hash"),
            "historical_apply": bool(args.historical_apply),
            "allowed_actions": allowed_actions,
            "blockers": blockers,
            "warnings": list(res.get("warnings") or []),
            **({"futu_posting": res["futu_posting"]} if res.get("futu_posting") else {}),
        },
        meta={"command": "mino cash-flow effect preview", "account_id": account_id, "dry_run": True},
        warnings=tuple(res.get("warnings") or ()),
        table_renderer=_render_effect_preview_table,
    )


def _cmd_effect_confirm(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    effect_id = str(args.effect_id or "").strip()
    action = _resolve_business_effect_action(args)
    preview_hash = str(args.preview_hash or "").strip()
    if not bool(args.confirm):
        raise CashFlowApiError(
            "confirming a cash-flow effect requires explicit --confirm",
            code="CONFIRMATION_REQUIRED",
            status_code=400,
        )
    if not preview_hash:
        raise CashFlowApiError(
            "confirming a cash-flow effect requires --preview-hash from effect preview",
            code="CONFIRMATION_REQUIRED",
            status_code=400,
        )
    futu_posting = _build_futu_posting(args)
    cf_svc = service.cash_flow_api_service()
    res = cf_svc.confirm_effect(
        effect_id,
        preview_hash=preview_hash,
        confirm=True,
        expected_account=account_id,
        external_action=action,
        historical_apply=bool(args.historical_apply),
        futu_posting=futu_posting,
        entry_surface="business",
    )
    eff = res.get("effect") or {}
    return CommandResult(
        data={
            "effect_id": effect_id,
            "record_id": eff.get("record_id"),
            "account_id": account_id,
            "account_verified": True,
            "action": action,
            "status": eff.get("state") or "applied",
            "applied": True,
            "idempotent_replay": bool(res.get("idempotent_replay", False)),
            "preview_hash": preview_hash,
            "effect": _format_effect_summary(eff) if eff else None,
            "receipts": _pending_receipts_status(),
        },
        meta={"command": "mino cash-flow effect confirm", "account_id": account_id, "dry_run": False},
    )


# ========== Schemas & Registration ==========


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource("cash-flow", "Inspect, create, confirm FX, and reconcile external cash flows and holding effects.")
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="list",
            description="Read-only cash-flow list with per-currency totals and explicit CNY FX-confirmation gap indicators.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", description="Single account ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("accounts", ("--accounts",), "string", description="Comma-separated account IDs.", mutually_exclusive_group="account_scope"),
                ParameterSpec("group", ("--group",), "string", description="Account group ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("all", ("--all",), "boolean", default=False, description="Include all active accounts.", mutually_exclusive_group="account_scope"),
                ParameterSpec("from", ("--from",), "date", description="Start date (YYYY-MM-DD)."),
                ParameterSpec("to", ("--to",), "date", description="End date (YYYY-MM-DD)."),
                ParameterSpec("period", ("--period",), "string", enum=VALID_PERIODS, description="Relative period window."),
                ParameterSpec("broker", ("--broker",), "string", description="Filter by broker name."),
                ParameterSpec("currency", ("--currency",), "string", description="Filter by currency."),
                ParameterSpec("direction", ("--direction",), "string", enum=("in", "out"), description="Filter by inflow or outflow."),
            ),
            response_schema={"type": "object", "required": ["accounts", "count", "flows", "totals_by_currency", "cny_summary"]},
            examples=("mino cash-flow list --account demo --period ytd --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="get",
            description="Get one cash-flow record scoped strictly to an account.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Owning account ID."),
                ParameterSpec("record_id", ("--record-id",), "string", required=True, description="Cash-flow record ID."),
            ),
            response_schema={"type": "object", "required": ["record_id", "account_id", "amount", "currency", "fx_status"]},
            examples=("mino cash-flow get --account demo --record-id cf_123 --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="create",
            description="Create an external cash flow (positive=inflow, negative=outflow, zero rejected). Preview by default.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Target account ID."),
                ParameterSpec("broker", ("--broker",), "string", required=True, description="Broker name."),
                ParameterSpec("date", ("--date",), "date", required=True, description="Flow date (YYYY-MM-DD)."),
                ParameterSpec("amount", ("--amount",), "decimal_string", required=True, description="Exact decimal amount (+inflow / -outflow, nonzero)."),
                ParameterSpec("currency", ("--currency",), "string", required=True, enum=("CNY", "USD", "HKD"), description="Currency code."),
                ParameterSpec("operation_id", ("--operation-id",), "string", required=True, description="Idempotency key (client_request_id)."),
                ParameterSpec("remark", ("--remark",), "string", description="Optional remark."),
                ParameterSpec("exchange_rate", ("--exchange-rate",), "decimal_string", description="Exact decimal FX rate to CNY (required for foreign currency)."),
                ParameterSpec("rate_date", ("--rate-date",), "date", description="FX rate date (must match --date for foreign currency)."),
                ParameterSpec("rate_source", ("--rate-source",), "string", description="FX rate source."),
                ParameterSpec("evidence_type", ("--evidence-type",), "string", enum=_FX_EVIDENCE_TYPES, description="FX evidence type."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute write (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["mode", "dry_run", "applied", "amount", "currency", "fx_status"]},
            examples=(
                "mino cash-flow create --account demo --broker 盈透 --date 2026-08-01 --amount 10000 --currency CNY --operation-id cf-op-01 --json",
                "mino cash-flow create --account demo --broker 盈透 --date 2026-08-01 --amount 10000 --currency CNY --operation-id cf-op-01 --apply --confirm --json",
            ),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="update",
            description="Update an existing cash-flow record using optimistic updated_at lock. Preview by default.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Target account ID."),
                ParameterSpec("record_id", ("--record-id",), "string", required=True, description="Cash-flow record ID."),
                ParameterSpec("expected_updated_at", ("--expected-updated-at",), "string", required=True, description="Optimistic lock updated_at_utc timestamp."),
                ParameterSpec("broker", ("--broker",), "string", description="Updated broker."),
                ParameterSpec("date", ("--date",), "date", description="Updated flow date."),
                ParameterSpec("amount", ("--amount",), "decimal_string", description="Updated exact decimal amount."),
                ParameterSpec("currency", ("--currency",), "string", enum=("CNY", "USD", "HKD"), description="Updated currency."),
                ParameterSpec("remark", ("--remark",), "string", description="Updated remark."),
                ParameterSpec("exchange_rate", ("--exchange-rate",), "decimal_string", description="Updated FX rate."),
                ParameterSpec("rate_date", ("--rate-date",), "date", description="FX rate date."),
                ParameterSpec("rate_source", ("--rate-source",), "string", description="FX rate source."),
                ParameterSpec("evidence_type", ("--evidence-type",), "string", enum=_FX_EVIDENCE_TYPES, description="FX evidence type."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute write (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["action", "mode", "account_id", "record_id"]},
            examples=("mino cash-flow update --account demo --record-id cf_123 --expected-updated-at 2026-08-01T00:00:00Z --remark adjusted --apply --confirm --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="delete",
            description="Delete a cash-flow record using optimistic updated_at lock. Preview by default.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Target account ID."),
                ParameterSpec("record_id", ("--record-id",), "string", required=True, description="Cash-flow record ID."),
                ParameterSpec("expected_updated_at", ("--expected-updated-at",), "string", required=True, description="Optimistic lock updated_at_utc timestamp."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute delete (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["action", "mode", "account_id", "record_id"]},
            examples=("mino cash-flow delete --account demo --record-id cf_123 --expected-updated-at 2026-08-01T00:00:00Z --apply --confirm --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="confirm-fx",
            description="Confirm foreign-currency FX rate evidence for a cash-flow record with exact Decimal precision. Preview by default.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Owning account ID."),
                ParameterSpec("record_id", ("--record-id",), "string", required=True, description="Cash-flow record ID."),
                ParameterSpec("exchange_rate", ("--exchange-rate",), "decimal_string", required=True, description="Exact decimal FX rate."),
                ParameterSpec("rate_date", ("--rate-date",), "date", required=True, description="Rate date (YYYY-MM-DD, must match flow_date)."),
                ParameterSpec("rate_source", ("--rate-source",), "string", required=True, description="Rate source."),
                ParameterSpec("evidence_type", ("--evidence-type",), "string", default="manual_supplement", enum=_FX_EVIDENCE_TYPES, description="Evidence type."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute write (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["action", "mode", "account_id", "record_id", "exchange_rate", "amount_cny"]},
            examples=("mino cash-flow confirm-fx --account demo --record-id cf_123 --exchange-rate 7.2345 --rate-date 2026-08-01 --rate-source pboc --apply --confirm --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="effect list",
            description="Pure read-only listing of cash-flow holding effects (never initializes or creates DB files).",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
                ParameterSpec("state", ("--state",), "string", description="Comma-separated state filter."),
                ParameterSpec("record_id", ("--record-id",), "string", description="Filter by source cash-flow record ID."),
                ParameterSpec("all_versions", ("--all-versions",), "boolean", default=False, description="Include non-latest effect versions."),
            ),
            response_schema={"type": "object", "required": ["account_id", "effects_store_initialized", "count", "effects"]},
            examples=("mino cash-flow effect list --account demo --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="effect show",
            description="Read-only inspection of one cash-flow holding effect scoped strictly to an account.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Owning account ID."),
                ParameterSpec("effect_id", ("--effect-id",), "string", required=True, description="Effect ID."),
            ),
            response_schema={"type": "object", "required": ["effect_id", "record_id", "account_id", "status"]},
            examples=("mino cash-flow effect show --account demo --effect-id eff_123 --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="effect preview",
            description="Preview a cash-flow holding effect action, actual balance deltas per affected account, and preview_hash. Omit --action for pure Futu effects.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Owning/locating account ID."),
                ParameterSpec("effect_id", ("--effect-id",), "string", required=True, description="Effect ID."),
                ParameterSpec("action", ("--action",), "string", required=False, enum=_BUSINESS_EFFECT_ACTIONS, description="Manual action (apply_delta or already_reflected). Omit for pure Futu effects."),
                ParameterSpec("posted_date", ("--posted-date",), "date", description="Routine Futu arrival date (YYYY-MM-DD, pair with --arrival-confirmed)."),
                ParameterSpec("arrival_confirmed", ("--arrival-confirmed",), "boolean", default=False, description="Confirm funds arrived for routine Futu posting."),
                ParameterSpec("posting_reference", ("--posting-reference",), "string", description="Broker posting voucher reference (required for anomaly/voucher Futu proof)."),
                ParameterSpec("posting_at", ("--posting-at",), "string", description="Broker posting timestamp ISO-8601 with timezone."),
                ParameterSpec("historical_apply", ("--historical-apply",), "boolean", default=False, description="Allow historical apply if applicable (never overrides superseded versions)."),
            ),
            response_schema={"type": "object", "required": ["effect_id", "status", "preview_hash", "before", "after", "target_changes", "actual_delta"]},
            examples=(
                "mino cash-flow effect preview --account demo --effect-id eff_123 --action apply_delta --json",
                "mino cash-flow effect preview --account demo --effect-id eff_futu --posted-date 2026-08-01 --arrival-confirmed --json",
            ),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="cash-flow",
            action="effect confirm",
            description="Confirm and apply a previewed cash-flow holding effect (requires --confirm and --preview-hash; does not batch-dispatch receipts).",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Owning/locating account ID."),
                ParameterSpec("effect_id", ("--effect-id",), "string", required=True, description="Effect ID."),
                ParameterSpec("action", ("--action",), "string", required=False, enum=_BUSINESS_EFFECT_ACTIONS, description="Manual action (apply_delta or already_reflected). Omit for pure Futu effects."),
                ParameterSpec("preview_hash", ("--preview-hash",), "string", required=True, description="Preview hash from effect preview."),
                ParameterSpec("posted_date", ("--posted-date",), "date", description="Routine Futu arrival date (YYYY-MM-DD, pair with --arrival-confirmed)."),
                ParameterSpec("arrival_confirmed", ("--arrival-confirmed",), "boolean", default=False, description="Confirm funds arrived for routine Futu posting."),
                ParameterSpec("posting_reference", ("--posting-reference",), "string", description="Broker posting voucher reference."),
                ParameterSpec("posting_at", ("--posting-at",), "string", description="Broker posting timestamp ISO-8601 with timezone."),
                ParameterSpec("historical_apply", ("--historical-apply",), "boolean", default=False, description="Allow historical apply."),
                ParameterSpec("confirm", ("--confirm",), "boolean", required=True, default=False, description="Explicit confirmation flag."),
            ),
            response_schema={"type": "object", "required": ["effect_id", "status", "applied", "preview_hash", "receipts"]},
            examples=("mino cash-flow effect confirm --account demo --effect-id eff_123 --action apply_delta --preview-hash <HASH> --confirm --json",),
        )
    )


def _add_write_guard_args(parser: argparse.ArgumentParser) -> None:
    guard = parser.add_argument_group("write safety (preview by default)")
    guard.add_argument("--preview", action="store_true", default=False, help="Preview only without writing (default).")
    guard.add_argument("--apply", action="store_true", default=False, help="Execute write (requires --confirm).")
    guard.add_argument("--confirm", action="store_true", default=False, help="Explicit confirmation for --apply.")


def register_cash_flow_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "cash-flow",
        parents=[shared_parent],
        help="Manage external cash flows, FX confirmation, and holding effects.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    # list
    p_list = sub.add_parser("list", parents=[shared_parent], help="List external cash flows (read-only).")
    add_read_account_scope_args(p_list)
    add_time_scope_args(p_list)
    p_list.add_argument("--broker", default=None, help="Filter by broker name.")
    p_list.add_argument("--currency", default=None, help="Filter by currency.")
    p_list.add_argument("--direction", choices=("in", "out"), default=None, help="Filter inflow or outflow.")
    p_list.set_defaults(handler=_cmd_cf_list)

    # get
    p_get = sub.add_parser("get", parents=[shared_parent], help="Get one cash-flow record.")
    add_write_account_arg(p_get, required=True)
    p_get.add_argument("--record-id", required=True, help="Cash-flow record ID.")
    p_get.set_defaults(handler=_cmd_cf_get)

    # create
    p_create = sub.add_parser("create", parents=[shared_parent], help="Create a cash-flow record (preview by default).")
    add_write_account_arg(p_create, required=True)
    p_create.add_argument("--broker", required=True, help="Broker name.")
    p_create.add_argument("--date", dest="flow_date", required=True, help="Flow date (YYYY-MM-DD).")
    p_create.add_argument("--amount", required=True, help="Exact decimal amount (+inflow / -outflow).")
    p_create.add_argument("--currency", required=True, help="Currency code (CNY, USD, HKD).")
    p_create.add_argument("--operation-id", required=True, help="Required idempotency key.")
    p_create.add_argument("--remark", default=None, help="Optional remark.")
    p_create.add_argument("--exchange-rate", default=None, help="Exact decimal FX rate.")
    p_create.add_argument("--rate-date", default=None, help="FX rate date (YYYY-MM-DD).")
    p_create.add_argument("--rate-source", default=None, help="FX rate source.")
    p_create.add_argument("--evidence-type", default=None, help="FX evidence type.")
    p_create.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_create)
    p_create.set_defaults(handler=_cmd_cf_create)

    # update
    p_update = sub.add_parser("update", parents=[shared_parent], help="Update a cash-flow record (preview by default).")
    add_write_account_arg(p_update, required=True)
    p_update.add_argument("--record-id", required=True, help="Cash-flow record ID.")
    p_update.add_argument("--expected-updated-at", required=True, help="Optimistic lock updated_at_utc.")
    p_update.add_argument("--broker", default=None, help="Updated broker name.")
    p_update.add_argument("--date", dest="flow_date", default=None, help="Updated flow date.")
    p_update.add_argument("--amount", default=None, help="Updated exact decimal amount.")
    p_update.add_argument("--currency", default=None, help="Updated currency code.")
    p_update.add_argument("--remark", default=None, help="Updated remark.")
    p_update.add_argument("--exchange-rate", default=None, help="Updated FX rate.")
    p_update.add_argument("--rate-date", default=None, help="Updated FX rate date.")
    p_update.add_argument("--rate-source", default=None, help="Updated FX rate source.")
    p_update.add_argument("--evidence-type", default=None, help="Updated FX evidence type.")
    p_update.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_update)
    p_update.set_defaults(handler=_cmd_cf_update)

    # delete
    p_delete = sub.add_parser("delete", parents=[shared_parent], help="Delete a cash-flow record (preview by default).")
    add_write_account_arg(p_delete, required=True)
    p_delete.add_argument("--record-id", required=True, help="Cash-flow record ID.")
    p_delete.add_argument("--expected-updated-at", required=True, help="Optimistic lock updated_at_utc.")
    p_delete.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_delete)
    p_delete.set_defaults(handler=_cmd_cf_delete)

    # confirm-fx
    p_fx = sub.add_parser("confirm-fx", parents=[shared_parent], help="Confirm foreign-currency FX evidence (preview by default).")
    add_write_account_arg(p_fx, required=True)
    p_fx.add_argument("--record-id", required=True, help="Cash-flow record ID.")
    p_fx.add_argument("--exchange-rate", required=True, help="Exact decimal FX rate.")
    p_fx.add_argument("--rate-date", required=True, help="Rate date (YYYY-MM-DD).")
    p_fx.add_argument("--rate-source", required=True, help="Rate source.")
    p_fx.add_argument("--evidence-type", default="manual_supplement", help="FX evidence type.")
    p_fx.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_fx)
    p_fx.set_defaults(handler=_cmd_cf_confirm_fx)

    # effect subgroup
    p_eff = sub.add_parser("effect", parents=[shared_parent], help="Inspect, preview, and confirm cash-flow holding effects.")
    eff_sub = p_eff.add_subparsers(dest="subaction", title="effect actions", metavar="<effect-action>")

    p_el = eff_sub.add_parser("list", parents=[shared_parent], help="List cash-flow holding effects (read-only).")
    add_write_account_arg(p_el, required=True)
    p_el.add_argument("--state", default=None, help="Comma-separated effect state filter.")
    p_el.add_argument("--record-id", default=None, help="Filter by source cash-flow record ID.")
    p_el.add_argument("--all-versions", action="store_true", default=False, help="Include non-latest versions.")
    p_el.set_defaults(handler=_cmd_effect_list)

    p_es = eff_sub.add_parser("show", parents=[shared_parent], help="Show one cash-flow holding effect.")
    add_write_account_arg(p_es, required=True)
    p_es.add_argument("--effect-id", required=True, help="Effect ID.")
    p_es.set_defaults(handler=_cmd_effect_show)

    p_ep = eff_sub.add_parser("preview", parents=[shared_parent], help="Preview a cash-flow holding effect action.")
    add_write_account_arg(p_ep, required=True)
    p_ep.add_argument("--effect-id", required=True, help="Effect ID.")
    p_ep.add_argument("--action", dest="effect_action", default=None, help="Manual action: apply_delta or already_reflected (omit for pure Futu).")
    p_ep.add_argument("--posted-date", default=None, help="Routine Futu arrival date (YYYY-MM-DD).")
    p_ep.add_argument("--arrival-confirmed", action="store_true", default=False, help="Confirm funds arrived for routine Futu posting.")
    p_ep.add_argument("--posting-reference", default=None, help="Broker posting voucher reference.")
    p_ep.add_argument("--posting-at", default=None, help="Broker posting timestamp with timezone.")
    p_ep.add_argument("--historical-apply", action="store_true", default=False, help="Allow historical apply.")
    p_ep.set_defaults(handler=_cmd_effect_preview)

    p_ec = eff_sub.add_parser("confirm", parents=[shared_parent], help="Confirm a previewed cash-flow holding effect.")
    add_write_account_arg(p_ec, required=True)
    p_ec.add_argument("--effect-id", required=True, help="Effect ID.")
    p_ec.add_argument("--action", dest="effect_action", default=None, help="Manual action: apply_delta or already_reflected (omit for pure Futu).")
    p_ec.add_argument("--preview-hash", required=True, help="Preview hash from effect preview.")
    p_ec.add_argument("--posted-date", default=None, help="Routine Futu arrival date (YYYY-MM-DD).")
    p_ec.add_argument("--arrival-confirmed", action="store_true", default=False, help="Confirm funds arrived for routine Futu posting.")
    p_ec.add_argument("--posting-reference", default=None, help="Broker posting voucher reference.")
    p_ec.add_argument("--posting-at", default=None, help="Broker posting timestamp with timezone.")
    p_ec.add_argument("--historical-apply", action="store_true", default=False, help="Allow historical apply.")
    p_ec.add_argument("--confirm", action="store_true", default=False, help="Explicit confirmation flag.")
    p_ec.set_defaults(handler=_cmd_effect_confirm)
