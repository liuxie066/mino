"""Review regressions for SQLite scan admission and read-only FX previews."""
from contextlib import redirect_stdout
import io
import json
from datetime import date
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from src import config
from src.app.cash_flow_api_service import CashFlowApiService
from src.app.cash_flow_effect_service import CashFlowEffectService
from src.app.cash_flow_effect_store import CashFlowEffectStore
from src.app.operation_state._base import LegacyMigrationRequiredError
from src.cli import admin_ops
from src.cli.main import main
from src.domain.cash_flow_contracts import CompletedCashFlowFacts
from tests.test_mino_cli_domains import _init_offline_env


def _snapshot(root):
    # SQLite readers may update shared-memory reader marks; DB/WAL/audit bytes remain authoritative.
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob('*') if p.is_file() and not p.name.endswith('-shm')}


def _configure(monkeypatch, env):
    for key, value in env.items():
        if key.startswith('MINO_'):
            monkeypatch.setenv(key, value)
    monkeypatch.setenv('MINO_CASH_FLOW_EFFECTS_CUTOVER_DATE', '2026-07-01')
    config.reload_config()


def _seed_flow(storage, *, complete=False):
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("INSERT INTO cash_flow(record_id,account,broker,flow_date,amount,currency,source,created_at_utc,updated_at_utc) VALUES ('fictional-flow','acct-a','中金财富','2026-07-26','100','USD','manual','2026-07-26T00:00:00Z','2026-07-26T00:00:00Z')")
    if complete:
        result = storage.reconcile_cash_flows(record_id='fictional-flow', dry_run=False, manual_exchange_rate='7.2', rate_date=date(2026, 7, 26), rate_source='bank:slip')
        assert result['success'], result
    raw = storage.get_raw_cash_flows(record_id='fictional-flow')[0]
    facts, _ = CompletedCashFlowFacts.validate(raw)
    assert (facts is not None) is complete


def _run_scan(account=None):
    output = io.StringIO()
    args = ['admin', 'audit', 'cash-flow', 'effects', 'scan', '--json']
    if account is not None:
        args += ['--account', account]
    with redirect_stdout(output):
        rc = main(args)
    return rc, json.loads(output.getvalue())


@pytest.mark.parametrize('backend', ['sqlite', 'SQLite', ' sqlite '])
def test_archived_cli_scan_skips_backfill_and_dispatches_once(tmp_path, monkeypatch, backend):
    data, storage, env = _init_offline_env(tmp_path)
    _configure(monkeypatch, env)
    monkeypatch.setenv('MINO_STORAGE_BACKEND', backend)
    _seed_flow(storage)
    with storage.connection_manager.write_transaction() as conn:
        conn.execute("UPDATE accounts SET status='archived' WHERE account_id='acct-a'")
    store = CashFlowEffectStore.initialize(cutover_date='2026-07-01', db_path=data/'cash_flow_effects.sqlite3')
    before = storage.connection_manager.db_path.read_bytes()
    calls = {'scan': 0, 'dispatch': 0, 'fx': 0}
    scan = CashFlowEffectService.scan
    dispatch = admin_ops._dispatch_effect_receipts
    def observed_scan(self, **kwargs):
        calls['scan'] += 1
        assert kwargs == {'account': 'acct-a', 'enqueue_receipts': True}
        return scan(self, **kwargs)
    def observed_dispatch(s):
        calls['dispatch'] += 1
        return dispatch(s)
    def forbidden_fx(*args, **kwargs):
        calls['fx'] += 1
        pytest.fail('archived account must never fetch FX')
    monkeypatch.setattr(CashFlowEffectService, 'scan', observed_scan)
    monkeypatch.setattr(admin_ops, '_dispatch_effect_receipts', observed_dispatch)
    monkeypatch.setattr(CashFlowApiService, '_get_fx_service', forbidden_fx)
    rc, result = _run_scan('acct-a')
    assert rc == 0, result
    assert calls == {'scan': 1, 'dispatch': 1, 'fx': 0}
    assert storage.connection_manager.db_path.read_bytes() == before
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM cash_flow_scan_runs').fetchone()[0] == 1
    row = storage.get_raw_cash_flows(record_id='fictional-flow')[0].canonical_fields()
    assert row['exchange_rate'] is None and row['cny_amount'] is None
    # The external CLI process follows the same path; one additional invocation adds one run.
    child_env = {**env, 'MINO_STORAGE_BACKEND': backend, 'MINO_CASH_FLOW_EFFECTS_CUTOVER_DATE': '2026-07-01'}
    child = subprocess.run([sys.executable, '-B', 'scripts/mino.py', 'admin', 'audit', 'cash-flow', 'effects', 'scan', '--account', 'acct-a', '--json'], env=child_env, text=True, capture_output=True)
    assert child.returncode == 0, child.stdout+child.stderr
    assert storage.connection_manager.db_path.read_bytes() == before
    assert storage.get_raw_cash_flows(record_id='fictional-flow')[0].canonical_fields()['exchange_rate'] is None
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM cash_flow_scan_runs').fetchone()[0] == 2


@pytest.mark.parametrize('backend', ['SQLite', ' sqlite ', '   '])
@pytest.mark.parametrize('error', ['legacy', 'directory', 'conflict'])
def test_real_cli_normalizes_backend_before_any_side_effect(tmp_path, backend, error):
    import os
    data = tmp_path/'uncreated-data'
    cfg = tmp_path/'fictional.yaml'
    cfg.write_text(f'storage:\n  backend: sqlite\ndata:\n  dir: {data}\ncash_flow:\n  effects:\n    cutover_date: 2026-07-01\n')
    env = {k:v for k,v in os.environ.items() if not k.startswith(('MINO_', 'PM_', 'PORTFOLIO_'))}
    env.update(MINO_CONFIG_FILE=str(cfg), MINO_DATA_DIR=str(data), MINO_STORAGE_BACKEND=backend, PYTHONDONTWRITEBYTECODE='1')
    if error == 'legacy':
        data.mkdir()
        (data/'pm_operation_state.sqlite3').write_bytes(b'fictional legacy sentinel')
    elif error == 'directory':
        wrong = tmp_path/'directory-is-not-a-db'
        wrong.mkdir()
        env['MINO_OPERATION_STATE_DB_PATH'] = str(wrong)
    else:
        env['MINO_OPERATION_STATE_DB_PATH'] = str(tmp_path/'one.sqlite3')
        env['PM_OPERATION_STATE_DB_PATH'] = str(tmp_path/'two.sqlite3')
    before = _snapshot(tmp_path)
    dirs = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob('*') if p.is_dir())
    command = [sys.executable, '-B', 'scripts/mino.py', 'admin', 'audit', 'cash-flow', 'effects', 'scan', '--json']
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    assert result.returncode != 0
    expected = 'unsupported storage.backend' if not backend.strip() else {'legacy': 'LEGACY_MIGRATION_REQUIRED', 'directory': 'directory', 'conflict': 'CONFLICTING_ENV_CONFIGURATION'}[error]
    assert expected in result.stdout+result.stderr, result.stdout+result.stderr
    assert _snapshot(tmp_path) == before
    assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob('*') if p.is_dir()) == dirs


def test_feishu_scan_skips_sqlite_guard_and_backfill(tmp_path, monkeypatch):
    from src.app.operation_state_store import OperationStateStore
    monkeypatch.setenv('MINO_STORAGE_BACKEND', 'Feishu')
    monkeypatch.setenv('MINO_DATA_DIR', str(tmp_path))
    (tmp_path/'pm_operation_state.sqlite3').write_bytes(b'fictional legacy sentinel')
    calls = []
    def forbidden(*args, **kwargs):
        pytest.fail('Feishu must not enter SQLite operation-store guard or FX backfill')
    def scan(**kwargs):
        calls.append(('scan', kwargs))
        return {'success': True}
    monkeypatch.setattr(OperationStateStore, 'resolve_db_path_read_only', forbidden)
    monkeypatch.setattr(CashFlowApiService, 'reconcile_pending_fx', forbidden)
    monkeypatch.setattr(admin_ops, '_cash_flow_effect_components', lambda: (SimpleNamespace(backend_name='feishu'), 'fake-feishu-receipt-store', SimpleNamespace(scan=scan)))
    monkeypatch.setattr(admin_ops, '_dispatch_effect_receipts', lambda store: calls.append(('dispatch', store)) or {'success': True})
    before = _snapshot(tmp_path)
    rc, result = _run_scan('acct-a')
    assert rc == 0, result
    assert calls == [('scan', {'account': 'acct-a', 'enqueue_receipts': True}), ('dispatch', 'fake-feishu-receipt-store')]
    assert 'fx_backfill' not in result['data']
    assert _snapshot(tmp_path) == before


def test_missing_account_remains_rejected_without_scan_or_receipts(tmp_path, monkeypatch):
    data, storage, env = _init_offline_env(tmp_path)
    _configure(monkeypatch, env)
    store = CashFlowEffectStore.initialize(cutover_date='2026-07-01', db_path=data/'cash_flow_effects.sqlite3')
    def forbidden(*args, **kwargs):
        pytest.fail('unrelated rejection must not run scan or dispatch')
    monkeypatch.setattr(CashFlowEffectService, 'scan', forbidden)
    monkeypatch.setattr(admin_ops, '_dispatch_effect_receipts', forbidden)
    before = _snapshot(data)
    rc, result = _run_scan('missing-account')
    assert rc != 0 and result['error']['code'] == 'ACCOUNT_NOT_FOUND'
    assert _snapshot(data) == before
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM cash_flow_scan_runs').fetchone()[0] == 0


@pytest.mark.parametrize('complete', [False, True])
def test_real_confirm_rows_legacy_guard_and_previews_are_zero_write(tmp_path, monkeypatch, complete):
    data, storage, env = _init_offline_env(tmp_path)
    _configure(monkeypatch, env)
    _seed_flow(storage, complete=complete)
    # Neither operation/effects database exists; previews must not initialize them.
    (data/'pm_operation_state.sqlite3').write_bytes(b'fictional legacy sentinel')
    api = CashFlowApiService(storage=storage)
    before = _snapshot(data)
    dirs = sorted(str(p.relative_to(data)) for p in data.rglob('*') if p.is_dir())
    for confirm in (False, True):
        preview = api.confirm_fx('fictional-flow', exchange_rate='7.2', rate_date='2026-07-26', rate_source='bank:slip', dry_run=True, confirm=confirm)
        assert preview['dry_run'] and not preview['applied'] and preview['needs_reconcile'] is not complete
        created = api.create_cash_flow(account='acct-a', broker='中金财富', flow_date='2026-07-27', amount='20', currency='USD', exchange_rate='7.2', rate_date='2026-07-27', rate_source='bank:slip', exchange_rate_evidence_type='manual_supplement', dry_run=True, confirm=confirm)
        assert created['dry_run'] and not created['applied']
        assert _snapshot(data) == before
    with pytest.raises(LegacyMigrationRequiredError):
        api.confirm_fx('fictional-flow', exchange_rate='7.2', rate_date='2026-07-26', rate_source='bank:slip', dry_run=False, confirm=True)
    assert _snapshot(data) == before
    assert sorted(str(p.relative_to(data)) for p in data.rglob('*') if p.is_dir()) == dirs
    assert api._operation_store is None and api._effect_service is None
