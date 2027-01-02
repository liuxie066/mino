"""Read-only business contract, Decimal, isolation and fault regressions."""
from dataclasses import replace
from decimal import Decimal, localcontext
import hashlib
import json
import sqlite3
import subprocess
import sys

from fastapi.testclient import TestClient
import pytest
from src.web.app import create_app
from src.web.auth import AuthStore
from src.web.repository import WebRepository, readonly
from src.web.config import load_web_settings
from tests.test_web_security import _make_settings, PeerOverrideASGI, _post_json
from tests.web_data_support import seed_portfolio


@pytest.fixture
def business(tmp_path):
    settings = _make_settings(tmp_path)
    seed_portfolio(settings)
    auth = AuthStore.initialize(settings.auth_db_path, 'test-password', username='user')
    client = TestClient(PeerOverrideASGI(create_app(settings, auth)),base_url='http://127.0.0.1:8767')
    assert _post_json(client,'/login',{'username':'user','password':'test-password'}).status_code == 200
    return settings,client


def get(client,resource,account='acct_primary'):
    return client.get('/api/accounts/'+account+'/'+resource)


def test_seven_apis_session_whitelist_readonly_and_sync(business, monkeypatch):
    settings,c=business
    before = [(p,hashlib.sha256(p.read_bytes()).hexdigest(),p.stat().st_mtime_ns) for p in (settings.sqlite_db_path,settings.operation_state_db_path)]
    import socket
    monkeypatch.setattr(socket.socket, 'connect', lambda *args: (_ for _ in ()).throw(AssertionError('outbound connection')))
    accounts=c.get('/api/accounts').json()
    assert [r['account_id'] for r in accounts['accounts']]==list(settings.visible_accounts)
    assert accounts['accounts'][0]['online_sync_at_bj']=='2026-12-18 08:10 BJ'
    for action in ('overview','nav-history','snapshots','holdings','cash-flows','quality'):
        response=get(c,action)
        assert response.status_code==200,response.text
        assert 'acct_hidden' not in response.text and 'acct_secondary' not in response.text
        hidden=get(c,action,'acct_hidden')
        assert hidden.status_code==404 and hidden.json()['error_code']=='ACCOUNT_NOT_FOUND'
    overview=get(c,'overview').json()
    assert overview['composite_nav_supported'] is False
    assert overview['holdings_changed_after_snapshot'] is True
    assert overview['sync_status']['futu_refresh']['status']=='error'
    assert 'token' not in json.dumps(overview) and '/private' not in json.dumps(overview)
    assert overview['snapshot_context']['online_sync_at_utc']=='2026-12-18T00:10:00Z'
    for p,sha,mtime in before:
        assert hashlib.sha256(p.read_bytes()).hexdigest()==sha and p.stat().st_mtime_ns==mtime
    c.cookies.clear()
    assert get(c,'overview').status_code==401


def test_decimal_identity_sentinel_and_fallback(business):
    settings,c=business
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
        db.execute("UPDATE nav_history SET details_json='{}',total_value='1000.123456789012345678901234567890123456789',stock_value='900.123456789012345678901234567890123456789' WHERE account='acct_primary'")
    data=get(c,'overview').json();groups={r['category']:r for r in data['allocation_breakdown']['by_category']}
    assert groups['equity']['market_value_cny']=='700.123456789012345678901234567890123456789'
    with localcontext() as context:
        context.prec=80
        assert sum(Decimal(r['market_value_cny']) for r in groups.values())==Decimal(data['latest_nav']['total_value'])
    lone=get(c,'overview','acct_secondary').json()
    assert lone['latest_nav']['cagr_pct'] is None and lone['latest_nav']['cumulative_nav_change'] is None
    assert lone['metric_null_reasons']['cagr_pct']['code']=='MISSING_INCEPTION_ANCHOR'
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("UPDATE nav_history SET details_json=NULL WHERE account='acct_primary'")
    data=get(c,'overview').json()
    assert data['allocation_breakdown']['unsplit_non_cash'] is True
    assert data['latest_nav']['option_net_value'] is None
    assert data['latest_nav']['cumulative_appreciation'] is None


def test_gaps_ranges_and_validation(business):
    _,c=business
    data=get(c,'nav-history?range=1m').json();points={r['date']:r for r in data['series']}
    assert points['2026-12-14']['gap_type']=='weekend_bridge'
    assert points['2026-12-18']['gap_dates']==['2026-12-17']
    assert points['2026-12-11']['gap_type']=='weekday_gap'
    assert get(c,'nav-history?include_full_table=false').json()['table_rows'] is None
    assert get(c,'nav-history','acct_secondary').json()['series'][0]['period_return_pct'] is None
    assert get(c,'nav-history?range=invalid').status_code==400
    assert get(c,'holdings?as_of=2026-02-30').status_code==400
    assert get(c,'cash-flows?year=xx').status_code==400
    assert get(c,'holdings?as_of=2020-01-01').json()['error_code']=='SNAPSHOT_NOT_FOUND'


def test_holdings_unpriced_propagation_merge_and_empty(business):
    settings,c=business
    data=get(c,'holdings').json()
    pending=next(r for r in data['detail_rows'] if r['asset_id']=='CNY-FUTU-PENDING')
    assert pending['normalized_category']=='pending_asset'
    assert next(r for r in data['merged_rows'] if r['asset_id']=='CASH+MMF')['market_value_cny']=='100'
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM holdings_snapshot WHERE account='acct_secondary'")
    assert get(c,'holdings','acct_secondary').json()['as_of'] is None
    # Legacy/fault schema permits missing values, unlike the modern write schema.
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute('ALTER TABLE holdings_snapshot RENAME TO old_snapshots')
        db.execute('CREATE TABLE holdings_snapshot AS SELECT * FROM old_snapshots')
        db.execute("UPDATE holdings_snapshot SET market_value_cny=NULL WHERE asset_id='STOCK_A'")
        db.execute("DELETE FROM nav_history WHERE date='2026-12-18'")
    data=get(c,'holdings').json()
    assert data['unpriced_count']==1
    assert all(r['weight'] is None for r in data['detail_rows'])
    assert next(r for r in data['merged_rows'] if r['asset_id']=='STOCK_A')['market_value_cny'] is None


@pytest.mark.parametrize('state,attempt,error,expected',[('pending',0,None,'syncing'),('running',1,None,'syncing'),('completed',3,'secret','ok'),('pending',1,None,'error'),('running',0,'secret','error')])
def test_refresh_states_and_redaction(business,state,attempt,error,expected):
    settings,c=business
    with sqlite3.connect(settings.operation_state_db_path) as db:
        db.execute('UPDATE futu_refresh_inbox SET state=?,attempt_count=?,last_error=?',(state,attempt,error))
    data=get(c,'holdings').json()['sync_status']['futu_refresh']
    assert data['status']==expected
    assert 'secret' not in json.dumps(data)
    if data['latest_error']:
        assert set(data['latest_error'])=={'state','attempt_count','updated_at_utc','updated_at_bj','next_attempt_at_utc','reason_summary'}


def test_optional_sources_faults_and_quality_isolation(business):
    settings,c=business
    settings.operation_state_db_path.unlink()
    assert get(c,'overview').json()['sync_status']['futu_refresh']['available'] is False
    settings.operation_state_db_path.write_bytes(b'not sqlite')
    assert get(c,'holdings').status_code==200
    quality=get(c,'quality').json()
    assert quality['degraded_from_legacy_policy'] is True
    assert quality['datasets'][0]['status']=='unavailable'
    assert quality['summary']['dataset_counts']['unavailable']==1
    path=settings.data_dir/'quality'/'status.v1.json'
    path.write_text('{}')
    assert get(c,'quality').json()['reason_codes']==['QUALITY_ARTIFACT_INVALID']
    path.write_text('{')
    assert get(c,'overview').status_code==200
    path.unlink()
    assert get(c,'quality').json()['reason_codes']==['QUALITY_ARTIFACT_MISSING']
    settings.sqlite_db_path.write_bytes(b'invalid')
    response=get(c,'overview')
    assert response.status_code==503 and str(settings.sqlite_db_path) not in response.text


def test_cash_effect_versions_filter_and_pending(business):
    settings,c=business
    with sqlite3.connect(settings.effects_db_path) as db:
        db.execute('CREATE TABLE cash_flow_effects(record_id TEXT,effect_id TEXT,account TEXT,effect_kind TEXT,state TEXT,mode TEXT,version INTEGER)')
        db.executemany('INSERT INTO cash_flow_effects VALUES (?,?,?,?,?,?,?)',[
            ('acct_primary1','old','acct_primary','cash_flow','pending','record_only',1),
            ('acct_primary1','new','acct_primary','cash_flow','applied','record_only',2),
            ('acct_primary1','unrelated','acct_primary','other','failed','other',3)])
    data=get(c,'cash-flows?year=2026').json()
    assert data['available_years']==[2026,2025]
    assert data['summary']['net_cny']=='100' and data['summary_scope']=='filtered'
    assert data['items'][0]['latest_effect']['effect_id']=='new'
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("UPDATE cash_flow SET cny_amount=NULL WHERE record_id='acct_primary1'")
    data=get(c,'cash-flows?flow_type=PENDING').json()
    assert len(data['items'])==1 and data['summary']['net_cny']=='0'


def test_readonly_connection_and_config_override(business,tmp_path):
    settings,_=business
    with readonly(settings.sqlite_db_path) as c:
        assert c.execute('PRAGMA query_only').fetchone()[0]==1
        assert c.execute('PRAGMA busy_timeout').fetchone()[0]==5000
        with pytest.raises(sqlite3.OperationalError):
            c.execute('DELETE FROM accounts')
    configured=load_web_settings(environ={'PM_OPERATION_STATE_DB_PATH':'custom.sqlite3'},repo_root=tmp_path)
    assert configured.operation_state_db_path==tmp_path/'custom.sqlite3'
    assert replace(settings, operation_state_db_path=tmp_path/'absent').operation_state_db_path==tmp_path/'absent'


def test_legacy_quality_read_does_not_import_heavy_modules(business):
    settings,_=business
    code='''
import sys
from pathlib import Path
from src.domain.quality_artifact import read_quality_artifact
import src.web.repository
from dataclasses import replace
from src.web.config import load_web_settings
from src.web.app import create_app
from src.web.auth import AuthStore
from fastapi.testclient import TestClient
root=Path(sys.argv[1]).parents[1]
settings=replace(load_web_settings(environ={'PM_DATA_DIR':str(root),'PM_WEB_STATE_DIR':str(root.parent/'isolated-state')},repo_root=root),visible_accounts=('acct_primary',),default_account='acct_primary')
auth=AuthStore.initialize(settings.auth_db_path,'isolated-password')
class Peer:
    async def __call__(self,scope,receive,send):
        scope=dict(scope)
        if scope['type']=='http':
            scope['client']=('127.0.0.1',50000)
            scope['server']=('127.0.0.1',8767)
        await app(scope,receive,send)
app=create_app(settings,auth)
client=TestClient(Peer(),base_url='http://127.0.0.1:8767')
assert client.post('/login',json={'username':'user','password':'isolated-password'},headers={'Origin':'http://127.0.0.1:8767'}).status_code==200
assert client.get('/api/accounts').status_code==200
for action in ('overview','nav-history','snapshots','holdings','cash-flows','quality'):
    result=client.get('/api/accounts/acct_primary/'+action)
    assert result.status_code==200,result.text
assert read_quality_artifact(Path(sys.argv[1]))['datasets'][0]['status']=='unavailable'
for prefix in ('src.app','src.config','src.feishu','src.pricing','src.service.application','requests','jsonschema','futu','lark_oapi'):
    assert not any(m==prefix or m.startswith(prefix+'.') for m in sys.modules), prefix
'''
    subprocess.run([sys.executable,'-c',code,str(settings.data_dir/'quality'/'status.v1.json')],check=True)


def test_concurrent_wal_writer_and_consistent_backup(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from src.storage.sqlite import init_sqlite_storage, SqliteStorage, backup_consistent_recovery
    from src.process_lock import host_quiesce_shared
    data=tmp_path/'runtime'
    assert init_sqlite_storage(cutover_date='2026-01-01',data_dir=data,confirm=True)['success']
    storage=SqliteStorage(db_path=data/'portfolio.sqlite3',data_dir=data)
    storage.accounts.create_account(account_id='acct_primary',display_name='Account A')
    settings=replace(_make_settings(tmp_path),data_dir=data,sqlite_db_path=data/'portfolio.sqlite3',
                     effects_db_path=data/'cash_flow_effects.sqlite3',operation_state_db_path=data/'mino_operation_state.sqlite3')
    repo=WebRepository(settings)
    stop=Event()
    def writer():
        while not stop.is_set():
            with host_quiesce_shared(data_dir=data):
                with sqlite3.connect(settings.sqlite_db_path) as c:
                    c.execute("UPDATE accounts SET display_name='Account A' WHERE account_id='acct_primary'")
    with ThreadPoolExecutor(max_workers=2) as pool:
        future=pool.submit(writer)
        backup=pool.submit(backup_consistent_recovery,out_dir=tmp_path/'backup',data_dir=data)
        try:
            for _ in range(15):
                assert repo.read('overview','acct_primary')['latest_nav'] is None
            assert backup.result(timeout=10)['success']
        finally:
            stop.set()
        future.result(timeout=10)


def test_quality_recomputed_after_scope_filter_and_missing_queue_table(business):
    settings,c=business
    path=settings.data_dir/'quality'/'status.v1.json'
    payload={'producer':{'policy_version':'quality-policy-v2-exact-cost'}, 'datasets':[
        {'dataset_id':'pm.nav','scope':{'account':'acct_primary'},'status':'trusted','as_of_utc':'2026-12-18T00:00:00Z'},
        {'dataset_id':'pm.nav','scope':{'account':'acct_hidden'},'status':'untrusted','blocked_consumers':['private_consumer']}],
        'runtime':{'checks':[{'scope':{'account':'acct_primary'},'status':'pass'},{'scope':{'account':'acct_hidden'},'status':'fail'}]},
        'incidents':[], 'summary':{'message':'private global summary'}}
    path.write_text(json.dumps(payload))
    data=get(c,'quality').json()
    assert data['overall_status']=='trusted' and data['runtime_status']=='healthy'
    assert data['summary']['dataset_counts']=={'trusted':1,'partial':0,'untrusted':0,'unavailable':0}
    assert data['summary']['blocking_consumers']==[] and 'private' not in json.dumps(data)
    assert get(c,'quality','acct_secondary').json()['reason_codes']==['ACCOUNT_NOT_IN_QUALITY_ARTIFACT']
    with sqlite3.connect(settings.operation_state_db_path) as db:
        db.execute('DROP TABLE futu_refresh_inbox')
    assert get(c,'holdings').json()['sync_status']['futu_refresh']['status']=='unavailable'


def test_real_refresh_producer_lifecycle(business):
    from datetime import datetime, timedelta
    from src.app.operation_state import OperationStateStore
    settings,c=business
    settings.operation_state_db_path.unlink()
    clock=[datetime(2026,12,18,8,15,2,123456)]
    store=OperationStateStore(settings.operation_state_db_path,now_factory=lambda:clock[0],data_dir=settings.data_dir)
    store.accept_futu_refresh(account='acct_primary',request_id='refresh_a')
    status=lambda: get(c,'overview').json()['sync_status']['futu_refresh']
    assert status()['status']=='syncing'
    store.claim_futu_refresh()
    assert store.get_futu_refresh(account='acct_primary',request_id='refresh_a')['attempt_count']==1
    assert status()['status']=='syncing' and status()['has_error'] is False
    store.settle_futu_refresh(account='acct_primary',request_id='refresh_a',result={'success':False,'error':'Traceback token=secret /private/key'})
    failure=status()
    assert failure['status']=='error'
    assert failure['latest_error']['updated_at_utc']=='2026-12-18T00:15:02.123456Z'
    assert failure['latest_error']['updated_at_bj']=='2026-12-18 08:15 BJ'
    assert failure['latest_error']['next_attempt_at_utc']=='2026-12-18T00:16:02.123456Z'
    assert 'secret' not in json.dumps(failure) and '/private' not in json.dumps(failure)
    clock[0]+=timedelta(minutes=1)
    store.claim_futu_refresh()
    assert store.get_futu_refresh(account='acct_primary',request_id='refresh_a')['attempt_count']==2
    assert status()['status']=='error'
    store.settle_futu_refresh(account='acct_primary',request_id='refresh_a',result={'success':True})
    assert status()['status']=='ok'
    store.accept_futu_refresh(account='acct_primary',request_id='refresh_b')
    store.claim_futu_refresh();store.recover_futu_refreshes()
    assert status()['status']=='error'  # interrupted first run, pending retry without last_error


@pytest.mark.parametrize('attempts,expected',[(None,'syncing'),('bad','unavailable'),('1.5','unavailable'),(1,'syncing'),(2,'error')])
def test_refresh_malformed_attempts_are_safe(business,attempts,expected):
    settings,c=business
    with sqlite3.connect(settings.operation_state_db_path) as db:
        db.execute("UPDATE futu_refresh_inbox SET state='running',attempt_count=?,last_error=NULL",(attempts,))
    for resource in ('overview','holdings'):
        response=get(c,resource)
        assert response.status_code==200
        assert response.json()['sync_status']['futu_refresh']['status']==expected
    assert c.get('/api/accounts').status_code==200


def test_refresh_explicit_failed_result_and_bj_error_order(business):
    settings,c=business
    with sqlite3.connect(settings.operation_state_db_path) as db:
        db.execute("UPDATE futu_refresh_inbox SET state='running',attempt_count=1,last_error=NULL,result_json=?,updated_at='2026-12-18T08:31:00'",(json.dumps({'success':False}),))
        db.execute("INSERT INTO futu_refresh_inbox VALUES ('acct_primary','pending',3,'secret',NULL,'2026-12-18T01:00:00Z','2026-12-18T09:05:00')")
    status=get(c,'overview').json()['sync_status']['futu_refresh']
    assert status['status']=='error' and status['latest_error']['attempt_count']==3
    assert status['latest_error']['updated_at_utc']=='2026-12-18T01:00:00Z'
    assert status['latest_error']['updated_at_bj']=='2026-12-18 09:00 BJ'
    assert status['latest_error']['next_attempt_at_utc']=='2026-12-18T01:05:00Z'
    with sqlite3.connect(settings.operation_state_db_path) as db:
        db.execute('DELETE FROM futu_refresh_inbox WHERE attempt_count=3')
    assert get(c,'overview').json()['sync_status']['futu_refresh']['status']=='error'


def test_real_naive_bj_reference_fallbacks_and_microseconds(business):
    settings,c=business
    def nav_times(finality,source='2026-12-18 08:16:00'):
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("UPDATE nav_history SET details_json=?,source_updated_at=?,updated_at_utc='2026-12-18T00:17:00Z' WHERE date='2026-12-18'",(json.dumps({'finality':{'valuation_as_of':finality}}),source))
    nav_times('2026-12-18T08:15:02.123456')
    for holding_time,detected in [('2026-12-18T00:15:02.123457Z',True),('2026-12-18T00:15:02.123455Z',False)]:
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute('UPDATE holdings SET updated_at_utc=?',(holding_time,))
        overview=get(c,'overview').json()
        assert overview['snapshot_context']['valuation_as_of_utc']=='2026-12-18T00:15:02.123456Z'
        assert overview['snapshot_context']['valuation_as_of_bj']=='2026-12-18 08:15 BJ'
        assert overview['holdings_changed_after_snapshot'] is detected
        assert get(c,'holdings').json()['holdings_changed_after_snapshot'] is detected
    nav_times('broken')
    overview=get(c,'overview').json()
    assert overview['snapshot_context']['valuation_as_of_utc']=='2026-12-18T00:16:00Z'
    assert overview['post_snapshot_holdings_update']['snapshot_reference_at_utc']=='2026-12-18T00:17:00Z'
    nav_times('broken','also broken')
    assert get(c,'overview').json()['snapshot_context']['valuation_as_of_utc']=='2026-12-18T00:17:00Z'
    from src.web.schemas import utc, BEIJING
    assert utc('2026-12-18T08:15:00') is None
    assert utc('2026-12-18T08:15:00',naive_tz=BEIJING).isoformat()=='2026-12-18T00:15:00+00:00'


def test_summary_flat_contract_invalid_nav_and_pending_quantity(business):
    settings,c=business
    overview=get(c,'overview').json()
    quality=overview['quality_summary']
    for key in ('dataset_counts','blocking_consumers','incident_count'):
        assert quality[key]==quality['summary'][key]
    pending=next(r for r in get(c,'holdings').json()['merged_rows'] if r['asset_id']=='CNY-FUTU-PENDING')
    assert pending['quantity_applicable'] is False and pending['quantity'] is None
    (settings.data_dir/'quality'/'status.v1.json').unlink()
    quality=get(c,'overview').json()['quality_summary']
    assert quality['dataset_counts']==dict(trusted=0,partial=0,untrusted=0,unavailable=0)
    assert quality['blocking_consumers']==[] and quality['incident_count']==0
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("UPDATE nav_history SET nav='invalid' WHERE date='2026-12-18'")
    overview=get(c,'overview').json()
    assert overview['latest_nav']['nav'] is None and overview['latest_nav']['cagr_pct'] is None


def test_overview_top_holdings_ranking_unpriced_and_fallback(business):
    settings, c = business
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary' AND as_of='2026-12-18'")
        # Seed 12 priced holdings (including a tie at 100.00) plus 1 unpriced holding.
        db.execute('ALTER TABLE holdings_snapshot RENAME TO hs_orig')
        db.execute('CREATE TABLE holdings_snapshot AS SELECT * FROM hs_orig')
        rows = [
            ('H_B', 'Tie B', 'broker_a', '100.00'),
            ('H_A', 'Tie A', 'broker_a', '100.00'),
            ('H_TOP', 'Top One', 'broker_a', '250.00'),
            ('H_TOP', 'Top One', 'broker_b', '150.00'),  # merged = 400.00 across 2 brokers
            ('H_04', 'Asset 04', 'broker_a', '90.00'),
            ('H_05', 'Asset 05', 'broker_a', '80.00'),
            ('H_06', 'Asset 06', 'broker_a', '70.00'),
            ('H_07', 'Asset 07', 'broker_a', '60.00'),
            ('H_08', 'Asset 08', 'broker_a', '50.00'),
            ('H_09', 'Asset 09', 'broker_a', '40.00'),
            ('H_10', 'Asset 10', 'broker_a', '30.00'),
            ('H_11', 'Asset 11', 'broker_a', '20.00'),
            ('H_12', 'Asset 12', 'broker_a', '10.00'),
            ('H_UNPRICED', 'Unpriced Asset', 'broker_b', None),
        ]
        for idx, (aid, name, broker, mv) in enumerate(rows):
            db.execute(
                "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f'top-{idx}', '2026-12-18', 'acct_primary', aid, name, broker, '1', 'CNY', mv, mv, mv, f'top-{idx}', '2026-12-18T00:15:00Z'),
            )
    overview = get(c, 'overview').json()
    alloc = overview['allocation_breakdown']
    assert alloc['source'] == 'holdings_snapshot'
    assert isinstance(alloc['by_broker'], list) and len(alloc['by_broker']) == 2
    top = alloc['top_holdings']
    assert len(top) == 10
    assert [r['asset_id'] for r in top] == ['H_TOP', 'H_A', 'H_B', 'H_04', 'H_05', 'H_06', 'H_07', 'H_08', 'H_09', 'H_10']
    assert top[0]['market_value_cny'] == '400.00'
    assert top[0]['weight'] == '0.400000'
    assert all(r['asset_id'] != 'H_UNPRICED' for r in top)
    # Without same-day holdings_snapshot, source falls back to nav_history and top_holdings is [].
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary' AND as_of='2026-12-18'")
    fallback = get(c, 'overview').json()['allocation_breakdown']
    assert fallback['source'] == 'nav_history'
    assert fallback['top_holdings'] == []
    assert fallback['by_broker'] == []


def test_effect_outcome_matrix_and_redaction():
    from src.domain.cash_flow_effect_inputs import effect_outcome

    # 1. applied + actual balance change (single & from non-existent before)
    assert effect_outcome({
        'state': 'applied',
        'target_source': 'estimated_current_plus_event',
        'before': {'exists': False, 'quantity': '0.00'},
        'targets': [{'quantity': '100.00'}],
    }) == {'outcome_kind': 'balance_adjusted', 'outcome_detail': 'applied_delta', 'balance_adjusted': True}

    # 2. applied + already_reflected via target_source or confirmation
    assert effect_outcome({
        'state': 'applied',
        'target_source': 'manual_current_includes_event',
        'before': [{'quantity': '100.00'}],
        'targets': [{'quantity': '200.00'}],
    }) == {'outcome_kind': 'record_only', 'outcome_detail': 'already_reflected', 'balance_adjusted': False}
    assert effect_outcome({
        'state': 'applied',
        'confirmation_json': json.dumps({'external_action': 'already_reflected'}),
        'before_json': json.dumps([{'quantity': '100.00'}]),
        'targets_json': json.dumps([{'quantity': '100.00'}]),
    }) == {'outcome_kind': 'record_only', 'outcome_detail': 'already_reflected', 'balance_adjusted': False}

    # 3. applied + zero delta (e.g., remark-only edit)
    assert effect_outcome({
        'state': 'applied',
        'target_source': 'estimated_current_plus_event',
        'before_json': json.dumps([{'quantity': '100.00'}]),
        'targets_json': json.dumps([{'quantity': '100.0000'}]),
    }) == {'outcome_kind': 'record_only', 'outcome_detail': 'no_balance_change', 'balance_adjusted': False}

    # 4. record_only (futu vs historical)
    assert effect_outcome({
        'state': 'record_only',
        'target_source': 'futu_posting_record_only',
    }) == {'outcome_kind': 'record_only', 'outcome_detail': 'futu_record_only', 'balance_adjusted': False}
    assert effect_outcome({
        'state': 'record_only',
        'target_source': None,
    }) == {'outcome_kind': 'record_only', 'outcome_detail': 'record_only', 'balance_adjusted': False}

    # 5. applying / pending / previewed / stale / scheduled
    assert effect_outcome({'state': 'applying'}) == {'outcome_kind': 'applying', 'outcome_detail': 'applying', 'balance_adjusted': False}
    for st in ('scheduled', 'pending', 'previewed', 'stale'):
        assert effect_outcome({'state': st}) == {'outcome_kind': 'pending', 'outcome_detail': st, 'balance_adjusted': False}

    # 6. blocked (with & without last_error) and compensation_pending (zero last_error leak)
    blocked_err = effect_outcome({'state': 'blocked', 'last_error': 'Traceback /private/secret'})
    assert blocked_err == {'outcome_kind': 'failed', 'outcome_detail': 'preview_blocked', 'balance_adjusted': False}
    assert 'secret' not in json.dumps(blocked_err)
    assert effect_outcome({'state': 'blocked', 'last_error': '   '}) == {'outcome_kind': 'pending', 'outcome_detail': 'blocked', 'balance_adjusted': False}
    comp = effect_outcome({'state': 'compensation_pending', 'last_error': 'token=secret /private'})
    assert comp == {'outcome_kind': 'failed', 'outcome_detail': 'compensation_pending', 'balance_adjusted': False}
    assert 'secret' not in json.dumps(comp)


def test_cash_flows_projection_outcomes_deleted_fallback_and_unavailable(business):
    settings, c = business
    # When effects DB is missing, effects_available is False and latest_effect is None (no fabrication)
    assert not settings.effects_db_path.exists()
    no_eff = get(c, 'cash-flows?year=2026').json()
    assert no_eff['effects_available'] is False
    assert all(item['latest_effect'] is None for item in no_eff['items'])

    with sqlite3.connect(settings.effects_db_path) as db:
        db.execute('''CREATE TABLE cash_flow_effects(
            record_id TEXT, effect_id TEXT, account TEXT, effect_kind TEXT,
            state TEXT, mode TEXT, version INTEGER, target_source TEXT,
            source_json TEXT, before_json TEXT, targets_json TEXT,
            confirmation_json TEXT, last_error TEXT, updated_at TEXT)''')
        db.executemany('INSERT INTO cash_flow_effects VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', [
            # Applied with real balance adjustment
            ('acct_primary1', 'eff-applied', 'acct_primary', 'cash_flow', 'applied', 'apply', 1, 'estimated_current_plus_event',
             json.dumps({'account': 'acct_primary', 'broker': 'broker_a', 'currency': 'CNY', 'flow_date': '2026-12-18', 'signed_amount': '100.00', 'remark': '首笔入金'}),
             json.dumps([{'quantity': '0.00'}]), json.dumps([{'quantity': '100.00'}]), json.dumps({'external_action': 'apply_delta'}), None, '2026-12-18T09:00:00'),
            # Deleted item after prior applied -> signed_amount="0.00" falls back to previous +250.00
            ('del_applied', 'eff-del-v1', 'acct_primary', 'cash_flow', 'applied', 'apply', 1, 'estimated_current_plus_event',
             json.dumps({'account': 'acct_primary', 'broker': 'broker_a', 'currency': 'CNY', 'flow_date': '2026-12-18', 'signed_amount': '250.00', 'remark': '已生效后删除'}),
             json.dumps([{'quantity': '0.00'}]), json.dumps([{'quantity': '250.00'}]), json.dumps({'external_action': 'apply_delta'}), None, '2026-12-18T09:10:00'),
            ('del_applied', 'eff-del-v2', 'acct_primary', 'cash_flow', 'pending', 'apply', 2, None,
             json.dumps({'account': 'acct_primary', 'broker': 'broker_a', 'currency': 'CNY', 'flow_date': '2026-12-18', 'signed_amount': '0.00', 'deleted': True, 'remark': '已生效后删除'}),
             None, None, '{}', None, '2026-12-18T09:15:00'),
            # Deleted item that was never applied -> falls back to last non-deleted historical version (-80.00)
            ('del_unapplied', 'eff-unapp-v1', 'acct_primary', 'cash_flow', 'superseded', 'apply', 1, None,
             json.dumps({'account': 'acct_primary', 'broker': 'broker_a', 'currency': 'USD', 'flow_date': '2026-12-18', 'signed_amount': '-80.00', 'remark': '未生效即删除'}),
             None, None, '{}', None, '2026-12-18T09:20:00'),
            ('del_unapplied', 'eff-unapp-v2', 'acct_primary', 'cash_flow', 'pending', 'record_only', 2, None,
             json.dumps({'account': 'acct_primary', 'broker': 'broker_a', 'currency': 'USD', 'flow_date': '2026-12-18', 'signed_amount': '0.00', 'deleted': True}),
             None, None, '{}', None, '2026-12-18T09:25:00'),
            # Blocked with secret last_error -> redacted to failed/preview_blocked
            ('blocked_rec', 'eff-blocked', 'acct_primary', 'cash_flow', 'blocked', 'apply', 1, None,
             json.dumps({'account': 'acct_primary', 'broker': 'broker_a', 'currency': 'CNY', 'flow_date': '2026-12-18', 'signed_amount': '50.00'}),
             None, None, '{}', 'secret /private/key', '2026-12-18T09:30:00'),
        ])
    data = get(c, 'cash-flows?year=2026').json()
    assert data['effects_available'] is True
    assert 'secret' not in json.dumps(data) and '/private' not in json.dumps(data)
    applied_item = next(r for r in data['items'] if r['record_id'] == 'acct_primary1')
    eff = applied_item['latest_effect']
    assert eff['version'] == 1
    assert eff['outcome_kind'] == 'balance_adjusted'
    assert eff['outcome_detail'] == 'applied_delta'
    assert eff['balance_adjusted'] is True
    assert eff['updated_at_bj'] == '2026-12-18 09:00 BJ'
    assert eff['flow_type'] == 'DEPOSIT' and eff['display_amount'] == '100.00' and eff['remark'] == '首笔入金'

    pending_by_id = {e['effect_id']: e for e in data['pending_effects']}
    del_app = pending_by_id['eff-del-v2']
    assert del_app['deleted'] is True and del_app['signed_amount'] == '250.00' and del_app['flow_type'] == 'DEPOSIT' and del_app['display_amount'] == '250.00'
    del_unapp = pending_by_id['eff-unapp-v2']
    assert del_unapp['deleted'] is True and del_unapp['signed_amount'] == '-80.00' and del_unapp['flow_type'] == 'WITHDRAW' and del_unapp['display_amount'] == '80.00' and del_unapp['remark'] == '未生效即删除'
    blk = pending_by_id['eff-blocked']
    assert blk['outcome_kind'] == 'failed' and blk['outcome_detail'] == 'preview_blocked' and 'last_error' not in blk


def test_v8_daily_nav_change_top10_pending_asset_and_nav_blockers(business):
    settings, c = business
    # 1. daily_nav_change across first day, consecutive, weekend bridge, verified holiday bridge, and unverified weekday gap
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM nav_history WHERE account='acct_primary'")
        nav_rows = [
            ('n1', 'acct_primary', '2026-12-10', '1000', '1000', '1.000000', '100', '900', '0', '{}'),  # Thu: first
            ('n2', 'acct_primary', '2026-12-11', '1050', '1000', '1.050000', '100', '950', '0', '{}'),  # Fri: +5%
            ('n3', 'acct_primary', '2026-12-14', '1102.5', '1000', '1.102500', '100', '1002.5', '0', '{}'),  # Mon (weekend): +5%
            ('n4', 'acct_primary', '2026-12-16', '1157.625', '1000', '1.157625', '100', '1057.625', '0', json.dumps({'calendar_verified': True})),  # Wed (verified holiday Tue): +5%
            ('n5', 'acct_primary', '2026-12-18', '1200', '1000', '1.200000', '100', '1100', '0', '{}'),  # Fri (unverified gap Thu): None
        ]
        for rid, acct, day, tv, sh, nv, cv, sv, fv, dj in nav_rows:
            db.execute(
                "INSERT INTO nav_history(record_id,account,date,total_value,shares,nav,cash_value,stock_value,fund_value,details_json,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, acct, day, tv, sh, nv, cv, sv, fv, dj, day + 'T00:15:00Z', day + 'T00:15:00Z'),
            )
    hist = get(c, 'nav-history?range=all').json()
    by_date = {r['date']: r for r in hist['series']}
    assert by_date['2026-12-10']['daily_nav_change'] is None
    assert by_date['2026-12-11']['daily_nav_change'] == '0.050000'
    assert by_date['2026-12-14']['daily_nav_change'] == '0.050000'
    assert by_date['2026-12-16']['gap_type'] == 'holiday_bridge'
    assert by_date['2026-12-16']['daily_nav_change'] == '0.050000'
    assert by_date['2026-12-18']['gap_type'] == 'weekday_gap'
    assert by_date['2026-12-18']['daily_nav_change'] is None

    # 2. Top 10 excludes cash, MMF, and pending_asset; asset distribution keeps pending_asset separate and aligns cash_weight
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
        db.execute("DELETE FROM holdings WHERE account='acct_primary'")
        snaps = [
            ('AAPL', '苹果', 'us_stock', '富途', '300.00'),
            ('AAPL', '苹果', 'us_stock', '中金财富', '300.00'),  # merged 600 / 1200 = 0.50
            ('CNY-CASH', '人民币现金', 'cash', '富途', '200.00'),
            ('USD-MMF', '美元货币基金', 'mmf', '富途', '100.00'),
            ('CNY-FUTU-PENDING', '富途在途资产', 'other', '富途', '300.00'),
        ]
        for idx, (aid, name, kind, broker, mv) in enumerate(snaps):
            db.execute(
                "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,data_source,row_version,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (f'v8-h-{idx}', 'acct_primary', broker, aid, name, kind, '10', 'CNY', 'manual', 1, '2026-12-18T00:00:00Z', '2026-12-18T00:00:00Z'),
            )
            db.execute(
                "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f'v8-s-{idx}', '2026-12-18', 'acct_primary', aid, name, broker, '10', 'CNY', mv, mv, mv, f'v8-s-{idx}', '2026-12-18T00:15:00Z'),
            )
    ov = get(c, 'overview').json()
    top = ov['allocation_breakdown']['top_holdings']
    assert [r['asset_id'] for r in top] == ['AAPL']
    assert top[0]['market_value_cny'] == '600.00'
    assert top[0]['weight'] == '0.500000'
    assert len(top[0]['brokers']) == 2
    cats = {r['category']: r for r in ov['allocation_breakdown']['by_category']}
    assert cats['cash_and_mmf']['market_value_cny'] == '300.00'
    assert cats['pending_asset']['market_value_cny'] == '300.00'
    assert ov['latest_nav']['cash_value'] == '300.00'
    assert ov['latest_nav']['cash_weight'] == cats['cash_and_mmf']['weight']
    assert ov['latest_nav']['pending_asset_weight'] == cats['pending_asset']['weight']

    # 3. nav_blockers: per-account isolation (pending FX + pending effects in acct_primary does NOT pause acct_secondary)
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("UPDATE cash_flow SET exchange_rate=NULL, cny_amount=NULL WHERE record_id='acct_primary1'")
    ov_p = get(c, 'overview', 'acct_primary').json()
    cf_p = get(c, 'cash-flows?year=2026', 'acct_primary').json()
    ov_s = get(c, 'overview', 'acct_secondary').json()
    assert ov_p['nav_blockers']['nav_paused'] is True and ov_p['nav_blockers']['pending_fx_count'] >= 1
    assert cf_p['nav_blockers']['nav_paused'] is True and cf_p['nav_blockers']['pending_fx_count'] >= 1
    assert ov_s['nav_blockers']['nav_paused'] is False and ov_s['nav_blockers']['total_blocker_count'] == 0


def test_r1_repository_fixes_futu_dup_dedup_blockers_fx_isolation_and_malformed_json(business):
    from datetime import date, timedelta
    settings, c = business
    today_iso = date.today().isoformat()
    yesterday_iso = (date.today() - timedelta(days=1)).isoformat()
    future_iso = (date.today() + timedelta(days=5)).isoformat()

    # 1. DR-22: malformed finality / gap_calendar in details_json must NOT 500
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute(
            "UPDATE nav_history SET details_json=? WHERE account='acct_primary' AND date='2026-12-18'",
            (json.dumps({'finality': True, 'gap_calendar': ['bad'], 'options': 'bad'}),),
        )
    assert get(c, 'overview').status_code == 200
    assert get(c, 'nav-history?range=all').status_code == 200

    # 2. DR-16: zero-cash snapshot aligns latest_nav.cash_weight='0.000000' & deleted non-'-MMF' MMF excluded from Top 10
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
        db.execute("DELETE FROM holdings WHERE account='acct_primary'")
        db.execute(
            "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ('s-stk', '2026-12-18', 'acct_primary', 'AAPL', '苹果', '富途', '10', 'CNY', '700', '700', '700', 's-stk', '2026-12-18T00:15:00Z'),
        )
        db.execute(
            "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ('s-mmf-del', '2026-12-18', 'acct_primary', '511990', '华宝添益货币基金', '中金财富', '1', 'CNY', '300', '300', '300', 's-mmf-del', '2026-12-18T00:15:00Z'),
        )
    ov_mmf = get(c, 'overview').json()
    assert [r['asset_id'] for r in ov_mmf['allocation_breakdown']['top_holdings']] == ['AAPL']
    cats_mmf = {r['category']: r for r in ov_mmf['allocation_breakdown']['by_category']}
    assert cats_mmf['cash_and_mmf']['market_value_cny'] == '300'
    assert ov_mmf['latest_nav']['cash_value'] == '300'
    assert ov_mmf['latest_nav']['cash_weight'] == cats_mmf['cash_and_mmf']['weight']

    # Remove the MMF so snapshot has ZERO cash -> cash_value='0.00', cash_weight='0.000000'
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM holdings_snapshot WHERE record_id='s-mmf-del'")
    ov_nocash = get(c, 'overview').json()
    assert ov_nocash['latest_nav']['cash_value'] == '0.00'
    assert ov_nocash['latest_nav']['cash_weight'] == '0.000000'

    # 3. DR-01, DR-03, DR-04, DR-13: effects & FX confirmations projection
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM cash_flow WHERE account='acct_primary'")
        # Pending FX USD row
        db.execute(
            "INSERT INTO cash_flow(record_id,account,flow_date,broker,amount,currency,flow_type,exchange_rate,cny_amount,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ('cf_pend_fx', 'acct_primary', today_iso, '中金财富', '100', 'USD', None, None, None, today_iso + 'T00:00:00Z', today_iso + 'T00:00:00Z'),
        )
        # CNY row that previously had a foreign FX confirmation (DR-13: must NOT leak old USD metadata!)
        db.execute(
            "INSERT INTO cash_flow(record_id,account,flow_date,broker,amount,currency,flow_type,exchange_rate,cny_amount,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            ('cf_cny_edit', 'acct_primary', today_iso, '中金财富', '200', 'CNY', 'DEPOSIT', '1', '200', today_iso + 'T00:00:00Z', today_iso + 'T00:00:00Z'),
        )
        # Two recent same-amount Futu inflows (DR-03: suspected_duplicate!)
        for rid, day in [('cf_ft_1', yesterday_iso), ('cf_ft_2', today_iso)]:
            db.execute(
                "INSERT INTO cash_flow(record_id,account,flow_date,broker,amount,currency,flow_type,exchange_rate,cny_amount,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (rid, 'acct_primary', day, '富途', '555', 'CNY', 'DEPOSIT', '1', '555', day + 'T00:00:00Z', day + 'T00:00:00Z'),
            )
    with sqlite3.connect(settings.operation_state_db_path) as odb:
        odb.execute(
            'CREATE TABLE IF NOT EXISTS cash_flow_fx_confirmations(confirmation_id TEXT, record_id TEXT, source_hash TEXT, '
            'exchange_rate TEXT, exchange_rate_date TEXT, exchange_rate_source TEXT, exchange_rate_evidence_type TEXT, '
            'cny_amount TEXT, confirmation_json TEXT, confirmed_at TEXT)'
        )
        odb.execute(
            "INSERT INTO cash_flow_fx_confirmations VALUES ('c-old','cf_cny_edit','h','7.2','2026-07-24','ecb_frankfurter_app','provider','1440',?, '2026-07-26T00:00:00Z')",
            (json.dumps({'flow_date': '2026-07-26', 'quote_date': '2026-07-24', 'used_prior_quote_date': True}),),
        )
    with sqlite3.connect(settings.effects_db_path) as edb:
        edb.execute('''CREATE TABLE cash_flow_effects(
            record_id TEXT, effect_id TEXT, account TEXT, effect_kind TEXT,
            state TEXT, mode TEXT, version INTEGER, target_source TEXT,
            source_json TEXT, before_json TEXT, targets_json TEXT,
            confirmation_json TEXT, last_error TEXT, updated_at TEXT)''')
        edb.executemany('INSERT INTO cash_flow_effects VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', [
            # Pending FX row also got a blocked effect from scan() -> DR-04 must NOT double count & can_confirm_effect=False!
            ('cf_pend_fx', 'e-pend-fx', 'acct_primary', 'cash_flow', 'blocked', 'apply', 1, None,
             json.dumps({'account': 'acct_primary', 'broker': '中金财富', 'currency': 'USD', 'flow_date': today_iso, 'signed_amount': '100'}),
             None, None, '{}', 'missing fx', today_iso + 'T09:00:00'),
            # already_reflected applied row -> DR-01 delete_requires_reversal_choice MUST be False!
            ('cf_cny_edit', 'e-ref', 'acct_primary', 'cash_flow', 'applied', 'apply', 1, 'manual_current_includes_event',
             json.dumps({'account': 'acct_primary', 'broker': '中金财富', 'currency': 'CNY', 'flow_date': today_iso, 'signed_amount': '200'}),
             json.dumps([{'quantity': '1000'}]), json.dumps([{'quantity': '1000'}]), json.dumps({'external_action': 'already_reflected'}), None, today_iso + 'T09:00:00'),
            # Two recent Futu pending effects -> DR-03 suspected_duplicate!
            ('cf_ft_1', 'e-ft-1', 'acct_primary', 'cash_flow', 'pending', 'apply', 1, None,
             json.dumps({'account': 'acct_primary', 'broker': '富途', 'currency': 'CNY', 'flow_date': yesterday_iso, 'signed_amount': '555'}),
             None, None, '{}', None, yesterday_iso + 'T09:00:00'),
            ('cf_ft_2', 'e-ft-2', 'acct_primary', 'cash_flow', 'pending', 'apply', 1, None,
             json.dumps({'account': 'acct_primary', 'broker': '富途', 'currency': 'CNY', 'flow_date': today_iso, 'signed_amount': '555'}),
             None, None, '{}', None, today_iso + 'T09:00:00'),
            # Future scheduled effect -> DR-04 must NOT count as current NAV blocker!
            ('cf_future', 'e-fut', 'acct_primary', 'cash_flow', 'scheduled', 'apply', 1, None,
             json.dumps({'account': 'acct_primary', 'broker': '中金财富', 'currency': 'CNY', 'flow_date': future_iso, 'signed_amount': '99'}),
             None, None, '{}', None, today_iso + 'T09:00:00'),
        ])
    cf_res = get(c, 'cash-flows').json()
    by_id = {r['record_id']: r for r in cf_res['items']}
    assert by_id['cf_pend_fx']['can_confirm_effect'] is False
    assert by_id['cf_cny_edit']['delete_requires_reversal_choice'] is False
    assert by_id['cf_cny_edit']['fx_source'] == 'cny_fixed'
    assert by_id['cf_cny_edit']['fx_quote_date'] is None
    assert by_id['cf_cny_edit']['fx_used_prior_quote_date'] is False
    assert 'suspected_duplicate' in by_id['cf_ft_1']['latest_effect']['futu_anomaly_reasons']
    assert by_id['cf_ft_1']['latest_effect']['requires_futu_voucher'] is True
    # Total blockers: 1 pending_fx + 2 pending Futu effects = 3 (NOT 4 from double-count, NOT +1 from future scheduled!)
    assert cf_res['nav_blockers']['pending_fx_count'] == 1
    assert cf_res['nav_blockers']['pending_effect_count'] == 2
    assert cf_res['nav_blockers']['total_blocker_count'] == 3


def test_custom_nav_range_inclusive_anchor_empty_and_full_table(business):
    _, client = business
    all_rows = get(client, 'nav-history?range=all').json()['table_rows']
    data = get(client, 'nav-history?range=custom&start_date=2026-12-14&end_date=2026-12-18').json()
    assert [r['date'] for r in data['series']] == ['2026-12-14', '2026-12-15', '2026-12-16', '2026-12-18']
    assert data['anchor'] == {'date': '2026-12-11', 'nav': '1.02'}
    assert data['series'][-1]['period_return_pct'] == '3.9216'
    assert data['series'][-1]['gap_dates'] == ['2026-12-17']
    assert data['table_rows'] == all_rows
    assert data['start_date'] == '2026-12-14' and data['end_date'] == '2026-12-18'
    single = get(client, 'nav-history?range=custom&start_date=2026-12-18&end_date=2026-12-18').json()
    assert len(single['series']) == 1 and single['series'][0]['period_return_pct'] == '0.9524'
    first = get(client, 'nav-history?range=custom&start_date=2025-12-31&end_date=2025-12-31').json()
    assert first['series'][0]['period_return_pct'] is None
    for start, end in [('2026-12-17', '2026-12-17'), ('2030-01-01', '2030-01-02')]:
        empty = get(client, f'nav-history?range=custom&start_date={start}&end_date={end}').json()
        assert empty['series'] == [] and empty['anchor'] is None
        assert empty['effective_range'] == 'custom' and empty['range_fallback_reason'] is None
        assert empty['table_rows'] == all_rows
    full = get(client, 'nav-history?range=custom&start_date=2000-01-01&end_date=2030-01-01').json()
    assert len(full['series']) == len(all_rows)


@pytest.mark.parametrize('query', [
    'range=custom', 'range=custom&start_date=2026-01-01',
    'range=custom&end_date=2026-01-01',
    'range=custom&start_date=2026-02-30&end_date=2026-03-01',
    'range=custom&start_date=20260101&end_date=2026-03-01',
    'range=custom&start_date=2026-03-02&end_date=2026-03-01',
    'range=all&start_date=2026-01-01', 'end_date=2026-01-01',
    'range=custom&start_date=2026-01-01&start_date=2026-01-02&end_date=2026-03-01',
    'range=custom&start_date=2026-01-01&end_date=2026-03-01&end_date=2026-03-02',
    'range=all&range=custom', 'include_full_table=true&include_full_table=false',
])
def test_custom_nav_invalid_query(business, query):
    response = get(business[1], 'nav-history?' + query)
    assert response.status_code == 400
    assert response.json()['error_code'] == 'INVALID_REQUEST'


def test_gap_static_calendar_coverage_bounds_and_extremes():
    from datetime import date
    from src.domain.nav.exchange_calendar import (
        CalendarUnavailableError,
        StaticExchangeCalendar,
        StaticExchangeCalendarProvider,
    )
    from src.web.repository import gap

    static_cal = StaticExchangeCalendar()

    # 1. Cross-boundary weekend bridge (2027-12-31 Fri -> 2028-01-03 Mon):
    #    classification stays weekend_bridge, but calendar_verified MUST be False (even with True hint)
    for hint in (False, True):
        res = gap('2027-12-31', '2028-01-03', calendar_verified_hint=hint, calendar=static_cal)
        assert res == {
            'gap_type': 'weekend_bridge',
            'is_anomalous_gap': False,
            'gap_dates': [],
            'calendar_verified': False,
            'previous_nav_date': '2027-12-31',
        }

    # 2. Pre-coverage start endpoint (2023-12-29 Fri -> 2024-01-02 Tue):
    #    2024-01-01 is an in-coverage holiday, but 2023-12-29..2023-12-31 are out of coverage -> fail closed
    for hint in (False, True):
        res = gap('2023-12-29', '2024-01-02', calendar_verified_hint=hint, calendar=static_cal)
        assert res == {
            'gap_type': 'weekday_gap',
            'is_anomalous_gap': True,
            'gap_dates': ['2024-01-01'],
            'calendar_verified': False,
            'previous_nav_date': '2023-12-29',
        }

    # 3. Out-of-coverage consecutive weekdays (2028-01-03 -> 2028-01-04):
    #    classification stays continuous, calendar_verified MUST be False (even with True hint)
    for hint in (False, True):
        res = gap('2028-01-03', '2028-01-04', calendar_verified_hint=hint, calendar=static_cal)
        assert res == {
            'gap_type': 'continuous',
            'is_anomalous_gap': False,
            'gap_dates': [],
            'calendar_verified': False,
            'previous_nav_date': '2028-01-03',
        }

    # 4. Out-of-coverage weekday gap (2028-01-03 -> 2028-01-05):
    #    MUST NOT raise CalendarUnavailableError and hint MUST NOT bypass out-of-coverage
    for hint in (False, True):
        res = gap('2028-01-03', '2028-01-05', calendar_verified_hint=hint, calendar=static_cal)
        assert res == {
            'gap_type': 'weekday_gap',
            'is_anomalous_gap': True,
            'gap_dates': ['2028-01-04'],
            'calendar_verified': False,
            'previous_nav_date': '2028-01-03',
        }

    # 5. Single authority: uses StaticExchangeCalendar's actually held _provider.is_in_coverage
    #    across both endpoints AND every intermediate day including weekends
    narrow_cal = StaticExchangeCalendar(
        provider=StaticExchangeCalendarProvider(
            coverage_start=date(2026, 1, 1),
            coverage_end=date(2026, 12, 31),
        )
    )
    assert gap('2026-12-31', '2027-01-04', calendar_verified_hint=True, calendar=narrow_cal) == {
        'gap_type': 'weekday_gap',
        'is_anomalous_gap': True,
        'gap_dates': ['2027-01-01'],
        'calendar_verified': False,
        'previous_nav_date': '2026-12-31',
    }

    seen_days = []

    class WeekendHoleProvider(StaticExchangeCalendarProvider):
        def is_in_coverage(self, day: date) -> bool:
            seen_days.append(day)
            if day == date(2026, 12, 12):  # Saturday hole inside otherwise-covered endpoints
                return False
            return super().is_in_coverage(day)

    hole_cal = StaticExchangeCalendar(provider=WeekendHoleProvider())
    hole_res = gap('2026-12-11', '2026-12-14', calendar_verified_hint=True, calendar=hole_cal)
    assert hole_res == {
        'gap_type': 'weekend_bridge',
        'is_anomalous_gap': False,
        'gap_dates': [],
        'calendar_verified': False,
        'previous_nav_date': '2026-12-11',
    }
    assert seen_days == [
        date(2026, 12, 11),
        date(2026, 12, 12),
        date(2026, 12, 13),
        date(2026, 12, 14),
    ]

    # 6. In-range behavior preserved
    assert gap('2026-12-10', '2026-12-11', calendar=static_cal)['calendar_verified'] is True
    assert gap('2026-12-11', '2026-12-14', calendar=static_cal) == {
        'gap_type': 'weekend_bridge',
        'is_anomalous_gap': False,
        'gap_dates': [],
        'calendar_verified': True,
        'previous_nav_date': '2026-12-11',
    }
    assert gap('2026-12-31', '2027-01-04', calendar=static_cal) == {
        'gap_type': 'holiday_bridge',
        'is_anomalous_gap': False,
        'gap_dates': [],
        'holiday_dates': ['2027-01-01'],
        'calendar_verified': True,
        'previous_nav_date': '2026-12-31',
    }
    assert gap('2026-12-14', '2026-12-16', calendar_verified_hint=True, calendar=static_cal) == {
        'gap_type': 'holiday_bridge',
        'is_anomalous_gap': False,
        'gap_dates': [],
        'holiday_dates': ['2026-12-15'],
        'calendar_verified': True,
        'previous_nav_date': '2026-12-14',
    }
    assert gap('2026-12-16', '2026-12-18', calendar=static_cal) == {
        'gap_type': 'weekday_gap',
        'is_anomalous_gap': True,
        'gap_dates': ['2026-12-17'],
        'calendar_verified': False,
        'previous_nav_date': '2026-12-16',
    }

    # 7. Extreme dates (date.max / date.min) must never raise OverflowError
    assert gap('9999-12-30', '9999-12-31', calendar_verified_hint=True, calendar=static_cal) == {
        'gap_type': 'continuous',
        'is_anomalous_gap': False,
        'gap_dates': [],
        'calendar_verified': False,
        'previous_nav_date': '9999-12-30',
    }
    assert gap('9999-12-29', '9999-12-31', calendar_verified_hint=True, calendar=static_cal) == {
        'gap_type': 'weekday_gap',
        'is_anomalous_gap': True,
        'gap_dates': ['9999-12-30'],
        'calendar_verified': False,
        'previous_nav_date': '9999-12-29',
    }
    same_max = gap('9999-12-31', '9999-12-31', calendar_verified_hint=True, calendar=static_cal)
    assert same_max['calendar_verified'] is False and same_max['is_anomalous_gap'] is False
    assert gap('0001-01-01', '0001-01-02', calendar=static_cal) == {
        'gap_type': 'continuous',
        'is_anomalous_gap': False,
        'gap_dates': [],
        'calendar_verified': False,
        'previous_nav_date': '0001-01-01',
    }

    # 8. No-calendar compatibility (calendar=None)
    assert gap('2028-01-03', '2028-01-04', calendar=None)['calendar_verified'] is True
    assert gap('2027-12-31', '2028-01-03', calendar=None)['calendar_verified'] is True
    assert gap('2028-01-03', '2028-01-05', calendar_verified_hint=True, calendar=None)['gap_type'] == 'holiday_bridge'
    assert gap('2028-01-03', '2028-01-05', calendar=None)['gap_type'] == 'weekday_gap'
    assert gap('9999-12-30', '9999-12-31', calendar=None)['gap_type'] == 'continuous'
    assert gap('9999-12-31', '9999-12-31', calendar=None)['is_anomalous_gap'] is False

    # 9. Custom calendar without is_in_coverage raising CalendarUnavailableError fails closed
    class UnavailableCalendar:
        def explain(self, _day):
            raise CalendarUnavailableError('out of coverage')

    assert gap('2028-01-03', '2028-01-05', calendar=UnavailableCalendar()) == {
        'gap_type': 'weekday_gap',
        'is_anomalous_gap': True,
        'gap_dates': ['2028-01-04'],
        'calendar_verified': False,
        'previous_nav_date': '2028-01-03',
    }


def test_navs_out_of_coverage_fail_closed_and_ui_payload(business):
    settings, client = business
    with sqlite3.connect(settings.sqlite_db_path) as db:
        db.execute("DELETE FROM nav_history WHERE account='acct_primary'")
        nav_rows = [
            ('o1', 'acct_primary', '2023-12-29', '1000', '1000', '1.000000', '100', '900', '0', '{}'),
            ('o2', 'acct_primary', '2024-01-02', '1050', '1000', '1.050000', '100', '950', '0', json.dumps({'calendar_verified': True})),
            ('o3', 'acct_primary', '2026-12-31', '1100', '1000', '1.100000', '100', '1000', '0', '{}'),
            ('o4', 'acct_primary', '2027-01-04', '1155', '1000', '1.155000', '100', '1055', '0', '{}'),
            ('o5', 'acct_primary', '2027-12-31', '1200', '1000', '1.200000', '100', '1100', '0', '{}'),
            ('o6', 'acct_primary', '2028-01-03', '1260', '1000', '1.260000', '100', '1160', '0', json.dumps({'trading_calendar_verified': True})),
            ('o7', 'acct_primary', '2028-01-04', '1323', '1000', '1.323000', '100', '1223', '0', '{}'),
            ('o8', 'acct_primary', '2028-01-06', '1389.15', '1000', '1.389150', '100', '1289.15', '0', json.dumps({'gap_calendar': {'all_intermediate_closed': True}})),
        ]
        for rid, acct, day, tv, sh, nv, cv, sv, fv, dj in nav_rows:
            db.execute(
                "INSERT INTO nav_history(record_id,account,date,total_value,shares,nav,cash_value,stock_value,fund_value,details_json,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, acct, day, tv, sh, nv, cv, sv, fv, dj, day + 'T00:15:00Z', day + 'T00:15:00Z'),
            )

    hist_resp = get(client, 'nav-history?range=all')
    assert hist_resp.status_code == 200
    hist = hist_resp.json()
    by_date = {r['date']: r for r in hist['table_rows']}
    series_by_date = {r['date']: r for r in hist['series']}

    # 2023-12-29 -> 2024-01-02 (hint=True MUST NOT bypass pre-coverage endpoint)
    assert by_date['2024-01-02']['gap_meta']['gap_type'] == 'weekday_gap'
    assert by_date['2024-01-02']['gap_meta']['is_anomalous_gap'] is True
    assert by_date['2024-01-02']['gap_meta']['calendar_verified'] is False
    assert by_date['2024-01-02']['gap_meta']['gap_dates'] == ['2024-01-01']
    assert by_date['2024-01-02']['daily_nav_change'] is None
    assert by_date['2024-01-02']['metric_null_reasons']['daily_nav_change']['code'] == 'NON_CONSECUTIVE_WEEKDAY_GAP'

    # 2026-12-31 -> 2027-01-04 (in-range New Year's holiday still verified & computes daily_nav_change)
    assert by_date['2027-01-04']['gap_meta']['gap_type'] == 'holiday_bridge'
    assert by_date['2027-01-04']['gap_meta']['calendar_verified'] is True
    assert by_date['2027-01-04']['daily_nav_change'] == '0.050000'

    # 2027-12-31 -> 2028-01-03 (weekend bridge crossing coverage end -> unverified, no misleading weekday gap label)
    assert by_date['2028-01-03']['gap_meta']['gap_type'] == 'weekend_bridge'
    assert by_date['2028-01-03']['gap_meta']['is_anomalous_gap'] is False
    assert by_date['2028-01-03']['gap_meta']['calendar_verified'] is False
    assert by_date['2028-01-03']['daily_nav_change'] is None
    assert by_date['2028-01-03']['metric_null_reasons']['daily_nav_change']['code'] == 'CALENDAR_UNVERIFIED'
    assert by_date['2028-01-03']['metric_null_reasons']['pnl']['code'] == 'NON_CONSECUTIVE_WEEKEND'
    assert series_by_date['2028-01-03']['calendar_verified'] is False

    # 2028-01-03 -> 2028-01-04 (consecutive out-of-coverage days -> continuous, unverified, daily_nav_change None)
    assert by_date['2028-01-04']['gap_meta']['gap_type'] == 'continuous'
    assert by_date['2028-01-04']['gap_meta']['is_anomalous_gap'] is False
    assert by_date['2028-01-04']['gap_meta']['calendar_verified'] is False
    assert by_date['2028-01-04']['daily_nav_change'] is None
    assert by_date['2028-01-04']['metric_null_reasons']['daily_nav_change']['code'] == 'CALENDAR_UNVERIFIED'
    assert by_date['2028-01-04']['metric_null_reasons']['pnl']['code'] == 'PNL_NULL_IN_RECORD'

    # 2028-01-04 -> 2028-01-06 (out-of-coverage weekday gap with True hint -> fail closed, no CalendarUnavailableError)
    assert by_date['2028-01-06']['gap_meta']['gap_type'] == 'weekday_gap'
    assert by_date['2028-01-06']['gap_meta']['is_anomalous_gap'] is True
    assert by_date['2028-01-06']['gap_meta']['calendar_verified'] is False
    assert by_date['2028-01-06']['gap_meta']['gap_dates'] == ['2028-01-05']
    assert by_date['2028-01-06']['daily_nav_change'] is None
    assert by_date['2028-01-06']['metric_null_reasons']['daily_nav_change']['code'] == 'NON_CONSECUTIVE_WEEKDAY_GAP'

    # Overview endpoint consumes the latest out-of-coverage row cleanly
    ov_resp = get(client, 'overview')
    assert ov_resp.status_code == 200
    ov = ov_resp.json()
    assert ov['latest_nav']['date'] == '2028-01-06'
    assert ov['latest_nav']['daily_nav_change'] is None
    assert ov['gap_meta']['calendar_verified'] is False
    assert ov['gap_meta']['gap_type'] == 'weekday_gap'
    assert ov['metric_null_reasons']['daily_nav_change']['code'] == 'NON_CONSECUTIVE_WEEKDAY_GAP'
