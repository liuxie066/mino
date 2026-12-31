"""Business-day calendar for daily NAV jobs."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable, Optional, Sequence, Set

from src import config
from src.time_utils import bj_today

VALID_TRADE_DATE_TYPES = frozenset({"WHOLE", "MORNING", "AFTERNOON"})
DEFAULT_WINDOW_DAYS = 35
CALENDAR_FAILURE_REASONS = frozenset({
    "opend_rate_limited",
    "opend_sdk_unavailable",
    "opend_connection_failed",
    "opend_request_failed",
    "opend_malformed_response",
    "opend_out_of_window_date",
    "opend_query_exception",
    "opend_close_failed",
    "calendar_out_of_coverage",
})

_RATE_LIMIT_MARKERS = (
    "频率太高",
    "每30秒最多",
    "rate limit",
    "too many requests",
    "throttl",
    "frequency",
    "freq limit",
    "quota",
)
_CONNECTION_MARKERS = (
    "connect",
    "timeout",
    "timed out",
    "refused",
    "disconnect",
    "network",
    "socket",
    "broken pipe",
    "连接",
    "超时",
)


class TradingCalendarUnavailableError(RuntimeError):
    """Fail-closed error carrying the unconfirmed candidate date and sanitized causes."""

    def __init__(
        self,
        message: str,
        *,
        candidate_date: date,
        market_errors: Optional[dict[str, str]] = None,
    ) -> None:
        super().__init__(message)
        self.candidate_date = candidate_date
        self.market_errors = dict(market_errors or {})


def fork_operation_calendar(calendar: Any) -> Any:
    """Derive a fresh isolated calendar instance for one operation when supported."""
    fork = getattr(calendar, "new_operation_scope", None)
    if callable(fork):
        return fork()
    return calendar


def _parse_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()


def _parse_date_set(value: Any) -> Set[date]:
    if value in (None, ""):
        return set()
    if isinstance(value, str):
        raw_items: Iterable[Any] = [item.strip() for item in value.split(",")]
    elif isinstance(value, (list, tuple, set)):
        raw_items = value
    else:
        raw_items = [value]

    out: Set[date] = set()
    for item in raw_items:
        if item in (None, ""):
            continue
        out.add(_parse_date(item))
    return out


def _classify_calendar_failure(
    *,
    error_payload: Any = None,
    exc: Optional[BaseException] = None,
    connecting: bool = False,
) -> str:
    """Map upstream OpenD failures to a fixed sanitized diagnostic vocabulary."""
    if isinstance(exc, ImportError):
        return "opend_sdk_unavailable"
    raw_text = ""
    if error_payload is not None:
        raw_text = str(error_payload)
    elif exc is not None:
        raw_text = str(exc)
    lowered = raw_text.lower()
    if any(marker in lowered for marker in _RATE_LIMIT_MARKERS):
        return "opend_rate_limited"
    if (
        connecting
        or isinstance(exc, (ConnectionError, TimeoutError, OSError))
        or any(marker in lowered for marker in _CONNECTION_MARKERS)
    ):
        return "opend_connection_failed"
    if exc is not None:
        return "opend_query_exception"
    return "opend_request_failed"


def _parse_trading_days_window(
    rows: Any,
    *,
    start: date,
    end: date,
) -> tuple[Optional[dict[date, bool]], Optional[str]]:
    """Strictly validate a Futu request_trading_days window response."""
    if not isinstance(rows, list):
        return None, "opend_malformed_response"
    open_dates: set[date] = set()
    for row in rows:
        if not isinstance(row, dict):
            return None, "opend_malformed_response"
        raw_time = row.get("time")
        if not isinstance(raw_time, str) or len(raw_time) != 10:
            return None, "opend_malformed_response"
        try:
            row_date = date.fromisoformat(raw_time)
        except ValueError:
            return None, "opend_malformed_response"
        if row_date.isoformat() != raw_time:
            return None, "opend_malformed_response"
        if row_date < start or row_date > end:
            return None, "opend_out_of_window_date"
        trade_date_type = row.get("trade_date_type")
        if not isinstance(trade_date_type, str) or trade_date_type not in VALID_TRADE_DATE_TYPES:
            return None, "opend_malformed_response"
        open_dates.add(row_date)

    day_map: dict[date, bool] = {}
    cur = start
    while cur <= end:
        day_map[cur] = cur in open_dates
        cur += timedelta(days=1)
    return day_map, None


class BusinessCalendarService:
    """NAV calendar: any open CN, HK, or US market makes a business day."""

    MARKETS = ("CN", "HK", "US")
    DEFAULT_WINDOW_DAYS = DEFAULT_WINDOW_DAYS

    def __init__(
        self,
        *,
        holidays: Optional[Iterable[Any]] = None,
        market_days: Optional[Callable[[date], dict[str, Optional[bool]]]] = None,
        market_days_window: Optional[Callable[..., Any]] = None,
        window_days: int = DEFAULT_WINDOW_DAYS,
        calendar_source: Optional[str] = None,
        static_provider: Any = None,
    ):
        self.holidays = _parse_date_set(holidays)
        self._market_days = market_days
        self._market_days_window = market_days_window
        self._static_provider = static_provider
        self._window_days = max(0, int(window_days))
        self.calendar_source = calendar_source or (
            "futu_opend"
            if (market_days is not None or market_days_window is not None)
            else (
                "static_exchange_calendar"
                if static_provider is not None
                else "offline_holidays"
            )
        )
        self._market_cache: dict[str, dict[date, bool]] = {
            market: {} for market in self.MARKETS
        }
        self._last_market_errors: dict[str, str] = {}
        self._rate_limited_markets: dict[str, str] = {}

    @classmethod
    def from_static_exchange_calendar(cls) -> "BusinessCalendarService":
        """Create a verified offline CN/HK/US calendar bounded to known official years."""
        from src.domain.nav.exchange_calendar import StaticExchangeCalendarProvider

        provider = StaticExchangeCalendarProvider()
        return cls(
            market_days_window=provider.query_window,
            calendar_source="static_exchange_calendar",
            static_provider=provider,
        )

    @classmethod
    def from_static_with_opend_fallback(
        cls,
        *,
        allow_opend_fallback: bool = True,
    ) -> "BusinessCalendarService":
        """Prefer verified official static CN/HK/US calendar (zero OpenD RPC inside coverage)
        and fall back to OpenD ONLY for weekdays strictly outside static coverage bounds.

        OpenD fallback queries are clamped outside ``[coverage_start, coverage_end]``,
        never cache in-coverage dates, and OpenD rate-limit/error suppression NEVER
        affects in-coverage static table resolution."""
        from src.domain.nav.exchange_calendar import StaticExchangeCalendarProvider

        provider = StaticExchangeCalendarProvider()
        if not allow_opend_fallback:
            return cls(
                market_days_window=provider.query_window,
                calendar_source="static_exchange_calendar",
                static_provider=provider,
            )

        return cls(
            market_days_window=cls._futu_market_days_window,
            calendar_source="static_with_opend_fallback",
            static_provider=provider,
        )

    @classmethod
    def from_coverage_config(
        cls,
        *,
        storage: Any = None,
    ) -> "BusinessCalendarService":
        """Calendar for historical coverage scans: static-first (zero OpenD RPC across verified
        official years 2024-2027), falling back to OpenD only outside static bounds unless
        nav.calendar_source explicitly forces futu_opend or _futu_market_days is monkeypatched."""
        current_fn = getattr(cls._futu_market_days, "__func__", cls._futu_market_days)
        if current_fn is not _DEFAULT_FUTU_MARKET_DAYS_FUNC:
            return cls(market_days=cls._futu_market_days, calendar_source="futu_opend")

        raw_source = str(config.get("nav.calendar_source") or "").strip().lower()
        if raw_source in {"static", "exchange_static", "static_exchange_calendar"}:
            return cls.from_static_exchange_calendar()
        if raw_source in {"futu", "opend", "futu_opend"}:
            return cls(
                market_days_window=cls._futu_market_days_window,
                calendar_source="futu_opend",
            )
        futu_profiles = dict(config.get("futu.profiles") or {})
        opend_enabled = config.get("futu.opend.enabled", True)
        allow_fallback = (
            bool(futu_profiles)
            and opend_enabled is not False
        )
        return cls.from_static_with_opend_fallback(allow_opend_fallback=allow_fallback)

    @classmethod
    def from_config(cls) -> "BusinessCalendarService":
        current_fn = getattr(cls._futu_market_days, "__func__", cls._futu_market_days)
        if current_fn is not _DEFAULT_FUTU_MARKET_DAYS_FUNC:
            return cls(market_days=cls._futu_market_days, calendar_source="futu_opend")

        raw_source = str(config.get("nav.calendar_source") or "").strip().lower()
        if raw_source in {"static", "exchange_static", "static_exchange_calendar"}:
            return cls.from_static_exchange_calendar()
        if raw_source in {"futu", "opend", "futu_opend"}:
            return cls(
                market_days_window=cls._futu_market_days_window,
                calendar_source="futu_opend",
            )
        futu_profiles = dict(config.get("futu.profiles") or {})
        opend_enabled = config.get("futu.opend.enabled", True)
        if not futu_profiles and (
            raw_source == "auto" or opend_enabled is False
        ):
            return cls.from_static_exchange_calendar()
        return cls(
            market_days_window=cls._futu_market_days_window,
            calendar_source="futu_opend",
        )

    def new_operation_scope(self) -> "BusinessCalendarService":
        """Create a fresh isolated instance for a single operation without mutating self."""
        return type(self)(
            holidays=self.holidays,
            market_days=self._market_days,
            market_days_window=self._market_days_window,
            window_days=self._window_days,
            calendar_source=self.calendar_source,
            static_provider=self._static_provider,
        )

    def clear_cache(self) -> None:
        """Discard in-instance cache and rate-limit suppression so retries fetch fresh evidence."""
        for market in self.MARKETS:
            self._market_cache[market].clear()
        self._last_market_errors.clear()
        self._rate_limited_markets.clear()

    def last_market_error(self, market: str) -> Optional[str]:
        """Return the latest sanitized failure code for a market, if unavailable."""
        return self._last_market_errors.get(market)

    @classmethod
    def _futu_market_days_window(
        cls,
        start: date,
        end: date,
        *,
        markets: Optional[Sequence[str]] = None,
    ) -> tuple[dict[str, Optional[dict[date, bool]]], dict[str, str]]:
        target_markets = tuple(markets) if markets is not None else cls.MARKETS
        if not target_markets:
            return {}, {}
        try:
            try:
                import futu as sdk
            except ImportError:
                import moomoo as sdk
        except Exception:
            reason = "opend_sdk_unavailable"
            return (
                {market: None for market in target_markets},
                {market: reason for market in target_markets},
            )

        try:
            ctx = sdk.OpenQuoteContext(
                host=config.get("futu.opend.host", "127.0.0.1"),
                port=int(config.get("futu.opend.port", 11111)),
            )
        except Exception as exc:
            reason = _classify_calendar_failure(exc=exc, connecting=True)
            return (
                {market: None for market in target_markets},
                {market: reason for market in target_markets},
            )

        results: dict[str, Optional[dict[date, bool]]] = {}
        errors: dict[str, str] = {}
        close_failed = False
        try:
            for market in target_markets:
                try:
                    ret, rows = ctx.request_trading_days(
                        market=getattr(sdk.TradeDateMarket, market),
                        start=start.isoformat(),
                        end=end.isoformat(),
                    )
                    if ret != sdk.RET_OK:
                        results[market] = None
                        errors[market] = _classify_calendar_failure(error_payload=rows)
                        continue
                    day_map, err = _parse_trading_days_window(rows, start=start, end=end)
                    results[market] = day_map
                    if err is not None:
                        errors[market] = err
                except Exception as exc:
                    results[market] = None
                    errors[market] = _classify_calendar_failure(exc=exc)
        finally:
            try:
                ctx.close()
            except Exception:
                close_failed = True
        if close_failed:
            for market in target_markets:
                results[market] = None
                errors.setdefault(market, "opend_close_failed")
        return results, errors

    @classmethod
    def _futu_market_days(cls, day: date) -> dict[str, Optional[bool]]:
        results, _ = cls._futu_market_days_window(day, day)
        return {
            market: (None if day_map is None else day_map.get(day))
            for market, day_map in results.items()
        }

    def _resolve_markets(
        self,
        day: date,
        *,
        markets: Optional[Sequence[str]] = None,
    ) -> tuple[dict[str, Optional[bool]], dict[str, str]]:
        target_markets = tuple(markets) if markets is not None else self.MARKETS

        # Static-first authoritative short-circuit: in-coverage dates ALWAYS resolve directly
        # from the verified static exchange calendar with ZERO OpenD RPC, ZERO OpenD cache
        # pollution, and ZERO interference from OpenD rate-limit suppression on out-of-coverage dates.
        if self._static_provider is not None and self._static_provider.is_in_coverage(day):
            resolved_static: dict[str, Optional[bool]] = {}
            errors_static: dict[str, str] = {}
            for market in target_markets:
                state, err = self._static_provider.day_state(market, day)
                resolved_static[market] = state
                if state is not None:
                    self._last_market_errors.pop(market, None)
                elif err:
                    errors_static[market] = err
                    self._last_market_errors[market] = err
            return resolved_static, errors_static

        if self._market_days_window is not None:
            errors: dict[str, str] = {}
            missing_to_fetch: list[str] = []
            for market in target_markets:
                if day in self._market_cache[market]:
                    continue
                if market in self._rate_limited_markets:
                    reason = self._rate_limited_markets[market]
                    errors[market] = reason
                    self._last_market_errors[market] = reason
                    continue
                missing_to_fetch.append(market)

            if missing_to_fetch:
                window_start = day - timedelta(days=self._window_days)
                if (
                    self._static_provider is not None
                    and day > self._static_provider.coverage_end
                ):
                    # Clamp OpenD fallback window strictly AFTER static coverage_end so
                    # out-of-coverage fallback never requests or caches in-coverage dates.
                    window_start = max(
                        window_start,
                        self._static_provider.coverage_end + timedelta(days=1),
                    )
                fetched = self._market_days_window(window_start, day, markets=missing_to_fetch)
                if isinstance(fetched, tuple) and len(fetched) == 2:
                    window_results, fetch_errors = fetched
                else:
                    window_results, fetch_errors = fetched, {}
                window_results = window_results if isinstance(window_results, dict) else {}
                fetch_errors = fetch_errors if isinstance(fetch_errors, dict) else {}
                for market in missing_to_fetch:
                    day_map = window_results.get(market)
                    if (
                        isinstance(day_map, dict)
                        and day in day_map
                        and isinstance(day_map[day], bool)
                        and all(
                            isinstance(k, date)
                            and window_start <= k <= day
                            and isinstance(v, bool)
                            for k, v in day_map.items()
                        )
                    ):
                        if self._static_provider is not None:
                            filtered_map = {
                                k: v
                                for k, v in day_map.items()
                                if not self._static_provider.is_in_coverage(k)
                            }
                            self._market_cache[market].update(filtered_map)
                        else:
                            self._market_cache[market].update(day_map)
                        self._last_market_errors.pop(market, None)
                    else:
                        err = fetch_errors.get(market)
                        if isinstance(err, str) and err in CALENDAR_FAILURE_REASONS:
                            errors[market] = err
                            self._last_market_errors[market] = err
                            if err == "opend_rate_limited":
                                self._rate_limited_markets[market] = err
                        else:
                            self._last_market_errors.pop(market, None)
            resolved = {
                market: self._market_cache[market].get(day)
                for market in target_markets
            }
            return resolved, errors

        assert self._market_days is not None
        missing = [
            market for market in target_markets if day not in self._market_cache[market]
        ]
        if missing:
            fetched = self._market_days(day)
            fetched_map = fetched if isinstance(fetched, dict) else {}
            for market in self.MARKETS:
                val = fetched_map.get(market)
                if isinstance(val, bool):
                    self._market_cache[market][day] = val
                    self._last_market_errors.pop(market, None)
                else:
                    self._market_cache[market].pop(day, None)
        resolved = {
            market: self._market_cache[market].get(day)
            for market in target_markets
        }
        return resolved, {}

    def previous_business_day(self, *, before: Optional[Any] = None) -> date:
        base_date = _parse_date(before) if before is not None else bj_today()
        candidate = base_date - timedelta(days=1)
        for _ in range(366):
            if self.is_business_day(candidate):
                return candidate
            candidate -= timedelta(days=1)
        raise ValueError("no business day found within one year before run date")

    def default_nav_date(self, *, run_date: Optional[Any] = None) -> date:
        base_date = _parse_date(run_date) if run_date is not None else bj_today()
        return self.previous_business_day(before=base_date)

    def is_business_day(self, value: Any) -> bool:
        return self.explain(value)["business_day"]

    def explain_market(self, value: Any, market: str) -> dict[str, Any]:
        """Query trading-day state for a single market without polling unrelated markets."""
        if market not in self.MARKETS:
            raise ValueError(f"unsupported market: {market}")
        d = _parse_date(value)
        if d.weekday() >= 5:
            return {
                "date": d.isoformat(),
                "market": market,
                "reason": "weekend",
                "market_open": False,
            }
        if self._market_days_window is not None or self._market_days is not None:
            markets, market_errors = self._resolve_markets(d, markets=(market,))
            state = markets.get(market)
            payload: dict[str, Any] = {
                "date": d.isoformat(),
                "market": market,
                "market_open": state,
                "reason": (
                    "market_open"
                    if state is True
                    else ("market_closed" if state is False else "calendar_unavailable")
                ),
            }
            if state is None and market in market_errors:
                payload["upstream_error"] = market_errors[market]
            return payload
        return {
            "date": d.isoformat(),
            "market": market,
            "market_open": None,
            "reason": "calendar_unavailable",
        }

    @property
    def is_verified(self) -> bool:
        return (
            self._market_days_window is not None
            or self._market_days is not None
            or self._static_provider is not None
        )

    def explain(self, value: Any) -> dict:
        d = _parse_date(value)
        if d.weekday() >= 5:
            return {"business_day": False, "reason": "weekend", "date": d.isoformat()}
        if self.is_verified:
            markets, market_errors = self._resolve_markets(d)
            if any(markets.get(market) is True for market in self.MARKETS):
                payload: dict[str, Any] = {
                    "business_day": True,
                    "reason": "market_open",
                    "date": d.isoformat(),
                    "markets": markets,
                }
                if market_errors:
                    payload["market_errors"] = market_errors
                return payload
            if any(markets.get(market) is not False for market in self.MARKETS):
                failed_errors = {
                    market: market_errors[market]
                    for market in self.MARKETS
                    if markets.get(market) is None and market in market_errors
                }
                detail_parts = [
                    f"{market}:{reason}"
                    for market, reason in failed_errors.items()
                ]
                suffix = f" ({', '.join(detail_parts)})" if detail_parts else ""
                raise TradingCalendarUnavailableError(
                    f"trading calendar unavailable for {d.isoformat()}{suffix}",
                    candidate_date=d,
                    market_errors=failed_errors,
                )
            return {
                "business_day": False,
                "reason": "all_markets_closed",
                "date": d.isoformat(),
                "markets": markets,
            }
        if d in self.holidays:
            return {"business_day": False, "reason": "holiday", "date": d.isoformat()}
        return {"business_day": True, "reason": "business_day", "date": d.isoformat()}


_DEFAULT_FUTU_MARKET_DAYS_FUNC = BusinessCalendarService._futu_market_days.__func__


def resolve_coverage_calendar(
    calendar: Any = None,
    *,
    storage: Any = None,
) -> Any:
    """Resolve an operation-safe calendar for historical NAV coverage scans.

    Under default config (no explicit ``nav.calendar_source=futu_opend`` and no
    monkeypatched ``_futu_market_days``), replaces the default raw OpenD calendar
    with static-first (2024-2027) + on-demand OpenD fallback so multi-year scans
    never exhaust OpenD's 30 req / 30s rate limit. Preserves custom test doubles,
    explicit ``futu_opend`` config, and already-static calendars unchanged.
    """
    if calendar is None:
        return BusinessCalendarService.from_coverage_config(storage=storage)
    current_fn = getattr(
        BusinessCalendarService._futu_market_days,
        "__func__",
        BusinessCalendarService._futu_market_days,
    )
    if current_fn is not _DEFAULT_FUTU_MARKET_DAYS_FUNC:
        return calendar
    raw_source = str(config.get("nav.calendar_source") or "").strip().lower()
    if raw_source in {"futu", "opend", "futu_opend"}:
        return calendar
    if (
        isinstance(calendar, BusinessCalendarService)
        and calendar.calendar_source == "futu_opend"
        and calendar._market_days is None
        and calendar._market_days_window == BusinessCalendarService._futu_market_days_window
    ):
        return BusinessCalendarService.from_coverage_config(storage=storage)
    return calendar
