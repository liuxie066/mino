"""`mino group` resource commands (list, get, create, update, delete)."""
from __future__ import annotations

import argparse
from typing import Any, Mapping

from src.app.account_group_service import AccountGroupError

from ..formatting import render_csv, render_key_values, render_table
from ..runtime import CliError
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from . import CommandResult


CLI_ACTOR = "mino_cli"


def _parse_accounts_csv(raw: str) -> list[str]:
    parts = [item.strip() for item in str(raw or "").split(",") if item.strip()]
    deduped = list(dict.fromkeys(parts))
    if not deduped:
        raise CliError(
            "INVALID_ARGUMENTS",
            "--accounts must contain at least one account ID",
            exit_code=2,
        )
    return deduped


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


def _shape_group(group: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "group_id": str(group["group_id"]),
        "name": str(group["name"]),
        "account_ids": [str(a) for a in group.get("account_ids") or ()],
        "archived": bool(group.get("archived", False)),
        "description": group.get("description"),
    }


def _render_group_list_table(envelope: Mapping[str, Any]) -> str:
    groups = (envelope.get("data") or {}).get("groups") or []
    headers = ("GROUP_ID", "NAME", "ARCHIVED", "ACCOUNTS", "DESCRIPTION")
    rows = [
        [
            g["group_id"],
            g["name"],
            g["archived"],
            ",".join(g["account_ids"]),
            g.get("description"),
        ]
        for g in groups
    ]
    return render_table(headers, rows, empty_message="(no account groups)")


def _render_group_list_csv(envelope: Mapping[str, Any]) -> str:
    groups = (envelope.get("data") or {}).get("groups") or []
    headers = ("group_id", "name", "account_ids", "archived", "description")
    rows = [
        [g["group_id"], g["name"], g["account_ids"], g["archived"], g.get("description")]
        for g in groups
    ]
    return render_csv(headers, rows)


def _render_group_mutation_table(envelope: Mapping[str, Any]) -> str:
    data = envelope.get("data") or {}
    pairs: list[tuple[str, Any]] = [
        ("action", data.get("action")),
        ("mode", data.get("mode")),
        ("applied", data.get("applied")),
        ("group_id", data.get("group_id")),
    ]
    if "added" in data:
        pairs.append(("added", data["added"]))
    if "removed" in data:
        pairs.append(("removed", data["removed"]))
    if data.get("blockers"):
        pairs.append(("blockers", data["blockers"]))
    return render_key_values(pairs)


# ========== Handlers ==========


def _cmd_group_list(args: argparse.Namespace, service: Any) -> CommandResult:
    svc = service.account_group_service(price_fetcher=None)
    res = svc.list_groups(include_archived=bool(args.include_archived))
    groups = [_shape_group(g) for g in res.get("groups") or []]
    return CommandResult(
        data={
            "count": len(groups),
            "groups": groups,
            "composite_nav_supported": False,
        },
        meta={"command": "mino group list", "include_archived": bool(args.include_archived)},
        table_renderer=_render_group_list_table,
        csv_renderer=_render_group_list_csv,
    )


def _cmd_group_get(args: argparse.Namespace, service: Any) -> CommandResult:
    group_id = str(args.group or "").strip()
    if not group_id:
        raise CliError("INVALID_ARGUMENTS", "--group is required", exit_code=2)
    svc = service.account_group_service(price_fetcher=None)
    res = svc.get_group(group_id)
    shaped = _shape_group(res["group"])
    shaped["composite_nav_supported"] = False
    return CommandResult(
        data=shaped,
        meta={"command": "mino group get", "group_id": group_id},
    )


def _cmd_group_create(args: argparse.Namespace, service: Any) -> CommandResult:
    dry_run, _confirm = _resolve_write_mode(args)
    name = str(args.name or "").strip()
    if not name:
        raise AccountGroupError(
            "group name is required",
            code="INVALID_GROUP_PAYLOAD",
            status_code=422,
            details={"field": "name"},
        )
    members = _parse_accounts_csv(args.accounts)
    group_id = str(args.group_id).strip() if args.group_id else None
    description = str(args.description).strip() if args.description is not None and str(args.description).strip() else None

    svc = service.account_group_service(price_fetcher=None)
    svc._require_sqlite_storage()
    validated_members = svc._validate_group_member_accounts(members, allow_archived=False)

    # Zero-write uniqueness pre-check
    existing_groups = service.storage.groups.list_groups(include_archived=True)
    for g in existing_groups:
        if g["name"] == name or (group_id is not None and g["group_id"] == group_id):
            raise AccountGroupError(
                f"account group name or id already exists: {name!r}",
                code="GROUP_ALREADY_EXISTS",
                status_code=409,
                details={"name": name, "group_id": group_id},
            )

    if dry_run:
        planned = {
            "group_id": group_id or "<generated>",
            "name": name,
            "account_ids": validated_members,
            "archived": False,
            "description": description,
        }
        return CommandResult(
            data={
                "action": "create",
                "mode": "preview",
                "dry_run": True,
                "applied": False,
                "group_id": planned["group_id"],
                "before": None,
                "after": planned,
                "added": validated_members,
                "removed": [],
                "blockers": [],
                "composite_nav_supported": False,
            },
            meta={"command": "mino group create", "dry_run": True},
            table_renderer=_render_group_mutation_table,
        )

    res = svc.create_group(
        name=name,
        account_ids=validated_members,
        group_id=group_id,
        description=description,
        actor=CLI_ACTOR,
        reason=args.reason,
    )
    created = _shape_group(res["group"])
    return CommandResult(
        data={
            "action": "create",
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "group_id": created["group_id"],
            "before": None,
            "after": created,
            "added": created["account_ids"],
            "removed": [],
            "blockers": [],
            "composite_nav_supported": False,
        },
        meta={"command": "mino group create", "dry_run": False},
        table_renderer=_render_group_mutation_table,
    )


def _cmd_group_update(args: argparse.Namespace, service: Any) -> CommandResult:
    dry_run, _confirm = _resolve_write_mode(args)
    group_id = str(args.group or "").strip()
    if not group_id:
        raise CliError("INVALID_ARGUMENTS", "--group is required", exit_code=2)

    svc = service.account_group_service(price_fetcher=None)
    before = _shape_group(svc.get_group(group_id)["group"])

    kwargs: dict[str, Any] = {}
    changes: dict[str, Any] = {}
    added: list[str] = []
    removed: list[str] = []

    if args.name is not None:
        cleaned_name = str(args.name).strip()
        if not cleaned_name:
            raise AccountGroupError(
                "group name must be non-empty",
                code="INVALID_GROUP_PAYLOAD",
                status_code=422,
                details={"field": "name"},
            )
        for other in service.storage.groups.list_groups(include_archived=True):
            if other["group_id"] != group_id and other["name"] == cleaned_name:
                raise AccountGroupError(
                    f"account group name already exists: {cleaned_name!r}",
                    code="GROUP_ALREADY_EXISTS",
                    status_code=409,
                )
        kwargs["name"] = cleaned_name
        changes["name"] = cleaned_name

    if args.accounts is not None:
        new_members = svc._validate_group_member_accounts(
            _parse_accounts_csv(args.accounts),
            allow_archived=False,
        )
        old_set = set(before["account_ids"])
        new_set = set(new_members)
        added = [acc for acc in new_members if acc not in old_set]
        removed = [acc for acc in before["account_ids"] if acc not in new_set]
        kwargs["account_ids"] = new_members
        changes["account_ids"] = new_members

    if args.description is not None:
        desc_val = str(args.description).strip() or None
        kwargs["description"] = desc_val
        changes["description"] = desc_val

    if args.archived is not None:
        kwargs["archived"] = bool(args.archived)
        changes["archived"] = bool(args.archived)

    if not changes:
        raise CliError(
            "INVALID_ARGUMENTS",
            "at least one updatable field is required (--name, --accounts, --description, --archived/--no-archived)",
            exit_code=2,
        )

    if dry_run:
        after = {**before, **changes}
        return CommandResult(
            data={
                "action": "update",
                "mode": "preview",
                "dry_run": True,
                "applied": False,
                "group_id": group_id,
                "before": before,
                "after": after,
                "changes": changes,
                "added": added,
                "removed": removed,
                "blockers": [],
                "composite_nav_supported": False,
            },
            meta={"command": "mino group update", "dry_run": True},
            table_renderer=_render_group_mutation_table,
        )

    res = svc.update_group(
        group_id,
        actor=CLI_ACTOR,
        reason=args.reason,
        **kwargs,
    )
    after = _shape_group(res["group"])
    return CommandResult(
        data={
            "action": "update",
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "group_id": group_id,
            "before": before,
            "after": after,
            "changes": changes,
            "added": added,
            "removed": removed,
            "blockers": [],
            "composite_nav_supported": False,
        },
        meta={"command": "mino group update", "dry_run": False},
        table_renderer=_render_group_mutation_table,
    )


def _cmd_group_delete(args: argparse.Namespace, service: Any) -> CommandResult:
    dry_run, _confirm = _resolve_write_mode(args)
    group_id = str(args.group or "").strip()
    if not group_id:
        raise CliError("INVALID_ARGUMENTS", "--group is required", exit_code=2)

    svc = service.account_group_service(price_fetcher=None)
    before = _shape_group(svc.get_group(group_id)["group"])

    if dry_run:
        return CommandResult(
            data={
                "action": "delete",
                "mode": "preview",
                "dry_run": True,
                "applied": False,
                "group_id": group_id,
                "before": before,
                "after": None,
                "preserves_member_accounts": True,
                "blockers": [],
            },
            meta={"command": "mino group delete", "dry_run": True},
            table_renderer=_render_group_mutation_table,
        )

    svc.delete_group(
        group_id,
        confirm=True,
        actor=CLI_ACTOR,
        reason=args.reason or "mino_group_delete",
    )
    return CommandResult(
        data={
            "action": "delete",
            "mode": "applied",
            "dry_run": False,
            "applied": True,
            "group_id": group_id,
            "before": before,
            "after": None,
            "preserves_member_accounts": True,
            "blockers": [],
        },
        meta={"command": "mino group delete", "dry_run": False},
        table_renderer=_render_group_mutation_table,
    )


# ========== Schemas & Registration ==========


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource("group", "Manage lightweight read-only account groups (relation mappings only).")
    registry.register_command(
        CommandSchema(
            resource="group",
            action="list",
            description="List account groups and their member account IDs.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("include_archived", ("--include-archived",), "boolean", default=False, description="Include archived groups."),
            ),
            response_schema={"type": "object", "required": ["count", "groups", "composite_nav_supported"]},
            examples=("mino group list --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="group",
            action="get",
            description="Get one account group and its member account IDs.",
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec("group", ("--group",), "string", required=True, description="Account group ID."),
            ),
            response_schema={"type": "object", "required": ["group_id", "name", "account_ids", "archived"]},
            examples=("mino group get --group grp-core --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="group",
            action="create",
            description="Create a lightweight account group mapping. Preview by default; pass --apply --confirm to commit.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("name", ("--name",), "string", required=True, description="Unique group display name."),
                ParameterSpec("accounts", ("--accounts",), "string", required=True, description="Comma-separated active member account IDs."),
                ParameterSpec("group_id", ("--group-id",), "string", description="Optional explicit group ID."),
                ParameterSpec("description", ("--description",), "string", description="Optional description."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute write (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["action", "mode", "group_id", "after", "added", "removed"]},
            examples=(
                "mino group create --name Core --accounts acct-a,acct-b --json",
                "mino group create --name Core --accounts acct-a,acct-b --apply --confirm --json",
            ),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="group",
            action="update",
            description="Update an account group; --accounts replaces the full member list and reports added/removed accounts. Preview by default.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("group", ("--group",), "string", required=True, description="Account group ID."),
                ParameterSpec("name", ("--name",), "string", description="New group display name."),
                ParameterSpec("accounts", ("--accounts",), "string", description="Complete replacement comma-separated member account IDs."),
                ParameterSpec("description", ("--description",), "string", description="Updated description."),
                ParameterSpec("archived", ("--archived", "--no-archived"), "boolean", description="Archive or unarchive the group."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute write (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["action", "mode", "group_id", "before", "after", "added", "removed"]},
            examples=("mino group update --group grp-core --accounts acct-a,acct-c --apply --confirm --json",),
        )
    )
    registry.register_command(
        CommandSchema(
            resource="group",
            action="delete",
            description="Delete an account group mapping without affecting member accounts or holdings. Preview by default.",
            mutating=True,
            requires_confirmation=True,
            parameters=(
                ParameterSpec("group", ("--group",), "string", required=True, description="Account group ID."),
                ParameterSpec("reason", ("--reason",), "string", description="Audit reason."),
                ParameterSpec("preview", ("--preview",), "boolean", default=True, description="Preview without writing (default).", mutually_exclusive_group="write_mode"),
                ParameterSpec("apply", ("--apply",), "boolean", default=False, description="Execute delete (requires --confirm).", mutually_exclusive_group="write_mode"),
                ParameterSpec("confirm", ("--confirm",), "boolean", default=False, description="Explicit confirmation required with --apply."),
            ),
            response_schema={"type": "object", "required": ["action", "mode", "group_id", "before", "after", "preserves_member_accounts"]},
            examples=("mino group delete --group grp-core --apply --confirm --json",),
        )
    )


def _add_write_guard_args(parser: argparse.ArgumentParser) -> None:
    guard = parser.add_argument_group("write safety (preview by default)")
    guard.add_argument("--preview", action="store_true", default=False, help="Preview only without writing (default).")
    guard.add_argument("--apply", action="store_true", default=False, help="Execute write (requires --confirm).")
    guard.add_argument("--confirm", action="store_true", default=False, help="Explicit confirmation for --apply.")


def register_group_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "group",
        parents=[shared_parent],
        help="Manage read-only account groups.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    p_list = sub.add_parser("list", parents=[shared_parent], help="List account groups.")
    p_list.add_argument("--include-archived", action="store_true", default=False, help="Include archived groups.")
    p_list.set_defaults(handler=_cmd_group_list)

    p_get = sub.add_parser("get", parents=[shared_parent], help="Inspect one account group.")
    p_get.add_argument("--group", required=True, help="Account group ID.")
    p_get.set_defaults(handler=_cmd_group_get)

    p_create = sub.add_parser("create", parents=[shared_parent], help="Create an account group (preview by default).")
    p_create.add_argument("--name", required=True, help="Group display name.")
    p_create.add_argument("--accounts", required=True, help="Comma-separated member account IDs.")
    p_create.add_argument("--group-id", default=None, help="Optional explicit group ID.")
    p_create.add_argument("--description", default=None, help="Optional description.")
    p_create.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_create)
    p_create.set_defaults(handler=_cmd_group_create)

    p_update = sub.add_parser("update", parents=[shared_parent], help="Update an account group (preview by default).")
    p_update.add_argument("--group", required=True, help="Account group ID.")
    p_update.add_argument("--name", default=None, help="Updated group name.")
    p_update.add_argument("--accounts", default=None, help="Complete replacement comma-separated account IDs.")
    p_update.add_argument("--description", default=None, help="Updated description.")
    p_update.add_argument(
        "--archived",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Archive or unarchive the group.",
    )
    p_update.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_update)
    p_update.set_defaults(handler=_cmd_group_update)

    p_delete = sub.add_parser("delete", parents=[shared_parent], help="Delete an account group mapping (preview by default).")
    p_delete.add_argument("--group", required=True, help="Account group ID.")
    p_delete.add_argument("--reason", default=None, help="Audit reason.")
    _add_write_guard_args(p_delete)
    p_delete.set_defaults(handler=_cmd_group_delete)
