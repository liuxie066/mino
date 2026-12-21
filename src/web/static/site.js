/* Mino Phase 1 client logic (strict CSP compliant, textContent-only DOM updates) */
(function applyInitialTheme() {
  'use strict';
  try {
    var savedTheme = window.localStorage.getItem('mino_web_theme');
    if (savedTheme === 'light' || savedTheme === 'dark') {
      document.documentElement.dataset.theme = savedTheme;
    }
  } catch (_err) {
    /* Ignore storage access restrictions */
  }
})();

document.addEventListener('DOMContentLoaded', function onReady() {
  'use strict';

  var page = document.body ? document.body.dataset.page : '';

  function getActiveTheme() {
    var explicit = document.documentElement.dataset.theme;
    if (explicit === 'light' || explicit === 'dark') {
      return explicit;
    }
    if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {
      return 'dark';
    }
    return 'light';
  }

  function readMeta(name) {
    var el = document.querySelector('meta[name="' + name + '"]');
    return el ? (el.getAttribute('content') || '') : '';
  }

  async function parseJsonSafe(response) {
    try {
      return await response.json();
    } catch (_err) {
      return null;
    }
  }

  function accessNotice(code) {
    if (code === 'FORBIDDEN_PEER') return '当前网络无法访问 Mino。';
    if (code === 'FORBIDDEN_HOST') return '请检查 Mino 的访问地址。';
    if (code === 'FORBIDDEN_ORIGIN' || code === 'CSRF_FAILED') return '请刷新页面后重试。';
    return '';
  }

  function returnToLogin(notice) {
    var target = notice === 'changed' ? '/login?password=changed' : '/login';
    try {
      window.sessionStorage.setItem('mino_login_notice', notice);
    } catch (_err) {
      // A query parameter alone must never confirm a password change.
      if (notice === 'logout-unknown') target = '/login?logout=unknown';
      if (notice === 'expired') target = '/login?login=expired';
    }
    window.location.assign(target);
  }

  if (page === 'login') {
    initLoginPage();
  } else if (page === 'workspace') {
    initWorkspaceShell();
  }

  function initLoginPage() {
    var video = document.getElementById('bg-video');
    var videoSource = document.getElementById('bg-video-source');
    var form = document.getElementById('login-form');
    var userInput = document.getElementById('username');
    var pwInput = document.getElementById('password');
    var togglePwBtn = document.getElementById('toggle-pw');
    var submitBtn = document.getElementById('submit-btn');
    var noticeArea = document.getElementById('notice-area');
    var noticeText = document.getElementById('notice-text');
    var cooldownTimer = null;

    function fallbackToPoster() {
      if (video) {
        video.classList.add('is-hidden');
        try {
          video.pause();
        } catch (_err) {
          /* Ignore media pause errors */
        }
      }
    }

    if (video) {
      video.addEventListener('error', fallbackToPoster);
    }
    if (videoSource) {
      videoSource.addEventListener('error', fallbackToPoster);
    }

    var reducedMedia = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)');
    if (reducedMedia && reducedMedia.matches) {
      fallbackToPoster();
    } else if (video) {
      try {
        var playPromise = video.play();
        if (playPromise && typeof playPromise.catch === 'function') {
          playPromise.catch(function () {
            /* Autoplay policy may block playback; poster remains visible underneath */
          });
        }
      } catch (_err) {
        fallbackToPoster();
      }
    }

    if (reducedMedia && typeof reducedMedia.addEventListener === 'function') {
      reducedMedia.addEventListener('change', function onMotionChange(ev) {
        if (ev.matches) {
          fallbackToPoster();
        } else if (video) {
          video.classList.remove('is-hidden');
          try {
            var p = video.play();
            if (p && typeof p.catch === 'function') {
              p.catch(function () {});
            }
          } catch (_err) {
            fallbackToPoster();
          }
        }
      });
    }

    function setNotice(kind, message) {
      if (!noticeArea || !noticeText) {
        return;
      }
      noticeArea.classList.remove('notice-info', 'notice-error', 'notice-warn');
      if (!kind) {
        noticeArea.hidden = true;
        noticeText.textContent = '';
        return;
      }
      noticeArea.classList.add('notice-' + kind);
      noticeText.textContent = message;
      noticeArea.hidden = false;
    }

    function clearCooldown() {
      if (cooldownTimer !== null) {
        window.clearInterval(cooldownTimer);
        cooldownTimer = null;
      }
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.textContent = '登录';
      }
    }

    function startCooldown(seconds) {
      clearCooldown();
      var remaining = Number.isFinite(seconds) && seconds > 0 ? Math.ceil(seconds) : 300;
      setNotice('warn', '登录尝试过于频繁，请稍后再试。');
      if (!submitBtn) {
        return;
      }
      submitBtn.disabled = true;
      submitBtn.textContent = remaining + ' 秒后重试';
      cooldownTimer = window.setInterval(function tick() {
        remaining -= 1;
        if (remaining <= 0) {
          clearCooldown();
          setNotice(null, '');
          return;
        }
        submitBtn.textContent = remaining + ' 秒后重试';
      }, 1000);
    }

    if (togglePwBtn && pwInput) {
      togglePwBtn.addEventListener('click', function onTogglePw() {
        var visible = pwInput.type === 'text';
        pwInput.type = visible ? 'password' : 'text';
        togglePwBtn.setAttribute('aria-pressed', visible ? 'false' : 'true');
        togglePwBtn.setAttribute('aria-label', visible ? '显示密码' : '隐藏密码');
      });
    }

    var params = new URLSearchParams(window.location.search);
    var notice = '';
    try {
      notice = window.sessionStorage.getItem('mino_login_notice');
      window.sessionStorage.removeItem('mino_login_notice');
    } catch (_err) {
      // Storage may be disabled.
    }
    if (notice === 'changed' && params.get('password') === 'changed') {
      setNotice('info', '密码已修改，请使用新密码登录。');
    } else if (notice === 'expired' || params.get('login') === 'expired') {
      setNotice('warn', '登录已过期，请重新登录。');
    } else if (notice === 'logout-unknown' || params.get('logout') === 'unknown') {
      setNotice('warn', '暂时无法确认是否已退出，请返回工作台重试。');
    }

    if (form && userInput && pwInput && submitBtn) {
      form.addEventListener('submit', async function onSubmit(ev) {
        ev.preventDefault();
        if (submitBtn.disabled) {
          return;
        }
        var username = (userInput.value || '').trim();
        var password = pwInput.value || '';
        if (!username || !password) {
          setNotice('error', '请输入用户名和密码。');
          return;
        }

        setNotice(null, '');
        submitBtn.disabled = true;
        submitBtn.textContent = '登录中…';

        try {
          var response = await window.fetch('/login', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ username: username, password: password }),
          });
          var data = await parseJsonSafe(response);

          if (response.ok) {
            pwInput.value = '';
            window.location.assign('/');
            return;
          }

          if (response.status === 429) {
            var retryHeader = response.headers.get('Retry-After');
            var retrySeconds = retryHeader ? parseInt(retryHeader, 10) : 300;
            startCooldown(retrySeconds);
            return;
          }

          submitBtn.disabled = false;
          submitBtn.textContent = '登录';
          if (response.status === 401 && data && data.error_code === 'INVALID_CREDENTIALS') {
            setNotice('error', '用户名或密码不正确。');
          } else {
            setNotice('error', accessNotice(data && data.error_code) || '暂时无法登录，请稍后重试。');
          }
        } catch (_err) {
          submitBtn.disabled = false;
          submitBtn.textContent = '登录';
          setNotice('error', '暂时无法连接，请稍后重试。');
        }
      });
    }
  }

  function initWorkspaceShell() {
    var csrfToken = readMeta('csrf-token');
    var themeBtn = document.getElementById('workspace-theme-toggle');
    var logoutBtn = document.getElementById('logout-btn');
    var openPwBtn = document.getElementById('open-password-btn');
    var pwDialog = document.getElementById('password-dialog');
    var pwCloseBtn = document.getElementById('pw-close-btn');
    var pwCancelBtn = document.getElementById('pw-cancel-btn');
    var pwForm = document.getElementById('password-form');
    var pwSubmitBtn = document.getElementById('pw-submit-btn');
    var pwNotice = document.getElementById('pw-notice');
    var pwNoticeText = document.getElementById('pw-notice-text');
    var curPwInput = document.getElementById('current-password');
    var newPwInput = document.getElementById('new-password');
    var confirmPwInput = document.getElementById('confirm-password');

    function syncThemeBtn() {
      if (!themeBtn) {
        return;
      }
      var dark = getActiveTheme() === 'dark';
      themeBtn.dataset.themeIcon = dark ? 'sun' : 'moon';
      themeBtn.querySelector('span').textContent = dark ? '浅色模式' : '深色模式';
      themeBtn.setAttribute('aria-label', '切换到' + themeBtn.textContent);
    }

    if (themeBtn) {
      themeBtn.addEventListener('click', function onToggleTheme() {
        var next = getActiveTheme() === 'dark' ? 'light' : 'dark';
        document.documentElement.dataset.theme = next;
        try {
          window.localStorage.setItem('mino_web_theme', next);
        } catch (_err) {
          /* Ignore storage write restrictions */
        }
        syncThemeBtn();
      });
      syncThemeBtn();
      window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', syncThemeBtn);
    }

    function setPwNotice(message) {
      if (!pwNotice || !pwNoticeText) {
        return;
      }
      if (!message) {
        pwNotice.hidden = true;
        pwNoticeText.textContent = '';
        return;
      }
      pwNoticeText.textContent = message;
      pwNotice.hidden = false;
    }

    function closePwDialog() {
      if (pwDialog && pwDialog.open) {
        pwDialog.close();
      }
      if (pwForm) {
        pwForm.reset();
      }
      setPwNotice('');
    }

    if (openPwBtn && pwDialog) {
      openPwBtn.addEventListener('click', function onOpenPw() {
        if (pwForm) {
          pwForm.reset();
        }
        setPwNotice('');
        if (typeof pwDialog.showModal === 'function') {
          pwDialog.showModal();
        }
        if (curPwInput) {
          curPwInput.focus();
        }
      });
    }

    if (pwCloseBtn) {
      pwCloseBtn.addEventListener('click', closePwDialog);
    }
    if (pwCancelBtn) {
      pwCancelBtn.addEventListener('click', closePwDialog);
    }

    var passwordUnknown = '暂时无法确认密码是否已修改。请尝试使用新密码登录。';

    if (pwForm && curPwInput && newPwInput && confirmPwInput && pwSubmitBtn) {
      pwForm.addEventListener('submit', async function onChangePassword(ev) {
        ev.preventDefault();
        if (pwSubmitBtn.disabled) {
          return;
        }
        var currentPassword = curPwInput.value || '';
        var newPassword = newPwInput.value || '';
        var confirmation = confirmPwInput.value || '';

        if (!currentPassword || !newPassword || !confirmation) {
          setPwNotice(!currentPassword ? '请输入当前密码。' : !newPassword ? '请输入新密码。' : '请再次输入新密码。');
          return;
        }
        if (newPassword !== confirmation) {
          setPwNotice('两次输入的新密码不一致。');
          return;
        }

        setPwNotice('');
        pwSubmitBtn.disabled = true;
        pwSubmitBtn.textContent = '保存中…';

        try {
          var response = await window.fetch('/api/password', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
              'Content-Type': 'application/json',
              'X-CSRF-Token': csrfToken,
            },
            body: JSON.stringify({
              current_password: currentPassword,
              new_password: newPassword,
              confirmation: confirmation,
            }),
          });
          var data = await parseJsonSafe(response);

          var code = data && data.error_code;
          if (response.ok && data && data.success === true) {
            returnToLogin('changed');
            return;
          }
          if (response.status === 401 && code === 'AUTH_REQUIRED') {
            returnToLogin('expired');
            return;
          }

          pwSubmitBtn.disabled = false;
          pwSubmitBtn.textContent = '保存';
          if (response.status === 401 && code === 'INVALID_CREDENTIALS') {
            setPwNotice('当前密码不正确。');
          } else if (code === 'PASSWORD_MISMATCH') {
            setPwNotice('两次输入的新密码不一致。');
          } else if (code === 'PAYLOAD_TOO_LARGE' || code === 'INVALID_REQUEST') {
            setPwNotice('请检查密码，每个密码最多可输入 1024 个字符。');
          } else {
            setPwNotice(accessNotice(code) || passwordUnknown);
          }
        } catch (_err) {
          pwSubmitBtn.disabled = false;
          pwSubmitBtn.textContent = '保存';
          setPwNotice(passwordUnknown);
        }
      });
    }

    if (logoutBtn) {
      logoutBtn.addEventListener('click', async function onLogout() {
        logoutBtn.disabled = true;
        try {
          var response = await window.fetch('/api/logout', {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
              'Content-Type': 'application/json',
              'X-CSRF-Token': csrfToken,
            },
            body: '{}',
          });
          var data = await parseJsonSafe(response);
          if (response.ok && data && data.success === true) {
            window.location.assign('/login');
            return;
          }
          if (response.status === 401 && data && data.error_code === 'AUTH_REQUIRED') {
            returnToLogin('expired');
            return;
          }
        } catch (_err) {
          // The request may have reached the server.
        }
        returnToLogin('logout-unknown');
      });
    }
  }
});

/* Business views use only same-origin GETs; authentication remains above. */
document.addEventListener('DOMContentLoaded', function () {
  'use strict';
  if (document.body.dataset.page !== 'workspace') return;
  const $ = id => document.getElementById(id);
  const registry = [{ group: '组合管理', enabled: true, views: [['overview', '总览'], ['holdings', '持仓快照'], ['cash', '现金流']] }];
  const state = { account: '', view: 'overview', range: 'ytd', metric: 'nav', merged: false, asOf: '', generation: 0, history: [], expanded: false, holdings: null };
  const labels = { equity: '股票', fund: '基金', option: '期权', cash_and_mmf: '现金及货基', pending_asset: '在途资产', other: '其他', historical_unknown: '历史分类未知' };
  const qualityLabels = { trusted: '质量正常', partial: '部分数据待核实', untrusted: '数据待核实', unavailable: '质量暂不可用' };
  function node(tag, text, cls) { const el = document.createElement(tag); if (text !== undefined) el.textContent = text; if (cls) el.className = cls; return el; }
  function svg(tag, attrs) { const el = document.createElementNS('http://www.w3.org/2000/svg', tag); Object.entries(attrs).forEach(([k,v]) => el.setAttribute(k, String(v))); return el; }
  function fmt(value, digits=2) { if (value === null || value === undefined || value === '') return '—'; return Number(value).toLocaleString('zh-CN', { maximumFractionDigits: digits, minimumFractionDigits: digits }); }
  function percent(value, ratio=true) { return value === null || value === undefined ? '—' : fmt(Number(value)*(ratio ? 100 : 1))+'%'; }
  function icon(name) {
    return $('workspace-icons').content.querySelector('[data-icon="' + name + '"]').cloneNode(true);
  }
  function showNotice(id, text) {
    const notice = $(id);
    notice.textContent = text || '';
    if (text) notice.prepend(icon('alert'));
    notice.hidden = !text;
  }
  async function api(path, generation=state.generation) {
    const response = await fetch(path, { credentials: 'same-origin' });
    if (generation !== state.generation) return null;
    if (response.status === 401) { location.assign('/login?login=expired'); return null; }
    if (!response.ok) throw new Error('数据暂时无法读取，请稍后重试。');
    const payload = await response.json();
    return generation === state.generation ? payload : null;
  }
  function path(resource, query='') { return '/api/accounts/'+encodeURIComponent(state.account)+'/'+resource+query; }
  function guarded(action) { return async () => { try { await action(); } catch (_err) { showNotice('business-notice', '数据暂时无法读取，请稍后重试。'); } }; }
  function setView(view) {
    state.view = view;
    for (const name of ['overview', 'holdings', 'cash']) $(name+'-view').hidden = name !== view;
    document.querySelectorAll('#workspace-nav button').forEach(b => { if (b.dataset.view === view) b.setAttribute('aria-current','page'); else b.removeAttribute('aria-current'); });
  }
  registry.filter(g => g.enabled).forEach(g => g.views.forEach(([view,label]) => {
    const b = node('button',label,'mino-nav-settle');
    b.prepend(icon(view === 'cash' ? 'cashflows' : view));
    b.type='button'; b.dataset.view=view; b.addEventListener('click',()=>setView(view)); $('workspace-nav').append(b);
  }));
  const navToggle = $('nav-toggle');
  navToggle.addEventListener('click', () => {
    navToggle.setAttribute('aria-expanded', String(navToggle.getAttribute('aria-expanded') !== 'true'));
  });
  $('password-dialog').addEventListener('close', () => $('account-menu-btn').focus());
  $('account-menu-btn').addEventListener('click', () => { const open = $('account-menu').hidden; $('account-menu').hidden=!open; $('account-menu-btn').setAttribute('aria-expanded',String(open)); });
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape' || document.querySelector('dialog[open]')) return;
    for (const [panel, trigger] of [['account-menu','account-menu-btn'], ['quality-popover','quality-btn']]) {
      if ($(panel).hidden) continue;
      $(panel).hidden = true;
      $(trigger).setAttribute('aria-expanded','false');
      $(trigger).focus();
    }
  });
  document.addEventListener('click', e => { if (!e.target.closest('.account-settings')) { $('account-menu').hidden=true; $('account-menu-btn').setAttribute('aria-expanded','false'); } if (!e.target.closest('.portfolio-context')) { $('quality-popover').hidden=true; $('quality-btn').setAttribute('aria-expanded','false'); } });
  function renderRefresh(sync) {
    const refresh = sync.futu_refresh || {};
    showNotice('refresh-notice', refresh.status === 'error' ? '富途最近刷新未完成，系统将自动重试。当前展示已保存的数据。' : refresh.status === 'syncing' ? '富途数据正在刷新或排队中，当前展示已保存的数据。' : '');
  }
  function renderKpis(data) {
    const nav = data.latest_nav || {}, reasons = data.metric_null_reasons || {};
    const specs = [['总资产','total_value','money'],['单位净值','nav','nav'],['当日盈亏','pnl','money'],['现金占比','cash_weight','ratio'],['本月收益','mtd_nav_change','ratio'],['今年收益','ytd_nav_change','ratio'],['累计收益','cumulative_nav_change','ratio'],['CAGR','cagr_pct','percent']];
    $('kpi-grid').replaceChildren(...specs.map(([label,key,type]) => {
      const card=node('article',undefined,'kpi'), value=nav[key];
      card.append(node('p',label,'kpi-label'),node('p',type === 'ratio' ? percent(value) : type === 'percent' ? percent(value,false) : fmt(value,type === 'nav' ? 6 : 2),'kpi-value'));
      if (value === null || value === undefined) card.append(node('p',(reasons[key] || {}).label || '暂无可靠数据','kpi-reason'));
      return card;
    }));
  }
  function allocation(id, rows, broker=false) {
    $(id).replaceChildren();
    if (!rows.length) { $(id).append(node('p','暂无可用分布数据','muted')); return; }
    for (const r of rows) {
      const line=node('div',undefined,'allocation-row'); line.append(node('span',broker ? r.broker : r.label),node('span',fmt(r.market_value_cny)+' · '+percent(r.weight)));
      const bar=svg('svg',{viewBox:'0 0 1000 5',preserveAspectRatio:'none','aria-hidden':'true'});
      bar.append(svg('rect',{x:0,y:0,width:1000,height:5,rx:2,class:'allocation-track'}));
      if (r.weight !== null) bar.append(svg('rect',{x:0,y:0,width:Math.min(1000,Math.max(0,Number(r.weight)*1000)),height:5,rx:2,class:'allocation-fill'}));
      line.append(bar); $(id).append(line);
    }
  }
  function segments(id, values, key) {
    $(id).replaceChildren(...values.map(([value,label]) => {
      const b=node('button',label); b.type='button'; b.setAttribute('aria-pressed',String(state[key]===value));
      b.addEventListener('click',guarded(async()=> { state[key]=value; segments(id,values,key); if (key==='range') await loadHistory(); else renderChart(); })); return b;
    }));
  }
  function renderChart() {
    const chart=$('nav-chart'), series=state.series || [], valid=series.filter(r => r[state.metric] !== null);
    chart.replaceChildren();
    $('chart-readout').textContent='—';
    if (!valid.length) { $('chart-note').textContent='暂无可绘制的数据，缺值不会补零。'; return; }
    const values=valid.map(r=>Number(r[state.metric])), low=Math.min(...values), high=Math.max(...values), span=high-low || Math.max(Math.abs(low)*0.01,0.01);
    const x=i=>50+i*810/Math.max(series.length-1,1), y=v=>220-(Number(v)-low)*180/span;
    for(let i=0;i<4;i++) { const yy=40+i*60; chart.append(svg('line',{x1:50,x2:860,y1:yy,y2:yy,class:'chart-grid'})); const t=svg('text',{x:5,y:yy+4,class:'chart-label'}); t.textContent=fmt(low+span*(220-yy)/180,state.metric==='nav'?3:1); chart.append(t); }
    series.forEach((r,i) => {
      if (r[state.metric] === null) return;
      const prior=series[i-1];
      if (prior && prior[state.metric] !== null) chart.append(svg('path',{d:'M '+x(i-1)+' '+y(prior[state.metric])+' L '+x(i)+' '+y(r[state.metric]),class:'chart-line'+(r.is_anomalous_gap?' chart-gap':'')}));
      if (r.is_anomalous_gap || series.length===1) chart.append(svg('circle',{cx:x(i),cy:y(r[state.metric]),r:4,class:'chart-dot'}));
      const hit=svg('rect',{x:x(i)-Math.max(8,405/series.length),y:20,width:Math.max(16,810/series.length),height:220,class:'chart-hit',tabindex:0,'aria-label':r.date+' '+fmt(r[state.metric],4)});
      const read=()=> { $('chart-readout').textContent=r.date+' · '+(state.metric==='nav' ? '净值 '+fmt(r.nav,6) : '区间收益率 '+percent(r.period_return_pct,false))+(r.is_anomalous_gap?' · 间隔包含工作日，可能休市或缺少记录':''); };
      hit.addEventListener('pointermove',read); hit.addEventListener('click',read); hit.addEventListener('focus',read); chart.append(hit);
    });
    const latest=valid[valid.length-1]; $('chart-readout').textContent=latest.date+' · '+(state.metric==='nav' ? '净值 '+fmt(latest.nav,6) : '区间收益率 '+percent(latest.period_return_pct,false));
    $('chart-note').textContent=(state.historyFallback ? '缺少上年末基准，展示全部历史。' : '')+' 周末实线连接；跨工作日间隔以虚线及空心点标记，可能为休市或缺少记录。';
  }
  async function loadHistory() {
    const data=await api(path('nav-history','?range='+state.range)); if(!data) return;
    state.series=data.series.map(r=>({...r, period_return_pct:r.period_return_pct})); state.history=data.table_rows || []; state.historyFallback=data.range_fallback_reason; renderChart(); renderHistoryTable();
  }
  function cell(row,text,title) { const td=node('td',text); if(title) td.title=title; row.append(td); return td; }
  function renderHistoryTable() {
    const body=$('history-table').tBodies[0]; body.replaceChildren();
    for(const r of state.history.slice(0,state.expanded ? undefined : 30)) {
      const tr=node('tr'); const td=cell(tr,'');
      if(r.has_holdings_snapshot) { const b=node('button',r.date,'date-link-btn'); b.type='button'; b.title='查看该日快照'; b.append(icon('arrow-right')); b.addEventListener('click',guarded(async()=> { state.asOf=r.date; $('snapshot-select').value=r.date; await loadHoldings(); $('history-dialog').close(); setView('holdings'); }));td.append(b); } else td.textContent=r.date;
      for(const key of ['total_value','nav','shares','pnl','cash_flow','mtd_nav_change','mtd_pnl','ytd_nav_change','ytd_pnl','stock_weight','cash_weight']) cell(tr,key.includes('change')||key.includes('weight')?percent(r[key]):fmt(r[key],key==='nav'?6:2),(r.metric_null_reasons[key] || {}).label);
      cell(tr,r.finality_status==='final'?'已确认':'待核实'); body.append(tr);
    }
    $('history-expand').hidden=state.history.length<=30 || state.expanded;
  }
  $('history-btn').addEventListener('click',()=> { state.expanded=false;renderHistoryTable();$('history-dialog').showModal(); });
  $('history-close').addEventListener('click',()=>$('history-dialog').close());
  $('history-expand').addEventListener('click',()=> {state.expanded=true;renderHistoryTable();});
  function decimalSum(values) {
    // Exact client subtotal of the displayed decimal strings, using scaled integers.
    if(values.some(v=>v===null || v===undefined)) return null;
    const scale=Math.max(0,...values.map(v=>(String(v).split('.')[1]||'').length));
    const sum=values.reduce((acc,v)=> { const text=String(v), negative=text.startsWith('-'), parts=text.replace(/^[+-]/,'').split('.'); const integer=BigInt(parts[0]+(parts[1]||'').padEnd(scale,'0')); return acc+(negative?-integer:integer); },0n);
    const abs=(sum<0n?-sum:sum).toString().padStart(scale+1,'0'); return (sum<0n?'-':'')+(scale?abs.slice(0,-scale)+'.'+abs.slice(-scale):abs);
  }
  function renderHoldings() {
    const data=state.holdings; if(!data) return;
    const body=$('holdings-table').tBodies[0]; body.replaceChildren();
    let rows=(state.merged?data.merged_rows:data.detail_rows).filter(r=> { const cat=['cash','mmf'].includes(r.normalized_category)?'cash_and_mmf':r.normalized_category;return (!$('category-filter').value || cat===$('category-filter').value) && (String(r.asset_name||'')+' '+r.asset_id).toLowerCase().includes($('holdings-search').value.toLowerCase()); });
    const order=['equity','fund','option','cash_and_mmf','pending_asset','other','historical_unknown'];
    for(const cat of order) {
      const group=rows.filter(r=>(['cash','mmf'].includes(r.normalized_category)?'cash_and_mmf':r.normalized_category)===cat); if(!group.length) continue;
      const heading=node('tr',undefined,'group-total'); const total=decimalSum(group.map(r=>r.market_value_cny)); const td=cell(heading,(labels[cat]||cat)+' · 小计 '+(total===null?'—（含未估值资产）':total)+' CNY'); td.colSpan=8;
      const fold = node('button', td.textContent);
      fold.type = 'button';
      fold.prepend(icon('chevron-down'));
      fold.setAttribute('aria-expanded', 'true');
      const members = [];
      fold.addEventListener('click', () => {
        const collapsed = fold.getAttribute('aria-expanded') === 'true';
        fold.dataset.collapsed = String(collapsed);
        fold.setAttribute('aria-expanded', String(!collapsed));
        for (const member of members) member.hidden = collapsed;
      });
      td.replaceChildren(fold);
      body.append(heading);
      for(const r of group) {
        const tr=node('tr');members.push(tr);const name=cell(tr,r.asset_name || r.asset_id);name.append(node('span',r.asset_id,'asset-secondary'));
        cell(tr,r.broker || (r.brokers || []).join(' / '));cell(tr,r.asset_class || '—');cell(tr,r.quantity_applicable?fmt(r.quantity,4):'—');cell(tr,r.price === null || r.price === undefined ? '—' : fmt(r.price,4)+(r.currency ? ' '+r.currency : ''));cell(tr,fmt(r.avg_cost,4));cell(tr,fmt(r.market_value_cny),r.market_value_cny===null?'尚未估值':undefined);cell(tr,percent(r.weight));body.append(tr);
      }
    }
    if(!rows.length) {const tr=node('tr');const td=cell(tr,'暂无匹配的持仓快照');td.colSpan=8;body.append(tr);}
  }
  async function loadHoldings() {
    const data=await api(path('holdings',state.asOf?'?as_of='+state.asOf:'')); if(!data) return;
    state.holdings=data;renderHoldings();
    $('holdings-context').textContent='快照 '+(data.as_of||'—')+' · 富途最近同步 '+(data.sync_status.online_sync_at_bj||'—（暂无同步记录）');
    showNotice('historical-notice',data.as_of && !data.is_latest_snapshot ? '正在回看 '+data.as_of+' 的历史快照。' : '');
    showNotice('holdings-update',data.is_latest_snapshot && data.holdings_changed_after_snapshot ? '持仓已在快照后更新；此处展示已保存的最新快照。' : '');
  }
  $('snapshot-select').addEventListener('change',guarded(async()=> {state.asOf=$('snapshot-select').value;await loadHoldings();}));
  $('latest-snapshot-btn').addEventListener('click',guarded(async()=> {state.asOf='';$('snapshot-select').selectedIndex=0;await loadHoldings();}));
  $('holdings-mode-btn').addEventListener('click',()=> {state.merged=!state.merged;$('holdings-mode-btn').textContent=state.merged?'明细视图':'合并视图';$('holdings-mode-btn').setAttribute('aria-pressed',String(state.merged));renderHoldings();});
  $('category-filter').addEventListener('change',renderHoldings);$('holdings-search').addEventListener('input',renderHoldings);
  let holdingEditing=null, holdingDeleting=null;
  function holdingBrokerHint() {
    // Immediate form feedback only; the writer enforces the shared broker policy.
    const value=$('holding-broker').value.normalize('NFKC').replace(/\s/g,'').toLowerCase();
    const hint=/^[([<{【「『《]*(?:futu|moomoo|富途)/u.test(value)?'富途同步持仓为只读，无法手工维护':'';
    $('holding-broker').setCustomValidity(hint);
  }
  $('holding-broker').addEventListener('input',holdingBrokerHint);
  function holdingFields() {
    $('holding-multiplier-field').hidden=$('holding-asset-type').value!=='option';
    $('holding-cash-note').hidden=$('holding-asset-type').value!=='cash';
  }
  async function loadManualHoldings() {
    const data=await api(path('manual-holdings','?include_zero='+$('holding-include-zero').checked));if(!data)return;
    $('holding-add-btn').disabled=data.account_status!=='active';
    $('manual-holdings-context').textContent=data.account_status!=='active'?'该账户已归档，仅可查看。':'实时持仓 · 手工更新 '+(data.manual_snapshot_at_bj||'—')+' · 同步 '+(data.online_sync_at_bj||'—');
    $('manual-broker-options').replaceChildren(...data.known_non_futu_brokers.map(v=>{const o=node('option');o.value=v;return o;}));
    const body=$('manual-holdings-table').tBodies[0];body.replaceChildren();
    for(const r of data.items) {
      const tr=node('tr');cell(tr,(r.asset_name||'—')+' / '+r.asset_id);cell(tr,r.broker);cell(tr,Array.from($('holding-asset-type').options).find(o=>o.value===r.asset_type)?.textContent||'—');cell(tr,r.quantity??'待核实');cell(tr,(r.avg_cost??'—')+' / '+r.currency);cell(tr,(r.asset_class||'—')+' / '+(r.updated_at_bj||'—'));
      const readonlyLabels={ACCOUNT_ARCHIVED:'账户归档 · 只读',RESERVED_FUTU_ASSET:'富途在途 · 只读',FUTU_SYNC:'富途同步 · 只读',FUTU_BROKER_SCOPE:'富途同步 · 只读',INVALID_BROKER_IDENTITY:'券商待核实 · 只读'};
      const status=cell(tr,'');status.append(node('span',r.editable_by_manual?'手工维护':readonlyLabels[r.readonly_reason]||'持仓待核实 · 只读','readonly-badge'));
      if (!r.editable_by_manual) status.firstChild.prepend(icon('sync-lock'));
      const actions=cell(tr,'');if(r.editable_by_manual){const group=node('div',undefined,'cash-row-actions');group.append(cashButton('编辑',()=>openHolding(r)),cashButton('删除',()=>openHoldingDelete(r),false,'btn-danger-ghost'));actions.append(group);}else actions.textContent='—';body.append(tr);
    }
  }
  function manualMode(manual) {
    $('holding-snapshot-panel').hidden=manual;$('holding-manual-panel').hidden=!manual;
    $('holding-manual-tab').setAttribute('aria-selected',String(manual));$('holding-snapshot-tab').setAttribute('aria-selected',String(!manual));
    if(manual)return loadManualHoldings();
  }
  $('holding-manual-tab').addEventListener('click',guarded(()=>manualMode(true)));
  $('holding-snapshot-tab').addEventListener('click',()=>manualMode(false));
  $('holding-include-zero').addEventListener('change',guarded(loadManualHoldings));
  function openHolding(row=null) {
    cashAccount=state.account;holdingEditing=row;
    $('holding-asset-class').querySelectorAll('[data-legacy]').forEach(o=>o.remove());$('holding-form').reset();
    const legacyClass=row?.asset_class && !Array.from($('holding-asset-class').options).some(o=>o.value===row.asset_class);
    if(legacyClass){const o=node('option',row.asset_class+'（旧值，未更改时保留）');o.value=row.asset_class;o.dataset.legacy='true';$('holding-asset-class').append(o);}
    $('holding-drawer-title').textContent=row?'编辑手工持仓':'新增手工持仓';
    for(const key of ['broker','asset_id','asset_name','asset_type','currency','quantity','avg_cost','contract_multiplier','asset_class']) if(row)$('holding-'+key.replaceAll('_','-')).value=row[key]??'';
    $('holding-asset-id').readOnly=!!row;holdingBrokerHint();holdingFields();showNotice('holding-drawer-notice',legacyClass?'该记录的资产区域为旧值；可保持不变，或选择有效区域。':'');$('holding-drawer').showModal();
  }
  $('holding-add-btn').addEventListener('click',()=>openHolding());$('holding-asset-type').addEventListener('change',holdingFields);
  async function refreshManual() {await Promise.all([loadManualHoldings(),refreshOverviewStatus(),loadHoldings()]);}
  $('holding-form').addEventListener('submit',event=>{event.preventDefault();if($('holding-save').disabled)return;cashBusy($('holding-save'),'holding-drawer-notice',async()=>{
    if($('holding-asset-id').value.trim().toUpperCase()==='CNY-FUTU-PENDING')throw new Error('富途在途资产为只读');
    const payload={};for(const key of ['broker','asset_name','asset_type','currency','quantity','avg_cost','asset_class','reason'])payload[key]=$('holding-'+key.replaceAll('_','-')).value||null;
    if(holdingEditing && $('holding-asset-class').selectedOptions[0]?.dataset.legacy)delete payload.asset_class;
    payload.contract_multiplier=$('holding-asset-type').value==='option'?$('holding-contract-multiplier').value:null;
    if(holdingEditing)payload.expected_row_version=holdingEditing.row_version;else payload.asset_id=$('holding-asset-id').value;
    await cashWrite('manual-holdings'+(holdingEditing?'/'+encodeURIComponent(holdingEditing.record_id):''),holdingEditing?'PATCH':'POST',payload);
    $('holding-drawer').close();await refreshManual();
  });});
  function openHoldingDelete(row) {
    cashAccount=state.account;holdingDeleting=row;$('delete-confirm-title').textContent='删除手工持仓';
    $('cash-delete-summary').textContent=row.asset_name+' · '+row.asset_id+' · '+row.broker;
    $('cash-delete-note').textContent='删除后将从当前持仓中永久移除该条手工记录（保留操作审计日志），不会改动历史已保存的持仓快照或历史净值；如为正常卖出清仓，建议改用“编辑”将数量设为 0。';
    showNotice('cash-delete-notice','');$('delete-confirm-dialog').showModal();
  }
  async function deleteManualHolding() {
    await cashWrite('manual-holdings/'+encodeURIComponent(holdingDeleting.record_id),'DELETE',{expected_row_version:holdingDeleting.row_version,confirm:true});
    $('delete-confirm-dialog').close();holdingDeleting=null;await refreshManual();
  }
  let cashEditing=null, cashDeleting=null, cashEffect=null, cashPreview=null, cashRequestId=null, cashAccount='';
  const createNote='保存后仅登记外部出入金流水并留存审计记录，不会自动重算历史净值，也不会直接修改对应券商的现金余额。如属生效期内的流水，将生成待确认项，需确认后才会同步现金余额或放行后续净值记录。';
  const editNote='修改流水（含备注）会生成新的待确认状态，不会自动重算历史净值，也不会立即改动现金余额；在完成确认前会暂停该账户后续正式净值写入。';
  function cashFx() { $('cash-fx-fields').hidden=$('cash-currency').value==='CNY'; }
  function cashNote() { $('cash-effect-note').textContent=(cashEditing?editNote:createNote)+($('cash-broker').value==='富途'?'富途现金余额由富途同步更新，登记现金流不会直接增减富途现金持仓。':''); }
  function openCash(direction,row=null) {
    cashAccount=state.account;cashEditing=row;cashRequestId=crypto.randomUUID?crypto.randomUUID():Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');$('cash-form').reset();
    $('cash-drawer-title').textContent=row?'编辑现金流':direction==='DEPOSIT'?'记入金':'记出金';
    $('cash-date').value=row?row.flow_date:new Intl.DateTimeFormat('en-CA',{timeZone:'Asia/Shanghai',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
    $('cash-direction').value=row?(String(row.amount).startsWith('-')?'WITHDRAW':'DEPOSIT'):direction;
    for(const [id,key] of [['broker','broker'],['currency','currency'],['rate','exchange_rate'],['remark','remark']]) if(row) $('cash-'+id).value=row[key]||'';
    $('cash-amount').value=row?String(row.amount).replace(/^-/,''):'';
    showNotice('cash-drawer-notice','');cashFx();cashNote();$('cash-drawer').showModal();
  }
  $('cash-add-deposit-btn').addEventListener('click',()=>openCash('DEPOSIT'));
  $('cash-add-withdraw-btn').addEventListener('click',()=>openCash('WITHDRAW'));
  $('cash-currency').addEventListener('change',cashFx);$('cash-broker').addEventListener('input',cashNote);
  document.querySelectorAll('[data-close]').forEach(b=>b.addEventListener('click',()=>$(b.dataset.close).close()));
  async function cashWrite(resource,method,payload) {
    if(cashAccount!==state.account) throw new Error('账户已切换，请关闭后重新打开表单');
    let response;
    try { response=await fetch(path(resource),{method,credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRF-Token':document.querySelector('meta[name="csrf-token"]').content},body:JSON.stringify(payload)}); }
    catch(_err) {throw new Error('写入服务暂不可用，请稍后重试（只读页面不受影响）');}
    let data;
    try {data=await response.json();} catch(_err) {throw new Error('写入服务暂不可用，请稍后重试（只读页面不受影响）');}
    if(!data || typeof data!=='object' || Array.isArray(data)) throw new Error('写入服务暂不可用，请稍后重试（只读页面不受影响）');
    if(response.status===401) {location.assign('/login?login=expired');throw new Error('请先登录');}
    if(!response.ok || data.success===false) throw new Error(data.message||'保存未完成，请重新核对');
    return data;
  }
  async function cashBusy(button,notice,action) {
    button.disabled=true;button.setAttribute('aria-busy','true');showNotice(notice,'');
    try { await action(); } catch(err) {showNotice(notice,err.message);}
    finally {button.disabled=false;button.removeAttribute('aria-busy');}
  }
  $('cash-form').addEventListener('submit',event=>{event.preventDefault();cashBusy($('cash-save'),'cash-drawer-notice',async()=>{
    const foreign=$('cash-currency').value!=='CNY';
    const payload={flow_date:$('cash-date').value,broker:$('cash-broker').value,direction:$('cash-direction').value,amount:$('cash-amount').value,currency:$('cash-currency').value,remark:$('cash-remark').value,
      exchange_rate:foreign?$('cash-rate').value:null,rate_source:foreign?$('cash-rate-source').value:null,exchange_rate_evidence_type:foreign?$('cash-evidence').value:null};
    if(cashEditing) payload.expected_updated_at_utc=cashEditing.updated_at_utc;else payload.client_request_id=cashRequestId;
    const result=await cashWrite('cash-flows'+(cashEditing?'/'+encodeURIComponent(cashEditing.record_id):''),cashEditing?'PATCH':'POST',payload);
    $('cash-drawer').close();cashRequestId=null;await loadCash();
    if(result.discovery_status==='pending_scan') showNotice('business-notice','已保存，待系统扫描后请在现金流页确认核对。');
  });});
  function openDelete(row) {
    holdingDeleting=null;$('delete-confirm-title').textContent='删除现金流';cashAccount=state.account;cashDeleting=row;$('cash-delete-summary').textContent=row.flow_date+' · '+row.broker+' · '+row.amount+' '+row.currency;
    const prefix='删除后将永久移除这条现金流记录（保留操作审计日志）。此操作不会自动重算历史净值，';
    $('cash-delete-note').textContent=prefix+(row.broker==='富途'?'也不会改动富途现金持仓；系统会生成待确认项，确认闭环前将暂停后续正式净值写入。':row.latest_effect?.state==='applied' && row.latest_effect?.mode==='apply'?'也不会立即回滚该券商的现金余额；系统会生成一条待确认的删除核对项，需人工确认是否冲销现金余额，确认前将暂停后续正式净值写入。':'也不会改动任何现金余额；如已生成待确认项，仍需完成一次删除确认闭环。');
    showNotice('cash-delete-notice','');$('delete-confirm-dialog').showModal();
  }
  $('cash-delete-submit').addEventListener('click',()=>cashBusy($('cash-delete-submit'),'cash-delete-notice',async()=>{
    if(holdingDeleting) {await deleteManualHolding();return;}
    const result=await cashWrite('cash-flows/'+encodeURIComponent(cashDeleting.record_id),'DELETE',{expected_updated_at_utc:cashDeleting.updated_at_utc,confirm:true});
    $('delete-confirm-dialog').close();await loadCash();
    if(result.discovery_status==='pending_scan') showNotice('business-notice','已删除台账，待系统扫描后请完成删除核对。');
  }));
  function invalidatePreview(){cashPreview=null;$('effect-confirm').disabled=true;$('effect-preview-detail').replaceChildren();}
  function openEffect(effect) {
    cashAccount=state.account;cashEffect=effect;invalidatePreview();
    $('effect-summary').textContent=(effect.deleted?'删除核对 · ':'')+(effect.operation_legs||[]).map(leg=>leg.broker+' '+leg.currency+' '+leg.delta).join('；');
    $('effect-action-label').hidden=!effect.requires_external_action;
    $('effect-record-note').hidden=effect.requires_external_action;
    $('effect-posting-fields').hidden=!effect.requires_futu_posting;
    $('effect-action').value='';$('effect-reference').value='';$('effect-posted-at').value='';showNotice('effect-notice','');$('effect-confirm-dialog').showModal();
  }
  for(const id of ['effect-action','effect-reference','effect-posted-at']) $(id).addEventListener('input',invalidatePreview);
  function effectPayload() {
    const payload={};
    if(cashEffect.requires_futu_posting) payload.futu_posting={reference:$('effect-reference').value,posted_at:$('effect-posted-at').value};
    if(cashEffect.requires_external_action) {
      if(!$('effect-action').value) throw new Error('请先选择是否按差额调整现金余额');
      payload.external_action=$('effect-action').value;
    }
    return payload;
  }
  $('effect-preview').addEventListener('click',()=>cashBusy($('effect-preview'),'effect-notice',async()=>{
    invalidatePreview();const payload=effectPayload();const result=await cashWrite('cash-flows/effects/'+encodeURIComponent(cashEffect.effect_id)+'/preview','POST',payload);
    cashPreview={payload,hash:result.preview_hash};
    const detail=$('effect-preview-detail');detail.append(node('p',result.mode==='record_only'||result.target_source==='futu_posting_record_only'?'仅登记核对，不改动现金余额':'请核对以下现金余额变化后确认'));
    for(const row of result.target_rows||[]) {
      const line = node('p',(row.target?.broker||cashEffect.broker)+' · '+(row.target?.currency||'')+'：当前 '+(row.before?.quantity||'0'));
      line.append(icon('arrow-right'), '确认后 '+row.target_quantity+'（流水差额 '+row.delta+'）');
      detail.append(line);
    }
    if(!(result.target_rows||[]).length && result.before) detail.append(node('p','当前余额：'+result.before.quantity));
    $('effect-confirm').disabled=false;
  }));
  $('effect-confirm').addEventListener('click',()=>cashBusy($('effect-confirm'),'effect-notice',async()=>{
    if(!cashPreview) throw new Error('请先预览');
    await cashWrite('cash-flows/effects/'+encodeURIComponent(cashEffect.effect_id)+'/confirm','POST',{...cashPreview.payload,preview_hash:cashPreview.hash,confirm:true});
    invalidatePreview();$('effect-confirm-dialog').close();
    await Promise.all([loadCash(),loadHoldings(),refreshOverviewStatus()]);
  }));
  function cashButton(label,action,disabled=false,cls='btn-secondary') {const b=node('button',label,cls);b.type='button';b.disabled=disabled;b.addEventListener('click',action);return b;}
  async function refreshOverviewStatus() {
    const data=await api(path('overview'));if(!data)return;
    const update=data.post_snapshot_holdings_update || {};
    showNotice('overview-update',update.detected?update.message:'');
    renderKpis(data);renderRefresh(data.sync_status);
    $('snapshot-time').textContent='快照时间 '+(data.snapshot_context.valuation_as_of_bj||'—');
    $('sync-time').textContent='富途最近同步 '+(data.sync_status.online_sync_at_bj||'—（暂无同步记录）');
  }
  async function loadCash() {
    const year=$('cash-year').value, type=$('cash-type').value;
    const query = new URLSearchParams(); if(year) query.set('year',year); if(type) query.set('flow_type',type);
    const data=await api(path('cash-flows',query.size?'?'+query.toString():'')); if(!data) return;
    const allYears=[...new Set([...(year?[Number(year)]:[]),...data.available_years])].sort((a,b)=>b-a);
    const allOption=node('option','全部年份');allOption.value='';
    $('cash-year').replaceChildren(allOption,...allYears.map(y=> {const o=node('option',String(y));o.value=String(y);return o;}));$('cash-year').value=year;
    $('cash-summary').textContent='入金 '+fmt(data.summary.total_deposit_cny)+' · 出金 '+fmt(data.summary.total_withdraw_cny)+' · 净流入 '+fmt(data.summary.net_cny)+' CNY · 待核实 '+data.summary.pending_reconcile_count+' 笔';
    $('cash-broker-options').replaceChildren(...(data.known_brokers||[]).map(v=>{const o=node('option');o.value=v;return o;}));
    const pending=$('cash-pending');pending.replaceChildren();pending.hidden=!(data.pending_effects||[]).length;
    if (!pending.hidden) {
      const heading = node('h2','待核对现金影响');
      heading.prepend(icon('alert'));
      pending.append(heading);
    }
    for(const e of data.pending_effects||[]) {const row=node('p',(e.deleted?'删除核对 · ':'')+(e.broker||'')+' · '+(e.flow_date||''));row.append(cashButton(e.can_confirm_effect?'预览并确认':'等待处理',()=>openEffect(e),!e.can_confirm_effect));pending.append(row);}
    const body=$('cash-table').tBodies[0];body.replaceChildren();
    for(const r of data.items) {const tr=node('tr');cell(tr,r.flow_date);cell(tr,r.broker);cell(tr,r.flow_type==='DEPOSIT'?'入金':r.flow_type==='WITHDRAW'?'出金':'待核实');cell(tr,fmt(r.amount)+' '+r.currency);cell(tr,fmt(r.exchange_rate,4));cell(tr,fmt(r.cny_amount));const td=cell(tr,r.remark || '—');if(r.is_pending_reconcile || (r.latest_effect && !['applied','record_only'].includes(r.latest_effect.state))){
        const badge = node('span',' 待核实','effect-badge');
        badge.prepend(icon('alert'));
        td.append(badge);
      }
      const actions=cell(tr,'');const group=node('div',undefined,'cash-row-actions');
      group.append(cashButton('编辑',()=>openCash('',r),!r.can_modify),cashButton('删除',()=>openDelete(r),!r.can_modify,'btn-danger-ghost'));
      if(!r.can_modify) for(const b of group.children) b.title=r.modify_blocked_reason==='ACCOUNT_ARCHIVED'?'该账户已归档':'现金影响正在处理中，请稍后重试';
      if(r.can_confirm_effect) group.append(cashButton('确认生效',()=>openEffect(r.latest_effect)));
      actions.append(group);body.append(tr);}
    if(!data.items.length) {const tr=node('tr');const td=cell(tr,'本年暂无匹配的现金流');td.colSpan=8;body.append(tr);}
  }
  $('cash-year').addEventListener('change',guarded(loadCash));$('cash-type').addEventListener('change',guarded(loadCash));
  let quality = null;
  $('quality-btn').addEventListener('click',()=> {const pop=$('quality-popover');pop.hidden=!pop.hidden;$('quality-btn').setAttribute('aria-expanded',String(!pop.hidden));pop.replaceChildren(node('h2','数据质量'));if(!quality)return;pop.append(node('p',qualityLabels[quality.overall_status] || '待核实'),node('p','检查时间 '+(quality.observed_at_bj||'—')));for(const d of quality.datasets||[])pop.append(node('p',({'pm.cost_basis':'成本依据','pm.nav':'净值','pm.holdings_quantity':'持仓数量','pm.cash_aggregate':'现金余额','pm.prices':'价格','pm.fx':'汇率','pm.futu_sync':'富途同步','pm.futu_snapshot':'富途快照','pm.account_mapping':'账户映射','pm.fund_mmf':'货币基金','pm.cash_like_assets':'现金类资产','pm.nav_history':'净值历史'}[d.dataset_id]||'数据检查')+' · '+(qualityLabels[d.status]||'待核实')));});
  async function switchAccount() {
    const generation=++state.generation;state.account=$('investment-account').value;manualMode(false);state.asOf='';state.range='ytd';state.metric='nav';state.merged=false;state.holdings=null;state.history=[];state.series=[];quality=null;
    $('holdings-mode-btn').textContent='合并视图';$('holdings-mode-btn').setAttribute('aria-pressed','false');$('category-filter').value='';$('holdings-search').value='';$('cash-type').value='';
    const year=new Intl.DateTimeFormat('en',{timeZone:'Asia/Shanghai',year:'numeric'}).format(new Date());const o=node('option',year);o.value=year;$('cash-year').replaceChildren(o);
    for(const id of ['account-menu','quality-popover']) $(id).hidden=true;
    $('quality-btn').setAttribute('aria-expanded','false');$('account-menu-btn').setAttribute('aria-expanded','false');
    if($('history-dialog').open)$('history-dialog').close();
    for(const id of ['kpi-grid','category-allocation','broker-allocation','nav-chart'])$(id).replaceChildren();
    $('holdings-table').tBodies[0].replaceChildren();$('cash-table').tBodies[0].replaceChildren();
    showNotice('refresh-notice','');showNotice('business-notice','');
    for(const id of ['overview-update','holdings-context','historical-notice','holdings-update','cash-summary','chart-note','chart-readout']) $(id).textContent='';
    $('snapshot-select').replaceChildren();
    $('snapshot-time').textContent='快照时间 —';$('sync-time').textContent='富途最近同步 —';$('quality-btn').textContent='质量待核实';
    if(!state.account) {showNotice('business-notice','暂无可查看的投资账户。');return;}
    segments('chart-metrics',[['nav','单位净值'],['period_return_pct','收益率']],'metric');segments('chart-ranges',[['1m','1M'],['3m','3M'],['ytd','YTD'],['1y','1Y'],['all','ALL']],'range');
    const data=await api(path('overview'),generation);if(!data)return;
    renderKpis(data);quality=data.quality_summary;
    showNotice('overview-update',(data.post_snapshot_holdings_update || {}).detected ? data.post_snapshot_holdings_update.message : '');
    $('snapshot-time').textContent='快照时间 '+(data.snapshot_context.valuation_as_of_bj||'—');$('sync-time').textContent='富途最近同步 '+(data.sync_status.online_sync_at_bj||'—（暂无同步记录）');$('quality-btn').textContent=qualityLabels[quality.overall_status] || '质量待核实';
    if (quality.overall_status !== 'trusted') $('quality-btn').prepend(icon('alert'));
    renderRefresh(data.sync_status);
    allocation('category-allocation',(data.allocation_breakdown||{}).by_category||[]);allocation('broker-allocation',(data.allocation_breakdown||{}).by_broker||[],true);
    const snapshots=await api(path('snapshots'),generation);if(!snapshots)return;
    $('snapshot-select').replaceChildren(...snapshots.snapshots.map(r=> {const opt=node('option',r.as_of);opt.value=r.as_of;return opt;}));
    await Promise.all([loadHistory(),loadHoldings(),loadCash()]);
  }
  $('investment-account').addEventListener('change',guarded(switchAccount));
  setView('overview');
  guarded(async()=> {const data=await api('/api/accounts');if(!data)return;$('investment-account').replaceChildren(...data.accounts.map(r=> {const opt=node('option',r.display_name || r.account);opt.value=r.account;return opt;}));$('investment-account').value=data.accounts.some(r=>r.account===data.default_account)?data.default_account:(data.accounts[0]||{}).account||'';await switchAccount();})();
});
