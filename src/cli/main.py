"""Mino CLI top-level entrypoint, parser wiring, and resource registry."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import traceback
from typing import Any, Callable, Optional, Sequence

from src.version import get_app_version

from .commands import CommandResult
from .commands.account import register_account_resource
from .commands.admin import register_admin_resource
from .commands.cash import register_cash_resource
from .commands.cash_flow import register_cash_flow_resource
from .commands.group import register_group_resource
from .commands.holding import register_holding_resource
from .commands.incidents import register_incidents_resource
from .commands.performance import register_performance_resource
from .commands.quality import register_quality_resource
from .commands.snapshot import register_snapshot_resource
from .commands.sync import register_sync_resource
from .commands.valuation import register_valuation_resource
from .envelope import error_envelope, json_dumps, ok_envelope
from .formatting import (
    VALID_FORMATS,
    format_error_stderr,
    render_command_output,
    resolve_output_format,
)
from .runtime import (
    CliError,
    apply_runtime_env_overrides,
    configure_runtime_logging,
    create_portfolio_service,
    map_exception,
    restore_runtime_env_overrides,
    suppress_stdout,
)
from .schema import SchemaRegistry


REPO_ROOT = Path(__file__).resolve().parents[2]
_GLOBAL_VALUE_FLAGS = frozenset({"--format", "--config", "--data-dir", "--db-path"})


class _CliArgumentError(Exception):
    """Internal exception raised by MinoArgumentParser instead of sys.exit(2)."""


class MinoArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises structured errors instead of printing to stderr and exiting."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise _CliArgumentError(message)


@dataclass(frozen=True)
class ResourceRegistration:
    """Extensible resource registration slot for Mino CLI commands."""

    name: str
    register: Callable[[Any, SchemaRegistry, argparse.ArgumentParser], None]


RESOURCE_REGISTRATIONS: tuple[ResourceRegistration, ...] = (
    ResourceRegistration(name="account", register=register_account_resource),
    ResourceRegistration(name="group", register=register_group_resource),
    ResourceRegistration(name="holding", register=register_holding_resource),
    ResourceRegistration(name="cash", register=register_cash_resource),
    ResourceRegistration(name="cash-flow", register=register_cash_flow_resource),
    ResourceRegistration(name="valuation", register=register_valuation_resource),
    ResourceRegistration(name="performance", register=register_performance_resource),
    ResourceRegistration(name="snapshot", register=register_snapshot_resource),
    ResourceRegistration(name="sync", register=register_sync_resource),
    ResourceRegistration(name="quality", register=register_quality_resource),
    ResourceRegistration(name="incidents", register=register_incidents_resource),
    ResourceRegistration(name="admin", register=register_admin_resource),
)


def get_cli_version() -> str:
    """Read canonical version string from repository VERSION file."""
    return get_app_version(REPO_ROOT / "VERSION")


def _add_global_flags(parser: argparse.ArgumentParser) -> None:
    """Attach global flags using SUPPRESS defaults so flags work before or after subcommands."""
    parser.add_argument(
        "--format",
        choices=VALID_FORMATS,
        default=argparse.SUPPRESS,
        help="Output format: table (default), json, or csv.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Shortcut for --format json.",
    )
    parser.add_argument(
        "--schema",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Print machine-readable JSON schema and exit.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Send internal diagnostic logs and tracebacks to stderr.",
    )
    parser.add_argument(
        "--config",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--data-dir",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--db-path",
        default=argparse.SUPPRESS,
        help=argparse.SUPPRESS,
    )


def build_parser_and_registry() -> tuple[MinoArgumentParser, SchemaRegistry]:
    """Construct the Mino CLI argument parser and schema registry."""
    registry = SchemaRegistry()
    shared_parent = MinoArgumentParser(add_help=False)
    _add_global_flags(shared_parent)

    version_str = get_cli_version()
    parser = MinoArgumentParser(
        prog="mino",
        description="Mino portfolio management CLI.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"mino {version_str}",
        help="Show Mino CLI version and exit.",
    )
    _add_global_flags(parser)

    subparsers = parser.add_subparsers(
        dest="resource",
        title="resources",
        metavar="<resource>",
    )
    for registration in RESOURCE_REGISTRATIONS:
        registration.register(subparsers, registry, shared_parent)

    return parser, registry


def _wants_json_from_raw_argv(argv: Sequence[str]) -> bool:
    for idx, token in enumerate(argv):
        if token == "--":
            break
        if token == "--json":
            return True
        if token == "--format" and idx + 1 < len(argv) and argv[idx + 1] == "json":
            return True
        if token == "--format=json":
            return True
    return False


def _wants_debug_from_raw_argv(argv: Sequence[str]) -> bool:
    for token in argv:
        if token == "--":
            break
        if token == "--debug":
            return True
    return False


def _extract_schema_target(
    argv: Sequence[str],
    registry: SchemaRegistry,
) -> Optional[tuple[Optional[str], tuple[str, ...]]]:
    """If --schema is requested, return (resource, action_parts) without requiring business flags."""
    has_schema = False
    positionals: list[str] = []
    skip_next = False

    for token in argv:
        if token == "--":
            break
        if token == "--schema":
            has_schema = True
            continue
        if skip_next:
            skip_next = False
            continue
        if token in _GLOBAL_VALUE_FLAGS:
            skip_next = True
            continue
        # Once the target command is resolved to a leaf command (not an action group),
        # ignore subsequent flags and option values; keep scanning only for --schema.
        target_resolved = False
        if len(positionals) >= 2:
            resource = positionals[0]
            joined = " ".join(positionals[1:])
            if not registry.has_action_group(resource, joined):
                target_resolved = True
        if target_resolved:
            continue
        if token.startswith("-"):
            if "=" not in token and token not in {"--json", "--debug", "--version", "-h", "--help"}:
                skip_next = True
            continue
        positionals.append(token)

    if not has_schema:
        return None
    resource = positionals[0] if len(positionals) >= 1 else None
    action_parts = tuple(positionals[1:])
    return (resource, action_parts)


def _emit_error(
    err: CliError,
    *,
    output_format: str,
    command: Optional[str] = None,
    debug: bool = False,
    exc_info: Optional[BaseException] = None,
) -> int:
    meta: dict[str, Any] = {}
    if command:
        meta["command"] = command
    env = error_envelope(
        err.code,
        err.message,
        retryable=err.retryable,
        details=err.details or None,
        status=err.status,
        meta=meta or None,
    )
    if output_format == "json":
        sys.stdout.write(json_dumps(env) + "\n")
    else:
        sys.stderr.write(format_error_stderr(env) + "\n")
    if debug and exc_info is not None:
        traceback.print_exception(type(exc_info), exc_info, exc_info.__traceback__, file=sys.stderr)
    return err.exit_code


def main(argv: Optional[Sequence[str]] = None, *, service: Any = None) -> int:
    """Execute the Mino CLI and return an integer process exit code."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    debug = _wants_debug_from_raw_argv(raw_argv)
    configure_runtime_logging(debug=debug)

    # Pass through `mino admin service upgrade ...` directly unless --schema or --help is requested
    if (
        raw_argv[:3] == ["admin", "service", "upgrade"]
        and "--schema" not in raw_argv
        and "-h" not in raw_argv
        and "--help" not in raw_argv
    ):
        from src.maintenance.release_upgrade import cli as upgrade_cli

        return int(upgrade_cli(raw_argv[3:]))

    parser, registry = build_parser_and_registry()
    cli_version = get_cli_version()

    # Intercept --schema before argparse enforces required business options.
    schema_target = _extract_schema_target(raw_argv, registry)
    if schema_target is not None:
        resource, action_parts = schema_target
        if resource is None:
            payload = registry.render_root_schema(cli_version=cli_version)
        elif not registry.has_resource(resource):
            return _emit_error(
                CliError(
                    "UNKNOWN_COMMAND",
                    f"unknown resource for --schema: {resource!r}",
                    exit_code=2,
                    details={"resource": resource, "available_resources": registry.resource_names()},
                ),
                output_format="json",
            )
        elif not action_parts:
            payload = registry.render_resource_schema(resource, cli_version=cli_version)
        else:
            combined = " ".join(action_parts)
            if registry.has_command(resource, combined):
                payload = registry.render_command_schema(resource, combined, cli_version=cli_version)
            elif registry.has_action_group(resource, combined):
                payload = registry.render_action_group_schema(resource, combined, cli_version=cli_version)
            else:
                return _emit_error(
                    CliError(
                        "UNKNOWN_COMMAND",
                        f"unknown action for --schema: {resource} {combined}",
                        exit_code=2,
                        details={"resource": resource, "action": combined},
                    ),
                    output_format="json",
                )
        sys.stdout.write(json_dumps(payload) + "\n")
        return 0

    if not raw_argv:
        parser.print_help(sys.stdout)
        return 0

    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    except _CliArgumentError as exc:
        out_fmt = "json" if _wants_json_from_raw_argv(raw_argv) else "table"
        return _emit_error(
            CliError("INVALID_ARGUMENTS", str(exc), exit_code=2),
            output_format=out_fmt,
            debug=debug,
        )

    redact_debug_output = bool(getattr(args, "redact_debug_output", False))
    debug = False if redact_debug_output else bool(getattr(args, "debug", debug))
    configure_runtime_logging(debug=debug)

    try:
        output_format = resolve_output_format(args)
    except Exception as exc:
        mapped = map_exception(exc)
        out_fmt = "json" if _wants_json_from_raw_argv(raw_argv) else "table"
        return _emit_error(
            mapped,
            output_format=out_fmt,
            debug=debug,
            exc_info=None if redact_debug_output else exc,
        )

    handler = getattr(args, "handler", None)
    if handler is None:
        resource = getattr(args, "resource", None)
        action = getattr(args, "action", None)
        help_args = [part for part in (resource, action) if part]
        if help_args:
            try:
                parser.parse_args([*help_args, "--help"])
            except SystemExit as exc:
                return int(exc.code) if isinstance(exc.code, int) else 0
            return 0
        parser.print_help(sys.stdout)
        return 0

    command_name = " ".join(
        part
        for part in (
            "mino",
            getattr(args, "resource", None),
            getattr(args, "action", None),
            getattr(args, "subaction", None),
        )
        if part
    )

    needs_service = bool(getattr(args, "needs_service", True))
    suppress_handler_stdout = bool(getattr(args, "suppress_handler_stdout", True))
    effective_debug = False if redact_debug_output else debug

    previous_env: dict[str, Optional[str]] = {}
    try:
        args._inherited_path_env = {
            key: os.environ[key]
            for key in (
                "MINO_CONFIG_FILE",
                "PORTFOLIO_CONFIG_FILE",
                "MINO_DATA_DIR",
                "PM_DATA_DIR",
                "MINO_SQLITE_DB_PATH",
                "PM_SQLITE_DB_PATH",
                "MINO_CASH_FLOW_EFFECTS_DB_PATH",
                "PM_CASH_FLOW_EFFECTS_DB_PATH",
                "MINO_OPERATION_STATE_DB_PATH",
                "PM_OPERATION_STATE_DB_PATH",
                "MINO_WEB_STATE_DIR",
                "PM_WEB_STATE_DIR",
            )
            if key in os.environ
        }
        previous_env = apply_runtime_env_overrides(args)
        if suppress_handler_stdout:
            with suppress_stdout(debug=effective_debug):
                if needs_service:
                    active_service = service if service is not None else create_portfolio_service(args)
                else:
                    active_service = service
                result: CommandResult = handler(args, active_service)
        else:
            if needs_service:
                active_service = service if service is not None else create_portfolio_service(args)
            else:
                active_service = service
            result = handler(args, active_service)
    except Exception as exc:
        mapped = map_exception(exc)
        return _emit_error(
            mapped,
            output_format=output_format,
            command=command_name,
            debug=effective_debug,
            exc_info=None if redact_debug_output else exc,
        )
    finally:
        restore_runtime_env_overrides(previous_env)

    envelope = ok_envelope(
        result.data,
        meta=result.meta,
        warnings=result.warnings,
        status=result.status,
    )
    rendered = render_command_output(
        envelope,
        output_format=output_format,
        table_renderer=result.table_renderer,
        csv_renderer=result.csv_renderer,
    )
    sys.stdout.write(rendered + "\n")
    return 0
