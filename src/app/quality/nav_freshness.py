"""Offline schedule-aware NAV freshness evaluation for PM quality status."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
import re
from typing import Any
from zoneinfo import ZoneInfo

from src.app.business_calendar_service import (
    BusinessCalendarService,
    TradingCalendarUnavailableError,
)
from src.domain.nav.exchange_calendar import CalendarUnavailableError

_BEIJING = ZoneInfo("Asia/Shanghai")
_GRACE = timedelta(minutes=15)
_NAV_TRIGGER_TIME = time(8, 10)
_NAV_SCHEDULE_WEEKDAYS = frozenset({0, 1, 2, 3, 4, 5})  # Mon..Sat
_NAV_EVIDENCE_DATE_RE = re.compile(r"^pm-nav-.+-(\d{4}-\d{2}-\d{2})$")
_FRESHNESS_STALE_OR_CAL_REASONS = frozenset({
    "NAV_EVIDENCE_STALE",
    "NAV_CALENDAR_CONFIG_INVALID",
})
_FRESHNESS_STALE_OR_CAL_BLOCKERS = frozenset({
    "nav_freshness:stale",
    "nav_freshness:calendar_config_invalid",
})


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
    calendar_error: str | None = None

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


@dataclass(frozen=True)
class ArtifactNavReevaluation:
    """Result of pure-local static-calendar re-evaluation of a persisted pm.nav dataset."""

    dataset: dict[str, Any]
    calendar_verified: bool
    freshness: NavFreshness | None = None
    reevaluated: bool = False


def load_offline_nav_calendar() -> BusinessCalendarService:
    """Return the authoritative offline static CN/HK/US exchange calendar.

    Never invokes ``BusinessCalendarService.from_config()``, OpenD, or network I/O.
    Dates outside the verified static coverage interval fail closed with
    ``TradingCalendarUnavailableError``.
    """
    return BusinessCalendarService.from_static_exchange_calendar()


def _static_provider(calendar: Any) -> Any:
    return getattr(calendar, "_static_provider", None)


def check_static_calendar_coverage(
    calendar: Any,
    day: date,
    *,
    role: str = "date",
) -> str | None:
    """Return an error message when a static-backed calendar does not cover ``day``."""
    provider = _static_provider(calendar)
    if provider is None:
        return None
    if not provider.is_in_coverage(day):
        return (
            f"static trading calendar out of coverage for {role} {day.isoformat()} "
            f"(verified range {provider.coverage_start.isoformat()}.."
            f"{provider.coverage_end.isoformat()}; calendar_out_of_coverage)"
        )
    return None


def resolve_expected_nav_date_strict(
    calendar: Any,
    *,
    run_day: date,
) -> date:
    """Resolve the previous business day before ``run_day`` with strict static coverage checks.

    For static-backed calendars, verifies ``run_day`` AND every day inspected during backward
    traversal (including weekends, never skipping out-of-coverage weekends before bounds checks).
    """
    run_err = check_static_calendar_coverage(calendar, run_day, role="run_day")
    if run_err is not None:
        raise TradingCalendarUnavailableError(
            run_err,
            candidate_date=run_day,
            market_errors={m: "calendar_out_of_coverage" for m in ("CN", "HK", "US")},
        )
    provider = _static_provider(calendar)
    if provider is not None:
        if run_day == date.min:
            raise TradingCalendarUnavailableError(
                f"no business day before {run_day.isoformat()}",
                candidate_date=run_day,
            )
        candidate = run_day - timedelta(days=1)
        for _ in range(366):
            cand_err = check_static_calendar_coverage(
                calendar, candidate, role="candidate_date"
            )
            if cand_err is not None:
                raise TradingCalendarUnavailableError(
                    cand_err,
                    candidate_date=candidate,
                    market_errors={
                        m: "calendar_out_of_coverage" for m in ("CN", "HK", "US")
                    },
                )
            if calendar.is_business_day(candidate):
                return candidate
            if candidate == date.min:
                break
            candidate -= timedelta(days=1)
        raise TradingCalendarUnavailableError(
            f"no business day found within one year before {run_day.isoformat()}",
            candidate_date=run_day,
        )
    return calendar.previous_business_day(before=run_day)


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
    error: str | None = None,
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
        calendar_error=error,
    )


def evaluate_nav_freshness(
    latest_nav_date: Any,
    *,
    now: datetime,
    observed_at_utc: Any = None,
    calendar: BusinessCalendarService | None = None,
) -> NavFreshness:
    """Evaluate latest persisted NAV date against the offline 08:10+15m schedule window."""
    normalized_now = _as_utc(now)
    local_today = normalized_now.astimezone(_BEIJING).date()
    window = latest_required_nav_window(normalized_now)

    offline_cal = calendar if calendar is not None else load_offline_nav_calendar()
    try:
        expected_nav_date = resolve_expected_nav_date_strict(
            offline_cal,
            run_day=window.run_day,
        )
    except (TradingCalendarUnavailableError, CalendarUnavailableError) as exc:
        return invalid_calendar_nav_freshness(
            latest_nav_date,
            now=normalized_now,
            observed_at_utc=observed_at_utc,
            error=str(exc),
        )

    parsed_date = _parse_nav_date(latest_nav_date)
    parsed_observed = _parse_utc(observed_at_utc)

    if parsed_date is not None:
        latest_cov_err = check_static_calendar_coverage(
            offline_cal, parsed_date, role="latest_nav_date"
        )
        if latest_cov_err is not None:
            return invalid_calendar_nav_freshness(
                parsed_date,
                now=normalized_now,
                observed_at_utc=observed_at_utc,
                error=latest_cov_err,
            )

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


def _extract_artifact_latest_nav_date(
    ds: Mapping[str, Any],
) -> tuple[date | None, bool, bool]:
    """Return ``(parsed_date, explicitly_null, has_evidence)`` from a pm.nav dataset."""
    ext = ds.get("extensions")
    pm_ext = ext.get("pm") if isinstance(ext, Mapping) else None
    if isinstance(pm_ext, Mapping) and "latest_nav_date" in pm_ext:
        raw = pm_ext.get("latest_nav_date")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None, True, True
        parsed = _parse_nav_date(raw)
        return parsed, False, parsed is not None
    refs = ds.get("evidence_refs")
    if isinstance(refs, list):
        for ref in refs:
            if not isinstance(ref, Mapping):
                continue
            match = _NAV_EVIDENCE_DATE_RE.fullmatch(str(ref.get("evidence_id") or "").strip())
            if match:
                parsed = _parse_nav_date(match.group(1))
                if parsed is not None:
                    return parsed, False, True
    return None, False, False


def _set_first_check(
    updated: dict[str, Any],
    *,
    status: str,
    severity: str,
    reason_code: str,
    message: str,
) -> None:
    checks = updated.get("checks")
    if isinstance(checks, list) and checks and isinstance(checks[0], dict):
        checks[0]["status"] = status
        checks[0]["severity"] = severity
        checks[0]["reason_code"] = reason_code
        checks[0]["message"] = message
    else:
        updated["checks"] = [
            {
                "check_id": "PM-NAV-001",
                "status": status,
                "severity": severity,
                "reason_code": reason_code,
                "message": message,
            }
        ]


def _ensure_pm_ext(updated: dict[str, Any]) -> dict[str, Any]:
    ext = updated.get("extensions")
    if not isinstance(ext, dict):
        ext = {}
        updated["extensions"] = ext
    pm_ext = ext.get("pm")
    if not isinstance(pm_ext, dict):
        pm_ext = {}
        ext["pm"] = pm_ext
    return pm_ext


def reevaluate_artifact_nav_dataset(
    ds: Mapping[str, Any],
    *,
    artifact_observed_at: Any = None,
    sibling_datasets: Sequence[Mapping[str, Any]] = (),
    calendar: BusinessCalendarService | None = None,
) -> ArtifactNavReevaluation:
    """Re-evaluate a persisted ``pm.nav`` artifact dataset strictly locally using static calendar.

    - Never triggers online refresh or OpenD calls.
    - When required observation time or ``latest_nav_date`` is missing, refuses to claim
      ``calendar_verified=True`` (still catches out-of-coverage observation windows).
    - Upgrades stale legacy-trusted artifacts to ``untrusted`` / ``NAV_EVIDENCE_STALE``.
    - Clears false-positive ``NAV_EVIDENCE_STALE`` from legacy holiday artifacts ONLY when
      no other quality blockers exist, preserving all non-freshness blockers intact.
    - Fails closed with ``NAV_CALENDAR_CONFIG_INVALID`` and ``calendar_verified=False``
      whenever the window day, traversed days, or ``latest_nav_date`` are out of coverage.
    """
    updated = deepcopy(dict(ds))
    cal = calendar if calendar is not None else load_offline_nav_calendar()
    obs_dt = _parse_utc(ds.get("as_of_utc")) or _parse_utc(artifact_observed_at)
    if obs_dt is None:
        return ArtifactNavReevaluation(
            dataset=updated,
            calendar_verified=False,
            freshness=None,
            reevaluated=False,
        )

    obs_iso = _iso(obs_dt)
    latest_date, explicitly_null, has_latest_evidence = _extract_artifact_latest_nav_date(ds)
    raw_freshness_obs = (
        (ds.get("freshness") or {}).get("observed_at_utc")
        if isinstance(ds.get("freshness"), Mapping)
        else None
    )

    if not has_latest_evidence:
        # Even without latest_nav_date, verify whether the observation window itself is out of coverage.
        try:
            window = latest_required_nav_window(obs_dt)
            resolve_expected_nav_date_strict(cal, run_day=window.run_day)
        except (TradingCalendarUnavailableError, CalendarUnavailableError) as exc:
            oob = invalid_calendar_nav_freshness(
                None,
                now=obs_dt,
                observed_at_utc=raw_freshness_obs,
                error=str(exc),
            )
            return _apply_calendar_invalid(updated, oob, obs_iso=obs_iso)
        return ArtifactNavReevaluation(
            dataset=updated,
            calendar_verified=False,
            freshness=None,
            reevaluated=False,
        )

    freshness = evaluate_nav_freshness(
        None if explicitly_null else latest_date,
        now=obs_dt,
        observed_at_utc=raw_freshness_obs,
        calendar=cal,
    )
    if freshness.reason_code == "NAV_CALENDAR_CONFIG_INVALID":
        return _apply_calendar_invalid(updated, freshness, obs_iso=obs_iso)

    if explicitly_null:
        # Missing NAV date evidence (explicit null/blank): preserve original verdict but NEVER claim
        # calendar_verified=True without a valid NAV date to verify against.
        pm_ext = _ensure_pm_ext(updated)
        if freshness.expected_nav_date is not None:
            pm_ext["expected_nav_date"] = freshness.expected_nav_date.isoformat()
        pm_ext["required_trigger_at_utc"] = _iso(freshness.required_trigger_at_utc)
        return ArtifactNavReevaluation(
            dataset=updated,
            calendar_verified=False,
            freshness=freshness,
            reevaluated=True,
        )

    orig_status = str(ds.get("status") or "").strip().lower()
    orig_reasons = [
        str(r).strip()
        for r in (ds.get("reason_codes") or ())
        if str(r or "").strip()
    ]
    orig_blocked_by = [
        str(b).strip()
        for b in (ds.get("blocked_by") or ())
        if str(b or "").strip()
    ]
    other_blockers = [
        b for b in orig_blocked_by if not b.startswith("nav_freshness:")
    ]
    other_reasons = [
        r for r in orig_reasons if r not in _FRESHNESS_STALE_OR_CAL_REASONS
    ]

    # Inspect same-account sibling datasets when provided to never clear a genuine upstream blocker.
    from .policy import NAV_REQUIRED_DATASETS

    unhealthy_sibling_ids: list[str] = []
    nav_history_unhealthy = False
    for sib in sibling_datasets:
        if not isinstance(sib, Mapping):
            continue
        sib_id = str(sib.get("dataset_id") or "").strip()
        sib_status = str(sib.get("status") or "").strip().lower()
        if sib_status == "trusted":
            continue
        if sib_id == "pm.nav_history":
            nav_history_unhealthy = True
        elif sib_id in NAV_REQUIRED_DATASETS:
            unhealthy_sibling_ids.append(sib_id)

    pm_ext = _ensure_pm_ext(updated)
    if freshness.expected_nav_date is not None:
        pm_ext["expected_nav_date"] = freshness.expected_nav_date.isoformat()
    pm_ext["required_trigger_at_utc"] = _iso(freshness.required_trigger_at_utc)
    pm_ext.pop("calendar_error", None)
    updated["freshness"] = freshness.as_payload(fallback_observed_at_utc=obs_iso)

    cal_verified = bool(getattr(cal, "is_verified", False))

    if freshness.reason_code == "NAV_EVIDENCE_STALE":
        updated["status"] = "untrusted"
        updated["required_evidence_complete"] = False
        updated["usable_for"] = []
        consumers = list(dict.fromkeys([*(updated.get("blocked_consumers") or ()), "official_nav"]))
        updated["blocked_consumers"] = consumers
        merged_blocked = list(dict.fromkeys([*other_blockers, "nav_freshness:stale"]))
        updated["blocked_by"] = merged_blocked
        has_other_faults = bool(other_blockers or (orig_status != "trusted" and other_reasons))
        if has_other_faults:
            updated["reason_codes"] = other_reasons or ["NAV_EVIDENCE_INCOMPLETE"]
        else:
            updated["reason_codes"] = ["NAV_EVIDENCE_STALE"]
            latest_str = freshness.latest_nav_date.isoformat() if freshness.latest_nav_date else "unknown"
            exp_str = freshness.expected_nav_date.isoformat() if freshness.expected_nav_date else "unknown"
            _set_first_check(
                updated,
                status="fail",
                severity="blocking",
                reason_code="NAV_EVIDENCE_STALE",
                message=(
                    f"pm.nav is stale: latest NAV date {latest_str} "
                    f"precedes expected business day {exp_str}."
                ),
            )
        return ArtifactNavReevaluation(
            dataset=updated,
            calendar_verified=cal_verified,
            freshness=freshness,
            reevaluated=True,
        )

    if freshness.reason_code == "NAV_EVIDENCE_CLOCK_SKEW":
        updated["status"] = "untrusted"
        updated["required_evidence_complete"] = False
        updated["usable_for"] = []
        updated["blocked_consumers"] = list(
            dict.fromkeys([*(updated.get("blocked_consumers") or ()), "official_nav"])
        )
        updated["blocked_by"] = list(
            dict.fromkeys([*other_blockers, "nav_freshness:clock_skew"])
        )
        updated["reason_codes"] = ["NAV_EVIDENCE_CLOCK_SKEW"]
        latest_str = freshness.latest_nav_date.isoformat() if freshness.latest_nav_date else "unknown"
        _set_first_check(
            updated,
            status="fail",
            severity="blocking",
            reason_code="NAV_EVIDENCE_CLOCK_SKEW",
            message=(
                f"pm.nav clock skew: latest NAV date {latest_str} "
                "is strictly after today's Asia/Shanghai date."
            ),
        )
        return ArtifactNavReevaluation(
            dataset=updated,
            calendar_verified=cal_verified,
            freshness=freshness,
            reevaluated=True,
        )

    # freshness.reason_code == "NAV_EVIDENCE_CURRENT"
    if orig_status == "trusted":
        return ArtifactNavReevaluation(
            dataset=updated,
            calendar_verified=cal_verified,
            freshness=freshness,
            reevaluated=True,
        )

    # Legacy unhealthy pm.nav: clear ONLY when the sole fault was stale/invalid calendar freshness.
    effective_other_blockers = list(
        dict.fromkeys(
            [
                *other_blockers,
                *unhealthy_sibling_ids,
                *(["pm.nav_history"] if nav_history_unhealthy else []),
            ]
        )
    )
    stale_only_legacy = (
        orig_status in {"untrusted", "unavailable"}
        and bool(orig_reasons)
        and all(r in _FRESHNESS_STALE_OR_CAL_REASONS for r in orig_reasons)
        and not effective_other_blockers
    )
    if stale_only_legacy:
        updated["status"] = "trusted"
        refs = updated.get("evidence_refs")
        updated["required_evidence_complete"] = bool(isinstance(refs, list) and len(refs) > 0)
        updated["blocked_by"] = []
        updated["blocked_consumers"] = []
        updated["usable_for"] = ["official_nav"]
        updated["reason_codes"] = ["NAV_EVIDENCE_COMPLETE"]
        _set_first_check(
            updated,
            status="pass",
            severity="info",
            reason_code="NAV_EVIDENCE_COMPLETE",
            message="pm.nav freshness verified by offline static exchange calendar.",
        )
        return ArtifactNavReevaluation(
            dataset=updated,
            calendar_verified=cal_verified,
            freshness=freshness,
            reevaluated=True,
        )

    # Other blockers exist: preserve unhealthy status & non-freshness blockers, strip stale-only tag.
    updated["blocked_by"] = effective_other_blockers
    had_stale_or_cal_reason = bool(
        orig_reasons and any(r in _FRESHNESS_STALE_OR_CAL_REASONS for r in orig_reasons)
    )
    if orig_reasons and all(r in _FRESHNESS_STALE_OR_CAL_REASONS for r in orig_reasons):
        if nav_history_unhealthy and not unhealthy_sibling_ids and not other_blockers:
            updated["reason_codes"] = ["NAV_HISTORY_UNTRUSTED"]
        else:
            updated["reason_codes"] = ["NAV_EVIDENCE_INCOMPLETE"]
    elif had_stale_or_cal_reason:
        updated["reason_codes"] = other_reasons or (
            ["NAV_HISTORY_UNTRUSTED"]
            if nav_history_unhealthy and not unhealthy_sibling_ids and not other_blockers
            else ["NAV_EVIDENCE_INCOMPLETE"]
        )

    retained_code = (
        str(updated["reason_codes"][0])
        if isinstance(updated.get("reason_codes"), list) and updated["reason_codes"]
        else "NAV_EVIDENCE_INCOMPLETE"
    )
    checks = updated.get("checks")
    first_check = (
        checks[0]
        if isinstance(checks, list) and checks and isinstance(checks[0], Mapping)
        else None
    )
    first_check_code = str(first_check.get("reason_code") or "").strip() if first_check else ""
    first_check_msg = str(first_check.get("message") or "") if first_check else ""
    stale_check_residue = (
        first_check_code in _FRESHNESS_STALE_OR_CAL_REASONS
        or "pm.nav is stale" in first_check_msg.lower()
        or "offline holiday calendar config is invalid" in first_check_msg.lower()
        or "offline trading calendar is unavailable" in first_check_msg.lower()
    )
    if stale_check_residue or had_stale_or_cal_reason:
        if retained_code == "NAV_HISTORY_UNTRUSTED":
            retained_msg = (
                "pm.nav is untrusted because pm.nav_history failed duplicate or availability checks."
            )
        elif effective_other_blockers:
            retained_msg = (
                f"pm.nav is blocked by {', '.join(effective_other_blockers)} ({retained_code})."
            )
        else:
            retained_msg = f"Dataset pm.nav is {orig_status} ({retained_code})."
        _set_first_check(
            updated,
            status="fail",
            severity="blocking",
            reason_code=retained_code,
            message=retained_msg,
        )
    return ArtifactNavReevaluation(
        dataset=updated,
        calendar_verified=cal_verified,
        freshness=freshness,
        reevaluated=True,
    )


def _apply_calendar_invalid(
    updated: dict[str, Any],
    freshness: NavFreshness,
    *,
    obs_iso: str,
) -> ArtifactNavReevaluation:
    updated["status"] = "untrusted"
    updated["required_evidence_complete"] = False
    updated["usable_for"] = []
    updated["blocked_consumers"] = list(
        dict.fromkeys([*(updated.get("blocked_consumers") or ()), "official_nav"])
    )
    orig_blocked = [
        str(b).strip()
        for b in (updated.get("blocked_by") or ())
        if str(b or "").strip() and b not in _FRESHNESS_STALE_OR_CAL_BLOCKERS
    ]
    updated["blocked_by"] = list(
        dict.fromkeys([*orig_blocked, "nav_freshness:calendar_config_invalid"])
    )
    updated["reason_codes"] = ["NAV_CALENDAR_CONFIG_INVALID"]
    updated["freshness"] = freshness.as_payload(fallback_observed_at_utc=obs_iso)
    err_text = freshness.calendar_error or "trading calendar outside verified static coverage"
    _set_first_check(
        updated,
        status="fail",
        severity="blocking",
        reason_code="NAV_CALENDAR_CONFIG_INVALID",
        message=f"pm.nav offline trading calendar is unavailable: {err_text}",
    )
    pm_ext = _ensure_pm_ext(updated)
    pm_ext["expected_nav_date"] = None
    pm_ext["required_trigger_at_utc"] = _iso(freshness.required_trigger_at_utc)
    pm_ext["calendar_error"] = err_text
    return ArtifactNavReevaluation(
        dataset=updated,
        calendar_verified=False,
        freshness=freshness,
        reevaluated=True,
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
