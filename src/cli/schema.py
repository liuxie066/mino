"""Self-describing --schema registry for Mino CLI commands."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from .envelope import ENVELOPE_VERSION


SCHEMA_VERSION = "1.0"

ENVELOPE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["version", "success", "status", "data", "meta", "warnings", "error"],
    "properties": {
        "version": {"type": "string", "const": ENVELOPE_VERSION},
        "success": {"type": "boolean"},
        "status": {"type": "string", "enum": ["ok", "partial", "unavailable", "error"]},
        "data": {"description": "Command-specific response payload, or null on error."},
        "meta": {"type": "object"},
        "warnings": {"type": "array", "items": {}},
        "error": {
            "type": ["object", "null"],
            "properties": {
                "code": {"type": "string"},
                "message": {"type": "string"},
                "retryable": {"type": "boolean"},
                "details": {"type": "object"},
            },
            "required": ["code", "message", "retryable"],
        },
    },
}


@dataclass(frozen=True)
class ParameterSpec:
    """Machine-readable description of a CLI parameter."""

    name: str
    flags: tuple[str, ...]
    type: str
    required: bool = False
    default: Any = None
    enum: Optional[tuple[Any, ...]] = None
    description: str = ""
    mutually_exclusive_group: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "flags": list(self.flags),
            "type": self.type,
            "required": bool(self.required),
            "default": self.default,
            "description": self.description,
        }
        if self.enum is not None:
            out["enum"] = list(self.enum)
        if self.mutually_exclusive_group:
            out["mutually_exclusive_group"] = self.mutually_exclusive_group
        return out


GLOBAL_PARAMETERS: tuple[ParameterSpec, ...] = (
    ParameterSpec(
        name="format",
        flags=("--format",),
        type="string",
        required=False,
        default="table",
        enum=("table", "json", "csv"),
        description="Output format. Conflicts with --json when set to table or csv.",
    ),
    ParameterSpec(
        name="json",
        flags=("--json",),
        type="boolean",
        required=False,
        default=False,
        description="Shortcut for --format json (unified JSON envelope on stdout).",
    ),
    ParameterSpec(
        name="schema",
        flags=("--schema",),
        type="boolean",
        required=False,
        default=False,
        description="Emit machine-readable JSON schema for the selected command or resource.",
    ),
    ParameterSpec(
        name="debug",
        flags=("--debug",),
        type="boolean",
        required=False,
        default=False,
        description="Emit internal diagnostic logs and tracebacks to stderr.",
    ),
)


@dataclass(frozen=True)
class CommandSchema:
    """Machine-readable schema definition for one CLI command."""

    resource: str
    action: str
    description: str
    mutating: bool = False
    requires_confirmation: bool = False
    admin_only: bool = False
    parameters: tuple[ParameterSpec, ...] = ()
    response_schema: Mapping[str, Any] = field(default_factory=dict)
    examples: tuple[str, ...] = ()

    @property
    def command(self) -> str:
        return f"mino {self.resource} {self.action}"

    def to_dict(self, *, include_global_parameters: bool = True) -> dict[str, Any]:
        params = [p.to_dict() for p in self.parameters]
        if include_global_parameters:
            params.extend(p.to_dict() for p in GLOBAL_PARAMETERS)
        out: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "cli": "mino",
            "command": self.command,
            "resource": self.resource,
            "action": self.action,
            "description": self.description,
            "mutating": bool(self.mutating),
            "requires_confirmation": bool(self.requires_confirmation),
            "parameters": params,
            "response_schema": {
                **ENVELOPE_JSON_SCHEMA,
                "properties": {
                    **ENVELOPE_JSON_SCHEMA["properties"],
                    "data": dict(self.response_schema),
                },
            },
            "examples": list(self.examples),
        }
        if self.admin_only:
            out["admin_only"] = True
        return out


@dataclass
class ResourceSchema:
    """Machine-readable metadata for a CLI resource namespace."""

    name: str
    description: str
    admin_only: bool = False
    commands: dict[str, CommandSchema] = field(default_factory=dict)


class SchemaRegistry:
    """Central registry of Mino CLI resources and command schemas."""

    def __init__(self) -> None:
        self._resources: dict[str, ResourceSchema] = {}

    def register_resource(
        self,
        name: str,
        description: str,
        *,
        admin_only: bool = False,
    ) -> ResourceSchema:
        existing = self._resources.get(name)
        if existing is not None:
            existing.description = description
            existing.admin_only = bool(admin_only)
            return existing
        res = ResourceSchema(name=name, description=description, admin_only=bool(admin_only))
        self._resources[name] = res
        return res

    def register_command(self, spec: CommandSchema) -> None:
        res = self._resources.get(spec.resource)
        if res is None:
            res = self.register_resource(spec.resource, "")
        res.commands[spec.action] = spec

    def resource_names(self) -> list[str]:
        return list(self._resources.keys())

    def has_resource(self, name: str) -> bool:
        return name in self._resources

    def has_command(self, resource: str, action: str) -> bool:
        res = self._resources.get(resource)
        return res is not None and action in res.commands

    def has_action_group(self, resource: str, group: str) -> bool:
        res = self._resources.get(resource)
        if res is None:
            return False
        prefix = f"{group} "
        return any(name.startswith(prefix) for name in res.commands)

    def render_action_group_schema(
        self,
        resource: str,
        group: str,
        *,
        cli_version: str,
    ) -> dict[str, Any]:
        res = self._resources[resource]
        prefix = f"{group} "
        matching = {
            name[len(prefix):]: spec.to_dict(include_global_parameters=False)
            for name, spec in res.commands.items()
            if name.startswith(prefix)
        }
        return {
            "schema_version": SCHEMA_VERSION,
            "cli": "mino",
            "version": cli_version,
            "command": f"mino {res.name} {group}",
            "resource": res.name,
            "group": group,
            **({"admin_only": True} if res.admin_only else {}),
            "description": f"Subcommands for `mino {res.name} {group}`.",
            "global_parameters": [p.to_dict() for p in GLOBAL_PARAMETERS],
            "commands": matching,
        }

    def render_root_schema(self, *, cli_version: str) -> dict[str, Any]:
        resources_out: dict[str, Any] = {}
        for name, res in self._resources.items():
            resources_out[name] = {
                "command": f"mino {name}",
                "description": res.description,
                **({"admin_only": True} if res.admin_only else {}),
                "actions": {
                    action: {
                        "command": spec.command,
                        "description": spec.description,
                        "mutating": bool(spec.mutating),
                        "requires_confirmation": bool(spec.requires_confirmation),
                        **({"admin_only": True} if (spec.admin_only or res.admin_only) else {}),
                    }
                    for action, spec in res.commands.items()
                },
            }
        return {
            "schema_version": SCHEMA_VERSION,
            "cli": "mino",
            "version": cli_version,
            "command": "mino",
            "description": "Mino portfolio management CLI.",
            "global_parameters": [p.to_dict() for p in GLOBAL_PARAMETERS],
            "envelope_schema": ENVELOPE_JSON_SCHEMA,
            "resources": resources_out,
        }

    def render_resource_schema(self, resource: str, *, cli_version: str) -> dict[str, Any]:
        res = self._resources[resource]
        return {
            "schema_version": SCHEMA_VERSION,
            "cli": "mino",
            "version": cli_version,
            "command": f"mino {res.name}",
            "resource": res.name,
            **({"admin_only": True} if res.admin_only else {}),
            "description": res.description,
            "global_parameters": [p.to_dict() for p in GLOBAL_PARAMETERS],
            "commands": {
                action: spec.to_dict(include_global_parameters=False)
                for action, spec in res.commands.items()
            },
        }

    def render_command_schema(
        self,
        resource: str,
        action: str,
        *,
        cli_version: str,
    ) -> dict[str, Any]:
        spec = self._resources[resource].commands[action]
        return {
            "version": cli_version,
            **spec.to_dict(include_global_parameters=True),
        }
