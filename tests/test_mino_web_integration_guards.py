"""Offline integration regressions for the reviewed CLI/Web boundary."""
from types import SimpleNamespace
import subprocess
import sys

import pytest

from src import config
from src.app.cash_flow_api_service import CashFlowApiService
from src.app.operation_state._base import LegacyMigrationRequiredError
from src.app.operation_state_store import OperationStateStore
from src.storage.sqlite.connection import SqliteConnectionManager
from src.web.write_client import mapped_error
from tests.test_mino_cli_domains import _init_offline_env


def test_operation_paths_zero_write_precedence_and_conflict(tmp_path, monkeypatch):
    missing = tmp_path / 'missing'
    manager = SqliteConnectionManager(missing / 'portfolio.sqlite3', data_dir=missing)
    api = CashFlowApiService(storage=SimpleNamespace(connection_manager=manager))
    assert manager.explicit_data_dir == missing
    assert api._read_existing_fx_confirmation('fake') is None
    assert not missing.exists()
    with pytest.raises(ValueError, match='directory'):
        OperationStateStore.resolve_db_path_read_only(tmp_path)
    assert OperationStateStore.resolve_db_path_read_only('custom.sqlite3', data_dir=missing) == missing/'custom.sqlite3'
    custom = tmp_path / 'custom' / 'ops.sqlite3'
    monkeypatch.setenv('MINO_OPERATION_STATE_DB_PATH', str(custom))
    assert api._resolve_operation_state_db_path() == custom
    assert OperationStateStore.resolve_db_path_read_only(tmp_path/'explicit.sqlite3') == tmp_path/'explicit.sqlite3'
    monkeypatch.setenv('PM_OPERATION_STATE_DB_PATH', str(tmp_path/'other.sqlite3'))
    with pytest.raises(config.ConfigEnvConflictError):
        api._preflight_operation_store_ready()
    assert not custom.parent.exists()
    injected = SimpleNamespace(db_path=tmp_path/'injected.sqlite3', latest_fx_confirmation=lambda rid: {'record_id': rid})
    api._operation_store = injected
    assert api._read_existing_fx_confirmation('fake') == {'record_id': 'fake'}
    assert api._resolve_operation_state_db_path() == injected.db_path


@pytest.mark.parametrize('mode', ['legacy', 'directory', 'conflict'])
@pytest.mark.parametrize('pending', [False, True])
@pytest.mark.parametrize('effects_present', [False, True])
def test_real_cli_preflight_before_missing_effects_store(tmp_path, mode, pending, effects_present):
    data, storage, env = _init_offline_env(tmp_path)
    env['MINO_CASH_FLOW_EFFECTS_CUTOVER_DATE'] = '2026-07-01'
    # Errors must win before any effects-store access, including when absent.
    if effects_present:
        from src.app.cash_flow_effect_store import CashFlowEffectStore
        CashFlowEffectStore.initialize(cutover_date='2026-07-01', db_path=data/'cash_flow_effects.sqlite3')
    op = data/'mino_operation_state.sqlite3'
    op.unlink(missing_ok=True)
    if pending:
        with storage.connection_manager.write_transaction() as conn:
            conn.execute("INSERT INTO cash_flow(record_id,account,broker,flow_date,amount,currency,source,created_at_utc,updated_at_utc) VALUES ('fake-flow','acct-a','中金财富','2026-07-26','100','USD','manual','2026-07-26T00:00:00Z','2026-07-26T00:00:00Z')")
    if mode == 'legacy':
        (data/'pm_operation_state.sqlite3').write_bytes(b'legacy sentinel')
    elif mode == 'directory':
        env['MINO_OPERATION_STATE_DB_PATH'] = str(data)
    else:
        env['MINO_OPERATION_STATE_DB_PATH'] = str(data/'a.sqlite3')
        env['PM_OPERATION_STATE_DB_PATH'] = str(data/'b.sqlite3')
    before = {p.relative_to(data): p.read_bytes() for p in data.rglob('*') if p.is_file()}
    result = subprocess.run([sys.executable, 'scripts/mino.py', 'admin','audit','cash-flow','effects','scan','--json'],env=env,text=True,capture_output=True)
    assert result.returncode != 0
    assert ('LEGACY_MIGRATION_REQUIRED' if mode == 'legacy' else 'CONFLICTING_ENV_CONFIGURATION' if mode == 'conflict' else 'directory') in result.stdout + result.stderr
    assert {p.relative_to(data): p.read_bytes() for p in data.rglob('*') if p.is_file()} == before


@pytest.mark.parametrize('action', ['create_pending','create_resolved','update','confirm','reconcile'])
@pytest.mark.parametrize('mode', ['legacy', 'directory', 'conflict'])
def test_service_guard_before_locks_fx_or_writes(tmp_path, monkeypatch, action, mode):
    data, storage, env = _init_offline_env(tmp_path)
    for k,v in env.items():
        if k.startswith('MINO_'):
            monkeypatch.setenv(k,v)
    config.reload_config()
    (data/'mino_operation_state.sqlite3').unlink(missing_ok=True)
    if mode == 'legacy':
        (data/'pm_operation_state.sqlite3').write_bytes(b'legacy sentinel')
        error = LegacyMigrationRequiredError
    elif mode == 'directory':
        monkeypatch.setenv('MINO_OPERATION_STATE_DB_PATH', str(data))
        error = ValueError
    else:
        monkeypatch.setenv('MINO_OPERATION_STATE_DB_PATH', str(data/'a.sqlite3'))
        monkeypatch.setenv('PM_OPERATION_STATE_DB_PATH', str(data/'b.sqlite3'))
        error = config.ConfigEnvConflictError
    fx = SimpleNamespace(fetch_historical_rate_with_evidence=lambda *a,**kw: pytest.fail('FX called before guard'))
    api = CashFlowApiService(storage=storage, fx_service=fx)
    before = {p.relative_to(data): p.read_bytes() for p in data.rglob('*') if p.is_file()}
    with pytest.raises(error):
        if action.startswith('create'):
            api.create_cash_flow(account='acct-a',broker='中金财富',flow_date='2026-07-26',amount='100',currency='USD',client_request_id='fake',dry_run=False,confirm=True,auto_fx=action=='create_pending',**({} if action=='create_pending' else dict(exchange_rate='7.2',rate_date='2026-07-26',rate_source='bank:slip',exchange_rate_evidence_type='manual_supplement')))
        elif action == 'update':
            api.update_cash_flow('fake',account='acct-a',expected_updated_at_utc='fake',currency='USD',auto_fx=True)
        elif action == 'confirm':
            api.confirm_fx('fake',exchange_rate='7.2',rate_date='2026-07-26',rate_source='bank:slip',dry_run=False,confirm=True)
        else:
            api.reconcile_pending_fx()
    assert {p.relative_to(data): p.read_bytes() for p in data.rglob('*') if p.is_file()} == before
    assert api._operation_store is None
    assert api._effect_service is None


def test_legacy_holding_error_keeps_accurate_web_message():
    error = mapped_error(409, 'LEGACY_ASSET_ID_CONFLICT')
    assert error.code == 'LEGACY_ASSET_ID_CONFLICT'
    assert '旧格式' in error.message


def test_web_cli_shared_sqlite_pending_fx_and_import(tmp_path, monkeypatch):
    """Real HTTP proxy and subprocess CLI share one fictional SQLite portfolio."""
    from dataclasses import replace
    import json
    import re
    import time
    import httpx
    from src.app.cash_flow_effect_store import CashFlowEffectStore
    from src.pricing.fx import FxHistoricalRateUnavailableError, FxRateService
    from src.service.http import create_app as api_app
    from src.web.auth import AuthStore
    from tests.test_web_security import _make_settings
    from tests.test_web_write_integration import free_port

    data, storage, env = _init_offline_env(tmp_path)
    config_file = tmp_path/'mino_test_config.yaml'
    with config_file.open('a') as f:
        f.write('cash_flow:\n  effects:\n    cutover_date: 2026-07-01\n')
    for key,value in env.items():
        if key.startswith('MINO_'):
            monkeypatch.setenv(key,value)
    config.reload_config()
    CashFlowEffectStore.initialize(cutover_date='2026-07-01',db_path=data/'cash_flow_effects.sqlite3')
    flag = tmp_path/'fx-ready'
    def historical(self, currency, flow_date, **kwargs):
        if not flag.exists():
            raise FxHistoricalRateUnavailableError('offline fake quote', reason='provider_error')
        return dict(currency=currency, rate='7.2001234567890123456789', flow_date=str(flow_date),quote_date='2026-07-24',fetched_at='2026-07-26T10:00:00Z',source='ecb_frankfurter_app',evidence_type='provider',used_prior_quote_date=True)
    monkeypatch.setattr(FxRateService,'fetch_historical_rate_with_evidence',historical)
    # Identical local provider replacement for the independent CLI process.
    fake = tmp_path/'fake-provider'
    fake.mkdir()
    (fake/'sitecustomize.py').write_text('''from pathlib import Path
from src.pricing.fx import FxRateService, FxHistoricalRateUnavailableError
def historical(self, currency, flow_date, **kwargs):
    if not Path('''+repr(str(flag))+''').exists():
        raise FxHistoricalRateUnavailableError('offline fake quote', reason='provider_error')
    return dict(currency=currency,rate='7.2001234567890123456789',flow_date=str(flow_date),quote_date='2026-07-24',fetched_at='2026-07-26T10:00:00Z',source='ecb_frankfurter_app',evidence_type='provider',used_prior_quote_date=True)
FxRateService.fetch_historical_rate_with_evidence=historical
from src.app.business_calendar_service import BusinessCalendarService
BusinessCalendarService.from_config=classmethod(lambda cls: cls())
''')
    import os
    env['PYTHONPATH'] = str(fake)+os.pathsep+str(__import__('pathlib').Path.cwd())
    api_port, web_port = free_port(), free_port()
    settings = replace(_make_settings(tmp_path,port=web_port,visible_accounts=('acct-a','acct-b'),default_account='acct-a'),data_dir=data,sqlite_db_path=data/'portfolio.sqlite3',effects_db_path=data/'cash_flow_effects.sqlite3',operation_state_db_path=data/'mino_operation_state.sqlite3',api_base_url=f'http://127.0.0.1:{api_port}')
    AuthStore.initialize(settings.auth_db_path,'initial-pw-123',username='user')
    with config_file.open('a') as f:
        f.write(f"web:\n  visible_accounts: [acct-a, acct-b]\n  default_account: acct-a\n  state_dir: {settings.state_dir}\n  api_base_url: http://127.0.0.1:{api_port}\n")
    servers = [subprocess.Popen([sys.executable, script, '--host','127.0.0.1','--port',str(port)], env=env, stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL) for script,port in [('scripts/serve.py',api_port),('scripts/serve_web.py',web_port)]]
    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{web_port}',trust_env=False,timeout=20) as client:
            for _ in range(100):
                try:
                    if client.get('/login').status_code == 200:
                        with httpx.Client(trust_env=False) as probe:
                            if probe.get(f'http://127.0.0.1:{api_port}/health').status_code == 200:
                                break
                except httpx.ConnectError:
                    pass
                assert all(server.poll() is None for server in servers), 'real service process exited'
                time.sleep(.05)
            headers = {'Origin':f'http://127.0.0.1:{web_port}'}
            assert client.post('/login',json={'username':'user','password':'initial-pw-123'},headers=headers).status_code == 200
            headers['X-CSRF-Token'] = re.search(r'name="csrf-token" content="([^"]+)"',client.get('/').text)[1]
            base = '/api/accounts/acct-a/cash-flows'
            payload = dict(flow_date='2026-07-26',broker='中金财富',amount='100',currency='USD',direction='DEPOSIT',client_request_id='fake-alpha')
            created = client.post(base,json=payload,headers=headers)
            assert created.status_code == 201, created.text
            from fastapi.testclient import TestClient
            from src.app.sync_status_service import SyncStatusService
            from src.service.auth import LynxAuthConfig
            from tests.test_v8_cash_fx_and_futu import _OfflineCalendar
            sync = SyncStatusService(storage=storage, calendar=_OfflineCalendar())
            status = sync.get_status()
            assert next(a for a in status['accounts'] if a['account_id']=='acct-a')['valuation_freshness'] == 'blocked'
            assert any(g['code']=='FX_RATE_PENDING' and g['severity']=='blocker' for g in status['blockers'])
            auth_config = LynxAuthConfig(read_tokens=('fictional-read-token',), write_tokens=(), allowed_cidrs=('127.0.0.1/32',))
            sync_app = api_app(service=SimpleNamespace(get_sync_and_gaps=lambda **kw: sync.get_status(**kw)), lynx_auth_config=auth_config)
            lynx = TestClient(sync_app, client=('127.0.0.1',12345))
            response = lynx.get('/api/lynx/v1/status/sync-and-gaps',headers={'Authorization':'Bearer fictional-read-token'})
            assert response.status_code == 200, response.text
            assert any(g['code']=='FX_RATE_PENDING' for g in response.json()['blockers'])
            lynx.close()
            rid = created.json()['record_id']
            other = client.post('/api/accounts/acct-b/cash-flows',json={**payload,'client_request_id':'fake-beta'},headers=headers)
            assert other.status_code == 201, other.text
            def scan():
                import sqlite3
                with sqlite3.connect(data/'cash_flow_effects.sqlite3') as conn:
                    previous_runs = conn.execute('SELECT count(*) FROM cash_flow_scan_runs').fetchone()[0]
                r = subprocess.run([sys.executable,'scripts/mino.py','admin','audit','cash-flow','effects','scan','--account','acct-a','--json'],env=env,text=True,capture_output=True)
                with sqlite3.connect(data/'cash_flow_effects.sqlite3') as conn:
                    assert conn.execute('SELECT count(*) FROM cash_flow_scan_runs').fetchone()[0] == previous_runs + 1
                assert r.returncode == 0, r.stdout+r.stderr
                return json.loads(r.stdout)['data']['fx_backfill']
            assert scan()['still_pending'] == 1
            before = client.get(base).json()
            assert before['nav_blockers']['pending_fx_count'] == 1
            flag.touch()
            assert scan()['backfilled'] == 1
            assert scan()['backfilled'] == 0
            after = client.get(base).json()
            row = next(r for r in after['items'] if r['record_id']==rid)
            assert row['exchange_rate'] == '7.2001234567890123456789'
            assert after['nav_blockers']['pending_fx_count'] == 0
            assert client.get('/api/accounts/acct-b/cash-flows').json()['nav_blockers']['pending_fx_count'] == 1
            edited = client.patch(base+'/'+rid,json={**{k:v for k,v in payload.items() if k != 'client_request_id'},'amount':'120','expected_updated_at_utc':row['updated_at_utc']},headers=headers)
            assert edited.status_code == 200, edited.text
            # CLI writes -> Web T+1 read; the Web sees no invented price.
            command = [sys.executable,'scripts/mino.py','holding','create','--account','acct-a','--broker','中金财富','--asset-id','HK.700','--asset-name','Fictional','--asset-type','hk_stock','--quantity','10','--currency','HKD','--apply','--confirm','--json']
            result = subprocess.run(command,env=env,text=True,capture_output=True)
            assert result.returncode == 0, result.stdout+result.stderr
            holdings = client.get('/api/accounts/acct-a/manual-holdings').json()
            assert '00700' in json.dumps(holdings)
            statement = tmp_path/'fictional.csv'
            statement.write_text('asset_id,asset_name,asset_type,quantity,currency\nAAPL,Fictional,us_stock,12.345678901234,USD\n')
            import_cmd = [sys.executable,'scripts/mino.py','holding','import','--account','acct-a','--broker','华泰','--snapshot-as-of','2026-07-26','--operation-id','fictional-import','--file',str(statement),'--json']
            preview = subprocess.run(import_cmd+['--preview'],env=env,text=True,capture_output=True)
            assert preview.returncode == 0, preview.stdout+preview.stderr
            preview_hash = json.loads(preview.stdout)['data']['preview_hash']
            applied = subprocess.run(import_cmd+['--preview-hash',preview_hash,'--apply','--confirm'],env=env,text=True,capture_output=True)
            assert applied.returncode == 0, applied.stdout+applied.stderr
            assert '12.345678901234' in client.get('/api/accounts/acct-a/manual-holdings').text
            # API outage preserves read access and account visibility.
            servers[0].terminate()
            servers[0].wait(timeout=10)
            assert client.get(base).status_code == 200
            assert client.get('/api/accounts/invisible/holdings').status_code == 404
    finally:
        for server in servers:
            if server.poll() is None:
                server.terminate()
            server.wait(timeout=10)
