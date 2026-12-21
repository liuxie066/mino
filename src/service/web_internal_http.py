"""Private loopback routes for Mino; excluded from every public OpenAPI contract."""
import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder

from src.app.cash_flow_effect_store import EffectApplyingProtectedError
from src.app.operation_state._fx_confirmation_mixin import FXConfirmationConflictError
from src.domain.holding_mutations import HoldingMutationConflictError

router = APIRouter(prefix='/internal/web/v1', include_in_schema=False)


def _call(request, operation, *, effect_operation=False, holding_operation=False):
    try:
        service = request.app.state.portfolio_service
        result = operation(service.manual_holding_service() if holding_operation else service.cash_flow_api_service())
        safe = {k: v for k, v in result.items() if k in {
            'success', 'status_code', 'record_id', 'replayed', 'deleted', 'cash_flow',
            'holding', 'after', 'write_seq', 'discovery_status', 'preview_hash', 'mode', 'target_source', 'before', 'targets', 'target_rows'}}
        if result.get('effect'):
            safe['latest_effect'] = {k: result['effect'].get(k) for k in ('effect_id', 'version', 'state', 'mode')}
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
    return _call(request, lambda svc: svc.create_cash_flow(account=account_id, **payload, dry_run=False, confirm=True, actor=_actor(request)))


@router.patch('/accounts/{account_id}/cash-flows/{record_id}')
def update(request: Request, account_id: str, record_id: str, payload: dict):
    return _call(request, lambda svc: svc.update_cash_flow(record_id, account=account_id, actor=_actor(request), **payload))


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
