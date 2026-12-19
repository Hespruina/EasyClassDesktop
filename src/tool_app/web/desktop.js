/* EasyClass Desktop 前端通用适配层（由本地壳注入到各工具页面）。
 *
 * 职责：
 *  - 首次启动选择本地/云端模式（全局初选 + 各应用独立记忆）；
 *  - 本地模式自动把 /easycore/api/* 请求与 WebSocket 重写到 /local-api/*；
 *  - 云端模式不可用时提示并可一键切换到本地；
 *  - 桌面控制条（模式切换 / 管理控制台）；
 *  - 账号中心、本地名单、管理控制台原生能力封装；
 *  - 控制台“打开”动作的启动上下文轮询（云模式载入指定数据）。
 * EasyTextCounter 不使用数据模式，推理来源由页面/设置自行管理。
 */
(function () {
  'use strict';
  if (!(window.__EASYCLASS_DESKTOP__ || window.__EASYCLASS_APP__) || window.ECDesktop) return;

  var toolId = window.__EASYCLASS_TOOL_ID__ || '';
  var toolName = window.__EASYCLASS_TOOL_NAME__ || '';
  var consoleTab = window.__EASYCLASS_CONSOLE_TAB__ || '';
  var usesDataMode = toolId !== 'EasyTextCounter';
  var nativeFetch = window.fetch ? window.fetch.bind(window) : null;
  var NativeWS = window.WebSocket;

  var prefs = { mode: null, global_initial_mode: null, settings: {} };
  var currentMode = 'cloud';
  var readyResolve;
  var readyPromise = new Promise(function (resolve) { readyResolve = resolve; });
  var modeListeners = [];
  var localListListeners = [];
  var offlineShown = false;

  function qs(sel, root) { return (root || document).querySelector(sel); }

  function injectStyle() {
    if (document.getElementById('ec-desktop-style')) return;
    var style = document.createElement('style');
    style.id = 'ec-desktop-style';
    style.textContent = [
      '#ec-desktop-dock{position:fixed;left:14px;bottom:14px;z-index:2147483000;display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:999px;background:rgba(15,23,42,.92);border:1px solid rgba(148,163,184,.35);box-shadow:0 6px 20px rgba(0,0,0,.35);font:12px/1.2 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:#e2e8f0;backdrop-filter:blur(6px)}',
      '#ec-desktop-dock .ec-dock-mode{font-weight:600;padding:2px 8px;border-radius:999px;background:rgba(37,99,235,.25);border:1px solid rgba(96,165,250,.5);color:#bfdbfe}',
      '#ec-desktop-dock.ec-mode-local .ec-dock-mode{background:rgba(22,163,74,.22);border-color:rgba(74,222,128,.5);color:#bbf7d0}',
      '#ec-desktop-dock button{cursor:pointer;border:1px solid rgba(148,163,184,.35);background:rgba(30,41,59,.9);color:#e2e8f0;border-radius:999px;padding:3px 10px;font:12px/1.2 inherit}',
      '#ec-desktop-dock button:hover{border-color:rgba(148,163,184,.7)}',
      '.ec-desktop-overlay{position:fixed;inset:0;z-index:2147483600;display:flex;align-items:center;justify-content:center;background:rgba(2,6,23,.72);backdrop-filter:blur(4px);font:14px/1.6 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;color:#e2e8f0}',
      '.ec-desktop-dialog{width:min(460px,92vw);background:#0f172a;border:1px solid #334155;border-radius:16px;padding:24px;box-shadow:0 18px 50px rgba(0,0,0,.5)}',
      '.ec-desktop-dialog h2{margin:0 0 6px;font-size:18px;color:#f1f5f9}',
      '.ec-desktop-dialog p{margin:0 0 16px;color:#94a3b8;font-size:13px}',
      '.ec-desktop-choice{display:flex;flex-direction:column;gap:10px}',
      '.ec-desktop-choice button{text-align:left;cursor:pointer;border:1px solid #334155;background:#1e293b;color:#e2e8f0;border-radius:12px;padding:12px 14px;font:inherit}',
      '.ec-desktop-choice button:hover{border-color:#60a5fa;background:#172554}',
      '.ec-desktop-choice b{display:block;font-size:14px;margin-bottom:2px;color:#f8fafc}',
      '.ec-desktop-choice span{font-size:12px;color:#94a3b8}',
      '.ec-desktop-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:16px}',
      '.ec-desktop-actions button{cursor:pointer;border-radius:8px;padding:7px 14px;font:inherit;border:1px solid #334155;background:#1e293b;color:#e2e8f0}',
      '.ec-desktop-actions button.ec-primary{background:#2563eb;border-color:#2563eb;color:#fff}'
    ].join('\n');
    (document.head || document.documentElement).appendChild(style);
  }

  function showChooser() {
    return new Promise(function (resolve) {
      function render() {
        injectStyle();
        var overlay = document.createElement('div');
        overlay.className = 'ec-desktop-overlay';
        overlay.id = 'ec-mode-chooser';
        overlay.innerHTML = [
          '<div class="ec-desktop-dialog">',
          '  <h2>选择使用方式</h2>',
          '  <p>首次使用请选择本地模式或云端模式，之后可在各应用左下角随时切换并分别记住选择。</p>',
          '  <div class="ec-desktop-choice">',
          '    <button data-mode="local"><b>本地模式</b><span>数据保存在本机，离线可用，与云端数据相互独立</span></button>',
          '    <button data-mode="cloud"><b>云端模式</b><span>使用云端账号与云端数据，多端实时同步</span></button>',
          '  </div>',
          '</div>'
        ].join('');
        overlay.addEventListener('click', function (e) {
          var btn = e.target.closest('button[data-mode]');
          if (!btn) return;
          overlay.remove();
          resolve(btn.getAttribute('data-mode'));
        });
        (document.body || document.documentElement).appendChild(overlay);
      }
      if (document.body) {
        render();
      } else {
        document.addEventListener('DOMContentLoaded', render, { once: true });
      }
    });
  }

  function showOfflineFallback(detail) {
    if (offlineShown || !usesDataMode) return;
    offlineShown = true;
    injectStyle();
    var overlay = document.createElement('div');
    overlay.className = 'ec-desktop-overlay';
    overlay.id = 'ec-offline-fallback';
    overlay.innerHTML = [
      '<div class="ec-desktop-dialog">',
      '  <h2>云端暂时不可用</h2>',
      '  <p>' + escapeHtml(detail || '当前无法连接云端，可切换到本地模式继续使用本机数据（不会自动改动你的模式偏好，点击切换后才会记住本地）。') + '</p>',
      '  <div class="ec-desktop-actions">',
      '    <button id="ec-offline-retry">重试</button>',
      '    <button id="ec-offline-local" class="ec-primary">切换到本地</button>',
      '  </div>',
      '</div>'
    ].join('');
    overlay.addEventListener('click', function (e) {
      if (e.target && e.target.id === 'ec-offline-retry') {
        offlineShown = false;
        overlay.remove();
        location.reload();
      } else if (e.target && e.target.id === 'ec-offline-local') {
        setMode('local').then(function () { location.reload(); });
      }
    });
    (document.body || document.documentElement).appendChild(overlay);
  }

  function escapeHtml(text) {
    return String(text == null ? '' : text).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function safeJson(resp) { return resp.json().catch(function () { return {}; }); }

  function prefsFetch(method, body) {
    var init = { method: method, credentials: 'same-origin', headers: { 'Accept': 'application/json' } };
    if (body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    return nativeFetch('/api/desktop/prefs', init).then(safeJson);
  }

  function loadPrefs() {
    return prefsFetch('GET').then(function (data) {
      if (data && typeof data === 'object') prefs = Object.assign({ mode: null, global_initial_mode: null, settings: {} }, data);
      return prefs;
    }).catch(function () { return prefs; });
  }

  function savePrefs(patch) {
    return prefsFetch('POST', patch || {}).then(function (data) {
      if (data && typeof data === 'object') prefs = Object.assign({ mode: null, global_initial_mode: null, settings: {} }, data);
      return prefs;
    });
  }

  function setMode(next) {
    if (next !== 'local' && next !== 'cloud') return Promise.resolve(currentMode);
    currentMode = next;
    document.documentElement.setAttribute('data-ec-desktop-mode', next);
    updateDock();
    modeListeners.forEach(function (fn) { try { fn(next); } catch (e) {} });
    return savePrefs({ mode: next }).then(function () { return next; });
  }

  function apiBase() {
    return currentMode === 'local' ? '/local-api/' : '/easycore/api/';
  }

  function openAccount() {
    if (window.easyclass && typeof window.easyclass.call === 'function') {
      return window.easyclass.call('openAccount', {}).catch(function () { return null; });
    }
    location.href = '/easycore/login';
    return Promise.resolve(null);
  }

  function openLocalLists() {
    if (window.easyclass && typeof window.easyclass.call === 'function') {
      return window.easyclass.call('openLocalLists', {}).catch(function () { return null; });
    }
    return Promise.resolve(null);
  }

  function openConsole(tab) {
    tab = tab || consoleTab || '';
    if (window.easyclass && typeof window.easyclass.call === 'function') {
      return window.easyclass.call('openConsole', { tab: tab }).catch(function () { return null; });
    }
    if (nativeFetch) {
      return nativeFetch('/api/desktop/open-console', {
        method: 'POST', credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ tab: tab })
      }).catch(function () { return null; });
    }
    return Promise.resolve(null);
  }

  function handleLogin(href) {
    if (window.easyclass && typeof window.easyclass.call === 'function') {
      openAccount();
      return true;
    }
    if (href) location.href = href;
    return false;
  }

  function getLocalLists() {
    return nativeFetch('/api/local-lists', { credentials: 'same-origin' })
      .then(safeJson)
      .then(function (data) { return (data && data.lists) || []; });
  }

  function getActiveLocalList() {
    return nativeFetch('/api/local-lists/active', { credentials: 'same-origin' })
      .then(safeJson)
      .then(function (data) { return (data && data.list) || null; });
  }

  function useLocalList(listId) {
    return nativeFetch('/api/local-lists/' + encodeURIComponent(listId) + '/use', {
      method: 'POST', credentials: 'same-origin'
    }).then(safeJson);
  }

  window.__EASYCLASS_LOAD_LOCAL_LIST__ = function (list) {
    if (!list) return;
    try { window.dispatchEvent(new CustomEvent('ec-local-list-selected', { detail: list })); } catch (e) {}
    localListListeners.forEach(function (fn) { try { fn(list); } catch (e) {} });
  };

  window.__EASYCLASS_ACCOUNT_MODAL_CLOSED__ = function () {
    try { window.dispatchEvent(new CustomEvent('ec-account-changed')); } catch (e) {}
  };

  function onLocalListSelected(fn) {
    if (typeof fn === 'function') localListListeners.push(fn);
  }

  function onModeChange(fn) {
    if (typeof fn === 'function') modeListeners.push(fn);
  }

  function updateDock() {
    var dock = document.getElementById('ec-desktop-dock');
    if (!dock) return;
    dock.classList.toggle('ec-mode-local', currentMode === 'local');
    var label = dock.querySelector('.ec-dock-mode');
    if (label) label.textContent = currentMode === 'local' ? '本地模式' : '云端模式';
    var toggle = dock.querySelector('.ec-dock-toggle');
    if (toggle) toggle.textContent = currentMode === 'local' ? '切换到云端' : '切换到本地';
  }

  function injectDock() {
    if (!usesDataMode || document.getElementById('ec-desktop-dock')) return;
    injectStyle();
    var dock = document.createElement('div');
    dock.id = 'ec-desktop-dock';
    dock.innerHTML = [
      '<span class="ec-dock-mode"></span>',
      '<button type="button" class="ec-dock-toggle"></button>',
      '<button type="button" class="ec-dock-console">管理控制台</button>'
    ].join('');
    dock.querySelector('.ec-dock-toggle').addEventListener('click', function () {
      var next = currentMode === 'local' ? 'cloud' : 'local';
      setMode(next).then(function () { location.reload(); });
    });
    dock.querySelector('.ec-dock-console').addEventListener('click', function () { openConsole(consoleTab); });
    (document.body || document.documentElement).appendChild(dock);
    updateDock();
  }

  function hideCloudHomeLinks() {
    try {
      document.querySelectorAll('a[href="/"], .home-link, .home-button-container').forEach(function (el) {
        el.style.display = 'none';
      });
    } catch (e) {}
  }

  // ---------- 网络请求 / WebSocket 重写（本地模式） ----------
  function isAccountApiPath(pathname) {
    return pathname.indexOf('/easycore/api/user') === 0 ||
      pathname === '/easycore/api/logout' ||
      pathname === '/easycore/api/auth/logout';
  }

  function rewriteToLocal(pathname) {
    if (pathname.indexOf('/easycore/api/') !== 0 || isAccountApiPath(pathname)) return null;
    return '/local-api/' + pathname.slice('/easycore/api/'.length);
  }

  if (nativeFetch) {
    window.fetch = function (input, init) {
      return readyPromise.then(function () {
        var url = input;
        try {
          if (typeof input === 'string' || input instanceof URL) {
            var abs = new URL(String(input), location.href);
            var rewritten = (currentMode === 'local' && abs.origin === location.origin) ? rewriteToLocal(abs.pathname) : null;
            if (rewritten) {
              abs.pathname = rewritten;
              url = abs.href;
            } else if (typeof input === 'string') {
              url = input;
            } else {
              url = abs.href;
            }
          } else if (input && typeof input === 'object' && input.url) {
            var reqUrl = new URL(input.url, location.href);
            var reqRewritten = (currentMode === 'local' && reqUrl.origin === location.origin) ? rewriteToLocal(reqUrl.pathname) : null;
            if (reqRewritten) {
              reqUrl.pathname = reqRewritten;
              return nativeFetch(new Request(reqUrl.href, input), init);
            }
          }
        } catch (e) { /* 保持原 URL */ }
        var finalInput = (typeof url === 'string') ? url : input;
        return nativeFetch(finalInput, init).catch(function (err) {
          if (usesDataMode && currentMode === 'cloud' && isCloudApiUrl(finalInput)) {
            showOfflineFallback('无法连接云端服务，请检查网络后重试，或切换到本地模式。');
          }
          throw err;
        }).then(function (resp) {
          if (usesDataMode && currentMode === 'cloud' && isCloudApiUrl(finalInput) &&
              (resp.status === 502 || resp.status === 503 || resp.status === 504)) {
            showOfflineFallback('云端服务暂时不可用（HTTP ' + resp.status + '），可切换到本地模式继续使用。');
          }
          return resp;
        });
      });
    };
  }

  function isCloudApiUrl(input) {
    try {
      var raw = typeof input === 'string' ? input : (input && input.url) || '';
      if (!raw) return false;
      var abs = new URL(raw, location.href);
      return abs.origin === location.origin && abs.pathname.indexOf('/easycore/api/') === 0;
    } catch (e) { return false; }
  }

  if (NativeWS) {
    var DesktopWebSocket = function (url, protocols) {
      var target = String(url);
      try {
        var abs = new URL(target, location.href);
        var wsRewritten = currentMode === 'local' ? rewriteToLocal(abs.pathname) : null;
        if (wsRewritten) {
          abs.pathname = wsRewritten;
          target = abs.href;
        }
      } catch (e) { /* 保持原地址 */ }
      return protocols === undefined ? new NativeWS(target) : new NativeWS(target, protocols);
    };
    DesktopWebSocket.prototype = NativeWS.prototype;
    ['CONNECTING', 'OPEN', 'CLOSING', 'CLOSED'].forEach(function (k) {
      try { DesktopWebSocket[k] = NativeWS[k]; } catch (e) {}
    });
    window.WebSocket = DesktopWebSocket;
  }

  // ---------- 控制台启动上下文（云端模式打开指定数据） ----------
  function pollLaunchContext() {
    if (!usesDataMode) return;
    nativeFetch('/api/desktop/launch-context', { credentials: 'same-origin' })
      .then(safeJson)
      .then(function (data) {
        var ctx = data && data.context;
        if (!ctx || !ctx.query) return;
        return savePrefs({ mode: 'cloud' }).then(function () {
          var url = new URL(location.href);
          url.search = '?' + String(ctx.query).replace(/^\?/, '');
          location.href = url.href;
        });
      })
      .catch(function () {});
  }

  // ---------- 初始化 ----------
  function init() {
    injectStyle();
    if (document.body) {
      injectDock();
      hideCloudHomeLinks();
    } else {
      document.addEventListener('DOMContentLoaded', function () {
        injectDock();
        hideCloudHomeLinks();
      });
    }
    document.addEventListener('DOMContentLoaded', hideCloudHomeLinks);
    window.addEventListener('load', hideCloudHomeLinks);

    if (!usesDataMode) {
      currentMode = 'cloud';
      readyResolve('cloud');
      return;
    }

    loadPrefs().then(function () {
      var mode = prefs.mode;
      if (mode !== 'local' && mode !== 'cloud') {
        var initial = prefs.global_initial_mode;
        var ensureInitial = (initial === 'local' || initial === 'cloud')
          ? Promise.resolve(initial)
          : showChooser().then(function (choice) {
              return savePrefs({ global_initial_mode: choice }).then(function () { return choice; });
            });
        return ensureInitial.then(function (chosen) {
          return savePrefs({ mode: chosen }).then(function () { return chosen; });
        });
      }
      return mode;
    }).then(function (mode) {
      currentMode = mode === 'local' ? 'local' : 'cloud';
      document.documentElement.setAttribute('data-ec-desktop-mode', currentMode);
      updateDock();
      readyResolve(currentMode);
      pollLaunchContext();
      setInterval(pollLaunchContext, 2000);
    }).catch(function () {
      currentMode = 'cloud';
      readyResolve('cloud');
    });
  }

  window.ECDesktop = {
    isDesktop: true,
    toolId: toolId,
    toolName: toolName,
    consoleTab: consoleTab,
    usesDataMode: usesDataMode,
    ready: readyPromise,
    whenReady: function () { return readyPromise; },
    getMode: function () { return currentMode; },
    isLocal: function () { return usesDataMode && currentMode === 'local'; },
    setMode: setMode,
    apiBase: apiBase,
    getPrefs: function () { return prefs; },
    loadPrefs: loadPrefs,
    savePrefs: savePrefs,
    getSetting: function (key, fallback) {
      var val = prefs && prefs.settings ? prefs.settings[key] : undefined;
      return val === undefined ? fallback : val;
    },
    setSetting: function (key, value) {
      var patch = {};
      patch[key] = value;
      return savePrefs({ settings: patch });
    },
    openAccount: openAccount,
    handleLogin: handleLogin,
    openLocalLists: openLocalLists,
    openConsole: openConsole,
    getLocalLists: getLocalLists,
    getActiveLocalList: getActiveLocalList,
    useLocalList: useLocalList,
    onLocalListSelected: onLocalListSelected,
    onModeChange: onModeChange,
    showOfflineFallback: showOfflineFallback,
    pollLaunchContext: pollLaunchContext,
    cloudLoginUrl: function () { return '/api/cloud/login'; }
  };

  init();
})();
