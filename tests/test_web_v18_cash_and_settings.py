"""Targeted V18 regression tests: Cash Flow & Receipt (01-20) and Read-Only Settings (35-40)."""
from __future__ import annotations

from dataclasses import replace
import pytest

from src.web.app import create_app
from src.web.auth import AuthStore
import tests.test_web_login_ui as harness
from tests.test_web_login_ui import CHROME_BINARY, run_chrome_flow
from tests.test_web_write_integration import live_pair as live_pair


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_cash_preview_delta_zero_missing_multi_target_and_filter_summary_chrome(tmp_path, monkeypatch, live_pair):
    """Covers V18 items 01, 02, 09, 16, 17, 19, 20 with real two-process API + isolated fixtures."""
    env, client, _, headers, _ = live_pair
    for payload in (
        {'flow_date': '2026-07-26', 'broker': '中金财富', 'direction': 'DEPOSIT', 'amount': '500', 'currency': 'CNY', 'remark': '已含测试', 'client_request_id': 'v18-p1-0001'},
        {'flow_date': '2026-07-26', 'broker': '中金财富', 'direction': 'WITHDRAW', 'amount': '100', 'currency': 'CNY', 'remark': '出金筛选', 'client_request_id': 'v18-p1-0002'},
        {'flow_date': '2026-07-26', 'broker': '富途', 'direction': 'DEPOSIT', 'amount': '200', 'currency': 'CNY', 'remark': '富途凭证', 'client_request_id': 'v18-p1-0003'},
    ):
        r = client.post('/api/accounts/lx/cash-flows', json=payload, headers=headers)
        assert r.status_code in (200, 201), r.text

    def make_app(_tmp_path, *, port):
        settings = replace(env['settings'], port=port)
        auth = AuthStore(settings.auth_db_path, session_ttl_seconds=43200)
        return settings, auth, create_app(settings, auth)

    monkeypatch.setattr(harness, '_make_app', make_app)

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length >= 3")

        # Item 01 + 02 (explicit zero): real preview with already_reflected computes 0.00 delta even though backend returns raw flow delta
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('已含测试')).querySelectorAll('button')].find(b=>b.textContent==='确认影响').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='already_reflected';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled && document.getElementById('effect-preview-detail').textContent.includes('原余额')")
        prev_included = await evaluate("""(() => {
            const lines = [...document.querySelectorAll('#effect-preview-detail .cf-line')].map(el => el.textContent);
            const total = document.querySelector('#effect-preview-detail .cf-total')?.textContent || '';
            return { summary: document.getElementById('effect-summary').textContent, lines, total };
        })()""")
        assert '500.00' in prev_included['summary'], prev_included
        assert any('原余额' in x and '0.00' in x for x in prev_included['lines']), prev_included
        assert any('本次变动' in x and '0.00' in x for x in prev_included['lines']), prev_included
        assert not any('入金' in x or '出金' in x for x in prev_included['lines']), prev_included
        assert not any('500.00' in x for x in prev_included['lines']), prev_included
        assert '0.00' in prev_included['total'], prev_included

        # Confirm already_reflected -> delete should NOT ask for reversal choice (Item 05 / 17)
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.getElementById('mino-toast-host').textContent.includes('余额已包含')")
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('已含测试')).querySelectorAll('button')].find(b=>b.dataset.action==='delete').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        assert await evaluate("document.getElementById('delete-reversal-wrap').hidden") is True
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")

        # Item 20: Filter by direction=WITHDRAW -> filtered summary + account-level pending + off-filter jump button
        await evaluate("document.getElementById('cash-type').value='WITHDRAW';document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("document.querySelectorAll('#cash-table tbody tr').length === 1 && document.getElementById('cash-summary').textContent.includes('仅看出金')")
        sum_info = await evaluate("""(() => {
            const stats = [...document.querySelectorAll('#cash-summary .cash-stat')];
            return {
                sub0: stats[0].querySelector('.cash-stat-sub').textContent,
                depVal: stats[1].querySelector('.cash-stat-value').textContent,
                wdVal: stats[2].querySelector('.cash-stat-value').textContent,
                pendingVal: stats[3].querySelector('.cash-stat-value').textContent,
                pendingSub: stats[3].querySelector('.cash-stat-sub').textContent,
                jumpText: document.getElementById('cash-hidden-tasks-btn')?.textContent || '',
            };
        })()""")
        assert '仅看出金' in sum_info['sub0'], sum_info
        assert '0.00' in sum_info['depVal'] and '-¥100.00' in sum_info['wdVal'], sum_info
        assert '2\u00a0笔' == sum_info['pendingVal'], sum_info
        assert '正式净值写入暂停' in sum_info['pendingSub'], sum_info
        assert '查看筛选外待办 1\u00a0笔' in sum_info['jumpText'], sum_info

        # Clicking off-filter jump restores full filter and reveals hidden pending item
        await evaluate("document.getElementById('cash-hidden-tasks-btn').click()")
        await wait("document.getElementById('cash-type').value === '' && document.querySelectorAll('#cash-table tbody tr').length >= 3")

        # Mocked preview responses for: missing balance (Item 02), multi-target (Items 01, 16, 17), late voucher (Item 16), unknown blocker (Item 09), account-level FX backfill (Item 19)
        await evaluate("""(() => {
            window.__origFetchV18 = window.fetch;
            window.__v18Mode = 'missing_bal';
            window.__v18FxCalls = [];
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                if (s.endsWith('/preview')) {
                    if (window.__v18Mode === 'missing_bal') {
                        return new Response(JSON.stringify({
                            success: true, mode: 'apply', preview_hash: 'ph_miss',
                            target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: null }, delta: '-100.00', target_quantity: null }],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__v18Mode === 'multi_target') {
                        return new Response(JSON.stringify({
                            success: true, mode: 'apply', preview_hash: 'ph_multi',
                            target_rows: [
                                { target: { broker: '盈透证券', currency: 'USD' }, before: { quantity: '32000.00' }, delta: '-12000.00', target_quantity: '20000.00' },
                                { target: { broker: '中金财富', currency: 'USD' }, before: { quantity: '15000.00' }, delta: '12000.00', target_quantity: '27000.00' },
                            ],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__v18Mode === 'late_voucher') {
                        return new Response(JSON.stringify({
                            success: false, error_code: 'FUTU_VOUCHER_REQUIRED', message: '当前属于异常核对场景，请补充填写富途凭证编号',
                        }), { status: 422, headers: { 'Content-Type': 'application/json' } });
                    }
                }
                if (s.endsWith('/delete-preview')) {
                    const body = opts.body ? JSON.parse(opts.body) : {};
                    if (window.__v18Mode === 'del_missing') {
                        return new Response(JSON.stringify({
                            success: true, requires_reversal_choice: true, mode: 'apply',
                            target_rows: body.external_action ? [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '' }, delta: '100.00', target_quantity: null }] : [],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__v18Mode === 'del_multi') {
                        return new Response(JSON.stringify({
                            success: true, requires_reversal_choice: true, mode: 'apply',
                            target_rows: body.external_action ? [
                                { target: { broker: '盈透证券', currency: 'USD' }, before: { quantity: '20000.00' }, delta: '12000.00', target_quantity: '32000.00' },
                                { target: { broker: '中金财富', currency: 'USD' }, before: { quantity: '27000.00' }, delta: '-12000.00', target_quantity: '15000.00' },
                            ] : [],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                }
                if (s.endsWith('/reconcile-fx')) {
                    window.__v18FxCalls.push(s);
                    return new Response(JSON.stringify({ success: true, scanned: 1, backfilled: 1, still_pending: 0, timed_out: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows') && (!opts.method || opts.method === 'GET')) {
                    const resp = await window.__origFetchV18(url, opts);
                    const data = await resp.json();
                    if (window.__v18Mode === 'unknown_blocker') {
                        data.effects_available = false;
                        data.pending_effects = [];
                        data.nav_blockers = { account: 'lx', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: 0, total_blocker_count: 0, nav_paused: false, effects_available: false };
                    } else if (window.__v18Mode === 'pending_fx_scope') {
                        data.nav_blockers = { account: 'lx', pending_fx_count: 1, fx_gap_count: 0, pending_effect_count: 0, total_blocker_count: 1, nav_paused: true, effects_available: true };
                    }
                    return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchV18(url, opts);
            };
        })()""")

        # Item 02: Missing balance -> shows '—', disables confirm, shows retry button
        await evaluate("[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('出金筛选')).querySelectorAll('button')].find(b=>b.textContent==='确认影响').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-notice').hidden && !document.getElementById('effect-retry').hidden")
        miss_state = await evaluate("""({
            disabled: document.getElementById('effect-confirm').disabled,
            preview: document.getElementById('effect-preview-detail').textContent,
            notice: document.getElementById('effect-notice').textContent,
        })""")
        assert miss_state['disabled'] is True and '—' in miss_state['preview'] and '不完整' in miss_state['notice'], miss_state

        # Item 16: Multi-target preview -> renders 2 separate .cf-target cards and enables confirm
        await evaluate("window.__v18Mode='multi_target';document.getElementById('effect-retry').click()")
        await wait("!document.getElementById('effect-confirm').disabled && document.querySelectorAll('#effect-preview-detail .cf-target').length === 2")
        targets_txt = await evaluate("[...document.querySelectorAll('#effect-preview-detail .cf-target')].map(el => el.textContent)")
        assert '盈透证券' in targets_txt[0] and '-12,000.00' in targets_txt[0] and '20,000.00' in targets_txt[0], targets_txt
        assert '中金财富' in targets_txt[1] and '+12,000.00' in targets_txt[1] and '27,000.00' in targets_txt[1], targets_txt
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")

        # Item 16: Late voucher requirement revealed on 422 FUTU_VOUCHER_REQUIRED
        await evaluate("window.__v18Mode='late_voucher';[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('富途凭证')).querySelectorAll('button')].find(b=>b.textContent==='确认影响').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-voucher-wrap').hidden=true;document.getElementById('effect-posted-date').value='2026-07-26';document.getElementById('effect-arrival-confirmed').checked=true;document.getElementById('effect-arrival-confirmed').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-voucher-wrap').hidden && document.getElementById('effect-confirm').disabled")
        assert await evaluate("document.activeElement === document.getElementById('effect-reference')") is True
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")

        # Item 02 + 17: Delete preview missing balance blocks confirm; multi-target renders 2 targets
        await evaluate("window.__v18Mode='del_missing';[...[...document.querySelectorAll('#cash-table tbody tr')].find(r=>r.textContent.includes('出金筛选')).querySelectorAll('button')].find(b=>b.dataset.action==='delete').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-reversal-wrap').hidden")
        await evaluate("document.getElementById('delete-reversal-action').value='apply_delta';document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-delete-notice').hidden && !document.getElementById('delete-retry').hidden")
        assert await evaluate("document.getElementById('cash-delete-submit').disabled && document.getElementById('delete-preview-card').hidden && document.getElementById('cash-delete-notice').textContent.includes('余额缺失')") is True
        await evaluate("window.__v18Mode='del_multi';document.getElementById('delete-retry').click()")
        await wait("!document.getElementById('cash-delete-submit').disabled && document.querySelectorAll('#delete-preview-card .cf-target').length === 2")
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")

        # Item 09: Unknown effects_available=false visibly reports 净值写入状态待核实 (never 未发现净值阻断)
        await evaluate("window.__v18Mode='unknown_blocker';document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-summary').textContent.includes('净值写入状态待核实')")
        assert not await evaluate("document.getElementById('cash-nav-blocker').hidden")
        assert await evaluate("document.getElementById('cash-nav-blocker').textContent.includes('待核实')")

        # Item 19: Account-level FX backfill clearly states account scope and calls only /reconcile-fx
        await evaluate("window.__v18Mode='pending_fx_scope';document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("!!document.getElementById('cash-reconcile-fx-btn')")
        fx_bar_text = await evaluate("document.getElementById('cash-pending').textContent")
        assert '本账户' in fx_bar_text and '补齐本账户汇率' in fx_bar_text, fx_bar_text
        await evaluate("window.__v18Mode='normal';document.getElementById('cash-reconcile-fx-btn').click()")
        await wait("window.__v18FxCalls.length === 1 && document.getElementById('mino-toast-host').textContent.includes('已补齐本账户')")
        assert await evaluate("window.__v18FxCalls[0].endsWith('/api/accounts/lx/cash-flows/reconcile-fx')")
        await evaluate("window.fetch = window.__origFetchV18")

    harness.run_chrome_flow(tmp_path / 'chrome-v18-p1', flow, expected_network_statuses=(401, 422))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_cash_receipts_recheck_dedup_account_isolation_and_refresh_failure_chrome(tmp_path):
    """Covers V18 items 03, 04, 05, 06, 07, 08, 10, 11, 12, 13, 14, 15 via real Chrome workspace."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        # Install isolated fetch harness over real workspace APIs (no production writes)
        await evaluate("""(() => {
            window.__origFetchR = window.fetch;
            window.__writeCount = 0;
            window.__rState = {
                confirmMode: 'ledger',
                deleteMode: 'version_conflict',
                recheckPhase: 'still_pending',
                failNextCashGet: false,
            };
            const baseItem1 = {
                record_id: 'cf_rec_1', flow_date: '2026-12-18', broker: '中金财富', currency: 'CNY',
                flow_type: 'DEPOSIT', amount: '50000.00', exchange_rate: '1.0000', cny_amount: '50000.00',
                source: 'manual', remark: '主测试入金', is_pending_reconcile: false, updated_at_utc: '2026-12-18T08:00:00Z',
                can_modify: true, modify_blocked_reason: null, can_confirm_effect: true, delete_requires_reversal_choice: false,
                latest_effect: {
                    account: 'acct_primary', record_id: 'cf_rec_1', effect_id: 'eff_rec_1', version: 1,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: '2026-12-18', broker: '中金财富', currency: 'CNY', flow_type: 'DEPOSIT', display_amount: '50000.00',
                    deleted: false, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false,
                    futu_anomaly_reasons: [], operation_legs: [], can_confirm_effect: true,
                },
            };
            const baseItem2 = {
                record_id: 'cf_rec_2', flow_date: '2026-12-17', broker: '中金财富', currency: 'CNY',
                flow_type: 'WITHDRAW', amount: '-10000.00', exchange_rate: '1.0000', cny_amount: '-10000.00',
                source: 'manual', remark: '次测试出金', is_pending_reconcile: false, updated_at_utc: '2026-12-17T08:00:00Z',
                can_modify: true, modify_blocked_reason: null, can_confirm_effect: true, delete_requires_reversal_choice: false,
                latest_effect: {
                    account: 'acct_primary', record_id: 'cf_rec_2', effect_id: 'eff_rec_2', version: 1,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: '2026-12-17', broker: '中金财富', currency: 'CNY', flow_type: 'WITHDRAW', display_amount: '10000.00',
                    deleted: false, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false,
                    futu_anomaly_reasons: [], operation_legs: [], can_confirm_effect: true,
                },
            };
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const method = (opts.method || 'GET').toUpperCase();
                if (s.includes('/api/accounts/acct_primary/cash-flows') && method === 'GET') {
                    if (window.__rState.failNextCashGet) {
                        window.__rState.failNextCashGet = false;
                        return new Response(JSON.stringify({ success: false, error_code: 'PORTFOLIO_DB_UNAVAILABLE', message: '数据暂不可用' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const u = new URL(s, location.origin);
                    const ft = u.searchParams.get('flow_type') || '';
                    const it1 = structuredClone(baseItem1);
                    const it2 = structuredClone(baseItem2);
                    if (window.__rState.recheckPhase === 'mismatch_ver') {
                        it1.latest_effect.version = 2;
                        it1.latest_effect.state = 'applied';
                        it1.latest_effect.outcome_kind = 'balance_adjusted';
                    } else if (window.__rState.recheckPhase === 'matched_done') {
                        it1.latest_effect.state = 'applied';
                        it1.latest_effect.outcome_kind = 'balance_adjusted';
                        it1.latest_effect.outcome_detail = 'applied_delta';
                        it1.can_confirm_effect = false;
                    }
                    let items = [it1, it2];
                    if (window.__rState.recheckPhase === 'deleted_gone') items = [it1];
                    if (ft) items = items.filter(x => x.flow_type === ft);
                    const pendings = [it1, it2].filter(x => x.can_confirm_effect && (window.__rState.recheckPhase !== 'deleted_gone' || x.record_id !== 'cf_rec_2')).map(x => x.latest_effect);
                    return new Response(JSON.stringify({
                        success: true, account: 'acct_primary', available_years: [2026], effects_available: true,
                        summary_scope: ft ? 'filtered' : 'all',
                        summary: { completed_count: items.length, pending_reconcile_count: 0, total_deposit_cny: '50000.00', total_withdraw_cny: '-10000.00', net_cny: '40000.00' },
                        known_brokers: ['中金财富'],
                        pending_effects: pendings,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: pendings.length, total_blocker_count: pendings.length, nav_paused: pendings.length > 0, effects_available: true },
                        items,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/preview')) {
                    return new Response(JSON.stringify({
                        success: true, mode: 'apply', preview_hash: 'ph_r',
                        target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '100000.00' }, delta: '50000.00', target_quantity: '150000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/confirm')) {
                    window.__writeCount++;
                    const m = window.__rState.confirmMode;
                    if (m === 'ledger') {
                        return new Response(JSON.stringify({ success: false, error_code: 'LEDGER_MISMATCH', message: '账本不匹配' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (m === 'stale') {
                        return new Response(JSON.stringify({ success: false, error_code: 'EFFECT_PREVIEW_STALE', message: '预览依据已变化' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (m === 'accepted_202') {
                        return new Response(JSON.stringify({ success: true, latest_effect: { effect_id: 'eff_rec_1', version: 1, state: 'pending', outcome_kind: 'pending', outcome_detail: 'pending' } }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (m === 'replay_missing_evidence') {
                        return new Response(JSON.stringify({ success: true, already_applied: true, idempotent_replay: true, latest_effect: {} }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (m === 'already_finalized_409') {
                        return new Response(JSON.stringify({ success: false, error_code: 'EFFECT_ALREADY_FINALIZED', message: '该条现金影响此前已完成确认，请刷新查看最新状态' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (m === 'done_refresh_fail') {
                        window.__rState.failNextCashGet = true;
                        return new Response(JSON.stringify({ success: true, latest_effect: { effect_id: 'eff_rec_2', version: 1, state: 'applied', outcome_kind: 'balance_adjusted', outcome_detail: 'applied_delta' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                }
                if (s.endsWith('/delete-preview')) {
                    return new Response(JSON.stringify({ success: true, requires_reversal_choice: false, mode: 'record_only', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_rec_2') && method === 'DELETE') {
                    window.__writeCount++;
                    if (window.__rState.deleteMode === 'version_conflict') {
                        return new Response(JSON.stringify({ success: false, error_code: 'VERSION_CONFLICT', message: '版本冲突' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__rState.deleteMode === 'network_unknown') {
                        throw new TypeError('network down');
                    }
                }
                return window.__origFetchR(url, opts);
            };
            document.getElementById('cash-year').dispatchEvent(new Event('change'));
        })()""")
        await wait("document.querySelector('#cash-table tr[data-record-id=\"cf_rec_1\"]') !== null")

        # 1. Item 10: 409 LEDGER_MISMATCH locks fieldset and shows rejection; 409 STALE reveals retry
        await evaluate("document.querySelector('#cash-table tr[data-record-id=\"cf_rec_1\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("document.getElementById('effect-notice').textContent.includes('账本不匹配')")
        assert await evaluate("document.getElementById('effect-fieldset').disabled && document.getElementById('effect-retry').hidden") is True
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")

        await evaluate("window.__rState.confirmMode='stale';document.querySelector('#cash-table tr[data-record-id=\"cf_rec_1\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-retry').hidden && document.getElementById('effect-notice').textContent.includes('已变化')")

        # 2. Item 12 + 13 + 03 + 07: HTTP 202 accepted -> in-place '已受理', re-check still pending keeps '已受理' (no executing claim!), keyboard toggle/Esc, version mismatch stays unresolved, matched resolves with zero extra writes!
        await evaluate("window.__rState.confirmMode='accepted_202';document.getElementById('effect-retry').click()")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.querySelector('tr[data-record-id=\"cf_rec_1\"] .cf-fb-state')?.textContent === '已受理'")
        writes_before_recheck = await evaluate("window.__writeCount")
        # Expand detail via Enter/click, collapse via Escape (Item 13)
        await evaluate("document.querySelector('tr[data-record-id=\"cf_rec_1\"] .cf-fb-toggle').click()")
        await wait("document.querySelector('tr[data-record-id=\"cf_rec_1\"] .cf-fb-toggle').getAttribute('aria-expanded') === 'true'")
        assert await evaluate("document.getElementById('cf-detail-cf_rec_1').textContent.includes('尚无完成回执')")
        await evaluate("(() => { const b = document.querySelector('tr[data-record-id=\"cf_rec_1\"] .cf-fb-toggle'); b.focus(); b.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })); })()")
        await wait("document.querySelector('tr[data-record-id=\"cf_rec_1\"] .cf-fb-toggle').getAttribute('aria-expanded') === 'false'")

        # Item 14: Filter to WITHDRAW -> cf_rec_1 moves cleanly into ONE off-filter compact row in #cash-receipt-feed (deduped!)
        await evaluate("document.getElementById('cash-type').value='WITHDRAW';document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-receipt-feed').hidden && document.querySelectorAll('#cash-receipt-feed .cf-fb-mini').length === 1")
        assert await evaluate("document.querySelectorAll('#cf-check-cf_rec_1').length") == 1

        # Item 15: Switch to acct_secondary -> receipt completely isolated/hidden; switch back -> preserved!
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.getElementById('cash-receipt-feed').hidden && !document.getElementById('cf-check-cf_rec_1')")
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.querySelector('tr[data-record-id=\"cf_rec_1\"] #cf-check-cf_rec_1') !== null")

        # Item 03 + 07: Re-check when version differs (v2 vs v1) keeps unresolved and does NOT write
        await evaluate("window.__rState.recheckPhase='mismatch_ver';document.getElementById('cf-check-cf_rec_1').click()")
        await wait("document.getElementById('cf-detail-cf_rec_1').textContent.includes('版本已变化')")
        assert await evaluate("window.__writeCount") == writes_before_recheck

        # Re-check when exact match (account + record_id + effect_id + version=1) -> resolves cleanly with ~2.6s toast and zero writes!
        await evaluate("window.__rState.recheckPhase='matched_done';document.getElementById('cf-check-cf_rec_1').click()")
        await wait("!document.getElementById('cf-check-cf_rec_1') && document.getElementById('mino-toast-host').textContent.includes('已核实，余额已调整')")
        assert await evaluate("window.__writeCount") == writes_before_recheck

        # 3. Item 06: Confirmed write + refresh failure -> '已确认 · 刷新失败' with '刷新列表' button (zero writes on refresh!)
        await evaluate("window.__rState.confirmMode='done_refresh_fail';document.querySelector('#cash-table tr[data-record-id=\"cf_rec_2\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.querySelector('tr[data-record-id=\"cf_rec_2\"] .cf-fb-state')?.textContent === '已确认 · 刷新失败'")
        writes_before_refresh = await evaluate("window.__writeCount")
        assert await evaluate("document.getElementById('cf-check-cf_rec_2').textContent") == '刷新列表'
        await evaluate("document.getElementById('cf-check-cf_rec_2').click()")
        await wait("!document.getElementById('cf-check-cf_rec_2') && document.getElementById('mino-toast-host').textContent.includes('列表已刷新')")
        assert await evaluate("window.__writeCount") == writes_before_refresh

        # 4. Item 08: 409 EFFECT_ALREADY_FINALIZED locks modal without retry; replay with missing prior evidence keeps '原调整待核实'
        await evaluate("window.__rState.confirmMode='already_finalized_409';document.querySelector('#cash-table tr[data-record-id=\"cf_rec_2\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='already_reflected';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("document.getElementById('effect-notice').textContent.includes('此前已完成确认')")
        assert await evaluate("document.getElementById('effect-fieldset').disabled && document.getElementById('effect-retry').hidden") is True
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")

        await evaluate("window.__rState.confirmMode='replay_missing_evidence';document.querySelector('#cash-table tr[data-record-id=\"cf_rec_2\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.querySelector('tr[data-record-id=\"cf_rec_2\"] .cf-fb-state')?.textContent === '原调整待核实'")

        # 5. Narrow viewports (390/320) & dark theme regression for 4-card summary + in-place/off-filter receipts
        for width, height, mobile in [(390, 844, True), (320, 720, True)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': mobile})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': mobile})
            for theme in ('light', 'dark'):
                await evaluate(f"document.documentElement.dataset.theme='{theme}';window.dispatchEvent(new Event('resize'))")
                await evaluate("document.getElementById('cash-type').value='DEPOSIT';document.getElementById('cash-type').dispatchEvent(new Event('change'))")
                await wait("!document.getElementById('cash-receipt-feed').hidden && document.querySelectorAll('#cash-summary .cash-stat').length === 4")
                layout = await evaluate("""(() => {
                    const feedBtns = [...document.querySelectorAll('#cash-receipt-feed button')];
                    const minH = feedBtns.length ? Math.min(...feedBtns.map(b => b.getBoundingClientRect().height)) : 0;
                    return {
                        overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                        minH: Math.round(minH),
                        cards: document.querySelectorAll('#cash-summary .cash-stat').length,
                    };
                })()""")
                assert layout['overflowX'] == 0, (width, theme, layout)
                assert layout['minH'] >= 44, (width, theme, layout)
                assert layout['cards'] == 4, (width, theme, layout)

        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';window.dispatchEvent(new Event('resize'))")
        await evaluate("window.__origFetchR && (window.fetch = window.__origFetchR)")

    run_chrome_flow(tmp_path / 'chrome-v18-receipts', flow, expected_network_statuses=(401, 409, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_delete_uncertain_persists_when_row_vanishes_chrome(tmp_path):
    """Item 04 & 10 dedicated test: delete 409 conflict + delete network unknown stays unresolved when row disappears."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchD = window.fetch;
            window.__delMode = 'conflict';
            window.__rowGone = false;
            window.__delWrites = 0;
            const targetId = document.querySelector('#cash-table tbody tr[data-record-id]').dataset.recordId;
            window.__targetDelId = targetId;
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.endsWith('/delete-preview')) {
                    return new Response(JSON.stringify({ success: true, requires_reversal_choice: false, mode: 'record_only', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/' + encodeURIComponent(targetId)) && m === 'DELETE') {
                    window.__delWrites++;
                    if (window.__delMode === 'conflict') {
                        return new Response(JSON.stringify({ success: false, error_code: 'VERSION_CONFLICT', message: '该记录已被更新' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    throw new TypeError('connection dropped');
                }
                if (s.includes('/cash-flows') && m === 'GET' && window.__rowGone) {
                    const resp = await window.__origFetchD(url, opts);
                    const data = await resp.json();
                    data.items = (data.items || []).filter(r => r.record_id !== targetId);
                    data.pending_effects = (data.pending_effects || []).filter(e => e.record_id !== targetId);
                    return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchD(url, opts);
            };
        })()""")

        # 1. 409 VERSION_CONFLICT shows '刷新流水' retry button inside modal
        await evaluate("document.querySelector('#cash-table tbody tr[data-record-id] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("document.getElementById('cash-delete-notice').textContent.includes('流水已更新') && document.getElementById('delete-retry').textContent === '刷新流水'")

        # 2. Refresh row, then network drop on DELETE -> closes modal, renders '删除结果待核实'
        await evaluate("window.__delMode='drop';document.getElementById('delete-retry').click()")
        await wait("!document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && document.querySelector('.cf-fb-state')?.textContent === '删除结果待核实'")
        writes_now = await evaluate("window.__delWrites")

        # 3. Row disappears from server GET with no terminal endpoint -> re-check MUST STILL keep '删除结果待核实' & zero extra writes!
        await evaluate("window.__rowGone = true; document.getElementById('cf-check-' + window.__targetDelId).click()")
        await wait("document.getElementById('cf-detail-' + window.__targetDelId).textContent.includes('列表未见这笔流水')")
        assert await evaluate("document.querySelector('.cf-fb-state')?.textContent === '删除结果待核实'")
        assert await evaluate("window.__delWrites") == writes_now
        await evaluate("window.fetch = window.__origFetchD")

    run_chrome_flow(tmp_path / 'chrome-v18-del-uncertain', flow, expected_network_statuses=(401, 409))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_review_findings_01_02_03_04_05_06_07_08_chrome(tmp_path):
    """Regression suite locking down all 8 findings from docs/reviews/code-review-20261228-001407.md."""
    async def flow(send, evaluate, wait):
        import asyncio

        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchF = window.fetch;
            window.__fState = {
                deleteCalls: [],
                confirmCalls: 0,
                delayCashGet: false,
                releaseCashGet: null,
                rejectNextCashGet: false,
                failFilteredCashGet: false,
                deleteMode: 'conflict_a',
                editMode: '202_scan',
                scanPhase: 'old_effect',
                recheckConfirmPhase: 'still_pending',
                previewMode: 'neg_keep',
                delPreviewMode: 'neg_keep',
                fxMode: 'zero_timeout_refresh_fail',
                unknownBlocker: false,
                deletedRec2Visible: false,
                extraPending: true,
            };
            const mkItem = (id, remark, amt, flowType, effId, ver, state, outcome, canConfirm) => ({
                record_id: id, flow_date: '2026-12-18', broker: '中金财富', currency: 'CNY',
                flow_type: flowType, amount: amt, exchange_rate: '1.0000', cny_amount: amt,
                source: 'manual', remark, is_pending_reconcile: false, updated_at_utc: '2026-12-18T08:00:00Z',
                can_modify: true, modify_blocked_reason: null, can_confirm_effect: canConfirm, delete_requires_reversal_choice: true,
                latest_effect: {
                    account: 'acct_primary', record_id: id, effect_id: effId, version: ver,
                    state, mode: 'apply', outcome_kind: outcome, outcome_detail: outcome === 'balance_adjusted' ? 'applied_delta' : 'pending',
                    flow_date: '2026-12-18', broker: '中金财富', currency: 'CNY', flow_type: flowType,
                    display_amount: String(amt).replace(/^-/, ''), deleted: false,
                    requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false,
                    futu_anomaly_reasons: [], operation_legs: [], can_confirm_effect: canConfirm,
                },
            });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const method = (opts.method || 'GET').toUpperCase();
                if (s.includes('/api/accounts/acct_primary/cash-flows') && method === 'GET') {
                    const u = new URL(s, location.origin);
                    const hasFilter = u.searchParams.has('year') || u.searchParams.has('flow_type');
                    if (window.__fState.delayCashGet) {
                        window.__fState.delayCashGet = false;
                        await new Promise((resolve, reject) => {
                            window.__fState.releaseCashGet = (shouldReject = false) => shouldReject ? reject(new TypeError('aborted')) : resolve();
                        });
                    }
                    if (window.__fState.rejectNextCashGet) {
                        window.__fState.rejectNextCashGet = false;
                        return new Response(JSON.stringify({ success: false, error_code: 'PORTFOLIO_DB_UNAVAILABLE', message: '暂不可用' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (hasFilter && window.__fState.failFilteredCashGet) {
                        window.__fState.failFilteredCashGet = false;
                        return new Response(JSON.stringify({ success: false, error_code: 'PORTFOLIO_DB_UNAVAILABLE', message: '二次刷新失败' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const ft = u.searchParams.get('flow_type') || '';
                    const itA = mkItem('cf_a', '甲流水备注', '50000.00', 'DEPOSIT', 'eff_a_1', 1, 'applied', 'balance_adjusted', false);
                    itA.latest_effect.remark = '甲流水备注';
                    if (window.__fState.scanPhase === 'new_row_old_eff') {
                        itA.amount = '60000.00';
                        itA.cny_amount = '60000.00';
                    } else if (window.__fState.scanPhase === 'new_row_wrong_eff') {
                        itA.amount = '60000.00';
                        itA.cny_amount = '60000.00';
                        itA.latest_effect = { ...itA.latest_effect, effect_id: 'eff_a_2', version: 2, display_amount: '50000.00', state: 'pending', outcome_kind: 'pending', can_confirm_effect: true };
                        itA.can_confirm_effect = true;
                    } else if (window.__fState.scanPhase === 'new_scheduled') {
                        itA.amount = '60000.00';
                        itA.cny_amount = '60000.00';
                        itA.latest_effect = { ...itA.latest_effect, effect_id: 'eff_a_2', version: 2, display_amount: '60000.00', remark: '甲流水备注', state: 'scheduled', outcome_kind: 'pending', can_confirm_effect: false };
                        itA.can_confirm_effect = false;
                    } else if (window.__fState.scanPhase === 'remark_old_eff') {
                        itA.amount = '60000.00';
                        itA.cny_amount = '60000.00';
                        itA.remark = '仅改备注';
                        itA.latest_effect = { ...itA.latest_effect, effect_id: 'eff_a_2', version: 2, display_amount: '60000.00', remark: '甲流水备注', state: 'scheduled', outcome_kind: 'pending', can_confirm_effect: false };
                        itA.can_confirm_effect = false;
                    } else if (window.__fState.scanPhase === 'remark_new_eff') {
                        itA.amount = '60000.00';
                        itA.cny_amount = '60000.00';
                        itA.remark = '仅改备注';
                        itA.latest_effect = { ...itA.latest_effect, effect_id: 'eff_a_3', version: 3, display_amount: '60000.00', remark: '仅改备注', state: 'pending', mode: 'record_only', outcome_kind: 'pending', can_confirm_effect: true };
                        itA.can_confirm_effect = true;
                    }
                    const itB = mkItem('cf_b', '乙流水备注', '50000.00', 'DEPOSIT', 'eff_b_1', 1, 'pending', 'pending', true);
                    if (window.__fState.recheckConfirmPhase === 'matched_done') {
                        itB.latest_effect = { ...itB.latest_effect, state: 'applied', outcome_kind: 'balance_adjusted', outcome_detail: 'applied_delta', can_confirm_effect: false };
                        itB.can_confirm_effect = false;
                    }
                    const itC = mkItem('cf_c', '丙删除流水', '-10000.00', 'WITHDRAW', 'eff_c_1', 1, 'applied', 'balance_adjusted', false);
                    let items = window.__fState.deletedRec2Visible ? [itA, itB] : [itA, itB, itC];
                    if (window.__fState.unknownBlocker) {
                        items = items.map(x => ({ ...x, latest_effect: null, can_confirm_effect: false }));
                    }
                    if (ft) items = items.filter(x => x.flow_type === ft);
                    const pendings = [];
                    if (window.__fState.extraPending && itB.can_confirm_effect) pendings.push(itB.latest_effect);
                    if (window.__fState.deletedRec2Visible) {
                        pendings.push({
                            account: 'acct_primary', record_id: 'cf_c', effect_id: 'eff_del_c', version: 2,
                            state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                            flow_date: '2026-12-18', broker: '中金财富', currency: 'CNY', flow_type: 'WITHDRAW',
                            display_amount: '10000.00', deleted: true, requires_external_action: true,
                            requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [], operation_legs: [], can_confirm_effect: true,
                        });
                    }
                    const pendingFxCount = window.__fState.fxMode !== 'done' ? 2 : 0;
                    const blockers = window.__fState.unknownBlocker
                        ? { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: 0, total_blocker_count: 0, nav_paused: false, effects_available: false }
                        : { account: 'acct_primary', pending_fx_count: pendingFxCount, fx_gap_count: 0, pending_effect_count: pendings.length, total_blocker_count: pendings.length + pendingFxCount, nav_paused: (pendings.length + pendingFxCount) > 0, effects_available: true };
                    return new Response(JSON.stringify({
                        success: true, account: 'acct_primary', available_years: [2026],
                        effects_available: !window.__fState.unknownBlocker,
                        summary_scope: ft ? 'filtered' : 'all',
                        summary: { completed_count: items.length, pending_reconcile_count: 0, total_deposit_cny: '100000.00', total_withdraw_cny: '-10000.00', net_cny: '90000.00' },
                        known_brokers: ['中金财富'],
                        pending_effects: window.__fState.unknownBlocker ? [] : pendings,
                        nav_blockers: blockers,
                        items,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/delete-preview')) {
                    const body = opts.body ? JSON.parse(opts.body) : {};
                    if (!body.external_action) {
                        return new Response(JSON.stringify({ success: true, requires_reversal_choice: true, mode: 'apply', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (body.external_action === 'already_reflected' && window.__fState.delPreviewMode === 'neg_keep') {
                        return new Response(JSON.stringify({
                            success: true, requires_reversal_choice: true, mode: 'apply',
                            target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '-50.00' }, delta: '50000.00', target_quantity: '-50.00' }],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (body.external_action === 'apply_delta' && window.__fState.delPreviewMode === 'neg_adjust') {
                        return new Response(JSON.stringify({
                            success: true, requires_reversal_choice: true, mode: 'apply',
                            target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '0.00' }, delta: '-50.00', target_quantity: '-50.00' }],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({
                        success: true, requires_reversal_choice: true, mode: 'apply',
                        target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '100000.00' }, delta: '-50000.00', target_quantity: '50000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/') && method === 'DELETE') {
                    window.__fState.deleteCalls.push(s);
                    if (window.__fState.deleteMode === 'conflict_a' && s.endsWith('/cf_a')) {
                        return new Response(JSON.stringify({ success: false, error_code: 'VERSION_CONFLICT', message: '版本冲突' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__fState.deleteMode === 'pending_reconcile_fail_refresh' && s.endsWith('/cf_c')) {
                        window.__fState.rejectNextCashGet = true;
                        window.__fState.deletedRec2Visible = true;
                        return new Response(JSON.stringify({
                            success: true, deleted: true, reversal_status: 'pending_reconcile',
                            latest_effect: { effect_id: 'eff_del_c', version: 2, state: 'pending', deleted: true },
                        }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({ success: true, deleted: true, reversal_status: 'completed' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_a') && method === 'PATCH') {
                    return new Response(JSON.stringify({ success: true, record_id: 'cf_a', discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/preview')) {
                    const body = opts.body ? JSON.parse(opts.body) : {};
                    if (body.external_action === 'already_reflected' && window.__fState.previewMode === 'neg_keep') {
                        return new Response(JSON.stringify({
                            success: true, mode: 'apply', preview_hash: 'ph_neg_keep',
                            target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '-50.00' }, delta: '50000.00', target_quantity: '-50.00' }],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (body.external_action === 'apply_delta' && window.__fState.previewMode === 'neg_adjust') {
                        return new Response(JSON.stringify({
                            success: true, mode: 'apply', preview_hash: 'ph_neg_adj',
                            target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '0.00' }, delta: '-50.00', target_quantity: '-50.00' }],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({
                        success: true, mode: 'apply', preview_hash: 'ph_ok',
                        target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '100000.00' }, delta: '50000.00', target_quantity: '150000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/confirm')) {
                    window.__fState.confirmCalls++;
                    return new Response(JSON.stringify({ success: true, latest_effect: { effect_id: 'eff_b_1', version: 1, state: 'pending', outcome_kind: 'pending', outcome_detail: 'pending' } }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/reconcile-fx')) {
                    const m = window.__fState.fxMode;
                    if (m === 'zero_timeout_refresh_fail') {
                        window.__fState.rejectNextCashGet = true;
                        return new Response(JSON.stringify({ success: true, scanned: 2, backfilled: 0, still_pending: 2, timed_out: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (m === 'partial_timeout') {
                        return new Response(JSON.stringify({ success: true, scanned: 3, backfilled: 1, still_pending: 2, timed_out: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({ success: true, scanned: 0, backfilled: 0, still_pending: 0, timed_out: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchF(url, opts);
            };
            document.getElementById('cash-year').dispatchEvent(new Event('change'));
        })()""")
        await wait("document.querySelector('#cash-table tr[data-record-id=\"cf_c\"]') !== null")

        # --- Finding 06: Existing negative balance (-50 -> -50) allowed for already_reflected; 0 -> -50 blocked for apply_delta (both dialogs) ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_b\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='already_reflected';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled && document.getElementById('effect-preview-detail').textContent.includes('-50.00')")
        await evaluate("window.__fState.previewMode='neg_adjust';document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('effect-confirm').disabled && document.getElementById('effect-notice').textContent.includes('调整后余额为负')")
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")

        await evaluate("document.querySelector('tr[data-record-id=\"cf_a\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-reversal-wrap').hidden")
        await evaluate("document.getElementById('delete-reversal-action').value='already_reflected';document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-delete-submit').disabled && document.getElementById('delete-preview-card').textContent.includes('-50.00')")
        await evaluate("window.__fState.delPreviewMode='neg_adjust';document.getElementById('delete-reversal-action').value='apply_delta';document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-delete-submit').disabled && document.getElementById('cash-delete-notice').textContent.includes('冲销后余额将为负数')")

        # --- Finding 01: Stale refresh on row A must NEVER overwrite row B delete dialog ---
        await evaluate("window.__fState.delPreviewMode='normal';document.getElementById('delete-retry').click()")
        await wait("!document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-retry').hidden && document.getElementById('delete-retry').textContent === '刷新流水'")
        await evaluate("window.__fState.delayCashGet=true;document.getElementById('delete-retry').click()")
        await wait("typeof window.__fState.releaseCashGet === 'function'")
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")
        await evaluate("document.querySelector('tr[data-record-id=\"cf_b\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open")
        await evaluate("document.getElementById('delete-reversal-action').value='already_reflected';document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-delete-submit').disabled")
        # Release row A's delayed GET -> row B must stay intact and DELETE must hit cf_b, NEVER cf_a!
        await evaluate("window.__fState.releaseCashGet(false)")
        await asyncio.sleep(0.15)
        await evaluate("window.__fState.deleteCalls.length = 0;document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && window.__fState.deleteCalls.length === 1")
        assert await evaluate("window.__fState.deleteCalls[0].endsWith('/cf_b')") is True

        # --- Finding 02 (R1) + Finding 01 (R2): Edit returning 202 must verify BOTH saved row facts AND matching new effect (including remark!) ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_a\"] button[data-action=\"edit\"]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-amount').value='60000';document.getElementById('cash-save').click()")
        await wait("!document.getElementById('cash-drawer').open && document.querySelector('tr[data-record-id=\"cf_a\"] .cf-fb-state')?.textContent === '修改已保存 · 等待扫描'")
        # 1) Old row (50000) -> stays waiting
        await evaluate("document.getElementById('cf-check-cf_a').click()")
        await wait("document.getElementById('cf-detail-cf_a').textContent.includes('暂未反映本次修改后的流水内容')")
        # 2) New row (60000) + old effect (eff_a_1 v1) -> stays waiting
        await evaluate("window.__fState.scanPhase='new_row_old_eff';document.getElementById('cf-check-cf_a').click()")
        await wait("document.getElementById('cf-detail-cf_a').textContent.includes('修改前的旧影响记录')")
        # 3) New row (60000) + unrelated new version (display_amount still 50000) -> stays waiting
        await evaluate("window.__fState.scanPhase='new_row_wrong_eff';document.getElementById('cf-check-cf_a').click()")
        await wait("document.getElementById('cf-detail-cf_a').textContent.includes('与本次保存内容不匹配')")
        # 4) New row (60000) + matching new effect in scheduled state -> resolves accurately as '暂不可确认'
        await evaluate("window.__fState.scanPhase='new_scheduled';document.getElementById('cf-check-cf_a').click()")
        await wait("!document.getElementById('cf-check-cf_a') && document.getElementById('mino-toast-host').textContent.includes('新影响暂不可确认')")

        # Remark-only edit participates in source_hash: old effect MUST stay waiting until matching new effect arrives!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_a\"] button[data-action=\"edit\"]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-remark').value='仅改备注';document.getElementById('cash-save').click()")
        await wait("!document.getElementById('cash-drawer').open && document.querySelector('tr[data-record-id=\"cf_a\"] .cf-fb-state')?.textContent === '修改已保存 · 等待扫描'")
        await evaluate("window.__fState.scanPhase='remark_old_eff';document.getElementById('cf-check-cf_a').click()")
        await wait("document.getElementById('cf-detail-cf_a').textContent.includes('修改前的旧影响记录')")
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_a\"] .cf-fb-state')?.textContent === '修改已保存 · 等待扫描'") is True
        await evaluate("window.__fState.scanPhase='remark_new_eff';document.getElementById('cf-check-cf_a').click()")
        await wait("!document.getElementById('cf-check-cf_a') && document.getElementById('mino-toast-host').textContent.includes('可核对修改后的现金影响')")

        # --- Finding 07: Account FX backfill truthful messaging (0+timeout+refresh fail, partial+timeout, no candidates) ---
        await evaluate("window.__fState.fxMode='zero_timeout_refresh_fail';document.getElementById('cash-reconcile-fx-btn').click()")
        await wait("document.querySelector('#cash-receipt-feed .cf-fb-state')?.textContent === '补汇已返回 · 刷新失败'")
        fx_detail = await evaluate("document.getElementById('cf-detail-__fx_acct_primary').textContent")
        assert '超时' in fx_detail and '补齐 0' in fx_detail and '仍有 2' in fx_detail and '已完成' not in fx_detail and '暂无报价' not in fx_detail, fx_detail
        await evaluate("document.getElementById('cf-check-__fx_acct_primary').click()")
        await wait("!document.getElementById('cf-check-__fx_acct_primary')")

        await evaluate("window.__fState.fxMode='partial_timeout';document.getElementById('cash-reconcile-fx-btn').click()")
        await wait("document.getElementById('mino-toast-host').textContent.includes('本次补汇超时')")
        partial_toast = await evaluate("document.getElementById('mino-toast-host').textContent")
        assert '已补齐本账户 1' in partial_toast and '仍有 2' in partial_toast and '暂无报价' not in partial_toast, partial_toast

        await evaluate("window.__fState.fxMode='none';document.getElementById('cash-reconcile-fx-btn').click()")
        await wait("document.getElementById('mino-toast-host').textContent.includes('当前无待补汇率记录')")
        await evaluate("window.__fState.fxMode='done';document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-reconcile-fx-btn')")

        # --- Finding 03: DELETE 202 pending_reconcile + list refresh failure keeps recovery receipt & disables old delete ---
        await evaluate("window.__fState.deleteCalls.length=0;window.__fState.deleteMode='pending_reconcile_fail_refresh';document.querySelector('tr[data-record-id=\"cf_c\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open")
        await evaluate("document.getElementById('delete-reversal-action').value='apply_delta';document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && document.querySelector('tr[data-record-id=\"cf_c\"] .cf-fb-state')?.textContent === '已删除 · 刷新失败'")
        # Old delete icon must NOT exist on stale cf_c row
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_c\"] button[data-action=\"delete\"]') === null") is True
        # Clicking 刷新列表 recovers cleanly, focuses the EXACT deleted effect (eff_del_c), NOT cf_b's pending bar, with zero extra DELETE!
        await evaluate("document.getElementById('cf-check-cf_c').click()")
        await wait("!document.getElementById('cf-check-cf_c') && document.activeElement?.dataset?.effectId === 'eff_del_c'")
        assert await evaluate("window.__fState.deleteCalls.length === 1") is True

        # --- Findings 04, 05 & 08: Confirm 202 -> A->B->A in-flight recheck unlock + blocker focus after dedup + second GET fail never exposes stale write button ---
        await evaluate("window.__fState.deletedRec2Visible=false;document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("!document.querySelector('#cash-pending button[data-effect-id=\"eff_del_c\"]')")
        await evaluate("document.querySelector('tr[data-record-id=\"cf_b\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("window.__fState.previewMode='ok';document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.querySelector('tr[data-record-id=\"cf_b\"] .cf-fb-state')?.textContent === '已受理'")

        # Finding 08: #cash-pending is now hidden via dedup, yet #cash-blocker-focus is visible and focuses #cf-check-cf_b via keyboard Enter!
        assert await evaluate("document.getElementById('cash-pending').hidden && !document.getElementById('cash-blocker-focus').hidden") is True
        await evaluate("document.getElementById('cash-blocker-focus').focus()")
        await send('Input.dispatchKeyEvent', {'type': 'rawKeyDown', 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13, 'nativeVirtualKeyCode': 13})
        await send('Input.dispatchKeyEvent', {'type': 'char', 'text': '\r', 'unmodifiedText': '\r', 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13})
        await send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13, 'nativeVirtualKeyCode': 13})
        await wait("document.activeElement === document.getElementById('cf-check-cf_b')")

        # Finding 05: Start recheck in flight -> switch A->B->A -> release old promise (both resolve & reject) -> button MUST be enabled!
        for should_reject in ('false', 'true'):
            await evaluate("window.__fState.releaseCashGet=null;window.__fState.delayCashGet=true;document.getElementById('cf-check-cf_b').click()")
            await wait("typeof window.__fState.releaseCashGet === 'function' && document.getElementById('cf-check-cf_b').disabled")
            await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_secondary'; el.dispatchEvent(new Event('change')); })()")
            await wait("!document.getElementById('cf-check-cf_b')")
            await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_primary'; el.dispatchEvent(new Event('change')); })()")
            await wait("document.getElementById('cf-check-cf_b') !== null")
            assert await evaluate("!document.getElementById('cf-check-cf_b').disabled") is True
            await evaluate(f"window.__fState.releaseCashGet({should_reject})")
            await asyncio.sleep(0.15)
            assert await evaluate("!document.getElementById('cf-check-cf_b').disabled") is True

        # Finding 04: First unfiltered GET proves matched_done, second filtered GET fails (503) -> MUST keep '已核实 · 刷新失败', MUST NOT expose stale 确认影响/编辑/删除!
        await evaluate("document.getElementById('cash-year').value='2026';document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cf-check-cf_b') !== null")
        confirm_before = await evaluate("window.__fState.confirmCalls")
        await evaluate("window.__fState.recheckConfirmPhase='matched_done';window.__fState.failFilteredCashGet=true;document.getElementById('cf-check-cf_b').click()")
        await wait("document.querySelector('tr[data-record-id=\"cf_b\"] .cf-fb-state')?.textContent === '已核实 · 刷新失败'")
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_b\"] .row-act.is-primary') === null && document.querySelector('tr[data-record-id=\"cf_b\"] button[data-action=\"delete\"]') === null") is True
        assert await evaluate("document.getElementById('cf-check-cf_b').textContent === '刷新列表'") is True
        await evaluate("document.getElementById('cf-check-cf_b').click()")
        await wait("!document.getElementById('cf-check-cf_b') && document.getElementById('mino-toast-host').textContent.includes('列表已刷新')")
        assert await evaluate("window.__fState.confirmCalls") == confirm_before

        # Finding 08 (part 2): When effects_available=false (no actionable control), #cash-blocker-focus is hidden!
        await evaluate("window.__fState.unknownBlocker=true;document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-nav-blocker').hidden && document.getElementById('cash-nav-blocker').textContent.includes('待核实')")
        assert await evaluate("document.getElementById('cash-blocker-focus').hidden") is True
        await evaluate("window.fetch = window.__origFetchF")

    run_chrome_flow(tmp_path / 'chrome-v18-f01-08', flow, expected_network_statuses=(401, 409, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_narrow_320_summary_overlap_toast_and_keyboard_chrome(tmp_path):
    """Covers 320px side-by-side summary + long amount no overflow, pending-FX/receipt overlap honesty, real keyboard Escape, and ~2.6s toast disappearance."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchL = window.fetch;
            window.__lMode = 'normal';
            const it1 = {
                record_id: 'cf_l1', flow_date: '2026-12-18', broker: '中金财富', currency: 'CNY',
                flow_type: 'DEPOSIT', amount: '50000.00', exchange_rate: '1.0000', cny_amount: '50000.00',
                source: 'manual', remark: '正常入金', is_pending_reconcile: false, updated_at_utc: '2026-12-18T08:00:00Z',
                can_modify: true, modify_blocked_reason: null, can_confirm_effect: true, delete_requires_reversal_choice: false,
                latest_effect: {
                    account: 'acct_primary', record_id: 'cf_l1', effect_id: 'eff_l1', version: 1,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: '2026-12-18', broker: '中金财富', currency: 'CNY', flow_type: 'DEPOSIT', display_amount: '50000.00',
                    deleted: false, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false,
                    futu_anomaly_reasons: [], operation_legs: [], can_confirm_effect: true,
                },
            };
            const it2 = {
                record_id: 'cf_l2', flow_date: '2026-12-17', broker: '中金财富', currency: 'CNY',
                flow_type: 'WITHDRAW', amount: '-123456789.00', exchange_rate: '1.0000', cny_amount: '-123456789.00',
                source: 'manual', remark: '超大出金', is_pending_reconcile: false, updated_at_utc: '2026-12-17T08:00:00Z',
                can_modify: true, modify_blocked_reason: null, can_confirm_effect: true, delete_requires_reversal_choice: false,
                latest_effect: {
                    account: 'acct_primary', record_id: 'cf_l2', effect_id: 'eff_l2', version: 1,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: '2026-12-17', broker: '中金财富', currency: 'CNY', flow_type: 'WITHDRAW', display_amount: '123456789.00',
                    deleted: false, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false,
                    futu_anomaly_reasons: [], operation_legs: [], can_confirm_effect: true,
                },
            };
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'GET') {
                    const u = new URL(s, location.origin);
                    const ft = u.searchParams.get('flow_type') || '';
                    let items = [structuredClone(it1), structuredClone(it2)];
                    if (ft) items = items.filter(x => x.flow_type === ft);
                    const overlap = window.__lMode === 'overlap';
                    const pendings = overlap ? [] : [it1.latest_effect, it2.latest_effect];
                    const fxCnt = overlap ? 1 : 0;
                    return new Response(JSON.stringify({
                        success: true, account: 'acct_primary', available_years: [2026], effects_available: true,
                        summary_scope: ft ? 'filtered' : 'all',
                        summary: { completed_count: items.length, pending_reconcile_count: 0, total_deposit_cny: '50000.00', total_withdraw_cny: '-123456789.00', net_cny: '-123406789.00' },
                        known_brokers: ['中金财富'],
                        pending_effects: pendings,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: fxCnt, fx_gap_count: 0, pending_effect_count: pendings.length, total_blocker_count: pendings.length + fxCnt, nav_paused: (pendings.length + fxCnt) > 0, effects_available: true },
                        items,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/preview')) {
                    return new Response(JSON.stringify({
                        success: true, mode: 'apply', preview_hash: 'ph_l',
                        target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '200000000.00' }, delta: '50000.00', target_quantity: '200050000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/confirm')) {
                    if (s.includes('eff_l1')) {
                        return new Response(JSON.stringify({ success: true, latest_effect: { effect_id: 'eff_l1', version: 1, state: 'pending', outcome_kind: 'pending', outcome_detail: 'pending' } }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({ success: true, latest_effect: { effect_id: 'eff_l2', version: 1, state: 'applied', outcome_kind: 'balance_adjusted', outcome_detail: 'applied_delta' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchL(url, opts);
            };
            document.getElementById('cash-year').dispatchEvent(new Event('change'));
        })()""")
        await wait("document.querySelector('tr[data-record-id=\"cf_l2\"]') !== null")

        # 1. Trigger 202 unresolved receipt on cf_l1 + real keyboard Enter/Escape toggle + terminal confirm ~2.6s toast disappearance on cf_l2
        await evaluate("document.querySelector('tr[data-record-id=\"cf_l1\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.querySelector('tr[data-record-id=\"cf_l1\"] .cf-fb-state')?.textContent === '已受理'")

        # Real CDP Enter opens detail, real CDP Escape closes detail and keeps focus on toggle
        await evaluate("document.querySelector('tr[data-record-id=\"cf_l1\"] .cf-fb-toggle').focus()")
        await send('Input.dispatchKeyEvent', {'type': 'rawKeyDown', 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13, 'nativeVirtualKeyCode': 13})
        await send('Input.dispatchKeyEvent', {'type': 'char', 'text': '\r', 'unmodifiedText': '\r', 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13})
        await send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13, 'nativeVirtualKeyCode': 13})
        await wait("document.querySelector('tr[data-record-id=\"cf_l1\"] .cf-fb-toggle').getAttribute('aria-expanded') === 'true'")
        await send('Input.dispatchKeyEvent', {'type': 'keyDown', 'key': 'Escape', 'code': 'Escape', 'windowsVirtualKeyCode': 27})
        await send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': 'Escape', 'code': 'Escape', 'windowsVirtualKeyCode': 27})
        await wait("document.querySelector('tr[data-record-id=\"cf_l1\"] .cf-fb-toggle').getAttribute('aria-expanded') === 'false' && document.activeElement === document.querySelector('tr[data-record-id=\"cf_l1\"] .cf-fb-toggle')")

        # Terminal confirm on cf_l2 -> ~2.6s toast appears and auto-removes while cf_l1 receipt stays intact!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_l2\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("document.querySelectorAll('#mino-toast-host .mino-toast').length === 1")
        await wait("document.querySelectorAll('#mino-toast-host .mino-toast').length === 0", timeout=5.0)
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_l1\"] .cf-fb-state')?.textContent === '已受理'") is True

        # 2. Overlap honesty: filter to WITHDRAW with hidden pending_fx_count=1 and off-filter cf_l1 receipt (not in pending_effects) -> card 4 shows '—' (no fabricated count!)
        await evaluate("window.__lMode='overlap';document.getElementById('cash-type').value='WITHDRAW';document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-receipt-feed').hidden && document.querySelectorAll('#cash-summary .cash-stat').length === 4")
        overlap_info = await evaluate("""(() => {
            const stats = [...document.querySelectorAll('#cash-summary .cash-stat')];
            return {
                val: stats[3].querySelector('.cash-stat-value').textContent,
                jump: document.getElementById('cash-hidden-tasks-btn')?.textContent || '',
            };
        })()""")
        assert overlap_info['val'] == '—', overlap_info
        assert overlap_info['jump'] == '查看筛选外待办', overlap_info

        # 3. 320px narrow screen layout (light & dark): cards 3 & 4 side-by-side + huge long amount has zero horizontal overflow!
        await send('Emulation.setDeviceMetricsOverride', {'width': 320, 'height': 720, 'deviceScaleFactor': 1, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        for theme in ('light', 'dark'):
            await evaluate(f"document.documentElement.dataset.theme='{theme}';window.dispatchEvent(new Event('resize'))")
            geom = await evaluate("""(() => {
                const rects = [...document.querySelectorAll('#cash-summary .cash-stat')].map(el => {
                    const r = el.getBoundingClientRect();
                    return { top: Math.round(r.top), left: Math.round(r.left), right: Math.round(r.right), width: Math.round(r.width) };
                });
                return {
                    rects,
                    overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                    addBtnTop: Math.round(document.getElementById('cash-add-deposit-btn').getBoundingClientRect().top),
                };
            })()""")
            r0, r1, r2, r3 = geom['rects']
            assert geom['overflowX'] == 0, (theme, geom)
            assert r0['width'] > r2['width'] * 1.5 and r1['width'] > r2['width'] * 1.5, (theme, geom)
            assert abs(r2['top'] - r3['top']) <= 1 and r3['left'] >= r2['right'] - 1, (theme, geom)

        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light';window.dispatchEvent(new Event('resize'))")
        await evaluate("window.fetch = window.__origFetchL")

    run_chrome_flow(tmp_path / 'chrome-v18-320-toast', flow, expected_network_statuses=(401,))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r2_review_findings_02_to_09_and_effects_unavailable_chrome(tmp_path):
    """Scenario regressions for docs/reviews/code-review-20261228-003413.md (#02-#09 + effects_available=false count)."""
    async def flow(send, evaluate, wait):
        import asyncio

        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.documentElement.dataset.theme='light'")

        # --- #06: Background load on #overview -> navigating to Cash Flow MUST immediately show #cash-blocker-focus ---
        await evaluate("""(() => {
            window.__origFetchR2 = window.fetch;
            window.__r2 = {
                delVersion: 'v1',
                delReturns202: false,
                delRefreshEmptyEffectsUnavailable: false,
                confirmMode: 'comp_pending',
                delayNextGet: false,
                releaseGet1: null,
                failNextFilterGet: false,
                failNextGet: false,
                delayVoucherPreview: false,
                releaseVoucherPreview: null,
                fxDelay: false,
                releaseFx: null,
                fxPosts: 0,
                fxCount: 2,
                effectsUnavailableWithFx: false,
            };
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'GET') {
                    const u = new URL(s, location.origin);
                    const hasFilter = u.searchParams.has('flow_type') || u.searchParams.has('year');
                    if (window.__r2.delayNextGet) {
                        window.__r2.delayNextGet = false;
                        await new Promise(resolve => { window.__r2.releaseGet1 = resolve; });
                    }
                    if (hasFilter && window.__r2.failNextFilterGet) {
                        window.__r2.failNextFilterGet = false;
                        return new Response(JSON.stringify({ success: false, error_code: 'PORTFOLIO_DB_UNAVAILABLE', message: '筛选失败' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r2.failNextGet) {
                        window.__r2.failNextGet = false;
                        return new Response(JSON.stringify({ success: false, error_code: 'PORTFOLIO_DB_UNAVAILABLE', message: '列表失败' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const v2 = window.__r2.delVersion === 'v2';
                    const futuV3 = window.__r2.delVersion === 'v3_futu';
                    const it1 = {
                        record_id: 'cf_r2_1', flow_date: '2026-12-18',
                        broker: futuV3 ? '富途' : '中金财富',
                        currency: 'CNY',
                        flow_type: v2 ? 'WITHDRAW' : 'DEPOSIT',
                        amount: v2 ? '-100.00' : '100.00',
                        exchange_rate: '1.0000', cny_amount: v2 ? '-100.00' : '100.00',
                        source: 'manual',
                        remark: futuV3 ? '改富途备注' : (v2 ? '翻转后新说明' : '原始说明'),
                        is_pending_reconcile: false,
                        updated_at_utc: futuV3 ? '2026-12-18T10:00:00Z' : (v2 ? '2026-12-18T09:00:00Z' : '2026-12-18T08:00:00Z'),
                        can_modify: true, modify_blocked_reason: null, can_confirm_effect: true,
                        delete_requires_reversal_choice: !futuV3 && !v2,
                        latest_effect: {
                            account: 'acct_primary', record_id: 'cf_r2_1', effect_id: 'eff_r2_1', version: 1,
                            state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                            flow_date: '2026-12-18', broker: futuV3 ? '富途' : '中金财富', currency: 'CNY',
                            flow_type: v2 ? 'WITHDRAW' : 'DEPOSIT', display_amount: '100.00', remark: v2 ? '翻转后新说明' : '原始说明',
                            deleted: false, requires_external_action: true, requires_futu_posting: false, requires_futu_voucher: false,
                            futu_anomaly_reasons: [], operation_legs: [], can_confirm_effect: true,
                        },
                    };
                    const it2 = {
                        record_id: 'cf_r2_2', flow_date: '2026-12-17', broker: '富途', currency: 'CNY',
                        flow_type: 'DEPOSIT', amount: '200.00', exchange_rate: '1.0000', cny_amount: '200.00',
                        source: 'manual', remark: '富途凭证测试', is_pending_reconcile: false, updated_at_utc: '2026-12-17T08:00:00Z',
                        can_modify: true, modify_blocked_reason: null, can_confirm_effect: true, delete_requires_reversal_choice: false,
                        latest_effect: {
                            account: 'acct_primary', record_id: 'cf_r2_2', effect_id: 'eff_r2_2', version: 1,
                            state: 'pending', mode: 'record_only', outcome_kind: 'pending', outcome_detail: 'pending',
                            flow_date: '2026-12-17', broker: '富途', currency: 'CNY', flow_type: 'DEPOSIT',
                            display_amount: '200.00', remark: '富途凭证测试', deleted: false,
                            requires_external_action: false, requires_futu_posting: true, requires_futu_voucher: true,
                            futu_anomaly_reasons: ['suspected_duplicate'], operation_legs: [], can_confirm_effect: true,
                        },
                    };
                    const effUnavail = window.__r2.effectsUnavailableWithFx || window.__r2.delRefreshEmptyEffectsUnavailable;
                    const items = window.__r2.delRefreshEmptyEffectsUnavailable ? [it2] : [it1, it2];
                    const pendings = effUnavail ? [] : [it1.latest_effect, it2.latest_effect];
                    const fxCnt = window.__r2.fxCount;
                    return new Response(JSON.stringify({
                        success: true, account: 'acct_primary', available_years: [2026],
                        effects_available: !effUnavail,
                        summary_scope: hasFilter ? 'filtered' : 'all',
                        summary: { completed_count: items.length, pending_reconcile_count: 0, total_deposit_cny: '300.00', total_withdraw_cny: '0.00', net_cny: '300.00' },
                        known_brokers: ['中金财富', '富途'],
                        pending_effects: pendings,
                        nav_blockers: {
                            account: 'acct_primary', pending_fx_count: fxCnt, fx_gap_count: 0,
                            pending_effect_count: pendings.length, total_blocker_count: pendings.length + fxCnt,
                            nav_paused: (pendings.length + fxCnt) > 0, effects_available: !effUnavail,
                        },
                        items,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/delete-preview')) {
                    return new Response(JSON.stringify({ success: true, requires_reversal_choice: false, mode: 'record_only', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r2_1') && m === 'DELETE') {
                    if (window.__r2.delReturns202) {
                        window.__r2.failNextGet = true;
                        window.__r2.delRefreshEmptyEffectsUnavailable = true;
                        return new Response(JSON.stringify({ success: true, deleted: true, reversal_status: 'pending_reconcile', latest_effect: { effect_id: 'eff_del_r2', version: 2, state: 'pending', deleted: true } }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    window.__r2.delVersion = window.__r2.delVersion === 'v1' ? 'v2' : 'v3_futu';
                    return new Response(JSON.stringify({ success: false, error_code: 'VERSION_CONFLICT', message: '版本冲突' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/preview')) {
                    if (window.__r2.delayVoucherPreview) {
                        window.__r2.delayVoucherPreview = false;
                        const mode = await new Promise(resolve => { window.__r2.releaseVoucherPreview = resolve; });
                        if (mode === 'error') {
                            return new Response(JSON.stringify({ success: false, error_code: 'PREVIEW_FAILED', message: '旧预览错误' }), { status: 500, headers: { 'Content-Type': 'application/json' } });
                        }
                        return new Response(JSON.stringify({ success: true, mode: 'record_only', preview_hash: 'ph_late_v', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({
                        success: true, mode: 'apply', preview_hash: 'ph_r2',
                        target_rows: [{ target: { broker: '中金财富', currency: 'CNY' }, before: { quantity: '500.00' }, delta: '100.00', target_quantity: '600.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/confirm')) {
                    if (window.__r2.confirmMode === 'comp_pending') {
                        window.__r2.delayNextGet = true;
                        window.__r2.failNextGet = true;
                        return new Response(JSON.stringify({ success: false, error_code: 'EFFECT_COMPENSATION_PENDING', message: 'A待人工复核' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r2.confirmMode === 'done_fail_refresh') {
                        window.__r2.failNextGet = true;
                        return new Response(JSON.stringify({ success: true, latest_effect: { effect_id: 'eff_r2_1', version: 1, state: 'applied', outcome_kind: 'balance_adjusted', outcome_detail: 'applied_delta' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({ success: true, latest_effect: { effect_id: 'eff_r2_2', version: 1, state: 'record_only', outcome_kind: 'record_only', outcome_detail: 'futu_record_only' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/reconcile-fx') && m === 'POST') {
                    window.__r2.fxPosts++;
                    if (window.__r2.fxDelay) {
                        await new Promise(resolve => { window.__r2.releaseFx = resolve; });
                    }
                    return new Response(JSON.stringify({ success: true, scanned: 2, backfilled: 0, still_pending: 2, timed_out: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR2(url, opts);
            };
            // Trigger background cash load while still on #overview
            document.getElementById('cash-year').dispatchEvent(new Event('change'));
        })()""")
        await wait("document.querySelectorAll('#cash-table tbody tr[data-record-id=\"cf_r2_1\"]').length === 1")
        assert await evaluate("!document.getElementById('overview-view').hidden") is True
        # Navigate from Overview -> Cash Flow: #cash-blocker-focus MUST immediately become visible!
        await evaluate("document.getElementById('workspace-nav').querySelector('[data-view=cash]').click()")
        await wait("!document.getElementById('cash-view').hidden && !document.getElementById('cash-blocker-focus').hidden")

        # --- Extra: effects_available=false with pending_fx_count=2 MUST show '—' (NOT '2 笔') ---
        await evaluate("window.__r2.effectsUnavailableWithFx=true;document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelectorAll('#cash-summary .cash-stat-value')[3]?.textContent === '—'")
        sub_txt = await evaluate("document.querySelectorAll('#cash-summary .cash-stat-sub')[3].textContent")
        assert '正式净值写入暂停' in sub_txt and '现金影响待核实' in sub_txt, sub_txt
        await evaluate("window.__r2.effectsUnavailableWithFx=false;document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelectorAll('#cash-summary .cash-stat-value')[3]?.textContent !== '—'")

        # --- #07: FX backfill stays disabled across filter switches (1 POST only) ---
        await evaluate("""(() => {
            window.__r2.fxDelay = true;
            window.__oldFxBtn = document.getElementById('cash-reconcile-fx-btn');
            window.__oldFxBtn.click();
            const sel = document.getElementById('cash-type');
            sel.value = 'WITHDRAW';
            sel.dispatchEvent(new Event('change'));
        })()""")
        await wait("document.getElementById('cash-reconcile-fx-btn') !== window.__oldFxBtn")
        assert await evaluate("document.getElementById('cash-reconcile-fx-btn').disabled && document.getElementById('cash-reconcile-fx-btn').textContent === '补汇中…'") is True
        await evaluate("document.getElementById('cash-reconcile-fx-btn').click()")
        assert await evaluate("window.__r2.fxPosts") == 1
        await evaluate("window.__r2.releaseFx();document.getElementById('cash-type').value='';document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-reconcile-fx-btn') && !document.getElementById('cash-reconcile-fx-btn').disabled")

        # --- #02: Delete conflict -> refresh shows flipped direction + new remark + Futu change ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r2_1\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        assert await evaluate("document.getElementById('cash-delete-summary').textContent.includes('入金') && document.getElementById('cash-delete-summary').textContent.includes('原始说明')") is True
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-retry').hidden && document.getElementById('delete-retry').textContent === '刷新流水'")
        await evaluate("document.getElementById('delete-retry').click()")
        await wait("!document.getElementById('cash-delete-submit').disabled && document.getElementById('cash-delete-summary').textContent.includes('出金')")
        del_v2 = await evaluate("({ sum: document.getElementById('cash-delete-summary').textContent, note: document.getElementById('cash-delete-note').textContent })")
        assert '翻转后新说明' in del_v2['sum'] and '方向' in del_v2['note'] and '说明' in del_v2['note'], del_v2
        # Second conflict updates broker to 富途 -> note reflects 券商 change & 富途流水不冲销余额
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-retry').hidden")
        await evaluate("document.getElementById('delete-retry').click()")
        await wait("!document.getElementById('cash-delete-submit').disabled && document.getElementById('cash-delete-summary').textContent.includes('富途')")
        assert await evaluate("document.getElementById('cash-delete-note').textContent.includes('券商') && document.getElementById('cash-delete-note').textContent.includes('富途流水不冲销余额')") is True
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")

        # --- #08: Clearing voucher input invalidates late preview response AND late error ---
        for late_mode in ('ok', 'error'):
            await evaluate("document.querySelector('tr[data-record-id=\"cf_r2_2\"] .row-act.is-primary').click()")
            await wait("document.getElementById('effect-confirm-dialog').open")
            await evaluate("window.__r2.releaseVoucherPreview=null;window.__r2.delayVoucherPreview=true;document.getElementById('effect-posted-date').value='2026-12-17';document.getElementById('effect-arrival-confirmed').checked=true;document.getElementById('effect-reference').value='V-1';document.getElementById('effect-reference').dispatchEvent(new Event('input'))")
            await wait("typeof window.__r2.releaseVoucherPreview === 'function'")
            await evaluate("document.getElementById('effect-reference').value='';document.getElementById('effect-reference').dispatchEvent(new Event('input'))")
            await evaluate(f"window.__r2.releaseVoucherPreview('{late_mode}')")
            await asyncio.sleep(0.15)
            assert await evaluate("document.getElementById('effect-confirm').disabled && document.getElementById('effect-preview-detail').hidden && document.getElementById('effect-notice').hidden") is True
            await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
            await wait("!document.getElementById('effect-confirm-dialog').open")

        # --- #05: EFFECT_COMPENSATION_PENDING renders receipt immediately even when GET fails, and closing A -> opening B prevents notice leak ---
        await evaluate("window.__r2.releaseGet1=null;window.__r2.delVersion='v1';document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_r2_1\"] .row-act.is-primary') !== null")
        await evaluate("window.__r2.confirmMode='comp_pending';document.querySelector('tr[data-record-id=\"cf_r2_1\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("document.querySelector('tr[data-record-id=\"cf_r2_1\"] .cf-fb-state')?.textContent === '需人工核查' && typeof window.__r2.releaseGet1 === 'function'")
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r2_2\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("window.__r2.releaseGet1()")
        await asyncio.sleep(0.15)
        # B's notice must NOT contain A's error, and A's row MUST still show '需人工核查' receipt despite GET 503!
        assert await evaluate("document.getElementById('effect-notice').hidden && document.querySelector('tr[data-record-id=\"cf_r2_1\"] .cf-fb-state')?.textContent === '需人工核查'") is True
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")

        # --- #09: Confirm on acct_primary -> switch to #overview -> switch to acct_secondary clears toast & #cash-live ---
        await evaluate("window.__r2.confirmMode='futu_ok';document.querySelector('tr[data-record-id=\"cf_r2_2\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-posted-date').value='2026-12-17';document.getElementById('effect-arrival-confirmed').checked=true;document.getElementById('effect-reference').value='V-OK';document.getElementById('effect-reference').dispatchEvent(new Event('input'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.getElementById('mino-toast-host').textContent.includes('富途已核对')")
        await evaluate("document.getElementById('cash-live').textContent='旧朗读文案';document.querySelector('#workspace-nav [data-view=overview]').click()")
        await wait("!document.getElementById('overview-view').hidden && document.querySelectorAll('#mino-toast-host .mino-toast').length === 1")
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.querySelectorAll('#mino-toast-host .mino-toast').length === 0 && document.getElementById('cash-live').textContent === ''")

        # Switch back to acct_primary -> #03 superseded refresh (GET1 delayed, filter GET2 fails 503, GET1 resolves late) MUST NOT clear refresh receipt!
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("!document.getElementById('overview-view').hidden")
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("!document.getElementById('cash-view').hidden && document.querySelector('tr[data-record-id=\"cf_r2_1\"] .cf-fb-state')?.textContent === '需人工核查'")
        # Convert cf_r2_1 to a refresh-fail receipt via delete 202 pending_reconcile + refresh fail (#03 + #04)
        # First test #03 on cf_r2_2 via confirm done_fail_refresh
        await evaluate("window.__r2.confirmMode='done_fail_refresh';document.querySelector('tr[data-record-id=\"cf_r2_2\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-posted-date').value='2026-12-17';document.getElementById('effect-arrival-confirmed').checked=true;document.getElementById('effect-reference').value='V-2';document.getElementById('effect-reference').dispatchEvent(new Event('input'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("document.querySelector('tr[data-record-id=\"cf_r2_2\"] .cf-fb-state')?.textContent === '已确认 · 刷新失败'")
        # Click 刷新列表 (GET1 delayed) -> switch filter (GET2 fails 503) -> release GET1 -> receipt MUST remain!
        await evaluate("window.__r2.releaseGet1=null;window.__r2.delayNextGet=true;window.__r2.failNextFilterGet=true;document.getElementById('cf-check-cf_r2_2').click()")
        await wait("typeof window.__r2.releaseGet1 === 'function'")
        await evaluate("document.getElementById('cash-type').value='WITHDRAW';document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await asyncio.sleep(0.15)
        await evaluate("window.__r2.releaseGet1()")
        await asyncio.sleep(0.2)
        assert await evaluate("document.getElementById('cf-check-cf_r2_2') !== null && !document.getElementById('cf-check-cf_r2_2').disabled && !document.getElementById('mino-toast-host').textContent.includes('列表已刷新')") is True

        await evaluate("window.fetch = window.__origFetchR2")

    run_chrome_flow(tmp_path / 'chrome-v18-r2-findings', flow, expected_network_statuses=(401, 409, 500, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r2_delete_reconcile_missing_pending_keeps_receipt_chrome(tmp_path):
    """Dedicated scenario for Finding #04: delete_reconcile_refresh when refreshed list lacks deleted pending bar (e.g. effects_available=false) MUST preserve alert receipt."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchF4 = window.fetch;
            window.__f4 = { failNextGet: false, afterDelMode: 'effects_unavail', delCount: 0 };
            const targetId = document.querySelector('#cash-table tbody tr[data-record-id]').dataset.recordId;
            window.__f4Target = targetId;
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.endsWith('/delete-preview')) {
                    return new Response(JSON.stringify({ success: true, requires_reversal_choice: false, mode: 'record_only', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/' + encodeURIComponent(targetId)) && m === 'DELETE') {
                    window.__f4.delCount++;
                    window.__f4.failNextGet = true;
                    return new Response(JSON.stringify({ success: true, deleted: true, reversal_status: 'pending_reconcile', latest_effect: { effect_id: 'eff_f4_del', version: 2, state: 'pending', deleted: true } }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows') && m === 'GET') {
                    if (window.__f4.failNextGet) {
                        window.__f4.failNextGet = false;
                        return new Response(JSON.stringify({ success: false, error_code: 'PORTFOLIO_DB_UNAVAILABLE', message: '刷新失败' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const resp = await window.__origFetchF4(url, opts);
                    const data = await resp.json();
                    data.items = (data.items || []).filter(r => r.record_id !== targetId);
                    if (window.__f4.afterDelMode === 'effects_unavail') {
                        data.effects_available = false;
                        data.pending_effects = [];
                        data.nav_blockers = { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: 0, total_blocker_count: 0, nav_paused: false, effects_available: false };
                    } else if (window.__f4.afterDelMode === 'recovered') {
                        data.effects_available = true;
                        data.pending_effects = [{
                            account: 'acct_primary', record_id: targetId, effect_id: 'eff_f4_del', version: 2,
                            state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                            flow_date: '2026-12-18', broker: '中金财富', currency: 'CNY', flow_type: 'DEPOSIT',
                            display_amount: '50000.00', deleted: true, requires_external_action: true,
                            requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [], operation_legs: [], can_confirm_effect: true,
                        }];
                    }
                    return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchF4(url, opts);
            };
        })()""")

        await evaluate("document.querySelector('#cash-table tbody tr[data-record-id] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && document.querySelector('.cf-fb-state')?.textContent === '已删除 · 刷新失败'")

        # Refresh succeeds with effects_available=false and no matching deleted pending bar -> MUST keep confirmed '已删除 · 冲销待核实' receipt (NOT drop it or downgrade to '删除结果待核实')!
        await evaluate("document.getElementById('cf-check-' + window.__f4Target).click()")
        await wait("document.querySelector('#cash-receipt-feed .cf-fb-state')?.textContent === '已删除 · 冲销待核实'")
        assert await evaluate("document.getElementById('cf-detail-' + window.__f4Target).textContent.includes('流水已删除') && document.getElementById('cf-detail-' + window.__f4Target).textContent.includes('现金影响状态暂不可用')") is True
        assert await evaluate("window.__f4.delCount === 1") is True

        # Later when effects store recovers and returns the deleted pending bar, re-check hands off and focuses it with zero extra DELETE!
        await evaluate("window.__f4.afterDelMode='recovered';document.getElementById('cf-check-' + window.__f4Target).click()")
        await wait("!document.getElementById('cf-check-' + window.__f4Target) && document.activeElement?.dataset?.effectId === 'eff_f4_del'")
        assert await evaluate("window.__f4.delCount === 1") is True
        await evaluate("window.fetch = window.__origFetchF4")

    run_chrome_flow(tmp_path / 'chrome-v18-r2-f04', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r3_post_write_refresh_lock_account_switch_and_late_response_chrome(tmp_path):
    """Round-3 Finding #01: post-write refresh immediately locks old row via unified cashNotes,
    switching accounts preserves unresolved receipts (including pending_scan, pending_reconcile,
    and late edit/confirm responses) without leaking into another account, and clears transient 200 locks."""
    import asyncio
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR3A = window.fetch;
            window.__r3a = {
                delayCashGet: false,
                releaseCashGet: null,
                delayWrite: false,
                releaseWrite: null,
                removedIds: new Set(),
                mode: 'del_pending_scan',
            };
            const baseItem = (id, date, amt, broker = 'IBKR', ccy = 'CNY') => ({
                record_id: id, account: 'acct_primary', flow_date: date, broker,
                flow_type: 'DEPOSIT', amount: amt, currency: ccy, exchange_rate: '1.0000',
                cny_amount: amt, remark: 'r3-' + id, is_pending_reconcile: false,
                updated_at_utc: '2026-12-20T00:00:00Z', can_modify: true,
                modify_blocked_reason: null, can_confirm_effect: true,
                delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                fx_quote_date: date, fx_used_prior_quote_date: false, metric_null_reasons: {},
                latest_effect: {
                    account: 'acct_primary', record_id: id, effect_id: 'eff_' + id, version: 1,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: date, broker, currency: ccy, flow_type: 'DEPOSIT',
                    display_amount: amt, deleted: false, requires_external_action: true,
                    requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [],
                    operation_legs: [], can_confirm_effect: true, remark: 'r3-' + id,
                },
            });
            const mkData = () => {
                const items = [
                    baseItem('cf_r3_1', '2026-12-18', '1000.00'),
                    baseItem('cf_r3_2', '2026-12-19', '2000.00'),
                    baseItem('cf_r3_3', '2026-12-20', '3000.00'),
                    baseItem('cf_r3_4', '2026-12-21', '4000.00'),
                ].filter(r => !window.__r3a.removedIds.has(r.record_id));
                return {
                    account: 'acct_primary',
                    items,
                    pending_effects: items.map(r => r.latest_effect),
                    summary: { total_deposit_cny: '10000.00', total_withdraw_cny: '0.00', net_cny: '10000.00', pending_reconcile_count: 0 },
                    available_years: [2026],
                    known_brokers: ['IBKR', '富途'],
                    effects_available: true,
                    nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: items.length, total_blocker_count: items.length, nav_paused: items.length > 0, effects_available: true },
                };
            };
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    if (window.__r3a.delayCashGet) {
                        window.__r3a.delayCashGet = false;
                        await new Promise(res => { window.__r3a.releaseCashGet = res; });
                    }
                    return new Response(JSON.stringify(mkData()), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/delete-preview')) {
                    return new Response(JSON.stringify({ success: true, requires_reversal_choice: false, mode: 'record_only', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r3_1') && m === 'DELETE') {
                    window.__r3a.removedIds.add('cf_r3_1');
                    window.__r3a.delayCashGet = true;
                    return new Response(JSON.stringify({ success: true, deleted: true, discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r3_2') && m === 'DELETE') {
                    window.__r3a.removedIds.add('cf_r3_2');
                    window.__r3a.delayCashGet = true;
                    return new Response(JSON.stringify({ success: true, deleted: true, reversal_status: 'pending_reconcile', latest_effect: { effect_id: 'eff_r3_2_del', version: 2, state: 'pending', deleted: true } }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, preview_hash: 'h_r3', target_rows: [{ target: { broker: 'IBKR', currency: 'CNY' }, before: { quantity: '5000.00' }, target_quantity: '8000.00', delta: '3000.00' }] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff_cf_r3_3/confirm') && m === 'POST') {
                    if (window.__r3a.delayWrite) {
                        window.__r3a.delayWrite = false;
                        await new Promise(res => { window.__r3a.releaseWrite = res; });
                        return new Response(JSON.stringify({ success: true, latest_effect: { effect_id: 'eff_cf_r3_3', version: 1, state: 'applying', outcome_kind: 'applying' } }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    window.__r3a.delayCashGet = true;
                    return new Response(JSON.stringify({ success: true, latest_effect: { effect_id: 'eff_cf_r3_3', version: 1, outcome_kind: 'balance_adjusted', outcome_detail: 'balance_adjusted' } }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r3_4') && m === 'PATCH') {
                    if (window.__r3a.delayWrite) {
                        window.__r3a.delayWrite = false;
                        await new Promise(res => { window.__r3a.releaseWrite = res; });
                    }
                    return new Response(JSON.stringify({ success: true, record_id: 'cf_r3_4', discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR3A(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_r3_1\"]') !== null")

        # (a) DELETE 202 pending_scan with delayed refresh: row locked immediately, A->B->A keeps receipt in feed!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r3_1\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && typeof window.__r3a.releaseCashGet === 'function'")
        assert await evaluate("""(() => {
            const tr = document.querySelector('tr[data-record-id="cf_r3_1"]');
            return tr !== null
                && tr.querySelector('button[data-action="delete"]') === null
                && tr.querySelector('button[data-action="edit"]') === null
                && tr.querySelector('.cf-fb-state')?.textContent === '已删除 · 等待扫描';
        })()""") is True
        # Switch A -> B while GET is still pending, then release old GET, then switch B -> A
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("!document.getElementById('cash-view').hidden && document.getElementById('cash-receipt-feed').hidden")
        await evaluate("window.__r3a.releaseCashGet(); window.__r3a.releaseCashGet = null;")
        await asyncio.sleep(0.1)
        assert await evaluate("document.getElementById('cash-receipt-feed').hidden && document.querySelectorAll('#mino-toast-host .mino-toast').length === 0") is True
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.querySelector('#cash-receipt-feed .cf-fb-state')?.textContent === '已删除 · 等待扫描' && document.getElementById('cf-check-cf_r3_1') !== null")

        # (b) DELETE 202 pending_reconcile handoff with delayed refresh: locked immediately, A->B->A normalizes to actionable receipt!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r3_2\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && typeof window.__r3a.releaseCashGet === 'function'")
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_r3_2\"] button[data-action=\"delete\"]') === null && document.getElementById('cf-check-cf_r3_2')?.disabled === true") is True
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.getElementById('cash-receipt-feed').hidden")
        await evaluate("window.__r3a.releaseCashGet(); window.__r3a.releaseCashGet = null;")
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.getElementById('cf-check-cf_r3_2') !== null && !document.getElementById('cf-check-cf_r3_2').disabled")
        assert await evaluate("!document.getElementById('cf-detail-cf_r3_2').textContent.includes('正在刷新待办列表')") is True

        # (c) CONFIRM 200 terminal with delayed refresh: old row immediately locked during refresh; A->B->A clears transient lock!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r3_3\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open && typeof window.__r3a.releaseCashGet === 'function'")
        assert await evaluate("""(() => {
            const tr = document.querySelector('tr[data-record-id="cf_r3_3"]');
            return tr !== null
                && tr.querySelector('.row-act.is-primary') === null
                && tr.querySelector('button[data-action="delete"]') === null
                && tr.querySelector('.cf-fb-state')?.textContent === '已确认 · 刷新中'
                && document.getElementById('cf-check-cf_r3_3')?.disabled === true;
        })()""") is True
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.getElementById('cash-receipt-feed').hidden")
        await evaluate("window.__r3a.releaseCashGet(); window.__r3a.releaseCashGet = null;")
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.querySelector('tr[data-record-id=\"cf_r3_3\"]') !== null && document.getElementById('cf-check-cf_r3_3') === null")

        # (d) Late EDIT 202 pending_scan after A->B switch: zero leak into B, preserved on return to A!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r3_4\"] button[data-action=\"edit\"]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("window.__r3a.delayWrite = true; document.getElementById('cash-remark').value = 'late-edit'; document.getElementById('cash-save').click()")
        await wait("typeof window.__r3a.releaseWrite === 'function'")
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("!document.getElementById('cash-drawer').open && document.getElementById('cash-receipt-feed').hidden")
        await evaluate("window.__r3a.releaseWrite(); window.__r3a.releaseWrite = null;")
        await asyncio.sleep(0.15)
        assert await evaluate("document.getElementById('cash-receipt-feed').hidden") is True
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.querySelector('tr[data-record-id=\"cf_r3_4\"] .cf-fb-state')?.textContent === '修改已保存 · 等待扫描'")

        # (e) Late CONFIRM 202 applying after A->B switch: zero leak into B, preserved on return to A!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r3_3\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("window.__r3a.delayWrite = true; document.getElementById('effect-confirm').click()")
        await wait("typeof window.__r3a.releaseWrite === 'function'")
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("!document.getElementById('effect-confirm-dialog').open && document.getElementById('cash-receipt-feed').hidden")
        await evaluate("window.__r3a.releaseWrite(); window.__r3a.releaseWrite = null;")
        await asyncio.sleep(0.15)
        assert await evaluate("document.getElementById('cash-receipt-feed').hidden") is True
        await evaluate("(() => { const el = document.getElementById('investment-account'); el.value = 'acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.querySelector('tr[data-record-id=\"cf_r3_3\"] .cf-fb-state')?.textContent === '处理中'")

        await evaluate("window.fetch = window.__origFetchR3A")

    run_chrome_flow(tmp_path / 'chrome-v18-r3-f01', flow, expected_network_statuses=(401,))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r3_filter_failure_scope_consistency_and_overlap_unknown_chrome(tmp_path):
    """Round-3 Findings #02 & #03: failed filter GET keeps summary scope/amounts/controls/URL
    consistent with the applied response; off-filter pending effect + hidden pending FX overlap
    shows unknown ('—' / '查看筛选外待办') instead of double-counting."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR3B = window.fetch;
            window.__r3b = { scenario: 'filter_fail', failWithdraw: true, failReset: false };
            const depItem = {
                record_id: 'cf_ov_dep', account: 'acct_primary', flow_date: '2026-12-18', broker: 'IBKR',
                flow_type: 'DEPOSIT', amount: '10000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '10000.00', remark: 'dep', is_pending_reconcile: false,
                updated_at_utc: '2026-12-18T00:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: false, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
            };
            const wdItem = {
                record_id: 'cf_ov_wd', account: 'acct_primary', flow_date: '2026-12-19', broker: 'IBKR',
                flow_type: 'WITHDRAW', amount: '-2000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '-2000.00', remark: 'wd', is_pending_reconcile: false,
                updated_at_utc: '2026-12-19T00:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: false, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-19', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
            };
            const overlapDep = {
                record_id: 'cf_ov_fx', account: 'acct_primary', flow_date: '2026-12-18', broker: 'IBKR',
                flow_type: 'DEPOSIT', amount: '500.00', currency: 'USD', exchange_rate: null,
                cny_amount: null, remark: 'edited-to-usd', is_pending_reconcile: true,
                updated_at_utc: '2026-12-18T00:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: true, delete_requires_reversal_choice: false, fx_source: null,
                fx_quote_date: null, fx_used_prior_quote_date: false, metric_null_reasons: { cny_amount: 'pending_fx' },
                latest_effect: {
                    account: 'acct_primary', record_id: 'cf_ov_fx', effect_id: 'eff_ov_fx', version: 1,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: '2026-12-18', broker: 'IBKR', currency: 'USD', flow_type: 'DEPOSIT',
                    display_amount: '500.00', deleted: false, requires_external_action: true,
                    requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [],
                    operation_legs: [], can_confirm_effect: true, remark: 'edited-to-usd',
                },
            };
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    const u = new URL(s, window.location.origin);
                    const ft = u.searchParams.get('flow_type') || '';
                    if (window.__r3b.scenario === 'filter_fail') {
                        if (ft === 'WITHDRAW' && window.__r3b.failWithdraw) {
                            return new Response(JSON.stringify({ success: false, message: '筛选查询失败' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                        }
                        return new Response(JSON.stringify({
                            account: 'acct_primary', items: [depItem, wdItem], pending_effects: [],
                            summary: { total_deposit_cny: '10000.00', total_withdraw_cny: '2000.00', net_cny: '8000.00', pending_reconcile_count: 0 },
                            available_years: [2026], known_brokers: ['IBKR'], effects_available: true,
                            nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: 0, total_blocker_count: 0, nav_paused: false, effects_available: true },
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r3b.scenario === 'overlap') {
                        if (ft === '' && window.__r3b.failReset) {
                            return new Response(JSON.stringify({ success: false, message: '重置筛选失败' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                        }
                        const items = ft === 'WITHDRAW' ? [wdItem] : [overlapDep, wdItem];
                        return new Response(JSON.stringify({
                            account: 'acct_primary',
                            items,
                            pending_effects: [overlapDep.latest_effect],
                            summary: ft === 'WITHDRAW'
                                ? { total_deposit_cny: '0.00', total_withdraw_cny: '2000.00', net_cny: '-2000.00', pending_reconcile_count: 0 }
                                : { total_deposit_cny: '0.00', total_withdraw_cny: '2000.00', net_cny: '-2000.00', pending_reconcile_count: 1 },
                            available_years: [2026], known_brokers: ['IBKR'], effects_available: true,
                            nav_blockers: { account: 'acct_primary', pending_fx_count: 1, fx_gap_count: 1, pending_effect_count: 1, total_blocker_count: 2, nav_paused: true, effects_available: true },
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r3b.scenario === 'disjoint_deleted') {
                        const delPending = {
                            account: 'acct_primary', record_id: 'cf_del_only', effect_id: 'eff_del_only', version: 2,
                            state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                            flow_date: '2026-12-17', broker: 'IBKR', currency: 'CNY', flow_type: 'DEPOSIT',
                            display_amount: '1000.00', deleted: true, requires_external_action: true,
                            requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [],
                            operation_legs: [], can_confirm_effect: true, remark: 'deleted-manual',
                        };
                        return new Response(JSON.stringify({
                            account: 'acct_primary',
                            items: [wdItem],
                            pending_effects: [delPending],
                            summary: { total_deposit_cny: '0.00', total_withdraw_cny: '2000.00', net_cny: '-2000.00', pending_reconcile_count: 0 },
                            available_years: [2026], known_brokers: ['IBKR'], effects_available: true,
                            nav_blockers: { account: 'acct_primary', pending_fx_count: 1, fx_gap_count: 1, pending_effect_count: 1, total_blocker_count: 2, nav_paused: true, effects_available: true },
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                }
                return window.__origFetchR3B(url, opts);
            };
        })()""")

        # #02: Load all (net +8000), then trigger failing WITHDRAW filter -> scope/select/URL MUST stay on applied ''!
        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('#cash-summary .cash-stat-value')?.textContent.includes('8,000.00')")
        await evaluate("document.getElementById('cash-type').value='WITHDRAW';document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('business-notice').hidden && document.getElementById('cash-type').value === ''")
        after_fail = await evaluate("""(() => {
            const stats = [...document.querySelectorAll('#cash-summary .cash-stat')];
            return {
                net: stats[0].querySelector('.cash-stat-value').textContent,
                scope: stats[0].querySelector('.cash-stat-sub').textContent,
                typeVal: document.getElementById('cash-type').value,
                search: window.location.search,
            };
        })()""")
        assert '8,000.00' in after_fail['net'] and '筛选后' in after_fail['scope'] and '仅看出金' not in after_fail['scope'], after_fail
        assert after_fail['typeVal'] == '' and 'dir=WITHDRAW' not in after_fail['search'], after_fail

        # #03: Single manual deposit edited to USD pending_fx (in BOTH pending_effects and pending_fx_count=1)
        await evaluate("window.__r3b.scenario='overlap';document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_ov_fx\"]') !== null")
        assert await evaluate("document.querySelectorAll('#cash-summary .cash-stat')[3].querySelector('.cash-stat-value').textContent.replace(/\\u00a0/g, ' ')") == '1 笔'

        # Filter to WITHDRAW -> cf_ov_fx is off-filter: MUST NOT double-count as 2 笔! Must show '—' and '查看筛选外待办'!
        await evaluate("document.getElementById('cash-type').value='WITHDRAW';document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_ov_fx\"]') === null && document.getElementById('cash-hidden-tasks-btn') !== null")
        ov_card = await evaluate("""(() => {
            const c = document.querySelectorAll('#cash-summary .cash-stat')[3];
            return {
                val: c.querySelector('.cash-stat-value').textContent,
                jump: document.getElementById('cash-hidden-tasks-btn').textContent.trim(),
            };
        })()""")
        assert ov_card['val'] == '—', ov_card
        assert ov_card['jump'] == '查看筛选外待办', ov_card

        # #02 on #cash-hidden-tasks-btn: if reset GET fails, stay on WITHDRAW (do NOT label WITHDRAW data as 全部方向!)
        await evaluate("window.__r3b.failReset=true;document.getElementById('cash-hidden-tasks-btn').click()")
        await wait("!document.getElementById('business-notice').hidden && document.getElementById('cash-type').value === 'WITHDRAW'")
        assert await evaluate("document.querySelectorAll('#cash-summary .cash-stat')[0].querySelector('.cash-stat-sub').textContent.includes('仅看出金')") is True

        # Contrast #03: deleted pending bar + separate hidden pending FX cannot overlap -> exact '2 笔' & '查看筛选外待办 1 笔'
        await evaluate("window.__r3b.scenario='disjoint_deleted';document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('.cash-pending-bar[data-record-id=\"cf_del_only\"]') !== null")
        disj_card = await evaluate("""(() => {
            const c = document.querySelectorAll('#cash-summary .cash-stat')[3];
            return {
                val: c.querySelector('.cash-stat-value').textContent.replace(/\\u00a0/g, ' '),
                jump: document.getElementById('cash-hidden-tasks-btn').textContent.replace(/\\u00a0/g, ' ').trim(),
            };
        })()""")
        assert disj_card['val'] == '2 笔' and disj_card['jump'] == '查看筛选外待办 1 笔', disj_card

        await evaluate("window.fetch = window.__origFetchR3B")

    run_chrome_flow(tmp_path / 'chrome-v18-r3-f02-03', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r3_mixed_broker_delete_dialog_proven_summary_and_focus_chrome(tmp_path):
    """Round-3 Findings #04, #05 & #06:
    - #04: Manual deposit edited to Futu (requires_reversal_choice=True) shows non-contradictory
      Futu-vs-prior-manual guidance, supports reversal preview, and keeps pure Futu wording intact.
    - #05: Repeated refresh failure preserves proven balance/FX outcome summary without extra writes.
    - #06: Keyboard Enter recheck preserves/restores focus cleanly when staying on receipt,
      and NEVER steals focus moved to another receipt or control during in-flight recheck."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR3C = window.fetch;
            window.__r3c = {
                delCount: 0,
                fxCount: 0,
                getCount: 0,
                failGetCount: 0,
                delayRecheck: false,
                releaseRecheck: null,
                recheckResolved: new Set(),
                effVer: { cf_f6_a: 2, cf_f6_b: 2 },
                removed: new Set(),
                fxPending: 1,
            };
            const rowEditedFutu = {
                record_id: 'cf_mix_futu', account: 'acct_primary', flow_date: '2026-12-18', broker: '富途',
                flow_type: 'DEPOSIT', amount: '5000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '5000.00', remark: 'edited-to-futu', is_pending_reconcile: false,
                updated_at_utc: '2026-12-18T00:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: false, delete_requires_reversal_choice: true, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
            };
            const rowPureFutu = {
                record_id: 'cf_pure_futu', account: 'acct_primary', flow_date: '2026-12-17', broker: '富途',
                flow_type: 'DEPOSIT', amount: '1000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '1000.00', remark: 'pure-futu', is_pending_reconcile: false,
                updated_at_utc: '2026-12-17T00:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: false, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-17', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
            };
            const mkFocusRow = (id, date, amt) => ({
                record_id: id, account: 'acct_primary', flow_date: date, broker: 'IBKR',
                flow_type: 'DEPOSIT', amount: amt, currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: amt, remark: 'focus-' + id, is_pending_reconcile: false,
                updated_at_utc: '2026-12-19T00:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: window.__r3c.recheckResolved.has(id), delete_requires_reversal_choice: false,
                fx_source: 'cny_fixed', fx_quote_date: date, fx_used_prior_quote_date: false, metric_null_reasons: {},
                latest_effect: window.__r3c.recheckResolved.has(id) ? {
                    account: 'acct_primary', record_id: id, effect_id: 'eff_' + id + '_v' + (window.__r3c.effVer[id] || 2), version: window.__r3c.effVer[id] || 2,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: date, broker: 'IBKR', currency: 'CNY', flow_type: 'DEPOSIT',
                    display_amount: amt, deleted: false, requires_external_action: true,
                    requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [],
                    operation_legs: [], can_confirm_effect: true, remark: 'focus-' + id,
                } : null,
            });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    window.__r3c.getCount += 1;
                    if (window.__r3c.delayRecheck) {
                        window.__r3c.delayRecheck = false;
                        await new Promise(res => { window.__r3c.releaseRecheck = res; });
                    }
                    if (window.__r3c.failGetCount > 0) {
                        window.__r3c.failGetCount -= 1;
                        return new Response(JSON.stringify({ success: false, message: '刷新失败' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const items = [
                        rowEditedFutu,
                        rowPureFutu,
                        mkFocusRow('cf_f6_a', '2026-12-19', '3000.00'),
                        mkFocusRow('cf_f6_b', '2026-12-20', '4000.00'),
                    ].filter(r => !window.__r3c.removed.has(r.record_id));
                    return new Response(JSON.stringify({
                        account: 'acct_primary', items,
                        pending_effects: items.filter(r => r.latest_effect).map(r => r.latest_effect),
                        summary: { total_deposit_cny: '13000.00', total_withdraw_cny: '0.00', net_cny: '13000.00', pending_reconcile_count: 0 },
                        available_years: [2026], known_brokers: ['IBKR', '富途'], effects_available: true,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: window.__r3c.fxPending, fx_gap_count: window.__r3c.fxPending, pending_effect_count: 0, total_blocker_count: window.__r3c.fxPending, nav_paused: window.__r3c.fxPending > 0, effects_available: true },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_mix_futu/delete-preview') && m === 'POST') {
                    const body = JSON.parse(opts.body || '{}');
                    const act = body.external_action || null;
                    return new Response(JSON.stringify({
                        success: true,
                        requires_reversal_choice: true,
                        mode: 'apply',
                        target_rows: act ? [{
                            target: { broker: 'IBKR', currency: 'CNY' },
                            before: { quantity: '15000.00' },
                            target_quantity: act === 'apply_delta' ? '10000.00' : '15000.00',
                            delta: act === 'apply_delta' ? '-5000.00' : '0.00',
                        }] : [],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_pure_futu/delete-preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, requires_reversal_choice: false, mode: 'record_only', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_mix_futu') && m === 'DELETE') {
                    window.__r3c.delCount += 1;
                    window.__r3c.removed.add('cf_mix_futu');
                    window.__r3c.failGetCount = 2; // Fail BOTH initial refresh and first retry!
                    return new Response(JSON.stringify({ success: true, deleted: true, reversal_status: 'completed' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/cash-flows/reconcile-fx') && m === 'POST') {
                    window.__r3c.fxCount += 1;
                    window.__r3c.fxPending = 0;
                    window.__r3c.failGetCount = 2; // Fail BOTH initial refresh and first retry!
                    return new Response(JSON.stringify({ success: true, scanned: 1, backfilled: 1, still_pending: 0, timed_out: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if ((s.includes('/cash-flows/cf_f6_a') || s.includes('/cash-flows/cf_f6_b')) && m === 'PATCH') {
                    const id = s.includes('cf_f6_a') ? 'cf_f6_a' : 'cf_f6_b';
                    return new Response(JSON.stringify({ success: true, record_id: id, discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR3C(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_mix_futu\"]') !== null")

        # --- #04: Mixed-broker delete dialog (Futu current broker + prior manual IBKR reversal) ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_mix_futu\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-reversal-wrap').hidden && document.getElementById('delete-preview-card').textContent.includes('原手工券商余额')")
        mix_init = await evaluate("({ note: document.getElementById('cash-delete-note').textContent, card: document.getElementById('delete-preview-card').textContent, disabled: document.getElementById('cash-delete-submit').disabled })")
        assert '富途流水不冲销余额' not in mix_init['note'], mix_init
        assert '原手工券商余额' in mix_init['note'] and mix_init['disabled'] is True, mix_init
        await evaluate("document.getElementById('delete-reversal-action').value='apply_delta';document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-delete-submit').disabled")
        mix_apply = await evaluate("document.getElementById('delete-preview-card').textContent")
        assert '富途余额不变，仅按以下原手工目标冲销现金余额' in mix_apply and '原实际调整目标为 IBKR' in mix_apply, mix_apply
        # Re-select empty -> stays consistent
        await evaluate("document.getElementById('delete-reversal-action').value='';document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-delete-submit').disabled")
        assert await evaluate("document.getElementById('delete-preview-card').textContent.includes('原手工券商余额')") is True
        # Select apply_delta again and submit delete -> transitions directly into #05 test!
        await evaluate("document.getElementById('delete-reversal-action').value='apply_delta';document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && document.getElementById('cf-check-cf_mix_futu') !== null && !document.getElementById('cf-check-cf_mix_futu').disabled")

        # --- #05 (a): Delete reversal proven summary survives repeated refresh failures ---
        d1 = await evaluate("document.getElementById('cf-detail-cf_mix_futu').textContent")
        assert '已删除，余额已冲销' in d1 and '当前列表刷新失败' in d1, d1
        await evaluate("document.getElementById('cf-check-cf_mix_futu').click()")
        await wait("!document.getElementById('cf-check-cf_mix_futu').disabled && document.getElementById('cf-detail-cf_mix_futu').textContent.includes('再次刷新列表仍失败')")
        d2 = await evaluate("document.getElementById('cf-detail-cf_mix_futu').textContent")
        assert '已删除，余额已冲销' in d2 and '再次刷新列表仍失败' in d2, d2
        await evaluate("document.getElementById('cf-check-cf_mix_futu').click()")
        await wait("document.getElementById('cf-check-cf_mix_futu') === null")
        assert await evaluate("window.__r3c.delCount === 1") is True

        # Contrast #04: Pure Futu row still shows non-reversal guidance & hides reversal selector
        await evaluate("document.querySelector('tr[data-record-id=\"cf_pure_futu\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        assert await evaluate("document.getElementById('cash-delete-note').textContent.includes('富途流水不冲销余额') && document.getElementById('delete-reversal-wrap').hidden") is True
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")

        # --- #05 (b): FX backfill proven summary survives repeated refresh failures ---
        await evaluate("document.getElementById('cash-reconcile-fx-btn').click()")
        await wait("document.getElementById('cf-check-__fx_acct_primary') !== null && !document.getElementById('cf-check-__fx_acct_primary').disabled")
        fx1 = await evaluate("document.getElementById('cf-detail-__fx_acct_primary').textContent")
        assert '已补齐本账户 1' in fx1.replace('\u00a0', ' '), fx1
        await evaluate("document.getElementById('cf-check-__fx_acct_primary').click()")
        await wait("!document.getElementById('cf-check-__fx_acct_primary').disabled && document.getElementById('cf-detail-__fx_acct_primary').textContent.includes('再次刷新列表仍失败')")
        fx2 = await evaluate("document.getElementById('cf-detail-__fx_acct_primary').textContent")
        assert '已补齐本账户 1' in fx2.replace('\u00a0', ' ') and '再次刷新列表仍失败' in fx2, fx2
        await evaluate("document.getElementById('cf-check-__fx_acct_primary').click()")
        await wait("document.getElementById('cf-check-__fx_acct_primary') === null")
        assert await evaluate("window.__r3c.fxCount === 1") is True

        # --- #06: Keyboard Enter focus preservation & no focus stealing ---
        async def press_enter():
            await send('Input.dispatchKeyEvent', {'type': 'rawKeyDown', 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13, 'nativeVirtualKeyCode': 13})
            await send('Input.dispatchKeyEvent', {'type': 'char', 'text': '\r', 'unmodifiedText': '\r', 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13})
            await send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': 'Enter', 'code': 'Enter', 'windowsVirtualKeyCode': 13, 'nativeVirtualKeyCode': 13})

        # Create pending_scan receipts for cf_f6_a and cf_f6_b via edit PATCH 202
        for rid in ('cf_f6_a', 'cf_f6_b'):
            await evaluate(f"window.__r3cBeforeLoop = window.__r3c.getCount; document.querySelector('tr[data-record-id=\"{rid}\"] button[data-action=\"edit\"]').click()")
            await wait("document.getElementById('cash-drawer').open")
            await evaluate("document.getElementById('cash-save').click()")
            await wait(f"!document.getElementById('cash-drawer').open && window.__r3c.getCount > window.__r3cBeforeLoop && document.getElementById('cf-check-{rid}') !== null && !document.getElementById('cf-check-{rid}').disabled")

        # (a) Keyboard Enter on cf_f6_a -> unresolved -> focus returns to #cf-check-cf_f6_a (NOT body!)
        await evaluate("window.__r3c.delayRecheck=true;document.getElementById('cf-check-cf_f6_a').focus()")
        assert await evaluate("document.activeElement.id === 'cf-check-cf_f6_a'") is True
        await press_enter()
        await wait("typeof window.__r3c.releaseRecheck === 'function'")
        await evaluate("window.__r3c.releaseRecheck();window.__r3c.releaseRecheck=null")
        await wait("!document.getElementById('cf-check-cf_f6_a').disabled")
        assert await evaluate("document.activeElement.id === 'cf-check-cf_f6_a'") is True

        # (b) Keyboard Enter on cf_f6_a -> WHILE in flight, user moves focus to cf_f6_b's toggle button -> A resolves -> focus STAYS on #cf-toggle-cf_f6_b!
        await evaluate("window.__r3c.delayRecheck=true;window.__r3c.recheckResolved.add('cf_f6_a');document.getElementById('cf-check-cf_f6_a').focus()")
        await press_enter()
        await wait("typeof window.__r3c.releaseRecheck === 'function'")
        await evaluate("document.getElementById('cf-toggle-cf_f6_b').focus()")
        assert await evaluate("document.activeElement.id === 'cf-toggle-cf_f6_b'") is True
        await evaluate("window.__r3c.releaseRecheck();window.__r3c.releaseRecheck=null")
        await wait("document.getElementById('cf-check-cf_f6_a') === null")
        assert await evaluate("document.activeElement && document.activeElement.id === 'cf-toggle-cf_f6_b'") is True

        # (c) Keyboard Enter on cf_f6_b -> stays waiting -> B resolves -> focus lands cleanly on cf_f6_b's enabled row button (NOT body!)
        await evaluate("window.__r3c.delayRecheck=true;window.__r3c.recheckResolved.add('cf_f6_b');document.getElementById('cf-check-cf_f6_b').focus()")
        await press_enter()
        await wait("typeof window.__r3c.releaseRecheck === 'function'")
        await evaluate("window.__r3c.releaseRecheck();window.__r3c.releaseRecheck=null")
        await wait("document.getElementById('cf-check-cf_f6_b') === null")
        assert await evaluate("document.activeElement !== document.body && document.activeElement?.closest('tr[data-record-id=\"cf_f6_b\"]') !== null && !document.activeElement.disabled") is True

        # (d) Move focus outside table/feed (#cash-add-deposit-btn) during in-flight recheck -> focus MUST NOT be stolen on resolve!
        await evaluate("window.__r3cBeforeD = window.__r3c.getCount; document.querySelector('tr[data-record-id=\"cf_f6_a\"] button[data-action=\"edit\"]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-save').click()")
        await wait("!document.getElementById('cash-drawer').open && window.__r3c.getCount > window.__r3cBeforeD && document.getElementById('cf-check-cf_f6_a') !== null && !document.getElementById('cf-check-cf_f6_a').disabled")
        await evaluate("window.__r3c.effVer.cf_f6_a = 3; window.__r3c.delayRecheck=true;document.getElementById('cf-check-cf_f6_a').focus()")
        await press_enter()
        await wait("typeof window.__r3c.releaseRecheck === 'function'")
        await evaluate("document.getElementById('cash-add-deposit-btn').focus()")
        assert await evaluate("document.activeElement.id === 'cash-add-deposit-btn'") is True
        await evaluate("window.__r3c.releaseRecheck();window.__r3c.releaseRecheck=null")
        await wait("document.getElementById('cf-check-cf_f6_a') === null")
        assert await evaluate("document.activeElement && document.activeElement.id === 'cash-add-deposit-btn'") is True

        await evaluate("window.fetch = window.__origFetchR3C")

    run_chrome_flow(tmp_path / 'chrome-v18-r3-f04-05-06', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r4_edit_timeout_uncertain_and_drawer_isolation_chrome(tmp_path):
    """Round-4 Findings #01 & #02:
    - #01: Same-account edit timeout / 503 ambiguous closes drawer and creates in-place
      '修改结果待核实' receipt (distinct from 202 '等待扫描') with GET-only verification
      against row facts + new effect version (zero duplicate PATCH).
    - #02: Closing drawer A while PATCH A is in flight and opening drawer B preserves B's
      open state, draft text, dirty state, save button, and client_request_id across A's
      late 202 / 200 / 409 outcomes."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR4A = window.fetch;
            window.__r4a = {
                patchCount: 0,
                postBodies: [],
                recheckPhase: 'old_row',
                delayPatch: false,
                releasePatch: null,
                patchOutcome: '503_timeout',
            };
            const mkRow = (id, remark, amt, effVer, effAmt, effRemark) => ({
                record_id: id, account: 'acct_primary', flow_date: '2026-12-18', broker: 'IBKR',
                flow_type: 'DEPOSIT', amount: amt, currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: amt, remark, is_pending_reconcile: false,
                updated_at_utc: '2026-12-18T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: true, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false, metric_null_reasons: {},
                latest_effect: {
                    account: 'acct_primary', record_id: id, effect_id: 'eff_' + id + '_v' + effVer, version: effVer,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: '2026-12-18', broker: 'IBKR', currency: 'CNY', flow_type: 'DEPOSIT',
                    display_amount: effAmt, deleted: false, requires_external_action: true,
                    requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [],
                    operation_legs: [], can_confirm_effect: true, remark: effRemark,
                },
            });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    const phase = window.__r4a.recheckPhase;
                    let r1;
                    if (phase === 'old_row') {
                        r1 = mkRow('cf_r4_edit', '旧备注', '1000.00', 1, '1000.00', '旧备注');
                    } else if (phase === 'new_row_old_eff') {
                        r1 = mkRow('cf_r4_edit', '新备注', '2500.00', 1, '1000.00', '旧备注');
                    } else {
                        r1 = mkRow('cf_r4_edit', '新备注', '2500.00', 2, '2500.00', '新备注');
                    }
                    const r2 = mkRow('cf_r4_late', '行A原备注', '3000.00', 1, '3000.00', '行A原备注');
                    return new Response(JSON.stringify({
                        account: 'acct_primary', items: [r1, r2], pending_effects: [r1.latest_effect, r2.latest_effect],
                        summary: { total_deposit_cny: '4000.00', total_withdraw_cny: '0.00', net_cny: '4000.00', pending_reconcile_count: 0 },
                        available_years: [2026], known_brokers: ['IBKR'], effects_available: true,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: 2, total_blocker_count: 2, nav_paused: true, effects_available: true },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r4_edit') && m === 'PATCH') {
                    window.__r4a.patchCount += 1;
                    return new Response(JSON.stringify({ success: false, error_code: 'WRITE_BACKEND_UNAVAILABLE', message: '写入服务暂不可用' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r4_late') && m === 'PATCH') {
                    if (window.__r4a.delayPatch) {
                        window.__r4a.delayPatch = false;
                        await new Promise(res => { window.__r4a.releasePatch = res; });
                    }
                    if (window.__r4a.patchOutcome === '202_scan') {
                        return new Response(JSON.stringify({ success: true, record_id: 'cf_r4_late', discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r4a.patchOutcome === '200_ok') {
                        return new Response(JSON.stringify({ success: true, record_id: 'cf_r4_late', discovery_status: 'discovered' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({ success: false, error_code: 'VERSION_CONFLICT', message: '该记录已被更新' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/accounts/acct_primary/cash-flows') && m === 'POST') {
                    const body = JSON.parse(opts.body || '{}');
                    window.__r4a.postBodies.push(body);
                    return new Response(JSON.stringify({ success: true, record_id: 'cf_r4_new_' + window.__r4a.postBodies.length, discovery_status: 'discovered' }), { status: 201, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR4A(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_r4_edit\"]') !== null")

        # --- #01: Same-account edit 503 timeout -> closes drawer & creates '修改结果待核实' ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r4_edit\"] button[data-action=\"edit\"]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-amount').value='2500';document.getElementById('cash-remark').value='新备注';document.getElementById('cash-save').click()")
        await wait("!document.getElementById('cash-drawer').open && document.querySelector('tr[data-record-id=\"cf_r4_edit\"] .cf-fb-state')?.textContent === '修改结果待核实'")
        assert await evaluate("""(() => {
            const tr = document.querySelector('tr[data-record-id="cf_r4_edit"]');
            const detail = document.getElementById('cf-detail-cf_r4_edit')?.textContent || '';
            return tr.querySelector('button[data-action="edit"]') === null
                && detail.includes('未收到修改保存结果')
                && !detail.includes('修改已保存');
        })()""") is True

        # Re-check (1): still old row -> stays unresolved, honest wording, zero extra PATCH
        await evaluate("document.getElementById('cf-check-cf_r4_edit').click()")
        await wait("document.getElementById('cf-detail-cf_r4_edit').textContent.includes('未确认本次修改是否生效')")
        assert await evaluate("window.__r4a.patchCount === 1 && document.querySelector('tr[data-record-id=\"cf_r4_edit\"] .cf-fb-state')?.textContent === '修改结果待核实'") is True

        # Re-check (2): new row + old effect v1 -> stays unresolved
        await evaluate("window.__r4a.recheckPhase='new_row_old_eff';document.getElementById('cf-check-cf_r4_edit').click()")
        await wait("document.getElementById('cf-detail-cf_r4_edit').textContent.includes('仍是修改前的旧影响记录')")
        assert await evaluate("window.__r4a.patchCount === 1") is True

        # Re-check (3): new row + matching new effect v2 -> resolves with toast & zero extra PATCH
        await evaluate("window.__r4a.recheckPhase='new_row_new_eff';document.getElementById('cf-check-cf_r4_edit').click()")
        await wait("document.getElementById('cf-check-cf_r4_edit') === null && document.getElementById('mino-toast-host').textContent.includes('已核实修改已生效')")
        assert await evaluate("window.__r4a.patchCount === 1") is True

        # --- #02: Late A (200 ok, 409 error, 202 scan) NEVER closes or clears newly opened drawer B ---
        for idx, outcome in enumerate(('200_ok', '409_err', '202_scan'), start=1):
            await evaluate("document.querySelector('tr[data-record-id=\"cf_r4_late\"] button[data-action=\"edit\"]').click()")
            await wait("document.getElementById('cash-drawer').open")
            await evaluate(f"window.__r4a.patchOutcome='{outcome}';window.__r4a.delayPatch=true;document.getElementById('cash-remark').value='late-{outcome}';document.getElementById('cash-save').click()")
            await wait("typeof window.__r4a.releasePatch === 'function'")
            await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
            await wait("!document.getElementById('cash-drawer').open")
            # Row A is locked in-flight so user cannot duplicate-edit A while B is opened
            assert await evaluate("document.querySelector('tr[data-record-id=\"cf_r4_late\"] .cf-fb-state')?.textContent === '保存中'") is True
            # Open drawer B for new deposit and type draft
            await evaluate("document.getElementById('cash-add-deposit-btn').click()")
            await wait("document.getElementById('cash-drawer').open && !document.getElementById('cash-save').disabled")
            await evaluate(f"document.getElementById('cash-broker').value='IBKR';document.getElementById('cash-amount').value='{100 * idx}';document.getElementById('cash-remark').value='draft-B-{outcome}';document.getElementById('cash-remark').dispatchEvent(new Event('input', {{ bubbles: true }}))")
            # Release A's late response while B is open!
            await evaluate("window.__r4a.releasePatch();window.__r4a.releasePatch=null")
            await asyncio.sleep(0.25)
            b_state = await evaluate("""({
                open: document.getElementById('cash-drawer').open,
                remark: document.getElementById('cash-remark').value,
                noticeHidden: document.getElementById('cash-drawer-notice').hidden,
                saveDisabled: document.getElementById('cash-save').disabled,
            })""")
            assert b_state == {'open': True, 'remark': f'draft-B-{outcome}', 'noticeHidden': True, 'saveDisabled': False}, (outcome, b_state)
            # Submit B and confirm B still has its own valid non-empty client_request_id!
            await evaluate("document.getElementById('cash-save').click()")
            await wait(f"!document.getElementById('cash-drawer').open && window.__r4a.postBodies.length === {idx}")
            req_id = await evaluate(f"window.__r4a.postBodies[{idx - 1}].client_request_id")
            assert isinstance(req_id, str) and len(req_id) >= 16, (outcome, req_id)
            if outcome == '409_err':
                # Round-5 #02: late 409 rejection is visibly preserved on cf_r4_late until refreshed/dismissed
                await wait("document.querySelector('tr[data-record-id=\"cf_r4_late\"] .cf-fb-state')?.textContent === '修改未保存'")
                await evaluate("document.getElementById('cf-check-cf_r4_late').click()")
                await wait("document.querySelector('tr[data-record-id=\"cf_r4_late\"] button[data-action=\"edit\"]') !== null")

        # After the final 202_scan outcome on cf_r4_late, its receipt is visible in the table
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_r4_late\"] .cf-fb-state')?.textContent === '修改已保存 · 等待扫描'") is True
        await evaluate("window.fetch = window.__origFetchR4A")

    run_chrome_flow(tmp_path / 'chrome-v18-r4-f01-02', flow, expected_network_statuses=(401, 409, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r4_fast_roundtrip_late_202_and_fx_button_recovery_chrome(tmp_path):
    """Round-4 Findings #03 & #04:
    - #03: Fast A->B->A switch BEFORE late PATCH 202 returns keeps row locked while in-flight
      and immediately projects the '等待扫描' receipt onto A when 202 arrives (zero extra writes).
    - #04: Account FX backfill across A->B->A recovers button state and syncs list automatically
      on 503 error, partial backfill, and full backfill without manual filter re-trigger."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR4B = window.fetch;
            window.__r4b = {
                patchCount: 0,
                fxPostCount: 0,
                delayPatch: false,
                releasePatch: null,
                delayFx: false,
                releaseFx: null,
                fxMode: 'err_503',
                pendingFx: 2,
                scanned: false,
            };
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    const row = {
                        record_id: 'cf_r4_rt', account: 'acct_primary', flow_date: '2026-12-18', broker: 'IBKR',
                        flow_type: 'DEPOSIT', amount: '1500.00', currency: 'CNY', exchange_rate: '1.0000',
                        cny_amount: '1500.00', remark: window.__r4b.scanned ? 'rt-edited' : 'rt-orig',
                        is_pending_reconcile: false, updated_at_utc: '2026-12-18T08:00:00Z',
                        can_modify: true, modify_blocked_reason: null, can_confirm_effect: true,
                        delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                        fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false, metric_null_reasons: {},
                        latest_effect: {
                            account: 'acct_primary', record_id: 'cf_r4_rt',
                            effect_id: window.__r4b.scanned ? 'eff_rt_v2' : 'eff_rt_v1',
                            version: window.__r4b.scanned ? 2 : 1,
                            state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                            flow_date: '2026-12-18', broker: 'IBKR', currency: 'CNY', flow_type: 'DEPOSIT',
                            display_amount: '1500.00', deleted: false, requires_external_action: true,
                            requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [],
                            operation_legs: [], can_confirm_effect: true, remark: window.__r4b.scanned ? 'rt-edited' : 'rt-orig',
                        },
                    };
                    return new Response(JSON.stringify({
                        account: 'acct_primary', items: [row], pending_effects: [row.latest_effect],
                        summary: { total_deposit_cny: '1500.00', total_withdraw_cny: '0.00', net_cny: '1500.00', pending_reconcile_count: window.__r4b.pendingFx },
                        available_years: [2026], known_brokers: ['IBKR'], effects_available: true,
                        nav_blockers: {
                            account: 'acct_primary', pending_fx_count: window.__r4b.pendingFx,
                            fx_gap_count: window.__r4b.pendingFx, pending_effect_count: 1,
                            total_blocker_count: 1 + window.__r4b.pendingFx, nav_paused: true, effects_available: true,
                        },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r4_rt') && m === 'PATCH') {
                    window.__r4b.patchCount += 1;
                    if (window.__r4b.delayPatch) {
                        window.__r4b.delayPatch = false;
                        await new Promise(res => { window.__r4b.releasePatch = res; });
                    }
                    return new Response(JSON.stringify({ success: true, record_id: 'cf_r4_rt', discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/cash-flows/reconcile-fx') && m === 'POST') {
                    window.__r4b.fxPostCount += 1;
                    if (window.__r4b.delayFx) {
                        window.__r4b.delayFx = false;
                        await new Promise(res => { window.__r4b.releaseFx = res; });
                    }
                    if (window.__r4b.fxMode === 'err_503') {
                        return new Response(JSON.stringify({ success: false, message: '补汇服务超时' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r4b.fxMode === 'partial') {
                        window.__r4b.pendingFx = 1;
                        return new Response(JSON.stringify({ success: true, scanned: 2, backfilled: 1, still_pending: 1, timed_out: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    window.__r4b.pendingFx = 0;
                    return new Response(JSON.stringify({ success: true, scanned: 1, backfilled: 1, still_pending: 0, timed_out: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR4B(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_r4_rt\"]') !== null")

        # --- #03: Edit A (delayed) -> close drawer -> A->B->A -> list loads -> release PATCH 202 -> receipt projects immediately! ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r4_rt\"] button[data-action=\"edit\"]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("window.__r4b.delayPatch=true;document.getElementById('cash-remark').value='rt-edited';document.getElementById('cash-save').click()")
        await wait("typeof window.__r4b.releasePatch === 'function'")
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.querySelector('tr[data-record-id=\"cf_r4_rt\"]') === null")
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.querySelector('tr[data-record-id=\"cf_r4_rt\"] .cf-fb-state')?.textContent === '保存中'")
        await evaluate("window.__r4b.releasePatch();window.__r4b.releasePatch=null")
        await wait("document.querySelector('tr[data-record-id=\"cf_r4_rt\"] .cf-fb-state')?.textContent === '修改已保存 · 等待扫描' && !document.getElementById('cf-check-cf_r4_rt').disabled")
        # Re-check resolves cleanly with zero extra PATCH
        await evaluate("window.__r4b.scanned=true;document.getElementById('cf-check-cf_r4_rt').click()")
        await wait("document.getElementById('cf-check-cf_r4_rt') === null")
        assert await evaluate("window.__r4b.patchCount === 1") is True

        # --- #04: Account FX backfill across A->B->A (error, partial, full) without manual filter refresh ---
        async def roundtrip_a_b_a():
            await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_secondary'; el.dispatchEvent(new Event('change')); })()")
            await wait("document.getElementById('cash-reconcile-fx-btn') === null")
            await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_primary'; el.dispatchEvent(new Event('change')); })()")
            await wait("document.getElementById('cash-reconcile-fx-btn') !== null && document.getElementById('cash-reconcile-fx-btn').disabled && document.getElementById('cash-reconcile-fx-btn').textContent === '补汇中…'")

        # (a) 503 error across A->B->A: button recovers & notice shows on A
        await evaluate("window.__r4b.fxMode='err_503';window.__r4b.delayFx=true;document.getElementById('cash-reconcile-fx-btn').click()")
        await wait("typeof window.__r4b.releaseFx === 'function'")
        await roundtrip_a_b_a()
        await evaluate("window.__r4b.releaseFx();window.__r4b.releaseFx=null")
        await wait("!document.getElementById('cash-reconcile-fx-btn').disabled && document.getElementById('cash-reconcile-fx-btn').textContent === '补齐本账户汇率' && !document.getElementById('business-notice').hidden")
        assert await evaluate("window.__r4b.fxPostCount === 1 && !document.getElementById('cash-reconcile-fx-btn').hasAttribute('aria-busy')") is True

        # (b) Partial backfill across A->B->A: list auto-refreshes to 1 pending, button enabled!
        await evaluate("window.__r4b.fxMode='partial';window.__r4b.delayFx=true;document.getElementById('cash-reconcile-fx-btn').click()")
        await wait("typeof window.__r4b.releaseFx === 'function'")
        await roundtrip_a_b_a()
        await evaluate("window.__r4b.releaseFx();window.__r4b.releaseFx=null")
        await wait(
            "document.getElementById('cash-reconcile-fx-btn') !== null "
            "&& !document.getElementById('cash-reconcile-fx-btn').disabled "
            "&& document.getElementById('cash-pending').textContent.includes('共 1') "
            "&& document.getElementById('mino-toast-host').textContent.includes('仍有 1')"
        )
        assert await evaluate(
            "window.__r4b.fxPostCount === 2 "
            "&& !document.getElementById('cash-reconcile-fx-btn').hasAttribute('aria-busy') "
            "&& document.getElementById('mino-toast-host').textContent.includes('已补齐本账户 1') "
            "&& document.getElementById('mino-toast-host').textContent.includes('仍有 1')"
        ) is True

        # (c) Full backfill across A->B->A: list auto-refreshes and clears FX bar cleanly!
        await evaluate("window.__r4b.fxMode='full';window.__r4b.delayFx=true;document.getElementById('cash-reconcile-fx-btn').click()")
        await wait("typeof window.__r4b.releaseFx === 'function'")
        await roundtrip_a_b_a()
        await evaluate("window.__r4b.releaseFx();window.__r4b.releaseFx=null")
        await wait("document.getElementById('cash-reconcile-fx-btn') === null && document.getElementById('mino-toast-host').textContent.includes('已补齐本账户 1')")
        assert await evaluate("window.__r4b.fxPostCount === 3") is True
        await evaluate("window.fetch = window.__origFetchR4B")

    run_chrome_flow(tmp_path / 'chrome-v18-r4-f03-04', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r4_protected_409_readonly_futu_claimed_voucher_and_delete_nav_risk_chrome(tmp_path):
    """Round-4 Findings #05, #06 & #07:
    - #05: 409 EFFECT_IN_PROGRESS in preview & confirm locks modal (no retry POST loop)
      and runs read-only GET to classify applying ('处理中'), compensation_pending ('需人工核查'),
      or unavailable ('状态待核实') without issuing extra POSTs.
    - #06: 409 FUTU_POSTING_ALREADY_CLAIMED in routine date-only mode reveals voucher input,
      keeps duplicate voucher rejected, and enables confirm with a unique voucher.
    - #07: Delete dialog conditionally discloses NAV-pause risk for will_create_effect=true
      (manual & Futu) and omits it for mode='none' (will_create_effect=false)."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR4C = window.fetch;
            window.__r4c = {
                previewPosts: 0,
                confirmPosts: 0,
                getStateA: 'applying',
                getStateB: 'compensation_pending',
                effectsAvail: true,
                confirmProtected: true,
            };
            const mkRow = (id, broker, remark, extra = {}) => ({
                record_id: id, account: 'acct_primary', flow_date: '2026-12-18', broker,
                flow_type: 'DEPOSIT', amount: '1000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '1000.00', remark, is_pending_reconcile: false,
                updated_at_utc: '2026-12-18T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: Boolean(extra.canConfirm), delete_requires_reversal_choice: Boolean(extra.revChoice),
                fx_source: 'cny_fixed', fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false,
                metric_null_reasons: {}, latest_effect: extra.eff || null,
            });
            const mkEff = (id, broker, state, outcome, futu = false) => ({
                account: 'acct_primary', record_id: id, effect_id: 'eff_' + id, version: 1,
                state, mode: futu ? 'record_only' : 'apply', outcome_kind: outcome, outcome_detail: outcome,
                flow_date: '2026-12-18', broker, currency: 'CNY', flow_type: 'DEPOSIT',
                display_amount: '1000.00', deleted: false, requires_external_action: !futu,
                requires_futu_posting: futu, requires_futu_voucher: false, futu_anomaly_reasons: [],
                operation_legs: [], can_confirm_effect: state === 'pending', remark: id,
            });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    const effA = mkEff('cf_p5_a', 'IBKR', window.__r4c.getStateA, window.__r4c.getStateA === 'applying' ? 'applying' : 'pending');
                    const effB = mkEff('cf_p5_b', 'IBKR', window.__r4c.getStateB, window.__r4c.getStateB === 'compensation_pending' ? 'failed' : 'pending');
                    const effF = mkEff('cf_p6_futu', '富途', 'pending', 'pending', true);
                    const effNone = null;
                    const items = [
                        mkRow('cf_p5_a', 'IBKR', 'p5-preview', { canConfirm: true, revChoice: true, eff: window.__r4c.effectsAvail ? effA : null }),
                        mkRow('cf_p5_b', 'IBKR', 'p5-confirm', { canConfirm: true, revChoice: false, eff: window.__r4c.effectsAvail ? effB : null }),
                        mkRow('cf_p6_futu', '富途', 'p6-futu-claim', { canConfirm: true, revChoice: false, eff: window.__r4c.effectsAvail ? effF : null }),
                        mkRow('cf_p7_none', 'IBKR', 'p7-no-effect', { canConfirm: false, revChoice: false, eff: effNone }),
                    ];
                    return new Response(JSON.stringify({
                        account: 'acct_primary', items,
                        pending_effects: window.__r4c.effectsAvail ? [effA, effB, effF] : [],
                        summary: { total_deposit_cny: '4000.00', total_withdraw_cny: '0.00', net_cny: '4000.00', pending_reconcile_count: 0 },
                        available_years: [2026], known_brokers: ['IBKR', '富途'], effects_available: window.__r4c.effectsAvail,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: 3, total_blocker_count: 3, nav_paused: true, effects_available: window.__r4c.effectsAvail },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff_cf_p5_a/preview') && m === 'POST') {
                    window.__r4c.previewPosts += 1;
                    return new Response(JSON.stringify({ success: false, error_code: 'EFFECT_IN_PROGRESS', message: '该记录关联的现金变动正在处理中，暂不可修改或删除' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff_cf_p5_b/preview') && m === 'POST') {
                    window.__r4c.previewPosts += 1;
                    return new Response(JSON.stringify({
                        success: true, mode: 'apply', preview_hash: 'h_p5b',
                        target_rows: [{ target: { broker: 'IBKR', currency: 'CNY' }, before: { quantity: '5000.00' }, target_quantity: '6000.00', delta: '1000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff_cf_p5_b/confirm') && m === 'POST') {
                    window.__r4c.confirmPosts += 1;
                    return new Response(JSON.stringify({ success: false, error_code: 'EFFECT_IN_PROGRESS', message: '该记录关联的现金变动正在处理中，暂不可修改或删除' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff_cf_p6_futu/preview') && m === 'POST') {
                    const body = JSON.parse(opts.body || '{}');
                    const ref = (body.futu_posting && body.futu_posting.reference) || '';
                    if (!ref || ref === 'V-DUP') {
                        return new Response(JSON.stringify({ success: false, error_code: 'FUTU_POSTING_ALREADY_CLAIMED', message: '该笔富途入账记录已被其他现金流认领，请核对凭证编号避免重复' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({ success: true, mode: 'record_only', target_source: 'futu_posting_record_only', preview_hash: 'h_futu_ok', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_p5_a/delete-preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, will_create_effect: true, requires_reversal_choice: true, mode: 'apply', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_p5_b/delete-preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, will_create_effect: true, requires_reversal_choice: false, mode: 'record_only', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_p6_futu/delete-preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, will_create_effect: true, requires_reversal_choice: false, mode: 'record_only', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_p7_none/delete-preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, will_create_effect: false, requires_reversal_choice: false, mode: 'none', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR4C(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_p5_a\"]') !== null")

        # --- #07: Delete dialog conditional NAV-pause disclosure ---
        # (a) Manual with prior effect (will_create_effect=true, requires_reversal_choice=true)
        await evaluate("document.querySelector('tr[data-record-id=\"cf_p5_a\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-reversal-wrap').hidden")
        assert await evaluate("(() => { const t = document.getElementById('cash-delete-note').textContent; return t.includes('余额冲销待办') && t.includes('核对前暂停正式净值写入') && t.includes('删除不可撤销') && t.includes('不自动重算历史净值'); })()") is True
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")

        # (b) Record-only (will_create_effect=true, requires_reversal_choice=false) for BOTH Futu and manual:
        # full risk appears ONCE in #cash-delete-note, #delete-preview-card & status row stay hidden/empty, MUST NOT claim 余额冲销待办
        for rec_id, expected_no_rev in (('cf_p6_futu', '富途流水不冲销余额'), ('cf_p5_b', '本次不冲销现金余额')):
            await evaluate(f"document.querySelector('tr[data-record-id=\"{rec_id}\"] button[data-action=\"delete\"]').click()")
            await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
            ro_snap = await evaluate("""(() => {
                const dlg = document.getElementById('delete-confirm-dialog');
                const note = document.getElementById('cash-delete-note').textContent;
                const card = document.getElementById('delete-preview-card');
                const statusRow = document.getElementById('delete-status-row');
                const dlgText = dlg.innerText || dlg.textContent || '';
                return {
                    note,
                    cardHidden: card.hidden,
                    cardFlat: card.classList.contains('is-flat'),
                    cardText: card.textContent.trim(),
                    revHidden: document.getElementById('delete-reversal-wrap').hidden,
                    statusRowHidden: statusRow.hidden,
                    noRevCount: (dlgText.match(/不冲销/g) || []).length,
                    reconcileCount: (dlgText.match(/生成核对记录/g) || []).length,
                };
            })()""")
            assert ro_snap['cardHidden'] is True and ro_snap['cardFlat'] is False and ro_snap['cardText'] == '', (rec_id, ro_snap)
            assert ro_snap['revHidden'] is True and ro_snap['statusRowHidden'] is True, (rec_id, ro_snap)
            assert ro_snap['noRevCount'] == 1 and ro_snap['reconcileCount'] == 1, (rec_id, ro_snap)
            assert expected_no_rev in ro_snap['note'], (rec_id, ro_snap)
            assert '删除不可撤销' in ro_snap['note'] and '不自动重算历史净值' in ro_snap['note'], (rec_id, ro_snap)
            assert '删除后将生成核对记录' in ro_snap['note'] and '核对前暂停正式净值写入' in ro_snap['note'], (rec_id, ro_snap)
            assert '余额冲销待办' not in ro_snap['note'], (rec_id, ro_snap)
            await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
            await wait("!document.getElementById('delete-confirm-dialog').open")

        # (c) No prior effect (will_create_effect=false, mode=none) -> MUST NOT claim NAV pause!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_p7_none\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        none_txt = await evaluate("({ note: document.getElementById('cash-delete-note').textContent, card: document.getElementById('delete-preview-card').textContent })")
        assert '暂停' not in none_txt['note'] and '暂停' not in none_txt['card'] and '不冲销现金余额' in none_txt['note'], none_txt
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")

        # --- #05 (a): Preview 409 EFFECT_IN_PROGRESS -> read-only GET classifies '处理中', no retry POST! ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_p5_a\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('effect-fieldset').disabled && document.getElementById('effect-retry').hidden && document.querySelector('tr[data-record-id=\"cf_p5_a\"] .cf-fb-state')?.textContent === '处理中'")
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")
        prev_posts = await evaluate("window.__r4c.previewPosts")
        assert prev_posts == 1
        # Re-check on receipt uses GET only (zero POSTs!)
        await evaluate("document.getElementById('cf-check-cf_p5_a').click()")
        await wait("!document.getElementById('cf-check-cf_p5_a').disabled")
        assert await evaluate("window.__r4c.previewPosts === 1 && window.__r4c.confirmPosts === 0 && document.querySelector('tr[data-record-id=\"cf_p5_a\"] .cf-fb-state')?.textContent === '处理中'") is True

        # --- #05 (b): Confirm 409 EFFECT_IN_PROGRESS -> read-only GET classifies '需人工核查', no retry POST! ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_p5_b\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("document.getElementById('effect-fieldset').disabled && document.getElementById('effect-retry').hidden && document.querySelector('tr[data-record-id=\"cf_p5_b\"] .cf-fb-state')?.textContent === '需人工核查'")
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_p5_b\"] .row-act.is-primary') === null && document.querySelector('tr[data-record-id=\"cf_p5_b\"] .cf-fb-state')?.textContent === '需人工核查'") is True
        await evaluate("document.getElementById('cf-check-cf_p5_b').click()")
        await wait("!document.getElementById('cf-check-cf_p5_b').disabled")
        assert await evaluate("window.__r4c.confirmPosts === 1 && document.querySelector('tr[data-record-id=\"cf_p5_b\"] .cf-fb-state')?.textContent === '需人工核查'") is True

        # --- #06: Futu date-only 409 FUTU_POSTING_ALREADY_CLAIMED reveals voucher input, rejects duplicate, accepts unique ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_p6_futu\"] .row-act.is-primary').click()")
        await wait("document.getElementById('effect-confirm-dialog').open && document.getElementById('effect-voucher-wrap').hidden")
        await evaluate("document.getElementById('effect-posted-date').value='2026-12-18';document.getElementById('effect-arrival-confirmed').checked=true;document.getElementById('effect-arrival-confirmed').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-voucher-wrap').hidden && document.getElementById('effect-confirm').disabled && document.getElementById('effect-retry').hidden")
        assert await evaluate("document.activeElement === document.getElementById('effect-reference') && document.getElementById('effect-voucher-reason').textContent.includes('认领')") is True
        # Duplicate voucher stays rejected
        await evaluate("document.getElementById('effect-reference').value='V-DUP';document.getElementById('effect-reference').dispatchEvent(new Event('input'))")
        await wait("document.getElementById('effect-notice').textContent.includes('认领') && document.getElementById('effect-confirm').disabled")
        # Unique voucher enables confirm!
        await evaluate("document.getElementById('effect-reference').value='V-UNIQUE';document.getElementById('effect-reference').dispatchEvent(new Event('input'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")

        await evaluate("window.fetch = window.__origFetchR4C")

    run_chrome_flow(tmp_path / 'chrome-v18-r4-f05-06-07', flow, expected_network_statuses=(401, 409))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r5_holding_delete_finally_cannot_bypass_cash_delete_preview_gate_chrome(tmp_path):
    """Round-5 Finding #01: late refreshAfterHoldingWrite finally MUST NOT re-enable the shared
    #cash-delete-submit button across a new cash delete dialog, and cash delete submit MUST
    independently verify valid preview auth (zero DELETE for in-flight, missing, or negative preview)."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("document.querySelectorAll('#holdings-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR5A = window.fetch;
            window.__r5a = {
                delayHoldingRefresh: false,
                releaseHoldingRefresh: null,
                delayDelPreview: false,
                releaseDelPreview: null,
                delPreviewMode: 'missing',
                cashDeleteCalls: 0,
            };
            const cfRow = (id, revChoice) => ({
                record_id: id, account: 'acct_primary', flow_date: '2026-12-18', broker: 'IBKR',
                flow_type: 'DEPOSIT', amount: '5000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '5000.00', remark: 'r5-' + id, is_pending_reconcile: false,
                updated_at_utc: '2026-12-18T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: false, delete_requires_reversal_choice: revChoice, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
            });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/manual-holdings/') && m === 'DELETE') {
                    window.__r5a.delayHoldingRefresh = true;
                    return new Response(JSON.stringify({ success: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/manual-holdings') && m === 'GET' && window.__r5a.delayHoldingRefresh) {
                    window.__r5a.delayHoldingRefresh = false;
                    await new Promise(res => { window.__r5a.releaseHoldingRefresh = res; });
                    return window.__origFetchR5A(url, opts);
                }
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    return new Response(JSON.stringify({
                        account: 'acct_primary',
                        items: [cfRow('cf_r5_rev', true), cfRow('cf_r5_none', false)],
                        pending_effects: [],
                        summary: { total_deposit_cny: '10000.00', total_withdraw_cny: '0.00', net_cny: '10000.00', pending_reconcile_count: 0 },
                        available_years: [2026], known_brokers: ['IBKR'], effects_available: true,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: 0, total_blocker_count: 0, nav_paused: false, effects_available: true },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_r5_rev/delete-preview') && m === 'POST') {
                    const body = JSON.parse(opts.body || '{}');
                    const act = body.external_action || null;
                    if (window.__r5a.delayDelPreview) {
                        window.__r5a.delayDelPreview = false;
                        await new Promise(res => { window.__r5a.releaseDelPreview = res; });
                    }
                    if (!act) {
                        return new Response(JSON.stringify({ success: true, will_create_effect: true, requires_reversal_choice: true, mode: 'apply', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r5a.delPreviewMode === 'missing') {
                        return new Response(JSON.stringify({
                            success: true, will_create_effect: true, requires_reversal_choice: true, mode: 'apply',
                            target_rows: [{ target: { broker: 'IBKR', currency: 'CNY' }, before: { quantity: null }, delta: '-5000.00', target_quantity: null }],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r5a.delPreviewMode === 'negative') {
                        return new Response(JSON.stringify({
                            success: true, will_create_effect: true, requires_reversal_choice: true, mode: 'apply',
                            target_rows: [{ target: { broker: 'IBKR', currency: 'CNY' }, before: { quantity: '1000.00' }, delta: '-5000.00', target_quantity: '-4000.00' }],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({
                        success: true, will_create_effect: true, requires_reversal_choice: true, mode: 'apply',
                        target_rows: [{ target: { broker: 'IBKR', currency: 'CNY' }, before: { quantity: '8000.00' }, delta: '-5000.00', target_quantity: '3000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_r5_none/delete-preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, will_create_effect: false, requires_reversal_choice: false, mode: 'none', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/') && m === 'DELETE') {
                    window.__r5a.cashDeleteCalls += 1;
                    return new Response(JSON.stringify({ success: true, deleted: true, reversal_status: 'completed' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR5A(url, opts);
            };
        })()""")

        async def trigger_holding_delete_with_delayed_refresh():
            await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
            await wait("!document.getElementById('holdings-view').hidden && document.querySelector('#holdings-table button[data-action=\"delete\"]') !== null")
            await evaluate("window.__r5a.releaseHoldingRefresh = null; document.querySelector('#holdings-table button[data-action=\"delete\"]').click()")
            await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
            await evaluate("document.getElementById('cash-delete-submit').click()")
            await wait("!document.getElementById('delete-confirm-dialog').open && typeof window.__r5a.releaseHoldingRefresh === 'function'")
            await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
            await wait("!document.getElementById('cash-view').hidden")
            await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
            await wait("document.querySelector('tr[data-record-id=\"cf_r5_rev\"]') !== null")

        # (a) Preview still in-flight when stale holding delete refresh finishes -> button stays disabled, ZERO DELETE
        await trigger_holding_delete_with_delayed_refresh()
        await evaluate("window.__r5a.delayDelPreview = true; document.querySelector('tr[data-record-id=\"cf_r5_rev\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && typeof window.__r5a.releaseDelPreview === 'function'")
        await evaluate("window.__r5a.releaseHoldingRefresh(); window.__r5a.releaseHoldingRefresh = null")
        await asyncio.sleep(0.2)
        in_flight_snap = await evaluate("""(() => {
            const btn = document.getElementById('cash-delete-submit');
            const st = getComputedStyle(btn);
            return {
                disabled: btn.disabled,
                bg: st.backgroundColor,
                opacity: st.opacity,
                cardHidden: document.getElementById('delete-preview-card').hidden,
                notice: document.getElementById('cash-delete-notice').textContent,
            };
        })()""")
        assert in_flight_snap['disabled'] is True and in_flight_snap['cardHidden'] is True and in_flight_snap['opacity'] == '1', in_flight_snap
        assert '正在读取' in in_flight_snap['notice'], in_flight_snap
        await evaluate("document.getElementById('cash-delete-submit').click()")
        assert await evaluate("window.__r5a.cashDeleteCalls") == 0
        await evaluate("window.__r5a.releaseDelPreview(); window.__r5a.releaseDelPreview = null")
        await wait("!document.getElementById('delete-reversal-wrap').hidden")
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")

        # (b) Missing balance & (c) negative balance when stale holding delete refresh finishes -> button stays disabled, ZERO DELETE, no grey placeholder box, neutral grey disabled style
        for mode, expect_txt in (('missing', '余额缺失，暂不能删除'), ('negative', '冲销后余额将为负数，暂不能删除')):
            await trigger_holding_delete_with_delayed_refresh()
            await evaluate(f"window.__r5a.delPreviewMode='{mode}'; document.querySelector('tr[data-record-id=\"cf_r5_rev\"] button[data-action=\"delete\"]').click()")
            await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-reversal-wrap').hidden")
            await evaluate("document.getElementById('delete-reversal-action').value='apply_delta'; document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
            await wait("!document.getElementById('cash-delete-notice').hidden && document.getElementById('cash-delete-submit').disabled")
            await evaluate("window.__r5a.releaseHoldingRefresh(); window.__r5a.releaseHoldingRefresh = null")
            await asyncio.sleep(0.2)
            blocked_snap = await evaluate("""(() => {
                const btn = document.getElementById('cash-delete-submit');
                const st = getComputedStyle(btn);
                return {
                    disabled: btn.disabled,
                    bg: st.backgroundColor,
                    opacity: st.opacity,
                    cardHidden: document.getElementById('delete-preview-card').hidden,
                    notice: document.getElementById('cash-delete-notice').textContent,
                    retryText: document.getElementById('delete-retry').textContent,
                    retryHidden: document.getElementById('delete-retry').hidden,
                };
            })()""")
            assert blocked_snap['disabled'] is True and blocked_snap['cardHidden'] is True and blocked_snap['retryHidden'] is False, (mode, blocked_snap)
            assert expect_txt in blocked_snap['notice'] and blocked_snap['retryText'] == '重新预览', (mode, blocked_snap)
            # Neutral grey disabled button (R≈G≈B, not washed-out danger red/pink)
            rgb = [int(x) for x in blocked_snap['bg'].replace('rgb(', '').replace(')', '').split(',')]
            assert max(rgb) - min(rgb) <= 16 and blocked_snap['opacity'] == '1', (mode, blocked_snap)
            await evaluate("document.getElementById('cash-delete-submit').click()")
            assert await evaluate("window.__r5a.cashDeleteCalls") == 0, mode
            await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
            await wait("!document.getElementById('delete-confirm-dialog').open")

        # (d) Normal no-reversal delete & valid reversal delete still work
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r5_none\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && window.__r5a.cashDeleteCalls === 1")

        await evaluate("window.__r5a.delPreviewMode='valid'; document.querySelector('tr[data-record-id=\"cf_r5_rev\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-reversal-wrap').hidden")
        await evaluate("document.getElementById('delete-reversal-action').value='apply_delta'; document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && window.__r5a.cashDeleteCalls === 2")

        await evaluate("window.fetch = window.__origFetchR5A")

    run_chrome_flow(tmp_path / 'chrome-v18-r5-f01', flow, expected_network_statuses=(401,))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r5_late_deterministic_reject_visible_and_202_refresh_fail_stale_summary_chrome(tmp_path):
    """Round-5 Findings #02, #03 & FX skipped wording:
    - #02: Late deterministic 409 rejection after closing drawer / opening draft B / switching accounts
      stays visible on original account & record (without polluting B or inflating pending count) and
      recovers read-only via refresh/dismiss with zero extra writes.
    - #03: 202 pending_scan + post-write GET failure displays BOTH pending_scan AND refresh failure
      simultaneously, flags summary as stale, and GET recovery refreshes summary WITHOUT clearing
      the unresolved pending_scan business state.
    - FX skipped: backfilled=1, scanned=2, still_pending=0 reports the skipped record honestly."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR5B = window.fetch;
            window.__r5b = {
                patchCount: 0,
                postCount: 0,
                delayPatch: false,
                releasePatch: null,
                delayPost: false,
                releasePost: null,
                postMode: 'dup_409',
                failCashGetCount: 0,
                createdVisible: false,
                createdScanned: false,
                pendingFx: 2,
            };
            const baseRow = {
                record_id: 'cf_r5_a', account: 'acct_primary', flow_date: '2026-12-18', broker: 'IBKR',
                flow_type: 'DEPOSIT', amount: '1000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '1000.00', remark: 'orig-a', is_pending_reconcile: false,
                updated_at_utc: '2026-12-18T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: false, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
            };
            const createdRow = () => ({
                record_id: 'cf_r5_202', account: 'acct_primary', flow_date: '2026-12-19', broker: 'IBKR',
                flow_type: 'DEPOSIT', amount: '2000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '2000.00', remark: 'new-202', is_pending_reconcile: false,
                updated_at_utc: '2026-12-19T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: window.__r5b.createdScanned, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-19', fx_used_prior_quote_date: false, metric_null_reasons: {},
                latest_effect: window.__r5b.createdScanned ? {
                    account: 'acct_primary', record_id: 'cf_r5_202', effect_id: 'eff_r5_202', version: 1,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: '2026-12-19', broker: 'IBKR', currency: 'CNY', flow_type: 'DEPOSIT',
                    display_amount: '2000.00', deleted: false, requires_external_action: true,
                    requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [],
                    operation_legs: [], can_confirm_effect: true, remark: 'new-202',
                } : null,
            });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    if (window.__r5b.failCashGetCount > 0) {
                        window.__r5b.failCashGetCount -= 1;
                        return new Response(JSON.stringify({ success: false, message: '列表暂不可用' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const items = (window.__r5b.createdVisible ? [createdRow(), baseRow] : [baseRow])
                        .filter(r => !(window.__r5b.deletedA && r.record_id === 'cf_r5_a'));
                    const netVal = items.reduce((acc, r) => acc + Number(r.cny_amount || 0), 0);
                    const net = netVal.toFixed(2);
                    const pendings = items.filter(r => r.latest_effect).map(r => r.latest_effect);
                    return new Response(JSON.stringify({
                        account: 'acct_primary', items, pending_effects: pendings,
                        summary: { total_deposit_cny: net, total_withdraw_cny: '0.00', net_cny: net, pending_reconcile_count: 0 },
                        available_years: [2026], known_brokers: ['IBKR'], effects_available: true,
                        nav_blockers: {
                            account: 'acct_primary', pending_fx_count: window.__r5b.pendingFx,
                            fx_gap_count: window.__r5b.pendingFx, pending_effect_count: pendings.length,
                            total_blocker_count: pendings.length + window.__r5b.pendingFx,
                            nav_paused: (pendings.length + window.__r5b.pendingFx) > 0, effects_available: true,
                        },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r5_a') && m === 'PATCH') {
                    window.__r5b.patchCount += 1;
                    if (window.__r5b.delayPatch) {
                        window.__r5b.delayPatch = false;
                        await new Promise(res => { window.__r5b.releasePatch = res; });
                    }
                    return new Response(JSON.stringify({ success: false, error_code: 'VERSION_CONFLICT', message: '该记录已被其他操作更新，请刷新后重试' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/accounts/acct_primary/cash-flows') && m === 'POST') {
                    window.__r5b.postCount += 1;
                    if (window.__r5b.delayPost) {
                        window.__r5b.delayPost = false;
                        await new Promise(res => { window.__r5b.releasePost = res; });
                    }
                    if (window.__r5b.postMode === 'dup_409') {
                        return new Response(JSON.stringify({ success: false, error_code: 'CASH_FLOW_DUPLICATE', message: '同日期、同券商、同币种、同金额的现金流已存在或待核实' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    window.__r5b.failCashGetCount = 2;
                    return new Response(JSON.stringify({ success: true, record_id: 'cf_r5_202', discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r5_a') && m === 'DELETE') {
                    window.__r5b.deleteCount = (window.__r5b.deleteCount || 0) + 1;
                    window.__r5b.deletedA = true;
                    window.__r5b.failCashGetCount = 1;
                    return new Response(JSON.stringify({ success: true, deleted: true, discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_r5_a/delete-preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, will_create_effect: true, requires_reversal_choice: false, mode: 'record_only', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/cash-flows/reconcile-fx') && m === 'POST') {
                    window.__r5b.pendingFx = 1;
                    return new Response(JSON.stringify({ success: true, scanned: 2, backfilled: 1, still_pending: 0, timed_out: false }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR5B(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_r5_a\"]') !== null")

        # --- FX skipped wording check: scanned=2, backfilled=1, still_pending=0 -> mentions 1 skipped! ---
        await evaluate("document.getElementById('cash-reconcile-fx-btn').click()")
        await wait("document.getElementById('mino-toast-host').textContent.includes('跳过')")
        fx_toast = await evaluate("document.getElementById('mino-toast-host').textContent.replace(/\\u00a0/g, ' ')")
        assert '已补齐本账户 1 笔汇率' in fx_toast and '另有 1 笔' in fx_toast and '跳过' in fx_toast, fx_toast
        await evaluate("window.__r5b.pendingFx = 0; document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('cash-reconcile-fx-btn') === null")

        # --- #02 (a): Edit A delayed 409 VERSION_CONFLICT while draft B open -> B intact, A shows '修改未保存' ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r5_a\"] button[data-action=\"edit\"]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("window.__r5b.delayPatch=true; document.getElementById('cash-remark').value='edit-conflict'; document.getElementById('cash-save').click()")
        await wait("typeof window.__r5b.releasePatch === 'function'")
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-add-deposit-btn').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-remark').value='draft-B-keep'; document.getElementById('cash-remark').dispatchEvent(new Event('input', { bubbles: true }))")
        await evaluate("window.__r5b.releasePatch(); window.__r5b.releasePatch = null")
        await wait("document.querySelector('tr[data-record-id=\"cf_r5_a\"] .cf-fb-state')?.textContent === '修改未保存'")
        # Approved #02: outside draft B's footer, two-line previous item identity + short reason + '查看最新版'
        ext_edit = await evaluate("""(() => {
            const host = document.getElementById('cash-drawer-external-reject');
            return {
                hidden: host.hidden,
                text: host.textContent,
                btnText: host.querySelector('.cf-external-reject-action')?.textContent || '',
                drawerOpen: document.getElementById('cash-drawer').open,
                remark: document.getElementById('cash-remark').value,
                drawerNoticeHidden: document.getElementById('cash-drawer-notice').hidden,
            };
        })()""")
        assert ext_edit['hidden'] is False and '上一笔修改' in ext_edit['text'] and '版本冲突，未保存' in ext_edit['text'], ext_edit
        assert ext_edit['btnText'] == '查看最新版' and ext_edit['drawerOpen'] is True and ext_edit['remark'] == 'draft-B-keep' and ext_edit['drawerNoticeHidden'] is True, ext_edit
        # Clicking '查看最新版' refreshes read-only without disturbing draft B and offers '知道了'
        await evaluate("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action').click()")
        await wait("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action')?.textContent === '知道了'")
        assert await evaluate("document.getElementById('cash-remark').value === 'draft-B-keep' && document.getElementById('cash-drawer').open && window.__r5b.patchCount === 1") is True
        # Rejection receipt MUST NOT inflate Card 4 pending count (still 0 笔)
        assert await evaluate("document.querySelectorAll('#cash-summary .cash-stat')[3].querySelector('.cash-stat-value').textContent.replace(/\\u00a0/g, ' ')") == '0 笔'
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        assert await evaluate("document.getElementById('cf-detail-cf_r5_a').textContent.includes('已被其他操作更新')") is True
        # Read-only refresh clears rejection receipt & restores row buttons with zero extra PATCH
        await evaluate("document.getElementById('cf-check-cf_r5_a').click()")
        await wait("document.getElementById('cf-check-cf_r5_a') === null && document.querySelector('tr[data-record-id=\"cf_r5_a\"] button[data-action=\"edit\"]') !== null")
        assert await evaluate("window.__r5b.patchCount === 1") is True

        # --- #02 (b): Create delayed 409 DUPLICATE across account switch -> zero leak on B, visible on return to A ---
        await evaluate("document.getElementById('cash-add-deposit-btn').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("window.__r5b.postMode='dup_409'; window.__r5b.delayPost=true; document.getElementById('cash-date').value='2026-12-18'; document.getElementById('cash-broker').value='IBKR'; document.getElementById('cash-amount').value='1000'; document.getElementById('cash-save').click()")
        await wait("typeof window.__r5b.releasePost === 'function'")
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.getElementById('cash-receipt-feed').hidden")
        await evaluate("window.__r5b.releasePost(); window.__r5b.releasePost = null")
        await asyncio.sleep(0.15)
        assert await evaluate("document.getElementById('cash-receipt-feed').hidden && document.getElementById('business-notice').hidden") is True
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("!document.getElementById('cash-receipt-feed').hidden && document.querySelector('#cash-receipt-feed .cf-fb-state')?.textContent === '新增未保存'")
        assert await evaluate("document.querySelector('#cash-receipt-feed .cf-fb-detail').textContent.includes('已存在或待核实')") is True
        # Opening draft B on acct_primary shows external duplicate strip outside draft B footer ('流水重复，未新增' + '查看原流水')
        await evaluate("document.getElementById('cash-add-deposit-btn').click()")
        await wait("document.getElementById('cash-drawer').open && !document.getElementById('cash-drawer-external-reject').hidden")
        ext_dup = await evaluate("({ text: document.getElementById('cash-drawer-external-reject').textContent, btn: document.querySelector('#cash-drawer-external-reject .cf-external-reject-action')?.textContent || '' })")
        assert '上一笔新增' in ext_dup['text'] and '流水重复，未新增' in ext_dup['text'] and ext_dup['btn'] == '查看原流水', ext_dup
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        # Dismissing rejection clears feed with zero extra POST
        await evaluate("document.querySelector('#cash-receipt-feed .cf-fb-dismiss').click()")
        await wait("document.getElementById('cash-receipt-feed').hidden")
        assert await evaluate("window.__r5b.postCount === 1") is True

        # --- #03 (a): Create 202 pending_scan + refresh fail shows BOTH states & STRICTLY ONE visible stale notice ---
        await evaluate("document.getElementById('cash-add-deposit-btn').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("window.__r5b.postMode='202_scan'; document.getElementById('cash-date').value='2026-12-19'; document.getElementById('cash-broker').value='IBKR'; document.getElementById('cash-amount').value='2000'; document.getElementById('cash-remark').value='new-202'; document.getElementById('cash-save').click()")
        await wait("!document.getElementById('cash-drawer').open && !document.getElementById('cash-stale-bar').hidden && document.querySelector('#cash-receipt-feed .cf-fb-state')?.textContent === '已保存 · 等待扫描'")
        stale_snap = await evaluate("""(() => {
            const stats = [...document.querySelectorAll('#cash-summary .cash-stat')];
            const bar = document.getElementById('cash-stale-bar');
            const visibleTxt = [
                document.getElementById('cash-receipt-feed').innerText,
                bar.innerText,
                document.getElementById('cash-summary').innerText,
                document.getElementById('cash-table').innerText,
            ].join('\\n');
            const staleHits = (visibleTxt.match(/汇总和列表未更新|列表未刷新|刷新失败/g) || []).length;
            return {
                barHidden: bar.hidden,
                barText: bar.textContent,
                summaryStale: document.getElementById('cash-summary').classList.contains('is-stale'),
                feedText: document.getElementById('cash-receipt-feed').textContent,
                val3: stats[3].querySelector('.cash-stat-value').textContent,
                sub3: stats[3].querySelector('.cash-stat-sub').textContent,
                detail: document.getElementById('cf-detail-cf_r5_202').textContent,
                staleHits,
            };
        })()""")
        assert stale_snap['barHidden'] is False and '汇总和列表未更新' in stale_snap['barText'] and '刷新' in stale_snap['barText'], stale_snap
        assert stale_snap['summaryStale'] is True and '已保存' in stale_snap['feedText'] and stale_snap['val3'] == '—', stale_snap
        assert '汇总和列表未更新' not in stale_snap['sub3'] and '净值写入' in stale_snap['sub3'], stale_snap
        assert stale_snap['staleHits'] == 1, stale_snap
        assert '待扫描' in stale_snap['detail'] and '刷新失败' in stale_snap['detail'], stale_snap

        # First re-check GET fails again (503) -> stays '等待扫描' & single stale bar visible!
        await evaluate("document.getElementById('cf-check-cf_r5_202').click()")
        await wait("!document.getElementById('cf-check-cf_r5_202').disabled && document.getElementById('cf-detail-cf_r5_202').textContent.includes('再次刷新列表仍失败')")
        assert await evaluate("!document.getElementById('cash-stale-bar').hidden && document.querySelector('#cash-receipt-feed .cf-fb-state')?.textContent === '已保存 · 等待扫描' && document.querySelectorAll('#cash-summary .cash-stat')[3].querySelector('.cash-stat-value').textContent === '—'") is True

        # Clicking top '#cash-stale-refresh-btn' ('刷新') refreshes summary to 3,000.00 & hides stale bar, YET keeps '已保存 · 等待扫描' receipt intact!
        await evaluate("window.__r5b.createdVisible = true; document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.querySelector('tr[data-record-id=\"cf_r5_202\"] .cf-fb-state')?.textContent === '已保存 · 等待扫描'")
        fresh_pending = await evaluate("""(() => {
            const stats = [...document.querySelectorAll('#cash-summary .cash-stat')];
            return {
                net: stats[0].querySelector('.cash-stat-value').textContent,
                summaryStale: document.getElementById('cash-summary').classList.contains('is-stale'),
                val3: stats[3].querySelector('.cash-stat-value').textContent.replace(/\\u00a0/g, ' '),
            };
        })()""")
        assert '3,000.00' in fresh_pending['net'] and fresh_pending['summaryStale'] is False and fresh_pending['val3'] == '1 笔', fresh_pending

        # Third re-check GET returns matching scanned effect -> resolves cleanly with zero extra POST!
        await evaluate("window.__r5b.createdScanned = true; document.getElementById('cf-check-cf_r5_202').click()")
        await wait("document.getElementById('cf-check-cf_r5_202') === null")
        assert await evaluate("window.__r5b.postCount === 2") is True

        # --- #03 (b): Delete 202 pending_scan + refresh fail shows BOTH '已删除'+'待扫描' AND stale bar ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r5_a\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-stale-bar').hidden")
        del_stale = await evaluate("""({
            barText: document.getElementById('cash-stale-bar').textContent,
            state: document.querySelector('tr[data-record-id="cf_r5_a"] .cf-fb-state')?.textContent || '',
            detail: document.getElementById('cf-detail-cf_r5_a')?.textContent || '',
        })""")
        assert '汇总和列表未更新' in del_stale['barText'] and del_stale['state'] == '已删除 · 等待扫描' and '流水已删除' in del_stale['detail'], del_stale
        # Visible stale wording still appears STRICTLY ONCE across receipt + stale bar + summary + table
        del_hits = await evaluate("""(() => {
            const txt = [
                document.getElementById('cash-receipt-feed').innerText,
                document.getElementById('cash-stale-bar').innerText,
                document.getElementById('cash-summary').innerText,
                document.getElementById('cash-table').innerText,
            ].join('\\n');
            return (txt.match(/汇总和列表未更新|列表未刷新|刷新失败/g) || []).length;
        })()""")
        assert del_hits == 1, del_hits
        # Clicking '刷新' removes cf_r5_a from table, clears stale bar, updates net to 2,000.00, while keeping delete pending_scan receipt in feed!
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && !document.getElementById('cash-receipt-feed').hidden")
        assert await evaluate("document.getElementById('cash-receipt-feed').textContent.includes('已删除') && document.getElementById('cash-receipt-feed').textContent.includes('等待扫描') && window.__r5b.deleteCount === 1") is True
        await evaluate("window.fetch = window.__origFetchR5B")

    run_chrome_flow(tmp_path / 'chrome-v18-r5-f02-03', flow, expected_network_statuses=(401, 409, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r5_dialog_reject_esc_focus_return_and_cross_account_guard_chrome(tmp_path):
    """Round-5 Finding #04: After submit rejection redraws the table, real keyboard Escape returns
    focus to the SAME record's rebuilt original action button (or safe fallback if removed),
    without stealing focus across account switches."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR5C = window.fetch;
            window.__r5c = { confirmMode: 'stale', finalized: false };
            const mkRow = (id, canConf) => ({
                record_id: id, account: 'acct_primary', flow_date: '2026-12-18', broker: 'IBKR',
                flow_type: 'DEPOSIT', amount: '1000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '1000.00', remark: 'esc-' + id, is_pending_reconcile: false,
                updated_at_utc: '2026-12-18T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: canConf, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false, metric_null_reasons: {},
                latest_effect: canConf ? {
                    account: 'acct_primary', record_id: id, effect_id: 'eff_' + id, version: 1,
                    state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                    flow_date: '2026-12-18', broker: 'IBKR', currency: 'CNY', flow_type: 'DEPOSIT',
                    display_amount: '1000.00', deleted: false, requires_external_action: true,
                    requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [],
                    operation_legs: [], can_confirm_effect: true, remark: 'esc-' + id,
                } : null,
            });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    const r1 = mkRow('cf_esc_1', !window.__r5c.finalized);
                    const r2 = mkRow('cf_esc_2', true);
                    const pendings = [r1, r2].filter(r => r.latest_effect).map(r => r.latest_effect);
                    return new Response(JSON.stringify({
                        account: 'acct_primary', items: [r1, r2], pending_effects: pendings,
                        summary: { total_deposit_cny: '2000.00', total_withdraw_cny: '0.00', net_cny: '2000.00', pending_reconcile_count: 0 },
                        available_years: [2026], known_brokers: ['IBKR'], effects_available: true,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: pendings.length, total_blocker_count: pendings.length, nav_paused: true, effects_available: true },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/preview') && m === 'POST') {
                    return new Response(JSON.stringify({
                        success: true, mode: 'apply', preview_hash: 'h_esc',
                        target_rows: [{ target: { broker: 'IBKR', currency: 'CNY' }, before: { quantity: '5000.00' }, target_quantity: '6000.00', delta: '1000.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/confirm') && m === 'POST') {
                    if (window.__r5c.confirmMode === 'finalized') {
                        window.__r5c.finalized = true;
                        return new Response(JSON.stringify({ success: false, error_code: 'EFFECT_ALREADY_FINALIZED', message: '该条现金影响此前已完成确认' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({ success: false, error_code: 'EFFECT_PREVIEW_STALE', message: '预览依据已变化' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/delete-preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, will_create_effect: false, requires_reversal_choice: false, mode: 'none', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_esc_1') && m === 'DELETE') {
                    return new Response(JSON.stringify({ success: false, error_code: 'VERSION_CONFLICT', message: '版本冲突' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_esc_1') && m === 'PATCH') {
                    return new Response(JSON.stringify({ success: false, error_code: 'INVALID_REQUEST', message: '金额不符合要求' }), { status: 422, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR5C(url, opts);
            };
        })()""")

        async def press_key(key, code, vk, text=None):
            await send('Input.dispatchKeyEvent', {'type': 'rawKeyDown', 'key': key, 'code': code, 'windowsVirtualKeyCode': vk, 'nativeVirtualKeyCode': vk})
            if text is not None:
                await send('Input.dispatchKeyEvent', {'type': 'char', 'text': text, 'unmodifiedText': text, 'key': key, 'code': code, 'windowsVirtualKeyCode': vk, 'nativeVirtualKeyCode': vk})
            await send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': key, 'code': code, 'windowsVirtualKeyCode': vk, 'nativeVirtualKeyCode': vk})

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_esc_1\"] .row-act.is-primary') !== null")

        # (a) Confirm submit -> 409 EFFECT_PREVIEW_STALE keeps muted '原预览' + redraws table -> real Esc returns visible keyboard focus to cf_esc_1 confirm button!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_esc_1\"] .row-act.is-primary').focus()")
        await press_key('Enter', 'Enter', 13, '\r')
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta'; document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("!document.getElementById('effect-retry').hidden && !document.getElementById('effect-notice').hidden")
        stale_prev = await evaluate("""({
            isStale: document.getElementById('effect-preview-detail').classList.contains('is-stale'),
            previewText: document.getElementById('effect-preview-detail').textContent,
            confirmDisabled: document.getElementById('effect-confirm').disabled,
            retryText: document.getElementById('effect-retry').textContent,
        })""")
        assert stale_prev['isStale'] is True and '原预览' in stale_prev['previewText'] and stale_prev['confirmDisabled'] is True and stale_prev['retryText'] == '重新预览', stale_prev
        await press_key('Escape', 'Escape', 27)
        await wait("!document.getElementById('effect-confirm-dialog').open")
        esc_a = await evaluate("""({
            sameRow: document.activeElement?.closest('tr[data-record-id="cf_esc_1"]') !== null,
            isPrimary: Boolean(document.activeElement?.classList.contains('is-primary')),
            focusVisible: Boolean(document.activeElement?.matches(':focus-visible')),
            modality: document.documentElement.dataset.inputModality || '',
        })""")
        assert esc_a['sameRow'] is True and esc_a['isPrimary'] is True and esc_a['focusVisible'] is True and esc_a['modality'] == 'keyboard', esc_a

        # (b) Delete submit -> 409 VERSION_CONFLICT redraws table -> real Esc returns to cf_esc_1 delete button!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_esc_1\"] button[data-action=\"delete\"]').focus()")
        await press_key('Enter', 'Enter', 13, '\r')
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-retry').hidden")
        await press_key('Escape', 'Escape', 27)
        await wait("!document.getElementById('delete-confirm-dialog').open")
        assert await evaluate("document.activeElement?.closest('tr[data-record-id=\"cf_esc_1\"]') !== null && document.activeElement.dataset.action === 'delete' && document.activeElement.matches(':focus-visible')") is True

        # (c) Edit submit -> 422 INVALID_REQUEST redraws table -> Cancel button via keyboard returns to cf_esc_1 edit button!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_esc_1\"] button[data-action=\"edit\"]').focus()")
        await press_key('Enter', 'Enter', 13, '\r')
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-save').click()")
        await wait("!document.getElementById('cash-drawer-notice').hidden")
        await evaluate("document.querySelector('#cash-drawer .drawer-foot [data-close=cash-drawer]').focus()")
        await press_key('Enter', 'Enter', 13, '\r')
        await wait("!document.getElementById('cash-drawer').open")
        assert await evaluate("document.activeElement?.closest('tr[data-record-id=\"cf_esc_1\"]') !== null && document.activeElement.dataset.action === 'edit' && document.activeElement.matches(':focus-visible')") is True

        # (d) Confirm submit -> 409 EFFECT_ALREADY_FINALIZED removes confirm button -> Esc lands on cf_esc_1's enabled edit button (NOT body!)
        await evaluate("window.__r5c.confirmMode='finalized'; document.querySelector('tr[data-record-id=\"cf_esc_1\"] .row-act.is-primary').focus()")
        await press_key('Enter', 'Enter', 13, '\r')
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta'; document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("document.getElementById('effect-fieldset').disabled && document.querySelector('tr[data-record-id=\"cf_esc_1\"] .row-act.is-primary') === null")
        await press_key('Escape', 'Escape', 27)
        await wait("!document.getElementById('effect-confirm-dialog').open")
        assert await evaluate("document.activeElement !== document.body && document.activeElement?.closest('tr[data-record-id=\"cf_esc_1\"]') !== null && !document.activeElement.disabled && document.activeElement.matches(':focus-visible')") is True

        # (e) Cross-account switch does NOT let old dialog focus-return steal focus on new account!
        await evaluate("document.querySelector('tr[data-record-id=\"cf_esc_2\"] .row-act.is-primary').focus()")
        await press_key('Enter', 'Enter', 13, '\r')
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("!document.getElementById('effect-confirm-dialog').open")
        assert await evaluate("document.activeElement?.closest('tr[data-record-id=\"cf_esc_2\"]') === null") is True

        await evaluate("window.fetch = window.__origFetchR5C")

    run_chrome_flow(tmp_path / 'chrome-v18-r5-f04', flow, expected_network_statuses=(401, 409, 422))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r6b_dup_identity_uncertain_create_stale_switch_and_single_notice_chrome(tmp_path):
    """Round-6b regressions:
    1. Duplicate lookup uses canonical 6-field dedup identity (account, broker, flow_date,
       flow_type, lossless amount, currency; remark ignored), handles ambiguous/not-found/off-filter
       honestly, surfaces view failures visibly with retry, and keeps create_uncertain locked
       (never treated as rejected or dismissed with '知道了').
    2. Switching accounts during '#cash-stale-refresh-btn' or external-reject view resets button
       state cleanly, guards stale responses, and fresh loadCash clears stale bar without dropping
       unresolved pending_scan or nav_blockers.
    3. Delete dialog renders prominent amount (.cf-del-amount) + concise irreversible copy."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR6B = window.fetch;
            window.__r6b = {
                dupListMode: 'wrong_amount_and_dir_first',
                postMode: 'dup_409',
                delayPost: false,
                releasePost: null,
                delayPatch: false,
                releasePatch: null,
                failGetCount: 0,
                delayNextGet: false,
                releaseGet: null,
                postCount: 0,
            };
            const mk = (id, flow_type, amount, remark, extra = {}) => ({
                record_id: id, account: 'acct_primary', flow_date: '2026-12-18', broker: 'IBKR',
                flow_type, amount, currency: 'CNY', exchange_rate: '1.0000', cny_amount: amount,
                remark, is_pending_reconcile: false, updated_at_utc: '2026-12-18T08:00:00Z',
                can_modify: true, modify_blocked_reason: null, can_confirm_effect: false,
                delete_requires_reversal_choice: Boolean(extra.rev), fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
            });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    if (window.__r6b.delayNextGet) {
                        window.__r6b.delayNextGet = false;
                        await new Promise(res => { window.__r6b.releaseGet = res; });
                    }
                    if (window.__r6b.failGetCount > 0) {
                        window.__r6b.failGetCount -= 1;
                        return new Response(JSON.stringify({ success: false, message: '列表暂不可用' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const u = new URL(s, location.origin);
                    const ft = u.searchParams.get('flow_type') || '';
                    let items;
                    if (window.__r6b.dupListMode === 'wrong_amount_and_dir_first') {
                        items = [
                            mk('cf_wrong_amt', 'DEPOSIT', '9999.00', 'WRONG-AMT'),
                            mk('cf_wrong_dir', 'WITHDRAW', '-1000.00', 'WRONG-DIR'),
                            mk('cf_true_orig', 'DEPOSIT', '1000.00', 'TRUE-ORIG-DIFF-REMARK', { rev: true }),
                        ];
                    } else if (window.__r6b.dupListMode === 'ambiguous') {
                        items = [
                            mk('cf_amb_1', 'DEPOSIT', '1000.00', 'AMB-1'),
                            mk('cf_amb_2', 'DEPOSIT', '1000.00', 'AMB-2'),
                        ];
                    } else {
                        items = [mk('cf_only_other', 'DEPOSIT', '9999.00', 'OTHER-ONLY')];
                    }
                    if (ft) items = items.filter(r => r.flow_type === ft);
                    const net = items.reduce((a, r) => a + Number(r.cny_amount || 0), 0).toFixed(2);
                    return new Response(JSON.stringify({
                        account: 'acct_primary', items, pending_effects: [],
                        summary: { total_deposit_cny: net, total_withdraw_cny: '0.00', net_cny: net, pending_reconcile_count: 0 },
                        available_years: [2026], known_brokers: ['IBKR'], effects_available: true,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: 1, total_blocker_count: 1, nav_paused: true, effects_available: true },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/accounts/acct_primary/cash-flows') && m === 'POST') {
                    window.__r6b.postCount += 1;
                    if (window.__r6b.delayPost) {
                        window.__r6b.delayPost = false;
                        await new Promise(res => { window.__r6b.releasePost = res; });
                    }
                    if (window.__r6b.postMode === 'dup_409') {
                        return new Response(JSON.stringify({ success: false, error_code: 'CASH_FLOW_DUPLICATE', message: '同日期、同券商、同币种、同金额的现金流已存在或待核实' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r6b.postMode === 'timeout_503') {
                        return new Response(JSON.stringify({ success: false, message: '上游超时' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    window.__r6b.failGetCount = 1;
                    return new Response(JSON.stringify({ success: true, record_id: 'cf_r6b_202', discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_true_orig') && m === 'PATCH') {
                    if (window.__r6b.delayPatch) {
                        window.__r6b.delayPatch = false;
                        await new Promise(res => { window.__r6b.releasePatch = res; });
                    }
                    return new Response(JSON.stringify({ success: false, error_code: 'VERSION_CONFLICT', message: '版本冲突' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_true_orig/delete-preview') && m === 'POST') {
                    return new Response(JSON.stringify({ success: true, will_create_effect: true, requires_reversal_choice: true, mode: 'apply', target_rows: [] }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR6B(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_true_orig\"]') !== null")

        # --- #3b: Delete dialog renders prominent .cf-del-amount + concise copy ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_true_orig\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-reversal-wrap').hidden")
        del_ui = await evaluate("""(() => {
            const amtEl = document.querySelector('#cash-delete-summary .cf-del-amount');
            const metaEl = document.querySelector('#cash-delete-summary .cf-del-meta');
            return {
                amtText: amtEl?.textContent?.replace(/\\u00a0/g, ' ') || '',
                amtSize: amtEl ? parseFloat(getComputedStyle(amtEl).fontSize) : 0,
                metaText: metaEl?.textContent || '',
                note: document.getElementById('cash-delete-note').textContent,
            };
        })()""")
        assert del_ui['amtText'] == '+1,000.00 CNY' and del_ui['amtSize'] >= 20, del_ui
        assert '2026-12-18' in del_ui['metaText'] and 'IBKR' in del_ui['metaText'] and '删除不可撤销' in del_ui['note'] and '不自动重算历史净值' in del_ui['note'] and '核对前暂停正式净值写入' in del_ui['note'], del_ui
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")

        # --- #1a: Duplicate create 1000 DEPOSIT matches TRUE-ORIG-DIFF-REMARK (NOT 9999 WRONG-AMT or -1000 WRONG-DIR) ---
        async def trigger_late_create(mode, remark='my-new-remark'):
            await evaluate("document.getElementById('cash-add-deposit-btn').click()")
            await wait("document.getElementById('cash-drawer').open")
            await evaluate(f"window.__r6b.postMode='{mode}'; window.__r6b.delayPost=true; document.getElementById('cash-date').value='2026-12-18'; document.getElementById('cash-broker').value='IBKR'; document.getElementById('cash-amount').value='1000'; document.getElementById('cash-remark').value='{remark}'; document.getElementById('cash-save').click()")
            await wait("typeof window.__r6b.releasePost === 'function'")
            await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
            await wait("!document.getElementById('cash-drawer').open")
            await evaluate("document.getElementById('cash-add-deposit-btn').click()")
            await wait("document.getElementById('cash-drawer').open")
            await evaluate("window.__r6b.releasePost(); window.__r6b.releasePost = null")
            await wait("!document.getElementById('cash-drawer-external-reject').hidden")

        await trigger_late_create('dup_409', 'different-remark')
        # First test view failure (503) -> error IS visible + keeps retry button!
        await evaluate("window.__r6b.failGetCount=1; document.querySelector('#cash-drawer-external-reject .cf-external-reject-action').click()")
        await wait("document.getElementById('cash-drawer-external-reject').innerText.includes('读取失败')")
        err_snap = await evaluate("({ txt: document.getElementById('cash-drawer-external-reject').innerText, btn: document.querySelector('#cash-drawer-external-reject .cf-external-reject-action')?.textContent || '' })")
        assert '读取失败' in err_snap['txt'] and err_snap['btn'] == '重试查看', err_snap

        # Retry succeeds -> matches ONLY 1,000.00 TRUE-ORIG-DIFF-REMARK (never WRONG-AMT / WRONG-DIR)
        await evaluate("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action').click()")
        await wait("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action')?.textContent === '知道了'")
        dup_ok = await evaluate("document.getElementById('cash-drawer-external-reject').innerText")
        assert 'WRONG-AMT' not in dup_ok and 'WRONG-DIR' not in dup_ok and 'TRUE-ORIG-DIFF-REMARK' in dup_ok, dup_ok
        await evaluate("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action').click()")
        await wait("document.getElementById('cash-drawer-external-reject').hidden")
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")

        # --- #1b: Ambiguous (2 matches) & Not found (0 matches) never misidentify ---
        for list_mode, expect_sub in (('ambiguous', '多笔同要素'), ('not_found', '未找到完全一致')):
            await evaluate(f"window.__r6b.dupListMode='{list_mode}'")
            await trigger_late_create('dup_409', 'probe-' + list_mode)
            await evaluate("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action').click()")
            await wait("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action')?.textContent === '知道了'")
            txt = await evaluate("document.getElementById('cash-drawer-external-reject').innerText")
            assert expect_sub in txt and 'AMB-1' not in txt and 'OTHER-ONLY' not in txt, (list_mode, txt)
            await evaluate("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action').click()")
            await wait("document.getElementById('cash-drawer-external-reject').hidden")
            await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
            await wait("!document.getElementById('cash-drawer').open")

        # --- #1c: Off-filter edit conflict checks unfiltered list -> shows '（当前筛选外）' instead of '已删除' ---
        await evaluate("window.__r6b.dupListMode='wrong_amount_and_dir_first'; document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_true_orig\"]') !== null")
        await evaluate("document.querySelector('tr[data-record-id=\"cf_true_orig\"] button[data-action=\"edit\"]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("window.__r6b.delayPatch=true; document.getElementById('cash-remark').value='edit-off'; document.getElementById('cash-save').click()")
        await wait("typeof window.__r6b.releasePatch === 'function'")
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        # Switch filter to WITHDRAW so DEPOSIT row cf_true_orig is off-filter!
        await evaluate("document.getElementById('cash-type').value='WITHDRAW'; document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_true_orig\"]') === null")
        await evaluate("document.getElementById('cash-add-deposit-btn').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("window.__r6b.releasePatch(); window.__r6b.releasePatch = null")
        await wait("!document.getElementById('cash-drawer-external-reject').hidden")
        await evaluate("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action').click()")
        await wait("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action')?.textContent === '知道了'")
        off_txt = await evaluate("document.getElementById('cash-drawer-external-reject').innerText")
        assert '当前筛选外' in off_txt and '已删除' not in off_txt and 'TRUE-ORIG-DIFF-REMARK' in off_txt, off_txt
        await evaluate("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action').click()")
        await wait("document.getElementById('cash-drawer-external-reject').hidden")
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-type').value=''; document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_true_orig\"]') !== null")

        # --- #1e: Ambiguous create timeout (503 -> create_uncertain) is NEVER dismissed with '知道了' ---
        await trigger_late_create('timeout_503', 'uncertain-create')
        unc_init = await evaluate("({ txt: document.getElementById('cash-drawer-external-reject').innerText, btn: document.querySelector('#cash-drawer-external-reject .cf-external-reject-action')?.textContent || '' })")
        assert '上一笔新增待核实' in unc_init['txt'] and unc_init['btn'] == '刷新核对', unc_init
        await evaluate("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action').click()")
        await wait("document.querySelector('#cash-drawer-external-reject .cf-external-reject-action')?.textContent === '重新核对'")
        unc_after = await evaluate("({ txt: document.getElementById('cash-drawer-external-reject').innerText, btn: document.querySelector('#cash-drawer-external-reject .cf-external-reject-action')?.textContent || '' })")
        assert '可能已入账' in unc_after['txt'] and 'TRUE-ORIG-DIFF-REMARK' in unc_after['txt'] and unc_after['btn'] == '重新核对', unc_after
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        # Receipt in feed also keeps create_uncertain alive (zero dismiss button!)
        assert await evaluate("!document.getElementById('cash-receipt-feed').hidden && document.querySelector('#cash-receipt-feed .cf-fb-dismiss') === null") is True

        # --- #2a: Account switch mid '#cash-stale-refresh-btn' unlocks button & fresh reload clears stale bar while keeping pending_scan + nav_blockers ---
        await evaluate("document.getElementById('cash-add-deposit-btn').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("window.__r6b.postMode='202_scan'; document.getElementById('cash-date').value='2026-12-19'; document.getElementById('cash-broker').value='IBKR'; document.getElementById('cash-amount').value='2000'; document.getElementById('cash-remark').value='r6b-202'; document.getElementById('cash-save').click()")
        await wait("!document.getElementById('cash-drawer').open && !document.getElementById('cash-stale-bar').hidden")
        # Click stale refresh while delayed, switch away, release stale GET, switch back with 503 first -> button enabled & retryable!
        await evaluate("window.__r6b.delayNextGet=true; document.getElementById('cash-stale-refresh-btn').click()")
        await wait("typeof window.__r6b.releaseGet === 'function' && document.getElementById('cash-stale-refresh-btn').disabled")
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_secondary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.getElementById('cash-stale-bar').hidden")
        await evaluate("window.__r6b.releaseGet(); window.__r6b.releaseGet = null")
        await asyncio.sleep(0.15)
        # Switch back to acct_primary with 200 OK -> stale bar clears, button unlocked, pending_scan + nav_blockers preserved!
        await evaluate("(() => { const el=document.getElementById('investment-account'); el.value='acct_primary'; el.dispatchEvent(new Event('change')); })()")
        await wait("document.querySelector('tr[data-record-id=\"cf_true_orig\"]') !== null")
        after_sw = await evaluate("""({
            staleHidden: document.getElementById('cash-stale-bar').hidden,
            btnDisabled: document.getElementById('cash-stale-refresh-btn').disabled,
            btnText: document.getElementById('cash-stale-refresh-btn').textContent,
            feedText: document.getElementById('cash-receipt-feed').textContent,
            blockerHidden: document.getElementById('cash-nav-blocker').hidden,
        })""")
        assert after_sw['staleHidden'] is True and after_sw['btnDisabled'] is False and after_sw['btnText'] == '刷新', after_sw
        assert '等待扫描' in after_sw['feedText'] and after_sw['blockerHidden'] is False, after_sw
        await evaluate("window.fetch = window.__origFetchR6B")

    run_chrome_flow(tmp_path / 'chrome-v18-r6b', flow, expected_network_statuses=(401, 409, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r7_top_refresh_isolation_and_delete_reconcile_handoff_chrome(tmp_path):
    """Sixth-review Findings #01 & #02:
    - #01: Earlier top refresh (cash-flows GET ok, overview pending) MUST NOT erase later write B's
      receipt or stale flag (covering B normal 200+refresh fail, B 202+refresh fail, and B in-flight
      refresh), nor falsely toast '列表已刷新'; multi-stale recovery still clears multiple old items.
    - #02: Top refresh handles delete_reconcile_refresh via the same evidence rules as per-row recheck:
      hands off matched deleted pending_effect, or transitions to delete_uncertain on missing /
      effects_available=false, with zero extra DELETE."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR7A = window.fetch;
            window.__r7a = {
                failCashGetCount: 0,
                delayNextOverview: false,
                releaseOverview: null,
                delayNextCashGet: false,
                releaseCashGet: null,
                postMode: 'a_202',
                delMode: 'matched',
                deletedIds: new Set(),
                delCalls: 0,
                baseRows: [
                    {
                        record_id: 'cf_del_1', account: 'acct_primary', flow_date: '2026-12-16', broker: 'IBKR',
                        flow_type: 'DEPOSIT', amount: '3000.00', currency: 'CNY', exchange_rate: '1.0000',
                        cny_amount: '3000.00', remark: 'del-matched', is_pending_reconcile: false,
                        updated_at_utc: '2026-12-16T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                        can_confirm_effect: false, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                        fx_quote_date: '2026-12-16', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
                    },
                    {
                        record_id: 'cf_del_2', account: 'acct_primary', flow_date: '2026-12-15', broker: 'IBKR',
                        flow_type: 'DEPOSIT', amount: '2000.00', currency: 'CNY', exchange_rate: '1.0000',
                        cny_amount: '2000.00', remark: 'del-missing', is_pending_reconcile: false,
                        updated_at_utc: '2026-12-15T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                        can_confirm_effect: false, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                        fx_quote_date: '2026-12-15', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
                    },
                    {
                        record_id: 'cf_del_3', account: 'acct_primary', flow_date: '2026-12-14', broker: 'IBKR',
                        flow_type: 'DEPOSIT', amount: '1500.00', currency: 'CNY', exchange_rate: '1.0000',
                        cny_amount: '1500.00', remark: 'del-unavail', is_pending_reconcile: false,
                        updated_at_utc: '2026-12-14T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                        can_confirm_effect: false, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                        fx_quote_date: '2026-12-14', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
                    },
                ],
            };
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/accounts/acct_primary/overview') && m === 'GET' && window.__r7a.delayNextOverview) {
                    window.__r7a.delayNextOverview = false;
                    await new Promise(res => { window.__r7a.releaseOverview = res; });
                    return window.__origFetchR7A(url, opts);
                }
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    if (window.__r7a.delayNextCashGet) {
                        window.__r7a.delayNextCashGet = false;
                        await new Promise(res => { window.__r7a.releaseCashGet = res; });
                    }
                    if (window.__r7a.failCashGetCount > 0) {
                        window.__r7a.failCashGetCount -= 1;
                        return new Response(JSON.stringify({ success: false, message: '刷新失败' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const items = window.__r7a.baseRows.filter(r => !window.__r7a.deletedIds.has(r.record_id));
                    const pendings = [];
                    if (window.__r7a.deletedIds.has('cf_del_1') && window.__r7a.delMode === 'matched') {
                        pendings.push({
                            account: 'acct_primary', record_id: 'cf_del_1', effect_id: 'eff_del_1', version: 2,
                            state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending',
                            flow_date: '2026-12-16', broker: 'IBKR', currency: 'CNY', flow_type: 'DEPOSIT',
                            display_amount: '3000.00', deleted: true, requires_external_action: true,
                            requires_futu_posting: false, requires_futu_voucher: false, futu_anomaly_reasons: [],
                            operation_legs: [], can_confirm_effect: true, remark: 'del-matched',
                        });
                    }
                    const effAvail = window.__r7a.delMode !== 'unavailable';
                    const net = items.reduce((a, r) => a + Number(r.cny_amount || 0), 0).toFixed(2);
                    return new Response(JSON.stringify({
                        account: 'acct_primary', items, pending_effects: effAvail ? pendings : [],
                        summary: { total_deposit_cny: net, total_withdraw_cny: '0.00', net_cny: net, pending_reconcile_count: 0 },
                        available_years: [2026], known_brokers: ['IBKR'], effects_available: effAvail,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: pendings.length, total_blocker_count: pendings.length, nav_paused: pendings.length > 0, effects_available: effAvail },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/accounts/acct_primary/cash-flows') && m === 'POST') {
                    const mode = window.__r7a.postMode;
                    if (mode === 'b_inflight') {
                        window.__r7a.delayNextCashGet = true;
                        return new Response(JSON.stringify({ success: true, record_id: 'cf_b_inflight' }), { status: 201, headers: { 'Content-Type': 'application/json' } });
                    }
                    window.__r7a.failCashGetCount = 1;
                    if (mode === 'a_202') return new Response(JSON.stringify({ success: true, record_id: 'cf_a_202', discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    if (mode === 'b_200') return new Response(JSON.stringify({ success: true, record_id: 'cf_b_200' }), { status: 201, headers: { 'Content-Type': 'application/json' } });
                    if (mode === 'b_202') return new Response(JSON.stringify({ success: true, record_id: 'cf_b_202', discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    return new Response(JSON.stringify({ success: true, record_id: 'cf_multi_' + mode }), { status: 201, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/delete-preview') && m === 'POST') {
                    const rid = s.split('/cash-flows/')[1].split('/')[0];
                    const row = window.__r7a.baseRows.find(r => r.record_id === rid);
                    return new Response(JSON.stringify({
                        success: true, record_id: rid, will_create_effect: true,
                        requires_reversal_choice: false, mode: 'record_only', target_rows: [],
                        updated_at_utc: row ? row.updated_at_utc : '2026-12-16T08:00:00Z',
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_del_') && m === 'DELETE') {
                    const rid = s.split('/cash-flows/')[1];
                    window.__r7a.delCalls += 1;
                    window.__r7a.deletedIds.add(rid);
                    window.__r7a.failCashGetCount = 1;
                    return new Response(JSON.stringify({
                        success: true, deleted: true, reversal_status: 'pending_reconcile',
                        latest_effect: { effect_id: 'eff_' + rid, version: 2, state: 'pending', deleted: true },
                    }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR7A(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_del_1\"]') !== null")

        # --- #01 (a): A 202 stale -> top refresh (cash-flows ok, overview pending) -> B 200+refresh fail -> release overview -> B survives! ---
        async def submit_create(mode, date_str, amt_str):
            await evaluate("document.getElementById('cash-add-deposit-btn').click()")
            await wait("document.getElementById('cash-drawer').open")
            await evaluate(f"window.__r7a.postMode='{mode}'; document.getElementById('cash-date').value='{date_str}'; document.getElementById('cash-broker').value='IBKR'; document.getElementById('cash-amount').value='{amt_str}'; document.getElementById('cash-save').click()")
            await wait("!document.getElementById('cash-drawer').open")

        await submit_create('a_202', '2026-12-18', '100')
        await wait("!document.getElementById('cash-stale-bar').hidden")
        await evaluate("window.__r7a.delayNextOverview=true; document.getElementById('cash-stale-refresh-btn').click()")
        await wait("typeof window.__r7a.releaseOverview === 'function' && document.getElementById('cash-stale-bar').hidden")
        # Write B (200 OK + refresh fail) AND B2 (202 + refresh fail) while A's overview is still pending!
        await submit_create('b_200', '2026-12-19', '200')
        await wait("!document.getElementById('cash-stale-bar').hidden && document.getElementById('cf-check-cf_b_200') !== null")
        await submit_create('b_202', '2026-12-20', '300')
        await wait("document.getElementById('cf-check-cf_b_202') !== null")
        # Release A's old overview -> MUST NOT clear B_200, MUST NOT clear B_202's stale flag, MUST NOT falsely toast '列表已刷新'!
        await evaluate("window.__r7a.releaseOverview(); window.__r7a.releaseOverview = null")
        await asyncio.sleep(0.25)
        f1_snap = await evaluate("""({
            staleHidden: document.getElementById('cash-stale-bar').hidden,
            hasB200: document.getElementById('cf-check-cf_b_200') !== null,
            hasB202: document.getElementById('cf-check-cf_b_202') !== null,
            toast: document.getElementById('mino-toast-host').textContent,
        })""")
        assert f1_snap['staleHidden'] is False and f1_snap['hasB200'] is True and f1_snap['hasB202'] is True and '列表已刷新' not in f1_snap['toast'], f1_snap

        # --- #01 (b): Multi-stale recovery clears BOTH B_200 and B_202's stale flag in one top refresh, while B_inflight is NOT erased! ---
        await evaluate("window.__r7a.delayNextOverview=true; document.getElementById('cash-stale-refresh-btn').click()")
        await wait("typeof window.__r7a.releaseOverview === 'function'")
        await submit_create('b_inflight', '2026-12-21', '400')
        await wait("typeof window.__r7a.releaseCashGet === 'function' && document.getElementById('cf-check-cf_b_inflight') !== null")
        await evaluate("window.__r7a.releaseOverview(); window.__r7a.releaseOverview = null")
        await asyncio.sleep(0.2)
        # B_200 cleared, B_202 remains (waiting scan), B_inflight STILL intact while waiting for its own GET!
        assert await evaluate("document.getElementById('cf-check-cf_b_200') === null && document.getElementById('cf-check-cf_b_202') !== null && document.getElementById('cf-check-cf_b_inflight') !== null") is True
        await evaluate("window.__r7a.releaseCashGet(); window.__r7a.releaseCashGet = null")
        await wait("document.getElementById('cf-check-cf_b_inflight') === null")

        # --- #02 (a): delete_reconcile_refresh -> top refresh hands off matched deleted pending_effect ---
        await evaluate("window.__r7a.delMode='matched'; document.querySelector('tr[data-record-id=\"cf_del_1\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-stale-bar').hidden")
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.getElementById('cf-check-cf_del_1') === null && document.querySelector('#cash-pending button[data-effect-id=\"eff_del_1\"]') !== null")
        assert await evaluate("window.__r7a.delCalls === 1") is True

        # --- #02 (b): delete_reconcile_refresh -> top refresh with missing pending_effect keeps confirmed '已删除 · 冲销待核实' & hides stale bar ---
        await evaluate("window.__r7a.delMode='missing'; document.querySelector('tr[data-record-id=\"cf_del_2\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-stale-bar').hidden")
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.getElementById('cf-detail-cf_del_2')?.textContent.includes('未见对应删除核对项')")
        assert await evaluate("document.getElementById('cash-receipt-feed').textContent.includes('已删除 · 冲销待核实') && !document.getElementById('cash-receipt-feed').textContent.includes('删除结果待核实') && document.getElementById('cf-detail-cf_del_2')?.textContent.includes('流水已删除') && window.__r7a.delCalls === 2") is True

        # --- #02 (c): delete_reconcile_refresh -> top refresh with effects_available=false keeps confirmed '已删除 · 冲销待核实' & hides stale bar ---
        await evaluate("window.__r7a.delMode='unavailable'; document.querySelector('tr[data-record-id=\"cf_del_3\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-stale-bar').hidden")
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.getElementById('cf-detail-cf_del_3')?.textContent.includes('现金影响状态暂不可用')")
        assert await evaluate("document.getElementById('cash-receipt-feed').textContent.includes('已删除 · 冲销待核实') && document.getElementById('cf-detail-cf_del_3')?.textContent.includes('流水已删除') && window.__r7a.delCalls === 3") is True
        await evaluate("window.fetch = window.__origFetchR7A")

    run_chrome_flow(tmp_path / 'chrome-v18-r7-f01-02', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r7_versioned_delete_preview_holding_del_isolation_latest_dir_and_320_long_remark_chrome(tmp_path):
    """Sixth-review Findings #03, #04, #05, #06 + table-row 202 clarity:
    - #03: Viewing latest on edit conflict distinguishes changed direction (DEPOSIT->WITHDRAW),
      broker, and date without disturbing draft B, focus, or write count.
    - #04: Delete preview compares server updated_at_utc & record_id against current row; mismatch
      blocks submit and offers '刷新流水' (zero v1 DELETE); refreshing loads v2 & enables delete;
      normal v1==v1 reversal and no-reversal delete still work.
    - #05: Delayed holding DELETE response NEVER closes a newly opened cash delete dialog or clears
      its preview auth / write lock.
    - #06: At 320px narrow mobile, 600-char Chinese remark + 3 external reject receipts stay bounded
      and scrollable while keeping draft B's editable body and action links accessible."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR7B = window.fetch;
            window.__r7b = {
                delayHoldingDel: false,
                releaseHoldingDel: null,
                delayPatch: false,
                releasePatch: null,
                delayPost: false,
                releasePost: null,
                rowVersion: 'v1',
                previewVersion: 'v2',
                cashDelCalls: 0,
                patchCalls: 0,
                postCalls: 0,
                longRemark: '超长中文备注用于测试窄屏滚动与草稿保护。'.repeat(30),
            };
            const mkRow = () => (window.__r7b.rowVersion === 'v2' ? {
                record_id: 'cf_r7_main', account: 'acct_primary', flow_date: '2026-12-19', broker: '中金财富',
                flow_type: 'WITHDRAW', amount: '-1000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '-1000.00', remark: window.__r7b.longRemark, is_pending_reconcile: false,
                updated_at_utc: '2026-12-19T09:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: false, delete_requires_reversal_choice: true, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-19', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
            } : {
                record_id: 'cf_r7_main', account: 'acct_primary', flow_date: '2026-12-18', broker: 'IBKR',
                flow_type: 'DEPOSIT', amount: '1000.00', currency: 'CNY', exchange_rate: '1.0000',
                cny_amount: '1000.00', remark: 'orig-v1', is_pending_reconcile: false,
                updated_at_utc: '2026-12-18T08:00:00Z', can_modify: true, modify_blocked_reason: null,
                can_confirm_effect: false, delete_requires_reversal_choice: false, fx_source: 'cny_fixed',
                fx_quote_date: '2026-12-18', fx_used_prior_quote_date: false, metric_null_reasons: {}, latest_effect: null,
            });
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/manual-holdings/') && m === 'DELETE') {
                    if (window.__r7b.delayHoldingDel) {
                        window.__r7b.delayHoldingDel = false;
                        await new Promise(res => { window.__r7b.releaseHoldingDel = res; });
                    }
                    return new Response(JSON.stringify({ success: true }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/accounts/acct_primary/cash-flows') && m === 'GET') {
                    const row = mkRow();
                    return new Response(JSON.stringify({
                        account: 'acct_primary', items: [row], pending_effects: [],
                        summary: { total_deposit_cny: '1000.00', total_withdraw_cny: '0.00', net_cny: '1000.00', pending_reconcile_count: 0 },
                        available_years: [2026], known_brokers: ['IBKR', '中金财富'], effects_available: true,
                        nav_blockers: { account: 'acct_primary', pending_fx_count: 0, fx_gap_count: 0, pending_effect_count: 0, total_blocker_count: 0, nav_paused: false, effects_available: true },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cf_r7_main/delete-preview') && m === 'POST') {
                    const body = JSON.parse(opts.body || '{}');
                    const ts = window.__r7b.previewVersion === 'v2' ? '2026-12-19T09:00:00Z' : '2026-12-18T08:00:00Z';
                    if (window.__r7b.previewVersion === 'v2') {
                        return new Response(JSON.stringify({
                            success: true, record_id: 'cf_r7_main', will_create_effect: true,
                            requires_reversal_choice: true, mode: 'apply', updated_at_utc: ts,
                            target_rows: body.external_action ? [{
                                target: { broker: '中金财富', currency: 'CNY' },
                                before: { quantity: '5000.00' }, delta: '1000.00', target_quantity: '6000.00',
                            }] : [],
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({
                        success: true, record_id: 'cf_r7_main', will_create_effect: false,
                        requires_reversal_choice: false, mode: 'none', target_rows: [], updated_at_utc: ts,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r7_main') && m === 'DELETE') {
                    window.__r7b.cashDelCalls += 1;
                    return new Response(JSON.stringify({ success: true, deleted: true, reversal_status: 'completed' }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_r7_main') && m === 'PATCH') {
                    window.__r7b.patchCalls += 1;
                    if (window.__r7b.delayPatch) {
                        window.__r7b.delayPatch = false;
                        await new Promise(res => { window.__r7b.releasePatch = res; });
                    }
                    window.__r7b.rowVersion = 'v2';
                    return new Response(JSON.stringify({ success: false, error_code: 'VERSION_CONFLICT', message: '版本冲突' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/accounts/acct_primary/cash-flows') && m === 'POST') {
                    window.__r7b.postCalls += 1;
                    if (window.__r7b.delayPost) {
                        window.__r7b.delayPost = false;
                        await new Promise(res => { window.__r7b.releasePost = res; });
                    }
                    return new Response(JSON.stringify({ success: false, error_code: 'CASH_FLOW_DUPLICATE', message: '流水重复' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR7B(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_r7_main\"]') !== null")

        # --- #04 (a): Server preview updated_at_utc (v2) != UI row (v1) -> blocks delete, ZERO v1 DELETE, offers '刷新流水' ---
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r7_main\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('delete-retry').hidden")
        f4_mismatch = await evaluate("""({
            disabled: document.getElementById('cash-delete-submit').disabled,
            notice: document.getElementById('cash-delete-notice').textContent,
            retry: document.getElementById('delete-retry').textContent,
        })""")
        assert f4_mismatch['disabled'] is True and '更新' in f4_mismatch['notice'] and f4_mismatch['retry'] == '刷新流水', f4_mismatch
        await evaluate("document.getElementById('cash-delete-submit').click()")
        assert await evaluate("window.__r7b.cashDelCalls === 0") is True
        # Clicking '刷新流水' loads v2, updates summary to v2 (WITHDRAW 中金财富), and allows valid reversal delete preview!
        await evaluate("window.__r7b.rowVersion='v2'; document.getElementById('delete-retry').click()")
        await wait("!document.getElementById('delete-reversal-wrap').hidden && document.getElementById('cash-delete-summary').textContent.includes('中金财富')")
        await evaluate("document.getElementById('delete-reversal-action').value='apply_delta'; document.getElementById('delete-reversal-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('cash-delete-submit').disabled && document.getElementById('delete-preview-card').textContent.includes('6,000.00')")
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")

        # Reset back to v1==v1 for #05
        await evaluate("window.__r7b.rowVersion='v1'; window.__r7b.previewVersion='v1'; document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_r7_main\"]').textContent.includes('IBKR')")

        # --- #05: Delayed holding DELETE response NEVER closes newly opened cash delete dialog ---
        await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
        await wait("!document.getElementById('holdings-view').hidden && document.querySelector('#holdings-table button[data-action=\"delete\"]') !== null")
        await evaluate("window.__r7b.delayHoldingDel=true; document.querySelector('#holdings-table button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("typeof window.__r7b.releaseHoldingDel === 'function'")
        await evaluate("document.querySelector('[data-close=delete-confirm-dialog]').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open")
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("!document.getElementById('cash-view').hidden")
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r7_main\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("window.__r7b.releaseHoldingDel(); window.__r7b.releaseHoldingDel = null")
        await asyncio.sleep(0.25)
        assert await evaluate("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled") is True
        # Cash delete with valid matching v1==v1 preview still succeeds!
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && window.__r7b.cashDelCalls === 1")

        # --- #03 + #06: 320px mobile with direction/broker/date change + 600-char remark + 3 stacked receipts ---
        await send('Emulation.setDeviceMetricsOverride', {'width': 320, 'height': 640, 'deviceScaleFactor': 2, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        # Queue 2 duplicate create rejections first
        for amt in ('500', '600'):
            await evaluate("document.getElementById('cash-add-deposit-btn').click()")
            await wait("document.getElementById('cash-drawer').open")
            await evaluate(f"window.__r7b.delayPost=true; document.getElementById('cash-date').value='2026-12-18'; document.getElementById('cash-broker').value='IBKR'; document.getElementById('cash-amount').value='{amt}'; document.getElementById('cash-save').click()")
            await wait("typeof window.__r7b.releasePost === 'function'")
            await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
            await wait("!document.getElementById('cash-drawer').open")
            await evaluate("window.__r7b.releasePost(); window.__r7b.releasePost = null")
            await asyncio.sleep(0.1)
        # Queue edit conflict changing DEPOSIT->WITHDRAW, IBKR->中金财富, 2026-12-18->2026-12-19, 600-char remark
        await evaluate("document.querySelector('tr[data-record-id=\"cf_r7_main\"] button[data-action=\"edit\"]').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("window.__r7b.delayPatch=true; document.getElementById('cash-remark').value='edit-v1'; document.getElementById('cash-save').click()")
        await wait("typeof window.__r7b.releasePatch === 'function'")
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        # Open draft B, type remark, release edit 409
        await evaluate("document.getElementById('cash-add-deposit-btn').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-remark').value='草稿B保持可编辑'; document.getElementById('cash-remark').focus()")
        await evaluate("window.__r7b.releasePatch(); window.__r7b.releasePatch = null")
        await wait("document.querySelectorAll('#cash-drawer-external-reject .cf-external-reject-row').length === 3")
        # Click '查看最新版' on the edit conflict row
        await evaluate("[...document.querySelectorAll('#cash-drawer-external-reject .cf-external-reject-action')].find(b => b.textContent === '查看最新版').click()")
        await wait("[...document.querySelectorAll('#cash-drawer-external-reject .cf-external-reject-action')].some(b => b.textContent === '知道了')")
        f36 = await evaluate("""(() => {
            const ext = document.getElementById('cash-drawer-external-reject');
            const body = document.querySelector('#cash-drawer .drawer-body');
            const br = body.getBoundingClientRect();
            const er = ext.getBoundingClientRect();
            const knownBtn = [...ext.querySelectorAll('.cf-external-reject-action')].find(b => b.textContent === '知道了');
            const kr = knownBtn ? knownBtn.getBoundingClientRect() : null;
            return {
                txt: ext.innerText,
                bodyH: Math.round(br.height),
                extH: Math.round(er.height),
                extScrollable: ext.scrollHeight > ext.clientHeight,
                extBottom: Math.round(er.bottom),
                vh: window.innerHeight,
                draftRemark: document.getElementById('cash-remark').value,
                btnReachable: Boolean(kr && kr.height >= 40 && kr.right <= window.innerWidth + 1),
                patchCalls: window.__r7b.patchCalls,
                postCalls: window.__r7b.postCalls,
            };
        })()""")
        assert '出金' in f36['txt'] and '-1,000.00' in f36['txt'] and '中金财富' in f36['txt'] and '2026-12-19' in f36['txt'], f36['txt'][:200]
        assert f36['bodyH'] >= 200 and f36['extScrollable'] is True and f36['extBottom'] <= f36['vh'] + 1 and f36['btnReachable'] is True, f36
        assert f36['draftRemark'] == '草稿B保持可编辑' and f36['patchCalls'] == 1 and f36['postCalls'] == 2, f36

        # Restore desktop viewport before harness teardown
        await evaluate("document.querySelector('[data-close=cash-drawer]').click()")
        await wait("!document.getElementById('cash-drawer').open")
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("window.fetch = window.__origFetchR7B")

    run_chrome_flow(tmp_path / 'chrome-v18-r7-f03-06', flow, expected_network_statuses=(401, 409))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r8_nav_blocker_ordering_and_same_note_recheck_preservation_chrome(tmp_path):
    """Seventh-review Findings #01a & #01b:
    - #01a: Earlier top refresh A (returning either old or new overview) and receipt redraws MUST
      NOT hide B's later confirmed nav_paused=true blocker on either cash or overview views.
    - #01b: Parallel per-row recheck of the same 202 note returning compensation_pending (both
      before and after top refresh's overview resolves) preserves both '需人工核查' and its detail."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR8A = window.fetch;
            window.__r8a = {
                phase: '01a',
                aOvMode: 'old',
                delayNextOverview: false,
                releaseOverviewA: null,
                delayNextRecheckGet: false,
                releaseRecheckGet: null,
                failNextCashGet: 0,
                bNavPaused: false,
                compPending: false,
                postCalls: 0,
                lastRecheckRid: '',
            };
            const baseRow = {
                record_id: 'cf_r8_base', flow_date: '2026-12-16', broker: 'IBKR', flow_type: 'DEPOSIT',
                amount: '1000', currency: 'CNY', exchange_rate: '1', cny_amount: '1000', remark: 'base',
                updated_at_utc: '2026-12-16T08:00:00Z',
                latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false,
            };
            window.fetch = async (url, opts) => {
                const s = String(url);
                const m = ((opts && opts.method) || 'GET').toUpperCase();
                if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'GET' && !s.includes('delete-preview')) {
                    if (window.__r8a.failNextCashGet > 0) {
                        window.__r8a.failNextCashGet -= 1;
                        return new Response(JSON.stringify({ error: { code: 'UPSTREAM', message: 'busy' } }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r8a.delayNextRecheckGet) {
                        window.__r8a.delayNextRecheckGet = false;
                        await new Promise(res => { window.__r8a.releaseRecheckGet = res; });
                    }
                    if (window.__r8a.phase === '01b') {
                        const rid = window.__r8a.lastRecheckRid;
                        const eff = window.__r8a.compPending ? {
                            effect_id: 'eff_' + rid, account: 'acct_primary', record_id: rid, version: 1,
                            state: 'compensation_pending', outcome_kind: 'failed', can_confirm_effect: false,
                            flow_date: '2026-12-18', broker: 'IBKR', flow_type: 'DEPOSIT',
                            display_amount: '100', signed_amount: '+100', currency: 'CNY', remark: '',
                        } : null;
                        const row = {
                            record_id: rid, flow_date: '2026-12-18', broker: 'IBKR', flow_type: 'DEPOSIT',
                            amount: '100', currency: 'CNY', exchange_rate: '1', cny_amount: '100', remark: '',
                            updated_at_utc: '2026-12-18T08:00:00Z',
                            latest_effect: eff, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false,
                        };
                        return new Response(JSON.stringify({
                            account: 'acct_primary', account_status: 'active', available_years: [2026], known_brokers: ['IBKR'],
                            items: [row], pending_effects: eff ? [eff] : [], effects_available: true,
                            summary: { net_cny: '100', total_deposit_cny: '100', total_withdraw_cny: '0', pending_reconcile_count: 0 },
                            nav_blockers: { nav_paused: false, total_blocker_count: 0, pending_effect_count: 0, pending_fx_count: 0, fx_gap_count: 0, effects_available: true },
                        }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    return new Response(JSON.stringify({
                        account: 'acct_primary', account_status: 'active', available_years: [2026], known_brokers: ['IBKR'],
                        items: [baseRow], pending_effects: [], effects_available: true,
                        summary: { net_cny: '1000', total_deposit_cny: '1000', total_withdraw_cny: '0', pending_reconcile_count: 0 },
                        nav_blockers: { nav_paused: false, total_blocker_count: 0, pending_effect_count: 0, pending_fx_count: 0, fx_gap_count: 0, effects_available: true },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/api/accounts/acct_primary/overview') && m === 'GET') {
                    const realResp = await window.__origFetchR8A(url, opts);
                    const realData = await realResp.json();
                    if (window.__r8a.delayNextOverview) {
                        window.__r8a.delayNextOverview = false;
                        await new Promise(res => { window.__r8a.releaseOverviewA = res; });
                        if (window.__r8a.phase === '01a') {
                            const pausedA = window.__r8a.aOvMode === 'new';
                            realData.nav_blockers = pausedA
                                ? { nav_paused: true, total_blocker_count: 1, pending_effect_count: 0, pending_fx_count: 1, fx_gap_count: 0, effects_available: true }
                                : { nav_paused: false, total_blocker_count: 0, pending_effect_count: 0, pending_fx_count: 0, fx_gap_count: 0, effects_available: true };
                        }
                        return new Response(JSON.stringify(realData), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r8a.phase === '01a') {
                        realData.nav_blockers = window.__r8a.bNavPaused
                            ? { nav_paused: true, total_blocker_count: 1, pending_effect_count: 0, pending_fx_count: 1, fx_gap_count: 0, effects_available: true }
                            : { nav_paused: false, total_blocker_count: 0, pending_effect_count: 0, pending_fx_count: 0, fx_gap_count: 0, effects_available: true };
                    }
                    return new Response(JSON.stringify(realData), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'POST' && !s.includes('delete-preview')) {
                    window.__r8a.postCalls += 1;
                    window.__r8a.failNextCashGet = 1;
                    if (window.__r8a.phase === '01b') {
                        const rid = 'cf_01b_' + window.__r8a.postCalls;
                        window.__r8a.lastRecheckRid = rid;
                        window.__r8a.compPending = false;
                        return new Response(JSON.stringify({ success: true, record_id: rid, discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (window.__r8a.postCalls === 1 || window.__r8a.postCalls === 3) {
                        window.__r8a.bNavPaused = false;
                        return new Response(JSON.stringify({ success: true, record_id: 'cf_a_' + window.__r8a.postCalls, discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    window.__r8a.bNavPaused = true;
                    return new Response(JSON.stringify({ success: true, record_id: 'cf_b_' + window.__r8a.postCalls, is_pending_reconcile: true }), { status: 201, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR8A(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_r8_base\"]') !== null")

        async def create_flow(date_str, amt_str):
            await evaluate("document.getElementById('cash-add-deposit-btn').click()")
            await wait("document.getElementById('cash-drawer').open")
            await evaluate(f"document.getElementById('cash-date').value='{date_str}'; document.getElementById('cash-broker').value='IBKR'; document.getElementById('cash-amount').value='{amt_str}'; document.getElementById('cash-save').click()")
            await wait("!document.getElementById('cash-drawer').open")

        # --- #01a: Test BOTH A-old-overview and A-new-overview timings ---
        for idx, ov_mode in enumerate(('old', 'new'), start=1):
            await evaluate(f"window.__r8a.aOvMode = '{ov_mode}'")
            await create_flow(f'2026-12-1{idx}', f'{100 * idx}')
            await wait("!document.getElementById('cash-stale-bar').hidden")
            await evaluate("window.__r8a.delayNextOverview = true; document.getElementById('cash-stale-refresh-btn').click()")
            await wait("typeof window.__r8a.releaseOverviewA === 'function' && document.getElementById('cash-stale-bar').hidden")
            await create_flow(f'2026-12-2{idx}', f'{200 * idx}')
            await wait("!document.getElementById('cash-stale-bar').hidden && !document.getElementById('cash-nav-blocker').hidden && !document.getElementById('overview-nav-blocker').hidden")
            await evaluate("window.__r8a.releaseOverviewA(); window.__r8a.releaseOverviewA = null")
            await asyncio.sleep(0.25)
            snap = await evaluate("""({
                cashBlockerHidden: document.getElementById('cash-nav-blocker').hidden,
                cashBlockerText: document.getElementById('cash-nav-blocker-text').textContent,
                cashBlockerSub: document.getElementById('cash-nav-blocker-sub').textContent,
                ovBlockerHidden: document.getElementById('overview-nav-blocker').hidden,
                ovBlockerText: document.getElementById('overview-nav-blocker-text').textContent,
                staleHidden: document.getElementById('cash-stale-bar').hidden,
                card4Sub: document.querySelectorAll('#cash-summary .cash-stat-sub')[3]?.textContent || '',
            })""")
            assert snap['cashBlockerHidden'] is False and snap['ovBlockerHidden'] is False, (ov_mode, snap)
            assert '1\xa0项待核实' in snap['cashBlockerText'] and '正式净值写入暂停' in snap['cashBlockerSub'], (ov_mode, snap)
            assert '1\xa0项待核实' in snap['ovBlockerText'] and '正式净值写入暂停' in snap['ovBlockerText'], (ov_mode, snap)
            assert snap['staleHidden'] is False and '正式净值写入暂停' in snap['card4Sub'], (ov_mode, snap)

        # --- #01b: Same-note parallel recheck (before AND after overview finishes) ---
        await evaluate("window.__r8a.phase = '01b'")
        for order in ('recheck_before_ov', 'recheck_after_ov'):
            posts_before = await evaluate("window.__r8a.postCalls")
            await create_flow('2026-12-18', '100')
            await wait("!document.getElementById('cash-stale-bar').hidden")
            rid = await evaluate("window.__r8a.lastRecheckRid")
            await evaluate("window.__r8a.delayNextOverview = true; document.getElementById('cash-stale-refresh-btn').click()")
            await wait("typeof window.__r8a.releaseOverviewA === 'function' && document.getElementById('cash-stale-bar').hidden")
            await evaluate("window.__r8a.compPending = true")
            if order == 'recheck_before_ov':
                await evaluate(f"document.getElementById('cf-check-{rid}').click()")
                await wait(f"document.getElementById('cf-detail-{rid}')?.textContent.includes('人工核查')")
                await evaluate("window.__r8a.releaseOverviewA(); window.__r8a.releaseOverviewA = null")
                await asyncio.sleep(0.25)
            else:
                await evaluate(f"window.__r8a.delayNextRecheckGet = true; document.getElementById('cf-check-{rid}').click()")
                await wait("typeof window.__r8a.releaseRecheckGet === 'function'")
                await evaluate("window.__r8a.releaseOverviewA(); window.__r8a.releaseOverviewA = null")
                await asyncio.sleep(0.2)
                await evaluate("window.__r8a.releaseRecheckGet(); window.__r8a.releaseRecheckGet = null")
                await wait(f"document.getElementById('cf-detail-{rid}')?.textContent.includes('人工核查')")
            snap_b = await evaluate(f"""(() => {{
                const tr = document.querySelector('tr[data-record-id="{rid}"]');
                return {{
                    label: tr ? tr.cells[7].textContent.trim() : '',
                    detail: document.getElementById('cf-detail-{rid}')?.textContent || '',
                    postCalls: window.__r8a.postCalls,
                }};
            }})()""")
            assert snap_b['label'] == '需人工核查' and '人工核查' in snap_b['detail'] and '待扫描' not in snap_b['detail'], (order, snap_b)
            assert snap_b['postCalls'] == posts_before + 1, (order, snap_b)

        await evaluate("window.fetch = window.__origFetchR8A")

    run_chrome_flow(tmp_path / 'chrome-v18-r8-01ab', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r8_confirmed_delete_preservation_and_non_confirmable_handoff_guard_chrome(tmp_path):
    """Seventh-review Findings #02a & #02b:
    - #02a: Confirmed deleted=true + missing / effects_available=false preserves '已删除 · 冲销待核实'
      across top refresh and 2nd consecutive recheck without regressing to '删除结果待核实' or
      '删除与余额处理结果未知'; later reappearing confirmable pending_effect hands off cleanly.
    - #02b: applying and compensation_pending deleted effects are never handed off to disabled
      '等待处理' bars across initial DELETE, top refresh, and per-row recheck; only confirmable
      pending effects hand off cleanly with single deduped bar, safe focus, and zero extra DELETE."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR8B = window.fetch;
            window.__r8b = {
                rows: [
                    { record_id: 'cf_d_miss', flow_date: '2026-12-11', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '100', currency: 'CNY', exchange_rate: '1', cny_amount: '100', remark: 'miss', updated_at_utc: '2026-12-11T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_d_unavail', flow_date: '2026-12-12', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '200', currency: 'CNY', exchange_rate: '1', cny_amount: '200', remark: 'unavail', updated_at_utc: '2026-12-12T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_d_apply_top', flow_date: '2026-12-13', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '300', currency: 'CNY', exchange_rate: '1', cny_amount: '300', remark: 'apply-top', updated_at_utc: '2026-12-13T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_d_comp_row', flow_date: '2026-12-14', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '400', currency: 'CNY', exchange_rate: '1', cny_amount: '400', remark: 'comp-row', updated_at_utc: '2026-12-14T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_d_apply_init', flow_date: '2026-12-15', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '500', currency: 'CNY', exchange_rate: '1', cny_amount: '500', remark: 'apply-init', updated_at_utc: '2026-12-15T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                ],
                deletedIds: new Set(),
                mode: 'idle',
                failNextCashGet: 0,
                delCalls: 0,
            };
            window.fetch = async (url, opts) => {
                const s = String(url);
                const m = ((opts && opts.method) || 'GET').toUpperCase();
                if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'GET' && !s.includes('delete-preview')) {
                    if (window.__r8b.failNextCashGet > 0) {
                        window.__r8b.failNextCashGet -= 1;
                        return new Response(JSON.stringify({ error: { code: 'UPSTREAM', message: 'busy' } }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const items = window.__r8b.rows.filter(r => !window.__r8b.deletedIds.has(r.record_id));
                    let effectsAvailable = true;
                    const pendings = [];
                    if (window.__r8b.mode === 'unavail') {
                        effectsAvailable = false;
                    } else if (window.__r8b.mode === 'miss_reappear') {
                        pendings.push({ effect_id: 'eff_cf_d_miss', account: 'acct_primary', record_id: 'cf_d_miss', version: 2, state: 'pending', deleted: true, can_confirm_effect: true, flow_date: '2026-12-11', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '100.00', currency: 'CNY', remark: 'miss' });
                    } else if (window.__r8b.mode === 'apply_top') {
                        pendings.push({ effect_id: 'eff_cf_d_apply_top', account: 'acct_primary', record_id: 'cf_d_apply_top', version: 2, state: 'applying', outcome_kind: 'applying', deleted: true, can_confirm_effect: false, flow_date: '2026-12-13', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '300.00', currency: 'CNY', remark: 'apply-top' });
                    } else if (window.__r8b.mode === 'comp_row') {
                        pendings.push({ effect_id: 'eff_cf_d_comp_row', account: 'acct_primary', record_id: 'cf_d_comp_row', version: 2, state: 'compensation_pending', outcome_kind: 'failed', deleted: true, can_confirm_effect: false, flow_date: '2026-12-14', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '400.00', currency: 'CNY', remark: 'comp-row' });
                    } else if (window.__r8b.mode === 'apply_init') {
                        pendings.push({ effect_id: 'eff_cf_d_apply_init', account: 'acct_primary', record_id: 'cf_d_apply_init', version: 2, state: 'applying', outcome_kind: 'applying', deleted: true, can_confirm_effect: false, flow_date: '2026-12-15', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '500.00', currency: 'CNY', remark: 'apply-init' });
                    }
                    return new Response(JSON.stringify({
                        account: 'acct_primary', account_status: 'active', available_years: [2026], known_brokers: ['IBKR'],
                        items, pending_effects: pendings, effects_available: effectsAvailable,
                        summary: { net_cny: '1000', total_deposit_cny: '1000', total_withdraw_cny: '0', pending_reconcile_count: 0 },
                        nav_blockers: { nav_paused: pendings.length > 0, total_blocker_count: pendings.length, pending_effect_count: pendings.length, pending_fx_count: 0, fx_gap_count: 0, effects_available: effectsAvailable },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/delete-preview') && m === 'POST') {
                    const rid = s.split('/cash-flows/')[1].split('/')[0];
                    const row = window.__r8b.rows.find(r => r.record_id === rid);
                    return new Response(JSON.stringify({
                        success: true, record_id: rid, will_create_effect: true,
                        requires_reversal_choice: false, mode: 'record_only', target_rows: [],
                        updated_at_utc: row.updated_at_utc,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_d_') && m === 'DELETE') {
                    const rid = s.split('/cash-flows/')[1];
                    window.__r8b.delCalls += 1;
                    window.__r8b.deletedIds.add(rid);
                    if (rid !== 'cf_d_apply_init') window.__r8b.failNextCashGet = 1;
                    return new Response(JSON.stringify({
                        success: true, deleted: true, reversal_status: 'pending_reconcile',
                        latest_effect: { effect_id: 'eff_' + rid, version: 2, state: rid === 'cf_d_apply_init' ? 'applying' : 'pending', deleted: true },
                    }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchR8B(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_d_miss\"]') !== null")

        async def do_delete(rid):
            await evaluate(f"document.querySelector('tr[data-record-id=\"{rid}\"] button[data-action=\"delete\"]').click()")
            await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
            await evaluate("document.getElementById('cash-delete-submit').click()")
            await wait("!document.getElementById('delete-confirm-dialog').open")

        # 02a (1): Missing pending_effect across top refresh + 2nd consecutive recheck, then confirmable reappear
        await evaluate("window.__r8b.mode = 'missing'")
        await do_delete('cf_d_miss')
        await wait("!document.getElementById('cash-stale-bar').hidden")
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.getElementById('cf-check-cf_d_miss') !== null")
        s1 = await evaluate("({feed: document.getElementById('cash-receipt-feed').textContent, detail: document.getElementById('cf-detail-cf_d_miss').textContent})")
        assert '已删除 · 冲销待核实' in s1['feed'] and '删除结果待核实' not in s1['feed'] and '流水已删除' in s1['detail'], s1
        await evaluate("document.getElementById('cf-check-cf_d_miss').click()")
        await asyncio.sleep(0.25)
        s2 = await evaluate("({feed: document.getElementById('cash-receipt-feed').textContent, detail: document.getElementById('cf-detail-cf_d_miss').textContent})")
        assert '已删除 · 冲销待核实' in s2['feed'] and '删除与余额处理结果未知' not in s2['detail'] and '流水已删除' in s2['detail'], s2
        await evaluate("window.__r8b.mode = 'miss_reappear'; document.getElementById('cf-check-cf_d_miss').focus(); document.getElementById('cf-check-cf_d_miss').click()")
        await wait("document.getElementById('cf-check-cf_d_miss') === null && document.querySelector('#cash-pending button[data-effect-id=\"eff_cf_d_miss\"]:not([disabled])') !== null")
        assert await evaluate("document.activeElement?.dataset?.effectId === 'eff_cf_d_miss' && window.__r8b.delCalls === 1") is True

        # 02a (2): effects_available=false across top refresh + 2nd consecutive recheck
        await evaluate("window.__r8b.mode = 'unavail'")
        await do_delete('cf_d_unavail')
        await wait("!document.getElementById('cash-stale-bar').hidden")
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.getElementById('cf-check-cf_d_unavail') !== null")
        await evaluate("document.getElementById('cf-check-cf_d_unavail').click()")
        await asyncio.sleep(0.25)
        su = await evaluate("({feed: document.getElementById('cash-receipt-feed').textContent, detail: document.getElementById('cf-detail-cf_d_unavail').textContent})")
        assert '已删除 · 冲销待核实' in su['feed'] and '流水已删除' in su['detail'] and '现金影响状态暂不可用' in su['detail'], su

        # 02b (1): Top refresh reads deleted applying effect -> stays deduped '核对处理中' with 重新检查, focus restored cleanly
        await evaluate("window.__r8b.mode = 'apply_top'")
        await do_delete('cf_d_apply_top')
        await wait("!document.getElementById('cash-stale-bar').hidden")
        await evaluate("document.getElementById('cash-stale-refresh-btn').focus(); document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden")
        await asyncio.sleep(0.2)
        sa = await evaluate("""({
            hasCheck: document.getElementById('cf-check-cf_d_apply_top') !== null,
            disabledWait: document.querySelector('#cash-pending button[data-effect-id="eff_cf_d_apply_top"][disabled]') !== null,
            pendingTxt: document.getElementById('cash-pending').textContent,
            toast: document.getElementById('mino-toast-host').textContent,
            count: document.querySelectorAll('[data-record-id="cf_d_apply_top"]').length,
            activeId: document.activeElement?.id || '',
        })""")
        assert sa['hasCheck'] is True and sa['disabledWait'] is False and '核对处理中' in sa['pendingTxt'], sa
        assert '请完成删除核对' not in sa['toast'] and sa['count'] == 1 and sa['activeId'] == 'cf-check-cf_d_apply_top', sa

        # 02b (2): Per-row recheck on delete_reconcile_refresh reads deleted compensation_pending -> deduped '需人工复核' with 重新检查 & focus kept
        await evaluate("window.__r8b.mode = 'comp_row'")
        await do_delete('cf_d_comp_row')
        await wait("!document.getElementById('cash-stale-bar').hidden")
        await evaluate("document.getElementById('cf-check-cf_d_comp_row').focus(); document.getElementById('cf-check-cf_d_comp_row').click()")
        await wait("document.getElementById('cash-stale-bar').hidden")
        await asyncio.sleep(0.2)
        sc = await evaluate("""({
            hasCheck: document.getElementById('cf-check-cf_d_comp_row') !== null,
            disabledWait: document.querySelector('#cash-pending button[data-effect-id="eff_cf_d_comp_row"][disabled]') !== null,
            pendingTxt: document.getElementById('cash-pending').textContent,
            count: document.querySelectorAll('[data-record-id="cf_d_comp_row"]').length,
            activeId: document.activeElement?.id || '',
        })""")
        assert sc['hasCheck'] is True and sc['disabledWait'] is False and '需人工复核' in sc['pendingTxt'], sc
        assert sc['count'] == 1 and sc['activeId'] == 'cf-check-cf_d_comp_row', sc

        # 02b (3): Initial DELETE refresh reads deleted applying effect -> stays deduped '核对处理中', zero extra DELETE
        await evaluate("window.__r8b.mode = 'apply_init'")
        await do_delete('cf_d_apply_init')
        await asyncio.sleep(0.25)
        si = await evaluate("""({
            hasCheck: document.getElementById('cf-check-cf_d_apply_init') !== null,
            disabledWait: document.querySelector('#cash-pending button[data-effect-id="eff_cf_d_apply_init"][disabled]') !== null,
            pendingTxt: document.getElementById('cash-pending').textContent,
            count: document.querySelectorAll('[data-record-id="cf_d_apply_init"]').length,
            delCalls: window.__r8b.delCalls,
        })""")
        assert si['hasCheck'] is True and si['disabledWait'] is False and '核对处理中' in si['pendingTxt'], si
        assert si['count'] == 1 and si['delCalls'] == 5, si

        await evaluate("window.fetch = window.__origFetchR8B")

    run_chrome_flow(tmp_path / 'chrome-v18-r8-02ab', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r9_filtered_stale_blocked_confirmable_delete_scan_and_init_chrome(tmp_path):
    """Eighth-review Findings F1, F2, F3, F4:
    - F1: Unfiltered per-row recheck succeeding while filtered list sync still fails MUST keep
      #cash-stale-bar and #cash-summary.is-stale visible; when filtered sync succeeds with newer
      compensation_pending, newer applied state MUST NOT be overwritten by older freshAll.
    - F2: Real contract state='blocked' + outcome_kind='failed' + outcome_detail='preview_blocked'
      + can_confirm_effect=true MUST hand off to a single confirmable entry across initial DELETE,
      top refresh, and per-row recheck, while real compensation_pending stays read-only.
    - F4: Once a deleted effect is observed (e.g. applying), subsequent empty pending_effects MUST
      keep '已删除 · 冲销待核实' and NEVER regress to '等待扫描' or claim completion.
    - F3: Same-generation newer refreshOverviewStatus superseding a slow initial overview skips
      only stale overview publication and STILL completes snapshots, holdings, history, and URL."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR9 = window.fetch;
            window.__r9 = {
                stage: 'f124',
                rows: [
                    { record_id: 'cf_f1_a', flow_date: '2026-12-11', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '100', currency: 'CNY', exchange_rate: '1', cny_amount: '100', remark: 'f1-stale', updated_at_utc: '2026-12-11T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_f1_b', flow_date: '2026-12-12', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '200', currency: 'CNY', exchange_rate: '1', cny_amount: '200', remark: 'f1-newer', updated_at_utc: '2026-12-12T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_f4_a', flow_date: '2026-12-13', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '300', currency: 'CNY', exchange_rate: '1', cny_amount: '300', remark: 'f4-scan', updated_at_utc: '2026-12-13T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_blk_init', flow_date: '2026-12-14', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '400', currency: 'CNY', exchange_rate: '1', cny_amount: '400', remark: 'blk-init', updated_at_utc: '2026-12-14T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_blk_top', flow_date: '2026-12-15', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '500', currency: 'CNY', exchange_rate: '1', cny_amount: '500', remark: 'blk-top', updated_at_utc: '2026-12-15T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_blk_row', flow_date: '2026-12-16', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '600', currency: 'CNY', exchange_rate: '1', cny_amount: '600', remark: 'blk-row', updated_at_utc: '2026-12-16T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_comp_real', flow_date: '2026-12-17', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '700', currency: 'CNY', exchange_rate: '1', cny_amount: '700', remark: 'comp-real', updated_at_utc: '2026-12-17T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                ],
                deletedIds: new Set(),
                failFilteredCount: 0,
                unfilteredPendings: [],
                filteredPendings: [],
                delCalls: 0,
                confirmCalls: 0,
                delayFirstPrimaryOverview: false,
                releaseFirstOverview: null,
                f3WriteDone: false,
                snapshotsCalls: 0,
                holdingsCalls: 0,
                historyCalls: 0,
            };
            const mkBlocked = (rid, amt, remark) => ({
                effect_id: 'eff_' + rid, account: 'acct_primary', record_id: rid, version: 2,
                state: 'blocked', mode: 'apply', outcome_kind: 'failed', outcome_detail: 'preview_blocked',
                deleted: true, requires_external_action: true, can_confirm_effect: true,
                flow_date: '2026-12-15', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: amt, currency: 'CNY', remark,
            });
            window.fetch = async (url, opts) => {
                const s = String(url);
                const m = ((opts && opts.method) || 'GET').toUpperCase();
                if (window.__r9.stage === 'f3') {
                    if (s.includes('/api/accounts/acct_primary/overview') && m === 'GET') {
                        const realResp = await window.__origFetchR9(url, opts);
                        const realData = await realResp.json();
                        if (window.__r9.delayFirstPrimaryOverview) {
                            window.__r9.delayFirstPrimaryOverview = false;
                            await new Promise(res => { window.__r9.releaseFirstOverview = res; });
                            realData.nav_blockers = { nav_paused: false, total_blocker_count: 0, pending_effect_count: 0, pending_fx_count: 0, fx_gap_count: 0, effects_available: true };
                            return new Response(JSON.stringify(realData), { status: 200, headers: { 'Content-Type': 'application/json' } });
                        }
                        if (window.__r9.f3WriteDone) {
                            realData.nav_blockers = { nav_paused: true, total_blocker_count: 1, pending_effect_count: 0, pending_fx_count: 1, fx_gap_count: 0, effects_available: true };
                            return new Response(JSON.stringify(realData), { status: 200, headers: { 'Content-Type': 'application/json' } });
                        }
                        return new Response(JSON.stringify(realData), { status: 200, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (s.includes('/api/accounts/acct_primary/snapshots') && m === 'GET') window.__r9.snapshotsCalls += 1;
                    if (s.includes('/api/accounts/acct_primary/holdings') && m === 'GET') window.__r9.holdingsCalls += 1;
                    if (s.includes('/api/accounts/acct_primary/nav-history') && m === 'GET') window.__r9.historyCalls += 1;
                    if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'POST' && !s.includes('delete-preview')) {
                        window.__r9.f3WriteDone = true;
                        return new Response(JSON.stringify({ success: true, record_id: 'cf_f3_new', is_pending_reconcile: true }), { status: 201, headers: { 'Content-Type': 'application/json' } });
                    }
                    return window.__origFetchR9(url, opts);
                }
                if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'GET' && !s.includes('delete-preview')) {
                    const isFiltered = s.includes('flow_type=') || s.includes('year=');
                    if (isFiltered && window.__r9.failFilteredCount > 0) {
                        window.__r9.failFilteredCount -= 1;
                        return new Response(JSON.stringify({ error: { code: 'UPSTREAM', message: 'busy' } }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const items = window.__r9.rows.filter(r => !window.__r9.deletedIds.has(r.record_id));
                    const pendings = [...(isFiltered ? window.__r9.filteredPendings : window.__r9.unfilteredPendings)];
                    if (window.__r9.deletedIds.has('cf_blk_init')) pendings.push(mkBlocked('cf_blk_init', '400.00', 'blk-init'));
                    if (window.__r9.deletedIds.has('cf_blk_top')) pendings.push(mkBlocked('cf_blk_top', '500.00', 'blk-top'));
                    if (window.__r9.deletedIds.has('cf_blk_row')) pendings.push(mkBlocked('cf_blk_row', '600.00', 'blk-row'));
                    if (window.__r9.deletedIds.has('cf_comp_real')) pendings.push({
                        effect_id: 'eff_cf_comp_real', account: 'acct_primary', record_id: 'cf_comp_real', version: 2,
                        state: 'compensation_pending', mode: 'apply', outcome_kind: 'failed', outcome_detail: 'compensation_pending',
                        deleted: true, requires_external_action: true, can_confirm_effect: false,
                        flow_date: '2026-12-17', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '700.00', currency: 'CNY', remark: 'comp-real',
                    });
                    const dep = items.reduce((a, r) => a + Number(r.cny_amount || 0), 0).toFixed(2);
                    return new Response(JSON.stringify({
                        account: 'acct_primary', account_status: 'active', available_years: [2026], known_brokers: ['IBKR'],
                        items, pending_effects: pendings, effects_available: true,
                        summary: { net_cny: dep, total_deposit_cny: dep, total_withdraw_cny: '0.00', pending_reconcile_count: 0 },
                        nav_blockers: { nav_paused: pendings.length > 0, total_blocker_count: pendings.length, pending_effect_count: pendings.length, pending_fx_count: 0, fx_gap_count: 0, effects_available: true },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/delete-preview') && m === 'POST') {
                    const rid = s.split('/cash-flows/')[1].split('/')[0];
                    const row = window.__r9.rows.find(r => r.record_id === rid);
                    return new Response(JSON.stringify({
                        success: true, record_id: rid, will_create_effect: true,
                        requires_reversal_choice: false, mode: 'record_only', target_rows: [],
                        updated_at_utc: row.updated_at_utc,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_') && m === 'DELETE') {
                    const rid = s.split('/cash-flows/')[1];
                    window.__r9.delCalls += 1;
                    window.__r9.deletedIds.add(rid);
                    if (rid === 'cf_f1_a') {
                        window.__r9.failFilteredCount = 2;
                        return new Response(JSON.stringify({ success: true, deleted: true, discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (rid === 'cf_f1_b') {
                        window.__r9.failFilteredCount = 1;
                        return new Response(JSON.stringify({ success: true, deleted: true, discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (rid === 'cf_f4_a') {
                        return new Response(JSON.stringify({ success: true, deleted: true, discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                    }
                    if (rid !== 'cf_blk_init') window.__r9.failFilteredCount = 1;
                    return new Response(JSON.stringify({
                        success: true, deleted: true, reversal_status: 'pending_reconcile',
                        latest_effect: { effect_id: 'eff_' + rid, version: 2, state: rid === 'cf_comp_real' ? 'compensation_pending' : 'blocked', outcome_kind: 'failed', outcome_detail: rid === 'cf_comp_real' ? 'compensation_pending' : 'preview_blocked', deleted: true },
                    }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/confirm') && m === 'POST') window.__r9.confirmCalls += 1;
                return window.__origFetchR9(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-type').value = 'DEPOSIT'; document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_f1_a\"]') !== null")

        async def do_delete(rid):
            await evaluate(f"document.querySelector('tr[data-record-id=\"{rid}\"] button[data-action=\"delete\"]').click()")
            await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
            await evaluate("document.getElementById('cash-delete-submit').click()")
            await wait("!document.getElementById('delete-confirm-dialog').open")

        # F1 (a): filtered refresh fails on write AND fails on per-row recheck -> stale bar stays visible!
        await do_delete('cf_f1_a')
        await wait("!document.getElementById('cash-stale-bar').hidden && document.getElementById('cf-check-cf_f1_a') !== null")
        await evaluate("document.getElementById('cf-check-cf_f1_a').click()")
        await asyncio.sleep(0.25)
        f1a = await evaluate("""({
            staleHidden: document.getElementById('cash-stale-bar').hidden,
            summaryStale: document.getElementById('cash-summary').classList.contains('is-stale'),
            netTxt: document.querySelector('#cash-summary .cash-stat-value')?.textContent || '',
            detail: document.getElementById('cf-detail-cf_f1_a')?.textContent || '',
            delCalls: window.__r9.delCalls,
        })""")
        assert f1a['staleHidden'] is False and f1a['summaryStale'] is True and '2,800.00' in f1a['netTxt'] and f1a['delCalls'] == 1, f1a
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.querySelector('#cash-summary .cash-stat-value')?.textContent.includes('2,700.00')")

        # F1 (b): unfiltered freshAll has missing, filtered sync succeeds with newer compensation_pending -> shows 需人工复核
        await evaluate("""window.__r9.filteredPendings = [{
            effect_id: 'eff_cf_f1_b', account: 'acct_primary', record_id: 'cf_f1_b', version: 2,
            state: 'compensation_pending', outcome_kind: 'failed', outcome_detail: 'compensation_pending',
            deleted: true, can_confirm_effect: false,
            flow_date: '2026-12-12', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '200.00', currency: 'CNY', remark: 'f1-newer',
        }];""")
        await do_delete('cf_f1_b')
        await wait("!document.getElementById('cash-stale-bar').hidden && document.getElementById('cf-check-cf_f1_b') !== null")
        await evaluate("document.getElementById('cf-check-cf_f1_b').click()")
        await wait("document.getElementById('cash-stale-bar').hidden")
        await asyncio.sleep(0.2)
        assert await evaluate("document.getElementById('cash-pending').textContent.includes('需人工复核') && document.querySelector('#cash-summary .cash-stat-value').textContent.includes('2,500.00')") is True

        # F4: pending_scan -> applying -> empty pending_effects keeps '已删除 · 冲销待核实' (never '等待扫描')
        await evaluate("window.__r9.filteredPendings = []; window.__r9.unfilteredPendings = [];")
        await do_delete('cf_f4_a')
        await wait("document.getElementById('cf-check-cf_f4_a') !== null")
        await evaluate("""window.__r9.unfilteredPendings = [{
            effect_id: 'eff_cf_f4_a', account: 'acct_primary', record_id: 'cf_f4_a', version: 2,
            state: 'applying', outcome_kind: 'applying', outcome_detail: 'applying',
            deleted: true, can_confirm_effect: false,
            flow_date: '2026-12-13', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '300.00', currency: 'CNY', remark: 'f4-scan',
        }]; document.getElementById('cf-check-cf_f4_a').click()""")
        await wait("document.getElementById('cash-receipt-feed').textContent.includes('核对处理中')")
        await evaluate("window.__r9.unfilteredPendings = []; document.getElementById('cf-check-cf_f4_a').click()")
        await asyncio.sleep(0.25)
        f4 = await evaluate("({feed: document.getElementById('cash-receipt-feed').textContent, detail: document.getElementById('cf-detail-cf_f4_a')?.textContent || ''})")
        assert '已删除 · 冲销待核实' in f4['feed'] and '流水已删除' in f4['detail'] and '等待扫描' not in f4['detail'], f4

        # F2: blocked/preview_blocked + can_confirm_effect=true hands off across initial DELETE, top refresh, and per-row recheck; real compensation_pending stays read-only
        await do_delete('cf_blk_init')
        await wait("document.querySelector('#cash-pending button[data-effect-id=\"eff_cf_blk_init\"]:not([disabled])') !== null")
        assert await evaluate("document.getElementById('cf-check-cf_blk_init') === null && document.querySelector('#cash-pending [data-record-id=\"cf_blk_init\"]').textContent.includes('预览受阻')") is True

        await do_delete('cf_blk_top')
        await wait("!document.getElementById('cash-stale-bar').hidden")
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.querySelector('#cash-pending button[data-effect-id=\"eff_cf_blk_top\"]:not([disabled])') !== null")
        assert await evaluate("document.getElementById('cf-check-cf_blk_top') === null && document.querySelectorAll('[data-record-id=\"cf_blk_top\"]').length === 1") is True

        await do_delete('cf_blk_row')
        await wait("!document.getElementById('cash-stale-bar').hidden")
        await evaluate("document.getElementById('cf-check-cf_blk_row').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.querySelector('#cash-pending button[data-effect-id=\"eff_cf_blk_row\"]:not([disabled])') !== null")
        assert await evaluate("document.getElementById('cf-check-cf_blk_row') === null && document.querySelectorAll('[data-record-id=\"cf_blk_row\"]').length === 1") is True

        await do_delete('cf_comp_real')
        await wait("document.getElementById('cf-check-cf_comp_real') !== null")
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden")
        await asyncio.sleep(0.2)
        assert await evaluate("document.getElementById('cf-check-cf_comp_real') !== null && document.querySelector('#cash-pending button[data-effect-id=\"eff_cf_comp_real\"]') === null && window.__r9.delCalls === 7 && window.__r9.confirmCalls === 0") is True

        # F3: Delayed initial overview superseded by same-generation refreshOverviewStatus completes snapshots/holdings/history/URL
        await evaluate("""(() => {
            window.__r9.stage = 'f3';
            const sel = document.getElementById('investment-account');
            const other = [...sel.options].find(o => o.value !== 'acct_primary');
            sel.value = other.value;
            sel.dispatchEvent(new Event('change'));
        })()""")
        await wait("document.getElementById('investment-account').value !== 'acct_primary'")
        await asyncio.sleep(0.25)
        await evaluate("""(() => {
            window.__r9.snapshotsCalls = 0;
            window.__r9.holdingsCalls = 0;
            window.__r9.historyCalls = 0;
            window.__r9.delayFirstPrimaryOverview = true;
            const sel = document.getElementById('investment-account');
            sel.value = 'acct_primary';
            sel.dispatchEvent(new Event('change'));
        })()""")
        await wait("typeof window.__r9.releaseFirstOverview === 'function'")
        await evaluate("document.getElementById('cash-add-deposit-btn').click()")
        await wait("document.getElementById('cash-drawer').open")
        await evaluate("document.getElementById('cash-date').value='2026-12-18'; document.getElementById('cash-broker').value='IBKR'; document.getElementById('cash-amount').value='100'; document.getElementById('cash-save').click()")
        await wait("!document.getElementById('cash-drawer').open && !document.getElementById('cash-nav-blocker').hidden")
        await evaluate("window.__r9.releaseFirstOverview(); window.__r9.releaseFirstOverview = null")
        await asyncio.sleep(0.5)
        f3 = await evaluate("""({
            snapshotsCalls: window.__r9.snapshotsCalls,
            holdingsCalls: window.__r9.holdingsCalls,
            historyCalls: window.__r9.historyCalls,
            snapOptions: document.getElementById('snapshot-select').options.length,
            holdingsSkelHidden: document.getElementById('holdings-table-skeleton').hidden,
            cashBlockerHidden: document.getElementById('cash-nav-blocker').hidden,
            ovBlockerHidden: document.getElementById('overview-nav-blocker').hidden,
        })""")
        assert f3['snapshotsCalls'] >= 1 and f3['holdingsCalls'] >= 1 and f3['historyCalls'] >= 1, f3
        assert f3['snapOptions'] >= 2 and f3['holdingsSkelHidden'] is True and f3['cashBlockerHidden'] is False and f3['ovBlockerHidden'] is False, f3

        await evaluate("window.fetch = window.__origFetchR9")

    run_chrome_flow(tmp_path / 'chrome-v18-r9-f1-f4', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_r10_unified_delete_recheck_matrix_and_overview_failure_owner_chrome(tmp_path):
    """Ninth-review Findings 01, 02, 03:
    - 01: Ambiguous DELETE drop (delete_uncertain, old filtered list still shows deleted row) ->
      unfiltered recheck finds compensation_pending / applying / confirmable -> triggers filtered
      refresh; on success removes deleted row & keeps deduped effect status; on failure preserves
      effect status + shows #cash-stale-bar & #cash-summary.is-stale; zero duplicate DELETE.
    - 02: Single-click two-read delete recheck (stale list: Read 1 applying -> Read 2 empty;
      fresh list: Read 1 confirmable -> Read 2 empty or unavailable) records observed deletion
      before Read 2 and NEVER regresses to '已删除 · 等待扫描' or falsely claims completion.
    - 03: Latest same-generation overview owns failure finalization: double overview 503 clears
      only KPI/allocation skeletons + aria-busy and shows notice while snapshots/holdings/history/
      cash still initialize; old-fail + new-ok keeps new data with zero error; account switch isolates."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchR10 = window.fetch;
            window.__r10 = {
                stage: 'del_matrix',
                rows: [
                    { record_id: 'cf_m_drop_comp_ok', flow_date: '2026-12-11', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '100', currency: 'CNY', exchange_rate: '1', cny_amount: '100', remark: 'drop-comp-ok', updated_at_utc: '2026-12-11T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_m_drop_comp_fail', flow_date: '2026-12-12', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '200', currency: 'CNY', exchange_rate: '1', cny_amount: '200', remark: 'drop-comp-fail', updated_at_utc: '2026-12-12T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_m_drop_apply_fail', flow_date: '2026-12-13', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '300', currency: 'CNY', exchange_rate: '1', cny_amount: '300', remark: 'drop-apply-fail', updated_at_utc: '2026-12-13T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_m_drop_conf_ok', flow_date: '2026-12-14', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '400', currency: 'CNY', exchange_rate: '1', cny_amount: '400', remark: 'drop-conf-ok', updated_at_utc: '2026-12-14T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_m_2r_stale', flow_date: '2026-12-15', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '500', currency: 'CNY', exchange_rate: '1', cny_amount: '500', remark: 'two-read-stale', updated_at_utc: '2026-12-15T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_m_2r_fresh', flow_date: '2026-12-16', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '600', currency: 'CNY', exchange_rate: '1', cny_amount: '600', remark: 'two-read-fresh', updated_at_utc: '2026-12-16T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                ],
                deletedIds: new Set(),
                failNextFiltered: 0,
                unfilteredPendings: [],
                filteredPendings: [],
                filteredEffectsAvailable: true,
                delCalls: 0,
                confirmCalls: 0,
                ovMode: 'both_fail',
                delayFirstPrimaryOverview: false,
                releaseFirstOverview: null,
                ovCount: 0,
                snapshotsCalls: 0,
                holdingsCalls: 0,
                historyCalls: 0,
            };
            window.fetch = async (url, opts) => {
                const s = String(url);
                const m = ((opts && opts.method) || 'GET').toUpperCase();
                if (window.__r10.stage === 'ov') {
                    if (s.includes('/api/accounts/acct_primary/overview') && m === 'GET') {
                        window.__r10.ovCount += 1;
                        if (window.__r10.delayFirstPrimaryOverview) {
                            window.__r10.delayFirstPrimaryOverview = false;
                            await new Promise(res => { window.__r10.releaseFirstOverview = res; });
                            return new Response(JSON.stringify({ error: { code: 'UPSTREAM', message: '总览暂不可用(A)' } }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                        }
                        if (window.__r10.ovMode === 'both_fail') {
                            return new Response(JSON.stringify({ error: { code: 'UPSTREAM', message: '总览暂不可用(B)' } }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                        }
                        return window.__origFetchR10(url, opts);
                    }
                    if (s.includes('/api/accounts/acct_primary/snapshots') && m === 'GET') window.__r10.snapshotsCalls += 1;
                    if (s.includes('/api/accounts/acct_primary/holdings') && m === 'GET') window.__r10.holdingsCalls += 1;
                    if (s.includes('/api/accounts/acct_primary/nav-history') && m === 'GET') window.__r10.historyCalls += 1;
                    if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'POST' && !s.includes('delete-preview')) {
                        return new Response(JSON.stringify({ success: true, record_id: 'cf_ov_' + window.__r10.ovCount, is_pending_reconcile: true }), { status: 201, headers: { 'Content-Type': 'application/json' } });
                    }
                    return window.__origFetchR10(url, opts);
                }
                if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'GET' && !s.includes('delete-preview')) {
                    const isFiltered = s.includes('flow_type=') || s.includes('year=');
                    if (isFiltered && window.__r10.failNextFiltered > 0) {
                        window.__r10.failNextFiltered -= 1;
                        return new Response(JSON.stringify({ error: { code: 'UPSTREAM', message: 'busy' } }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const items = window.__r10.rows.filter(r => !window.__r10.deletedIds.has(r.record_id));
                    const pendings = [...(isFiltered ? window.__r10.filteredPendings : window.__r10.unfilteredPendings)];
                    const effAvail = isFiltered ? window.__r10.filteredEffectsAvailable : true;
                    const dep = items.reduce((a, r) => a + Number(r.cny_amount || 0), 0).toFixed(2);
                    return new Response(JSON.stringify({
                        account: 'acct_primary', account_status: 'active', available_years: [2026], known_brokers: ['IBKR'],
                        items, pending_effects: effAvail ? pendings : [], effects_available: effAvail,
                        summary: { net_cny: dep, total_deposit_cny: dep, total_withdraw_cny: '0.00', pending_reconcile_count: 0 },
                        nav_blockers: { nav_paused: pendings.length > 0, total_blocker_count: pendings.length, pending_effect_count: pendings.length, pending_fx_count: 0, fx_gap_count: 0, effects_available: effAvail },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/delete-preview') && m === 'POST') {
                    const rid = s.split('/cash-flows/')[1].split('/')[0];
                    const row = window.__r10.rows.find(r => r.record_id === rid);
                    return new Response(JSON.stringify({
                        success: true, record_id: rid, will_create_effect: true,
                        requires_reversal_choice: false, mode: 'record_only', target_rows: [],
                        updated_at_utc: row.updated_at_utc,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_m_') && m === 'DELETE') {
                    const rid = s.split('/cash-flows/')[1];
                    window.__r10.delCalls += 1;
                    window.__r10.deletedIds.add(rid);
                    if (rid.startsWith('cf_m_drop_')) throw new TypeError('Failed to fetch');
                    if (rid === 'cf_m_2r_stale') window.__r10.failNextFiltered = 1;
                    return new Response(JSON.stringify({ success: true, deleted: true, discovery_status: 'pending_scan' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/confirm') && m === 'POST') window.__r10.confirmCalls += 1;
                return window.__origFetchR10(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-type').value = 'DEPOSIT'; document.getElementById('cash-type').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_m_drop_comp_ok\"]') !== null")

        async def do_del(rid):
            await evaluate(f"document.querySelector('tr[data-record-id=\"{rid}\"] button[data-action=\"delete\"]').click()")
            await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
            await evaluate("document.getElementById('cash-delete-submit').click()")
            await wait(f"!document.getElementById('delete-confirm-dialog').open && document.getElementById('cf-check-{rid}') !== null")

        # 01 (a): drop DELETE -> compensation_pending, filtered refresh OK -> net 2100->2000, deduped 需人工复核
        await do_del('cf_m_drop_comp_ok')
        await evaluate("""(() => {
            const eff = { effect_id: 'eff_m_comp_ok', account: 'acct_primary', record_id: 'cf_m_drop_comp_ok', version: 2, state: 'compensation_pending', outcome_kind: 'failed', outcome_detail: 'compensation_pending', deleted: true, can_confirm_effect: false, flow_date: '2026-12-11', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '100.00', currency: 'CNY', remark: 'drop-comp-ok' };
            window.__r10.unfilteredPendings = [eff];
            window.__r10.filteredPendings = [eff];
            document.getElementById('cf-check-cf_m_drop_comp_ok').click();
        })()""")
        await wait("document.querySelector('#cash-summary .cash-stat-value')?.textContent.includes('2,000.00')")
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_m_drop_comp_ok\"]') === null && document.querySelector('#cash-pending [data-record-id=\"cf_m_drop_comp_ok\"]').textContent.includes('需人工复核') && document.getElementById('cash-stale-bar').hidden") is True

        # 01 (b): drop DELETE -> compensation_pending, filtered refresh FAILS -> preserves 需人工复核 + shows stale bar, then recovers!
        await do_del('cf_m_drop_comp_fail')
        await evaluate("""(() => {
            const eff = { effect_id: 'eff_m_comp_fail', account: 'acct_primary', record_id: 'cf_m_drop_comp_fail', version: 2, state: 'compensation_pending', outcome_kind: 'failed', outcome_detail: 'compensation_pending', deleted: true, can_confirm_effect: false, flow_date: '2026-12-12', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '200.00', currency: 'CNY', remark: 'drop-comp-fail' };
            window.__r10.unfilteredPendings = [eff];
            window.__r10.filteredPendings = [eff];
            window.__r10.failNextFiltered = 1;
            document.getElementById('cf-check-cf_m_drop_comp_fail').click();
        })()""")
        await wait("!document.getElementById('cash-stale-bar').hidden")
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_m_drop_comp_fail\"] .cf-fb-state').textContent === '需人工复核' && document.getElementById('cash-summary').classList.contains('is-stale')") is True
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.querySelector('#cash-summary .cash-stat-value')?.textContent.includes('1,800.00')")

        # 01 (c): drop DELETE -> applying, filtered refresh FAILS -> preserves 核对处理中 + stale bar!
        await do_del('cf_m_drop_apply_fail')
        await evaluate("""(() => {
            const eff = { effect_id: 'eff_m_apply_fail', account: 'acct_primary', record_id: 'cf_m_drop_apply_fail', version: 2, state: 'applying', outcome_kind: 'applying', outcome_detail: 'applying', deleted: true, can_confirm_effect: false, flow_date: '2026-12-13', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '300.00', currency: 'CNY', remark: 'drop-apply-fail' };
            window.__r10.unfilteredPendings = [eff];
            window.__r10.filteredPendings = [eff];
            window.__r10.failNextFiltered = 1;
            document.getElementById('cf-check-cf_m_drop_apply_fail').click();
        })()""")
        await wait("!document.getElementById('cash-stale-bar').hidden")
        assert await evaluate("document.querySelector('tr[data-record-id=\"cf_m_drop_apply_fail\"] .cf-fb-state').textContent === '核对处理中'") is True
        await evaluate("document.getElementById('cash-stale-refresh-btn').click()")
        await wait("document.getElementById('cash-stale-bar').hidden && document.querySelector('#cash-summary .cash-stat-value')?.textContent.includes('1,500.00')")

        # 01 (d): drop DELETE -> confirmable blocked/preview_blocked, filtered refresh OK -> hands off to enabled 确认影响!
        await do_del('cf_m_drop_conf_ok')
        await evaluate("""(() => {
            const eff = { effect_id: 'eff_m_conf_ok', account: 'acct_primary', record_id: 'cf_m_drop_conf_ok', version: 2, state: 'blocked', mode: 'apply', outcome_kind: 'failed', outcome_detail: 'preview_blocked', deleted: true, requires_external_action: true, can_confirm_effect: true, flow_date: '2026-12-14', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '400.00', currency: 'CNY', remark: 'drop-conf-ok' };
            window.__r10.unfilteredPendings = [eff];
            window.__r10.filteredPendings = [eff];
            document.getElementById('cf-check-cf_m_drop_conf_ok').click();
        })()""")
        await wait("document.getElementById('cf-check-cf_m_drop_conf_ok') === null && document.querySelector('#cash-pending button[data-effect-id=\"eff_m_conf_ok\"]:not([disabled])') !== null")

        # 02 (a): 202 pending_scan stale -> single click: Read 1 applying, Read 2 empty -> '已删除 · 冲销待核实' (NOT '等待扫描')
        await do_del('cf_m_2r_stale')
        await wait("!document.getElementById('cash-stale-bar').hidden")
        await evaluate("""(() => {
            window.__r10.unfilteredPendings = [{ effect_id: 'eff_m_2r_stale', account: 'acct_primary', record_id: 'cf_m_2r_stale', version: 2, state: 'applying', outcome_kind: 'applying', outcome_detail: 'applying', deleted: true, can_confirm_effect: false, flow_date: '2026-12-15', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '500.00', currency: 'CNY', remark: 'two-read-stale' }];
            window.__r10.filteredPendings = [];
            document.getElementById('cf-check-cf_m_2r_stale').click();
        })()""")
        await wait("document.getElementById('cash-stale-bar').hidden")
        await asyncio.sleep(0.2)
        assert await evaluate("document.getElementById('cf-check-cf_m_2r_stale').closest('.cf-fb-mini').querySelector('.cf-fb-state').textContent === '已删除 · 冲销待核实'") is True

        # 02 (b): 202 pending_scan fresh -> single click: Read 1 confirmable, Read 2 effects_available=false -> next Read 3 empty -> always '已删除 · 冲销待核实'
        await do_del('cf_m_2r_fresh')
        await evaluate("""(() => {
            window.__r10.unfilteredPendings = [{ effect_id: 'eff_m_2r_fresh', account: 'acct_primary', record_id: 'cf_m_2r_fresh', version: 2, state: 'pending', outcome_kind: 'pending', outcome_detail: 'pending', deleted: true, can_confirm_effect: true, flow_date: '2026-12-16', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '600.00', currency: 'CNY', remark: 'two-read-fresh' }];
            window.__r10.filteredPendings = [];
            window.__r10.filteredEffectsAvailable = false;
            document.getElementById('cf-check-cf_m_2r_fresh').click();
        })()""")
        await asyncio.sleep(0.3)
        assert await evaluate("document.getElementById('cf-check-cf_m_2r_fresh').closest('.cf-fb-mini').querySelector('.cf-fb-state').textContent === '已删除 · 冲销待核实' && document.getElementById('cf-detail-cf_m_2r_fresh').textContent.includes('现金影响状态暂不可用')") is True
        await evaluate("window.__r10.unfilteredPendings = []; window.__r10.filteredEffectsAvailable = true; document.getElementById('cf-check-cf_m_2r_fresh').click()")
        await asyncio.sleep(0.25)
        assert await evaluate("document.getElementById('cf-check-cf_m_2r_fresh').closest('.cf-fb-mini').querySelector('.cf-fb-state').textContent === '已删除 · 冲销待核实' && window.__r10.delCalls === 6 && window.__r10.confirmCalls === 0") is True

        # 03: Overview failure ownership: both_fail + old_fail_new_ok + account switch isolation
        await evaluate("window.__r10.stage = 'ov'")
        for ov_mode in ('both_fail', 'old_fail_new_ok'):
            await evaluate("""(() => {
                const sel = document.getElementById('investment-account');
                const other = [...sel.options].find(o => o.value !== 'acct_primary');
                sel.value = other.value;
                sel.dispatchEvent(new Event('change'));
            })()""")
            await wait("document.getElementById('investment-account').value !== 'acct_primary'")
            await asyncio.sleep(0.25)
            await evaluate(f"""(() => {{
                window.__r10.ovMode = '{ov_mode}';
                window.__r10.snapshotsCalls = 0;
                window.__r10.holdingsCalls = 0;
                window.__r10.historyCalls = 0;
                window.__r10.delayFirstPrimaryOverview = true;
                const sel = document.getElementById('investment-account');
                sel.value = 'acct_primary';
                sel.dispatchEvent(new Event('change'));
            }})()""")
            await wait("typeof window.__r10.releaseFirstOverview === 'function'")
            await evaluate("document.getElementById('cash-add-deposit-btn').click()")
            await wait("document.getElementById('cash-drawer').open")
            await evaluate("document.getElementById('cash-date').value='2026-12-18'; document.getElementById('cash-broker').value='IBKR'; document.getElementById('cash-amount').value='100'; document.getElementById('cash-save').click()")
            await wait("!document.getElementById('cash-drawer').open")
            await asyncio.sleep(0.25)
            await evaluate("window.__r10.releaseFirstOverview(); window.__r10.releaseFirstOverview = null")
            await asyncio.sleep(0.45)
            snap = await evaluate("""({
                kpiBusy: document.getElementById('kpi-grid').getAttribute('aria-busy'),
                kpiSkels: document.querySelectorAll('#kpi-grid .kpi-skeleton').length,
                kpiCards: document.querySelectorAll('#kpi-grid .kpi').length,
                allocSkels: document.querySelectorAll('#category-allocation .alloc-skeleton, #holdings-allocation .alloc-skeleton').length,
                notice: document.getElementById('business-notice').textContent,
                snapshotsCalls: window.__r10.snapshotsCalls,
                holdingsCalls: window.__r10.holdingsCalls,
                historyCalls: window.__r10.historyCalls,
                holdingsSkelHidden: document.getElementById('holdings-table-skeleton').hidden,
            })""")
            assert snap['kpiBusy'] is None and snap['kpiSkels'] == 0 and snap['allocSkels'] == 0, (ov_mode, snap)
            assert snap['snapshotsCalls'] >= 1 and snap['holdingsCalls'] >= 1 and snap['historyCalls'] >= 1 and snap['holdingsSkelHidden'] is True, (ov_mode, snap)
            if ov_mode == 'both_fail':
                assert snap['notice'].strip() != '', snap
            else:
                assert snap['kpiCards'] == 8 and snap['notice'].strip() == '', snap

        await evaluate("window.fetch = window.__origFetchR10")

    run_chrome_flow(tmp_path / 'chrome-v18-r10-01-03', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_readonly_settings_entry_return_sync_guide_and_responsive_chrome(tmp_path):
    """Covers V18 Read-Only Settings (items 35-40): entry, return path, sync status/time, unknown-safe, guide, error/retry, theme, password, logout, responsive light/dark, zero management writes."""
    async def flow(send, evaluate, wait):
        await evaluate("""(() => {
            window.__setOrigFetch = window.fetch;
            window.__setReqs = [];
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                window.__setReqs.push({ method: m, url: s });
                return window.__setOrigFetch(url, opts);
            };
        })()""")

        for width, height, mobile in [(1440, 900, False), (1180, 900, False), (390, 844, True), (320, 720, True)]:
            await send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': mobile})
            await send('Emulation.setTouchEmulationEnabled', {'enabled': mobile})
            for theme in ('light', 'dark'):
                await evaluate(f"document.documentElement.dataset.theme='{theme}';localStorage.setItem('mino_web_theme','{theme}')")
                await evaluate("document.querySelector('#workspace-nav [data-view=holdings]').click()")
                await wait("!document.getElementById('holdings-view').hidden")

                # Entry via user menu -> 设置
                await evaluate("document.getElementById('account-menu-btn').click()")
                await wait("!document.getElementById('account-menu').hidden")
                await evaluate("document.getElementById('open-settings-btn').click()")
                await wait("!document.getElementById('settings-view').hidden && location.hash === '#settings'")

                # Verify read-only content, no management/OpenD write controls, zero overflow, mobile touch >= 44px
                check = await evaluate("""(() => {
                    const sec = document.getElementById('settings-view');
                    const text = sec.textContent;
                    const syncRows = [...document.querySelectorAll('#settings-futu-list .settings-sync-row')].map(r => r.textContent);
                    const btns = [...sec.querySelectorAll('button, summary')].filter(b => b.getClientRects().length);
                    const backRect = document.getElementById('settings-back-btn').getBoundingClientRect();
                    const minH = Math.min(...btns.map(b => b.getBoundingClientRect().height), backRect.height);
                    const guide = document.getElementById('settings-opend-guide');
                    return {
                        title: document.getElementById('workspace-title').textContent,
                        user: document.getElementById('settings-username').textContent,
                        visible: document.getElementById('settings-visible-accounts').textContent,
                        acctHidden: document.getElementById('account-select-wrap').hidden,
                        backVisible: !document.getElementById('settings-back-btn').hidden,
                        qualityBannerHidden: document.getElementById('quality-banner').hidden,
                        refreshNoticeHidden: document.getElementById('refresh-notice').hidden,
                        syncRows,
                        guideClosedByDefault: !guide.open,
                        overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                        minH: Math.round(minH),
                        hasForbidden: /解绑|绑定 OpenD|安装|升级|改名|新增账户|删除账户|测试连接/.test(text),
                        focusedMain: document.activeElement === document.getElementById('workspace-main'),
                    };
                })()""")
                assert check['title'] == '设置', check
                assert check['user'] == 'user', check
                assert 'acct_primary' in check['visible'] and 'acct_secondary' in check['visible'], check
                assert check['acctHidden'] is True and check['backVisible'] is True, check
                assert check['qualityBannerHidden'] is True and check['refreshNoticeHidden'] is True, check
                assert check['guideClosedByDefault'] is True, check
                assert check['overflowX'] == 0, (width, theme, check)
                assert check['hasForbidden'] is False, check
                assert check['focusedMain'] is True, check
                if mobile:
                    assert check['minH'] >= 44, (width, theme, check)

                # Verify real seeded sync status per account (acct_primary error vs acct_secondary ok)
                primary_row = next(r for r in check['syncRows'] if 'acct_primary' in r)
                secondary_row = next(r for r in check['syncRows'] if 'acct_secondary' in r)
                assert '同步异常' in primary_row and '08:10' in primary_row, primary_row
                assert '最近一次同步正常' in secondary_row, secondary_row

                # Return via back button goes straight back to previous business view (holdings) and focuses workspace-main
                await evaluate("document.getElementById('settings-back-btn').click()")
                await wait("!document.getElementById('holdings-view').hidden && document.getElementById('settings-view').hidden && location.hash === '#holdings'")
                assert await evaluate("document.activeElement === document.getElementById('workspace-main')") is True

        # Unknown/unavailable, ok-without-sync-time, active-listener-unavailable, long text at 320px, and /api/accounts failure + retry
        await send('Emulation.setDeviceMetricsOverride', {'width': 320, 'height': 720, 'deviceScaleFactor': 1, 'mobile': True})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': True})
        await evaluate("""(() => {
            window.__setMockMode = 'edge_states';
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                window.__setReqs.push({ method: m, url: s });
                if (s.endsWith('/api/accounts') && m === 'GET') {
                    if (window.__setMockMode === 'fail_once') {
                        window.__setMockMode = 'recovered';
                        return new Response(JSON.stringify({ success: false, error_code: 'PORTFOLIO_DB_UNAVAILABLE', message: '暂不可用' }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                    }
                    const resp = await window.__setOrigFetch(url, opts);
                    const data = await resp.json();
                    if (window.__setMockMode === 'edge_states') {
                        data.accounts = [
                            {
                                account_id: 'acct_unavailable',
                                display_name: '超长账户名验证三二零窄屏自动折行零横向溢出账户一',
                                sync_status: {
                                    online_sync_at_bj: null,
                                    futu_refresh: { available: false, status: 'unavailable', pending_count: 0, running_count: 0, has_error: false, latest_error: null },
                                    futu_listener: { mode: 'off', enabled: false, available: false, has_error: false, blocked: false },
                                },
                            },
                            {
                                account_id: 'acct_ok_notime',
                                display_name: '无时间正常账户',
                                sync_status: {
                                    online_sync_at_bj: null,
                                    futu_refresh: { available: true, status: 'ok', pending_count: 0, running_count: 0, has_error: false, latest_error: null },
                                    futu_listener: { mode: 'off', enabled: false, available: true, has_error: false, blocked: false },
                                },
                            },
                            {
                                account_id: 'acct_listener_unavail',
                                display_name: '监听未知账户',
                                sync_status: {
                                    online_sync_at_bj: '2026-12-20 09:30:00',
                                    futu_refresh: { available: true, status: 'ok', pending_count: 0, running_count: 0, has_error: false, latest_error: null },
                                    futu_listener: { mode: 'active', enabled: true, available: false, has_error: false, blocked: false },
                                },
                            },
                            {
                                account_id: 'acct_long_err',
                                display_name: '长错误文案账户',
                                sync_status: {
                                    online_sync_at_bj: '2026-12-19 16:05:00',
                                    futu_refresh: { available: true, status: 'error', pending_count: 0, running_count: 0, has_error: true, latest_error: { reason_summary: 'OpenDConnectionTimeoutError_LongUnbrokenToken_12345678901234567890_请检查本地通道' } },
                                    futu_listener: { mode: 'off', enabled: false, available: true, has_error: false, blocked: false },
                                },
                            },
                        ];
                    }
                    return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__setOrigFetch(url, opts);
            };
        })()""")
        await evaluate("document.getElementById('account-menu-btn').click();document.getElementById('open-settings-btn').click()")
        await wait("!document.getElementById('settings-view').hidden && document.getElementById('settings-futu-list').textContent.includes('监听状态不可用')")
        edge = await evaluate("""(() => {
            const rows = [...document.querySelectorAll('#settings-futu-list .settings-sync-row')].map(r => r.textContent);
            return {
                rows,
                overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
                noticeHidden: document.getElementById('settings-futu-notice').hidden,
            };
        })()""")
        assert edge['overflowX'] == 0 and edge['noticeHidden'] is True, edge
        r_unavail = next(r for r in edge['rows'] if 'acct_unavailable' in r)
        r_notime = next(r for r in edge['rows'] if 'acct_ok_notime' in r)
        r_listener = next(r for r in edge['rows'] if 'acct_listener_unavail' in r)
        assert '状态不可用' in r_unavail and '上次同步 —' in r_unavail and '08:10' not in r_unavail, r_unavail
        assert '未见同步异常' in r_notime and '最近一次同步正常' not in r_notime and '上次同步 —' in r_notime, r_notime
        assert '监听状态不可用' in r_listener and '未能读取成交监听状态' in r_listener, r_listener

        # Trigger read-only /api/accounts failure when re-entering Settings -> preserves previous rows + shows inline error notice + retry recovers
        await evaluate("document.getElementById('settings-back-btn').click()")
        await wait("document.getElementById('settings-view').hidden")
        await evaluate("window.__setMockMode = 'fail_once'; document.getElementById('account-menu-btn').click(); document.getElementById('open-settings-btn').click()")
        await wait("!document.getElementById('settings-futu-notice').hidden")
        err_state = await evaluate("""(() => ({
            noticeText: document.getElementById('settings-futu-notice-text').textContent,
            retryH: Math.round(document.getElementById('settings-futu-retry').getBoundingClientRect().height),
            rowCount: document.querySelectorAll('#settings-futu-list .settings-sync-row').length,
            overflowX: Math.max(0, document.documentElement.scrollWidth - innerWidth),
        }))()""")
        assert '未能刷新最新同步状态' in err_state['noticeText'] and err_state['rowCount'] == 4, err_state
        assert err_state['retryH'] >= 44 and err_state['overflowX'] == 0, err_state

        await evaluate("document.getElementById('settings-futu-retry').click()")
        await wait("document.getElementById('settings-futu-notice').hidden && document.getElementById('settings-futu-list').textContent.includes('acct_primary')")

        # Restore fetch wrapper (keeping request log) and verify desktop entry via #refresh-go-settings, guide, 3-way theme, password modal Esc focus, logout endpoint
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await send('Emulation.setTouchEmulationEnabled', {'enabled': False})
        await evaluate("document.querySelector('#workspace-nav [data-view=overview]').click()")
        await wait("!document.getElementById('refresh-notice').hidden && !!document.getElementById('refresh-go-settings')")
        await evaluate("document.getElementById('refresh-go-settings').click()")
        await wait("!document.getElementById('settings-view').hidden && location.hash === '#settings' && document.getElementById('refresh-notice').hidden")

        # Expand on-demand configuration guide
        await evaluate("document.querySelector('#settings-opend-guide summary').click()")
        assert await evaluate("document.getElementById('settings-opend-guide').open && document.getElementById('settings-opend-guide').textContent.includes('OpenD')") is True

        # 3-way theme segmented control: dark -> system -> light (synced with #workspace-theme-toggle)
        await evaluate("document.getElementById('settings-theme-dark').click()")
        assert await evaluate("document.documentElement.dataset.theme === 'dark' && localStorage.getItem('mino_web_theme') === 'dark'") is True
        await evaluate("document.getElementById('settings-theme-system').click()")
        assert await evaluate("!document.documentElement.dataset.theme && localStorage.getItem('mino_web_theme') === null && document.getElementById('settings-theme-system').getAttribute('aria-pressed') === 'true'") is True
        await evaluate("document.getElementById('settings-theme-light').click()")
        assert await evaluate("document.documentElement.dataset.theme === 'light' && document.getElementById('settings-theme-light').getAttribute('aria-pressed') === 'true'") is True

        # Change password button opens existing password dialog and Esc returns focus to #settings-change-pw-btn
        await evaluate("document.getElementById('settings-change-pw-btn').click()")
        await wait("document.getElementById('password-dialog').open")
        await send('Input.dispatchKeyEvent', {'type': 'keyDown', 'key': 'Escape', 'code': 'Escape', 'windowsVirtualKeyCode': 27})
        await send('Input.dispatchKeyEvent', {'type': 'keyUp', 'key': 'Escape', 'code': 'Escape', 'windowsVirtualKeyCode': 27})
        await wait("!document.getElementById('password-dialog').open && document.activeElement === document.getElementById('settings-change-pw-btn')")

        # Sidebar nav returns cleanly to cashflows and restores business chrome
        await evaluate("document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("!document.getElementById('cash-view').hidden && document.getElementById('settings-view').hidden && location.hash === '#cashflows'")

        # Assert ZERO management/settings write requests occurred across the entire flow!
        reqs = await evaluate("window.__setReqs")
        non_get = [r for r in reqs if r['method'] != 'GET']
        assert non_get == [], f'Expected zero non-GET requests in read-only settings flow, got: {non_get}'
        assert all('/settings' not in r['url'] and '/opend' not in r['url'] for r in reqs), reqs

        # Verify #settings-logout-btn calls ONLY existing POST /api/logout and lands on /login, then re-login for harness teardown
        await evaluate("document.getElementById('account-menu-btn').click();document.getElementById('open-settings-btn').click()")
        await wait("!document.getElementById('settings-view').hidden")
        await evaluate("window.fetch = window.__setOrigFetch")
        await evaluate("document.getElementById('settings-logout-btn').click()")
        await wait("location.pathname === '/login' && !!document.getElementById('login-form')")
        await evaluate(
            "(() => { document.getElementById('username').value = 'user'; "
            "document.getElementById('password').value = 'initial-pw-123'; "
            "document.getElementById('login-form').requestSubmit(); })()"
        )
        await wait("location.pathname === '/' && document.body && document.body.dataset.page === 'workspace'")

    run_chrome_flow(tmp_path / 'chrome-v18-settings', flow, expected_network_statuses=(401, 503))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_readonly_settings_deep_link_single_accounts_fetch_and_banner_isolation_chrome(tmp_path):
    """True new-document deep-link to /?fresh=1#settings issues strictly one /api/accounts read, hides banners, and same-document #overview -> #settings adds strictly one read."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await wait("performance.getEntriesByType('resource').some(e => e.name.endsWith('/api/accounts') && e.responseEnd > 0)")
        prior = await evaluate("(() => { window.__priorDocMarker = true; return { origin: location.origin, timeOrigin: performance.timeOrigin }; })()")

        # 1. True new-document load via distinct query string /?fresh=1#settings
        await send('Page.navigate', {'url': f"{prior['origin']}/?fresh=1#settings"})
        await wait(
            f"document.body && document.body.dataset.page === 'workspace' "
            f"&& !window.__priorDocMarker && performance.timeOrigin > {prior['timeOrigin']} "
            f"&& !document.getElementById('settings-view').hidden "
            f"&& document.querySelectorAll('#settings-futu-list .settings-sync-row').length === 2 "
            f"&& performance.getEntriesByType('resource').some(e => e.name.endsWith('/api/accounts') && e.responseEnd > 0)"
        )
        # Allow any unintended duplicate async read to settle before counting
        await asyncio.sleep(0.25)
        state = await evaluate("""(() => {
            const acctEntries = performance.getEntriesByType('resource').filter(e => e.name.endsWith('/api/accounts'));
            return {
                sameDoc: Boolean(window.__priorDocMarker),
                timeOrigin: performance.timeOrigin,
                hash: location.hash,
                title: document.getElementById('workspace-title').textContent,
                acctHidden: document.getElementById('account-select-wrap').hidden,
                backVisible: !document.getElementById('settings-back-btn').hidden,
                qualityBannerHidden: document.getElementById('quality-banner').hidden,
                refreshNoticeHidden: document.getElementById('refresh-notice').hidden,
                visible: document.getElementById('settings-visible-accounts').textContent,
                accountsFetches: acctEntries.length,
                completedFetches: acctEntries.filter(e => e.responseEnd > 0).length,
            };
        })()""")
        assert state['sameDoc'] is False and state['timeOrigin'] > prior['timeOrigin'], (prior, state)
        assert state['hash'] == '#settings' and state['title'] == '设置', state
        assert state['acctHidden'] is True and state['backVisible'] is True, state
        assert state['qualityBannerHidden'] is True and state['refreshNoticeHidden'] is True, state
        assert state['accountsFetches'] == 1 and state['completedFetches'] == 1, state
        assert 'acct_primary' in state['visible'] and 'acct_secondary' in state['visible'], state

        # 2. Back button returns to default business view (#overview) and restores business refresh notice without extra /api/accounts fetch
        await evaluate("window.__freshDocMarker = true; document.getElementById('settings-back-btn').click()")
        await wait("!document.getElementById('overview-view').hidden && document.getElementById('settings-view').hidden && location.hash === '#overview'")
        await wait("!document.getElementById('refresh-notice').hidden")
        before_same_nav = await evaluate("""(() => {
            const acctEntries = performance.getEntriesByType('resource').filter(e => e.name.endsWith('/api/accounts'));
            return {
                sameDoc: Boolean(window.__freshDocMarker),
                count: acctEntries.length,
                completed: acctEntries.filter(e => e.responseEnd > 0).length,
            };
        })()""")
        assert before_same_nav['sameDoc'] is True and before_same_nav['count'] == 1 and before_same_nav['completed'] == 1, before_same_nav

        # 3. Same-document navigation from #overview -> #settings adds strictly ONE completed /api/accounts read
        await evaluate("document.getElementById('account-menu-btn').click()")
        await wait("!document.getElementById('account-menu').hidden")
        await evaluate("document.getElementById('open-settings-btn').click()")
        await wait(
            "!document.getElementById('settings-view').hidden "
            "&& location.hash === '#settings' "
            "&& !document.getElementById('settings-futu-retry').disabled "
            "&& performance.getEntriesByType('resource').filter(e => e.name.endsWith('/api/accounts') && e.responseEnd > 0).length >= 2"
        )
        await asyncio.sleep(0.25)
        after_same_nav = await evaluate("""(() => {
            const acctEntries = performance.getEntriesByType('resource').filter(e => e.name.endsWith('/api/accounts'));
            return {
                sameDoc: Boolean(window.__freshDocMarker),
                count: acctEntries.length,
                completed: acctEntries.filter(e => e.responseEnd > 0).length,
                refreshNoticeHidden: document.getElementById('refresh-notice').hidden,
            };
        })()""")
        assert after_same_nav['sameDoc'] is True, after_same_nav
        assert after_same_nav['count'] == before_same_nav['count'] + 1, (before_same_nav, after_same_nav)
        assert after_same_nav['completed'] == before_same_nav['completed'] + 1, (before_same_nav, after_same_nav)
        assert after_same_nav['refreshNoticeHidden'] is True, after_same_nav

        # Return to #overview cleanly for harness teardown without extra /api/accounts read
        await evaluate("document.getElementById('settings-back-btn').click()")
        await wait("!document.getElementById('overview-view').hidden && document.getElementById('settings-view').hidden && location.hash === '#overview'")
        await wait("!document.getElementById('refresh-notice').hidden")
        assert await evaluate("performance.getEntriesByType('resource').filter(e => e.name.endsWith('/api/accounts')).length") == after_same_nav['count']

    run_chrome_flow(tmp_path / 'chrome-v18-settings-deeplink', flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_listener_poll_notice_survives_navigation_settings_and_clears_on_account_switch_chrome(tmp_path):
    """Regression for settings-r1 Finding 01: polled update notice survives cross-view navigation & Settings round-trip, updates while hidden in Settings, clears on fresh load or account switch."""
    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        script_reg = await send('Page.addScriptToEvaluateOnNewDocument', {'source': """(() => {
            const origSetInterval = window.setInterval;
            window.setInterval = function (fn, ms, ...rest) {
                if (ms === 15000) window.__listenerPollFn = fn;
                return origSetInterval.call(this, fn, ms, ...rest);
            };
            window.__pollVer = 'ver-A';
            window.__overviewVer = 'ver-A';
            window.__pollReqs = [];
            window.__delayNextAccounts = false;
            window.__releaseDelayedAccounts = null;
            const origFetch = window.fetch;
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                window.__pollReqs.push({ method: m, url: s });
                if (s.includes('/api/accounts/acct_primary/overview') && m === 'GET') {
                    const resp = await origFetch(url, opts);
                    const data = await resp.json();
                    data.sync_status = {
                        online_sync_at_bj: '2026-12-18 09:00:00',
                        futu_refresh: { available: true, status: 'ok', pending_count: 0, running_count: 0, has_error: false, latest_error: null },
                        futu_listener: { mode: 'active', enabled: true, available: true, change_version: window.__overviewVer, has_error: false, blocked: false },
                    };
                    return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.endsWith('/api/accounts') && m === 'GET') {
                    if (window.__delayNextAccounts) {
                        window.__delayNextAccounts = false;
                        await new Promise(resolve => { window.__releaseDelayedAccounts = resolve; });
                    }
                    const resp = await origFetch(url, opts);
                    const data = await resp.json();
                    for (const a of data.accounts || []) {
                        if (a.account_id === 'acct_primary') {
                            a.sync_status = {
                                online_sync_at_bj: '2026-12-18 09:05:00',
                                futu_refresh: { available: true, status: 'ok', pending_count: 0, running_count: 0, has_error: false, latest_error: null },
                                futu_listener: { mode: 'active', enabled: true, available: true, change_version: window.__pollVer, has_error: false, blocked: false },
                            };
                        } else if (a.account_id === 'acct_secondary') {
                            a.sync_status = {
                                online_sync_at_bj: '2026-12-18 09:00:00',
                                futu_refresh: { available: true, status: 'ok', pending_count: 0, running_count: 0, has_error: false, latest_error: null },
                                futu_listener: { mode: 'off', enabled: false, available: true, change_version: null, has_error: false, blocked: false },
                            };
                        }
                    }
                    return new Response(JSON.stringify(data), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                return origFetch(url, opts);
            };
        })()"""})
        origin = await evaluate("location.origin")
        await send('Page.navigate', {'url': f'{origin}/?polltest=1#overview'})
        await send('Page.removeScriptToEvaluateOnNewDocument', {'identifier': script_reg['identifier']})
        await wait("document.body && document.body.dataset.page === 'workspace' && typeof window.__listenerPollFn === 'function' && document.querySelectorAll('#kpi-grid .kpi').length === 8")
        assert await evaluate("document.getElementById('refresh-notice').hidden") is True

        # 1. Poll observes ver-B (changed from overview's ver-A) -> shows '数据已更新，请手动刷新页面查看。'
        await evaluate("window.__pollVer = 'ver-B'; void window.__listenerPollFn(); true")
        await wait("!document.getElementById('refresh-notice').hidden && document.getElementById('refresh-notice').textContent.includes('数据已更新')")

        # 2. Cross-business-view navigation (Holdings -> Cash -> Overview) MUST preserve the polled notice!
        for view_name, view_id in [('holdings', 'holdings-view'), ('cash', 'cash-view'), ('overview', 'overview-view')]:
            await evaluate(f"document.querySelector('#workspace-nav [data-view={view_name}]').click()")
            await wait(f"!document.getElementById('{view_id}').hidden")
            snap = await evaluate("({ hidden: document.getElementById('refresh-notice').hidden, text: document.getElementById('refresh-notice').textContent })")
            assert snap['hidden'] is False and '数据已更新' in snap['text'], (view_name, snap)

        # 3. Enter Settings -> hidden while in Settings; return via back button -> STILL visible!
        await evaluate("document.getElementById('account-menu-btn').click(); document.getElementById('open-settings-btn').click()")
        await wait("!document.getElementById('settings-view').hidden && document.getElementById('refresh-notice').hidden")
        await evaluate("document.getElementById('settings-back-btn').click()")
        await wait("!document.getElementById('overview-view').hidden && !document.getElementById('refresh-notice').hidden && document.getElementById('refresh-notice').textContent.includes('数据已更新')")

        # 4. Reload fresh overview at ver-B -> clears notice; then enter Settings, receive ver-C poll while hidden in Settings -> returning reveals notice!
        await evaluate("window.__overviewVer = 'ver-B'; window.__pollVer = 'ver-B'; document.getElementById('investment-account').dispatchEvent(new Event('change'))")
        await wait("document.getElementById('refresh-notice').hidden")
        await evaluate("document.getElementById('account-menu-btn').click(); document.getElementById('open-settings-btn').click()")
        await wait("!document.getElementById('settings-view').hidden")
        await evaluate("window.__pollVer = 'ver-C'; void window.__listenerPollFn(); true")
        await wait("document.getElementById('refresh-notice').dataset.message && document.getElementById('refresh-notice').dataset.message.includes('数据已更新')")
        assert await evaluate("document.getElementById('refresh-notice').hidden") is True
        await evaluate("document.getElementById('settings-back-btn').click()")
        await wait("!document.getElementById('overview-view').hidden && !document.getElementById('refresh-notice').hidden && document.getElementById('refresh-notice').textContent.includes('数据已更新')")

        # 5. Start an in-flight poll for acct_primary, switch to acct_secondary, release stale poll -> notice clears immediately and acct_secondary NEVER inherits acct_primary's notice!
        await evaluate("window.__pollVer = 'ver-D'; window.__delayNextAccounts = true; void window.__listenerPollFn(); true")
        await wait("typeof window.__releaseDelayedAccounts === 'function'")
        await evaluate("(() => { const s = document.getElementById('investment-account'); s.value = 'acct_secondary'; s.dispatchEvent(new Event('change')); })()")
        await wait("document.getElementById('refresh-notice').hidden")
        await evaluate("window.__releaseDelayedAccounts(); window.__releaseDelayedAccounts = null")
        await wait("document.getElementById('investment-account').value === 'acct_secondary' && document.querySelectorAll('#kpi-grid .kpi').length === 8")
        assert await evaluate("document.getElementById('refresh-notice').hidden && document.getElementById('refresh-notice').textContent === ''") is True

        # 6. Zero non-GET requests across the entire polling/navigation/settings flow
        reqs = await evaluate("window.__pollReqs")
        non_get = [r for r in reqs if r['method'] != 'GET']
        assert non_get == [], f'Unexpected non-GET requests: {non_get}'

    run_chrome_flow(tmp_path / 'chrome-v18-listener-poll-nav', flow)


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_aba_late_202_and_409_reads_preserve_recheck_inflight_and_result_chrome(tmp_path):
    """Regression for combination review Finding 01: A->B->A stale 202 pending_reconcile refresh and stale 409 protected auto-read never unlock in-flight recheck or overwrite verified '需人工复核'."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        await evaluate("document.documentElement.dataset.theme='light';document.querySelector('#workspace-nav [data-view=cash]').click()")
        await wait("document.querySelectorAll('#cash-table tbody tr').length > 0")

        await evaluate("""(() => {
            window.__origFetchF01 = window.fetch;
            window.__f01 = {
                delCalls: 0,
                confirmCalls: 0,
                delayNextPrimaryCashGet: false,
                releaseStaleGet: null,
                delayNextRecheckGet: false,
                releaseRecheckGet: null,
                deletedIds: new Set(),
                recheckReturnsComp: new Set(),
                rows: [
                    { record_id: 'cf_f01_202_done', flow_date: '2026-12-11', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '100', currency: 'CNY', exchange_rate: '1', cny_amount: '100', remark: 'f01-202-done', updated_at_utc: '2026-12-11T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                    { record_id: 'cf_f01_202_inflight', flow_date: '2026-12-12', broker: 'IBKR', flow_type: 'DEPOSIT', amount: '150', currency: 'CNY', exchange_rate: '1', cny_amount: '150', remark: 'f01-202-inflight', updated_at_utc: '2026-12-12T08:00:00Z', latest_effect: null, can_confirm_effect: false, can_modify: true, delete_requires_reversal_choice: false },
                ],
                confirmPending: [
                    { effect_id: 'eff_f01_409_done', account: 'acct_primary', record_id: 'cf_f01_409_done', version: 1, state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending', deleted: true, requires_external_action: true, can_confirm_effect: true, flow_date: '2026-12-13', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '200.00', currency: 'CNY', remark: 'f01-409-done', operation_legs: [] },
                    { effect_id: 'eff_f01_409_inflight', account: 'acct_primary', record_id: 'cf_f01_409_inflight', version: 1, state: 'pending', mode: 'apply', outcome_kind: 'pending', outcome_detail: 'pending', deleted: true, requires_external_action: true, can_confirm_effect: true, flow_date: '2026-12-14', broker: 'IBKR', flow_type: 'DEPOSIT', display_amount: '250.00', currency: 'CNY', remark: 'f01-409-inflight', operation_legs: [] },
                ],
            };
            window.__f01Label = (rid) => {
                const btn = document.getElementById('cf-check-' + rid);
                return btn?.closest('.cf-fb-mini, .cash-pending-bar, tr')?.querySelector('.cf-fb-state')?.textContent || '';
            };
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                if (s.includes('/api/accounts/acct_primary/cash-flows') && m === 'GET' && !s.includes('delete-preview')) {
                    if (window.__f01.delayNextPrimaryCashGet) {
                        window.__f01.delayNextPrimaryCashGet = false;
                        await new Promise(res => { window.__f01.releaseStaleGet = res; });
                    } else if (window.__f01.delayNextRecheckGet) {
                        window.__f01.delayNextRecheckGet = false;
                        await new Promise(res => { window.__f01.releaseRecheckGet = res; });
                    }
                    const items = window.__f01.rows.filter(r => !window.__f01.deletedIds.has(r.record_id));
                    const pendings = [];
                    for (const pe of window.__f01.confirmPending) {
                        if (window.__f01.recheckReturnsComp.has(pe.record_id)) {
                            pendings.push({ ...pe, state: 'compensation_pending', outcome_kind: 'failed', outcome_detail: 'compensation_pending', can_confirm_effect: false });
                        } else {
                            pendings.push(pe);
                        }
                    }
                    for (const rid of window.__f01.recheckReturnsComp) {
                        if (rid.startsWith('cf_f01_202_')) {
                            const row = window.__f01.rows.find(r => r.record_id === rid);
                            pendings.push({
                                effect_id: 'eff_' + rid, account: 'acct_primary', record_id: rid, version: 1,
                                state: 'compensation_pending', outcome_kind: 'failed', outcome_detail: 'compensation_pending',
                                deleted: true, can_confirm_effect: false,
                                flow_date: row.flow_date, broker: row.broker, flow_type: row.flow_type,
                                display_amount: row.amount + '.00', currency: 'CNY', remark: row.remark,
                            });
                        }
                    }
                    const dep = items.reduce((a, r) => a + Number(r.cny_amount || 0), 0).toFixed(2);
                    return new Response(JSON.stringify({
                        account: 'acct_primary', account_status: 'active', available_years: [2026], known_brokers: ['IBKR'],
                        items, pending_effects: pendings, effects_available: true,
                        summary: { net_cny: dep, total_deposit_cny: dep, total_withdraw_cny: '0.00', pending_reconcile_count: 0 },
                        nav_blockers: { nav_paused: pendings.length > 0, total_blocker_count: pendings.length, pending_effect_count: pendings.length, pending_fx_count: 0, fx_gap_count: 0, effects_available: true },
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/delete-preview') && m === 'POST') {
                    const rid = s.split('/cash-flows/')[1].split('/')[0];
                    const row = window.__f01.rows.find(r => r.record_id === rid);
                    return new Response(JSON.stringify({
                        success: true, record_id: rid, will_create_effect: true,
                        requires_reversal_choice: false, mode: 'record_only', target_rows: [],
                        updated_at_utc: row.updated_at_utc,
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/cash-flows/cf_f01_202_') && m === 'DELETE') {
                    const rid = s.split('/cash-flows/')[1];
                    window.__f01.delCalls += 1;
                    window.__f01.deletedIds.add(rid);
                    window.__f01.delayNextPrimaryCashGet = true;
                    return new Response(JSON.stringify({ success: true, deleted: true, discovery_status: 'pending_reconcile' }), { status: 202, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff_f01_409_') && s.endsWith('/preview') && m === 'POST') {
                    return new Response(JSON.stringify({
                        success: true, preview_hash: 'ph_f01_409', mode: 'apply',
                        target_rows: [{ broker: 'IBKR', currency: 'CNY', before: { quantity: '500.00' }, target_quantity: '300.00' }],
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } });
                }
                if (s.includes('/effects/eff_f01_409_') && s.endsWith('/confirm') && m === 'POST') {
                    window.__f01.confirmCalls += 1;
                    window.__f01.delayNextPrimaryCashGet = true;
                    return new Response(JSON.stringify({ success: false, error_code: 'EFFECT_IN_PROGRESS', message: '正在处理中' }), { status: 409, headers: { 'Content-Type': 'application/json' } });
                }
                return window.__origFetchF01(url, opts);
            };
        })()""")

        await evaluate("document.getElementById('cash-year').dispatchEvent(new Event('change'))")
        await wait("document.querySelector('tr[data-record-id=\"cf_f01_202_done\"]') !== null")

        async def bounce_a_b_a():
            await evaluate("(() => { const s = document.getElementById('investment-account'); s.value = 'acct_secondary'; s.dispatchEvent(new Event('change')); })()")
            await wait("document.getElementById('investment-account').value === 'acct_secondary'")
            await asyncio.sleep(0.2)
            await evaluate("(() => { const s = document.getElementById('investment-account'); s.value = 'acct_primary'; s.dispatchEvent(new Event('change')); })()")
            await wait("document.getElementById('investment-account').value === 'acct_primary' && document.querySelectorAll('#cash-pending .cash-pending-bar').length >= 1")
            await asyncio.sleep(0.15)

        # Path A1: 202 pending_reconcile -> A->B->A -> recheck completes -> stale 202 refresh settles
        await evaluate("document.querySelector('tr[data-record-id=\"cf_f01_202_done\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && typeof window.__f01.releaseStaleGet === 'function'")
        await bounce_a_b_a()
        await wait("document.getElementById('cf-check-cf_f01_202_done') !== null && !document.getElementById('cf-check-cf_f01_202_done').disabled")
        await evaluate("window.__f01.recheckReturnsComp.add('cf_f01_202_done'); document.getElementById('cf-check-cf_f01_202_done').click()")
        await wait("window.__f01Label('cf_f01_202_done') === '需人工复核'")
        await evaluate("window.__f01.releaseStaleGet(); window.__f01.releaseStaleGet = null")
        await asyncio.sleep(0.25)
        assert await evaluate("window.__f01Label('cf_f01_202_done') === '需人工复核' && window.__f01.delCalls === 1") is True

        # Path A2: 202 pending_reconcile -> A->B->A -> recheck in-flight -> stale 202 refresh settles -> recheck completes
        await evaluate("document.querySelector('tr[data-record-id=\"cf_f01_202_inflight\"] button[data-action=\"delete\"]').click()")
        await wait("document.getElementById('delete-confirm-dialog').open && !document.getElementById('cash-delete-submit').disabled")
        await evaluate("document.getElementById('cash-delete-submit').click()")
        await wait("!document.getElementById('delete-confirm-dialog').open && typeof window.__f01.releaseStaleGet === 'function'")
        await bounce_a_b_a()
        await wait("document.getElementById('cf-check-cf_f01_202_inflight') !== null && !document.getElementById('cf-check-cf_f01_202_inflight').disabled")
        await evaluate("window.__f01.recheckReturnsComp.add('cf_f01_202_inflight'); window.__f01.delayNextRecheckGet = true; document.getElementById('cf-check-cf_f01_202_inflight').click()")
        await wait("typeof window.__f01.releaseRecheckGet === 'function'")
        await evaluate("window.__f01.releaseStaleGet(); window.__f01.releaseStaleGet = null")
        await asyncio.sleep(0.25)
        assert await evaluate("document.getElementById('cf-check-cf_f01_202_inflight')?.disabled === true") is True
        await evaluate("window.__f01.releaseRecheckGet(); window.__f01.releaseRecheckGet = null")
        await wait("window.__f01Label('cf_f01_202_inflight') === '需人工复核'")
        assert await evaluate("window.__f01.delCalls === 2") is True

        # Path B1: 409 protected auto-read -> A->B->A -> recheck completes -> stale 409 read settles
        await evaluate("document.querySelector('#cash-pending button[data-effect-id=\"eff_f01_409_done\"]').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("typeof window.__f01.releaseStaleGet === 'function'")
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")
        await bounce_a_b_a()
        await wait("document.getElementById('cf-check-cf_f01_409_done') !== null && !document.getElementById('cf-check-cf_f01_409_done').disabled")
        await evaluate("window.__f01.recheckReturnsComp.add('cf_f01_409_done'); document.getElementById('cf-check-cf_f01_409_done').click()")
        await wait("window.__f01Label('cf_f01_409_done') === '需人工复核'")
        await evaluate("window.__f01.releaseStaleGet(); window.__f01.releaseStaleGet = null")
        await asyncio.sleep(0.25)
        assert await evaluate("window.__f01Label('cf_f01_409_done') === '需人工复核' && window.__f01.confirmCalls === 1") is True

        # Path B2: 409 protected auto-read -> A->B->A -> recheck in-flight -> stale 409 read settles -> recheck completes
        await evaluate("document.querySelector('#cash-pending button[data-effect-id=\"eff_f01_409_inflight\"]').click()")
        await wait("document.getElementById('effect-confirm-dialog').open")
        await evaluate("document.getElementById('effect-action').value='apply_delta';document.getElementById('effect-action').dispatchEvent(new Event('change'))")
        await wait("!document.getElementById('effect-confirm').disabled")
        await evaluate("document.getElementById('effect-confirm').click()")
        await wait("typeof window.__f01.releaseStaleGet === 'function'")
        await evaluate("document.querySelector('[data-close=effect-confirm-dialog]').click()")
        await wait("!document.getElementById('effect-confirm-dialog').open")
        await bounce_a_b_a()
        await wait("document.getElementById('cf-check-cf_f01_409_inflight') !== null && !document.getElementById('cf-check-cf_f01_409_inflight').disabled")
        await evaluate("window.__f01.recheckReturnsComp.add('cf_f01_409_inflight'); window.__f01.delayNextRecheckGet = true; document.getElementById('cf-check-cf_f01_409_inflight').click()")
        await wait("typeof window.__f01.releaseRecheckGet === 'function'")
        await evaluate("window.__f01.releaseStaleGet(); window.__f01.releaseStaleGet = null")
        await asyncio.sleep(0.25)
        assert await evaluate("document.getElementById('cf-check-cf_f01_409_inflight')?.disabled === true") is True
        await evaluate("window.__f01.releaseRecheckGet(); window.__f01.releaseRecheckGet = null")
        await wait("window.__f01Label('cf_f01_409_inflight') === '需人工复核'")
        assert await evaluate("window.__f01.confirmCalls === 2") is True

        await evaluate("window.fetch = window.__origFetchF01")

    run_chrome_flow(tmp_path / 'chrome-v18-aba-stale-reads', flow, expected_network_statuses=(401, 409))


@pytest.mark.skipif(not CHROME_BINARY.is_file(), reason='Chrome unavailable')
def test_v18_initial_accounts_503_settings_retry_recovers_workspace_and_preserves_initialized_state_chrome(tmp_path):
    """Regression for combination review Finding 02: initial /api/accounts 503 never causes fake loading in Settings, retry recovers workspace honoring URL account, and already-initialized Settings retry never resets user's account or URL."""
    import asyncio

    async def flow(send, evaluate, wait):
        await send('Emulation.setDeviceMetricsOverride', {'width': 1440, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False})
        origin = await evaluate("location.origin")

        # 1. Deep-link /?account=acct_secondary#settings, 1st /api/accounts 503 -> Retry 200 -> Back to working workspace
        reg_a = await send('Page.addScriptToEvaluateOnNewDocument', {'source': """(() => {
            window.__f02Reqs = [];
            window.__f02FailCount = 1;
            const origFetch = window.fetch.bind(window);
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                window.__f02Reqs.push([m, s]);
                if (s.endsWith('/api/accounts') && m === 'GET' && window.__f02FailCount > 0) {
                    window.__f02FailCount -= 1;
                    return new Response(JSON.stringify({ error: { code: 'UPSTREAM', message: 'busy' } }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                }
                return origFetch(url, opts);
            };
        })()"""})
        await send('Page.navigate', {'url': f'{origin}/?account=acct_secondary#settings'})
        await send('Page.removeScriptToEvaluateOnNewDocument', {'identifier': reg_a['identifier']})
        await wait("document.body && document.body.dataset.page === 'workspace' && !document.getElementById('settings-view').hidden && !document.getElementById('settings-futu-notice').hidden")
        await evaluate("document.getElementById('settings-futu-retry').click()")
        await wait("document.getElementById('settings-futu-notice').hidden && document.querySelectorAll('#settings-futu-list .settings-sync-row').length === 2")
        await evaluate("document.getElementById('settings-back-btn').click()")
        await wait("!document.getElementById('overview-view').hidden && document.querySelectorAll('#kpi-grid .kpi').length === 8")
        pa = await evaluate("""({
            acct: document.getElementById('investment-account').value,
            opts: [...document.getElementById('investment-account').options].map(o => o.value),
            kpis: document.querySelectorAll('#kpi-grid .kpi').length,
            bizHidden: document.getElementById('business-notice').hidden,
            search: location.search,
            nonGet: window.__f02Reqs.filter(r => r[0] !== 'GET'),
        })""")
        assert pa['acct'] == 'acct_secondary' and len(pa['opts']) == 2 and pa['kpis'] == 8 and pa['bizHidden'] is True and 'account=acct_secondary' in pa['search'] and pa['nonGet'] == [], pa

        # 2. Initial #overview 503 -> open Settings -> shows error & retry (NOT fake '正在读取…') -> Retry 200 -> Back works
        reg_b = await send('Page.addScriptToEvaluateOnNewDocument', {'source': """(() => {
            window.__f02BReqs = [];
            window.__f02BFailCount = 1;
            const origFetch = window.fetch.bind(window);
            window.fetch = async (url, opts = {}) => {
                const s = String(url);
                const m = (opts.method || 'GET').toUpperCase();
                window.__f02BReqs.push([m, s]);
                if (s.endsWith('/api/accounts') && m === 'GET' && window.__f02BFailCount > 0) {
                    window.__f02BFailCount -= 1;
                    return new Response(JSON.stringify({ error: { code: 'UPSTREAM', message: 'busy' } }), { status: 503, headers: { 'Content-Type': 'application/json' } });
                }
                return origFetch(url, opts);
            };
        })()"""})
        await send('Page.navigate', {'url': f'{origin}/?f02b=1#overview'})
        await send('Page.removeScriptToEvaluateOnNewDocument', {'identifier': reg_b['identifier']})
        await wait("document.body && document.body.dataset.page === 'workspace' && !document.getElementById('business-notice').hidden")
        await evaluate("document.getElementById('account-menu-btn').click()")
        await wait("!document.getElementById('account-menu').hidden")
        await evaluate("document.getElementById('open-settings-btn').click()")
        await wait("!document.getElementById('settings-view').hidden")
        await asyncio.sleep(0.2)
        pb_err = await evaluate("""({
            noticeHidden: document.getElementById('settings-futu-notice').hidden,
            retryDisabled: document.getElementById('settings-futu-retry').disabled,
            listText: document.getElementById('settings-futu-list').textContent,
            visibleText: document.getElementById('settings-visible-accounts').textContent,
            acctFetches: window.__f02BReqs.filter(r => r[1].endsWith('/api/accounts')).length,
        })""")
        assert pb_err['noticeHidden'] is False and '正在读取' not in pb_err['listText'] and '正在读取' not in pb_err['visibleText'] and pb_err['retryDisabled'] is False and pb_err['acctFetches'] == 1, pb_err

        await evaluate("document.getElementById('settings-futu-retry').click()")
        await wait("document.getElementById('settings-futu-notice').hidden && document.querySelectorAll('#settings-futu-list .settings-sync-row').length === 2")
        await evaluate("document.getElementById('settings-back-btn').click()")
        await wait("!document.getElementById('overview-view').hidden && document.querySelectorAll('#kpi-grid .kpi').length === 8")
        assert await evaluate("document.getElementById('investment-account').value === 'acct_primary' && document.getElementById('business-notice').hidden") is True

        # 3. Already initialized -> switch to acct_secondary -> Settings 503 -> Retry 200 -> preserves selected account & URL without re-switching
        await evaluate("(() => { const s = document.getElementById('investment-account'); s.value = 'acct_secondary'; s.dispatchEvent(new Event('change')); })()")
        await wait("document.getElementById('investment-account').value === 'acct_secondary' && location.search.includes('account=acct_secondary') && document.querySelectorAll('#kpi-grid .kpi').length === 8")
        await evaluate("window.__f02BOverviewBefore = window.__f02BReqs.filter(r => r[1].includes('/overview')).length; window.__f02BFailCount = 1; document.getElementById('account-menu-btn').click(); document.getElementById('open-settings-btn').click()")
        await wait("!document.getElementById('settings-view').hidden && !document.getElementById('settings-futu-notice').hidden")
        await evaluate("document.getElementById('settings-futu-retry').click()")
        await wait("document.getElementById('settings-futu-notice').hidden")
        await evaluate("document.getElementById('settings-back-btn').click()")
        await wait("!document.getElementById('overview-view').hidden")
        await asyncio.sleep(0.2)
        pc = await evaluate("""({
            acct: document.getElementById('investment-account').value,
            search: location.search,
            extraOverview: window.__f02BReqs.filter(r => r[1].includes('/overview')).length - window.__f02BOverviewBefore,
            nonGet: window.__f02BReqs.filter(r => r[0] !== 'GET'),
        })""")
        assert pc['acct'] == 'acct_secondary' and 'account=acct_secondary' in pc['search'] and pc['extraOverview'] == 0 and pc['nonGet'] == [], pc

    run_chrome_flow(tmp_path / 'chrome-v18-initial-503-settings-recovery', flow, expected_network_statuses=(401, 503))
