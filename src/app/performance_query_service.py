"""Read-only application service for NAV series, period return, drawdown, and attribution."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping, Optional, Sequence

from src.app.business_calendar_service import (
    BusinessCalendarService,
    TradingCalendarUnavailableError,
)
from src.app.capital_facts_service import CapitalFactsService
from src.app.cash_flow_fx_confirmation import evaluate_cash_flow_fx_confirmation
from src.app.nav_finality import evaluate_nav_finality
from src.app.operation_state import OperationStateStore
from src.app.quality.nav_freshness import load_offline_nav_calendar
from src.domain.cash_flow_contracts import (
    CompletedCashFlowFacts,
    ManualCashFlowFacts,
    cash_flow_generated_fingerprint,
)
from src.domain.nav.exchange_calendar import CalendarUnavailableError
from src.domain.nav.period_metrics import (
    MONEY_QUANT,
    NavPoint,
    compute_drawdown,
    compute_period_return,
    filter_nav_points,
    format_nav_point,
    quantize_money,
)
from src.storage.sqlite.connection import parse_strict_decimal


_RECONCILIATION_TOLERANCE = Decimal("0.05")
_VALID_ATTRIBUTION_GROUPS = frozenset({"asset", "asset_type", "currency"})


class PerformanceQueryError(ValueError):
    """Structured error for performance queries."""

    def __init__(
        self,
        message: str,
        *,
        code: str,
        status_code: int = 400,
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.status_code = int(status_code)
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")


def _extract_nav_point(nav: Any) -> Optional[NavPoint]:
    nav_date = getattr(nav, "date", None)
    if nav_date is None:
        return None
    if hasattr(nav, "exact_decimal"):
        total_assets = nav.exact_decimal("total_value")
        units = nav.exact_decimal("shares")
        nav_per_unit = nav.exact_decimal("nav")
        daily_pnl = nav.exact_decimal("pnl")
        mtd_pnl = nav.exact_decimal("mtd_pnl")
        ytd_pnl = nav.exact_decimal("ytd_pnl")
        cash_value = nav.exact_decimal("cash_value")
    else:
        total_assets = (
            parse_strict_decimal(nav.total_value, field_name="total_value")
            if getattr(nav, "total_value", None) is not None
            else None
        )
        units = (
            parse_strict_decimal(nav.shares, field_name="shares")
            if getattr(nav, "shares", None) is not None
            else None
        )
        nav_per_unit = (
            parse_strict_decimal(nav.nav, field_name="nav")
            if getattr(nav, "nav", None) is not None
            else None
        )
        daily_pnl = (
            parse_strict_decimal(nav.pnl, field_name="pnl")
            if getattr(nav, "pnl", None) is not None
            else None
        )
        mtd_pnl = (
            parse_strict_decimal(nav.mtd_pnl, field_name="mtd_pnl")
            if getattr(nav, "mtd_pnl", None) is not None
            else None
        )
        ytd_pnl = (
            parse_strict_decimal(nav.ytd_pnl, field_name="ytd_pnl")
            if getattr(nav, "ytd_pnl", None) is not None
            else None
        )
        cash_value = (
            parse_strict_decimal(nav.cash_value, field_name="cash_value")
            if getattr(nav, "cash_value", None) is not None
            else None
        )

    if total_assets is None or units is None or nav_per_unit is None:
        return None

    decision = evaluate_nav_finality(
        dict(getattr(nav, "details", None) or {}),
        target_date=nav_date,
    )
    if decision.eligible:
        finality = "final"
    elif isinstance(decision.finality, dict) and decision.finality.get("status"):
        finality = str(decision.finality["status"])
    else:
        finality = str(decision.reason or "unknown")
    return NavPoint(
        nav_date=nav_date,
        total_assets=total_assets,
        units=units,
        nav_per_unit=nav_per_unit,
        finality=finality,
        daily_pnl=daily_pnl,
        mtd_pnl=mtd_pnl,
        ytd_pnl=ytd_pnl,
        cash_value=cash_value,
    )


class PerformanceQueryService:
    """Read-only NAV series, period return, drawdown, and honest attribution service."""

    @staticmethod
    def _derive_calendar_meta(calendar: Any) -> dict[str, Any]:
        source = getattr(calendar, "calendar_source", None)
        is_verified = bool(getattr(calendar, "is_verified", False))
        if source == "static_exchange_calendar":
            basis = "static_exchange_calendar"
        elif source and source != "offline_holidays":
            basis = str(source)
        elif getattr(calendar, "holidays", None):
            basis = "offline_configured_holidays"
        else:
            basis = "offline_weekday_heuristic"
        return {
            "calendar_basis": basis,
            "calendar_verified": is_verified,
        }

    def __init__(
        self,
        *,
        storage: Any,
        calendar: Optional[BusinessCalendarService] = None,
        calendar_meta: Optional[Mapping[str, Any]] = None,
        operation_store: Optional[OperationStateStore] = None,
    ) -> None:
        self.storage = storage
        if calendar is not None:
            self.calendar = calendar
        else:
            self.calendar = load_offline_nav_calendar()
        derived = self._derive_calendar_meta(self.calendar)
        merged_meta = {**derived, **dict(calendar_meta or {})}
        self.calendar_meta = merged_meta
        self.calendar_basis = str(merged_meta.get("calendar_basis") or derived["calendar_basis"])
        self.calendar_verified = bool(merged_meta.get("calendar_verified", derived["calendar_verified"]))
        self._operation_store = operation_store

    def _require_account(self, account_id: str) -> str:
        cleaned = str(account_id or "").strip()
        if not cleaned:
            raise PerformanceQueryError(
                "account_id is required",
                code="INVALID_ACCOUNT_ID",
                status_code=422,
            )
        if getattr(self.storage, "backend_name", None) == "sqlite" and hasattr(self.storage, "accounts"):
            if self.storage.accounts.get_account(cleaned) is None:
                raise PerformanceQueryError(
                    f"account not found: {cleaned}",
                    code="ACCOUNT_NOT_FOUND",
                    status_code=404,
                    details={"account_id": cleaned},
                )
        return cleaned

    def _load_nav_points(self, account_id: str) -> list[NavPoint]:
        raw_navs = self.storage.get_nav_history(account_id, days=10000, fresh=True)
        points: list[NavPoint] = []
        for nav in raw_navs or ():
            point = _extract_nav_point(nav)
            if point is not None:
                points.append(point)
        points.sort(key=lambda p: p.nav_date)
        return points

    def _load_readonly_op_store(self) -> Optional[OperationStateStore]:
        if self._operation_store is not None:
            return self._operation_store
        db_path = OperationStateStore.resolve_db_path_read_only()
        if not db_path.exists():
            return None
        return OperationStateStore(db_path=db_path, read_only=True)

    def _probe_calendar_boundary(
        self,
        *dates: Optional[date],
    ) -> tuple[list[str], Optional[str]]:
        out_of_coverage: list[str] = []
        seen: set[str] = set()
        first_error: Optional[str] = None
        static_provider = getattr(self.calendar, "_static_provider", None)
        for day in dates:
            if day is None:
                continue
            iso = day.isoformat()
            if static_provider is not None and not static_provider.is_in_coverage(day):
                if iso not in seen:
                    seen.add(iso)
                    out_of_coverage.append(iso)
                if first_error is None:
                    first_error = (
                        f"date {iso} is outside verified static calendar coverage "
                        f"({static_provider.coverage_start.isoformat()}.."
                        f"{static_provider.coverage_end.isoformat()})"
                    )
                continue
            try:
                self.calendar.is_business_day(day)
            except (TradingCalendarUnavailableError, CalendarUnavailableError) as exc:
                if iso not in seen:
                    seen.add(iso)
                    out_of_coverage.append(iso)
                if first_error is None:
                    first_error = str(exc)
        return out_of_coverage, first_error

    def _missing_business_day_gaps(
        self,
        points: list[NavPoint],
        *,
        start_date: Optional[date],
        end_date: Optional[date],
        extra_probe_dates: Sequence[Optional[date]] = (),
    ) -> tuple[list[dict[str, Any]], bool]:
        effective_verified = self.calendar_verified
        unverified_dates: list[str] = []
        unverified_seen: set[str] = set()
        calendar_error: Optional[str] = None
        missing_dates: list[str] = []

        boundary_out, boundary_err = self._probe_calendar_boundary(
            start_date,
            end_date,
            *extra_probe_dates,
        )
        for iso in boundary_out:
            if iso not in unverified_seen:
                unverified_seen.add(iso)
                unverified_dates.append(iso)
        if boundary_err is not None:
            effective_verified = False
            calendar_error = boundary_err

        if points:
            present = {p.nav_date for p in points}
            lo = start_date if start_date is not None else points[0].nav_date
            hi = end_date if end_date is not None else points[-1].nav_date
            if lo <= hi:
                # Bound gap inspection within the actual observed series span or requested window
                lo_bound = max(lo, points[0].nav_date)
                hi_bound = min(hi, points[-1].nav_date)
                static_provider = getattr(self.calendar, "_static_provider", None)
                cur = lo_bound
                while cur <= hi_bound:
                    if static_provider is not None and not static_provider.is_in_coverage(cur):
                        effective_verified = False
                        iso = cur.isoformat()
                        if iso not in unverified_seen:
                            unverified_seen.add(iso)
                            unverified_dates.append(iso)
                        if calendar_error is None:
                            calendar_error = (
                                f"date {iso} is outside verified static calendar coverage "
                                f"({static_provider.coverage_start.isoformat()}.."
                                f"{static_provider.coverage_end.isoformat()})"
                            )
                    else:
                        try:
                            is_biz = self.calendar.is_business_day(cur)
                        except (TradingCalendarUnavailableError, CalendarUnavailableError) as exc:
                            effective_verified = False
                            iso = cur.isoformat()
                            if iso not in unverified_seen:
                                unverified_seen.add(iso)
                                unverified_dates.append(iso)
                            if calendar_error is None:
                                calendar_error = str(exc)
                        else:
                            if is_biz and cur not in present:
                                missing_dates.append(cur.isoformat())
                    if cur == date.max:
                        break
                    cur += timedelta(days=1)

        gaps: list[dict[str, Any]] = []
        if missing_dates:
            if not self.calendar_verified:
                gaps.append(
                    {
                        "code": "UNVERIFIED_WEEKDAY_GAP",
                        "severity": "info",
                        "confirmed": False,
                        "count": len(missing_dates),
                        "dates": missing_dates,
                        "calendar_basis": self.calendar_basis,
                        "message": (
                            f"{len(missing_dates)} weekday(s) have no persisted NAV row; offline local "
                            "calendar has no authoritative 3-market holiday schedule so these may be "
                            "market-wide holidays and are not asserted as confirmed missing-NAV blockers"
                        ),
                    }
                )
            else:
                gaps.append(
                    {
                        "code": "MISSING_BUSINESS_DAY_NAV",
                        "severity": "warning",
                        "confirmed": True,
                        "count": len(missing_dates),
                        "dates": missing_dates,
                        "calendar_basis": self.calendar_basis,
                        "message": f"{len(missing_dates)} business day(s) have no persisted NAV row in range",
                    }
                )

        if calendar_error is not None:
            sorted_unverified = sorted(unverified_dates)
            gaps.append(
                {
                    "code": "NAV_CALENDAR_CONFIG_INVALID",
                    "severity": "warning",
                    "confirmed": True,
                    "count": len(sorted_unverified),
                    "dates": sorted_unverified,
                    "calendar_basis": self.calendar_basis,
                    "calendar_verified": False,
                    "message": (
                        f"offline trading calendar unavailable for {len(sorted_unverified)} date(s) "
                        f"outside verified coverage: {calendar_error}"
                    ),
                }
            )
        return gaps, effective_verified

    def _sum_external_flows_in_window(
        self,
        account_id: str,
        *,
        after_date: date,
        end_date: date,
    ) -> tuple[Optional[Decimal], list[dict[str, Any]]]:
        """Sum completed CNY cash flows strictly in (after_date, end_date] with exact Decimal."""
        raw_rows = self.storage.get_raw_cash_flows(account=account_id)
        op_store = self._load_readonly_op_store()
        total = Decimal("0")
        gaps: list[dict[str, Any]] = []
        has_uncomputable_flow = False

        for raw in raw_rows:
            manual, manual_issues = ManualCashFlowFacts.validate(raw)
            if manual is None:
                fields = raw.canonical_fields()
                raw_date_str = str(fields.get("flow_date") or "")[:10]
                try:
                    parsed_d = date.fromisoformat(raw_date_str)
                except ValueError:
                    continue
                if after_date < parsed_d <= end_date:
                    has_uncomputable_flow = True
                    gaps.append({
                        "code": "CASH_FLOW_INCOMPLETE",
                        "record_id": raw.record_id,
                        "flow_date": parsed_d.isoformat(),
                        "message": f"cash flow {raw.record_id} failed validation in return window",
                        "details": {"issues": [i.as_dict() for i in manual_issues]},
                    })
                continue

            if not (after_date < manual.flow_date <= end_date):
                continue

            completed, comp_issues = CompletedCashFlowFacts.validate(raw, manual=manual)
            if completed is None:
                has_uncomputable_flow = True
                gaps.append({
                    "code": "CASH_FLOW_PENDING_FX_OR_RECONCILE",
                    "record_id": raw.record_id,
                    "flow_date": manual.flow_date.isoformat(),
                    "currency": manual.currency,
                    "message": f"cash flow {raw.record_id} lacks completed CNY amount in return window",
                    "details": {"issues": [i.as_dict() for i in comp_issues]},
                })
                continue

            if completed.currency != "CNY":
                conf = (
                    op_store.latest_fx_confirmation(raw.record_id)
                    if op_store is not None
                    else None
                )
                fp = cash_flow_generated_fingerprint(completed)
                row_view = {
                    "record_id": raw.record_id,
                    "flow_date": completed.flow_date.isoformat(),
                    "generated_fingerprint": fp,
                    "exchange_rate": completed.exchange_rate,
                    "cny_amount": completed.cny_amount,
                }
                eval_res = evaluate_cash_flow_fx_confirmation(row_view, conf)
                if not eval_res.get("valid"):
                    gaps.append({
                        "code": "FX_CONFIRMATION_MISSING",
                        "record_id": raw.record_id,
                        "flow_date": completed.flow_date.isoformat(),
                        "currency": completed.currency,
                        "message": f"foreign cash flow {raw.record_id} lacks confirmed FX evidence",
                    })
            total += completed.cny_amount

        if has_uncomputable_flow:
            return None, gaps
        return total.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP), gaps

    def get_nav_series(
        self,
        account_id: str,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        frequency: str = "daily",
    ) -> dict[str, Any]:
        cleaned = self._require_account(account_id)
        if frequency not in {"daily", "monthly"}:
            raise PerformanceQueryError(
                f"invalid frequency {frequency!r}; expected 'daily' or 'monthly'",
                code="INVALID_ARGUMENTS",
                status_code=422,
            )
        all_points = self._load_nav_points(cleaned)
        daily_in_window = filter_nav_points(
            all_points,
            start_date=start_date,
            end_date=end_date,
            frequency="daily",
        )
        selected = filter_nav_points(
            all_points,
            start_date=start_date,
            end_date=end_date,
            frequency=frequency,
        )
        gaps, effective_verified = self._missing_business_day_gaps(
            daily_in_window,
            start_date=start_date,
            end_date=end_date,
        )
        confirmed_gaps = [g for g in gaps if g.get("confirmed", True) is not False]
        if not selected:
            gaps.append({
                "code": "NAV_HISTORY_EMPTY",
                "severity": "warning",
                "confirmed": True,
                "message": "no persisted NAV observations exist in the requested range",
            })
        status = "unavailable" if not selected else ("partial" if confirmed_gaps else "ok")
        return {
            "status": status,
            "account_id": cleaned,
            "frequency": frequency,
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "calendar_basis": self.calendar_basis,
            "calendar_verified": effective_verified,
            "count": len(selected),
            "points": [format_nav_point(p) for p in selected],
            "gaps": gaps,
        }

    def get_period_return(
        self,
        account_id: str,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        period: Optional[str] = None,
    ) -> dict[str, Any]:
        cleaned = self._require_account(account_id)
        all_points = self._load_nav_points(cleaned)
        gaps: list[dict[str, Any]] = []

        if not all_points:
            cal_gaps, effective_verified = self._missing_business_day_gaps(
                [],
                start_date=start_date,
                end_date=end_date,
            )
            gaps.extend(cal_gaps)
            gaps.append({
                "code": "NAV_HISTORY_EMPTY",
                "message": f"account {cleaned} has no persisted NAV history",
            })
            return {
                "status": "unavailable",
                "account_id": cleaned,
                "currency": "CNY",
                "calendar_basis": self.calendar_basis,
                "calendar_verified": effective_verified,
                "anchor_date": None,
                "end_date": None,
                "opening_assets": None,
                "net_external_flow": None,
                "closing_assets": None,
                "pnl": None,
                "return_rate": None,
                "max_drawdown": None,
                "peak_date": None,
                "trough_date": None,
                "reconciliation": {"status": "unavailable", "reason": "no_nav_history"},
                "gaps": gaps,
            }

        eff_end = end_date if end_date is not None else all_points[-1].nav_date
        candidates_le_end = [p for p in all_points if p.nav_date <= eff_end]
        end_point = candidates_le_end[-1] if candidates_le_end else None

        anchor_point: Optional[NavPoint] = None
        if period == "all" or start_date is None:
            anchor_point = candidates_le_end[0] if candidates_le_end else None
        else:
            strictly_before = [p for p in all_points if p.nav_date < start_date]
            if strictly_before:
                anchor_point = strictly_before[-1]
            elif period not in {"mtd", "ytd"}:
                exact_start = [p for p in all_points if p.nav_date == start_date]
                if exact_start:
                    anchor_point = exact_start[0]

        if anchor_point is None:
            gaps.append({
                "code": "ANCHOR_NAV_MISSING",
                "message": (
                    f"no opening anchor NAV exists before {start_date.isoformat()}"
                    if start_date
                    else "no opening anchor NAV available"
                ),
            })
        if end_point is None:
            gaps.append({
                "code": "END_NAV_MISSING",
                "message": f"no closing NAV exists on or before {eff_end.isoformat()}",
            })
        elif anchor_point is not None and end_point.nav_date < anchor_point.nav_date:
            gaps.append({
                "code": "INSUFFICIENT_NAV_SPAN",
                "message": "closing NAV date precedes anchor NAV date",
            })
            end_point = None

        window_points = (
            [
                p
                for p in all_points
                if (anchor_point is None or p.nav_date >= anchor_point.nav_date)
                and (end_point is None or p.nav_date <= end_point.nav_date)
            ]
            if end_point is not None
            else []
        )

        if anchor_point is not None and end_point is not None:
            cal_gaps, effective_verified = self._missing_business_day_gaps(
                window_points,
                start_date=anchor_point.nav_date,
                end_date=end_point.nav_date,
                extra_probe_dates=(start_date, end_date),
            )
            gaps.extend(cal_gaps)
            net_flow, flow_gaps = self._sum_external_flows_in_window(
                cleaned,
                after_date=anchor_point.nav_date,
                end_date=end_point.nav_date,
            )
            gaps.extend(flow_gaps)
        else:
            cal_gaps, effective_verified = self._missing_business_day_gaps(
                [],
                start_date=start_date,
                end_date=end_date,
                extra_probe_dates=(
                    anchor_point.nav_date if anchor_point is not None else None,
                    end_point.nav_date if end_point is not None else None,
                ),
            )
            gaps.extend(cal_gaps)
            net_flow = None

        metrics = compute_period_return(
            anchor_point=anchor_point,
            end_point=end_point,
            window_points=window_points,
            net_external_flow=net_flow,
        )

        # Cross-check with CapitalFactsService / stored MTD or YTD PnL when applicable
        reconciliation: dict[str, Any] = {"status": "not_applicable"}
        if period in {"mtd", "ytd"} and end_point is not None:
            try:
                cf_facts = CapitalFactsService(
                    storage=self.storage,
                    today_fn=lambda: eff_end,
                ).get(
                    account=cleaned,
                    period=period,
                    as_of_month=end_point.nav_date.strftime("%Y-%m"),
                )
                if cf_facts.get("status") == "ok":
                    rec = cf_facts.get("reconciliation") or {}
                    stored_val = rec.get("stored_period_pnl")
                    calc_val = rec.get("calculated_period_pnl")
                    diff_val = rec.get("difference")
                    reconciliation = {
                        "status": str(rec.get("status") or "not_observed"),
                        "basis": f"capital_facts_{period}",
                        "stored_pnl": (
                            quantize_money(Decimal(str(stored_val)))
                            if stored_val is not None
                            else None
                        ),
                        "calculated_pnl": (
                            quantize_money(Decimal(str(calc_val)))
                            if calc_val is not None
                            else None
                        ),
                        "difference": (
                            quantize_money(Decimal(str(diff_val)))
                            if diff_val is not None
                            else None
                        ),
                        "tolerance": quantize_money(_RECONCILIATION_TOLERANCE),
                    }
                else:
                    reconciliation = {
                        "status": "unavailable",
                        "basis": f"capital_facts_{period}",
                        "reason": cf_facts.get("reason"),
                    }
            except Exception as exc:
                reconciliation = {
                    "status": "unavailable",
                    "basis": f"capital_facts_{period}",
                    "reason": str(exc),
                }

        confirmed_gaps = [g for g in gaps if g.get("confirmed", True) is not False]
        if anchor_point is None or end_point is None or metrics["pnl"] is None:
            status = "unavailable" if (anchor_point is None or end_point is None) else "partial"
        elif confirmed_gaps:
            status = "partial"
        else:
            status = "ok"

        return {
            "status": status,
            "account_id": cleaned,
            "currency": "CNY",
            "calendar_basis": self.calendar_basis,
            "calendar_verified": effective_verified,
            **metrics,
            "reconciliation": reconciliation,
            "gaps": gaps,
        }

    def get_drawdown(
        self,
        account_id: str,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> dict[str, Any]:
        cleaned = self._require_account(account_id)
        all_points = self._load_nav_points(cleaned)
        selected = filter_nav_points(
            all_points,
            start_date=start_date,
            end_date=end_date,
            frequency="daily",
        )
        dd = compute_drawdown(selected)
        gaps, effective_verified = self._missing_business_day_gaps(
            selected,
            start_date=start_date,
            end_date=end_date,
        )
        confirmed_gaps = [g for g in gaps if g.get("confirmed", True) is not False]
        if not selected:
            gaps.append({
                "code": "NAV_HISTORY_EMPTY",
                "severity": "warning",
                "confirmed": True,
                "message": "no persisted NAV observations exist in the requested range",
            })
        status = "unavailable" if dd["points_evaluated"] == 0 else ("partial" if confirmed_gaps else "ok")
        return {
            "status": status,
            "account_id": cleaned,
            "start_date": start_date.isoformat() if start_date else (selected[0].nav_date.isoformat() if selected else None),
            "end_date": end_date.isoformat() if end_date else (selected[-1].nav_date.isoformat() if selected else None),
            "calendar_basis": self.calendar_basis,
            "calendar_verified": effective_verified,
            **dd,
            "gaps": gaps,
        }

    def get_attribution(
        self,
        account_id: str,
        *,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        period: Optional[str] = None,
        group_by: str = "asset",
    ) -> dict[str, Any]:
        """Honest attribution boundary: NEVER fabricates PnL from market-value diffs when trade/dividend/fee/FX-lot evidence is absent."""
        cleaned = self._require_account(account_id)
        if group_by not in _VALID_ATTRIBUTION_GROUPS:
            raise PerformanceQueryError(
                f"invalid group_by {group_by!r}; expected one of {sorted(_VALID_ATTRIBUTION_GROUPS)}",
                code="INVALID_ARGUMENTS",
                status_code=422,
            )

        period_res = self.get_period_return(
            cleaned,
            start_date=start_date,
            end_date=end_date,
            period=period,
        )

        # Inspect whether transaction ledger has rows in the window; even if transactions exist,
        # dividend, fee, and FX-lot cost-basis evidence is not modeled in the ledger.
        tx_count = 0
        if getattr(self.storage, "backend_name", None) == "sqlite" and hasattr(self.storage, "connection_manager"):
            anchor_iso = period_res.get("anchor_date")
            end_iso = period_res.get("end_date")
            with self.storage.connection_manager.read_connection() as conn:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'transactions_archive'"
                ).fetchone()
                if has_table is not None:
                    if anchor_iso and end_iso:
                        row = conn.execute(
                            "SELECT COUNT(*) AS cnt FROM transactions_archive WHERE account = ? AND tx_date > ? AND tx_date <= ?",
                            (cleaned, anchor_iso, end_iso),
                        ).fetchone()
                    else:
                        row = conn.execute(
                            "SELECT COUNT(*) AS cnt FROM transactions_archive WHERE account = ?",
                            (cleaned,),
                        ).fetchone()
                    tx_count = int(row["cnt"]) if row else 0

        missing_evidence = ["dividends", "fees", "fx_lots"]
        if tx_count == 0:
            missing_evidence.insert(0, "transactions")

        total_pnl = period_res.get("pnl")
        return {
            "status": "unavailable",
            "account_id": cleaned,
            "group_by": group_by,
            "currency": "CNY",
            "calendar_basis": period_res.get("calendar_basis", self.calendar_basis),
            "calendar_verified": bool(period_res.get("calendar_verified", self.calendar_verified)),
            "anchor_date": period_res.get("anchor_date"),
            "end_date": period_res.get("end_date"),
            "pnl": total_pnl,
            "unexplained": total_pnl,
            "contributions": [],
            "coverage": {
                "sufficient": False,
                "transactions_observed": tx_count,
                "missing_evidence": missing_evidence,
                "reason": (
                    "Exact PnL attribution requires complete transaction, dividend, fee, and FX-lot "
                    "records. Market-value differences are never substituted for asset-level PnL."
                ),
            },
            "gaps": period_res.get("gaps") or [],
        }
