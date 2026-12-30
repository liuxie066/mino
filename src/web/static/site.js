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

(function trackInputModality() {
  'use strict';
  function setModality(mode) {
    if (document.documentElement) {
      document.documentElement.dataset.inputModality = mode;
    }
  }
  document.addEventListener('pointerdown', function () { setModality('pointer'); }, true);
  document.addEventListener('mousedown', function () { setModality('pointer'); }, true);
  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Shift' || ev.key === 'Control' || ev.key === 'Alt' || ev.key === 'Meta') return;
    setModality('keyboard');
  }, true);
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
        togglePwBtn.dataset.tip = visible ? '显示密码' : '隐藏密码';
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
    var NBSP = '\u00A0';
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

    var pcMedia = window.matchMedia ? window.matchMedia('(min-width: 900px)') : null;
    var settingsThemeBtns = Array.from(document.querySelectorAll('#settings-theme-group [data-theme-pref]'));
    var settingsPwBtn = document.getElementById('settings-change-pw-btn');
    var settingsLogoutBtn = document.getElementById('settings-logout-btn');

    function getThemePref() {
      try {
        var saved = window.localStorage.getItem('mino_web_theme');
        if (saved === 'light' || saved === 'dark') return saved;
      } catch (_err) {
        /* Ignore storage restrictions */
      }
      var explicit = document.documentElement.dataset.theme;
      if (explicit === 'light' || explicit === 'dark') return explicit;
      return 'system';
    }

    function applyThemePref(pref, notify) {
      if (pref === 'light' || pref === 'dark') {
        document.documentElement.dataset.theme = pref;
        try {
          window.localStorage.setItem('mino_web_theme', pref);
        } catch (_err) {
          /* Ignore storage write restrictions */
        }
      } else {
        delete document.documentElement.dataset.theme;
        try {
          window.localStorage.removeItem('mino_web_theme');
        } catch (_err) {
          /* Ignore storage write restrictions */
        }
      }
      syncThemeBtn();
      if (notify) {
        var msg = pref === 'dark' ? '已切换深色' : pref === 'light' ? '已切换浅色' : '已跟随系统';
        window.dispatchEvent(new CustomEvent('mino-theme-toast', { detail: { message: msg } }));
      }
    }

    function syncThemeBtn() {
      var dark = getActiveTheme() === 'dark';
      var pref = getThemePref();
      var metaTheme = document.getElementById('meta-theme-color');
      if (metaTheme) {
        metaTheme.setAttribute('content', dark ? '#090E17' : '#F2F5FA');
      }
      settingsThemeBtns.forEach(function syncSettingsTheme(btn) {
        var on = btn.dataset.themePref === pref;
        btn.setAttribute('aria-pressed', String(on));
        btn.classList.toggle('is-active', on);
      });
      if (!themeBtn) {
        return;
      }
      themeBtn.dataset.themeIcon = dark ? 'sun' : 'moon';
      themeBtn.querySelector('span').textContent = dark ? '浅色模式' : '深色模式';
      themeBtn.setAttribute('aria-label', '切换到' + themeBtn.textContent);
    }

    document.querySelectorAll('[data-pw-toggle]').forEach(function bindPwEye(btn) {
      var initInput = document.getElementById(btn.dataset.pwToggle);
      btn.classList.toggle('is-eye-off', !initInput || initInput.type === 'password');
      btn.dataset.tip = (!initInput || initInput.type === 'password') ? '显示密码' : '隐藏密码';
      btn.addEventListener('click', function onTogglePwField() {
        var input = document.getElementById(btn.dataset.pwToggle);
        if (!input) return;
        var visible = input.type === 'text';
        input.type = visible ? 'password' : 'text';
        btn.setAttribute('aria-pressed', visible ? 'false' : 'true');
        btn.classList.toggle('is-eye-off', visible);
        btn.setAttribute('aria-label', (visible ? '显示' : '隐藏') + (btn.getAttribute('aria-label') || '').replace(/^(显示|隐藏)/, ''));
        btn.dataset.tip = visible ? '显示密码' : '隐藏密码';
      });
    });

    settingsThemeBtns.forEach(function bindSettingsTheme(btn) {
      btn.addEventListener('click', function onSelectThemePref() {
        applyThemePref(btn.dataset.themePref || 'system', true);
      });
    });

    if (themeBtn) {
      themeBtn.addEventListener('click', function onToggleTheme() {
        applyThemePref(getActiveTheme() === 'dark' ? 'light' : 'dark', true);
      });
      syncThemeBtn();
      new MutationObserver(syncThemeBtn).observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] });
      window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', syncThemeBtn);
      if (pcMedia && typeof pcMedia.addEventListener === 'function') {
        pcMedia.addEventListener('change', syncThemeBtn);
      }
      window.addEventListener('resize', syncThemeBtn);
      if (typeof window.ResizeObserver === 'function') {
        new window.ResizeObserver(syncThemeBtn).observe(document.documentElement);
      }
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

    function resetPwFormState() {
      if (pwForm) {
        pwForm.reset();
        pwForm.querySelectorAll('[data-pw-toggle]').forEach(function resetEye(btn) {
          var input = document.getElementById(btn.dataset.pwToggle);
          if (input) input.type = 'password';
          btn.setAttribute('aria-pressed', 'false');
          btn.classList.add('is-eye-off');
          var label = btn.getAttribute('aria-label') || '';
          if (label) btn.setAttribute('aria-label', '显示' + label.replace(/^(显示|隐藏)/, ''));
          btn.dataset.tip = '显示密码';
        });
      }
      setPwNotice('');
    }

    function closePwDialog() {
      if (pwDialog && pwDialog.open) {
        pwDialog.close();
      } else {
        resetPwFormState();
      }
    }

    if (pwDialog) {
      var pwCloseHandled = true;
      var runPwReset = function () {
        if (pwDialog.open || pwCloseHandled) return;
        pwCloseHandled = true;
        resetPwFormState();
      };
      pwDialog.addEventListener('close', runPwReset);
      pwDialog.addEventListener('cancel', function () {
        window.setTimeout(runPwReset, 0);
      });
      pwDialog.addEventListener('pw-opened', function () {
        pwCloseHandled = false;
      });
    }

    function openPasswordDialog(returnTargetId) {
      if (!pwDialog) return;
      var acctMenu = document.getElementById('account-menu');
      var acctBtn = document.getElementById('account-menu-btn');
      var qPop = document.getElementById('quality-popover');
      if (acctMenu) acctMenu.hidden = true;
      if (acctBtn) acctBtn.setAttribute('aria-expanded', 'false');
      if (qPop && !qPop.hidden) {
        qPop.hidden = true;
        ['snapshot-time', 'quality-btn', 'quality-banner-detail'].forEach(function (id) {
          var el = document.getElementById(id);
          if (el) el.setAttribute('aria-expanded', 'false');
        });
      }
      document.querySelectorAll('.mino-select.is-dropdown-open').forEach(function (wrap) {
        wrap.classList.remove('is-dropdown-open', 'is-flip-right');
        var trig = wrap.querySelector('.mino-select-trigger');
        var menu = wrap.querySelector('.mino-select-menu');
        if (trig) trig.setAttribute('aria-expanded', 'false');
        if (menu) menu.hidden = true;
      });
      document.querySelectorAll('dialog[open]').forEach(function (other) {
        if (other !== pwDialog) {
          other.dataset.suppressFocusReturn = 'true';
          other.close();
        }
      });
      delete pwDialog.dataset.suppressFocusReturn;
      pwDialog.dataset.returnFocusId = returnTargetId || 'account-menu-btn';
      resetPwFormState();
      pwDialog.dispatchEvent(new Event('pw-opened'));
      if (typeof pwDialog.showModal === 'function') {
        pwDialog.showModal();
      }
      if (curPwInput) {
        curPwInput.focus();
      }
    }

    if (openPwBtn && pwDialog) {
      openPwBtn.addEventListener('click', function onOpenPw() {
        openPasswordDialog('account-menu-btn');
      });
    }
    if (settingsPwBtn && pwDialog) {
      settingsPwBtn.addEventListener('click', function onOpenPwFromSettings() {
        openPasswordDialog('settings-change-pw-btn');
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
            setPwNotice('请检查密码，每个密码最多可输入 1024' + NBSP + '个字符。');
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

    async function performLogout(triggerBtn) {
      if (triggerBtn) triggerBtn.disabled = true;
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
    }

    if (logoutBtn) {
      logoutBtn.addEventListener('click', function onLogout() {
        performLogout(logoutBtn);
      });
    }
    if (settingsLogoutBtn) {
      settingsLogoutBtn.addEventListener('click', function onSettingsLogout() {
        performLogout(settingsLogoutBtn);
      });
    }
  }
});

/* Mino V8 Workspace Business Client (strict CSP, textContent-only DOM updates). */
document.addEventListener('DOMContentLoaded', function () {
  'use strict';
  if (document.body.dataset.page !== 'workspace') return;
  const $ = id => document.getElementById(id);
  const NBSP = '\u00A0';

  const VIEWS = [
    ['overview', '总览', '总览', '#overview'],
    ['holdings', '持仓', '持仓', '#holdings'],
    ['cash', '现金流', '现金流', '#cashflows'],
  ];
  const state = {
    account: '',
    defaultAccount: '',
    accounts: [],
    accountsLoaded: false,
    view: 'overview',
    lastBusinessView: 'overview',
    range: 'ytd',
    customStart: '',
    customEnd: '',
    metric: 'nav',
    holdingsView: 'broker',
    asOf: '',
    generation: 0,
    overview: null,
    series: [],
    history: [],
    historyAnchor: null,
    historyFallback: null,
    historyGapExpanded: false,
    chartHoverIdx: null,
    expanded: false,
    historyAllCols: false,
    holdings: null,
    latestHoldings: null,
    manualHoldings: null,
    cashData: null,
    quality: null,
    formDirty: false,
    urlHydrated: false,
    pendingInitialYear: '',
    historySeq: 0,
    historyLoaded: false,
    holdingsSeq: 0,
    manualHoldingsSeq: 0,
    cashSeq: 0,
    overviewSeq: 0,
    navBlockerReadSeq: 0,
    navBlockersSeq: 0,
    navBlockers: null,
  };

  const CATEGORY_LABELS = {
    equity: '股票',
    fund: '基金',
    option: '期权净值',
    cash_and_mmf: '现金及货基',
    pending_asset: '在途资产',
    other: '其他',
    historical_unknown: '历史分类未知',
  };
  const ASSET_TYPE_LABELS = {
    a_stock: 'A股', hk_stock: '港股', us_stock: '美股',
    exchange_fund: '场内基金', otc_fund: '场外基金',
    fund: '基金', cn_fund: '中国基金', us_fund: '美国基金', hk_fund: '香港基金',
    cash: '现金', mmf: '货币基金', option: '期权', bond: '债券', crypto: '加密货币', other: '其他',
  };
  const QUALITY_LABELS = {
    trusted: '质量正常',
    partial: '部分数据待核实',
    untrusted: '数据待核实',
    unavailable: '数据质量暂不可用',
  };
  const DATASET_LABELS = {
    'pm.cost_basis': '成本依据',
    'pm.nav': '净值',
    'pm.holdings_quantity': '持仓数量',
    'pm.cash_aggregate': '现金余额',
    'pm.prices': '价格',
    'pm.fx': '汇率',
    'pm.futu_sync': '富途同步',
    'pm.futu_snapshot': '富途快照',
    'pm.account_mapping': '账户映射',
    'pm.fund_mmf': '货币基金',
    'pm.cash_like_assets': '现金类资产',
    'pm.nav_history': '净值历史',
  };
  const DATA_SOURCE_LABELS = {
    futu_sync: '富途自动同步',
    manual: '手工维护',
    cash_flow_effect: '现金流变动同步',
    feishu_import: '手工台账导入',
    repair: '维护修正',
    mixed: '多来源混合',
  };
  const READONLY_LABELS = {
    ACCOUNT_ARCHIVED: '账户归档',
    RESERVED_FUTU_ASSET: '富途在途',
    FUTU_SYNC: '富途同步',
    FUTU_BROKER_SCOPE: '富途同步',
    INVALID_BROKER_IDENTITY: '券商待核实',
  };

  const pcMedia = window.matchMedia('(min-width: 900px)');
  const isPcViewport = () => pcMedia.matches;
  let lastPc = isPcViewport();
  let maskSeq = 0;

  function rewriteMaskId(svgEl, desiredId) {
    const mask = svgEl && svgEl.querySelector('mask[id]');
    if (!mask) return svgEl;
    const oldId = mask.id;
    const newId = desiredId || ('v12-m-' + (++maskSeq));
    if (oldId === newId) return svgEl;
    mask.id = newId;
    svgEl.querySelectorAll('[mask]').forEach(el => {
      if (el.getAttribute('mask') === 'url(#' + oldId + ')') {
        el.setAttribute('mask', 'url(#' + newId + ')');
      }
    });
    return svgEl;
  }

  function node(tag, text, cls) {
    const el = document.createElement(tag);
    if (text !== undefined && text !== null) el.textContent = text;
    if (cls) el.className = cls;
    return el;
  }
  function svg(tag, attrs) {
    const el = document.createElementNS('http://www.w3.org/2000/svg', tag);
    Object.entries(attrs || {}).forEach(([k, v]) => el.setAttribute(k, String(v)));
    return el;
  }
  function icon(name, opts = {}) {
    const useV12 = isPcViewport() && name !== 'edit' && name !== 'trash' && name !== 'more';
    const tpl = $(useV12 ? 'workspace-icons-v12' : 'workspace-icons');
    if (!tpl) return node('span');
    let src = null;
    if (useV12 && opts.size) {
      src = tpl.content.querySelector('[data-icon="' + name + '"][data-v12-size="' + String(opts.size) + '"]');
    }
    if (!src) {
      src = tpl.content.querySelector('[data-icon="' + name + '"]');
    }
    if (!src) return node('span');
    const cloned = src.cloneNode(true);
    if (opts.size) cloned.dataset.v12Size = String(opts.size);
    if (opts.maskId) cloned.dataset.v12MaskId = String(opts.maskId);
    rewriteMaskId(cloned, opts.maskId || null);
    return cloned;
  }

  /* Lossless decimal formatting & arithmetic using BigInt */
  function parseDecimalParts(value) {
    if (value === null || value === undefined) return null;
    const text = String(value).trim();
    if (!/^[+-]?\d+(?:\.\d+)?$/.test(text)) return null;
    const negative = text.startsWith('-');
    const unsigned = text.replace(/^[+-]/, '');
    const parts = unsigned.split('.');
    return { negative, intPart: parts[0].replace(/^0+(?=\d)/, '') || '0', fracPart: parts[1] || '' };
  }
  function parseOptionalDecimal(value) {
    if (value === null || value === undefined) return null;
    if (typeof value === 'boolean') return null;
    const text = String(value).trim();
    if (!text) return null;
    return parseDecimalParts(text) ? text : null;
  }
  function decimalSub(a, b) {
    const pa = parseDecimalParts(a), pb = parseDecimalParts(b);
    if (!pa || !pb) return null;
    const scale = Math.max(pa.fracPart.length, pb.fracPart.length);
    const va = BigInt(pa.intPart + pa.fracPart.padEnd(scale, '0')) * (pa.negative ? -1n : 1n);
    const vb = BigInt(pb.intPart + pb.fracPart.padEnd(scale, '0')) * (pb.negative ? -1n : 1n);
    const diff = va - vb;
    const abs = (diff < 0n ? -diff : diff).toString().padStart(scale + 1, '0');
    return (diff < 0n ? '-' : '') + (scale ? abs.slice(0, -scale) + '.' + abs.slice(-scale) : abs);
  }
  function decimalSign(value) {
    const p = parseDecimalParts(value);
    if (!p) return 0;
    if (BigInt(p.intPart + p.fracPart) === 0n) return 0;
    return p.negative ? -1 : 1;
  }
  function decimalCompare(a, b) {
    const pa = parseDecimalParts(a), pb = parseDecimalParts(b);
    if (!pa || !pb) return 0;
    const scale = Math.max(pa.fracPart.length, pb.fracPart.length);
    const va = BigInt(pa.intPart + pa.fracPart.padEnd(scale, '0')) * (pa.negative ? -1n : 1n);
    const vb = BigInt(pb.intPart + pb.fracPart.padEnd(scale, '0')) * (pb.negative ? -1n : 1n);
    return va < vb ? -1 : va > vb ? 1 : 0;
  }
  function decimalSum(values) {
    if (!values.length || values.some(v => v === null || v === undefined || v === '')) return null;
    const parsed = values.map(parseDecimalParts);
    if (parsed.some(p => !p)) return null;
    const scale = Math.max(0, ...parsed.map(p => p.fracPart.length));
    const sum = parsed.reduce((acc, p) => {
      const integer = BigInt(p.intPart + p.fracPart.padEnd(scale, '0'));
      return acc + (p.negative ? -integer : integer);
    }, 0n);
    const abs = (sum < 0n ? -sum : sum).toString().padStart(scale + 1, '0');
    return (sum < 0n ? '-' : '') + (scale ? abs.slice(0, -scale) + '.' + abs.slice(-scale) : abs);
  }
  function fmtDecimal(value, digits = 2) {
    if (value === null || value === undefined || value === '') return '—';
    const parsed = parseDecimalParts(value);
    if (!parsed) return '—';
    let { negative, intPart, fracPart } = parsed;
    if (fracPart.length > digits) {
      const roundUp = fracPart[digits] >= '5';
      const scaled = BigInt(intPart + fracPart.slice(0, digits)) + (roundUp ? 1n : 0n);
      const raw = scaled.toString().padStart(digits + 1, '0');
      intPart = digits ? raw.slice(0, -digits) : raw;
      fracPart = digits ? raw.slice(-digits) : '';
      if (scaled === 0n) negative = false;
    } else {
      fracPart = fracPart.padEnd(digits, '0');
      if (BigInt(intPart + fracPart) === 0n) negative = false;
    }
    const grouped = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    return (negative ? '-' : '') + grouped + (digits > 0 ? '.' + fracPart : '');
  }
  function fmtQuantity(value) {
    if (value === null || value === undefined || value === '') return '—';
    const parsed = parseDecimalParts(value);
    if (!parsed) return '—';
    const trimmedFrac = parsed.fracPart.replace(/0+$/, '');
    const digits = Math.min(trimmedFrac.length, 4);
    return fmtDecimal(value, digits);
  }
  function fmtPrice(value, assetType) {
    if (value === null || value === undefined || value === '') return '—';
    const parsed = parseDecimalParts(value);
    if (!parsed) return '—';
    const trimmedFrac = parsed.fracPart.replace(/0+$/, '');
    const isFund = ['fund', 'exchange_fund', 'otc_fund', 'cn_fund', 'us_fund', 'hk_fund', 'mmf'].includes(assetType);
    const digits = trimmedFrac.length > 2 ? Math.min(trimmedFrac.length, 4) : (isFund && trimmedFrac.length > 2 ? 4 : 2);
    return fmtDecimal(value, digits);
  }
  function fmtCny(value, signed = false) {
    if (value === null || value === undefined || value === '') return '—';
    const formatted = fmtDecimal(value, 2);
    if (formatted === '—') return '—';
    const roundedSign = decimalSign(formatted.replace(/,/g, ''));
    const absText = formatted.replace(/^[+-]/, '');
    if (roundedSign < 0) return '-¥' + absText;
    if (signed && roundedSign > 0) return '+¥' + absText;
    return '¥' + absText;
  }
  function appendHeroCny(el, value, signed = false) {
    el.replaceChildren();
    if (value === null || value === undefined || value === '') {
      el.textContent = '—';
      el.classList.add('is-empty');
      return;
    }
    const formatted = fmtDecimal(value, 2);
    if (formatted === '—') {
      el.textContent = '—';
      el.classList.add('is-empty');
      return;
    }
    const roundedSign = decimalSign(formatted.replace(/,/g, ''));
    const absText = formatted.replace(/^[+-]/, '');
    const [whole, decPart] = absText.split('.');
    const prefix = roundedSign < 0 ? '-' : (signed && roundedSign > 0 ? '+' : '');
    if (prefix) el.append(document.createTextNode(prefix));
    el.append(node('span', '¥', 'num-ccy'), document.createTextNode(whole));
    if (decPart !== undefined) el.append(node('span', '.' + decPart, 'num-dec'));
  }
  function fmtPercentDecimal(value, ratio = true, digits = 2) {
    if (value === null || value === undefined || value === '') return '—';
    const parsed = parseDecimalParts(value);
    if (!parsed) return '—';
    let target = (parsed.negative ? '-' : '') + parsed.intPart + (parsed.fracPart ? '.' + parsed.fracPart : '');
    if (ratio) {
      const shiftedFrac = parsed.fracPart.padEnd(2, '0');
      const shiftedInt = (parsed.intPart + shiftedFrac.slice(0, 2)).replace(/^0+(?=\d)/, '') || '0';
      const rest = shiftedFrac.slice(2);
      target = (parsed.negative ? '-' : '') + shiftedInt + (rest ? '.' + rest : '');
    }
    return fmtDecimal(target, digits) + '%';
  }
  function fmtSignedPercent(value, ratio = true, digits = 2) {
    const text = fmtPercentDecimal(value, ratio, digits);
    if (text === '—') return '—';
    const numeric = text.replace(/%$/, '').replace(/,/g, '');
    const roundedSign = decimalSign(numeric);
    const stripped = text.replace(/^[+-]+/, '');
    if (roundedSign > 0) return '+' + stripped;
    if (roundedSign < 0) return '-' + stripped;
    return stripped;
  }
  function signClass(value) {
    const s = decimalSign(value);
    return s > 0 ? ' is-pos' : s < 0 ? ' is-neg' : '';
  }
  function signClassForText(text) {
    if (!text || text === '—') return '';
    if (text.startsWith('+')) return ' is-pos';
    if (text.startsWith('-')) return ' is-neg';
    return '';
  }
  function formatBjTime(text) {
    return text ? String(text).replace(/ BJ$/, ' 北京时间') : '';
  }
  function appendPhrasedText(el, text) {
    const phrases = ['工作日是否休市尚未核实', '可能休市或缺少记录'];
    for (const phrase of phrases) {
      const idx = String(text || '').indexOf(phrase);
      if (idx !== -1) {
        const before = text.slice(0, idx), after = text.slice(idx + phrase.length);
        if (before) el.append(document.createTextNode(before));
        el.append(node('span', phrase, 'nowrap-phrase'));
        if (after) el.append(document.createTextNode(after));
        return;
      }
    }
    el.textContent = text || '';
  }
  function syncModalStatusRow(which) {
    const row = $(which + '-status-row');
    if (!row) return;
    const notice = $(which === 'delete' ? 'cash-delete-notice' : 'effect-notice');
    const retry = $(which + '-retry');
    row.hidden = (!notice || notice.hidden) && (!retry || retry.hidden);
  }
  function setModalRetry(which, label, mode = '') {
    const btn = $(which + '-retry');
    if (!btn) return;
    btn.disabled = false;
    if (!label) {
      btn.hidden = true;
      if (which === 'delete') btn.dataset.mode = '';
      syncModalStatusRow(which);
      return;
    }
    btn.textContent = label;
    if (which === 'delete') btn.dataset.mode = mode || 'preview';
    btn.hidden = false;
    syncModalStatusRow(which);
  }
  function showNotice(id, text, opts = {}) {
    const notice = $(id);
    if (!notice) return;
    if (id === 'refresh-notice') {
      const msg = text || '';
      const wantLink = Boolean(msg && opts && opts.settingsLink);
      if (notice.dataset.message !== msg || notice.dataset.settingsLink !== String(wantLink)) {
        notice.dataset.message = msg;
        notice.dataset.settingsLink = String(wantLink);
        if (!msg) {
          notice.textContent = '';
        } else {
          notice.replaceChildren(icon('alert', { size: 16 }), node('span', msg, 'notice-msg'));
          if (wantLink) {
            const btn = node('button', '查看同步', 'notice-inline-link');
            btn.type = 'button';
            btn.id = 'refresh-go-settings';
            btn.append(icon('chevron-right'));
            btn.addEventListener('click', () => {
              setView('settings');
              if ($('workspace-main')) $('workspace-main').focus({ preventScroll: true });
            });
            notice.append(btn);
          }
        }
      }
      notice.hidden = !msg || state.view === 'settings';
      return;
    }
    notice.textContent = text || '';
    notice.classList.toggle('is-muted', Boolean(opts && opts.muted));
    if (text && id !== 'cash-delete-notice' && id !== 'effect-notice') {
      notice.prepend(icon('alert', { size: 16 }));
    }
    notice.hidden = !text;
    if (id === 'cash-delete-notice') syncModalStatusRow('delete');
    else if (id === 'effect-notice') syncModalStatusRow('effect');
  }

  /* P2-9 / V18: Lightweight Non-Intrusive Toast (~2.6s terminal success, never steals focus) */
  function clearToasts() {
    const host = $('mino-toast-host');
    if (host) host.replaceChildren();
  }
  function showToast(message, kind = 'info', durationMs = 2600, ownerAccount = state.account, group = '') {
    const host = $('mino-toast-host');
    if (!host || !message) return;
    if (ownerAccount && ownerAccount !== state.account) return;
    if (group) {
      host.querySelectorAll('[data-toast-group="' + group + '"]').forEach(el => el.remove());
    }
    while (host.children.length >= 3) host.firstElementChild.remove();
    const toast = node('div', message, 'mino-toast' + (kind === 'warn' ? ' is-warn' : ''));
    if (ownerAccount) toast.dataset.account = ownerAccount;
    if (group) toast.dataset.toastGroup = group;
    host.append(toast);
    requestAnimationFrame(() => toast.classList.add('is-visible'));
    window.setTimeout(() => {
      toast.classList.remove('is-visible');
      window.setTimeout(() => toast.remove(), 220);
    }, durationMs);
  }
  window.addEventListener('mino-theme-toast', e => {
    const msg = e && e.detail && e.detail.message;
    if (msg) showToast(msg, 'info', 2200, '', 'theme');
  });

  /* P2-9: Equal-Height Independent-Class Skeletons (zero stale business DOM, zero fake .kpi / .chart-hit / <tr>) */
  function renderOverviewSkeletons() {
    const kpiHost = $('kpi-grid');
    if (kpiHost) {
      kpiHost.setAttribute('aria-busy', 'true');
      kpiHost.replaceChildren(...Array.from({ length: 8 }, (_, idx) => {
        const box = node('div', undefined, 'kpi-skeleton');
        box.setAttribute('aria-hidden', 'true');
        box.append(
          node('span', undefined, 'skeleton-bar is-sm'),
          node('span', undefined, 'skeleton-bar ' + (idx === 0 ? 'is-hero' : 'is-lg')),
          node('span', undefined, 'skeleton-bar is-md')
        );
        return box;
      }));
    }
    const chartWrap = $('chart-svg-wrap');
    const navChart = $('nav-chart');
    if (navChart) {
      navChart.replaceChildren();
      navChart.hidden = true;
    }
    if (chartWrap) {
      chartWrap.setAttribute('aria-busy', 'true');
      if (!chartWrap.querySelector('.chart-skeleton')) {
        const sk = node('div', undefined, 'chart-skeleton');
        sk.setAttribute('aria-hidden', 'true');
        chartWrap.append(sk);
      }
    }
    for (const id of ['category-allocation', 'holdings-allocation']) {
      const host = $(id);
      if (!host) continue;
      host.setAttribute('aria-busy', 'true');
      const wrap = node('div', undefined, 'alloc-skeleton');
      wrap.setAttribute('aria-hidden', 'true');
      for (let i = 0; i < 4; i++) {
        const row = node('div', undefined, 'alloc-skeleton-row');
        row.append(
          node('span', undefined, 'skeleton-bar is-md'),
          node('span', undefined, 'skeleton-bar is-sm'),
          node('span', undefined, 'skeleton-bar is-md')
        );
        wrap.append(row);
      }
      host.replaceChildren(wrap);
    }
  }
  function clearChartSkeleton() {
    const chartWrap = $('chart-svg-wrap');
    const navChart = $('nav-chart');
    if (chartWrap) {
      chartWrap.removeAttribute('aria-busy');
      const sk = chartWrap.querySelector('.chart-skeleton');
      if (sk) sk.remove();
    }
    if (navChart) navChart.hidden = false;
  }
  function renderCashSummarySkeleton() {
    const host = $('cash-summary');
    if (!host) return;
    host.setAttribute('aria-busy', 'true');
    host.replaceChildren(...Array.from({ length: 4 }, (_, idx) => {
      const box = node('div', undefined, 'cash-stat-skeleton');
      box.setAttribute('aria-hidden', 'true');
      box.append(
        node('span', undefined, 'skeleton-bar is-sm'),
        node('span', undefined, 'skeleton-bar ' + (idx === 0 ? 'is-hero' : 'is-lg')),
        node('span', undefined, 'skeleton-bar is-md')
      );
      return box;
    }));
  }
  function setTableSkeleton(skeletonId, cardId, show) {
    const sk = $(skeletonId);
    const card = $(cardId);
    if (card) {
      if (show) card.setAttribute('aria-busy', 'true');
      else card.removeAttribute('aria-busy');
    }
    if (!sk) return;
    if (show && !sk.childElementCount) {
      for (let i = 0; i < 5; i++) {
        const row = node('div', undefined, 'table-skeleton-row');
        row.append(
          node('span', undefined, 'skeleton-bar is-lg'),
          node('span', undefined, 'skeleton-bar is-sm'),
          node('span', undefined, 'skeleton-bar is-md'),
          node('span', undefined, 'skeleton-bar is-sm'),
          node('span', undefined, 'skeleton-bar is-md')
        );
        sk.append(row);
      }
    }
    sk.hidden = !show;
  }
  function clearOverviewOnlySkeletons() {
    const kpiHost = $('kpi-grid');
    if (kpiHost && kpiHost.querySelector('.kpi-skeleton')) {
      kpiHost.removeAttribute('aria-busy');
      kpiHost.replaceChildren();
    }
    for (const id of ['category-allocation', 'holdings-allocation']) {
      const host = $(id);
      if (host && host.querySelector('.alloc-skeleton')) {
        host.removeAttribute('aria-busy');
        host.replaceChildren();
      }
    }
  }
  function finalizeOverviewFailure(reqGen, ovSeq, err) {
    if (reqGen !== state.generation || ovSeq !== state.overviewSeq) return false;
    clearOverviewOnlySkeletons();
    if (!state.overview) {
      showNotice('business-notice', (err && err.message) || '总览指标暂不可用，请稍后刷新重试。');
    }
    return true;
  }
  function clearAllSkeletons() {
    clearOverviewOnlySkeletons();
    clearChartSkeleton();
    const cashSum = $('cash-summary');
    if (cashSum && cashSum.querySelector('.cash-stat-skeleton')) {
      cashSum.removeAttribute('aria-busy');
      cashSum.replaceChildren();
    }
    setTableSkeleton('holdings-table-skeleton', 'holdings-table-card', false);
    setTableSkeleton('cash-table-skeleton', 'cash-table-card', false);
  }

  /* P1-1: Unified Lightweight Custom Downward-Expanding Dropdown */
  const customSelectRegistry = new Map();
  function closeAllCustomSelects(exceptSelect = null) {
    for (const [sel, apiObj] of customSelectRegistry.entries()) {
      if (sel !== exceptSelect) apiObj.close(false);
    }
  }
  function syncCustomSelect(selectEl) {
    const entry = selectEl && customSelectRegistry.get(selectEl);
    if (entry) entry.sync();
  }
  function initCustomSelect(selectEl, opts = {}) {
    if (!selectEl || customSelectRegistry.has(selectEl)) return;
    const wrapper = selectEl.parentElement;
    if (!wrapper) return;
    const variant = opts.variant || 'filter';
    const align = opts.align || 'left';
    wrapper.classList.add('mino-select');
    wrapper.dataset.variant = variant;
    wrapper.dataset.align = align;

    selectEl.classList.add('mino-select-native');
    selectEl.hidden = true;
    selectEl.setAttribute('aria-hidden', 'true');
    selectEl.tabIndex = -1;

    const existingSvgs = [...wrapper.children].filter(el => el.tagName && el.tagName.toLowerCase() === 'svg');
    const chevronSvg = existingSvgs.find(el => el.dataset.icon === 'chevron-down') || null;
    const leadingSvg = existingSvgs.find(el => el !== chevronSvg) || null;

    const trigger = node('button', undefined, 'mino-select-trigger');
    trigger.type = 'button';
    trigger.id = selectEl.id + '-trigger';
    trigger.setAttribute('aria-haspopup', 'listbox');
    trigger.setAttribute('aria-expanded', 'false');
    trigger.setAttribute('aria-controls', selectEl.id + '-listbox');
    const ariaLabel = selectEl.getAttribute('aria-label') || '';
    if (ariaLabel) trigger.setAttribute('aria-label', ariaLabel);

    const valueSpan = node('span', '', 'mino-select-value');
    if (leadingSvg) trigger.append(leadingSvg);
    trigger.append(valueSpan);
    if (chevronSvg) trigger.append(chevronSvg);

    const menu = node('div', undefined, 'mino-select-menu');
    menu.id = selectEl.id + '-listbox';
    menu.setAttribute('role', 'listbox');
    if (ariaLabel) menu.setAttribute('aria-label', ariaLabel);
    menu.hidden = true;

    wrapper.append(trigger, menu);

    function getOptionButtons() {
      return [...menu.querySelectorAll('.mino-select-option:not([disabled])')];
    }
    function close(restoreFocus = false) {
      if (menu.hidden) return;
      menu.hidden = true;
      wrapper.classList.remove('is-dropdown-open', 'is-flip-right');
      trigger.setAttribute('aria-expanded', 'false');
      if (restoreFocus && trigger.isConnected) {
        trigger.focus({ preventScroll: true });
      }
    }
    function open(focusMode = 'auto', initialFocus = 'selected') {
      if (selectEl.disabled || !selectEl.options.length) return;
      closeAllCustomSelects(selectEl);
      $('account-menu').hidden = true;
      $('account-menu-btn').setAttribute('aria-expanded', 'false');
      closeQualityPopover(false);

      wrapper.classList.remove('is-flip-right');
      menu.hidden = false;
      if (align !== 'right') {
        const trigRect = trigger.getBoundingClientRect();
        const menuW = menu.offsetWidth;
        if (trigRect.left + menuW > window.innerWidth - 12) {
          wrapper.classList.add('is-flip-right');
        }
      }
      wrapper.classList.add('is-dropdown-open');
      trigger.setAttribute('aria-expanded', 'true');

      const btns = getOptionButtons();
      const selectedBtn = btns.find(b => b.getAttribute('aria-selected') === 'true') || btns[0] || null;
      if (selectedBtn && typeof selectedBtn.scrollIntoView === 'function') {
        selectedBtn.scrollIntoView({ block: 'nearest' });
      }
      const useKeyboardFocus = focusMode === 'keyboard' || document.documentElement.dataset.inputModality === 'keyboard';
      if (useKeyboardFocus && btns.length) {
        const targetBtn = initialFocus === 'first' ? btns[0] : initialFocus === 'last' ? btns[btns.length - 1] : selectedBtn;
        if (targetBtn) targetBtn.focus({ preventScroll: true });
      }
    }
    function commitValue(val) {
      const changed = selectEl.value !== val;
      selectEl.value = val;
      close(true);
      sync();
      if (changed) {
        selectEl.dispatchEvent(new Event('change', { bubbles: true }));
      }
    }
    function sync() {
      const wasOpen = !menu.hidden;
      const focusWasInMenu = wasOpen && menu.contains(document.activeElement);
      if (wasOpen) close(focusWasInMenu);
      trigger.disabled = Boolean(selectEl.disabled);
      const optsList = Array.from(selectEl.options);
      const selectedOpt = optsList.find(o => o.value === selectEl.value) || optsList[0] || null;
      valueSpan.textContent = selectedOpt ? selectedOpt.textContent : '';
      menu.replaceChildren(...optsList.map(opt => {
        const btn = node('button', undefined, 'mino-select-option');
        btn.type = 'button';
        btn.setAttribute('role', 'option');
        btn.dataset.value = opt.value;
        btn.setAttribute('aria-selected', String(selectedOpt ? opt.value === selectedOpt.value : false));
        btn.disabled = Boolean(opt.disabled);
        btn.tabIndex = -1;
        btn.append(node('span', opt.textContent, 'mino-select-opt-label'));
        btn.addEventListener('click', () => commitValue(opt.value));
        return btn;
      }));
    }

    trigger.addEventListener('click', () => {
      if (menu.hidden) open('pointer');
      else close(false);
    });
    trigger.addEventListener('keydown', e => {
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        open('keyboard', 'selected');
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        open('keyboard', 'last');
      } else if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        if (menu.hidden) open('keyboard', 'selected');
        else close(true);
      } else if (e.key === 'Escape' && !menu.hidden) {
        e.preventDefault();
        e.stopPropagation();
        close(true);
      }
    });
    menu.addEventListener('keydown', e => {
      const btns = getOptionButtons();
      if (!btns.length) return;
      const curIdx = btns.indexOf(document.activeElement);
      if (e.key === 'ArrowDown') {
        e.preventDefault();
        const next = btns[(curIdx + 1) % btns.length];
        next.focus({ preventScroll: true });
        next.scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'ArrowUp') {
        e.preventDefault();
        const prev = btns[(curIdx <= 0 ? btns.length : curIdx) - 1];
        prev.focus({ preventScroll: true });
        prev.scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'Home') {
        e.preventDefault();
        btns[0].focus({ preventScroll: true });
        btns[0].scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'End') {
        e.preventDefault();
        const last = btns[btns.length - 1];
        last.focus({ preventScroll: true });
        last.scrollIntoView({ block: 'nearest' });
      } else if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        const active = curIdx >= 0 ? btns[curIdx] : btns[0];
        if (active) commitValue(active.dataset.value);
      } else if (e.key === 'Escape') {
        e.preventDefault();
        e.stopPropagation();
        close(true);
      } else if (e.key === 'Tab') {
        close(false);
      }
    });

    new MutationObserver(sync).observe(selectEl, { childList: true, attributes: true, attributeFilter: ['disabled'] });
    selectEl.addEventListener('change', sync);
    customSelectRegistry.set(selectEl, { sync, open, close, trigger, menu, wrapper });
    sync();
  }

  /* Focus trap, anti-stacking & scroll/focus restoration for all native dialogs */
  const dialogMeta = new WeakMap();
  function focusableIn(root) {
    return [...root.querySelectorAll('button:not([disabled]), [href], input:not([disabled]):not([type="hidden"]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])')]
      .filter(el => !el.hidden && !el.closest('[hidden]') && el.getClientRects().length > 0);
  }
  function closeModal(dialog) {
    if (!dialog) return;
    if (dialog.open) dialog.close();
    if (typeof dialog._handleClosed === 'function') dialog._handleClosed();
  }
  function openModal(dialog, triggerEl, scrollEl, focusTarget = null) {
    closeAllCustomSelects();
    $('account-menu').hidden = true;
    $('account-menu-btn').setAttribute('aria-expanded', 'false');
    closeQualityPopover(false);
    document.querySelectorAll('dialog[open]').forEach(other => {
      if (other !== dialog) {
        other.dataset.suppressFocusReturn = 'true';
        other.close();
      }
    });
    delete dialog.dataset.suppressFocusReturn;
    const main = document.querySelector('.business-main');
    const actualTrigger = triggerEl || document.activeElement;
    dialogMeta.set(dialog, {
      account: state.account,
      trigger: actualTrigger,
      triggerSnap: describeFocusTrigger(actualTrigger),
      winY: window.scrollY,
      mainTop: main ? main.scrollTop : 0,
      scrollEl: scrollEl || null,
      scrollLeft: scrollEl ? scrollEl.scrollLeft : 0,
      closeHandled: false,
    });
    if (!dialog.dataset.trapBound) {
      dialog.dataset.trapBound = 'true';
      dialog.addEventListener('keydown', e => {
        if (e.key !== 'Tab' || !dialog.open) return;
        const items = focusableIn(dialog);
        if (!items.length) return;
        const first = items[0], last = items[items.length - 1];
        if (e.shiftKey && (!items.includes(document.activeElement) || document.activeElement === first)) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && (document.activeElement === last || !dialog.contains(document.activeElement))) {
          e.preventDefault();
          first.focus();
        }
      });
      const handleDialogClosed = () => {
        if (dialog.open) return;
        const meta = dialogMeta.get(dialog);
        if (meta && meta.closeHandled) return;
        if (meta) meta.closeHandled = true;
        state.formDirty = false;
        if (dialog.dataset.suppressFocusReturn === 'true') {
          delete dialog.dataset.suppressFocusReturn;
          return;
        }
        if (!meta) return;
        if (meta.account && meta.account !== state.account) return;
        const m = document.querySelector('.business-main');
        if (m) m.scrollTop = meta.mainTop;
        window.scrollTo(0, meta.winY);
        if (meta.scrollEl && meta.scrollEl.isConnected) meta.scrollEl.scrollLeft = meta.scrollLeft;
        if (meta.trigger && meta.trigger.isConnected && !meta.trigger.disabled && !meta.trigger.closest('[hidden]') && typeof meta.trigger.focus === 'function') {
          meta.trigger.focus({ preventScroll: true });
        } else if (meta.triggerSnap) {
          restoreModalTriggerFocus(meta.triggerSnap);
        }
      };
      dialog._handleClosed = handleDialogClosed;
      dialog.addEventListener('close', handleDialogClosed);
      dialog.addEventListener('cancel', e => {
        if (e.defaultPrevented) return;
        e.preventDefault();
        dialog.close();
        handleDialogClosed();
      });
    }
    dialog.showModal();
    if (focusTarget && focusTarget.isConnected && typeof focusTarget.focus === 'function') {
      focusTarget.focus({ preventScroll: true });
    }
  }
  window.addEventListener('beforeunload', e => {
    if (state.formDirty && document.querySelector('dialog[open]')) {
      e.preventDefault();
      e.returnValue = '';
    }
  });

  async function api(url, generation = state.generation) {
    const response = await fetch(url, { credentials: 'same-origin' });
    if (generation !== state.generation) return null;
    if (response.status === 401) { location.assign('/login?login=expired'); return null; }
    if (!response.ok) throw new Error('数据暂时无法读取，请稍后重试。');
    const payload = await response.json();
    return generation === state.generation ? payload : null;
  }
  function path(resource, query = '') {
    return '/api/accounts/' + encodeURIComponent(state.account) + '/' + resource + query;
  }
  function guarded(action) {
    return async () => {
      try { await action(); } catch (_err) { showNotice('business-notice', '数据暂时无法读取，请稍后重试。'); }
    };
  }

  /* Navigation & P1-7 URL Query/Hash Synchronization */
  function isValidIsoDate(text) {
    if (!/^\d{4}-\d{2}-\d{2}$/.test(String(text || ''))) return false;
    const [y, m, d] = String(text).split('-').map(Number);
    if (y < 1 || y > 9999 || m < 1 || m > 12 || d < 1 || d > 31) return false;
    const dt = new Date(Date.UTC(y, m - 1, d));
    return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
  }
  function viewFromHash() {
    const h = (window.location.hash || '').split('?')[0].toLowerCase();
    if (h === '#holdings') return 'holdings';
    if (h === '#cashflows' || h === '#cash') return 'cash';
    if (h === '#settings') return 'settings';
    return 'overview';
  }
  function readInitialUrlState() {
    const rawHash = window.location.hash || '';
    const hashQueryIdx = rawHash.indexOf('?');
    const hashParams = hashQueryIdx >= 0 ? new URLSearchParams(rawHash.slice(hashQueryIdx + 1)) : new URLSearchParams();
    const searchParams = new URLSearchParams(window.location.search || '');
    const get = key => (searchParams.has(key) ? searchParams.get(key) : hashParams.get(key)) || '';
    return {
      account: get('account').trim(),
      metric: get('metric').trim(),
      range: get('range').trim(),
      start: get('start').trim(),
      end: get('end').trim(),
      asOf: get('as_of').trim(),
      view: get('view').trim(),
      q: get('q').trim().slice(0, 120),
      zero: get('zero').trim() === '1',
      year: get('year').trim(),
      dir: get('dir').trim(),
    };
  }
  let searchUrlTimer = null;
  function buildAccountHref(hash) {
    if (state.account && state.defaultAccount && state.account !== state.defaultAccount) {
      return window.location.pathname + '?account=' + encodeURIComponent(state.account) + hash;
    }
    return hash;
  }
  function syncNavLinkHrefs() {
    document.querySelectorAll('#workspace-nav a.nav-item').forEach(a => {
      const spec = VIEWS.find(v => v[0] === a.dataset.view);
      if (spec) a.href = buildAccountHref(spec[3]);
    });
    const homeLink = $('brand-home-link');
    if (homeLink) homeLink.href = buildAccountHref('#overview');
    const allocLink = $('alloc-go-holdings');
    if (allocLink) allocLink.href = buildAccountHref('#holdings');
  }
  function syncUrlState(flushSearch = false) {
    if (flushSearch && searchUrlTimer) {
      clearTimeout(searchUrlTimer);
      searchUrlTimer = null;
    }
    syncNavLinkHrefs();
    if (!state.urlHydrated) return;
    const spec = state.view === 'settings'
      ? ['settings', '设置', '设置', '#settings']
      : (VIEWS.find(v => v[0] === state.view) || VIEWS[0]);
    const params = new URLSearchParams();
    if (state.account && state.defaultAccount && state.account !== state.defaultAccount) {
      params.set('account', state.account);
    }
    if (state.view === 'overview') {
      if (state.metric && state.metric !== 'nav') params.set('metric', state.metric);
      if (state.range && state.range !== 'ytd') {
        params.set('range', state.range);
        if (state.range === 'custom' && state.customStart && state.customEnd) {
          params.set('start', state.customStart);
          params.set('end', state.customEnd);
        }
      }
    } else if (state.view === 'holdings') {
      if (state.asOf) params.set('as_of', state.asOf);
      if (state.holdingsView && state.holdingsView !== 'broker') params.set('view', state.holdingsView);
      const q = ($('holdings-search') ? $('holdings-search').value : '').trim().slice(0, 120);
      if (q) params.set('q', q);
      if (!state.asOf && $('holding-include-zero') && $('holding-include-zero').checked) params.set('zero', '1');
    } else if (state.view === 'cash') {
      const y = state.cashData ? ((state.cashAppliedFilter && state.cashAppliedFilter.year) || '') : ($('cash-year') ? $('cash-year').value : '');
      const d = state.cashData ? ((state.cashAppliedFilter && state.cashAppliedFilter.type) || '') : ($('cash-type') ? $('cash-type').value : '');
      if (y) params.set('year', y);
      if (d) params.set('dir', d);
    }
    const qs = params.toString();
    const nextUrl = window.location.pathname + (qs ? '?' + qs : '') + spec[3];
    const curUrl = window.location.pathname + window.location.search + window.location.hash;
    if (nextUrl !== curUrl) {
      try { window.history.replaceState(null, '', nextUrl); } catch (_e) { /* ignore */ }
    }
  }
  function scheduleSearchUrlSync() {
    if (searchUrlTimer) clearTimeout(searchUrlTimer);
    searchUrlTimer = window.setTimeout(() => {
      searchUrlTimer = null;
      syncUrlState();
    }, 150);
  }
  function describeFutuSyncAccount(accountItem) {
    const sync = (accountItem && accountItem.sync_status) || {};
    const refresh = sync.futu_refresh || {};
    const listener = sync.futu_listener || {};
    const activeListener = listener.mode === 'active' && Boolean(listener.enabled);
    const formattedSync = formatBjTime(sync.online_sync_at_bj);
    const hasSyncTime = Boolean(sync.online_sync_at_bj && formattedSync);
    const syncTime = hasSyncTime ? formattedSync : '—';
    if (activeListener && listener.blocked) {
      return { status: '同步异常', detail: '成交监听受阻，仍有旧刷新待处理', warn: true, syncTime };
    }
    if (activeListener && listener.has_error) {
      return { status: '同步异常', detail: '成交监听暂不可用，系统将自动重试', warn: true, syncTime };
    }
    if (activeListener && listener.available === false) {
      return { status: '监听状态不可用', detail: '未能读取成交监听状态', warn: true, syncTime };
    }
    if (refresh.status === 'error' || refresh.has_error) {
      const reason = (refresh.latest_error && refresh.latest_error.reason_summary) || '最近一次刷新未完成，系统将自动重试';
      return { status: '同步异常', detail: reason, warn: true, syncTime };
    }
    if (refresh.status === 'syncing') {
      return { status: '同步中', detail: '', warn: false, syncTime };
    }
    if (refresh.status === 'ok' && refresh.available === true) {
      return { status: hasSyncTime ? '最近一次同步正常' : '未见同步异常', detail: '', warn: false, syncTime };
    }
    return { status: '状态不可用', detail: '', warn: false, syncTime };
  }

  let settingsFutuError = false;
  function setSettingsFutuNotice(hasError) {
    settingsFutuError = Boolean(hasError);
    const bar = $('settings-futu-notice');
    const txt = $('settings-futu-notice-text');
    if (!bar || !txt) return;
    if (!settingsFutuError) {
      txt.textContent = '';
      bar.hidden = true;
      return;
    }
    txt.textContent = state.accountsLoaded
      ? '未能刷新最新同步状态，当前展示上次读取结果。'
      : '暂时无法读取账户与同步状态。';
    bar.hidden = false;
  }

  function renderSettingsView() {
    const futuHost = $('settings-futu-list');
    const visibleEl = $('settings-visible-accounts');
    const list = Array.isArray(state.accounts) ? state.accounts : [];
    if (visibleEl) {
      if (!state.accountsLoaded && !list.length) {
        visibleEl.textContent = settingsFutuError ? '—' : '正在读取…';
      } else {
        visibleEl.textContent = list.length
          ? list.map(a => a.display_name || a.account_id || a.account || '').filter(Boolean).join('、')
          : '暂无可见投资账户';
      }
    }
    if (!futuHost) return;
    futuHost.replaceChildren();
    if (!list.length) {
      if (!state.accountsLoaded && settingsFutuError) return;
      const emptyRow = node('div', undefined, 'setting-row');
      emptyRow.append(node('span', state.accountsLoaded ? '暂无可见投资账户' : '正在读取…', 'setting-row-desc'));
      futuHost.append(emptyRow);
      return;
    }
    for (const acct of list) {
      const row = node('div', undefined, 'setting-row settings-sync-row');
      const info = node('div', undefined, 'setting-row-info');
      const name = acct.display_name || acct.account_id || acct.account || '—';
      const titleEl = node('div', name, 'setting-row-title');
      titleEl.setAttribute('translate', 'no');
      info.append(titleEl);
      const idText = acct.account_id || acct.account || '';
      if (idText && idText !== name) {
        const subId = node('div', idText, 'setting-row-desc');
        subId.setAttribute('translate', 'no');
        info.append(subId);
      }
      const syncInfo = describeFutuSyncAccount(acct);
      const statusWrap = node('div', undefined, 'settings-sync-meta');
      statusWrap.append(node('span', syncInfo.status, 'settings-sync-status' + (syncInfo.warn ? ' is-warn' : '')));
      statusWrap.append(node('span', '上次同步 ' + syncInfo.syncTime, 'settings-sync-time'));
      if (syncInfo.detail) {
        statusWrap.append(node('span', syncInfo.detail, 'settings-sync-detail'));
      }
      row.append(info, statusWrap);
      futuHost.append(row);
    }
  }

  let settingsLoadSeq = 0;
  let accountsBootstrapped = false;
  async function loadSettingsAccounts() {
    renderSettingsView();
    const seq = ++settingsLoadSeq;
    const retryBtn = $('settings-futu-retry');
    if (retryBtn) retryBtn.disabled = true;
    let data;
    try {
      data = await api('/api/accounts');
    } catch (_err) {
      if (seq !== settingsLoadSeq) return;
      setSettingsFutuNotice(true);
      if (state.view === 'settings') renderSettingsView();
      return;
    } finally {
      if (seq === settingsLoadSeq && retryBtn) retryBtn.disabled = false;
    }
    if (!data || seq !== settingsLoadSeq) return;
    if (state.view !== 'settings' && accountsBootstrapped) return;
    const bootPromise = applyAccountsPayload(data);
    if (bootPromise) void guarded(() => bootPromise)();
  }

  function setView(view, updateHash = true) {
    if (typeof handlePcBreakpointChange === 'function') handlePcBreakpointChange();
    const isSettings = view === 'settings';
    const spec = isSettings
      ? ['settings', '设置', '设置', '#settings']
      : (VIEWS.find(v => v[0] === view) || VIEWS[0]);
    if (!isSettings) state.lastBusinessView = spec[0];
    state.view = spec[0];
    for (const name of ['overview', 'holdings', 'cash', 'settings']) {
      const el = $(name + '-view');
      if (el) el.hidden = name !== state.view;
    }
    $('workspace-title').textContent = spec[2];
    document.querySelectorAll('#workspace-nav .nav-item').forEach(a => {
      if (a.dataset.view === state.view) a.setAttribute('aria-current', 'page');
      else a.removeAttribute('aria-current');
    });
    const settingsBtn = $('open-settings-btn');
    if (settingsBtn) {
      if (isSettings) settingsBtn.setAttribute('aria-current', 'page');
      else settingsBtn.removeAttribute('aria-current');
    }
    const qualityAnchor = document.querySelector('.quality-anchor');
    if (qualityAnchor) qualityAnchor.hidden = isSettings;
    const acctWrap = $('account-select-wrap');
    if (acctWrap) acctWrap.hidden = isSettings;
    const backBtn = $('settings-back-btn');
    if (backBtn) backBtn.hidden = !isSettings;
    const refreshNotice = $('refresh-notice');
    if (refreshNotice) {
      refreshNotice.hidden = isSettings || !refreshNotice.dataset.message;
    }
    if (isSettings) {
      closeQualityPopover(false);
      closeAllCustomSelects();
      $('quality-banner').hidden = true;
      $('quality-btn').hidden = true;
      if ($('quality-meta-sep')) $('quality-meta-sep').hidden = true;
      if (state.accountsLoaded) loadSettingsAccounts();
      else renderSettingsView();
    }
    if (updateHash) {
      if (state.urlHydrated) {
        syncUrlState(true);
      } else if (window.location.hash !== spec[3]) {
        try { window.history.replaceState(null, '', window.location.pathname + window.location.search + spec[3]); } catch (_e) { /* ignore */ }
      }
    }
    if (!isSettings) {
      renderHeaderContext();
      renderQualityChrome();
      if (state.view === 'cash') syncCashBlockerAction();
    }
    if (state.view === 'holdings' && (state.holdings || state.manualHoldings)) renderHoldings();
    if (state.view === 'overview' && state.series.length) renderChart();
  }

  VIEWS.forEach(([view, label, _title, hash]) => {
    const a = node('a', undefined, 'nav-item mino-nav-settle');
    a.href = hash;
    a.dataset.view = view;
    a.dataset.tip = label;
    a.dataset.tipScope = 'rail';
    a.setAttribute('aria-label', label);
    const navIconName = view === 'cash' ? 'cashflows' : view;
    const navMaskId = view === 'overview' ? 'v12-ov-1' : view === 'holdings' ? 'v12-ho-1' : undefined;
    a.append(icon(navIconName, navMaskId ? { maskId: navMaskId } : {}), node('span', label, 'nav-text'));
    a.addEventListener('click', e => {
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
      e.preventDefault();
      setView(view);
    });
    $('workspace-nav').append(a);
  });
  $('brand-home-link').addEventListener('click', e => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
    e.preventDefault();
    setView('overview');
  });
  window.addEventListener('hashchange', () => setView(viewFromHash(), false));
  $('overview-go-holdings').addEventListener('click', () => setView('holdings'));
  $('alloc-go-holdings').addEventListener('click', e => {
    if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey || e.button !== 0) return;
    e.preventDefault();
    setView('holdings');
  });
  $('overview-go-cash').addEventListener('click', () => setView('cash'));
  if ($('overview-go-history')) {
    $('overview-go-history').addEventListener('click', guarded(async () => {
      state.expanded = false;
      state.historyAllCols = false;
      if (!state.historyLoaded || !state.navCoverage) {
        await loadHistory({ range: state.range, customStart: state.customStart, customEnd: state.customEnd, preserveDraft: true });
      }
      renderHistoryTable();
      openModal($('history-dialog'), $('overview-go-history'), null, $('history-title'));
      if (historyTableWrap) historyTableWrap.scrollLeft = 0;
      const gapEl = $('history-gap-banner');
      if (gapEl && !gapEl.hidden) gapEl.scrollIntoView({ block: 'nearest' });
    }));
  }
  if ($('open-settings-btn')) {
    $('open-settings-btn').addEventListener('click', () => {
      $('account-menu').hidden = true;
      $('account-menu-btn').setAttribute('aria-expanded', 'false');
      setView('settings');
      if ($('workspace-main')) $('workspace-main').focus({ preventScroll: true });
    });
  }
  if ($('settings-back-btn')) {
    $('settings-back-btn').addEventListener('click', () => {
      setView(state.lastBusinessView || 'overview');
      if ($('workspace-main')) $('workspace-main').focus({ preventScroll: true });
    });
  }
  if ($('settings-futu-retry')) {
    $('settings-futu-retry').addEventListener('click', () => {
      loadSettingsAccounts();
    });
  }
  function prefersReducedMotion() {
    return Boolean(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function findCashBlockerTarget() {
    const candidates = [
      '#cash-pending:not([hidden]) .cash-pending-bar:not([hidden]) button:not([disabled])',
      '#cash-receipt-feed:not([hidden]) .cf-fb-check:not([disabled])',
      '#cash-table tbody .cf-fb-check:not([disabled])',
      '#cash-table tbody .row-act.is-primary:not([disabled])',
      '#cash-hidden-tasks-btn:not([disabled])',
      '#cash-nav-blocker[data-single-effect-id]:not([hidden]) #cash-blocker-focus:not([disabled])',
    ];
    for (const sel of candidates) {
      const btns = document.querySelectorAll(sel);
      for (const btn of btns) {
        if (!btn.hidden && btn.getClientRects().length > 0) return btn;
      }
    }
    return null;
  }

  function focusCashBlockerTarget() {
    const btn = findCashBlockerTarget();
    if (!btn) return false;
    const container = btn.closest('.cash-pending-bar, .alert-bar, .cf-fb-mini, tr, .cash-stat') || btn;
    container.scrollIntoView({ behavior: (isPcViewport() && prefersReducedMotion()) ? 'auto' : 'smooth', block: 'nearest' });
    btn.focus({ preventScroll: true });
    return true;
  }

  function syncCashBlockerAction() {
    const focusBtn = $('cash-blocker-focus');
    if (!focusBtn) return;
    const bar = $('cash-nav-blocker');
    if (!bar || bar.hidden) {
      focusBtn.hidden = true;
      return;
    }
    if (bar.dataset.singleEffectId) {
      focusBtn.hidden = false;
      return;
    }
    focusBtn.hidden = !findCashBlockerTarget();
  }

  function activateCashBlockerAction() {
    const bar = $('cash-nav-blocker');
    const singleId = bar && bar.dataset.singleEffectId;
    if (singleId) {
      const pendingList = (state.cashData && state.cashData.pending_effects) || [];
      const eff = pendingList.find(e => String(e.effect_id) === singleId && e.can_confirm_effect);
      if (eff) {
        openEffect(eff, $('cash-blocker-focus'));
        return;
      }
    }
    focusCashBlockerTarget();
  }

  $('cash-blocker-focus').addEventListener('keydown', e => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    e.preventDefault();
    activateCashBlockerAction();
  });
  $('cash-blocker-focus').addEventListener('click', () => {
    activateCashBlockerAction();
  });

  /* Account menu & popovers keyboard/click-outside */
  const pwDialogEl = $('password-dialog');
  let pwFocusCloseHandled = true;
  const handlePwDialogCloseFocus = () => {
    if (pwDialogEl.open || pwFocusCloseHandled) return;
    pwFocusCloseHandled = true;
    if (pwDialogEl.dataset.suppressFocusReturn === 'true') {
      delete pwDialogEl.dataset.suppressFocusReturn;
      return;
    }
    const targetId = pwDialogEl.dataset.returnFocusId || 'account-menu-btn';
    const target = $(targetId) || $('account-menu-btn');
    if (target && target.isConnected && !target.hidden) target.focus({ preventScroll: true });
  };
  pwDialogEl.addEventListener('pw-opened', () => { pwFocusCloseHandled = false; });
  pwDialogEl.addEventListener('close', handlePwDialogCloseFocus);
  pwDialogEl.addEventListener('cancel', () => { window.setTimeout(handlePwDialogCloseFocus, 0); });
  $('password-dialog').addEventListener('keydown', e => {
    const pwDialog = $('password-dialog');
    if (e.key !== 'Tab' || !pwDialog.open) return;
    const items = focusableIn(pwDialog);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (e.shiftKey && (!items.includes(document.activeElement) || document.activeElement === first)) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && (document.activeElement === last || !pwDialog.contains(document.activeElement))) {
      e.preventDefault();
      first.focus();
    }
  });
  $('account-menu-btn').addEventListener('click', () => {
    const open = $('account-menu').hidden;
    if (open) {
      closeAllCustomSelects();
      closeQualityPopover(false);
    }
    $('account-menu').hidden = !open;
    $('account-menu-btn').setAttribute('aria-expanded', String(open));
    if (open) {
      if (document.documentElement.dataset.inputModality === 'keyboard') {
        const first = $('account-menu').querySelector('button');
        if (first) first.focus({ preventScroll: true });
      } else {
        $('account-menu').focus({ preventScroll: true });
      }
    }
  });
  $('account-menu').addEventListener('keydown', e => {
    if (e.key !== 'Tab' || $('account-menu').hidden) return;
    const items = focusableIn($('account-menu'));
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (document.activeElement === $('account-menu')) {
      e.preventDefault();
      (e.shiftKey ? last : first).focus({ preventScroll: true });
    } else if (e.shiftKey && document.activeElement === first) {
      e.preventDefault();
      last.focus();
    } else if (!e.shiftKey && document.activeElement === last) {
      e.preventDefault();
      first.focus();
    }
  });

  let lastQualityTrigger = null;
  function closeQualityPopover(restoreFocus = false) {
    const pop = $('quality-popover');
    if (pop.hidden) return;
    pop.hidden = true;
    $('snapshot-time').setAttribute('aria-expanded', 'false');
    $('quality-btn').setAttribute('aria-expanded', 'false');
    $('quality-banner-detail').setAttribute('aria-expanded', 'false');
    if (restoreFocus && lastQualityTrigger && lastQualityTrigger.isConnected) {
      lastQualityTrigger.focus({ preventScroll: true });
    }
  }
  function buildQualityPopoverFooter(status) {
    if (!isPcViewport()) return null;
    const pendingEffects = (state.cashData && state.cashData.pending_effects) || [];
    const confirmableDelete = pendingEffects.find(e => e.deleted && e.can_confirm_effect);
    const confirmableAny = pendingEffects.find(e => e.can_confirm_effect);
    const foot = node('div', undefined, 'quality-pop-foot');
    if (state.view === 'cash' && confirmableDelete) {
      const link = node('button', undefined, 'quality-pop-link');
      link.type = 'button';
      link.append(node('span', '前往删除核对'), icon('chevron-right'));
      link.addEventListener('click', () => {
        closeQualityPopover(false);
        const barBtn = [...document.querySelectorAll('#cash-pending button[data-effect-id]')]
          .find(b => b.dataset.effectId === confirmableDelete.effect_id && !b.disabled && b.getClientRects().length > 0);
        const visibleReturn = barBtn
          || (!$('quality-btn').hidden && $('quality-btn').getClientRects().length > 0 ? $('quality-btn') : $('snapshot-time'));
        openEffect(confirmableDelete, visibleReturn);
      });
      foot.append(link);
      return foot;
    }
    if (state.view === 'cash' && confirmableAny) {
      const link = node('button', undefined, 'quality-pop-link');
      link.type = 'button';
      link.append(node('span', '查看待办核对'), icon('chevron-right'));
      link.addEventListener('click', () => {
        closeQualityPopover(false);
        focusCashBlockerTarget();
      });
      foot.append(link);
      return foot;
    }
    if (status !== 'trusted') {
      const link = node('button', undefined, 'quality-pop-link');
      link.type = 'button';
      link.append(node('span', '前往持仓核对'), icon('chevron-right'));
      link.addEventListener('click', () => {
        closeQualityPopover(false);
        setView('holdings');
      });
      foot.append(link);
      return foot;
    }
    return null;
  }
  function syncOpenQualityPopoverFooter() {
    const pop = $('quality-popover');
    if (!pop || pop.hidden) return;
    const existingFoot = pop.querySelector('.quality-pop-foot');
    const focusWasInFoot = Boolean(existingFoot && existingFoot.contains(document.activeElement));
    if (existingFoot) existingFoot.remove();
    const status = (state.quality && state.quality.overall_status) || 'unavailable';
    const foot = buildQualityPopoverFooter(status);
    if (foot) {
      pop.append(foot);
      if (focusWasInFoot) {
        const nextBtn = foot.querySelector('button');
        if (nextBtn) nextBtn.focus({ preventScroll: true });
      }
    } else if (focusWasInFoot) {
      pop.focus({ preventScroll: true });
    }
  }
  function hasFutuRefreshTimeout(refresh) {
    if (!refresh) return false;
    const le = refresh.latest_error || {};
    const raw = [
      refresh.error_code, refresh.code, refresh.error, refresh.message, refresh.reason,
      le.reason_summary, le.error_code, le.code, le.error, le.message,
    ]
      .filter(Boolean)
      .join(' ')
      .toLowerCase();
    return raw.includes('timeout') || raw.includes('timed_out') || raw.includes('timed out') || raw.includes('超时');
  }

  function openQualityPopover(trigger) {
    const pop = $('quality-popover');
    const willOpen = pop.hidden;
    if (!willOpen) {
      closeQualityPopover(false);
      return;
    }
    lastQualityTrigger = trigger;
    closeAllCustomSelects();
    $('account-menu').hidden = true;
    $('account-menu-btn').setAttribute('aria-expanded', 'false');
    pop.replaceChildren();
    const head = node('div', undefined, 'quality-pop-head');
    const q = state.quality || {};
    const status = q.overall_status || 'unavailable';
    if (status !== 'trusted') head.append(icon('alert', { size: 16 }));
    head.append(node('span', '数据质量'));
    pop.append(head);

    const ctx = (state.overview && state.overview.snapshot_context) || {};
    const nav = (state.overview && state.overview.latest_nav) || {};
    const syncStatus = (state.overview && state.overview.sync_status) || {};
    const refresh = syncStatus.futu_refresh || {};
    const hasSavedSync = Boolean(syncStatus.online_sync_at_bj);
    const syncBj = formatBjTime(syncStatus.online_sync_at_bj) || '暂无同步记录';
    const valBj = formatBjTime(ctx.valuation_as_of_bj) || '—';
    const finalityText = ctx.finality_status === 'final' ? '已定稿' : ctx.nav_date ? '待核实' : '—';
    const blockers = state.navBlockers || (state.overview && state.overview.nav_blockers) || null;
    const totalBlockers = Number((blockers && blockers.total_blocker_count) || 0);
    const effCount = Number((blockers && blockers.pending_effect_count) || 0);
    const fxCount = Number((blockers && blockers.pending_fx_count) || 0);
    const fxGapCount = Number((blockers && blockers.fx_gap_count) || 0);
    const navPaused = Boolean(blockers && blockers.nav_paused && totalBlockers > 0);
    const nonTrusted = (q.datasets || []).filter(d => d.status !== 'trusted');
    const hasFutuRefreshErr = refresh.status === 'error';
    const futuErrLabel = hasFutuRefreshTimeout(refresh) ? '刷新超时' : '刷新未完成';
    const list = node('div', undefined, 'kv-list');
    const addKv = (label, val, warn = false) => {
      const row = node('div', undefined, 'kv-row');
      row.append(node('span', label, 'kv-label'), node('span', val, 'kv-value' + (warn ? ' is-warn' : '')));
      list.append(row);
    };
    addKv('净值', ctx.nav_date ? ctx.nav_date + ' · ' + finalityText : '—');
    addKv('估值时间', valBj);
    if (hasFutuRefreshErr) {
      addKv('富途同步', futuErrLabel + ' · 系统将自动重试', true);
      if (hasSavedSync) addKv('最近同步', syncBj);
    } else {
      addKv('富途同步', syncBj);
    }
    if (!blockers) {
      addKv('现金流', '状态待核实', true);
    } else if (navPaused) {
      let cashStatusText = '';
      if (fxCount === 0 && fxGapCount === 0 && effCount > 0) {
        cashStatusText = effCount + '笔待核实 · 写入暂停';
      } else if (state.cashData) {
        const pendingMeta = computeAccountPendingSummary(state.cashData, blockers);
        if (!pendingMeta.overlapUncertain && !pendingMeta.effectsUnavailable && !pendingMeta.hasRefreshStale && pendingMeta.totalAccountPending > 0 && fxGapCount === 0) {
          cashStatusText = pendingMeta.totalAccountPending + '笔待核实 · 写入暂停';
        } else {
          cashStatusText = totalBlockers + '项待核实 · 写入暂停';
        }
      } else {
        cashStatusText = totalBlockers + '项待核实 · 写入暂停';
      }
      addKv('现金流', cashStatusText, true);
    } else if (blockers.effects_available === false) {
      addKv('现金流', '状态待核实', true);
    } else {
      addKv('现金流', '无待核实 · 写入正常');
    }
    const pendingVal = nav.pending_asset_value;
    if (pendingVal != null && decimalSign(pendingVal) !== 0) {
      addKv('在途', fmtCny(pendingVal, false) + ' · 不计入可用现金');
    }
    addKv('当前状态', QUALITY_LABELS[status] || '待核实', status !== 'trusted');
    const extraNonTrusted = nonTrusted.filter(d => !(hasFutuRefreshErr && d.dataset_id === 'pm.futu_sync'));
    if (extraNonTrusted.length) {
      for (const d of extraNonTrusted.slice(0, 6)) {
        addKv(DATASET_LABELS[d.dataset_id] || '数据检查', QUALITY_LABELS[d.status] || '待核实', true);
      }
    } else if (!hasFutuRefreshErr && (q.datasets || []).length) {
      addKv('检查明细', '全部 ' + q.datasets.length + NBSP + '项检查正常');
    }
    pop.append(list);
    const foot = buildQualityPopoverFooter(status);
    if (foot) pop.append(foot);
    pop.hidden = false;
    $('snapshot-time').setAttribute('aria-expanded', String(trigger === $('snapshot-time')));
    $('quality-btn').setAttribute('aria-expanded', String(trigger === $('quality-btn')));
    $('quality-banner-detail').setAttribute('aria-expanded', String(trigger === $('quality-banner-detail')));
    pop.setAttribute('tabindex', '-1');
    pop.focus({ preventScroll: true });
  }
  $('snapshot-time').addEventListener('click', () => openQualityPopover($('snapshot-time')));
  $('quality-btn').addEventListener('click', () => openQualityPopover($('quality-btn')));
  $('quality-banner-detail').addEventListener('click', () => openQualityPopover($('quality-banner-detail')));
  $('quality-banner').addEventListener('click', e => {
    if (!isPcViewport() || e.target.closest('button, a')) return;
    openQualityPopover($('quality-banner-detail'));
  });

  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape' || document.querySelector('dialog[open]')) return;
    let handled = false;
    if (document.querySelector('.mino-select.is-dropdown-open')) {
      closeAllCustomSelects();
      handled = true;
    }
    if (!$('account-menu').hidden) {
      $('account-menu').hidden = true;
      $('account-menu-btn').setAttribute('aria-expanded', 'false');
      $('account-menu-btn').focus({ preventScroll: true });
      handled = true;
    }
    if (!$('quality-popover').hidden) {
      closeQualityPopover(true);
      handled = true;
    }
    if (handled) e.preventDefault();
  });
  document.addEventListener('click', e => {
    if (!e.target.closest('.mino-select')) {
      closeAllCustomSelects();
    }
    if (!e.target.closest('.account-settings')) {
      $('account-menu').hidden = true;
      $('account-menu-btn').setAttribute('aria-expanded', 'false');
    }
    if (!e.target.closest('.portfolio-context')) {
      closeQualityPopover(false);
    }
  });

  function renderHeaderContext() {
    const ctx = (state.overview && state.overview.snapshot_context) || {};
    const finality = ctx.finality_status === 'final' ? '已定稿' : ctx.nav_date ? '待核实' : '';
    if (state.view === 'holdings') {
      $('snapshot-time').textContent = ctx.nav_date ? '最新定稿 ' + ctx.nav_date : '最新定稿 —';
    } else {
      $('snapshot-time').textContent = ctx.nav_date ? ctx.nav_date + (finality ? ' · ' + finality : '') : '净值日期 —';
    }
    const syncBj = formatBjTime((state.overview && state.overview.sync_status || {}).online_sync_at_bj);
    $('sync-time').textContent = '富途最近同步 ' + (syncBj || '暂无同步记录');
  }

  function renderQualityChrome() {
    const q = state.quality;
    const banner = $('quality-banner');
    const inlineBtn = $('quality-btn');
    const sep = $('quality-meta-sep');
    banner.classList.toggle('is-clickable', isPcViewport());
    if (state.view === 'settings' || !q || q.overall_status === 'trusted') {
      banner.hidden = true;
      inlineBtn.hidden = true;
      if (sep) sep.hidden = true;
      return;
    }
    const nonTrusted = (q.datasets || []).filter(d => d.status !== 'trusted');
    const detailNames = nonTrusted.slice(0, 3).map(d => DATASET_LABELS[d.dataset_id] || '数据检查').join('、');
    const summaryText = (QUALITY_LABELS[q.overall_status] || '数据质量待核实') + (detailNames ? ' · 涉及 ' + detailNames : '');
    if (state.view === 'cash') {
      // Cash Flows: place global quality indicator on header left, keeping delete-reconcile banner prominent
      banner.hidden = true;
      $('quality-btn-text').textContent = '质量提示';
      inlineBtn.hidden = false;
      if (sep) sep.hidden = !isPcViewport();
    } else {
      inlineBtn.hidden = true;
      if (sep) sep.hidden = true;
      $('quality-banner-text').textContent = summaryText;
      banner.hidden = false;
    }
  }

  function brokerShortName(broker) {
    const raw = String(broker || '').trim();
    if (raw === '富途证券' || raw === '富途') return '富途';
    return raw;
  }

  function isEffectPreviewBlocked(e) {
    return Boolean(e && (e.outcome_detail === 'preview_blocked' || (e.state === 'blocked' && e.outcome_kind === 'failed')));
  }

  function formatPendingShortTitle(e) {
    const dir = e.flow_type === 'DEPOSIT' ? '入金' : e.flow_type === 'WITHDRAW' ? '出金' : '现金流';
    const bShort = brokerShortName(e.broker || '');
    const core = bShort ? (bShort + dir) : ('外部' + dir);
    if (e.deleted) {
      return isEffectPreviewBlocked(e)
        ? ('删除核对 · 预览受阻 · 需重新核对 · ' + core)
        : ('删除核对 · ' + core + '待核实');
    }
    if (isEffectPreviewBlocked(e)) {
      return '预览受阻 · 需重新核对 · ' + core;
    }
    return core + '待核实';
  }

  function getSinglePlanBEffect(blockers) {
    if (!blockers || blockers.effects_available === false) return null;
    if (state.cashData && state.cashData.effects_available === false) return null;
    const total = Number(blockers.total_blocker_count || 0);
    const paused = Boolean(blockers.nav_paused && total > 0);
    const effCount = Number(blockers.pending_effect_count || 0);
    const fxCount = Number(blockers.pending_fx_count || 0);
    const fxGapCount = Number(blockers.fx_gap_count || 0);
    if (!paused || total !== 1 || effCount !== 1 || fxCount > 0 || fxGapCount > 0) return null;
    const pendingList = (state.cashData && state.cashData.pending_effects) || [];
    if (pendingList.length !== 1) return null;
    const singleEff = pendingList[0];
    if (!singleEff || singleEff.deleted || !singleEff.can_confirm_effect) return null;
    if (cashNotes.has(noteKey(state.account, singleEff.record_id))) return null;
    return singleEff;
  }

  function navBlockerStatusText(blockers) {
    if (!blockers) return '净值写入状态待核实';
    const total = Number(blockers.total_blocker_count || 0);
    const fxGapCount = Number(blockers.fx_gap_count || 0);
    const paused = Boolean(blockers.nav_paused && total > 0);
    if (paused) {
      const notes = [];
      if (fxGapCount > 0) notes.push('汇率证据待核验');
      if (blockers.effects_available === false) notes.push('现金影响待核实');
      return '正式净值写入暂停' + (notes.length ? (' · ' + notes.join('、')) : '');
    }
    if (blockers.effects_available === false) return '净值写入状态待核实';
    return '';
  }

  function setAlertButtonLabel(btn, labelText) {
    if (!btn) return;
    btn.replaceChildren(document.createTextNode(labelText), icon('chevron-right'));
  }

  function renderNavBlockers(blockers) {
    const total = Number((blockers && blockers.total_blocker_count) || 0);
    const paused = Boolean(blockers && blockers.nav_paused && total > 0);
    const unknownState = Boolean(blockers && !paused && blockers.effects_available === false);
    const fxCount = Number((blockers && blockers.pending_fx_count) || 0);
    const fxGapCount = Number((blockers && blockers.fx_gap_count) || 0);
    const effCount = Number((blockers && blockers.pending_effect_count) || 0);
    const parts = [];
    if (effCount > 0) parts.push(effCount + NBSP + '笔外部现金流待核实');
    if (fxCount > 0) parts.push(fxCount + NBSP + '笔待补汇率');
    if (fxGapCount > 0) parts.push(fxGapCount + NBSP + '笔汇率证据待核验');
    let overviewMsg = '';
    if (paused) {
      if (effCount > 0 && fxCount === 0 && fxGapCount === 0) {
        overviewMsg = effCount + NBSP + '笔外部现金流待核实，正式净值写入暂停';
      } else {
        overviewMsg = total + NBSP + '项待核实' + (parts.length ? ' · ' + parts.join('、') : '') + '，正式净值写入暂停';
      }
    } else if (unknownState) {
      overviewMsg = '现金影响状态暂不可用，净值写入状态待核实';
    }
    $('overview-nav-blocker-text').textContent = overviewMsg;
    $('overview-nav-blocker').hidden = !(paused || unknownState);

    const cashBar = $('cash-nav-blocker');
    const cashSub = $('cash-nav-blocker-sub');
    const cashBtn = $('cash-blocker-focus');
    const singlePlanB = getSinglePlanBEffect(blockers);
    if (singlePlanB) {
      const keepBlockerSub = isEffectPreviewBlocked(singlePlanB)
        || Boolean(singlePlanB.requires_futu_voucher)
        || (Array.isArray(singlePlanB.futu_anomaly_reasons) && singlePlanB.futu_anomaly_reasons.length > 0);
      $('cash-nav-blocker-text').textContent = formatPendingShortTitle(singlePlanB);
      if (cashSub) {
        cashSub.textContent = keepBlockerSub ? '正式净值写入暂停' : '';
        cashSub.hidden = !keepBlockerSub;
      }
      cashBar.dataset.singleEffectId = String(singlePlanB.effect_id);
      setAlertButtonLabel(cashBtn, '确认影响');
      cashBar.hidden = false;
    } else {
      delete cashBar.dataset.singleEffectId;
      if (paused) {
        const cashTitle = (effCount > 0 && fxCount === 0 && fxGapCount === 0)
          ? (effCount + NBSP + '笔外部现金流待核实')
          : (total + NBSP + '项待核实' + (parts.length ? ' · ' + parts.join('、') : ''));
        $('cash-nav-blocker-text').textContent = cashTitle;
        if (cashSub) {
          cashSub.textContent = '正式净值写入暂停';
          cashSub.hidden = false;
        }
      } else if (unknownState) {
        $('cash-nav-blocker-text').textContent = '现金影响状态暂不可用';
        if (cashSub) {
          cashSub.textContent = '净值写入状态待核实';
          cashSub.hidden = false;
        }
      } else {
        $('cash-nav-blocker-text').textContent = '';
        if (cashSub) {
          cashSub.textContent = '';
          cashSub.hidden = true;
        }
      }
      setAlertButtonLabel(cashBtn, '查看待办');
      cashBar.hidden = !(paused || unknownState);
    }
    syncCashBlockerAction();
  }

  function renderNavCoverageAlert(summary) {
    const bar = $('overview-nav-coverage-alert');
    const textEl = $('overview-nav-coverage-text');
    if (!bar || !textEl) return;
    if (!summary || !summary.show_alert) {
      textEl.textContent = '';
      bar.hidden = true;
      return;
    }
    const status = String(summary.status || '');
    const latest = summary.latest_final_date ? (' · 最近正式净值 ' + summary.latest_final_date) : '';
    const issueCount = Number(summary.issue_count || 0);
    let msg = '';
    if (summary.initialization_state === 'initialization_required') {
      msg = '当前账户已有持仓或出入金，尚未完成首次净值初始化';
    } else if (Number(summary.pending_intent_count || 0) > 0) {
      msg = '有未完成的历史净值恢复任务，后续正式净值已暂停' + latest;
    } else if (status === 'calendar_unknown') {
      msg = '交易日历暂未核实，共有 ' + Math.max(issueCount, 1) + NBSP + '个待核对日期' + latest;
    } else if (status === 'blocked') {
      msg = '历史净值存在 ' + Math.max(issueCount, 1) + NBSP + '个阻断或未完成日期，后续正式净值已暂停' + latest;
    } else if (issueCount > 0) {
      msg = '有 ' + issueCount + NBSP + '个交易日缺少正式净值记录' + latest;
    } else if (summary.schedule_warning) {
      const schedStatus = String(
        summary.schedule_status
        || (state.navCoverage && state.navCoverage.schedule_state && state.navCoverage.schedule_state.status)
        || ''
      );
      const rawHeadline = String(summary.headline || '').trim();
      if (schedStatus === 'unknown' || rawHeadline.includes('无法确认') || rawHeadline.includes('暂未核实')) {
        msg = '每日净值定时任务状态/归属暂未核实，请检查调度状态' + latest;
      } else {
        msg = (rawHeadline || '每日净值定时任务未正常启用，请检查调度状态') + latest;
      }
    } else {
      msg = String(summary.headline || '历史净值存在待处理异常') + latest;
    }
    textEl.textContent = msg;
    bar.hidden = false;
  }

  function publishNavCoverageSummary(summary, reqGen, acctId) {
    if (reqGen !== state.generation) return false;
    if (acctId && acctId !== state.account) return false;
    state.navCoverageSummary = summary || null;
    renderNavCoverageAlert(state.navCoverageSummary);
    return true;
  }

  function publishNavBlockers(blockers, readSeq, reqGen, opts = {}) {
    if (reqGen !== state.generation) return false;
    if (readSeq < state.navBlockersSeq) return false;
    state.navBlockersSeq = readSeq;
    state.navBlockers = blockers || null;
    renderNavBlockers(state.navBlockers);
    if (opts.syncSummary !== false && state.cashData) {
      const sumEl = $('cash-summary');
      if (!sumEl || !sumEl.contains(document.activeElement)) {
        renderCashSummary(state.cashData.summary, state.cashData.items, state.cashData);
      }
    }
    return true;
  }

  function updateCashNoteDetail(note, detailText) {
    if (!note) return;
    if (note.listRefreshFailed) {
      note.baseDetail = detailText;
      note.detail = detailText + ' 当前汇总和列表刷新失败，页面读数仍为旧数据，请刷新列表后再核对。';
    } else {
      note.baseDetail = '';
      note.detail = detailText;
    }
  }

  function isEffectApplying(eff) {
    return Boolean(eff && (eff.state === 'applying' || eff.outcome_kind === 'applying'));
  }

  function isEffectCompensationPending(eff) {
    return Boolean(eff && (
      eff.state === 'compensation_pending'
      || eff.outcome_detail === 'compensation_pending'
      || (eff.outcome_kind === 'failed' && eff.outcome_detail !== 'preview_blocked' && eff.state !== 'blocked' && !eff.can_confirm_effect)
    ));
  }

  function isDeletedEffectConfirmable(eff) {
    return Boolean(eff && eff.deleted && !isEffectApplying(eff) && !isEffectCompensationPending(eff) && eff.can_confirm_effect);
  }

  let listenerVersion = null;
  let listenerVersionAccount = null;
  let listenerPollBusy = false;
  let listenerPollingEnabled = false;
  window.setInterval(async function checkListenerUpdate() {
    if (!listenerPollingEnabled || !state.account || document.hidden || listenerPollBusy) return;
    const account = state.account;
    const generation = state.generation;
    listenerPollBusy = true;
    try {
      const data = await api('/api/accounts', generation);
      if (!data || account !== state.account || generation !== state.generation) return;
      const current = (data.accounts || []).find(a => a.account_id === account);
      if (!current || listenerVersionAccount !== account) return;
      const listener = (current.sync_status && current.sync_status.futu_listener) || {};
      listenerPollingEnabled = listener.mode === 'active' && listener.enabled;
      showRefreshNotice(current.sync_status, true);
    } catch (_err) { /* Read-only freshness probe must not interrupt editing. */ }
    finally { listenerPollBusy = false; }
  }, 15000);

  function renderRefresh(sync) {
    listenerVersion = sync && sync.futu_listener && sync.futu_listener.change_version;
    listenerVersionAccount = state.account;
    listenerPollingEnabled = Boolean(sync && sync.futu_listener &&
      sync.futu_listener.mode === 'active' && sync.futu_listener.enabled);
    showRefreshNotice(sync, false);
  }

  function showRefreshNotice(sync, compareVersion) {
    const listener = (sync && sync.futu_listener) || {};
    const refresh = (sync && sync.futu_refresh) || {};
    const active = listener.mode === 'active' && listener.enabled;
    let message = '';
    let showSettingsLink = false;
    if (active && listener.blocked) {
      message = '富途成交监听尚未接管：仍有旧刷新请求待处理。';
      showSettingsLink = true;
    } else if (active && listener.has_error) {
      message = '富途成交监听暂不可用，系统将自动重试。';
      showSettingsLink = true;
    } else if (refresh.status === 'error') {
      message = hasFutuRefreshTimeout(refresh) ? '刷新超时' : '刷新未完成';
      showSettingsLink = true;
    } else if (active && compareVersion && listener.change_version && listener.change_version !== listenerVersion) {
      message = '数据已更新，请手动刷新页面查看。';
    } else if (refresh.status === 'syncing') {
      message = '富途数据正在刷新或排队中。';
    }
    showNotice('refresh-notice', message, showSettingsLink ? { settingsLink: true } : undefined);
  }

  function renderOverviewUpdate(update) {
    const bar = $('overview-update');
    const detected = Boolean(update && update.detected);
    $('overview-update-text').textContent = detected ? (update.message || '持仓已在快照后更新；总览估值按最近一次定稿快照计算。') : '';
    bar.hidden = !detected;
  }

  /* Overview KPIs (8 equal-height cells) */
  function renderKpis(data) {
    const nav = data.latest_nav || {}, reasons = data.metric_null_reasons || {}, acct = data.account || {};
    const dailyPctVal = nav.daily_nav_change != null ? fmtSignedPercent(nav.daily_nav_change, true, 2) : null;
    const dailyPctText = dailyPctVal !== null
      ? '净值日变动 ' + dailyPctVal
      : ((reasons.daily_nav_change || reasons.pnl || {}).label || '暂无可靠数据');
    const pendingVal = nav.pending_asset_value;
    const hasPendingAsset = pendingVal != null && decimalSign(pendingVal) !== 0;
    const pnlVal = fmtCny(nav.pnl, true);
    const mtdVal = fmtSignedPercent(nav.mtd_nav_change, true, 2);
    const mtdPnlVal = fmtCny(nav.mtd_pnl, true);
    const ytdVal = fmtSignedPercent(nav.ytd_nav_change, true, 2);
    const ytdPnlVal = fmtCny(nav.ytd_pnl, true);
    const cumVal = fmtSignedPercent(nav.cumulative_nav_change, true, 2);
    const cumAppVal = nav.cumulative_appreciation != null ? fmtCny(nav.cumulative_appreciation, true) : null;
    const cagrVal = nav.cagr_pct != null ? fmtSignedPercent(nav.cagr_pct, false, 2) : '—';
    const rawCagrReason = (reasons.cagr_pct || {}).label || '';
    const cagrNullSub = (reasons.cagr_pct && reasons.cagr_pct.code === 'INSUFFICIENT_HISTORY') || /未满.*年|不足.*年/.test(rawCagrReason)
      ? '不足整年'
      : (rawCagrReason || '暂无可靠数据');
    const specs = [
      { label: '总资产', hero: true, raw: nav.total_value, val: fmtCny(nav.total_value, false), cls: '', sub: '最新快照 · 人民币' },
      { label: '单位净值', val: fmtDecimal(nav.nav, 6), cls: '', sub: nav.shares != null ? '份额 ' + fmtDecimal(nav.shares, 2) : '—' },
      { label: '当日盈亏', isPnl: true, val: pnlVal, cls: signClassForText(pnlVal), sub: dailyPctText, subPrefix: dailyPctVal !== null ? '净值日变动 ' : '', subVal: dailyPctVal },
      {
        label: '现金占比',
        val: fmtPercentDecimal(nav.cash_weight, true, 2),
        cls: '',
        sub: '现金及货基 ' + fmtCny(nav.cash_value, false),
        sub2: hasPendingAsset ? '在途 ' + fmtCny(pendingVal, false) + ' · 不计入可用现金' : '',
      },
      {
        label: '本月收益率',
        isPnl: true,
        val: mtdVal,
        cls: signClassForText(mtdVal),
        sub: nav.mtd_nav_change == null ? ((reasons.mtd_nav_change || {}).label || '暂无可靠数据') : ('盈亏 ' + mtdPnlVal),
        subPrefix: nav.mtd_nav_change != null ? '盈亏 ' : '',
        subVal: nav.mtd_nav_change != null ? mtdPnlVal : null,
      },
      {
        label: '今年收益率',
        isPnl: true,
        val: ytdVal,
        cls: signClassForText(ytdVal),
        sub: nav.ytd_nav_change == null ? ((reasons.ytd_nav_change || {}).label || '暂无可靠数据') : ('盈亏 ' + ytdPnlVal),
        subPrefix: nav.ytd_nav_change != null ? '盈亏 ' : '',
        subVal: nav.ytd_nav_change != null ? ytdPnlVal : null,
      },
      {
        label: '累计收益率',
        isPnl: true,
        val: cumVal,
        cls: signClassForText(cumVal),
        sub: nav.cumulative_nav_change == null ? ((reasons.cumulative_nav_change || {}).label || '暂无可靠数据') : (cumAppVal !== null ? '增值 ' + cumAppVal : ((reasons.cumulative_appreciation || {}).label || '暂无可靠数据')),
        subPrefix: nav.cumulative_nav_change != null && cumAppVal !== null ? '增值 ' : '',
        subVal: nav.cumulative_nav_change != null && cumAppVal !== null ? cumAppVal : null,
      },
      { label: 'CAGR', isPnl: true, noTranslate: true, val: cagrVal, cls: signClassForText(cagrVal), sub: nav.cagr_pct == null ? cagrNullSub : (acct.start_year ? acct.start_year + NBSP + '年起' : '按历史净值起算') },
    ];
    const pc = isPcViewport();
    $('kpi-grid').removeAttribute('aria-busy');
    $('kpi-grid').replaceChildren(...specs.map(item => {
      const card = node('article', undefined, 'kpi');
      const lbl = node('p', item.label, 'kpi-label');
      if (item.noTranslate) lbl.setAttribute('translate', 'no');
      const valEl = node('p', undefined, 'kpi-value' + (item.hero ? ' is-hero' : '') + item.cls);
      if (item.hero) {
        appendHeroCny(valEl, item.raw, false);
      } else {
        valEl.textContent = item.val;
        if (item.val === '—') valEl.classList.add('is-empty');
        else if (item.isPnl && !item.cls) valEl.classList.add('is-pnl-flat');
      }
      const subWrap = node('div');
      const sub = node('p', undefined, 'kpi-sub');
      if (pc && item.subPrefix && item.subVal !== null && item.subVal !== undefined) {
        const subSign = signClassForText(item.subVal);
        const subCls = 'kpi-sub-pnl' + (subSign || (item.subVal === '—' ? ' is-empty' : ' is-pnl-flat'));
        sub.append(document.createTextNode(item.subPrefix), node('span', item.subVal, subCls));
      } else {
        appendPhrasedText(sub, item.sub);
      }
      subWrap.append(sub);
      if (item.sub2) subWrap.append(node('p', item.sub2, 'kpi-sub-note'));
      card.append(lbl, valEl, subWrap);
      return card;
    }));
  }

  /* Dual Allocation Cards (Left: Asset Distribution with In-Transit separate; Right: Top 10 investment holdings) */
  function renderCategoryAllocation(rows) {
    const host = $('category-allocation');
    host.removeAttribute('aria-busy');
    host.replaceChildren();
    const foot = $('category-footnote');
    foot.hidden = true;
    foot.textContent = '';
    if (!rows.length) {
      host.append(node('p', '暂无可用分布数据', 'card-empty'));
      return;
    }
    const order = ['equity', 'fund', 'option', 'cash_and_mmf', 'pending_asset', 'other', 'historical_unknown', 'non_cash_other'];
    const sorted = [...rows].sort((a, b) => {
      const ia = order.indexOf(a.category), ib = order.indexOf(b.category);
      return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
    });
    const scroll = node('div', undefined, 'table-scroll');
    const tbl = node('table', undefined, 'alloc-table');
    const thead = node('thead'), hr = node('tr');
    [['类别', ''], ['占比', 'num'], ['市值 · 人民币', 'num']].forEach(([text, cls]) => hr.append(node('th', text, cls)));
    thead.append(hr);
    tbl.append(thead);
    const tbody = node('tbody');
    let pendingRow = null;
    for (const r of sorted) {
      if (r.category === 'pending_asset' && r.market_value_cny !== null && decimalSign(r.market_value_cny) !== 0) {
        pendingRow = r;
      }
      const tr = node('tr');
      const tdName = node('td');
      tdName.append(node('span', r.label || CATEGORY_LABELS[r.category] || r.category, 'allocation-name'));
      if (r.unpriced_count > 0) tdName.append(node('span', '待估值 ' + r.unpriced_count, 'pill-neutral'));
      tr.append(tdName);
      tr.append(node('td', fmtPercentDecimal(r.weight), 'num'));
      tr.append(node('td', fmtDecimal(r.market_value_cny, 2), 'num'));
      tbody.append(tr);
    }
    tbl.append(tbody);
    scroll.append(tbl);
    host.append(scroll);
    if (pendingRow) {
      foot.textContent = '在途资产计入总资产，不计入可用现金';
      foot.hidden = false;
    }
  }

  function renderTopHoldingsAllocation(rows) {
    const host = $('holdings-allocation');
    host.removeAttribute('aria-busy');
    host.replaceChildren();
    if (!rows.length) {
      host.append(node('p', '暂无可用持仓分布', 'card-empty'));
      return;
    }
    const scroll = node('div', undefined, 'table-scroll');
    const tbl = node('table', undefined, 'alloc-table');
    const thead = node('thead'), hr = node('tr');
    [['持仓', ''], ['占比', 'num'], ['市值 · 人民币', 'num']].forEach(([text, cls]) => hr.append(node('th', text, cls)));
    thead.append(hr);
    tbl.append(thead);
    const tbody = node('tbody');
    for (const r of rows) {
      const tr = node('tr', undefined, 'is-clickable-row');
      const tdName = node('td');
      const btn = node('button', undefined, 'row-title-btn');
      btn.type = 'button';
      btn.append(node('span', r.asset_name || r.asset_id, 'allocation-name'));
      if (r.asset_name && r.asset_id && r.asset_name !== r.asset_id) {
        btn.append(node('span', r.asset_id, 'allocation-code'));
      }
      btn.addEventListener('click', () => openAssetDetail(r.asset_id, r.asset_name, btn, 'overview_latest'));
      tr.addEventListener('click', e => {
        if (e.target.closest('button, a, input, select, label')) return;
        const sel = window.getSelection && String(window.getSelection());
        if (sel) return;
        openAssetDetail(r.asset_id, r.asset_name, btn, 'overview_latest');
      });
      tdName.append(btn);
      tr.append(tdName);
      tr.append(node('td', fmtPercentDecimal(r.weight), 'num'));
      tr.append(node('td', fmtDecimal(r.market_value_cny, 2), 'num'));
      tbody.append(tr);
    }
    tbl.append(tbody);
    scroll.append(tbl);
    host.append(scroll);
  }

  /* Read-Only Asset Detail Drawer (Summary + Per-Broker Breakdown, simplified for single broker) */
  function openAssetDetail(assetId, fallbackName, triggerEl, mode = 'live') {
    const key = String(assetId || '').trim().toUpperCase();
    const isCashMerged = key === 'CASH+MMF';
    const matchesAsset = r => {
      if (isCashMerged) {
        const cat = r.normalized_category || categoryFromType(r.asset_id, r.asset_type, r.contract_multiplier);
        return cat === 'cash' || cat === 'mmf';
      }
      return String(r.asset_id || '').trim().toUpperCase() === key;
    };

    const snapSource = mode === 'historical'
      ? ((state.holdings && state.holdings.detail_rows) || [])
      : ((state.latestHoldings && state.latestHoldings.detail_rows) || (state.holdings && !state.asOf ? state.holdings.detail_rows : []) || []);
    const snapRows = snapSource.filter(matchesAsset);
    const liveRows = mode === 'live'
      ? ((state.manualHoldings && state.manualHoldings.items) || []).filter(r => matchesAsset(r) && !(r.quantity !== null && decimalSign(r.quantity) === 0))
      : [];

    const members = [];
    if (mode === 'live' && state.manualHoldings) {
      const snapByKey = new Map();
      for (const s of snapRows) {
        snapByKey.set(s.broker + '||' + String(s.asset_id || '').trim().toUpperCase(), s);
      }
      for (const live of liveRows) {
        const sk = live.broker + '||' + String(live.asset_id || '').trim().toUpperCase();
        const snap = snapByKey.get(sk) || null;
        const val = evaluateLiveHoldingValuation(live, snap);
        members.push({
          broker: live.broker,
          asset_id: live.asset_id,
          asset_name: live.asset_name || (snap && snap.asset_name) || live.asset_id,
          asset_type: live.asset_type || (snap && snap.asset_type) || '',
          asset_class: live.asset_class || (snap && snap.asset_class) || '—',
          normalized_category: val.normCat,
          currency: live.currency,
          quantity: live.quantity,
          avg_cost: live.avg_cost,
          price: val.price,
          market_value_cny: val.market_value_cny,
          weight: val.weight,
          weight_pending_t1: val.weight_pending_t1,
          data_source: live.data_source || (snap && snap.data_source) || '',
        });
      }
    } else {
      for (const snap of snapRows) {
        members.push({
          broker: snap.broker,
          asset_id: snap.asset_id,
          asset_name: snap.asset_name || snap.asset_id,
          asset_type: snap.asset_type || '',
          asset_class: snap.asset_class || '—',
          normalized_category: snap.normalized_category || categoryFromType(snap.asset_id, snap.asset_type, snap.contract_multiplier),
          currency: snap.currency,
          quantity: snap.quantity,
          avg_cost: snap.avg_cost,
          price: snap.price,
          market_value_cny: snap.market_value_cny,
          weight: snap.weight,
          data_source: snap.data_source || '',
        });
      }
    }

    const primary = members[0] || {};
    const displayName = isCashMerged ? '现金及货基' : (primary.asset_name || fallbackName || assetId);
    const assetType = isCashMerged ? 'cash' : (primary.asset_type || '');
    const assetClass = isCashMerged ? '现金' : (primary.asset_class || '—');

    $('asset-detail-title').textContent = displayName;
    const modeTag = mode === 'historical' && state.holdings && state.holdings.as_of ? (' · 历史快照 ' + state.holdings.as_of) : '';
    $('asset-detail-sub').textContent = (isCashMerged ? '现金与货币基金汇总' : assetId)
      + (!isCashMerged && assetType ? ' · ' + (ASSET_TYPE_LABELS[assetType] || assetType) : '')
      + (assetClass !== '—' ? ' · ' + assetClass : '')
      + modeTag;

    const body = $('asset-detail-body');
    body.replaceChildren();

    const pricedVals = members.map(m => m.market_value_cny);
    const totalMv = pricedVals.length && pricedVals.every(v => v !== null && v !== undefined) ? decimalSum(pricedVals) : null;
    const weights = members.map(m => m.weight);
    const totalWeight = weights.length && weights.every(v => v !== null && v !== undefined) ? decimalSum(weights) : null;
    const currencies = [...new Set(members.map(m => m.currency).filter(Boolean))];
    const qtyApplicable = !isCashMerged && !['cash', 'mmf', 'pending_asset'].includes(primary.normalized_category || '') && currencies.length <= 1;
    const totalQty = qtyApplicable && members.length ? decimalSum(members.map(m => m.quantity)) : null;

    const kpiStrip = node('div', undefined, 'detail-kpi-strip');
    const addStat = (label, value, title) => {
      const box = node('div', undefined, 'detail-kpi-item');
      const valEl = node('span', value, 'detail-kpi-val');
      if (title) valEl.title = title;
      box.append(node('span', label, 'detail-kpi-label'), valEl);
      kpiStrip.append(box);
    };
    const weightPendingT1 = totalMv !== null && totalWeight === null && members.some(m => m.weight_pending_t1);
    addStat(mode === 'historical' ? '快照估值 · 人民币' : '最新估值 · 人民币', totalMv !== null ? fmtCny(totalMv, false) : '—');
    addStat('组合占比', totalWeight !== null ? fmtPercentDecimal(totalWeight) : '—', weightPendingT1 ? WEIGHT_PENDING_T1_TITLE : undefined);
    body.append(kpiStrip);

    const kv = node('div', undefined, 'kv-list');
    const addKv = (label, value) => {
      const r = node('div', undefined, 'kv-row');
      r.append(node('span', label, 'kv-label'), node('span', value, 'kv-value'));
      kv.append(r);
    };
    addKv('持有数量', totalQty !== null ? fmtQuantity(totalQty) : '—');
    addKv('交易币种', currencies.length === 1 ? currencies[0] : (currencies.length > 1 ? currencies.join(' / ') : '—'));
    if (members.length === 1) {
      const m = members[0];
      const priceText = m.price !== null && m.price !== undefined ? fmtPrice(m.price, assetType) + (m.currency ? NBSP + m.currency : '') : '—';
      const costText = m.avg_cost !== null && m.avg_cost !== undefined ? fmtPrice(m.avg_cost, assetType) + (m.currency ? NBSP + m.currency : '') : '—';
      addKv(mode === 'historical' ? '快照单价' : '最新单价', priceText);
      addKv('平均成本', costText);
      addKv('所属券商', m.broker || '—');
      addKv('数据来源', DATA_SOURCE_LABELS[m.data_source] || '—');
    } else {
      const uniqueBrokers = [...new Set(members.map(m => m.broker).filter(Boolean))];
      const srcSet = [...new Set(members.map(m => m.data_source).filter(Boolean))];
      addKv('所属券商', uniqueBrokers.join(' · ') || '—');
      addKv('数据来源', srcSet.length === 1 ? (DATA_SOURCE_LABELS[srcSet[0]] || srcSet[0]) : (srcSet.length > 1 ? '多来源混合' : '—'));
    }
    body.append(kv);

    if (members.length > 1) {
      body.append(node('h3', isCashMerged ? '分项明细' : '分券商明细', 'detail-section-title'));
      const wrap = node('div', undefined, 'table-scroll drawer-table-wrap');
      const tbl = node('table');
      const thead = node('thead'), hr = node('tr');
      const cols = isCashMerged
        ? [['券商 / 资产', ''], ['币种', ''], ['市值 · 人民币', 'num'], ['数据来源', '']]
        : [['券商', ''], ['数量', 'num'], ['平均成本', 'num'], ['市值 · 人民币', 'num'], ['数据来源', '']];
      cols.forEach(([t, c]) => hr.append(node('th', t, c)));
      thead.append(hr);
      tbl.append(thead);
      const tbody = node('tbody');
      for (const m of members) {
        const tr = node('tr');
        if (isCashMerged) {
          tr.append(
            node('td', (m.broker || '—') + ' · ' + (m.asset_name || m.asset_id)),
            node('td', m.currency || '—'),
            node('td', m.market_value_cny !== null && m.market_value_cny !== undefined ? fmtDecimal(m.market_value_cny, 2) : '—', 'num'),
            node('td', DATA_SOURCE_LABELS[m.data_source] || '—')
          );
        } else {
          tr.append(
            node('td', m.broker || '—'),
            node('td', qtyApplicable ? fmtQuantity(m.quantity) : '—', 'num'),
            node('td', m.avg_cost !== null && m.avg_cost !== undefined ? fmtPrice(m.avg_cost, assetType) + (m.currency ? NBSP + m.currency : '') : '—', 'num'),
            node('td', m.market_value_cny !== null && m.market_value_cny !== undefined ? fmtDecimal(m.market_value_cny, 2) : '—', 'num'),
            node('td', DATA_SOURCE_LABELS[m.data_source] || '—')
          );
        }
        tbody.append(tr);
      }
      tbl.append(tbody);
      wrap.append(tbl);
      body.append(wrap);
    }
    openModal($('asset-detail-dialog'), triggerEl, null, $('asset-detail-title'));
  }

  /* V8 Equidistant 5-Range Chart with Hover, Keyboard Arrow Reading & Callout Avoidance */
  function segments(id, values, key) {
    $(id).replaceChildren(...values.map(([value, label]) => {
      const b = node('button', label);
      b.type = 'button';
      b.setAttribute('aria-pressed', String(state[key] === value));
      if (key === 'range' && value === 'custom') {
        b.setAttribute('aria-expanded', String(!$('chart-custom-panel').hidden));
        b.setAttribute('aria-controls', 'chart-custom-panel');
      }
      b.addEventListener('click', guarded(async () => {
        if (key === 'range') {
          if (value === 'custom') {
            const panel = $('chart-custom-panel');
            customEditSeq += 1;
            clearCustomError();
            panel.hidden = !panel.hidden;
            if (!panel.hidden) {
              if (state.range === 'custom') {
                $('chart-start-date').value = state.customStart;
                $('chart-end-date').value = state.customEnd;
              } else if (state.series && state.series.length > 0) {
                $('chart-start-date').value = state.series[0].date || '';
                $('chart-end-date').value = state.series[state.series.length - 1].date || '';
              }
            }
            b.setAttribute('aria-expanded', String(!panel.hidden));
            if (!panel.hidden) $('chart-start-date').focus();
          } else {
            closeCustomPanel();
            await loadHistory({range: value}, true);
          }
        } else {
          state[key] = value;
          state.chartHoverIdx = null;
          segments(id, values, key);
          renderChart();
          syncUrlState();
        }
      }));
      return b;
    }));
  }

  function chartPointGapKind(p) {
    if (!p) return 'continuous';
    const histRow = (state.history || []).find(h => h.date === p.date);
    const gapMeta = p.gap_meta || (histRow && histRow.gap_meta) || null;
    if (p.is_anomalous_gap || (gapMeta && gapMeta.is_anomalous_gap)) return 'unverified_gap';
    if (gapMeta && gapMeta.gap_type === 'holiday_bridge') return 'holiday_bridge';
    if (gapMeta && gapMeta.gap_type === 'weekend_bridge') return 'weekend_bridge';
    return 'continuous';
  }

  function paintChartReadout(r) {
    const out = $('chart-readout');
    out.replaceChildren();
    if (!r) { out.textContent = '—'; return; }
    const retText = fmtSignedPercent(r.period_return_pct, false, 2);
    const retCls = retText.startsWith('+') ? 'chart-readout-pos' : retText.startsWith('-') ? 'chart-readout-neg' : undefined;
    const pnlText = fmtCny(r.pnl, true);
    const pnlCls = pnlText.startsWith('+') ? 'chart-readout-pos' : pnlText.startsWith('-') ? 'chart-readout-neg' : undefined;
    const metricEl = (label, val, cls) => {
      const wrap = node('span', undefined, 'readout-metric');
      wrap.append(document.createTextNode(label + ' '));
      const valCls = cls || (val === '—' ? 'is-empty' : (label === '净值' ? undefined : 'chart-readout-flat'));
      wrap.append(node('b', val, valCls));
      return wrap;
    };
    out.append(
      node('strong', r.date, 'readout-date'),
      metricEl('净值', fmtDecimal(r.nav, 6), undefined),
      metricEl('较基准', retText, retCls),
      metricEl('当日盈亏', pnlText, pnlCls)
    );
    const gapKind = chartPointGapKind(r);
    let noteText = '';
    if (gapKind === 'unverified_gap') {
      noteText = '缺口后首日 · 缺失记录待核实';
    } else if (gapKind === 'holiday_bridge') {
      noteText = '休市后首日';
    } else if (gapKind === 'weekend_bridge' && r.pnl === null) {
      noteText = r.date + ' 跨周末，当日盈亏记为 —';
    }
    if (noteText) {
      const noteEl = node('span', undefined, 'chart-readout-note');
      appendPhrasedText(noteEl, noteText);
      out.append(noteEl);
    }
  }

  function renderChartLegend(gapSummary = null) {
    const legend = $('chart-note');
    legend.replaceChildren();
    const left = node('div', undefined, 'chart-legend-items');
    const item = (swatchCls, text) => {
      const s = node('span', undefined, 'legend-item');
      s.append(node('span', undefined, swatchCls), document.createTextNode(text));
      return s;
    };
    const hasUnverified = Boolean(gapSummary && gapSummary.hasUnverifiedGap);
    const hasHoliday = Boolean(gapSummary && gapSummary.hasHolidayBridge);
    left.append(item('legend-swatch-solid', '有效交易日'));
    if (hasUnverified && hasHoliday) {
      left.append(
        item('legend-swatch-gap', '休市或缺失缺口'),
        item('legend-swatch-dot', '缺口后首日')
      );
    } else if (hasUnverified) {
      left.append(
        item('legend-swatch-gap', '缺失缺口（待核实）'),
        item('legend-swatch-dot', '缺口后首日')
      );
    } else if (hasHoliday) {
      left.append(
        item('legend-swatch-gap', '休市缺口'),
        item('legend-swatch-dot', '休市后首日')
      );
    }
    if (state.historyFallback) left.append(node('span', '缺少上年末基准，已展示全部历史', 'chart-legend-fallback'));
    legend.append(left, node('span', '点选或用方向键', 'chart-legend-hint'));
  }

  /* Exact Liang-Barsky segment-AABB intersection check for chart callout avoidance */
  function segmentIntersectsRect(x0, y0, x1, y1, rx1, ry1, rx2, ry2) {
    let t0 = 0, t1 = 1;
    const dx = x1 - x0, dy = y1 - y0;
    const tests = [[-dx, x0 - rx1], [dx, rx2 - x0], [-dy, y0 - ry1], [dy, ry2 - y0]];
    for (const [p, q] of tests) {
      if (p === 0) {
        if (q < 0) return false;
      } else {
        const r = q / p;
        if (p < 0) {
          if (r > t1) return false;
          if (r > t0) t0 = r;
        } else {
          if (r < t0) return false;
          if (r < t1) t1 = r;
        }
      }
    }
    return t0 <= t1;
  }

  function renderChart() {
    clearChartSkeleton();
    const chart = $('nav-chart');
    chart.setAttribute('aria-label', state.metric === 'nav' ? '单位净值走势' : '区间收益率走势');
    const series = state.series || [];
    const valid = series.filter(r => r[state.metric] !== null && r[state.metric] !== undefined);
    chart.replaceChildren();
    $('chart-anchor').textContent = (state.range === 'custom' ? '自定义 ' + state.customStart + ' ~ ' + state.customEnd + ' · ' : '') + (state.historyAnchor
      ? ('基准日 ' + state.historyAnchor.date + ' · 净值 ' + fmtDecimal(state.historyAnchor.nav, 6))
      : '—');
    if (!valid.length) {
      paintChartReadout(null);
      $('chart-note').replaceChildren(node('span', state.range === 'custom' && !series.length ? '所选区间暂无净值记录，请修改日期或选择快捷区间。' : state.range === 'custom' && state.metric !== 'nav' ? '暂无区间收益基准，可切换“净值”查看当日单位净值。' : '暂无可绘制的数据，缺值不会补零', 'chart-legend-hint'));
      return;
    }

    const activeIdx = state.chartHoverIdx !== null && state.chartHoverIdx >= 0 && state.chartHoverIdx < valid.length
      ? state.chartHoverIdx
      : valid.length - 1;
    const isNav = state.metric === 'nav';

    const wrapEl = $('chart-svg-wrap');
    const W = Math.max(640, Math.round(wrapEl.clientWidth) || 900);
    const H = 252;
    const vals = valid.map(p => Number(p[state.metric]));
    let minV = Math.min(...vals);
    let maxV = Math.max(...vals);
    if (maxV === minV) { maxV += 0.05; minV -= 0.05; }
    const span = maxV - minV;
    const yMin = minV - span * 0.06;
    const yMax = maxV + span * 0.08;

    const yTickLabels = [];
    for (let step = 0; step < 4; step++) {
      const frac = step / 3;
      const val = yMin + (yMax - yMin) * (1 - frac);
      yTickLabels.push(isNav ? fmtDecimal(val.toFixed(4), 3) : fmtSignedPercent(val.toFixed(2), false, 1));
    }
    const maxTickChars = Math.max(...yTickLabels.map(s => s.length));
    const charPx = window.innerWidth >= 701 && window.innerWidth <= 1050 ? 10.5 : 7.5;
    const padL = Math.max(64, Math.ceil(maxTickChars * charPx + 22));
    const padR = 26, padT = 18, padB = 34;
    const innerBuf = 24;
    const plotX0 = padL + innerBuf;
    const plotX1 = W - padR - innerBuf;
    const plotW = plotX1 - plotX0;
    const plotY0 = padT;
    const plotY1 = H - padB;
    const plotH = plotY1 - plotY0;

    chart.setAttribute('viewBox', '0 0 ' + W + ' ' + H);

    const coords = valid.map((p, i) => {
      const x = valid.length === 1 ? (plotX0 + plotX1) / 2 : plotX0 + (plotW * i) / (valid.length - 1);
      const v = Number(p[state.metric]);
      const y = plotY1 - ((v - yMin) / (yMax - yMin)) * plotH;
      const ts = Date.parse(p.date + 'T00:00:00Z');
      return { x, y, p, i, ts };
    });

    const defs = svg('defs', {});
    const grad = svg('linearGradient', { id: 'nav-area-grad', x1: 0, y1: 0, x2: 0, y2: 1 });
    grad.append(
      svg('stop', { offset: '0%', class: 'chart-area-stop-top' }),
      svg('stop', { offset: '100%', class: 'chart-area-stop-bot' })
    );
    defs.append(grad);
    chart.append(defs);

    // 4 horizontal gridlines & Y ticks
    for (let step = 0; step < 4; step++) {
      const frac = step / 3;
      const yy = plotY0 + plotH * frac;
      chart.append(svg('line', { x1: padL, x2: W - padR, y1: yy.toFixed(1), y2: yy.toFixed(1), class: 'chart-grid' }));
      const t = svg('text', { x: padL - 10, y: (yy + 4).toFixed(1), 'text-anchor': 'end', class: 'chart-label' });
      t.textContent = yTickLabels[step];
      chart.append(t);
    }

    // Soft vertical area fill
    if (coords.length >= 2) {
      const areaD = 'M ' + coords[0].x.toFixed(1) + ' ' + plotY1 + ' '
        + coords.map(c => 'L ' + c.x.toFixed(1) + ' ' + c.y.toFixed(1)).join(' ')
        + ' L ' + coords[coords.length - 1].x.toFixed(1) + ' ' + plotY1 + ' Z';
      chart.append(svg('path', { d: areaD, fill: 'url(#nav-area-grad)', class: 'chart-area' }));
    }

    // Active floating callout geometry with exact Liang-Barsky polyline avoidance & clamping
    const activeCoord = coords[activeIdx];
    const calloutVal = isNav
      ? fmtDecimal(activeCoord.p.nav, 4)
      : fmtSignedPercent(activeCoord.p.period_return_pct, false, 2);
    const calloutText = activeCoord.p.date + ' · ' + calloutVal;
    const calloutW = Math.max(146, calloutText.length * 7.2 + 18);
    const calloutH = 26;
    const minCX = padL + 2;
    const maxCX = Math.max(minCX, W - padR - calloutW - 2);
    const minCY = plotY0 + 2;
    const maxCY = Math.max(minCY, plotY1 - calloutH - 2);
    const clampX = x => Math.max(minCX, Math.min(maxCX, x));
    const clampY = y => Math.max(minCY, Math.min(maxCY, y));
    const dotBox = { x1: activeCoord.x - 10, y1: activeCoord.y - 10, x2: activeCoord.x + 10, y2: activeCoord.y + 10 };
    const leftX = clampX(activeCoord.x - calloutW - 14);
    const rightX = clampX(activeCoord.x + 14);
    const centerX = clampX(activeCoord.x - calloutW / 2);
    const aboveY = clampY(activeCoord.y - calloutH - 14);
    const belowY = clampY(activeCoord.y + 14);
    const midY = clampY(activeCoord.y - calloutH / 2);
    const candidates = [
      [leftX, aboveY], [rightX, aboveY],
      [leftX, belowY], [rightX, belowY],
      [centerX, aboveY], [centerX, belowY],
      [leftX, minCY], [rightX, minCY],
      [leftX, maxCY], [rightX, maxCY],
      [leftX, midY], [rightX, midY],
    ];
    let bestCandidate = { x: leftX, y: midY, score: Infinity };
    for (const [cx, cy] of candidates) {
      const rx1 = cx - 4, ry1 = cy - 4, rx2 = cx + calloutW + 4, ry2 = cy + calloutH + 4;
      let score = 0;
      if (!(rx2 < dotBox.x1 || rx1 > dotBox.x2 || ry2 < dotBox.y1 || ry1 > dotBox.y2)) {
        score += 1000;
      }
      for (let i = 1; i < coords.length; i++) {
        if (segmentIntersectsRect(coords[i - 1].x, coords[i - 1].y, coords[i].x, coords[i].y, rx1, ry1, rx2, ry2)) {
          score += 12;
        }
      }
      for (const c of coords) {
        if (c.x >= rx1 && c.x <= rx2 && c.y >= ry1 && c.y <= ry2) score += 3;
      }
      const dist = Math.hypot((cx + calloutW / 2) - activeCoord.x, (cy + calloutH / 2) - activeCoord.y);
      score += dist * 0.002;
      if (score < bestCandidate.score) {
        bestCandidate = { x: cx, y: cy, score };
      }
    }
    const calloutX = bestCandidate.x;
    const calloutY = bestCandidate.y;
    const placedBoxes = [{ x1: calloutX - 8, y1: calloutY - 6, x2: calloutX + calloutW + 8, y2: calloutY + calloutH + 6 }];
    const overlapsAny = box => placedBoxes.some(b => !(box.x2 < b.x1 || box.x1 > b.x2 || box.y2 < b.y1 || box.y1 > b.y2));

    // Equidistant segments + collision-checked gap-span badges
    let hasUnverifiedGap = false;
    let hasHolidayBridge = false;
    for (let i = 1; i < coords.length; i++) {
      const a = coords[i - 1], b = coords[i];
      const bGapKind = chartPointGapKind(b.p);
      if (bGapKind === 'unverified_gap') hasUnverifiedGap = true;
      else if (bGapKind === 'holiday_bridge') hasHolidayBridge = true;
      const dashed = bGapKind === 'unverified_gap' || bGapKind === 'holiday_bridge';
      chart.append(svg('line', {
        x1: a.x.toFixed(1), y1: a.y.toFixed(1), x2: b.x.toFixed(1), y2: b.y.toFixed(1),
        class: 'chart-line' + (dashed ? ' chart-gap' : ''),
      }));
      const gapDays = Math.round((b.ts - a.ts) / 86400000);
      const segPx = b.x - a.x;
      if (dashed && gapDays >= 10 && segPx >= 112) {
        const txt = '间隔 ' + gapDays + NBSP + '天';
        const bw = Math.max(76, txt.length * 9 + 18);
        const bh = 20;
        const mx = (a.x + b.x) / 2;
        const rawMidY = (a.y + b.y) / 2;
        for (const cy of [rawMidY - 22, rawMidY + 18]) {
          const clampedY = Math.max(plotY0 + 4, Math.min(plotY1 - bh - 4, cy - bh / 2));
          const box = { x1: mx - bw / 2 - 4, y1: clampedY - 4, x2: mx + bw / 2 + 4, y2: clampedY + bh + 4 };
          const clearOfEndpoints = (mx - bw / 2) > (a.x + 10) && (mx + bw / 2) < (b.x - 10);
          if (clearOfEndpoints && !overlapsAny(box)) {
            placedBoxes.push(box);
            const gBadge = svg('g', { class: 'gap-span-badge', 'aria-hidden': 'true' });
            gBadge.append(svg('rect', {
              x: (mx - bw / 2).toFixed(1), y: clampedY.toFixed(1), width: bw, height: bh, rx: 10,
              class: 'chart-gap-badge-bg',
            }));
            const bt = svg('text', {
              x: mx.toFixed(1), y: (clampedY + 13.8).toFixed(1), 'text-anchor': 'middle',
              class: 'chart-gap-badge-text',
            });
            bt.textContent = txt;
            gBadge.append(bt);
            chart.append(gBadge);
            break;
          }
        }
      }
    }

    // Active vertical guide
    chart.append(svg('line', {
      x1: activeCoord.x.toFixed(1), y1: plotY0, x2: activeCoord.x.toFixed(1), y2: plotY1,
      class: 'chart-guide',
    }));

    // Nodes
    coords.forEach(c => {
      const cGapKind = chartPointGapKind(c.p);
      const isGapHead = c.i > 0 && (cGapKind === 'unverified_gap' || cGapKind === 'holiday_bridge');
      if (c.i === activeIdx) {
        chart.append(svg('circle', { cx: c.x.toFixed(1), cy: c.y.toFixed(1), r: 9, class: 'chart-dot-active-halo' }));
        chart.append(svg('circle', { cx: c.x.toFixed(1), cy: c.y.toFixed(1), r: 4.8, class: 'chart-dot-active', 'data-idx': c.i, 'data-date': c.p.date }));
      } else if (isGapHead) {
        chart.append(svg('circle', { cx: c.x.toFixed(1), cy: c.y.toFixed(1), r: 4, class: 'chart-dot', 'data-idx': c.i, 'data-date': c.p.date }));
      } else if (coords.length <= 24) {
        chart.append(svg('circle', { cx: c.x.toFixed(1), cy: c.y.toFixed(1), r: 3, class: 'chart-dot-solid', 'data-idx': c.i, 'data-date': c.p.date }));
      }
    });

    // Floating active callout
    const calloutG = svg('g', { class: 'active-callout', 'aria-hidden': 'true' });
    calloutG.append(svg('rect', {
      x: calloutX.toFixed(1), y: calloutY.toFixed(1), width: calloutW.toFixed(1), height: calloutH, rx: 7,
      class: 'chart-callout-bg',
    }));
    const calloutT = svg('text', { x: (calloutX + 10).toFixed(1), y: (calloutY + 16.5).toFixed(1), class: 'chart-callout-text' });
    const tsDate = svg('tspan', { class: 'chart-callout-date' });
    tsDate.textContent = activeCoord.p.date + ' · ';
    const valCls = 'chart-callout-val' + (!isNav ? signClassForText(calloutVal) : '');
    const tsVal = svg('tspan', { class: valCls });
    tsVal.textContent = calloutVal;
    calloutT.append(tsDate, tsVal);
    calloutG.append(calloutT);
    chart.append(calloutG);

    // Real-date X-axis ticks aligned directly under equidistant points (always keeping first & last)
    const minLabelGap = window.innerWidth >= 701 && window.innerWidth <= 1050 ? 140 : (window.innerWidth <= 700 ? 120 : 112);
    const xTickIdxs = [];
    if (coords.length <= 2) {
      for (let k = 0; k < coords.length; k++) xTickIdxs.push(k);
    } else {
      const stepPx = plotW / (coords.length - 1);
      const stride = Math.max(1, Math.ceil(minLabelGap / Math.max(1e-6, stepPx)));
      xTickIdxs.push(0);
      for (let k = stride; k < coords.length - 1; k += stride) {
        if (coords[coords.length - 1].x - coords[k].x >= minLabelGap) xTickIdxs.push(k);
      }
      xTickIdxs.push(coords.length - 1);
    }
    xTickIdxs.forEach(idx => {
      const c = coords[idx];
      chart.append(svg('line', { x1: c.x.toFixed(1), y1: plotY1, x2: c.x.toFixed(1), y2: (plotY1 + 4).toFixed(1), class: 'chart-grid' }));
      const dt = svg('text', { x: c.x.toFixed(1), y: H - 8, 'text-anchor': 'middle', class: 'chart-label x-axis-label', 'data-idx': idx });
      dt.textContent = c.p.date;
      chart.append(dt);
    });

    // Equal-spaced hit columns for hover & click
    coords.forEach((c, idx) => {
      const left = idx === 0 ? padL : (coords[idx - 1].x + c.x) / 2;
      const right = idx === coords.length - 1 ? (W - padR) : (c.x + coords[idx + 1].x) / 2;
      const hit = svg('rect', {
        x: left.toFixed(1), y: plotY0, width: Math.max(8, right - left).toFixed(1), height: plotH,
        class: 'chart-hit', 'data-idx': idx,
      });
      const select = () => {
        if (state.chartHoverIdx === idx) return;
        state.chartHoverIdx = idx;
        renderChart();
      };
      hit.addEventListener('pointerenter', select);
      hit.addEventListener('click', select);
      chart.append(hit);
    });

    paintChartReadout(activeCoord.p);
    renderChartLegend({ hasUnverifiedGap, hasHolidayBridge });
  }

  $('chart-svg-wrap').addEventListener('keydown', e => {
    const valid = (state.series || []).filter(r => r[state.metric] !== null && r[state.metric] !== undefined);
    if (!valid.length) return;
    const cur = state.chartHoverIdx !== null ? state.chartHoverIdx : valid.length - 1;
    if (e.key === 'ArrowLeft') {
      e.preventDefault();
      state.chartHoverIdx = Math.max(0, cur - 1);
      renderChart();
    } else if (e.key === 'ArrowRight') {
      e.preventDefault();
      state.chartHoverIdx = Math.min(valid.length - 1, cur + 1);
      renderChart();
    }
  });

  const chartRanges = [['1m', '近一月'], ['3m', '近三月'], ['ytd', '今年以来'], ['1y', '近一年'], ['all', '全部'], ['custom', '自定义']];
  let customEditSeq = 0;
  function clearCustomError() {
    $('chart-custom-error').hidden = true;
    $('chart-custom-error').textContent = '';
  }
  for (const id of ['chart-start-date', 'chart-end-date']) {
    $(id).addEventListener('input', () => { customEditSeq += 1; clearCustomError(); });
  }
  function closeCustomPanel() {
    customEditSeq += 1;
    $('chart-custom-panel').hidden = true;
    clearCustomError();
    segments('chart-ranges', chartRanges, 'range');
  }
  $('chart-custom-panel').addEventListener('submit', e => {
    e.preventDefault();
    guarded(async () => {
      customEditSeq += 1;
      const startField = $('chart-start-date');
      const endField = $('chart-end-date');
      const start = startField.value;
      const end = endField.value;
      const error = $('chart-custom-error');
      let message = '';
      if (startField.validity.badInput || endField.validity.badInput) message = '请填写有效日期，年份需在 0001 至 9999 之间。';
      else if (!start) message = '请选择开始日期后再应用。';
      else if (!end) message = '请选择结束日期后再应用。';
      else if (!startField.validity.valid || !endField.validity.valid) message = '请填写有效日期，年份需在 0001 至 9999 之间。';
      else if (start > end) message = '开始日期不能晚于结束日期，请调整起止日期后再应用。';
      error.textContent = message;
      error.hidden = !error.textContent;
      if (error.textContent) return;
      await loadHistory({range: 'custom', customStart: start, customEnd: end}, true);
    })();
  });

  async function loadHistory(target = {range: state.range, customStart: state.customStart, customEnd: state.customEnd}, recoverInitialFailure = false, opts = {}) {
    const seq = ++state.historySeq;
    const editSeq = customEditSeq;
    const account = state.account;
    const generation = state.generation;
    const query = new URLSearchParams({range: target.range});
    if (target.range === 'custom') {
      query.set('start_date', target.customStart);
      query.set('end_date', target.customEnd);
    }
    let data;
    try {
      data = await api(path('nav-history', '?' + query), generation);
    } catch (err) {
      // An early user request must not leave initialization without a valid chart.
      if (recoverInitialFailure && !state.historyLoaded && seq === state.historySeq && generation === state.generation && account === state.account) {
        await loadHistory({range: 'ytd', preserveDraft: true});
        if (opts.silentRecovery) return;
      } else {
        clearChartSkeleton();
      }
      throw err;
    }
    if (!data || seq !== state.historySeq || generation !== state.generation || account !== state.account || data.account !== account) return;
    state.historyLoaded = true;
    state.range = target.range;
    state.customStart = target.range === 'custom' ? target.customStart : '';
    state.customEnd = target.range === 'custom' ? target.customEnd : '';
    state.series = data.series || [];
    state.history = data.table_rows || [];
    state.navCoverage = data.nav_coverage || null;
    state.historyFallback = data.range_fallback_reason;
    state.historyAnchor = data.anchor || null;
    state.chartHoverIdx = null;
    if (!target.preserveDraft && editSeq === customEditSeq) closeCustomPanel();
    else segments('chart-ranges', chartRanges, 'range');
    renderChart();
    renderHistoryTable();
    syncUrlState();
  }

  function cell(row, text, title, cls) {
    const td = node('td', text, cls);
    if (title) td.title = title;
    row.append(td);
    return td;
  }

  /* History Detail Drawer (6 core columns + toggleable full audit columns + P2-7 null reasons) */
  function updateHistoryScrollCue() {
    const frame = $('history-table-frame');
    const wrap = frame && frame.querySelector('.drawer-table-wrap');
    if (!frame || !wrap) return;
    const hasMoreRight = state.historyAllCols && (wrap.scrollLeft + wrap.clientWidth < wrap.scrollWidth - 2);
    frame.classList.toggle('has-scroll-right', hasMoreRight);
  }
  const historyTableWrap = document.querySelector('#history-table-frame .drawer-table-wrap');
  if (historyTableWrap) {
    historyTableWrap.addEventListener('scroll', updateHistoryScrollCue, { passive: true });
  }
  function appendNullableMetricCell(tr, text, reasonLabel, cls) {
    if (text === '—' && reasonLabel) {
      const td = node('td', undefined, cls);
      const span = node('span', '—', 'cell-empty-reason');
      span.tabIndex = 0;
      span.dataset.tip = reasonLabel;
      span.dataset.tipPos = 'top-end';
      td.append(span);
      tr.append(td);
      return td;
    }
    return cell(tr, text, reasonLabel, cls);
  }
  function renderHistoryTable() {
    const dlg = $('history-dialog');
    if (dlg) dlg.classList.toggle('is-expanded-cols', state.historyAllCols);
    const table = $('history-table');
    table.classList.toggle('show-all-cols', state.historyAllCols);
    table.querySelectorAll('thead th.extra-col').forEach(th => { th.hidden = !state.historyAllCols; });
    const body = table.tBodies[0];
    body.replaceChildren();
    const gapBanner = $('history-gap-banner');
    const cov = state.navCoverage;
    const covIssues = (cov && Array.isArray(cov.issues)) ? cov.issues : [];
    const sched = (cov && cov.schedule_state && typeof cov.schedule_state === 'object') ? cov.schedule_state : null;
    const schedStatus = sched ? String(sched.status || '') : '';
    const schedAnomaly = Boolean(
      sched && (
        schedStatus === 'registered_broken'
        || schedStatus === 'legacy_conflict'
        || schedStatus === 'failed'
        || ((schedStatus === 'unconfigured' || schedStatus === 'unknown') && Boolean(sched.last_error))
      )
    );
    const isInitRequired = Boolean(cov && cov.initialization_state === 'initialization_required');
    const covAnomaly = Boolean(cov && (isInitRequired || cov.overall_status !== 'healthy' || covIssues.length > 0 || schedAnomaly));
    const latestGap = state.history.find(r => r.gap_meta && r.gap_meta.is_anomalous_gap && (r.gap_meta.gap_dates || []).length);
    if (covAnomaly) {
      gapBanner.classList.add('is-structured');
      const head = node('span', undefined, 'history-gap-head');
      const titleWrap = node('span', undefined, 'history-gap-title-wrap');
      const headingText = isInitRequired
        ? '尚未完成首次净值初始化'
        : cov.overall_status === 'blocked'
          ? '存在阻断或待完成的历史净值日期'
          : cov.overall_status === 'calendar_unknown'
            ? '部分日期的交易日历暂未核实'
            : covIssues.length > 0
              ? ('有 ' + covIssues.length + NBSP + '个交易日缺少正式净值')
              : schedAnomaly
                ? (schedStatus === 'unknown' ? '每日定时净值任务归属或状态暂无法确认' : '每日定时净值任务存在异常')
                : '净值覆盖状态需要关注';
      titleWrap.append(icon('alert', { size: 16 }), node('span', headingText));
      const latestText = cov.latest_final_date
        ? ('最近正式净值 ' + cov.latest_final_date)
        : '暂无正式净值';
      head.append(titleWrap, node('span', latestText, 'history-gap-latest'));

      const meta = node('div', undefined, 'history-gap-meta');
      meta.append(node('span', cov.auto_recovery_enabled ? '自动补算已开启' : '自动补算未开启'));
      if (sched) {
        const schedDetails = (sched.details && typeof sched.details === 'object') ? sched.details : {};
        const nextRun = schedDetails.next_run_at_bj || sched.next_run_at_bj || '';
        const schedLabel = (schedStatus === 'enabled_healthy' || schedStatus === 'legacy_disabled_present')
          ? ('定时任务运行中' + (nextRun ? (' · 下次执行 ' + String(nextRun).slice(0, 16).replace('T', ' ')) : ' · 下次执行时间未知'))
          : schedAnomaly
            ? (schedStatus === 'unknown' ? '定时任务状态未知（unknown）' : ('定时任务异常（' + (schedStatus || 'error') + '）'))
            : sched.user_disabled
              ? '定时任务已手动关闭'
              : '定时任务未启用';
        meta.append(node('span', schedLabel));
      }

      const nodes = [head, meta];
      if (isInitRequired && covIssues.length === 0) {
        const initNote = node('div', '当前账户已有持仓或资金流水但尚未生成首次正式净值，请先完成首次净值初始化。', 'history-gap-reason');
        nodes.push(initNote);
      }
      if (schedAnomaly) {
        const errDetail = sched && sched.last_error ? String(sched.last_error) : ('调度状态：' + schedStatus);
        const schedNote = node('div', '定时任务异常详情：' + errDetail, 'history-gap-reason');
        const schedHint = node('div', '建议：执行 mino admin schedule status --json 检查当前宿主调度状态并按提示修复。', 'history-gap-suggest');
        nodes.push(schedNote, schedHint);
      }
      if (covIssues.length > 0) {
        const maxInitial = 20;
        const expanded = Boolean(state.historyGapExpanded) || covIssues.length <= maxInitial;
        const visibleIssues = expanded ? covIssues : covIssues.slice(0, maxInitial);
        const ul = node('ul', undefined, 'history-gap-list');
        for (const iss of visibleIssues) {
          const li = node('li', undefined, 'history-gap-item');
          const rowHead = node('div', undefined, 'history-gap-item-head');
          rowHead.append(
            node('span', String(iss.date || ''), 'history-gap-date'),
            node('span', String(iss.status_label || iss.status || ''), 'history-gap-tag')
          );
          li.append(rowHead);
          if (iss.reason_label) {
            li.append(node('div', String(iss.reason_label), 'history-gap-reason'));
          }
          if (iss.action_suggestion) {
            li.append(node('div', String(iss.action_suggestion), 'history-gap-suggest'));
          }
          if (Array.isArray(iss.affected_downstream_dates) && iss.affected_downstream_dates.length > 0) {
            li.append(node('div', '受影响后续日期：' + iss.affected_downstream_dates.join('、'), 'history-gap-downstream'));
          }
          ul.append(li);
        }
        nodes.push(ul);
        if (covIssues.length > maxInitial) {
          const toggleBtn = document.createElement('button');
          toggleBtn.type = 'button';
          toggleBtn.className = 'history-gap-expand-btn';
          toggleBtn.setAttribute('aria-expanded', expanded ? 'true' : 'false');
          toggleBtn.textContent = expanded
            ? ('收起（仅显示前 ' + maxInitial + ' 条）')
            : ('展开全部 ' + covIssues.length + ' 条（已隐藏 ' + (covIssues.length - maxInitial) + ' 条）');
          toggleBtn.addEventListener('click', () => {
            state.historyGapExpanded = !state.historyGapExpanded;
            renderHistoryTable();
          });
          nodes.push(toggleBtn);
        }
      }
      gapBanner.replaceChildren(...nodes);
      gapBanner.hidden = false;
    } else if (!cov && latestGap) {
      gapBanner.classList.remove('is-structured');
      gapBanner.replaceChildren(
        icon('alert', { size: 16 }),
        node('span', latestGap.gap_meta.gap_dates.join('、') + ' 缺失记录 · 当日是否休市尚未核实')
      );
      gapBanner.hidden = false;
    } else {
      gapBanner.classList.remove('is-structured');
      gapBanner.hidden = true;
      gapBanner.replaceChildren();
    }
    const methodNote = $('history-method-note');
    if (methodNote) {
      const weekendRow = state.history.find(r => r.pnl === null && r.gap_meta && r.gap_meta.gap_type === 'weekend_bridge');
      const holidayRow = !weekendRow && state.history.find(r => r.pnl === null && r.gap_meta && r.gap_meta.gap_type === 'holiday_bridge');
      if (weekendRow) {
        methodNote.textContent = weekendRow.date + ' 跨周末，当日盈亏记为 —';
      } else if (holidayRow) {
        methodNote.textContent = holidayRow.date + ' 跨休市，当日盈亏记为 —';
      } else {
        methodNote.textContent = '跨周末或休市后的首个交易日，当日盈亏记为 —';
      }
    }
    const pc = isPcViewport();
    const pnlCellCls = text => {
      const s = signClassForText(text);
      if (s) return s;
      return text === '—' ? ' is-empty' : ' is-pnl-flat';
    };
    for (const r of state.history.slice(0, state.expanded ? undefined : 30)) {
      const tr = node('tr');
      const tdDate = cell(tr, '');
      if (r.has_holdings_snapshot) {
        const b = node('button', r.date, 'date-link-btn');
        b.type = 'button';
        b.title = '查看该日持仓快照';
        if (pc) b.append(icon('arrow-right', { size: 14 }));
        b.addEventListener('click', guarded(async () => {
          state.asOf = r.date;
          $('snapshot-select').value = r.date;
          syncCustomSelect($('snapshot-select'));
          await loadHoldings();
          $('history-dialog').close();
          setView('holdings');
          syncUrlState();
          const focusTarget = !$('historical-notice').hidden ? $('historical-notice') : $('workspace-main');
          if (focusTarget) {
            if (!focusTarget.hasAttribute('tabindex')) focusTarget.setAttribute('tabindex', '-1');
            focusTarget.focus({ preventScroll: true });
          }
        }));
        tdDate.append(b);
      } else {
        tdDate.textContent = r.date;
      }
      cell(tr, fmtDecimal(r.total_value, 2), (r.metric_null_reasons.total_value || {}).label, 'num');
      cell(tr, fmtDecimal(r.nav, 6), (r.metric_null_reasons.nav || {}).label, 'num');
      cell(tr, fmtDecimal(r.shares, 2), (r.metric_null_reasons.shares || {}).label, 'num');
      const pnlText = fmtCny(r.pnl, true);
      const dailyPctText = fmtSignedPercent(r.daily_nav_change, true, 2);
      appendNullableMetricCell(tr, pnlText, (r.metric_null_reasons.pnl || {}).label, 'num' + pnlCellCls(pnlText));
      appendNullableMetricCell(tr, dailyPctText, (r.metric_null_reasons.daily_nav_change || {}).label, 'num' + pnlCellCls(dailyPctText));
      const extras = [
        ['cash_flow', fmtCny(r.cash_flow, true), false],
        ['mtd_nav_change', fmtSignedPercent(r.mtd_nav_change, true, 2), true],
        ['mtd_pnl', fmtCny(r.mtd_pnl, true), true],
        ['ytd_nav_change', fmtSignedPercent(r.ytd_nav_change, true, 2), true],
        ['ytd_pnl', fmtCny(r.ytd_pnl, true), true],
        ['stock_weight', fmtPercentDecimal(r.stock_weight), false],
        ['cash_weight', fmtPercentDecimal(r.cash_weight), false],
      ];
      for (const [k, text, isPnlCol] of extras) {
        const td = cell(tr, text, (r.metric_null_reasons[k] || {}).label, 'num extra-col' + (isPnlCol ? pnlCellCls(text) : ''));
        td.hidden = !state.historyAllCols;
      }
      const tdFin = cell(tr, r.finality_status === 'final' ? '已定稿' : '待核实', undefined, 'extra-col');
      tdFin.hidden = !state.historyAllCols;
      body.append(tr);
    }
    const expandLabel = $('history-expand-label');
    if (expandLabel) expandLabel.textContent = '展开全部 ' + state.history.length + NBSP + '条记录';
    $('history-expand').hidden = state.history.length <= 30 || state.expanded;
    $('history-cols-toggle').textContent = state.historyAllCols ? ('收起为 6' + NBSP + '列') : '展开全部列';
    $('history-cols-toggle').setAttribute('aria-pressed', String(state.historyAllCols));
    requestAnimationFrame(updateHistoryScrollCue);
  }
  $('history-btn').addEventListener('click', () => {
    state.expanded = false;
    state.historyAllCols = false;
    renderHistoryTable();
    openModal($('history-dialog'), $('history-btn'), null, $('history-title'));
    if (historyTableWrap) historyTableWrap.scrollLeft = 0;
  });
  $('history-close').addEventListener('click', () => $('history-dialog').close());
  $('history-expand').addEventListener('click', () => { state.expanded = true; renderHistoryTable(); });
  $('history-cols-toggle').addEventListener('click', () => {
    const expanding = !state.historyAllCols;
    state.historyAllCols = expanding;
    renderHistoryTable();
    if (expanding && historyTableWrap) {
      requestAnimationFrame(() => {
        updateHistoryScrollCue();
        if (historyTableWrap.scrollWidth > historyTableWrap.clientWidth + 2 && historyTableWrap.scrollLeft === 0) {
          historyTableWrap.scrollTo({
            left: Math.min(120, historyTableWrap.scrollWidth - historyTableWrap.clientWidth),
            behavior: prefersReducedMotion() ? 'auto' : 'smooth',
          });
        }
      });
    } else if (!expanding && historyTableWrap) {
      historyTableWrap.scrollLeft = 0;
      updateHistoryScrollCue();
    }
  });

  /* ============================================================================
   * Unified Holdings Single Page (Option A: Live Editable + Historical Read-Only)
   * ============================================================================ */
  function syncHoldingsViewSwitch() {
    document.querySelectorAll('#holdings-view-switch button').forEach(btn => {
      btn.setAttribute('aria-pressed', String(btn.dataset.holdingsView === state.holdingsView));
    });
  }

  function categoryFromType(assetId, assetType, mult) {
    const id = String(assetId || '').trim().toUpperCase();
    if (id === 'CNY-FUTU-PENDING') return 'pending_asset';
    if (assetType === 'mmf' || id.endsWith('-MMF')) return 'mmf';
    if (assetType === 'cash' || id.endsWith('-CASH')) return 'cash';
    if (assetType === 'option' || mult != null) return 'option';
    if (['a_stock', 'us_stock', 'hk_stock'].includes(assetType)) return 'equity';
    if (['fund', 'exchange_fund', 'otc_fund', 'cn_fund', 'us_fund', 'hk_fund'].includes(assetType)) return 'fund';
    return assetType ? 'other' : 'historical_unknown';
  }

  const WEIGHT_PENDING_T1_TITLE = '占比按定稿总资产计算，下次定稿后更新';

  function evaluateLiveHoldingValuation(live, snap) {
    const normCat = categoryFromType(live.asset_id, live.asset_type, live.contract_multiplier);
    const hasQty = parseDecimalParts(live.quantity) !== null;
    const liveQtyZero = hasQty && decimalSign(live.quantity) === 0;
    const snapshotMatchesLive = Boolean(
      snap
      && snap.market_value_cny !== null
      && live.quantity !== null
      && snap.quantity !== null
      && decimalCompare(live.quantity, snap.quantity) === 0
      && String(live.currency || '').toUpperCase() === String(snap.currency || '').toUpperCase()
      && String(live.contract_multiplier ?? '') === String(snap.contract_multiplier ?? '')
      && (!snap.normalized_category || snap.normalized_category === normCat)
    );
    const valuationValid = snapshotMatchesLive && !liveQtyZero;
    const liveCnyCash = !valuationValid
      && !liveQtyZero
      && hasQty
      && (normCat === 'cash' || normCat === 'mmf')
      && String(live.currency || '').trim().toUpperCase() === 'CNY';
    return {
      normCat,
      liveQtyZero,
      price: valuationValid ? snap.price : (liveCnyCash ? '1' : null),
      market_value_cny: liveQtyZero ? '0.00' : (valuationValid ? snap.market_value_cny : (liveCnyCash ? live.quantity : null)),
      weight: liveQtyZero ? '0.000000' : (valuationValid ? snap.weight : null),
      valuation_stale: !valuationValid && !liveQtyZero && !liveCnyCash,
      weight_pending_t1: liveCnyCash,
    };
  }

  function buildUnifiedCurrentRows() {
    const snapData = state.latestHoldings || state.holdings || {};
    const liveData = state.manualHoldings || {};
    const snapMap = new Map();
    for (const s of snapData.detail_rows || []) {
      snapMap.set(s.broker + '||' + String(s.asset_id || '').trim().toUpperCase(), s);
    }
    const detailRows = [];
    for (const live of liveData.items || []) {
      const key = live.broker + '||' + String(live.asset_id || '').trim().toUpperCase();
      const snap = snapMap.get(key) || null;
      const val = evaluateLiveHoldingValuation(live, snap);
      const qtyApplicable = !['cash', 'mmf', 'pending_asset'].includes(val.normCat);
      detailRows.push({
        asset_id: live.asset_id,
        asset_name: live.asset_name || (snap && snap.asset_name) || live.asset_id,
        broker: live.broker,
        asset_type: live.asset_type,
        asset_class: live.asset_class || (snap && snap.asset_class) || null,
        currency: live.currency,
        quantity: live.quantity,
        quantity_applicable: qtyApplicable,
        avg_cost: live.avg_cost,
        price: val.price,
        market_value_cny: val.market_value_cny,
        weight: val.weight,
        normalized_category: val.normCat,
        valuation_stale: val.valuation_stale,
        weight_pending_t1: val.weight_pending_t1,
        is_zero_holding: val.liveQtyZero,
        data_source: live.data_source,
        editable_by_manual: live.editable_by_manual,
        readonly_reason: live.readonly_reason,
        manual_row: live,
      });
    }
    // Build merged rows from unified live detailRows
    const groups = new Map();
    for (const r of detailRows) {
      const cat = ['cash', 'mmf'].includes(r.normalized_category) ? 'cash_and_mmf' : r.normalized_category;
      const groupKey = cat === 'cash_and_mmf' ? 'CASH+MMF' : String(r.asset_id || '').trim().toUpperCase();
      if (!groups.has(groupKey)) groups.set(groupKey, []);
      groups.get(groupKey).push(r);
    }
    const mergedRows = [];
    for (const [assetKey, members] of groups.entries()) {
      const isCash = assetKey === 'CASH+MMF';
      const validMv = members.every(m => m.market_value_cny !== null);
      const validWeight = members.every(m => m.weight !== null);
      const currencies = [...new Set(members.map(m => m.currency).filter(Boolean))];
      const classes = [...new Set(members.map(m => m.asset_class).filter(Boolean))];
      const qtyApp = !isCash && members[0].normalized_category !== 'pending_asset' && currencies.length === 1;
      mergedRows.push({
        asset_id: assetKey,
        asset_name: isCash ? '现金及货基' : members[0].asset_name,
        normalized_category: isCash ? 'cash_and_mmf' : members[0].normalized_category,
        asset_class: classes.length === 1 ? classes[0] : (isCash ? '现金' : null),
        brokers: [...new Set(members.map(m => m.broker))].sort(),
        quantity: qtyApp ? decimalSum(members.map(m => m.quantity)) : null,
        quantity_applicable: qtyApp,
        currency: currencies.length === 1 && !isCash ? currencies[0] : 'MIXED',
        price: null,
        avg_cost: null,
        market_value_cny: validMv ? decimalSum(members.map(m => m.market_value_cny)) : null,
        weight: validWeight ? decimalSum(members.map(m => m.weight)) : null,
        valuation_stale: members.some(m => m.valuation_stale),
        weight_pending_t1: validMv && !validWeight && members.some(m => m.weight_pending_t1),
        is_zero_holding: members.every(m => m.is_zero_holding),
        constituent_count: members.length,
        editable_by_manual: false,
      });
    }
    return { detailRows, mergedRows };
  }

  const HOLDING_COL_META = {
    asset: { label: '资产', cls: '' },
    broker: { label: '券商', cls: '' },
    region: { label: '资产区域', cls: '' },
    quantity: { label: '数量', cls: 'num' },
    price: { label: '单价', cls: 'num' },
    avg_cost: { label: '平均成本', cls: 'num' },
    market_value: { label: '市值 · 人民币', cls: 'num' },
    weight: { label: '占比', cls: 'num' },
    actions: { label: '操作', cls: 'num' },
  };

  function holdingColumnOrder(isHistorical) {
    const narrow = window.innerWidth <= 700;
    const hideBroker = !narrow && state.holdingsView === 'broker';
    const showActions = !isHistorical && state.holdingsView !== 'merged';
    if (narrow) {
      const cols = ['asset', 'market_value', 'weight', 'broker', 'quantity', 'price', 'avg_cost', 'region'];
      if (showActions) cols.push('actions');
      return cols;
    }
    const cols = ['asset'];
    if (!hideBroker) cols.push('broker');
    cols.push('region', 'quantity', 'price', 'avg_cost', 'market_value', 'weight');
    if (showActions) cols.push('actions');
    return cols;
  }

  const collapsedHoldingGroups = new Set();

  function appendHoldingRows(body, groupRows, headingSpec, colOrder, applyCollapsed = false) {
    const heading = node('tr', undefined, headingSpec.cls);
    const td = cell(heading, '');
    td.colSpan = colOrder.length;
    const inner = node('div', undefined, 'group-header-inner');
    const fold = node('button', undefined);
    fold.type = 'button';
    fold.append(icon('chevron-down'), node('span', headingSpec.title));
    if (headingSpec.badge) fold.append(node('span', headingSpec.badge, 'pill-neutral'));
    const groupKey = state.holdingsView + ':' + (headingSpec.groupKey || headingSpec.title);
    const initialCollapsed = applyCollapsed && collapsedHoldingGroups.has(groupKey);
    fold.dataset.collapsed = String(initialCollapsed);
    fold.setAttribute('aria-expanded', String(!initialCollapsed));
    const members = [];
    fold.addEventListener('click', () => {
      const collapsed = fold.getAttribute('aria-expanded') === 'true';
      fold.dataset.collapsed = String(collapsed);
      fold.setAttribute('aria-expanded', String(!collapsed));
      if (collapsed) collapsedHoldingGroups.add(groupKey);
      else collapsedHoldingGroups.delete(groupKey);
      for (const member of members) member.hidden = collapsed;
    });
    const subtotalWrap = node('span', undefined, 'group-subtotal');
    subtotalWrap.append(node('span', headingSpec.subtotalText));
    if (headingSpec.weightText) subtotalWrap.append(node('span', headingSpec.weightText, 'group-subtotal-weight'));
    inner.append(fold, subtotalWrap);
    td.append(inner);
    body.append(heading);

    for (const r of groupRows) {
      const tr = node('tr', undefined, 'is-clickable-row');
      tr.hidden = initialCollapsed;
      members.push(tr);
      let rowTitleBtn = null;
      for (const col of colOrder) {
        let c;
        if (col === 'asset') {
          c = cell(tr, '');
          const btn = node('button', undefined, 'row-title-btn');
          btn.type = 'button';
          const titleSpan = node('span', r.asset_name || r.asset_id, 'allocation-name');
          if (r.valuation_stale) titleSpan.append(node('span', '待估值', 'pill-neutral'));
          if (r.is_zero_holding) titleSpan.append(node('span', '已清零', 'pill-neutral'));
          btn.append(titleSpan, node('span', r.asset_id, 'asset-secondary'));
          btn.addEventListener('click', () => openAssetDetail(r.asset_id, r.asset_name, btn, state.asOf ? 'historical' : 'live'));
          rowTitleBtn = btn;
          c.append(btn);
        } else if (col === 'broker') {
          c = cell(tr, r.broker || (r.brokers || []).join(' / ') || '—');
        } else if (col === 'region') {
          c = cell(tr, r.asset_class || '—');
        } else if (col === 'quantity') {
          c = cell(tr, r.quantity_applicable ? fmtQuantity(r.quantity) : '—', undefined, 'num');
        } else if (col === 'price') {
          const priceStr = r.price === null || r.price === undefined ? '—' : fmtPrice(r.price, r.asset_type) + (r.currency ? NBSP + r.currency : '');
          c = cell(tr, priceStr, r.valuation_stale ? '持仓已变动，下次定稿后更新估值' : undefined, 'num');
        } else if (col === 'avg_cost') {
          const costStr = r.avg_cost === null || r.avg_cost === undefined ? '—' : fmtPrice(r.avg_cost, r.asset_type) + (r.currency && r.currency !== 'MIXED' ? NBSP + r.currency : '');
          c = cell(tr, costStr, undefined, 'num');
        } else if (col === 'market_value') {
          c = cell(tr, fmtDecimal(r.market_value_cny, 2), r.market_value_cny === null ? '下次定稿后更新估值' : undefined, 'num');
        } else if (col === 'weight') {
          c = cell(tr, fmtPercentDecimal(r.weight), r.weight === null && r.weight_pending_t1 ? WEIGHT_PENDING_T1_TITLE : undefined, 'num');
        } else if (col === 'actions') {
          c = cell(tr, '', undefined, 'num');
          if (r.editable_by_manual && r.manual_row) {
            const grp = node('div', undefined, 'cash-row-actions');
            const targetName = r.asset_name || r.asset_id || '持仓';
            const editBtn = node('button', undefined, 'row-icon-btn');
            editBtn.type = 'button';
            editBtn.dataset.action = 'edit';
            editBtn.dataset.tip = '编辑';
            editBtn.dataset.tipPos = 'top-end';
            editBtn.setAttribute('aria-label', '编辑 ' + targetName);
            editBtn.append(icon('edit'));
            editBtn.addEventListener('click', () => openHolding(r.manual_row, editBtn));
            const delBtn = node('button', undefined, 'row-icon-btn is-danger');
            delBtn.type = 'button';
            delBtn.dataset.action = 'delete';
            delBtn.dataset.tip = '删除';
            delBtn.dataset.tipPos = 'top-end';
            delBtn.setAttribute('aria-label', '删除 ' + targetName);
            delBtn.append(icon('trash'));
            delBtn.addEventListener('click', () => openHoldingDelete(r.manual_row, delBtn));
            grp.append(editBtn, delBtn);
            c.append(grp);
          } else {
            const badgeCls = r.readonly_reason === 'INVALID_BROKER_IDENTITY' ? 'readonly-badge is-warn' : 'readonly-badge';
            const badge = node('span', READONLY_LABELS[r.readonly_reason] || '只读', badgeCls);
            badge.prepend(icon('sync-lock'));
            c.append(badge);
          }
        }
        if (c) c.dataset.col = col;
      }
      tr.addEventListener('click', e => {
        if (e.target.closest('button, a, input, select, label')) return;
        const sel = window.getSelection && String(window.getSelection());
        if (sel) return;
        openAssetDetail(r.asset_id, r.asset_name, rowTitleBtn, state.asOf ? 'historical' : 'live');
      });
      body.append(tr);
    }
  }

  function renderHoldings(options = {}) {
    const preserveCollapsed = Boolean(options.preserveCollapsed);
    const isHistorical = Boolean(state.asOf);
    const snapData = state.holdings;
    const liveData = state.manualHoldings;
    if (isHistorical && !snapData) return;
    if (!isHistorical && !liveData && !snapData) return;
    setTableSkeleton('holdings-table-skeleton', 'holdings-table-card', false);

    $('holdings-live-actions').hidden = isHistorical;
    if (!isHistorical && liveData) {
      $('holding-add-btn').disabled = liveData.account_status !== 'active';
    }

    const histBar = $('historical-notice');
    if (isHistorical && snapData && snapData.as_of) {
      $('historical-notice-text').textContent = snapData.as_of + ' 快照 · 只读';
      histBar.hidden = false;
    } else {
      histBar.hidden = true;
    }

    const table = $('holdings-table');
    const colOrder = holdingColumnOrder(isHistorical);
    table.classList.toggle('market-first', window.innerWidth <= 700);
    syncSearchPlaceholder();
    table.tHead.rows[0].replaceChildren(...colOrder.map(col => {
      const th = node('th', HOLDING_COL_META[col].label, HOLDING_COL_META[col].cls);
      th.dataset.col = col;
      return th;
    }));
    const body = table.tBodies[0];
    body.replaceChildren();

    const unified = !isHistorical && liveData ? buildUnifiedCurrentRows() : null;
    let updateNotice = '';
    if (!isHistorical && snapData && snapData.holdings_changed_after_snapshot) {
      const hasStale = Boolean(unified && unified.detailRows.some(r => r.valuation_stale));
      const hasLiveCny = Boolean(unified && unified.detailRows.some(r => r.weight_pending_t1));
      if (hasStale && hasLiveCny) {
        updateNotice = '部分持仓在最新快照后已更新；变动行暂标为待估值，下次定稿后更新；人民币现金/货基按实时余额展示市值，占比待下次定稿更新。';
      } else if (hasLiveCny) {
        updateNotice = '部分持仓在最新快照后已更新；人民币现金/货基按实时余额展示市值，占比待下次定稿更新。';
      } else if (hasStale || !unified) {
        updateNotice = '部分持仓在最新快照后已更新；变动行暂标为待估值，下次定稿后更新。';
      } else {
        updateNotice = '部分持仓在最新快照后已更新；总资产与占比按最新定稿快照展示。';
      }
    }
    showNotice('holdings-update', updateNotice);
    const sourceRows = isHistorical
      ? (state.holdingsView === 'merged' ? (snapData.merged_rows || []) : (snapData.detail_rows || []))
      : (unified ? (state.holdingsView === 'merged' ? unified.mergedRows : unified.detailRows) : (snapData ? (state.holdingsView === 'merged' ? snapData.merged_rows : snapData.detail_rows) : []));

    const query = $('holdings-search').value.trim().toLowerCase();
    if (!isPcViewport() && !preserveCollapsed) {
      collapsedHoldingGroups.clear();
    }
    const applyCollapsed = (isPcViewport() || preserveCollapsed) && !query;
    const rows = sourceRows.filter(r => {
      if (!query) return true;
      const haystack = [r.asset_name || '', r.asset_id || '', r.broker || '', (r.brokers || []).join(' '), r.asset_class || ''].join(' ').toLowerCase();
      return haystack.includes(query);
    });

    const ctxParts = [];
    if (!isHistorical && liveData && liveData.account_status !== 'active') {
      ctxParts.push('该账户已归档，当前仅支持只读查看');
    }
    const mergedCrossBrokerHit = state.holdingsView === 'merged' && query && rows.some(r => (r.constituent_count || 0) > 1 || (r.brokers || []).length > 1);
    if (mergedCrossBrokerHit) ctxParts.push('合并视图含全部券商，核对单家券商请切按券商');
    $('holdings-context').textContent = ctxParts.join(' · ');
    $('holdings-context').hidden = !ctxParts.length;

    const order = ['equity', 'fund', 'option', 'cash_and_mmf', 'pending_asset', 'other', 'historical_unknown'];
    const catOf = r => ['cash', 'mmf'].includes(r.normalized_category) ? 'cash_and_mmf' : r.normalized_category;
    const catRank = r => { const idx = order.indexOf(catOf(r)); return idx === -1 ? order.length : idx; };

    if (state.holdingsView === 'broker') {
      const grouped = new Map();
      for (const r of rows) {
        const broker = r.broker || '未指定券商';
        if (!grouped.has(broker)) grouped.set(broker, []);
        grouped.get(broker).push(r);
      }
      const brokerEntries = Array.from(grouped.entries()).map(([broker, brokerRows]) => {
        const sortedRows = [...brokerRows].sort((a, b) => {
          const rankDiff = catRank(a) - catRank(b);
          if (rankDiff !== 0) return rankDiff;
          const aUnpriced = a.market_value_cny === null || a.market_value_cny === undefined;
          const bUnpriced = b.market_value_cny === null || b.market_value_cny === undefined;
          if (aUnpriced !== bUnpriced) return aUnpriced ? 1 : -1;
          if (!aUnpriced) {
            const valDiff = decimalCompare(b.market_value_cny, a.market_value_cny);
            if (valDiff !== 0) return valDiff;
          }
          return String(a.asset_id || '').localeCompare(String(b.asset_id || ''));
        });
        const allFutu = sortedRows.every(r => r.readonly_reason === 'FUTU_SYNC' || r.readonly_reason === 'FUTU_BROKER_SCOPE' || r.data_source === 'futu_sync' || broker === '富途');
        const anyInvalidBroker = sortedRows.some(r => r.readonly_reason === 'INVALID_BROKER_IDENTITY');
        return {
          broker,
          rows: sortedRows,
          badge: anyInvalidBroker ? '待核实' : allFutu ? '自动同步' : '手工维护',
          total: decimalSum(sortedRows.map(r => r.market_value_cny)),
          weight: decimalSum(sortedRows.map(r => r.weight)),
        };
      }).sort((a, b) => {
        const aNull = a.total === null, bNull = b.total === null;
        if (aNull !== bNull) return aNull ? 1 : -1;
        if (!aNull) {
          const valDiff = decimalCompare(b.total, a.total);
          if (valDiff !== 0) return valDiff;
        }
        return a.broker.localeCompare(b.broker, 'zh-CN');
      });
      for (const entry of brokerEntries) {
        appendHoldingRows(body, entry.rows, {
          cls: 'group-total group-broker',
          groupKey: entry.broker,
          title: entry.broker + ' · ' + entry.rows.length + NBSP + '项',
          badge: entry.badge,
          subtotalText: entry.total === null ? '— · 含未估值资产' : fmtCny(entry.total, false),
          weightText: entry.weight !== null ? fmtPercentDecimal(entry.weight) : '',
        }, colOrder, applyCollapsed);
      }
    } else {
      for (const cat of order) {
        const group = rows.filter(r => catOf(r) === cat).sort((a, b) => {
          const aUnpriced = a.market_value_cny === null || a.market_value_cny === undefined;
          const bUnpriced = b.market_value_cny === null || b.market_value_cny === undefined;
          if (aUnpriced !== bUnpriced) return aUnpriced ? 1 : -1;
          if (!aUnpriced) {
            const valDiff = decimalCompare(b.market_value_cny, a.market_value_cny);
            if (valDiff !== 0) return valDiff;
          }
          return String(a.asset_id || '').localeCompare(String(b.asset_id || ''));
        });
        if (!group.length) continue;
        const total = decimalSum(group.map(r => r.market_value_cny));
        const weight = decimalSum(group.map(r => r.weight));
        appendHoldingRows(body, group, {
          cls: 'group-total',
          groupKey: cat,
          title: (CATEGORY_LABELS[cat] || cat) + ' · ' + group.length + NBSP + '项',
          badge: '',
          subtotalText: total === null ? '— · 含未估值资产' : fmtCny(total, false),
          weightText: weight !== null ? fmtPercentDecimal(weight) : '',
        }, colOrder, applyCollapsed);
      }
    }
    if (!rows.length) {
      const tr = node('tr');
      const td = cell(tr, isHistorical ? '暂无匹配的持仓快照' : '暂无匹配的持仓记录');
      td.colSpan = colOrder.length;
      body.append(tr);
    }
  }

  function syncHoldingsSearchClear() {
    const clearBtn = $('holdings-search-clear');
    if (!clearBtn) return;
    clearBtn.hidden = !isPcViewport() || !$('holdings-search').value.trim();
  }

  function orderPendingBarsInPlace() {
    const pendingHost = $('cash-pending');
    if (!pendingHost) return;
    const bars = [...pendingHost.querySelectorAll('.cash-pending-bar')];
    if (!bars.length) return;
    const pc = isPcViewport();
    bars.forEach(bar => {
      bar.classList.toggle('is-clickable', pc && bar.dataset.confirmable === 'true');
    });
    const sorted = [...bars].sort((a, b) => {
      if (pc) {
        const pa = a.dataset.priority === '1' ? 0 : 1;
        const pb = b.dataset.priority === '1' ? 0 : 1;
        if (pa !== pb) return pa - pb;
      }
      return Number(a.dataset.origIdx || 0) - Number(b.dataset.origIdx || 0);
    });
    const orderChanged = sorted.some((el, i) => el !== bars[i]);
    if (orderChanged) pendingHost.append(...sorted);
  }

  function swapIconInPlace(oldSvg) {
    const name = oldSvg && oldSvg.dataset ? oldSvg.dataset.icon : '';
    if (!name || name === 'edit' || name === 'trash' || name === 'more') return;
    const parent = oldSvg.parentElement;
    const size = oldSvg.dataset.v12Size || (parent && parent.dataset.v12IconSize) || '';
    const maskId = oldSvg.dataset.v12MaskId || (parent && parent.dataset.v12MaskId) || '';
    const fresh = icon(name, { size: size || undefined, maskId: maskId || undefined });
    oldSvg.replaceWith(fresh);
  }

  function syncWorkspaceThemeMeta() {
    const meta = $('meta-theme-color');
    if (!meta) return;
    const explicit = document.documentElement.dataset.theme;
    const dark = explicit === 'dark' || (explicit !== 'light' && window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches);
    meta.setAttribute('content', dark ? '#090E17' : '#F2F5FA');
  }

  function syncViewportMode(initial = false) {
    const pc = isPcViewport();
    syncWorkspaceThemeMeta();
    const roots = [document.querySelector('.mino-workspace'), ...document.querySelectorAll('body[data-page="workspace"] > dialog')].filter(Boolean);
    for (const root of roots) {
      root.querySelectorAll('svg[data-icon]').forEach(swapIconInPlace);
    }
    const histExpand = $('history-expand');
    if (histExpand) {
      const existingMore = histExpand.querySelector('svg[data-icon="more"]');
      if (pc && existingMore) existingMore.remove();
      else if (!pc && !existingMore) histExpand.prepend(icon('more'));
    }
    document.querySelectorAll('#history-table tbody button.date-link-btn').forEach(btn => {
      const existingArrow = btn.querySelector('svg[data-icon="arrow-right"]');
      if (pc && !existingArrow) btn.append(icon('arrow-right', { size: 14 }));
      else if (!pc && existingArrow) existingArrow.remove();
    });
    syncHoldingsSearchClear();
    renderQualityChrome();
    orderPendingBarsInPlace();
    syncOpenQualityPopoverFooter();
    if (!initial) {
      if (state.overview) renderKpis(state.overview);
      if (state.view === 'overview' && state.series.length) {
        const valid = state.series.filter(r => r[state.metric] !== null && r[state.metric] !== undefined);
        if (valid.length) {
          const idx = state.chartHoverIdx !== null && state.chartHoverIdx >= 0 && state.chartHoverIdx < valid.length
            ? state.chartHoverIdx
            : valid.length - 1;
          paintChartReadout(valid[idx]);
        }
      }
    }
  }

  function handlePcBreakpointChange() {
    const pc = isPcViewport();
    if (pc !== lastPc) {
      lastPc = pc;
      syncViewportMode(false);
    }
  }
  if (typeof pcMedia.addEventListener === 'function') {
    pcMedia.addEventListener('change', handlePcBreakpointChange);
  }
  if (typeof window.ResizeObserver === 'function') {
    new window.ResizeObserver(handlePcBreakpointChange).observe(document.documentElement);
  }
  syncViewportMode(true);

  function syncSearchPlaceholder() {
    const input = $('holdings-search');
    if (input) input.placeholder = window.innerWidth <= 365 ? '搜索…' : '名称、代码、券商';
  }
  syncSearchPlaceholder();

  let lastNarrow = window.innerWidth <= 700;
  window.addEventListener('resize', () => {
    handlePcBreakpointChange();
    syncSearchPlaceholder();
    const narrow = window.innerWidth <= 700;
    if (narrow !== lastNarrow) {
      lastNarrow = narrow;
      if (state.holdings || state.manualHoldings) renderHoldings({ preserveCollapsed: true });
    }
    if (state.view === 'overview' && state.series.length) renderChart();
    updateHistoryScrollCue();
  });

  async function loadManualHoldings() {
    const seq = ++state.manualHoldingsSeq;
    const data = await api(path('manual-holdings', '?include_zero=' + $('holding-include-zero').checked));
    if (!data || seq !== state.manualHoldingsSeq) return;
    state.manualHoldings = data;
    $('manual-broker-options').replaceChildren(...(data.known_non_futu_brokers || []).map(v => {
      const o = node('option');
      o.value = v;
      return o;
    }));
    renderHoldings();
  }

  async function loadHoldings() {
    const seq = ++state.holdingsSeq;
    const requestedAsOf = state.asOf;
    const data = await api(path('holdings', requestedAsOf ? '?as_of=' + requestedAsOf : ''));
    if (!data || seq !== state.holdingsSeq) return;
    state.holdings = data;
    if (!requestedAsOf) state.latestHoldings = data;
    renderHoldings();
  }

  $('snapshot-select').addEventListener('change', guarded(async () => {
    state.asOf = $('snapshot-select').value;
    syncUrlState();
    await loadHoldings();
  }));
  $('latest-snapshot-btn').addEventListener('click', guarded(async () => {
    state.asOf = '';
    $('snapshot-select').value = '';
    syncCustomSelect($('snapshot-select'));
    syncUrlState();
    await Promise.all([loadHoldings(), loadManualHoldings()]);
  }));
  document.querySelectorAll('#holdings-view-switch button').forEach(btn => {
    btn.addEventListener('click', () => {
      state.holdingsView = btn.dataset.holdingsView;
      syncHoldingsViewSwitch();
      renderHoldings();
      syncUrlState();
    });
  });
  $('holdings-search').addEventListener('input', () => {
    syncHoldingsSearchClear();
    renderHoldings();
    scheduleSearchUrlSync();
  });
  if ($('holdings-search-clear')) {
    $('holdings-search-clear').addEventListener('click', () => {
      $('holdings-search').value = '';
      syncHoldingsSearchClear();
      renderHoldings();
      syncUrlState(true);
      $('holdings-search').focus({ preventScroll: true });
    });
  }
  $('holding-include-zero').addEventListener('change', guarded(async () => {
    syncUrlState();
    await loadManualHoldings();
  }));

  /* ============================================================================
   * Manual Holding Drawer: Grouped Types, Auto Region/Currency, Option Multiplier
   * ============================================================================ */
  let holdingEditing = null, holdingDeleting = null, cashAccount = '';
  let userTouchedAssetClass = false, userTouchedCurrency = false;

  const AUTO_CLASS_BY_TYPE = {
    a_stock: '中国资产',
    hk_stock: '港股资产',
    us_stock: '美国资产',
    cash: '现金',
    mmf: '现金',
    crypto: '另类资产',
  };
  const CASH_CODE_CURRENCY = { 'CNY-CASH': 'CNY', 'USD-CASH': 'USD', 'HKD-CASH': 'HKD' };

  function inferCurrency(assetId, assetType) {
    const id = String(assetId || '').trim().toUpperCase();
    if (CASH_CODE_CURRENCY[id]) return CASH_CODE_CURRENCY[id];
    if (id.endsWith('.SH') || id.endsWith('.SZ') || id.endsWith('.BJ')) return 'CNY';
    if (id.endsWith('.HK')) return 'HKD';
    if (id.endsWith('.US')) return 'USD';
    if (assetType === 'exchange_fund' && /^[A-Z]{1,5}$/.test(id)) return 'USD';
    if (['a_stock', 'exchange_fund', 'otc_fund', 'cn_fund'].includes(assetType)) return 'CNY';
    if (['hk_stock', 'hk_fund'].includes(assetType)) return 'HKD';
    if (['us_stock', 'us_fund'].includes(assetType)) return 'USD';
    return '';
  }

  function lookupKnownOptionMultiplier(assetId) {
    const key = String(assetId || '').trim().toUpperCase();
    if (!key) return null;
    for (const src of [((state.manualHoldings && state.manualHoldings.items) || []), ((state.holdings && state.holdings.detail_rows) || [])]) {
      for (const r of src) {
        if (String(r.asset_id || '').trim().toUpperCase() === key && r.contract_multiplier != null && Number(r.contract_multiplier) > 0) {
          return String(r.contract_multiplier);
        }
      }
    }
    return null;
  }

  function holdingBrokerHint() {
    const value = $('holding-broker').value.normalize('NFKC').replace(/\s/g, '').toLowerCase();
    const hint = /^[([<{【「『《]*(?:futu|moomoo|富途)/u.test(value) ? '富途同步持仓为只读，无法手工维护' : '';
    $('holding-broker').setCustomValidity(hint);
  }
  $('holding-broker').addEventListener('input', () => { state.formDirty = true; holdingBrokerHint(); });

  function syncHoldingFormFields(triggerAuto = false) {
    const typeVal = $('holding-asset-type').value;
    const isOpt = typeVal === 'option';
    $('holding-multiplier-field').hidden = !isOpt;
    $('holding-cash-note').hidden = typeVal !== 'cash';
    if (triggerAuto && !holdingEditing) {
      if (!userTouchedAssetClass) {
        $('holding-asset-class').value = AUTO_CLASS_BY_TYPE[typeVal] || '';
      }
      if (!userTouchedCurrency) {
        const inferred = inferCurrency($('holding-asset-id').value, typeVal);
        $('holding-currency').value = inferred;
      }
      if (isOpt && !$('holding-contract-multiplier').value.trim()) {
        const known = lookupKnownOptionMultiplier($('holding-asset-id').value);
        if (known) {
          $('holding-contract-multiplier').value = known;
          $('holding-multiplier-hint').textContent = '已从账户既有合约元数据识别，可按需修改';
        } else {
          $('holding-multiplier-hint').textContent = '未知期权请填写真实正整数合约乘数，不提供默认值';
        }
      }
    }
  }

  $('holding-asset-type').addEventListener('change', () => { state.formDirty = true; syncHoldingFormFields(true); });
  $('holding-asset-id').addEventListener('input', () => {
    state.formDirty = true;
    const id = $('holding-asset-id').value.trim().toUpperCase();
    if (CASH_CODE_CURRENCY[id] && !holdingEditing) {
      $('holding-currency').value = CASH_CODE_CURRENCY[id];
    } else if (!holdingEditing && !userTouchedCurrency) {
      const inferred = inferCurrency(id, $('holding-asset-type').value);
      if (inferred) $('holding-currency').value = inferred;
    }
    if ($('holding-asset-type').value === 'option' && !holdingEditing && !$('holding-contract-multiplier').value.trim()) {
      const known = lookupKnownOptionMultiplier(id);
      if (known) {
        $('holding-contract-multiplier').value = known;
        $('holding-multiplier-hint').textContent = '已从账户既有合约元数据识别，可按需修改';
      }
    }
  });
  $('holding-asset-class').addEventListener('change', () => { state.formDirty = true; userTouchedAssetClass = true; });
  $('holding-currency').addEventListener('change', () => { state.formDirty = true; userTouchedCurrency = true; });
  $('holding-form').addEventListener('input', () => { state.formDirty = true; });

  function openHolding(row = null, triggerEl = null) {
    cashAccount = state.account;
    holdingEditing = row;
    userTouchedAssetClass = Boolean(row);
    userTouchedCurrency = Boolean(row);
    state.formDirty = false;
    $('holding-asset-class').querySelectorAll('[data-legacy]').forEach(o => o.remove());
    $('holding-asset-type').querySelectorAll('[data-legacy]').forEach(o => o.remove());
    $('holding-form').reset();

    if (row && row.asset_type && !Array.from($('holding-asset-type').options).some(o => o.value === row.asset_type)) {
      const opt = node('option', (ASSET_TYPE_LABELS[row.asset_type] || row.asset_type) + ' · 存量分类保留');
      opt.value = row.asset_type;
      opt.dataset.legacy = 'true';
      $('holding-asset-type').append(opt);
    }
    const legacyClass = row && row.asset_class && !Array.from($('holding-asset-class').options).some(o => o.value === row.asset_class);
    if (legacyClass) {
      const o = node('option', row.asset_class + ' · 旧值保留');
      o.value = row.asset_class;
      o.dataset.legacy = 'true';
      $('holding-asset-class').append(o);
    }

    $('holding-drawer-title').textContent = row ? '编辑持仓' : '新增持仓';
    if (row) {
      for (const key of ['broker', 'asset_id', 'asset_name', 'asset_type', 'currency', 'quantity', 'avg_cost', 'contract_multiplier', 'asset_class']) {
        const el = $('holding-' + key.replaceAll('_', '-'));
        if (el) el.value = row[key] ?? '';
      }
    } else {
      $('holding-asset-type').value = 'a_stock';
      $('holding-asset-class').value = '中国资产';
      $('holding-currency').value = 'CNY';
      $('holding-contract-multiplier').value = '';
    }
    $('holding-asset-id').readOnly = Boolean(row);
    $('holding-edit-code-note').hidden = !row;
    holdingBrokerHint();
    syncHoldingFormFields(false);
    showNotice('holding-drawer-notice', legacyClass ? '该记录的资产区域为旧值，可保持不变或重新选择。' : '');
    openModal(
      $('holding-drawer'),
      triggerEl || document.activeElement,
      $('holdings-table').closest('.table-scroll'),
      row ? $('holding-quantity') : $('holding-broker')
    );
  }

  $('holding-add-btn').addEventListener('click', () => openHolding(null, $('holding-add-btn')));

  async function refreshAfterHoldingWrite() {
    await Promise.all([loadManualHoldings(), loadHoldings(), refreshOverviewStatus()]);
  }

  $('holding-form').addEventListener('submit', event => {
    event.preventDefault();
    if ($('holding-save').disabled) return;
    cashBusy($('holding-save'), 'holding-drawer-notice', async () => {
      const broker = $('holding-broker').value.trim();
      const assetId = $('holding-asset-id').value.trim();
      const assetName = $('holding-asset-name').value.trim();
      const assetType = $('holding-asset-type').value;
      const currency = $('holding-currency').value;
      const quantity = $('holding-quantity').value.trim();
      if (!broker) { $('holding-broker').focus(); throw new Error('请填写券商名称'); }
      if (/^[([<{【「『《]*(?:futu|moomoo|富途)/u.test(broker.normalize('NFKC').replace(/\s/g, '').toLowerCase())) {
        $('holding-broker').focus();
        throw new Error('富途同步持仓为只读，无法手工维护');
      }
      if (!assetId) { $('holding-asset-id').focus(); throw new Error('请填写标的代码'); }
      if (assetId.toUpperCase() === 'CNY-FUTU-PENDING') { $('holding-asset-id').focus(); throw new Error('富途在途资产为只读，无法手工维护'); }
      if (!assetName) { $('holding-asset-name').focus(); throw new Error('请填写标的名称'); }
      if (!currency) { $('holding-currency').focus(); throw new Error('请选择交易币种'); }
      if (assetType === 'cash') {
        const expectedCcy = CASH_CODE_CURRENCY[assetId.toUpperCase()];
        if (!expectedCcy) { $('holding-asset-id').focus(); throw new Error('现金持仓代码需为 CNY-CASH、USD-CASH 或 HKD-CASH'); }
        if (expectedCcy !== currency) { $('holding-currency').focus(); throw new Error('现金标的代码与交易币种必须一致'); }
      }
      if (!quantity) { $('holding-quantity').focus(); throw new Error('请填写持有数量'); }
      if (assetType === 'option') {
        const mult = $('holding-contract-multiplier').value.trim();
        if (!/^[1-9]\d*$/.test(mult)) {
          $('holding-contract-multiplier').focus();
          throw new Error('期权持仓必须填写正整数合约乘数');
        }
      }
      const payload = {};
      for (const key of ['broker', 'asset_name', 'asset_type', 'currency', 'quantity', 'avg_cost', 'asset_class', 'reason']) {
        payload[key] = $('holding-' + key.replaceAll('_', '-')).value.trim() || null;
      }
      if (holdingEditing && $('holding-asset-class').selectedOptions[0]?.dataset.legacy) delete payload.asset_class;
      payload.contract_multiplier = assetType === 'option' ? $('holding-contract-multiplier').value.trim() : null;
      if (holdingEditing) payload.expected_row_version = holdingEditing.row_version;
      else payload.asset_id = assetId;
      const wasEditing = Boolean(holdingEditing);
      await cashWrite('manual-holdings' + (holdingEditing ? '/' + encodeURIComponent(holdingEditing.record_id) : ''), holdingEditing ? 'PATCH' : 'POST', payload);
      state.formDirty = false;
      $('holding-drawer').close();
      await refreshAfterHoldingWrite();
      showToast(wasEditing ? '已保存持仓修改' : '已新增持仓');
    });
  });

  function openHoldingDelete(row, triggerEl = null) {
    deleteDialogSeq += 1;
    deletePreviewSeq += 1;
    deletePreviewMeta = null;
    deletePreviewAuth = null;
    cashAccount = state.account;
    holdingDeleting = row;
    cashDeleting = null;
    $('delete-confirm-title').textContent = '删除手工持仓';
    $('cash-delete-summary').textContent = (row.asset_name || row.asset_id) + ' · ' + row.asset_id + ' · ' + row.broker;
    $('cash-delete-note').textContent = '立即移除，下次净值定稿时更新估值。如需保留记录，请改为编辑并将数量设为 0。';
    $('delete-reversal-wrap').hidden = true;
    $('delete-reversal-action').disabled = false;
    $('delete-preview-card').hidden = true;
    $('delete-preview-card').classList.remove('is-flat');
    $('delete-preview-card').replaceChildren();
    setDeleteRetry('');
    $('cash-delete-submit').textContent = '确认删除';
    $('cash-delete-submit').removeAttribute('aria-busy');
    $('cash-delete-submit').disabled = false;
    showNotice('cash-delete-notice', '');
    openModal($('delete-confirm-dialog'), triggerEl || document.activeElement, $('holdings-table').closest('.table-scroll'), $('delete-confirm-title'));
  }

  async function deleteManualHolding(capturedDialogSeq, targetHolding, reqAccount, reqGen) {
    if (!targetHolding) return;
    await cashWrite('manual-holdings/' + encodeURIComponent(targetHolding.record_id), 'DELETE', {
      expected_row_version: targetHolding.row_version,
      confirm: true,
    }, { allowSwitched: true, account: reqAccount });
    if (
      capturedDialogSeq === deleteDialogSeq
      && reqGen === state.generation
      && !cashDeleting
      && holdingDeleting === targetHolding
    ) {
      closeModal($('delete-confirm-dialog'));
      holdingDeleting = null;
    }
    if (reqAccount === state.account && reqGen === state.generation) {
      await refreshAfterHoldingWrite();
      showToast('已删除手工持仓', 'info', 2600, reqAccount);
    }
  }

  /* ============================================================================
   * Cash Flows: 3 Summary Cards, 6-Field Form, Auto-Preview Confirm & Unified Delete
   * ============================================================================ */
  let cashEditing = null, cashDeleting = null, cashEffect = null, cashPreview = null, cashRequestId = null;
  let pendingDuplicateKeys = new Set();
  let cashDrawerSeq = 0;
  let effectDialogSeq = 0;
  let effectPreviewSeq = 0;
  let deleteDialogSeq = 0;
  let deletePreviewSeq = 0;
  let recheckReqSeq = 0;
  let staleRefreshSeq = 0;
  let cashMutationSeq = 0;
  let cashDataAppliedSeq = 0;
  let activeCashLoadPromise = null;
  let deletePreviewMeta = null;
  let deletePreviewAuth = null;
  let deletePrevRow = null;
  let cashLastPreviewSummary = '';
  let effectWriting = false;
  let deleteWriting = false;
  const cashNotes = new Map();
  const cashRecordOpSeq = new Map();
  const fxReconcileInFlight = new Set();
  state.cashAppliedFilter = { year: '', type: '' };

  function noteKey(account, recordId) {
    return String(account || '') + ':' + String(recordId || '');
  }
  function nextCashRecordOpToken(account, recordId) {
    const key = noteKey(account, recordId);
    const next = ++cashMutationSeq;
    cashRecordOpSeq.set(key, next);
    return next;
  }
  function isCurrentCashRecordOp(account, recordId, opToken) {
    if (!opToken) return true;
    const key = noteKey(account, recordId);
    const latest = cashRecordOpSeq.get(key) || 0;
    return !latest || opToken >= latest;
  }
  function accountNotes(account = state.account) {
    return [...cashNotes.values()].filter(n => n.owner === account);
  }
  function setCashNote(note) {
    const key = noteKey(note.owner, note.recordId);
    if (note.opToken) {
      const latest = cashRecordOpSeq.get(key) || 0;
      if (latest && note.opToken < latest) return false;
      cashRecordOpSeq.set(key, note.opToken);
    }
    cashNotes.set(key, { ...note, key, expanded: Boolean(note.expanded), reading: Boolean(note.reading) });
    return true;
  }
  function clearCashNote(account, recordId) {
    cashNotes.delete(noteKey(account, recordId));
  }
  function clearCashNoteIfOp(account, recordId, opToken) {
    const key = noteKey(account, recordId);
    const live = cashNotes.get(key);
    if (live && live.opToken === opToken) {
      cashNotes.delete(key);
      return true;
    }
    return false;
  }
  function releaseInFlightCashNote(account, recordId, opToken) {
    if (!clearCashNoteIfOp(account, recordId, opToken)) return;
    if (account !== state.account) return;
    if (state.cashData) renderCashData(state.cashData);
    else renderCashReceipts();
  }
  function announceCashLive(text) {
    const live = $('cash-live');
    if (live) live.textContent = text || '';
  }

  function effectDuplicateKey(e) {
    return [e.flow_date || '', e.broker || '', e.flow_type || '', e.display_amount ?? '', e.currency || '', (e.remark || '').trim()].join('|');
  }

  function effectContextLabel(e, dupKeys) {
    const isPreviewBlocked = Boolean(e && (e.outcome_detail === 'preview_blocked' || (e.state === 'blocked' && e.outcome_kind === 'failed')));
    const blockedTag = isPreviewBlocked ? '预览受阻 · 需重新核对 · ' : '';
    const prefix = e.deleted
      ? ('删除核对 · ' + (blockedTag || (e.requires_external_action ? '待确认是否冲销余额 · ' : '仅确认闭环 · ')))
      : blockedTag;
    const parts = [];
    if (e.broker) parts.push(e.broker);
    if (e.flow_date) parts.push(e.flow_date);
    if (e.flow_type === 'DEPOSIT') parts.push('入金');
    else if (e.flow_type === 'WITHDRAW') parts.push('出金');
    if (e.display_amount !== null && e.display_amount !== undefined) {
      parts.push(fmtDecimal(e.display_amount, 2) + (e.currency ? NBSP + e.currency : ''));
    } else if (e.currency) {
      parts.push(e.currency);
    }
    if (e.remark && String(e.remark).trim()) parts.push(String(e.remark).trim());
    if (dupKeys && dupKeys.has(effectDuplicateKey(e)) && e.record_id) parts.push('#' + String(e.record_id).slice(-6));
    return prefix + parts.join(' · ');
  }

  function rowShortMeta(account, row) {
    const dir = row.flow_type === 'DEPOSIT' ? '入金' : row.flow_type === 'WITHDRAW' ? '出金' : (String(row.amount || '').startsWith('-') ? '出金' : '入金');
    const rawAmt = row.display_amount !== undefined && row.display_amount !== null ? row.display_amount : String(row.amount || '').replace(/^-/, '');
    const amtText = rawAmt !== '' && rawAmt !== null && rawAmt !== undefined ? (dir + NBSP + fmtDecimal(rawAmt, 2) + (row.currency ? NBSP + row.currency : '')) : '';
    const head = [account, row.flow_date || '', row.broker || ''].filter(Boolean).join(' · ');
    return { head, amtText };
  }

  function formatOutcomeBadge(row, effectsAvailable) {
    if (row.is_pending_reconcile) return { text: '汇率待补', cls: 'outcome-badge outcome-pending', warnIcon: true };
    const eff = row.latest_effect;
    if (eff) {
      const kind = eff.outcome_kind, detail = eff.outcome_detail;
      if (kind === 'balance_adjusted') return { text: '已调余额', cls: 'outcome-badge outcome-adjusted', warnIcon: false };
      if (kind === 'record_only') {
        if (detail === 'already_reflected') return { text: '余额已含', cls: 'outcome-badge outcome-record', warnIcon: false };
        if (detail === 'futu_record_only') return { text: '已核对 · 富途同步', cls: 'outcome-badge outcome-record', warnIcon: false };
        if (detail === 'no_balance_change') return { text: '仅记录', cls: 'outcome-badge outcome-record', warnIcon: false };
        return { text: '仅记录', cls: 'outcome-badge outcome-record', warnIcon: false };
      }
      if (kind === 'applying') return { text: '处理中', cls: 'outcome-badge outcome-pending', warnIcon: true };
      if (kind === 'failed') {
        return { text: detail === 'compensation_pending' ? '失败 · 待人工核查' : '失败 · 待核查', cls: 'outcome-badge outcome-failed', warnIcon: true };
      }
      return { text: '待处理', cls: 'outcome-badge outcome-pending', warnIcon: true };
    }
    if (!effectsAvailable) return null;
    return { text: '待扫描', cls: 'outcome-badge outcome-pending', warnIcon: true };
  }

  function updateCashFormNotes() {
    const ccy = $('cash-currency').value;
    $('cash-amount-ccy').textContent = ccy;
    if (ccy === 'CNY') {
      $('cash-fx-note').textContent = '人民币固定汇率为 1，保存后自动计算折合人民币。';
    } else {
      $('cash-fx-note').textContent = '系统将按资金日期自动获取 ' + ccy + '/CNY 历史汇率并记录来源；如当日确认无报价则采用此前最近有效报价日；如暂缺报价将先保存原币并标为待补，后台自动重试补齐，未补齐前暂停本账户正式净值写入。';
    }
    const base = cashEditing
      ? '修改流水会重新核验汇率与现金影响，不会自动重算历史净值；未完成确认前将暂停该账户后续正式净值写入。'
      : '保存后仅登记外部出入金流水并留存审计记录，不会自动重算历史净值，也不会直接修改券商现金余额。';
    const futu = $('cash-broker').value.trim() === '富途' ? ' 富途余额由账户同步更新，登记外部出入金不会二次调整富途现金余额。' : '';
    $('cash-effect-note').textContent = base + futu;
  }

  function formatCashFlowBrief(row, offFilter = false) {
    const dirLbl = formatCashFlowDirLabel(row);
    const signedPrefix = dirLbl === '入金' ? '+' : dirLbl === '出金' ? '-' : '';
    const absTxt = fmtDecimal(String(row.amount || '').replace(/^-/, ''), 2);
    const remarkTxt = (row.remark || '').trim();
    const core = [row.flow_date, row.broker, dirLbl + ' ' + signedPrefix + absTxt + NBSP + row.currency].filter(Boolean).join(' · ');
    return core + (remarkTxt ? (' · ' + remarkTxt) : '') + (offFilter ? '（当前筛选外）' : '');
  }

  async function fetchUnfilteredCashRows(owner, reqGen, isStale) {
    const hasFilter = Boolean(state.cashAppliedFilter && (state.cashAppliedFilter.year || state.cashAppliedFilter.type));
    let allRows = (state.cashData && state.cashData.items) || [];
    let unfilteredOk = !hasFilter;
    if (hasFilter) {
      try {
        const freshAll = await api('/api/accounts/' + encodeURIComponent(owner) + '/cash-flows', reqGen);
        if (isStale()) return null;
        if (freshAll && Array.isArray(freshAll.items)) {
          allRows = freshAll.items;
          unfilteredOk = true;
        }
      } catch (_err) {
        if (isStale()) return null;
        unfilteredOk = false;
      }
    }
    return { allRows, unfilteredOk };
  }

  function focusPendingEffectButton(effectId, fallbackRecordId = '') {
    const btn = $('cash-pending') && $('cash-pending').querySelector('button[data-effect-id="' + effectId + '"]');
    if (isCashFocusTargetUsable(btn)) {
      btn.scrollIntoView({ behavior: (isPcViewport() && prefersReducedMotion()) ? 'auto' : 'smooth', block: 'nearest' });
      btn.focus({ preventScroll: true });
      return true;
    }
    if (fallbackRecordId) return restoreCashFocusAfterResolve(fallbackRecordId);
    return false;
  }

  function renderCashDrawerExternalReject() {
    const host = $('cash-drawer-external-reject');
    if (!host) return;
    host.replaceChildren();
    if (!$('cash-drawer').open) {
      host.hidden = true;
      return;
    }
    const items = accountNotes(state.account).filter(n => n.kind === 'write_rejected' || n.kind === 'create_uncertain');
    if (!items.length) {
      host.hidden = true;
      return;
    }
    for (const note of items) {
      const isUncertainCreate = note.kind === 'create_uncertain';
      const row = node('div', undefined, 'cf-external-reject-row');
      const textCol = node('div', undefined, 'cf-external-reject-text');
      const prefix = isUncertainCreate
        ? '上一笔新增待核实'
        : (note.rejectKind === 'edit' ? '上一笔修改' : '上一笔新增');
      const rawId = (note.meta && note.meta.identity) || [note.meta && note.meta.head, note.meta && note.meta.amtText].filter(Boolean).join(' · ');
      const idLine = rawId ? (prefix + ' · ' + rawId) : prefix;
      textCol.append(node('span', idLine, 'cf-external-reject-id'));
      let secondLine = note.shortReason || note.label || '未保存';
      let secondMuted = false;
      if (note.viewError) {
        secondLine = note.viewError;
      } else if (isUncertainCreate && note.latestSummary) {
        secondLine = note.latestSummary;
      } else if (!isUncertainCreate && note.viewedLatest && note.latestSummary) {
        secondLine = note.latestSummary;
        secondMuted = true;
      }
      textCol.append(node('span', secondLine, 'cf-external-reject-reason' + (secondMuted ? ' is-muted' : '')));

      let btnLabel = note.actionLabel || '查看最新版';
      if (note.reading) {
        btnLabel = '读取中…';
      } else if (isUncertainCreate) {
        btnLabel = note.latestSummary || note.viewError ? '重新核对' : (note.actionLabel || '刷新核对');
      } else if (note.viewError) {
        btnLabel = '重试查看';
      } else if (note.viewedLatest) {
        btnLabel = '知道了';
      }
      const actBtn = node('button', btnLabel, 'cf-external-reject-action');
      actBtn.type = 'button';
      actBtn.disabled = Boolean(note.reading);
      actBtn.addEventListener('click', async () => {
        if (note.reading) return;
        if (!isUncertainCreate && note.viewedLatest) {
          clearCashNote(note.owner, note.recordId);
          if (state.cashData) renderCashData(state.cashData);
          else renderCashReceipts();
          renderCashDrawerExternalReject();
          return;
        }
        const owner = note.owner;
        const reqGen = state.generation;
        const token = ++recheckReqSeq;
        note.reading = true;
        note.readingToken = token;
        note.viewError = '';
        renderCashDrawerExternalReject();

        const isStaleView = () => (
          owner !== state.account
          || reqGen !== state.generation
          || cashNotes.get(note.key) !== note
          || note.readingToken !== token
        );

        const viewOk = await refreshAfterCashMutation(false);
        if (isStaleView()) return;
        if (!viewOk) {
          note.reading = false;
          note.readingToken = 0;
          note.viewedLatest = false;
          note.viewError = (note.shortReason || note.label || '未保存') + ' · 读取失败，请重试';
          renderCashDrawerExternalReject();
          return;
        }

        const fetched = await fetchUnfilteredCashRows(owner, reqGen, isStaleView);
        if (!fetched) return;
        const { allRows, unfilteredOk } = fetched;
        note.reading = false;
        note.readingToken = 0;
        const filteredIds = new Set(((state.cashData && state.cashData.items) || []).map(r => r.record_id));
        const fmtMatched = m => formatCashFlowBrief(m, !filteredIds.has(m.record_id));

        if (isUncertainCreate) {
          const matches = note.expectedFacts
            ? allRows.filter(r => cashRowMatchesDedupIdentity(r, note.expectedFacts, owner))
            : [];
          if (!unfilteredOk && matches.length === 0) {
            note.latestSummary = '当前仅核对了筛选范围，请清空筛选后人工核对，勿重复录入';
          } else if (matches.length === 1) {
            note.latestSummary = '已见同要素流水 · ' + fmtMatched(matches[0]) + '，可能已入账，请核对，勿重复录入';
          } else if (matches.length > 1) {
            note.latestSummary = '列表存在多笔同要素流水，无法确认本次是否已入账，请人工核对，勿重复录入';
          } else {
            note.latestSummary = '暂未在列表查到该笔流水，仍不能排除已提交，请人工核对，勿盲目重录';
          }
          note.detail = note.latestSummary;
        } else if (note.rejectKind === 'edit') {
          const matched = allRows.find(r => r.record_id === note.recordId) || null;
          note.viewedLatest = true;
          if (matched) {
            note.latestSummary = '最新版 · ' + fmtMatched(matched);
          } else if (!unfilteredOk) {
            note.latestSummary = '当前仅刷新了筛选范围，未见该笔流水，请清空筛选后核对';
          } else {
            note.latestSummary = '未在账户列表中找到该笔流水，请核对是否已删除';
          }
        } else {
          const matches = note.expectedFacts
            ? allRows.filter(r => cashRowMatchesDedupIdentity(r, note.expectedFacts, owner))
            : [];
          note.viewedLatest = true;
          if (matches.length === 1) {
            note.latestSummary = '原流水 · ' + fmtMatched(matches[0]);
          } else if (matches.length > 1) {
            note.latestSummary = '账户内存在多笔同要素流水，请关闭后在列表核对';
          } else if (!unfilteredOk) {
            note.latestSummary = '当前仅刷新了筛选范围，未找到原流水，请清空筛选后核对';
          } else {
            note.latestSummary = '未找到完全一致的原流水，请关闭后核对列表';
          }
        }
        renderCashReceipts();
        renderCashDrawerExternalReject();
      });
      row.append(textCol, actBtn);
      host.append(row);
    }
    host.hidden = false;
  }

  $('cash-drawer').addEventListener('close', () => {
    if ($('cash-drawer').open) return;
    cashDrawerSeq += 1;
    cashEditing = null;
    cashRequestId = null;
    state.formDirty = false;
    $('cash-save').disabled = false;
    $('cash-save').removeAttribute('aria-busy');
    if ($('cash-drawer-external-reject')) {
      $('cash-drawer-external-reject').replaceChildren();
      $('cash-drawer-external-reject').hidden = true;
    }
  });

  function openCash(direction, row = null, triggerEl = null) {
    if (row && cashNotes.has(noteKey(state.account, row.record_id))) return;
    cashDrawerSeq += 1;
    cashEditing = row;
    state.formDirty = false;
    cashRequestId = crypto.randomUUID
      ? crypto.randomUUID()
      : Array.from(crypto.getRandomValues(new Uint8Array(16)), v => v.toString(16).padStart(2, '0')).join('');
    $('cash-form').reset();
    $('cash-save').disabled = false;
    $('cash-save').removeAttribute('aria-busy');
    $('cash-drawer-title').textContent = row ? '编辑现金流' : direction === 'DEPOSIT' ? '记录入金' : '记录出金';
    $('cash-date').value = row
      ? row.flow_date
      : new Intl.DateTimeFormat('en-CA', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' }).format(new Date());
    $('cash-direction').value = row ? (String(row.amount).startsWith('-') ? 'WITHDRAW' : 'DEPOSIT') : direction;
    if (row) {
      $('cash-broker').value = row.broker || '';
      $('cash-currency').value = row.currency || 'CNY';
      $('cash-amount').value = String(row.amount || '').replace(/^-/, '');
      $('cash-remark').value = row.remark || '';
    }
    showNotice('cash-drawer-notice', '');
    updateCashFormNotes();
    openModal($('cash-drawer'), triggerEl || document.activeElement, $('cash-table').closest('.table-scroll'), $('cash-date'));
    renderCashDrawerExternalReject();
  }

  $('cash-add-deposit-btn').addEventListener('click', () => openCash('DEPOSIT', null, $('cash-add-deposit-btn')));
  $('cash-add-withdraw-btn').addEventListener('click', () => openCash('WITHDRAW', null, $('cash-add-withdraw-btn')));
  $('cash-currency').addEventListener('change', () => { state.formDirty = true; updateCashFormNotes(); });
  $('cash-broker').addEventListener('input', () => { state.formDirty = true; updateCashFormNotes(); });
  $('cash-form').addEventListener('input', () => { state.formDirty = true; });
  document.querySelectorAll('[data-close]').forEach(b => b.addEventListener('click', () => {
    const dlgId = b.dataset.close;
    if ((dlgId === 'effect-confirm-dialog' && effectWriting) || (dlgId === 'delete-confirm-dialog' && deleteWriting)) return;
    closeModal($(dlgId));
  }));

  async function cashWrite(resource, method, payload, opts = {}) {
    const reqAccount = (opts && opts.account) || state.account;
    const reqGen = state.generation;
    const allowSwitched = Boolean(opts && opts.allowSwitched);
    const isSwitched = () => (reqAccount !== state.account || reqGen !== state.generation);
    if (!(opts && opts.account) && cashAccount !== reqAccount) throw new Error('账户已切换，请关闭后重新打开表单');
    const urlPath = '/api/accounts/' + encodeURIComponent(reqAccount) + '/' + resource;
    let response;
    try {
      response = await fetch(urlPath, {
        method,
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content,
        },
        body: JSON.stringify(payload),
      });
    } catch (_err) {
      const switched = isSwitched();
      const err = new Error('写入服务暂不可用，请稍后重试，只读页面不受影响');
      err.code = (!allowSwitched && switched) ? 'ACCOUNT_SWITCHED' : 'NETWORK_ERROR';
      err.ambiguous = true;
      err.switched = switched;
      throw err;
    }
    let data;
    try {
      data = await response.json();
    } catch (_err) {
      const switched = isSwitched();
      const err = new Error('写入服务暂不可用，请稍后重试，只读页面不受影响');
      err.code = (!allowSwitched && switched) ? 'ACCOUNT_SWITCHED' : 'NON_JSON_RESPONSE';
      err.ambiguous = true;
      err.switched = switched;
      throw err;
    }
    const switched = isSwitched();
    if (response.status === 401) {
      if (!switched) location.assign('/login?login=expired');
      const err = new Error(switched ? '账户已切换，本次操作结果已忽略' : '请先登录');
      err.code = switched ? 'ACCOUNT_SWITCHED' : 'UNAUTHORIZED';
      err.switched = switched;
      throw err;
    }
    if (switched && !allowSwitched) {
      const err = new Error('账户已切换，本次操作结果已忽略');
      err.code = 'ACCOUNT_SWITCHED';
      err.switched = true;
      throw err;
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      const err = new Error('写入服务暂不可用，请稍后重试，只读页面不受影响');
      err.code = 'INVALID_RESPONSE';
      err.ambiguous = true;
      err.switched = switched;
      throw err;
    }
    if (!response.ok || data.success === false) {
      const code = data.error_code || '';
      const err = new Error(data.message || '保存未完成，请重新核对');
      err.code = code;
      err.switched = switched;
      err.ambiguous = response.status >= 500 && code !== 'WRITE_BACKEND_QUIESCING' && code !== 'UNSUPPORTED_STORAGE_BACKEND';
      throw err;
    }
    return { status: response.status, data };
  }

  async function waitForAppliedCashLoad(reqGen, beforeAppliedSeq, loadPromise) {
    let cur = loadPromise;
    try {
      const res = await cur;
      if (reqGen !== state.generation) return false;
      if (res === 'applied') return true;
    } catch (_err) {
      return false;
    }
    while (reqGen === state.generation && cashDataAppliedSeq === beforeAppliedSeq) {
      const latest = activeCashLoadPromise;
      if (!latest || latest === cur) break;
      cur = latest;
      try {
        const nextRes = await cur;
        if (nextRes === 'applied') return reqGen === state.generation;
      } catch (_err) {
        return false;
      }
    }
    return reqGen === state.generation && cashDataAppliedSeq > beforeAppliedSeq;
  }

  function composeRefreshFailDetail(note, retryError = false) {
    const base = (note && note.provenSummary) ? (note.provenSummary + '。') : '';
    const suffix = retryError
      ? '再次刷新列表仍失败，请稍后重试，无需再次提交。'
      : '当前列表刷新失败，只需刷新列表，无需再次提交。';
    return base + suffix;
  }

  async function settleCashWriteMutation({
    owner,
    recordId,
    opToken = 0,
    includeHoldings = true,
    noteSpec,
    clearOnSuccess = false,
    handoffDeletedPending = false,
    toastMsg = '',
    toastKind = 'info',
    refreshFailLabel = '已完成 · 刷新失败',
    provenSummary = '',
  }) {
    const key = noteKey(owner, recordId);
    const token = opToken || nextCashRecordOpToken(owner, recordId);
    if (!isCurrentCashRecordOp(owner, recordId, token)) return;

    if (owner !== state.account) {
      if (clearOnSuccess) {
        clearCashNoteIfOp(owner, recordId, token);
        return;
      }
      const persisted = {
        owner,
        recordId,
        opToken: token,
        provenSummary,
        ...noteSpec,
        inFlightWrite: false,
        reading: false,
        transientRefresh: false,
        pendingHandoff: false,
      };
      if (handoffDeletedPending) {
        persisted.kind = 'delete_scan';
        persisted.type = 'processing';
        persisted.label = '已删除 · 待核对';
        persisted.detail = '流水已删除，冲销仍待核对。请重新检查以核对冲销待办，无需再次删除。';
      }
      setCashNote(persisted);
      return;
    }

    const settleGen = state.generation;
    if (!setCashNote({
      owner,
      recordId,
      opToken: token,
      provenSummary,
      inFlightWrite: false,
      transientRefresh: Boolean(clearOnSuccess),
      pendingHandoff: Boolean(handoffDeletedPending),
      ...noteSpec,
    })) {
      return;
    }
    renderCashReceipts();

    const refreshed = await refreshAfterCashMutation(includeHoldings);
    if (owner !== state.account || settleGen !== state.generation) return;
    const liveNote = cashNotes.get(key);
    if (!liveNote || liveNote.opToken !== token) return;

    liveNote.transientRefresh = false;
    liveNote.pendingHandoff = false;
    if (handoffDeletedPending) {
      liveNote.reading = false;
      if (!refreshed) {
        liveNote.kind = 'delete_reconcile_refresh';
        liveNote.type = 'refresh';
        liveNote.label = '已删除 · 刷新失败';
        liveNote.provenSummary = '流水已删除，冲销仍待核对';
        liveNote.baseDetail = '';
        liveNote.detail = composeRefreshFailDetail(liveNote, false);
        renderCashReceipts();
        return;
      }
      const outcome = evaluateDeletedPendingEffect(liveNote, owner, state.cashData || {});
      if (state.cashData) renderCashData(state.cashData);
      else renderCashReceipts();
      if (outcome.handedOff && outcome.matched) {
        if (!document.querySelector('dialog[open]')) {
          const ae = document.activeElement;
          const userMovedElsewhere = Boolean(ae && ae !== document.body && ae !== document.documentElement && !ae.closest('#cash-table, #cash-receipt-feed, #cash-pending'));
          if (!userMovedElsewhere) focusPendingEffectButton(outcome.matched.effect_id);
        }
        showToast(toastMsg || '已删除流水，请完成删除核对', 'warn', 2600, owner);
      }
      return;
    }

    if (clearOnSuccess) {
      liveNote.reading = false;
      if (refreshed) {
        clearCashNote(owner, recordId);
        if (state.cashData) renderCashData(state.cashData);
        else renderCashReceipts();
        if (toastMsg) showToast(toastMsg, toastKind, 2600, owner);
        return;
      }
      liveNote.kind = 'refresh';
      liveNote.type = 'refresh';
      liveNote.label = refreshFailLabel;
      liveNote.detail = composeRefreshFailDetail(liveNote, false);
      renderCashReceipts();
      return;
    }

    const hadStaleFlag = Boolean(liveNote.listRefreshFailed);
    const wasReading = Boolean(liveNote.reading && !liveNote.readingToken);
    if (!liveNote.readingToken) liveNote.reading = false;
    if (!refreshed) {
      liveNote.listRefreshFailed = true;
      liveNote.baseDetail = liveNote.baseDetail || liveNote.detail;
      liveNote.detail = liveNote.baseDetail + ' 当前汇总和列表刷新失败，页面读数仍为旧数据，请刷新列表后再核对。';
      renderCashReceipts();
    } else if (hadStaleFlag || wasReading) {
      liveNote.listRefreshFailed = false;
      renderCashReceipts();
    }
  }

  async function refreshAfterCashMutation(includeHoldings = true) {
    const reqGen = state.generation;
    const beforeAppliedSeq = cashDataAppliedSeq;
    try {
      const cashLoad = loadCash();
      const tasks = [
        waitForAppliedCashLoad(reqGen, beforeAppliedSeq, cashLoad),
        refreshOverviewStatus().catch(() => false),
      ];
      if (includeHoldings) {
        tasks.push(loadHoldings().catch(() => {}), loadManualHoldings().catch(() => {}));
      }
      const [cashFresh] = await Promise.all(tasks);
      return Boolean(cashFresh && reqGen === state.generation);
    } catch (_err) {
      return false;
    }
  }

  async function cashBusy(button, notice, action, opts = {}) {
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    showNotice(notice, '');
    try { await action(); } catch (err) {
      if (!(opts.isStale && opts.isStale())) showNotice(notice, err.message);
    }
    finally {
      if (opts.isStale && opts.isStale()) return;
      button.removeAttribute('aria-busy');
      button.disabled = false;
    }
  }

  $('cash-form').addEventListener('submit', async event => {
    event.preventDefault();
    const saveBtn = $('cash-save');
    if (saveBtn.disabled) return;
    const flowDate = $('cash-date').value;
    const broker = $('cash-broker').value.trim();
    const amount = $('cash-amount').value.trim();
    if (!flowDate) { $('cash-date').focus(); showNotice('cash-drawer-notice', '请选择资金日期'); return; }
    if (!broker) { $('cash-broker').focus(); showNotice('cash-drawer-notice', '请填写券商账户'); return; }
    if (!amount) { $('cash-amount').focus(); showNotice('cash-drawer-notice', '请填写金额'); return; }

    const capturedDrawerSeq = cashDrawerSeq;
    const reqAccount = state.account;
    const reqGen = state.generation;
    const isEdit = Boolean(cashEditing);
    const editedRow = cashEditing;
    const submittedRequestId = cashRequestId;
    const isSameCashDrawer = () => (
      $('cash-drawer').open
      && capturedDrawerSeq === cashDrawerSeq
      && reqAccount === state.account
      && reqGen === state.generation
    );
    if (isEdit && editedRow && cashNotes.has(noteKey(reqAccount, editedRow.record_id))) return;

    const payload = {
      flow_date: flowDate,
      broker,
      direction: $('cash-direction').value,
      amount,
      currency: $('cash-currency').value,
      remark: $('cash-remark').value.trim() || null,
    };
    const priorEff = isEdit ? (editedRow.latest_effect || null) : null;
    const expectedFacts = {
      flow_date: flowDate,
      broker,
      flow_type: payload.direction,
      currency: payload.currency,
      abs_amount: parseOptionalDecimal(amount),
      remark: payload.remark || '',
    };
    if (isEdit) {
      payload.expected_updated_at_utc = editedRow.updated_at_utc;
    } else {
      payload.client_request_id = submittedRequestId;
    }
    const meta = rowShortMeta(reqAccount, {
      flow_date: flowDate,
      broker,
      flow_type: payload.direction,
      amount,
      currency: payload.currency,
    });
    meta.identity = [broker, flowDate, fmtDecimal(String(amount).replace(/^-/, ''), 2) + NBSP + payload.currency].filter(Boolean).join(' · ');
    const opToken = (isEdit && editedRow)
      ? nextCashRecordOpToken(reqAccount, editedRow.record_id)
      : ++cashMutationSeq;

    saveBtn.disabled = true;
    saveBtn.setAttribute('aria-busy', 'true');
    showNotice('cash-drawer-notice', '');
    if (isEdit && editedRow) {
      setCashNote({
        owner: reqAccount,
        recordId: editedRow.record_id,
        opToken,
        inFlightWrite: true,
        reading: true,
        kind: 'edit_inflight',
        type: 'processing',
        label: '保存中',
        detail: '正在提交修改，请稍候，勿重复提交。',
        meta,
      });
      renderCashReceipts();
    }

    let writeResp = null;
    let writeErr = null;
    try {
      writeResp = await cashWrite(
        'cash-flows' + (isEdit ? '/' + encodeURIComponent(editedRow.record_id) : ''),
        isEdit ? 'PATCH' : 'POST',
        payload,
        { allowSwitched: true, account: reqAccount }
      );
    } catch (err) {
      writeErr = err;
    } finally {
      if (isSameCashDrawer()) {
        saveBtn.removeAttribute('aria-busy');
        saveBtn.disabled = false;
      }
    }

    if (writeErr) {
      if (writeErr.ambiguous && isEdit && editedRow && editedRow.record_id) {
        if (isSameCashDrawer()) {
          state.formDirty = false;
          cashRequestId = null;
          closeModal($('cash-drawer'));
        }
        if (isCurrentCashRecordOp(reqAccount, editedRow.record_id, opToken)) {
          setCashNote({
            owner: reqAccount,
            recordId: editedRow.record_id,
            opToken,
            inFlightWrite: false,
            reading: false,
            kind: 'edit_uncertain',
            priorEffectId: priorEff ? (priorEff.effect_id || null) : null,
            priorEffectVersion: priorEff ? (priorEff.version ?? null) : null,
            expectedFacts,
            type: 'alert',
            label: '修改结果待核实',
            detail: '未收到修改保存结果，修改可能已生效。请先重新检查，勿重复提交。',
            meta,
          });
          if (reqAccount === state.account) renderCashReceipts();
        }
        return;
      }
      if (isSameCashDrawer()) {
        if (isEdit && editedRow && editedRow.record_id) {
          releaseInFlightCashNote(reqAccount, editedRow.record_id, opToken);
        }
        showNotice('cash-drawer-notice', writeErr.message || '保存未完成，请重新核对');
        return;
      }
      if (writeErr.ambiguous && !isEdit) {
        const createKeyId = '__create_' + (submittedRequestId || opToken);
        setCashNote({
          owner: reqAccount,
          recordId: createKeyId,
          opToken,
          inFlightWrite: false,
          reading: false,
          kind: 'create_uncertain',
          rejectKind: 'create',
          expectedFacts,
          type: 'alert',
          label: '新增结果待核实',
          shortReason: '未收到保存结果，请核对',
          actionLabel: '刷新核对',
          detail: '未收到新增流水结果，可能已入账。请先刷新列表核实后再决定是否重新录入，勿盲目重复提交。',
          meta,
        });
        if (reqAccount === state.account) {
          renderCashReceipts();
          renderCashDrawerExternalReject();
        }
        return;
      }
      const rejectId = (isEdit && editedRow && editedRow.record_id)
        ? editedRow.record_id
        : ('__create_' + (submittedRequestId || opToken));
      if (isCurrentCashRecordOp(reqAccount, rejectId, opToken)) {
        const isVerConflict = writeErr.code === 'VERSION_CONFLICT';
        const isDupConflict = writeErr.code === 'CASH_FLOW_DUPLICATE';
        const shortReason = isEdit
          ? (isVerConflict ? '版本冲突，未保存' : (writeErr.message || '修改未保存'))
          : (isDupConflict ? '流水重复，未新增' : (writeErr.message || '新增未保存'));
        const actionLabel = isEdit ? '查看最新版' : (isDupConflict ? '查看原流水' : '刷新列表');
        setCashNote({
          owner: reqAccount,
          recordId: rejectId,
          opToken,
          inFlightWrite: false,
          reading: false,
          kind: 'write_rejected',
          rejectKind: isEdit ? 'edit' : 'create',
          expectedFacts,
          type: 'alert',
          label: isEdit ? '修改未保存' : '新增未保存',
          shortReason,
          actionLabel,
          viewedLatest: false,
          latestSummary: '',
          detail: (writeErr.message || shortReason) + ' 本次提交未生效，可刷新查看最新记录后重新操作。',
          meta,
        });
        if (reqAccount === state.account) {
          renderCashReceipts();
          renderCashDrawerExternalReject();
        }
      }
      return;
    }

    const { status, data: result } = writeResp;
    const recordId = result.record_id || (editedRow && editedRow.record_id) || ('cf-' + Date.now());
    const sameDrawer = isSameCashDrawer();
    if (sameDrawer) {
      state.formDirty = false;
      cashRequestId = null;
    }

    if (status === 202 || result.discovery_status === 'pending_scan') {
      void settleCashWriteMutation({
        owner: reqAccount,
        recordId,
        opToken,
        includeHoldings: false,
        clearOnSuccess: false,
        noteSpec: {
          kind: isEdit ? 'edit_scan' : 'create_scan',
          priorEffectId: priorEff ? (priorEff.effect_id || null) : null,
          priorEffectVersion: priorEff ? (priorEff.version ?? null) : null,
          expectedFacts,
          type: 'processing',
          label: isEdit ? '修改已保存 · 等待扫描' : '已保存 · 等待扫描',
          detail: isEdit
            ? '修改已保存，新现金影响待扫描。请稍后重新检查。'
            : '流水已保存，现金影响待扫描。请稍后重新检查。',
          meta,
        },
      });
      if (sameDrawer) closeModal($('cash-drawer'));
      return;
    }

    const isPendingFx = result.fx_status === 'pending_fx' || result.discovery_status === 'pending_fx';
    const savedSummary = isPendingFx
      ? '已保存原币流水，汇率待补'
      : (result.replayed ? '此前已保存，未重复入账' : (isEdit ? '修改已保存' : '流水已保存'));
    const toastMsg = isPendingFx
      ? '已保存原币，汇率待补'
      : (result.replayed ? '此前已保存，未重复入账' : (isEdit ? '已保存修改' : '流水已保存'));
    void settleCashWriteMutation({
      owner: reqAccount,
      recordId,
      opToken,
      includeHoldings: false,
      clearOnSuccess: true,
      toastMsg,
      toastKind: isPendingFx ? 'warn' : 'info',
      refreshFailLabel: '已保存 · 刷新失败',
      provenSummary: savedSummary,
      noteSpec: {
        kind: 'refresh',
        type: 'refresh',
        label: '已保存 · 刷新中',
        detail: savedSummary + '，正在刷新列表…',
        reading: true,
        meta,
      },
    });
    if (sameDrawer) closeModal($('cash-drawer'));
  });

  /* Per-Target Lossless Balance Preview (Items 01, 02, 16, 17) */
  function renderBalanceRows(container, targetRows, headline, opts = {}) {
    container.replaceChildren();
    if (headline) container.append(node('p', headline, 'cf-preview-head'));
    const beforeLabel = opts.beforeLabel || '原余额';
    const afterLabel = opts.afterLabel || '预计余额';
    const isReversal = Boolean(opts.isReversal);
    const simpleFlowType = opts.simpleFlowType || '';
    const rows = Array.isArray(targetRows) ? targetRows : [];
    let hasMissing = false;
    let hasNegativeAdjusted = false;
    for (const row of rows) {
      const target = row.target || {};
      const broker = target.broker || row.broker || '';
      const currency = target.currency || row.currency || '';
      const beforeQty = parseOptionalDecimal(row.before ? row.before.quantity : undefined);
      const afterQty = parseOptionalDecimal(row.target_quantity);
      const actualDelta = (beforeQty !== null && afterQty !== null) ? decimalSub(afterQty, beforeQty) : null;
      if (beforeQty === null || afterQty === null || actualDelta === null) hasMissing = true;
      if (afterQty !== null && decimalSign(afterQty) < 0 && actualDelta !== null && decimalSign(actualDelta) !== 0) {
        hasNegativeAdjusted = true;
      }

      const wrap = node('div', undefined, 'cf-target');
      const titleParts = [];
      if (target.account && target.account !== state.account) titleParts.push(target.account);
      if (broker) titleParts.push(broker);
      if (currency) titleParts.push(currency);
      wrap.append(node('strong', titleParts.join(' · ') || '现金账户', 'cf-target-title'));

      const beforeText = beforeQty !== null ? fmtDecimal(beforeQty, 2) + (currency ? NBSP + currency : '') : '—';
      const deltaSign = actualDelta !== null ? decimalSign(actualDelta) : 0;
      const deltaText = actualDelta !== null
        ? ((deltaSign > 0 ? '+' : '') + fmtDecimal(actualDelta, 2) + (currency ? NBSP + currency : ''))
        : '—';
      const afterText = afterQty !== null ? fmtDecimal(afterQty, 2) + (currency ? NBSP + currency : '') : '—';
      let rowDeltaLabel = '本次变动';
      if (actualDelta !== null && deltaSign !== 0) {
        if (isReversal) {
          rowDeltaLabel = '冲销';
        } else if (rows.length === 1 && simpleFlowType === 'DEPOSIT' && deltaSign > 0) {
          rowDeltaLabel = '入金';
        } else if (rows.length === 1 && simpleFlowType === 'WITHDRAW' && deltaSign < 0) {
          rowDeltaLabel = '出金';
        }
      }

      const line1 = node('div', undefined, 'cf-line');
      line1.append(node('span', beforeLabel), node('b', beforeText));
      const line2 = node('div', undefined, 'cf-line');
      line2.append(node('span', rowDeltaLabel), node('b', deltaText));
      const line3 = node('div', undefined, 'cf-total');
      const totalLabel = node('span', afterLabel);
      const arrowWrap = node('span', undefined, 'impact-arrow');
      arrowWrap.append(icon('arrow-right', { size: 16 }));
      line3.append(totalLabel, arrowWrap, node('strong', afterText));
      wrap.append(line1, line2, line3);
      container.append(wrap);
    }
    container.hidden = !headline && !rows.length;
    return { hasMissing, hasNegativeAdjusted };
  }

  /* Unified Delete + Reversal Single Modal (Preview First, One Confirmation) */
  function setDeleteRetry(label, mode = 'preview') {
    setModalRetry('delete', label, mode);
  }

  function renderDeleteReversalPrompt(targetRow, card) {
    const isFutu = targetRow.broker === '富途';
    card.classList.add('is-flat');
    card.replaceChildren(node('p', isFutu
      ? '富途现金余额本身不参与冲销；该笔流水此前曾调整过原手工券商余额，请先选择是否同步冲销原手工现金余额以预览变更结果。'
      : '该笔流水此前已调整过手工现金余额，请先选择是否同步冲销现金余额以预览变更结果。'));
    card.hidden = false;
  }

  function lockDeleteDialog(locked) {
    deleteWriting = locked;
    $('delete-reversal-action').disabled = locked;
    $('cash-delete-submit').disabled = locked;
    $('cash-delete-submit').textContent = locked ? '删除中…' : '确认删除';
    $('delete-confirm-dialog').querySelectorAll('[data-close]').forEach(btn => { btn.disabled = locked; });
  }

  $('delete-confirm-dialog').addEventListener('cancel', e => {
    if (deleteWriting) e.preventDefault();
  });

  async function runDeletePreview(action) {
    const seq = ++deletePreviewSeq;
    const dialogSeq = deleteDialogSeq;
    const reqGen = state.generation;
    const reqAccount = state.account;
    const targetRow = cashDeleting;
    const card = $('delete-preview-card');
    const submitBtn = $('cash-delete-submit');
    deletePreviewAuth = null;
    showNotice('cash-delete-notice', '');
    setDeleteRetry('');
    if (!targetRow || holdingDeleting) return;
    if (deletePreviewMeta && deletePreviewMeta.requires_reversal_choice && !action) {
      renderDeleteReversalPrompt(targetRow, card);
      submitBtn.disabled = true;
      return;
    }
    submitBtn.disabled = true;
    card.hidden = true;
    card.classList.remove('is-flat');
    card.replaceChildren();
    showNotice('cash-delete-notice', '正在读取冲销预览…', { muted: true });
    const isStillActive = () => (
      seq === deletePreviewSeq
      && dialogSeq === deleteDialogSeq
      && reqGen === state.generation
      && reqAccount === state.account
      && $('delete-confirm-dialog').open
      && !holdingDeleting
      && cashDeleting === targetRow
    );
    try {
      const { data } = await cashWrite(
        'cash-flows/' + encodeURIComponent(targetRow.record_id) + '/delete-preview',
        'POST',
        action ? { external_action: action } : {},
        { account: reqAccount }
      );
      if (!isStillActive()) return;
      if (data.record_id && data.record_id !== targetRow.record_id) {
        deletePreviewAuth = null;
        card.hidden = true;
        card.classList.remove('is-flat');
        card.replaceChildren();
        submitBtn.disabled = true;
        showNotice('cash-delete-notice', '预览对象与当前记录不一致，请刷新流水后再删除');
        setDeleteRetry('刷新流水', 'refresh_row');
        return;
      }
      if (data.updated_at_utc && targetRow.updated_at_utc && data.updated_at_utc !== targetRow.updated_at_utc) {
        deletePreviewAuth = null;
        card.hidden = true;
        card.classList.remove('is-flat');
        card.replaceChildren();
        submitBtn.disabled = true;
        $('delete-reversal-action').disabled = true;
        showNotice('cash-delete-notice', '该笔流水已被其他操作更新，请先刷新流水核对最新版本后再删除');
        setDeleteRetry('刷新流水', 'refresh_row');
        return;
      }
      const verifiedUpdatedAtUtc = data.updated_at_utc || targetRow.updated_at_utc;
      showNotice('cash-delete-notice', '');
      deletePreviewMeta = data;
      renderDeleteDialogContent(targetRow, deletePrevRow, data);
      if (data.requires_reversal_choice) {
        $('delete-reversal-wrap').hidden = false;
        if (!action) {
          renderDeleteReversalPrompt(targetRow, card);
          submitBtn.disabled = true;
          return;
        }
        const rows = Array.isArray(data.target_rows) ? data.target_rows : [];
        if (!rows.length) {
          card.hidden = true;
          card.classList.remove('is-flat');
          card.replaceChildren();
          submitBtn.disabled = true;
          showNotice('cash-delete-notice', '余额缺失，暂不能删除');
          setDeleteRetry('重新预览', 'preview');
          return;
        }
        card.classList.remove('is-flat');
        const isFutu = targetRow.broker === '富途';
        const previewHeadline = action === 'apply_delta'
          ? (isFutu ? '确认删除后富途余额不变，仅按以下原手工目标冲销现金余额：' : '确认删除后将按以下各目标冲销现金余额：')
          : '仅删除记录，以下现金余额保持不变：';
        const check = renderBalanceRows(
          card,
          rows,
          previewHeadline,
          { afterLabel: '预计余额', isReversal: action === 'apply_delta' }
        );
        if (action === 'apply_delta' && check.hasNegativeAdjusted) {
          card.hidden = true;
          card.replaceChildren();
          submitBtn.disabled = true;
          showNotice('cash-delete-notice', '冲销后余额将为负数，暂不能删除');
          setDeleteRetry('重新预览', 'preview');
          return;
        }
        if (check.hasMissing) {
          card.hidden = true;
          card.replaceChildren();
          submitBtn.disabled = true;
          showNotice('cash-delete-notice', '余额缺失，暂不能删除');
          setDeleteRetry('重新预览', 'preview');
          return;
        }
        // Highlight if prior applied reversal differs from current edited face broker/amount
        if (action === 'apply_delta' && rows.length === 1) {
          const leg = rows[0];
          const legBroker = (leg.target && leg.target.broker) || '';
          const legCcy = (leg.target && leg.target.currency) || '';
          const legDelta = parseOptionalDecimal(leg.delta);
          const curAmt = parseOptionalDecimal(String(targetRow.amount || '').replace(/^-/, ''));
          const absLeg = legDelta ? legDelta.replace(/^-/, '') : null;
          if ((legBroker && legBroker !== targetRow.broker) || (legCcy && legCcy !== targetRow.currency) || (absLeg && curAmt && decimalCompare(absLeg, curAmt) !== 0)) {
            card.append(node('p', '原实际调整目标为 ' + legBroker + ' ' + fmtDecimal(absLeg || '0', 2) + NBSP + legCcy + '，本次将按原实际调整冲销。', 'cf-preview-note'));
          }
        }
        deletePreviewAuth = {
          dialogSeq,
          account: reqAccount,
          recordId: data.record_id || targetRow.record_id,
          updatedAtUtc: verifiedUpdatedAtUtc,
          requiresReversalChoice: true,
          action,
        };
        submitBtn.disabled = false;
      } else {
        $('delete-reversal-wrap').hidden = true;
        card.classList.remove('is-flat');
        card.replaceChildren();
        card.hidden = true;
        deletePreviewAuth = {
          dialogSeq,
          account: reqAccount,
          recordId: data.record_id || targetRow.record_id,
          updatedAtUtc: verifiedUpdatedAtUtc,
          requiresReversalChoice: false,
          action: null,
        };
        submitBtn.disabled = false;
      }
    } catch (err) {
      if (!isStillActive()) return;
      deletePreviewAuth = null;
      card.hidden = true;
      card.classList.remove('is-flat');
      card.replaceChildren();
      submitBtn.disabled = true;
      if (err && err.code === 'LEDGER_MISMATCH') {
        $('delete-reversal-action').disabled = true;
        showNotice('cash-delete-notice', '账本不匹配，删除预览被拒绝。仍可查看流水，请核对服务配置。');
        setDeleteRetry('');
      } else if (err && err.code === 'EFFECT_IN_PROGRESS') {
        showNotice('cash-delete-notice', '该记录关联的现金变动正在处理中，流水未删除。请稍后刷新。');
        setDeleteRetry('刷新状态', 'refresh_row');
      } else if (err && err.code === 'ACCOUNT_ARCHIVED') {
        showNotice('cash-delete-notice', err.message || '该账户已归档，无法删除。');
        setDeleteRetry('');
      } else {
        showNotice('cash-delete-notice', (err && err.message) || '暂时无法读取删除影响，暂不能删除');
        setDeleteRetry('重新预览', 'preview');
      }
    }
  }

  function formatCashFlowDirLabel(row) {
    if (!row) return '待核实';
    if (row.flow_type === 'DEPOSIT') return '入金';
    if (row.flow_type === 'WITHDRAW') return '出金';
    const rawAmt = String(row.amount || '');
    if (rawAmt.startsWith('-')) return '出金';
    return '待核实';
  }

  function renderDeleteDialogContent(row, prevRow = null, previewData = null) {
    const dirLabel = formatCashFlowDirLabel(row);
    const absAmt = fmtDecimal(String(row.amount || '').replace(/^-/, ''), 2);
    const remarkText = (row.remark || '').trim();
    const metaParts = [row.flow_date, row.broker, dirLabel];
    if (remarkText) metaParts.push(remarkText);
    const signedPrefix = dirLabel === '入金' ? '+' : dirLabel === '出金' ? '-' : '';
    const sumEl = $('cash-delete-summary');
    sumEl.replaceChildren(
      node('span', metaParts.join(' · '), 'cf-del-meta'),
      node('span', signedPrefix + absAmt + NBSP + row.currency, 'cf-del-amount')
    );

    const isFutu = row.broker === '富途';
    const requiresReversal = previewData !== null
      ? Boolean(previewData.requires_reversal_choice)
      : Boolean(row.delete_requires_reversal_choice);
    const willCreateEffect = previewData !== null
      ? (previewData.will_create_effect !== undefined ? Boolean(previewData.will_create_effect) : previewData.mode !== 'none')
      : Boolean(row.latest_effect || row.delete_requires_reversal_choice);
    let changePrefix = '';
    if (prevRow) {
      const diffs = [];
      if (prevRow.flow_date !== row.flow_date) diffs.push('日期');
      if (prevRow.broker !== row.broker) diffs.push('券商');
      if (formatCashFlowDirLabel(prevRow) !== dirLabel) diffs.push('方向');
      const prevAbs = parseOptionalDecimal(String(prevRow.amount || '').replace(/^-/, ''));
      const curAbs = parseOptionalDecimal(String(row.amount || '').replace(/^-/, ''));
      const amtDiff = (prevAbs !== null && curAbs !== null)
        ? decimalCompare(prevAbs, curAbs) !== 0
        : String(prevRow.amount || '') !== String(row.amount || '');
      if (amtDiff || prevRow.currency !== row.currency) diffs.push('金额/币种');
      if ((prevRow.remark || '').trim() !== remarkText) diffs.push('说明');
      if (Boolean(prevRow.delete_requires_reversal_choice) !== requiresReversal) diffs.push('冲销要求');
      changePrefix = diffs.length
        ? ('已刷新最新流水（变动：' + diffs.join('、') + '）。')
        : '已刷新最新流水版本。';
    }
    if (willCreateEffect && requiresReversal) {
      const reversalHint = isFutu
        ? '此前曾调整原手工券商余额，请在下方选择是否冲销。'
        : '请在下方选择是否同步冲销原手工余额。';
      $('cash-delete-note').textContent = changePrefix
        + '删除生效期外部出入金将生成余额冲销待办。核对前暂停正式净值写入；删除不可撤销，不自动重算历史净值。'
        + reversalHint;
    } else if (willCreateEffect) {
      const noRevText = isFutu ? '富途流水不冲销余额，' : '本次不冲销现金余额，';
      $('cash-delete-note').textContent = changePrefix
        + '删除不可撤销，不自动重算历史净值。' + noRevText + '删除后将生成核对记录，核对前暂停正式净值写入。';
    } else {
      $('cash-delete-note').textContent = changePrefix + '删除不可撤销，不冲销现金余额，不自动重算历史净值，无需额外核对。';
    }
    $('delete-reversal-wrap').hidden = !requiresReversal;
  }

  function openDelete(row, triggerEl = null) {
    if (cashNotes.has(noteKey(state.account, row.record_id))) return;
    deleteDialogSeq += 1;
    deletePreviewSeq += 1;
    holdingDeleting = null;
    cashDeleting = row;
    deletePrevRow = null;
    deletePreviewMeta = null;
    deletePreviewAuth = null;
    $('delete-confirm-title').textContent = '删除现金流';
    renderDeleteDialogContent(row, null, null);
    $('delete-reversal-action').value = '';
    $('delete-reversal-action').disabled = false;
    $('delete-preview-card').hidden = true;
    $('delete-preview-card').classList.remove('is-flat');
    $('delete-preview-card').replaceChildren();
    setDeleteRetry('');
    $('cash-delete-submit').textContent = '确认删除';
    $('cash-delete-submit').removeAttribute('aria-busy');
    $('cash-delete-submit').disabled = true;
    showNotice('cash-delete-notice', '');
    openModal($('delete-confirm-dialog'), triggerEl || document.activeElement, $('cash-table').closest('.table-scroll'), $('delete-confirm-title'));
    runDeletePreview(null);
  }

  $('delete-reversal-action').addEventListener('change', () => {
    runDeletePreview($('delete-reversal-action').value || null);
  });

  if ($('delete-retry')) {
    $('delete-retry').addEventListener('click', async () => {
      const retryBtn = $('delete-retry');
      if (deleteWriting || !cashDeleting || holdingDeleting || retryBtn.disabled) return;
      const mode = retryBtn.dataset.mode || 'preview';
      if (mode === 'refresh_row') {
        const capturedDialogSeq = deleteDialogSeq;
        const capturedGen = state.generation;
        const capturedAccount = state.account;
        const capturedRow = cashDeleting;
        const targetId = capturedRow.record_id;
        const beforeAppliedSeq = cashDataAppliedSeq;
        const isStillSameDialog = () => (
          $('delete-confirm-dialog').open
          && capturedDialogSeq === deleteDialogSeq
          && capturedGen === state.generation
          && capturedAccount === state.account
          && !holdingDeleting
          && cashDeleting === capturedRow
        );
        retryBtn.disabled = true;
        const ok = await waitForAppliedCashLoad(capturedGen, beforeAppliedSeq, loadCash());
        if (!isStillSameDialog()) return;
        retryBtn.disabled = false;
        if (!ok) {
          showNotice('cash-delete-notice', '列表刷新失败，请稍后重试。');
          return;
        }
        const fresh = state.cashData && (state.cashData.items || []).find(r => r.record_id === targetId);
        if (!fresh) {
          closeModal($('delete-confirm-dialog'));
          showToast('该笔流水已不在当前列表中', 'warn', 2600, capturedAccount);
          return;
        }
        cashDeleting = fresh;
        deletePrevRow = capturedRow;
        deletePreviewMeta = null;
        $('delete-reversal-action').value = '';
        $('delete-reversal-action').disabled = false;
        renderDeleteDialogContent(fresh, capturedRow, null);
        runDeletePreview(null);
        return;
      }
      runDeletePreview($('delete-reversal-action').value || null);
    });
  }

  $('cash-delete-submit').addEventListener('click', async () => {
    if (deleteWriting || $('cash-delete-submit').disabled) return;
    if (holdingDeleting) {
      const capturedHoldingDialogSeq = deleteDialogSeq;
      const targetHolding = holdingDeleting;
      const reqAccount = state.account;
      const reqGen = state.generation;
      await cashBusy(
        $('cash-delete-submit'),
        'cash-delete-notice',
        () => deleteManualHolding(capturedHoldingDialogSeq, targetHolding, reqAccount, reqGen),
        {
          isStale: () => (
            capturedHoldingDialogSeq !== deleteDialogSeq
            || reqGen !== state.generation
            || Boolean(cashDeleting)
            || holdingDeleting !== targetHolding
          ),
        }
      );
      return;
    }
    const deletedRow = cashDeleting;
    if (!deletedRow) return;
    const reqAccount = state.account;
    const capturedDialogSeq = deleteDialogSeq;
    const reqGen = state.generation;
    const isSameDeleteDialog = () => (
      $('delete-confirm-dialog').open
      && capturedDialogSeq === deleteDialogSeq
      && reqGen === state.generation
      && !holdingDeleting
      && cashDeleting === deletedRow
    );
    const selectedAction = $('delete-reversal-action').value || null;
    const hasValidPreview = Boolean(
      deletePreviewAuth
      && deletePreviewAuth.dialogSeq === capturedDialogSeq
      && deletePreviewAuth.account === reqAccount
      && deletePreviewAuth.recordId === deletedRow.record_id
      && deletePreviewAuth.updatedAtUtc === deletedRow.updated_at_utc
      && (deletePreviewAuth.requiresReversalChoice
        ? (Boolean(selectedAction) && deletePreviewAuth.action === selectedAction)
        : deletePreviewAuth.action === null)
    );
    if (!hasValidPreview) {
      $('cash-delete-submit').disabled = true;
      return;
    }
    const reversalAction = deletePreviewAuth.requiresReversalChoice ? selectedAction : null;
    const payload = {
      expected_updated_at_utc: deletedRow.updated_at_utc,
      confirm: true,
      auto_close_delete_effect: true,
    };
    if (reversalAction) payload.reversal_action = reversalAction;

    const meta = rowShortMeta(reqAccount, deletedRow);
    const opToken = nextCashRecordOpToken(reqAccount, deletedRow.record_id);

    showNotice('cash-delete-notice', '');
    setDeleteRetry('');
    lockDeleteDialog(true);
    setCashNote({
      owner: reqAccount,
      recordId: deletedRow.record_id,
      opToken,
      inFlightWrite: true,
      reading: true,
      kind: 'delete_inflight',
      type: 'processing',
      label: '删除中',
      detail: '正在提交删除，请稍候，勿重复提交。',
      meta,
    });
    renderCashReceipts();
    let writeResp = null;
    let writeErr = null;
    try {
      writeResp = await cashWrite(
        'cash-flows/' + encodeURIComponent(deletedRow.record_id),
        'DELETE',
        payload,
        { allowSwitched: true, account: reqAccount }
      );
    } catch (err) {
      writeErr = err;
    } finally {
      if (capturedDialogSeq === deleteDialogSeq && reqGen === state.generation) {
        lockDeleteDialog(false);
      }
    }

    if (writeErr) {
      if (writeErr.ambiguous) {
        if (isSameDeleteDialog()) {
          closeModal($('delete-confirm-dialog'));
          cashDeleting = null;
          deletePrevRow = null;
          deletePreviewMeta = null;
        }
        if (isCurrentCashRecordOp(reqAccount, deletedRow.record_id, opToken)) {
          setCashNote({
            owner: reqAccount,
            recordId: deletedRow.record_id,
            opToken,
            inFlightWrite: false,
            reading: false,
            kind: 'delete_uncertain',
            type: 'alert',
            label: '删除结果待核实',
            detail: '未收到删除结果。请先重新检查，勿重复删除。',
            meta,
          });
          if (reqAccount === state.account) renderCashReceipts();
        }
        return;
      }
      releaseInFlightCashNote(reqAccount, deletedRow.record_id, opToken);
      if (writeErr.switched || writeErr.code === 'ACCOUNT_SWITCHED' || !isSameDeleteDialog()) return;
      if (writeErr.code === 'LEDGER_MISMATCH') {
        $('delete-reversal-action').disabled = true;
        $('cash-delete-submit').disabled = true;
        showNotice('cash-delete-notice', '账本不匹配，本次删除被拒绝，流水未删除。请核对服务配置。');
        setDeleteRetry('');
        return;
      }
      if (writeErr.code === 'VERSION_CONFLICT') {
        deletePreviewAuth = null;
        $('delete-reversal-action').value = '';
        $('delete-reversal-wrap').hidden = true;
        $('delete-preview-card').hidden = true;
        $('cash-delete-submit').disabled = true;
        showNotice('cash-delete-notice', '流水已更新，本次未删除。请刷新后重新核对。');
        setDeleteRetry('刷新流水', 'refresh_row');
        $('delete-retry').focus({ preventScroll: true });
        return;
      }
      if (writeErr.code === 'EFFECT_IN_PROGRESS' || writeErr.code === 'EFFECT_APPLYING_IN_PROGRESS') {
        deletePreviewAuth = null;
        $('cash-delete-submit').disabled = true;
        showNotice('cash-delete-notice', '该记录关联的现金变动正在处理中，流水未删除。请稍后刷新。');
        setDeleteRetry('刷新状态', 'refresh_row');
        return;
      }
      deletePreviewAuth = null;
      $('cash-delete-submit').disabled = true;
      showNotice('cash-delete-notice', writeErr.message || '删除未完成，请刷新后重试。');
      setDeleteRetry('重新预览', 'preview');
      return;
    }

    const { status, data: result } = writeResp;
    const sameDialog = isSameDeleteDialog();
    if (sameDialog) {
      cashDeleting = null;
      deletePrevRow = null;
      deletePreviewMeta = null;
    }

    if (status === 202 && result.discovery_status === 'pending_scan') {
      const p = settleCashWriteMutation({
        owner: reqAccount,
        recordId: deletedRow.record_id,
        opToken,
        includeHoldings: true,
        clearOnSuccess: false,
        noteSpec: {
          kind: 'delete_scan',
          isPendingScan: true,
          type: 'processing',
          label: '已删除 · 等待扫描',
          detail: '流水已删除，现金影响待扫描。请检查账户阻断状态。',
          meta,
        },
      });
      if (sameDialog) closeModal($('delete-confirm-dialog'));
      await p;
      return;
    }

    if (status === 202 || result.reversal_status === 'pending_reconcile') {
      const latestEff = result.latest_effect || {};
      const isManualReview = result.reversal_error_code === 'compensation_pending' || latestEff.outcome_detail === 'compensation_pending' || latestEff.state === 'compensation_pending';
      if (isManualReview) {
        const p = settleCashWriteMutation({
          owner: reqAccount,
          recordId: deletedRow.record_id,
          opToken,
          includeHoldings: true,
          clearOnSuccess: false,
          noteSpec: {
            effectId: latestEff.effect_id || null,
            version: latestEff.version ?? null,
            isDeletedEffect: true,
            kind: 'confirm',
            type: 'alert',
            label: '需人工复核',
            detail: '流水已删除，余额处理未完成，请人工核查现金余额，勿重复提交。',
            meta,
          },
        });
        if (sameDialog) closeModal($('delete-confirm-dialog'));
        await p;
        return;
      }
      const p = settleCashWriteMutation({
        owner: reqAccount,
        recordId: deletedRow.record_id,
        opToken,
        includeHoldings: true,
        handoffDeletedPending: true,
        toastMsg: '已删除流水，请完成删除核对',
        provenSummary: '流水已删除，冲销仍待核对',
        noteSpec: {
          effectId: latestEff.effect_id || null,
          version: latestEff.version ?? null,
          isDeletedEffect: true,
          kind: 'delete_scan',
          type: 'processing',
          label: '已删除 · 待核对',
          detail: '流水已删除，冲销仍待核对，正在刷新待办列表…',
          reading: true,
          meta,
        },
      });
      if (sameDialog) closeModal($('delete-confirm-dialog'));
      await p;
      return;
    }

    const doneMsg = result.reversal_status === 'completed' && reversalAction === 'apply_delta'
      ? '已删除，余额已冲销'
      : '已删除，余额未变';
    const p = settleCashWriteMutation({
      owner: reqAccount,
      recordId: deletedRow.record_id,
      opToken,
      includeHoldings: true,
      clearOnSuccess: true,
      toastMsg: doneMsg,
      toastKind: 'info',
      refreshFailLabel: '已删除 · 刷新失败',
      provenSummary: doneMsg,
      noteSpec: {
        kind: 'refresh',
        type: 'refresh',
        label: '已删除 · 刷新中',
        detail: doneMsg + '，正在刷新列表…',
        reading: true,
        meta,
      },
    });
    if (sameDialog) closeModal($('delete-confirm-dialog'));
    await p;
  });

  /* Unified Auto-Preview Cash Effect Confirmation Modal (Race-Guarded, Routine Futu Date Mode) */
  function setEffectRetry(label) {
    setModalRetry('effect', label);
  }

  function lockEffectDialog(locked) {
    effectWriting = locked;
    if ($('effect-fieldset')) $('effect-fieldset').disabled = locked;
    $('effect-confirm').disabled = locked || !cashPreview;
    $('effect-confirm').textContent = locked ? '确认中…' : '确认';
    $('effect-confirm-dialog').querySelectorAll('[data-close]').forEach(btn => { btn.disabled = locked; });
  }

  $('effect-confirm-dialog').addEventListener('cancel', e => {
    if (effectWriting) e.preventDefault();
  });

  function invalidateEffectPreview(preserveStaleSummary = false) {
    cashPreview = null;
    $('effect-confirm').disabled = true;
    const detail = $('effect-preview-detail');
    if (preserveStaleSummary && cashLastPreviewSummary) {
      detail.classList.add('is-stale');
      detail.replaceChildren(node('div', '原预览  ' + cashLastPreviewSummary, 'cf-stale-preview-line'));
      detail.hidden = false;
    } else {
      cashLastPreviewSummary = '';
      detail.classList.remove('is-stale');
      detail.hidden = true;
      detail.replaceChildren();
    }
    setEffectRetry('');
  }

  function buildEffectPayload(strict = false) {
    const payload = {};
    if (cashEffect.requires_external_action) {
      const act = $('effect-action').value;
      if (!act) {
        if (strict) throw new Error('请选择现金余额处理方式');
        return null;
      }
      payload.external_action = act;
    }
    if (cashEffect.requires_futu_posting) {
      const postedDate = $('effect-posted-date').value;
      const arrived = $('effect-arrival-confirmed').checked;
      const ref = $('effect-reference').value.trim();
      const needsVoucher = !$('effect-voucher-wrap').hidden;
      if (!postedDate || !arrived) {
        if (strict) throw new Error('请填写实际入账日期并确认资金已到账');
        return null;
      }
      if (needsVoucher && !ref) {
        if (strict) throw new Error('当前异常核对场景需填写富途凭证编号');
        return null;
      }
      payload.futu_posting = { posted_date: postedDate, arrival_confirmed: true };
      if (ref) payload.futu_posting.reference = ref;
    }
    return payload;
  }

  function revealFutuVoucherForError(err, hadRef) {
    $('effect-voucher-wrap').hidden = false;
    if (err && err.code === 'FUTU_POSTING_ALREADY_CLAIMED') {
      if (!hadRef) {
        $('effect-voucher-reason').textContent = '该入账日期与金额已被本账户另一笔现金流认领。若确属独立入账，请核对并填写富途凭证编号以重新预览；若为重复流水请勿继续确认。';
        showNotice('effect-notice', err.message || '该笔富途入账记录已被其他现金流认领，请核对凭证编号避免重复');
      } else {
        $('effect-voucher-reason').textContent = '该富途凭证编号已被本账户其他现金流认领，请核对真实凭证编号，勿重复确认。';
        showNotice('effect-notice', err.message || '该富途凭证编号已被其他现金流认领，请核对凭证编号避免重复');
      }
      setEffectRetry('');
      $('effect-reference').focus({ preventScroll: true });
      return;
    }
    $('effect-voucher-reason').textContent = '系统检测到异常核对场景，请补充填写富途凭证编号后自动刷新预览。';
    showNotice('effect-notice', (err && err.message) || '请补充填写富途凭证编号');
    setEffectRetry('');
    $('effect-reference').focus({ preventScroll: true });
  }

  function evaluateConfirmEffectSnapshot(note, freshAll) {
    const owner = note.owner;
    if (freshAll && freshAll.effects_available === false) {
      return {
        resolved: false,
        label: note.isDeletedEffect ? '核对结果待核实' : (note.label === '状态待核实' ? '状态待核实' : '确认结果待核实'),
        type: 'alert',
        detail: '现金影响状态暂不可用，无法核实最新处理结果。请稍后重新检查，勿重复提交。',
        modalNotice: '现金影响状态暂不可用，暂无法核实受保护状态，请关闭弹窗并稍后在回执中重新检查。',
      };
    }
    const items = (freshAll && freshAll.items) || [];
    const pendings = (freshAll && freshAll.pending_effects) || [];
    const row = items.find(r => r.record_id === note.recordId) || null;
    const pending = pendings.find(e => e.record_id === note.recordId) || null;

    if (note.isDeletedEffect) {
      const matchDel = pendings.find(e => (
        (!e.account || e.account === owner)
        && ((note.effectId && e.effect_id === note.effectId) || (e.record_id === note.recordId && e.deleted))
      ));
      const verMatch = matchDel && (note.version === null || note.version === undefined || matchDel.version === note.version);
      if (matchDel && verMatch) {
        if (isEffectApplying(matchDel)) {
          return {
            resolved: false,
            label: '核对处理中',
            type: 'processing',
            detail: '流水已删除，核对仍在处理中。请勿重复提交。',
            modalNotice: '该条删除核对正在处理中，请稍后在回执中只读检查，勿重复提交。',
          };
        }
        if (isEffectCompensationPending(matchDel)) {
          return {
            resolved: false,
            label: '需人工复核',
            type: 'alert',
            detail: '流水已删除，余额需人工复核。请勿重复提交。',
            modalNotice: '该条删除核对已进入待人工复核状态，请人工核查现金余额，勿重复提交。',
          };
        }
        return {
          resolved: false,
          label: note.label === '状态待核实' ? '核对结果待核实' : note.label,
          type: 'alert',
          detail: '流水已删除，核对记录仍待确认。请人工核查余额，勿重复提交。',
          modalNotice: '该条删除核对状态未完成，请关闭弹窗并在回执中继续核实。',
        };
      }
      return {
        resolved: false,
        label: '核对结果待核实',
        type: 'alert',
        detail: '流水已删除，列表未见匹配的核对项。余额处理结果未知。请人工核查流水与余额，勿重复提交。',
        modalNotice: '未能匹配到同版本删除核对项，请关闭弹窗并在回执中继续核实。',
      };
    }

    const latest = (row && row.latest_effect) || pending;
    const acctMatch = latest && (!latest.account || latest.account === owner);
    const idMatch = latest && (!note.effectId || latest.effect_id === note.effectId);
    const verMatch = latest && (note.version === null || note.version === undefined || latest.version === note.version);

    if (row && latest && acctMatch && idMatch && verMatch) {
      if (latest.outcome_kind === 'balance_adjusted') {
        return { resolved: true, msg: '已核实，余额已调整' };
      }
      if (latest.outcome_kind === 'record_only') {
        const msg = latest.outcome_detail === 'already_reflected'
          ? '已核实，余额已包含'
          : latest.outcome_detail === 'futu_record_only'
            ? '已核实，富途已核对'
            : '已核实，仅记录';
        return { resolved: true, msg };
      }
      if (isEffectApplying(latest)) {
        return {
          resolved: false,
          label: '处理中',
          type: 'processing',
          detail: '最新记录仍在处理中，余额变动尚未确认。请勿重复提交。',
          modalNotice: '该条现金影响正在处理中，本次未重复提交，请关闭弹窗并在回执中重新检查。',
        };
      }
      if (isEffectCompensationPending(latest)) {
        return {
          resolved: false,
          label: '需人工核查',
          type: 'alert',
          detail: '仍需人工核查本笔流水与现金余额，请勿重复提交。',
          modalNotice: '该条现金影响已进入待人工核查状态，请核查现金余额，勿重复提交。',
        };
      }
      if (note.label === '已受理') {
        return {
          resolved: false,
          label: '已受理',
          type: note.type || 'processing',
          detail: '请求已受理，尚无完成回执。请勿重复提交。',
        };
      }
      return {
        resolved: false,
        label: note.label === '状态待核实' ? '确认结果待核实' : note.label,
        type: 'alert',
        detail: '列表仍有这笔流水，未能核实确认结果。请人工核查余额，勿重复提交。',
        modalNotice: '未能从当前列表核实受保护状态，请关闭弹窗并在回执中重新检查。',
      };
    }

    if (row && latest && (!idMatch || !verMatch)) {
      return {
        resolved: false,
        label: '确认结果待核实',
        type: 'alert',
        detail: '流水影响版本已变化，未能核实原确认结果。请人工核查余额，勿重复提交。',
        modalNotice: '该条现金影响版本已变化，请关闭弹窗并在回执中核实最新状态。',
      };
    }

    return {
      resolved: false,
      label: note.label === '状态待核实' ? '确认结果待核实' : note.label,
      type: 'alert',
      detail: row
        ? '列表仍有这笔流水，未能核实确认结果。请人工核查余额，勿重复提交。'
        : '列表未见这笔流水，确认结果未知。请人工核查流水与余额，勿重复提交。',
      modalNotice: '未能核实该条现金影响最新状态，请关闭弹窗并在回执中重新检查。',
    };
  }

  async function handleProtectedEffectConflict(reqAccount, activeEffect, isSameDialog, opToken) {
    const key = noteKey(reqAccount, activeEffect.record_id);
    const token = opToken || nextCashRecordOpToken(reqAccount, activeEffect.record_id);
    if (!isCurrentCashRecordOp(reqAccount, activeEffect.record_id, token)) return;
    const meta = rowShortMeta(reqAccount, activeEffect);
    const onOwnerAccount = reqAccount === state.account;
    const noteObj = {
      owner: reqAccount,
      recordId: activeEffect.record_id,
      opToken: token,
      effectId: activeEffect.effect_id,
      version: activeEffect.version ?? null,
      isDeletedEffect: Boolean(activeEffect.deleted),
      kind: 'confirm',
      type: 'alert',
      label: '状态待核实',
      detail: onOwnerAccount
        ? '该条现金影响当前受保护，正在只读核实最新状态，勿重复提交。'
        : '该条现金影响当前受保护，请点击重新检查以只读核实最新状态，勿重复提交。',
      inFlightWrite: false,
      reading: onOwnerAccount,
      meta,
    };
    setCashNote(noteObj);
    const live = cashNotes.get(key);
    if (!onOwnerAccount) return;
    renderCashReceipts();
    if (isSameDialog()) {
      if ($('effect-fieldset')) $('effect-fieldset').disabled = true;
      $('effect-confirm').disabled = true;
      setEffectRetry('');
      showNotice('effect-notice', '该条现金影响当前受保护（可能正在处理或需人工核查），本次未提交，正在只读核实最新状态…');
    }

    const checkGen = state.generation;
    let freshAll = null;
    let readFailed = false;
    try {
      freshAll = await api('/api/accounts/' + encodeURIComponent(reqAccount) + '/cash-flows', checkGen);
    } catch (_err) {
      readFailed = true;
    }
    if (checkGen !== state.generation) return;
    const curNote = cashNotes.get(key);
    if (!curNote || curNote !== live || curNote.opToken !== token) return;

    if (!freshAll) {
      curNote.reading = false;
      curNote.label = '状态待核实';
      curNote.type = 'alert';
      curNote.detail = readFailed
        ? '该条现金影响当前受保护，列表读取失败，暂无法区分处理中或人工核查。请点击重新检查，勿重复提交。'
        : '该条现金影响当前受保护，请点击重新检查以只读核实最新状态，勿重复提交。';
      if (reqAccount === state.account) renderCashReceipts();
      if (isSameDialog()) {
        showNotice('effect-notice', '该条现金影响当前受保护且暂未能读取最新状态，请关闭弹窗并在回执中只读重新检查。');
      }
      return;
    }

    const verdict = evaluateConfirmEffectSnapshot(curNote, freshAll);
    if (verdict.resolved) {
      if (isSameDialog()) {
        showNotice('effect-notice', verdict.msg + '，请关闭弹窗查看最新列表。');
      }
      await settleCashWriteMutation({
        owner: reqAccount,
        recordId: activeEffect.record_id,
        opToken: token,
        includeHoldings: true,
        clearOnSuccess: true,
        toastMsg: verdict.msg,
        toastKind: 'info',
        refreshFailLabel: '已核实 · 刷新失败',
        provenSummary: verdict.msg,
        noteSpec: {
          effectId: activeEffect.effect_id,
          version: activeEffect.version ?? null,
          isDeletedEffect: Boolean(activeEffect.deleted),
          kind: 'refresh',
          type: 'refresh',
          label: '已核实 · 刷新中',
          detail: verdict.msg + '，正在刷新列表…',
          reading: true,
          meta,
        },
      });
      return;
    }

    curNote.reading = false;
    curNote.label = verdict.label;
    curNote.type = verdict.type;
    curNote.detail = verdict.detail;
    if (reqAccount === state.account) renderCashReceipts();
    if (isSameDialog()) {
      showNotice('effect-notice', verdict.modalNotice || verdict.detail);
    }
  }

  async function triggerAutoEffectPreview() {
    if (effectWriting) return;
    const seq = ++effectPreviewSeq;
    const dialogSeq = effectDialogSeq;
    const reqGen = state.generation;
    const reqAccount = state.account;
    const targetEffect = cashEffect;
    invalidateEffectPreview();
    showNotice('effect-notice', '');
    if (!targetEffect) return;
    const payload = buildEffectPayload(false);
    if (!payload) return;
    const detail = $('effect-preview-detail');
    detail.replaceChildren(node('p', '正在实时预览现金影响…'));
    detail.hidden = false;
    const isStillActive = () => (
      seq === effectPreviewSeq
      && dialogSeq === effectDialogSeq
      && reqGen === state.generation
      && $('effect-confirm-dialog').open
      && cashEffect === targetEffect
    );
    const isSameDialog = () => (
      dialogSeq === effectDialogSeq
      && reqGen === state.generation
      && $('effect-confirm-dialog').open
      && cashEffect === targetEffect
    );
    try {
      const { data: result } = await cashWrite(
        'cash-flows/effects/' + encodeURIComponent(targetEffect.effect_id) + '/preview',
        'POST',
        payload,
        { account: reqAccount }
      );
      if (!isStillActive()) return;
      const isRecordOnly = result.mode === 'record_only' || result.target_source === 'futu_posting_record_only';
      const rows = Array.isArray(result.target_rows) ? result.target_rows : [];
      if (!isRecordOnly && !rows.length) {
        detail.hidden = true;
        detail.replaceChildren();
        showNotice('effect-notice', '余额资料不完整，暂时无法确认。');
        setEffectRetry('重新预览');
        return;
      }
      const headline = isRecordOnly
        ? (payload.futu_posting ? '仅核对富途入账，不改动富途现金余额。' : '仅登记核对，不改动现金余额。')
        : payload.external_action === 'already_reflected'
          ? '余额已含这笔变动，本次不再调整：'
          : '请核对余额影响后确认：';
      const isSimpleApply = !targetEffect.deleted && payload.external_action === 'apply_delta';
      const check = renderBalanceRows(detail, rows, headline, {
        beforeLabel: '原余额',
        afterLabel: '预计余额',
        isReversal: Boolean(targetEffect.deleted && payload.external_action === 'apply_delta'),
        simpleFlowType: isSimpleApply ? (targetEffect.flow_type || '') : '',
      });
      if (!rows.length && result.before && parseOptionalDecimal(result.before.quantity) !== null) {
        detail.append(node('p', '当前现金余额 ' + fmtDecimal(result.before.quantity, 2)));
      }
      if (!isRecordOnly && payload.external_action === 'apply_delta' && check.hasNegativeAdjusted) {
        showNotice('effect-notice', '调整后余额为负，请核对金额。');
        setEffectRetry('重新预览');
        return;
      }
      if (!isRecordOnly && check.hasMissing) {
        showNotice('effect-notice', '余额资料不完整，暂时无法确认。');
        setEffectRetry('重新预览');
        return;
      }
      cashPreview = { payload, hash: result.preview_hash };
      if (rows.length) {
        cashLastPreviewSummary = rows.map(row => {
          const t = row.target || {};
          const b = parseOptionalDecimal(row.before ? row.before.quantity : undefined);
          const a = parseOptionalDecimal(row.target_quantity);
          const ccy = t.currency ? (NBSP + t.currency) : '';
          return (t.broker ? (t.broker + ' ') : '') + (b !== null ? fmtDecimal(b, 2) : '—') + ' → ' + (a !== null ? fmtDecimal(a, 2) : '—') + ccy;
        }).join('；');
      } else {
        cashLastPreviewSummary = isRecordOnly ? '仅登记核对，不改动现金余额' : '';
      }
      $('effect-confirm').disabled = false;
    } catch (err) {
      if (!isStillActive()) return;
      detail.hidden = true;
      detail.replaceChildren();
      const hadRef = Boolean(payload && payload.futu_posting && payload.futu_posting.reference);
      if (err && (err.code === 'FUTU_VOUCHER_REQUIRED' || err.code === 'FUTU_POSTING_ALREADY_CLAIMED')) {
        revealFutuVoucherForError(err, hadRef);
      } else if (err && (err.code === 'EFFECT_IN_PROGRESS' || err.code === 'EFFECT_APPLYING_IN_PROGRESS')) {
        void handleProtectedEffectConflict(reqAccount, targetEffect, isSameDialog, 0);
      } else if (err && err.code === 'EFFECT_COMPENSATION_PENDING') {
        const opToken = nextCashRecordOpToken(reqAccount, targetEffect.record_id);
        setCashNote({
          owner: reqAccount,
          recordId: targetEffect.record_id,
          opToken,
          effectId: targetEffect.effect_id,
          version: targetEffect.version ?? null,
          isDeletedEffect: Boolean(targetEffect.deleted),
          kind: 'confirm',
          type: 'alert',
          label: '需人工核查',
          detail: '确认未完全完成，需人工核查现金余额与待处理记录，请勿重复提交。',
          meta: rowShortMeta(reqAccount, targetEffect),
        });
        if (reqAccount === state.account) renderCashReceipts();
        if ($('effect-fieldset')) $('effect-fieldset').disabled = true;
        setEffectRetry('');
        showNotice('effect-notice', err.message || '该条现金影响已进入待人工核查状态，请刷新后核对现金余额');
      } else if (err && (err.code === 'EFFECT_ALREADY_FINALIZED' || err.code === 'EFFECT_CORRECTION_REQUIRED' || err.code === 'ACCOUNT_ARCHIVED')) {
        if ($('effect-fieldset')) $('effect-fieldset').disabled = true;
        setEffectRetry('');
        showNotice('effect-notice', err.message || '该条现金影响状态已变化，请刷新查看最新状态。');
        if (reqAccount === state.account && reqGen === state.generation) {
          void loadCash().catch(() => {});
        }
      } else if (err && err.code === 'LEDGER_MISMATCH') {
        if ($('effect-fieldset')) $('effect-fieldset').disabled = true;
        showNotice('effect-notice', '账本不匹配，预览被拒绝。仍可查看流水，请核对服务配置。');
        setEffectRetry('');
      } else {
        showNotice('effect-notice', (err && err.message) || '未能读取余额，尚未提交。');
        setEffectRetry('重新预览');
      }
    }
  }

  let effectRefTimer = null;

  $('delete-confirm-dialog').addEventListener('close', () => {
    if ($('delete-confirm-dialog').open) return;
    deleteDialogSeq += 1;
    deletePreviewSeq += 1;
    deleteWriting = false;
    cashDeleting = null;
    holdingDeleting = null;
    deletePreviewMeta = null;
    deletePreviewAuth = null;
    setDeleteRetry('');
  });

  $('effect-confirm-dialog').addEventListener('close', () => {
    if ($('effect-confirm-dialog').open) return;
    effectDialogSeq += 1;
    effectPreviewSeq += 1;
    effectWriting = false;
    if (effectRefTimer) { clearTimeout(effectRefTimer); effectRefTimer = null; }
    cashEffect = null;
    cashPreview = null;
    cashLastPreviewSummary = '';
    setEffectRetry('');
    if ($('effect-fieldset')) $('effect-fieldset').disabled = false;
  });

  const CCY_ZH_NAMES = {
    CNY: '人民币',
    USD: '美元',
    HKD: '港币',
    EUR: '欧元',
    GBP: '英镑',
    JPY: '日元',
    SGD: '新加坡元',
  };

  function currentAccountDisplayName() {
    const sel = $('investment-account');
    if (sel && sel.selectedOptions && sel.selectedOptions[0]) {
      const txt = (sel.selectedOptions[0].textContent || '').trim();
      if (txt) return txt;
    }
    return state.account || '';
  }

  function updateEffectActionOptionLabels(effect) {
    const sel = $('effect-action');
    if (!sel) return;
    const applyOpt = sel.querySelector('option[value="apply_delta"]');
    const reflectedOpt = sel.querySelector('option[value="already_reflected"]');
    if (applyOpt) {
      const ccyUpper = String((effect && effect.currency) || '').toUpperCase();
      const ccyName = CCY_ZH_NAMES[ccyUpper] || '';
      const legs = Array.isArray(effect && effect.operation_legs) ? effect.operation_legs : [];
      let simpleSameDirection = Boolean(effect && !effect.deleted && ccyName && (effect.flow_type === 'WITHDRAW' || effect.flow_type === 'DEPOSIT'));
      if (simpleSameDirection && legs.length > 1) {
        simpleSameDirection = false;
      } else if (simpleSameDirection && legs.length === 1) {
        const leg = legs[0] || {};
        const legSign = decimalSign(leg.delta);
        const legCcy = String(leg.currency || '').toUpperCase();
        const matchesDir = (effect.flow_type === 'WITHDRAW' && legSign < 0) || (effect.flow_type === 'DEPOSIT' && legSign > 0);
        if (!matchesDir || (legCcy && legCcy !== ccyUpper)) {
          simpleSameDirection = false;
        }
      }
      if (simpleSameDirection && effect.flow_type === 'WITHDRAW') {
        applyOpt.textContent = '扣减' + ccyName + '余额';
      } else if (simpleSameDirection && effect.flow_type === 'DEPOSIT') {
        applyOpt.textContent = '增加' + ccyName + '余额';
      } else {
        applyOpt.textContent = '调整余额';
      }
    }
    if (reflectedOpt) {
      reflectedOpt.textContent = '余额已含，仅确认';
    }
  }

  function openEffect(effect, triggerEl = null) {
    if (cashNotes.has(noteKey(state.account, effect.record_id))) return;
    cashEffect = effect;
    effectDialogSeq += 1;
    effectPreviewSeq += 1;
    if (effectRefTimer) { clearTimeout(effectRefTimer); effectRefTimer = null; }
    invalidateEffectPreview();
    if ($('effect-fieldset')) $('effect-fieldset').disabled = false;
    $('effect-confirm').textContent = '确认';
    updateEffectActionOptionLabels(effect);
    const acctName = currentAccountDisplayName();
    const baseSummary = effectContextLabel(effect, pendingDuplicateKeys);
    const matchedCashRow = ((state.cashData && state.cashData.items) || []).find(r => r.record_id === effect.record_id);
    const cnyNote = matchedCashRow && matchedCashRow.cny_amount !== null && String(matchedCashRow.currency || '').toUpperCase() !== 'CNY'
      ? ('（折合 ' + fmtCny(String(matchedCashRow.cny_amount).replace(/^-/, ''), false) + '）')
      : '';
    const legs = (effect.operation_legs || []).map(leg => leg.broker + ' ' + leg.currency + NBSP + leg.delta).join('；');
    const summaryPrefix = acctName ? (acctName + ' · ') : '';
    $('effect-summary').textContent = summaryPrefix + baseSummary + cnyNote + (legs ? (' · 变动 ' + legs) : '');
    $('effect-action-label').hidden = !effect.requires_external_action;
    $('effect-record-note').hidden = effect.requires_external_action || effect.requires_futu_posting;
    $('effect-posting-fields').hidden = !effect.requires_futu_posting;
    $('effect-action').value = '';
    $('effect-posted-date').value = effect.flow_date || '';
    $('effect-arrival-confirmed').checked = false;
    $('effect-reference').value = '';
    const needVoucher = Boolean(effect.requires_futu_voucher);
    $('effect-voucher-wrap').hidden = !needVoucher;
    if (needVoucher) {
      const reasonMap = {
        suspected_duplicate: '同账户近期存在相近金额流水，疑似重复',
        historical_backfill: '资金日期距今超过 14' + NBSP + '天，属历史补录',
        posting_date_far_from_flow_date: '入账日期与资金日期间隔较大',
      };
      const text = (effect.futu_anomaly_reasons || []).map(c => reasonMap[c] || '需核验凭证').join('；');
      $('effect-voucher-reason').textContent = '异常核对场景：' + (text || '需核验凭证') + '，请填写富途凭证编号。';
    } else {
      $('effect-voucher-reason').textContent = '';
    }
    showNotice('effect-notice', '');
    openModal($('effect-confirm-dialog'), triggerEl || document.activeElement, $('cash-table').closest('.table-scroll'), $('effect-confirm-title'));
    if (!effect.requires_external_action && !effect.requires_futu_posting) {
      triggerAutoEffectPreview();
    }
  }

  $('effect-action').addEventListener('change', triggerAutoEffectPreview);
  $('effect-posted-date').addEventListener('change', () => {
    if (cashEffect && !cashEffect.requires_futu_voucher && !$('effect-voucher-wrap').hidden) {
      $('effect-voucher-wrap').hidden = true;
      $('effect-reference').value = '';
      $('effect-voucher-reason').textContent = '';
    }
    triggerAutoEffectPreview();
  });
  $('effect-arrival-confirmed').addEventListener('change', triggerAutoEffectPreview);
  $('effect-reference').addEventListener('input', () => {
    effectPreviewSeq += 1;
    invalidateEffectPreview();
    showNotice('effect-notice', '');
    if (effectRefTimer) {
      clearTimeout(effectRefTimer);
      effectRefTimer = null;
    }
    if ($('effect-reference').value.trim()) {
      effectRefTimer = setTimeout(() => {
        effectRefTimer = null;
        triggerAutoEffectPreview();
      }, 250);
    }
  });
  if ($('effect-retry')) {
    $('effect-retry').addEventListener('click', () => {
      if (!effectWriting && cashEffect) triggerAutoEffectPreview();
    });
  }

  $('effect-confirm').addEventListener('click', async () => {
    if (effectWriting || !cashPreview || !cashEffect || $('effect-confirm').disabled) return;
    let currentPayload;
    try {
      currentPayload = buildEffectPayload(true);
    } catch (err) {
      showNotice('effect-notice', err.message);
      return;
    }
    if (JSON.stringify(currentPayload) !== JSON.stringify(cashPreview.payload)) {
      triggerAutoEffectPreview();
      return;
    }

    const activeEffect = cashEffect;
    const capturedDialogSeq = effectDialogSeq;
    const capturedGen = state.generation;
    const submittedPayload = cashPreview.payload;
    const submittedHash = cashPreview.hash;
    const reqAccount = state.account;
    const meta = rowShortMeta(reqAccount, activeEffect);
    const isSameEffectDialog = () => (
      $('effect-confirm-dialog').open
      && capturedDialogSeq === effectDialogSeq
      && capturedGen === state.generation
      && cashEffect === activeEffect
    );

    const opToken = nextCashRecordOpToken(reqAccount, activeEffect.record_id);
    showNotice('effect-notice', '');
    setEffectRetry('');
    lockEffectDialog(true);
    setCashNote({
      owner: reqAccount,
      recordId: activeEffect.record_id,
      opToken,
      effectId: activeEffect.effect_id,
      version: activeEffect.version ?? null,
      isDeletedEffect: Boolean(activeEffect.deleted),
      inFlightWrite: true,
      reading: true,
      kind: 'confirm_inflight',
      type: 'processing',
      label: activeEffect.deleted ? '核对提交中' : '确认提交中',
      detail: '正在提交确认，请稍候，勿重复提交。',
      meta,
    });
    renderCashReceipts();
    let writeResp = null;
    let writeErr = null;
    try {
      writeResp = await cashWrite(
        'cash-flows/effects/' + encodeURIComponent(activeEffect.effect_id) + '/confirm',
        'POST',
        { ...submittedPayload, preview_hash: submittedHash, confirm: true },
        { allowSwitched: true, account: reqAccount }
      );
    } catch (err) {
      writeErr = err;
    } finally {
      if (capturedDialogSeq === effectDialogSeq) {
        lockEffectDialog(false);
      }
    }

    if (writeErr) {
      if (isSameEffectDialog()) invalidateEffectPreview(!writeErr.ambiguous);
      if (writeErr.ambiguous) {
        if (isSameEffectDialog()) closeModal($('effect-confirm-dialog'));
        if (isCurrentCashRecordOp(reqAccount, activeEffect.record_id, opToken)) {
          setCashNote({
            owner: reqAccount,
            recordId: activeEffect.record_id,
            opToken,
            effectId: activeEffect.effect_id,
            version: activeEffect.version ?? null,
            isDeletedEffect: Boolean(activeEffect.deleted),
            inFlightWrite: false,
            reading: false,
            kind: 'confirm',
            type: 'alert',
            label: activeEffect.deleted ? '核对结果待核实' : '确认结果待核实',
            detail: '未收到确认结果，请先重新检查，勿重复提交。',
            meta,
          });
          if (reqAccount === state.account) renderCashReceipts();
        }
        return;
      }
      if (writeErr.code === 'EFFECT_IN_PROGRESS' || writeErr.code === 'EFFECT_APPLYING_IN_PROGRESS') {
        await handleProtectedEffectConflict(reqAccount, activeEffect, isSameEffectDialog, opToken);
        return;
      }
      if (writeErr.code === 'EFFECT_COMPENSATION_PENDING') {
        if (isCurrentCashRecordOp(reqAccount, activeEffect.record_id, opToken)) {
          setCashNote({
            owner: reqAccount,
            recordId: activeEffect.record_id,
            opToken,
            effectId: activeEffect.effect_id,
            version: activeEffect.version ?? null,
            isDeletedEffect: Boolean(activeEffect.deleted),
            inFlightWrite: false,
            reading: false,
            kind: 'confirm',
            type: 'alert',
            label: '需人工核查',
            detail: '确认未完全完成，需人工核查现金余额与待处理记录，请勿重复提交。',
            meta,
          });
          if (reqAccount === state.account) renderCashReceipts();
        }
        if (isSameEffectDialog()) {
          if ($('effect-fieldset')) $('effect-fieldset').disabled = true;
          setEffectRetry('');
          showNotice('effect-notice', writeErr.message || '确认执行未完全成功，已进入失败待人工核查状态，请刷新后核对现金余额与待处理记录');
        }
        if (reqAccount === state.account && capturedGen === state.generation) {
          await loadCash().catch(() => {});
        }
        return;
      }
      releaseInFlightCashNote(reqAccount, activeEffect.record_id, opToken);
      if (writeErr.switched || writeErr.code === 'ACCOUNT_SWITCHED') return;
      if (writeErr.code === 'FUTU_VOUCHER_REQUIRED' || writeErr.code === 'FUTU_POSTING_ALREADY_CLAIMED') {
        if (isSameEffectDialog()) {
          const hadRef = Boolean(submittedPayload && submittedPayload.futu_posting && submittedPayload.futu_posting.reference);
          revealFutuVoucherForError(writeErr, hadRef);
        }
        return;
      }
      if (writeErr.code === 'LEDGER_MISMATCH' || writeErr.code === 'ACCOUNT_ARCHIVED') {
        if (isSameEffectDialog()) {
          if ($('effect-fieldset')) $('effect-fieldset').disabled = true;
          showNotice('effect-notice', writeErr.code === 'LEDGER_MISMATCH'
            ? '账本不匹配，本次确认被拒绝，余额未调整。请核对服务配置。'
            : (writeErr.message || '该账户已归档，无法确认。'));
          setEffectRetry('');
        }
        return;
      }
      if (writeErr.code === 'EFFECT_PREVIEW_STALE') {
        if (isSameEffectDialog()) {
          showNotice('effect-notice', writeErr.message || '余额依据已变化，本次未确认。请重新预览。');
          setEffectRetry('重新预览');
          $('effect-retry').focus({ preventScroll: true });
        }
        return;
      }
      if (writeErr.code === 'EFFECT_ALREADY_FINALIZED' || writeErr.code === 'EFFECT_CORRECTION_REQUIRED') {
        if (isSameEffectDialog()) {
          if ($('effect-fieldset')) $('effect-fieldset').disabled = true;
          setEffectRetry('');
          showNotice('effect-notice', writeErr.message || '该条现金影响状态已变化，未重复调整，请刷新查看最新状态。');
        }
        if (reqAccount === state.account && capturedGen === state.generation) {
          await loadCash().catch(() => {});
        }
        return;
      }
      if (isSameEffectDialog()) {
        showNotice('effect-notice', writeErr.message || '确认未完成，请刷新后核对');
        setEffectRetry('重新预览');
      }
      return;
    }

    const { status, data: result } = writeResp;
    if (isSameEffectDialog()) invalidateEffectPreview();
    const eff = result.latest_effect || {};
    const effId = eff.effect_id || activeEffect.effect_id;
    const effVer = eff.version ?? activeEffect.version ?? null;
    const isDeletedEff = Boolean(activeEffect.deleted);

    if (status === 202 || eff.state === 'applying' || eff.outcome_kind === 'applying' || eff.outcome_kind === 'pending' || (!eff.outcome_kind && !(result.idempotent_replay || result.already_applied))) {
      const isApplying = eff.state === 'applying' || eff.outcome_kind === 'applying';
      const p = settleCashWriteMutation({
        owner: reqAccount,
        recordId: activeEffect.record_id,
        opToken,
        includeHoldings: true,
        clearOnSuccess: false,
        noteSpec: {
          effectId: effId,
          version: effVer,
          isDeletedEffect: isDeletedEff,
          kind: 'confirm',
          type: 'processing',
          label: isDeletedEff ? (isApplying ? '核对处理中' : '已受理') : (isApplying ? '处理中' : '已受理'),
          detail: isApplying
            ? '正在处理，余额变动尚未完成。请勿重复提交。'
            : '确认请求已受理，尚无完成回执。请勿重复提交。',
          meta,
        },
      });
      if (isSameEffectDialog()) closeModal($('effect-confirm-dialog'));
      await p;
      return;
    }

    if (isEffectCompensationPending(eff)) {
      const p = settleCashWriteMutation({
        owner: reqAccount,
        recordId: activeEffect.record_id,
        opToken,
        includeHoldings: true,
        clearOnSuccess: false,
        noteSpec: {
          effectId: effId,
          version: effVer,
          isDeletedEffect: isDeletedEff,
          kind: 'confirm',
          type: 'alert',
          label: '需人工核查',
          detail: '确认未完全完成，需人工核查现金余额与待处理记录，请勿重复提交。',
          meta,
        },
      });
      if (isSameEffectDialog()) closeModal($('effect-confirm-dialog'));
      await p;
      return;
    }

    let doneMsg;
    if (result.idempotent_replay === true || (result.already_applied === true && eff.outcome_kind === 'balance_adjusted')) {
      const requestedAction = submittedPayload.external_action || '';
      const actionMismatch = (requestedAction === 'apply_delta' && eff.outcome_kind === 'record_only' && eff.outcome_detail === 'already_reflected')
        || (requestedAction === 'already_reflected' && eff.outcome_kind === 'balance_adjusted');
      if (actionMismatch || (eff.outcome_kind !== 'balance_adjusted' && eff.outcome_kind !== 'record_only')) {
        const p = settleCashWriteMutation({
          owner: reqAccount,
          recordId: activeEffect.record_id,
          opToken,
          includeHoldings: true,
          clearOnSuccess: false,
          noteSpec: {
            effectId: effId,
            version: effVer,
            isDeletedEffect: isDeletedEff,
            kind: 'confirm',
            type: 'alert',
            label: '原调整待核实',
            detail: actionMismatch
              ? '此前已按另一种方式确认，未重复调整。请人工核查流水与余额，勿重复提交。'
              : '此前已确认，仍缺原调整记录。请人工核查余额，勿重复提交。',
            meta,
          },
        });
        if (isSameEffectDialog()) closeModal($('effect-confirm-dialog'));
        await p;
        return;
      }
      doneMsg = eff.outcome_detail === 'already_reflected'
        ? '此前已确认，余额已包含'
        : '此前已确认，未重复调整';
    } else {
      doneMsg = eff.outcome_kind === 'balance_adjusted'
        ? (isDeletedEff ? '核对完成，余额已冲销' : '余额已调整')
        : eff.outcome_detail === 'already_reflected'
          ? '余额已包含，未重复调整'
          : eff.outcome_detail === 'futu_record_only'
            ? '富途已核对'
            : (isDeletedEff ? '核对完成，余额未变' : '已仅记录核对，余额未变');
    }
    const p = settleCashWriteMutation({
      owner: reqAccount,
      recordId: activeEffect.record_id,
      opToken,
      includeHoldings: true,
      clearOnSuccess: true,
      toastMsg: doneMsg,
      toastKind: 'info',
      refreshFailLabel: '已确认 · 刷新失败',
      provenSummary: doneMsg,
      noteSpec: {
        effectId: effId,
        version: effVer,
        isDeletedEffect: isDeletedEff,
        kind: 'refresh',
        type: 'refresh',
        label: '已确认 · 刷新中',
        detail: doneMsg + '，正在刷新列表…',
        reading: true,
        meta,
      },
    });
    if (isSameEffectDialog()) closeModal($('effect-confirm-dialog'));
    await p;
  });

  function cashRowMatchesDedupIdentity(row, expected, owner = '') {
    if (!row || !expected) return false;
    if (owner && row.account && row.account !== owner) return false;
    if (row.flow_date !== expected.flow_date) return false;
    if (String(row.broker || '').trim() !== String(expected.broker || '').trim()) return false;
    if (String(row.currency || '').toUpperCase() !== String(expected.currency || '').toUpperCase()) return false;
    const rowType = row.flow_type || (String(row.amount || '').startsWith('-') ? 'WITHDRAW' : 'DEPOSIT');
    if (rowType !== expected.flow_type) return false;
    const rowAbs = parseOptionalDecimal(String(row.amount || '').replace(/^-/, ''));
    if (rowAbs === null || expected.abs_amount === null) return false;
    return decimalCompare(rowAbs, expected.abs_amount) === 0;
  }

  function cashFactsMatch(entity, expected, rawAmount) {
    if (!entity || !expected) return false;
    if (entity.flow_date !== expected.flow_date) return false;
    if (entity.broker !== expected.broker) return false;
    if (entity.flow_type !== expected.flow_type) return false;
    if (entity.currency !== expected.currency) return false;
    if ((entity.remark || '') !== (expected.remark || '')) return false;
    const absVal = parseOptionalDecimal(String(rawAmount ?? '').replace(/^-/, ''));
    if (absVal === null || expected.abs_amount === null) return false;
    return decimalCompare(absVal, expected.abs_amount) === 0;
  }

  function describeFocusTrigger(el) {
    if (!el || el === document.body || el === document.documentElement) return null;
    if (el.id && (el.id.startsWith('cf-check-') || el.id.startsWith('cf-toggle-') || el.id === 'cash-reconcile-fx-btn' || el.id === 'cash-add-deposit-btn' || el.id === 'cash-add-withdraw-btn' || el.id === 'holding-add-btn')) {
      return { kind: 'id', id: el.id };
    }
    const rowTr = el.closest('tr[data-record-id]');
    if (rowTr) {
      const table = rowTr.closest('table');
      return {
        kind: 'rowBtn',
        tableId: (table && table.id) || 'cash-table',
        recordId: rowTr.dataset.recordId,
        action: el.dataset.action || (el.classList.contains('is-primary') ? 'confirm' : ''),
      };
    }
    if (el.dataset && el.dataset.effectId && el.closest('#cash-pending')) {
      const bar = el.closest('[data-record-id]');
      return { kind: 'effect', effectId: el.dataset.effectId, recordId: (bar && bar.dataset.recordId) || '' };
    }
    if (el.id) return { kind: 'id', id: el.id };
    return null;
  }

  function restoreModalTriggerFocus(snap) {
    if (!snap || document.querySelector('dialog[open]')) return false;
    let target = null;
    if (snap.kind === 'id') {
      target = document.getElementById(snap.id);
    } else if (snap.kind === 'effect') {
      const host = $('cash-pending');
      if (host) {
        target = [...host.querySelectorAll('button[data-effect-id]')].find(b => b.dataset.effectId === snap.effectId) || null;
      }
      if (!isCashFocusTargetUsable(target) && snap.recordId) {
        target = document.getElementById('cf-check-' + snap.recordId);
      }
    } else if (snap.kind === 'rowBtn') {
      const tableEl = $(snap.tableId || 'cash-table');
      const tbody = tableEl && tableEl.tBodies[0];
      const tr = tbody && [...tbody.querySelectorAll('tr[data-record-id]')].find(r => r.dataset.recordId === snap.recordId);
      if (tr) {
        if (snap.action === 'confirm') target = tr.querySelector('button.is-primary');
        else if (snap.action) target = tr.querySelector('button[data-action="' + snap.action + '"]');
        const checkEl = document.getElementById('cf-check-' + snap.recordId);
        if (!isCashFocusTargetUsable(target)) {
          if (checkEl && checkEl.disabled) {
            const toggleEl = document.getElementById('cf-toggle-' + snap.recordId);
            if (isCashFocusTargetUsable(toggleEl)) {
              toggleEl.focus({ preventScroll: true });
              return true;
            }
            return false;
          }
          target = checkEl;
        }
        if (!isCashFocusTargetUsable(target)) target = tr.querySelector('button:not([disabled])');
      } else if (snap.recordId) {
        const checkEl = document.getElementById('cf-check-' + snap.recordId);
        if (checkEl && checkEl.disabled) {
          const toggleEl = document.getElementById('cf-toggle-' + snap.recordId);
          if (isCashFocusTargetUsable(toggleEl)) {
            toggleEl.focus({ preventScroll: true });
            return true;
          }
          return false;
        }
        target = checkEl;
      }
    }
    if (isCashFocusTargetUsable(target)) {
      target.focus({ preventScroll: true });
      return true;
    }
    if (state.view === 'cash') {
      return restoreCashFocusAfterResolve(snap.recordId || '');
    }
    return false;
  }

  function isCashFocusTargetUsable(el) {
    return Boolean(el && el.isConnected && !el.disabled && !el.closest('[hidden]'));
  }

  function captureCashAreaFocus() {
    if (document.querySelector('dialog[open]')) return null;
    const ae = document.activeElement;
    if (!ae || ae === document.body || ae === document.documentElement) return null;
    if (!ae.closest('#cash-table, #cash-pending, #cash-receipt-feed')) return null;
    if (ae.id && (ae.id.startsWith('cf-check-') || ae.id.startsWith('cf-toggle-') || ae.id === 'cash-reconcile-fx-btn')) {
      return { kind: 'id', id: ae.id };
    }
    const rowTr = ae.closest('tr[data-record-id]');
    if (rowTr) {
      return {
        kind: 'rowBtn',
        recordId: rowTr.dataset.recordId,
        action: ae.dataset.action || (ae.classList.contains('is-primary') ? 'confirm' : ''),
      };
    }
    if (ae.dataset && ae.dataset.effectId && ae.closest('#cash-pending')) {
      return { kind: 'effect', effectId: ae.dataset.effectId };
    }
    return null;
  }

  function restoreCapturedCashFocus(snap) {
    if (!snap || document.querySelector('dialog[open]')) return false;
    const cur = document.activeElement;
    if (cur && cur !== document.body && cur !== document.documentElement && cur.isConnected) return false;
    let target = null;
    if (snap.kind === 'id') {
      target = document.getElementById(snap.id);
    } else if (snap.kind === 'effect') {
      const host = $('cash-pending');
      if (host) {
        target = [...host.querySelectorAll('button[data-effect-id]')].find(b => b.dataset.effectId === snap.effectId) || null;
      }
    } else if (snap.kind === 'rowBtn') {
      const tbody = $('cash-table') && $('cash-table').tBodies[0];
      const tr = tbody && [...tbody.querySelectorAll('tr[data-record-id]')].find(r => r.dataset.recordId === snap.recordId);
      if (tr) {
        if (snap.action === 'confirm') target = tr.querySelector('button.is-primary');
        else if (snap.action) target = tr.querySelector('button[data-action="' + snap.action + '"]');
        if (!isCashFocusTargetUsable(target)) target = tr.querySelector('button:not([disabled])');
      }
    }
    if (isCashFocusTargetUsable(target)) {
      target.focus({ preventScroll: true });
      return true;
    }
    return false;
  }

  function shouldManageCashRecheckFocus(startedOnThisReceipt, recordId, allowBodyFocus = false) {
    if (document.querySelector('dialog[open]')) return false;
    const ae = document.activeElement;
    if (!ae || ae === document.body || ae === document.documentElement) {
      return Boolean(startedOnThisReceipt || allowBodyFocus);
    }
    return ae.id === 'cf-check-' + recordId || ae.id === 'cf-toggle-' + recordId;
  }

  function restoreCashFocusAfterResolve(recordId) {
    if (document.querySelector('dialog[open]')) return false;
    const tbody = $('cash-table') && $('cash-table').tBodies[0];
    const pendingHost = $('cash-pending');
    const candidates = [];
    if (tbody) {
      const sameRow = [...tbody.querySelectorAll('tr[data-record-id]')].find(tr => tr.dataset.recordId === recordId);
      if (sameRow) candidates.push(sameRow.querySelector('button:not([disabled])'));
    }
    if (pendingHost) {
      const sameBar = [...pendingHost.querySelectorAll('.cash-pending-bar[data-record-id]')].find(b => b.dataset.recordId === recordId);
      if (sameBar) candidates.push(sameBar.querySelector('button:not([disabled])'));
    }
    candidates.push(
      document.querySelector('#cash-table .cf-fb-check:not([disabled]), #cash-receipt-feed .cf-fb-check:not([disabled]), #cash-pending .cf-fb-check:not([disabled])'),
      document.querySelector('#cash-pending button:not([disabled])'),
      document.querySelector('#cash-table tbody button:not([disabled])'),
      $('cash-add-deposit-btn')
    );
    for (const el of candidates) {
      if (isCashFocusTargetUsable(el)) {
        el.focus({ preventScroll: true });
        return true;
      }
    }
    return false;
  }

  function findDeletedPendingEffect(note, owner, snapshot) {
    if (!snapshot || snapshot.effects_available === false) return null;
    return (snapshot.pending_effects || []).find(e => (
      e.deleted
      && (!e.account || e.account === owner)
      && ((note.effectId && e.effect_id === note.effectId) || e.record_id === note.recordId)
    )) || null;
  }

  function recordObservedDeletedEffect(note, matched) {
    if (!note || !matched) return;
    note.isPendingScan = false;
    note.effectId = matched.effect_id || note.effectId || null;
    note.version = matched.version ?? note.version ?? null;
  }

  function evaluateDeletedPendingEffect(note, owner, freshData) {
    if (!freshData || freshData.effects_available === false) {
      note.kind = 'delete_scan';
      note.type = 'alert';
      note.label = '已删除 · 冲销待核实';
      updateCashNoteDetail(note, '流水已删除，但现金影响状态暂不可用，无法确认冲销是否完成。请稍后重新检查，无需再次删除。');
      return { handedOff: false, matched: null, stateKind: 'unavailable' };
    }
    const matched = findDeletedPendingEffect(note, owner, freshData);
    if (!matched) {
      note.kind = 'delete_scan';
      if (note.isPendingScan) {
        note.type = 'processing';
        note.label = '已删除 · 等待扫描';
        updateCashNoteDetail(note, '流水已删除，列表暂未发现核对项。余额处理仍待核实。');
      } else {
        note.type = 'alert';
        note.label = '已删除 · 冲销待核实';
        updateCashNoteDetail(note, '流水已删除，当前列表未见对应删除核对项，余额冲销状态待核实。请人工核查余额或稍后重新检查，无需再次删除。');
      }
      return { handedOff: false, matched: null, stateKind: 'missing' };
    }
    recordObservedDeletedEffect(note, matched);
    if (isEffectApplying(matched)) {
      note.kind = 'delete_scan';
      note.type = 'processing';
      note.label = '核对处理中';
      updateCashNoteDetail(note, '流水已删除，冲销核对仍在处理中。请稍后重新检查，勿重复提交。');
      return { handedOff: false, matched, stateKind: 'applying' };
    }
    if (isEffectCompensationPending(matched)) {
      note.kind = 'delete_scan';
      note.type = 'alert';
      note.label = '需人工复核';
      updateCashNoteDetail(note, '流水已删除，余额冲销未完成，需人工复核现金余额。请勿重复提交。');
      return { handedOff: false, matched, stateKind: 'compensation_pending' };
    }
    if (!matched.can_confirm_effect) {
      note.kind = 'delete_scan';
      note.type = 'processing';
      note.label = '已删除 · 暂不可核对';
      const blockedMsg = (matched.outcome_detail === 'preview_blocked' || matched.state === 'blocked')
        ? '流水已删除，删除冲销预览受阻且当前暂不可确认。请稍后重新检查，无需再次删除。'
        : '流水已删除，删除核对项当前暂不可确认。请稍后重新检查，无需再次删除。';
      updateCashNoteDetail(note, blockedMsg);
      return { handedOff: false, matched, stateKind: 'non_confirmable' };
    }
    clearCashNote(owner, note.recordId);
    return { handedOff: true, matched, stateKind: 'confirmable' };
  }

  async function recheckCashNote(note, checkBtn, toggleBtn) {
    if (note.reading) return;
    const reqGen = state.generation;
    const owner = note.owner;
    const token = ++recheckReqSeq;
    const activeBefore = document.activeElement;
    const focusWasCheck = activeBefore === checkBtn;
    const focusWasToggle = activeBefore === toggleBtn;
    const startedOnThisReceipt = focusWasCheck || focusWasToggle;
    note.reading = true;
    note.readingToken = token;
    checkBtn.disabled = true;
    checkBtn.textContent = '检查中…';

    const isStaleCall = () => (
      owner !== state.account
      || reqGen !== state.generation
      || cashNotes.get(note.key) !== note
      || note.readingToken !== token
    );

    const finishRecheck = (resolvedMsg = '', toastKind = 'info') => {
      if (note.readingToken === token) {
        note.reading = false;
        note.readingToken = 0;
      }
      if (owner !== state.account || reqGen !== state.generation) return;
      const aeBeforeFinish = document.activeElement;
      const stayOnToggle = Boolean(aeBeforeFinish && aeBeforeFinish.id === 'cf-toggle-' + note.recordId);
      const canManageFocus = shouldManageCashRecheckFocus(startedOnThisReceipt, note.recordId);
      if (resolvedMsg) {
        clearCashNote(owner, note.recordId);
        if (state.cashData) renderCashData(state.cashData);
        else renderCashReceipts();
        if (canManageFocus) restoreCashFocusAfterResolve(note.recordId);
        showToast(resolvedMsg, toastKind, 2600, owner);
        announceCashLive(resolvedMsg);
        return;
      }
      renderCashReceipts();
      if (canManageFocus) {
        const freshCheck = document.getElementById('cf-check-' + note.recordId);
        const freshToggle = document.getElementById('cf-toggle-' + note.recordId);
        if ((stayOnToggle || (!focusWasCheck && focusWasToggle)) && isCashFocusTargetUsable(freshToggle)) {
          freshToggle.focus({ preventScroll: true });
        } else if (isCashFocusTargetUsable(freshCheck)) {
          freshCheck.focus({ preventScroll: true });
        } else if (isCashFocusTargetUsable(freshToggle)) {
          freshToggle.focus({ preventScroll: true });
        }
      }
      announceCashLive(note.label + '。' + note.detail);
    };

    const handoffResolved = async (includeHoldings, toastMsg, refreshFailLabel) => {
      const refreshed = await refreshAfterCashMutation(includeHoldings);
      if (isStaleCall()) return;
      if (!refreshed) {
        note.kind = 'refresh';
        note.type = 'refresh';
        note.label = refreshFailLabel;
        note.provenSummary = toastMsg;
        note.detail = composeRefreshFailDetail(note, false);
        finishRecheck('');
        return;
      }
      finishRecheck(toastMsg);
    };

    const applyDeleteOutcome = (evalData, handoffMsg) => {
      const canManageFocus = shouldManageCashRecheckFocus(startedOnThisReceipt, note.recordId, true);
      const outcome = evaluateDeletedPendingEffect(note, owner, evalData);
      if (outcome.handedOff) {
        if (note.readingToken === token) {
          note.reading = false;
          note.readingToken = 0;
        }
        if (state.cashData) renderCashData(state.cashData);
        else renderCashReceipts();
        if (canManageFocus) focusPendingEffectButton(outcome.matched.effect_id, note.recordId);
        showToast(handoffMsg, 'warn', 2600, owner);
        announceCashLive(handoffMsg);
        return;
      }
      finishRecheck('');
    };

    const settleDeleteRecheck = async (firstSnapshot, handoffMsg) => {
      const firstMatched = findDeletedPendingEffect(note, owner, firstSnapshot);
      recordObservedDeletedEffect(note, firstMatched);

      const oldListHasDeletedRow = Boolean(
        state.cashData && (state.cashData.items || []).some(r => r.record_id === note.recordId)
      );
      const firstConfirmable = isDeletedEffectConfirmable(firstMatched);
      const needSync = Boolean(note.listRefreshFailed || oldListHasDeletedRow || firstConfirmable);

      let syncState = 'not_needed';
      if (needSync) {
        const refreshed = await refreshAfterCashMutation(Boolean(firstConfirmable || oldListHasDeletedRow));
        if (isStaleCall()) return;
        syncState = refreshed ? 'applied' : 'failed';
        if (!refreshed) note.listRefreshFailed = true;
      }

      if (syncState !== 'applied' && firstConfirmable) {
        note.kind = 'delete_reconcile_refresh';
        note.type = 'refresh';
        note.label = '已删除 · 刷新失败';
        note.provenSummary = '流水已删除，冲销仍待核对';
        note.baseDetail = '';
        note.detail = composeRefreshFailDetail(note, false);
        finishRecheck('');
        return;
      }

      const evalData = (syncState === 'applied' && state.cashData) ? state.cashData : firstSnapshot;
      applyDeleteOutcome(evalData, handoffMsg);
    };

    try {
      if (note.kind === 'write_rejected') {
        const ok = await refreshAfterCashMutation(false);
        if (isStaleCall()) return;
        if (!ok) {
          note.detail = (note.shortReason || note.label) + '。列表刷新失败，请稍后重试。';
          finishRecheck('');
          return;
        }
        finishRecheck('列表已刷新');
        renderCashDrawerExternalReject();
        return;
      }

      if (note.kind === 'create_uncertain') {
        const ok = await refreshAfterCashMutation(false);
        if (isStaleCall()) return;
        if (!ok) {
          note.detail = '未收到新增流水结果，且列表刷新失败。请稍后重新检查，勿重复提交。';
          finishRecheck('');
          renderCashDrawerExternalReject();
          return;
        }
        const fetched = await fetchUnfilteredCashRows(owner, reqGen, isStaleCall);
        if (!fetched) return;
        const { allRows, unfilteredOk } = fetched;
        const matches = note.expectedFacts
          ? allRows.filter(r => cashRowMatchesDedupIdentity(r, note.expectedFacts, owner))
          : [];
        if (!unfilteredOk && matches.length === 0) {
          note.detail = '当前仅刷新了筛选范围，未确认该笔新增是否入账，请清空筛选后人工核对，勿重复提交。';
        } else if (matches.length === 1) {
          note.detail = '列表已见同要素流水（' + formatCashFlowBrief(matches[0]) + '），可能已入账，请人工核对，勿重复提交。';
        } else if (matches.length > 1) {
          note.detail = '列表存在多笔同要素流水，无法确认本次是否已入账，请人工核对，勿重复提交。';
        } else {
          note.detail = '暂未在列表查到该笔流水，仍不能排除已提交，请人工核对，勿盲目重录。';
        }
        note.latestSummary = note.detail;
        finishRecheck('');
        renderCashDrawerExternalReject();
        return;
      }

      if (note.type === 'refresh') {
        const ok = await refreshAfterCashMutation(true);
        if (isStaleCall()) return;
        if (!ok) {
          note.detail = composeRefreshFailDetail(note, true);
          finishRecheck('');
          return;
        }
        if (note.kind === 'delete_reconcile_refresh') {
          applyDeleteOutcome(state.cashData || {}, '列表已刷新，请完成删除核对');
          return;
        }
        finishRecheck('列表已刷新');
        return;
      }

      let freshAll = null;
      try {
        freshAll = await api('/api/accounts/' + encodeURIComponent(owner) + '/cash-flows', reqGen);
      } catch (_err) {
        if (isStaleCall()) return;
        if (note.listRefreshFailed) {
          note.detail = (note.baseDetail || '') + ' 再次刷新列表仍失败，页面汇总与明细仍为旧数据，请稍后重试，勿重复提交。';
        } else {
          note.detail = '列表刷新失败，结果未知。请人工核查流水与余额，勿重复提交。';
        }
        finishRecheck('');
        return;
      }
      if (!freshAll || isStaleCall()) return;

      const syncStaleListIfNeeded = async () => {
        if (note.listRefreshFailed) await refreshAfterCashMutation(false);
      };

      const items = freshAll.items || [];
      const row = items.find(r => r.record_id === note.recordId) || null;

      if (note.kind === 'create_scan' || note.kind === 'edit_scan' || note.kind === 'edit_uncertain') {
        const isUncertainEdit = note.kind === 'edit_uncertain';
        const isEditKind = note.kind === 'edit_scan' || isUncertainEdit;
        if (!row) {
          await syncStaleListIfNeeded();
          if (isStaleCall()) return;
          updateCashNoteDetail(note, isUncertainEdit
            ? '列表未见这笔流水，修改结果未知。请人工核查流水与余额，勿重复提交。'
            : (isEditKind
                ? '列表暂未反映本次修改后的流水内容，请稍后重新检查，勿重复提交。'
                : '列表暂未反映本次保存的流水内容，请稍后重新检查，勿重复提交。'));
          finishRecheck('');
          return;
        }
        if (note.expectedFacts && !cashFactsMatch(row, note.expectedFacts, row.amount)) {
          await syncStaleListIfNeeded();
          if (isStaleCall()) return;
          updateCashNoteDetail(note, isUncertainEdit
            ? '列表仍显示修改前的流水内容，未确认本次修改是否生效。请人工核查后再决定是否操作，勿盲目重复提交。'
            : (isEditKind
                ? '列表暂未反映本次修改后的流水内容，请稍后重新检查，勿重复提交。'
                : '列表暂未反映本次保存的流水内容，请稍后重新检查，勿重复提交。'));
          finishRecheck('');
          return;
        }
        if (row.is_pending_reconcile) {
          const fxMsg = isUncertainEdit ? '已核实，修改已保存（汇率待补）' : '已保存原币，汇率待补';
          await handoffResolved(false, fxMsg, '已核实 · 刷新失败');
          return;
        }
        const eff = row.latest_effect;
        const effAcctMatch = eff && (!eff.account || eff.account === owner);
        if (eff && effAcctMatch) {
          const isNewEffect = note.kind === 'create_scan'
            || !note.priorEffectId
            || eff.effect_id !== note.priorEffectId
            || (note.priorEffectVersion !== null && note.priorEffectVersion !== undefined && eff.version !== note.priorEffectVersion);

          if (isEditKind && !isNewEffect) {
            await syncStaleListIfNeeded();
            if (isStaleCall()) return;
            updateCashNoteDetail(note, isUncertainEdit
              ? '列表已反映本次修改内容，但仍是修改前的旧影响记录，尚未扫描到新影响。请稍后重新检查，勿重复提交。'
              : '列表仍是修改前的旧影响记录，尚未扫描到本次修改的新影响。请稍后重新检查，勿重复提交。');
            finishRecheck('');
            return;
          }

          if (note.expectedFacts && !cashFactsMatch(eff, note.expectedFacts, eff.display_amount ?? eff.signed_amount)) {
            await syncStaleListIfNeeded();
            if (isStaleCall()) return;
            updateCashNoteDetail(note, '最新影响记录与本次保存内容不匹配，未能证明本次扫描完成。请人工核查后再试，勿重复提交。');
            finishRecheck('');
            return;
          }

          if (isEffectApplying(eff)) {
            await syncStaleListIfNeeded();
            if (isStaleCall()) return;
            note.kind = 'confirm';
            note.effectId = eff.effect_id || null;
            note.version = eff.version ?? null;
            note.label = '处理中';
            note.type = 'processing';
            updateCashNoteDetail(note, '最新记录仍在处理中，余额变动尚未确认。请勿重复提交。');
            finishRecheck('');
            return;
          }
          if (isEffectCompensationPending(eff)) {
            await syncStaleListIfNeeded();
            if (isStaleCall()) return;
            note.kind = 'confirm';
            note.effectId = eff.effect_id || null;
            note.version = eff.version ?? null;
            note.label = '需人工核查';
            note.type = 'alert';
            updateCashNoteDetail(note, '仍需人工核查本笔流水与现金余额，请勿重复提交。');
            finishRecheck('');
            return;
          }

          let scanMsg = isUncertainEdit ? '已核实修改已生效，请查看当前处理状态' : '已扫描，请查看当前处理状态';
          if (row.can_confirm_effect && eff.can_confirm_effect) {
            scanMsg = isUncertainEdit
              ? '已核实修改已生效，可核对修改后的现金影响'
              : (note.kind === 'edit_scan' ? '已扫描，可核对修改后的现金影响' : '已扫描，可核对现金影响');
          } else if (eff.state === 'scheduled') {
            scanMsg = isUncertainEdit ? '已核实修改已生效，新影响暂不可确认' : '已扫描，新影响暂不可确认';
          } else if (eff.outcome_kind === 'balance_adjusted' || eff.outcome_kind === 'record_only') {
            scanMsg = isUncertainEdit ? '已核实修改已生效，当前记录已完成核对' : '已扫描，当前记录已完成核对';
          }
          await handoffResolved(false, scanMsg, isUncertainEdit ? '已核实 · 刷新失败' : '已扫描 · 刷新失败');
          return;
        }
        await syncStaleListIfNeeded();
        if (isStaleCall()) return;
        updateCashNoteDetail(note, isUncertainEdit
          ? '列表已反映本次修改内容，但暂未发现新的现金影响记录。请稍后重新检查，勿重复提交。'
          : (note.kind === 'edit_scan'
              ? '列表暂未发现修改后的现金影响记录，请稍后重新检查。'
              : '列表暂未发现现金影响记录，请稍后重新检查。'));
        finishRecheck('');
        return;
      }

      if (note.kind === 'delete_scan') {
        await settleDeleteRecheck(freshAll, '已发现删除核对项，请完成核对');
        return;
      }

      if (note.kind === 'delete_uncertain') {
        if (row) {
          updateCashNoteDetail(note, '列表仍存在这笔流水，删除尚未确认完成。请人工核查后再决定是否操作。');
          finishRecheck('');
          return;
        }
        if (freshAll.effects_available === false) {
          updateCashNoteDetail(note, '列表未见这笔流水且现金影响状态暂不可用，删除与余额处理结果未知。请稍后重新检查或人工核查，勿重复提交。');
          finishRecheck('');
          return;
        }
        const matchedDel = findDeletedPendingEffect(note, owner, freshAll);
        if (matchedDel) {
          await settleDeleteRecheck(freshAll, '流水已删除，请完成删除核对');
          return;
        }
        updateCashNoteDetail(note, '列表未见这笔流水，删除与余额处理结果未知。请人工核查流水与余额，勿重复提交。');
        finishRecheck('');
        return;
      }

      if (note.kind === 'confirm') {
        const verdict = evaluateConfirmEffectSnapshot(note, freshAll);
        if (verdict.resolved) {
          await handoffResolved(true, verdict.msg, '已核实 · 刷新失败');
          return;
        }
        note.label = verdict.label;
        note.type = verdict.type;
        updateCashNoteDetail(note, verdict.detail);
        finishRecheck('');
      }
    } finally {
      if (note.readingToken === token) {
        note.reading = false;
        note.readingToken = 0;
      }
    }
  }

  function buildReceiptControls(note, panelEl, detailId) {
    const controls = node('span', undefined, 'cf-fb-controls');
    const isRefreshLike = note.type === 'refresh' || note.kind === 'write_rejected' || note.kind === 'create_uncertain';
    const checkBtn = node('button', note.reading ? '检查中…' : (isRefreshLike ? '刷新列表' : '重新检查'), 'cf-fb-check');
    checkBtn.type = 'button';
    checkBtn.id = 'cf-check-' + note.recordId;
    checkBtn.disabled = Boolean(note.reading);
    const toggleBtn = node('button', note.expanded ? '收起' : '详情', 'cf-fb-toggle');
    toggleBtn.type = 'button';
    toggleBtn.id = 'cf-toggle-' + note.recordId;
    toggleBtn.setAttribute('aria-expanded', String(Boolean(note.expanded)));
    toggleBtn.setAttribute('aria-controls', detailId);
    panelEl.hidden = !note.expanded;
    const setExpanded = on => {
      note.expanded = Boolean(on);
      panelEl.hidden = !note.expanded;
      toggleBtn.textContent = note.expanded ? '收起' : '详情';
      toggleBtn.setAttribute('aria-expanded', String(note.expanded));
    };
    toggleBtn.addEventListener('click', () => {
      setExpanded(!note.expanded);
      if (note.expanded) panelEl.scrollIntoView({ block: 'nearest' });
    });
    toggleBtn.addEventListener('keydown', e => {
      if (e.key === 'Escape' && note.expanded) {
        e.preventDefault();
        e.stopPropagation();
        setExpanded(false);
      }
    });
    checkBtn.addEventListener('click', () => recheckCashNote(note, checkBtn, toggleBtn));
    controls.append(checkBtn, toggleBtn);
    if (note.kind === 'write_rejected') {
      const dismissBtn = node('button', '关闭', 'cf-fb-toggle cf-fb-dismiss');
      dismissBtn.type = 'button';
      dismissBtn.addEventListener('click', () => {
        clearCashNote(note.owner, note.recordId);
        if (state.cashData) renderCashData(state.cashData);
        else renderCashReceipts();
        renderCashDrawerExternalReject();
      });
      controls.append(dismissBtn);
    }
    return controls;
  }

  function renderCashReceipts(opts = {}) {
    const skipSummary = Boolean(opts && opts.skipSummary);
    const feed = $('cash-receipt-feed');
    const tbody = $('cash-table') && $('cash-table').tBodies[0];
    const pendingHost = $('cash-pending');
    if (!feed || !tbody) return;

    const focusSnap = captureCashAreaFocus();

    // Remove previous in-table detail rows and restore clean slate on feed
    tbody.querySelectorAll('tr.cf-receipt-panel').forEach(tr => tr.remove());
    feed.replaceChildren();
    feed.hidden = true;

    const notes = accountNotes(state.account);
    if (!notes.length) {
      if (!skipSummary && state.cashData) renderCashSummary(state.cashData.summary, state.cashData.items, state.cashData);
      syncCashBlockerAction();
      restoreCapturedCashFocus(focusSnap);
      return;
    }

    const rowMap = new Map();
    tbody.querySelectorAll('tr[data-record-id]').forEach(tr => {
      rowMap.set(tr.dataset.recordId, tr);
    });
    const pendingBarMap = new Map();
    if (pendingHost) {
      pendingHost.querySelectorAll('.cash-pending-bar[data-record-id]').forEach(bar => {
        pendingBarMap.set(bar.dataset.recordId, bar);
      });
    }

    for (const note of notes) {
      const tr = rowMap.get(note.recordId);
      const pendingBar = pendingBarMap.get(note.recordId);
      const displayLabel = note.label;
      const stateEl = node('span', displayLabel, 'cf-fb-state is-' + (note.type || 'alert'));
      const detailId = 'cf-detail-' + note.recordId;
      const detailDiv = node('div', note.detail, 'cf-fb-detail');
      detailDiv.id = detailId;

      if (tr) {
        // Dedup: if rendered in-place in table, hide matching pending bar to avoid duplicates
        if (pendingBar) pendingBar.hidden = true;
        const panelTr = node('tr', undefined, 'cf-receipt-panel');
        const td = node('td');
        td.colSpan = 9;
        td.append(detailDiv);
        panelTr.append(td);
        const controls = buildReceiptControls(note, panelTr, detailId);
        tr.cells[7].replaceChildren(stateEl);
        tr.cells[8].replaceChildren(controls);
        tr.after(panelTr);
      } else if (pendingBar && !pendingBar.hidden && pendingBar.dataset.deleted === 'true') {
        // Dedup: render receipt inside the existing deleted-row pending bar
        pendingBar.classList.add('is-receipt-bar');
        const controls = buildReceiptControls(note, detailDiv, detailId);
        const headRow = node('div', undefined, 'cf-fb-mini-head');
        const meta = node('span', undefined, 'cf-fb-meta');
        if (note.meta && note.meta.head) meta.append(document.createTextNode(note.meta.head + '  '));
        if (note.meta && note.meta.amtText) meta.append(node('b', note.meta.amtText));
        headRow.append(meta, stateEl, controls);
        pendingBar.replaceChildren(headRow, detailDiv);
      } else {
        // Off-filter non-deleted row or deleted row without pending bar: single compact mini row in #cash-receipt-feed
        if (pendingBar) pendingBar.hidden = true;
        const mini = node('div', undefined, 'cf-fb-mini');
        const controls = buildReceiptControls(note, detailDiv, detailId);
        const headRow = node('div', undefined, 'cf-fb-mini-head');
        const meta = node('span', undefined, 'cf-fb-meta');
        if (note.meta && note.meta.head) meta.append(document.createTextNode(note.meta.head + '  '));
        if (note.meta && note.meta.amtText) meta.append(node('b', note.meta.amtText));
        headRow.append(meta, stateEl, controls);
        mini.append(headRow, detailDiv);
        feed.append(mini);
        feed.hidden = false;
      }
    }
    if (pendingHost) {
      const anyVisibleBar = [...pendingHost.children].some(ch => !ch.hidden);
      pendingHost.hidden = !anyVisibleBar;
    }
    if (!skipSummary && state.cashData) renderCashSummary(state.cashData.summary, state.cashData.items, state.cashData);
    syncCashBlockerAction();
    restoreCapturedCashFocus(focusSnap);
  }

  async function refreshOverviewStatus() {
    const reqGen = state.generation;
    const ovSeq = ++state.overviewSeq;
    const navReadSeq = ++state.navBlockerReadSeq;
    let data = null;
    try {
      data = await api(path('overview'), reqGen);
    } catch (err) {
      finalizeOverviewFailure(reqGen, ovSeq, err);
      throw err;
    }
    if (!data || reqGen !== state.generation || ovSeq !== state.overviewSeq) return false;
    const hadOverview = Boolean(state.overview);
    state.overview = data;
    state.quality = data.quality_summary;
    renderOverviewUpdate(data.post_snapshot_holdings_update);
    renderKpis(data);
    renderRefresh(data.sync_status);
    publishNavBlockers(data.nav_blockers, navReadSeq, reqGen);
    publishNavCoverageSummary(data.nav_coverage_summary, reqGen, (data.account || {}).account_id);
    renderCategoryAllocation((data.allocation_breakdown || {}).by_category || []);
    renderTopHoldingsAllocation((data.allocation_breakdown || {}).top_holdings || []);
    renderHeaderContext();
    renderQualityChrome();
    syncOpenQualityPopoverFooter();
    if (!hadOverview) showNotice('business-notice', '');
    return true;
  }

  /* Shared account-level pending count & off-filter deduplication (used by Cash Summary + Quality Popover) */
  function computeAccountPendingSummary(data, blockersOverride = null) {
    const blockers = blockersOverride || (data && data.nav_blockers) || null;
    const pendingEffects = (data && data.pending_effects) || [];
    const pendingFxCount = Number((blockers && blockers.pending_fx_count) || 0);
    const visibleItems = (data && data.items) || [];
    const visibleIds = new Set(visibleItems.map(r => r.record_id));
    const activeNoteList = accountNotes(state.account);
    const recordNoteList = activeNoteList.filter(n => (
      n.kind !== 'write_rejected'
      && !String(n.recordId || '').startsWith('__fx_')
      && !String(n.recordId || '').startsWith('__create_')
    ));
    const activeNoteIds = new Set(recordNoteList.map(n => n.recordId));

    // Account-level pending count (deduped across pending_effects, record notes, and visible pending FX).
    // When off-filter pending FX exists alongside any off-filter non-deleted pending effect or local record note,
    // aggregate pending_fx_count does not identify record IDs, so overlap cannot be disproved -> unknown.
    const pendingIdSet = new Set();
    for (const e of pendingEffects) pendingIdSet.add(e.record_id);
    for (const n of recordNoteList) pendingIdSet.add(n.recordId);
    const visiblePendingFxIds = new Set(visibleItems.filter(r => r.is_pending_reconcile).map(r => r.record_id));
    for (const id of visiblePendingFxIds) pendingIdSet.add(id);
    const hiddenPendingFxCount = Math.max(0, pendingFxCount - visiblePendingFxIds.size);
    const offFilterPendingEffectCount = pendingEffects.filter(e => !e.deleted && !visibleIds.has(e.record_id)).length;
    const offFilterLocalNoteCount = recordNoteList.filter(n => !visibleIds.has(n.recordId)).length;
    const overlapUncertain = hiddenPendingFxCount > 0 && (offFilterPendingEffectCount > 0 || offFilterLocalNoteCount > 0);
    const totalAccountPending = pendingIdSet.size + hiddenPendingFxCount;
    const effectsUnavailable = Boolean(data && data.effects_available === false);
    const hasRefreshStale = activeNoteList.some(n => (n.type === 'refresh' && !n.reading) || n.listRefreshFailed);
    const hiddenEffectCount = pendingEffects.filter(e => !e.deleted && !visibleIds.has(e.record_id) && !activeNoteIds.has(e.record_id)).length;
    const offFilterCount = hiddenEffectCount + hiddenPendingFxCount;
    return {
      blockers,
      overlapUncertain,
      totalAccountPending,
      effectsUnavailable,
      hasRefreshStale,
      offFilterCount,
    };
  }

  /* Cash Flows: 4 Summary Cards (Filtered 净出入金/入金/出金 + Account-Level 全部待核实 & NAV Blocker) */
  function renderCashSummary(summary, items, data = state.cashData) {
    const host = $('cash-summary');
    host.removeAttribute('aria-busy');
    host.replaceChildren();
    const completed = (items || []).filter(r => !r.is_pending_reconcile);
    const depCount = completed.filter(r => r.flow_type === 'DEPOSIT').length;
    const wdCount = completed.filter(r => r.flow_type === 'WITHDRAW').length;
    const appliedFilter = state.cashAppliedFilter || { year: '', type: '' };
    const yearVal = appliedFilter.year || '';
    const dirVal = appliedFilter.type || '';
    const dirNames = { DEPOSIT: '仅看入金', WITHDRAW: '仅看出金', PENDING: '仅看待核实' };
    const availYears = ((data && data.available_years) || [])
      .map(y => String(y || '').trim())
      .filter(y => /^\d{4}$/.test(y))
      .sort();
    const allYearsLabel = availYears.length >= 2
      ? (availYears[0] + '–' + availYears[availYears.length - 1])
      : availYears.length === 1
        ? (availYears[0] + NBSP + '年')
        : '全部年份';
    const scopeParts = [yearVal ? (yearVal + NBSP + '年') : allYearsLabel];
    scopeParts.push('筛选后 ' + (items || []).length + NBSP + '笔');
    if (dirVal && dirNames[dirVal]) scopeParts.push(dirNames[dirVal]);
    if (summary && Number(summary.pending_reconcile_count || 0) > 0) {
      scopeParts.push('不含待补汇');
    }
    const scopeLabel = scopeParts.join(' · ');

    const pendingMeta = computeAccountPendingSummary({ ...(data || {}), items: items || [] });
    const { blockers, overlapUncertain, totalAccountPending, effectsUnavailable, hasRefreshStale, offFilterCount } = pendingMeta;

    host.classList.toggle('is-stale', hasRefreshStale);
    if ($('cash-stale-bar')) {
      $('cash-stale-bar').hidden = !hasRefreshStale;
    }

    const navBlockers = state.navBlockers || blockers;
    const staleCard4Sub = (navBlockers && navBlockers.nav_paused && Number(navBlockers.total_blocker_count || 0) > 0)
      ? navBlockerStatusText(navBlockers)
      : '待核实 · 净值写入状态待核实';
    const specs = [
      { label: '净出入金', hero: true, value: fmtCny(summary.net_cny, true), sub: scopeLabel },
      { label: '入金', value: fmtCny(summary.total_deposit_cny, true), sub: depCount + NBSP + '笔' },
      { label: '出金', value: fmtCny(summary.total_withdraw_cny, true), sub: wdCount + NBSP + '笔' },
      {
        label: '全部待核实',
        value: (effectsUnavailable || hasRefreshStale || overlapUncertain) ? '—' : (totalAccountPending + NBSP + '笔'),
        sub: hasRefreshStale ? staleCard4Sub : navBlockerStatusText(navBlockers),
        offFilterCount,
        offFilterUncertain: overlapUncertain || effectsUnavailable,
      },
    ];
    for (const item of specs) {
      const box = node('div', undefined, 'cash-stat');
      box.append(
        node('span', item.label, 'cash-stat-label'),
        node('strong', item.value, 'cash-stat-value' + (item.hero ? ' is-hero' : '')),
        node('span', item.sub, 'cash-stat-sub')
      );
      if (item.offFilterCount > 0) {
        const jumpText = item.offFilterUncertain
          ? '查看筛选外待办'
          : ('查看筛选外待办 ' + item.offFilterCount + NBSP + '笔');
        const jumpBtn = node('button', jumpText, 'link-btn cash-stat-jump');
        jumpBtn.type = 'button';
        jumpBtn.id = 'cash-hidden-tasks-btn';
        jumpBtn.append(icon('chevron-right'));
        jumpBtn.addEventListener('click', guarded(async () => {
          const applied = await applyCashFilterChange('', '');
          if (applied === 'applied') {
            const target = document.querySelector('#cash-table .row-act.is-primary, #cash-pending button:not([disabled]), #cash-receipt-feed .cf-fb-check');
            if (target) target.focus({ preventScroll: true });
          }
        }));
        box.append(jumpBtn);
      }
      host.append(box);
    }
  }

  const FX_SOURCE_LABELS = {
    cny_fixed: '人民币固定汇率',
    ecb_frankfurter_app: '欧洲央行历史汇率',
    ecb_frankfurter_dev: '欧洲央行历史汇率',
    manual_supplement: '手工补录汇率',
  };

  function formatFxSourceLabel(source) {
    if (!source) return '';
    return FX_SOURCE_LABELS[source] || '系统核验历史汇率';
  }

  function renderCashData(data) {
    if (!data) return;
    const focusSnap = captureCashAreaFocus();
    $('cash-broker-options').replaceChildren(...(data.known_brokers || []).map(v => {
      const o = node('option');
      o.value = v;
      return o;
    }));

    const pendingList = data.pending_effects || [];
    const pendingFxCount = Number((data.nav_blockers && data.nav_blockers.pending_fx_count) || 0);
    const keyCounts = new Map();
    for (const e of pendingList) {
      const k = effectDuplicateKey(e);
      keyCounts.set(k, (keyCounts.get(k) || 0) + 1);
    }
    pendingDuplicateKeys = new Set([...keyCounts.entries()].filter(([, c]) => c > 1).map(([k]) => k));
    const effectiveBlockers = state.navBlockers || data.nav_blockers || null;
    renderNavBlockers(effectiveBlockers);
    const singlePlanB = getSinglePlanBEffect(effectiveBlockers);
    const pendingToRender = singlePlanB
      ? pendingList.filter(e => String(e.effect_id) !== String(singlePlanB.effect_id))
      : pendingList;
    const pendingHost = $('cash-pending');
    pendingHost.replaceChildren();
    pendingHost.hidden = !pendingToRender.length && !pendingFxCount;

    pendingToRender.forEach((e, idx) => {
      const bar = node('div', undefined, 'cash-pending-bar');
      bar.dataset.recordId = e.record_id;
      bar.dataset.deleted = String(Boolean(e.deleted));
      bar.dataset.confirmable = String(Boolean(e.can_confirm_effect));
      bar.dataset.priority = (e.deleted && e.can_confirm_effect) ? '1' : '0';
      bar.dataset.origIdx = String(idx);
      const left = node('div', undefined, 'cash-pending-text');
      left.append(icon('alert', { size: 16 }), node('span', effectContextLabel(e, pendingDuplicateKeys)));
      const actBtn = node('button', e.can_confirm_effect ? '确认影响' : '等待处理', 'alert-bar-action');
      actBtn.type = 'button';
      actBtn.dataset.effectId = e.effect_id;
      actBtn.disabled = !e.can_confirm_effect;
      if (e.can_confirm_effect) {
        actBtn.append(icon('chevron-right'));
        bar.addEventListener('click', ev => {
          if (!isPcViewport() || ev.target.closest('button, a') || actBtn.disabled) return;
          openEffect(e, actBtn);
        });
      }
      actBtn.addEventListener('click', () => openEffect(e, actBtn));
      bar.append(left, actBtn);
      pendingHost.append(bar);
    });
    if (pendingFxCount > 0) {
      const fxNoteId = '__fx_' + state.account;
      const fxBusy = fxReconcileInFlight.has(state.account);
      const bar = node('div', undefined, 'cash-pending-bar');
      bar.dataset.recordId = fxNoteId;
      bar.dataset.confirmable = 'false';
      bar.dataset.priority = '0';
      bar.dataset.origIdx = String(pendingList.length);
      const left = node('div', undefined, 'cash-pending-text');
      left.append(icon('alert', { size: 16 }), node('span', '汇率待补 · 本账户共 ' + pendingFxCount + NBSP + '笔外币流水等待历史报价补齐'));
      const retryBtn = node('button', fxBusy ? '补汇中…' : '补齐本账户汇率', 'alert-bar-action');
      retryBtn.type = 'button';
      retryBtn.id = 'cash-reconcile-fx-btn';
      retryBtn.disabled = fxBusy;
      if (fxBusy) retryBtn.setAttribute('aria-busy', 'true');
      retryBtn.addEventListener('click', async () => {
        const reqAcct = state.account;
        const reqFxId = '__fx_' + reqAcct;
        if (retryBtn.disabled || fxReconcileInFlight.has(reqAcct) || cashNotes.has(noteKey(reqAcct, reqFxId))) return;
        const opToken = nextCashRecordOpToken(reqAcct, reqFxId);
        fxReconcileInFlight.add(reqAcct);
        retryBtn.disabled = true;
        retryBtn.setAttribute('aria-busy', 'true');
        retryBtn.textContent = '补汇中…';
        showNotice('business-notice', '');
        let fxResp = null;
        let fxErr = null;
        try {
          fxResp = await cashWrite('cash-flows/reconcile-fx', 'POST', {}, { allowSwitched: true, account: reqAcct });
        } catch (err) {
          fxErr = err;
        } finally {
          fxReconcileInFlight.delete(reqAcct);
          if (reqAcct === state.account) {
            const liveBtn = $('cash-reconcile-fx-btn');
            if (liveBtn) {
              liveBtn.removeAttribute('aria-busy');
              liveBtn.disabled = false;
              liveBtn.textContent = '补齐本账户汇率';
            }
          }
        }
        if (fxErr) {
          if (reqAcct !== state.account) return;
          showNotice('business-notice', fxErr.message || '补汇暂时不可用，请稍后重试。');
          return;
        }
        const res = fxResp.data || {};
        const scanned = Number(res.scanned || 0);
        const backfilled = Number(res.backfilled || 0);
        const stillPending = Number(res.still_pending || 0);
        const skipped = Math.max(0, scanned - backfilled - stillPending);
        const timedOut = Boolean(res.timed_out);
        let fxSummary = '';
        let fxToastKind = 'warn';
        if (backfilled > 0 && stillPending === 0 && skipped === 0 && !timedOut) {
          fxSummary = '已补齐本账户 ' + backfilled + NBSP + '笔汇率，待核对';
          fxToastKind = 'info';
        } else if (backfilled > 0 && stillPending === 0 && skipped > 0 && !timedOut) {
          fxSummary = '已补齐本账户 ' + backfilled + NBSP + '笔汇率，另有 ' + skipped + NBSP + '笔因状态变化或冲突跳过，请以刷新后列表为准';
        } else if (backfilled > 0 && timedOut) {
          fxSummary = '已补齐本账户 ' + backfilled + NBSP + '笔汇率，本次补汇超时，仍有 ' + stillPending + NBSP + '笔待补' + (skipped > 0 ? ('，另有 ' + skipped + NBSP + '笔跳过') : '');
        } else if (backfilled > 0 && stillPending > 0) {
          fxSummary = '已补齐本账户 ' + backfilled + NBSP + '笔汇率，仍有 ' + stillPending + NBSP + '笔待补' + (skipped > 0 ? ('，另有 ' + skipped + NBSP + '笔跳过') : '');
        } else if (timedOut) {
          fxSummary = '本账户补汇超时，本次补齐 0' + NBSP + '笔' + (stillPending > 0 ? ('，仍有 ' + stillPending + NBSP + '笔待补') : '') + (skipped > 0 ? ('，另有 ' + skipped + NBSP + '笔跳过') : '');
        } else if (scanned === 0 && stillPending === 0) {
          fxSummary = '本账户当前无待补汇率记录';
          fxToastKind = 'info';
        } else if (skipped > 0 && stillPending === 0) {
          fxSummary = '本账户本次补齐 0' + NBSP + '笔，' + skipped + NBSP + '笔因状态变化或冲突跳过，请以刷新后列表为准';
        } else {
          fxSummary = '本账户本次补齐 0' + NBSP + '笔' + (stillPending > 0 ? ('，仍有 ' + stillPending + NBSP + '笔待补') : '，仍保持待补') + (skipped > 0 ? ('，另有 ' + skipped + NBSP + '笔跳过') : '');
        }
        const refreshLabel = (backfilled > 0 && stillPending === 0 && skipped === 0 && !timedOut)
          ? '已补汇 · 刷新失败'
          : (backfilled > 0 ? '已补齐部分 · 刷新失败' : '补汇已返回 · 刷新失败');
        await settleCashWriteMutation({
          owner: reqAcct,
          recordId: reqFxId,
          opToken,
          includeHoldings: false,
          clearOnSuccess: true,
          toastMsg: fxSummary,
          toastKind: fxToastKind,
          refreshFailLabel: refreshLabel,
          provenSummary: fxSummary,
          noteSpec: {
            kind: 'refresh',
            type: 'refresh',
            label: '补汇已返回 · 刷新中',
            detail: fxSummary + '，正在刷新列表…',
            reading: true,
            meta: { head: reqAcct + ' · 本账户汇率补齐', amtText: '' },
          },
        });
      });
      bar.append(left, retryBtn);
      pendingHost.append(bar);
    }
    orderPendingBarsInPlace();
    syncOpenQualityPopoverFooter();

    const body = $('cash-table').tBodies[0];
    body.replaceChildren();
    for (const r of data.items) {
      const tr = node('tr');
      tr.dataset.recordId = r.record_id;
      cell(tr, r.flow_date);
      cell(tr, r.broker);
      cell(tr, r.flow_type === 'DEPOSIT' ? '入金' : r.flow_type === 'WITHDRAW' ? '出金' : '待核实');
      cell(tr, fmtDecimal(String(r.amount || '').replace(/^-/, ''), 2) + NBSP + r.currency, undefined, 'num');
      const rateTitle = r.fx_source
        ? ('来源 ' + formatFxSourceLabel(r.fx_source) + (r.fx_quote_date ? ' · 报价日 ' + r.fx_quote_date : '') + (r.fx_used_prior_quote_date ? ' · 使用此前最近有效报价日' : ''))
        : (r.is_pending_reconcile ? '历史汇率暂不可得，待自动补齐' : undefined);
      cell(tr, r.exchange_rate !== null ? fmtDecimal(r.exchange_rate, 4) : '待补', rateTitle, 'num');
      const cnySigned = r.cny_amount === null ? '—' : ((decimalSign(r.cny_amount) > 0 ? '+' : '') + fmtDecimal(r.cny_amount, 2));
      cell(tr, cnySigned, (r.metric_null_reasons && r.metric_null_reasons.cny_amount) ? '汇率待补，暂不折算人民币' : undefined, 'num');
      cell(tr, r.remark || '—');
      const outcomeCell = cell(tr, '');
      const badgeSpec = formatOutcomeBadge(r, data.effects_available);
      if (badgeSpec) {
        const badge = node('span', badgeSpec.text, badgeSpec.cls);
        if (badgeSpec.warnIcon) badge.prepend(icon('alert', { size: 14 }));
        outcomeCell.append(badge);
      } else {
        outcomeCell.textContent = '—';
      }
      const actions = cell(tr, '', undefined, 'num');
      const group = node('div', undefined, 'cash-row-actions');
      if (r.can_confirm_effect) {
        const confBtn = node('button', '确认影响', 'row-act is-primary');
        confBtn.type = 'button';
        confBtn.addEventListener('click', () => openEffect(r.latest_effect, confBtn));
        group.append(confBtn);
      }
      const dirLabel = r.flow_type === 'DEPOSIT' ? '入金' : r.flow_type === 'WITHDRAW' ? '出金' : '待核实';
      const amtLabel = fmtDecimal(String(r.amount || '').replace(/^-/, ''), 2) + ' ' + r.currency;
      const rowDesc = [r.flow_date, r.broker, dirLabel, amtLabel].filter(Boolean).join(' ');
      const blockedTip = r.modify_blocked_reason === 'ACCOUNT_ARCHIVED' ? '该账户已归档' : '现金影响正在处理中，请稍后重试';
      const editBtn = node('button', undefined, 'row-icon-btn');
      editBtn.type = 'button';
      editBtn.dataset.action = 'edit';
      editBtn.disabled = !r.can_modify;
      editBtn.dataset.tip = r.can_modify ? '编辑' : blockedTip;
      editBtn.dataset.tipPos = 'top-end';
      editBtn.setAttribute('aria-label', '编辑 ' + rowDesc);
      editBtn.append(icon('edit'));
      editBtn.addEventListener('click', () => openCash('', r, editBtn));
      const delBtn = node('button', undefined, 'row-icon-btn is-danger');
      delBtn.type = 'button';
      delBtn.dataset.action = 'delete';
      delBtn.disabled = !r.can_modify;
      delBtn.dataset.tip = r.can_modify ? '删除' : blockedTip;
      delBtn.dataset.tipPos = 'top-end';
      delBtn.setAttribute('aria-label', '删除 ' + rowDesc);
      delBtn.append(icon('trash'));
      delBtn.addEventListener('click', () => openDelete(r, delBtn));
      group.append(editBtn, delBtn);
      actions.append(group);
      body.append(tr);
    }
    if (!data.items.length) {
      const tr = node('tr');
      const td = cell(tr, '当前筛选下暂无现金流记录');
      td.colSpan = 9;
      body.append(tr);
    }
    renderCashReceipts({ skipSummary: true });
    renderCashSummary(data.summary, data.items, data);
    syncCashBlockerAction();
    restoreCapturedCashFocus(focusSnap);
  }

  async function loadCash() {
    const seq = ++state.cashSeq;
    const reqGen = state.generation;
    const navReadSeq = ++state.navBlockerReadSeq;
    const loadStartMutationSeq = cashMutationSeq;
    const year = $('cash-year').value, type = $('cash-type').value;
    const query = new URLSearchParams();
    if (year) query.set('year', year);
    if (type) query.set('flow_type', type);
    const run = (async () => {
      const data = await api(path('cash-flows', query.size ? '?' + query.toString() : ''), reqGen);
      if (!data || reqGen !== state.generation || seq !== state.cashSeq) return 'superseded';
      if (state.pendingInitialYear) {
        const requestedYear = state.pendingInitialYear;
        state.pendingInitialYear = '';
        const validYears = (data.available_years || []).map(Number);
        if (!validYears.includes(Number(requestedYear))) {
          const allOpt = node('option', '全部年份');
          allOpt.value = '';
          $('cash-year').replaceChildren(allOpt);
          $('cash-year').value = '';
          syncCustomSelect($('cash-year'));
          return loadCash();
        }
      }
      setTableSkeleton('cash-table-skeleton', 'cash-table-card', false);
      state.cashData = data;
      state.cashAppliedFilter = { year, type };
      cashDataAppliedSeq += 1;
      for (const n of accountNotes(state.account)) {
        if (n.listRefreshFailed && Number(n.opToken || 0) <= loadStartMutationSeq) {
          n.listRefreshFailed = false;
          if (n.baseDetail) {
            n.detail = n.baseDetail;
            n.baseDetail = '';
          }
        }
      }
      const allYears = [...new Set([...(year ? [Number(year)] : []), ...(data.available_years || [])])].sort((a, b) => b - a);
      const allOption = node('option', '全部年份');
      allOption.value = '';
      $('cash-year').replaceChildren(allOption, ...allYears.map(y => {
        const o = node('option', String(y));
        o.value = String(y);
        return o;
      }));
      $('cash-year').value = year;
      $('cash-type').value = type;
      syncCustomSelect($('cash-year'));
      syncCustomSelect($('cash-type'));
      if (state.urlHydrated) syncUrlState();
      if (data.nav_blockers) publishNavBlockers(data.nav_blockers, navReadSeq, reqGen, { syncSummary: false });
      renderCashData(data);
      return 'applied';
    })();
    activeCashLoadPromise = run;
    return run;
  }

  async function applyCashFilterChange(nextYear, nextType) {
    const reqGen = state.generation;
    $('cash-year').value = nextYear;
    $('cash-type').value = nextType;
    syncCustomSelect($('cash-year'));
    syncCustomSelect($('cash-type'));
    const loadPromise = loadCash();
    const mySeq = state.cashSeq;
    try {
      const res = await loadPromise;
      if (res === 'applied' && reqGen === state.generation && mySeq === state.cashSeq) {
        syncUrlState();
      }
      return res;
    } catch (err) {
      if (reqGen === state.generation && mySeq === state.cashSeq) {
        const applied = state.cashAppliedFilter || { year: '', type: '' };
        $('cash-year').value = applied.year || '';
        $('cash-type').value = applied.type || '';
        syncCustomSelect($('cash-year'));
        syncCustomSelect($('cash-type'));
        syncUrlState();
        throw err;
      }
      return 'superseded';
    }
  }

  $('cash-year').addEventListener('change', guarded(async () => {
    state.pendingInitialYear = '';
    await applyCashFilterChange($('cash-year').value, $('cash-type').value);
  }));
  $('cash-type').addEventListener('change', guarded(async () => {
    await applyCashFilterChange($('cash-year').value, $('cash-type').value);
  }));
  if ($('cash-stale-refresh-btn')) {
    $('cash-stale-refresh-btn').addEventListener('click', async () => {
      const btn = $('cash-stale-refresh-btn');
      if (btn.disabled) return;
      const mySeq = ++staleRefreshSeq;
      const reqAcct = state.account;
      const reqGen = state.generation;
      const capturedTargets = new Map();
      let needHoldings = false;
      for (const n of accountNotes(reqAcct)) {
        if ((n.type === 'refresh' && !n.reading) || n.listRefreshFailed) {
          capturedTargets.set(n.key, {
            note: n,
            opToken: n.opToken,
            kind: n.kind,
            type: n.type,
          });
          if (n.kind === 'delete_reconcile_refresh' || n.type === 'refresh') {
            needHoldings = true;
          }
        }
      }
      btn.disabled = true;
      btn.textContent = '刷新中…';
      try {
        const ok = await refreshAfterCashMutation(needHoldings);
        if (mySeq !== staleRefreshSeq || reqAcct !== state.account || reqGen !== state.generation) return;
        let handedOffMatched = null;
        let keptDeleteNote = null;
        let keptDeleteStateKind = '';
        let needsFullCashRedraw = false;
        if (ok) {
          for (const [k, snap] of capturedTargets.entries()) {
            const live = cashNotes.get(k);
            if (!live || live !== snap.note || live.opToken !== snap.opToken) continue;
            if (snap.kind === 'delete_reconcile_refresh' && live.kind === 'delete_reconcile_refresh') {
              const res = evaluateDeletedPendingEffect(live, reqAcct, state.cashData || {});
              needsFullCashRedraw = true;
              if (res.handedOff && !handedOffMatched) {
                handedOffMatched = res.matched;
              } else if (!res.handedOff && !keptDeleteNote) {
                keptDeleteNote = live;
                keptDeleteStateKind = res.stateKind || '';
              }
            } else if (snap.type === 'refresh' && live.type === 'refresh') {
              clearCashNote(reqAcct, live.recordId);
              needsFullCashRedraw = true;
            }
          }
          if (needsFullCashRedraw) {
            if (state.cashData) renderCashData(state.cashData);
            else renderCashReceipts();
          }
          const stillStale = accountNotes(reqAcct).some(n => (n.type === 'refresh' && !n.reading) || n.listRefreshFailed);
          const ae = document.activeElement;
          const userMovedElsewhere = Boolean(ae && ae !== document.body && ae !== document.documentElement && ae !== btn && !ae.closest('#cash-stale-bar'));
          if (handedOffMatched) {
            if (!stillStale) showToast('列表已刷新，请完成删除核对', 'warn', 2600, reqAcct);
            if (!document.querySelector('dialog[open]') && !userMovedElsewhere) {
              focusPendingEffectButton(handedOffMatched.effect_id);
            }
          } else if (keptDeleteNote) {
            if (!stillStale) {
              const delToast = keptDeleteStateKind === 'compensation_pending'
                ? '列表已刷新，余额需人工复核'
                : '列表已刷新，请查看删除回执';
              showToast(delToast, 'warn', 2600, reqAcct);
            }
            const checkBtn = document.getElementById('cf-check-' + keptDeleteNote.recordId);
            if (isCashFocusTargetUsable(checkBtn) && !document.querySelector('dialog[open]') && !userMovedElsewhere) {
              checkBtn.focus({ preventScroll: true });
            }
          } else if (!stillStale) {
            showToast('列表已刷新', 'info', 2600, reqAcct);
          }
        } else {
          let anyMutated = false;
          for (const [k, snap] of capturedTargets.entries()) {
            const live = cashNotes.get(k);
            if (!live || live !== snap.note || live.opToken !== snap.opToken) continue;
            if (live.listRefreshFailed) {
              live.detail = (live.baseDetail || '') + ' 再次刷新列表仍失败，页面汇总与明细仍为旧数据，请稍后重试，勿重复提交。';
              anyMutated = true;
            } else if (live.type === 'refresh') {
              live.detail = composeRefreshFailDetail(live, true);
              anyMutated = true;
            }
          }
          if (anyMutated) renderCashReceipts();
        }
      } finally {
        if (mySeq === staleRefreshSeq && reqAcct === state.account && reqGen === state.generation) {
          btn.disabled = false;
          btn.textContent = '刷新';
        }
      }
    });
  }

  /* Account Switch & Bootstrap (Equal-Height Skeletons + P1-7 URL Hydration) */
  async function switchAccount(initialRestore = null) {
    const generation = ++state.generation;
    cashDrawerSeq += 1;
    deleteDialogSeq += 1;
    deletePreviewSeq += 1;
    effectDialogSeq += 1;
    effectPreviewSeq += 1;
    staleRefreshSeq += 1;
    if ($('cash-stale-refresh-btn')) {
      $('cash-stale-refresh-btn').disabled = false;
      $('cash-stale-refresh-btn').textContent = '刷新';
    }
    if (effectRefTimer) { clearTimeout(effectRefTimer); effectRefTimer = null; }
    for (const [k, note] of [...cashNotes.entries()]) {
      if (note.transientRefresh) {
        cashNotes.delete(k);
        continue;
      }
      if (note.inFlightWrite) continue;
      note.reading = false;
      note.readingToken = 0;
      if (note.pendingHandoff) {
        note.pendingHandoff = false;
        note.kind = 'delete_scan';
        note.type = 'processing';
        note.label = '已删除 · 待核对';
        note.detail = '流水已删除，冲销仍待核对。请重新检查以核对冲销待办，无需再次删除。';
      }
    }
    state.historySeq += 1;
    state.holdingsSeq += 1;
    state.manualHoldingsSeq += 1;
    state.cashSeq += 1;
    state.overviewSeq += 1;
    state.navBlockerReadSeq += 1;
    state.navBlockersSeq = 0;
    state.navBlockers = null;
    state.cashAppliedFilter = { year: '', type: '' };
    cashDeleting = null;
    cashEffect = null;
    cashPreview = null;
    cashLastPreviewSummary = '';
    holdingDeleting = null;
    deletePreviewMeta = null;
    deletePreviewAuth = null;
    if ($('cash-drawer-external-reject')) {
      $('cash-drawer-external-reject').replaceChildren();
      $('cash-drawer-external-reject').hidden = true;
    }
    state.account = $('investment-account').value;
    syncCustomSelect($('investment-account'));

    const validMetrics = new Set(['nav', 'period_return_pct']);
    const validRanges = new Set(['1m', '3m', 'ytd', '1y', 'all', 'custom']);
    const validHoldingsViews = new Set(['broker', 'category', 'merged']);
    const validDirs = new Set(['DEPOSIT', 'WITHDRAW', 'PENDING']);

    const initMetric = initialRestore && validMetrics.has(initialRestore.metric) ? initialRestore.metric : 'nav';
    let initRange = initialRestore && validRanges.has(initialRestore.range) ? initialRestore.range : 'ytd';
    let initStart = '';
    let initEnd = '';
    if (initRange === 'custom') {
      if (isValidIsoDate(initialRestore.start) && isValidIsoDate(initialRestore.end) && initialRestore.start <= initialRestore.end) {
        initStart = initialRestore.start;
        initEnd = initialRestore.end;
      } else {
        initRange = 'ytd';
      }
    }
    const initHoldingsView = initialRestore && validHoldingsViews.has(initialRestore.view) ? initialRestore.view : 'broker';
    const initSearch = initialRestore ? (initialRestore.q || '') : '';
    const initZero = Boolean(initialRestore && initialRestore.zero);
    const initDir = initialRestore && validDirs.has(initialRestore.dir) ? initialRestore.dir : '';
    const initYear = initialRestore && /^\d{4}$/.test(initialRestore.year || '') ? initialRestore.year : '';
    const initAsOf = initialRestore && isValidIsoDate(initialRestore.asOf) ? initialRestore.asOf : '';

    state.asOf = '';
    state.range = initRange;
    state.historyLoaded = false;
    state.customStart = initStart;
    state.customEnd = initEnd;
    state.pendingInitialYear = initYear;
    $('chart-start-date').value = initStart;
    $('chart-end-date').value = initEnd;
    closeCustomPanel();
    state.metric = initMetric;
    state.holdingsView = initHoldingsView;
    state.overview = null;
    state.holdings = null;
    state.latestHoldings = null;
    state.manualHoldings = null;
    state.cashData = null;
    state.history = [];
    state.navCoverage = null;
    state.navCoverageSummary = null;
    state.historyGapExpanded = false;
    renderNavCoverageAlert(null);
    state.historyAnchor = null;
    state.series = [];
    state.chartHoverIdx = null;
    state.quality = null;
    pendingDuplicateKeys = new Set();

    syncHoldingsViewSwitch();
    collapsedHoldingGroups.clear();
    $('holdings-search').value = initSearch;
    syncHoldingsSearchClear();
    $('holding-include-zero').checked = initZero;
    $('cash-type').value = initDir;
    syncCustomSelect($('cash-type'));
    const allOpt = node('option', '全部年份');
    allOpt.value = '';
    if (initYear) {
      const yOpt = node('option', initYear);
      yOpt.value = initYear;
      $('cash-year').replaceChildren(allOpt, yOpt);
      $('cash-year').value = initYear;
    } else {
      $('cash-year').replaceChildren(allOpt);
      $('cash-year').value = '';
    }
    syncCustomSelect($('cash-year'));

    closeAllCustomSelects();
    $('account-menu').hidden = true;
    $('account-menu-btn').setAttribute('aria-expanded', 'false');
    closeQualityPopover(false);
    for (const id of ['history-dialog', 'asset-detail-dialog', 'holding-drawer', 'cash-drawer', 'delete-confirm-dialog', 'effect-confirm-dialog']) {
      if ($(id) && $(id).open) {
        $(id).dataset.suppressFocusReturn = 'true';
        $(id).close();
      }
    }

    // Immediately clear old account business DOM (zero stale data / zero cross-account mis-actions)
    clearToasts();
    if ($('cash-live')) $('cash-live').textContent = '';
    $('holdings-table').tBodies[0].replaceChildren();
    $('cash-table').tBodies[0].replaceChildren();
    showNotice('refresh-notice', '');
    showNotice('business-notice', '');
    if ($('cash-receipt-feed')) {
      $('cash-receipt-feed').replaceChildren();
      $('cash-receipt-feed').hidden = true;
    }
    if ($('cash-stale-bar')) $('cash-stale-bar').hidden = true;
    if ($('cash-summary')) $('cash-summary').classList.remove('is-stale');
    renderOverviewUpdate(null);
    renderNavBlockers(null);
    $('quality-banner').hidden = true;
    $('quality-btn').hidden = true;
    $('historical-notice').hidden = true;
    $('holdings-update').hidden = true;
    $('cash-pending').hidden = true;
    $('cash-pending').replaceChildren();
    $('holdings-context').textContent = '';
    $('holdings-context').hidden = true;
    $('chart-anchor').textContent = '—';
    $('chart-readout').textContent = '—';
    $('snapshot-select').replaceChildren();
    syncCustomSelect($('snapshot-select'));
    $('snapshot-time').textContent = '净值日期 —';
    if (!state.account) {
      clearAllSkeletons();
      showNotice('business-notice', '暂无可查看的投资账户。');
      return;
    }

    renderOverviewSkeletons();
    renderCashSummarySkeleton();
    setTableSkeleton('holdings-table-skeleton', 'holdings-table-card', true);
    setTableSkeleton('cash-table-skeleton', 'cash-table-card', true);

    segments('chart-metrics', [['nav', '净值'], ['period_return_pct', '收益率']], 'metric');
    segments('chart-ranges', chartRanges, 'range');

    const initialHistorySeq = state.historySeq;
    const ovSeq = ++state.overviewSeq;
    const navReadSeq = ++state.navBlockerReadSeq;
    try {
      let data = null;
      try {
        data = await api(path('overview'), generation);
      } catch (ovErr) {
        if (generation !== state.generation) return;
        if (ovSeq === state.overviewSeq) throw ovErr;
      }
      if (generation !== state.generation) return;
      if (data && ovSeq === state.overviewSeq) {
        state.overview = data;
        state.quality = data.quality_summary;
        renderKpis(data);
        renderOverviewUpdate(data.post_snapshot_holdings_update);
        renderHeaderContext();
        renderQualityChrome();
        publishNavBlockers(data.nav_blockers, navReadSeq, generation);
        publishNavCoverageSummary(data.nav_coverage_summary, generation, (data.account || {}).account_id);
        renderRefresh(data.sync_status);
        renderCategoryAllocation((data.allocation_breakdown || {}).by_category || []);
        renderTopHoldingsAllocation((data.allocation_breakdown || {}).top_holdings || []);
      } else if (!data && ovSeq === state.overviewSeq) {
        return;
      }

      const snapshots = await api(path('snapshots'), generation);
      if (!snapshots || generation !== state.generation) return;
      const snapDates = (snapshots.snapshots || []).map(r => r.as_of);
      const latestOpt = node('option', '最新');
      latestOpt.value = '';
      $('snapshot-select').replaceChildren(
        latestOpt,
        ...snapDates.map(day => {
          const opt = node('option', day);
          opt.value = day;
          return opt;
        })
      );
      if (initAsOf && snapDates.includes(initAsOf)) {
        state.asOf = initAsOf;
        $('snapshot-select').value = initAsOf;
        $('holding-include-zero').checked = false;
      } else {
        state.asOf = '';
        $('snapshot-select').value = '';
      }
      syncCustomSelect($('snapshot-select'));

      // Initialization must also preserve drafts edited before history starts loading.
      const historyTarget = initRange === 'custom'
        ? { range: 'custom', customStart: initStart, customEnd: initEnd, preserveDraft: true }
        : { range: initRange, preserveDraft: true };
      const historyLoad = state.historySeq === initialHistorySeq
        ? loadHistory(historyTarget, true, { silentRecovery: Boolean(initialRestore && initRange === 'custom') })
        : Promise.resolve();
      await Promise.all([historyLoad, loadHoldings(), loadManualHoldings(), loadCash()]);
      if (generation !== state.generation) return;
      state.urlHydrated = true;
      syncUrlState();
    } catch (err) {
      if (generation === state.generation) {
        clearAllSkeletons();
        if (initialRestore) state.urlHydrated = true;
      }
      throw err;
    }
  }

  initCustomSelect($('investment-account'), { variant: 'ghost', align: 'right' });
  initCustomSelect($('snapshot-select'), { variant: 'filter', align: 'left' });
  initCustomSelect($('cash-year'), { variant: 'filter', align: 'left' });
  initCustomSelect($('cash-type'), { variant: 'filter', align: 'left' });

  $('investment-account').addEventListener('change', guarded(() => switchAccount(null)));
  const initialUrlState = readInitialUrlState();
  setView(viewFromHash(), false);

  function applyAccountsPayload(data) {
    state.accounts = data.accounts || [];
    state.accountsLoaded = true;
    setSettingsFutuNotice(false);
    if (state.view === 'settings') renderSettingsView();
    if (accountsBootstrapped) return null;
    accountsBootstrapped = true;
    // Account dropdown shows ONLY account name both collapsed and expanded
    const acctId = r => r.account_id || r.account || '';
    const defaultAcct = state.accounts.some(r => acctId(r) === data.default_account)
      ? data.default_account
      : (state.accounts[0] ? acctId(state.accounts[0]) : '');
    state.defaultAccount = defaultAcct;
    $('investment-account').replaceChildren(...state.accounts.map(r => {
      const id = acctId(r);
      const opt = node('option', r.display_name || id);
      opt.value = id;
      return opt;
    }));
    const desiredAcct = initialUrlState.account && state.accounts.some(r => acctId(r) === initialUrlState.account)
      ? initialUrlState.account
      : defaultAcct;
    $('investment-account').value = desiredAcct;
    syncCustomSelect($('investment-account'));
    return switchAccount(initialUrlState);
  }

  guarded(async () => {
    let data;
    try {
      data = await api('/api/accounts');
    } catch (err) {
      setSettingsFutuNotice(true);
      if (state.view === 'settings') renderSettingsView();
      throw err;
    }
    if (!data) return;
    const bootPromise = applyAccountsPayload(data);
    if (bootPromise) await bootPromise;
  })();
});
