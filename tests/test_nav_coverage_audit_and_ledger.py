"""Slice 2 tests: local NAV run ledger (no-Feishu), policy precedence, lifecycle coverage & freshness."""
from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from zoneinfo import ZoneInfo

from src.app.business_calendar_service import BusinessCalendarService
from src.app.nav_coverage_audit_service import (
    NavCoverageAuditService,
    summarize_nav_coverage_for_overview,
)
from src.app.operation_state import OperationStateStore
from src.domain.nav.coverage import evaluate_account_nav_coverage
from src.models import AssetType, Holding, NAVHistory
from src.service.application import PortfolioService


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


def _anchor_details(day_str: str, status: str) -> dict:
    writer = "init-nav" if status == "initial" else "close-nav"
    return {
        "finality": {
            "version": 1,
            "status": status,
            "nav_date": day_str,
            "valuation_as_of": f"{day_str}T08:15:00+08:00",
            "writer": writer,
            "write_reason": f"nav_history_{status}",
        },
        "snapshot_status": "complete",
        "snapshot_persisted": True,
    }


def test_nav_run_ledger_persists_when_feishu_notifications_disabled(tmp_path, monkeypatch):
    from src import config

    op_store = OperationStateStore(tmp_path / "ops.sqlite3")
    monkeypatch.setattr(config, "feishu_notifications_enabled", lambda: False)
    monkeypatch.setattr(config, "parse_explicit_nav_accounts", lambda _raw: (["acct_a"], None))
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            "static"
            if key == "nav.calendar_source"
            else ({"acct_a": {}} if key == "accounts" else default)
        ),
    )

    class FakeStorage:
        backend_name = "sqlite"

        def audit_nav_history_duplicates(self, account=None):
            return {"success": True, "duplicate_group_count": 0}

        def get_nav_on_date(self, account, nav_date):
            return None

    svc = PortfolioService(
        storage=FakeStorage(),
        portfolio=SimpleNamespace(reporting_service=object()),
        default_account="acct_a",
        operation_state_store=op_store,
    )
    # Trigger a confirmed write run that fails downstream -> receipt skipped due to no Feishu,
    # YET local nav_run_ledger MUST record the run!
    res = svc.daily_nav_job(
        nav_date="2026-12-28",
        account="acct_a",
        dry_run=False,
        confirm=True,
        run_id="run-no-feishu-1",
    )
    assert res["receipt"]["reason"] == "notifications_disabled"
    entries = op_store.list_nav_run_ledger("acct_a")
    assert len(entries) >= 1
    assert entries[0]["run_id"] == "run-no-feishu-1"


def test_local_recovery_policy_disable_overrides_stale_config_across_restart(tmp_path, monkeypatch):
    from src import config

    db_path = tmp_path / "ops.sqlite3"
    # Config says enabled=True
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            {"acct_a": {"enabled": True}} if key == "nav.auto_recovery.accounts" else default
        ),
    )

    store1 = OperationStateStore(db_path)
    # Before any local override, config seed enables it
    assert store1.is_account_auto_recovery_enabled("acct_a") is True

    # User explicitly disables locally
    store1.set_account_recovery_policy("acct_a", enabled=False, actor="user", reason="pause")
    assert store1.is_account_auto_recovery_enabled("acct_a") is False

    # Simulate service restart (new store instance) with config STILL saying enabled=True
    store2 = OperationStateStore(db_path)
    assert store2.is_account_auto_recovery_enabled("acct_a") is False


def test_lifecycle_segments_empty_creation_before_initial_closed_reopen_and_legacy():
    cal = BusinessCalendarService.from_static_exchange_calendar()
    bj = ZoneInfo("Asia/Shanghai")
    now_tue = datetime(2026, 12, 29, 8, 30, tzinfo=bj).astimezone(timezone.utc)

    # 1. Account created Monday (2026-12-21), funded & initialized Friday (2026-12-25) ->
    # Mon-Thu are pre_inception (NEVER missed), Mon 2026-12-28 is final -> healthy!
    cov_init = evaluate_account_nav_coverage(
        account="acct_new",
        nav_rows=[
            {"date": "2026-12-25", "details": _anchor_details("2026-12-25", "initial")},
            {"date": "2026-12-28", "details": _final_details("2026-12-28")},
        ],
        run_date=date(2026, 12, 29),
        now_utc=now_tue,
        calendar=cal,
    )
    assert cov_init["overall_status"] == "healthy"
    assert cov_init["counts"]["missed"] == 0
    assert cov_init["latest_final_date"] == "2026-12-28"

    # 2. Closed then reopened -> gap between closed and new initial is post_closed, NEVER missed
    cov_reopen = evaluate_account_nav_coverage(
        account="acct_reopen",
        nav_rows=[
            {"date": "2026-12-14", "details": _anchor_details("2026-12-14", "initial")},
            {"date": "2026-12-15", "details": _anchor_details("2026-12-15", "closed")},
            # Dec 16-23 closed period
            {"date": "2026-12-24", "details": _anchor_details("2026-12-24", "initial")},
            {"date": "2026-12-25", "details": _final_details("2026-12-25")},
            {"date": "2026-12-28", "details": _final_details("2026-12-28")},
        ],
        run_date=date(2026, 12, 29),
        now_utc=now_tue,
        calendar=cal,
    )
    assert cov_reopen["overall_status"] == "healthy"
    assert cov_reopen["counts"]["missed"] == 0

    # 3. Legacy account without initial row -> starts at earliest NAV, true gap AFTER earliest IS caught
    cov_legacy = evaluate_account_nav_coverage(
        account="acct_legacy",
        nav_rows=[
            {"date": "2026-12-23", "details": _final_details("2026-12-23")},
            # Missing 2026-12-24 and 2026-12-25 (both open days!)
            {"date": "2026-12-28", "details": _final_details("2026-12-28")},
        ],
        run_date=date(2026, 12, 29),
        now_utc=now_tue,
        calendar=cal,
    )
    assert cov_legacy["legacy_without_initial_anchor"] is True
    assert cov_legacy["counts"]["missed"] == 2
    assert [i["date"] for i in cov_legacy["issues"]] == ["2026-12-24", "2026-12-25"]
    assert cov_legacy["issues"][0]["affected_downstream_dates"] == ["2026-12-28"]

    # 4. Uninitialized account with holdings vs completely empty
    cov_empty = evaluate_account_nav_coverage(
        account="acct_empty",
        nav_rows=[],
        run_date=date(2026, 12, 29),
        now_utc=now_tue,
        calendar=cal,
        has_positive_holdings_or_funding=False,
    )
    assert cov_empty["initialization_state"] == "uninitialized_empty"
    assert cov_empty["overall_status"] == "healthy"

    cov_needs_init = evaluate_account_nav_coverage(
        account="acct_funded",
        nav_rows=[],
        run_date=date(2026, 12, 29),
        now_utc=now_tue,
        calendar=cal,
        has_positive_holdings_or_funding=True,
    )
    assert cov_needs_init["initialization_state"] == "initialization_required"
    assert cov_needs_init["overall_status"] == "attention"


def test_freshness_checked_readonly_audit_detects_clock_advance_and_live_policy_changes(tmp_path):
    op_path = tmp_path / "ops.sqlite3"
    op_store = OperationStateStore(op_path)
    cal = BusinessCalendarService.from_static_exchange_calendar()
    bj = ZoneInfo("Asia/Shanghai")

    class FakeStorage:
        backend_name = "sqlite"

        def __init__(self):
            self.navs = [
                NAVHistory(
                    record_id="r1",
                    account="acct_a",
                    date=date(2026, 12, 24),
                    total_value=1000.0,
                    shares=1000.0,
                    nav=1.0,
                    details=_final_details("2026-12-24"),
                )
            ]

        def get_nav_history(self, account, days=99999):
            return list(self.navs)

        def get_holdings(self, account=None, include_empty=False):
            return [
                Holding(
                    asset_id="600519.SH",
                    asset_name="贵州茅台",
                    asset_type=AssetType.A_STOCK,
                    account="acct_a",
                    broker="招商证券",
                    quantity=10,
                    currency="CNY",
                )
            ]

    storage = FakeStorage()
    current_day = [date(2026, 12, 25)]
    current_now = [datetime(2026, 12, 25, 8, 30, tzinfo=bj).astimezone(timezone.utc)]

    svc = NavCoverageAuditService(
        storage=storage,
        operation_state_store=op_store,
        calendar=cal,
        run_date_factory=lambda: current_day[0],
        now_utc_factory=lambda: current_now[0],
    )

    # Day 1 (Fri 2026-12-25 08:30): Thu Dec 24 is final -> healthy snapshot persisted
    snap1 = svc.refresh_account_coverage("acct_a")
    assert snap1["overall_status"] == "healthy"
    assert summarize_nav_coverage_for_overview(snap1)["show_alert"] is False

    # Same day: toggle auto_recovery_enabled -> live overlay reflects immediately without rewriting nav_history
    op_store.set_account_recovery_policy("acct_a", enabled=True, actor="user")
    fresh_same_day = svc.get_fresh_account_coverage_readonly("acct_a")
    assert fresh_same_day["auto_recovery_enabled"] is True

    # Advance clock across weekend to Tue 2026-12-29 08:30 WITHOUT running any job or refresh ->
    # read-only path MUST NOT return stale healthy snapshot; immediately detects Dec 25 & Dec 28 missed!
    current_day[0] = date(2026, 12, 29)
    current_now[0] = datetime(2026, 12, 29, 8, 30, tzinfo=bj).astimezone(timezone.utc)
    fresh_later = svc.get_fresh_account_coverage_readonly("acct_a")
    assert fresh_later["overall_status"] == "attention"
    assert [i["date"] for i in fresh_later["issues"]] == ["2026-12-25", "2026-12-28"]
    summary = summarize_nav_coverage_for_overview(fresh_later)
    assert summary["show_alert"] is True
    assert summary["missed_count"] == 2

    # Open recovery intent MUST force overall_status="blocked" and read-only audit does NOT modify intent
    op_store.create_nav_recovery_intent(
        intent_id="intent-1",
        account="acct_a",
        gap_date="2026-12-25",
        plan_digest="a" * 64,
        valuation_ref="nav-valuation-evidence:v1:acct_a:2026-12-25:" + "b" * 64,
        target_nav_digest="c" * 64,
        target_snapshot_digest="d" * 64,
        plan={"downstream": []},
        state="applying",
    )
    blocked_view = svc.get_fresh_account_coverage_readonly("acct_a")
    assert blocked_view["overall_status"] == "blocked"
    assert blocked_view["counts"]["pending_recovery_intent"] == 1
    assert op_store.get_nav_recovery_intent("intent-1")["state"] == "applying"


def test_sqlite_manual_only_daily_nav_job_default_config_makes_zero_opend_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Verify PortfolioService.daily_nav_job on SQLite manual-only WITHOUT explicit nav.calendar_source
    defaults to static exchange calendar and makes ZERO OpenD socket attempts."""
    from src import config
    from src.service.application import PortfolioService
    from src.storage.sqlite.backup import init_sqlite_storage
    from src.storage.sqlite.storage import SqliteStorage

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    op_db = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-04-01", confirm=True)
    storage = SqliteStorage(db_path=db_path)
    storage.accounts.create_account(account_id="manual_zero_opend", display_name="Manual", sync_mode="manual")
    op_store = OperationStateStore(op_db)

    orig_get = config.get

    def _cfg_get(key, default=None):
        if key == "nav.calendar_source":
            return None
        if key == "futu.profiles":
            return {}
        if key == "nav.accounts":
            return ["manual_zero_opend"]
        if key == "notifications.feishu.enabled":
            return False
        return orig_get(key, default)

    monkeypatch.setattr(config, "get", _cfg_get)
    svc = PortfolioService(storage=storage, operation_state_store=op_store)
    res = svc.daily_nav_job(
        account="manual_zero_opend",
        nav_date="2026-03-21",
        dry_run=True,
    )
    assert res["status"] == "skipped_non_business_day"
    assert not (tmp_path / "isolated_home" / ".com.futunn.FutuOpenD").exists()
