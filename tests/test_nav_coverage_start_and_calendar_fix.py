"""Plan A regressions: account coverage_start_date, 2027 exchange calendar, OpenD rate-limit elimination,
and intraday (>09:00 BJ) replay of sealed morning Phase 1 valuation_ref."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest

from src import config
from src.app.business_calendar_service import (
    BusinessCalendarService,
    TradingCalendarUnavailableError,
)
from src.app.nav_coverage_audit_service import NavCoverageAuditService
from src.app.nav_valuation_evidence_service import NavValuationEvidenceStore
from src.app.operation_state import OperationStateStore
from src.app.operation_state._nav_coverage_mixin import (
    NAV_COVERAGE_SCHEMA_VERSION,
    read_nav_coverage_state_readonly,
)
from src.app.operation_state._schema import verify_operation_state_schema_readonly
from src.cli.main import build_parser_and_registry, main as cli_main
from src.domain.cash_flow_contracts import CompletedCashFlowFacts, ManualCashFlowFacts
from src.domain.nav.coverage import evaluate_account_nav_coverage
from src.domain.nav.exchange_calendar import (
    COVERAGE_END,
    COVERAGE_START,
    StaticExchangeCalendarProvider,
    _CN_WEEKDAY_HOLIDAYS,
    _HALF_DAYS_BY_MARKET,
    _HK_WEEKDAY_HOLIDAYS,
    _HOLIDAYS_BY_MARKET,
    _US_WEEKDAY_HOLIDAYS,
)
from src.models import AssetType, Holding, NAVHistory
from src.portfolio import PortfolioManager
from src.service.application import PortfolioService
from src.service.http import create_app
from src.storage.sqlite.backup import (
    backup_consistent_recovery,
    init_sqlite_storage,
    restore_consistent_recovery,
)
from src.storage.sqlite.storage import SqliteStorage
from src.web.repository import WebRepository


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


def _legacy_details() -> dict:
    return {}


# =====================================================================
# 1. Official 2027 CN/HK/US Exchange Calendar Verification
# =====================================================================


def test_official_2027_exchange_calendar_dates_weekday_only_and_disjoint_half_days():
    assert COVERAGE_START == date(2024, 1, 1)
    assert COVERAGE_END == date(2027, 12, 31)

    for market, holidays in _HOLIDAYS_BY_MARKET.items():
        for d in holidays:
            assert d.weekday() < 5, f"{market} holiday {d} must be Mon-Fri"
        half_days = _HALF_DAYS_BY_MARKET[market]
        for hd in half_days:
            assert hd.weekday() < 5, f"{market} half-day {hd} must be Mon-Fri"
        assert holidays.isdisjoint(half_days), f"{market} half-days overlap holidays: {holidays & half_days}"

    cn_2027 = {d for d in _CN_WEEKDAY_HOLIDAYS if d.year == 2027}
    hk_2027 = {d for d in _HK_WEEKDAY_HOLIDAYS if d.year == 2027}
    us_2027 = {d for d in _US_WEEKDAY_HOLIDAYS if d.year == 2027}
    assert cn_2027 == {
        date(2027, 1, 1),
        date(2027, 2, 5), date(2027, 2, 8), date(2027, 2, 9), date(2027, 2, 10),
        date(2027, 2, 11), date(2027, 2, 12),
        date(2027, 4, 5),
        date(2027, 5, 3), date(2027, 5, 4), date(2027, 5, 5),
        date(2027, 6, 9),
        date(2027, 9, 15),
        date(2027, 10, 1), date(2027, 10, 4), date(2027, 10, 5), date(2027, 10, 6),
        date(2027, 10, 7),
    }
    assert len(cn_2027) == 18

    assert hk_2027 == {
        date(2027, 1, 1),
        date(2027, 2, 8), date(2027, 2, 9),
        date(2027, 3, 26), date(2027, 3, 29),
        date(2027, 4, 5),
        date(2027, 5, 13),
        date(2027, 6, 9),
        date(2027, 7, 1),
        date(2027, 9, 16),
        date(2027, 10, 1), date(2027, 10, 8),
        date(2027, 12, 27),
    }
    assert len(hk_2027) == 13
    assert {d for d in _HALF_DAYS_BY_MARKET["HK"] if d.year == 2027} == {
        date(2027, 2, 5), date(2027, 12, 24), date(2027, 12, 31),
    }

    assert us_2027 == {
        date(2027, 1, 1), date(2027, 1, 18), date(2027, 2, 15),
        date(2027, 3, 26), date(2027, 5, 31), date(2027, 6, 18),
        date(2027, 7, 5), date(2027, 9, 6), date(2027, 11, 25),
        date(2027, 12, 24),
    }
    assert len(us_2027) == 10
    assert {d for d in _HALF_DAYS_BY_MARKET["US"] if d.year == 2027} == {date(2027, 11, 26)}

    provider = StaticExchangeCalendarProvider()
    cn_open_2027 = sum(
        1
        for ordinal in range(date(2027, 1, 1).toordinal(), date(2027, 12, 31).toordinal() + 1)
        if provider.day_state("CN", date.fromordinal(ordinal))[0] is True
    )
    assert cn_open_2027 == 243


# =====================================================================
# 2. OpenD Rate-Limit Elimination on Multi-Year Historical Coverage Scans
# =====================================================================


def test_three_year_legacy_coverage_scan_makes_zero_opend_calls_and_marks_2024_01_01_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Simulate ECS config (futu.profiles configured, nav.calendar_source unset) on a 3-year
    legacy account WITHOUT coverage_start_date: zero OpenD calls inside 2024-2027 and
    2024-01-01 accurately classified as closed_market (never calendar_unknown)."""
    opend_calls: list[tuple[str, str, str]] = []

    class ForbiddenInRangeContext:
        def request_trading_days(self, *, market, start, end):
            opend_calls.append((market, start, end))
            return (-1, "频率太高，请求失败，每30秒最多30次")

        def close(self):
            pass

    monkeypatch.setitem(
        sys.modules,
        "futu",
        SimpleNamespace(
            OpenQuoteContext=lambda **_kw: ForbiddenInRangeContext(),
            TradeDateMarket=SimpleNamespace(CN="CN", HK="HK", US="US"),
            RET_OK=0,
        ),
    )
    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            None
            if key == "nav.calendar_source"
            else ({"lx": {"trd_env": "REAL"}} if key == "futu.profiles" else orig_get(key, default))
        ),
    )

    class LegacyStorage:
        backend_name = "sqlite"

        def get_nav_history(self, account, days=99999):
            return [
                NAVHistory(record_id="r0", account="lx", date=date(2023, 12, 31), total_value=100.0, shares=100.0, nav=1.0, details={}),
                NAVHistory(record_id="r1", account="lx", date=date(2024, 1, 31), total_value=101.0, shares=100.0, nav=1.01, details={}),
                NAVHistory(record_id="r2", account="lx", date=date(2026, 12, 29), total_value=150.0, shares=100.0, nav=1.5, details=_final_details("2026-12-29")),
            ]

        def get_holdings(self, account=None, include_empty=False):
            return [
                Holding(asset_id="00700", asset_name="腾讯", asset_type=AssetType.HK_STOCK, account="lx", broker="富途", quantity=100, currency="HKD")
            ]

    op_store = OperationStateStore(tmp_path / "ops.sqlite3")
    svc = NavCoverageAuditService(
        storage=LegacyStorage(),
        operation_state_store=op_store,
        run_date_factory=lambda: date(2026, 12, 31),
        now_utc_factory=lambda: datetime(2026, 12, 31, 8, 30, tzinfo=BJ).astimezone(timezone.utc),
    )

    cov = svc.audit_account_readonly("lx")
    assert opend_calls == [], f"Expected zero OpenD calls across 2023-12-31..2026-12-31, got {opend_calls}"
    day_map = {d["date"]: d for d in cov["days"]}
    assert day_map["2024-01-01"]["status"] == "closed_market"
    assert cov["counts"]["calendar_unknown"] == 0

    # Also verify passing a default BusinessCalendarService.from_config() (as DailyNavJobService does)
    # still routes coverage scan through static-first with zero OpenD RPC calls.
    default_opend_cal = BusinessCalendarService.from_config()
    assert default_opend_cal.calendar_source == "futu_opend"
    cov2 = svc.audit_account_readonly("lx", calendar=default_opend_cal)
    assert opend_calls == []
    assert cov2["counts"]["calendar_unknown"] == 0


def test_coverage_calendar_out_of_bounds_falls_back_to_opend_or_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
):
    opend_calls: list[tuple[str, str, str]] = []
    mode = {"fail": False}

    class FallbackContext:
        def request_trading_days(self, *, market, start, end):
            opend_calls.append((market, start, end))
            if mode["fail"]:
                return (-1, "频率太高，请求失败，每30秒最多30次")
            return (0, [{"time": end, "trade_date_type": "WHOLE"}] if market == "CN" else [])

        def close(self):
            pass

    monkeypatch.setitem(
        sys.modules,
        "futu",
        SimpleNamespace(
            OpenQuoteContext=lambda **_kw: FallbackContext(),
            TradeDateMarket=SimpleNamespace(CN="CN", HK="HK", US="US"),
            RET_OK=0,
        ),
    )
    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            None
            if key == "nav.calendar_source"
            else ({"lx": {"trd_env": "REAL"}} if key == "futu.profiles" else orig_get(key, default))
        ),
    )

    cal = BusinessCalendarService.from_coverage_config()
    assert cal.calendar_source == "static_with_opend_fallback"
    # In-coverage date: zero OpenD calls
    assert cal.is_business_day(date(2027, 1, 4)) is True
    assert opend_calls == []

    # Out-of-coverage weekday (2028-01-03): falls back to OpenD on demand
    assert cal.is_business_day(date(2028, 1, 3)) is True
    assert len(opend_calls) == 3

    # Out-of-coverage weekday when OpenD fails -> strictly fail-closed (never guesses closed!)
    mode["fail"] = True
    cal2 = BusinessCalendarService.from_coverage_config()
    with pytest.raises(TradingCalendarUnavailableError) as exc_info:
        cal2.explain(date(2028, 1, 3))
    assert exc_info.value.market_errors["CN"] == "opend_rate_limited"

    # Explicit nav.calendar_source="futu_opend" forces OpenD even inside 2024-2027
    opend_calls.clear()
    mode["fail"] = False
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            "futu_opend"
            if key == "nav.calendar_source"
            else ({"lx": {"trd_env": "REAL"}} if key == "futu.profiles" else orig_get(key, default))
        ),
    )
    forced_cal = BusinessCalendarService.from_coverage_config()
    assert forced_cal.calendar_source == "futu_opend"
    assert forced_cal.is_business_day(date(2026, 12, 30)) is True
    assert len(opend_calls) == 3


# =====================================================================
# 3. Domain coverage_start_date + Open Intents Fail-Closed + Schema Upgrade
# =====================================================================


def test_coverage_start_date_domain_rules_and_open_intent_never_hidden():
    window_calls: list[tuple[date, date]] = []
    provider = StaticExchangeCalendarProvider()

    def tracking_window(start: date, end: date, *, markets=None):
        window_calls.append((start, end))
        return provider.query_window(start, end, markets=markets)

    cal = BusinessCalendarService(
        market_days_window=tracking_window,
        calendar_source="static_exchange_calendar",
    )
    now_dec31 = datetime(2026, 12, 31, 8, 30, tzinfo=BJ).astimezone(timezone.utc)
    nav_rows = [
        {"date": "2023-12-31", "details": _legacy_details()},
        {"date": "2024-06-30", "details": _legacy_details()},
        {"date": "2025-12-31", "details": _legacy_details()},
        {"date": "2026-07-22", "details": _final_details("2026-07-22")},
        {"date": "2026-12-29", "details": _final_details("2026-12-29")},
    ]

    # With coverage_start_date=2026-12-29: pre-coverage history excluded from issues,
    # prefetch narrowed to [2026-12-29, 2026-12-31], only 2026-12-30 is missed.
    cov = evaluate_account_nav_coverage(
        account="lx",
        nav_rows=nav_rows,
        run_date=date(2026, 12, 31),
        now_utc=now_dec31,
        calendar=cal,
        coverage_start_date=date(2026, 12, 29),
    )
    assert cov["coverage_start_date"] == "2026-12-29"
    assert cov["effective_coverage_start_date"] == "2026-12-29"
    assert cov["pre_coverage_history_count"] == 4
    assert [i["date"] for i in cov["issues"]] == ["2026-12-30"]
    assert [i["date"] for i in cov["active_segment_issues"]] == ["2026-12-30"]
    assert cov["recoverable_gap_dates"] == ["2026-12-30"]
    assert cov["latest_final_date"] == "2026-12-29"
    assert len(window_calls) == 1  # single narrow prefetch window, not 3-year scan!

    # Non-final row ON coverage_start_date IS strictly audited and flagged as non_final!
    bad_anchor_rows = [
        {"date": "2023-12-31", "details": _legacy_details()},
        {"date": "2026-12-29", "details": _legacy_details()},  # missing finality!
    ]
    cov_bad = evaluate_account_nav_coverage(
        account="lx",
        nav_rows=bad_anchor_rows,
        run_date=date(2026, 12, 31),
        now_utc=now_dec31,
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
        coverage_start_date=date(2026, 12, 29),
    )
    assert cov_bad["overall_status"] == "blocked"
    assert cov_bad["issues"][0]["date"] == "2026-12-29"
    assert cov_bad["issues"][0]["status"] == "non_final"

    # HARD FAIL-CLOSED: unresolved open_intent BEFORE coverage_start_date MUST NOT be hidden!
    cov_intent = evaluate_account_nav_coverage(
        account="lx",
        nav_rows=nav_rows,
        run_date=date(2026, 12, 31),
        now_utc=now_dec31,
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
        coverage_start_date=date(2026, 12, 29),
        open_intents=[
            {
                "intent_id": "intent-pre-cov-1",
                "account": "lx",
                "gap_date": "2026-11-15",
                "state": "applying",
                "error_code": "applying_interrupted",
            }
        ],
    )
    assert cov_intent["overall_status"] == "blocked"
    assert cov_intent["counts"]["pending_recovery_intent"] == 1
    assert cov_intent["issues"][0]["date"] == "2026-11-15"
    assert cov_intent["issues"][0]["status"] == "pending_recovery_intent"
    assert cov_intent["issues"][0]["pre_coverage_open_intent"] is True
    assert any(
        i["status"] == "pending_recovery_intent" and i["date"] == "2026-11-15"
        for i in cov_intent["active_segment_issues"]
    )


def test_operation_state_v1_in_place_upgrade_and_backup_restore_compatibility(tmp_path: Path):
    """Simulate a real v0.2.54 mino_operation_state.sqlite3 (nav_coverage_schema_version=1,
    no coverage_start_date column): verify read-only tolerance, v1 bundle restore verification,
    idempotent in-place upgrade to v2 preserving existing rows, and v2 backup/restore round-trip."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-07-01", confirm=True)
    storage = SqliteStorage(db_path=db_path)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="manual")

    op_path = data_dir / "mino_operation_state.sqlite3"
    # Downgrade op_path to exact v0.2.54 schema (version="1", without coverage_start_date)
    conn = sqlite3.connect(op_path)
    try:
        conn.execute(
            """
            INSERT INTO nav_account_recovery_policy (
                account, auto_recovery_enabled, explicit_override,
                updated_at_utc, updated_by, reason
            ) VALUES ('lx', 1, 1, '2026-12-30T00:00:00+00:00', 'legacy_v0254', 'keep_me')
            """
        )
        conn.execute("ALTER TABLE nav_account_recovery_policy DROP COLUMN coverage_start_date")
        conn.execute(
            "UPDATE operation_meta SET value = '1' WHERE key = 'nav_coverage_schema_version'"
        )
        conn.commit()
    finally:
        conn.close()

    # 1. Read-only reads on unmigrated v1 DB work with zero writes!
    before_bytes = op_path.read_bytes()
    ro = read_nav_coverage_state_readonly(op_path, "lx")
    assert ro["recovery_policy"]["auto_recovery_enabled"] is True
    assert ro["recovery_policy"]["coverage_start_date"] is None
    assert op_path.read_bytes() == before_bytes

    # 2. v1 schema passes allow_pre_listener=True (used by backup/restore verification)
    ro_conn = sqlite3.connect(f"{op_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        meta_v1 = verify_operation_state_schema_readonly(ro_conn, allow_pre_listener=True)
        assert meta_v1["nav_coverage_schema_version"] == "1"
    finally:
        ro_conn.close()

    # 3. Backup of v1 DB verifies cleanly with restore_consistent_recovery(verify_only=True)
    bundle_v1 = tmp_path / "bundle_v1"
    backup_consistent_recovery(
        db_path=db_path, data_dir=data_dir, out_dir=bundle_v1, quiesce_mode="maintenance"
    )
    v1_verify = restore_consistent_recovery(
        from_dir=bundle_v1, target_data_dir=tmp_path / "restore_v1", verify_only=True
    )
    assert v1_verify["success"] is True

    # 4. In-place upgrade via OperationStateStore adds column idempotently & preserves existing row
    store = OperationStateStore(op_path)
    pol = store.get_account_recovery_policy("lx")
    assert pol["auto_recovery_enabled"] is True
    assert pol["explicit_override"] is True
    assert pol["reason"] == "keep_me"
    assert pol["coverage_start_date"] is None

    # Strict schema check (allow_pre_listener=False) now passes!
    ro_conn2 = sqlite3.connect(f"{op_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        meta_v2 = verify_operation_state_schema_readonly(ro_conn2)
        assert meta_v2["nav_coverage_schema_version"] == NAV_COVERAGE_SCHEMA_VERSION == "2"
    finally:
        ro_conn2.close()

    # 5. Setting coverage_start_date preserves auto_recovery_enabled and passes v2 backup/restore
    updated = store.set_account_coverage_start_date("lx", "2026-12-29", actor="operator", reason="legacy cutoff")
    assert updated["coverage_start_date"] == "2026-12-29"
    assert updated["auto_recovery_enabled"] is True
    assert updated["explicit_override"] is True

    bundle_v2 = tmp_path / "bundle_v2"
    backup_consistent_recovery(
        db_path=db_path, data_dir=data_dir, out_dir=bundle_v2, quiesce_mode="maintenance"
    )
    v2_restore_dir = tmp_path / "restore_v2"
    v2_restored = restore_consistent_recovery(
        from_dir=bundle_v2, target_data_dir=v2_restore_dir, verify_only=False, confirm=True
    )
    assert v2_restored["success"] is True
    restored_store = OperationStateStore(v2_restore_dir / "mino_operation_state.sqlite3")
    assert restored_store.get_account_coverage_start_date("lx") == "2026-12-29"


# =====================================================================
# 4. CLI, HTTP, Cache Invalidation, Validation & Web Consistency
# =====================================================================


def test_coverage_start_cli_http_validation_cache_invalidation_and_web_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-07-01", confirm=True)
    storage = SqliteStorage(db_path=db_path)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="manual")
    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2024, 1, 31), total_value=1000.0, shares=1000.0, nav=1.0, details={}
        ),
        overwrite_existing=True,
    )
    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2026, 12, 29), total_value=1200.0, shares=1000.0, nav=1.2,
            details=_final_details("2026-12-29"),
        ),
        overwrite_existing=True,
    )
    op_store = OperationStateStore(op_path)
    fixed_now = datetime(2026, 12, 31, 10, 30, tzinfo=BJ).astimezone(timezone.utc)
    fixed_day = date(2026, 12, 31)

    svc = PortfolioService(
        storage=storage,
        operation_state_store=op_store,
        now_utc_factory=lambda: fixed_now,
        run_date_factory=lambda: fixed_day,
    )

    # Seed cached nav_coverage_snapshots BEFORE setting coverage_start_date
    cov_svc = svc.nav_coverage_audit_service(
        now_utc_factory=lambda: fixed_now,
        run_date_factory=lambda: fixed_day,
    )
    snap_before = cov_svc.refresh_account_coverage("lx")
    assert len(snap_before["issues"]) > 500
    assert op_store.get_nav_coverage_snapshot("lx") is not None

    # Invalid dates, future dates, unknown accounts -> fail closed, zero writes
    for bad_date in ("2026-12-29T00:00:00", "2026-12-29 extra", "2026-2-5", "2026-02-30", "", 20261229, True):
        res_bad = svc.set_account_coverage_start_date(
            account="lx", coverage_start_date=bad_date, dry_run=False, confirm=True
        )
        assert res_bad["success"] is False
        assert res_bad["error_code"] == "INVALID_COVERAGE_START_DATE"

    res_future = svc.set_account_coverage_start_date(
        account="lx", coverage_start_date="2027-01-01", dry_run=False, confirm=True
    )
    assert res_future["success"] is False
    assert res_future["error_code"] == "INVALID_COVERAGE_START_DATE"

    res_unknown = svc.set_account_coverage_start_date(
        account="nonexistent", coverage_start_date="2026-12-29", dry_run=False, confirm=True
    )
    assert res_unknown["success"] is False
    assert res_unknown["error_code"] == "ACCOUNT_NOT_FOUND"

    # Dry-run preview returns exact before/after impact with ZERO DB mutation
    preview = svc.set_account_coverage_start_date(
        account="lx", coverage_start_date="2026-12-29", dry_run=True, confirm=False
    )
    assert preview["success"] is True
    assert preview["dry_run"] is True
    assert preview["applied"] is False
    assert preview["before_issue_count"] > 500
    assert preview["after_issue_count"] == 1
    assert preview["pre_coverage_history_count"] == 1
    assert op_store.get_account_coverage_start_date("lx") is None
    assert op_store.get_nav_coverage_snapshot("lx") is not None

    # Write without confirm fails closed
    no_confirm = svc.set_account_coverage_start_date(
        account="lx", coverage_start_date="2026-12-29", dry_run=False, confirm=False
    )
    assert no_confirm["success"] is False
    assert no_confirm["error_code"] == "CONFIRMATION_REQUIRED"
    assert op_store.get_account_coverage_start_date("lx") is None

    # Confirmed write persists AND immediately invalidates nav_coverage_snapshots!
    applied = svc.set_account_coverage_start_date(
        account="lx", coverage_start_date="2026-12-29", dry_run=False, confirm=True, reason="legacy cutoff"
    )
    assert applied["success"] is True
    assert applied["applied"] is True
    assert applied["coverage_start_date"] == "2026-12-29"
    assert applied["auto_recovery_enabled"] is False
    assert applied["explicit_override"] is False
    assert op_store.get_nav_coverage_snapshot("lx") is None

    # Re-verify NavCoverageAuditService and WebRepository both reflect coverage_start_date=2026-12-29
    # EVEN IF a stale cached snapshot with coverage_start_date=None is manually re-inserted!
    op_store.save_nav_coverage_snapshot(
        account="lx",
        as_of_date="2026-12-31",
        nav_write_seq=cov_svc._load_account_context_readonly("lx")["nav_sig"],
        ledger_latest_id=0,
        open_intent_count=0,
        latest_final_date="2026-12-29",
        overall_status="attention",
        payload={**snap_before, "coverage_start_date": None},
    )
    fresh_cov = cov_svc.get_fresh_account_coverage_readonly("lx")
    assert fresh_cov["coverage_start_date"] == "2026-12-29"
    assert [i["date"] for i in fresh_cov["issues"]] == ["2026-12-30"]

    web_settings = SimpleNamespace(
        sqlite_db_path=db_path,
        effects_db_path=data_dir / "cash_flow_effects.sqlite3",
        operation_state_db_path=op_path,
        data_dir=data_dir,
        visible_accounts=("lx",),
        nav_auto_recovery_accounts=(),
        futu_listener_mode="off",
        futu_listener_enabled=(),
    )
    web_repo = WebRepository(
        web_settings,
        now_utc_factory=lambda: fixed_now,
        run_date_factory=lambda: fixed_day,
    )
    web_hist = web_repo.read("nav_history", "lx")
    assert web_hist["nav_coverage"]["coverage_start_date"] == "2026-12-29"
    assert [i["date"] for i in web_hist["nav_coverage"]["issues"]] == ["2026-12-30"]

    # HTTP loopback endpoints: strict bool check (reject "true" string) + read-only GET on empty dir
    app = create_app(service=svc)
    client = TestClient(app, client=("127.0.0.1", 50000))
    r_pol = client.get("/api/v1/nav/recovery-policy", params={"account": "lx"})
    assert r_pol.status_code == 200
    assert r_pol.json()["coverage_start_date"] == "2026-12-29"

    r_bad_bool = client.post(
        "/api/v1/nav/coverage-start",
        json={"account": "lx", "coverage_start_date": "2026-12-29", "dry_run": False, "confirm": "true"},
    )
    assert r_bad_bool.status_code == 422

    # Read-only GET on empty dir creates ZERO files!
    empty_dir = tmp_path / "empty_ro"
    empty_dir.mkdir()
    empty_svc = PortfolioService(
        storage=storage,
        operation_state_store=SimpleNamespace(db_path=empty_dir / "mino_operation_state.sqlite3"),
    )
    empty_res = empty_svc.get_account_recovery_policy(account="lx")
    assert empty_res["success"] is True
    assert empty_res["coverage_start_date"] is None
    assert not (empty_dir / "mino_operation_state.sqlite3").exists()

    # CLI parser & execution gates: no --yes flag, --apply requires --confirm, --confirm requires --apply
    parser, registry = build_parser_and_registry()
    assert registry.has_command("admin", "nav-recovery set-coverage-start")
    with pytest.raises(Exception):
        parser.parse_args(["admin", "nav-recovery", "set-coverage-start", "--account", "lx", "--date", "2026-12-29", "--yes"])

    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_SQLITE_DB_PATH", str(db_path))
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)
    monkeypatch.setattr(config, "get_sqlite_db_path", lambda: db_path)

    # --confirm without --apply -> rejected
    rc_c = cli_main(["admin", "nav-recovery", "set-coverage-start", "--account", "lx", "--clear", "--confirm", "--json"])
    assert rc_c != 0
    capsys.readouterr()

    # --apply without --confirm -> rejected
    rc_a = cli_main(["admin", "nav-recovery", "set-coverage-start", "--account", "lx", "--clear", "--apply", "--json"])
    assert rc_a != 0
    capsys.readouterr()

    # --clear --apply --confirm -> succeeds and clears coverage_start_date
    rc_ok = cli_main(["admin", "nav-recovery", "set-coverage-start", "--account", "lx", "--clear", "--apply", "--confirm", "--json"])
    assert rc_ok == 0
    out_ok = json.loads(capsys.readouterr().out)
    assert out_ok["status"] == "ok"
    assert out_ok["data"]["coverage_start_date"] is None
    assert op_store.get_account_coverage_start_date("lx") is None


# =====================================================================
# 5. End-to-End Intraday (>09:00 BJ) Replay of Morning 08:10 Sealed valuation_ref
# =====================================================================


def test_intraday_replay_of_morning_phase1_sealed_valuation_ref_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Full SQLite end-to-end reproduction of ECS 2026-12-31 incident & Plan A resolution:
    1. Legacy account `lx` (2024 monthly row + 2026-12-29 final row) runs 08:10 scheduled_morning.
    2. Phase 1 seals `2026-12-30` valuation_ref (`daily_pending_prior_gap`); Phase 2 blocks with `blocked_by_prior_gap`.
    3. At 10:30 BJ (intraday >09:00):
       - Replay BEFORE setting coverage_start_date is still blocked.
       - Set coverage_start_date=2026-12-29.
       - Unreferenced intraday run (no valuation_ref) is STILL fail-closed (`historical_evidence_required`).
       - Tampered valuation_ref is strictly rejected.
       - Cash-flow-drifted valuation_ref is strictly rejected.
       - Valid sealed valuation_ref dry-run preview succeeds with zero writes.
       - Valid sealed valuation_ref confirmed write commits `2026-12-30` `final` NAV + complete holdings_snapshot,
         and coverage becomes `healthy`!
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-07-01", confirm=True)
    storage = SqliteStorage(db_path=db_path)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="manual")
    storage.upsert_holding(
        Holding(
            asset_id="600519",
            asset_name="贵州茅台",
            asset_type=AssetType.A_STOCK,
            account="lx",
            broker="招商证券",
            quantity=10,
            avg_cost=1500.0,
            currency="CNY",
            asset_class="中国资产",
        )
    )
    # Timestamp the seeded holding as pre-close (2026-12-29) so 2026-12-31 08:10 BJ is in routine_current_capture
    wconn = sqlite3.connect(db_path)
    try:
        wconn.execute(
            "UPDATE holdings SET created_at_utc = '2026-12-29T07:00:00+00:00', updated_at_utc = '2026-12-29T07:00:00+00:00'"
        )
        wconn.execute(
            "UPDATE holding_audit_log SET created_at_utc = '2026-12-29T07:00:00+00:00'"
        )
        wconn.commit()
    finally:
        wconn.close()
    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2024, 1, 31), total_value=10000.0, shares=10000.0, nav=1.0, details={}
        ),
        overwrite_existing=True,
    )
    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2026, 12, 29), total_value=15000.0, shares=10000.0, nav=1.5,
            details=_final_details("2026-12-29"),
        ),
        overwrite_existing=True,
    )

    op_store = OperationStateStore(op_path)
    ev_root = data_dir / "nav_valuation_evidence"
    ev_store = NavValuationEvidenceStore(root=ev_root)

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

    class StubPriceFetcher:
        def __init__(self):
            self.fx_service = SimpleNamespace(
                fetch_exchange_rates_with_evidence=lambda: ({"USDCNY": 7.2, "HKDCNY": 0.92}, {"is_stale": False})
            )

        def fetch_batch(self, items, timeout=30, **_kw):
            return {
                "600519": {
                    "code": "600519",
                    "price": 1520.0,
                    "cny_price": 1520.0,
                    "currency": "CNY",
                    "exchange_rate": 1.0,
                    "source": "stub_test",
                }
            }

        def get_exchange_rates(self):
            return {"USDCNY": 7.2, "HKDCNY": 0.92}

    portfolio = PortfolioManager(storage=storage, price_fetcher=StubPriceFetcher())
    # Keep clock mutable: start at 08:10 BJ (morning routine window), then advance to 10:30 BJ (intraday!)
    clock = [datetime(2026, 12, 31, 8, 10, tzinfo=BJ).astimezone(timezone.utc)]
    svc = PortfolioService(
        storage=storage,
        portfolio=portfolio,
        default_account="lx",
        operation_state_store=op_store,
        now_utc_factory=lambda: clock[0],
        run_date_factory=lambda: date(2026, 12, 31),
    )

    # Step 1: 08:10 BJ scheduled_morning seals Phase 1 valuation_ref, Phase 2 blocks with blocked_by_prior_gap
    morning = svc.daily_nav_job(
        nav_date="2026-12-30",
        account="lx",
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
        run_id="morning-20261231-0810",
    )
    assert morning["success"] is False
    assert morning["items"][0]["status"] == "blocked_by_prior_gap", morning["items"][0]
    sealed_ref = morning["items"][0]["valuation_ref"]
    assert sealed_ref and sealed_ref.startswith("nav-valuation-evidence:v1:lx:2026-12-30:")
    assert op_store.find_latest_pending_valuation_ref("lx", "2026-12-30") == sealed_ref
    assert storage.get_nav_on_date("lx", date(2026, 12, 30)) is None

    # Step 2: Advance clock to 10:30 BJ (intraday > 09:00 BJ!)
    clock[0] = datetime(2026, 12, 31, 10, 30, tzinfo=BJ).astimezone(timezone.utc)

    # 2a. Replay BEFORE setting coverage_start_date is STILL blocked by prior legacy gaps
    blocked_replay = svc.daily_nav_job(
        nav_date="2026-12-30",
        account="lx",
        valuation_ref=sealed_ref,
        dry_run=False,
        confirm=True,
    )
    assert blocked_replay["success"] is False
    assert blocked_replay["items"][0]["status"] == "blocked_by_prior_gap"

    # 2b. Set coverage_start_date = 2026-12-29
    set_res = svc.set_account_coverage_start_date(
        account="lx",
        coverage_start_date="2026-12-29",
        dry_run=False,
        confirm=True,
        reason="legacy pre-daily anchor",
    )
    assert set_res["success"] is True

    # 2c. Unreferenced intraday run (no valuation_ref) at 10:30 BJ MUST STILL be blocked!
    no_ref_intraday = svc.daily_nav_job(
        nav_date="2026-12-30",
        account="lx",
        dry_run=False,
        confirm=True,
    )
    assert no_ref_intraday["success"] is False
    assert no_ref_intraday["items"][0]["status"] == "historical_evidence_required"
    assert no_ref_intraday["items"][0]["reason"] == "outside_manual_routine_window"

    # 2d. Tampered valuation_ref MUST be rejected fail-closed!
    acct_p, date_p, digest_p = ev_store._parse_reference(sealed_ref)
    ev_file = ev_store._path(account=acct_p, nav_date=date_p, digest=digest_p)
    orig_ev_bytes = ev_file.read_bytes()
    tampered = json.loads(orig_ev_bytes.decode("utf-8"))
    tampered["valuation"]["total_value_cny"] = "9999999.00"
    ev_file.write_text(json.dumps(tampered, ensure_ascii=False), encoding="utf-8")
    try:
        tampered_res = svc.daily_nav_job(
            nav_date="2026-12-30",
            account="lx",
            valuation_ref=sealed_ref,
            dry_run=False,
            confirm=True,
        )
        assert tampered_res["success"] is False
        assert tampered_res["stage"] == "valuation_evidence_preflight"
        assert storage.get_nav_on_date("lx", date(2026, 12, 30)) is None
    finally:
        ev_file.write_bytes(orig_ev_bytes)

    # 2e. Cash-flow drift after 08:10 capture MUST be rejected fail-closed!
    eff_db_path = data_dir / "cash_flow_effects.sqlite3"
    orig_eff_bytes = eff_db_path.read_bytes()
    manual_cf = ManualCashFlowFacts(
        record_id="cf-drift-1",
        flow_date=date(2026, 12, 30),
        account="lx",
        broker="招商证券",
        amount=Decimal("500"),
        currency="CNY",
        remark="drift test",
    )
    cf_added = storage.add_cash_flow(
        CompletedCashFlowFacts(
            manual=manual_cf,
            flow_type=manual_cf.expected_flow_type,
            cny_amount=Decimal("500"),
            exchange_rate=Decimal("1"),
            dedup_key=manual_cf.expected_dedup_key,
            source="manual_test",
        )
    )
    try:
        drift_res = svc.daily_nav_job(
            nav_date="2026-12-30",
            account="lx",
            valuation_ref=sealed_ref,
            dry_run=False,
            confirm=True,
        )
        assert drift_res["success"] is False
        assert storage.get_nav_on_date("lx", date(2026, 12, 30)) is None
    finally:
        # Restore cash_flow and cash_flow_effects DBs so fingerprints match 08:10 again
        wconn = sqlite3.connect(db_path)
        try:
            wconn.execute("DELETE FROM cash_flow WHERE record_id = ?", (cf_added.record_id,))
            wconn.commit()
        finally:
            wconn.close()
        eff_db_path.write_bytes(orig_eff_bytes)
        for suffix in ("-wal", "-shm"):
            Path(f"{eff_db_path}{suffix}").unlink(missing_ok=True)

    # 2e-bis. Open recovery intent BEFORE coverage_start_date (2026-11-15 < 2026-12-29) MUST STILL block replay!
    op_store.create_nav_recovery_intent(
        intent_id="intent-before-cov-start",
        account="lx",
        gap_date="2026-11-15",
        plan_digest="a" * 64,
        valuation_ref=sealed_ref,
        target_nav_digest="b" * 64,
        target_snapshot_digest="c" * 64,
        plan={"downstream_targets": []},
        state="applying",
    )
    try:
        intent_blocked = svc.daily_nav_job(
            nav_date="2026-12-30",
            account="lx",
            valuation_ref=sealed_ref,
            dry_run=False,
            confirm=True,
        )
        assert intent_blocked["success"] is False
        assert intent_blocked["items"][0]["status"] == "blocked_by_prior_gap"
        assert intent_blocked["items"][0]["reason_code"] == "pending_recovery_intent"
        assert intent_blocked["items"][0]["upstream_gap_date"] == "2026-11-15"
        assert storage.get_nav_on_date("lx", date(2026, 12, 30)) is None
    finally:
        op_store.update_nav_recovery_intent("intent-before-cov-start", state="completed")

    # 2f. Dry-run preview with valid sealed valuation_ref at 10:30 BJ succeeds with zero writes
    preview_replay = svc.daily_nav_job(
        nav_date="2026-12-30",
        account="lx",
        valuation_ref=sealed_ref,
        dry_run=True,
        confirm=False,
    )
    assert preview_replay["success"] is True, preview_replay
    assert preview_replay["items"][0]["status"] == "dry_run"
    assert storage.get_nav_on_date("lx", date(2026, 12, 30)) is None

    # 2g. Confirmed write with valid sealed valuation_ref at 10:30 BJ formally settles 2026-12-30!
    commit_replay = svc.daily_nav_job(
        nav_date="2026-12-30",
        account="lx",
        valuation_ref=sealed_ref,
        dry_run=False,
        confirm=True,
        run_id="replay-20261231-1030",
    )
    assert commit_replay["success"] is True
    saved_nav = storage.get_nav_on_date("lx", date(2026, 12, 30))
    assert saved_nav is not None
    assert saved_nav.total_value == pytest.approx(15200.0)
    assert saved_nav.details["finality"]["status"] == "final"
    assert saved_nav.details["finality"]["write_reason"] == "canonical_daily_nav_replay"
    assert saved_nav.details["finality"]["provenance"]["valuation_ref"] == sealed_ref
    assert saved_nav.details["snapshot_status"] == "complete"
    assert saved_nav.details["snapshot_persisted"] is True
    snaps = storage.list_holding_snapshots_fresh(account="lx", as_of="2026-12-30")
    assert len(snaps) == 1
    assert snaps[0].asset_id == "600519"

    # 2h. Coverage audit is now completely healthy!
    cov_after = svc.get_nav_coverage(account="lx", run_date="2026-12-31", now_utc=clock[0].isoformat())
    assert cov_after["overall_status"] == "healthy"
    assert cov_after["latest_final_date"] == "2026-12-30"
    assert cov_after["issues"] == []
    assert cov_after["coverage_start_date"] == "2026-12-29"
    assert cov_after["pre_coverage_history_count"] == 1


# =====================================================================
# 6. R1 Counterexample Regressions (P1-1, P1-2, P1-3, P2-4, P2-5, P2-6)
# =====================================================================


def test_r1_p1_1_scheduled_morning_blocks_same_day_open_intent_even_when_coverage_start_is_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P1-1 counterexample: 12/29 is final, coverage_start_date=2026-12-31, auto_recovery=False,
    and 2026-12-30 has an open 'applying' recovery intent. Scheduled morning on 2026-12-31 08:10 BJ
    targeting 2026-12-30 MUST seal Phase 1 valuation_ref and block formal write (never persist 12/30),
    and only allow settlement after the intent is resolved."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-07-01", confirm=True)
    storage = SqliteStorage(db_path=db_path)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="manual")
    storage.upsert_holding(
        Holding(
            asset_id="600519",
            asset_name="贵州茅台",
            asset_type=AssetType.A_STOCK,
            account="lx",
            broker="招商证券",
            quantity=10,
            avg_cost=1500.0,
            currency="CNY",
            asset_class="中国资产",
        )
    )
    wconn = sqlite3.connect(db_path)
    try:
        wconn.execute(
            "UPDATE holdings SET created_at_utc = '2026-12-29T07:00:00+00:00', updated_at_utc = '2026-12-29T07:00:00+00:00'"
        )
        wconn.execute(
            "UPDATE holding_audit_log SET created_at_utc = '2026-12-29T07:00:00+00:00'"
        )
        wconn.commit()
    finally:
        wconn.close()
    storage.write_nav_record(
        NAVHistory(
            account="lx", date=date(2026, 12, 29), total_value=15000.0, shares=10000.0, nav=1.5,
            details=_final_details("2026-12-29"),
        ),
        overwrite_existing=True,
    )

    op_store = OperationStateStore(op_path)
    op_store.set_account_coverage_start_date("lx", "2026-12-31", actor="test", reason="r1_p1_1")
    op_store.create_nav_recovery_intent(
        intent_id="intent-same-day-1230",
        account="lx",
        gap_date="2026-12-30",
        plan_digest="a" * 64,
        valuation_ref="nav-valuation-evidence:v1:lx:2026-12-30:" + "b" * 64,
        target_nav_digest="c" * 64,
        target_snapshot_digest="d" * 64,
        plan={"downstream_targets": []},
        state="applying",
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

    class StubPriceFetcher:
        def __init__(self):
            self.fx_service = SimpleNamespace(
                fetch_exchange_rates_with_evidence=lambda: ({"USDCNY": 7.2, "HKDCNY": 0.92}, {"is_stale": False})
            )

        def fetch_batch(self, items, timeout=30, **_kw):
            return {
                "600519": {
                    "code": "600519",
                    "price": 1520.0,
                    "cny_price": 1520.0,
                    "currency": "CNY",
                    "exchange_rate": 1.0,
                    "source": "stub_test",
                }
            }

        def get_exchange_rates(self):
            return {"USDCNY": 7.2, "HKDCNY": 0.92}

    morning_now = datetime(2026, 12, 31, 8, 10, tzinfo=BJ).astimezone(timezone.utc)
    portfolio = PortfolioManager(storage=storage, price_fetcher=StubPriceFetcher())
    svc = PortfolioService(
        storage=storage,
        portfolio=portfolio,
        default_account="lx",
        operation_state_store=op_store,
        now_utc_factory=lambda: morning_now,
        run_date_factory=lambda: date(2026, 12, 31),
    )

    res = svc.daily_nav_job(
        nav_date="2026-12-30",
        account="lx",
        dry_run=False,
        confirm=True,
        scheduled_morning=True,
        run_id="r1-p1-1-blocked",
    )
    assert res["success"] is False
    assert res["items"][0]["status"] == "blocked_by_prior_gap"
    assert res["items"][0]["reason_code"] == "pending_recovery_intent"
    assert res["items"][0]["upstream_gap_date"] == "2026-12-30"
    sealed_ref = res["items"][0]["valuation_ref"]
    assert sealed_ref and sealed_ref.startswith("nav-valuation-evidence:v1:lx:2026-12-30:")
    assert storage.get_nav_on_date("lx", date(2026, 12, 30)) is None

    # Once the open intent is resolved, formal write succeeds!
    op_store.update_nav_recovery_intent("intent-same-day-1230", state="completed")
    res_ok = svc.daily_nav_job(
        nav_date="2026-12-30",
        account="lx",
        valuation_ref=sealed_ref,
        dry_run=False,
        confirm=True,
        run_id="r1-p1-1-cleared",
    )
    assert res_ok["success"] is True
    assert storage.get_nav_on_date("lx", date(2026, 12, 30)) is not None


def test_r1_p1_2_operation_state_store_readonly_reads_v1_db_without_error_or_mutation(tmp_path: Path):
    """P1-2 counterexample: OperationStateStore(v1_path, read_only=True) on v0.2.54 DB
    (no coverage_start_date column) must serve get_account_recovery_policy,
    get_account_coverage_start_date, and is_account_auto_recovery_enabled cleanly
    with zero DB writes, zero mtime change, and zero sidecar files."""
    op_path = tmp_path / "v1_ops.sqlite3"
    OperationStateStore(op_path)
    conn = sqlite3.connect(op_path)
    try:
        conn.execute(
            """
            INSERT INTO nav_account_recovery_policy (
                account, auto_recovery_enabled, explicit_override,
                updated_at_utc, updated_by, reason
            ) VALUES ('lx', 1, 1, '2026-12-30T00:00:00+00:00', 'v0254', 'keep')
            """
        )
        conn.execute("ALTER TABLE nav_account_recovery_policy DROP COLUMN coverage_start_date")
        conn.execute(
            "UPDATE operation_meta SET value = '1' WHERE key = 'nav_coverage_schema_version'"
        )
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.commit()
    finally:
        conn.close()
    for suffix in ("-wal", "-shm", "-journal"):
        Path(f"{op_path}{suffix}").unlink(missing_ok=True)

    before_bytes = op_path.read_bytes()
    before_mtime_ns = op_path.stat().st_mtime_ns
    before_files = sorted(p.name for p in tmp_path.iterdir())

    ro_store = OperationStateStore(op_path, read_only=True)
    pol = ro_store.get_account_recovery_policy("lx")
    assert pol is not None
    assert pol["auto_recovery_enabled"] is True
    assert pol["explicit_override"] is True
    assert pol["coverage_start_date"] is None
    assert pol["reason"] == "keep"
    assert ro_store.get_account_coverage_start_date("lx") is None
    assert ro_store.is_account_auto_recovery_enabled("lx") is True

    assert op_path.read_bytes() == before_bytes
    assert op_path.stat().st_mtime_ns == before_mtime_ns
    assert sorted(p.name for p in tmp_path.iterdir()) == before_files


def test_r1_p1_3_cross_boundary_opend_fallback_never_contaminates_in_coverage_static_dates(
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-3 counterexample: scanning across 2027-12-30..2028-01-03 with futu.profiles configured
    must clamp OpenD fallback strictly to out-of-coverage dates (>= 2028-01-01) and NEVER let
    OpenD partial responses or opend_rate_limited pollute or suppress in-coverage 2027-12-31."""
    opend_calls: list[tuple[str, str, str]] = []
    mode = {"behavior": "partial_only_jan3"}

    class CrossBoundaryContext:
        def request_trading_days(self, *, market, start, end):
            opend_calls.append((market, start, end))
            if mode["behavior"] == "rate_limit":
                return (-1, "频率太高，请求失败，每30秒最多30次")
            # Return ONLY 2028-01-03 open (if OpenD had been queried for 2027-11-29..2028-01-03,
            # this would falsely mark 2027-12-31 as closed!)
            rows = [{"time": "2028-01-03", "trade_date_type": "WHOLE"}] if start <= "2028-01-03" <= end else []
            return (0, rows)

        def close(self):
            pass

    monkeypatch.setitem(
        sys.modules,
        "futu",
        SimpleNamespace(
            OpenQuoteContext=lambda **_kw: CrossBoundaryContext(),
            TradeDateMarket=SimpleNamespace(CN="CN", HK="HK", US="US"),
            RET_OK=0,
        ),
    )
    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            None
            if key == "nav.calendar_source"
            else ({"lx": {"trd_env": "REAL"}} if key == "futu.profiles" else orig_get(key, default))
        ),
    )

    nav_rows = [{"date": "2027-12-30", "details": _final_details("2027-12-30")}]
    now_jan4 = datetime(2028, 1, 4, 8, 30, tzinfo=BJ).astimezone(timezone.utc)

    # Case A: OpenD returns only 2028-01-03 open
    cal_a = BusinessCalendarService.from_coverage_config()
    cov_a = evaluate_account_nav_coverage(
        account="lx",
        nav_rows=nav_rows,
        run_date=date(2028, 1, 4),
        now_utc=now_jan4,
        calendar=cal_a,
    )
    # OpenD fallback MUST be clamped strictly to >= 2028-01-01 (never touches 2027-12-31!)
    assert opend_calls, "Expected OpenD fallback call for out-of-coverage 2028-01-03"
    assert all(start >= "2028-01-01" for _, start, _ in opend_calls), f"Unclamped OpenD window: {opend_calls}"
    day_map_a = {d["date"]: d for d in cov_a["days"]}
    assert day_map_a["2027-12-31"]["status"] == "missed"
    assert day_map_a["2028-01-03"]["status"] == "missed"

    # Case B: OpenD returns opend_rate_limited for 2028-01-03
    opend_calls.clear()
    mode["behavior"] = "rate_limit"
    cal_b = BusinessCalendarService.from_coverage_config()
    cov_b = evaluate_account_nav_coverage(
        account="lx",
        nav_rows=nav_rows,
        run_date=date(2028, 1, 4),
        now_utc=now_jan4,
        calendar=cal_b,
    )
    day_map_b = {d["date"]: d for d in cov_b["days"]}
    # 2027-12-31 MUST STILL resolve from static table as missed (NEVER calendar_unknown)!
    assert day_map_b["2027-12-31"]["status"] == "missed"
    # Out-of-coverage 2028-01-03 fails closed as calendar_unknown (opend_rate_limited)
    assert day_map_b["2028-01-03"]["status"] == "calendar_unknown"
    assert day_map_b["2028-01-03"]["reason_code"] == "opend_rate_limited"
    # Rate-limit suppression still holds for subsequent out-of-coverage 2028-01-04 without re-hitting OpenD,
    # while in-coverage 2027-12-31 still works via explain() and explain_market().
    calls_before = len(opend_calls)
    with pytest.raises(TradingCalendarUnavailableError):
        cal_b.explain(date(2028, 1, 4))
    assert len(opend_calls) == calls_before
    assert cal_b.explain(date(2027, 12, 31))["business_day"] is True
    assert cal_b.explain_market(date(2027, 12, 31), "US")["market_open"] is True


def test_r1_p2_4_coverage_start_write_response_reports_effective_config_auto_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """P2-4 counterexample: when config.yaml enables nav.auto_recovery.accounts.lx=True
    with no local explicit_override, POST /api/v1/nav/coverage-start must return
    auto_recovery_enabled=True (matching GET and runtime) while keeping explicit_override=False."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    op_path = data_dir / "mino_operation_state.sqlite3"
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-07-01", confirm=True)
    storage = SqliteStorage(db_path=db_path)
    storage.accounts.create_account(account_id="lx", display_name="LX", sync_mode="manual")
    op_store = OperationStateStore(op_path)

    orig_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: (
            {"lx": True} if key == "nav.auto_recovery.accounts" else orig_get(key, default)
        ),
    )

    fixed_now = datetime(2026, 12, 31, 10, 30, tzinfo=BJ).astimezone(timezone.utc)
    svc = PortfolioService(
        storage=storage,
        operation_state_store=op_store,
        now_utc_factory=lambda: fixed_now,
        run_date_factory=lambda: date(2026, 12, 31),
    )
    app = create_app(service=svc)
    client = TestClient(app, client=("127.0.0.1", 50000))

    get_before = client.get("/api/v1/nav/recovery-policy", params={"account": "lx"}).json()
    assert get_before["auto_recovery_enabled"] is True
    assert get_before["explicit_override"] is False

    post_res = client.post(
        "/api/v1/nav/coverage-start",
        json={
            "account": "lx",
            "coverage_start_date": "2026-12-29",
            "dry_run": False,
            "confirm": True,
            "reason": "p2_4_test",
        },
    )
    assert post_res.status_code == 200
    body = post_res.json()
    assert body["success"] is True
    assert body["coverage_start_date"] == "2026-12-29"
    assert body["auto_recovery_enabled"] is True
    assert body["explicit_override"] is False

    get_after = client.get("/api/v1/nav/recovery-policy", params={"account": "lx"}).json()
    assert get_after["auto_recovery_enabled"] is True
    assert get_after["explicit_override"] is False
    assert get_after["coverage_start_date"] == "2026-12-29"

    # Stored row in SQLite did NOT convert config setting into an explicit local override
    raw_row = op_store.get_account_recovery_policy("lx")
    assert raw_row["explicit_override"] is False
    assert raw_row["auto_recovery_enabled"] is False


def test_r1_p2_5_multiple_open_intents_same_date_all_preserved_without_double_counting():
    """P2-5 counterexample: two distinct open intents on the same date (pre-coverage,
    in-segment, and empty-segment) must retain every intent_id and state in issues
    without hiding the second intent or double-counting pending days."""
    cal = BusinessCalendarService.from_static_exchange_calendar()
    now_dec31 = datetime(2026, 12, 31, 8, 30, tzinfo=BJ).astimezone(timezone.utc)
    nav_rows = [
        {"date": "2023-12-31", "details": _legacy_details()},
        {"date": "2026-12-29", "details": _final_details("2026-12-29")},
    ]
    pre_cov_intents = [
        {"intent_id": "intent-b-planned", "account": "lx", "gap_date": "2026-11-15", "state": "planned", "error_code": "planned_wait"},
        {"intent_id": "intent-a-applying", "account": "lx", "gap_date": "2026-11-15", "state": "applying", "error_code": "applying_interrupted"},
    ]
    cov_pre = evaluate_account_nav_coverage(
        account="lx",
        nav_rows=nav_rows,
        run_date=date(2026, 12, 31),
        now_utc=now_dec31,
        calendar=cal,
        coverage_start_date=date(2026, 12, 29),
        open_intents=pre_cov_intents,
    )
    assert cov_pre["open_intent_count"] == 2
    assert cov_pre["counts"]["pending_recovery_intent"] == 1
    pre_issue = next(i for i in cov_pre["issues"] if i["date"] == "2026-11-15")
    assert pre_issue["intent_count"] == 2
    assert pre_issue["intent_ids"] == ["intent-a-applying", "intent-b-planned"]
    assert [(x["intent_id"], x["state"]) for x in pre_issue["intents"]] == [
        ("intent-a-applying", "applying"),
        ("intent-b-planned", "planned"),
    ]

    # Same check for in-segment date (2026-12-30)
    in_seg_intents = [
        {"intent_id": "intent-2", "account": "lx", "gap_date": "2026-12-30", "state": "planned"},
        {"intent_id": "intent-1", "account": "lx", "gap_date": "2026-12-30", "state": "applying"},
    ]
    cov_in = evaluate_account_nav_coverage(
        account="lx",
        nav_rows=nav_rows,
        run_date=date(2026, 12, 31),
        now_utc=now_dec31,
        calendar=cal,
        coverage_start_date=date(2026, 12, 29),
        open_intents=in_seg_intents,
    )
    assert cov_in["open_intent_count"] == 2
    assert cov_in["counts"]["pending_recovery_intent"] == 1
    in_issue = next(i for i in cov_in["issues"] if i["date"] == "2026-12-30")
    assert in_issue["intent_count"] == 2
    assert in_issue["intent_ids"] == ["intent-1", "intent-2"]
    assert [(x["intent_id"], x["state"]) for x in in_issue["intents"]] == [
        ("intent-1", "applying"),
        ("intent-2", "planned"),
    ]

    # Same check for empty-segment account
    cov_empty = evaluate_account_nav_coverage(
        account="lx",
        nav_rows=[],
        run_date=date(2026, 12, 31),
        now_utc=now_dec31,
        calendar=cal,
        open_intents=pre_cov_intents,
    )
    assert cov_empty["open_intent_count"] == 2
    assert cov_empty["counts"]["pending_recovery_intent"] == 1
    assert cov_empty["issues"][0]["intent_ids"] == ["intent-a-applying", "intent-b-planned"]


def test_r1_p2_6_closed_account_with_coverage_start_skips_closed_segment_gaps_but_keeps_open_intents():
    """P2-6 counterexample: account with 12/28 initial, 12/30 closed (missing 12/29), not reopened.
    With coverage_start_date=2026-12-28: no active segment -> zero calendar prefetch, no closed-segment
    ordinary gap in active_segment_issues; unresolved open_intents STILL block; coverage_start_date=None
    retains original full-history behavior."""
    window_calls: list[tuple[date, date]] = []
    provider = StaticExchangeCalendarProvider()

    def tracking_window(start: date, end: date, *, markets=None):
        window_calls.append((start, end))
        return provider.query_window(start, end, markets=markets)

    cal = BusinessCalendarService(
        market_days_window=tracking_window,
        calendar_source="static_exchange_calendar",
    )
    now_dec31 = datetime(2026, 12, 31, 8, 30, tzinfo=BJ).astimezone(timezone.utc)
    closed_rows = [
        {
            "date": "2026-12-28",
            "details": {
                "finality": {
                    "version": 1,
                    "status": "initial",
                    "nav_date": "2026-12-28",
                    "valuation_as_of": "2026-12-28T08:15:00+08:00",
                    "writer": "init-nav",
                    "write_reason": "nav_history_initial",
                },
                "snapshot_status": "complete",
                "snapshot_persisted": True,
            },
        },
        {
            "date": "2026-12-30",
            "details": {
                "finality": {
                    "version": 1,
                    "status": "closed",
                    "nav_date": "2026-12-30",
                    "valuation_as_of": "2026-12-30T08:15:00+08:00",
                    "writer": "close-nav",
                    "write_reason": "nav_history_closed",
                },
                "snapshot_status": "complete",
                "snapshot_persisted": True,
            },
        },
    ]

    # 1. With coverage_start_date=2026-12-28 and no open intents: zero prefetch, healthy, empty active_segment_issues
    cov_closed = evaluate_account_nav_coverage(
        account="acct_closed",
        nav_rows=closed_rows,
        run_date=date(2026, 12, 31),
        now_utc=now_dec31,
        calendar=cal,
        coverage_start_date=date(2026, 12, 28),
    )
    assert window_calls == []
    assert cov_closed["active_segment_closed"] is True
    assert cov_closed["effective_coverage_start_date"] is None
    assert cov_closed["active_segment_issues"] == []
    assert cov_closed["issues"] == []
    assert cov_closed["overall_status"] == "healthy"

    # 2. With coverage_start_date=2026-12-28 AND an unresolved open intent -> STILL strictly blocked!
    cov_closed_intent = evaluate_account_nav_coverage(
        account="acct_closed",
        nav_rows=closed_rows,
        run_date=date(2026, 12, 31),
        now_utc=now_dec31,
        calendar=cal,
        coverage_start_date=date(2026, 12, 28),
        open_intents=[
            {"intent_id": "intent-closed-1229", "account": "acct_closed", "gap_date": "2026-12-29", "state": "applying"}
        ],
    )
    assert cov_closed_intent["overall_status"] == "blocked"
    assert [i["date"] for i in cov_closed_intent["active_segment_issues"]] == ["2026-12-29"]
    assert cov_closed_intent["active_segment_issues"][0]["status"] == "pending_recovery_intent"

    # 3. With coverage_start_date=None: preserves original full-history behavior (12/29 missed)
    cov_unset = evaluate_account_nav_coverage(
        account="acct_closed",
        nav_rows=closed_rows,
        run_date=date(2026, 12, 31),
        now_utc=now_dec31,
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
        coverage_start_date=None,
    )
    assert [i["date"] for i in cov_unset["issues"]] == ["2026-12-29"]
    assert cov_unset["issues"][0]["status"] == "missed"
