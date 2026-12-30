"""Strict-CSP V8 business workspace and real Chrome multi-viewport/touch acceptance."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

import pytest
from tests.test_web_login_ui import (
    CHROME_BINARY,
    run_chrome_flow,
    test_templates_and_static_strict_csp_and_sanitization_scan as static_scan,
)
from tests.test_web_write_integration import live_pair as live_pair

ROOT = Path(__file__).resolve().parents[1]


def test_workspace_static_contract():
    static_scan()
    html = (ROOT / 'src/web/templates/index.html').read_text()
    for required in (
        'id="holdings-allocation"',
        'id="holdings-view-switch"',
        'id="cash-result-notice"',
        'id="investment-account"',
        'id="asset-detail-dialog"',
        'id="quality-banner"',
        'id="overview-nav-blocker"',
        'id="cash-nav-blocker"',
        'id="history-cols-toggle"',
        'id="delete-reversal-wrap"',
        'id="effect-posted-date"',
        'id="effect-arrival-confirmed"',
        'id="effect-voucher-wrap"',
        'data-pw-toggle="current-password"',
        'data-pw-toggle="new-password"',
        'data-pw-toggle="confirm-password"',
    ):
        assert required in html, required
    for removed in (
        'id="broker-allocation"',
        'id="category-filter"',
        'id="broker-filter"',
        'id="holdings-mode-btn"',
        'id="holding-manual-tab"',
        'id="holding-snapshot-tab"',
        'id="manual-holdings-table"',
        'id="cash-fx-fields"',
        'id="effect-preview"',
        'id="nav-toggle"',
        'id="account-switch"',
    ):
        assert removed not in html, removed
    assert '>CAGR<' not in html  # generated from client registry
    js = (ROOT / 'src/web/static/site.js').read_text()
    assert "label: 'CAGR'" in js
    assert 'alloc-bar-svg' not in js
    assert '现金及货基（合并）' not in js
    for private in ('/Users/', '/Volumes/', 'acct_hidden'):
        assert private not in html + js
    css = (ROOT / 'src/web/static/site.css').read_text()
    assert '@media (hover: hover) and (pointer: fine)' in css
    ico_css = (ROOT / 'src/web/static/mino-icons-b.css').read_text()
    assert '@media (hover: hover) and (pointer: fine)' in ico_css
    assert '.close-x' not in ico_css.split('@media (hover: hover) and (pointer: fine)')[-1]
    assert '.plus-cross' not in ico_css.split('@media (hover: hover) and (pointer: fine)')[-1]
    assert 'T+1' not in html
    assert 'T+1' not in js
    assert '请填写有效日期（年份为' not in js
    v12_css = (ROOT / 'src/web/static/mino-v12-motion.css').read_text()
    assert '@media (min-width: 900px)' in v12_css
    assert '@media (hover: hover) and (pointer: fine)' in v12_css
    assert '@media (prefers-reduced-motion: reduce)' in v12_css
    assert '0.01ms' in v12_css
    # Prevent WebKit dynamic theme-switch SVG repaint bug (#176): no var(--mino-ico-color) indirection or cascading SVG color transition
    assert 'var(--mino-ico-color)' not in v12_css
    assert 'var(--mino-ico-color)' not in ico_css
    assert 'color var(--mino-ico-dur)' not in ico_css
    assert '/static/mino-v12-motion.css' in html
    assert '/static/mino-v12-motion.css' not in (ROOT / 'src/web/templates/login.html').read_text()
    assert '/static/mino-v12-motion.css' not in (ROOT / 'src/web/templates/base.html').read_text()
    # Strict V12 guardrails across all web CSS: zero transition: all and zero bare outline: none / 0
    for css_path in sorted((ROOT / 'src/web/static').glob('*.css')):
        text = css_path.read_text(encoding='utf-8')
        assert not re.search(r'\btransition\s*:\s*all\b', text, re.IGNORECASE), f'transition: all in {css_path.name}'
        assert not re.search(r'\boutline\s*:\s*(?:none|0)\b', text, re.IGNORECASE), f'bare outline: none/0 in {css_path.name}'
    # All 18 C2 icon macros defined in icons.html; PC template contains only 15 active icons (menu/back/more reserved)
    icons_tpl = (ROOT / 'src/web/templates/icons.html').read_text(encoding='utf-8')
    for macro_name in (
        'c2_overview', 'c2_holdings', 'c2_cashflows', 'c2_settings', 'c2_menu',
        'c2_search', 'c2_calendar', 'c2_plus', 'c2_close', 'c2_eye', 'c2_theme',
        'c2_back', 'c2_more', 'c2_chevron_down', 'c2_chevron_right',
        'c2_arrow_right', 'c2_alert', 'c2_sync_lock',
    ):
        assert f'macro {macro_name}(' in icons_tpl, macro_name
    v12_tpl_match = re.search(r'<template id="workspace-icons-v12">(.*?)</template>', html, re.DOTALL)
    assert v12_tpl_match is not None
    v12_tpl_body = v12_tpl_match.group(1)
    for reserved in ('c2_menu', 'c2_back', 'c2_more'):
        assert reserved not in v12_tpl_body, reserved
    node = os.environ.get('PM_TEST_NODE', 'node')
    subprocess.run([node, '--check', str(ROOT / 'src/web/static/site.js')], check=True)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_workspace_chrome_desktop_mobile(tmp_path):
    async def flow(send, evaluate, wait):
        await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
        for label, width, height, mobile in [('desktop', 1440, 900, False), ('mobile', 390, 844, True)]:
            await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': mobile})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': mobile})
            await wait("document.querySelectorAll('.kpi').length === 8 && document.querySelectorAll('#nav-chart path').length > 0")
            assert await evaluate('Math.max(0,document.documentElement.scrollWidth-innerWidth)') == 0

            await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
            assert await evaluate("document.querySelectorAll('.kpi-label')[7].textContent") == 'CAGR'
            assert await evaluate("document.getElementById('holdings-allocation').textContent.includes('STOCK_A')")
            assert not await evaluate("document.getElementById('holdings-allocation').textContent.includes('现金')")
            assert await evaluate("document.getElementById('sync-time').textContent.includes('08:10')")
            assert await evaluate("!document.getElementById('refresh-notice').hidden")
            assert await evaluate("!document.getElementById('overview-update').hidden && document.getElementById('overview-update').textContent.includes('持仓')")
            assert await evaluate("document.getElementById('snapshot-time').textContent.includes('2026-12-18')")
            assert await evaluate("getComputedStyle(document.documentElement).colorScheme") == 'light'
            expected_light_meta = '#F2F5FA'
            assert await evaluate("document.querySelector('meta[name=\"theme-color\"]').content") == expected_light_meta

            # 5 Chinese chart ranges + keyboard ArrowLeft/ArrowRight readout + single sign
            ranges = await evaluate("[...document.querySelectorAll('#chart-ranges button')].map(b => b.textContent)")
            assert ranges == ['近一月', '近三月', '今年以来', '近一年', '全部', '自定义']
            await evaluate("document.querySelector('#chart-metrics button:last-child').click()")
            await wait("document.querySelector('#chart-metrics button:last-child').getAttribute('aria-pressed')==='true' && document.getElementById('chart-readout').textContent.includes('较基准')")
            readout_before = await evaluate("document.getElementById('chart-readout').textContent")
            assert '++' not in readout_before and '+-' not in readout_before and '--' not in readout_before
            await evaluate("(() => { const w=document.getElementById('chart-svg-wrap');w.focus();w.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowLeft',bubbles:true})); })()")
            await wait(f"document.getElementById('chart-readout').textContent !== {readout_before!r}")
            await evaluate("[...document.querySelectorAll('#chart-ranges button')].find(b=>b.textContent==='全部').click()")
            await wait("[...document.querySelectorAll('#chart-ranges button')].find(b=>b.textContent==='全部').getAttribute('aria-pressed')==='true'")

            # Asset detail read-only drawer from Top 10 click
            await evaluate("document.querySelector('#holdings-allocation .row-title-btn').click()")
            await wait("document.getElementById('asset-detail-dialog').open")
            assert await evaluate("document.getElementById('asset-detail-body').textContent.includes('最新估值')")
            await send('Input.dispatchKeyEvent', {'type': 'keyDown', 'key': 'Escape', 'code': 'Escape', 'windowsVirtualKeyCode': 27})
            await send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': 'Escape', 'code': 'Escape', 'windowsVirtualKeyCode': 27})
            await wait("!document.getElementById('asset-detail-dialog').open")

            # History drawer: 6 default cols + expand all 14 cols + light/dark date buttons
            await evaluate("document.getElementById('history-btn').click()")
            assert await evaluate("document.getElementById('history-dialog').open")
            assert await evaluate("[...document.querySelectorAll('#history-table thead th')].filter(th=>!th.hidden).length") == 6
            assert await evaluate("[...document.querySelectorAll('#history-table thead th')].filter(th=>!th.hidden)[5].textContent") == '日涨跌幅'
            await evaluate("document.getElementById('history-cols-toggle').click()")
            assert await evaluate("[...document.querySelectorAll('#history-table thead th')].filter(th=>!th.hidden).length") == 14
            await evaluate("document.getElementById('history-cols-toggle').click()")
            assert await evaluate("[...document.querySelectorAll('#history-table thead th')].filter(th=>!th.hidden).length") == 6

            async def check_date_button(theme):
                assert await evaluate("getComputedStyle(document.documentElement).colorScheme") == theme
                assert await evaluate('''[...document.querySelectorAll('#history-table tbody button')].every(b=>{const s=getComputedStyle(b);return b.classList.contains('date-link-btn') && s.borderStyle==='none' && s.backgroundColor==='rgba(0, 0, 0, 0)' && s.appearance==='none';})''')

            await check_date_button('light')
            await evaluate("document.getElementById('workspace-theme-toggle').click()")
            await check_date_button('dark')
            expected_dark_meta = '#090E17'
            assert await evaluate("document.querySelector('meta[name=\"theme-color\"]').content") == expected_dark_meta
            await evaluate("document.getElementById('workspace-theme-toggle').click()")
            await check_date_button('light')

            # Click historical date -> Unified Holdings historical read-only mode
            await evaluate("[...document.querySelectorAll('#history-table tbody button')].find(b=>b.textContent==='2026-12-16').click()")
            await wait("!document.getElementById('holdings-view').hidden && !document.getElementById('historical-notice').hidden")
            assert await evaluate("document.getElementById('historical-notice').textContent.includes('2026-12-16') && document.getElementById('historical-notice').textContent.includes('快照') && document.getElementById('historical-notice').textContent.includes('只读') && !document.getElementById('historical-notice').textContent.includes('最新定稿日')")
            assert await evaluate("document.getElementById('holdings-live-actions').hidden")
            await evaluate("document.getElementById('latest-snapshot-btn').click()")
            await wait("document.getElementById('historical-notice').hidden && !document.getElementById('holdings-live-actions').hidden")
            assert await evaluate("getComputedStyle(document.getElementById('holdings-table')).display") == 'table'

            # Collapsible broker group + merged view without parentheses
            assert await evaluate("""(() => {
                const button = document.querySelector('.group-total button');
                const row = button.closest('tr').nextElementSibling;
                button.click();
                const folded = row.hidden && button.getAttribute('aria-expanded') === 'false';
                button.click();
                return folded && !row.hidden && button.getAttribute('aria-expanded') === 'true';
            })()""")
            await evaluate("document.querySelector('#holdings-view-switch [data-holdings-view=merged]').click()")
            await wait("document.getElementById('holdings-table').textContent.includes('现金及货基')")
            assert not await evaluate("document.getElementById('holdings-table').textContent.includes('现金及货基（合并）')")
            assert await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].filter(r=>!r.classList.contains('group-total')).every(r=>r.querySelector('[data-col=price]').textContent==='—')")
            assert await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].find(r=>r.cells[0].textContent.includes('CNY-FUTU-PENDING')).querySelector('[data-col=quantity]').textContent==='—'")
            await evaluate("document.querySelector('#holdings-view-switch [data-holdings-view=broker]').click()")

            # Cash Flows view: 4 summary cards (filtered totals + account-level pending), 9 cols, URL hash sync
            await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
            await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")
            assert await evaluate("location.hash") == '#cashflows'
            assert await evaluate("document.querySelectorAll('#cash-summary .cash-stat').length") == 4
            assert await evaluate("[...document.querySelectorAll('#cash-summary .cash-stat-label')].map(e=>e.textContent)") == ['净出入金', '入金', '出金', '全部待核实']
            assert await evaluate("parseFloat(getComputedStyle(document.querySelectorAll('#cash-summary .cash-stat-value')[0]).fontSize) > parseFloat(getComputedStyle(document.querySelectorAll('#cash-summary .cash-stat-value')[1]).fontSize)")
            assert await evaluate("document.querySelectorAll('#cash-table th').length") == 9
            assert await evaluate("[...document.querySelectorAll('#cash-table tbody tr')].every(r=>r.cells[7].textContent==='—')")
            assert await evaluate("document.querySelector('#cash-year option[value=\"\"]').textContent") == '全部年份'
            await evaluate("document.getElementById('cash-year').value='2026';document.getElementById('cash-year').dispatchEvent(new Event('change'))")
            await wait("!document.querySelector('#cash-table tbody').textContent.includes('2025-12-31')")
            await evaluate("document.getElementById('cash-year').value='';document.getElementById('cash-year').dispatchEvent(new Event('change'))")
            await wait("document.querySelector('#cash-table tbody').textContent.includes('2025-12-31')")

            # Quality popover via header date trigger
            await evaluate("document.getElementById('snapshot-time').click()")
            assert await evaluate("!document.getElementById('quality-popover').hidden")
            await evaluate("document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))")
            assert await evaluate("document.getElementById('quality-popover').hidden")

            # Dark theme toggle & back
            await evaluate("document.getElementById('account-menu-btn').click();document.getElementById('workspace-theme-toggle').click()")
            assert await evaluate("getComputedStyle(document.documentElement).colorScheme") == 'dark'
            await evaluate("document.getElementById('workspace-theme-toggle').click();document.getElementById('account-menu-btn').click();document.querySelector('#workspace-nav [data-view=overview]').click()")
            if mobile:
                assert await evaluate("[...document.querySelectorAll('a,button,select,input')].filter(e=>e.getClientRects().length && !e.closest('dialog') && e.type!=='checkbox').every(e=>e.getBoundingClientRect().height>=44)")

        # Mobile 390 & 320 semantic <a> nav items
        for width in (390, 320):
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': 568, 'deviceScaleFactor': 1, 'mobile': True})
            assert await evaluate("""(() => {
                const nav = document.getElementById('workspace-nav');
                const links = [...nav.querySelectorAll('a.nav-item')];
                return !document.getElementById('nav-toggle') && links.length === 3 && links.every(a =>
                    a.offsetTop === links[0].offsetTop && a.offsetHeight === 44 &&
                    a.scrollWidth <= a.clientWidth && getComputedStyle(a).paddingLeft === '12px' &&
                    !!a.querySelector('svg').getClientRects().length === (innerWidth === 390));
            })()""")

        # URL hash deep-link reload restore (#holdings)
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("location.hash === '#holdings' && !document.getElementById('holdings-view').hidden")
        await evaluate("window.__preReload = true")
        await send('Page.reload')
        import asyncio
        await asyncio.sleep(0.3)
        await wait("!window.__preReload && document.readyState === 'complete' && !document.getElementById('holdings-view').hidden")

    run_chrome_flow(tmp_path, flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_cash_write_chrome_closed_loop(tmp_path, monkeypatch, live_pair):
    from dataclasses import replace
    import tests.test_web_login_ui as harness
    from src.web.auth import AuthStore
    from src.web.app import create_app

    env, _, _, _, processes = live_pair
    with env['storage'].connection_manager.write_transaction() as conn:
        conn.execute("INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES ('ui-snapshot','2026-07-25','lx','CNY-CASH','现金','中金财富','0','CNY','1','1','0','ui-snapshot','2026-07-25T08:00:00Z')")

    def make_app(_tmp_path, *, port):
        settings = replace(env['settings'], port=port)
        auth = AuthStore(settings.auth_db_path, session_ttl_seconds=43200)
        return settings, auth, create_app(settings, auth)

    monkeypatch.setattr(harness, '_make_app', make_app)

    async def flow(send, evaluate, wait):
        contrast_results = []
        await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'dark'}]})
        await evaluate("delete document.documentElement.dataset.theme")
        assert await evaluate("getComputedStyle(document.getElementById('cash-delete-submit')).backgroundColor") == 'rgb(200, 30, 30)'
        await send('Emulation.setEmulatedMedia', {'features': []})
        # Numeric Tailscale HTTP origins can lack secure-context randomUUID.
        await evaluate("Object.defineProperty(crypto,'randomUUID',{value:undefined,configurable:true})")

        for label, width, height, mobile in [('desktop', 1440, 900, False), ('mobile', 390, 844, True)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': mobile})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': mobile})
            for theme in ('light', 'dark'):
                await evaluate(f"document.documentElement.dataset.theme='{theme}';document.querySelector('#workspace-nav [data-view=cash]').click()")
                await wait("!!document.querySelector('#cash-year option')")

                # 6-field CNY create drawer (no manual FX inputs!)
                await evaluate("document.getElementById('cash-add-deposit-btn').click()")
                await wait("document.getElementById('cash-drawer').open")
                assert await evaluate("!document.getElementById('cash-fx-fields')")
                await evaluate("document.getElementById('cash-date').value='2026-07-26';document.getElementById('cash-broker').value='中金财富';document.getElementById('cash-currency').value='CNY';document.getElementById('cash-amount').value='100';document.getElementById('cash-remark').value='UI acceptance'")
                expected_ctl = 44 if mobile else 40
                assert await evaluate("document.getElementById('cash-add-deposit-btn').offsetHeight") == expected_ctl
                assert await evaluate("document.getElementById('cash-save').offsetHeight") == expected_ctl
                assert await evaluate("document.getElementById('cash-drawer-notice').hidden")
                await evaluate("document.getElementById('cash-form').requestSubmit()")
                await wait("!document.getElementById('cash-drawer').open && [...document.querySelectorAll('#cash-table tbody tr')].some(r=>r.textContent.includes('UI acceptance'))")

                # Edit amount
                await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI acceptance')).querySelectorAll('button')].find(b=>b.dataset.action==='edit').click()")
                await wait("document.getElementById('cash-drawer').open")
                await evaluate("document.getElementById('cash-amount').value='120';document.getElementById('cash-form').requestSubmit()")
                await wait("!document.getElementById('cash-drawer').open")

                # Auto-preview confirm modal (no #effect-preview button, 2 un-preselected choices)
                await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI acceptance')).querySelectorAll('button')].find(b=>b.textContent==='确认影响').click()")
                await wait("document.getElementById('effect-confirm-dialog').open")
                assert await evaluate("!document.getElementById('effect-preview')")
                assert await evaluate("document.getElementById('effect-action').value") == ''
                assert await evaluate("document.getElementById('effect-confirm').disabled") is True
                await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
                await wait("!document.getElementById('effect-confirm').disabled && document.getElementById('effect-preview-detail').textContent.includes('120.00')")
                await evaluate("document.getElementById('effect-confirm').click()")
                await wait("!document.getElementById('effect-confirm-dialog').open && !document.getElementById('overview-update').hidden")

                # Unified single-modal delete + reversal preview & execution
                await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI acceptance')).querySelectorAll('button')].find(b=>b.dataset.action==='delete').click()")
                await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-reversal-wrap').hidden")
                assert await evaluate("document.getElementById('cash-delete-submit').disabled") is True
                expected_modal_btn = 44 if mobile else 40
                assert await evaluate("document.getElementById('cash-delete-submit').offsetHeight") == expected_modal_btn
                await evaluate("document.getElementById('delete-reversal-action').value='apply_delta';document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
                await wait("!document.getElementById('cash-delete-submit').disabled && !document.getElementById('delete-preview-card').hidden && document.getElementById('cash-delete-submit').getAnimations().every(a => a.playState !== 'running')")
                contrast = await evaluate(r"""(()=>{const c=getComputedStyle(document.getElementById('cash-delete-submit')).backgroundColor.match(/\d+/g).slice(0,3).map(Number).map(x=>{x/=255;return x<=.04045?x/12.92:((x+.055)/1.055)**2.4});return 1.05/(.2126*c[0]+.7152*c[1]+.0722*c[2]+.05)})()""")
                contrast_results.append((label, theme, contrast))
                await evaluate("document.getElementById('cash-delete-submit').click()")
                await wait("!document.getElementById('delete-confirm-dialog').open && document.getElementById('cash-pending').hidden")

        # Unapplied cash flow delete hides reversal choice & completes directly
        await evaluate("document.getElementById('cash-add-deposit-btn').click();document.getElementById('cash-date').value='2026-07-26';document.getElementById('cash-broker').value='中金财富';document.getElementById('cash-currency').value='CNY';document.getElementById('cash-amount').value='30';document.getElementById('cash-remark').value='UI unapplied';document.getElementById('cash-form').requestSubmit()")
        await wait("!document.getElementById('cash-drawer').open && document.getElementById('cash-table').textContent.includes('UI unapplied')")
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI unapplied')).querySelectorAll('button')].find(b=>b.dataset.action==='delete').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        assert await evaluate("document.getElementById('delete-reversal-wrap').hidden")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-table').textContent.includes('UI unapplied')")

        # Non-JSON 502 and terminated backend 503 retain draft & show controlled Chinese error
        await evaluate("window.savedCashFetch=window.fetch;window.fetch=async()=>new Response('<html>private upstream</html>',{status:502});document.getElementById('cash-add-deposit-btn').click();document.getElementById('cash-date').value='2026-07-26';document.getElementById('cash-broker').value='中金财富';document.getElementById('cash-amount').value='15';document.getElementById('cash-form').requestSubmit()")
        await wait("document.getElementById('cash-drawer-notice').textContent.includes('暂不可用')")
        assert await evaluate("document.getElementById('cash-drawer-notice').textContent") == '写入服务暂不可用，请稍后重试，只读页面不受影响'
        assert await evaluate("document.getElementById('cash-amount').value") == '15'
        await evaluate("window.fetch=window.savedCashFetch;document.querySelector('[data-close=cash-drawer]').click()")

        processes[0].terminate()
        processes[0].join(5)
        await evaluate("document.getElementById('cash-add-deposit-btn').click();document.getElementById('cash-date').value='2026-07-26';document.getElementById('cash-broker').value='中金财富';document.getElementById('cash-amount').value='15';document.getElementById('cash-form').requestSubmit()")
        await wait("document.getElementById('cash-drawer-notice').textContent.includes('暂不可用')")
        assert await evaluate("document.getElementById('cash-amount').value") == '15'
        assert await evaluate("document.getElementById('cash-drawer').open")
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 820, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        assert all(value >= 5 for _, _, value in contrast_results), contrast_results

    harness.run_chrome_flow(tmp_path / 'chrome', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_manual_holding_chrome_closed_loop(tmp_path, monkeypatch, live_pair):
    from dataclasses import replace
    import tests.test_web_login_ui as harness
    from tests.test_web_write_integration import seed_manual_fixture
    from src.web.auth import AuthStore
    from src.web.app import create_app

    env, client, _, _, processes = live_pair
    seed_manual_fixture(env)
    with env['storage'].connection_manager.write_transaction() as conn:
        conn.execute("INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,data_source,row_version,asset_class,created_at_utc,updated_at_utc) VALUES ('legacy-region','lx','中金财富','OLD','旧区域','a_stock','1','CNY','manual',1,'A股','2026-07-25T08:00:00Z','2026-07-25T08:00:00Z')")
        conn.execute("INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,data_source,row_version,created_at_utc,updated_at_utc) VALUES ('unknown-broker','lx','其他','UNKNOWN','待核实券商','a_stock','1','CNY','manual',1,'2026-07-25T08:00:00Z','2026-07-25T08:00:00Z')")

    def make_app(_tmp_path, *, port):
        settings = replace(env['settings'], port=port)
        auth = AuthStore(settings.auth_db_path, session_ttl_seconds=43200)
        return settings, auth, create_app(settings, auth)

    monkeypatch.setattr(harness, '_make_app', make_app)

    async def flow(send, evaluate, wait):
        for label, width, height, mobile in [('desktop', 1440, 900, False), ('mobile', 390, 844, True)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': mobile})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': mobile})
            for theme in ('light', 'dark'):
                await evaluate(f"document.documentElement.dataset.theme='{theme}';document.querySelector('#workspace-nav [data-view=holdings]').click()")
                await wait("document.querySelector('#holdings-table tbody').textContent.includes('富途股票')")
                assert await evaluate('Math.max(0,document.documentElement.scrollWidth-innerWidth)') == 0

                # Unified single page: Futu & unknown broker are read-only with 0 action buttons in actions col
                assert await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].find(r=>r.textContent.includes('富途股票')).querySelectorAll('[data-col=actions] button').length") == 0
                assert await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].find(r=>r.textContent.includes('待核实券商')).textContent.includes('券商待核实')")
                assert await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].find(r=>r.textContent.includes('待核实券商')).querySelectorAll('[data-col=actions] button').length") == 0
                assert await evaluate("getComputedStyle(document.querySelector('.zero-toggle')).flexDirection") == 'row'

                if label == 'desktop' and theme == 'light':
                    # Legacy asset_class preserved on edit
                    await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].find(r=>r.textContent.includes('旧区域')).querySelector('[data-col=actions] button').click()")
                    await wait("document.getElementById('holding-drawer').open")
                    assert await evaluate("document.getElementById('holding-asset-class').value") == 'A股'
                    assert await evaluate("document.getElementById('holding-drawer-notice').textContent.includes('旧值')")
                    await evaluate("document.getElementById('holding-quantity').value='2';document.getElementById('holding-form').requestSubmit()")
                    await wait("!document.getElementById('holding-drawer').open")
                    assert next(r for r in client.get('/api/accounts/lx/manual-holdings').json()['items'] if r['record_id'] == 'legacy-region')['asset_class'] == 'A股'

                # Create drawer: Futu alias guard, grouped asset_type, auto asset_class & currency, option multiplier WITHOUT default 100
                await evaluate("document.getElementById('holding-add-btn').click()")
                await wait("document.getElementById('holding-drawer').open")
                await evaluate("document.getElementById('holding-broker').value='（Ｆｕｔｕ）';document.getElementById('holding-broker').dispatchEvent(new Event('input'))")
                assert not await evaluate("document.getElementById('holding-broker').checkValidity()")
                await evaluate("document.getElementById('holding-broker').value='中金财富';document.getElementById('holding-broker').dispatchEvent(new Event('input'))")

                await evaluate("document.getElementById('holding-asset-type').value='option';document.getElementById('holding-asset-type').dispatchEvent(new Event('change'))")
                assert not await evaluate("document.getElementById('holding-multiplier-field').hidden")
                assert await evaluate("document.getElementById('holding-contract-multiplier').value") == ''  # NEVER defaults to 100!

                await evaluate("document.getElementById('holding-asset-type').value='cash';document.getElementById('holding-asset-type').dispatchEvent(new Event('change'))")
                assert not await evaluate("document.getElementById('holding-cash-note').hidden")
                assert await evaluate("document.getElementById('holding-asset-class').value") == '现金'

                await evaluate("document.getElementById('holding-asset-type').value='a_stock';document.getElementById('holding-asset-type').dispatchEvent(new Event('change'))")
                assert await evaluate("document.getElementById('holding-asset-class').value") == '中国资产'
                assert await evaluate("document.getElementById('holding-currency').value") == 'CNY'
                assert await evaluate("Array.from(document.getElementById('holding-asset-class').options).map(o=>o.value)") == ['', '中国资产', '港股资产', '美国资产', '现金', '另类资产']

                await evaluate("document.getElementById('holding-asset-id').value='UITEST';document.getElementById('holding-asset-name').value='UI手工测试';document.getElementById('holding-quantity').value='2'")
                expected_ctl = 44 if mobile else 40
                assert await evaluate("document.getElementById('holding-save').offsetHeight") == expected_ctl
                assert await evaluate("document.getElementById('holding-add-btn').offsetHeight") == expected_ctl
                await evaluate("document.getElementById('holding-form').requestSubmit()")
                await wait("!document.getElementById('holding-drawer').open && document.getElementById('holdings-table').textContent.includes('UI手工测试')")

                # T+1 valuation invalidation: newly created row shows — and 待估值 (never fabricated value)
                t1_check = await evaluate("""(() => {
                    const r = [...document.querySelectorAll('#holdings-table tbody tr')].find(tr => tr.textContent.includes('UI手工测试'));
                    return {
                        price: r.querySelector('[data-col=price]').textContent,
                        mv: r.querySelector('[data-col=market_value]').textContent,
                        weight: r.querySelector('[data-col=weight]').textContent,
                        hasBadge: r.textContent.includes('待估值'),
                    };
                })()""")
                assert t1_check == {'price': '—', 'mv': '—', 'weight': '—', 'hasBadge': True}, t1_check

                # Edit: asset_id readOnly
                await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].find(r=>r.textContent.includes('UI手工测试')).querySelector('[data-col=actions] button').click()")
                await wait("document.getElementById('holding-drawer').open")
                assert await evaluate("document.getElementById('holding-asset-id').readOnly")
                assert not await evaluate("document.getElementById('holding-edit-code-note').hidden")
                await evaluate("document.getElementById('holding-quantity').value='3';document.getElementById('holding-form').requestSubmit()")
                await wait("!document.getElementById('holding-drawer').open")
                assert await evaluate("!document.getElementById('overview-update').hidden")

                # Delete (zero-out) modal
                await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].find(r=>r.textContent.includes('UI手工测试')).querySelectorAll('[data-col=actions] button')[1].click()")
                await wait("document.getElementById('delete-confirm-dialog').open")
                assert await evaluate("document.getElementById('cash-delete-note').textContent.includes('数量设为 0')")
                expected_modal = 44 if mobile else 40
                assert await evaluate("document.getElementById('cash-delete-submit').offsetHeight") == expected_modal
                contrast = await evaluate(r"""(()=>{const c=getComputedStyle(document.getElementById('cash-delete-submit')).backgroundColor.match(/\d+/g).slice(0,3).map(Number).map(x=>{x/=255;return x<=.04045?x/12.92:((x+.055)/1.055)**2.4});return 1.05/(.2126*c[0]+.7152*c[1]+.0722*c[2]+.05)})()""")
                assert contrast >= 5
                await evaluate("document.getElementById('cash-delete-submit').click()")
                await wait("!document.getElementById('delete-confirm-dialog').open && !document.getElementById('holdings-table').textContent.includes('UI手工测试')")

        # Terminated backend retains draft in holding drawer
        processes[0].terminate()
        processes[0].join(5)
        assert client.get('/api/accounts/lx/manual-holdings').status_code == 200
        await evaluate("document.getElementById('holding-add-btn').click();document.getElementById('holding-broker').value='中金财富';document.getElementById('holding-asset-id').value='DRAFT';document.getElementById('holding-asset-name').value='保留草稿';document.getElementById('holding-quantity').value='15';document.getElementById('holding-form').requestSubmit()")
        await wait("document.getElementById('holding-drawer-notice').textContent.includes('暂不可用')")
        assert await evaluate("document.getElementById('holding-quantity').value") == '15'
        await evaluate("document.querySelector('[data-close=holding-drawer]').click()")
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 820, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})

    harness.run_chrome_flow(tmp_path / 'chrome', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_p1a_overview_and_broker_holdings_chrome(tmp_path, monkeypatch):
    import tests.test_web_login_ui as harness
    orig_make_app = harness._make_app

    def make_p1a_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("DELETE FROM holdings WHERE account='acct_primary'")
            db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
            db.execute("ALTER TABLE holdings_snapshot RENAME TO hs_p1a_orig")
            db.execute("CREATE TABLE holdings_snapshot AS SELECT * FROM hs_p1a_orig")
            entries = [
                ('AAPL', '苹果', 'us_stock', '中金财富', '400.00', '美国资产'),
                ('FUND_A', '沪深300ETF', 'fund', '中金财富', '150.00', '中国资产'),
                ('CNY-CASH', '人民币现金', 'cash', '中金财富', '100.00', '现金'),
                ('AAPL', '苹果', 'us_stock', '富途', '250.00', '美国资产'),
                ('CNY-CASH', '人民币现金', 'cash', '富途', '100.00', '现金'),
                ('CNY-FUTU-PENDING', '富途在途资产', 'other', '富途', '50.00', '港股资产'),
                ('UNPRICED_B', '未估值标的', 'a_stock', '招商证券', None, '中国资产'),
            ]
            for idx, (aid, name, kind, broker, mv, region) in enumerate(entries):
                db.execute(
                    "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,asset_class,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f'p1a-h-{idx}', 'acct_primary', broker, aid, name, kind, '10', 'CNY', region, '2026-12-18T00:00:00Z', '2026-12-18T00:00:00Z'),
                )
                for day in ('2026-12-16', '2026-12-18'):
                    db.execute(
                        "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f'p1a-s-{idx}-{day}', day, 'acct_primary', aid, name, broker, '10', 'CNY', mv, mv, mv, f'p1a-s-{idx}-{day}', day + 'T00:15:00Z'),
                    )
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_p1a_app)

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
        await wait("document.querySelectorAll('#holdings-allocation tbody tr').length === 2")

        # Overview: Asset Distribution keeps 在途资产 separate; Top 10 excludes cash/MMF/in-transit & unpriced, merges AAPL = 650.00
        assert await evaluate("!document.getElementById('broker-allocation')")
        assert await evaluate("document.getElementById('category-allocation').textContent.includes('在途资产')")
        assert await evaluate("document.getElementById('holdings-allocation').textContent.includes('苹果') && document.getElementById('holdings-allocation').textContent.includes('650.00')")
        assert not await evaluate("document.getElementById('holdings-allocation').textContent.includes('人民币现金')")
        assert not await evaluate("document.getElementById('holdings-allocation').textContent.includes('在途资产')")
        assert not await evaluate("document.getElementById('holdings-allocation').textContent.includes('未估值标的')")

        # Click AAPL in Top 10 -> Asset Detail Drawer shows summary + 2 brokers breakdown
        await evaluate("document.querySelector('#holdings-allocation .row-title-btn').click()")
        await wait("document.getElementById('asset-detail-dialog').open")
        detail_txt = await evaluate("document.getElementById('asset-detail-body').textContent")
        assert '中金财富' in detail_txt and '富途' in detail_txt and '分券商明细' in detail_txt
        await evaluate("document.querySelector('[data-close=asset-detail-dialog]').click()")

        # Holdings: default broker view single-level grouping, hides redundant broker col on desktop
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("document.querySelectorAll('#holdings-table tbody tr.group-broker').length === 3")
        assert await evaluate("!document.querySelector('#holdings-table th[data-col=broker]')") is True

        broker_headers = await evaluate("[...document.querySelectorAll('#holdings-table tbody tr.group-broker')].map(r=>r.textContent)")
        assert broker_headers[0].startswith('中金财富 · 3\u00a0项') and '¥650.00' in broker_headers[0]
        assert broker_headers[1].startswith('富途 · 3\u00a0项') and '¥400.00' in broker_headers[1]
        assert broker_headers[2].startswith('招商证券 · 1\u00a0项') and '含未估值资产' in broker_headers[2]
        assert await evaluate("document.querySelectorAll('#holdings-table tbody tr.group-total').length") == 3

        # Search by broker name works
        await evaluate("document.getElementById('holdings-search').value='富途';document.getElementById('holdings-search').dispatchEvent(new Event('input'))")
        assert await evaluate("document.querySelectorAll('#holdings-table tbody tr.group-broker').length") == 1
        assert await evaluate("document.querySelector('#holdings-table tbody tr.group-broker').textContent.startsWith('富途')")

        # Merged view search cross-broker hint
        await evaluate("document.querySelector('#holdings-view-switch [data-holdings-view=merged]').click()")
        await evaluate("document.getElementById('holdings-search').value='AAPL';document.getElementById('holdings-search').dispatchEvent(new Event('input'))")
        assert await evaluate("document.getElementById('holdings-context').textContent.includes('按券商')")
        await evaluate("document.getElementById('holdings-search').value='';document.getElementById('holdings-search').dispatchEvent(new Event('input'))")

        # Historical as_of preserved across view switches without refetching /holdings
        await evaluate("document.getElementById('snapshot-select').value='2026-12-16';document.getElementById('snapshot-select').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('historical-notice').hidden && document.getElementById('historical-notice').textContent.includes('2026-12-16')")
        await evaluate("window.__holdingsFetches=0;window.__origFetchP1a=window.fetch;window.fetch=function(u,o){if(String(u).includes('/holdings'))window.__holdingsFetches++;return window.__origFetchP1a.call(this,u,o);}")
        for mode in ('category', 'broker', 'merged', 'broker'):
            await evaluate(f"document.querySelector('#holdings-view-switch [data-holdings-view={mode}]').click()")
            assert await evaluate("document.getElementById('snapshot-select').value") == '2026-12-16'
            assert await evaluate("!document.getElementById('historical-notice').hidden")
        assert await evaluate("window.__holdingsFetches") == 0
        await evaluate("window.fetch=window.__origFetchP1a")

        # Mobile 390 and 320 zero overflow + >=44px touch targets
        for w, h in [(390, 844), (320, 568)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': w, 'height': h, 'deviceScaleFactor': 1, 'mobile': True})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
            assert await evaluate('Math.max(0,document.documentElement.scrollWidth-innerWidth)') == 0
            assert await evaluate("[...document.querySelectorAll('#holdings-view-switch button')].every(b=>b.getBoundingClientRect().height>=44)")
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 820, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})

    harness.run_chrome_flow(tmp_path / 'chrome-p1a', flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_p1b_cash_outcomes_202_and_duplicate_pending_chrome(tmp_path, monkeypatch, live_pair):
    from dataclasses import replace
    import tests.test_web_login_ui as harness
    from src.web.auth import AuthStore
    from src.web.app import create_app

    env, client, _, headers, _ = live_pair
    # Seed next-day verified Futu sync evidence so routine date-only Futu confirmation works without voucher!
    env['evidence'].save_cash_write('lx', {
        'status': 'verified',
        'snapshot_id': 'sync-2026-07-27',
        'cash_read_started_at': '2026-07-27T08:30:00+08:00',
        'observed_at_utc': '2026-07-27T00:30:05Z',
    })
    for idx, payload in enumerate([
        {'flow_date': '2026-07-26', 'broker': '中金财富', 'direction': 'DEPOSIT', 'amount': '100', 'currency': 'CNY', 'remark': '第一笔', 'client_request_id': 'p1b-seed-0-0001'},
        {'flow_date': '2026-07-26', 'broker': '中金财富', 'direction': 'DEPOSIT', 'amount': '200', 'currency': 'CNY', 'remark': '第二笔', 'client_request_id': 'p1b-seed-1-0001'},
        {'flow_date': '2026-06-15', 'broker': '中金财富', 'direction': 'DEPOSIT', 'amount': '50', 'currency': 'CNY', 'remark': '历史期', 'client_request_id': 'p1b-seed-2-0001'},
        {'flow_date': '2026-07-26', 'broker': '富途', 'direction': 'DEPOSIT', 'amount': '300', 'currency': 'CNY', 'remark': '富途入金', 'client_request_id': 'p1b-seed-3-0001'},
    ]):
        res = client.post('/api/accounts/lx/cash-flows', json=payload, headers=headers)
        assert res.status_code in (200, 201), res.text

    def make_app(_tmp_path, *, port):
        settings = replace(env['settings'], port=port)
        auth = AuthStore(settings.auth_db_path, session_ttl_seconds=43200)
        return settings, auth, create_app(settings, auth)

    monkeypatch.setattr(harness, '_make_app', make_app)

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length >= 4")

        # Per-account NAV blocker banner visible while unresolved effects exist
        assert await evaluate("!document.getElementById('cash-nav-blocker').hidden && document.getElementById('cash-nav-blocker').textContent.includes('暂停')")

        pending_text = await evaluate("document.getElementById('cash-pending').textContent")
        assert '中金财富 · 2026-07-26 · 入金 · 100.00\u00a0CNY · 第一笔' in pending_text
        assert '中金财富 · 2026-07-26 · 入金 · 200.00\u00a0CNY · 第二笔' in pending_text

        # 1. Confirm 第一笔 with apply_delta (auto-preview!) -> 已调余额 + ~2.6s toast
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('第一笔')).querySelectorAll('button')].find(b=>b.textContent==='确认影响').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.getElementById('mino-toast-host').textContent.includes('余额已调整')")

        # 2. Confirm 第二笔 with already_reflected -> preview shows 0.00 delta and toast never claims balance adjusted
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('第二笔')).querySelectorAll('button')].find(b=>b.textContent==='确认影响').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='already_reflected';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled && document.getElementById('effect-preview-detail').textContent.includes('0.00')")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && (document.getElementById('mino-toast-host').lastElementChild?.textContent || '').includes('余额已包含')")
        assert await evaluate("(() => { const t = document.getElementById('mino-toast-host').lastElementChild?.textContent || ''; return t.includes('余额已包含') && !t.includes('余额已调整'); })()")

        # 3. Confirm 历史期 (record_only auto-previews immediately on open!)
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('历史期')).querySelectorAll('button')].find(b=>b.textContent==='确认影响').click()")
        await wait("document.getElementById('effect-confirm-dialog').open && !document.getElementById('effect-confirm').disabled")
        assert await evaluate("document.getElementById('effect-action-label').hidden")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.getElementById('mino-toast-host').textContent.includes('余额未变')")

        # 4. Confirm 富途入金: historical backfill (>14d) automatically shows anomaly voucher field!
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('富途入金')).querySelectorAll('button')].find(b=>b.textContent==='确认影响').click()")
        await wait("document.getElementById('effect-confirm-dialog').open && !document.getElementById('effect-posting-fields').hidden")
        assert not await evaluate("document.getElementById('effect-voucher-wrap').hidden")
        await evaluate("document.getElementById('effect-posted-date').value='2026-07-26';document.getElementById('effect-arrival-confirmed').checked=true;document.getElementById('effect-reference').value='ft-ui-p1b';document.getElementById('effect-reference').dispatchEvent(new Event('input'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.getElementById('mino-toast-host').textContent.includes('富途已核对')")

        # All blockers resolved -> NAV blocker banner hidden!
        assert await evaluate("document.getElementById('cash-nav-blocker').hidden")

        # Reload and verify persistent 处理结果 column
        await evaluate("window.__preReload = true")
        await send('Page.reload')
        await wait("!window.__preReload && document.readyState==='complete' && !!document.querySelector('#workspace-nav [data-view=cash]')")
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length >= 4")
        outcomes = await evaluate("Object.fromEntries([...document.querySelectorAll('#cash-table tbody tr')].map(r=>[r.cells[6].textContent.trim(), r.cells[7].textContent.trim()]))")
        assert outcomes['第一笔'] == '已调余额'
        assert outcomes['第二笔'] == '余额已含'
        assert outcomes['历史期'] == '仅记录'
        assert outcomes['富途入金'] == '已核对 · 富途同步'

        # 5. Zero-delta remark-only edit -> confirm reports not adjusted
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('第一笔')).querySelectorAll('button')].find(b=>b.dataset.action==='edit').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-remark').value='第一笔改备注';document.getElementById('cash-form').requestSubmit()")
        await wait("!document.getElementById('cash-drawer').open && document.getElementById('cash-table').textContent.includes('第一笔改备注')")
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('第一笔改备注')).querySelectorAll('button')].find(b=>b.textContent==='确认影响').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.getElementById('mino-toast-host').textContent.includes('余额未变')")
        assert await evaluate("[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('第一笔改备注')).cells[7].textContent.trim()") == '仅记录'

        # 6. Mocked HTTP 202, idempotent_replay, 409 compensation_pending, and duplicate pending #id[-6:]
        await evaluate("""(() => {
            window.__origFetchP1b = window.fetch;
            window.__pendingSeed = [
                {record_id: 'cf_dup_111111', effect_id: 'e1', state: 'pending', mode: 'apply', broker: '中金财富', flow_date: '2026-07-26', flow_type: 'DEPOSIT', display_amount: '100.00', currency: 'CNY', remark: null, deleted: true, can_confirm_effect: true, requires_external_action: true, requires_futu_posting: false, operation_legs: []},
                {record_id: 'cf_dup_222222', effect_id: 'e2', state: 'pending', mode: 'apply', broker: '中金财富', flow_date: '2026-07-26', flow_type: 'DEPOSIT', display_amount: '100.00', currency: 'CNY', remark: null, deleted: true, can_confirm_effect: true, requires_external_action: true, requires_futu_posting: false, operation_legs: []},
            ];
            window.__confirmMode = '202';
            window.__cashReloads = 0;
            window.fetch = async (url, opts) => {
                const s = String(url);
                if (s.endsWith('/preview')) {
                    return new Response(JSON.stringify({success: true, preview_hash: 'ph_mock', target_rows: [{broker: '中金财富', currency: 'CNY', before: {quantity: '100.00'}, target_quantity: '0.00'}]}), {status: 200, headers: {'Content-Type': 'application/json'}});
                }
                if (s.endsWith('/confirm')) {
                    if (window.__confirmMode === '202') {
                        return new Response(JSON.stringify({success: true, latest_effect: {state: 'applying', outcome_kind: 'applying', outcome_detail: 'applying', balance_adjusted: false}}), {status: 202, headers: {'Content-Type': 'application/json'}});
                    }
                    if (window.__confirmMode === 'replay') {
                        return new Response(JSON.stringify({success: true, already_applied: true, idempotent_replay: true, latest_effect: {state: 'applied', outcome_kind: 'balance_adjusted', outcome_detail: 'applied_delta', balance_adjusted: true}}), {status: 200, headers: {'Content-Type': 'application/json'}});
                    }
                    return new Response(JSON.stringify({success: false, error_code: 'EFFECT_COMPENSATION_PENDING', message: '确认执行未完全成功，已进入失败待人工核查状态，请刷新后核对现金余额与待处理记录'}), {status: 409, headers: {'Content-Type': 'application/json'}});
                }
                if (s.includes('/cash-flows') && (!opts || !opts.method || opts.method === 'GET')) {
                    window.__cashReloads++;
                    const resp = await window.__origFetchP1b(url, opts);
                    const data = await resp.json();
                    data.pending_effects = window.__pendingSeed;
                    return new Response(JSON.stringify(data), {status: 200, headers: {'Content-Type': 'application/json'}});
                }
                return window.__origFetchP1b(url, opts);
            };
            document.getElementById('cash-year').dispatchEvent(new Event('change'));
        })()""")
        await wait("document.getElementById('cash-pending').textContent.includes('#111111') && document.getElementById('cash-pending').textContent.includes('#222222')")

        # 202 never shows completed; renders in-place processing receipt with 重新检查 + 详情
        await evaluate("document.querySelector('#cash-pending button[data-effect-id=\"e1\"]').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.querySelector('#cash-pending .cf-fb-state')?.textContent === '核对处理中'")
        assert not await evaluate("document.getElementById('mino-toast-host').textContent.includes('核对完成')")

        # Replay on e2 never claims re-adjusted (and keeps e1's in-place processing receipt intact!)
        await evaluate("window.__confirmMode='replay';document.querySelector('#cash-pending button[data-effect-id=\"e2\"]').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.getElementById('mino-toast-host').textContent.includes('未重复调整')")
        assert await evaluate("document.querySelector('#cash-pending .cf-fb-state')?.textContent === '核对处理中'")

        # 409 compensation_pending shows red error + refreshes
        await evaluate("window.__confirmMode='409';window.__cashReloads=0;document.querySelector('#cash-pending button[data-effect-id=\"e2\"]').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("document.getElementById('effect-notice').textContent.includes('失败待人工核查')")
        assert await evaluate("window.__cashReloads >= 1")
        await evaluate("window.fetch = window.__origFetchP1b; document.querySelector('[data-close=effect-confirm-dialog]').click()")

    harness.run_chrome_flow(tmp_path / 'chrome-p1b', flow, expected_network_statuses=(401, 409))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v8_quantitative_multi_viewport_and_touch_regression(tmp_path, monkeypatch):
    """Quantitative multi-viewport (1440/1280x720/1180/820/390/320, light & dark) acceptance for Mino V8."""
    import tests.test_web_login_ui as harness
    orig_make_app = harness._make_app

    def make_v8_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("UPDATE accounts SET display_name='主账户', start_year=2024 WHERE account_id='acct_primary'")
            db.execute("UPDATE accounts SET display_name='辅助账户', start_year=2025 WHERE account_id='acct_secondary'")
            db.execute("UPDATE nav_history SET mtd_pnl='24080.00', ytd_pnl='92850.00', total_value='1864250.00', shares='1495167.82', nav='1.246850', cash_value='351200.00', cash_weight='0.1884', mtd_nav_change='0.0242', ytd_nav_change='0.1864' WHERE account='acct_primary' AND date='2026-12-18'")
            db.execute("DELETE FROM holdings WHERE account='acct_primary'")
            db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
            db.execute("ALTER TABLE holdings_snapshot RENAME TO hs_v8_orig")
            db.execute("CREATE TABLE holdings_snapshot AS SELECT * FROM hs_v8_orig")
            entries = [
                ('00700.HK', '腾讯控股', 'hk_stock', '富途', '416400.00', '港股资产'),
                ('MSFT', '微软', 'us_stock', '富途', '346200.00', '美国资产'),
                ('AAPL', '苹果', 'us_stock', '富途', '226679.05', '美国资产'),
                ('AAPL', '苹果', 'us_stock', '中金财富', '180000.00', '美国资产'),
                ('510300.SH', '沪深300ETF', 'exchange_fund', '中金财富', '338770.95', '中国资产'),
                ('CNY-CASH', '人民币现金', 'cash', '中金财富', '200000.00', '现金'),
                ('CNY-CASH', '人民币现金', 'cash', '富途', '151200.00', '现金'),
                ('CNY-FUTU-PENDING', '富途在途资产', 'other', '富途', '5000.00', '港股资产'),
                ('009999', '中证红利指数基金', 'otc_fund', '招商证券', None, '中国资产'),
            ]
            for idx, (aid, name, kind, broker, mv, region) in enumerate(entries):
                db.execute(
                    "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,asset_class,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (f'v8-h-{idx}', 'acct_primary', broker, aid, name, kind, '100', 'CNY', region, '2026-12-18T00:00:00Z', '2026-12-18T00:00:00Z'),
                )
                for day in ('2026-12-16', '2026-12-18'):
                    db.execute(
                        "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f'v8-s-{idx}-{day}', day, 'acct_primary', aid, name, broker, '100', 'CNY', mv, mv, mv, f'v8-s-{idx}-{day}', day + 'T00:15:00Z'),
                    )
        with sqlite3.connect(settings.operation_state_db_path) as odb:
            odb.execute("DELETE FROM futu_refresh_inbox")
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_v8_app)

    async def flow(send, evaluate, wait):
        # 1. 1440x900 Desktop V8 Quantitative Checks
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
        await wait("document.querySelectorAll('.kpi').length === 8 && document.querySelectorAll('#holdings-allocation tbody tr').length >= 4 && document.querySelectorAll('#nav-chart path.chart-area').length > 0")
        assert await evaluate('Math.max(0,document.documentElement.scrollWidth-innerWidth)') == 0

        # 1a. Sidebar 224px, Mino & H1 vertical center aligned (0px delta), bottom user bar transparent
        rail = await evaluate("""(() => {
            const sb = document.querySelector('.sidebar').getBoundingClientRect();
            const brand = document.querySelector('.sidebar .brand-inline').getBoundingClientRect();
            const h1 = document.getElementById('workspace-title').getBoundingClientRect();
            const brandIcon = document.querySelector('.sidebar .brand-mark').getBoundingClientRect().left;
            const navLefts = [...document.querySelectorAll('#workspace-nav a.nav-item svg')].map(s => s.getBoundingClientRect().left);
            const userRect = document.getElementById('current-username').getBoundingClientRect();
            const acctBtn = document.getElementById('account-menu-btn');
            const acctStyle = getComputedStyle(acctBtn);
            const gearRect = acctBtn.querySelector('svg').getBoundingClientRect();
            return {
                sidebarW: Math.round(sb.width),
                brandCenterY: brand.top + brand.height / 2,
                h1CenterY: h1.top + h1.height / 2,
                brandIcon,
                navLefts,
                userLeft: userRect.left,
                acctBg: acctStyle.backgroundColor,
                acctBorder: acctStyle.borderTopWidth,
                gearRightOfUser: gearRect.left > userRect.right,
            };
        })()""")
        assert rail['sidebarW'] == 224, rail
        assert abs(rail['brandCenterY'] - 50) <= 1.0 and abs(rail['h1CenterY'] - 50) <= 1.0, rail
        assert abs(rail['brandIcon'] - rail['userLeft']) <= 1.0, rail
        assert all(1.0 <= (rail['brandIcon'] - x) <= 3.0 for x in rail['navLefts']), rail
        assert rail['acctBg'] == 'rgba(0, 0, 0, 0)' and rail['acctBorder'] == '0px' and rail['gearRightOfUser'], rail

        # 1b. 8 KPI equal-height 4+4, hero 28px > adjacent 22px, 8th strictly 'CAGR'
        kpi = await evaluate("""(() => {
            const cards = [...document.querySelectorAll('#kpi-grid .kpi')];
            const heights = cards.map(c => Math.round(c.getBoundingClientRect().height));
            const heroSize = parseFloat(getComputedStyle(cards[0].querySelector('.kpi-value')).fontSize);
            const nextSize = parseFloat(getComputedStyle(cards[1].querySelector('.kpi-value')).fontSize);
            const eighth = cards[7].querySelector('.kpi-label').textContent;
            return { heights, heroSize, nextSize, eighth };
        })()""")
        assert len(kpi['heights']) == 8 and max(kpi['heights']) - min(kpi['heights']) <= 1, kpi
        assert kpi['heroSize'] == 28.0 and kpi['nextSize'] == 22.0 and kpi['eighth'] == 'CAGR', kpi

        # 1c. Chart 38px parity + Transparent name-only custom account dropdown + Dual allocation equal height & header baseline
        ctrl = await evaluate("""(() => {
            const acctSel = document.getElementById('investment-account');
            const acctTrig = document.getElementById('investment-account-trigger');
            const acctStyle = getComputedStyle(acctTrig);
            const acctOpts = [...acctSel.options].map(o => o.textContent);
            const customOpts = [...document.querySelectorAll('#investment-account-listbox [role="option"]')].map(o => o.textContent.trim());
            const valRect = acctTrig.querySelector('.mino-select-value').getBoundingClientRect();
            const chevRect = acctTrig.querySelector('svg[data-icon="chevron-down"]').getBoundingClientRect();
            const histBtn = Math.round(document.getElementById('history-btn').getBoundingClientRect().height);
            const chartBtns = [...document.querySelectorAll('#chart-metrics button, #chart-ranges button')].map(b => Math.round(b.getBoundingClientRect().height));
            const chartShells = [...document.querySelectorAll('#chart-metrics, #chart-ranges')].map(el => Math.round(el.getBoundingClientRect().height));
            const cards = [...document.querySelectorAll('.allocation-grid .alloc-card')];
            const cardHs = cards.map(c => Math.round(c.getBoundingClientRect().height));
            const thBottoms = cards.map(c => Math.round(c.querySelector('thead th').getBoundingClientRect().bottom));
            return {
                acctBg: acctStyle.backgroundColor, acctBorder: acctStyle.borderTopWidth, acctOpts, customOpts,
                acctGap: Math.round(chevRect.left - valRect.right),
                histBtn, chartBtns, chartShells, cardHs, thBottoms,
                catCols: document.querySelectorAll('#category-allocation thead th').length,
                holdCols: document.querySelectorAll('#holdings-allocation thead th').length,
            };
        })()""")
        assert ctrl['acctBg'] == 'rgba(0, 0, 0, 0)' and ctrl['acctBorder'] == '0px', ctrl
        assert ctrl['acctOpts'] == ['主账户', '辅助账户'] and ctrl['customOpts'] == ['主账户', '辅助账户'], ctrl
        assert 4 <= ctrl['acctGap'] <= 8, ctrl
        assert ctrl['histBtn'] == 40 and all(h == 32 for h in ctrl['chartBtns']) and all(h == 40 for h in ctrl['chartShells']), ctrl
        assert abs(ctrl['cardHs'][0] - ctrl['cardHs'][1]) <= 1, ctrl
        assert abs(ctrl['thBottoms'][0] - ctrl['thBottoms'][1]) <= 1, ctrl
        assert ctrl['catCols'] == 3 and ctrl['holdCols'] == 3, ctrl

        # 1d. Narrowed account menu inside sidebar + sun/moon icon right-aligned + Esc focus return
        await evaluate("document.getElementById('account-menu-btn').click()")
        await wait("!document.getElementById('account-menu').hidden")
        menu = await evaluate("""(() => {
            const sb = document.querySelector('.sidebar').getBoundingClientRect();
            const m = document.getElementById('account-menu').getBoundingClientRect();
            const items = [...document.querySelectorAll('#account-menu .account-menu-item')];
            const themeBtn = document.getElementById('workspace-theme-toggle');
            const themeIcon = themeBtn.querySelector('svg').getBoundingClientRect();
            const themeLabel = themeBtn.querySelector('span').getBoundingClientRect();
            return {
                withinSidebar: m.right <= sb.right + 1,
                svgs: items.map(b => b.querySelectorAll('svg').length),
                iconRightOfText: themeIcon.left > themeLabel.right,
            };
        })()""")
        assert menu['withinSidebar'] and menu['svgs'] == [0, 1, 0, 0] and menu['iconRightOfText'], menu
        await evaluate("document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}))")
        assert await evaluate("document.getElementById('account-menu').hidden && document.activeElement===document.getElementById('account-menu-btn')")

        # 1e. History drawer 624px zero horizontal clipping on default 6 cols
        await evaluate("document.getElementById('history-btn').click()")
        await wait("document.getElementById('history-dialog').open")
        hist_fit = await evaluate("""(() => {
            const dlg = document.getElementById('history-dialog').getBoundingClientRect();
            const wrap = document.querySelector('#history-dialog .drawer-table-wrap');
            const tbl = document.getElementById('history-table');
            return { width: Math.round(dlg.width), fits: tbl.scrollWidth <= wrap.clientWidth + 1 };
        })()""")
        assert hist_fit['width'] == 624 and hist_fit['fits'], hist_fit
        await evaluate("document.getElementById('history-close').click()")
        await wait("!document.getElementById('history-dialog').open && document.activeElement===document.getElementById('history-btn')")

        # 1f. Dark theme primary button contrast (white bg / charcoal ink >= 10:1)
        await evaluate("document.documentElement.dataset.theme='dark'")
        dark_primary_contrast = await evaluate(r"""(() => {
            const btn = document.getElementById('holding-add-btn');
            const lum = rgb => {
                const c = rgb.match(/\d+/g).slice(0,3).map(Number).map(x => {x/=255; return x<=.04045 ? x/12.92 : ((x+.055)/1.055)**2.4;});
                return .2126*c[0] + .7152*c[1] + .0722*c[2];
            };
            const s = getComputedStyle(btn);
            const l1 = lum(s.backgroundColor), l2 = lum(s.color);
            return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
        })()""")
        assert dark_primary_contrast >= 4.65, dark_primary_contrast
        await evaluate("document.documentElement.dataset.theme='light'")

        # 2. 1280x720 Laptop viewport: fixed drawer footers 100% inside viewport (zero clipping!)
        await send('Emulation.setDeviceMetricsOverride', {'width': 1280, 'height': 720, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click();document.getElementById('holding-add-btn').click()")
        await wait("document.getElementById('holding-drawer').open")
        h_foot = await evaluate("document.getElementById('holding-save').getBoundingClientRect().bottom")
        assert h_foot <= 720, h_foot
        await evaluate("document.querySelector('[data-close=holding-drawer]').click()")

        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click();document.getElementById('cash-add-deposit-btn').click()")
        await wait("document.getElementById('cash-drawer').open")
        c_foot = await evaluate("document.getElementById('cash-save').getBoundingClientRect().bottom")
        assert c_foot <= 720, c_foot
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")

        # 3. 1180x820 Small Desktop: 64px collapsed icon rail centered at x=32px, hero 24px > 22px
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await send('Emulation.setDeviceMetricsOverride', {'width': 1180, 'height': 820, 'deviceScaleFactor': 1, 'mobile': False})
        rail_1180 = await evaluate("""(() => {
            const sidebarW = Math.round(document.querySelector('.sidebar').getBoundingClientRect().width);
            const brand = document.querySelector('.sidebar .brand-inline').getBoundingClientRect();
            const h1 = document.getElementById('workspace-title').getBoundingClientRect();
            const centers = [...document.querySelectorAll('.sidebar .brand-mark, #workspace-nav a.nav-item svg, #account-menu-btn svg')].map(el => {
                const r = el.getBoundingClientRect();
                return r.left + r.width / 2;
            });
            const heroSize = parseFloat(getComputedStyle(document.querySelector('#kpi-grid .kpi:first-child .kpi-value')).fontSize);
            const nextSize = parseFloat(getComputedStyle(document.querySelector('#kpi-grid .kpi:nth-child(2) .kpi-value')).fontSize);
            return { sidebarW, centers, heroSize, nextSize, dy: Math.abs((brand.top + brand.height/2) - (h1.top + h1.height/2)) };
        })()""")
        assert rail_1180['sidebarW'] == 64, rail_1180
        assert all(abs(c - 32.0) <= 1.2 for c in rail_1180['centers']), rail_1180
        assert rail_1180['heroSize'] == 22.0 and rail_1180['nextSize'] == 22.0 and rail_1180['dy'] <= 1.0, rail_1180
        for theme in ('dark', 'light'):
            await evaluate(f"document.documentElement.dataset.theme='{theme}'")
            assert await evaluate('Math.max(0,document.documentElement.scrollWidth-innerWidth)') == 0

        # 4. 820x1180 Tablet Portrait (Lead supplementary #2): chart rendered tick font >= 12px + zero overflow
        await send('Emulation.setDeviceMetricsOverride', {'width': 820, 'height': 1180, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await wait("document.querySelectorAll('#nav-chart .chart-label').length > 0")
        assert await evaluate('Math.max(0,document.documentElement.scrollWidth-innerWidth)') == 0
        axis_px_820 = await evaluate("""(() => {
            const svg = document.getElementById('nav-chart');
            const vbW = svg.viewBox.baseVal.width || 900;
            const scale = svg.getBoundingClientRect().width / vbW;
            return [...svg.querySelectorAll('.chart-label')].map(t => parseFloat(getComputedStyle(t).fontSize) * scale);
        })()""")
        assert axis_px_820 and min(axis_px_820) >= 12.0, axis_px_820

        # 5. 390x844 & 320x740 Mobile + coarse touch: zero-scroll first-screen holdings & >=44px touch targets
        await send('Emulation.setDeviceMetricsOverride', {'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("document.querySelectorAll('#holdings-table tbody tr.group-broker').length === 3")
        for w, h in [(390, 844), (320, 740)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': w, 'height': h, 'deviceScaleFactor': 1, 'mobile': True})
            await evaluate("window.dispatchEvent(new Event('resize')); window.scrollTo(0, 0); document.querySelector('#holdings-view .table-scroll').scrollLeft = 0;")
            await wait("document.getElementById('holdings-table').classList.contains('market-first')")
            first_screen = await evaluate("""(() => {
                const mvTh = document.querySelector('#holdings-table th[data-col=market_value]').getBoundingClientRect();
                const firstRow = [...document.querySelectorAll('#holdings-table tbody tr')].find(r => !r.classList.contains('group-total'));
                const nameCell = firstRow.querySelector('td[data-col=asset]').getBoundingClientRect();
                const mvCell = firstRow.querySelector('td[data-col=market_value]').getBoundingClientRect();
                const minBtnH = Math.min(...[...document.querySelectorAll('#workspace-nav a.nav-item, #account-menu-btn, #holdings-view-switch button, #holding-add-btn')].map(b => b.getBoundingClientRect().height));
                return {
                    scrollX: scrollX, scrollY: scrollY,
                    overflow: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                    mvTh: { right: mvTh.right, bottom: mvTh.bottom, text: document.querySelector('#holdings-table th[data-col=market_value]').textContent },
                    nameCell: { right: nameCell.right, bottom: nameCell.bottom },
                    mvCell: { right: mvCell.right, bottom: mvCell.bottom },
                    minBtnH,
                };
            })()""")
            assert first_screen['overflow'] == 0 and first_screen['scrollX'] == 0 and first_screen['scrollY'] == 0, first_screen
            assert first_screen['mvTh']['text'] == '市值 · 人民币'
            assert first_screen['mvTh']['right'] <= w + 1 and first_screen['mvTh']['bottom'] <= h, first_screen
            assert first_screen['nameCell']['right'] <= w + 1 and first_screen['nameCell']['bottom'] <= h, first_screen
            assert first_screen['mvCell']['right'] <= w + 1 and first_screen['mvCell']['bottom'] <= h, first_screen
            assert first_screen['minBtnH'] >= 44.0, first_screen

        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 820, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})

    harness.run_chrome_flow(tmp_path / 'chrome-v8', flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_r1_deepreview_v8_edge_cases_chrome(tmp_path, monkeypatch):
    """End-to-end Chrome verification for R1 findings DR-06, DR-07, DR-09, DR-10, DR-14, DR-17, DR-18, DR-20, DR-21."""
    import tests.test_web_login_ui as harness
    orig_make_app = harness._make_app

    def make_r1_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("UPDATE accounts SET display_name='主账户', start_year=2024 WHERE account_id='acct_primary'")
            db.execute("UPDATE nav_history SET pnl='-0.001', mtd_nav_change='-0.00001' WHERE account='acct_primary' AND date='2026-12-18'")
            db.execute("DELETE FROM holdings WHERE account='acct_primary'")
            db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
            db.execute("ALTER TABLE holdings_snapshot RENAME TO hs_r1_orig")
            db.execute("CREATE TABLE holdings_snapshot AS SELECT * FROM hs_r1_orig")
            # Priced manual holding + zero-qty manual holding in same broker + MMF + Cash + deleted snapshot-only row
            live_rows = [
                ('r1-1', '中金财富', '510300.SH', '沪深300ETF', 'exchange_fund', '100', 'CNY', '中国资产', 'manual'),
                ('r1-2', '中金财富', '000001.SZ', '平安银行清零', 'a_stock', '0', 'CNY', '中国资产', 'manual'),
                ('r1-3', '中金财富', 'CNY-CASH', '人民币现金', 'cash', '200000', 'CNY', '现金', 'manual'),
                ('r1-4', '中金财富', '511990.SH', '华宝添益货基', 'mmf', '1000', 'CNY', '现金', 'manual'),
                ('r1-5', '富途', 'AAPL', '苹果', 'us_stock', '100', 'USD', '美国资产', 'futu_sync'),
            ]
            for rid, broker, aid, name, kind, qty, ccy, region, src in live_rows:
                db.execute(
                    "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,asset_class,data_source,row_version,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?)",
                    (rid, 'acct_primary', broker, aid, name, kind, qty, ccy, region, src, '2026-12-18T00:00:00Z', '2026-12-18T00:00:00Z'),
                )
            snap_rows = [
                ('2026-12-18', '中金财富', '510300.SH', '沪深300ETF', '100', 'CNY', '3000.00', '300000.00'),
                ('2026-12-18', '中金财富', 'CNY-CASH', '人民币现金', '200000', 'CNY', '1.00', '200000.00'),
                ('2026-12-18', '中金财富', '511990.SH', '华宝添益货基', '1000', 'CNY', '100.00', '100000.00'),
                ('2026-12-18', '富途', 'AAPL', '苹果', '100', 'USD', '2200.00', '220000.00'),
                # Deleted manual holding present only in snapshot (must NOT resurrect in live view!)
                ('2026-12-18', '中金财富', 'DEL-ONLY', '已删除标的', '10', 'CNY', '100.00', '1000.00'),
                # Historical snapshot 2026-12-16 with different AAPL quantity/value
                ('2026-12-16', '富途', 'AAPL', '苹果', '80', 'USD', '2000.00', '160000.00'),
            ]
            for idx, (day, broker, aid, name, qty, ccy, px, mv) in enumerate(snap_rows):
                db.execute(
                    "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f'r1-s-{idx}', day, 'acct_primary', aid, name, broker, qty, ccy, px, px, mv, f'r1-s-{idx}', day + 'T00:15:00Z'),
                )
            # Add pending_fx USD cash flow in 2025 (different year!) + completed USD cash flow in 2026
            db.execute("DELETE FROM cash_flow WHERE account='acct_primary'")
            db.execute(
                "INSERT INTO cash_flow(record_id,flow_date,account,broker,amount,currency,flow_type,exchange_rate,cny_amount,source,remark,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,NULL,NULL,'manual','2025待补汇率',?,?)",
                ('cf-pend-2025', '2025-12-15', 'acct_primary', '中金财富', '100', 'USD', 'DEPOSIT', '2025-12-15T01:00:00Z', '2025-12-15T01:00:00Z'),
            )
            db.execute(
                "INSERT INTO cash_flow(record_id,flow_date,account,broker,amount,currency,flow_type,exchange_rate,cny_amount,source,remark,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,'7.20','720.00','manual','2026美元已完成',?,?)",
                ('cf-usd-2026', '2026-12-18', 'acct_primary', '中金财富', '100', 'USD', 'DEPOSIT', '2026-12-18T01:00:00Z', '2026-12-18T01:00:00Z'),
            )
        from src.app.operation_state import OperationStateStore
        OperationStateStore(db_path=settings.operation_state_db_path, data_dir=settings.data_dir)
        with sqlite3.connect(settings.operation_state_db_path) as odb:
            odb.execute("DELETE FROM futu_refresh_inbox")
            odb.execute(
                "INSERT INTO cash_flow_fx_confirmations(confirmation_id,record_id,source_hash,exchange_rate,exchange_rate_date,exchange_rate_source,exchange_rate_evidence_type,cny_amount,confirmation_json,confirmed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                ('fxc-r1-1', 'cf-usd-2026', 'h1', '7.20', '2026-12-18', 'ecb_frankfurter_app', 'provider', '720.00', json.dumps({'flow_date': '2026-12-18', 'fetched_at': '2026-12-18T02:00:00Z'}), '2026-12-18T02:00:00Z'),
            )
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_r1_app)

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await wait("document.querySelectorAll('#kpi-grid .kpi').length === 8")

        # DR-17: Near-zero negative daily_pnl / daily_nav_change must NOT render -0.0%, -0.00%, +0.00%, -¥0.00
        kpi_text = await evaluate("document.getElementById('kpi-grid').textContent")
        for forbidden_zero in ('-0.0%', '-0.00%', '+0.00%', '-¥0.00'):
            assert forbidden_zero not in kpi_text, kpi_text

        # DR-10: Overview NAV blocker is visible for pending_fx and jumps to cashflows
        assert await evaluate("!document.getElementById('overview-nav-blocker').hidden")

        # DR-20: Hash with query '#holdings?view=category' resolves cleanly to holdings view
        await evaluate("location.hash = '#holdings?view=category'")
        await wait("!document.getElementById('holdings-view').hidden && document.querySelectorAll('#holdings-table tbody tr').length > 0")

        # R3 Visual QA-2 / P1-1: leading calendar icon in #snapshot-select-trigger does not overlap label
        snap_icon_gap = await evaluate("""(() => {
            const trig = document.getElementById('snapshot-select-trigger');
            const cal = trig.querySelector('svg[data-icon="calendar"]').getBoundingClientRect();
            const val = trig.querySelector('.mino-select-value').getBoundingClientRect();
            const chev = trig.querySelector('svg[data-icon="chevron-down"]').getBoundingClientRect();
            return { calGap: val.left - cal.right, chevGap: chev.left - val.right };
        })()""")
        assert snap_icon_gap['calGap'] >= 4.0 and snap_icon_gap['chevGap'] >= 4.0, snap_icon_gap

        # DR-07: Deleted snapshot-only holding '已删除标的' does NOT resurrect in live view
        assert await evaluate("!document.getElementById('holdings-table').textContent.includes('已删除标的')")

        # DR-06: Enabling '显示清零' keeps broker subtotal exact (NOT tainted to '含未估值资产')
        await evaluate("const cb = document.getElementById('holding-include-zero'); cb.checked = true; cb.dispatchEvent(new Event('change'));")
        await wait("document.getElementById('holdings-table').textContent.includes('平安银行清零')")
        subtotal_info = await evaluate("""(() => {
            const brokerRows = [...document.querySelectorAll('#holdings-table tbody tr.group-broker')];
            const zj = brokerRows.find(r => r.textContent.includes('中金财富'));
            return zj ? zj.textContent : '';
        })()""")
        assert '600,000.00' in subtotal_info and '含未估值' not in subtotal_info, subtotal_info

        # DR-07: Historical snapshot detail vs Overview Top 10 latest snapshot isolation + CASH+MMF detail
        await evaluate("const d = document.getElementById('snapshot-select'); d.value = '2026-12-16'; d.dispatchEvent(new Event('change'));")
        await wait("!document.getElementById('historical-notice').hidden && document.getElementById('holdings-table').textContent.includes('160,000.00')")
        await evaluate("document.querySelector('#holdings-table button.row-title-btn').click()")
        await wait("document.getElementById('asset-detail-dialog').open")
        hist_detail = await evaluate("document.getElementById('asset-detail-sub').textContent + ' | ' + document.getElementById('asset-detail-body').textContent")
        assert '160,000.00' in hist_detail and '2026-12-16' in hist_detail and '持有数量80' in hist_detail, hist_detail
        await evaluate("document.querySelector('[data-close=asset-detail-dialog]').click()")

        # Switch back to overview and click AAPL in Top 10 -> must show latest (220,000.00), NOT historical (160,000.00)!
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await wait("!document.getElementById('overview-view').hidden && document.querySelectorAll('#holdings-allocation button.row-title-btn').length > 0")
        await evaluate("[...document.querySelectorAll('#holdings-allocation button.row-title-btn')].find(b => b.textContent.includes('苹果')).click()")
        await wait("document.getElementById('asset-detail-dialog').open")
        ov_detail = await evaluate("document.getElementById('asset-detail-body').textContent")
        assert '220,000.00' in ov_detail and '160,000.00' not in ov_detail, ov_detail
        await evaluate("document.querySelector('[data-close=asset-detail-dialog]').click()")

        # DR-21: Opening password dialog closes #account-menu; Esc resets inputs & eye button aria-label
        await evaluate("document.getElementById('account-menu-btn').click()")
        await wait("!document.getElementById('account-menu').hidden")
        await evaluate("document.getElementById('open-password-btn').click()")
        await wait("document.getElementById('password-dialog').open")
        assert await evaluate("document.getElementById('account-menu').hidden && document.getElementById('account-menu-btn').getAttribute('aria-expanded') === 'false'")
        await evaluate("document.getElementById('current-password').value = 'secret-temp'; document.querySelector('[data-pw-toggle=current-password]').click();")
        assert await evaluate("document.getElementById('current-password').type === 'text'")
        await evaluate("document.getElementById('password-dialog').close()")
        await wait("!document.getElementById('password-dialog').open && document.getElementById('current-password').value === ''")
        pw_reset = await evaluate("""({
            val: document.getElementById('current-password').value,
            type: document.getElementById('current-password').type,
            pressed: document.querySelector('[data-pw-toggle=current-password]').getAttribute('aria-pressed'),
            label: document.querySelector('[data-pw-toggle=current-password]').getAttribute('aria-label'),
        })""")
        assert pw_reset == {'val': '', 'type': 'password', 'pressed': 'false', 'label': '显示当前密码'}, pw_reset

        # DR-10 & DR-20: Cashflows page: year filter does NOT hide pending_fx banner, fx_source tooltip is pure Chinese
        await evaluate("document.getElementById('overview-go-cash').click()")
        await wait("!document.getElementById('cash-view').hidden && document.querySelectorAll('#cash-table tbody tr').length >= 1")
        await evaluate("const y = document.getElementById('cash-year'); y.value = '2026'; y.dispatchEvent(new Event('change'));")
        await wait("document.querySelectorAll('#cash-table tbody tr').length === 1")
        cash_check = await evaluate("""(() => {
            const pendText = document.getElementById('cash-pending').textContent;
            const rateCell = document.querySelector('#cash-table tbody tr td[title]');
            return { pendHidden: document.getElementById('cash-pending').hidden, pendText, rateTitle: rateCell ? rateCell.getAttribute('title') : '' };
        })()""")
        assert not cash_check['pendHidden'] and '待补' in cash_check['pendText'], cash_check
        assert '欧洲央行历史汇率' in cash_check['rateTitle'] and 'ecb_frankfurter' not in cash_check['rateTitle'], cash_check

        # R3 Visual QA-2 / P1-1: #cash-year-trigger has non-overlapping leading calendar icon; #cash-type-trigger has none
        cash_sel_layout = await evaluate("""(() => {
            const yt = document.getElementById('cash-year-trigger');
            const tt = document.getElementById('cash-type-trigger');
            const cal = yt.querySelector('svg[data-icon="calendar"]').getBoundingClientRect();
            const yVal = yt.querySelector('.mino-select-value').getBoundingClientRect();
            return { yearCalGap: yVal.left - cal.right, typeHasCal: !!tt.querySelector('svg[data-icon="calendar"]') };
        })()""")
        assert cash_sel_layout['yearCalGap'] >= 4.0 and cash_sel_layout['typeHasCal'] is False, cash_sel_layout

        # DR-14 + DR-09: Mock Futu pending effect to test posted_date voucher hide/show, confirm failure stays disabled, and 390px touch >=44px
        await evaluate(r"""(() => {
            window.__origFetchR1 = window.fetch;
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                if (s.includes('/api/accounts/acct_primary/cash-flows') && (!opts.method || opts.method === 'GET')) {
                    return new Response(JSON.stringify({
                        success: true, account: 'acct_primary',
                        summary: { total_deposit_cny: '1000.00', total_withdraw_cny: '0.00', net_flow_cny: '1000.00', total_count: 1, completed_count: 1, pending_count: 1, unpriced_count: 0 },
                        nav_blockers: { blocked: true, pending_effects_count: 1, pending_fx_count: 0, fx_gap_count: 0, total_blockers: 1 },
                        available_years: [2026], effects_available: true,
                        pending_effects: [{
                            effect_id: 'eff-futu-r1', record_id: 'cf-futu-r1', state: 'pending', mode: 'record_only',
                            deleted: false, flow_date: '2026-12-18', broker: '富途', currency: 'CNY',
                            flow_type: 'DEPOSIT', display_amount: '100.00', remark: '富途测试',
                            can_confirm_effect: true,
                            requires_external_action: false, requires_futu_posting: true, requires_futu_voucher: false,
                            futu_anomaly_reasons: [], operation_legs: [],
                        }],
                        items: [],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff-futu-r1/preview')) {
                    const body = JSON.parse(opts.body || '{}');
                    const pd = body.futu_posting && body.futu_posting.posted_date;
                    if (pd && pd !== '2026-12-18' && !(body.futu_posting && body.futu_posting.reference)) {
                        return new Response(JSON.stringify({
                            success: false, error_code: 'FUTU_VOUCHER_REQUIRED',
                            message: '入账日期与资金日期不同，请补充富途入账凭证',
                        }), { status: 422, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({
                        success: true, preview_hash: 'h-r1-ok', mode: 'record_only', target_rows: [],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff-futu-r1/confirm')) {
                    return new Response(JSON.stringify({
                        success: false, error_code: 'EFFECT_PREVIEW_STALE',
                        message: '预览结果已变化，请重新确认',
                    }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR1(url, opts);
            };
        })()""")
        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('#cash-pending button.alert-bar-action:not([disabled])') !== null")
        await evaluate("document.querySelector('#cash-pending button.alert-bar-action:not([disabled])').click()")
        await wait("document.getElementById('effect-confirm-dialog').open && document.getElementById('effect-confirm').disabled")
        assert await evaluate("document.getElementById('effect-voucher-wrap').hidden === true")
        # R3 Visual QA-1: Futu arrival checkbox is compact (<=24px) & sibling label flows horizontally inside dialog
        futu_cb_desktop = await evaluate("""(() => {
            const dlg = document.getElementById('effect-confirm-dialog').getBoundingClientRect();
            const cb = document.getElementById('effect-arrival-confirmed').getBoundingClientRect();
            const lbl = document.querySelector('#effect-posting-fields .checkbox-field span').getBoundingClientRect();
            return { cbW: cb.width, cbH: cb.height, lblW: lbl.width, lblH: lbl.height, lblRight: lbl.right, dlgRight: dlg.right };
        })()""")
        assert futu_cb_desktop['cbW'] <= 24.0 and futu_cb_desktop['cbH'] <= 24.0, futu_cb_desktop
        assert futu_cb_desktop['lblW'] > futu_cb_desktop['lblH'] * 2 and futu_cb_desktop['lblRight'] <= futu_cb_desktop['dlgRight'] - 8, futu_cb_desktop
        # User explicitly checks arrival confirmation -> triggers routine preview without voucher
        await evaluate("const ac = document.getElementById('effect-arrival-confirmed'); ac.checked = true; ac.dispatchEvent(new Event('change'));")
        await wait("!document.getElementById('effect-confirm').disabled")
        # Change posted_date -> triggers FUTU_VOUCHER_REQUIRED -> voucher wrap opens
        await evaluate("const pd = document.getElementById('effect-posted-date'); pd.value = '2026-12-19'; pd.dispatchEvent(new Event('change'));")
        await wait("!document.getElementById('effect-voucher-wrap').hidden")

        # DR-09: At 390x844 touch, #effect-posted-date & #effect-reference are >= 44px
        await send('Emulation.setDeviceMetricsOverride', {'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        modal_heights = await evaluate("""({
            pdH: document.getElementById('effect-posted-date').getBoundingClientRect().height,
            refH: document.getElementById('effect-reference').getBoundingClientRect().height,
            cbW: document.getElementById('effect-arrival-confirmed').getBoundingClientRect().width,
            lblW: document.querySelector('#effect-posting-fields .checkbox-field span').getBoundingClientRect().width,
            lblH: document.querySelector('#effect-posting-fields .checkbox-field span').getBoundingClientRect().height,
            lblRight: document.querySelector('#effect-posting-fields .checkbox-field span').getBoundingClientRect().right,
            dlgRight: document.getElementById('effect-confirm-dialog').getBoundingClientRect().right,
        })""")
        assert modal_heights['pdH'] >= 44.0 and modal_heights['refH'] >= 44.0, modal_heights
        assert modal_heights['cbW'] <= 24.0 and modal_heights['lblW'] > modal_heights['lblH'] * 2 and modal_heights['lblRight'] <= modal_heights['dlgRight'] - 4, modal_heights

        # Revert posted_date back to 2026-12-18 -> temporary voucher wrap hides again!
        await evaluate("{ const el = document.getElementById('effect-posted-date'); el.value = '2026-12-18'; el.dispatchEvent(new Event('change')); }")
        await wait("document.getElementById('effect-voucher-wrap').hidden && !document.getElementById('effect-confirm').disabled")

        # Confirm fails with 409 -> #effect-confirm MUST stay disabled!
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("document.getElementById('effect-notice').textContent.includes('预览结果已变化')")
        assert await evaluate("document.getElementById('effect-confirm').disabled === true")
        await evaluate("window.fetch = window.__origFetchR1; document.querySelector('[data-close=effect-confirm-dialog]').click()")

        # DR-09: 820x1180 + coarse touch: .segmented wraps/fits 44px buttons without vertical clipping
        await send('Emulation.setDeviceMetricsOverride', {'width': 820, 'height': 1180, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("!document.getElementById('holdings-view').hidden")
        seg_box = await evaluate("""(() => {
            const seg = document.getElementById('holdings-view-switch');
            const sr = seg.getBoundingClientRect();
            const btns = [...seg.querySelectorAll('button')].map(b => b.getBoundingClientRect());
            return {
                minBtnH: Math.min(...btns.map(b => b.height)),
                maxBtnBottom: Math.max(...btns.map(b => b.bottom)),
                segBottom: sr.bottom,
            };
        })()""")
        assert seg_box['minBtnH'] >= 44.0 and seg_box['maxBtnBottom'] <= seg_box['segBottom'] + 2.0, seg_box

        # DR-17: 820px tablet Y-axis tick labels stay inside SVG left edge (x >= svg.left) AND dense 1200-point chart has zero X-tick overlap
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate(r"""(() => {
            window.__origFetchChart = window.fetch;
            window.fetch = async (url, opts = {}) => {
                if (String(url).includes('/nav-history')) {
                    const items = [];
                    const base = new Date('2022-01-01T00:00:00Z');
                    for (let i = 0; i < 1200; i++) {
                        const d = new Date(base.getTime() + i * 86400000).toISOString().slice(0, 10);
                        items.push({
                            date: d, nav: (1 + i * 0.0005).toFixed(6),
                            total_value: (12345678.90 + i * 1000).toFixed(2),
                            shares: '10000000.00', daily_pnl: '1000.00',
                            daily_nav_change: '0.000500', gap_type: 'none',
                            finality_status: 'final', has_holdings_snapshot: false,
                        });
                    }
                    return new Response(JSON.stringify({ success: true, account: 'acct_primary', range: '1y', series: items, table_rows: items }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchChart(url, opts);
            };
        })()""")
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await wait("!document.getElementById('overview-view').hidden")
        await evaluate("[...document.querySelectorAll('#chart-ranges button')].find(b => b.textContent.trim() === '近一年').click()")
        await wait("document.querySelectorAll('#nav-chart .x-axis-label').length >= 2 && document.querySelectorAll('#nav-chart .chart-hit').length === 1200")
        chart_check = await evaluate("""(() => {
            const svg = document.getElementById('nav-chart');
            const sr = svg.getBoundingClientRect();
            const yLefts = [...svg.querySelectorAll('.chart-label:not(.x-axis-label)')].map(el => el.getBoundingClientRect().left);
            const xRects = [...svg.querySelectorAll('.x-axis-label')].map(el => el.getBoundingClientRect()).sort((a, b) => a.left - b.left);
            let xOverlap = false;
            for (let i = 0; i + 1 < xRects.length; i++) {
                if (xRects[i].right > xRects[i + 1].left + 1) xOverlap = true;
            }
            return { svgLeft: sr.left, minYLeft: Math.min(...yLefts), xCount: xRects.length, xOverlap };
        })()""")
        assert chart_check['minYLeft'] >= chart_check['svgLeft'] - 1.0, chart_check
        assert chart_check['xCount'] >= 2 and not chart_check['xOverlap'], chart_check
        await evaluate("window.fetch = window.__origFetchChart")

    harness.run_chrome_flow(tmp_path / 'chrome-r1', flow, expected_network_statuses=(401, 409, 422))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_r4_red_up_green_down_and_row_icon_buttons_chrome(tmp_path, monkeypatch):
    """End-to-end Chrome verification for R4: Red-Up/Green-Down PnL decoupling + pure-icon Edit/Delete buttons."""
    import tests.test_web_login_ui as harness
    orig_make_app = harness._make_app

    def make_r4_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("UPDATE accounts SET display_name='主账户', start_year=2025 WHERE account_id='acct_primary'")
            # Positive daily pnl & ytd_nav_change, negative mtd_nav_change & mtd_pnl, zero cagr / near-zero check
            db.execute(
                "UPDATE nav_history SET pnl='18420.50', mtd_nav_change='-0.0215', mtd_pnl='-15200.00', "
                "ytd_nav_change='0.1138', ytd_pnl='196856.22' WHERE account='acct_primary' AND date='2026-12-18'"
            )
            db.execute(
                "UPDATE nav_history SET pnl='-6400.00', mtd_nav_change='0.00000', mtd_pnl='0.00' "
                "WHERE account='acct_primary' AND date='2026-12-16'"
            )
            db.execute("DELETE FROM holdings WHERE account='acct_primary'")
            db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
            db.execute("ALTER TABLE holdings_snapshot RENAME TO hs_r4_orig")
            db.execute("CREATE TABLE holdings_snapshot AS SELECT * FROM hs_r4_orig")
            rows = [
                ('r4-1', '中金财富', '510300.SH', '沪深300ETF', 'exchange_fund', '100', 'CNY', '中国资产', 'manual'),
                ('r4-2', '富途', 'AAPL', '苹果', 'us_stock', '100', 'USD', '美国资产', 'futu_sync'),
            ]
            for rid, broker, aid, name, kind, qty, ccy, region, src in rows:
                db.execute(
                    "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,asset_class,data_source,row_version,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?)",
                    (rid, 'acct_primary', broker, aid, name, kind, qty, ccy, region, src, '2026-12-18T00:00:00Z', '2026-12-18T00:00:00Z'),
                )
                db.execute(
                    "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f'r4-s-{rid}', '2026-12-18', 'acct_primary', aid, name, broker, qty, ccy, '1000.00', '1000.00', '100000.00', f'r4-s-{rid}', '2026-12-18T00:15:00Z'),
                )
            db.execute("DELETE FROM cash_flow WHERE account='acct_primary'")
            db.execute(
                "INSERT INTO cash_flow(record_id,flow_date,account,broker,amount,currency,flow_type,exchange_rate,cny_amount,source,remark,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,'1.0000','50000.00','manual','测试入金',?,?)",
                ('cf-r4-1', '2026-12-18', 'acct_primary', '中金财富', '50000', 'CNY', 'DEPOSIT', '2026-12-18T01:00:00Z', '2026-12-18T01:00:00Z'),
            )
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_r4_app)

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await wait("document.querySelectorAll('#kpi-grid .kpi').length === 8 && document.querySelectorAll('#nav-chart line.chart-line').length > 0")

        # 1. Verify Red-Up / Green-Down + Status/Danger Non-Inversion across Light, Explicit Dark, and System Dark!
        for mode in ('light', 'dark', 'system-dark'):
            if mode == 'light':
                await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'light'}]})
                await evaluate("document.documentElement.dataset.theme='light'")
            elif mode == 'dark':
                await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'light'}]})
                await evaluate("document.documentElement.dataset.theme='dark'")
            else:
                await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'dark'}]})
                await evaluate("delete document.documentElement.dataset.theme")

            colors = await evaluate(r"""(() => {
                const rgb = el => {
                    const m = getComputedStyle(el).color.match(/\d+/g).map(Number);
                    return { r: m[0], g: m[1], b: m[2] };
                };
                const strokeRgb = el => {
                    const m = getComputedStyle(el).stroke.match(/\d+/g).map(Number);
                    return { r: m[0], g: m[1], b: m[2] };
                };
                const kpis = [...document.querySelectorAll('#kpi-grid .kpi .kpi-value')];
                // [2]=当日盈亏(+), [4]=本月收益率(-), [5]=今年以来收益率(+), [6]=累计收益率(—), [1]=单位净值(neutral)
                const posKpi = rgb(kpis[2]);
                const negKpi = rgb(kpis[4]);
                const emptyKpiCls = kpis[6].className;
                const neutralText = rgb(kpis[1]);
                const curve = strokeRgb(document.querySelector('#nav-chart line.chart-line'));
                const readoutPosEl = document.querySelector('#chart-readout .chart-readout-pos');
                const readoutPos = readoutPosEl ? rgb(readoutPosEl) : null;
                // Probe status-ok vs status-danger decoupling on workspace
                const tmpOk = document.createElement('p');
                tmpOk.className = 'subtle-notice result-info';
                const tmpErr = document.createElement('p');
                tmpErr.className = 'subtle-notice result-error';
                document.body.append(tmpOk, tmpErr);
                const okCol = rgb(tmpOk), errCol = rgb(tmpErr);
                tmpOk.remove(); tmpErr.remove();
                return { posKpi, negKpi, emptyKpiCls, neutralText, curve, readoutPos, okCol, errCol };
            })()""")
            # Positive PnL = RED (R > G), Negative PnL = GREEN (G > R), Missing/0 = neutral
            assert colors['posKpi']['r'] > colors['posKpi']['g'] + 40, (mode, colors)
            assert colors['negKpi']['g'] > colors['negKpi']['r'] + 30, (mode, colors)
            assert colors['readoutPos'] and colors['readoutPos']['r'] > colors['readoutPos']['g'] + 40, (mode, colors)
            assert 'is-pos' not in colors['emptyKpiCls'] and 'is-neg' not in colors['emptyKpiCls'], (mode, colors)
            # Non-inversion: success stays GREEN (G > R), error stays RED (R > G), chart line stays BLUE (B > R & B > G)
            assert colors['okCol']['g'] > colors['okCol']['r'] + 30, (mode, colors)
            assert colors['errCol']['r'] > colors['errCol']['g'] + 40, (mode, colors)
            assert colors['curve']['b'] > colors['curve']['r'] and colors['curve']['b'] > colors['curve']['g'], (mode, colors)

        # Reset to light theme and inspect Chart keyboard ArrowLeft negative readout + History drawer (6-col & expanded)
        await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'light'}]})
        await evaluate("document.documentElement.dataset.theme='light'")
        await evaluate("(() => { const w=document.getElementById('chart-svg-wrap'); w.focus(); w.dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowLeft',bubbles:true})); })()")
        await wait("document.querySelector('#chart-readout .chart-readout-neg') !== null")
        neg_readout = await evaluate("""(() => {
            const m = getComputedStyle(document.querySelector('#chart-readout .chart-readout-neg')).color.match(/\\d+/g).map(Number);
            return { r: m[0], g: m[1], b: m[2] };
        })()""")
        assert neg_readout['g'] > neg_readout['r'] + 30, neg_readout
        await evaluate("document.getElementById('history-btn').click()")
        await wait("document.getElementById('history-dialog').open && document.querySelectorAll('#history-table tbody tr').length >= 2")
        await evaluate("document.getElementById('history-cols-toggle').click()")
        hist_colors = await evaluate(r"""(() => {
            const rgb = el => { const m = getComputedStyle(el).color.match(/\d+/g).map(Number); return { r: m[0], g: m[1], b: m[2] }; };
            const rows = [...document.querySelectorAll('#history-table tbody tr')];
            const posPnlCell = rows[0].cells[4]; // +18,420.50
            const negPnlCell = rows.find(r => r.textContent.includes('-¥6,400.00')).cells[4];
            const zeroMtdCell = rows.find(r => r.textContent.includes('-¥6,400.00')).cells[7]; // 0.00%
            const cfCell = rows[0].cells[6]; // cash_flow (must stay neutral!)
            return {
                pos: rgb(posPnlCell), neg: rgb(negPnlCell),
                zeroCls: zeroMtdCell.className, cfCls: cfCell.className,
            };
        })()""")
        assert hist_colors['pos']['r'] > hist_colors['pos']['g'] + 40, hist_colors
        assert hist_colors['neg']['g'] > hist_colors['neg']['r'] + 30, hist_colors
        assert 'is-pos' not in hist_colors['zeroCls'] and 'is-neg' not in hist_colors['zeroCls'], hist_colors
        assert 'is-pos' not in hist_colors['cfCls'] and 'is-neg' not in hist_colors['cfCls'], hist_colors
        await evaluate("document.getElementById('history-close').click()")
        await wait("!document.getElementById('history-dialog').open")

        # 2. Holdings table pure-icon edit/delete buttons (resting neutral gray, red on hover/focus-visible, [data-tip]) + Futu readonly has zero icons
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("!document.getElementById('holdings-view').hidden && document.querySelectorAll('#holdings-table tbody tr').length >= 2")
        hold_icons = await evaluate(r"""(() => {
            const rows = [...document.querySelectorAll('#holdings-table tbody tr')];
            const manRow = rows.find(r => r.textContent.includes('沪深300ETF'));
            const futuRow = rows.find(r => r.textContent.includes('苹果'));
            const editBtn = manRow.querySelector('button[data-action=edit]');
            const delBtn = manRow.querySelector('button[data-action=delete]');
            const es = getComputedStyle(editBtn), ds = getComputedStyle(delBtn);
            const dm = ds.color.match(/\d+/g).map(Number);
            const em = es.color.match(/\d+/g).map(Number);
            return {
                editText: editBtn.textContent.trim(),
                delText: delBtn.textContent.trim(),
                editSvg: !!editBtn.querySelector('svg[data-icon=edit]'),
                delSvg: !!delBtn.querySelector('svg[data-icon=trash]'),
                editAria: editBtn.getAttribute('aria-label'),
                delAria: delBtn.getAttribute('aria-label'),
                editTip: editBtn.dataset.tip || '',
                delTip: delBtn.dataset.tip || '',
                editTitle: editBtn.title,
                delTitle: delBtn.title,
                editBg: es.backgroundColor,
                delBg: ds.backgroundColor,
                editBorder: es.borderTopWidth,
                delRedAtRest: dm[0] > dm[1] + 40,
                sameNeutralColor: dm[0] === em[0] && dm[1] === em[1] && dm[2] === em[2],
                futuIcons: futuRow.querySelectorAll('.row-icon-btn').length,
            };
        })()""")
        assert hold_icons['editText'] == '' and hold_icons['delText'] == '', hold_icons
        assert hold_icons['editSvg'] and hold_icons['delSvg'], hold_icons
        assert hold_icons['editAria'] == '编辑 沪深300ETF' and hold_icons['delAria'] == '删除 沪深300ETF', hold_icons
        assert hold_icons['editTip'] == '编辑' and hold_icons['delTip'] == '删除', hold_icons
        assert hold_icons['editTitle'] == '' and hold_icons['delTitle'] == '', hold_icons
        assert hold_icons['editBg'] == 'rgba(0, 0, 0, 0)' and hold_icons['delBg'] == 'rgba(0, 0, 0, 0)' and hold_icons['editBorder'] == '0px', hold_icons
        assert not hold_icons['delRedAtRest'] and hold_icons['sameNeutralColor'] and hold_icons['futuIcons'] == 0, hold_icons
        # Hover delete icon -> turns danger red after 140ms color transition
        del_center = await evaluate("(() => { const r = document.querySelector('#holdings-table button[data-action=delete]').getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()")
        await send('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': del_center['x'], 'y': del_center['y']})
        await wait(r"(() => { const dm = getComputedStyle(document.querySelector('#holdings-table button[data-action=delete]')).color.match(/\d+/g).map(Number); return dm[0] > dm[1] + 40; })()")

        # Click edit icon -> opens holding drawer -> cancel closes without mutating
        await evaluate("document.querySelector('#holdings-table button[data-action=edit]').click()")
        await wait("document.getElementById('holding-drawer').open")
        await evaluate("document.querySelector('[data-close=holding-drawer]').click()")
        await wait("!document.getElementById('holding-drawer').open")
        # Click delete icon -> opens delete confirmation modal (NOT instant delete!) -> cancel closes
        await evaluate("document.querySelector('#holdings-table button[data-action=delete]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open")
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && document.getElementById('holdings-table').textContent.includes('沪深300ETF')")

        # Clear pointer hover from holdings delete icon before switching views (same viewport X/Y can overlap cash delete icon)
        await send('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': 10, 'y': 10})

        # 3. Cash-flow table pure-icon edit/delete buttons (neutral at rest, red on hover, [data-tip]) + neutral cash-flow cards
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("!document.getElementById('cash-view').hidden && document.querySelectorAll('#cash-table tbody tr').length === 1")
        await send('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': 10, 'y': 10})
        await wait("""(() => {
            const row = document.querySelector('#cash-table tbody tr');
            const editBtn = row && row.querySelector('button[data-action=edit]');
            const delBtn = row && row.querySelector('button[data-action=delete]');
            return Boolean(editBtn && delBtn && !editBtn.matches(':hover') && !delBtn.matches(':hover')
                && editBtn.getAnimations().length === 0 && delBtn.getAnimations().length === 0);
        })()""")
        cash_icons = await evaluate(r"""(() => {
            const row = document.querySelector('#cash-table tbody tr');
            const editBtn = row.querySelector('button[data-action=edit]');
            const delBtn = row.querySelector('button[data-action=delete]');
            const dm = getComputedStyle(delBtn).color.match(/\d+/g).map(Number);
            const em = getComputedStyle(editBtn).color.match(/\d+/g).map(Number);
            const sumHasPnlCls = [...document.querySelectorAll('#cash-summary *')].some(el => el.classList.contains('is-pos') || el.classList.contains('is-neg'));
            const cnyCellCls = row.cells[5].className;
            return {
                editText: editBtn.textContent.trim(),
                delText: delBtn.textContent.trim(),
                editSvg: !!editBtn.querySelector('svg[data-icon=edit]'),
                delSvg: !!delBtn.querySelector('svg[data-icon=trash]'),
                editAria: editBtn.getAttribute('aria-label'),
                delAria: delBtn.getAttribute('aria-label'),
                editTip: editBtn.dataset.tip || '',
                delTip: delBtn.dataset.tip || '',
                editTitle: editBtn.title,
                delTitle: delBtn.title,
                delRedAtRest: dm[0] > dm[1] + 40,
                sameNeutralColor: dm[0] === em[0] && dm[1] === em[1] && dm[2] === em[2],
                sumHasPnlCls,
                cnyCellCls,
            };
        })()""")
        assert cash_icons['editText'] == '' and cash_icons['delText'] == '', cash_icons
        assert cash_icons['editSvg'] and cash_icons['delSvg'] and not cash_icons['delRedAtRest'] and cash_icons['sameNeutralColor'], cash_icons
        assert cash_icons['editTip'] == '编辑' and cash_icons['delTip'] == '删除' and cash_icons['editTitle'] == '' and cash_icons['delTitle'] == '', cash_icons
        assert cash_icons['editAria'] == '编辑 2026-12-18 中金财富 入金 50,000.00 CNY', cash_icons
        assert cash_icons['delAria'] == '删除 2026-12-18 中金财富 入金 50,000.00 CNY', cash_icons
        assert not cash_icons['sumHasPnlCls'] and 'is-pos' not in cash_icons['cnyCellCls'] and 'is-neg' not in cash_icons['cnyCellCls'], cash_icons
        cash_del_center = await evaluate("(() => { const r = document.querySelector('#cash-table button[data-action=delete]').getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()")
        await send('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': cash_del_center['x'], 'y': cash_del_center['y']})
        await wait(r"(() => { const dm = getComputedStyle(document.querySelector('#cash-table button[data-action=delete]')).color.match(/\d+/g).map(Number); return dm[0] > dm[1] + 40; })()")

        # Click edit icon -> opens cash drawer -> cancel closes
        await evaluate("document.querySelector('#cash-table button[data-action=edit]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        # Click delete icon -> opens delete preview dialog (NOT instant delete!) -> cancel closes without deleting
        await evaluate(r"""(() => {
            window.__origFetchR4 = window.fetch;
            window.fetch = async (url, opts = {}) => {
                if (String(url).includes('/delete-preview')) {
                    return new Response(JSON.stringify({
                        success: true, requires_reversal_choice: false, target_rows: [], preview_hash: 'r4-preview'
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR4(url, opts);
            };
        })()""")
        await evaluate("document.querySelector('#cash-table button[data-action=delete]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled && document.getElementById('cash-delete-note').textContent.includes('本次不冲销现金余额')")
        assert await evaluate("document.getElementById('delete-preview-card').hidden && document.getElementById('delete-preview-card').textContent === '' && document.getElementById('delete-status-row').hidden") is True
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && document.querySelectorAll('#cash-table tbody tr').length === 1")
        await evaluate("window.fetch = window.__origFetchR4")

        # 4. Touch / Mobile regression (390x844, 320x740, 820x1180 + coarse): >=44px icon targets, gap, zero overflow
        for w, h, mob in [(390, 844, True), (320, 740, True), (820, 1180, False)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': w, 'height': h, 'deviceScaleFactor': 1, 'mobile': mob})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
            await evaluate("window.dispatchEvent(new Event('resize'))")
            touch = await evaluate("""(() => {
                const e = document.querySelector('#cash-table button[data-action=edit]').getBoundingClientRect();
                const d = document.querySelector('#cash-table button[data-action=delete]').getBoundingClientRect();
                return {
                    ew: e.width, eh: e.height, dw: d.width, dh: d.height,
                    gap: d.left - e.right,
                    overflow: Math.max(0, document.documentElement.scrollWidth - window.innerWidth),
                };
            })()""")
            assert touch['ew'] >= 44.0 and touch['eh'] >= 44.0 and touch['dw'] >= 44.0 and touch['dh'] >= 44.0, (w, touch)
            assert touch['gap'] >= 4.0 and touch['overflow'] == 0, (w, touch)

        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})

    harness.run_chrome_flow(tmp_path / 'chrome-r4', flow, expected_network_statuses=(401,))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_custom_nav_chrome_ranges_and_stale_results(tmp_path):
    async def flow(send, evaluate, wait):
        async def click(label):
            await evaluate(f"[...document.querySelectorAll('#chart-ranges button')].find(b=>b.textContent==={label!r}).click()")

        async def apply(start, end):
            await evaluate(f"document.getElementById('chart-start-date').value={start!r};document.getElementById('chart-end-date').value={end!r};document.getElementById('chart-custom-panel').requestSubmit()")

        async def applied(start, end):
            await wait(f"document.getElementById('chart-anchor').textContent.includes('自定义 {start} ~ {end}') && document.getElementById('chart-custom-panel').hidden")

        await send('Emulation.setTimezoneOverride', {'timezoneId': 'America/Los_Angeles'})
        for width in (1440, 390, 320):
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': 900, 'deviceScaleFactor': 1, 'mobile': width < 600})
            await wait("document.querySelectorAll('#nav-chart path').length > 0")
            before = await evaluate("[document.getElementById('chart-readout').textContent,document.getElementById('chart-anchor').textContent,document.querySelectorAll('#nav-chart .chart-hit').length]")
            await click('自定义')
            await apply('', '')
            await wait("document.getElementById('chart-custom-error').textContent.includes('开始日期')")
            await apply('2026-12-14', '')
            await wait("document.getElementById('chart-custom-error').textContent.includes('结束日期')")
            await apply('2026-12-18', '2026-12-14')
            await wait("document.getElementById('chart-custom-error').textContent.includes('不能晚于')")
            assert await evaluate("[document.getElementById('chart-readout').textContent,document.getElementById('chart-anchor').textContent,document.querySelectorAll('#nav-chart .chart-hit').length]") == before
            assert await evaluate("Math.max(0,document.documentElement.scrollWidth-innerWidth)") == 0
            await apply('2026-12-14', '2026-12-18')
            await applied('2026-12-14', '2026-12-18')
            assert await evaluate("document.querySelectorAll('#nav-chart .chart-hit').length") == 4
            assert await evaluate("document.querySelectorAll('#nav-chart .chart-gap').length") > 0
            assert await evaluate("document.getElementById('chart-readout').textContent.includes('2026-12-18')")
            await evaluate("document.querySelector('#chart-metrics button:last-child').click()")
            await applied('2026-12-14', '2026-12-18')
            await click('自定义')
            assert await evaluate("document.getElementById('chart-start-date').value") == '2026-12-14'
            await apply('2026-12-17', '2026-12-17')
            await applied('2026-12-17', '2026-12-17')
            assert await evaluate("document.getElementById('nav-chart').childElementCount") == 0
            assert await evaluate("document.getElementById('chart-note').textContent.includes('暂无净值记录')")
            assert await evaluate("getComputedStyle(document.querySelector('#chart-note > span')).textWrap") == 'balance'
            await click('自定义')
            await apply('2025-12-31', '2025-12-31')
            await applied('2025-12-31', '2025-12-31')
            assert await evaluate("document.getElementById('chart-note').textContent.includes('切换')")
            assert await evaluate("getComputedStyle(document.querySelector('#chart-note > span')).textWrap") == 'balance'
            await evaluate("document.querySelector('#chart-metrics button:first-child').click()")
            await wait("document.querySelectorAll('#nav-chart .chart-hit').length === 1")
            assert await evaluate("document.getElementById('chart-readout').textContent.includes('2025-12-31')")
            assert await evaluate("document.getElementById('chart-readout').textContent.includes('1.000000')")
            for label in ('近一月', '近三月', '今年以来', '近一年', '全部'):
                await click(label)
                await wait(f"[...document.querySelectorAll('#chart-ranges button')].find(b=>b.textContent==={label!r}).getAttribute('aria-pressed')==='true'")
                assert not await evaluate("document.getElementById('chart-anchor').textContent.includes('自定义')")
            assert await evaluate("Math.max(0,document.documentElement.scrollWidth-innerWidth)") == 0

        # Hold an old range response after its HTTP request completed, then supersede it.
        await evaluate("""window.originalFetch=window.fetch;window.fetch=async (...args)=>{const response=await originalFetch(...args);if(String(args[0]).includes('start_date=2026-12-14')){window.oldReady=true;await new Promise(r=>window.releaseOld=r);}return response;};""")
        await click('自定义')
        await apply('2026-12-14', '2026-12-18')
        await wait('window.oldReady === true')
        await click('自定义')  # panel is still open while request pending; close it
        await click('自定义')
        await apply('2026-12-18', '2026-12-18')
        await applied('2026-12-18', '2026-12-18')
        await evaluate('window.releaseOld();window.fetch=window.originalFetch')
        await wait("document.querySelectorAll('#nav-chart .chart-hit').length === 1")
        await applied('2026-12-18', '2026-12-18')

        # Failed loads also preserve the applied range and chart.
        await evaluate("window.fetch=async (...args)=>{if(String(args[0]).includes('range=1m')) throw new Error('isolated failure');return originalFetch(...args);}")
        await click('近一月')
        await wait("!document.getElementById('business-notice').hidden")
        await applied('2026-12-18', '2026-12-18')
        assert await evaluate("document.querySelectorAll('#nav-chart .chart-hit').length") == 1
        await evaluate('window.fetch=window.originalFetch')

        # A pending old account result must not cross into the next account.
        await evaluate("""window.fetch=async (...args)=>{const response=await originalFetch(...args);if(String(args[0]).includes('start_date=2026-12-14')){window.accountOldReady=true;await new Promise(r=>window.releaseAccountOld=r);}return response;};""")
        await click('自定义')
        await apply('2026-12-14', '2026-12-18')
        await wait('window.accountOldReady === true')
        await evaluate("document.getElementById('investment-account').value='acct_secondary';document.getElementById('investment-account').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('chart-readout').textContent.includes('2026-12-18') && document.querySelectorAll('#nav-chart .chart-hit').length===1")
        await evaluate('window.releaseAccountOld();window.fetch=window.originalFetch')
        await wait("document.querySelector('#chart-ranges button:nth-child(3)').getAttribute('aria-pressed')==='true'")
        assert await evaluate("document.getElementById('chart-start-date').value") == ''

        # Delay initialization overview; a custom range applied before it finishes survives.
        await send('Page.addScriptToEvaluateOnNewDocument', {'source': "const nativeFetch=window.fetch;window.fetch=async (...args)=>{const response=await nativeFetch(...args);if(String(args[0]).endsWith('/overview')){window.overviewHeld=true;await new Promise(r=>window.releaseOverview=r);}return response;};"})
        await send('Page.reload')
        await wait('window.overviewHeld === true')
        assert await evaluate("document.getElementById('chart-start-date').value") == ''
        assert await evaluate("document.querySelector('#chart-ranges button:nth-child(3)').getAttribute('aria-pressed')") == 'true'
        await click('自定义')
        await apply('2026-12-18', '2026-12-18')
        await applied('2026-12-18', '2026-12-18')
        await evaluate('window.releaseOverview()')
        await wait("document.getElementById('snapshot-select').options.length > 1")
        await applied('2026-12-18', '2026-12-18')
        assert await evaluate("document.querySelectorAll('#nav-chart .chart-hit').length") == 1
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTimezoneOverride', {'timezoneId': 'Asia/Shanghai'})

    run_chrome_flow(tmp_path, flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_custom_nav_draft_lifecycle_and_initial_failure(tmp_path):
    async def flow(send, evaluate, wait):
        custom = "[...document.querySelectorAll('#chart-ranges button')].find(b=>b.textContent==='自定义').click()"
        submit = "document.getElementById('chart-custom-panel').requestSubmit()"
        # Hold initialization history until the user is correcting an invalid draft.
        script = """const original=window.fetch;window.fetch=async(...args)=>{const r=await original(...args);if(String(args[0]).includes('/nav-history')){window.historyHeld=true;await new Promise(resolve=>window.releaseHistory=resolve);}return r;};"""
        injected = await send('Page.addScriptToEvaluateOnNewDocument', {'source': script})
        await send('Page.reload')
        await wait('window.historyHeld === true')
        await evaluate(custom)
        await evaluate(submit)
        await wait("!document.getElementById('chart-custom-error').hidden")
        await evaluate('window.releaseHistory()')
        await wait("document.querySelectorAll('#nav-chart .chart-hit').length > 0")
        assert await evaluate("!document.getElementById('chart-custom-panel').hidden && !document.getElementById('chart-custom-error').hidden")
        await send('Page.removeScriptToEvaluateOnNewDocument', {'identifier': injected['identifier']})

        # A pending shortcut also preserves a newer invalid draft.
        await evaluate("window.fetch=async(...args)=>{const r=await original(...args);if(String(args[0]).includes('range=all')){window.shortcutHeld=true;await new Promise(resolve=>window.releaseShortcut=resolve);}return r;};[...document.querySelectorAll('#chart-ranges button')].find(b=>b.textContent==='全部').click()")
        await wait('window.shortcutHeld === true')
        await evaluate(custom)
        await evaluate("document.getElementById('chart-start-date').value='2026-12-18';document.getElementById('chart-end-date').value='2026-12-14';"+submit)
        await wait("document.getElementById('chart-custom-error').textContent.includes('不能晚于')")
        await evaluate('window.releaseShortcut()')
        await wait("[...document.querySelectorAll('#chart-ranges button')].find(b=>b.textContent==='全部').getAttribute('aria-pressed')==='true'")
        assert await evaluate("!document.getElementById('chart-custom-panel').hidden && !document.getElementById('chart-custom-error').hidden")
        await evaluate("window.fetch=original;document.getElementById('chart-start-date').value='2026-12-14';document.getElementById('chart-end-date').value='2026-12-18';"+submit)
        await wait("document.getElementById('chart-custom-panel').hidden && document.getElementById('chart-anchor').textContent.includes('自定义')")
        await evaluate(custom)
        await evaluate("document.getElementById('chart-start-date').value='2026-12-18';document.getElementById('chart-end-date').value='2026-12-14';"+submit)
        await wait("!document.getElementById('chart-custom-error').hidden")
        await evaluate(custom+';'+custom)
        assert await evaluate("document.getElementById('chart-custom-error').hidden && document.getElementById('chart-start-date').value==='2026-12-14'")
        for start, end in [('10000-01-01', '2026-12-18'), ('2026-12-14', '20260-12-18')]:
            await evaluate(f"document.getElementById('chart-start-date').value={start!r};document.getElementById('chart-end-date').value={end!r};"+submit)
            await wait("document.getElementById('chart-custom-error').textContent.includes('有效日期')")
            assert await evaluate("document.getElementById('business-notice').hidden")
        await evaluate("document.getElementById('chart-start-date').value='2026-12-14';document.getElementById('chart-end-date').value='2026-12-18';document.getElementById('chart-start-date').dispatchEvent(new Event('input'))")
        assert await evaluate("document.getElementById('chart-custom-error').hidden")
        for width in (1440, 650):
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
            layout = await evaluate("""(() => {const p=document.getElementById('chart-custom-panel');const a=p.querySelector('input').getBoundingClientRect();const b=p.querySelector('button').getBoundingClientRect();return {sameRow:Math.abs(a.bottom-b.bottom)<1,padding:parseInt(getComputedStyle(p).paddingLeft),overflow:document.documentElement.scrollWidth-innerWidth};})()""")
            assert layout['overflow'] == 0
            if width == 1440:
                assert layout['sameRow']
            else:
                assert layout['padding'] == 12

        await evaluate(submit)
        await wait("document.getElementById('chart-custom-panel').hidden && document.getElementById('chart-anchor').textContent.includes('2026-12-14 ~ 2026-12-18')")
        assert await evaluate("document.getElementById('business-notice').hidden")
        assert await evaluate("location.search.includes('range=custom') && location.search.includes('start=2026-12-14') && location.search.includes('end=2026-12-18')")

        # Reset URL to default '/' before testing early custom failure recovery from default ytd.
        await evaluate("history.replaceState(null, '', '/#overview')")
        # Failed early user request must still obtain the default history.
        injected = await send('Page.addScriptToEvaluateOnNewDocument', {'source': """const original=window.fetch;window.fetch=async(...args)=>{if(String(args[0]).includes('range=custom'))throw new Error('isolated early failure');const r=await original(...args);if(String(args[0]).endsWith('/overview')){window.overviewHeld=true;await new Promise(resolve=>window.releaseOverview=resolve);}return r;};"""})
        await send('Page.reload')
        await wait('window.overviewHeld === true')
        # Draft validation may happen before the initial history request even starts.
        await evaluate(custom)
        await evaluate(submit)
        await wait("!document.getElementById('chart-custom-error').hidden")
        await evaluate('window.releaseOverview()')
        await wait("document.querySelectorAll('#nav-chart .chart-hit').length > 0")
        assert await evaluate("!document.getElementById('chart-custom-panel').hidden && !document.getElementById('chart-custom-error').hidden")
        await evaluate('window.overviewHeld=false')
        await send('Page.reload')
        await wait('window.overviewHeld === true')
        await evaluate(custom)
        await evaluate("document.getElementById('chart-start-date').value='2026-12-14';document.getElementById('chart-end-date').value='2026-12-18';"+submit)
        await wait("!document.getElementById('business-notice').hidden")
        await evaluate('window.releaseOverview()')
        await wait("document.querySelectorAll('#nav-chart .chart-hit').length > 0")
        assert await evaluate("document.querySelector('#chart-ranges button:nth-child(3)').getAttribute('aria-pressed')") == 'true'
        await send('Page.removeScriptToEvaluateOnNewDocument', {'identifier': injected['identifier']})
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})

    run_chrome_flow(tmp_path, flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_cny_cash_mmf_live_balance_display_chrome(tmp_path, monkeypatch):
    """#167: Live CNY cash/MMF balance displays market value directly while preserving T+1 weight and other asset semantics."""
    import tests.test_web_login_ui as harness
    orig_make_app = harness._make_app

    def make_167_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("UPDATE nav_history SET total_value='1000000.00' WHERE account='acct_primary' AND date='2026-12-18'")
            db.execute("DELETE FROM holdings WHERE account IN ('acct_primary', 'acct_secondary')")
            db.execute("DELETE FROM holdings_snapshot WHERE account IN ('acct_primary', 'acct_secondary')")
            db.execute("ALTER TABLE holdings_snapshot RENAME TO hs_167_orig")
            db.execute("CREATE TABLE holdings_snapshot AS SELECT * FROM hs_167_orig")

            # acct_primary: only CNY cash/MMF changed or added, plus unchanged Futu CNY-CASH, zeroed CNY-CASH, historical 2026-12-16
            primary_live = [
                ('p167-1', '中金财富', 'CNY-CASH', '人民币现金', 'cash', '150000', 'CNY', '现金', 'manual', None),
                ('p167-2', '中金财富', 'CNY-MMF', '人民币货基', 'mmf', '50000', 'CNY', '现金', 'manual', None),
                ('p167-3', '富途', 'CNY-CASH', '富途现金', 'cash', '200000', 'CNY', '现金', 'futu_sync', None),
                ('p167-4', '招商证券', 'CNY-CASH', '清零现金', 'cash', '0', 'CNY', '现金', 'manual', None),
            ]
            for rid, broker, aid, name, kind, qty, ccy, region, src, mult in primary_live:
                db.execute(
                    "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,asset_class,data_source,contract_multiplier,row_version,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                    (rid, 'acct_primary', broker, aid, name, kind, qty, ccy, region, src, mult, '2026-12-18T02:00:00Z', '2026-12-18T02:00:00Z'),
                )
            primary_snaps = [
                ('2026-12-18', '中金财富', 'CNY-CASH', '人民币现金', '100000', 'CNY', '1.00', '100000.00'),
                ('2026-12-18', '富途', 'CNY-CASH', '富途现金', '200000', 'CNY', '1.00', '200000.00'),
                ('2026-12-16', '中金财富', 'CNY-CASH', '人民币现金', '80000', 'CNY', '1.00', '80000.00'),
            ]
            for idx, (day, broker, aid, name, qty, ccy, px, mv) in enumerate(primary_snaps):
                db.execute(
                    "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f'p167-s-{idx}', day, 'acct_primary', aid, name, broker, qty, ccy, px, px, mv, f'p167-s-{idx}', day + 'T00:15:00Z'),
                )

            # acct_secondary: mixed changed CNY cash/MMF + changed foreign cash + stock/fund/option/pending
            secondary_live = [
                ('s167-1', '中金财富', 'CNY-CASH', '人民币现金', 'cash', '2000', 'CNY', '现金', 'manual', None),
                ('s167-2', 'IBKR', 'USD-CASH', '美元现金', 'cash', '800', 'USD', '现金', 'manual', None),
                ('s167-3', '中金财富', '600519.SH', '测试股票', 'a_stock', '20', 'CNY', '中国资产', 'manual', None),
                ('s167-4', '中金财富', '510300.SH', '测试基金', 'exchange_fund', '200', 'CNY', '中国资产', 'manual', None),
                ('s167-5', 'IBKR', 'OPT-2026', '测试期权', 'option', '2', 'USD', '美国资产', 'manual', 100),
                ('s167-6', '富途', 'CNY-FUTU-PENDING', '富途在途资产', 'other', '500', 'CNY', '现金', 'futu_sync', None),
            ]
            for rid, broker, aid, name, kind, qty, ccy, region, src, mult in secondary_live:
                db.execute(
                    "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,asset_class,data_source,contract_multiplier,row_version,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,1,?,?)",
                    (rid, 'acct_secondary', broker, aid, name, kind, qty, ccy, region, src, mult, '2026-12-18T02:00:00Z', '2026-12-18T02:00:00Z'),
                )
            secondary_snaps = [
                ('2026-12-18', '中金财富', 'CNY-CASH', '人民币现金', '1000', 'CNY', '1.00', '1000.00', None),
                ('2026-12-18', 'IBKR', 'USD-CASH', '美元现金', '500', 'USD', '1.00', '3600.00', None),
                ('2026-12-18', '中金财富', '600519.SH', '测试股票', '10', 'CNY', '100.00', '1000.00', None),
                ('2026-12-18', '中金财富', '510300.SH', '测试基金', '100', 'CNY', '4.00', '400.00', None),
                ('2026-12-18', 'IBKR', 'OPT-2026', '测试期权', '1', 'USD', '5.00', '3600.00', 100),
                ('2026-12-18', '富途', 'CNY-FUTU-PENDING', '富途在途资产', '200', 'CNY', '1.00', '200.00', None),
            ]
            for idx, (day, broker, aid, name, qty, ccy, px, mv, mult) in enumerate(secondary_snaps):
                db.execute(
                    "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,contract_multiplier,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f's167-s-{idx}', day, 'acct_secondary', aid, name, broker, qty, ccy, px, px, mv, mult, f's167-s-{idx}', day + 'T00:15:00Z'),
                )
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_167_app)

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("document.querySelectorAll('#holdings-table tbody tr.group-broker').length === 2")

        # 1. acct_primary: changed CNY-CASH & added CNY-MMF display live balance, 1.00 CNY price, no 待估值, weight — with T+1 tooltip
        p_rows = await evaluate("""(() => {
            const read = name => {
                const tr = [...document.querySelectorAll('#holdings-table tbody tr')].find(r => !r.classList.contains('group-total') && r.textContent.includes(name));
                const price = tr.querySelector('[data-col=price]');
                const mv = tr.querySelector('[data-col=market_value]');
                const wt = tr.querySelector('[data-col=weight]');
                return {
                    stale: tr.textContent.includes('待估值'),
                    price: price.textContent,
                    priceTitle: price.title,
                    mv: mv.textContent,
                    wt: wt.textContent,
                    wtTitle: wt.title,
                };
            };
            const groups = [...document.querySelectorAll('#holdings-table tbody tr.group-broker')].map(r => r.textContent);
            return {
                cashChanged: read('人民币现金'),
                mmfAdded: read('人民币货基'),
                futuUnchanged: read('富途现金'),
                groups,
                noticeHidden: document.getElementById('holdings-update').hidden,
                noticeText: document.getElementById('holdings-update').textContent,
            };
        })()""")
        assert p_rows['cashChanged']['stale'] is False and p_rows['cashChanged']['mv'] == '150,000.00', p_rows
        assert p_rows['cashChanged']['price'] == '1.00\u00a0CNY' and p_rows['cashChanged']['priceTitle'] == '', p_rows
        assert p_rows['cashChanged']['wt'] == '—' and 'T+1' not in p_rows['cashChanged']['wtTitle'] and '定稿总资产' in p_rows['cashChanged']['wtTitle'] and '下次定稿后更新' in p_rows['cashChanged']['wtTitle'], p_rows
        assert p_rows['mmfAdded']['stale'] is False and p_rows['mmfAdded']['mv'] == '50,000.00', p_rows
        assert p_rows['mmfAdded']['price'] == '1.00\u00a0CNY' and p_rows['mmfAdded']['wt'] == '—' and 'T+1' not in p_rows['mmfAdded']['wtTitle'] and '定稿总资产' in p_rows['mmfAdded']['wtTitle'], p_rows
        assert p_rows['futuUnchanged']['stale'] is False and p_rows['futuUnchanged']['mv'] == '200,000.00' and p_rows['futuUnchanged']['wt'] == '20.00%' and p_rows['futuUnchanged']['wtTitle'] == '', p_rows
        assert any('中金财富' in g and '¥200,000.00' in g and '%' not in g for g in p_rows['groups']), p_rows
        assert any('富途' in g and '¥200,000.00' in g and '20.00%' in g for g in p_rows['groups']), p_rows
        assert not p_rows['noticeHidden'] and '待估值' not in p_rows['noticeText'] and '实时余额' in p_rows['noticeText'], p_rows

        # Detail drawer matches live CNY balance
        await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].find(r => r.textContent.includes('人民币货基')).querySelector('.row-title-btn').click()")
        await wait("document.getElementById('asset-detail-dialog').open")
        detail = await evaluate("document.getElementById('asset-detail-body').textContent")
        assert '¥50,000.00' in detail and '1.00\u00a0CNY' in detail, detail
        await evaluate("document.querySelector('[data-close=asset-detail-dialog]').click()")

        # 2. Merged view CASH+MMF sums valid members (150k + 50k + 200k = 400k), no 待估值, weight — (never partial 20.00%)
        await evaluate("document.querySelector('#holdings-view-switch [data-holdings-view=merged]').click()")
        await wait("document.querySelector('#holdings-table tbody').textContent.includes('CASH+MMF')")
        merged = await evaluate("""(() => {
            const tr = [...document.querySelectorAll('#holdings-table tbody tr')].find(r => !r.classList.contains('group-total') && r.textContent.includes('CASH+MMF'));
            return {
                stale: tr.textContent.includes('待估值'),
                price: tr.querySelector('[data-col=price]').textContent,
                mv: tr.querySelector('[data-col=market_value]').textContent,
                wt: tr.querySelector('[data-col=weight]').textContent,
                wtTitle: tr.querySelector('[data-col=weight]').title,
            };
        })()""")
        assert merged['stale'] is False and merged['price'] == '—' and merged['mv'] == '400,000.00' and merged['wt'] == '—' and 'T+1' not in merged['wtTitle'] and '定稿总资产' in merged['wtTitle'], merged

        # 3. Zeroed CNY-CASH keeps zero semantics; historical as_of keeps frozen snapshot semantics
        await evaluate("document.querySelector('#holdings-view-switch [data-holdings-view=broker]').click()")
        await evaluate("const cb=document.getElementById('holding-include-zero');cb.checked=true;cb.dispatchEvent(new Event('change'));")
        await wait("document.getElementById('holdings-table').textContent.includes('清零现金')")
        zero_row = await evaluate("""(() => {
            const tr = [...document.querySelectorAll('#holdings-table tbody tr')].find(r => r.textContent.includes('清零现金'));
            return { zero: tr.textContent.includes('已清零'), stale: tr.textContent.includes('待估值'), mv: tr.querySelector('[data-col=market_value]').textContent, wt: tr.querySelector('[data-col=weight]').textContent, price: tr.querySelector('[data-col=price]').textContent };
        })()""")
        assert zero_row == {'zero': True, 'stale': False, 'mv': '0.00', 'wt': '0.00%', 'price': '—'}, zero_row

        await evaluate("const s=document.getElementById('snapshot-select');s.value='2026-12-16';s.dispatchEvent(new Event('change'));")
        await wait("!document.getElementById('historical-notice').hidden && document.getElementById('holdings-table').textContent.includes('80,000.00')")
        assert await evaluate("document.getElementById('holdings-update').hidden")

        # 4. acct_secondary: changed USD-CASH / stock / fund / option / CNY-FUTU-PENDING stay 待估值 and hide stale MV; CASH+MMF stays 待估值
        await evaluate("const a=document.getElementById('investment-account');a.value='acct_secondary';a.dispatchEvent(new Event('change'));")
        await wait("document.getElementById('holdings-table').textContent.includes('美元现金') && document.getElementById('holdings-table').textContent.includes('测试期权')")
        sec = await evaluate("""(() => {
            const read = name => {
                const tr = [...document.querySelectorAll('#holdings-table tbody tr')].find(r => !r.classList.contains('group-total') && r.textContent.includes(name));
                return { stale: tr.textContent.includes('待估值'), mv: tr.querySelector('[data-col=market_value]').textContent, price: tr.querySelector('[data-col=price]').textContent };
            };
            return {
                cnyCash: read('人民币现金'),
                usdCash: read('美元现金'),
                stock: read('测试股票'),
                fund: read('测试基金'),
                opt: read('测试期权'),
                pending: read('富途在途资产'),
                notice: document.getElementById('holdings-update').textContent,
            };
        })()""")
        assert sec['cnyCash'] == {'stale': False, 'mv': '2,000.00', 'price': '1.00\u00a0CNY'}, sec
        for key in ('usdCash', 'stock', 'fund', 'opt', 'pending'):
            assert sec[key] == {'stale': True, 'mv': '—', 'price': '—'}, (key, sec)
        assert '待估值' in sec['notice'], sec

        await evaluate("document.querySelector('#holdings-view-switch [data-holdings-view=merged]').click()")
        await wait("document.querySelector('#holdings-table tbody').textContent.includes('CASH+MMF')")
        sec_merged = await evaluate("""(() => {
            const tr = [...document.querySelectorAll('#holdings-table tbody tr')].find(r => !r.classList.contains('group-total') && r.textContent.includes('CASH+MMF'));
            return { stale: tr.textContent.includes('待估值'), mv: tr.querySelector('[data-col=market_value]').textContent, wt: tr.querySelector('[data-col=weight]').textContent };
        })()""")
        assert sec_merged == {'stale': True, 'mv': '—', 'wt': '—'}, sec_merged

    harness.run_chrome_flow(tmp_path / 'chrome-167', flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_shared_delete_dialog_close_race_and_isolation_chrome(tmp_path, monkeypatch):
    """#166: Late/normal close on shared delete dialog, cross-record preview isolation, and cancel performs zero DELETE."""
    import tests.test_web_login_ui as harness
    orig_make_app = harness._make_app

    def make_166_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("DELETE FROM holdings WHERE account='acct_primary'")
            db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
            db.execute(
                "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,asset_class,data_source,row_version,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?)",
                ('h166-1', 'acct_primary', '中金财富', '510300.SH', '沪深300ETF', 'exchange_fund', '100', 'CNY', '中国资产', 'manual', '2026-12-18T00:00:00Z', '2026-12-18T00:00:00Z'),
            )
            db.execute("DELETE FROM cash_flow WHERE account='acct_primary'")
            db.executemany(
                "INSERT INTO cash_flow(record_id,flow_date,account,broker,amount,currency,flow_type,exchange_rate,cny_amount,source,remark,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,'1.0000',?,'manual',?,?,?)",
                [
                    ('cf166-1', '2026-12-18', 'acct_primary', '中金财富', '50000', 'CNY', 'DEPOSIT', '50000.00', '流水A', '2026-12-18T01:00:00Z', '2026-12-18T01:00:00Z'),
                    ('cf166-2', '2026-12-17', 'acct_primary', '中金财富', '80000', 'CNY', 'DEPOSIT', '80000.00', '流水B', '2026-12-17T01:00:00Z', '2026-12-17T01:00:00Z'),
                ],
            )
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_166_app)

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("document.querySelector('#holdings-table button[data-action=delete]') !== null")

        # Install controlled /delete-preview responder, close-event counter, and DELETE request recorder
        await evaluate(r"""(() => {
            window.__origFetch166 = window.fetch;
            window.__deleteCalls = [];
            window.__closeEvents = 0;
            window.__pendingPreviews = {};
            document.getElementById('delete-confirm-dialog').addEventListener('close', () => { window.__closeEvents += 1; });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                if (opts && opts.method === 'DELETE') window.__deleteCalls.push(s);
                if (s.includes('/delete-preview')) {
                    const key = s.includes('cf166-1') ? 'cf166-1' : s.includes('cf166-2') ? 'cf166-2' : 'other';
                    if (window.__holdPreview && window.__holdPreview[key]) {
                        const payload = await new Promise(resolve => { window.__pendingPreviews[key] = resolve; });
                        return new Response(JSON.stringify(payload), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    const rev = key === 'cf166-2';
                    return new Response(JSON.stringify({
                        success: true, requires_reversal_choice: rev, target_rows: [], preview_hash: 'prev-' + key,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetch166(url, opts);
            };
        })()""")

        # 1. Late-arriving old close: cancel holding delete and immediately reopen cash delete in same turn
        await evaluate("window.__holdPreview = { 'cf166-1': true }; document.querySelector('#holdings-table button[data-action=delete]').click();")
        await wait("document.getElementById('delete-confirm-dialog').open")
        await evaluate("""(() => {
            window.__closeBefore = window.__closeEvents;
            document.querySelector('[data-close=delete-confirm-dialog]').click();
            document.querySelector('#workspace-nav [data-view=cash]').click();
            const rowA = [...document.querySelectorAll('#cash-table tbody tr')].find(r => r.textContent.includes('流水A'));
            rowA.querySelector('button[data-action=delete]').click();
        })()""")
        # Wait until the queued native close event from holding cancel has actually arrived while cash delete is open
        await wait("window.__closeEvents > window.__closeBefore && typeof window.__pendingPreviews['cf166-1'] === 'function'")
        assert await evaluate("document.getElementById('delete-confirm-dialog').open && document.getElementById('delete-confirm-dialog').contains(document.activeElement)")
        await evaluate("window.__pendingPreviews['cf166-1']({ success: true, requires_reversal_choice: false, target_rows: [], preview_hash: 'p-late' }); delete window.__pendingPreviews['cf166-1'];")
        await wait("document.getElementById('cash-delete-note').textContent.includes('本次不冲销现金余额') && document.getElementById('delete-preview-card').hidden && !document.getElementById('cash-delete-submit').disabled")

        # 2. Normal close order: cancel and wait for close event to settle, then reopen cash delete normally
        await evaluate("window.__holdPreview = {}; window.__closeBefore = window.__closeEvents; document.querySelector('[data-close=delete-confirm-dialog]').click();")
        await wait("!document.getElementById('delete-confirm-dialog').open && window.__closeEvents > window.__closeBefore")
        await evaluate("[...document.querySelectorAll('#cash-table tbody tr')].find(r => r.textContent.includes('流水A')).querySelector('button[data-action=delete]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && document.getElementById('cash-delete-note').textContent.includes('本次不冲销现金余额') && document.getElementById('delete-preview-card').hidden && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("window.__closeBefore = window.__closeEvents; document.querySelector('[data-close=delete-confirm-dialog]').click();")
        await wait("!document.getElementById('delete-confirm-dialog').open && window.__closeEvents > window.__closeBefore")

        # 3. Switching records: stale slow preview for cf166-1 must NOT overwrite cf166-2 or a reopened holding delete
        await evaluate("window.__holdPreview = { 'cf166-1': true }; [...document.querySelectorAll('#cash-table tbody tr')].find(r => r.textContent.includes('流水A')).querySelector('button[data-action=delete]').click();")
        await wait("document.getElementById('delete-confirm-dialog').open && typeof window.__pendingPreviews['cf166-1'] === 'function'")
        await evaluate("""(() => {
            document.querySelector('[data-close=delete-confirm-dialog]').click();
            const rowB = [...document.querySelectorAll('#cash-table tbody tr')].find(r => r.textContent.includes('流水B'));
            rowB.querySelector('button[data-action=delete]').click();
        })()""")
        await wait("document.getElementById('delete-confirm-dialog').open && document.getElementById('delete-preview-card').textContent.includes('已调整过手工现金余额')")
        await evaluate("window.__pendingPreviews['cf166-1']({ success: true, requires_reversal_choice: false, target_rows: [], preview_hash: 'stale-a' }); delete window.__pendingPreviews['cf166-1'];")
        await evaluate("new Promise(r => setTimeout(r, 40))")
        state_b = await evaluate("""({
            summary: document.getElementById('cash-delete-summary').textContent,
            preview: document.getElementById('delete-preview-card').textContent,
            revHidden: document.getElementById('delete-reversal-wrap').hidden,
            submitDisabled: document.getElementById('cash-delete-submit').disabled,
        })""")
        assert '80,000.00' in state_b['summary'] and '已调整过手工现金余额' in state_b['preview'] and not state_b['revHidden'] and state_b['submitDisabled'], state_b

        # Switch from in-flight cash preview to holding delete and resolve stale cash preview -> holding modal stays clean
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click();")
        await wait("!document.getElementById('delete-confirm-dialog').open")
        await evaluate("window.__holdPreview = { 'cf166-1': true }; [...document.querySelectorAll('#cash-table tbody tr')].find(r => r.textContent.includes('流水A')).querySelector('button[data-action=delete]').click();")
        await wait("typeof window.__pendingPreviews['cf166-1'] === 'function'")
        await evaluate("""(() => {
            document.querySelector('[data-close=delete-confirm-dialog]').click();
            document.querySelector('#workspace-nav [data-view=holdings]').click();
            document.querySelector('#holdings-table button[data-action=delete]').click();
        })()""")
        await wait("document.getElementById('delete-confirm-dialog').open && document.getElementById('delete-confirm-title').textContent === '删除手工持仓'")
        await evaluate("window.__pendingPreviews['cf166-1']({ success: true, requires_reversal_choice: false, target_rows: [], preview_hash: 'stale-to-holding' }); delete window.__pendingPreviews['cf166-1'];")
        await evaluate("new Promise(r => setTimeout(r, 40))")
        assert await evaluate("document.getElementById('delete-confirm-title').textContent === '删除手工持仓' && document.getElementById('delete-preview-card').hidden && !document.getElementById('cash-delete-submit').disabled")

        # 4. Cancel performs zero DELETE requests and preserves all rows
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click();")
        await wait("!document.getElementById('delete-confirm-dialog').open")
        assert await evaluate("window.__deleteCalls.length") == 0
        assert await evaluate("document.getElementById('holdings-table').textContent.includes('沪深300ETF')")
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length === 2")
        await evaluate("window.fetch = window.__origFetch166")

    harness.run_chrome_flow(tmp_path / 'chrome-166', flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v12_pc_visual_motion_isolation_and_keyboard_paths_chrome(tmp_path, monkeypatch):
    """#155: PC V12 visual tokens, C2 icons, 8+3+4 motions, <=899px isolation, cross-breakpoint Esc focus return, and separate keyboard paths."""
    import asyncio
    import tests.test_web_login_ui as harness
    from src.app.cash_flow_effect_store import CashFlowEffectStore

    orig_make_app = harness._make_app

    def make_v12_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("UPDATE accounts SET display_name='主账户', start_year=2024 WHERE account_id='acct_primary'")
            db.execute(
                "UPDATE nav_history SET pnl='18420.50', mtd_nav_change='-0.0215', mtd_pnl='-15200.00', "
                "ytd_nav_change='0.1138', ytd_pnl='196856.22' WHERE account='acct_primary' AND date='2026-12-18'"
            )
            db.execute("DELETE FROM holdings WHERE account='acct_primary'")
            db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
            db.execute("ALTER TABLE holdings_snapshot RENAME TO hs_v12_orig")
            db.execute("CREATE TABLE holdings_snapshot AS SELECT * FROM hs_v12_orig")
            for rid, broker, aid, name, kind, src in [
                ('v12-1', '中金财富', '510300.SH', '沪深300ETF', 'exchange_fund', 'manual'),
                ('v12-2', '富途', 'AAPL', '苹果', 'us_stock', 'futu_sync'),
                ('v12-3', '富途', 'CNY-FUTU-PENDING', '富途在途资产', 'other', 'futu_sync'),
            ]:
                db.execute(
                    "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,asset_class,data_source,row_version,created_at_utc,updated_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,1,?,?)",
                    (rid, 'acct_primary', broker, aid, name, kind, '10', 'CNY', '中国资产', src, '2026-12-18T00:00:00Z', '2026-12-18T00:00:00Z'),
                )
                for day in ('2026-12-16', '2026-12-18'):
                    db.execute(
                        "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (f's-{rid}-{day}', day, 'acct_primary', aid, name, broker, '10', 'CNY', '100', '100', '1000', f's-{rid}-{day}', day + 'T00:15:00Z'),
                    )

        # Seed warning quality artifact so quality banner (overview/holdings) and header chip (cash) are active
        q_file = settings.data_dir / 'quality' / 'status.v1.json'
        q_data = json.loads(q_file.read_text(encoding='utf-8'))
        for ds in q_data['datasets']:
            if ds['scope'].get('account') == 'acct_primary':
                ds['status'] = 'untrusted'
        q_file.write_text(json.dumps(q_data), encoding='utf-8')

        # Seed confirmable deleted effect + ordinary confirmable effect
        CashFlowEffectStore.initialize(cutover_date='2026-01-01', db_path=settings.effects_db_path, data_dir=settings.data_dir)
        with sqlite3.connect(settings.effects_db_path) as edb:
            now = '2026-12-18T00:20:00Z'
            for eid, rid, ver, state_val, deleted_flag, amt in [
                ('eff-v12-ord', 'cf-ord-1', 1, 'pending', False, '1000.00'),
                ('eff-v12-del-prev', 'cf-del-1', 1, 'superseded_by_delete', False, '5000.00'),
                ('eff-v12-del', 'cf-del-1', 2, 'pending', True, '0.00'),
            ]:
                src_json = json.dumps({
                    'record_id': rid, 'account': 'acct_primary', 'flow_date': '2026-12-15',
                    'broker': '中金财富', 'currency': 'CNY', 'flow_type': 'DEPOSIT',
                    'signed_amount': amt, 'amount': amt, 'deleted': deleted_flag, 'remark': eid,
                })
                edb.execute(
                    "INSERT INTO cash_flow_effects(effect_id,effect_kind,hash_contract_version,record_id,version,source_hash,source_json,state,mode,account,broker,currency,signed_amount,flow_date,target_source,confirmation_json,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (eid, 'cash_flow', 'v2', rid, ver, 'h-' + eid, src_json, state_val, 'pending_choice',
                     'acct_primary', '中金财富', 'CNY', amt, '2026-12-15',
                     'manual_cash' if state_val == 'superseded_by_delete' else None,
                     json.dumps({'external_action': 'apply_delta'}) if state_val == 'superseded_by_delete' else None,
                     now, now),
                )
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_v12_app)

    async def flow(send, evaluate, wait):
        async def press_key(key: str, code: str, vk: int, modifiers: int = 0):
            await send('Input.dispatchKeyEvent', {'type': 'keyDown', 'key': key, 'code': code, 'windowsVirtualKeyCode': vk, 'modifiers': modifiers})
            await send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': key, 'code': code, 'windowsVirtualKeyCode': vk, 'modifiers': modifiers})

        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 960, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
        await wait("document.querySelectorAll('#kpi-grid .kpi').length === 8 && document.querySelectorAll('#nav-chart .chart-line').length > 0")

        # 0. Real first Tab after workspace load under prefers-reduced-motion: reduce hits .skip-link at 0.01ms,
        #    next Tab leaves cleanly, non-PC (<900px) stays 0.15s, and restoring no-preference restores 0.15s.
        await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-reduced-motion', 'value': 'reduce'}]})
        await press_key('Tab', 'Tab', 9)
        await evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        skip_focus_rm = await evaluate("""(() => {
            const el = document.activeElement;
            const cs = el ? getComputedStyle(el) : null;
            const r = el ? el.getBoundingClientRect() : null;
            return {
                isSkip: Boolean(el && el.classList.contains('skip-link')),
                dur: cs ? cs.transitionDuration : '',
                dly: cs ? cs.transitionDelay : '',
                transform: cs ? cs.transform : '',
                topVisible: r ? r.top >= 0 : false,
            };
        })()""")
        assert skip_focus_rm == {
            'isSkip': True,
            'dur': '1e-05s',
            'dly': '0s',
            'transform': 'matrix(1, 0, 0, 1, 0, 0)',
            'topVisible': True,
        }, skip_focus_rm
        await press_key('Tab', 'Tab', 9)
        await evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        skip_left = await evaluate("""(() => {
            const skip = document.querySelector('.skip-link');
            return {
                leftSkip: document.activeElement !== skip,
                offscreen: skip.getBoundingClientRect().bottom <= 0,
            };
        })()""")
        assert skip_left == {'leftSkip': True, 'offscreen': True}, skip_left
        await send('Emulation.setDeviceMetricsOverride', {'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await asyncio.sleep(0.1)
        assert await evaluate("getComputedStyle(document.querySelector('.skip-link')).transitionDuration") == '0.15s'
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 960, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await asyncio.sleep(0.1)
        assert await evaluate("getComputedStyle(document.querySelector('.skip-link')).transitionDuration") == '1e-05s'
        await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-reduced-motion', 'value': 'no-preference'}]})
        assert await evaluate("getComputedStyle(document.querySelector('.skip-link')).transitionDuration") == '0.15s'
        await send('Emulation.setEmulatedMedia', {'features': []})

        # 1. Exact V12 PC Light & Dark & System-Dark theme tokens + specular rim
        light_tokens = await evaluate("""(() => {
            const card = document.querySelector('.kpi-grid');
            const sb = document.querySelector('.sidebar');
            const ro = document.getElementById('chart-readout');
            const pos = document.querySelector('#kpi-grid .kpi .kpi-value.is-pos');
            const neg = document.querySelector('#kpi-grid .kpi .kpi-value.is-neg');
            return {
                meta: document.getElementById('meta-theme-color').content,
                canvas: getComputedStyle(document.body).backgroundColor,
                sidebar: getComputedStyle(sb).backgroundColor,
                card: getComputedStyle(card).backgroundColor,
                readout: getComputedStyle(ro).backgroundColor,
                up: getComputedStyle(pos).color,
                down: getComputedStyle(neg).color,
            };
        })()""")
        assert light_tokens == {
            'meta': '#F2F5FA',
            'canvas': 'rgb(242, 245, 250)',
            'sidebar': 'rgb(250, 251, 254)',
            'card': 'rgb(255, 255, 255)',
            'readout': 'rgb(244, 247, 252)',
            'up': 'rgb(192, 40, 44)',
            'down': 'rgb(13, 114, 104)',
        }, light_tokens

        for dark_mode in ('explicit', 'system'):
            if dark_mode == 'explicit':
                await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'light'}]})
                await evaluate("document.documentElement.dataset.theme='dark'")
            else:
                await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'dark'}]})
                await evaluate("delete document.documentElement.dataset.theme")
            dark_tokens = await evaluate("""(() => {
                const card = document.querySelector('.kpi-grid');
                const sb = document.querySelector('.sidebar');
                const ro = document.getElementById('chart-readout');
                const pos = document.querySelector('#kpi-grid .kpi .kpi-value.is-pos');
                const neg = document.querySelector('#kpi-grid .kpi .kpi-value.is-neg');
                return {
                    meta: document.getElementById('meta-theme-color').content,
                    canvas: getComputedStyle(document.body).backgroundColor,
                    sidebar: getComputedStyle(sb).backgroundColor,
                    card: getComputedStyle(card).backgroundColor,
                    cardShadow: getComputedStyle(card).boxShadow,
                    readout: getComputedStyle(ro).backgroundColor,
                    up: getComputedStyle(pos).color,
                    down: getComputedStyle(neg).color,
                };
            })()""")
            assert dark_tokens['meta'] == '#090E17', (dark_mode, dark_tokens)
            assert dark_tokens['canvas'] == 'rgb(9, 14, 23)', (dark_mode, dark_tokens)
            assert dark_tokens['sidebar'] == 'rgb(13, 20, 34)', (dark_mode, dark_tokens)
            assert dark_tokens['card'] == 'rgb(19, 28, 45)', (dark_mode, dark_tokens)
            assert 'inset' in dark_tokens['cardShadow'], (dark_mode, dark_tokens)
            assert dark_tokens['readout'] == 'rgb(26, 38, 59)', (dark_mode, dark_tokens)
            assert dark_tokens['up'] == 'rgb(248, 113, 113)', (dark_mode, dark_tokens)
            assert dark_tokens['down'] == 'rgb(59, 212, 160)', (dark_mode, dark_tokens)

        await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'light'}]})
        await evaluate("document.documentElement.dataset.theme='light'")

        # 2. C2 icon integrity in PC DOM: zero menu/back/more, unique <mask> IDs, exact sizes
        icon_check = await evaluate("""(() => {
            const svgs = [...document.querySelectorAll('body[data-page="workspace"] svg[data-icon]')];
            const reserved = svgs.filter(s => ['menu', 'back', 'more'].includes(s.dataset.icon)).length;
            const masks = [...document.querySelectorAll('body[data-page="workspace"] svg mask[id]')].map(m => m.id);
            const dupMasks = masks.filter((id, i) => masks.indexOf(id) !== i);
            const setW = document.querySelector('#account-menu-btn svg[data-icon="settings"]').getBoundingClientRect().width;
            const chevRW = document.querySelector('#history-btn svg[data-icon="chevron-right"]').getBoundingClientRect().width;
            const chevDW = document.querySelector('#account-select-wrap svg[data-icon="chevron-down"]').getBoundingClientRect().width;
            const arrW = document.querySelector('#alloc-go-holdings svg[data-icon="arrow-right"]').getBoundingClientRect().width;
            return { reserved, maskCount: masks.length, dupMasks, setW, chevRW, chevDW, arrW };
        })()""")
        assert icon_check['reserved'] == 0 and icon_check['dupMasks'] == [] and icon_check['maskCount'] >= 7, icon_check
        assert icon_check['setW'] == 18.0 and icon_check['chevRW'] == 12.5 and icon_check['chevDW'] == 12.5 and icon_check['arrW'] == 14.0, icon_check

        # 3. Separate Keyboard Path A (Overview warning): #quality-banner-detail -> Tab -> 前往持仓核对 -> Esc back
        await evaluate("document.getElementById('quality-banner-detail').focus(); document.getElementById('quality-banner-detail').click()")
        await wait("!document.getElementById('quality-popover').hidden")
        await press_key('Tab', 'Tab', 9)
        tab_a = await evaluate("({ cls: document.activeElement.className, text: document.activeElement.textContent.trim() })")
        assert tab_a == {'cls': 'quality-pop-link', 'text': '前往持仓核对'}, tab_a
        await press_key('Escape', 'Escape', 27)
        await wait("document.getElementById('quality-popover').hidden")
        assert await evaluate("document.activeElement === document.getElementById('quality-banner-detail')")

        # 4. Separate Keyboard Path B (Cash Flows warning + confirmable deleted effect): #quality-btn -> Tab -> 前往删除核对 -> modal -> Esc back to visible #cash-pending button
        await evaluate(r"""(() => {
            window.__origFetchV12Prev = window.fetch;
            window.fetch = async (url, opts = {}) => {
                if (String(url).includes('/cash-flows/effects/') && String(url).includes('/preview')) {
                    return new Response(JSON.stringify({
                        success: true, preview_hash: 'v12-prev', mode: 'apply_delta',
                        target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '5000.00' }, target_quantity: '0.00', delta: '-5000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchV12Prev(url, opts);
            };
        })()""")
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("!document.getElementById('cash-view').hidden && document.querySelectorAll('#cash-pending .cash-pending-bar').length === 2")
        # Confirmable deleted effect is prioritized first in PC
        first_bar_text = await evaluate("document.querySelector('#cash-pending .cash-pending-bar').textContent")
        assert '已删除' in first_bar_text or 'eff-v12-del' in first_bar_text, first_bar_text
        await evaluate("document.getElementById('quality-btn').focus(); document.getElementById('quality-btn').click()")
        await wait("!document.getElementById('quality-popover').hidden")
        await press_key('Tab', 'Tab', 9)
        tab_b = await evaluate("({ cls: document.activeElement.className, text: document.activeElement.textContent.trim() })")
        assert tab_b == {'cls': 'quality-pop-link', 'text': '前往删除核对'}, tab_b
        await evaluate("document.activeElement.click()")
        await wait("document.getElementById('effect-confirm-dialog').open && document.getElementById('quality-popover').hidden")
        await wait("document.querySelector('#effect-preview-detail .impact-arrow svg[data-icon=\"arrow-right\"]') !== null")
        assert await evaluate("document.querySelector('#effect-preview-detail .impact-arrow svg').getBoundingClientRect().width") == 16.0
        await press_key('Escape', 'Escape', 27)
        await wait("!document.getElementById('effect-confirm-dialog').open && document.activeElement && document.activeElement.getClientRects().length > 0 && document.activeElement !== document.body")
        focus_after_b = await evaluate("""(() => {
            const el = document.activeElement;
            return {
                connected: el.isConnected,
                visible: el.getClientRects().length > 0,
                inPending: !!el.closest('#cash-pending'),
                effectId: el.dataset ? el.dataset.effectId : '',
            };
        })()""")
        assert focus_after_b == {'connected': True, 'visible': True, 'inPending': True, 'effectId': 'eff-v12-del'}, focus_after_b

        # 5. Cross-breakpoint Esc focus restoration (open effect dialog at 1440 -> resize to 390 -> Esc returns to connected trigger)
        await evaluate("document.querySelector('#cash-pending button[data-effect-id=\"eff-v12-del\"]').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await send('Emulation.setDeviceMetricsOverride', {'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await asyncio.sleep(0.1)
        assert await evaluate("document.getElementById('meta-theme-color').content === '#F2F5FA' && getComputedStyle(document.body).backgroundColor === 'rgb(242, 245, 250)'")
        assert await evaluate("document.querySelectorAll('#workspace-nav a.nav-item svg.mino-c2-ico').length === 0")
        await press_key('Escape', 'Escape', 27)
        await wait("!document.getElementById('effect-confirm-dialog').open && document.activeElement && document.activeElement.dataset && document.activeElement.dataset.effectId === 'eff-v12-del'")
        assert await evaluate("document.activeElement.isConnected && document.activeElement.dataset.effectId === 'eff-v12-del'")

        # Restore back to 1440 -> verify C2/V12 restored cleanly with 1 live SVG per control & zero duplicate masks
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 960, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await asyncio.sleep(0.1)
        roundtrip_pc = await evaluate("""(() => {
            const masks = [...document.querySelectorAll('body[data-page="workspace"] svg mask[id]')].map(m => m.id);
            const dupMasks = masks.filter((id, i) => masks.indexOf(id) !== i);
            const navCounts = [...document.querySelectorAll('#workspace-nav a.nav-item')].map(a => a.querySelectorAll('svg').length);
            return {
                meta: document.getElementById('meta-theme-color').content,
                navCounts,
                c2NavCount: document.querySelectorAll('#workspace-nav a.nav-item svg.mino-v12-ico').length,
                dupMasks,
            };
        })()""")
        assert roundtrip_pc == {'meta': '#F2F5FA', 'navCounts': [1, 1, 1], 'c2NavCount': 3, 'dupMasks': []}, roundtrip_pc

        # 6. Holdings group collapse preserved across 1440 -> 820 -> 1440 + search-clear button works
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("!document.getElementById('holdings-view').hidden && document.querySelectorAll('.group-total button').length === 2")
        await evaluate("document.querySelector('.group-total button').click()")
        assert await evaluate("document.querySelector('.group-total button').dataset.collapsed === 'true'")
        await send('Emulation.setDeviceMetricsOverride', {'width': 820, 'height': 1180, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await asyncio.sleep(0.1)
        assert await evaluate("document.getElementById('meta-theme-color').content === '#F2F5FA' && document.querySelector('.group-total button').dataset.collapsed === 'true'")
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 960, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await asyncio.sleep(0.1)
        assert await evaluate("document.getElementById('meta-theme-color').content === '#F2F5FA' && document.querySelector('.group-total button').dataset.collapsed === 'true'")
        # Search clear button (14px close)
        await evaluate("(() => { const s=document.getElementById('holdings-search'); s.value='苹果'; s.dispatchEvent(new Event('input')); })()")
        assert await evaluate("!document.getElementById('holdings-search-clear').hidden && document.querySelector('#holdings-search-clear svg').getBoundingClientRect().width === 14")
        await evaluate("document.getElementById('holdings-search-clear').click()")
        assert await evaluate("document.getElementById('holdings-search').value === '' && document.getElementById('holdings-search-clear').hidden && document.activeElement === document.getElementById('holdings-search')")

        # 7. Mixed pending: non-confirmable deleted effect + confirmable ordinary effect
        await evaluate("window.fetch = window.__origFetchV12Prev")
        await evaluate(r"""(() => {
            window.__origFetchV12Mix = window.fetch;
            window.fetch = async (url, opts = {}) => {
                if (String(url).includes('/api/accounts/acct_primary/cash-flows') && (!opts.method || opts.method === 'GET')) {
                    return new Response(JSON.stringify({
                        success: true, account: 'acct_primary', available_years: [2026], effects_available: true,
                        summary: { total_deposit_cny: '1000.00', total_withdraw_cny: '0.00', net_cny: '1000.00', completed_count: 1, pending_reconcile_count: 0 },
                        nav_blockers: { nav_paused: true, total_blocker_count: 2, pending_effect_count: 2, pending_fx_count: 0, fx_gap_count: 0 },
                        known_brokers: ['中金财富'],
                        pending_effects: [
                            { effect_id: 'eff-del-busy', record_id: 'cf-del-busy', state: 'applying', mode: 'apply_delta', deleted: true, flow_date: '2026-12-14', broker: '中金财富', currency: 'CNY', flow_type: 'DEPOSIT', display_amount: '3000.00', remark: '处理中删除', can_confirm_effect: false, requires_external_action: false, requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [], operation_legs: [] },
                            { effect_id: 'eff-ord-ok', record_id: 'cf-ord-ok', state: 'pending', mode: 'pending_choice', deleted: false, flow_date: '2026-12-15', broker: '中金财富', currency: 'CNY', flow_type: 'DEPOSIT', display_amount: '1000.00', remark: '普通待办', can_confirm_effect: true, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [], operation_legs: [] },
                        ],
                        items: [],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchV12Mix(url, opts);
            };
        })()""")
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click(); document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('#cash-pending button[data-effect-id=\"eff-del-busy\"]') !== null")
        mix_state = await evaluate("""(() => {
            const busyBtn = document.querySelector('#cash-pending button[data-effect-id="eff-del-busy"]');
            const okBtn = document.querySelector('#cash-pending button[data-effect-id="eff-ord-ok"]');
            document.getElementById('quality-btn').click();
            const linkText = document.querySelector('#quality-popover .quality-pop-link')?.textContent?.trim() || '';
            return { busyDisabled: busyBtn.disabled, busyText: busyBtn.textContent.trim(), okDisabled: okBtn.disabled, linkText };
        })()""")
        assert mix_state == {'busyDisabled': True, 'busyText': '等待处理', 'okDisabled': False, 'linkText': '查看待办核对'}, mix_state
        await press_key('Escape', 'Escape', 27)
        await evaluate("window.fetch = window.__origFetchV12Mix")

        # 8. Rapid reverse switches + prefers-reduced-motion: reduce (0.01ms)
        for _ in range(6):
            for v in ('holdings', 'cash', 'overview'):
                await evaluate(f"document.querySelector('#workspace-nav [data-view={v}]').click()")
        await asyncio.sleep(0.45)
        nav_settled = await evaluate("""(() => {
            const ovDraw = getComputedStyle(document.querySelector('#workspace-nav [data-view=overview] .v12-ov-draw')).strokeDashoffset;
            const hoSolid = getComputedStyle(document.querySelector('#workspace-nav [data-view=holdings] .v12-ho-solid')).opacity;
            const cfSolid = getComputedStyle(document.querySelector('#workspace-nav [data-view=cash] .v12-cf-solid')).opacity;
            const closeT = getComputedStyle(document.querySelector('#history-close .v12-close-g')).transform;
            return { ovDraw, hoSolid, cfSolid, closeT };
        })()""")
        assert nav_settled['ovDraw'] in ('0', '0px') and nav_settled['hoSolid'] == '0' and nav_settled['cfSolid'] == '0' and nav_settled['closeT'] == 'none', nav_settled

        await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-reduced-motion', 'value': 'reduce'}]})
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("!document.getElementById('holdings-view').hidden")
        await evaluate("(() => { const s=document.getElementById('holdings-search'); s.value='苹果'; s.dispatchEvent(new Event('input')); })()")
        rm = await evaluate("""(() => {
            const dur = sel => getComputedStyle(document.querySelector(sel)).transitionDuration;
            const dly = sel => getComputedStyle(document.querySelector(sel)).transitionDelay;
            const anim = sel => getComputedStyle(document.querySelector(sel)).animationDuration;
            return {
                ovDur: dur('#workspace-nav [data-view=overview] .v12-ov-draw'),
                ovDly: dly('#workspace-nav [data-view=overview] .v12-ov-draw'),
                thDur: dur('#workspace-theme-toggle .v12-th-bite'),
                eyeDur: dur('[data-pw-toggle=current-password] .v12-eye-slash'),
                arDur: dur('#alloc-go-holdings .ar-a-head'),
                trackDur: dur('#holding-include-zero + .toggle-track'),
                thumbDur: dur('#holding-include-zero + .toggle-track .toggle-thumb'),
                clearDur: dur('#holdings-search-clear'),
                closeDur: dur('#history-close'),
                skipDur: dur('.skip-link'),
                skipDly: dly('.skip-link'),
                thumbAnim: anim('#holding-include-zero + .toggle-track .toggle-thumb'),
                scrollBeh: getComputedStyle(document.querySelector('.mino-workspace')).scrollBehavior,
            };
        })()""")
        assert all(v == '1e-05s' for k, v in rm.items() if k.endswith('Dur') or k.endswith('Anim')), rm
        assert rm['ovDly'] == '0s' and rm['skipDly'] == '0s' and rm['scrollBeh'] == 'auto', rm
        # Toggle switch completes cleanly under reduced motion
        await evaluate("(() => { const cb=document.getElementById('holding-include-zero'); cb.checked=true; cb.dispatchEvent(new Event('change')); })()")
        await wait("getComputedStyle(document.querySelector('#holding-include-zero + .toggle-track .toggle-thumb')).transform === 'matrix(1, 0, 0, 1, 14, 0)'")
        await evaluate("(() => { const cb=document.getElementById('holding-include-zero'); cb.checked=false; cb.dispatchEvent(new Event('change')); document.getElementById('holdings-search-clear').click(); })()")

        # Reduced motion uses instant scrollIntoView ('auto') on PC pending entry & blocker focus
        await evaluate("window.fetch = window.__origFetchV12Mix")
        await evaluate(r"""(() => {
            window.__origFetchV12Rm = window.fetch;
            window.fetch = async (url, opts = {}) => {
                if (String(url).includes('/api/accounts/acct_primary/cash-flows') && (!opts.method || opts.method === 'GET')) {
                    return new Response(JSON.stringify({
                        success: true, account: 'acct_primary', available_years: [2026], effects_available: true,
                        summary: { total_deposit_cny: '1000.00', total_withdraw_cny: '0.00', net_cny: '1000.00', completed_count: 1, pending_reconcile_count: 0 },
                        nav_blockers: { nav_paused: true, total_blocker_count: 1, pending_effect_count: 1, pending_fx_count: 0, fx_gap_count: 0 },
                        known_brokers: ['中金财富'],
                        pending_effects: [
                            { effect_id: 'eff-rm-ord', record_id: 'cf-rm-ord', state: 'pending', mode: 'pending_choice', deleted: false, flow_date: '2026-12-15', broker: '中金财富', currency: 'CNY', flow_type: 'DEPOSIT', display_amount: '1000.00', remark: '普通待办', can_confirm_effect: true, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [], operation_legs: [] },
                        ],
                        items: [],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchV12Rm(url, opts);
            };
            window.__scrollBehaviors = [];
            window.__origScrollIntoView = Element.prototype.scrollIntoView;
            Element.prototype.scrollIntoView = function(arg) {
                window.__scrollBehaviors.push(arg && typeof arg === 'object' ? arg.behavior : String(arg));
                return window.__origScrollIntoView.call(this, arg);
            };
        })()""")
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click(); document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-nav-blocker').dataset.singleEffectId === 'eff-rm-ord'")
        await evaluate("document.getElementById('quality-btn').click()")
        await wait("!document.getElementById('quality-popover').hidden")
        await evaluate("document.querySelector('#quality-popover .quality-pop-link').click()")
        assert await evaluate("window.__scrollBehaviors") == ['auto']
        await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-reduced-motion', 'value': 'no-preference'}]})
        assert await evaluate("getComputedStyle(document.querySelector('.skip-link')).transitionDuration") == '0.15s'
        await evaluate("window.__scrollBehaviors = []; document.getElementById('quality-btn').click()")
        await wait("!document.getElementById('quality-popover').hidden")
        await evaluate("document.querySelector('#quality-popover .quality-pop-link').click()")
        assert await evaluate("window.__scrollBehaviors") == ['smooth']
        await evaluate("Element.prototype.scrollIntoView = window.__origScrollIntoView; window.fetch = window.__origFetchV12Rm;")
        await send('Emulation.setEmulatedMedia', {'features': []})

        # 9. Active nav link keyboard :focus-visible ring visible in 1440 light & dark on real Tab + Enter
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await wait("!document.getElementById('overview-view').hidden")
        for theme in ('light', 'dark'):
            await evaluate(f"document.documentElement.dataset.theme='{theme}'")
            await evaluate("document.getElementById('brand-home-link').focus()")
            blurred_shadow = await evaluate("getComputedStyle(document.querySelector('#workspace-nav .nav-item[aria-current=\"page\"]')).boxShadow")
            await press_key('Tab', 'Tab', 9)
            focused_info = await evaluate("""(() => {
                const el = document.activeElement;
                return {
                    isCurrent: el && el.getAttribute('aria-current') === 'page',
                    focusVisible: el && el.matches(':focus-visible'),
                    shadow: el ? getComputedStyle(el).boxShadow : '',
                };
            })()""")
            assert focused_info['isCurrent'] and focused_info['focusVisible'], (theme, focused_info)
            assert focused_info['shadow'] != blurred_shadow and '0px 0px 0px 4px' in focused_info['shadow'], (theme, blurred_shadow, focused_info)
            # Tab to next nav item and press Enter to activate it while retaining visible focus ring
            await press_key('Tab', 'Tab', 9)
            await press_key('Enter', 'Enter', 13)
            after_enter = await evaluate("""(() => {
                const el = document.activeElement;
                return {
                    view: el && el.dataset ? el.dataset.view : '',
                    isCurrent: el && el.getAttribute('aria-current') === 'page',
                    focusVisible: el && el.matches(':focus-visible'),
                    shadow: el ? getComputedStyle(el).boxShadow : '',
                };
            })()""")
            assert after_enter['view'] == 'holdings' and after_enter['isCurrent'] and after_enter['focusVisible'], (theme, after_enter)
            assert '0px 0px 0px 4px' in after_enter['shadow'], (theme, after_enter)
            await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await evaluate("document.documentElement.dataset.theme='light'")

        # 10. 1180px coarse pointer search clear button >=44x44 vs fine pointer 26x26
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("!document.getElementById('holdings-view').hidden")
        await send('Emulation.setDeviceMetricsOverride', {'width': 1180, 'height': 820, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("(() => { const s=document.getElementById('holdings-search'); s.value='苹果'; s.dispatchEvent(new Event('input')); })()")
        fine_clear = await evaluate("""(() => {
            const btn = document.getElementById('holdings-search-clear');
            const r = btn.getBoundingClientRect();
            const svgR = btn.querySelector('svg').getBoundingClientRect();
            return { w: Math.round(r.width), h: Math.round(r.height), svgW: svgR.width, coarse: matchMedia('(pointer: coarse)').matches };
        })()""")
        assert fine_clear == {'w': 26, 'h': 26, 'svgW': 14.0, 'coarse': False}, fine_clear

        await send('Emulation.setDeviceMetricsOverride', {'width': 1180, 'height': 820, 'deviceScaleFactor': 1, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True, 'maxTouchPoints': 5})
        coarse_clear = await evaluate("""(() => {
            const btn = document.getElementById('holdings-search-clear');
            const inp = document.getElementById('holdings-search');
            const r = btn.getBoundingClientRect();
            const svgR = btn.querySelector('svg').getBoundingClientRect();
            return {
                w: Math.round(r.width), h: Math.round(r.height),
                svgW: svgR.width, padR: parseFloat(getComputedStyle(inp).paddingRight),
                coarse: matchMedia('(pointer: coarse)').matches,
            };
        })()""")
        assert coarse_clear['coarse'] is True and coarse_clear['w'] >= 44 and coarse_clear['h'] >= 44, coarse_clear
        assert coarse_clear['svgW'] == 14.0 and coarse_clear['padR'] >= 48.0, coarse_clear
        await evaluate("document.getElementById('holdings-search-clear').click()")
        assert await evaluate("document.getElementById('holdings-search').value === '' && document.activeElement === document.getElementById('holdings-search')")

        # 11. Mobile 390px & Tablet 820px: collapse Futu then search Futu-only asset -> matched row stays visible
        for w, h, mob in [(390, 844, True), (820, 1180, False)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': w, 'height': h, 'deviceScaleFactor': 1, 'mobile': mob})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': mob})
            await evaluate("window.dispatchEvent(new Event('resize'))")
            await asyncio.sleep(0.08)
            await evaluate("""(() => {
                const s = document.getElementById('holdings-search');
                s.value = ''; s.dispatchEvent(new Event('input'));
                const futuBtn = [...document.querySelectorAll('#holdings-table .group-total button')].find(b => b.textContent.includes('富途'));
                if (futuBtn.getAttribute('aria-expanded') === 'true') futuBtn.click();
            })()""")
            assert await evaluate("[...document.querySelectorAll('#holdings-table .group-total button')].find(b => b.textContent.includes('富途')).getAttribute('aria-expanded') === 'false'")
            await evaluate("(() => { const s=document.getElementById('holdings-search'); s.value='苹果'; s.dispatchEvent(new Event('input')); })()")
            hit_state = await evaluate("""(() => {
                const futuBtn = [...document.querySelectorAll('#holdings-table .group-total button')].find(b => b.textContent.includes('富途'));
                const aaplRow = [...document.querySelectorAll('#holdings-table tbody tr:not(.group-total)')].find(tr => tr.textContent.includes('苹果'));
                return {
                    expanded: futuBtn ? futuBtn.getAttribute('aria-expanded') : null,
                    rowFound: !!aaplRow,
                    rowHidden: aaplRow ? aaplRow.hidden : null,
                    rowH: aaplRow ? Math.round(aaplRow.getBoundingClientRect().height) : 0,
                };
            })()""")
            assert hit_state['expanded'] == 'true' and hit_state['rowFound'] and hit_state['rowHidden'] is False and hit_state['rowH'] > 0, (w, hit_state)
            await evaluate("(() => { const s=document.getElementById('holdings-search'); s.value=''; s.dispatchEvent(new Event('input')); })()")

        # Restore 1440px PC and check PC cross-breakpoint 1440->390->1440 collapse preservation + PC search visibility
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 960, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await asyncio.sleep(0.08)
        await evaluate("[...document.querySelectorAll('#holdings-table .group-total button')].find(b => b.textContent.includes('富途')).click()")
        await send('Emulation.setDeviceMetricsOverride', {'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await asyncio.sleep(0.08)
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 960, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await asyncio.sleep(0.08)
        assert await evaluate("[...document.querySelectorAll('#holdings-table .group-total button')].find(b => b.textContent.includes('富途')).dataset.collapsed === 'true'")
        await evaluate("(() => { const s=document.getElementById('holdings-search'); s.value='苹果'; s.dispatchEvent(new Event('input')); })()")
        assert await evaluate("[...document.querySelectorAll('#holdings-table tbody tr:not(.group-total)')].find(tr => tr.textContent.includes('苹果')).hidden === false")
        await evaluate("document.getElementById('holdings-search-clear').click()")

        # 12. Delayed loadCash while #quality-popover is already open on #cashflows updates footer live & preserves focus
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("!document.getElementById('cash-view').hidden")
        await evaluate(r"""(() => {
            window.__origFetchV12Delay = window.fetch;
            window.__resolveDelayedCash = null;
            window.__delayedCashMode = 'confirmable_delete';
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                if (s.includes('/cash-flows/effects/') && s.includes('/preview')) {
                    return new Response(JSON.stringify({
                        success: true, preview_hash: 'v12-delay-prev', mode: 'apply_delta',
                        target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '5000.00' }, target_quantity: '0.00', delta: '-5000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/api/accounts/acct_primary/cash-flows') && (!opts.method || opts.method === 'GET')) {
                    return await new Promise(resolve => {
                        window.__resolveDelayedCash = () => {
                            const effects = window.__delayedCashMode === 'confirmable_delete'
                                ? [
                                    { effect_id: 'eff-delay-ord', record_id: 'cf-d-ord', state: 'pending', mode: 'pending_choice', deleted: false, flow_date: '2026-12-14', broker: '招商证券', currency: 'CNY', flow_type: 'WITHDRAW', display_amount: '2000.00', remark: '延迟普通', can_confirm_effect: true, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [], operation_legs: [] },
                                    { effect_id: 'eff-delay-del', record_id: 'cf-d-del', state: 'pending', mode: 'pending_choice', deleted: true, flow_date: '2026-12-15', broker: '中金财富', currency: 'CNY', flow_type: 'DEPOSIT', display_amount: '5000.00', remark: '延迟删除', can_confirm_effect: true, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [], operation_legs: [] },
                                  ]
                                : [
                                    { effect_id: 'eff-delay-busy', record_id: 'cf-d-busy', state: 'applying', mode: 'apply_delta', deleted: true, flow_date: '2026-12-15', broker: '中金财富', currency: 'CNY', flow_type: 'DEPOSIT', display_amount: '5000.00', remark: '不可确认删除', can_confirm_effect: false, requires_external_action: false, requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [], operation_legs: [] },
                                    { effect_id: 'eff-delay-ord2', record_id: 'cf-d-ord2', state: 'pending', mode: 'pending_choice', deleted: false, flow_date: '2026-12-14', broker: '招商证券', currency: 'CNY', flow_type: 'WITHDRAW', display_amount: '2000.00', remark: '延迟普通2', can_confirm_effect: true, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [], operation_legs: [] },
                                  ];
                            resolve(new Response(JSON.stringify({
                                success: true, account: 'acct_primary', available_years: [2026], effects_available: true,
                                summary: { total_deposit_cny: '5000.00', total_withdraw_cny: '2000.00', net_cny: '3000.00', completed_count: 1, pending_reconcile_count: 0 },
                                nav_blockers: { nav_paused: true, total_blocker_count: 2, pending_effect_count: 2, pending_fx_count: 0, fx_gap_count: 0 },
                                known_brokers: ['中金财富'],
                                pending_effects: effects,
                                items: [],
                            }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
                        };
                    });
                }
                return window.__origFetchV12Delay(url, opts);
            };
        })()""")
        # Trigger switchAccount while staying on #cashflows: overview resolves immediately, cash-flows stays pending
        await evaluate("document.getElementById('investment-account').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('quality-btn').hidden && typeof window.__resolveDelayedCash === 'function'")
        await evaluate("document.getElementById('quality-btn').focus(); document.getElementById('quality-btn').click()")
        await wait("!document.getElementById('quality-popover').hidden")
        await press_key('Tab', 'Tab', 9)
        assert await evaluate("document.activeElement.textContent.trim()") == '前往持仓核对'
        # Now delayed cash-flows arrives with confirmable deleted effect while popover is STILL open
        await evaluate("window.__resolveDelayedCash()")
        await wait("document.querySelector('#quality-popover .quality-pop-link')?.textContent?.trim() === '前往删除核对'")
        live_sync = await evaluate("""(() => ({
            popoverOpen: !document.getElementById('quality-popover').hidden,
            activeCls: document.activeElement ? document.activeElement.className : '',
            activeText: document.activeElement ? document.activeElement.textContent.trim() : '',
        }))()""")
        assert live_sync == {'popoverOpen': True, 'activeCls': 'quality-pop-link', 'activeText': '前往删除核对'}, live_sync
        # Esc returns focus to #quality-btn
        await press_key('Escape', 'Escape', 27)
        await wait("document.getElementById('quality-popover').hidden && document.activeElement === document.getElementById('quality-btn')")
        # Reopen & click updated link -> opens effect modal for eff-delay-del instead of switching to holdings
        await evaluate("document.getElementById('quality-btn').click()")
        await wait("!document.getElementById('quality-popover').hidden")
        await evaluate("document.querySelector('#quality-popover .quality-pop-link').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        assert await evaluate("!document.getElementById('cash-view').hidden && document.getElementById('holdings-view').hidden")
        await press_key('Escape', 'Escape', 27)
        await wait("!document.getElementById('effect-confirm-dialog').open && document.activeElement?.dataset?.effectId === 'eff-delay-del'")
        # Also test delayed mixed (unconfirmable deleted + confirmable ordinary) while popover open
        await evaluate("window.__delayedCashMode = 'mixed_busy'; window.__resolveDelayedCash = null; document.getElementById('investment-account').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('quality-btn').hidden && typeof window.__resolveDelayedCash === 'function'")
        await evaluate("document.getElementById('quality-btn').click()")
        await wait("!document.getElementById('quality-popover').hidden && document.querySelector('#quality-popover .quality-pop-link')?.textContent?.trim() === '前往持仓核对'")
        await evaluate("window.__resolveDelayedCash()")
        await wait("document.querySelector('#quality-popover .quality-pop-link')?.textContent?.trim() === '查看待办核对'")
        await press_key('Escape', 'Escape', 27)
        await evaluate("window.fetch = window.__origFetchV12Delay")
        await evaluate("document.getElementById('investment-account').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('#cash-pending button[data-effect-id=\"eff-v12-del\"]') !== null")

        # 13. Real dialog Tab / Shift+Tab wrap-around & Esc focus return across PC dialogs
        await evaluate(r"""(() => {
            window.__origFetchV12Trap = window.fetch;
            window.fetch = async (url, opts = {}) => {
                if (String(url).includes('/cash-flows/effects/') && String(url).includes('/preview')) {
                    return new Response(JSON.stringify({
                        success: true, preview_hash: 'v12-trap-prev', mode: 'apply_delta',
                        target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '5000.00' }, target_quantity: '0.00', delta: '-5000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchV12Trap(url, opts);
            };
        })()""")
        async def verify_dialog_focus_trap(dialog_id: str, open_expr: str, expected_return_expr: str):
            await evaluate(open_expr)
            await wait(f"document.getElementById('{dialog_id}').open")
            bounds = await evaluate(f"""(() => {{
                const dlg = document.getElementById('{dialog_id}');
                const items = [...dlg.querySelectorAll('button:not([disabled]), [href], input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')]
                    .filter(el => !el.hidden && !el.closest('[hidden]') && el.getClientRects().length > 0);
                items[0].focus();
                window.__dlgFirst = items[0];
                window.__dlgLast = items[items.length - 1];
                return {{ count: items.length, distinct: items[0] !== items[items.length - 1] }};
            }})()""")
            assert bounds['count'] >= 2 and bounds['distinct'], (dialog_id, bounds)
            # Shift+Tab on first -> wraps to last
            await press_key('Tab', 'Tab', 9, modifiers=8)
            assert await evaluate("document.activeElement === window.__dlgLast"), (dialog_id, 'Shift+Tab did not wrap to last')
            # Tab on last -> wraps to first
            await press_key('Tab', 'Tab', 9, modifiers=0)
            assert await evaluate("document.activeElement === window.__dlgFirst"), (dialog_id, 'Tab did not wrap to first')
            # Escape -> closes dialog and returns focus to trigger (wait for queued 'close' event)
            await press_key('Escape', 'Escape', 27)
            await wait(f"!document.getElementById('{dialog_id}').open && document.activeElement === ({expected_return_expr}) && document.activeElement.isConnected")

        # Effect confirm dialog
        await verify_dialog_focus_trap(
            'effect-confirm-dialog',
            "document.querySelector('#cash-pending button[data-effect-id=\"eff-v12-del\"]').click()",
            "document.querySelector('#cash-pending button[data-effect-id=\"eff-v12-del\"]')",
        )
        await evaluate("window.fetch = window.__origFetchV12Trap")
        # History drawer
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await wait("!document.getElementById('overview-view').hidden")
        await verify_dialog_focus_trap(
            'history-dialog',
            "document.getElementById('history-btn').click()",
            "document.getElementById('history-btn')",
        )
        # Holding drawer
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("!document.getElementById('holdings-view').hidden")
        await verify_dialog_focus_trap(
            'holding-drawer',
            "document.getElementById('holding-add-btn').click()",
            "document.getElementById('holding-add-btn')",
        )
        # Password dialog
        await verify_dialog_focus_trap(
            'password-dialog',
            "document.getElementById('account-menu-btn').click(); document.getElementById('open-password-btn').click()",
            "document.getElementById('account-menu-btn')",
        )

    harness.run_chrome_flow(tmp_path / 'chrome-v12', flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_mino_174_ux_polish_and_url_state_chrome(tmp_path, monkeypatch):
    """#174: Custom dropdowns, [data-tip] isolation, pointer focus suppression, anti-stacking, URL sync, whole-row click, history drawer & P2 polish."""
    import asyncio
    import tests.test_web_login_ui as harness

    orig_make_app = harness._make_app

    def make_174_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("UPDATE accounts SET display_name='lx', start_year=2025 WHERE account_id='acct_primary'")
            db.execute("UPDATE accounts SET display_name='sy', start_year=2025 WHERE account_id='acct_secondary'")
            # Seed Monday 2026-12-14 with null pnl (weekend bridge after 2026-12-11 Friday) and non-null nav
            db.execute("UPDATE nav_history SET pnl='18420.50' WHERE account='acct_primary' AND date='2026-12-15'")
            db.execute("UPDATE nav_history SET pnl=NULL WHERE account='acct_primary' AND date='2026-12-14'")
            db.execute("UPDATE holdings SET avg_cost='1339.9638', data_source='feishu_import' WHERE account='acct_primary' AND asset_id='STOCK_A'")
            db.execute("UPDATE holdings_snapshot SET avg_cost='1339.9638' WHERE account='acct_primary' AND asset_id='STOCK_A'")
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_174_app)

    async def flow(send, evaluate, wait):
        async def click_el(selector: str):
            pt = await evaluate(f"""(() => {{
                const el = document.querySelector({selector!r});
                if (!el) return null;
                el.scrollIntoView({{ block: 'center', inline: 'center' }});
                const r = el.getBoundingClientRect();
                return {{ x: r.left + r.width / 2, y: r.top + r.height / 2 }};
            }})()""")
            assert pt is not None, f'element not found: {selector}'
            await send('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': pt['x'], 'y': pt['y']})
            await send('Input.dispatchMouseEvent', {'type': 'mousePressed', 'x': pt['x'], 'y': pt['y'], 'button': 'left', 'clickCount': 1})
            await send('Input.dispatchMouseEvent', {'type': 'mouseReleased', 'x': pt['x'], 'y': pt['y'], 'button': 'left', 'clickCount': 1})

        async def press_key(key: str, code: str, vk: int, modifiers: int = 0):
            await send('Input.dispatchKeyEvent', {'type': 'keyDown', 'key': key, 'code': code, 'windowsVirtualKeyCode': vk, 'nativeVirtualKeyCode': vk, 'modifiers': modifiers})
            await send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': key, 'code': code, 'windowsVirtualKeyCode': vk, 'nativeVirtualKeyCode': vk, 'modifiers': modifiers})

        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
        await wait("document.querySelectorAll('#kpi-grid .kpi').length === 8 && document.querySelectorAll('#nav-chart .chart-line').length > 0")

        # P1-6: Nav & segmented controls keep identical fontWeight between inactive and active states
        weights = await evaluate("""(() => {
            const navs = [...document.querySelectorAll('#workspace-nav .nav-item')].map(a => getComputedStyle(a).fontWeight);
            const segs = [...document.querySelectorAll('#chart-ranges button')].map(b => getComputedStyle(b).fontWeight);
            return { navs: [...new Set(navs)], segs: [...new Set(segs)] };
        })()""")
        assert len(weights['navs']) == 1 and len(weights['segs']) == 1, weights

        # P1-1: Top custom account dropdown compact width, downward alignment, keyboard nav & click-outside close
        await click_el('#investment-account-trigger')
        await wait("!document.getElementById('investment-account-listbox').hidden")
        acct_dd = await evaluate("""(() => {
            const wc = document.querySelector('.workspace-container').getBoundingClientRect();
            const trig = document.getElementById('investment-account-trigger');
            const menu = document.getElementById('investment-account-listbox');
            const tr = trig.getBoundingClientRect();
            const mr = menu.getBoundingClientRect();
            const opts = [...menu.querySelectorAll('[role=option]')];
            return {
                trigW: Math.round(tr.width),
                belowTrigger: mr.top >= tr.bottom + 4,
                rightAligned: Math.abs(mr.right - wc.right) <= 2 && Math.abs((tr.right - 8) - wc.right) <= 2,
                weights: [...new Set(opts.map(o => getComputedStyle(o).fontWeight))],
                pointerRing: getComputedStyle(trig).boxShadow,
            };
        })()""")
        assert acct_dd['trigW'] < 85 and acct_dd['belowTrigger'] and acct_dd['rightAligned'], acct_dd
        assert len(acct_dd['weights']) == 1 and '0px 0px 0px 4px' not in acct_dd['pointerRing'], acct_dd
        await press_key('Escape', 'Escape', 27)
        await wait("document.getElementById('investment-account-listbox').hidden")

        # P1-2: At 1440px expanded sidebar, rail nav items do NOT render tooltip (content === 'none')
        rail_1440 = await evaluate("getComputedStyle(document.querySelector('#workspace-nav .nav-item'), '::after').content")
        assert rail_1440 == 'none', rail_1440

        # P1-2: At 1100px 64px icon rail, hovering nav item reveals right-side tooltip after 300ms
        await send('Emulation.setDeviceMetricsOverride', {'width': 1100, 'height': 820, 'deviceScaleFactor': 1, 'mobile': False})
        nav_pt = await evaluate("(() => { const r = document.querySelector('#workspace-nav .nav-item').getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()")
        await send('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': nav_pt['x'], 'y': nav_pt['y']})
        await asyncio.sleep(0.42)
        rail_tip = await evaluate("(() => { const cs = getComputedStyle(document.querySelector('#workspace-nav .nav-item'), '::after'); return { content: cs.content, opacity: cs.opacity }; })()")
        assert '总览' in rail_tip['content'] and float(rail_tip['opacity']) > 0.9, rail_tip
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})

        # P1-3: Mouse-clicking #snapshot-time opens #quality-popover with NO blue outer focus ring
        await click_el('#snapshot-time')
        await wait("!document.getElementById('quality-popover').hidden")
        q_shadow = await evaluate("getComputedStyle(document.getElementById('quality-popover')).boxShadow")
        assert '0px 0px 0px 4px' not in q_shadow, q_shadow
        await press_key('Escape', 'Escape', 27)
        await wait("document.getElementById('quality-popover').hidden && document.activeElement === document.getElementById('snapshot-time')")

        # P1-8 + P2-4 + P2-3 + P1-3: Whole-row click on Top 10 market-value cell opens asset detail (no blue ring on X, avg_cost has CNY, data source is 手工台账导入)
        # Also verify left category allocation rows are NOT clickable & have no micro-chevron
        assert await evaluate("document.querySelectorAll('#category-allocation tr.is-clickable-row').length === 0")
        await evaluate("window.__cancelCounts = {}; document.querySelectorAll('dialog').forEach(d => d.addEventListener('cancel', () => { window.__cancelCounts[d.id] = (window.__cancelCounts[d.id] || 0) + 1; }));")
        await click_el('#holdings-allocation tbody tr.is-clickable-row td:last-child')
        await wait("document.getElementById('asset-detail-dialog').open")
        detail_check = await evaluate("""(() => {
            const closeBtn = document.querySelector('#asset-detail-dialog .modal-close-btn');
            const bodyTxt = document.getElementById('asset-detail-body').textContent;
            return {
                activeIsTitle: document.activeElement === document.getElementById('asset-detail-title'),
                closeShadow: getComputedStyle(closeBtn).boxShadow,
                closeTip: closeBtn.dataset.tip || '',
                hasCostCcy: bodyTxt.includes('1,339.9638\u00a0CNY'),
                hasSource: bodyTxt.includes('手工台账导入') && !bodyTxt.includes('历史导入'),
            };
        })()""")
        assert detail_check['activeIsTitle'] and '0px 0px 0px 4px' not in detail_check['closeShadow'], detail_check
        assert detail_check['closeTip'] == '关闭' and detail_check['hasCostCcy'] and detail_check['hasSource'], detail_check
        # Shift+Tab on .dialog-focus-target wraps cleanly inside dialog instead of escaping
        await press_key('Tab', 'Tab', 9, modifiers=8)
        assert await evaluate("document.getElementById('asset-detail-dialog').contains(document.activeElement)")
        # Real CDP Escape triggers native cancel event and returns focus to .row-title-btn (wait for queued 'close' event)
        await press_key('Escape', 'Escape', 27)
        await wait("!document.getElementById('asset-detail-dialog').open && document.activeElement && document.activeElement.classList.contains('row-title-btn')")
        cancel_res = await evaluate("({ cancelCount: window.__cancelCounts['asset-detail-dialog'] || 0, activeCls: document.activeElement ? document.activeElement.className : '' })")
        assert cancel_res['cancelCount'] == 1 and 'row-title-btn' in cancel_res['activeCls'], cancel_res

        # P2-5: #alloc-go-holdings is semantic <a href="#holdings">
        assert await evaluate("document.getElementById('alloc-go-holdings').tagName === 'A' && document.getElementById('alloc-go-holdings').getAttribute('href').endsWith('#holdings')")

        # P2-6: Clicking 自定义 prefills current series dates & highlights trigger; lightweight button stays aligned
        await click_el('#chart-ranges button:last-child')
        await wait("!document.getElementById('chart-custom-panel').hidden")
        custom_ui = await evaluate("""(() => {
            const s = document.getElementById('chart-start-date').value;
            const e = document.getElementById('chart-end-date').value;
            const btn = document.querySelector('#chart-ranges button:last-child');
            const applyBtn = document.querySelector('#chart-custom-panel .btn-chart-apply');
            return { s, e, expanded: btn.getAttribute('aria-expanded'), applyIsSecondary: applyBtn.classList.contains('btn-secondary') };
        })()""")
        assert custom_ui['s'] != '' and custom_ui['e'] != '' and custom_ui['s'] <= custom_ui['e'], custom_ui
        assert custom_ui['expanded'] == 'true' and custom_ui['applyIsSecondary'], custom_ui
        await click_el('#chart-ranges button:last-child')

        # P1-5 + P2-7: History drawer expand widens drawer, freezes col 1 with opaque bg, renames bottom btn, explains Monday null pnl with Chinese [data-tip]
        await click_el('#history-btn')
        await wait("document.getElementById('history-dialog').open")
        hist_default_w = await evaluate("Math.round(document.getElementById('history-dialog').getBoundingClientRect().width)")
        assert hist_default_w == 624
        monday_tip = await evaluate("""(() => {
            const tr = [...document.querySelectorAll('#history-table tbody tr')].find(r => r.textContent.includes('2026-12-14'));
            const span = tr ? tr.cells[4].querySelector('.cell-empty-reason') : null;
            return { tip: span ? span.dataset.tip : '', note: document.querySelector('.history-method-note').textContent, expandText: document.getElementById('history-expand-label').textContent };
        })()""")
        assert '跨周末' in monday_tip['tip'] and 'NON_CONSECUTIVE' not in monday_tip['tip'], monday_tip
        assert '跨周末，当日盈亏记为 —' in monday_tip['note'] and '条记录' in monday_tip['expandText'], monday_tip
        await click_el('#history-cols-toggle')
        await wait("Math.round(document.getElementById('history-dialog').getBoundingClientRect().width) > 760")
        hist_expanded = await evaluate("""(() => {
            const dlgW = Math.round(document.getElementById('history-dialog').getBoundingClientRect().width);
            const th0 = document.querySelector('#history-table thead th:first-child');
            const cs = getComputedStyle(th0);
            return { dlgW, pos: cs.position, bg: cs.backgroundColor };
        })()""")
        assert hist_expanded['dlgW'] > 760 and hist_expanded['pos'] == 'sticky' and hist_expanded['bg'] != 'rgba(0, 0, 0, 0)', hist_expanded
        # Anti-stacking: opening password dialog while history dialog is open closes history dialog cleanly
        await evaluate("document.getElementById('open-password-btn').click()")
        await wait("document.getElementById('password-dialog').open && !document.getElementById('history-dialog').open")
        assert await evaluate("document.activeElement === document.getElementById('current-password')")
        await press_key('Escape', 'Escape', 27)
        await wait("!document.getElementById('password-dialog').open && document.activeElement === document.getElementById('account-menu-btn')")

        # P1-7: URL query sync + reload restoration + invalid param silent degradation
        await click_el('#workspace-nav [data-view=holdings]')
        await wait("!document.getElementById('holdings-view').hidden")
        await click_el('#holdings-view-switch [data-holdings-view=category]')
        await evaluate("const s = document.getElementById('holdings-search'); s.value = 'STOCK'; s.dispatchEvent(new Event('input'));")
        await wait("location.search.includes('view=category') && location.search.includes('q=STOCK') && location.hash === '#holdings'")
        # Reload restores holdings view, category mode, and search query
        await evaluate("window.__reloaded174 = true")
        await send('Page.reload')
        await wait("!window.__reloaded174 && document.readyState === 'complete' && !document.getElementById('holdings-view').hidden && document.getElementById('holdings-search').value === 'STOCK'")
        assert await evaluate("document.querySelector('#holdings-view-switch [data-holdings-view=category]').getAttribute('aria-pressed') === 'true'")

        # Invalid URL params degrade silently with zero error banner
        await send('Page.navigate', {'url': await evaluate("location.origin + '/?account=bad_acct&range=bad&as_of=1999-01-01&year=1900#cashflows'")})
        await wait("document.readyState === 'complete' && !document.getElementById('cash-view').hidden && document.querySelectorAll('#cash-table tbody tr').length > 0")
        assert await evaluate("document.getElementById('business-notice').hidden && !location.search.includes('bad_acct') && !location.search.includes('1900')")

        # P2-8: Full-width select inside delete modal
        await evaluate(r"""(() => {
            window.__origFetch174 = window.fetch;
            window.fetch = async (url, opts = {}) => {
                if (String(url).includes('/delete-preview')) {
                    return new Response(JSON.stringify({ success: true, requires_reversal_choice: true, target_rows: [], preview_hash: 'p174' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetch174(url, opts);
            };
        })()""")
        await click_el('#cash-table button[data-action=delete]')
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-reversal-wrap').hidden && !document.getElementById('delete-preview-card').hidden")
        sel_width_check = await evaluate("""(() => {
            const s = document.getElementById('delete-reversal-action').getBoundingClientRect().width;
            const c = document.getElementById('delete-preview-card').getBoundingClientRect().width;
            return { s: Math.round(s), c: Math.round(c) };
        })()""")
        assert abs(sel_width_check['s'] - sel_width_check['c']) <= 2, sel_width_check
        await press_key('Escape', 'Escape', 27)
        await wait("!document.getElementById('delete-confirm-dialog').open")
        await evaluate("window.fetch = window.__origFetch174")

    harness.run_chrome_flow(tmp_path / 'chrome-174', flow)


def test_design_md_and_agents_reference():
    import hashlib

    design_path = ROOT / 'DESIGN.md'
    assert design_path.is_file(), 'DESIGN.md must exist at repository root'
    digest = hashlib.sha256(design_path.read_bytes()).hexdigest()
    assert digest == '631ab9081b2a0b10f1a8334ef53ee63fa6d09af27516ec4ae716449a504d3c36', digest
    agents_text = (ROOT / 'AGENTS.md').read_text(encoding='utf-8')
    assert '[DESIGN.md](DESIGN.md)' in agents_text and 'Mino Web' in agents_text


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_typography_and_spacing_audit_chrome(tmp_path, monkeypatch):
    """Verify typography rules (NBSP, text-autospace, text-wrap: balance) and spacing audit M1-M8, S1-S7 & 7 baselines."""
    import tests.test_web_login_ui as harness
    orig_make_app = harness._make_app

    def make_audit_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        with sqlite3.connect(settings.operation_state_db_path) as oc:
            oc.execute('DELETE FROM futu_refresh_inbox')
            oc.commit()
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute("DELETE FROM holdings WHERE account='acct_primary'")
            db.execute("DELETE FROM holdings_snapshot WHERE account='acct_primary'")
            db.execute("DELETE FROM cash_flow WHERE account='acct_primary'")
            for rid, broker, aid, name, atype, qty, ccy, avg, src, aclass in (
                ('sa-h1', '平安证券', '600519.SH', '贵州茅台', 'a_stock', '1300', 'CNY', '1339.9638', 'manual', '中国资产'),
                ('sa-h2', '中金财富', '600519.SH', '贵州茅台', 'a_stock', '200', 'CNY', '1450.50', 'manual', '中国资产'),
                ('sa-h3', '富途', 'AAPL.US', 'Apple Inc.', 'us_stock', '100', 'USD', '185.25', 'futu_sync', '美国资产'),
            ):
                db.execute(
                    "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,avg_cost,data_source,row_version,asset_class,created_at_utc,updated_at_utc) VALUES (?,'acct_primary',?,?,?,?,?,?,?, ?,1,?,'2026-12-18T00:00:00Z','2026-12-18T00:00:00Z')",
                    (rid, broker, aid, name, atype, qty, ccy, avg, src, aclass),
                )
            for rid, day, aid, name, broker, qty, ccy, price, mv in (
                ('sa-s1', '2026-12-18', '600519.SH', '贵州茅台', '平安证券', '1300', 'CNY', '1535.84', '1996592.00'),
                ('sa-s2', '2026-12-18', '600519.SH', '贵州茅台', '中金财富', '200', 'CNY', '1535.84', '307168.00'),
                ('sa-s3', '2026-12-18', 'AAPL.US', 'Apple Inc.', '富途', '100', 'USD', '240.00', '174000.00'),
                ('sa-s4', '2026-12-16', '600519.SH', '贵州茅台', '平安证券', '1300', 'CNY', '1520.00', '1976000.00'),
            ):
                db.execute(
                    "INSERT INTO holdings_snapshot(record_id,as_of,account,asset_id,asset_name,broker,quantity,currency,price,cny_price,market_value_cny,dedup_key,created_at_utc) VALUES (?,?,'acct_primary',?,?,?,?,?,?,?, ?,?,'2026-12-18T08:00:00Z')",
                    (rid, day, aid, name, broker, qty, ccy, price, price, mv, rid),
                )
            for rid, dt, amt, ccy, fx, cny_amt, broker, ftype, remark in (
                ('sa-cf1', '2026-12-18', '50000.00', 'CNY', '1.0000', '50000.00', '平安证券', 'DEPOSIT', '平安入金'),
                ('sa-cf2', '2026-11-10', '-20000.00', 'CNY', '1.0000', '-20000.00', '平安证券', 'WITHDRAW', '平安出金'),
            ):
                db.execute(
                    "INSERT INTO cash_flow(record_id,account,flow_date,amount,currency,exchange_rate,cny_amount,broker,flow_type,remark,created_at_utc,updated_at_utc) VALUES (?,'acct_primary',?,?,?,?,?,?,?,?,'2026-12-18T00:00:00Z','2026-12-18T00:00:00Z')",
                    (rid, dt, amt, ccy, fx, cny_amt, broker, ftype, remark),
                )
            db.commit()
        q_file = settings.data_dir / 'quality' / 'status.v1.json'
        q_payload = json.loads(q_file.read_text(encoding='utf-8'))
        q_payload['datasets'][0]['status'] = 'degraded'
        q_file.write_text(json.dumps(q_payload), encoding='utf-8')
        with sqlite3.connect(settings.effects_db_path) as edb:
            edb.execute('''CREATE TABLE cash_flow_effects(
                record_id TEXT, effect_id TEXT, account TEXT, effect_kind TEXT,
                state TEXT, mode TEXT, version INTEGER, target_source TEXT,
                source_json TEXT, before_json TEXT, targets_json TEXT,
                confirmation_json TEXT, last_error TEXT, updated_at TEXT)''')
            edb.executemany('INSERT INTO cash_flow_effects VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', [
                ('sa-del', 'sa-eff-del-1', 'acct_primary', 'cash_flow', 'superseded', 'apply', 1, None,
                 json.dumps({'account': 'acct_primary', 'broker': '平安证券', 'currency': 'CNY', 'flow_date': '2026-10-08', 'signed_amount': '35000.00', 'remark': '已删流水'}),
                 None, None, '{}', None, '2026-12-18T08:00:00'),
                ('sa-del', 'sa-eff-del-2', 'acct_primary', 'cash_flow', 'pending', 'record_only', 2, None,
                 json.dumps({'account': 'acct_primary', 'broker': '平安证券', 'currency': 'CNY', 'flow_date': '2026-10-08', 'signed_amount': '0.00', 'deleted': True, 'remark': '已删流水'}),
                 None, None, '{}', None, '2026-12-18T08:05:00'),
                ('sa-cf1', 'sa-eff-1', 'acct_primary', 'cash_flow', 'pending', 'apply', 1, None,
                 json.dumps({'account': 'acct_primary', 'broker': '平安证券', 'currency': 'CNY', 'flow_date': '2026-12-18', 'signed_amount': '50000.00', 'remark': '平安入金'}),
                 None, None, '{}', None, '2026-12-18T08:10:00'),
            ])
            edb.commit()
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_audit_app)

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
        await wait("document.querySelectorAll('#kpi-grid .kpi').length === 8 && !document.getElementById('quality-banner').hidden && !document.getElementById('overview-nav-blocker').hidden")

        # Typography + Desktop Overview M3, M5, S1, S2, S4 + Baselines #1, #2
        ov = await evaluate("""(() => {
            const rect = sel => document.querySelector(sel).getBoundingClientRect();
            const wc = rect('.workspace-container');
            const chev = rect('#investment-account-trigger svg');
            const qb = rect('#quality-banner');
            const qba = rect('#quality-banner-detail');
            const nb = rect('#overview-nav-blocker');
            const covEl = document.getElementById('overview-nav-coverage-alert');
            const covVisible = Boolean(covEl && !covEl.hidden);
            const cov = covVisible ? covEl.getBoundingClientRect() : null;
            const lastAlert = covVisible ? cov : nb;
            const kpi = rect('#kpi-grid');
            const brand = rect('.sidebar .brand-inline');
            const h1 = rect('#workspace-title');
            const sidebar = rect('.sidebar');
            const userLbl = rect('#current-username');
            const gearSvg = rect('#account-menu-btn svg');
            const linkBtn = rect('#alloc-go-holdings');
            const allocCard = document.getElementById('holdings-allocation').closest('.alloc-card').getBoundingClientRect();
            return {
                overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                textAutospace: getComputedStyle(document.body).textAutospace,
                h1Wrap: getComputedStyle(document.getElementById('workspace-title')).textWrap,
                brandCenterY: brand.top + brand.height / 2,
                h1CenterY: h1.top + h1.height / 2,
                userLeft: userLbl.left,
                gearRightGap: sidebar.right - gearSvg.right,
                acctChevInset: Math.abs(wc.right - chev.right),
                alertActionRightGap: qb.right - qba.right,
                dualAlertGap: Math.round(nb.top - qb.bottom),
                blockerToCovGap: covVisible ? Math.round(cov.top - nb.bottom) : 8,
                blockerToKpiGap: Math.round(kpi.top - lastAlert.bottom),
                allocLinkRightInset: Math.round(allocCard.right - linkBtn.right),
                blockerHasNbsp: document.getElementById('overview-nav-blocker-text').textContent.includes('\u00a0'),
            };
        })()""")
        assert ov['overflowX'] == 0, ov
        assert ov['textAutospace'] == 'normal' and ov['h1Wrap'] == 'balance', ov
        assert abs(ov['brandCenterY'] - 50) <= 1.0 and abs(ov['h1CenterY'] - 50) <= 1.0, ov
        assert abs(ov['userLeft'] - ov['gearRightGap']) <= 1.5, ov
        assert ov['acctChevInset'] <= 1.5, ov
        assert ov['alertActionRightGap'] <= 9.0, ov
        assert ov['dualAlertGap'] == 8 and ov['blockerToCovGap'] == 8 and ov['blockerToKpiGap'] == 20, ov
        assert ov['allocLinkRightInset'] <= 20 and ov['blockerHasNbsp'], ov

        # F1: Alert stack (quality -> refresh -> nav-blocker [-> nav-coverage]) stays 8px / 8px / [8px /] 20px on desktop
        triple_desk = await evaluate("""(() => {
            const rn = document.getElementById('refresh-notice');
            rn.textContent = '富途最近刷新未完成，系统将自动重试。';
            rn.hidden = false;
            const qb = document.getElementById('quality-banner').getBoundingClientRect();
            const rr = rn.getBoundingClientRect();
            const nb = document.getElementById('overview-nav-blocker').getBoundingClientRect();
            const covEl = document.getElementById('overview-nav-coverage-alert');
            const covVisible = Boolean(covEl && !covEl.hidden);
            const cov = covVisible ? covEl.getBoundingClientRect() : null;
            const lastAlert = covVisible ? cov : nb;
            const kpi = document.getElementById('kpi-grid').getBoundingClientRect();
            const out = {
                qbToRn: Math.round(rr.top - qb.bottom),
                rnToNb: Math.round(nb.top - rr.bottom),
                nbToCov: covVisible ? Math.round(cov.top - nb.bottom) : 8,
                nbToKpi: Math.round(kpi.top - lastAlert.bottom),
            };
            rn.hidden = true;
            rn.textContent = '';
            return out;
        })()""")
        assert triple_desk == {'qbToRn': 8, 'rnToNb': 8, 'nbToCov': 8, 'nbToKpi': 20}, triple_desk

        # M1 + S5: Asset Detail Drawer close alignment & multi-broker subheading spacing
        await evaluate("document.querySelector('#holdings-allocation .row-title-btn').click()")
        await wait("document.getElementById('asset-detail-dialog').open")
        ad = await evaluate("""(() => {
            const dlg = document.getElementById('asset-detail-dialog').getBoundingClientRect();
            const title = document.getElementById('asset-detail-title').getBoundingClientRect();
            const btn = document.querySelector('#asset-detail-dialog .modal-close-btn');
            const br = btn.getBoundingClientRect();
            const svg = btn.querySelector('svg').getBoundingClientRect();
            const sec = document.querySelector('#asset-detail-body .detail-section-title').getBoundingClientRect();
            const kv = document.querySelector('#asset-detail-body .kv-list').getBoundingClientRect();
            const tbl = document.querySelector('#asset-detail-body .drawer-table-wrap').getBoundingClientRect();
            return {
                titleLeft: Math.round(title.left - dlg.left),
                closeSvgRight: Math.round(dlg.right - svg.right),
                btnW: Math.round(br.width),
                btnH: Math.round(br.height),
                secAbove: Math.round(sec.top - kv.bottom),
                secBelow: Math.round(tbl.top - sec.bottom),
            };
        })()""")
        assert abs(ad['titleLeft'] - ad['closeSvgRight']) <= 2 and ad['btnW'] == 36 and ad['btnH'] == 36, ad
        assert ad['secAbove'] >= 20 and ad['secBelow'] <= 10, ad
        await evaluate("document.getElementById('asset-detail-dialog').close()")

        # S3: History drawer .date-link-btn aligns with header & plain date
        await evaluate("document.getElementById('history-btn').click()")
        await wait("document.getElementById('history-dialog').open")
        hd = await evaluate("""(() => {
            const rLeft = el => { const r = document.createRange(); r.selectNodeContents(el); return Math.round(r.getBoundingClientRect().left); };
            const th0 = document.querySelector('#history-table thead th:first-child');
            const btn0 = document.querySelector('#history-table tbody .date-link-btn');
            const plain = [...document.querySelectorAll('#history-table tbody td:first-child')].find(td => !td.querySelector('button'));
            return { th: rLeft(th0), btn: rLeft(btn0), plain: rLeft(plain) };
        })()""")
        assert hd['th'] == hd['btn'] == hd['plain'], hd
        await evaluate("document.getElementById('history-dialog').close()")

        # M4, M6, S6, S7 + M1 single-line drawer: Holdings view
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("!document.getElementById('holdings-view').hidden && document.querySelectorAll('#holdings-table tbody tr').length > 0")
        hl = await evaluate("""(() => {
            const card = document.getElementById('holdings-table-card').getBoundingClientRect();
            const th0 = document.querySelector('#holdings-table thead th:first-child');
            const thLast = document.querySelector('#holdings-table thead th:last-child');
            const grps = document.querySelectorAll('#holdings-table tr.group-total td');
            const delBtn = document.querySelector('#holdings-table .row-icon-btn.is-danger');
            const delSvg = delBtn.querySelector('svg').getBoundingClientRect();
            const search = document.querySelector('.toolbar-search').getBoundingClientRect();
            const zero = document.getElementById('holding-zero-wrap').getBoundingClientRect();
            const addBtn = document.getElementById('holding-add-btn').getBoundingClientRect();
            const priceText = document.querySelector('#holdings-table tbody td[data-col=price]').textContent;
            return {
                overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                th0PadL: getComputedStyle(th0).paddingLeft,
                thLastPadR: getComputedStyle(thLast).paddingRight,
                grpPadL: getComputedStyle(grps[0]).paddingLeft,
                grp2PadTop: getComputedStyle(grps[1]).paddingTop,
                grp2PadBot: getComputedStyle(grps[1]).paddingBottom,
                delBtnW: Math.round(delBtn.getBoundingClientRect().width),
                delBtnH: Math.round(delBtn.getBoundingClientRect().height),
                delSvgRight: Math.round(card.right - delSvg.right),
                searchToZero: Math.round(zero.left - search.right),
                zeroToAdd: Math.round(addBtn.left - zero.right),
                priceText,
            };
        })()""")
        assert hl['overflowX'] == 0 and hl['th0PadL'] == '24px' and hl['thLastPadR'] == '24px' and hl['grpPadL'] == '24px', hl
        assert hl['grp2PadTop'] == '10px' and hl['grp2PadBot'] == '6px', hl
        assert hl['delBtnW'] == 32 and hl['delBtnH'] == 32 and abs(hl['delSvgRight'] - 24) <= 2, hl
        assert hl['searchToZero'] <= 16 and hl['zeroToAdd'] >= 100, hl
        assert hl['priceText'] == '1,535.84\u00a0CNY', hl

        # F3: Live merged multi-broker asset detail displays real avg_cost with NBSP (1,339.9638\u00a0CNY)
        await evaluate("document.querySelector('#holdings-view-switch [data-holdings-view=merged]').click()")
        await wait("[...document.querySelectorAll('#holdings-table tbody .row-title-btn')].some(b => b.textContent.includes('贵州茅台'))")
        await evaluate("[...document.querySelectorAll('#holdings-table tbody .row-title-btn')].find(b => b.textContent.includes('贵州茅台')).click()")
        await wait("document.getElementById('asset-detail-dialog').open && document.querySelectorAll('#asset-detail-body tbody td:nth-child(3)').length >= 2")
        detail_costs = await evaluate("[...document.querySelectorAll('#asset-detail-body tbody td:nth-child(3)')].map(td => td.textContent)")
        assert any('1,339.9638\u00a0CNY' in t for t in detail_costs) and all(' CNY' not in t for t in detail_costs), detail_costs
        await evaluate("document.getElementById('asset-detail-dialog').close(); document.querySelector('#holdings-view-switch [data-holdings-view=broker]').click()")
        await wait("document.querySelector('#holdings-table tbody tr.group-total') !== null")

        # Single-line holding drawer M1 + triggered p[role=alert] text-wrap: balance + raw input unaffected by NBSP
        await evaluate("document.getElementById('holding-add-btn').click()")
        await wait("document.getElementById('holding-drawer').open")
        await evaluate("document.getElementById('holding-form').requestSubmit()")
        await wait("!document.getElementById('holding-drawer-notice').hidden")
        hdr = await evaluate("""(() => {
            const head = document.querySelector('#holding-drawer .drawer-head').getBoundingClientRect();
            const btn = document.querySelector('#holding-drawer .modal-close-btn');
            const br = btn.getBoundingClientRect();
            const notice = document.getElementById('holding-drawer-notice');
            return {
                headH: Math.round(head.height),
                btnW: Math.round(br.width),
                btnH: Math.round(br.height),
                titleWrap: getComputedStyle(document.getElementById('holding-drawer-title')).textWrap,
                alertWrap: getComputedStyle(notice).textWrap,
            };
        })()""")
        assert hdr['headH'] <= 66 and hdr['btnW'] == 36 and hdr['btnH'] == 36 and hdr['titleWrap'] == 'balance' and hdr['alertWrap'] == 'balance', hdr
        await evaluate("document.getElementById('holding-drawer').close()")

        # Edit existing manual holding: verify raw numeric inputs contain zero NBSP
        await evaluate("document.querySelector('#holdings-table .row-icon-btn[data-action=edit]').click()")
        await wait("document.getElementById('holding-drawer').open")
        edit_vals = await evaluate("""({
            qty: document.getElementById('holding-quantity').value,
            avg: document.getElementById('holding-avg-cost').value,
        })""")
        assert edit_vals['qty'] == '1300' and edit_vals['avg'] == '1339.9638' and '\u00a0' not in edit_vals['qty'] + edit_vals['avg'], edit_vals
        await evaluate("document.getElementById('holding-drawer').close()")

        # M2, M4, M5, M6, S7: Cashflows view & centered modals
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("!document.getElementById('cash-view').hidden && document.querySelectorAll('#cash-table tbody tr').length > 0")
        cf = await evaluate("""(() => {
            const row0 = document.querySelector('#cash-table tbody tr:first-child');
            const th0 = document.querySelector('#cash-table thead th:first-child');
            const amtText = row0.cells[3].textContent;
            const subText = document.querySelectorAll('#cash-summary .cash-stat-sub')[1].textContent;
            return {
                th0PadL: getComputedStyle(th0).paddingLeft,
                rowH: Math.round(row0.getBoundingClientRect().height),
                amtText,
                subHasNbsp: subText.includes('\u00a0'),
            };
        })()""")
        assert cf['th0PadL'] == '24px' and cf['rowH'] <= 50 and cf['amtText'] == '50,000.00\u00a0CNY' and cf['subHasNbsp'], cf

        # Edit cash flow: raw amount input stays pure ASCII decimal
        await evaluate("document.querySelector('#cash-table .row-icon-btn[data-action=edit]').click()")
        await wait("document.getElementById('cash-drawer').open")
        cash_raw_amt = await evaluate("document.getElementById('cash-amount').value")
        assert cash_raw_amt == '50000.00' and '\u00a0' not in cash_raw_amt, cash_raw_amt
        await evaluate("document.getElementById('cash-drawer').close()")

        # M2: Delete & Effect modals carry .modal-title (16px/24px), balanced 4-side padding, NBSP summaries
        for trigger_js, dlg_id, title_id, summary_id in (
            ("document.querySelector('#cash-table .row-icon-btn.is-danger').click()", 'delete-confirm-dialog', 'delete-confirm-title', 'cash-delete-summary'),
            ("document.querySelector('.cash-pending-bar .alert-bar-action:not(:disabled)').click()", 'effect-confirm-dialog', 'effect-confirm-title', 'effect-summary'),
        ):
            await evaluate(trigger_js)
            await wait(f"document.getElementById('{dlg_id}').open")
            md = await evaluate(f"""(() => {{
                const dlg = document.getElementById('{dlg_id}');
                const dr = dlg.getBoundingClientRect();
                const t = document.getElementById('{title_id}');
                const tr = t.getBoundingClientRect();
                const btn = dlg.querySelector('.modal-close-btn');
                const br = btn.getBoundingClientRect();
                const acts = dlg.querySelector('.modal-actions').getBoundingClientRect();
                const sumTxt = document.getElementById('{summary_id}').textContent;
                return {{
                    hasCls: t.classList.contains('modal-title'),
                    fs: getComputedStyle(t).fontSize,
                    lh: getComputedStyle(t).lineHeight,
                    wrap: getComputedStyle(t).textWrap,
                    topGap: Math.round(tr.top - dr.top),
                    leftGap: Math.round(tr.left - dr.left),
                    botGap: Math.round(dr.bottom - acts.bottom),
                    closeRight: Math.round(dr.right - btn.querySelector('svg').getBoundingClientRect().right),
                    btnW: Math.round(br.width),
                    btnH: Math.round(br.height),
                    sumTxt,
                }};
            }})()""")
            assert md['hasCls'] and md['fs'] == '16px' and md['lh'] == '24px' and md['wrap'] == 'balance', md
            assert abs(md['leftGap'] - md['closeRight']) <= 2 and abs(md['leftGap'] - md['botGap']) <= 2 and md['topGap'] <= 24, md
            assert md['btnW'] == 36 and md['btnH'] == 36 and '\u00a0CNY' in md['sumTxt'], md
            await evaluate(f"document.getElementById('{dlg_id}').close()")

        # B3: Multi-leg operation_legs summary uses NBSP between currency and delta
        await evaluate(r"""(() => {
            window.__origFetchLeg = window.fetch;
            window.__legReloaded = false;
            window.fetch = async (url, opts = {}) => {
                const resp = await window.__origFetchLeg(url, opts);
                if (String(url).includes('/cash-flows') && (!opts || !opts.method || opts.method === 'GET')) {
                    const data = await resp.json();
                    for (const eff of (data.pending_effects || [])) {
                        eff.operation_legs = [
                            { broker: '平安证券', currency: 'CNY', delta: '-100.00' },
                            { broker: '中金财富', currency: 'USD', delta: '+15.00' },
                        ];
                    }
                    window.__legReloaded = true;
                    return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return resp;
            };
        })()""")
        await evaluate("document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("window.__legReloaded && document.querySelectorAll('.cash-pending-bar .alert-bar-action:not(:disabled)').length > 0")
        await evaluate("document.querySelector('.cash-pending-bar .alert-bar-action:not(:disabled)').click()")
        await wait("document.getElementById('effect-confirm-dialog').open && document.getElementById('effect-summary').textContent.includes('USD')")
        leg_summary = await evaluate("document.getElementById('effect-summary').textContent")
        assert 'CNY\u00a0-100.00' in leg_summary and 'USD\u00a0+15.00' in leg_summary, leg_summary
        assert 'CNY -100.00' not in leg_summary and 'USD +15.00' not in leg_summary, leg_summary
        await evaluate("document.getElementById('effect-confirm-dialog').close(); window.fetch = window.__origFetchLeg")

        # F1/F2: All short hint spans use text-wrap: balance (without breaking nowrap on action buttons or .nowrap-phrase)
        await evaluate("document.getElementById('history-btn').click()")
        await wait("document.getElementById('history-dialog').open && !document.getElementById('history-gap-banner').hidden")
        hist_gap_wrap = await evaluate("getComputedStyle(document.querySelector('#history-gap-banner > span')).textWrap")
        await evaluate("document.getElementById('history-dialog').close()")
        hint_wraps = await evaluate("""(() => {
            const np = document.querySelector('.nowrap-phrase');
            return {
                qBanner: getComputedStyle(document.getElementById('quality-banner-text')).textWrap,
                blocker: getComputedStyle(document.getElementById('overview-nav-blocker-text')).textWrap,
                histHint: getComputedStyle(document.getElementById('historical-notice-text')).textWrap,
                chartReadoutNote: getComputedStyle(document.querySelector('.chart-readout-note')).textWrap,
                chartHint: getComputedStyle(document.querySelector('.chart-legend-hint')).textWrap,
                holdingsContext: getComputedStyle(document.getElementById('holdings-context')).textWrap,
                kpiSub: getComputedStyle(document.querySelector('.kpi-sub')).textWrap,
                actionNoWrap: getComputedStyle(document.getElementById('quality-banner-detail')).whiteSpace,
                nowrapPhraseExists: Boolean(np),
                nowrapPhrase: np ? getComputedStyle(np).whiteSpace : null,
            };
        })()""")
        assert hist_gap_wrap == 'balance', hist_gap_wrap
        assert hint_wraps == {
            'qBanner': 'balance',
            'blocker': 'balance',
            'histHint': 'balance',
            'chartReadoutNote': 'balance',
            'chartHint': 'balance',
            'holdingsContext': 'balance',
            'kpiSub': 'balance',
            'actionNoWrap': 'nowrap',
            'nowrapPhraseExists': True,
            'nowrapPhrase': 'nowrap',
        }, hint_wraps

        # Baseline #3 + F4/F5: 1180px Icon Rail centered at x=32px + coarse-pointer brand target >=44x44 & dual alloc header alignment
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await send('Emulation.setDeviceMetricsOverride', {'width': 1180, 'height': 820, 'deviceScaleFactor': 1, 'mobile': False})
        rail = await evaluate("""(() => {
            const m = document.querySelector('.sidebar .brand-mark').getBoundingClientRect();
            const g = document.querySelector('#account-menu-btn svg').getBoundingClientRect();
            return { overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth), logoX: m.left + m.width / 2, gearX: g.left + g.width / 2 };
        })()""")
        assert rail['overflowX'] == 0 and abs(rail['logoX'] - 32) <= 1.0 and abs(rail['gearX'] - 32) <= 1.0, rail
        await send('Emulation.setDeviceMetricsOverride', {'width': 1180, 'height': 820, 'deviceScaleFactor': 1, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        coarse_pc = await evaluate("""(() => {
            const b = document.getElementById('brand-home-link').getBoundingClientRect();
            const ths = [...document.querySelectorAll('.alloc-card thead')].map(t => Math.round(t.getBoundingClientRect().top));
            return { brandW: Math.round(b.width), brandH: Math.round(b.height), allocTheadTops: ths };
        })()""")
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        assert coarse_pc['brandW'] >= 44 and coarse_pc['brandH'] >= 44, coarse_pc
        assert len(coarse_pc['allocTheadTops']) == 2 and abs(coarse_pc['allocTheadTops'][0] - coarse_pc['allocTheadTops'][1]) <= 1, coarse_pc

        # M7 + M8: Tablet 820px (.sr-only hides sync-time + 16px symmetric topbar) & F1 legal 64-char long account name at 820px (fine & coarse) and 390px (coarse)
        await send('Emulation.setDeviceMetricsOverride', {'width': 820, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        tab = await evaluate("""(() => {
            const m = document.querySelector('.sidebar .brand-mark').getBoundingClientRect();
            const g = document.querySelector('#account-menu-btn svg').getBoundingClientRect();
            const sync = document.getElementById('sync-time').getBoundingClientRect();
            return { overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth), logoL: Math.round(m.left), gearR: Math.round(innerWidth - g.right), syncH: Math.round(sync.height) };
        })()""")
        assert tab['overflowX'] == 0 and tab['logoL'] == 16 and tab['gearR'] == 16 and tab['syncH'] <= 1, tab

        # F1 + N1: Verify legal 64-char Chinese display_name (real option + trigger) never causes horizontal overflow, overlap, or clipped dropdown menu at 820px (fine/coarse) & 390px (coarse)
        orig_acct_label = await evaluate("document.querySelector('#investment-account option:checked').textContent")
        long_legal_name = '长期配置主力账户' * 8
        await evaluate(f"""(() => {{
            const opt = document.querySelector('#investment-account option:checked');
            if (opt) opt.textContent = {long_legal_name!r};
            const val = document.querySelector('.ws-account-wrap .mino-select-value');
            if (val) val.textContent = {long_legal_name!r};
            const menuOpt = document.querySelector('.ws-account-wrap .mino-select-option[aria-selected="true"] .mino-select-opt-label');
            if (menuOpt) menuOpt.textContent = {long_legal_name!r};
        }})()""")
        for vw, vh, coarse in ((820, 900, False), (820, 900, True), (390, 844, True)):
            await send('Emulation.setTouchEmulationEnabled', {'enabled': coarse})
            await send('Emulation.setDeviceMetricsOverride', {'width': vw, 'height': vh, 'deviceScaleFactor': 1, 'mobile': coarse})
            await evaluate("document.getElementById('investment-account-trigger').click()")
            await wait("!document.querySelector('.ws-account-wrap .mino-select-menu').hidden")
            long_chk = await evaluate("""(() => {
                const wc = document.querySelector('.workspace-container').getBoundingClientRect();
                const tg = document.querySelector('.ws-title-group').getBoundingClientRect();
                const aw = document.querySelector('.ws-account-wrap').getBoundingClientRect();
                const trig = document.getElementById('investment-account-trigger').getBoundingClientRect();
                const chev = document.querySelector('#investment-account-trigger svg').getBoundingClientRect();
                const menuEl = document.querySelector('.ws-account-wrap .mino-select-menu');
                const menu = menuEl.getBoundingClientRect();
                const optRect = document.querySelector('.ws-account-wrap .mino-select-option[aria-selected="true"]').getBoundingClientRect();
                return {
                    overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                    titleWidth: Math.round(tg.width),
                    noOverlap: tg.right <= aw.left + 1.0,
                    trigRightInVp: trig.right <= innerWidth + 0.5,
                    chevRightDiff: +(wc.right - chev.right).toFixed(1),
                    menuLeftInVp: menu.left >= 0,
                    menuRightDiff: +(wc.right - menu.right).toFixed(1),
                    menuNoOverflow: menuEl.scrollWidth <= menuEl.clientWidth + 1,
                    optInsideMenu: optRect.right <= menu.right + 0.5,
                    trigH: Math.round(trig.height),
                };
            })()""")
            await evaluate("document.getElementById('investment-account-trigger').click()")
            assert long_chk['overflowX'] == 0 and long_chk['titleWidth'] >= 100 and long_chk['noOverlap'], (vw, coarse, long_chk)
            assert long_chk['trigRightInVp'] and abs(long_chk['chevRightDiff']) <= 1.5, (vw, coarse, long_chk)
            assert long_chk['menuLeftInVp'] and abs(long_chk['menuRightDiff']) <= 1.5 and long_chk['menuNoOverflow'] and long_chk['optInsideMenu'], (vw, coarse, long_chk)
            assert long_chk['trigH'] >= (44 if coarse else 36), (vw, coarse, long_chk)
        await evaluate(f"""(() => {{
            const opt = document.querySelector('#investment-account option:checked');
            if (opt) opt.textContent = {orig_acct_label!r};
            const val = document.querySelector('.ws-account-wrap .mino-select-value');
            if (val) val.textContent = {orig_acct_label!r};
            const menuOpt = document.querySelector('.ws-account-wrap .mino-select-option[aria-selected="true"] .mino-select-opt-label');
            if (menuOpt) menuOpt.textContent = {orig_acct_label!r};
        }})()""")

        # M7 + M8: Mobile 390px & 320px hierarchy + symmetric 12px topbar + >=44px touch targets + zero overflow
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        for w, h in ((390, 844), (320, 568)):
            await send('Emulation.setDeviceMetricsOverride', {'width': w, 'height': h, 'deviceScaleFactor': 1, 'mobile': True})
            await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
            mob_ov = await evaluate("""(() => {
                const m = document.querySelector('.sidebar .brand-mark').getBoundingClientRect();
                const g = document.querySelector('#account-menu-btn svg').getBoundingClientRect();
                const sync = document.getElementById('sync-time').getBoundingClientRect();
                const topRow = document.querySelector('.ws-top-row').getBoundingClientRect();
                const qb = document.getElementById('quality-banner').getBoundingClientRect();
                const nb = document.getElementById('overview-nav-blocker').getBoundingClientRect();
                const covEl = document.getElementById('overview-nav-coverage-alert');
                const covVisible = Boolean(covEl && !covEl.hidden);
                const cov = covVisible ? covEl.getBoundingClientRect() : null;
                const lastAlert = covVisible ? cov : nb;
                const kpi = document.getElementById('kpi-grid').getBoundingClientRect();
                const allocCards = [...document.querySelectorAll('.allocation-grid .alloc-card')].map(c => c.getBoundingClientRect());
                const chartHead = document.querySelector('.chart-card .section-head');
                const qAnchor = document.querySelector('.quality-anchor');
                const badTouch = [...document.querySelectorAll('a,button,select,input')]
                    .filter(e => e.getClientRects().length && !e.closest('dialog') && e.type !== 'checkbox')
                    .filter(e => e.getBoundingClientRect().height < 44).length;
                return {
                    overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                    logoL: Math.round(m.left),
                    gearR: Math.round(innerWidth - g.right),
                    syncH: Math.round(sync.height),
                    topToQb: Math.round(qb.top - topRow.bottom),
                    qbToNb: Math.round(nb.top - qb.bottom),
                    nbToCov: covVisible ? Math.round(cov.top - nb.bottom) : 8,
                    nbToKpi: Math.round(kpi.top - lastAlert.bottom),
                    allocGap: allocCards.length >= 2 ? Math.round(allocCards[1].top - allocCards[0].bottom) : null,
                    chartHeadPadTop: getComputedStyle(chartHead).paddingTop,
                    qAnchorGap: parseInt(getComputedStyle(qAnchor).gap, 10),
                    badTouch,
                };
            })()""")
            assert mob_ov['overflowX'] == 0 and mob_ov['logoL'] == 12 and mob_ov['gearR'] == 12 and mob_ov['syncH'] <= 1 and mob_ov['badTouch'] == 0, (w, mob_ov)
            assert mob_ov['topToQb'] == 8 and mob_ov['qbToNb'] == 8 and mob_ov['nbToCov'] == 8 and mob_ov['nbToKpi'] == 12, (w, mob_ov)
            triple_mob = await evaluate("""(() => {
                const rn = document.getElementById('refresh-notice');
                rn.textContent = '富途最近刷新未完成，系统将自动重试。';
                rn.hidden = false;
                const qb = document.getElementById('quality-banner').getBoundingClientRect();
                const rr = rn.getBoundingClientRect();
                const nb = document.getElementById('overview-nav-blocker').getBoundingClientRect();
                const covEl = document.getElementById('overview-nav-coverage-alert');
                const covVisible = Boolean(covEl && !covEl.hidden);
                const cov = covVisible ? covEl.getBoundingClientRect() : null;
                const lastAlert = covVisible ? cov : nb;
                const kpi = document.getElementById('kpi-grid').getBoundingClientRect();
                const out = {
                    qbToRn: Math.round(rr.top - qb.bottom),
                    rnToNb: Math.round(nb.top - rr.bottom),
                    nbToCov: covVisible ? Math.round(cov.top - nb.bottom) : 8,
                    nbToKpi: Math.round(kpi.top - lastAlert.bottom),
                };
                rn.hidden = true;
                rn.textContent = '';
                return out;
            })()""")
            assert triple_mob == {'qbToRn': 8, 'rnToNb': 8, 'nbToCov': 8, 'nbToKpi': 12}, (w, triple_mob)
            assert mob_ov['allocGap'] == 12 and mob_ov['chartHeadPadTop'] == '12px' and mob_ov['qAnchorGap'] == 8, (w, mob_ov)

            # B1 + F1: First holding market value visible above the fold at zero scroll (with degraded quality alert, AND with simultaneous #refresh-notice)
            await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
            await wait("!document.getElementById('holdings-view').hidden && document.querySelectorAll('#holdings-table tbody tr').length > 0")
            await evaluate("window.scrollTo(0, 0); document.getElementById('holdings-table-card').scrollLeft = 0;")
            mob_hl = await evaluate("""(() => {
                const card = document.getElementById('holdings-table-card');
                const cardRect = card.getBoundingClientRect();
                const row = [...document.querySelectorAll('#holdings-table tbody tr')].find(r => !r.classList.contains('group-total'));
                const frozen = row ? row.querySelector('td:first-child') : null;
                const mv = row ? row.querySelector('[data-col=market_value]') : null;
                const r = mv ? mv.getBoundingClientRect() : null;
                const range = document.createRange();
                if (mv) range.selectNodeContents(mv);
                const tr = mv ? range.getBoundingClientRect() : null;
                const midY = tr ? tr.top + tr.height / 2 : 0;
                const hitsMv = x => {
                    const hit = document.elementFromPoint(x, midY);
                    return Boolean(mv && hit && (hit === mv || mv.contains(hit)));
                };
                const badTouch = [...document.querySelectorAll('a,button,select,input')]
                    .filter(e => e.getClientRects().length && !e.closest('dialog') && e.type !== 'checkbox')
                    .filter(e => e.getBoundingClientRect().height < 44 || e.getBoundingClientRect().width < 44).length;
                return {
                    overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                    scrollY: window.scrollY,
                    tableScrollL: card.scrollLeft,
                    firstMvVisible: Boolean(
                        tr && frozen
                        && tr.top >= Math.max(0, cardRect.top)
                        && tr.bottom <= Math.min(innerHeight, cardRect.bottom)
                        && tr.left >= frozen.getBoundingClientRect().right - 0.5
                        && tr.right <= Math.min(innerWidth, cardRect.right)
                    ),
                    unobscured: Boolean(tr && hitsMv(tr.left + 1) && hitsMv(tr.left + tr.width / 2) && hitsMv(tr.right - 1)),
                    firstMvTextBottom: tr ? +tr.bottom.toFixed(1) : null,
                    firstMvCellBottom: r ? +r.bottom.toFixed(1) : null,
                    rightGroupGap: getComputedStyle(document.querySelector('.holdings-toolbar .toolbar-right-group')).gap,
                    viewportH: innerHeight,
                    badTouch,
                };
            })()""")
            assert mob_hl['overflowX'] == 0 and mob_hl['scrollY'] == 0 and mob_hl['tableScrollL'] == 0, (w, h, mob_hl)
            assert mob_hl['rightGroupGap'] == ('8px' if w == 390 else '6px'), (w, mob_hl)
            assert mob_hl['firstMvVisible'] and mob_hl['unobscured'] and mob_hl['badTouch'] == 0, (w, h, mob_hl)

            await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
            await wait("!document.getElementById('cash-view').hidden")
            mob_cf = await evaluate("""(() => {
                const sum = document.getElementById('cash-summary').getBoundingClientRect();
                const tb = document.querySelector('.cash-toolbar').getBoundingClientRect();
                const pend = document.getElementById('cash-pending').getBoundingClientRect();
                const bars = [...document.querySelectorAll('.cash-pending-bar')];
                return {
                    overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                    sumToTb: Math.round(tb.top - sum.bottom),
                    tbToPend: Math.round(pend.top - tb.bottom),
                    stackGap: Math.round(bars[1].getBoundingClientRect().top - bars[0].getBoundingClientRect().bottom),
                    tbGap: parseInt(getComputedStyle(document.querySelector('.cash-toolbar')).gap, 10),
                };
            })()""")
            assert mob_cf['overflowX'] == 0 and mob_cf['sumToTb'] == 12 and mob_cf['tbToPend'] == 12 and mob_cf['tbGap'] == 8 and mob_cf['stackGap'] == 6, (w, mob_cf)

        # B2: History drawer date-link-btn touch target >= 44px under mobile / coarse pointer
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await evaluate("document.getElementById('history-btn').click()")
        await wait("document.getElementById('history-dialog').open")
        hist_touch = await evaluate("""(() => {
            const btns = [...document.querySelectorAll('#history-table tbody .date-link-btn')];
            const colsBtn = document.getElementById('history-cols-toggle');
            return {
                dateHeights: btns.map(b => Math.round(b.getBoundingClientRect().height)),
                colsBtnH: Math.round(colsBtn.getBoundingClientRect().height),
            };
        })()""")
        assert hist_touch['dateHeights'] and all(x >= 44 for x in hist_touch['dateHeights']) and hist_touch['colsBtnH'] >= 44, hist_touch
        await evaluate("document.getElementById('history-dialog').close()")

        # Raw API contract remains pure ASCII (HTTP 200, parsed JSON & raw text both free of U+00A0)
        api_res = await evaluate("fetch('/api/accounts/acct_primary/cash-flows', {credentials:'same-origin'}).then(async r => ({ status: r.status, text: await r.text() }))")
        assert api_res['status'] == 200 and '\u00a0' not in api_res['text'] and '\\u00a0' not in api_res['text'].lower(), api_res
        parsed_api = json.loads(api_res['text'])
        assert '\u00a0' not in json.dumps(parsed_api, ensure_ascii=False)

        # Restore desktop viewport & fine pointer for run_chrome_flow post-flow checks
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})

    harness.run_chrome_flow(tmp_path / 'chrome-audit', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_mobile_320_holdings_first_screen_real_alerts_chrome(tmp_path, monkeypatch):
    """Real business data at 320x568: simultaneous degraded quality, real futu_refresh error, and mixed post-snapshot holding update keep first holding market value visible at zero scroll."""
    import tests.test_web_login_ui as harness
    orig_make_app = harness._make_app

    def make_320_real_app(app_tmp, *, port=8767):
        settings, auth, app = orig_make_app(app_tmp, port=port)
        # Keep real futu_refresh_inbox failure row from seed_portfolio -> real #refresh-notice via showNotice() with alert icon
        q_file = settings.data_dir / 'quality' / 'status.v1.json'
        q_payload = json.loads(q_file.read_text(encoding='utf-8'))
        q_payload['datasets'][0]['status'] = 'degraded'
        q_file.write_text(json.dumps(q_payload), encoding='utf-8')
        # Trigger real mixed post-snapshot holding update (#holdings-update 60-char notice) AND real historyFallback legend on acct_secondary
        with sqlite3.connect(settings.sqlite_db_path) as db:
            db.execute(
                "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,data_source,row_version,asset_class,created_at_utc,updated_at_utc) VALUES ('m320-cash','acct_primary','平安证券','CNY-CASH','人民币现金','cash','150000','CNY','manual',1,'现金','2026-12-18T09:00:00Z','2026-12-18T09:00:00Z')"
            )
            db.execute(
                "INSERT INTO holdings(record_id,account,broker,asset_id,asset_name,asset_type,quantity,currency,data_source,row_version,asset_class,created_at_utc,updated_at_utc) VALUES ('m320-stk','acct_primary','平安证券','600519.SH','贵州茅台','a_stock','100','CNY','manual',1,'中国资产','2026-12-18T09:00:00Z','2026-12-18T09:00:00Z')"
            )
            db.execute("DELETE FROM holdings_snapshot WHERE account='acct_secondary'")
            db.commit()
        return settings, auth, app

    monkeypatch.setattr(harness, '_make_app', make_320_real_app)

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 320, 'height': 568, 'deviceScaleFactor': 1, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
        await wait("!document.getElementById('quality-banner').hidden && !document.getElementById('refresh-notice').hidden")

        # Verify real chart-legend-fallback balance wrap & mobile M7 inner legend/footnote/empty-card spacing on acct_secondary
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("!!document.querySelector('.chart-legend-fallback') && !!document.querySelector('.card-empty')")
        m7_inner = await evaluate("""(() => {
            const fb = document.querySelector('.chart-legend-fallback');
            const items = document.querySelector('.chart-legend-items');
            const foot = document.getElementById('category-footnote');
            const empty = document.querySelector('.card-empty');
            return {
                fbWrap: getComputedStyle(fb).textWrap,
                legendItemsGap: getComputedStyle(items).gap,
                footPadLeft: getComputedStyle(foot).paddingLeft,
                footPadRight: getComputedStyle(foot).paddingRight,
                emptyPad: empty ? getComputedStyle(empty).padding : null,
            };
        })()""")
        assert m7_inner == {
            'fbWrap': 'balance',
            'legendItemsGap': '8px',
            'footPadLeft': '12px',
            'footPadRight': '12px',
            'emptyPad': '12px',
        }, m7_inner

        # Switch back to acct_primary -> Holdings view with ALL THREE real notices active simultaneously
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("!document.getElementById('holdings-view').hidden && !document.getElementById('holdings-update').hidden && document.querySelectorAll('#holdings-table tbody tr').length > 0")
        async def check_320_holdings():
            await evaluate("window.scrollTo(0, 0); document.getElementById('holdings-table-card').scrollLeft = 0;")
            return await evaluate("""(() => {
                const card = document.getElementById('holdings-table-card');
                const cardRect = card.getBoundingClientRect();
                const row = [...document.querySelectorAll('#holdings-table tbody tr')].find(r => !r.classList.contains('group-total'));
                const frozen = row ? row.querySelector('td:first-child') : null;
                const mv = row ? row.querySelector('[data-col=market_value]') : null;
                const range = document.createRange();
                range.selectNodeContents(mv);
                const tr = range.getBoundingClientRect();
                const midY = tr.top + tr.height / 2;
                const hitsMv = x => {
                    const hit = document.elementFromPoint(x, midY);
                    return Boolean(hit && (hit === mv || mv.contains(hit)));
                };
                const rn = document.getElementById('refresh-notice');
                const hu = document.getElementById('holdings-update');
                const mainCs = getComputedStyle(document.querySelector('.business-main'));
                const topCs = getComputedStyle(document.querySelector('.ws-top-row'));
                const tbCs = getComputedStyle(document.querySelector('.holdings-toolbar'));
                const snapBtn = document.getElementById('snapshot-time');
                const selWrap = document.querySelector('.holdings-toolbar .toolbar-select-wrap');
                const wc = document.querySelector('.workspace-container').getBoundingClientRect();
                const acctTrig = document.getElementById('investment-account-trigger');
                const acctChev = acctTrig.querySelector('svg').getBoundingClientRect();
                const badTouch = [...document.querySelectorAll('a,button,select,input')]
                    .filter(e => e.getClientRects().length && !e.closest('dialog') && e.type !== 'checkbox')
                    .filter(e => e.getBoundingClientRect().height < 44 || e.getBoundingClientRect().width < 44).length;
                return {
                    overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                    scrollY: window.scrollY,
                    tableScrollL: card.scrollLeft,
                    mainPadTop: mainCs.paddingTop,
                    topRowGap: topCs.gap,
                    topRowH: Math.round(document.querySelector('.ws-top-row').getBoundingClientRect().height),
                    toolbarGap: tbCs.gap,
                    searchPadLeft: getComputedStyle(document.getElementById('holdings-search')).paddingLeft,
                    searchPlaceholder: document.getElementById('holdings-search').placeholder,
                    searchInnerW: Math.round(document.getElementById('holdings-search').clientWidth - 38),
                    searchPlaceholderFits: (() => {
                        const inp = document.getElementById('holdings-search');
                        const canvas = document.createElement('canvas');
                        const ctx = canvas.getContext('2d');
                        ctx.font = getComputedStyle(inp).font;
                        return ctx.measureText(inp.placeholder).width <= (inp.clientWidth - parseFloat(getComputedStyle(inp).paddingLeft) - parseFloat(getComputedStyle(inp).paddingRight));
                    })(),
                    selectWrapW: Math.round(selWrap.getBoundingClientRect().width),
                    dateClipped: snapBtn.scrollWidth > snapBtn.clientWidth + 1,
                    acctChevRightGap: +(wc.right - acctChev.right).toFixed(1),
                    acctTrigW: Math.round(acctTrig.getBoundingClientRect().width),
                    acctTrigH: Math.round(acctTrig.getBoundingClientRect().height),
                    qbVisible: !document.getElementById('quality-banner').hidden,
                    rnVisible: !rn.hidden && Boolean(rn.querySelector('svg')),
                    rnText: rn.textContent,
                    huVisible: !hu.hidden && hu.textContent.includes('待估值') && hu.textContent.includes('实时余额'),
                    huAboveTable: hu.getBoundingClientRect().bottom <= cardRect.top,
                    huWrap: getComputedStyle(hu).textWrap,
                    thFontSize: parseFloat(getComputedStyle(document.querySelector('#holdings-table thead th')).fontSize),
                    codeFontSize: parseFloat(getComputedStyle(row.querySelector('.asset-secondary')).fontSize),
                    codeLineHeight: parseFloat(getComputedStyle(row.querySelector('.asset-secondary')).lineHeight),
                    dateFontSize: parseFloat(getComputedStyle(snapBtn).fontSize),
                    noticeFontSize: parseFloat(getComputedStyle(hu).fontSize),
                    noticeLineHeight: parseFloat(getComputedStyle(hu).lineHeight),
                    textLeft: +tr.left.toFixed(1),
                    frozenRight: frozen ? +frozen.getBoundingClientRect().right.toFixed(1) : null,
                    textBottom: +tr.bottom.toFixed(1),
                    textRight: +tr.right.toFixed(1),
                    cardRight: +cardRect.right.toFixed(1),
                    viewportH: innerHeight,
                    viewportW: innerWidth,
                    unobscured: hitsMv(tr.left + 1) && hitsMv(tr.left + tr.width / 2) && hitsMv(tr.right - 1),
                    badTouch,
                };
            })()""")

        for label, name_override in (('default', None), ('short-account-name', 'lx'), ('long-account-name', '长期配置主力账户')):
            if name_override is not None:
                await evaluate(f"(() => {{ const v = document.querySelector('.ws-account-wrap .mino-select-value'); if (v) v.textContent = {name_override!r}; }})()")
            res = await check_320_holdings()
            assert res['overflowX'] == 0 and res['scrollY'] == 0 and res['tableScrollL'] == 0 and res['badTouch'] == 0, (label, res)
            assert res['mainPadTop'] == '8px' and res['topRowGap'] == '8px' and res['toolbarGap'] == '6px' and res['searchPadLeft'] == '30px', (label, res)
            assert res['searchPlaceholder'] == '搜索…' and res['searchPlaceholderFits'], (label, res)
            assert res['topRowH'] <= 44 and res['selectWrapW'] >= 96 and not res['dateClipped'], (label, res)
            assert abs(res['acctChevRightGap']) <= 1.0 and res['acctTrigW'] >= 44 and res['acctTrigH'] >= 44, (label, res)
            assert res['qbVisible'] and res['rnVisible'] and res['huVisible'] and res['huAboveTable'] and res['huWrap'] == 'balance', (label, res)
            assert res['thFontSize'] >= 12.0 and res['codeFontSize'] >= 12.0 and res['codeLineHeight'] >= 16.0 and res['dateFontSize'] >= 12.0 and res['noticeFontSize'] >= 12.0 and res['noticeLineHeight'] >= 16.0, (label, res)
            assert res['textLeft'] >= res['frozenRight'] - 0.5 and res['textBottom'] <= res['viewportH'] and res['textRight'] <= min(res['viewportW'], res['cardRight']) and res['unobscured'], (label, res)
            if label in ('short-account-name', 'long-account-name'):
                await evaluate("document.getElementById('investment-account-trigger').click()")
                await wait("!document.querySelector('.ws-account-wrap .mino-select-menu').hidden")
                menu_align = await evaluate("""(() => {
                    const wc = document.querySelector('.workspace-container').getBoundingClientRect();
                    const menu = document.querySelector('.ws-account-wrap .mino-select-menu').getBoundingClientRect();
                    return { menuRightDiff: +(wc.right - menu.right).toFixed(1), overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth) };
                })()""")
                assert abs(menu_align['menuRightDiff']) <= 1.0 and menu_align['overflowX'] == 0, menu_align
                await evaluate("document.getElementById('investment-account-trigger').click()")

        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})

    harness.run_chrome_flow(tmp_path / 'chrome-320-real', flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_scheme_a_a2_narrow_layout_and_plan_b_chrome(tmp_path):
    """Regression: Scheme A unified tokens/weights, 320px chart range single-row,
    320px unbroken negative withdraw, 390/320 cash first-screen currency readability,
    Plan B normal vs preview-blocked single pending, and confirm modal account display."""
    async def flow(send, evaluate, wait):
        # 1. Verify unified Scheme A Light/Dark tokens and strict 400/500/600 weights on 320 & 1440
        for w, h, mob in [(1440, 900, False), (320, 640, True)]:
            for theme, exp_bg in [('light', '#F2F5FA'), ('dark', '#090E17')]:
                await send('Emulation.setDeviceMetricsOverride', {'width': w, 'height': h, 'deviceScaleFactor': 1, 'mobile': mob})
                await send('Emulation.setTouchEmulationEnabled', {'enabled': mob})
                await evaluate(f"document.documentElement.dataset.theme={theme!r};localStorage.setItem('mino_web_theme',{theme!r});window.dispatchEvent(new Event('resize'));")
                await wait("document.querySelectorAll('.kpi').length === 8 && document.querySelectorAll('#chart-ranges button').length === 6")
                audit = await evaluate("""(() => {
                    const cs = getComputedStyle(document.body);
                    const weights = new Set();
                    document.querySelectorAll('body *').forEach(el => {
                        const s = getComputedStyle(el);
                        const r = el.getBoundingClientRect();
                        if (s.display !== 'none' && s.visibility !== 'hidden' && r.width > 0 && r.height > 0) {
                            weights.add(s.fontWeight);
                        }
                    });
                    const rangeBtns = [...document.querySelectorAll('#chart-ranges button')];
                    const rangeTops = [...new Set(rangeBtns.map(b => Math.round(b.getBoundingClientRect().top)))];
                    const minRangeH = Math.min(...rangeBtns.map(b => Math.round(b.getBoundingClientRect().height)));
                    const minRangeW = Math.min(...rangeBtns.map(b => Math.round(b.getBoundingClientRect().width)));
                    const cardR = document.querySelector('.chart-card').getBoundingClientRect();
                    const allRangesInCard = rangeBtns.every(b => {
                        const r = b.getBoundingClientRect();
                        return r.left >= cardR.left - 0.5 && r.right <= cardR.right + 0.5 && b.scrollWidth <= b.clientWidth + 1;
                    });
                    const acctBtn = document.getElementById('account-menu-btn');
                    const acctBtnR = acctBtn.getBoundingClientRect();
                    const acctSvgR = acctBtn.querySelector('svg').getBoundingClientRect();
                    return {
                        meta: document.querySelector('meta[name="theme-color"]').content,
                        varBg: cs.getPropertyValue('--bg').trim(),
                        weights: [...weights].sort(),
                        rangeRowCount: rangeTops.length,
                        minRangeH,
                        minRangeW,
                        allRangesInCard,
                        acctRightClearance: Math.round(innerWidth - acctBtnR.right),
                        gearRightInset: Math.round(innerWidth - acctSvgR.right),
                        overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                    };
                })()""")
                assert audit['meta'] == exp_bg and audit['varBg'].upper() == exp_bg, (w, theme, audit)
                assert set(audit['weights']).issubset({'400', '500', '600'}), (w, theme, audit)
                assert audit['rangeRowCount'] == 1 and audit['allRangesInCard'] and audit['overflowX'] == 0, (w, theme, audit)
                assert audit['minRangeH'] >= (44 if mob else 32) and audit['minRangeW'] >= (44 if mob else 32), (w, theme, audit)
                if mob:
                    assert audit['acctRightClearance'] >= 4 and audit['gearRightInset'] == 12, (w, theme, audit)

        # 1b. At 320px, verify '自定义' button is directly clickable (default visible, no scroll) and highlights when open
        await send('Emulation.setDeviceMetricsOverride', {'width': 320, 'height': 640, 'deviceScaleFactor': 1, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        await evaluate("window.dispatchEvent(new Event('resize'))")
        await evaluate("[...document.querySelectorAll('#chart-ranges button')].find(b => b.textContent === '自定义').click()")
        await wait("!document.getElementById('chart-custom-panel').hidden && [...document.querySelectorAll('#chart-ranges button')].find(b => b.textContent === '自定义').getAttribute('aria-expanded') === 'true'")
        await evaluate("[...document.querySelectorAll('#chart-ranges button')].find(b => b.textContent === '自定义').click()")
        await wait("document.getElementById('chart-custom-panel').hidden")

        # 1c. Verify chart legend distinguishes unverified weekday gap vs verified holiday bridge vs mixed (never mislabels unverified gap as 休市缺口)
        # Default acct_primary has unverified weekday gap (2026-12-16 -> 2026-12-18 missing 2026-12-17)
        await evaluate("[...document.querySelectorAll('#chart-ranges button')].find(b => b.textContent === '全部').click()")
        await wait("document.getElementById('chart-note').textContent.includes('缺失缺口')")
        legend_unverified = await evaluate("document.getElementById('chart-note').textContent")
        assert '缺失缺口' in legend_unverified and '休市缺口' not in legend_unverified, legend_unverified

        # Mock holiday_bridge only -> legend shows 休市缺口 & 休市后首日; mixed -> 休市或缺失缺口
        await evaluate(r"""(() => {
            window.__origFetchGap = window.fetch;
            window.__gapMode = 'holiday';
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                if (s.includes('/nav-history')) {
                    const isMixed = window.__gapMode === 'mixed';
                    const rows = [
                        { date: '2026-12-14', nav: '1.100000', total_value: '110000.00', shares: '100000.00', pnl: '1000.00', period_return_pct: '0.00', is_anomalous_gap: false, gap_meta: { gap_type: 'continuous', is_anomalous_gap: false, gap_dates: [], calendar_verified: true }, metric_null_reasons: {} },
                        { date: '2026-12-16', nav: '1.120000', total_value: '112000.00', shares: '100000.00', pnl: null, period_return_pct: '1.82', is_anomalous_gap: false, gap_meta: { gap_type: 'holiday_bridge', is_anomalous_gap: false, gap_dates: [], calendar_verified: true }, metric_null_reasons: {} },
                    ];
                    if (isMixed) {
                        rows.push({ date: '2026-12-18', nav: '1.140000', total_value: '114000.00', shares: '100000.00', pnl: null, period_return_pct: '3.64', is_anomalous_gap: true, gap_meta: { gap_type: 'weekday_gap', is_anomalous_gap: true, gap_dates: ['2026-12-17'], calendar_verified: false }, metric_null_reasons: {} });
                    }
                    return new Response(JSON.stringify({ success: true, account: 'acct_primary', anchor: { date: '2026-12-14', nav: '1.100000' }, series: rows, history: [...rows].reverse() }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/overview')) {
                    const r = await window.__origFetchGap(url, opts);
                    const j = await r.json();
                    j.latest_nav.cagr_pct = null;
                    j.metric_null_reasons = Object.assign({}, j.metric_null_reasons, {});
                    delete j.metric_null_reasons.cagr_pct;
                    j.nav_blockers = null;
                    const isTimeout = window.__refreshMode === 'timeout';
                    j.sync_status = Object.assign({}, j.sync_status, {
                        online_sync_at_bj: isTimeout ? '2026-12-29T14:30:00+08:00' : null,
                        futu_refresh: {
                            status: 'error',
                            has_error: true,
                            latest_error: isTimeout
                                ? { error_code: 'FUTU_REFRESH_TIMEOUT', reason_summary: '富途刷新超时，系统将自动重试。' }
                                : { reason_summary: '最近一次刷新未完成，系统将自动重试。' },
                        },
                    });
                    return new Response(JSON.stringify(j), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/api/accounts') && !s.includes('/api/accounts/')) {
                    const r = await window.__origFetchGap(url, opts);
                    const j = await r.json();
                    for (const a of (j.accounts || [])) {
                        if (a.account_id === 'acct_primary') {
                            a.sync_status = Object.assign({}, a.sync_status, {
                                futu_refresh: {
                                    status: 'error',
                                    has_error: true,
                                    latest_error: { reason_summary: '最近一次刷新未完成，系统将自动重试。' },
                                },
                            });
                        }
                    }
                    return new Response(JSON.stringify(j), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchGap(url, opts);
            };
        })()""")
        await evaluate("[...document.querySelectorAll('#chart-ranges button')].find(b => b.textContent === '近一月').click()")
        await wait("document.getElementById('chart-note').textContent.includes('休市缺口')")
        legend_hol = await evaluate("document.getElementById('chart-note').textContent")
        assert '休市缺口' in legend_hol and '休市后首日' in legend_hol, legend_hol
        await evaluate("window.__gapMode='mixed'; [...document.querySelectorAll('#chart-ranges button')].find(b => b.textContent === '近三月').click()")
        await wait("document.getElementById('chart-note').textContent.includes('休市或缺失缺口')")
        # Trigger overview reload to test: CAGR without evidence != 不足整年, null nav_blockers != 无待核实,
        # shared #refresh-notice shows concise '刷新未完成' + '查看同步' across Overview/Holdings/Cash while detail preserves Futu + auto-retry
        await evaluate("window.__refreshMode='generic'; document.getElementById('investment-account').dispatchEvent(new Event('change'))")
        await wait("document.querySelectorAll('.kpi-sub')[7]?.textContent === '暂无可靠数据'")
        for nav_view in ('overview', 'holdings', 'cash'):
            await evaluate(f"document.querySelector('#workspace-nav [data-view={nav_view}]').click()")
            await wait(f"!document.getElementById('{nav_view}-view').hidden")
            rn_snap = await evaluate("""({
                hidden: document.getElementById('refresh-notice').hidden,
                msg: document.querySelector('#refresh-notice .notice-msg')?.textContent || '',
                btn: document.getElementById('refresh-go-settings')?.textContent?.trim() || '',
                btnHidden: document.getElementById('refresh-go-settings')?.hidden ?? true,
            })""")
            assert rn_snap == {'hidden': False, 'msg': '刷新未完成', 'btn': '查看同步', 'btnHidden': False}, (nav_view, rn_snap)
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await wait("!document.getElementById('overview-view').hidden")
        await evaluate("document.getElementById('snapshot-time').click()")
        await wait("!document.getElementById('quality-popover').hidden")
        pop_unknown = await evaluate("document.getElementById('quality-popover').innerText")
        assert '状态待核实' in pop_unknown and '无待核实 · 写入正常' not in pop_unknown and '已回退最新快照' not in pop_unknown, pop_unknown
        assert '富途同步' in pop_unknown and '刷新未完成 · 系统将自动重试' in pop_unknown and '刷新超时' not in pop_unknown, pop_unknown
        await evaluate("document.getElementById('snapshot-time').click()")
        # Verify Settings sync detail retains Futu source + auto-retry via #refresh-go-settings
        await evaluate("document.getElementById('refresh-go-settings').click()")
        await wait("!document.getElementById('settings-view').hidden && document.getElementById('refresh-notice').hidden")
        settings_sync_txt = await evaluate("document.getElementById('settings-futu-list')?.innerText || ''")
        assert '系统将自动重试' in settings_sync_txt and '同步异常' in settings_sync_txt, settings_sync_txt
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await wait("!document.getElementById('overview-view').hidden")
        # Actual timeout evidence -> top bar shows '刷新超时' & popover keeps '刷新超时 · 系统将自动重试' + '最近同步'
        await evaluate("window.__refreshMode='timeout'; document.getElementById('investment-account').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('#refresh-notice .notice-msg')?.textContent === '刷新超时'")
        await evaluate("document.getElementById('snapshot-time').click()")
        await wait("!document.getElementById('quality-popover').hidden")
        pop_timeout = await evaluate("document.getElementById('quality-popover').innerText")
        assert '富途同步' in pop_timeout and '刷新超时 · 系统将自动重试' in pop_timeout and '最近同步' in pop_timeout, pop_timeout
        await evaluate("document.getElementById('snapshot-time').click()")
        await evaluate("window.fetch = window.__origFetchGap")

        # 2. Cash Flows: Normal Plan B vs preview-blocked / multi-pending / unknown state + 390/320 visibility & -¥3,704,820.00
        await evaluate(r"""(() => {
            window.__origFetchA2 = window.fetch;
            window.__a2Mode = 'normal';
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                if (s.includes('/api/accounts/acct_primary/cash-flows') && (!opts.method || opts.method === 'GET')) {
                    const isBlocked = window.__a2Mode === 'blocked';
                    const isMultiLeg = window.__a2Mode === 'multileg';
                    const isMulti = window.__a2Mode === 'multi';
                    const isUnknown = window.__a2Mode === 'unknown';
                    const eff1 = {
                        effect_id: 'eff-a2-1', record_id: 'cf-a2-1',
                        state: isBlocked ? 'blocked' : 'pending',
                        mode: isMultiLeg ? 'pending_choice' : 'record_only',
                        outcome_kind: isBlocked ? 'failed' : 'pending',
                        outcome_detail: isBlocked ? 'preview_blocked' : 'pending',
                        deleted: false, flow_date: '2026-12-26', broker: isMultiLeg ? '中金财富' : '富途', currency: 'USD',
                        flow_type: 'WITHDRAW', display_amount: '180000.00', remark: '跨行美元转出',
                        can_confirm_effect: true, requires_external_action: isMultiLeg,
                        requires_futu_posting: !isMultiLeg, requires_futu_voucher: false,
                        futu_anomaly_reasons: [],
                        operation_legs: isMultiLeg ? [{ broker: '中金财富', currency: 'USD', delta: '+20000.00' }] : [],
                    };
                    const eff2 = {
                        effect_id: 'eff-a2-2', record_id: 'cf-a2-2',
                        state: 'pending', mode: 'pending_choice', outcome_kind: 'pending', outcome_detail: 'pending',
                        deleted: false, flow_date: '2026-12-22', broker: '中金财富', currency: 'CNY',
                        flow_type: 'WITHDRAW', display_amount: '2400000.00', remark: '流动性调拨',
                        can_confirm_effect: true, requires_external_action: true,
                        requires_futu_posting: false, requires_futu_voucher: false,
                        futu_anomaly_reasons: [], operation_legs: [],
                    };
                    const navBlockers = isUnknown
                        ? { nav_paused: false, total_blocker_count: 0, pending_effect_count: 0, pending_fx_count: 0, fx_gap_count: 0, effects_available: false }
                        : isMulti
                            ? { nav_paused: true, total_blocker_count: 2, pending_effect_count: 2, pending_fx_count: 0, fx_gap_count: 0, effects_available: true }
                            : { nav_paused: true, total_blocker_count: 1, pending_effect_count: 1, pending_fx_count: 0, fx_gap_count: 0, effects_available: true };
                    return new Response(JSON.stringify({
                        success: true, account: 'acct_primary', available_years: [2025, 2026], effects_available: !isUnknown,
                        summary: { total_deposit_cny: '4419999.98', total_withdraw_cny: '-3704820.00', net_cny: '715179.98', completed_count: 2, pending_reconcile_count: 0 },
                        nav_blockers: navBlockers,
                        known_brokers: ['富途', '中金财富'],
                        pending_effects: isUnknown ? [] : (isMulti ? [eff1, eff2] : [eff1]),
                        items: [
                            { record_id: 'cf-a2-1', flow_date: '2026-12-26', broker: isMultiLeg ? '中金财富' : '富途', currency: 'USD', flow_type: 'WITHDRAW', amount: '-180000.00', exchange_rate: '7.2490', cny_amount: '-1304820.00', source: 'manual', remark: '跨行美元转出', is_pending_reconcile: false, updated_at_utc: '2026-12-26T00:00:00Z', can_modify: true, can_confirm_effect: !isUnknown, delete_requires_reversal_choice: false, latest_effect: isUnknown ? null : { effect_id: 'eff-a2-1', state: isBlocked ? 'blocked' : 'pending', outcome_kind: isBlocked ? 'failed' : 'pending', outcome_detail: isBlocked ? 'preview_blocked' : 'pending' } },
                            { record_id: 'cf-a2-2', flow_date: '2026-12-22', broker: '中金财富', currency: 'CNY', flow_type: 'WITHDRAW', amount: '-2400000.00', exchange_rate: '1.0000', cny_amount: '-2400000.00', source: 'manual', remark: '流动性调拨', is_pending_reconcile: false, updated_at_utc: '2026-12-22T00:00:00Z', can_modify: true, can_confirm_effect: isMulti, delete_requires_reversal_choice: false, latest_effect: isMulti ? { effect_id: 'eff-a2-2', state: 'pending', outcome_kind: 'pending', outcome_detail: 'pending' } : { effect_id: 'eff-a2-2', state: 'applied', outcome_kind: 'balance_adjusted', outcome_detail: 'applied_delta' } },
                        ],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff-a2-1/preview') && opts.method === 'POST') {
                    return new Response(JSON.stringify({
                        success: true, preview_hash: 'h-opp', mode: 'apply_delta', target_source: 'manual',
                        target_rows: [{ target: { broker: '中金财富', currency: 'USD' }, before: { quantity: '100000.00' }, target_quantity: '120000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchA2(url, opts);
            };
        })()""")
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click(); document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-nav-blocker-text').textContent === '富途出金待核实'")

        for w, h in ((390, 844), (320, 640), (320, 568)):
            await send('Emulation.setDeviceMetricsOverride', {'width': w, 'height': h, 'deviceScaleFactor': 1, 'mobile': True})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
            await evaluate("window.scrollTo(0, 0); window.dispatchEvent(new Event('resize'))")
            check = await evaluate("""(() => {
                const stats = [...document.querySelectorAll('#cash-summary .cash-stat')];
                const statInfos = stats.map(s => {
                    const v = s.querySelector('.cash-stat-value');
                    const vr = v.getBoundingClientRect();
                    const lh = parseFloat(getComputedStyle(v).lineHeight || 20);
                    const br = s.getBoundingClientRect();
                    return {
                        label: s.querySelector('.cash-stat-label')?.textContent || '',
                        val: v.textContent,
                        lines: Math.max(1, Math.round(vr.height / lh)),
                        clipped: v.scrollWidth > v.clientWidth + 1,
                        fontSize: parseFloat(getComputedStyle(v).fontSize),
                        top: +br.top.toFixed(1),
                        bottom: +br.bottom.toFixed(1),
                        w: +br.width.toFixed(1),
                    };
                });
                const pendingCard = stats[3];
                const pendingCardR = pendingCard.getBoundingClientRect();
                const pendingSubR = pendingCard.querySelector('.cash-stat-sub').getBoundingClientRect();
                const blockerBtnR = document.getElementById('cash-blocker-focus').getBoundingClientRect();
                const refreshEl = document.getElementById('refresh-notice');
                const refreshBtn = document.getElementById('refresh-go-settings');
                const refreshBtnR = refreshBtn ? refreshBtn.getBoundingClientRect() : null;
                const cardR = document.getElementById('cash-table-card').getBoundingClientRect();
                const c0 = document.querySelector('#cash-table tbody tr:first-child').cells[3];
                const c1 = document.querySelector('#cash-table tbody tr:nth-child(2)').cells[3];
                const subEl = document.getElementById('cash-nav-blocker-sub');
                return {
                    vpH: window.innerHeight,
                    refreshVisible: !refreshEl.hidden,
                    refreshBtnH: refreshBtnR ? +refreshBtnR.height.toFixed(1) : 0,
                    blockerText: document.getElementById('cash-nav-blocker-text').textContent,
                    blockerSub: subEl.textContent,
                    blockerSubHidden: subEl.hidden,
                    blockerBtn: document.getElementById('cash-blocker-focus').textContent.trim(),
                    blockerBtnTop: +blockerBtnR.top.toFixed(1),
                    blockerBtnBottom: +blockerBtnR.bottom.toFixed(1),
                    blockerBtnH: +blockerBtnR.height.toFixed(1),
                    pendingHidden: document.getElementById('cash-pending').hidden,
                    labels: statInfos.map(x => x.label),
                    statInfos,
                    summaryPendingVal: pendingCard.querySelector('.cash-stat-value')?.textContent || '',
                    summaryPendingSub: pendingCard.querySelector('.cash-stat-sub')?.textContent || '',
                    summaryPendingTop: +pendingCardR.top.toFixed(1),
                    summaryPendingBottom: +pendingCardR.bottom.toFixed(1),
                    summaryPendingSubBottom: +pendingSubR.bottom.toFixed(1),
                    sameScreenBoth: blockerBtnR.top >= 0 && blockerBtnR.bottom <= window.innerHeight && pendingSubR.top >= 0 && pendingSubR.bottom <= window.innerHeight,
                    usdUnclipped: c0.getBoundingClientRect().right <= cardR.right + 0.5,
                    cnyUnclipped: c1.getBoundingClientRect().right <= cardR.right + 0.5,
                    colCount: document.querySelectorAll('#cash-table thead th').length,
                    overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                };
            })()""")
            # Normal single pending + simultaneous independent refresh notice:
            # Plan B top bar has NO duplicate 正式净值写入暂停 sub-line;
            # 确认影响 and same-screen「全部待核实 / 正式净值写入暂停」MUST both fit within viewport at 390x844, 320x640, AND 320x568!
            assert check['refreshVisible'] is True and check['refreshBtnH'] >= 44.0, (w, h, check)
            assert check['blockerText'] == '富途出金待核实' and check['blockerSubHidden'] is True and check['blockerSub'] == '' and check['blockerBtn'] == '确认影响' and check['blockerBtnH'] >= 44.0, (w, h, check)
            assert check['labels'] == ['净出入金', '入金', '出金', '全部待核实'], (w, h, check)
            assert all(x['lines'] == 1 and not x['clipped'] for x in check['statInfos']), (w, h, check)
            assert check['statInfos'][0]['fontSize'] > check['statInfos'][1]['fontSize'], (w, h, check)
            assert check['statInfos'][2]['val'] == '-¥3,704,820.00', (w, h, check)
            assert check['summaryPendingVal'] == '1\xa0笔' and check['summaryPendingSub'] == '正式净值写入暂停' and check['sameScreenBoth'] is True, (w, h, check)
            if h <= 640:
                assert abs(check['statInfos'][0]['top'] - check['statInfos'][1]['top']) <= 1.0, (w, h, check)
            else:
                assert check['statInfos'][0]['fontSize'] == 22.0 and check['statInfos'][0]['w'] > 300.0, (w, h, check)
            assert check['pendingHidden'] is True and check['usdUnclipped'] and check['cnyUnclipped'] and check['colCount'] == 9 and check['overflowX'] == 0, (w, h, check)

        # Clicking top blocker opens confirm modal directly and displays investment account name
        await evaluate("document.getElementById('cash-blocker-focus').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        eff_sum = await evaluate("document.getElementById('effect-summary').textContent")
        assert 'acct_primary' in eff_sum and '180,000.00' in eff_sum and 'USD' in eff_sum, eff_sum
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")

        # Opposite-sign correction leg (WITHDRAW with +20,000 delta) MUST use 调整余额 & 本次变动 (NOT 扣减美元余额 / 出金!)
        await evaluate("window.__a2Mode='multileg'; document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-nav-blocker-text').textContent === '中金财富出金待核实'")
        await evaluate("document.getElementById('cash-blocker-focus').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        assert await evaluate("document.querySelector('#effect-action option[value=\"apply_delta\"]').textContent") == '调整余额'
        await evaluate("document.getElementById('effect-action').value='apply_delta'; document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled && document.getElementById('effect-preview-detail').textContent.includes('本次变动')")
        opp_lines = await evaluate("[...document.querySelectorAll('#effect-preview-detail .cf-line')].map(el => el.textContent)")
        assert any('本次变动' in x and '+20,000.00' in x for x in opp_lines) and not any('出金' in x for x in opp_lines), opp_lines
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")

        # Verify remaining 3 states: preview-blocked (both 390x844 AND 320x568), multi-pending, and unknown state ALL retain consequence sub-line!
        await evaluate("window.__a2Mode='blocked'; document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-nav-blocker-text').textContent.includes('预览受阻')")
        for bw, bh in ((390, 844), (320, 568)):
            await send('Emulation.setDeviceMetricsOverride', {'width': bw, 'height': bh, 'deviceScaleFactor': 1, 'mobile': True})
            await evaluate("window.scrollTo(0, 0); window.dispatchEvent(new Event('resize'))")
            blocked_snap = await evaluate("""(() => {
                const sub = document.getElementById('cash-nav-blocker-sub');
                const btnR = document.getElementById('cash-blocker-focus').getBoundingClientRect();
                const c4SubR = document.querySelectorAll('#cash-summary .cash-stat-sub')[3].getBoundingClientRect();
                return {
                    text: document.getElementById('cash-nav-blocker-text').textContent,
                    sub: sub.textContent,
                    subHidden: sub.hidden,
                    btn: document.getElementById('cash-blocker-focus').textContent.trim(),
                    btnH: +btnR.height.toFixed(1),
                    c4SubBottom: +c4SubR.bottom.toFixed(1),
                    vpH: window.innerHeight,
                    overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                };
            })()""")
            assert blocked_snap['text'] == '预览受阻 · 需重新核对 · 富途出金' and blocked_snap['sub'] == '正式净值写入暂停' and blocked_snap['subHidden'] is False and blocked_snap['btn'] == '确认影响' and blocked_snap['btnH'] >= 44.0 and blocked_snap['c4SubBottom'] <= bh and blocked_snap['overflowX'] == 0, (bw, bh, blocked_snap)

        await send('Emulation.setDeviceMetricsOverride', {'width': 390, 'height': 844, 'deviceScaleFactor': 1, 'mobile': True})
        await evaluate("window.dispatchEvent(new Event('resize'))")

        await evaluate("window.__a2Mode='multi'; document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-nav-blocker-text').textContent.includes('2')")
        multi_snap = await evaluate("({ text: document.getElementById('cash-nav-blocker-text').textContent, sub: document.getElementById('cash-nav-blocker-sub').textContent, subHidden: document.getElementById('cash-nav-blocker-sub').hidden, btn: document.getElementById('cash-blocker-focus').textContent.trim(), pendingBars: document.querySelectorAll('#cash-pending .cash-pending-bar').length })")
        assert multi_snap == {'text': '2\xa0笔外部现金流待核实', 'sub': '正式净值写入暂停', 'subHidden': False, 'btn': '查看待办', 'pendingBars': 2}, multi_snap

        await evaluate("window.__a2Mode='unknown'; document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-nav-blocker-text').textContent.includes('暂不可用')")
        unknown_snap = await evaluate("({ text: document.getElementById('cash-nav-blocker-text').textContent, sub: document.getElementById('cash-nav-blocker-sub').textContent, subHidden: document.getElementById('cash-nav-blocker-sub').hidden, btn: document.getElementById('cash-blocker-focus').textContent.trim(), card4Val: document.querySelectorAll('#cash-summary .cash-stat-value')[3]?.textContent || '', card4Sub: document.querySelectorAll('#cash-summary .cash-stat-sub')[3]?.textContent || '' })")
        assert unknown_snap == {'text': '现金影响状态暂不可用', 'sub': '净值写入状态待核实', 'subHidden': False, 'btn': '查看待办', 'card4Val': '—', 'card4Sub': '净值写入状态待核实'}, unknown_snap

        await evaluate("window.fetch = window.__origFetchA2")
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})

    run_chrome_flow(tmp_path, flow)
