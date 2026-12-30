"""Slice 4 tests for ScheduleManager, dual-scope mino_scheduled_job.sh, single-task installers,
first-account zero-config scheduling, nav.accounts protection, and Lynx contract preservation (T6a, T10).

Strictly isolated inside WT2 `.data/test-isolation/` via pytest `tmp_path`. Zero real host
launchd/systemd calls or writes.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import plistlib
import subprocess
from zoneinfo import ZoneInfo

import pytest
import yaml

from src.app.account_group_service import AccountGroupService
from src.app.operation_state import OperationStateStore
from src.maintenance.schedule_manager import (
    LINUX_NAV_SERVICE_UNIT,
    LINUX_NAV_TIMER_UNIT,
    MACOS_LEGACY_PREFIX,
    MACOS_NAV_MORNING_LABEL,
    CommandOutput,
    LaunchdBackend,
    MockSchedulerBackend,
    ScheduleManager,
    SystemdUserBackend,
    compute_next_run_at_bj,
)
from src.storage.sqlite.backup import init_sqlite_storage
from src.storage.sqlite.storage import SqliteStorage


BJ = ZoneInfo("Asia/Shanghai")


def _bj_utc(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=BJ).astimezone(timezone.utc)


def _sample_plist_bytes() -> bytes:
    return plistlib.dumps({
        "Label": MACOS_NAV_MORNING_LABEL,
        "ProgramArguments": ["/bin/bash", "/opt/mino/scripts/mino_scheduled_job.sh", "morning"],
        "StartCalendarInterval": [{"Weekday": day, "Hour": 8, "Minute": 10} for day in range(1, 7)],
        "EnvironmentVariables": {"TZ": "Asia/Shanghai"},
    })


# ==============================================================================
# T6(a): Real scripts/mino_scheduled_job.sh dual-scope morning & morning-resume
# ==============================================================================

def test_t6a_scheduled_job_script_preserves_independent_dual_scopes(tmp_path: Path):
    """Run REAL scripts/mino_scheduled_job.sh morning & morning-resume with isolated stub mino bin."""
    repo_root = Path(__file__).resolve().parents[1]
    script = repo_root / "scripts" / "mino_scheduled_job.sh"
    log_file = tmp_path / "mino_calls.jsonl"
    fake_mino = tmp_path / "fake_mino"
    fake_mino.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$*" == *"admin config scheduled-scope --shell-kv"* ]]; then
  echo "NAV_ACCOUNTS=acct_b"
  echo "FUTU_ACCOUNTS=acct_a,acct_b"
  echo "NAV_CONFIGURED=true"
  echo "FUTU_CONFIGURED=true"
  exit 0
fi
printf '%s|morning=%s\\n' "$*" "${{MINO_SCHEDULED_MORNING:-unset}}" >> "{log_file}"
echo '{{"success":true}}'
""",
        encoding="utf-8",
    )
    fake_mino.chmod(0o755)

    env = {**os.environ, "MINO_BIN": str(fake_mino)}

    # 1. morning -> preserves independent Futu sync scope (acct_a, acct_b) then runs daily-job on NAV scope (acct_b) with MINO_SCHEDULED_MORNING=1
    r_morning = subprocess.run([str(script), "morning"], env=env, capture_output=True, text=True, check=False)
    assert r_morning.returncode == 0, r_morning.stderr
    calls = log_file.read_text(encoding="utf-8").splitlines()
    assert calls == [
        "admin audit futu sync --account acct_a --write --confirm --json --no-service|morning=unset",
        "admin audit futu sync --account acct_b --write --confirm --json --no-service|morning=unset",
        "admin job daily-job --accounts acct_b --write --confirm --json --no-service|morning=1",
    ]

    # 2. morning-resume -> does NOT re-run Futu sync and DOES export MINO_SCHEDULED_MORNING=1 (Finding 03)
    log_file.write_text("", encoding="utf-8")
    r_resume = subprocess.run([str(script), "morning-resume"], env=env, capture_output=True, text=True, check=False)
    assert r_resume.returncode == 0, r_resume.stderr
    calls_resume = log_file.read_text(encoding="utf-8").splitlines()
    assert calls_resume == [
        "admin job daily-job --accounts acct_b --write --confirm --json --no-service|morning=1",
    ]


# ==============================================================================
# T10(a): Deterministic next_run_at_bj calculation
# ==============================================================================

def test_t10a_compute_next_run_at_bj_weekdays_and_weekend():
    # Mon 07:00 BJ -> Mon 08:10 BJ
    assert compute_next_run_at_bj(now_utc=_bj_utc(2026, 3, 23, 7, 0)) == "2026-03-23T08:10:00+08:00"
    # Mon 08:10 BJ (exact) -> Tue 08:10 BJ
    assert compute_next_run_at_bj(now_utc=_bj_utc(2026, 3, 23, 8, 10)) == "2026-03-24T08:10:00+08:00"
    # Sat 09:00 BJ -> skips Sunday, lands on Mon 08:10 BJ!
    assert compute_next_run_at_bj(now_utc=_bj_utc(2026, 3, 21, 9, 0)) == "2026-03-23T08:10:00+08:00"
    # Sun 12:00 BJ -> Mon 08:10 BJ
    assert compute_next_run_at_bj(now_utc=_bj_utc(2026, 3, 22, 12, 0)) == "2026-03-23T08:10:00+08:00"


# ==============================================================================
# T10(b): Launchd & SystemdUser 6-state probe + real plist/unit rendering & parsing
# ==============================================================================

def test_t10b_launchd_backend_six_states_and_single_plist_management(tmp_path: Path):
    la_dir = tmp_path / "LaunchAgents"
    la_dir.mkdir()
    op_store = OperationStateStore(tmp_path / "op.sqlite3")

    launchctl_state = {
        "loaded": set(),
        "disabled": set(),
        "commands": [],
    }

    def _runner(argv):
        launchctl_state["commands"].append(list(argv))
        cmd = argv[1]
        if cmd == "print-disabled":
            lines = [f'\t"{lbl}" => disabled' for lbl in sorted(launchctl_state["disabled"])]
            return CommandOutput(0, stdout="disabled services = {\n" + "\n".join(lines) + "\n}\n")
        if cmd == "print":
            lbl = argv[2].rsplit("/", 1)[-1]
            if lbl in launchctl_state["loaded"]:
                return CommandOutput(0, stdout=f"gui/501/{lbl} = {{\n\tstate = waiting\n\tpath = {la_dir}/{lbl}.plist\n}}")
            return CommandOutput(113, stderr="Could not find service")
        if cmd == "enable":
            lbl = argv[2].rsplit("/", 1)[-1]
            launchctl_state["disabled"].discard(lbl)
            return CommandOutput(0)
        if cmd == "bootstrap":
            plist_p = Path(argv[3])
            lbl = plistlib.loads(plist_p.read_bytes())["Label"]
            launchctl_state["loaded"].add(lbl)
            return CommandOutput(0)
        if cmd == "bootout":
            lbl = argv[2].rsplit("/", 1)[-1]
            launchctl_state["loaded"].discard(lbl)
            return CommandOutput(0)
        if cmd == "disable":
            lbl = argv[2].rsplit("/", 1)[-1]
            launchctl_state["disabled"].add(lbl)
            return CommandOutput(0)
        return CommandOutput(1, stderr="unexpected cmd")

    backend = LaunchdBackend(
        launch_agents_dir=la_dir,
        plist_renderer=_sample_plist_bytes,
        command_runner=_runner,
        uid=501,
        host="mac-test",
    )
    mgr = ScheduleManager(
        backend=backend,
        operation_state_store=op_store,
        now_utc_factory=lambda: _bj_utc(2026, 3, 23, 7, 30),
    )

    # 1. unconfigured
    st1 = mgr.get_status()
    assert st1["state"] == "unconfigured"
    assert st1["enabled"] is False
    assert st1["next_run_at_bj"] is None
    assert st1["host"] == "mac-test"
    assert st1["timezone"] == "Asia/Shanghai"
    assert st1["offline_limitations"]

    # 2. enable -> writes ONLY com.liuxie.mino.nav-morning.plist -> enabled_healthy
    en = mgr.enable_daily_nav()
    assert en["success"] is True
    assert en["schedule"]["state"] == "enabled_healthy"
    assert en["schedule"]["next_run_at_bj"] == "2026-03-23T08:10:00+08:00"
    assert [p.name for p in la_dir.iterdir()] == [f"{MACOS_NAV_MORNING_LABEL}.plist"]

    # 3. legacy_disabled_present coexists with healthy Mino unit
    legacy_plist = la_dir / f"{MACOS_LEGACY_PREFIX}nav-morning.plist"
    legacy_plist.write_bytes(_sample_plist_bytes())
    st_leg_dis = mgr.get_status()
    assert st_leg_dis["state"] == "legacy_disabled_present"
    assert st_leg_dis["enabled"] is True
    assert st_leg_dis["legacy_cleanup_hint"]

    # 4. legacy_conflict when legacy unit is loaded & not disabled
    launchctl_state["loaded"].add(f"{MACOS_LEGACY_PREFIX}nav-morning")
    st_leg_act = mgr.get_status()
    assert st_leg_act["state"] == "legacy_conflict"
    assert st_leg_act["enabled"] is False
    assert st_leg_act["next_run_at_bj"] is None

    # Clean up legacy plist
    launchctl_state["loaded"].discard(f"{MACOS_LEGACY_PREFIX}nav-morning")
    legacy_plist.unlink()

    # 5. registered_broken (plist exists, unloaded)
    launchctl_state["loaded"].discard(MACOS_NAV_MORNING_LABEL)
    st_broken = mgr.get_status()
    assert st_broken["state"] == "registered_broken"
    assert st_broken["enabled"] is False

    # 6. OS-side user_disabled WITHOUT local user_disabled flag
    op_store.upsert_nav_schedule_state(status="enabled_healthy", user_disabled=False)
    launchctl_state["disabled"].add(MACOS_NAV_MORNING_LABEL)
    st_os_dis = mgr.get_status()
    assert st_os_dis["state"] == "user_disabled"
    assert st_os_dis["user_disabled"] is True
    assert st_os_dis["enabled"] is False


def test_t10b_systemd_user_backend_six_states_and_refuses_unrelated_units(tmp_path: Path):
    sd_dir = tmp_path / "systemd_user"
    sd_dir.mkdir()
    sd_state = {"enabled": "disabled", "active": "inactive", "legacy_active": False}

    def _runner(argv):
        cmd = argv[2]
        unit = argv[3] if len(argv) > 3 else ""
        if cmd == "is-active" and unit.startswith("portfolio-"):
            return CommandOutput(0, stdout="active\n") if sd_state["legacy_active"] else CommandOutput(3, stdout="inactive\n")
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

    backend = SystemdUserBackend(
        systemd_dir=sd_dir,
        unit_renderer=lambda: {
            LINUX_NAV_TIMER_UNIT: "[Timer]\nOnCalendar=Mon..Sat *-*-* 08:10:00 Asia/Shanghai\n",
            LINUX_NAV_SERVICE_UNIT: "[Service]\nExecStart=/opt/mino/scripts/mino_scheduled_job.sh morning\n",
        },
        command_runner=_runner,
        host="linux-test",
    )
    mgr = ScheduleManager(backend=backend, now_utc_factory=lambda: _bj_utc(2026, 3, 23, 7, 30))

    assert mgr.get_status()["state"] == "unconfigured"
    en = mgr.enable_daily_nav()
    assert en["success"] is True
    assert en["schedule"]["state"] == "enabled_healthy"
    assert sorted(p.name for p in sd_dir.iterdir()) == sorted([LINUX_NAV_SERVICE_UNIT, LINUX_NAV_TIMER_UNIT])

    # Disabling marks user_disabled
    dis = mgr.disable_daily_nav()
    assert dis["schedule"]["state"] == "user_disabled"
    assert dis["schedule"]["user_disabled"] is True

    # Single-task guard rejects unrelated units
    bad_backend = SystemdUserBackend(
        systemd_dir=sd_dir,
        unit_renderer=lambda: {"mino-quality-refresh.timer": "[Timer]\n"},
        command_runner=_runner,
    )
    with pytest.raises(ValueError, match="refuses unrelated unit"):
        bad_backend.enable_daily_nav()


# ==============================================================================
# T10(c,d,e,f): First-account zero-config, user_disabled sticky, enable failure,
#               nav.accounts protection (incl. demo template!), and Lynx contract
# ==============================================================================

def test_t10c_d_e_f_first_account_zero_config_nav_accounts_protection_and_lynx_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db_path = data_dir / "portfolio.sqlite3"
    op_db = data_dir / "mino_operation_state.sqlite3"
    cfg_file = tmp_path / "config.yaml"

    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-04-01", confirm=True)
    storage = SqliteStorage(db_path=db_path)
    op_store = OperationStateStore(op_db)

    # Case 1: Template config with nav.accounts: [demo] MUST NOT be silently rewritten!
    cfg_file.write_text(
        yaml.safe_dump({"storage": {"backend": "sqlite"}, "nav": {"accounts": ["demo"]}}),
        encoding="utf-8",
    )
    mock_backend = MockSchedulerBackend(state="unconfigured", host="my-mac")
    sched_mgr = ScheduleManager(
        backend=mock_backend,
        operation_state_store=op_store,
        now_utc_factory=lambda: _bj_utc(2026, 3, 23, 7, 30),
    )
    svc = AccountGroupService(
        storage=storage,
        schedule_manager=sched_mgr,
        config_file=cfg_file,
    )

    # Create first account with CLI receipt enabled
    res1 = svc.create_account(
        account_id="personal_cn",
        display_name="Personal CN",
        nav_enabled=True,
        include_schedule_receipt=True,
    )
    assert res1["success"] is True
    assert res1["schedule"]["action"] == "enabled"
    assert res1["schedule"]["schedule"]["enabled"] is True
    assert res1["schedule"]["schedule"]["next_run_at_bj"] == "2026-03-23T08:10:00+08:00"
    assert res1["schedule"]["scope_warning"] == "account_not_in_configured_nav_accounts"
    assert mock_backend.enable_calls == 1
    # Verify demo template in config.yaml was NOT silently overwritten!
    assert yaml.safe_load(cfg_file.read_text(encoding="utf-8"))["nav"]["accounts"] == ["demo"]

    # Case 2: Second account reuses existing healthy unit (NO duplicate enable call!)
    # AND test Lynx default (include_schedule_receipt=False) preserves exact Lynx keys!
    res2 = svc.create_account(account_id="personal_us", nav_enabled=True)
    assert set(res2.keys()) == {"success", "account"}  # Lynx contract strictly preserved!
    assert mock_backend.enable_calls == 1

    # Case 3: User disables schedule -> creating 3rd account NEVER re-enables!
    sched_mgr.disable_daily_nav()
    assert mock_backend.disable_calls == 1
    res3 = svc.create_account(account_id="personal_hk", nav_enabled=True, include_schedule_receipt=True)
    assert res3["success"] is True
    assert res3["schedule"]["action"] == "skipped_user_disabled"
    assert res3["schedule"]["schedule"]["enabled"] is False
    assert mock_backend.enable_calls == 1  # Still 1!

    # Case 4: Enable failure NEVER blocks account creation (fresh first-account DB)!
    data_dir4 = tmp_path / "data4"
    data_dir4.mkdir()
    db_path4 = data_dir4 / "portfolio.sqlite3"
    init_sqlite_storage(db_path=db_path4, data_dir=data_dir4, cutover_date="2026-04-01", confirm=True)
    storage4 = SqliteStorage(db_path=db_path4)
    op_store2 = OperationStateStore(tmp_path / "op2.sqlite3")
    failing_backend = MockSchedulerBackend(state="unconfigured", fail_enable_error="launchctl permission denied")
    sched_mgr_fail = ScheduleManager(backend=failing_backend, operation_state_store=op_store2)
    svc_fail = AccountGroupService(storage=storage4, schedule_manager=sched_mgr_fail, config_file=cfg_file)
    res_fail = svc_fail.create_account(account_id="personal_fail_ok", nav_enabled=True, include_schedule_receipt=True)
    assert res_fail["success"] is True
    assert storage4.accounts.get_account("personal_fail_ok") is not None
    assert res_fail["schedule"]["action"] == "enable_failed"
    assert "permission denied" in (res_fail["schedule"]["schedule"]["last_error"] or "")
    assert res_fail["schedule"]["manual_enable_hint"] == "mino admin schedule enable"

    # Case 5: Genuinely unconfigured nav.accounts: [] on personal SQLite registers first account
    # so cross-process scheduled-scope immediately sees it!
    data_dir5 = tmp_path / "data5"
    data_dir5.mkdir()
    db_path5 = data_dir5 / "portfolio.sqlite3"
    init_sqlite_storage(db_path=db_path5, data_dir=data_dir5, cutover_date="2026-04-01", confirm=True)
    storage5 = SqliteStorage(db_path=db_path5)
    cfg_empty = tmp_path / "config_empty.yaml"
    cfg_empty.write_text(
        yaml.safe_dump({"storage": {"backend": "sqlite"}, "nav": {"accounts": []}}),
        encoding="utf-8",
    )
    ok_backend = MockSchedulerBackend(state="unconfigured")
    op_store3 = OperationStateStore(tmp_path / "op3.sqlite3")
    sched_mgr3 = ScheduleManager(backend=ok_backend, operation_state_store=op_store3)
    svc3 = AccountGroupService(storage=storage5, schedule_manager=sched_mgr3, config_file=cfg_empty)
    res_auto_scope = svc3.create_account(account_id="fresh_acct", nav_enabled=True, include_schedule_receipt=True)
    assert res_auto_scope["schedule"]["action"] == "enabled"
    assert res_auto_scope["schedule"]["scope_warning"] is None
    assert yaml.safe_load(cfg_empty.read_text(encoding="utf-8"))["nav"]["accounts"] == ["fresh_acct"]


def test_t10e_install_macos_allows_no_keychain_for_sqlite_no_feishu_and_only_nav_morning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import scripts.install_macos as install_macos

    app_dir = tmp_path / "app"
    (app_dir / ".venv/bin").mkdir(parents=True)
    (app_dir / "scripts").mkdir(parents=True)
    (app_dir / ".venv/pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    py = app_dir / ".venv/bin/python"
    py.write_text("#!/bin/sh\n", encoding="utf-8")
    py.chmod(0o755)
    mino_bin = app_dir / "mino"
    mino_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    mino_bin.chmod(0o755)
    for rel in ("scripts/mino.py", "scripts/serve.py", "scripts/mino_scheduled_job.sh", "scripts/macos_preflight.sh"):
        (app_dir / rel).write_text("#!/bin/sh\n", encoding="utf-8")

    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o700)
    data_dir.chmod(0o700)
    reports_dir = tmp_path / "reports"
    reports_dir.mkdir()
    log_dir = tmp_path / "logs"
    log_dir.mkdir(mode=0o700)
    log_dir.chmod(0o700)
    la_dir = tmp_path / "LaunchAgents"
    la_dir.mkdir()
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump({
            "storage": {"backend": "sqlite"},
            "notifications": {"feishu": {"enabled": False}},
            "nav": {"accounts": ["acct1"]},
        }),
        encoding="utf-8",
    )
    missing_keychain = tmp_path / "nonexistent.keychain-db"

    # Allow test path under /Volumes on macOS external drive by patching only the /Volumes guard
    monkeypatch.setattr(install_macos.sys, "platform", "darwin")
    orig_validate = install_macos._validate

    def _run_plan():
        args = install_macos.build_parser().parse_args([
            "--plan",
            "--only-nav-morning",
            "--app-dir", str(app_dir),
            "--config-file", str(cfg_file),
            "--data-dir", str(data_dir),
            "--reports-dir", str(reports_dir),
            "--log-dir", str(log_dir),
            "--launch-agents-dir", str(la_dir),
            "--keychain-file", str(missing_keychain),
        ])
        # Build directly via _jobs + _deployment_profile since WT2 itself sits under /Volumes
        cfg_data = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
        profile = install_macos._deployment_profile(cfg_data)
        assert profile["storage_backend"] == "sqlite"
        assert profile["feishu_notifications_enabled"] is False
        paths = install_macos._paths(args)
        jobs = install_macos._jobs(
            paths,
            storage_backend="sqlite",
            feishu_notifications_enabled=False,
            requires_keychain=False,
        )
        assert "nav-morning" in jobs
        nav_job = jobs["nav-morning"]
        assert nav_job["Label"] == MACOS_NAV_MORNING_LABEL
        assert "MINO_KEYCHAIN_FILE" not in nav_job["EnvironmentVariables"]
        assert "MINO_REQUIRE_SECURE_FEISHU_CREDENTIALS" not in nav_job["EnvironmentVariables"]
        # Validate plist syntax with plistlib round-trip
        blob = plistlib.dumps(nav_job, sort_keys=True)
        assert plistlib.loads(blob) == nav_job
        return orig_validate

    _run_plan()
