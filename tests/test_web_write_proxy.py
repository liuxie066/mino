"""Gateway admission and direct transport redaction, fully offline."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

from fastapi.testclient import TestClient
import pytest

from src.web.write_client import LEDGER_FINGERPRINT_HEADER, WriteClient, WriteError
from tests.test_web_login_ui import _make_app, _PeerASGI

_TEST_FP = 'a' * 64


def logged_client(tmp_path):
    settings, _, app = _make_app(tmp_path)
    client = TestClient(_PeerASGI(app), base_url='http://127.0.0.1:8767')
    assert client.post('/login', json={'username': 'user', 'password': 'initial-pw-123'}, headers={'Origin': 'http://127.0.0.1:8767'}).status_code == 200
    import re
    csrf = re.search(r'name="csrf-token" content="([^"]+)"', client.get('/').text)[1]
    return client, {'Origin': 'http://127.0.0.1:8767', 'X-CSRF-Token': csrf, 'Content-Type': 'application/json'}


def test_gateway_rejects_before_forward_and_get_is_independent(tmp_path, monkeypatch):
    calls = []
    def request(*args):
        calls.append(args)
        raise WriteError()
    monkeypatch.setattr(WriteClient, 'request', request)
    client, headers = logged_client(tmp_path)
    base = '/api/accounts/acct_primary/cash-flows'
    assert client.get(base).status_code == 200
    assert client.post('/api/accounts/acct_hidden/cash-flows', content='bad', headers=headers).status_code == 404
    assert client.post(base, content='{"amount":"1","amount":"2"}', headers=headers).status_code == 400
    payload = dict(flow_date='2026-12-21', broker='broker_a', amount='10', currency='CNY', direction='DEPOSIT', client_request_id='request-123')
    for value in (1.2, True, 10):
        assert client.post(base, json={**payload, 'amount': value}, headers=headers).status_code == 422
    assert client.post(base, json={**payload, 'extra': 'x'}, headers=headers).status_code == 400
    assert client.delete(base+'/id', headers=headers).status_code == 413
    for patch in ({'Origin': 'http://127.0.0.2:8767'}, {'X-CSRF-Token': ''}, {'Content-Type': 'text/plain'}):
        assert client.post(base, json=payload, headers={**headers, **patch}).status_code in (400, 403, 415)
    assert client.post(base, content='x'*65537, headers=headers).status_code == 413
    assert calls == []
    response = client.post(base, json=payload, headers=headers)
    assert response.status_code == 503
    assert '8765' not in response.text and 'Traceback' not in response.text
    assert len(calls) == 1


@pytest.mark.parametrize('status,body,expected', [
    (503, {'error_code': 'SERVICE_BACKUP_QUIESCING', 'message': '/private/secret:8765'}, 'WRITE_BACKEND_QUIESCING'),
    (503, {'error': 'Traceback /private/secret:8765'}, 'WRITE_BACKEND_UNAVAILABLE'),
    (302, {}, 'WRITE_BACKEND_UNAVAILABLE'),
    (409, {'code': 'CASH_FLOW_VERSION_CONFLICT'}, 'VERSION_CONFLICT'),
])
def test_transport_redacts_and_never_redirects(status, body, expected, monkeypatch):
    calls = []
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            calls.append(self.headers.get('X-Mino-Actor'))
            self.send_response(status)
            self.send_header('Location', 'http://8.8.8.8/')
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())
        def log_message(self, *args):
            pass
    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv('HTTP_PROXY', 'http://8.8.8.8:1')
    try:
        with pytest.raises(WriteError) as error:
            WriteClient(
                f'http://127.0.0.1:{server.server_port}',
                8767,
                ledger_fingerprint=_TEST_FP,
            ).request('POST', '/internal/web/v2/accounts/lx/cash-flows', {}, 'user\r\n')
        assert error.value.code == expected
        assert 'private' not in str(error.value) and '8765' not in str(error.value)
        assert calls == ['mino_web:user__']
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize('error,status,code,web_code', [
    ('holding', 409, 'HOLDING_MUTATION_CONFLICT', 'EFFECT_PREVIEW_STALE'),
    ('applying', 409, 'EFFECT_APPLYING_IN_PROGRESS', 'EFFECT_IN_PROGRESS'),
    ('missing', 404, 'EFFECT_NOT_FOUND', 'RECORD_NOT_FOUND'),
    ('preview hash is stale; review and confirm again', 409, 'EFFECT_PREVIEW_STALE', 'EFFECT_PREVIEW_STALE'),
    ('cash holding changed after preview hash validation', 409, 'EFFECT_PREVIEW_STALE', 'EFFECT_PREVIEW_STALE'),
    ('only the latest effect version can be confirmed', 409, 'EFFECT_PREVIEW_STALE', 'EFFECT_PREVIEW_STALE'),
    ('preceding final NAV is required', 409, 'PRECEDING_NAV_REQUIRED', 'PRECEDING_NAV_REQUIRED'),
    ('estimated non-Futu cash target cannot be negative', 422, 'NEGATIVE_CASH_BALANCE', 'NEGATIVE_CASH_BALANCE'),
    ('Futu cash flow requires its broker posting reference and timestamp', 422, 'INVALID_EFFECT_INPUT', 'INVALID_EFFECT_INPUT'),
])
def test_r2_effect_errors_are_business_errors(error, status, code, web_code, monkeypatch):
    from types import SimpleNamespace
    import src.service.web_internal_http as web_internal_http
    from src.service.web_internal_http import _call
    from src.web.write_client import mapped_error
    from src.domain.holding_mutations import HoldingMutationConflictError
    from src.app.cash_flow_effect_store import EffectApplyingProtectedError
    monkeypatch.setattr(
        web_internal_http,
        '_resolve_server_ledger_identity',
        lambda _svc: {'ledger_fingerprint': _TEST_FP},
    )
    exceptions = {'holding': HoldingMutationConflictError('private-path'), 'applying': EffectApplyingProtectedError('private-path'), 'missing': KeyError('private-path')}
    def fail(_svc):
        raise exceptions.get(error, ValueError(error))
    request = SimpleNamespace(
        headers={LEDGER_FINGERPRINT_HEADER: _TEST_FP},
        app=SimpleNamespace(state=SimpleNamespace(portfolio_service=SimpleNamespace(cash_flow_api_service=lambda: None))),
    )
    result = _call(request, fail, effect_operation=True)
    assert result.status_code == status
    payload = json.loads(result.body)
    assert payload['error_code'] == code and 'private-path' not in result.body.decode()
    mapped = mapped_error(result.status_code, payload['error_code'])
    assert mapped.status == status and mapped.code == web_code
    assert '日期、金额' not in mapped.message


def test_r2_generic_invalid_request_mapping_is_reachable():
    from src.web.write_client import mapped_error
    assert mapped_error(422, 'INVALID_REQUEST').message == '请核对填写内容与确认选项'
    assert mapped_error(422, 'INVALID_FX_EVIDENCE').message != mapped_error(422, 'INVALID_REQUEST').message


def test_manual_gateway_admission(tmp_path, monkeypatch):
    calls = []
    def forward(*args):
        calls.append(args)
        raise WriteError()
    monkeypatch.setattr(WriteClient, 'request', forward)
    client, headers = logged_client(tmp_path)
    base = '/api/accounts/acct_primary/manual-holdings'
    assert client.get(base).status_code == 200
    for query in ('include_zero=1', 'include_zero=True', 'x=true', 'include_zero=true&include_zero=false'):
        assert client.get(base+'?'+query).status_code == 400
    payload = dict(broker='中金财富', asset_id='ABC', asset_name='ABC', asset_type='a_stock', quantity='2', currency='CNY')
    assert client.post('/api/accounts/acct_hidden/manual-holdings', json=payload, headers=headers).status_code == 404
    for qty in (1, 1.2, True, 'NaN', 'Infinity', '1e3', '01', ''):
        assert client.post(base, json={**payload, 'quantity': qty}, headers=headers).status_code == 422
    response = client.post(base, json={**payload, 'asset_id': ' cny-futu-pending '}, headers=headers)
    assert response.status_code == 422 and response.json()['error_code'] == 'RESERVED_FUTU_ASSET'
    assert client.patch(base+'/id', json={'asset_id': 'X', 'expected_row_version': 1}, headers=headers).status_code == 400
    for version in (True, '1', 0, -1):
        assert client.request('DELETE', base+'/id', json={'confirm': True, 'expected_row_version': version}, headers=headers).status_code == 422
    for patch in ({'Origin': 'http://127.0.0.2:8767'}, {'X-CSRF-Token': ''}, {'Content-Type': 'text/plain'}):
        assert client.post(base, json=payload, headers={**headers, **patch}).status_code in (400, 403, 415)
    assert client.post(base, content='{"quantity":"1","quantity":"2"}', headers=headers).status_code == 400
    assert client.post(base, content='x'*65537, headers=headers).status_code == 413
    assert calls == []
    assert client.post(base, json=payload, headers=headers).status_code == 503
    assert len(calls) == 1


@pytest.mark.parametrize('code,status,target', [
    ('HOLDING_ALREADY_EXISTS', 409, 'HOLDING_ALREADY_EXISTS'),
    ('HOLDING_VERSION_CONFLICT', 409, 'VERSION_CONFLICT'),
    ('FUTU_MANAGED_HOLDING_READONLY', 409, 'FUTU_HOLDING_READONLY'),
    ('AMBIGUOUS_FUTU_BROKER_ALIAS', 409, 'FUTU_HOLDING_READONLY'),
    ('AMBIGUOUS_BROKER_NAME', 409, 'BROKER_NAME_CONFLICT'),
    ('RESERVED_FUTU_ASSET', 422, 'RESERVED_FUTU_ASSET'),
    ('EFFECT_APPLYING_IN_PROGRESS', 409, 'EFFECT_IN_PROGRESS'),
    ('ACCOUNT_ARCHIVED', 409, 'ACCOUNT_ARCHIVED'),
    ('ACCOUNT_NOT_FOUND', 404, 'ACCOUNT_NOT_FOUND'),
    ('HOLDING_NOT_FOUND', 404, 'RECORD_NOT_FOUND'),
])
def test_manual_error_mapping(code, status, target):
    from src.web.write_client import mapped_error
    result = mapped_error(status, code)
    assert result.status == status and result.code == target


@pytest.mark.parametrize('code', ['INVALID_HOLDING_PAYLOAD', 'INVALID_BROKER_IDENTITY', 'NUMERIC_PRECISION_EXCEEDED', 'CASH_PRECISION_EXCEEDED', 'INVALID_REQUEST'])
def test_r2_holding_validation_errors_have_holding_guidance(code):
    from src.web.write_client import mapped_error
    error = mapped_error(422, code, holding=True)
    assert error.status == 422 and '持仓' in error.message and '数量' in error.message
    assert '汇率证据' not in error.message


def test_p1b_internal_http_replay_and_409_compensation_sanitized(monkeypatch):
    from types import SimpleNamespace
    import src.service.web_internal_http as web_internal_http
    from src.service.web_internal_http import _call
    from src.web.write_client import mapped_error

    monkeypatch.setattr(
        web_internal_http,
        '_resolve_server_ledger_identity',
        lambda _svc: {'ledger_fingerprint': _TEST_FP},
    )
    request = SimpleNamespace(
        headers={LEDGER_FINGERPRINT_HEADER: _TEST_FP},
        app=SimpleNamespace(state=SimpleNamespace(portfolio_service=SimpleNamespace(cash_flow_api_service=lambda: None))),
    )

    # 1. Confirm passes through already_applied, idempotent_replay, and sanitized latest_effect outcome
    replay_resp = _call(request, lambda _svc: {
        'success': True,
        'already_applied': True,
        'idempotent_replay': True,
        'effect': {
            'effect_id': 'eff-1',
            'version': 2,
            'state': 'applied',
            'mode': 'apply',
            'target_source': 'estimated_current_plus_event',
            'before': [{'quantity': '0.00'}],
            'targets': [{'quantity': '100.00'}],
            'updated_at': '2026-12-21T10:30:00',
            'last_error': 'should-never-leak',
        },
    }, effect_operation=True)
    assert replay_resp.status_code == 200
    body = json.loads(replay_resp.body)
    assert body['already_applied'] is True and body['idempotent_replay'] is True
    assert body['latest_effect'] == {
        'effect_id': 'eff-1',
        'version': 2,
        'state': 'applied',
        'mode': 'apply',
        'target_source': 'estimated_current_plus_event',
        'outcome_kind': 'balance_adjusted',
        'outcome_detail': 'applied_delta',
        'balance_adjusted': True,
        'updated_at_bj': '2026-12-21 10:30 BJ',
    }
    assert 'should-never-leak' not in replay_resp.body.decode()

    # 2. compensation_pending and correction_required map to HTTP 409 (NOT 503) with zero raw error leak
    for status_name, expected_code, eff_state, expected_kind in [
        ('compensation_pending', 'EFFECT_COMPENSATION_PENDING', 'compensation_pending', 'failed'),
        ('correction_required', 'EFFECT_CORRECTION_REQUIRED', 'applied', 'balance_adjusted'),
    ]:
        resp = _call(request, lambda _svc, s=status_name, es=eff_state: {
            'success': False,
            'status': s,
            'error': 'Traceback /private/secret:8765',
            'effect': {
                'effect_id': 'eff-2',
                'version': 1,
                'state': es,
                'mode': 'apply',
                'target_source': 'estimated_current_plus_event',
                'before': [{'quantity': '0.00'}],
                'targets': [{'quantity': '50.00'}],
                'last_error': 'raw-secret',
                'updated_at': '2026-12-21T10:45:00',
            },
        }, effect_operation=True)
        assert resp.status_code == 409
        payload = json.loads(resp.body)
        assert payload['success'] is False and payload['error_code'] == expected_code
        assert payload['latest_effect']['outcome_kind'] == expected_kind
        assert 'secret' not in resp.body.decode() and '8765' not in resp.body.decode()
        mapped = mapped_error(resp.status_code, payload['error_code'])
        assert mapped.status == 409 and mapped.code == expected_code
        assert '日期、金额' not in mapped.message

    # 3. EFFECT_ALREADY_FINALIZED maps to sanitized 409
    finalized = mapped_error(409, 'EFFECT_ALREADY_FINALIZED')
    assert finalized.status == 409 and finalized.code == 'EFFECT_ALREADY_FINALIZED'
    assert '此前已完成确认' in finalized.message


def test_p1b_transport_preserves_202_pending_scan():
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(202)
            self.end_headers()
            self.wfile.write(json.dumps({
                'success': True,
                'record_id': 'cf_202',
                'discovery_status': 'pending_scan',
                'discovery_error': 'internal /private/secret',
            }).encode())
        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        status, data = WriteClient(
            f'http://127.0.0.1:{server.server_port}',
            8767,
            ledger_fingerprint=_TEST_FP,
        ).request(
            'POST', '/internal/web/v2/accounts/lx/cash-flows', {}, 'user'
        )
        assert status == 202
        assert data['discovery_status'] == 'pending_scan'
        assert 'discovery_error' not in data and 'secret' not in json.dumps(data)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_r1_proxy_dot_segment_rejection_error_mappings_v8_routes_and_password_rate_limit(tmp_path, monkeypatch):
    from src.web.write_client import mapped_error

    # DR-20 & DR-24: default 503 has zero parentheses; new 409 codes mapped cleanly; dot segments rejected
    default_err = WriteError()
    for ch in ('(', ')', '（', '）'):
        assert ch not in default_err.message
    for code in ('FX_CONFIRMATION_CONFLICT', 'CASH_FLOW_ROW_DRIFTED'):
        mapped = mapped_error(409, code)
        assert mapped.status == 409 and mapped.code == code
        for ch in ('(', ')', '（', '）'):
            assert ch not in mapped.message

    wc = WriteClient('http://127.0.0.1:9', 8767, ledger_fingerprint=_TEST_FP)
    for bad_path in (
        '/internal/web/v2/accounts/../other/cash-flows',
        '/internal/web/v2/accounts/./lx/cash-flows',
        '/internal/web/v2/accounts/lx/%2e%2e/cash-flows',
        '/internal/web/v1/accounts/lx/cash-flows',
    ):
        with pytest.raises(WriteError) as exc:
            wc.request('POST', bad_path, {}, 'user')
        assert exc.value.code == 'INVALID_REQUEST'

    # V8 BFF gateway routes: /delete-preview, /reconcile-fx, DELETE reversal params, 6-field USD auto_fx, Futu posted_date
    forwarded = []
    def fake_request(_self, method, path, payload, actor):
        forwarded.append((method, path, payload, actor))
        if path.endswith('/reconcile-fx'):
            return 200, {'success': True, 'updated': 0, 'still_pending': 0, 'timed_out': False}
        if path.endswith('/delete-preview'):
            return 200, {'success': True, 'requires_reversal_choice': False, 'mode': 'record_only'}
        return 200, {'success': True, 'record_id': 'cf_v8'}

    monkeypatch.setattr(WriteClient, 'request', fake_request)
    client, headers = logged_client(tmp_path)
    base = '/api/accounts/acct_primary/cash-flows'

    # 6-field foreign cash flow omits manual FX fields -> BFF normalizes FX keys to None for auto_fx
    r_usd = client.post(base, json={
        'flow_date': '2026-12-21', 'broker': '中金财富', 'amount': '50',
        'currency': 'USD', 'direction': 'DEPOSIT', 'client_request_id': 'req-v8-usd-6f',
    }, headers=headers)
    assert r_usd.status_code == 200
    assert forwarded[-1][2]['currency'] == 'USD' and forwarded[-1][2]['exchange_rate'] is None

    # Futu routine posted_date + arrival_confirmed without reference/posted_at passes gateway admission
    r_prev = client.post(base + '/effects/eff1/preview', json={'futu_posting': {'posted_date': '2026-12-21', 'arrival_confirmed': True}}, headers=headers)
    assert r_prev.status_code == 200 and forwarded[-1][2]['futu_posting'] == {'posted_date': '2026-12-21', 'arrival_confirmed': True}

    # /delete-preview & DELETE atomic reversal params
    r_dp = client.post(base + '/cf1/delete-preview', json={'external_action': 'apply_delta'}, headers=headers)
    assert r_dp.status_code == 200 and forwarded[-1][1].endswith('/cash-flows/cf1/delete-preview')
    r_del = client.request('DELETE', base + '/cf1', json={
        'expected_updated_at_utc': '2026-12-21T00:00:00Z', 'confirm': True,
        'reversal_action': 'apply_delta', 'auto_close_delete_effect': True,
    }, headers=headers)
    assert r_del.status_code == 200 and forwarded[-1][2]['auto_close_delete_effect'] is True

    # /reconcile-fx
    r_rec = client.post(base + '/reconcile-fx', json={}, headers=headers)
    assert r_rec.status_code == 200 and forwarded[-1][1].endswith('/cash-flows/reconcile-fx')

    # DR-23: POST /api/password rate-limits repeated failed attempts with 429
    statuses = []
    for _ in range(11):
        resp = client.post('/api/password', json={
            'current_password': 'wrong-password-123',
            'new_password': 'new-password-456',
            'confirmation': 'new-password-456',
        }, headers=headers)
        statuses.append(resp.status_code)
    assert 429 in statuses, statuses
