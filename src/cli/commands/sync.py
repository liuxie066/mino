"""`mino sync` resource commands (durable Futu sync admission and read-only status)."""
from __future__ import annotations

import argparse
from typing import Any, Mapping

from src import config
from src.app.operation_state_store import OperationStateStore
from src.domain.broker_policy import CANONICAL_FUTU_BROKER, normalize_broker_identity

from ..envelope import utc_timestamp_iso
from ..formatting import render_key_values
from ..runtime import CliError
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import add_write_account_arg, require_single_account
from . import CommandResult


_SUPPORTED_FUTU_ASSETS: tuple[str, ...] = ("stock", "option", "cash", "mmf", "pending")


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


def _map_refresh_status(row: Mapping[str, Any]) -> str:
    raw_state = str(row.get("state") or "").strip().lower()
    result = row.get("result")
    if raw_state == "pending":
        return "queued"
    if raw_state == "running":
        return "running"
    if raw_state == "completed":
        if isinstance(result, Mapping):
            return "succeeded" if result.get("success") is True else "failed"
        return "unknown"
    return "unknown"


def _cmd_sync_run(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, confirm = _resolve_write_mode(args)
    request_id = str(args.request_id or "").strip()
    if not request_id:
        raise CliError("INVALID_ARGUMENTS", "--request-id is required", exit_code=2)

    # Validate account exists and is active
    acc_row = service.account_group_service(price_fetcher=None).get_account(account_id)["account"]
    if acc_row.get("status") != "active":
        raise CliError(
            "ACCOUNT_ARCHIVED",
            f"archived account cannot run broker sync: {account_id}",
            exit_code=1,
            details={"account_id": account_id},
        )

    # Only configured direct brokers (currently Futu) are allowed
    broker_ident = normalize_broker_identity(args.broker)
    if broker_ident.scope != "futu":
        raise CliError(
            "UNSUPPORTED_SYNC_BROKER",
            f"broker {args.broker!r} does not support direct online sync; use `mino holding import` for non-direct brokers",
            exit_code=1,
            details={"broker": args.broker, "supported_brokers": [CANONICAL_FUTU_BROKER]},
        )

    if bool(args.allow_empty_stock_snapshot):
        raise CliError(
            "EMPTY_SNAPSHOT_OVERWRITE_FORBIDDEN",
            "--allow-empty-stock-snapshot is forbidden on durable sync admission to prevent accidental empty-snapshot overwrite",
            exit_code=1,
            details={"account_id": account_id, "request_id": request_id},
        )

    blockers: list[dict[str, Any]] = []
    profile_ok = True
    try:
        config.get_futu_profile(account_id)
    except (ValueError, TypeError) as exc:
        profile_ok = False
        blockers.append({
            "code": "FUTU_PROFILE_NOT_CONFIGURED",
            "message": str(exc),
        })

    if not profile_ok:
        raise CliError(
            "FUTU_PROFILE_NOT_CONFIGURED",
            blockers[0]["message"],
            exit_code=1,
            details={"account_id": account_id, "broker": CANONICAL_FUTU_BROKER},
        )

    if dry_run:
        return CommandResult(
            data={
                "mode": "preview",
                "dry_run": True,
                "applied": False,
                "account_id": account_id,
                "broker": CANONICAL_FUTU_BROKER,
                "request_id": request_id,
                "status": "preview",
                "accepted_at": None,
                "allow_empty_stock_snapshot": False,
                "supported_assets": list(_SUPPORTED_FUTU_ASSETS),
                "blockers": blockers,
            },
            meta={"command": "mino sync run", "account_id": account_id, "dry_run": True},
            table_renderer=lambda env: render_key_values(list((env.get("data") or {}).items())),
        )

    if not confirm:
        raise CliError(
            "CONFIRMATION_REQUIRED",
            "sync execution with --apply requires explicit --confirm",
            exit_code=1,
            details={"account_id": account_id, "request_id": request_id},
        )

    res = service.accept_futu_holdings_refresh(source="manual_cli", account=account_id, request_id=request_id)
    if res.get("success") is not True:
        code = str(res.get("error_code") or "SYNC_ADMISSION_FAILED")
        raise CliError(
            code,
            str(res.get("error") or "failed to admit durable Futu refresh"),
            exit_code=1,
            status="unavailable" if code == "PM_SERVICE_UNAVAILABLE" else "error",
            retryable=code == "PM_SERVICE_UNAVAILABLE",
            details={"account_id": account_id, "request_id": request_id},
        )

    return CommandResult(
        data={
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "account_id": account_id,
            "broker": CANONICAL_FUTU_BROKER,
            "request_id": request_id,
            "status": str(res.get("status") or "accepted"),
            "accepted_at": utc_timestamp_iso(),
            "allow_empty_stock_snapshot": False,
            "supported_assets": list(_SUPPORTED_FUTU_ASSETS),
            "blockers": [],
        },
        meta={"command": "mino sync run", "account_id": account_id, "dry_run": False},
        table_renderer=lambda env: render_key_values(list((env.get("data") or {}).items())),
    )


def _cmd_sync_status(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    request_id = str(args.request_id or "").strip()
    if not request_id:
        raise CliError("INVALID_ARGUMENTS", "--request-id is required", exit_code=2)

    # Strictly read-only: NEVER create mino_operation_state.sqlite3 if absent!
    db_path = OperationStateStore.resolve_db_path_read_only()
    OperationStateStore.assert_no_unmigrated_legacy_db(db_path)
    if not db_path.exists():
        raise CliError(
            "SYNC_REQUEST_NOT_FOUND",
            f"sync request not found: {request_id}",
            exit_code=1,
            details={
                "account_id": account_id,
                "request_id": request_id,
                "operation_store_initialized": False,
            },
        )

    store = OperationStateStore(db_path=db_path, read_only=True)
    try:
        row = store.get_futu_refresh(account=account_id, request_id=request_id)
    except Exception as exc:
        raise CliError(
            "SYNC_STATUS_UNAVAILABLE",
            f"unable to read sync status for {request_id}: {exc}",
            exit_code=1,
            status="unavailable",
        ) from exc

    if row is None:
        raise CliError(
            "SYNC_REQUEST_NOT_FOUND",
            f"sync request not found for account {account_id!r}: {request_id!r}",
            exit_code=1,
            details={"account_id": account_id, "request_id": request_id},
        )

    status = _map_refresh_status(row)
    result = row.get("result") if isinstance(row.get("result"), Mapping) else {}
    errors: list[str] = []
    if row.get("last_error"):
        errors.append(str(row["last_error"]))
    if isinstance(result, Mapping) and result.get("error"):
        err_msg = str(result["error"])
        if err_msg not in errors:
            errors.append(err_msg)

    changed_counts = None
    if isinstance(result, Mapping):
        counts_candidate = {
            k: result.get(k)
            for k in ("created", "updated", "zeroed", "unchanged", "created_count", "updated_count", "zeroed_count")
            if k in result and isinstance(result.get(k), int)
        }
        if counts_candidate:
            changed_counts = counts_candidate

    verified = bool(
        status == "succeeded"
        and (
            result.get("verified") is True
            or (result.get("cash_write") or {}).get("status") == "verified"
            or result.get("success") is True
        )
    )

    return CommandResult(
        data={
            "account_id": account_id,
            "request_id": request_id,
            "status": status,
            "attempt_count": int(row.get("attempt_count") or 0),
            "started_at": row.get("created_at"),
            "finished_at": row.get("updated_at") if status in {"succeeded", "failed"} else None,
            "observed_at": row.get("updated_at"),
            "changed_counts": changed_counts,
            "verified": verified,
            "errors": errors,
        },
        meta={"command": "mino sync status", "account_id": account_id},
        table_renderer=lambda env: render_key_values(list((env.get("data") or {}).items())),
    )


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource("sync", "Direct broker sync admission (Futu only) and read-only sync request status.")
    registry.register_command(
        CommandSchema(
            resource="sync",
            action="run",
            description="Preview or admit a durable direct-broker sync request (currently Futu only). Preview by default; pass --apply --confirm to admit.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Target account ID with configured Futu profile."),
                ParameterSpec("broker", ("--broker",), "string", required=True, description="Direct broker name (Futu / 富途)."),
                ParameterSpec("request_id", ("--request-id",), "string", required=True, description="Idempotent sync request ID."),
                ParameterSpec("allow_empty_stock_snapshot", ("--allow-empty-stock-snapshot",), "boolean", default=False, description="Disallowed on durable admission (defaults false)."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without admitting (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Admit durable sync request (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["request_id", "status", "accepted_at", "supported_assets", "blockers"]},
            examples=(
                "mino sync run --account demo --broker 富途 --request-id sync-20260801-01 --json",
                "mino sync run --account demo --broker 富途 --request-id sync-20260801-01 --apply --confirm --json",
            ),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="sync",
            action="status",
            description="Read-only lookup of a durable direct-broker sync request by account and request ID (never creates DB files).",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Owning account ID."),
                ParameterSpec("request_id", ("--request-id",), "string", required=True, description="Sync request ID."),
            ),
            response_schema={"type": "object", "required": ["account_id", "request_id", "status", "started_at", "finished_at", "observed_at", "changed_counts", "verified", "errors"]},
            examples=("mino sync status --account demo --request-id sync-20260801-01 --json",),
        )
    )


def register_sync_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "sync",
        parents=[shared_parent],
        help="Direct broker sync admission and status.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    p_run = sub.add_parser("run", parents=[shared_parent], help="Preview or admit direct broker sync (preview by default).")
    add_write_account_arg(p_run, required=True)
    p_run.add_argument("--broker", required=True, help="Direct broker name (e.g. 富途).")
    p_run.add_argument("--request-id", required=True, help="Idempotent sync request ID.")
    p_run.add_argument(
        "--allow-empty-stock-snapshot",
        action="store_true",
        default=False,
        help="Forbidden on durable admission (kept for explicit guard rejection).",
    )
    guard = p_run.add_argument_group("write safety (preview by default)")
    guard.add_argument("--preview", action="store_true", default=False, help="Preview only (default).")
    guard.add_argument("--apply", action="store_true", default=False, help="Admit sync request (requires --confirm).")
    guard.add_argument("--confirm", action="store_true", default=False, help="Explicit confirmation for --apply.")
    p_run.set_defaults(handler=_cmd_sync_run)

    p_st = sub.add_parser("status", parents=[shared_parent], help="Query durable sync request status (read-only).")
    add_write_account_arg(p_st, required=True)
    p_st.add_argument("--request-id", required=True, help="Sync request ID.")
    p_st.set_defaults(handler=_cmd_sync_status, needs_service=False)
