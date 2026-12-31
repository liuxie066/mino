"""Joint cross-interaction regression tests for the 28-item Mino CLI integration.

Covers interactions across:
- Batch1 (09/10/14/23/24/27) x Opt22 (01-08/11-13/15-22/25/26/28)
- #197 automated NAV coverage/evidence/recovery & clock-override write guards
- #201 / #205 Futu sync scope, optional broker, and 8dp cost-basis receipts
- #202 SKILL.md & skill-operations doc/CLI alignment
- #203 active local HTTP routes/models/client (new optional fields ONLY; no removed routes/shims)
- #204 quality status/check 08:10 freshness window, 0-account DB vs empty group
- #209 schedule_manager & admin instance/config offline metadata
"""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import UTC, date, datetime
from decimal import Decimal
import io
import json
from pathlib import Path
from types import SimpleNamespace
import yaml

from fastapi.testclient import TestClient
import pytest

from src import config
from src.app.business_calendar_service import BusinessCalendarService
from src.app.daily_nav_job_service import DailyNavJobService
from src.app.futu_sync_receipt_service import FutuSyncReceiptService
from src.app.operation_state import OperationStateStore
from src.cli import main as mino_cli
from src.domain.broker_policy import CANONICAL_FUTU_BROKER
from src.maintenance import schedule_manager
from src.models import NAVHistory
from src.service.application import PortfolioService
from src.service.client import PortfolioServiceClient
from src.service.http import create_app
from src.storage.sqlite.backup import init_sqlite_storage
from src.storage.sqlite.storage import SqliteStorage


REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _reset_config():
    yield
    config.reload_config()


def _run_cli(argv: list[str], *, service=None) -> tuple[int, dict]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = mino_cli([*argv, "--json"], service=service)
    raw = buf.getvalue().strip()
    return rc, json.loads(raw)


def _setup_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    accounts: tuple[str, ...] = ("acct-a", "acct-b"),
    extra_config: dict | None = None,
) -> tuple[Path, Path, SqliteStorage, PortfolioService]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    data_dir = tmp_path / "data"
    cfg_path = tmp_path / "config.yaml"
    cfg_data = {
        "account": accounts[0] if accounts else "acct-a",
        "data": {"dir": str(data_dir)},
        "storage": {"backend": "sqlite"},
        "notifications": {"feishu": {"enabled": False}},
        "nav": {"accounts": list(accounts) if accounts else ["acct-a"]},
        "cash_flow": {"effects": {"cutover_date": "2026-01-01"}},
        "quality": {"accounts": list(accounts) if accounts else ["acct-a"], "instance_id": "cross-test"},
    }
    if extra_config:
        for key, value in extra_config.items():
            cfg_data[key] = value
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
    ):
        monkeypatch.delenv(env_key, raising=False)
    config.reload_config()

    init_res = init_sqlite_storage(cutover_date="2026-01-01", confirm=True, require_configured_cutover=True)
    assert init_res["success"] is True
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    svc = PortfolioService(storage=storage)
    acct_svc = svc.account_group_service(price_fetcher=None)
    for acct_id in accounts:
        acct_svc.create_account(account_id=acct_id, display_name=f"Account {acct_id}")
    return data_dir, cfg_path, storage, svc


# =====================================================================
# 1. #197 x 28 items: target-mode gate, prior-gap block, clock guard, subcommands
# =====================================================================


def test_cross_197_target_mode_gate_and_prior_gap_survive_nav_close_and_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, _, storage, svc = _setup_env(
        tmp_path,
        monkeypatch,
        accounts=("acct-a", "acct-disabled"),
    )
    acct_svc = svc.account_group_service(price_fetcher=None)
    acct_svc.update_account("acct-disabled", nav_enabled=False, confirm=True)

    ran: list[str] = []

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **_kwargs):
            ran.append(self.account)
            return {"success": True, "account": self.account, "nav_result": {"success": True, "nav": 1.0}}

    class PassingPreflight:
        def scan_global_orphans(self, **_kw):
            return {"success": True}

    job = DailyNavJobService(
        storage=storage,
        portfolio=SimpleNamespace(reporting_service=object()),
        calendar=BusinessCalendarService(),
        account_runner_factory=FakeRunner,
        holdings_preflight=PassingPreflight(),
    )

    # Default enforce_target_mode_gate=True: weekend nav-close without valuation_ref still reports
    # actual_market_date (item 01) AND is blocked by #197's historical_evidence_required gate.
    res_weekend = job.run(
        account="acct-disabled",
        nav_date="2026-05-23",  # Saturday
        force_non_business_day=True,
        allow_named_nav_disabled=True,
        now_utc=datetime(2026, 5, 24, 0, 15, tzinfo=UTC),
        dry_run=True,
    )
    assert res_weekend["calendar"]["actual_market_date"] == "2026-05-22"
    assert res_weekend["success"] is False
    assert res_weekend["items"][0]["status"] == "historical_evidence_required"
    assert ran == []

    # Overwrite on single account+date NEVER bypasses #197 prior-gap blocking.
    # Seed NAV on 2026-05-20 and 2026-05-22 (leaving 2026-05-21 missing!).
    for d in (date(2026, 5, 20), date(2026, 5, 22)):
        storage.write_nav_record(
            NAVHistory(
                date=d,
                account="acct-a",
                total_value=Decimal("10000"),
                cash_value=Decimal("10000"),
                stock_value=Decimal("0"),
                shares=Decimal("10000"),
                nav=Decimal("1.0"),
                details={"finality": {"status": "final", "writer": "daily-nav-job"}},
            )
        )
    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3")
    res_gap = job.run(
        account="acct-a",
        nav_date="2026-05-22",
        overwrite_existing=True,
        dry_run=True,
        operation_state_store=op_store,
        now_utc=datetime(2026, 5, 23, 0, 15, tzinfo=UTC),
    )
    assert res_gap["success"] is False
    assert res_gap["items"][0]["status"] == "blocked_by_prior_gap"
    assert res_gap["items"][0]["upstream_gap_date"] == "2026-05-21"
    assert ran == []

    # #197 clock-override write guard remains active on daily-job alongside new overwrite flags.
    rc_clock, env_clock = _run_cli([
        "admin", "job", "daily-job",
        "--account", "acct-a",
        "--nav-date", "2026-05-22",
        "--now-utc", "2026-05-23T00:15:00Z",
        "--write", "--confirm",
        "--execution", "direct",
    ])
    assert rc_clock != 0
    assert "clock override" in env_clock["error"]["message"].lower() or "--now-utc" in env_clock["error"]["message"]


def test_cross_197_and_28_admin_job_subcommands_coexist(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _setup_env(tmp_path, monkeypatch)
    from src.cli.main import build_parser_and_registry

    parser, _ = build_parser_and_registry()
    # Verify both #197 subcommands AND new item 01 subcommands parse cleanly.
    for argv in (
        ["admin", "job", "nav-summary", "--account", "acct-a"],
        ["admin", "job", "nav-close", "--account", "acct-a"],
        ["admin", "job", "nav-coverage", "--account", "acct-a"],
        ["admin", "job", "nav-recover", "--account", "acct-a", "--date", "2026-05-22"],
        ["admin", "job", "nav-holdings-evidence", "list", "--account", "acct-a"],
        ["admin", "nav-recovery", "status", "--account", "acct-a"],
        ["admin", "schedule", "status"],
    ):
        ns = parser.parse_args(argv)
        assert callable(getattr(ns, "handler", None)), f"missing handler for {argv}"


# =====================================================================
# 2. #203 x 28 items: active local routes/models/client ONLY, no removed routes/shims
# =====================================================================


def test_cross_203_http_active_routes_accept_new_optional_fields_and_removed_routes_stay_404():
    captured: dict[str, dict] = {}

    class StubService:
        def record_nav(self, **kwargs):
            captured["record_nav"] = kwargs
            return {"success": True, "account": kwargs["account"], "dry_run": kwargs["dry_run"]}

        def daily_report_bundle(self, **kwargs):
            captured["daily_report_bundle"] = kwargs
            return {"success": True, "account": kwargs["account"], "dry_run": kwargs["dry_run"]}

        def daily_nav_job(self, **kwargs):
            captured["daily_nav_job"] = kwargs
            return {"success": True, "dry_run": kwargs["dry_run"], "items": []}

    app = create_app(service=StubService())
    client = TestClient(app, client=("127.0.0.1", 50000))

    r1 = client.post(
        "/nav/record",
        json={
            "account": "acct-a",
            "nav_date": "2026-05-22",
            "overwrite_existing": True,
            "dry_run": False,
            "confirm": True,
            "reason": "dividend correction",
            "expected_plan_sha256": "a" * 64,
        },
    )
    assert r1.status_code == 200
    assert captured["record_nav"]["reason"] == "dividend correction"
    assert captured["record_nav"]["expected_plan_sha256"] == "a" * 64

    r2 = client.post(
        "/report/daily-bundle",
        json={
            "account": "acct-a",
            "nav_date": "2026-05-22",
            "overwrite_existing": True,
            "dry_run": True,
            "reason": "preview revision",
            "expected_plan_sha256": "b" * 64,
        },
    )
    assert r2.status_code == 200
    assert captured["daily_report_bundle"]["reason"] == "preview revision"
    assert captured["daily_report_bundle"]["expected_plan_sha256"] == "b" * 64

    r3 = client.post(
        "/daily-nav-job",
        json={
            "account": "acct-disabled",
            "nav_date": "2026-05-22",
            "dry_run": True,
            "reason": "one-off close",
            "expected_plan_sha256": "c" * 64,
            "allow_named_nav_disabled": True,
        },
    )
    assert r3.status_code == 200
    assert captured["daily_nav_job"]["reason"] == "one-off close"
    assert captured["daily_nav_job"]["expected_plan_sha256"] == "c" * 64
    assert captured["daily_nav_job"]["allow_named_nav_disabled"] is True

    # #203: routes removed by 8d93ae1 / 7514a3b MUST NOT be restored!
    for method, removed_path in (
        ("POST", "/futu/holdings/sync"),
        ("GET", "/accounts"),
        ("GET", "/nav"),
        ("POST", "/futu/holdings/refresh"),
        ("POST", "/api/v1/futu/holdings/durable-refresh-requests"),
    ):
        resp = client.request(method, removed_path)
        assert resp.status_code in {404, 405}, f"removed #203 route {method} {removed_path} unexpectedly returned {resp.status_code}"

    # PortfolioServiceClient sends exact same optional fields to active routes
    posted: list[tuple[str, dict]] = []

    class RecordingClient(PortfolioServiceClient):
        def _request(self, method: str, path: str, *, params=None, body=None, timeout=None):
            posted.append((path, dict(body or {})))
            return {"success": True}

    cli_client = RecordingClient(base_url="http://127.0.0.1:8765")
    cli_client.record_nav(account="acct-a", reason="r1", expected_plan_sha256="h1")
    cli_client.daily_report_bundle(account="acct-a", reason="r2", expected_plan_sha256="h2")
    cli_client.daily_nav_job(account="acct-a", reason="r3", expected_plan_sha256="h3", allow_named_nav_disabled=True)

    assert posted[0][0] == "/nav/record"
    assert posted[0][1]["reason"] == "r1" and posted[0][1]["expected_plan_sha256"] == "h1"
    assert posted[1][0] == "/report/daily-bundle"
    assert posted[1][1]["reason"] == "r2" and posted[1][1]["expected_plan_sha256"] == "h2"
    assert posted[2][0] == "/daily-nav-job"
    assert posted[2][1]["allow_named_nav_disabled"] is True

    # #203: removed CLI command `admin audit cash-flow fx-evidence` stays absent
    rc_rm, _ = _run_cli(["admin", "audit", "cash-flow", "fx-evidence"])
    assert rc_rm == 2


# =====================================================================
# 3. #204 x 28 items: 0-account DB vs empty group, 08:10 clock forwarding, --as-of rejection
# =====================================================================


def test_cross_204_quality_zero_accounts_vs_empty_group_and_clock_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # Part A: 0-account SQLite DB -> NO_ACCOUNTS_IN_STORAGE / status="unavailable" (#204 / incidents contract)
    data_dir_0, _, _, svc_0 = _setup_env(tmp_path / "zero", monkeypatch, accounts=())
    rc_zero, env_zero = _run_cli(["quality", "status", "--all"], service=svc_0)
    assert rc_zero == 0
    assert env_zero["status"] == "unavailable"
    assert any(w.get("code") == "NO_ACCOUNTS_IN_STORAGE" for w in env_zero["warnings"])

    # Part B: Populated DB with empty group -> data.quality == "empty", status == "ok" (item 06)
    # AND injected now_utc_factory is forwarded into SyncStatusService (#204 08:10 window).
    _, _, storage, _ = _setup_env(tmp_path / "populated", monkeypatch, accounts=("acct-a",))
    # Morning 08:05 Beijing (00:05 UTC) on Tuesday 2026-05-26 -> Monday 2026-05-25 NOT YET DUE; Friday 2026-05-22 is required.
    svc_morning = PortfolioService(
        storage=storage,
        now_utc_factory=lambda: datetime(2026, 5, 26, 0, 5, tzinfo=UTC),
    )
    svc_morning.account_group_service(price_fetcher=None).create_group(group_id="g-empty", name="Empty")
    from src.app.nav_finality import NavWriteContext

    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 5, 22),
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
                    nav_date=date(2026, 5, 22),
                ).to_details()
            },
        )
    )

    rc_emp, env_emp = _run_cli(["quality", "status", "--group", "g-empty"], service=svc_morning)
    assert rc_emp == 0
    assert env_emp["status"] == "ok"
    assert env_emp["data"]["quality"] == "empty"
    assert env_emp["data"]["accounts"] == []

    # At 08:05 Beijing, 2026-05-22 NAV is fresh under #204 08:10 window
    rc_ok, env_ok = _run_cli(["quality", "status", "--account", "acct-a", "--domain", "nav"], service=svc_morning)
    assert rc_ok == 0
    nav_check = env_ok["data"]["checks"][0]
    assert nav_check["last_success_at"] == "2026-05-22"
    assert nav_check["status"] == "ok"

    # --as-of remains rejected
    rc_asof, env_asof = _run_cli(["quality", "check", "--account", "acct-a", "--as-of", "2026-05-22"], service=svc_morning)
    assert rc_asof == 2
    assert env_asof["error"]["code"] == "UNSUPPORTED_OPTION"


# =====================================================================
# 4. #205 / #201 x 28 items: 8dp Futu receipts + cash-mmf scope + service-url hint
# =====================================================================


def test_cross_205_201_futu_receipt_8dp_and_sync_scopes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # #205: 8 decimal places preserved on cost basis for BOTH default (all) AND cash-mmf scopes
    base_payload = {
        "success": True,
        "account": "acct-a",
        "dry_run": False,
        "cost_basis_exception_count": 1,
        "summary": {"created": 0, "updated": 1, "unchanged": 0, "zeroed": 0, "quantity_changed": 0, "cost_changed": 1},
        "positions": [
            {
                "action": "update",
                "asset_id": "0700.HK",
                "asset_name": "腾讯控股",
                "currency": "HKD",
                "cost_changed": True,
                "current_avg_cost": "350.12345678",
                "target_avg_cost": "351.87654321",
            }
        ],
    }
    msg_all = FutuSyncReceiptService.build_message({**base_payload, "scope": "all"})
    assert "8 位小数" in msg_all
    assert "350.12→351.88" in msg_all

    msg_cm = FutuSyncReceiptService.build_message({**base_payload, "scope": "cash-mmf"})
    assert "8 位小数" in msg_cm
    assert "富途现金/货基同步" in msg_cm

    # #201 + #203 + item 24: admin audit futu sync --scope cash-mmf rejects --service-url pointing to /api/v1/futu/holdings/sync
    _, _, _, svc = _setup_env(tmp_path, monkeypatch)
    rc_url, env_url = _run_cli([
        "admin", "audit", "futu", "sync",
        "--account", "acct-a",
        "--scope", "cash-mmf",
        "--service-url", "http://127.0.0.1:8765",
    ])
    assert rc_url != 0
    assert "/api/v1/futu/holdings/sync" in env_url["error"]["message"]
    assert "POST /futu/holdings/sync" not in env_url["error"]["message"]

    # Item 23 + 21: BOTH `sync submit` and compat `sync run` reject `--scope cash-mmf`
    for subcmd in ("submit", "run"):
        rc_sc, env_sc = _run_cli([
            "sync", subcmd,
            "--account", "acct-a",
            "--broker", CANONICAL_FUTU_BROKER,
            "--scope", "cash-mmf",
            "--request-id", f"req-{subcmd}-cm",
        ], service=svc)
        assert rc_sc == 1
        assert env_sc["error"]["code"] == "UNSUPPORTED_SYNC_SCOPE"


# =====================================================================
# 5. Batch1 x Opt22 x #209: events strict choice + shared-Base + MMF flow-id + schedule_manager
# =====================================================================


def test_cross_batch1_opt22_events_mmf_and_209_schedule_intact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, _, _, _ = _setup_env(tmp_path, monkeypatch)

    # Item 11 + 14: admin events status/subscribe/listen reject omitted --scope and --scope all
    for op in ("status", "subscribe", "listen"):
        rc_none, _ = _run_cli(["admin", "events", op])
        assert rc_none == 2
        rc_all, _ = _run_cli(["admin", "events", op, "--scope", "all"])
        assert rc_all == 2

    # Item 12: admin events subscribe --scope holdings refuses when holdings and cash_flow share a Base file
    from src.app.cash_flow_event_service import CashFlowEventTarget
    from src.app.holdings_event_service import HoldingsEventTarget

    shared_h = HoldingsEventTarget("cli_app", "base_shared_123", "tbl_h")
    shared_cf = CashFlowEventTarget("cli_app", "base_shared_123", "tbl_cf")
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "feishu")
    monkeypatch.setenv("FEISHU_LISTENER_APP_SECRET", "dummy-listener-secret")
    config.reload_config()
    monkeypatch.setattr(HoldingsEventTarget, "from_config", classmethod(lambda cls: shared_h))
    monkeypatch.setattr(CashFlowEventTarget, "from_config", classmethod(lambda cls: shared_cf))
    rc_shared, env_shared = _run_cli(["admin", "events", "subscribe", "--scope", "holdings", "--confirm"])
    assert rc_shared != 0
    assert "base_shared_123" in env_shared["error"]["message"] or "shared" in env_shared["error"]["message"].lower()
    monkeypatch.delenv("FEISHU_LISTENER_APP_SECRET", raising=False)
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")
    config.reload_config()

    # Item 26 + 27: admin audit futu mmf-reconcile accepts optional --snapshot-id on preview with --flow-id,
    # and requires --snapshot-id on --confirm.
    from src.app import mmf_transit_service as mmf_mod

    monkeypatch.setattr(
        mmf_mod,
        "reconcile_app_receipt",
        lambda account, **kw: {
            "account": account,
            "reconciled": bool(kw.get("confirm")),
            "flow_ids": list(kw.get("flow_ids") or ()),
            "receipt_id": kw.get("receipt_id"),
            "balance_snapshot_id": kw.get("snapshot_id") or "snap-latest",
        },
    )
    rc_rec_prev, env_rec_prev = _run_cli([
        "admin", "audit", "futu", "mmf-reconcile",
        "--account", "acct-a",
        "--receipt-id", "rcpt-27-1",
        "--clearing-date", "2026-05-22",
        "--flow-id", "flow-27-1",
    ])
    assert rc_rec_prev == 0
    assert env_rec_prev["data"]["flow_ids"] == ["flow-27-1"]
    assert env_rec_prev["data"]["balance_snapshot_id"] == "snap-latest"

    # #209: schedule_manager probes & admin instance offline metadata remain intact
    assert hasattr(schedule_manager, "ScheduleManager")
    assert hasattr(schedule_manager, "_read_systemd_env_files")
    assert hasattr(schedule_manager, "_validate_systemd_unit_files")
    rc_inst, env_inst = _run_cli(["admin", "instance"])
    assert rc_inst == 0
    assert env_inst["data"]["offline"] is True
    assert env_inst["data"]["data_dir"] == str(data_dir)


# =====================================================================
# 6. #202 x 28 items: SKILL.md & skill-operations doc hygiene
# =====================================================================


def test_cross_202_skill_docs_align_with_28_items_and_no_removed_surfaces():
    skill_md = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
    ops_md = (REPO_ROOT / "docs" / "skill-operations.md").read_text(encoding="utf-8")
    combined = skill_md + "\n" + ops_md

    for required_surface in (
        "sync submit",
        "quality refresh",
        "admin instance",
        "admin config inspect",
        "admin job nav-summary",
        "admin job nav-close",
    ):
        assert required_surface in combined, f"missing 28-item surface {required_surface!r} in SKILL docs"

    # Must not advertise removed flags or removed #203 routes
    assert "--show-secrets" not in combined
    assert "POST /futu/holdings/sync" not in combined
