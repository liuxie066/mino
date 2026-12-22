"""`mino holding` resource commands (CRUD, batch statement import, operation status)."""
from __future__ import annotations

import argparse
import csv
from decimal import Decimal
import io
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Optional, Sequence

from src.app.manual_holding_service import ManualHoldingError
from src.asset_utils import normalize_holding_asset_id
from src.models import AssetClass, AssetType, Industry
from src.storage.sqlite.connection import parse_strict_decimal

from ..envelope import to_decimal_str
from ..formatting import render_csv, render_key_values, render_table
from ..runtime import CliError
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import (
    add_read_account_scope_args,
    add_write_account_arg,
    parse_iso_date,
    require_single_account,
    resolve_read_account_scope,
)
from . import CommandResult


CLI_ACTOR = "mino_cli"

_ASSET_TYPE_VALUES: tuple[str, ...] = tuple(item.value for item in AssetType)
_ASSET_CLASS_VALUES: tuple[str, ...] = tuple(item.value for item in AssetClass)
_INDUSTRY_VALUES: tuple[str, ...] = tuple(item.value for item in Industry)

_CSV_REQUIRED_COLUMNS = frozenset({"asset_id", "asset_name", "asset_type", "quantity", "currency"})
_CSV_OPTIONAL_COLUMNS = frozenset(
    {"avg_cost", "contract_multiplier", "asset_class", "industry", "tag"}
)
_CSV_ALLOWED_COLUMNS = _CSV_REQUIRED_COLUMNS | _CSV_OPTIONAL_COLUMNS


def _format_holding_entry(row: Mapping[str, Any]) -> dict[str, Any]:
    """Shape a serialized holding row into the canonical Mino CLI holding record."""
    return {
        "account_id": str(row["account"]),
        "record_id": str(row["record_id"]),
        "row_version": int(row["row_version"]),
        "broker": str(row["broker"]),
        "item": {
            "asset_id": str(row["asset_id"]),
            "asset_name": str(row["asset_name"]),
            "asset_type": str(row["asset_type"]),
            "quantity": to_decimal_str(row.get("quantity"), field_name="quantity"),
            "currency": str(row["currency"]),
            "avg_cost": to_decimal_str(row.get("avg_cost"), field_name="avg_cost"),
            "contract_multiplier": row.get("contract_multiplier"),
            "asset_class": row.get("asset_class"),
            "industry": row.get("industry"),
            "tag": list(row.get("tag") or []),
            "snapshot_as_of": row.get("snapshot_as_of"),
            "source_snapshot_id": row.get("source_snapshot_id"),
        },
        "source": str(row.get("data_source") or "manual"),
        "editable": bool(row.get("editable_by_manual", False)),
        "readonly_reason": row.get("readonly_reason"),
        "observed_at": (
            row.get("manual_snapshot_at_utc")
            or row.get("online_sync_at_utc")
            or row.get("updated_at_utc")
        ),
    }


def _parse_cli_decimal(raw: Any, *, field_name: str, allow_empty_none: bool = False) -> Optional[Decimal]:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        if allow_empty_none:
            return None
        raise CliError(
            "INVALID_ARGUMENTS",
            f"--{field_name.replace('_', '-')} must be a non-empty decimal number",
            exit_code=2,
            details={"field": field_name},
        )
    return parse_strict_decimal(text, field_name=field_name)


def _parse_cli_tags(raw_tags: Optional[Sequence[str]]) -> list[str]:
    if not raw_tags:
        return []
    result: list[str] = []
    for raw in raw_tags:
        for part in str(raw).split(","):
            cleaned = part.strip()
            if cleaned:
                result.append(cleaned)
    return result


def _parse_csv_tags(raw: Any) -> list[str]:
    text = str(raw or "").strip()
    if not text:
        return []
    normalized = text.replace("|", ",").replace(";", ",")
    return [part.strip() for part in normalized.split(",") if part.strip()]


def _resolve_write_mode(args: Any) -> tuple[bool, bool]:
    """Resolve (dry_run, confirm) while rejecting conflicting --preview and --apply."""
    explicit_preview = bool(getattr(args, "preview", False))
    explicit_apply = bool(getattr(args, "apply", False))
    if explicit_preview and explicit_apply:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--preview and --apply are mutually exclusive",
            exit_code=2,
        )
    dry_run = not explicit_apply
    confirm = bool(getattr(args, "confirm", False))
    return dry_run, confirm


def _load_import_items(args: Any) -> list[dict[str, Any]]:
    """Read holding snapshot items from --file or --stdin as lossless JSON or CSV."""
    file_path = getattr(args, "file", None)
    use_stdin = bool(getattr(args, "stdin", False))
    if file_path and use_stdin:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--file and --stdin are mutually exclusive; choose one input source",
            exit_code=2,
        )
    if not file_path and not use_stdin:
        raise CliError(
            "INVALID_ARGUMENTS",
            "an input source is required: specify --file <path> or --stdin",
            exit_code=2,
        )

    if file_path:
        path = Path(file_path).expanduser()
        if not path.exists():
            raise CliError(
                "FILE_NOT_FOUND",
                f"import file not found: {path}",
                exit_code=2,
                details={"path": str(path)},
            )
        if not path.is_file():
            raise CliError(
                "INVALID_INPUT_FORMAT",
                f"import path is not a regular file: {path}",
                exit_code=2,
                details={"path": str(path)},
            )
        raw_text = path.read_text(encoding="utf-8-sig")
    else:
        raw_text = sys.stdin.read()
        if raw_text.startswith("\ufeff"):
            raw_text = raw_text.lstrip("\ufeff")

    stripped = raw_text.strip()
    if not stripped:
        raise CliError(
            "INVALID_INPUT_FORMAT",
            "import input is empty",
            exit_code=2,
        )

    requested_fmt = str(getattr(args, "input_format", "auto") or "auto").strip().lower()
    if requested_fmt == "auto":
        if file_path:
            suffix = Path(file_path).suffix.lower()
            if suffix == ".json":
                detected_fmt = "json"
            elif suffix == ".csv":
                detected_fmt = "csv"
            else:
                detected_fmt = "json" if stripped[0] in "[{" else "csv"
        else:
            detected_fmt = "json" if stripped[0] in "[{" else "csv"
    elif requested_fmt in {"json", "csv"}:
        detected_fmt = requested_fmt
    else:
        raise CliError(
            "INVALID_ARGUMENTS",
            f"unsupported --input-format {requested_fmt!r}; expected auto, json, or csv",
            exit_code=2,
        )

    if detected_fmt == "json":
        return _parse_import_json(stripped)
    return _parse_import_csv(raw_text)


def _parse_import_json(text: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(text, parse_float=Decimal)
    except json.JSONDecodeError as exc:
        raise CliError(
            "INVALID_INPUT_FORMAT",
            f"failed to parse JSON import input: {exc}",
            exit_code=2,
        ) from exc

    if isinstance(parsed, list):
        raw_items = parsed
    elif isinstance(parsed, dict) and isinstance(parsed.get("items"), list):
        raw_items = parsed["items"]
    else:
        raise CliError(
            "INVALID_INPUT_FORMAT",
            "JSON import input must be an array of holding objects or an object with an 'items' array",
            exit_code=2,
        )

    items: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_items):
        if not isinstance(raw, Mapping):
            raise CliError(
                "INVALID_INPUT_FORMAT",
                f"JSON import item #{idx} must be an object",
                exit_code=2,
                details={"index": idx},
            )
        item = dict(raw)
        if isinstance(item.get("avg_cost"), str) and not item["avg_cost"].strip():
            item["avg_cost"] = None
        if isinstance(item.get("contract_multiplier"), str) and not item["contract_multiplier"].strip():
            item["contract_multiplier"] = None
        if isinstance(item.get("asset_class"), str) and not item["asset_class"].strip():
            item["asset_class"] = None
        if isinstance(item.get("industry"), str) and not item["industry"].strip():
            item["industry"] = None
        items.append(item)
    return items


def _parse_import_csv(text: str) -> list[dict[str, Any]]:
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise CliError(
            "INVALID_INPUT_FORMAT",
            "CSV import input is missing a header row",
            exit_code=2,
        )
    header_map: dict[str, str] = {}
    cleaned_headers: list[str] = []
    for raw_name in reader.fieldnames:
        if raw_name is None:
            continue
        cleaned = raw_name.strip()
        if cleaned:
            header_map[raw_name] = cleaned
            cleaned_headers.append(cleaned)

    header_set = set(cleaned_headers)
    missing = sorted(_CSV_REQUIRED_COLUMNS - header_set)
    if missing:
        raise CliError(
            "INVALID_INPUT_FORMAT",
            f"CSV import input missing required column(s): {', '.join(missing)}",
            exit_code=2,
            details={"missing_columns": missing},
        )
    unknown = sorted(header_set - _CSV_ALLOWED_COLUMNS)
    if unknown:
        raise CliError(
            "INVALID_INPUT_FORMAT",
            f"CSV import input has unsupported column(s): {', '.join(unknown)}",
            exit_code=2,
            details={"unsupported_columns": unknown},
        )

    items: list[dict[str, Any]] = []
    for row_num, raw_row in enumerate(reader, start=2):
        if None in raw_row and raw_row[None]:
            raise CliError(
                "INVALID_INPUT_FORMAT",
                f"CSV row {row_num} has extra unmapped columns",
                exit_code=2,
                details={"row": row_num},
            )
        normalized_row = {
            header_map[k]: (v.strip() if isinstance(v, str) else "")
            for k, v in raw_row.items()
            if k in header_map
        }
        if not any(normalized_row.values()):
            continue

        raw_qty = normalized_row.get("quantity", "")
        qty_val: Any = parse_strict_decimal(raw_qty, field_name="quantity") if raw_qty else ""
        raw_avg = normalized_row.get("avg_cost", "")
        avg_val: Any = parse_strict_decimal(raw_avg, field_name="avg_cost") if raw_avg else None
        raw_mult = normalized_row.get("contract_multiplier", "")
        raw_class = normalized_row.get("asset_class", "")
        raw_ind = normalized_row.get("industry", "")
        raw_tag = normalized_row.get("tag", "")

        items.append({
            "asset_id": normalized_row.get("asset_id", ""),
            "asset_name": normalized_row.get("asset_name", ""),
            "asset_type": normalized_row.get("asset_type", ""),
            "quantity": qty_val,
            "currency": normalized_row.get("currency", ""),
            "avg_cost": avg_val,
            "contract_multiplier": raw_mult if raw_mult else None,
            "asset_class": raw_class if raw_class else None,
            "industry": raw_ind if raw_ind else None,
            "tag": _parse_csv_tags(raw_tag),
        })
    return items


# ========== Table / CSV Renderers ==========


def _render_holding_list_table(envelope: Mapping[str, Any]) -> str:
    holdings = (envelope.get("data") or {}).get("holdings") or []
    headers = (
        "ACCOUNT",
        "RECORD_ID",
        "VER",
        "BROKER",
        "ASSET_ID",
        "NAME",
        "TYPE",
        "QUANTITY",
        "AVG_COST",
        "CCY",
        "SOURCE",
        "EDITABLE",
    )
    rows = [
        [
            h["account_id"],
            h["record_id"],
            h["row_version"],
            h["broker"],
            h["item"]["asset_id"],
            h["item"]["asset_name"],
            h["item"]["asset_type"],
            h["item"]["quantity"],
            h["item"]["avg_cost"],
            h["item"]["currency"],
            h["source"],
            h["editable"],
        ]
        for h in holdings
    ]
    return render_table(
        headers,
        rows,
        right_align_columns=(2, 7, 8),
        empty_message="(no holdings matched)",
    )


def _render_holding_list_csv(envelope: Mapping[str, Any]) -> str:
    holdings = (envelope.get("data") or {}).get("holdings") or []
    headers = (
        "account_id",
        "record_id",
        "row_version",
        "broker",
        "asset_id",
        "asset_name",
        "asset_type",
        "quantity",
        "avg_cost",
        "contract_multiplier",
        "currency",
        "asset_class",
        "industry",
        "tag",
        "source",
        "editable",
        "readonly_reason",
        "observed_at",
    )
    rows = [
        [
            h["account_id"],
            h["record_id"],
            h["row_version"],
            h["broker"],
            h["item"]["asset_id"],
            h["item"]["asset_name"],
            h["item"]["asset_type"],
            h["item"]["quantity"],
            h["item"]["avg_cost"],
            h["item"]["contract_multiplier"],
            h["item"]["currency"],
            h["item"]["asset_class"],
            h["item"]["industry"],
            h["item"]["tag"],
            h["source"],
            h["editable"],
            h["readonly_reason"],
            h["observed_at"],
        ]
        for h in holdings
    ]
    return render_csv(headers, rows)


def _render_holding_single_table(envelope: Mapping[str, Any]) -> str:
    h = envelope.get("data") or {}
    item = h.get("item") or {}
    return render_key_values([
        ("account_id", h.get("account_id")),
        ("record_id", h.get("record_id")),
        ("row_version", h.get("row_version")),
        ("broker", h.get("broker")),
        ("asset_id", item.get("asset_id")),
        ("asset_name", item.get("asset_name")),
        ("asset_type", item.get("asset_type")),
        ("quantity", item.get("quantity")),
        ("avg_cost", item.get("avg_cost")),
        ("contract_multiplier", item.get("contract_multiplier")),
        ("currency", item.get("currency")),
        ("asset_class", item.get("asset_class")),
        ("industry", item.get("industry")),
        ("tag", item.get("tag")),
        ("snapshot_as_of", item.get("snapshot_as_of")),
        ("source", h.get("source")),
        ("editable", h.get("editable")),
        ("readonly_reason", h.get("readonly_reason")),
        ("observed_at", h.get("observed_at")),
    ])


def _render_holding_single_csv(envelope: Mapping[str, Any]) -> str:
    return _render_holding_list_csv({"data": {"holdings": [envelope.get("data") or {}]}})


def _render_mutation_table(envelope: Mapping[str, Any]) -> str:
    data = envelope.get("data") or {}
    pairs: list[tuple[str, Any]] = [
        ("action", data.get("action")),
        ("mode", data.get("mode")),
        ("applied", data.get("applied")),
        ("account_id", data.get("account_id")),
    ]
    if data.get("record_id") is not None:
        pairs.append(("record_id", data.get("record_id")))
    if data.get("write_seq") is not None:
        pairs.append(("write_seq", data.get("write_seq")))

    target = data.get("after") or data.get("holding")
    if isinstance(target, Mapping):
        for field in (
            "broker",
            "asset_id",
            "asset_name",
            "asset_type",
            "quantity",
            "avg_cost",
            "currency",
            "row_version",
            "snapshot_as_of",
        ):
            if field in target:
                pairs.append((field, target.get(field)))
    return render_key_values(pairs)


def _render_import_table(envelope: Mapping[str, Any]) -> str:
    data = envelope.get("data") or {}
    if data.get("dry_run"):
        diff = data.get("diff") or {}
        summary = render_key_values([
            ("mode", data.get("mode")),
            ("account_id", data.get("account_id")),
            ("broker", data.get("broker")),
            ("snapshot_as_of", data.get("snapshot_as_of")),
            ("operation_id", data.get("client_operation_id")),
            ("zero_missing_in_broker", data.get("zero_missing_in_broker")),
            ("preview_hash", data.get("preview_hash")),
            ("request_digest", data.get("request_digest")),
            ("broker_set_digest", data.get("broker_set_digest")),
            ("create_count", diff.get("create_count")),
            ("update_count", diff.get("update_count")),
            ("zero_count", diff.get("zero_count")),
            ("unchanged_count", diff.get("unchanged_count")),
        ])
        diff_rows: list[list[Any]] = []
        for item in diff.get("to_create") or []:
            diff_rows.append(["CREATE", item.get("asset_id"), item.get("asset_name"), "—", item.get("quantity"), item.get("currency")])
        for upd in diff.get("to_update") or []:
            before = upd.get("before") or {}
            target = upd.get("target") or {}
            diff_rows.append(["UPDATE", upd.get("asset_id"), target.get("asset_name"), before.get("quantity"), target.get("quantity"), target.get("currency")])
        for zero in diff.get("to_zero") or []:
            before = zero.get("before") or {}
            diff_rows.append(["ZERO", zero.get("asset_id"), before.get("asset_name"), before.get("quantity"), "0", before.get("currency")])
        if diff_rows:
            table = render_table(
                ("CHANGE", "ASSET_ID", "NAME", "BEFORE_QTY", "AFTER_QTY", "CCY"),
                diff_rows,
                right_align_columns=(3, 4),
            )
            return f"{summary}\n\n{table}"
        return summary

    counts = data.get("counts") or {}
    return render_key_values([
        ("mode", data.get("mode")),
        ("import_id", data.get("import_id")),
        ("account_id", data.get("account_id")),
        ("broker", data.get("broker")),
        ("snapshot_as_of", data.get("snapshot_as_of")),
        ("operation_id", data.get("client_operation_id")),
        ("idempotent_replay", data.get("idempotent_replay")),
        ("preview_hash", data.get("preview_hash")),
        ("request_digest", data.get("request_digest")),
        ("created", counts.get("created")),
        ("updated", counts.get("updated")),
        ("zeroed", counts.get("zeroed")),
        ("unchanged", counts.get("unchanged")),
        ("write_seq", data.get("write_seq")),
        ("committed_at", data.get("committed_at")),
    ])


def _render_import_status_table(envelope: Mapping[str, Any]) -> str:
    data = envelope.get("data") or {}
    counts = data.get("counts") or {}
    return render_key_values([
        ("status", data.get("status")),
        ("account_id", data.get("account_id")),
        ("operation_id", data.get("client_operation_id")),
        ("import_id", data.get("import_id")),
        ("broker", data.get("broker")),
        ("snapshot_as_of", data.get("snapshot_as_of")),
        ("zero_missing_in_broker", data.get("zero_missing_in_broker")),
        ("preview_hash", data.get("preview_hash")),
        ("request_digest", data.get("request_digest")),
        ("committed_at", data.get("committed_at")),
        ("write_seq", data.get("write_seq")),
        ("created", counts.get("created")),
        ("updated", counts.get("updated")),
        ("zeroed", counts.get("zeroed")),
        ("unchanged", counts.get("unchanged")),
    ])


# ========== Command Handlers ==========


def _cmd_holding_list(args: argparse.Namespace, service: Any) -> CommandResult:
    scope = resolve_read_account_scope(args, service)
    broker_filter = str(args.broker).strip() if args.broker is not None else None
    asset_type_filter: Optional[str] = None
    if args.asset_type is not None:
        cleaned_type = str(args.asset_type).strip().lower()
        if cleaned_type not in _ASSET_TYPE_VALUES:
            raise CliError(
                "INVALID_ARGUMENTS",
                f"invalid --asset-type {args.asset_type!r}; expected one of {', '.join(_ASSET_TYPE_VALUES)}",
                exit_code=2,
            )
        asset_type_filter = cleaned_type
    asset_id_filter = str(args.asset_id).strip() if args.asset_id is not None else None
    include_zero = bool(args.include_zero)

    manual_svc = service.manual_holding_service()
    entries: list[dict[str, Any]] = []
    for account_id in scope.accounts:
        res = manual_svc.list_account_holdings(account_id, include_zero=include_zero)
        for row in res.get("holdings") or []:
            if broker_filter is not None and str(row["broker"]).strip() != broker_filter:
                continue
            if asset_type_filter is not None and str(row["asset_type"]).strip().lower() != asset_type_filter:
                continue
            if asset_id_filter is not None:
                row_aid = str(row["asset_id"]).strip()
                norm_filter = normalize_holding_asset_id(asset_id_filter, row["asset_type"])
                if row_aid.upper() != asset_id_filter.upper() and row_aid.upper() != norm_filter.upper():
                    continue
            entries.append(_format_holding_entry(row))

    return CommandResult(
        data={
            "accounts": list(scope.accounts),
            "count": len(entries),
            "holdings": entries,
        },
        meta={
            "command": "mino holding list",
            "scope_mode": scope.mode,
            **({"group_id": scope.group_id} if scope.group_id else {}),
            "include_zero": include_zero,
        },
        table_renderer=_render_holding_list_table,
        csv_renderer=_render_holding_list_csv,
    )


def _cmd_holding_get(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    record_id = str(args.record_id or "").strip()
    if not record_id:
        raise CliError("INVALID_ARGUMENTS", "--record-id is required", exit_code=2)

    manual_svc = service.manual_holding_service()
    res = manual_svc.list_account_holdings(account_id, include_zero=True)
    for row in res.get("holdings") or []:
        if str(row["record_id"]) == record_id:
            return CommandResult(
                data=_format_holding_entry(row),
                meta={"command": "mino holding get", "account_id": account_id},
                table_renderer=_render_holding_single_table,
                csv_renderer=_render_holding_single_csv,
            )

    raise ManualHoldingError(
        f"holding not found in account {account_id!r}: {record_id!r}",
        code="HOLDING_NOT_FOUND",
        status_code=404,
        details={"account_id": account_id, "record_id": record_id},
    )


def _cmd_holding_create(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, confirm = _resolve_write_mode(args)
    quantity_dec = _parse_cli_decimal(args.quantity, field_name="quantity")
    avg_cost_dec = (
        _parse_cli_decimal(args.avg_cost, field_name="avg_cost", allow_empty_none=True)
        if args.avg_cost is not None
        else None
    )
    snapshot_as_of = (
        parse_iso_date(args.snapshot_as_of, flag_name="--snapshot-as-of").isoformat()
        if args.snapshot_as_of is not None
        else None
    )
    tags = _parse_cli_tags(args.tag)

    manual_svc = service.manual_holding_service()
    res = manual_svc.create_holding(
        account_id=account_id,
        broker=args.broker,
        asset_id=args.asset_id,
        asset_name=args.asset_name,
        asset_type=args.asset_type,
        quantity=quantity_dec,
        currency=args.currency,
        avg_cost=avg_cost_dec,
        contract_multiplier=args.contract_multiplier,
        asset_class=args.asset_class,
        industry=args.industry,
        tag=tags,
        snapshot_as_of=snapshot_as_of,
        dry_run=dry_run,
        confirm=confirm,
        actor=CLI_ACTOR,
        reason=args.reason,
    )
    data: dict[str, Any] = {
        "mode": "preview" if res["dry_run"] else "applied",
        "dry_run": bool(res["dry_run"]),
        "applied": bool(res["applied"]),
        "action": "create",
        "account_id": account_id,
        "holding": res["holding"],
        "normalized_asset_ids": res.get("normalized_asset_ids") or [],
    }
    if not res["dry_run"]:
        data["record_id"] = res["holding"]["record_id"]
        data["write_seq"] = int(res["write_seq"])

    return CommandResult(
        data=data,
        meta={"command": "mino holding create", "dry_run": bool(res["dry_run"])},
        table_renderer=_render_mutation_table,
    )


def _cmd_holding_update(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, confirm = _resolve_write_mode(args)
    record_id = str(args.record_id or "").strip()
    if not record_id:
        raise CliError("INVALID_ARGUMENTS", "--record-id is required", exit_code=2)

    kwargs: dict[str, Any] = {
        "expected_row_version": args.expected_row_version,
        "expected_account": account_id,
        "dry_run": dry_run,
        "confirm": confirm,
        "actor": CLI_ACTOR,
        "reason": args.reason,
    }
    has_update = False
    if args.quantity is not None:
        kwargs["quantity"] = _parse_cli_decimal(args.quantity, field_name="quantity")
        has_update = True
    if args.avg_cost is not None:
        kwargs["avg_cost"] = _parse_cli_decimal(
            args.avg_cost,
            field_name="avg_cost",
            allow_empty_none=True,
        )
        has_update = True
    if args.asset_name is not None:
        kwargs["asset_name"] = args.asset_name
        has_update = True
    if args.tag is not None:
        kwargs["tag"] = _parse_cli_tags(args.tag)
        has_update = True
    if args.snapshot_as_of is not None:
        kwargs["snapshot_as_of"] = (
            parse_iso_date(args.snapshot_as_of, flag_name="--snapshot-as-of").isoformat()
            if str(args.snapshot_as_of).strip()
            else None
        )
        has_update = True

    if not has_update:
        raise CliError(
            "INVALID_ARGUMENTS",
            "at least one updatable field is required (--quantity, --avg-cost, --asset-name, --tag, --snapshot-as-of)",
            exit_code=2,
        )

    manual_svc = service.manual_holding_service()
    res = manual_svc.update_holding(record_id, **kwargs)
    data: dict[str, Any] = {
        "mode": "preview" if res["dry_run"] else "applied",
        "dry_run": bool(res["dry_run"]),
        "applied": bool(res["applied"]),
        "action": "update",
        "account_id": account_id,
        "record_id": res["record_id"],
        "before": res["before"],
        "after": res["after"],
    }
    if "changes" in res:
        data["changes"] = res["changes"]
    if not res["dry_run"]:
        data["write_seq"] = int(res["write_seq"])

    return CommandResult(
        data=data,
        meta={"command": "mino holding update", "dry_run": bool(res["dry_run"])},
        table_renderer=_render_mutation_table,
    )


def _cmd_holding_delete(args: argparse.Namespace, service: Any) -> CommandResult:
    """Soft-zero a manual holding (quantity -> '0') preserving row history and row_version."""
    account_id = require_single_account(args)
    dry_run, confirm = _resolve_write_mode(args)
    record_id = str(args.record_id or "").strip()
    if not record_id:
        raise CliError("INVALID_ARGUMENTS", "--record-id is required", exit_code=2)

    manual_svc = service.manual_holding_service()
    res = manual_svc.update_holding(
        record_id,
        expected_row_version=args.expected_row_version,
        expected_account=account_id,
        quantity=Decimal("0"),
        dry_run=dry_run,
        confirm=confirm,
        actor=CLI_ACTOR,
        reason=args.reason or "mino_holding_delete_zero",
    )
    data: dict[str, Any] = {
        "mode": "preview" if res["dry_run"] else "applied",
        "dry_run": bool(res["dry_run"]),
        "applied": bool(res["applied"]),
        "action": "delete",
        "soft_zero": True,
        "account_id": account_id,
        "record_id": res["record_id"],
        "before": res["before"],
        "after": res["after"],
    }
    if not res["dry_run"]:
        data["write_seq"] = int(res["write_seq"])

    return CommandResult(
        data=data,
        meta={"command": "mino holding delete", "dry_run": bool(res["dry_run"])},
        table_renderer=_render_mutation_table,
    )


def _cmd_holding_import(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, confirm = _resolve_write_mode(args)
    snapshot_as_of = parse_iso_date(args.snapshot_as_of, flag_name="--snapshot-as-of").isoformat()
    operation_id = str(args.operation_id or "").strip()
    if not operation_id:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--operation-id is required for holding import",
            exit_code=2,
            details={"flag": "--operation-id"},
        )

    items = _load_import_items(args)
    manual_svc = service.manual_holding_service()
    res = manual_svc.batch_snapshot(
        account_id=account_id,
        broker=args.broker,
        items=items,
        snapshot_as_of=snapshot_as_of,
        zero_missing_in_broker=bool(args.zero_missing_in_broker),
        dry_run=dry_run,
        confirm=confirm,
        preview_hash=args.preview_hash,
        client_operation_id=operation_id,
        actor=CLI_ACTOR,
        reason=args.reason,
    )

    if res["dry_run"]:
        data: dict[str, Any] = {
            "mode": "preview",
            "dry_run": True,
            "applied": False,
            "account_id": res["account_id"],
            "broker": res["broker"],
            "snapshot_as_of": res["snapshot_as_of"],
            "client_operation_id": res.get("client_operation_id"),
            "zero_missing_in_broker": bool(res["zero_missing_in_broker"]),
            "preview_hash": res["preview_hash"],
            "request_digest": res["request_digest"],
            "broker_set_digest": res["broker_set_digest"],
            "normalized_asset_ids": res.get("normalized_asset_ids") or [],
            "already_committed": bool(res.get("already_committed", False)),
            "diff": res["diff"],
        }
        if "existing_snapshot_id" in res:
            data["existing_snapshot_id"] = res["existing_snapshot_id"]
        if "existing_preview_hash" in res:
            data["existing_preview_hash"] = res["existing_preview_hash"]
    else:
        data = {
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "import_id": res["snapshot_id"],
            "snapshot_id": res["snapshot_id"],
            "account_id": res["account_id"],
            "broker": res["broker"],
            "snapshot_as_of": res["snapshot_as_of"],
            "client_operation_id": res["client_operation_id"],
            "preview_hash": res["preview_hash"],
            "request_digest": res["request_digest"],
            "broker_set_digest": res["broker_set_digest"],
            "zero_missing_in_broker": bool(res["zero_missing_in_broker"]),
            "normalized_asset_ids": res.get("normalized_asset_ids") or [],
            "idempotent_replay": bool(res.get("idempotent_replay", False)),
            "counts": {
                "created": int(res["created_count"]),
                "updated": int(res["updated_count"]),
                "zeroed": int(res["zeroed_count"]),
                "unchanged": int(res["unchanged_count"]),
            },
            "created": res.get("created") or [],
            "updated": res.get("updated") or [],
            "zeroed": res.get("zeroed") or [],
            "committed_at": res.get("committed_at_utc"),
            "write_seq": int(res["write_seq"]),
        }

    return CommandResult(
        data=data,
        meta={"command": "mino holding import", "dry_run": bool(res["dry_run"])},
        table_renderer=_render_import_table,
    )


def _cmd_holding_import_status(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    operation_id = str(args.operation_id or "").strip()
    if not operation_id:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--operation-id is required",
            exit_code=2,
            details={"flag": "--operation-id"},
        )

    manual_svc = service.manual_holding_service()
    try:
        res = manual_svc.get_batch_snapshot_operation(
            account_id=account_id,
            client_operation_id=operation_id,
        )
    except ManualHoldingError as exc:
        if exc.code == "BATCH_SNAPSHOT_OPERATION_NOT_FOUND":
            raise CliError(
                "BATCH_SNAPSHOT_OPERATION_NOT_FOUND",
                f"batch snapshot operation not found: {operation_id}",
                exit_code=1,
                retryable=False,
                details={
                    "account_id": account_id,
                    "client_operation_id": operation_id,
                    "status": "not_found",
                    "hint": (
                        "Operation receipt was not found for this account. Do NOT switch to a new "
                        "operation-id and blindly re-import; verify current holdings or retry with "
                        "the original operation-id and preview-hash."
                    ),
                },
            ) from exc
        raise

    receipt = res.get("receipt") or {}
    data = {
        "status": "committed",
        "account_id": res["account_id"],
        "import_id": res["snapshot_id"],
        "snapshot_id": res["snapshot_id"],
        "client_operation_id": res["client_operation_id"],
        "request_digest": res["request_digest"],
        "preview_hash": res["preview_hash"],
        "broker": res["broker"],
        "snapshot_as_of": res["snapshot_as_of"],
        "zero_missing_in_broker": bool(res["zero_missing_in_broker"]),
        "committed_at": res["committed_at_utc"],
        "actor": res["actor"],
        "write_seq": int(res["write_seq"]),
        "counts": {
            "created": int(receipt.get("created_count", 0)),
            "updated": int(receipt.get("updated_count", 0)),
            "zeroed": int(receipt.get("zeroed_count", 0)),
            "unchanged": int(receipt.get("unchanged_count", 0)),
        },
        "normalized_asset_ids": receipt.get("normalized_asset_ids") or [],
    }
    return CommandResult(
        data=data,
        meta={"command": "mino holding import-status"},
        table_renderer=_render_import_status_table,
    )


# ========== Schema Definitions ==========


_HOLDING_ENTRY_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": [
        "account_id",
        "record_id",
        "row_version",
        "broker",
        "item",
        "source",
        "editable",
        "readonly_reason",
        "observed_at",
    ],
    "properties": {
        "account_id": {"type": "string"},
        "record_id": {"type": "string"},
        "row_version": {"type": "integer"},
        "broker": {"type": "string"},
        "item": {
            "type": "object",
            "required": ["asset_id", "asset_name", "asset_type", "quantity", "currency"],
            "properties": {
                "asset_id": {"type": "string"},
                "asset_name": {"type": "string"},
                "asset_type": {"type": "string", "enum": list(_ASSET_TYPE_VALUES)},
                "quantity": {"type": "string", "description": "Exact decimal string."},
                "currency": {"type": "string"},
                "avg_cost": {"type": ["string", "null"], "description": "Exact decimal string or null."},
                "contract_multiplier": {"type": ["integer", "null"]},
                "asset_class": {"type": ["string", "null"]},
                "industry": {"type": ["string", "null"]},
                "tag": {"type": "array", "items": {"type": "string"}},
                "snapshot_as_of": {"type": ["string", "null"]},
                "source_snapshot_id": {"type": ["string", "null"]},
            },
        },
        "source": {"type": "string"},
        "editable": {"type": "boolean"},
        "readonly_reason": {"type": ["string", "null"]},
        "observed_at": {"type": ["string", "null"]},
    },
}


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource(
        "holding",
        "Query, edit, and batch-import non-direct manual holdings.",
    )

    registry.register_command(
        CommandSchema(
            resource="holding",
            action="list",
            description="List holdings across one account, multiple accounts, a group, or all active accounts.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", description="Single account ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("accounts", ("--accounts",), "string", description="Comma-separated account IDs.", mutually_exclusive_group="account_scope"),
                ParameterSpec("group", ("--group",), "string", description="Account group ID.", mutually_exclusive_group="account_scope"),
                ParameterSpec("all", ("--all",), "boolean", default=False, description="Include all active accounts.", mutually_exclusive_group="account_scope"),
                ParameterSpec("broker", ("--broker",), "string", description="Filter by broker name."),
                ParameterSpec("asset_type", ("--asset-type",), "string", enum=_ASSET_TYPE_VALUES, description="Filter by asset type."),
                ParameterSpec("asset_id", ("--asset-id",), "string", description="Filter by asset ID."),
                ParameterSpec("include_zero", ("--include-zero",), "boolean", default=False, description="Include zero-quantity holdings."),
            ),
            response_schema={
                "type": "object",
                "required": ["accounts", "count", "holdings"],
                "properties": {
                    "accounts": {"type": "array", "items": {"type": "string"}},
                    "count": {"type": "integer"},
                    "holdings": {"type": "array", "items": _HOLDING_ENTRY_JSON_SCHEMA},
                },
            },
            examples=(
                "mino holding list --account demo --json",
                "mino holding list --group grp-core --broker 盈透 --format csv",
                "mino holding list --all --include-zero",
            ),
        )
    )

    registry.register_command(
        CommandSchema(
            resource="holding",
            action="get",
            description="Get a single holding record scoped strictly to an account.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Owning account ID."),
                ParameterSpec("record_id", ("--record-id",), "string", required=True, description="Holding record ID."),
            ),
            response_schema=_HOLDING_ENTRY_JSON_SCHEMA,
            examples=(
                "mino holding get --account demo --record-id hld_1234567890abcdef --json",
            ),
        )
    )

    registry.register_command(
        CommandSchema(
            resource="holding",
            action="create",
            description="Create a non-direct manual holding. Defaults to preview; pass --apply --confirm to commit.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Target account ID."),
                ParameterSpec("broker", ("--broker",), "string", required=True, description="Non-direct broker name."),
                ParameterSpec("asset_id", ("--asset-id",), "string", required=True, description="Asset symbol/code (normalized by asset_type)."),
                ParameterSpec("asset_name", ("--asset-name",), "string", required=True, description="Asset display name."),
                ParameterSpec("asset_type", ("--asset-type",), "string", required=True, enum=_ASSET_TYPE_VALUES, description="Asset type."),
                ParameterSpec("quantity", ("--quantity",), "decimal_string", required=True, description="Exact decimal quantity string."),
                ParameterSpec("currency", ("--currency",), "string", required=True, description="3-5 letter currency code (e.g. CNY, USD, HKD)."),
                ParameterSpec("avg_cost", ("--avg-cost",), "decimal_string", description="Exact decimal average cost string."),
                ParameterSpec("contract_multiplier", ("--contract-multiplier",), "integer", description="Positive integer multiplier (required for options)."),
                ParameterSpec("asset_class", ("--asset-class",), "string", enum=_ASSET_CLASS_VALUES, description="Optional asset class."),
                ParameterSpec("industry", ("--industry",), "string", enum=_INDUSTRY_VALUES, description="Optional industry."),
                ParameterSpec("tag", ("--tag",), "array", description="Optional tag(s); repeatable or comma-separated."),
                ParameterSpec("snapshot_as_of", ("--snapshot-as-of",), "date", description="Statement snapshot date (YYYY-MM-DD)."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Apply write (must be paired with --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={
                "type": "object",
                "required": ["mode", "dry_run", "applied", "action", "account_id", "holding", "normalized_asset_ids"],
                "properties": {
                    "mode": {"type": "string", "enum": ["preview", "applied"]},
                    "dry_run": {"type": "boolean"},
                    "applied": {"type": "boolean"},
                    "action": {"type": "string", "const": "create"},
                    "account_id": {"type": "string"},
                    "record_id": {"type": "string"},
                    "holding": {"type": "object"},
                    "normalized_asset_ids": {"type": "array", "items": {"type": "object"}},
                    "write_seq": {"type": "integer"},
                },
            },
            examples=(
                "mino holding create --account demo --broker 盈透 --asset-id AAPL --asset-name Apple --asset-type us_stock --quantity 10 --currency USD --avg-cost 185.5",
                "mino holding create --account demo --broker 盈透 --asset-id AAPL --asset-name Apple --asset-type us_stock --quantity 10 --currency USD --apply --confirm --json",
            ),
        )
    )

    registry.register_command(
        CommandSchema(
            resource="holding",
            action="update",
            description="Update a non-direct manual holding with optimistic row_version lock. Defaults to preview; pass --apply --confirm to commit.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Target account ID."),
                ParameterSpec("record_id", ("--record-id",), "string", required=True, description="Holding record ID."),
                ParameterSpec("expected_row_version", ("--expected-row-version",), "integer", required=True, description="Expected optimistic lock row_version (>= 1)."),
                ParameterSpec("quantity", ("--quantity",), "decimal_string", description="New exact decimal quantity string."),
                ParameterSpec("avg_cost", ("--avg-cost",), "decimal_string", description="New exact decimal average cost string (empty string clears)."),
                ParameterSpec("asset_name", ("--asset-name",), "string", description="New asset display name."),
                ParameterSpec("tag", ("--tag",), "array", description="Replacement tag(s); repeatable or comma-separated."),
                ParameterSpec("snapshot_as_of", ("--snapshot-as-of",), "date", description="New snapshot date (YYYY-MM-DD)."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Apply write (must be paired with --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={
                "type": "object",
                "required": ["mode", "dry_run", "applied", "action", "account_id", "record_id", "before", "after"],
                "properties": {
                    "mode": {"type": "string", "enum": ["preview", "applied"]},
                    "dry_run": {"type": "boolean"},
                    "applied": {"type": "boolean"},
                    "action": {"type": "string", "const": "update"},
                    "account_id": {"type": "string"},
                    "record_id": {"type": "string"},
                    "before": {"type": "object"},
                    "after": {"type": "object"},
                    "changes": {"type": "object"},
                    "write_seq": {"type": "integer"},
                },
            },
            examples=(
                "mino holding update --account demo --record-id hld_123 --expected-row-version 1 --quantity 25 --json",
                "mino holding update --account demo --record-id hld_123 --expected-row-version 1 --quantity 25 --apply --confirm --json",
            ),
        )
    )

    registry.register_command(
        CommandSchema(
            resource="holding",
            action="delete",
            description="Soft-zero a non-direct manual holding (sets quantity to '0' while preserving row history and row_version). Defaults to preview; pass --apply --confirm to commit.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Target account ID."),
                ParameterSpec("record_id", ("--record-id",), "string", required=True, description="Holding record ID."),
                ParameterSpec("expected_row_version", ("--expected-row-version",), "integer", required=True, description="Expected optimistic lock row_version (>= 1)."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Apply soft-zero write (must be paired with --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={
                "type": "object",
                "required": ["mode", "dry_run", "applied", "action", "soft_zero", "account_id", "record_id", "before", "after"],
                "properties": {
                    "mode": {"type": "string", "enum": ["preview", "applied"]},
                    "dry_run": {"type": "boolean"},
                    "applied": {"type": "boolean"},
                    "action": {"type": "string", "const": "delete"},
                    "soft_zero": {"type": "boolean", "const": True},
                    "account_id": {"type": "string"},
                    "record_id": {"type": "string"},
                    "before": {"type": "object"},
                    "after": {"type": "object"},
                    "write_seq": {"type": "integer"},
                },
            },
            examples=(
                "mino holding delete --account demo --record-id hld_123 --expected-row-version 2 --reason 'sold out'",
                "mino holding delete --account demo --record-id hld_123 --expected-row-version 2 --reason 'sold out' --apply --confirm --json",
            ),
        )
    )

    registry.register_command(
        CommandSchema(
            resource="holding",
            action="import",
            description="Import a broker statement snapshot atomically with two-step preview -> CAS preview_hash -> idempotent commit.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Target account ID."),
                ParameterSpec("broker", ("--broker",), "string", required=True, description="Non-direct broker name."),
                ParameterSpec("snapshot_as_of", ("--snapshot-as-of",), "date", required=True, description="Statement date (YYYY-MM-DD)."),
                ParameterSpec("operation_id", ("--operation-id",), "string", required=True, description="Idempotency key (client_operation_id, 1..128 URL-safe chars)."),
                ParameterSpec("file", ("--file",), "string", description="Path to JSON or CSV holding statement file.", mutually_exclusive_group="input_source"),
                ParameterSpec("stdin", ("--stdin",), "boolean", default=False, description="Read JSON or CSV holding statement from stdin.", mutually_exclusive_group="input_source"),
                ParameterSpec("input_format", ("--input-format",), "string", default="auto", enum=("auto", "json", "csv"), description="Override input parser format."),
                ParameterSpec("zero_missing_in_broker", ("--zero-missing-in-broker",), "boolean", default=False, description="Zero existing broker holdings absent from the statement (off by default)."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview diff and compute preview_hash without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Commit snapshot (requires --confirm and --preview-hash).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
                ParameterSpec("preview_hash", ("--preview-hash",), "string", description="CAS preview_hash returned by the preview step (required with --apply)."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
            ),
            response_schema={
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["preview", "applied"]},
                    "dry_run": {"type": "boolean"},
                    "applied": {"type": "boolean"},
                    "import_id": {"type": "string"},
                    "account_id": {"type": "string"},
                    "broker": {"type": "string"},
                    "snapshot_as_of": {"type": "string"},
                    "client_operation_id": {"type": "string"},
                    "preview_hash": {"type": "string"},
                    "request_digest": {"type": "string"},
                    "broker_set_digest": {"type": "string"},
                    "zero_missing_in_broker": {"type": "boolean"},
                    "normalized_asset_ids": {"type": "array", "items": {"type": "object"}},
                    "diff": {"type": "object"},
                    "idempotent_replay": {"type": "boolean"},
                    "counts": {"type": "object"},
                    "write_seq": {"type": "integer"},
                    "committed_at": {"type": "string"},
                },
            },
            examples=(
                "mino holding import --account demo --broker 盈透 --snapshot-as-of 2026-08-01 --operation-id op-20260801-01 --file statement.json --json",
                "mino holding import --account demo --broker 盈透 --snapshot-as-of 2026-08-01 --operation-id op-20260801-01 --file statement.csv --apply --confirm --preview-hash <HASH> --json",
            ),
        )
    )

    registry.register_command(
        CommandSchema(
            resource="holding",
            action="import-status",
            description="Look up a committed holding import receipt strictly by account and operation ID (read-only).",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Owning account ID."),
                ParameterSpec("operation_id", ("--operation-id",), "string", required=True, description="Original client_operation_id."),
            ),
            response_schema={
                "type": "object",
                "required": [
                    "status",
                    "account_id",
                    "import_id",
                    "client_operation_id",
                    "request_digest",
                    "preview_hash",
                    "broker",
                    "snapshot_as_of",
                    "committed_at",
                    "counts",
                    "write_seq",
                ],
                "properties": {
                    "status": {"type": "string", "const": "committed"},
                    "account_id": {"type": "string"},
                    "import_id": {"type": "string"},
                    "snapshot_id": {"type": "string"},
                    "client_operation_id": {"type": "string"},
                    "request_digest": {"type": "string"},
                    "preview_hash": {"type": "string"},
                    "broker": {"type": "string"},
                    "snapshot_as_of": {"type": "string"},
                    "zero_missing_in_broker": {"type": "boolean"},
                    "committed_at": {"type": "string"},
                    "actor": {"type": "string"},
                    "write_seq": {"type": "integer"},
                    "counts": {
                        "type": "object",
                        "properties": {
                            "created": {"type": "integer"},
                            "updated": {"type": "integer"},
                            "zeroed": {"type": "integer"},
                            "unchanged": {"type": "integer"},
                        },
                    },
                    "normalized_asset_ids": {"type": "array", "items": {"type": "object"}},
                },
            },
            examples=(
                "mino holding import-status --account demo --operation-id op-20260801-01 --json",
            ),
        )
    )


# ========== Parser Registration ==========


def _add_write_guard_args(parser: argparse.ArgumentParser, *, include_preview_hash: bool = False) -> None:
    guard = parser.add_argument_group("write safety (preview by default)")
    guard.add_argument(
        "--preview",
        action="store_true",
        default=False,
        help="Preview only without writing (default behavior).",
    )
    guard.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Execute write (must be combined with --confirm).",
    )
    guard.add_argument(
        "--confirm",
        action="store_true",
        default=False,
        help="Explicitly confirm write execution.",
    )
    if include_preview_hash:
        guard.add_argument(
            "--preview-hash",
            default=None,
            help="CAS preview_hash from the preview step (required with --apply).",
        )


def register_holding_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    """Register `mino holding` subcommands and self-describing schemas."""
    _register_schemas(registry)

    holding_parser = subparsers.add_parser(
        "holding",
        parents=[shared_parent],
        help="Manage non-direct manual holdings and statement imports.",
        description="Query, create, update, soft-zero, and batch-import holdings.",
    )
    action_sub = holding_parser.add_subparsers(
        dest="action",
        title="actions",
        metavar="<action>",
    )

    # 1. list
    p_list = action_sub.add_parser(
        "list",
        parents=[shared_parent],
        help="List holdings with optional scope and field filters.",
    )
    add_read_account_scope_args(p_list)
    p_list.add_argument("--broker", default=None, help="Filter by broker name.")
    p_list.add_argument("--asset-type", default=None, help="Filter by asset type.")
    p_list.add_argument("--asset-id", default=None, help="Filter by asset ID.")
    p_list.add_argument(
        "--include-zero",
        action="store_true",
        default=False,
        help="Include zero-quantity holdings.",
    )
    p_list.set_defaults(handler=_cmd_holding_list)

    # 2. get
    p_get = action_sub.add_parser(
        "get",
        parents=[shared_parent],
        help="Get one holding by account and record ID.",
    )
    add_write_account_arg(p_get, required=True)
    p_get.add_argument("--record-id", required=True, help="Holding record ID.")
    p_get.set_defaults(handler=_cmd_holding_get)

    # 3. create
    p_create = action_sub.add_parser(
        "create",
        parents=[shared_parent],
        help="Create a non-direct manual holding (preview by default).",
    )
    add_write_account_arg(p_create, required=True)
    p_create.add_argument("--broker", required=True, help="Broker name (non-Futu).")
    p_create.add_argument("--asset-id", required=True, help="Asset ID / ticker.")
    p_create.add_argument("--asset-name", required=True, help="Asset display name.")
    p_create.add_argument("--asset-type", required=True, help="Asset type.")
    p_create.add_argument("--quantity", required=True, help="Exact decimal quantity.")
    p_create.add_argument("--currency", required=True, help="Currency code (e.g. CNY, USD, HKD).")
    p_create.add_argument("--avg-cost", default=None, help="Exact decimal average cost.")
    p_create.add_argument("--contract-multiplier", type=int, default=None, help="Option contract multiplier.")
    p_create.add_argument("--asset-class", default=None, help="Asset class.")
    p_create.add_argument("--industry", default=None, help="Industry.")
    p_create.add_argument("--tag", action="append", default=None, help="Tag (repeatable or comma-separated).")
    p_create.add_argument("--snapshot-as-of", default=None, help="Snapshot date (YYYY-MM-DD).")
    p_create.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_create)
    p_create.set_defaults(handler=_cmd_holding_create)

    # 4. update
    p_update = action_sub.add_parser(
        "update",
        parents=[shared_parent],
        help="Update a non-direct manual holding with row_version lock (preview by default).",
    )
    add_write_account_arg(p_update, required=True)
    p_update.add_argument("--record-id", required=True, help="Holding record ID.")
    p_update.add_argument(
        "--expected-row-version",
        type=int,
        required=True,
        help="Expected optimistic lock row_version (>= 1).",
    )
    p_update.add_argument("--quantity", default=None, help="New exact decimal quantity.")
    p_update.add_argument("--avg-cost", default=None, help="New exact decimal average cost.")
    p_update.add_argument("--asset-name", default=None, help="New asset display name.")
    p_update.add_argument("--tag", action="append", default=None, help="Replacement tag(s).")
    p_update.add_argument("--snapshot-as-of", default=None, help="New snapshot date (YYYY-MM-DD).")
    p_update.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_update)
    p_update.set_defaults(handler=_cmd_holding_update)

    # 5. delete (soft-zero preserving history and row_version)
    p_delete = action_sub.add_parser(
        "delete",
        parents=[shared_parent],
        help="Soft-zero a non-direct manual holding while preserving row history (preview by default).",
    )
    add_write_account_arg(p_delete, required=True)
    p_delete.add_argument("--record-id", required=True, help="Holding record ID.")
    p_delete.add_argument(
        "--expected-row-version",
        type=int,
        required=True,
        help="Expected optimistic lock row_version (>= 1).",
    )
    p_delete.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_delete)
    p_delete.set_defaults(handler=_cmd_holding_delete)

    # 6. import
    p_import = action_sub.add_parser(
        "import",
        parents=[shared_parent],
        help="Batch-import a broker statement snapshot (preview -> confirm with preview-hash).",
    )
    add_write_account_arg(p_import, required=True)
    p_import.add_argument("--broker", required=True, help="Non-direct broker name.")
    p_import.add_argument("--snapshot-as-of", required=True, help="Statement snapshot date (YYYY-MM-DD).")
    p_import.add_argument(
        "--operation-id",
        required=True,
        help="Required idempotency key (client_operation_id).",
    )
    src_group = p_import.add_argument_group("input source (choose one)")
    src_group.add_argument("--file", default=None, help="Path to JSON or CSV statement file.")
    src_group.add_argument(
        "--stdin",
        action="store_true",
        default=False,
        help="Read JSON or CSV statement from stdin.",
    )
    p_import.add_argument(
        "--input-format",
        choices=("auto", "json", "csv"),
        default="auto",
        help="Input format (default: auto).",
    )
    p_import.add_argument(
        "--zero-missing-in-broker",
        action="store_true",
        default=False,
        help="Zero existing broker holdings missing from the statement (default: false).",
    )
    p_import.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_import, include_preview_hash=True)
    p_import.set_defaults(handler=_cmd_holding_import)

    # 7. import-status
    p_status = action_sub.add_parser(
        "import-status",
        parents=[shared_parent],
        help="Query committed holding import receipt by account and operation ID.",
    )
    add_write_account_arg(p_status, required=True)
    p_status.add_argument(
        "--operation-id",
        required=True,
        help="Idempotency key (client_operation_id) from holding import.",
    )
    p_status.set_defaults(handler=_cmd_holding_import_status)
