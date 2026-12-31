"""Shared account-scope and time-range argument helpers for Mino CLI."""
from __future__ import annotations

import argparse
import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Optional

from .runtime import CliError


VALID_PERIODS: tuple[str, ...] = ("1d", "1m", "3m", "6m", "1y", "mtd", "ytd", "all")


class StrictChoiceAction(argparse.Action):
    """Store a choice option while rejecting conflicting repeated values."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: Optional[str] = None,
    ) -> None:
        seen_attr = f"_strict_seen_{self.dest}"
        if getattr(namespace, seen_attr, False):
            previous = getattr(namespace, self.dest, None)
            if previous != values:
                flag = option_string or (
                    self.option_strings[0] if self.option_strings else self.dest
                )
                raise argparse.ArgumentError(
                    self,
                    f"conflicting {flag} values: {previous!r} vs {values!r}",
                )
        setattr(namespace, seen_attr, True)
        setattr(namespace, self.dest, values)


@dataclass(frozen=True)
class AccountScope:
    """Resolved account selection scope."""

    mode: str  # "account" | "accounts" | "group" | "all"
    accounts: tuple[str, ...]
    group_id: Optional[str] = None


@dataclass(frozen=True)
class TimeScope:
    """Resolved date/range/period time filter."""

    mode: str  # "none" | "date" | "range" | "period"
    exact_date: Optional[date] = None
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    period: Optional[str] = None


def add_read_account_scope_args(parser: argparse.ArgumentParser) -> None:
    """Register mutually exclusive account-scope flags for read commands."""
    group = parser.add_argument_group("account scope (mutually exclusive)")
    group.add_argument("--account", default=None, help="Single account ID.")
    group.add_argument(
        "--accounts",
        default=None,
        help="Comma-separated account IDs (e.g. alice,bob).",
    )
    group.add_argument("--group", default=None, help="Account group ID.")
    group.add_argument(
        "--all",
        dest="all_accounts",
        action="store_true",
        default=False,
        help="Include all active accounts.",
    )


def add_write_account_arg(parser: argparse.ArgumentParser, *, required: bool = True) -> None:
    """Register single-account flag for write commands."""
    parser.add_argument(
        "--account",
        required=required,
        help="Target account ID (write operations require a single explicit account).",
    )


def add_time_scope_args(parser: argparse.ArgumentParser) -> None:
    """Register mutually compatible time-selection flags."""
    group = parser.add_argument_group("time range")
    group.add_argument("--date", dest="exact_date", default=None, help="Single date (YYYY-MM-DD).")
    group.add_argument("--from", dest="date_from", default=None, help="Range start date (YYYY-MM-DD).")
    group.add_argument("--to", dest="date_to", default=None, help="Range end date (YYYY-MM-DD).")
    group.add_argument(
        "--period",
        choices=VALID_PERIODS,
        default=None,
        help="Relative period window: 1d, 1m, 3m, 6m, 1y, mtd, ytd, all.",
    )


def parse_iso_date(raw: Any, *, flag_name: str) -> date:
    """Strictly parse a YYYY-MM-DD date string."""
    text = str(raw or "").strip()
    if len(text) != 10:
        raise CliError(
            "INVALID_DATE",
            f"{flag_name} must be YYYY-MM-DD, got {raw!r}",
            exit_code=2,
            details={"flag": flag_name, "value": raw},
        )
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise CliError(
            "INVALID_DATE",
            f"{flag_name} is not a valid YYYY-MM-DD date: {raw!r}",
            exit_code=2,
            details={"flag": flag_name, "value": raw},
        ) from exc


def require_single_account(args: Any) -> str:
    """Validate that a mutating command targets exactly one explicit account."""
    if getattr(args, "accounts", None) or getattr(args, "group", None) or getattr(args, "all_accounts", False):
        raise CliError(
            "INVALID_SCOPE",
            "write operations only accept a single --account; --accounts, --group, and --all are forbidden",
            exit_code=2,
        )
    raw = getattr(args, "account", None)
    cleaned = str(raw or "").strip()
    if not cleaned:
        raise CliError(
            "INVALID_SCOPE",
            "--account is required for write operations",
            exit_code=2,
            details={"flag": "--account"},
        )
    return cleaned


def resolve_read_account_scope(
    args: Any,
    service: Any,
    *,
    include_archived: bool = False,
) -> AccountScope:
    """Resolve mutually exclusive read account scope flags into concrete account IDs."""
    single = getattr(args, "account", None)
    multi = getattr(args, "accounts", None)
    group_id = getattr(args, "group", None)
    all_flag = bool(getattr(args, "all_accounts", False))

    provided = [
        flag
        for flag, active in (
            ("--account", single is not None),
            ("--accounts", multi is not None),
            ("--group", group_id is not None),
            ("--all", all_flag),
        )
        if active
    ]
    if len(provided) > 1:
        raise CliError(
            "INVALID_SCOPE",
            f"account scope flags are mutually exclusive; got {', '.join(provided)}",
            exit_code=2,
            details={"flags": provided},
        )

    if single is not None:
        cleaned = str(single).strip()
        if not cleaned:
            raise CliError("INVALID_SCOPE", "--account must be non-empty", exit_code=2)
        return AccountScope(mode="account", accounts=(cleaned,))

    if multi is not None:
        parts = [item.strip() for item in str(multi).split(",") if item.strip()]
        deduped = tuple(dict.fromkeys(parts))
        if not deduped:
            raise CliError(
                "INVALID_SCOPE",
                "--accounts must contain at least one account ID",
                exit_code=2,
            )
        return AccountScope(mode="accounts", accounts=deduped)

    if group_id is not None:
        cleaned_group = str(group_id).strip()
        if not cleaned_group:
            raise CliError("INVALID_SCOPE", "--group must be non-empty", exit_code=2)
        group = service.account_group_service(price_fetcher=None).get_group(cleaned_group)["group"]
        members = tuple(str(acc) for acc in group.get("account_ids") or ())
        return AccountScope(mode="group", accounts=members, group_id=cleaned_group)

    storage = service.storage
    if getattr(storage, "backend_name", None) != "sqlite" or not hasattr(storage, "accounts"):
        raise CliError(
            "UNSUPPORTED_STORAGE_BACKEND",
            "listing accounts requires the SQLite primary storage backend",
            exit_code=1,
            status="unavailable",
        )
    rows = storage.accounts.list_accounts(include_archived=include_archived)
    account_ids = tuple(str(row["account_id"]) for row in rows)
    return AccountScope(mode="all", accounts=account_ids)


def _subtract_months(anchor: date, months: int) -> date:
    total_months = anchor.year * 12 + (anchor.month - 1) - months
    year, month_zero = divmod(total_months, 12)
    month = month_zero + 1
    day = min(anchor.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def resolve_time_scope(args: Any, *, as_of: Optional[date] = None) -> TimeScope:
    """Validate and resolve --date / --from / --to / --period flags."""
    raw_date = getattr(args, "exact_date", None)
    raw_from = getattr(args, "date_from", None)
    raw_to = getattr(args, "date_to", None)
    raw_period = getattr(args, "period", None)

    has_date = raw_date is not None
    has_range = raw_from is not None or raw_to is not None
    has_period = raw_period is not None

    if has_date and (has_range or has_period):
        raise CliError(
            "INVALID_DATE",
            "--date cannot be combined with --from, --to, or --period",
            exit_code=2,
        )
    if has_period and has_range:
        raise CliError(
            "INVALID_DATE",
            "--period cannot be combined with --from or --to",
            exit_code=2,
        )

    if has_date:
        parsed = parse_iso_date(raw_date, flag_name="--date")
        return TimeScope(mode="date", exact_date=parsed, start_date=parsed, end_date=parsed)

    if has_range:
        start = parse_iso_date(raw_from, flag_name="--from") if raw_from is not None else None
        end = parse_iso_date(raw_to, flag_name="--to") if raw_to is not None else None
        if start is not None and end is not None and start > end:
            raise CliError(
                "INVALID_DATE",
                f"--from ({start.isoformat()}) cannot be later than --to ({end.isoformat()})",
                exit_code=2,
                details={"from": start.isoformat(), "to": end.isoformat()},
            )
        return TimeScope(mode="range", start_date=start, end_date=end)

    if has_period:
        period = str(raw_period).strip().lower()
        if period not in VALID_PERIODS:
            raise CliError(
                "INVALID_DATE",
                f"unsupported --period {raw_period!r}; expected one of {', '.join(VALID_PERIODS)}",
                exit_code=2,
            )
        anchor = as_of or date.today()
        if period == "all":
            return TimeScope(mode="period", start_date=None, end_date=anchor, period=period)
        if period == "1d":
            start = anchor - timedelta(days=1)
        elif period == "1m":
            start = _subtract_months(anchor, 1)
        elif period == "3m":
            start = _subtract_months(anchor, 3)
        elif period == "6m":
            start = _subtract_months(anchor, 6)
        elif period == "1y":
            start = _subtract_months(anchor, 12)
        elif period == "mtd":
            start = date(anchor.year, anchor.month, 1)
        elif period == "ytd":
            start = date(anchor.year, 1, 1)
        else:  # pragma: no cover - guarded by VALID_PERIODS
            start = None
        return TimeScope(mode="period", start_date=start, end_date=anchor, period=period)

    return TimeScope(mode="none")
