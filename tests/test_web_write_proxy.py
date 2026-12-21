"""Gateway admission and direct transport redaction, fully offline."""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
import threading

from fastapi.testclient import TestClient
import pytest

from src.web.write_client import WriteClient, WriteError
from tests.test_web_login_ui import _make_app, _PeerASGI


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
            WriteClient(f'http://127.0.0.1:{server.server_port}', 8767).request('POST', '/internal/web/v1/accounts/lx/cash-flows', {}, 'user\r\n')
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
def test_r2_effect_errors_are_business_errors(error, status, code, web_code):
    from types import SimpleNamespace
    from src.service.web_internal_http import _call
    from src.web.write_client import mapped_error
    from src.domain.holding_mutations import HoldingMutationConflictError
    from src.app.cash_flow_effect_store import EffectApplyingProtectedError
    exceptions = {'holding': HoldingMutationConflictError('private-path'), 'applying': EffectApplyingProtectedError('private-path'), 'missing': KeyError('private-path')}
    def fail(_svc):
        raise exceptions.get(error, ValueError(error))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(portfolio_service=SimpleNamespace(cash_flow_api_service=lambda: None))))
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
