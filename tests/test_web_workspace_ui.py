"""Strict-CSP business workspace and real Chrome desktop/mobile acceptance."""
import base64
import os
from pathlib import Path
import subprocess

from test_web_login_ui import CHROME_BINARY, run_chrome_flow, test_templates_and_static_strict_csp_and_sanitization_scan as static_scan
import pytest

ROOT=Path(__file__).resolve().parents[1]


def test_workspace_static_contract():
    static_scan()
    html=(ROOT/'src/web/templates/index.html').read_text()
    assert html.count('<th>')==28  # holdings 8 + cash 7 + history 13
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
        await send('Emulation.setTouchEmulationEnabled',{'enabled':False})
        await send('Emulation.setDeviceMetricsOverride',{'width':820,'height':900,'deviceScaleFactor':1,'mobile':False})
    run_chrome_flow(tmp_path,flow)
