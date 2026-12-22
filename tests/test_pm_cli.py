"""Migrated Mino admin CLI & admin_ops regressions (covering all legacy pm CLI operational & safety cases)."""
from __future__ import annotations

from contextlib import redirect_stdout
from datetime import date
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from pytest import MonkeyPatch

from scripts import mino
from src.cli import admin_ops
from src.cli.main import build_parser_and_registry


class _PortfolioServicePatch:
    def __init__(self, service_cls):
        self.service_cls = service_cls
        self.old = None

    def __enter__(self):
        import src.service.application as app_module

        self.app_module = app_module
        self.old = app_module.PortfolioService
        app_module.PortfolioService = self.service_cls
        return self

    def __exit__(self, exc_type, exc, tb):
        self.app_module.PortfolioService = self.old


def _parse_mino_envelope(raw: str) -> tuple[dict, dict]:
    env = json.loads(raw)
    payload = env["data"] if env.get("success") else (env.get("error") or {}).get("details") or {}
    return env, payload


def test_holdings_changes_status_is_read_only_in_fresh_process(tmp_path):
    data_dir = tmp_path / "data"
    config_file = tmp_path / "config.yaml"
    config_file.write_text(
        f"data:\n  dir: {data_dir}\n"
        "holdings:\n  change_monitor:\n    enabled: false\n    accounts: [example]\n"
        "feishu:\n  app_token: example-base\n  tables:\n    holdings: example-table\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [
            sys.executable,
            str(admin_ops.REPO_ROOT / "scripts/mino.py"),
            "admin",
            "audit",
            "holdings",
            "changes",
            "status",
            "--json",
        ],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "MINO_CONFIG_FILE": str(config_file),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
    )
    assert result.returncode == 0, result.stderr
    env, payload = _parse_mino_envelope(result.stdout)
    assert env["success"] is True
    assert payload["status"] == "uninitialized"
    assert payload["source"] == "local" and payload["read_only"] is True
    assert not data_dir.exists()


def test_mino_report_requires_preview_flag():
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        rc = mino.main(["admin", "job", "report", "daily", "--json"])
    assert rc != 0
    env = json.loads(stdout.getvalue())
    assert env["success"] is False
    assert "preview-only" in env["error"]["message"]


def test_mino_report_preview_marks_noncanonical_output():
    class FakePortfolioService:
        def generate_report(self, **kwargs):
            return {
                "success": True,
                "report_type": kwargs["report_type"],
                "account": kwargs["account"],
            }

    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        assert mino.main(["admin", "job", "report", "daily", "--preview", "--account", "alice", "--no-service", "--json"]) == 0

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert out["report_type"] == "daily"
    assert out["account"] == "alice"
    assert out["preview_only"] is True
    assert out["canonical_entrypoint"] == "scripts/publish_daily_report.py"


def test_admin_ops_cash_passes_account():
    class FakePortfolioService:
        def get_cash(self, **kwargs):
            return {
                "success": True,
                "account": kwargs["account"],
            }

    args = SimpleNamespace(
        account="bob",
        no_service=True,
        require_service=False,
        service_url=None,
        service_timeout=0.5,
        json=True,
    )
    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        out = admin_ops.cmd_cash(args)

    assert out["success"] is True
    assert out["account"] == "bob"
    assert json.loads(stdout.getvalue())["account"] == "bob"


def test_admin_ops_holdings_without_subcommand_keeps_list_behavior():
    class FakePortfolioService:
        def get_holdings(self, **kwargs):
            return {
                "success": True,
                "account": kwargs["account"],
                "include_price": kwargs["include_price"],
                "mode": "list",
            }

    args = SimpleNamespace(
        account="alice",
        include_price=False,
        no_service=True,
        require_service=False,
        service_url=None,
        service_timeout=0.5,
        json=True,
    )
    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        out = admin_ops.cmd_holdings(args)

    assert out == {
        "success": True,
        "account": "alice",
        "include_price": False,
        "mode": "list",
    }


def test_mino_holdings_reconcile_uses_fresh_read_only_service():
    import src.app.holdings_reconciliation_service as reconciliation_module

    calls = []

    class FakePortfolioService:
        def __init__(self):
            self.storage = object()

    class FakeReconciliationService:
        def __init__(self, *, storage):
            calls.append(("init", storage))

        def reconcile(self, **kwargs):
            calls.append(("reconcile", kwargs))
            return {
                "success": True,
                "read_only": True,
                "scope": kwargs,
            }

    old_reconciliation = reconciliation_module.HoldingsReconciliationService
    stdout = io.StringIO()
    try:
        reconciliation_module.HoldingsReconciliationService = FakeReconciliationService
        with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
            assert mino.main(
                ["admin", "audit", "holdings", "reconcile", "--account", "alice", "--json"]
            ) == 0
    finally:
        reconciliation_module.HoldingsReconciliationService = old_reconciliation

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert out["read_only"] is True
    assert out["scope"] == {"account": "alice", "record_id": None}
    assert calls[0][0] == "init"
    assert calls[1] == (
        "reconcile",
        {"account": "alice", "record_id": None},
    )


def test_mino_holdings_apply_requires_exact_record_and_confirmation_before_backend():
    for argv, expected in (
        (["admin", "audit", "holdings", "reconcile", "--record-id", "rec-1", "--apply", "--json"], "requires --confirm"),
        (["admin", "audit", "holdings", "reconcile", "--apply", "--confirm", "--json"], "requires exactly one"),
    ):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = mino.main(argv)
        assert rc != 0
        assert expected in json.loads(stdout.getvalue())["error"]["message"]


def test_mino_holdings_event_mutations_require_confirmation_before_backend():
    for argv, expected in (
        (["admin", "audit", "holdings", "events", "subscribe", "--json"], "subscribe requires --confirm"),
        (["admin", "audit", "holdings", "events", "listen", "--json"], "listen requires --confirm"),
    ):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = mino.main(argv)
        assert rc != 0
        assert expected in json.loads(stdout.getvalue())["error"]["message"]


def test_mino_combined_event_mutations_require_confirmation_before_backend():
    for argv, expected in (
        (["admin", "audit", "events", "subscribe", "--json"], "subscribe requires --confirm"),
        (["admin", "audit", "events", "listen", "--json"], "listen requires --confirm"),
    ):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = mino.main(argv)
        assert rc != 0
        assert expected in json.loads(stdout.getvalue())["error"]["message"]


def test_mino_holdings_event_status_is_local_only_and_does_not_claim_remote_health():
    from src import config as config_module
    import src.app.holdings_event_service as event_module
    import src.app.operation_state_store as store_module
    import src.feishu.holdings_event_adapter as adapter_module

    class Target:
        @classmethod
        def from_config(cls):
            return cls()

        def as_dict(self):
            return {
                "app_id": "cli_data",
                "file_token": "base",
                "table_id": "table",
                "event_type": "drive.file.bitable_record_changed_v1",
            }

    class Store:
        @classmethod
        def inspect_holding_event_status(cls):
            return {"initialized": True, "counts": {}, "latest": None}

    class Adapter:
        @staticmethod
        def sdk_available():
            return True

        def __init__(self, *args, **kwargs):
            raise AssertionError("status must not construct a network adapter")

    patch = MonkeyPatch()
    stdout = io.StringIO()
    config_keys = []

    def configured(key, default=None):
        config_keys.append(key)
        return "secret"

    try:
        patch.setattr(event_module, "HoldingsEventTarget", Target)
        patch.setattr(store_module, "OperationStateStore", Store)
        patch.setattr(adapter_module, "FeishuHoldingsEventAdapter", Adapter)
        patch.setattr(config_module, "get", configured)
        with redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "holdings", "events", "status", "--json"]) == 0
    finally:
        patch.undo()

    env, result = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert result["sdk_available"] is True
    assert result["read_only"] is True
    assert result["remote_subscription_verified"] is False
    assert result["listener_connection_verified"] is False
    assert result["credentials"]["listener_ingress"]["ready"] is True
    assert result["credentials"]["agent_worker"]["ready"] is True
    assert config_keys == [
        "feishu.listener.app_id",
        "feishu.listener.app_secret",
        "feishu.agent.app_id",
        "feishu.agent.app_secret",
    ]
    assert "no Feishu request" in result["note"]


def test_mino_holdings_event_status_separates_identity_from_target_failure():
    from src import config as config_module
    import src.app.holdings_event_service as event_module
    import src.app.operation_state_store as store_module
    import src.feishu.holdings_event_adapter as adapter_module

    class Target:
        @classmethod
        def from_config(cls):
            raise ValueError("missing holdings table reference")

    class Store:
        @classmethod
        def inspect_holding_event_status(cls):
            return {"initialized": False}

    class Adapter:
        @staticmethod
        def sdk_available():
            return True

    patch = MonkeyPatch()
    stdout = io.StringIO()
    try:
        patch.setattr(event_module, "HoldingsEventTarget", Target)
        patch.setattr(store_module, "OperationStateStore", Store)
        patch.setattr(adapter_module, "FeishuHoldingsEventAdapter", Adapter)
        patch.setattr(config_module, "get", lambda key, default=None: "configured")
        with redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "holdings", "events", "status", "--json"]) == 1
    finally:
        patch.undo()

    env, result = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is False
    assert result["target_status"] == {
        "valid": False,
        "error": "missing holdings table reference",
    }
    assert result["credentials"]["listener_ingress"] == {
        "role": "listener",
        "ready": True,
        "app_id_configured": True,
        "app_secret_configured": True,
        "issues": [],
    }
    assert result["credentials"]["agent_worker"] == {
        "role": "agent",
        "ready": True,
        "app_id_configured": True,
        "app_secret_configured": True,
        "issues": [],
    }
    assert result["credentials"]["issues"] == []


def test_mino_combined_event_status_is_local_only_and_reports_both_inboxes():
    from src import config as config_module
    import src.app.cash_flow_event_service as cash_event_module
    import src.app.holdings_event_service as holdings_event_module
    import src.app.operation_state_store as store_module
    import src.feishu.bitable_event_adapter as adapter_module

    class HoldingsTarget:
        app_id = "cli_data"
        file_token = "base"
        table_id = "holdings"
        event_type = "drive.file.bitable_record_changed_v1"

        @classmethod
        def from_config(cls):
            return cls()

        def as_dict(self):
            return {"kind": "holdings", "table_id": self.table_id}

    class CashFlowTarget:
        app_id = "cli_data"
        file_token = "base"
        table_id = "cash_flow"
        event_type = "drive.file.bitable_record_changed_v1"

        @classmethod
        def from_config(cls):
            return cls()

        def as_dict(self):
            return {"kind": "cash_flow", "table_id": self.table_id}

    class Store:
        @classmethod
        def inspect_holding_event_status(cls):
            return {"initialized": True, "counts": {"processed": 2}}

        @classmethod
        def inspect_cash_flow_event_status(cls):
            return {"initialized": True, "counts": {"pending": 1}}

    class Adapter:
        @staticmethod
        def sdk_available():
            return True

        def __init__(self, *args, **kwargs):
            raise AssertionError("status must not construct a network adapter")

    patch = MonkeyPatch()
    stdout = io.StringIO()
    config_keys = []

    def configured(key, default=None):
        config_keys.append(key)
        return "configured"

    try:
        patch.setattr(holdings_event_module, "HoldingsEventTarget", HoldingsTarget)
        patch.setattr(cash_event_module, "CashFlowEventTarget", CashFlowTarget)
        patch.setattr(store_module, "OperationStateStore", Store)
        patch.setattr(adapter_module, "FeishuBitableEventAdapter", Adapter)
        patch.setattr(config_module, "get", configured)
        with redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "events", "status", "--json"]) == 0
    finally:
        patch.undo()

    env, result = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert result["read_only"] is True
    assert result["target_registry"]["valid"] is True
    assert [
        target["kind"] for target in result["target_registry"]["targets"]
    ] == ["holdings", "cash_flow"]
    assert result["local_inboxes"]["holdings"]["counts"] == {"processed": 2}
    assert result["local_inboxes"]["cash_flow"]["counts"] == {"pending": 1}
    assert result["remote_subscription_verified"] is False
    assert result["listener_connection_verified"] is False
    assert result["credentials"]["listener_ingress"]["ready"] is True
    assert result["credentials"]["agent_worker"]["ready"] is True
    assert result["credentials"]["issues"] == []
    assert config_keys == [
        "feishu.listener.app_id",
        "feishu.listener.app_secret",
        "feishu.agent.app_id",
        "feishu.agent.app_secret",
    ]


def test_mino_combined_event_status_reports_redacted_bitable_credential_issue():
    from src import config as config_module
    import src.app.cash_flow_event_service as cash_event_module
    import src.app.holdings_event_service as holdings_event_module
    import src.app.operation_state_store as store_module
    from src.configuration.feishu_credentials import FeishuCredentialConfigError

    class Target:
        app_id = "cli_data"
        file_token = "base"
        event_type = "drive.file.bitable_record_changed_v1"

        def __init__(self, table_id):
            self.table_id = table_id

        def as_dict(self):
            return {"table_id": self.table_id}

    class HoldingsTarget(Target):
        @classmethod
        def from_config(cls):
            return cls("holdings")

    class CashFlowTarget(Target):
        @classmethod
        def from_config(cls):
            return cls("cash_flow")

    class Store:
        inspect_holding_event_status = classmethod(lambda cls: {"initialized": False})
        inspect_cash_flow_event_status = classmethod(lambda cls: {"initialized": False})

    def configured(key, default=None):
        if key in {
            "feishu.listener.app_id",
            "feishu.agent.app_id",
            "feishu.agent.app_secret",
        }:
            return "configured"
        raise FeishuCredentialConfigError("missing_secure_credential", key)

    patch = MonkeyPatch()
    stdout = io.StringIO()
    try:
        patch.setattr(holdings_event_module, "HoldingsEventTarget", HoldingsTarget)
        patch.setattr(cash_event_module, "CashFlowEventTarget", CashFlowTarget)
        patch.setattr(store_module, "OperationStateStore", Store)
        patch.setattr(config_module, "get", configured)
        with redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "events", "status", "--json"]) == 1
    finally:
        patch.undo()

    env, result = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is False
    assert result["credentials"]["listener_ingress"] == {
        "role": "listener",
        "ready": False,
        "app_id_configured": True,
        "app_secret_configured": False,
        "issues": [
            {
                "key": "feishu.listener.app_secret",
                "error": "missing_secure_credential",
            }
        ],
    }
    assert result["credentials"]["agent_worker"]["ready"] is True
    assert result["credentials"]["issues"] == [
        {
            "key": "feishu.listener.app_secret",
            "error": "missing_secure_credential",
        }
    ]


def test_mino_combined_event_target_collision_is_reported_and_refuses_mutations():
    from src import config as config_module
    import src.app.cash_flow_event_service as cash_event_module
    import src.app.holdings_event_service as holdings_event_module
    import src.app.operation_state_store as store_module
    import src.feishu.bitable_event_adapter as adapter_module

    class CollidingTarget:
        app_id = "cli_data"
        file_token = "base"
        table_id = "same_table"
        event_type = "drive.file.bitable_record_changed_v1"

        @classmethod
        def from_config(cls):
            return cls()

        def as_dict(self):
            return {"table_id": self.table_id}

    class Store:
        @classmethod
        def inspect_holding_event_status(cls):
            return {"initialized": False}

        @classmethod
        def inspect_cash_flow_event_status(cls):
            return {"initialized": False}

    class Adapter:
        @staticmethod
        def sdk_available():
            return True

        def __init__(self, *args, **kwargs):
            raise AssertionError("collision must be rejected before adapter creation")

    patch = MonkeyPatch()
    stdout = io.StringIO()
    try:
        patch.setattr(holdings_event_module, "HoldingsEventTarget", CollidingTarget)
        patch.setattr(cash_event_module, "CashFlowEventTarget", CollidingTarget)
        patch.setattr(store_module, "OperationStateStore", Store)
        patch.setattr(adapter_module, "FeishuBitableEventAdapter", Adapter)
        patch.setattr(config_module, "get", lambda key, default=None: "configured")
        with redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "events", "status", "--json"]) == 1
        for argv in (
            ["admin", "audit", "events", "subscribe", "--confirm", "--json"],
            ["admin", "audit", "events", "listen", "--confirm", "--json"],
        ):
            out_mut = io.StringIO()
            with redirect_stdout(out_mut):
                rc = mino.main(argv)
            assert rc != 0
            assert "target collision" in json.loads(out_mut.getvalue())["error"]["message"]
    finally:
        patch.undo()

    env, result = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is False
    assert result["target_registry"]["valid"] is False
    assert "target collision" in result["target_registry"]["error"]


def test_mino_combined_listener_fans_out_and_joins_both_workers():
    import src.app.cash_flow_event_completion_service as completion_module
    import src.app.cash_flow_event_inbox_service as cash_inbox_module
    import src.app.cash_flow_event_service as cash_event_module
    import src.app.holding_event_inbox_service as holdings_inbox_module
    import src.app.holdings_event_service as holdings_event_module
    import src.app.operation_state_store as store_module
    import src.feishu.bitable_event_adapter as adapter_module

    calls = []

    class HoldingsTarget:
        app_id = "cli_data"
        file_token = "base"
        table_id = "holdings"
        event_type = "drive.file.bitable_record_changed_v1"

        @classmethod
        def from_config(cls):
            return cls()

    class CashFlowTarget:
        app_id = "cli_data"
        file_token = "base"
        table_id = "cash_flow"
        event_type = "drive.file.bitable_record_changed_v1"

        @classmethod
        def from_config(cls):
            return cls()

    class Store:
        pass

    class PortfolioService:
        def __init__(self):
            self.storage = "shared-storage"

    class Completion:
        def __init__(self, *, storage, operation_store):
            calls.append(("completion", storage, operation_store))

        def __call__(self, **_kwargs):
            return {"status": "complete"}

        def terminal_failure_receipts(self, **_kwargs):
            return []

    class _Inbox:
        table_id = ""

        def __init__(self, *, storage=None, store, target, **kwargs):
            self.store = store
            self.target = target
            calls.append(("inbox", self.table_id, storage, store, sorted(kwargs)))

        def accept(self, payload):
            accepted = payload["table_id"] == self.table_id
            calls.append(("accept", self.table_id, payload["table_id"], accepted))
            return {
                "success": True,
                "accepted": accepted,
                "filtered": not accepted,
            }

        def run_worker_loop(self, **_kwargs):
            raise AssertionError("fake thread must not invoke the worker target")

    class HoldingsInbox(_Inbox):
        table_id = "holdings"

    class CashFlowInbox(_Inbox):
        table_id = "cash_flow"

    class Adapter:
        def __init__(self, *, targets):
            calls.append(("adapter", [target.table_id for target in targets]))

        def start(self, callback):
            for table_id in ("holdings", "cash_flow", "unknown"):
                outcome = callback({"table_id": table_id})
                calls.append(("fanout", table_id, outcome["accepted_by"]))

    class Thread:
        def __init__(self, *, target, kwargs, name, daemon):
            self.name = name
            calls.append(("thread_init", name, daemon, sorted(kwargs)))

        def start(self):
            calls.append(("thread_start", self.name))

        def join(self, *, timeout):
            calls.append(("thread_join", self.name, timeout))

    patch = MonkeyPatch()
    stdout = io.StringIO()
    try:
        patch.setattr(holdings_event_module, "HoldingsEventTarget", HoldingsTarget)
        patch.setattr(cash_event_module, "CashFlowEventTarget", CashFlowTarget)
        patch.setattr(store_module, "OperationStateStore", Store)
        patch.setattr(completion_module, "CashFlowEventCompletionService", Completion)
        patch.setattr(holdings_inbox_module, "HoldingEventInboxService", HoldingsInbox)
        patch.setattr(cash_inbox_module, "CashFlowEventInboxService", CashFlowInbox)
        patch.setattr(adapter_module, "FeishuBitableEventAdapter", Adapter)
        patch.setattr(admin_ops.threading, "Thread", Thread)
        with _PortfolioServicePatch(PortfolioService), redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "events", "listen", "--confirm", "--json"]) == 0
    finally:
        patch.undo()

    env, data = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert data == {"status": "stopped"}
    assert ("adapter", ["holdings", "cash_flow"]) in calls
    assert ("fanout", "holdings", ["holdings"]) in calls
    assert ("fanout", "cash_flow", ["cash_flow"]) in calls
    assert ("fanout", "unknown", []) in calls
    assert [item[1] for item in calls if item[0] == "thread_start"] == [
        "holdings-event-worker",
        "cash-flow-event-worker",
    ]
    assert [item[1] for item in calls if item[0] == "thread_join"] == [
        "holdings-event-worker",
        "cash-flow-event-worker",
    ]
    stores = [item[3] for item in calls if item[0] == "inbox"]
    assert len(stores) == 2 and stores[0] is stores[1]


def test_mino_receipts_dispatch_attempts_typed_branch_when_nav_branch_raises(tmp_path, monkeypatch):
    import src.app.nav_receipt_outbox_service as nav_module
    import src.app.operation_receipt_outbox_service as operation_module
    from src.app.cash_flow_effect_store import CashFlowEffectStore

    monkeypatch.setattr(CashFlowEffectStore, "resolve_db_path", staticmethod(lambda *args: tmp_path / "unactivated.sqlite3"))

    calls = []

    class FailingNav:
        def dispatch_pending(self, **kwargs):
            calls.append(("nav", kwargs))
            raise RuntimeError("nav unavailable")

    class Typed:
        def dispatch_pending(self, **kwargs):
            calls.append(("operations", kwargs))
            return {"success": True, "attempted": 1, "sent": 1}

    old_nav = nav_module.NavReceiptOutboxService
    old_operation = operation_module.OperationReceiptOutboxService
    stdout = io.StringIO()
    try:
        nav_module.NavReceiptOutboxService = FailingNav
        operation_module.OperationReceiptOutboxService = Typed
        with redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "receipts", "dispatch", "--confirm", "--json"]) == 1
    finally:
        nav_module.NavReceiptOutboxService = old_nav
        operation_module.OperationReceiptOutboxService = old_operation

    env, result = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is False
    assert result["branches"]["nav"]["success"] is False
    assert result["branches"]["operations"]["sent"] == 1
    assert [item[0] for item in calls] == ["nav", "operations"]
    assert result["branches"]["cash_flow_effects"]["status"] == "not_activated"


def test_admin_ops_quality_status_uses_same_published_application_payload():
    expected = {
        "schema_version": "investment.quality_status.v1",
        "producer": {"service": "portfolio-management"},
        "datasets": [],
    }

    class FakePortfolioService:
        def quality_status(self):
            return expected

    args = SimpleNamespace(
        no_service=True,
        require_service=False,
        service_url=None,
        service_timeout=0.5,
        json=True,
    )
    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        res = admin_ops.cmd_quality_status(args)

    assert res == expected
    assert json.loads(stdout.getvalue()) == expected


@pytest.mark.parametrize("dispatch_raises", [False, True])
def test_failed_cash_scan_attempts_receipt_without_masking_scan_error(tmp_path, monkeypatch, dispatch_raises):
    from src import config
    from src.app.cash_flow_effect_service import CashFlowEffectService
    from src.app.cash_flow_effect_store import CashFlowEffectStore

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    store = CashFlowEffectStore.initialize(db_path=tmp_path / "effects.sqlite3", cutover_date="2026-10-01")

    def broken_read(**kwargs):
        raise ValueError("invalid cash amount")

    storage = SimpleNamespace(get_cash_flows=lambda: [], get_cash_holdings_fresh=broken_read)
    service = CashFlowEffectService(storage=storage, store=store)
    monkeypatch.setattr(admin_ops, "_cash_flow_effect_components", lambda: (storage, store, service))
    calls = []

    def dispatch(receipt_store):
        rows = receipt_store.list_pending_receipts()
        calls.append(rows)
        if dispatch_raises:
            raise RuntimeError("receipt transport unavailable")
        return {"success": False, "failed": 1}

    monkeypatch.setattr(admin_ops, "_dispatch_effect_receipts", dispatch)
    for _ in range(2):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = mino.main(["admin", "audit", "cash-flow", "effects", "scan", "--json"])
        assert rc != 0
        assert "invalid cash amount" in json.loads(stdout.getvalue())["error"]["message"]
    assert len(calls) == 2
    assert len(store.list_pending_receipts()) == 1
    assert store.latest_scan()["status"] == "failed"
    payload = calls[0][0]["payload"]
    assert payload["occurred_at"] and payload["error"] == "invalid cash amount"
    assert store.list_effects() == []


@pytest.mark.parametrize("failure_stage", ["before_send", "during_send"])
def test_receipt_timer_distinguishes_failed_and_unknown_cash_delivery(
    tmp_path, monkeypatch, failure_stage
):
    from src import config
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    import src.app.cash_flow_effect_receipt_service as cash_module
    import src.app.nav_receipt_outbox_service as nav_module
    import src.app.operation_receipt_outbox_service as operation_module

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    store = CashFlowEffectStore.initialize(cutover_date="2026-10-01")
    run_id = store.begin_scan(scope="hb")
    failed = store.finish_scan(run_id, status="failed", error="invalid cash amount")
    store.enqueue_receipt(
        receipt_key="error:1",
        receipt_type="runtime_error",
        scan_run_id=run_id,
        payload={
            "scope": "hb",
            "scan_run_id": run_id,
            "error": "invalid cash amount",
            "occurred_at": failed["completed_at"],
        },
    )
    monkeypatch.setattr(
        nav_module.NavReceiptOutboxService,
        "dispatch_pending",
        lambda self, **kwargs: (_ for _ in ()).throw(RuntimeError("NAV unavailable")),
    )
    monkeypatch.setattr(
        operation_module.OperationReceiptOutboxService,
        "dispatch_pending",
        lambda self, **kwargs: {"success": True},
    )
    messages = []
    clients = []

    class Client:
        def __init__(self, **kwargs):
            clients.append(1)
            if failure_stage == "before_send" and len(clients) == 1:
                raise RuntimeError("client setup failed before send")

        def send_post_message(self, **kwargs):
            messages.append(kwargs["markdown"])
            if failure_stage == "during_send":
                raise RuntimeError("temporary transport error")
            return {"message_id": "sent"}

    real_service = cash_module.CashFlowEffectReceiptService

    class ConfiguredReceiptService(real_service):
        def __init__(self, **kwargs):
            super().__init__(**kwargs, app_id="app", app_secret="secret", open_id="user", client_factory=Client)

    monkeypatch.setattr(cash_module, "CashFlowEffectReceiptService", ConfiguredReceiptService)
    expected = [(0, 0), (1, 0)] if failure_stage == "before_send" else [(0, 1), (0, 0)]
    for expected_sent, expected_unknown in expected:
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "receipts", "dispatch", "--confirm", "--limit", "1", "--json"]) == 1
        _, result = _parse_mino_envelope(stdout.getvalue())
        assert result["branches"]["cash_flow_effects"]["sent"] == expected_sent
        assert result["branches"]["cash_flow_effects"]["unknown"] == expected_unknown
    assert store.list_pending_receipts() == []
    assert store.latest_scan()["status"] == "failed"
    assert len(messages) == 1
    assert "当前状态｜运行异常" in messages[0]
    assert failed["completed_at"] in messages[0]


def test_cash_receipt_dispatch_rejects_corrupt_existing_database(tmp_path, monkeypatch):
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    import src.app.nav_receipt_outbox_service as nav_module
    import src.app.operation_receipt_outbox_service as operation_module

    path = tmp_path / "corrupt.sqlite3"
    path.write_bytes(b"invalid sqlite")
    monkeypatch.setattr(CashFlowEffectStore, "resolve_db_path", staticmethod(lambda *args: path))
    for module, name in [(nav_module, "NavReceiptOutboxService"), (operation_module, "OperationReceiptOutboxService")]:
        monkeypatch.setattr(getattr(module, name), "dispatch_pending", lambda self, **kwargs: {"success": True})
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        assert mino.main(["admin", "audit", "receipts", "dispatch", "--confirm", "--json"]) == 1
    _, result = _parse_mino_envelope(stdout.getvalue())
    branch = result["branches"]["cash_flow_effects"]
    assert branch["success"] is False and branch["error"]


def test_mino_quality_refresh_publishes_for_explicit_accounts():
    class FakePortfolioService:
        def refresh_quality_status(self, **kwargs):
            return {
                "schema_version": "investment.quality_status.v1",
                "accounts": kwargs["accounts"],
            }

    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        assert mino.main(["admin", "job", "quality-refresh", "--accounts", "LX,sy", "--json"]) == 0

    _, data = _parse_mino_envelope(stdout.getvalue())
    assert data["accounts"] == ["lx", "sy"]


def test_mino_json_suppresses_internal_stdout_by_default():
    class FakePortfolioService:
        def generate_report(self, **kwargs):
            print("internal log")
            return {"success": True, "report_type": kwargs["report_type"], "account": kwargs["account"]}

    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        assert mino.main(["admin", "job", "report", "daily", "--preview", "--account", "bob", "--no-service", "--json"]) == 0

    raw = stdout.getvalue()
    env, out = _parse_mino_envelope(raw)
    assert env["success"] is True
    assert out["account"] == "bob"
    assert "internal log" not in raw


def test_mino_failure_payload_returns_nonzero_exit_code():
    class FakePortfolioService:
        def generate_report(self, **_kwargs):
            return {
                "success": False,
                "error": "missing holdings table",
            }

    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        assert mino.main(["admin", "job", "report", "daily", "--preview", "--account", "bob", "--no-service", "--json"]) == 1

    env = json.loads(stdout.getvalue())
    assert env["success"] is False
    assert env["error"]["message"] == "missing holdings table"


def test_admin_ops_accounts_lists_discovered_accounts():
    class FakePortfolioService:
        def list_accounts(self, **kwargs):
            return {
                "success": True,
                "include_default": kwargs["include_default"],
                "accounts": ["alice"],
            }

    args = SimpleNamespace(
        exclude_default=True,
        no_service=True,
        require_service=False,
        service_url=None,
        service_timeout=0.5,
        json=True,
    )
    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        out = admin_ops.cmd_accounts(args)

    assert out["success"] is True
    assert out["include_default"] is False
    assert out["accounts"] == ["alice"]


def test_admin_ops_overview_passes_accounts_and_timeout():
    class FakePortfolioService:
        def multi_account_overview(self, **kwargs):
            return {
                "success": True,
                "accounts": kwargs["accounts"],
                "price_timeout": kwargs["price_timeout"],
                "include_details": kwargs["include_details"],
            }

    args = SimpleNamespace(
        accounts="alice,bob",
        timeout=7,
        details=True,
        no_service=True,
        require_service=False,
        service_url=None,
        service_timeout=0.5,
        json=True,
    )
    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        out = admin_ops.cmd_overview(args)

    assert out["success"] is True
    assert out["accounts"] == "alice,bob"
    assert out["price_timeout"] == 7
    assert out["include_details"] is True


def test_admin_ops_prefers_service_when_available():
    import src.service.client as client_module

    calls = []

    class FakeClient:
        def __init__(self, base_url=None, timeout=0.5):
            calls.append(("init", base_url, timeout))

        def get_cash(self, *, account):
            calls.append(("get_cash", account))
            return {"success": True, "account": account, "source": "service"}

    args = SimpleNamespace(
        account="bob",
        no_service=False,
        require_service=False,
        service_url="http://local",
        service_timeout=1.0,
        json=True,
    )
    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            out = admin_ops.cmd_cash(args)
    finally:
        client_module.PortfolioServiceClient = old_client

    assert out["source"] == "service"
    assert out["account"] == "bob"
    assert calls == [("init", "http://local", 1.0), ("get_cash", "bob")]


def test_admin_ops_service_response_error_does_not_fallback():
    import src.service.client as client_module
    from src.service.client import PortfolioServiceResponseError

    calls = []

    class FakeClient:
        def __init__(self, base_url=None, timeout=0.5):
            calls.append(("init", base_url, timeout))

        def get_cash(self, *, account):
            calls.append(("get_cash", account))
            raise PortfolioServiceResponseError("bad service payload")

    args = SimpleNamespace(
        account="bob",
        no_service=False,
        require_service=False,
        service_url="http://local",
        service_timeout=0.5,
        json=True,
    )
    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        with pytest.raises(PortfolioServiceResponseError, match="bad service payload"):
            admin_ops.cmd_cash(args)
    finally:
        client_module.PortfolioServiceClient = old_client

    assert calls == [("init", "http://local", 0.5), ("get_cash", "bob")]


def test_admin_ops_require_service_fails_instead_of_fallback():
    import src.service.client as client_module
    from src.service.client import PortfolioServiceUnavailable

    calls = []

    class FakeClient:
        def __init__(self, base_url=None, timeout=0.5):
            calls.append(("init", base_url, timeout))

        def get_cash(self, *, account):
            calls.append(("get_cash", account))
            raise PortfolioServiceUnavailable("down")

    args = SimpleNamespace(
        account="bob",
        no_service=False,
        require_service=True,
        service_url="http://local",
        service_timeout=0.5,
        json=True,
    )
    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        with pytest.raises(SystemExit) as exc:
            admin_ops.cmd_cash(args)
        assert "--require-service" in str(exc.value)
    finally:
        client_module.PortfolioServiceClient = old_client

    assert calls == [("init", "http://local", 0.5), ("get_cash", "bob")]


def test_admin_ops_read_unavailable_falls_back_once():
    import src.service.client as client_module
    from src.service.client import PortfolioServiceUnavailable

    calls = []

    class FakeClient:
        def __init__(self, base_url=None, timeout=0.5):
            calls.append(("client", base_url, timeout))

        def get_cash(self, *, account):
            calls.append(("service", account))
            raise PortfolioServiceUnavailable("down")

    class FakePortfolioService:
        def get_cash(self, *, account):
            calls.append(("direct", account))
            return {"success": True, "account": account, "source": "direct"}

    args = SimpleNamespace(
        account="bob",
        no_service=False,
        require_service=False,
        service_url="http://local",
        service_timeout=0.5,
        json=True,
    )
    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        stdout = io.StringIO()
        with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
            out = admin_ops.cmd_cash(args)
    finally:
        client_module.PortfolioServiceClient = old_client

    assert out["source"] == "direct"
    assert calls == [
        ("client", "http://local", 0.5),
        ("service", "bob"),
        ("direct", "bob"),
    ]


def test_mino_write_unavailable_never_falls_back():
    import src.service.client as client_module
    from src.service.client import PortfolioServiceUnavailable

    calls = []

    class FakeClient:
        def __init__(self, base_url=None, timeout=0.5):
            calls.append(("client", base_url, timeout))

        def sync_futu_holdings(self, **kwargs):
            calls.append(("service", kwargs))
            raise PortfolioServiceUnavailable("down")

    class FakePortfolioService:
        def sync_futu_holdings(self, **kwargs):
            calls.append(("direct", kwargs))
            return {"success": True, **kwargs}

    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        stdout = io.StringIO()
        with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "futu", "sync", "--account", "lx", "--service-url", "http://local", "--json"]) == 1
    finally:
        client_module.PortfolioServiceClient = old_client

    error = json.loads(stdout.getvalue())["error"]["message"]
    assert "outcome is unknown" in error
    assert "request may already have executed" in error
    assert "direct fallback was not attempted" in error
    assert "Do not blindly retry" in error
    assert "--no-service" in error
    assert calls == [
        ("client", "http://local", 0.5),
        ("service", {
            "account": "lx",
            "dry_run": True,
            "confirm": False,
            "allow_empty_stock_snapshot": False,
        }),
    ]


def test_mino_init_nav_passes_account_and_write_flags():
    class FakePortfolioService:
        def init_nav_history(self, **kwargs):
            return {
                "success": True,
                "account": kwargs["account"],
                "date": kwargs["date_str"],
                "dry_run": kwargs["dry_run"],
                "confirm": kwargs["confirm"],
            }

    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        assert mino.main([
            "admin",
            "job",
            "init-nav",
            "--account", "sy",
            "--date", "2026-04-20",
            "--write",
            "--confirm",
            "--json",
        ]) == 0

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert out["account"] == "sy"
    assert out["date"] == "2026-04-20"
    assert out["dry_run"] is False
    assert out["confirm"] is True


def test_mino_init_nav_write_requires_confirm():
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        rc = mino.main(["admin", "job", "init-nav", "--account", "hb", "--write", "--json"])
    assert rc != 0
    assert "--confirm" in json.loads(stdout.getvalue())["error"]["message"]


def test_mino_nav_record_passes_account_and_write_flags():
    class FakePortfolioService:
        def record_nav(self, **kwargs):
            return {
                "success": True,
                "account": kwargs["account"],
                "dry_run": kwargs["dry_run"],
                "confirm": kwargs["confirm"],
                "overwrite_existing": kwargs["overwrite_existing"],
                "use_bulk_persist": kwargs["use_bulk_persist"],
                "price_timeout": kwargs["price_timeout"],
            }

    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        assert mino.main([
            "admin",
            "job",
            "nav-record",
            "--account", "alice",
            "--timeout", "9",
            "--write",
            "--confirm",
            "--no-overwrite",
            "--use-bulk-persist",
            "--no-service",
            "--json",
        ]) == 0

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert out["account"] == "alice"
    assert out["dry_run"] is False
    assert out["confirm"] is True
    assert out["overwrite_existing"] is False
    assert out["use_bulk_persist"] is True
    assert out["price_timeout"] == 9


def test_mino_nav_record_write_requires_confirm():
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        rc = mino.main(["admin", "job", "nav-record", "--account", "hb", "--write", "--json"])
    assert rc != 0
    assert "--confirm" in json.loads(stdout.getvalue())["error"]["message"]


def test_mino_daily_runs_nav_record_and_distribution():
    import src.service.application as app_module

    calls = []

    class FakePortfolioService:
        def daily_report_bundle(self, **kwargs):
            calls.append(("daily_report_bundle", kwargs))
            return {
                "success": True,
                "nav_result": {
                    "success": True,
                    "date": "2026-05-23",
                    "nav": 1.2345,
                    "shares": 100,
                    "total_value": 123.45,
                    "dry_run": kwargs["dry_run"],
                },
                "distribution": {
                    "success": True,
                    "total_value": 123.45,
                    "by_type": [{"type": "stock", "value": 100, "ratio": 0.81}],
                },
            }

    old_service = app_module.PortfolioService
    stdout = io.StringIO()
    try:
        app_module.PortfolioService = FakePortfolioService
        with redirect_stdout(stdout):
            assert mino.main(["admin", "job", "daily", "--account", "alice", "--timeout", "8", "--no-service", "--json"]) == 0
    finally:
        app_module.PortfolioService = old_service

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert out["command"] == "daily"
    assert out["account"] == "alice"
    assert out["dry_run"] is True
    assert out["nav"]["nav"] == "1.2345"
    assert out["distribution"]["by_type"][0]["type"] == "stock"
    assert calls == [
        ("daily_report_bundle", {
            "account": "alice",
            "price_timeout": 8,
            "dry_run": True,
            "confirm": False,
            "overwrite_existing": False,
            "use_bulk_persist": False,
        }),
    ]


def test_mino_daily_write_requires_confirm():
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        rc = mino.main(["admin", "job", "daily", "--account", "hb", "--write", "--json"])
    assert rc != 0
    assert "--confirm" in json.loads(stdout.getvalue())["error"]["message"]


def test_mino_daily_failure_payload_returns_nonzero_exit_code():
    import src.service.application as app_module

    class FakePortfolioService:
        def daily_report_bundle(self, **_kwargs):
            return {"success": False, "error": "nav failed"}

    old_service = app_module.PortfolioService
    stdout = io.StringIO()
    try:
        app_module.PortfolioService = FakePortfolioService
        with redirect_stdout(stdout):
            assert mino.main(["admin", "job", "daily", "--account", "alice", "--no-service", "--json"]) == 1
    finally:
        app_module.PortfolioService = old_service

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is False
    assert out["status"] == "failed"
    assert out["nav"]["error"] == "nav failed"


def test_admin_ops_positions_distribution_flags_and_group_cash():
    import src.service.client as client_module

    calls = []

    class FakeClient:
        def __init__(self, base_url=None, timeout=0.5):
            calls.append(("init", base_url, timeout))

        def get_distribution(
            self,
            *,
            account=None,
            accounts=None,
            by_asset=False,
            include_value=True,
            group_cash=False,
        ):
            calls.append(("get_distribution", account, accounts, by_asset, include_value, group_cash))
            return {"success": True, "by_asset": [], "source": "service"}

    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        for ns in (
            SimpleNamespace(account="bob", accounts=None, by_asset=False, no_value=False, group_cash=False, no_service=False, require_service=False, service_url="http://local", service_timeout=0.5, json=True),
            SimpleNamespace(account=None, accounts="alice,bob", by_asset=True, no_value=True, group_cash=False, no_service=False, require_service=False, service_url="http://local", service_timeout=0.5, json=True),
            SimpleNamespace(account=None, accounts="lx,sy", by_asset=False, no_value=False, group_cash=True, no_service=False, require_service=False, service_url="http://local", service_timeout=0.5, json=True),
        ):
            with redirect_stdout(io.StringIO()):
                assert admin_ops.cmd_positions_distribution(ns)["success"] is True
    finally:
        client_module.PortfolioServiceClient = old_client

    assert calls == [
        ("init", "http://local", 0.5),
        ("get_distribution", "bob", None, False, True, False),
        ("init", "http://local", 0.5),
        ("get_distribution", None, "alice,bob", True, False, False),
        ("init", "http://local", 0.5),
        ("get_distribution", None, "lx,sy", True, True, True),
    ]


def test_mino_nav_record_prefers_service_when_available():
    import src.service.client as client_module

    calls = []

    class FakeClient:
        def __init__(self, base_url=None, timeout=0.5):
            calls.append(("init", base_url, timeout))

        def record_nav(self, **kwargs):
            calls.append(("record_nav", kwargs))
            return {"success": True, "source": "service", **kwargs}

    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            assert mino.main([
                "admin",
                "job",
                "nav-record",
                "--account", "alice",
                "--timeout", "9",
                "--write",
                "--confirm",
                "--no-overwrite",
                "--use-bulk-persist",
                "--run-id", "run-nav-1",
                "--service-url", "http://local",
                "--json",
            ]) == 0
    finally:
        client_module.PortfolioServiceClient = old_client

    _, out = _parse_mino_envelope(stdout.getvalue())
    assert out["source"] == "service"
    assert out["account"] == "alice"
    assert calls == [
        ("init", "http://local", 0.5),
        ("record_nav", {
            "account": "alice",
            "price_timeout": 9,
            "dry_run": False,
            "confirm": True,
            "overwrite_existing": False,
            "use_bulk_persist": True,
            "run_id": "run-nav-1",
        }),
    ]


def test_mino_daily_prefers_service_for_nav_and_distribution():
    import src.service.client as client_module

    calls = []

    class FakeClient:
        def __init__(self, base_url=None, timeout=0.5):
            calls.append(("init", base_url, timeout))

        def daily_report_bundle(self, **kwargs):
            calls.append(("daily_report_bundle", kwargs))
            return {
                "success": True,
                "run_id": kwargs["run_id"],
                "nav_result": {"success": True, "nav": 1.23, "dry_run": kwargs["dry_run"], "run_id": kwargs["run_id"]},
                "distribution": {"success": True, "total_value": 10},
            }

    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            assert mino.main(["admin", "job", "daily", "--account", "alice", "--timeout", "8", "--run-id", "run-daily-1", "--service-url", "http://local", "--json"]) == 0
    finally:
        client_module.PortfolioServiceClient = old_client

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert out["nav"]["nav"] == "1.23"
    assert out["run_id"] == "run-daily-1"
    assert calls == [
        ("init", "http://local", 0.5),
        ("daily_report_bundle", {
            "account": "alice",
            "price_timeout": 8,
            "dry_run": True,
            "confirm": False,
            "overwrite_existing": False,
            "use_bulk_persist": False,
            "run_id": "run-daily-1",
        }),
    ]


def test_mino_daily_job_prefers_service_client(nav_scope_config):
    nav_scope_config(["alice", "bob"])
    import src.service.client as client_module

    calls = []

    class FakeClient:
        def __init__(self, base_url=None, timeout=0.5):
            calls.append(("init", base_url, timeout))

        def daily_nav_job(self, **kwargs):
            calls.append(("daily_nav_job", kwargs))
            return {"success": True, "status": "completed", "summary": {"dry_run": 2}, "items": [], **kwargs}

    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            assert mino.main([
                "admin",
                "job",
                "daily-job",
                "--accounts", "alice,bob",
                "--nav-date", "2026-05-22",
                "--timeout", "9",
                "--overwrite",
                "--force-non-business-day",
                "--run-id", "run-job-1",
                "--service-url", "http://local",
                "--json",
            ]) == 0
    finally:
        client_module.PortfolioServiceClient = old_client

    _, out = _parse_mino_envelope(stdout.getvalue())
    assert out["status"] == "completed"
    assert calls == [
        ("init", "http://local", 0.5),
        ("daily_nav_job", {
            "accounts": "alice,bob",
            "nav_date": "2026-05-22",
            "price_timeout": 9,
            "dry_run": True,
            "confirm": False,
            "overwrite_existing": True,
            "use_bulk_persist": False,
            "sync_futu_cash_mmf": False,
            "force_non_business_day": True,
            "run_id": "run-job-1",
        }),
    ]


def test_mino_daily_job_passes_valuation_reference(nav_scope_config):
    nav_scope_config(["lx"])
    import src.service.client as client_module

    calls = []

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        def daily_nav_job(self, **kwargs):
            calls.append(kwargs)
            return {"success": True, "status": "completed", "items": []}

    old_client = client_module.PortfolioServiceClient
    try:
        client_module.PortfolioServiceClient = FakeClient
        with redirect_stdout(io.StringIO()):
            assert mino.main([
                "admin",
                "job",
                "daily-job",
                "--account", "lx",
                "--nav-date", "2026-08-13",
                "--valuation-ref", "nav-valuation-evidence:v1:lx:2026-08-13:" + "1" * 64,
                "--json",
            ]) == 0
    finally:
        client_module.PortfolioServiceClient = old_client

    assert calls[0]["account"] == "lx"
    assert calls[0]["nav_date"] == "2026-08-13"
    assert calls[0]["valuation_ref"].startswith("nav-valuation-evidence:v1:lx:")


def test_mino_historical_evidence_preview_and_write_guard():
    calls = []

    class FakePortfolioService:
        def prepare_historical_nav_valuation_evidence(self, **kwargs):
            calls.append(kwargs)
            return {
                "success": True,
                "status": "preview",
                "artifact_digest": "a" * 64,
            }

    base = [
        "admin",
        "job",
        "nav-evidence",
        "--account", "lx",
        "--nav-date", "2026-08-13",
        "--source-run-id", "daily-nav-job-source:lx",
        "--expected-holdings-digest", "1" * 64,
        "--expected-cash-flow-fingerprint", "2" * 64,
        "--source-effect-store-revision", "cfs_source",
        "--valuation-as-of", "2026-08-14T08:11:45.216546",
        "--usdcny", "6.757",
        "--hkdcny", "0.8611",
    ]
    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        assert mino.main([*base, "--json"]) == 0

    _, data = _parse_mino_envelope(stdout.getvalue())
    assert data["status"] == "preview"
    assert calls[0]["write"] is False

    stdout2 = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout2):
        rc = mino.main([*base, "--write", "--json"])
    assert rc != 0
    assert "--confirm and --expected-digest" in json.loads(stdout2.getvalue())["error"]["message"]


def test_mino_config_inspect_outputs_yaml_sources_and_redacts_secrets():
    from src import config

    with TemporaryDirectory() as tmp:
        config_file = Path(tmp) / "config.yaml"
        config_file.write_text(
            """
account: lx
feishu:
  app_secret: secret123456
""",
            encoding="utf-8",
        )

        patch = MonkeyPatch()
        stdout = io.StringIO()
        try:
            patch.setenv(config.CONFIG_FILE_ENV, str(config_file))
            patch.delenv("MINO_ACCOUNT", raising=False)
            patch.delenv("PORTFOLIO_ACCOUNT", raising=False)
            patch.delenv("FEISHU_APP_SECRET", raising=False)
            config.reload_config()

            with redirect_stdout(stdout):
                assert mino.main([
                    "admin",
                    "config",
                    "inspect",
                    "--keys", "account,feishu.app_secret",
                    "--json",
                ]) == 0
        finally:
            patch.undo()
            config.reload_config()

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert out["config_format"] == "yaml"
    assert out["values"]["account"]["value"] == "lx"
    assert out["values"]["feishu.app_secret"]["value"] == "sec...456"
    assert out["values"]["feishu.app_secret"]["source"] == f"legacy-file:{config_file}"


def test_mino_admin_ls_shows_configured_accounts_without_broker_account_ids():
    from src import config

    with TemporaryDirectory() as tmp:
        config_file = Path(tmp) / "config.yaml"
        config_file.write_text(
            "account: lx\nquality:\n  accounts: [lx, sy]\nfutu:\n"
            "  profiles:\n    lx:\n      acc_id: 123456789\n",
            encoding="utf-8",
        )
        patch = MonkeyPatch()
        stdout = io.StringIO()
        try:
            patch.setenv(config.CONFIG_FILE_ENV, str(config_file))
            patch.setattr(admin_ops, "_futu_sdk", lambda: SimpleNamespace(__name__="futu", __version__="test"))
            config.reload_config()
            with redirect_stdout(stdout):
                assert mino.main(["admin", "ls", "--json"]) == 0
            _, result = _parse_mino_envelope(stdout.getvalue())
            assert result["account"]["value"] == "lx"
            assert result["quality_accounts"]["values"] == ["lx", "sy"]
            assert result["futu_accounts"]["values"] == ["lx"]
            assert result["futu_sdk"] == {"importable": True, "module": "futu", "version": "test"}
            assert "mino admin config futu-preflight" in result["next_steps"]
            assert "123456789" not in stdout.getvalue()

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                assert mino.main(["admin", "config", "inspect", "--keys", "futu.profiles", "--show-secrets", "--json"]) == 0
            _, insp = _parse_mino_envelope(stdout.getvalue())
            assert insp["values"]["futu.profiles"]["value"] == ["lx"]
            assert "123456789" not in stdout.getvalue()
        finally:
            patch.undo()
            config.reload_config()


def test_mino_admin_ls_rejects_invalid_config_without_echoing_yaml(caplog):
    from src import config

    with TemporaryDirectory() as tmp:
        config_file = Path(tmp) / "config.yaml"
        config_file.write_text("secret: [private-value\n", encoding="utf-8")
        patch = MonkeyPatch()
        stdout = io.StringIO()
        try:
            patch.setenv(config.CONFIG_FILE_ENV, str(config_file))
            config.reload_config()
            with redirect_stdout(stdout):
                assert mino.main(["admin", "ls", "--json"]) == 1
            env = json.loads(stdout.getvalue())
            assert env["success"] is False
            assert env["error"]["message"] == "config file is unreadable or invalid"
            assert "private-value" not in stdout.getvalue()
            assert "private-value" not in caplog.text
        finally:
            patch.undo()
            config.reload_config()


def test_mino_config_init_previews_creates_once_and_reads_back():
    from src import config

    with TemporaryDirectory() as tmp:
        config_file = Path(tmp) / ".mino" / "config.yaml"
        patch = MonkeyPatch()
        try:
            patch.setenv("HOME", tmp)
            patch.delenv(config.CONFIG_FILE_ENV, raising=False)
            patch.setattr(config, "_CONFIG_FILE", config._DEFAULT_CONFIG_FILE_AT_IMPORT)
            assert config.get_config_file() == config_file
            config.reload_config()
            for argv, expected_status, expected_code in (
                (["admin", "config", "init"], "preview", 0),
                (["admin", "config", "init", "--apply"], "confirmation_required", 1),
                (["admin", "config", "init", "--apply", "--confirm"], "created", 0),
            ):
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    assert mino.main([*argv, "--json"]) == expected_code
                _, payload = _parse_mino_envelope(stdout.getvalue())
                assert payload["status"] == expected_status
                if expected_status != "created":
                    assert not config_file.parent.exists()
            assert config_file.read_bytes() == (admin_ops.REPO_ROOT / "config.example.yaml").read_bytes()
            assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
            assert config.get("account") == "demo"
            config_file.write_text("account: custom\n", encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                assert mino.main(["admin", "config", "init", "--apply", "--confirm", "--json"]) == 0
            _, unchanged = _parse_mino_envelope(stdout.getvalue())
            assert unchanged["status"] == "unchanged"
            assert config_file.read_text(encoding="utf-8") == "account: custom\n"
        finally:
            patch.undo()
            config.reload_config()


def test_mino_config_init_parent_file_is_write_failed(tmp_path, monkeypatch):
    from src import config

    parent = tmp_path / "blocked"
    parent.write_text("keep", encoding="utf-8")
    monkeypatch.setenv(config.CONFIG_FILE_ENV, str(parent / "config.yaml"))
    try:
        config.reload_config()
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            assert mino.main(["admin", "config", "init", "--apply", "--confirm", "--json"]) == 1
        _, payload = _parse_mino_envelope(stdout.getvalue())
        assert payload["status"] == "write_failed"
        assert parent.read_text(encoding="utf-8") == "keep"
    finally:
        monkeypatch.undo()
        config.reload_config()


def test_mino_config_inspect_never_discloses_feishu_secret_with_show_secrets():
    from src import config

    with TemporaryDirectory() as tmp:
        credential_dir = Path(tmp) / "credentials"
        credential_dir.mkdir()
        config_file = Path(tmp) / "config.yaml"
        config_file.write_text("{}\n", encoding="utf-8")
        secret = "never-return-this-feishu-secret"
        (credential_dir / config.AGENT_APP_SECRET_CREDENTIAL).write_text(secret, encoding="utf-8")
        listener_secret = "never-return-listener-secret"
        (credential_dir / config.LISTENER_APP_SECRET_CREDENTIAL).write_text(listener_secret, encoding="utf-8")
        patch = MonkeyPatch()
        stdout = io.StringIO()
        try:
            patch.setenv(config.CONFIG_FILE_ENV, str(config_file))
            patch.setenv("CREDENTIALS_DIRECTORY", str(credential_dir))
            patch.setenv("FEISHU_AGENT_APP_ID", "cli_agent_private")
            patch.setenv("FEISHU_AGENT_OPEN_ID", "ou_private_user")
            patch.setenv("FEISHU_LISTENER_APP_ID", "cli_listener_private")
            config.reload_config()
            with redirect_stdout(stdout):
                assert mino.main(
                    [
                        "admin",
                        "config",
                        "inspect",
                        "--keys",
                        "feishu.agent.app_id,feishu.agent.app_secret,"
                        "feishu.agent.open_id,"
                        "feishu.listener.app_id,"
                        "feishu.listener.app_secret",
                        "--show-secrets",
                        "--json",
                    ]
                ) == 0
        finally:
            patch.undo()
            config.reload_config()

        encoded = stdout.getvalue()
        _, out = _parse_mino_envelope(encoded)
        assert secret not in encoded
        assert listener_secret not in encoded
        assert "cli_agent_private" not in encoded
        assert "cli_listener_private" not in encoded
        assert "ou_private_user" not in encoded
        assert out["values"]["feishu.agent.app_id"]["value"] == "cli...ate"
        assert out["values"]["feishu.agent.app_secret"]["value"] == "nev...ret"
        assert out["values"]["feishu.agent.open_id"]["value"] == "ou_...ser"
        assert out["values"]["feishu.listener.app_id"]["value"] == "cli...ate"
        assert out["values"]["feishu.listener.app_secret"]["value"] == "nev...ret"


def test_mino_config_doctor_rejects_invalid_secure_mode_without_secret_leak():
    stdout = io.StringIO()
    patch = MonkeyPatch()
    try:
        patch.setenv("MINO_REQUIRE_SECURE_FEISHU_CREDENTIALS", "treu")
        patch.delenv("PM_REQUIRE_SECURE_FEISHU_CREDENTIALS", raising=False)
        patch.setenv("FEISHU_APP_SECRET", "doctor-plaintext-must-not-leak")
        patch.delenv("CREDENTIALS_DIRECTORY", raising=False)
        with redirect_stdout(stdout):
            assert mino.main(["admin", "config", "doctor", "--json"]) == 1
    finally:
        patch.undo()

    encoded = stdout.getvalue()
    _, out = _parse_mino_envelope(encoded)
    assert "doctor-plaintext-must-not-leak" not in encoded
    assert {
        (issue["key"], issue["error"])
        for issue in out["issues"]
    } >= {("feishu.credentials.secure_mode", "invalid_secure_mode")}
    assert out["secure_feishu_required"] is True
    assert out["secure_feishu_mode_valid"] is False


def test_mino_config_doctor_can_require_both_secure_feishu_roles():
    from src import config

    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        config_file = root / "config.yaml"
        config_file.write_text(
            """
feishu:
  app_token: appToken
  agent:
    app_id: cli_agent
    open_id: ou_user
  listener:
    app_id: cli_listener
  tables:
    holdings: appToken/tbl_holdings
    nav_history: appToken/tbl_nav
    cash_flow: appToken/tbl_cash
    holdings_snapshot: appToken/tbl_snapshot
""",
            encoding="utf-8",
        )
        credential_dir = root / "credentials"
        credential_dir.mkdir()
        (credential_dir / config.AGENT_APP_SECRET_CREDENTIAL).write_text("agent-secret", encoding="utf-8")
        (credential_dir / config.LISTENER_APP_SECRET_CREDENTIAL).write_text("listener-secret", encoding="utf-8")
        patch = MonkeyPatch()
        stdout = io.StringIO()
        try:
            patch.setenv(config.CONFIG_FILE_ENV, str(config_file))
            patch.setenv("CREDENTIALS_DIRECTORY", str(credential_dir))
            config.reload_config()
            with redirect_stdout(stdout):
                assert mino.main(["admin", "config", "doctor", "--require-secure-feishu", "--json"]) == 0
        finally:
            patch.undo()
            config.reload_config()

    env, out = _parse_mino_envelope(stdout.getvalue())
    encoded = json.dumps(out, ensure_ascii=False)
    assert env["success"] is True
    assert out["secure_feishu_required"] is True
    assert "agent-secret" not in encoded
    assert "listener-secret" not in encoded


def test_mino_config_doctor_returns_nonzero_for_missing_deploy_config():
    from src import config

    with TemporaryDirectory() as tmp:
        config_file = Path(tmp) / "config.yaml"
        config_file.write_text("account: lx\n", encoding="utf-8")

        patch = MonkeyPatch()
        stdout = io.StringIO()
        try:
            patch.setenv(config.CONFIG_FILE_ENV, str(config_file))
            for key in config.REQUIRED_DAILY_JOB_KEYS:
                env_key = config.ENV_MAP.get(key)
                if env_key:
                    patch.delenv(env_key, raising=False)
            config.reload_config()

            with redirect_stdout(stdout):
                assert mino.main(["admin", "config", "doctor", "--json"]) == 1
        finally:
            patch.undo()
            config.reload_config()

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is False
    assert {issue["key"] for issue in out["issues"]} >= set(config.REQUIRED_DAILY_JOB_KEYS)


def test_mino_futu_sync_defaults_to_dry_run_and_passes_safety_flags():
    calls = []

    class FakePortfolioService:
        def sync_futu_holdings(self, **kwargs):
            calls.append(kwargs)
            return {"success": True, **kwargs}

    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        assert mino.main(["admin", "audit", "futu", "sync", "--account", "lx", "--no-service", "--json"]) == 0

    _, out = _parse_mino_envelope(stdout.getvalue())
    assert out["dry_run"] is True
    assert calls == [{
        "account": "lx",
        "dry_run": True,
        "confirm": False,
        "allow_empty_stock_snapshot": False,
    }]


def test_mino_futu_accounts_is_direct_read_only_and_requires_explicit_market(monkeypatch):
    calls = []

    class FakeProvider:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def discover_accounts(self):
            return {
                "success": True,
                "read_only": True,
                "accounts": [{"acc_id": 123, "trd_env": "REAL"}],
            }

    import src.app as app_module

    monkeypatch.setattr(app_module, "FutuOpenApiBalanceProvider", FakeProvider)
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        assert mino.main(["admin", "audit", "futu", "accounts", "--market", "US", "--json"]) == 0

    _, data = _parse_mino_envelope(stdout.getvalue())
    assert data["read_only"] is True
    assert calls == [{"trd_market": "US", "verify_account": False}]

    stdout_err = io.StringIO()
    with redirect_stdout(stdout_err):
        assert mino.main(["admin", "audit", "futu", "accounts", "--json"]) == 2


def test_mino_futu_accounts_returns_safe_error_without_upstream_details(monkeypatch):
    class FailingProvider:
        def __init__(self, **kwargs):
            pass

        def discover_accounts(self):
            raise RuntimeError("sensitive upstream detail")

    import src.app as app_module

    monkeypatch.setattr(app_module, "FutuOpenApiBalanceProvider", FailingProvider)
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        assert mino.main(["admin", "audit", "futu", "accounts", "--market", "US", "--json"]) == 1

    output = stdout.getvalue()
    assert "FUTU_ACCOUNT_DISCOVERY_FAILED" in output
    assert "sensitive upstream detail" not in output


def test_mino_futu_sync_write_and_empty_override_require_confirm():
    for argv in (
        ["admin", "audit", "futu", "sync", "--account", "lx", "--write", "--json"],
        ["admin", "audit", "futu", "sync", "--account", "lx", "--allow-empty-stock-snapshot", "--json"],
    ):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = mino.main(argv)
        assert rc != 0
        assert "confirm" in json.loads(stdout.getvalue())["error"]["message"].lower()


def test_mino_compensation_list_outputs_folded_tasks():
    import src.app.compensation_service as compensation_module

    class FakeCompensationService:
        def list_tasks(self, include_resolved=False):
            assert include_resolved is False
            return [{"task_id": "repair-1", "status": "PENDING", "supported": True}]

    old = compensation_module.CompensationService
    compensation_module.CompensationService = FakeCompensationService
    stdout = io.StringIO()
    try:
        with redirect_stdout(stdout):
            assert mino.main(["admin", "audit", "compensation", "list", "--json"]) == 0
    finally:
        compensation_module.CompensationService = old

    _, out = _parse_mino_envelope(stdout.getvalue())
    assert out["count"] == 1
    assert out["tasks"][0]["task_id"] == "repair-1"


def test_mino_compensation_retry_requires_confirm():
    stdout = io.StringIO()
    with redirect_stdout(stdout):
        rc = mino.main(["admin", "audit", "compensation", "retry", "--task-id", "repair-1", "--json"])
    assert rc != 0
    assert "--confirm" in json.loads(stdout.getvalue())["error"]["message"]


def test_mino_compensation_retry_calls_local_recovery_service():
    class FakeCompensation:
        def retry(self, task_id, confirm=False):
            return {"success": True, "task_id": task_id, "status": "RESOLVED", "confirm": confirm}

    class FakePortfolioService:
        def __init__(self):
            self.portfolio = type("Portfolio", (), {"compensation": FakeCompensation()})()

    stdout = io.StringIO()
    with _PortfolioServicePatch(FakePortfolioService), redirect_stdout(stdout):
        assert mino.main([
            "admin", "audit", "compensation", "retry", "--task-id", "repair-1", "--confirm", "--json",
        ]) == 0

    env, out = _parse_mino_envelope(stdout.getvalue())
    assert env["success"] is True
    assert out == {"task_id": "repair-1", "status": "RESOLVED", "confirm": True}


def test_mino_manual_nav_commands_default_to_no_overwrite_and_require_explicit_opt_in():
    parser, _ = build_parser_and_registry()

    nav_default = parser.parse_args(["admin", "job", "nav-record"])
    daily_default = parser.parse_args(["admin", "job", "daily"])
    nav_overwrite = parser.parse_args(["admin", "job", "nav-record", "--overwrite"])
    daily_overwrite = parser.parse_args(["admin", "job", "daily", "--overwrite"])
    legacy_no_overwrite = parser.parse_args(["admin", "job", "nav-record", "--no-overwrite"])

    assert nav_default.overwrite is False
    assert daily_default.overwrite is False
    assert nav_overwrite.overwrite is True
    assert daily_overwrite.overwrite is True
    assert legacy_no_overwrite.overwrite is False


def test_mino_cash_flow_duplicates_is_fresh_read_only_audit():
    import src.feishu_storage as storage_module

    calls = []

    class FakeStorage:
        def audit_cash_flow_duplicates(self, *, account=None):
            calls.append(("audit", account))
            return {
                "success": True,
                "read_only": True,
                "account": account,
                "duplicate_group_count": 1,
                "duplicate_groups": [{"record_ids": ["cf_1", "cf_2"]}],
            }

    old_storage = storage_module.FeishuStorage
    stdout = io.StringIO()
    try:
        storage_module.FeishuStorage = FakeStorage
        with redirect_stdout(stdout):
            assert mino.main([
                "admin",
                "audit",
                "cash-flow",
                "duplicates",
                "--account",
                "lx",
                "--json",
            ]) == 0
    finally:
        storage_module.FeishuStorage = old_storage

    _, result = _parse_mino_envelope(stdout.getvalue())
    assert result["read_only"] is True
    assert result["duplicate_groups"][0]["record_ids"] == ["cf_1", "cf_2"]
    assert calls == [("audit", "lx")]


def test_mino_manual_fx_date_mismatch_records_zero_confirmation():
    import src.app.operation_state_store as state_module
    import src.feishu_storage as storage_module

    confirmation_calls = []
    reconcile_calls = []

    class FakeStorage:
        def reconcile_cash_flows(self, **kwargs):
            reconcile_calls.append(kwargs)
            return {
                "success": False,
                "reason_code": "cash_flow_readback_not_verified",
                "partial_write_possible": False,
                "rows": [{
                    "record_id": "cf_usd",
                    "status": "error",
                    "error": "exchange_rate_date must equal cash_flow flow_date",
                }],
            }

    class FakeOperationStore:
        def record_fx_confirmation(self, **kwargs):
            confirmation_calls.append(kwargs)
            return "should-not-exist"

    old_storage = storage_module.FeishuStorage
    old_store = state_module.OperationStateStore
    stdout = io.StringIO()
    try:
        storage_module.FeishuStorage = FakeStorage
        state_module.OperationStateStore = FakeOperationStore
        with redirect_stdout(stdout):
            assert mino.main([
                "admin",
                "audit",
                "cash-flow",
                "reconcile",
                "--record-id", "cf_usd",
                "--exchange-rate", "7.2",
                "--rate-date", "2026-07-25",
                "--rate-source", "bank:receipt-1",
                "--apply",
                "--confirm",
                "--json",
            ]) == 1
    finally:
        storage_module.FeishuStorage = old_storage
        state_module.OperationStateStore = old_store

    assert reconcile_calls[0]["rate_date"] == date(2026, 7, 25)
    assert confirmation_calls == []
    _, result = _parse_mino_envelope(stdout.getvalue())
    assert result["reason_code"] == "cash_flow_readback_not_verified"
    assert result["partial_write_possible"] is False


def test_mino_placeholder_fx_source_records_zero_confirmation():
    import src.app.operation_state_store as state_module
    import src.feishu_storage as storage_module

    confirmation_calls = []

    class FakeStorage:
        def reconcile_cash_flows(self, **_kwargs):
            raise ValueError("exchange_rate_source must be traceable text")

    class FakeOperationStore:
        def record_fx_confirmation(self, **kwargs):
            confirmation_calls.append(kwargs)
            return "should-not-exist"

    old_storage = storage_module.FeishuStorage
    old_store = state_module.OperationStateStore
    stdout = io.StringIO()
    try:
        storage_module.FeishuStorage = FakeStorage
        state_module.OperationStateStore = FakeOperationStore
        with redirect_stdout(stdout):
            rc = mino.main([
                "admin",
                "audit",
                "cash-flow",
                "reconcile",
                "--record-id", "cf_usd",
                "--exchange-rate", "7.2",
                "--rate-date", "2026-07-26",
                "--rate-source", "unknown",
                "--apply",
                "--confirm",
                "--json",
            ])
        assert rc != 0
        assert "traceable text" in json.loads(stdout.getvalue())["error"]["message"]
    finally:
        storage_module.FeishuStorage = old_storage
        state_module.OperationStateStore = old_store

    assert confirmation_calls == []


def test_mino_manual_fx_confirmation_binds_observed_generated_fingerprint():
    import src.app.operation_state_store as state_module
    import src.feishu_storage as storage_module

    confirmation_calls = []

    class FakeStorage:
        def reconcile_cash_flows(self, **_kwargs):
            return {
                "success": True,
                "rows": [{
                    "record_id": "cf_usd",
                    "status": "ok",
                    "completion_state": "completed",
                    "readback_verified": True,
                    "generated_fingerprint": "generated-fingerprint-1",
                    "exchange_rate": 7.2,
                    "cny_amount": 720.0,
                    "fx_evidence": {
                        "exchange_rate_date": "2026-07-26",
                        "exchange_rate_source": "bank:receipt-1",
                        "exchange_rate_evidence_type": "manual_supplement",
                    },
                }],
            }

    class FakeOperationStore:
        def record_fx_confirmation(self, **kwargs):
            confirmation_calls.append(kwargs)
            return "confirmation-1"

    old_storage = storage_module.FeishuStorage
    old_store = state_module.OperationStateStore
    stdout = io.StringIO()
    try:
        storage_module.FeishuStorage = FakeStorage
        state_module.OperationStateStore = FakeOperationStore
        with redirect_stdout(stdout):
            assert mino.main([
                "admin",
                "audit",
                "cash-flow",
                "reconcile",
                "--record-id", "cf_usd",
                "--exchange-rate", "7.2",
                "--rate-date", "2026-07-26",
                "--rate-source", "bank:receipt-1",
                "--apply",
                "--confirm",
                "--json",
            ]) == 0
    finally:
        storage_module.FeishuStorage = old_storage
        state_module.OperationStateStore = old_store

    _, result = _parse_mino_envelope(stdout.getvalue())
    assert result["fx_confirmation_id"] == "confirmation-1"
    assert confirmation_calls[0]["record_id"] == "cf_usd"
    assert confirmation_calls[0]["source_hash"] == "generated-fingerprint-1"


@pytest.mark.parametrize("invalid_cash", [False, True])
def test_cash_baseline_init_uses_narrow_read_before_database_creation(tmp_path, monkeypatch, invalid_cash):
    from src import config
    import src.feishu_storage as storage_module
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    from tests.test_holdings_preload_minimal import StubHoldingsClient, StubLocalHoldingsIndexCache, _cash_record

    monkeypatch.setattr(config, "get_data_dir", lambda: tmp_path)
    original_get = config.get
    monkeypatch.setattr(
        config,
        "get",
        lambda key, default=None: "2026-10-01" if key == "cash_flow.effects.cutover_date" else original_get(key, default),
    )
    client = StubHoldingsClient([
        _cash_record(quantity="NaN" if invalid_cash else 100),
        _cash_record("rec_fund", asset_id="011609", asset_type="fund", asset_name=None),
    ])
    storage = storage_module.FeishuStorage(client=client, local_holdings_index_cache=StubLocalHoldingsIndexCache())
    monkeypatch.setattr(storage, "get_cash_flows", lambda: [])
    monkeypatch.setattr(storage_module, "FeishuStorage", lambda: storage)
    path = CashFlowEffectStore.resolve_db_path()
    command = ["admin", "audit", "cash-flow", "effects", "init", "--cutover-date", "2026-10-01", "--confirm", "--json"]
    stdout = io.StringIO()
    if invalid_cash:
        with redirect_stdout(stdout):
            rc = mino.main(command)
        assert rc != 0
        assert not path.exists()
    else:
        with redirect_stdout(stdout):
            assert mino.main(command) == 0
        assert CashFlowEffectStore(path).list_fingerprints()[0]["last_confirmed_amount"] == "100.00"


@pytest.mark.parametrize("formatter", [admin_ops._money, admin_ops._pct, admin_ops._qty])
@pytest.mark.parametrize("value", [None, "", "invalid", float("nan"), float("inf")])
def test_human_numbers_do_not_turn_unknown_into_zero(formatter, value):
    assert formatter(value) == "—"


def test_human_zero_and_machine_json_remain_real_values(capsys):
    assert admin_ops._money(0) == "¥0.00"
    assert admin_ops._pct(0) == "0.00%"
    assert admin_ops._qty(0) == "0.0000"
    admin_ops._dump({"amount": None, "zero": 0}, True)
    assert json.loads(capsys.readouterr().out) == {"amount": None, "zero": 0}
