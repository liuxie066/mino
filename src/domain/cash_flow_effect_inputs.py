"""Pure effect-history rules shared by the writer and read-only Web projection."""
from datetime import date
from decimal import Decimal, InvalidOperation, localcontext
import json

from .holding_values import holding_broker_scope


_FUTU_OTHER_CASHFLOW_TYPES = frozenset({"其他", "其它", "other"})
_FUTU_HISTORICAL_BACKFILL_DAYS = 14
_FUTU_DUPLICATE_WINDOW_DAYS = 3


def is_futu_other_cashflow_type(value) -> bool:
    """Return True when Futu marks a cashflow_type as '其他' (never auto-claimable)."""
    return str(value or "").strip().casefold() in _FUTU_OTHER_CASHFLOW_TYPES


def detect_futu_posting_anomalies(
    source,
    peer_effects,
    *,
    today=None,
    posted_date=None,
):
    """Return anomaly reason codes requiring explicit voucher reference on Futu posting."""
    reasons = []
    raw_flow_date = str((source or {}).get("flow_date") or "").strip()
    flow_d = None
    if len(raw_flow_date) == 10:
        try:
            flow_d = date.fromisoformat(raw_flow_date)
        except ValueError:
            flow_d = None
    if flow_d is not None and today is not None:
        if (today - flow_d).days > _FUTU_HISTORICAL_BACKFILL_DAYS:
            reasons.append("historical_backfill")
    if flow_d is not None and posted_date is not None:
        posted_d = posted_date if isinstance(posted_date, date) else None
        if posted_d is None and isinstance(posted_date, str) and len(posted_date.strip()) == 10:
            try:
                posted_d = date.fromisoformat(posted_date.strip())
            except ValueError:
                posted_d = None
        if posted_d is not None and abs((posted_d - flow_d).days) > _FUTU_DUPLICATE_WINDOW_DAYS:
            reasons.append("posting_date_far_from_flow_date")

    account = str((source or {}).get("account") or "")
    record_id = str((source or {}).get("record_id") or "")
    currency = str((source or {}).get("currency") or "").upper()
    try:
        amount_abs = abs(_decimal((source or {}).get("signed_amount") or "0"))
    except ValueError:
        amount_abs = None

    if account and currency and amount_abs is not None and amount_abs > 0 and flow_d is not None:
        for peer in peer_effects or ():
            if not isinstance(peer, dict):
                continue
            if str(peer.get("record_id") or "") == record_id:
                continue
            p_src = peer.get("source") if isinstance(peer.get("source"), dict) else peer
            if p_src.get("deleted"):
                continue
            p_acc = str(p_src.get("account") or peer.get("account") or "")
            if p_acc != account:
                continue
            if holding_broker_scope(p_src.get("broker") or peer.get("broker")) != "futu":
                continue
            if str(p_src.get("currency") or peer.get("currency") or "").upper() != currency:
                continue
            p_raw_amt = p_src.get("signed_amount") if p_src.get("signed_amount") is not None else peer.get("signed_amount")
            try:
                p_amt_abs = abs(_decimal(p_raw_amt))
            except ValueError:
                continue
            if p_amt_abs != amount_abs:
                continue
            p_date_raw = str(p_src.get("flow_date") or peer.get("flow_date") or "").strip()
            if len(p_date_raw) != 10:
                continue
            try:
                p_d = date.fromisoformat(p_date_raw)
            except ValueError:
                continue
            if abs((flow_d - p_d).days) <= _FUTU_DUPLICATE_WINDOW_DAYS:
                reasons.append("suspected_duplicate")
                break
    return reasons


def _json_field(effect, key, json_key):
    value = effect.get(key)
    if value is not None:
        return value
    raw = effect.get(json_key)
    if not raw:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def effect_outcome(effect, *, previous=None):
    """Derive deterministic, sanitized outcome semantics from stored effect fields."""
    _ = previous
    state = str(effect.get('state') or '').strip()
    target_source = str(effect.get('target_source') or '').strip()
    confirmation = _json_field(effect, 'confirmation', 'confirmation_json')
    if not isinstance(confirmation, dict):
        confirmation = {}

    already_reflected = (
        target_source == 'manual_current_includes_event'
        or confirmation.get('external_action') == 'already_reflected'
        or confirmation.get('requested_external_action') == 'already_reflected'
    )

    balance_adjusted = False
    if state == 'applied' and not already_reflected:
        targets = _json_field(effect, 'targets', 'targets_json')
        before = _json_field(effect, 'before', 'before_json')
        if isinstance(targets, list) and targets:
            befores = before if isinstance(before, list) else [before]
            if len(befores) == len(targets):
                with localcontext() as context:
                    context.prec = 80
                    for before_leg, target_leg in zip(befores, targets):
                        if not isinstance(target_leg, dict):
                            balance_adjusted = False
                            break
                        before_raw = (
                            '0'
                            if (
                                not isinstance(before_leg, dict)
                                or before_leg.get('exists') is False
                                or before_leg.get('quantity') in (None, '')
                            )
                            else before_leg.get('quantity')
                        )
                        target_raw = (
                            '0'
                            if target_leg.get('quantity') in (None, '')
                            else target_leg.get('quantity')
                        )
                        try:
                            if _decimal(before_raw) != _decimal(target_raw):
                                balance_adjusted = True
                                break
                        except ValueError:
                            balance_adjusted = False
                            break

    if state == 'applied':
        if balance_adjusted:
            kind, detail = 'balance_adjusted', 'applied_delta'
        elif already_reflected:
            kind, detail = 'record_only', 'already_reflected'
        else:
            kind, detail = 'record_only', 'no_balance_change'
    elif state == 'record_only':
        if target_source == 'futu_posting_record_only':
            kind, detail = 'record_only', 'futu_record_only'
        else:
            kind, detail = 'record_only', 'record_only'
    elif state == 'applying':
        kind, detail = 'applying', 'applying'
    elif state == 'scheduled':
        kind, detail = 'pending', 'scheduled'
    elif state in {'pending', 'previewed', 'stale'}:
        kind, detail = 'pending', state
    elif state == 'blocked':
        if str(effect.get('last_error') or '').strip():
            kind, detail = 'failed', 'preview_blocked'
        else:
            kind, detail = 'pending', 'blocked'
    elif state == 'compensation_pending':
        kind, detail = 'failed', 'compensation_pending'
    else:
        kind, detail = 'pending', state or 'unknown'

    return {
        'outcome_kind': kind,
        'outcome_detail': detail,
        'balance_adjusted': balance_adjusted,
    }


def deletion_reversal_baseline(effects):
    """Return the applied manual-balance effect to reverse upon deletion, or None.

    Walks all versions for a single cash_flow record_id:
    - Finds the latest non-deleted version with state == 'applied' and mode == 'apply'.
    - Requires that at least one non-deleted version up to that version actually adjusted
      a manual cash balance (effect_outcome(e)['balance_adjusted'] is True).
    - Consequently:
      * Single-version already_reflected (never adjusted balance) -> None (no reversal).
      * v1 applied (balance_adjusted=True) -> v2 pending -> delete -> returns v1.
      * v1 applied (balance_adjusted=True) -> v2 remark-edit applied -> returns v2.
      * Pure Futu / historical record_only / never applied -> None.
    """
    ordered = sorted(
        (e for e in (effects or ()) if isinstance(e, dict)),
        key=lambda e: int(e.get('version') or 0),
    )
    latest_applied = None
    any_balance_adjusted = False
    for eff in ordered:
        src = _json_field(eff, 'source', 'source_json')
        if isinstance(src, dict) and src.get('deleted'):
            continue
        if eff.get('state') == 'applied' and eff.get('mode') == 'apply':
            latest_applied = eff
            outcome = effect_outcome(eff)
            if outcome['balance_adjusted']:
                any_balance_adjusted = True
            elif outcome['outcome_detail'] != 'already_reflected':
                # Legacy/minimal applied/apply rows without recorded targets or target_source
                # are conservatively treated as balance-adjusted so deletion preserves reversal safety.
                targets = _json_field(eff, 'targets', 'targets_json')
                target_source = str(eff.get('target_source') or '').strip()
                if not targets and not target_source:
                    any_balance_adjusted = True
    if latest_applied is None or not any_balance_adjusted:
        return None
    return latest_applied


def managed_futu_posting_terminal(effect):
    source, confirmation = effect.get('source') or {}, effect.get('confirmation') or {}
    posting = confirmation.get('futu_posting')
    if not (effect.get('state') == 'record_only' and effect.get('mode') == 'apply'
            and not source.get('deleted') and isinstance(posting, dict)
            and not posting.get('deleted')):
        return False
    has_reference = bool(str(posting.get('reference') or '').strip())
    has_routine_date = (
        bool(str(posting.get('posted_date') or '').strip())
        and posting.get('arrival_confirmed') is True
    )
    return has_reference or has_routine_date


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
