"""Round-2 independent review counterexample & real-boundary regression tests for #197.

Covers all 14 primary findings (01-14), unclosed cross-check items (03, 06, 07, 08, 10,
14, 15, 16, 18, 19, 20, 八项#3), and the OpenD socket guard multi-port union from
``docs/reviews/code-review-20261229-201109.md``.

All tests run strictly isolated (local SQLite, offline strict-signature fakes at outermost
boundaries only, zero real OpenD / Feishu / host scheduler / network access).
"""
from __future__ import annotations

from datetime import date, datetime, timezone, timedelta
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import plistlib
import socket
import sqlite3
from types import SimpleNamespace
from typing import Any, Mapping
import yaml

from fastapi.testclient import TestClient
import pytest

from src import config
from src.app.business_calendar_service import BusinessCalendarService
from src.app.daily_nav_job_service import DailyNavJobService
from src.app.futu_sync_evidence import (
    FUTU_HOLDINGS_DIGEST_VERSION,
    FutuSyncEvidenceStore,
    futu_holdings_digest,
)
from src.app.historical_nav_evidence_builder import (
    HistoricalHoldingsEvidenceStore,
    HistoricalNavEvidenceBuilder,
)
from src.app.nav_coverage_audit_service import NavCoverageAuditService
from src.app.nav_finality import NavWriteContext
from src.app.nav_gap_recovery_service import NavGapRecoveryService
from src.app.nav_valuation_evidence_service import (
    NavValuationEvidenceStore,
    _fetch_eastmoney_fund_nav,
)
from src.app.operation_state import OperationStateStore
from src.app.sync_status_service import SyncStatusService
from src.cli.admin_ops import cmd_daily_job, cmd_nav_recover
from src.cli.commands.account import _cmd_account_create, _render_account_mutation_table
from src.domain.cash_flow_contracts import CompletedCashFlowFacts
from src.domain.nav.holdings_evidence import (
    HoldingsEvidenceError,
    reconstruct_holdings_from_evidence,
    validate_historical_holdings_evidence_payload,
)
from src.domain.nav.quote_evidence import (
    RawSourceEvidence,
    TrustedAdapterBinding,
    evaluate_quote_consensus,
)
from src.domain.snapshot_contracts import SnapshotWriteAuthority
from src.feishu.repositories.nav_history_repository import NavHistoryRepository
from src.maintenance.schedule_manager import (
    CommandOutput,
    LINUX_NAV_SERVICE_UNIT,
    LINUX_NAV_TIMER_UNIT,
    MACOS_NAV_MORNING_LABEL,
    LaunchdBackend,
    MockSchedulerBackend,
    ScheduleManager,
    SystemdUserBackend,
    render_linux_user_nav_daily_units,
    render_macos_nav_morning_plist,
)
from src.models import AssetClass, AssetType, Holding
from src.portfolio import PortfolioManager
from src.pricing.historical.eastmoney_fund import EastmoneyHistoricalFundProvider
from src.pricing.historical.resolver import HistoricalQuoteResolver
from src.service.application import PortfolioService
from src.service.client import PortfolioServiceClient
from src.service.http import create_app
from src.storage.sqlite.backup import init_sqlite_storage
from src.storage.sqlite.storage import SqliteStorage
from src.web.config import NetworkPolicy, RateLimitConfig, WebSettings
from src.web.repository import WebRepository
from tests.test_web_login_ui import _PeerASGI


BJ = timezone(timedelta(hours=8))


def _bj_utc(y: int, m: int, d: int, hh: int = 8, mm: int = 30) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=BJ).astimezone(timezone.utc)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _StaticPriceFetcher:
    def __init__(self, prices: Mapping[str, dict[str, Any]], fx_rates: Mapping[str, float] | None = None):
        self._prices = {k: dict(v) for k, v in prices.items()}
        self._fx = dict(fx_rates or {"USDCNY": 7.2, "HKDCNY": 0.92})

    def fetch_batch(self, codes, **_kwargs):
        return {c: dict(self._prices[c]) for c in codes if c in self._prices}

    def get_exchange_rates(self, force_refresh: bool = False):
        return dict(self._fx)

    def fetch(self, code: str, asset_type=None, force_refresh: bool = False):
        return dict(self._prices.get(code) or {})


class _FakeHistoricalStockProvider:
    enabled = True

    def __init__(self, rows: Mapping[tuple[str, str], str], *, origin: str = "tencent_gtimg"):
        self._rows = dict(rows)
        self._origin = origin

    def fetch_daily_closes(self, *, holdings, nav_date: date):
        out = {}
        for h in holdings:
            key = (str(h.asset_id), nav_date.isoformat())
            if key in self._rows:
                val = Decimal(str(self._rows[key]))
                mkt = "US" if h.currency == "USD" else ("HK" if h.currency == "HKD" else "CN")
                out[str(h.asset_id)] = TrustedAdapterBinding(
                    adapter_id=self._origin,
                    symbol=str(h.asset_id),
                    market=mkt,
                    trade_date=nav_date,
                    close_price=val,
                    currency=str(h.currency),
                    adjustment_basis="unadjusted",
                    origin_vendor=self._origin,
                    raw_row_digest=_sha256(f"{self._origin}:{key}:{val}"),
                    retrieved_at=datetime.now(timezone.utc).isoformat(),
                    is_official_primary=False,
                )
        return out


class _FakeAgentSupplement:
    def __init__(self, cands_by_key: Mapping[tuple[str, str, str], list[RawSourceEvidence]]):
        self._cands = {k: list(v) for k, v in cands_by_key.items()}

    def supplement(self, items):
        found = {}
        for it in items:
            key = (str(it["symbol"]), str(it["market"]), str(it["trade_date"]))
            if key in self._cands:
                found[key] = list(self._cands[key])
        return SimpleNamespace(status="ok", candidates_by_key=found, guidance=None, reason=None)


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    accounts: list[str],
    *,
    extra_config: dict[str, Any] | None = None,
    prices: dict[str, dict[str, Any]] | None = None,
    fx_rates: dict[str, float] | None = None,
) -> dict[str, Any]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "portfolio.sqlite3"
    cfg_file = tmp_path / "config.yaml"
    cfg_dict: dict[str, Any] = {
        "storage": {"backend": "sqlite"},
        "data": {"dir": str(data_dir)},
        "nav": {"accounts": list(accounts), "start_year": 2026},
        "cash_flow": {"effects": {"cutover_date": "2025-12-01"}},
        "notifications": {"feishu": {"enabled": False}},
    }
    if extra_config:
        cfg_dict.update(extra_config)
    cfg_file.write_text(yaml.safe_dump(cfg_dict, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_DISABLE_HOST_SCHEDULER", "1")
    config.reload_config()

    cutover_date = str((cfg_dict.get("cash_flow") or {}).get("effects", {}).get("cutover_date") or "2025-12-01")
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date=cutover_date, confirm=True)
    storage = SqliteStorage(db_path=db_path)
    for acc in accounts:
        storage.accounts.create_account(account_id=acc, display_name=acc, nav_enabled=True, start_year=2026)

    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")
    pf = _StaticPriceFetcher(prices or {}, fx_rates=fx_rates)
    portfolio = PortfolioManager(storage=storage, price_fetcher=pf)
    calendar = BusinessCalendarService.from_static_exchange_calendar()
    return {
        "data_dir": data_dir,
        "db_path": db_path,
        "cfg_file": cfg_file,
        "storage": storage,
        "op_store": op_store,
        "price_fetcher": pf,
        "portfolio": portfolio,
        "calendar": calendar,
    }


def _make_web_settings(env: dict[str, Any], *, accounts: tuple[str, ...], state_dir: Path) -> WebSettings:
    state_dir.mkdir(parents=True, exist_ok=True)
    return WebSettings(
        network=NetworkPolicy("127.0.0.1", ["127.0.0.1/32", "::1/128"]),
        port=8799,
        state_dir=state_dir,
        auth_db_path=state_dir / "auth.sqlite3",
        data_dir=env["data_dir"],
        sqlite_db_path=env["db_path"],
        effects_db_path=env["data_dir"] / "cash_flow_effects.sqlite3",
        operation_state_db_path=env["data_dir"] / "mino_operation_state.sqlite3",
        visible_accounts=accounts,
        default_account=accounts[0],
        rate_limit=RateLimitConfig(),
        session_ttl_seconds=43200,
        api_base_url="http://127.0.0.1:8765",
    )


def _save_holdings_ev(store: HistoricalHoldingsEvidenceStore, payload: Mapping[str, Any]) -> dict[str, Any]:
    return store.save(store.prepare(payload))


def _resolve_pending_effects(env: dict[str, Any], account: str) -> None:
    effect_svc = env["portfolio"].nav_record_service._configured_effect_service()
    if effect_svc is not None:
        effect_svc.calendar = env["calendar"]
        effect_svc.initialize_fingerprints(account=account)
        effect_svc.scan(account=account)
        listed = effect_svc.list_effects(account=account)
        items = listed.get("effects") if isinstance(listed, dict) else listed
        for item in items or ():
            state = item.get("state")
            if state in {"pending", "pending_confirmation"}:
                effect_svc.record_only(item["effect_id"], confirm=True)


def _add_confirmed_cf(env: dict[str, Any], *, account: str, flow_date: date, amount: Decimal, broker: str = "平安"):
    facts = CompletedCashFlowFacts.build(
        flow_date=flow_date,
        account=account,
        broker=broker,
        amount=amount,
        currency="CNY",
        cny_amount=amount,
        exchange_rate=Decimal("1"),
        remark="test_deposit",
    )
    rec = env["storage"].add_cash_flow(facts)
    _resolve_pending_effects(env, account)
    return rec


def _seed_nav_day(
    env: dict[str, Any],
    *,
    account: str,
    nav_date: date,
    holdings: list[Holding],
    prices: dict[str, dict[str, Any]],
    finality_status: str = "initial",
    write_reason: str = "initial_seed",
    fx_rates: dict[str, str] | None = None,
):
    storage = env["storage"]
    portfolio = env["portfolio"]
    for h in holdings:
        storage.upsert_holding(h)
    # Backdate seeded holding + audit + account manual_snapshot rows to nav_date so seeded historical holdings do not look mutated today.
    with storage._conn_manager.write_transaction() as _conn:
        _conn.execute(
            "UPDATE holdings SET updated_at_utc = ? WHERE account = ?",
            (f"{nav_date.isoformat()}T00:00:00+00:00", account),
        )
        _conn.execute(
            "UPDATE holding_audit_log SET created_at_utc = ? WHERE account = ?",
            (f"{nav_date.isoformat()}T00:00:00+00:00", account),
        )
        _conn.execute(
            "UPDATE accounts SET manual_snapshot_at_utc = ? WHERE account_id = ?",
            (f"{nav_date.isoformat()}T00:00:00+00:00", account),
        )
    _resolve_pending_effects(env, account)
    normalized = portfolio.valuation_service.calculate_normalized_valuation(
        account=account,
        fetch_prices=False,
        holdings=holdings,
        price_snapshot=prices,
        valuation_fx=fx_rates,
        calendar=env["calendar"],
    )
    ds = portfolio.build_cash_flow_dataset(
        account=account,
        nav_date=nav_date,
        run_id=f"seed:{account}:{nav_date.isoformat()}",
        calendar=env["calendar"],
    )
    plan = portfolio.snapshot_service.plan_exact_set(
        account=account, as_of=nav_date.isoformat(), normalized_valuation=normalized
    )
    writer = {"final": "daily-nav-job", "initial": "init-nav", "manual": "nav-record"}[finality_status]
    auth = SnapshotWriteAuthority(
        account=account,
        as_of=nav_date.isoformat(),
        run_id=f"seed:{account}:{nav_date.isoformat()}",
        issuer=writer,
        overwrite_existing=False,
        confirmed=True,
        target_digest=plan.target_digest,
    )
    ctx = NavWriteContext(
        status=finality_status,
        writer=writer,
        write_reason=write_reason,
        nav_date=nav_date,
        run_id=auth.run_id,
        provenance={"mode": "seed"},
    )
    return portfolio.record_nav(
        account,
        valuation=normalized.to_portfolio_valuation(),
        normalized_valuation=normalized,
        nav_date=nav_date,
        persist=True,
        overwrite_existing=False,
        dry_run=False,
        run_id=auth.run_id,
        cash_flow_dataset=ds,
        nav_write_context=ctx,
        snapshot_write_authority=auth,
    )


# ==============================================================================
# Finding 01 + 原审 03: overwrite_existing cannot bypass historical/prior-gap gates,
# prior-gap audit fails closed, HTTP/CLI reject write clock overrides, pre_failed_futu_accounts wired
# ==============================================================================

def test_r2_f01_overwrite_and_prior_gap_audit_fail_closed_and_clock_override_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    h_cash = Holding(
        asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH,
        account="acct_a", broker="平安", quantity=1000.0, currency="CNY", asset_class=AssetClass.CASH,
    )
    h_cash_b = Holding(
        asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH,
        account="acct_b", broker="平安", quantity=2000.0, currency="CNY", asset_class=AssetClass.CASH,
    )
    env = _setup_env(tmp_path, monkeypatch, ["acct_a", "acct_b"])
    _seed_nav_day(env, account="acct_a", nav_date=date(2026, 3, 19), holdings=[h_cash], prices={})
    _seed_nav_day(env, account="acct_b", nav_date=date(2026, 3, 19), holdings=[h_cash_b], prices={})
    _seed_nav_day(env, account="acct_b", nav_date=date(2026, 3, 20), holdings=[h_cash_b], prices={}, finality_status="final")

    tue_0830 = _bj_utc(2026, 3, 24, 8, 30)
    service = PortfolioService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        now_utc_factory=lambda: tue_0830,
        run_date_factory=lambda: date(2026, 3, 24),
    )

    # 1a. overwrite_existing=True on blank past date 2026-03-20 MUST still be rejected!
    res_ow_old = service.run_daily_nav_job(
        accounts=["acct_a"],
        nav_date=date(2026, 3, 20),
        dry_run=False,
        confirm=True,
        overwrite_existing=True,
        calendar=env["calendar"],
    )
    assert res_ow_old["success"] is False
    assert res_ow_old["items"][0]["status"] == "historical_evidence_required"
    assert env["storage"].get_nav_on_date("acct_a", date(2026, 3, 20)) is None

    # 1b. overwrite_existing=True on 2026-03-23 while 2026-03-20 is missing MUST still block with blocked_by_prior_gap!
    res_ow_gap = service.run_daily_nav_job(
        accounts=["acct_a"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
        overwrite_existing=True,
        calendar=env["calendar"],
    )
    assert res_ow_gap["success"] is False
    assert res_ow_gap["items"][0]["status"] == "blocked_by_prior_gap"
    assert env["storage"].get_nav_on_date("acct_a", date(2026, 3, 23)) is None

    # 1c. Prior-gap audit exception MUST fail closed (never silently pass through to write!)
    job_svc = DailyNavJobService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        calendar=env["calendar"],
        now_utc_factory=lambda: tue_0830,
    )

    def _boom_audit(*_a, **_kw):
        raise RuntimeError("simulated_op_state_io_error")

    monkeypatch.setattr(NavCoverageAuditService, "audit_account_readonly", _boom_audit)
    res_boom = job_svc.run(
        accounts=["acct_b"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
    )
    assert res_boom["success"] is False
    assert res_boom["items"][0]["status"] == "prior_gap_audit_failed"
    assert env["storage"].get_nav_on_date("acct_b", date(2026, 3, 23)) is None
    monkeypatch.undo()

    # 1d. HTTP POST /daily-nav-job & /api/v1/nav/recover reject clock overrides when dry_run=False (422)
    client = TestClient(_PeerASGI(create_app(service=service), port=8765))
    r_job_422 = client.post("/daily-nav-job", json={
        "account": "acct_b", "nav_date": "2026-03-23", "dry_run": False, "confirm": True,
        "now_utc": tue_0830.isoformat(),
    })
    assert r_job_422.status_code == 422
    r_rec_422 = client.post("/api/v1/nav/recover", json={
        "account": "acct_a", "dry_run": False, "confirm": True, "run_date": "2026-03-24",
    })
    assert r_rec_422.status_code == 422

    # 1e. CLI cmd_daily_job & cmd_nav_recover refuse --now-utc / --run-date on formal writes!
    with pytest.raises(SystemExit, match="clock override"):
        cmd_daily_job(
            SimpleNamespace(
                account="acct_b", accounts=None, nav_date="2026-03-23", dry_run=False, write=True, confirm=True,
                overwrite=False, json=True, scheduled_morning=False, futu_sync_accounts=None,
                pre_failed_futu_accounts=None, now_utc=tue_0830.isoformat(), run_date=None,
                direct=True, no_service=True,
            ),
        )
    with pytest.raises(SystemExit, match="clock override"):
        cmd_nav_recover(
            SimpleNamespace(
                account="acct_a", dates=None, max_days_per_batch=None, dry_run=False, write=True, confirm=True,
                automatic=False, no_agent_supplement=False, json=True,
                now_utc=None, run_date="2026-03-24", direct=True, no_service=True,
            ),
        )

    # 1f. 原审 03: HTTP /daily-nav-job & PortfolioServiceClient forward pre_failed_futu_accounts
    #     isolating only the failed account while healthy acct_b completes!
    captured: dict[str, Any] = {}
    proxy_client = PortfolioServiceClient(base_url="http://127.0.0.1:8765")
    monkeypatch.setattr(
        proxy_client,
        "_request",
        lambda method, path, *, body=None, params=None: captured.update(body=body) or {"success": True},
    )
    proxy_client.daily_nav_job(
        accounts=["acct_a", "acct_b"],
        pre_failed_futu_accounts={"acct_a": "futu_sync_failed"},
    )
    assert captured["body"]["pre_failed_futu_accounts"] == {"acct_a": "futu_sync_failed"}

    r_iso = client.post("/daily-nav-job", json={
        "accounts": ["acct_a", "acct_b"],
        "nav_date": "2026-03-23",
        "dry_run": False,
        "confirm": True,
        "pre_failed_futu_accounts": {"acct_a": "futu_sync_timeout"},
    })
    assert r_iso.status_code == 200
    items_by_acct = {it["account"]: it for it in r_iso.json()["items"]}
    assert items_by_acct["acct_a"]["status"] == "futu_sync_failed"
    assert items_by_acct["acct_b"]["status"] == "written"
    assert env["storage"].get_nav_on_date("acct_b", date(2026, 3, 23)) is not None


# ==============================================================================
# Finding 02 + 原审 06: Broker-scoped dated_balance_snapshots & archived conflict/corruption
# ==============================================================================

def test_r2_f02_dated_balance_snapshot_broker_scoped_and_archived_evidence_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    base_holdings = [
        Holding(asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK, account="acct_m", broker="华泰", quantity=10.0, currency="CNY"),
        Holding(asset_id="CNY-CASH", asset_name="华泰现金", asset_type=AssetType.CASH, account="acct_m", broker="华泰", quantity=5000.0, currency="CNY"),
        Holding(asset_id="CNY-CASH", asset_name="平安现金", asset_type=AssetType.CASH, account="acct_m", broker="平安", quantity=8000.0, currency="CNY"),
    ]
    base_payload = {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "window_change_declaration",
        "account": "acct_m",
        "base_snapshot_date": "2026-03-19",
        "end_date": "2026-03-20",
        "covered_brokers": ["华泰", "平安"],
        "no_position_changes": False,
        "events": [{
            "effective_date": "2026-03-20",
            "broker": "华泰",
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "currency": "CNY",
            "quantity_delta": "2",
            "source": "broker_stmt",
            "evidence_ref": "ht-trade-1",
            "funding_settlement": {"funding_kind": "covered_by_dated_balance_snapshot"},
        }],
        "dated_balance_snapshots": {
            "2026-03-20": [{
                "broker": "华泰",
                "asset_id": "CNY-CASH",
                "asset_name": "华泰现金",
                "asset_type": "cash",
                "currency": "CNY",
                "quantity": "2000",
            }],
        },
        "source": "broker_stmt",
        "evidence_ref": "ev-broker-scoped",
        "attested_at": "2026-03-21T08:00:00+08:00",
    }

    # 2a. Only 华泰 balance is replaced; untouched 平安 cash (8000) MUST survive!
    rec = reconstruct_holdings_from_evidence(
        base_payload,
        account="acct_m",
        target_date=date(2026, 3, 20),
        required_brokers={"华泰", "平安"},
        base_snapshot_holdings=base_holdings,
    )
    by_key = {(h.broker, h.asset_id): Decimal(str(h.quantity)) for h in rec.holdings}
    assert by_key[("华泰", "600519")] == Decimal("12")
    assert by_key[("华泰", "CNY-CASH")] == Decimal("2000")
    assert by_key[("平安", "CNY-CASH")] == Decimal("8000")

    # 2b. Empty dated_balance_snapshots[day] = [] -> REJECTED!
    bad_empty = {**base_payload, "dated_balance_snapshots": {"2026-03-20": []}}
    with pytest.raises(HoldingsEvidenceError) as e1:
        validate_historical_holdings_evidence_payload(bad_empty, expected_account="acct_m")
    assert e1.value.code == "empty_dated_balance_snapshot"

    # 2c. Duplicate (broker, asset_id) in dated_balance_snapshots[day] -> REJECTED!
    bad_dup = {
        **base_payload,
        "dated_balance_snapshots": {
            "2026-03-20": [
                {"broker": "华泰", "asset_id": "CNY-CASH", "asset_name": "华泰现金", "asset_type": "cash", "currency": "CNY", "quantity": "2000"},
                {"broker": "华泰", "asset_id": "CNY-CASH", "asset_name": "华泰现金", "asset_type": "cash", "currency": "CNY", "quantity": "1500"},
            ]
        },
    }
    with pytest.raises(HoldingsEvidenceError) as e2:
        validate_historical_holdings_evidence_payload(bad_dup, expected_account="acct_m")
    assert e2.value.code == "duplicate_dated_balance_snapshot_entry"

    # 2d. Trading broker (华泰) omitted from dated_balance_snapshots[day] (only 平安 listed) -> REJECTED!
    bad_omit = {
        **base_payload,
        "dated_balance_snapshots": {
            "2026-03-20": [
                {"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "平安现金", "asset_type": "cash", "currency": "CNY", "quantity": "8000"},
            ]
        },
    }
    with pytest.raises(HoldingsEvidenceError) as e3:
        validate_historical_holdings_evidence_payload(bad_omit, expected_account="acct_m")
    assert e3.value.code == "incomplete_dated_balance_snapshot"

    # 2e. Explicit quantity='0' zeroes 华泰 cash while preserving 平安 cash!
    zero_ht = {
        **base_payload,
        "dated_balance_snapshots": {
            "2026-03-20": [
                {"broker": "华泰", "asset_id": "CNY-CASH", "asset_name": "华泰现金", "asset_type": "cash", "currency": "CNY", "quantity": "0"},
            ]
        },
    }
    rec_zero = reconstruct_holdings_from_evidence(
        zero_ht,
        account="acct_m",
        target_date=date(2026, 3, 20),
        required_brokers={"华泰", "平安"},
        base_snapshot_holdings=base_holdings,
    )
    by_key_z = {(h.broker, h.asset_id): Decimal(str(h.quantity)) for h in rec_zero.holdings}
    assert ("华泰", "CNY-CASH") not in by_key_z
    assert by_key_z[("平安", "CNY-CASH")] == Decimal("8000")

    # 2f & 2g. 原审 06: Archived valuation evidence vs conflicting submitted holdings evidence AND corrupted archive!
    env = _setup_env(tmp_path / "arch", monkeypatch, ["acct_arch"])
    h_c1 = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_arch", broker="平安", quantity=1000.0, currency="CNY")
    _seed_nav_day(env, account="acct_arch", nav_date=date(2026, 3, 19), holdings=[h_c1], prices={})

    ev_store = NavValuationEvidenceStore()
    arch_h_digest = _sha256("arch_1000_cny")
    norm = env["portfolio"].valuation_service.calculate_normalized_valuation(
        account="acct_arch",
        fetch_prices=False,
        holdings=[h_c1],
        price_snapshot={},
        holdings_provenance={"normalized_holdings_digest": arch_h_digest},
        calendar=env["calendar"],
    )
    ds = env["portfolio"].build_cash_flow_dataset(
        account="acct_arch", nav_date=date(2026, 3, 20), run_id="arch-1", calendar=env["calendar"],
    )
    prep = ev_store.prepare(
        account="acct_arch",
        nav_date=date(2026, 3, 20),
        source_run_id="arch-1",
        snapshot_time=_bj_utc(2026, 3, 21, 8, 20).isoformat(),
        holdings_digest=arch_h_digest,
        cash_flow_financial_fingerprint=ds.financial_fingerprint,
        source_effect_store_revision=ds.effect_store_revision,
        normalized_valuation=norm,
        preparation="daily_pending_prior_gap",
        captured_at=_bj_utc(2026, 3, 21, 8, 20).isoformat(),
        target_period_evidence={"fx_confirmation_fingerprint": ds.fx_confirmation_fingerprint},
    )
    saved_path = ev_store.save(prep)
    env["op_store"].record_nav_run_ledger_entry(
        run_id="arch-1",
        account="acct_arch",
        nav_date="2026-03-20",
        trigger_source="daily_job",
        status="blocked_by_prior_gap",
        valuation_ref=prep["valuation_ref"],
    )

    h_store = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_arch",
        "as_of": "2026-03-20",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "currency": "CNY", "quantity": "9999"}],
        "source": "stmt",
        "evidence_ref": "conflict-snap",
        "attested_at": "2026-03-21T09:00:00+08:00",
    })

    builder = HistoricalNavEvidenceBuilder(
        storage=env["storage"],
        portfolio=env["portfolio"],
        quote_resolver=HistoricalQuoteResolver(),
        holdings_evidence_store=h_store,
        valuation_evidence_store=ev_store,
        operation_state_store=env["op_store"],
    )
    res_conflict = builder.build(
        account="acct_arch",
        nav_date=date(2026, 3, 20),
        run_id="chk-conflict",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 21, 9, 30),
    )
    assert res_conflict.success is False
    assert res_conflict.error_code == "holdings_evidence_conflict"

    # Corrupt the archived JSON file -> MUST fail closed with archived_evidence_invalid (NEVER silent fallback!)
    saved_file = saved_path["path"] if isinstance(saved_path, dict) else saved_path
    Path(saved_file).write_text("{corrupt-json", encoding="utf-8")
    res_corrupt = builder.build(
        account="acct_arch",
        nav_date=date(2026, 3, 20),
        run_id="chk-corrupt",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 21, 9, 30),
    )
    assert res_corrupt.success is False
    assert res_corrupt.error_code == "archived_evidence_invalid"


# ==============================================================================
# Finding 03: Real PortfolioReadService.build_snapshot binds Futu capture FX & provenance
# ==============================================================================

def test_r2_f03_futu_phase1_real_build_snapshot_binds_capture_fx_and_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    h_usd = Holding(
        asset_id="USD-CASH", asset_name="美元现金", asset_type=AssetType.CASH,
        account="acct_fx", broker="富途", quantity=100.0, currency="USD", asset_class=AssetClass.CASH,
    )
    # Live PriceFetcher returns 7.50, while Futu capture receipt records 7.00!
    env = _setup_env(
        tmp_path,
        monkeypatch,
        ["acct_fx"],
        extra_config={
            "futu": {
                "profiles": {
                    "acct_fx": {
                        "host": "127.0.0.1",
                        "port": 11111,
                        "acc_id": "123456",
                        "trd_env": "REAL",
                        "trd_market": "US",
                    }
                }
            }
        },
        prices={"USD-CASH": {"price": 1.0, "cny_price": 7.50, "currency": "USD", "exchange_rate": 7.50, "source": "live_fx"}},
        fx_rates={"USDCNY": 7.50, "HKDCNY": 0.95},
    )
    _seed_nav_day(
        env,
        account="acct_fx",
        nav_date=date(2026, 3, 19),
        holdings=[h_usd],
        prices={"USD-CASH": {"price": 1.0, "cny_price": 7.0, "currency": "USD", "exchange_rate": 7.0, "source": "fx"}},
        fx_rates={"USDCNY": "7.00", "HKDCNY": "0.90"},
    )

    # Leave Fri 2026-03-20 missing -> Mon 2026-03-23 triggers Phase 1 blocked_by_prior_gap archival!
    ev_store = FutuSyncEvidenceStore()
    cap_time = _bj_utc(2026, 3, 24, 8, 20)
    ev_store.save(
        "acct_fx",
        "sync-fx-real",
        {
            "account": "acct_fx",
            "success": True,
            "source_snapshot_id": "snap-fx-real",
            "reconciliation": {
                "datasets": {
                    "pm.pending_asset": {"status": "trusted"},
                    "pm.total_assets": {"status": "trusted"},
                }
            },
            "cash_write": {
                "status": "verified",
                "snapshot_id": "snap-fx-real",
                "observed_at_utc": cap_time.isoformat(),
                "cash_read_started_at": cap_time.isoformat(),
                "fx": {"rates": {"USDCNY": "7.00", "HKDCNY": "0.90"}},
            },
            "holdings_digest": futu_holdings_digest([h_usd]),
            "holdings_digest_version": FUTU_HOLDINGS_DIGEST_VERSION,
        },
    )

    # Mock ONLY the outermost OpenD observation boundary so HoldingsReconciliationService never dials OpenD,
    # while REAL DailyNavJobService -> PortfolioReadService.build_snapshot -> ValuationService -> EvidenceStore run!
    from src.app.holdings_reconciliation_service import HoldingsReconciliationService

    monkeypatch.setattr(
        HoldingsReconciliationService,
        "_observe_futu",
        lambda _self, _acct: SimpleNamespace(
            source="futu",
            source_snapshot_id="snap-fx-real",
            observed_at_utc=cap_time.isoformat(),
            profile_fingerprint="prof-fp-1",
            account_fingerprint="acct-fp-1",
            positions=(),
        ),
    )

    job_svc = DailyNavJobService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        calendar=env["calendar"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 24, 8, 25),
    )
    res = job_svc.run(
        accounts=["acct_fx"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
    )
    item = res["items"][0]
    assert item["status"] == "blocked_by_prior_gap"
    val_ref = item.get("archived_valuation_ref") or item.get("valuation_ref")
    assert val_ref

    loaded = NavValuationEvidenceStore().load(val_ref, expected_account="acct_fx", expected_nav_date=date(2026, 3, 23))
    norm = loaded["normalized_valuation"]
    # 100 USD MUST be valued at capture FX 7.00 (= 700.00 CNY), NOT live PriceFetcher FX 7.50 (= 750.00 CNY)!
    assert norm.total_value == Decimal("700.00")
    tpe = loaded["artifact"]["target_period_evidence"]
    assert tpe["futu_fx_rates"]["USDCNY"] == "7.00"
    assert tpe["futu_capture"]["snapshot_id"] == "snap-fx-real"

    # Negative: capture receipt missing fx.rates -> fails closed (futu_capture_fx_missing, zero valuation_ref)!
    ev_store.save(
        "acct_fx",
        "sync-fx-missing",
        {
            "account": "acct_fx",
            "success": True,
            "source_snapshot_id": "snap-fx-missing",
            "reconciliation": {
                "datasets": {
                    "pm.pending_asset": {"status": "trusted"},
                    "pm.total_assets": {"status": "trusted"},
                }
            },
            "cash_write": {
                "status": "verified",
                "snapshot_id": "snap-fx-missing",
                "observed_at_utc": _bj_utc(2026, 3, 24, 8, 22).isoformat(),
                "cash_read_started_at": _bj_utc(2026, 3, 24, 8, 22).isoformat(),
            },
            "holdings_digest": futu_holdings_digest([h_usd]),
            "holdings_digest_version": FUTU_HOLDINGS_DIGEST_VERSION,
        },
    )
    res_miss = job_svc.run(
        accounts=["acct_fx"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
    )
    miss_item = res_miss["items"][0]
    assert miss_item.get("valuation_ref") is None
    assert miss_item.get("capture_status") == "futu_capture_fx_missing" or miss_item["status"] == "futu_capture_fx_missing"


# ==============================================================================
# Finding 04 + 原审 08: Scheduled morning Phase 2 resumes interrupted intent & propagates failure
# ==============================================================================

def test_r2_f04_scheduled_morning_phase2_resumes_interrupted_intent_and_propagates_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    h_cash = Holding(
        asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH,
        account="acct_res", broker="平安", quantity=1000.0, currency="CNY",
    )
    env = _setup_env(tmp_path, monkeypatch, ["acct_res"])
    _seed_nav_day(env, account="acct_res", nav_date=date(2026, 3, 19), holdings=[h_cash], prices={})
    # Existing final D3 on 2026-03-23, while D1 (2026-03-20) is missing
    _seed_nav_day(env, account="acct_res", nav_date=date(2026, 3, 23), holdings=[h_cash], prices={}, finality_status="final")

    # Submit holdings evidence for D1 (2026-03-20)
    h_store = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "window_change_declaration",
        "account": "acct_res",
        "base_snapshot_date": "2026-03-19",
        "end_date": "2026-03-23",
        "covered_brokers": ["平安"],
        "no_position_changes": True,
        "events": [],
        "source": "stmt",
        "evidence_ref": "ev-res-1",
        "attested_at": "2026-03-24T08:00:00+08:00",
    })

    # Simulate an interrupted recovery intent where target D1 WAS written (via atomic_supported=False crash right before downstream)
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
        now_utc_factory=lambda: _bj_utc(2026, 3, 24, 8, 30),
        run_date_factory=lambda: date(2026, 3, 24),
    )
    # Force non-atomic path + crash right after target D1 is committed (leaving open intent in 'applying')
    monkeypatch.setattr(env["storage"], "supports_atomic_nav_snapshot", False, raising=False)

    def _crash_after_target(_written):
        raise RuntimeError("simulated_crash_after_d1")

    r_crash = rec_svc.recover_single_gap(
        account="acct_res",
        gap_date=date(2026, 3, 20),
        run_id="crash-run",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False,
        confirm=True,
        after_target_hook=_crash_after_target,
    )
    assert r_crash["success"] is False
    assert len(env["op_store"].list_open_nav_recovery_intents("acct_res")) == 1
    monkeypatch.undo()

    # Run scheduled_morning WITHOUT authorization -> MUST NOT resume or close intent!
    job_svc = DailyNavJobService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        calendar=env["calendar"],
        gap_recovery_service=rec_svc,
        now_utc_factory=lambda: _bj_utc(2026, 3, 24, 8, 30),
    )
    res_unauth = job_svc.run(
        accounts=["acct_res"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
    )
    assert len(env["op_store"].list_open_nav_recovery_intents("acct_res")) == 1
    assert res_unauth["items"][0]["status"] == "skipped_existing_nav"

    # Enable authorization -> next scheduled_morning Phase 2 MUST automatically resume & close the open intent!
    env["op_store"].set_account_recovery_policy("acct_res", enabled=True, actor="user")
    res_auth = job_svc.run(
        accounts=["acct_res"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
    )
    assert res_auth["success"] is True
    assert env["op_store"].list_open_nav_recovery_intents("acct_res") == []
    assert res_auth["items"][0]["prior_recovery"]["intent_resolution"]["status"] == "resolved"

    # 原审 08: If prior_recovery fails on a skipped_existing_nav account, job MUST NOT report completed/success=True!
    def _fail_recover(*_a, **_kw):
        return {"success": False, "status": "blocked_by_open_intent"}

    monkeypatch.setattr(rec_svc, "recover_account", _fail_recover)
    # Seed a synthetic open intent so Phase 2 enters recover_account
    env["op_store"].create_nav_recovery_intent(
        intent_id="intent-fail-check",
        account="acct_res",
        gap_date="2026-03-20",
        plan_digest="d",
        valuation_ref="v",
        target_nav_digest="n",
        target_snapshot_digest="s",
        plan={},
        state="applying",
    )
    res_fail = job_svc.run(
        accounts=["acct_res"],
        nav_date=date(2026, 3, 23),
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
    )
    assert res_fail["success"] is False
    assert res_fail["status"] != "completed"


# ==============================================================================
# Finding 05 + 原审 07/10/18 + 八项#3: Multi-gap defers D3 rewrite, exact tolerance,
# atomic strict validation, target readback verify, quote conflict persisted to ledger
# ==============================================================================

def test_r2_f05_multi_gap_defers_downstream_and_strict_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    h_d0 = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_mg", broker="平安", quantity=1000.0, currency="CNY")
    h_d3 = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_mg", broker="平安", quantity=1500.0, currency="CNY")
    env = _setup_env(
        tmp_path,
        monkeypatch,
        ["acct_mg"],
        extra_config={"cash_flow": {"effects": {"cutover_date": "2026-04-01"}}},
    )
    # D0 = 03-19 (1000 CNY, shares=1000, nav=1.0)
    _seed_nav_day(env, account="acct_mg", nav_date=date(2026, 3, 19), holdings=[h_d0], prices={})
    # Deposit +550 CNY on D2 (2026-03-23) (exact 500.00 shares at nav=1.10!)
    _add_confirmed_cf(env, account="acct_mg", flow_date=date(2026, 3, 23), amount=Decimal("550"))
    # D3 = 03-24 (1550 CNY, existing final row)
    h_d3 = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_mg", broker="平安", quantity=1550.0, currency="CNY")
    d3_before = _seed_nav_day(env, account="acct_mg", nav_date=date(2026, 3, 24), holdings=[h_d3], prices={}, finality_status="final")

    # Submit holdings evidence ONLY for D1 (03-20), NOT yet for D2 (03-23)!
    h_store = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_mg",
        "as_of": "2026-03-20",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "currency": "CNY", "quantity": "1100"}],
        "source": "stmt",
        "evidence_ref": "ev-d1",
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

    # Recover D1 (03-20): D2 (03-23) is still unresolved -> D3 MUST NOT be rewritten yet!
    r_d1 = rec_svc.recover_single_gap(
        account="acct_mg",
        gap_date=date(2026, 3, 20),
        run_id="rec-d1",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert r_d1["success"] is True
    assert r_d1["downstream_deferred_by_later_gap"] is True
    assert r_d1["downstream_count"] == 0
    d3_mid = env["storage"].get_nav_on_date("acct_mg", date(2026, 3, 24))
    assert d3_mid.shares == d3_before.shares
    assert d3_mid.nav == d3_before.nav

    # Now supply D2 (03-23) evidence (1100 + 550 deposit = 1650 -> nav 1.10, shares = 1000 + 550/1.10 = 1500.00)
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_mg",
        "as_of": "2026-03-23",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "currency": "CNY", "quantity": "1650"}],
        "source": "stmt",
        "evidence_ref": "ev-d2",
        "attested_at": "2026-03-25T08:05:00+08:00",
    })
    r_d2 = rec_svc.recover_single_gap(
        account="acct_mg",
        gap_date=date(2026, 3, 23),
        run_id="rec-d2",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert r_d2["success"] is True
    assert r_d2["downstream_deferred_by_later_gap"] is False
    assert r_d2["downstream_dates"] == ["2026-03-24"]
    d3_after = env["storage"].get_nav_on_date("acct_mg", date(2026, 3, 24))
    d2_written = env["storage"].get_nav_on_date("acct_mg", date(2026, 3, 23))
    assert d3_after.shares == d2_written.shares  # Cleanly propagated from complete [D0, D1, D2] chain!

    # 八项#3: Exact 0.01 shares delta on a manual downstream row MUST be treated as manual override!
    env2 = _setup_env(tmp_path / "tol", monkeypatch, ["acct_tol"])
    _seed_nav_day(env2, account="acct_tol", nav_date=date(2026, 3, 19), holdings=[
        Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_tol", broker="平安", quantity=1000.0, currency="CNY"),
    ], prices={})
    d_man = _seed_nav_day(env2, account="acct_tol", nav_date=date(2026, 3, 23), holdings=[
        Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_tol", broker="平安", quantity=1000.0, currency="CNY"),
    ], prices={}, finality_status="manual", write_reason="manual_edit")
    # Perturb shares by exact 0.01 boundary
    env2["storage"].patch_nav_derived_fields(d_man.record_id, {"shares": 1000.01})
    h_store2 = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store2, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_tol",
        "as_of": "2026-03-20",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "currency": "CNY", "quantity": "1000"}],
        "source": "stmt",
        "evidence_ref": "ev-tol",
        "attested_at": "2026-03-24T08:00:00+08:00",
    })
    rec_tol = NavGapRecoveryService(
        storage=env2["storage"],
        portfolio=env2["portfolio"],
        operation_state_store=env2["op_store"],
        evidence_builder=HistoricalNavEvidenceBuilder(
            storage=env2["storage"],
            portfolio=env2["portfolio"],
            quote_resolver=HistoricalQuoteResolver(),
            holdings_evidence_store=h_store2,
            operation_state_store=env2["op_store"],
        ),
        calendar=env2["calendar"],
    )
    r_tol = rec_tol.recover_single_gap(
        account="acct_tol",
        gap_date=date(2026, 3, 20),
        run_id="tol-1",
        calendar=env2["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert r_tol["success"] is False
    assert r_tol["error_code"] == "downstream_manual_override_conflict"

    # 原审 07: persist_nav_snapshot_and_downstream_atomic rejects unconfirmed/invalid baseline!
    with pytest.raises(ValueError, match="expected_nav_baseline"):
        env2["storage"].persist_nav_snapshot_and_downstream_atomic(
            nav_record=d_man,
            complete_details={},
            plan=SimpleNamespace(),  # type: ignore[arg-type]
            authority=SimpleNamespace(),  # type: ignore[arg-type]
            expected_nav_baseline={"exists": "yes"},
            downstream_patches=[],
        )

    # 原审 10: quote_source_conflict persists conflicting source details into nav_run_ledger!
    env3 = _setup_env(tmp_path / "qconf", monkeypatch, ["acct_qc"])
    h_st = Holding(asset_id="600519", asset_name="贵州茅台", asset_type=AssetType.A_STOCK, account="acct_qc", broker="平安", quantity=10.0, currency="CNY")
    _seed_nav_day(env3, account="acct_qc", nav_date=date(2026, 3, 19), holdings=[h_st], prices={"600519": {"price": 1500.0, "cny_price": 1500.0, "currency": "CNY", "source": "seed"}})
    h_store3 = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store3, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_qc",
        "as_of": "2026-03-20",
        "covered_brokers": ["平安"],
        "holdings": [{"broker": "平安", "asset_id": "600519", "asset_name": "贵州茅台", "asset_type": "a_stock", "currency": "CNY", "quantity": "10"}],
        "source": "stmt",
        "evidence_ref": "ev-qc",
        "attested_at": "2026-03-21T08:00:00+08:00",
    })
    raw_qc_1 = json.dumps({
        "symbol": "600519", "market": "CN", "trade_date": "2026-03-20",
        "close": "1500.00", "currency": "CNY", "adjustment_basis": "unadjusted",
        "origin_vendor": "wind",
    })
    raw_qc_2 = json.dumps({
        "symbol": "600519", "market": "CN", "trade_date": "2026-03-20",
        "close": "1500.01", "currency": "CNY", "adjustment_basis": "unadjusted",
        "origin_vendor": "factset",
    })
    resolver_qc = HistoricalQuoteResolver(
        agent_supplement_service=_FakeAgentSupplement({
            ("600519", "CN", "2026-03-20"): [
                RawSourceEvidence(source_url="https://api.wind.com.cn/600519", fetched_at="2026-03-21T08:00:00Z", format_kind="vendor_json", raw_payload=raw_qc_1),
                RawSourceEvidence(source_url="https://api.factset.com/600519", fetched_at="2026-03-21T08:00:00Z", format_kind="vendor_json", raw_payload=raw_qc_2),
            ]
        }),
    )
    rec_qc = NavGapRecoveryService(
        storage=env3["storage"],
        portfolio=env3["portfolio"],
        operation_state_store=env3["op_store"],
        evidence_builder=HistoricalNavEvidenceBuilder(
            storage=env3["storage"],
            portfolio=env3["portfolio"],
            quote_resolver=resolver_qc,
            holdings_evidence_store=h_store3,
            operation_state_store=env3["op_store"],
        ),
        calendar=env3["calendar"],
    )
    r_qc = rec_qc.recover_single_gap(
        account="acct_qc",
        gap_date=date(2026, 3, 20),
        run_id="qc-run",
        calendar=env3["calendar"],
        now_utc=_bj_utc(2026, 3, 21, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert r_qc["error_code"] == "quote_source_conflict"
    ledger_rows = env3["op_store"].list_nav_run_ledger("acct_qc")
    assert ledger_rows[0]["error_code"] == "quote_source_conflict"
    assert "1500.00" in (ledger_rows[0]["error_message"] or "")
    assert "1500.01" in (ledger_rows[0]["error_message"] or "")


# ==============================================================================
# Finding 06 + 原审 14: Real FeishuClient.list_records signature & corrupt details fail-closed
# ==============================================================================

def test_r2_f06_feishu_real_list_records_signature_and_sqlite_corrupt_details_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Strict offline fake matching real FeishuClient.list_records(table_id, filter_str=None, field_names=None)
    class _StrictFeishuClient:
        def __init__(self, rows_provider):
            self._rows_provider = rows_provider
            self.updated = []

        def list_records(self, table_id: str, filter_str=None, field_names=None):
            assert table_id == "nav_history", f"bad table_id={table_id!r}"
            return self._rows_provider()

        def update_record(self, table_id: str, record_id: str, fields: dict):
            assert table_id == "nav_history"
            self.updated.append((record_id, fields))

    state = {"rows": [{
        "record_id": "rec-v2",
        "fields": {"details": json.dumps({"evidence_version": "v2", "snapshot_status": "complete", "finality": {"status": "final"}})},
    }]}
    fake_client = _StrictFeishuClient(lambda: state["rows"])

    class _FakeFeishuStorage:
        def __init__(self):
            self.client = fake_client
            self._nav_index_loaded_accounts = set()
            self._nav_index_mem_cache = {}

        def _quantize_nav(self, v):
            return v

        def _quantize_money(self, v):
            return v

        def _quantize_weight(self, v):
            return v

        def _to_feishu_fields(self, normalized, table_name, preserve_none=True):
            return dict(normalized)

    repo = NavHistoryRepository(_FakeFeishuStorage())

    # 6a. Real contract succeeds when protected v2 keys are preserved verbatim
    res_ok = repo.patch_nav_maintenance_fields(
        "rec-v2",
        {"details": {"state": "value", "value": {
            "evidence_version": "v2", "snapshot_status": "complete",
            "finality": {"status": "final"}, "maintenance_note": "recalculated",
        }}},
        dry_run=False,
    )
    assert res_ok["record_id"] == "rec-v2"
    assert len(fake_client.updated) == 1

    # 6b. Deleting/altering protected v2 evidence -> ValueError!
    with pytest.raises(ValueError, match="protected evidence"):
        repo.patch_nav_maintenance_fields(
            "rec-v2",
            {"details": {"state": "value", "value": {"maintenance_note": "wiped"}}},
            dry_run=False,
        )

    # 6c. Non-list response from list_records -> RuntimeError (NEVER bypassed!)
    state["rows"] = None  # type: ignore[assignment]
    with pytest.raises(RuntimeError, match="expected list"):
        repo.patch_nav_maintenance_fields(
            "rec-v2",
            {"details": {"state": "value", "value": {"note": "x"}}},
            dry_run=False,
        )

    # 6d. Non-dict JSON in Feishu baseline details -> ValueError (NEVER coerced to {}!)
    state["rows"] = [{"record_id": "rec-v2", "fields": {"details": "[1, 2, 3]"}}]
    with pytest.raises(ValueError, match="must be an object"):
        repo.patch_nav_maintenance_fields(
            "rec-v2",
            {"details": {"state": "value", "value": {"note": "x"}}},
            dry_run=False,
        )

    # 6e. 原审 14: SQLite corrupt or non-dict details_json -> ValueError (NEVER coerced to {}!)
    env = _setup_env(tmp_path, monkeypatch, ["acct_sql"])
    h = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_sql", broker="平安", quantity=1000.0, currency="CNY")
    seeded = _seed_nav_day(env, account="acct_sql", nav_date=date(2026, 3, 19), holdings=[h], prices={})
    conn = sqlite3.connect(env["db_path"])
    try:
        conn.execute("UPDATE nav_history SET details_json = '{corrupt' WHERE record_id = ?", (seeded.record_id,))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="corrupt baseline NAV details_json"):
        env["storage"].patch_nav_maintenance_fields(
            seeded.record_id,
            {"details": {"state": "value", "value": {"note": "attempt"}}},
            dry_run=False,
        )
    conn = sqlite3.connect(env["db_path"])
    try:
        conn.execute("UPDATE nav_history SET details_json = '[1,2]' WHERE record_id = ?", (seeded.record_id,))
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(ValueError, match="must be a JSON object"):
        env["storage"].patch_nav_maintenance_fields(
            seeded.record_id,
            {"details": {"state": "value", "value": {"note": "attempt"}}},
            dry_run=False,
        )


# ==============================================================================
# Finding 07 + 原审 16: Mixed dedup identifiers, no outer price_scale_note, no wrapper-only official
# ==============================================================================

def test_r2_f07_quote_dedup_mixed_identifiers_and_no_outer_scale_or_wrapper_official():
    target_date = date(2026, 12, 28)

    # 7a. Same upstream_record_id on two different hosts/vendors where B adds raw_table_digest -> deduplicated to 1!
    raw_a = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
        "origin_vendor": "refinitiv", "upstream_record_id": "REC-SHARED-777",
    })
    raw_b = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
        "origin_vendor": "factset", "upstream_record_id": "REC-SHARED-777",
        "raw_table_digest": "tbl-extra-999",
    })
    res_dup = evaluate_quote_consensus(
        [
            RawSourceEvidence(source_url="https://api.lseg.com/q", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=raw_a),
            RawSourceEvidence(source_url="https://api.factset.com/q", fetched_at="2026-12-29T01:00:00Z", format_kind="vendor_json", raw_payload=raw_b),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_dup.status == "insufficient_independent_sources"
    assert len(res_dup.accepted_votes) == 1

    # 7b. Outer price_scale_note="sub_tick_unrounded" CANNOT relax rounding when raw row omits it!
    row_sub = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.004", "currency": "USD", "adjustment_basis": "unadjusted",
        "origin_vendor": "refinitiv",
    })
    row_std = json.dumps({
        "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
        "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
        "origin_vendor": "factset",
    })
    res_scale = evaluate_quote_consensus(
        [
            RawSourceEvidence(
                source_url="https://api.lseg.com/q", fetched_at="2026-12-29T01:00:00Z",
                format_kind="vendor_json", raw_payload=row_sub, price_scale_note="sub_tick_unrounded",
            ),
            RawSourceEvidence(
                source_url="https://api.factset.com/q", fetched_at="2026-12-29T01:00:00Z",
                format_kind="vendor_json", raw_payload=row_std,
            ),
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_scale.status == "quote_source_conflict"

    # 7c. Top-level wrapper-only exchange/publisher CANNOT grant verified official primary status!
    wrapped_official = json.dumps({
        "exchange": "NASDAQ",
        "rows": [{
            "symbol": "AAPL", "market": "US", "trade_date": "2026-12-28",
            "close": "200.00", "currency": "USD", "adjustment_basis": "unadjusted",
        }],
    })
    res_wrap = evaluate_quote_consensus(
        [
            RawSourceEvidence(
                source_url="https://www.nasdaq.com/api/quote/AAPL",
                fetched_at="2026-12-29T01:00:00Z",
                format_kind="exchange_official_json",
                raw_payload=wrapped_official,
                claimed_official=True,
            )
        ],
        target_symbol="AAPL",
        target_market="US",
        target_date=target_date,
        expected_currency="USD",
    )
    assert res_wrap.status == "invalid_candidates"
    assert res_wrap.rejected_candidates[0]["reason"] == "unverified_official_claim"


# ==============================================================================
# Finding 08: Option close end-to-end Resolver -> Builder -> ValuationService + fact_date check
# ==============================================================================

def test_r2_f08_option_close_end_to_end_and_fact_date_enforcement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_env(tmp_path, monkeypatch, ["acct_opt"])
    h_opt = Holding(
        asset_id="US.AAPL261231C200000",
        asset_name="AAPL Call",
        asset_type=AssetType.OPTION,
        account="acct_opt",
        broker="富途",
        quantity=2.0,
        currency="USD",
        contract_multiplier=100,
    )
    _seed_nav_day(
        env,
        account="acct_opt",
        nav_date=date(2026, 3, 19),
        holdings=[h_opt],
        prices={"US.AAPL261231C200000": {"price": "5.00", "cny_price": "36.00", "currency": "USD", "source": "futu_opend_option_close", "fact_date": "2026-03-19"}},
        fx_rates={"USDCNY": "7.20"},
    )
    h_store = HistoricalHoldingsEvidenceStore()
    _save_holdings_ev(h_store, {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "dated_full_snapshot",
        "account": "acct_opt",
        "as_of": "2026-03-20",
        "covered_brokers": ["富途"],
        "holdings": [{
            "broker": "富途", "asset_id": "US.AAPL261231C200000", "asset_name": "AAPL Call",
            "asset_type": "option", "currency": "USD", "quantity": "2", "contract_multiplier": 100,
        }],
        "source": "stmt",
        "evidence_ref": "ev-opt-1",
        "attested_at": "2026-03-21T08:00:00+08:00",
    })

    # 8a. Dual-source option close (OpenD + independent Agent source) on exact 2026-03-20 -> full ValuationService pass!
    opt_raw_2nd = json.dumps({
        "symbol": "AAPL261231C200000", "market": "US", "trade_date": "2026-03-20",
        "close": "6.50", "currency": "USD", "adjustment_basis": "unadjusted",
        "instrument_type": "option",
        "origin_vendor": "factset",
    })
    resolver_ok = HistoricalQuoteResolver(
        option_close_fetcher=lambda syms, fdate, require_exact_code=True: {
            "US.AAPL261231C200000": {"price": "6.50", "fact_date": fdate.isoformat()}
        },
        agent_supplement_service=_FakeAgentSupplement({
            ("AAPL261231C200000", "US", "2026-03-20"): [
                RawSourceEvidence(
                    source_url="https://api.factset.com/options/aapl",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="vendor_json",
                    raw_payload=opt_raw_2nd,
                )
            ]
        }),
    )
    builder_ok = HistoricalNavEvidenceBuilder(
        storage=env["storage"],
        portfolio=env["portfolio"],
        quote_resolver=resolver_ok,
        holdings_evidence_store=h_store,
        operation_state_store=env["op_store"],
    )
    built_ok = builder_ok.build(
        account="acct_opt",
        nav_date=date(2026, 3, 20),
        run_id="opt-ok-1",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 21, 8, 30),
        explicit_fx_rates={"USDCNY": "7.20"},
    )
    assert built_ok.success is True
    # 2 contracts * 100 multiplier * 6.50 USD * 7.20 USDCNY = 9360.00 CNY!
    assert built_ok.normalized_valuation.total_value == Decimal("9360.00")
    assert built_ok.quote_resolution.prices["US.AAPL261231C200000"]["source"] == "historical_verified_option_close"

    # 8b. Prior-day fact_date (D-1 = 2026-03-19) returned by option close -> MUST NOT be rewritten to D (2026-03-20)!
    #     Use a date where US market was closed on 2026-04-03 (Good Friday) while CN/HK/US business day check runs:
    #     OR directly simulate fetch_option_closes returning fact_date=2026-03-19 for target 2026-03-20!
    import src.app.nav_valuation_evidence_service as nves
    monkeypatch.setattr(
        nves,
        "fetch_option_closes",
        lambda *_a, **_kw: {
            "US.AAPL261231C200000": {
                "code": "US.AAPL261231C200000", "price": "6.50", "currency": "USD",
                "fact_date": "2026-03-19", "source": "futu_opend_option_close",
            }
        },
    )
    res_stale = resolver_ok.resolve(
        [h_opt],
        nav_date=date(2026, 3, 20),
        valuation_as_of=_bj_utc(2026, 3, 21, 8, 30).isoformat(),
        explicit_fx_rates={"USDCNY": "7.20"},
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 21, 8, 30),
    )
    # With OpenD rejected for trade_date_mismatch (2026-03-19 != 2026-03-20), only 1 non-official source remains -> FAIL!
    assert res_stale.success is False
    assert res_stale.missing_quotes[0]["code"] == "US.AAPL261231C200000"


# ==============================================================================
# Finding 09: OTC Fund NAV requires exact fact_date == nav_date AND multi-source consensus
# ==============================================================================

def test_r2_f09_otc_fund_nav_exact_date_and_multi_source_consensus(monkeypatch: pytest.MonkeyPatch):
    # 9a. _fetch_eastmoney_fund_nav rejects D-1 fallback when exact nav_date is absent!
    import requests

    class _D1OnlyResp:
        @staticmethod
        def raise_for_status():
            return None

        @staticmethod
        def json():
            return {"Data": {"LSJZList": [{"FSRQ": "2026-03-19", "DWJZ": "1.2345"}]}}

    monkeypatch.setattr(requests, "get", lambda *_a, **_kw: _D1OnlyResp())
    with pytest.raises(ValueError, match="no exact fund NAV"):
        _fetch_eastmoney_fund_nav("007722", date(2026, 3, 20))

    # 9b. EastmoneyHistoricalFundProvider rejects fact_date != nav_date!
    prov_d1 = EastmoneyHistoricalFundProvider(loader=lambda code, d: {"fact_date": "2026-03-19", "price": "1.2345"})
    b, fdate, err = prov_d1.fetch_fund_nav(code="007722", nav_date=date(2026, 3, 20))
    assert b is None and err == "eastmoney_fact_date_mismatch"

    # 9c. Single non-official Eastmoney on exact date -> MUST FAIL (insufficient_independent_sources)!
    h_fund = Holding(
        asset_id="007722", asset_name="测试基金", asset_type=AssetType.OTC_FUND,
        account="acct_f", broker="支付宝", quantity=1000.0, currency="CNY",
    )
    prov_exact = EastmoneyHistoricalFundProvider(loader=lambda code, d: {"fact_date": d.isoformat(), "price": "1.2345"})
    resolver_single = HistoricalQuoteResolver(fund_provider=prov_exact)
    res_single = resolver_single.resolve(
        [h_fund],
        nav_date=date(2026, 3, 20),
        valuation_as_of=_bj_utc(2026, 3, 21, 8, 30).isoformat(),
        allow_agent_supplement=False,
    )
    assert res_single.success is False
    assert res_single.missing_quotes[0]["code"] == "007722"

    # 9d. Eastmoney + independent 2nd source agreeing at 1.2345 -> ACCEPTED!
    raw_wind_ok = json.dumps({
        "symbol": "007722", "market": "CN", "trade_date": "2026-03-20",
        "unit_nav": "1.2345", "currency": "CNY", "adjustment_basis": "unadjusted",
        "instrument_type": "otc_fund",
        "origin_vendor": "wind",
    })
    resolver_dual = HistoricalQuoteResolver(
        fund_provider=prov_exact,
        agent_supplement_service=_FakeAgentSupplement({
            ("007722", "CN", "2026-03-20"): [
                RawSourceEvidence(
                    source_url="https://api.wind.com.cn/funds/007722",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="fund_nav_json",
                    raw_payload=raw_wind_ok,
                )
            ]
        }),
    )
    res_dual = resolver_dual.resolve(
        [h_fund],
        nav_date=date(2026, 3, 20),
        valuation_as_of=_bj_utc(2026, 3, 21, 8, 30).isoformat(),
    )
    assert res_dual.success is True
    assert Decimal(str(res_dual.prices["007722"]["price"])) == Decimal("1.2345")

    # 9e. 4-dp conflict (1.2345 vs 1.2346) -> quote_source_conflict!
    raw_wind_diff = json.dumps({
        "symbol": "007722", "market": "CN", "trade_date": "2026-03-20",
        "unit_nav": "1.2346", "currency": "CNY", "adjustment_basis": "unadjusted",
        "instrument_type": "otc_fund",
        "origin_vendor": "wind",
    })
    resolver_conf = HistoricalQuoteResolver(
        fund_provider=prov_exact,
        agent_supplement_service=_FakeAgentSupplement({
            ("007722", "CN", "2026-03-20"): [
                RawSourceEvidence(
                    source_url="https://api.wind.com.cn/funds/007722",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="fund_nav_json",
                    raw_payload=raw_wind_diff,
                )
            ]
        }),
    )
    res_conf = resolver_conf.resolve(
        [h_fund],
        nav_date=date(2026, 3, 20),
        valuation_as_of=_bj_utc(2026, 3, 21, 8, 30).isoformat(),
    )
    assert res_conf.success is False
    assert len(res_conf.conflicts) == 1


# ==============================================================================
# Finding 10 + 原审 19: Scheduler probe validates target/config/trigger & config write failure stops enable
# ==============================================================================

def test_r2_f10_schedule_probe_validates_target_and_config_write_fail_stops_enable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    app_a = tmp_path / "app_a"
    app_b = tmp_path / "app_b"
    cfg_a = tmp_path / "cfg_a.yaml"
    data_a = tmp_path / "data_a"

    # 10a. Active macOS launchd plist pointing to WRONG app_dir (app_b instead of app_a) -> registered_broken!
    la_dir = tmp_path / "la"
    la_dir.mkdir()
    wrong_plist = render_macos_nav_morning_plist(
        app_dir=app_b, config_file=cfg_a, data_dir=data_a, reports_dir=tmp_path / "rep", log_dir=tmp_path / "log",
    )
    (la_dir / f"{MACOS_NAV_MORNING_LABEL}.plist").write_bytes(wrong_plist)

    def _loaded_launchctl(argv):
        if argv[1] == "print-disabled":
            return CommandOutput(0, stdout="{}\n")
        return CommandOutput(0, stdout="state = waiting\n")

    mac_be = LaunchdBackend(
        launch_agents_dir=la_dir,
        command_runner=_loaded_launchctl,
        uid=501,
        host="mac",
        expected_app_dir=app_a,
        expected_config_file=cfg_a,
        expected_data_dir=data_a,
    )
    p_mac = mac_be.probe()
    assert p_mac.state == "registered_broken"
    assert p_mac.enabled is False
    assert "mismatch" in (p_mac.error or "")

    # Missing StartCalendarInterval -> registered_broken!
    no_trig_obj = plistlib.loads(render_macos_nav_morning_plist(
        app_dir=app_a, config_file=cfg_a, data_dir=data_a, reports_dir=tmp_path / "rep", log_dir=tmp_path / "log",
    ))
    no_trig_obj.pop("StartCalendarInterval", None)
    (la_dir / f"{MACOS_NAV_MORNING_LABEL}.plist").write_bytes(plistlib.dumps(no_trig_obj))
    p_mac_notrig = mac_be.probe()
    assert p_mac_notrig.state == "registered_broken"
    assert "StartCalendarInterval" in (p_mac_notrig.error or "")

    # 10b. Active Linux systemd --user units pointing to WRONG data_dir -> registered_broken!
    sd_dir = tmp_path / "sd"
    sd_dir.mkdir()
    units = render_linux_user_nav_daily_units(
        app_dir=app_a, config_file=cfg_a, data_dir=tmp_path / "wrong_data", reports_dir=tmp_path / "rep",
    )
    (sd_dir / LINUX_NAV_SERVICE_UNIT).write_text(units[LINUX_NAV_SERVICE_UNIT], encoding="utf-8")
    (sd_dir / LINUX_NAV_TIMER_UNIT).write_text(units[LINUX_NAV_TIMER_UNIT], encoding="utf-8")

    def _active_systemctl(argv):
        if "is-enabled" in argv:
            return CommandOutput(0, stdout="enabled\n")
        if "is-active" in argv:
            return CommandOutput(0, stdout="active\n")
        return CommandOutput(0)

    lin_be = SystemdUserBackend(
        systemd_dir=sd_dir,
        command_runner=_active_systemctl,
        host="linux",
        expected_app_dir=app_a,
        expected_config_file=cfg_a,
        expected_data_dir=data_a,
    )
    p_lin = lin_be.probe()
    assert p_lin.state == "registered_broken"
    assert p_lin.enabled is False
    assert "MINO_DATA_DIR" in (p_lin.error or "")

    # 10c. 原审 19: config_write_failed MUST NOT call backend.enable_daily_nav() or claim enabled!
    import src.maintenance.schedule_manager as sm_mod

    monkeypatch.setattr(
        sm_mod,
        "_check_and_maybe_register_nav_accounts",
        lambda **_kw: {"scope_action": "config_write_failed", "scope_warning": "read-only filesystem"},
    )
    mock_be = MockSchedulerBackend(state="unconfigured")
    mgr = ScheduleManager(backend=mock_be, operation_state_store=OperationStateStore(tmp_path / "op10.sqlite3"))
    res_cfg_fail = mgr.ensure_daily_nav_schedule_on_first_account(
        account_id="acct_ro",
        nav_enabled=True,
        is_first_nav_eligible_account=True,
        config_file=cfg_a,
    )
    assert res_cfg_fail["action"] == "config_write_failed"
    assert mock_be.enable_calls == 0


# ==============================================================================
# Finding 11: SyncStatusService on trading weekday (no Feishu, custom OpenD port)
# returns real nav_coverage_summary with ZERO OpenD socket attempts, and surfaces read error
# ==============================================================================

def test_r2_f11_sync_status_trading_weekday_zero_opend_and_error_surfaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Tuesday 2026-03-24 is a confirmed trading weekday! Configure custom OpenD port 11199 in config.yaml
    # WITHOUT any futu.profiles or Feishu -> MUST NEVER touch OpenD!
    env = _setup_env(
        tmp_path,
        monkeypatch,
        ["acct_wd"],
        extra_config={"futu": {"opend": {"host": "127.0.0.1", "port": 11199}}},
    )
    h = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_wd", broker="平安", quantity=1000.0, currency="CNY")
    _seed_nav_day(env, account="acct_wd", nav_date=date(2026, 3, 19), holdings=[h], prices={})

    guard_log = tmp_path / "guard-f11.jsonl"
    monkeypatch.setenv("MINO_TEST_OPEND_BLOCK_LOG", str(guard_log))

    service = PortfolioService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 24, 8, 30),
        run_date_factory=lambda: date(2026, 3, 24),
    )
    status = service.get_sync_and_gaps(accounts=["acct_wd"], run_date=date(2026, 3, 24))
    acct_item = status["accounts"][0]
    summary = acct_item["nav_coverage_summary"]
    assert summary is not None
    assert summary["available"] is True
    assert summary["show_alert"] is True
    assert summary["issue_count"] == 2
    # Independent guard log MUST have zero OpenD attempts!
    assert (not guard_log.exists()) or (guard_log.read_text(encoding="utf-8").strip() == "")

    # Read error in coverage audit MUST surface explicit unavailable summary (NEVER None!)
    def _boom_cov(*_a, **_kw):
        raise RuntimeError("coverage_db_locked")

    monkeypatch.setattr(NavCoverageAuditService, "get_fresh_account_coverage_readonly", _boom_cov)
    sync_svc = SyncStatusService(
        storage=env["storage"],
        operation_store=env["op_store"],
        calendar=env["calendar"],
    )
    err_status = sync_svc.get_status(accounts=["acct_wd"], run_date=date(2026, 3, 24))
    err_summary = err_status["accounts"][0]["nav_coverage_summary"]
    assert err_summary is not None
    assert err_summary["available"] is False
    assert err_summary["overall_status"] == "unavailable"
    assert "coverage_db_locked" in err_summary["error"]


# ==============================================================================
# Finding 12: YAML string "false" treated as False consistently & SQLite write_seq works
# ==============================================================================

def test_r2_f12_yaml_string_false_auto_recovery_and_sqlite_write_seq_signature(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_env(
        tmp_path,
        monkeypatch,
        ["acct_sf"],
        extra_config={"nav": {"accounts": ["acct_sf"], "auto_recovery": {"accounts": {"acct_sf": {"enabled": "false"}}}}},
    )
    h = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_sf", broker="平安", quantity=1000.0, currency="CNY")
    _seed_nav_day(env, account="acct_sf", nav_date=date(2026, 3, 19), holdings=[h], prices={})

    # 12a. All 3 readers treat string "false" as False!
    assert env["op_store"].is_account_auto_recovery_enabled("acct_sf") is False

    audit_svc = NavCoverageAuditService(
        storage=env["storage"],
        operation_state_store=env["op_store"],
        calendar=env["calendar"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 20, 8, 0),
        run_date_factory=lambda: date(2026, 3, 20),
    )
    audit_res = audit_svc.audit_account_readonly("acct_sf")
    assert audit_res["auto_recovery_enabled"] is False

    settings = _make_web_settings(env, accounts=("acct_sf",), state_dir=tmp_path / "web_st")
    repo = WebRepository(
        settings,
        now_utc_factory=lambda: _bj_utc(2026, 3, 20, 8, 0),
        run_date_factory=lambda: date(2026, 3, 20),
    )
    hist = repo.read("nav_history", "acct_sf", range="all")
    assert hist["nav_coverage"]["auto_recovery_enabled"] is False

    # 12b. NavCoverageAuditService reads real SQLite write_seq > 0 via read_connection() and persists it!
    audit_svc.refresh_account_coverage("acct_sf")
    snap = env["op_store"].get_nav_coverage_snapshot("acct_sf")
    assert snap is not None
    sig = str(snap["nav_write_seq"])
    assert sig.startswith("seq:")
    seq_num = int(sig.split(":", 2)[1])
    assert seq_num > 0


# ==============================================================================
# Finding 13 + 原审 20: Cross-process readonly schedule reader (singleton_id=1) & Web next_run refresh
# ==============================================================================

def test_r2_f13_cross_process_readonly_schedule_reader_and_web_next_run_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_env(tmp_path, monkeypatch, ["acct_sc"])
    h = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_sc", broker="平安", quantity=1000.0, currency="CNY")
    _seed_nav_day(env, account="acct_sc", nav_date=date(2026, 3, 19), holdings=[h], prices={})

    # Persist user_disabled=True + last_error into nav_schedule_state (singleton_id=1)
    env["op_store"].upsert_nav_schedule_state(
        status="user_disabled",
        user_disabled=True,
        user_disabled_at_utc="2026-03-20T01:00:00+00:00",
        backend="mock",
        unit_id=MACOS_NAV_MORNING_LABEL,
        last_error="manual_pause_note",
        details={"hour": 8, "minute": 10},
    )

    # Fresh cross-process PortfolioService (operation_state_store=None -> uses _ReadOnlyNavScheduleStateReader!)
    fresh_service = PortfolioService(storage=env["storage"], operation_state_store=None)
    sched_res = fresh_service.get_schedule_status(
        backend=MockSchedulerBackend(state="unconfigured"),
        persist_state=False,
    )
    assert sched_res["schedule"]["user_disabled"] is True
    assert sched_res["schedule"]["state"] == "user_disabled"

    # Web next_run_at_bj dynamic refresh when stored next_run_at_bj is in the past!
    env["op_store"].upsert_nav_schedule_state(
        status="enabled_healthy",
        user_disabled=False,
        backend="launchd",
        unit_id=MACOS_NAV_MORNING_LABEL,
        details={
            "hour": 8,
            "minute": 10,
            "iso_weekdays": [1, 2, 3, 4, 5, 6],
            "next_run_at_bj": "2026-03-23T08:10:00+08:00",  # stale!
        },
    )
    settings = _make_web_settings(env, accounts=("acct_sc",), state_dir=tmp_path / "web_st13")
    repo = WebRepository(
        settings,
        now_utc_factory=lambda: _bj_utc(2026, 3, 25, 9, 0),  # Wed 09:00 BJ -> next is Thu 03-26 08:10 BJ!
        run_date_factory=lambda: date(2026, 3, 25),
    )
    hist = repo.read("nav_history", "acct_sc", range="all")
    sched_proj = hist["nav_coverage"]["schedule_state"]
    assert sched_proj["next_run_at_bj"].startswith("2026-03-26T08:10:00")
    assert sched_proj["details"]["next_run_at_bj"].startswith("2026-03-26T08:10:00")


# ==============================================================================
# Finding 14: CLI account create survives schedule_manager() factory crash & renders warning in table
# ==============================================================================

def test_r2_f14_cli_account_create_survives_schedule_factory_crash_and_renders_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_env(tmp_path, monkeypatch, [])
    service = PortfolioService(storage=env["storage"], operation_state_store=env["op_store"])

    def _boom_factory(**_kw):
        raise RuntimeError("scheduler_init_crashed")

    monkeypatch.setattr(service, "schedule_manager", _boom_factory)

    args = SimpleNamespace(
        account="acct_cli_new",
        display_name="CLI New Account",
        base_currency="CNY",
        sync_mode="manual",
        start_year=2026,
        nav_enabled=True,
        notes=None,
        reason="test_r2_f14",
        apply=True,
        preview=False,
        confirm=True,
    )
    cmd_res = _cmd_account_create(args, service)
    assert cmd_res.data["applied"] is True
    assert env["storage"].accounts.get_account("acct_cli_new") is not None
    assert cmd_res.data["schedule"]["action"] == "schedule_hook_failed"

    table_out = _render_account_mutation_table({"data": cmd_res.data})
    assert "schedule_hook_failed" in table_out
    assert "scheduler_init_crashed" in table_out
    assert "mino admin schedule enable" in table_out


# ==============================================================================
# 原审 15 + Guard Residual Risk: Web 3-market holiday bridge & OpenD guard union of default+config ports
# ==============================================================================

def test_r2_cross15_web_holiday_bridge_and_guard_multiport_union(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1. WebRepository bridges confirmed 3-market New Year holiday 2026-01-01 without false weekday_gap!
    env = _setup_env(tmp_path, monkeypatch, ["acct_hol"])
    h = Holding(asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH, account="acct_hol", broker="平安", quantity=1000.0, currency="CNY")
    _seed_nav_day(env, account="acct_hol", nav_date=date(2025, 12, 31), holdings=[h], prices={})
    _seed_nav_day(env, account="acct_hol", nav_date=date(2026, 1, 2), holdings=[h], prices={}, finality_status="final")

    settings = _make_web_settings(env, accounts=("acct_hol",), state_dir=tmp_path / "web_hol")
    repo = WebRepository(
        settings,
        now_utc_factory=lambda: _bj_utc(2026, 1, 3, 8, 30),
        run_date_factory=lambda: date(2026, 1, 3),
    )
    hist = repo.read("nav_history", "acct_hol", range="all")
    row_jan2 = next(r for r in hist["table_rows"] if r["date"] == "2026-01-02")
    assert row_jan2["gap_meta"]["gap_type"] == "holiday_bridge"
    assert row_jan2["gap_meta"]["is_anomalous_gap"] is False
    assert row_jan2["gap_meta"]["gap_dates"] == []
    assert row_jan2["gap_meta"]["calendar_verified"] is True
    assert hist["nav_coverage"]["overall_status"] == "healthy"

    # 2. OpenD socket guard unions default 11111 + env + config.yaml custom ports!
    from tests._opend_socket_guard import _blocked_opend_ports

    custom_cfg = tmp_path / "custom_ports.yaml"
    custom_cfg.write_text(
        yaml.safe_dump({
            "futu": {
                "opend": {"host": "127.0.0.1", "port": 11199},
                "profiles": {"acct_p": {"host": "127.0.0.1", "port": 11200}},
            }
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("MINO_CONFIG_FILE", str(custom_cfg))
    monkeypatch.setenv("MINO_FUTU_OPEND_PORT", "11201")
    ports = _blocked_opend_ports()
    assert {11111, 11199, 11200, 11201}.issubset(ports)

    # Probe real socket connect to BOTH 11111 and config-defined 11199 -> BOTH blocked!
    probe_log = tmp_path / "probe-multiport.jsonl"
    monkeypatch.setenv("MINO_TEST_OPEND_BLOCK_LOG", str(probe_log))
    for target_port in (11111, 11199):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            with pytest.raises(ConnectionRefusedError, match="Test isolation guard blocked opend_port"):
                s.connect(("127.0.0.1", target_port))
    logged = [json.loads(line) for line in probe_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert {row["port"] for row in logged} == {11111, 11199}
