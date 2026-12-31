"""Offline listener boundary regressions: synthetic mappings, clock and SDK only."""
from datetime import datetime, timedelta
import inspect
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src import config
from src.app.futu_listener_config import listener_config
from src.app.futu_listener_sdk import DealSession, bounded_context_class
from src.app.futu_deal_listener import FutuDealListener
from src.app.operation_state import OperationStateStore
from src.app.operation_state._futu_listener_mixin import trusted, changed, load_state, save_state
from src.app.operation_state._schema import verify_operation_state_schema_readonly

PROFILE = {'host': '127.0.0.1', 'port': 12345, 'acc_id': 101, 'trd_env': 'REAL', 'trd_market': 'US'}
MAPPINGS = {'alice': PROFILE | {'mapping': 'mapping-a'},
            'bob': PROFILE | {'port': 12346, 'acc_id': 202, 'mapping': 'mapping-b'}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('MINO_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(config, '_cached_config', {})
    clock = [datetime(2026, 12, 23, 10)]
    store = OperationStateStore(tmp_path / 'operation.sqlite3', now_factory=lambda: clock[0])
    return store, clock


def claim(store):
    return store.claim_futu_refresh(mode='active', mappings=MAPPINGS)


def result(**extra):
    return {'success': True, 'status': 'written', 'dry_run': False, 'source': 'futu-openapi',
            'receipt_persisted': True, 'reconciliation': {'status': 'trusted'},
            'cash_mmf': {'cash_observations': {'USD': 10}}, 'positions': [], **extra}


def settle(store, item, data=None):
    store.settle_futu_refresh(account=item['account'], request_id=item['request_id'], result=data or result())


def state(store, account='alice'):
    with store._connect() as conn:
        return load_state(conn, account, MAPPINGS[account]['mapping'])


@pytest.mark.parametrize('mode', ['off', 'observe', 'active'])
def test_mode_source_matrix(env, mode):
    store, clock = env
    store.accept_futu_refresh(account='alice', request_id='manual', source='manual_cli')
    store.accept_futu_refresh(account='bob', request_id='om')
    store.record_listener_event('alice', 'mapping-a', 'HK:fill-1', immediate=True)
    rows = []
    for _ in range(3):
        item = store.claim_futu_refresh(mode=mode, mappings=MAPPINGS)
        if item:
            rows.append(item['source'])
            settle(store, item, {'success': True})
    assert 'manual_cli' in rows
    assert ('om_durable' in rows) == (mode != 'active')
    assert 'futu_listener' not in rows  # Active blocks takeover while OM remains.
    assert store.listener_blocked() == (mode == 'active')


def test_mapping_invalidated_and_rollback_completed_skipped(env):
    store, _ = env
    store.record_listener_event('alice', 'old-mapping', 'fill', immediate=True)
    assert claim(store) is None
    with store._connect() as c:
        row = c.execute('SELECT * FROM futu_refresh_inbox').fetchone()
    assert row['state'] == 'completed'
    assert json.loads(row['result_json'])['status'] == 'skipped'


def test_debounce_dedup_revision_late_and_deadline(env):
    store, clock = env
    start = clock[0]
    for second in range(10):
        clock[0] = start + timedelta(seconds=second)
        assert store.record_listener_event('alice', 'mapping-a', f'US:fill:{second}')
        assert not store.record_listener_event('alice', 'mapping-a', f'US:fill:{second}')
        assert claim(store) is None
    clock[0] = start + timedelta(seconds=10)
    item = claim(store)
    assert item['account'] == 'alice'
    # Running snapshot doesn't absorb the next batch or cause an obsolete review.
    store.record_listener_event('alice', 'mapping-a', 'US:fill:CHANGED:qty2')
    settle(store, item)
    clock[0] += timedelta(seconds=3)
    next_ = claim(store)
    assert json.loads(next_['listener_json'])['round'] == 0
    settle(store, next_, result(positions=[{'action': 'update'}]))
    assert claim(store) is None
    assert state(store)['change_version']


def test_two_reviews_persistent_and_failure_does_not_consume_round(env):
    store, clock = env
    store.record_listener_event('alice', 'mapping-a', 'real-fill', immediate=True)
    item = claim(store)
    settle(store, item)
    clock[0] += timedelta(seconds=5)
    item = claim(store)
    assert json.loads(item['listener_json'])['round'] == 1
    settle(store, item, {'success': False})
    assert claim(store) is None
    clock[0] += timedelta(minutes=1)
    # Recreate store, proving retry and state are durable.
    restarted = OperationStateStore(store.db_path, now_factory=lambda: clock[0])
    item = claim(restarted)
    assert json.loads(item['listener_json'])['round'] == 1
    settle(restarted, item)
    clock[0] += timedelta(seconds=15)
    item = claim(restarted)
    assert json.loads(item['listener_json'])['round'] == 2
    settle(restarted, item)
    clock[0] += timedelta(days=1)
    assert claim(restarted) is None
    assert not state(restarted).get('change_version')


def test_new_deal_supersedes_waiting_review_and_restart_recovers_running(env):
    store, clock = env
    store.record_listener_event('alice', 'mapping-a', 'real-fill', immediate=True)
    item = claim(store)
    store.recover_futu_refreshes()
    assert claim(store)['request_id'] == item['request_id']
    settle(store, item)
    store.record_listener_event('alice', 'mapping-a', 'late')
    clock[0] += timedelta(seconds=3)
    assert json.loads(claim(store)['listener_json'])['round'] == 0


@pytest.mark.parametrize('invalid', [{'success': False}, {'receipt_persisted': False},
                                   {'partial_write_possible': True}, {'dry_run': True},
                                   {'reconciliation': {'status': 'pending'}}])
def test_untrusted_not_verified(invalid):
    assert not trusted(result(**invalid))


def test_real_cash_and_positions_change_fields():
    assert changed(result(cash_mmf={'cash_observations': {'USD': '10.00'}}), {'USD': 9})
    assert not changed(result(cash_mmf={'cash_observations': {'USD': '10.00'}}), {'USD': 10})
    assert not changed(result(), None)
    assert changed(result(cash_mmf={'cash_write': {'delta': 2}}), None)
    assert changed(result(cash_mmf={'items': [{'updated': True}]}), None)
    assert changed(result(positions=[{'quantity_changed': True}]), None)


@pytest.mark.parametrize('delivery,recovery', [('sent', True), ('pending', False), ('failed', False),
                                             ('unknown', False), ('claimed', False), ('sending', False)])
def test_health_alert_actual_delivery_cycle(env, delivery, recovery):
    store, clock = env
    assert not store.listener_health('alice', 'mapping-a', connected=False, notifications=True)
    clock[0] += timedelta(seconds=180)
    keys = store.listener_health('alice', 'mapping-a', connected=False, notifications=True)
    assert len(keys) == 1
    assert store.listener_health('alice', 'mapping-a', connected=False, notifications=True) == []
    alert = keys[0]
    with store._connect() as c:
        c.execute('UPDATE operation_receipt_outbox SET status=? WHERE receipt_key=?', (delivery, alert))
        s = load_state(c, 'alice', 'mapping-a')
        s['verified'] = True
        save_state(c, 'alice', 'mapping-a', s)
    recovered = store.listener_health('alice', 'mapping-a', connected=True, notifications=True)
    assert bool(recovered) == recovery
    assert not store.listener_health('alice', 'mapping-a', connected=True, notifications=True)
    if delivery in ('claimed', 'sending'):
        assert state(store)['fault_since']
    elif delivery in ('pending', 'failed'):
        assert store.get_operation_receipt(alert) is None
    elif delivery == 'unknown':
        assert store.get_operation_receipt(alert)['status'] == 'unknown'


def test_disabled_and_transient_fault_stay_silent(env):
    store, clock = env
    store.listener_health('alice', 'mapping-a', connected=False, notifications=False)
    clock[0] += timedelta(seconds=200)
    assert not store.listener_health('alice', 'mapping-a', connected=False, notifications=False)
    with store._connect() as c:
        assert c.execute('SELECT count(*) FROM operation_receipt_outbox').fetchone()[0] == 0
        s = load_state(c, 'alice', 'mapping-a')
        s['verified'] = True
        save_state(c, 'alice', 'mapping-a', s)
    assert not store.listener_health('alice', 'mapping-a', connected=True, notifications=True)


@pytest.mark.parametrize('mode', ['off', 'observe', 'active'])
def test_pause_and_observe_no_writes(env, mode):
    store, _ = env
    paused = [True]
    listener = FutuDealListener(store, mode, MAPPINGS, is_paused=lambda: paused[0])
    listener.threads = [Mock()]  # No actual threads or provider for this state-machine test.
    before = store.db_path.read_bytes()
    listener._emit('alice', 'connected')
    listener._emit('alice', 'deal', 'OPTION:new')
    listener.tick()
    assert store.db_path.read_bytes() == before
    paused[0] = False
    listener.tick()
    assert (claim(store) is not None) == (mode == 'active')
    if mode != 'active':
        assert store.db_path.read_bytes() == before


def test_legacy_migration_schema_and_backup_table_lists(env):
    store, _ = env
    with store._connect() as c:
        c.execute('DROP TABLE futu_deal_listener')
        c.execute('DROP TABLE futu_deal_seen')
        c.execute('ALTER TABLE futu_refresh_inbox DROP COLUMN listener_json')
        c.execute('ALTER TABLE futu_refresh_inbox DROP COLUMN source')
    store = OperationStateStore(store.db_path)
    with store._connect() as c:
        verify_operation_state_schema_readonly(c)
    from src.storage.sqlite.backup import REQUIRED_OPERATION_TABLES, OPERATION_DATA_TABLES
    assert {'futu_deal_listener', 'futu_deal_seen'} <= set(REQUIRED_OPERATION_TABLES) & set(OPERATION_DATA_TABLES)


class FakeContext:
    instances = []
    subscribe = 0
    accounts = [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}]
    logged_in = True
    connect_result = 0

    def __init__(self, **kw):
        self.kw = kw
        self.closed = False
        self._auto_reconnect = True
        self.instances.append(self)
        self._init_connect_sync()

    def _init_connect_sync(self):
        assert self._auto_reconnect is False
        return self.connect_result

    def set_handler(self, handler):
        self.handler = handler
        return 0

    def get_global_state(self):
        return 0, {'trd_logined': self.logged_in}

    def get_acc_list(self):
        return 0, SimpleNamespace(to_dict=lambda _: self.accounts)

    def get_sync_conn_id(self):
        return 99

    def _query_sync(self, *args, **kw):
        assert kw == {'acc_id_list': [101], 'conn_id': 99}
        return self.subscribe, '', None

    def close(self):
        self.closed = True


@pytest.fixture
def sdk(monkeypatch):
    monkeypatch.setattr(FakeContext, 'subscribe', 0)
    monkeypatch.setattr(FakeContext, 'connect_result', 0)
    monkeypatch.setattr(FakeContext, 'logged_in', True)
    monkeypatch.setattr(FakeContext, 'accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}])
    return SimpleNamespace(OpenSecTradeContext=FakeContext, TradeDealHandlerBase=object,
                           RET_OK=0, TrdMarket=SimpleNamespace(NONE='NONE'),
                           listener_protocol=(SimpleNamespace(pack_req=Mock(), unpack_rsp=Mock()), 1))


@pytest.mark.parametrize('field,value,code', [
    ('subscribe', -1, 'subscription_failed'),
    ('connect_result', -1, 'connection_failed'),
    ('logged_in', '0', 'trade_login_unavailable'),
    ('accounts', [], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 202, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'SIMULATE', 'acc_status': 'ACTIVE'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'real', 'acc_status': 'ACTIVE'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'DISABLED'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': None}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': ''}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'N/A'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 1}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': True}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': ['ACTIVE']}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'},
                  {'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'},
                  {'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'DISABLED'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'},
                  {'acc_id': '101', 'trd_env': 'SIMULATE', 'acc_status': 'ACTIVE'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'},
                  {'acc_id': 202, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'},
                  {'acc_id': 202, 'trd_env': 'REAL', 'acc_status': 'DISABLED'}], 'account_identity_mismatch'),
    ('accounts', [{'acc_id': None, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}], 'account_verification_failed'),
    ('accounts', [{'acc_id': 'bad', 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}], 'account_verification_failed'),
    ('accounts', [{'acc_id': True, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}], 'account_verification_failed'),
    ('accounts', [{'acc_id': 101.0, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}], 'account_verification_failed'),
    ('accounts', [{'acc_id': 0, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}], 'account_verification_failed'),
    ('accounts', [{'acc_id': -101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'}], 'account_verification_failed'),
    ('accounts', [{'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'},
                  {'acc_id': 'corrupt', 'trd_env': 'REAL', 'acc_status': 'DISABLED'}], 'account_verification_failed'),
])
def test_sdk_fails_closed_and_closes(sdk, monkeypatch, field, value, code):
    monkeypatch.setattr(FakeContext, field, value)
    with pytest.raises(RuntimeError, match=f'^{code}$'):
        DealSession(PROFILE, Mock(), sdk=sdk)
    assert FakeContext.instances[-1].closed


@pytest.mark.parametrize('target_row', [
    {'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'},
    {'acc_id': '101', 'trd_env': 'REAL', 'acc_status': ' active '},
])
def test_deal_session_allows_multi_real_active_and_disabled_accounts_with_single_subscription(sdk, monkeypatch, target_row):
    accounts = [
        target_row,
        {'acc_id': 202, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'},
        {'acc_id': 303, 'trd_env': 'REAL', 'acc_status': 'DISABLED'},
        {'acc_id': 404, 'trd_env': 'SIMULATE', 'acc_status': 'ACTIVE'},
        {'acc_id': 505, 'trd_env': 'SIMULATE', 'acc_status': 'N/A'},
    ]
    monkeypatch.setattr(FakeContext, 'accounts', accounts)
    events = []
    session = DealSession(PROFILE, events.append, sdk=sdk)
    try:
        assert session.live
        for acc, env in [(202, 1), (303, 1), (404, 0), (101, 0), (101, 1)]:
            pb = SimpleNamespace(s2c=SimpleNamespace(header=SimpleNamespace(accID=acc, trdEnv=env, trdMarket=1),
                                                     orderFill=SimpleNamespace(SerializeToString=lambda: b'fill')))
            session.context.handler.on_recv_rsp(pb)
        assert len(events) == 1
        monkeypatch.setattr(FakeContext, 'accounts', [
            {'acc_id': 101, 'trd_env': 'REAL', 'acc_status': 'DISABLED'},
            {'acc_id': 202, 'trd_env': 'REAL', 'acc_status': 'ACTIVE'},
        ])
        with pytest.raises(RuntimeError, match='^account_identity_mismatch$'):
            session.check()
    finally:
        session.close()
    assert session.context.closed


def test_sdk_malformed_state_and_account_list_fail_closed(sdk, monkeypatch):
    monkeypatch.setattr(FakeContext, 'get_global_state', lambda _: (0, 'unexpected-payload'))
    with pytest.raises(RuntimeError, match='^trade_login_unavailable$'):
        DealSession(PROFILE, Mock(), sdk=sdk)
    assert FakeContext.instances[-1].closed
    monkeypatch.setattr(FakeContext, 'get_global_state', lambda _: (0, {'trd_logined': True}))
    monkeypatch.setattr(FakeContext, 'get_acc_list', lambda _: (0, 'not-a-dataframe'))
    with pytest.raises(RuntimeError, match='^account_verification_failed$'):
        DealSession(PROFILE, Mock(), sdk=sdk)
    assert FakeContext.instances[-1].closed
    monkeypatch.setattr(FakeContext, 'get_acc_list', lambda _: (0, SimpleNamespace(to_dict=lambda _: ['bad-row'])))
    with pytest.raises(RuntimeError, match='^account_verification_failed$'):
        DealSession(PROFILE, Mock(), sdk=sdk)
    assert FakeContext.instances[-1].closed


def test_raw_push_identity_all_markets_and_retired_callback(sdk):
    events = []
    session = DealSession(PROFILE, events.append, sdk=sdk)
    ctx = session.context
    for market in [1, 2, 3, 4]:
        for acc, env in [(202, 1), (101, 0), (101, 1)]:
            pb = SimpleNamespace(s2c=SimpleNamespace(header=SimpleNamespace(accID=acc, trdEnv=env, trdMarket=market),
                                                   orderFill=SimpleNamespace(SerializeToString=lambda: b'fill:qty:revision')))
            ctx.handler.on_recv_rsp(pb)
    assert len(events) == 4
    session.close()
    ctx.handler.on_recv_rsp(pb)
    assert len(events) == 4


def test_pinned_sdk_private_signatures_without_opening_context():
    pytest.importorskip('futu')
    from futu import OpenSecTradeContext
    from futu.trade.trade_query import SubAccPush
    assert list(inspect.signature(OpenSecTradeContext._init_connect_sync).parameters) == ['self']
    assert list(inspect.signature(OpenSecTradeContext.on_api_socket_reconnected).parameters) == ['self']
    assert 'acc_id_list' in inspect.signature(SubAccPush.pack_req).parameters
    assert 'conn_id' in inspect.signature(SubAccPush.pack_req).parameters
    cls = bounded_context_class(SimpleNamespace(OpenSecTradeContext=FakeContext, RET_OK=0))
    assert cls().on_api_socket_reconnected() == (0, '')


def test_configuration_off_compatibility_and_listener_fingerprint(monkeypatch):
    def config_for(mode, profiles):
        values = {'futu.listener.mode': mode, 'futu.profiles': profiles}
        monkeypatch.setattr(config, 'get', lambda key, default=None: values.get(key, default))
        monkeypatch.setattr(config, 'get_futu_profile', lambda _: PROFILE)
    config_for('off', {'alice': {}, 'bob': {}})
    assert listener_config() == ('off', {})
    config_for('active', {'alice': {}, 'bob': {}})
    with pytest.raises(ValueError):
        listener_config()
    config_for('active', {'alice': {'realtime_listener_enabled': 'false'}})
    with pytest.raises(ValueError):
        listener_config()
    config_for('active', {'alice': {}})
    assert listener_config()[1]['alice']['mapping'] == config._futu_profile_fingerprint(PROFILE)
    config_for('active', {'alice': {'realtime_listener_enabled': False}})
    assert listener_config()[1] == {}


def test_active_http_blocks_both_om_paths_preserves_manual(env, monkeypatch):
    from fastapi.testclient import TestClient
    from src.service.application import PortfolioService
    from src.service.http import create_app
    store, _ = env
    monkeypatch.setattr('src.app.futu_listener_config.listener_config', lambda: ('active', {}))
    service = PortfolioService(operation_state_store=store)
    monkeypatch.setattr(config, 'get_futu_profile', lambda _: PROFILE)
    service.refresh_futu_holdings = Mock(return_value={'success': True})
    with TestClient(create_app(service), client=('127.0.0.1', 51000)) as client:
        for path in ['refresh-requests', 'durable-refresh-requests']:
            response = client.post('/api/v1/futu/holdings/' + path, json={'account': 'alice', 'request_id': 'same'})
            assert response.status_code == 404
        assert service.accept_futu_holdings_refresh(account='alice', request_id='manual', source='manual_cli')['success']
    assert all(call.kwargs == {'account': 'alice', 'request_id': 'manual'}
               for call in service.refresh_futu_holdings.call_args_list)


def test_pre_listener_schema_readonly_acceptance_is_explicit_and_exact(env):
    store, _ = env
    with store._connect() as c:
        c.execute('DROP TABLE futu_deal_listener')
        c.execute('DROP TABLE futu_deal_seen')
        c.execute('ALTER TABLE futu_refresh_inbox DROP COLUMN listener_json')
        c.execute('ALTER TABLE futu_refresh_inbox DROP COLUMN source')
        c.execute("DELETE FROM operation_meta WHERE key='futu_deal_listener_schema_version'")
        verify_operation_state_schema_readonly(c, allow_pre_listener=True)
        with pytest.raises(RuntimeError):
            verify_operation_state_schema_readonly(c)
        c.execute('DROP INDEX idx_futu_refresh_due')
        with pytest.raises(RuntimeError):
            verify_operation_state_schema_readonly(c, allow_pre_listener=True)


def test_session_threads_exit_and_reconnect_marks_full_reconciliation(env):
    from threading import Event
    store, _ = env
    started = Event()
    instances = []
    class Session:
        def __init__(self, profile, emit):
            instances.append(self)
            self.closed = False
            started.set()
        def check(self):
            pass
        def close(self):
            self.closed = True
    listener = FutuDealListener(store, 'active', {'alice': MAPPINGS['alice']}, session_factory=Session)
    try:
        listener.tick()
        assert started.wait(1)
        # On first tick a thread may not yet have published readiness.
        listener._emit('alice', 'connected')
        listener.tick()
        assert claim(store)['account'] == 'alice'
    finally:
        threads = list(listener.threads)
        listener.close()
    assert all(not t.is_alive() for t in threads)
    assert all(s.closed for s in instances)


def test_poll_only_notices_current_account_and_ignores_stale_responses():
    import subprocess
    from pathlib import Path
    text = Path('src/web/static/site.js').read_text()
    snippet = text[text.index('  let listenerVersion ='):text.index('  function renderOverviewUpdate')]
    script = """
const assert = require('assert');
let poll; let pending; let notices=[];
const state={account:'alice',generation:1};
const document={hidden:false};
const window={setInterval: fn => {poll=fn;}};
const api=async()=>new Promise(resolve => {pending=resolve;});
const showNotice=(id,text)=>notices.push(text);
""" + snippet + """
(async()=>{
 renderRefresh({futu_listener:{mode:'active',enabled:true,change_version:'a'},futu_refresh:{status:'ok'}});
 let work=poll(); pending({accounts:[{account_id:'alice',sync_status:{futu_listener:{mode:'active',enabled:true,change_version:'a'}}},{account_id:'bob',sync_status:{futu_listener:{mode:'active',enabled:true,change_version:'b2'}}}]}); await work;
 assert(!notices.some(x=>x.includes('数据已更新')));
 work=poll(); pending({accounts:[{account_id:'alice',sync_status:{futu_listener:{mode:'active',enabled:true,change_version:'a2'}}}]}); await work;
 assert(notices.at(-1).includes('数据已更新'));
 renderRefresh({futu_listener:{mode:'active',enabled:true,change_version:'a2'},futu_refresh:{status:'ok'}});
 assert.equal(notices.at(-1),'');
 work=poll(); state.account='bob';state.generation++;
 pending({accounts:[{account_id:'alice',sync_status:{futu_listener:{mode:'active',enabled:true,change_version:'a3'}}}]}); await work;
 assert.equal(notices.at(-1),'');
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)


def test_web_listener_projection_redacts_and_missing_db_degrades(env, tmp_path):
    from dataclasses import replace
    from tests.test_web_security import _make_settings
    from src.web.repository import WebRepository
    store, _ = env
    settings = replace(_make_settings(tmp_path), operation_state_db_path=store.db_path,
                       futu_listener_mode='active', futu_listener_enabled=('alice', 'bob'))
    store.record_listener_event('alice', 'mapping-a', immediate=True)
    settle(store, claim(store), result(positions=[{'quantity_changed': True}]))
    store.listener_health('alice', 'mapping-a', connected=True, notifications=False)
    repo = WebRepository(settings)
    primary = repo._listener('alice')
    secondary = repo._listener('bob')
    assert primary['change_version']
    assert not secondary['change_version']
    assert primary['enabled'] and primary['mode'] == 'active'
    assert primary['latest_result']['changed']
    raw = json.dumps(primary)
    for secret in ('mapping-a', 'acc_id', '127.0.0.1', '12345', 'cash', '101'):
        assert secret not in raw
    store.db_path.unlink()
    assert not repo._listener('alice')['available']


def test_pinned_raw_protobuf_revision_and_environment(sdk):
    pytest.importorskip('futu')
    from futu.common.constant import TrdEnv
    from futu.common.pb import Trd_UpdateOrderFill_pb2
    assert TrdEnv.to_number(TrdEnv.REAL) == (True, 1)
    session = DealSession(PROFILE, emit := Mock(), sdk=sdk)
    try:
        packet = Trd_UpdateOrderFill_pb2.Response()
        packet.retType = 0
        packet.s2c.header.accID = 101
        packet.s2c.header.trdEnv = 1
        packet.s2c.header.trdMarket = 1
        # Required fields vary by protobuf, use partial serialization for synthetic fill.
        descriptor = packet.s2c.orderFill.DESCRIPTOR
        for field in descriptor.fields:
            if field.is_required:
                setattr(packet.s2c.orderFill, field.name, '' if field.type == field.TYPE_STRING else 1)
        packet.s2c.orderFill.qty = 1
        session.context.handler.on_recv_rsp(packet)
        packet.s2c.orderFill.qty = 2
        session.context.handler.on_recv_rsp(packet)
        assert emit.call_count == 2
        assert emit.call_args_list[0] != emit.call_args_list[1]
    finally:
        session.close()


def test_dedup_and_completed_audit_are_bounded(env):
    store, clock = env
    # Seed an old retention window cheaply, then exercise normal event pruning.
    with store._connect() as c:
        c.executemany('INSERT INTO futu_deal_seen VALUES(?,?,?,?)',
                      [('alice', 'mapping-a', str(i), clock[0].isoformat()) for i in range(2050)])
    for i in range(25):
        store.record_listener_event('alice', 'mapping-a', str(i) + ':revision')
    with store._connect() as c:
        assert c.execute('SELECT count(*) FROM futu_deal_seen').fetchone()[0] == 2048
        assert c.execute("SELECT count(*) FROM futu_refresh_inbox WHERE state='completed'").fetchone()[0] <= 20


def test_inflight_alert_waits_for_actual_settlement_before_recovery(env):
    store, clock = env
    store.listener_health('alice', 'mapping-a', connected=False, notifications=True)
    clock[0] += timedelta(seconds=180)
    alert = store.listener_health('alice', 'mapping-a', connected=False, notifications=True)[0]
    with store._connect() as c:
        c.execute("UPDATE operation_receipt_outbox SET status='claimed' WHERE receipt_key=?", (alert,))
        s = load_state(c, 'alice', 'mapping-a')
        s['verified'] = True
        save_state(c, 'alice', 'mapping-a', s)
    assert not store.listener_health('alice', 'mapping-a', connected=True, notifications=True)
    with store._connect() as c:
        c.execute("UPDATE operation_receipt_outbox SET status='sent' WHERE receipt_key=?", (alert,))
    assert store.listener_health('alice', 'mapping-a', connected=True, notifications=True) == [alert + '-recovered']
    assert not store.listener_health('alice', 'mapping-a', connected=True, notifications=True)


def test_alert_and_recovery_dispatch_use_real_outbox_with_fake_renderer(env, monkeypatch):
    from src.app.operation_receipt_outbox_service import OperationReceiptOutboxService
    from src.app.holdings_receipt_service import HoldingsReceiptService
    store, clock = env
    monkeypatch.setattr(config, 'feishu_notifications_enabled', lambda: True)
    deliveries = []
    def render(payload):
        deliveries.append(payload)
        return {'success': True, 'delivery_state': 'accepted', 'message_id': 'fake-message'}
    dispatcher = OperationReceiptOutboxService(store=store, renderers={
        'futu_listener_fault': render, 'futu_listener_recovered': render})
    store.listener_health('alice', 'mapping-a', connected=False, notifications=True)
    clock[0] += timedelta(seconds=180)
    keys = store.listener_health('alice', 'mapping-a', connected=False, notifications=True)
    assert dispatcher.dispatch_pending(receipt_key=keys[0])['sent'] == 1
    assert dispatcher.dispatch_pending(receipt_key=keys[0])['attempted'] == 0
    with store._connect() as c:
        s = load_state(c, 'alice', 'mapping-a')
        s['verified'] = True
        save_state(c, 'alice', 'mapping-a', s)
    keys = store.listener_health('alice', 'mapping-a', connected=True, notifications=True)
    assert dispatcher.dispatch_pending(receipt_key=keys[0])['sent'] == 1
    assert deliveries == [{'account': 'alice'}, {'account': 'alice'}]
    for type_ in ('futu_listener_fault', 'futu_listener_recovered'):
        assert 'alice' in HoldingsReceiptService.build_message(type_, {'account': 'alice'})


def test_real_sdk_global_state_boolean_and_subscription_response_contract(sdk, monkeypatch):
    pytest.importorskip('futu')
    from futu.common.pb import GetGlobalState_pb2, Trd_SubAccPush_pb2
    from futu.quote.quote_query import GlobalStateQuery
    from futu.trade.trade_query import SubAccPush
    from futu.common.open_context_base import OpenContextBase
    response = GetGlobalState_pb2.Response()
    response.retType = 0
    response.s2c.trdLogined = True
    ret, _, parsed = GlobalStateQuery.unpack_rsp(response)
    assert ret == 0 and parsed['trd_logined'] is True
    subscription = Trd_SubAccPush_pb2.Response()
    subscription.retType = 0
    assert SubAccPush.unpack_rsp(subscription) == (0, '', None)
    monkeypatch.setattr(FakeContext, 'get_global_state', lambda _: (ret, parsed))
    monkeypatch.setattr(FakeContext, '_query_sync', lambda *a, **kw: SubAccPush.unpack_rsp(subscription))
    session = DealSession(PROFILE, Mock(), sdk=sdk)
    assert session.live
    session.close()
    assert OpenContextBase._query_sync(SimpleNamespace(), lambda: (-1, 'offline', None, None, None), Mock()) == (-1, 'offline', None)
    subscription.retType = -1
    with pytest.raises(RuntimeError, match='subscription_failed'):
        DealSession(PROFILE, Mock(), sdk=sdk)
    assert FakeContext.instances[-1].closed
    response.s2c.trdLogined = False
    _, _, parsed = GlobalStateQuery.unpack_rsp(response)
    with pytest.raises(RuntimeError, match='trade_login_unavailable'):
        DealSession(PROFILE, Mock(), sdk=sdk)


def test_real_callback_executor_closed_after_failed_connect():
    pytest.importorskip('futu')
    from threading import RLock
    from futu.common.callback_executor import CallbackExecutor
    from futu.common.open_context_base import OpenContextBase, ContextStatus
    executors = []
    class FailedContext:
        close = OpenContextBase.close
        _close_callback_executor = OpenContextBase._close_callback_executor
        def __init__(self, **kw):
            self._lock = RLock()
            self._callback_executor = CallbackExecutor()
            executors.append(self._callback_executor)
            self._auto_reconnect = True
            self._status = ContextStatus.CLOSED
            self._init_connect_sync()
        def _init_connect_sync(self):
            assert not self._auto_reconnect
            return -1
        def conn_str(self):
            return 'synthetic-offline'
    cls = bounded_context_class(SimpleNamespace(OpenSecTradeContext=FailedContext, RET_OK=0))
    try:
        for _ in range(5):
            ctx = cls()
            assert ctx.listener_connect_result == -1
            ctx.close()
            executors[-1]._thread.join(timeout=1)
            assert not executors[-1]._thread.is_alive()
    finally:
        for executor in executors:
            executor.close()
            executor._thread.join(timeout=1)


@pytest.mark.parametrize('listener_query', [True, False])
def test_quote_context_failure_is_bounded_only_for_listener(monkeypatch, sdk, listener_query):
    from src.app.futu_balance_sync_service import FutuOpenApiBalanceProvider
    from src.app.futu_listener_sdk import LISTENER_QUERY
    class OfflineQuote(FakeContext):
        def _init_connect_sync(self):
            if listener_query:
                assert not self._auto_reconnect
            else:
                assert self._auto_reconnect
            return -1
    sdk.OpenQuoteContext = OfflineQuote
    provider = FutuOpenApiBalanceProvider.__new__(FutuOpenApiBalanceProvider)
    provider.host, provider.port = '127.0.0.1', 1
    trade = Mock()
    monkeypatch.setattr(provider, '_import_sdk', lambda: sdk)
    monkeypatch.setattr(provider, '_open_trade_context', lambda _: trade)
    monkeypatch.setattr(provider, '_verify_account_authority', Mock())
    monkeypatch.setattr(provider, '_fetch_accinfo_row', lambda *args: {})
    monkeypatch.setattr(provider, '_fetch_position_rows', lambda *args: [{'code': 'US.FAKE'}])
    monkeypatch.setattr(provider, '_fetch_security_types', Mock(side_effect=ValueError('ordinary quote failure')))
    token = LISTENER_QUERY.set(listener_query)
    try:
        with pytest.raises((RuntimeError, ValueError), match='listener quote connection|ordinary quote failure'):
            provider.fetch_portfolio()
    finally:
        LISTENER_QUERY.reset(token)
    assert OfflineQuote.instances[-1].closed
    trade.close.assert_called_once()
    assert provider._fetch_security_types.call_count == (0 if listener_query else 1)


def test_pause_holds_real_host_exclusive_lock_without_db_access(env, monkeypatch):
    from src.process_lock import host_quiesce_exclusive
    store, _ = env
    paused = [True]
    listener = FutuDealListener(store, 'active', MAPPINGS, is_paused=lambda: paused[0])
    listener.threads = [Mock()]
    listener._emit('alice', 'deal', 'US.FAKE:1')
    with monkeypatch.context() as patch:
        patch.setattr(store, 'listener_blocked', Mock(side_effect=AssertionError('DB during backup')))
        with host_quiesce_exclusive(data_dir=store.db_path.parent, timeout=1):
            listener.tick()
            assert listener.overflow['alice'].is_set()
            assert listener.review_pending['alice'].is_set()
            assert listener.queues['alice'].empty()
    paused[0] = False
    listener.tick()
    item = claim(store)
    assert json.loads(item['listener_json'])['review'] is True


@pytest.mark.parametrize('status', ['sent', 'unknown', 'claimed', 'sending', 'pending', 'failed'])
def test_existing_alert_is_not_dispatched_each_tick(env, status):
    store, clock = env
    store.listener_health('alice', 'mapping-a', connected=False, notifications=True)
    clock[0] += timedelta(seconds=180)
    key = store.listener_health('alice', 'mapping-a', connected=False, notifications=True)[0]
    with store._connect() as c:
        c.execute('UPDATE operation_receipt_outbox SET status=? WHERE receipt_key=?', (status, key))
    assert store.listener_health('alice', 'mapping-a', connected=False, notifications=True) == []


@pytest.mark.parametrize('fault', ['dispatch', 'persistence', 'global_tick'])
def test_listener_account_failure_does_not_starve_other_account_or_manual(env, monkeypatch, fault):
    from src.app.futu_refresh_worker import FutuRefreshWorker
    store, clock = env
    dispatch = Mock(side_effect=RuntimeError('fake-notification-failure'))
    listener = FutuDealListener(store, 'active', MAPPINGS, dispatch=dispatch, notifications=lambda: True)
    listener.threads = [Mock()]
    store.listener_health('alice', 'mapping-a', connected=False, notifications=True)
    clock[0] += timedelta(seconds=180)
    listener._emit('bob', 'deal', 'HK.FAKE:1')
    if fault == 'persistence':
        original = store.record_listener_event
        monkeypatch.setattr(store, 'record_listener_event', lambda a, *args, **kw: (_ for _ in ()).throw(RuntimeError('fake-db-failure')) if a == 'alice' else original(a, *args, **kw))
        listener._emit('alice', 'deal', 'US.FAKE:1')
    if fault == 'global_tick':
        monkeypatch.setattr(listener, 'tick', Mock(side_effect=RuntimeError('fake-tick-failure')))
    store.accept_futu_refresh(account='bob', request_id='manual', source='manual_cli')
    calls = []
    def refresh(**identity):
        calls.append(identity)
        worker.stop.set()
        return {'success': True}
    worker = FutuRefreshWorker(store, refresh, listener=listener)
    worker._run_owned()
    assert calls == [{'account': 'bob', 'request_id': 'manual'}]
    if fault != 'global_tick':
        with store._connect() as c:
            assert c.execute("SELECT 1 FROM futu_refresh_inbox WHERE account='bob' AND source='futu_listener'").fetchone()
    if fault == 'dispatch':
        dispatch.assert_called_once()


@pytest.mark.parametrize('first', ['connect', 'deal', 'review', 'running_deal'])
def test_connection_reconcile_does_not_create_or_swallow_deal_reviews(env, first):
    store, clock = env
    if first in ('deal', 'review', 'running_deal'):
        store.record_listener_event('alice', 'mapping-a', 'real-deal', immediate=True)
    if first in ('review', 'running_deal'):
        item = claim(store)
        if first == 'review':
            settle(store, item)
    store.record_listener_event('alice', 'mapping-a', immediate=True)
    if first == 'running_deal':
        store.recover_futu_refreshes()
    rounds = []
    for _ in range(5):
        item = claim(store)
        if item is None:
            clock[0] += timedelta(seconds=20)
            continue
        rounds.append(json.loads(item['listener_json'])['round'])
        settle(store, item)
        clock[0] += timedelta(seconds=20)
    assert rounds == ([0] if first == 'connect' else [1, 2] if first == 'review' else [0, 0, 1, 2] if first == 'running_deal' else [0, 1, 2])
    assert claim(store) is None
    assert changed(result(positions=[{'action': 'zero', 'quantity_changed': False, 'cost_changed': True}]), None)
    assert not changed(result(positions=[{'action': 'unchanged', 'quantity_changed': False}]), None)


def test_future_listener_schema_rejected_without_rewriting_metadata(env):
    store, _ = env
    with store._connect() as c:
        c.execute("UPDATE operation_meta SET value='2' WHERE key='futu_deal_listener_schema_version'")
    with pytest.raises(RuntimeError, match='unsupported newer futu deal listener'):
        OperationStateStore(store.db_path)
    with store._connect() as c:
        assert c.execute("SELECT value FROM operation_meta WHERE key='futu_deal_listener_schema_version'").fetchone()[0] == '2'
    with pytest.raises(RuntimeError, match='unsupported futu deal listener'):
        store._validate()


def test_example_yaml_off_parses_as_string_and_runtime_loader(monkeypatch):
    import yaml
    from pathlib import Path
    data = yaml.safe_load(Path('config.example.yaml').read_text())
    assert data['futu']['listener']['mode'] == 'off'
    monkeypatch.setattr(config, '_cached_config', data)
    assert listener_config() == ('off', {})


def test_observe_logs_redacted_connection_and_push_counts_without_writes(env, caplog, monkeypatch):
    store, _ = env
    listener = FutuDealListener(store, 'observe', MAPPINGS)
    listener.threads = [Mock()]
    monkeypatch.setattr('src.app.futu_deal_listener.monotonic', lambda: 100)
    before = store.db_path.read_bytes()
    with caplog.at_level('INFO', logger='src.app.futu_deal_listener'):
        listener._emit('alice', 'connected')
        listener._emit('alice', 'deal', 'PRIVATE-FILL-ID')
        listener.tick()
        listener._emit('alice', 'disconnected')
        listener.tick()
    logs = caplog.text
    assert 'connected=True connections=1 disconnects=0 pushes=1' in logs
    assert 'connected=False connections=1 disconnects=1 pushes=1' in logs
    for secret in ('PRIVATE-FILL-ID', '12345', '127.0.0.1', 'mapping-a'):
        assert secret not in logs
    assert store.db_path.read_bytes() == before


@pytest.mark.parametrize('mode,enabled', [('off', True), ('observe', True), ('active', False), ('active', True)])
def test_web_current_mode_suppresses_historical_fault_and_has_stable_fallback(env, tmp_path, mode, enabled):
    from dataclasses import replace
    from tests.test_web_security import _make_settings
    from src.web.repository import WebRepository
    store, _ = env
    store.listener_health('alice', 'mapping-a', connected=False, notifications=False)
    settings = replace(_make_settings(tmp_path), operation_state_db_path=store.db_path,
                       futu_listener_mode=mode, futu_listener_enabled=('alice',) if enabled else ())
    repo = WebRepository(settings)
    assert repo._listener('alice')['has_error'] == (mode == 'active' and enabled)
    store.db_path.unlink()
    assert repo._listener('alice')['blocked'] is False


def test_web_config_rejects_invalid_listener_mode_or_profile_type(tmp_path):
    import yaml
    from src.web.config import load_web_settings
    path = tmp_path / 'web.yaml'
    env = {'MINO_CONFIG_FILE': str(path)}
    for data in ({'futu': {'profiles': []}}, {'futu': {'listener': {'mode': 'bogus'}}}):
        path.write_text(yaml.safe_dump(data))
        with pytest.raises(ValueError, match='futu.'):
            load_web_settings(environ=env)


def test_poll_displays_initial_and_updated_fault_block_recovery_and_stops_when_disabled():
    import subprocess
    from pathlib import Path
    text = Path('src/web/static/site.js').read_text()
    snippet = text[text.index('  let listenerVersion ='):text.index('  function renderOverviewUpdate')]
    script = """
const assert=require('assert');let poll,pending,calls=0,notice='';
const state={account:'alice',generation:1};const document={hidden:false};
const window={setInterval:fn=>poll=fn};
const api=async()=>{calls++;return new Promise(resolve=>pending=resolve);};
const showNotice=(_id,text)=>notice=text;
const sync=(extra={})=>({futu_listener:{mode:'active',enabled:true,change_version:'v1',...extra},futu_refresh:{status:'ok'}});
""" + snippet + """
(async()=>{
 renderRefresh(sync({has_error:true}));assert(notice.includes('暂不可用'));
 let work=poll();pending({accounts:[{account_id:'alice',sync_status:sync({blocked:true})}]});await work;
 assert(notice.includes('尚未接管'));
 work=poll();pending({accounts:[{account_id:'alice',sync_status:sync()}]});await work;
 assert.equal(notice,'');
 renderRefresh(sync({mode:'off'}));await poll();assert.equal(calls,2);
 renderRefresh(sync({enabled:false}));await poll();assert.equal(calls,2);
 renderRefresh(sync({mode:'observe'}));await poll();assert.equal(calls,2);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
    subprocess.run(['node', '-e', script], check=True, capture_output=True, text=True)


def test_double_account_worker_fake_sessions_real_full_sync_and_reconnect(env, monkeypatch, tmp_path):
    from dataclasses import replace
    from threading import Event, Thread
    from time import monotonic
    from tests.test_futu_cost_proof import _setup
    from src.app.futu_refresh_worker import FutuRefreshWorker
    from src.app.futu_listener_sdk import LISTENER_QUERY
    from src.service.application import PortfolioService
    store, clock = env
    setups = {account: _setup(tmp_path / account, kind='STOCK', market='US', account=account)
              for account in MAPPINGS}
    import hashlib
    snapshots = {a: replace(setup[2], account_id=MAPPINGS[a]['acc_id'],
                            account_fingerprint='sha256:' + hashlib.sha256(str(MAPPINGS[a]['acc_id']).encode()).hexdigest(),
                            profile_fingerprint=config._futu_profile_fingerprint(MAPPINGS[a]))
                 for a, setup in setups.items()}
    for account, (_, sync_service, _, _) in setups.items():
        sync_service.provider = SimpleNamespace(fetch_portfolio=lambda a=account: snapshots[a])
    sessions = {a: [] for a in MAPPINGS}
    reconnect = Event()
    class Session:
        def __init__(self, profile, emit):
            self.account = 'alice' if profile['acc_id'] == 101 else 'bob'
            self.emit = emit
            self.closed = False
            sessions[self.account].append(self)
        def check(self):
            if self.account == 'alice' and reconnect.is_set():
                reconnect.clear()
                raise RuntimeError('synthetic disconnect')
        def close(self):
            self.closed = True
    listener = FutuDealListener(store, 'active', MAPPINGS, session_factory=Session)
    original_wait = listener.stop.wait
    monkeypatch.setattr(listener.stop, 'wait', lambda seconds: original_wait(min(seconds, .01)))
    monkeypatch.setattr('src.app.futu_refresh_worker.POLL_SECONDS', .01)
    monkeypatch.setattr('src.app.FutuBalanceSyncService', lambda _: SimpleNamespace(
        sync_portfolio=lambda account, **kw: setups[account][1].sync_portfolio(account=account, **kw)))
    service = PortfolioService(storage=object(), operation_state_store=store)
    results = []
    def refresh(**identity):
        assert LISTENER_QUERY.get()
        data = service.refresh_futu_holdings(**identity)
        results.append((identity['account'], data))
        return data
    worker = FutuRefreshWorker(store, refresh, listener=listener)
    thread = Thread(target=worker.run)
    def wait_for(predicate):
        deadline = monotonic() + 5
        while not predicate():
            assert monotonic() < deadline, [(a, r.get('error'), r.get('reconciliation')) for a, r in results]
            Event().wait(.01)
    thread.start()
    try:
        wait_for(lambda: len(results) >= 2 and all(state(store, a).get('verified') for a in MAPPINGS))
        assert len(results) == 2  # startup has no deal reviews
        assert all(trusted(data) for _, data in results)
        baseline_bob = setups['bob'][0].get_holding_fresh('US.SYNTH128'.split('.', 1)[1], 'bob', '富途').quantity
        snapshot = snapshots['alice']
        snapshots['alice'] = replace(snapshot, source_snapshot_id='synthetic-alice-fill-1',
                                     positions=(replace(snapshot.positions[0], quantity=3, average_cost=1.25),))
        sessions['alice'][-1].emit('US.STOCK:fill-1')
        def seen_count():
            with store._connect() as c:
                return c.execute('SELECT count(*) FROM futu_deal_seen').fetchone()[0]
        wait_for(lambda: seen_count() == 1)
        clock[0] += timedelta(seconds=4)
        wait_for(lambda: len(results) >= 3 and state(store, 'alice').get('verified'))
        assert setups['alice'][0].get_holding_fresh('SYNTH128', 'alice', '富途').quantity == 3
        assert setups['bob'][0].get_holding_fresh('SYNTH128', 'bob', '富途').quantity == baseline_bob
        bob = snapshots['bob']
        assets = dict(bob.account_assets)
        assets['cash'] += 1
        assets['total_assets'] += 1
        snapshots['bob'] = replace(bob, cash_by_currency=bob.cash_by_currency | {'CNY': bob.cash_by_currency['CNY'] + 1}, account_assets=assets)
        sessions['bob'][-1].emit('HK.ETF:fill-2')
        wait_for(lambda: seen_count() == 2)
        clock[0] += timedelta(seconds=4)
        wait_for(lambda: len(results) >= 4 and state(store, 'bob').get('verified'))
        assert setups['bob'][0].get_holding_fresh('CNY-CASH', 'bob', '富途').quantity == 237
        assert all(trusted(data) for _, data in results)
        before = len(results)
        reconnect.set()
        wait_for(lambda: len(sessions['alice']) >= 2 and len(results) > before)
        wait_for(lambda: state(store, 'alice').get('verified') is True)
        clock[0] += timedelta(seconds=30)
        Event().wait(.05)
        assert len(results) == before + 1  # reconnect, no extra reviews
        with store._connect() as c:
            assert c.execute('SELECT count(*) FROM operation_receipt_outbox').fetchone()[0] == 0
    finally:
        worker.stop.set()
        thread.join(timeout=3)
    assert not thread.is_alive()
    assert all(session.closed for account_sessions in sessions.values() for session in account_sessions)


def test_injected_sdk_works_without_importing_optional_futu_package(sdk, monkeypatch):
    import builtins
    original = builtins.__import__
    def blocked(name, *args, **kwargs):
        if name == 'futu' or name.startswith('futu.'):
            raise ImportError('optional SDK deliberately absent')
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', blocked)
    session = DealSession(PROFILE, Mock(), sdk=sdk)
    assert session.live
    session.close()


def test_handler_registration_failure_closes_context(sdk, monkeypatch):
    monkeypatch.setattr(FakeContext, 'set_handler', lambda *args: -1)
    with pytest.raises(RuntimeError, match='handler_registration_failed'):
        DealSession(PROFILE, Mock(), sdk=sdk)
    assert FakeContext.instances[-1].closed


def test_zero_cost_only_action_uses_actual_sync_diff_contract():
    from src.app.futu_balance_sync_service import FutuBalanceSyncService
    from src.models import Holding
    from tests.test_futu_balance_sync_service import FakePortfolioStorage
    holding = Holding(asset_id='SYNTH', asset_name='Synthetic', asset_type='us_stock',
                      account='alice', broker='富途', quantity=0, avg_cost=3, currency='USD')
    service = FutuBalanceSyncService(FakePortfolioStorage([holding]))
    items, _ = service._build_position_diff([], account='alice', broker='富途', allow_empty_stock_snapshot=False)
    assert len(items) == 1
    assert items[0].action == 'zero' and items[0].quantity_changed is False and items[0].cost_changed is True
    assert changed(result(positions=[items[0].__dict__]), None)


def test_listener_inbox_keeps_only_summaries_and_latest_state_after_success_failure(env):
    store, clock = env
    fingerprints = []
    for index in range(3):
        store.record_listener_event('alice', 'mapping-a', immediate=True)
        item = claim(store)
        data = result(positions=[{'quantity_changed': True, 'asset_id': f'SYNTH{index}'}],
                      cash_mmf={'cash_observations': {'USD': index}})
        settle(store, item, data)
        row = store.get_futu_refresh(account='alice', request_id=item['request_id'])
        fingerprints.append(row['result']['result_fingerprint'])
        assert set(row['result']) == {'success', 'status', 'result_fingerprint'}
        clock[0] += timedelta(seconds=1)
    assert len(set(fingerprints)) == 3
    assert state(store)['latest_result']['result_fingerprint'] == fingerprints[-1]
    for index in range(2):
        store.record_listener_event('alice', 'mapping-a', immediate=True)
        item = claim(store)
        failure = result(success=False, positions=[{'asset_id': f'FAILED{index}'}],
                         cash_mmf={'cash_observations': {'USD': 999}}, error='synthetic failure')
        settle(store, item, failure)
        row = store.get_futu_refresh(account='alice', request_id=item['request_id'])
        assert row['state'] == 'pending' and row['result']['success'] is False
        # Replaying a lost failure ACK neither reschedules nor increases attempts.
        settle(store, item, failure)
        assert store.get_futu_refresh(account='alice', request_id=item['request_id']) == row
        clock[0] += timedelta(minutes=1)
        item = claim(store)
        settle(store, item, result(positions=[{'quantity_changed': True, 'asset_id': 'RECOVERED'}]))
    with store._connect() as c:
        rows = c.execute("SELECT result_json FROM futu_refresh_inbox WHERE source='futu_listener' AND result_json IS NOT NULL").fetchall()
    assert all('SYNTH' not in row[0] and 'FAILED' not in row[0] and 'RECOVERED' not in row[0]
               and 'cash_observations' not in row[0] for row in rows)
    assert state(store)['latest_result']['status'] == 'verified'


def test_listener_summary_preserves_success_ack_idempotency_and_rejects_other_result(env):
    store, _ = env
    store.record_listener_event('alice', 'mapping-a', immediate=True)
    item = claim(store)
    data = result(positions=[{'quantity_changed': True, 'asset_id': 'SYNTHETIC'}])
    settle(store, item, data)
    before = state(store)
    settle(store, item, dict(reversed(list(data.items()))))
    assert state(store) == before
    with pytest.raises(ValueError, match='different result'):
        settle(store, item, result(positions=[{'quantity_changed': True, 'asset_id': 'DIFFERENT'}]))
    assert state(store) == before


def test_compaction_preserves_existing_receipts_non_listener_results_and_pending_schedule(env, tmp_path):
    from src.app._json import canonical_json
    store, clock = env
    for source in ('om_durable', 'manual_cli'):
        store.accept_futu_refresh(account='alice', request_id=source, source=source)
        item = store.claim_futu_refresh()
        settle(store, item, {'success': True, 'positions': [{'asset_id': source}]})
    data = result(positions=[{'quantity_changed': True, 'asset_id': 'OLD-LISTENER'}])
    from src.app.futu_sync_evidence import FutuSyncEvidenceStore
    evidence = FutuSyncEvidenceStore(tmp_path / 'existing-receipts')
    evidence.save('alice', 'synthetic-receipt', data)
    evidence_files = {path: path.read_bytes() for path in evidence.root.rglob('*.json')}
    store.record_listener_event('alice', 'mapping-a', immediate=True)
    item = claim(store)
    settle(store, item, data)
    # Simulate a row from the previous local build and a retryable old result.
    with store._connect() as c:
        c.execute('UPDATE futu_refresh_inbox SET result_json=? WHERE request_id=?', (canonical_json(data), item['request_id']))
    store.record_listener_event('alice', 'mapping-a', immediate=True)
    pending = claim(store)
    failed = result(success=False, positions=[{'asset_id': 'OLD-FAILED'}])
    settle(store, pending, failed)
    with store._connect() as c:
        c.execute('UPDATE futu_refresh_inbox SET result_json=? WHERE request_id=?', (canonical_json(failed), pending['request_id']))
        # A separate running task settles without superseding that pending retry.
        c.execute("INSERT INTO futu_refresh_inbox(account,request_id,state,next_attempt_at,created_at,updated_at,source,listener_json,attempt_count) VALUES('alice','other','running',?,?,?,'futu_listener',?,1)",
                  (clock[0].isoformat(), clock[0].isoformat(), clock[0].isoformat(), canonical_json({'mapping': 'mapping-a', 'review': False})))
    before_pending = store.get_futu_refresh(account='alice', request_id=pending['request_id'])
    settle(store, {'account': 'alice', 'request_id': 'other'}, data)
    after_pending = store.get_futu_refresh(account='alice', request_id=pending['request_id'])
    assert {k: v for k, v in before_pending.items() if k != 'result'} == {k: v for k, v in after_pending.items() if k != 'result'}
    assert after_pending['result']['success'] is False
    for source in ('om_durable', 'manual_cli'):
        row = store.get_futu_refresh(account='alice', request_id=source)
        assert row['result'] == {'success': True, 'positions': [{'asset_id': source}]}
        settle(store, {'account': 'alice', 'request_id': source}, row['result'])
        assert store.get_futu_refresh(account='alice', request_id=source) == row
    assert all(path.read_bytes() == content for path, content in evidence_files.items())
    with store._connect() as c:
        assert not c.execute("SELECT 1 FROM futu_refresh_inbox WHERE source='futu_listener' AND (result_json LIKE '%OLD-LISTENER%' OR result_json LIKE '%OLD-FAILED%')").fetchone()
        assert c.execute('SELECT count(*) FROM operation_receipt_outbox').fetchone()[0] == 0


@pytest.mark.parametrize('untrusted_success', [False, True])
def test_listener_failure_retries_keep_digest_and_backoff_across_ack_replay_and_restart(env, untrusted_success):
    store, clock = env
    store.record_listener_event('alice', 'mapping-a', immediate=True)
    previous_fingerprint = None
    for attempt, minutes in enumerate((1, 5), start=1):
        item = claim(store)
        failure = result(success=untrusted_success, receipt_persisted=False,
                         positions=[{'asset_id': f'FAILED-ATTEMPT-{attempt}'}])
        settle(store, item, failure)
        before = store.get_futu_refresh(account='alice', request_id=item['request_id'])
        assert before['attempt_count'] == attempt and before['state'] == 'pending'
        assert before['next_attempt_at'] == (clock[0] + timedelta(minutes=minutes)).isoformat()
        assert before['result']['success'] is False
        assert previous_fingerprint != before['result']['result_fingerprint']
        previous_fingerprint = before['result']['result_fingerprint']
        restarted = OperationStateStore(store.db_path, now_factory=lambda: clock[0])
        settle(restarted, item, failure)
        assert restarted.get_futu_refresh(account='alice', request_id=item['request_id']) == before
        assert claim(restarted) is None
        clock[0] += timedelta(minutes=minutes)
    item = claim(store)
    success = result(positions=[{'quantity_changed': True, 'asset_id': 'RECOVERED'}])
    settle(store, item, success)
    settle(store, item, success)
    assert store.get_futu_refresh(account='alice', request_id=item['request_id'])['state'] == 'completed'
    assert claim(store) is None


def test_listener_skipped_reasons_remain_minimal_during_other_settlement(env):
    store, _ = env
    store.record_listener_event('alice', 'old-mapping', 'old', immediate=True)
    assert claim(store) is None
    with store._connect() as c:
        skipped = dict(c.execute('SELECT * FROM futu_refresh_inbox').fetchone())
    store.record_listener_event('alice', 'mapping-a', immediate=True)
    settle(store, claim(store), result(positions=[{'quantity_changed': True}]))
    assert store.get_futu_refresh(account='alice', request_id=skipped['request_id'])['result'] == {
        'success': False, 'status': 'skipped', 'reason': 'listener_mapping_inactive'}


def test_listener_compaction_leaves_same_account_non_listener_pending_failures_untouched(env):
    store, _ = env
    store.record_listener_event('alice', 'mapping-a', immediate=True)
    listener_item = claim(store)
    before = {}
    for source in ('om_durable', 'manual_cli'):
        store.accept_futu_refresh(account='alice', request_id=source, source=source)
        item = store.claim_futu_refresh()
        payload = {'success': False, 'positions': [{'asset_id': source}],
                   'cash_mmf': {'cash_observations': {'USD': 123}}, 'error': 'synthetic'}
        settle(store, item, payload)
        before[source] = store.get_futu_refresh(account='alice', request_id=source)
        # Item 24 / S1: manual_cli failures settle to terminal completed (result.success=False);
        # om_durable failures remain pending for retry backoff. Listener compaction leaves both untouched.
        expected_state = 'completed' if source == 'manual_cli' else 'pending'
        assert before[source]['state'] == expected_state
        assert before[source]['result'] == payload
    settle(store, listener_item, result(positions=[{'quantity_changed': True}]))
    for source in before:
        assert store.get_futu_refresh(account='alice', request_id=source) == before[source]


def test_real_sdk_get_acc_list_dataframe_contract_with_multi_real_accounts(sdk, monkeypatch):
    pytest.importorskip('futu')
    import pandas as pd
    from futu.common.pb import Trd_GetAccList_pb2
    from futu.trade.trade_query import GetAccountList

    def build_df(entries):
        rsp = Trd_GetAccList_pb2.Response()
        rsp.retType = 0
        for acc_id, env, status in entries:
            item = rsp.s2c.accList.add()
            item.accID = acc_id
            item.trdEnv = env
            if status is not None:
                item.accStatus = status
            item.trdMarketAuthList.append(1)
        ret, _, rows = GetAccountList.unpack_rsp(rsp)
        assert ret == 0
        return pd.DataFrame(rows)

    large_id = 281756455988247915
    profile = PROFILE | {'acc_id': large_id}
    df = build_df([
        (large_id, 1, 0),          # REAL ACTIVE (configured)
        (large_id + 1, 1, 0),      # REAL ACTIVE (other)
        (large_id + 2, 1, 1),      # REAL DISABLED (historical)
        (999999999, 0, 0),         # SIMULATE ACTIVE
    ])
    monkeypatch.setattr(FakeContext, 'get_acc_list', lambda _: (0, df))
    monkeypatch.setattr(FakeContext, '_query_sync', lambda self, *a, **kw: (
        (0, '', None) if kw == {'acc_id_list': [large_id], 'conn_id': 99} else (-1, 'wrong-sub', None)))
    session = DealSession(profile, Mock(), sdk=sdk)
    assert session.live
    session.close()

    disabled_df = build_df([(large_id, 1, 1), (large_id + 1, 1, 0)])
    monkeypatch.setattr(FakeContext, 'get_acc_list', lambda _: (0, disabled_df))
    with pytest.raises(RuntimeError, match='^account_identity_mismatch$'):
        DealSession(profile, Mock(), sdk=sdk)

    missing_status_df = build_df([(large_id, 1, None), (large_id + 1, 1, 0)])
    monkeypatch.setattr(FakeContext, 'get_acc_list', lambda _: (0, missing_status_df))
    with pytest.raises(RuntimeError, match='^account_identity_mismatch$'):
        DealSession(profile, Mock(), sdk=sdk)


@pytest.mark.parametrize('exc,expected_code', [
    (RuntimeError('connection_failed'), 'connection_failed'),
    (RuntimeError('handler_registration_failed'), 'handler_registration_failed'),
    (RuntimeError('trade_login_unavailable'), 'trade_login_unavailable'),
    (RuntimeError('account_verification_failed'), 'account_verification_failed'),
    (RuntimeError('account_identity_mismatch'), 'account_identity_mismatch'),
    (RuntimeError('subscription_failed'), 'subscription_failed'),
    (RuntimeError('secret-token host=10.0.0.9:11111 acc_id=281756455988247915 row={"card_num":"999"}'), 'session_error'),
    (OSError('raw-os-error 127.0.0.1:12345 secret-key'), 'session_error'),
    (type('CustomRuntime', (RuntimeError,), {})('connection_failed'), 'session_error'),
])
def test_session_logs_only_whitelisted_stage_codes_without_leaks(env, caplog, exc, expected_code):
    store, _ = env
    listener = FutuDealListener(store, 'observe', {'alice': MAPPINGS['alice']},
                                session_factory=lambda *_: (_ for _ in ()).throw(exc))

    def stop_immediately(_seconds):
        listener.stop.set()
        return True

    listener.stop.wait = stop_immediately
    with caplog.at_level('WARNING', logger='src.app.futu_deal_listener'):
        listener._session('alice', MAPPINGS['alice'])
    records = [r for r in caplog.records if r.name == 'src.app.futu_deal_listener']
    assert len(records) == 1
    assert records[0].exc_info is None
    assert records[0].getMessage() == f'mino_deal_listener_session_failed account=alice reason={expected_code}'
    for secret in ('secret-token', 'secret-key', '10.0.0.9', '11111', '127.0.0.1', '12345', '281756455988247915', 'card_num', 'raw-os-error'):
        assert secret not in caplog.text
    assert listener.observed_disconnects['alice'] == 1


def test_session_close_exception_is_redacted_and_does_not_leak_or_crash(env, caplog):
    store, _ = env

    class BadCloseSession:
        def __init__(self, profile, emit):
            pass

        def check(self):
            raise RuntimeError('account_identity_mismatch')

        def close(self):
            raise OSError('close-failed secret=top host=10.1.2.3:11111 acc_id=987654321')

    listener = FutuDealListener(store, 'observe', {'alice': MAPPINGS['alice']}, session_factory=BadCloseSession)
    waits = []

    def scripted_wait(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            return False  # enter check()
        listener.stop.set()
        return True

    listener.stop.wait = scripted_wait
    with caplog.at_level('WARNING', logger='src.app.futu_deal_listener'):
        listener._session('alice', MAPPINGS['alice'])
    messages = [r.getMessage() for r in caplog.records if r.name == 'src.app.futu_deal_listener']
    assert messages == [
        'mino_deal_listener_session_failed account=alice reason=account_identity_mismatch',
        'mino_deal_listener_session_failed account=alice reason=session_error',
    ]
    assert all(r.exc_info is None for r in caplog.records if r.name == 'src.app.futu_deal_listener')
    for secret in ('close-failed', 'secret=top', '10.1.2.3', '11111', '987654321'):
        assert secret not in caplog.text
    assert listener.observed_disconnects['alice'] == 1
