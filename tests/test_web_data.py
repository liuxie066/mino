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
                     effects_db_path=data/'cash_flow_effects.sqlite3',operation_state_db_path=data/'pm_operation_state.sqlite3')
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
    from src.app.operation_state_store import OperationStateStore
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
