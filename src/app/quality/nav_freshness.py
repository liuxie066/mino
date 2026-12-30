"""Offline schedule-aware NAV freshness evaluation for PM quality status."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src import config
from src.app.business_calendar_service import BusinessCalendarService

_BEIJING = ZoneInfo("Asia/Shanghai")
_GRACE = timedelta(minutes=15)
_NAV_TRIGGER_TIME = time(8, 10)
_NAV_SCHEDULE_WEEKDAYS = frozenset({0, 1, 2, 3, 4, 5})  # Mon..Sat


class OfflineHolidayConfigError(ValueError):
    """Raised when local nav.holidays / calendar.holidays configuration is invalid."""


@dataclass(frozen=True)
class NavScheduleWindow:
    """Latest completed Mon..Sat 08:10 Asia/Shanghai (+15m grace) daily NAV window."""

    run_day: date
    required_trigger_at_utc: datetime
    expected_by_utc: datetime
    grace_seconds: float = _GRACE.total_seconds()


@dataclass(frozen=True)
class NavFreshness:
    """Offline freshness decision for an account's latest persisted NAV record."""

    status: str
    reason_code: str
    latest_nav_date: date | None
    expected_nav_date: date | None
    required_trigger_at_utc: datetime
    expected_by_utc: datetime
    observed_at_utc: datetime | None
    age_seconds: float | None
    grace_seconds: float = _GRACE.total_seconds()

    @property
    def current(self) -> bool:
        return self.status == "fresh"

    def as_payload(self, *, fallback_observed_at_utc: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status,
            "observed_at_utc": (
                _iso(self.observed_at_utc)
                if self.observed_at_utc is not None
                else fallback_observed_at_utc
            ),
            "expected_by_utc": _iso(self.expected_by_utc),
            "grace_seconds": self.grace_seconds,
        }
        if self.age_seconds is not None:
            payload["age_seconds"] = self.age_seconds
        return payload


def _parse_strict_holiday_date(value: Any, *, key: str) -> date:
    if isinstance(value, (bool, datetime)):
        raise OfflineHolidayConfigError(
            f"invalid holiday entry in {key}: expected YYYY-MM-DD string or date, got {type(value).__name__}"
        )
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise OfflineHolidayConfigError(
            f"invalid holiday entry in {key}: expected YYYY-MM-DD string or date, got {type(value).__name__}"
        )
    text = value.strip()
    if len(text) != 10:
        raise OfflineHolidayConfigError(
            f"invalid holiday date in {key}: {text!r} (expected strict YYYY-MM-DD)"
        )
    try:
        parsed = date.fromisoformat(text)
    except ValueError as exc:
        raise OfflineHolidayConfigError(
            f"invalid holiday date in {key}: {text!r} (expected strict YYYY-MM-DD)"
        ) from exc
    if parsed.isoformat() != text:
        raise OfflineHolidayConfigError(
            f"invalid holiday date in {key}: {text!r} (expected strict YYYY-MM-DD)"
        )
    return parsed


def parse_holiday_collection(raw: Any, *, key: str = "nav.holidays") -> set[date]:
    """Strictly parse a holiday setting (list/tuple/set or comma-separated YYYY-MM-DD string)."""
    if raw is None or raw == "":
        return set()
    parsed: set[date] = set()
    if isinstance(raw, str):
        for part in raw.split(","):
            token = part.strip()
            if token:
                parsed.add(_parse_strict_holiday_date(token, key=key))
        return parsed
    if isinstance(raw, (list, tuple, set)):
        for item in raw:
            if item is None or (isinstance(item, str) and not item.strip()):
                continue
            parsed.add(_parse_strict_holiday_date(item, key=key))
        return parsed
    raise OfflineHolidayConfigError(
        f"invalid {key} configuration: expected list or comma-separated YYYY-MM-DD string, "
        f"got {type(raw).__name__}"
    )


def parse_configured_holidays() -> set[date]:
    """Strictly parse configured nav.holidays / calendar.holidays without silent truncation."""
    parsed: set[date] = set()
    for key in ("nav.holidays", "calendar.holidays"):
        parsed.update(parse_holiday_collection(config.get(key), key=key))
    return parsed


def load_offline_nav_calendar() -> BusinessCalendarService:
    """Build a strictly offline calendar from local configured holidays only.

    Never invokes ``BusinessCalendarService.from_config()`` or OpenD.
    Raises ``OfflineHolidayConfigError`` on invalid local holiday configuration.
    """
    return BusinessCalendarService(holidays=parse_configured_holidays())


def latest_required_nav_window(now: datetime) -> NavScheduleWindow:
    """Return the latest Mon..Sat 08:10 Asia/Shanghai window whose 15m grace has elapsed."""
    normalized_now = _as_utc(now)
    local_now = normalized_now.astimezone(_BEIJING)
    candidates: list[NavScheduleWindow] = []
    for days_ago in range(9):
        day = local_now.date() - timedelta(days=days_ago)
        if day.weekday() not in _NAV_SCHEDULE_WEEKDAYS:
            continue
        trigger_local = datetime.combine(day, _NAV_TRIGGER_TIME, tzinfo=_BEIJING)
        deadline_local = trigger_local + _GRACE
        if deadline_local <= local_now:
            candidates.append(
                NavScheduleWindow(
                    run_day=day,
                    required_trigger_at_utc=trigger_local.astimezone(UTC),
                    expected_by_utc=deadline_local.astimezone(UTC),
                )
            )
    if not candidates:
        raise RuntimeError("no daily NAV schedule window found")
    return max(candidates, key=lambda item: item.expected_by_utc)


def nav_observed_at_utc(details: Mapping[str, Any] | None) -> datetime | None:
    """Extract the best available tz-aware observation timestamp from NAV details."""
    if not isinstance(details, Mapping):
        return None
    valuation_quality = details.get("valuation_quality")
    if isinstance(valuation_quality, Mapping):
        parsed = _parse_utc(valuation_quality.get("observed_at_utc"))
        if parsed is not None:
            return parsed
    finality = details.get("finality")
    if isinstance(finality, Mapping):
        parsed = _parse_utc(finality.get("valuation_as_of"))
        if parsed is not None:
            return parsed
    return None


def invalid_calendar_nav_freshness(
    latest_nav_date: Any,
    *,
    now: datetime,
    observed_at_utc: Any = None,
) -> NavFreshness:
    """Return a fail-closed freshness result anchored to the current 08:25 CST window."""
    normalized_now = _as_utc(now)
    window = latest_required_nav_window(normalized_now)
    parsed_date = _parse_nav_date(latest_nav_date)
    parsed_observed = _parse_utc(observed_at_utc)
    age_seconds = (
        max(0.0, (normalized_now - parsed_observed).total_seconds())
        if parsed_observed is not None
        else None
    )
    return NavFreshness(
        status="unknown",
        reason_code="NAV_CALENDAR_CONFIG_INVALID",
        latest_nav_date=parsed_date,
        expected_nav_date=None,
        required_trigger_at_utc=window.required_trigger_at_utc,
        expected_by_utc=window.expected_by_utc,
        observed_at_utc=parsed_observed,
        age_seconds=age_seconds,
    )


def evaluate_nav_freshness(
    latest_nav_date: Any,
    *,
    now: datetime,
    observed_at_utc: Any = None,
    holidays: Iterable[Any] | None = None,
    calendar: BusinessCalendarService | None = None,
) -> NavFreshness:
    """Evaluate latest persisted NAV date against the offline 08:10+15m schedule window."""
    normalized_now = _as_utc(now)
    local_today = normalized_now.astimezone(_BEIJING).date()
    window = latest_required_nav_window(normalized_now)

    if calendar is not None:
        offline_cal = calendar
    elif holidays is not None:
        validated_holidays = (
            parse_holiday_collection(holidays, key="holidays")
            if isinstance(holidays, (str, list, tuple, set))
            else parse_holiday_collection(list(holidays), key="holidays")
        )
        offline_cal = BusinessCalendarService(holidays=validated_holidays)
    else:
        offline_cal = load_offline_nav_calendar()

    expected_nav_date = offline_cal.previous_business_day(before=window.run_day)
    parsed_date = _parse_nav_date(latest_nav_date)
    parsed_observed = _parse_utc(observed_at_utc)

    if parsed_date is None:
        return NavFreshness(
            status="unknown",
            reason_code="NAV_EVIDENCE_MISSING",
            latest_nav_date=None,
            expected_nav_date=expected_nav_date,
            required_trigger_at_utc=window.required_trigger_at_utc,
            expected_by_utc=window.expected_by_utc,
            observed_at_utc=None,
            age_seconds=None,
        )

    age_seconds = (
        max(0.0, (normalized_now - parsed_observed).total_seconds())
        if parsed_observed is not None
        else None
    )

    if parsed_date > local_today:
        return NavFreshness(
            status="unknown",
            reason_code="NAV_EVIDENCE_CLOCK_SKEW",
            latest_nav_date=parsed_date,
            expected_nav_date=expected_nav_date,
            required_trigger_at_utc=window.required_trigger_at_utc,
            expected_by_utc=window.expected_by_utc,
            observed_at_utc=parsed_observed,
            age_seconds=0.0 if parsed_observed is not None else None,
        )

    if parsed_date < expected_nav_date:
        return NavFreshness(
            status="stale",
            reason_code="NAV_EVIDENCE_STALE",
            latest_nav_date=parsed_date,
            expected_nav_date=expected_nav_date,
            required_trigger_at_utc=window.required_trigger_at_utc,
            expected_by_utc=window.expected_by_utc,
            observed_at_utc=parsed_observed,
            age_seconds=age_seconds,
        )

    return NavFreshness(
        status="fresh",
        reason_code="NAV_EVIDENCE_CURRENT",
        latest_nav_date=parsed_date,
        expected_nav_date=expected_nav_date,
        required_trigger_at_utc=window.required_trigger_at_utc,
        expected_by_utc=window.expected_by_utc,
        observed_at_utc=parsed_observed,
        age_seconds=age_seconds,
    )


def _parse_nav_date(value: Any) -> date | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    if len(text) == 10:
        try:
            parsed = date.fromisoformat(text)
        except ValueError:
            return None
        return parsed if parsed.isoformat() == text else None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _parse_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return None
        return value.astimezone(UTC)
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("quality clock must be timezone-aware")
    return value.astimezone(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")
