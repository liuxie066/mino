"""Comprehensive Slice 3 regression suite for Mino #197 (T1-T6, T8-T9, T11 backup).

All databases, caches, and evidence directories live strictly inside WT2
`.data/test-isolation/` via pytest `tmp_path` (under TMPDIR). Zero real
network calls, zero real host scheduler mutations, zero real credentials.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import pytest

from src import config
from src.app.agent_quote_supplement_service import (
    AgentQuoteSupplementService,
    AgentSupplementConfig,
)
from src.domain.cash_flow_contracts import CompletedCashFlowFacts
from src.app.business_calendar_service import BusinessCalendarService
from src.app.daily_nav_job_service import DailyNavJobService
from src.app.historical_holdings_evidence_store import HistoricalHoldingsEvidenceStore
from src.app.historical_nav_evidence_builder import (
    HistoricalNavEvidenceBuilder,
    classify_nav_target_mode,
)
from src.app.nav_coverage_audit_service import NavCoverageAuditService
from src.app.nav_finality import NavWriteContext
from src.app.nav_gap_recovery_service import NavGapRecoveryService
from src.app.nav_valuation_evidence_service import NavValuationEvidenceStore
from src.app.operation_state import OperationStateStore
from src.domain.nav.holdings_evidence import HoldingsEvidenceError
from src.domain.snapshot_contracts import SnapshotWriteAuthority
from src.maintenance.nav_history_repair.common import validate_protected_evidence_preservation
from src.models import AssetType, Holding, NAVHistory
from src.portfolio import PortfolioManager
from src.pricing.historical.resolver import HistoricalQuoteResolver
from src.pricing.historical.tencent_fqkline import TencentFqKlineHistoricalProvider
from src.storage.sqlite.backup import backup_consistent_recovery, init_sqlite_storage, restore_consistent_recovery
from src.storage.sqlite.storage import SqliteStorage


BJ = ZoneInfo("Asia/Shanghai")


def _bj_utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=BJ).astimezone(timezone.utc)


def _setup_isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, accounts: list[str]) -> dict[str, Any]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "portfolio.sqlite3"
    op_db_path = data_dir / "mino_operation_state.sqlite3"
    cfg_path = tmp_path / "config.yaml"

    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_SQLITE_DB_PATH", str(db_path))
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)

    cfg_map: dict[str, Any] = {
        "storage.backend": "sqlite",
        "storage.sqlite.db_path": str(db_path),
        "nav.accounts": list(accounts),
        "nav.calendar_source": "static",
        "futu.profiles": {},
        "notifications.feishu.enabled": False,
        "cash_flow.effects.cutover_date": "2026-04-01",
        "nav.auto_recovery.accounts": {},
        "pricing.historical_agent_supplement": {"enabled": False},
    }
    orig_get = config.get

    def _patched_get(key: str, default: Any = None) -> Any:
        if key in cfg_map:
            return cfg_map[key]
        return orig_get(key, default)

    monkeypatch.setattr(config, "get", _patched_get)

    init_sqlite_storage(
        db_path=db_path,
        data_dir=data_dir,
        cutover_date="2026-04-01",
        confirm=True,
    )
    storage = SqliteStorage(db_path=db_path)
    for acct in accounts:
        storage.accounts.create_account(
            account_id=acct,
            display_name=acct,
            sync_mode="manual",
            nav_enabled=True,
        )
    op_store = OperationStateStore(op_db_path)
    portfolio = PortfolioManager(storage=storage)
    portfolio.nav_record_service._operation_state_store = op_store
    calendar = BusinessCalendarService.from_static_exchange_calendar()

    return {
        "data_dir": data_dir,
        "db_path": db_path,
        "op_db_path": op_db_path,
        "storage": storage,
        "op_store": op_store,
        "portfolio": portfolio,
        "calendar": calendar,
        "cfg_map": cfg_map,
        "holdings_evidence_store": HistoricalHoldingsEvidenceStore(data_dir / "historical_holdings_evidence"),
        "val_evidence_store": NavValuationEvidenceStore(data_dir / "nav_valuation_evidence"),
    }


def _seed_initial_nav_and_snapshot(
    env: dict[str, Any],
    *,
    account: str,
    init_date: date,
    holdings: list[Holding],
    prices: dict[str, dict[str, Any]],
    fx_rates: dict[str, str] | None = None,
    finality_status: str = "initial",
    write_reason: str = "nav_initialization",
) -> NAVHistory:
    storage: SqliteStorage = env["storage"]
    portfolio: PortfolioManager = env["portfolio"]
    calendar = env["calendar"]

    # Seed current holdings table to match initial holdings, stamped at init_date so simulated clock stays consistent
    for h in holdings:
        storage.upsert_holding(h)
    seed_ts = _bj_utc(init_date.year, init_date.month, init_date.day, 14, 0).isoformat()
    with storage._conn_manager.write_transaction() as conn:
        conn.execute(
            "UPDATE holdings SET updated_at_utc = ? WHERE account = ?",
            (seed_ts, account),
        )
        conn.execute(
            "UPDATE holding_audit_log SET created_at_utc = ? WHERE account = ?",
            (seed_ts, account),
        )

    normalized = portfolio.valuation_service.calculate_normalized_valuation(
        account=account,
        fetch_prices=False,
        holdings=holdings,
        price_snapshot=prices,
        holdings_provenance={"source": "test_seed", "normalized_holdings_digest": "0" * 64},
        valuation_fx=fx_rates,
        option_nav_date=init_date,
        calendar=calendar,
    )
    run_id = f"seed:{account}:{init_date.isoformat()}"
    ds = portfolio.build_cash_flow_dataset(account=account, nav_date=init_date, run_id=run_id, calendar=calendar)
    writer_by_status = {
        "initial": "init-nav",
        "final": "daily-nav-job",
        "manual": "nav-record",
        "closed": "close-nav",
    }
    writer = writer_by_status.get(finality_status, "daily-nav-job")
    ctx = NavWriteContext(
        status=finality_status,
        writer=writer,
        write_reason=write_reason,
        nav_date=init_date,
        run_id=run_id,
    )
    plan = portfolio.snapshot_service.plan_exact_set(
        account=account,
        as_of=init_date.isoformat(),
        normalized_valuation=normalized,
    )
    auth = SnapshotWriteAuthority(
        account=account,
        as_of=init_date.isoformat(),
        run_id=run_id,
        issuer=writer,
        overwrite_existing=False,
        confirmed=True,
        target_digest=plan.target_digest,
    )
    return portfolio.record_nav(
        account,
        valuation=normalized.to_portfolio_valuation(),
        normalized_valuation=normalized,
        nav_date=init_date,
        persist=True,
        overwrite_existing=False,
        dry_run=False,
        run_id=run_id,
        cash_flow_dataset=ds,
        nav_write_context=ctx,
        snapshot_write_authority=auth,
    )


def _seed_confirmed_cash_flow(
    env: dict[str, Any],
    *,
    account: str,
    flow_date: date,
    amount: Decimal,
    broker: str = "平安",
    currency: str = "CNY",
    remark: str | None = None,
) -> Any:
    """Add a cash flow AND mark its effect record_only through real CashFlowEffectService."""
    storage: SqliteStorage = env["storage"]
    facts = CompletedCashFlowFacts.build(
        flow_date=flow_date,
        account=account,
        broker=broker,
        amount=amount,
        currency=currency,
        cny_amount=amount,
        exchange_rate=Decimal("1"),
        remark=remark,
    )
    rec = storage.add_cash_flow(facts)
    effect_svc = env["portfolio"].nav_record_service._configured_effect_service()
    if effect_svc is not None:
        effect_svc.scan(account=account)
        listed = effect_svc.list_effects(account=account)
        items = listed.get("effects") if isinstance(listed, dict) else listed
        for item in items or ():
            if item.get("state") in {"pending", "pending_confirmation"}:
                effect_svc.record_only(item["effect_id"], confirm=True)
    return rec


def _make_synthetic_fqkline_transport(price_table: dict[tuple[str, str], str]):
    """Synthetic offline Tencent fqkline transport: (qq_code, YYYY-MM-DD) -> close string."""

    def _transport(_endpoint: str, params: Mapping[str, Any]) -> dict[str, Any]:
        parts = str(params.get("param") or "").split(",")
        qq_code = parts[0]
        start_date = parts[2]
        end_date = parts[3]
        rows = []
        for (code, day), close_val in sorted(price_table.items()):
            if code == qq_code and start_date <= day <= end_date:
                rows.append([day, close_val, close_val, close_val, close_val, "1000"])
        return {"code": 0, "data": {qq_code: {"day": rows}}}

    return _transport


class _FakeFxService:
    def __init__(self, rates: dict[tuple[str, str], str]):
        self._rates = rates

    def fetch_historical_rate_with_evidence(self, currency: str, target_date: date) -> dict[str, Any]:
        key = (currency.upper(), target_date.isoformat())
        if key not in self._rates:
            raise ValueError(f"missing historical fx: {key}")
        return {
            "currency": currency.upper(),
            "rate": self._rates[key],
            "fx_source": "synthetic_pbc_historical",
            "fx_quote_date": target_date.isoformat(),
        }


def _make_recovery_service(
    env: dict[str, Any],
    *,
    price_table: dict[tuple[str, str], str],
    fx_rates: dict[tuple[str, str], str] | None = None,
    agent_supplement_service: Any = None,
    opend_provider: Any = None,
    max_days_per_batch: int = 30,
    now_utc: datetime | None = None,
    run_date: date | None = None,
) -> NavGapRecoveryService:
    # Build two independent offline sources (fqkline + opend) so non-official quotes achieve 2-source consensus
    tencent = TencentFqKlineHistoricalProvider(
        live_network_authorized=True,
        transport=_make_synthetic_fqkline_transport(price_table),
    )

    if opend_provider is None:
        from src.domain.nav.quote_evidence import TrustedAdapterBinding

        class _SyntheticOpenD:
            enabled = True

            def fetch_unadjusted_closes(self, symbols, *, trade_date, expected_currencies):
                out = {}
                for sym in symbols:
                    # Convert SH.600519 -> sh600519, US.AAPL -> usAAPL, HK.00700 -> hk00700
                    parts = sym.split(".", 1)
                    mkt = parts[0].upper()
                    raw = parts[1]
                    qq = f"{mkt.lower()}{raw}" if mkt in {"SH", "SZ"} else f"{mkt.lower()}{raw}"
                    val = price_table.get((qq, trade_date.isoformat()))
                    if val is None:
                        continue
                    market_name = "CN" if mkt in {"SH", "SZ"} else mkt
                    out[sym] = TrustedAdapterBinding(
                        adapter_id="futu_opend",
                        origin_vendor="futu_opend",
                        symbol=raw,
                        market=market_name,
                        trade_date=trade_date,
                        close_price=Decimal(val),
                        currency=expected_currencies[sym],
                        adjustment_basis="unadjusted",
                        raw_row_digest=f"opend:{sym}:{trade_date.isoformat()}:{val}",
                        retrieved_at=f"{trade_date.isoformat()}T08:00:00Z",
                        is_official_primary=False,
                    )
                return out

        opend_provider = _SyntheticOpenD()

    resolver = HistoricalQuoteResolver(
        tencent_provider=tencent,
        opend_provider=opend_provider,
        fx_service=_FakeFxService(fx_rates or {}),
        agent_supplement_service=agent_supplement_service,
    )
    builder = HistoricalNavEvidenceBuilder(
        storage=env["storage"],
        portfolio=env["portfolio"],
        quote_resolver=resolver,
        holdings_evidence_store=env["holdings_evidence_store"],
        valuation_evidence_store=env["val_evidence_store"],
        operation_state_store=env["op_store"],
    )
    eff_now = now_utc or _bj_utc(2026, 3, 25, 8, 30)
    eff_run_date = run_date or eff_now.astimezone(BJ).date()
    return NavGapRecoveryService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        evidence_builder=builder,
        calendar=env["calendar"],
        max_days_per_batch=max_days_per_batch,
        now_utc_factory=lambda: eff_now,
        run_date_factory=lambda: eff_run_date,
    )


# ==============================================================================
# T1 + T2: Weekend outage (no-trade & confirmed external deposit) + real CLI submit
# ==============================================================================

def test_t1_t2_weekend_outage_cli_submit_and_external_deposit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_cn"])
    thu = date(2026, 3, 19)
    fri = date(2026, 3, 20)
    sat = date(2026, 3, 21)
    mon = date(2026, 3, 23)
    tue = date(2026, 3, 24)

    # Seed Thu initial NAV: 1000 CNY cash + 10 shares 600519 @ 100 = 2000 total, nav=1.0, shares=2000
    h_cash = Holding(asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH, account="acct_cn", broker="平安", quantity=1000.0, currency="CNY")
    h_stk = Holding(asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK, account="acct_cn", broker="平安", quantity=10.0, currency="CNY")
    _seed_initial_nav_and_snapshot(
        env,
        account="acct_cn",
        init_date=thu,
        holdings=[h_cash, h_stk],
        prices={
            "CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
            "600519": {"price": 100.0, "cny_price": 100.0, "currency": "CNY", "source": "synthetic"},
        },
    )

    # Record confirmed Saturday external deposit (+500 CNY -> applies to (Fri, Mon]!)
    _seed_confirmed_cash_flow(
        env,
        account="acct_cn",
        flow_date=sat,
        amount=Decimal("500"),
        broker="平安",
        remark="weekend deposit",
    )

    # Submit window_change_declaration via real CLI handler (admin_ops.cmd_nav_holdings_evidence)
    from src.cli import admin_ops
    import argparse

    ev_file = tmp_path / "no_change.json"
    ev_file.write_text(json.dumps({
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "window_change_declaration",
        "account": "acct_cn",
        "base_snapshot_date": thu.isoformat(),
        "end_date": mon.isoformat(),
        "covered_brokers": ["平安"],
        "no_position_changes": True,
        "events": [],
        "source": "broker_statement",
        "evidence_ref": "stmt-2026-03-23",
        "attested_at": "2026-03-24T08:00:00+08:00",
    }), encoding="utf-8")

    # Dry-run submit first -> does NOT write disk
    dry_res = admin_ops.cmd_nav_holdings_evidence(argparse.Namespace(
        evidence_cmd="submit", account="acct_cn", file=str(ev_file),
        apply=False, confirm=False, json=False, debug_internal=True,
    ))
    assert dry_res["success"] is True and dry_res["status"] == "dry_run"
    assert env["holdings_evidence_store"].list_for_account("acct_cn") == []

    # Real apply+confirm submit -> persists artifact on disk
    apply_res = admin_ops.cmd_nav_holdings_evidence(argparse.Namespace(
        evidence_cmd="submit", account="acct_cn", file=str(ev_file),
        apply=True, confirm=True, json=False, debug_internal=True,
    ))
    assert apply_res["success"] is True and apply_res["status"] == "saved"

    # Audit coverage on Tue 08:30 BJ -> Sat/Sun closed_market, Fri & Mon missed, Tue not_due
    cov_svc = NavCoverageAuditService(
        storage=env["storage"],
        operation_state_store=env["op_store"],
        calendar=env["calendar"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 24, 8, 30),
        run_date_factory=lambda: tue,
    )
    cov_before = cov_svc.audit_account_readonly("acct_cn")
    assert cov_before["counts"]["missed"] == 2
    assert [i["date"] for i in cov_before["issues"]] == [fri.isoformat(), mon.isoformat()]

    # Enable auto-recovery and recover Fri & Mon chronologically
    env["op_store"].set_account_recovery_policy("acct_cn", enabled=True, actor="test")
    svc = _make_recovery_service(
        env,
        price_table={
            ("sh600519", fri.isoformat()): "110.00",  # Fri total = 1000 + 1100 = 2100 -> nav=1.05, shares=2000
            ("sh600519", mon.isoformat()): "110.00",  # Mon cash = 1500, stock = 1100 -> total=2600, cf=+500 -> shares=2000 + 500/1.05 = 2476.1905, nav=1.05!
        },
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        run_date=tue,
    )
    rec = svc.recover_account(account="acct_cn", dry_run=False, confirm=True, automatic=True)
    assert rec["success"] is True
    assert rec["recovered_dates"] == [fri.isoformat(), mon.isoformat()]

    nav_fri = env["storage"].get_nav_on_date("acct_cn", fri)
    nav_mon = env["storage"].get_nav_on_date("acct_cn", mon)
    assert nav_fri is not None and nav_mon is not None
    assert abs(nav_fri.total_value - 2100.0) < 0.01
    assert abs(nav_fri.nav - 1.05) < 1e-4
    # Saturday's +500 external deposit was converted into shares at Fri's NAV (1.05), so Mon NAV stays 1.05 (no fake gain!)
    assert abs(nav_mon.total_value - 2600.0) < 0.01
    assert abs(nav_mon.nav - 1.05) < 1e-4
    assert abs(nav_mon.details["cash_flow_basis"]["gap_cash_flow"] - 500.0) < 0.01
    assert abs(nav_mon.share_change - 476.19) < 0.02

    cov_after = cov_svc.audit_account_readonly("acct_cn")
    assert cov_after["overall_status"] == "healthy"
    assert cov_after["counts"]["missed"] == 0


# ==============================================================================
# T3: Trade funding completeness counterexample + anti-duplication + reconciliation
# ==============================================================================

def test_t3_trade_funding_completeness_and_reconciliation_counterexamples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_trade"])
    thu = date(2026, 3, 19)
    fri = date(2026, 3, 20)
    mon = date(2026, 3, 23)

    # Baseline Thu: ONLY 1000 CNY cash (nav=1.0, shares=1000)
    h_cash = Holding(asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH, account="acct_trade", broker="券商A", quantity=1000.0, currency="CNY")
    _seed_initial_nav_and_snapshot(
        env,
        account="acct_trade",
        init_date=thu,
        holdings=[h_cash],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}},
    )

    store: HistoricalHoldingsEvidenceStore = env["holdings_evidence_store"]

    # Counterexample T3(a)-1: BUY +10 shares @ 50 WITHOUT funding_settlement MUST be rejected!
    missing_funding_payload = {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "window_change_declaration",
        "account": "acct_trade",
        "base_snapshot_date": thu.isoformat(),
        "end_date": fri.isoformat(),
        "covered_brokers": ["券商A"],
        "no_position_changes": False,
        "events": [{
            "effective_date": fri.isoformat(),
            "broker": "券商A",
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "currency": "CNY",
            "quantity_delta": "10",
            "source": "broker_statement",
            "evidence_ref": "trade-001",
        }],
        "source": "broker_statement",
        "evidence_ref": "stmt-fri",
        "attested_at": "2026-03-23T08:00:00+08:00",
    }
    with pytest.raises(HoldingsEvidenceError) as exc_info:
        store.prepare(missing_funding_payload, expected_account="acct_trade")
    assert exc_info.value.code == "missing_trade_funding_settlement"

    # Counterexample T3(b): Duplicate external deposit inside events MUST be rejected!
    dup_cf_payload = {
        **missing_funding_payload,
        "events": [{
            "effective_date": fri.isoformat(),
            "event_type": "deposit",
            "broker": "券商A",
            "asset_id": "CNY-CASH",
            "asset_name": "人民币现金",
            "asset_type": "cash",
            "currency": "CNY",
            "quantity_delta": "200",
            "source": "broker_statement",
            "evidence_ref": "dep-001",
        }],
    }
    with pytest.raises(HoldingsEvidenceError) as exc_dup:
        store.prepare(dup_cf_payload, expected_account="acct_trade")
    assert exc_dup.value.code == "duplicate_external_cash_flow_in_declaration"

    # Positive T3(a)-2: BUY +10 shares @ 50 WITH trade_settlement cash leg including 5 CNY fee (-505)!
    with_fee_payload = {
        **missing_funding_payload,
        "events": [{
            "effective_date": fri.isoformat(),
            "broker": "券商A",
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "currency": "CNY",
            "quantity_delta": "10",
            "source": "broker_statement",
            "evidence_ref": "trade-001",
            "funding_settlement": {
                "funding_kind": "trade_settlement",
                "cash_legs": [{
                    "broker": "券商A",
                    "balance_asset_id": "CNY-CASH",
                    "balance_asset_type": "cash",
                    "currency": "CNY",
                    "net_balance_delta": "-505",
                    "fee_amount": "5",
                }],
            },
        }],
    }
    store.save(store.prepare(with_fee_payload, expected_account="acct_trade"))

    svc = _make_recovery_service(
        env,
        price_table={("sh600519", fri.isoformat()): "50.00"},
        now_utc=_bj_utc(2026, 3, 23, 8, 30),
        run_date=mon,
    )
    res = svc.recover_single_gap(
        account="acct_trade",
        gap_date=fri,
        run_id="t3-with-fee",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 23, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert res["success"] is True
    # Total value = 495 cash + 10*50 stock = 995 CNY (reflects 5 CNY fee, ZERO 50% fake gain!)
    assert abs(res["total_value"] - 995.0) < 0.01
    assert abs(res["nav"] - 0.995) < 1e-4

    # Positive T3(c): zero_cash_corporate_action (2-for-1 stock split) + standalone dated_full_snapshot
    split_payload = {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "window_change_declaration",
        "account": "acct_trade",
        "base_snapshot_date": fri.isoformat(),
        "end_date": mon.isoformat(),
        "covered_brokers": ["券商A"],
        "no_position_changes": False,
        "events": [{
            "effective_date": mon.isoformat(),
            "broker": "券商A",
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "currency": "CNY",
            "quantity_delta": "10",
            "source": "exchange_notice",
            "evidence_ref": "split-20260323",
            "funding_settlement": {
                "funding_kind": "zero_cash_corporate_action",
                "corporate_action_type": "stock_split",
                "evidence_ref": "SSE-2026-SPLIT",
            },
        }],
        "source": "exchange_notice",
        "evidence_ref": "stmt-mon",
        "attested_at": "2026-03-24T08:00:00+08:00",
    }
    store.save(store.prepare(split_payload, expected_account="acct_trade"))
    svc_mon = _make_recovery_service(
        env,
        price_table={("sh600519", mon.isoformat()): "25.00"},
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        run_date=date(2026, 3, 24),
    )
    res_mon = svc_mon.recover_single_gap(
        account="acct_trade",
        gap_date=mon,
        run_id="t3-split",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert res_mon["success"] is True
    assert abs(res_mon["total_value"] - 995.0) < 0.01  # 495 cash + 20 * 25 = 995!

    # Counterexample T3(d): Missing broker coverage fails closed
    env["storage"].upsert_holding(
        Holding(asset_id="HKD-CASH", asset_name="港币现金", asset_type=AssetType.CASH, account="acct_trade", broker="券商B", quantity=100.0, currency="HKD")
    )
    tue = date(2026, 3, 24)
    incomplete_broker = {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_trade",
        "as_of": tue.isoformat(),
        "covered_brokers": ["券商A"],  # Missing 券商B!
        "holdings": [{
            "broker": "券商A", "asset_id": "CNY-CASH", "asset_name": "人民币现金",
            "asset_type": "cash", "quantity": "495", "currency": "CNY",
        }],
        "source": "broker_statement",
        "evidence_ref": "stmt-tue",
        "attested_at": "2026-03-25T08:00:00+08:00",
    }
    store.save(store.prepare(incomplete_broker, expected_account="acct_trade"))
    svc_tue = _make_recovery_service(env, price_table={}, now_utc=_bj_utc(2026, 3, 25, 8, 30), run_date=date(2026, 3, 25))
    res_tue = svc_tue.recover_single_gap(
        account="acct_trade",
        gap_date=tue,
        run_id="t3-missing-broker",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert res_tue["success"] is False
    assert res_tue["error_code"] == "incomplete_broker_coverage"


# ==============================================================================
# T4: Interior gap + v2 snapshot_evidence protection + crash/rollback/cash-flow drift
# ==============================================================================

def test_t4_interior_gap_v2_evidence_preservation_and_crash_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_int"])
    d0 = date(2026, 3, 18)  # Wed: initial
    d1 = date(2026, 3, 19)  # Thu: MISSING interior gap!
    d2 = date(2026, 3, 20)  # Fri: exists with v2 snapshot_evidence
    d3 = date(2026, 3, 23)  # Mon: exists with v2 snapshot_evidence

    h_cash = Holding(asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH, account="acct_int", broker="平安", quantity=1000.0, currency="CNY")
    h_stk = Holding(asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK, account="acct_int", broker="平安", quantity=10.0, currency="CNY")

    _seed_initial_nav_and_snapshot(
        env, account="acct_int", init_date=d0, holdings=[h_cash, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 100.0, "cny_price": 100.0, "currency": "CNY", "source": "synthetic"}},
    )
    # Deposit +500 on d2 (Fri) so inserting d1 changes d2's share conversion!
    _seed_confirmed_cash_flow(env, account="acct_int", flow_date=d2, amount=Decimal("500"), broker="平安")
    h_cash_after_dep = Holding(asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH, account="acct_int", broker="平安", quantity=1500.0, currency="CNY")
    nav_d2_before = _seed_initial_nav_and_snapshot(
        env, account="acct_int", init_date=d2, holdings=[h_cash_after_dep, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 120.0, "cny_price": 120.0, "currency": "CNY", "source": "synthetic"}},
        finality_status="final", write_reason="canonical_daily_nav_job",
    )
    nav_d3_before = _seed_initial_nav_and_snapshot(
        env, account="acct_int", init_date=d3, holdings=[h_cash_after_dep, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 130.0, "cny_price": 130.0, "currency": "CNY", "source": "synthetic"}},
        finality_status="final", write_reason="canonical_daily_nav_job",
    )
    assert (nav_d2_before.details or {}).get("snapshot_evidence", {}).get("version") == "v2"
    assert (nav_d3_before.details or {}).get("snapshot_evidence", {}).get("version") == "v2"

    # Verify forging or altering protected v2 evidence is rejected
    with pytest.raises(ValueError, match="alter protected evidence key"):
        validate_protected_evidence_preservation(
            nav_d2_before.details,
            {**nav_d2_before.details, "snapshot_evidence": {**nav_d2_before.details["snapshot_evidence"], "row_digest": "forged"}},
        )
    with pytest.raises(ValueError, match="cannot claim snapshot v2 complete"):
        validate_protected_evidence_preservation(
            {"finality": {"status": "final"}},
            {"finality": {"status": "final"}, "snapshot_evidence": {"version": "v2", "status": "complete"}},
        )

    # Submit dated_full_snapshot for interior gap d1 (Thu)
    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_int",
            "as_of": d1.isoformat(),
            "covered_brokers": ["平安"],
            "holdings": [
                {"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "人民币现金", "asset_type": "cash", "quantity": "1000", "currency": "CNY"},
                {"broker": "平安", "asset_id": "600519", "asset_name": "贵州茅台", "asset_type": "a_stock", "quantity": "10", "currency": "CNY"},
            ],
            "source": "broker_statement",
            "evidence_ref": "stmt-d1",
            "attested_at": "2026-03-24T08:00:00+08:00",
        }, expected_account="acct_int")
    )

    svc = _make_recovery_service(
        env,
        price_table={("sh600519", d1.isoformat()): "110.00"},  # d1 total=2100 -> nav=1.05
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        run_date=date(2026, 3, 24),
    )

    # Fault Injection (ii): SQLite tx raises inside after_target_hook -> rolls back ENTIRE tx!
    def _boom_after_target(_conn):
        raise RuntimeError("injected crash after target write inside SQLite tx")

    res_crash = svc.recover_single_gap(
        account="acct_int",
        gap_date=d1,
        run_id="t4-crash-rollback",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False,
        confirm=True,
        after_target_hook=_boom_after_target,
    )
    assert res_crash["success"] is False
    assert res_crash["status"] == "recovery_write_interrupted"
    # Verify rollback: d1 is ABSENT, d2/d3 unchanged, open intent exists in 'applying'
    assert env["storage"].get_nav_on_date("acct_int", d1) is None
    assert env["storage"].get_nav_on_date("acct_int", d2).shares == nav_d2_before.shares
    open_intents = env["op_store"].list_open_nav_recovery_intents("acct_int")
    assert len(open_intents) == 1

    # Fault Injection (vii): Read-only audit, dry-run, and unauthorized automatic run NEVER mutate open intent!
    cov_ro = svc.coverage_service.audit_account_readonly("acct_int")
    assert cov_ro["overall_status"] == "blocked"
    assert cov_ro["counts"]["pending_recovery_intent"] >= 1
    dry_open = svc.recover_account(account="acct_int", dry_run=True, confirm=False)
    assert dry_open["status"] == "blocked_by_open_intent"
    assert len(env["op_store"].list_open_nav_recovery_intents("acct_int")) == 1
    unauth_auto = svc.recover_account(account="acct_int", dry_run=False, confirm=True, automatic=True)
    assert unauth_auto["status"] == "skipped_auto_recovery_disabled"
    assert len(env["op_store"].list_open_nav_recovery_intents("acct_int")) == 1

    # Now resolve open intent on authorized write path -> detects d1 absent, FORBIDS downstream patch,
    # aborts old intent cleanly as aborted_target_not_committed, then recovers d1 + d2 + d3 atomically!
    orig_patch = env["storage"].patch_nav_maintenance_fields
    patch_calls = []

    def _spy_patch(*args, **kwargs):
        patch_calls.append((args, kwargs))
        return orig_patch(*args, **kwargs)

    monkeypatch.setattr(env["storage"], "patch_nav_maintenance_fields", _spy_patch)
    intent_res = svc.resolve_open_intents(
        account="acct_int", run_id="t4-abort-check", calendar=env["calendar"],
        dry_run=False, confirm=True,
    )
    assert intent_res["status"] == "resolved"
    assert intent_res["resolved"][0]["resolution"] == "aborted_target_not_committed"
    assert patch_calls == []  # ZERO downstream patches when target D was not committed!

    # Now perform full clean interior gap recovery on SQLite (atomic single tx)
    res_ok = svc.recover_single_gap(
        account="acct_int",
        gap_date=d1,
        run_id="t4-clean-recover",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert res_ok["success"] is True
    assert res_ok["downstream_dates"] == [d2.isoformat(), d3.isoformat()]

    nav_d1 = env["storage"].get_nav_on_date("acct_int", d1)
    nav_d2_after = env["storage"].get_nav_on_date("acct_int", d2)
    nav_d3_after = env["storage"].get_nav_on_date("acct_int", d3)
    assert nav_d1 is not None and abs(nav_d1.nav - 1.05) < 1e-4
    # Downstream d2 now uses d1's nav=1.05 for the +500 deposit -> shares = 2000 + 500/1.05 = 2476.1905 (changed from 2500!)
    assert abs(nav_d2_after.shares - 2476.1905) < 0.01
    # Protected v2 snapshot_evidence & BASE_FIELDS & finality preserved VERBATIM on d2 and d3!
    assert nav_d2_after.details["snapshot_evidence"] == nav_d2_before.details["snapshot_evidence"]
    assert nav_d2_after.details["finality"] == nav_d2_before.details["finality"]
    assert nav_d2_after.total_value == nav_d2_before.total_value
    assert nav_d3_after.details["snapshot_evidence"] == nav_d3_before.details["snapshot_evidence"]
    assert nav_d3_after.details["finality"] == nav_d3_before.details["finality"]
    assert env["op_store"].list_open_nav_recovery_intents("acct_int") == []


def test_t4_non_atomic_resume_blocks_on_downstream_cash_flow_drift_and_prepared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Counterexample 3: D + snapshot committed & D+1 patched -> crash before D+2 -> ONLY D+2 cash flow
    changes (no NAV/snapshot edit!) -> restart MUST detect D+2 fingerprint drift BEFORE patching D+2!"""
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_feishu_sim"])
    d0 = date(2026, 3, 18)
    d1 = date(2026, 3, 19)  # missing gap
    d2 = date(2026, 3, 20)  # downstream #1
    d3 = date(2026, 3, 23)  # downstream #2

    h_cash = Holding(asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH, account="acct_feishu_sim", broker="平安", quantity=1000.0, currency="CNY")
    h_stk = Holding(asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK, account="acct_feishu_sim", broker="平安", quantity=10.0, currency="CNY")

    _seed_initial_nav_and_snapshot(
        env, account="acct_feishu_sim", init_date=d0, holdings=[h_cash, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 100.0, "cny_price": 100.0, "currency": "CNY", "source": "synthetic"}},
    )
    _seed_confirmed_cash_flow(env, account="acct_feishu_sim", flow_date=d2, amount=Decimal("500"), broker="平安")
    h_cash2 = Holding(asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH, account="acct_feishu_sim", broker="平安", quantity=1500.0, currency="CNY")
    _seed_initial_nav_and_snapshot(
        env, account="acct_feishu_sim", init_date=d2, holdings=[h_cash2, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 120.0, "cny_price": 120.0, "currency": "CNY", "source": "synthetic"}},
        finality_status="final", write_reason="canonical_daily_nav_job",
    )
    nav_d3_orig = _seed_initial_nav_and_snapshot(
        env, account="acct_feishu_sim", init_date=d3, holdings=[h_cash2, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 130.0, "cny_price": 130.0, "currency": "CNY", "source": "synthetic"}},
        finality_status="final", write_reason="canonical_daily_nav_job",
    )

    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_feishu_sim",
            "as_of": d1.isoformat(),
            "covered_brokers": ["平安"],
            "holdings": [
                {"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "人民币现金", "asset_type": "cash", "quantity": "1000", "currency": "CNY"},
                {"broker": "平安", "asset_id": "600519", "asset_name": "贵州茅台", "asset_type": "a_stock", "quantity": "10", "currency": "CNY"},
            ],
            "source": "broker_statement",
            "evidence_ref": "stmt-d1",
            "attested_at": "2026-03-24T08:00:00+08:00",
        }, expected_account="acct_feishu_sim")
    )

    # Simulate non-atomic backend (like Feishu) by disabling single-tx atomic path on storage
    monkeypatch.setattr(type(env["storage"]), "supports_atomic_nav_snapshot", property(lambda _self: False))

    svc = _make_recovery_service(
        env,
        price_table={("sh600519", d1.isoformat()): "110.00"},
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        run_date=date(2026, 3, 24),
    )

    # Crash immediately AFTER patching d2 (before d3 is patched!)
    def _crash_after_d2(_rec_id, day):
        if day == d2.isoformat():
            raise RuntimeError("injected crash after patching d2 before d3")

    res_partial = svc.recover_single_gap(
        account="acct_feishu_sim",
        gap_date=d1,
        run_id="t4-feishu-partial",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False,
        confirm=True,
        on_downstream_patched=_crash_after_d2,
    )
    assert res_partial["success"] is False
    assert env["storage"].get_nav_on_date("acct_feishu_sim", d1) is not None
    # d2 was patched, d3 is still original
    assert env["storage"].get_nav_on_date("acct_feishu_sim", d3).shares == nav_d3_orig.shares

    # NOW mutate ONLY d3's cash_flow (add a new cash flow on d3, ZERO changes to NAV or snapshots!)
    _seed_confirmed_cash_flow(env, account="acct_feishu_sim", flow_date=d3, amount=Decimal("300"), broker="平安")

    patch_calls = []
    orig_patch = env["storage"].patch_nav_maintenance_fields
    monkeypatch.setattr(env["storage"], "patch_nav_maintenance_fields", lambda *a, **kw: (patch_calls.append(a), orig_patch(*a, **kw))[1])

    resume_res = svc.resolve_open_intents(
        account="acct_feishu_sim",
        run_id="t4-feishu-resume-drift",
        calendar=env["calendar"],
        dry_run=False,
        confirm=True,
    )
    assert resume_res["status"] == "blocked_by_open_intent"
    assert resume_res["blocked"][0]["error_code"] == "cash_flow_or_fx_fingerprint_drifted"
    assert patch_calls == []  # ZERO writes to d3!
    assert env["storage"].get_nav_on_date("acct_feishu_sim", d3).shares == nav_d3_orig.shares

    # Also test Feishu prepared-state target (snapshot_status="prepared", snapshot_persisted=False) -> recovery_required
    intent_id = "intent-prepared-test"
    nav_d1_live = env["storage"].get_nav_on_date("acct_feishu_sim", d1)
    env["storage"].patch_nav_details(
        nav_d1_live.record_id,
        {**dict(nav_d1_live.details or {}), "snapshot_status": "prepared", "snapshot_persisted": False},
        dry_run=False,
    )
    # Close previous blocked intent and insert a fresh applying intent pointing to d1
    for oi in env["op_store"].list_open_nav_recovery_intents("acct_feishu_sim"):
        env["op_store"].update_nav_recovery_intent(oi["intent_id"], state="aborted_target_not_committed")
    ds_d1 = env["portfolio"].build_cash_flow_dataset(account="acct_feishu_sim", nav_date=d1, run_id="prep-ds", calendar=env["calendar"])
    env["op_store"].create_nav_recovery_intent(
        intent_id=intent_id,
        account="acct_feishu_sim",
        gap_date=d1.isoformat(),
        plan_digest="a" * 64,
        valuation_ref="ref",
        target_nav_digest="b" * 64,
        target_snapshot_digest="c" * 64,
        plan={
            "target_cash_flow_dataset": {
                "financial_fingerprint": ds_d1.financial_fingerprint,
                "fx_confirmation_fingerprint": ds_d1.fx_confirmation_fingerprint,
            },
            "downstream_targets": [],
        },
        state="applying",
    )
    prep_res = svc.resolve_open_intents(
        account="acct_feishu_sim", run_id="t4-prepared-check", calendar=env["calendar"],
        dry_run=False, confirm=True,
    )
    assert prep_res["status"] == "blocked_by_open_intent"
    assert prep_res["blocked"][0]["state"] == "recovery_required"
    assert patch_calls == []


# ==============================================================================
# T5: Manual revision protection (target manual, downstream manual base vs derived override)
# ==============================================================================

def test_t5_manual_revision_protection_and_derived_override_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_man"])
    d0 = date(2026, 3, 18)
    d1 = date(2026, 3, 19)  # missing gap
    d2 = date(2026, 3, 20)  # downstream manual

    h_cash = Holding(asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH, account="acct_man", broker="平安", quantity=1000.0, currency="CNY")
    h_stk = Holding(asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK, account="acct_man", broker="平安", quantity=10.0, currency="CNY")

    _seed_initial_nav_and_snapshot(
        env, account="acct_man", init_date=d0, holdings=[h_cash, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 100.0, "cny_price": 100.0, "currency": "CNY", "source": "synthetic"}},
    )
    _seed_confirmed_cash_flow(env, account="acct_man", flow_date=d2, amount=Decimal("500"), broker="平安")
    h_cash2 = Holding(asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH, account="acct_man", broker="平安", quantity=1500.0, currency="CNY")
    nav_d2 = _seed_initial_nav_and_snapshot(
        env, account="acct_man", init_date=d2, holdings=[h_cash2, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 120.0, "cny_price": 120.0, "currency": "CNY", "source": "synthetic"}},
        finality_status="manual", write_reason="manual_nav_record",
    )

    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_man",
            "as_of": d1.isoformat(),
            "covered_brokers": ["平安"],
            "holdings": [
                {"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "人民币现金", "asset_type": "cash", "quantity": "1000", "currency": "CNY"},
                {"broker": "平安", "asset_id": "600519", "asset_name": "贵州茅台", "asset_type": "a_stock", "quantity": "10", "currency": "CNY"},
            ],
            "source": "broker_statement",
            "evidence_ref": "stmt-d1",
            "attested_at": "2026-03-24T08:00:00+08:00",
        }, expected_account="acct_man")
    )

    svc = _make_recovery_service(
        env,
        price_table={("sh600519", d1.isoformat()): "110.00"},
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        run_date=date(2026, 3, 24),
    )

    # T5(c): If downstream manual row overrode derived shares/nav manually -> MUST block with ZERO writes!
    with env["storage"]._conn_manager.write_transaction() as conn:
        conn.execute("UPDATE nav_history SET shares = 9999.0, nav = 0.27 WHERE record_id = ?", (nav_d2.record_id,))

    res_override = svc.recover_single_gap(
        account="acct_man", gap_date=d1, run_id="t5-override",
        calendar=env["calendar"], now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False, confirm=True,
    )
    assert res_override["success"] is False
    assert res_override["error_code"] == "downstream_manual_override_conflict"
    assert env["storage"].get_nav_on_date("acct_man", d1) is None

    # Restore d2 to canonical manual base-fact edit -> T5(b): recovers d1, recalculates d2 derived,
    # and PRESERVES finality.status == "manual" (NEVER promotes to "final"!)
    with env["storage"]._conn_manager.write_transaction() as conn:
        conn.execute("UPDATE nav_history SET shares = ?, nav = ? WHERE record_id = ?", (nav_d2.shares, nav_d2.nav, nav_d2.record_id))

    res_base = svc.recover_single_gap(
        account="acct_man", gap_date=d1, run_id="t5-base-ok",
        calendar=env["calendar"], now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False, confirm=True,
    )
    assert res_base["success"] is True
    nav_d2_after = env["storage"].get_nav_on_date("acct_man", d2)
    assert nav_d2_after.details["finality"]["status"] == "manual"  # NEVER promoted to final!
    assert abs(nav_d2_after.shares - 2476.1905) < 0.01

    # T5(a): Attempting to overwrite a target day that already has a manual row is rejected!
    res_target_man = svc.recover_single_gap(
        account="acct_man", gap_date=d2, run_id="t5-target-manual",
        calendar=env["calendar"], now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False, confirm=True,
    )
    assert res_target_man["success"] is False
    assert res_target_man["error_code"] == "existing_nav_not_final"


# ==============================================================================
# T6(b,c,d,e): Two-phase 08:58 wakeup, US market-open counterexample, hybrid gate
# ==============================================================================

def test_t6c_us_market_open_at_tue_0100_bj_blocks_all_entrypoints_and_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Counterexample 4: US manual account at Tue 01:00 BJ (Mon US live session) with BOTH
    auto_recovery=True AND agent_supplement=True -> not_due_market_open, 0 writes, 0 Agent calls!"""
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_us"])
    fri = date(2026, 3, 27)
    mon = date(2026, 3, 30)

    h_us = Holding(asset_id="AAPL", asset_name="Apple", asset_type=AssetType.US_STOCK, account="acct_us", broker="手动美股", quantity=10.0, currency="USD")
    _seed_initial_nav_and_snapshot(
        env, account="acct_us", init_date=fri, holdings=[h_us],
        prices={"AAPL": {"price": 200.0, "cny_price": 1440.0, "currency": "USD", "source": "synthetic"}},
        fx_rates={"USDCNY": "7.2"},
    )
    env["op_store"].set_account_recovery_policy("acct_us", enabled=True, actor="test")

    # Submit valid evidence for Mon so the ONLY thing stopping recovery is US market still open!
    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_us",
            "as_of": mon.isoformat(),
            "covered_brokers": ["手动美股"],
            "holdings": [{
                "broker": "手动美股", "asset_id": "AAPL", "asset_name": "Apple",
                "asset_type": "us_stock", "quantity": "10", "currency": "USD",
            }],
            "source": "broker_statement",
            "evidence_ref": "stmt-mon",
            "attested_at": "2026-03-31T00:50:00+08:00",
        }, expected_account="acct_us")
    )

    agent_calls = []

    class _SpyAgent:
        enabled = True

        def fetch_candidates(self, requests):
            agent_calls.append(list(requests))
            return {"status": "ok", "candidates": []}

    tue_0100_bj = _bj_utc(2026, 3, 31, 1, 0)  # Mon 13:00 EDT -> US regular market OPEN!

    # 1. nav-recover entrypoint -> not_due_market_open, 0 writes, 0 Agent calls
    svc = _make_recovery_service(
        env,
        price_table={},
        fx_rates={("USD", mon.isoformat()): "7.2"},
        agent_supplement_service=_SpyAgent(),
        now_utc=tue_0100_bj,
        run_date=date(2026, 3, 31),
    )
    rec_res = svc.recover_single_gap(
        account="acct_us", gap_date=mon, run_id="t6c-recover-open",
        calendar=env["calendar"], now_utc=tue_0100_bj,
        dry_run=False, confirm=True, automatic=True,
    )
    assert rec_res["success"] is False
    assert rec_res["status"] == "not_due_market_open"
    assert agent_calls == []
    assert env["storage"].get_nav_on_date("acct_us", mon) is None

    # 2. daily-job entrypoint at Tue 01:00 BJ -> not_due_market_open, 0 writes, 0 archival!
    job = DailyNavJobService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        calendar=env["calendar"],
        operation_state_store=env["op_store"],
        gap_recovery_service=svc,
    )
    job_res = job.run(
        nav_date=mon,
        run_date=date(2026, 3, 31),
        account="acct_us",
        dry_run=False,
        confirm=True,
        now_utc=tue_0100_bj,
        scheduled_morning=True,
    )
    assert job_res["items"][0]["status"] == "not_due_market_open"
    assert agent_calls == []
    assert env["storage"].get_nav_on_date("acct_us", mon) is None

    # 3. Same account at Tue 08:10 BJ (after US 16:15 EDT close!) passes target-mode gate cleanly
    tue_0810_bj = _bj_utc(2026, 3, 31, 8, 10)
    mode_open = classify_nav_target_mode(
        nav_date=mon, run_now_utc=tue_0100_bj, account="acct_us",
        account_holdings=[h_us], calendar=env["calendar"],
    )
    mode_closed = classify_nav_target_mode(
        nav_date=mon, run_now_utc=tue_0810_bj, account="acct_us",
        account_holdings=[h_us], calendar=env["calendar"],
    )
    assert mode_open["mode"] == "not_due_market_open"
    assert mode_closed["mode"] == "routine_current_capture"

    # 4. Hybrid account with Monday morning manual edit targeting Friday -> rejected from routine capture!
    h_futu = Holding(asset_id="00700", asset_name="腾讯", asset_type=AssetType.HK_STOCK, account="acct_hyb", broker="富途", quantity=100.0, currency="HKD")
    h_manual = Holding(asset_id="600519", asset_name="茅台", asset_type=AssetType.A_STOCK, account="acct_hyb", broker="手动券商", quantity=10.0, currency="CNY")
    mon_0820_bj = _bj_utc(2026, 3, 30, 8, 20)
    mode_hyb_edited = classify_nav_target_mode(
        nav_date=fri,
        run_now_utc=mon_0820_bj,
        account="acct_hyb",
        account_holdings=[h_futu, h_manual],
        account_meta={"account_type": "hybrid"},
        latest_non_futu_mutation_bj=_bj_utc(2026, 3, 30, 7, 30),  # Monday morning manual edit!
        calendar=env["calendar"],
        futu_profiles={"acct_hyb": {"host": "127.0.0.1"}},
        futu_capture_checker=lambda: {"verified": True},
    )
    assert mode_hyb_edited["mode"] == "historical_evidence_required"
    assert mode_hyb_edited["reason"] == "non_futu_post_close_mutation"

    # Without Monday morning manual edit -> routine capture allowed!
    mode_hyb_clean = classify_nav_target_mode(
        nav_date=fri,
        run_now_utc=mon_0820_bj,
        account="acct_hyb",
        account_holdings=[h_futu, h_manual],
        account_meta={"account_type": "hybrid"},
        latest_non_futu_mutation_bj=_bj_utc(2026, 3, 27, 14, 0),
        calendar=env["calendar"],
        futu_profiles={"acct_hyb": {"host": "127.0.0.1"}},
        futu_capture_checker=lambda: {"verified": True},
    )
    assert mode_hyb_clean["mode"] == "routine_current_capture"

    # Afternoon wake-up & explicit past date -> historical_evidence_required
    mode_afternoon = classify_nav_target_mode(
        nav_date=mon, run_now_utc=_bj_utc(2026, 3, 31, 14, 0), account="acct_us",
        account_holdings=[h_us], calendar=env["calendar"],
    )
    assert mode_afternoon["mode"] == "historical_evidence_required"
    assert mode_afternoon["reason"] == "outside_manual_routine_window"

    mode_explicit_old = classify_nav_target_mode(
        nav_date=fri, run_now_utc=tue_0810_bj, account="acct_us",
        account_holdings=[h_us], calendar=env["calendar"], is_explicit_date=True,
    )
    assert mode_explicit_old["mode"] == "historical_evidence_required"
    assert mode_explicit_old["reason"] == "explicit_historical_date"


def test_t6b_two_phase_morning_0858_wakeup_captures_b_before_0900_and_settles_after_0900(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """T6(b): 08:58 wakeup; Account A has multi-day prior gap whose recovery pushes wall clock
    past 09:05; Phase 1 captures & seals B BEFORE 09:00; Phase 2 recovers A AND settles B after 09:05!"""
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_a", "acct_b"])
    d0 = date(2026, 3, 18)  # Wed
    d1 = date(2026, 3, 19)  # Thu (A missing)
    d2 = date(2026, 3, 20)  # Fri (today's target on Mon 08:58!)
    mon_run = date(2026, 3, 23)

    h_a = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_a", broker="平安", quantity=1000.0, currency="CNY")
    h_b = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_b", broker="平安", quantity=2000.0, currency="CNY")
    p_cash = {"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}}

    _seed_initial_nav_and_snapshot(env, account="acct_a", init_date=d0, holdings=[h_a], prices=p_cash)
    _seed_initial_nav_and_snapshot(env, account="acct_b", init_date=d0, holdings=[h_b], prices=p_cash)
    _seed_initial_nav_and_snapshot(env, account="acct_b", init_date=d1, holdings=[h_b], prices=p_cash, finality_status="final", write_reason="canonical_daily_nav_job")

    # Enable auto-recovery on A & submit evidence for A's missing Thu
    env["op_store"].set_account_recovery_policy("acct_a", enabled=True, actor="test")
    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_a",
            "as_of": d1.isoformat(),
            "covered_brokers": ["平安"],
            "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "quantity": "1000", "currency": "CNY"}],
            "source": "stmt", "evidence_ref": "a-d1", "attested_at": "2026-03-23T08:00:00+08:00",
        }, expected_account="acct_a")
    )

    # Simulated clock: starts at 08:58 BJ (Phase 1 captures A & B before 09:00!),
    # advances to 09:06 BJ during Phase 2!
    clock_state = {"now": _bj_utc(2026, 3, 23, 8, 58)}
    call_count = {"n": 0}

    def _advancing_clock() -> datetime:
        call_count["n"] += 1
        # First 2 calls are Phase 1 for acct_a and acct_b (<09:00); subsequent calls (Phase 2) are past 09:00!
        if call_count["n"] > 2:
            clock_state["now"] = _bj_utc(2026, 3, 23, 9, 6)
        return clock_state["now"]

    rec_svc = _make_recovery_service(env, price_table={}, now_utc=_bj_utc(2026, 3, 23, 9, 6), run_date=mon_run)
    sync_calls: list[str] = []

    def _sync_runner(acct: str, dry_run: bool) -> dict[str, Any]:
        sync_calls.append(acct)
        if acct == "sync_only_fail":
            return {"success": False, "status": "futu_sync_failed", "error": "simulated sync error"}
        return {"success": True, "status": "synced", "account": acct}

    job = DailyNavJobService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        calendar=env["calendar"],
        valuation_evidence_store=env["val_evidence_store"],
        operation_state_store=env["op_store"],
        gap_recovery_service=rec_svc,
        futu_sync_runner=_sync_runner,
        now_utc_factory=_advancing_clock,
    )
    res = job.run(
        nav_date=d2,
        run_date=mon_run,
        accounts=["acct_a", "acct_b"],
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
        futu_sync_accounts=["sync_only_fail", "acct_b"],
    )
    # Sync-only failed account ran once, never wrote NAV, did NOT block acct_a or acct_b!
    assert sync_calls == ["sync_only_fail", "acct_b"]
    assert env["storage"].get_nav_on_date("sync_only_fail", d2) is None
    # Both acct_a (recovered d1 then settled d2) AND acct_b (settled d2 past 09:00 via Phase 1 ref!) succeeded!
    assert env["storage"].get_nav_on_date("acct_a", d1) is not None
    assert env["storage"].get_nav_on_date("acct_a", d2) is not None
    assert env["storage"].get_nav_on_date("acct_b", d2) is not None
    # Overall job marks partial because sync_only_fail failed, while both NAV accounts wrote cleanly
    assert res["sync_only_failures"]["sync_only_fail"]["success"] is False
    assert all(item["success"] is True for item in res["items"])


# ==============================================================================
# T8: auto_recovery=False + agent_supplement=True via real dry-run (0 writes)
# ==============================================================================

def test_t8_independent_agent_supplement_triggers_in_dry_run_with_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_ag"])
    d0 = date(2026, 3, 19)
    d1 = date(2026, 3, 20)

    h_stk = Holding(asset_id="600519", asset_name="茅台", asset_type=AssetType.A_STOCK, account="acct_ag", broker="平安", quantity=10.0, currency="CNY")
    _seed_initial_nav_and_snapshot(
        env, account="acct_ag", init_date=d0, holdings=[h_stk],
        prices={"600519": {"price": 100.0, "cny_price": 100.0, "currency": "CNY", "source": "synthetic"}},
    )
    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_ag",
            "as_of": d1.isoformat(),
            "covered_brokers": ["平安"],
            "holdings": [{"broker": "平安", "asset_id": "600519", "asset_name": "茅台", "asset_type": "a_stock", "quantity": "10", "currency": "CNY"}],
            "source": "stmt", "evidence_ref": "ag-d1", "attested_at": "2026-03-23T08:00:00+08:00",
        }, expected_account="acct_ag")
    )

    # Create local offline mock agent bridge script returning verified official SSE raw row
    bridge_script = tmp_path / "agent_bridge.py"
    bridge_script.write_text(
        """
import json, os, sys
req = json.loads(sys.stdin.read())
assert set(req.keys()) == {"schema_version", "items"}
item = req["items"][0]
assert set(item.keys()) == {"symbol", "market", "trade_date"}
assert "FEISHU_APP_SECRET" not in os.environ
assert "MINO_SQLITE_DB_PATH" not in os.environ
raw = json.dumps({"exchange": "SSE", "symbol": item["symbol"], "market": item["market"], "trade_date": item["trade_date"], "close": "115.00", "currency": "CNY", "adjustment_basis": "unadjusted"})
print(json.dumps({
    "status": "ok",
    "candidates": [{
        "symbol": item["symbol"],
        "market": item["market"],
        "trade_date": item["trade_date"],
        "source_url": "https://www.sse.com.cn/market/daily_close",
        "fetched_at": "2026-03-23T08:00:00Z",
        "format_kind": "exchange_official_json",
        "raw_payload": raw,
    }]
}))
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setenv("FEISHU_APP_SECRET", "top-secret-must-not-leak")
    agent_svc = AgentQuoteSupplementService(
        settings=AgentSupplementConfig(
            enabled=True,
            mode="command",
            command=("python3", str(bridge_script)),
            timeout_seconds=10,
        )
    )

    # auto_recovery_enabled is FALSE by default!
    assert env["op_store"].is_account_auto_recovery_enabled("acct_ag") is False

    # Build resolver with NO primary quotes so Agent supplement is required
    class _DisabledOpenD:
        enabled = False

    svc = _make_recovery_service(
        env,
        price_table={},
        opend_provider=_DisabledOpenD(),
        agent_supplement_service=agent_svc,
        now_utc=_bj_utc(2026, 3, 23, 8, 30),
        run_date=date(2026, 3, 23),
    )

    # Dry-run with auto_recovery=False, agent_supplement=True -> triggers Agent, returns preview nav=1.15, ZERO writes!
    preview = svc.recover_account(account="acct_ag", dry_run=True, confirm=False, automatic=False)
    assert preview["success"] is True
    assert preview["status"] == "dry_run"
    assert abs(preview["items"][0]["nav"] - 1.15) < 1e-4
    assert env["storage"].get_nav_on_date("acct_ag", d1) is None
    assert env["op_store"].list_open_nav_recovery_intents("acct_ag") == []


# ==============================================================================
# T9: Multi-batch auto-continuation (5 days = 2+2+1), mid-batch & between-batch revoke, sticky local disable
# ==============================================================================

def test_t9_auto_multi_batch_continuation_revocation_and_idempotency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_batch"])
    d0 = date(2026, 3, 13)  # Fri initial
    gaps = [
        date(2026, 3, 16),  # Mon
        date(2026, 3, 17),  # Tue
        date(2026, 3, 18),  # Wed
        date(2026, 3, 19),  # Thu
        date(2026, 3, 20),  # Fri
    ]
    run_mon = date(2026, 3, 23)

    h_cash = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_batch", broker="平安", quantity=1000.0, currency="CNY")
    _seed_initial_nav_and_snapshot(
        env, account="acct_batch", init_date=d0, holdings=[h_cash],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}},
    )
    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "window_change_declaration",
            "account": "acct_batch",
            "base_snapshot_date": d0.isoformat(),
            "end_date": gaps[-1].isoformat(),
            "covered_brokers": ["平安"],
            "no_position_changes": True,
            "events": [],
            "source": "stmt", "evidence_ref": "batch-5d", "attested_at": "2026-03-23T08:00:00+08:00",
        }, expected_account="acct_batch")
    )

    # Part A: Mid-batch revocation (disable right after day 1 inside batch 1 of size 2) -> stops BEFORE day 2!
    env["op_store"].set_account_recovery_policy("acct_batch", enabled=True, actor="test")
    svc = _make_recovery_service(
        env, price_table={}, max_days_per_batch=2,
        now_utc=_bj_utc(2026, 3, 23, 8, 30), run_date=run_mon,
    )

    def _revoke_after_first_gap(day_str, _res):
        if day_str == gaps[0].isoformat():
            env["op_store"].set_account_recovery_policy("acct_batch", enabled=False, actor="user_revoke")

    res_mid = svc.recover_account(
        account="acct_batch", dry_run=False, confirm=True, automatic=True,
        on_gap_complete=_revoke_after_first_gap,
    )
    assert res_mid["status"] == "stopped_authorization_revoked"
    assert res_mid["recovered_dates"] == [gaps[0].isoformat()]
    assert env["storage"].get_nav_on_date("acct_batch", gaps[0]) is not None  # Committed day 1 PRESERVED!
    assert env["storage"].get_nav_on_date("acct_batch", gaps[1]) is None      # Day 2 NOT started!

    # Sticky local disable overrides config.yaml: enabled=True across fresh OperationStateStore restart!
    env["cfg_map"]["nav.auto_recovery.accounts"] = {"acct_batch": {"enabled": True}}
    restarted_op_store = OperationStateStore(env["op_db_path"])
    assert restarted_op_store.is_account_auto_recovery_enabled("acct_batch") is False

    # Part B: Re-enable -> between-batch revocation after batch 1 (recovers gaps[1], gaps[2], stops before batch 2!)
    env["op_store"].set_account_recovery_policy("acct_batch", enabled=True, actor="user_reenable")

    def _revoke_after_batch1(batch_idx, _items):
        if batch_idx == 1:
            env["op_store"].set_account_recovery_policy("acct_batch", enabled=False, actor="user_revoke_between")

    res_between = svc.recover_account(
        account="acct_batch", dry_run=False, confirm=True, automatic=True,
        on_batch_complete=_revoke_after_batch1,
    )
    assert res_between["status"] == "stopped_authorization_revoked"
    assert res_between["batches_executed"] == 1
    assert res_between["recovered_dates"] == [gaps[1].isoformat(), gaps[2].isoformat()]
    assert env["storage"].get_nav_on_date("acct_batch", gaps[3]) is None

    # Part C: Re-enable with max_days_per_batch=1 -> auto-continues across 2 batches (gaps[3], gaps[4]) with ZERO manual confirmation!
    env["op_store"].set_account_recovery_policy("acct_batch", enabled=True, actor="user_reenable2")
    res_full = svc.recover_account(
        account="acct_batch", dry_run=False, confirm=True, automatic=True,
        max_days_per_batch=1,
    )
    assert res_full["success"] is True
    assert res_full["batches_executed"] == 2
    assert res_full["recovered_dates"] == [gaps[3].isoformat(), gaps[4].isoformat()]

    # Part D: Idempotency — rerunning produces zero duplicate writes & preserves all rows!
    res_idem = svc.recover_account(account="acct_batch", dry_run=False, confirm=True, automatic=True)
    assert res_idem["success"] is True
    assert res_idem["status"] == "healthy"
    assert res_idem["recovered_dates"] == []
    assert len(env["storage"].get_nav_history("acct_batch", days=999)) == 6


# ==============================================================================
# T11(e): consistent-recovery backup & restore includes historical_holdings_evidence/
# ==============================================================================

def test_t11e_consistent_recovery_backup_restores_historical_holdings_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_bak"])
    saved = env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_bak",
            "as_of": "2026-03-20",
            "covered_brokers": ["平安"],
            "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "quantity": "500", "currency": "CNY"}],
            "source": "stmt", "evidence_ref": "bak-001", "attested_at": "2026-03-21T08:00:00+08:00",
        }, expected_account="acct_bak")
    )

    bundle_dir = tmp_path / "backups" / "bundle1"
    backup_res = backup_consistent_recovery(
        out_dir=bundle_dir,
        data_dir=env["data_dir"],
        db_path=env["db_path"],
        operation_db_path=env["op_db_path"],
    )
    assert backup_res["success"] is True
    assert backup_res["verification"]["historical_holdings_evidence_count"] == 1

    restore_data = tmp_path / "restored_data"
    restore_res = restore_consistent_recovery(
        from_dir=bundle_dir,
        target_data_dir=restore_data,
        verify_only=False,
        confirm=True,
    )
    assert restore_res["success"] is True
    restored_store = HistoricalHoldingsEvidenceStore(restore_data / "historical_holdings_evidence")
    restored_items = restored_store.list_for_account("acct_bak")
    assert len(restored_items) == 1
    assert restored_items[0]["artifact_digest"] == saved["artifact_digest"]
