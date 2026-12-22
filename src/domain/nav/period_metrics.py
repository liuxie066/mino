"""Pure exact-Decimal NAV series, period return, and drawdown calculations."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Any, Iterable, Optional, Sequence

from src.domain.holding_values import canonical_holding_number


METRICS_PREC = 80
MONEY_QUANT = Decimal("0.01")
RATE_QUANT = Decimal("0.000001")


@dataclass(frozen=True)
class NavPoint:
    """One persisted NAV observation in exact Decimal form."""

    nav_date: date
    total_assets: Decimal
    units: Decimal
    nav_per_unit: Decimal
    finality: str
    daily_pnl: Optional[Decimal] = None
    mtd_pnl: Optional[Decimal] = None
    ytd_pnl: Optional[Decimal] = None
    cash_value: Optional[Decimal] = None


def quantize_money(value: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = METRICS_PREC
        q = value.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)
        if q == 0:
            q = Decimal("0.00")
        return format(q, "f")


def quantize_rate(value: Decimal) -> str:
    with localcontext() as ctx:
        ctx.prec = METRICS_PREC
        q = value.quantize(RATE_QUANT, rounding=ROUND_HALF_UP)
        if q == 0:
            q = Decimal("0.000000")
        return format(q, "f")


def format_nav_point(point: NavPoint) -> dict[str, Any]:
    """Serialize a NavPoint with exact decimal string fields."""
    return {
        "date": point.nav_date.isoformat(),
        "total_assets": quantize_money(point.total_assets),
        "units": canonical_holding_number(point.units),
        "nav_per_unit": quantize_rate(point.nav_per_unit),
        "finality": point.finality,
    }


def filter_nav_points(
    points: Iterable[NavPoint],
    *,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    frequency: str = "daily",
) -> list[NavPoint]:
    """Filter and optionally downsample NAV points without fabricating missing dates.

    Monthly frequency selects the last persisted point in each calendar month.
    """
    ordered = sorted(points, key=lambda p: p.nav_date)
    filtered = [
        p
        for p in ordered
        if (start_date is None or p.nav_date >= start_date)
        and (end_date is None or p.nav_date <= end_date)
    ]
    if frequency == "daily":
        return filtered
    if frequency == "monthly":
        by_month: dict[tuple[int, int], NavPoint] = {}
        for point in filtered:
            by_month[(point.nav_date.year, point.nav_date.month)] = point
        return [by_month[k] for k in sorted(by_month)]
    raise ValueError(f"unsupported frequency: {frequency!r}; expected 'daily' or 'monthly'")


def compute_drawdown(points: Sequence[NavPoint]) -> dict[str, Any]:
    """Compute exact-Decimal drawdown statistics over positive unit-NAV points."""
    valid = sorted(
        (p for p in points if p.nav_per_unit > 0),
        key=lambda p: p.nav_date,
    )
    if not valid:
        return {
            "max_drawdown": None,
            "peak_date": None,
            "peak_nav": None,
            "trough_date": None,
            "trough_nav": None,
            "recovery_date": None,
            "current_drawdown": None,
            "points_evaluated": 0,
        }

    with localcontext() as ctx:
        ctx.prec = METRICS_PREC
        running_peak = valid[0]
        max_dd = Decimal("0")
        best_peak = valid[0]
        best_trough = valid[0]
        best_trough_idx = 0

        for idx, point in enumerate(valid):
            if point.nav_per_unit > running_peak.nav_per_unit:
                running_peak = point
            dd = (running_peak.nav_per_unit - point.nav_per_unit) / running_peak.nav_per_unit
            if dd > max_dd:
                max_dd = dd
                best_peak = running_peak
                best_trough = point
                best_trough_idx = idx

        recovery_date: Optional[str] = None
        if max_dd > 0:
            for point in valid[best_trough_idx + 1:]:
                if point.nav_per_unit >= best_peak.nav_per_unit:
                    recovery_date = point.nav_date.isoformat()
                    break

        last_point = valid[-1]
        current_dd = (
            (running_peak.nav_per_unit - last_point.nav_per_unit) / running_peak.nav_per_unit
            if running_peak.nav_per_unit > 0
            else Decimal("0")
        )

    return {
        "max_drawdown": quantize_rate(max_dd),
        "peak_date": best_peak.nav_date.isoformat(),
        "peak_nav": quantize_rate(best_peak.nav_per_unit),
        "trough_date": best_trough.nav_date.isoformat(),
        "trough_nav": quantize_rate(best_trough.nav_per_unit),
        "recovery_date": recovery_date,
        "current_drawdown": quantize_rate(current_dd),
        "points_evaluated": len(valid),
    }


def compute_period_return(
    *,
    anchor_point: Optional[NavPoint],
    end_point: Optional[NavPoint],
    window_points: Sequence[NavPoint],
    net_external_flow: Optional[Decimal],
) -> dict[str, Any]:
    """Compute exact-Decimal period PnL, unit-NAV return rate, and drawdown."""
    dd_series_by_date: dict[date, NavPoint] = {}
    if anchor_point is not None:
        dd_series_by_date[anchor_point.nav_date] = anchor_point
    for p in window_points:
        dd_series_by_date[p.nav_date] = p
    if end_point is not None:
        dd_series_by_date[end_point.nav_date] = end_point
    dd = compute_drawdown([dd_series_by_date[d] for d in sorted(dd_series_by_date)])

    opening_assets: Optional[str] = (
        quantize_money(anchor_point.total_assets) if anchor_point is not None else None
    )
    closing_assets: Optional[str] = (
        quantize_money(end_point.total_assets) if end_point is not None else None
    )
    flow_str: Optional[str] = (
        quantize_money(net_external_flow) if net_external_flow is not None else None
    )

    pnl_str: Optional[str] = None
    return_rate_str: Optional[str] = None
    with localcontext() as ctx:
        ctx.prec = METRICS_PREC
        if (
            anchor_point is not None
            and end_point is not None
            and net_external_flow is not None
        ):
            pnl = end_point.total_assets - anchor_point.total_assets - net_external_flow
            pnl_str = quantize_money(pnl)
        if (
            anchor_point is not None
            and end_point is not None
            and anchor_point.nav_per_unit > 0
            and end_point.nav_per_unit > 0
        ):
            ret = (end_point.nav_per_unit / anchor_point.nav_per_unit) - Decimal("1")
            return_rate_str = quantize_rate(ret)

    return {
        "anchor_date": anchor_point.nav_date.isoformat() if anchor_point is not None else None,
        "end_date": end_point.nav_date.isoformat() if end_point is not None else None,
        "opening_assets": opening_assets,
        "net_external_flow": flow_str,
        "closing_assets": closing_assets,
        "pnl": pnl_str,
        "return_rate": return_rate_str,
        "max_drawdown": dd["max_drawdown"],
        "peak_date": dd["peak_date"],
        "trough_date": dd["trough_date"],
    }
