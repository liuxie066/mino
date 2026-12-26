"""End-to-end offline CLI regression tests for `mino cash balance` MMF transit (#182)."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from typing import Any, Optional

from src.app.futu_balance_sync_service import FutuOpenApiBalanceProvider
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.operation_state_store import OperationStateStore
from src.domain.mmf_transit import ConfirmedMmfTransfer, MmfSettlementFlow, TransferDirection
from src.local_cache import LocalPriceCache
from src.storage.sqlite.storage import SqliteStorage


REPO_ROOT = Path(__file__).resolve().parents[1]
MINO_BIN = REPO_ROOT / "mino"


def _setup_env(
    tmp_path: Path,
    *,
    futu_profiles: Optional[dict[str, dict[str, Any]]] = None,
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
    if futu_profiles is not None:
        cfg_lines.append("futu:")
        if not futu_profiles:
            cfg_lines.append("  profiles: {}")
        else:
            cfg_lines.append("  profiles:")
            for acc, prof in futu_profiles.items():
                cfg_lines.extend([
                    f"    {acc}:",
                    f"      host: {prof.get('host', '127.0.0.1')}",
                    f"      port: {prof.get('port', 1)}",
                    f"      acc_id: {prof['acc_id']}",
                    f"      trd_env: {prof.get('trd_env', 'REAL')}",
                    f"      trd_market: {prof.get('trd_market', 'HK')}",
                ])
    cfg_path = tmp_path / "mino_config.yaml"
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

    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PM_", "PORTFOLIO_", "MINO_"))
    }
    env.update({
        "MINO_CONFIG_FILE": str(cfg_path),
        "MINO_DATA_DIR": str(data_dir),
        "MINO_SQLITE_DB_PATH": str(db_path),
        "MINO_STORAGE_BACKEND": "sqlite",
    })
    return data_dir, storage, env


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
    data_source: str = "futu_sync",
    observed_at: str = "2026-12-26T00:30:00Z",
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
                ?, NULL, NULL, ?,
                NULL, NULL, '[]', ?,
                ?, NULL,
                '2026-12-26', NULL,
                1, '2026-12-26 08:30:00', '2026-12-26 08:30:00',
                ?, ?, NULL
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
                currency,
                data_source,
                observed_at,
                observed_at,
                observed_at,
            ),
        )


def _save_sync_receipt(
    data_dir: Path,
    *,
    account: str,
    snapshot_id: str,
    fingerprint: str,
    trd_env: str = "REAL",
    profile_fingerprint: Optional[str] = None,
    include_profile_fingerprint: bool = True,
    metadata_snapshot_id: Optional[str] = None,
    include_metadata_snapshot_id: bool = True,
    success: bool = True,
    receipt_account: Optional[str] = None,
    cash_write_status: str = "verified",
    cash_write_snapshot_id: Optional[str] = None,
    cash_write_account: Optional[str] = None,
    cash_write_broker: Optional[str] = None,
    fund_assets: Any = 500,
    observed_at_utc: str = "2026-12-26T01:00:00Z",
) -> None:
    metadata: dict[str, Any] = {
        "account_fingerprint": fingerprint,
        "trd_env": trd_env,
        "observed_at_utc": observed_at_utc,
    }
    if include_profile_fingerprint and profile_fingerprint is not None:
        metadata["profile_fingerprint"] = profile_fingerprint
    if include_metadata_snapshot_id:
        metadata["source_snapshot_id"] = (
            metadata_snapshot_id if metadata_snapshot_id is not None else snapshot_id
        )
    cash_write: dict[str, Any] = {
        "snapshot_id": (
            cash_write_snapshot_id
            if cash_write_snapshot_id is not None
            else snapshot_id
        ),
        "status": cash_write_status,
        "observed_at_utc": observed_at_utc,
        "balances": {"CNY": 1000, "HKD": 0, "USD": 0},
        "fund_assets": fund_assets,
    }
    if cash_write_account is not None:
        cash_write["account"] = cash_write_account
    if cash_write_broker is not None:
        cash_write["broker"] = cash_write_broker
    store = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    store.save(
        account,
        f"sync-{snapshot_id}",
        {
            "account": receipt_account if receipt_account is not None else account,
            "success": success,
            "source_snapshot_id": snapshot_id,
            "source_metadata": metadata,
            "cash_write": cash_write,
        },
    )


def _run_cash_balance(args: list[str], *, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(MINO_BIN), "cash", "balance", *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _fingerprint(acc_id: int) -> str:
    return FutuOpenApiBalanceProvider(acc_id=acc_id, trd_env="REAL").account_fingerprint


def _profile_fingerprint(
    acc_id: int,
    *,
    host: str = "127.0.0.1",
    port: int = 1,
    trd_env: str = "REAL",
    trd_market: str = "HK",
) -> str:
    return FutuOpenApiBalanceProvider(
        host=host,
        port=port,
        acc_id=acc_id,
        trd_env=trd_env,
        trd_market=trd_market,
    ).profile_fingerprint


def test_verified_mmf_transit_counted_once_per_currency_and_lifecycle(tmp_path: Path) -> None:
    """Valid receipt counts debited-uncredited MMF transit once per currency; arrived/reconciled/cancelled/submitted excluded."""
    fp_a = _fingerprint(123456)
    data_dir, storage, env = _setup_env(
        tmp_path,
        futu_profiles={"acct-a": {"acc_id": 123456, "trd_env": "REAL"}},
    )
    _seed_holding(
        storage,
        record_id="h-cny-cash",
        account="acct-a",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="1000",
        currency="CNY",
    )
    _save_sync_receipt(data_dir, account="acct-a", snapshot_id="snap-1", fingerprint=fp_a)

    op_path = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_path)

    # 1. Partial redemption in HKD (500 debited, 100 credited -> 400 in transit) + partial reconciliation (flow 100)
    t_hkd_partial = ConfirmedMmfTransfer(
        account="acct-a",
        broker_account=fp_a,
        receipt_id="rcpt-hkd-1",
        balance_snapshot_id="snap-1",
        direction=TransferDirection.REDEMPTION,
        currency="HKD",
        amount=Decimal("500"),
        source_debit=Decimal("500"),
        target_credit=Decimal("100"),
        request_date=date(2026, 12, 26),
    )
    # 2. Second HKD transfer (subscription, 50.25 debited, 0 credited -> 50.25 in transit)
    t_hkd_sub = ConfirmedMmfTransfer(
        account="acct-a",
        broker_account=fp_a,
        receipt_id="rcpt-hkd-2",
        balance_snapshot_id="snap-1",
        direction=TransferDirection.SUBSCRIPTION,
        currency="HKD",
        amount=Decimal("50.25"),
        source_debit=Decimal("50.25"),
        target_credit=Decimal("0"),
        request_date=date(2026, 12, 26),
    )
    # 3. CNY transfer (120.50 debited, 0 credited -> 120.50 in transit), recorded twice idempotently
    t_cny = ConfirmedMmfTransfer(
        account="acct-a",
        broker_account=fp_a,
        receipt_id="rcpt-cny-1",
        balance_snapshot_id="snap-1",
        direction=TransferDirection.SUBSCRIPTION,
        currency="CNY",
        amount=Decimal("120.50"),
        source_debit=Decimal("120.50"),
        target_credit=Decimal("0"),
        request_date=date(2026, 12, 26),
    )
    # 4. Fully settled & reconciled USD transfer (must contribute 0, not appear)
    t_usd_settled = ConfirmedMmfTransfer(
        account="acct-a",
        broker_account=fp_a,
        receipt_id="rcpt-usd-settled",
        balance_snapshot_id="snap-1",
        direction=TransferDirection.REDEMPTION,
        currency="USD",
        amount=Decimal("300"),
        source_debit=Decimal("300"),
        target_credit=Decimal("300"),
        request_date=date(2026, 12, 26),
    )
    # 5. Cancelled USD transfer (must contribute 0)
    t_usd_cancelled = ConfirmedMmfTransfer(
        account="acct-a",
        broker_account=fp_a,
        receipt_id="rcpt-usd-cancelled",
        balance_snapshot_id="snap-1",
        direction=TransferDirection.REDEMPTION,
        currency="USD",
        amount=Decimal("200"),
        source_debit=Decimal("0"),
        target_credit=Decimal("0"),
        request_date=date(2026, 12, 26),
        cancelled=True,
    )
    # 6. Submitted-not-debited USD transfer (must contribute 0)
    t_usd_submitted = ConfirmedMmfTransfer(
        account="acct-a",
        broker_account=fp_a,
        receipt_id="rcpt-usd-submitted",
        balance_snapshot_id="snap-1",
        direction=TransferDirection.SUBSCRIPTION,
        currency="USD",
        amount=Decimal("100"),
        source_debit=Decimal("0"),
        target_credit=Decimal("0"),
        request_date=date(2026, 12, 26),
    )

    for transfer in (
        t_hkd_partial,
        t_hkd_sub,
        t_cny,
        t_cny,  # idempotent repeat must not double-count
        t_usd_settled,
        t_usd_cancelled,
        t_usd_submitted,
    ):
        op_store.record_mmf_transfer(transfer)

    # Reconcile partial HKD arrival (100) and full USD arrival (300)
    op_store.reconcile_mmf_transfer(
        t_hkd_partial,
        [MmfSettlementFlow("flow-hkd-1", fp_a, TransferDirection.REDEMPTION, "HKD", Decimal("100"))],
        confirm=True,
    )
    op_store.reconcile_mmf_transfer(
        t_usd_settled,
        [MmfSettlementFlow("flow-usd-1", fp_a, TransferDirection.REDEMPTION, "USD", Decimal("300"))],
        confirm=True,
    )

    # Checkpoint WAL and capture pre-read operation DB snapshot
    with sqlite3.connect(op_path) as check_conn:
        check_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        obs_before = check_conn.execute(
            "SELECT * FROM futu_mmf_transfer_observations ORDER BY receipt_id"
        ).fetchall()
        flows_before = check_conn.execute(
            "SELECT * FROM futu_mmf_settlement_flows ORDER BY flow_id"
        ).fetchall()
    op_bytes_before = op_path.read_bytes()

    seq_before = storage.get_write_seq()
    proc = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc.returncode == 0, proc.stderr
    assert storage.get_write_seq() == seq_before
    assert op_path.read_bytes() == op_bytes_before
    with sqlite3.connect(op_path) as check_conn:
        assert (
            check_conn.execute(
                "SELECT * FROM futu_mmf_transfer_observations ORDER BY receipt_id"
            ).fetchall()
            == obs_before
        )
        assert (
            check_conn.execute(
                "SELECT * FROM futu_mmf_settlement_flows ORDER BY flow_id"
            ).fetchall()
            == flows_before
        )

    # Separately prove zero network calls via controlled Python subprocess (unlike ./mino which resets PYTHONPATH)
    no_net_dir = tmp_path / "no_net_site"
    no_net_dir.mkdir()
    (no_net_dir / "sitecustomize.py").write_text(
        "import socket\n"
        "def _forbid(*args, **kwargs):\n"
        "    raise AssertionError('network socket call is forbidden in read-only cash balance')\n"
        "socket.socket.connect = _forbid\n"
        "socket.create_connection = _forbid\n"
        "socket._mino_test_no_net_installed = True\n",
        encoding="utf-8",
    )
    no_net_env = dict(env)
    no_net_env["PYTHONPATH"] = f"{no_net_dir}{os.pathsep}{REPO_ROOT}"
    no_net_script = (
        "import socket, sys\n"
        "assert getattr(socket, '_mino_test_no_net_installed', False) is True\n"
        "try:\n"
        "    socket.create_connection(('127.0.0.1', 1))\n"
        "except AssertionError as exc:\n"
        "    assert 'forbidden' in str(exc)\n"
        "else:\n"
        "    raise RuntimeError('socket blocker self-check failed')\n"
        "from src.cli.main import main\n"
        "sys.exit(main(['cash', 'balance', '--account', 'acct-a', '--json']))\n"
    )
    proc_no_net = subprocess.run(
        [sys.executable, "-c", no_net_script],
        cwd=str(REPO_ROOT),
        env=no_net_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc_no_net.returncode == 0, proc_no_net.stderr
    assert json.loads(proc_no_net.stdout)["data"]["mmf_transit_totals_by_currency"] == {
        "CNY": "120.5",
        "HKD": "450.25",
    }

    data = json.loads(proc.stdout)["data"]
    assert data["totals_by_currency"] == {
        "CNY": {"cash": "1000", "mmf": None, "pending": "120.5"},
        "HKD": {"cash": None, "mmf": None, "pending": "450.25"},
    }
    assert "USD" not in data["totals_by_currency"]
    assert data["mmf_transit_totals_by_currency"] == {"CNY": "120.5", "HKD": "450.25"}
    assert data["mmf_transit"] == [
        {
            "account_id": "acct-a",
            "broker": "富途",
            "currency": "CNY",
            "in_transit": "120.5",
            "snapshot_id": "snap-1",
            "observed_at": "2026-12-26T01:00:00Z",
            "included_in_pending": True,
        },
        {
            "account_id": "acct-a",
            "broker": "富途",
            "currency": "HKD",
            "in_transit": "450.25",
            "snapshot_id": "snap-1",
            "observed_at": "2026-12-26T01:00:00Z",
            "included_in_pending": True,
        },
    ]

    # Table and CSV formats stay compatible and reflect the HKD/CNY pending amounts
    proc_table = _run_cash_balance(["--account", "acct-a", "--format", "table"], env=env)
    assert proc_table.returncode == 0, proc_table.stderr
    assert "ACCOUNT" in proc_table.stdout and "PENDING" in proc_table.stdout
    assert "450.25" in proc_table.stdout and "120.5" in proc_table.stdout

    proc_csv = _run_cash_balance(["--account", "acct-a", "--format", "csv"], env=env)
    assert proc_csv.returncode == 0, proc_csv.stderr
    csv_lines = [line.strip() for line in proc_csv.stdout.strip().splitlines()]
    assert csv_lines[0] == "account_id,broker,currency,cash,mmf,pending,observed_at"
    assert any("acct-a,富途,HKD,,,450.25,2026-12-26T01:00:00Z" == line for line in csv_lines[1:])


def test_account_level_pending_and_mmf_transit_distinguished_without_double_counting(
    tmp_path: Path,
) -> None:
    """When CNY-FUTU-PENDING is present, MMF transit is reported separately and NOT added on top of pending."""
    fp_a = _fingerprint(123456)
    fp_b = _fingerprint(654321)
    data_dir, storage, env = _setup_env(
        tmp_path,
        futu_profiles={
            "acct-a": {"acc_id": 123456, "trd_env": "REAL"},
            "acct-b": {"acc_id": 654321, "trd_env": "REAL"},
        },
    )
    # acct-a has account-level CNY-FUTU-PENDING = 300 AND manual IBKR CNY cash = 1000
    _seed_holding(
        storage,
        record_id="h-a-pending",
        account="acct-a",
        broker="富途",
        asset_id="CNY-FUTU-PENDING",
        asset_name="富途在途资产",
        asset_type="other",
        quantity="300",
        currency="CNY",
    )
    _seed_holding(
        storage,
        record_id="h-a-ibkr-cash",
        account="acct-a",
        broker="盈透",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="1000",
        currency="CNY",
        data_source="manual",
    )
    # acct-b has explicit zero CNY-FUTU-PENDING (0) and CNY-CASH = 500 -> zero account-level pending must NOT suppress MMF transit
    _seed_holding(
        storage,
        record_id="h-b-pending-zero",
        account="acct-b",
        broker="富途",
        asset_id="CNY-FUTU-PENDING",
        asset_name="富途在途资产",
        asset_type="other",
        quantity="0",
        currency="CNY",
    )
    _seed_holding(
        storage,
        record_id="h-b-cash",
        account="acct-b",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="500",
        currency="CNY",
    )
    _save_sync_receipt(data_dir, account="acct-a", snapshot_id="snap-a1", fingerprint=fp_a)
    _save_sync_receipt(data_dir, account="acct-b", snapshot_id="snap-b1", fingerprint=fp_b)

    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3")
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-a-cny",
            balance_snapshot_id="snap-a1",
            direction=TransferDirection.SUBSCRIPTION,
            currency="CNY",
            amount=Decimal("150"),
            source_debit=Decimal("150"),
            target_credit=Decimal("0"),
        )
    )
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-a-hkd",
            balance_snapshot_id="snap-a1",
            direction=TransferDirection.REDEMPTION,
            currency="HKD",
            amount=Decimal("400"),
            source_debit=Decimal("400"),
            target_credit=Decimal("0"),
        )
    )
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-b",
            broker_account=fp_b,
            receipt_id="rcpt-b-cny",
            balance_snapshot_id="snap-b1",
            direction=TransferDirection.SUBSCRIPTION,
            currency="CNY",
            amount=Decimal("200"),
            source_debit=Decimal("200"),
            target_credit=Decimal("0"),
        )
    )
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-b",
            broker_account=fp_b,
            receipt_id="rcpt-b-hkd",
            balance_snapshot_id="snap-b1",
            direction=TransferDirection.REDEMPTION,
            currency="HKD",
            amount=Decimal("500"),
            source_debit=Decimal("500"),
            target_credit=Decimal("0"),
        )
    )

    # 1. Single account acct-a: CNY pending stays 300 (NOT 450), HKD not added to pending; mmf_transit still visible
    proc_a = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_a.returncode == 0, proc_a.stderr
    data_a = json.loads(proc_a.stdout)["data"]
    assert data_a["totals_by_currency"] == {
        "CNY": {"cash": "1000", "mmf": None, "pending": "300"},
    }
    assert data_a["mmf_transit_totals_by_currency"] == {"CNY": "150", "HKD": "400"}
    assert all(row["included_in_pending"] is False for row in data_a["mmf_transit"])

    # 2. Currency filter on acct-a (--currency HKD) stays consistent: HKD still NOT added to pending
    proc_a_hkd = _run_cash_balance(["--account", "acct-a", "--currency", "HKD", "--json"], env=env)
    assert proc_a_hkd.returncode == 0, proc_a_hkd.stderr
    data_a_hkd = json.loads(proc_a_hkd.stdout)["data"]
    assert data_a_hkd["balances"] == []
    assert data_a_hkd["totals_by_currency"] == {}
    assert data_a_hkd["mmf_transit_totals_by_currency"] == {"HKD": "400"}
    assert data_a_hkd["mmf_transit"][0]["included_in_pending"] is False

    # 3. Broker filter on acct-a (--broker 盈透) excludes Futu pending and Futu MMF transit completely
    proc_a_ibkr = _run_cash_balance(["--account", "acct-a", "--broker", "盈透", "--json"], env=env)
    assert proc_a_ibkr.returncode == 0, proc_a_ibkr.stderr
    data_a_ibkr = json.loads(proc_a_ibkr.stdout)["data"]
    assert data_a_ibkr["totals_by_currency"] == {
        "CNY": {"cash": "1000", "mmf": None, "pending": None},
    }
    assert data_a_ibkr["mmf_transit"] == []
    assert data_a_ibkr["mmf_transit_totals_by_currency"] == {}

    # 4. Group aggregation across acct-a (account-level pending=300) and acct-b (mmf_transit included: CNY 200, HKD 500)
    proc_grp = _run_cash_balance(["--group", "grp-core", "--json"], env=env)
    assert proc_grp.returncode == 0, proc_grp.stderr
    data_grp = json.loads(proc_grp.stdout)["data"]
    assert data_grp["totals_by_currency"] == {
        "CNY": {"cash": "1500", "mmf": None, "pending": "500"},
        "HKD": {"cash": None, "mmf": None, "pending": "500"},
    }
    assert data_grp["mmf_transit_totals_by_currency"] == {"CNY": "350", "HKD": "900"}
    by_key = {(r["account_id"], r["currency"]): r["included_in_pending"] for r in data_grp["mmf_transit"]}
    assert by_key == {
        ("acct-a", "CNY"): False,
        ("acct-a", "HKD"): False,
        ("acct-b", "CNY"): True,
        ("acct-b", "HKD"): True,
    }

    # 5. Multi-account --accounts deduplicates repeated IDs and matches --group totals
    proc_accounts = _run_cash_balance(["--accounts", "acct-a,acct-b,acct-a", "--json"], env=env)
    assert proc_accounts.returncode == 0, proc_accounts.stderr
    data_accounts = json.loads(proc_accounts.stdout)["data"]
    assert data_accounts["accounts"] == ["acct-a", "acct-b"]
    assert data_accounts["totals_by_currency"] == data_grp["totals_by_currency"]
    assert data_accounts["mmf_transit_totals_by_currency"] == data_grp["mmf_transit_totals_by_currency"]
    assert data_accounts["mmf_transit"] == data_grp["mmf_transit"]


def test_invalid_evidence_snapshot_mismatch_profile_mismatch_and_isolation(tmp_path: Path) -> None:
    """Missing/unverified receipt, snapshot mismatch, trd_env/fingerprint mismatch, and other accounts/brokers are excluded."""
    fp_a = _fingerprint(123456)
    fp_other = _fingerprint(999999)
    data_dir, storage, env = _setup_env(
        tmp_path,
        futu_profiles={"acct-a": {"acc_id": 123456, "trd_env": "REAL"}},
    )
    _seed_holding(
        storage,
        record_id="h-a-cash",
        account="acct-a",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="100",
        currency="CNY",
    )

    # 1. Missing operation DB -> returns no transit and does NOT create operation DB
    op_path = data_dir / "mino_operation_state.sqlite3"
    assert not op_path.exists()
    proc_no_db = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_no_db.returncode == 0, proc_no_db.stderr
    assert json.loads(proc_no_db.stdout)["data"]["mmf_transit"] == []
    assert not op_path.exists()
    assert not (data_dir / "pm_operation_state.sqlite3").exists()
    assert not (data_dir / "cash_flow_effects.sqlite3").exists()

    # Seed transfers for acct-a (snap-1), acct-b (snap-1), and another broker_account fingerprint
    op_store = OperationStateStore(db_path=op_path)
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-a",
            balance_snapshot_id="snap-1",
            direction=TransferDirection.REDEMPTION,
            currency="HKD",
            amount=Decimal("250"),
            source_debit=Decimal("250"),
            target_credit=Decimal("0"),
        )
    )
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-b",
            broker_account=fp_a,
            receipt_id="rcpt-b",
            balance_snapshot_id="snap-1",
            direction=TransferDirection.REDEMPTION,
            currency="USD",
            amount=Decimal("999"),
            source_debit=Decimal("999"),
            target_credit=Decimal("0"),
        )
    )
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_other,
            receipt_id="rcpt-other-broker",
            balance_snapshot_id="snap-1",
            direction=TransferDirection.REDEMPTION,
            currency="CNY",
            amount=Decimal("888"),
            source_debit=Decimal("888"),
            target_credit=Decimal("0"),
        )
    )

    # 2. Operation DB exists, but NO sync receipt -> returns no transit
    proc_no_receipt = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_no_receipt.returncode == 0
    assert json.loads(proc_no_receipt.stdout)["data"]["mmf_transit"] == []

    # 3. Receipt with snapshot mismatch (transfers on snap-1, latest receipt on snap-2) -> no transit
    _save_sync_receipt(data_dir, account="acct-a", snapshot_id="snap-2", fingerprint=fp_a)
    proc_snap_mismatch = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_snap_mismatch.returncode == 0
    assert json.loads(proc_snap_mismatch.stdout)["data"]["mmf_transit"] == []

    # 4. Receipt with cash_write.snapshot_id != source_snapshot_id -> no transit
    _save_sync_receipt(
        data_dir, account="acct-a", snapshot_id="snap-1", fingerprint=fp_a, cash_write_snapshot_id="snap-other"
    )
    proc_cw_mismatch = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_cw_mismatch.returncode == 0
    assert json.loads(proc_cw_mismatch.stdout)["data"]["mmf_transit"] == []

    # 5. Receipt with cash_write.status != verified -> no transit
    _save_sync_receipt(
        data_dir, account="acct-a", snapshot_id="snap-1", fingerprint=fp_a, cash_write_status="pending"
    )
    proc_unverified = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_unverified.returncode == 0
    assert json.loads(proc_unverified.stdout)["data"]["mmf_transit"] == []

    # 6. Receipt with success=False -> no transit
    _save_sync_receipt(
        data_dir, account="acct-a", snapshot_id="snap-1", fingerprint=fp_a, success=False
    )
    proc_failed = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_failed.returncode == 0
    assert json.loads(proc_failed.stdout)["data"]["mmf_transit"] == []

    # 6b. Receipt with mismatched account inside JSON -> no transit
    _save_sync_receipt(
        data_dir, account="acct-a", receipt_account="acct-b", snapshot_id="snap-1", fingerprint=fp_a
    )
    proc_acct_mismatch = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_acct_mismatch.returncode == 0
    assert json.loads(proc_acct_mismatch.stdout)["data"]["mmf_transit"] == []

    # 7. Receipt with mismatched trd_env (SIM vs configured REAL) -> no transit
    _save_sync_receipt(
        data_dir, account="acct-a", snapshot_id="snap-1", fingerprint=fp_a, trd_env="SIM"
    )
    proc_env_mismatch = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_env_mismatch.returncode == 0
    assert json.loads(proc_env_mismatch.stdout)["data"]["mmf_transit"] == []

    # 8. Receipt with mismatched account_fingerprint vs configured futu.profiles -> no transit
    _save_sync_receipt(
        data_dir, account="acct-a", snapshot_id="snap-1", fingerprint=fp_other, trd_env="REAL"
    )
    proc_fp_mismatch = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_fp_mismatch.returncode == 0
    assert json.loads(proc_fp_mismatch.stdout)["data"]["mmf_transit"] == []

    # 8b. Receipt with mismatched profile_fingerprint (e.g. different OpenD port) -> no transit
    _save_sync_receipt(
        data_dir,
        account="acct-a",
        snapshot_id="snap-1",
        fingerprint=fp_a,
        trd_env="REAL",
        profile_fingerprint=_profile_fingerprint(123456, port=11111),
    )
    proc_prof_mismatch = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_prof_mismatch.returncode == 0
    assert json.loads(proc_prof_mismatch.stdout)["data"]["mmf_transit"] == []

    # 8c. Receipt with mismatched nested source_metadata.source_snapshot_id -> no transit
    _save_sync_receipt(
        data_dir,
        account="acct-a",
        snapshot_id="snap-1",
        fingerprint=fp_a,
        trd_env="REAL",
        profile_fingerprint=_profile_fingerprint(123456, port=1),
        metadata_snapshot_id="snap-stale",
    )
    proc_meta_snap_mismatch = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_meta_snap_mismatch.returncode == 0
    assert json.loads(proc_meta_snap_mismatch.stdout)["data"]["mmf_transit"] == []

    # 8d. Receipt missing fund_assets -> no transit (aligned with read_mmf_funding)
    _save_sync_receipt(
        data_dir,
        account="acct-a",
        snapshot_id="snap-1",
        fingerprint=fp_a,
        profile_fingerprint=_profile_fingerprint(123456, port=1),
        fund_assets=None,
    )
    proc_no_fund_assets = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_no_fund_assets.returncode == 0
    assert json.loads(proc_no_fund_assets.stdout)["data"]["mmf_transit"] == []

    # 8e. Receipt with conflicting nested cash_write.account or cash_write.broker -> no transit
    _save_sync_receipt(
        data_dir,
        account="acct-a",
        snapshot_id="snap-1",
        fingerprint=fp_a,
        profile_fingerprint=_profile_fingerprint(123456, port=1),
        cash_write_account="acct-b",
        cash_write_broker="富途",
    )
    proc_cw_acct_mismatch = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_cw_acct_mismatch.returncode == 0
    assert json.loads(proc_cw_acct_mismatch.stdout)["data"]["mmf_transit"] == []

    _save_sync_receipt(
        data_dir,
        account="acct-a",
        snapshot_id="snap-1",
        fingerprint=fp_a,
        profile_fingerprint=_profile_fingerprint(123456, port=1),
        cash_write_account="acct-a",
        cash_write_broker="盈透",
    )
    proc_cw_broker_mismatch = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_cw_broker_mismatch.returncode == 0
    assert json.loads(proc_cw_broker_mismatch.stdout)["data"]["mmf_transit"] == []

    # 9. Valid receipt with matching profile_fingerprint, nested snapshot, account, and broker
    _save_sync_receipt(
        data_dir,
        account="acct-a",
        snapshot_id="snap-1",
        fingerprint=fp_a,
        profile_fingerprint=_profile_fingerprint(123456, port=1),
        cash_write_account="acct-a",
        cash_write_broker="富途",
    )
    proc_ok = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_ok.returncode == 0, proc_ok.stderr
    data_ok = json.loads(proc_ok.stdout)["data"]
    assert data_ok["mmf_transit_totals_by_currency"] == {"HKD": "250"}
    assert data_ok["totals_by_currency"] == {
        "CNY": {"cash": "100", "mmf": None, "pending": None},
        "HKD": {"cash": None, "mmf": None, "pending": "250"},
    }

    # 9b. Legacy receipt omitting optional profile_fingerprint & nested source_snapshot_id remains compatible
    _save_sync_receipt(
        data_dir,
        account="acct-a",
        snapshot_id="snap-1",
        fingerprint=fp_a,
        include_profile_fingerprint=False,
        include_metadata_snapshot_id=False,
    )
    proc_legacy = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_legacy.returncode == 0, proc_legacy.stderr
    assert json.loads(proc_legacy.stdout)["data"]["mmf_transit_totals_by_currency"] == {"HKD": "250"}

    # 10. Mixed snapshots: an older unclosed receipt (snap-0) invalidates current-snapshot transit until closed
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-stale",
            balance_snapshot_id="snap-0",
            direction=TransferDirection.REDEMPTION,
            currency="HKD",
            amount=Decimal("40"),
            source_debit=Decimal("40"),
            target_credit=Decimal("0"),
        )
    )
    proc_mixed = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_mixed.returncode == 0, proc_mixed.stderr
    assert json.loads(proc_mixed.stdout)["data"]["mmf_transit"] == []
    assert json.loads(proc_mixed.stdout)["data"]["totals_by_currency"] == {
        "CNY": {"cash": "100", "mmf": None, "pending": None},
    }

    # Closing the older receipt on the current snapshot restores verified transit (250 HKD)
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-stale",
            balance_snapshot_id="snap-1",
            direction=TransferDirection.REDEMPTION,
            currency="HKD",
            amount=Decimal("40"),
            source_debit=Decimal("40"),
            target_credit=Decimal("40"),
        )
    )
    proc_closed_stale = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_closed_stale.returncode == 0, proc_closed_stale.stderr
    assert json.loads(proc_closed_stale.stdout)["data"]["mmf_transit_totals_by_currency"] == {"HKD": "250"}


def test_duplicate_receipt_rows_fail_closed_and_read_only_db_preserved(tmp_path: Path) -> None:
    """Corrupt duplicate receipt_id rows fail closed via adjustments_by_currency; read-only operation DB is never modified."""
    fp_a = _fingerprint(123456)
    data_dir, storage, env = _setup_env(
        tmp_path,
        futu_profiles={"acct-a": {"acc_id": 123456, "trd_env": "REAL"}},
    )
    _seed_holding(
        storage,
        record_id="h-a-cash",
        account="acct-a",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="100",
        currency="CNY",
    )
    _save_sync_receipt(data_dir, account="acct-a", snapshot_id="snap-1", fingerprint=fp_a)

    # Create a corrupt operation DB without PRIMARY KEY containing duplicate receipt_id rows
    op_path = data_dir / "mino_operation_state.sqlite3"
    conn = sqlite3.connect(op_path)
    try:
        conn.execute(
            """
            CREATE TABLE futu_mmf_transfer_observations (
                account TEXT NOT NULL,
                broker_account TEXT NOT NULL,
                balance_snapshot_id TEXT NOT NULL,
                receipt_id TEXT NOT NULL,
                direction TEXT NOT NULL,
                currency TEXT NOT NULL,
                amount TEXT NOT NULL,
                source_debit TEXT NOT NULL,
                target_credit TEXT NOT NULL,
                request_date TEXT,
                cancelled INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        for _ in range(2):
            conn.execute(
                """
                INSERT INTO futu_mmf_transfer_observations VALUES (
                    'acct-a', ?, 'snap-1', 'dup-rcpt', 'redemption', 'HKD',
                    '100', '100', '0', '2026-12-26', 0
                )
                """,
                (fp_a,),
            )
        conn.commit()
    finally:
        conn.close()

    # Make operation DB read-only (0o444) to prove strict read-only access
    op_path.chmod(0o444)
    mtime_before = op_path.stat().st_mtime_ns
    size_before = op_path.stat().st_size
    try:
        proc = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)["data"]
        # Duplicate receipt_id must fail closed (0 transit, never double-counted as 200)
        assert data["mmf_transit"] == []
        assert data["totals_by_currency"] == {
            "CNY": {"cash": "100", "mmf": None, "pending": None},
        }
        assert op_path.stat().st_mtime_ns == mtime_before
        assert op_path.stat().st_size == size_before
        assert not (data_dir / "mino_operation_state.sqlite3-wal").exists()
        assert not (data_dir / "mino_operation_state.sqlite3-shm").exists()
    finally:
        op_path.chmod(0o600)


def test_missing_or_unrelated_futu_profile_rejects_mmf_transit(tmp_path: Path) -> None:
    """When futu.profiles is empty or only maps another account, legacy local receipts are rejected (aligned with current_mmf_balance)."""
    fp_a = _fingerprint(123456)
    for case_name, profiles in (
        ("empty_profiles", {}),
        ("other_account_only", {"acct-b": {"acc_id": 123456, "trd_env": "REAL"}}),
    ):
        case_dir = tmp_path / case_name
        data_dir, storage, env = _setup_env(case_dir, futu_profiles=profiles)
        _seed_holding(
            storage,
            record_id="h-a-cash",
            account="acct-a",
            broker="富途",
            asset_id="CNY-CASH",
            asset_name="人民币现金",
            asset_type="cash",
            quantity="100",
            currency="CNY",
        )
        _save_sync_receipt(data_dir, account="acct-a", snapshot_id="snap-1", fingerprint=fp_a)
        op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3")
        op_store.record_mmf_transfer(
            ConfirmedMmfTransfer(
                account="acct-a",
                broker_account=fp_a,
                receipt_id="rcpt-a-hkd",
                balance_snapshot_id="snap-1",
                direction=TransferDirection.REDEMPTION,
                currency="HKD",
                amount=Decimal("450.25"),
                source_debit=Decimal("450.25"),
                target_credit=Decimal("0"),
            )
        )
        proc = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
        assert proc.returncode == 0, f"{case_name}: {proc.stderr}"
        data = json.loads(proc.stdout)["data"]
        assert data["mmf_transit"] == [], case_name
        assert data["mmf_transit_totals_by_currency"] == {}, case_name
        assert data["totals_by_currency"] == {
            "CNY": {"cash": "100", "mmf": None, "pending": None},
        }, case_name


def test_programming_errors_propagate_while_corrupt_db_degrades_safely(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Programming/SQL errors must propagate instead of silently dropping transit; corrupt DB files degrade cleanly."""
    import pytest

    from src import config as app_config
    from src.cli.commands import cash as cash_cmd

    fp_a = _fingerprint(123456)
    data_dir, storage, env = _setup_env(
        tmp_path,
        futu_profiles={"acct-a": {"acc_id": 123456, "trd_env": "REAL"}},
    )
    _seed_holding(
        storage,
        record_id="h-a-cash",
        account="acct-a",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="100",
        currency="CNY",
    )
    _save_sync_receipt(
        data_dir,
        account="acct-a",
        snapshot_id="snap-1",
        fingerprint=fp_a,
        profile_fingerprint=_profile_fingerprint(123456, port=1),
    )
    op_path = data_dir / "mino_operation_state.sqlite3"
    op_store = OperationStateStore(db_path=op_path)
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-1",
            balance_snapshot_id="snap-1",
            direction=TransferDirection.REDEMPTION,
            currency="HKD",
            amount=Decimal("100"),
            source_debit=Decimal("100"),
            target_credit=Decimal("0"),
        )
    )

    with monkeypatch.context() as mp:
        for key in list(os.environ):
            if key.startswith(("PM_", "PORTFOLIO_", "MINO_")):
                mp.delenv(key, raising=False)
        mp.setenv("MINO_CONFIG_FILE", env["MINO_CONFIG_FILE"])
        mp.setenv("MINO_DATA_DIR", env["MINO_DATA_DIR"])
        app_config.reload_config()

        # 1. sqlite3.ProgrammingError (e.g. closed DB connection) must NOT be swallowed
        def _raise_programming_error(*args: Any, **kwargs: Any) -> Any:
            raise sqlite3.ProgrammingError("Cannot operate on a closed database.")

        mp.setattr(OperationStateStore, "read_mmf_transfers", _raise_programming_error)
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            cash_cmd._read_local_verified_mmf_transit_evidence("acct-a")

        # 2. SQL syntax error (OperationalError with SQLITE_ERROR) must NOT be swallowed
        def _raise_sql_syntax_error(*args: Any, **kwargs: Any) -> Any:
            conn = sqlite3.connect(":memory:")
            try:
                conn.execute("SELECT FROM broken_syntax")
            finally:
                conn.close()

        mp.setattr(OperationStateStore, "read_mmf_transfers", _raise_sql_syntax_error)
        with pytest.raises(sqlite3.OperationalError, match="syntax error"):
            cash_cmd._read_local_verified_mmf_transit_evidence("acct-a")

        # 3. Missing column error (OperationalError with SQLITE_ERROR) must NOT be swallowed
        def _raise_bad_column_error(*args: Any, **kwargs: Any) -> Any:
            conn = sqlite3.connect(":memory:")
            try:
                conn.execute("CREATE TABLE t (a INT)")
                conn.execute("SELECT nonexistent_col FROM t")
            finally:
                conn.close()

        mp.setattr(OperationStateStore, "read_mmf_transfers", _raise_bad_column_error)
        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            cash_cmd._read_local_verified_mmf_transit_evidence("acct-a")

        # 4. sqlite3.InterfaceError must NOT be swallowed
        def _raise_interface_error(*args: Any, **kwargs: Any) -> Any:
            raise sqlite3.InterfaceError("bad parameter binding")

        mp.setattr(OperationStateStore, "read_mmf_transfers", _raise_interface_error)
        with pytest.raises(sqlite3.InterfaceError, match="bad parameter"):
            cash_cmd._read_local_verified_mmf_transit_evidence("acct-a")

        # 5. AttributeError must NOT be swallowed
        def _raise_attr_error(*args: Any, **kwargs: Any) -> Any:
            raise AttributeError("simulated missing method")

        mp.setattr(OperationStateStore, "read_mmf_transfers", _raise_attr_error)
        with pytest.raises(AttributeError, match="missing method"):
            cash_cmd._read_local_verified_mmf_transit_evidence("acct-a")

    # Restore isolated fixture config without ever undoing conftest.py's autouse HOME/config isolation
    app_config.reload_config()

    # 6. Genuinely corrupt non-SQLite operation DB file (SQLITE_NOTADB) degrades cleanly in CLI
    op_path.write_bytes(b"corrupt non-sqlite bytes")
    proc_corrupt = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_corrupt.returncode == 0, proc_corrupt.stderr
    data_corrupt = json.loads(proc_corrupt.stdout)["data"]
    assert data_corrupt["mmf_transit"] == []
    assert data_corrupt["totals_by_currency"] == {
        "CNY": {"cash": "100", "mmf": None, "pending": None},
    }

    # 7. Non-Futu --broker filter skips Futu MMF operation DB read completely (even if Futu table schema is broken)
    _seed_holding(
        storage,
        record_id="h-a-ibkr-cash",
        account="acct-a",
        broker="盈透",
        asset_id="USD-CASH",
        asset_name="美元现金",
        asset_type="cash",
        quantity="75",
        currency="USD",
        data_source="manual",
    )
    op_path.unlink()
    with sqlite3.connect(op_path) as broken_conn:
        broken_conn.execute("CREATE TABLE futu_mmf_transfer_observations (account TEXT)")
    proc_ibkr = _run_cash_balance(["--account", "acct-a", "--broker", "盈透", "--json"], env=env)
    assert proc_ibkr.returncode == 0, proc_ibkr.stderr
    data_ibkr = json.loads(proc_ibkr.stdout)["data"]
    assert data_ibkr["totals_by_currency"] == {
        "USD": {"cash": "75", "mmf": None, "pending": None},
    }
    assert data_ibkr["mmf_transit"] == []
    # Querying Futu against the same broken schema surfaces the SQL OperationalError instead of silently succeeding
    proc_futu_broken = _run_cash_balance(["--account", "acct-a", "--broker", "富途", "--json"], env=env)
    assert proc_futu_broken.returncode != 0


def test_cross_snapshot_cash_write_drift_and_closed_receipt_non_resurrection(tmp_path: Path) -> None:
    """Standalone cash_write.json ahead of latest.json must block stale transit; receipts settled/cancelled on S2 must never resurrect when reading S1."""
    fp_a = _fingerprint(123456)
    prof_fp = _profile_fingerprint(123456, port=1)
    data_dir, storage, env = _setup_env(
        tmp_path,
        futu_profiles={"acct-a": {"acc_id": 123456, "trd_env": "REAL"}},
    )
    _seed_holding(
        storage,
        record_id="h-a-cash",
        account="acct-a",
        broker="富途",
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type="cash",
        quantity="200",
        currency="CNY",
    )
    _save_sync_receipt(
        data_dir,
        account="acct-a",
        snapshot_id="snap-1",
        fingerprint=fp_a,
        profile_fingerprint=prof_fp,
        cash_write_account="acct-a",
        cash_write_broker="富途",
    )
    evidence_store = FutuSyncEvidenceStore(root=data_dir / "futu_sync_receipts")
    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3")
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-settle",
            balance_snapshot_id="snap-1",
            direction=TransferDirection.REDEMPTION,
            currency="CNY",
            amount=Decimal("100"),
            source_debit=Decimal("100"),
            target_credit=Decimal("0"),
        )
    )
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-cancel",
            balance_snapshot_id="snap-1",
            direction=TransferDirection.REDEMPTION,
            currency="HKD",
            amount=Decimal("80"),
            source_debit=Decimal("80"),
            target_credit=Decimal("0"),
        )
    )

    # Baseline on snap-1 with matching standalone cash_write.json (verified)
    evidence_store.save_cash_write(
        "acct-a",
        {
            "account": "acct-a",
            "broker": "富途",
            "snapshot_id": "snap-1",
            "status": "verified",
            "observed_at_utc": "2026-12-26T01:00:00Z",
        },
    )
    proc_base = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_base.returncode == 0, proc_base.stderr
    assert json.loads(proc_base.stdout)["data"]["mmf_transit_totals_by_currency"] == {
        "CNY": "100",
        "HKD": "80",
    }

    # 1. Standalone cash_write.json moved to snap-2 (prepared or verified) while latest.json is still snap-1 -> fail closed
    for status in ("prepared", "verified"):
        evidence_store.save_cash_write(
            "acct-a",
            {
                "account": "acct-a",
                "broker": "富途",
                "snapshot_id": "snap-2",
                "status": status,
                "observed_at_utc": "2026-12-26T02:00:00Z",
            },
        )
        proc_drift = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
        assert proc_drift.returncode == 0, proc_drift.stderr
        data_drift = json.loads(proc_drift.stdout)["data"]
        assert data_drift["mmf_transit"] == [], status
        assert data_drift["totals_by_currency"] == {
            "CNY": {"cash": "200", "mmf": None, "pending": None},
        }, status

    # Restore cash_write.json to snap-1 verified to isolate receipt non-resurrection
    evidence_store.save_cash_write(
        "acct-a",
        {
            "account": "acct-a",
            "broker": "富途",
            "snapshot_id": "snap-1",
            "status": "verified",
            "observed_at_utc": "2026-12-26T01:00:00Z",
        },
    )

    # 2. Receipts settled and cancelled on snap-2 must NEVER resurrect when latest.json points to snap-1
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-settle",
            balance_snapshot_id="snap-2",
            direction=TransferDirection.REDEMPTION,
            currency="CNY",
            amount=Decimal("100"),
            source_debit=Decimal("100"),
            target_credit=Decimal("100"),
        )
    )
    op_store.record_mmf_transfer(
        ConfirmedMmfTransfer(
            account="acct-a",
            broker_account=fp_a,
            receipt_id="rcpt-cancel",
            balance_snapshot_id="snap-2",
            direction=TransferDirection.REDEMPTION,
            currency="HKD",
            amount=Decimal("80"),
            source_debit=Decimal("0"),
            target_credit=Decimal("0"),
            cancelled=True,
        )
    )
    proc_no_resurrect = _run_cash_balance(["--account", "acct-a", "--json"], env=env)
    assert proc_no_resurrect.returncode == 0, proc_no_resurrect.stderr
    data_no_res = json.loads(proc_no_resurrect.stdout)["data"]
    assert data_no_res["mmf_transit"] == []
    assert data_no_res["mmf_transit_totals_by_currency"] == {}
    assert data_no_res["totals_by_currency"] == {
        "CNY": {"cash": "200", "mmf": None, "pending": None},
    }
