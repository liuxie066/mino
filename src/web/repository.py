"""Offline, short-lived read-only SQLite projections for Mino."""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal, localcontext
import json
import sqlite3

from src.domain.broker_policy import BrokerPolicyError, evaluate_manual_holding_broker_policy
from src.domain.holding_values import holding_broker_scope, holding_decimal, canonical_holding_number
from src.domain.cash_flow_effect_inputs import effect_inputs, managed_futu_posting_terminal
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
    return 'historical_unknown' if kind is None else 'other'


def group_category(row):
    kind = row['normalized_category']
    return 'cash_and_mmf' if kind in ('cash', 'mmf') else kind


def gap(previous, current):
    missing = []
    if previous:
        day = date.fromisoformat(previous) + timedelta(days=1)
        while day < date.fromisoformat(current):
            if day.weekday() < 5:
                missing.append(day.isoformat())
            day += timedelta(days=1)
    kind = ('first_record' if previous is None else 'weekday_gap' if missing else
            'continuous' if (date.fromisoformat(current)-date.fromisoformat(previous)).days == 1
            else 'weekend_bridge')
    return {'gap_type': kind, 'is_anomalous_gap': bool(missing), 'gap_dates': missing,
            'calendar_verified': False, 'previous_nav_date': previous}


class WebRepository:
    def __init__(self, settings):
        self.settings = settings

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
            'futu_refresh': self._refresh(account)}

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
        records = objects(c, 'SELECT * FROM nav_history WHERE account=? ORDER BY date ASC', (account,))
        previous = None
        snapshots = {r['as_of'] for r in objects(c, 'SELECT as_of FROM holdings_snapshot WHERE account=?', (account,))}
        for record in records:
            details = detail_json(record.get('details_json')) or {}
            record['details'] = details
            record['gap_meta'] = gap(previous, record['date'])
            record['metric_null_reasons'] = {}
            for field in NAV_FIELDS:
                record[field] = number(record.get(field))
                if record[field] is None:
                    code = 'VALUE_UNAVAILABLE'
                    if field == 'pnl':
                        code = {'first_record': 'FIRST_NAV_RECORD', 'continuous': 'PNL_NULL_IN_RECORD',
                                'weekend_bridge': 'NON_CONSECUTIVE_WEEKEND',
                                'weekday_gap': 'NON_CONSECUTIVE_WEEKDAY_GAP'}[record['gap_meta']['gap_type']]
                    elif field.startswith('mtd_'):
                        code = 'MISSING_PRIOR_MONTH_ANCHOR'
                    elif field.startswith('ytd_'):
                        code = 'MISSING_PRIOR_YEAR_ANCHOR'
                    record['metric_null_reasons'][field] = reason(code, {
                        'FIRST_NAV_RECORD': '首日无前日基准',
                        'PNL_NULL_IN_RECORD': '当日盈亏暂无记录',
                        'NON_CONSECUTIVE_WEEKEND': '跨周末，暂无单日盈亏',
                        'NON_CONSECUTIVE_WEEKDAY_GAP': '间隔包含工作日，可能休市或缺少记录',
                        'MISSING_PRIOR_MONTH_ANCHOR': '缺少上月末基准净值',
                        'MISSING_PRIOR_YEAR_ANCHOR': '缺少上年末基准净值',
                    }.get(code, '暂无可靠数据'))
                    if code == 'NON_CONSECUTIVE_WEEKDAY_GAP':
                        record['metric_null_reasons'][field].update(gap_dates=record['gap_meta']['gap_dates'], calendar_verified=False)
            record['finality_status'] = (details.get('finality') or {}).get('status', 'unknown')
            record['has_holdings_snapshot'] = record['date'] in snapshots
            previous = record['date']
        return records

    def _reference(self, record, source=True):
        if not record:
            return None
        candidates = [((record['details'].get('finality') or {}).get('valuation_as_of'), BEIJING)]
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
        rows = objects(c, '''SELECT s.*,h.asset_type,h.asset_class,h.industry FROM holdings_snapshot s
            LEFT JOIN holdings h ON h.account=s.account AND h.broker=s.broker AND h.asset_id=s.asset_id
            WHERE s.account=? AND s.as_of=?''', (account, chosen)) if chosen else []
        if as_of and not rows:
            raise ReadError('SNAPSHOT_NOT_FOUND')
        nav = next((r for r in self._navs(c, account) if r['date'] == chosen), None)
        total = dec(nav['total_value']) if nav else None
        priced = sum((dec(r['market_value_cny']) for r in rows if dec(r['market_value_cny']) is not None), ZERO)
        unpriced = sum(dec(r['market_value_cny']) is None for r in rows)
        denominator = total if total is not None and total > 0 else priced if not unpriced and priced > 0 else None
        for row in rows:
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
            groups['CASH+MMF' if group_category(row) == 'cash_and_mmf' else row['asset_id'].upper()].append(row)
        for asset, members in groups.items():
            valid = all(r['market_value_cny'] is not None for r in members)
            value = sum((dec(r['market_value_cny']) for r in members), ZERO) if valid else None
            cash = asset == 'CASH+MMF'
            currencies = {r['currency'] for r in members}
            quantity_applicable = not cash and members[0]['normalized_category'] != 'pending_asset' and len(currencies) == 1
            merged.append({'asset_id': asset, 'asset_name': '现金及货基（合并）' if cash else members[0]['asset_name'],
                           'normalized_category': 'cash_and_mmf' if cash else members[0]['normalized_category'],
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
        return {'source': 'holdings_snapshot', 'as_of': holdings['as_of'], 'unsplit_non_cash': False,
                'total_value': number(total), 'by_category': grouped(group_category), 'by_broker': grouped(lambda r: r['broker'])}

    def _overview(self, c, account):
        records = self._navs(c, account)
        latest = records[-1] if records else None
        meta = self._meta(c, account)
        sync = self._sync(c, account)
        reference = self._reference(latest)
        context = {'nav_date': latest['date'] if latest else None, 'valuation_as_of_utc': timestamp(reference),
                   'valuation_as_of_bj': beijing(reference), 'finality_status': latest['finality_status'] if latest else None,
                   'run_id': (latest['details'].get('finality') or {}).get('run_id') if latest else None,
                   'writer': (latest['details'].get('finality') or {}).get('writer') if latest else None, **sync}
        allocation = None
        projected = None
        if latest:
            details = detail_json(latest.get('details_json'))
            projected = {key: latest[key] for key in ['date', *NAV_FIELDS]}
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
            if any(r['as_of'] == latest['date'] for r in snapshots):
                allocation = self._allocation(self._holdings(c, account, latest['date']), dec(latest['total_value']))
                for field, kind in (('option_net_value', 'option'), ('pending_asset_value', 'pending_asset')):
                    matches = [r['market_value_cny'] for r in allocation['by_category'] if r['category'] == kind]
                    projected[field] = matches[0] if matches else '0.00'
            else:
                options = (details or {}).get('options') or {}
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
                total = dec(latest['total_value'])
                allocation = {'source': 'nav_history', 'as_of': latest['date'], 'total_value': number(total),
                              'unsplit_non_cash': not split, 'by_broker': [], 'by_category': [
                                  {'category': k, 'label': LABELS[k], 'market_value_cny': number(v),
                                   'weight': number(v/total, 6) if v is not None and total and total > 0 else None,
                                   'unpriced_count': 0} for k, v in values.items()]}
            for key in ('option_net_value', 'pending_asset_value'):
                if projected[key] is None:
                    reasons[key] = reason('VALUATION_BREAKDOWN_UNAVAILABLE')
        post = self._post_update(c, account, self._reference(latest, False))
        return {'success': True, 'composite_nav_supported': False, 'account': meta,
                'snapshot_context': context | {'holdings_as_of': self._snapshots(c, account)['latest_as_of']}, 'sync_status': sync, 'latest_nav': projected,
                'gap_meta': latest['gap_meta'] if latest else None,
                'metric_null_reasons': latest['metric_null_reasons'] if latest else {},
                'allocation_breakdown': allocation, 'post_snapshot_holdings_update': post,
                'holdings_changed_after_snapshot': post['detected'], 'quality_summary': self._quality_summary(c, account)}

    def _nav_history(self, c, account, range='ytd', include_full_table=True):
        records = self._navs(c, account)
        latest = date.fromisoformat(records[-1]['date']) if records else date.today()
        start = None if range == 'all' else date(latest.year, 1, 1) if range == 'ytd' else latest-timedelta(days={'1m': 30, '3m': 90, '1y': 365}[range])
        anchors = [r for r in records if start and date.fromisoformat(r['date']) < start
                   and dec(r['nav']) is not None and dec(r['nav']) > 0
                   and (range != 'ytd' or date.fromisoformat(r['date']).year == latest.year-1)]
        fallback = range == 'ytd' and not anchors
        selected = records if fallback or range == 'all' else [r for r in records if date.fromisoformat(r['date']) >= start]
        valid = [r for r in selected if dec(r['nav']) is not None and dec(r['nav']) > 0]
        anchor = anchors[-1] if anchors else valid[0] if valid else None
        series = []
        for r in selected:
            series.append({k: r[k] for k in ('date', 'nav', 'total_value', 'pnl', 'cash_flow')} | r['gap_meta'] | {
                'period_return_pct': number((dec(r['nav'])/dec(anchor['nav'])-1)*100, 4) if anchor and dec(r['nav']) is not None and (len(selected) > 1 or r['date'] > anchor['date']) else None})
        fields = ['date', *NAV_FIELDS, 'finality_status', 'has_holdings_snapshot', 'gap_meta', 'metric_null_reasons']
        return {'success': True, 'composite_nav_supported': False, 'account': account,
                'requested_range': range, 'effective_range': 'all' if fallback else range,
                'range_fallback_reason': 'MISSING_PRIOR_YEAR_ANCHOR' if fallback else None,
                'anchor': {'date': anchor['date'], 'nav': anchor['nav']} if anchor else None, 'series': series,
                'table_rows': [{k: r[k] for k in fields} for r in reversed(records)] if include_full_table else None}

    def _cash_flows(self, c, account, year=None, flow_type=None):
        rows = objects(c, 'SELECT * FROM cash_flow WHERE account=?', (account,))
        years = sorted({int(r['flow_date'][:4]) for r in rows}, reverse=True)
        effects = {}
        active = c.execute("SELECT status FROM accounts WHERE account_id=?", (account,)).fetchone()[0] == "active"
        available = False
        try:
            with readonly(self.settings.effects_db_path) as effects_c:
                previous_by_record = {}
                for effect in objects(effects_c, "SELECT * FROM cash_flow_effects WHERE account=? AND effect_kind='cash_flow' ORDER BY version ASC", (account,)):
                    source = {}
                    inputs = {'requires_external_action': False, 'requires_futu_posting': False, 'operation_legs': []}
                    valid_inputs = False
                    try:
                        raw_source = json.loads(effect.get('source_json') or '{}')
                        raw_confirmation = json.loads(effect.get('confirmation_json') or '{}')
                        source = effect['source'] = raw_source if isinstance(raw_source, dict) else {}
                        effect['confirmation'] = raw_confirmation if isinstance(raw_confirmation, dict) else {}
                        if not isinstance(raw_source, dict) or not isinstance(raw_confirmation, dict):
                            raise ValueError('invalid effect source or confirmation')
                        inputs = effect_inputs(effect, previous_by_record.get(effect['record_id']))
                        valid_inputs = True
                    except (ValueError, TypeError):
                        pass
                    if valid_inputs and (effect['state'] == 'applied' or managed_futu_posting_terminal(effect)):
                        previous_by_record[effect['record_id']] = effect
                    effects[effect['record_id']] = {**{k: effect[k] for k in ('record_id', 'effect_id', 'state', 'mode')},
                        'broker': source.get('broker'), 'currency': source.get('currency'),
                        'flow_date': source.get('flow_date'), 'deleted': source.get('deleted', False),
                        **inputs, 'can_confirm_effect': active and valid_inputs and effect['state'] in {'pending', 'blocked', 'previewed', 'stale'}}
                available = True
        except (sqlite3.Error, OSError, ValueError, TypeError):
            effects = {}
        items = []
        for row in sorted(rows, key=lambda r: (r['flow_date'], r['record_id']), reverse=True):
            pending = any(row[k] is None for k in ('flow_type', 'exchange_rate', 'cny_amount'))
            if year is not None and int(row['flow_date'][:4]) != year:
                continue
            if flow_type and (pending if flow_type == 'PENDING' else row['flow_type'] == flow_type) is False:
                continue
            item = {k: row[k] for k in ('record_id', 'flow_date', 'broker', 'currency', 'flow_type', 'source', 'remark')}
            item.update({k: number(row[k]) for k in ('amount', 'exchange_rate', 'cny_amount')})
            eff = effects.get(row['record_id'])
            blocked = 'ACCOUNT_ARCHIVED' if not active else ('EFFECT_APPLYING_IN_PROGRESS' if eff and eff['state'] in {'applying', 'compensation_pending'} else None)
            item.update(is_pending_reconcile=pending, latest_effect=eff, updated_at_utc=row['updated_at_utc'],
                        can_modify=blocked is None, modify_blocked_reason=blocked,
                        can_confirm_effect=bool(eff and eff['can_confirm_effect']))
            item['metric_null_reasons'] = {k: reason('PENDING_RECONCILIATION') for k in ('exchange_rate', 'cny_amount') if item[k] is None}
            items.append(item)
        completed = [r for r in items if not r['is_pending_reconcile']]
        deposit = sum((dec(r['cny_amount']) for r in completed if r['flow_type'] == 'DEPOSIT'), ZERO)
        withdraw = sum((dec(r['cny_amount']) for r in completed if r['flow_type'] == 'WITHDRAW'), ZERO)
        return {'success': True, 'account': account, 'timezone': 'Asia/Shanghai', 'available_years': years,
                'effects_available': available, 'summary_scope': 'filtered' if year or flow_type else 'all',
                'summary': {'completed_count': len(completed), 'pending_reconcile_count': len(items)-len(completed),
                            'total_deposit_cny': number(deposit), 'total_withdraw_cny': number(withdraw), 'net_cny': number(deposit+withdraw)},
                'known_brokers': sorted({r['broker'] for r in rows if r['broker']} | {r['broker'] for r in objects(c, 'SELECT broker FROM holdings WHERE account=?', (account,)) if r['broker']}),
                'pending_effects': [e for e in effects.values() if e['state'] not in {'applied', 'record_only'} and not e['state'].startswith('superseded')],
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
