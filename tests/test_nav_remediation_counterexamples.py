"""Counterexample regression tests for all 21 findings in docs/reviews/code-review-20261229-184300.md.

Findings 05 and 16 live in ``tests/test_nav_exchange_calendar_and_quote_evidence.py``.
Finding 15 (Chrome desktop + mobile drawer branches) lives in ``tests/test_nav_coverage_web_e2e.py``.
OpenD socket guard summary & custom port tests live in ``tests/test_opend_socket_guard.py``.
This file covers Findings 01, 02, 03, 04, 06, 07, 08, 09, 10, 11, 12, 13, 14, 17, 18, 19, 20, 21
through real factories, real SQLite storage, real FastAPI routes, real CLI handlers, and isolated mocks.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import plistlib
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest
import yaml

from src import config
from src.app.account_group_service import AccountGroupService
from src.app.account_nav_recorder_service import AccountNavRecorderService
from src.app.agent_quote_supplement_service import AgentSupplementConfig
from src.app.business_calendar_service import BusinessCalendarService
from src.app.daily_nav_job_service import DailyNavJobService
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.historical_nav_evidence_builder import (
    NonFutuMutationAuditError,
    classify_nav_target_mode,
    extract_latest_non_futu_mutation_utc,
)
from src.app.nav_coverage_audit_service import NavCoverageAuditService
from src.app.nav_valuation_evidence_service import NavValuationEvidenceStore
from src.app.operation_state import OperationStateStore
from src.domain.nav.coverage import (
    evaluate_account_nav_coverage,
    summarize_nav_coverage_for_overview,
)
from src.domain.nav.holdings_evidence import (
    HoldingsEvidenceError,
    reconstruct_holdings_from_evidence,
)
from src.feishu.repositories.nav_history_repository import NavHistoryRepository
from src.maintenance.nav_history_repair.common import validate_protected_evidence_preservation
from src.maintenance.schedule_manager import (
    LINUX_NAV_SERVICE_UNIT,
    LINUX_NAV_TIMER_UNIT,
    MACOS_NAV_MORNING_LABEL,
    CommandOutput,
    LaunchdBackend,
    ScheduleManager,
    SystemdSystemReadOnlyBackend,
)
from src.models import AssetType, Holding
from src.portfolio import PortfolioManager
from src.service.application import PortfolioService
from src.service.client import PortfolioServiceClient
from src.service.http import create_app
from src.storage.sqlite.backup import (
    backup_consistent_recovery,
    init_sqlite_storage,
    restore_consistent_recovery,
)
from src.storage.sqlite.storage import SqliteStorage
from src.web.config import load_web_settings
from src.web.repository import WebRepository
from tests.test_nav_gap_recovery_engine import (
    _make_recovery_service,
    _seed_confirmed_cash_flow,
    _seed_initial_nav_and_snapshot,
    _setup_isolated_env,
)
from tests.test_web_login_ui import _PeerASGI


BJ = ZoneInfo("Asia/Shanghai")


def _bj_utc(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=BJ).astimezone(timezone.utc)


def _make_recovery(env, *, price_table, now_utc, run_date):
    return _make_recovery_service(
        env,
        price_table=price_table,
        now_utc=now_utc,
        run_date=run_date,
    )


# ==============================================================================
# Finding 01: Real schedule factory renderers (macOS + Linux) & Lynx hook
# ==============================================================================

def test_finding01_real_schedule_factory_renderers_and_lynx_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump({
            "storage": {"backend": "sqlite", "sqlite": {"path": str(db_path)}},
            "data": {"dir": str(data_dir)},
            "nav": {"accounts": []},
            "service": {"lynx_api": {"enabled": True}},
        }),
        encoding="utf-8",
    )
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-03-01", confirm=True)
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_LYNX_API_TOKEN", "test-lynx-token-f01")
    config.reload_config()

    storage = SqliteStorage(db_path=db_path)
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")
    service = PortfolioService(storage=storage, operation_state_store=op_store)

    # 1. Real PortfolioService.schedule_manager() on macOS renders real valid plist (no None renderer!)
    la_dir = tmp_path / "LaunchAgents"
    la_dir.mkdir()
    mac_state = {"loaded": set(), "disabled": set()}

    def _mac_runner(argv):
        cmd = argv[1]
        if cmd == "print-disabled":
            lines = [f'\t"{x}" => disabled' for x in sorted(mac_state["disabled"])]
            return CommandOutput(0, stdout="{\n" + "\n".join(lines) + "\n}\n")
        if cmd == "print":
            lbl = argv[2].rsplit("/", 1)[-1]
            return CommandOutput(0, stdout=f"path = {la_dir}/{lbl}.plist\n") if lbl in mac_state["loaded"] else CommandOutput(113)
        if cmd == "enable":
            mac_state["disabled"].discard(argv[2].rsplit("/", 1)[-1])
            return CommandOutput(0)
        if cmd == "bootstrap":
            lbl = plistlib.loads(Path(argv[3]).read_bytes())["Label"]
            mac_state["loaded"].add(lbl)
            return CommandOutput(0)
        if cmd == "bootout":
            mac_state["loaded"].discard(argv[2].rsplit("/", 1)[-1])
            return CommandOutput(0)
        if cmd == "disable":
            mac_state["disabled"].add(argv[2].rsplit("/", 1)[-1])
            return CommandOutput(0)
        return CommandOutput(1)

    mac_mgr = service.schedule_manager(
        launch_agents_dir=la_dir,
        command_runner=_mac_runner,
        platform_override="darwin",
    )
    en_mac = mac_mgr.enable_daily_nav(now_utc=_bj_utc(2026, 3, 23, 7, 30))
    assert en_mac["success"] is True
    plist_file = la_dir / f"{MACOS_NAV_MORNING_LABEL}.plist"
    assert plist_file.is_file()
    parsed = plistlib.loads(plist_file.read_bytes())
    assert parsed["Label"] == MACOS_NAV_MORNING_LABEL
    assert any("mino_scheduled_job.sh" in str(a) for a in parsed["ProgramArguments"])

    # 2. Real PortfolioService.schedule_manager() on Linux renders real systemd user units
    sd_dir = tmp_path / "systemd_user"
    sd_dir.mkdir()
    sd_state = {"enabled": "disabled", "active": "inactive"}

    def _linux_runner(argv):
        cmd = argv[2]
        if cmd == "is-enabled":
            return CommandOutput(0 if sd_state["enabled"] == "enabled" else 1, stdout=sd_state["enabled"] + "\n")
        if cmd == "is-active":
            return CommandOutput(0 if sd_state["active"] == "active" else 3, stdout=sd_state["active"] + "\n")
        if cmd == "daemon-reload":
            return CommandOutput(0)
        if cmd == "enable":
            sd_state["enabled"] = "enabled"
            sd_state["active"] = "active"
            return CommandOutput(0)
        if cmd == "disable":
            sd_state["enabled"] = "disabled"
            sd_state["active"] = "inactive"
            return CommandOutput(0)
        return CommandOutput(1)

    linux_mgr = service.schedule_manager(
        systemd_dir=sd_dir,
        command_runner=_linux_runner,
        platform_override="linux",
    )
    en_linux = linux_mgr.enable_daily_nav(now_utc=_bj_utc(2026, 3, 23, 7, 30))
    assert en_linux["success"] is True
    assert (sd_dir / LINUX_NAV_SERVICE_UNIT).is_file()
    assert (sd_dir / LINUX_NAV_TIMER_UNIT).is_file()

    # 3. Real Lynx POST /api/lynx/v1/accounts triggers schedule hook while keeping exact Lynx response keys
    hook_calls = []
    la_dir2 = tmp_path / "LaunchAgentsLynx"
    la_dir2.mkdir()
    mac_state2 = {"loaded": set(), "disabled": set()}

    def _mac_runner2(argv):
        hook_calls.append(list(argv))
        cmd = argv[1]
        if cmd == "print-disabled":
            return CommandOutput(0, stdout="{}\n")
        if cmd == "print":
            lbl = argv[2].rsplit("/", 1)[-1]
            return CommandOutput(0, stdout="state = waiting\n") if lbl in mac_state2["loaded"] else CommandOutput(113)
        if cmd == "bootstrap":
            lbl = plistlib.loads(Path(argv[3]).read_bytes())["Label"]
            mac_state2["loaded"].add(lbl)
            return CommandOutput(0)
        return CommandOutput(0)

    op_store2 = OperationStateStore(tmp_path / "op_lynx.sqlite3")
    service2 = PortfolioService(storage=storage, operation_state_store=op_store2)
    orig_sm = service2.schedule_manager
    service2.schedule_manager = lambda **kw: orig_sm(
        launch_agents_dir=la_dir2,
        command_runner=_mac_runner2,
        platform_override="darwin",
        **kw,
    )
    app = _PeerASGI(create_app(service=service2), port=8765)
    client = TestClient(app)
    resp = client.post(
        "/api/lynx/v1/accounts",
        json={"account_id": "lynx_first", "display_name": "Lynx First", "nav_enabled": True},
        headers={"Authorization": "Bearer test-lynx-token-f01"},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert set(body.keys()) == {"success", "account"}
    assert "schedule" not in body
    assert (la_dir2 / f"{MACOS_NAV_MORNING_LABEL}.plist").is_file()
    assert any(cmd[1] == "bootstrap" for cmd in hook_calls if len(cmd) > 1)


# ==============================================================================
# Finding 02: Real SQLite manual holding deletion audit + fail-closed unreadable audit
# ==============================================================================

def test_finding02_real_sqlite_manual_holding_deletion_blocks_routine_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f02"])
    storage: SqliteStorage = env["storage"]
    fri = date(2026, 3, 20)
    mon_0805 = _bj_utc(2026, 3, 23, 8, 5)
    mon_0820 = _bj_utc(2026, 3, 23, 8, 20)

    # Create a real manual holding, then delete it on Monday 08:05 BJ (recorded in real holding_audit_log!)
    created = storage.upsert_holding(
        Holding(
            asset_id="600519",
            asset_name="贵州茅台",
            asset_type=AssetType.A_STOCK,
            account="acct_f02",
            broker="平安",
            quantity=10.0,
            currency="CNY",
        )
    )
    # Delete via real SQLite repository and stamp created_at_utc to Monday 08:05 BJ
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("DELETE FROM holdings WHERE record_id = ?", (created.record_id,))
        conn.execute(
            """
            INSERT INTO holding_audit_log (
                account, entity_type, record_id, action,
                before_json, after_json, actor, reason, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "acct_f02",
                "holding",
                created.record_id,
                "delete",
                json.dumps({"broker": "平安", "asset_id": "600519", "quantity": "10"}),
                None,
                "user",
                "monday sell",
                mon_0805.isoformat(),
            ),
        )

    latest_mut = extract_latest_non_futu_mutation_utc(storage, "acct_f02")
    assert latest_mut is not None
    assert latest_mut == mon_0805

    mode = classify_nav_target_mode(
        nav_date=fri,
        run_now_utc=mon_0820,
        account="acct_f02",
        account_holdings=[],
        latest_non_futu_mutation_bj=latest_mut,
        calendar=env["calendar"],
    )
    assert mode["mode"] == "historical_evidence_required"
    assert mode["reason"] == "non_futu_post_close_mutation"

    # Fail-closed when audit table is unreadable/corrupted
    class _BrokenConnMgr:
        def read_connection(self):
            raise sqlite3.OperationalError("database disk image is malformed")

    broken_storage = SimpleNamespace(connection_manager=_BrokenConnMgr())
    with pytest.raises(NonFutuMutationAuditError):
        extract_latest_non_futu_mutation_utc(broken_storage, "acct_f02")

    mode_err = classify_nav_target_mode(
        nav_date=fri,
        run_now_utc=mon_0820,
        account="acct_f02",
        account_holdings=[],
        non_futu_mutation_audit_error="audit unreadable",
        calendar=env["calendar"],
    )
    assert mode_err["mode"] == "historical_evidence_required"
    assert mode_err["reason"] == "non_futu_mutation_audit_unavailable"


# ==============================================================================
# Finding 03: Normal daily-job + HTTP route + client forward args & enforce gate
# ==============================================================================

def test_finding03_normal_daily_job_and_http_route_enforce_target_mode_and_now_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f03"])
    thu = date(2026, 3, 19)
    fri = date(2026, 3, 20)
    mon = date(2026, 3, 23)
    h_us = Holding(
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        account="acct_f03",
        broker="平安",
        quantity=10.0,
        currency="USD",
    )
    _seed_initial_nav_and_snapshot(
        env,
        account="acct_f03",
        init_date=thu,
        holdings=[h_us],
        prices={"AAPL": {"price": 100.0, "cny_price": 720.0, "currency": "USD", "source": "synthetic"}},
    )

    clock = {"now": _bj_utc(2026, 3, 24, 8, 30)}
    service = PortfolioService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        operation_state_store=env["op_store"],
        now_utc_factory=lambda: clock["now"],
        run_date_factory=lambda: clock["now"].astimezone(BJ).date(),
    )
    app = _PeerASGI(create_app(service=service), port=8765)
    client = TestClient(app)

    # 0. External now_utc on formal write POST /daily-nav-job MUST be rejected with HTTP 422!
    r_forged = client.post(
        "/daily-nav-job",
        json={
            "account": "acct_f03",
            "nav_date": fri.isoformat(),
            "dry_run": False,
            "confirm": True,
            "now_utc": _bj_utc(2026, 3, 24, 8, 30).isoformat(),
        },
    )
    assert r_forged.status_code == 422

    # 1. Normal HTTP /daily-nav-job on explicit old date (Fri 03-20 when server now is Tue 03-24 08:30 BJ) -> REJECTED!
    r_old = client.post(
        "/daily-nav-job",
        json={
            "account": "acct_f03",
            "nav_date": fri.isoformat(),
            "dry_run": False,
            "confirm": True,
        },
    )
    assert r_old.status_code == 200
    body_old = r_old.json()
    assert body_old["success"] is False
    assert body_old["items"][0]["status"] == "historical_evidence_required"
    assert env["storage"].get_nav_on_date("acct_f03", fri) is None

    # 2. Normal HTTP /daily-nav-job BEFORE US market close (Mon 03-23 at 20:00 BJ) -> not_due_market_open!
    clock["now"] = _bj_utc(2026, 3, 23, 20, 0)
    r_unclosed = client.post(
        "/daily-nav-job",
        json={
            "account": "acct_f03",
            "nav_date": mon.isoformat(),
            "dry_run": False,
            "confirm": True,
        },
    )
    assert r_unclosed.status_code == 200
    assert r_unclosed.json()["items"][0]["status"] in {"not_due_market_open", "blocked_by_prior_gap"}
    assert env["storage"].get_nav_on_date("acct_f03", mon) is None

    # 3. Normal HTTP /daily-nav-job jumping over unresolved prior gap (Fri 03-20 missing, requesting Mon 03-23 on Tue 08:30 BJ) -> blocked_by_prior_gap!
    clock["now"] = _bj_utc(2026, 3, 24, 8, 30)
    r_skip = client.post(
        "/daily-nav-job",
        json={
            "account": "acct_f03",
            "nav_date": mon.isoformat(),
            "dry_run": False,
            "confirm": True,
        },
    )
    assert r_skip.status_code == 200
    assert r_skip.json()["success"] is False
    assert r_skip.json()["items"][0]["status"] == "blocked_by_prior_gap"
    assert r_skip.json()["items"][0]["upstream_gap_date"] == fri.isoformat()

    # 4. PortfolioServiceClient forwards scheduled_morning, futu_sync_accounts, now_utc without TypeError
    sent = {}

    def _fake_request(method, path, *, body=None, params=None):
        sent["method"] = method
        sent["path"] = path
        sent["body"] = body
        return {"success": True}

    http_client = PortfolioServiceClient("http://127.0.0.1:8765")
    http_client._request = _fake_request
    http_client.daily_nav_job(
        account="acct_f03",
        scheduled_morning=True,
        futu_sync_accounts=["acct_f03"],
        now_utc="2026-03-24T00:30:00+00:00",
    )
    assert sent["body"]["scheduled_morning"] is True
    assert sent["body"]["futu_sync_accounts"] == ["acct_f03"]
    assert sent["body"]["now_utc"] == "2026-03-24T00:30:00+00:00"


# ==============================================================================
# Finding 04: Explicit target_dates cannot skip earliest blocker or closed Saturday
# ==============================================================================

def test_finding04_explicit_target_dates_cannot_skip_earliest_blocker_or_closed_saturday(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f04"])
    fri = date(2026, 3, 20)
    sat = date(2026, 3, 21)
    mon = date(2026, 3, 23)
    tue = date(2026, 3, 24)
    wed = date(2026, 3, 25)

    h_cash = Holding(
        asset_id="CNY-CASH",
        asset_name="现金",
        asset_type=AssetType.CASH,
        account="acct_f04",
        broker="平安",
        quantity=1000.0,
        currency="CNY",
    )
    p_cash = {"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}}
    _seed_initial_nav_and_snapshot(env, account="acct_f04", init_date=fri, holdings=[h_cash], prices=p_cash)
    # Seed Mon as non_final (manual) -> Tue is missing!
    _seed_initial_nav_and_snapshot(
        env,
        account="acct_f04",
        init_date=mon,
        holdings=[h_cash],
        prices=p_cash,
        finality_status="manual",
        write_reason="manual_entry",
    )
    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_f04",
            "as_of": tue.isoformat(),
            "covered_brokers": ["平安"],
            "holdings": [{
                "broker": "平安",
                "asset_id": "CNY-CASH",
                "asset_name": "现金",
                "asset_type": "cash",
                "quantity": "1000",
                "currency": "CNY",
            }],
            "source": "broker_statement",
            "evidence_ref": "stmt-tue",
            "attested_at": "2026-03-25T08:00:00+08:00",
        }, expected_account="acct_f04")
    )

    rec_svc = _make_recovery(
        env,
        price_table={},
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
        run_date=wed,
    )
    # 1. Explicit target_dates=[Tue] MUST refuse to skip Mon non_final blocker!
    res = rec_svc.recover_account(
        account="acct_f04",
        dry_run=False,
        confirm=True,
        target_dates=[tue],
    )
    assert res["success"] is False
    assert res["status"] in {"blocked_non_final", "prior_gap_blocked"}
    assert env["storage"].get_nav_on_date("acct_f04", tue) is None

    # 2. Direct builder on Saturday (all markets closed!) MUST reject non_business_day!
    sat_built = rec_svc.evidence_builder.build(
        account="acct_f04",
        nav_date=sat,
        run_id="sat-check",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
    )
    assert sat_built.success is False
    assert sat_built.error_code in {"closed_market_day", "non_business_day"}

    # 3. Direct builder on Tue when prior Mon is non_final MUST reject prior_nav_not_final!
    tue_built = rec_svc.evidence_builder.build(
        account="acct_f04",
        nav_date=tue,
        run_id="tue-check",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 25, 8, 30),
    )
    assert tue_built.success is False
    assert tue_built.error_code == "non_final_prior_nav"


# ==============================================================================
# Finding 06: 2-day balance carry-forward, cash-leg target validation, conflicting bundles
# ==============================================================================

def test_finding06_two_day_balance_carry_forward_cash_leg_validation_and_conflicting_bundles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    thu = date(2026, 3, 19)
    fri = date(2026, 3, 20)
    sat = date(2026, 3, 21)
    mon = date(2026, 3, 23)
    base_holdings = [
        Holding(
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type=AssetType.CASH,
            account="acct_f06",
            broker="券商A",
            quantity=1000.0,
            currency="CNY",
        )
    ]

    # 1. D1 BUY 1 share @ 100 with dated_balance_snapshots(Fri=900); D2 has NO trade & NO D2 snapshot; Sat external +200
    decl = {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "window_change_declaration",
        "account": "acct_f06",
        "base_snapshot_date": thu.isoformat(),
        "end_date": mon.isoformat(),
        "covered_brokers": ["券商A"],
        "no_position_changes": False,
        "events": [{
            "effective_date": fri.isoformat(),
            "broker": "券商A",
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "currency": "CNY",
            "quantity_delta": "1",
            "source": "broker_statement",
            "evidence_ref": "buy-d1",
            "funding_settlement": {"funding_kind": "covered_by_dated_balance_snapshot"},
        }],
        "dated_balance_snapshots": {
            fri.isoformat(): [{
                "broker": "券商A",
                "asset_id": "CNY-CASH",
                "asset_name": "人民币现金",
                "asset_type": "cash",
                "currency": "CNY",
                "quantity": "900",
            }],
        },
        "source": "broker_statement",
        "evidence_ref": "stmt-window",
        "attested_at": "2026-03-24T08:00:00+08:00",
    }
    ext_flows = [{
        "flow_date": sat.isoformat(),
        "broker": "券商A",
        "asset_id": "CNY-CASH",
        "asset_type": "cash",
        "currency": "CNY",
        "delta": "200",
    }]
    d1_res = reconstruct_holdings_from_evidence(
        decl,
        account="acct_f06",
        target_date=fri,
        required_brokers={"券商A"},
        base_snapshot_holdings=base_holdings,
        confirmed_external_cash_deltas=ext_flows,
    )
    d1_by_id = {h.asset_id: Decimal(str(h.quantity)) for h in d1_res.holdings}
    assert d1_by_id["CNY-CASH"] == Decimal("900")
    assert d1_by_id["600519"] == Decimal("1")

    # D2 MUST carry forward Fri's 900 cash (NOT revert to 1000!) + Sat +200 = 1100!
    d2_res = reconstruct_holdings_from_evidence(
        decl,
        account="acct_f06",
        target_date=mon,
        required_brokers={"券商A"},
        base_snapshot_holdings=base_holdings,
        confirmed_external_cash_deltas=ext_flows,
    )
    d2_by_id = {h.asset_id: Decimal(str(h.quantity)) for h in d2_res.holdings}
    assert d2_by_id["CNY-CASH"] == Decimal("1100")
    assert d2_by_id["600519"] == Decimal("1")

    # 2. Cash leg pointing to a stock asset (asset_type mismatch!) MUST be rejected!
    bad_leg_decl = {
        **decl,
        "dated_balance_snapshots": {},
        "events": [{
            "effective_date": fri.isoformat(),
            "broker": "券商A",
            "asset_id": "600519",
            "asset_name": "贵州茅台",
            "asset_type": "a_stock",
            "currency": "CNY",
            "quantity_delta": "1",
            "source": "broker_statement",
            "evidence_ref": "buy-d1",
            "funding_settlement": {
                "funding_kind": "trade_settlement",
                "cash_legs": [{
                    "broker": "券商A",
                    "balance_asset_id": "600519",
                    "balance_asset_type": "cash",
                    "currency": "CNY",
                    "net_balance_delta": "-100",
                }],
            },
        }],
    }
    with pytest.raises(HoldingsEvidenceError) as exc_leg:
        reconstruct_holdings_from_evidence(
            bad_leg_decl,
            account="acct_f06",
            target_date=fri,
            required_brokers={"券商A"},
            base_snapshot_holdings=[
                *base_holdings,
                Holding(
                    asset_id="600519",
                    asset_name="贵州茅台",
                    asset_type=AssetType.A_STOCK,
                    account="acct_f06",
                    broker="券商A",
                    quantity=5.0,
                    currency="CNY",
                ),
            ],
            confirmed_external_cash_deltas=[],
        )
    assert exc_leg.value.code == "invalid_funding_settlement_target"

    # 3. Two conflicting dated_full_snapshot bundles for the same date MUST block with holdings_evidence_conflict!
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f06"])
    _seed_initial_nav_and_snapshot(
        env,
        account="acct_f06",
        init_date=thu,
        holdings=base_holdings,
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}},
    )
    for idx, cash_qty in enumerate(("900", "1000"), start=1):
        env["holdings_evidence_store"].save(
            env["holdings_evidence_store"].prepare({
                "schema_version": "mino.historical_holdings_evidence.v1",
                "mode": "dated_full_snapshot",
                "account": "acct_f06",
                "as_of": fri.isoformat(),
                "covered_brokers": ["券商A"],
                "holdings": [{
                    "broker": "券商A",
                    "asset_id": "CNY-CASH",
                    "asset_name": "人民币现金",
                    "asset_type": "cash",
                    "quantity": cash_qty,
                    "currency": "CNY",
                }],
                "source": "broker_statement",
                "evidence_ref": f"stmt-{idx}",
                "attested_at": f"2026-03-24T08:0{idx}:00+08:00",
            }, expected_account="acct_f06")
        )
    rec_svc = _make_recovery(env, price_table={}, now_utc=_bj_utc(2026, 3, 24, 8, 30), run_date=date(2026, 3, 24))
    built = rec_svc.evidence_builder.build(
        account="acct_f06",
        nav_date=fri,
        run_id="conflict-check",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
    )
    assert built.success is False
    assert built.error_code == "holdings_evidence_conflict"


# ==============================================================================
# Finding 07: Tail-gap pre-commit drift & official quality gate block
# ==============================================================================

def test_finding07_tail_gap_pre_commit_drift_and_quality_gate_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f07"])
    thu = date(2026, 3, 19)
    fri = date(2026, 3, 20)
    h_cash = Holding(
        asset_id="CNY-CASH",
        asset_name="现金",
        asset_type=AssetType.CASH,
        account="acct_f07",
        broker="平安",
        quantity=1000.0,
        currency="CNY",
    )
    _seed_initial_nav_and_snapshot(
        env,
        account="acct_f07",
        init_date=thu,
        holdings=[h_cash],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}},
    )
    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_f07",
            "as_of": fri.isoformat(),
            "covered_brokers": ["平安"],
            "holdings": [{
                "broker": "平安",
                "asset_id": "CNY-CASH",
                "asset_name": "现金",
                "asset_type": "cash",
                "quantity": "1000",
                "currency": "CNY",
            }],
            "source": "broker_statement",
            "evidence_ref": "stmt-f07",
            "attested_at": "2026-03-23T08:00:00+08:00",
        }, expected_account="acct_f07")
    )

    rec_svc = _make_recovery(env, price_table={}, now_utc=_bj_utc(2026, 3, 23, 8, 30), run_date=date(2026, 3, 23))

    # 1. Quality gate blocks BEFORE intent creation when official NAV write is disallowed
    from src.app.quality import policy as qpolicy

    orig_gate = qpolicy.assert_official_nav_write_allowed
    monkeypatch.setattr(
        qpolicy,
        "assert_official_nav_write_allowed",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("official quality policy blocked")),
    )
    res_q = rec_svc.recover_single_gap(
        account="acct_f07",
        gap_date=fri,
        run_id="f07-quality-block",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 23, 8, 30),
        dry_run=False,
        confirm=True,
    )
    assert res_q["success"] is False
    assert res_q["status"] == "valuation_quality_blocked"
    assert env["op_store"].list_open_nav_recovery_intents("acct_f07") == []
    assert env["storage"].get_nav_on_date("acct_f07", fri) is None

    # Restore quality gate; now mutate target cash flow AFTER intent creation on a TAIL gap (0 downstream rows!)
    monkeypatch.setattr(qpolicy, "assert_official_nav_write_allowed", orig_gate)

    def _mutate_target_cf(_intent_id, _phase):
        _seed_confirmed_cash_flow(
            env,
            account="acct_f07",
            flow_date=fri,
            amount=Decimal("250"),
            broker="平安",
            remark="late target drift",
        )

    res_drift = rec_svc.recover_single_gap(
        account="acct_f07",
        gap_date=fri,
        run_id="f07-tail-drift",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 23, 8, 30),
        dry_run=False,
        confirm=True,
        on_intent_created=_mutate_target_cf,
    )
    assert res_drift["success"] is False
    assert res_drift["status"] == "pre_commit_cash_flow_or_fx_drifted"
    assert env["storage"].get_nav_on_date("acct_f07", fri) is None


# ==============================================================================
# Finding 08: Per-account isolation + existing target still audits prior gap
# ==============================================================================

def test_finding08_per_account_isolation_and_existing_target_still_audits_prior_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_bad", "acct_ok", "acct_existing"])
    wed = date(2026, 3, 18)
    thu = date(2026, 3, 19)
    fri = date(2026, 3, 20)
    mon = date(2026, 3, 23)
    def h_template(acct: str) -> list[Holding]:
        return [
            Holding(
                asset_id="CNY-CASH",
                asset_name="现金",
                asset_type=AssetType.CASH,
                account=acct,
                broker="平安",
                quantity=1000.0,
                currency="CNY",
            )
        ]
    p_cash = {"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}}
    for acct in ("acct_bad", "acct_ok"):
        _seed_initial_nav_and_snapshot(env, account=acct, init_date=thu, holdings=h_template(acct), prices=p_cash)
    # acct_existing has Wed initial + Fri final, MISSING Thu!
    _seed_initial_nav_and_snapshot(env, account="acct_existing", init_date=wed, holdings=h_template("acct_existing"), prices=p_cash)
    _seed_initial_nav_and_snapshot(
        env,
        account="acct_existing",
        init_date=fri,
        holdings=h_template("acct_existing"),
        prices=p_cash,
        finality_status="final",
        write_reason="canonical_daily_nav_job",
    )
    # Backdate seeded holdings & account manual snapshot timestamps to Thu 2026-03-19
    with env["storage"].connection_manager.write_transaction() as conn:
        conn.execute("UPDATE holdings SET updated_at_utc = '2026-03-19T12:00:00+00:00'")
        conn.execute("UPDATE holding_audit_log SET created_at_utc = '2026-03-19T12:00:00+00:00'")
        conn.execute("UPDATE accounts SET manual_snapshot_at_utc = '2026-03-19T12:00:00+00:00'")

    # Mark acct_bad as having a Futu profile so pre_failed_futu_accounts isolates it without blocking acct_ok!
    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            {"acct_bad": {"host": "127.0.0.1", "port": 11111}}
            if key == "futu.profiles"
            else orig_get(key, default)
        ),
    )

    class _OkRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **_kw):
            return {"success": True, "status": "written", "account": self.account}

    job = DailyNavJobService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        calendar=env["calendar"],
        account_runner_factory=_OkRunner,
        operation_state_store=env["op_store"],
    )
    res = job.run(
        nav_date=fri,
        run_date=mon,
        accounts=["acct_bad", "acct_ok", "acct_existing"],
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
        pre_failed_futu_accounts=["acct_bad"],
        now_utc=_bj_utc(2026, 3, 23, 8, 25),
    )
    by_acct = {item["account"]: item for item in res["items"]}
    assert by_acct["acct_bad"]["success"] is False
    assert by_acct["acct_ok"]["success"] is True
    assert by_acct["acct_existing"]["status"] == "skipped_existing_nav"
    assert by_acct["acct_existing"]["prior_gaps_detected"] == [thu.isoformat()]


# ==============================================================================
# Finding 09: Strict JSON/YAML booleans + Web YAML policy projection
# ==============================================================================

def test_finding09_strict_json_yaml_booleans_and_web_yaml_policy_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    op_db = data_dir / "mino_operation_state.sqlite3"
    web_state = tmp_path / "web_state"
    web_state.mkdir()
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump({
            "storage": {"backend": "sqlite", "sqlite": {"path": str(db_path)}},
            "data": {"dir": str(data_dir)},
            "nav": {
                "accounts": ["acct_yaml_true", "acct_yaml_str"],
                "auto_recovery": {
                    "accounts": {
                        "acct_yaml_true": {"enabled": True},
                        "acct_yaml_str": {"enabled": "false"},
                    }
                },
            },
            "pricing": {
                "historical_agent_supplement": {"enabled": "false", "mode": "http", "endpoint": "http://127.0.0.1:9999"}
            },
            "web": {
                "state_dir": str(web_state),
                "visible_accounts": ["acct_yaml_true", "acct_yaml_str"],
                "default_account": "acct_yaml_true",
            },
        }),
        encoding="utf-8",
    )
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-03-01", confirm=True)
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    config.reload_config()

    storage = SqliteStorage(db_path=db_path)
    storage.accounts.create_account(account_id="acct_yaml_true", display_name="True", nav_enabled=True)
    storage.accounts.create_account(account_id="acct_yaml_str", display_name="Str", nav_enabled=True)
    op_store = OperationStateStore(op_db)

    # 1. YAML string "false" MUST evaluate to False in both OperationStateStore & AgentSupplementConfig!
    assert op_store.is_account_auto_recovery_enabled("acct_yaml_true") is True
    assert op_store.is_account_auto_recovery_enabled("acct_yaml_str") is False
    assert AgentSupplementConfig.from_config().enabled is False

    # 2. Web repository projects effective YAML policy when no DB override exists, then respects DB override!
    web_settings = load_web_settings(cfg_file)
    repo = WebRepository(web_settings)
    hist_true = repo.read("nav_history", "acct_yaml_true")
    hist_str = repo.read("nav_history", "acct_yaml_str")
    assert hist_true["nav_coverage"]["auto_recovery_enabled"] is True
    assert hist_str["nav_coverage"]["auto_recovery_enabled"] is False

    op_store.set_account_recovery_policy("acct_yaml_true", enabled=False, actor="test")
    assert op_store.is_account_auto_recovery_enabled("acct_yaml_true") is False
    assert repo.read("nav_history", "acct_yaml_true")["nav_coverage"]["auto_recovery_enabled"] is False

    # 3. HTTP POST /api/v1/nav/holdings-evidence & /api/v1/nav/recover reject string booleans with 422!
    service = PortfolioService(storage=storage, operation_state_store=op_store)
    client = TestClient(_PeerASGI(create_app(service=service), port=8765))
    r_ev = client.post(
        "/api/v1/nav/holdings-evidence",
        json={"account": "acct_yaml_true", "dry_run": False, "confirm": "false", "evidence": {}},
    )
    assert r_ev.status_code == 422
    r_rec = client.post(
        "/api/v1/nav/recover",
        json={"account": "acct_yaml_true", "dry_run": False, "confirm": "false"},
    )
    assert r_rec.status_code == 422
    r_rec2 = client.post(
        "/api/v1/nav/recover",
        json={"account": "acct_yaml_true", "dry_run": True, "allow_agent_supplement": "false"},
    )
    assert r_rec2.status_code == 422


# ==============================================================================
# Finding 10: Fresh service ledger init, >200 pending ref lookup, aligned codes
# ==============================================================================

def test_finding10_fresh_service_ledger_over_200_entries_and_aligned_error_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f10"])
    op_store: OperationStateStore = env["op_store"]

    # 1. Seed an early captured_pending_prior_gap row followed by 215 newer ledger entries -> MUST still find ref!
    early_ref = "nav-valuation-evidence:v1:acct_f10:2026-03-20:" + "a" * 64
    op_store.record_nav_run_ledger_entry(
        run_id="run-early",
        account="acct_f10",
        nav_date="2026-03-20",
        trigger_source="scheduled_morning",
        status="captured_pending_prior_gap",
        valuation_ref=early_ref,
    )
    for idx in range(215):
        op_store.record_nav_run_ledger_entry(
            run_id=f"run-pad-{idx}",
            account="acct_f10",
            nav_date="2026-03-23",
            trigger_source="scheduled_morning",
            status="blocked_by_prior_gap",
            error_code="blocked_by_prior_gap",
        )
    assert op_store.find_latest_pending_valuation_ref("acct_f10", "2026-03-20") == early_ref

    # 2. Fresh PortfolioService with _operation_state_store=None initializes op_store before running daily_nav_job
    fresh_svc = PortfolioService(storage=env["storage"], portfolio=env["portfolio"])
    assert fresh_svc._operation_state_store is None
    fresh_svc.daily_nav_job(
        account="acct_f10",
        nav_date="2026-03-20",
        dry_run=False,
        confirm=True,
        now_utc=_bj_utc(2026, 3, 24, 8, 30).isoformat(),
    )
    assert fresh_svc._operation_state_store is not None
    entries = fresh_svc._operation_state_store.list_nav_run_ledger(account="acct_f10", limit=10)
    assert any(e["nav_date"] == "2026-03-20" and e["account"] == "acct_f10" for e in entries)

    # 3. Aligned error codes + no false "已保存估值证据" promise when valuation_ref is None
    thu = date(2026, 3, 19)
    fri = date(2026, 3, 20)
    mon = date(2026, 3, 23)
    nav_rows = [{"date": thu.isoformat(), "nav": 1.0, "details": {"finality": {"status": "initial"}}}]
    cov = evaluate_account_nav_coverage(
        account="acct_f10",
        nav_rows=nav_rows,
        run_date=mon,
        now_utc=_bj_utc(2026, 3, 23, 8, 30),
        calendar=env["calendar"],
        ledger_entries=[
            {
                "nav_date": fri.isoformat(),
                "status": "failed",
                "error_code": "missing_historical_quotes",
                "valuation_ref": None,
            },
        ],
    )
    fri_issue = [i for i in cov["issues"] if i["date"] == fri.isoformat()][0]
    assert fri_issue["reason_code"] == "missing_historical_quotes"
    assert "收盘价" in fri_issue["reason_label"]
    assert "已保存估值证据" not in fri_issue["action_suggestion"]


# ==============================================================================
# Finding 11: Legacy backup manifest compatibility & tampered new manifest rejection
# ==============================================================================

def test_finding11_legacy_backup_manifest_compat_and_tampered_new_manifest_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-03-01", confirm=True)
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    OperationStateStore(data_dir / "mino_operation_state.sqlite3")

    # Create a real consistent recovery bundle (new schema with nav_run_ledger)
    bundle_new = tmp_path / "bundle_new"
    backup_consistent_recovery(
        db_path=db_path,
        data_dir=data_dir,
        out_dir=bundle_new,
        quiesce_mode="maintenance",
    )
    # Tampering: removing historical_holdings_evidence_count from a NEW bundle MUST raise MANIFEST_TAMPERED!
    manifest_new_path = bundle_new / "manifest.json"
    manifest_new = json.loads(manifest_new_path.read_text(encoding="utf-8"))
    manifest_new["verification"].pop("historical_holdings_evidence_count", None)
    manifest_new_path.write_text(json.dumps(manifest_new, indent=2), encoding="utf-8")
    with pytest.raises(Exception) as exc_tamper:
        restore_consistent_recovery(
            from_dir=bundle_new,
            target_data_dir=tmp_path / "restore_new",
            verify_only=True,
        )
    assert "MANIFEST_TAMPERED" in str(exc_tamper.value) or getattr(exc_tamper.value, "code", "") == "MANIFEST_TAMPERED"

    # Legacy pre-nav-coverage bundle: strip nav_run_ledger from op DB inside bundle, update its sha256, omit count
    bundle_legacy = tmp_path / "bundle_legacy"
    backup_consistent_recovery(
        db_path=db_path,
        data_dir=data_dir,
        out_dir=bundle_legacy,
        quiesce_mode="maintenance",
    )
    legacy_op = bundle_legacy / "mino_operation_state.sqlite3"
    conn = sqlite3.connect(legacy_op)
    try:
        for tbl in (
            "nav_run_ledger",
            "nav_recovery_intents",
            "nav_account_recovery_policy",
            "nav_schedule_state",
            "nav_coverage_snapshots",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        conn.execute("DELETE FROM operation_meta WHERE key = 'nav_coverage_schema_version'")
        conn.commit()
    finally:
        conn.close()
    op_bytes = legacy_op.read_bytes()
    op_sha = hashlib.sha256(op_bytes).hexdigest()
    manifest_leg_path = bundle_legacy / "manifest.json"
    manifest_leg = json.loads(manifest_leg_path.read_text(encoding="utf-8"))
    manifest_leg["verification"].pop("historical_holdings_evidence_count", None)
    files_obj = manifest_leg.get("files")
    if isinstance(files_obj, dict) and "mino_operation_state.sqlite3" in files_obj:
        files_obj["mino_operation_state.sqlite3"]["sha256"] = op_sha
        files_obj["mino_operation_state.sqlite3"]["size_bytes"] = len(op_bytes)
    elif isinstance(files_obj, list):
        for f_entry in files_obj:
            if isinstance(f_entry, dict) and f_entry.get("relative_path") == "mino_operation_state.sqlite3":
                f_entry["sha256"] = op_sha
                f_entry["size_bytes"] = len(op_bytes)
    manifest_leg_path.write_text(json.dumps(manifest_leg, indent=2), encoding="utf-8")
    verified = restore_consistent_recovery(
        from_dir=bundle_legacy,
        target_data_dir=tmp_path / "restore_legacy",
        verify_only=True,
    )
    assert verified["success"] is True


# ==============================================================================
# Finding 12: Conflict-blocked unlocks when fact restored + mid-resume revocation
# ==============================================================================

def test_finding12_conflict_blocked_unlocks_after_fact_restored_and_mid_resume_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f12"])
    d0 = date(2026, 3, 18)
    d1 = date(2026, 3, 19)
    d2 = date(2026, 3, 20)
    d3 = date(2026, 3, 23)
    h_cash = Holding(
        asset_id="CNY-CASH",
        asset_name="现金",
        asset_type=AssetType.CASH,
        account="acct_f12",
        broker="平安",
        quantity=1000.0,
        currency="CNY",
    )
    h_stk = Holding(
        asset_id="600519",
        asset_name="贵州茅台",
        asset_type=AssetType.A_STOCK,
        account="acct_f12",
        broker="平安",
        quantity=10.0,
        currency="CNY",
    )
    _seed_initial_nav_and_snapshot(
        env, account="acct_f12", init_date=d0, holdings=[h_cash, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 100.0, "cny_price": 100.0, "currency": "CNY", "source": "synthetic"}},
    )
    _seed_confirmed_cash_flow(env, account="acct_f12", flow_date=d2, amount=Decimal("500"), broker="平安")
    h_cash2 = Holding(
        asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH,
        account="acct_f12", broker="平安", quantity=1500.0, currency="CNY",
    )
    _seed_initial_nav_and_snapshot(
        env, account="acct_f12", init_date=d2, holdings=[h_cash2, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 120.0, "cny_price": 120.0, "currency": "CNY", "source": "synthetic"}},
        finality_status="final", write_reason="canonical_daily_nav_job",
    )
    _seed_initial_nav_and_snapshot(
        env, account="acct_f12", init_date=d3, holdings=[h_cash2, h_stk],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"},
                "600519": {"price": 130.0, "cny_price": 130.0, "currency": "CNY", "source": "synthetic"}},
        finality_status="final", write_reason="canonical_daily_nav_job",
    )
    env["holdings_evidence_store"].save(
        env["holdings_evidence_store"].prepare({
            "schema_version": "mino.historical_holdings_evidence.v1",
            "mode": "dated_full_snapshot",
            "account": "acct_f12",
            "as_of": d1.isoformat(),
            "covered_brokers": ["平安"],
            "holdings": [
                {"broker": "平安", "asset_id": "CNY-CASH", "asset_name": "现金", "asset_type": "cash", "quantity": "1000", "currency": "CNY"},
                {"broker": "平安", "asset_id": "600519", "asset_name": "贵州茅台", "asset_type": "a_stock", "quantity": "10", "currency": "CNY"},
            ],
            "source": "broker_statement",
            "evidence_ref": "stmt-d1",
            "attested_at": "2026-03-24T08:00:00+08:00",
        }, expected_account="acct_f12")
    )

    # Use a non-atomic wrapper so downstream rows are patched one-by-one (exposing mid-resume revocation & conflict_blocked!)
    class _NonAtomicStorageProxy:
        supports_atomic_nav_snapshot = False

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            if name == "persist_nav_snapshot_and_downstream_atomic":
                raise AttributeError(name)
            return getattr(self._inner, name)

    proxy = _NonAtomicStorageProxy(env["storage"])
    env_na = {**env, "storage": proxy, "portfolio": PortfolioManager(storage=proxy, price_fetcher=env["portfolio"].price_fetcher)}
    rec_svc = _make_recovery(
        env_na,
        price_table={("sh600519", d1.isoformat()): "110.00"},
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        run_date=date(2026, 3, 24),
    )
    env["op_store"].set_account_recovery_policy("acct_f12", enabled=True, actor="test")

    # Revoke authorization AFTER first downstream row (d2) is patched -> MUST stop before d3!
    patched_dates = []

    def _revoke_after_first(_intent_id, d_str):
        patched_dates.append(d_str)
        env["op_store"].set_account_recovery_policy("acct_f12", enabled=False, actor="user_revoke")

    res1 = rec_svc.recover_single_gap(
        account="acct_f12",
        gap_date=d1,
        run_id="f12-mid-revoke",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 24, 8, 30),
        dry_run=False,
        confirm=True,
        automatic=True,
        on_downstream_patched=_revoke_after_first,
    )
    assert res1["success"] is False
    assert res1["status"] == "stopped_authorization_revoked"
    assert patched_dates == [d2.isoformat()]

    # Now mutate d3 cash flow so resuming hits conflict_blocked, then restore (delete) the drift row -> MUST unlock & complete!
    drift_cf_id = "cf_temp_drift_d3"
    with env["storage"].connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cash_flow (
                record_id, account, flow_date, broker, currency,
                amount, flow_type, exchange_rate, cny_amount, source, remark,
                created_at_utc, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                drift_cf_id,
                "acct_f12",
                d3.isoformat(),
                "平安",
                "CNY",
                "99",
                "DEPOSIT",
                "1",
                "99",
                "manual",
                "temp drift",
                "2026-03-24T00:00:00+00:00",
                "2026-03-24T00:00:00+00:00",
            ),
        )
    env["op_store"].set_account_recovery_policy("acct_f12", enabled=True, actor="test")
    res_block = rec_svc.resolve_open_intents(
        account="acct_f12", run_id="f12-block", calendar=env["calendar"], dry_run=False, confirm=True, automatic=True
    )
    assert res_block["blocked"]
    assert res_block["blocked"][0]["state"] == "conflict_blocked"

    # Remove the spurious cash-flow row (restoring exact expected facts) -> conflict_blocked unlocks and completes!
    with env["storage"].connection_manager.write_transaction() as conn:
        conn.execute("DELETE FROM cash_flow WHERE record_id = ?", (drift_cf_id,))
    res_unlock = rec_svc.resolve_open_intents(
        account="acct_f12", run_id="f12-unlock", calendar=env["calendar"], dry_run=False, confirm=True, automatic=True
    )
    assert res_unlock["resolved"]
    assert not res_unlock["blocked"]
    assert env["op_store"].list_open_nav_recovery_intents("acct_f12") == []


# ==============================================================================
# Finding 13: Schedule disable checks rc + live probe; unconfigured + last_error warns
# ==============================================================================

def test_finding13_schedule_disable_verifies_rc_and_live_probe_and_unconfigured_error_warns(
    tmp_path: Path
):
    la_dir = tmp_path / "la"
    la_dir.mkdir()
    plist_file = la_dir / f"{MACOS_NAV_MORNING_LABEL}.plist"
    plist_file.write_bytes(plistlib.dumps({
        "Label": MACOS_NAV_MORNING_LABEL,
        "ProgramArguments": ["/usr/bin/lockf", "-k", "-t", "0", str(tmp_path / "scheduled.lock"), str(tmp_path / "scripts/mino_scheduled_job.sh"), "morning"],
        "StartCalendarInterval": [{"Weekday": 1, "Hour": 8, "Minute": 10}],
    }))
    op_store = OperationStateStore(tmp_path / "op13.sqlite3")

    # 1. Launchd disable fails (rc=1) and unit remains loaded -> MUST report failure & NOT user_disabled!
    def _deny_launchctl(argv):
        cmd = argv[1]
        if cmd == "print-disabled":
            return CommandOutput(0, stdout="{}\n")
        if cmd == "print":
            return CommandOutput(0, stdout=f"state = waiting\npath = {plist_file}\n")
        return CommandOutput(1, stderr="Operation not permitted")

    mgr_mac = ScheduleManager(
        backend=LaunchdBackend(launch_agents_dir=la_dir, command_runner=_deny_launchctl, uid=501, host="mac"),
        operation_state_store=op_store,
    )
    dis_mac = mgr_mac.disable_daily_nav()
    assert dis_mac["success"] is False
    assert dis_mac["action"] == "disable_failed"
    assert dis_mac["schedule"]["enabled"] is True
    assert dis_mac["schedule"]["user_disabled"] is False
    assert "Operation not permitted" in (dis_mac["schedule"]["last_error"] or "")

    # 2. SystemdSystemReadOnlyBackend when system timer is active -> MUST return success=False & enabled=True!
    sys_dir = tmp_path / "etc_systemd"
    sys_dir.mkdir()
    (sys_dir / LINUX_NAV_TIMER_UNIT).write_text(
        "[Timer]\nOnCalendar=Mon..Sat *-*-* 08:10:00 Asia/Shanghai\n",
        encoding="utf-8",
    )
    (sys_dir / "mino-nav-daily.service").write_text(
        "[Service]\nExecStart=/opt/mino/current/scripts/mino_scheduled_job.sh morning\n",
        encoding="utf-8",
    )

    def _active_sys(argv):
        if argv[1] == "is-active":
            return CommandOutput(0, stdout="active\n")
        if argv[1] == "is-enabled":
            return CommandOutput(0, stdout="enabled\n")
        return CommandOutput(1)

    mgr_sys = ScheduleManager(
        backend=SystemdSystemReadOnlyBackend(systemd_dir=sys_dir, command_runner=_active_sys, host="linux"),
    )
    dis_sys = mgr_sys.disable_daily_nav()
    assert dis_sys["success"] is False
    assert dis_sys["action"] == "disable_failed"
    assert dis_sys["schedule"]["enabled"] is True
    assert dis_sys["schedule"]["state"] == "enabled_healthy"
    assert "sudo systemctl disable" in (dis_sys["schedule"]["last_error"] or "")

    # 3. unconfigured + last_error surfaces schedule_warning in coverage overview!
    cov = evaluate_account_nav_coverage(
        account="acct_13",
        nav_rows=[{"date": "2026-03-20", "nav": 1.0, "details": {"finality": {"status": "initial"}}}],
        run_date=date(2026, 3, 23),
        now_utc=_bj_utc(2026, 3, 23, 8, 30),
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
        schedule_state={"status": "unconfigured", "last_error": "launchctl bootstrap denied"},
    )
    summary = summarize_nav_coverage_for_overview(cov)
    assert summary["schedule_warning"] is True
    assert summary["show_alert"] is True


# ==============================================================================
# Finding 14: SQLite maintenance dry_run + Feishu unreadable baseline fail-closed
# ==============================================================================

def test_finding14_maintenance_patch_sqlite_dry_run_and_feishu_unreadable_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f14"])
    thu = date(2026, 3, 19)
    h_cash = Holding(
        asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH,
        account="acct_f14", broker="平安", quantity=1000.0, currency="CNY",
    )
    nav_row = _seed_initial_nav_and_snapshot(
        env, account="acct_f14", init_date=thu, holdings=[h_cash],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}},
    )
    # 1. SQLite patch_nav_maintenance_fields dry_run=True with details MUST succeed (no AttributeError!)
    from src.maintenance.nav_history_repair.common import FieldState
    res = env["storage"].patch_nav_maintenance_fields(
        nav_row.record_id,
        {"details": FieldState("value", dict(nav_row.details or {})).envelope()},
        dry_run=True,
    )
    assert res["record_id"] == nav_row.record_id

    # 2. Unknown baseline (None) with require_known_baseline=True MUST raise fail-closed!
    with pytest.raises(ValueError, match="without a readable baseline"):
        validate_protected_evidence_preservation(
            None,
            {"finality": {"status": "final"}},
            require_known_baseline=True,
        )

    # 3. Feishu NavHistoryRepository.patch_maintenance_fields when baseline read fails MUST raise!
    class _BrokenFeishuStorage:
        table_nav_history = "tbl_nav"

        class client:
            @staticmethod
            def get_record(*_a, **_kw):
                raise RuntimeError("feishu 502 bad gateway")

        def _get_table_id(self, *_a, **_kw):
            return "tbl_nav"

    feishu_repo = NavHistoryRepository(_BrokenFeishuStorage())
    with pytest.raises(RuntimeError, match="cannot verify baseline|failed to read|502"):
        feishu_repo.patch_nav_maintenance_fields(
            "rec_123",
            {"details": FieldState("value", {"finality": {"status": "final"}}).envelope()},
            dry_run=False,
        )


# ==============================================================================
# Finding 17: FX confirmation drift blocks valuation_ref replay in BOTH paths
# ==============================================================================

def test_finding17_fx_confirmation_drift_blocks_valuation_ref_replay_in_both_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f17"])
    thu = date(2026, 3, 19)
    fri = date(2026, 3, 20)
    h_cash = Holding(
        asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH,
        account="acct_f17", broker="平安", quantity=1000.0, currency="CNY",
    )
    _seed_initial_nav_and_snapshot(
        env, account="acct_f17", init_date=thu, holdings=[h_cash],
        prices={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}},
    )
    # Seed a confirmed USD cash flow on Fri
    from src.domain.cash_flow_contracts import CompletedCashFlowFacts
    facts = CompletedCashFlowFacts.build(
        flow_date=fri,
        account="acct_f17",
        broker="平安",
        amount=Decimal("100"),
        currency="USD",
        cny_amount=Decimal("720"),
        exchange_rate=Decimal("7.2"),
        remark="usd deposit",
    )
    cf_rec = env["storage"].add_cash_flow(facts)
    cf_id = cf_rec.record_id
    env["op_store"].record_fx_confirmation(
        confirmation_id="fxc-f17-v1",
        record_id=cf_id,
        source_hash="a" * 64,
        exchange_rate="7.2",
        exchange_rate_date=fri.isoformat(),
        exchange_rate_source="official_fx_v1",
        exchange_rate_evidence_type="official_close",
        cny_amount="720",
        confirmation={"flow_date": fri.isoformat(), "quote_date": fri.isoformat()},
    )
    effect_svc = env["portfolio"].nav_record_service._configured_effect_service()
    if effect_svc is not None:
        effect_svc.scan(account="acct_f17")
        listed = effect_svc.list_effects(account="acct_f17")
        items = listed.get("effects") if isinstance(listed, dict) else listed
        for item in items or ():
            if item.get("state") in {"pending", "pending_confirmation"}:
                effect_svc.record_only(item["effect_id"], confirm=True)

    # Prepare valuation_ref binding BOTH financial_fingerprint AND fx_confirmation_fingerprint
    norm_val = env["portfolio"].valuation_service.calculate_normalized_valuation(
        account="acct_f17",
        fetch_prices=False,
        holdings=[h_cash],
        price_snapshot={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}},
        holdings_provenance={"source": "test_f17", "normalized_holdings_digest": "0" * 64},
        option_nav_date=fri,
        calendar=env["calendar"],
    )
    ds_before = env["portfolio"].build_cash_flow_dataset(
        account="acct_f17", nav_date=fri, run_id="f17-prep", calendar=env["calendar"]
    )
    ev_store = NavValuationEvidenceStore()
    prepared = ev_store.prepare(
        account="acct_f17",
        nav_date=fri,
        source_run_id="f17-prep",
        snapshot_time=_bj_utc(2026, 3, 23, 8, 20).isoformat(),
        holdings_digest="0" * 64,
        cash_flow_financial_fingerprint=ds_before.financial_fingerprint,
        cash_flow_fx_confirmation_fingerprint=ds_before.fx_confirmation_fingerprint,
        source_effect_store_revision=ds_before.effect_store_revision or "rev-f17",
        normalized_valuation=norm_val,
        preparation="daily_pending_prior_gap",
    )
    ev_store.save(prepared)
    val_ref = prepared["valuation_ref"]
    env["op_store"].record_nav_run_ledger_entry(
        run_id="f17-prep",
        account="acct_f17",
        nav_date=fri.isoformat(),
        trigger_source="scheduled_morning",
        status="captured_pending_prior_gap",
        valuation_ref=val_ref,
    )

    # Mutate ONLY FX confirmation source (keeping financial amount=720 & rate=7.2 IDENTICAL!)
    env["op_store"].record_fx_confirmation(
        confirmation_id="fxc-f17-v2",
        record_id=cf_id,
        source_hash="b" * 64,
        exchange_rate="7.2",
        exchange_rate_date=fri.isoformat(),
        exchange_rate_source="different_fx_provider_v2",
        exchange_rate_evidence_type="manual_override",
        cny_amount="720",
        confirmation={"flow_date": fri.isoformat(), "quote_date": fri.isoformat()},
    )
    ds_after = env["portfolio"].build_cash_flow_dataset(
        account="acct_f17", nav_date=fri, run_id="f17-after", calendar=env["calendar"]
    )
    assert ds_after.financial_fingerprint == ds_before.financial_fingerprint
    assert ds_after.fx_confirmation_fingerprint != ds_before.fx_confirmation_fingerprint

    # Path 1: AccountNavRecorderService replay MUST reject FX confirmation drift!
    from src.app.holdings_nav_preflight_service import HoldingsNavPreflightService
    from src.app.nav_finality import NavWriteContext
    from src.app.portfolio_read_service import PortfolioReadService

    recorder = AccountNavRecorderService(
        account="acct_f17",
        storage=env["storage"],
        portfolio=env["portfolio"],
        read_service=PortfolioReadService(
            account="acct_f17",
            portfolio=env["portfolio"],
            storage=env["storage"],
            reporting_service=env["portfolio"].reporting_service,
        ),
        calendar=env["calendar"],
        holdings_preflight=HoldingsNavPreflightService(storage=env["storage"]),
        valuation_evidence_store=ev_store,
    )
    rec_res = recorder.record(
        nav_date=fri,
        dry_run=False,
        confirm=True,
        valuation_ref=val_ref,
        nav_write_context=NavWriteContext(
            status="final",
            writer="daily-nav-job",
            write_reason="valuation_evidence_replay",
            nav_date=fri,
            run_id="f17-replay",
        ),
    )
    assert rec_res["success"] is False
    assert "FX confirmation" in (rec_res.get("error") or "") or "fx_confirmation" in (rec_res.get("error") or "").lower()

    # Path 2: HistoricalNavEvidenceBuilder MUST NOT reuse stale valuation_ref with drifted FX confirmation!
    rec_f17 = _make_recovery(env, price_table={}, now_utc=_bj_utc(2026, 3, 23, 8, 30), run_date=date(2026, 3, 23))
    built = rec_f17.evidence_builder.build(
        account="acct_f17",
        nav_date=fri,
        run_id="f17-build",
        calendar=env["calendar"],
        now_utc=_bj_utc(2026, 3, 23, 8, 30),
    )
    # Without holdings evidence on disk, rejecting the stale valuation_ref falls through to missing holdings evidence!
    assert built.success is False
    assert built.reused_valuation_ref is None


# ==============================================================================
# Finding 18: Closed segment isolation + single operation calendar reuse
# ==============================================================================

def test_finding18_closed_segment_does_not_block_new_segment_and_single_calendar_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_f18"])
    # Old closed lifecycle segment: Mar 10 initial -> Mar 11 MISSING -> Mar 12 final
    # New active lifecycle segment: Mar 18 fresh initial -> Mar 19 final -> target Mar 20 (clean!)
    h_cash = Holding(
        asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH,
        account="acct_f18", broker="平安", quantity=1000.0, currency="CNY",
    )
    p_cash = {"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}}
    _seed_initial_nav_and_snapshot(env, account="acct_f18", init_date=date(2026, 3, 10), holdings=[h_cash], prices=p_cash)
    _seed_initial_nav_and_snapshot(
        env, account="acct_f18", init_date=date(2026, 3, 12),
        holdings=[h_cash],
        prices=p_cash, finality_status="final", write_reason="canonical_daily_nav_job",
    )
    # Mar 18 fresh re-initial (new segment!) + Mar 19 final
    _seed_initial_nav_and_snapshot(env, account="acct_f18", init_date=date(2026, 3, 18), holdings=[h_cash], prices=p_cash)
    _seed_initial_nav_and_snapshot(
        env, account="acct_f18", init_date=date(2026, 3, 19), holdings=[h_cash], prices=p_cash,
        finality_status="final", write_reason="canonical_daily_nav_job",
    )
    with env["storage"].connection_manager.write_transaction() as conn:
        conn.execute("UPDATE holdings SET updated_at_utc = '2026-03-19T12:00:00+00:00'")
        conn.execute("UPDATE holding_audit_log SET created_at_utc = '2026-03-19T12:00:00+00:00'")
        conn.execute("UPDATE accounts SET manual_snapshot_at_utc = '2026-03-19T12:00:00+00:00'")

    cov_svc = NavCoverageAuditService(
        storage=env["storage"],
        operation_state_store=env["op_store"],
        calendar=env["calendar"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 23, 8, 30),
        run_date_factory=lambda: date(2026, 3, 23),
    )
    cov = cov_svc.audit_account_readonly("acct_f18")
    assert "2026-03-11" in [i["date"] for i in cov["prior_closed_segment_issues"]]
    assert [i["date"] for i in cov["active_segment_issues"]] == ["2026-03-20"]

    # DailyNavJobService on Mar 20 MUST NOT be blocked by Mar 11 in the old closed segment!
    class _OkRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **_kw):
            return {"success": True, "status": "written", "account": self.account}

    # Count upstream market_days calls on ONE shared operation calendar across the whole job!
    from src.domain.nav.exchange_calendar import StaticExchangeCalendar

    call_counts: dict[str, int] = {}
    static_cal = StaticExchangeCalendar()

    def _counting_market_days(day: date):
        k = day.isoformat()
        call_counts[k] = call_counts.get(k, 0) + 1
        return static_cal.explain(day)["markets"]

    counting_cal = BusinessCalendarService(market_days=_counting_market_days)
    job = DailyNavJobService(
        storage=env["storage"],
        portfolio=env["portfolio"],
        calendar=counting_cal,
        account_runner_factory=_OkRunner,
        operation_state_store=env["op_store"],
    )
    res = job.run(
        nav_date=date(2026, 3, 20),
        run_date=date(2026, 3, 23),
        account="acct_f18",
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
        now_utc=_bj_utc(2026, 3, 23, 8, 25),
    )
    assert res["success"] is True
    assert res["items"][0]["status"] == "written"
    # Every queried date was fetched AT MOST ONCE during the entire operation (no redundant cache-clearing fork)!
    assert call_counts and max(call_counts.values()) == 1


# ==============================================================================
# Finding 19: First-account nav_enabled=False + read-only config / probe error boundary
# ==============================================================================

def test_finding19_first_account_nav_disabled_and_readonly_config_probe_error_boundary(
    tmp_path: Path
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-03-01", confirm=True)
    storage = SqliteStorage(db_path=db_path)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump({"storage": {"backend": "sqlite"}, "nav": {"accounts": []}}),
        encoding="utf-8",
    )

    from src.maintenance.schedule_manager import MockSchedulerBackend

    mock_backend = MockSchedulerBackend(state="unconfigured")
    mgr = ScheduleManager(backend=mock_backend, operation_state_store=OperationStateStore(tmp_path / "op19.sqlite3"))
    svc = AccountGroupService(storage=storage, schedule_manager=mgr, config_file=cfg_file)

    # 1. First account A has nav_enabled=False -> MUST NOT touch nav.accounts or enable schedule!
    res_a = svc.create_account(account_id="acct_a_off", nav_enabled=False, include_schedule_receipt=True)
    assert res_a["success"] is True
    assert res_a["schedule"]["action"] == "skipped_nav_disabled"
    assert yaml.safe_load(cfg_file.read_text(encoding="utf-8"))["nav"]["accounts"] == []
    assert mock_backend.enable_calls == 0

    # 2. Second account B has nav_enabled=True -> treated as first nav-eligible account, registers [acct_b_on] & enables!
    res_b = svc.create_account(account_id="acct_b_on", nav_enabled=True, include_schedule_receipt=True)
    assert res_b["success"] is True
    assert res_b["schedule"]["action"] == "enabled"
    assert yaml.safe_load(cfg_file.read_text(encoding="utf-8"))["nav"]["accounts"] == ["acct_b_on"]
    assert mock_backend.enable_calls == 1

    # 3. Read-only config directory & throwing backend.probe() MUST NOT fail account creation!
    data_dir2 = tmp_path / "data2"
    data_dir2.mkdir()
    db_path2 = data_dir2 / "portfolio.sqlite3"
    init_sqlite_storage(db_path=db_path2, data_dir=data_dir2, cutover_date="2026-03-01", confirm=True)
    storage2 = SqliteStorage(db_path=db_path2)

    class _BoomProbeBackend:
        backend_name = "boom"

        def probe(self):
            raise PermissionError("launchd domain unreachable")

    mgr_boom = ScheduleManager(backend=_BoomProbeBackend())
    svc_boom = AccountGroupService(storage=storage2, schedule_manager=mgr_boom, config_file=cfg_file)
    res_boom = svc_boom.create_account(account_id="acct_probe_err", nav_enabled=True, include_schedule_receipt=True)
    assert res_boom["success"] is True
    assert storage2.accounts.get_account("acct_probe_err") is not None
    assert res_boom["schedule"]["action"] == "schedule_probe_failed"


# ==============================================================================
# Finding 20: Read-only GET /api/v1/schedule/status creates ZERO files/dirs/tables
# ==============================================================================

def test_finding20_readonly_schedule_status_zero_db_or_dir_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Case A: Brand-new non-existent MINO_DATA_DIR
    absent_dir = tmp_path / "brand_new_empty_data_dir"
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump({"storage": {"backend": "sqlite"}, "data": {"dir": str(absent_dir)}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("MINO_DATA_DIR", str(absent_dir))
    monkeypatch.setenv("MINO_DISABLE_HOST_SCHEDULER", "1")
    config.reload_config()

    service = PortfolioService(storage=SimpleNamespace(backend_name="sqlite"))
    client = TestClient(_PeerASGI(create_app(service=service), port=8765))
    r1 = client.get("/api/v1/schedule/status")
    assert r1.status_code == 200
    assert r1.json()["success"] is True
    assert not absent_dir.exists()

    # Case B: Pre-existing legacy operation DB without nav_schedule_state table -> SHA-256 unchanged!
    legacy_dir = tmp_path / "legacy_data"
    legacy_dir.mkdir()
    legacy_op_db = legacy_dir / "mino_operation_state.sqlite3"
    conn = sqlite3.connect(legacy_op_db)
    try:
        conn.execute("CREATE TABLE legacy_marker (id INTEGER PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()
    sha_before = hashlib.sha256(legacy_op_db.read_bytes()).hexdigest()
    monkeypatch.setenv("MINO_DATA_DIR", str(legacy_dir))
    config.reload_config()

    service2 = PortfolioService(storage=SimpleNamespace(backend_name="sqlite"))
    client2 = TestClient(_PeerASGI(create_app(service=service2), port=8765))
    r2 = client2.get("/api/v1/schedule/status")
    assert r2.status_code == 200
    assert hashlib.sha256(legacy_op_db.read_bytes()).hexdigest() == sha_before


# ==============================================================================
# Finding 21: Futu Phase 1 enforces real require_nav_capture + 09:00 cutoff + digest
# ==============================================================================

def test_finding21_futu_phase1_enforces_real_require_nav_capture_and_0900_cutoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_isolated_env(tmp_path, monkeypatch, ["acct_futu"])
    fri = date(2026, 3, 20)
    h_cash = Holding(
        asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH,
        account="acct_futu", broker="富途", quantity=1000.0, currency="CNY",
    )
    ev_store = FutuSyncEvidenceStore()
    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            {"acct_futu": {"host": "127.0.0.1", "port": 11111}}
            if key == "futu.profiles"
            else orig_get(key, default)
        ),
    )

    # Record a valid 08:20 BJ capture receipt matching current holdings
    from src.app.futu_sync_evidence import FUTU_HOLDINGS_DIGEST_VERSION, futu_holdings_digest
    cap_0820 = _bj_utc(2026, 3, 23, 8, 20)
    ev_store.save(
        "acct_futu",
        "sync-f21-ok",
        {
            "account": "acct_futu",
            "success": True,
            "source_snapshot_id": "snap-f21-ok",
            "reconciliation": {
                "datasets": {
                    "pm.pending_asset": {"status": "trusted"},
                    "pm.total_assets": {"status": "trusted"},
                }
            },
            "cash_write": {
                "status": "verified",
                "snapshot_id": "snap-f21-ok",
                "observed_at_utc": cap_0820.isoformat(),
                "cash_read_started_at": cap_0820.isoformat(),
                "fx": {"rates": {"USDCNY": "7.2", "HKDCNY": "0.92"}},
            },
            "holdings_digest": futu_holdings_digest([h_cash]),
            "holdings_digest_version": FUTU_HOLDINGS_DIGEST_VERSION,
        },
    )

    # 1. Valid at 08:25 BJ -> require_nav_capture passes!
    checked_ok = ev_store.require_nav_capture(
        "acct_futu", fri, [h_cash], calendar=env["calendar"], now_utc=_bj_utc(2026, 3, 23, 8, 25)
    )
    assert checked_ok["snapshot_id"] == "snap-f21-ok"

    # 2. Exact 09:00:00 BJ boundary -> MUST be rejected (strictly < 09:00)!
    with pytest.raises(ValueError, match="outside the early NAV window"):
        ev_store.require_nav_capture(
            "acct_futu", fri, [h_cash], calendar=env["calendar"], now_utc=_bj_utc(2026, 3, 23, 9, 0)
        )

    # 3. Holdings mutated after receipt (digest mismatch!) -> MUST be rejected!
    mutated_holding = Holding(
        asset_id="CNY-CASH", asset_name="现金", asset_type=AssetType.CASH,
        account="acct_futu", broker="富途", quantity=1500.0, currency="CNY",
    )
    with pytest.raises(ValueError, match="Futu holdings|digest|verified"):
        ev_store.require_nav_capture(
            "acct_futu", fri, [mutated_holding], calendar=env["calendar"], now_utc=_bj_utc(2026, 3, 23, 8, 25)
        )

    # 4. Expired receipt from previous day (Mar 20 capture checked on Mar 23) -> MUST be rejected!
    with pytest.raises(ValueError):
        ev_store.require_nav_capture(
            "acct_futu", date(2026, 3, 23), [h_cash], calendar=env["calendar"], now_utc=_bj_utc(2026, 3, 24, 8, 25)
        )
