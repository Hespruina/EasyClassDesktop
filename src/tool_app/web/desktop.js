/* EasyClass Desktop 前端通用适配层（由本地壳注入到各工具页面）。
 *
 * 新模型：本地数据与云端数据并存，不再需要在本地/云端模式间二选一。
 *  - 列表同时展示本地与云端项目，并带“本地/云端”来源标签；
 *  - 云端不可用时自动降级为仅本地数据；
 *  - 打开不同来源项目时，通过 setActiveSource 让既有工具 API 调用/WS 指向对应来源；
 *  - 显式来源请求：fetchSource(source, subpath) / fetchSourceJson(...)
 *  - 统一名单：getUnifiedLists({forSource}) + resolveListBinding(...)
 *  - 禁止云端项目绑定本地名单（UI 过滤 + 控制台代理校验）。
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
  var activeSource = 'cloud';
  var cloudAvailable = true;
  var cloudStatusKnown = false;
  var cloudListeners = [];
  var sourceListeners = [];
  var localListListeners = [];
  var cloudProbeTimer = null;

  var readyResolve;
  var readyPromise = new Promise(function (resolve) { readyResolve = resolve; });
  var cloudReadyResolve;
  var cloudReady = new Promise(function (resolve) { cloudReadyResolve = resolve; });

  function escapeHtml(text) {
    return String(text == null ? '' : text).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function safeJson(resp) { return resp.json().catch(function () { return {}; }); }

  function injectStyle() {
    if (document.getElementById('ec-desktop-style')) return;
    var style = document.createElement('style');
    style.id = 'ec-desktop-style';
    style.textContent = [
      '.ec-source-badge{display:inline-flex;align-items:center;justify-content:center;font-size:10px;font-weight:600;line-height:1;padding:2px 6px;border-radius:999px;border:1px solid transparent;vertical-align:middle;flex-shrink:0;letter-spacing:.2px}',
      '.ec-source-badge.ec-source-local{color:#86efac;background:rgba(22,163,74,.16);border-color:rgba(74,222,128,.45)}',
      '.ec-source-badge.ec-source-cloud{color:#93c5fd;background:rgba(37,99,235,.16);border-color:rgba(96,165,250,.45)}',
      '#ec-cloud-offline-banner{position:fixed;top:10px;left:50%;transform:translateX(-50%);z-index:2147483000;padding:6px 14px;border-radius:999px;background:rgba(120,53,15,.92);border:1px solid rgba(251,191,36,.45);color:#fde68a;font:12px/1.3 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif;box-shadow:0 6px 18px rgba(0,0,0,.3);display:none}',
      '#ec-cloud-offline-banner.show{display:block}',
      '.ec-source-filter{display:inline-flex;align-items:center;gap:4px;padding:2px;border-radius:8px;background:rgba(15,23,42,.06);vertical-align:middle}',
      '.ec-source-filter button{border:0;background:transparent;border-radius:6px;padding:3px 9px;font:12px/1.3 inherit;cursor:pointer;color:inherit;opacity:.75}',
      '.ec-source-filter button.active{background:#2563eb;color:#fff;opacity:1}',
      '.ec-source-option-label{display:inline-flex;align-items:center;gap:6px}'
    ].join('\n');
    (document.head || document.documentElement).appendChild(style);
  }

  // ---------- 偏好设置（推理模式等） ----------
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
      if (data && typeof data === 'object') {
        prefs = Object.assign({ mode: null, global_initial_mode: null, settings: {} }, data);
      }
      return prefs;
    }).catch(function () { return prefs; });
  }

  function savePrefs(patch) {
    return prefsFetch('POST', patch || {}).then(function (data) {
      if (data && typeof data === 'object') {
        prefs = Object.assign({ mode: null, global_initial_mode: null, settings: {} }, data);
      }
      return prefs;
    });
  }

  // ---------- 云端可用性 ----------
  function setCloudAvailable(available) {
    available = !!available;
    var changed = (!cloudStatusKnown) || (cloudAvailable !== available);
    cloudAvailable = available;
    cloudStatusKnown = true;
    if (!cloudReadyResolved) {
      cloudReadyResolved = true;
      cloudReadyResolve(available);
    }
    updateCloudBanner();
    if (changed) {
      cloudListeners.forEach(function (fn) { try { fn(available); } catch (e) {} });
      try {
        window.dispatchEvent(new CustomEvent('ec-cloud-status-changed', { detail: { available: available } }));
      } catch (e) {}
    }
    return available;
  }
  var cloudReadyResolved = false;

  function refreshCloudStatus() {
    if (!nativeFetch) return Promise.resolve(false);
    return nativeFetch('/api/desktop/cloud-status', { credentials: 'same-origin' })
      .then(safeJson)
      .then(function (data) {
        return setCloudAvailable(!!(data && data.available));
      })
      .catch(function () { return setCloudAvailable(false); });
  }

  function updateCloudBanner() {
    if (!usesDataMode) return;
    var banner = document.getElementById('ec-cloud-offline-banner');
    if (!banner) {
      banner = document.createElement('div');
      banner.id = 'ec-cloud-offline-banner';
      banner.textContent = '云端暂不可用，当前仅显示本地数据';
      (document.body || document.documentElement).appendChild(banner);
    }
    banner.classList.toggle('show', cloudStatusKnown && !cloudAvailable);
  }

  function scheduleCloudProbe() {
    if (cloudProbeTimer) clearInterval(cloudProbeTimer);
    cloudProbeTimer = setInterval(function () {
      if (document.visibilityState === 'hidden') return;
      refreshCloudStatus();
    }, 20000);
    window.addEventListener('focus', function () { refreshCloudStatus(); });
    document.addEventListener('visibilitychange', function () {
      if (document.visibilityState === 'visible') refreshCloudStatus();
    });
  }

  function isCloudAvailable() { return cloudAvailable !== false; }
  function onCloudStatusChange(fn) {
    if (typeof fn === 'function') cloudListeners.push(fn);
  }

  // ---------- 活动数据源（供既有工具 API/WS 使用） ----------
  function setActiveSource(source) {
    source = source === 'local' ? 'local' : 'cloud';
    if (activeSource === source) return activeSource;
    activeSource = source;
    document.documentElement.setAttribute('data-ec-source', source);
    sourceListeners.forEach(function (fn) { try { fn(source); } catch (e) {} });
    try { window.dispatchEvent(new CustomEvent('ec-source-changed', { detail: { source: source } })); } catch (e) {}
    return activeSource;
  }

  function getActiveSource() { return activeSource; }
  function onSourceChange(fn) { if (typeof fn === 'function') sourceListeners.push(fn); }

  function isAccountApiPath(pathname) {
    return pathname.indexOf('/easycore/api/user') === 0 ||
      pathname === '/easycore/api/logout' ||
      pathname === '/easycore/api/auth/logout';
  }

  function rewriteToLocal(pathname) {
    if (pathname.indexOf('/easycore/api/') !== 0 || isAccountApiPath(pathname)) return null;
    return '/local-api/' + pathname.slice('/easycore/api/'.length);
  }

  // ---------- 网络请求 / WebSocket：活动数据源为 local 时自动重写旧工具调用 ----------
  if (nativeFetch) {
    window.fetch = function (input, init) {
      return readyPromise.then(function () {
        var url = input;
        try {
          if (typeof input === 'string' || input instanceof URL) {
            var abs = new URL(String(input), location.href);
            var rewritten = (activeSource === 'local' && abs.origin === location.origin) ? rewriteToLocal(abs.pathname) : null;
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
            var reqRewritten = (activeSource === 'local' && reqUrl.origin === location.origin) ? rewriteToLocal(reqUrl.pathname) : null;
            if (reqRewritten) {
              reqUrl.pathname = reqRewritten;
              return nativeFetch(new Request(reqUrl.href, input), init);
            }
          }
        } catch (e) { /* 保持原 URL */ }
        var finalInput = (typeof url === 'string') ? url : input;
        return nativeFetch(finalInput, init).then(function (resp) {
          if (isCloudLegacyRequest(finalInput)) {
            if (resp.status === 502 || resp.status === 503 || resp.status === 504) setCloudAvailable(false);
            else if (resp.status < 500) setCloudAvailable(true);
          }
          return resp;
        }).catch(function (err) {
          if (isCloudLegacyRequest(finalInput)) setCloudAvailable(false);
          throw err;
        });
      });
    };
  }

  function isCloudLegacyRequest(input) {
    try {
      var raw = typeof input === 'string' ? input : (input && input.url) || '';
      if (!raw) return false;
      var abs = new URL(raw, location.href);
      return abs.origin === location.origin && abs.pathname.indexOf('/easycore/api/') === 0 && !isAccountApiPath(abs.pathname);
    } catch (e) { return false; }
  }

  if (NativeWS) {
    var DesktopWebSocket = function (url, protocols) {
      var target = String(url);
      try {
        var abs = new URL(target, location.href);
        var wsRewritten = activeSource === 'local' ? rewriteToLocal(abs.pathname) : null;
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

  // ---------- 显式来源请求 API ----------
  function apiUrl(source, subpath) {
    var clean = String(subpath || '').replace(/^\/+/, '');
    return (source === 'local' ? '/local-api/' : '/cloud-api/') + clean;
  }

  function fetchSource(source, subpath, init) {
    if (!nativeFetch) return Promise.reject(new Error('fetch unavailable'));
    source = source === 'local' ? 'local' : 'cloud';
    var opts = Object.assign({ credentials: 'same-origin' }, init || {});
    var url = apiUrl(source, subpath);
    var p = readyPromise.then(function () { return nativeFetch(url, opts); });
    if (source === 'cloud') {
      p = p.then(function (resp) {
        if (resp.status === 502 || resp.status === 503 || resp.status === 504) {
          setCloudAvailable(false);
        } else if (resp.status < 500) {
          setCloudAvailable(true);
        }
        return resp;
      }).catch(function (err) {
        setCloudAvailable(false);
        throw err;
      });
    }
    return p;
  }

  function fetchSourceJson(source, subpath, init) {
    source = source === 'local' ? 'local' : 'cloud';
    return fetchSource(source, subpath, init).then(function (resp) {
      return safeJson(resp).then(function (data) {
        var ok = !!resp.ok;
        var error = '';
        if (!ok) error = (data && (data.error || data.message)) || ('请求失败 (' + resp.status + ')');
        return { ok: ok, status: resp.status, data: data || {}, error: error, source: source };
      });
    }).catch(function (err) {
      return { ok: false, status: 0, data: {}, error: String(err && err.message ? err.message : err), source: source };
    });
  }

  // ---------- 统一名单（本地 + 云端） ----------
  function normalizeLists(data, source) {
    var list = (data && (data.lists || (data.data && data.data.lists))) || [];
    if (!Array.isArray(list)) return [];
    return list.map(function (item) {
      if (!item || item.id === undefined || item.id === null) return null;
      return {
        id: item.id,
        name: item.name || '',
        count: Number(item.item_count != null ? item.item_count : (item.count || 0)) || 0,
        item_count: Number(item.item_count != null ? item.item_count : (item.count || 0)) || 0,
        source: source,
        created_at: item.created_at || '',
        updated_at: item.updated_at || '',
        raw: item
      };
    }).filter(Boolean);
  }

  function getUnifiedLists(options) {
    options = options || {};
    var forSource = options.forSource || null;
    var tasks = [];
    if (forSource !== 'cloud') {
      tasks.push(fetchSourceJson('local', 'lists').then(function (r) {
        return r.ok ? normalizeLists(r.data, 'local') : [];
      }));
    } else {
      tasks.push(Promise.resolve([]));
    }
    if (forSource !== 'local' || options.includeCloudForLocal !== false) {
      tasks.push(fetchSourceJson('cloud', 'lists').then(function (r) {
        return r.ok ? normalizeLists(r.data, 'cloud') : [];
      }));
    } else {
      tasks.push(Promise.resolve([]));
    }
    return Promise.all(tasks).then(function (parts) {
      var localLists = parts[0] || [];
      var cloudLists = parts[1] || [];
      if (forSource === 'cloud') return cloudLists;
      return localLists.concat(cloudLists);
    });
  }

  function getUnifiedListDetail(source, listId) {
    return fetchSourceJson(source === 'local' ? 'local' : 'cloud', 'lists/' + encodeURIComponent(listId));
  }

  // 本地项目绑定云名单时按快照复制到本地名单库，返回本地名单 ID
  function ensureLocalSnapshotFromCloud(cloudListId) {
    return fetchSourceJson('cloud', 'lists/' + encodeURIComponent(cloudListId)).then(function (cloudRes) {
      if (!cloudRes.ok || !cloudRes.data || !cloudRes.data.list) {
        throw new Error(cloudRes.error || '读取云端名单失败');
      }
      var listRow = cloudRes.data.list || {};
      var items = Array.isArray(cloudRes.data.items) ? cloudRes.data.items : [];
      var baseName = String(listRow.name || ('云名单' + cloudListId)).trim() || ('云名单' + cloudListId);
      return fetchSourceJson('local', 'lists').then(function (localRes) {
        var existing = normalizeLists(localRes.data || {}, 'local');
        var match = existing.find(function (l) { return l.name === baseName; });
        if (match) return match.id;
        var localName = baseName;
        if (existing.some(function (l) { return l.name === localName; })) {
          localName = baseName + '（云名单）';
          var seq = 2;
          while (existing.some(function (l) { return l.name === localName; })) {
            localName = baseName + '（云名单' + seq + '）';
            seq += 1;
          }
        }
        return fetchSourceJson('local', 'lists', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ name: localName })
        }).then(function (createRes) {
          if (!createRes.ok || !createRes.data || !createRes.data.list) {
            throw new Error(createRes.error || '创建本地名单快照失败');
          }
          var newId = createRes.data.list.id;
          var payloadItems = [];
          items.forEach(function (it) {
            if (!it || !it.name) return;
            var gender = (it.gender === 'male' || it.gender === 'female') ? it.gender : null;
            payloadItems.push({ name: String(it.name).trim(), gender: gender });
          });
          if (!payloadItems.length) return newId;
          return fetchSourceJson('local', 'lists/' + encodeURIComponent(newId) + '/items', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ items: payloadItems })
          }).then(function (saveRes) {
            if (!saveRes.ok) throw new Error(saveRes.error || '保存本地名单快照失败');
            return newId;
          });
        });
      });
    });
  }

  /**
   * 解析名单绑定：
   *  - 云端项目：只能绑定云名单（传本地名单会直接报错）；
   *  - 本地项目：可绑定本地名单，或把云名单按快照复制为本地名单后绑定。
   * 返回 Promise<number|null>（传给后端请求的 list_id）。
   */
  function resolveListBinding(itemSource, listEntry) {
    itemSource = itemSource === 'local' ? 'local' : 'cloud';
    if (!listEntry) return Promise.resolve(null);
    if (itemSource === 'cloud') {
      if (listEntry.source === 'local') {
        return Promise.reject(new Error('云端项目不能绑定本地名单'));
      }
      return Promise.resolve(listEntry.id);
    }
    if (listEntry.source === 'local') return Promise.resolve(listEntry.id);
    return ensureLocalSnapshotFromCloud(listEntry.id);
  }

  // ---------- 原生能力封装 ----------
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

  // 兼容旧调用：本地名单（仅本地）
  function getLocalLists() {
    return fetchSourceJson('local', 'lists').then(function (r) {
      if (!r.ok) return [];
      return normalizeLists(r.data, 'local');
    });
  }

  function getActiveLocalList() {
    if (!nativeFetch) return Promise.resolve(null);
    return nativeFetch('/api/local-lists/active', { credentials: 'same-origin' })
      .then(safeJson)
      .then(function (data) { return (data && data.list) || null; })
      .catch(function () { return null; });
  }

  function useLocalList(listId) {
    if (!nativeFetch) return Promise.resolve({});
    return nativeFetch('/api/local-lists/' + encodeURIComponent(listId) + '/use', {
      method: 'POST', credentials: 'same-origin'
    }).then(safeJson).catch(function () { return {}; });
  }

  function onLocalListSelected(fn) {
    if (typeof fn === 'function') localListListeners.push(fn);
  }

  window.__EASYCLASS_LOAD_LOCAL_LIST__ = function (list) {
    if (!list) return;
    var entry = Object.assign({ source: list.source || 'local' }, list);
    try { window.dispatchEvent(new CustomEvent('ec-local-list-selected', { detail: entry })); } catch (e) {}
    localListListeners.forEach(function (fn) { try { fn(entry); } catch (e) {} });
  };

  window.__EASYCLASS_ACCOUNT_MODAL_CLOSED__ = function () {
    try { window.dispatchEvent(new CustomEvent('ec-account-changed')); } catch (e) {}
  };

  function hideCloudHomeLinks() {
    try {
      document.querySelectorAll('a[href="/"], .home-link, .home-button-container').forEach(function (el) {
        el.style.display = 'none';
      });
    } catch (e) {}
  }

  // ---------- 控制台启动上下文（打开指定本地/云端数据） ----------
  function pollLaunchContext() {
    if (!usesDataMode || !nativeFetch) return;
    nativeFetch('/api/desktop/launch-context', { credentials: 'same-origin' })
      .then(safeJson)
      .then(function (data) {
        var ctx = data && data.context;
        if (!ctx || !ctx.query) return;
        var url = new URL(location.href);
        url.search = '?' + String(ctx.query).replace(/^\?/, '');
        location.href = url.href;
      })
      .catch(function () {});
  }

  function sourceBadgeHtml(source) {
    var s = source === 'local' ? 'local' : 'cloud';
    return '<span class="ec-source-badge ec-source-' + s + '">' + (s === 'local' ? '本地' : '云端') + '</span>';
  }

  // ---------- 初始化 ----------
  function init() {
    document.documentElement.setAttribute('data-ec-source', activeSource);
    injectStyle();
    if (document.body) {
      hideCloudHomeLinks();
      updateCloudBanner();
    } else {
      document.addEventListener('DOMContentLoaded', function () {
        hideCloudHomeLinks();
        updateCloudBanner();
      });
    }
    document.addEventListener('DOMContentLoaded', hideCloudHomeLinks);
    window.addEventListener('load', hideCloudHomeLinks);

    if (usesDataMode) {
      refreshCloudStatus();
      scheduleCloudProbe();
    } else {
      setCloudAvailable(true);
    }
    pollLaunchContext();
    if (usesDataMode) setInterval(pollLaunchContext, 2000);

    loadPrefs().then(function () {
      readyResolve(activeSource);
    }).catch(function () {
      readyResolve(activeSource);
    });
  }

  window.ECDesktop = {
    isDesktop: true,
    toolId: toolId,
    toolName: toolName,
    consoleTab: consoleTab,
    usesDataMode: usesDataMode,
    ready: readyPromise,
    cloudReady: cloudReady,
    whenReady: function () { return readyPromise; },
    // 活动数据源（旧工具 API/WS 调用目标）
    getActiveSource: getActiveSource,
    setActiveSource: setActiveSource,
    onSourceChange: onSourceChange,
    getSource: getActiveSource,
    setSource: setActiveSource,
    // 兼容旧版前端的模式接口（新模型无二选一，数据并存）
    isLocal: function () { return activeSource === 'local'; },
    getMode: function () { return activeSource === 'local' ? 'local' : 'cloud'; },
    setMode: function (mode) {
      var next = mode === 'local' ? 'local' : 'cloud';
      setActiveSource(next);
      return savePrefs({ mode: next }).then(function () { return next; });
    },
    // 云端可用性
    isCloudAvailable: isCloudAvailable,
    refreshCloudStatus: refreshCloudStatus,
    onCloudStatusChange: onCloudStatusChange,
    // 显式来源请求
    apiUrl: apiUrl,
    fetchSource: fetchSource,
    fetchSourceJson: fetchSourceJson,
    // 统一名单
    getUnifiedLists: getUnifiedLists,
    getUnifiedListDetail: getUnifiedListDetail,
    resolveListBinding: resolveListBinding,
    ensureLocalSnapshotFromCloud: ensureLocalSnapshotFromCloud,
    sourceBadgeHtml: sourceBadgeHtml,
    // 设置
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
    // 原生能力
    openAccount: openAccount,
    handleLogin: handleLogin,
    openLocalLists: openLocalLists,
    openConsole: openConsole,
    getLocalLists: getLocalLists,
    getActiveLocalList: getActiveLocalList,
    useLocalList: useLocalList,
    onLocalListSelected: onLocalListSelected,
    pollLaunchContext: pollLaunchContext,
    cloudLoginUrl: function () { return '/api/cloud/login'; }
  };

  init();
})();
