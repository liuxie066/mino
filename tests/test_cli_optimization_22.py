"""Comprehensive isolated tests covering all 22 CLI optimization items (01-08, 11-13, 15-22, 25, 26, 28)."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
import io
import json
from pathlib import Path
from types import SimpleNamespace
import yaml

import pytest

from src import config
from src.app.business_calendar_service import BusinessCalendarService
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.daily_nav_job_service import DailyNavJobService
from src.app.feishu_events_ops import (
    acquire_listener_locks,
    check_holdings_file_subscription_scope,
    resolve_event_scope,
)
from src.app.futu_balance_sync_service import (
    FutuBalanceSyncService,
    FutuPositionSnapshot,
)
from src.app.mmf_transit_service import publish_mmf_funding, record_app_receipt
from src.app.nav_overwrite_plan import build_nav_overwrite_plan, build_nav_revision_record
from src.app.operation_state import OperationStateStore
from src.app.quality.artifact import QualityArtifactStore
from src.cli import main as mino_cli
from src.domain.broker_policy import CANONICAL_FUTU_BROKER
from src.models import AssetClass, AssetType, Holding, NAVHistory
from src.service.application import PortfolioService
from src.storage.sqlite.backup import init_sqlite_storage
from src.storage.sqlite.storage import SqliteStorage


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


def _setup_sqlite_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    extra_config: dict | None = None,
) -> tuple[Path, Path, SqliteStorage, PortfolioService]:
    data_dir = tmp_path / "data"
    cfg_path = tmp_path / "config.yaml"
    cfg_data = {
        "account": "acct-a",
        "data": {"dir": str(data_dir)},
        "storage": {"backend": "sqlite"},
        "notifications": {"feishu": {"enabled": False}},
        "nav": {"accounts": ["acct-a", "acct-b"]},
        "cash_flow": {"effects": {"cutover_date": "2026-01-01"}},
        "quality": {"accounts": ["acct-a", "acct-b"], "instance_id": "test-local"},
    }
    if extra_config:
        for k, v in extra_config.items():
            cfg_data[k] = v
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
    acct_svc.create_account(account_id="acct-a", display_name="Account A")
    acct_svc.create_account(account_id="acct-b", display_name="Account B")
    return data_dir, cfg_path, storage, svc


# =====================================================================
# GROUP 1: 01, 02, 03 — Daily NAV (nav-summary, nav-close, nav-record)
# =====================================================================


def test_01_nav_summary_nav_close_and_nav_record_default_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, _, storage, svc = _setup_sqlite_env(tmp_path, monkeypatch)

    # nav-summary requires single explicit --account
    rc_missing, env_missing = _run_cli(["admin", "job", "nav-summary"])
    assert rc_missing == 2
    assert env_missing["success"] is False

    rc_multi, env_multi = _run_cli(["admin", "job", "nav-summary", "--account", "acct-a,acct-b", "--execution", "direct"])
    assert rc_multi != 0
    assert "single account" in env_multi["error"]["message"]

    # nav-summary read-only returns nav + distribution
    class FakeSvc:
        def daily_report_bundle(self, **kwargs):
            assert kwargs["dry_run"] is True
            assert kwargs["confirm"] is False
            return {
                "success": True,
                "nav_result": {"success": True, "date": "2026-05-22", "nav": 1.15, "dry_run": True},
                "distribution": {"success": True, "total_value": 10000, "by_type": []},
            }

        def record_nav(self, **kwargs):
            return {"success": True, "account": kwargs["account"] or "acct-a", "dry_run": kwargs["dry_run"]}

    import src.service.application as app_mod

    monkeypatch.setattr(app_mod, "PortfolioService", FakeSvc)
    rc_sum, env_sum = _run_cli(["admin", "job", "nav-summary", "--account", "acct-a", "--execution", "direct"])
    assert rc_sum == 0
    assert env_sum["data"]["read_only"] is True
    assert env_sum["data"]["account"] == "acct-a"
    assert env_sum["data"]["nav"]["nav"] == "1.15"

    # 01: nav-record omitted account resolves default account + migration notice
    rc_rec, env_rec = _run_cli(["admin", "job", "nav-record", "--execution", "direct"])
    assert rc_rec == 0
    assert env_rec["data"]["resolved_default_account"] is True
    assert env_rec["data"]["resolved_account"] == "acct-a"
    assert any("--account acct-a" in str(w) for w in env_rec["data"]["warnings"])

    # 01: nav-close requires --account or --all; --allow-non-business-day requires --nav-date
    rc_nc_none, _ = _run_cli(["admin", "job", "nav-close", "--execution", "direct"])
    assert rc_nc_none == 2
    rc_nc_both, _ = _run_cli(["admin", "job", "nav-close", "--account", "acct-a", "--all", "--execution", "direct"])
    assert rc_nc_both == 2
    rc_nc_nbd, env_nc_nbd = _run_cli(
        ["admin", "job", "nav-close", "--account", "acct-a", "--allow-non-business-day", "--execution", "direct"]
    )
    assert rc_nc_nbd != 0
    assert "--nav-date" in env_nc_nbd["error"]["message"]


def test_01_nav_close_disabled_vs_archived_and_weekend_market_date(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, _, storage, svc = _setup_sqlite_env(
        tmp_path,
        monkeypatch,
        extra_config={"nav": {"accounts": ["acct-a", "acct-disabled", "acct-arch"]}},
    )
    acct_svc = svc.account_group_service(price_fetcher=None)
    acct_svc.create_account(account_id="acct-disabled", display_name="Disabled", nav_enabled=False)
    acct_svc.create_account(account_id="acct-arch", display_name="Archived")
    acct_svc.update_account("acct-arch", status="archived", confirm=True)

    ran: list[str] = []

    class FakeRunner:
        def __init__(self, account):
            self.account = account

        def run(self, **kwargs):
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

    # Named active nav_enabled=False account settles one-off without modifying nav_enabled flag
    # (enforce_target_mode_gate=False isolates the disabled-account & weekend metadata path from #197's historical-date gate)
    res_named = job.run(
        account="acct-disabled",
        nav_date="2026-05-23",  # Saturday
        force_non_business_day=True,
        allow_named_nav_disabled=True,
        enforce_target_mode_gate=False,
        dry_run=True,
    )
    assert res_named["success"] is True
    assert ran == ["acct-disabled"]
    assert res_named["calendar"]["actual_market_date"] == "2026-05-22"
    assert storage.accounts.get_account("acct-disabled")["nav_enabled"] is False

    # Named archived account is FORBIDDEN for new formal settlement
    res_arch = job.run(
        account="acct-arch",
        nav_date="2026-05-22",
        allow_named_nav_disabled=True,
        dry_run=True,
    )
    assert res_arch["success"] is False
    assert res_arch["items"][0]["status"] == "account_archived_nav_forbidden"


def test_02_03_nav_overwrite_guard_plan_hash_and_revision_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, _, storage, svc = _setup_sqlite_env(tmp_path, monkeypatch)

    # 03: Multi-account overwrite rejected on BOTH legacy daily-job AND nav-close
    for cmd in (
        ["admin", "job", "daily-job", "--accounts", "acct-a,acct-b", "--nav-date", "2026-05-22", "--overwrite", "--execution", "direct"],
        ["admin", "job", "nav-close", "--account", "acct-a,acct-b", "--nav-date", "2026-05-22", "--overwrite", "--execution", "direct"],
        ["admin", "job", "nav-close", "--all", "--nav-date", "2026-05-22", "--overwrite", "--execution", "direct"],
        ["admin", "job", "nav-record", "--account", "acct-a", "--overwrite", "--execution", "direct"],
        ["admin", "job", "nav-record", "--nav-date", "2026-05-22", "--overwrite", "--execution", "direct"],
    ):
        rc, env = _run_cli(cmd)
        assert rc != 0, f"expected failure for {cmd}"
        assert env["error"]["code"] == "NAV_OVERWRITE_SCOPE_INVALID"

    # 02 & 03: Overwrite plan hash determinism + revision audit trail
    existing = NAVHistory(
        record_id="nav-old-1",
        date=date(2026, 5, 22),
        account="acct-a",
        total_value=Decimal("100000"),
        cash_value=Decimal("100000"),
        stock_value=Decimal("0"),
        shares=Decimal("100000"),
        nav=Decimal("1.0000"),
        details={"finality": {"status": "manual", "writer": "nav-record"}},
    )
    proposed = NAVHistory(
        date=date(2026, 5, 22),
        account="acct-a",
        total_value=Decimal("105000"),
        cash_value=Decimal("105000"),
        stock_value=Decimal("0"),
        shares=Decimal("100000"),
        nav=Decimal("1.0500"),
    )
    plan1 = build_nav_overwrite_plan(
        account="acct-a",
        nav_date=date(2026, 5, 22),
        writer="nav-record",
        finality_status="manual",
        existing=existing,
        proposed_nav_record=proposed,
    )
    plan2 = build_nav_overwrite_plan(
        account="acct-a",
        nav_date=date(2026, 5, 22),
        writer="nav-record",
        finality_status="manual",
        existing=existing,
        proposed_nav_record=proposed,
    )
    assert plan1["plan_sha256"] == plan2["plan_sha256"]
    assert plan1["requires_reason"] is True
    assert plan1["diff"]["total_value_delta"] == "5000"
    assert plan1["diff"]["nav_delta"] == "0.05"

    # Material change changes hash
    proposed_changed = proposed.model_copy(update={"total_value": Decimal("106000"), "nav": Decimal("1.0600")})
    plan3 = build_nav_overwrite_plan(
        account="acct-a",
        nav_date=date(2026, 5, 22),
        writer="nav-record",
        finality_status="manual",
        existing=existing,
        proposed_nav_record=proposed_changed,
    )
    assert plan3["plan_sha256"] != plan1["plan_sha256"]

    # Revision record rejects empty reason and records previous/result/source/time
    with pytest.raises(ValueError, match="reason"):
        build_nav_revision_record(
            reason="   ",
            writer="nav-record",
            finality_status="manual",
            existing=existing,
            proposed_nav_record=proposed,
            plan_sha256=plan1["plan_sha256"],
        )
    rev = build_nav_revision_record(
        reason="fix dividend cash balance",
        writer="nav-record",
        finality_status="manual",
        existing=existing,
        proposed_nav_record=proposed,
        plan_sha256=plan1["plan_sha256"],
    )
    assert rev["reason"] == "fix dividend cash balance"
    assert rev["source"] == "nav-record"
    assert rev["finality_status"] == "manual"
    assert rev["previous"]["total_value"] == "100000"
    assert rev["result"]["total_value"] == "105000"
    assert rev["revised_at_utc"].endswith("Z")

    # Overwrite write without --expected-plan-sha256 rejected on CLI
    rc_no_hash, env_no_hash = _run_cli([
        "admin", "job", "nav-record",
        "--account", "acct-a",
        "--nav-date", "2026-05-22",
        "--overwrite", "--write", "--confirm",
        "--reason", "manual fix",
        "--execution", "direct",
    ])
    assert rc_no_hash != 0
    assert env_no_hash["error"]["code"] == "NAV_OVERWRITE_PLAN_REQUIRED"


# =====================================================================
# GROUP 2: 04, 05, 06 — Data Quality
# =====================================================================


def test_04_quality_accounts_strict_fallback_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_path = tmp_path / "config.yaml"
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_path))
    monkeypatch.delenv("MINO_QUALITY_ACCOUNTS", raising=False)
    monkeypatch.delenv("PM_QUALITY_ACCOUNTS", raising=False)

    # Truly missing -> fallback to default account with explicit source
    cfg_path.write_text("account: demo-acc\n", encoding="utf-8")
    config.reload_config()
    accts, src = config.resolve_quality_accounts_with_source()
    assert accts == ["demo-acc"]
    assert src.startswith("fallback:account(")

    # Strict deploy check still requires explicit quality.accounts
    doc = config.validate_deploy_config(require_quality=True)
    assert any(i["key"] == "quality.accounts" for i in doc["issues"])

    # Explicit empty list, delimiter-only string, and invalid types all fail
    for bad_yaml in (
        "account: demo\nquality:\n  accounts: []\n",
        "account: demo\nquality:\n  accounts: ' , , '\n",
        "account: demo\nquality:\n  accounts: 123\n",
        "account: demo\nquality:\n  accounts: {a: 1}\n",
        "account: demo\nquality:\n  accounts: ['', '  ']\n",
    ):
        cfg_path.write_text(bad_yaml, encoding="utf-8")
        config.reload_config()
        with pytest.raises(ValueError):
            config.resolve_quality_accounts_with_source()


def test_05_06_quality_refresh_exact_set_and_atomic_preservation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir, _, storage, svc = _setup_sqlite_env(tmp_path, monkeypatch)
    artifact_path = data_dir / "quality" / "status.v1.json"
    artifact_store = QualityArtifactStore(artifact_path)

    # Seed an existing artifact with known timestamp
    prior_payload = {
        "schema_version": "investment.quality_status.v1",
        "observed_at_utc": "2026-08-01T00:00:00Z",
        "runtime": {"status": "healthy", "as_of_utc": "2026-08-01T00:00:00Z", "checks": []},
        "datasets": [],
        "incidents": [],
        "summary": {"runtime_status": "healthy", "dataset_counts": {}, "blocking_consumers": [], "message": "ok"},
    }
    artifact_store.publish(prior_payload)

    # 05: Legacy admin job quality-refresh rejects subset ("acct-a") or mismatch ("acct-a,acct-c")
    for bad_set in ("acct-a", "acct-a,acct-c", " , "):
        rc_bad, env_bad = _run_cli(["admin", "job", "quality-refresh", "--accounts", bad_set])
        assert rc_bad != 0
        assert artifact_store.read()["observed_at_utc"] == "2026-08-01T00:00:00Z"

    # 06: mino quality refresh does not accept --account or --domain
    rc_filter, _ = _run_cli(["quality", "refresh", "--account", "acct-a"], service=svc)
    assert rc_filter == 2

    # 06: Simulated refresh failure preserves previous artifact & timestamp
    def _boom(**_kw):
        raise RuntimeError("simulated build failure")

    monkeypatch.setattr(svc, "refresh_quality_status", _boom)
    rc_fail, _ = _run_cli(["quality", "refresh"], service=svc)
    assert rc_fail != 0
    assert artifact_store.read()["observed_at_utc"] == "2026-08-01T00:00:00Z"

    # Successful mino quality refresh replaces artifact without --confirm
    def _ok_refresh(*, accounts):
        out = {**prior_payload, "observed_at_utc": "2026-08-02T01:00:00Z", "accounts": list(accounts)}
        artifact_store.publish(out)
        return out

    monkeypatch.setattr(svc, "refresh_quality_status", _ok_refresh)
    rc_ok, env_ok = _run_cli(["quality", "refresh"], service=svc)
    assert rc_ok == 0
    assert env_ok["data"]["refreshed"] is True
    assert env_ok["data"]["accounts"] == ["acct-a", "acct-b"]
    assert artifact_store.read()["observed_at_utc"] == "2026-08-02T01:00:00Z"


def test_06_quality_status_check_consistency_empty_group_and_nonexistent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _, _, storage, svc = _setup_sqlite_env(tmp_path, monkeypatch)
    acct_svc = svc.account_group_service(price_fetcher=None)
    acct_svc.create_group(group_id="empty-grp", name="Empty Group")

    # Seed holding on acct-a without NAV so NAV is missing (stale/warning) and DB is healthy
    mh = svc.manual_holding_service()
    mh.create_holding(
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

    # Consistent verdict between status and check when DB is healthy and NAV has warning/unavailable
    rc_st, env_st = _run_cli(["quality", "status", "--account", "acct-a"], service=svc)
    rc_ck, env_ck = _run_cli(["quality", "check", "--account", "acct-a"], service=svc)
    assert rc_st == 0 and rc_ck == 0
    assert env_st["data"]["quality"] == env_ck["data"]["quality"]
    assert env_st["status"] == env_ck["status"]

    # Domain filter scopes checks & summary together
    rc_dom, env_dom = _run_cli(["quality", "status", "--account", "acct-a", "--domain", "nav"], service=svc)
    assert rc_dom == 0
    assert env_dom["data"]["domains"] == ["nav"]
    assert all(c["domain"] == "nav" for c in env_dom["data"]["checks"])
    assert env_dom["data"]["summary"]["check_count"] == 1

    # Legacy --accounts / --domains emit migration warnings
    rc_leg, env_leg = _run_cli(["quality", "status", "--accounts", "acct-a,acct-b", "--domains", "nav"], service=svc)
    assert rc_leg == 0
    warn_codes = {w["code"] for w in env_leg["warnings"]}
    assert "DEPRECATED_FLAG" in warn_codes
    assert len(env_leg["data"]["accounts"]) == 2

    # Empty group returns empty and NEVER expands to all accounts
    rc_emp, env_emp = _run_cli(["quality", "status", "--group", "empty-grp"], service=svc)
    assert rc_emp == 0
    assert env_emp["data"]["quality"] == "empty"
    assert env_emp["data"]["accounts"] == []
    assert env_emp["data"]["checks"] == []

    # Non-existent account fails with ACCOUNT_NOT_FOUND
    rc_nf, env_nf = _run_cli(["quality", "status", "--account", "does-not-exist"], service=svc)
    assert rc_nf != 0
    assert env_nf["error"]["code"] == "ACCOUNT_NOT_FOUND"

    # Legacy --as-of is rejected on both status and check
    for act in ("status", "check"):
        rc_a, env_a = _run_cli(["quality", act, "--account", "acct-a", "--as-of", "2026-05-01"], service=svc)
        assert rc_a == 2
        assert env_a["error"]["code"] == "UNSUPPORTED_OPTION"


# =====================================================================
# GROUP 3: 07, 08 — Instance & Config Inspect
# =====================================================================


def test_07_08_admin_instance_and_config_inspect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir, cfg_path, _, _ = _setup_sqlite_env(
        tmp_path,
        monkeypatch,
        extra_config={
            "initial_value": 0,
            "quality": {"accounts": ["acct-a"], "onboarded": False, "read_token": "super-secret-token-xyz"},
        },
    )

    # 07: admin instance returns offline metadata and never infers service online
    rc_i, env_i = _run_cli(["admin", "instance"])
    assert rc_i == 0
    inst = env_i["data"]
    assert inst["offline"] is True
    assert inst["service_online_inferred"] is False
    assert inst["storage_backend"] == "sqlite"
    assert inst["default_account"] == "acct-a"
    assert str(data_dir / "portfolio.sqlite3") == inst["db_path"]

    # 07: default inspect lists ONLY explicitly configured keys and preserves false & 0
    rc_def, env_def = _run_cli(["admin", "config", "inspect"])
    assert rc_def == 0
    vals = env_def["data"]["values"]
    assert env_def["data"]["scope"] == "explicit"
    assert vals["initial_value"]["value"] == 0
    assert vals["notifications.feishu.enabled"]["value"] is False
    assert vals["quality.onboarded"]["value"] is False
    assert vals["nav.accounts"]["value"] == ["acct-a", "acct-b"]
    # Secret never leaks plaintext or prefix/suffix fragments
    raw_json = json.dumps(env_def)
    assert "super-secret-token-xyz" not in raw_json
    assert "sup...xyz" not in raw_json
    assert vals["quality.read_token"]["value"] == "***"
    assert vals["quality.read_token"]["configured"] is True
    assert vals["quality.read_token"]["verified"] is False
    # Unconfigured key absent from default explicit output, present in --all
    assert "report.publish_root" not in vals
    rc_all, env_all = _run_cli(["admin", "config", "inspect", "--all"])
    assert rc_all == 0
    assert "report.publish_root" in env_all["data"]["values"]
    assert "nav.accounts" in env_all["data"]["values"]

    # 07: --show-secrets is removed
    rc_ss, _ = _run_cli(["admin", "config", "inspect", "--show-secrets"])
    assert rc_ss == 2

    # 08: unknown key errors
    rc_unk, env_unk = _run_cli(["admin", "config", "inspect", "--key", "no.such.key"])
    assert rc_unk == 2
    assert env_unk["error"]["code"] == "UNKNOWN_CONFIG_KEY"

    # 08: local invalid storage.backend preserves other valid keys & marks derived values unknown
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "bogus")
    config.reload_config()
    insp_bad = config.inspect_config(keys=["account", "storage.backend", "storage.sqlite.path"])
    assert insp_bad["success"] is False
    assert insp_bad["values"]["account"]["value"] == "acct-a"
    assert insp_bad["values"]["storage.backend"]["source"] == "error"
    assert insp_bad["values"]["storage.sqlite.path"]["value"] == "unknown"
    assert insp_bad["values"]["storage.sqlite.path"]["status"] == "unknown"

    # 08: corrupt config file fails overall without echoing raw YAML
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")
    cfg_path.write_text("bad_secret: [unterminated-secret-value\n", encoding="utf-8")
    config.reload_config()
    rc_corrupt, env_corrupt = _run_cli(["admin", "config", "inspect"])
    assert rc_corrupt != 0
    assert env_corrupt["error"]["code"] == "INVALID_CONFIG_FILE"
    assert "unterminated-secret-value" not in json.dumps(env_corrupt)


# =====================================================================
# GROUP 4: 11, 12, 13 — Feishu Events Scope, File Auth, Non-overlapping Lock
# =====================================================================


def test_11_12_13_events_scope_file_auth_and_non_overlapping_locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # 11: Strict scope validation (no default, no all, no cash-flow-only)
    assert resolve_event_scope("holdings") == "holdings"
    assert resolve_event_scope("holdings-and-cash-flow") == "holdings-and-cash-flow"
    for bad in (None, "", "all", "cash-flow", "cash_flow", "both"):
        with pytest.raises(ValueError):
            resolve_event_scope(bad)

    # 12: Holdings-only subscribe blocked when cash_flow shares same Base file_token
    from src.app.cash_flow_event_service import CashFlowEventTarget
    from src.app.holdings_event_service import HoldingsEventTarget

    shared_h = HoldingsEventTarget("cli_app", "base_shared", "tbl_holdings")
    shared_cf = CashFlowEventTarget("cli_app", "base_shared", "tbl_cash_flow")
    monkeypatch.setattr(CashFlowEventTarget, "from_config", classmethod(lambda cls: shared_cf))
    conflict = check_holdings_file_subscription_scope(shared_h)
    assert conflict is not None
    assert conflict["shared_file_token"] == "base_shared"

    # Separate Base file_token has no conflict
    separate_cf = CashFlowEventTarget("cli_app", "base_other", "tbl_cash_flow")
    monkeypatch.setattr(CashFlowEventTarget, "from_config", classmethod(lambda cls: separate_cf))
    assert check_holdings_file_subscription_scope(shared_h) is None

    # 13: Overlapping listeners cannot stack (holdings lock blocks combined listener)
    with acquire_listener_locks((shared_h,), data_dir=tmp_path):
        with pytest.raises(RuntimeError, match="LISTENER_ALREADY_RUNNING"):
            with acquire_listener_locks((shared_h, shared_cf), data_dir=tmp_path):
                pass
    # After release, acquiring succeeds again
    with acquire_listener_locks((shared_h, shared_cf), data_dir=tmp_path) as keys:
        assert len(keys) == 2


# =====================================================================
# GROUP 5: 15-20 — Cash-Flow Effects
# =====================================================================


def test_15_16_17_18_19_20_cash_flow_effects_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir, _, storage, svc = _setup_sqlite_env(tmp_path, monkeypatch)

    # Seed manual cash holdings for acct-a and acct-b
    mh = svc.manual_holding_service()
    for acct, qty in (("acct-a", "50000"), ("acct-b", "20000")):
        mh.create_holding(
            account_id=acct,
            broker="盈透",
            asset_id="CNY-CASH",
            asset_name="现金",
            asset_type="cash",
            asset_class="现金",
            currency="CNY",
            quantity=Decimal(qty),
            dry_run=False,
            confirm=True,
        )

    # Create a cash flow on acct-a (+10000 CNY)
    cf_svc = svc.cash_flow_api_service()
    created = cf_svc.create_cash_flow(
        account="acct-a",
        broker="盈透",
        flow_date="2026-05-10",
        amount=Decimal("10000"),
        currency="CNY",
        client_request_id="op-cf-1",
        dry_run=False,
        confirm=True,
    )
    eff_id = created["effect"]["effect_id"]

    # 17: Empty --action "" is explicitly rejected on business entry
    rc_empty_act, _ = _run_cli(
        ["cash-flow", "effect", "preview", "--account", "acct-a", "--effect-id", eff_id, "--action", ""],
        service=svc,
    )
    assert rc_empty_act == 2

    # 19: already_reflected shows actual_delta == "0" while preserving legacy delta == "10000"
    rc_ref, env_ref = _run_cli(
        ["cash-flow", "effect", "preview", "--account", "acct-a", "--effect-id", eff_id, "--action", "already_reflected"],
        service=svc,
    )
    assert rc_ref == 0
    assert env_ref["data"]["actual_delta"] == "0"
    assert env_ref["data"]["delta"] == "10000"
    assert env_ref["data"]["delta_meaning"] == "legacy_source_cash_flow_amount"
    assert env_ref["data"]["target_changes"][0]["actual_delta"] == "0"

    # 19: apply_delta shows actual_delta == "10000"
    rc_app, env_app = _run_cli(
        ["cash-flow", "effect", "preview", "--account", "acct-a", "--effect-id", eff_id, "--action", "apply_delta"],
        service=svc,
    )
    assert rc_app == 0
    assert env_app["data"]["actual_delta"] == "10000"
    preview_hash = env_app["data"]["preview_hash"]

    # 16: Wrong account rejected on both business and admin entries
    rc_wrong, _ = _run_cli(
        ["cash-flow", "effect", "show", "--account", "acct-b", "--effect-id", eff_id],
        service=svc,
    )
    assert rc_wrong != 0

    rc_adm_unver, env_adm_unver = _run_cli(["admin", "audit", "cash-flow", "effects", "show", "--effect-id", eff_id])
    assert rc_adm_unver == 0
    assert env_adm_unver["data"]["account_verified"] is False

    rc_adm_ver, env_adm_ver = _run_cli(
        ["admin", "audit", "cash-flow", "effects", "show", "--account", "acct-a", "--effect-id", eff_id]
    )
    assert rc_adm_ver == 0
    assert env_adm_ver["data"]["account_verified"] is True

    # 20: Enqueue an unrelated receipt for acct-b; single-effect confirm on acct-a must NOT dispatch it!
    eff_store = CashFlowEffectStore(data_dir / "cash_flow_effects.sqlite3")
    eff_store.enqueue_receipt(
        receipt_key="other-account-receipt",
        receipt_type="effect_discovered",
        effect_id=None,
        scan_run_id="scan-other",
        payload={"account": "acct-b", "message": "unrelated"},
    )
    assert len(eff_store.list_pending_receipts()) >= 1

    # C2: Cross-entry confirmation (business preview hash used on admin confirm) MUST be rejected!
    rc_cross, _ = _run_cli([
        "admin", "audit", "cash-flow", "effects", "confirm",
        "--account", "acct-a",
        "--effect-id", eff_id,
        "--external-action", "apply_delta",
        "--preview-hash", preview_hash,
        "--confirm",
    ])
    assert rc_cross != 0

    # Same-entry admin preview -> admin confirm succeeds and MUST NOT dispatch pending receipts!
    rc_adm_prev, env_adm_prev = _run_cli([
        "admin", "audit", "cash-flow", "effects", "preview",
        "--account", "acct-a",
        "--effect-id", eff_id,
        "--external-action", "apply_delta",
    ])
    assert rc_adm_prev == 0
    admin_preview_hash = env_adm_prev["data"]["preview_hash"]
    assert admin_preview_hash != preview_hash

    rc_conf, env_conf = _run_cli([
        "admin", "audit", "cash-flow", "effects", "confirm",
        "--account", "acct-a",
        "--effect-id", eff_id,
        "--external-action", "apply_delta",
        "--preview-hash", admin_preview_hash,
        "--confirm",
    ])
    assert rc_conf == 0
    assert env_conf["data"]["receipts"]["dispatched"] is False
    assert env_conf["data"]["receipts"]["pending_count"] >= 1
    assert any(r["receipt_key"] == "other-account-receipt" for r in eff_store.list_pending_receipts())

    # 15: Admin effects list supports mutually exclusive --account vs --all
    rc_list_all, env_list_all = _run_cli(["admin", "audit", "cash-flow", "effects", "list", "--all"])
    assert rc_list_all == 0
    assert env_list_all["data"]["scope"] == "all"
    rc_list_both, _ = _run_cli(["admin", "audit", "cash-flow", "effects", "list", "--account", "acct-a", "--all"])
    assert rc_list_both == 2


# =====================================================================
# GROUP 6: 21, 22, 25 — Broker Sync (submit, optional broker, empty stock)
# =====================================================================


def test_21_22_25_sync_submit_optional_broker_and_empty_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir, cfg_path, storage, svc = _setup_sqlite_env(
        tmp_path,
        monkeypatch,
        extra_config={
            "futu": {
                "profiles": {
                    "acct-a": {
                        "host": "127.0.0.1",
                        "port": 11111,
                        "acc_id": 100001,
                        "trd_env": "REAL",
                        "trd_market": "US",
                    }
                }
            }
        },
    )

    # 21 & 22: sync submit works WITHOUT --broker when unique valid Futu profile exists
    rc_prev, env_prev = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--request-id", "req-22-1"],
        service=svc,
    )
    assert rc_prev == 0
    assert env_prev["data"]["broker"] == CANONICAL_FUTU_BROKER
    assert env_prev["data"]["broker_inferred"] is True
    assert env_prev["data"]["status"] == "preview"

    rc_sub, env_sub = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--request-id", "req-22-1", "--apply", "--confirm"],
        service=svc,
    )
    assert rc_sub == 0
    assert env_sub["data"]["status"] == "accepted"

    # sync status reads queued admission
    rc_st, env_st = _run_cli(
        ["sync", "status", "--account", "acct-a", "--request-id", "req-22-1"],
        service=svc,
    )
    assert rc_st == 0
    assert env_st["data"]["status"] == "queued"

    # 22: Duplicate acc_id across two accounts -> FUTU_PROFILE_CONFLICT blocks omitting --broker
    cfg_data = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg_data["futu"]["profiles"]["acct-b"] = dict(cfg_data["futu"]["profiles"]["acct-a"])
    cfg_path.write_text(yaml.safe_dump(cfg_data), encoding="utf-8")
    config.reload_config()
    rc_conf, env_conf = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--request-id", "req-22-2"],
        service=svc,
    )
    assert rc_conf != 0
    assert env_conf["error"]["code"] == "FUTU_PROFILE_CONFLICT"

    # 25: Async forbids --allow-empty-stock-snapshot
    rc_emp, env_emp = _run_cli(
        ["sync", "submit", "--account", "acct-a", "--request-id", "req-22-3", "--allow-empty-stock-snapshot"],
        service=svc,
    )
    assert rc_emp != 0
    assert env_emp["error"]["code"] == "EMPTY_SNAPSHOT_OVERWRITE_FORBIDDEN"

    # 25: Options-only snapshot does NOT allow zeroing existing stock holdings
    fake_storage = SimpleNamespace(
        get_holdings_fresh=lambda account, include_empty=True: [
            Holding(
                record_id="h1",
                account="acct-a",
                broker=CANONICAL_FUTU_BROKER,
                asset_id="AAPL",
                asset_name="Apple",
                asset_type=AssetType.US_STOCK,
                asset_class=AssetClass.US_ASSET,
                currency="USD",
                quantity=10,
                avg_cost=150,
            )
        ]
    )
    sync_svc = FutuBalanceSyncService(fake_storage)
    option_only = [
        FutuPositionSnapshot(
            asset_id="US.AAPL260619C200000",
            raw_code="US.AAPL260619C200000",
            asset_name="AAPL Call",
            security_type="DRVT",
            quantity=1,
            average_cost=5.0,
            currency="USD",
            market="US",
            position_side="LONG",
            contract_multiplier=100,
            currency_explicit=True,
        )
    ]
    with pytest.raises(ValueError, match="empty eligible Futu stock snapshot"):
        sync_svc._build_position_diff(
            option_only,
            account="acct-a",
            broker=CANONICAL_FUTU_BROKER,
            allow_empty_stock_snapshot=False,
        )

    # 25: No existing stock positions -> empty snapshot succeeds cleanly
    empty_storage = SimpleNamespace(get_holdings_fresh=lambda account, include_empty=True: [])
    items, replacements = FutuBalanceSyncService(empty_storage)._build_position_diff(
        [],
        account="acct-a",
        broker=CANONICAL_FUTU_BROKER,
        allow_empty_stock_snapshot=False,
    )
    assert items == [] and replacements == []


# =====================================================================
# GROUP 7: 26, 28 — MMF Snapshot Binding & Independent Publish
# =====================================================================


def test_26_28_mmf_snapshot_binding_and_independent_publish(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from src.app import mmf_transit_service as mmf_mod
    from src.app.futu_mmf_shared import read_mmf_shared

    shared = tmp_path / "shared"
    monkeypatch.setenv("FUTU_MMF_FUNDING_DIR", str(shared))
    provider = SimpleNamespace(account_fingerprint="fp-demo", trd_env="REAL")
    receipt = {
        "account": "demo",
        "success": True,
        "source_snapshot_id": "snap-100",
        "source_metadata": {"account_fingerprint": "fp-demo", "trd_env": "REAL"},
        "cash_write": {
            "snapshot_id": "snap-100",
            "status": "verified",
            "fund_assets": 500,
            "balances": {"CNY": 1000, "HKD": 0, "USD": 0},
            "observed_at_utc": "2026-11-20T03:00:00Z",
        },
    }
    monkeypatch.setattr(mmf_mod.FutuOpenApiBalanceProvider, "from_account", lambda account: provider)
    monkeypatch.setattr(mmf_mod.FutuSyncEvidenceStore, "latest", lambda self, account: receipt)
    monkeypatch.setattr(OperationStateStore, "resolve_db_path_read_only", staticmethod(lambda *a, **kw: tmp_path / "op.sqlite3"))
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)

    # 26: Preview may omit snapshot_id and resolves latest verified snapshot
    prev = record_app_receipt(
        "demo",
        snapshot_id=None,
        receipt_id="r-100",
        direction="subscription",
        currency="HKD",
        amount="1000",
        source_debit="1000",
        target_credit="0",
        request_date="2026-11-20",
        confirm=False,
    )
    assert prev["recorded"] is False
    assert prev["balance_snapshot_id"] == "snap-100"
    assert prev["in_transit"] == "1000"

    # 26: Confirm WITHOUT snapshot_id is rejected
    with pytest.raises(ValueError, match="--snapshot-id is required"):
        record_app_receipt(
            "demo",
            snapshot_id=None,
            receipt_id="r-100",
            direction="subscription",
            currency="HKD",
            amount="1000",
            source_debit="1000",
            target_credit="0",
            request_date="2026-11-20",
            confirm=True,
        )

    # 26: Latest receipt invalid stops immediately (never falls back)
    receipt["cash_write"]["status"] = "failed"
    with pytest.raises(ValueError, match="verified Futu balance receipt"):
        record_app_receipt(
            "demo",
            snapshot_id=None,
            receipt_id="r-100",
            direction="subscription",
            currency="HKD",
            amount="1000",
            source_debit="1000",
            target_credit="0",
            request_date="2026-11-20",
            confirm=False,
        )
    receipt["cash_write"]["status"] = "verified"

    # 28: Publish preview shows path & live evidence without writing; confirm writes & verifies readback
    pub_prev = publish_mmf_funding("demo", confirm=False)
    assert pub_prev["published"] is False
    assert pub_prev["preview_binds_publish"] is False
    assert not (shared / "demo.json").exists()

    pub_done = publish_mmf_funding("demo", confirm=True)
    assert pub_done["published"] is True
    assert pub_done["readback_verified"] is True
    assert pub_done["preview_binds_publish"] is False
    assert read_mmf_shared("demo")["status"] == "none"

    # 28: Confirming a new receipt invalidates old published file and does NOT auto-publish
    rec_done = record_app_receipt(
        "demo",
        snapshot_id="snap-100",
        receipt_id="r-100",
        direction="subscription",
        currency="HKD",
        amount="1000",
        source_debit="1000",
        target_credit="0",
        request_date="2026-11-20",
        confirm=True,
    )
    assert rec_done["recorded"] is True
    assert read_mmf_shared("demo")["status"] == "unverified"
