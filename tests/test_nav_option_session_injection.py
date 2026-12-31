from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from src.app.account_nav_recorder_service import AccountNavRecorderService


@pytest.mark.parametrize('market,hour,minute', [('US', 21, 15), ('HK', 8, 30)])
def test_option_cutoff_is_strict_and_injectable(market, hour, minute):
    from src.app.nav_valuation_evidence_service import evaluate_option_market_session
    calendar = SimpleNamespace(explain=lambda day: {'reason': 'business_day', 'markets': {market: True}})
    now = datetime(2026, 12, 16, hour, minute, tzinfo=UTC)
    result = evaluate_option_market_session(market, date(2026, 12, 16), calendar=calendar, now_utc=now)
    assert not result['eligible']
    assert result['reason'] == 'option_market_session_not_closed'
    result = evaluate_option_market_session(market, date(2026, 12, 16), calendar=calendar, now_utc=now.replace(second=1))
    assert result['eligible']


def test_nav_failure_retains_first_option_error_without_leaking_to_diagnostic():
    valuation = SimpleNamespace(warnings=['期权收盘价获取失败: option market session has not closed: US 2026-12-16'])
    snapshot = {'valuation': valuation, 'normalized_valuation': SimpleNamespace(rows=[SimpleNamespace(is_priced=False)])}
    def fail(**kwargs):
        raise ValueError('missing snapshot price: PRIVATE-CONTRACT')
    recorder = AccountNavRecorderService(
        account='test',
        storage=None,
        portfolio=SimpleNamespace(build_cash_flow_dataset=fail),
        read_service=None,
        now_utc_factory=lambda: datetime(2026, 12, 16, 10, 0, tzinfo=UTC),
    )
    result = recorder.record(nav_date='2026-12-16', snapshot=snapshot)
    assert result['stage'] == 'cash_flow_dataset'
    assert result['failure']['first_error_category'] == 'option_market_session_not_closed'
    assert result['failure']['first_error_market'] == 'US'
    assert result['failure']['missing_price_count'] == 1
    assert result['failure']['final_error_category'] == 'missing_snapshot_price'


@pytest.mark.parametrize('mode', ['closed', 'unclosed', 'missing'])
@pytest.mark.parametrize('market,currency,hour,minute', [('US', 'USD', 21, 16), ('HK', 'HKD', 8, 31)])
def test_default_daily_runner_transmits_option_injections_to_fetcher(market, currency, hour, minute, mode):
    from src.app.daily_nav_job_service import DailyNavJobService
    from src.app.portfolio_read_service import PortfolioReadService
    from src.app.valuation_service import ValuationService
    from src.models import Holding, AssetType
    from src.portfolio import PortfolioManager

    holding = Holding(account='test', broker='broker', asset_id=f'{market}.TEST', asset_name='test', currency=currency, quantity=1, asset_type=AssetType.OPTION, contract_multiplier=100)
    storage = SimpleNamespace(get_holdings=lambda **kw: [holding], get_total_shares=lambda account: 1)
    prices = SimpleNamespace(fx_service=SimpleNamespace(fetch_exchange_rates_with_evidence=lambda: ({f'{currency}CNY': 1}, {'is_stale': False})))
    portfolio = PortfolioManager.__new__(PortfolioManager)
    portfolio.price_fetcher = prices
    portfolio.reporting_service = None
    portfolio.valuation_service = ValuationService(portfolio, storage, prices)
    # All price inputs are injected; this test must never use an external provider.
    portfolio.valuation_service.fetch_price_snapshot = lambda **kw: ({}, [])
    portfolio.build_cash_flow_dataset = lambda **kw: (_ for _ in ()).throw(ValueError('stop after snapshot'))
    calls = []
    def closes(symbols, fact_date, **kwargs):
        calls.append((symbols, fact_date, kwargs))
        if mode == 'missing':
            raise ValueError('option close unavailable: PRIVATE-CONTRACT')
        return {holding.asset_id: {'price': '2'}}
    calendar = SimpleNamespace(explain=lambda day: {'reason': 'business_day', 'markets': {market: True}})
    class DatedReadService(PortfolioReadService):
        def build_snapshot(self, **kwargs):
            return super().build_snapshot(option_nav_date=date(2026, 12, 16), **kwargs)
    service = DailyNavJobService(storage=storage, portfolio=portfolio, calendar=calendar,
        option_close_now_utc=datetime(2026, 12, 16, hour, minute - (1 if mode == 'unclosed' else 0), tzinfo=UTC),
        option_close_fetcher=closes, holdings_preflight=SimpleNamespace(),
        read_service_factory=lambda **kw: DatedReadService(**kw))
    from src.app.nav_finality import NavWriteContext

    runner = service._account_runner('test')
    # Disable only the unrelated holdings gate; the entire NAV valuation path is real.
    runner.holdings_preflight = None
    result = runner.run(
        nav_date='2026-12-16',
        nav_write_context=NavWriteContext(
            status='final',
            writer='daily-nav-job',
            write_reason='scheduled_daily_nav',
            nav_date=date(2026, 12, 16),
        ),
    )
    assert calls == ([] if mode == 'unclosed' else [([holding.asset_id], date(2026, 12, 16), {'require_exact_code': True})])
    assert result['failure']['missing_price_count'] == (0 if mode == 'closed' else 1), result.get('error')
    if mode == 'unclosed':
        assert result['failure']['first_error_category'] == 'option_market_session_not_closed'
    elif mode == 'missing':
        assert result['failure']['first_error_category'] == 'option_close_unavailable'
    assert result['stage'] == 'cash_flow_dataset'


def test_option_calendar_rate_limit_surfaces_upstream_root_cause_over_missing_snapshot_price(monkeypatch):
    import sys

    from src.app.business_calendar_service import BusinessCalendarService
    from src.app.portfolio_read_service import PortfolioReadService
    from src.app.valuation_service import ValuationService
    from src.models import AssetType, Holding
    from src.portfolio import PortfolioManager

    class RateLimitedContext:
        def request_trading_days(self, *, market, start, end):
            if market == 'CN':
                return (0, [{'time': '2026-12-25', 'trade_date_type': 'WHOLE'}])
            return (-1, '频率太高，请求失败，每30秒最多30次 token=supersecret 10.2.3.4')

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, 'futu', SimpleNamespace(
        OpenQuoteContext=lambda **_kwargs: RateLimitedContext(),
        TradeDateMarket=SimpleNamespace(CN='CN', HK='HK', US='US'),
        RET_OK=0,
    ))

    holding = Holding(
        account='sy', broker='富途', asset_id='HK.CNC270128P20000',
        asset_name='CNC Put', currency='HKD', quantity=-1,
        asset_type=AssetType.OPTION, contract_multiplier=1000,
    )
    storage = SimpleNamespace(get_holdings=lambda **kw: [holding], get_total_shares=lambda account: 1)
    prices = SimpleNamespace(
        fx_service=SimpleNamespace(
            fetch_exchange_rates_with_evidence=lambda: ({'HKDCNY': 0.92}, {'is_stale': False})
        )
    )
    portfolio = PortfolioManager.__new__(PortfolioManager)
    portfolio.price_fetcher = prices
    portfolio.reporting_service = None
    portfolio.valuation_service = ValuationService(portfolio, storage, prices)
    portfolio.valuation_service.fetch_price_snapshot = lambda **kw: ({}, [])
    portfolio.build_cash_flow_dataset = lambda **kw: SimpleNamespace(
        financial_fingerprint='a' * 64,
        effect_store_revision='rev-1',
    )

    class DatedReadService(PortfolioReadService):
        def build_snapshot(self, **kwargs):
            return super().build_snapshot(option_nav_date=date(2026, 12, 25), **kwargs)

    from src.app.nav_finality import NavWriteContext

    recorder = AccountNavRecorderService(
        account='sy',
        storage=storage,
        portfolio=portfolio,
        read_service=DatedReadService(account='sy', storage=storage, portfolio=portfolio, reporting_service=None),
        calendar=BusinessCalendarService.from_config(),
        option_close_now_utc=datetime(2026, 12, 28, 0, 15, tzinfo=UTC),
    )
    result = recorder.record(
        nav_date='2026-12-25',
        dry_run=True,
        nav_write_context=NavWriteContext(
            status='final',
            writer='daily-nav-job',
            write_reason='scheduled_daily_nav',
            nav_date=date(2026, 12, 25),
        ),
    )

    assert result['success'] is False
    assert result['stage'] == 'snapshot_authority'
    assert result['failure']['first_error_category'] == 'option_calendar_unavailable'
    assert result['failure']['first_error_market'] == 'HK'
    assert result['failure']['first_error_reason'] == 'opend_rate_limited'
    assert result['failure']['final_error_category'] == 'missing_snapshot_price'
    assert result['failure']['missing_price_count'] == 1
    assert result['error'].startswith('option_calendar_unavailable market=HK reason=opend_rate_limited missing_prices=1; downstream:')
    assert 'supersecret' not in result['error']
    assert '10.2.3.4' not in result['error']


def test_nav_error_info_pairs_market_and_reason_and_distinguishes_general_calendar():
    from src.app.account_nav_recorder_service import _nav_error_info, _nav_failure_detail

    # Multi-market failure: CN is rate-limited, HK is connection-failed -> must NOT mismatch CN + opend_connection_failed
    general_err = RuntimeError(
        'trading calendar unavailable for 2026-12-25 (CN:opend_rate_limited, HK:opend_connection_failed)'
    )
    assert _nav_error_info(general_err) == (
        'trading_calendar_unavailable',
        'CN',
        'opend_rate_limited',
    )
    detail = _nav_failure_detail(general_err, None)
    assert detail['first_error_category'] == 'trading_calendar_unavailable'
    assert detail['final_error_category'] == 'trading_calendar_unavailable'
    assert detail['first_error_market'] == 'CN'
    assert detail['first_error_reason'] == 'opend_rate_limited'

    # Option context retains option_calendar_unavailable with exact paired (market, reason)
    option_warn = (
        '期权收盘价获取失败: trading calendar unavailable for 2026-12-25 '
        '(HK:opend_rate_limited, US:opend_connection_failed)'
    )
    assert _nav_error_info(option_warn) == (
        'option_calendar_unavailable',
        'HK',
        'opend_rate_limited',
    )
    assert _nav_error_info('option market calendar unavailable: HK 2026-12-25 (opend_rate_limited)') == (
        'option_calendar_unavailable',
        'HK',
        'opend_rate_limited',
    )
    # Multi-segment combined error must NOT pair US's reason onto HK's segment
    assert _nav_error_info(
        'option market calendar unavailable: HK 2026-12-25; '
        'option market calendar unavailable: US 2026-12-24 (opend_rate_limited)'
    ) == (
        'option_calendar_unavailable',
        'HK',
        None,
    )
