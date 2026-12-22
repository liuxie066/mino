"""Listener batches, deduplication and health use the existing operation DB/worker."""
import hashlib
import json
from datetime import timedelta
from uuid import uuid4

from ._receipt_tx import insert_operation_receipt_tx
from .._json import canonical_json


def trusted(result):
    return (result.get('success') is True and result.get('status') == 'written'
            and result.get('dry_run') is False and result.get('source') == 'futu-openapi'
            and not result.get('partial_write_possible') and result.get('receipt_persisted') is True
            and (result.get('reconciliation') or {}).get('status') == 'trusted')


def changed(result, previous):
    cash = result.get('cash_mmf') or {}
    if any(p.get('quantity_changed') or p.get('action') in ('create', 'zero', 'update')
           for p in result.get('positions', [])):
        return True
    write = cash.get('cash_write') or {}
    if write.get('updated') or write.get('delta', 0) not in (0, '0', None):
        return True
    if any(i.get('updated') for i in cash.get('items', [])):
        return True
    current = cash.get('cash_observations')
    if previous is not None and current is not None:
        from decimal import Decimal
        return {k: None if v is None else Decimal(str(v)) for k, v in current.items()} != {
            k: None if v is None else Decimal(str(v)) for k, v in previous.items()}
    return False


def listener_result_fingerprint(result):
    return 'sha256:' + hashlib.sha256(canonical_json(result).encode()).hexdigest()


def listener_result_summary(result):
    ok = trusted(result)
    return {'success': ok, 'status': 'verified' if ok else 'retrying',
            'result_fingerprint': listener_result_fingerprint(result)}


def is_listener_result_summary(result):
    return set(result) == {'success', 'status', 'result_fingerprint'}


def compact_listener_results_tx(conn, account):
    # Compact prior-build blobs without changing task identity, retry or due state.
    rows = conn.execute("SELECT request_id,result_json FROM futu_refresh_inbox WHERE account=? AND source='futu_listener' AND state!='running' AND result_json IS NOT NULL", (account,)).fetchall()
    for row in rows:
        result = json.loads(row['result_json'])
        if is_listener_result_summary(result) or result.get('status') == 'skipped':
            continue
        conn.execute('UPDATE futu_refresh_inbox SET result_json=? WHERE account=? AND request_id=?',
                     (canonical_json(listener_result_summary(result)), account, row['request_id']))


def load_state(conn, account, mapping):
    row = conn.execute('SELECT * FROM futu_deal_listener WHERE account=?', (account,)).fetchone()
    return json.loads(row['state_json']) if row and row['mapping'] == mapping else {}


def save_state(conn, account, mapping, state):
    conn.execute('INSERT INTO futu_deal_listener VALUES(?,?,?) ON CONFLICT(account) DO UPDATE SET mapping=excluded.mapping,state_json=excluded.state_json',
                 (account, mapping, canonical_json(state)))


def enqueue(conn, account, meta, due, now):
    request = 'listener-' + uuid4().hex
    conn.execute("INSERT INTO futu_refresh_inbox(account,request_id,state,next_attempt_at,created_at,updated_at,source,listener_json) VALUES(?,?,'pending',?,?,?,'futu_listener',?)",
                 (account, request, due, now, now, canonical_json(meta)))
    return request


def reconcile_listener_tasks(conn, mode, mappings, now):
    for row in conn.execute("SELECT account,request_id,listener_json FROM futu_refresh_inbox WHERE source='futu_listener' AND state='pending'").fetchall():
        meta = json.loads(row['listener_json'])
        if mode != 'active' or mappings.get(row['account'], {}).get('mapping') != meta['mapping']:
            conn.execute("UPDATE futu_refresh_inbox SET state='completed',last_error=NULL,result_json=?,updated_at=? WHERE account=? AND request_id=?",
                         (canonical_json({'success': False, 'status': 'skipped', 'reason': 'listener_mapping_inactive'}), now, row['account'], row['request_id']))


def settle_listener_tx(conn, row, result, now):
    meta = json.loads(row['listener_json'])
    state = load_state(conn, row['account'], meta['mapping'])
    ok = trusted(result)
    if not ok:
        state.setdefault('fault_since', now.isoformat())
        state['verified'] = False
        state['latest_result'] = {'status': 'retrying', 'at': now.isoformat(), 'changed': False}
    else:
        did_change = changed(result, state.get('cash'))
        if did_change:
            state['change_version'] = uuid4().hex
        state.update(cash=(result.get('cash_mmf') or {}).get('cash_observations'),
                     verified=True, latest_result={'status': 'verified', 'at': now.isoformat(), 'changed': did_change})
        pending = conn.execute("SELECT 1 FROM futu_refresh_inbox WHERE account=? AND source='futu_listener' AND state='pending' LIMIT 1", (row['account'],)).fetchone()
        round_ = meta.get('round', 0)
        if meta.get('review', True) and not did_change and round_ < 2 and not pending:
            enqueue(conn, row['account'], meta | {'round': round_ + 1},
                    (now + timedelta(seconds=(5, 15)[round_])).isoformat(), now.isoformat())
    state['latest_result']['result_fingerprint'] = listener_result_fingerprint(result)
    save_state(conn, row['account'], meta['mapping'], state)
    compact_listener_results_tx(conn, row['account'])
    # Keep only a small account-local history, never discard pending/running work.
    conn.execute("DELETE FROM futu_refresh_inbox WHERE account=? AND source='futu_listener' AND state='completed' AND request_id NOT IN (SELECT request_id FROM futu_refresh_inbox WHERE account=? AND source='futu_listener' AND state='completed' ORDER BY updated_at DESC LIMIT 20)", (row['account'], row['account']))
    return ok


class FutuListenerMixin:
    def listener_blocked(self):
        with self._connect_inbox_accept() as conn:
            return conn.execute("SELECT 1 FROM futu_refresh_inbox WHERE source='om_durable' AND state!='completed' LIMIT 1").fetchone() is not None

    def record_listener_event(self, account, mapping, event=None, *, immediate=False, review=False):
        now = self.now_factory()
        with self._connect_inbox_accept() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if event is not None:
                key = hashlib.sha256(event.encode()).hexdigest()
                inserted = conn.execute('INSERT OR IGNORE INTO futu_deal_seen VALUES(?,?,?,?)', (account, mapping, key, now.isoformat())).rowcount
                if not inserted:
                    return False
                conn.execute('DELETE FROM futu_deal_seen WHERE account=? AND (mapping!=? OR event_key NOT IN (SELECT event_key FROM futu_deal_seen WHERE account=? AND mapping=? ORDER BY seen_at DESC,rowid DESC LIMIT 2048))', (account, mapping, account, mapping))
            rows = conn.execute("SELECT * FROM futu_refresh_inbox WHERE account=? AND source='futu_listener' AND state='pending'", (account,)).fetchall()
            first = now.isoformat()
            new_deal = event is not None or review
            review_round = 0
            # A reconnect/restart must not absorb a real in-flight deal's review.
            running = conn.execute("SELECT listener_json FROM futu_refresh_inbox WHERE account=? AND source='futu_listener' AND state='running'", (account,)).fetchall()
            for row in rows + running:
                old = json.loads(row['listener_json'])
                if old['mapping'] == mapping and old.get('review', True):
                    review = True
                    if not new_deal:
                        review_round = max(review_round, old.get('round', 0))
            for row in rows:
                old = json.loads(row['listener_json'])
                if old['mapping'] == mapping and old.get('round', 0) == 0:
                    first = min(first, old['first'])
                conn.execute("UPDATE futu_refresh_inbox SET state='completed',result_json=? WHERE account=? AND request_id=?", (canonical_json({'status': 'skipped', 'reason': 'superseded'}), account, row['request_id']))
            conn.execute("DELETE FROM futu_refresh_inbox WHERE account=? AND source='futu_listener' AND state='completed' AND request_id NOT IN (SELECT request_id FROM futu_refresh_inbox WHERE account=? AND source='futu_listener' AND state='completed' ORDER BY updated_at DESC,rowid DESC LIMIT 20)", (account, account))
            from datetime import datetime
            due = now if immediate else min(now + timedelta(seconds=3), datetime.fromisoformat(first) + timedelta(seconds=10))
            enqueue(conn, account, {'mapping': mapping, 'first': first, 'round': review_round, 'review': new_deal or review}, due.isoformat(), now.isoformat())
            return True

    def listener_health(self, account, mapping, *, connected, notifications):
        """Atomic outbox cancellation shares dispatch's BEGIN IMMEDIATE exclusion."""
        now = self.now_factory()
        keys = []
        with self._connect_inbox_accept() as conn:
            conn.execute('BEGIN IMMEDIATE')
            state = load_state(conn, account, mapping)
            state['connected'] = connected
            if not connected:
                state.setdefault('fault_since', now.isoformat())
                state['verified'] = False
            since = state.get('fault_since')
            if since:
                from datetime import datetime
                alert = state.setdefault('alert_key', 'listener-alert-' + uuid4().hex)
                healthy = connected and state.get('verified') is True
                row = conn.execute('SELECT status FROM operation_receipt_outbox WHERE receipt_key=?', (alert,)).fetchone()
                if healthy:
                    if row and row['status'] in ('sending', 'claimed'):
                        pass  # Keep cycle until sender has settled.
                    else:
                        if row and row['status'] in ('pending', 'failed'):
                            # Only still-unsent rows can be withdrawn under this write lock.
                            conn.execute("DELETE FROM operation_receipt_outbox WHERE receipt_key=? AND status IN ('pending','failed')", (alert,))
                        if row and row['status'] == 'sent' and notifications:
                            key = alert + '-recovered'
                            insert_operation_receipt_tx(conn, receipt_key=key, receipt_type='futu_listener_recovered', payload={'account': account}, now=now.isoformat())
                            keys.append(key)
                        for field in ('fault_since', 'alert_key'):
                            state.pop(field, None)
                elif (now - datetime.fromisoformat(since)).total_seconds() >= 180 and notifications:
                    if not row:
                        insert_operation_receipt_tx(conn, receipt_key=alert, receipt_type='futu_listener_fault', payload={'account': account}, now=now.isoformat())
                        keys.append(alert)
            save_state(conn, account, mapping, state)
        return keys
