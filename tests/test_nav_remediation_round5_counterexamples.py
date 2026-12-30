"""Round-5 locked-scope counterexample & positive-path regression tests for #197.

Covers strictly the 3 remaining items from R4 review on HEAD 1b7af444:
1. Quote consensus: distinguish US market prefix (`US.` / `.US`) from specific US exchanges
   (`NASDAQ`, `NYSE`, `CBOE`, etc.) while keeping strict cross-market / cross-exchange rejections.
2. Linux systemd probe: accept real `install_linux.py` `ExecStart` via symlink `current -> releases/<ver>`
   matching resolved `expected_app_dir`, while rejecting wrong-instance / broken symlinks and
   marking unreadable/unverifiable targets as `unknown`.
3. Web overview banner (`site.js`): distinguish `unknown` schedule status ("状态/归属暂未核实")
   from confirmed `registered_broken` ("未正常启用") while keeping healthy accounts hidden.
"""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import subprocess
import threading
import time
import urllib.request

import pytest
import uvicorn
import websockets

from src.domain.nav.quote_evidence import RawSourceEvidence, evaluate_quote_consensus
from src.maintenance.schedule_manager import (
    LINUX_NAV_SERVICE_UNIT,
    LINUX_NAV_TIMER_UNIT,
    MACOS_NAV_MORNING_LABEL,
    CommandOutput,
    SystemdSystemReadOnlyBackend,
)
from src.web.app import create_app
from src.web.repository import WebRepository
from tests.test_nav_coverage_web_e2e import (
    _find_free_port,
    _make_web_settings,
    _setup_web_and_api_env,
)
from tests.test_web_login_ui import CHROME_BINARY


# ==============================================================================
# R5 Item 1 (orig 02): US market prefix (US. / .US) vs US exchanges (NASDAQ/NYSE)
# ==============================================================================

def test_r5_item1_us_market_prefix_with_us_exchange_and_cross_market_exchange_rejection():
    d = date(2026, 3, 20)

    def _dual(symbol: str, *, market: str, currency: str, exchange: str | None = None, **extra):
        cands = []
        for host, vendor in (("api.lseg.com", "refinitiv"), ("api.factset.com", "factset")):
            row = {
                "symbol": symbol,
                "market": market,
                "trade_date": d.isoformat(),
                "currency": currency,
                "adjustment_basis": "unadjusted",
                "origin_vendor": vendor,
                **({"exchange": exchange} if exchange is not None else {}),
                **extra,
            }
            cands.append(
                RawSourceEvidence(
                    source_url=f"https://{host}/api/quote",
                    fetched_at="2026-03-21T08:00:00Z",
                    format_kind="vendor_json",
                    raw_payload=json.dumps(row),
                )
            )
        return cands

    # Positive 1: Official NASDAQ single source with US.AAPL -> MUST BE ACCEPTED!
    official_us_aapl = RawSourceEvidence(
        source_url="https://www.nasdaq.com/api/quote/AAPL/historical",
        fetched_at="2026-03-21T08:00:00Z",
        format_kind="exchange_official_json",
        raw_payload=json.dumps({
            "exchange": "NASDAQ",
            "symbol": "US.AAPL",
            "market": "US",
            "trade_date": d.isoformat(),
            "close": "200.00",
            "currency": "USD",
            "adjustment_basis": "unadjusted",
        }),
        claimed_official=True,
    )
    res_us_official = evaluate_quote_consensus(
        [official_us_aapl],
        target_symbol="US.AAPL",
        target_market="US",
        target_date=d,
        expected_currency="USD",
        instrument_type="exchange_security",
    )
    assert res_us_official.status == "accepted", res_us_official
    assert res_us_official.accepted_price == Decimal("200")

    # Positive 2: AAPL.US + NYSE dual-source -> MUST BE ACCEPTED!
    res_us_nyse = evaluate_quote_consensus(
        _dual("AAPL.US", market="US", currency="USD", exchange="NYSE", close="200.00"),
        target_symbol="AAPL",
        target_market="US",
        target_date=d,
        expected_currency="USD",
        instrument_type="exchange_security",
    )
    assert res_us_nyse.status == "accepted", res_us_nyse
    assert res_us_nyse.accepted_price == Decimal("200")

    # Positive 3: US.AAPL + CBOE / XNAS dual-source -> MUST BE ACCEPTED!
    res_us_cboe = evaluate_quote_consensus(
        _dual("US.AAPL", market="US", currency="USD", exchange="CBOE", close="200.00"),
        target_symbol="AAPL",
        target_market="US",
        target_date=d,
        expected_currency="USD",
        instrument_type="exchange_security",
    )
    assert res_us_cboe.status == "accepted", res_us_cboe

    # Negative 1: US.AAPL + non-US exchange (SSE / HKEX) -> STILL REJECTED (exchange_mismatch)!
    for bad_ex in ("SSE", "SZSE", "HKEX"):
        res_bad_us = evaluate_quote_consensus(
            _dual("US.AAPL", market="US", currency="USD", exchange=bad_ex, close="200.00"),
            target_symbol="AAPL",
            target_market="US",
            target_date=d,
            expected_currency="USD",
            instrument_type="exchange_security",
        )
        assert res_bad_us.status == "invalid_candidates", (bad_ex, res_bad_us)
        assert all(r["reason"] == "exchange_mismatch" for r in res_bad_us.rejected_candidates)

    # Negative 2: CN dotless/dotted cross-exchange SH000001 / SH.000001 for SZ.000001 -> STILL REJECTED!
    for bad_cn_sym in ("SH000001", "SH.000001"):
        res_bad_cn = evaluate_quote_consensus(
            _dual(bad_cn_sym, market="CN", currency="CNY", close="3400.00"),
            target_symbol="SZ.000001",
            target_market="CN",
            target_date=d,
            expected_currency="CNY",
            instrument_type="exchange_security",
        )
        assert res_bad_cn.status == "invalid_candidates", (bad_cn_sym, res_bad_cn)
        assert all(r["reason"] == "exchange_mismatch" for r in res_bad_cn.rejected_candidates)

    # Negative 3: HK.00700 / HK00700 with SSE or NASDAQ -> STILL REJECTED!
    for bad_hk_sym, bad_hk_ex in (("HK.00700", "SSE"), ("HK00700", "NASDAQ")):
        res_bad_hk = evaluate_quote_consensus(
            _dual(bad_hk_sym, market="HK", currency="HKD", exchange=bad_hk_ex, close="400.00"),
            target_symbol="00700",
            target_market="HK",
            target_date=d,
            expected_currency="HKD",
            instrument_type="exchange_security",
        )
        assert res_bad_hk.status == "invalid_candidates", (bad_hk_sym, bad_hk_ex, res_bad_hk)
        assert all(r["reason"] == "exchange_mismatch" for r in res_bad_hk.rejected_candidates)

    # Negative 4: US.000001 & SH000001 submitted for otc_fund -> STILL REJECTED!
    res_fund_us = evaluate_quote_consensus(
        _dual("US.000001", market="CN", currency="CNY", unit_nav="1.2345", instrument_type="otc_fund"),
        target_symbol="000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="otc_fund",
    )
    assert res_fund_us.status == "invalid_candidates"
    assert all(
        r["reason"] in {"instrument_type_mismatch", "raw_evidence_binding_failed"}
        for r in res_fund_us.rejected_candidates
    )
    res_fund_sh = evaluate_quote_consensus(
        _dual("SH000001", market="CN", currency="CNY", unit_nav="1.2345", instrument_type="otc_fund"),
        target_symbol="000001",
        target_market="CN",
        target_date=d,
        expected_currency="CNY",
        instrument_type="otc_fund",
    )
    assert res_fund_sh.status == "invalid_candidates"
    assert all(r["reason"] == "instrument_type_mismatch" for r in res_fund_sh.rejected_candidates)


# ==============================================================================
# R5 Item 2 (orig 04): Linux systemd ExecStart symlink current -> releases/<ver>
# ==============================================================================

def test_r5_item2_linux_systemd_execstart_symlink_current_to_releases_and_rejections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from scripts.install_linux import (
        DEFAULT_MORNING_ON_CALENDAR,
        SERVICE_NAME,
        InstallPaths,
        render_env_file,
        render_service_unit,
        render_timer_unit,
    )

    def _active_sys(argv):
        if "is-enabled" in argv:
            return CommandOutput(0, stdout="enabled\n")
        if "is-active" in argv:
            return CommandOutput(0, stdout="active\n")
        return CommandOutput(0)

    for idx, req_feishu in enumerate((False, True)):
        root = tmp_path / f"symlink_case_{idx}"
        rel_cur = root / "opt/mino/releases/0.2.52"
        rel_other = root / "opt/mino/releases/0.2.51"
        current_link = root / "opt/mino/current"
        cfg_file = root / "etc/mino/config.yaml"
        env_file = root / "etc/mino/mino.env"
        data_dir = root / "var/lib/mino/data"
        reports_dir = root / "var/lib/mino/reports"
        sd_dir = root / "etc/systemd/system"

        for p in (rel_cur / "scripts", rel_other / "scripts", cfg_file.parent, data_dir, reports_dir, sd_dir):
            p.mkdir(parents=True, exist_ok=True)
        (rel_cur / "scripts/mino_scheduled_job.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (rel_other / "scripts/mino_scheduled_job.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        current_link.symlink_to(rel_cur)
        cfg_file.write_text("storage:\n  backend: sqlite\n", encoding="utf-8")

        # Real install_linux.py points unit ExecStart to /opt/mino/current/scripts/mino_scheduled_job.sh
        paths = InstallPaths(
            app_dir=current_link,
            config_dir=cfg_file.parent,
            config_file=cfg_file,
            env_file=env_file,
            data_dir=data_dir,
            reports_dir=reports_dir,
            systemd_dir=sd_dir,
            python_bin=current_link / ".venv/bin/python",
            launcher_path=root / "usr/local/bin/mino",
            web_state_dir=root / "var/lib/mino/web_state",
        )
        env_file.write_text(render_env_file(paths), encoding="utf-8")
        (sd_dir / LINUX_NAV_SERVICE_UNIT).write_text(
            render_service_unit(paths, run_user="mino", mode="morning", require_feishu_agent=req_feishu),
            encoding="utf-8",
        )
        (sd_dir / LINUX_NAV_TIMER_UNIT).write_text(
            render_timer_unit(
                on_calendar=DEFAULT_MORNING_ON_CALENDAR,
                service_name=SERVICE_NAME,
                description="Run Mino morning Futu sync and NAV job",
            ),
            encoding="utf-8",
        )

        # Positive A: Runtime resolves expected_app_dir to releases/0.2.52 while unit uses current symlink -> enabled_healthy!
        be_resolved = SystemdSystemReadOnlyBackend(
            systemd_dir=sd_dir,
            command_runner=_active_sys,
            host="linux",
            expected_app_dir=rel_cur.resolve(),
            expected_config_file=cfg_file,
            expected_data_dir=data_dir,
        )
        probe_ok = be_resolved.probe()
        assert probe_ok.state == "enabled_healthy", probe_ok
        assert probe_ok.enabled is True
        assert probe_ok.rule_verified is True

        # Counterexample A: current symlink points to OTHER release (0.2.51) while expected_app_dir is 0.2.52 -> registered_broken!
        current_link.unlink()
        current_link.symlink_to(rel_other)
        probe_other = be_resolved.probe()
        assert probe_other.state == "registered_broken", probe_other
        assert probe_other.enabled is False

        # Counterexample B: broken symlink (current -> missing release) -> registered_broken!
        current_link.unlink()
        current_link.symlink_to(root / "opt/mino/releases/9.9.9-missing")
        probe_broken = be_resolved.probe()
        assert probe_broken.state == "registered_broken", probe_broken
        assert probe_broken.enabled is False
        assert "broken" in (probe_broken.error or "").lower() or "mismatch" in (probe_broken.error or "").lower()

        # Counterexample C: PermissionError while resolving ExecStart symlink target -> unverifiable -> unknown!
        current_link.unlink()
        current_link.symlink_to(rel_cur)
        orig_resolve = Path.resolve
        target_script_str = str(current_link / "scripts/mino_scheduled_job.sh")

        def _deny_resolve(self_p: Path, strict: bool = False):
            if str(self_p) == target_script_str:
                raise PermissionError("permission denied resolving symlink")
            return orig_resolve(self_p, strict=strict)

        monkeypatch.setattr(Path, "resolve", _deny_resolve)
        probe_perm = be_resolved.probe()
        monkeypatch.setattr(Path, "resolve", orig_resolve)
        assert probe_perm.state == "unknown", probe_perm
        assert probe_perm.enabled is False


# ==============================================================================
# R5 Item 3 (orig 06): Overview alert distinguishes `unknown` vs `registered_broken`
# ==============================================================================

def test_r5_item3_web_overview_distinguishes_unknown_vs_registered_broken_and_hides_healthy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    if not CHROME_BINARY.exists():
        pytest.skip("Chrome not available")

    env = _setup_web_and_api_env(tmp_path / "web_r5_item3", monkeypatch)
    env["op_store"].upsert_nav_schedule_state(
        status="unknown",
        user_disabled=False,
        backend="systemd_system_readonly",
        unit_id=LINUX_NAV_TIMER_UNIT,
        last_error="system timer active but EnvironmentFile unreadable; instance ownership unknown",
        details={"rule_verified": False, "next_run_at_bj": None},
    )
    port = _find_free_port()
    settings = _make_web_settings(env, port=port)
    repo = WebRepository(
        settings,
        now_utc_factory=lambda: datetime(2026, 3, 24, 0, 0, tzinfo=timezone.utc),
        run_date_factory=lambda: date(2026, 3, 24),
    )
    app = create_app(settings, env["auth"], repository=repo)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    base_url = f"http://127.0.0.1:{port}"
    cdp_port = _find_free_port()
    chrome_profile = tmp_path / "chrome_r5_item3"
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
        for _ in range(50):
            try:
                urllib.request.urlopen(f"{base_url}/login", timeout=1)
                break
            except Exception:
                time.sleep(0.1)

        ws_url = None
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=1.0) as r:
                    targets = json.loads(r.read().decode("utf-8"))
                page_target = next((tg for tg in targets if tg.get("type") == "page" and tg.get("webSocketDebuggerUrl")), None)
                if page_target:
                    ws_url = page_target["webSocketDebuggerUrl"]
                    break
            except Exception:
                time.sleep(0.1)
        assert ws_url is not None, "Chrome CDP failed to start"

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
                            return msg.get("result", {})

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
                await send_cmd("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
                await send_cmd("Page.navigate", {"url": f"{base_url}/login"})
                await wait_until("document.readyState === 'complete' && !!document.getElementById('login-form')")
                await eval_js(
                    "(() => { document.getElementById('username').value = 'user'; "
                    "document.getElementById('password').value = 'initial-pw-123'; "
                    "document.getElementById('login-form').requestSubmit(); })()"
                )
                await wait_until(
                    "window.location.pathname === '/' && !!document.querySelector('#investment-account option[value=\"acct_healthy\"]')"
                )

                # 1. Schedule status = unknown -> overview MUST say unverified/unknown, NEVER "未正常启用"!
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_healthy'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                unknown_text = await wait_until(
                    "(() => { const el = document.getElementById('overview-nav-coverage-alert'); "
                    "return (el && !el.hidden) ? document.getElementById('overview-nav-coverage-text').textContent.trim() : ''; })()"
                )
                assert "暂未核实" in unknown_text, unknown_text
                assert "请检查调度状态" in unknown_text, unknown_text
                assert "未正常启用" not in unknown_text, unknown_text

                # 2. Schedule status = registered_broken -> overview MUST keep confirmed "未正常启用"!
                env["op_store"].upsert_nav_schedule_state(
                    status="registered_broken",
                    user_disabled=False,
                    backend="systemd_system_readonly",
                    unit_id=LINUX_NAV_TIMER_UNIT,
                    last_error="systemd service MINO_DATA_DIR mismatch",
                    details={"rule_verified": False, "next_run_at_bj": None},
                )
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_gap'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until("document.getElementById('investment-account').value === 'acct_gap'")
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_healthy'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                broken_text = await wait_until(
                    "(() => { const el = document.getElementById('overview-nav-coverage-alert'); "
                    "const txt = (el && !el.hidden) ? document.getElementById('overview-nav-coverage-text').textContent.trim() : ''; "
                    "return txt.includes('未正常启用') ? txt : ''; })()"
                )
                assert "未正常启用" in broken_text and "暂未核实" not in broken_text, broken_text

                # 3. Schedule status = enabled_healthy -> healthy account MUST hide overview alert!
                env["op_store"].upsert_nav_schedule_state(
                    status="enabled_healthy",
                    user_disabled=False,
                    backend="launchd",
                    unit_id=MACOS_NAV_MORNING_LABEL,
                    last_error=None,
                    details={
                        "next_run_at_bj": "2026-03-24T08:10:00+08:00",
                        "hour": 8,
                        "minute": 10,
                        "iso_weekdays": [1, 2, 3, 4, 5, 6],
                        "rule_verified": True,
                        "timezone": "Asia/Shanghai",
                    },
                )
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_gap'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until("document.getElementById('investment-account').value === 'acct_gap'")
                await eval_js(
                    "(() => { const sel = document.getElementById('investment-account'); "
                    "sel.value = 'acct_healthy'; sel.dispatchEvent(new Event('change', { bubbles: true })); })()"
                )
                await wait_until("document.getElementById('overview-nav-coverage-alert').hidden === true")

        asyncio.run(_drive())
    finally:
        chrome_proc.terminate()
        try:
            chrome_proc.wait(timeout=5)
        except Exception:
            chrome_proc.kill()
        server.should_exit = True
        t.join(timeout=5)
