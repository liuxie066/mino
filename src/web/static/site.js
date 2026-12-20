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
      themeBtn.textContent = getActiveTheme() === 'dark' ? '浅色模式' : '深色模式';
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
