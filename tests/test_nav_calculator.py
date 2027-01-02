from datetime import date
from decimal import Decimal
import logging
from types import SimpleNamespace

import pytest

from src.domain.nav_calculator import ClosedNavTarget, NavCalculator
from src.models import NAVHistory, PortfolioValuation


def test_nav_calculator_period_metrics_and_yearly_mutation():
    prev_year = NAVHistory(date=date(2024, 12, 31), account="a", total_value=1000.0, nav=1.0, shares=1000.0)
    prev_month = NAVHistory(date=date(2025, 2, 28), account="a", total_value=1100.0, nav=1.1, shares=1000.0)
    yesterday = NAVHistory(date=date(2025, 3, 13), account="a", total_value=1200.0, nav=1.2, shares=1000.0)
    yearly_data = {
        "2025": {
            "prev_end": prev_year,
            "end": NAVHistory(date=date(2025, 12, 31), account="a", total_value=1300.0, nav=1.3),
            "cash_flow": 50.0,
        }
    }

    result = NavCalculator.calc_nav_metrics(
        today=date(2025, 3, 14),
        total_value=1320.0,
        yesterday_nav=yesterday,
        prev_year_end_nav=prev_year,
        prev_month_end_nav=prev_month,
        last_nav=yesterday,
        yearly_data=yearly_data,
        daily_cash_flow=120.0,
        monthly_cash_flow=120.0,
        yearly_cash_flow=120.0,
        cumulative_cash_flow=120.0,
        start_year=2025,
        initial_value=1000.0,
        gap_cash_flow=120.0,
    )

    assert result["shares"] == 1100.0
    assert result["shares_change"] == 100.0
    assert result["nav"] == 1.2
    assert result["daily_appreciation"] == 0.0
    assert result["month_appreciation"] == 100.0
    assert result["year_appreciation"] == 200.0
    assert yearly_data["2025"]["nav_change"] == pytest.approx(0.3)
    assert yearly_data["2025"]["appreciation"] == 250.0


@pytest.mark.parametrize("pending,option", [(0, 0), (150, 0), (0, -20), (150, -20)])
def test_nav_calculator_build_and_validate_nav_record(pending, option):
    valuation = PortfolioValuation(
        account="a",
        total_value_cny=1100.0,
        cash_value_cny=100.0,
        stock_value_cny=1000.0 - pending - option,
        pending_asset_value_cny=pending, option_value_cny=option,
    )
    nav = NavCalculator.build_nav_record(
        today=date(2025, 3, 14),
        account="a",
        valuation=valuation,
        stock_value=1000.0,
        cash_value=100.0,
        total_value=1100.0,
        stock_ratio=1000 / 1100,
        cash_ratio=100 / 1100,
        daily_cash_flow=100.0,
        monthly_cash_flow=100.0,
        yearly_cash_flow=100.0,
        yearly_data={"2025": {"nav_change": 0.0, "appreciation": 0.0, "cash_flow": 100.0}},
        cumulative_cash_flow=100.0,
        start_year=2025,
        shares=1100.0,
        shares_change=100.0,
        nav=1.0,
        month_nav_change=0.0,
        year_nav_change=0.0,
        cumulative_nav_change=0.0,
        daily_appreciation=0.0,
        month_appreciation=0.0,
        year_appreciation=0.0,
        cumulative_appreciation=0.0,
        initial_value=1000.0,
        first_year_data=None,
        cagr=0.0,
    )

    NavCalculator.assert_nav_invariants(
        nav_record=nav,
        last_nav=NAVHistory(date=date(2025, 3, 13), account="a", total_value=1000.0, nav=1.0, shares=1000.0),
        prev_month_end_nav=NAVHistory(date=date(2025, 2, 28), account="a", total_value=1000.0, nav=1.0),
        prev_year_end_nav=NAVHistory(date=date(2024, 12, 31), account="a", total_value=1000.0, nav=1.0),
        daily_cash_flow=100.0,
        monthly_cash_flow=100.0,
        yearly_cash_flow=100.0,
        gap_cash_flow=100.0,
        initial_value=1000.0,
        cumulative_cash_flow=100.0,
    )


def test_nav_calculator_validate_rejects_inconsistent_total():
    nav = NAVHistory(
        date=date(2025, 3, 14),
        account="a",
        total_value=1200.0,
        cash_value=100.0,
        stock_value=1000.0,
        stock_weight=0.9,
        cash_weight=0.1,
        shares=1200.0,
        nav=1.0,
        cash_flow=0.0,
        share_change=0.0,
    )

    with pytest.raises(ValueError, match="total_value 不等于 stock_value \\+ cash_value"):
        NavCalculator.assert_nav_invariants(nav_record=nav)


def test_nav_valuation_projection_has_one_non_cash_definition():
    projection = NavCalculator.project_valuation(
        PortfolioValuation(
            account="a",
            total_value_cny=1000.0,
            cash_value_cny=200.0,
            stock_value_cny=700.0,
            fund_value_cny=100.0,
            cn_asset_value=500.0,
            us_asset_value=300.0,
        )
    )

    assert float(projection.non_cash_value) == 800.0
    assert float(projection.fund_value) == 100.0
    assert float(projection.total_value) == 1000.0
    assert float(projection.stock_weight) == 0.8
    assert float(projection.cash_weight) == 0.2


def test_nav_valuation_projection_rejects_runtime_total_drift():
    with pytest.raises(ValueError, match="valuation decomposition mismatch"):
        NavCalculator.project_valuation(
            PortfolioValuation(
                account="a",
                total_value_cny=999.0,
                cash_value_cny=200.0,
                stock_value_cny=700.0,
                fund_value_cny=100.0,
            )
        )


def test_nav_valuation_projection_decomposes_at_persisted_precision():
    projection = NavCalculator.project_valuation(
        SimpleNamespace(
            total_value_cny="0.02",
            cash_value_cny="0.005",
            stock_value_cny="0.005",
            fund_value_cny="0",
            cn_asset_value="0",
            us_asset_value="0",
            hk_asset_value="0",
        )
    )

    assert projection.total_value == projection.cash_value + projection.non_cash_value
    assert float(projection.total_value) == 0.02


def test_nav_final_invariants_validate_full_dataset_fingerprint_and_finality():
    dataset = SimpleNamespace(
        details=lambda: {
            "contract_version": "pm.cash_flow.dataset.v1",
            "financial_fingerprint": "financial",
            "full_fingerprint": "full",
        }
    )
    nav = NAVHistory(
        date=date(2026, 3, 19),
        account="a",
        total_value=100.0,
        cash_value=20.0,
        stock_value=80.0,
        stock_weight=0.8,
        cash_weight=0.2,
        shares=100.0,
        nav=1.0,
        cash_flow=0.0,
        share_change=0.0,
        details={
            "cash_flow_basis": NavCalculator.build_cash_flow_basis(
                nav_date=date(2026, 3, 19),
                last_nav=None,
                daily_cash_flow=0,
                gap_cash_flow=0,
                cash_flow_dataset=dataset,
            ),
            "finality": {
                "version": 1,
                "status": "manual",
                "nav_date": "2026-03-19",
                "valuation_as_of": None,
                "writer": "nav-record",
                "write_reason": "test",
            },
        },
    )

    NavCalculator.assert_nav_invariants(
        nav_record=nav,
        cash_flow_dataset=dataset,
        require_finality=True,
    )

    nav.details["cash_flow_basis"]["dataset_full_fingerprint"] = "drift"
    with pytest.raises(ValueError, match="full_fingerprint"):
        NavCalculator.assert_nav_invariants(
            nav_record=nav,
            cash_flow_dataset=dataset,
            require_finality=True,
        )

    nav.details["cash_flow_basis"]["dataset_full_fingerprint"] = "full"
    nav.details["finality"]["writer"] = "daily-nav-job"
    with pytest.raises(ValueError, match="writer/status"):
        NavCalculator.assert_nav_invariants(
            nav_record=nav,
            cash_flow_dataset=dataset,
            require_finality=True,
        )

    nav.details["finality"]["writer"] = "nav-record"
    nav.details["finality"]["valuation_as_of"] = "not-an-iso-datetime"
    with pytest.raises(ValueError, match="invalid_valuation_as_of"):
        NavCalculator.assert_nav_invariants(
            nav_record=nav,
            cash_flow_dataset=dataset,
            require_finality=True,
        )


@pytest.mark.parametrize(
    "values,error",
    [
        (("NaN", 1, 0), "finite"),
        ((100, 40, 50), "decomposition mismatch"),
        (("100.005", "50.004", "50.001"), "persisted money precision"),
    ],
)
def test_closed_nav_target_rejects_nonfinite_or_unstable_decomposition(values, error):
    with pytest.raises(ValueError, match=error):
        ClosedNavTarget.build(
            total_value=values[0],
            cash_value=values[1],
            non_cash_value=values[2],
        )


def test_closed_nav_target_owns_fixed_share_and_nav_values():
    target = ClosedNavTarget.build(
        total_value=100,
        cash_value=40,
        non_cash_value=60,
    )

    assert target.shares == 0
    assert target.nav == 1


def test_nav_metrics_rejects_incomplete_previous_nav_evidence():
    previous = NAVHistory(
        date=date(2025, 3, 13),
        account="a",
        total_value=1000.0,
        nav=1.0,
        shares=None,
    )

    with pytest.raises(ValueError, match="previous NAV requires nav and shares"):
        NavCalculator.calc_nav_metrics(
            today=date(2025, 3, 14),
            total_value=1000.0,
            yesterday_nav=previous,
            prev_year_end_nav=None,
            prev_month_end_nav=None,
            last_nav=previous,
            yearly_data={},
            daily_cash_flow=0.0,
            monthly_cash_flow=0.0,
            yearly_cash_flow=0.0,
            cumulative_cash_flow=0.0,
            start_year=2025,
            initial_value=1000.0,
        )


def _make_cash_nav(
    nav_date: date,
    *,
    total_value: Decimal,
    shares: Decimal,
    nav: Decimal,
) -> NAVHistory:
    return NAVHistory(
        date=nav_date,
        account="a",
        total_value=total_value,
        cash_value=total_value,
        stock_value=Decimal("0.00"),
        stock_weight=Decimal("0"),
        cash_weight=Decimal("1"),
        shares=shares,
        nav=nav,
        cash_flow=Decimal("0.00"),
        share_change=Decimal("0.00"),
    )


def _calc_and_build_cash_nav(
    *,
    today: date,
    total_value: Decimal,
    last_nav,
    cash_flow: Decimal,
):
    calc = NavCalculator.calc_nav_metrics(
        today=today,
        total_value=total_value,
        yesterday_nav=last_nav,
        prev_year_end_nav=None,
        prev_month_end_nav=None,
        last_nav=last_nav,
        yearly_data={},
        daily_cash_flow=cash_flow,
        monthly_cash_flow=cash_flow,
        yearly_cash_flow=cash_flow,
        cumulative_cash_flow=cash_flow,
        start_year=today.year,
        initial_value=None,
        gap_cash_flow=cash_flow,
    )
    persisted_total = NavCalculator.quantize_money(total_value)
    valuation = PortfolioValuation(
        account="a",
        total_value_cny=float(persisted_total),
        cash_value_cny=float(persisted_total),
        stock_value_cny=0.0,
    )
    nav_record = NavCalculator.build_nav_record(
        today=today,
        account="a",
        valuation=valuation,
        stock_value=Decimal("0.00"),
        cash_value=persisted_total,
        total_value=persisted_total,
        stock_ratio=Decimal("0"),
        cash_ratio=Decimal("1") if persisted_total > 0 else Decimal("0"),
        daily_cash_flow=cash_flow,
        monthly_cash_flow=cash_flow,
        yearly_cash_flow=cash_flow,
        yearly_data={},
        cumulative_cash_flow=cash_flow,
        start_year=today.year,
        **calc,
    )
    return calc, nav_record


def _assert_cash_nav_invariants(
    nav_record: NAVHistory,
    *,
    last_nav,
    cash_flow: Decimal,
) -> None:
    cf = float(cash_flow)
    NavCalculator.assert_nav_invariants(
        nav_record=nav_record,
        last_nav=last_nav,
        daily_cash_flow=cf,
        monthly_cash_flow=cf,
        yearly_cash_flow=cf,
        gap_cash_flow=cf,
        cumulative_cash_flow=cf,
    )


def _assert_share_and_nav(
    calc: dict,
    nav_record: NAVHistory,
    *,
    share_change: Decimal,
    shares: Decimal,
    nav: Decimal,
) -> None:
    assert calc["shares_change"] == float(share_change)
    assert calc["shares"] == float(shares)
    assert calc["nav"] == float(nav)
    assert calc["exact_decimals"]["share_change"] == share_change
    assert calc["exact_decimals"]["shares"] == shares
    assert calc["exact_decimals"]["nav"] == nav
    assert nav_record.share_change == float(share_change)
    assert nav_record.shares == float(shares)
    assert nav_record.nav == float(nav)


@pytest.mark.parametrize(
    "prev_shares,cash_flow,total_value,expected_change,expected_shares,expected_nav,expected_pnl",
    [
        (Decimal("0.01"), Decimal("0.01"), Decimal("0.03"), Decimal("0.01"), Decimal("0.02"), Decimal("1.500000"), 0.0),
        (Decimal("10.00"), Decimal("-0.01"), Decimal("19.99"), Decimal("-0.01"), Decimal("9.99"), Decimal("2.001001"), 0.0),
        (Decimal("0.01"), Decimal("0.00"), Decimal("0.024"), Decimal("0.00"), Decimal("0.01"), Decimal("2.000000"), 0.004),
    ],
)
def test_nav_metrics_quantizes_shares_before_nav(
    prev_shares: Decimal,
    cash_flow: Decimal,
    total_value: Decimal,
    expected_change: Decimal,
    expected_shares: Decimal,
    expected_nav: Decimal,
    expected_pnl: float,
):
    last_nav = _make_cash_nav(
        date(2026, 3, 18),
        total_value=prev_shares * Decimal("2"),
        shares=prev_shares,
        nav=Decimal("2.000000"),
    )

    calc, nav_record = _calc_and_build_cash_nav(
        today=date(2026, 3, 19),
        total_value=total_value,
        last_nav=last_nav,
        cash_flow=cash_flow,
    )

    _assert_share_and_nav(
        calc, nav_record,
        share_change=expected_change, shares=expected_shares, nav=expected_nav,
    )
    assert calc["daily_appreciation"] == pytest.approx(expected_pnl)
    _assert_cash_nav_invariants(nav_record, last_nav=last_nav, cash_flow=cash_flow)

    if cash_flow == Decimal("-0.01"):
        unaligned = nav_record.model_copy(
            update={
                "shares": prev_shares,
                "nav": NavCalculator.quantize_nav(Decimal("19.99") / prev_shares),
            }
        )
        with pytest.raises(ValueError, match="shares 与上期份额及 gap cash flow 不一致"):
            _assert_cash_nav_invariants(unaligned, last_nav=last_nav, cash_flow=cash_flow)


@pytest.mark.parametrize(
    "initial_shares,expected_nav",
    [
        (Decimal("1000.00"), Decimal("1.999990")),
        (Decimal("4999.00"), Decimal("1.999998")),
    ],
)
def test_nav_metrics_round_trip_small_deposit_and_next_day_zero_flow_no_jump(
    initial_shares: Decimal,
    expected_nav: Decimal,
):
    day0_total = initial_shares * Decimal("2")
    day0 = _make_cash_nav(
        date(2026, 3, 18),
        total_value=day0_total,
        shares=initial_shares,
        nav=Decimal("2.000000"),
    )

    day1_total = day0_total + Decimal("0.01")
    day1_shares = initial_shares + Decimal("0.01")
    calc1, rec1 = _calc_and_build_cash_nav(
        today=date(2026, 3, 19),
        total_value=day1_total,
        last_nav=day0,
        cash_flow=Decimal("0.01"),
    )
    _assert_share_and_nav(
        calc1, rec1,
        share_change=Decimal("0.01"), shares=day1_shares, nav=expected_nav,
    )
    _assert_cash_nav_invariants(rec1, last_nav=day0, cash_flow=Decimal("0.01"))

    reloaded_day1 = NAVHistory.model_validate(rec1.model_dump())
    calc2, rec2 = _calc_and_build_cash_nav(
        today=date(2026, 3, 20),
        total_value=day1_total,
        last_nav=reloaded_day1,
        cash_flow=Decimal("0.00"),
    )
    _assert_share_and_nav(
        calc2, rec2,
        share_change=Decimal("0.00"), shares=day1_shares, nav=expected_nav,
    )
    assert rec2.nav == reloaded_day1.nav
    _assert_cash_nav_invariants(rec2, last_nav=reloaded_day1, cash_flow=Decimal("0.00"))


def test_nav_metrics_withdrawal_zeroing_shares_warns_defaults_and_is_rejected(caplog):
    last_nav = _make_cash_nav(
        date(2026, 3, 18),
        total_value=Decimal("0.02"),
        shares=Decimal("0.01"),
        nav=Decimal("2.000000"),
    )

    with caplog.at_level(logging.WARNING, logger="src.domain.nav_calculator"):
        calc, nav_record = _calc_and_build_cash_nav(
            today=date(2026, 3, 19),
            total_value=Decimal("0.01"),
            last_nav=last_nav,
            cash_flow=Decimal("-0.01"),
        )

    _assert_share_and_nav(
        calc, nav_record,
        share_change=Decimal("-0.01"), shares=Decimal("0.00"), nav=Decimal("1.000000"),
    )
    assert "NAV defaulted to 1.0" in caplog.text
    with pytest.raises(ValueError, match="非 CLOSED NAV 要求 shares > 0 且 nav 存在"):
        _assert_cash_nav_invariants(nav_record, last_nav=last_nav, cash_flow=Decimal("-0.01"))


@pytest.mark.parametrize(
    "raw_amount,expected_quantized,should_pass",
    [
        (Decimal("0.005"), Decimal("0.01"), True),
        (Decimal("100.004"), Decimal("100.00"), True),
        (Decimal("0.004"), Decimal("0.00"), False),
    ],
)
def test_nav_metrics_first_day_sub_cent_quantization_and_zero_rejection(
    raw_amount: Decimal,
    expected_quantized: Decimal,
    should_pass: bool,
    caplog,
):
    with caplog.at_level(logging.WARNING, logger="src.domain.nav_calculator"):
        calc, nav_record = _calc_and_build_cash_nav(
            today=date(2026, 3, 19),
            total_value=raw_amount,
            last_nav=None,
            cash_flow=raw_amount,
        )
    _assert_share_and_nav(
        calc, nav_record,
        share_change=expected_quantized, shares=expected_quantized, nav=Decimal("1.000000"),
    )
    if should_pass:
        assert "NAV defaulted to 1.0" not in caplog.text
        _assert_cash_nav_invariants(nav_record, last_nav=None, cash_flow=raw_amount)
    else:
        assert "NAV defaulted to 1.0" in caplog.text
        with pytest.raises(ValueError, match="非 CLOSED NAV 要求 shares > 0 且 nav 存在"):
            _assert_cash_nav_invariants(nav_record, last_nav=None, cash_flow=raw_amount)
