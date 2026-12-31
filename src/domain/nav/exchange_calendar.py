"""Versioned official exchange trading calendars (CN/HK/US) and market close times.

Only explicitly verified calendar years (2024-2027) are included. Dates outside
the verified coverage interval fail closed as ``None`` (``calendar_out_of_coverage``)
and are never guessed as open or closed.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

COVERAGE_START = date(2024, 1, 1)
COVERAGE_END = date(2027, 12, 31)

CALENDAR_METADATA: dict[str, dict[str, Any]] = {
    "CN": {
        "exchange": "SSE/SZSE",
        "timezone": "Asia/Shanghai",
        "coverage_start": COVERAGE_START.isoformat(),
        "coverage_end": COVERAGE_END.isoformat(),
        "sources": (
            "SSE/SZSE 2024 holiday notice",
            "SSE/SZSE 2025 holiday notice",
            "SSE c_20251222_10802510 / SZSE 深证会〔2025〕481号 (2026: 19 weekday holidays, 242 trading days)",
            "SSE/SZSE 2026-12-23 official 2027 holiday notice (2027: 18 weekday holidays, 243 trading days)",
        ),
        "temporary_closure_note": "Scheduled holidays only; unscheduled emergency halts are not covered.",
    },
    "HK": {
        "exchange": "HKEX",
        "timezone": "Asia/Hong_Kong",
        "coverage_start": COVERAGE_START.isoformat(),
        "coverage_end": COVERAGE_END.isoformat(),
        "sources": (
            "HKEX / GovHK 2024-2027 trading & settlement calendars (incl. 2024-09-06 pre-SWT typhoon closure; SWT effective 2024-09-23)",
        ),
        "temporary_closure_note": "Includes confirmed 2024-09-06 typhoon closure; future unscheduled halts are not covered.",
    },
    "US": {
        "exchange": "NYSE/NASDAQ",
        "timezone": "America/New_York",
        "coverage_start": COVERAGE_START.isoformat(),
        "coverage_end": COVERAGE_END.isoformat(),
        "sources": (
            "NYSE/NASDAQ 2024-2027 holiday & early-close calendars (incl. 2025-01-09 National Day of Mourning)",
        ),
        "temporary_closure_note": "Includes confirmed 2025-01-09 closure; future unscheduled halts are not covered.",
    },
}

# Verified weekday holidays (Monday-Friday). Weekends are always closed across CN/HK/US.
_CN_WEEKDAY_HOLIDAYS: frozenset[date] = frozenset({
    # 2024 (SSE/SZSE)
    date(2024, 1, 1),
    date(2024, 2, 9), date(2024, 2, 12), date(2024, 2, 13), date(2024, 2, 14),
    date(2024, 2, 15), date(2024, 2, 16),
    date(2024, 4, 4), date(2024, 4, 5),
    date(2024, 5, 1), date(2024, 5, 2), date(2024, 5, 3),
    date(2024, 6, 10),
    date(2024, 9, 16), date(2024, 9, 17),
    date(2024, 10, 1), date(2024, 10, 2), date(2024, 10, 3), date(2024, 10, 4),
    date(2024, 10, 7),
    # 2025 (SSE/SZSE)
    date(2025, 1, 1),
    date(2025, 1, 28), date(2025, 1, 29), date(2025, 1, 30), date(2025, 1, 31),
    date(2025, 2, 3), date(2025, 2, 4),
    date(2025, 4, 4),
    date(2025, 5, 1), date(2025, 5, 2), date(2025, 5, 5),
    date(2025, 6, 2),
    date(2025, 10, 1), date(2025, 10, 2), date(2025, 10, 3), date(2025, 10, 6),
    date(2025, 10, 7), date(2025, 10, 8),
    # 2026 (SSE c_20251222_10802510 / SZSE 深证会〔2025〕481号: 19 weekday holidays)
    date(2026, 1, 1), date(2026, 1, 2),
    date(2026, 2, 16), date(2026, 2, 17), date(2026, 2, 18), date(2026, 2, 19),
    date(2026, 2, 20), date(2026, 2, 23),
    date(2026, 4, 6),
    date(2026, 5, 1), date(2026, 5, 4), date(2026, 5, 5),
    date(2026, 6, 19),
    date(2026, 9, 25),
    date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 5), date(2026, 10, 6),
    date(2026, 10, 7),
    # 2027 (SSE/SZSE 2026-12-23 official notice: 18 weekday holidays)
    date(2027, 1, 1),
    date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9), date(2027, 2, 10),
    date(2027, 2, 11), date(2027, 2, 12),
    date(2027, 4, 5),
    date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),
    date(2027, 6, 9),
    date(2027, 9, 15),
    date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5), date(2027, 10, 6),
    date(2027, 10, 7),
})

_HK_WEEKDAY_HOLIDAYS: frozenset[date] = frozenset({
    # 2024 (HKEX, incl. 2024-09-06 Super Typhoon Yagi pre-SWT full-day closure)
    date(2024, 1, 1),
    date(2024, 2, 12), date(2024, 2, 13),
    date(2024, 3, 29), date(2024, 4, 1), date(2024, 4, 4),
    date(2024, 5, 1), date(2024, 5, 15),
    date(2024, 6, 10),
    date(2024, 7, 1),
    date(2024, 9, 6),
    date(2024, 9, 18),
    date(2024, 10, 1), date(2024, 10, 11),
    date(2024, 12, 25), date(2024, 12, 26),
    # 2025 (HKEX)
    date(2025, 1, 1),
    date(2025, 1, 29), date(2025, 1, 30), date(2025, 1, 31),
    date(2025, 4, 4), date(2025, 4, 18), date(2025, 4, 21),
    date(2025, 5, 1), date(2025, 5, 5),
    date(2025, 7, 1),
    date(2025, 10, 1), date(2025, 10, 7), date(2025, 10, 29),
    date(2025, 12, 25), date(2025, 12, 26),
    # 2026 (HKEX)
    date(2026, 1, 1),
    date(2026, 2, 17), date(2026, 2, 18), date(2026, 2, 19),
    date(2026, 4, 3), date(2026, 4, 6), date(2026, 4, 7),
    date(2026, 5, 1), date(2026, 5, 25),
    date(2026, 6, 19),
    date(2026, 7, 1),
    date(2026, 10, 1), date(2026, 10, 19),
    date(2026, 12, 25),
    # 2027 (HKEX / GovHK: 13 weekday holidays)
    date(2027, 1, 1),
    date(2027, 2, 8), date(2027, 2, 9),
    date(2027, 3, 26), date(2027, 3, 29),
    date(2027, 4, 5),
    date(2027, 5, 13),
    date(2027, 6, 9),
    date(2027, 7, 1),
    date(2027, 9, 16),
    date(2027, 10, 1), date(2027, 10, 8),
    date(2027, 12, 27),
})

_US_WEEKDAY_HOLIDAYS: frozenset[date] = frozenset({
    # 2024 (NYSE/NASDAQ)
    date(2024, 1, 1), date(2024, 1, 15), date(2024, 2, 19),
    date(2024, 3, 29), date(2024, 5, 27), date(2024, 6, 19),
    date(2024, 7, 4), date(2024, 9, 2), date(2024, 11, 28),
    date(2024, 12, 25),
    # 2025 (NYSE/NASDAQ, incl. 2025-01-09 National Day of Mourning for Jimmy Carter)
    date(2025, 1, 1), date(2025, 1, 9), date(2025, 1, 20), date(2025, 2, 17),
    date(2025, 4, 18), date(2025, 5, 26), date(2025, 6, 19),
    date(2025, 7, 4), date(2025, 9, 1), date(2025, 11, 27),
    date(2025, 12, 25),
    # 2026 (NYSE/NASDAQ)
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16),
    date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26),
    date(2026, 12, 25),
    # 2027 (NYSE/NASDAQ: 10 weekday holidays)
    date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15),
    date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
    date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25),
    date(2027, 12, 24),
})

_HOLIDAYS_BY_MARKET: dict[str, frozenset[date]] = {
    "CN": _CN_WEEKDAY_HOLIDAYS,
    "HK": _HK_WEEKDAY_HOLIDAYS,
    "US": _US_WEEKDAY_HOLIDAYS,
}

# Verified half-day sessions (counted as OPEN trading days with earlier close times).
_HALF_DAYS_BY_MARKET: dict[str, frozenset[date]] = {
    "CN": frozenset(),
    "HK": frozenset({
        date(2024, 2, 9), date(2024, 12, 24), date(2024, 12, 31),
        date(2025, 1, 28), date(2025, 12, 24), date(2025, 12, 31),
        date(2026, 2, 16), date(2026, 12, 24), date(2026, 12, 31),
        date(2027, 2, 5), date(2027, 12, 24), date(2027, 12, 31),
    }),
    "US": frozenset({
        date(2024, 7, 3), date(2024, 11, 29), date(2024, 12, 24),
        date(2025, 7, 3), date(2025, 11, 28), date(2025, 12, 24),
        date(2026, 11, 27), date(2026, 12, 24),
        date(2027, 11, 26),
    }),
}

_MARKET_TIMEZONES: dict[str, ZoneInfo] = {
    "CN": ZoneInfo("Asia/Shanghai"),
    "HK": ZoneInfo("Asia/Hong_Kong"),
    "US": ZoneInfo("America/New_York"),
}

# Regular and half-day market close times PLUS settlement/data-publication buffer.
_CLOSE_CUTOFFS: dict[str, tuple[time, time]] = {
    # (regular_close_with_buffer, half_day_close_with_buffer)
    "CN": (time(15, 5), time(15, 5)),
    "HK": (time(16, 15), time(12, 25)),
    "US": (time(16, 15), time(13, 15)),
}


class StaticExchangeCalendarProvider:
    """Offline official CN/HK/US calendar provider with strict coverage bounds."""

    MARKETS = ("CN", "HK", "US")

    def __init__(
        self,
        *,
        coverage_start: date = COVERAGE_START,
        coverage_end: date = COVERAGE_END,
        holidays_by_market: Optional[Mapping[str, frozenset[date]]] = None,
        half_days_by_market: Optional[Mapping[str, frozenset[date]]] = None,
    ) -> None:
        self.coverage_start = coverage_start
        self.coverage_end = coverage_end
        self._holidays = dict(holidays_by_market or _HOLIDAYS_BY_MARKET)
        self._half_days = dict(half_days_by_market or _HALF_DAYS_BY_MARKET)

    def is_in_coverage(self, day: date) -> bool:
        return self.coverage_start <= day <= self.coverage_end

    def is_half_day(self, market: str, day: date) -> bool:
        return day in self._half_days.get(market, frozenset())

    def day_state(self, market: str, day: date) -> tuple[Optional[bool], Optional[str]]:
        if market not in self.MARKETS:
            raise ValueError(f"unsupported market: {market}")
        if day.weekday() >= 5:
            return False, None
        if not self.is_in_coverage(day):
            return None, "calendar_out_of_coverage"
        holidays = self._holidays.get(market, frozenset())
        return (day not in holidays), None

    def query_window(
        self,
        start: date,
        end: date,
        *,
        markets: Optional[Sequence[str]] = None,
    ) -> tuple[dict[str, Optional[dict[date, bool]]], dict[str, str]]:
        """Query ``[start, end]`` returning only verified booleans inside coverage."""
        target_markets = tuple(markets) if markets is not None else self.MARKETS
        results: dict[str, Optional[dict[date, bool]]] = {}
        errors: dict[str, str] = {}

        for market in target_markets:
            if market not in self.MARKETS:
                results[market] = None
                errors[market] = "calendar_out_of_coverage"
                continue
            day_map: dict[date, bool] = {}
            missing_end = False
            cur = start
            while cur <= end:
                state, err = self.day_state(market, cur)
                if state is None:
                    if cur == end:
                        missing_end = True
                        errors[market] = err or "calendar_out_of_coverage"
                else:
                    day_map[cur] = state
                cur += timedelta(days=1)
            if missing_end or end not in day_map:
                results[market] = None
                errors.setdefault(market, "calendar_out_of_coverage")
            else:
                results[market] = day_map
        return results, errors


def market_session_close_utc(
    market: str,
    nav_date: date,
    *,
    is_half_day: Optional[bool] = None,
) -> datetime:
    """Return the market close + buffer instant in UTC for ``nav_date``."""
    if market not in _MARKET_TIMEZONES:
        raise ValueError(f"unsupported market: {market}")
    zone = _MARKET_TIMEZONES[market]
    half = (
        bool(is_half_day)
        if is_half_day is not None
        else (nav_date in _HALF_DAYS_BY_MARKET.get(market, frozenset()))
    )
    regular_cutoff, half_cutoff = _CLOSE_CUTOFFS[market]
    local_close = datetime.combine(nav_date, half_cutoff if half else regular_cutoff, zone)
    return local_close.astimezone(timezone.utc)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(timezone.utc)
    return dt.astimezone(timezone.utc)


def is_market_session_closed(
    market: str,
    nav_date: date,
    now_utc: datetime,
    *,
    calendar: Any,
) -> dict[str, Any]:
    """Check whether ``market`` has completed its regular session for ``nav_date``."""
    if market not in _MARKET_TIMEZONES:
        raise ValueError(f"unsupported market: {market}")
    now = _ensure_utc(now_utc)
    explain_market = getattr(calendar, "explain_market", None)
    if callable(explain_market):
        info = explain_market(nav_date, market)
        market_open = info.get("market_open")
        upstream_error = info.get("upstream_error")
    else:
        provider = StaticExchangeCalendarProvider()
        market_open, upstream_error = provider.day_state(market, nav_date)

    if market_open is False:
        return {
            "market": market,
            "nav_date": nav_date.isoformat(),
            "market_open": False,
            "closed": True,
            "reason": "market_closed_day",
        }
    if market_open is None:
        return {
            "market": market,
            "nav_date": nav_date.isoformat(),
            "market_open": None,
            "closed": None,
            "reason": "calendar_unavailable",
            **({"upstream_error": upstream_error} if upstream_error else {}),
        }

    close_utc = market_session_close_utc(market, nav_date)
    closed = now >= close_utc
    return {
        "market": market,
        "nav_date": nav_date.isoformat(),
        "market_open": True,
        "closed": closed,
        "close_at_utc": close_utc.isoformat(),
        "close_at_bj": close_utc.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
        "now_utc": now.isoformat(),
        "reason": "session_closed" if closed else "market_session_open",
    }


class CalendarUnavailableError(RuntimeError):
    """Raised when official exchange calendar evidence is unavailable or out of coverage."""

    def __init__(self, message: str, *, market_errors: Optional[Mapping[str, str]] = None) -> None:
        super().__init__(message)
        self.market_errors: dict[str, str] = dict(market_errors or {})


class StaticExchangeCalendar:
    """Zero-I/O pure-domain calendar over verified official 2024-2027 CN/HK/US schedules."""

    is_verified: bool = True
    _window_days: int = 35

    def __init__(self, provider: Optional[StaticExchangeCalendarProvider] = None) -> None:
        self._provider = provider or StaticExchangeCalendarProvider()

    def explain_market(self, day: date, market: str) -> dict[str, Any]:
        mkt = str(market or "").strip().upper()
        state, err = self._provider.day_state(mkt, day)
        return {
            "market": mkt,
            "date": day.isoformat(),
            "market_open": state,
            "upstream_error": err,
            "source": "static_exchange_calendar",
        }

    def explain(self, day: date) -> dict[str, Any]:
        markets: dict[str, Optional[bool]] = {}
        errors: dict[str, str] = {}
        for mkt in ("CN", "HK", "US"):
            state, err = self._provider.day_state(mkt, day)
            markets[mkt] = state
            if state is None:
                errors[mkt] = err or "calendar_out_of_coverage"
        if any(v is True for v in markets.values()):
            return {
                "date": day.isoformat(),
                "business_day": True,
                "markets": markets,
                "source": "static_exchange_calendar",
            }
        if errors:
            raise CalendarUnavailableError(
                f"Static exchange calendar has no verified data for {day.isoformat()}",
                market_errors=errors,
            )
        return {
            "date": day.isoformat(),
            "business_day": False,
            "markets": markets,
            "source": "static_exchange_calendar",
        }


def markets_for_holdings(holdings: Sequence[Any]) -> tuple[str, ...]:
    """Derive the set of exchange markets held by an account's non-zero positions."""
    markets: set[str] = set()
    for holding in holdings:
        try:
            qty = float(getattr(holding, "quantity", 0) or 0)
        except (TypeError, ValueError):
            qty = 1.0
        if qty == 0:
            continue
        raw_type = getattr(holding, "asset_type", None)
        asset_type = str(getattr(raw_type, "value", raw_type) or "").strip().lower()
        asset_id = str(getattr(holding, "asset_id", "") or "").upper()
        currency = str(getattr(holding, "currency", "") or "").upper()
        if asset_type in {"a_stock", "exchange_fund", "otc_fund", "cn_fund", "fund"}:
            markets.add("CN")
        elif asset_type == "hk_stock":
            markets.add("HK")
        elif asset_type == "us_stock":
            markets.add("US")
        elif asset_type == "option":
            if asset_id.startswith("HK.") or currency == "HKD":
                markets.add("HK")
            elif asset_id.startswith("US.") or currency == "USD":
                markets.add("US")
        elif asset_type in {"cash", "mmf"}:
            continue
        else:
            if currency == "USD":
                markets.add("US")
            elif currency == "HKD":
                markets.add("HK")
            elif currency == "CNY":
                markets.add("CN")
    if not markets:
        return ("CN", "HK", "US")
    return tuple(sorted(markets))


def evaluate_account_markets_closed(
    nav_date: date,
    now_utc: datetime,
    *,
    markets: Sequence[str],
    calendar: Any,
) -> dict[str, Any]:
    """Verify every open market in ``markets`` has completed its session for ``nav_date``."""
    target_markets = tuple(markets) if markets else ("CN", "HK", "US")
    details: dict[str, dict[str, Any]] = {}
    open_markets: list[str] = []
    unknown_markets: list[str] = []

    for market in target_markets:
        check = is_market_session_closed(market, nav_date, now_utc, calendar=calendar)
        details[market] = check
        if check["closed"] is False:
            open_markets.append(market)
        elif check["closed"] is None:
            unknown_markets.append(market)

    if open_markets:
        all_closed: Optional[bool] = False
        reason = "not_due_market_open"
    elif unknown_markets:
        all_closed = None
        reason = "calendar_unavailable"
    else:
        all_closed = True
        reason = "all_markets_closed"

    return {
        "nav_date": nav_date.isoformat(),
        "all_closed": all_closed,
        "reason": reason,
        "open_markets": open_markets,
        "unknown_markets": unknown_markets,
        "markets": details,
    }


def prefetch_calendar_newest_first(
    calendar: Any,
    start_date: date,
    end_date: date,
    *,
    step_days: Optional[int] = None,
) -> None:
    """Warm up backward-looking batched calendar windows newest-first before ascending scans.

    Prevents ascending historical scans from repeatedly punching through 35-day
    backward OpenD windows (see LESSONS.md).
    """
    if end_date < start_date:
        return
    explain_fn = getattr(calendar, "explain", None)
    if not callable(explain_fn):
        return
    window_days = max(1, int(getattr(calendar, "_window_days", 35)))
    step = max(1, int(step_days)) if step_days is not None else (window_days + 1)
    cursor = end_date
    while cursor >= start_date:
        probe = cursor
        while probe >= start_date and probe.weekday() >= 5:
            probe -= timedelta(days=1)
        if probe < start_date:
            break
        try:
            explain_fn(probe)
        except Exception:
            # Never mask or fabricate calendar availability during prefetch;
            # per-day callers handle fail-closed reporting.
            return
        cursor = probe - timedelta(days=step)
    start_probe = start_date
    while start_probe <= end_date and start_probe.weekday() >= 5:
        start_probe += timedelta(days=1)
    if start_probe <= end_date:
        try:
            explain_fn(start_probe)
        except Exception:
            return
