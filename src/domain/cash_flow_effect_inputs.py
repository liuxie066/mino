"""Pure effect-history rules shared by the writer and read-only Web projection."""
from decimal import Decimal, InvalidOperation, localcontext

from .holding_values import holding_broker_scope


def managed_futu_posting_terminal(effect):
    source, confirmation = effect.get('source') or {}, effect.get('confirmation') or {}
    posting = confirmation.get('futu_posting')
    return (effect.get('state') == 'record_only' and effect.get('mode') == 'apply'
            and not source.get('deleted') and isinstance(posting, dict)
            and not posting.get('deleted') and bool(str(posting.get('reference') or '').strip()))


def source_identity(source):
    return (str(source.get('account') or ''), str(source.get('broker') or ''),
            str(source.get('currency') or '').upper())


def _decimal(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"invalid decimal amount: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"amount must be finite: {value!r}")
    return result


def cash_flow_operations(current, previous=None):
    with localcontext() as context:
        context.prec = 80
        amount = _decimal(current.get('signed_amount') or '0')
        if previous is None:
            return [(current, amount)]
        old = _decimal(previous.get('signed_amount') or '0')
        if source_identity(current) == source_identity(previous):
            return [(current, amount-old)]
        return [(source, delta) for source, delta in [(previous, -old), (current, amount)] if delta != 0]


def effect_inputs(effect, previous=None):
    legs = cash_flow_operations(effect.get('source') or {}, (previous or {}).get('source'))
    futu = any(holding_broker_scope(s.get('broker')) == 'futu' for s, _ in legs)
    manual = any(holding_broker_scope(s.get('broker')) != 'futu' for s, _ in legs)
    return {'requires_external_action': manual and (effect['mode'] == 'apply' or futu),
            'requires_futu_posting': futu and not (effect.get('source') or {}).get('deleted', False),
            'operation_legs': [{'broker': s.get('broker'), 'currency': s.get('currency'), 'delta': str(d)} for s, d in legs]}
