"""`mino account` resource commands (list, get, create, update, archive)."""
from __future__ import annotations

import argparse
from typing import Any, Mapping, Optional

from src import config
from src.app.account_group_service import (
    AccountGroupError,
    derive_account_sync_mode,
    validate_account_slug,
)

from ..formatting import render_csv, render_key_values, render_table
from ..runtime import CliError
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from ..scope import add_write_account_arg, require_single_account
from . import CommandResult


CLI_ACTOR = "mino_cli"
_VALID_SYNC_MODES = ("manual", "futu_opend", "hybrid")
_VALID_STATUSES = ("active", "archived")


def _derive_account_capabilities(
    account_row: Mapping[str, Any],
    *,
    storage_backend: str,
    futu_profiles: Mapping[str, Any],
) -> list[str]:
    """Derive concrete per-account capabilities honestly from backend, status, and config."""
    caps = [
        "holdings_read",
        "cash_read",
        "cash_flow_read",
        "valuation_read",
        "performance_read",
        "snapshot_read",
        "quality_read",
    ]
    is_sqlite = storage_backend == "sqlite"
    status = str(account_row.get("status") or "active")
    account_id = str(account_row.get("account_id") or "")
    nav_enabled = bool(account_row.get("nav_enabled", True))

    if not is_sqlite:
        return caps

    if status == "active":
        caps.extend([
            "account_write",
            "manual_holding_write",
            "cash_flow_write",
        ])
        if nav_enabled:
            caps.append("nav_record")
        if account_id in futu_profiles:
            caps.append("futu_sync")
    elif status == "archived":
        caps.append("account_reactivate")
    return caps


def _account_groups_for(service: Any, account_id: str) -> list[dict[str, Any]]:
    groups = service.storage.groups.list_groups(include_archived=True)
    return [
        {
            "group_id": str(g["group_id"]),
            "name": str(g["name"]),
            "archived": bool(g["archived"]),
        }
        for g in groups
        if account_id in (g.get("account_ids") or ())
    ]


def _shape_account(
    row: Mapping[str, Any],
    *,
    storage_backend: str,
    futu_profiles: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "account_id": str(row["account_id"]),
        "display_name": str(row["display_name"]),
        "base_currency": str(row["base_currency"]),
        "status": str(row["status"]),
        "sync_mode": str(row.get("sync_mode") or "manual"),
        "derived_sync_mode": str(row.get("derived_sync_mode") or row.get("sync_mode") or "manual"),
        "nav_enabled": bool(row.get("nav_enabled", True)),
        "start_year": row.get("start_year"),
        "notes": row.get("notes"),
        "online_sync_at_utc": row.get("online_sync_at_utc"),
        "manual_snapshot_at_utc": row.get("manual_snapshot_at_utc"),
        "latest_nav_date": row.get("latest_nav_date"),
        "holding_count": row.get("holding_count"),
        "brokers": list(row.get("brokers") or []),
        "capabilities": _derive_account_capabilities(
            row,
            storage_backend=storage_backend,
            futu_profiles=futu_profiles,
        ),
    }


def _resolve_write_mode(args: Any) -> tuple[bool, bool]:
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
    if not dry_run and not confirm:
        raise CliError(
            "CONFIRMATION_REQUIRED",
            "write execution with --apply requires explicit --confirm",
            exit_code=1,
        )
    return dry_run, confirm


def _validate_base_currency(raw: str) -> str:
    cleaned = str(raw or "").strip().upper()
    if not cleaned.isascii() or not cleaned.isalpha() or not 3 <= len(cleaned) <= 5:
        raise AccountGroupError(
            f"invalid base_currency: {raw!r}",
            code="INVALID_ACCOUNT_PAYLOAD",
            status_code=422,
            details={"field": "base_currency"},
        )
    return cleaned


def _validate_start_year(raw: Optional[int]) -> Optional[int]:
    if raw is None:
        return None
    if isinstance(raw, bool) or not (1990 <= int(raw) <= 2100):
        raise AccountGroupError(
            f"invalid start_year: {raw!r}; expected integer in 1990..2100",
            code="INVALID_ACCOUNT_PAYLOAD",
            status_code=422,
            details={"field": "start_year"},
        )
    return int(raw)


# ========== Renderers ==========


def _render_account_list_table(envelope: Mapping[str, Any]) -> str:
    accounts = (envelope.get("data") or {}).get("accounts") or []
    headers = ("ACCOUNT_ID", "NAME", "CCY", "STATUS", "SYNC_MODE", "NAV", "START_YEAR", "CAPABILITIES")
    rows = [
        [
            a["account_id"],
            a["display_name"],
            a["base_currency"],
            a["status"],
            a["sync_mode"],
            a["nav_enabled"],
            a["start_year"],
            ",".join(a["capabilities"]),
        ]
        for a in accounts
    ]
    return render_table(headers, rows, empty_message="(no accounts)")


def _render_account_list_csv(envelope: Mapping[str, Any]) -> str:
    accounts = (envelope.get("data") or {}).get("accounts") or []
    headers = (
        "account_id",
        "display_name",
        "base_currency",
        "status",
        "sync_mode",
        "nav_enabled",
        "start_year",
        "capabilities",
    )
    rows = [
        [
            a["account_id"],
            a["display_name"],
            a["base_currency"],
            a["status"],
            a["sync_mode"],
            a["nav_enabled"],
            a["start_year"],
            a["capabilities"],
        ]
        for a in accounts
    ]
    return render_csv(headers, rows)


def _render_account_detail_table(envelope: Mapping[str, Any]) -> str:
    data = envelope.get("data") or {}
    pairs = [
        ("account_id", data.get("account_id")),
        ("display_name", data.get("display_name")),
        ("base_currency", data.get("base_currency")),
        ("status", data.get("status")),
        ("sync_mode", data.get("sync_mode")),
        ("derived_sync_mode", data.get("derived_sync_mode")),
        ("nav_enabled", data.get("nav_enabled")),
        ("start_year", data.get("start_year")),
        ("notes", data.get("notes")),
        ("capabilities", data.get("capabilities")),
        ("groups", [g["group_id"] for g in data.get("groups") or []]),
    ]
    return render_key_values(pairs)


def _render_account_mutation_table(envelope: Mapping[str, Any]) -> str:
    data = envelope.get("data") or {}
    pairs: list[tuple[str, Any]] = [
        ("action", data.get("action")),
        ("mode", data.get("mode")),
        ("applied", data.get("applied")),
        ("account_id", data.get("account_id")),
    ]
    if data.get("changes"):
        pairs.append(("changes", ", ".join(f"{k}={v}" for k, v in data["changes"].items())))
    if data.get("affected_groups") is not None:
        pairs.append(("affected_groups", [g["group_id"] for g in data["affected_groups"]]))
    if data.get("blockers"):
        pairs.append(("blockers", data["blockers"]))
    schedule = data.get("schedule")
    if isinstance(schedule, Mapping):
        sched_action = schedule.get("action")
        if sched_action:
            pairs.append(("schedule_action", sched_action))
        inner_sched = schedule.get("schedule") if isinstance(schedule.get("schedule"), Mapping) else {}
        if inner_sched.get("host"):
            pairs.append(("schedule_host", inner_sched["host"]))
        if inner_sched.get("timezone"):
            pairs.append(("schedule_timezone", inner_sched["timezone"]))
        if inner_sched.get("next_run_at_bj"):
            pairs.append(("next_run_at_bj", inner_sched["next_run_at_bj"]))
        sched_err = schedule.get("error") or inner_sched.get("last_error")
        if sched_err:
            pairs.append(("schedule_error", sched_err))
        if schedule.get("scope_warning"):
            pairs.append(("schedule_warning", schedule["scope_warning"]))
        if schedule.get("scope_guidance"):
            pairs.append(("scope_guidance", schedule["scope_guidance"]))
        if schedule.get("manual_enable_hint"):
            pairs.append(("manual_enable_hint", schedule["manual_enable_hint"]))
    return render_key_values(pairs)


# ========== Handlers ==========


def _cmd_account_list(args: argparse.Namespace, service: Any) -> CommandResult:
    svc = service.account_group_service(price_fetcher=None)
    res = svc.list_accounts(include_archived=bool(args.include_archived))
    backend = str(getattr(service.storage, "backend_name", "sqlite"))
    futu_profiles = dict(config.get("futu.profiles", {}) or {})
    accounts = [
        _shape_account(row, storage_backend=backend, futu_profiles=futu_profiles)
        for row in res.get("accounts") or []
    ]
    return CommandResult(
        data={"count": len(accounts), "accounts": accounts},
        meta={"command": "mino account list", "include_archived": bool(args.include_archived)},
        table_renderer=_render_account_list_table,
        csv_renderer=_render_account_list_csv,
    )


def _cmd_account_get(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    svc = service.account_group_service(price_fetcher=None)
    res = svc.get_account(account_id)
    backend = str(getattr(service.storage, "backend_name", "sqlite"))
    futu_profiles = dict(config.get("futu.profiles", {}) or {})
    shaped = _shape_account(res["account"], storage_backend=backend, futu_profiles=futu_profiles)
    shaped["groups"] = _account_groups_for(service, account_id)
    return CommandResult(
        data=shaped,
        meta={"command": "mino account get", "account_id": account_id},
        table_renderer=_render_account_detail_table,
    )


def _cmd_account_create(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, _confirm = _resolve_write_mode(args)
    svc = service.account_group_service(price_fetcher=None)
    svc._require_sqlite_storage()

    slug = validate_account_slug(account_id)
    display_name = str(args.display_name or "").strip()
    if not display_name:
        raise AccountGroupError(
            "display_name must be non-empty",
            code="INVALID_ACCOUNT_PAYLOAD",
            status_code=422,
            details={"field": "display_name"},
        )
    base_currency = _validate_base_currency(args.base_currency)
    sync_mode = str(args.sync_mode or "manual").strip()
    if sync_mode not in _VALID_SYNC_MODES:
        raise AccountGroupError(
            f"invalid sync_mode: {sync_mode!r}",
            code="INVALID_ACCOUNT_PAYLOAD",
            status_code=422,
            details={"field": "sync_mode"},
        )
    start_year = _validate_start_year(args.start_year)
    nav_enabled = bool(args.nav_enabled)
    notes = str(args.notes).strip() if args.notes is not None and str(args.notes).strip() else None

    existing = service.storage.accounts.get_account(slug)
    if existing is not None:
        raise AccountGroupError(
            f"account already exists: {slug}",
            code="ACCOUNT_ALREADY_EXISTS",
            status_code=409,
            details={"account_id": slug},
        )

    backend = str(getattr(service.storage, "backend_name", "sqlite"))
    futu_profiles = dict(config.get("futu.profiles", {}) or {})
    derived_mode = derive_account_sync_mode(
        slug,
        futu_profiles=futu_profiles,
        evidence_store=svc.evidence_store,
    )

    if dry_run:
        planned = {
            "account_id": slug,
            "display_name": display_name,
            "base_currency": base_currency,
            "status": "active",
            "sync_mode": sync_mode,
            "derived_sync_mode": derived_mode,
            "nav_enabled": nav_enabled,
            "start_year": start_year,
            "notes": notes,
            "capabilities": _derive_account_capabilities(
                {"account_id": slug, "status": "active", "nav_enabled": nav_enabled},
                storage_backend=backend,
                futu_profiles=futu_profiles,
            ),
        }
        return CommandResult(
            data={
                "action": "create",
                "mode": "preview",
                "dry_run": True,
                "applied": False,
                "account_id": slug,
                "before": None,
                "after": planned,
                "changes": {
                    "display_name": display_name,
                    "base_currency": base_currency,
                    "sync_mode": sync_mode,
                    "nav_enabled": nav_enabled,
                    "start_year": start_year,
                    "notes": notes,
                },
                "blockers": [],
            },
            meta={"command": "mino account create", "dry_run": True},
            table_renderer=_render_account_mutation_table,
        )

    res = svc.create_account(
        account_id=slug,
        display_name=display_name,
        base_currency=base_currency,
        sync_mode=sync_mode,
        nav_enabled=nav_enabled,
        start_year=start_year,
        notes=notes,
        actor=CLI_ACTOR,
        reason=args.reason,
        include_schedule_receipt=True,
    )
    created = _shape_account(res["account"], storage_backend=backend, futu_profiles=futu_profiles)
    result_data = {
        "action": "create",
        "mode": "applied",
        "dry_run": False,
        "applied": True,
        "account_id": slug,
        "before": None,
        "after": created,
        "blockers": [],
    }
    if res.get("schedule") is not None:
        result_data["schedule"] = res["schedule"]
    return CommandResult(
        data=result_data,
        meta={"command": "mino account create", "dry_run": False},
        table_renderer=_render_account_mutation_table,
    )


def _cmd_account_update(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, _confirm = _resolve_write_mode(args)
    svc = service.account_group_service(price_fetcher=None)
    before_raw = svc.get_account(account_id)["account"]

    changes: dict[str, Any] = {}
    kwargs: dict[str, Any] = {}
    if args.display_name is not None:
        text = str(args.display_name).strip()
        if not text:
            raise AccountGroupError(
                "display_name must be non-empty",
                code="INVALID_ACCOUNT_PAYLOAD",
                status_code=422,
                details={"field": "display_name"},
            )
        changes["display_name"] = text
        kwargs["display_name"] = text
    if args.nav_enabled is not None:
        changes["nav_enabled"] = bool(args.nav_enabled)
        kwargs["nav_enabled"] = bool(args.nav_enabled)
    if args.start_year is not None:
        sy = _validate_start_year(args.start_year)
        changes["start_year"] = sy
        kwargs["start_year"] = sy
    if args.status is not None:
        st = str(args.status).strip().lower()
        if st not in _VALID_STATUSES:
            raise AccountGroupError(
                f"invalid status: {args.status!r}",
                code="INVALID_ACCOUNT_PAYLOAD",
                status_code=422,
                details={"field": "status"},
            )
        changes["status"] = st
        kwargs["status"] = st
    if args.notes is not None:
        note_val = str(args.notes).strip() or None
        changes["notes"] = note_val
        kwargs["notes"] = note_val

    if not changes:
        raise CliError(
            "INVALID_ARGUMENTS",
            "at least one updatable field is required (--display-name, --nav-enabled/--no-nav-enabled, --start-year, --status, --notes)",
            exit_code=2,
        )

    backend = str(getattr(service.storage, "backend_name", "sqlite"))
    futu_profiles = dict(config.get("futu.profiles", {}) or {})
    before_shaped = _shape_account(before_raw, storage_backend=backend, futu_profiles=futu_profiles)
    affected_groups = _account_groups_for(service, account_id)

    if dry_run:
        merged_raw = {**before_raw, **changes}
        after_shaped = _shape_account(merged_raw, storage_backend=backend, futu_profiles=futu_profiles)
        return CommandResult(
            data={
                "action": "update",
                "mode": "preview",
                "dry_run": True,
                "applied": False,
                "account_id": account_id,
                "before": before_shaped,
                "after": after_shaped,
                "changes": changes,
                "affected_groups": affected_groups,
                "blockers": [],
            },
            meta={"command": "mino account update", "dry_run": True},
            table_renderer=_render_account_mutation_table,
        )

    res = svc.update_account(
        account_id,
        confirm=True,
        actor=CLI_ACTOR,
        reason=args.reason,
        **kwargs,
    )
    after_shaped = _shape_account(res["account"], storage_backend=backend, futu_profiles=futu_profiles)
    return CommandResult(
        data={
            "action": "update",
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "account_id": account_id,
            "before": before_shaped,
            "after": after_shaped,
            "changes": changes,
            "affected_groups": affected_groups,
            "blockers": [],
        },
        meta={"command": "mino account update", "dry_run": False},
        table_renderer=_render_account_mutation_table,
    )


def _cmd_account_archive(args: argparse.Namespace, service: Any) -> CommandResult:
    account_id = require_single_account(args)
    dry_run, _confirm = _resolve_write_mode(args)
    svc = service.account_group_service(price_fetcher=None)
    before_raw = svc.get_account(account_id)["account"]
    backend = str(getattr(service.storage, "backend_name", "sqlite"))
    futu_profiles = dict(config.get("futu.profiles", {}) or {})
    before_shaped = _shape_account(before_raw, storage_backend=backend, futu_profiles=futu_profiles)
    affected_groups = _account_groups_for(service, account_id)

    if dry_run:
        merged_raw = {**before_raw, "status": "archived"}
        after_shaped = _shape_account(merged_raw, storage_backend=backend, futu_profiles=futu_profiles)
        return CommandResult(
            data={
                "action": "archive",
                "mode": "preview",
                "dry_run": True,
                "applied": False,
                "account_id": account_id,
                "before": before_shaped,
                "after": after_shaped,
                "changes": {"status": "archived"},
                "affected_groups": affected_groups,
                "preserves_history": True,
                "blockers": [],
            },
            meta={"command": "mino account archive", "dry_run": True},
            table_renderer=_render_account_mutation_table,
        )

    res = svc.update_account(
        account_id,
        status="archived",
        confirm=True,
        actor=CLI_ACTOR,
        reason=args.reason or "mino_account_archive",
    )
    after_shaped = _shape_account(res["account"], storage_backend=backend, futu_profiles=futu_profiles)
    return CommandResult(
        data={
            "action": "archive",
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "account_id": account_id,
            "before": before_shaped,
            "after": after_shaped,
            "changes": {"status": "archived"},
            "affected_groups": affected_groups,
            "preserves_history": True,
            "blockers": [],
        },
        meta={"command": "mino account archive", "dry_run": False},
        table_renderer=_render_account_mutation_table,
    )


# ========== Schemas & Registration ==========


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource("account", "List, inspect, create, update, and archive accounts.")
    registry.register_command(
        CommandSchema(
            resource="account",
            action="list",
            description="List accounts with derived sync_mode and honest capabilities.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("include_archived", ("--include-archived",), "boolean", default=False, description="Include archived accounts."),
            ),
            response_schema={"type": "object", "required": ["count", "accounts"]},
            examples=("mino account list --json", "mino account list --include-archived"),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="account",
            action="get",
            description="Get one account's metadata, capabilities, and group memberships.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
            ),
            response_schema={"type": "object", "required": ["account_id", "display_name", "base_currency", "status", "capabilities", "groups"]},
            examples=("mino account get --account demo --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="account",
            action="create",
            description="Create a new account (never accepts broker credentials). Preview by default; pass --apply --confirm to commit.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Canonical lowercase account slug."),
                ParameterSpec("display_name", ("--display-name",), "string", required=True, description="Display name."),
                ParameterSpec("base_currency", ("--base-currency",), "string", default="CNY", description="Account base currency (immutable after creation)."),
                ParameterSpec("sync_mode", ("--sync-mode",), "string", default="manual", enum=_VALID_SYNC_MODES, description="Initial sync mode."),
                ParameterSpec("nav_enabled", ("--nav-enabled", "--no-nav-enabled"), "boolean", default=True, description="Include in scheduled NAV recording."),
                ParameterSpec("start_year", ("--start-year",), "integer", description="Start year for return tracking (1990..2100)."),
                ParameterSpec("notes", ("--notes",), "string", description="Optional account notes."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute write (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["action", "mode", "dry_run", "applied", "account_id", "after", "blockers"]},
            examples=(
                "mino account create --account demo --display-name Demo --json",
                "mino account create --account demo --display-name Demo --apply --confirm --json",
            ),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="account",
            action="update",
            description="Update account metadata (forbids changing historical base_currency or physical deletion). Preview by default.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Account ID."),
                ParameterSpec("display_name", ("--display-name",), "string", description="Updated display name."),
                ParameterSpec("nav_enabled", ("--nav-enabled", "--no-nav-enabled"), "boolean", description="Enable or disable scheduled NAV."),
                ParameterSpec("start_year", ("--start-year",), "integer", description="Updated start year."),
                ParameterSpec("status", ("--status",), "string", enum=_VALID_STATUSES, description="Account status (active or archived)."),
                ParameterSpec("notes", ("--notes",), "string", description="Updated notes."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute write (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["action", "mode", "account_id", "before", "after", "affected_groups"]},
            examples=("mino account update --account demo --display-name 'Demo Core' --apply --confirm --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="account",
            action="archive",
            description="Archive an account while preserving all historical holdings, cash flows, and NAV records. Preview by default.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("account", ("--account",), "string", required=True, description="Account ID to archive."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute archive (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["action", "mode", "account_id", "before", "after", "affected_groups", "preserves_history"]},
            examples=("mino account archive --account demo --reason 'closed' --apply --confirm --json",),
        )
    )


def _add_write_guard_args(parser: argparse.ArgumentParser) -> None:
    guard = parser.add_argument_group("write safety (preview by default)")
    guard.add_argument("--preview", action="store_true", default=False, help="Preview only without writing (default).")
    guard.add_argument("--apply", action="store_true", default=False, help="Execute write (requires --confirm).")
    guard.add_argument("--confirm", action="store_true", default=False, help="Explicit confirmation for --apply.")


def register_account_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "account",
        parents=[shared_parent],
        help="Manage portfolio accounts.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    p_list = sub.add_parser("list", parents=[shared_parent], help="List accounts.")
    p_list.add_argument("--include-archived", action="store_true", default=False, help="Include archived accounts.")
    p_list.set_defaults(handler=_cmd_account_list)

    p_get = sub.add_parser("get", parents=[shared_parent], help="Inspect one account.")
    add_write_account_arg(p_get, required=True)
    p_get.set_defaults(handler=_cmd_account_get)

    p_create = sub.add_parser("create", parents=[shared_parent], help="Create a new account (preview by default).")
    add_write_account_arg(p_create, required=True)
    p_create.add_argument("--display-name", required=True, help="Account display name.")
    p_create.add_argument("--base-currency", default="CNY", help="Base currency (default: CNY).")
    p_create.add_argument("--sync-mode", default="manual", choices=_VALID_SYNC_MODES, help="Sync mode (default: manual).")
    p_create.add_argument(
        "--nav-enabled",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Enable or disable scheduled NAV recording (default: enabled).",
    )
    p_create.add_argument("--start-year", type=int, default=None, help="Start year (1990..2100).")
    p_create.add_argument("--notes", default=None, help="Optional notes.")
    p_create.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_create)
    p_create.set_defaults(handler=_cmd_account_create)

    p_update = sub.add_parser("update", parents=[shared_parent], help="Update account metadata (preview by default).")
    add_write_account_arg(p_update, required=True)
    p_update.add_argument("--display-name", default=None, help="Updated display name.")
    p_update.add_argument(
        "--nav-enabled",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable or disable scheduled NAV recording.",
    )
    p_update.add_argument("--start-year", type=int, default=None, help="Updated start year.")
    p_update.add_argument("--status", default=None, choices=_VALID_STATUSES, help="Account status.")
    p_update.add_argument("--notes", default=None, help="Updated notes.")
    p_update.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_update)
    p_update.set_defaults(handler=_cmd_account_update)

    p_archive = sub.add_parser("archive", parents=[shared_parent], help="Archive an account while keeping history (preview by default).")
    add_write_account_arg(p_archive, required=True)
    p_archive.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_archive)
    p_archive.set_defaults(handler=_cmd_account_archive)
