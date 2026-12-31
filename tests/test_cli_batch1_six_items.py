"""Isolated regression tests for the first batch of 6 CLI/service items (14, 09, 10, 23, 24, 27)."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import UTC, date, datetime
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import config
from src.app.futu_balance_sync_service import (
    FutuBalanceSnapshot,
    FutuOpenApiBalanceProvider,
)
from src.app.futu_sync_evidence import FutuSyncEvidenceStore
from src.app.futu_sync_receipt_service import FutuSyncReceiptService
from src.app.operation_state import OperationStateStore
from src.cli import admin_ops
from src.cli.main import build_parser_and_registry, main as cli_main
from src.models import AssetType, Holding
from src.service.application import PortfolioService
from src.storage.sqlite.storage import SqliteStorage


def _parse_envelope(raw: str) -> tuple[dict, dict]:
    env = json.loads(raw)
    return env, env.get("data") or {}


def _run_cli(argv: list[str], *, service=None) -> tuple[int, dict]:
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        rc = cli_main(argv, service=service)
    return rc, json.loads(stdout.getvalue())


def _init_sqlite_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, futu_profiles: dict) -> tuple[Path, SqliteStorage]:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "portfolio.sqlite3"
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        json.dumps({
            "storage": {"backend": "sqlite", "sqlite": {"path": str(db_path)}},
            "notifications": {"feishu": {"enabled": False}},
            "data": {"dir": str(data_dir)},
            "account": "acct-hk",
            "nav": {"accounts": list(futu_profiles.keys()) or ["acct-hk"]},
            "futu": {"profiles": futu_profiles},
            "cash_flow": {"effects": {"cutover_date": "2026-07-01"}},
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_path))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_STORAGE_BACKEND", "sqlite")
    monkeypatch.setenv("MINO_SQLITE_DB_PATH", str(db_path))
    monkeypatch.setenv("MINO_FEISHU_NOTIFICATIONS_ENABLED", "false")
    config.reload_config()

    storage = SqliteStorage(db_path=db_path, data_dir=data_dir, auto_initialize=True)
    for acct in futu_profiles:
        storage.accounts.create_account(account_id=acct, display_name=f"Account {acct}")
    return data_dir, storage


# ========== Item 09: config inspect/doctor separation & legacy flags ==========


def test_item09_config_doctor_retains_separate_require_flags_and_rejects_csv_require():
    parser, _ = build_parser_and_registry()
    parsed = parser.parse_args([
        "admin", "config", "doctor",
        "--require-futu", "--require-quality", "--require-secure-feishu",
    ])
    assert parsed.require_futu is True
    assert parsed.require_quality is True
    assert parsed.require_secure_feishu is True

    rc, env = _run_cli(["admin", "config", "doctor", "--require", "futu,quality", "--json"])
    assert rc == 2
    assert env["success"] is False
    assert env["error"]["code"] == "INVALID_ARGUMENTS"

    inspect_parsed = parser.parse_args(["admin", "config", "inspect", "--key", "account"])
    assert inspect_parsed.key == "account"
    rc_ss, env_ss = _run_cli(["admin", "config", "inspect", "--key", "account", "--show-secrets", "--json"])
    assert rc_ss == 2
    assert env_ss["error"]["code"] == "INVALID_ARGUMENTS"


# ========== Item 10 & Item 14: unified admin events + poll/limit defaults & no config source ==========


def test_item10_admin_events_requires_explicit_scope_and_rejects_invalid_scopes():
    for subcmd in ("status", "subscribe", "listen"):
        rc_missing, env_missing = _run_cli(["admin", "events", subcmd, "--json"])
        assert rc_missing == 2
        assert env_missing["error"]["code"] == "INVALID_ARGUMENTS"

        for bad_scope in ("all", "cash-flow", "unknown"):
            rc_bad, env_bad = _run_cli(["admin", "events", subcmd, "--scope", bad_scope, "--json"])
            assert rc_bad == 2
            assert env_bad["error"]["code"] == "INVALID_ARGUMENTS"

        # Conflicting repeated --scope flags must be rejected in both orders
        for first, second in (("holdings", "holdings-and-cash-flow"), ("holdings-and-cash-flow", "holdings")):
            rc_conf, env_conf = _run_cli([
                "admin", "events", subcmd,
                "--scope", first,
                "--scope", second,
                "--json",
            ])
            assert rc_conf == 2
            assert env_conf["error"]["code"] == "INVALID_ARGUMENTS"
            assert "conflicting" in env_conf["error"]["message"]


def test_item10_legacy_audit_events_do_not_require_or_accept_scope():
    for argv in (
        ["admin", "audit", "holdings", "events", "status", "--scope", "holdings", "--json"],
        ["admin", "audit", "events", "status", "--scope", "holdings-and-cash-flow", "--json"],
    ):
        rc, env = _run_cli(argv)
        assert rc == 2
        assert env["error"]["code"] == "INVALID_ARGUMENTS"


def test_item10_and_item14_admin_events_schema_and_listen_defaults():
    rc_grp, grp = _run_cli(["admin", "events", "--schema"])
    assert rc_grp == 0
    assert set(grp["commands"]) == {"status", "subscribe", "listen"}

    rc_st, st = _run_cli(["admin", "events", "status", "--schema"])
    assert rc_st == 0
    scope_param = next(p for p in st["parameters"] if p["name"] == "scope")
    assert scope_param["required"] is True
    assert scope_param["enum"] == ["holdings", "holdings-and-cash-flow"]

    rc_l, listen_schema = _run_cli(["admin", "events", "listen", "--schema"])
    assert rc_l == 0
    params = {p["name"]: p for p in listen_schema["parameters"]}
    assert float(params["poll_seconds"]["default"]) == 1.0
    assert params["limit"]["default"] == 100

    parser, _ = build_parser_and_registry()
    for argv in (
        ["admin", "events", "listen", "--scope", "holdings", "--confirm"],
        ["admin", "events", "listen", "--scope", "holdings-and-cash-flow", "--confirm"],
        ["admin", "audit", "holdings", "events", "listen", "--confirm"],
        ["admin", "audit", "events", "listen", "--confirm"],
    ):
        ns = parser.parse_args(argv)
        assert ns.poll_seconds == 1.0
        assert ns.limit == 100


def test_item10_admin_events_dispatches_to_existing_handlers_and_enforces_confirm(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, dict]] = []

    monkeypatch.setattr(
        admin_ops,
        "cmd_holdings_events_status",
        lambda ns: calls.append(("holdings_status", {"scope": ns.scope})) or {"success": True, "kind": "holdings_status"},
    )
    monkeypatch.setattr(
        admin_ops,
        "cmd_events_status",
        lambda ns: calls.append(("combined_status", {"scope": ns.scope})) or {"success": True, "kind": "combined_status"},
    )
    monkeypatch.setattr(
        admin_ops,
        "cmd_holdings_events_subscribe",
        lambda ns: calls.append(("holdings_subscribe", {"confirm": ns.confirm})) or {"success": True, "kind": "holdings_subscribe"},
    )
    monkeypatch.setattr(
        admin_ops,
        "cmd_events_subscribe",
        lambda ns: calls.append(("combined_subscribe", {"confirm": ns.confirm})) or {"success": True, "kind": "combined_subscribe"},
    )
    monkeypatch.setattr(
        admin_ops,
        "cmd_holdings_events_listen",
        lambda ns: calls.append(("holdings_listen", {"confirm": ns.confirm, "poll_seconds": ns.poll_seconds, "limit": ns.limit})) or {"success": True, "status": "stopped"},
    )
    monkeypatch.setattr(
        admin_ops,
        "cmd_events_listen",
        lambda ns: calls.append(("combined_listen", {"confirm": ns.confirm, "poll_seconds": ns.poll_seconds, "limit": ns.limit})) or {"success": True, "status": "stopped"},
    )

    rc, env = _run_cli(["admin", "events", "status", "--scope", "holdings", "--json"])
    assert rc == 0 and env["data"]["kind"] == "holdings_status"
    assert env["meta"]["command"] == "mino admin events status"

    rc, env = _run_cli(["admin", "events", "status", "--scope", "holdings-and-cash-flow", "--json"])
    assert rc == 0 and env["data"]["kind"] == "combined_status"

    rc, env = _run_cli(["admin", "events", "subscribe", "--scope", "holdings", "--confirm", "--json"])
    assert rc == 0 and env["data"]["kind"] == "holdings_subscribe"

    rc, env = _run_cli(["admin", "events", "subscribe", "--scope", "holdings-and-cash-flow", "--confirm", "--json"])
    assert rc == 0 and env["data"]["kind"] == "combined_subscribe"

    rc, env = _run_cli([
        "admin", "events", "listen",
        "--scope", "holdings",
        "--confirm",
        "--poll-seconds", "2.5",
        "--limit", "42",
        "--json",
    ])
    assert rc == 0 and env["data"]["status"] == "stopped"

    rc, env = _run_cli([
        "admin", "events", "listen",
        "--scope", "holdings-and-cash-flow",
        "--confirm",
        "--json",
    ])
    assert rc == 0 and env["data"]["status"] == "stopped"

    assert calls == [
        ("holdings_status", {"scope": "holdings"}),
        ("combined_status", {"scope": "holdings-and-cash-flow"}),
        ("holdings_subscribe", {"confirm": True}),
        ("combined_subscribe", {"confirm": True}),
        ("holdings_listen", {"confirm": True, "poll_seconds": 2.5, "limit": 42}),
        ("combined_listen", {"confirm": True, "poll_seconds": 1.0, "limit": 100}),
    ]


def test_item10_admin_events_mutations_require_confirm_on_feishu_backend(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("src.storage.require_feishu_backend", lambda _label: None)
    for argv in (
        ["admin", "events", "subscribe", "--scope", "holdings", "--json"],
        ["admin", "events", "subscribe", "--scope", "holdings-and-cash-flow", "--json"],
        ["admin", "events", "listen", "--scope", "holdings", "--json"],
        ["admin", "events", "listen", "--scope", "holdings-and-cash-flow", "--json"],
    ):
        rc, env = _run_cli(argv)
        assert rc == 1
        assert env["error"]["code"] == "CONFIRMATION_REQUIRED"


def test_item14_listen_uses_cli_poll_and_limit_without_reading_config(monkeypatch: pytest.MonkeyPatch):
    import src.app.holding_event_inbox_service as holdings_inbox_module
    import src.feishu.holdings_event_adapter as adapter_module

    captured_worker_kwargs: list[dict] = []
    config_reads: list[str] = []

    class FakeInbox:
        def __init__(self, *, storage):
            self.storage = storage
            self.store = object()
            self.target = SimpleNamespace(file_token="base", table_id="tbl")

        def accept(self, payload):
            return {"success": True}

        def run_worker_loop(self, **kwargs):
            raise AssertionError("fake thread must not execute target")

    class FakeAdapter:
        def __init__(self, *, target):
            self.target = target

        def start(self, callback):
            return None

    class FakeThread:
        def __init__(self, *, target, kwargs, name, daemon):
            captured_worker_kwargs.append(dict(kwargs))

        def start(self):
            return None

        def join(self, *, timeout=None):
            return None

    class FakePortfolioService:
        def __init__(self):
            self.storage = object()

    orig_config_get = config.get

    def spy_config_get(key, default=None):
        config_reads.append(str(key))
        return orig_config_get(key, default)

    monkeypatch.setattr("src.storage.require_feishu_backend", lambda _label: None)
    monkeypatch.setattr(holdings_inbox_module, "HoldingEventInboxService", FakeInbox)
    monkeypatch.setattr(adapter_module, "FeishuHoldingsEventAdapter", FakeAdapter)
    monkeypatch.setattr(admin_ops.threading, "Thread", FakeThread)
    monkeypatch.setattr(admin_ops, "_holding_monitor_worker", lambda *a, **kw: None)
    monkeypatch.setattr("src.service.application.PortfolioService", FakePortfolioService)
    monkeypatch.setattr(config, "get", spy_config_get)

    rc, env = _run_cli(["admin", "events", "listen", "--scope", "holdings", "--confirm", "--json"])
    assert rc == 0
    assert env["data"]["status"] == "stopped"
    assert env["data"]["lifecycle"] == "stopped"
    assert env["data"]["scope"] == "holdings"
    assert env["data"]["events_received_verified"] is False
    assert captured_worker_kwargs[-1]["poll_seconds"] == 1.0
    assert captured_worker_kwargs[-1]["limit"] == 100
    assert not any("poll" in k or "limit" in k for k in config_reads)


# ========== Item 23: async sync run/status explicit stable request-id & same-ID resubmission ==========


def test_item23_sync_run_requires_explicit_request_id_and_preserves_same_id_resubmission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, storage = _init_sqlite_env(
        tmp_path,
        monkeypatch,
        futu_profiles={
            "acct-hk": {"host": "127.0.0.1", "port": 11111, "acc_id": 1001, "trd_env": "REAL", "trd_market": "HK"},
            "acct-us": {"host": "127.0.0.1", "port": 11111, "acc_id": 1002, "trd_env": "REAL", "trd_market": "US"},
        },
    )
    svc = PortfolioService(storage=storage, default_account="acct-hk")

    # Missing --request-id or blank --request-id rejected (no auto-generation)
    rc_missing, env_missing = _run_cli(
        ["sync", "run", "--account", "acct-hk", "--broker", "富途", "--apply", "--confirm", "--json"],
        service=svc,
    )
    assert rc_missing == 2
    assert env_missing["error"]["code"] == "INVALID_ARGUMENTS"

    rc_blank, env_blank = _run_cli(
        ["sync", "run", "--account", "acct-hk", "--broker", "富途", "--request-id", "   ", "--apply", "--confirm", "--json"],
        service=svc,
    )
    assert rc_blank == 2
    assert env_blank["error"]["code"] == "INVALID_ARGUMENTS"

    # Item 22: omitting --broker succeeds ONLY when account has a unique valid Futu profile
    rc_no_broker, env_no_broker = _run_cli(
        ["sync", "run", "--account", "acct-hk", "--request-id", "sync-stable-01", "--json"],
        service=svc,
    )
    assert rc_no_broker == 0
    assert env_no_broker["data"]["broker"] == "富途"
    assert env_no_broker["data"]["broker_inferred"] is True

    # Submit once with explicit stable request_id
    rc1, env1 = _run_cli(
        ["sync", "run", "--account", "acct-hk", "--broker", "富途", "--request-id", "sync-stable-01", "--apply", "--confirm", "--json"],
        service=svc,
    )
    assert rc1 == 0
    assert env1["data"]["request_id"] == "sync-stable-01"
    assert env1["data"]["status"] == "accepted"

    # Simulate worker settling the request
    op_store = OperationStateStore(db_path=data_dir / "mino_operation_state.sqlite3")
    claimed = op_store.claim_futu_refresh()
    assert claimed is not None and claimed["request_id"] == "sync-stable-01"
    op_store.settle_futu_refresh(
        account="acct-hk",
        request_id="sync-stable-01",
        result={"success": True, "verified": True, "created": 0, "updated": 1, "zeroed": 0},
    )

    # Same-ID resubmission after disconnect absorbs duplicate without overwriting completed state
    rc2, env2 = _run_cli(
        ["sync", "run", "--account", "acct-hk", "--broker", "富途", "--request-id", "sync-stable-01", "--apply", "--confirm", "--json"],
        service=svc,
    )
    assert rc2 == 0
    assert env2["data"]["request_id"] == "sync-stable-01"
    assert op_store.claim_futu_refresh() is None

    # Readback by original account + request_id reflects original settled record
    rc_st, env_st = _run_cli(
        ["sync", "status", "--account", "acct-hk", "--request-id", "sync-stable-01", "--json"],
        service=svc,
    )
    assert rc_st == 0
    assert env_st["data"]["status"] == "succeeded"
    assert env_st["data"]["verified"] is True
    assert env_st["data"]["attempt_count"] == 1

    # Different account with same request_id is isolated
    rc_other, env_other = _run_cli(
        ["sync", "status", "--account", "acct-us", "--request-id", "sync-stable-01", "--json"],
        service=svc,
    )
    assert rc_other == 1
    assert env_other["error"]["code"] == "SYNC_REQUEST_NOT_FOUND"


# ========== Item 24: --scope all|cash-mmf, no silent widening, HK/US cross-market, async rejection ==========


def test_item24_sync_run_rejects_cash_mmf_and_invalid_holdings_scope_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    data_dir, storage = _init_sqlite_env(
        tmp_path,
        monkeypatch,
        futu_profiles={
            "acct-hk": {"host": "127.0.0.1", "port": 11111, "acc_id": 1001, "trd_env": "REAL", "trd_market": "HK"},
        },
    )
    svc = PortfolioService(storage=storage, default_account="acct-hk")

    # --scope holdings must be rejected (never treated as securities-only)
    rc_h, env_h = _run_cli(
        ["sync", "run", "--account", "acct-hk", "--broker", "富途", "--request-id", "req-h", "--scope", "holdings", "--json"],
        service=svc,
    )
    assert rc_h == 2
    assert env_h["error"]["code"] == "INVALID_ARGUMENTS"

    # Conflicting repeated --scope values rejected in both orders before any admission
    for first, second in (("cash-mmf", "all"), ("all", "cash-mmf")):
        rc_conf, env_conf = _run_cli(
            [
                "sync", "run",
                "--account", "acct-hk",
                "--broker", "富途",
                "--request-id", "req-conflict",
                "--scope", first,
                "--scope", second,
                "--apply",
                "--confirm",
                "--json",
            ],
            service=svc,
        )
        assert rc_conf == 2
        assert env_conf["error"]["code"] == "INVALID_ARGUMENTS"
        assert "conflicting" in env_conf["error"]["message"]
    assert not (data_dir / "mino_operation_state.sqlite3").exists()

    # --scope cash-mmf explicitly rejected on both preview and apply; zero DB creation or admission
    for extra in ([], ["--apply", "--confirm"]):
        rc, env = _run_cli(
            ["sync", "run", "--account", "acct-hk", "--broker", "富途", "--request-id", "req-cm", "--scope", "cash-mmf", *extra, "--json"],
            service=svc,
        )
        assert rc == 1
        assert env["error"]["code"] == "UNSUPPORTED_SYNC_SCOPE"
        assert "mino admin audit futu sync" in env["error"]["message"]
    assert not (data_dir / "mino_operation_state.sqlite3").exists()

    # --scope all works identically to omitted scope
    rc_all, env_all = _run_cli(
        ["sync", "run", "--account", "acct-hk", "--broker", "富途", "--request-id", "req-all", "--scope", "all", "--json"],
        service=svc,
    )
    assert rc_all == 0
    assert env_all["data"]["scope"] == "all"
    assert env_all["data"]["status"] == "preview"


def test_item24_admin_futu_sync_scope_guards_and_no_silent_widening(monkeypatch: pytest.MonkeyPatch):
    # Invalid scope `holdings` rejected by parser
    rc_h, env_h = _run_cli(["admin", "audit", "futu", "sync", "--account", "acct-hk", "--scope", "holdings", "--json"])
    assert rc_h == 2
    assert env_h["error"]["code"] == "INVALID_ARGUMENTS"

    # Conflicting repeated --scope values rejected in both orders with zero backend calls
    backend_called = False

    class GuardPortfolioService:
        def sync_futu_holdings(self, **kwargs):
            nonlocal backend_called
            backend_called = True
            return {"success": True}

        def sync_futu_cash_mmf(self, **kwargs):
            nonlocal backend_called
            backend_called = True
            return {"success": True}

    monkeypatch.setattr("src.service.application.PortfolioService", GuardPortfolioService)
    for first, second in (("cash-mmf", "all"), ("all", "cash-mmf")):
        rc_conf, env_conf = _run_cli([
            "admin", "audit", "futu", "sync",
            "--account", "acct-hk",
            "--scope", first,
            "--scope", second,
            "--write",
            "--confirm",
            "--no-service",
            "--json",
        ])
        assert rc_conf == 2
        assert env_conf["error"]["code"] == "INVALID_ARGUMENTS"
        assert "conflicting" in env_conf["error"]["message"]
    assert backend_called is False

    # --allow-empty-stock-snapshot rejected with --scope cash-mmf
    rc_empty, env_empty = _run_cli([
        "admin", "audit", "futu", "sync",
        "--account", "acct-hk",
        "--scope", "cash-mmf",
        "--allow-empty-stock-snapshot",
        "--confirm",
        "--json",
    ])
    assert rc_empty == 1
    assert env_empty["error"]["code"] == "INVALID_ARGUMENTS"

    # --write without --confirm rejected for cash-mmf
    rc_nc, env_nc = _run_cli([
        "admin", "audit", "futu", "sync",
        "--account", "acct-hk",
        "--scope", "cash-mmf",
        "--write",
        "--json",
    ])
    assert rc_nc == 1
    assert env_nc["error"]["code"] == "CONFIRMATION_REQUIRED"

    # --require-service and --service-url explicitly rejected (never silently widened to /api/v1/futu/holdings/sync)
    for extra in (["--require-service"], ["--service-url", "http://127.0.0.1:8765"]):
        rc_svc, env_svc = _run_cli([
            "admin", "audit", "futu", "sync",
            "--account", "acct-hk",
            "--scope", "cash-mmf",
            *extra,
            "--json",
        ])
        assert rc_svc == 1
        assert env_svc["error"]["code"] == "UNSUPPORTED_SYNC_SCOPE"

    # Default (omitted --scope) and explicit --scope all preserve exact old sync_futu_holdings kwargs
    calls: list[dict] = []

    class FakePortfolioService:
        def sync_futu_holdings(self, **kwargs):
            calls.append(kwargs)
            return {"success": True, **kwargs}

    monkeypatch.setattr("src.service.application.PortfolioService", FakePortfolioService)
    for extra in ([], ["--scope", "all"]):
        rc_ok, env_ok = _run_cli([
            "admin", "audit", "futu", "sync",
            "--account", "acct-hk",
            "--no-service",
            *extra,
            "--json",
        ])
        assert rc_ok == 0
        assert env_ok["data"]["dry_run"] is True
    assert calls == [
        {"account": "acct-hk", "dry_run": True, "confirm": False, "allow_empty_stock_snapshot": False},
        {"account": "acct-hk", "dry_run": True, "confirm": False, "allow_empty_stock_snapshot": False},
    ]


@pytest.mark.parametrize(
    ("account_id", "trd_market", "sec_id", "sec_type", "sec_currency"),
    [
        ("acct-hk", "HK", "00700", AssetType.HK_STOCK, "HKD"),
        ("acct-us", "US", "AAPL", AssetType.US_STOCK, "USD"),
    ],
)
def test_item24_cash_mmf_preview_and_write_never_trigger_securities_sync_for_profiled_hk_and_us_accounts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    account_id: str,
    trd_market: str,
    sec_id: str,
    sec_type: AssetType,
    sec_currency: str,
):
    data_dir, storage = _init_sqlite_env(
        tmp_path,
        monkeypatch,
        futu_profiles={
            account_id: {
                "host": "127.0.0.1",
                "port": 11111,
                "acc_id": 2001 if trd_market == "HK" else 2002,
                "trd_env": "REAL",
                "trd_market": trd_market,
            }
        },
    )

    # Seed an existing Futu security holding + existing cash/MMF holdings
    storage.upsert_holding(Holding(
        asset_id=sec_id,
        asset_name=f"Seed {sec_id}",
        asset_type=sec_type,
        account=account_id,
        broker="富途",
        quantity=123.0,
        avg_cost=50.0,
        currency=sec_currency,
    ))
    storage.upsert_holding(Holding(
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        account=account_id,
        broker="富途",
        quantity=100.0,
        currency="CNY",
    ))
    storage.upsert_holding(Holding(
        asset_id="CNY-MMF",
        asset_name="货币基金",
        asset_type=AssetType.MMF,
        account=account_id,
        broker="富途",
        quantity=50.0,
        currency="CNY",
    ))

    fetch_balance_calls: list[str] = []

    class FakeProvider:
        def __init__(self, acct: str, market: str):
            self.account = acct
            self.trd_market = market

        def fetch_balances(self) -> FutuBalanceSnapshot:
            fetch_balance_calls.append(self.trd_market)
            acc_id = 2001 if self.trd_market == "HK" else 2002
            acct_fp = f"sha256:{hashlib.sha256(str(acc_id).encode()).hexdigest()}"
            return FutuBalanceSnapshot(
                cash_by_currency={"CNY": 100.0, "USD": 10.0, "HKD": 20.0},
                mmf=250.0,
                pending_asset=15.0,
                pending_asset_currency="CNH",
                account_assets={
                    "currency": "CNH",
                    "cash": 190.0,
                    "fund_assets": 250.0,
                    "market_val": 0.0,
                    "pending_asset": 15.0,
                    "total_assets": 455.0,
                },
                source="futu-openapi",
                account_id=acc_id,
                profile_fingerprint="sha256:profile-fp",
                cash_source_fields=dict(FutuOpenApiBalanceProvider.CASH_COLUMNS),
                cash_present_by_currency={"CNY": True, "USD": True, "HKD": True},
                mmf_source_field="fund_assets",
                mmf_present=True,
                source_snapshot_id=f"snap-{self.trd_market}",
                observed_at_utc=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                cash_read_started_at=datetime.now(UTC).isoformat(),
                account_fingerprint=acct_fp,
                trd_env="REAL",
                trd_market=self.trd_market,
                account_verified=True,
                pagination_complete=True,
            )

        def fetch_portfolio(self):
            raise AssertionError("cash-mmf scope must NEVER call fetch_portfolio / securities sync")

    monkeypatch.setattr(
        FutuOpenApiBalanceProvider,
        "from_account",
        classmethod(lambda cls, acct: FakeProvider(acct, config.get_futu_profile(acct)["trd_market"])),
    )
    monkeypatch.setattr(
        "src.app.futu_balance_sync_service.FutuBalanceSyncService._load_cash_fx",
        staticmethod(lambda: (
            {"USDCNY": 7.2, "HKDCNY": 0.9},
            {
                "observed_at_utc": datetime.now(UTC).isoformat(),
                "sources": {"USDCNY": "test", "HKDCNY": "test"},
            },
        )),
    )
    monkeypatch.setattr(
        "src.app.futu_balance_sync_service.FutuBalanceSyncService.sync_portfolio",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("cash-mmf must NEVER call sync_portfolio")),
    )

    # Direct Python guard: dry_run=False without confirm=True fails closed
    svc = PortfolioService(storage=storage, default_account=account_id)
    unconfirmed = svc.sync_futu_cash_mmf(account=account_id, dry_run=False, confirm=False)
    assert unconfirmed["success"] is False
    assert "confirm=True" in unconfirmed["error"]

    # 1. CLI Preview (--scope cash-mmf): zero writes, securities untouched
    seq_before = storage.get_write_seq()
    rc_prev, env_prev = _run_cli([
        "admin", "audit", "futu", "sync",
        "--account", account_id,
        "--scope", "cash-mmf",
        "--no-service",
        "--json",
    ])
    assert rc_prev == 0
    assert env_prev["data"]["scope"] == "cash-mmf"
    assert env_prev["data"]["dry_run"] is True
    assert env_prev["data"]["receipt"]["status"] == "skipped"
    assert storage.get_write_seq() == seq_before
    assert not (data_dir / "futu_sync_receipts" / account_id / "latest.json").exists()

    # 2. CLI Formal Write (--scope cash-mmf --write --confirm): updates cash/MMF/pending ONLY; securities untouched!
    rc_wr, env_wr = _run_cli([
        "admin", "audit", "futu", "sync",
        "--account", account_id,
        "--scope", "cash-mmf",
        "--write",
        "--confirm",
        "--no-service",
        "--json",
    ])
    assert rc_wr == 0, env_wr
    assert env_wr["data"]["scope"] == "cash-mmf"
    assert env_wr["data"]["dry_run"] is False
    assert env_wr["data"]["status"] == "written"
    assert fetch_balance_calls == [trd_market, trd_market]

    # Verify CNY-CASH (100 + 10*7.2 + 20*0.9 = 190.0), CNY-MMF (250.0), CNY-FUTU-PENDING (15.0) updated
    holdings_by_id = {h.asset_id: h for h in storage.get_holdings_fresh(account=account_id, include_empty=True)}
    assert holdings_by_id["CNY-CASH"].quantity == pytest.approx(190.0)
    assert holdings_by_id["CNY-MMF"].quantity == pytest.approx(250.0)
    assert holdings_by_id["CNY-FUTU-PENDING"].quantity == pytest.approx(15.0)
    # Existing security holding MUST remain completely unchanged!
    assert holdings_by_id[sec_id].quantity == 123.0
    assert holdings_by_id[sec_id].avg_cost == 50.0

    # Verify receipt persisted has position_snapshot_included=False
    latest = FutuSyncEvidenceStore(data_dir / "futu_sync_receipts").latest(account_id)
    assert latest is not None and latest["success"] is True
    assert latest["source_metadata"]["position_snapshot_included"] is False

    # Verify receipt formatter handles in-memory sync_futu_cash_mmf result honestly
    in_memory = svc.sync_futu_cash_mmf(account=account_id, dry_run=False, confirm=True)
    assert in_memory["success"] is True and in_memory["scope"] == "cash-mmf"
    msg = FutuSyncReceiptService.build_message(in_memory)
    assert "类型｜富途现金/货基同步" in msg
    assert "股票/ETF" not in msg
    assert "CNY-CASH" in msg


def test_item24_unconfirmed_python_cash_mmf_sync_never_sends_feishu_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    _, storage = _init_sqlite_env(
        tmp_path,
        monkeypatch,
        futu_profiles={
            "acct-hk": {"host": "127.0.0.1", "port": 11111, "acc_id": 2001, "trd_env": "REAL", "trd_market": "HK"},
        },
    )
    monkeypatch.setenv("MINO_FEISHU_NOTIFICATIONS_ENABLED", "true")
    config.reload_config()

    send_calls: list[dict] = []

    class FakeReceiptService:
        def send(self, payload):
            send_calls.append(payload)
            return {"success": True, "status": "sent"}

    svc = PortfolioService(
        storage=storage,
        default_account="acct-hk",
        futu_receipt_service=FakeReceiptService(),
    )
    res = svc.sync_futu_cash_mmf(account="acct-hk", dry_run=False, confirm=False)
    assert res["success"] is False
    assert "confirm=True" in res["error"]
    assert res["receipt"]["status"] == "skipped"
    assert res["receipt"]["reason"] == "confirmation_required"
    assert send_calls == []


def test_item24_legacy_nav_help_text_and_daily_report_bundle_branching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import re
    import subprocess
    import sys

    def _unwrap_help(text: str) -> str:
        return re.sub(r"-\s+", "-", " ".join(text.split()))

    # 1. mino admin job daily-job --help accurately describes daily-job semantics
    parser, _ = build_parser_and_registry()
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        with pytest.raises(SystemExit):
            parser.parse_args(["admin", "job", "daily-job", "--help"])
    help_text = _unwrap_help(stdout.getvalue())
    assert "--sync-futu-cash-mmf" in help_text
    assert "full Futu portfolio sync" in help_text
    assert "rejected by daily-job holdings preflight" in help_text

    # 2. scripts/publish_daily_report.py --help accurately separates default dry-run vs --sync-futu-write
    repo_root = Path(__file__).resolve().parents[1]
    proc = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "publish_daily_report.py"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    pub_help = _unwrap_help(proc.stdout)
    assert "report.sync_futu_dry_run / MINO_SYNC_FUTU_DRY_RUN" in pub_help
    assert "does not reject --sync-futu-dry-run with --write-nav" in pub_help
    assert "full sync_portfolio" in pub_help
    assert "--sync-futu-dry-run=True" not in pub_help

    # 3. Verify legacy AccountNavRecorderService branching under daily_report_bundle (no holdings_preflight)
    from src.app.account_nav_recorder_service import AccountNavRecorderService
    from src.app import futu_balance_sync_service as sync_mod

    _, storage = _init_sqlite_env(
        tmp_path,
        monkeypatch,
        futu_profiles={
            "acct-hk": {"host": "127.0.0.1", "port": 11111, "acc_id": 2001, "trd_env": "REAL", "trd_market": "HK"},
        },
    )

    sync_calls: list[tuple[str, dict]] = []

    class FakeSyncService:
        def __init__(self, _storage):
            pass

        def sync_cash_and_mmf(self, **kwargs):
            sync_calls.append(("sync_cash_and_mmf", kwargs))
            return {"success": False, "error": "stop-after-sync-check"}

        def sync_portfolio(self, **kwargs):
            sync_calls.append(("sync_portfolio", kwargs))
            return {"success": False, "error": "stop-after-sync-check"}

    monkeypatch.setattr("src.app.FutuBalanceSyncService", FakeSyncService)
    monkeypatch.setattr(sync_mod, "FutuBalanceSyncService", FakeSyncService)

    from datetime import UTC as _UTC, datetime as _dt

    recorder = AccountNavRecorderService(
        account="acct-hk",
        storage=storage,
        portfolio=SimpleNamespace(),
        read_service=SimpleNamespace(),
        holdings_preflight=None,
        now_utc_factory=lambda: _dt(2026, 8, 1, 10, 0, tzinfo=_UTC),
    )
    # Default publish_daily_report.py sync_futu_dry_run=True with write_nav=True runs sync_cash_and_mmf(dry_run=True)
    recorder.record(
        nav_date="2026-08-01",
        dry_run=False,
        confirm=True,
        sync_futu_cash_mmf=True,
        sync_futu_dry_run=True,
    )
    # Explicit sync_futu_dry_run=False (--sync-futu-write or config false) with write_nav=True runs sync_portfolio
    recorder.record(
        nav_date="2026-08-01",
        dry_run=False,
        confirm=True,
        sync_futu_cash_mmf=True,
        sync_futu_dry_run=False,
    )
    # Raw daily_report_bundle default sync_futu_dry_run=None with dry_run=False, confirm=True also runs sync_portfolio
    recorder.record(
        nav_date="2026-08-01",
        dry_run=False,
        confirm=True,
        sync_futu_cash_mmf=True,
        sync_futu_dry_run=None,
    )
    assert sync_calls == [
        ("sync_cash_and_mmf", {"account": "acct-hk", "dry_run": True}),
        ("sync_portfolio", {"account": "acct-hk", "dry_run": False, "confirm": True}),
        ("sync_portfolio", {"account": "acct-hk", "dry_run": False, "confirm": True}),
    ]


# ========== Item 27: mmf-reconcile lists candidates only, explicit --flow-id + --confirm, no auto-publish ==========


def test_item27_mmf_reconcile_cli_lists_candidates_requires_explicit_flow_id_and_never_auto_publishes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    from src.app import mmf_transit_service as service

    op_path = tmp_path / "mino_operation_state.sqlite3"
    shared_dir = tmp_path / "shared_mmf"
    monkeypatch.setenv("FUTU_MMF_FUNDING_DIR", str(shared_dir))

    provider = SimpleNamespace(
        account_fingerprint="broker-hk",
        trd_env="REAL",
        fetch_mmf_cash_flows=lambda day: [
            {
                "cashflow_id": "flow-100",
                "clearing_date": day,
                "settlement_date": day,
                "cashflow_direction": "IN",
                "currency": "HKD",
                "cashflow_amount": 100,
            },
            {
                "cashflow_id": "flow-200",
                "clearing_date": day,
                "settlement_date": day,
                "cashflow_direction": "IN",
                "currency": "HKD",
                "cashflow_amount": 100,
            },
        ],
    )
    monkeypatch.setattr(service, "current_mmf_balance", lambda account: (provider, "snap-1"))
    monkeypatch.setattr(service, "_balance_date", lambda *args: date.fromisoformat("2026-11-20"))
    monkeypatch.setattr(OperationStateStore, "resolve_db_path_read_only", staticmethod(lambda *a, **kw: op_path))
    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)

    publish_called = False

    def fail_publish(*args, **kwargs):
        nonlocal publish_called
        publish_called = True
        raise AssertionError("mmf-reconcile must never auto-publish")

    monkeypatch.setattr(service, "publish_mmf_funding", fail_publish)

    # Record confirmed App receipt first (which invalidates any prior publication)
    service.record_app_receipt(
        "acct-hk",
        snapshot_id="snap-1",
        receipt_id="rcpt-1",
        direction="redemption",
        currency="HKD",
        amount="100",
        source_debit="100",
        target_credit="100",
        request_date="2026-11-20",
        confirm=True,
    )
    shared_file = shared_dir / "acct-hk.json"
    shared_before = shared_file.read_text(encoding="utf-8") if shared_file.exists() else None

    # 1. Preview without --flow-id lists candidates only (no scoring/pre-selection/auto-reconcile)
    rc_prev, env_prev = _run_cli([
        "admin", "audit", "futu", "mmf-reconcile",
        "--account", "acct-hk",
        "--snapshot-id", "snap-1",
        "--receipt-id", "rcpt-1",
        "--clearing-date", "2026-11-20",
        "--json",
    ])
    assert rc_prev == 0
    data_prev = env_prev["data"]
    assert data_prev["recorded"] is False
    assert data_prev["closed"] is False
    assert data_prev["reconciled_amount"] == "0"
    assert data_prev["eligible_flows"] == [
        {"id": "flow-100", "amount": "100"},
        {"id": "flow-200", "amount": "100"},
    ]
    for candidate in data_prev["eligible_flows"]:
        assert set(candidate.keys()) == {"id", "amount"}
    assert publish_called is False
    assert (shared_file.read_text(encoding="utf-8") if shared_file.exists() else None) == shared_before

    # 2. --confirm without explicit --flow-id MUST fail
    rc_no_flow, env_no_flow = _run_cli([
        "admin", "audit", "futu", "mmf-reconcile",
        "--account", "acct-hk",
        "--snapshot-id", "snap-1",
        "--receipt-id", "rcpt-1",
        "--clearing-date", "2026-11-20",
        "--confirm",
        "--json",
    ])
    assert rc_no_flow == 1
    assert "Select confirmed matching OpenD flow IDs" in env_no_flow["error"]["message"]

    # 3. Stale snapshot MUST fail
    rc_stale, env_stale = _run_cli([
        "admin", "audit", "futu", "mmf-reconcile",
        "--account", "acct-hk",
        "--snapshot-id", "snap-old",
        "--receipt-id", "rcpt-1",
        "--clearing-date", "2026-11-20",
        "--flow-id", "flow-100",
        "--confirm",
        "--json",
    ])
    assert rc_stale == 1
    assert "no longer current" in env_stale["error"]["message"]

    # 4. Unknown --flow-id MUST fail
    rc_unknown, env_unknown = _run_cli([
        "admin", "audit", "futu", "mmf-reconcile",
        "--account", "acct-hk",
        "--snapshot-id", "snap-1",
        "--receipt-id", "rcpt-1",
        "--clearing-date", "2026-11-20",
        "--flow-id", "flow-missing",
        "--confirm",
        "--json",
    ])
    assert rc_unknown == 1
    assert "absent or does not match" in env_unknown["error"]["message"]

    # 5. Explicit --flow-id + --confirm reconciles cleanly and NEVER auto-publishes
    rc_ok, env_ok = _run_cli([
        "admin", "audit", "futu", "mmf-reconcile",
        "--account", "acct-hk",
        "--snapshot-id", "snap-1",
        "--receipt-id", "rcpt-1",
        "--clearing-date", "2026-11-20",
        "--flow-id", "flow-100",
        "--confirm",
        "--json",
    ])
    assert rc_ok == 0
    assert env_ok["data"]["recorded"] is True
    assert env_ok["data"]["closed"] is True
    assert env_ok["data"]["reconciled_amount"] == "100"
    assert publish_called is False
    assert (shared_file.read_text(encoding="utf-8") if shared_file.exists() else None) == shared_before
