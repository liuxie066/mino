"""Batch 3B Mino cutover guard regressions:
- Conflicting canonical MINO_* vs legacy PM_*/PORTFOLIO_* env vars fail closed
- Legacy env warnings surface in config inspect/doctor
- Linux installer blocks on active/present legacy portfolio-* units (LEGACY_SERVICE_ACTIVE)
- Release upgrade rejects .pm-prepared-release.json and active legacy portfolio-* units
- Release package builds mino-X.Y.Z.tar.gz with mino entrypoints and zero legacy pm entrypoints
"""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import tarfile
from contextlib import redirect_stdout

import pytest

from scripts import build_release_package, install_linux, mino
from src import config
from src.config import ConfigEnvConflictError
from src.configuration.feishu_credentials import (
    FeishuCredentialConfigError,
    keychain_backend_enabled,
    secure_feishu_credentials_required,
)
from src.maintenance import release_upgrade, service_units as units
from src.web.config import load_web_settings


def test_conflicting_mino_and_legacy_env_vars_fail_closed(tmp_path, monkeypatch):
    """Conflicting MINO_* vs PM_*/PORTFOLIO_* env vars fail closed across config, creds, web, and CLI."""
    cfg_a = tmp_path / "a.yaml"
    cfg_b = tmp_path / "b.yaml"
    cfg_a.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")
    cfg_b.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")

    # 1. Config file conflict
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_a))
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg_b))
    with pytest.raises(ConfigEnvConflictError) as exc_cfg:
        config.get_config_file()
    assert exc_cfg.value.code == "CONFLICTING_ENV_CONFIGURATION"

    # CLI maps ConfigEnvConflictError to structured JSON error with exit code 2
    out = io.StringIO()
    with redirect_stdout(out):
        rc = mino.main(["admin", "config", "doctor", "--json"])
    assert rc == 2
    payload = json.loads(out.getvalue())
    assert payload["success"] is False
    assert payload["error"]["code"] == "CONFLICTING_ENV_CONFIGURATION"

    # Equal canonical & legacy values do NOT conflict (graceful transitional compat)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg_a))
    assert config.get_config_file() == cfg_a

    # 2. Data dir / ENV_MAP key conflict
    monkeypatch.delenv("PORTFOLIO_CONFIG_FILE", raising=False)
    monkeypatch.setenv("MINO_DATA_DIR", str(tmp_path / "d1"))
    monkeypatch.setenv("PM_DATA_DIR", str(tmp_path / "d2"))
    config.reload_config()
    with pytest.raises(ConfigEnvConflictError) as exc_data:
        config.get("data.dir")
    assert exc_data.value.code == "CONFLICTING_ENV_CONFIGURATION"

    # 3. Credential mode/backend conflicts
    monkeypatch.delenv("PM_DATA_DIR", raising=False)
    monkeypatch.setenv("MINO_REQUIRE_SECURE_FEISHU_CREDENTIALS", "1")
    monkeypatch.setenv("PM_REQUIRE_SECURE_FEISHU_CREDENTIALS", "0")
    with pytest.raises(FeishuCredentialConfigError) as exc_sec:
        secure_feishu_credentials_required()
    assert exc_sec.value.code == "conflicting_env_configuration"

    monkeypatch.delenv("PM_REQUIRE_SECURE_FEISHU_CREDENTIALS", raising=False)
    monkeypatch.setenv("MINO_CREDENTIAL_BACKEND", "systemd")
    monkeypatch.setenv("PM_CREDENTIAL_BACKEND", "keychain")
    with pytest.raises(FeishuCredentialConfigError) as exc_bk:
        keychain_backend_enabled()
    assert exc_bk.value.code == "conflicting_env_configuration"

    # 4. Web settings conflict
    with pytest.raises(ValueError, match="环境变量冲突.*MINO_WEB_PORT.*PM_WEB_PORT"):
        load_web_settings(
            cfg_a,
            environ={"MINO_WEB_PORT": "8767", "PM_WEB_PORT": "8768"},
            repo_root=tmp_path,
        )


def test_legacy_env_warning_surfaced_in_config_inspect_and_doctor(tmp_path, monkeypatch):
    """Using legacy PM_*/PORTFOLIO_* env vars emits explicit migration warnings without breaking reads."""
    data_dir = tmp_path / "legacy-env-data"
    data_dir.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n",
        encoding="utf-8",
    )
    from src.storage.sqlite import init_sqlite_storage

    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)

    monkeypatch.delenv("MINO_CONFIG_FILE", raising=False)
    monkeypatch.delenv("MINO_DATA_DIR", raising=False)
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", str(cfg))
    monkeypatch.setenv("PM_DATA_DIR", str(data_dir))
    config.reload_config()

    warnings = config.detect_legacy_env_vars()
    legacy_names = {w["legacy_env"] for w in warnings}
    assert {"PORTFOLIO_CONFIG_FILE", "PM_DATA_DIR"} <= legacy_names

    insp = config.inspect_config(keys=["data.dir"])
    assert any(w.get("legacy_env") == "PM_DATA_DIR" for w in insp["warnings"])

    doc = config.validate_deploy_config()
    assert doc["success"] is True
    assert any(w.get("legacy_env") == "PORTFOLIO_CONFIG_FILE" for w in doc["warnings"])
    assert any(
        w.get("key") == "nav.accounts" and w.get("warning") == "nav_accounts_not_configured"
        for w in doc["warnings"]
    )


def test_install_linux_blocks_when_legacy_portfolio_systemd_unit_present(tmp_path, monkeypatch):
    """install_linux --apply fails closed with LEGACY_SERVICE_ACTIVE and zero writes if portfolio-*.service exists."""
    systemd_dir = tmp_path / "systemd"
    systemd_dir.mkdir(parents=True)
    legacy_unit = systemd_dir / "portfolio-management-api.service"
    legacy_unit.write_text("[Unit]\nDescription=Legacy\n", encoding="utf-8")

    etc_dir = tmp_path / "etc"
    etc_dir.mkdir(parents=True)
    (etc_dir / "config.yaml").write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(
        install_linux,
        "verify_systemd_credential_capability",
        lambda **kwargs: {"required": False, "verified": True, "checks": []},
    )
    monkeypatch.setattr(
        install_linux,
        "verify_systemd_calendar_expressions",
        lambda specs, **kwargs: {"verified": True, "skipped": False, "checked_fields": sorted(specs)},
    )

    writes: list[str] = []
    monkeypatch.setattr(
        install_linux,
        "_write_text",
        lambda path, content, **kw: writes.append(str(path)),
    )

    args = install_linux.build_parser().parse_args([
        "--app-dir", str(tmp_path / "app"),
        "--config-dir", str(etc_dir),
        "--data-dir", str(tmp_path / "state"),
        "--reports-dir", str(tmp_path / "reports"),
        "--systemd-dir", str(systemd_dir),
        "--launcher", str(tmp_path / "bin" / "mino"),
        "--run-user", "portfolio",
        "--options-monitor-env-file", str(tmp_path / "absent.env"),
        "--apply",
    ])

    with pytest.raises(RuntimeError, match="LEGACY_SERVICE_ACTIVE"):
        install_linux.apply_install(args)
    assert writes == []
    assert not (systemd_dir / units.API_SERVICE_NAME).exists()


def test_release_upgrade_rejects_legacy_marker_and_active_legacy_units(tmp_path, monkeypatch):
    """release_upgrade refuses legacy .pm-prepared-release.json marker and active portfolio-* units."""
    releases = tmp_path / "releases"
    rel = releases / "v0.2.99"
    rel.mkdir(parents=True)
    (rel / ".pm-prepared-release.json").write_text(json.dumps({"format": "pm_prepared_release.v1"}), encoding="utf-8")

    with pytest.raises(ValueError, match="legacy .pm-prepared-release.json"):
        release_upgrade._prepared(rel)

    # Active legacy unit check rejects active portfolio-* service
    def _fake_run(cmd):
        if len(cmd) >= 3 and cmd[2] == "portfolio-management-api.service":
            return "LoadState=loaded\nActiveState=active\n"
        return "LoadState=not-found\nActiveState=inactive\n"

    monkeypatch.setattr(release_upgrade, "_run", _fake_run)
    with pytest.raises(ValueError, match="active legacy systemd unit portfolio-management-api.service"):
        release_upgrade._ensure_no_active_legacy_units()


def test_release_package_produces_mino_archive_without_legacy_pm(tmp_path):
    """build_release_package emits mino-X.Y.Z.tar.gz containing mino entrypoints and excluding pm."""
    import shutil
    import subprocess

    repo_root = Path(__file__).resolve().parents[1]
    version = (repo_root / "VERSION").read_text(encoding="utf-8").strip()
    staging_repo = tmp_path / "repo"
    staging_repo.mkdir()
    tracked = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=repo_root,
    ).decode().split("\0")
    for rel in set(tracked) - {""}:
        src = repo_root / rel
        if src.is_file():
            dst = staging_repo / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    subprocess.run(["git", "init", "--initial-branch=main", str(staging_repo)], check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=staging_repo, check=True)
    subprocess.run(
        [
            "git",
            "-c", "user.name=Cutover Test",
            "-c", "user.email=cutover@example.invalid",
            "-c", "commit.gpgsign=false",
            "commit", "-m", "Cutover fixture",
        ],
        cwd=staging_repo,
        check=True,
        capture_output=True,
    )

    out_dir = tmp_path / "dist"
    archive, sums_path = build_release_package.build(staging_repo, out_dir)

    assert archive.name == f"mino-{version}.tar.gz"
    assert archive.is_file()
    assert sums_path.is_file()
    expected_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert f"{expected_sha}  {archive.name}" in sums_path.read_text(encoding="utf-8")

    with tarfile.open(archive, "r:gz") as tf:
        members = {m.name for m in tf.getmembers()}
    prefix = f"mino-{version}/"
    assert f"{prefix}mino" in members
    assert f"{prefix}scripts/mino.py" in members
    assert f"{prefix}scripts/mino_scheduled_job.sh" in members
    assert f"{prefix}src/cli/main.py" in members
    assert f"{prefix}src/maintenance/legacy_migration.py" in members
    for forbidden in (f"{prefix}pm", f"{prefix}scripts/pm.py", f"{prefix}scripts/portfolio_scheduled_job.sh"):
        assert forbidden not in members


# ========== Independent Review Remediation Regressions (P1-1..P1-7, P2-1..P2-4, P3-1/3/4) ==========


def test_p1_1_legacy_migration_zero_source_wal_mutation(tmp_path):
    """P1-1: preview & apply leave source SQLite DB and uncheckpointed -wal 100% byte-identical."""
    import sqlite3

    from src.maintenance.legacy_migration import apply_legacy_migration, preview_legacy_migration
    from src.storage.sqlite import SqliteStorage, init_sqlite_storage

    src_home = tmp_path / "legacy"
    src_data = src_home / ".data"
    src_data.mkdir(parents=True)
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=src_data, confirm=True)
    storage = SqliteStorage(db_path=src_data / "portfolio.sqlite3", data_dir=src_data)
    storage.accounts.create_account(account_id="demo", display_name="Demo", base_currency="CNY")

    # Force an uncheckpointed WAL write into portfolio.sqlite3-wal and keep a reader holding WAL open
    db_path = src_data / "portfolio.sqlite3"
    wal_path = Path(f"{db_path}-wal")
    reader = sqlite3.connect(str(db_path))
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM accounts").fetchone()
    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute(
            "INSERT INTO accounts(account_id, display_name, base_currency, status, sync_mode, nav_enabled, created_at_utc, updated_at_utc) "
            "VALUES ('wal_acct', 'WAL Uncheckpointed', 'CNY', 'active', 'manual', 1, '2026-07-01T00:00:00Z', '2026-07-01T00:00:00Z')"
        )
        writer.commit()
    finally:
        writer.close()

    try:
        assert wal_path.is_file() and wal_path.stat().st_size > 0
        db_sha_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
        wal_sha_before = hashlib.sha256(wal_path.read_bytes()).hexdigest()

        target_home = tmp_path / "mino_target"
        empty_sd = tmp_path / "empty_sd"
        empty_ld = tmp_path / "empty_ld"
        empty_sd.mkdir()
        empty_ld.mkdir()

        prev = preview_legacy_migration(
            source_home=src_home,
            source_data_dir=src_data,
            target_home=target_home,
            systemd_dirs=[empty_sd],
            launchd_dirs=[empty_ld],
            lock_paths=[],
        )
        assert prev["can_apply"] is True
        main_db_prev = next(d for d in prev["databases"] if d["kind"] == "portfolio_db")
        assert main_db_prev["table_counts"]["accounts"] == 2
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_sha_before
        assert hashlib.sha256(wal_path.read_bytes()).hexdigest() == wal_sha_before

        applied = apply_legacy_migration(
            confirm=True,
            source_home=src_home,
            source_data_dir=src_data,
            target_home=target_home,
            systemd_dirs=[empty_sd],
            launchd_dirs=[empty_ld],
            lock_paths=[],
        )
        assert applied["applied"] is True
        assert hashlib.sha256(db_path.read_bytes()).hexdigest() == db_sha_before
        assert hashlib.sha256(wal_path.read_bytes()).hexdigest() == wal_sha_before

        # Target DB must contain the uncheckpointed WAL account row
        dst_conn = sqlite3.connect(str(target_home / "data" / "portfolio.sqlite3"))
        try:
            acct_ids = {r[0] for r in dst_conn.execute("SELECT account_id FROM accounts").fetchall()}
        finally:
            dst_conn.close()
        assert {"demo", "wal_acct"} <= acct_ids
    finally:
        reader.close()


def test_p1_2_legacy_migration_mid_apply_failure_cleans_up_and_allows_retry(tmp_path, monkeypatch):
    """P1-2: mid-apply failure cleans up partial target files/dirs so subsequent retry succeeds cleanly."""
    from src.maintenance import legacy_migration
    from src.storage.sqlite import init_sqlite_storage

    src_home = tmp_path / "legacy"
    src_data = src_home / ".data"
    src_data.mkdir(parents=True)
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=src_data, confirm=True)
    (src_data / "compensation_tasks.jsonl").write_text('{"task_id": "t1"}\n', encoding="utf-8")

    target_home = tmp_path / "mino_target"
    empty_sd = tmp_path / "sd"
    empty_ld = tmp_path / "ld"
    empty_sd.mkdir()
    empty_ld.mkdir()

    real_copy = legacy_migration._atomic_copy_regular_file

    def _boom(*_a, **_kw):
        raise RuntimeError("injected mid-migration I/O failure")

    monkeypatch.setattr(legacy_migration, "_atomic_copy_regular_file", _boom)
    with pytest.raises(RuntimeError, match="injected mid-migration I/O failure"):
        legacy_migration.apply_legacy_migration(
            confirm=True,
            source_home=src_home,
            source_data_dir=src_data,
            target_home=target_home,
            systemd_dirs=[empty_sd],
            launchd_dirs=[empty_ld],
            lock_paths=[],
        )

    assert not (target_home / "data" / "portfolio.sqlite3").exists()
    assert not (target_home / "data" / legacy_migration.RECEIPT_FILENAME).exists()
    assert not target_home.exists()

    # Retry succeeds without TARGET_ALREADY_POPULATED
    monkeypatch.setattr(legacy_migration, "_atomic_copy_regular_file", real_copy)
    res = legacy_migration.apply_legacy_migration(
        confirm=True,
        source_home=src_home,
        source_data_dir=src_data,
        target_home=target_home,
        systemd_dirs=[empty_sd],
        launchd_dirs=[empty_ld],
        lock_paths=[],
    )
    assert res["applied"] is True
    assert (target_home / "data" / "portfolio.sqlite3").is_file()
    assert (target_home / "data" / "compensation_tasks.jsonl").is_file()


def test_p1_3_legacy_migration_non_isolated_flock_detects_live_lock(tmp_path, monkeypatch):
    """P1-3: non-isolated host scan probes real flock on LEGACY_JOB_LOCKS and blocks when held."""
    import fcntl
    import os

    from src.maintenance import legacy_migration

    lock_file = tmp_path / "portfolio-management-scheduled.lock"
    lock_file.write_text("", encoding="utf-8")

    monkeypatch.setattr(units, "LEGACY_JOB_LOCKS", (str(lock_file),))
    monkeypatch.setattr(units, "LEGACY_OPTIONAL_JOB_LOCKS", ())
    monkeypatch.setattr(legacy_migration.shutil, "which", lambda _cmd: None)
    # Ensure host systemd/launchd dirs don't contribute external blockers
    monkeypatch.setattr(Path, "is_dir", lambda self: False if str(self).startswith(("/etc/systemd", "/Library/Launch")) or "LaunchAgents" in str(self) or "systemd/user" in str(self) else os.path.isdir(self))

    # Unlocked file -> no blocker
    assert legacy_migration.detect_active_legacy_services(source_data_dir=tmp_path) == []

    # Hold exclusive flock -> detected as flock_held blocker
    holder_fd = os.open(str(lock_file), os.O_RDWR)
    try:
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        blockers = legacy_migration.detect_active_legacy_services(source_data_dir=tmp_path)
        assert len(blockers) == 1
        assert blockers[0]["kind"] == "pid_lock"
        assert blockers[0]["state"] == "flock_held"
        assert blockers[0]["path"] == str(lock_file)
    finally:
        fcntl.flock(holder_fd, fcntl.LOCK_UN)
        os.close(holder_fd)

    # Released -> clean again
    assert legacy_migration.detect_active_legacy_services(source_data_dir=tmp_path) == []


def test_p1_4_legacy_migration_preserves_existing_parent_dir_modes_and_enforces_web_0700(tmp_path):
    """P1-4: existing config/data parent dirs keep their mode (e.g. 0750), while web/auth enforce 0700."""
    import stat

    from src.maintenance.legacy_migration import apply_legacy_migration
    from src.storage.sqlite import init_sqlite_storage
    from src.web.auth import AuthStore

    src_home = tmp_path / "legacy"
    src_data = src_home / ".data"
    src_web = src_home / "web"
    src_data.mkdir(parents=True)
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=src_data, confirm=True)
    AuthStore.initialize(src_web / "auth" / "auth.sqlite3", "test-pass-123", username="demo")
    src_cfg = src_home / "config.yaml"
    src_cfg.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")

    etc_dir = tmp_path / "etc_mino"
    etc_dir.mkdir(mode=0o750)
    etc_dir.chmod(0o750)
    data_dir = tmp_path / "var_lib_mino_data"
    data_dir.mkdir(mode=0o750)
    data_dir.chmod(0o750)
    web_dir = tmp_path / "var_lib_mino_web"
    web_dir.mkdir(mode=0o755)
    web_dir.chmod(0o755)

    empty_sd = tmp_path / "sd"
    empty_ld = tmp_path / "ld"
    empty_sd.mkdir()
    empty_ld.mkdir()

    res = apply_legacy_migration(
        confirm=True,
        source_home=src_home,
        source_config=src_cfg,
        source_data_dir=src_data,
        source_web_state_dir=src_web,
        target_config=etc_dir / "config.yaml",
        target_data_dir=data_dir,
        target_web_state_dir=web_dir,
        systemd_dirs=[empty_sd],
        launchd_dirs=[empty_ld],
        lock_paths=[],
    )
    assert res["applied"] is True
    assert stat.S_IMODE(etc_dir.stat().st_mode) == 0o750
    assert stat.S_IMODE(data_dir.stat().st_mode) == 0o750
    assert stat.S_IMODE(web_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE((web_dir / "auth").stat().st_mode) == 0o700


def test_p1_5_install_macos_blocks_when_legacy_launchd_plist_present(tmp_path, monkeypatch):
    """P1-5: macOS installer detects legacy com.liuxie.portfolio-management.*.plist and blocks apply."""
    from scripts import install_macos
    from tests.test_install_macos import _fixture_paths

    args, paths = _fixture_paths(tmp_path, monkeypatch)
    legacy_plist = paths["agents"] / "com.liuxie.portfolio-management.api.plist"
    legacy_plist.write_text("<plist/>\n", encoding="utf-8")

    assert install_macos.detect_legacy_launchd_jobs(paths["agents"]) == [
        "com.liuxie.portfolio-management.api.plist"
    ]
    prepared, rendered = install_macos.build_plan(args)
    with pytest.raises(install_macos.InstallError, match="LEGACY_SERVICE_ACTIVE"):
        install_macos.apply_install(prepared, rendered)
    assert list(paths["agents"].glob("com.liuxie.mino.*.plist")) == []


def test_p1_6_legacy_migration_required_on_non_default_data_dir(tmp_path):
    """P1-6: non-default --data-dir with pm_operation_state.sqlite3 and no mino_operation_state.sqlite3 fails closed."""
    from src.storage.sqlite import init_sqlite_storage

    custom_data = tmp_path / "var_lib_mino_data"
    custom_data.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=custom_data, confirm=True)
    # Replace mino_operation_state.sqlite3 with legacy pm_operation_state.sqlite3
    mino_op = custom_data / "mino_operation_state.sqlite3"
    legacy_op = custom_data / "pm_operation_state.sqlite3"
    if mino_op.exists():
        mino_op.rename(legacy_op)
    else:
        legacy_op.write_bytes(b"legacy-op")

    out = io.StringIO()
    with redirect_stdout(out):
        rc = mino.main(["--data-dir", str(custom_data), "account", "list", "--json"])
    assert rc == 1
    payload = json.loads(out.getvalue())
    assert payload["success"] is False
    assert payload["error"]["code"] == "LEGACY_MIGRATION_REQUIRED"


def test_p1_7_and_p3_3_valuation_offline_expired_cache_fallback_and_latest_nav_date(tmp_path):
    """P1-7 & P3-3: offline valuation reads expired PriceCache with data_source/expires_at as stale and exposes latest_nav_date."""
    from datetime import date, datetime

    from src.models import AssetType, NAVHistory, PriceCache
    from src.storage.sqlite import SqliteStorage, init_sqlite_storage

    data_dir = tmp_path / "val_data"
    data_dir.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    storage.accounts.create_account(account_id="demo", display_name="Demo", base_currency="CNY")
    storage.holdings.create_holding_decimal(
        account="demo",
        broker="IBKR",
        asset_id="AAPL",
        asset_name="Apple Inc",
        asset_type=AssetType.US_STOCK,
        quantity="10",
        currency="USD",
    )
    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 7, 10),
            account="demo",
            total_value=14000.0,
            cash_value=0.0,
            stock_value=14000.0,
            fund_value=0.0,
            cn_asset_value=0.0,
            us_asset_value=14000.0,
            hk_asset_value=0.0,
            stock_weight=1.0,
            cash_weight=0.0,
            shares=10000.0,
            nav=1.4,
            pnl=100.0,
        )
    )
    expired_ts = datetime(2020, 1, 1, 12, 0, 0)
    storage.save_price(
        PriceCache(
            asset_id="AAPL",
            asset_name="Apple Inc",
            asset_type=AssetType.US_STOCK,
            price=200.0,
            currency="USD",
            cny_price=1400.0,
            data_source="yahoo_cached",
            expires_at=expired_ts,
        )
    )
    storage.save_price(
        PriceCache(
            asset_id="USDCNY",
            asset_name="USD/CNY",
            asset_type=AssetType.OTHER,
            price=7.0,
            currency="CNY",
            cny_price=7.0,
            data_source="fx_cached",
            expires_at=expired_ts,
        )
    )
    storage._local_price_cache.flush()

    out_ov = io.StringIO()
    with redirect_stdout(out_ov):
        rc_ov = mino.main(["--data-dir", str(data_dir), "valuation", "overview", "--account", "demo", "--offline-only", "--json"])
    assert rc_ov == 0
    ov = json.loads(out_ov.getvalue())
    assert ov["success"] is True
    assert ov["data"]["total_assets"] == "14000.00"
    assert ov["data"]["missing_assets"] == []
    assert ov["data"]["latest_nav_date"] == "2026-07-10"

    out_det = io.StringIO()
    with redirect_stdout(out_det):
        rc_det = mino.main(["--data-dir", str(data_dir), "valuation", "detail", "--account", "demo", "--offline-only", "--json"])
    assert rc_det == 0
    det = json.loads(out_det.getvalue())
    rows = det["data"]["rows"]
    assert len(rows) == 1
    assert rows[0]["status"] == "stale"
    assert rows[0]["price_source"] == "yahoo_cached"
    assert rows[0]["price_at"] == expired_ts.isoformat()
    assert rows[0]["fx_source"] == "fx_cached"


def test_p2_1_schema_flag_works_after_business_option_values():
    """P2-1: `mino holding create --account demo --schema` and 3-level nested `--schema` ignore trailing option values."""
    out1 = io.StringIO()
    with redirect_stdout(out1):
        rc1 = mino.main(["holding", "create", "--account", "demo", "--schema"])
    assert rc1 == 0
    s1 = json.loads(out1.getvalue())
    assert s1["resource"] == "holding"
    assert s1["action"] == "create"

    out2 = io.StringIO()
    with redirect_stdout(out2):
        rc2 = mino.main(["cash-flow", "effect", "preview", "--account", "demo", "--schema"])
    assert rc2 == 0
    s2 = json.loads(out2.getvalue())
    assert s2["resource"] == "cash-flow"
    assert s2["action"] == "effect preview"


def test_p2_3_admin_auth_init_unified_front_and_back_global_flags_and_format_conflict(tmp_path, monkeypatch):
    """P2-3: front/back global flags & CLI fallback path produce identical auth init payload and enforce FORMAT_CONFLICT."""
    import getpass

    from src.cli import main as cli_main

    state_a = tmp_path / "web_a"
    state_b = tmp_path / "web_b"
    state_c = tmp_path / "web_c"
    monkeypatch.setenv("PM_WEB_STATE_DIR", str(tmp_path / "legacy_conflict_web"))
    monkeypatch.setattr(getpass, "getpass", lambda *_a, **_kw: "valid-password-123")

    # 1. Trailing --json (lightweight fast path)
    out_a = io.StringIO()
    with redirect_stdout(out_a):
        assert mino.main(["admin", "auth", "init", "--state-dir", str(state_a), "--username", "alice", "--json"]) == 0
    data_a = json.loads(out_a.getvalue())["data"]

    # 2. Leading --json (lightweight fast path with prefix global flag)
    out_b = io.StringIO()
    with redirect_stdout(out_b):
        assert mino.main(["--json", "admin", "auth", "init", "--state-dir", str(state_b), "--username", "bob"]) == 0
    data_b = json.loads(out_b.getvalue())["data"]

    # 3. Direct src.cli.main dispatch path
    out_c = io.StringIO()
    with redirect_stdout(out_c):
        assert cli_main(["admin", "auth", "init", "--state-dir", str(state_c), "--username", "carol", "--json"]) == 0
    data_c = json.loads(out_c.getvalue())["data"]

    for d, expected_user, expected_state in (
        (data_a, "alice", state_a),
        (data_b, "bob", state_b),
        (data_c, "carol", state_c),
    ):
        assert set(d.keys()) == {"initialized", "username", "auth_db_path", "state_dir"}
        assert d["initialized"] is True
        assert d["username"] == expected_user
        assert Path(d["state_dir"]).resolve() == expected_state.resolve()

    # 4. --json + --format table conflict fails with exit 2 and FORMAT_CONFLICT
    out_conflict = io.StringIO()
    with redirect_stdout(out_conflict):
        rc_c = mino.main(["admin", "auth", "init", "--state-dir", str(tmp_path / "web_d"), "--json", "--format", "table"])
    assert rc_c == 2
    assert json.loads(out_conflict.getvalue())["error"]["code"] == "FORMAT_CONFLICT"


def test_p3_1_cash_flow_delete_preview_blocks_inflight_effect(tmp_path):
    """P3-1: cash-flow delete --preview checks _PROTECTED_INFLIGHT_STATES and fails closed."""
    from src.app.cash_flow_effect_store import CashFlowEffectStore, compute_effect_source_hash
    from src.storage.sqlite import SqliteStorage, init_sqlite_storage

    data_dir = tmp_path / "cf_del_data"
    data_dir.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    storage = SqliteStorage(db_path=data_dir / "portfolio.sqlite3", data_dir=data_dir)
    storage.accounts.create_account(account_id="demo", display_name="Demo", base_currency="CNY")

    out_create = io.StringIO()
    with redirect_stdout(out_create):
        assert mino.main([
            "--data-dir", str(data_dir),
            "cash-flow", "create",
            "--account", "demo",
            "--broker", "华泰",
            "--date", "2026-07-20",
            "--amount", "500.00",
            "--currency", "CNY",
            "--operation-id", "op-cf-del-1",
            "--apply", "--confirm", "--json",
        ]) == 0
    rid = json.loads(out_create.getvalue())["data"]["record_id"]
    with storage.connection_manager.read_connection() as conn:
        updated_at = str(conn.execute("SELECT updated_at_utc FROM cash_flow WHERE record_id = ?", (rid,)).fetchone()["updated_at_utc"])

    eff_store = CashFlowEffectStore(db_path=data_dir / "cash_flow_effects.sqlite3", data_dir=data_dir)
    latest_eff = eff_store.get_latest_for_record(rid, effect_kind="cash_flow")
    if latest_eff is None:
        src = {"record_id": rid, "account": "demo", "broker": "华泰", "currency": "CNY", "signed_amount": "500.00", "flow_date": "2026-07-20"}
        latest_eff = eff_store.create_version(source=src, source_hash=compute_effect_source_hash(src), state="applying", mode="apply")
    else:
        eff_store.update_effect(latest_eff["effect_id"], state="applying", event_type="applying")

    out_del = io.StringIO()
    with redirect_stdout(out_del):
        rc_del = mino.main([
            "--data-dir", str(data_dir),
            "cash-flow", "delete",
            "--account", "demo",
            "--record-id", rid,
            "--expected-updated-at", updated_at,
            "--preview", "--json",
        ])
    assert rc_del == 1
    assert json.loads(out_del.getvalue())["error"]["code"] == "EFFECT_APPLYING_IN_PROGRESS"


def test_p3_4_sync_status_service_default_backup_root_does_not_create_data_dir(tmp_path, monkeypatch):
    """P3-4: SyncStatusService default backup_root uses peek_data_dir() without creating missing data_dir."""
    from src.app.business_calendar_service import BusinessCalendarService
    from src.app.sync_status_service import SyncStatusService

    absent_data = tmp_path / "never_created_data"
    monkeypatch.setenv("MINO_DATA_DIR", str(absent_data))
    config.reload_config()

    svc = SyncStatusService(storage=object(), calendar=BusinessCalendarService())
    assert svc.backup_root == absent_data / "backups"
    assert not absent_data.exists()


def test_p3_5_config_doctor_and_helper_scripts_do_not_guess_private_accounts(tmp_path, monkeypatch):
    """P3-5: config doctor warns on omitted nav.accounts and stops warning once explicitly set; helper scripts never default to lx."""
    from scripts import diagnose_pricing, nav_history_repair
    from src.maintenance.nav_history_repair import backfill

    data_dir = tmp_path / "doctor_nav_data"
    data_dir.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n",
        encoding="utf-8",
    )
    from src.storage.sqlite import init_sqlite_storage

    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    config.reload_config()

    doc_missing = config.validate_deploy_config()
    assert doc_missing["success"] is True
    assert any(
        w.get("key") == "nav.accounts" and w.get("warning") == "nav_accounts_not_configured"
        for w in doc_missing["warnings"]
    )

    cfg.write_text(
        "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\nnav:\n  accounts:\n    - demo\n",
        encoding="utf-8",
    )
    config.reload_config()
    doc_explicit = config.validate_deploy_config()
    assert doc_explicit["success"] is True
    assert not any(w.get("key") == "nav.accounts" for w in doc_explicit["warnings"])

    # Helper scripts no longer default --account to 'lx'
    assert nav_history_repair.build_parser().parse_args(["backfill", "--from", "2026-01-01", "--to", "2026-01-02"]).account is None
    assert backfill.parse_args(["--from", "2026-01-01", "--to", "2026-01-02"]).account is None
    with pytest.raises(ValueError, match="account is required"):
        backfill.run(backfill.parse_args(["--from", "2026-01-01", "--to", "2026-01-02"]))

    monkeypatch.setattr("sys.argv", ["diagnose_pricing.py"])
    with pytest.raises(SystemExit, match="--account is required"):
        diagnose_pricing.main()


def test_p3_1_and_p3_2_strict_nav_accounts_elements_and_futu_acc_id_types(tmp_path, monkeypatch):
    """P3-1 & P3-2: config doctor fails closed on invalid nav.accounts elements; get_futu_profile rejects bool/float acc_id."""
    from src.app.nav_account_scope import nav_accounts
    from src.storage.sqlite import init_sqlite_storage

    data_dir = tmp_path / "strict_cfg_data"
    data_dir.mkdir()
    init_sqlite_storage(cutover_date="2026-01-01", data_dir=data_dir, confirm=True)
    cfg = tmp_path / "config.yaml"
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))

    # P3-1: invalid nav.accounts element types fail closed in both nav_accounts() and config doctor
    for bad_nav_yaml in (
        "nav:\n  accounts: [demo, true]\n",
        "nav:\n  accounts: [demo, null]\n",
        "nav:\n  accounts: [demo, 123]\n",
        "nav:\n  accounts: [demo, '']\n",
        "nav:\n  accounts: 123\n",
    ):
        cfg.write_text(
            "storage:\n  backend: sqlite\nnotifications:\n  feishu:\n    enabled: false\n" + bad_nav_yaml,
            encoding="utf-8",
        )
        config.reload_config()
        with pytest.raises(ValueError, match="nav.accounts"):
            nav_accounts()
        doc = config.validate_deploy_config()
        assert doc["success"] is False, f"expected doctor failure for {bad_nav_yaml!r}"
        assert any(item.get("key") == "nav.accounts" for item in doc["issues"])

    # P3-2: get_futu_profile rejects bool/float/non-positive acc_id (and accepts positive int / digit str)
    for bad_acc_id in (True, False, 123.45, 123.0, "123.45", 0, -5, "abc"):
        monkeypatch.setattr(
            config,
            "get",
            lambda key, default=None, _acc=bad_acc_id: (
                {
                    "demo": {
                        "host": "127.0.0.1",
                        "port": 11111,
                        "acc_id": _acc,
                        "trd_env": "REAL",
                        "trd_market": "HK",
                    }
                }
                if key == "futu.profiles"
                else default
            ),
        )
        with pytest.raises(ValueError, match="acc_id"):
            config.get_futu_profile("demo")

    for good_acc_id in (123456, "123456", " 987654 "):
        monkeypatch.setattr(
            config,
            "get",
            lambda key, default=None, _acc=good_acc_id: (
                {
                    "demo": {
                        "host": "127.0.0.1",
                        "port": 11111,
                        "acc_id": _acc,
                        "trd_env": "REAL",
                        "trd_market": "HK",
                    }
                }
                if key == "futu.profiles"
                else default
            ),
        )
        profile = config.get_futu_profile("demo")
        assert profile["acc_id"] == int(str(good_acc_id).strip())
