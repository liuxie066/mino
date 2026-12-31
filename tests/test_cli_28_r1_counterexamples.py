"""Counterexample regression tests for all 13 R1 independent-review blockers.

Blockers covered (100% offline/mocked; real OpenD / Futu SDK contexts strictly blocked):
- N1: Past-date manual nav-record / daily / nav-summary cannot use live changed holdings without evidence.
- N2: Shared service/HTTP entry rejects implicit-account/date overwrite (preview & write) + real SQLite E2E revision readback.
- N3: Legacy daily-job --include-disabled-accounts cannot settle new formal NAV on archived accounts.
- N4: service.timeout reaches all 3 NAV entrypoints; inspect covers service.timeout/execution/cli.execution & port=0 matches runtime.
- Q1: Delimiter-only list elements ([',,,']) and corrupt YAML fail closed before refresh on both refresh entrypoints, preserving artifact.
- Q2: Domain-scoped summary isolation, NAV_MISSING -> unavailable, Feishu local provable account union vs unknown, SQLite write_seq/schema corruption incl. empty group.
- E1: Holdings-only subscribe blocks same-table collision & unparseable cash_flow target with zero remote API calls.
- E2: Sensitive listener app_id redacted in all status/subscribe/listen/lock outputs; listen emits observable lifecycle on stderr without polluting JSON stdout.
- C1: Admin effects list requires --account or --all; admin preview/confirm require --account ownership verification.
- C2: Admin requires explicit manual action; bidirectional cross-entry preview_hash rejected; pure-Futu preview_hash binds historical_apply.
- S1: manual_cli failure is terminal (sync status=failed, never rescheduled), in-flight conflict blocks other request_id (disclosed in preview), missing/blank request_id rejected on sync submit, while om_durable retry backoff stays intact.
- S2: Blank/invalid trd_market/trd_env, case-variant duplicate keys, duplicate acc_id rejected even with explicit --broker and on admin audit futu sync (which requires --account).
- S3: allow-empty-stock-snapshot rejected on preview (even with --confirm), cash-mmf, and async sync; allowed ONLY on admin --scope all --write --confirm.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import yaml

from fastapi.testclient import TestClient
import pytest

from src import config
from src.app.business_calendar_service import BusinessCalendarService
from src.app.cash_flow_effect_service import CashFlowEffectService
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.daily_nav_job_service import DailyNavJobService
from src.app.feishu_events_ops import acquire_listener_locks
from src.app.futu_balance_sync_service import FutuBalanceSyncService, FutuPortfolioSnapshot
from src.app.futu_refresh_worker import FutuRefreshWorker
from src.app.nav_finality import NavWriteContext
from src.app.operation_state import OperationStateStore
from src.app.quality.artifact import QualityArtifactStore
from src.cli import main as mino_cli
from src.models import AssetClass, AssetType, Holding, NAVHistory
from src.service.application import PortfolioService
from src.time_utils import bj_now_naive, bj_today
from src.service.http import create_app
from src.storage.sqlite.backup import init_sqlite_storage
from src.storage.sqlite.storage import SqliteStorage


@pytest.fixture(autouse=True)
def _strict_offline_guard(monkeypatch: pytest.MonkeyPatch):
    """Guarantee zero real OpenD / Futu SDK connections and reset config after every test."""
    def _forbid_opend(*_a, **_kw):
        raise AssertionError("R1 counterexample tests must NEVER open a real OpenD connection")

    monkeypatch.setattr(BusinessCalendarService, "_futu_market_days", classmethod(_forbid_opend))
    monkeypatch.setattr(BusinessCalendarService, "_futu_market_days_window", classmethod(_forbid_opend))
    try:
        import futu  # type: ignore[import-untyped]

        monkeypatch.setattr(futu, "OpenQuoteContext", _forbid_opend, raising=False)
        monkeypatch.setattr(futu, "OpenSecTradeContext", _forbid_opend, raising=False)
    except Exception:
        pass
    yield
    config.reload_config()


def _run_cli(argv: list[str], *, service=None) -> tuple[int, dict, str]:
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    with redirect_stdout(out_buf), redirect_stderr(err_buf):
        rc = mino_cli([*argv, "--json"], service=service)
    raw_out = out_buf.getvalue().strip()
    return rc, json.loads(raw_out), err_buf.getvalue()


def _setup_sqlite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    accounts: tuple[str, ...] = ("acct-a", "acct-b"),
    extra_config: dict | None = None,
) -> tuple[Path, Path, SqliteStorage, PortfolioService]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    data_dir = tmp_path / "data"
    cfg_path = tmp_path / "config.yaml"
    cfg_data: dict = {
        "account": accounts[0] if accounts else "acct-a",
        "data": {"dir": str(data_dir)},
        "storage": {"backend": "sqlite"},
        "notifications": {"feishu": {"enabled": False}},
        "nav": {"accounts": list(accounts) if accounts else ["acct-a"], "calendar_source": "static"},
        "cash_flow": {"effects": {"cutover_date": "2026-01-01"}},
        "quality": {"accounts": list(accounts) if accounts else ["acct-a"], "instance_id": "r1-test"},
    }
    if extra_config:
        cfg_data.update(extra_config)
    cfg_path.write_text(yaml.safe_dump(cfg_data, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")
    for env_key in (
        "PORTFOLIO_CONFIG_FILE",
        "PM_DATA_DIR",
        "PM_STORAGE_BACKEND",
        "MINO_QUALITY_ACCOUNTS",
        "PM_QUALITY_ACCOUNTS",
        "MINO_ACCOUNT",
        "PORTFOLIO_ACCOUNT",
        "MINO_FEISHU_NOTIFICATIONS_ENABLED",
        "PM_FEISHU_NOTIFICATIONS_ENABLED",
        "MINO_SERVICE_PORT",
        "PORTFOLIO_SERVICE_PORT",
        "MINO_SERVICE_URL",
        "PORTFOLIO_SERVICE_URL",
    ):
        monkeypatch.delenv(env_key, raising=False)
    config.reload_config()

    init_res = init_sqlite_storage(cutover_date="2026-01-01", confirm=True, require_configured_cutover=True)
    assert init_res["success"] is True
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    svc = PortfolioService(storage=storage)
    acct_svc = svc.account_group_service(price_fetcher=None)
    for acc_id in accounts:
        acct_svc.create_account(account_id=acc_id, display_name=f"Account {acc_id}")
    return data_dir, cfg_path, storage, svc


# =====================================================================
# N1: Past-date manual nav-record / daily / nav-summary cannot use live holdings
# =====================================================================


def test_r1_n1_past_date_manual_paths_block_live_holdings_and_allow_current_day(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _, _, storage, svc = _setup_sqlite(tmp_path, monkeypatch, accounts=("acct-a",))
    # Seed 2026-05-20 NAV when cash was 10,000; then mutate holdings on 2026-05-22 to 25,000
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 5, 20),
            account="acct-a",
            total_value=Decimal("10000"),
            cash_value=Decimal("10000"),
            stock_value=Decimal("0"),
            shares=Decimal("10000"),
            nav=Decimal("1.0"),
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="canonical_daily_nav_job",
                    nav_date=date(2026, 5, 20),
                ).to_details()
            },
        )
    )
    svc.manual_holding_service().create_holding(
        account_id="acct-a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        asset_class="现金",
        currency="CNY",
        quantity=Decimal("25000"),
        dry_run=False,
        confirm=True,
    )

    # Clock is 2026-05-22 (2 days after 2026-05-20): past date D=2026-05-20 without valuation_ref MUST fail closed
    svc_day22 = PortfolioService(
        storage=storage,
        now_utc_factory=lambda: datetime(2026, 5, 22, 10, 0, tzinfo=UTC),
    )

    res_rec_prev = svc_day22.record_nav(
        account="acct-a",
        nav_date="2026-05-20",
        overwrite_existing=True,
        dry_run=True,
    )
    assert res_rec_prev["success"] is False
    assert res_rec_prev["error_code"] == "HISTORICAL_EVIDENCE_REQUIRED"
    assert "overwrite_plan" not in res_rec_prev

    res_bundle_prev = svc_day22.daily_report_bundle(
        account="acct-a",
        nav_date="2026-05-20",
        overwrite_existing=True,
        dry_run=True,
    )
    assert res_bundle_prev["success"] is False
    assert res_bundle_prev["error_code"] == "HISTORICAL_EVIDENCE_REQUIRED"

    # Existing 2026-05-20 NAV row remains untouched (still 10000)
    row_20 = storage.get_nav_on_date("acct-a", date(2026, 5, 20))
    assert row_20 is not None and Decimal(str(row_20.total_value)) == Decimal("10000")

    # Normal current-day path (nav_date == 2026-05-22) succeeds cleanly
    res_today = svc_day22.record_nav(
        account="acct-a",
        nav_date="2026-05-22",
        dry_run=True,
    )
    assert res_today["success"] is True
    assert Decimal(str(res_today["total_value"])) == Decimal("25000")


# =====================================================================
# N2: Shared service/HTTP rejects implicit overwrite + Real SQLite E2E revision readback
# =====================================================================


def test_r1_n2_http_rejects_implicit_overwrite_and_real_sqlite_overwrite_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _, _, storage, svc = _setup_sqlite(tmp_path, monkeypatch, accounts=("acct-a",))
    created_h = svc.manual_holding_service().create_holding(
        account_id="acct-a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        asset_class="现金",
        currency="CNY",
        quantity=Decimal("10000"),
        dry_run=False,
        confirm=True,
    )
    svc_day = PortfolioService(
        storage=storage,
        now_utc_factory=lambda: datetime(2026, 5, 22, 10, 0, tzinfo=UTC),
    )

    # Seed initial 2026-05-22 NAV = 10,000
    initial_write = svc_day.record_nav(
        account="acct-a",
        nav_date="2026-05-22",
        dry_run=False,
        confirm=True,
    )
    assert initial_write["success"] is True
    assert Decimal(str(storage.get_nav_on_date("acct-a", date(2026, 5, 22)).total_value)) == Decimal("10000")

    # Mutate cash to 15,000 for same-day overwrite test via ManualHoldingService
    mh = svc.manual_holding_service()
    mh.update_holding(
        created_h["holding"]["record_id"],
        expected_row_version=created_h["holding"]["row_version"],
        expected_account="acct-a",
        quantity=Decimal("15000"),
        dry_run=False,
        confirm=True,
    )

    app = create_app(service=svc_day)
    tc = TestClient(app, client=("127.0.0.1", 50000))

    # 1. Both POST routes reject omitted account AND omitted nav_date on overwrite (BOTH preview & write!)
    for path in ("/nav/record", "/report/daily-bundle"):
        for dry_run in (True, False):
            # Omitted account + explicit date
            r_no_acct = tc.post(
                path,
                json={"nav_date": "2026-05-22", "overwrite_existing": True, "dry_run": dry_run, "confirm": not dry_run},
            )
            assert r_no_acct.status_code == 200
            assert r_no_acct.json()["success"] is False
            assert r_no_acct.json()["error_code"] == "NAV_OVERWRITE_SCOPE_INVALID"

            # Explicit account + omitted date
            r_no_date = tc.post(
                path,
                json={"account": "acct-a", "overwrite_existing": True, "dry_run": dry_run, "confirm": not dry_run},
            )
            assert r_no_date.status_code == 200
            assert r_no_date.json()["success"] is False
            assert r_no_date.json()["error_code"] == "NAV_OVERWRITE_SCOPE_INVALID"

    # Normal non-overwrite preview with omitted account still works
    r_normal = tc.post("/report/daily-bundle", json={"dry_run": True})
    assert r_normal.status_code == 200

    # 2. Real SQLite E2E: preview -> stale hash rejected (zero DB change) -> blank reason rejected -> valid confirm -> readback
    r_prev = tc.post(
        "/nav/record",
        json={"account": "acct-a", "nav_date": "2026-05-22", "overwrite_existing": True, "dry_run": True},
    )
    assert r_prev.status_code == 200
    prev_body = r_prev.json()
    assert prev_body["success"] is True
    plan_sha = prev_body["overwrite_plan"]["plan_sha256"]
    assert len(plan_sha) == 64

    before_row = storage.get_nav_on_date("acct-a", date(2026, 5, 22))
    before_details_json = json.dumps(before_row.details, sort_keys=True)

    # Stale hash -> rejected with ZERO DB mutation
    r_stale = tc.post(
        "/nav/record",
        json={
            "account": "acct-a",
            "nav_date": "2026-05-22",
            "overwrite_existing": True,
            "dry_run": False,
            "confirm": True,
            "expected_plan_sha256": "0" * 64,
            "reason": "stale attempt",
        },
    )
    assert r_stale.status_code == 200
    assert r_stale.json()["success"] is False
    after_stale = storage.get_nav_on_date("acct-a", date(2026, 5, 22))
    assert Decimal(str(after_stale.total_value)) == Decimal("10000")
    assert json.dumps(after_stale.details, sort_keys=True) == before_details_json

    # Blank reason -> rejected with ZERO DB mutation
    r_blank_reason = tc.post(
        "/nav/record",
        json={
            "account": "acct-a",
            "nav_date": "2026-05-22",
            "overwrite_existing": True,
            "dry_run": False,
            "confirm": True,
            "expected_plan_sha256": plan_sha,
            "reason": "   ",
        },
    )
    assert r_blank_reason.status_code == 200
    assert r_blank_reason.json()["success"] is False
    assert Decimal(str(storage.get_nav_on_date("acct-a", date(2026, 5, 22)).total_value)) == Decimal("10000")

    # Valid confirm -> persists and readback confirms revision & manual finality
    r_ok = tc.post(
        "/nav/record",
        json={
            "account": "acct-a",
            "nav_date": "2026-05-22",
            "overwrite_existing": True,
            "dry_run": False,
            "confirm": True,
            "expected_plan_sha256": plan_sha,
            "reason": "manual dividend correction",
        },
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["success"] is True

    readback = storage.get_nav_on_date("acct-a", date(2026, 5, 22))
    assert readback is not None
    assert Decimal(str(readback.total_value)) == Decimal("15000")
    assert readback.details["finality"]["status"] == "manual"
    rev = readback.details["revision"]
    assert rev["reason"] == "manual dividend correction"
    assert Decimal(str(rev["previous"]["total_value"])) == Decimal("10000")
    assert Decimal(str(rev["result"]["total_value"])) == Decimal("15000")
    assert rev["revised_at_utc"].endswith("Z")
    assert rev["plan_sha256"] == plan_sha


# =====================================================================
# N3: Legacy daily-job --include-disabled-accounts cannot settle new NAV on archived accounts
# =====================================================================


def test_r1_n3_include_disabled_accounts_still_forbids_new_nav_on_archived_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _, _, storage, svc = _setup_sqlite(
        tmp_path,
        monkeypatch,
        accounts=("acct-a", "acct-disabled", "acct-arch"),
    )
    acct_svc = svc.account_group_service(price_fetcher=None)
    acct_svc.update_account("acct-disabled", nav_enabled=False, confirm=True)
    acct_svc.update_account("acct-arch", status="archived", confirm=True)

    ran: list[str] = []

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **_kw):
            ran.append(self.account)
            return {"success": True, "account": self.account, "nav_result": {"success": True, "nav": 1.0}}

    class PassingPreflight:
        def scan_global_orphans(self, **_kw):
            return {"success": True}

    job = DailyNavJobService(
        storage=storage,
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
        account_runner_factory=FakeRunner,
        holdings_preflight=PassingPreflight(),
    )

    # include_disabled_accounts=True runs acct-disabled, NEVER runs acct-arch (no existing row on 2026-05-22)
    res = job.run(
        accounts=["acct-disabled", "acct-arch"],
        nav_date="2026-05-22",
        include_disabled_accounts=True,
        enforce_target_mode_gate=False,
        dry_run=True,
    )
    assert res["success"] is False
    assert ran == ["acct-disabled"]
    by_acct = {item["account"]: item for item in res["items"]}
    assert by_acct["acct-arch"]["status"] == "account_archived_nav_forbidden"
    assert by_acct["acct-arch"]["error_code"] == "ACCOUNT_ARCHIVED_NAV_FORBIDDEN"

    # Existing-row revision on archived account IS still allowed
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 5, 22),
            account="acct-arch",
            total_value=Decimal("5000"),
            cash_value=Decimal("5000"),
            stock_value=Decimal("0"),
            shares=Decimal("5000"),
            nav=Decimal("1.0"),
            details={
                "finality": NavWriteContext(
                    status="final",
                    writer="daily-nav-job",
                    write_reason="canonical_daily_nav_job",
                    nav_date=date(2026, 5, 22),
                ).to_details()
            },
        )
    )
    ran.clear()
    res_rev = job.run(
        account="acct-arch",
        nav_date="2026-05-22",
        overwrite_existing=True,
        allow_named_nav_disabled=True,
        enforce_target_mode_gate=False,
        dry_run=True,
    )
    assert res_rev["success"] is True
    assert ran == ["acct-arch"]


# =====================================================================
# N4: service.timeout across 3 NAV entrypoints, inspect keys, service.port=0 consistency
# =====================================================================


def test_r1_n4_service_timeout_propagation_inspect_keys_and_port_zero_consistency(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _, cfg_path, _, _ = _setup_sqlite(
        tmp_path,
        monkeypatch,
        accounts=("acct-a",),
        extra_config={
            "service": {"host": "127.0.0.1", "port": 0, "timeout": 18, "execution": "service"},
            "cli": {"execution": "direct"},
        },
    )

    # 1. inspect --key supports service.timeout, service.execution, cli.execution
    for key, expected in (("service.timeout", 18), ("service.execution", "service"), ("cli.execution", "direct")):
        rc, env, _ = _run_cli(["admin", "config", "inspect", "--key", key])
        assert rc == 0
        assert env["data"]["values"][key]["value"] == expected

    # 2. service.port=0 preserves 0, explains runtime effective 8765, and service.url default matches get_service_url()
    assert config.get_service_port() == 8765
    assert config.get_service_url() == "http://127.0.0.1:8765"
    rc_p, env_p, _ = _run_cli(["admin", "config", "inspect", "--key", "service.port,service.url"])
    assert rc_p == 0
    assert env_p["data"]["values"]["service.port"]["value"] == 0
    assert env_p["data"]["values"]["service.port"]["effective_value"] == 8765
    assert env_p["data"]["values"]["service.url"]["default"] == "http://127.0.0.1:8765"

    # 3. All 3 NAV entrypoints pass configured service.timeout=18.0 to PortfolioServiceClient; explicit flag overrides
    seen_timeouts: list[tuple[str, float]] = []

    class FakeClient:
        def __init__(self, *, base_url=None, timeout=None):
            self.timeout = timeout

        def daily_report_bundle(self, **_kw):
            seen_timeouts.append(("daily_report_bundle", self.timeout))
            return {
                "success": True,
                "nav_result": {"success": True, "date": "2026-05-22", "nav": 1.0, "dry_run": True},
                "distribution": {"success": True, "total_value": 100, "by_type": []},
            }

        def daily_nav_job(self, **_kw):
            seen_timeouts.append(("daily_nav_job", self.timeout))
            return {"success": True, "items": []}

        def record_nav(self, **_kw):
            seen_timeouts.append(("record_nav", self.timeout))
            return {"success": True, "dry_run": True}

    import src.service.client as client_mod

    monkeypatch.setattr(client_mod, "PortfolioServiceClient", FakeClient)

    for argv in (
        ["admin", "job", "nav-summary", "--account", "acct-a", "--execution", "service"],
        ["admin", "job", "nav-close", "--account", "acct-a", "--execution", "service"],
        ["admin", "job", "nav-record", "--account", "acct-a", "--execution", "service"],
    ):
        rc, _, _ = _run_cli(argv)
        assert rc == 0
    assert [t for _, t in seen_timeouts] == [18.0, 18.0, 18.0]

    # Explicit --service-timeout overrides configured 18.0
    seen_timeouts.clear()
    rc_ov, _, _ = _run_cli(
        ["admin", "job", "nav-record", "--account", "acct-a", "--execution", "service", "--service-timeout", "3.5"]
    )
    assert rc_ov == 0
    assert seen_timeouts == [("record_nav", 3.5)]


# =====================================================================
# Q1: Delimiter-only list elements and corrupt YAML fail closed before refresh
# =====================================================================


def test_r1_q1_delimiter_list_and_corrupt_config_fail_before_refresh_preserving_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, cfg_path, _, svc = _setup_sqlite(tmp_path, monkeypatch, accounts=("acct-a",))
    artifact_store = QualityArtifactStore(data_dir / "quality" / "status.v1.json")
    prior = {
        "schema_version": "investment.quality_status.v1",
        "observed_at_utc": "2026-08-01T00:00:00Z",
        "runtime": {"status": "healthy", "checks": []},
        "datasets": [],
        "incidents": [],
        "summary": {"runtime_status": "healthy"},
    }
    artifact_store.publish(prior)

    # 1. Delimiter-only list element [',,,'] rejected on BOTH refresh entrypoints
    cfg_path.write_text(
        yaml.safe_dump({"account": "acct-a", "data": {"dir": str(data_dir)}, "storage": {"backend": "sqlite"}, "quality": {"accounts": [",,,"]}}),
        encoding="utf-8",
    )
    config.reload_config()
    for argv in (["quality", "refresh"], ["admin", "job", "quality-refresh"]):
        rc, _, _ = _run_cli(argv, service=svc)
        assert rc != 0
        assert artifact_store.read()["observed_at_utc"] == "2026-08-01T00:00:00Z"

    # 2. Corrupt YAML config file fails on BOTH refresh entrypoints without falling back or overwriting artifact
    cfg_path.write_text("quality:\n  accounts: [unterminated\n", encoding="utf-8")
    config.reload_config()
    for argv in (["quality", "refresh"], ["admin", "job", "quality-refresh"]):
        rc, _, _ = _run_cli(argv, service=svc)
        assert rc != 0
        assert artifact_store.read()["observed_at_utc"] == "2026-08-01T00:00:00Z"


# =====================================================================
# Q2: Domain summary isolation, NAV_MISSING -> unavailable, Feishu local union vs unknown, SQLite corruption
# =====================================================================


def test_r1_q2_domain_summary_nav_missing_feishu_union_and_sqlite_corruption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, cfg_path, storage, svc = _setup_sqlite(tmp_path, monkeypatch, accounts=("acct-a",))
    svc.account_group_service(price_fetcher=None).create_group(group_id="empty-grp", name="Empty")
    svc.manual_holding_service().create_holding(
        account_id="acct-a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="现金",
        asset_type="cash",
        asset_class="现金",
        currency="CNY",
        quantity=Decimal("1000"),
        dry_run=False,
        confirm=True,
    )

    # 1. Holdings exist without NAV -> --domain nav reports status="unavailable" (NOT "stale")
    rc_nav, env_nav, _ = _run_cli(["quality", "status", "--account", "acct-a", "--domain", "nav"], service=svc)
    assert rc_nav == 0
    assert env_nav["data"]["checks"][0]["status"] == "unavailable"
    assert env_nav["data"]["quality"] == "unavailable"

    # 2. Seed a NAV blocker via artifact, then filter to --domain cash -> summary MUST NOT leak nav blocker
    artifact_store = QualityArtifactStore(data_dir / "quality" / "status.v1.json")
    artifact_store.publish({
        "schema_version": "investment.quality_status.v1",
        "observed_at_utc": "2026-12-30T01:00:00Z",
        "runtime": {"status": "degraded", "checks": []},
        "datasets": [
            {
                "dataset_id": "pm.nav",
                "scope": {"account": "acct-a"},
                "status": "unavailable",
                "reason_codes": ["NAV_EVIDENCE_STALE"],
                "extensions": {"pm": {"expected_nav_date": "2026-12-29"}},
            },
            {
                "dataset_id": "pm.cash_aggregate",
                "scope": {"account": "acct-a"},
                "status": "trusted",
                "as_of_utc": "2026-12-30T01:00:00Z",
                "required_evidence_complete": True,
                "evidence_refs": [{"evidence_id": "ev-cash-1"}],
            },
        ],
        "incidents": [],
        "summary": {"blocked_account_count": 1, "blocking_consumers": ["official_nav"], "dataset_counts": {"unavailable": 1}},
    })
    rc_cash, env_cash, _ = _run_cli(["quality", "status", "--account", "acct-a", "--domain", "cash"], service=svc)
    assert rc_cash == 0
    assert env_cash["data"]["quality"] == "ok"
    assert env_cash["data"]["summary"]["blocked_account_count"] == 0
    assert env_cash["data"]["summary"]["total_blockers"] == 0

    # 3. Feishu artifact has acct-a only while local config configures [acct-a, acct-b]:
    #    - default scope includes BOTH acct-a and acct-b
    #    - --account unknown-z fails with ACCOUNT_NOT_FOUND
    #    - --domain cash does not leak global blocking_consumers
    cfg_path.write_text(
        yaml.safe_dump({
            "account": "acct-a",
            "data": {"dir": str(data_dir)},
            "storage": {"backend": "feishu"},
            "quality": {"accounts": ["acct-a", "acct-b"]},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")
    config.reload_config()
    monkeypatch.setattr(
        "src.feishu_storage.FeishuStorage.__init__",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("FeishuStorage must NOT be constructed")),
    )
    rc_f_all, env_f_all, _ = _run_cli(["quality", "status"])
    assert rc_f_all == 0
    assert set(env_f_all["data"]["accounts"]) == {"acct-a", "acct-b"}

    rc_f_unk, env_f_unk, _ = _run_cli(["quality", "status", "--account", "unknown-z"])
    assert rc_f_unk == 1
    assert env_f_unk["error"]["code"] == "ACCOUNT_NOT_FOUND"

    rc_f_cash, env_f_cash, _ = _run_cli(["quality", "status", "--account", "acct-a", "--domain", "cash"])
    assert rc_f_cash == 0
    assert env_f_cash["data"]["quality"] == "ok"
    assert "blocking_consumers" not in env_f_cash["data"]["summary"]

    # 4. SQLite missing write_seq row -> quality check AND quality check --group empty-grp report STORAGE_UNREADABLE
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")
    cfg_path.write_text(
        yaml.safe_dump({
            "account": "acct-a",
            "data": {"dir": str(data_dir)},
            "storage": {"backend": "sqlite"},
            "quality": {"accounts": ["acct-a"]},
        }),
        encoding="utf-8",
    )
    config.reload_config()
    import sqlite3

    with sqlite3.connect(data_dir / "portfolio.sqlite3") as conn:
        conn.execute("DELETE FROM db_meta WHERE key = 'write_seq'")
        conn.commit()
    for extra in (["--account", "acct-a"], ["--group", "empty-grp"]):
        rc_chk, env_chk, _ = _run_cli(["quality", "check", *extra], service=svc)
        assert rc_chk == 0
        assert env_chk["status"] == "partial"
        assert env_chk["data"]["quality"] == "blocked"
        assert env_chk["data"]["storage"]["readable"] is False
        assert any(b["code"] == "STORAGE_UNREADABLE" for b in env_chk["data"]["blockers"])


# =====================================================================
# E1 & E2: Feishu events collision/unparseable block (0 remote calls), app_id redaction, listen lifecycle
# =====================================================================


def test_r1_e1_e2_events_collision_unparseable_redaction_and_listen_lifecycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, cfg_path, _, _ = _setup_sqlite(tmp_path, monkeypatch, accounts=("acct-a",))
    secret_app_id = "cli_super_secret_app_id_999"
    cfg_path.write_text(
        yaml.safe_dump({
            "account": "acct-a",
            "data": {"dir": str(data_dir)},
            "storage": {"backend": "feishu"},
            "feishu": {
                "app_token": "base_shared_x",
                "tables": {"holdings": "tbl_same", "cash_flow": "tbl_same"},
                "listener": {"app_id": secret_app_id, "app_secret": "sec_listener"},
                "agent": {"app_id": "cli_agent_x", "app_secret": "sec_agent"},
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")
    config.reload_config()

    from src.app.cash_flow_event_service import CashFlowEventTarget
    from src.app.holdings_event_service import HoldingsEventTarget
    from src.feishu import holdings_event_adapter as hea_mod

    remote_calls: list[str] = []

    class FakeHoldingsAdapter:
        def __init__(self, target=None):
            self.target = target or HoldingsEventTarget(secret_app_id, "base_shared_x", "tbl_same")

        @staticmethod
        def sdk_available():
            return True

        def subscribe(self):
            remote_calls.append("subscribe")
            return {"success": True}

        def start(self, _accept):
            raise RuntimeError("simulated ws disconnect")

    monkeypatch.setattr(hea_mod, "FeishuHoldingsEventAdapter", FakeHoldingsAdapter)
    monkeypatch.setattr(
        HoldingsEventTarget,
        "from_config",
        classmethod(lambda cls: HoldingsEventTarget(secret_app_id, "base_shared_x", "tbl_same")),
    )

    # E1a: Same Base + same table collision -> blocked with ZERO remote calls
    monkeypatch.setattr(
        CashFlowEventTarget,
        "from_config",
        classmethod(lambda cls: CashFlowEventTarget(secret_app_id, "base_shared_x", "tbl_same")),
    )
    rc_col, env_col, _ = _run_cli(["admin", "events", "subscribe", "--scope", "holdings", "--confirm"])
    assert rc_col != 0
    assert env_col["error"]["code"] == "BITABLE_TARGET_COLLISION"
    assert remote_calls == []
    assert secret_app_id not in json.dumps(env_col)

    # E1b: Configured-but-unparseable cash_flow target -> blocked with ZERO remote calls
    monkeypatch.setattr(
        CashFlowEventTarget,
        "from_config",
        classmethod(lambda cls: (_ for _ in ()).throw(ValueError("corrupt cash_flow target"))),
    )
    rc_bad, env_bad, _ = _run_cli(["admin", "events", "subscribe", "--scope", "holdings", "--confirm"])
    assert rc_bad != 0
    assert env_bad["error"]["code"] == "CASH_FLOW_TARGET_CONFIG_INVALID"
    assert remote_calls == []
    assert secret_app_id not in json.dumps(env_bad)

    # E2a: status output AND lock error redact app_id
    rc_st, env_st, _ = _run_cli(["admin", "events", "status", "--scope", "holdings"])
    assert secret_app_id not in json.dumps(env_st)
    assert env_st["data"]["target"]["app_id"] == "***"

    t_obj = HoldingsEventTarget(secret_app_id, "base_shared_x", "tbl_same")
    with acquire_listener_locks((t_obj,), data_dir=data_dir):
        with pytest.raises(RuntimeError, match="LISTENER_ALREADY_RUNNING") as exc_info:
            with acquire_listener_locks((t_obj,), data_dir=data_dir):
                pass
        assert secret_app_id not in str(exc_info.value)

    # E2b: listen emits observable started + failed lifecycle on stderr and clean single JSON envelope on stdout
    import src.app.holding_event_inbox_service as inbox_mod
    import src.service.application as app_mod

    class FakeInbox:
        def __init__(self, storage=None):
            self.storage = storage
            self.store = SimpleNamespace()
            self.target = t_obj

        def run_worker_loop(self, stop_event, **_kw):
            stop_event.wait(0.05)

        def accept(self, _payload):
            return {"accepted": True}

    monkeypatch.setattr(inbox_mod, "HoldingEventInboxService", FakeInbox)
    monkeypatch.setattr(app_mod, "PortfolioService", lambda: SimpleNamespace(storage=SimpleNamespace()))
    rc_lis, env_lis, err_lis = _run_cli(["admin", "events", "listen", "--scope", "holdings", "--confirm"])
    assert rc_lis != 0
    assert env_lis["error"]["code"] == "LISTENER_RUNTIME_ERROR"
    assert secret_app_id not in json.dumps(env_lis)
    assert secret_app_id not in err_lis
    stderr_events = [json.loads(line) for line in err_lis.splitlines() if line.strip()]
    assert [ev["lifecycle"] for ev in stderr_events] == ["started", "failed"]


# =====================================================================
# C1 & C2: Admin effects scope/ownership, explicit manual action, bidirectional cross-entry & historical_apply hash
# =====================================================================


def test_r1_c1_c2_admin_effects_scope_ownership_explicit_action_and_hash_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, _, storage, svc = _setup_sqlite(tmp_path, monkeypatch, accounts=("acct-a", "acct-b"))
    svc.manual_holding_service().create_holding(
        account_id="acct-a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="现金",
        asset_type="cash",
        asset_class="现金",
        currency="CNY",
        quantity=Decimal("50000"),
        dry_run=False,
        confirm=True,
    )
    created = svc.cash_flow_api_service().create_cash_flow(
        account="acct-a",
        broker="盈透",
        flow_date="2026-05-10",
        amount=Decimal("10000"),
        currency="CNY",
        client_request_id="op-c1c2",
        dry_run=False,
        confirm=True,
    )
    eff_id = created["effect"]["effect_id"]

    # C1a: admin effects list without --account or --all is rejected (exit 2); --all succeeds
    rc_no_scope, _, _ = _run_cli(["admin", "audit", "cash-flow", "effects", "list"])
    assert rc_no_scope == 2
    rc_all, env_all, _ = _run_cli(["admin", "audit", "cash-flow", "effects", "list", "--all"])
    assert rc_all == 0 and env_all["data"]["scope"] == "all"

    # C1b: admin preview/confirm without --account rejected (exit 2); wrong --account rejected; ID-only show allowed
    rc_p_no_acct, _, _ = _run_cli(["admin", "audit", "cash-flow", "effects", "preview", "--effect-id", eff_id, "--external-action", "apply_delta"])
    assert rc_p_no_acct == 2
    rc_c_no_acct, _, _ = _run_cli(["admin", "audit", "cash-flow", "effects", "confirm", "--effect-id", eff_id, "--preview-hash", "h", "--external-action", "apply_delta", "--confirm"])
    assert rc_c_no_acct == 2
    rc_p_wrong, _, _ = _run_cli(["admin", "audit", "cash-flow", "effects", "preview", "--account", "acct-b", "--effect-id", eff_id, "--external-action", "apply_delta"])
    assert rc_p_wrong != 0
    rc_show, env_show, _ = _run_cli(["admin", "audit", "cash-flow", "effects", "show", "--effect-id", eff_id])
    assert rc_show == 0 and env_show["data"]["account_verified"] is False

    # C2a: admin manual preview without --external-action MUST be rejected (no auto-inference)
    rc_no_act, _, _ = _run_cli(["admin", "audit", "cash-flow", "effects", "preview", "--account", "acct-a", "--effect-id", eff_id])
    assert rc_no_act != 0

    # C2b: bidirectional cross-entry preview_hash rejection (business -> admin AND admin -> business)
    rc_bp, env_bp, _ = _run_cli(
        ["cash-flow", "effect", "preview", "--account", "acct-a", "--effect-id", eff_id, "--action", "apply_delta"],
        service=svc,
    )
    assert rc_bp == 0
    biz_hash = env_bp["data"]["preview_hash"]

    rc_ap, env_ap, _ = _run_cli([
        "admin", "audit", "cash-flow", "effects", "preview",
        "--account", "acct-a", "--effect-id", eff_id, "--external-action", "apply_delta",
    ])
    assert rc_ap == 0
    adm_hash = env_ap["data"]["preview_hash"]
    assert biz_hash != adm_hash

    # Business hash rejected on admin confirm
    rc_b2a, _, _ = _run_cli([
        "admin", "audit", "cash-flow", "effects", "confirm",
        "--account", "acct-a", "--effect-id", eff_id, "--external-action", "apply_delta",
        "--preview-hash", biz_hash, "--confirm",
    ])
    assert rc_b2a != 0

    # Admin hash rejected on business confirm
    rc_a2b, _, _ = _run_cli(
        [
            "cash-flow", "effect", "confirm",
            "--account", "acct-a", "--effect-id", eff_id, "--action", "apply_delta",
            "--preview-hash", adm_hash, "--confirm",
        ],
        service=svc,
    )
    assert rc_a2b != 0

    # C2c: pure Futu preview_hash binds historical_apply (False != True)
    from src.app.futu_sync_evidence import FutuSyncEvidenceStore

    monkeypatch.setattr(FutuSyncEvidenceStore, "manages_cash", lambda _self, _acct: True)
    eff_store = CashFlowEffectStore(data_dir / "cash_flow_effects.sqlite3")
    eff_svc = CashFlowEffectService(
        storage=storage,
        store=eff_store,
    )
    futu_eff = {
        "effect_id": "cfe_futu_test",
        "effect_kind": "cash_flow",
        "version": 1,
        "source_hash": "sh-1",
        "state": "pending",
        "mode": "apply",
        "account": "acct-a",
        "broker": "富途",
        "currency": "HKD",
        "signed_amount": "1000",
        "flow_date": "2026-05-10",
        "source": {
            "account": "acct-a",
            "broker": "富途",
            "currency": "HKD",
            "signed_amount": "1000",
            "flow_date": "2026-05-10",
            "record_id": "cf_futu_1",
        },
    }
    monkeypatch.setattr(eff_svc, "_verified_effect_source", lambda _e, **_kw: futu_eff["source"])
    monkeypatch.setattr(
        eff_svc,
        "_futu_cash_posting",
        lambda _src, _post, **_kw: {
            "mode": "posted_at",
            "posted_at": "2026-05-10T09:00:00+08:00",
            "cash_read_started_at": "2026-05-10T10:00:00+08:00",
        },
    )
    p_hist_false = eff_svc._build_preview(
        futu_eff,
        historical_apply=False,
        futu_posting={"posted_at": "2026-05-10T09:00:00+08:00"},
        entry_surface="business",
    )
    p_hist_true = eff_svc._build_preview(
        futu_eff,
        historical_apply=True,
        futu_posting={"posted_at": "2026-05-10T09:00:00+08:00"},
        entry_surface="business",
    )
    p_admin_false = eff_svc._build_preview(
        futu_eff,
        historical_apply=False,
        futu_posting={"posted_at": "2026-05-10T09:00:00+08:00"},
        entry_surface="admin",
    )
    assert p_hist_false["target_source"] == "futu_posting_record_only"
    assert p_hist_false["preview_hash"] != p_hist_true["preview_hash"]
    assert p_hist_false["preview_hash"] != p_admin_false["preview_hash"]


# =====================================================================
# S1, S2, S3: manual_cli terminal failure & inflight conflict, strict profile mapping, empty-snapshot guard
# =====================================================================


def test_r1_s1_manual_cli_terminal_failure_inflight_conflict_and_om_retry_preserved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, _, _, svc = _setup_sqlite(
        tmp_path,
        monkeypatch,
        accounts=("acct-a",),
        extra_config={
            "futu": {
                "profiles": {
                    "acct-a": {"host": "127.0.0.1", "port": 11111, "acc_id": 10001, "trd_env": "REAL", "trd_market": "US"}
                }
            }
        },
    )

    # S1a: sync submit --apply --confirm missing/blank --request-id rejected (exit 2)
    for bad_argv in (
        ["sync", "submit", "--account", "acct-a", "--apply", "--confirm"],
        ["sync", "submit", "--account", "acct-a", "--request-id", "   ", "--apply", "--confirm"],
    ):
        rc_bad, env_bad, _ = _run_cli(bad_argv, service=svc)
        assert rc_bad == 2
        assert env_bad["error"]["code"] == "INVALID_ARGUMENTS"

    # Submit manual_cli req-1
    rc_sub1, env_sub1, _ = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--request-id", "req-1", "--apply", "--confirm"],
        service=svc,
    )
    assert rc_sub1 == 0 and env_sub1["data"]["status"] == "accepted"

    # S1b: While req-1 is in-flight, preview for req-2 discloses blocker and apply is REJECTED
    rc_prev2, env_prev2, _ = _run_cli(["sync", "submit", "--account", "acct-a", "--request-id", "req-2"], service=svc)
    assert rc_prev2 == 0
    assert any(b["code"] == "SYNC_INFLIGHT_CONFLICT" and b["inflight_request_id"] == "req-1" for b in env_prev2["data"]["blockers"])

    rc_sub2, env_sub2, _ = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--request-id", "req-2", "--apply", "--confirm"],
        service=svc,
    )
    assert rc_sub2 != 0
    assert env_sub2["error"]["code"] == "SYNC_INFLIGHT_CONFLICT"

    # S1c: Execute req-1 via FutuRefreshWorker with a failing refresh -> terminal failed, NEVER rescheduled!
    from src.time_utils import bj_now_naive

    now_box = [bj_now_naive() + timedelta(seconds=5)]
    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3", now_factory=lambda: now_box[0])
    worker = FutuRefreshWorker(op_store, lambda **kw: {"success": False, "error": "simulated upstream timeout"})
    claimed = op_store.claim_futu_refresh()
    assert claimed is not None and claimed["request_id"] == "req-1"
    op_store.settle_futu_refresh(account="acct-a", request_id="req-1", result={"success": False, "error": "simulated upstream timeout"})
    assert worker is not None

    # Advance clock by 120 minutes: manual_cli req-1 MUST NOT be re-claimed!
    now_box[0] = now_box[0] + timedelta(minutes=120)
    assert op_store.claim_futu_refresh() is None

    # sync status reports failed with error message
    rc_st, env_st, _ = _run_cli(["sync", "status", "--account", "acct-a", "--request-id", "req-1"], service=svc)
    assert rc_st == 0
    assert env_st["data"]["status"] == "failed"
    assert "simulated upstream timeout" in env_st["data"]["errors"]

    # After terminal failure, a new request_id req-2 can now be admitted
    rc_sub2_ok, env_sub2_ok, _ = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--request-id", "req-2", "--apply", "--confirm"],
        service=svc,
    )
    assert rc_sub2_ok == 0 and env_sub2_ok["data"]["status"] == "accepted"

    # S1d: Control check — om_durable failure STILL retries after backoff (queue retry preserved!)
    op_store.accept_futu_refresh(account="acct-a", request_id="om-req-1", source="om_durable")
    # Claim and fail om-req-1 (claim req-2 first so om-req-1 is claimed)
    c1 = op_store.claim_futu_refresh()
    if c1 and c1["request_id"] == "req-2":
        op_store.settle_futu_refresh(account="acct-a", request_id="req-2", result={"success": True})
        c_om = op_store.claim_futu_refresh()
    else:
        c_om = c1
    assert c_om is not None and c_om["request_id"] == "om-req-1"
    op_store.settle_futu_refresh(account="acct-a", request_id="om-req-1", result={"success": False, "error": "transient"})
    now_box[0] = now_box[0] + timedelta(minutes=2)
    reclaimed_om = op_store.claim_futu_refresh()
    assert reclaimed_om is not None and reclaimed_om["request_id"] == "om-req-1"


def test_r1_s2_s3_profile_validation_case_collision_admin_account_and_empty_snapshot_guard(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _, cfg_path, _, svc = _setup_sqlite(
        tmp_path,
        monkeypatch,
        accounts=("acct-a",),
        extra_config={
            "futu": {
                "profiles": {
                    "acct-a": {"host": "127.0.0.1", "port": 11111, "acc_id": 10001, "trd_env": "REAL", "trd_market": "   "}
                }
            }
        },
    )

    # S2a: blank trd_market rejected on BOTH sync submit (even with --broker) AND admin audit futu sync
    rc_s_mkt, _, _ = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--broker", "富途", "--request-id", "r-mkt"],
        service=svc,
    )
    assert rc_s_mkt != 0
    rc_a_mkt, _, _ = _run_cli(["admin", "audit", "futu", "sync", "--account", "acct-a", "--no-service"])
    assert rc_a_mkt != 0

    # S2b: case-variant duplicate keys rejected even with explicit --broker AND on admin audit futu sync
    cfg_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg_data["futu"]["profiles"] = {
        "acct-a": {"host": "127.0.0.1", "port": 11111, "acc_id": 10001, "trd_env": "REAL", "trd_market": "US"},
        "ACCT-A": {"host": "127.0.0.1", "port": 11111, "acc_id": 20002, "trd_env": "REAL", "trd_market": "HK"},
    }
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")
    config.reload_config()

    rc_s_case, env_s_case, _ = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--broker", "富途", "--request-id", "r-case"],
        service=svc,
    )
    assert rc_s_case != 0
    assert env_s_case["error"]["code"] == "FUTU_PROFILE_CONFLICT"

    rc_a_case, env_a_case, _ = _run_cli(["admin", "audit", "futu", "sync", "--account", "acct-a", "--no-service"])
    assert rc_a_case != 0
    assert env_a_case["error"]["code"] == "FUTU_PROFILE_CONFLICT"

    # S2c: admin audit futu sync without --account rejected (exit 2)
    rc_no_acct, _, _ = _run_cli(["admin", "audit", "futu", "sync", "--no-service"])
    assert rc_no_acct == 2

    # Fix valid unique profile for S3 checks
    cfg_data["futu"]["profiles"] = {
        "acct-a": {"host": "127.0.0.1", "port": 11111, "acc_id": 10001, "trd_env": "REAL", "trd_market": "US"},
    }
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")
    config.reload_config()

    # S3a: admin --dry-run --confirm --allow-empty-stock-snapshot REJECTED!
    rc_dry_emp, env_dry_emp, _ = _run_cli([
        "admin", "audit", "futu", "sync",
        "--account", "acct-a", "--scope", "all", "--dry-run", "--confirm", "--allow-empty-stock-snapshot", "--no-service",
    ])
    assert rc_dry_emp != 0
    assert env_dry_emp["error"]["code"] == "EMPTY_SNAPSHOT_OVERWRITE_FORBIDDEN"

    # S3b: admin --scope cash-mmf --write --confirm --allow-empty-stock-snapshot REJECTED!
    rc_cm_emp, _, _ = _run_cli([
        "admin", "audit", "futu", "sync",
        "--account", "acct-a", "--scope", "cash-mmf", "--write", "--confirm", "--allow-empty-stock-snapshot", "--no-service",
    ])
    assert rc_cm_emp != 0

    # S3c: FutuBalanceSyncService.sync_portfolio rejects dry_run=True + confirm=True + allow_empty_stock_snapshot=True
    existing = Holding(
        record_id="h-1",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type=AssetType.US_STOCK,
        asset_class=AssetClass.US_ASSET,
        account="acct-a",
        broker="富途",
        quantity=10,
        avg_cost=150.0,
        currency="USD",
    )
    fake_storage = SimpleNamespace(get_holdings_fresh=lambda account, include_empty=True: [existing])
    fake_provider = SimpleNamespace(
        fetch_portfolio=lambda account: FutuPortfolioSnapshot(cash_by_currency={"CNY": 0.0}, mmf=0.0, positions=())
    )
    sync_svc = FutuBalanceSyncService(fake_storage, fake_provider)
    res_preview_emp = sync_svc.sync_portfolio(
        account="acct-a",
        dry_run=True,
        confirm=True,
        allow_empty_stock_snapshot=True,
    )
    assert res_preview_emp["success"] is False
    assert "confirmed write" in res_preview_emp["error"]


# =====================================================================
# R2 Final Rework Regressions: N2, N1, S1, Q1, E2, C2, S2
# =====================================================================


def test_r2_n2_publish_daily_report_default_preview_direct_and_http_real_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from fastapi.testclient import TestClient

    from scripts import publish_daily_report
    import src.service.application as app_module
    import src.service.client as client_module
    from src.service.http import create_app

    today_str = bj_today().isoformat()
    _, _, storage, svc = _setup_sqlite(
        tmp_path,
        monkeypatch,
        accounts=("demo",),
        extra_config={"account": "demo"},
    )
    svc.manual_holding_service().create_holding(
        account_id="demo",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="现金",
        asset_type="cash",
        asset_class="现金",
        currency="CNY",
        quantity=Decimal("25000"),
        dry_run=False,
        confirm=True,
    )

    real_svc = PortfolioService(storage=storage)
    monkeypatch.setattr(app_module, "PortfolioService", lambda: real_svc)

    # 1. Direct preview BEFORE today's NAV row exists: explicit account + omitted nav_date
    b_direct_before = publish_daily_report.build_report_data(
        price_timeout=5,
        dry_run=True,
        account="demo",
        no_service=True,
        run_id="r2-n2-direct-before",
    )
    assert b_direct_before["success"] is True
    assert b_direct_before["account"] == "demo"
    assert b_direct_before["nav_result"]["date"] == today_str

    # 2. Seed today's NAV row so preview exercises the existing-row path
    seed_res = real_svc.record_nav(
        account="demo",
        nav_date=today_str,
        dry_run=False,
        confirm=True,
    )
    assert seed_res["success"] is True

    # 3. Direct preview AFTER today's NAV row exists: explicit account AND default account (omitted)
    b_direct_after = publish_daily_report.build_report_data(
        price_timeout=5,
        dry_run=True,
        account="demo",
        no_service=True,
        run_id="r2-n2-direct-after",
    )
    assert b_direct_after["success"] is True
    assert b_direct_after["account"] == "demo"

    b_direct_default_acct = publish_daily_report.build_report_data(
        price_timeout=5,
        dry_run=True,
        account=None,
        no_service=True,
        run_id="r2-n2-direct-default",
    )
    assert b_direct_default_acct["success"] is True
    assert b_direct_default_acct["account"] == "demo"

    # 4. Real HTTP /report/daily-bundle via TestClient for BOTH explicit account and omitted default account
    app = create_app(service=real_svc)
    tc = TestClient(app, client=("127.0.0.1", 50000))

    class _HttpBridgeClient:
        def __init__(self, base_url=None, timeout=0.5):
            self.base_url = base_url
            self.timeout = timeout

        def daily_report_bundle(self, **kwargs):
            resp = tc.post("/report/daily-bundle", json=kwargs)
            assert resp.status_code == 200
            return resp.json()

    monkeypatch.setattr(client_module, "PortfolioServiceClient", _HttpBridgeClient)

    b_http_explicit = publish_daily_report.build_report_data(
        price_timeout=5,
        dry_run=True,
        account="demo",
        no_service=False,
        require_service=True,
        run_id="r2-n2-http-explicit",
    )
    assert b_http_explicit["success"] is True
    assert b_http_explicit["account"] == "demo"

    b_http_default = publish_daily_report.build_report_data(
        price_timeout=5,
        dry_run=True,
        account=None,
        no_service=False,
        require_service=True,
        run_id="r2-n2-http-default",
    )
    assert b_http_default["success"] is True
    assert b_http_default["account"] == "demo"

    # 5. Explicit overwrite with omitted account or omitted nav_date is STILL rejected on direct + HTTP
    for dry_run in (True, False):
        r1 = real_svc.daily_report_bundle(
            account="demo",
            nav_date=None,
            overwrite_existing=True,
            dry_run=dry_run,
            confirm=not dry_run,
        )
        assert r1["success"] is False and r1["error_code"] == "NAV_OVERWRITE_SCOPE_INVALID"

        r2 = tc.post(
            "/report/daily-bundle",
            json={"nav_date": today_str, "overwrite_existing": True, "dry_run": dry_run, "confirm": not dry_run},
        )
        assert r2.status_code == 200
        assert r2.json()["success"] is False
        assert r2.json()["error_code"] == "NAV_OVERWRITE_SCOPE_INVALID"


def test_r2_n1_snapshot_bypass_blocked_and_valuation_ref_replay_works(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from src.app.holdings_nav_preflight_service import HoldingsNavPreflightService
    from src.app.nav_valuation_evidence_service import NavValuationEvidenceStore

    _, _, storage, svc = _setup_sqlite(tmp_path, monkeypatch, accounts=("acct-a",))
    svc.manual_holding_service().create_holding(
        account_id="acct-a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="现金",
        asset_type="cash",
        asset_class="现金",
        currency="CNY",
        quantity=Decimal("10000"),
        dry_run=False,
        confirm=True,
    )

    # Build a live snapshot on 2026-05-25
    svc_later = PortfolioService(
        storage=storage,
        now_utc_factory=lambda: datetime(2026, 5, 25, 10, 0, tzinfo=UTC),
    )
    today_snapshot = svc_later._read_service("acct-a").build_snapshot()

    # 1. Passing live snapshot for a past nav_date MUST fail closed (preview, write, and overwrite!)
    for dry_run, overwrite in ((True, False), (False, False), (True, True), (False, True)):
        blocked = svc_later.record_nav(
            account="acct-a",
            nav_date="2026-05-22",
            snapshot=today_snapshot,
            dry_run=dry_run,
            confirm=not dry_run,
            overwrite_existing=overwrite,
            expected_plan_sha256="dummy" if (overwrite and not dry_run) else None,
        )
        assert blocked["success"] is False
        assert blocked["error_code"] == "HISTORICAL_EVIDENCE_REQUIRED"
        assert "mino admin job nav-recover" in blocked["error"]
        assert "mino admin job nav-close --account <acct> --nav-date <date> --valuation-ref <ref>" in blocked["error"]
        assert "pass a verified valuation_ref" not in blocked["error"]

    # 2. PortfolioService.record_nav and daily_report_bundle MUST NOT accept valuation_ref (reverted to 5861b9f)
    with pytest.raises(TypeError):
        svc_later.record_nav(
            account="acct-a",
            nav_date="2026-05-22",
            valuation_ref="ref-forbidden",
            dry_run=True,
        )
    with pytest.raises(TypeError):
        svc_later.daily_report_bundle(
            account="acct-a",
            nav_date="2026-05-22",
            valuation_ref="ref-forbidden",
            dry_run=True,
        )

    # 3. Same-day manual call with caller snapshot STILL succeeds
    same_day_ok = svc_later.record_nav(
        account="acct-a",
        nav_date="2026-05-25",
        snapshot=today_snapshot,
        dry_run=True,
    )
    assert same_day_ok["success"] is True

    # 4. Official replay via DailyNavJobService / nav-close --valuation-ref preserves preflight & real replay
    preflight_res = HoldingsNavPreflightService(storage=storage).prepare_account(
        account="acct-a",
        dry_run=True,
        confirm=False,
        trigger={"mode": "test_evidence"},
    )
    assert preflight_res["success"] is True
    validated = preflight_res["validated_snapshot"]
    preflight_snapshot = svc_later._read_service("acct-a").build_snapshot(
        holdings=validated.to_valuation_holdings(),
        holdings_provenance=validated.provenance(),
        holdings_warnings=list(validated.warnings),
    )
    cf_dataset = svc_later.portfolio.build_cash_flow_dataset(
        account="acct-a",
        nav_date=date(2026, 5, 22),
        run_id="run-ev-1",
    )
    ev_store = NavValuationEvidenceStore()
    prepared = ev_store.prepare(
        account="acct-a",
        nav_date=date(2026, 5, 22),
        source_run_id="run-ev-1",
        snapshot_time="2026-05-22T15:00:00+08:00",
        holdings_digest=validated.normalized_holdings_digest,
        cash_flow_financial_fingerprint=cf_dataset.financial_fingerprint,
        source_effect_store_revision=cf_dataset.effect_store_revision,
        normalized_valuation=preflight_snapshot["normalized_valuation"],
        preparation="historical_gap_recovery",
    )
    saved = ev_store.save(prepared)
    val_ref = saved["valuation_ref"]

    # Verified replay through DailyNavJobService (nav-close official path) succeeds with official holdings preflight
    job_svc = DailyNavJobService(
        storage=storage,
        portfolio=svc_later.portfolio,
        calendar=BusinessCalendarService.from_static_exchange_calendar(),
    )
    replayed_job = job_svc.run(
        account="acct-a",
        nav_date="2026-05-22",
        dry_run=True,
        confirm=False,
        valuation_ref=val_ref,
        now_utc="2026-05-23T01:00:00Z",
    )
    assert replayed_job["success"] is True, replayed_job
    assert replayed_job["items"][0]["status"] == "dry_run"
    assert replayed_job["items"][0]["holdings_preflight"] is not None

    # CLI `mino admin job nav-close --account acct-a --nav-date 2026-05-22 --valuation-ref <ref> --execution direct` also succeeds
    rc_nc, env_nc, _ = _run_cli([
        "admin", "job", "nav-close",
        "--account", "acct-a",
        "--nav-date", "2026-05-22",
        "--valuation-ref", val_ref,
        "--execution", "direct",
    ])
    assert rc_nc == 0, env_nc
    assert env_nc["data"]["items"][0]["status"] == "dry_run"

    # Date-mismatched valuation_ref on official nav-close path fails closed
    wrong_date_job = job_svc.run(
        account="acct-a",
        nav_date="2026-05-21",
        dry_run=True,
        confirm=False,
        valuation_ref=val_ref,
        now_utc="2026-05-22T01:00:00Z",
    )
    assert wrong_date_job["success"] is False


def test_r2_s1_legacy_r1_failed_manual_cli_row_not_reclaimed_by_worker_or_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from src.app.futu_refresh_worker import FutuRefreshWorker

    data_dir, _, _, svc = _setup_sqlite(
        tmp_path,
        monkeypatch,
        accounts=("acct-a", "acct-b"),
        extra_config={
            "futu": {
                "profiles": {
                    "acct-a": {"host": "127.0.0.1", "port": 11111, "acc_id": 10001, "trd_env": "REAL", "trd_market": "US"},
                    "acct-b": {"host": "127.0.0.1", "port": 11111, "acc_id": 10002, "trd_env": "REAL", "trd_market": "HK"},
                }
            }
        },
    )
    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")
    past_due = (bj_now_naive() - timedelta(minutes=10)).isoformat()

    # Pre-seed legacy R1/HEAD failed manual_cli row (state='pending', attempt_count=1, failed result_json, past-due)
    with op_store._connect_inbox_accept() as conn:
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, result_json, created_at, updated_at, source
            ) VALUES (?, ?, 'pending', 1, ?, ?, ?, ?, ?, 'manual_cli')
            """,
            (
                "acct-a",
                "legacy-fail-1",
                past_due,
                "legacy opend failure",
                json.dumps({"success": False, "error": "legacy opend failure"}),
                past_due,
                past_due,
            ),
        )
        # Pre-seed failed om_durable row (must remain retryable!)
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, result_json, created_at, updated_at, source
            ) VALUES (?, ?, 'pending', 1, ?, ?, ?, ?, ?, 'om_durable')
            """,
            (
                "acct-a",
                "om-retry-1",
                past_due,
                "om transient err",
                json.dumps({"success": False, "error": "om transient err"}),
                past_due,
                past_due,
            ),
        )
        # Pre-seed un-attempted fresh manual_cli row on acct-b (must still run!)
        conn.execute(
            """
            INSERT INTO futu_refresh_inbox(
                account, request_id, state, attempt_count, next_attempt_at,
                last_error, result_json, created_at, updated_at, source
            ) VALUES (?, ?, 'pending', 0, ?, NULL, NULL, ?, ?, 'manual_cli')
            """,
            ("acct-b", "fresh-unattempted-1", past_due, past_due, past_due),
        )

    # 1. BEFORE worker runs: sync status reports 'failed' (NOT 'queued') and preview has NO inflight conflict
    rc_st_pre, env_st_pre, _ = _run_cli(
        ["sync", "status", "--account", "acct-a", "--request-id", "legacy-fail-1"],
        service=svc,
    )
    assert rc_st_pre == 0
    assert env_st_pre["data"]["status"] == "failed"

    rc_prev_new, env_prev_new, _ = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--request-id", "new-after-legacy"],
        service=svc,
    )
    assert rc_prev_new == 0
    assert not any(b.get("code") == "SYNC_INFLIGHT_CONFLICT" for b in (env_prev_new["data"].get("blockers") or []))

    # 2. Run real FutuRefreshWorker._run_owned: legacy-fail-1 MUST NOT execute; om-retry-1 and fresh-unattempted-1 DO execute!
    executed: list[tuple[str, str]] = []
    worker: FutuRefreshWorker

    def _fake_refresh(*, account: str, request_id: str) -> dict[str, Any]:
        executed.append((account, request_id))
        if len(executed) >= 2:
            worker.stop.set()
        return {"success": True, "account": account, "request_id": request_id, "positions": []}

    worker = FutuRefreshWorker(op_store, _fake_refresh)
    worker._run_owned()

    assert ("acct-a", "legacy-fail-1") not in executed
    assert ("acct-a", "om-retry-1") in executed
    assert ("acct-b", "fresh-unattempted-1") in executed

    # Legacy row is now persisted as terminal completed (result.success=False) and sync status stays failed
    legacy_row = op_store.get_futu_refresh(account="acct-a", request_id="legacy-fail-1")
    assert legacy_row is not None and legacy_row["state"] == "completed"
    assert legacy_row["result"]["success"] is False

    # 3. Submitting a brand new manual_cli request_id for acct-a succeeds (not blocked by legacy-fail-1)
    rc_sub_new, env_sub_new, _ = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--request-id", "new-after-legacy", "--apply", "--confirm"],
        service=svc,
    )
    assert rc_sub_new == 0
    assert env_sub_new["data"]["status"] == "accepted"

    # 4. Failed futu_listener row remains retryable (state='pending') after recovery and is claimed in active mode
    listener_mappings = {"acct-a": {"mapping": "map-a"}}
    op_store.record_listener_event("acct-a", "map-a", immediate=True)
    # Consume new-after-legacy first
    claimed_manual = op_store.claim_futu_refresh(mode="active", mappings=listener_mappings)
    assert claimed_manual is not None and claimed_manual["request_id"] == "new-after-legacy"
    op_store.settle_futu_refresh(
        account="acct-a",
        request_id="new-after-legacy",
        result={"success": True, "positions": []},
    )
    first_listener = op_store.claim_futu_refresh(mode="active", mappings=listener_mappings)
    assert first_listener is not None and first_listener["source"] == "futu_listener"
    op_store.settle_futu_refresh(
        account="acct-a",
        request_id=first_listener["request_id"],
        result={"success": False, "error": "listener transient err"},
    )
    # Fast-forward next_attempt_at to past_due and verify recover_futu_refreshes leaves it retryable & claimable!
    with op_store._connect_inbox_accept() as conn:
        conn.execute(
            "UPDATE futu_refresh_inbox SET next_attempt_at = ? WHERE account = ? AND request_id = ?",
            (past_due, "acct-a", first_listener["request_id"]),
        )
    op_store.recover_futu_refreshes()
    listener_before = op_store.get_futu_refresh(account="acct-a", request_id=first_listener["request_id"])
    assert listener_before is not None and listener_before["state"] == "pending"
    claimed_listener = op_store.claim_futu_refresh(mode="active", mappings=listener_mappings)
    assert claimed_listener is not None and claimed_listener["request_id"] == first_listener["request_id"]


def test_r2_q1_corrupt_config_with_valid_env_accounts_fails_both_refresh_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, cfg_path, _, svc = _setup_sqlite(tmp_path, monkeypatch, accounts=("acct-a",))
    artifact_path = data_dir / "quality_status.json"
    sentinel = json.dumps({
        "schema_version": "quality_status.v1",
        "observed_at_utc": "2026-05-01T00:00:00Z",
        "accounts": {"acct-a": {"latest_nav_date": "2026-05-01"}},
    })
    artifact_path.write_text(sentinel, encoding="utf-8")
    old_mtime = artifact_path.stat().st_mtime_ns

    # Corrupt YAML file + VALID MINO_QUALITY_ACCOUNTS (and legacy PORTFOLIO_QUALITY_ACCOUNTS)
    cfg_path.write_text("quality:\n  accounts: [unclosed\n", encoding="utf-8")
    config.reload_config()

    for env_key in ("MINO_QUALITY_ACCOUNTS", "PORTFOLIO_QUALITY_ACCOUNTS"):
        monkeypatch.delenv("MINO_QUALITY_ACCOUNTS", raising=False)
        monkeypatch.delenv("PORTFOLIO_QUALITY_ACCOUNTS", raising=False)
        monkeypatch.setenv(env_key, "acct-a")

        rc_new, env_new, _ = _run_cli(["quality", "refresh"], service=svc)
        assert rc_new != 0
        assert env_new["error"]["code"] == "INVALID_QUALITY_CONFIG"
        assert artifact_path.read_text(encoding="utf-8") == sentinel
        assert artifact_path.stat().st_mtime_ns == old_mtime

        rc_old, env_old, _ = _run_cli(["admin", "job", "quality-refresh"])
        assert rc_old != 0
        assert env_old["error"]["code"] == "INVALID_QUALITY_CONFIG"
        assert artifact_path.read_text(encoding="utf-8") == sentinel
        assert artifact_path.stat().st_mtime_ns == old_mtime

    # Valid config file + MINO_QUALITY_ACCOUNTS retains env precedence
    cfg_path.write_text(
        yaml.safe_dump({"storage": {"backend": "sqlite"}, "quality": {"accounts": ["acct-b"]}}),
        encoding="utf-8",
    )
    config.reload_config()
    monkeypatch.delenv("PORTFOLIO_QUALITY_ACCOUNTS", raising=False)
    monkeypatch.setenv("MINO_QUALITY_ACCOUNTS", "acct-a")
    accts, src_label = config.resolve_quality_accounts_with_source()
    assert accts == ["acct-a"]
    assert src_label == "env:MINO_QUALITY_ACCOUNTS"


def test_r2_e2_events_subscribe_and_listen_redact_secrets_and_fragments_in_all_outputs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import inspect
    import logging
    import threading

    from src.app import feishu_events_ops
    from src.app.cash_flow_event_inbox_service import CashFlowEventInboxService
    from src.app.cash_flow_event_service import CashFlowEventTarget
    from src.app.holding_change_monitor_service import HoldingChangeMonitorService, MonitorSettings
    from src.app.holding_event_inbox_service import HoldingEventInboxService
    from src.app.holdings_event_service import HoldingsEventTarget
    from src.feishu.bitable_event_adapter import FeishuBitableEventAdapter
    from src.feishu.holdings_event_adapter import FeishuHoldingsEventAdapter
    import src.feishu.bitable_event_adapter as bitable_adapter_mod
    import src.feishu.holdings_event_adapter as holdings_adapter_mod
    import src.storage as storage_mod

    # 1. Free-text regex sanitization & MINOSAFE placeholder/restore MUST be completely removed
    for removed_attr in (
        "_FEISHU_APP_ID_RE",
        "_BEARER_TOKEN_RE",
        "_CREDENTIAL_KV_RE",
        "_FRAGMENT_TOKEN_RE",
        "_SAFE_CODE_KV_RE",
        "_SAFE_LOG_ID_KV_RE",
        "sanitize_event_error",
    ):
        assert not hasattr(feishu_events_ops, removed_attr), f"must remove {removed_attr}"
    ops_source = inspect.getsource(feishu_events_ops)
    assert "MINOSAFE" not in ops_source

    secret_app_id = "cli_sensitive_app_9x8y7z"
    secret_app_sec = "sec/ab/cd_topsecret_7k8m9p"
    forbidden_tokens = (
        secret_app_id,
        secret_app_sec,
        "cli_sensit",
        "sec/ab",
        "ab/c",
        "cd_t",
        "7k8m9p",
        "9x8y",
        "8y7z",
        "nsit",
        "tops",
        "8m9p",
        "k8m9p",
        "t-Dyn9999",
        "t-dyn-json-999",
        "s-dyn-json-888",
        "t-dyn-py-777",
        "s-dyn-py-666",
        "eyJ_live_jwt_abc",
        "tok_xyz999",
        "upstream_subscribe_err",
        "upstream_disconnect",
        "raw_response_msg_secret",
        "nested_code_secret_42",
        "lark_ws_raw_secret_log",
        "worker_raw_secret_exc",
        "init_raw_secret_exc",
        "target_raw_secret_exc",
        "lock_raw_secret_exc",
        "Bearer dyn_tok_555",
        "Bear9x8y",
    )

    _, _, _, _ = _setup_sqlite(
        tmp_path,
        monkeypatch,
        accounts=("acct-a",),
        extra_config={
            "storage": {"backend": "feishu"},
            "feishu": {
                "app_token": "bascnHOLD",
                "tables": {"holdings": "tblHOLD", "cash_flow": "tblCF"},
                "listener": {
                    "app_id": secret_app_id,
                    "app_secret": secret_app_sec,
                },
            },
        },
    )
    monkeypatch.setattr(storage_mod, "require_feishu_backend", lambda _op: None)

    h_target = HoldingsEventTarget(
        app_id=secret_app_id,
        file_token="bascnHOLD",
        table_id="tblHOLD",
    )
    cf_target = CashFlowEventTarget(
        app_id=secret_app_id,
        file_token="bascnCF_DISTINCT",
        table_id="tblCF",
    )
    monkeypatch.setattr(HoldingsEventTarget, "from_config", classmethod(lambda cls: h_target))
    monkeypatch.setattr(CashFlowEventTarget, "from_config", classmethod(lambda cls: cf_target))

    # 2. Strict explicit-field allowlist & redact_target_payload counterexamples
    assert feishu_events_ops.validate_safe_response_code(99991663) == 99991663
    assert feishu_events_ops.validate_safe_response_code(True) is None
    assert feishu_events_ops.validate_safe_response_code(False) is None
    assert feishu_events_ops.validate_safe_response_code("99991663") is None
    assert feishu_events_ops.validate_safe_response_code({"app_secret": "nested_code_secret_42"}) is None

    assert (
        feishu_events_ops.validate_safe_log_id(
            "lg-resp-88",
            targets=(h_target,),
            extra_secrets=(secret_app_sec,),
        )
        == "lg-resp-88"
    )
    for bad_log_id in (
        "t-Dyn9999",
        "u-user1234",
        "cli_abc123",
        "Bearer",
        "Bearer dyn_tok_555",
        "log_id=Bearer dyn_tok_555",
        "xxBearer9x8y",
        "Bear9x8y",
        "lg-9x8y-ok",
        "lg-siti-ok",
        "lg-nsit-ok",
        "lg-ab/c-ok",
        "lg-cd_t-ok",
        "lg-8m9p-ok",
        {"nested": "bad"},
        12345,
        "",
    ):
        assert (
            feishu_events_ops.validate_safe_log_id(
                bad_log_id,
                targets=(h_target,),
                extra_secrets=(secret_app_sec,),
            )
            is None
        ), f"unsafe log_id was accepted: {bad_log_id!r}"

    # redact_target_payload rejects nested dicts & unsafe strings under safe keys
    dirty_payload = {
        "app_id": secret_app_id,
        "code": {"app_secret": "nested_code_secret_42"},
        "log_id": "t-Dyn9999",
        "file_token": {"secret": secret_app_sec},
        "table_id": "Bearer dyn_tok_555",
        "event_type": "drive.file.bitable_record_changed_v1",
    }
    redacted_dirty = feishu_events_ops.redact_target_payload(
        dirty_payload,
        targets=(h_target,),
        extra_secrets=(secret_app_sec,),
    )
    redacted_dirty_json = json.dumps(redacted_dirty, ensure_ascii=False)
    for tok in (secret_app_id, secret_app_sec, "nested_code_secret_42", "t-Dyn9999", "Bearer dyn_tok_555"):
        assert tok not in redacted_dirty_json
    assert redacted_dirty["code"] is None
    assert redacted_dirty["log_id"] is None
    assert redacted_dirty["file_token"] is None
    assert redacted_dirty["table_id"] is None
    assert redacted_dirty["event_type"] == "drive.file.bitable_record_changed_v1"

    # 3. Direct FeishuBitableEventAdapter + FeishuHoldingsEventAdapter: lark-oapi/Lark ERROR logger isolation + strict allowlist
    class _FakeSubReqBuilder:
        def file_token(self, _v):
            return self

        def file_type(self, _v):
            return self

        def build(self):
            return object()

    class _FakeSubReq:
        @staticmethod
        def builder():
            return _FakeSubReqBuilder()

    leaky_sub_msg = (
        f"upstream_subscribe_err raw_response_msg_secret "
        f'app_id={secret_app_id} secret={secret_app_sec} frag=9x8y slash=ab/c '
        f'Bearer eyJ_live_jwt_abc token=tok_xyz999 '
        f'{{"tenant_access_token": "t-dyn-json-999", "app_secret": "s-dyn-json-888"}}'
    )
    leaky_listen_msg = (
        f"upstream_disconnect app_id={secret_app_id} app_secret={secret_app_sec} "
        f"frag=8y7z slash=cd_t Bearer eyJ_live_jwt_abc token=tok_xyz999 "
        f"{{'tenant_access_token': 't-dyn-py-777', 'app_secret': 's-dyn-py-666'}}"
    )

    def _make_fake_sdk(subscribe_fn, *, ws_start_fn=None):
        lark_logger = logging.getLogger("Lark")
        oapi_logger = logging.getLogger("lark_oapi.ws")

        class _FakeClientBuilder:
            def app_id(self, _v):
                return self

            def app_secret(self, _v):
                return self

            def build(self):
                lark_logger.error("lark_ws_raw_secret_log app_secret=%s token=t-Dyn9999", secret_app_sec)
                return SimpleNamespace(
                    drive=SimpleNamespace(
                        v1=SimpleNamespace(
                            file=SimpleNamespace(subscribe=subscribe_fn)
                        )
                    )
                )

        class _FakeWsClient:
            def __init__(self, app_id, app_secret, *, event_handler, log_level):
                # Real lark-oapi attaches handler/sets level during ws.Client init and logs errors!
                lark_logger.error("lark_ws_raw_secret_log ws_init %s %s", app_id, app_secret)
                oapi_logger.error("lark_ws_raw_secret_log oapi_init %s", secret_app_sec)

            def start(self):
                lark_logger.error("lark_ws_raw_secret_log ws_start %s Bearer eyJ_live_jwt_abc", secret_app_sec)
                oapi_logger.error("lark_ws_raw_secret_log oapi_start t-Dyn9999")
                if ws_start_fn is not None:
                    ws_start_fn()

        class _FakeDispatcherBuilder:
            def register_p2_customized_event(self, _et, _cb):
                return self

            def build(self):
                return object()

        return SimpleNamespace(
            logger=lark_logger,
            LogLevel=SimpleNamespace(INFO="info"),
            JSON=SimpleNamespace(marshal=lambda v: json.dumps(v)),
            EventDispatcherHandler=SimpleNamespace(builder=lambda _k, _v: _FakeDispatcherBuilder()),
            ws=SimpleNamespace(Client=_FakeWsClient),
            Client=SimpleNamespace(builder=lambda: _FakeClientBuilder()),
        )

    # Install real StreamHandler(sys.stderr) + propagate=True on Lark & lark_oapi.ws before calling adapter
    lark_logger = logging.getLogger("Lark")
    oapi_logger = logging.getLogger("lark_oapi.ws")
    orig_lark_handlers = list(lark_logger.handlers)
    orig_lark_propagate = lark_logger.propagate
    orig_lark_disabled = lark_logger.disabled
    orig_oapi_handlers = list(oapi_logger.handlers)
    orig_oapi_propagate = oapi_logger.propagate
    orig_oapi_disabled = oapi_logger.disabled
    try:
        stderr_buf = io.StringIO()
        stderr_handler = logging.StreamHandler(stderr_buf)
        lark_logger.handlers = [stderr_handler]
        lark_logger.propagate = True
        lark_logger.disabled = False
        oapi_logger.handlers = [logging.StreamHandler(stderr_buf)]
        oapi_logger.propagate = True
        oapi_logger.disabled = False

        # (3a) Valid int code + valid log_id + leaky response.msg -> preserves int code & valid log_id, NEVER emits response.msg or Lark ERROR logs!
        resp_valid = SimpleNamespace(
            code=99991663,
            msg=leaky_sub_msg,
            success=lambda: False,
            get_log_id=lambda: "lg-resp-88",
        )
        ad_resp = FeishuBitableEventAdapter(
            targets=(h_target,),
            app_secret=secret_app_sec,
            sdk_module=_make_fake_sdk(lambda _req: resp_valid),
            subscribe_request_class=_FakeSubReq,
        )
        res_valid = ad_resp.subscribe()
        assert res_valid["success"] is False
        item_valid = res_valid["results"][0]
        assert item_valid["response_code"] == 99991663
        assert item_valid["log_id"] == "lg-resp-88"
        for tok in forbidden_tokens:
            assert tok not in json.dumps(res_valid)
        assert stderr_buf.getvalue() == ""

        # (3b) Bad response fields: nested dict code with app_secret + unsafe get_log_id (t-Dyn9999 / Bearer / fragment) -> omitted, ZERO leak!
        for bad_code, bad_lid in (
            ({"app_secret": "nested_code_secret_42"}, "t-Dyn9999"),
            (True, "Bearer dyn_tok_555"),
            ("99991663", "Bear9x8y"),
            (99991663, "lg-ab/c-1"),
        ):
            resp_bad = SimpleNamespace(
                code=bad_code,
                msg=leaky_sub_msg,
                success=lambda: False,
                get_log_id=lambda _lid=bad_lid: _lid,
            )
            ad_bad = FeishuBitableEventAdapter(
                targets=(h_target,),
                app_secret=secret_app_sec,
                sdk_module=_make_fake_sdk(lambda _req, _r=resp_bad: _r),
                subscribe_request_class=_FakeSubReq,
            )
            res_bad = ad_bad.subscribe()
            item_bad = res_bad["results"][0]
            assert "log_id" not in item_bad
            if isinstance(bad_code, int) and not isinstance(bad_code, bool):
                assert item_bad["response_code"] == bad_code
            else:
                assert "response_code" not in item_bad
            for tok in forbidden_tokens:
                assert tok not in json.dumps(res_bad)

        # (3c) SDK exception on subscribe() & ws.Client start() -> fixed safe summary + exception_class, ZERO Lark ERROR log leakage!
        ad_exc = FeishuBitableEventAdapter(
            targets=(h_target,),
            app_secret=secret_app_sec,
            sdk_module=_make_fake_sdk(
                lambda _req: (_ for _ in ()).throw(RuntimeError(leaky_sub_msg)),
                ws_start_fn=lambda: (_ for _ in ()).throw(RuntimeError(leaky_listen_msg)),
            ),
            subscribe_request_class=_FakeSubReq,
        )
        res_exc = ad_exc.subscribe()
        assert res_exc["success"] is False
        assert res_exc["results"][0]["exception_class"] == "RuntimeError"
        for tok in forbidden_tokens:
            assert tok not in json.dumps(res_exc)

        with pytest.raises(RuntimeError):
            ad_exc.start(lambda _p: {"success": True})
        assert stderr_buf.getvalue() == ""

        # Holdings compatibility adapter also isolates Lark ERROR logger
        ad_hold = FeishuHoldingsEventAdapter(
            target=h_target,
            app_secret=secret_app_sec,
            sdk_module=_make_fake_sdk(
                lambda _req: resp_valid,
                ws_start_fn=lambda: (_ for _ in ()).throw(RuntimeError(leaky_listen_msg)),
            ),
            subscribe_request_class=_FakeSubReq,
        )
        with pytest.raises(RuntimeError) as hold_sub_exc:
            ad_hold.subscribe()
        for tok in forbidden_tokens:
            assert tok not in str(hold_sub_exc.value)
        assert "99991663" in str(hold_sub_exc.value) and "lg-resp-88" in str(hold_sub_exc.value)
        assert stderr_buf.getvalue() == ""

        # Logger state MUST be restored after adapter exits!
        assert lark_logger.disabled is False
        assert lark_logger.propagate is True
        assert lark_logger.handlers == [stderr_handler]
        assert oapi_logger.disabled is False
        assert oapi_logger.propagate is True
    finally:
        lark_logger.handlers = orig_lark_handlers
        lark_logger.propagate = orig_lark_propagate
        lark_logger.disabled = orig_lark_disabled
        oapi_logger.handlers = orig_oapi_handlers
        oapi_logger.propagate = orig_oapi_propagate
        oapi_logger.disabled = orig_oapi_disabled

    # 4. All 16 CLI matrix combinations (new + legacy × 2 scopes × subscribe/listen × JSON/table)
    #    separately verify BOTH stdout AND stderr have ZERO secrets and ZERO raw upstream exception text!
    class _FakeHoldingsAdapter:
        def __init__(self, target=None, **_kw):
            self.target = target or h_target
            self.app_secret = secret_app_sec

        def subscribe(self):
            raise RuntimeError(leaky_sub_msg)

        def start(self, _cb):
            raise RuntimeError(leaky_listen_msg)

    class _FakeCombinedAdapter:
        def __init__(self, targets=(), **_kw):
            self.targets = tuple(targets)
            self.app_id = secret_app_id
            self.app_secret = secret_app_sec

        def subscribe(self):
            return {
                "success": False,
                "targets": [t.as_dict() for t in self.targets],
                "results": [
                    {
                        "success": False,
                        "file_token": "bascnHOLD",
                        "response_code": 99991663,
                        "log_id": "lg-resp-88",
                        "error": leaky_sub_msg,
                    },
                    {
                        "success": False,
                        "file_token": "bascnCF_DISTINCT",
                        "code": {"app_secret": "nested_code_secret_42"},
                        "log_id": "t-Dyn9999",
                        "error": leaky_sub_msg,
                    },
                ],
            }

        def start(self, _cb):
            raise RuntimeError(leaky_listen_msg)

    monkeypatch.setattr(holdings_adapter_mod, "FeishuHoldingsEventAdapter", _FakeHoldingsAdapter)
    monkeypatch.setattr(bitable_adapter_mod, "FeishuBitableEventAdapter", _FakeCombinedAdapter)

    import src.app.cash_flow_event_completion_service as cf_comp_mod
    import src.app.cash_flow_event_inbox_service as cf_inbox_mod
    import src.app.holding_event_inbox_service as h_inbox_mod
    import src.service.application as app_mod

    monkeypatch.setattr(app_mod, "PortfolioService", lambda: SimpleNamespace(storage=SimpleNamespace()))

    class _FakeInbox:
        def __init__(self, **_kw):
            self.target = _kw.get("target") or h_target
            self.storage = SimpleNamespace()
            self.store = SimpleNamespace()

        def accept(self, _p):
            return {"success": True, "accepted": False}

        def run_worker_loop(self, *, stop_event, **_kw):
            stop_event.wait(0.05)

    monkeypatch.setattr(h_inbox_mod, "HoldingEventInboxService", _FakeInbox)
    monkeypatch.setattr(cf_inbox_mod, "CashFlowEventInboxService", _FakeInbox)
    monkeypatch.setattr(
        cf_comp_mod,
        "CashFlowEventCompletionService",
        lambda **_kw: SimpleNamespace(terminal_failure_receipts=lambda *_a, **_k: None),
    )

    def _run_raw(argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = mino_cli(argv)
        return rc, out.getvalue(), err.getvalue()

    subscribe_argvs = [
        ["admin", "events", "subscribe", "--scope", "holdings", "--confirm"],
        ["admin", "events", "subscribe", "--scope", "holdings-and-cash-flow", "--confirm"],
        ["admin", "audit", "holdings", "events", "subscribe", "--confirm"],
        ["admin", "audit", "events", "subscribe", "--confirm"],
    ]
    listen_argvs = [
        ["admin", "events", "listen", "--scope", "holdings", "--confirm"],
        ["admin", "events", "listen", "--scope", "holdings-and-cash-flow", "--confirm"],
        ["admin", "audit", "holdings", "events", "listen", "--confirm"],
        ["admin", "audit", "events", "listen", "--confirm"],
    ]

    # 8 subscribe cases (4 entries × JSON/table)
    for base_argv in subscribe_argvs:
        for mode_flags in (["--json"], []):
            rc, out, err = _run_raw(base_argv + mode_flags)
            assert rc != 0
            for stream_name, stream_val in (("stdout", out), ("stderr", err)):
                for tok in forbidden_tokens:
                    assert tok not in stream_val, f"leaked {tok!r} in {stream_name} of {base_argv + mode_flags}: {stream_val}"
            if mode_flags == ["--json"]:
                env = json.loads(out)
                assert env["error"]["code"] == "SUBSCRIPTION_FAILED"
                if "holdings-and-cash-flow" in base_argv or base_argv[:3] == ["admin", "audit", "events"]:
                    assert "99991663" in out and "lg-resp-88" in out
                else:
                    assert env["error"]["details"]["exception_class"] == "RuntimeError"

    # 8 listen cases (4 entries × JSON/table)
    for base_argv in listen_argvs:
        for mode_flags in (["--json"], []):
            rc, out, err = _run_raw(base_argv + mode_flags)
            assert rc != 0
            for stream_name, stream_val in (("stdout", out), ("stderr", err)):
                for tok in forbidden_tokens:
                    assert tok not in stream_val, f"leaked {tok!r} in {stream_name} of {base_argv + mode_flags}: {stream_val}"
            assert "LISTENER_RUNTIME_ERROR" in (out + "\n" + err)
            assert '"events_received_verified": false' in err
            if mode_flags == ["--json"]:
                env = json.loads(out)
                assert env["error"]["code"] == "LISTENER_RUNTIME_ERROR"
                assert env["error"]["details"]["exception_class"] == "RuntimeError"

    # 5. Side-channel checks: --debug flag, adapter init, target config, and lock errors NEVER leak raw text or traceback
    # (5a) --debug on subscribe/listen does NOT dump traceback or raw exception chain
    for dbg_argv in (
        ["admin", "events", "subscribe", "--scope", "holdings", "--confirm", "--debug", "--json"],
        ["admin", "events", "listen", "--scope", "holdings", "--confirm", "--debug", "--json"],
        ["admin", "audit", "events", "listen", "--confirm", "--debug"],
    ):
        rc_d, out_d, err_d = _run_raw(dbg_argv)
        assert rc_d != 0
        for stream_name, stream_val in (("stdout", out_d), ("stderr", err_d)):
            assert "Traceback (most recent call last)" not in stream_val
            for tok in forbidden_tokens:
                assert tok not in stream_val, f"--debug leaked {tok!r} in {stream_name}: {stream_val}"

    # (5b) Adapter __init__ exception containing secret + --debug
    class _FailingInitAdapter:
        def __init__(self, **_kw):
            raise ValueError(f"init_raw_secret_exc app_secret={secret_app_sec} t-Dyn9999")

    monkeypatch.setattr(holdings_adapter_mod, "FeishuHoldingsEventAdapter", _FailingInitAdapter)
    monkeypatch.setattr(bitable_adapter_mod, "FeishuBitableEventAdapter", _FailingInitAdapter)
    for init_argv in (
        ["admin", "events", "subscribe", "--scope", "holdings", "--confirm", "--debug", "--json"],
        ["admin", "events", "listen", "--scope", "holdings-and-cash-flow", "--confirm", "--debug", "--json"],
    ):
        rc_i, out_i, err_i = _run_raw(init_argv)
        assert rc_i != 0
        for stream_val in (out_i, err_i):
            assert "Traceback (most recent call last)" not in stream_val
            for tok in forbidden_tokens:
                assert tok not in stream_val

    # (5c) Lock OSError containing secret + --debug (while LISTENER_ALREADY_RUNNING stays preserved)
    monkeypatch.setattr(holdings_adapter_mod, "FeishuHoldingsEventAdapter", _FakeHoldingsAdapter)
    monkeypatch.setattr(
        feishu_events_ops,
        "acquire_listener_locks",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError(f"lock_raw_secret_exc {secret_app_sec}")),
    )
    rc_lk, out_lk, err_lk = _run_raw([
        "admin", "events", "listen", "--scope", "holdings", "--confirm", "--debug", "--json",
    ])
    assert rc_lk != 0
    for stream_val in (out_lk, err_lk):
        assert "Traceback (most recent call last)" not in stream_val
        for tok in forbidden_tokens:
            assert tok not in stream_val
    assert json.loads(out_lk)["error"]["code"] == "LISTENER_LOCK_ERROR"

    # (5d) Target/config exception on status/subscribe/listen + --debug
    monkeypatch.setattr(
        HoldingsEventTarget,
        "from_config",
        classmethod(lambda cls: (_ for _ in ()).throw(ValueError(f"target_raw_secret_exc {secret_app_sec}"))),
    )
    for tgt_argv in (
        ["admin", "events", "status", "--scope", "holdings", "--debug", "--json"],
        ["admin", "audit", "events", "status", "--debug", "--json"],
        ["admin", "events", "subscribe", "--scope", "holdings-and-cash-flow", "--confirm", "--debug", "--json"],
    ):
        rc_t, out_t, err_t = _run_raw(tgt_argv)
        for stream_val in (out_t, err_t):
            assert "Traceback (most recent call last)" not in stream_val
            for tok in forbidden_tokens:
                assert tok not in stream_val

    # 6. All 3 background worker threads MUST NOT print raw exception text on stderr!
    worker_exc_msg = f"worker_raw_secret_exc app_secret={secret_app_sec} t-Dyn9999 Bearer eyJ_live_jwt_abc"

    def _run_one_cycle_stderr(fn) -> str:
        stop_ev = threading.Event()

        def _stop_soon(_t):
            stop_ev.set()
            return True

        stop_ev.wait = _stop_soon  # type: ignore[method-assign]
        buf = io.StringIO()
        with redirect_stderr(buf):
            fn(stop_ev)
        return buf.getvalue()

    # (6a) HoldingEventInboxService.run_worker_loop
    import src.app.holding_event_inbox_service as holding_inbox_mod
    import src.app.holding_change_monitor_service as holding_monitor_mod

    monkeypatch.setattr(holding_inbox_mod, "require_feishu_backend", lambda _op: None)
    monkeypatch.setattr(holding_monitor_mod, "require_feishu_backend", lambda _op: None)

    h_inbox_real = HoldingEventInboxService(storage=SimpleNamespace(), store=SimpleNamespace(), target=h_target)
    h_inbox_real.process_due = lambda **_k: (_ for _ in ()).throw(RuntimeError(worker_exc_msg))
    h_worker_err = _run_one_cycle_stderr(lambda ev: h_inbox_real.run_worker_loop(stop_event=ev, poll_seconds=0.1))
    assert "RuntimeError" in h_worker_err
    for tok in forbidden_tokens:
        assert tok not in h_worker_err

    # (6b) CashFlowEventInboxService.run_worker_loop
    cf_inbox_real = CashFlowEventInboxService(store=SimpleNamespace(), record_handler=SimpleNamespace(), target=cf_target)
    cf_inbox_real.process_due = lambda **_k: (_ for _ in ()).throw(RuntimeError(worker_exc_msg))
    cf_worker_err = _run_one_cycle_stderr(lambda ev: cf_inbox_real.run_worker_loop(stop_event=ev, poll_seconds=0.1))
    assert "RuntimeError" in cf_worker_err
    for tok in forbidden_tokens:
        assert tok not in cf_worker_err

    # (6c) HoldingChangeMonitorService.run_worker_loop
    fake_mon_store = SimpleNamespace(
        db_path=tmp_path / "mon.sqlite3",
        configure_holding_monitor=lambda *_a, **_k: True,
        request_holding_monitor=lambda *_a, **_k: None,
    )
    mon_real = HoldingChangeMonitorService(
        storage=SimpleNamespace(),
        store=fake_mon_store,
        settings=MonitorSettings(accounts=("acct-a",), enabled=True),
        target=("bascnHOLD", "tblHOLD"),
    )
    mon_real.scan = lambda **_k: (_ for _ in ()).throw(RuntimeError(worker_exc_msg))
    mon_worker_err = _run_one_cycle_stderr(lambda ev: mon_real.run_worker_loop(stop_event=ev, poll_seconds=0.1))
    assert "RuntimeError" in mon_worker_err
    for tok in forbidden_tokens:
        assert tok not in mon_worker_err


def test_r2_c2_external_change_accept_current_binds_historical_apply_and_entry_surface(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, _, storage, svc = _setup_sqlite(tmp_path, monkeypatch, accounts=("acct-a",))
    svc.manual_holding_service().create_holding(
        account_id="acct-a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="现金",
        asset_type="cash",
        asset_class="现金",
        currency="CNY",
        quantity=Decimal("50000"),
        dry_run=False,
        confirm=True,
    )

    eff_store = CashFlowEffectStore(data_dir / "cash_flow_effects.sqlite3")
    holding_identity = CashFlowEffectService._identity("CNY-CASH", "acct-a", "盈透")
    eff_store.confirm_fingerprint(
        holding_identity=holding_identity,
        holding_record_id="old-rec",
        amount="40000.00",
        confirmation_hash="old-hash",
        effect_id=None,
    )
    source_payload = {
        "record_id": "ext_rec_1",
        "account": "acct-a",
        "broker": "盈透",
        "currency": "CNY",
        "holding_identity": holding_identity,
        "observed_amount": "50000.00",
        "last_confirmed_amount": "40000.00",
        "delta": "10000.00",
    }
    from src.app.cash_flow_effect_store import compute_effect_source_hash

    created_eff = eff_store.create_version(
        source=source_payload,
        source_hash=compute_effect_source_hash(source_payload),
        state="pending",
        mode="apply",
        effect_kind="cash_holding_external_change",
    )
    eff_id = created_eff["effect_id"]

    # 1. Admin preview without vs with --historical-apply produces DIFFERENT preview_hashes
    rc_p0, env_p0, _ = _run_cli([
        "admin", "audit", "cash-flow", "effects", "preview",
        "--account", "acct-a", "--effect-id", eff_id, "--external-action", "accept_current",
    ])
    assert rc_p0 == 0, env_p0
    h_false = env_p0["data"]["preview_hash"]

    rc_p1, env_p1, _ = _run_cli([
        "admin", "audit", "cash-flow", "effects", "preview",
        "--account", "acct-a", "--effect-id", eff_id, "--external-action", "accept_current", "--historical-apply",
    ])
    assert rc_p1 == 0, env_p1
    h_true = env_p1["data"]["preview_hash"]
    assert h_false != h_true

    # 2. entry_surface is also bound into accept_current preview_hash (business != admin)
    eff_svc = CashFlowEffectService(storage=storage, store=eff_store)
    eff_obj = eff_store.get_effect(eff_id)
    p_adm = eff_svc._build_preview(eff_obj, external_action="accept_current", historical_apply=False, entry_surface="admin")
    p_biz = eff_svc._build_preview(eff_obj, external_action="accept_current", historical_apply=False, entry_surface="business")
    assert p_adm["preview_hash"] != p_biz["preview_hash"]
    assert p_adm["preview_hash"] == h_false

    # 3. Preview with historical_apply=False, then attempt confirm with --historical-apply -> MUST REJECT without updating baseline!
    rc_reprev0, env_reprev0, _ = _run_cli([
        "admin", "audit", "cash-flow", "effects", "preview",
        "--account", "acct-a", "--effect-id", eff_id, "--external-action", "accept_current",
    ])
    assert rc_reprev0 == 0
    assert env_reprev0["data"]["preview_hash"] == h_false

    rc_mismatch, _, _ = _run_cli([
        "admin", "audit", "cash-flow", "effects", "confirm",
        "--account", "acct-a", "--effect-id", eff_id, "--external-action", "accept_current",
        "--historical-apply", "--preview-hash", h_false, "--confirm",
    ])
    assert rc_mismatch != 0
    after_mismatch = eff_store.get_effect(eff_id)
    assert after_mismatch["state"] == "stale"
    assert after_mismatch.get("confirmation") is None
    fp_after_mismatch = eff_store.get_fingerprint(holding_identity)
    assert fp_after_mismatch is not None and fp_after_mismatch["last_confirmed_amount"] == "40000.00"

    # 4. Re-preview and confirm with matching params succeeds and records exact confirmation metadata + baseline
    rc_reprev2, env_reprev2, _ = _run_cli([
        "admin", "audit", "cash-flow", "effects", "preview",
        "--account", "acct-a", "--effect-id", eff_id, "--external-action", "accept_current",
    ])
    assert rc_reprev2 == 0
    rc_ok, env_ok, _ = _run_cli([
        "admin", "audit", "cash-flow", "effects", "confirm",
        "--account", "acct-a", "--effect-id", eff_id, "--external-action", "accept_current",
        "--preview-hash", env_reprev2["data"]["preview_hash"], "--confirm",
    ])
    assert rc_ok == 0, env_ok
    final_eff = eff_store.get_effect(eff_id)
    assert final_eff["state"] == "record_only"
    assert final_eff["confirmation"]["historical_apply"] is False
    assert final_eff["confirmation"]["entry_surface"] == "admin"
    fp_after_ok = eff_store.get_fingerprint(holding_identity)
    assert fp_after_ok is not None and fp_after_ok["last_confirmed_amount"] == "50000.00"


def test_r2_s2_sync_admission_rejects_unsupported_markets_like_sg_across_all_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from src.app.futu_balance_sync_service import FutuOpenApiBalanceProvider

    data_dir, _, _, svc = _setup_sqlite(
        tmp_path,
        monkeypatch,
        accounts=("acct-sg", "acct-hk", "acct-us"),
        extra_config={
            "futu": {
                "profiles": {
                    "acct-sg": {"host": "127.0.0.1", "port": 11111, "acc_id": 20001, "trd_env": "REAL", "trd_market": "SG"},
                    "acct-hk": {"host": "127.0.0.1", "port": 11111, "acc_id": 20002, "trd_env": "REAL", "trd_market": "HK"},
                    "acct-us": {"host": "127.0.0.1", "port": 11111, "acc_id": 20003, "trd_env": "REAL", "trd_market": "US"},
                }
            }
        },
    )

    provider_constructed = []
    orig_init = FutuOpenApiBalanceProvider.__init__

    def _guard_init(self, *args, **kwargs):
        provider_constructed.append((args, kwargs))
        return orig_init(self, *args, **kwargs)

    monkeypatch.setattr(FutuOpenApiBalanceProvider, "__init__", _guard_init)

    # 1. New (sync submit) & old (sync run) async paths reject SG with BOTH omitted & explicit --broker (preview + apply)
    for subcmd in ("submit", "run"):
        for broker_flags in ([], ["--broker", "富途"]):
            for mode_flags in ([], ["--apply", "--confirm"]):
                rc, env, _ = _run_cli(
                    ["sync", subcmd, "--account", "acct-sg", "--request-id", f"sg-{subcmd}", *broker_flags, *mode_flags],
                    service=svc,
                )
                assert rc != 0, f"expected SG rejection for {subcmd} {broker_flags} {mode_flags}"
                assert env["error"]["code"] == "FUTU_PROFILE_NOT_CONFIGURED"
                assert "SG" in env["error"]["message"]

    # 2. Service admission rejects SG before inserting into inbox
    res_adm = svc.accept_futu_holdings_refresh(account="acct-sg", request_id="sg-svc-1", source="manual_cli")
    assert res_adm["success"] is False
    assert "SG" in res_adm["error"]

    op_store = OperationStateStore(data_dir / "mino_operation_state.sqlite3")
    assert op_store.get_futu_refresh(account="acct-sg", request_id="sg-submit") is None
    assert op_store.get_futu_refresh(account="acct-sg", request_id="sg-svc-1") is None

    # 3. Admin sync (both --scope all and --scope cash-mmf) rejects SG BEFORE constructing provider
    for scope in ("all", "cash-mmf"):
        rc_adm, env_adm, _ = _run_cli([
            "admin", "audit", "futu", "sync",
            "--account", "acct-sg", "--scope", scope, "--no-service",
        ])
        assert rc_adm != 0
        assert env_adm["error"]["code"] == "FUTU_PROFILE_NOT_CONFIGURED"
        assert "SG" in env_adm["error"]["message"]

    # 4. Direct FutuOpenApiBalanceProvider.from_account rejects SG BEFORE __init__
    with pytest.raises(ValueError, match="unsupported Futu sync trade market"):
        FutuOpenApiBalanceProvider.from_account("acct-sg")
    assert provider_constructed == []

    # 5. HK and US profiles STILL pass preview & admission across submit/run
    for acct, req_id in (("acct-hk", "hk-ok-1"), ("acct-us", "us-ok-1")):
        rc_ok, env_ok, _ = _run_cli(
            ["sync", "submit", "--account", acct, "--request-id", req_id, "--apply", "--confirm"],
            service=svc,
        )
        assert rc_ok == 0, env_ok
        assert env_ok["data"]["status"] == "accepted"
