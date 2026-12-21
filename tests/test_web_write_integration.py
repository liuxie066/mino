"""Two real loopback processes, offline business services and isolated SQLite stores."""
from dataclasses import replace
import multiprocessing
import re
import socket
import time
from types import SimpleNamespace

import httpx
import pytest
import uvicorn

from src.service.http import create_app as service_app
from src.web.app import create_app
from src.web.auth import AuthStore
from tests.test_cash_flow_api_service import _isolated_env
from tests.test_web_security import _make_settings


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def serve(role, settings, port):
    if role == 'web':
        app = create_app(settings, AuthStore(settings.auth_db_path, session_ttl_seconds=43200))
    else:
        from src import config
        from src.storage.sqlite import SqliteStorage
        from src.app.cash_flow_effect_store import CashFlowEffectStore
        from src.app.cash_flow_effect_service import CashFlowEffectService
        from src.app.cash_flow_api_service import CashFlowApiService
        from src.app.operation_state_store import OperationStateStore
        from src.app.futu_sync_evidence import FutuSyncEvidenceStore
        from src.app.compensation_service import CompensationService
        from tests.test_cash_flow_api_service import _OfflineCalendar
        config.get_data_dir = lambda: settings.data_dir
        config.get = lambda key, default=None: '2026-07-01' if key == 'cash_flow.effects.cutover_date' else (str(settings.data_dir) if key == 'data.dir' else ({} if key == 'futu.profiles' else default))
        storage = SqliteStorage(db_path=settings.sqlite_db_path, data_dir=settings.data_dir)
        store = CashFlowEffectStore(db_path=settings.effects_db_path)
        api = CashFlowApiService(storage=storage,
            operation_store=OperationStateStore(db_path=settings.data_dir/'pm_operation_state.sqlite3', data_dir=settings.data_dir),
            effect_store=store, effect_service=CashFlowEffectService(storage=storage, store=store, calendar=_OfflineCalendar(),
                compensation=CompensationService(storage=storage, queue_file=settings.data_dir/'compensation_tasks.jsonl')),
            evidence_store=FutuSyncEvidenceStore(root=settings.data_dir/'futu_sync_receipts'))
        from src.app.manual_holding_service import ManualHoldingService
        manual = ManualHoldingService(storage=storage, effect_store=store,
                                      evidence_store=FutuSyncEvidenceStore(root=settings.data_dir/'futu_sync_receipts'))
        app = service_app(service=SimpleNamespace(cash_flow_api_service=lambda: api, manual_holding_service=lambda: manual), allow_remote=False)
    uvicorn.run(app, host='127.0.0.1', port=port, lifespan='off', proxy_headers=False, log_level='error')


@pytest.fixture
def live_pair(tmp_path, monkeypatch):
    env = _isolated_env(tmp_path, monkeypatch)
    env['evidence'].save_cash_write('lx', {'status': 'verified', 'snapshot_id': 'sync-1',
        'cash_read_started_at': '2026-07-26T10:00:00+08:00', 'observed_at_utc': '2026-07-26T02:00:05Z'})
    api_port, web_port = free_port(), free_port()
    settings = replace(_make_settings(tmp_path, port=web_port, visible_accounts=('lx', 'sy'), default_account='lx'),
                       api_base_url=f'http://127.0.0.1:{api_port}', data_dir=env['data_dir'],
                       sqlite_db_path=env['data_dir']/'portfolio.sqlite3', effects_db_path=env['data_dir']/'cash_flow_effects.sqlite3')
    env['settings'] = settings
    AuthStore.initialize(settings.auth_db_path, 'initial-pw-123', username='user')
    context = multiprocessing.get_context('spawn')
    processes = [context.Process(target=serve, args=(role, settings, port)) for role, port in [('api', api_port), ('web', web_port)]]
    for proc in processes:
        proc.start()
    client = httpx.Client(base_url=f'http://127.0.0.1:{web_port}', trust_env=False, timeout=20)
    upstream = httpx.Client(base_url=f'http://127.0.0.1:{api_port}', trust_env=False, timeout=20)
    try:
        for check in (lambda: client.get('/login'), lambda: upstream.get('/internal/backup-quiesce/status')):
            deadline = time.monotonic()+10
            while True:
                try:
                    assert check().status_code == 200
                    break
                except httpx.ConnectError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(.05)
        headers = {'Origin': str(client.base_url).rstrip('/')}
        assert client.post('/login', json={'username': 'user', 'password': 'initial-pw-123'}, headers=headers).status_code == 200
        headers['X-CSRF-Token'] = re.search(r'name="csrf-token" content="([^"]+)"', client.get('/').text)[1]
        yield env, client, upstream, headers, processes
    finally:
        client.close()
        upstream.close()
        for proc in processes:
            if proc.is_alive():
                proc.terminate()
            proc.join(5)


def test_two_process_cash_flow_closed_loop(live_pair):
    env, client, upstream, headers, processes = live_pair
    base = '/api/accounts/lx/cash-flows'
    def write(method, resource, payload, expected=200):
        response = client.request(method, resource, json=payload, headers=headers)
        assert response.status_code == expected, response.text
        return response.json()
    def confirm(effect, action=None):
        payload = {'external_action': action} if action else {}
        endpoint = base+'/effects/'+effect['effect_id']
        preview = write('POST', endpoint+'/preview', payload)
        return write('POST', endpoint+'/confirm', {**payload, 'preview_hash': preview['preview_hash'], 'confirm': True})
    with env['storage'].connection_manager.read_connection() as conn:
        nav_before = [tuple(r) for r in conn.execute('SELECT * FROM nav_history')]
    for index, (currency, flow_date, action) in enumerate([('CNY', '2026-07-26', 'apply_delta'), ('USD', '2026-07-26', 'already_reflected'), ('CNY', '2026-06-01', None)]):
        payload = dict(flow_date=flow_date, broker='中金财富', amount=str(100+index), currency=currency, direction='DEPOSIT', client_request_id='integration-'+str(index))
        if currency == 'USD':
            payload.update(exchange_rate='7', rate_source='offline', exchange_rate_evidence_type='manual_supplement')
        created = write('POST', base, payload, 201)
        assert write('POST', base, payload)['replayed'] is True
        rid = created['record_id']
        row = next(r for r in client.get(base).json()['items'] if r['record_id'] == rid)
        version = row['updated_at_utc']
        edit = {k: v for k, v in payload.items() if k != 'client_request_id'}
        edit.update(amount=str(120+index), expected_updated_at_utc=version)
        updated = write('PATCH', base+'/'+rid, edit)
        write('PATCH', base+'/'+rid, edit, 409)
        confirm(updated['latest_effect'], action)
        row = next(r for r in client.get(base).json()['items'] if r['record_id'] == rid)
        deleted = write('DELETE', base+'/'+rid, {'expected_updated_at_utc': row['updated_at_utc'], 'confirm': True})
        pending = client.get(base).json()['pending_effects']
        assert any(e['effect_id'] == deleted['latest_effect']['effect_id'] and e['deleted'] for e in pending)
        confirm(deleted['latest_effect'], action)
        assert not any(e['effect_id'] == deleted['latest_effect']['effect_id'] for e in client.get(base).json()['pending_effects'])
    futu = write('POST', base, dict(flow_date='2026-07-26', broker='富途', amount='90', currency='CNY', direction='DEPOSIT', client_request_id='futu-integration'), 201)
    endpoint = base+'/effects/'+futu['latest_effect']['effect_id']
    posting = {'futu_posting': {'reference': 'ft-web-123', 'posted_at': '2026-07-26T09:30:00+08:00'}}
    preview = write('POST', endpoint+'/preview', posting)
    assert preview['mode'] == 'record_only'
    write('POST', endpoint+'/confirm', {**posting, 'preview_hash': preview['preview_hash'], 'confirm': True})
    row = next(r for r in client.get(base).json()['items'] if r['record_id'] == futu['record_id'])
    deleted = write('DELETE', base+'/'+row['record_id'], {'expected_updated_at_utc': row['updated_at_utc'], 'confirm': True})
    confirm(deleted['latest_effect'])
    lease = upstream.post('/internal/backup-quiesce/acquire', json={'ttl_seconds': 30, 'reason': 'offline test'})
    assert lease.status_code == 200, lease.text
    response = client.post(base, json=payload, headers=headers)
    assert response.status_code == 503 and response.json()['error_code'] == 'WRITE_BACKEND_QUIESCING'
    assert client.get(base).status_code == 200
    with env['storage'].connection_manager.read_connection() as conn:
        assert [tuple(r) for r in conn.execute('SELECT * FROM nav_history')] == nav_before
    processes[0].terminate()
    processes[0].join(5)
    assert client.get(base).status_code == 200
    assert client.post(base, json=payload, headers=headers).json()['error_code'] == 'WRITE_BACKEND_UNAVAILABLE'


@pytest.mark.parametrize('first_broker,next_broker', [('中金财富', '富途'), ('富途', '中金财富')])
def test_r2_cross_broker_compound_effect_closed_loop(live_pair, first_broker, next_broker):
    env, client, _, headers, _ = live_pair
    base = '/api/accounts/lx/cash-flows'
    def write(method, endpoint, payload, status=200):
        result = client.request(method, endpoint, json=payload, headers=headers)
        assert result.status_code == status, result.text
        return result.json()
    def complete(effect, payload):
        endpoint = base+'/effects/'+effect['effect_id']
        preview = write('POST', endpoint+'/preview', payload)
        write('POST', endpoint+'/confirm', {**payload, 'preview_hash': preview['preview_hash'], 'confirm': True})
    created = write('POST', base, dict(flow_date='2026-07-26', broker=first_broker, amount='100', currency='CNY', direction='DEPOSIT', client_request_id='compound-start'), 201)
    posting = {'reference': 'first-posting', 'posted_at': '2026-07-26T09:30:00+08:00'}
    complete(created['latest_effect'], {'futu_posting': posting} if first_broker == '富途' else {'external_action': 'apply_delta'})
    row = next(r for r in client.get(base).json()['items'] if r['record_id'] == created['record_id'])
    write('PATCH', base+'/'+row['record_id'], dict(flow_date=row['flow_date'], broker=next_broker, amount='100', currency='CNY', direction='DEPOSIT', expected_updated_at_utc=row['updated_at_utc']))
    data = client.get(base).json()
    effect = data['pending_effects'][0]
    assert effect['requires_external_action'] and effect['requires_futu_posting']
    assert {leg['broker'] for leg in effect['operation_legs']} == {first_broker, next_broker}
    assert sorted(leg['delta'] for leg in effect['operation_legs']) == ['-100.00', '100.00']
    # Negative controls: each single-sided payload is insufficient.
    endpoint = base+'/effects/'+effect['effect_id']+'/preview'
    correction_posting = {'reference': 'correction-posting', 'posted_at': '2026-07-26T09:30:00+08:00'}
    for payload in ({'external_action': 'apply_delta'}, {'futu_posting': correction_posting}):
        result = client.post(endpoint, json=payload, headers=headers)
        assert result.status_code == 422 and result.json()['error_code'] == 'INVALID_EFFECT_INPUT'
    complete(effect, {'external_action': 'apply_delta', 'futu_posting': correction_posting})
    assert client.get(base).json()['pending_effects'] == []
    holding = env['storage'].holdings.find_holding_decimal_row(account='lx', broker='中金财富', asset_id='CNY-CASH')
    assert holding['quantity'] == (0 if next_broker == '富途' else 100)


def test_r2_real_effect_guard_error_codes(live_pair):
    env, client, _, headers, _ = live_pair
    base = '/api/accounts/lx/cash-flows'
    payload = dict(flow_date='2026-07-26', broker='中金财富', amount='100', currency='CNY', direction='WITHDRAW', client_request_id='negative-case')
    result = client.post(base, json=payload, headers=headers)
    endpoint = base+'/effects/'+result.json()['latest_effect']['effect_id']
    result = client.post(endpoint+'/preview', json={'external_action': 'apply_delta'}, headers=headers)
    assert result.status_code == 422 and result.json()['error_code'] == 'NEGATIVE_CASH_BALANCE'
    result = client.post(base, json={**payload, 'direction': 'DEPOSIT', 'client_request_id': 'stale-case'}, headers=headers)
    endpoint = base+'/effects/'+result.json()['latest_effect']['effect_id']
    preview = client.post(endpoint+'/preview', json={'external_action': 'apply_delta'}, headers=headers).json()
    result = client.post(endpoint+'/confirm', json={'external_action': 'apply_delta', 'preview_hash': '0'*64, 'confirm': True}, headers=headers)
    assert result.status_code == 409 and result.json()['error_code'] == 'EFFECT_PREVIEW_STALE'
    preview = client.post(endpoint+'/preview', json={'external_action': 'apply_delta'}, headers=headers).json()
    # Keep NAV history, but remove the preceding business day's terminal record.
    with env['storage'].connection_manager.write_transaction() as conn:
        conn.execute("UPDATE nav_history SET date='2026-07-24' WHERE account='lx'")
    result = client.post(endpoint+'/confirm', json={'external_action': 'apply_delta', 'preview_hash': preview['preview_hash'], 'confirm': True}, headers=headers)
    assert result.status_code == 409 and result.json()['error_code'] == 'PRECEDING_NAV_REQUIRED'


def seed_manual_fixture(env):
    with env['storage'].connection_manager.write_transaction() as conn:
        conn.execute("INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES ('manual-snapshot','2026-07-25','lx','CNY-CASH','现金','中金财富','0','CNY','1','1','0','manual-snapshot','2026-07-25T08:00:00Z')")
        conn.execute("INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,data_source,row_version,created_at_utc,updated_at_utc) VALUES ('futu-row','lx','富途','FUTU','富途股票','us_stock','1','USD','futu_sync',1,'2026-07-25T08:00:00Z','2026-07-25T08:00:00Z')")


def test_two_process_manual_holdings_closed_loop(live_pair):
    env, client, upstream, headers, processes = live_pair
    seed_manual_fixture(env)
    base = '/api/accounts/lx/manual-holdings'
    def write(method, url, payload, status=200):
        response = client.request(method, url, json=payload, headers=headers)
        assert response.status_code == status, response.text
        return response.json()
    with env['storage'].connection_manager.read_connection() as conn:
        history = {t: [tuple(r) for r in conn.execute('SELECT * FROM '+t)] for t in ('nav_history', 'holdings_snapshot')}
    assert client.get(base).json()['items'][0]['editable_by_manual'] is False
    write('PATCH', base+'/futu-row', {'expected_row_version': 1, 'quantity': '2'}, 409)
    write('DELETE', base+'/futu-row', {'expected_row_version': 1, 'confirm': True}, 409)
    payload = dict(broker='中金财富', asset_id='ABC', asset_name='测试', asset_type='a_stock', quantity='2', currency='CNY')
    write('POST', base, {**payload, 'quantity': '-1'}, 422)
    created = write('POST', base, payload, 201)['holding']
    url = base+'/'+created['record_id']
    write('PATCH', url, {'quantity': '-1', 'expected_row_version': 1}, 422)
    write('PATCH', url, {'quantity': '3', 'expected_row_version': 1})
    write('PATCH', url, {'quantity': '4', 'expected_row_version': 1}, 409)
    write('PATCH', url, {'quantity': '0', 'expected_row_version': 2})
    assert len(client.get(base).json()['items']) == 1
    assert len(client.get(base+'?include_zero=true').json()['items']) == 2
    write('DELETE', url, {'confirm': True, 'expected_row_version': 3, 'reason': '误录'})
    for resource in ('overview', 'holdings'):
        assert client.get('/api/accounts/lx/'+resource).json()['post_snapshot_holdings_update']['detected'] is True
    with env['storage'].connection_manager.read_connection() as conn:
        assert conn.execute("SELECT count(*) FROM holding_audit_log WHERE action='manual_delete' AND actor='mino_web:user'").fetchone()[0] == 1
        for table, rows in history.items():
            assert [tuple(r) for r in conn.execute('SELECT * FROM '+table)] == rows
    lease = upstream.post('/internal/backup-quiesce/acquire', json={'ttl_seconds': 30, 'reason': 'offline test'})
    assert lease.status_code == 200
    assert write('POST', base, payload, 503)['error_code'] == 'WRITE_BACKEND_QUIESCING'
    assert client.get(base).status_code == 200
    processes[0].terminate()
    processes[0].join(5)
    assert client.get(base).status_code == 200
    assert write('POST', base, payload, 503)['error_code'] == 'WRITE_BACKEND_UNAVAILABLE'
