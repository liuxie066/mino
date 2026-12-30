"""Shared helpers for Feishu table repositories."""
from __future__ import annotations

from typing import Any, Dict, Optional


def list_records_optional_updated_at(
    client: Any,
    table_name: str,
    *,
    filter_str: Optional[str],
    field_names: list[str],
    require_complete: bool = False,
) -> list[Dict[str, Any]]:
    """Read a table projection, tolerating only an absent optional updated_at column."""
    extra = {"require_complete": True} if require_complete else {}
    try:
        return client.list_records(
            table_name, filter_str=filter_str, field_names=field_names, **extra
        )
    except Exception as exc:
        if "FieldNameNotFound" not in str(exc):
            raise
        return client.list_records(
            table_name,
            filter_str=filter_str,
            field_names=[f for f in field_names if f != "updated_at"],
            **extra,
        )
