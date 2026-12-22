"""Mino CLI resource command modules."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class CommandResult:
    """Structured command execution result returned to the CLI dispatcher."""

    data: Any
    meta: dict[str, Any]
    warnings: tuple[Any, ...] = ()
    status: str = "ok"
    table_renderer: Callable[[Any], str] | None = None
    csv_renderer: Callable[[Any], str] | None = None
