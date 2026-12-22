"""Small Web-specific JSON contract (all business policy stays with the writer)."""
from datetime import date
import re


BASE = {'flow_date', 'broker', 'direction', 'amount', 'currency', 'exchange_rate', 'rate_source', 'exchange_rate_evidence_type', 'remark'}
_FUTU_OTHER_TYPES = frozenset({'其他', '其它', 'other'})


def _validate_futu_posting(posting):
    if not isinstance(posting, dict):
        raise ValueError('invalid posting')
    if str(posting.get('cashflow_type') or '').strip().casefold() in _FUTU_OTHER_TYPES:
        raise ValueError('invalid posting')
    keys = set(posting)
    # Legacy explicit voucher mode: {reference, posted_at}
    if keys == {'reference', 'posted_at'}:
        if not all(isinstance(v, str) and v.strip() for v in posting.values()):
            raise ValueError('invalid posting')
        return
    # Routine / anomaly date mode: {posted_date, arrival_confirmed[, reference]}
    if {'posted_date', 'arrival_confirmed'} <= keys <= {'posted_date', 'arrival_confirmed', 'reference'}:
        raw_date = posting.get('posted_date')
        if not isinstance(raw_date, str) or len(raw_date.strip()) != 10:
            raise ValueError('invalid posting')
        try:
            if date.fromisoformat(raw_date.strip()).isoformat() != raw_date.strip():
                raise ValueError('invalid posting')
        except ValueError:
            raise ValueError('invalid posting') from None
        if posting.get('arrival_confirmed') is not True:
            raise ValueError('invalid posting')
        if 'reference' in posting and posting['reference'] is not None:
            if not isinstance(posting['reference'], str) or not posting['reference'].strip() or len(posting['reference'].strip()) > 128:
                raise ValueError('invalid posting')
        return
    raise ValueError('invalid posting')


def prepare_payload(payload, operation):
    allowed = {
        'create': BASE | {'client_request_id'},
        'update': BASE | {'expected_updated_at_utc', 'reason'},
        'delete': {'expected_updated_at_utc', 'confirm', 'reason', 'reversal_action', 'auto_close_delete_effect'},
        'delete_preview': {'external_action'},
        'reconcile_fx': set(),
        'preview': {'external_action', 'futu_posting'},
        'confirm': {'external_action', 'futu_posting', 'preview_hash', 'confirm'},
    }[operation]
    if set(payload) - allowed:
        raise ValueError('unknown keys')
    p = dict(payload)
    for k, v in p.items():
        if k not in {'confirm', 'futu_posting', 'auto_close_delete_effect'} and v is not None and not isinstance(v, str):
            raise ValueError('strings required')
    if operation == 'reconcile_fx':
        return {}
    if operation == 'delete_preview':
        if p.get('external_action') not in (None, 'apply_delta', 'already_reflected'):
            raise ValueError('invalid action')
        return p
    if operation in {'create', 'update'}:
        if not {'flow_date', 'broker', 'direction', 'amount', 'currency'} <= p.keys():
            raise ValueError('required fields')
        amount = p['amount']
        if not isinstance(amount, str) or not re.fullmatch(r'[0-9]{1,24}(?:\.[0-9]{1,2})?', amount) or not any(c in '123456789' for c in amount):
            raise ValueError('invalid amount')
        if p['direction'] not in {'DEPOSIT', 'WITHDRAW'} or p['currency'] not in {'CNY', 'USD', 'HKD'}:
            raise ValueError('invalid enum')
        p['amount'] = ('-' if p.pop('direction') == 'WITHDRAW' else '') + amount
        if p['currency'] == 'CNY':
            if p.get('exchange_rate') not in (None, '1') or p.get('rate_source') is not None or p.get('exchange_rate_evidence_type') is not None:
                raise ValueError('CNY evidence')
        else:
            has_any_fx = any(p.get(k) not in (None, '') for k in ('exchange_rate', 'rate_source', 'exchange_rate_evidence_type'))
            if has_any_fx:
                rate = p.get('exchange_rate')
                if not isinstance(rate, str) or not re.fullmatch(r'[0-9]{1,24}(?:\.[0-9]{1,16})?', rate) or not any(c in '123456789' for c in rate):
                    raise ValueError('invalid rate')
                if not isinstance(p.get('rate_source'), str) or not 1 <= len(p['rate_source'].strip()) <= 256 or p.get('exchange_rate_evidence_type') not in {'provider', 'manual_supplement'}:
                    raise ValueError('FX evidence required')
                p['rate_date'] = p['flow_date']
            else:
                p['exchange_rate'] = None
                p['rate_source'] = None
                p['exchange_rate_evidence_type'] = None
    if operation == 'create' and not re.fullmatch(r'[A-Za-z0-9_.:-]{8,128}', p.get('client_request_id', '')):
        raise ValueError('request id required')
    if operation in {'update', 'delete'} and not p.get('expected_updated_at_utc'):
        raise ValueError('version required')
    if operation == 'delete':
        if p.get('reversal_action') not in (None, 'apply_delta', 'already_reflected'):
            raise ValueError('invalid action')
        if 'auto_close_delete_effect' in p and not isinstance(p['auto_close_delete_effect'], bool):
            raise ValueError('invalid flag')
    if operation in {'delete', 'confirm'} and p.get('confirm') is not True:
        raise ValueError('confirmation required')
    if operation in {'preview', 'confirm'}:
        if p.get('external_action') not in (None, 'apply_delta', 'already_reflected'):
            raise ValueError('invalid action')
        if p.get('futu_posting') is not None:
            _validate_futu_posting(p['futu_posting'])
        if operation == 'confirm' and not isinstance(p.get('preview_hash'), str):
            raise ValueError('preview required')
    return p


HOLDING_FIELDS = {'broker', 'asset_name', 'asset_type', 'quantity', 'currency', 'avg_cost',
                  'contract_multiplier', 'asset_class', 'industry', 'tag', 'snapshot_as_of', 'reason'}


def prepare_holding_payload(payload, operation):
    allowed = {'delete': {'expected_row_version', 'confirm', 'reason'},
               'create': HOLDING_FIELDS | {'asset_id'},
               'update': HOLDING_FIELDS | {'expected_row_version'}}[operation]
    if set(payload) - allowed:
        raise ValueError('unknown keys')
    p = dict(payload)
    if operation == 'create' and not {'broker', 'asset_id', 'asset_name', 'asset_type', 'quantity', 'currency'} <= p.keys():
        raise ValueError('required fields')
    for key, value in p.items():
        if key == 'expected_row_version':
            if type(value) is not int or value < 1:
                raise ValueError('invalid version')
        elif key == 'confirm':
            if value is not True:
                raise ValueError('confirmation required')
        elif key == 'tag':
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError('invalid tags')
        elif value is not None and not isinstance(value, str):
            raise ValueError('strings required')
    for key in ('quantity', 'avg_cost', 'contract_multiplier'):
        if key in p and p[key] is not None:
            if not isinstance(p[key], str) or not re.fullmatch(r'-?(?:0|[1-9][0-9]{0,23})(?:\.[0-9]{1,16})?', p[key]):
                raise ValueError('invalid decimal')
    if operation in {'update', 'delete'} and 'expected_row_version' not in p:
        raise ValueError('version required')
    if operation == 'delete' and p.get('confirm') is not True:
        raise ValueError('confirmation required')
    return p
