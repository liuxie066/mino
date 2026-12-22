"""Offline tests for `mino admin`, `mino admin migrate-legacy`, and empty-DB protection."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import getpass
import json
import os
from pathlib import Path
import stat
import subprocess
from typing import Optional

import pytest

from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.operation_state._base import LegacyMigrationRequiredError
from src.app.operation_state_store import OperationStateStore
from src.cli.main import main as cli_main
from src.domain.snapshot_contracts import snapshot_dedup_key
from src.models import NAVHistory
from src.snapshot_models import HoldingSnapshot
from src.storage.sqlite.storage import SqliteStorage
from src.web.auth import AuthStore


REPO_ROOT = Path(__file__).resolve().parents[1]
MINO_BIN = REPO_ROOT / "mino"


def _run_mino(
    args: list[str],
    *,
    env: dict[str, str],
    stdin_text: Optional[str] = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(MINO_BIN), *args],
        cwd=str(REPO_ROOT),
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("PM_", "PORTFOLIO_", "MINO_")):
            env.pop(key, None)
    return env


def _build_legacy_installation(tmp_path: Path) -> dict[str, Path]:
    """Create a realistic, fully populated legacy PM installation under tmp_path."""
    legacy_home = tmp_path / "legacy_pm"
    legacy_data = legacy_home / ".data"
    legacy_web = legacy_home / "web_state"
    legacy_cfg = legacy_home / "config.yaml"
    legacy_data.mkdir(parents=True, exist_ok=True)

    # 1. Primary portfolio.sqlite3 with accounts, groups, holdings, cash_flow, nav_history, holdings_snapshot
    db_path = legacy_data / "portfolio.sqlite3"
    storage = SqliteStorage(db_path=db_path, data_dir=legacy_data, auto_initialize=True)
    storage.accounts.create_account(account_id="acct-a", display_name="Account A")
    storage.accounts.create_account(account_id="acct-b", display_name="Account B")
    storage.groups.create_group(group_id="grp-core", name="Core", account_ids=["acct-a", "acct-b"])

    with storage.connection_manager.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO holdings(
                record_id, account, broker, asset_id, asset_name, asset_type,
                quantity, avg_cost, contract_multiplier, currency,
                asset_class, industry, tag_json, data_source,
                online_sync_at_utc, manual_snapshot_at_utc,
                snapshot_as_of, source_snapshot_id,
                row_version, legacy_created_at, legacy_updated_at,
                created_at_utc, updated_at_utc, imported_at_utc
            ) VALUES (
                'hld_leg_001', 'acct-a', '盈透', 'AAPL', 'Apple', 'us_stock',
                '12.345678901234', '185.12345678', NULL, 'USD',
                '美国资产', '科技', '["core"]', 'manual',
                NULL, '2026-08-01T00:00:00Z',
                '2026-08-01', NULL,
                1, '2026-08-01 08:00:00', '2026-08-01 08:00:00',
                '2026-08-01T00:00:00Z', '2026-08-01T00:00:00Z', NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO cash_flow(
                record_id, flow_date, account, broker, amount, currency,
                flow_type, exchange_rate, cny_amount, dedup_key, source,
                remark, client_request_id, request_digest,
                source_updated_at, created_at_utc, updated_at_utc, imported_at_utc
            ) VALUES (
                'cf_leg_001', '2026-08-01', 'acct-a', '盈透', '5000.00', 'CNY',
                'DEPOSIT', '1', '5000.00', 'dedup_leg_001', 'manual',
                'legacy deposit', 'op_leg_001', ?,
                NULL, '2026-08-01T00:00:00Z', '2026-08-01T00:00:00Z', NULL
            )
            """,
            ("a" * 64,),
        )

    storage.write_nav_record(
        NAVHistory(
            date=date(2026, 8, 1),
            account="acct-a",
            total_value=Decimal("100000.00"),
            shares=Decimal("100000.00"),
            nav=Decimal("1.000000"),
            details={
                "finality": {
                    "version": 1,
                    "status": "final",
                    "writer": "daily-nav-job",
                    "write_reason": "legacy_seed",
                    "valuation_as_of": "2026-08-01T16:00:00Z",
                    "nav_date": "2026-08-01",
                },
                "snapshot_persisted": True,
                "snapshot_status": "complete",
            },
        )
    )
    storage.snapshots.batch_upsert_holding_snapshots(
        [
            HoldingSnapshot(
                as_of="2026-08-01",
                account="acct-a",
                broker="盈透",
                asset_id="AAPL",
                asset_name="Apple",
                quantity=Decimal("12.345678901234"),
                currency="USD",
                price=Decimal("200"),
                cny_price=Decimal("1400"),
                market_value_cny=Decimal("17283.95"),
                dedup_key=snapshot_dedup_key(account="acct-a", as_of="2026-08-01", broker="盈透", asset_id="AAPL"),
                source="nav_record",
            )
        ]
    )

    # 2. cash_flow_effects.sqlite3
    CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=legacy_data / "cash_flow_effects.sqlite3",
    )

    # 3. pm_operation_state.sqlite3 with one accepted refresh record
    op_store = OperationStateStore(db_path=legacy_data / "pm_operation_state.sqlite3", data_dir=legacy_data)
    op_store.accept_futu_refresh(account="acct-a", request_id="legacy-sync-req-1")

    # 4. auth/auth.sqlite3 with initialized web user
    AuthStore.initialize(legacy_web / "auth" / "auth.sqlite3", "s3cret-legacy-pass!", username="operator")

    # 5. Evidence directories & files
    (legacy_data / "futu_sync_receipts").mkdir(parents=True, exist_ok=True)
    (legacy_data / "futu_sync_receipts" / "acct-a.json").write_text('{"ok": true}\n', encoding="utf-8")
    (legacy_data / "nav_valuation_evidence").mkdir(parents=True, exist_ok=True)
    (legacy_data / "nav_valuation_evidence" / "ev_01.json").write_text('{"ev": 1}\n', encoding="utf-8")
    (legacy_data / "compensation_tasks.jsonl").write_text('{"task_id":"t1"}\n', encoding="utf-8")
    (legacy_data / "quality").mkdir(parents=True, exist_ok=True)
    (legacy_data / "quality" / "status.v1.json").write_text('{"version": 1}\n', encoding="utf-8")

    # 6. Legacy config.yaml (intentionally includes one plaintext secret to verify secret stripping & warning!)
    legacy_cfg.write_text(
        "\n".join([
            "account: acct-a",
            "data:",
            f"  dir: {legacy_data}",
            "storage:",
            "  backend: sqlite",
            "  sqlite:",
            f"    path: {db_path}",
            "cash_flow:",
            "  effects:",
            "    cutover_date: '2026-07-01'",
            f"    db_path: {legacy_data / 'cash_flow_effects.sqlite3'}",
            "web:",
            f"  state_dir: {legacy_web}",
            "feishu:",
            "  agent:",
            "    app_secret: DO_NOT_COPY_OR_PRINT_THIS_SECRET",
            "",
        ]),
        encoding="utf-8",
    )

    return {
        "legacy_home": legacy_home,
        "legacy_data": legacy_data,
        "legacy_web": legacy_web,
        "legacy_cfg": legacy_cfg,
    }


# ========== 1. Admin Schema, ls, storage init, and auth init ==========


def test_admin_schema_ls_storage_init_and_auth_init(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    env = _clean_env()
    data_dir = tmp_path / "fresh_data"
    data_dir.mkdir()
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        f"storage:\n  backend: sqlite\n  sqlite:\n    path: {data_dir / 'portfolio.sqlite3'}\n"
        f"data:\n  dir: {data_dir}\n"
        "cash_flow:\n  effects:\n    cutover_date: '2026-07-01'\n",
        encoding="utf-8",
    )
    env["MINO_CONFIG_FILE"] = str(cfg_path)
    env["MINO_DATA_DIR"] = str(data_dir)
    env["MINO_STORAGE_BACKEND"] = "sqlite"

    # 1. admin --schema marked admin_only=true
    res_schema = _run_mino(["admin", "--schema"], env=env)
    assert res_schema.returncode == 0, res_schema.stderr
    admin_schema = json.loads(res_schema.stdout)
    assert admin_schema["admin_only"] is True
    assert "migrate-legacy" in admin_schema["commands"]
    assert "auth init" in admin_schema["commands"]
    assert "storage init" in admin_schema["commands"]

    # 2. admin ls works offline BEFORE DB is initialized
    res_ls = _run_mino(["admin", "ls", "--json"], env=env)
    assert res_ls.returncode == 0, res_ls.stderr
    ls_env = json.loads(res_ls.stdout)
    assert ls_env["success"] is True
    assert ls_env["meta"]["admin_only"] is True
    assert ls_env["data"]["config_file"] == str(cfg_path)

    # 3. admin storage init: preview by default -> --confirm creates DBs
    st_prev = _run_mino(
        ["admin", "storage", "init", "--backend", "sqlite", "--cutover-date", "2026-07-01", "--json"],
        env=env,
    )
    assert st_prev.returncode == 0, st_prev.stderr
    assert json.loads(st_prev.stdout)["data"]["dry_run"] is True
    assert not (data_dir / "portfolio.sqlite3").exists()

    st_ok = _run_mino(
        ["admin", "storage", "init", "--backend", "sqlite", "--cutover-date", "2026-07-01", "--confirm", "--json"],
        env=env,
    )
    assert st_ok.returncode == 0, st_ok.stderr
    assert (data_dir / "portfolio.sqlite3").is_file()

    # 4. admin auth init: interactive password prompt, 0700/0600 permissions, second init refused
    state_dir = tmp_path / "mino_web_state"
    passwords = iter(["StrongPass#2026", "StrongPass#2026"])
    monkeypatch.setattr(getpass, "getpass", lambda _prompt="", **_kw: next(passwords))
    rc_auth = cli_main(["admin", "auth", "init", "--username", "user", "--state-dir", str(state_dir), "--json"])
    out_auth = json.loads(capsys.readouterr().out)
    assert rc_auth == 0
    assert out_auth["success"] is True
    assert out_auth["data"]["username"] == "user"
    auth_db = state_dir / "auth" / "auth.sqlite3"
    assert auth_db.is_file()
    assert stat.S_IMODE(state_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(auth_db.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(auth_db.stat().st_mode) == 0o600

    # Password mismatch rejected
    bad_pw = iter(["passA", "passB"])
    monkeypatch.setattr(getpass, "getpass", lambda _prompt="", **_kw: next(bad_pw))
    rc_mismatch = cli_main(["admin", "auth", "init", "--username", "user", "--state-dir", str(state_dir), "--json"])
    out_mismatch = json.loads(capsys.readouterr().out)
    assert rc_mismatch != 0
    assert out_mismatch["error"]["code"] == "PASSWORD_MISMATCH"

    # Re-initializing existing auth DB rejected (refuses overwrite)
    dup_pw = iter(["AnotherPass#2026", "AnotherPass#2026"])
    monkeypatch.setattr(getpass, "getpass", lambda _prompt="", **_kw: next(dup_pw))
    rc_dup = cli_main(["admin", "auth", "init", "--username", "user", "--state-dir", str(state_dir), "--json"])
    out_dup = json.loads(capsys.readouterr().out)
    assert rc_dup != 0
    assert out_dup["error"]["code"] == "AUTH_ALREADY_INITIALIZED"


# ========== 2. Legacy Migration Full Lifecycle: Preview, Blocker, Apply, Verify, Replay, Rollback, Empty-DB Guard ==========


def test_migrate_legacy_full_lifecycle_guards_and_rollback(tmp_path: Path):
    legacy = _build_legacy_installation(tmp_path)
    target_home = tmp_path / "mino_home"
    target_data = target_home / "data"
    target_web = target_home / "web"
    target_cfg = target_home / "config.yaml"

    sd_dir = tmp_path / "fake_systemd"
    ld_dir = tmp_path / "fake_launchd"
    sd_dir.mkdir()
    ld_dir.mkdir()

    env = _clean_env()

    common_flags = [
        "admin", "migrate-legacy",
        "--source-config", str(legacy["legacy_cfg"]),
        "--source-data-dir", str(legacy["legacy_data"]),
        "--source-web-state-dir", str(legacy["legacy_web"]),
        "--target-home", str(target_home),
        "--systemd-dir", str(sd_dir),
        "--launchd-dir", str(ld_dir),
        "--json",
    ]

    # 1. Empty-DB protection BEFORE migration:
    #    1a. Pointing Mino at empty target dir with MINO_LEGACY_DATA_DIR set -> LEGACY_MIGRATION_REQUIRED
    empty_env = {
        **env,
        "MINO_DATA_DIR": str(target_data),
        "MINO_STORAGE_BACKEND": "sqlite",
        "MINO_LEGACY_DATA_DIR": str(legacy["legacy_data"]),
    }
    res_empty_guard = _run_mino(["account", "list", "--json"], env=empty_env)
    assert res_empty_guard.returncode != 0
    err_empty = json.loads(res_empty_guard.stdout)["error"]
    assert err_empty["code"] == "LEGACY_MIGRATION_REQUIRED"
    assert "migrate-legacy" in err_empty["message"]
    assert not (target_data / "portfolio.sqlite3").exists()

    #    1b. Opening OperationStateStore on mino_operation_state.sqlite3 when legacy pm_operation_state.sqlite3 exists -> LEGACY_MIGRATION_REQUIRED
    with pytest.raises(LegacyMigrationRequiredError) as op_exc:
        OperationStateStore(db_path=legacy["legacy_data"] / "mino_operation_state.sqlite3", read_only=True)
    assert op_exc.value.code == "LEGACY_MIGRATION_REQUIRED"

    # 2. Preview (default): zero writes, accurate counts, secret never echoed, manual steps listed
    res_prev = _run_mino(common_flags, env=env)
    assert res_prev.returncode == 0, res_prev.stderr
    assert "DO_NOT_COPY_OR_PRINT_THIS_SECRET" not in res_prev.stdout
    prev_env = json.loads(res_prev.stdout)
    pdata = prev_env["data"]
    assert pdata["dry_run"] is True
    assert pdata["can_apply"] is True
    dbs_by_kind = {db["kind"]: db for db in pdata["databases"]}
    assert dbs_by_kind["portfolio_db"]["table_counts"]["accounts"] == 2
    assert dbs_by_kind["portfolio_db"]["table_counts"]["holdings"] == 1
    assert dbs_by_kind["portfolio_db"]["table_counts"]["cash_flow"] == 1
    assert dbs_by_kind["portfolio_db"]["table_counts"]["nav_history"] == 1
    assert dbs_by_kind["portfolio_db"]["table_counts"]["holdings_snapshot"] == 1
    assert dbs_by_kind["auth_db"]["usernames"] == ["operator"]
    assert any(w["code"] == "PLAINTEXT_SECRETS_IN_LEGACY_CONFIG" for w in pdata["warnings"])
    assert any(w["code"] == "IMPLICIT_NAV_ACCOUNTS_DEFAULT" for w in pdata["warnings"])
    assert any(s.get("code") == "IMPLICIT_NAV_ACCOUNTS_DEFAULT" for s in pdata["manual_steps"])
    assert len(pdata["manual_steps"]) >= 4
    assert not target_home.exists()

    # 3. Concurrent legacy service active (systemd + launchd) -> LEGACY_SERVICE_ACTIVE fail-closed, zero writes
    fake_unit = sd_dir / "portfolio-management-api.service"
    fake_unit.write_text("[Unit]\nDescription=Legacy\n", encoding="utf-8")
    fake_plist = ld_dir / "com.liuxie.portfolio-management.daily.plist"
    fake_plist.write_text("<plist/>\n", encoding="utf-8")

    res_blocked = _run_mino([*common_flags, "--apply", "--confirm"], env=env)
    assert res_blocked.returncode != 0
    blk_err = json.loads(res_blocked.stdout)["error"]
    assert blk_err["code"] == "LEGACY_SERVICE_ACTIVE"
    assert not target_home.exists()

    # Stop/remove legacy service markers
    fake_unit.unlink()
    fake_plist.unlink()

    # 4. --apply without --confirm -> CONFIRMATION_REQUIRED, zero writes
    res_no_conf = _run_mino([*common_flags, "--apply"], env=env)
    assert res_no_conf.returncode != 0
    assert json.loads(res_no_conf.stdout)["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert not target_home.exists()

    # Snapshot source file hashes BEFORE apply to prove source is never modified or deleted
    src_portfolio_bytes = (legacy["legacy_data"] / "portfolio.sqlite3").read_bytes()
    src_auth_bytes = (legacy["legacy_web"] / "auth" / "auth.sqlite3").read_bytes()

    # 5. Execute --apply --confirm -> succeeds cleanly
    res_apply = _run_mino([*common_flags, "--apply", "--confirm"], env=env)
    assert res_apply.returncode == 0, res_apply.stderr
    adata = json.loads(res_apply.stdout)["data"]
    assert adata["applied"] is True
    assert adata["idempotent_replay"] is False
    assert (target_data / "portfolio.sqlite3").is_file()
    assert (target_data / "cash_flow_effects.sqlite3").is_file()
    assert (target_data / "mino_operation_state.sqlite3").is_file()
    assert (target_web / "auth" / "auth.sqlite3").is_file()
    assert target_cfg.is_file()
    migrated_cfg_text = target_cfg.read_text(encoding="utf-8")
    assert "DO_NOT_COPY_OR_PRINT_THIS_SECRET" not in migrated_cfg_text
    assert "lx" not in migrated_cfg_text
    assert "sy" not in migrated_cfg_text
    assert any(w["code"] == "IMPLICIT_NAV_ACCOUNTS_DEFAULT" for w in adata["warnings"])
    assert any(s.get("code") == "IMPLICIT_NAV_ACCOUNTS_DEFAULT" for s in adata["manual_steps"])

    # Source files untouched!
    assert (legacy["legacy_data"] / "portfolio.sqlite3").read_bytes() == src_portfolio_bytes
    assert (legacy["legacy_web"] / "auth" / "auth.sqlite3").read_bytes() == src_auth_bytes

    # 6. Verify ALL migrated data via Mino CLI & AuthStore against the NEW target!
    migrated_env = {
        **env,
        "MINO_CONFIG_FILE": str(target_cfg),
        "MINO_DATA_DIR": str(target_data),
        "MINO_SQLITE_DB_PATH": str(target_data / "portfolio.sqlite3"),
        "MINO_STORAGE_BACKEND": "sqlite",
    }

    r_acct = _run_mino(["account", "list", "--json"], env=migrated_env)
    assert r_acct.returncode == 0, r_acct.stderr
    assert sorted(a["account_id"] for a in json.loads(r_acct.stdout)["data"]["accounts"]) == ["acct-a", "acct-b"]

    r_hold = _run_mino(["holding", "list", "--account", "acct-a", "--json"], env=migrated_env)
    assert r_hold.returncode == 0, r_hold.stderr
    holdings = json.loads(r_hold.stdout)["data"]["holdings"]
    assert len(holdings) == 1
    assert holdings[0]["item"]["asset_id"] == "AAPL"
    assert holdings[0]["item"]["quantity"] == "12.345678901234"

    r_cf = _run_mino(["cash-flow", "list", "--account", "acct-a", "--json"], env=migrated_env)
    assert r_cf.returncode == 0, r_cf.stderr
    assert json.loads(r_cf.stdout)["data"]["count"] == 1

    r_nav = _run_mino(["performance", "nav", "--account", "acct-a", "--json"], env=migrated_env)
    assert r_nav.returncode == 0, r_nav.stderr
    assert json.loads(r_nav.stdout)["data"]["points"][0]["total_assets"] == "100000.00"

    r_snap = _run_mino(["snapshot", "list", "--account", "acct-a", "--json"], env=migrated_env)
    assert r_snap.returncode == 0, r_snap.stderr
    assert json.loads(r_snap.stdout)["data"]["snapshots"][0]["date"] == "2026-08-01"

    r_sync = _run_mino(["sync", "status", "--account", "acct-a", "--request-id", "legacy-sync-req-1", "--json"], env=migrated_env)
    assert r_sync.returncode == 0, r_sync.stderr
    assert json.loads(r_sync.stdout)["data"]["status"] == "queued"

    migrated_auth = AuthStore(target_web / "auth" / "auth.sqlite3")
    with migrated_auth.db(write=False) as db:
        op_row = db.execute("SELECT * FROM users WHERE username = ?", ("operator",)).fetchone()
    assert op_row is not None
    assert AuthStore.verifies(op_row, "s3cret-legacy-pass!") is True
    assert AuthStore.verifies(op_row, "wrong-password") is False

    # 7. Idempotent replay: re-running --apply --confirm returns idempotent_replay=true with zero overwrites
    res_replay = _run_mino([*common_flags, "--apply", "--confirm"], env=env)
    assert res_replay.returncode == 0, res_replay.stderr
    assert json.loads(res_replay.stdout)["data"]["idempotent_replay"] is True

    # 8. Rollback on unmodified target succeeds cleanly while leaving source untouched
    res_rb = _run_mino(
        ["admin", "migrate-legacy", "--target-home", str(target_home), "--rollback", "--confirm", "--json"],
        env=env,
    )
    assert res_rb.returncode == 0, res_rb.stderr
    assert json.loads(res_rb.stdout)["data"]["rolled_back"] is True
    assert not (target_data / "portfolio.sqlite3").exists()
    assert not (target_web / "auth" / "auth.sqlite3").exists()
    assert (legacy["legacy_data"] / "portfolio.sqlite3").is_file()

    # 9. Re-migrate, verify login session creation & write new business data -> rollback MUST refuse with ROLLBACK_TARGET_MODIFIED!
    res_apply2 = _run_mino([*common_flags, "--apply", "--confirm"], env=env)
    assert res_apply2.returncode == 0
    migrated_auth2 = AuthStore(target_web / "auth" / "auth.sqlite3")
    token = migrated_auth2.login("operator", "s3cret-legacy-pass!")
    assert token is not None
    assert migrated_auth2.session(token)["username"] == "operator"
    assert migrated_auth2.login("operator", "wrong-password") is None
    res_new_acct = _run_mino(
        [
            "account", "create",
            "--account", "acct-new",
            "--display-name", "New Account",
            "--apply", "--confirm", "--json",
        ],
        env=migrated_env,
    )
    assert res_new_acct.returncode == 0, res_new_acct.stderr

    res_rb_blocked = _run_mino(
        ["admin", "migrate-legacy", "--target-home", str(target_home), "--rollback", "--confirm", "--json"],
        env=env,
    )
    assert res_rb_blocked.returncode != 0
    assert json.loads(res_rb_blocked.stdout)["error"]["code"] == "ROLLBACK_TARGET_MODIFIED"
    # Target DB still intact!
    assert (target_data / "portfolio.sqlite3").is_file()


def test_migrate_legacy_target_conflict_wal_and_nested_schemas(tmp_path: Path):
    env = _clean_env()

    # Nested admin --schema endpoints return complete machine-readable schemas
    for cmd_args, expected_cmd in [
        (["admin", "migrate-legacy", "--schema"], "mino admin migrate-legacy"),
        (["admin", "auth", "init", "--schema"], "mino admin auth init"),
        (["admin", "storage", "init", "--schema"], "mino admin storage init"),
        (["admin", "config", "init", "--schema"], "mino admin config init"),
    ]:
        res = _run_mino(cmd_args, env=env)
        assert res.returncode == 0, f"{cmd_args} failed: {res.stderr}"
        payload = json.loads(res.stdout)
        assert payload["command"] == expected_cmd
        assert payload["admin_only"] is True

    # Build legacy source with WAL-unflushed row + check TARGET_ALREADY_POPULATED protection
    legacy = _build_legacy_installation(tmp_path)
    src_db = legacy["legacy_data"] / "portfolio.sqlite3"
    # Keep a WAL transaction uncommitted-to-main-file (committed in WAL without checkpoint)
    import sqlite3
    wal_conn = sqlite3.connect(str(src_db), timeout=10)
    try:
        wal_conn.execute("PRAGMA journal_mode = WAL")
        wal_conn.execute("PRAGMA wal_autocheckpoint = 0")
        wal_conn.execute(
            "INSERT INTO accounts(account_id, display_name, base_currency, status, sync_mode, nav_enabled, created_at_utc, updated_at_utc) "
            "VALUES ('acct-wal', 'WAL Account', 'CNY', 'active', 'manual', 1, '2026-08-02T00:00:00Z', '2026-08-02T00:00:00Z')"
        )
        wal_conn.commit()
    finally:
        wal_conn.close()

    sd_dir = tmp_path / "sd2"
    ld_dir = tmp_path / "ld2"
    sd_dir.mkdir()
    ld_dir.mkdir()

    # 1. Pre-populated independent target -> fail closed with TARGET_ALREADY_POPULATED
    conflict_home = tmp_path / "conflict_home"
    conflict_data = conflict_home / "data"
    conflict_data.mkdir(parents=True)
    SqliteStorage(db_path=conflict_data / "portfolio.sqlite3", data_dir=conflict_data, auto_initialize=True)
    res_conflict = _run_mino(
        [
            "admin", "migrate-legacy",
            "--source-config", str(legacy["legacy_cfg"]),
            "--source-data-dir", str(legacy["legacy_data"]),
            "--source-web-state-dir", str(legacy["legacy_web"]),
            "--target-home", str(conflict_home),
            "--systemd-dir", str(sd_dir),
            "--launchd-dir", str(ld_dir),
            "--apply", "--confirm", "--json",
        ],
        env=env,
    )
    assert res_conflict.returncode != 0
    assert json.loads(res_conflict.stdout)["error"]["code"] == "TARGET_ALREADY_POPULATED"

    # 2. Fresh target captures WAL-mode row intact via sqlite3.Connection.backup()
    clean_home = tmp_path / "clean_home"
    res_ok = _run_mino(
        [
            "admin", "migrate-legacy",
            "--source-config", str(legacy["legacy_cfg"]),
            "--source-data-dir", str(legacy["legacy_data"]),
            "--source-web-state-dir", str(legacy["legacy_web"]),
            "--target-home", str(clean_home),
            "--systemd-dir", str(sd_dir),
            "--launchd-dir", str(ld_dir),
            "--apply", "--confirm", "--json",
        ],
        env=env,
    )
    assert res_ok.returncode == 0, res_ok.stderr
    migrated_env = {
        **env,
        "MINO_CONFIG_FILE": str(clean_home / "config.yaml"),
        "MINO_DATA_DIR": str(clean_home / "data"),
        "MINO_SQLITE_DB_PATH": str(clean_home / "data" / "portfolio.sqlite3"),
        "MINO_STORAGE_BACKEND": "sqlite",
    }
    res_list = _run_mino(["account", "list", "--json"], env=migrated_env)
    assert res_list.returncode == 0, res_list.stderr
    acct_ids = sorted(a["account_id"] for a in json.loads(res_list.stdout)["data"]["accounts"])
    assert acct_ids == ["acct-a", "acct-b", "acct-wal"]

    # 3. Runtime guard when target dir has sibling pm_operation_state.sqlite3 without portfolio.sqlite3
    orphan_dir = tmp_path / "orphan_pm_dir"
    orphan_dir.mkdir()
    OperationStateStore(db_path=orphan_dir / "pm_operation_state.sqlite3", data_dir=orphan_dir)
    res_orphan = _run_mino(
        ["account", "list", "--json"],
        env={**env, "MINO_DATA_DIR": str(orphan_dir), "MINO_STORAGE_BACKEND": "sqlite"},
    )
    assert res_orphan.returncode != 0
    assert json.loads(res_orphan.stdout)["error"]["code"] == "LEGACY_MIGRATION_REQUIRED"
    assert not (orphan_dir / "portfolio.sqlite3").exists()


def test_migrate_legacy_explicit_nav_accounts_omits_implicit_default_warning(tmp_path: Path):
    legacy = _build_legacy_installation(tmp_path)
    legacy["legacy_cfg"].write_text(
        legacy["legacy_cfg"].read_text(encoding="utf-8") + "nav:\n  accounts:\n    - acct-a\n    - acct-b\n",
        encoding="utf-8",
    )
    target_home = tmp_path / "mino_explicit_nav"
    sd_dir = tmp_path / "sd_exp"
    ld_dir = tmp_path / "ld_exp"
    sd_dir.mkdir()
    ld_dir.mkdir()
    env = _clean_env()

    res_prev = _run_mino(
        [
            "admin", "migrate-legacy",
            "--source-config", str(legacy["legacy_cfg"]),
            "--source-data-dir", str(legacy["legacy_data"]),
            "--source-web-state-dir", str(legacy["legacy_web"]),
            "--target-home", str(target_home),
            "--systemd-dir", str(sd_dir),
            "--launchd-dir", str(ld_dir),
            "--preview", "--json",
        ],
        env=env,
    )
    assert res_prev.returncode == 0, res_prev.stderr
    pdata = json.loads(res_prev.stdout)["data"]
    assert not any(w["code"] == "IMPLICIT_NAV_ACCOUNTS_DEFAULT" for w in pdata["warnings"])
    assert not any(s.get("code") == "IMPLICIT_NAV_ACCOUNTS_DEFAULT" for s in pdata["manual_steps"])


@pytest.mark.parametrize("bad_nav_yaml", [
    "nav:\n  accounts: [demo, true]\n",
    "nav:\n  accounts: [demo, null]\n",
    "nav:\n  accounts: [demo, 123]\n",
])
def test_migrate_legacy_rejects_invalid_nav_accounts_elements(tmp_path: Path, bad_nav_yaml: str):
    legacy = _build_legacy_installation(tmp_path)
    legacy["legacy_cfg"].write_text(
        legacy["legacy_cfg"].read_text(encoding="utf-8") + bad_nav_yaml,
        encoding="utf-8",
    )
    target_home = tmp_path / "mino_bad_nav"
    sd_dir = tmp_path / "sd_bad"
    ld_dir = tmp_path / "ld_bad"
    sd_dir.mkdir()
    ld_dir.mkdir()
    env = _clean_env()

    res_prev = _run_mino(
        [
            "admin", "migrate-legacy",
            "--source-config", str(legacy["legacy_cfg"]),
            "--source-data-dir", str(legacy["legacy_data"]),
            "--source-web-state-dir", str(legacy["legacy_web"]),
            "--target-home", str(target_home),
            "--systemd-dir", str(sd_dir),
            "--launchd-dir", str(ld_dir),
            "--preview", "--json",
        ],
        env=env,
    )
    assert res_prev.returncode != 0
    assert json.loads(res_prev.stdout)["error"]["code"] == "INVALID_LEGACY_CONFIG"
    assert not target_home.exists()
