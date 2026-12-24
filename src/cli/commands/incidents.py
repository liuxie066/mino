"""`mino incidents` resource commands (read-only incremental background fault feed)."""
from __future__ import annotations

import argparse
import os
from typing import Any, Mapping

from src import config
from src.domain.incidents import DEFAULT_INCIDENTS_LIMIT, MAX_INCIDENTS_LIMIT
from src.service.application import PortfolioService
from src.service.client import (
    PortfolioServiceClient,
    PortfolioServiceResponseError,
    PortfolioServiceUnavailable,
)

from ..formatting import render_csv, render_table
from ..runtime import CliError
from ..schema import CommandSchema, ParameterSpec, SchemaRegistry
from . import CommandResult


_INCIDENT_CSV_HEADERS: tuple[str, ...] = (
    "product",
    "instance",
    "severity",
    "error_code",
    "fingerprint",
    "account",
    "occurred_at",
    "first_seen_at",
    "occurrence_count",
    "source",
    "summary",
    "suggested_readback_cmd",
)


def _render_incidents_table(envelope: Mapping[str, Any]) -> str:
    incidents = (envelope.get("data") or {}).get("incidents") or []
    headers = ("SEVERITY", "ERROR_CODE", "ACCOUNT", "OCCURRED_AT", "COUNT", "SUMMARY")
    rows = [
        [
            item.get("severity"),
            item.get("error_code"),
            item.get("account"),
            item.get("occurred_at"),
            item.get("occurrence_count"),
            item.get("summary"),
        ]
        for item in incidents
    ]
    return render_table(headers, rows, right_align_columns=(4,), empty_message="(no incidents)")


def _render_incidents_csv(envelope: Mapping[str, Any]) -> str:
    incidents = (envelope.get("data") or {}).get("incidents") or []
    rows = [
        [item.get(col) for col in _INCIDENT_CSV_HEADERS]
        for item in incidents
    ]
    return render_csv(_INCIDENT_CSV_HEADERS, rows)


def _has_explicit_cli_path_override(args: argparse.Namespace) -> bool:
    return any(
        getattr(args, attr, None) is not None
        for attr in ("config", "data_dir", "db_path")
    )


def _has_explicit_service_url(args: argparse.Namespace) -> bool:
    if getattr(args, "service_url", None):
        return True
    if os.environ.get("MINO_SERVICE_URL") or os.environ.get("PORTFOLIO_SERVICE_URL"):
        return True
    _, source = config.get_with_source("service.url", None)
    return source != "default"


def _is_mino_service_available(client: PortfolioServiceClient) -> bool:
    try:
        return bool(client.is_available())
    except (PortfolioServiceUnavailable, PortfolioServiceResponseError):
        return False


def _cmd_incidents_list(args: argparse.Namespace, service: Any) -> CommandResult:
    limit = int(args.limit)
    if limit < 1 or limit > MAX_INCIDENTS_LIMIT:
        raise CliError(
            "INVALID_ARGUMENTS",
            f"--limit must be between 1 and {MAX_INCIDENTS_LIMIT}",
            exit_code=2,
        )
    since = args.since
    transport = "direct_readonly"

    if service is not None:
        raw_payload = dict(service.list_incidents(since=since, limit=limit))
        transport = "direct_readonly"
    elif bool(args.no_service) or (
        _has_explicit_cli_path_override(args) and not getattr(args, "service_url", None)
    ):
        raw_payload = dict(PortfolioService().list_incidents(since=since, limit=limit))
        transport = "direct_readonly"
    else:
        client = PortfolioServiceClient(
            base_url=getattr(args, "service_url", None),
            timeout=float(getattr(args, "service_timeout", 0.5)),
        )
        try:
            raw_payload = dict(client.list_incidents(since=since, limit=limit))
            transport = "http_service"
        except PortfolioServiceUnavailable:
            raw_payload = dict(PortfolioService().list_incidents(since=since, limit=limit))
            transport = "direct_fallback_unavailable"
        except PortfolioServiceResponseError as exc:
            if exc.status_code == 404:
                if not _has_explicit_service_url(args) and _is_mino_service_available(client):
                    raw_payload = dict(PortfolioService().list_incidents(since=since, limit=limit))
                    transport = "direct_fallback_http_404"
                else:
                    raise CliError(
                        "INCIDENTS_ENDPOINT_UNAVAILABLE",
                        "target Mino service does not expose GET /incidents",
                        exit_code=1,
                        status="unavailable",
                        retryable=False,
                    ) from exc
            else:
                raise

    warnings = tuple(raw_payload.pop("warnings", ()) or ())
    raw_payload.pop("success", None)

    return CommandResult(
        data=raw_payload,
        meta={
            "command": "mino incidents list",
            "read_only": True,
            "transport": transport,
        },
        warnings=warnings,
        status="ok",
        table_renderer=_render_incidents_table,
        csv_renderer=_render_incidents_csv,
    )


def _register_schemas(registry: SchemaRegistry) -> None:
    registry.register_resource(
        "incidents",
        "Strictly read-only incremental feed of redacted background runtime incidents.",
    )
    registry.register_command(
        CommandSchema(
            resource="incidents",
            action="list",
            description=(
                "List deduplicated, redacted background runtime incidents with opaque incremental cursor "
                "(prefers local HTTP service and falls back to read-only local state inspection; zero writes)."
            ),
            mutating=False,
            requires_confirmation=False,
            parameters=(
                ParameterSpec(
                    "since",
                    ("--since",),
                    "string",
                    required=False,
                    default=None,
                    description="Opaque cursor from prior response next_cursor for incremental polling.",
                ),
                ParameterSpec(
                    "limit",
                    ("--limit",),
                    "integer",
                    required=False,
                    default=DEFAULT_INCIDENTS_LIMIT,
                    description=f"Maximum incidents returned per call (1..{MAX_INCIDENTS_LIMIT}).",
                ),
                ParameterSpec(
                    "no_service",
                    ("--no-service",),
                    "boolean",
                    required=False,
                    default=False,
                    description="Bypass local HTTP service and inspect local state read-only directly.",
                ),
                ParameterSpec(
                    "service_url",
                    ("--service-url",),
                    "string",
                    required=False,
                    default=None,
                    description="Override local HTTP service URL.",
                ),
                ParameterSpec(
                    "service_timeout",
                    ("--service-timeout",),
                    "number",
                    required=False,
                    default=0.5,
                    description="Local HTTP service request timeout in seconds.",
                ),
            ),
            response_schema={
                "type": "object",
                "required": [
                    "schema_version",
                    "product",
                    "instance",
                    "read_only",
                    "since",
                    "next_cursor",
                    "has_more",
                    "count",
                    "incidents",
                ],
            },
            examples=(
                "mino incidents list --json",
                "mino incidents list --since v1:eyJmcCI6IiIsInRzIjoiMTk3MC0wMS0wMVQwMDowMDowMC4wMDAwMDBaIn0 --json",
            ),
        )
    )


def register_incidents_resource(
    subparsers: Any,
    registry: SchemaRegistry,
    shared_parent: argparse.ArgumentParser,
) -> None:
    _register_schemas(registry)
    parser = subparsers.add_parser(
        "incidents",
        parents=[shared_parent],
        help="Read-only incremental background runtime incidents.",
    )
    sub = parser.add_subparsers(dest="action", title="actions", metavar="<action>")

    p_list = sub.add_parser(
        "list",
        parents=[shared_parent],
        help="List redacted background runtime incidents with incremental cursor.",
    )
    p_list.add_argument(
        "--since",
        default=None,
        help="Opaque cursor from prior response next_cursor.",
    )
    p_list.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_INCIDENTS_LIMIT,
        help=f"Maximum incidents returned per call (1..{MAX_INCIDENTS_LIMIT}).",
    )
    p_list.add_argument(
        "--no-service",
        action="store_true",
        default=False,
        help="Skip local HTTP service and read local state directly.",
    )
    p_list.add_argument(
        "--service-url",
        default=None,
        help="Override local HTTP service URL.",
    )
    p_list.add_argument(
        "--service-timeout",
        type=float,
        default=0.5,
        help="Local HTTP service request timeout in seconds.",
    )
    p_list.set_defaults(handler=_cmd_incidents_list, needs_service=False)
