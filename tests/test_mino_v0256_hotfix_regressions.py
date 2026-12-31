"""Mino v0.2.56 hotfix regressions covering all 4 production defects:

1. [P0] BatchPricePlanner.fetch_batch -> real fetch_us_batch without TypeError
   on mixed A/H/OTC-fund/US-stock/US-ETF portfolios.
2. [P1] DailyNavJobService Phase 1 pricing completeness gate: refuse to archive
   incomplete valuation evidence or write ledger valuation_ref when any holding
   is unpriced.
3. [P1] Multi-market EXCHANGE_FUND routing (USD/HKD/CNY, fail-closed) in both
   resolver.py and nav_valuation_evidence_service.py, plus HistoricalNavEvidenceBuilder
   skipping legacy valid-digest unpriced daily_pending_prior_gap artifacts without
   masking corrupted archives.
4. [P1] Official `mino admin job nav-evidence` repair from `daily_pending_prior_gap`
   with option close reuse/fallback, bounded `--allow-prior-fund-nav-days` lookback,
   and full E2E intraday `nav-close --valuation-ref` + coverage + backup/restore loop.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from src import config
from src.app.business_calendar_service import BusinessCalendarService
from src.app.historical_holdings_evidence_store import (
    HistoricalHoldingsEvidenceStore,
)
from src.app.historical_nav_evidence_builder import HistoricalNavEvidenceBuilder
from src.app.holdings_nav_preflight_service import HoldingsNavPreflightService
from src.app.nav_coverage_audit_service import NavCoverageAuditService
from src.app.nav_valuation_evidence_service import (
    HistoricalNavValuationEvidenceService,
    NavValuationEvidenceStore,
    _fetch_eastmoney_fund_nav,
    _opend_symbol,
    build_historical_price_snapshot,
)
from src.app.operation_state import OperationStateStore
from src.cli.main import main as cli_main
from src.domain.cash_flow_contracts import CompletedCashFlowFacts, ManualCashFlowFacts
from src.domain.nav.exchange_calendar import markets_for_holdings
from src.domain.snapshot_contracts import NormalizedValuationRow, NormalizedValuationSnapshot
from src.models import AssetClass, AssetType, Holding, NAVHistory
from src.portfolio import PortfolioManager
from src.price_fetcher import PriceFetcher
from src.pricing.historical.opend_provider import OpenDHistoricalQuoteProvider
from src.pricing.historical.resolver import (
    HistoricalQuoteResolver,
    _exchange_target_for_holding,
)
from src.pricing.historical.tencent_fqkline import TencentFqKlineHistoricalProvider
from src.service.application import PortfolioService
from src.storage.sqlite.backup import (
    backup_consistent_recovery,
    init_sqlite_storage,
    restore_consistent_recovery,
)
from src.storage.sqlite.storage import SqliteStorage


BJ = ZoneInfo("Asia/Shanghai")


def _final_details(day_str: str) -> dict:
    return {
        "finality": {
            "version": 1,
            "status": "final",
            "nav_date": day_str,
            "valuation_as_of": f"{day_str}T08:15:00+08:00",
            "writer": "daily-nav-job",
            "write_reason": "canonical_daily_nav_job",
        },
        "snapshot_status": "complete",
        "snapshot_persisted": True,
    }


# =====================================================================
# 1. [P0] Unmocked BatchPricePlanner.fetch_batch -> fetch_us_batch E2E
# =====================================================================


def test_p0_batch_price_planner_real_fetch_us_batch_and_valuation_e2e(tmp_path, monkeypatch):
    """Do NOT mock src.pricing.batch.fetch_us_batch; intercept only low-level
    HTTP/provider helpers so real BatchPricePlanner -> fetch_us_batch executes."""
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path / "data")
    fetcher = PriceFetcher(use_cache=False)
    monkeypatch.setattr(
        fetcher.fx_service,
        "fetch_exchange_rates",
        lambda: {"USDCNY": 7.02, "HKDCNY": 0.90},
    )
    monkeypatch.setattr(
        fetcher.fx_service,
        "fetch_exchange_rates_with_evidence",
        lambda: ({"USDCNY": 7.02, "HKDCNY": 0.90}, {"is_stale": False}),
    )

    tencent_calls: list[list[str]] = []
    sina_us_calls: list[list[str]] = []
    fund_calls: list[str] = []

    def fake_tencent_batch(fetcher_arg, codes, name_map=None, asset_type_map=None, deadline=None):
        tencent_calls.append(list(codes))
        out = {}
        leftover = []
        for c in codes:
            if c in {"600519", "SH600519"}:
                out[c] = {
                    "code": "600519",
                    "name": "贵州茅台",
                    "price": 1520.0,
                    "currency": "CNY",
                    "exchange_rate": 1.0,
                    "cny_price": 1520.0,
                    "source": "tencent_batch",
                }
            elif c == "00700":
                out[c] = {
                    "code": "00700",
                    "name": "腾讯控股",
                    "price": 420.0,
                    "currency": "HKD",
                    "exchange_rate": 0.90,
                    "cny_price": 378.0,
                    "source": "tencent_batch",
                }
            else:
                leftover.append(c)
        return out, leftover

    def fake_sina_us(fetcher_arg, codes, *, timeout=8, deadline=None):
        sina_us_calls.append(list(codes))
        prices = {"FUTU": 88.5, "GOOGL": 192.4, "SPY": 595.2}
        out = {}
        for c in codes:
            if c in prices:
                p = prices[c]
                out[c] = {
                    "code": c,
                    "name": c,
                    "price": p,
                    "currency": "USD",
                    "exchange_rate": 7.02,
                    "cny_price": round(p * 7.02, 2),
                    "source": "sina_us_batch",
                }
        return out

    def fake_fund_fetch(self_provider, code, *_args, **_kwargs):
        fund_calls.append(code)
        if code == "007722":
            return {
                "code": "007722",
                "name": "易方达蓝筹精选",
                "price": 1.85,
                "currency": "CNY",
                "exchange_rate": 1.0,
                "cny_price": 1.85,
                "market_type": "fund",
                "source": "eastmoney_fund",
            }
        return None

    monkeypatch.setattr("src.pricing.batch.fetch_tencent_quotes_batch", fake_tencent_batch)
    monkeypatch.setattr("src.pricing.providers.us_batch.fetch_sina_us_quotes", fake_sina_us)
    monkeypatch.setattr("src.pricing.providers.fund.FundProvider.fetch_fund", fake_fund_fetch)

    holdings = [
        Holding(
            record_id="r1", asset_id="600519", asset_name="贵州茅台",
            asset_type=AssetType.A_STOCK, account="lx", broker="招商证券",
            quantity=10, currency="CNY", asset_class=AssetClass.CN_ASSET,
        ),
        Holding(
            record_id="r2", asset_id="00700", asset_name="腾讯控股",
            asset_type=AssetType.HK_STOCK, account="lx", broker="富途",
            quantity=100, currency="HKD", asset_class=AssetClass.HK_ASSET,
        ),
        Holding(
            record_id="r3", asset_id="007722", asset_name="易方达蓝筹精选",
            asset_type=AssetType.OTC_FUND, account="lx", broker="天天基金",
            quantity=1000, currency="CNY", asset_class=AssetClass.CN_ASSET,
        ),
        Holding(
            record_id="r4", asset_id="FUTU", asset_name="富途控股",
            asset_type=AssetType.US_STOCK, account="lx", broker="富途",
            quantity=20, currency="USD", asset_class=AssetClass.US_ASSET,
        ),
        Holding(
            record_id="r5", asset_id="GOOGL", asset_name="Alphabet",
            asset_type=AssetType.US_STOCK, account="lx", broker="富途",
            quantity=15, currency="USD", asset_class=AssetClass.US_ASSET,
        ),
        Holding(
            record_id="r6", asset_id="SPY", asset_name="SPDR S&P 500 ETF",
            asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
            quantity=5, currency="USD", asset_class=AssetClass.US_ASSET,
        ),
    ]

    storage = SimpleNamespace(
        get_holdings=lambda account=None, include_empty=False: holdings,
        get_total_shares=lambda account: 10000.0,
    )
    portfolio = PortfolioManager(storage=storage, price_fetcher=fetcher)
    val_svc = portfolio.valuation_service

    snapshot_prices, warnings = val_svc.fetch_price_snapshot(
        holdings=holdings,
        price_timeout_seconds=15,
    )
    assert not any("TypeError" in w for w in warnings), warnings
    assert set(snapshot_prices.keys()) == {"600519", "00700", "007722", "FUTU", "GOOGL", "SPY"}
    assert sina_us_calls and set(sina_us_calls[0]) == {"FUTU", "GOOGL", "SPY"}
    assert tencent_calls
    assert "007722" in fund_calls

    normalized = val_svc.calculate_normalized_valuation(
        account="lx",
        fetch_prices=False,
        holdings=holdings,
        price_snapshot=snapshot_prices,
        price_warnings=warnings,
    )
    assert len(normalized.rows) == 6
    assert all(row.is_priced for row in normalized.rows)
    assert normalized.target_digest(as_of="2026-12-30")
    assert normalized.total_value > Decimal("0")


# =====================================================================
# 2. [P1] Phase 1 Pricing Completeness Gate (No Incomplete Evidence Written)
# =====================================================================


def test_p1_phase1_capture_rejects_unpriced_holding_and_writes_zero_evidence_or_ledger_ref(
    tmp_path, monkeypatch
):
    data_dir = tmp_path / "data"
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(
        db_path=db_path,
        data_dir=data_dir,
        operation_db_path=op_path,
        cutover_date="2026-07-01",
        confirm=True,
    )
    storage = SqliteStorage(db_path)

    # Prior final NAV on 2026-12-29 + holdings containing an unpriced US stock
    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2026, 12, 29),
            total_value=100000.0, shares=100000.0, nav=1.0,
            details=_final_details("2026-12-29"),
        ),
        overwrite_existing=True,
    )
    storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH", asset_name="人民币现金",
            asset_type=AssetType.CASH, account="lx", broker="招商证券",
            quantity=10000.0, currency="CNY", asset_class=AssetClass.CASH,
        )
    )
    storage.upsert_holding(
        Holding(
            asset_id="GOOGL", asset_name="Alphabet",
            asset_type=AssetType.US_STOCK, account="lx", broker="IBKR",
            quantity=10.0, currency="USD", asset_class=AssetClass.US_ASSET,
        )
    )
    wconn = sqlite3.connect(db_path)
    try:
        wconn.execute(
            "UPDATE holdings SET created_at_utc = '2026-12-29T07:00:00+00:00', updated_at_utc = '2026-12-29T07:00:00+00:00'"
        )
        wconn.execute("DELETE FROM holding_audit_log")
        wconn.commit()
    finally:
        wconn.close()

    op_store = OperationStateStore(op_path)
    op_store.set_account_coverage_start_date(
        "lx", "2026-12-29", actor="test", reason="clean anchor",
    )

    orig_get = config.get

    def _cfg_get(key, default=None):
        if key == "nav.accounts":
            return ["lx"]
        if key == "futu.profiles":
            return {}
        if key == "nav.calendar_source":
            return "static"
        if key == "notifications.feishu.enabled":
            return False
        if key == "cash_flow.effects.cutover_date":
            return "2026-07-01"
        if key == "storage.backend":
            return "sqlite"
        if key == "accounts":
            return {"lx": {}}
        return orig_get(key, default)

    monkeypatch.setattr(config, "get", _cfg_get)
    monkeypatch.setattr(config, "get_storage_backend", lambda: "sqlite")
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "peek_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "get_sqlite_db_path", lambda: db_path)
    monkeypatch.setattr(config, "feishu_notifications_enabled", lambda: False)
    monkeypatch.setattr(config, "parse_explicit_nav_accounts", lambda _raw: (["lx"], None))
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(
        "src.app.cash_flow_effect_store.CashFlowEffectStore.resolve_db_path",
        classmethod(lambda cls, db_path=None: db_path or (data_dir / "cash_flow_effects.sqlite3")),
    )

    # PriceFetcher returns empty prices -> GOOGL becomes missing_price!
    class EmptyPriceFetcher:
        def __init__(self):
            self.fx_service = SimpleNamespace(
                fetch_exchange_rates_with_evidence=lambda: ({"USDCNY": 7.02, "HKDCNY": 0.90}, {"is_stale": False})
            )

        def fetch_batch(self, *_args, **_kwargs):
            return {}

        def get_exchange_rates(self):
            return {"USDCNY": 7.02, "HKDCNY": 0.90}

    portfolio = PortfolioManager(storage=storage, price_fetcher=EmptyPriceFetcher())
    morning_utc = datetime(2026, 12, 31, 8, 10, tzinfo=BJ).astimezone(timezone.utc)
    svc = PortfolioService(
        storage=storage,
        portfolio=portfolio,
        default_account="lx",
        operation_state_store=op_store,
        now_utc_factory=lambda: morning_utc,
        run_date_factory=lambda: date(2026, 12, 31),
    )

    res = svc.daily_nav_job(
        nav_date="2026-12-30",
        account="lx",
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
        run_id="morning-missing-price-test",
    )
    assert res["success"] is False
    item = res["items"][0]
    assert item["status"] == "missing_snapshot_price"
    assert item["reason_code"] == "missing_snapshot_price"
    assert any("GOOGL" in a for a in item["missing_assets"])
    assert item.get("valuation_ref") is None

    # ZERO evidence files written on disk!
    ev_root = data_dir / "nav_valuation_evidence"
    assert not list(ev_root.rglob("*.json")) if ev_root.exists() else True

    # ZERO captured_pending_prior_gap or valuation_ref in nav_run_ledger!
    ledger_rows = op_store.list_nav_run_ledger("lx", limit=50)
    assert all(r["status"] != "captured_pending_prior_gap" for r in ledger_rows)
    assert all(r["valuation_ref"] is None for r in ledger_rows)
    assert any(r["status"] == "failed" and r["error_code"] == "missing_snapshot_price" for r in ledger_rows)

    # ZERO nav_history written!
    assert storage.get_nav_on_date("lx", date(2026, 12, 30)) is None


# =====================================================================
# 3. [P1] Multi-market EXCHANGE_FUND Routing & Incomplete Archived Ref
# =====================================================================


@pytest.mark.parametrize(
    ("code", "currency", "expected_market", "expected_sym", "expected_ccy"),
    [
        ("SPY", "USD", "US", "US.SPY", "USD"),
        ("VOO", "USD", "US", "US.VOO", "USD"),
        ("BRK.B", "USD", "US", "US.BRK.B", "USD"),
        ("02800", "HKD", "HK", "HK.02800", "HKD"),
        ("510300", "CNY", "CN", "SH.510300", "CNY"),
        ("159941", "CNY", "CN", "SZ.159941", "CNY"),
    ],
)
def test_p1_exchange_fund_multi_market_routing_valid(
    code, currency, expected_market, expected_sym, expected_ccy
):
    h = Holding(
        asset_id=code, asset_name=code,
        asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
        quantity=10, currency=currency,
    )
    assert _exchange_target_for_holding(h) == (expected_market, expected_sym, expected_ccy)
    assert _opend_symbol(h) == (expected_sym, expected_ccy)
    assert markets_for_holdings([h]) == (expected_market,)


@pytest.mark.parametrize(
    ("code", "currency"),
    [
        ("510300", "USD"),
        ("SPY", "CNY"),
        ("SPY", "HKD"),
        ("02800", "CNY"),
        ("123456", "HKD"),
        ("510300", "EUR"),
        ("   ", "USD"),
        ("123456", "USD"),
    ],
)
def test_p1_exchange_fund_multi_market_routing_rejects_mismatched_combos(code, currency):
    h = SimpleNamespace(
        asset_id=code,
        asset_type=AssetType.EXCHANGE_FUND,
        currency=currency,
    )
    with pytest.raises(ValueError):
        _exchange_target_for_holding(h)
    with pytest.raises(ValueError):
        _opend_symbol(h)


def test_p1_historical_evidence_builder_skips_valid_unpriced_archive_but_blocks_corrupt(
    tmp_path, monkeypatch
):
    data_dir = tmp_path / "data"
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(
        db_path=db_path,
        data_dir=data_dir,
        operation_db_path=op_path,
        cutover_date="2026-07-01",
        confirm=True,
    )
    storage = SqliteStorage(db_path)
    op_store = OperationStateStore(op_path)
    ev_store = NavValuationEvidenceStore(root=data_dir / "nav_valuation_evidence")
    holdings_ev_store = HistoricalHoldingsEvidenceStore(root=data_dir / "nav_holdings_evidence")

    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda k, d=None: "2026-07-01" if k == "cash_flow.effects.cutover_date" else orig_get(k, d),
    )
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(
        "src.app.cash_flow_effect_store.CashFlowEffectStore.resolve_db_path",
        classmethod(lambda cls, db_path=None: db_path or (data_dir / "cash_flow_effects.sqlite3")),
    )

    # Prior final NAV on 2026-12-29
    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2026, 12, 29),
            total_value=10000.0, shares=10000.0, nav=1.0,
            details=_final_details("2026-12-29"),
        ),
        overwrite_existing=True,
    )
    storage.upsert_holding(
        Holding(
            asset_id="SPY", asset_name="SPDR S&P 500 ETF",
            asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
            quantity=5.0, currency="USD", asset_class=AssetClass.US_ASSET,
        )
    )

    # Create a valid-digest legacy daily_pending_prior_gap artifact with unpriced SPY
    h_spy = Holding(
        record_id="rec_spy", asset_id="SPY", asset_name="SPDR S&P 500 ETF",
        asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
        quantity=5.0, currency="USD", asset_class=AssetClass.US_ASSET,
    )
    unpriced_norm = NormalizedValuationSnapshot._from_valuation_service(
        account="lx",
        rows=(
            NormalizedValuationRow.from_holding(
                h_spy, account="lx", normalized_type="fund",
                price=None, cny_price=None, source="missing_price",
            ),
        ),
        shares=10000.0,
        price_evidence={},
        holdings_provenance={"normalized_holdings_digest": "a" * 64},
        source_provenance={"fetch_prices": True},
    )
    portfolio = PortfolioManager(storage=storage, price_fetcher=SimpleNamespace(get_exchange_rates=lambda: {"USDCNY": 7.02, "HKDCNY": 0.90}))
    cal = BusinessCalendarService.from_static_exchange_calendar()
    ds = portfolio.build_cash_flow_dataset(
        account="lx", nav_date=date(2026, 12, 30), run_id="seed:lx", calendar=cal,
    )
    prepared_legacy = ev_store.prepare(
        account="lx",
        nav_date=date(2026, 12, 30),
        source_run_id="legacy-morning:lx",
        snapshot_time="2026-12-31T00:10:00+00:00",
        holdings_digest="a" * 64,
        cash_flow_financial_fingerprint=ds.financial_fingerprint,
        cash_flow_fx_confirmation_fingerprint=ds.fx_confirmation_fingerprint,
        source_effect_store_revision=ds.effect_store_revision,
        normalized_valuation=unpriced_norm,
        preparation="daily_pending_prior_gap",
    )
    saved_legacy = ev_store.save(prepared_legacy)
    op_store.record_nav_run_ledger_entry(
        run_id="legacy-morning:lx:phase1",
        account="lx",
        nav_date="2026-12-30",
        trigger_source="scheduled_morning",
        status="captured_pending_prior_gap",
        valuation_ref=saved_legacy["valuation_ref"],
    )

    def stub_opend_loader(symbols, target_date):
        assert list(symbols) == ["US.SPY"]
        return {
            "US.SPY": {
                "code": "US.SPY",
                "fact_date": target_date.isoformat(),
                "price": "595.00",
                "adjustment_basis": "unadjusted",
            }
        }

    class StubFxService:
        def fetch_historical_rate_with_evidence(self, currency: str, target_date: date):
            return {
                "currency": currency,
                "rate": "7.02",
                "fx_source": "stub_fx",
                "fx_quote_date": target_date.isoformat(),
            }

    def stub_tencent_transport(_url, params):
        param_val = str(params.get("param") or "")
        sym = param_val.split(",", 1)[0]
        return {
            "code": 0,
            "data": {
                sym: {
                    "day": [["2026-12-30", "593.00", "595.00", "596.00", "592.00", "10000"]],
                }
            },
        }

    resolver = HistoricalQuoteResolver(
        tencent_provider=TencentFqKlineHistoricalProvider(
            live_network_authorized=False,
            transport=stub_tencent_transport,
        ),
        opend_provider=OpenDHistoricalQuoteProvider(loader=stub_opend_loader, enabled=True),
        fx_service=StubFxService(),
    )
    builder = HistoricalNavEvidenceBuilder(
        storage=storage,
        portfolio=portfolio,
        operation_state_store=op_store,
        valuation_evidence_store=ev_store,
        holdings_evidence_store=holdings_ev_store,
        quote_resolver=resolver,
    )
    now_after_close = datetime(2026, 12, 31, 10, 30, tzinfo=BJ).astimezone(timezone.utc)

    # Case A: Without explicit holdings evidence, skips incomplete archive and returns missing_holdings_evidence with skip metadata
    res_no_cand = builder.build(
        account="lx",
        nav_date=date(2026, 12, 30),
        run_id="recover-1",
        calendar=cal,
        now_utc=now_after_close,
        allow_agent_supplement=False,
    )
    assert res_no_cand.success is False
    assert res_no_cand.status == "missing_holdings_evidence"
    assert res_no_cand.details["skipped_incomplete_valuation_ref"] == saved_legacy["valuation_ref"]
    assert res_no_cand.details["skipped_reason"] == "archived_evidence_incomplete_prices"
    assert res_no_cand.details["missing_assets"] == ["SPY"]

    # Case B: With valid submitted full-snapshot holdings evidence, skips incomplete archive and rebuilds cleanly!
    prepared_he = holdings_ev_store.prepare(
        {
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "lx",
            "as_of": "2026-12-30",
            "covered_brokers": ["富途"],
            "source": "broker_statement",
            "evidence_ref": "stmt-2026-12-30",
            "attested_by": "ops",
            "attested_at": "2026-12-31T02:00:00+00:00",
            "holdings": [
                {
                    "broker": "富途",
                    "asset_id": "SPY",
                    "asset_name": "SPDR S&P 500 ETF",
                    "asset_type": "exchange_fund",
                    "quantity": "5",
                    "currency": "USD",
                    "asset_class": "美国资产",
                }
            ],
        },
        expected_account="lx",
    )
    holdings_ev_store.save(prepared_he)
    res_rebuilt = builder.build(
        account="lx",
        nav_date=date(2026, 12, 30),
        run_id="recover-2",
        calendar=cal,
        now_utc=now_after_close,
        allow_agent_supplement=False,
    )
    assert res_rebuilt.success is True, res_rebuilt
    assert res_rebuilt.status == "evidence_ready"
    assert res_rebuilt.normalized_valuation is not None
    assert all(r.is_priced for r in res_rebuilt.normalized_valuation.rows)

    # Case C: Corrupt/tampered archived evidence MUST STILL fail closed with archived_evidence_invalid!
    acct_p, date_p, dig_p = ev_store._parse_reference(saved_legacy["valuation_ref"])
    ev_file = ev_store._path(account=acct_p, nav_date=date_p, digest=dig_p)
    ev_file.write_text("{corrupt-json", encoding="utf-8")
    res_corrupt = builder.build(
        account="lx",
        nav_date=date(2026, 12, 30),
        run_id="recover-3",
        calendar=cal,
        now_utc=now_after_close,
        allow_agent_supplement=False,
    )
    assert res_corrupt.success is False
    assert res_corrupt.status == "archived_evidence_invalid"


# =====================================================================
# 4. [P1] Bounded Fund Lookback, Option Pricing & Full ECS E2E Repair Loop
# =====================================================================


def test_p1_eastmoney_fund_lookback_bounds_and_no_future_date(monkeypatch):
    class FakeResp:
        def __init__(self, rows):
            self._rows = rows

        def raise_for_status(self):
            return None

        def json(self):
            return {"Data": {"LSJZList": self._rows}}

    import requests

    rows = [
        {"FSRQ": "2026-12-31", "DWJZ": "9.9999"},  # future relative to 2026-12-30!
        {"FSRQ": "2026-12-29", "DWJZ": "1.2345"},
        {"FSRQ": "2026-12-26", "DWJZ": "1.2000"},
    ]
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp(rows))

    # Default allow_prior_fund_nav_days=0 requires exact 2026-12-30 -> fail-closed
    with pytest.raises(ValueError, match="no exact fund NAV"):
        _fetch_eastmoney_fund_nav("007722", date(2026, 12, 30))

    # Explicit lookback=5 picks 2026-12-29 (never 2026-12-31 future!)
    got = _fetch_eastmoney_fund_nav("007722", date(2026, 12, 30), allow_prior_fund_nav_days=5)
    assert got == {"fact_date": "2026-12-29", "price": "1.2345"}

    # Older than lookback window -> fail-closed
    old_rows = [{"FSRQ": "2026-12-20", "DWJZ": "1.1000"}]
    monkeypatch.setattr(requests, "get", lambda *a, **k: FakeResp(old_rows))
    with pytest.raises(ValueError, match="no fund NAV in"):
        _fetch_eastmoney_fund_nav("007722", date(2026, 12, 30), allow_prior_fund_nav_days=5)

    # Invalid lookback bounds rejected
    for bad in (-1, 16, True, "5"):
        with pytest.raises(ValueError):
            _fetch_eastmoney_fund_nav("007722", date(2026, 12, 30), allow_prior_fund_nav_days=bad)


def test_p1_build_historical_price_snapshot_option_reuse_fallback_and_validation():
    opt_active = Holding(
        asset_id="US.FUTU261231C100000", asset_name="FUTU Call",
        asset_type=AssetType.OPTION, account="lx", broker="富途",
        quantity=2, currency="USD", contract_multiplier=100,
    )
    opt_expired_zero = Holding(
        asset_id="US.AAPL261230C250000", asset_name="AAPL Call",
        asset_type=AssetType.OPTION, account="lx", broker="富途",
        quantity=1, currency="USD", contract_multiplier=100,
    )
    opt_fallback = Holding(
        asset_id="HK.TCH261231C450000", asset_name="TCH Call",
        asset_type=AssetType.OPTION, account="lx", broker="富途",
        quantity=1, currency="HKD", contract_multiplier=100,
    )

    def fake_opt_close_fetcher(symbols, fact_date, require_exact_code=False):
        assert require_exact_code is True
        assert symbols == ["HK.TCH261231C450000"]
        assert fact_date == date(2026, 12, 30)
        return {"HK.TCH261231C450000": {"price": "3.50", "fact_date": "2026-12-30"}}

    cal = BusinessCalendarService.from_static_exchange_calendar()
    prices = build_historical_price_snapshot(
        [opt_active, opt_expired_zero, opt_fallback],
        nav_date=date(2026, 12, 30),
        valuation_as_of="2026-12-31T08:10:00+08:00",
        usdcny="7.02",
        hkdcny="0.90",
        existing_option_prices={
            "US.FUTU261231C100000": {
                "source": "futu_opend_option_close",
                "fact_date": "2026-12-30",
                "currency": "USD",
                "price": "2.50",
            },
            "US.AAPL261230C250000": {
                "source": "futu_opend_option_close",
                "fact_date": "2026-12-30",
                "currency": "USD",
                "price": "0",
            },
        },
        option_close_fetcher=fake_opt_close_fetcher,
        calendar=cal,
        option_close_now_utc=datetime(2026, 12, 31, 10, 0, tzinfo=BJ).astimezone(timezone.utc),
    )

    assert Decimal(prices["US.FUTU261231C100000"]["price"]) == Decimal("2.50")
    assert Decimal(prices["US.FUTU261231C100000"]["cny_price"]) == Decimal("17.5500")
    assert Decimal(prices["US.AAPL261230C250000"]["price"]) == Decimal("0")
    assert Decimal(prices["US.AAPL261230C250000"]["cny_price"]) == Decimal("0.00")
    assert Decimal(prices["HK.TCH261231C450000"]["price"]) == Decimal("3.50")
    assert Decimal(prices["HK.TCH261231C450000"]["cny_price"]) == Decimal("3.1500")
    assert all(p["fetched_at"] == "2026-12-31T08:10:00+08:00" for p in prices.values())

    # Reject wrong source, wrong fact_date, negative price in existing_option_prices
    for bad_ev, match in (
        ({"source": "manual", "fact_date": "2026-12-30", "currency": "USD", "price": "1.0"}, "futu_opend_option_close"),
        ({"source": "futu_opend_option_close", "fact_date": "2026-12-29", "currency": "USD", "price": "1.0"}, "fact_date mismatch"),
        ({"source": "futu_opend_option_close", "fact_date": "2026-12-30", "currency": "HKD", "price": "1.0"}, "currency mismatch"),
        ({"source": "futu_opend_option_close", "fact_date": "2026-12-30", "currency": "USD", "price": "-0.1"}, "negative option close"),
    ):
        with pytest.raises(ValueError, match=match):
            build_historical_price_snapshot(
                [opt_active],
                nav_date=date(2026, 12, 30),
                valuation_as_of="2026-12-31T08:10:00+08:00",
                usdcny="7.02",
                hkdcny="0.90",
                existing_option_prices={"US.FUTU261231C100000": bad_ev},
            )


def test_p1_ecs_end_to_end_repair_nav_evidence_and_intraday_nav_close_with_backup_verify(
    tmp_path, monkeypatch, capsys
):
    """Full production-like ECS closed loop:
    - Legacy valid-digest `daily_pending_prior_gap` with missing stock/ETF/fund prices,
      preserved 2026-12-30 holdings + `futu_opend_option_close` + `futu_fx_rates` + T+2 QDII + US ETF SPY
    - Live holdings drift after 08:10 and clock advanced to 10:30 BJ (intraday > 09:00)
    - Negative fail-closed checks (wrong preparation, tampered source, mismatched digest/FX, cash-flow drift)
    - CLI `mino admin job nav-evidence --source-valuation-ref ... --allow-prior-fund-nav-days 5` preview -> confirmed write
    - CLI `mino admin job nav-close --valuation-ref <new_ref> --execution direct --write --confirm`
    - Verify nav_history=final, holdings_snapshot=complete (all 08:10 holdings!), nav_coverage=healthy,
      and backup_consistent_recovery + restore_consistent_recovery(verify_only=True) pass!
    """
    data_dir = tmp_path / "data"
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(
        db_path=db_path,
        data_dir=data_dir,
        operation_db_path=op_path,
        cutover_date="2026-07-01",
        confirm=True,
    )
    storage = SqliteStorage(db_path)
    op_store = OperationStateStore(op_path)
    ev_store = NavValuationEvidenceStore(root=data_dir / "nav_valuation_evidence")

    orig_get = config.get

    def _cfg_get(key, default=None):
        if key == "nav.accounts":
            return ["lx"]
        if key == "futu.profiles":
            return {}
        if key == "nav.calendar_source":
            return "static"
        if key == "notifications.feishu.enabled":
            return False
        if key == "cash_flow.effects.cutover_date":
            return "2026-07-01"
        if key == "storage.backend":
            return "sqlite"
        if key == "accounts":
            return {"lx": {}}
        return orig_get(key, default)

    monkeypatch.setattr(config, "get", _cfg_get)
    monkeypatch.setattr(config, "get_storage_backend", lambda: "sqlite")
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "peek_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "get_sqlite_db_path", lambda: db_path)
    monkeypatch.setattr(config, "feishu_notifications_enabled", lambda: False)
    monkeypatch.setattr(config, "parse_explicit_nav_accounts", lambda _raw: (["lx"], None))
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(
        "src.app.cash_flow_effect_store.CashFlowEffectStore.resolve_db_path",
        classmethod(lambda cls, db_path=None: db_path or (data_dir / "cash_flow_effects.sqlite3")),
    )

    # Prior final NAV on 2026-12-29 + explicit coverage_start_date=2026-12-29
    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2026, 12, 29),
            total_value=50000.0, shares=50000.0, nav=1.0,
            details=_final_details("2026-12-29"),
        ),
        overwrite_existing=True,
    )
    op_store.set_account_coverage_start_date(
        "lx", "2026-12-29", actor="ops", reason="legacy pre-daily anchor",
    )

    morning_holdings = [
        Holding(
            asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK,
            account="lx", broker="招商证券", quantity=10.0, currency="CNY",
            asset_class=AssetClass.CN_ASSET,
        ),
        Holding(
            asset_id="00700", asset_name="腾讯控股", asset_type=AssetType.HK_STOCK,
            account="lx", broker="富途", quantity=20.0, currency="HKD",
            asset_class=AssetClass.HK_ASSET,
        ),
        Holding(
            asset_id="SPY", asset_name="SPDR S&P 500 ETF", asset_type=AssetType.EXCHANGE_FUND,
            account="lx", broker="富途", quantity=5.0, currency="USD",
            asset_class=AssetClass.US_ASSET,
        ),
        Holding(
            asset_id="001186", asset_name="T+1普通基金", asset_type=AssetType.OTC_FUND,
            account="lx", broker="天天基金", quantity=1000.0, currency="CNY",
            asset_class=AssetClass.CN_ASSET,
        ),
        Holding(
            asset_id="007722", asset_name="T+2 QDII基金", asset_type=AssetType.OTC_FUND,
            account="lx", broker="天天基金", quantity=2000.0, currency="CNY",
            asset_class=AssetClass.US_ASSET,
        ),
        Holding(
            asset_id="US.FUTU261231C100000", asset_name="FUTU Call", asset_type=AssetType.OPTION,
            account="lx", broker="富途", quantity=2.0, currency="USD",
            asset_class=AssetClass.US_ASSET, contract_multiplier=100,
        ),
        Holding(
            asset_id="US.AAPL261230C250000", asset_name="AAPL Expired Call", asset_type=AssetType.OPTION,
            account="lx", broker="富途", quantity=1.0, currency="USD",
            asset_class=AssetClass.US_ASSET, contract_multiplier=100,
        ),
        Holding(
            asset_id="USD-CASH", asset_name="美元现金", asset_type=AssetType.CASH,
            account="lx", broker="富途", quantity=500.0, currency="USD",
            asset_class=AssetClass.CASH,
        ),
        Holding(
            asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH,
            account="lx", broker="招商证券", quantity=3000.0, currency="CNY",
            asset_class=AssetClass.CASH,
        ),
    ]
    # Seed 2026-12-29 baseline cash holdings snapshot (matching real ECS state) so cash-flow effects
    # gate sees USD-CASH & CNY-CASH as pre-existing settled balances, not new external cash changes.
    from src.snapshot_models import HoldingSnapshot

    storage.batch_upsert_holding_snapshots(
        [
            HoldingSnapshot(
                as_of="2026-12-29",
                account="lx",
                asset_id="USD-CASH",
                asset_name="美元现金",
                broker="富途",
                quantity=Decimal("500"),
                currency="USD",
                price=Decimal("1"),
                cny_price=Decimal("7.0156"),
                market_value_cny=Decimal("3507.80"),
                dedup_key="lx:2026-12-29:富途:USD-CASH",
                source="record_nav",
            ),
            HoldingSnapshot(
                as_of="2026-12-29",
                account="lx",
                asset_id="CNY-CASH",
                asset_name="人民币现金",
                broker="招商证券",
                quantity=Decimal("3000"),
                currency="CNY",
                price=Decimal("1"),
                cny_price=Decimal("1"),
                market_value_cny=Decimal("3000.00"),
                dedup_key="lx:2026-12-29:招商证券:CNY-CASH",
                source="record_nav",
            ),
        ]
    )

    for h in morning_holdings:
        storage.upsert_holding(h)
    wconn = sqlite3.connect(db_path)
    try:
        wconn.execute(
            "UPDATE holdings SET created_at_utc = '2026-12-29T07:00:00+00:00', updated_at_utc = '2026-12-29T07:00:00+00:00'"
        )
        wconn.execute("DELETE FROM holding_audit_log")
        wconn.commit()
    finally:
        wconn.close()

    # Confirm pre-existing 2026-12-29 cash holding baselines in CashFlowEffectStore (matching live ECS)
    from src.app.cash_flow_effect_service import CashFlowEffectService

    eff_svc = CashFlowEffectService(storage=storage)
    for ch in storage.get_holdings(account="lx", include_empty=False):
        if ch.asset_type == AssetType.CASH:
            ident = eff_svc._identity(ch.asset_id, ch.account, ch.broker)
            h_hash = eff_svc._holding_hash(ch)
            amt = eff_svc._money(ch.quantity)
            eff_svc.store.observe_fingerprint(
                holding_identity=ident,
                holding_record_id=ch.record_id,
                amount=amt,
                observation_hash=h_hash,
            )
            eff_svc.store.confirm_fingerprint(
                holding_identity=ident,
                holding_record_id=ch.record_id,
                amount=amt,
                confirmation_hash=h_hash,
                effect_id="seed-2026-12-29",
            )

    # Capture real holdings_preflight provenance at 08:10 BJ
    preflight_0810 = HoldingsNavPreflightService(storage=storage).prepare_account(
        account="lx", dry_run=True, confirm=False, trigger={"mode": "test_0810"},
    )
    assert preflight_0810["success"] is True
    validated_0810 = preflight_0810["validated_snapshot"]
    holdings_0810 = validated_0810.to_valuation_holdings()
    prov_0810 = {
        **validated_0810.provenance(),
        "futu_capture": {
            "account": "lx",
            "status": "verified",
            "snapshot_id": "futu-cap-20261231-0810",
            "observed_at_utc": "2026-12-31T00:08:00+00:00",
            "fx": {"rates": {"USDCNY": 7.0156, "HKDCNY": 0.9012}},
        },
    }

    # Build legacy incomplete Phase 1 valuation (only options & cash priced; stocks/ETF/funds missing_price!)
    portfolio = PortfolioManager(
        storage=storage,
        price_fetcher=SimpleNamespace(
            get_exchange_rates=lambda: {"USDCNY": 7.0156, "HKDCNY": 0.9012},
            fx_service=SimpleNamespace(
                fetch_exchange_rates_with_evidence=lambda: (
                    {"USDCNY": 7.0156, "HKDCNY": 0.9012},
                    {"is_stale": False},
                )
            ),
        ),
    )
    legacy_partial_prices = {
        "US.FUTU261231C100000": {
            "code": "US.FUTU261231C100000",
            "price": "2.40",
            "cny_price": str(Decimal("2.40") * Decimal("7.0156")),
            "exchange_rate": 7.0156,
            "currency": "USD",
            "fact_date": "2026-12-30",
            "source": "futu_opend_option_close",
            "fetched_at": "2026-12-31T00:10:00+00:00",
        },
        "US.AAPL261230C250000": {
            "code": "US.AAPL261230C250000",
            "price": "0",
            "cny_price": "0",
            "exchange_rate": 7.0156,
            "currency": "USD",
            "fact_date": "2026-12-30",
            "source": "futu_opend_option_close",
            "fetched_at": "2026-12-31T00:10:00+00:00",
        },
        "USD-CASH": {
            "code": "USD-CASH",
            "price": 1.0,
            "cny_price": 7.0156,
            "exchange_rate": 7.0156,
            "currency": "USD",
            "source": "fixed",
        },
        "CNY-CASH": {
            "code": "CNY-CASH",
            "price": 1.0,
            "cny_price": 1.0,
            "exchange_rate": 1.0,
            "currency": "CNY",
            "source": "fixed",
        },
    }
    legacy_norm = portfolio.calculate_normalized_valuation(
        account="lx",
        fetch_prices=False,
        holdings=holdings_0810,
        price_snapshot=legacy_partial_prices,
        price_warnings=["legacy v0.2.54 bug"],
        holdings_provenance=prov_0810,
    )
    assert any(not r.is_priced for r in legacy_norm.rows)

    cal = BusinessCalendarService.from_static_exchange_calendar()
    ds_0810 = portfolio.build_cash_flow_dataset(
        account="lx", nav_date=date(2026, 12, 30), run_id="morning-0810:lx", calendar=cal,
    )
    legacy_prepared = ev_store.prepare(
        account="lx",
        nav_date=date(2026, 12, 30),
        source_run_id="morning-0810:lx",
        snapshot_time="2026-12-31T00:10:00+00:00",
        holdings_digest=validated_0810.normalized_holdings_digest,
        cash_flow_financial_fingerprint=ds_0810.financial_fingerprint,
        cash_flow_fx_confirmation_fingerprint=ds_0810.fx_confirmation_fingerprint,
        source_effect_store_revision=ds_0810.effect_store_revision,
        normalized_valuation=legacy_norm,
        preparation="daily_pending_prior_gap",
        target_period_evidence={
            "phase1_captured_at_utc": "2026-12-31T00:10:00+00:00",
            "fx_confirmation_fingerprint": ds_0810.fx_confirmation_fingerprint,
            "futu_fx_rates": {"USDCNY": 7.0156, "HKDCNY": 0.9012},
            "futu_capture": prov_0810["futu_capture"],
        },
    )
    legacy_saved = ev_store.save(legacy_prepared)
    legacy_ref = legacy_saved["valuation_ref"]
    # Mirror real ECS Phase 1 / Phase 2 ledger binding recorded at 08:10 BJ
    op_store.record_nav_run_ledger_entry(
        run_id="morning-0810:lx:phase1",
        account="lx",
        nav_date="2026-12-30",
        trigger_source="scheduled_morning",
        status="captured_pending_prior_gap",
        valuation_ref=legacy_ref,
    )

    # Simulate slight live holding drift AFTER 08:10 (e.g. 600519 quantity changed from 10 -> 11 at 10:15 BJ)
    storage.upsert_holding(
        Holding(
            asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK,
            account="lx", broker="招商证券", quantity=11.0, currency="CNY",
            asset_class=AssetClass.CN_ASSET,
        )
    )

    # Intercept OpenD daily closes & Eastmoney fund NAV for historical repair
    def fake_opend_closes(symbols, nav_date, require_exact_code=False):
        assert nav_date == date(2026, 12, 30)
        closes = {
            "SH.600519": {"fact_date": "2026-12-30", "price": "1510.00"},
            "HK.00700": {"fact_date": "2026-12-30", "price": "418.00"},
            "US.SPY": {"fact_date": "2026-12-30", "price": "594.50"},
        }
        return {sym: closes[sym] for sym in symbols if sym in closes}

    def fake_eastmoney_fund(code, nav_date, *, allow_prior_fund_nav_days=0):
        assert nav_date == date(2026, 12, 30)
        if code == "001186":
            return {"fact_date": "2026-12-30", "price": "1.5000"}
        if code == "007722":
            if allow_prior_fund_nav_days == 0:
                raise ValueError(f"Eastmoney has no exact fund NAV on {nav_date}: {code}")
            return {"fact_date": "2026-12-29", "price": "1.8200"}
        raise ValueError(f"unexpected fund code: {code}")

    monkeypatch.setattr(
        "src.app.nav_valuation_evidence_service._fetch_opend_daily_closes",
        fake_opend_closes,
    )
    monkeypatch.setattr(
        "src.app.nav_valuation_evidence_service._fetch_eastmoney_fund_nav",
        fake_eastmoney_fund,
    )

    # --- Negative fail-closed checks on HistoricalNavValuationEvidenceService.prepare ---
    ev_svc = HistoricalNavValuationEvidenceService(
        storage=storage,
        portfolio=portfolio,
        evidence_store=ev_store,
        operation_state_store=op_store,
    )
    # 1) Wrong preparation (cash_flow_gate_failure) rejected
    other_prep = ev_store.save(
        ev_store.prepare(
            account="lx",
            nav_date=date(2026, 12, 30),
            source_run_id="other:lx",
            snapshot_time="2026-12-31T00:10:00+00:00",
            holdings_digest=validated_0810.normalized_holdings_digest,
            cash_flow_financial_fingerprint=ds_0810.financial_fingerprint,
            source_effect_store_revision=ds_0810.effect_store_revision,
            normalized_valuation=legacy_norm,
            preparation="cash_flow_gate_failure",
        )
    )
    with pytest.raises(ValueError, match="daily_pending_prior_gap"):
        ev_svc.prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=other_prep["valuation_ref"])

    # 2) Mismatched explicit digest / FX rejected
    with pytest.raises(ValueError, match="expected_holdings_digest"):
        ev_svc.prepare(
            account="lx", nav_date="2026-12-30",
            source_valuation_ref=legacy_ref,
            expected_holdings_digest="f" * 64,
            allow_prior_fund_nav_days=5,
        )
    with pytest.raises(ValueError, match="USDCNY"):
        ev_svc.prepare(
            account="lx", nav_date="2026-12-30",
            source_valuation_ref=legacy_ref,
            usdcny="7.9999",
            allow_prior_fund_nav_days=5,
        )

    # 3) Exact fund date (allow_prior_fund_nav_days=0) fails closed on T+2 QDII 007722
    with pytest.raises(ValueError, match="no exact fund NAV"):
        ev_svc.prepare(
            account="lx", nav_date="2026-12-30",
            source_valuation_ref=legacy_ref,
            allow_prior_fund_nav_days=0,
        )

    # 4) Cash-flow drift rejected fail-closed (both effect blocker & fingerprint mismatch)
    eff_db_path = data_dir / "cash_flow_effects.sqlite3"
    orig_eff_bytes = eff_db_path.read_bytes()
    manual_cf = ManualCashFlowFacts(
        record_id="cf-drift-v0256",
        flow_date=date(2026, 12, 30),
        account="lx",
        broker="招商证券",
        amount=Decimal("100"),
        currency="CNY",
        remark="drift",
    )
    cf_added = storage.add_cash_flow(
        CompletedCashFlowFacts(
            manual=manual_cf,
            flow_type=manual_cf.expected_flow_type,
            cny_amount=Decimal("100"),
            exchange_rate=Decimal("1"),
            dedup_key=manual_cf.expected_dedup_key,
            source="manual_test",
        )
    )
    try:
        with pytest.raises(Exception):
            ev_svc.prepare(
                account="lx", nav_date="2026-12-30",
                source_valuation_ref=legacy_ref,
                allow_prior_fund_nav_days=5,
            )
    finally:
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("DELETE FROM cash_flow WHERE record_id = ?", (cf_added.record_id,))
            conn.commit()
        finally:
            conn.close()
        eff_db_path.write_bytes(orig_eff_bytes)
        for suffix in ("-wal", "-shm"):
            Path(f"{eff_db_path}{suffix}").unlink(missing_ok=True)

    # 5) Tampered source artifact rejected fail-closed
    s_acct, s_date, s_dig = ev_store._parse_reference(legacy_ref)
    legacy_path = ev_store._path(account=s_acct, nav_date=s_date, digest=s_dig)
    orig_legacy_bytes = legacy_path.read_bytes()
    tampered_doc = json.loads(orig_legacy_bytes.decode("utf-8"))
    tampered_doc["source_run_id"] = "tampered:lx"
    legacy_path.write_text(json.dumps(tampered_doc), encoding="utf-8")
    try:
        with pytest.raises(ValueError, match="artifact digest mismatch"):
            ev_svc.prepare(
                account="lx", nav_date="2026-12-30",
                source_valuation_ref=legacy_ref,
                allow_prior_fund_nav_days=5,
            )
    finally:
        legacy_path.write_bytes(orig_legacy_bytes)

    # Remove the temporary other_prep artifact so backup/restore verifies only real recovery artifacts
    o_acct, o_date, o_dig = ev_store._parse_reference(other_prep["valuation_ref"])
    ev_store._path(account=o_acct, nav_date=o_date, digest=o_dig).unlink()

    # --- Positive CLI E2E at 10:30 BJ (intraday > 09:00 BJ!) ---
    intraday_utc = datetime(2026, 12, 31, 10, 30, tzinfo=BJ).astimezone(timezone.utc)
    orig_ps_init = PortfolioService.__init__

    def _patched_ps_init(self, *args, **kwargs):
        kwargs.setdefault("storage", storage)
        kwargs.setdefault("portfolio", portfolio)
        kwargs.setdefault("operation_state_store", op_store)
        kwargs.setdefault("now_utc_factory", lambda: intraday_utc)
        kwargs.setdefault("run_date_factory", lambda: date(2026, 12, 31))
        return orig_ps_init(self, *args, **kwargs)

    monkeypatch.setattr(PortfolioService, "__init__", _patched_ps_init)

    # Step 1: CLI preview `mino admin job nav-evidence` — verify R1-4 ABSOLUTE ZERO-WRITE (NO -shm exemption!)
    import hashlib

    def _snapshot_data_tree(root: Path) -> dict[str, tuple[int, int, str]]:
        snap: dict[str, tuple[int, int, str]] = {}
        for p in sorted(root.rglob("*")):
            if p.is_file():
                rel = str(p.relative_to(root))
                st = p.stat()
                snap[rel] = (st.st_size, st.st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
        return snap

    def _count_cf_scans() -> int:
        c = sqlite3.connect(f"file:{data_dir / 'cash_flow_effects.sqlite3'}?mode=ro&immutable=1", uri=True)
        try:
            return int(c.execute("SELECT COUNT(*) FROM cash_flow_scan_runs").fetchone()[0])
        finally:
            c.close()

    scans_before_preview = _count_cf_scans()
    tree_before_preview = _snapshot_data_tree(data_dir)
    rc_prev = cli_main([
        "admin", "job", "nav-evidence",
        "--account", "lx",
        "--nav-date", "2026-12-30",
        "--source-valuation-ref", legacy_ref,
        "--allow-prior-fund-nav-days", "5",
        "--json",
    ])
    assert rc_prev == 0
    tree_after_preview = _snapshot_data_tree(data_dir)
    assert tree_after_preview == tree_before_preview, (
        "preview (write=False) MUST NOT mutate ANY file (including all .sqlite3, -wal, -shm, locks) under data_dir"
    )
    assert _count_cf_scans() == scans_before_preview
    prev_out = json.loads(capsys.readouterr().out)
    assert prev_out["status"] == "ok"
    prev_data = prev_out["data"]
    assert prev_data["status"] == "preview"
    assert prev_data["write"] is False
    assert prev_data["holdings_source"] == "source_valuation_ref"
    assert prev_data["holding_count"] == 9
    assert prev_data["fund_fact_dates"] == {"001186": "2026-12-30", "007722": "2026-12-29"}
    assert Decimal(str(prev_data["total_value_cny"])) > Decimal("0")
    preview_digest = prev_data["artifact_digest"]

    # Preview did NOT write a second artifact file
    assert len(list((data_dir / "nav_valuation_evidence").rglob("*.json"))) == 1

    # Step 2: CLI write `mino admin job nav-evidence --write --confirm --expected-digest`
    rc_write = cli_main([
        "admin", "job", "nav-evidence",
        "--account", "lx",
        "--nav-date", "2026-12-30",
        "--source-valuation-ref", legacy_ref,
        "--allow-prior-fund-nav-days", "5",
        "--write", "--confirm",
        "--expected-digest", preview_digest,
        "--json",
    ])
    assert rc_write == 0
    write_out = json.loads(capsys.readouterr().out)
    assert write_out["status"] == "ok"
    write_data = write_out["data"]
    assert write_data["status"] == "written"
    assert write_data["artifact_digest"] == preview_digest
    new_ref = write_data["valuation_ref"]
    assert new_ref != legacy_ref
    loaded_new = ev_store.load(new_ref, expected_account="lx", expected_nav_date=date(2026, 12, 30))
    assert loaded_new["artifact"]["preparation"] == "historical_gap_recovery"
    assert loaded_new["artifact"]["target_period_evidence"]["repaired_from_valuation_ref"] == legacy_ref
    assert loaded_new["artifact"]["target_period_evidence"]["allow_prior_fund_nav_days"] == 5
    assert all(r.is_priced for r in loaded_new["normalized_valuation"].rows)

    # Step 3: CLI intraday `mino admin job nav-close --valuation-ref <new_ref> --execution direct --write --confirm`
    rc_close = cli_main([
        "admin", "job", "nav-close",
        "--account", "lx",
        "--nav-date", "2026-12-30",
        "--valuation-ref", new_ref,
        "--execution", "direct",
        "--write", "--confirm",
        "--json",
    ])
    assert rc_close == 0
    close_out = json.loads(capsys.readouterr().out)
    assert close_out["status"] == "ok", close_out
    close_item = close_out["data"]["items"][0]
    assert close_item["success"] is True, close_item
    assert close_item.get("status") == "written" or close_item.get("persisted") is True, close_item

    # Verify nav_history is final & complete
    nav_row = storage.get_nav_on_date("lx", date(2026, 12, 30))
    assert nav_row is not None
    assert nav_row.details["finality"]["status"] == "final"
    assert nav_row.details["snapshot_status"] == "complete"
    assert nav_row.details["snapshot_persisted"] is True

    # Verify holdings_snapshot persisted ALL 9 holdings from 08:10 (600519=10, NOT drifted 11!)
    snaps = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-12-30")
    assert len(snaps) == 9
    snap_by_id = {s.asset_id: s for s in snaps}
    assert Decimal(str(snap_by_id["600519"].quantity)) == Decimal("10")
    assert Decimal(str(snap_by_id["CNY-CASH"].quantity)) == Decimal("3000")
    assert Decimal(str(snap_by_id["SPY"].price)) == Decimal("594.50")
    assert Decimal(str(snap_by_id["US.AAPL261230C250000"].price)) == Decimal("0")
    assert Decimal(str(snap_by_id["US.FUTU261231C100000"].price)) == Decimal("2.40")

    # Verify nav_coverage is healthy!
    cov = NavCoverageAuditService(
        storage=storage, operation_state_store=op_store, calendar=cal,
    ).audit_account_readonly(
        "lx", run_date=date(2026, 12, 31), now_utc=intraday_utc, calendar=cal,
    )
    assert cov["overall_status"] == "healthy", cov
    assert cov["active_segment_issues"] == []

    # Verify backup & verify-only restore pass 100%!
    backup_dir = tmp_path / "backup_out"
    bak_res = backup_consistent_recovery(out_dir=backup_dir, data_dir=data_dir)
    assert bak_res.get("manifest_sha256") or bak_res.get("backup_dir"), bak_res
    ver_res = restore_consistent_recovery(
        from_dir=backup_dir,
        target_data_dir=tmp_path / "restore_target",
        verify_only=True,
    )
    assert ver_res["success"] is True, ver_res
    assert ver_res["verification"]["nav_valuation_evidence_count"] == 2
    assert ver_res["verification"]["nav_valuation_evidence_referenced_count"] == 1


def test_p1_source_valuation_ref_rejects_fx_confirmation_fingerprint_drift_and_cli_locks(
    tmp_path, capsys
):
    """Explicitly verify verify_replay_cash_flow_evidence_freshness blocks BOTH
    financial_fingerprint and fx_confirmation_fingerprint drift, and CLI enforces
    required flags when --source-valuation-ref is omitted."""
    ev_store = NavValuationEvidenceStore(tmp_path / "ev")
    h = Holding(
        record_id="r1",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        account="lx",
        broker="招商证券",
        quantity=100.0,
        currency="CNY",
        asset_class=AssetClass.CASH,
    )
    norm = NormalizedValuationSnapshot._from_valuation_service(
        account="lx",
        rows=(
            NormalizedValuationRow.from_holding(
                h, account="lx", normalized_type="cash",
                price=1, cny_price=1, source="fixed",
            ),
        ),
        shares=100.0,
        price_evidence={"CNY-CASH": {"price": 1, "cny_price": 1, "currency": "CNY", "source": "fixed"}},
        holdings_provenance={"normalized_holdings_digest": "1" * 64},
        source_provenance={"fetch_prices": False},
    )
    saved = ev_store.save(
        ev_store.prepare(
            account="lx",
            nav_date=date(2026, 12, 30),
            source_run_id="morning:lx",
            snapshot_time="2026-12-31T00:10:00+00:00",
            holdings_digest="1" * 64,
            cash_flow_financial_fingerprint="2" * 64,
            cash_flow_fx_confirmation_fingerprint="3" * 64,
            source_effect_store_revision="cfs_1",
            normalized_valuation=norm,
            preparation="daily_pending_prior_gap",
            target_period_evidence={"futu_fx_rates": {"USDCNY": "7.02", "HKDCNY": "0.90"}},
        )
    )

    class DriftedFxDataset:
        financial_fingerprint = "2" * 64
        fx_confirmation_fingerprint = "9" * 64
        effect_store_revision = "cfs_2"

        @staticmethod
        def assert_official_scope(**_kwargs):
            return None

    svc = HistoricalNavValuationEvidenceService(
        storage=SimpleNamespace(),
        portfolio=SimpleNamespace(
            build_cash_flow_dataset=lambda **_kwargs: DriftedFxDataset(),
        ),
        evidence_store=ev_store,
    )
    with pytest.raises(ValueError, match="FX confirmation fingerprint mismatch"):
        svc.prepare(
            account="lx",
            nav_date="2026-12-30",
            source_valuation_ref=saved["valuation_ref"],
        )

    # CLI without --source-valuation-ref still requires all legacy flags
    rc_missing = cli_main([
        "admin", "job", "nav-evidence",
        "--account", "lx",
        "--nav-date", "2026-12-30",
        "--json",
    ])
    assert rc_missing != 0
    err_missing = json.loads(capsys.readouterr().out)
    assert err_missing["success"] is False
    assert "missing required arguments" in err_missing["error"]["message"]

    # CLI --write without --confirm / --expected-digest still exits fail-closed
    rc_no_confirm = cli_main([
        "admin", "job", "nav-evidence",
        "--account", "lx",
        "--nav-date", "2026-12-30",
        "--source-valuation-ref", saved["valuation_ref"],
        "--write",
        "--json",
    ])
    assert rc_no_confirm != 0
    err_no_confirm = json.loads(capsys.readouterr().out)
    assert err_no_confirm["success"] is False
    assert "--confirm" in err_no_confirm["error"]["message"]


# =====================================================================
# 5. Astra R1 Counterexample Regressions (R1-1 through R1-10)
# =====================================================================


def test_r1_1_and_r1_2_incomplete_archive_still_enforces_holdings_conflict_and_cf_fx_freshness(
    tmp_path, monkeypatch
):
    """R1-1: Skipping unpriced daily_pending_prior_gap MUST still reject holdings_evidence_conflict
    when submitted historical holdings disagree (SPY=5 archived vs SPY=6 submitted).
    R1-2: Skipping unpriced archive MUST still run verify_replay_cash_flow_evidence_freshness
    and fail with archived_evidence_cash_flow_drifted / archived_evidence_fx_confirmation_drifted."""
    data_dir = tmp_path / "data"
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(
        db_path=db_path,
        data_dir=data_dir,
        operation_db_path=op_path,
        cutover_date="2026-07-01",
        confirm=True,
    )
    storage = SqliteStorage(db_path)
    op_store = OperationStateStore(op_path)
    ev_store = NavValuationEvidenceStore(root=data_dir / "nav_valuation_evidence")
    holdings_ev_store = HistoricalHoldingsEvidenceStore(root=data_dir / "nav_holdings_evidence")

    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda k, d=None: "2026-07-01" if k == "cash_flow.effects.cutover_date" else orig_get(k, d),
    )
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(
        "src.app.cash_flow_effect_store.CashFlowEffectStore.resolve_db_path",
        classmethod(lambda cls, db_path=None: db_path or (data_dir / "cash_flow_effects.sqlite3")),
    )

    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2026, 12, 29),
            total_value=10000.0, shares=10000.0, nav=1.0,
            details=_final_details("2026-12-29"),
        ),
        overwrite_existing=True,
    )
    storage.upsert_holding(
        Holding(
            asset_id="SPY", asset_name="SPDR S&P 500 ETF",
            asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
            quantity=5.0, currency="USD", asset_class=AssetClass.US_ASSET,
        )
    )

    h_spy = Holding(
        record_id="rec_spy", asset_id="SPY", asset_name="SPDR S&P 500 ETF",
        asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
        quantity=5.0, currency="USD", asset_class=AssetClass.US_ASSET,
    )
    unpriced_norm = NormalizedValuationSnapshot._from_valuation_service(
        account="lx",
        rows=(
            NormalizedValuationRow.from_holding(
                h_spy, account="lx", normalized_type="fund",
                price=None, cny_price=None, source="missing_price",
            ),
        ),
        shares=10000.0,
        price_evidence={},
        holdings_provenance={"normalized_holdings_digest": "a" * 64, "record_count": 1},
        source_provenance={"fetch_prices": True},
    )
    cal = BusinessCalendarService.from_static_exchange_calendar()

    # Controlled portfolio returning deterministic complete datasets so we can test both
    # financial_fingerprint drift and fx_confirmation_fingerprint drift cleanly.
    ds_state = {
        "fin_fp": "1" * 64,
        "fx_fp": "2" * 64,
    }

    class ControlledPortfolio:
        @staticmethod
        def build_cash_flow_dataset(**_kwargs):
            return SimpleNamespace(
                complete=True,
                financial_fingerprint=ds_state["fin_fp"],
                fx_confirmation_fingerprint=ds_state["fx_fp"],
                effect_store_revision="cfs_test",
            )

    saved_legacy = ev_store.save(
        ev_store.prepare(
            account="lx",
            nav_date=date(2026, 12, 30),
            source_run_id="legacy-morning:lx",
            snapshot_time="2026-12-31T00:10:00+00:00",
            holdings_digest="a" * 64,
            cash_flow_financial_fingerprint="1" * 64,
            cash_flow_fx_confirmation_fingerprint="2" * 64,
            source_effect_store_revision="cfs_test",
            normalized_valuation=unpriced_norm,
            preparation="daily_pending_prior_gap",
        )
    )
    op_store.record_nav_run_ledger_entry(
        run_id="legacy-morning:lx:phase1",
        account="lx",
        nav_date="2026-12-30",
        trigger_source="scheduled_morning",
        status="captured_pending_prior_gap",
        valuation_ref=saved_legacy["valuation_ref"],
    )

    builder = HistoricalNavEvidenceBuilder(
        storage=storage,
        portfolio=ControlledPortfolio(),
        operation_state_store=op_store,
        valuation_evidence_store=ev_store,
        holdings_evidence_store=holdings_ev_store,
        quote_resolver=HistoricalQuoteResolver(),
    )
    now_after = datetime(2026, 12, 31, 10, 30, tzinfo=BJ).astimezone(timezone.utc)

    # R1-1: Submit conflicting SPY=6 vs archived SPY=5 -> holdings_evidence_conflict!
    he_conflict = holdings_ev_store.save(
        holdings_ev_store.prepare(
            {
                "schema_version": "mino.historical_holdings_evidence.v1",
                "mode": "dated_full_snapshot",
                "account": "lx",
                "as_of": "2026-12-30",
                "covered_brokers": ["富途"],
                "source": "broker_statement",
                "evidence_ref": "stmt-conflict",
                "attested_by": "ops",
                "attested_at": "2026-12-31T02:00:00+00:00",
                "holdings": [
                    {
                        "broker": "富途",
                        "asset_id": "SPY",
                        "asset_name": "SPDR S&P 500 ETF",
                        "asset_type": "exchange_fund",
                        "quantity": "6",
                        "currency": "USD",
                        "asset_class": "美国资产",
                    }
                ],
            },
            expected_account="lx",
        )
    )
    res_conflict = builder.build(
        account="lx",
        nav_date=date(2026, 12, 30),
        run_id="r1-1-conflict",
        calendar=cal,
        now_utc=now_after,
        allow_agent_supplement=False,
    )
    assert res_conflict.success is False
    assert res_conflict.status == "holdings_evidence_conflict"

    # Replace with matching SPY=5 for R1-2 cash-flow / FX fingerprint drift checks
    holdings_ev_store._path(account="lx", digest=he_conflict["artifact_digest"]).unlink()
    holdings_ev_store.save(
        holdings_ev_store.prepare(
            {
                "schema_version": "mino.historical_holdings_evidence.v1",
                "mode": "dated_full_snapshot",
                "account": "lx",
                "as_of": "2026-12-30",
                "covered_brokers": ["富途"],
                "source": "broker_statement",
                "evidence_ref": "stmt-match",
                "attested_by": "ops",
                "attested_at": "2026-12-31T02:00:00+00:00",
                "holdings": [
                    {
                        "broker": "富途",
                        "asset_id": "SPY",
                        "asset_name": "SPDR S&P 500 ETF",
                        "asset_type": "exchange_fund",
                        "quantity": "5",
                        "currency": "USD",
                        "asset_class": "美国资产",
                    }
                ],
            },
            expected_account="lx",
        )
    )

    # R1-2a: Cash-flow financial fingerprint drifted -> archived_evidence_cash_flow_drifted
    ds_state["fin_fp"] = "9" * 64
    res_cf_drift = builder.build(
        account="lx",
        nav_date=date(2026, 12, 30),
        run_id="r1-2-cf-drift",
        calendar=cal,
        now_utc=now_after,
        allow_agent_supplement=False,
    )
    assert res_cf_drift.success is False
    assert res_cf_drift.status == "archived_evidence_cash_flow_drifted"

    # R1-2b: FX confirmation fingerprint drifted -> archived_evidence_fx_confirmation_drifted
    ds_state["fin_fp"] = "1" * 64
    ds_state["fx_fp"] = "8" * 64
    res_fx_drift = builder.build(
        account="lx",
        nav_date=date(2026, 12, 30),
        run_id="r1-2-fx-drift",
        calendar=cal,
        now_utc=now_after,
        allow_agent_supplement=False,
    )
    assert res_fx_drift.success is False
    assert res_fx_drift.status == "archived_evidence_fx_confirmation_drifted"


def test_r1_3_exchange_fund_strict_validation_across_all_entrypoints_and_existing_prices():
    """R1-3: Single-track strict validation rejects cross-market prefixes, wrong mainland
    exchange prefixes, fullwidth digits, mismatched currencies, and blank codes across
    markets_for_holdings, _exchange_target_for_holding, _opend_symbol, and
    HistoricalQuoteResolver.resolve even when existing_verified_prices is populated."""
    # Valid prefixed & bare forms
    valid_cases = [
        ("US.SPY", AssetType.EXCHANGE_FUND, "USD", ("US", "US.SPY", "USD")),
        ("BRK.B", AssetType.EXCHANGE_FUND, "USD", ("US", "US.BRK.B", "USD")),
        ("HK.02800", AssetType.EXCHANGE_FUND, "HKD", ("HK", "HK.02800", "HKD")),
        ("SH.513500", AssetType.EXCHANGE_FUND, "CNY", ("CN", "SH.513500", "CNY")),
        ("SZ.159941", AssetType.EXCHANGE_FUND, "CNY", ("CN", "SZ.159941", "CNY")),
    ]
    for code, atype, ccy, expected in valid_cases:
        h = Holding(
            asset_id=code, asset_name=code, asset_type=atype,
            account="lx", broker="富途", quantity=1, currency=ccy,
        )
        assert _exchange_target_for_holding(h) == expected
        assert _opend_symbol(h) == (expected[1], expected[2])
        assert markets_for_holdings([h]) == (expected[0],)

    # Invalid cases MUST raise ValueError in ALL 3 helpers
    invalid_cases = [
        ("HK.SPY", AssetType.EXCHANGE_FUND, "USD"),
        ("SZ.513500", AssetType.EXCHANGE_FUND, "CNY"),
        ("SH.159941", AssetType.EXCHANGE_FUND, "CNY"),
        ("SPY", AssetType.EXCHANGE_FUND, "CNY"),
        ("SPY", AssetType.EXCHANGE_FUND, "EUR"),
        ("513500", AssetType.EXCHANGE_FUND, "USD"),
        ("０２８００", AssetType.EXCHANGE_FUND, "HKD"),
        ("００７００", AssetType.HK_STOCK, "HKD"),
        ("   ", AssetType.EXCHANGE_FUND, "USD"),
        ("1234", AssetType.EXCHANGE_FUND, "HKD"),
    ]
    for code, atype, ccy in invalid_cases:
        h = SimpleNamespace(asset_id=code, asset_type=atype, currency=ccy, quantity=1)
        with pytest.raises(ValueError):
            _exchange_target_for_holding(h)
        with pytest.raises(ValueError):
            _opend_symbol(h)
        if atype == AssetType.EXCHANGE_FUND:
            with pytest.raises(ValueError):
                markets_for_holdings([h])

    # HistoricalQuoteResolver.resolve MUST reject SPY+CNY and 513500+USD EVEN WITH existing_verified_prices!
    resolver = HistoricalQuoteResolver()
    for bad_code, bad_ccy in (("SPY", "CNY"), ("513500", "USD")):
        bad_holding = Holding(
            asset_id=bad_code, asset_name=bad_code, asset_type=AssetType.EXCHANGE_FUND,
            account="lx", broker="富途", quantity=5, currency=bad_ccy,
        )
        with pytest.raises(ValueError):
            resolver.resolve(
                [bad_holding],
                nav_date=date(2026, 12, 30),
                explicit_fx_rates={"USDCNY": "7.02"},
                existing_verified_prices={
                    bad_code: {
                        "code": bad_code,
                        "price": 100.0,
                        "cny_price": 100.0 if bad_ccy == "CNY" else 702.0,
                        "exchange_rate": 1.0 if bad_ccy == "CNY" else 7.02,
                        "currency": bad_ccy,
                        "fact_date": "2026-12-30",
                        "source": "verified_test",
                    }
                },
                allow_agent_supplement=False,
            )


def test_r1_5_r1_6_r1_7_r1_8_r1_9_source_valuation_ref_security_gates(tmp_path):
    """Cover Astra R1-5 (per-pair FX across all archived sources), R1-6 (mandatory FX confirmation
    fingerprint), R1-7 (4-layer holdings binding & forgery rejection), R1-8 (strict option
    price_evidence contract), and R1-9 (allow_prior_fund_nav_days=0 exact fund date gate)."""
    ev_store = NavValuationEvidenceStore(tmp_path / "ev")
    he_store = HistoricalHoldingsEvidenceStore(tmp_path / "he")

    h_cash = Holding(
        record_id="r_cash", asset_id="CNY-CASH", asset_name="人民币现金",
        asset_type=AssetType.CASH, account="lx", broker="富途",
        quantity=1000.0, currency="CNY", asset_class=AssetClass.CASH,
    )
    h_mmf = Holding(
        record_id="r_mmf", asset_id="CNY-MMF", asset_name="货币基金",
        asset_type=AssetType.MMF, account="lx", broker="富途",
        quantity=2000.0, currency="CNY", asset_class=AssetClass.CASH,
    )
    h_spy = Holding(
        record_id="r_spy", asset_id="SPY", asset_name="SPY",
        asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
        quantity=5.0, currency="USD", asset_class=AssetClass.US_ASSET,
    )
    h_opt = Holding(
        record_id="r_opt", asset_id="US.FUTU261231C100000", asset_name="FUTU Call",
        asset_type=AssetType.OPTION, account="lx", broker="富途",
        quantity=2.0, currency="USD", asset_class=AssetClass.US_ASSET,
        contract_multiplier=100,
    )

    class MatchingDataset:
        financial_fingerprint = "2" * 64
        fx_confirmation_fingerprint = "3" * 64
        effect_store_revision = "cfs_live"

        @staticmethod
        def assert_official_scope(**_kwargs):
            return None

    def _make_source_artifact(
        *,
        rows=None,
        price_evidence=None,
        tpe=None,
        prov_extra=None,
        top_fx_fp="3" * 64,
        record_count=4,
    ):
        actual_rows = rows or (
            NormalizedValuationRow.from_holding(h_cash, account="lx", normalized_type="cash", price=1, cny_price=1, source="fixed"),
            NormalizedValuationRow.from_holding(h_mmf, account="lx", normalized_type="cash", price=1, cny_price=1, source="fixed"),
            NormalizedValuationRow.from_holding(h_spy, account="lx", normalized_type="fund", price=None, cny_price=None, source="missing_price"),
            NormalizedValuationRow.from_holding(h_opt, account="lx", normalized_type="option", price=Decimal("2.40"), cny_price=Decimal("16.83744"), source="futu_opend_option_close"),
        )
        pe = (
            price_evidence
            if price_evidence is not None
            else {
                "US.FUTU261231C100000": {
                    "code": "US.FUTU261231C100000",
                    "source": "futu_opend_option_close",
                    "fact_date": "2026-12-30",
                    "currency": "USD",
                    "price": "2.40",
                }
            }
        )
        prov = {
            "normalized_holdings_digest": "1" * 64,
            "record_count": record_count,
            "futu_capture": {
                "broker": "富途",
                "asset_id": "CNY-CASH",
                "target": "1000",
                "fund_assets": "2000",
                "fx": {"rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}},
            },
            **(prov_extra or {}),
        }
        norm = NormalizedValuationSnapshot._from_valuation_service(
            account="lx",
            rows=actual_rows,
            shares=10000.0,
            price_evidence=pe,
            holdings_provenance=prov,
            source_provenance={"fetch_prices": False},
        )
        return ev_store.save(
            ev_store.prepare(
                account="lx",
                nav_date=date(2026, 12, 30),
                source_run_id="morning:lx",
                snapshot_time="2026-12-31T00:10:00+00:00",
                holdings_digest="1" * 64,
                cash_flow_financial_fingerprint="2" * 64,
                cash_flow_fx_confirmation_fingerprint=top_fx_fp,
                source_effect_store_revision="cfs_1",
                normalized_valuation=norm,
                preparation="daily_pending_prior_gap",
                target_period_evidence=tpe,
            )
        )["valuation_ref"]

    class LivePreflightSameDigest:
        def __init__(self, live_holdings):
            self._live_holdings = live_holdings

        def prepare_account(self, **_kwargs):
            live_holdings = self._live_holdings

            class _Snap:
                normalized_holdings_digest = "1" * 64

                @staticmethod
                def to_valuation_holdings():
                    return list(live_holdings)

            return {"success": True, "validated_snapshot": _Snap()}

    class LivePreflightDrifted:
        @staticmethod
        def prepare_account(**_kwargs):
            class _Snap:
                normalized_holdings_digest = "d" * 64

                @staticmethod
                def to_valuation_holdings():
                    return []

            return {"success": True, "validated_snapshot": _Snap()}

    class EmptyLedger:
        @staticmethod
        def list_nav_run_ledger(_account, limit=2000):
            return []

    class DummyPortfolio:
        @staticmethod
        def build_cash_flow_dataset(**_kwargs):
            return MatchingDataset()

        @staticmethod
        def calculate_normalized_valuation(**_kwargs):
            raise AssertionError("must fail before valuation calculation")

    def _svc(preflight=None, ledger=None):
        return HistoricalNavValuationEvidenceService(
            storage=SimpleNamespace(),
            portfolio=DummyPortfolio(),
            holdings_preflight=preflight or LivePreflightSameDigest([h_cash, h_mmf, h_spy, h_opt]),
            evidence_store=ev_store,
            operation_state_store=ledger or EmptyLedger(),
            holdings_evidence_store=he_store,
            price_snapshot_builder=lambda *a, **k: build_historical_price_snapshot(
                *a,
                opend_loader=lambda syms, d: {
                    s: {"fact_date": d.isoformat(), "price": "594.50"} for s in syms
                },
                option_close_fetcher=lambda *oa, **ok: (_ for _ in ()).throw(
                    AssertionError("must NOT silently fall back to fetch_option_closes on corrupt price_evidence")
                ),
                **k,
            ),
        )

    # R1-5a: Partial futu_fx_rates missing USDCNY MUST still check futu_capture.fx.rates.USDCNY!
    ref_partial_fx = _make_source_artifact(
        tpe={
            "futu_fx_rates": {"HKDCNY": "0.9012"},
            "fx_confirmation_fingerprint": "3" * 64,
        }
    )
    with pytest.raises(ValueError, match="USDCNY does not match"):
        _svc().prepare(
            account="lx", nav_date="2026-12-30",
            source_valuation_ref=ref_partial_fx, usdcny="9",
        )

    # R1-5b: Conflicting archived FX across futu_fx_rates vs futu_capture.fx.rates -> fail-closed!
    ref_conflict_fx = _make_source_artifact(
        tpe={
            "futu_fx_rates": {"USDCNY": "7.5000", "HKDCNY": "0.9012"},
            "fx_confirmation_fingerprint": "3" * 64,
        }
    )
    with pytest.raises(ValueError, match="conflicting archived USDCNY"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_conflict_fx)

    # R1-6a: Missing BOTH top-level and target_period_evidence fx_confirmation_fingerprint -> fail-closed!
    ref_no_fx_fp = _make_source_artifact(
        top_fx_fp=None,
        tpe={"futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}},
    )
    with pytest.raises(ValueError, match="missing verifiable cash_flow_fx_confirmation_fingerprint"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_no_fx_fp)

    # R1-6b: Mismatched top-level vs target_period_evidence fx_confirmation_fingerprint -> fail-closed!
    ref_mismatch_fx_fp = _make_source_artifact(
        top_fx_fp="3" * 64,
        tpe={
            "futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"},
            "fx_confirmation_fingerprint": "4" * 64,
        },
    )
    with pytest.raises(ValueError, match="fx_confirmation_fingerprint mismatch"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_mismatch_fx_fp)

    # R1-7a: Forged row quantity (SPY 5 -> 999) keeping old holdings_digest -> caught by Layer 3!
    h_spy_forged = h_spy.model_copy(update={"quantity": 999.0})
    ref_forged_row = _make_source_artifact(
        rows=(
            NormalizedValuationRow.from_holding(h_cash, account="lx", normalized_type="cash", price=1, cny_price=1, source="fixed"),
            NormalizedValuationRow.from_holding(h_mmf, account="lx", normalized_type="cash", price=1, cny_price=1, source="fixed"),
            NormalizedValuationRow.from_holding(h_spy_forged, account="lx", normalized_type="fund", price=None, cny_price=None, source="missing_price"),
            NormalizedValuationRow.from_holding(h_opt, account="lx", normalized_type="option", price=Decimal("2.40"), cny_price=Decimal("16.83744"), source="futu_opend_option_close"),
        ),
        tpe={"futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}, "fx_confirmation_fingerprint": "3" * 64},
    )
    with pytest.raises(ValueError, match="conflict with live holdings"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_forged_row)

    # R1-7b: Forged row when live holdings drifted AND not in nav_run_ledger -> caught by Layer 4!
    with pytest.raises(ValueError, match="not bound to live holdings, nav_run_ledger"):
        _svc(preflight=LivePreflightDrifted(), ledger=EmptyLedger()).prepare(
            account="lx", nav_date="2026-12-30", source_valuation_ref=ref_forged_row,
        )

    # R1-7c: record_count mismatch -> caught by Layer 1a!
    ref_bad_count = _make_source_artifact(
        record_count=99,
        tpe={"futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}, "fx_confirmation_fingerprint": "3" * 64},
    )
    with pytest.raises(ValueError, match="row count mismatch"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_bad_count)

    # R1-7d: futu_capture.target mismatch with Futu CNY-CASH row -> caught by Layer 1b!
    ref_bad_futu_cash = _make_source_artifact(
        prov_extra={
            "futu_capture": {
                "broker": "富途",
                "asset_id": "CNY-CASH",
                "target": "99999",
                "fund_assets": "2000",
                "fx": {"rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}},
            }
        },
        tpe={"futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}, "fx_confirmation_fingerprint": "3" * 64},
    )
    with pytest.raises(ValueError, match="futu_capture.target"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_bad_futu_cash)

    # R1-7e: business_holdings_digest mismatch -> caught by Layer 2!
    ref_bad_biz = _make_source_artifact(
        tpe={
            "futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"},
            "fx_confirmation_fingerprint": "3" * 64,
            "business_holdings_digest": "e" * 64,
        },
    )
    with pytest.raises(ValueError, match="business_holdings_digest mismatch"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_bad_biz)

    # R1-8a: option price_evidence internal code mismatch (AAPL inside FUTU key) -> fail-closed!
    ref_opt_bad_code = _make_source_artifact(
        price_evidence={
            "US.FUTU261231C100000": {
                "code": "US.AAPL261231C200000",
                "source": "futu_opend_option_close",
                "fact_date": "2026-12-30",
                "currency": "USD",
                "price": "2.40",
            }
        },
        tpe={"futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}, "fx_confirmation_fingerprint": "3" * 64},
    )
    with pytest.raises(ValueError, match="code mismatch"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_opt_bad_code)

    # R1-8b: option price_evidence price (22) conflicts with source row price (2.40) -> fail-closed!
    ref_opt_conflict_price = _make_source_artifact(
        price_evidence={
            "US.FUTU261231C100000": {
                "code": "US.FUTU261231C100000",
                "source": "futu_opend_option_close",
                "fact_date": "2026-12-30",
                "currency": "USD",
                "price": "22.00",
            }
        },
        tpe={"futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}, "fx_confirmation_fingerprint": "3" * 64},
    )
    with pytest.raises(ValueError, match="conflicts with source valuation row price"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_opt_conflict_price)

    # R1-8c: option price_evidence wrong source / future fact_date -> fail-closed (NEVER silently fallback!)
    ref_opt_bad_src = _make_source_artifact(
        price_evidence={
            "US.FUTU261231C100000": {
                "code": "US.FUTU261231C100000",
                "source": "manual_tampered",
                "fact_date": "2026-12-30",
                "currency": "USD",
                "price": "2.40",
            }
        },
        tpe={"futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}, "fx_confirmation_fingerprint": "3" * 64},
    )
    with pytest.raises(ValueError, match="futu_opend_option_close"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_opt_bad_src)

    ref_opt_future_date = _make_source_artifact(
        price_evidence={
            "US.FUTU261231C100000": {
                "code": "US.FUTU261231C100000",
                "source": "futu_opend_option_close",
                "fact_date": "2026-12-31",
                "currency": "USD",
                "price": "2.40",
            }
        },
        tpe={"futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"}, "fx_confirmation_fingerprint": "3" * 64},
    )
    with pytest.raises(ValueError, match="fact_date mismatch"):
        _svc().prepare(account="lx", nav_date="2026-12-30", source_valuation_ref=ref_opt_future_date)

    # R1-9: build_historical_price_snapshot with allow_prior_fund_nav_days=0 rejects nav_date-1 from injected fund_loader
    h_fund = Holding(
        asset_id="007722", asset_name="QDII", asset_type=AssetType.OTC_FUND,
        account="lx", broker="天天基金", quantity=100, currency="CNY",
    )
    with pytest.raises(ValueError, match="older than lookback window"):
        build_historical_price_snapshot(
            [h_fund],
            nav_date=date(2026, 12, 30),
            valuation_as_of="2026-12-31T08:10:00+08:00",
            usdcny="7.02",
            hkdcny="0.90",
            fund_loader=lambda _c, _d: {"fact_date": "2026-12-29", "price": "1.82"},
            allow_prior_fund_nav_days=0,
        )


def test_r1_10_nav_evidence_schema_exposes_all_parameters_and_write_locks(capsys):
    """R1-10: `mino admin job nav-evidence --schema --json` exposes full business
    parameters, --source-valuation-ref, --allow-prior-fund-nav-days, and write lock flags."""
    rc = cli_main(["admin", "job", "nav-evidence", "--schema", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    schema = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    assert schema["admin_only"] is True
    assert schema["mutating"] is True
    assert schema["requires_confirmation"] is True
    flags = {flag for param in schema["parameters"] for flag in param["flags"]}
    expected_flags = {
        "--account",
        "--nav-date",
        "--source-valuation-ref",
        "--allow-prior-fund-nav-days",
        "--source-run-id",
        "--expected-holdings-digest",
        "--expected-cash-flow-fingerprint",
        "--source-effect-store-revision",
        "--valuation-as-of",
        "--usdcny",
        "--hkdcny",
        "--write",
        "--confirm",
        "--expected-digest",
    }
    assert expected_flags <= flags, f"missing flags in schema: {expected_flags - flags}"


# =====================================================================
# 6. Astra R2 Counterexample Regressions (R1-4, R1-5, R1-7)
# =====================================================================


def test_r2_4_default_cli_preview_without_injected_op_store_is_100pct_zero_byte_change(
    tmp_path, monkeypatch, capsys
):
    """R1-4 (default CLI path, un-injected PortfolioService): even when
    mino_operation_state.sqlite3 has an uncheckpointed -wal file and portfolio.sqlite3
    exists on disk, `mino admin job nav-evidence --source-valuation-ref ...` (write=False)
    MUST NOT touch, checkpoint, or modify ANY file (including .sqlite3, -wal, -shm, locks)."""
    import hashlib

    data_dir = tmp_path / "data"
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(
        db_path=db_path,
        data_dir=data_dir,
        operation_db_path=op_path,
        cutover_date="2026-07-01",
        confirm=True,
    )
    storage = SqliteStorage(db_path)
    op_store = OperationStateStore(op_path)
    ev_store = NavValuationEvidenceStore(root=data_dir / "nav_valuation_evidence")

    orig_get = config.get

    def _cfg_get(key, default=None):
        if key == "nav.accounts":
            return ["lx"]
        if key == "futu.profiles":
            return {}
        if key == "nav.calendar_source":
            return "static"
        if key == "notifications.feishu.enabled":
            return False
        if key == "cash_flow.effects.cutover_date":
            return "2026-07-01"
        if key == "storage.backend":
            return "sqlite"
        if key == "accounts":
            return {"lx": {}}
        return orig_get(key, default)

    monkeypatch.setattr(config, "get", _cfg_get)
    monkeypatch.setattr(config, "get_storage_backend", lambda: "sqlite")
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "peek_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "get_sqlite_db_path", lambda: db_path)
    monkeypatch.setattr(config, "feishu_notifications_enabled", lambda: False)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(
        "src.app.cash_flow_effect_store.CashFlowEffectStore.resolve_db_path",
        classmethod(lambda cls, db_path=None: db_path or (data_dir / "cash_flow_effects.sqlite3")),
    )

    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2026, 12, 29),
            total_value=10000.0, shares=10000.0, nav=1.0,
            details=_final_details("2026-12-29"),
        ),
        overwrite_existing=True,
    )
    storage.upsert_holding(
        Holding(
            asset_id="SPY", asset_name="SPDR S&P 500 ETF",
            asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
            quantity=5.0, currency="USD", asset_class=AssetClass.US_ASSET,
        )
    )
    wconn = sqlite3.connect(db_path)
    try:
        wconn.execute(
            "UPDATE holdings SET created_at_utc = '2026-12-29T07:00:00+00:00', updated_at_utc = '2026-12-29T07:00:00+00:00'"
        )
        wconn.execute("DELETE FROM holding_audit_log")
        wconn.commit()
    finally:
        wconn.close()

    pf = HoldingsNavPreflightService(storage=storage).prepare_account(
        account="lx", dry_run=True, confirm=False, trigger={"mode": "seed"},
    )
    validated = pf["validated_snapshot"]
    portfolio = PortfolioManager(storage=storage, price_fetcher=None)
    ds = portfolio.build_cash_flow_dataset(
        account="lx", nav_date=date(2026, 12, 30), run_id="seed:lx",
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
    )
    unpriced_norm = portfolio.calculate_normalized_valuation(
        account="lx", fetch_prices=False, holdings=validated.to_valuation_holdings(),
        price_snapshot={}, price_warnings=[], holdings_provenance=validated.provenance(),
    )
    saved = ev_store.save(
        ev_store.prepare(
            account="lx",
            nav_date=date(2026, 12, 30),
            source_run_id="morning-default:lx",
            snapshot_time="2026-12-31T00:10:00+00:00",
            holdings_digest=validated.normalized_holdings_digest,
            cash_flow_financial_fingerprint=ds.financial_fingerprint,
            cash_flow_fx_confirmation_fingerprint=ds.fx_confirmation_fingerprint,
            source_effect_store_revision=ds.effect_store_revision,
            normalized_valuation=unpriced_norm,
            preparation="daily_pending_prior_gap",
            target_period_evidence={
                "futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"},
                "fx_confirmation_fingerprint": ds.fx_confirmation_fingerprint,
            },
        )
    )
    # Write a ledger entry so mino_operation_state.sqlite3-wal is non-empty!
    op_store.record_nav_run_ledger_entry(
        run_id="morning-default:lx:phase1",
        account="lx",
        nav_date="2026-12-30",
        trigger_source="scheduled_morning",
        status="captured_pending_prior_gap",
        valuation_ref=saved["valuation_ref"],
    )
    # Also simulate live holding drift so Layer 4 MUST read nav_run_ledger from the WAL!
    storage.upsert_holding(
        Holding(
            asset_id="SPY", asset_name="SPDR S&P 500 ETF",
            asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
            quantity=6.0, currency="USD", asset_class=AssetClass.US_ASSET,
        )
    )

    monkeypatch.setattr(
        "src.app.nav_valuation_evidence_service._fetch_opend_daily_closes",
        lambda syms, d, require_exact_code=False: {
            s: {"fact_date": d.isoformat(), "price": "594.50"} for s in syms
        },
    )

    def _full_snapshot(root: Path) -> dict[str, tuple[int, str]]:
        return {
            str(p.relative_to(root)): (p.stat().st_size, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }

    # Default CLI invocation (NO monkeypatch on PortfolioService -> self._operation_state_store is None!)
    before = _full_snapshot(data_dir)
    rc = cli_main([
        "admin", "job", "nav-evidence",
        "--account", "lx",
        "--nav-date", "2026-12-30",
        "--source-valuation-ref", saved["valuation_ref"],
        "--json",
    ])
    assert rc == 0
    after = _full_snapshot(data_dir)
    assert after == before, f"default CLI preview mutated files under data_dir: {set(after.items()) ^ set(before.items())}"
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert out["data"]["status"] == "preview"
    assert out["data"]["write"] is False


def test_r2_5_source_valuation_ref_rejects_missing_archived_fx_even_with_explicit_override(
    tmp_path, monkeypatch
):
    """R1-5: When ALL archived FX sources lack USDCNY (only HKDCNY present), even with valid
    nav_run_ledger binding and explicit --usdcny 9, BOTH preview and write MUST fail closed."""
    data_dir = tmp_path / "data"
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(
        db_path=db_path,
        data_dir=data_dir,
        operation_db_path=op_path,
        cutover_date="2026-07-01",
        confirm=True,
    )
    storage = SqliteStorage(db_path)
    op_store = OperationStateStore(op_path)
    ev_store = NavValuationEvidenceStore(root=data_dir / "nav_valuation_evidence")

    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda k, d=None: "2026-07-01" if k == "cash_flow.effects.cutover_date" else orig_get(k, d),
    )
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(
        "src.app.cash_flow_effect_store.CashFlowEffectStore.resolve_db_path",
        classmethod(lambda cls, db_path=None: db_path or (data_dir / "cash_flow_effects.sqlite3")),
    )

    storage.upsert_holding(
        Holding(
            asset_id="SPY", asset_name="SPY",
            asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
            quantity=5.0, currency="USD", asset_class=AssetClass.US_ASSET,
        )
    )
    pf = HoldingsNavPreflightService(storage=storage).prepare_account(
        account="lx", dry_run=True, confirm=False, trigger={"mode": "seed"},
    )
    validated = pf["validated_snapshot"]
    portfolio = PortfolioManager(storage=storage, price_fetcher=None)
    ds = portfolio.build_cash_flow_dataset(
        account="lx", nav_date=date(2026, 12, 30), run_id="seed:lx",
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
    )
    unpriced_norm = portfolio.calculate_normalized_valuation(
        account="lx", fetch_prices=False, holdings=validated.to_valuation_holdings(),
        price_snapshot={}, price_warnings=[],
        holdings_provenance={
            **validated.provenance(),
            "futu_capture": {"fx": {"rates": {"HKDCNY": "0.9012"}}},
        },
    )
    saved = ev_store.save(
        ev_store.prepare(
            account="lx",
            nav_date=date(2026, 12, 30),
            source_run_id="morning-nofx:lx",
            snapshot_time="2026-12-31T00:10:00+00:00",
            holdings_digest=validated.normalized_holdings_digest,
            cash_flow_financial_fingerprint=ds.financial_fingerprint,
            cash_flow_fx_confirmation_fingerprint=ds.fx_confirmation_fingerprint,
            source_effect_store_revision=ds.effect_store_revision,
            normalized_valuation=unpriced_norm,
            preparation="daily_pending_prior_gap",
            target_period_evidence={
                "futu_fx_rates": {"HKDCNY": "0.9012"},
                "futu_capture": {"fx": {"rates": {"HKDCNY": "0.9012"}}},
                "fx_confirmation_fingerprint": ds.fx_confirmation_fingerprint,
            },
        )
    )
    op_store.record_nav_run_ledger_entry(
        run_id="morning-nofx:lx:phase1",
        account="lx",
        nav_date="2026-12-30",
        trigger_source="scheduled_morning",
        status="captured_pending_prior_gap",
        valuation_ref=saved["valuation_ref"],
    )

    svc = HistoricalNavValuationEvidenceService(
        storage=storage,
        portfolio=portfolio,
        evidence_store=ev_store,
        operation_state_store=op_store,
        price_snapshot_builder=lambda *a, **k: build_historical_price_snapshot(
            *a,
            opend_loader=lambda syms, d: {s: {"fact_date": d.isoformat(), "price": "594.50"} for s in syms},
            **k,
        ),
    )

    # Preview with --usdcny 9 MUST fail closed
    with pytest.raises(ValueError, match="missing archived USDCNY"):
        svc.prepare(
            account="lx",
            nav_date="2026-12-30",
            source_valuation_ref=saved["valuation_ref"],
            usdcny="9",
            write=False,
        )

    # Write with --usdcny 9 MUST ALSO fail closed
    with pytest.raises(ValueError, match="missing archived USDCNY"):
        svc.prepare(
            account="lx",
            nav_date="2026-12-30",
            source_valuation_ref=saved["valuation_ref"],
            usdcny="9",
            write=True,
            confirm=True,
            expected_digest="a" * 64,
        )


def test_r2_7_window_change_declaration_snapshot_conversion_match_and_conflict(
    tmp_path, monkeypatch
):
    """R1-7: Real 2026-12-29 SQLite HoldingSnapshot + window_change_declaration
    (no_position_changes=true) covering 2026-12-30 MUST convert HoldingSnapshot->Holding
    cleanly without AttributeError, passing on matching holdings and failing closed on conflict."""
    from src.snapshot_models import HoldingSnapshot

    data_dir = tmp_path / "data"
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(
        db_path=db_path,
        data_dir=data_dir,
        operation_db_path=op_path,
        cutover_date="2026-07-01",
        confirm=True,
    )
    storage = SqliteStorage(db_path)
    op_store = OperationStateStore(op_path)
    ev_store = NavValuationEvidenceStore(root=data_dir / "nav_valuation_evidence")
    he_store = HistoricalHoldingsEvidenceStore(root=data_dir / "historical_holdings_evidence")

    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda k, d=None: "2026-07-01" if k == "cash_flow.effects.cutover_date" else orig_get(k, d),
    )
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "get_start_year", lambda: 2024)
    monkeypatch.setattr(
        "src.app.cash_flow_effect_store.CashFlowEffectStore.resolve_db_path",
        classmethod(lambda cls, db_path=None: db_path or (data_dir / "cash_flow_effects.sqlite3")),
    )

    storage.upsert_holding(
        Holding(
            asset_id="SPY", asset_name="SPDR S&P 500 ETF",
            asset_type=AssetType.EXCHANGE_FUND, account="lx", broker="富途",
            quantity=5.0, currency="USD", asset_class=AssetClass.US_ASSET,
        )
    )
    pf = HoldingsNavPreflightService(storage=storage).prepare_account(
        account="lx", dry_run=True, confirm=False, trigger={"mode": "seed"},
    )
    validated = pf["validated_snapshot"]
    portfolio = PortfolioManager(storage=storage, price_fetcher=None)
    ds = portfolio.build_cash_flow_dataset(
        account="lx", nav_date=date(2026, 12, 30), run_id="seed:lx",
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
    )
    unpriced_norm = portfolio.calculate_normalized_valuation(
        account="lx", fetch_prices=False, holdings=validated.to_valuation_holdings(),
        price_snapshot={}, price_warnings=[], holdings_provenance=validated.provenance(),
    )
    saved = ev_store.save(
        ev_store.prepare(
            account="lx",
            nav_date=date(2026, 12, 30),
            source_run_id="morning-wcd:lx",
            snapshot_time="2026-12-31T00:10:00+00:00",
            holdings_digest=validated.normalized_holdings_digest,
            cash_flow_financial_fingerprint=ds.financial_fingerprint,
            cash_flow_fx_confirmation_fingerprint=ds.fx_confirmation_fingerprint,
            source_effect_store_revision=ds.effect_store_revision,
            normalized_valuation=unpriced_norm,
            preparation="daily_pending_prior_gap",
            target_period_evidence={
                "futu_fx_rates": {"USDCNY": "7.0156", "HKDCNY": "0.9012"},
                "fx_confirmation_fingerprint": ds.fx_confirmation_fingerprint,
            },
        )
    )
    op_store.record_nav_run_ledger_entry(
        run_id="morning-wcd:lx:phase1",
        account="lx",
        nav_date="2026-12-30",
        trigger_source="scheduled_morning",
        status="captured_pending_prior_gap",
        valuation_ref=saved["valuation_ref"],
    )

    # Submit window_change_declaration (no_position_changes=True) covering (2026-12-29, 2026-12-30]
    he_store.save(
        he_store.prepare(
            {
                "schema_version": "mino.historical_holdings_evidence.v1",
                "mode": "window_change_declaration",
                "account": "lx",
                "base_snapshot_date": "2026-12-29",
                "end_date": "2026-12-30",
                "covered_brokers": ["富途"],
                "no_position_changes": True,
                "position_changes": [],
                "source": "broker_statement",
                "evidence_ref": "wcd-20261230",
                "attested_by": "ops",
                "attested_at": "2026-12-31T02:00:00+00:00",
            },
            expected_account="lx",
        )
    )

    svc = HistoricalNavValuationEvidenceService(
        storage=storage,
        portfolio=portfolio,
        evidence_store=ev_store,
        operation_state_store=op_store,
        holdings_evidence_store=he_store,
        price_snapshot_builder=lambda *a, **k: build_historical_price_snapshot(
            *a,
            opend_loader=lambda syms, d: {s: {"fact_date": d.isoformat(), "price": "594.50"} for s in syms},
            **k,
        ),
    )

    # Case 1: Real 2026-12-29 SQLite HoldingSnapshot matches source artifact (SPY=5) -> PASSES!
    storage.batch_upsert_holding_snapshots(
        [
            HoldingSnapshot(
                as_of="2026-12-29",
                account="lx",
                asset_id="SPY",
                asset_name="SPDR S&P 500 ETF",
                broker="富途",
                quantity=Decimal("5"),
                currency="USD",
                price=Decimal("590.00"),
                cny_price=Decimal("4139.20"),
                market_value_cny=Decimal("20696.00"),
                dedup_key="lx:2026-12-29:富途:SPY",
                source="record_nav",
            )
        ]
    )
    prev_ok = svc.prepare(
        account="lx",
        nav_date="2026-12-30",
        source_valuation_ref=saved["valuation_ref"],
        write=False,
    )
    assert prev_ok["success"] is True
    assert prev_ok["status"] == "preview"

    # Case 2: Conflicting 2026-12-29 SQLite HoldingSnapshot (SPY=9 vs source SPY=5) -> FAIL-CLOSED!
    storage.batch_upsert_holding_snapshots(
        [
            HoldingSnapshot(
                as_of="2026-12-29",
                account="lx",
                asset_id="SPY",
                asset_name="SPDR S&P 500 ETF",
                broker="富途",
                quantity=Decimal("9"),
                currency="USD",
                price=Decimal("590.00"),
                cny_price=Decimal("4139.20"),
                market_value_cny=Decimal("37252.80"),
                dedup_key="lx:2026-12-29:富途:SPY",
                source="record_nav",
            )
        ]
    )
    with pytest.raises(ValueError, match="conflict with submitted historical holdings evidence"):
        svc.prepare(
            account="lx",
            nav_date="2026-12-30",
            source_valuation_ref=saved["valuation_ref"],
            write=False,
        )
