"""Neutral, offline SQLite facts shared by data and browser tests."""
import json
import sqlite3
from src.storage.sqlite.schema import V1_SCHEMA_DDL


def seed_portfolio(settings):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(settings.sqlite_db_path) as c:
        c.executescript(V1_SCHEMA_DDL)
        c.execute(
            "INSERT OR REPLACE INTO db_meta(key, value, updated_at_utc) VALUES ('database_id', 'seed-portfolio-db-01', '2026-12-18T00:00:00Z')"
        )
        def insert(table, **row):
            c.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({','.join('?' for _ in row)})", tuple(row.values()))
        for account in ('acct_primary', 'acct_secondary', 'acct_hidden'):
            insert('accounts', account_id=account, display_name=account, account_kind='broker_synced',
                   online_sync_at_utc='2026-12-18T00:10:00Z', manual_snapshot_at_utc='2026-12-17T00:00:00Z',
                   created_at_utc='2025-01-01T00:00:00Z', updated_at_utc='2026-12-18T00:10:00Z')
            days = ['2025-12-31','2026-11-02','2026-12-11','2026-12-14','2026-12-15','2026-12-16','2026-12-18'] if account=='acct_primary' else ['2026-12-18']
            for i, day in enumerate(days):
                details = {'finality': {'status':'final','valuation_as_of':day+'T08:15:00'},
                           'initial_value':'1000','cumulative_appreciation':'60',
                           'cumulative_nav_change':0.0,'cagr_pct':0.0}
                insert('nav_history',record_id=account+day,account=account,date=day,total_value='1000',shares='1000',nav=str(1+i/100),
                       cash_value='100',stock_value='900',fund_value='200',cash_weight='0.1',stock_weight='0.9',
                       pnl=None,cash_flow='0',mtd_nav_change='0.01',ytd_nav_change='0.06',details_json=json.dumps(details),
                       created_at_utc=day+'T00:15:00Z',updated_at_utc=day+'T00:15:00Z')
            assets=[('STOCK_A','us_stock','500'),('FUND_A','fund','200'),('CNY-CASH','cash','100'),('CNY-FUTU-PENDING','other','200')]
            for asset,kind,value in assets:
                insert('holdings',record_id=account+asset,account=account,broker='broker_a',asset_id=asset,asset_name=asset,asset_type=kind,
                       quantity='1',currency='CNY',asset_class='境内资产',created_at_utc='2026-12-18T00:00:00Z',updated_at_utc='2026-12-18T08:30:00+08:00')
                for day in ('2026-12-16','2026-12-18'):
                    insert('holdings_snapshot',record_id=account+asset+day,as_of=day,account=account,asset_id=asset,asset_name=asset,broker='broker_a',
                           quantity='1',currency='CNY',price=value,cny_price=value,market_value_cny=value,dedup_key=account+asset+day,created_at_utc=day+'T00:15:00Z')
            for i,day in enumerate(('2025-12-31','2026-12-18')):
                insert('cash_flow',record_id=account+str(i),account=account,flow_date=day,broker='broker_a',amount='100',currency='CNY',
                       flow_type='DEPOSIT',exchange_rate='1',cny_amount='100',created_at_utc=day+'T00:00:00Z',updated_at_utc=day+'T00:00:00Z')
    with sqlite3.connect(settings.operation_state_db_path) as c:
        c.execute('CREATE TABLE futu_refresh_inbox(account TEXT,state TEXT,attempt_count INTEGER,last_error TEXT,result_json TEXT,updated_at TEXT,next_attempt_at TEXT)')
        c.execute("INSERT INTO futu_refresh_inbox VALUES ('acct_primary','pending',1,?,NULL, '2026-12-18T08:30:00','2026-12-18T08:31:00')", ('Traceback token=private /private/secret',))
    payload={'producer':{'service':'portfolio-management','policy_version':'quality-policy-v1'},'observed_at_utc':'2026-12-18T00:30:00Z',
             'datasets':[{'dataset_id':'pm.cost_basis','scope':{'account':a},'status':'trusted','as_of_utc':'2026-12-18T00:30:00Z','evidence_refs':[]} for a in ('acct_primary','acct_secondary','acct_hidden')],
             'runtime':{'checks':[{'scope':{'account':a},'status':'pass'} for a in ('acct_primary','acct_secondary','acct_hidden')]},'incidents':[]}
    quality=settings.data_dir/'quality';quality.mkdir();(quality/'status.v1.json').write_text(json.dumps(payload))
