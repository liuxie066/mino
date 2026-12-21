"""Strict-CSP business workspace and real Chrome desktop/mobile acceptance."""
import base64
import os
from pathlib import Path
import subprocess

from tests.test_web_login_ui import CHROME_BINARY, run_chrome_flow, test_templates_and_static_strict_csp_and_sanitization_scan as static_scan
import pytest
from tests.test_web_write_integration import live_pair as live_pair

ROOT=Path(__file__).resolve().parents[1]


def test_workspace_static_contract():
    static_scan()
    html=(ROOT/'src/web/templates/index.html').read_text()
    assert html.count('<th>')==37  # holdings 8 + manual 8 + cash 8 + history 13
    assert '>CAGR<' not in html  # generated from the client registry
    js=(ROOT/'src/web/static/site.js').read_text()
    assert "['CAGR','cagr_pct'" in js
    for private in ('/Users/', '/Volumes/', 'acct_hidden'):
        assert private not in html+js
    css=(ROOT/'src/web/static/site.css').read_text()
    assert '@media (hover: hover) and (pointer: fine) {\n  .mino-workspace button:hover' in css
    node=os.environ.get('PM_TEST_NODE','node')
    subprocess.run([node,'--check',str(ROOT/'src/web/static/site.js')],check=True)


@pytest.mark.skipif(not CHROME_BINARY.is_file(),reason='Chrome unavailable')
def test_workspace_chrome_desktop_mobile(tmp_path):
    output=Path(os.environ.get('PM_WEB_SCREENSHOT_DIR',str(tmp_path/'screenshots')))
    output.mkdir(parents=True,exist_ok=True)
    async def flow(send, evaluate, wait):
        await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
        for label,width,height,mobile in [('desktop',1440,900,False),('mobile',390,844,True)]:
            await evaluate("document.documentElement.dataset.theme='light';localStorage.setItem('mino_web_theme','light')")
            await send('Emulation.setDeviceMetricsOverride',{'width':width,'height':height,'deviceScaleFactor':1,'mobile':mobile})
            await send('Emulation.setTouchEmulationEnabled',{'enabled':mobile})
            await wait("document.querySelectorAll('.kpi').length === 8 && document.querySelectorAll('#nav-chart path').length > 0")
            async def screenshot(name):
                assert await evaluate('Math.max(0,document.documentElement.scrollWidth-innerWidth)')==0
                data=await send('Page.captureScreenshot',{'format':'png','captureBeyondViewport':False})
                (output/(label+'-'+name+'.png')).write_bytes(base64.b64decode(data['data']))
            await evaluate("document.querySelector('[data-view=overview]').click()")
            assert await evaluate("document.querySelectorAll('.kpi-label')[7].textContent")=='CAGR'
            assert await evaluate("document.getElementById('sync-time').textContent.includes('08:10')")
            assert await evaluate("!document.getElementById('refresh-notice').hidden")
            assert await evaluate("!document.getElementById('overview-update').hidden && document.getElementById('overview-update').textContent.includes('持仓')")
            assert await evaluate("document.getElementById('snapshot-time').textContent.includes('08:15')")
            assert await evaluate("getComputedStyle(document.documentElement).colorScheme")=='light'
            assert await evaluate("getComputedStyle(document.getElementById('history-btn')).transitionDuration")=='0s'
            assert await evaluate("getComputedStyle(document.getElementById('history-btn')).backgroundColor===getComputedStyle(document.querySelector('.sidebar')).backgroundColor")
            await screenshot('overview')
            await evaluate("[...document.querySelectorAll('#chart-ranges button')].find(b=>b.textContent==='ALL').click()")
            await wait("document.querySelector('#chart-ranges button:last-child').getAttribute('aria-pressed')==='true'")
            await evaluate("document.querySelector('#chart-metrics button:last-child').click()")
            await wait("document.getElementById('chart-readout').textContent.includes('收益率')")
            await evaluate("document.getElementById('history-btn').click()")
            assert await evaluate("document.getElementById('history-dialog').open")
            assert await evaluate("document.querySelectorAll('#history-table th').length") == 13
            async def check_date_button(theme):
                assert await evaluate("getComputedStyle(document.documentElement).colorScheme")==theme
                assert await evaluate('''[...document.querySelectorAll('#history-table tbody button')].every(b=>{const s=getComputedStyle(b);return b.classList.contains('date-link-btn') && s.borderStyle==='none' && s.backgroundColor==='rgba(0, 0, 0, 0)' && s.appearance==='none';})''' )
            await check_date_button('light')
            await evaluate("document.getElementById('workspace-theme-toggle').click()")
            await check_date_button('dark')
            await evaluate("document.getElementById('workspace-theme-toggle').click()")
            await check_date_button('light')
            await screenshot('history-drawer')
            await evaluate("[...document.querySelectorAll('#history-table tbody button')].find(b=>b.textContent==='2026-12-16').click()")
            await wait("!document.getElementById('holdings-view').hidden && !document.getElementById('historical-notice').hidden")
            await screenshot('holdings-history')
            await evaluate("document.getElementById('latest-snapshot-btn').click()")
            await wait("document.getElementById('historical-notice').hidden && !document.getElementById('holdings-update').hidden")
            assert await evaluate("document.getElementById('holdings-context').textContent.includes('08:10')")
            assert await evaluate("getComputedStyle(document.getElementById('holdings-table')).display")=='table'
            await screenshot('holdings')
            assert await evaluate("""(() => {
                const button = document.querySelector('.group-total button');
                const row = button.closest('tr').nextElementSibling;
                button.click();
                const folded = row.hidden && button.getAttribute('aria-expanded') === 'false';
                button.click();
                return folded && !row.hidden && button.getAttribute('aria-expanded') === 'true';
            })()""")
            await evaluate("document.getElementById('holdings-mode-btn').click()")
            await wait("document.getElementById('holdings-table').textContent.includes('现金及货基（合并）')")
            assert await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].filter(r=>!r.classList.contains('group-total')).every(r=>r.cells[4].textContent==='—')")
            assert await evaluate("[...document.querySelectorAll('#holdings-table tbody tr')].find(r=>r.cells.length===8 && r.cells[0].textContent.includes('CNY-FUTU-PENDING')).cells[3].textContent==='—'")
            await evaluate("document.getElementById('holdings-mode-btn').click()")
            await evaluate("document.querySelector('[data-view=cash]').click()")
            await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")
            default_year=await evaluate("document.getElementById('cash-year').value")
            await evaluate("document.getElementById('cash-year').value='';document.getElementById('cash-year').dispatchEvent(new Event('change'))")
            await wait("document.querySelector('#cash-table tbody').textContent.includes('2025-12-31')")
            assert await evaluate("document.querySelector('#cash-year option[value=\"\"]').textContent")=='全部年份'
            assert not await evaluate("[...document.querySelectorAll('#cash-year option')].some(o=>o.textContent==='0')")
            await screenshot('cash-flows')
            await evaluate("document.getElementById('cash-year').value="+repr(default_year)+";document.getElementById('cash-year').dispatchEvent(new Event('change'))")
            await wait("!document.querySelector('#cash-table tbody').textContent.includes('2025-12-31')")
            await evaluate("document.getElementById('quality-btn').click()")
            assert await evaluate("!document.getElementById('quality-popover').hidden")
            await screenshot('quality')
            await evaluate("document.getElementById('quality-btn').click();document.getElementById('account-menu-btn').click();document.getElementById('workspace-theme-toggle').click()")
            assert await evaluate("getComputedStyle(document.documentElement).colorScheme")=='dark'
            assert await evaluate("getComputedStyle(document.getElementById('account-menu-btn')).backgroundColor===getComputedStyle(document.querySelector('.sidebar')).backgroundColor")
            await screenshot('dark')
            await evaluate("document.getElementById('workspace-theme-toggle').click();document.getElementById('account-menu-btn').click();document.querySelector('[data-view=overview]').click()")
            if mobile:
                assert await evaluate("[...document.querySelectorAll('a,button,select,input')].filter(e=>e.getClientRects().length && !e.closest('dialog')).every(e=>e.getBoundingClientRect().height>=44)")
        for width in (390, 320):
            await send('Emulation.setDeviceMetricsOverride', {'width':width,'height':568,'deviceScaleFactor':1,'mobile':True})
            assert await evaluate("""(() => {
                const nav = document.getElementById('workspace-nav');
                const toggle = document.getElementById('nav-toggle');
                const buttons = [...nav.querySelectorAll('button')];
                const fits = buttons.length === 3 && buttons.every(b =>
                    b.offsetTop === buttons[0].offsetTop && b.offsetHeight === 44 &&
                    b.scrollWidth <= b.clientWidth && getComputedStyle(b).paddingLeft === '12px' &&
                    !!b.querySelector('svg').getClientRects().length === (innerWidth === 390));
                toggle.click();
                const closed = !nav.getClientRects().length;
                toggle.click();
                return fits && closed && nav.getClientRects().length === 1;
            })()""")
        await send('Emulation.setTouchEmulationEnabled',{'enabled':False})
        await send('Emulation.setDeviceMetricsOverride',{'width':820,'height':900,'deviceScaleFactor':1,'mobile':False})
    run_chrome_flow(tmp_path,flow)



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
    output = Path(os.environ.get('PM_WEB_SCREENSHOT_DIR', str(tmp_path/'screenshots')))
    output.mkdir(parents=True, exist_ok=True)
    async def flow(send, evaluate, wait):
        contrast_results = []
        await send('Emulation.setEmulatedMedia', {'features': [{'name': 'prefers-color-scheme', 'value': 'dark'}]})
        await evaluate("delete document.documentElement.dataset.theme")
        assert await evaluate("getComputedStyle(document.getElementById('cash-delete-submit')).backgroundColor") == 'rgb(213, 37, 37)'
        await send('Emulation.setEmulatedMedia', {'features': []})
        # Numeric Tailscale HTTP origins can lack secure-context randomUUID.
        await evaluate("Object.defineProperty(crypto,'randomUUID',{value:undefined,configurable:true})")
        for label, width, height, mobile in [('desktop', 1440, 900, False), ('mobile', 390, 844, True)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': mobile})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': mobile})
            for theme in ('light', 'dark'):
                async def shot(name):
                    assert await evaluate('Math.max(0,document.documentElement.scrollWidth-innerWidth)') == 0
                    data = await send('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': False})
                    (output/f'{label}-{theme}-{name}.png').write_bytes(base64.b64decode(data['data']))
                await evaluate(f"document.documentElement.dataset.theme='{theme}';document.querySelector('[data-view=cash]').click()")
                await wait("!!document.querySelector('#cash-year option')")
                await evaluate("document.getElementById('cash-add-deposit-btn').click()")
                await wait("document.getElementById('cash-drawer').open")
                assert await evaluate("document.getElementById('cash-fx-fields').hidden")
                await evaluate("document.getElementById('cash-currency').value='USD';document.getElementById('cash-currency').dispatchEvent(new Event('change'))")
                assert not await evaluate("document.getElementById('cash-fx-fields').hidden")
                await evaluate("document.getElementById('cash-date').value='2026-07-26';document.getElementById('cash-broker').value='中金财富';document.getElementById('cash-amount').value='10';document.getElementById('cash-rate').value='7';document.getElementById('cash-rate-source').value='offline';document.getElementById('cash-remark').value='UI acceptance'")
                expected = 44 if mobile else 40
                assert await evaluate("document.getElementById('cash-add-deposit-btn').offsetHeight") == expected
                assert await evaluate("document.getElementById('cash-save').offsetHeight") == expected
                assert await evaluate("[...document.querySelectorAll('#cash-form input,#cash-form select')].filter(e=>e.getClientRects().length).every(e=>{const s=getComputedStyle(e);return s.borderRadius==='8px' && s.paddingLeft==='12px' && s.borderTopWidth==='1px' && s.backgroundColor===getComputedStyle(document.getElementById('cash-drawer')).backgroundColor;})")
                assert await evaluate("getComputedStyle(document.getElementById('cash-save')).marginTop") == '0px'
                assert await evaluate("document.getElementById('cash-save').offsetWidth < 160")
                assert await evaluate("document.getElementById('cash-drawer-notice').hidden")
                await shot('create-drawer')
                await evaluate("document.getElementById('cash-form').requestSubmit()")
                await wait("!document.getElementById('cash-drawer').open && [...document.querySelectorAll('#cash-table tbody tr')].some(r=>r.textContent.includes('UI acceptance'))")
                await evaluate("[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI acceptance')).querySelector('button').click()")
                await wait("document.getElementById('cash-drawer').open")
                await evaluate("document.getElementById('cash-amount').value='12';document.getElementById('cash-rate-source').value='offline';document.getElementById('cash-form').requestSubmit()")
                await wait("!document.getElementById('cash-drawer').open")
                await evaluate("[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI acceptance')).querySelectorAll('button')[2].click()")
                await wait("document.getElementById('effect-confirm-dialog').open")
                await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('input'));document.getElementById('effect-preview').click()")
                await wait("!document.getElementById('effect-confirm').disabled")
                assert await evaluate("document.getElementById('effect-preview-detail').textContent.includes('12.00')")
                assert await evaluate("(()=>{const e=document.getElementById('effect-action'),s=getComputedStyle(e);return s.borderRadius==='8px' && s.paddingLeft==='12px' && s.borderTopWidth==='1px' && s.backgroundColor===getComputedStyle(document.getElementById('effect-confirm-dialog')).backgroundColor})()")
                assert await evaluate("(()=>{const a=document.getElementById('effect-preview').getBoundingClientRect(),b=document.getElementById('effect-confirm').getBoundingClientRect();return Math.abs(a.top-b.top)<1 && b.width<160;})()")
                await shot('effect-preview')
                await evaluate("document.getElementById('effect-confirm').click()")
                await wait("!document.getElementById('effect-confirm-dialog').open && !document.getElementById('overview-update').hidden && !document.getElementById('holdings-update').hidden")
                await evaluate("[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI acceptance')).querySelectorAll('button')[1].click()")
                await wait("document.getElementById('delete-confirm-dialog').open")
                assert await evaluate("document.getElementById('cash-delete-note').textContent.includes('不会立即回滚')")
                assert await evaluate("document.getElementById('cash-delete-submit').offsetHeight") == expected
                contrast = await evaluate(r"""(()=>{const c=getComputedStyle(document.getElementById('cash-delete-submit')).backgroundColor.match(/\d+/g).slice(0,3).map(Number).map(x=>{x/=255;return x<=.04045?x/12.92:((x+.055)/1.055)**2.4});return 1.05/(.2126*c[0]+.7152*c[1]+.0722*c[2]+.05)})()""")
                contrast_results.append((label, theme, contrast))
                await shot('delete-confirm')
                await evaluate("document.getElementById('cash-delete-submit').click()")
                await wait("!document.getElementById('delete-confirm-dialog').open && document.getElementById('cash-pending').textContent.includes('删除核对')")
                await send('Page.reload')
                await wait("document.readyState==='complete' && !!document.querySelector('[data-view=cash]')")
                await evaluate(f"document.documentElement.dataset.theme='{theme}';document.querySelector('[data-view=cash]').click()")
                await wait("document.getElementById('cash-pending').textContent.includes('删除核对')")
                await shot('deletion-pending-after-refresh')
                await evaluate("document.querySelector('#cash-pending button').click();document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('input'));document.getElementById('effect-preview').click()")
                await wait("!document.getElementById('effect-confirm').disabled")
                await evaluate("document.getElementById('effect-confirm').click()")
                await wait("!document.getElementById('effect-confirm-dialog').open && document.getElementById('cash-pending').hidden")
        # Both compound directions need manual and Futu inputs simultaneously.
        await evaluate("document.getElementById('cash-add-deposit-btn').click();document.getElementById('cash-date').value='2026-07-26';document.getElementById('cash-broker').value='中金财富';document.getElementById('cash-amount').value='20';document.getElementById('cash-remark').value='UI compound';document.getElementById('cash-form').requestSubmit()")
        await wait("!document.getElementById('cash-drawer').open && document.getElementById('cash-table').textContent.includes('UI compound')")
        await evaluate("[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI compound')).querySelectorAll('button')[2].click();document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-preview').click()")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")
        for broker, reference in [('富途', 'ui-to-futu'), ('中金财富', 'ui-from-futu')]:
            await evaluate("[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI compound')).querySelector('button').click()")
            await evaluate("document.getElementById('cash-broker').value="+repr(broker)+";document.getElementById('cash-form').requestSubmit()")
            await wait("!document.getElementById('cash-drawer').open")
            await evaluate("[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('UI compound')).querySelectorAll('button')[2].click()")
            assert await evaluate("!document.getElementById('effect-action-label').hidden && !document.getElementById('effect-posting-fields').hidden")
            await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-reference').value="+repr(reference)+";document.getElementById('effect-posted-at').value='2026-07-26T09:30:00+08:00';document.getElementById('effect-preview').click()")
            await wait("!document.getElementById('effect-confirm').disabled")
            await shot('compound-'+reference)
            await evaluate("document.getElementById('effect-confirm').click()")
            await wait("!document.getElementById('effect-confirm-dialog').open")
        # Non-JSON failures must retain the draft and show controlled Chinese text.
        await evaluate("window.savedCashFetch=window.fetch;window.fetch=async()=>new Response('<html>private upstream</html>',{status:502});document.getElementById('cash-add-deposit-btn').click();document.getElementById('cash-date').value='2026-07-26';document.getElementById('cash-broker').value='中金财富';document.getElementById('cash-amount').value='15';document.getElementById('cash-form').requestSubmit()")
        await wait("document.getElementById('cash-drawer-notice').textContent.includes('暂不可用')")
        assert await evaluate("document.getElementById('cash-drawer-notice').textContent") == '写入服务暂不可用，请稍后重试（只读页面不受影响）'
        assert await evaluate("document.getElementById('cash-amount').value") == '15'
        await evaluate("window.fetch=window.savedCashFetch;document.querySelector('[data-close=cash-drawer]').click()")
        processes[0].terminate()
        processes[0].join(5)
        await evaluate("document.getElementById('cash-add-deposit-btn').click();document.getElementById('cash-date').value='2026-07-26';document.getElementById('cash-broker').value='中金财富';document.getElementById('cash-amount').value='15';document.getElementById('cash-form').requestSubmit()")
        await wait("document.getElementById('cash-drawer-notice').textContent.includes('暂不可用')")
        assert await evaluate("document.getElementById('cash-amount').value") == '15'
        assert await evaluate("document.getElementById('cash-drawer').open")
        await shot('backend-unavailable-input-retained')
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 820, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        assert all(value >= 5 for _, _, value in contrast_results), contrast_results
    harness.run_chrome_flow(tmp_path/'chrome', flow, expected_network_statuses=(401, 503))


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
    output = Path(os.environ.get('PM_WEB_SCREENSHOT_DIR', str(tmp_path/'screenshots')))
    output.mkdir(parents=True, exist_ok=True)
    async def flow(send, evaluate, wait):
        for label, width, height, mobile in [('desktop', 1440, 900, False), ('mobile', 390, 844, True)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': mobile})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': mobile})
            for theme in ('light', 'dark'):
                async def shot(name):
                    assert await evaluate('Math.max(0,document.documentElement.scrollWidth-innerWidth)') == 0
                    data = await send('Page.captureScreenshot', {'format': 'png', 'captureBeyondViewport': False})
                    (output/f'{label}-{theme}-holding-{name}.png').write_bytes(base64.b64decode(data['data']))
                await evaluate(f"document.documentElement.dataset.theme='{theme}';document.querySelector('[data-view=holdings]').click();document.getElementById('holding-manual-tab').click()")
                await wait("document.querySelector('#manual-holdings-table tbody').textContent.includes('富途股票')")
                assert await evaluate("[...document.querySelectorAll('#manual-holdings-table tbody tr')].find(r=>r.textContent.includes('富途股票')).querySelectorAll('button').length") == 0
                assert await evaluate("getComputedStyle(document.querySelector('.zero-toggle')).flexDirection") == 'row'
                assert await evaluate("(()=>{const a=getComputedStyle(document.getElementById('holding-manual-tab')),b=getComputedStyle(document.getElementById('holding-snapshot-tab'));return a.backgroundColor!==b.backgroundColor && a.borderColor!==b.borderColor})()")
                assert await evaluate("(()=>{const n=document.getElementById('holdings-update'),hidden=n.hidden;n.hidden=true;const gap=document.querySelector('#holding-manual-panel .toolbar').getBoundingClientRect().top-document.querySelector('.holding-mode-tabs').getBoundingClientRect().bottom;n.hidden=hidden;return gap>=8})()")
                assert await evaluate("(()=>{const badge=document.querySelector('.readonly-badge'),s=getComputedStyle(badge);return s.backgroundColor!=='rgba(0, 0, 0, 0)' && s.backgroundColor!==getComputedStyle(badge.closest('.business-card')).backgroundColor && s.borderTopWidth==='1px'})()")
                assert await evaluate("[...document.querySelectorAll('#manual-holdings-table tbody tr')].find(r=>r.textContent.includes('待核实券商')).textContent.includes('券商待核实 · 只读')")
                assert await evaluate("[...document.querySelectorAll('#manual-holdings-table tbody tr')].find(r=>r.textContent.includes('待核实券商')).querySelectorAll('button').length") == 0
                await shot('list')
                if label == 'desktop' and theme == 'light':
                    await evaluate("[...document.querySelectorAll('#manual-holdings-table tbody tr')].find(r=>r.textContent.includes('旧区域')).querySelector('button').click()")
                    assert await evaluate("document.getElementById('holding-asset-class').value") == 'A股'
                    assert await evaluate("document.getElementById('holding-drawer-notice').textContent.includes('旧值')")
                    await evaluate("document.getElementById('holding-quantity').value='2';document.getElementById('holding-form').requestSubmit()")
                    await wait("!document.getElementById('holding-drawer').open")
                    assert next(r for r in client.get('/api/accounts/lx/manual-holdings').json()['items'] if r['record_id'] == 'legacy-region')['asset_class'] == 'A股'
                await evaluate("document.getElementById('holding-add-btn').click();document.getElementById('holding-broker').value='中金财富';document.getElementById('holding-asset-id').value='UITEST';document.getElementById('holding-asset-name').value='UI手工测试';document.getElementById('holding-quantity').value='2'")
                await evaluate("document.getElementById('holding-broker').value='（Ｆｕｔｕ）';document.getElementById('holding-broker').dispatchEvent(new Event('input'))")
                assert not await evaluate("document.getElementById('holding-broker').checkValidity()")
                await evaluate("document.getElementById('holding-broker').value='中金财富';document.getElementById('holding-broker').dispatchEvent(new Event('input'));document.getElementById('holding-asset-type').value='option';document.getElementById('holding-asset-type').dispatchEvent(new Event('change'))")
                assert not await evaluate("document.getElementById('holding-multiplier-field').hidden")
                await evaluate("document.getElementById('holding-asset-type').value='cash';document.getElementById('holding-asset-type').dispatchEvent(new Event('change'))")
                assert not await evaluate("document.getElementById('holding-cash-note').hidden")
                await evaluate("document.getElementById('holding-asset-type').value='a_stock';document.getElementById('holding-asset-type').dispatchEvent(new Event('change'))")
                assert await evaluate("Array.from(document.getElementById('holding-asset-class').options).map(o=>o.value)") == ['', '中国资产', '美国资产', '港股资产', '现金', '另类资产']
                await evaluate("document.getElementById('holding-asset-class').value='中国资产'")
                expected = 44 if mobile else 40
                assert await evaluate("document.getElementById('holding-save').offsetHeight") == expected
                assert await evaluate("document.getElementById('holding-add-btn').offsetHeight") == expected
                await shot('create')
                await evaluate("document.getElementById('holding-form').requestSubmit()")
                await wait("!document.getElementById('holding-drawer').open && document.getElementById('manual-holdings-table').textContent.includes('UI手工测试')")
                await evaluate("[...document.querySelectorAll('#manual-holdings-table tbody tr')].find(r=>r.textContent.includes('UI手工测试')).querySelector('button').click()")
                assert await evaluate("document.getElementById('holding-asset-id').readOnly")
                await evaluate("document.getElementById('holding-quantity').value='3';document.getElementById('holding-form').requestSubmit()")
                await wait("!document.getElementById('holding-drawer').open")
                assert await evaluate("!document.getElementById('holdings-update').hidden && !document.getElementById('overview-update').hidden")
                await evaluate("[...document.querySelectorAll('#manual-holdings-table tbody tr')].find(r=>r.textContent.includes('UI手工测试')).querySelectorAll('button')[1].click()")
                assert await evaluate("document.getElementById('cash-delete-note').textContent.includes('数量设为 0')")
                assert await evaluate("document.getElementById('cash-delete-submit').offsetHeight") == expected
                contrast = await evaluate(r"""(()=>{const c=getComputedStyle(document.getElementById('cash-delete-submit')).backgroundColor.match(/\d+/g).slice(0,3).map(Number).map(x=>{x/=255;return x<=.04045?x/12.92:((x+.055)/1.055)**2.4});return 1.05/(.2126*c[0]+.7152*c[1]+.0722*c[2]+.05)})()""")
                assert contrast >= 5
                await shot('delete')
                await evaluate("document.getElementById('cash-delete-submit').click()")
                await wait("!document.getElementById('delete-confirm-dialog').open && !document.getElementById('manual-holdings-table').textContent.includes('UI手工测试')")
        processes[0].terminate()
        processes[0].join(5)
        assert client.get('/api/accounts/lx/manual-holdings').status_code == 200
        await evaluate("document.getElementById('holding-add-btn').click();document.getElementById('holding-broker').value='中金财富';document.getElementById('holding-asset-id').value='DRAFT';document.getElementById('holding-asset-name').value='保留草稿';document.getElementById('holding-quantity').value='15';document.getElementById('holding-form').requestSubmit()")
        await wait("document.getElementById('holding-drawer-notice').textContent.includes('暂不可用')")
        assert await evaluate("document.getElementById('holding-quantity').value") == '15'
        assert await evaluate("getComputedStyle(document.getElementById('holding-drawer-notice')).color===getComputedStyle(document.getElementById('cash-drawer-notice')).color")
        await evaluate("document.getElementById('holding-drawer-notice').scrollIntoView({block:'center'})")
        assert await evaluate("(()=>{const r=document.getElementById('holding-drawer-notice').getBoundingClientRect();return r.top>=0 && r.bottom<=innerHeight})()")
        await shot('backend-offline')
        await evaluate("document.querySelector('[data-close=holding-drawer]').click()")
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
    harness.run_chrome_flow(tmp_path/'chrome', flow, expected_network_statuses=(401, 503))
