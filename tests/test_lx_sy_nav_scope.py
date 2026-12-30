"""Configured nav.accounts business scope guards for scheduled jobs, service, HTTP, and CLI."""
import json
from types import SimpleNamespace

import pytest

from src.app.daily_nav_job_service import DailyNavJobService
from tests.test_portfolio_scheduled_job import _run


@pytest.fixture(autouse=True)
def _explicit_scoped_nav_accounts(nav_scope_config):
    """Explicitly configure two active accounts for this module's scope tests."""
    nav_scope_config(["alpha", "beta"])


def test_scheduled_normal_and_resume_are_two_accounts(tmp_path):
    for mode in ("morning", "morning-resume"):
        directory = tmp_path / mode
        directory.mkdir()
        result, calls, _ = _run(
            directory,
            mode,
            env_update={"MOCK_NAV_ACCOUNTS": "alpha,beta", "MOCK_FUTU_ACCOUNTS": "alpha,beta"},
        )
        assert result.returncode == 0
        assert calls[-1] == "admin job daily-job --accounts alpha,beta --write --confirm --json --no-service|port=unset"


def test_daily_explicit_out_of_scope_account_is_rejected_before_calendar_or_storage():
    service = DailyNavJobService.__new__(DailyNavJobService)
    # No dependencies are initialized: invalid scope must be rejected first.
    with pytest.raises(ValueError, match="nav.accounts"):
        service.run(accounts=["alpha", "archived"], include_disabled_accounts=True, sync_futu_cash_mmf=True)


def test_configured_custom_scope_and_empty_configuration(monkeypatch):
    from src import config
    from src.app.nav_account_scope import nav_accounts, resolve_nav_accounts

    original = config.get
    monkeypatch.setattr(config, "get", lambda key, default=None: ["alice", "bob"] if key == "nav.accounts" else original(key, default))
    assert nav_accounts() == ["alice", "bob"]
    assert resolve_nav_accounts("alice") == ["alice"]
    with pytest.raises(ValueError, match="nav.accounts"):
        resolve_nav_accounts("alpha")
    monkeypatch.setattr(config, "get", lambda key, default=None: [] if key == "nav.accounts" else original(key, default))
    with pytest.raises(ValueError, match="non-empty"):
        resolve_nav_accounts()
    # Unconfigured (None) must fail closed and never guess implicit accounts.
    monkeypatch.setattr(config, "get", lambda key, default=None: None if key == "nav.accounts" else original(key, default))
    with pytest.raises(ValueError, match="explicitly configured"):
        nav_accounts()
    with pytest.raises(ValueError, match="explicitly configured"):
        resolve_nav_accounts()
    # Non-list / invalid element types must also fail closed.
    for bad in (123, {"a": 1}, [True], [None]):
        monkeypatch.setattr(config, "get", lambda key, default=None, _bad=bad: _bad if key == "nav.accounts" else original(key, default))
        with pytest.raises(ValueError, match="explicitly configured"):
            nav_accounts()


def test_service_and_http_reject_out_of_scope_account_without_receipt_or_job():
    from fastapi.testclient import TestClient
    from src.service.application import PortfolioService
    from src.service.http import create_app

    service = PortfolioService.__new__(PortfolioService)
    service.run_daily_nav_job = lambda **kw: pytest.fail("must not start rejected job")
    result = service.daily_nav_job(accounts=["alpha", "archived"], dry_run=False, confirm=True, include_disabled_accounts=True)
    assert result["error_code"] == "NAV_ACCOUNT_SCOPE_REJECTED"
    client = TestClient(create_app(service=service), client=("127.0.0.1", 50000))
    response = client.post("/daily-nav-job", json={"accounts": ["archived"], "dry_run": False, "confirm": True})
    assert response.json()["error_code"] == "NAV_ACCOUNT_SCOPE_REJECTED"


def test_default_and_explicit_daily_selection_exclude_archived_account():
    storage = SimpleNamespace(
        get_raw_holdings=lambda **kwargs: [
            SimpleNamespace(raw_fields={"account": "alpha"}),
            SimpleNamespace(raw_fields={"account": "beta"}),
            SimpleNamespace(raw_fields={"account": "archived"}),
        ],
    )
    service = DailyNavJobService(storage=storage, portfolio=None, calendar=None, default_account="archived")
    assert service._resolve_accounts()["accounts"] == ["alpha", "beta"]
    assert service._resolve_accounts(accounts="beta")["accounts"] == ["beta"]
    with pytest.raises(ValueError, match="nav.accounts"):
        service._resolve_accounts(accounts="archived", include_disabled_accounts=True)


@pytest.mark.parametrize("account", ["alpha", "beta"])
def test_either_futu_sync_failure_isolates_failed_account_and_runs_daily_job(tmp_path, account):
    result, calls, _ = _run(
        tmp_path,
        "morning",
        env_update={
            "MOCK_NAV_ACCOUNTS": "alpha,beta",
            "MOCK_FUTU_ACCOUNTS": "alpha,beta",
            "FAIL_ACCOUNT": account,
        },
    )
    assert result.returncode == 1
    assert len(calls) == 3
    assert any("admin job daily-job --accounts alpha,beta" in c for c in calls)
    assert f"Futu holdings sync failed for account {account}; continuing isolated NAV accounts" in result.stderr


def test_daily_cli_rejects_out_of_scope_account_as_json_before_service_access(monkeypatch, capsys):
    from scripts import mino
    from src.cli import admin_ops

    monkeypatch.setattr(admin_ops, "_service_or_fallback", lambda *a, **kw: pytest.fail("must refuse scope before service"))
    assert mino.main(["admin", "job", "daily-job", "--accounts", "alpha,archived", "--write", "--confirm", "--json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "NAV_ACCOUNT_SCOPE_REJECTED"
    assert "nav.accounts" in result["error"]["message"]
