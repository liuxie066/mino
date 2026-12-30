"""Round-3 independent review counterexample & positive-path regression tests for #197.

Reproduces and verifies all 9 findings (01-09) and associated cross-check boundaries from
``docs/reviews/code-review-20261229-221044.md``. Every test verifies BOTH rejection
counterexamples AND compliant positive paths through real service/CLI/storage/Web boundaries.
"""
from __future__ import annotations

from datetime import date, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import plistlib
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient
import pytest

from src.app.daily_nav_job_service import DailyNavJobService
from src.app.historical_nav_evidence_builder import (
    HistoricalHoldingsEvidenceStore,
    HistoricalNavEvidenceBuilder,
)
from src.app.nav_gap_recovery_service import NavGapRecoveryService
from src.app.nav_valuation_evidence_service import NavValuationEvidenceStore
from src.app.operation_state import OperationStateStore
from src.domain.nav.holdings_evidence import (
    HoldingsEvidenceError,
    reconstruct_holdings_from_evidence,
)
from src.domain.nav.quote_evidence import (
    RawSourceEvidence,
    evaluate_quote_consensus,
)
from src.feishu.repositories.nav_history_repository import NavHistoryRepository
from src.maintenance.schedule_manager import (
    CommandOutput,
    LINUX_NAV_SERVICE_UNIT,
    LINUX_NAV_TIMER_UNIT,
    MACOS_NAV_MORNING_LABEL,
    LaunchdBackend,
    MockSchedulerBackend,
    ScheduleManager,
    SystemdSystemReadOnlyBackend,
    SystemdUserBackend,
    render_linux_user_nav_daily_units,
    render_macos_nav_morning_plist,
)
from src.models import AssetClass, AssetType, Holding
from src.pricing.historical.eastmoney_fund import EastmoneyHistoricalFundProvider
from src.pricing.historical.resolver import HistoricalQuoteResolver
from src.service.application import PortfolioService
from src.service.http import create_app
from src.web.repository import WebRepository
from tests.test_nav_remediation_round2_counterexamples import (
    _FakeAgentSupplement,
    _add_confirmed_cf,
    _bj_utc,
    _make_web_settings,
    _save_holdings_ev,
    _seed_nav_day,
    _setup_env,
)
from tests.test_web_login_ui import _PeerASGI


BJ = timezone(timedelta(hours=8))


# ==============================================================================
# R3 Finding 01: Multi-segment downstream truncation across EVERY gap & non-final row
# ==============================================================================

def test_r3_f01_multi_segment_downstream_truncates_at_every_gap_and_non_final(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Case A: D0 (03-18 initial), D1 (03-19 MISSING, recoverable, nav=1.10), D2 (03-20 final + deposit 550),
    #         D3 (03-23 MISSING, NO evidence yet), D4 (03-24 final).
    # Recovering D1 MUST update D2 ONLY and leave D4 UNTOUCHED until D3 is resolved!
    env = _setup_env(
        tmp_path / "case_a",
        monkeypatch,
        ["acct_seg"],
        extra_config={"cash_flow": {"effects": {"cutover_date": "2026-04-01"}}},
    )
    h_1000 = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_seg", broker="平安", quantity=1000.0, currency="CNY")
    h_1650 = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_seg", broker="平安", quantity=1650.0, currency="CNY")
    h_1800 = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_seg", broker="平安", quantity=1800.0, currency="CNY")

    _seed_nav_day(env, account="acct_seg", nav_date=date(2026, 3, 18), holdings=[h_1000], prices={})
    _add_confirmed_cf(env, account="acct_seg", flow_date=date(2026, 3, 20), amount=Decimal("550"))
    d2_before = _seed_nav_day(env, account="acct_seg", nav_date=date(2026, 3, 20), holdings=[h_1650], prices={}, finality_status="final")
    d4_before = _seed_nav_day(env, account="acct_seg", nav_date=date(2026, 3, 24), holdings=[h_1800], prices={}, finality_status="final")

    h_store = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_seg",
        "as_of": "2026-03-19",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "currency": "CNY", "quantity": "1100"}],
        "source": "stmt",
        "evidence_ref": "ev-d1-seg",
        "attested_at": "2026-03-25T08:00:00+08:00",
    })

    builder = HistoricalNavEvidenceBuilder(
        storage=env["storage"],
        portfolio=env["portfolio"],
        quote_resolver=HistoricalQuoteResolver(),
        holdings_evidence_store=h_store,
        operation_state_store=env["op_store"],
    )
    rec_svc = NavGapRecoveryService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        evidence_builder=builder,
        calendar=env["calendar"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 25, 8, 30),
        run_date_factory=lambda: date(2026, 3, 25),
    )

    # Preview MUST already show downstream truncated at D2 (NOT D4)!
    r_dry = rec_svc.recover_single_gap(
        account="acct_seg",
        gap_date=date(2026, 3, 19),
        run_id="seg-dry-d1",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
        dry_run=True,
        confirm=False,
    )
    assert r_dry["success"] is True
    assert r_dry["downstream_dates"] == ["2026-03-20"]
    assert r_dry["downstream_deferred_by_later_gap"] is True

    # Real write for D1 updates D2 ONLY; D4 remains 100% untouched!
    r_d1 = rec_svc.recover_single_gap(
        account="acct_seg",
        gap_date=date(2026, 3, 19),
        run_id="seg-write-d1",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert r_d1["success"] is True
    assert r_d1["downstream_dates"] == ["2026-03-20"]
    assert r_d1["downstream_deferred_by_later_gap"] is True

    d2_mid = env["storage"].get_nav_on_date("acct_seg", date(2026, 3, 20))
    d4_mid = env["storage"].get_nav_on_date("acct_seg", date(2026, 3, 24))
    assert d2_mid.shares != d2_before.shares  # D2 recalculated using D1 nav=1.10 -> 1500.00 shares!
    assert Decimal(str(d2_mid.shares)) == Decimal("1500.00")
    assert d4_mid.shares == d4_before.shares  # D4 NOT prematurely rewritten across missing D3!
    assert d4_mid.nav == d4_before.nav

    # Positive: Once D3 evidence is provided & recovered, D4 IS cleanly updated from complete chain!
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_seg",
        "as_of": "2026-03-23",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "currency": "CNY", "quantity": "1725"}],
        "source": "stmt",
        "evidence_ref": "ev-d3-seg",
        "attested_at": "2026-03-25T08:05:00+08:00",
    })
    r_d3 = rec_svc.recover_single_gap(
        account="acct_seg",
        gap_date=date(2026, 3, 23),
        run_id="seg-write-d3",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert r_d3["success"] is True
    assert r_d3["downstream_dates"] == ["2026-03-24"]
    assert r_d3["downstream_deferred_by_later_gap"] is False
    d4_after = env["storage"].get_nav_on_date("acct_seg", date(2026, 3, 24))
    assert Decimal(str(d4_after.shares)) == Decimal("1500.00")

    # Case B: Intermediate D3 exists in DB as a non-final/incomplete row -> recovering D1 MUST stop BEFORE D3!
    env_b = _setup_env(
        tmp_path / "case_b",
        monkeypatch,
        ["acct_nf"],
        extra_config={"cash_flow": {"effects": {"cutover_date": "2026-04-01"}}},
    )
    hb_1000 = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_nf", broker="平安", quantity=1000.0, currency="CNY")
    hb_1200 = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_nf", broker="平安", quantity=1200.0, currency="CNY")
    _seed_nav_day(env_b, account="acct_nf", nav_date=date(2026, 3, 18), holdings=[hb_1000], prices={})
    _seed_nav_day(env_b, account="acct_nf", nav_date=date(2026, 3, 20), holdings=[hb_1200], prices={}, finality_status="final")
    d3_nf = _seed_nav_day(env_b, account="acct_nf", nav_date=date(2026, 3, 23), holdings=[hb_1200], prices={}, finality_status="final")
    d4_nf_before = _seed_nav_day(env_b, account="acct_nf", nav_date=date(2026, 3, 24), holdings=[hb_1200], prices={}, finality_status="final")
    # Mark D3 as incomplete/non_final snapshot in SQLite
    with env_b["storage"]._conn_manager.write_transaction() as conn:
        bad_det = {**dict(d3_nf.details or {}), "snapshot_status": "prepared", "snapshot_persisted": False}
        conn.execute("UPDATE nav_history SET details_json = ? WHERE record_id = ?", (json.dumps(bad_det), d3_nf.record_id))

    h_store_b = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store_b, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_nf",
        "as_of": "2026-03-19",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "currency": "CNY", "quantity": "1100"}],
        "source": "stmt",
        "evidence_ref": "ev-d1-nf",
        "attested_at": "2026-03-25T08:00:00+08:00",
    })
    rec_b = NavGapRecoveryService(
        storage=env_b["storage"],
        portfolio=env_b["portfolio"],
        operation_state_store=env_b["op_store"],
        evidence_builder=HistoricalNavEvidenceBuilder(
            storage=env_b["storage"],
            portfolio=env_b["portfolio"],
            quote_resolver=HistoricalQuoteResolver(),
            holdings_evidence_store=h_store_b,
            operation_state_store=env_b["op_store"],
        ),
        calendar=env_b["calendar"],
    )
    r_b = rec_b.recover_single_gap(
        account="acct_nf",
        gap_date=date(2026, 3, 19),
        run_id="nf-d1",
        calendar=env_b["calendar"],
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert r_b["success"] is True
    assert r_b["downstream_dates"] == ["2026-03-20"]
    assert r_b["downstream_deferred_by_later_gap"] is True
    d4_nf_after = env_b["storage"].get_nav_on_date("acct_nf", date(2026, 3, 24))
    assert d4_nf_after.shares == d4_nf_before.shares
    assert d4_nf_after.nav == d4_nf_before.nav


# ==============================================================================
# R3 Finding 02: Same-broker multi-asset/multi-currency balance proof never wipes unproven assets
# ==============================================================================

def test_r3_f02_same_broker_multi_asset_balance_snapshot_refuses_silent_wipe():
    base_holdings = [
        Holding(asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK, account="acct_mb", broker="华泰", quantity=10.0, currency="CNY"),
        Holding(asset_id="CNY-CASH", asset_name="华泰现金", asset_type=AssetType.CASH, account="acct_mb", broker="华泰", quantity=1000.0, currency="CNY"),
        Holding(asset_id="CNY-MMF", asset_name="华泰货基", asset_type=AssetType.MMF, account="acct_mb", broker="华泰", quantity=500.0, currency="CNY"),
        Holding(asset_id="USD-CASH", asset_name="华泰美元", asset_type=AssetType.CASH, account="acct_mb", broker="华泰", quantity=200.0, currency="USD"),
    ]
    base_ev = {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "window_change_declaration",
        "account": "acct_mb",
        "base_snapshot_date": "2026-03-19",
        "end_date": "2026-03-20",
        "covered_brokers": ["华泰"],
        "no_position_changes": False,
        "events": [{
            "effective_date": "2026-03-20",
            "broker": "华泰",
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "currency": "CNY",
            "quantity_delta": "1",
            "source": "broker_stmt",
            "evidence_ref": "ht-buy-1",
            "funding_settlement": {"funding_kind": "covered_by_dated_balance_snapshot"},
        }],
        "source": "broker_stmt",
        "evidence_ref": "ev-mb",
        "attested_at": "2026-03-21T08:00:00+08:00",
    }

    # Counterexample A: Only CNY-CASH submitted -> omits CNY-MMF & USD-CASH of SAME broker -> MUST REJECT!
    partial_only_cash = {
        **base_ev,
        "dated_balance_snapshots": {
            "2026-03-20": [{
                "broker": "华泰", "asset_id": "CNY-CASH", "asset_name": "华泰现金",
                "asset_type": "cash", "currency": "CNY", "quantity": "900",
            }]
        },
    }
    with pytest.raises(HoldingsEvidenceError) as exc_partial:
        reconstruct_holdings_from_evidence(
            partial_only_cash,
            account="acct_mb",
            target_date=date(2026, 3, 20),
            required_brokers={"华泰"},
            base_snapshot_holdings=base_holdings,
        )
    assert exc_partial.value.code == "incomplete_dated_balance_snapshot_assets"
    assert "CNY-MMF" in str(exc_partial.value) or "USD-CASH" in str(exc_partial.value)

    # Counterexample B: Asset currency/type mismatch on existing balance key -> MUST REJECT!
    bad_ccy = {
        **base_ev,
        "dated_balance_snapshots": {
            "2026-03-20": [
                {"broker": "华泰", "asset_id": "CNY-CASH", "asset_name": "华泰现金", "asset_type": "cash", "currency": "USD", "quantity": "900"},
                {"broker": "华泰", "asset_id": "CNY-MMF", "asset_name": "华泰货基", "asset_type": "mmf", "currency": "CNY", "quantity": "500"},
                {"broker": "华泰", "asset_id": "USD-CASH", "asset_name": "华泰美元", "asset_type": "cash", "currency": "USD", "quantity": "200"},
            ]
        },
    }
    with pytest.raises(HoldingsEvidenceError) as exc_ccy:
        reconstruct_holdings_from_evidence(
            bad_ccy,
            account="acct_mb",
            target_date=date(2026, 3, 20),
            required_brokers={"华泰"},
            base_snapshot_holdings=base_holdings,
        )
    assert exc_ccy.value.code == "dated_balance_snapshot_asset_mismatch"

    # Positive: All balance items of broker 华泰 attested (incl. explicit 0 for redeemed MMF) -> ACCEPTED!
    full_attested = {
        **base_ev,
        "dated_balance_snapshots": {
            "2026-03-20": [
                {"broker": "华泰", "asset_id": "CNY-CASH", "asset_name": "华泰现金", "asset_type": "cash", "currency": "CNY", "quantity": "1400"},
                {"broker": "华泰", "asset_id": "CNY-MMF", "asset_name": "华泰货基", "asset_type": "mmf", "currency": "CNY", "quantity": "0"},
                {"broker": "华泰", "asset_id": "USD-CASH", "asset_name": "华泰美元", "asset_type": "cash", "currency": "USD", "quantity": "200"},
            ]
        },
    }
    rec = reconstruct_holdings_from_evidence(
        full_attested,
        account="acct_mb",
        target_date=date(2026, 3, 20),
        required_brokers={"华泰"},
        base_snapshot_holdings=base_holdings,
    )
    by_key = {(h.broker, h.asset_id): Decimal(str(h.quantity)) for h in rec.holdings}
    assert by_key[("华泰", "600519")] == Decimal("11")
    assert by_key[("华泰", "CNY-CASH")] == Decimal("1400")
    assert ("华泰", "CNY-MMF") not in by_key
    assert by_key[("华泰", "USD-CASH")] == Decimal("200")


# ==============================================================================
# R3 Finding 03: Strict separation of OTC fund NAV vs same-code exchange securities & cross-exchange
# ==============================================================================

def test_r3_f03_otc_fund_rejects_same_code_exchange_security_and_cross_exchange():
    # Counterexample A: OTC_FUND 000001 (Huaxia Growth) MUST REJECT SZSE official stock close SZ.000001 (Ping An Bank)!
    h_fund = Holding(
        asset_id="000001", asset_name="华夏成长混合", asset_type=AssetType.OTC_FUND,
        account="acct_cf", broker="支付宝", quantity=1000.0, currency="CNY",
    )
    sz_stock_raw = json.dumps({
        "exchange": "SZSE", "symbol": "SZ.000001", "market": "CN", "trade_date": "2026-03-20",
        "close": "11.50", "currency": "CNY", "adjustment_basis": "unadjusted",
    })
    resolver_bad = HistoricalQuoteResolver(
        fund_provider=EastmoneyHistoricalFundProvider(loader=lambda _c, _d: {}),  # Eastmoney missing
        agent_supplement_service=_FakeAgentSupplement({
            ("000001", "CN", "2026-03-20"): [
                RawSourceEvidence(
                    source_url="https://www.szse.cn/api/report/000001",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="exchange_official_json",
                    raw_payload=sz_stock_raw,
                    claimed_official=True,
                )
            ]
        }),
    )
    res_bad = resolver_bad.resolve(
        [h_fund],
        nav_date=date(2026, 3, 20),
        valuation_as_of=_bj_utc(2026, 3, 21, 8, 30).isoformat(),
    )
    assert res_bad.success is False
    assert "000001" not in res_bad.prices

    # Counterexample B: A_STOCK 000001 (SZSE) MUST REJECT SSE row SH.000001 (Shanghai Composite)!
    h_stock = Holding(
        asset_id="000001", asset_name="平安银行", asset_type=AssetType.A_STOCK,
        account="acct_cf", broker="平安", quantity=100.0, currency="CNY",
    )
    sh_index_raw = json.dumps({
        "exchange": "SSE", "symbol": "SH.000001", "market": "CN", "trade_date": "2026-03-20",
        "close": "3400.00", "currency": "CNY", "adjustment_basis": "unadjusted",
    })
    resolver_xex = HistoricalQuoteResolver(
        agent_supplement_service=_FakeAgentSupplement({
            ("000001", "CN", "2026-03-20"): [
                RawSourceEvidence(
                    source_url="https://www.sse.com.cn/market/daily_close",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="exchange_official_json",
                    raw_payload=sh_index_raw,
                    claimed_official=True,
                )
            ]
        }),
    )
    res_xex = resolver_xex.resolve(
        [h_stock],
        nav_date=date(2026, 3, 20),
        valuation_as_of=_bj_utc(2026, 3, 21, 8, 30).isoformat(),
    )
    assert res_xex.success is False
    assert "000001" not in res_xex.prices

    # Positive A: OTC_FUND 000001 with Eastmoney + verified independent fund publisher (fund_nav_json, unit_nav) -> ACCEPTED!
    wind_fund_raw = json.dumps({
        "instrument_type": "otc_fund", "symbol": "000001", "market": "CN", "trade_date": "2026-03-20",
        "unit_nav": "1.2345", "currency": "CNY", "adjustment_basis": "unadjusted",
        "origin_vendor": "wind",
    })
    resolver_fund_ok = HistoricalQuoteResolver(
        fund_provider=EastmoneyHistoricalFundProvider(loader=lambda _c, d: {"fact_date": d.isoformat(), "price": "1.2345"}),
        agent_supplement_service=_FakeAgentSupplement({
            ("000001", "CN", "2026-03-20"): [
                RawSourceEvidence(
                    source_url="https://api.wind.com.cn/fund/nav/000001",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="fund_nav_json",
                    raw_payload=wind_fund_raw,
                )
            ]
        }),
    )
    res_fund_ok = resolver_fund_ok.resolve(
        [h_fund],
        nav_date=date(2026, 3, 20),
        valuation_as_of=_bj_utc(2026, 3, 21, 8, 30).isoformat(),
    )
    assert res_fund_ok.success is True
    assert Decimal(str(res_fund_ok.prices["000001"]["price"])) == Decimal("1.2345")

    # Positive B: A_STOCK 000001 with matching SZSE official row -> ACCEPTED!
    resolver_stock_ok = HistoricalQuoteResolver(
        agent_supplement_service=_FakeAgentSupplement({
            ("000001", "CN", "2026-03-20"): [
                RawSourceEvidence(
                    source_url="https://www.szse.cn/api/report/000001",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="exchange_official_json",
                    raw_payload=sz_stock_raw,
                    claimed_official=True,
                )
            ]
        }),
    )
    res_stock_ok = resolver_stock_ok.resolve(
        [h_stock],
        nav_date=date(2026, 3, 20),
        valuation_as_of=_bj_utc(2026, 3, 21, 8, 30).isoformat(),
    )
    assert res_stock_ok.success is True
    assert Decimal(str(res_stock_ok.prices["000001"]["price"])) == Decimal("11.50")


# ==============================================================================
# R3 Finding 04: Real Phase 1 preflight archive reconciles IDENTICAL holdings & rejects real diff
# ==============================================================================

def test_r3_f04_real_phase1_archive_reconciles_identical_holdings_and_rejects_diff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    h_cash = Holding(
        asset_id="CNY-CASH", asset_name="平安人民币现金", asset_type=AssetType.CASH,
        account="acct_p4", broker="平安", quantity=1000.0, currency="CNY", asset_class=AssetClass.CASH,
    )
    env = _setup_env(tmp_path, monkeypatch, ["acct_p4"])
    _seed_nav_day(env, account="acct_p4", nav_date=date(2026, 3, 19), holdings=[h_cash], prices={})

    # Real Phase 1 archives 2026-03-23 while 2026-03-20 is missing!
    job_svc = DailyNavJobService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        calendar=env["calendar"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 24, 8, 25),
    )
    p1_res = job_svc.run(
        accounts=["acct_p4"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
    )
    assert p1_res["items"][0]["status"] == "blocked_by_prior_gap"
    val_ref = p1_res["items"][0]["valuation_ref"]
    assert val_ref

    # Seed 2026-03-20 so 2026-03-23 has valid prior NAV
    _seed_nav_day(env, account="acct_p4", nav_date=date(2026, 3, 20), holdings=[h_cash], prices={}, finality_status="final")

    # Positive: Submit IDENTICAL business holdings (1000 CNY cash, even with different asset_name!) -> MUST REUSE archive!
    h_store = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_p4",
        "as_of": "2026-03-23",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金(别名)", "asset_type": "cash", "currency": "CNY", "quantity": "1000.00"}],
        "source": "stmt",
        "evidence_ref": "same-business-holdings",
        "attested_at": "2026-03-24T09:00:00+08:00",
    })
    builder = HistoricalNavEvidenceBuilder(
        storage=env["storage"],
        portfolio=env["portfolio"],
        quote_resolver=HistoricalQuoteResolver(),
        holdings_evidence_store=h_store,
        valuation_evidence_store=NavValuationEvidenceStore(),
        operation_state_store=env["op_store"],
    )
    built_same = builder.build(
        account="acct_p4",
        nav_date=date(2026, 3, 23),
        run_id="r3-f04-same",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 9, 30),
    )
    assert built_same.success is True, f"Expected archive reuse, got {built_same.error_code}: {built_same.error_message}"
    assert built_same.status == "reused_archived_evidence"
    assert built_same.reused_valuation_ref == val_ref

    # Counterexample: Submitting genuinely DIFFERENT quantity (1500 CNY) -> MUST BLOCK with holdings_evidence_conflict!
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_p4",
        "as_of": "2026-03-23",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "currency": "CNY", "quantity": "1500"}],
        "source": "stmt",
        "evidence_ref": "diff-business-holdings",
        "attested_at": "2026-03-24T09:05:00+08:00",
    })
    built_diff = builder.build(
        account="acct_p4",
        nav_date=date(2026, 3, 23),
        run_id="r3-f04-diff",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 9, 35),
    )
    assert built_diff.success is False
    assert built_diff.error_code == "holdings_evidence_conflict"


# ==============================================================================
# R3 Finding 05: Resuming open intent when today (D2) is blank settles D2 strictly ONCE
# ==============================================================================

def test_r3_f05_scheduled_morning_intent_resume_with_blank_today_settles_today_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    h_cash = Holding(
        asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH,
        account="acct_once", broker="平安", quantity=1000.0, currency="CNY", asset_class=AssetClass.CASH,
    )
    env = _setup_env(tmp_path, monkeypatch, ["acct_once"])
    # D0 = 03-19 (initial); D1 = 03-20 (committed target in open 'applying' intent); D2 = 03-23 (BLANK today!)
    _seed_nav_day(env, account="acct_once", nav_date=date(2026, 3, 19), holdings=[h_cash], prices={})

    h_store = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "window_change_declaration",
        "account": "acct_once",
        "base_snapshot_date": "2026-03-19",
        "end_date": "2026-03-23",
        "covered_brokers": ["平安"],
        "no_position_changes": True,
        "events": [],
        "source": "stmt",
        "evidence_ref": "ev-once",
        "attested_at": "2026-03-24T08:00:00+08:00",
    })
    builder = HistoricalNavEvidenceBuilder(
        storage=env["storage"],
        portfolio=env["portfolio"],
        quote_resolver=HistoricalQuoteResolver(),
        holdings_evidence_store=h_store,
        operation_state_store=env["op_store"],
    )
    rec_svc = NavGapRecoveryService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        evidence_builder=builder,
        calendar=env["calendar"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 24, 8, 25),
        run_date_factory=lambda: date(2026, 3, 24),
    )

    # Create a real interrupted open intent on D1 (2026-03-20) where D1 target committed & crashed before intent closed!
    monkeypatch.setattr(env["storage"], "supports_atomic_nav_snapshot", False, raising=False)
    r_crash = rec_svc.recover_single_gap(
        account="acct_once",
        gap_date=date(2026, 3, 20),
        run_id="crash-d1",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 8, 20),
        dry_run=False,
        confirm=True,
        after_target_hook=lambda _w: (_ for _ in ()).throw(RuntimeError("crash_after_d1")),
    )
    assert r_crash["success"] is False
    assert len(env["op_store"].list_open_nav_recovery_intents("acct_once")) == 1
    monkeypatch.undo()

    # Track exact writes to D2 (2026-03-23)
    d2_writes: list[str] = []
    orig_atomic = env["storage"].persist_nav_and_snapshot_atomic
    orig_atomic_ds = env["storage"].persist_nav_snapshot_and_downstream_atomic

    def _spy_atomic(*args, **kwargs):
        nav_rec = kwargs.get("nav_record")
        if nav_rec is not None and nav_rec.date == date(2026, 3, 23):
            d2_writes.append("persist_nav_and_snapshot_atomic")
        return orig_atomic(*args, **kwargs)

    def _spy_atomic_ds(*args, **kwargs):
        nav_rec = kwargs.get("nav_record")
        if nav_rec is not None and nav_rec.date == date(2026, 3, 23):
            d2_writes.append("persist_nav_snapshot_and_downstream_atomic")
        return orig_atomic_ds(*args, **kwargs)

    monkeypatch.setattr(env["storage"], "persist_nav_and_snapshot_atomic", _spy_atomic)
    monkeypatch.setattr(env["storage"], "persist_nav_snapshot_and_downstream_atomic", _spy_atomic_ds)

    job_svc = DailyNavJobService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        calendar=env["calendar"],
        gap_recovery_service=rec_svc,
        now_utc_factory=lambda: _bj_utc(2026, 3, 24, 8, 25),
    )

    # Case B (unauthorized): MUST NOT resume D1 intent and MUST block D2 with 0 D2 writes!
    res_unauth = job_svc.run(
        accounts=["acct_once"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
    )
    assert res_unauth["items"][0]["status"] == "blocked_by_prior_gap"
    assert d2_writes == []
    assert len(env["op_store"].list_open_nav_recovery_intents("acct_once")) == 1

    # Case A (authorized): Phase 2 resumes D1 intent WITHOUT preempting D2, then settles D2 EXACTLY ONCE!
    env["op_store"].set_account_recovery_policy("acct_once", enabled=True, actor="user")
    res_auth = job_svc.run(
        accounts=["acct_once"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
    )
    assert res_auth["success"] is True, res_auth
    assert res_auth["items"][0]["status"] == "written"
    assert env["op_store"].list_open_nav_recovery_intents("acct_once") == []
    assert len(d2_writes) == 1, f"Expected D2 written strictly ONCE, got {d2_writes}"
    assert env["storage"].get_nav_on_date("acct_once", date(2026, 3, 23)) is not None


# ==============================================================================
# R3 Finding 06: Preview forged future clock MUST NOT trigger outbound Agent before real close
# ==============================================================================

def test_r3_f06_preview_forged_future_clock_blocks_outbound_agent_before_real_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    h_us = Holding(
        asset_id="AAPL", asset_name="Apple", asset_type=AssetType.US_STOCK,
        account="acct_us_prev", broker="富途", quantity=10.0, currency="USD",
    )
    env = _setup_env(tmp_path, monkeypatch, ["acct_us_prev"])
    _seed_nav_day(
        env,
        account="acct_us_prev",
        nav_date=date(2026, 3, 20),
        holdings=[h_us],
        prices={"AAPL": {"price": 200.0, "cny_price": 1440.0, "currency": "USD", "exchange_rate": 7.2, "source": "seed"}},
        fx_rates={"USDCNY": "7.2"},
    )
    h_store = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_us_prev",
        "as_of": "2026-03-23",
        "covered_brokers": ["富途"],
        "holdings": [{"broker": "富途", "asset_id": "AAPL", "asset_name": "Apple", "asset_type": "us_stock", "currency": "USD", "quantity": "10"}],
        "source": "stmt",
        "evidence_ref": "ev-us-prev",
        "attested_at": "2026-03-23T20:00:00+08:00",
    })

    outbound_calls: list[Any] = []

    class _SpyAgentSupplement:
        def supplement(self, items):
            outbound_calls.append(list(items))
            raw_official = json.dumps({
                "exchange": "NASDAQ", "symbol": "AAPL", "market": "US", "trade_date": "2026-03-23",
                "close": "205.00", "currency": "USD", "adjustment_basis": "unadjusted",
            })
            return SimpleNamespace(
                status="ok",
                candidates_by_key={
                    ("AAPL", "US", "2026-03-23"): [
                        RawSourceEvidence(
                            source_url="https://www.nasdaq.com/api/quote/AAPL",
                            fetched_at="2026-03-24T08:00:00Z",
                            format_kind="exchange_official_json",
                            raw_payload=raw_official,
                            claimed_official=True,
                        )
                    ]
                },
                guidance=None,
                reason=None,
            )

    # Real server clock: Mon 2026-03-23 20:00 BJ (US market is OPEN!)
    server_clock = {"now": _bj_utc(2026, 3, 23, 20, 0)}
    service = PortfolioService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        now_utc_factory=lambda: server_clock["now"],
        run_date_factory=lambda: server_clock["now"].astimezone(BJ).date(),
    )
    orig_rec_factory = service.nav_gap_recovery_service

    def _patched_rec_factory(**kw):
        rec = orig_rec_factory(**kw)
        rec.evidence_builder.quote_resolver = HistoricalQuoteResolver(
            agent_supplement_service=_SpyAgentSupplement(),
        )
        return rec

    monkeypatch.setattr(service, "nav_gap_recovery_service", _patched_rec_factory)
    client = TestClient(_PeerASGI(create_app(service=service), port=8765))

    # Counterexample: dry_run=True with forged future now_utc/run_date -> ZERO outbound Agent calls!
    r_forged = client.post("/api/v1/nav/recover", json={
        "account": "acct_us_prev",
        "dry_run": True,
        "run_date": "2026-03-24",
        "now_utc": _bj_utc(2026, 3, 24, 8, 30).isoformat(),
    })
    assert r_forged.status_code == 200
    assert outbound_calls == [], f"Outbound Agent was triggered before REAL market close: {outbound_calls}"

    # Positive: Once REAL server clock passes US close (Tue 2026-03-24 08:30 BJ), preview CAN call Agent!
    server_clock["now"] = _bj_utc(2026, 3, 24, 8, 30)
    r_closed = client.post("/api/v1/nav/recover", json={
        "account": "acct_us_prev",
        "dry_run": True,
    })
    assert r_closed.status_code == 200
    assert len(outbound_calls) == 1


# ==============================================================================
# R3 Finding 07: Unverified repost domains with self-claimed origin_vendor MUST NOT vote
# ==============================================================================

def test_r3_f07_quote_consensus_rejects_unverified_host_self_claimed_vendors():
    target_date = date(2026, 12, 28)

    # Counterexample A: Two arbitrary repost domains changing only origin_vendor in JSON body -> 0 votes!
    repost_a = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
        "origin_vendor": "wind",
    })
    repost_b = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
        "origin_vendor": "factset",
    })
    res_repost = evaluate_quote_consensus(
        [
            RawSourceEvidence(source_url="https://repost-alpha.example.com/q", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=repost_a),
            RawSourceEvidence(source_url="https://repost-beta.example.org/q", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=repost_b),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_repost.status == "invalid_candidates"
    assert len(res_repost.accepted_votes) == 0
    assert all(r["reason"] == "unverified_source_host_lead_only" for r in res_repost.rejected_candidates)

    # Counterexample B: Two verified domains belonging to the SAME canonical publisher family (eastmoney + tiantianfund) -> 1 vote!
    em_a = json.dumps({
        "symbol": "600519", "market": "CN", "trade_date": "2026-12-28",
        "close": "1500.00", "currency": "CNY", "adjustment_basis": "unadjusted",
        "origin_vendor": "eastmoney",
    })
    em_b = json.dumps({
        "symbol": "600519", "market": "CN", "trade_date": "2026-12-28",
        "close": "1500.00", "currency": "CNY", "adjustment_basis": "unadjusted",
        "origin_vendor": "tiantianfund",
        "note": "mirror",
    })
    res_same_fam = evaluate_quote_consensus(
        [
            RawSourceEvidence(source_url="https://push2.eastmoney.com/api/600519", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=em_a),
            RawSourceEvidence(source_url="https://fund.tiantianfund.com/api/600519", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=em_b),
        ],
        target_symbol="600519",
        target_market="CN",
        target_date=target_date,
        expected_currency="CNY",
    )
    assert res_same_fam.status == "insufficient_independent_sources"
    assert len(res_same_fam.accepted_votes) == 1

    # Counterexample C: Verified publisher host WITHOUT row-level origin_vendor -> unverifiable_origin_attribution!
    no_row_origin = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
    })
    res_no_row_origin = evaluate_quote_consensus(
        [
            RawSourceEvidence(source_url="https://api.wind.com.cn/v1/close/AAPL", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=no_row_origin),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_no_row_origin.status == "invalid_candidates"
    assert res_no_row_origin.rejected_candidates[0]["reason"] == "unverifiable_origin_attribution"

    # Positive: Two DISTINCT verified HTTPS publisher domains (wind.com.cn + factset.com) agreeing -> ACCEPTED!
    res_ok = evaluate_quote_consensus(
        [
            RawSourceEvidence(source_url="https://api.wind.com.cn/v1/close/AAPL", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=repost_a),
            RawSourceEvidence(source_url="https://data.factset.com/v1/close/AAPL", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=repost_b),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_ok.status == "accepted"
    assert res_ok.accepted_price == Decimal("200.00")
    assert len(res_ok.accepted_votes) == 2


# ==============================================================================
# R3 Finding 08: Exact env/path matching, system-wide unknown/mismatch, & unreadable config blocks enable
# ==============================================================================

def test_r3_f08_scheduler_exact_path_matching_system_unknown_and_unreadable_config(
    tmp_path: Path,
):
    app_dir = tmp_path / "app"
    cfg_file = tmp_path / "config.yaml"
    data_dir = tmp_path / "data"
    data_dir_old = tmp_path / "data-old"  # SAME PREFIX as data_dir!
    sd_dir = tmp_path / "sd"
    sd_dir.mkdir()

    # Counterexample A: systemd --user unit has MINO_DATA_DIR=/.../data-old while expected is /.../data -> MUST BE registered_broken!
    units_old = render_linux_user_nav_daily_units(
        app_dir=app_dir, config_file=cfg_file, data_dir=data_dir_old, reports_dir=tmp_path / "rep",
    )
    (sd_dir / LINUX_NAV_SERVICE_UNIT).write_text(units_old[LINUX_NAV_SERVICE_UNIT], encoding="utf-8")
    (sd_dir / LINUX_NAV_TIMER_UNIT).write_text(units_old[LINUX_NAV_TIMER_UNIT], encoding="utf-8")

    def _active_sys(argv):
        if "is-enabled" in argv:
            return CommandOutput(0, stdout="enabled\n")
        if "is-active" in argv:
            return CommandOutput(0, stdout="active\n")
        return CommandOutput(0)

    be_user = SystemdUserBackend(
        systemd_dir=sd_dir,
        command_runner=_active_sys,
        host="linux",
        expected_app_dir=app_dir,
        expected_config_file=cfg_file,
        expected_data_dir=data_dir,
    )
    p_prefix = be_user.probe()
    assert p_prefix.state == "registered_broken"
    assert p_prefix.enabled is False
    assert "MINO_DATA_DIR" in (p_prefix.error or "")

    # Positive A: Exact matching data_dir -> enabled_healthy!
    units_exact = render_linux_user_nav_daily_units(
        app_dir=app_dir, config_file=cfg_file, data_dir=data_dir, reports_dir=tmp_path / "rep",
    )
    (sd_dir / LINUX_NAV_SERVICE_UNIT).write_text(units_exact[LINUX_NAV_SERVICE_UNIT], encoding="utf-8")
    (sd_dir / LINUX_NAV_TIMER_UNIT).write_text(units_exact[LINUX_NAV_TIMER_UNIT], encoding="utf-8")
    p_exact = be_user.probe()
    assert p_exact.state == "enabled_healthy"
    assert p_exact.enabled is True

    # Counterexample B: SystemdSystemReadOnlyBackend when companion service points to another instance OR is missing/unverifiable!
    sys_dir = tmp_path / "etc_sd"
    sys_dir.mkdir()
    (sys_dir / LINUX_NAV_TIMER_UNIT).write_text(units_old[LINUX_NAV_TIMER_UNIT], encoding="utf-8")
    # Missing companion service -> cannot verify ownership -> state="unknown", enabled=False!
    be_sys_unknown = SystemdSystemReadOnlyBackend(
        systemd_dir=sys_dir,
        command_runner=_active_sys,
        host="linux",
        expected_app_dir=app_dir,
        expected_config_file=cfg_file,
        expected_data_dir=data_dir,
    )
    p_sys_unk = be_sys_unknown.probe()
    assert p_sys_unk.state == "unknown"
    assert p_sys_unk.enabled is False

    # Companion service present but pointing to data-old -> registered_broken!
    (sys_dir / LINUX_NAV_SERVICE_UNIT).write_text(units_old[LINUX_NAV_SERVICE_UNIT], encoding="utf-8")
    p_sys_wrong = be_sys_unknown.probe()
    assert p_sys_wrong.state == "registered_broken"
    assert p_sys_wrong.enabled is False

    # Positive B: SystemdSystemReadOnlyBackend matching exact app/config/data -> enabled_healthy!
    (sys_dir / LINUX_NAV_SERVICE_UNIT).write_text(units_exact[LINUX_NAV_SERVICE_UNIT], encoding="utf-8")
    p_sys_ok = be_sys_unknown.probe()
    assert p_sys_ok.state == "enabled_healthy"
    assert p_sys_ok.enabled is True

    # Counterexample C: Unreadable/invalid/missing config.yaml MUST block automatic enable (enable_calls == 0)!
    bad_cfg = tmp_path / "bad_config.yaml"
    bad_cfg.write_text(":::not_valid_yaml:::\n\t[", encoding="utf-8")
    mock_be = MockSchedulerBackend(state="unconfigured")
    mgr = ScheduleManager(backend=mock_be, operation_state_store=OperationStateStore(tmp_path / "op8.sqlite3"))
    res_unreadable = mgr.ensure_daily_nav_schedule_on_first_account(
        account_id="acct_badcfg",
        nav_enabled=True,
        is_first_nav_eligible_account=True,
        config_file=bad_cfg,
    )
    assert res_unreadable["action"] == "config_unreadable"
    assert mock_be.enable_calls == 0

    res_missing_cfg = mgr.ensure_daily_nav_schedule_on_first_account(
        account_id="acct_nocfg",
        nav_enabled=True,
        is_first_nav_eligible_account=True,
        config_file=tmp_path / "does_not_exist.yaml",
    )
    assert res_missing_cfg["action"] == "config_not_present"
    assert mock_be.enable_calls == 0


# ==============================================================================
# R3 Finding 09 + 原审 14 minor: Persist & honor real non-default schedule rule (or report unknown)
# ==============================================================================

def test_r3_f09_schedule_persists_real_nondefault_rule_and_web_honors_or_reports_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_env(tmp_path, monkeypatch, ["acct_r9"])
    h = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_r9", broker="平安", quantity=1000.0, currency="CNY")
    _seed_nav_day(env, account="acct_r9", nav_date=date(2026, 3, 19), holdings=[h], prices={})

    # 1. macOS launchd plist with NON-DEFAULT Mon..Fri 08:25 Asia/Shanghai
    la_dir = tmp_path / "la9"
    la_dir.mkdir()
    app_dir = tmp_path / "app9"
    base_plist = plistlib.loads(render_macos_nav_morning_plist(
        app_dir=app_dir,
        config_file=env["cfg_file"],
        data_dir=env["data_dir"],
        reports_dir=tmp_path / "rep9",
        log_dir=tmp_path / "log9",
    ))
    base_plist["StartCalendarInterval"] = [
        {"Weekday": wd, "Hour": 8, "Minute": 25} for wd in (1, 2, 3, 4, 5)
    ]
    (la_dir / f"{MACOS_NAV_MORNING_LABEL}.plist").write_bytes(plistlib.dumps(base_plist))

    def _loaded_mac(argv):
        if argv[1] == "print-disabled":
            return CommandOutput(0, stdout="{}\n")
        return CommandOutput(0, stdout="state = waiting\n")

    mac_be = LaunchdBackend(
        launch_agents_dir=la_dir,
        command_runner=_loaded_mac,
        uid=501,
        host="mac",
        expected_app_dir=app_dir,
        expected_config_file=env["cfg_file"],
        expected_data_dir=env["data_dir"],
    )
    mgr = ScheduleManager(
        backend=mac_be,
        operation_state_store=env["op_store"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 26, 8, 0),  # Thu 08:00 BJ -> next is Thu 08:25
    )
    st = mgr.get_status(persist_state=True)
    assert st["next_run_at_bj"].startswith("2026-03-26T08:25:00")

    # Now open Web on FRIDAY 2026-03-27 09:00 BJ (after stored Thu 08:25 expired!):
    # Since real schedule is Mon..Fri 08:25 (NO Saturday!), Web MUST advance to MONDAY 2026-03-30 08:25!
    settings = _make_web_settings(env, accounts=("acct_r9",), state_dir=tmp_path / "web_r9")
    repo = WebRepository(
        settings,
        now_utc_factory=lambda: _bj_utc(2026, 3, 27, 9, 0),  # Fri 09:00 BJ
        run_date_factory=lambda: date(2026, 3, 27),
    )
    hist = repo.read("nav_history", "acct_r9", range="all")
    sched_proj = hist["nav_coverage"]["schedule_state"]
    assert sched_proj["next_run_at_bj"].startswith("2026-03-30T08:25:00"), f"Got wrong next_run: {sched_proj}"

    # 2. Linux systemd custom OnCalendar=Mon..Fri *-*-* 08:25:00 Asia/Shanghai parsed accurately,
    #    and complex unparseable OnCalendar=*-*-1 08:10:00 marks rule_verified=False -> next_run_at_bj=None!
    sd_dir = tmp_path / "sd9"
    sd_dir.mkdir()
    units = render_linux_user_nav_daily_units(
        app_dir=app_dir, config_file=env["cfg_file"], data_dir=env["data_dir"], reports_dir=tmp_path / "rep9",
    )
    (sd_dir / LINUX_NAV_SERVICE_UNIT).write_text(units[LINUX_NAV_SERVICE_UNIT], encoding="utf-8")
    (sd_dir / LINUX_NAV_TIMER_UNIT).write_text(
        units[LINUX_NAV_TIMER_UNIT].replace("Mon..Sat *-*-* 08:10:00", "Mon..Fri *-*-* 08:25:00"),
        encoding="utf-8",
    )

    def _active_lin(argv):
        if "is-enabled" in argv:
            return CommandOutput(0, stdout="enabled\n")
        if "is-active" in argv:
            return CommandOutput(0, stdout="active\n")
        return CommandOutput(0)

    lin_be = SystemdUserBackend(
        systemd_dir=sd_dir,
        command_runner=_active_lin,
        host="linux",
        expected_app_dir=app_dir,
        expected_config_file=env["cfg_file"],
        expected_data_dir=env["data_dir"],
    )
    p_lin = lin_be.probe()
    assert p_lin.hour == 8 and p_lin.minute == 25 and p_lin.iso_weekdays == (1, 2, 3, 4, 5) and p_lin.rule_verified is True

    # Unparseable/monthly OnCalendar -> rule_verified=False -> next_run_at_bj MUST be None (unknown, never guessed!)
    (sd_dir / LINUX_NAV_TIMER_UNIT).write_text(
        units[LINUX_NAV_TIMER_UNIT].replace("Mon..Sat *-*-* 08:10:00 Asia/Shanghai", "*-*-1 08:10:00 Asia/Shanghai"),
        encoding="utf-8",
    )
    p_unk = lin_be.probe()
    assert p_unk.enabled is True
    assert p_unk.rule_verified is False
    st_unk = ScheduleManager(backend=lin_be, operation_state_store=env["op_store"]).get_status(persist_state=True)
    assert st_unk["next_run_at_bj"] is None

    # 3. Legacy nav_schedule_state row with expired next_run_at_bj and NO persisted rule fields -> Web returns None (unknown)!
    env["op_store"].upsert_nav_schedule_state(
        status="enabled_healthy",
        user_disabled=False,
        backend="launchd",
        unit_id=MACOS_NAV_MORNING_LABEL,
        details={"next_run_at_bj": "2026-03-20T08:10:00+08:00"},  # expired, NO hour/minute/iso_weekdays!
    )
    hist_legacy = repo.read("nav_history", "acct_r9", range="all")
    assert hist_legacy["nav_coverage"]["schedule_state"]["next_run_at_bj"] is None

    # 4. 原审 14 minor note: Feishu record with fields=None MUST fail closed (ValueError), NOT coerce to {}!
    class _NullFieldsFeishu:
        client = SimpleNamespace(
            list_records=lambda table_id, filter_str=None, field_names=None: [
                {"record_id": "rec-null-fields", "fields": None}
            ]
        )

    feishu_repo = NavHistoryRepository(_NullFieldsFeishu())
    with pytest.raises(ValueError, match="missing baseline NAV fields"):
        feishu_repo.patch_nav_maintenance_fields(
            "rec-null-fields",
            {"details": {"state": "value", "value": {"note": "x"}}},
            dry_run=False,
        )
