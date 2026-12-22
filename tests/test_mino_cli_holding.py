"""Offline end-to-end tests for Mino CLI core infrastructure and `mino holding`."""
from __future__ import annotations

import argparse
import csv
from datetime import date
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import subprocess
from typing import Any, Optional

import pytest

from src.cli.main import main as cli_main
from src.cli.runtime import CliError
from src.cli.scope import resolve_time_scope
from src.service.application import PortfolioService
from src.storage.sqlite.storage import SqliteStorage


REPO_ROOT = Path(__file__).resolve().parents[1]
MINO_BIN = REPO_ROOT / "mino"


def _init_offline_env(tmp_path: Path) -> tuple[Path, SqliteStorage, dict[str, str]]:
    data_dir = tmp_path / "mino_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "portfolio.sqlite3"
    cfg_path = tmp_path / "mino_test_config.yaml"
    cfg_path.write_text(
        f"storage:\n  backend: sqlite\n  sqlite:\n    path: {db_path}\ndata:\n  dir: {data_dir}\n",
        encoding="utf-8",
    )

    storage = SqliteStorage(
        db_path=db_path,
        data_dir=data_dir,
        auto_initialize=True,
    )
    storage.accounts.create_account(account_id="alice", display_name="Alice")
    storage.accounts.create_account(account_id="bob", display_name="Bob")
    storage.groups.create_group(
        group_id="family",
        name="Family",
        account_ids=["alice", "bob"],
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


def _insert_futu_sync_holding(storage: SqliteStorage, *, account: str = "alice") -> str:
    record_id = "hld_futu_direct_001"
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
                ?, ?, '富途', 'NVDA', 'NVIDIA', 'us_stock',
                '50', '120.5', NULL, 'USD',
                '美国资产', '半导体', '[]', 'futu_sync',
                '2026-08-01T00:00:00Z', NULL,
                NULL, NULL,
                1, '2026-08-01 08:00:00', '2026-08-01 08:00:00',
                '2026-08-01T00:00:00Z', '2026-08-01T00:00:00Z', NULL
            )
            """,
            (record_id, account),
        )
    return record_id


# ========== 1. Help, Version, Schema, and Format Conflict ==========


def test_mino_help_version_and_schemas(tmp_path: Path):
    _, _, env = _init_offline_env(tmp_path)

    res_help = _run_mino(["--help"], env=env)
    assert res_help.returncode == 0
    assert "holding" in res_help.stdout

    expected_version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    res_ver = _run_mino(["--version"], env=env)
    assert res_ver.returncode == 0
    assert res_ver.stdout.strip() == f"mino {expected_version}"

    # Root --schema
    res_root = _run_mino(["--schema"], env=env)
    assert res_root.returncode == 0
    root_schema = json.loads(res_root.stdout)
    assert root_schema["cli"] == "mino"
    assert root_schema["version"] == expected_version
    assert "envelope_schema" in root_schema
    assert "holding" in root_schema["resources"]
    assert set(root_schema["resources"]["holding"]["actions"].keys()) == {
        "list",
        "get",
        "create",
        "update",
        "delete",
        "import",
        "import-status",
    }

    # Resource --schema
    res_holding = _run_mino(["holding", "--schema"], env=env)
    assert res_holding.returncode == 0
    holding_schema = json.loads(res_holding.stdout)
    assert holding_schema["command"] == "mino holding"
    assert set(holding_schema["commands"].keys()) == {
        "list",
        "get",
        "create",
        "update",
        "delete",
        "import",
        "import-status",
    }

    # Action --schema (must not complain about missing required flags)
    res_import = _run_mino(["holding", "import", "--schema"], env=env)
    assert res_import.returncode == 0
    import_schema = json.loads(res_import.stdout)
    assert import_schema["command"] == "mino holding import"
    assert import_schema["mutating"] is True
    assert import_schema["requires_confirmation"] is True
    params_by_name = {p["name"]: p for p in import_schema["parameters"]}
    assert params_by_name["operation_id"]["required"] is True
    assert params_by_name["zero_missing_in_broker"]["default"] is False
    assert params_by_name["input_format"]["enum"] == ["auto", "json", "csv"]
    assert "response_schema" in import_schema
    assert len(import_schema["examples"]) >= 1

    # Unknown resource for --schema
    res_unknown = _run_mino(["nonexistent", "--schema"], env=env)
    assert res_unknown.returncode == 2
    err_payload = json.loads(res_unknown.stdout)
    assert err_payload["success"] is False
    assert err_payload["error"]["code"] == "UNKNOWN_COMMAND"

    # Format conflict (--json + --format csv)
    res_conflict = _run_mino(["holding", "list", "--json", "--format", "csv"], env=env)
    assert res_conflict.returncode == 2
    conflict_payload = json.loads(res_conflict.stdout)
    assert conflict_payload["success"] is False
    assert conflict_payload["error"]["code"] == "FORMAT_CONFLICT"


# ========== 2. End-to-End Import Flow (JSON file, CSV file, stdin) ==========


def test_holding_import_e2e_json_guards_replay_conflict_and_status(tmp_path: Path):
    _, storage, env = _init_offline_env(tmp_path)

    # Pre-seed an existing manual holding in broker 盈透 to prove default does NOT zero missing items
    seed_res = _run_mino(
        [
            "holding",
            "create",
            "--account",
            "alice",
            "--broker",
            "盈透",
            "--asset-id",
            "MSFT",
            "--asset-name",
            "Microsoft",
            "--asset-type",
            "us_stock",
            "--quantity",
            "15",
            "--currency",
            "USD",
            "--avg-cost",
            "400.25",
            "--apply",
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert seed_res.returncode == 0
    seq_after_seed = storage.get_write_seq()

    # Prepare JSON array statement with unnormalized 700.HK -> 00700 and long decimal precision
    statement_json = tmp_path / "ibkr_statement.json"
    statement_json.write_text(
        json.dumps(
            [
                {
                    "asset_id": "700.HK",
                    "asset_name": "腾讯控股",
                    "asset_type": "hk_stock",
                    "quantity": "123.456789012345",
                    "currency": "HKD",
                    "avg_cost": "350.12345678",
                    "tag": ["core", "internet"],
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    op_id = "op-20260801-ibkr-001"
    base_import_cmd = [
        "holding",
        "import",
        "--account",
        "alice",
        "--broker",
        "盈透",
        "--snapshot-as-of",
        "2026-08-01",
        "--operation-id",
        op_id,
        "--file",
        str(statement_json),
        "--json",
    ]

    # Step 1: Preview (default) -> zero writes, normalizes 700.HK -> 00700, does NOT zero MSFT
    res_preview = _run_mino(base_import_cmd, env=env)
    assert res_preview.returncode == 0, res_preview.stderr
    preview_env = json.loads(res_preview.stdout)
    assert preview_env["version"] == "1.0"
    assert preview_env["success"] is True
    assert preview_env["status"] == "ok"
    assert preview_env["error"] is None
    pdata = preview_env["data"]
    assert pdata["dry_run"] is True
    assert pdata["applied"] is False
    assert pdata["zero_missing_in_broker"] is False
    assert pdata["normalized_asset_ids"] == [{"input": "700.HK", "asset_id": "00700"}]
    assert pdata["diff"]["create_count"] == 1
    assert pdata["diff"]["zero_count"] == 0
    assert pdata["diff"]["to_create"][0]["asset_id"] == "00700"
    assert pdata["diff"]["to_create"][0]["quantity"] == "123.456789012345"
    assert pdata["diff"]["to_create"][0]["avg_cost"] == "350.12345678"
    preview_hash = pdata["preview_hash"]
    request_digest = pdata["request_digest"]
    assert preview_hash
    assert request_digest
    assert pdata["broker_set_digest"]
    assert storage.get_write_seq() == seq_after_seed

    # Step 2a: Guard - --apply without --confirm -> blocked, zero writes
    res_no_confirm = _run_mino(
        [*base_import_cmd, "--apply", "--preview-hash", preview_hash],
        env=env,
    )
    assert res_no_confirm.returncode != 0
    err_no_confirm = json.loads(res_no_confirm.stdout)
    assert err_no_confirm["success"] is False
    assert err_no_confirm["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert storage.get_write_seq() == seq_after_seed

    # Step 2b: Guard - --apply --confirm without --preview-hash -> blocked, zero writes
    res_no_hash = _run_mino([*base_import_cmd, "--apply", "--confirm"], env=env)
    assert res_no_hash.returncode != 0
    err_no_hash = json.loads(res_no_hash.stdout)
    assert err_no_hash["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert storage.get_write_seq() == seq_after_seed

    # Step 2c: Guard - drifted / wrong --preview-hash -> SNAPSHOT_PREVIEW_STALE, zero writes
    res_bad_hash = _run_mino(
        [*base_import_cmd, "--apply", "--confirm", "--preview-hash", "0" * 64],
        env=env,
    )
    assert res_bad_hash.returncode != 0
    err_bad_hash = json.loads(res_bad_hash.stdout)
    assert err_bad_hash["error"]["code"] == "SNAPSHOT_PREVIEW_STALE"
    assert err_bad_hash["error"]["retryable"] is True
    assert storage.get_write_seq() == seq_after_seed

    # Step 2d: Guard - missing required --operation-id -> INVALID_ARGUMENTS, exit code 2
    res_no_op = _run_mino(
        [
            "holding",
            "import",
            "--account",
            "alice",
            "--broker",
            "盈透",
            "--snapshot-as-of",
            "2026-08-01",
            "--file",
            str(statement_json),
            "--json",
        ],
        env=env,
    )
    assert res_no_op.returncode == 2
    assert json.loads(res_no_op.stdout)["error"]["code"] == "INVALID_ARGUMENTS"
    assert storage.get_write_seq() == seq_after_seed

    # Step 2e: Guard - genuine broker-state drift invalidates a previously valid preview_hash
    drift_res = _run_mino(
        [
            "holding",
            "create",
            "--account",
            "alice",
            "--broker",
            "盈透",
            "--asset-id",
            "GOOG",
            "--asset-name",
            "Alphabet",
            "--asset-type",
            "us_stock",
            "--quantity",
            "2",
            "--currency",
            "USD",
            "--apply",
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert drift_res.returncode == 0
    seq_after_drift = storage.get_write_seq()

    res_drifted = _run_mino(
        [*base_import_cmd, "--apply", "--confirm", "--preview-hash", preview_hash],
        env=env,
    )
    assert res_drifted.returncode != 0
    assert json.loads(res_drifted.stdout)["error"]["code"] == "SNAPSHOT_PREVIEW_STALE"
    assert storage.get_write_seq() == seq_after_drift

    # Re-preview after drift to obtain fresh preview_hash
    res_preview2 = _run_mino(base_import_cmd, env=env)
    assert res_preview2.returncode == 0
    pdata2 = json.loads(res_preview2.stdout)["data"]
    assert pdata2["preview_hash"] != preview_hash
    preview_hash = pdata2["preview_hash"]
    seq_after_seed = seq_after_drift

    # Step 3: Commit with valid --apply --confirm --preview-hash
    res_commit = _run_mino(
        [*base_import_cmd, "--apply", "--confirm", "--preview-hash", preview_hash],
        env=env,
    )
    assert res_commit.returncode == 0, res_commit.stderr
    commit_env = json.loads(res_commit.stdout)
    assert commit_env["success"] is True
    cdata = commit_env["data"]
    assert cdata["applied"] is True
    assert cdata["import_id"].startswith("msnp_")
    assert cdata["client_operation_id"] == op_id
    assert cdata["preview_hash"] == preview_hash
    assert cdata["request_digest"] == request_digest
    assert cdata["idempotent_replay"] is False
    assert cdata["counts"] == {"created": 1, "updated": 0, "zeroed": 0, "unchanged": 0}
    commit_seq = cdata["write_seq"]
    assert commit_seq > seq_after_seed
    assert cdata["created"][0]["quantity"] == "123.456789012345"
    assert cdata["created"][0]["avg_cost"] == "350.12345678"

    # Confirm MSFT was NOT zeroed
    rows = {r["asset_id"]: r for r in storage.holdings.list_holding_decimal_rows(account="alice")}
    assert rows["MSFT"]["quantity"] == Decimal("15")
    assert rows["00700"]["quantity"] == Decimal("123.456789012345")

    # Step 4: Idempotent replay with same --operation-id, same payload, same preview_hash
    res_replay = _run_mino(
        [*base_import_cmd, "--apply", "--confirm", "--preview-hash", preview_hash],
        env=env,
    )
    assert res_replay.returncode == 0, res_replay.stderr
    replay_data = json.loads(res_replay.stdout)["data"]
    assert replay_data["idempotent_replay"] is True
    assert replay_data["import_id"] == cdata["import_id"]
    assert replay_data["write_seq"] == commit_seq
    assert storage.get_write_seq() == commit_seq

    # Step 5: Same --operation-id with modified payload -> conflict rejected, zero writes
    altered_json = tmp_path / "ibkr_statement_altered.json"
    altered_json.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "asset_id": "700.HK",
                        "asset_name": "腾讯控股",
                        "asset_type": "hk_stock",
                        "quantity": "999",
                        "currency": "HKD",
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    res_conflict = _run_mino(
        [
            "holding",
            "import",
            "--account",
            "alice",
            "--broker",
            "盈透",
            "--snapshot-as-of",
            "2026-08-01",
            "--operation-id",
            op_id,
            "--file",
            str(altered_json),
            "--apply",
            "--confirm",
            "--preview-hash",
            preview_hash,
            "--json",
        ],
        env=env,
    )
    assert res_conflict.returncode != 0
    conflict_err = json.loads(res_conflict.stdout)["error"]
    assert conflict_err["code"] == "BATCH_SNAPSHOT_OPERATION_CONFLICT"
    assert storage.get_write_seq() == commit_seq

    # Step 6: Query committed receipt via import-status
    res_status = _run_mino(
        [
            "holding",
            "import-status",
            "--account",
            "alice",
            "--operation-id",
            op_id,
            "--json",
        ],
        env=env,
    )
    assert res_status.returncode == 0, res_status.stderr
    sdata = json.loads(res_status.stdout)["data"]
    assert sdata["status"] == "committed"
    assert sdata["import_id"] == cdata["import_id"]
    assert sdata["client_operation_id"] == op_id
    assert sdata["request_digest"] == request_digest
    assert sdata["preview_hash"] == preview_hash
    assert sdata["committed_at"]
    assert sdata["counts"] == {"created": 1, "updated": 0, "zeroed": 0, "unchanged": 0}
    assert sdata["broker"] == "盈透"
    assert sdata["snapshot_as_of"] == "2026-08-01"
    assert sdata["write_seq"] == commit_seq

    # Step 7: Query non-existent operation-id (and cross-account isolation)
    res_missing = _run_mino(
        [
            "holding",
            "import-status",
            "--account",
            "alice",
            "--operation-id",
            "op-does-not-exist",
            "--json",
        ],
        env=env,
    )
    assert res_missing.returncode != 0
    missing_err = json.loads(res_missing.stdout)["error"]
    assert missing_err["code"] == "BATCH_SNAPSHOT_OPERATION_NOT_FOUND"
    assert missing_err["details"]["status"] == "not_found"
    assert "operation-id" in missing_err["details"]["hint"]

    res_wrong_acct = _run_mino(
        [
            "holding",
            "import-status",
            "--account",
            "bob",
            "--operation-id",
            op_id,
            "--json",
        ],
        env=env,
    )
    assert res_wrong_acct.returncode != 0
    assert json.loads(res_wrong_acct.stdout)["error"]["code"] == "BATCH_SNAPSHOT_OPERATION_NOT_FOUND"


def test_holding_import_csv_file_and_stdin_with_exact_decimal(tmp_path: Path):
    _, storage, env = _init_offline_env(tmp_path)

    # 1. CSV file import with exact 12-decimal quantity and 8-decimal avg_cost
    csv_file = tmp_path / "statement.csv"
    csv_file.write_text(
        "asset_id,asset_name,asset_type,quantity,currency,avg_cost,contract_multiplier,asset_class,industry,tag\n"
        "600519.SH,贵州茅台,a_stock,123.456789012345,CNY,1500.87654321,,中国资产,消费,core|baijiu\n"
        "AAPL,Apple,us_stock,10,USD,190.5,,美国资产,科技,tech\n",
        encoding="utf-8",
    )

    p_csv = _run_mino(
        [
            "holding",
            "import",
            "--account",
            "alice",
            "--broker",
            "华泰",
            "--snapshot-as-of",
            "2026-08-02",
            "--operation-id",
            "op-csv-001",
            "--file",
            str(csv_file),
            "--json",
        ],
        env=env,
    )
    assert p_csv.returncode == 0, p_csv.stderr
    p_data = json.loads(p_csv.stdout)["data"]
    assert p_data["normalized_asset_ids"] == [{"input": "600519.SH", "asset_id": "600519"}]
    assert p_data["diff"]["create_count"] == 2

    c_csv = _run_mino(
        [
            "holding",
            "import",
            "--account",
            "alice",
            "--broker",
            "华泰",
            "--snapshot-as-of",
            "2026-08-02",
            "--operation-id",
            "op-csv-001",
            "--file",
            str(csv_file),
            "--apply",
            "--confirm",
            "--preview-hash",
            p_data["preview_hash"],
            "--json",
        ],
        env=env,
    )
    assert c_csv.returncode == 0, c_csv.stderr
    created_by_id = {row["asset_id"]: row for row in json.loads(c_csv.stdout)["data"]["created"]}
    assert created_by_id["600519"]["quantity"] == "123.456789012345"
    assert created_by_id["600519"]["avg_cost"] == "1500.87654321"
    assert created_by_id["600519"]["tag"] == ["core", "baijiu"]

    # 2. Stdin JSON object {"items": [...]} with unquoted JSON number preserving exact decimal
    #    AND explicit --zero-missing-in-broker zeroes AAPL while updating 600519
    stdin_payload = (
        '{"items": [{"asset_id": "600519", "asset_name": "贵州茅台", "asset_type": "a_stock", '
        '"quantity": 123.456789012345, "currency": "CNY", "avg_cost": 1500.87654321, '
        '"asset_class": "中国资产", "industry": "消费", "tag": ["core", "baijiu"]}]}'
    )
    p_stdin = _run_mino(
        [
            "holding",
            "import",
            "--account",
            "alice",
            "--broker",
            "华泰",
            "--snapshot-as-of",
            "2026-08-03",
            "--operation-id",
            "op-stdin-002",
            "--stdin",
            "--zero-missing-in-broker",
            "--json",
        ],
        env=env,
        stdin_text=stdin_payload,
    )
    assert p_stdin.returncode == 0, p_stdin.stderr
    ps_data = json.loads(p_stdin.stdout)["data"]
    assert ps_data["zero_missing_in_broker"] is True
    assert ps_data["diff"]["unchanged_count"] == 1
    assert ps_data["diff"]["zero_count"] == 1
    assert ps_data["diff"]["to_zero"][0]["asset_id"] == "AAPL"

    c_stdin = _run_mino(
        [
            "holding",
            "import",
            "--account",
            "alice",
            "--broker",
            "华泰",
            "--snapshot-as-of",
            "2026-08-03",
            "--operation-id",
            "op-stdin-002",
            "--stdin",
            "--zero-missing-in-broker",
            "--apply",
            "--confirm",
            "--preview-hash",
            ps_data["preview_hash"],
            "--json",
        ],
        env=env,
        stdin_text=stdin_payload,
    )
    assert c_stdin.returncode == 0, c_stdin.stderr
    cs_data = json.loads(c_stdin.stdout)["data"]
    assert cs_data["counts"] == {"created": 0, "updated": 0, "zeroed": 1, "unchanged": 1}

    rows = {r["asset_id"]: r for r in storage.holdings.list_holding_decimal_rows(account="alice")}
    assert rows["AAPL"]["quantity"] == Decimal("0")
    assert rows["600519"]["quantity"] == Decimal("123.456789012345")

    # 3. Stdin CSV import into bob
    csv_stdin = (
        "asset_id,asset_name,asset_type,quantity,currency,avg_cost\n"
        "USD-CASH,美元现金,cash,12345.67,USD,\n"
    )
    p_csv_stdin = _run_mino(
        [
            "holding",
            "import",
            "--account",
            "bob",
            "--broker",
            "盈透",
            "--snapshot-as-of",
            "2026-08-03",
            "--operation-id",
            "op-bob-csv-stdin",
            "--stdin",
            "--json",
        ],
        env=env,
        stdin_text=csv_stdin,
    )
    assert p_csv_stdin.returncode == 0, p_csv_stdin.stderr
    assert json.loads(p_csv_stdin.stdout)["data"]["diff"]["to_create"][0]["quantity"] == "12345.67"


# ========== 3. holding list / get / create / update / delete ==========


def test_holding_crud_list_filters_formats_and_safety(tmp_path: Path):
    _, storage, env = _init_offline_env(tmp_path)
    futu_record_id = _insert_futu_sync_holding(storage, account="alice")

    # 1. create preview -> zero writes
    seq_0 = storage.get_write_seq()
    c_prev = _run_mino(
        [
            "holding",
            "create",
            "--account",
            "alice",
            "--broker",
            "盈透",
            "--asset-id",
            "700.HK",
            "--asset-name",
            "腾讯控股",
            "--asset-type",
            "hk_stock",
            "--quantity",
            "123.456789012345",
            "--currency",
            "HKD",
            "--avg-cost",
            "320.12345678",
            "--tag",
            "core,hk",
            "--snapshot-as-of",
            "2026-08-01",
            "--json",
        ],
        env=env,
    )
    assert c_prev.returncode == 0, c_prev.stderr
    c_prev_data = json.loads(c_prev.stdout)["data"]
    assert c_prev_data["dry_run"] is True
    assert c_prev_data["applied"] is False
    assert c_prev_data["holding"]["asset_id"] == "00700"
    assert c_prev_data["holding"]["quantity"] == "123.456789012345"
    assert storage.get_write_seq() == seq_0

    # create --apply without --confirm -> blocked
    c_no_confirm = _run_mino(
        [
            "holding",
            "create",
            "--account",
            "alice",
            "--broker",
            "盈透",
            "--asset-id",
            "700.HK",
            "--asset-name",
            "腾讯控股",
            "--asset-type",
            "hk_stock",
            "--quantity",
            "123.456789012345",
            "--currency",
            "HKD",
            "--apply",
            "--json",
        ],
        env=env,
    )
    assert c_no_confirm.returncode != 0
    assert json.loads(c_no_confirm.stdout)["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert storage.get_write_seq() == seq_0

    # create --apply --confirm -> succeeds
    c_apply = _run_mino(
        [
            "holding",
            "create",
            "--account",
            "alice",
            "--broker",
            "盈透",
            "--asset-id",
            "700.HK",
            "--asset-name",
            "腾讯控股",
            "--asset-type",
            "hk_stock",
            "--quantity",
            "123.456789012345",
            "--currency",
            "HKD",
            "--avg-cost",
            "320.12345678",
            "--tag",
            "core,hk",
            "--snapshot-as-of",
            "2026-08-01",
            "--apply",
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert c_apply.returncode == 0, c_apply.stderr
    c_data = json.loads(c_apply.stdout)["data"]
    assert c_data["applied"] is True
    record_id = c_data["record_id"]
    assert c_data["holding"]["row_version"] == 1
    assert c_data["holding"]["quantity"] == "123.456789012345"

    # Duplicate create -> HOLDING_ALREADY_EXISTS
    c_dup = _run_mino(
        [
            "holding",
            "create",
            "--account",
            "alice",
            "--broker",
            "盈透",
            "--asset-id",
            "00700",
            "--asset-name",
            "腾讯控股",
            "--asset-type",
            "hk_stock",
            "--quantity",
            "10",
            "--currency",
            "HKD",
            "--apply",
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert c_dup.returncode != 0
    assert json.loads(c_dup.stdout)["error"]["code"] == "HOLDING_ALREADY_EXISTS"

    # Create one holding in bob for multi-account / group list tests
    b_apply = _run_mino(
        [
            "holding",
            "create",
            "--account",
            "bob",
            "--broker",
            "中信",
            "--asset-id",
            "600519",
            "--asset-name",
            "贵州茅台",
            "--asset-type",
            "a_stock",
            "--quantity",
            "200",
            "--currency",
            "CNY",
            "--apply",
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert b_apply.returncode == 0

    # 2. list with JSON, table, csv, scope, and filters
    l_group = _run_mino(["holding", "list", "--group", "family", "--json"], env=env)
    assert l_group.returncode == 0, l_group.stderr
    lg_data = json.loads(l_group.stdout)["data"]
    assert lg_data["accounts"] == ["alice", "bob"]
    assert lg_data["count"] == 3  # alice(futu NVDA + manual 00700) + bob(600519)
    entries_by_rid = {h["record_id"]: h for h in lg_data["holdings"]}
    manual_entry = entries_by_rid[record_id]
    assert manual_entry["account_id"] == "alice"
    assert manual_entry["row_version"] == 1
    assert manual_entry["broker"] == "盈透"
    assert manual_entry["item"]["asset_id"] == "00700"
    assert manual_entry["item"]["quantity"] == "123.456789012345"
    assert manual_entry["item"]["avg_cost"] == "320.12345678"
    assert manual_entry["source"] == "manual"
    assert manual_entry["editable"] is True
    assert manual_entry["readonly_reason"] is None
    assert manual_entry["observed_at"] is not None

    futu_entry = entries_by_rid[futu_record_id]
    assert futu_entry["source"] == "futu_sync"
    assert futu_entry["editable"] is False
    assert futu_entry["readonly_reason"] == "FUTU_MANAGED_HOLDING_READONLY"

    # Filters: --broker, --asset-type, --asset-id (with alias 700.HK)
    l_filtered = _run_mino(
        [
            "holding",
            "list",
            "--accounts",
            "alice,bob",
            "--broker",
            "盈透",
            "--asset-type",
            "hk_stock",
            "--asset-id",
            "700.HK",
            "--json",
        ],
        env=env,
    )
    assert l_filtered.returncode == 0
    lf_data = json.loads(l_filtered.stdout)["data"]
    assert lf_data["count"] == 1
    assert lf_data["holdings"][0]["record_id"] == record_id

    # Mutual exclusivity of scope flags
    l_bad_scope = _run_mino(
        ["holding", "list", "--account", "alice", "--all", "--json"],
        env=env,
    )
    assert l_bad_scope.returncode == 2
    assert json.loads(l_bad_scope.stdout)["error"]["code"] == "INVALID_SCOPE"

    # Table and CSV formats
    l_table = _run_mino(["holding", "list", "--account", "alice", "--format", "table"], env=env)
    assert l_table.returncode == 0
    assert "RECORD_ID" in l_table.stdout
    assert "123.456789012345" in l_table.stdout

    l_csv = _run_mino(["holding", "list", "--account", "alice", "--format", "csv"], env=env)
    assert l_csv.returncode == 0
    csv_rows = list(csv.DictReader(io.StringIO(l_csv.stdout)))
    csv_by_rid = {row["record_id"]: row for row in csv_rows}
    assert csv_by_rid[record_id]["quantity"] == "123.456789012345"
    assert csv_by_rid[record_id]["avg_cost"] == "320.12345678"
    assert csv_by_rid[futu_record_id]["editable"] == "false"

    # 3. get (valid and cross-account denied)
    g_ok = _run_mino(
        ["holding", "get", "--account", "alice", "--record-id", record_id, "--json"],
        env=env,
    )
    assert g_ok.returncode == 0
    assert json.loads(g_ok.stdout)["data"]["item"]["quantity"] == "123.456789012345"

    g_cross = _run_mino(
        ["holding", "get", "--account", "bob", "--record-id", record_id, "--json"],
        env=env,
    )
    assert g_cross.returncode != 0
    assert json.loads(g_cross.stdout)["error"]["code"] == "HOLDING_NOT_FOUND"

    # 4. update: matching version succeeds, stale version blocked, --asset-id rejected, futu_sync blocked
    u_ok = _run_mino(
        [
            "holding",
            "update",
            "--account",
            "alice",
            "--record-id",
            record_id,
            "--expected-row-version",
            "1",
            "--quantity",
            "200.000000000001",
            "--avg-cost",
            "330.5",
            "--asset-name",
            "腾讯控股(HK)",
            "--tag",
            "core",
            "--snapshot-as-of",
            "2026-08-05",
            "--reason",
            "reconciled",
            "--apply",
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert u_ok.returncode == 0, u_ok.stderr
    u_data = json.loads(u_ok.stdout)["data"]
    assert u_data["applied"] is True
    assert u_data["after"]["row_version"] == 2
    assert u_data["after"]["quantity"] == "200.000000000001"
    assert u_data["after"]["asset_name"] == "腾讯控股(HK)"

    # Stale version conflict
    u_stale = _run_mino(
        [
            "holding",
            "update",
            "--account",
            "alice",
            "--record-id",
            record_id,
            "--expected-row-version",
            "1",
            "--quantity",
            "300",
            "--apply",
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert u_stale.returncode != 0
    assert json.loads(u_stale.stdout)["error"]["code"] == "HOLDING_VERSION_CONFLICT"

    # Disallow changing asset_id via update
    u_asset_id = _run_mino(
        [
            "holding",
            "update",
            "--account",
            "alice",
            "--record-id",
            record_id,
            "--expected-row-version",
            "2",
            "--asset-id",
            "09988",
            "--json",
        ],
        env=env,
    )
    assert u_asset_id.returncode == 2
    assert json.loads(u_asset_id.stdout)["error"]["code"] == "INVALID_ARGUMENTS"

    # Disallow modifying futu_sync row
    u_futu = _run_mino(
        [
            "holding",
            "update",
            "--account",
            "alice",
            "--record-id",
            futu_record_id,
            "--expected-row-version",
            "1",
            "--quantity",
            "99",
            "--apply",
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert u_futu.returncode != 0
    assert json.loads(u_futu.stdout)["error"]["code"] == "FUTU_MANAGED_HOLDING_READONLY"

    # 5. delete (soft-zero preserving history + unconfirmed guard)
    seq_before_del = storage.get_write_seq()
    d_preview = _run_mino(
        [
            "holding",
            "delete",
            "--account",
            "alice",
            "--record-id",
            record_id,
            "--expected-row-version",
            "2",
            "--reason",
            "liquidated",
            "--json",
        ],
        env=env,
    )
    assert d_preview.returncode == 0
    dp_data = json.loads(d_preview.stdout)["data"]
    assert dp_data["dry_run"] is True
    assert dp_data["soft_zero"] is True
    assert dp_data["after"]["quantity"] == "0"
    assert storage.get_write_seq() == seq_before_del

    d_no_confirm = _run_mino(
        [
            "holding",
            "delete",
            "--account",
            "alice",
            "--record-id",
            record_id,
            "--expected-row-version",
            "2",
            "--apply",
            "--json",
        ],
        env=env,
    )
    assert d_no_confirm.returncode != 0
    assert json.loads(d_no_confirm.stdout)["error"]["code"] == "CONFIRMATION_REQUIRED"
    assert storage.get_write_seq() == seq_before_del

    d_apply = _run_mino(
        [
            "holding",
            "delete",
            "--account",
            "alice",
            "--record-id",
            record_id,
            "--expected-row-version",
            "2",
            "--reason",
            "liquidated",
            "--apply",
            "--confirm",
            "--json",
        ],
        env=env,
    )
    assert d_apply.returncode == 0, d_apply.stderr
    da_data = json.loads(d_apply.stdout)["data"]
    assert da_data["applied"] is True
    assert da_data["soft_zero"] is True
    assert da_data["after"]["quantity"] == "0"
    assert da_data["after"]["row_version"] == 3

    # Hidden from default list, preserved in --include-zero and get
    l_default = _run_mino(["holding", "list", "--account", "alice", "--broker", "盈透", "--json"], env=env)
    assert json.loads(l_default.stdout)["data"]["count"] == 0

    l_with_zero = _run_mino(
        ["holding", "list", "--account", "alice", "--broker", "盈透", "--include-zero", "--json"],
        env=env,
    )
    lz_data = json.loads(l_with_zero.stdout)["data"]
    assert lz_data["count"] == 1
    assert lz_data["holdings"][0]["item"]["quantity"] == "0"
    assert lz_data["holdings"][0]["row_version"] == 3

    audits = storage.accounts.list_audit_logs(entity_type="holding", record_id=record_id)
    assert len(audits) == 3  # create, update, soft-zero delete


# ========== 4. Stdout Purity & Time Scope Helpers ==========


def test_stdout_purity_suppresses_internal_prints(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    _, storage, _ = _init_offline_env(tmp_path)

    class NoisyPortfolioService(PortfolioService):
        def manual_holding_service(self, **kwargs: Any):
            print("NOISY_INTERNAL_STDOUT_LOG")
            return super().manual_holding_service(**kwargs)

    noisy_svc = NoisyPortfolioService(storage=storage)

    # Normal mode: stdout must be pure JSON, noise suppressed
    rc = cli_main(["holding", "list", "--account", "alice", "--json"], service=noisy_svc)
    captured = capsys.readouterr()
    assert rc == 0
    assert "NOISY_INTERNAL_STDOUT_LOG" not in captured.out
    parsed = json.loads(captured.out)
    assert parsed["success"] is True

    # Debug mode: noise redirected to stderr, stdout remains pure JSON
    rc_dbg = cli_main(["holding", "list", "--account", "alice", "--json", "--debug"], service=noisy_svc)
    captured_dbg = capsys.readouterr()
    assert rc_dbg == 0
    assert "NOISY_INTERNAL_STDOUT_LOG" not in captured_dbg.out
    assert "NOISY_INTERNAL_STDOUT_LOG" in captured_dbg.err
    assert json.loads(captured_dbg.out)["success"] is True


def test_time_scope_resolution_and_validation():
    anchor = date(2026, 8, 15)

    t_date = resolve_time_scope(
        argparse.Namespace(exact_date="2026-08-01", date_from=None, date_to=None, period=None),
        as_of=anchor,
    )
    assert t_date.mode == "date"
    assert t_date.exact_date == date(2026, 8, 1)

    t_range = resolve_time_scope(
        argparse.Namespace(exact_date=None, date_from="2026-07-01", date_to="2026-08-01", period=None),
        as_of=anchor,
    )
    assert t_range.mode == "range"
    assert t_range.start_date == date(2026, 7, 1)
    assert t_range.end_date == date(2026, 8, 1)

    expected_starts = {
        "1d": date(2026, 8, 14),
        "1m": date(2026, 7, 15),
        "3m": date(2026, 5, 15),
        "6m": date(2026, 2, 15),
        "1y": date(2025, 8, 15),
        "mtd": date(2026, 8, 1),
        "ytd": date(2026, 1, 1),
        "all": None,
    }
    for period, exp_start in expected_starts.items():
        t_period = resolve_time_scope(
            argparse.Namespace(exact_date=None, date_from=None, date_to=None, period=period),
            as_of=anchor,
        )
        assert t_period.mode == "period"
        assert t_period.start_date == exp_start
        assert t_period.end_date == anchor

    with pytest.raises(CliError) as exc_conflict:
        resolve_time_scope(
            argparse.Namespace(exact_date="2026-08-01", date_from=None, date_to=None, period="1m"),
            as_of=anchor,
        )
    assert exc_conflict.value.code == "INVALID_DATE"

    with pytest.raises(CliError) as exc_order:
        resolve_time_scope(
            argparse.Namespace(exact_date=None, date_from="2026-08-10", date_to="2026-08-01", period=None),
            as_of=anchor,
        )
    assert exc_order.value.code == "INVALID_DATE"
