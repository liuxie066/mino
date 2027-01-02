"""Offline end-to-end tests for Batch 2 Mino CLI domains (account, group, cash, cash-flow, valuation, performance, snapshot, sync, quality)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import importlib
import json
import os
from pathlib import Path
import subprocess
import time
from typing import Optional

import pytest

from src import config as app_config
from src.app.business_calendar_service import BusinessCalendarService
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.operation_state import OperationStateStore
from src.cli.main import main as cli_main
from src.domain.snapshot_contracts import snapshot_dedup_key
from src.local_cache import LocalPriceCache
from src.models import NAVHistory, PriceCache
from src.service.application import PortfolioService
from src.snapshot_models import HoldingSnapshot
from src.storage.sqlite.storage import SqliteStorage


REPO_ROOT = Path(__file__).resolve().parents[1]
MINO_BIN = REPO_ROOT / "mino"


def _init_offline_env(
    tmp_path: Path,
    *,
    futu_accounts: tuple[str, ...] = (),
) -> tuple[Path, SqliteStorage, dict[str, str]]:
    data_dir = tmp_path / "mino_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "portfolio.sqlite3"
    cfg_lines = [
        "storage:",
        "  backend: sqlite",
        "  sqlite:",
        f"    path: {db_path}",
        "data:",
        f"  dir: {data_dir}",
        "notifications:",
        "  feishu:",
        "    enabled: false",
    ]
    if futu_accounts:
        cfg_lines.append("futu:")
        cfg_lines.append("  profiles:")
        for acc in futu_accounts:
            cfg_lines.extend([
                f"    {acc}:",
                "      host: 127.0.0.1",
                "      port: 11111",
                "      acc_id: 123456",
                "      trd_env: REAL",
                "      trd_market: HK",
            ])
    cfg_path = tmp_path / "mino_test_config.yaml"
    cfg_path.write_text("\n".join(cfg_lines) + "\n", encoding="utf-8")

    storage = SqliteStorage(
        db_path=db_path,
        data_dir=data_dir,
        local_price_cache=LocalPriceCache(cache_file=data_dir / "price_cache.json"),
        auto_initialize=True,
    )
    storage.accounts.create_account(account_id="acct-a", display_name="Account A")
    storage.accounts.create_account(account_id="acct-b", display_name="Account B")
    storage.groups.create_group(
        group_id="grp-core",
        name="Core Group",
        account_ids=["acct-a", "acct-b"],
    )

    env = os.environ.copy()
    for key in list(env):
        if key.startswith(("PM_", "PORTFOLIO_", "MINO_")):
            env.pop(key, None)
    env["MINO_CONFIG_FILE"] = str(cfg_path)
    env["MINO_DATA_DIR"] = str(data_dir)
    env["MINO_SQLITE_DB_PATH"] = str(db_path)
    env["MINO_STORAGE_BACKEND"] = "sqlite"
    return data_dir, storage, env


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


def _seed_holding(
    storage: SqliteStorage,
    *,
    record_id: str,
    account: str,
    broker: str,
    asset_id: str,
    asset_name: str,
    asset_type: str,
    quantity: str,
    currency: str,
    avg_cost: Optional[str] = None,
    contract_multiplier: Optional[int] = None,
    asset_class: Optional[str] = None,
    data_source: str = "manual",
) -> None:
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
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, NULL, '[]', ?,
                NULL, '2026-08-01T00:00:00Z',
                '2026-08-01', NULL,
                1, '2026-08-01 08:00:00', '2026-08-01 08:00:00',
                '2026-08-01T00:00:00Z', '2026-08-01T00:00:00Z', NULL
            )
            """,
            (
                record_id,
                account,
                broker,
                asset_id,
                asset_name,
                asset_type,
                quantity,
                avg_cost,
                contract_multiplier,
                currency,
                asset_class,
                data_source,
            ),
        )


def _seed_nav(
    storage: SqliteStorage,
    *,
    account: str,
    nav_date: date,
    total_value: str,
    shares: str,
    nav: str,
    pnl: Optional[str] = None,
    mtd_pnl: Optional[str] = None,
    ytd_pnl: Optional[str] = None,
    finality: str = "final",
) -> None:
    row = NAVHistory(
        date=nav_date,
        account=account,
        total_value=Decimal(total_value),
        shares=Decimal(shares),
        nav=Decimal(nav),
        pnl=Decimal(pnl) if pnl is not None else None,
        mtd_pnl=Decimal(mtd_pnl) if mtd_pnl is not None else None,
        ytd_pnl=Decimal(ytd_pnl) if ytd_pnl is not None else None,
        details={
            "finality": {
                "version": 1,
                "status": finality,
                "writer": "daily-nav-job" if finality == "final" else "nav-record",
                "write_reason": "test_seed",
                "valuation_as_of": f"{nav_date.isoformat()}T16:00:00Z",
                "nav_date": nav_date.isoformat(),
            },
            "snapshot_persisted": True,
            "snapshot_status": "complete",
        },
    )
    storage.write_nav_record(row)


def _seed_snapshot(
    storage: SqliteStorage,
    *,
    account: str,
    as_of: str,
    broker: str,
    asset_id: str,
    asset_name: str,
    quantity: str,
    currency: str,
    price: str,
    cny_price: str,
    market_value_cny: str,
    contract_multiplier: Optional[int] = None,
) -> None:
    snap = HoldingSnapshot(
        as_of=as_of,
        account=account,
        broker=broker,
        asset_id=asset_id,
        asset_name=asset_name,
        quantity=Decimal(quantity),
        currency=currency,
        price=Decimal(price),
        cny_price=Decimal(cny_price),
        market_value_cny=Decimal(market_value_cny),
        contract_multiplier=contract_multiplier,
        dedup_key=snapshot_dedup_key(
            account=account,
            as_of=as_of,
            broker=broker,
            asset_id=asset_id,
        ),
        source="nav_record",
    )
    storage.snapshots.batch_upsert_holding_snapshots([snap])


# ========== 1. Full 11-Resource Schema Registry ==========


def test_all_business_resources_schema_and_neutral_examples(tmp_path: Path):
    _, _, env = _init_offline_env(tmp_path)

    res = _run_mino(["--schema"], env=env)
    assert res.returncode == 0
    root = json.loads(res.stdout)
    expected_resources = {
        "account",
        "group",
        "holding",
        "cash",
        "cash-flow",
        "valuation",
        "performance",
        "snapshot",
        "sync",
        "quality",
        "incidents",
    }
    business_resources = {
        k for k, v in root["resources"].items() if not v.get("admin_only")
    }
    admin_resources = {
        k for k, v in root["resources"].items() if v.get("admin_only")
    }
    assert business_resources == expected_resources
    assert admin_resources == {"admin"}

    # Check 3-level cash-flow effect schema
    eff_grp = _run_mino(["cash-flow", "effect", "--schema"], env=env)
    assert eff_grp.returncode == 0
    assert set(json.loads(eff_grp.stdout)["commands"].keys()) == {"list", "show", "preview", "confirm"}

    eff_prev = _run_mino(["cash-flow", "effect", "preview", "--schema"], env=env)
    assert eff_prev.returncode == 0
    ep = json.loads(eff_prev.stdout)
    assert ep["command"] == "mino cash-flow effect preview"
    assert ep["mutating"] is False

    # Verify neutral placeholders across all resource schemas
    for resource in sorted(expected_resources):
        r_res = _run_mino([resource, "--schema"], env=env)
        assert r_res.returncode == 0
        raw_text = r_res.stdout.lower()
        assert "liuxie" not in raw_text
        assert "alice" not in raw_text


# ========== 2. Account & Group CRUD, Capabilities, Archive, Base-Currency Guard ==========


def test_account_and_group_crud_preview_confirm_and_guards(tmp_path: Path):
    _, storage, env = _init_offline_env(tmp_path, futu_accounts=("acct-a",))
    seq_0 = storage.get_write_seq()

    # Account list checks honest capabilities (futu_sync only on acct-a)
    res_list = _run_mino(["account", "list", "--json"], env=env)
    assert res_list.returncode == 0
    by_id = {a["account_id"]: a for a in json.loads(res_list.stdout)["data"]["accounts"]}
    assert "futu_sync" in by_id["acct-a"]["capabilities"]
    assert "futu_sync" not in by_id["acct-b"]["capabilities"]
    assert "manual_holding_write" in by_id["acct-b"]["capabilities"]

    # Create account: preview (zero writes) -> unconfirmed blocked -> apply+confirm
    c_prev = _run_mino(
        [
            "account", "create",
            "--account", "acct-c",
            "--display-name", "Account C",
            "--base-currency", "CNY",
            "--start-year", "2026",
            "--json",
        ],
        env=env,
    )
    assert c_prev.returncode == 0
    assert json.loads(c_prev.stdout)["data"]["dry_run"] is True
    assert storage.get_write_seq() == seq_0

    c_no_confirm = _run_mino(
        ["account", "create", "--account", "acct-c", "--display-name", "Account C", "--apply", "--json"],
        env=env,
    )
    assert c_no_confirm.returncode != 0
    assert json.loads(c_no_confirm.stdout)["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert storage.get_write_seq() == seq_0

    c_ok = _run_mino(
        [
            "account", "create",
            "--account", "acct-c",
            "--display-name", "Account C",
            "--apply", "--confirm", "--json",
        ],
        env=env,
    )
    assert c_ok.returncode == 0
    assert json.loads(c_ok.stdout)["data"]["applied"] is True

    # Update account: forbids changing base_currency via CLI
    u_bad_ccy = _run_mino(
        ["account", "update", "--account", "acct-a", "--base-currency", "USD", "--json"],
        env=env,
    )
    assert u_bad_ccy.returncode == 2
    assert json.loads(u_bad_ccy.stdout)["error"]["code"] == "INVALID_ARGUMENTS"

    # Update account preview shows affected_groups
    u_prev = _run_mino(
        ["account", "update", "--account", "acct-a", "--display-name", "Account A Prime", "--json"],
        env=env,
    )
    assert u_prev.returncode == 0
    up_data = json.loads(u_prev.stdout)["data"]
    assert up_data["dry_run"] is True
    assert [g["group_id"] for g in up_data["affected_groups"]] == ["grp-core"]

    # Archive account preview -> apply+confirm preserves history and removes write capabilities
    arch_prev = _run_mino(["account", "archive", "--account", "acct-b", "--json"], env=env)
    assert arch_prev.returncode == 0
    assert [g["group_id"] for g in json.loads(arch_prev.stdout)["data"]["affected_groups"]] == ["grp-core"]
    assert json.loads(arch_prev.stdout)["data"]["preserves_history"] is True

    arch_ok = _run_mino(
        ["account", "archive", "--account", "acct-b", "--reason", "retired", "--apply", "--confirm", "--json"],
        env=env,
    )
    assert arch_ok.returncode == 0
    archived_acct = json.loads(arch_ok.stdout)["data"]["after"]
    assert archived_acct["status"] == "archived"
    assert "manual_holding_write" not in archived_acct["capabilities"]
    assert "cash_flow_write" not in archived_acct["capabilities"]

    # Group update: full replacement reports added[] and removed[]
    g_prev = _run_mino(
        ["group", "update", "--group", "grp-core", "--accounts", "acct-a,acct-c", "--json"],
        env=env,
    )
    assert g_prev.returncode == 0
    gp_data = json.loads(g_prev.stdout)["data"]
    assert gp_data["dry_run"] is True
    assert gp_data["added"] == ["acct-c"]
    assert gp_data["removed"] == ["acct-b"]

    g_ok = _run_mino(
        ["group", "update", "--group", "grp-core", "--accounts", "acct-a,acct-c", "--apply", "--confirm", "--json"],
        env=env,
    )
    assert g_ok.returncode == 0
    assert json.loads(g_ok.stdout)["data"]["after"]["account_ids"] == ["acct-a", "acct-c"]

    # Group create + delete (preview + confirm)
    gc = _run_mino(
        ["group", "create", "--group-id", "grp-tmp", "--name", "Temp Group", "--accounts", "acct-a", "--apply", "--confirm", "--json"],
        env=env,
    )
    assert gc.returncode == 0
    gd_prev = _run_mino(["group", "delete", "--group", "grp-tmp", "--json"], env=env)
    assert gd_prev.returncode == 0
    assert json.loads(gd_prev.stdout)["data"]["preserves_member_accounts"] is True

    gd_ok = _run_mino(["group", "delete", "--group", "grp-tmp", "--apply", "--confirm", "--json"], env=env)
    assert gd_ok.returncode == 0
    # Member account acct-a still intact
    assert _run_mino(["account", "get", "--account", "acct-a", "--json"], env=env).returncode == 0


# ========== 3. Cash Balance & Cash-Flow CRUD / FX / Effects ==========


def test_cash_balance_and_cash_flow_lifecycle_and_effects(tmp_path: Path):
    data_dir, storage, env = _init_offline_env(tmp_path)
    _seed_holding(
        storage,
        record_id="hld_cny_cash",
        account="acct-a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="10000.50",
        currency="CNY",
    )
    _seed_holding(
        storage,
        record_id="hld_cny_mmf",
        account="acct-a",
        broker="盈透",
        asset_id="CNY-MMF",
        asset_name="货币基金",
        asset_type="mmf",
        quantity="5000.25",
        currency="CNY",
    )
    _seed_holding(
        storage,
        record_id="hld_usd_cash",
        account="acct-a",
        broker="盈透",
        asset_id="USD-CASH",
        asset_name="美元现金",
        asset_type="cash",
        quantity="2000",
        currency="USD",
    )
    _seed_holding(
        storage,
        record_id="hld_pending",
        account="acct-a",
        broker="富途",
        asset_id="CNY-FUTU-PENDING",
        asset_name="富途在途",
        asset_type="other",
        quantity="300.00",
        currency="CNY",
        data_source="futu_sync",
    )

    # 1. cash balance separates cash/mmf/pending, missing buckets are null, zero side-effect DBs created
    res_bal = _run_mino(["cash", "balance", "--account", "acct-a", "--json"], env=env)
    assert res_bal.returncode == 0, res_bal.stderr
    bdata = json.loads(res_bal.stdout)["data"]
    assert bdata["totals_by_currency"]["CNY"] == {"cash": "10000.5", "mmf": "5000.25", "pending": "300"}
    assert bdata["totals_by_currency"]["USD"] == {"cash": "2000", "mmf": None, "pending": None}
    assert not (data_dir / "pm_operation_state.sqlite3").exists()
    assert not (data_dir / "cash_flow_effects.sqlite3").exists()

    # 2. effect list BEFORE effects DB exists must NOT create DB file
    res_eff_empty = _run_mino(["cash-flow", "effect", "list", "--account", "acct-a", "--json"], env=env)
    assert res_eff_empty.returncode == 0
    ee_data = json.loads(res_eff_empty.stdout)["data"]
    assert ee_data["effects_store_initialized"] is False
    assert ee_data["effects"] == []
    assert not (data_dir / "cash_flow_effects.sqlite3").exists()

    # 3. cash-flow create: zero rejected, preview zero writes, apply+confirm + idempotent replay
    res_zero = _run_mino(
        [
            "cash-flow", "create",
            "--account", "acct-a",
            "--broker", "盈透",
            "--date", "2026-08-05",
            "--amount", "0",
            "--currency", "CNY",
            "--operation-id", "cf-op-zero",
            "--json",
        ],
        env=env,
    )
    assert res_zero.returncode != 0
    assert json.loads(res_zero.stdout)["error"]["code"] == "INVALID_CASH_FLOW_PAYLOAD"

    # Initialize effects store so Step C discovers effect on commit
    CashFlowEffectStore.initialize(
        cutover_date=date(2026, 7, 1),
        db_path=data_dir / "cash_flow_effects.sqlite3",
    )
    env["PM_CASH_FLOW_EFFECTS_DB_PATH"] = str(data_dir / "cash_flow_effects.sqlite3")
    env["PM_CASH_FLOW_EFFECTS_CUTOVER_DATE"] = "2026-07-01"

    seq_before = storage.get_write_seq()
    cf_prev = _run_mino(
        [
            "cash-flow", "create",
            "--account", "acct-a",
            "--broker", "盈透",
            "--date", "2026-08-05",
            "--amount", "2500.50",
            "--currency", "CNY",
            "--operation-id", "cf-op-001",
            "--remark", "deposit",
            "--json",
        ],
        env=env,
    )
    assert cf_prev.returncode == 0, cf_prev.stderr
    assert json.loads(cf_prev.stdout)["data"]["dry_run"] is True
    assert storage.get_write_seq() == seq_before

    cf_commit = _run_mino(
        [
            "cash-flow", "create",
            "--account", "acct-a",
            "--broker", "盈透",
            "--date", "2026-08-05",
            "--amount", "2500.50",
            "--currency", "CNY",
            "--operation-id", "cf-op-001",
            "--remark", "deposit",
            "--apply", "--confirm", "--json",
        ],
        env=env,
    )
    assert cf_commit.returncode == 0, cf_commit.stderr
    cf_data = json.loads(cf_commit.stdout)["data"]
    assert cf_data["applied"] is True
    assert cf_data["amount"] == "2500.5"
    assert cf_data["amount_cny"] == "2500.5"
    assert cf_data["fx_status"] == "not_applicable"
    cf_record_id = cf_data["record_id"]
    effect_id = cf_data["effect_id"]
    assert effect_id

    # Idempotent replay
    cf_replay = _run_mino(
        [
            "cash-flow", "create",
            "--account", "acct-a",
            "--broker", "盈透",
            "--date", "2026-08-05",
            "--amount", "2500.50",
            "--currency", "CNY",
            "--operation-id", "cf-op-001",
            "--remark", "deposit",
            "--apply", "--confirm", "--json",
        ],
        env=env,
    )
    assert cf_replay.returncode == 0
    assert json.loads(cf_replay.stdout)["data"]["replayed"] is True
    assert json.loads(cf_replay.stdout)["data"]["record_id"] == cf_record_id

    # Foreign USD cash-flow create with exact decimal rate
    cf_usd = _run_mino(
        [
            "cash-flow", "create",
            "--account", "acct-a",
            "--broker", "盈透",
            "--date", "2026-08-06",
            "--amount", "-100.25",
            "--currency", "USD",
            "--exchange-rate", "7.2345",
            "--rate-date", "2026-08-06",
            "--rate-source", "pboc",
            "--evidence-type", "manual_supplement",
            "--operation-id", "cf-op-usd-001",
            "--apply", "--confirm", "--json",
        ],
        env=env,
    )
    assert cf_usd.returncode == 0, cf_usd.stderr
    usd_data = json.loads(cf_usd.stdout)["data"]
    assert usd_data["fx_status"] == "confirmed"
    assert usd_data["exchange_rate"] == "7.2345"
    usd_rid = usd_data["record_id"]

    # confirm-fx cross-account denied, valid account idempotent confirm succeeds
    fx_wrong = _run_mino(
        [
            "cash-flow", "confirm-fx",
            "--account", "acct-b",
            "--record-id", usd_rid,
            "--exchange-rate", "7.2345",
            "--rate-date", "2026-08-06",
            "--rate-source", "pboc",
            "--json",
        ],
        env=env,
    )
    assert fx_wrong.returncode != 0
    assert json.loads(fx_wrong.stdout)["error"]["code"] == "CASH_FLOW_NOT_FOUND"

    fx_ok = _run_mino(
        [
            "cash-flow", "confirm-fx",
            "--account", "acct-a",
            "--record-id", usd_rid,
            "--exchange-rate", "7.2345",
            "--rate-date", "2026-08-06",
            "--rate-source", "pboc",
            "--apply", "--confirm", "--json",
        ],
        env=env,
    )
    assert fx_ok.returncode == 0
    assert json.loads(fx_ok.stdout)["data"]["applied"] is True

    # cash-flow list & get with direction filter
    cf_list_in = _run_mino(["cash-flow", "list", "--account", "acct-a", "--direction", "in", "--json"], env=env)
    assert cf_list_in.returncode == 0
    assert json.loads(cf_list_in.stdout)["data"]["count"] == 1
    assert json.loads(cf_list_in.stdout)["data"]["flows"][0]["record_id"] == cf_record_id

    cf_get_wrong = _run_mino(["cash-flow", "get", "--account", "acct-b", "--record-id", cf_record_id, "--json"], env=env)
    assert cf_get_wrong.returncode != 0
    assert json.loads(cf_get_wrong.stdout)["error"]["code"] == "CASH_FLOW_NOT_FOUND"

    # 4. cash-flow effect show / preview / confirm with account ownership & confirmation guard
    eff_wrong = _run_mino(
        ["cash-flow", "effect", "show", "--account", "acct-b", "--effect-id", effect_id, "--json"],
        env=env,
    )
    assert eff_wrong.returncode != 0
    assert json.loads(eff_wrong.stdout)["error"]["code"] == "EFFECT_NOT_FOUND"

    eff_prev = _run_mino(
        [
            "cash-flow", "effect", "preview",
            "--account", "acct-a",
            "--effect-id", effect_id,
            "--action", "apply_delta",
            "--json",
        ],
        env=env,
    )
    assert eff_prev.returncode == 0, eff_prev.stderr
    ep_data = json.loads(eff_prev.stdout)["data"]
    assert ep_data["status"] == "previewed"
    preview_hash = ep_data["preview_hash"]
    assert preview_hash

    eff_no_confirm = _run_mino(
        [
            "cash-flow", "effect", "confirm",
            "--account", "acct-a",
            "--effect-id", effect_id,
            "--action", "apply_delta",
            "--preview-hash", preview_hash,
            "--json",
        ],
        env=env,
    )
    assert eff_no_confirm.returncode != 0
    assert json.loads(eff_no_confirm.stdout)["error"]["code"] == "CONFIRMATION_REQUIRED"

    eff_confirm = _run_mino(
        [
            "cash-flow", "effect", "confirm",
            "--account", "acct-a",
            "--effect-id", effect_id,
            "--action", "apply_delta",
            "--preview-hash", preview_hash,
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert eff_confirm.returncode == 0, eff_confirm.stderr
    assert json.loads(eff_confirm.stdout)["data"]["applied"] is True

    # Verify CNY-CASH increased by 2500.50 -> 12501.00
    bal_after = _run_mino(["cash", "balance", "--account", "acct-a", "--currency", "CNY", "--json"], env=env)
    assert json.loads(bal_after.stdout)["data"]["totals_by_currency"]["CNY"]["cash"] == "12501"


# ========== 4. Valuation (Overview, Allocation, Detail, Historical --as-of, Negative Exposure, Missing Prices) ==========


def test_valuation_overview_allocation_detail_and_historical_as_of(tmp_path: Path):
    _, storage, env = _init_offline_env(tmp_path)

    # Seed current holdings including cash, stock, and a short option (negative exposure!)
    _seed_holding(
        storage,
        record_id="hld_a_cash",
        account="acct-a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="50000",
        currency="CNY",
        asset_class="现金",
    )
    _seed_holding(
        storage,
        record_id="hld_a_stock",
        account="acct-a",
        broker="盈透",
        asset_id="AAPL",
        asset_name="Apple",
        asset_type="us_stock",
        quantity="10",
        currency="USD",
        asset_class="美国资产",
    )
    _seed_holding(
        storage,
        record_id="hld_a_short_opt",
        account="acct-a",
        broker="盈透",
        asset_id="AAPL-20260918-200P",
        asset_name="AAPL Put",
        asset_type="option",
        quantity="-2",
        contract_multiplier=100,
        currency="USD",
        asset_class="美国资产",
    )
    _seed_holding(
        storage,
        record_id="hld_b_cash",
        account="acct-b",
        broker="华泰",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="20000",
        currency="CNY",
        asset_class="现金",
    )

    # Cache FX and prices in SQLite data_dir (offline)
    storage.save_price(PriceCache(asset_id="USDCNY", price=7.0, cny_price=7.0, currency="CNY", source="cached_fx"))
    storage.save_price(PriceCache(asset_id="AAPL", price=200.0, currency="USD", cny_price=1400.0, source="cached_quote"))
    storage.save_price(PriceCache(asset_id="AAPL-20260918-200P", price=5.0, currency="USD", cny_price=35.0, source="cached_quote"))
    storage._local_price_cache.flush()

    # Expected acct-a total: 50000 (cash) + 10*200*7 (14000) + (-2)*5*7*100 (-7000) = 57000.00
    _seed_nav(
        storage,
        account="acct-a",
        nav_date=date(2026, 8, 1),
        total_value="40000.00",
        shares="40000.00",
        nav="1.000000",
        pnl="100.00",
    )
    _seed_snapshot(
        storage,
        account="acct-a",
        as_of="2026-08-01",
        broker="盈透",
        asset_id="AAPL",
        asset_name="Apple",
        quantity="10",
        currency="USD",
        price="100",
        cny_price="700",
        market_value_cny="7000.00",
    )
    _seed_snapshot(
        storage,
        account="acct-a",
        as_of="2026-08-01",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        quantity="33000",
        currency="CNY",
        price="1",
        cny_price="1",
        market_value_cny="33000.00",
    )

    # 1. Single-account current offline overview
    ov_a = _run_mino(["valuation", "overview", "--account", "acct-a", "--offline-only", "--json"], env=env)
    assert ov_a.returncode == 0, ov_a.stderr
    ov_env = json.loads(ov_a.stdout)
    assert ov_env["status"] == "ok"
    assert ov_env["data"]["total_assets"] == "57000.00"
    assert ov_env["data"]["cash"] == "50000.00"
    assert ov_env["data"]["nav_per_unit"] == "1.000000"
    assert ov_env["data"]["composite_nav_supported"] is False

    # 2. Multi-account/group overview NEVER sums or averages composite NAV
    ov_grp = _run_mino(["valuation", "overview", "--group", "grp-core", "--offline-only", "--json"], env=env)
    assert ov_grp.returncode == 0
    og_data = json.loads(ov_grp.stdout)["data"]
    assert og_data["total_assets"] == "77000.00"
    assert og_data["nav_per_unit"] is None
    assert og_data["daily_pnl"] is None
    assert og_data["composite_nav_supported"] is False

    # 3. Historical --as-of reads persisted 2026-08-01 snapshot (AAPL @ 100, NOT today's 200!)
    ov_hist = _run_mino(["valuation", "overview", "--account", "acct-a", "--as-of", "2026-08-01", "--json"], env=env)
    assert ov_hist.returncode == 0
    assert json.loads(ov_hist.stdout)["data"]["total_assets"] == "40000.00"
    dt_hist = _run_mino(["valuation", "detail", "--account", "acct-a", "--as-of", "2026-08-01", "--json"], env=env)
    hist_by_aid = {r["asset_id"]: r for r in json.loads(dt_hist.stdout)["data"]["rows"]}
    assert hist_by_aid["AAPL"]["price"] == "100"
    assert hist_by_aid["AAPL"]["market_value"] == "7000.00"

    # 4. Allocation preserves negative exposure, keeps net total_assets denominator when --no-include-cash, and supports --top-n
    alloc = _run_mino(
        [
            "valuation", "allocation",
            "--account", "acct-a",
            "--group-by", "asset",
            "--no-include-cash",
            "--offline-only",
            "--json",
        ],
        env=env,
    )
    assert alloc.returncode == 0
    al_data = json.loads(alloc.stdout)["data"]
    assert al_data["denominator"] == "57000.00"  # net portfolio assets INCLUDING cash
    rows_by_key = {r["key"]: r for r in al_data["rows"]}
    assert "CNY-CASH" not in rows_by_key
    assert rows_by_key["AAPL-20260918-200P"]["market_value"] == "-7000.00"
    assert Decimal(rows_by_key["AAPL-20260918-200P"]["weight"]) < 0

    alloc_top = _run_mino(
        ["valuation", "allocation", "--account", "acct-a", "--group-by", "asset", "--top-n", "2", "--offline-only", "--json"],
        env=env,
    )
    at_data = json.loads(alloc_top.stdout)["data"]
    assert len(at_data["rows"]) == 2
    assert at_data["remainder"]["count"] == 1
    assert at_data["remainder"]["market_value"] == "-7000.00"

    # 5. Missing price asset produces status="partial", total_assets=null, listed in missing_assets[]
    _seed_holding(
        storage,
        record_id="hld_a_unpriced",
        account="acct-a",
        broker="盈透",
        asset_id="UNPRICED",
        asset_name="Unpriced Corp",
        asset_type="us_stock",
        quantity="5",
        currency="USD",
    )
    ov_partial = _run_mino(["valuation", "overview", "--account", "acct-a", "--offline-only", "--json"], env=env)
    assert ov_partial.returncode == 0
    op_env = json.loads(ov_partial.stdout)
    assert op_env["status"] == "partial"
    assert op_env["data"]["total_assets"] is None
    assert any(m["asset_id"] == "UNPRICED" for m in op_env["data"]["missing_assets"])


# ========== 5. Performance (NAV, Return, Drawdown, Evidence-Gated Attribution) ==========


def test_performance_return_empty_ledger_is_unavailable(tmp_path: Path):
    _, _, env = _init_offline_env(tmp_path)
    result = _run_mino(
        ["performance", "return", "--account", "acct-a", "--from", "2026-07-01", "--to", "2026-07-31", "--json"],
        env=env,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["success"] is True
    assert payload["status"] == "unavailable"
    assert any(gap["code"] == "NAV_HISTORY_EMPTY" for gap in payload["data"]["gaps"])
    for metric in ("opening_assets", "closing_assets", "pnl", "return_rate", "max_drawdown"):
        assert payload["data"][metric] is None


def test_performance_nav_return_drawdown_and_honest_attribution(tmp_path: Path):
    _, storage, env = _init_offline_env(tmp_path)

    # Seed NAV series across two months with a clear peak -> trough -> recovery
    _seed_nav(storage, account="acct-a", nav_date=date(2026, 6, 30), total_value="100000.00", shares="100000.00", nav="1.000000")
    _seed_nav(storage, account="acct-a", nav_date=date(2026, 7, 15), total_value="120000.00", shares="100000.00", nav="1.200000")
    _seed_nav(storage, account="acct-a", nav_date=date(2026, 7, 31), total_value="96000.00", shares="100000.00", nav="0.960000")
    # External deposit of 10000 on 2026-08-05, closing assets 136000 on 2026-08-10, nav recovers to 1.25
    cf_seed = _run_mino(
        [
            "cash-flow", "create",
            "--account", "acct-a",
            "--broker", "盈透",
            "--date", "2026-08-05",
            "--amount", "10000.00",
            "--currency", "CNY",
            "--operation-id", "cf-perf-seed-01",
            "--apply", "--confirm", "--json",
        ],
        env=env,
    )
    assert cf_seed.returncode == 0, cf_seed.stderr
    _seed_nav(storage, account="acct-a", nav_date=date(2026, 8, 10), total_value="136000.00", shares="108800.00", nav="1.250000")

    # 1. performance nav (monthly takes last valid point per month, never fabricates weekends)
    nav_m = _run_mino(["performance", "nav", "--account", "acct-a", "--frequency", "monthly", "--json"], env=env)
    assert nav_m.returncode == 0, nav_m.stderr
    nm_data = json.loads(nav_m.stdout)["data"]
    assert [p["date"] for p in nm_data["points"]] == ["2026-06-30", "2026-07-31", "2026-08-10"]

    # 2. performance return over [2026-07-01, 2026-08-10]:
    #    anchor=2026-06-30 (100000, nav=1.0), end=2026-08-10 (136000, nav=1.25), flow=10000 -> pnl=26000, return=0.25
    ret_res = _run_mino(
        ["performance", "return", "--account", "acct-a", "--from", "2026-07-01", "--to", "2026-08-10", "--json"],
        env=env,
    )
    assert ret_res.returncode == 0, ret_res.stderr
    rdata = json.loads(ret_res.stdout)["data"]
    assert rdata["anchor_date"] == "2026-06-30"
    assert rdata["end_date"] == "2026-08-10"
    assert rdata["opening_assets"] == "100000.00"
    assert rdata["net_external_flow"] == "10000.00"
    assert rdata["closing_assets"] == "136000.00"
    assert rdata["pnl"] == "26000.00"
    assert rdata["return_rate"] == "0.250000"
    assert rdata["max_drawdown"] == "0.200000"  # (1.20 - 0.96) / 1.20 = 0.20
    assert rdata["peak_date"] == "2026-07-15"
    assert rdata["trough_date"] == "2026-07-31"

    # Missing anchor (requested window starts before any NAV exists) -> unavailable, null metrics
    ret_missing = _run_mino(
        ["performance", "return", "--account", "acct-a", "--from", "2026-01-01", "--to", "2026-07-31", "--json"],
        env=env,
    )
    assert ret_missing.returncode == 0
    rm_env = json.loads(ret_missing.stdout)
    assert rm_env["status"] == "unavailable"
    assert rm_env["data"]["pnl"] is None
    assert rm_env["data"]["return_rate"] is None

    # 3. performance drawdown
    dd_res = _run_mino(["performance", "drawdown", "--account", "acct-a", "--json"], env=env)
    assert dd_res.returncode == 0
    dd_data = json.loads(dd_res.stdout)["data"]
    assert dd_data["max_drawdown"] == "0.200000"
    assert dd_data["peak_date"] == "2026-07-15"
    assert dd_data["trough_date"] == "2026-07-31"
    assert dd_data["recovery_date"] == "2026-08-10"
    assert dd_data["current_drawdown"] == "0.000000"
    assert dd_data["points_evaluated"] == 4

    # 4. performance attribution: MUST return unavailable + unexplained == pnl + empty contributions (never guess!)
    attr_res = _run_mino(
        [
            "performance", "attribution",
            "--account", "acct-a",
            "--from", "2026-07-01",
            "--to", "2026-08-10",
            "--group-by", "asset",
            "--json",
        ],
        env=env,
    )
    assert attr_res.returncode == 0
    attr_env = json.loads(attr_res.stdout)
    assert attr_env["status"] == "unavailable"
    assert attr_env["data"]["pnl"] == "26000.00"
    assert attr_env["data"]["unexplained"] == "26000.00"
    assert attr_env["data"]["contributions"] == []
    assert attr_env["data"]["coverage"]["sufficient"] is False
    assert set(attr_env["data"]["coverage"]["missing_evidence"]) >= {"transactions", "dividends", "fees", "fx_lots"}


# ========== 6. Snapshot (List Isolation, No Price Backfill, Compare with Alias Unmatched) ==========


def test_snapshot_list_get_and_compare_with_alias_unmatched(tmp_path: Path):
    _, storage, env = _init_offline_env(tmp_path)

    # Also commit a manual batch holding import so batch_snapshot_operations has a row:
    # snapshot list MUST NOT mix batch_snapshot_operations into holdings_snapshot!
    imp_file = tmp_path / "imp.json"
    imp_file.write_text(
        json.dumps([{"asset_id": "MSFT", "asset_name": "Microsoft", "asset_type": "us_stock", "quantity": "1", "currency": "USD"}]),
        encoding="utf-8",
    )
    imp_p = _run_mino(
        [
            "holding", "import",
            "--account", "acct-a",
            "--broker", "盈透",
            "--snapshot-as-of", "2026-08-09",
            "--operation-id", "op-snap-isolation",
            "--file", str(imp_file),
            "--json",
        ],
        env=env,
    )
    assert imp_p.returncode == 0
    ph = json.loads(imp_p.stdout)["data"]["preview_hash"]
    imp_c = _run_mino(
        [
            "holding", "import",
            "--account", "acct-a",
            "--broker", "盈透",
            "--snapshot-as-of", "2026-08-09",
            "--operation-id", "op-snap-isolation",
            "--file", str(imp_file),
            "--apply", "--confirm", "--preview-hash", ph,
            "--json",
        ],
        env=env,
    )
    assert imp_c.returncode == 0

    # Seed two persisted historical holdings_snapshot dates (with a 700.HK vs 00700 alias difference!)
    _seed_snapshot(storage, account="acct-a", as_of="2026-07-31", broker="盈透", asset_id="AAPL", asset_name="Apple", quantity="10", currency="USD", price="180", cny_price="1260", market_value_cny="12600.00")
    _seed_snapshot(storage, account="acct-a", as_of="2026-07-31", broker="盈透", asset_id="OLD1", asset_name="Old Co", quantity="5", currency="USD", price="10", cny_price="70", market_value_cny="350.00")
    _seed_snapshot(storage, account="acct-a", as_of="2026-07-31", broker="盈透", asset_id="700.HK", asset_name="Tencent", quantity="100", currency="HKD", price="300", cny_price="270", market_value_cny="27000.00")

    _seed_snapshot(storage, account="acct-a", as_of="2026-08-01", broker="盈透", asset_id="AAPL", asset_name="Apple", quantity="15", currency="USD", price="190", cny_price="1330", market_value_cny="19950.00")
    _seed_snapshot(storage, account="acct-a", as_of="2026-08-01", broker="盈透", asset_id="NEW1", asset_name="New Co", quantity="8", currency="USD", price="20", cny_price="140", market_value_cny="1120.00")
    _seed_snapshot(storage, account="acct-a", as_of="2026-08-01", broker="盈透", asset_id="00700", asset_name="Tencent", quantity="100", currency="HKD", price="310", cny_price="279", market_value_cny="27900.00")

    # Change live price cache for AAPL to 999 to verify snapshot get NEVER backfills today's price
    storage.save_price(PriceCache(asset_id="AAPL", price=999.0, currency="USD", cny_price=6993.0, source="live"))

    # 1. snapshot list must ONLY contain 2026-08-01 and 2026-07-31 (NOT 2026-08-09 import receipt!)
    s_list = _run_mino(["snapshot", "list", "--account", "acct-a", "--json"], env=env)
    assert s_list.returncode == 0
    s_dates = [s["date"] for s in json.loads(s_list.stdout)["data"]["snapshots"]]
    assert s_dates == ["2026-08-01", "2026-07-31"]

    # 2. snapshot get preserves historical price=180 (not live 999)
    s_get = _run_mino(["snapshot", "get", "--account", "acct-a", "--snapshot-id", "2026-07-31", "--json"], env=env)
    assert s_get.returncode == 0
    by_aid = {h["asset_id"]: h for h in json.loads(s_get.stdout)["data"]["holdings"]}
    assert by_aid["AAPL"]["price"] == "180"
    assert by_aid["AAPL"]["fx_rate"] == "7"
    assert by_aid["AAPL"]["market_value"] == "12600.00"

    # 3. snapshot compare: added=[NEW1], removed=[OLD1], changed=[AAPL], unmatched=[700.HK vs 00700 alias]
    s_cmp = _run_mino(
        ["snapshot", "compare", "--account", "acct-a", "--before", "2026-07-31", "--after", "2026-08-01", "--json"],
        env=env,
    )
    assert s_cmp.returncode == 0
    cmp_data = json.loads(s_cmp.stdout)["data"]
    assert [r["asset_id"] for r in cmp_data["added"]] == ["NEW1"]
    assert [r["asset_id"] for r in cmp_data["removed"]] == ["OLD1"]
    assert len(cmp_data["changed"]) == 1
    assert cmp_data["changed"][0]["asset_id"] == "AAPL"
    assert cmp_data["changed"][0]["delta_qty"] == "5"
    assert cmp_data["changed"][0]["delta_value"] == "7350.00"
    assert any(u["reason"] == "asset_id_alias_mismatch" for u in cmp_data["unmatched"])


# ========== 7. Quality (Pure Read-Only) & Sync (Guards, Admission, Read-Only Status) ==========


def test_quality_readonly_and_sync_admission_and_status(tmp_path: Path):
    data_dir, storage, env = _init_offline_env(tmp_path, futu_accounts=("acct-a",))
    seq_0 = storage.get_write_seq()

    # 1. quality status & check: strictly read-only, zero DB/artifact creation
    q_st = _run_mino(["quality", "status", "--all", "--domains", "holdings,nav,cash_flows", "--json"], env=env)
    assert q_st.returncode == 0, q_st.stderr
    q_data = json.loads(q_st.stdout)["data"]
    assert q_data["read_only"] is True
    assert q_data["domains"] == ["holdings", "nav", "cash_flows"]
    assert len(q_data["checks"]) == 6  # 2 accounts x 3 domains
    assert storage.get_write_seq() == seq_0
    assert not (data_dir / "pm_operation_state.sqlite3").exists()
    assert not (data_dir / "cash_flow_effects.sqlite3").exists()

    q_ck = _run_mino(["quality", "check", "--account", "acct-a", "--json"], env=env)
    assert q_ck.returncode == 0, q_ck.stderr
    qc_data = json.loads(q_ck.stdout)["data"]
    assert qc_data["read_only"] is True
    assert qc_data["storage"]["readable"] is True
    assert qc_data["storage"]["quick_check"] == "ok"
    assert not (data_dir / "pm_operation_state.sqlite3").exists()

    # 2. sync status BEFORE pm_operation_state.sqlite3 exists -> SYNC_REQUEST_NOT_FOUND & zero file creation
    st_missing = _run_mino(
        ["sync", "status", "--account", "acct-a", "--request-id", "req-001", "--json"],
        env=env,
    )
    assert st_missing.returncode != 0
    assert json.loads(st_missing.stdout)["error"]["code"] == "SYNC_REQUEST_NOT_FOUND"
    assert not (data_dir / "pm_operation_state.sqlite3").exists()

    # 3. sync run guards: non-Futu broker blocked, unconfigured account blocked, allow-empty blocked
    s_non_futu = _run_mino(
        ["sync", "run", "--account", "acct-a", "--broker", "盈透", "--request-id", "req-001", "--json"],
        env=env,
    )
    assert s_non_futu.returncode != 0
    assert json.loads(s_non_futu.stdout)["error"]["code"] == "UNSUPPORTED_SYNC_BROKER"

    s_unconf = _run_mino(
        ["sync", "run", "--account", "acct-b", "--broker", "富途", "--request-id", "req-001", "--json"],
        env=env,
    )
    assert s_unconf.returncode != 0
    assert json.loads(s_unconf.stdout)["error"]["code"] == "FUTU_PROFILE_NOT_CONFIGURED"

    s_empty_flag = _run_mino(
        [
            "sync", "run",
            "--account", "acct-a",
            "--broker", "富途",
            "--request-id", "req-001",
            "--allow-empty-stock-snapshot",
            "--json",
        ],
        env=env,
    )
    assert s_empty_flag.returncode != 0
    assert json.loads(s_empty_flag.stdout)["error"]["code"] == "EMPTY_SNAPSHOT_OVERWRITE_FORBIDDEN"

    # 4. sync run preview: zero writes, does NOT create pm_operation_state.sqlite3
    s_prev = _run_mino(
        ["sync", "run", "--account", "acct-a", "--broker", "富途", "--request-id", "req-001", "--json"],
        env=env,
    )
    assert s_prev.returncode == 0
    sp_data = json.loads(s_prev.stdout)["data"]
    assert sp_data["dry_run"] is True
    assert sp_data["status"] == "preview"
    assert not (data_dir / "pm_operation_state.sqlite3").exists()

    # --apply without --confirm -> blocked
    s_no_conf = _run_mino(
        ["sync", "run", "--account", "acct-a", "--broker", "富途", "--request-id", "req-001", "--apply", "--json"],
        env=env,
    )
    assert s_no_conf.returncode != 0
    assert json.loads(s_no_conf.stdout)["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert not (data_dir / "pm_operation_state.sqlite3").exists()

    # --apply --confirm -> durable admission succeeds
    s_ok = _run_mino(
        ["sync", "run", "--account", "acct-a", "--broker", "富途", "--request-id", "req-001", "--apply", "--confirm", "--json"],
        env=env,
    )
    assert s_ok.returncode == 0, s_ok.stderr
    assert json.loads(s_ok.stdout)["data"]["status"] == "accepted"

    # 5. sync status reads queued admission cleanly
    st_queued = _run_mino(
        ["sync", "status", "--account", "acct-a", "--request-id", "req-001", "--json"],
        env=env,
    )
    assert st_queued.returncode == 0, st_queued.stderr
    sq_data = json.loads(st_queued.stdout)["data"]
    assert sq_data["status"] == "queued"
    assert sq_data["verified"] is False
    assert sq_data["errors"] == []

    # Simulate worker claim & settlement and verify succeeded status
    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3")
    claimed = op_store.claim_futu_refresh()
    assert claimed is not None and claimed["request_id"] == "req-001"
    op_store.settle_futu_refresh(
        account="acct-a",
        request_id="req-001",
        result={"success": True, "verified": True, "created": 1, "updated": 2, "zeroed": 0},
    )
    st_done = _run_mino(
        ["sync", "status", "--account", "acct-a", "--request-id", "req-001", "--json"],
        env=env,
    )
    assert st_done.returncode == 0, st_done.stderr
    sd_data = json.loads(st_done.stdout)["data"]
    assert sd_data["status"] == "succeeded"
    assert sd_data["verified"] is True
    assert sd_data["changed_counts"] == {"created": 1, "updated": 2, "zeroed": 0}


# ========== 8. Offline Calendar Regression: Zero OpenD Calls & Cross-Holiday Honesty ==========


def test_offline_calendar_blocks_opend_and_handles_cross_holiday_honestly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    data_dir, storage, env = _init_offline_env(tmp_path)

    # Seed NAV across New Year's Day (2025-12-31 -> 2026-01-02; 2026-01-01 is a Thursday market holiday)
    _seed_nav(
        storage,
        account="acct-a",
        nav_date=date(2025, 12, 31),
        total_value="100000.00",
        shares="100000.00",
        nav="1.000000",
    )
    _seed_nav(
        storage,
        account="acct-a",
        nav_date=date(2026, 1, 2),
        total_value="102000.00",
        shares="100000.00",
        nav="1.020000",
    )

    # 1. Direct monkeypatch interception of BOTH BusinessCalendarService._futu_market_days
    #    AND futu/moomoo OpenQuoteContext constructors -> assert call count == 0!
    calls: list[str] = []

    def _forbidden_market_days(cls, day):
        calls.append(f"_futu_market_days:{day}")
        raise AssertionError("offline CLI must NEVER invoke BusinessCalendarService._futu_market_days")

    monkeypatch.setattr(BusinessCalendarService, "_futu_market_days", classmethod(_forbidden_market_days))

    for sdk_name in ("futu", "moomoo"):
        try:
            sdk_mod = importlib.import_module(sdk_name)
        except ImportError:
            sdk_mod = None
        if sdk_mod is not None and hasattr(sdk_mod, "OpenQuoteContext"):
            def _forbidden_quote_ctx(*_a, _name=sdk_name, **_kw):
                calls.append(f"{_name}.OpenQuoteContext")
                raise AssertionError(f"offline CLI must NEVER construct {_name}.OpenQuoteContext")

            monkeypatch.setattr(sdk_mod, "OpenQuoteContext", _forbidden_quote_ctx)

    # Point config to isolated test config without nav.holidays
    monkeypatch.setenv("PORTFOLIO_CONFIG_FILE", env["MINO_CONFIG_FILE"])
    monkeypatch.setenv("PM_DATA_DIR", env["MINO_DATA_DIR"])
    monkeypatch.setenv("PM_STORAGE_BACKEND", "sqlite")
    app_config.reload_config()

    from datetime import UTC, datetime

    svc = PortfolioService(
        storage=storage,
        now_utc_factory=lambda: datetime(2026, 1, 2, 1, 0, tzinfo=UTC),
    )

    # Run all 6 commands across the New Year holiday window (2025-12-31 .. 2026-01-02)
    # 1a. quality status/check evaluate current date (no --as-of); simulate Beijing today = 2026-01-02 09:00 CST
    import src.app.business_calendar_service as cal_mod
    monkeypatch.setattr(cal_mod, "bj_today", lambda: date(2026, 1, 2))
    _seed_nav(
        storage,
        account="acct-b",
        nav_date=date(2025, 12, 31),
        total_value="50000.00",
        shares="50000.00",
        nav="1.000000",
    )

    # Legacy --as-of must be explicitly rejected (never silently ignored)
    rc_asof = cli_main(["quality", "status", "--account", "acct-b", "--as-of", "2026-01-02", "--json"], service=svc)
    asof_out = json.loads(capsys.readouterr().out)
    assert rc_asof == 2
    assert asof_out["error"]["code"] == "UNSUPPORTED_OPTION"

    rc_qs = cli_main(["quality", "status", "--account", "acct-b", "--json"], service=svc)
    qs_out = json.loads(capsys.readouterr().out)
    assert rc_qs == 0
    assert qs_out["data"]["calendar_basis"] == "static_exchange_calendar"
    assert qs_out["data"]["calendar_verified"] is True
    assert qs_out["meta"]["calendar_verified"] is True
    assert qs_out["data"]["expected_nav_date"] == "2025-12-31"
    nav_check = next(c for c in qs_out["data"]["checks"] if c["domain"] == "nav")
    assert nav_check["blockers"] == []
    assert nav_check["status"] == "ok"
    assert nav_check["gaps"] == []
    assert qs_out["warnings"] == []

    rc_qc = cli_main(["quality", "check", "--account", "acct-b", "--json"], service=svc)
    qc_out = json.loads(capsys.readouterr().out)
    assert rc_qc == 0
    assert qc_out["data"]["blockers"] == []
    assert qc_out["data"]["calendar_basis"] == "static_exchange_calendar"
    assert qc_out["data"]["calendar_verified"] is True

    # 1b. performance nav / return / drawdown / attribution across 2025-12-31 .. 2026-01-02
    #     2026-01-01 is closed across CN/HK/US in the static calendar -> ZERO gaps!
    rc_pn = cli_main(["performance", "nav", "--account", "acct-a", "--from", "2025-12-31", "--to", "2026-01-02", "--json"], service=svc)
    pn_out = json.loads(capsys.readouterr().out)
    assert rc_pn == 0
    assert pn_out["status"] == "ok"
    assert pn_out["data"]["calendar_basis"] == "static_exchange_calendar"
    assert pn_out["data"]["calendar_verified"] is True
    assert pn_out["meta"]["calendar_verified"] is True
    assert pn_out["data"]["gaps"] == []

    rc_pr = cli_main(["performance", "return", "--account", "acct-a", "--from", "2026-01-01", "--to", "2026-01-02", "--json"], service=svc)
    pr_out = json.loads(capsys.readouterr().out)
    assert rc_pr == 0
    assert pr_out["status"] == "ok"
    assert pr_out["data"]["pnl"] == "2000.00"
    assert pr_out["data"]["return_rate"] == "0.020000"
    assert pr_out["data"]["gaps"] == []

    rc_pd = cli_main(["performance", "drawdown", "--account", "acct-a", "--from", "2025-12-31", "--to", "2026-01-02", "--json"], service=svc)
    pd_out = json.loads(capsys.readouterr().out)
    assert rc_pd == 0
    assert pd_out["status"] == "ok"

    rc_pa = cli_main(["performance", "attribution", "--account", "acct-a", "--from", "2026-01-01", "--to", "2026-01-02", "--group-by", "asset", "--json"], service=svc)
    pa_out = json.loads(capsys.readouterr().out)
    assert rc_pa == 0
    assert pa_out["status"] == "unavailable"  # attribution still honestly unavailable without trade/dividend/fee/fx_lots

    assert calls == [], f"Unexpected OpenD calendar calls: {calls}"

    # 2. Legacy nav.holidays in config.yaml is ignored (cannot exempt open US/HK days or crash offline CLI)
    cfg_path = Path(env["MINO_CONFIG_FILE"])
    cfg_path.write_text(
        cfg_path.read_text(encoding="utf-8") + "nav:\n  holidays:\n    - '2026-01-02'\n",
        encoding="utf-8",
    )
    app_config.reload_config()

    rc_qs_hol = cli_main(["quality", "status", "--account", "acct-b", "--json"], service=svc)
    qs_hol = json.loads(capsys.readouterr().out)
    assert rc_qs_hol == 0
    assert qs_hol["data"]["calendar_basis"] == "static_exchange_calendar"
    assert qs_hol["data"]["calendar_verified"] is True
    nav_check_hol = next(c for c in qs_hol["data"]["checks"] if c["domain"] == "nav")
    assert nav_check_hol["gaps"] == []
    assert qs_hol["warnings"] == []

    rc_pn_hol = cli_main(["performance", "nav", "--account", "acct-a", "--from", "2025-12-31", "--to", "2026-01-02", "--json"], service=svc)
    pn_hol = json.loads(capsys.readouterr().out)
    assert rc_pn_hol == 0
    assert pn_hol["data"]["calendar_basis"] == "static_exchange_calendar"
    assert pn_hol["data"]["calendar_verified"] is True
    assert pn_hol["data"]["gaps"] == []
    assert calls == []

    # 3. Subprocess check with unreachable FUTU_OPEND_PORT=1 completes in seconds with zero DB creation
    env_unreachable = {**env, "FUTU_OPEND_HOST": "127.0.0.1", "FUTU_OPEND_PORT": "1"}
    t0 = time.monotonic()
    sub_qs = _run_mino(["quality", "status", "--all", "--json"], env=env_unreachable, timeout=15)
    sub_qc = _run_mino(["quality", "check", "--all", "--json"], env=env_unreachable, timeout=15)
    elapsed = time.monotonic() - t0
    assert sub_qs.returncode == 0, sub_qs.stderr
    assert sub_qc.returncode == 0, sub_qc.stderr
    assert elapsed < 15.0
    assert not (data_dir / "pm_operation_state.sqlite3").exists()
    assert not (data_dir / "cash_flow_effects.sqlite3").exists()
