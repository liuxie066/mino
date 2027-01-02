"""Offline, short-lived read-only SQLite projections for Mino."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
import json
import sqlite3

from src.domain.broker_policy import BrokerPolicyError, evaluate_manual_holding_broker_policy
from src.domain.holding_values import holding_broker_scope, holding_decimal, canonical_holding_number
from src.domain.cash_flow_effect_inputs import (
    cash_flow_operations,
    deletion_reversal_baseline,
    detect_futu_posting_anomalies,
    effect_inputs,
    effect_outcome,
    managed_futu_posting_terminal,
)
from src.domain.quality_artifact import EXACT_COST_POLICY_VERSION, read_quality_artifact
from .schemas import BEIJING, beijing, decimal_value as dec, number, reason, timestamp, utc

ZERO = Decimal(0)
NAV_FIELDS = ('total_value shares nav cash_value stock_value fund_value cn_stock_value us_stock_value '
              'hk_stock_value stock_weight cash_weight cash_flow share_change mtd_nav_change '
              'ytd_nav_change pnl mtd_pnl ytd_pnl').split()
LABELS = {'equity': '股票', 'fund': '基金', 'option': '期权净值', 'cash_and_mmf': '现金及货基',
          'pending_asset': '在途资产', 'other': '其他', 'historical_unknown': '历史分类未知',
          'non_cash_other': '非现金资产'}


class ReadError(Exception):
    def __init__(self, code, status=404):
        self.code, self.status = code, status


@contextmanager
def readonly(path):
    connection = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True,
                                 timeout=5.0, isolation_level=None)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute('PRAGMA query_only = ON')
        connection.execute('PRAGMA busy_timeout = 5000')
        # A consistent view across the few related SELECTs within one request.
        connection.execute('BEGIN')
        yield connection
    finally:
        connection.close()


def objects(connection, sql, args=()):
    return [dict(row) for row in connection.execute(sql, args)]


def detail_json(raw):
    try:
        value = json.loads(raw, parse_float=Decimal)
        return value if isinstance(value, dict) else None
    except (ValueError, TypeError):
        return None


def category(row):
    asset = row['asset_id'].strip().upper()
    kind = row.get('asset_type')
    if asset == 'CNY-FUTU-PENDING':
        return 'pending_asset'
    if kind == 'mmf' or asset.endswith('-MMF'):
        return 'mmf'
    if kind == 'cash' or asset.endswith('-CASH'):
        return 'cash'
    if kind == 'option' or row.get('contract_multiplier') is not None:
        return 'option'
    if kind in ('a_stock', 'us_stock', 'hk_stock'):
        return 'equity'
    if kind in ('fund', 'exchange_fund', 'otc_fund', 'cn_fund', 'us_fund', 'hk_fund'):
        return 'fund'
    if kind is None:
        name = str(row.get('asset_name') or '').strip()
        upper_name = name.upper()
        if '货币' in name or '货基' in name or 'MONEY MARKET' in upper_name or 'MMF' in upper_name:
            return 'mmf'
        return 'historical_unknown'
    return 'other'


def group_category(row):
    kind = row['normalized_category']
    return 'cash_and_mmf' if kind in ('cash', 'mmf') else kind


def _compute_next_schedule_run_bj(
    now_utc: datetime,
    *,
    hour: int,
    minute: int,
    iso_weekdays: tuple[int, ...],
    tz_name: str = 'Asia/Shanghai',
) -> str | None:
    """Pure stdlib computation of the next Beijing-time scheduled run strictly after now_utc."""
    from zoneinfo import ZoneInfo

    try:
        sched_tz = ZoneInfo(str(tz_name or 'Asia/Shanghai'))
    except Exception:
        return None
    now_local = now_utc.astimezone(sched_tz)
    valid_days = {int(d) for d in iso_weekdays if 1 <= int(d) <= 7}
    if not valid_days:
        return None
    for offset in range(0, 15):
        cand_date = now_local.date() + timedelta(days=offset)
        if cand_date.isoweekday() not in valid_days:
            continue
        cand_dt = datetime(cand_date.year, cand_date.month, cand_date.day, int(hour), int(minute), 0, tzinfo=sched_tz)
        if cand_dt > now_local:
            return cand_dt.astimezone(BEIJING).isoformat()
    return None


def _refresh_schedule_state_projection(schedule_state, *, now_utc: datetime):
    """Refresh expired next_run_at_bj ONLY from persisted verified schedule rules; otherwise report unknown (None)."""
    if not isinstance(schedule_state, dict):
        return schedule_state
    sc = dict(schedule_state)
    details = dict(sc.get('details') or {}) if isinstance(sc.get('details'), dict) else {}
    sc['details'] = details
    status = str(sc.get('status') or '')
    if status in ('enabled_healthy', 'legacy_disabled_present') and not sc.get('user_disabled'):
        raw_next = details.get('next_run_at_bj') or sc.get('next_run_at_bj')
        now_bj = now_utc.astimezone(BEIJING)
        needs_refresh = True
        if isinstance(raw_next, str) and raw_next.strip():
            try:
                parsed_next = datetime.fromisoformat(raw_next.strip().replace('Z', '+00:00'))
                if parsed_next.tzinfo is None:
                    parsed_next = parsed_next.replace(tzinfo=BEIJING)
                if parsed_next.astimezone(BEIJING) > now_bj:
                    needs_refresh = False
                    sc['next_run_at_bj'] = raw_next.strip()
                    details['next_run_at_bj'] = raw_next.strip()
            except ValueError:
                needs_refresh = True
        if needs_refresh:
            rule_verified = details.get('rule_verified') is not False
            raw_hour = details.get('hour')
            raw_minute = details.get('minute')
            raw_wd = details.get('iso_weekdays')
            has_verified_rule = (
                rule_verified
                and isinstance(raw_hour, int) and not isinstance(raw_hour, bool)
                and isinstance(raw_minute, int) and not isinstance(raw_minute, bool)
                and isinstance(raw_wd, (list, tuple)) and len(raw_wd) > 0
            )
            if has_verified_rule:
                iso_wd = tuple(int(w) for w in raw_wd)
                tz_name = str(details.get('timezone') or 'Asia/Shanghai')
                fresh_next = _compute_next_schedule_run_bj(
                    now_utc,
                    hour=raw_hour,
                    minute=raw_minute,
                    iso_weekdays=iso_wd,
                    tz_name=tz_name,
                )
                sc['next_run_at_bj'] = fresh_next
                details['next_run_at_bj'] = fresh_next
                if fresh_next is None:
                    sc['next_run_unknown'] = True
            else:
                # Never fabricate default Mon..Sat 08:10 when real schedule rule is absent or unverified!
                sc['next_run_at_bj'] = None
                details['next_run_at_bj'] = None
                sc['next_run_unknown'] = True
    return sc


def _calendar_coverage_checker(calendar):
    if calendar is None:
        return None
    direct = getattr(calendar, 'is_in_coverage', None)
    if callable(direct):
        return direct
    for attr in ('_provider', 'provider', '_static_provider'):
        provider = getattr(calendar, attr, None)
        checker = getattr(provider, 'is_in_coverage', None)
        if callable(checker):
            return checker
    return None


def gap(previous, current, *, calendar_verified_hint=False, calendar=None):
    if previous is None:
        return {'gap_type': 'first_record', 'is_anomalous_gap': False, 'gap_dates': [],
                'calendar_verified': False, 'previous_nav_date': None}
    prev_date = date.fromisoformat(previous)
    curr_date = date.fromisoformat(current)
    is_in_coverage = _calendar_coverage_checker(calendar)
    span_in_coverage = True
    if is_in_coverage is not None and not is_in_coverage(prev_date):
        span_in_coverage = False
    missing = []
    if prev_date < curr_date:
        day = prev_date + timedelta(days=1)
        while day < curr_date:
            if is_in_coverage is not None and not is_in_coverage(day):
                span_in_coverage = False
            if day.weekday() < 5:
                missing.append(day.isoformat())
            if day == date.max:
                break
            day += timedelta(days=1)
    if is_in_coverage is not None and not is_in_coverage(curr_date):
        span_in_coverage = False
    if not missing:
        kind = 'continuous' if (curr_date - prev_date).days == 1 else 'weekend_bridge'
        return {'gap_type': kind, 'is_anomalous_gap': False, 'gap_dates': [],
                'calendar_verified': span_in_coverage, 'previous_nav_date': previous}
    if not span_in_coverage:
        return {'gap_type': 'weekday_gap', 'is_anomalous_gap': True, 'gap_dates': missing,
                'calendar_verified': False, 'previous_nav_date': previous}
    if calendar_verified_hint:
        return {'gap_type': 'holiday_bridge', 'is_anomalous_gap': False, 'gap_dates': [],
                'holiday_dates': missing, 'calendar_verified': True, 'previous_nav_date': previous}
    if calendar is not None:
        from src.domain.nav.exchange_calendar import CalendarUnavailableError

        confirmed_holidays = []
        remaining_missing = []
        for day_str in missing:
            day_obj = date.fromisoformat(day_str)
            try:
                if callable(getattr(calendar, "explain", None)):
                    explained = calendar.explain(day_obj) or {}
                    is_bday = explained.get("business_day")
                    if is_bday is None:
                        is_bday = explained.get("is_business_day")
                elif callable(getattr(calendar, "is_business_day", None)):
                    is_bday = calendar.is_business_day(day_obj)
                else:
                    is_bday = None
            except CalendarUnavailableError:
                is_bday = None
            if is_bday is False:
                confirmed_holidays.append(day_str)
            else:
                remaining_missing.append(day_str)
        if not remaining_missing:
            return {'gap_type': 'holiday_bridge', 'is_anomalous_gap': False, 'gap_dates': [],
                    'holiday_dates': confirmed_holidays, 'calendar_verified': True, 'previous_nav_date': previous}
        missing = remaining_missing
    return {'gap_type': 'weekday_gap', 'is_anomalous_gap': True, 'gap_dates': missing,
            'calendar_verified': False, 'previous_nav_date': previous}


class WebRepository:
    def __init__(self, settings, *, now_utc_factory=None, run_date_factory=None):
        self.settings = settings
        self.now_utc_factory = now_utc_factory
        self.run_date_factory = run_date_factory

    def _read_nav_coverage_op_state_readonly(self, account):
        """Pure stdlib read-only loader for nav coverage operation_state tables (corrupt-DB tolerant)."""
        from pathlib import Path

        empty = {
            'ledger_entries': [],
            'ledger_latest_id': 0,
            'open_intents': [],
            'recovery_policy': None,
            'schedule_state': None,
            'cached_snapshot': None,
        }
        op_path = self.settings.operation_state_db_path
        if op_path is None or not Path(op_path).is_file():
            return empty
        try:
            with readonly(op_path) as oc:
                tables = {
                    row[0]
                    for row in oc.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                result = dict(empty)
                if 'nav_run_ledger' in tables:
                    max_row = oc.execute(
                        'SELECT COALESCE(MAX(ledger_id), 0) FROM nav_run_ledger WHERE account=?',
                        (account,),
                    ).fetchone()
                    result['ledger_latest_id'] = int(max_row[0] or 0) if max_row else 0
                    rows = objects(
                        oc,
                        'SELECT ledger_id, account, nav_date, run_id, trigger_source, status, error_code, error_message, '
                        'valuation_ref, upstream_gap_date, recorded_at_utc '
                        'FROM nav_run_ledger WHERE account=? ORDER BY ledger_id DESC LIMIT 400',
                        (account,),
                    )
                    result['ledger_entries'] = rows
                if 'nav_recovery_intents' in tables:
                    result['open_intents'] = objects(
                        oc,
                        "SELECT intent_id, account, gap_date, state, plan_digest, valuation_ref, "
                        "error_code, error_message, updated_at_utc "
                        "FROM nav_recovery_intents WHERE account=? AND state IN ('planned','applying','conflict_blocked','failed') "
                        "ORDER BY gap_date ASC",
                        (account,),
                    )
                if 'nav_account_recovery_policy' in tables:
                    pol_cols = {
                        str(r[1])
                        for r in oc.execute('PRAGMA table_info(nav_account_recovery_policy)').fetchall()
                    }
                    has_cov_start = 'coverage_start_date' in pol_cols
                    pol_sql = (
                        'SELECT account, auto_recovery_enabled, explicit_override, '
                        'coverage_start_date, updated_at_utc, updated_by, reason '
                        'FROM nav_account_recovery_policy WHERE account=?'
                        if has_cov_start
                        else 'SELECT account, auto_recovery_enabled, explicit_override, '
                        'updated_at_utc, updated_by, reason '
                        'FROM nav_account_recovery_policy WHERE account=?'
                    )
                    pol_rows = objects(oc, pol_sql, (account,))
                    if pol_rows:
                        pol = dict(pol_rows[0])
                        pol['auto_recovery_enabled'] = bool(pol.get('auto_recovery_enabled'))
                        pol['explicit_override'] = bool(pol.get('explicit_override'))
                        if not has_cov_start:
                            pol['coverage_start_date'] = None
                        result['recovery_policy'] = pol
                if 'nav_schedule_state' in tables:
                    sched_rows = objects(
                        oc,
                        'SELECT status, user_disabled, user_disabled_at_utc, backend, unit_id, '
                        'last_error, last_verified_at_utc, details_json '
                        'FROM nav_schedule_state WHERE singleton_id=1 LIMIT 1',
                    )
                    if sched_rows:
                        sc = dict(sched_rows[0])
                        sc['user_disabled'] = bool(sc.get('user_disabled'))
                        sc['details'] = detail_json(sc.get('details_json')) or {}
                        result['schedule_state'] = sc
                if 'nav_coverage_snapshots' in tables:
                    snap_rows = objects(
                        oc,
                        'SELECT account, as_of_date, nav_write_seq, ledger_latest_id, open_intent_count, '
                        'latest_final_date, overall_status, payload_json, updated_at_utc '
                        'FROM nav_coverage_snapshots WHERE account=?',
                        (account,),
                    )
                    if snap_rows:
                        sp = dict(snap_rows[0])
                        sp['payload'] = detail_json(sp.get('payload_json')) or {}
                        result['cached_snapshot'] = sp
                return result
        except (sqlite3.Error, OSError, TypeError, ValueError, KeyError, AttributeError):
            return empty

    def _nav_coverage(self, c, account, *, records=None, meta=None):
        """Pure read-only, freshness-checked per-account NAV coverage audit (zero heavy imports, zero writes, zero Feishu)."""
        from datetime import timezone as _tz
        import hashlib
        from src.domain.nav.coverage import (
            evaluate_account_nav_coverage,
            parse_optional_coverage_start_date,
            summarize_nav_coverage_for_overview,
        )
        from src.domain.nav.exchange_calendar import (
            StaticExchangeCalendar,
            markets_for_holdings,
        )

        now_utc = self.now_utc_factory() if callable(self.now_utc_factory) else datetime.now(_tz.utc)
        run_date = (
            self.run_date_factory()
            if callable(self.run_date_factory)
            else now_utc.astimezone(BEIJING).date()
        )
        nav_records = records if records is not None else self._navs(c, account)
        acct_meta = meta if meta is not None else self._meta(c, account)
        nav_rows = []
        for r in nav_records:
            raw_details = r.get('details')
            safe_details = dict(raw_details) if isinstance(raw_details, dict) else {}
            nav_rows.append({
                'date': str(r['date'])[:10],
                'record_id': r.get('record_id'),
                'nav': r.get('nav'),
                'details': safe_details,
            })

        holding_rows = objects(
            c,
            'SELECT asset_id, asset_type, currency, quantity FROM holdings WHERE account=?',
            (account,),
        )
        held_objs = []
        has_positive_holdings = False
        for hr in holding_rows:
            qty = holding_decimal(hr.get('quantity'))
            if qty is not None and qty > 0:
                has_positive_holdings = True
            if qty is None or qty == 0:
                continue
            held_objs.append(
                type(
                    '_H',
                    (),
                    {
                        'asset_id': hr.get('asset_id'),
                        'asset_type': str(hr.get('asset_type') or 'other').lower(),
                        'currency': hr.get('currency'),
                        'quantity': float(qty),
                    },
                )()
            )
        has_funding = has_positive_holdings
        if not has_funding:
            cf_cnt = c.execute(
                'SELECT 1 FROM cash_flow WHERE account=? LIMIT 1',
                (account,),
            ).fetchone()
            has_funding = cf_cnt is not None
        held_markets = markets_for_holdings(held_objs)

        sig_items = []
        for r in nav_rows:
            det = r['details']
            fin = det.get('finality') if isinstance(det, dict) else None
            fin_status = str(fin.get('status') or '') if isinstance(fin, dict) else ''
            snap_status = str(det.get('snapshot_status') or '') if isinstance(det, dict) else ''
            sig_items.append((
                r['date'],
                str(r.get('record_id') or ''),
                str(r.get('nav') or ''),
                fin_status,
                snap_status,
            ))
        canonical_sig = json.dumps(
            sorted(sig_items),
            ensure_ascii=False,
            separators=(',', ':'),
        )
        nav_sig = hashlib.sha256(canonical_sig.encode('utf-8')).hexdigest()[:24]
        try:
            seq_row = c.execute("SELECT value FROM db_meta WHERE key = 'write_seq'").fetchone()
            if seq_row is not None:
                nav_sig = f"seq:{seq_row[0]}:{nav_sig}"
        except sqlite3.Error:
            pass

        op_state = self._read_nav_coverage_op_state_readonly(account)
        policy_row = op_state.get('recovery_policy')
        if policy_row is not None and policy_row.get('explicit_override'):
            auto_enabled = bool(policy_row.get('auto_recovery_enabled', False))
        else:
            auto_enabled = account in set(getattr(self.settings, 'nav_auto_recovery_accounts', ()) or ())
        raw_cov_start = policy_row.get('coverage_start_date') if isinstance(policy_row, dict) else None
        try:
            cov_start_date = parse_optional_coverage_start_date(raw_cov_start)
        except ValueError:
            raise ReadError('NAV_COVERAGE_POLICY_INVALID', 500) from None
        cov_start_str = cov_start_date.isoformat() if cov_start_date is not None else None

        account_status = str(acct_meta.get('status') or 'active')
        nav_enabled = bool(acct_meta.get('nav_enabled', True))
        expected_init_state = (
            'initialized'
            if nav_rows
            else (
                'initialization_required'
                if (has_funding and account_status == 'active' and nav_enabled)
                else 'uninitialized_empty'
            )
        )

        live_schedule_state = _refresh_schedule_state_projection(
            op_state['schedule_state'],
            now_utc=now_utc,
        )

        cached = op_state.get('cached_snapshot')
        cached_payload = (cached.get('payload') or {}) if isinstance(cached, dict) else {}
        cached_counts = cached_payload.get('counts') if isinstance(cached_payload, dict) else {}
        if (
            isinstance(cached, dict)
            and cached.get('as_of_date') == run_date.isoformat()
            and cached.get('nav_write_seq') == nav_sig
            and int(cached.get('ledger_latest_id') or 0) == int(op_state['ledger_latest_id'])
            and int(cached.get('open_intent_count') or 0) == len(op_state['open_intents'])
            and isinstance(cached_payload, dict)
            and cached_payload.get('initialization_state') == expected_init_state
            and 'coverage_start_date' in cached_payload
            and cached_payload.get('coverage_start_date') == cov_start_str
            and int((cached_counts or {}).get('not_due', 0)) <= 1
        ):
            payload = dict(cached_payload)
            payload['auto_recovery_enabled'] = bool(auto_enabled)
            payload['schedule_state'] = live_schedule_state
        else:
            # Pure zero-I/O static official exchange calendar in read-only Web (zero heavy imports / zero OpenD!)
            op_calendar = StaticExchangeCalendar()
            payload = evaluate_account_nav_coverage(
                account=account,
                nav_rows=nav_rows,
                run_date=run_date,
                now_utc=now_utc,
                calendar=op_calendar,
                held_markets=held_markets,
                account_status=account_status,
                nav_enabled=nav_enabled,
                has_positive_holdings_or_funding=has_funding,
                ledger_entries=op_state['ledger_entries'],
                open_intents=op_state['open_intents'],
                auto_recovery_enabled=auto_enabled,
                schedule_state=live_schedule_state,
                coverage_start_date=cov_start_date,
            )
        return payload, summarize_nav_coverage_for_overview(payload)

    def read(self, action, account=None, **params):
        if account is not None and account not in self.settings.visible_accounts:
            raise ReadError('ACCOUNT_NOT_FOUND')
        try:
            with localcontext() as context:
                context.prec = 80
                with readonly(self.settings.sqlite_db_path) as connection:
                    if account is not None:
                        meta = objects(connection, 'SELECT * FROM accounts WHERE account_id=?', (account,))
                        if not meta:
                            raise ReadError('ACCOUNT_NOT_FOUND')
                    return getattr(self, '_' + action)(connection, account, **params)
        except (sqlite3.Error, OSError):
            raise ReadError('PORTFOLIO_DB_UNAVAILABLE', 503) from None

    def _meta(self, c, account):
        row = objects(c, 'SELECT * FROM accounts WHERE account_id=?', (account,))[0]
        fields = ('account_id display_name account_kind base_currency sync_mode nav_enabled start_year '
                  'online_sync_at_utc manual_snapshot_at_utc status').split()
        result = {key: row.get(key) for key in fields}
        result['account'] = account
        result['nav_enabled'] = bool(result['nav_enabled'])
        for prefix in ('online_sync_at', 'manual_snapshot_at'):
            result[prefix + '_utc'] = timestamp(result[prefix + '_utc'])
            result[prefix + '_bj'] = beijing(result[prefix + '_utc'])
        return result

    def _manual_holdings(self, c, account, include_zero=False):
        meta = self._meta(c, account)
        items = []
        brokers = set()
        for row in objects(c, 'SELECT * FROM holdings WHERE account=? ORDER BY broker,asset_id,record_id', (account,)):
            scope = holding_broker_scope(row.get('broker'))
            if scope == 'non_futu':
                brokers.add(row['broker'])
            qty = holding_decimal(row.get('quantity'))
            if not include_zero and qty is not None and qty == 0:
                continue
            blocked = ('ACCOUNT_ARCHIVED' if meta['status'] != 'active' else
                       'RESERVED_FUTU_ASSET' if str(row.get('asset_id') or '').strip().upper() == 'CNY-FUTU-PENDING' else
                       None)
            if blocked is None:
                try:
                    evaluate_manual_holding_broker_policy(
                        raw_broker=row.get('broker'), manages_cash=False, existing_brokers=(),
                        existing_row_data_source=row.get('data_source'))
                except BrokerPolicyError as exc:
                    blocked = ('FUTU_SYNC' if row.get('data_source') == 'futu_sync' else
                               'FUTU_BROKER_SCOPE' if exc.code == 'AMBIGUOUS_FUTU_BROKER_ALIAS' else exc.code)
            fields = 'record_id broker asset_id asset_name asset_type currency asset_class industry data_source snapshot_as_of row_version contract_multiplier'.split()
            item = {key: row.get(key) for key in fields}
            for key in ('quantity', 'avg_cost'):
                value = holding_decimal(row.get(key))
                item[key] = canonical_holding_number(value) if value is not None else None
            try:
                tags = json.loads(row.get('tag_json') or '[]')
            except (ValueError, TypeError):
                tags = []
            item.update(tag=[v for v in tags if isinstance(v, str)] if isinstance(tags, list) else [],
                        updated_at_utc=timestamp(row.get('updated_at_utc')),
                        updated_at_bj=beijing(row.get('updated_at_utc')),
                        editable_by_manual=blocked is None, readonly_reason=blocked)
            items.append(item)
        for row in objects(c, 'SELECT DISTINCT broker FROM cash_flow WHERE account=?', (account,)):
            if holding_broker_scope(row['broker']) == 'non_futu':
                brokers.add(row['broker'])
        return {'success': True, 'account': account, 'account_status': meta['status'],
                'manual_snapshot_at_bj': meta['manual_snapshot_at_bj'],
                'online_sync_at_bj': meta['online_sync_at_bj'],
                'known_non_futu_brokers': sorted(brokers), 'items': items}

    def _sync(self, c, account):
        meta = self._meta(c, account)
        return {key: value for key, value in meta.items() if key.startswith(('online_sync', 'manual_snapshot'))} | {
            'futu_refresh': self._refresh(account), 'futu_listener': self._listener(account)}

    def _listener(self, account):
        projection = {'mode': self.settings.futu_listener_mode,
                      'enabled': account in self.settings.futu_listener_enabled,
                      'available': False, 'change_version': None, 'has_error': False,
                      'latest_result': None, 'blocked': False}
        try:
            with readonly(self.settings.operation_state_db_path) as c:
                rows = objects(c, 'SELECT state_json FROM futu_deal_listener WHERE account=?', (account,))
                blocked = objects(c, "SELECT 1 FROM futu_refresh_inbox WHERE source='om_durable' AND state!='completed' LIMIT 1")
            state = detail_json(rows[0]['state_json']) if rows else {}
            projection.update(available=True, change_version=state.get('change_version'),
                              has_error=self.settings.futu_listener_mode == 'active' and (
                                  bool(state.get('fault_since') and projection['enabled']) or bool(blocked)),
                              blocked=bool(blocked and self.settings.futu_listener_mode == 'active'),
                              latest_result=state.get('latest_result'))
        except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
            pass
        return projection

    def _refresh(self, account):
        fallback = {'available': False, 'status': 'unavailable', 'pending_count': 0,
                    'running_count': 0, 'has_error': False, 'latest_error': None}
        try:
            with readonly(self.settings.operation_state_db_path) as c:
                rows = objects(c, "SELECT state,attempt_count,last_error,result_json,updated_at,next_attempt_at "
                                  "FROM futu_refresh_inbox WHERE account=? AND state IN ('pending','running')", (account,))
            errors = []
            for row in rows:
                raw_attempts = row['attempt_count']
                attempts = 0 if raw_attempts is None else int(str(raw_attempts))
                row['attempt_count'] = max(0, attempts)
                result = detail_json(row['result_json']) or {}
                retry = attempts > (1 if row['state'] == 'running' else 0)
                if (row['last_error'] or '').strip() or retry or result.get('success') is False:
                    errors.append(row)
            counts = Counter(r['state'] for r in rows)
            latest = max(errors, key=lambda r: utc(r['updated_at'], naive_tz=BEIJING) or utc('1970-01-01T00:00:00Z')) if errors else None
            return {'available': True, 'status': 'error' if errors else 'syncing' if rows else 'ok',
                    'pending_count': counts['pending'], 'running_count': counts['running'],
                    'has_error': bool(errors), 'latest_error': None if latest is None else {
                        'state': latest['state'], 'attempt_count': latest['attempt_count'],
                        'updated_at_utc': timestamp(latest['updated_at'], naive_tz=BEIJING), 'updated_at_bj': beijing(latest['updated_at'], naive_tz=BEIJING),
                        'next_attempt_at_utc': timestamp(latest['next_attempt_at'], naive_tz=BEIJING),
                        'reason_summary': '最近一次刷新未完成，系统将自动重试。'}}
        except (sqlite3.Error, OSError, TypeError, ValueError, AttributeError):
            return fallback

    def _accounts(self, c, _):
        existing = {r['account_id'] for r in objects(c, 'SELECT account_id FROM accounts')}
        items = []
        for account in self.settings.visible_accounts:
            if account in existing:
                item = self._meta(c, account)
                nav = objects(c, 'SELECT date FROM nav_history WHERE account=? ORDER BY date DESC LIMIT 1', (account,))
                item.update(latest_nav_date=nav[0]['date'] if nav else None,
                            latest_snapshot_as_of=self._snapshots(c, account)['latest_as_of'],
                            quality_summary=self._quality_summary(c, account), sync_status=self._sync(c, account))
                items.append(item)
        return {'success': True, 'composite_nav_supported': False,
                'default_account': self.settings.default_account, 'accounts': items}

    def _navs(self, c, account):
        from src.domain.nav.exchange_calendar import StaticExchangeCalendar

        static_cal = StaticExchangeCalendar()
        records = objects(c, 'SELECT * FROM nav_history WHERE account=? ORDER BY date ASC', (account,))
        previous = None
        previous_record = None
        snapshots = {r['as_of'] for r in objects(c, 'SELECT as_of FROM holdings_snapshot WHERE account=?', (account,))}
        for record in records:
            details = detail_json(record.get('details_json')) or {}
            record['details'] = details
            gap_cal = details.get('gap_calendar')
            cal_hint = bool(
                details.get('calendar_verified') is True
                or details.get('trading_calendar_verified') is True
                or (isinstance(gap_cal, dict) and gap_cal.get('all_intermediate_closed') is True)
            )
            record['gap_meta'] = gap(previous, record['date'], calendar_verified_hint=cal_hint, calendar=static_cal)
            record['metric_null_reasons'] = {}
            for field in NAV_FIELDS:
                record[field] = number(record.get(field))
                if record[field] is None:
                    code = 'VALUE_UNAVAILABLE'
                    if field == 'pnl':
                        code = {'first_record': 'FIRST_NAV_RECORD', 'continuous': 'PNL_NULL_IN_RECORD',
                                'weekend_bridge': 'NON_CONSECUTIVE_WEEKEND',
                                'holiday_bridge': 'NON_CONSECUTIVE_HOLIDAY',
                                'weekday_gap': 'NON_CONSECUTIVE_WEEKDAY_GAP'}[record['gap_meta']['gap_type']]
                    elif field.startswith('mtd_'):
                        code = 'MISSING_PRIOR_MONTH_ANCHOR'
                    elif field.startswith('ytd_'):
                        code = 'MISSING_PRIOR_YEAR_ANCHOR'
                    record['metric_null_reasons'][field] = reason(code, {
                        'FIRST_NAV_RECORD': '首日无前日基准',
                        'PNL_NULL_IN_RECORD': '当日盈亏暂无记录',
                        'NON_CONSECUTIVE_WEEKEND': '跨周末，暂无单日盈亏',
                        'NON_CONSECUTIVE_HOLIDAY': '跨休市日，暂无单日盈亏',
                        'NON_CONSECUTIVE_WEEKDAY_GAP': '间隔包含工作日，可能休市或缺少记录',
                        'MISSING_PRIOR_MONTH_ANCHOR': '缺少上月末基准净值',
                        'MISSING_PRIOR_YEAR_ANCHOR': '缺少上年末基准净值',
                    }.get(code, '暂无可靠数据'))
                    if code == 'NON_CONSECUTIVE_WEEKDAY_GAP':
                        record['metric_null_reasons'][field].update(gap_dates=record['gap_meta']['gap_dates'], calendar_verified=False)
            # Unit-NAV daily % change across adjacent valid trading days (bridges weekends & verified holidays;
            # strictly None on first day, anomalous gap, or unverified calendar).
            curr_nav = dec(record.get('nav'))
            prev_nav = dec(previous_record.get('nav')) if previous_record is not None else None
            if previous_record is None:
                record['daily_nav_change'] = None
                record['metric_null_reasons']['daily_nav_change'] = reason('FIRST_NAV_RECORD', '首日无前日基准')
            elif record['gap_meta']['is_anomalous_gap']:
                record['daily_nav_change'] = None
                record['metric_null_reasons']['daily_nav_change'] = reason('NON_CONSECUTIVE_WEEKDAY_GAP', '间隔包含工作日，可能休市或缺少记录')
            elif not record['gap_meta'].get('calendar_verified'):
                record['daily_nav_change'] = None
                record['metric_null_reasons']['daily_nav_change'] = reason('CALENDAR_UNVERIFIED', '交易日历暂未核实')
            elif curr_nav is not None and curr_nav > 0 and prev_nav is not None and prev_nav > 0:
                record['daily_nav_change'] = number((curr_nav / prev_nav) - Decimal(1), 6)
            else:
                record['daily_nav_change'] = None
                record['metric_null_reasons']['daily_nav_change'] = reason('VALUE_UNAVAILABLE', '暂无可靠数据')
            finality = details.get('finality') if isinstance(details.get('finality'), dict) else {}
            record['finality_status'] = finality.get('status', 'unknown')
            record['has_holdings_snapshot'] = record['date'] in snapshots
            previous = record['date']
            previous_record = record
        return records

    def _reference(self, record, source=True):
        if not record:
            return None
        finality = record['details'].get('finality') if isinstance(record['details'].get('finality'), dict) else {}
        candidates = [(finality.get('valuation_as_of'), BEIJING)]
        if source:
            candidates.append((record.get('source_updated_at'), BEIJING))
        candidates.append((record.get('updated_at_utc'), None))
        for value, naive_tz in candidates:
            parsed = utc(value, naive_tz=naive_tz)
            if parsed is not None:
                return parsed
        return None

    def _post_update(self, c, account, reference):
        times = [utc(r['updated_at_utc']) for r in objects(c, 'SELECT updated_at_utc FROM holdings WHERE account=?', (account,))]
        times.extend(utc(r['manual_snapshot_at_utc']) for r in objects(c, 'SELECT manual_snapshot_at_utc FROM accounts WHERE account_id=?', (account,)))
        latest = max((t for t in times if t), default=None)
        detected = bool(latest and utc(reference) and latest > utc(reference))
        return {'detected': detected, 'holdings_changed_after_snapshot': detected,
                'latest_holdings_updated_at_utc': timestamp(latest), 'latest_holdings_updated_at_bj': beijing(latest),
                'snapshot_reference_at_utc': timestamp(reference), 'snapshot_reference_at_bj': beijing(reference),
                'message': '持仓已在快照后更新；此处展示已保存的最新快照。' if detected else None}

    def _snapshots(self, c, account):
        counts = Counter(r['as_of'] for r in objects(c, 'SELECT as_of FROM holdings_snapshot WHERE account=?', (account,)))
        return {'success': True, 'account': account, 'latest_as_of': max(counts, default=None),
                'snapshots': [{'as_of': day, 'row_count': counts[day]} for day in sorted(counts, reverse=True)]}

    def _holdings(self, c, account, as_of=None):
        latest = self._snapshots(c, account)['latest_as_of']
        chosen = as_of or latest
        rows = objects(c, '''SELECT s.*,h.asset_type,h.asset_class,h.industry,h.data_source,
            h.record_id AS holding_record_id,h.row_version AS holding_row_version,h.quantity AS live_quantity
            FROM holdings_snapshot s
            LEFT JOIN holdings h ON h.account=s.account AND h.broker=s.broker AND h.asset_id=s.asset_id
            WHERE s.account=? AND s.as_of=?''', (account, chosen)) if chosen else []
        if as_of and not rows:
            raise ReadError('SNAPSHOT_NOT_FOUND')
        navs = self._navs(c, account)
        latest_nav_date = navs[-1]['date'] if navs else None
        nav = next((r for r in navs if r['date'] == chosen), None)
        total = dec(nav['total_value']) if nav else None
        priced = sum((dec(r['market_value_cny']) for r in rows if dec(r['market_value_cny']) is not None), ZERO)
        unpriced = sum(dec(r['market_value_cny']) is None for r in rows)
        denominator = total if total is not None and total > 0 else priced if not unpriced and priced > 0 else None
        # Recover historical asset_type from holding_audit_log for deleted snapshot rows (e.g. non-'-MMF' MMFs)
        deleted_types = {}
        if any(r.get('asset_type') is None for r in rows):
            try:
                for audit in objects(
                    c,
                    "SELECT before_json, after_json FROM holding_audit_log WHERE account=? AND entity_type='holding' ORDER BY created_at_utc ASC",
                    (account,),
                ):
                    for raw_j in (audit.get('before_json'), audit.get('after_json')):
                        parsed = detail_json(raw_j)
                        if parsed and parsed.get('asset_id') and parsed.get('asset_type'):
                            k = (str(parsed.get('broker') or ''), str(parsed['asset_id']).strip().upper())
                            deleted_types[k] = parsed['asset_type']
            except sqlite3.Error:
                pass
        for row in rows:
            if row.get('asset_type') is None:
                inferred_hist = deleted_types.get((str(row.get('broker') or ''), str(row['asset_id']).strip().upper()))
                if inferred_hist:
                    row['asset_type'] = inferred_hist
            row['normalized_category'] = category(row)
            row['metadata_source'] = 'holdings_join' if row['asset_type'] else 'inferred'
            row['quantity_applicable'] = row['normalized_category'] not in ('cash', 'mmf', 'pending_asset')
            for field in ('quantity', 'avg_cost', 'price', 'cny_price', 'market_value_cny'):
                row[field] = number(row.get(field))
            row['weight'] = number(dec(row['market_value_cny']) / denominator, 6) if row['market_value_cny'] is not None and denominator else None
            row['valuation_status'] = 'priced' if row['market_value_cny'] is not None else 'unpriced'
            row['metric_null_reasons'] = {} if row['market_value_cny'] is not None else {'market_value_cny': reason('UNPRICED_ASSET')}
        merged = []
        groups = defaultdict(list)
        for row in rows:
            groups['CASH+MMF' if group_category(row) == 'cash_and_mmf' else row['asset_id'].strip().upper()].append(row)
        for asset, members in groups.items():
            valid = all(r['market_value_cny'] is not None for r in members)
            value = sum((dec(r['market_value_cny']) for r in members), ZERO) if valid else None
            cash = asset == 'CASH+MMF'
            currencies = {r['currency'] for r in members}
            classes = {r['asset_class'] for r in members if r.get('asset_class')}
            sources = {r['data_source'] for r in members if r.get('data_source')}
            quantity_applicable = not cash and members[0]['normalized_category'] != 'pending_asset' and len(currencies) == 1
            merged.append({'asset_id': asset, 'asset_name': '现金及货基' if cash else members[0]['asset_name'],
                           'normalized_category': 'cash_and_mmf' if cash else members[0]['normalized_category'],
                           'asset_class': next(iter(classes)) if len(classes) == 1 else ('现金' if cash else None),
                           'data_source': next(iter(sources)) if len(sources) == 1 else ('mixed' if len(sources) > 1 else None),
                           'brokers': sorted({r['broker'] for r in members}), 'broker_display': '多券商汇总',
                           'quantity': number(sum((dec(r['quantity']) for r in members), ZERO)) if quantity_applicable else None,
                           'quantity_applicable': quantity_applicable,
                           'contract_multiplier': members[0].get('contract_multiplier') if not cash else None,
                           'currency': next(iter(currencies)) if len(currencies) == 1 and not cash else 'MIXED',
                           'market_value_cny': number(value), 'weight': number(value / denominator, 6) if value is not None and denominator else None,
                           'valuation_status': 'priced' if valid else 'unpriced', 'unpriced_count': sum(r['market_value_cny'] is None for r in members),
                           'constituent_count': len(members)})
        def sort(r):
            return (r['market_value_cny'] is None, -(dec(r['market_value_cny']) or ZERO), r['asset_id'])
        post = self._post_update(c, account, self._reference(nav, False))
        return {'success': True, 'account': account, 'as_of': chosen, 'latest_as_of': latest,
                'latest_nav_date': latest_nav_date,
                'is_latest_snapshot': chosen is not None and chosen == latest,
                'snapshot_valuation_as_of_bj': beijing(self._reference(nav)), 'nav_total_value': number(total),
                'snapshot_priced_total_cny': number(priced) if rows else None,
                'weight_denominator_source': 'nav_total_value' if denominator is total and total is not None else 'snapshot_priced_total_cny' if denominator else None,
                'unpriced_count': unpriced, 'post_snapshot_holdings_update': post,
                'holdings_changed_after_snapshot': post['detected'], 'sync_status': self._sync(c, account),
                'detail_rows': sorted(rows, key=sort), 'merged_rows': sorted(merged, key=sort)}

    def _allocation(self, holdings, total):
        rows = holdings['detail_rows']
        def grouped(key):
            groups = defaultdict(list)
            for row in rows:
                groups[key(row)].append(row)
            result = []
            for name, members in groups.items():
                unpriced = sum(r['market_value_cny'] is None for r in members)
                value = sum((dec(r['market_value_cny']) for r in members), ZERO) if not unpriced else None
                result.append({'category': name, 'label': LABELS.get(name, name), 'broker': name,
                               'market_value_cny': number(value), 'weight': number(value/total, 6) if value is not None and total and total > 0 else None,
                               'unpriced_count': unpriced})
            return result
        # Top 10: exclude cash, MMF, and in-transit assets FIRST, then rank cross-broker merged
        # investment holdings descending by market value (denominator = total net assets).
        excluded_top10 = {'cash', 'mmf', 'cash_and_mmf', 'pending_asset'}
        priced_merged = [
            r for r in holdings['merged_rows']
            if r.get('market_value_cny') is not None
            and r.get('normalized_category') not in excluded_top10
            and str(r.get('asset_id') or '').upper() not in {'CASH+MMF', 'CNY-FUTU-PENDING'}
        ]
        priced_merged.sort(key=lambda r: (-dec(r['market_value_cny']), r['asset_id']))
        top_holdings = [
            {
                'asset_id': r['asset_id'],
                'asset_name': r['asset_name'],
                'normalized_category': r['normalized_category'],
                'asset_class': r.get('asset_class'),
                'brokers': r.get('brokers') or [],
                'market_value_cny': r['market_value_cny'],
                'weight': number(dec(r['market_value_cny']) / total, 6) if total and total > 0 else None,
            }
            for r in priced_merged[:10]
        ]
        return {'source': 'holdings_snapshot', 'as_of': holdings['as_of'], 'unsplit_non_cash': False,
                'total_value': number(total), 'by_category': grouped(group_category),
                'by_broker': grouped(lambda r: r['broker']), 'top_holdings': top_holdings}

    def _fx_confirmations_by_record(self):
        result = {}
        try:
            with readonly(self.settings.operation_state_db_path) as op_c:
                rows = objects(
                    op_c,
                    'SELECT record_id, exchange_rate, exchange_rate_date, exchange_rate_source, '
                    'exchange_rate_evidence_type, confirmation_json, confirmed_at '
                    'FROM cash_flow_fx_confirmations ORDER BY confirmed_at ASC, rowid ASC',
                )
            for row in rows:
                meta = detail_json(row.get('confirmation_json')) or {}
                result[row['record_id']] = {
                    'exchange_rate': row.get('exchange_rate'),
                    'fx_source': row.get('exchange_rate_source'),
                    'fx_evidence_type': row.get('exchange_rate_evidence_type'),
                    'fx_quote_date': meta.get('quote_date') or row.get('exchange_rate_date'),
                    'fx_flow_date': meta.get('flow_date'),
                    'fx_fetched_at': meta.get('fetched_at') or row.get('confirmed_at'),
                    'fx_used_prior_quote_date': bool(meta.get('used_prior_quote_date', False)),
                }
        except (sqlite3.Error, OSError, ValueError, TypeError):
            pass
        return result

    def _nav_blockers(self, c, account):
        pending_fx_rows = objects(
            c,
            'SELECT record_id FROM cash_flow WHERE account=? AND (flow_type IS NULL OR exchange_rate IS NULL OR cny_amount IS NULL)',
            (account,),
        )
        pending_fx_ids = {r['record_id'] for r in pending_fx_rows}
        pending_fx_count = len(pending_fx_ids)
        # Also detect completed foreign-currency rows missing or mismatched with FX confirmation
        fx_gap_count = 0
        foreign_completed = objects(
            c,
            "SELECT record_id, flow_date, exchange_rate FROM cash_flow WHERE account=? AND UPPER(currency) != 'CNY' AND flow_type IS NOT NULL AND exchange_rate IS NOT NULL AND cny_amount IS NOT NULL",
            (account,),
        )
        if foreign_completed:
            fx_meta_map = self._fx_confirmations_by_record()
            for frow in foreign_completed:
                meta = fx_meta_map.get(frow['record_id'])
                if not meta:
                    fx_gap_count += 1
                    continue
                rate_ok = meta.get('exchange_rate') is not None and dec(meta.get('exchange_rate')) == dec(frow['exchange_rate'])
                date_ok = (
                    meta.get('fx_flow_date') == frow['flow_date']
                    or (meta.get('fx_flow_date') is None and meta.get('fx_quote_date') == frow['flow_date'])
                )
                if not (rate_ok and date_ok):
                    fx_gap_count += 1
        pending_effect_count = 0
        effects_available = False
        today_bj_iso = datetime.now(BEIJING).date().isoformat()
        try:
            with readonly(self.settings.effects_db_path) as effects_c:
                latest_by_key = {}
                prev_applied_account = {}
                for row in objects(
                    effects_c,
                    'SELECT effect_kind, record_id, account, state, source_json, targets_json, version '
                    'FROM cash_flow_effects ORDER BY version ASC',
                ):
                    key = (row['effect_kind'], row['record_id'])
                    src = detail_json(row.get('source_json')) or {}
                    if row['state'] in {'applied', 'record_only'}:
                        prev_acct = str(src.get('account') or row.get('account') or '')
                        if prev_acct:
                            prev_applied_account[key] = prev_acct
                    latest_by_key[key] = (row, src)
                for key, (row, src) in latest_by_key.items():
                    st = str(row.get('state') or '')
                    if st in {'applied', 'record_only'} or st.startswith('superseded'):
                        continue
                    touched = {str(row.get('account') or ''), str(src.get('account') or '')}
                    if key in prev_applied_account:
                        touched.add(prev_applied_account[key])
                    raw_targets = row.get('targets_json')
                    if raw_targets:
                        try:
                            parsed_targets = json.loads(raw_targets)
                            if isinstance(parsed_targets, list):
                                for t in parsed_targets:
                                    if isinstance(t, dict) and t.get('account'):
                                        touched.add(str(t['account']))
                        except (ValueError, TypeError):
                            pass
                    if account not in touched:
                        continue
                    # Future-dated scheduled effects do not block today's NAV
                    flow_date_str = str(src.get('flow_date') or '')[:10]
                    if st == 'scheduled' and len(flow_date_str) == 10 and flow_date_str > today_bj_iso:
                        continue
                    # Do NOT double-count a pending_fx record that scan() also marked blocked
                    if row['effect_kind'] == 'cash_flow' and row['record_id'] in pending_fx_ids and st == 'blocked':
                        continue
                    pending_effect_count += 1
                effects_available = True
        except (sqlite3.Error, OSError, ValueError, TypeError):
            effects_available = False
        total = pending_fx_count + fx_gap_count + pending_effect_count
        return {
            'account': account,
            'pending_fx_count': pending_fx_count,
            'fx_gap_count': fx_gap_count,
            'pending_effect_count': pending_effect_count,
            'total_blocker_count': total,
            'nav_paused': total > 0,
            'effects_available': effects_available,
        }

    def _overview(self, c, account):
        records = self._navs(c, account)
        latest = records[-1] if records else None
        meta = self._meta(c, account)
        sync = self._sync(c, account)
        reference = self._reference(latest)
        latest_finality = (
            latest['details'].get('finality')
            if latest and isinstance(latest['details'].get('finality'), dict)
            else {}
        )
        context = {'nav_date': latest['date'] if latest else None, 'valuation_as_of_utc': timestamp(reference),
                   'valuation_as_of_bj': beijing(reference), 'finality_status': latest['finality_status'] if latest else None,
                   'run_id': latest_finality.get('run_id') if latest else None,
                   'writer': latest_finality.get('writer') if latest else None, **sync}
        allocation = None
        projected = None
        if latest:
            details = detail_json(latest.get('details_json'))
            projected = {key: latest[key] for key in ['date', *NAV_FIELDS, 'daily_nav_change']}
            reasons = latest['metric_null_reasons']
            valid = [r for r in records if dec(r['nav']) is not None and dec(r['nav']) > 0]
            start = meta['start_year']
            anchors = [r for r in valid if r['date'] <= f'{start-1}-12-31'] if start else valid[:1] if len(valid) >= 2 else []
            anchor = anchors[-1] if anchors else None
            if anchor and latest['date'] > anchor['date'] and (not start or latest['date'] >= f'{start}-01-01') and dec(latest['nav']) is not None and dec(latest['nav']) > 0:
                ratio = dec(latest['nav'])/dec(anchor['nav'])
                days = (date.fromisoformat(latest['date'])-date.fromisoformat(anchor['date'])).days
                projected['cumulative_nav_change'] = number(ratio-1, 6)
                projected['cagr_pct'] = number((ratio ** (Decimal('365.25')/days)-1)*100, 2)
            else:
                for key in ('cumulative_nav_change', 'cagr_pct'):
                    projected[key] = None
                    reasons[key] = reason('MISSING_INCEPTION_ANCHOR')
            initial = dec((details or {}).get('initial_value'))
            projected['cumulative_appreciation'] = number(details.get('cumulative_appreciation'), 2) if initial is not None and initial > 0 else None
            if projected['cumulative_appreciation'] is None:
                reasons['cumulative_appreciation'] = reason('MISSING_INITIAL_VALUE_ANCHOR')
            snapshots = self._snapshots(c, account)['snapshots']
            total_val = dec(latest['total_value'])
            if any(r['as_of'] == latest['date'] for r in snapshots):
                allocation = self._allocation(self._holdings(c, account, latest['date']), total_val)
                for field, kind in (('option_net_value', 'option'), ('pending_asset_value', 'pending_asset')):
                    matches = [r['market_value_cny'] for r in allocation['by_category'] if r['category'] == kind]
                    projected[field] = matches[0] if matches else '0.00'
                # Unconditionally align KPI cash_value / cash_weight with by_category[cash_and_mmf]
                cash_cat = next((r for r in allocation['by_category'] if r['category'] == 'cash_and_mmf'), None)
                if cash_cat is not None:
                    projected['cash_value'] = cash_cat['market_value_cny']
                    projected['cash_weight'] = cash_cat['weight']
                else:
                    projected['cash_value'] = '0.00'
                    projected['cash_weight'] = '0.000000' if total_val and total_val > 0 else None
                pend_cat = next((r for r in allocation['by_category'] if r['category'] == 'pending_asset'), None)
                projected['pending_asset_weight'] = pend_cat['weight'] if pend_cat is not None else ('0.000000' if total_val and total_val > 0 else None)
            else:
                raw_opts = (details or {}).get('options')
                options = raw_opts if isinstance(raw_opts, dict) else {}
                option = dec(options.get('net_value_cny_exact', options.get('net_value_cny', '0.00'))) if details is not None else None
                pending = dec(details.get('pending_asset_value_cny_exact', details.get('pending_asset_value_cny', '0.00'))) if details is not None else None
                projected.update(option_net_value=number(option), pending_asset_value=number(pending))
                cash, stock, fund = (dec(latest[k]) for k in ('cash_value', 'stock_value', 'fund_value'))
                split = details is not None and all(v is not None for v in (stock, fund, option, pending))
                values = {'cash_and_mmf': cash}
                if split:
                    equity = dec(options.get('equity_value_cny_exact'))
                    values.update(equity=equity if equity is not None else stock-fund-option-pending,
                                  fund=fund, option=option, pending_asset=pending)
                else:
                    values['non_cash_other'] = stock
                total = total_val
                projected['cash_value'] = number(cash)
                projected['cash_weight'] = number(cash / total, 6) if cash is not None and total and total > 0 else None
                projected['pending_asset_weight'] = number(pending / total, 6) if pending is not None and total and total > 0 else None
                allocation = {'source': 'nav_history', 'as_of': latest['date'], 'total_value': number(total),
                              'unsplit_non_cash': not split, 'by_broker': [], 'top_holdings': [], 'by_category': [
                                  {'category': k, 'label': LABELS[k], 'market_value_cny': number(v),
                                   'weight': number(v/total, 6) if v is not None and total and total > 0 else None,
                                   'unpriced_count': 0} for k, v in values.items()]}
            for key in ('option_net_value', 'pending_asset_value'):
                if projected[key] is None:
                    reasons[key] = reason('VALUATION_BREAKDOWN_UNAVAILABLE')
        post = self._post_update(c, account, self._reference(latest, False))
        _, nav_coverage_summary = self._nav_coverage(c, account, records=records, meta=meta)
        return {'success': True, 'composite_nav_supported': False, 'account': meta,
                'snapshot_context': context | {'holdings_as_of': self._snapshots(c, account)['latest_as_of']}, 'sync_status': sync, 'latest_nav': projected,
                'gap_meta': latest['gap_meta'] if latest else None,
                'metric_null_reasons': latest['metric_null_reasons'] if latest else {},
                'allocation_breakdown': allocation, 'post_snapshot_holdings_update': post,
                'holdings_changed_after_snapshot': post['detected'], 'quality_summary': self._quality_summary(c, account),
                'nav_blockers': self._nav_blockers(c, account),
                'nav_coverage_summary': nav_coverage_summary}

    def _nav_history(self, c, account, range='ytd', include_full_table=True, start_date=None, end_date=None):
        records = self._navs(c, account)
        latest = date.fromisoformat(records[-1]['date']) if records else date.today()
        start = end = None
        if range == 'custom':
            start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
        elif range == 'ytd':
            start = date(latest.year, 1, 1)
        elif range != 'all':
            start = latest - timedelta(days={'1m': 30, '3m': 90, '1y': 365}[range])
        anchors = [r for r in records if start and date.fromisoformat(r['date']) < start
                   and dec(r['nav']) is not None and dec(r['nav']) > 0
                   and (range != 'ytd' or date.fromisoformat(r['date']).year == latest.year-1)]
        fallback = range == 'ytd' and not anchors
        selected = records if fallback or range == 'all' else [r for r in records if date.fromisoformat(r['date']) >= start
                and (end is None or date.fromisoformat(r['date']) <= end)]
        valid = [r for r in selected if dec(r['nav']) is not None and dec(r['nav']) > 0]
        anchor = anchors[-1] if anchors else valid[0] if valid else None
        if range == 'custom' and not valid:
            anchor = None
        series = []
        for r in selected:
            series.append({k: r[k] for k in ('date', 'nav', 'total_value', 'pnl', 'cash_flow', 'daily_nav_change')} | r['gap_meta'] | {
                'period_return_pct': number((dec(r['nav'])/dec(anchor['nav'])-1)*100, 4) if anchor and dec(r['nav']) is not None and (len(selected) > 1 or r['date'] > anchor['date']) else None})
        fields = ['date', *NAV_FIELDS, 'daily_nav_change', 'finality_status', 'has_holdings_snapshot', 'gap_meta', 'metric_null_reasons']
        nav_coverage, _ = self._nav_coverage(c, account, records=records)
        return {'success': True, 'composite_nav_supported': False, 'account': account,
                'start_date': start_date, 'end_date': end_date,
                'requested_range': range, 'effective_range': 'all' if fallback else range,
                'range_fallback_reason': 'MISSING_PRIOR_YEAR_ANCHOR' if fallback else None,
                'anchor': {'date': anchor['date'], 'nav': anchor['nav']} if anchor else None, 'series': series,
                'table_rows': [{k: r[k] for k in fields} for r in reversed(records)] if include_full_table else None,
                'nav_coverage': nav_coverage}

    def _cash_flows(self, c, account, year=None, flow_type=None):
        rows = objects(c, 'SELECT * FROM cash_flow WHERE account=?', (account,))
        years = sorted({int(r['flow_date'][:4]) for r in rows}, reverse=True)
        pending_fx_ids = {
            r['record_id'] for r in rows
            if any(r[k] is None for k in ('flow_type', 'exchange_rate', 'cny_amount'))
        }
        effects = {}
        versions_by_record = defaultdict(list)
        active = c.execute("SELECT status FROM accounts WHERE account_id=?", (account,)).fetchone()[0] == "active"
        available = False
        try:
            with readonly(self.settings.effects_db_path) as effects_c:
                previous_by_record = {}
                last_non_deleted_signed = {}
                last_non_deleted_remark = {}
                for effect in objects(effects_c, "SELECT * FROM cash_flow_effects WHERE account=? AND effect_kind='cash_flow' ORDER BY version ASC", (account,)):
                    source = {}
                    inputs = {'requires_external_action': False, 'requires_futu_posting': False, 'operation_legs': []}
                    valid_inputs = False
                    previous = previous_by_record.get(effect['record_id'])
                    try:
                        raw_source = json.loads(effect.get('source_json') or '{}')
                        raw_confirmation = json.loads(effect.get('confirmation_json') or '{}')
                        source = effect['source'] = raw_source if isinstance(raw_source, dict) else {}
                        effect['confirmation'] = raw_confirmation if isinstance(raw_confirmation, dict) else {}
                        if not isinstance(raw_source, dict) or not isinstance(raw_confirmation, dict):
                            raise ValueError('invalid effect source or confirmation')
                        inputs = effect_inputs(effect, previous)
                        valid_inputs = True
                    except (ValueError, TypeError):
                        pass
                    versions_by_record[effect['record_id']].append(effect)
                    outcome = effect_outcome(effect, previous=previous)
                    is_deleted = bool(source.get('deleted', False))
                    raw_remark = str(source.get('remark') or '').strip() or None
                    signed_amount = None
                    if not is_deleted:
                        if dec(source.get('signed_amount')) is not None:
                            signed_amount = number(source.get('signed_amount'))
                            last_non_deleted_signed[effect['record_id']] = signed_amount
                        if raw_remark is not None:
                            last_non_deleted_remark[effect['record_id']] = raw_remark
                        remark = raw_remark
                    else:
                        prev_source = (previous or {}).get('source') or {}
                        prev_signed = dec(prev_source.get('signed_amount'))
                        if prev_signed is not None and prev_signed != ZERO:
                            signed_amount = number(prev_signed)
                        else:
                            for leg in inputs.get('operation_legs') or ():
                                leg_delta = dec(leg.get('delta'))
                                if leg_delta is not None and leg_delta != ZERO:
                                    signed_amount = number(-leg_delta)
                                    break
                        if signed_amount is None:
                            signed_amount = last_non_deleted_signed.get(effect['record_id'])
                        remark = (
                            raw_remark
                            or (str(prev_source.get('remark') or '').strip() or None)
                            or last_non_deleted_remark.get(effect['record_id'])
                        )
                    signed_dec = dec(signed_amount)
                    effect_flow_type = (
                        'DEPOSIT' if signed_dec is not None and signed_dec > ZERO
                        else 'WITHDRAW' if signed_dec is not None and signed_dec < ZERO
                        else None
                    )
                    display_amount = number(abs(signed_dec)) if signed_dec is not None else None
                    if valid_inputs and (effect['state'] == 'applied' or managed_futu_posting_terminal(effect)):
                        previous_by_record[effect['record_id']] = effect
                    is_pending_fx_blocked = (
                        effect['record_id'] in pending_fx_ids and effect['state'] == 'blocked'
                    )
                    effects[effect['record_id']] = {
                        **{k: effect[k] for k in ('record_id', 'effect_id', 'state', 'mode')},
                        'account': account,
                        'version': effect.get('version'),
                        'target_source': effect.get('target_source'),
                        **outcome,
                        'updated_at_bj': beijing(effect.get('updated_at'), naive_tz=BEIJING),
                        'broker': source.get('broker'),
                        'currency': source.get('currency'),
                        'flow_date': source.get('flow_date'),
                        'deleted': is_deleted,
                        'signed_amount': signed_amount,
                        'flow_type': effect_flow_type,
                        'display_amount': display_amount,
                        'remark': remark,
                        **inputs,
                        'can_confirm_effect': (
                            active
                            and valid_inputs
                            and not is_pending_fx_blocked
                            and effect['state'] in {'pending', 'blocked', 'previewed', 'stale'}
                        ),
                    }
                available = True
                today_bj = datetime.now(BEIJING).date()
                all_latest_values = list(effects.values())
                for eff_item in all_latest_values:
                    if eff_item.get('requires_futu_posting'):
                        anomalies = detect_futu_posting_anomalies(
                            {
                                'account': account,
                                'record_id': eff_item['record_id'],
                                'broker': eff_item.get('broker'),
                                'currency': eff_item.get('currency'),
                                'flow_date': eff_item.get('flow_date'),
                                'signed_amount': eff_item.get('signed_amount'),
                            },
                            all_latest_values,
                            today=today_bj,
                        )
                        eff_item['futu_anomaly_reasons'] = anomalies
                        eff_item['requires_futu_voucher'] = bool(anomalies)
                    else:
                        eff_item['futu_anomaly_reasons'] = []
                        eff_item['requires_futu_voucher'] = False
        except (sqlite3.Error, OSError, ValueError, TypeError):
            effects = {}
        fx_meta_map = self._fx_confirmations_by_record()
        items = []
        for row in sorted(rows, key=lambda r: (r['flow_date'], r['record_id']), reverse=True):
            pending = row['record_id'] in pending_fx_ids
            if year is not None and int(row['flow_date'][:4]) != year:
                continue
            if flow_type and (pending if flow_type == 'PENDING' else row['flow_type'] == flow_type) is False:
                continue
            item = {k: row[k] for k in ('record_id', 'flow_date', 'broker', 'currency', 'flow_type', 'source', 'remark')}
            item.update({k: number(row[k]) for k in ('amount', 'exchange_rate', 'cny_amount')})
            eff = effects.get(row['record_id'])
            blocked = 'ACCOUNT_ARCHIVED' if not active else ('EFFECT_APPLYING_IN_PROGRESS' if eff and eff['state'] in {'applying', 'compensation_pending'} else None)
            rev_base = deletion_reversal_baseline(versions_by_record.get(row['record_id'], []))
            if rev_base is not None:
                rev_src = rev_base.get('source') or {}
                rev_legs = cash_flow_operations({**rev_src, 'deleted': True, 'signed_amount': '0.00'}, rev_src)
                delete_requires_reversal = any(
                    holding_broker_scope(leg_src.get('broker')) != 'futu' and leg_delta != 0
                    for leg_src, leg_delta in rev_legs
                )
            else:
                delete_requires_reversal = False
            is_cny = str(row.get('currency') or '').upper() == 'CNY'
            raw_fx_meta = fx_meta_map.get(row['record_id']) or {}
            if is_cny:
                fx_source = 'cny_fixed'
                fx_quote_date = None
                fx_flow_date = row['flow_date']
                fx_fetched_at = None
                fx_used_prior = False
                fx_evidence_type = None
            elif pending:
                fx_source = None
                fx_quote_date = None
                fx_flow_date = None
                fx_fetched_at = None
                fx_used_prior = False
                fx_evidence_type = None
            else:
                rate_matches = (
                    raw_fx_meta.get('exchange_rate') is None
                    or dec(raw_fx_meta.get('exchange_rate')) == dec(row['exchange_rate'])
                )
                date_matches = (
                    raw_fx_meta.get('fx_flow_date') is None
                    or raw_fx_meta.get('fx_flow_date') == row['flow_date']
                )
                matched_meta = raw_fx_meta if (raw_fx_meta and rate_matches and date_matches) else {}
                fx_source = matched_meta.get('fx_source')
                fx_quote_date = matched_meta.get('fx_quote_date')
                fx_flow_date = matched_meta.get('fx_flow_date')
                fx_fetched_at = matched_meta.get('fx_fetched_at')
                fx_used_prior = bool(matched_meta.get('fx_used_prior_quote_date', False))
                fx_evidence_type = matched_meta.get('fx_evidence_type')
            item.update(is_pending_reconcile=pending, latest_effect=eff, updated_at_utc=row['updated_at_utc'],
                        can_modify=blocked is None, modify_blocked_reason=blocked,
                        can_confirm_effect=bool(eff and eff['can_confirm_effect'] and not pending),
                        delete_requires_reversal_choice=delete_requires_reversal,
                        fx_source=fx_source,
                        fx_quote_date=fx_quote_date,
                        fx_flow_date=fx_flow_date,
                        fx_fetched_at=fx_fetched_at,
                        fx_used_prior_quote_date=fx_used_prior,
                        fx_evidence_type=fx_evidence_type)
            item['metric_null_reasons'] = {k: reason('PENDING_RECONCILIATION') for k in ('exchange_rate', 'cny_amount') if item[k] is None}
            items.append(item)
        completed = [r for r in items if not r['is_pending_reconcile']]
        deposit = sum((dec(r['cny_amount']) for r in completed if r['flow_type'] == 'DEPOSIT'), ZERO)
        withdraw = sum((dec(r['cny_amount']) for r in completed if r['flow_type'] == 'WITHDRAW'), ZERO)
        pending_effects = [
            e for e in effects.values()
            if e['state'] not in {'applied', 'record_only'}
            and not e['state'].startswith('superseded')
            and not (e['record_id'] in pending_fx_ids and e['state'] == 'blocked')
        ]
        nav_blockers = self._nav_blockers(c, account)
        return {'success': True, 'account': account, 'timezone': 'Asia/Shanghai', 'available_years': years,
                'effects_available': available, 'summary_scope': 'filtered' if year or flow_type else 'all',
                'summary': {'completed_count': len(completed), 'pending_reconcile_count': len(items)-len(completed),
                            'total_deposit_cny': number(deposit), 'total_withdraw_cny': number(withdraw), 'net_cny': number(deposit+withdraw)},
                'known_brokers': sorted({r['broker'] for r in rows if r['broker']} | {r['broker'] for r in objects(c, 'SELECT broker FROM holdings WHERE account=?', (account,)) if r['broker']}),
                'pending_effects': pending_effects,
                'nav_blockers': nav_blockers,
                'items': items}

    def _quality_summary(self, c, account):
        quality = self._quality(c, account)
        summary = quality.get('summary') or {}
        return quality | {
            'dataset_counts': summary.get('dataset_counts', {key: 0 for key in ('trusted', 'partial', 'untrusted', 'unavailable')}),
            'blocking_consumers': summary.get('blocking_consumers', []),
            'incident_count': summary.get('incident_count', 0),
        }

    def _quality(self, c, account):
        base = {'success': True, 'account': account, 'available': False, 'overall_status': 'unavailable',
                'runtime_status': 'unknown', 'datasets': [], 'incidents': [], 'reason_codes': [],
                'observed_at_utc': None, 'observed_at_bj': None, 'last_trusted_at_utc': None,
                'last_trusted_at_bj': None, 'degraded_from_legacy_policy': False}
        try:
            payload = read_quality_artifact(self.settings.data_dir / 'quality' / 'status.v1.json')
            if payload is None:
                return base | {'reason_codes': ['QUALITY_ARTIFACT_MISSING']}
            if not isinstance(payload.get('datasets'), list) or not isinstance(payload.get('incidents', []), list):
                raise ValueError('invalid artifact')
            def scope_filter(rows):
                return [r for r in rows if (r.get('scope') or {}).get('account', account) == account]
            datasets = scope_filter(payload['datasets'])
            incidents = scope_filter(payload.get('incidents', []))
            checks = scope_filter((payload.get('runtime') or {}).get('checks', []))
            if not datasets:
                return base | {'reason_codes': ['ACCOUNT_NOT_IN_QUALITY_ARTIFACT']}
            statuses = {r['status'] for r in checks}
            runtime = 'unknown' if not checks else next((value for key, value in [('fail', 'unhealthy'), ('unknown', 'unknown'), ('warn', 'degraded')] if key in statuses), 'healthy')
            counts = {status: sum(r['status'] == status for r in datasets) for status in ('trusted', 'partial', 'untrusted', 'unavailable')}
            overall = ('untrusted' if counts['untrusted'] or runtime == 'unhealthy' else 'unavailable' if counts['unavailable'] == len(datasets)
                       else 'trusted' if counts['trusted'] == len(datasets) and runtime == 'healthy' else 'partial')
            trusted_times = [utc((r.get('freshness') or {}).get('observed_at_utc') or r.get('as_of_utc')) for r in datasets if r['status'] == 'trusted']
            last = max((t for t in trusted_times if t), default=None)
            projected = [{k: r.get(k) for k in ('dataset_id', 'status', 'reason_codes', 'blocked_consumers')} | {
                'freshness_status': (r.get('freshness') or {}).get('status', 'unknown'),
                'as_of_utc': timestamp(r.get('as_of_utc')), 'as_of_bj': beijing(r.get('as_of_utc'))} for r in datasets]
            incident_keys = ('incident_id fingerprint subject_id state severity reason_code first_seen_at_utc last_seen_at_utc occurrence_count blocked_consumers').split()
            return base | {'available': True, 'overall_status': overall, 'runtime_status': runtime,
                           'producer_version': (payload.get('producer') or {}).get('version'),
                           'policy_version': (payload.get('producer') or {}).get('policy_version'),
                           'degraded_from_legacy_policy': (payload.get('producer') or {}).get('policy_version') != EXACT_COST_POLICY_VERSION,
                           'observed_at_utc': timestamp(payload.get('observed_at_utc')), 'observed_at_bj': beijing(payload.get('observed_at_utc')),
                           'last_trusted_at_utc': timestamp(last), 'last_trusted_at_bj': beijing(last),
                           'summary': {'runtime_status': runtime, 'dataset_counts': counts,
                                       'blocking_consumers': sorted({v for r in datasets for v in r.get('blocked_consumers', [])}),
                                       'incident_count': len(incidents), 'message': '当前投资账户的数据质量状态'},
                           'datasets': projected, 'incidents': [{k: r.get(k) for k in incident_keys} | {'last_seen_at_bj': beijing(r.get('last_seen_at_utc'))} for r in incidents]}
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            return base | {'reason_codes': ['QUALITY_ARTIFACT_INVALID']}
