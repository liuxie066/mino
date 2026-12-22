"""Private loopback routes for Mino; excluded from every public OpenAPI contract."""
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder

from src.app.cash_flow_effect_store import EffectApplyingProtectedError
from src.app.operation_state._fx_confirmation_mixin import FXConfirmationConflictError
from src.domain.cash_flow_effect_inputs import effect_outcome
from src.domain.holding_mutations import HoldingMutationConflictError
from src.web.schemas import BEIJING, beijing

router = APIRouter(prefix='/internal/web/v1', include_in_schema=False)


def _sanitize_effect(effect):
    if not isinstance(effect, dict):
        return None
    outcome = effect_outcome(effect)
    return {
        'effect_id': effect.get('effect_id'),
        'version': effect.get('version'),
        'state': effect.get('state'),
        'mode': effect.get('mode'),
        'target_source': effect.get('target_source'),
        **outcome,
        'updated_at_bj': beijing(effect.get('updated_at'), naive_tz=BEIJING),
    }


def _call(request, operation, *, effect_operation=False, holding_operation=False):
    try:
        service = request.app.state.portfolio_service
        result = operation(service.manual_holding_service() if holding_operation else service.cash_flow_api_service())
        if effect_operation and result.get('success') is False and result.get('status') in {'compensation_pending', 'correction_required'}:
            code = 'EFFECT_COMPENSATION_PENDING' if result['status'] == 'compensation_pending' else 'EFFECT_CORRECTION_REQUIRED'
            body = {'success': False, 'error_code': code}
            if result.get('effect'):
                body['latest_effect'] = _sanitize_effect(result['effect'])
            return JSONResponse(jsonable_encoder(body), status_code=409)
        safe = {k: v for k, v in result.items() if k in {
            'success', 'status_code', 'record_id', 'replayed', 'deleted', 'cash_flow',
            'holding', 'after', 'write_seq', 'discovery_status', 'preview_hash', 'mode',
            'target_source', 'before', 'targets', 'target_rows',
            'already_applied', 'idempotent_replay',
            'fx_status', 'fx_reason', 'reversal_status', 'reversal_error_code',
            'will_create_effect', 'requires_reversal_choice', 'updated_at_utc',
            'scanned', 'backfilled', 'still_pending', 'timed_out'}}
        if result.get('effect'):
            safe['latest_effect'] = _sanitize_effect(result['effect'])
        return JSONResponse(jsonable_encoder(safe), status_code=result.get('status_code', 200))
    except Exception as exc:
        if isinstance(exc, EffectApplyingProtectedError):
            status, code = 409, 'EFFECT_APPLYING_IN_PROGRESS'
        elif isinstance(exc, HoldingMutationConflictError):
            status, code = 409, 'HOLDING_MUTATION_CONFLICT'
        elif isinstance(exc, FXConfirmationConflictError):
            status, code = 409, 'FX_CONFIRMATION_CONFLICT'
        elif isinstance(exc, KeyError):
            status, code = 404, 'EFFECT_NOT_FOUND'
        elif getattr(exc, 'status_code', None) is not None:
            status, code = exc.status_code, exc.code
        elif effect_operation and isinstance(exc, RuntimeError) and str(exc).startswith('cash-flow effect state conflict:'):
            status, code = 409, 'EFFECT_PREVIEW_STALE'
        elif effect_operation and isinstance(exc, ValueError):
            text = str(exc).lower()
            if 'cannot be negative' in text:
                status, code = 422, 'NEGATIVE_CASH_BALANCE'
            elif 'preceding final nav' in text:
                status, code = 409, 'PRECEDING_NAV_REQUIRED'
            elif 'voucher reference' in text:
                status, code = 422, 'FUTU_VOUCHER_REQUIRED'
            elif 'verified balance sync after' in text or 'verified cash sync after' in text:
                status, code = 409, 'FUTU_SYNC_REQUIRED'
            elif any(term in text for term in ('preview hash', 'holding changed', 'latest effect', 'source changed', 'correction effect', 'cannot be confirmed', 'cannot be previewed')):
                status, code = 409, 'EFFECT_PREVIEW_STALE'
            else:
                status, code = 422, 'INVALID_EFFECT_INPUT'
        elif isinstance(exc, (ValueError, TypeError)):
            status, code = 422, 'INVALID_REQUEST'
        else:
            status, code = 503, 'WRITE_BACKEND_UNAVAILABLE'
        return JSONResponse({'success': False, 'error_code': code}, status_code=status)


def _actor(request):
    value = request.headers.get('x-mino-actor', '')
    return value if re.fullmatch(r'mino_web:[A-Za-z0-9_.@-]{1,64}', value) else 'mino_web:unknown'


@router.post('/accounts/{account_id}/cash-flows')
def create(request: Request, account_id: str, payload: dict):
    return _call(request, lambda svc: svc.create_cash_flow(account=account_id, **payload, dry_run=False, confirm=True, actor=_actor(request), auto_fx=True))


@router.patch('/accounts/{account_id}/cash-flows/{record_id}')
def update(request: Request, account_id: str, record_id: str, payload: dict):
    return _call(request, lambda svc: svc.update_cash_flow(record_id, account=account_id, actor=_actor(request), auto_fx=True, **payload))


@router.post('/accounts/{account_id}/cash-flows/{record_id}/delete-preview')
def delete_preview(request: Request, account_id: str, record_id: str, payload: dict):
    return _call(request, lambda svc: svc.preview_delete_cash_flow(record_id, account=account_id, external_action=payload.get('external_action')))


@router.post('/accounts/{account_id}/cash-flows/reconcile-fx')
def reconcile_fx(request: Request, account_id: str):
    return _call(
        request,
        lambda svc: svc.reconcile_pending_fx(
            account=account_id,
            actor=_actor(request),
            deadline_monotonic=time.monotonic() + 10.0,
        ),
    )


@router.delete('/accounts/{account_id}/cash-flows/{record_id}')
def delete(request: Request, account_id: str, record_id: str, payload: dict):
    return _call(request, lambda svc: svc.delete_cash_flow(record_id, account=account_id, actor=_actor(request), **payload))


@router.post('/accounts/{account_id}/cash-flows/effects/{effect_id}/preview')
def preview(request: Request, account_id: str, effect_id: str, payload: dict):
    return _call(request, lambda svc: {'success': True, **svc.preview_effect(effect_id, expected_account=account_id, **payload)}, effect_operation=True)


@router.post('/accounts/{account_id}/cash-flows/effects/{effect_id}/confirm')
def confirm(request: Request, account_id: str, effect_id: str, payload: dict):
    return _call(request, lambda svc: {'success': True, **svc.confirm_effect(effect_id, expected_account=account_id, **payload)}, effect_operation=True)


@router.post('/accounts/{account_id}/holdings')
def holding_create(request: Request, account_id: str, payload: dict):
    def operation(svc):
        svc._reject_reserved_web_asset(payload.get('asset_id'))
        return {**svc.create_holding(account_id=account_id, **payload, dry_run=False, confirm=True, actor=_actor(request)), 'status_code': 201}
    return _call(request, operation, holding_operation=True)


@router.patch('/accounts/{account_id}/holdings/{record_id}')
def holding_update(request: Request, account_id: str, record_id: str, payload: dict):
    return _call(request, lambda svc: svc.update_holding(record_id, expected_account=account_id,
                 **payload, dry_run=False, confirm=True, actor=_actor(request)), holding_operation=True)


@router.delete('/accounts/{account_id}/holdings/{record_id}')
def holding_delete(request: Request, account_id: str, record_id: str, payload: dict):
    return _call(request, lambda svc: svc.delete_holding(record_id, expected_account=account_id,
                 **payload, actor=_actor(request)), holding_operation=True)
