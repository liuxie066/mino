"""Output formatting (table / json / csv) and format-flag conflict resolution."""
from __future__ import annotations

import csv
import io
from typing import Any, Callable, Mapping, Optional, Sequence
import unicodedata

from .envelope import json_dumps, normalize_json_value


VALID_FORMATS = ("table", "json", "csv")


class FormatConflictError(ValueError):
    """Raised when --json and --format specify conflicting output formats."""

    def __init__(self, message: str) -> None:
        self.code = "FORMAT_CONFLICT"
        super().__init__(message)


def resolve_output_format(args: Any) -> str:
    """Resolve effective output format from parsed CLI args and detect conflicts."""
    raw_fmt = getattr(args, "format", None)
    use_json = bool(getattr(args, "json", False))

    if raw_fmt is not None and raw_fmt not in VALID_FORMATS:
        raise FormatConflictError(
            f"unsupported --format {raw_fmt!r}; expected one of {', '.join(VALID_FORMATS)}"
        )
    if use_json and raw_fmt is not None and raw_fmt != "json":
        raise FormatConflictError(
            f"--json conflicts with --format {raw_fmt}; specify only one output format"
        )
    if use_json:
        return "json"
    if raw_fmt is not None:
        return str(raw_fmt)
    return "table"


def _display_width(text: str) -> int:
    width = 0
    for ch in text:
        eaw = unicodedata.east_asian_width(ch)
        width += 2 if eaw in ("W", "F") else 1
    return width


def _pad_cell(text: str, width: int, *, right_align: bool = False) -> str:
    pad = max(0, width - _display_width(text))
    return (" " * pad + text) if right_align else (text + " " * pad)


def format_cell_table(value: Any) -> str:
    """Format a single value for human-readable table output."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        if not value:
            return "—"
        return ",".join(str(item) for item in value)
    text = str(value)
    return text if text != "" else "—"


def format_cell_csv(value: Any) -> str:
    """Format a single value for CSV output (None -> empty string)."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return "|".join(str(item) for item in value)
    return str(value)


def render_table(
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    right_align_columns: Sequence[int] = (),
    empty_message: str = "(no rows)",
) -> str:
    """Render an aligned plain-text table with CJK display-width awareness."""
    if not rows:
        return empty_message
    right_set = set(right_align_columns)
    str_headers = [str(h) for h in headers]
    str_rows = [[format_cell_table(cell) for cell in row] for row in rows]
    widths = [_display_width(h) for h in str_headers]
    for row in str_rows:
        for idx, cell in enumerate(row):
            if idx < len(widths):
                widths[idx] = max(widths[idx], _display_width(cell))

    header_line = "  ".join(
        _pad_cell(h, widths[idx], right_align=(idx in right_set))
        for idx, h in enumerate(str_headers)
    )
    sep_line = "  ".join("-" * w for w in widths)
    body_lines = [
        "  ".join(
            _pad_cell(row[idx], widths[idx], right_align=(idx in right_set))
            for idx in range(len(str_headers))
        )
        for row in str_rows
    ]
    return "\n".join([header_line, sep_line, *body_lines])


def render_key_values(pairs: Sequence[tuple[str, Any]]) -> str:
    """Render key-value summary lines for single-object responses."""
    if not pairs:
        return ""
    labels = [str(k) for k, _ in pairs]
    max_w = max(_display_width(label) for label in labels)
    lines = [
        f"{_pad_cell(label, max_w)} : {format_cell_table(val)}"
        for label, (_, val) in zip(labels, pairs)
    ]
    return "\n".join(lines)


def render_csv(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    """Render headers and rows as RFC 4180 CSV with LF line endings."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow([str(h) for h in headers])
    for row in rows:
        writer.writerow([format_cell_csv(cell) for cell in row])
    return buf.getvalue().rstrip("\n")


def render_command_output(
    envelope: Mapping[str, Any],
    *,
    output_format: str,
    table_renderer: Optional[Callable[[Mapping[str, Any]], str]] = None,
    csv_renderer: Optional[Callable[[Mapping[str, Any]], str]] = None,
) -> str:
    """Render an envelope in the requested format (json, table, or csv)."""
    if output_format == "json":
        return json_dumps(envelope)
    if output_format == "csv":
        if csv_renderer is not None:
            return csv_renderer(envelope)
        data = envelope.get("data")
        if isinstance(data, Mapping):
            norm = normalize_json_value(data)
            keys = list(norm.keys())
            return render_csv(keys, [[norm[k] for k in keys]])
        return render_csv(["value"], [[data]])
    if table_renderer is not None:
        return table_renderer(envelope)
    data = envelope.get("data")
    if isinstance(data, Mapping):
        return render_key_values(list(data.items()))
    return json_dumps(data)


def format_error_stderr(envelope: Mapping[str, Any]) -> str:
    """Format a human-readable error message for stderr in non-JSON modes."""
    err = envelope.get("error") or {}
    code = err.get("code") or "ERROR"
    message = err.get("message") or "request failed"
    lines = [f"Error [{code}]: {message}"]
    details = err.get("details")
    if isinstance(details, Mapping):
        hint = details.get("hint")
        if hint:
            lines.append(f"Hint: {hint}")
    return "\n".join(lines)
