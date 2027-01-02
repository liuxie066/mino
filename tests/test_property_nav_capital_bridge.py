"""Property-based tests for 7 NAV capital-bridge and cash-flow domain invariants."""
from __future__ import annotations

import atexit
import math
import os
import shutil
import tempfile
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import hypothesis
import hypothesis.configuration
import pytest
from hypothesis import example, given, settings, strategies as st

from src.domain.cash_flow_contracts import (
    CashFlowContractError,
    CashFlowDatasetSnapshot,
    CashFlowType,
    CompletedCashFlowFacts,
    ManualCashFlowFacts,
    RawCashFlowRecord,
    aggregate_completed_cash_flows,
    expected_cash_flow_type,
)
from src.domain.nav_calculator import ClosedNavTarget, NavCalculator
from src.models import NAVHistory, PortfolioValuation

# Redirect Hypothesis storage (including `.hypothesis/constants`) out of the
# worktree unless the caller explicitly configured HYPOTHESIS_STORAGE_DIRECTORY.
if not os.environ.get("HYPOTHESIS_STORAGE_DIRECTORY"):
    _EPHEMERAL_DIR = tempfile.mkdtemp(prefix="mino-hypothesis-")
    os.environ["HYPOTHESIS_STORAGE_DIRECTORY"] = _EPHEMERAL_DIR
    atexit.register(shutil.rmtree, _EPHEMERAL_DIR, ignore_errors=True)
    _set_home = getattr(hypothesis.configuration, "set_hypothesis_home_dir", None)
    if callable(_set_home):
        _set_home(_EPHEMERAL_DIR)

settings.register_profile(
    "ci", max_examples=50, derandomize=True, database=None, deadline=None, print_blob=True
)
settings.register_profile(
    "explore", max_examples=500, database=None, deadline=None, print_blob=True
)
settings.load_profile(os.environ.get("MINO_HYPOTHESIS_PROFILE", "ci").strip() or "ci")

_ACCOUNT = "acct_prop"
_FETCHED_AT = datetime(2026, 3, 20, 8, 30, tzinfo=timezone(timedelta(hours=8)))
_CENT = Decimal("0.01")
_HALF_CENT = Decimal("0.005")
_NAV_QUANT = Decimal("0.000001")
_HALF_CENT_NAVS = (
    (Decimal("2.000000"), 1),
    (Decimal("4.000000"), 2),
    (Decimal("6.000000"), 3),
    (Decimal("8.000000"), 4),
    (Decimal("0.400000"), 1),
)


# ---------------------------------------------------------------------------
# Shared strategies & minimal builders
# ---------------------------------------------------------------------------

def _cents(lo: int, hi: int) -> st.SearchStrategy[Decimal]:
    return st.integers(lo, hi).map(lambda v: Decimal(v).scaleb(-2))


def _nonzero_cents(limit: int = 50_000_000) -> st.SearchStrategy[Decimal]:
    return st.one_of(st.integers(1, limit), st.integers(-limit, -1)).map(
        lambda v: Decimal(v).scaleb(-2)
    )


def _nav_dec(lo: int = 100_000, hi: int = 10_000_000) -> st.SearchStrategy[Decimal]:
    return st.integers(lo, hi).map(lambda v: Decimal(v).scaleb(-6))


def _oracle_q2(value: Decimal) -> Decimal:
    q = value.quantize(_CENT, rounding=ROUND_HALF_UP)
    return Decimal("0.00") if q == 0 else q


def _oracle_q6(value: Decimal) -> Decimal:
    return value.quantize(_NAV_QUANT, rounding=ROUND_HALF_UP)


def _oracle_confirmed_nav(
    *,
    prev_shares: Decimal,
    prev_nav: Decimal,
    total_value: Decimal,
    gap_cf: Decimal,
) -> tuple[Decimal, Decimal, Decimal]:
    """Independent Plan-A Decimal ROUND_HALF_UP oracle: share_change -> shares -> nav."""
    share_change = _oracle_q2(gap_cf / prev_nav)
    shares = _oracle_q2(prev_shares + share_change)
    persisted_total = _oracle_q2(total_value)
    nav = _oracle_q6(persisted_total / shares) if shares > 0 else Decimal("1.000000")
    return share_change, shares, nav


def _stratified_shares() -> st.SearchStrategy[Decimal]:
    return st.one_of(
        st.sampled_from([
            Decimal("0.01"), Decimal("0.02"), Decimal("0.05"),
            Decimal("0.10"), Decimal("1.00"), Decimal("10.00"),
        ]),
        _cents(1, 100),
        _cents(101, 1_000_000),
        _cents(1_000_001, 100_000_000),
    )


def _max_valid_outflow_cents(
    prev_shares: Decimal,
    prev_nav: Decimal,
    *,
    max_total_out_cents: int | None = None,
) -> int:
    limit = (prev_shares - _HALF_CENT) * prev_nav
    max_cents = max(0, int(limit * Decimal("100")))
    if max_total_out_cents is not None:
        max_cents = min(max_cents, max(0, max_total_out_cents))
    while max_cents > 0:
        cf = -Decimal(max_cents).scaleb(-2)
        if _oracle_q2(prev_shares + _oracle_q2(cf / prev_nav)) > 0:
            break
        max_cents -= 1
    return max_cents


def _min_zeroing_outflow(prev_shares: Decimal, prev_nav: Decimal) -> Decimal:
    limit = (prev_shares - _HALF_CENT) * prev_nav
    cents = max(1, int(limit * Decimal("100")))
    while _oracle_q2(prev_shares + _oracle_q2(-Decimal(cents).scaleb(-2) / prev_nav)) > 0:
        cents += 1
    return Decimal(cents).scaleb(-2)


def _draw_prev_nav_and_valid_flow(
    draw: st.DrawFn,
    prev_shares: Decimal,
    *,
    half_cent: bool,
    require_positive_total: bool = False,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return (prev_nav, prev_total, nonzero_gap_cf) with confirmed shares > 0."""
    if half_cent:
        prev_nav, step = draw(st.sampled_from(_HALF_CENT_NAVS))
    else:
        prev_nav, step = draw(_nav_dec()), 1
    prev_total = max(_CENT, _oracle_q2(prev_shares * prev_nav))
    max_total_out = int(prev_total * Decimal("100")) - 1 if require_positive_total else None
    max_out = _max_valid_outflow_cents(prev_shares, prev_nav, max_total_out_cents=max_total_out)

    if half_cent:
        if max_out >= step and draw(st.booleans()):
            max_k = (max_out // step - 1) // 2
            k = draw(st.one_of(st.integers(0, min(max_k, 5)), st.integers(0, min(max_k, 500_000))))
            gap_cf = -Decimal((2 * k + 1) * step).scaleb(-2)
        else:
            k = draw(st.one_of(st.integers(0, 5), st.integers(0, 500_000)))
            gap_cf = Decimal((2 * k + 1) * step).scaleb(-2)
    else:
        if max_out >= 1 and draw(st.booleans()):
            gap_cf = -draw(st.one_of(_cents(1, min(max_out, 100)), _cents(1, max_out)))
        else:
            gap_cf = draw(st.one_of(_cents(1, 100), _cents(1, 50_000_000)))
    return prev_nav, prev_total, gap_cf


def _make_flow(
    rid: str,
    flow_date: date,
    amount: Decimal,
    currency: str = "CNY",
    rate: Decimal | None = None,
    broker: str = "b-a",
) -> CompletedCashFlowFacts:
    fx = Decimal("1") if currency == "CNY" else (rate or Decimal("7.2000"))
    q_amt = amount.quantize(_CENT, rounding=ROUND_HALF_UP)
    return CompletedCashFlowFacts.build(
        flow_date=flow_date, account=_ACCOUNT, broker=broker, amount=q_amt, currency=currency,
        exchange_rate=fx, cny_amount=(q_amt * fx).quantize(_CENT, rounding=ROUND_HALF_UP),
        source="manual", record_id=rid,
    )


def _light_snapshot(
    nav_date: date,
    window_start: date,
    daily: dict[str, Decimal],
    monthly: dict[str, Decimal],
    yearly: dict[str, Decimal],
    cumulative: Decimal,
) -> CashFlowDatasetSnapshot:
    return CashFlowDatasetSnapshot(
        account=_ACCOUNT, nav_date=nav_date, run_id="run-prop", fetched_at=_FETCHED_AT,
        window_start=window_start, window_end=nav_date, raw_rows=(), completed_rows=(),
        blockers=(), duplicate_groups=(), audit_only_record_ids=(), daily=daily, monthly=monthly,
        yearly=yearly, cumulative=cumulative, financial_fingerprint="fp", full_fingerprint="full",
        fx_confirmation_identities=(), fx_confirmation_fingerprint="fx",
        effect_store_revision="rev", effect_gate={"success": True},
    )


def _finality(nav_date: date, status: str = "final", writer: str = "daily-nav-job") -> dict[str, Any]:
    return {
        "version": 1, "status": status, "nav_date": nav_date.isoformat(),
        "valuation_as_of": _FETCHED_AT.isoformat(), "writer": writer,
        "write_reason": "property_test", "run_id": "run-prop",
    }


def _valuation(
    cash: Decimal,
    equity: Decimal = Decimal("0.00"),
    fund: Decimal = Decimal("0.00"),
    option: Decimal = Decimal("0.00"),
    pending: Decimal = Decimal("0.00"),
) -> PortfolioValuation:
    total = cash + equity + fund + option + pending
    return PortfolioValuation(
        account=_ACCOUNT, total_value_cny=float(total), cash_value_cny=float(cash),
        stock_value_cny=float(equity), fund_value_cny=float(fund), option_value_cny=float(option),
        pending_asset_value_cny=float(pending), cn_asset_value=float(equity),
    )


def _produce_nav(
    today: date,
    valuation: PortfolioValuation,
    last_nav: NAVHistory | None,
    daily_cf: Decimal,
    gap_cf: Decimal,
    monthly_cf: Decimal = Decimal("0.00"),
    yearly_cf: Decimal = Decimal("0.00"),
    cumulative_cf: Decimal = Decimal("0.00"),
    prev_month: NAVHistory | None = None,
    prev_year: NAVHistory | None = None,
    initial_value: Decimal | None = None,
) -> tuple[NAVHistory, dict[str, Any]]:
    proj = NavCalculator.project_valuation(valuation)
    canonical = valuation.model_copy(update={
        "total_value_cny": float(proj.total_value), "cash_value_cny": float(proj.cash_value),
        "stock_value_cny": float(proj.equity_value), "fund_value_cny": float(proj.fund_value),
        "option_value_cny": float(proj.option_value),
        "pending_asset_value_cny": float(proj.pending_asset_value),
        "cn_asset_value": float(proj.cn_exposure_value),
    })
    object.__setattr__(canonical, "_valuation_projection", proj)
    calc = NavCalculator.calc_nav_metrics(
        today=today, total_value=proj.total_value, yesterday_nav=last_nav,
        prev_year_end_nav=prev_year, prev_month_end_nav=prev_month, last_nav=last_nav,
        yearly_data={}, daily_cash_flow=daily_cf, monthly_cash_flow=monthly_cf,
        yearly_cash_flow=yearly_cf, cumulative_cash_flow=cumulative_cf, start_year=today.year,
        initial_value=float(initial_value) if initial_value is not None else None,
        gap_cash_flow=gap_cf,
    )
    record = NavCalculator.build_nav_record(
        today=today, account=_ACCOUNT, valuation=canonical, stock_value=proj.non_cash_value,
        cash_value=proj.cash_value, total_value=proj.total_value, stock_ratio=proj.stock_weight,
        cash_ratio=proj.cash_weight, daily_cash_flow=daily_cf, monthly_cash_flow=monthly_cf,
        yearly_cash_flow=yearly_cf, yearly_data={}, cumulative_cash_flow=cumulative_cf,
        start_year=today.year, **calc,
    )
    record.details = {
        **dict(record.details or {}),
        "cash_flow_basis": NavCalculator.build_cash_flow_basis(
            nav_date=today, last_nav=last_nav, daily_cash_flow=daily_cf, gap_cash_flow=gap_cf
        ),
        "finality": _finality(today),
    }
    return record, calc


# ---------------------------------------------------------------------------
# 1. Half-open cash-flow windows partition without gaps or overlap
# ---------------------------------------------------------------------------

@st.composite
def _nav_windows_strategy(draw: st.DrawFn) -> tuple[list[date], list[tuple[date, Decimal]]]:
    nav_dates = [draw(st.dates(date(2025, 1, 10), date(2026, 6, 1)))]
    for _ in range(draw(st.integers(1, 6))):
        nav_dates.append(nav_dates[-1] + timedelta(days=draw(st.integers(1, 7))))
    lo, hi = nav_dates[0] - timedelta(days=5), nav_dates[-1] + timedelta(days=5)
    flows = [
        (draw(st.dates(lo, hi)), draw(_nonzero_cents(10_000_000)))
        for _ in range(draw(st.integers(0, 14)))
    ]
    return nav_dates, flows


@example(scenario=([date(2026, 3, 13), date(2026, 3, 16)], [(date(2026, 3, 14), Decimal("10000.00"))]))
@example(scenario=(
    [date(2026, 3, 13), date(2026, 3, 16), date(2026, 3, 18)],
    [
        (date(2026, 3, 12), Decimal("500.00")), (date(2026, 3, 13), Decimal("1000.00")),
        (date(2026, 3, 14), Decimal("10000.00")), (date(2026, 3, 15), Decimal("-2500.00")),
        (date(2026, 3, 18), Decimal("300.00")), (date(2026, 3, 19), Decimal("999.00")),
    ],
))
@given(scenario=_nav_windows_strategy())
def test_property_half_open_cash_flow_windows_partition(
    scenario: tuple[list[date], list[tuple[date, Decimal]]],
) -> None:
    nav_dates, raw_flows = scenario
    d_0, d_k = nav_dates[0], nav_dates[-1]
    window_start = date(min([d_0, *(fd for fd, _ in raw_flows)]).year, 1, 1)

    completed = [_make_flow(f"cf-{i}", fd, amt, broker=f"b-{i}") for i, (fd, amt) in enumerate(raw_flows)]
    daily_all, monthly_all, yearly_all, cum_all = aggregate_completed_cash_flows(
        completed, start_date=window_start, end_date=d_k
    )
    # Independent oracle computed directly from raw_flows.
    oracle_daily: dict[str, Decimal] = {}
    for fd, amt in raw_flows:
        if window_start <= fd <= d_k:
            k = fd.isoformat()
            oracle_daily[k] = oracle_daily.get(k, Decimal("0.00")) + amt
    assert daily_all == oracle_daily
    assert cum_all == sum(oracle_daily.values(), Decimal("0.00"))

    gap_sum = Decimal("0.00")
    prev_nav: NAVHistory | None = None
    for nav_day in nav_dates:
        day_iso = nav_day.isoformat()
        snap = _light_snapshot(
            nav_day, window_start, {k: v for k, v in daily_all.items() if k <= day_iso},
            monthly_all, yearly_all, cum_all,
        )
        summary = snap.summary(last_nav=prev_nav)
        basis = NavCalculator.build_cash_flow_basis(
            nav_date=nav_day, last_nav=prev_nav,
            daily_cash_flow=summary["daily"], gap_cash_flow=summary["gap"],
        )
        exp_daily = sum((amt for fd, amt in raw_flows if fd == nav_day), Decimal("0.00"))
        if prev_nav is None:
            exp_gap = exp_daily
            exp_win = {"start": day_iso, "end": day_iso, "start_inclusive": True, "end_inclusive": True}
        else:
            exp_gap = sum((amt for fd, amt in raw_flows if prev_nav.date < fd <= nav_day), Decimal("0.00"))
            exp_win = {
                "start": prev_nav.date.isoformat(), "end": day_iso,
                "start_inclusive": False, "end_inclusive": True,
            }
        assert NavCalculator.quantize_money(summary["daily"]) == exp_daily
        assert NavCalculator.quantize_money(summary["gap"]) == exp_gap
        assert basis["cash_flow_column_semantics"] == "daily"
        assert NavCalculator.quantize_money(basis["daily_cash_flow"]) == exp_daily
        assert NavCalculator.quantize_money(basis["gap_cash_flow"]) == exp_gap
        assert basis["gap_window"] == exp_win

        gap_sum += NavCalculator.quantize_money(summary["gap"])
        prev_nav = NAVHistory(
            date=nav_day, account=_ACCOUNT, total_value=Decimal("10000.00"),
            shares=Decimal("10000.00"), nav=Decimal("1.000000"),
        )

    assert gap_sum == sum((amt for fd, amt in raw_flows if d_0 <= fd <= d_k), Decimal("0.00"))


# ---------------------------------------------------------------------------
# 2. Pure capital-flow unit NAV invariance (capital-bridge theorem)
# ---------------------------------------------------------------------------

@st.composite
def _exact_2dp_capital_bridge_strategy(draw: st.DrawFn) -> tuple[Decimal, Decimal, Decimal, int]:
    scale = draw(st.sampled_from([0, 1, 2, 4, 6]))
    lo_p, hi_p = {
        0: (1, 10),
        1: (1, 100),
        2: (10, 1_000),
        4: (1_000, 100_000),
        6: (100_000, 10_000_000),
    }[scale]
    p = draw(st.integers(lo_p, hi_p))
    denom = 10**scale
    step_cents = denom // math.gcd(p, denom)
    nav_0 = _oracle_q6(Decimal(p).scaleb(-scale))

    max_m = max(1, 50_000_000 // step_cents)
    m = draw(st.one_of(st.integers(1, min(max_m, 10)), st.integers(1, max_m)))
    if m > 1 and draw(st.booleans()):
        dm = -draw(st.one_of(st.integers(1, min(m - 1, 10)), st.integers(1, m - 1)))
    else:
        dm = draw(st.one_of(st.integers(0, min(max_m, 10)), st.integers(1, max_m)))

    shares_0 = Decimal(m * step_cents).scaleb(-2)
    delta_shares = Decimal(dm * step_cents).scaleb(-2)
    return shares_0, nav_0, delta_shares, draw(st.integers(1, 14))


@example(case=(Decimal("0.01"), Decimal("2.000000"), Decimal("0.01"), 1))
@example(case=(Decimal("0.02"), Decimal("2.000000"), Decimal("-0.01"), 1))
@example(case=(Decimal("1000.00"), Decimal("1.250000"), Decimal("8000.00"), 1))
@example(case=(Decimal("1000.00"), Decimal("1.250000"), Decimal("-800.00"), 1))
@example(case=(Decimal("1000.00"), Decimal("1.250000"), Decimal("8000.00"), 3))
@example(case=(Decimal("10000.00"), Decimal("1.234567"), Decimal("10000.00"), 1))
@given(case=_exact_2dp_capital_bridge_strategy())
def test_property_pure_capital_flow_preserves_unit_nav(
    case: tuple[Decimal, Decimal, Decimal, int],
) -> None:
    shares_0, nav_0, delta_shares, gap_days = case
    total_0 = shares_0 * nav_0
    gap_cf = delta_shares * nav_0
    assert total_0 == _oracle_q2(total_0) and gap_cf == _oracle_q2(gap_cf)
    total_0, gap_cf = _oracle_q2(total_0), _oracle_q2(gap_cf)
    total_1 = total_0 + gap_cf
    exp_shares = shares_0 + delta_shares
    exp_nav = _oracle_q6(nav_0)
    assert exp_shares > 0 and total_1 > 0

    prev_date = date(2026, 3, 13)
    today = prev_date + timedelta(days=gap_days)
    last_nav = NAVHistory(
        date=prev_date, account=_ACCOUNT, total_value=total_0,
        shares=shares_0, nav=exp_nav,
    )
    daily_cf = gap_cf if gap_days == 1 else Decimal("0.00")
    record, metrics = _produce_nav(
        today, _valuation(cash=total_1), last_nav,
        daily_cf, gap_cf, gap_cf, gap_cf, gap_cf, initial_value=total_0,
    )
    assert metrics["exact_decimals"]["share_change"] == delta_shares
    assert metrics["exact_decimals"]["shares"] == exp_shares
    assert metrics["exact_decimals"]["nav"] == exp_nav
    assert metrics["nav"] == float(exp_nav)
    assert record.exact_decimal("share_change") == delta_shares
    assert record.exact_decimal("shares") == exp_shares
    assert record.exact_decimal("nav") == exp_nav
    assert metrics["daily_appreciation"] == (0.0 if gap_days == 1 else None)
    NavCalculator.assert_nav_invariants(
        nav_record=record, last_nav=last_nav, daily_cash_flow=float(daily_cf),
        monthly_cash_flow=float(gap_cf), yearly_cash_flow=float(gap_cf),
        gap_cash_flow=float(gap_cf), cumulative_cash_flow=float(gap_cf),
        initial_value=float(total_0), require_finality=True,
    )


@st.composite
def _general_capital_bridge_strategy(draw: st.DrawFn) -> tuple[Decimal, Decimal, Decimal, int]:
    shares_0 = draw(_stratified_shares())
    nav_0, _total_0, gap_cf = _draw_prev_nav_and_valid_flow(
        draw, shares_0, half_cent=draw(st.booleans()), require_positive_total=True
    )
    return shares_0, nav_0, gap_cf, draw(st.integers(1, 14))


@example(case=(Decimal("0.01"), Decimal("2.000000"), Decimal("0.01"), 1))
@example(case=(Decimal("10.00"), Decimal("2.000000"), Decimal("-0.01"), 1))
@example(case=(Decimal("0.02"), Decimal("2.000000"), Decimal("-0.01"), 1))
@example(case=(Decimal("0.01"), Decimal("2.010000"), Decimal("-0.01"), 1))
@example(case=(Decimal("1000.00"), Decimal("2.000000"), Decimal("0.01"), 3))
@example(case=(Decimal("500000.00"), Decimal("1.234567"), Decimal("-1234.56"), 1))
@given(case=_general_capital_bridge_strategy())
def test_property_pure_capital_flow_general_matches_confirmed_share_oracle(
    case: tuple[Decimal, Decimal, Decimal, int],
) -> None:
    shares_0, nav_0, gap_cf, gap_days = case
    total_0 = max(_CENT, _oracle_q2(shares_0 * nav_0))
    total_1 = total_0 + gap_cf
    oracle_sc, oracle_shares, oracle_nav = _oracle_confirmed_nav(
        prev_shares=shares_0, prev_nav=nav_0, total_value=total_1, gap_cf=gap_cf
    )
    assert oracle_shares > 0 and total_1 > 0

    prev_date = date(2026, 3, 13)
    today = prev_date + timedelta(days=gap_days)
    last_nav = NAVHistory(
        date=prev_date, account=_ACCOUNT, total_value=total_0,
        shares=shares_0, nav=_oracle_q6(nav_0),
    )
    daily_cf = gap_cf if gap_days == 1 else Decimal("0.00")
    record, metrics = _produce_nav(
        today, _valuation(cash=total_1), last_nav,
        daily_cf, gap_cf, gap_cf, gap_cf, gap_cf, initial_value=total_0,
    )
    assert metrics["exact_decimals"]["share_change"] == oracle_sc
    assert metrics["exact_decimals"]["shares"] == oracle_shares
    assert metrics["exact_decimals"]["nav"] == oracle_nav
    assert metrics["shares_change"] == float(oracle_sc)
    assert metrics["shares"] == float(oracle_shares)
    assert metrics["nav"] == float(oracle_nav)
    assert record.exact_decimal("share_change") == oracle_sc
    assert record.exact_decimal("shares") == oracle_shares
    assert record.exact_decimal("nav") == oracle_nav
    assert metrics["daily_appreciation"] == (0.0 if gap_days == 1 else None)
    NavCalculator.assert_nav_invariants(
        nav_record=record, last_nav=last_nav, daily_cash_flow=float(daily_cf),
        monthly_cash_flow=float(gap_cf), yearly_cash_flow=float(gap_cf),
        gap_cash_flow=float(gap_cf), cumulative_cash_flow=float(gap_cf),
        initial_value=float(total_0), require_finality=True,
    )


@example(shares_0=Decimal("0.01"), nav_0=Decimal("2.000000"), extra=Decimal("0.00"), rem=Decimal("0.01"))
@example(shares_0=Decimal("10.00"), nav_0=Decimal("2.000000"), extra=Decimal("0.00"), rem=Decimal("0.01"))
@example(shares_0=Decimal("100.00"), nav_0=Decimal("1.250000"), extra=Decimal("0.00"), rem=Decimal("10.00"))
@example(shares_0=Decimal("100.00"), nav_0=Decimal("1.250000"), extra=Decimal("75.00"), rem=Decimal("10.00"))
@given(
    shares_0=_stratified_shares(), nav_0=_nav_dec(100_000, 10_000_000),
    extra=_cents(0, 1_000_000), rem=_cents(1, 1_000_000),
)
def test_property_over_redemption_non_positive_shares_fails_closed(
    shares_0: Decimal, nav_0: Decimal, extra: Decimal, rem: Decimal
) -> None:
    gap_cf = -(_min_zeroing_outflow(shares_0, nav_0) + extra)
    oracle_sc, oracle_shares, oracle_nav = _oracle_confirmed_nav(
        prev_shares=shares_0, prev_nav=nav_0, total_value=rem, gap_cf=gap_cf
    )
    assert oracle_shares <= 0 and oracle_nav == Decimal("1.000000")

    last_nav = NAVHistory(
        date=date(2026, 3, 13), account=_ACCOUNT,
        total_value=max(_CENT, _oracle_q2(shares_0 * nav_0)),
        shares=shares_0, nav=nav_0,
    )
    record, metrics = _produce_nav(
        date(2026, 3, 14), _valuation(cash=rem), last_nav, gap_cf, gap_cf, gap_cf, gap_cf, gap_cf
    )
    assert metrics["exact_decimals"]["share_change"] == oracle_sc
    assert metrics["exact_decimals"]["shares"] == oracle_shares
    assert metrics["exact_decimals"]["nav"] == Decimal("1.000000")
    assert metrics["shares"] <= 0.0 and metrics["nav"] == 1.0
    with pytest.raises(ValueError, match="非 CLOSED NAV 要求 shares > 0 且 nav 存在"):
        NavCalculator.assert_nav_invariants(
            nav_record=record, last_nav=last_nav, daily_cash_flow=float(gap_cf),
            monthly_cash_flow=float(gap_cf), yearly_cash_flow=float(gap_cf),
            gap_cash_flow=float(gap_cf), cumulative_cash_flow=float(gap_cf), require_finality=True,
        )


# ---------------------------------------------------------------------------
# 3. Consecutive-day PnL telescoping & MTD/YTD conservation
# ---------------------------------------------------------------------------

@st.composite
def _consecutive_days_strategy(draw: st.DrawFn) -> tuple[date, Decimal, list[tuple[Decimal, Decimal]]]:
    d_0 = draw(st.one_of(
        st.just(date(2025, 12, 31)), st.just(date(2026, 1, 31)),
        st.dates(date(2025, 11, 25), date(2026, 3, 1)),
    ))
    v_0 = draw(_cents(10_000_000, 50_000_000))
    steps = [
        (draw(_cents(5_000_000, 60_000_000)), draw(_cents(-50_000, 50_000)))
        for _ in range(draw(st.integers(2, 36)))
    ]
    return d_0, v_0, steps


@example(series=(
    date(2025, 12, 31), Decimal("100000.00"),
    [
        (Decimal("100000.00") + Decimal(i) * Decimal("0.30"), Decimal("0.10") if i % 2 else Decimal("0.20"))
        for i in range(1, 34)
    ],
))
@given(series=_consecutive_days_strategy())
def test_property_consecutive_daily_pnl_telescoping(
    series: tuple[date, Decimal, list[tuple[Decimal, Decimal]]],
) -> None:
    d_0, v_0, steps = series
    prev_nav = NAVHistory(
        date=d_0, account=_ACCOUNT, total_value=v_0, cash_value=v_0,
        stock_value=Decimal("0.00"), shares=v_0, nav=Decimal("1.000000"),
    )
    prev_month: NAVHistory | None = None
    prev_year: NAVHistory | None = None
    m_anchor = y_anchor = 0
    daily_pnls: list[Decimal] = []
    persisted_pnls: list[Decimal] = []
    m_cf = y_cf = cum_cf = Decimal("0.00")

    for idx, (v_i, cf_i) in enumerate(steps, start=1):
        day_i = d_0 + timedelta(days=idx)
        if day_i.month != prev_nav.date.month:
            prev_month, m_anchor, m_cf = prev_nav, idx - 1, Decimal("0.00")
        if day_i.year != prev_nav.date.year:
            prev_year, y_anchor, y_cf = prev_nav, idx - 1, Decimal("0.00")
        m_cf += cf_i
        y_cf += cf_i
        cum_cf += cf_i

        nav_i, metrics = _produce_nav(
            day_i, _valuation(cash=v_i), prev_nav, cf_i, cf_i, m_cf, y_cf, cum_cf,
            prev_month=prev_month, prev_year=prev_year, initial_value=v_0,
        )
        pnl_dec = metrics["exact_decimals"]["pnl"]
        assert pnl_dec is not None and nav_i.pnl is not None
        daily_pnls.append(pnl_dec)
        persisted_pnls.append(Decimal(str(nav_i.pnl)))

        if prev_month is not None:
            exp_mtd = v_i - prev_month.exact_decimal("total_value") - m_cf
            assert sum(daily_pnls[m_anchor:], Decimal("0.00")) == exp_mtd
            assert NavCalculator.calc_mtd_pnl_decimal(v_i, prev_month, m_cf) == exp_mtd
            assert metrics["exact_decimals"]["mtd_pnl"] == exp_mtd
            assert nav_i.exact_decimal("mtd_pnl") == exp_mtd
        if prev_year is not None:
            exp_ytd = v_i - prev_year.exact_decimal("total_value") - y_cf
            assert sum(daily_pnls[y_anchor:], Decimal("0.00")) == exp_ytd
            assert NavCalculator.calc_ytd_pnl_decimal(v_i, prev_year, y_cf) == exp_ytd
            assert metrics["exact_decimals"]["ytd_pnl"] == exp_ytd
            assert nav_i.exact_decimal("ytd_pnl") == exp_ytd
        prev_nav = nav_i

    oracle_total = steps[-1][0] - v_0 - sum((cf for _, cf in steps), Decimal("0.00"))
    assert sum(daily_pnls, Decimal("0.00")) == oracle_total
    assert abs(sum(persisted_pnls, Decimal("0.00")) - oracle_total) <= _CENT


# ---------------------------------------------------------------------------
# 4. Five-component valuation conservation & #181 negative pending / short option
# ---------------------------------------------------------------------------

@example(
    cash=Decimal("1000.00"), equity=Decimal("0.00"), fund=Decimal("500.00"),
    option=Decimal("0.00"), pending=Decimal("-200.00"),
    tamper_field="pending_asset_value_cny", tamper_delta=Decimal("0.01"),
)
@example(
    cash=Decimal("1000.00"), equity=Decimal("0.00"), fund=Decimal("500.00"),
    option=Decimal("-300.00"), pending=Decimal("-400.00"),
    tamper_field="option_value_cny", tamper_delta=Decimal("-0.01"),
)
@given(
    cash=_cents(-5_000_000, 20_000_000), equity=_cents(0, 20_000_000),
    fund=_cents(0, 20_000_000), option=_cents(-5_000_000, 5_000_000),
    pending=_cents(-5_000_000, 5_000_000),
    tamper_field=st.sampled_from([
        "total_value_cny", "cash_value_cny", "stock_value_cny",
        "fund_value_cny", "option_value_cny", "pending_asset_value_cny",
    ]),
    tamper_delta=_nonzero_cents(500_000),
)
def test_property_valuation_five_component_conservation(
    cash: Decimal, equity: Decimal, fund: Decimal, option: Decimal, pending: Decimal,
    tamper_field: str, tamper_delta: Decimal,
) -> None:
    val = _valuation(cash, equity, fund, option, pending)
    proj = NavCalculator.project_valuation(val)
    assert proj.total_value == proj.cash_value + proj.non_cash_value
    assert proj.non_cash_value == (
        proj.equity_value + proj.fund_value + proj.option_value + proj.pending_asset_value
    )
    if proj.total_value > 0:
        assert abs(proj.stock_weight + proj.cash_weight - Decimal("1")) <= Decimal("1e-6")
        rec, _ = _produce_nav(date(2026, 3, 14), val, None, Decimal("0.00"), Decimal("0.00"))
        NavCalculator.assert_nav_invariants(nav_record=rec, require_finality=True)
    else:
        assert proj.stock_weight == Decimal("0") and proj.cash_weight == Decimal("0")

    tampered = val.model_copy(
        update={tamper_field: float(Decimal(str(getattr(val, tamper_field))) + tamper_delta)}
    )
    with pytest.raises(ValueError, match="valuation decomposition mismatch"):
        NavCalculator.project_valuation(tampered)


# ---------------------------------------------------------------------------
# 5. Producer -> Validator round-trip oracle
# ---------------------------------------------------------------------------

def _draw_ref_nav(draw: st.DrawFn, nav_date: date) -> NAVHistory | None:
    if not draw(st.booleans()):
        return None
    return NAVHistory(
        date=nav_date, account=_ACCOUNT, total_value=draw(_cents(100, 50_000_000)),
        shares=draw(_cents(100, 50_000_000)), nav=draw(_nav_dec(200_000, 5_000_000)),
    )


@st.composite
def _roundtrip_strategy(draw: st.DrawFn) -> dict[str, Any]:
    mode = draw(st.sampled_from(["initial", "zero_cf", "with_cf_general", "with_cf_half_cent"]))
    today = draw(st.dates(date(2026, 1, 20), date(2026, 12, 20)))
    equity, fund = draw(_cents(0, 5_000_000)), draw(_cents(0, 5_000_000))
    option, pending = draw(_cents(-500_000, 500_000)), draw(_cents(-500_000, 500_000))
    non_cash = equity + fund + option + pending
    last_nav: NAVHistory | None = None
    daily_cf = gap_cf = Decimal("0.00")

    if mode == "initial":
        target_total = draw(_stratified_shares())
        daily_cf = gap_cf = draw(_cents(-500_000, 500_000))
    elif mode == "zero_cf":
        prev_s, prev_n = draw(_stratified_shares()), draw(_nav_dec())
        last_nav = NAVHistory(
            date=today - timedelta(days=draw(st.integers(1, 10))), account=_ACCOUNT,
            total_value=max(_CENT, _oracle_q2(prev_s * prev_n)),
            shares=prev_s, nav=prev_n,
        )
        target_total = max(_CENT, _oracle_q2(prev_s * draw(_nav_dec())))
    else:
        gap_days = draw(st.integers(1, 10))
        prev_s = draw(_stratified_shares())
        prev_n, prev_total, gap_cf = _draw_prev_nav_and_valid_flow(
            draw, prev_s, half_cent=(mode == "with_cf_half_cent"), require_positive_total=False
        )
        last_nav = NAVHistory(
            date=today - timedelta(days=gap_days), account=_ACCOUNT,
            total_value=prev_total, shares=prev_s, nav=prev_n,
        )
        daily_cf = gap_cf if gap_days == 1 else draw(_cents(-1_000_000, 1_000_000))
        confirmed_shares = _oracle_q2(prev_s + _oracle_q2(gap_cf / prev_n))
        target_total = max(_CENT, _oracle_q2(confirmed_shares * draw(_nav_dec())))

    return {
        "today": today,
        "valuation": _valuation(target_total - non_cash, equity, fund, option, pending),
        "last_nav": last_nav,
        "prev_month": _draw_ref_nav(draw, date(today.year, today.month, 1) - timedelta(days=1)),
        "prev_year": _draw_ref_nav(draw, date(today.year - 1, 12, 31)),
        "initial_value": draw(_cents(100, 50_000_000)) if draw(st.booleans()) else None,
        "daily_cf": daily_cf, "gap_cf": gap_cf,
    }


def _assert_roundtrip(s: dict[str, Any]) -> tuple[NAVHistory, dict[str, Any]]:
    cf = s["gap_cf"]
    rec, calc = _produce_nav(
        s["today"], s["valuation"], s["last_nav"], s["daily_cf"], cf, cf, cf, cf,
        prev_month=s["prev_month"], prev_year=s["prev_year"], initial_value=s["initial_value"],
    )
    persisted_total = _oracle_q2(Decimal(str(s["valuation"].total_value_cny)))
    if s["last_nav"] is not None:
        exp_sc, exp_shares, exp_nav = _oracle_confirmed_nav(
            prev_shares=s["last_nav"].exact_decimal("shares"),
            prev_nav=s["last_nav"].exact_decimal("nav"),
            total_value=persisted_total,
            gap_cf=cf,
        )
    else:
        exp_sc, exp_shares, exp_nav = _oracle_q2(cf), persisted_total, Decimal("1.000000")
    assert exp_shares > 0
    assert calc["exact_decimals"]["share_change"] == exp_sc
    assert calc["exact_decimals"]["shares"] == exp_shares
    assert calc["exact_decimals"]["nav"] == exp_nav
    assert rec.exact_decimal("share_change") == exp_sc
    assert rec.exact_decimal("shares") == exp_shares
    assert rec.exact_decimal("nav") == exp_nav

    kwargs: dict[str, Any] = {
        "last_nav": s["last_nav"], "prev_month_end_nav": s["prev_month"],
        "prev_year_end_nav": s["prev_year"], "daily_cash_flow": float(s["daily_cf"]),
        "monthly_cash_flow": float(cf), "yearly_cash_flow": float(cf),
        "gap_cash_flow": float(cf), "cumulative_cash_flow": float(cf), "require_finality": True,
        "initial_value": float(s["initial_value"]) if s["initial_value"] is not None else None,
    }
    NavCalculator.assert_nav_invariants(nav_record=rec, **kwargs)
    return rec, kwargs


@example(scenario={
    "today": date(2026, 3, 16),
    "valuation": _valuation(
        Decimal("60000.00"), Decimal("150000.00"), Decimal("52000.00"),
        Decimal("-1000.00"), Decimal("-1000.00"),
    ),
    "last_nav": NAVHistory(
        date=date(2026, 3, 13), account=_ACCOUNT, total_value=Decimal("250000.00"),
        shares=Decimal("200000.00"), nav=Decimal("1.250000"),
    ),
    "prev_month": None, "prev_year": None, "initial_value": Decimal("200000.00"),
    "daily_cf": Decimal("0.00"), "gap_cf": Decimal("10000.00"),
})
@example(scenario={
    "today": date(2026, 3, 14),
    "valuation": _valuation(Decimal("0.03")),
    "last_nav": NAVHistory(
        date=date(2026, 3, 13), account=_ACCOUNT, total_value=Decimal("0.02"),
        shares=Decimal("0.01"), nav=Decimal("2.000000"),
    ),
    "prev_month": None, "prev_year": None, "initial_value": Decimal("0.02"),
    "daily_cf": Decimal("0.01"), "gap_cf": Decimal("0.01"),
})
@example(scenario={
    "today": date(2026, 3, 14),
    "valuation": _valuation(Decimal("0.03")),
    "last_nav": NAVHistory(
        date=date(2026, 3, 13), account=_ACCOUNT, total_value=Decimal("0.04"),
        shares=Decimal("0.02"), nav=Decimal("2.000000"),
    ),
    "prev_month": None, "prev_year": None, "initial_value": Decimal("0.04"),
    "daily_cf": Decimal("-0.01"), "gap_cf": Decimal("-0.01"),
})
@example(scenario={
    "today": date(2026, 3, 14),
    "valuation": _valuation(Decimal("19.99")),
    "last_nav": NAVHistory(
        date=date(2026, 3, 13), account=_ACCOUNT, total_value=Decimal("20.00"),
        shares=Decimal("10.00"), nav=Decimal("2.000000"),
    ),
    "prev_month": None, "prev_year": None, "initial_value": Decimal("20.00"),
    "daily_cf": Decimal("-0.01"), "gap_cf": Decimal("-0.01"),
})
@given(scenario=_roundtrip_strategy())
def test_property_roundtrip_oracle_accepts_valid_generated_nav(scenario: dict[str, Any]) -> None:
    _assert_roundtrip(scenario)


def test_roundtrip_oracle_shrunk_small_shares_confirmed_nav() -> None:
    last_nav = NAVHistory(
        date=date(2026, 3, 13), account=_ACCOUNT, total_value=Decimal("0.02"),
        shares=Decimal("0.01"), nav=Decimal("2.000000"),
    )
    gap_cf = Decimal("0.01")
    record, calc = _produce_nav(
        date(2026, 3, 14), _valuation(cash=Decimal("0.03")), last_nav,
        gap_cf, gap_cf, gap_cf, gap_cf, gap_cf,
    )
    assert calc["exact_decimals"]["share_change"] == Decimal("0.01")
    assert calc["exact_decimals"]["shares"] == Decimal("0.02")
    assert calc["exact_decimals"]["nav"] == Decimal("1.500000")
    assert record.exact_decimal("share_change") == Decimal("0.01")
    assert record.exact_decimal("shares") == Decimal("0.02")
    assert record.exact_decimal("nav") == Decimal("1.500000")
    assert record.shares == 0.02 and record.nav == 1.5
    NavCalculator.assert_nav_invariants(
        nav_record=record, last_nav=last_nav, daily_cash_flow=float(gap_cf),
        monthly_cash_flow=float(gap_cf), yearly_cash_flow=float(gap_cf),
        gap_cash_flow=float(gap_cf), cumulative_cash_flow=float(gap_cf), require_finality=True,
    )
    stale_unconfirmed = record.model_copy(deep=True, update={"nav": Decimal("2.000000")})
    with pytest.raises(ValueError, match="nav 不等于 total_value / shares"):
        NavCalculator.assert_nav_invariants(
            nav_record=stale_unconfirmed, last_nav=last_nav, daily_cash_flow=float(gap_cf),
            monthly_cash_flow=float(gap_cf), yearly_cash_flow=float(gap_cf),
            gap_cash_flow=float(gap_cf), cumulative_cash_flow=float(gap_cf), require_finality=True,
        )


@given(
    scenario=_roundtrip_strategy(),
    money_delta=_nonzero_cents(100_000),
    nav_delta=st.one_of(st.integers(3, 500_000), st.integers(-500_000, -3)).map(
        lambda v: Decimal(v).scaleb(-6)
    ),
    window_field=st.sampled_from(["start", "end", "start_inclusive", "end_inclusive"]),
)
def test_property_roundtrip_oracle_rejects_perturbations(
    scenario: dict[str, Any], money_delta: Decimal, nav_delta: Decimal, window_field: str
) -> None:
    record, kwargs = _assert_roundtrip(scenario)
    for attr, delta in (
        ("total_value", money_delta), ("shares", money_delta),
        ("nav", nav_delta), ("cash_flow", money_delta),
    ):
        mutated = record.model_copy(deep=True)
        setattr(mutated, attr, record.exact_decimal(attr) + delta)
        with pytest.raises(ValueError):
            NavCalculator.assert_nav_invariants(nav_record=mutated, **kwargs)

    bad_gap = record.model_copy(deep=True)
    bad_gap.details["cash_flow_basis"]["gap_cash_flow"] = float(scenario["gap_cf"] + money_delta)
    with pytest.raises(ValueError):
        NavCalculator.assert_nav_invariants(nav_record=bad_gap, **kwargs)
    with pytest.raises(ValueError):
        NavCalculator.assert_nav_invariants(
            nav_record=record, **{**kwargs, "gap_cash_flow": float(scenario["gap_cf"] + money_delta)}
        )

    bad_win = record.model_copy(deep=True)
    gw = bad_win.details["cash_flow_basis"]["gap_window"]
    if window_field == "start":
        gw["start"] = (date.fromisoformat(gw["start"]) - timedelta(days=1)).isoformat()
    elif window_field == "end":
        gw["end"] = (date.fromisoformat(gw["end"]) + timedelta(days=1)).isoformat()
    else:
        gw[window_field] = not gw[window_field]
    with pytest.raises(ValueError):
        NavCalculator.assert_nav_invariants(nav_record=bad_win, **kwargs)


# ---------------------------------------------------------------------------
# 6. CLOSED row exact decomposition & half-cent carry split defense
# ---------------------------------------------------------------------------

def _subcent(lo: int = -500_000, hi: int = 5_000_000) -> st.SearchStrategy[Decimal]:
    return st.integers(lo, hi).map(lambda v: Decimal(v).scaleb(-4))


@example(cash=Decimal("40.00"), non_cash=Decimal("60.00"), mismatch=Decimal("0"))
@example(cash=Decimal("100.004"), non_cash=Decimal("100.004"), mismatch=Decimal("0"))
@example(cash=Decimal("50.005"), non_cash=Decimal("50.005"), mismatch=Decimal("0"))
@example(cash=Decimal("0.002"), non_cash=Decimal("0.002"), mismatch=Decimal("0"))
@example(cash=Decimal("40.00"), non_cash=Decimal("50.00"), mismatch=Decimal("10.00"))
@given(
    cash=_subcent(), non_cash=_subcent(),
    mismatch=st.one_of(st.just(Decimal("0")), _subcent(-10_000, 10_000)),
)
def test_property_closed_nav_target_decomposition(
    cash: Decimal, non_cash: Decimal, mismatch: Decimal
) -> None:
    total = cash + non_cash + mismatch
    q_c, q_nc, q_t = (
        NavCalculator.quantize_money(cash),
        NavCalculator.quantize_money(non_cash),
        NavCalculator.quantize_money(total),
    )
    if not (total == cash + non_cash and q_t == q_c + q_nc and q_t > 0):
        with pytest.raises(ValueError):
            ClosedNavTarget.build(total_value=total, cash_value=cash, non_cash_value=non_cash)
        return

    target = ClosedNavTarget.build(total_value=total, cash_value=cash, non_cash_value=non_cash)
    assert target.total_value == q_t == target.cash_value + target.non_cash_value
    assert target.shares == Decimal("0.00") and target.nav == Decimal("1.000000")

    closed_date = date(2026, 3, 20)
    closed_nav = NAVHistory(
        date=closed_date, account=_ACCOUNT, total_value=target.total_value,
        cash_value=target.cash_value, stock_value=target.non_cash_value, fund_value=Decimal("0.00"),
        stock_weight=NavCalculator.quantize_weight(target.non_cash_value / target.total_value),
        cash_weight=NavCalculator.quantize_weight(target.cash_value / target.total_value),
        shares=target.shares, nav=target.nav, cash_flow=Decimal("0.00"), share_change=Decimal("0.00"),
        details={
            "status": "CLOSED",
            "finality": _finality(closed_date, status="closed", writer="close-nav"),
            "cash_flow_basis": NavCalculator.build_cash_flow_basis(
                nav_date=closed_date, last_nav=None,
                daily_cash_flow=Decimal("0.00"), gap_cash_flow=Decimal("0.00"),
            ),
        },
    )
    NavCalculator.assert_nav_invariants(nav_record=closed_nav, require_finality=True)
    for attr, bad_val in (
        ("shares", Decimal("0.01")), ("nav", Decimal("1.000001")), ("share_change", Decimal("0.01"))
    ):
        tampered = closed_nav.model_copy(deep=True)
        setattr(tampered, attr, bad_val)
        with pytest.raises(ValueError, match="CLOSED NAV"):
            NavCalculator.assert_nav_invariants(nav_record=tampered, require_finality=True)


@pytest.mark.parametrize("bad_val", [None, "NaN", "Infinity", float("nan"), True])
def test_closed_nav_target_rejects_nonfinite(bad_val: Any) -> None:
    with pytest.raises(ValueError):
        ClosedNavTarget.build(total_value=bad_val, cash_value=Decimal("10.00"), non_cash_value=Decimal("10.00"))


# ---------------------------------------------------------------------------
# 7. Cash-flow direction consistency & aggregation permutation invariance
# ---------------------------------------------------------------------------

@example(flow_date=date(2026, 3, 14), amount=Decimal("0.01"), currency="CNY", fx_rate=Decimal("1"))
@example(flow_date=date(2026, 3, 14), amount=Decimal("-0.01"), currency="USD", fx_rate=Decimal("7.2500"))
@given(
    flow_date=st.dates(date(2025, 1, 1), date(2026, 12, 31)),
    amount=_nonzero_cents(),
    currency=st.sampled_from(["CNY", "USD", "HKD"]),
    fx_rate=st.integers(5_000, 100_000).map(lambda v: Decimal(v).scaleb(-4)),
)
def test_property_cash_flow_direction_consistency(
    flow_date: date, amount: Decimal, currency: str, fx_rate: Decimal
) -> None:
    rate = Decimal("1") if currency == "CNY" else fx_rate
    exp_dir = CashFlowType.DEPOSIT.value if amount > 0 else CashFlowType.WITHDRAW.value
    opp_dir = CashFlowType.WITHDRAW.value if amount > 0 else CashFlowType.DEPOSIT.value

    base = {
        "flow_date": flow_date, "account": _ACCOUNT, "broker": "b-a",
        "amount": amount, "currency": currency,
    }
    manual = ManualCashFlowFacts.require(RawCashFlowRecord(record_id="cf-1", raw_fields=base))
    assert expected_cash_flow_type(manual) == exp_dir

    valid = {
        **base, "flow_type": exp_dir, "exchange_rate": rate,
        "cny_amount": (manual.amount * rate).quantize(_CENT, rounding=ROUND_HALF_UP),
        "dedup_key": manual.expected_dedup_key, "source": "manual",
    }
    assert CompletedCashFlowFacts.require(RawCashFlowRecord("cf-1", valid)).flow_type == exp_dir

    with pytest.raises(CashFlowContractError) as exc_info:
        CompletedCashFlowFacts.require(RawCashFlowRecord("cf-1", {**valid, "flow_type": opp_dir}))
    assert "FLOW_TYPE_SIGN_MISMATCH" in {i.reason_code for i in exc_info.value.issues}


@pytest.mark.parametrize(
    ("bad_amount", "expected_reason"),
    [
        (0, "AMOUNT_ZERO"),
        (Decimal("0.004"), "AMOUNT_ZERO"),
        (Decimal("-0.004"), "AMOUNT_ZERO"),
        (True, "AMOUNT_INVALID"),
        (False, "AMOUNT_INVALID"),
        (float("nan"), "AMOUNT_INVALID"),
        (float("inf"), "AMOUNT_INVALID"),
        ("NaN", "AMOUNT_INVALID"),
        (None, "AMOUNT_MISSING"),
    ],
)
def test_cash_flow_rejects_zero_bool_and_nonfinite_amounts(
    bad_amount: Any, expected_reason: str
) -> None:
    raw = RawCashFlowRecord(
        record_id="cf-bad",
        raw_fields={
            "flow_date": date(2026, 3, 14), "account": _ACCOUNT, "broker": "b-a",
            "amount": bad_amount, "currency": "CNY", "flow_type": CashFlowType.DEPOSIT.value,
            "exchange_rate": Decimal("1"), "cny_amount": Decimal("0.00"),
            "dedup_key": "0000000000000000", "source": "manual",
        },
    )
    with pytest.raises(CashFlowContractError) as exc_info:
        CompletedCashFlowFacts.require(raw)
    assert [(i.field, i.reason_code) for i in exc_info.value.issues] == [
        ("amount", expected_reason)
    ]


@st.composite
def _permuted_flows_strategy(
    draw: st.DrawFn,
) -> tuple[date, date, date | None, list[CompletedCashFlowFacts], list[CompletedCashFlowFacts]]:
    start_date = date(2025, 1, 1)
    end_date = draw(st.dates(date(2025, 2, 1), date(2026, 12, 31)))
    prev_date = draw(st.one_of(st.none(), st.dates(date(2025, 1, 1), end_date - timedelta(days=1))))
    pool = draw(st.lists(st.dates(date(2024, 12, 15), end_date + timedelta(days=10)), min_size=1, max_size=4))
    rows = [
        _make_flow(
            f"cf-{i}", draw(st.sampled_from(pool)), draw(_nonzero_cents(10_000_000)),
            currency=(ccy := draw(st.sampled_from(["CNY", "USD", "HKD"]))),
            rate=Decimal("1") if ccy == "CNY" else Decimal(draw(st.integers(5_000, 90_000))).scaleb(-4),
            broker=f"b-{i}",
        )
        for i in range(draw(st.integers(0, 14)))
    ]
    return start_date, end_date, prev_date, rows, draw(st.permutations(rows))


_SAME_DAY_FLOWS = [
    _make_flow("cf-1", date(2026, 3, 14), Decimal("10000.00"), broker="b-1"),
    _make_flow("cf-2", date(2026, 3, 14), Decimal("-3500.25"), broker="b-2"),
    _make_flow("cf-3", date(2026, 3, 14), Decimal("500.00"), "USD", Decimal("7.2345"), broker="b-3"),
    _make_flow("cf-4", date(2026, 3, 16), Decimal("-200.00"), "HKD", Decimal("0.9215"), broker="b-4"),
]


@example(batch=(
    date(2026, 1, 1), date(2026, 3, 16), date(2026, 3, 13), _SAME_DAY_FLOWS,
    [_SAME_DAY_FLOWS[2], _SAME_DAY_FLOWS[0], _SAME_DAY_FLOWS[3], _SAME_DAY_FLOWS[1]],
))
@given(batch=_permuted_flows_strategy())
def test_property_cash_flow_aggregation_permutation_invariance(
    batch: tuple[date, date, date | None, list[CompletedCashFlowFacts], list[CompletedCashFlowFacts]],
) -> None:
    start_date, end_date, prev_date, rows, permuted = batch
    agg_a = aggregate_completed_cash_flows(rows, start_date=start_date, end_date=end_date)
    agg_b = aggregate_completed_cash_flows(permuted, start_date=start_date, end_date=end_date)
    assert agg_a == agg_b

    # Independent oracle from raw CompletedCashFlowFacts.cny_amount.
    exp_daily: dict[str, Decimal] = {}
    exp_monthly: dict[str, Decimal] = {}
    exp_yearly: dict[str, Decimal] = {}
    exp_cum = Decimal("0.00")
    for f in rows:
        if start_date <= f.flow_date <= end_date:
            d_k, m_k, y_k = f.flow_date.isoformat(), f.flow_date.strftime("%Y-%m"), f.flow_date.strftime("%Y")
            exp_daily[d_k] = exp_daily.get(d_k, Decimal("0.00")) + f.cny_amount
            exp_monthly[m_k] = exp_monthly.get(m_k, Decimal("0.00")) + f.cny_amount
            exp_yearly[y_k] = exp_yearly.get(y_k, Decimal("0.00")) + f.cny_amount
            exp_cum += f.cny_amount
    assert agg_a == (exp_daily, exp_monthly, exp_yearly, exp_cum)

    snap_a = _light_snapshot(end_date, start_date, *agg_a)
    snap_b = _light_snapshot(end_date, start_date, *agg_b)
    assert snap_a.summary(last_nav=None) == snap_b.summary(last_nav=None)
    if prev_date is not None:
        prev_nav = NAVHistory(
            date=prev_date, account=_ACCOUNT, total_value=Decimal("10000.00"),
            shares=Decimal("10000.00"), nav=Decimal("1.000000"),
        )
        assert snap_a.summary(last_nav=prev_nav) == snap_b.summary(last_nav=prev_nav)
