"""Private loopback routes for Mino; excluded from every public OpenAPI contract."""
import hmac
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder

from src import config
from src.app.cash_flow_effect_store import EffectApplyingProtectedError
from src.app.operation_state._fx_confirmation_mixin import FXConfirmationConflictError
from src.app.operation_state_store import OperationStateStore
from src.domain.cash_flow_effect_inputs import effect_outcome
from src.domain.holding_mutations import HoldingMutationConflictError
from src.web.write_client import (
    LEDGER_FINGERPRINT_HEADER,
    is_valid_ledger_fingerprint,
    resolve_ledger_identity,
)
from src.web.schemas import BEIJING, beijing

router = APIRouter(prefix='/internal/web/v2', include_in_schema=False)


def _resolve_server_ledger_identity(service) -> dict:
    from pathlib import Path

    storage = getattr(service, 'storage', None)
    effect_store = None
    op_store = getattr(service, '_operation_state_store', None)
    if storage is None and hasattr(service, 'cash_flow_api_service'):
        try:
            cf_svc = service.cash_flow_api_service()
        except Exception:
            cf_svc = None
        if cf_svc is not None:
            storage = getattr(cf_svc, 'storage', None)
            effect_store = getattr(cf_svc, 'effect_store', None)
            if op_store is None:
                op_store = getattr(cf_svc, 'operation_store', None)
    if storage is None and hasattr(service, 'manual_holding_service'):
        try:
            mh_svc = service.manual_holding_service()
        except Exception:
            mh_svc = None
        if mh_svc is not None:
            storage = getattr(mh_svc, 'storage', None)
            if effect_store is None:
                effect_store = getattr(mh_svc, 'effect_store', None)

    backend = str(getattr(storage, 'backend_name', '') or config.get_storage_backend()).strip().lower()
    if backend != 'sqlite':
        raise RuntimeError('UNSUPPORTED_STORAGE_BACKEND')
    sqlite_path = getattr(storage, 'db_path', None) or config.get_sqlite_db_path()
    data_dir = Path(getattr(storage, 'data_dir', None) or config.peek_data_dir())
    if effect_store is not None and getattr(effect_store, 'db_path', None) is not None:
        effects_path = Path(effect_store.db_path)
    else:
        configured_effects = config.get('cash_flow.effects.db_path')
        if configured_effects not in (None, ''):
            eff_candidate = Path(str(configured_effects)).expanduser()
            effects_path = eff_candidate if eff_candidate.is_absolute() else (data_dir / eff_candidate)
        else:
            effects_path = data_dir / 'cash_flow_effects.sqlite3'
    if op_store is not None and getattr(op_store, 'db_path', None) is not None:
        op_path = Path(op_store.db_path)
    else:
        op_path = OperationStateStore.resolve_db_path_read_only(data_dir=data_dir)
    return resolve_ledger_identity(
        sqlite_db_path=sqlite_path,
        effects_db_path=effects_path,
        operation_state_db_path=op_path,
        data_dir=data_dir,
    )


@router.get('/ledger-identity')
def ledger_identity(request: Request):
    try:
        identity = _resolve_server_ledger_identity(request.app.state.portfolio_service)
        return JSONResponse({'success': True, **identity}, status_code=200)
    except RuntimeError as exc:
        code = str(exc) if str(exc) == 'UNSUPPORTED_STORAGE_BACKEND' else 'WRITE_BACKEND_UNAVAILABLE'
        return JSONResponse({'success': False, 'error_code': code}, status_code=503)
    except Exception:
        return JSONResponse({'success': False, 'error_code': 'WRITE_BACKEND_UNAVAILABLE'}, status_code=503)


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
        expected_fp = request.headers.get(LEDGER_FINGERPRINT_HEADER, '').strip()
        if not is_valid_ledger_fingerprint(expected_fp):
            return JSONResponse({'success': False, 'error_code': 'LEDGER_MISMATCH'}, status_code=409)
        try:
            server_identity = _resolve_server_ledger_identity(service)
        except RuntimeError as exc:
            if str(exc) == 'UNSUPPORTED_STORAGE_BACKEND':
                return JSONResponse({'success': False, 'error_code': 'UNSUPPORTED_STORAGE_BACKEND'}, status_code=503)
            return JSONResponse({'success': False, 'error_code': 'WRITE_BACKEND_UNAVAILABLE'}, status_code=503)
        except Exception:
            return JSONResponse({'success': False, 'error_code': 'WRITE_BACKEND_UNAVAILABLE'}, status_code=503)
        if not hmac.compare_digest(expected_fp, server_identity['ledger_fingerprint']):
            return JSONResponse({'success': False, 'error_code': 'LEDGER_MISMATCH'}, status_code=409)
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
