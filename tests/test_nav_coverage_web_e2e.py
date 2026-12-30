"""Slice 5 / T12 end-to-end tests: real local loopback API + long-lived Web server clock advance +
ABA account switch isolation + real headless Chrome desktop/mobile/normal UI verification.

Strictly isolated inside WT2 `.data/test-isolation/`. Zero Feishu, zero OpenD, zero external network.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
import json
from pathlib import Path
import socket
import subprocess
import threading
import time
import urllib.request
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest
import uvicorn
import websockets
import yaml

from src import config
from src.app.nav_finality import NavWriteContext
from src.app.operation_state import OperationStateStore
from src.domain.snapshot_contracts import SnapshotWriteAuthority
from src.models import AssetType, Holding
from src.portfolio import PortfolioManager
from src.service.application import PortfolioService
from src.service.http import create_app as create_api_app
from src.storage.sqlite.backup import init_sqlite_storage
from src.storage.sqlite.storage import SqliteStorage
from src.web.app import create_app as create_web_app
from src.web.auth import AuthStore
from src.web.config import NetworkPolicy, RateLimitConfig, WebSettings
from src.web.repository import WebRepository
from tests.test_web_login_ui import CHROME_BINARY, _PeerASGI


BJ = ZoneInfo("Asia/Shanghai")


def _bj_utc(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=BJ).astimezone(timezone.utc)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _seed_nav(
    storage: SqliteStorage,
    portfolio: PortfolioManager,
    *,
    account: str,
    nav_date: date,
    cash: float,
    finality_status: str = "initial",
    write_reason: str = "nav_initialization",
) -> None:
    from src.app.business_calendar_service import BusinessCalendarService

    h = Holding(
        asset_id="CNY-CASH",
        asset_name="人民币现金",
        asset_type=AssetType.CASH,
        account=account,
        broker="平安",
        quantity=cash,
        currency="CNY",
    )
    storage.upsert_holding(h)
    cal = BusinessCalendarService.from_static_exchange_calendar()
    norm = portfolio.valuation_service.calculate_normalized_valuation(
        account=account,
        fetch_prices=False,
        holdings=[h],
        price_snapshot={"CNY-CASH": {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"}},
        holdings_provenance={"source": "test_seed", "normalized_holdings_digest": "0" * 64},
        option_nav_date=nav_date,
        calendar=cal,
    )
    run_id = f"seed:{account}:{nav_date.isoformat()}"
    ds = portfolio.build_cash_flow_dataset(account=account, nav_date=nav_date, run_id=run_id, calendar=cal)
    writer = "init-nav" if finality_status == "initial" else "daily-nav-job"
    plan = portfolio.snapshot_service.plan_exact_set(account=account, as_of=nav_date.isoformat(), normalized_valuation=norm)
    ctx = NavWriteContext(status=finality_status, writer=writer, write_reason=write_reason, nav_date=nav_date, run_id=run_id)
    auth = SnapshotWriteAuthority(
        account=account, as_of=nav_date.isoformat(), run_id=run_id, issuer=writer,
        overwrite_existing=False, confirmed=True, target_digest=plan.target_digest,
    )
    portfolio.record_nav(
        account,
        valuation=norm.to_portfolio_valuation(),
        normalized_valuation=norm,
        nav_date=nav_date,
        persist=True,
        overwrite_existing=False,
        dry_run=False,
        run_id=run_id,
        cash_flow_dataset=ds,
        nav_write_context=ctx,
        snapshot_write_authority=auth,
    )


def _setup_web_and_api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    web_state_dir = tmp_path / "web_state"
    web_state_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "portfolio.sqlite3"
    op_db = data_dir / "mino_operation_state.sqlite3"
    eff_db = data_dir / "cash_flow_effects.sqlite3"

    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_SQLITE_DB_PATH", str(db_path))
    monkeypatch.setattr(config, "get_data_dir", lambda: data_dir)

    cfg_map = {
        "storage.backend": "sqlite",
        "storage.sqlite.db_path": str(db_path),
        "nav.accounts": ["acct_gap", "acct_healthy"],
        "nav.calendar_source": "static",
        "futu.profiles": {},
        "notifications.feishu.enabled": False,
        "cash_flow.effects.cutover_date": "2026-04-01",
        "nav.auto_recovery.accounts": {},
        "pricing.historical_agent_supplement": {"enabled": False},
    }
    orig_get = config.get
    monkeypatch.setattr(config, "get", lambda k, d=None: cfg_map[k] if k in cfg_map else orig_get(k, d))

    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-04-01", confirm=True)
    storage = SqliteStorage(db_path=db_path)
    storage.accounts.create_account(account_id="acct_gap", display_name="缺日测试账户", sync_mode="manual", nav_enabled=True)
    storage.accounts.create_account(account_id="acct_healthy", display_name="正常账户", sync_mode="manual", nav_enabled=True)
    op_store = OperationStateStore(op_db)
    portfolio = PortfolioManager(storage=storage)
    portfolio.nav_record_service._operation_state_store = op_store

    # Seed acct_gap with Wed 03-18 (initial) + Thu 2026-03-19 (final), so on Tue 2026-03-24, Fri 03-20 & Mon 03-23 are missed!
    _seed_nav(storage, portfolio, account="acct_gap", nav_date=date(2026, 3, 18), cash=1000.0, finality_status="initial")
    _seed_nav(storage, portfolio, account="acct_gap", nav_date=date(2026, 3, 19), cash=1000.0, finality_status="final", write_reason="canonical_daily_nav_job")

    # Seed acct_healthy with Thu 03-19, Fri 03-20, Mon 03-23 (completely healthy on Tue 03-24!)
    _seed_nav(storage, portfolio, account="acct_healthy", nav_date=date(2026, 3, 19), cash=2000.0, finality_status="initial")
    _seed_nav(storage, portfolio, account="acct_healthy", nav_date=date(2026, 3, 20), cash=2000.0, finality_status="final", write_reason="canonical_daily_nav_job")
    _seed_nav(storage, portfolio, account="acct_healthy", nav_date=date(2026, 3, 23), cash=2000.0, finality_status="final", write_reason="canonical_daily_nav_job")

    op_store.upsert_nav_schedule_state(
        status="enabled_healthy",
        user_disabled=False,
        backend="launchd",
        unit_id="com.liuxie.mino.nav-morning",
        details={
            "next_run_at_bj": "2026-03-24T08:10:00+08:00",
            "hour": 8,
            "minute": 10,
            "iso_weekdays": [1, 2, 3, 4, 5, 6],
            "rule_verified": True,
            "timezone": "Asia/Shanghai",
        },
    )

    auth = AuthStore.initialize(web_state_dir / "auth.sqlite3", "initial-pw-123", username="user")
    return {
        "data_dir": data_dir,
        "web_state_dir": web_state_dir,
        "db_path": db_path,
        "op_db": op_db,
        "eff_db": eff_db,
        "storage": storage,
        "op_store": op_store,
        "portfolio": portfolio,
        "auth": auth,
    }


def _make_web_settings(env: dict, *, port: int) -> WebSettings:
    return WebSettings(
        network=NetworkPolicy("127.0.0.1", ["127.0.0.1/32", "::1/128"]),
        port=port,
        state_dir=env["web_state_dir"],
        auth_db_path=env["web_state_dir"] / "auth.sqlite3",
        data_dir=env["data_dir"],
        sqlite_db_path=env["db_path"],
        effects_db_path=env["eff_db"],
        operation_state_db_path=env["op_db"],
        visible_accounts=("acct_gap", "acct_healthy"),
        default_account="acct_gap",
        rate_limit=RateLimitConfig(),
        session_ttl_seconds=43200,
        api_base_url="http://127.0.0.1:8765",
    )


# ==============================================================================
# T12(a)-1: Real local loopback HTTP API endpoints (/api/v1/nav/coverage, /schedule/status,
#           /nav/holdings-evidence, /nav/recover) without Feishu
# ==============================================================================

def test_t12_loopback_http_api_coverage_schedule_evidence_and_recover(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_web_and_api_env(tmp_path, monkeypatch)
    service = PortfolioService(
        storage=env["storage"],
        operation_state_store=env["op_store"],
        now_utc_factory=lambda: _bj_utc(2026, 3, 24, 8, 30),
        run_date_factory=lambda: date(2026, 3, 24),
    )
    api_app = _PeerASGI(create_api_app(service=service), port=8765)
    client = TestClient(api_app)

    # 1. GET /api/v1/nav/coverage (read-only)
    cov_resp = client.get("/api/v1/nav/coverage", params={
        "account": "acct_gap",
        "run_date": "2026-03-24",
        "now_utc": _bj_utc(2026, 3, 24, 8, 30).isoformat(),
    })
    assert cov_resp.status_code == 200
    cov = cov_resp.json()
    assert cov["success"] is True
    assert cov["overall_status"] == "attention"
    assert [i["date"] for i in cov["issues"]] == ["2026-03-20", "2026-03-23"]

    # 2. GET /api/v1/schedule/status
    sched_resp = client.get("/api/v1/schedule/status")
    assert sched_resp.status_code == 200
    assert sched_resp.json()["success"] is True
    assert "schedule" in sched_resp.json()

    # 3. POST /api/v1/nav/holdings-evidence (dry-run, then apply+confirm)
    ev_payload = {
        "schema_version": "mino.historical_holdings_evidence.v1",
        "mode": "window_change_declaration",
        "account": "acct_gap",
        "base_snapshot_date": "2026-03-19",
        "end_date": "2026-03-23",
        "covered_brokers": ["平安"],
        "no_position_changes": True,
        "events": [],
        "source": "stmt",
        "evidence_ref": "api-ev-1",
        "attested_at": "2026-03-24T08:00:00+08:00",
    }
    r_dry = client.post("/api/v1/nav/holdings-evidence", json={"account": "acct_gap", "evidence": ev_payload, "dry_run": True})
    assert r_dry.status_code == 200 and r_dry.json()["status"] == "dry_run"

    r_no_confirm = client.post("/api/v1/nav/holdings-evidence", json={"account": "acct_gap", "evidence": ev_payload, "dry_run": False, "confirm": False})
    assert r_no_confirm.status_code == 200 and r_no_confirm.json()["success"] is False

    r_save = client.post("/api/v1/nav/holdings-evidence", json={"account": "acct_gap", "evidence": ev_payload, "dry_run": False, "confirm": True})
    assert r_save.status_code == 200 and r_save.json()["status"] == "saved"

    # 4. POST /api/v1/nav/recover (dry-run preview succeeds with zero writes, write+confirm recovers!)
    rec_dry = client.post("/api/v1/nav/recover", json={
        "account": "acct_gap",
        "dry_run": True,
        "run_date": "2026-03-24",
        "now_utc": _bj_utc(2026, 3, 24, 8, 30).isoformat(),
    })
    assert rec_dry.status_code == 200 and rec_dry.json()["status"] == "dry_run"
    assert env["storage"].get_nav_on_date("acct_gap", date(2026, 3, 20)) is None

    # 4a. External clock override on formal write POST /api/v1/nav/recover MUST be rejected (HTTP 422)!
    rec_forged_clock = client.post("/api/v1/nav/recover", json={
        "account": "acct_gap",
        "dry_run": False,
        "confirm": True,
        "run_date": "2026-03-24",
        "now_utc": _bj_utc(2026, 3, 24, 8, 30).isoformat(),
    })
    assert rec_forged_clock.status_code == 422

    # 4b. Formal write without external clock override uses server clock and recovers cleanly!
    rec_write = client.post("/api/v1/nav/recover", json={
        "account": "acct_gap",
        "dry_run": False,
        "confirm": True,
    })
    assert rec_write.status_code == 200 and rec_write.json()["success"] is True
    assert rec_write.json()["recovered_dates"] == ["2026-03-20", "2026-03-23"]


# ==============================================================================
# T12(a)-2: Long-lived Web server clock advance across days without restart/job
# ==============================================================================

def test_t12_long_lived_web_clock_advance_live_policy_and_recovery_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_web_and_api_env(tmp_path, monkeypatch)
    clock = {"now": _bj_utc(2026, 3, 20, 8, 0)}  # Fri 08:00 BJ -> Thu 03-19 is latest, ZERO gaps!

    settings = _make_web_settings(env, port=8769)
    repo = WebRepository(
        settings,
        now_utc_factory=lambda: clock["now"],
        run_date_factory=lambda: clock["now"].astimezone(BJ).date(),
    )

    # 1. Fri 08:00 BJ: acct_gap has NO anomaly (Thu 03-19 is initialized, Fri 03-20 is not_due)
    ov_day1 = repo.read("overview", "acct_gap")
    assert ov_day1["nav_coverage_summary"]["show_alert"] is False

    # 2. Advance simulated clock 4 days to Tue 2026-03-24 08:30 BJ WITHOUT restarting or running any job!
    clock["now"] = _bj_utc(2026, 3, 24, 8, 30)
    ov_day5 = repo.read("overview", "acct_gap")
    assert ov_day5["nav_coverage_summary"]["show_alert"] is True
    assert ov_day5["nav_coverage_summary"]["issue_count"] == 2
    assert ov_day5["nav_coverage_summary"]["latest_final_date"] == "2026-03-19"

    # 3. Same-day live policy update (without touching nav_history!) is immediately reflected
    env["op_store"].set_account_recovery_policy("acct_gap", enabled=True, actor="test")
    hist = repo.read("nav_history", "acct_gap", range="all")
    assert hist["nav_coverage"]["auto_recovery_enabled"] is True
    assert hist["nav_coverage"]["schedule_state"]["status"] == "enabled_healthy"

    # 4. After missing days are recovered, overview alert immediately disappears!
    _seed_nav(env["storage"], env["portfolio"], account="acct_gap", nav_date=date(2026, 3, 20), cash=1000.0, finality_status="final", write_reason="canonical_daily_nav_job")
    _seed_nav(env["storage"], env["portfolio"], account="acct_gap", nav_date=date(2026, 3, 23), cash=1000.0, finality_status="final", write_reason="canonical_daily_nav_job")
    ov_recovered = repo.read("overview", "acct_gap")
    assert ov_recovered["nav_coverage_summary"]["show_alert"] is False


# ==============================================================================
# T12(b,c,d): Real Chrome E2E — Desktop (1440/1180 light & dark), Mobile (390/320),
#             Normal state zero footprint, Drawer direct jump, Esc focus, ABA switch
# ==============================================================================

@pytest.mark.skipif(not CHROME_BINARY.exists(), reason="System Chrome not available")
def test_t12_real_chrome_desktop_mobile_normal_drawer_and_aba_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    env = _setup_web_and_api_env(tmp_path, monkeypatch)
    fixed_now = _bj_utc(2026, 3, 24, 8, 30)
    web_port = _find_free_port()
    cdp_port = _find_free_port()

    settings = _make_web_settings(env, port=web_port)
    repo = WebRepository(
        settings,
        now_utc_factory=lambda: fixed_now,
        run_date_factory=lambda: date(2026, 3, 24),
    )
    web_app = create_web_app(settings, env["auth"], repository=repo)

    uv_cfg = uvicorn.Config(
        web_app,
        host="127.0.0.1",
        port=web_port,
        proxy_headers=False,
        forwarded_allow_ips=[],
        access_log=False,
        log_level="error",
    )
    server = uvicorn.Server(uv_cfg)
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    base_url = f"http://127.0.0.1:{web_port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/login", timeout=1.0) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.1)

    chrome_profile = tmp_path / "chrome_profile"
    chrome_profile.mkdir(parents=True, exist_ok=True)
    chrome_proc = subprocess.Popen(
        [
            str(CHROME_BINARY),
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--use-mock-keychain",
            "--password-store=basic",
            "--no-proxy-server",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1, EXCLUDE [::1]",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={chrome_profile}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        ws_url = None
        cdp_deadline = time.monotonic() + 10.0
        while time.monotonic() < cdp_deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.0) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                page_target = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                if page_target:
                    ws_url = page_target["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.1)
        assert ws_url is not None, "Chrome CDP failed to start"

        async def _drive():
            console_errors: list[str] = []
            runtime_exceptions: list[str] = []
            msg_id = 0

            async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
                async def send_cmd(method: str, params: dict | None = None):
                    nonlocal msg_id
                    msg_id += 1
                    cid = msg_id
                    await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                    while True:
                        raw = await ws.recv()
                        msg = json.loads(raw)
                        if msg.get("id") == cid:
                            if "error" in msg:
                                raise RuntimeError(f"CDP {method} error: {msg['error']}")
                            return msg.get("result", {})
                        ev = msg.get("method")
                        ep = msg.get("params", {})
                        if ev == "Runtime.consoleAPICalled" and ep.get("type") == "error":
                            console_errors.append(str(ep.get("args")))
                        elif ev == "Runtime.exceptionThrown":
                            runtime_exceptions.append(str(ep))

                async def eval_js(expr: str):
                    res = await send_cmd("Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True})
                    if "exceptionDetails" in res:
                        raise AssertionError(f"JS exception: {res['exceptionDetails']}")
                    return res.get("result", {}).get("value")

                async def wait_until(expr: str, timeout: float = 8.0):
                    end = time.monotonic() + timeout
                    while time.monotonic() < end:
                        v = await eval_js(expr)
                        if v:
                            return v
                        await asyncio.sleep(0.08)
                    raise AssertionError(f"Timed out waiting for: {expr}")

                await send_cmd("Page.enable")
                await send_cmd("Runtime.enable")
                await send_cmd("Page.addScriptToEvaluateOnNewDocument", {
                    "source": (
                        "window.__cspViolations = [];"
                        "document.addEventListener('securitypolicyviolation', e => window.__cspViolations.push(e.violatedDirective));"
                    )
                })
                await send_cmd("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
                await send_cmd("Page.navigate", {"url": f"{base_url}/login"})
                await wait_until("document.readyState === 'complete' && !!document.getElementById('login-form')")

                # Login
                await eval_js(
                    "(() => { document.getElementById('username').value = 'user'; "
                    "document.getElementById('password').value = 'initial-pw-123'; "
                    "document.getElementById('login-form').requestSubmit(); })()"
                )
                await wait_until("Boolean(document.body) && window.location.pathname === '/' && document.body.dataset.page === 'workspace'")

                # 1. Desktop 1440 light: acct_gap shows light amber overview alert (no parentheses / jargon)
                alert_text = await wait_until(
                    "(() => { const el = document.getElementById('overview-nav-coverage-alert'); "
                    "return (el && !el.hidden) ? document.getElementById('overview-nav-coverage-text').textContent : ''; })()"
                )
                assert "2" in alert_text and "2026-03-19" in alert_text
                assert "(" not in alert_text and ")" not in alert_text and "finality" not in alert_text

                # Click alert -> opens #history-dialog straight to structured gap summary!
                await eval_js("document.getElementById('overview-go-history').click()")
                banner_text = await wait_until(
                    "(() => { const d = document.getElementById('history-dialog'); "
                    "const b = document.getElementById('history-gap-banner'); "
                    "return (d && d.open && b && !b.hidden) ? b.textContent : ''; })()"
                )
                assert "2026-03-19" in banner_text
                assert "2026-03-20" in banner_text
                assert "2026-03-23" in banner_text
                assert "自动补算未开启" in banner_text
                # At 2026-03-24 08:30 BJ, 08:10 on 03-24 has passed -> live next run advances to 2026-03-25 08:10!
                assert "定时任务运行中" in banner_text and "2026-03-25 08:10" in banner_text

                # Press Escape -> closes drawer and restores focus to #overview-go-history
                await send_cmd("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
                await send_cmd("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
                await wait_until("!document.getElementById('history-dialog').open")
                focused_id = await eval_js("document.activeElement && document.activeElement.id")
                assert focused_id == "overview-go-history"

                # Verify dark theme + 1180px desktop zero horizontal overflow
                await send_cmd("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": "dark"}]})
                await send_cmd("Emulation.setDeviceMetricsOverride", {"width": 1180, "height": 820, "deviceScaleFactor": 1, "mobile": False})
                assert await eval_js("document.documentElement.scrollWidth <= window.innerWidth")

                # 2. Mobile 390px and 320px: touch >= 44px and zero overflow (Overview + Drawer)
                for mob_w, mob_h in ((390, 844), (320, 568)):
                    await send_cmd("Emulation.setDeviceMetricsOverride", {"width": mob_w, "height": mob_h, "deviceScaleFactor": 2, "mobile": True})
                    await send_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True})
                    mob_check = await eval_js(
                        "(() => { const btn = document.getElementById('overview-go-history'); "
                        "const r = btn.getBoundingClientRect(); "
                        "return { h: r.height, overflow: document.documentElement.scrollWidth - window.innerWidth }; })()"
                    )
                    assert mob_check["h"] >= 44, f"mobile {mob_w}px button height {mob_check['h']} < 44"
                    assert mob_check["overflow"] <= 0, f"mobile {mob_w}px overview horizontal overflow {mob_check['overflow']}"

                    await eval_js("document.getElementById('overview-go-history').click()")
                    await wait_until("document.getElementById('history-dialog').open")
                    drawer_overflow = await eval_js("document.documentElement.scrollWidth - window.innerWidth")
                    assert drawer_overflow <= 0, f"mobile {mob_w}px drawer horizontal overflow {drawer_overflow}"
                    await eval_js("document.getElementById('history-close').click()")
                    await wait_until("!document.getElementById('history-dialog').open")

                await send_cmd("Emulation.setTouchEmulationEnabled", {"enabled": False})
                await send_cmd("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})

                # 3. ABA Account Switch (acct_gap -> acct_healthy -> acct_gap -> acct_healthy)
                # Switch to acct_healthy (NORMAL state -> ZERO alert footprint!)
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_healthy'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until(
                    "document.getElementById('investment-account').value === 'acct_healthy' "
                    "&& document.getElementById('overview-nav-coverage-alert').hidden === true"
                )
                healthy_rect = await eval_js("document.getElementById('overview-nav-coverage-alert').getBoundingClientRect().height")
                assert healthy_rect == 0

                # Open history drawer on healthy account -> gap banner MUST stay hidden!
                await eval_js("document.getElementById('history-btn').click()")
                await wait_until("document.getElementById('history-dialog').open")
                assert await eval_js("document.getElementById('history-gap-banner').hidden === true")
                await eval_js("document.getElementById('history-close').click()")
                await wait_until("!document.getElementById('history-dialog').open")

                # Switch back to acct_gap -> alert reappears, then back to acct_healthy -> disappears cleanly!
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_gap'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until("document.getElementById('overview-nav-coverage-alert').hidden === false")

                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_healthy'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until("document.getElementById('overview-nav-coverage-alert').hidden === true")

                csp_violations = await eval_js("window.__cspViolations || []")
                assert csp_violations == [], f"CSP violations: {csp_violations}"
                assert console_errors == [], f"Console errors: {console_errors}"
                assert runtime_exceptions == [], f"Runtime exceptions: {runtime_exceptions}"

        asyncio.run(_drive())
    finally:
        chrome_proc.terminate()
        try:
            chrome_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            chrome_proc.kill()
        server.should_exit = True
        server_thread.join(timeout=5)


# ==============================================================================
# Finding 15: Real Chrome Desktop + Mobile E2E for initialization_required,
#             schedule-only anomaly, and >20 gap list expand toggle
# ==============================================================================

@pytest.mark.skipif(not CHROME_BINARY.exists(), reason="System Chrome not available")
def test_finding15_real_chrome_init_required_schedule_only_and_over20_expand(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "data_f15"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "portfolio.sqlite3"
    op_db = data_dir / "mino_operation_state.sqlite3"
    web_state = tmp_path / "web_state_f15"
    web_state.mkdir(parents=True, exist_ok=True)
    cfg_file = tmp_path / "config_f15.yaml"

    accounts = ["acct_init", "acct_sched_err", "acct_long_gap"]
    cfg_file.write_text(
        yaml.safe_dump({
            "storage": {"backend": "sqlite", "sqlite": {"path": str(db_path)}},
            "data": {"dir": str(data_dir)},
            "nav": {"accounts": accounts},
            "cash_flow": {"effects": {"cutover_date": "2026-01-01"}},
            "notifications": {"feishu": {"enabled": False}},
            "web": {
                "state_dir": str(web_state),
                "visible_accounts": accounts,
                "default_account": "acct_init",
            },
        }),
        encoding="utf-8",
    )
    init_sqlite_storage(db_path=db_path, data_dir=data_dir, cutover_date="2026-01-01", confirm=True)
    monkeypatch.setenv("MINO_CONFIG_FILE", str(cfg_file))
    monkeypatch.setenv("MINO_DATA_DIR", str(data_dir))
    monkeypatch.setenv("MINO_DISABLE_HOST_SCHEDULER", "1")
    config.reload_config()

    storage = SqliteStorage(db_path=db_path)
    op_store = OperationStateStore(op_db)
    for acct in accounts:
        storage.accounts.create_account(account_id=acct, display_name=acct, nav_enabled=True)

    # 1. acct_init: has positive holding, ZERO NAV rows -> initialization_required
    storage.upsert_holding(
        Holding(
            asset_id="CNY-CASH", asset_name="人民币现金", asset_type=AssetType.CASH,
            account="acct_init", broker="平安", quantity=1000.0, currency="CNY",
        )
    )

    class _OfflinePriceFetcher:
        def fetch_batch(self, codes, **_kw):
            return {c: {"price": 1.0, "cny_price": 1.0, "currency": "CNY", "source": "fixed"} for c in codes}

    pm = PortfolioManager(storage=storage, price_fetcher=_OfflinePriceFetcher())

    # 2. acct_sched_err: healthy NAV up to 2026-03-23, ZERO gaps, ONLY schedule_state broken!
    _seed_nav(storage, pm, account="acct_sched_err", nav_date=date(2026, 3, 20), cash=2000.0)
    _seed_nav(storage, pm, account="acct_sched_err", nav_date=date(2026, 3, 23), cash=2000.0, finality_status="final", write_reason="canonical_daily_nav_job")

    # 3. acct_long_gap: initial NAV on 2026-02-02, run on 2026-03-24 -> >25 missed business days!
    _seed_nav(storage, pm, account="acct_long_gap", nav_date=date(2026, 2, 2), cash=3000.0)

    # Mark OS schedule broken globally in op_store!
    op_store.upsert_nav_schedule_state(
        status="registered_broken",
        user_disabled=False,
        backend="launchd",
        unit_id="com.liuxie.mino.nav-morning",
        last_error="launchd plist exists but is not loaded",
    )

    auth = AuthStore.initialize(web_state / "auth" / "auth.sqlite3", "f15-secret-pass-2026", username="user")
    web_port = _find_free_port()
    cdp_port = _find_free_port()
    settings = WebSettings(
        network=NetworkPolicy("127.0.0.1", ["127.0.0.1/32", "::1/128"]),
        port=web_port,
        state_dir=web_state,
        auth_db_path=web_state / "auth" / "auth.sqlite3",
        data_dir=data_dir,
        sqlite_db_path=db_path,
        effects_db_path=data_dir / "cash_flow_effects.sqlite3",
        operation_state_db_path=op_db,
        session_ttl_seconds=3600,
        visible_accounts=tuple(accounts),
        default_account="acct_init",
        rate_limit=RateLimitConfig(),
        api_base_url="http://127.0.0.1:8765",
    )
    fixed_now = _bj_utc(2026, 3, 24, 8, 30)
    repo = WebRepository(
        settings,
        now_utc_factory=lambda: fixed_now,
        run_date_factory=lambda: date(2026, 3, 24),
    )
    web_app = create_web_app(settings, auth, repository=repo)
    uv_cfg = uvicorn.Config(
        web_app,
        host="127.0.0.1",
        port=web_port,
        proxy_headers=False,
        forwarded_allow_ips=[],
        access_log=False,
        log_level="error",
    )
    server = uvicorn.Server(uv_cfg)
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    base_url = f"http://127.0.0.1:{web_port}"
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{base_url}/login", timeout=1.0) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.1)

    chrome_profile = tmp_path / "chrome_profile_f15"
    chrome_profile.mkdir(parents=True, exist_ok=True)
    chrome_proc = subprocess.Popen(
        [
            str(CHROME_BINARY),
            "--headless=new",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-gpu",
            "--use-mock-keychain",
            "--password-store=basic",
            "--no-proxy-server",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost, EXCLUDE 127.0.0.1, EXCLUDE [::1]",
            f"--remote-debugging-port={cdp_port}",
            f"--user-data-dir={chrome_profile}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        ws_url = None
        cdp_deadline = time.monotonic() + 10.0
        while time.monotonic() < cdp_deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.0) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                page_target = next((t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), None)
                if page_target:
                    ws_url = page_target["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.1)
        assert ws_url is not None

        async def _drive():
            msg_id = 0
            async with websockets.connect(ws_url, max_size=8 * 1024 * 1024) as ws:
                async def send_cmd(method: str, params: dict | None = None):
                    nonlocal msg_id
                    msg_id += 1
                    cid = msg_id
                    await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                    while True:
                        msg = json.loads(await ws.recv())
                        if msg.get("id") == cid:
                            if "error" in msg:
                                raise RuntimeError(f"CDP {method} error: {msg['error']}")
                            return msg.get("result") or {}

                async def eval_js(expr: str):
                    res = await send_cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
                    if "exceptionDetails" in res:
                        raise RuntimeError(f"JS exception: {res['exceptionDetails']}")
                    return res.get("result", {}).get("value")

                async def wait_until(expr: str, timeout: float = 10.0):
                    end = time.monotonic() + timeout
                    while time.monotonic() < end:
                        if await eval_js(expr):
                            return
                        await asyncio.sleep(0.1)
                    raise AssertionError(f"Timed out waiting for: {expr}")

                await send_cmd("Page.enable")
                await send_cmd("Runtime.enable")
                await send_cmd("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
                await send_cmd("Page.navigate", {"url": f"{base_url}/login"})
                await wait_until("document.readyState === 'complete' && !!document.getElementById('login-form')")
                await eval_js(
                    "(() => { document.getElementById('username').value = 'user'; "
                    "document.getElementById('password').value = 'f15-secret-pass-2026'; "
                    "document.getElementById('login-form').requestSubmit(); })()"
                )
                await wait_until("Boolean(document.body) && window.location.pathname === '/' && document.body.dataset.page === 'workspace'")
                await wait_until("Boolean(document.getElementById('overview-nav-coverage-alert'))")

                # 1. acct_init -> initialization_required branch (NOT "有 0 个交易日"!)
                await wait_until("document.getElementById('overview-nav-coverage-alert').hidden === false")
                await eval_js("document.getElementById('overview-go-history').click()")
                await wait_until("document.getElementById('history-dialog').open && !document.getElementById('history-gap-banner').hidden")
                init_text = await eval_js("document.getElementById('history-gap-banner').textContent")
                assert "尚未完成首次净值初始化" in init_text
                assert "有 0" not in init_text
                await eval_js("document.getElementById('history-close').click()")
                await wait_until("!document.getElementById('history-dialog').open")

                # 2. acct_sched_err -> healthy NAV + schedule-only anomaly opens clear schedule banner!
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_sched_err'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until(
                    "document.getElementById('investment-account').value === 'acct_sched_err' "
                    "&& document.getElementById('overview-nav-coverage-alert').hidden === false"
                )
                await eval_js("document.getElementById('overview-go-history').click()")
                await wait_until("document.getElementById('history-dialog').open && !document.getElementById('history-gap-banner').hidden")
                sched_text = await eval_js("document.getElementById('history-gap-banner').textContent")
                assert "每日定时净值任务存在异常" in sched_text
                assert "not loaded" in sched_text
                await eval_js("document.getElementById('history-close').click()")
                await wait_until("!document.getElementById('history-dialog').open")

                # 3. acct_long_gap -> >20 missed dates shows 20 items + expand button -> click expands all -> mobile >=44px!
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_long_gap'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until(
                    "document.getElementById('investment-account').value === 'acct_long_gap' "
                    "&& document.getElementById('overview-nav-coverage-alert').hidden === false"
                )
                await eval_js("document.getElementById('overview-go-history').click()")
                await wait_until("document.getElementById('history-dialog').open && document.querySelectorAll('.history-gap-item').length === 20")
                assert await eval_js("Boolean(document.querySelector('.history-gap-expand-btn'))")
                await eval_js("document.querySelector('.history-gap-expand-btn').click()")
                await wait_until("document.querySelectorAll('.history-gap-item').length > 20")

                # Mobile viewport (390x844): expand button touch height >= 44px and zero horizontal overflow
                await send_cmd("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
                await send_cmd("Emulation.setTouchEmulationEnabled", {"enabled": True})
                mob_info = await eval_js(
                    "(() => { const b = document.querySelector('.history-gap-expand-btn'); "
                    "return { h: b.getBoundingClientRect().height, overflow: document.documentElement.scrollWidth - window.innerWidth }; })()"
                )
                assert mob_info["h"] >= 44
                assert mob_info["overflow"] <= 0

        asyncio.run(_drive())
    finally:
        chrome_proc.terminate()
        try:
            chrome_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            chrome_proc.kill()
        server.should_exit = True
        server_thread.join(timeout=5)
