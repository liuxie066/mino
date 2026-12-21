"""Offline tests enforcing zero heavy dependency imports and zero business DB mutation."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN_MODULES = (
    "src.config",
    "src.app",
    "src.service",
    "src.service.application",
    "src.pricing",
    "src.feishu",
    "futu",
    "lark_oapi",
    "requests",
    "jsonschema",
)


def test_zero_heavy_dependency_imports_in_fresh_python_process(tmp_path: Path):
    """Run full web import + FastAPI auth/static/range cycle in an isolated Python process."""
    state_dir = tmp_path / "web-state"
    data_dir = tmp_path / "business-data"
    data_dir.mkdir()
    business_db = data_dir / "portfolio.sqlite3"
    conn = sqlite3.connect(business_db)
    try:
        conn.execute("CREATE TABLE accounts (account_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO accounts VALUES ('acct_a')")
        conn.commit()
    finally:
        conn.close()

    before_sha = hashlib.sha256(business_db.read_bytes()).hexdigest()
    before_mtime = business_db.stat().st_mtime_ns

    script = f"""
import json, re, sys
from pathlib import Path
from fastapi.testclient import TestClient

sys.path.insert(0, {str(ROOT)!r})

import src.web
import src.web.network
import src.web.config
import src.web.auth
import src.web.app
import src.web.write_client
import scripts.serve_web

from src.web.config import load_web_settings
from src.web.auth import AuthStore
from src.web.app import create_app

settings = load_web_settings(
    environ={{
        "PM_WEB_STATE_DIR": {str(state_dir)!r},
        "PM_DATA_DIR": {str(data_dir)!r},
    }},
    repo_root=Path({str(ROOT)!r}),
)
auth = AuthStore.initialize(settings.auth_db_path, "pw-zero-heavy-1", username="user")
app = create_app(settings, auth)

class _Peer:
    def __init__(self, inner):
        self.inner = inner
    async def __call__(self, scope, receive, send):
        s = dict(scope)
        if s["type"] == "http":
            s["client"] = ("127.0.0.1", 50000)
            s["server"] = ("127.0.0.1", settings.port)
        await self.inner(s, receive, send)

client = TestClient(_Peer(app), base_url=f"http://127.0.0.1:{{settings.port}}")
assert client.get("/login").status_code == 200
assert client.get("/static/media/shore.mp4", headers={{"Range": "bytes=0-63"}}).status_code == 206

body = json.dumps({{"username": "user", "password": "pw-zero-heavy-1"}})
r = client.post(
    "/login",
    content=body,
    headers={{
        "Origin": f"http://127.0.0.1:{{settings.port}}",
        "Content-Type": "application/json",
        "Content-Length": str(len(body)),
    }},
)
assert r.status_code == 200
home = client.get("/")
assert home.status_code == 200
csrf = re.search(r'<meta name="csrf-token" content="([^"]+)"', home.text).group(1)

logout_r = client.post(
    "/api/logout",
    content="{{}}",
    headers={{
        "Origin": f"http://127.0.0.1:{{settings.port}}",
        "Content-Type": "application/json",
        "Content-Length": "2",
        "X-CSRF-Token": csrf,
    }},
)
assert logout_r.status_code == 200

loaded = sorted(sys.modules.keys())
print(json.dumps({{"loaded": loaded}}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    loaded = set(json.loads(proc.stdout)["loaded"])

    violations = [
        mod
        for mod in FORBIDDEN_MODULES
        if mod in loaded or any(name.startswith(mod + ".") for name in loaded)
    ]
    assert violations == [], f"Forbidden heavy modules imported: {violations}"

    # Verify business portfolio.sqlite3 was untouched (zero write)
    assert hashlib.sha256(business_db.read_bytes()).hexdigest() == before_sha
    assert business_db.stat().st_mtime_ns == before_mtime


def test_pm_web_auth_init_imports_zero_heavy_modules(tmp_path: Path):
    state_dir = tmp_path / "cli-state"
    data_dir = tmp_path / "cli-data"

    script = f"""
import getpass, json, sys
sys.path.insert(0, {str(ROOT)!r})
from scripts import pm as pm_cli

answers = iter(["cli-pass-01", "cli-pass-01"])
getpass.getpass = lambda _p="": next(answers)

rc = pm_cli.main([
    "web", "auth", "init",
    "--username", "user",
    "--state-dir", {str(state_dir)!r},
    "--json",
])
assert rc == 0
print(json.dumps({{"loaded": sorted(sys.modules.keys())}}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        env={"PATH": "", "PM_DATA_DIR": str(data_dir)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    lines = [line for line in proc.stdout.splitlines() if line.strip().startswith('{"loaded"')]
    assert lines, proc.stdout
    loaded = set(json.loads(lines[-1])["loaded"])
    violations = [
        mod
        for mod in FORBIDDEN_MODULES
        if mod in loaded or any(name.startswith(mod + ".") for name in loaded)
    ]
    assert violations == [], f"Forbidden heavy modules imported by pm web auth init: {violations}"


def test_write_client_only_stdlib_and_web_no_forbidden_imports():
    import ast
    import sys
    tree = ast.parse((ROOT/'src/web/write_client.py').read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(alias.name.split('.')[0] in sys.stdlib_module_names for alias in node.names)
        if isinstance(node, ast.ImportFrom):
            assert node.module.split('.')[0] in sys.stdlib_module_names
    for file in (ROOT/'src/web').rglob('*.py'):
        tree = ast.parse(file.read_text())
        names = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.extend(a.name for a in node.names)
            if isinstance(node, ast.ImportFrom):
                names.append(node.module or '')
        assert not any(n == f or n.startswith(f+'.') for n in names for f in (*FORBIDDEN_MODULES, 'httpx'))


def test_r3_bad_effect_is_isolated_from_normal_pending_rows(tmp_path):
    from fastapi.testclient import TestClient
    from tests.test_web_login_ui import _make_app, _PeerASGI
    from src.web.repository import WebRepository

    settings, _, app = _make_app(tmp_path)
    client = TestClient(_PeerASGI(app), base_url='http://127.0.0.1:8767')
    assert client.post('/login', json={'username': 'user', 'password': 'initial-pw-123'},
                       headers={'Origin': 'http://127.0.0.1:8767'}).status_code == 200
    normal = {'account': 'acct_primary', 'broker': 'broker_a', 'currency': 'CNY',
              'flow_date': '2026-12-18', 'signed_amount': '100'}
    with sqlite3.connect(settings.effects_db_path) as db:
        db.execute('CREATE TABLE cash_flow_effects(record_id TEXT,effect_id TEXT,account TEXT,effect_kind TEXT,state TEXT,mode TEXT,version INTEGER,source_json TEXT,confirmation_json TEXT)')
        db.executemany('INSERT INTO cash_flow_effects VALUES (?,?,?,?,?,?,?,?,?)', [
            ('acct_primary0', 'bad-effect', 'acct_primary', 'cash_flow', 'blocked', 'apply', 1, '{}', '{}'),
            ('acct_primary1', 'good-effect', 'acct_primary', 'cash_flow', 'pending', 'apply', 1, json.dumps(normal), '{}'),
        ])
    for source, confirmation in [
        ({**normal, 'signed_amount': value}, {}) for value in ('bad_amount', ' ', 'NaN', 'Infinity')
    ] + [([], {}), (None, {}), (normal, []), (normal, None)]:
        with sqlite3.connect(settings.effects_db_path) as db:
            db.execute('UPDATE cash_flow_effects SET source_json=?,confirmation_json=? WHERE effect_id=?',
                       (json.dumps(source), json.dumps(confirmation), 'bad-effect'))
        response = client.get('/api/accounts/acct_primary/cash-flows')
        assert response.status_code == 200, response.text
        data = response.json()
        assert data == WebRepository(settings).read('cash_flows', 'acct_primary')
        assert data['effects_available'] is True
        rows = {r['record_id']: r for r in data['items']}
        effects = {r['effect_id']: r for r in data['pending_effects']}
        bad = effects['bad-effect']
        assert not bad['can_confirm_effect'] and not bad['requires_external_action'] and not bad['requires_futu_posting']
        assert bad['operation_legs'] == []
        good = effects['good-effect']
        assert good['can_confirm_effect'] and good['requires_external_action']
        assert good['operation_legs'] == [{'broker': 'broker_a', 'currency': 'CNY', 'delta': '100'}]
        assert rows['acct_primary1']['latest_effect'] == good and rows['acct_primary1']['can_confirm_effect']
        assert rows['acct_primary0']['latest_effect'] == bad and not rows['acct_primary0']['can_confirm_effect']
