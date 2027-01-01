/* FloDot 设置页 — 页面外壳、草稿保存、外观区、菜单与按钮区 */
(function () {
  'use strict';
  const FD = window.FD;
  const U = FD.util;
  const $ = function (id) { return document.getElementById(id); };

  const els = {};
  const ui = function () { return FD.store.ui; };
  const draft = function () { return FD.store.draft; };

  const SYSTEM_ACTION_LIST = [
    { id: 'explorer', label: '启动文件资源管理器', kind: 'none' },
    { id: 'taskmgr', label: '启动任务管理器', kind: 'none' },
    { id: 'control_panel', label: '打开控制面板', kind: 'none' },
    { id: 'show_desktop', label: '显示桌面', kind: 'none' },
    { id: 'lock', label: '锁屏', kind: 'none' },
    { id: 'press_esc', label: '按下 ESC', kind: 'none' },
    { id: 'press_alt_f4', label: '按下 Alt+F4', kind: 'none' },
    { id: 'shutdown', label: '关机', kind: 'confirm' },
    { id: 'restart', label: '重启', kind: 'confirm' },
    { id: 'pwsh', label: '执行 pwsh 命令', kind: 'command' },
    { id: 'cmd', label: '执行 cmd 命令', kind: 'command' }
  ];
  const SYSTEM_ACTION_MAP = {};
  SYSTEM_ACTION_LIST.forEach(function (x) { SYSTEM_ACTION_MAP[x.id] = x; });
  const NETWORK_SCHEMES = ['http', 'https', 'ftp', 'ftps', 'sftp', 'smb', 'ssh', 'telnet', 'ws', 'wss'];
  let elevateModeBusy = false;

  function systemActionLabel(id) {
    const item = SYSTEM_ACTION_MAP[String(id || '')];
    return item ? item.label : '';
  }
  function defaultSystemParams(id) {
    if (id === 'shutdown' || id === 'restart') return { confirm: true };
    if (id === 'pwsh' || id === 'cmd') {
      return { command: '', cwd: '', show_window: false, elevate: false, elevate_mode: 'instant' };
    }
    return {};
  }
  function defaultRunParams() {
    return { path: '', elevate: false, elevate_mode: 'instant' };
  }
  function defaultActionParams(type) {
    if (type === 'run') return defaultRunParams();
    return {};
  }
  function cleanTargetText(target) {
    let s = String(target === null || target === undefined ? '' : target).trim();
    if (s.length >= 2 && s.charAt(0) === '"' && s.charAt(s.length - 1) === '"') s = s.slice(1, -1).trim();
    return s;
  }
  function urlScheme(target) {
    const s = cleanTargetText(target);
    const m = /^([A-Za-z][A-Za-z0-9+.\-]*):/.exec(s);
    if (!m) return '';
    const scheme = m[1].toLowerCase();
    if (scheme.length === 1) {
      const rest = s.charAt(2);
      if (rest === '\\' || rest === '/' || rest === '') return '';
    }
    return scheme;
  }
  function isNetworkTarget(target) {
    return NETWORK_SCHEMES.indexOf(urlScheme(target)) >= 0;
  }
  function autoRunLabel(target) {
    const s = cleanTargetText(target);
    if (!s) return '';
    const scheme = urlScheme(s);
    if (scheme) {
      try {
        const u = new URL(s);
        if (u.hostname) return u.hostname.slice(0, 20);
      } catch (e) { /* ignore */ }
      return (scheme + ':').slice(0, 20);
    }
    const trimmed = s.replace(/[\\/]+$/, '');
    const parts = trimmed.split(/[\\/]/);
    return String(parts[parts.length - 1] || s).slice(0, 20);
  }
  function shouldAutoLabel(currentLabel, oldAuto) {
    const cur = String(currentLabel || '').trim();
    return !cur || (oldAuto && cur === oldAuto);
  }

  /* ================= 轻量 UI 组件：toast / modal / prompt ================= */
  FD.toast = function (message, kind) {
    const wrap = $('toastWrap');
    if (!wrap) return;
    const el = document.createElement('div');
    el.className = 'toast ' + (kind || '');
    el.textContent = String(message === null || message === undefined ? '' : message);
    wrap.appendChild(el);
    setTimeout(function () {
      el.classList.add('leaving');
      setTimeout(function () { el.remove(); }, 230);
    }, kind === 'err' ? 4400 : 2900);
  };

  FD.modal = function (opts) {
    opts = opts || {};
    return new Promise(function (resolve) {
      const root = $('modalRoot');
      const overlay = document.createElement('div');
      overlay.className = 'modal-overlay';
      const buttons = (opts.buttons && opts.buttons.length) ? opts.buttons : [{ label: '确定', value: 'ok', kind: 'primary' }];
      overlay.innerHTML = '<div class="modal" role="dialog" aria-modal="true">' +
        '<div class="modal-title">' + U.esc(opts.title || '') + '</div>' +
        '<div class="modal-body">' + (opts.html ? opts.html : '<p>' + U.esc(opts.message || '') + '</p>') + '</div>' +
        '<div class="modal-errors" hidden></div>' +
        '<div class="modal-actions">' + buttons.map(function (b, i) {
          const cls = b.kind === 'primary' ? 'btn-primary' : (b.kind === 'danger' ? 'btn-danger' : 'btn-ghost');
          return '<button type="button" class="btn ' + cls + '" data-modal-btn="' + i + '"><span class="spinner"></span><span class="btn-label">' + U.esc(b.label || '确定') + '</span></button>';
        }).join('') + '</div>' +
        '</div>';
      let done = false, busy = false;
      const errEl = overlay.querySelector('.modal-errors');
      function onKey(e) { if (e.key === 'Escape' && !busy) { e.preventDefault(); close(null); } }
      function close(value) {
        if (done) return;
        done = true;
        document.removeEventListener('keydown', onKey, true);
        overlay.remove();
        resolve(value);
      }
      overlay.addEventListener('mousedown', function (e) { if (e.target === overlay && !busy) close(null); });
      overlay.querySelectorAll('[data-modal-btn]').forEach(function (btn) {
        btn.addEventListener('click', async function () {
          if (busy) return;
          const b = buttons[Number(btn.getAttribute('data-modal-btn'))];
          if (!b) return;
          if (typeof b.action === 'function') {
            busy = true;
            overlay.querySelectorAll('[data-modal-btn]').forEach(function (x) { x.disabled = true; });
            btn.disabled = false;
            btn.classList.add('loading');
            const lbl = btn.querySelector('.btn-label');
            const oldLbl = lbl ? lbl.textContent : '';
            if (lbl && b.loadingLabel) lbl.textContent = b.loadingLabel;
            let result;
            try { result = await b.action(); } catch (err) { result = (err && err.message) || '操作失败'; }
            busy = false;
            btn.classList.remove('loading');
            overlay.querySelectorAll('[data-modal-btn]').forEach(function (x) { x.disabled = false; });
            if (lbl) lbl.textContent = oldLbl;
            if (typeof result === 'string' && result) {
              errEl.textContent = result;
              errEl.hidden = false;
              return;
            }
            close(b.value !== undefined ? b.value : true);
            return;
          }
          close(b.value !== undefined ? b.value : true);
        });
      });
      root.appendChild(overlay);
      document.addEventListener('keydown', onKey, true);
      const focusTarget = overlay.querySelector('.btn-primary') || overlay.querySelector('[data-modal-btn]');
      if (focusTarget) { try { focusTarget.focus(); } catch (e) { /* ignore */ } }
    });
  };

  FD.prompt = function (opts) {
    opts = opts || {};
    return new Promise(function (resolve) {
      const root = $('modalRoot');
      const overlay = document.createElement('div');
      overlay.className = 'modal-overlay';
      overlay.innerHTML = '<div class="modal" role="dialog" aria-modal="true">' +
        '<div class="modal-title">' + U.esc(opts.title || '') + '</div>' +
        (opts.message ? '<div class="modal-body"><p>' + U.esc(opts.message) + '</p></div>' : '') +
        '<div class="modal-input"><label class="field-label" style="display:block;margin-bottom:5px">' + U.esc(opts.label || '') + '</label>' +
        '<input type="text" maxlength="' + (Number(opts.maxlength) || 100) + '" value="' + U.esc(opts.value || '') + '" placeholder="' + U.esc(opts.placeholder || '') + '"></div>' +
        '<div class="modal-errors" hidden></div>' +
        '<div class="modal-actions"><button type="button" class="btn btn-ghost" data-prompt-act="cancel">取消</button>' +
        '<button type="button" class="btn btn-primary" data-prompt-act="ok"><span class="btn-label">' + U.esc(opts.confirmLabel || '确定') + '</span></button></div>' +
        '</div>';
      const input = overlay.querySelector('.modal-input input');
      const errEl = overlay.querySelector('.modal-errors');
      let done = false;
      function onKey(e) { if (e.key === 'Escape') { e.preventDefault(); close(null); } }
      function close(value) {
        if (done) return;
        done = true;
        document.removeEventListener('keydown', onKey, true);
        overlay.remove();
        resolve(value);
      }
      function confirm() {
        const v = input.value;
        const err = typeof opts.validate === 'function' ? opts.validate(v) : '';
        if (err) {
          errEl.textContent = err;
          errEl.hidden = false;
          try { input.focus(); } catch (e) { /* ignore */ }
          return;
        }
        close(v);
      }
      overlay.addEventListener('mousedown', function (e) { if (e.target === overlay) close(null); });
      overlay.querySelector('[data-prompt-act="cancel"]').addEventListener('click', function () { close(null); });
      overlay.querySelector('[data-prompt-act="ok"]').addEventListener('click', confirm);
      input.addEventListener('keydown', function (e) { if (e.key === 'Enter') { e.preventDefault(); confirm(); } });
      input.addEventListener('input', function () { errEl.hidden = true; errEl.textContent = ''; });
      root.appendChild(overlay);
      document.addEventListener('keydown', onKey, true);
      try { input.focus(); input.select(); } catch (e) { /* ignore */ }
    });
  };

  /* ================= 通用字段 / 图标工具 ================= */
  function markField(fieldEl, message) {
    if (!fieldEl) return;
    fieldEl.classList.add('has-error');
    let fe = fieldEl.querySelector(':scope > .field-error');
    if (!fe) { fe = document.createElement('div'); fe.className = 'field-error'; fieldEl.appendChild(fe); }
    fe.textContent = message;
    fe.hidden = false;
  }
  function unmarkField(fieldEl) {
    if (!fieldEl) return;
    fieldEl.classList.remove('has-error');
    const fe = fieldEl.querySelector(':scope > .field-error');
    if (fe) { fe.textContent = ''; fe.hidden = true; }
  }
  function fieldHtml(label, inner, path, hint) {
    const msg = path ? FD.store.getError(path) : null;
    return '<div class="field ' + (msg ? 'has-error' : '') + '"' + (path ? ' data-error-path="' + U.esc(path) + '"' : '') + '>' +
      '<label class="field-label">' + label + '</label>' + inner +
      (hint ? '<div class="field-hint">' + hint + '</div>' : '') +
      '<div class="field-error"' + (msg ? '' : ' hidden') + '>' + (msg ? U.esc(msg) : '') + '</div>' +
      '</div>';
  }
  function updateFieldErrorDom(path) {
    if (!path || !els.buttonPanel) return;
    const wrapper = els.buttonPanel.querySelector('[data-error-path="' + String(path).replace(/["\\]/g, '\\$&') + '"]');
    if (!wrapper) return;
    const msg = FD.store.getError(path);
    wrapper.classList.toggle('has-error', !!msg);
    let fe = wrapper.querySelector(':scope > .field-error');
    if (msg) {
      if (!fe) { fe = document.createElement('div'); fe.className = 'field-error'; wrapper.appendChild(fe); }
      fe.textContent = msg;
      fe.hidden = false;
    } else if (fe) {
      fe.textContent = '';
      fe.hidden = true;
    }
  }
  function clearBtnError(path) {
    if (!path) return;
    FD.store.clearError(path);
    updateFieldErrorDom(path);
  }

  function iconWrapHtml(url, text, sizeClass) {
    const ch = U.esc(U.firstChar(text));
    return '<span class="icon-wrap ' + (sizeClass || '') + (url ? '' : ' no-img') + '">' +
      (url ? '<img src="' + U.esc(url) + '" alt="" draggable="false" onerror="this.parentNode.classList.add(\'img-failed\');this.remove()">' : '') +
      '<span class="icon-badge">' + ch + '</span></span>';
  }
  function findShortcut(appId, shortcutId) {
    const list = (ui().shortcuts && ui().shortcuts.shortcuts) || [];
    return list.find(function (s) {
      return String(s.app_id).toLowerCase() === String(appId || '').toLowerCase() && s.id === shortcutId;
    }) || null;
  }
  function autoIconInfo(btn) {
    const a = btn.action || {};
    if (a.type === 'open_app') {
      const app = (ui().apps.items || []).find(function (x) {
        return String(x.id).toLowerCase() === String(a.app_id || '').toLowerCase();
      });
      if (app) return { url: app.icon_url || FD.api.appIconUrl(app.id), text: app.name || btn.label || '应' };
      return { url: '', text: btn.label || (a.app_id ? U.firstChar(a.app_id) : '应') };
    }
    if (a.type === 'shortcut') {
      const sc = findShortcut(a.app_id, a.shortcut_id);
      const text = btn.label || (sc && sc.name) || '快';
      if (sc && U.isImageRef(sc.icon)) return { url: sc.icon, text: text };
      return { url: '', text: text };
    }
    if (a.type === 'system') {
      const sid = String(a.system_id || '');
      if (SYSTEM_ACTION_MAP[sid]) {
        return { url: '/api/flodot/system-icon/' + encodeURIComponent(sid), text: btn.label || SYSTEM_ACTION_MAP[sid].label };
      }
      return { url: '', text: btn.label || '系' };
    }
    if (a.type === 'run') {
      return { url: '/api/flodot/system-icon/generic_file', text: btn.label || '文' };
    }
    return { url: '', text: btn.label || '按' };
  }
  function iconHtmlForButton(btn, sizeClass) {
    const ic = btn.icon || {};
    if (ic.mode === 'custom') {
      return iconWrapHtml(ic.asset ? FD.api.assetUrl(ic.asset) : '', btn.label || '图', sizeClass);
    }
    const info = autoIconInfo(btn);
    return iconWrapHtml(info.url, info.text, sizeClass);
  }
  function shortcutIconHtml(sc, label, sizeClass) {
    const text = label || (sc && sc.name) || '快';
    if (sc && U.isImageRef(sc.icon)) return iconWrapHtml(sc.icon, text, sizeClass);
    return iconWrapHtml('', text, sizeClass);
  }
  function autoAppIcon(app) {
    let url = '';
    const list = app.shortcuts || [];
    for (let i = 0; i < list.length; i++) {
      if (U.isImageRef(list[i].icon)) { url = list[i].icon; break; }
    }
    return { url: url, text: app.app_name || app.app_id || '应' };
  }

  /* ================= 模板/按钮辅助 ================= */
  function defaultTemplateId() {
    const list = (draft() && draft().reveal_templates) || [];
    if (list.some(function (t) { return t.id === 'default'; })) return 'default';
    return list.length ? list[0].id : 'default';
  }
  function btnCtx() {
    const s = ui(), buttons = (draft().menu && draft().menu.buttons) || [];
    if (!s.selectedButtonId) return null;
    const idx = buttons.findIndex(function (b) { return b.id === s.selectedButtonId; });
    if (idx < 0) { s.selectedButtonId = null; return null; }
    return { idx: idx, btn: buttons[idx], buttons: buttons };
  }
  function getSchemaForButton(btn) {
    const a = btn && btn.action;
    if (!a || a.type !== 'shortcut' || !a.app_id || !a.shortcut_id) return null;
    const sc = findShortcut(a.app_id, a.shortcut_id);
    return sc && Array.isArray(sc.params_schema) ? sc.params_schema : null;
  }
  function rosterKey(appId, source) {
    return String(appId || '').toLowerCase() + '|' + String(source || '');
  }
  function getRosterListCount(appId, source, listId) {
    const cache = ui().rosterCache[rosterKey(appId, source)];
    if (!cache || cache.status !== 'ok') return null;
    const list = (cache.lists || []).find(function (l) { return String(l.id) === String(listId); });
    return list ? (Number(list.count) || 0) : null;
  }

  /* ================= 应用与快捷操作数据加载 ================= */
  function refreshButtonDataDom() {
    if (!draft()) return;
    if (ui().activeTab === 'buttons') {
      renderMenuGrid();
      renderButtonPanel();
    }
  }
  async function loadApps() {
    const s = ui().apps;
    s.status = 'loading';
    s.error = '';
    refreshButtonDataDom();
    const res = await FD.api.getApps();
    if (res.ok && res.data && res.data.ok !== false && Array.isArray(res.data.apps)) {
      const items = res.data.apps.filter(function (a) {
        return a && a.id && String(a.id).toLowerCase() !== 'flodot';
      }).map(function (a) {
        return { id: a.id, name: a.name || a.id, icon_url: a.icon_url || FD.api.appIconUrl(a.id) };
      });
      items.sort(function (a, b) { return String(a.name).localeCompare(String(b.name), 'zh-Hans-CN'); });
      s.items = items;
      s.status = 'ok';
    } else {
      s.items = [];
      s.status = 'error';
      s.error = (res.data && (res.data.error || res.data.message)) || res.error || '加载应用列表失败';
    }
    refreshButtonDataDom();
  }
  async function loadShortcuts() {
    const s = ui().shortcuts;
    s.status = 'loading';
    s.error = '';
    refreshButtonDataDom();
    const res = await FD.api.getShortcuts();
    if (res.ok && res.data && res.data.ok !== false) {
      s.shortcuts = Array.isArray(res.data.shortcuts) ? res.data.shortcuts : [];
      s.backends = Array.isArray(res.data.backends) ? res.data.backends : [];
      s.status = 'ok';
      s.error = '';
    } else {
      s.shortcuts = [];
      s.backends = [];
      s.status = 'error';
      s.error = (res.data && (res.data.error || res.data.message)) || res.error || '加载快捷操作失败';
    }
    refreshButtonDataDom();
  }
  function ensureButtonData() {
    const s = ui();
    if (s.apps.status === 'idle') loadApps();
    if (s.shortcuts.status === 'idle') loadShortcuts();
  }
  function shortcutApps() {
    const s = ui().shortcuts;
    const map = new Map();
    (s.backends || []).forEach(function (b) {
      const id = String((b && b.app_id) || '');
      if (!id) return;
      const key = id.toLowerCase();
      if (!map.has(key)) {
        map.set(key, { app_id: b.app_id, app_name: b.app_name || b.app_id, shortcuts: [], alive: false, error: b.error || '' });
      }
      const e = map.get(key);
      if (b.alive) e.alive = true;
      if (!e.error && b.error) e.error = b.error;
    });
    (s.shortcuts || []).forEach(function (sc) {
      const key = String((sc && sc.app_id) || '').toLowerCase();
      if (!key) return;
      if (!map.has(key)) {
        map.set(key, { app_id: sc.app_id, app_name: sc.app_name || sc.app_id, shortcuts: [], alive: true, error: '' });
      }
      const e = map.get(key);
      e.shortcuts.push(sc);
      if (sc.app_name) e.app_name = sc.app_name;
      e.alive = true;
    });
    return Array.from(map.values()).sort(function (a, b) {
      return String(a.app_name).localeCompare(String(b.app_name), 'zh-Hans-CN');
    });
  }

  /* ================= 名单异步加载 ================= */
  async function loadRosters(appId, source) {
    if (!appId || !source) return;
    const s = ui();
    const key = rosterKey(appId, source);
    const token = (s.rosterTokens[key] || 0) + 1;
    s.rosterTokens[key] = token;
    s.rosterCache[key] = { status: 'loading', lists: [], source: source, error: '', code: '' };
    refreshRosterDom();
    const res = await FD.api.getRosters(appId, source);
    if (s.rosterTokens[key] !== token) return;
    if (res.ok && res.data && res.data.ok) {
      s.rosterCache[key] = { status: 'ok', lists: Array.isArray(res.data.lists) ? res.data.lists : [], source: source, error: '', code: '' };
    } else {
      const d = res.data || {};
      s.rosterCache[key] = {
        status: 'error', lists: [], source: source,
        error: d.error || d.message || res.error || '加载名单失败',
        code: d.code || (res.status === 401 ? 'not_logged_in' : '')
      };
    }
    refreshRosterDom();
  }
  function ensureRosterLoaded(appId, source, force) {
    if (!appId || !source) return;
    const key = rosterKey(appId, source);
    const cache = ui().rosterCache[key];
    if (!force && cache && (cache.status === 'loading' || cache.status === 'ok' || cache.status === 'error')) return;
    loadRosters(appId, source);
  }
  function rosterSourceForField(ctx, field, schema) {
    let source = 'local';
    if (field.sourceKey) {
      const sf = schema.find(function (x) { return x.key === field.sourceKey; });
      const v = ctx.btn.action.params[field.sourceKey];
      source = (v === undefined || v === null || v === '') ? (sf && sf.default != null ? sf.default : '') : v;
    }
    return source;
  }
  function rosterBodyHtml(field, ctx, schema) {
    const params = ctx.btn.action.params || {};
    const appId = ctx.btn.action.app_id;
    const source = rosterSourceForField(ctx, field, schema);
    if (!source) {
      const sf = schema.find(function (x) { return x.key === field.sourceKey; });
      return '<div class="roster-box"><div class="roster-msg">请先选择' + U.esc((sf && sf.label) || '来源') + '</div></div>';
    }
    const cache = ui().rosterCache[rosterKey(appId, source)];
    if (!cache || cache.status === 'loading') {
      return '<div class="roster-box"><div class="roster-msg"><span class="spinner inline-spin"></span>正在加载名单…</div></div>';
    }
    if (cache.status === 'error') {
      const notLogged = cache.code === 'not_logged_in';
      let h = '<div class="roster-box error"><div class="roster-msg">' + U.esc(notLogged ? (cache.error || '请先登录 EasyClass 账号') : (cache.error || '加载名单失败')) + '</div><div class="roster-actions">';
      if (notLogged) h += '<button type="button" class="btn btn-primary btn-sm" data-act="open-account"><span class="spinner"></span><span class="btn-label">去登录 / 账户中心</span></button>';
      h += '<button type="button" class="btn btn-ghost btn-sm" data-act="reload-rosters" data-source="' + U.esc(source) + '">刷新</button></div></div>';
      return h;
    }
    if (cache.status === 'ok') {
      const lists = cache.lists || [];
      if (!lists.length) {
        return '<div class="roster-box"><div class="roster-msg">该来源暂无可用名单</div><div class="roster-actions">' +
          '<button type="button" class="btn btn-ghost btn-sm" data-act="reload-rosters" data-source="' + U.esc(source) + '">刷新</button>' +
          '<button type="button" class="btn btn-ghost btn-sm" data-act="open-account"><span class="spinner"></span><span class="btn-label">账户中心</span></button>' +
          '</div></div>';
      }
      const cur = params[field.key];
      const curIdx = lists.findIndex(function (l) { return String(l.id) === String(cur); });
      const hasCur = !(cur === undefined || cur === null || cur === '');
      let options = '<option value="">请选择' + U.esc(field.label || '名单') + '</option>';
      if (hasCur && curIdx < 0) options += '<option value="__stale__" selected disabled>当前选择（列表中不存在）</option>';
      options += lists.map(function (l, i) {
        return '<option value="' + i + '"' + (curIdx === i ? ' selected' : '') + '>' + U.esc(l.name || ('名单 ' + l.id)) + '（' + (Number(l.count) || 0) + '人）</option>';
      }).join('');
      return '<div class="roster-box inline-ctl"><select class="roster-select" data-roster-select="' + U.esc(field.key) + '" data-source="' + U.esc(source) + '">' + options + '</select>' +
        '<button type="button" class="btn btn-ghost btn-sm" data-act="reload-rosters" data-source="' + U.esc(source) + '" title="重新加载名单">刷新</button></div>';
    }
    return '';
  }
  function resolveIntegerMax(ctx, field, schema) {
    let count = null, hint = '';
    if (field.max_from) {
      const rosterField = schema.find(function (x) { return x.type === 'roster'; });
      if (rosterField) {
        const source = rosterSourceForField(ctx, rosterField, schema);
        const listId = ctx.btn.action.params[rosterField.key];
        if (!source) hint = '请先选择名单来源';
        else if (listId === undefined || listId === null || listId === '') hint = '请先选择名单，上限将随名单人数变化';
        else {
          count = getRosterListCount(ctx.btn.action.app_id, source, listId);
          if (count === null) {
            const cache = ui().rosterCache[rosterKey(ctx.btn.action.app_id, source)];
            hint = cache && cache.status === 'loading' ? '名单加载中，上限稍后更新' : '上限将随所选名单人数变化';
          } else {
            hint = '当前名单共 ' + count + ' 人，上限 ' + count;
          }
        }
      }
    }
    return { max: count, hint: hint };
  }
  function schemaFieldHtml(field, ctx, p, schema) {
    const params = ctx.btn.action.params || {};
    const path = p + '.params.' + field.key;
    const label = U.esc(field.label || field.key) + (field.required ? ' <span class="req">*</span>' : '');
    if (field.type === 'enum') {
      const options = Array.isArray(field.options) ? field.options : [];
      let cur = params[field.key];
      if (cur === undefined || cur === null || cur === '') cur = field.default;
      let inner;
      if (options.length <= 3) {
        inner = '<div class="segmented">' + options.map(function (o) {
          return '<button type="button" class="' + (String(cur) === String(o.value) ? 'active' : '') + '" data-act="param-enum" data-key="' + U.esc(field.key) + '" data-value="' + U.esc(o.value) + '">' + U.esc(o.label || o.value) + '</button>';
        }).join('') + '</div>';
      } else {
        inner = '<select data-param-enum="' + U.esc(field.key) + '"><option value="">请选择</option>' + options.map(function (o) {
          return '<option value="' + U.esc(o.value) + '"' + (String(cur) === String(o.value) ? ' selected' : '') + '>' + U.esc(o.label || o.value) + '</option>';
        }).join('') + '</select>';
      }
      return fieldHtml(label, inner, path, '');
    }
    if (field.type === 'integer') {
      const dyn = resolveIntegerMax(ctx, field, schema);
      let max = typeof field.max === 'number' ? field.max : null;
      if (dyn.max !== null && dyn.max !== undefined) max = (max === null) ? dyn.max : Math.min(max, dyn.max);
      const min = typeof field.min === 'number' ? field.min : 0;
      const curVal = params[field.key];
      const val = (curVal === undefined || curVal === null) ? (field.default !== undefined && field.default !== null ? field.default : '') : curVal;
      const hintParts = [];
      if (field.hint) hintParts.push(U.esc(field.hint));
      hintParts.push('范围 ' + min + ' ~ ' + (max !== null ? max : '∞'));
      if (field.default !== undefined && field.default !== null) hintParts.push('默认 ' + U.esc(String(field.default)));
      if (dyn.hint) hintParts.push(U.esc(dyn.hint));
      const msg = FD.store.getError(path);
      const inner = '<div class="inline-ctl"><input type="number" data-int-param="' + U.esc(field.key) + '" min="' + min + '"' + (max !== null ? ' max="' + max + '"' : '') + ' step="1" value="' + U.esc(String(val === null ? '' : val)) + '">' +
        (field.default !== undefined && field.default !== null ? '<button type="button" class="btn btn-ghost btn-sm" data-act="param-int-default" data-key="' + U.esc(field.key) + '">恢复默认</button>' : '') + '</div>';
      return '<div class="field ' + (msg ? 'has-error' : '') + '" data-error-path="' + U.esc(path) + '" data-int-field="' + U.esc(field.key) + '">' +
        '<label class="field-label">' + label + '</label>' + inner +
        '<div class="field-hint" data-int-hint="' + U.esc(field.key) + '">' + hintParts.join(' · ') + '</div>' +
        '<div class="field-error"' + (msg ? '' : ' hidden') + '>' + (msg ? U.esc(msg) : '') + '</div></div>';
    }
    if (field.type === 'roster') {
      const msg = FD.store.getError(path);
      return '<div class="field ' + (msg ? 'has-error' : '') + '" data-error-path="' + U.esc(path) + '" data-roster-field="' + U.esc(field.key) + '">' +
        '<label class="field-label">' + label + '</label>' +
        '<div data-roster-body="' + U.esc(field.key) + '">' + rosterBodyHtml(field, ctx, schema) + '</div>' +
        '<div class="field-error"' + (msg ? '' : ' hidden') + '>' + (msg ? U.esc(msg) : '') + '</div></div>';
    }
    return '';
  }

  /* ================= 菜单与按钮区 ================= */
  function renderMenuGrid() {
    if (!els.menuGrid || !draft()) return;
    const d = draft();
    const menu = d.menu;
    const rows = menu.rows, cols = menu.cols, cap = rows * cols;
    const buttons = menu.buttons || [];
    const s = ui();
    els.menuGrid.style.gridTemplateColumns = 'repeat(' + cols + ', minmax(0, 1fr))';
    els.menuGrid.style.gridTemplateRows = 'repeat(' + rows + ', minmax(0, 1fr))';
    els.menuGrid.style.aspectRatio = String(menu.width) + ' / ' + String(menu.height);
    let html = '';
    for (let r = 0; r < rows; r++) {
      for (let c = 0; c < cols; c++) {
        const idx = r * cols + c;
        const btn = idx < cap ? buttons[idx] : null;
        if (btn) {
          const sel = s.selectedButtonId === btn.id;
          const isInert = !btn.action || btn.action.type === 'none' || !String(btn.label || '').trim();
          html += '<button type="button" class="menu-cell filled' + (sel ? ' selected' : '') + (isInert ? ' is-inert' : '') + '" data-cell-btn="' + U.esc(btn.id) + '" title="' + U.esc(String(btn.label || '').trim() || '未命名按钮') + '">' +
            '<span class="cell-icon">' + iconHtmlForButton(btn, '') + '</span>' +
            '<span class="cell-label">' + U.esc(String(btn.label || '').trim() || '未命名') + '</span>' +
            (isInert ? '<span class="cell-flag">空动作</span>' : '') +
            '</button>';
        } else {
          const selEmpty = s.emptyCell && s.emptyCell.row === r && s.emptyCell.col === c;
          html += '<button type="button" class="menu-cell empty' + (selEmpty ? ' selected-empty' : '') + '" data-row="' + r + '" data-col="' + c + '" title="空白格，点击添加按钮"><span class="cell-plus">＋</span></button>';
        }
      }
    }
    els.menuGrid.innerHTML = html;
    if (els.menuSizeHint) els.menuSizeHint.textContent = menu.width + ' × ' + menu.height + ' px · ' + rows + ' 行 × ' + cols + ' 列';
    document.querySelectorAll('#colsSeg button').forEach(function (b) {
      b.classList.toggle('active', Number(b.getAttribute('data-cols')) === cols);
    });
    document.querySelectorAll('#rowsSeg button').forEach(function (b) {
      b.classList.toggle('active', Number(b.getAttribute('data-rows')) === rows);
    });
    syncStaticFieldError('menu.cols');
    syncStaticFieldError('menu.rows');
    renderOverflowButtons();
  }
  function syncStaticFieldError(path) {
    const wrapper = document.querySelector('#tab-buttons .menu-card .field[data-error-path="' + path + '"]');
    if (!wrapper) return;
    const msg = FD.store.getError(path);
    wrapper.classList.toggle('has-error', !!msg);
    let fe = wrapper.querySelector(':scope > .field-error');
    if (fe) { fe.textContent = msg || ''; fe.hidden = !msg; }
  }
  function renderOverflowButtons() {
    if (!els.overflowButtons || !draft()) return;
    const d = draft();
    const cap = d.menu.rows * d.menu.cols;
    const buttons = d.menu.buttons || [];
    const hidden = buttons.slice(cap);
    if (!hidden.length) { els.overflowButtons.innerHTML = ''; return; }
    const s = ui();
    els.overflowButtons.innerHTML = '<div class="overflow-title">已隐藏（超出当前网格容量）<span class="count">' + hidden.length + '</span></div>' +
      '<div class="overflow-list">' + hidden.map(function (btn, k) {
        const idx = cap + k;
        const sel = s.selectedButtonId === btn.id;
        const lbl = String(btn.label || '').trim() || '未命名按钮';
        return '<div class="overflow-item' + (sel ? ' selected' : '') + '" data-overflow-id="' + U.esc(btn.id) + '">' +
          '<span class="overflow-idx">' + (idx + 1) + '</span>' + iconHtmlForButton(btn, '') +
          '<span class="overflow-label">' + U.esc(lbl) + '</span>' +
          '<button type="button" class="btn btn-ghost btn-sm" data-overflow-edit="' + U.esc(btn.id) + '">编辑</button>' +
          '<button type="button" class="btn btn-danger btn-sm" data-overflow-delete="' + U.esc(btn.id) + '">删除</button>' +
          '</div>';
      }).join('') + '</div>';
  }

  function openAppFieldHtml(ctx, p) {
    const s = ui();
    const action = ctx.btn.action;
    const apps = s.apps;
    let inner;
    if (apps.status === 'loading' || apps.status === 'idle') {
      inner = '<div class="dropdown"><div class="dropdown-trigger disabled"><span class="dropdown-placeholder">正在加载应用列表…</span></div></div>';
    } else if (apps.status === 'error') {
      inner = '<div class="inline-error">加载应用列表失败：' + U.esc(apps.error || '未知错误') + ' <button type="button" class="btn btn-ghost btn-sm" data-act="reload-apps">重试</button></div>';
    } else {
      const list = apps.items || [];
      const cur = list.find(function (a) { return String(a.id).toLowerCase() === String(action.app_id || '').toLowerCase(); });
      const open = s.openDropdown === 'app';
      let trigger;
      if (cur) {
        trigger = iconWrapHtml(cur.icon_url, cur.name, 'sm') + '<span class="dropdown-value">' + U.esc(cur.name) + '</span>';
      } else if (action.app_id) {
        trigger = iconWrapHtml('', action.app_id, 'sm') + '<span class="dropdown-value">' + U.esc(action.app_id) + '</span><span class="tag warn">未找到该应用</span>';
      } else {
        trigger = '<span class="dropdown-placeholder">请选择要打开的应用</span>';
      }
      let menuHtml = '';
      if (open) {
        if (!list.length) menuHtml = '<div class="dropdown-menu"><div class="dropdown-empty">暂无可打开的应用</div></div>';
        else menuHtml = '<div class="dropdown-menu">' + list.map(function (a) {
          return '<button type="button" class="dropdown-item' + (cur && cur.id === a.id ? ' active' : '') + '" data-act="pick-open-app" data-app-id="' + U.esc(a.id) + '">' +
            iconWrapHtml(a.icon_url, a.name, 'sm') + '<span class="dropdown-item-name">' + U.esc(a.name) + '</span></button>';
        }).join('') + '</div>';
      }
      inner = '<div class="dropdown"><button type="button" class="dropdown-trigger" data-act="toggle-dropdown" data-dd="app">' + trigger + '<span class="dropdown-caret">▾</span></button>' + menuHtml + '</div>';
    }
    return fieldHtml('打开应用', inner, p + '.action.app_id', '选择后将自动填入标签（应用名）并使用自动图标');
  }

  function shortcutFieldsHtml(ctx, p) {
    const s = ui();
    const action = ctx.btn.action;
    const out = [];
    const sc = s.shortcuts;
    if (sc.status === 'loading' || sc.status === 'idle') {
      out.push(fieldHtml('快捷操作应用', '<div class="dropdown"><div class="dropdown-trigger disabled"><span class="dropdown-placeholder">正在加载快捷操作…</span></div></div>', p + '.action.app_id', ''));
      return out.join('');
    }
    if (sc.status === 'error') {
      out.push(fieldHtml('快捷操作应用', '<div class="inline-error">加载快捷操作失败：' + U.esc(sc.error || '未知错误') + ' <button type="button" class="btn btn-ghost btn-sm" data-act="reload-shortcuts">重试</button></div>', p + '.action.app_id', ''));
      return out.join('');
    }
    const apps = shortcutApps();
    if (!apps.length) {
      out.push(fieldHtml('快捷操作应用', '<div class="inline-error">当前没有可用的快捷操作应用。 <button type="button" class="btn btn-ghost btn-sm" data-act="reload-shortcuts">刷新</button></div>', p + '.action.app_id', ''));
      return out.join('');
    }
    let cur = apps.find(function (a) { return String(a.app_id).toLowerCase() === String(action.app_id || '').toLowerCase(); });
    if (!cur && action.app_id) {
      cur = { app_id: action.app_id, app_name: action.app_id, shortcuts: [], alive: false, missing: true };
    }
    const open = s.openDropdown === 'sc-app';
    let trigger;
    if (cur) {
      const ic = autoAppIcon(cur);
      trigger = iconWrapHtml(ic.url, ic.text, 'sm') + '<span class="dropdown-value">' + U.esc(cur.app_name || cur.app_id) + '</span>' + (cur.alive ? '' : '<span class="tag warn">不可用</span>');
    } else {
      trigger = '<span class="dropdown-placeholder">请选择快捷操作所属应用</span>';
    }
    let menuHtml = '';
    if (open) {
      menuHtml = '<div class="dropdown-menu">' + apps.map(function (a) {
        const ic = autoAppIcon(a);
        const active = cur && String(cur.app_id).toLowerCase() === String(a.app_id).toLowerCase();
        return '<button type="button" class="dropdown-item' + (active ? ' active' : '') + '" data-act="pick-sc-app" data-app-id="' + U.esc(a.app_id) + '">' +
          iconWrapHtml(ic.url, ic.text, 'sm') + '<span class="dropdown-item-name">' + U.esc(a.app_name || a.app_id) + '</span>' + (a.alive ? '' : '<span class="tag warn">不可用</span>') + '</button>';
      }).join('') + '</div>';
    }
    out.push(fieldHtml('快捷操作应用', '<div class="dropdown"><button type="button" class="dropdown-trigger" data-act="toggle-dropdown" data-dd="sc-app">' + trigger + '<span class="dropdown-caret">▾</span></button>' + menuHtml + '</div>', p + '.action.app_id', '仅列出注册了快捷操作的应用；后端未运行时以“不可用”标记'));

    let curApp = apps.find(function (a) { return String(a.app_id).toLowerCase() === String(action.app_id || '').toLowerCase(); });
    let curSc = null;
    if (action.app_id) {
      const list = (curApp && curApp.shortcuts) || [];
      if (!curApp || !curApp.alive) {
        out.push(fieldHtml('快捷操作', '<div class="notice warn">该应用的后端服务当前未运行' + (curApp && curApp.error ? '（' + U.esc(curApp.error) + '）' : '') + '，暂无法加载快捷操作列表。' +
          (action.shortcut_id ? '已保留当前选择：<code>' + U.esc(action.shortcut_id) + '</code>' : '') +
          ' <button type="button" class="btn btn-ghost btn-sm" data-act="reload-shortcuts">刷新</button></div>', p + '.action.shortcut_id', ''));
      } else if (!list.length) {
        out.push(fieldHtml('快捷操作', '<div class="inline-error">该应用暂无可用的快捷操作。 <button type="button" class="btn btn-ghost btn-sm" data-act="reload-shortcuts">刷新</button></div>', p + '.action.shortcut_id', ''));
      } else {
        curSc = list.find(function (x) { return x.id === action.shortcut_id; }) || null;
        let opts = list.map(function (item) {
          const active = action.shortcut_id === item.id;
          return '<button type="button" class="sc-option' + (active ? ' active' : '') + '" data-act="pick-shortcut" data-shortcut-id="' + U.esc(item.id) + '">' +
            shortcutIconHtml(item, active ? ctx.btn.label : item.name, '') +
            '<span class="sc-option-body"><span class="sc-option-name">' + U.esc(item.name || item.id) + '</span>' +
            (item.description ? '<span class="sc-option-desc">' + U.esc(item.description) + '</span>' : '') + '</span>' +
            (active ? '<span class="tag accent">已选</span>' : '') + '</button>';
        }).join('');
        if (action.shortcut_id && !curSc) {
          opts = '<div class="notice warn">当前选择的快捷操作 <code>' + U.esc(action.shortcut_id) + '</code> 不在可用列表中，已保留原配置。</div>' + opts;
        }
        out.push(fieldHtml('快捷操作', '<div class="sc-list">' + opts + '</div>', p + '.action.shortcut_id', ''));
      }
      const schema = curSc && Array.isArray(curSc.params_schema) ? curSc.params_schema : [];
      if (curSc && schema.length) {
        out.push('<div class="params-section"><div class="section-label">快捷操作参数</div>' +
          schema.map(function (f) { return schemaFieldHtml(f, ctx, p, schema); }).join('') + '</div>');
      } else if (action.shortcut_id && !curSc && curApp && curApp.alive) {
        out.push('<div class="field"><div class="field-hint">快捷操作元数据暂不可用，已保留现有参数配置，保存时不会修改参数。</div></div>');
      }
    }
    return out.join('');
  }

  function elevateControlHtml(params, disabled, reason) {
    const checked = !!params.elevate && !disabled;
    const mode = params.elevate_mode === 'admin_autostart' ? 'admin_autostart' : 'instant';
    let html = '<label class="check-chip"' + (disabled ? ' style="opacity:.5;cursor:not-allowed"' : '') + '>' +
      '<input type="checkbox" data-elevate="1"' + (checked ? ' checked' : '') + (disabled ? ' disabled' : '') + '><span>以管理员权限运行</span></label>';
    if (disabled) {
      html += '<div class="field-hint" style="margin-top:8px">' + U.esc(reason || '当前目标不支持以管理员权限打开') + '</div>';
      return html;
    }
    if (!checked) {
      html += '<div class="field-hint" style="margin-top:8px">勾选后可选择提权方式，默认“即时提权”。</div>';
      return html;
    }
    html += '<div class="check-row" style="margin-top:8px"><span class="field-hint">提权方式</span><div class="segmented">' +
      [['instant', '即时提权'], ['admin_autostart', '管理员自启']].map(function (o) {
        return '<button type="button" class="' + (mode === o[0] ? 'active' : '') + '" data-act="set-elevate-mode" data-value="' + o[0] + '">' + o[1] + '</button>';
      }).join('') + '</div></div>';
    if (mode === 'admin_autostart') {
      html += '<div class="field-hint" style="margin-top:6px">需要设置中已开启“以管理员权限自启动”；切换到本项会自动申请 UAC 并尝试打开该开关。</div>';
    } else {
      html += '<div class="field-hint" style="margin-top:6px">本会话首次提权时申请一次 UAC，之后所有特权动作复用提权助手，不再弹窗。</div>';
    }
    return html;
  }

  function runFieldsHtml(ctx, p) {
    const params = ctx.btn.action.params || {};
    const pathValue = String(params.path || '');
    const network = isNetworkTarget(pathValue);
    const inner = '<div class="inline-ctl">' +
      '<input type="text" data-run-path="1" data-old-path="' + U.esc(pathValue) + '" placeholder="文件、文件夹或任意 URL" value="' + U.esc(pathValue) + '">' +
      '<button type="button" class="btn btn-ghost btn-sm" data-act="run-browse" data-kind="file">选择文件</button>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-act="run-browse" data-kind="folder">选择文件夹</button>' +
      '</div>';
    return fieldHtml('路径 / URL', inner, p + '.action.params.path', '支持本地文件、文件夹与任意 URL（含本机注册协议）；文件/文件夹保存时校验存在，URL 不校验') +
      fieldHtml('以管理员权限', elevateControlHtml(params, network, '常见网络协议 URL 不支持以管理员权限打开'), p + '.action.params.elevate', '');
  }

  function systemFieldsHtml(ctx, p) {
    const action = ctx.btn.action;
    const params = action.params || {};
    const sid = String(action.system_id || '');
    const out = [];
    let opts = '<option value="">请选择系统操作</option>';
    opts += SYSTEM_ACTION_LIST.map(function (item) {
      return '<option value="' + item.id + '"' + (sid === item.id ? ' selected' : '') + '>' + U.esc(item.label) + '</option>';
    }).join('');
    out.push(fieldHtml('系统操作', '<select data-sys-select="1">' + opts + '</select>', p + '.action.system_id', '切换系统操作会重置对应参数；标签为空时自动填入操作名'));
    const spec = SYSTEM_ACTION_MAP[sid];
    if (!spec) return out.join('');
    if (spec.kind === 'confirm') {
      out.push(fieldHtml('执行前二次确认',
        '<label class="check-chip"><input type="checkbox" data-sys-confirm="1"' + (params.confirm !== false ? ' checked' : '') + '><span>执行前弹出确认框</span></label>',
        p + '.action.params.confirm',
        '关闭后点击按钮将立即执行，不再弹出确认框；默认开启。'));
    } else if (spec.kind === 'command') {
      const example = sid === 'pwsh' ? '例如：Get-Process | Sort-Object CPU -Descending | Select-Object -First 10' : '例如：dir /b';
      out.push(fieldHtml('命令内容',
        '<textarea data-sys-command="1" rows="5" placeholder="' + U.esc(example) + '">' + U.esc(params.command || '') + '</textarea>',
        p + '.action.params.command',
        '支持多行脚本；默认隐藏窗口后台执行，失败或退出码非 0 时托盘通知。'));
      out.push(fieldHtml('工作目录（可选）',
        '<input type="text" data-sys-cwd="1" value="' + U.esc(params.cwd || '') + '" placeholder="留空使用 %USERPROFILE%">',
        p + '.action.params.cwd',
        '支持 %VAR% 环境变量；保存时若填写会校验目录存在。'));
      out.push(fieldHtml('显示窗口',
        '<label class="check-chip"><input type="checkbox" data-sys-show-window="1"' + (params.show_window ? ' checked' : '') + '><span>显示命令窗口（默认关闭）</span></label>',
        p + '.action.params.show_window',
        '勾选后显示终端窗口；退出码非 0 仍会托盘通知。'));
      out.push(fieldHtml('以管理员权限', elevateControlHtml(params, false, ''), p + '.action.params.elevate', ''));
    } else {
      if (sid === 'taskmgr') {
        out.push('<div class="notice">此操作无参数。任务管理器需要管理员权限：点击按钮时会通过提权助手申请（本会话首次提权弹一次 UAC，之后不再弹窗）。</div>');
      } else {
        out.push('<div class="notice">此操作无参数。</div>');
      }
    }
    return out.join('');
  }

  function renderButtonPanel() {
    const root = els.buttonPanel;
    if (!root || !draft()) return;
    const s = ui(), d = draft();
    const buttons = d.menu.buttons || [];
    const ctx = btnCtx();
    if (!ctx) {
      if (s.emptyCell) {
        const row = s.emptyCell.row, col = s.emptyCell.col;
        root.innerHTML = '<div class="card-head"><h2>空白格</h2></div>' +
          '<div class="empty-state"><div class="empty-plus">＋</div><div class="empty-title">第 ' + (row + 1) + ' 行 · 第 ' + (col + 1) + ' 列</div>' +
          '<p class="hint">该位置还没有按钮。新按钮会追加到按钮列表末尾，并自动落入首个空位。</p>' +
          '<button type="button" class="btn btn-primary" data-act="add-empty"><span class="btn-label">在此添加按钮</span></button></div>';
      } else {
        root.innerHTML = '<div class="card-head"><h2>按钮属性</h2></div>' +
          '<div class="empty-state"><div class="empty-plus">◉</div><div class="empty-title">未选择按钮</div>' +
          '<p class="hint">点击左侧网格中的按钮进行编辑，或点击空白格添加新按钮。</p></div>';
      }
      return;
    }
    const idx = ctx.idx, btn = ctx.btn;
    if (!btn.action || typeof btn.action !== 'object') btn.action = { type: 'none', app_id: '', shortcut_id: '', system_id: '', params: {}, template_id: defaultTemplateId() };
    const action = btn.action;
    if (typeof action.system_id !== 'string') action.system_id = '';
    if (!action.params || typeof action.params !== 'object' || Array.isArray(action.params)) action.params = {};
    if (!action.template_id) action.template_id = defaultTemplateId();
    if (!btn.icon || typeof btn.icon !== 'object') btn.icon = { mode: 'auto', asset: null };
    const icon = btn.icon;
    if (icon.mode !== 'custom') icon.mode = 'auto';
    const rows = d.menu.rows, cols = d.menu.cols, cap = rows * cols;
    const hidden = idx >= cap;
    const p = 'menu.buttons.' + idx;
    const row = Math.floor(idx / cols) + 1, col = (idx % cols) + 1;

    const html = [];
    html.push('<div class="card-head panel-head">' +
      '<div><h2>按钮属性</h2><div class="panel-sub">第 ' + (idx + 1) + ' 个按钮 · ' + (hidden ? '已隐藏（超出网格容量）' : ('第 ' + row + ' 行第 ' + col + ' 列')) + '</div></div>' +
      '<div class="panel-head-actions">' +
        '<button type="button" class="btn btn-ghost btn-sm" data-act="move-up"' + (idx === 0 ? ' disabled' : '') + '>上移</button>' +
        '<button type="button" class="btn btn-ghost btn-sm" data-act="move-down"' + (idx === buttons.length - 1 ? ' disabled' : '') + '>下移</button>' +
        '<button type="button" class="btn btn-danger btn-sm" data-act="delete-btn">删除</button>' +
      '</div></div>');
    if (hidden) {
      html.push('<div class="notice warn">当前网格为 ' + rows + ' 行 × ' + cols + ' 列（最多显示 ' + cap + ' 个按钮），该按钮超出容量，不会显示在菜单中，但会保留在配置里。</div>');
    }
    html.push(fieldHtml('动作类型',
      '<div class="segmented">' + [['none', '空'], ['open_app', '打开应用'], ['shortcut', '快捷操作'], ['run', '打开文件'], ['system', '系统操作']].map(function (o) {
        return '<button type="button" class="' + (action.type === o[0] ? 'active' : '') + '" data-act="set-action-type" data-value="' + o[0] + '">' + o[1] + '</button>';
      }).join('') + '</div>', p + '.action.type', ''));

    if (action.type === 'open_app') {
      html.push(openAppFieldHtml(ctx, p));
    } else if (action.type === 'shortcut') {
      html.push(shortcutFieldsHtml(ctx, p));
    } else if (action.type === 'run') {
      html.push(runFieldsHtml(ctx, p));
    } else if (action.type === 'system') {
      html.push(systemFieldsHtml(ctx, p));
    }

    if (action.type !== 'run' && action.type !== 'system') {
      const tplList = d.reveal_templates || [];
      const tplExists = tplList.some(function (t) { return t.id === action.template_id; });
      let tplOptions = '';
      if (!tplExists) tplOptions += '<option value="' + U.esc(action.template_id || '') + '" selected>（模板不存在：' + U.esc(action.template_id || '未选择') + '）</option>';
      tplOptions += tplList.map(function (t) {
        return '<option value="' + U.esc(t.id) + '"' + (action.template_id === t.id ? ' selected' : '') + '>' + U.esc(t.name || t.id) + '</option>';
      }).join('');
      html.push(fieldHtml('展示窗模板', '<select data-btn-template="1">' + tplOptions + '</select>', p + '.action.template_id', '动作执行成功后，结果将使用该模板显示'));
    }

    const labelLen = String(btn.label || '').length;
    html.push(fieldHtml('标签 <span class="label-count" data-label-count="1">' + labelLen + '/20</span>',
      '<input type="text" data-btn-label="1" maxlength="20" placeholder="' + (action.type === 'none' ? '例如：打开应用' : '选择后自动填入，可修改') + '" value="' + U.esc(btn.label || '') + '">',
      p + '.label', '显示在按钮下方，最多 20 个字符'));

    let iconPreview;
    if (icon.mode === 'custom') {
      iconPreview = iconWrapHtml(icon.asset ? FD.api.assetUrl(icon.asset) : '', btn.label || '图', 'lg');
    } else {
      iconPreview = iconHtmlForButton(btn, 'lg');
    }
    const autoDesc = action.type === 'open_app' ? '自动图标：显示所选应用的图标'
      : (action.type === 'shortcut' ? '自动图标：显示快捷操作的后端图标，否则显示标签首字圆形徽标'
        : (action.type === 'run' ? '自动图标：显示文件/文件夹在资源管理器中的图标，URL 回退通用文件图标'
          : (action.type === 'system' ? '自动图标：使用内置 SVG 图标，可自定义图片'
            : '自动图标：显示标签首字圆形徽标')));
    html.push(fieldHtml('图标',
      '<div class="icon-editor"><div class="icon-preview-box" data-icon-preview="1">' + iconPreview + '</div>' +
      '<div class="icon-editor-main"><div class="segmented">' +
        '<button type="button" class="' + (icon.mode !== 'custom' ? 'active' : '') + '" data-act="icon-mode" data-value="auto">自动</button>' +
        '<button type="button" class="' + (icon.mode === 'custom' ? 'active' : '') + '" data-act="icon-mode" data-value="custom">自定义图片</button>' +
      '</div>' +
      (icon.mode === 'custom'
        ? '<div class="inline-ctl" style="margin-top:8px"><button type="button" class="btn btn-ghost btn-sm' + (s.iconUploadBusy ? ' loading' : '') + '" data-act="upload-icon"' + (s.iconUploadBusy ? ' disabled' : '') + '><span class="spinner"></span><span class="btn-label">' + (icon.asset ? '更换图标' : '上传图标') + '</span></button><span class="field-hint">PNG / JPG / WebP</span></div>'
        : '<div class="field-hint" style="margin-top:8px">' + autoDesc + '</div>') +
      '</div></div>', p + '.icon.asset', ''));

    root.innerHTML = html.join('');
    afterPanelRender();
  }

  function afterPanelRender() {
    const ctx = btnCtx();
    if (!ctx) return;
    const action = ctx.btn.action;
    if (!action || action.type !== 'shortcut') return;
    const schema = getSchemaForButton(ctx.btn);
    if (!schema) return;
    schema.forEach(function (f) {
      if (f.type !== 'roster') return;
      const source = rosterSourceForField(ctx, f, schema);
      if (!source) return;
      ensureRosterLoaded(action.app_id, source, false);
    });
  }

  function refreshRosterDom() {
    const ctx = btnCtx();
    if (!ctx || !els.buttonPanel) return;
    const schema = getSchemaForButton(ctx.btn) || [];
    els.buttonPanel.querySelectorAll('[data-roster-body]').forEach(function (body) {
      const key = body.getAttribute('data-roster-body');
      const f = schema.find(function (x) { return x.key === key; });
      if (!f) return;
      body.innerHTML = rosterBodyHtml(f, ctx, schema);
      const path = 'menu.buttons.' + ctx.idx + '.params.' + key;
      updateFieldErrorDom(path);
    });
    refreshIntegerDom(ctx);
  }
  function refreshIntegerDom(ctx) {
    const schema = getSchemaForButton(ctx.btn) || [];
    if (!els.buttonPanel) return;
    schema.forEach(function (f) {
      if (f.type !== 'integer') return;
      const field = els.buttonPanel.querySelector('[data-int-field="' + f.key + '"]');
      if (!field) return;
      const input = field.querySelector('[data-int-param]');
      const hintEl = field.querySelector('[data-int-hint]');
      const dyn = resolveIntegerMax(ctx, f, schema);
      let max = typeof f.max === 'number' ? f.max : null;
      if (dyn.max !== null && dyn.max !== undefined) max = (max === null) ? dyn.max : Math.min(max, dyn.max);
      const min = typeof f.min === 'number' ? f.min : 0;
      if (input) {
        if (max !== null) input.max = String(max); else input.removeAttribute('max');
      }
      const parts = [];
      if (f.hint) parts.push(f.hint);
      parts.push('范围 ' + min + ' ~ ' + (max !== null ? max : '∞'));
      if (f.default !== undefined && f.default !== null) parts.push('默认 ' + f.default);
      if (dyn.hint) parts.push(dyn.hint);
      if (hintEl) hintEl.textContent = parts.join(' · ');
    });
  }

  function updateGridCellLabel(btnId, label) {
    if (!els.menuGrid) return;
    const cell = els.menuGrid.querySelector('[data-cell-btn="' + String(btnId).replace(/["\\]/g, '\\$&') + '"]');
    const txt = String(label || '').trim() || '未命名';
    if (cell) {
      const lbl = cell.querySelector('.cell-label');
      if (lbl) lbl.textContent = txt;
      cell.title = txt;
      const btn = (draft().menu.buttons || []).find(function (b) { return b.id === btnId; });
      const inert = !String(label || '').trim() || !btn || !btn.action || btn.action.type === 'none';
      cell.classList.toggle('is-inert', inert);
      const flag = cell.querySelector('.cell-flag');
      if (flag) flag.hidden = !inert;
    }
    if (els.overflowButtons) {
      const item = els.overflowButtons.querySelector('[data-overflow-id="' + String(btnId).replace(/["\\]/g, '\\$&') + '"] .overflow-label');
      if (item) item.textContent = txt;
    }
  }

  function renderMenuSection() {
    if (!draft()) return;
    renderMenuGrid();
    renderOverflowButtons();
    renderButtonPanel();
  }

  function clearButtonErrors() {
    FD.store.clearErrorsByPrefix('menu.buttons.');
  }
  function addButtonFromEmpty() {
    const d = draft(), buttons = d.menu.buttons || (d.menu.buttons = []);
    if (buttons.length >= 25) { FD.toast('按钮数量已达上限（25 个）', 'err'); return; }
    let n = 1;
    const names = {};
    buttons.forEach(function (b) { names[String(b.label || '').trim()] = true; });
    while (names['按钮 ' + n]) n++;
    const btn = {
      id: U.uuid(),
      action: { type: 'none', app_id: '', shortcut_id: '', system_id: '', params: {}, template_id: defaultTemplateId() },
      label: ('按钮 ' + n).slice(0, 20),
      icon: { mode: 'auto', asset: null }
    };
    buttons.push(btn);
    ui().selectedButtonId = btn.id;
    ui().emptyCell = null;
    FD.store.touch('button-add');
    renderMenuSection();
  }
  function moveButton(idx, delta) {
    const buttons = draft().menu.buttons || [];
    const ni = idx + delta;
    if (idx < 0 || ni < 0 || ni >= buttons.length) return;
    const removed = buttons.splice(idx, 1)[0];
    buttons.splice(ni, 0, removed);
    ui().selectedButtonId = removed.id;
    clearButtonErrors();
    FD.store.touch('button-reorder');
    renderMenuSection();
  }
  function deleteButton(idx) {
    const buttons = draft().menu.buttons || [];
    if (idx < 0 || idx >= buttons.length) return;
    const removed = buttons[idx];
    buttons.splice(idx, 1);
    const next = buttons[idx] || buttons[idx - 1] || null;
    ui().selectedButtonId = next ? next.id : null;
    ui().emptyCell = null;
    ui().openDropdown = null;
    clearButtonErrors();
    FD.store.touch('button-delete');
    renderMenuSection();
    FD.toast('已删除按钮「' + (String(removed.label || '').trim() || '未命名按钮') + '」（保存后生效）', 'info');
  }
  function changeActionType(idx, type) {
    const buttons = draft().menu.buttons || [];
    const btn = buttons[idx];
    if (!btn) return;
    if (['none', 'open_app', 'shortcut', 'run', 'system'].indexOf(type) < 0) return;
    const old = btn.action || {};
    if (old.type === type) return;
    btn.action = {
      type: type, app_id: '', shortcut_id: '', system_id: '',
      params: defaultActionParams(type),
      template_id: old.template_id && (draft().reveal_templates || []).some(function (t) { return t.id === old.template_id; }) ? old.template_id : defaultTemplateId()
    };
    btn.icon = { mode: 'auto', asset: null };
    btn.label = type === 'none' ? '按钮' : '';
    ui().openDropdown = null;
    clearButtonErrors();
    FD.store.touch('button-action');
    renderMenuSection();
  }

  function selectSystemAction(idx, systemId) {
    const buttons = draft().menu.buttons || [];
    const btn = buttons[idx];
    if (!btn) return;
    const oldSid = String(btn.action.system_id || '');
    if (oldSid === systemId) return;
    const oldParams = btn.action.params || {};
    btn.action.system_id = systemId;
    if ((oldSid === 'pwsh' || oldSid === 'cmd') && (systemId === 'pwsh' || systemId === 'cmd')) {
      btn.action.params = Object.assign({}, defaultSystemParams(systemId), {
        command: oldParams.command || '',
        cwd: oldParams.cwd || '',
        show_window: !!oldParams.show_window,
        elevate: !!oldParams.elevate,
        elevate_mode: oldParams.elevate_mode === 'admin_autostart' ? 'admin_autostart' : 'instant'
      });
    } else {
      btn.action.params = defaultSystemParams(systemId);
    }
    const oldLabel = systemActionLabel(oldSid);
    if (shouldAutoLabel(btn.label, oldLabel)) btn.label = (systemActionLabel(systemId) || '').slice(0, 20);
    clearButtonErrors();
    FD.store.touch('button-system');
    renderMenuSection();
  }

  async function pickRunTarget(idx, kind) {
    const res = kind === 'folder' ? await FD.api.pickFolder() : await FD.api.pickFile();
    if (!res.ok || !res.data || res.data.ok === false) {
      const msg = res.error || (res.data && res.data.error) || '打开选择框失败';
      FD.toast(msg, 'err');
      return;
    }
    const chosen = res.data.path ? String(res.data.path) : '';
    if (!chosen) return;
    const ctx = btnCtx();
    if (!ctx || ctx.idx !== idx) return;
    const btn = ctx.btn;
    const params = btn.action.params = btn.action.params || {};
    const oldAuto = autoRunLabel(params.path || '');
    params.path = chosen;
    if (isNetworkTarget(chosen)) { params.elevate = false; params.elevate_mode = 'instant'; }
    if (shouldAutoLabel(btn.label, oldAuto)) btn.label = autoRunLabel(chosen).slice(0, 20);
    clearButtonErrors();
    FD.store.touch('button-run-path');
    renderMenuSection();
  }

  async function setElevateMode(idx, mode) {
    if (elevateModeBusy) return;
    const ctx = btnCtx();
    if (!ctx || ctx.idx !== idx) return;
    const btn = ctx.btn;
    const params = btn.action.params = btn.action.params || {};
    const value = mode === 'admin_autostart' ? 'admin_autostart' : 'instant';
    if (params.elevate_mode === value) return;
    if (value === 'admin_autostart') {
      elevateModeBusy = true;
      FD.toast('正在申请管理员权限并开启“以管理员权限自启动”…', 'info');
      let res;
      try {
        res = await FD.api.enableAdminAutostart(true);
      } catch (e) {
        res = { ok: false, error: '请求失败' };
      }
      elevateModeBusy = false;
      if (!res.ok || !res.data || res.data.ok === false) {
        const msg = res.error || (res.data && res.data.error) || '已取消';
        FD.toast('未开启管理员自启：' + msg, 'err');
        return;
      }
      FD.toast('已开启“以管理员权限自启动”', 'ok');
      const ctx2 = btnCtx();
      if (!ctx2 || ctx2.idx !== idx) return;
    }
    const ctx3 = btnCtx();
    if (!ctx3 || ctx3.idx !== idx) return;
    const params3 = ctx3.btn.action.params = ctx3.btn.action.params || {};
    params3.elevate_mode = value;
    clearBtnError('menu.buttons.' + idx + '.params.elevate_mode');
    FD.store.touch('button-elevate-mode');
    renderButtonPanel();
  }
  function selectOpenApp(idx, appId) {
    const btn = (draft().menu.buttons || [])[idx];
    if (!btn) return;
    const app = (ui().apps.items || []).find(function (a) { return String(a.id) === String(appId); });
    if (!app) return;
    btn.action.app_id = app.id;
    btn.label = String(app.name || app.id).slice(0, 20);
    btn.icon = { mode: 'auto', asset: null };
    ui().openDropdown = null;
    clearButtonErrors();
    FD.store.touch('button-app');
    renderMenuSection();
  }
  function selectShortcutApp(idx, appId) {
    const buttons = draft().menu.buttons || [];
    const btn = buttons[idx];
    if (!btn) return;
    const app = shortcutApps().find(function (a) { return String(a.app_id).toLowerCase() === String(appId).toLowerCase(); });
    const realId = app ? app.app_id : appId;
    if (btn.action.app_id === realId) { ui().openDropdown = null; renderButtonPanel(); return; }
    btn.action.app_id = realId;
    btn.action.shortcut_id = '';
    btn.action.params = {};
    btn.label = '';
    btn.icon = { mode: 'auto', asset: null };
    ui().openDropdown = null;
    clearButtonErrors();
    FD.store.touch('button-sc-app');
    renderMenuSection();
  }
  function selectShortcut(idx, shortcutId) {
    const btn = (draft().menu.buttons || [])[idx];
    if (!btn) return;
    const sc = findShortcut(btn.action.app_id, shortcutId);
    if (!sc) return;
    btn.action.shortcut_id = sc.id;
    const params = {};
    (Array.isArray(sc.params_schema) ? sc.params_schema : []).forEach(function (f) {
      if (f.default !== undefined) params[f.key] = f.default;
      else if (f.type === 'enum' && Array.isArray(f.options) && f.options.length) params[f.key] = f.options[0].value;
      else if (f.type === 'integer') params[f.key] = '';
      else if (f.type === 'roster') params[f.key] = '';
      else params[f.key] = '';
    });
    btn.action.params = params;
    btn.label = String(sc.name || sc.id).slice(0, 20);
    clearButtonErrors();
    FD.store.touch('button-shortcut');
    renderMenuSection();
  }
  function onParamEnum(idx, key, value) {
    const ctx = btnCtx();
    if (!ctx || ctx.idx !== idx) return;
    const btn = ctx.btn;
    const schema = getSchemaForButton(btn);
    const params = btn.action.params = btn.action.params || {};
    let normalizedValue = value;
    if (schema) {
      const field = schema.find(function (f) { return f.key === key; });
      if (!field) return;
      if (field.type === 'enum') {
        const opt = (field.options || []).find(function (o) { return String(o.value) === String(value); });
        if (!opt) return;
        normalizedValue = opt.value;
      }
    }
    if (String(params[key]) === String(normalizedValue)) return;
    params[key] = normalizedValue;
    value = normalizedValue;
    if (schema) {
      schema.forEach(function (f) {
        if (f.type === 'roster' && f.sourceKey === key) {
          params[f.key] = '';
          delete ui().rosterCache[rosterKey(btn.action.app_id, value)];
        }
      });
    }
    clearBtnError('menu.buttons.' + idx + '.params.' + key);
    FD.store.touch('button-param');
    renderButtonPanel();
  }
  async function onOpenAccount(btnEl) {
    if (btnEl) { btnEl.disabled = true; btnEl.classList.add('loading'); }
    const res = await FD.api.openAccount();
    if (btnEl && btnEl.isConnected) {
      btnEl.disabled = false;
      btnEl.classList.remove('loading');
    }
    if (res.ok && res.data && res.data.ok !== false) {
      FD.toast('已打开账户中心，完成登录后请点击「刷新」', 'ok');
    } else {
      FD.toast('打开账户中心失败：' + (res.error || (res.data && res.data.error) || '请稍后重试'), 'err');
    }
  }
  async function handleIconUpload(file) {
    const btnId = pendingIconBtnId;
    pendingIconBtnId = null;
    if (!btnId) return;
    if (!/\.(png|jpe?g|webp)$/i.test(file.name || '')) { FD.toast('图标仅支持 PNG / JPG / JPEG / WEBP', 'err'); return; }
    if (file.size > 20 * 1024 * 1024) { FD.toast('图标大小不能超过 20MB', 'err'); return; }
    ui().iconUploadBusy = true;
    renderButtonPanel();
    const res = await FD.api.uploadAsset('icon', file);
    ui().iconUploadBusy = false;
    const buttons = draft().menu.buttons || [];
    const idx = buttons.findIndex(function (b) { return b.id === btnId; });
    if (res.ok && res.data && res.data.ok === true && res.data.asset) {
      if (idx >= 0) {
        buttons[idx].icon = { mode: 'custom', asset: res.data.asset };
        clearBtnError('menu.buttons.' + idx + '.icon.asset');
        FD.store.touch('button-icon');
      }
      renderMenuSection();
    } else {
      renderButtonPanel();
      FD.toast('上传图标失败：' + (res.error || (res.data && res.data.error) || '请稍后重试'), 'err');
    }
  }

  /* ================= 按钮面板事件（委托） ================= */
  function onButtonPanelClick(e) {
    const target = e.target.closest && e.target.closest('[data-act]');
    if (!target || !els.buttonPanel.contains(target)) return;
    const act = target.getAttribute('data-act');
    const ctx = btnCtx();
    const idx = ctx ? ctx.idx : -1;
    const btn = ctx ? ctx.btn : null;
    switch (act) {
      case 'add-empty': addButtonFromEmpty(); break;
      case 'move-up': if (ctx) moveButton(idx, -1); break;
      case 'move-down': if (ctx) moveButton(idx, 1); break;
      case 'delete-btn': if (ctx) deleteButton(idx); break;
      case 'set-action-type': if (ctx) changeActionType(idx, target.getAttribute('data-value')); break;
      case 'toggle-dropdown': {
        const dd = target.getAttribute('data-dd');
        ui().openDropdown = ui().openDropdown === dd ? null : dd;
        renderButtonPanel();
        break;
      }
      case 'pick-open-app': if (ctx) selectOpenApp(idx, target.getAttribute('data-app-id')); break;
      case 'pick-sc-app': if (ctx) selectShortcutApp(idx, target.getAttribute('data-app-id')); break;
      case 'pick-shortcut': if (ctx) selectShortcut(idx, target.getAttribute('data-shortcut-id')); break;
      case 'reload-apps': loadApps(); break;
      case 'reload-shortcuts': loadShortcuts(); break;
      case 'param-enum': if (ctx) onParamEnum(idx, target.getAttribute('data-key'), target.getAttribute('data-value')); break;
      case 'param-int-default': {
        if (!ctx) break;
        const key = target.getAttribute('data-key');
        const schema = getSchemaForButton(btn) || [];
        const f = schema.find(function (x) { return x.key === key; });
        if (!f) break;
        btn.action.params = btn.action.params || {};
        btn.action.params[key] = f.default !== undefined ? f.default : '';
        clearBtnError('menu.buttons.' + idx + '.params.' + key);
        FD.store.touch('button-param');
        renderButtonPanel();
        break;
      }
      case 'reload-rosters': {
        const source = target.getAttribute('data-source');
        if (btn && btn.action.app_id && source) loadRosters(btn.action.app_id, source);
        break;
      }
      case 'open-account': onOpenAccount(target); break;
      case 'icon-mode': {
        if (!ctx) break;
        const mode = target.getAttribute('data-value') === 'custom' ? 'custom' : 'auto';
        if (btn.icon.mode === mode) break;
        btn.icon = { mode: mode, asset: null };
        clearBtnError('menu.buttons.' + idx + '.icon.asset');
        FD.store.touch('button-icon-mode');
        renderButtonPanel();
        renderMenuGrid();
        break;
      }
      case 'upload-icon': {
        if (!ctx) break;
        pendingIconBtnId = btn.id;
        els.btnIconFile.value = '';
        els.btnIconFile.click();
        break;
      }
      case 'run-browse': {
        if (!ctx) break;
        pickRunTarget(idx, target.getAttribute('data-kind') === 'folder' ? 'folder' : 'file');
        break;
      }
      case 'set-elevate-mode': {
        if (!ctx) break;
        setElevateMode(idx, target.getAttribute('data-value'));
        break;
      }
      default: break;
    }
  }
  function onButtonPanelInput(e) {
    const target = e.target;
    if (!target || !target.matches) return;
    const ctx = btnCtx();
    if (!ctx) return;
    const idx = ctx.idx, btn = ctx.btn;
    const fieldEl = target.closest ? target.closest('.field') : null;
    if (target.matches('[data-int-param]')) {
      const key = target.getAttribute('data-int-param');
      const schema = getSchemaForButton(btn) || [];
      const f = schema.find(function (x) { return x.key === key; });
      if (!f) return;
      const path = 'menu.buttons.' + idx + '.params.' + key;
      btn.action.params = btn.action.params || {};
      const raw = target.value.trim();
      if (raw === '' || !isFinite(Number(raw))) {
        markField(fieldEl, raw === '' ? '请输入' + (f.label || key) : '请输入整数');
        return;
      }
      const v = Number(raw);
      if (Math.floor(v) !== v) { markField(fieldEl, '请输入整数'); return; }
      const dyn = resolveIntegerMax(ctx, f, schema);
      let max = typeof f.max === 'number' ? f.max : null;
      if (dyn.max !== null && dyn.max !== undefined) max = (max === null) ? dyn.max : Math.min(max, dyn.max);
      const min = typeof f.min === 'number' ? f.min : 0;
      if (v < min) { markField(fieldEl, '不能小于 ' + min); return; }
      if (max !== null && v > max) { markField(fieldEl, '不能超过 ' + max); return; }
      unmarkField(fieldEl);
      btn.action.params[key] = v;
      FD.store.clearError(path);
      FD.store.touch('button-param');
      if (f.max_from) refreshIntegerDom(ctx);
      return;
    }
    if (target.matches('[data-run-path]')) {
      const params = btn.action.params = btn.action.params || {};
      params.path = target.value;
      const network = isNetworkTarget(target.value);
      if (network) {
        params.elevate = false;
        params.elevate_mode = 'instant';
        const cb = els.buttonPanel.querySelector('[data-elevate]');
        if (cb) { cb.checked = false; cb.disabled = true; }
      } else {
        const cb = els.buttonPanel.querySelector('[data-elevate]');
        if (cb) cb.disabled = false;
      }
      FD.store.clearError('menu.buttons.' + idx + '.action.params.path');
      unmarkField(fieldEl);
      FD.store.touch('button-run-path');
      return;
    }
    if (target.matches('[data-sys-command]')) {
      const params = btn.action.params = btn.action.params || {};
      params.command = target.value;
      FD.store.clearError('menu.buttons.' + idx + '.action.params.command');
      unmarkField(fieldEl);
      FD.store.touch('button-command');
      return;
    }
    if (target.matches('[data-sys-cwd]')) {
      const params = btn.action.params = btn.action.params || {};
      params.cwd = target.value;
      FD.store.clearError('menu.buttons.' + idx + '.action.params.cwd');
      unmarkField(fieldEl);
      FD.store.touch('button-cwd');
      return;
    }
    if (target.matches('[data-btn-label]')) {
      btn.label = target.value;
      const path = 'menu.buttons.' + idx + '.label';
      const trimmed = target.value.trim();
      if (trimmed.length >= 1 && trimmed.length <= 20) { unmarkField(fieldEl); FD.store.clearError(path); }
      else if (trimmed.length === 0) { markField(fieldEl, '请输入按钮标签'); }
      const counter = els.buttonPanel.querySelector('[data-label-count]');
      if (counter) counter.textContent = target.value.length + '/20';
      updateGridCellLabel(btn.id, target.value);
      const prev = els.buttonPanel.querySelector('[data-icon-preview]');
      if (prev) {
        prev.innerHTML = btn.icon && btn.icon.mode === 'custom'
          ? iconWrapHtml(btn.icon.asset ? FD.api.assetUrl(btn.icon.asset) : '', btn.label || '图', 'lg')
          : iconHtmlForButton(btn, 'lg');
      }
      FD.store.touch('button-label');
    }
  }
  function onButtonPanelChange(e) {
    const target = e.target;
    if (!target || !target.matches) return;
    const ctx = btnCtx();
    if (!ctx) return;
    const idx = ctx.idx, btn = ctx.btn;
    if (target.matches('[data-int-param]')) {
      const key = target.getAttribute('data-int-param');
      const schema = getSchemaForButton(btn) || [];
      const f = schema.find(function (x) { return x.key === key; });
      if (!f) return;
      const fieldEl = target.closest('.field');
      const dyn = resolveIntegerMax(ctx, f, schema);
      let max = typeof f.max === 'number' ? f.max : null;
      if (dyn.max !== null && dyn.max !== undefined) max = (max === null) ? dyn.max : Math.min(max, dyn.max);
      const min = typeof f.min === 'number' ? f.min : 0;
      btn.action.params = btn.action.params || {};
      let v = Number(target.value);
      if (target.value.trim() === '' || !isFinite(v)) {
        if (f.default !== undefined && f.default !== null && f.required) v = f.default;
        else v = '';
      }
      if (v !== '') {
        v = Math.round(v);
        v = U.clamp(v, min, max !== null ? max : 999999);
        btn.action.params[key] = v;
        target.value = String(v);
        unmarkField(fieldEl);
        FD.store.clearError('menu.buttons.' + idx + '.params.' + key);
      } else {
        btn.action.params[key] = '';
        if (f.required) markField(fieldEl, '请输入' + (f.label || key));
      }
      FD.store.touch('button-param');
      if (f.max_from) refreshIntegerDom(ctx);
      return;
    }
    if (target.matches('[data-run-path]')) {
      const params = btn.action.params = btn.action.params || {};
      const oldPath = target.getAttribute('data-old-path') || '';
      const oldAuto = autoRunLabel(oldPath);
      const value = target.value;
      params.path = value;
      if (isNetworkTarget(value)) {
        params.elevate = false;
        params.elevate_mode = 'instant';
      }
      if (shouldAutoLabel(btn.label, oldAuto)) {
        const newLabel = autoRunLabel(value).slice(0, 20);
        btn.label = newLabel;
        const labelInput = els.buttonPanel.querySelector('[data-btn-label]');
        if (labelInput) labelInput.value = newLabel;
        const counter = els.buttonPanel.querySelector('[data-label-count]');
        if (counter) counter.textContent = newLabel.length + '/20';
        updateGridCellLabel(btn.id, newLabel);
      }
      target.setAttribute('data-old-path', value);
      FD.store.clearError('menu.buttons.' + idx + '.action.params.path');
      const fieldEl = target.closest('.field');
      if (fieldEl) unmarkField(fieldEl);
      FD.store.touch('button-run-path');
      return;
    }
    if (target.matches('[data-sys-select]')) {
      selectSystemAction(idx, target.value);
      return;
    }
    if (target.matches('[data-sys-confirm]')) {
      const params = btn.action.params = btn.action.params || {};
      params.confirm = !!target.checked;
      FD.store.clearError('menu.buttons.' + idx + '.action.params.confirm');
      FD.store.touch('button-confirm');
      return;
    }
    if (target.matches('[data-sys-show-window]')) {
      const params = btn.action.params = btn.action.params || {};
      params.show_window = !!target.checked;
      FD.store.clearError('menu.buttons.' + idx + '.action.params.show_window');
      FD.store.touch('button-show-window');
      return;
    }
    if (target.matches('[data-elevate]')) {
      const params = btn.action.params = btn.action.params || {};
      if (target.checked) {
        params.elevate = true;
        params.elevate_mode = 'instant';
      } else {
        params.elevate = false;
        params.elevate_mode = 'instant';
      }
      FD.store.clearError('menu.buttons.' + idx + '.action.params.elevate');
      FD.store.touch('button-elevate');
      renderButtonPanel();
      return;
    }
    if (target.matches('[data-param-enum]')) {
      onParamEnum(idx, target.getAttribute('data-param-enum'), target.value);
      return;
    }
    if (target.matches('[data-roster-select]')) {
      const key = target.getAttribute('data-roster-select');
      const source = target.getAttribute('data-source');
      const cache = ui().rosterCache[rosterKey(btn.action.app_id, source)];
      const lists = (cache && cache.lists) || [];
      btn.action.params = btn.action.params || {};
      if (target.value === '' || target.value === '__stale__') {
        btn.action.params[key] = '';
      } else {
        const li = Number(target.value);
        const item = lists[li];
        btn.action.params[key] = item ? item.id : '';
      }
      FD.store.clearError('menu.buttons.' + idx + '.params.' + key);
      FD.store.touch('button-param');
      refreshIntegerDom(ctx);
      updateFieldErrorDom('menu.buttons.' + idx + '.params.' + key);
      return;
    }
    if (target.matches('[data-btn-template]')) {
      btn.action.template_id = target.value;
      FD.store.clearError('menu.buttons.' + idx + '.action.template_id');
      FD.store.touch('button-template');
      updateFieldErrorDom('menu.buttons.' + idx + '.action.template_id');
      return;
    }
    if (target.matches('[data-btn-label]')) {
      const trimmed = String(btn.label || '').trim();
      const fieldEl = target.closest('.field');
      if (trimmed.length === 0) markField(fieldEl, '请输入按钮标签');
      else unmarkField(fieldEl);
    }
  }

  /* ================= 外观区 ================= */
  function syncAppearanceInputs() {
    if (!draft()) return;
    const d = draft();
    const ball = d.ball || {};
    const menu = d.menu || {};
    const bg = d.background || {};
    if (els.enabledSwitch) els.enabledSwitch.checked = !!d.enabled;
    if (els.ballDiameterRange) els.ballDiameterRange.value = String(ball.diameter);
    if (els.ballDiameterNum) els.ballDiameterNum.value = String(ball.diameter);
    if (els.menuWidthNum) els.menuWidthNum.value = String(menu.width);
    if (els.menuHeightNum) els.menuHeightNum.value = String(menu.height);
    if (els.bgColorHex) els.bgColorHex.value = typeof bg.color === 'string' ? bg.color : '';
    if (els.bgColorPicker) els.bgColorPicker.value = U.pickerHex(bg.color, '#1e90ff');
    const contentColor = typeof ball.content_color === 'string' ? ball.content_color : '#FFFFFF';
    if (els.ballContentColorHex) els.ballContentColorHex.value = contentColor;
    if (els.ballContentColorPicker) els.ballContentColorPicker.value = U.pickerHex(contentColor, '#ffffff');
    const pct = Math.round((Number(bg.opacity) || 0) * 100);
    if (els.bgOpacityRange) els.bgOpacityRange.value = String(pct);
    if (els.bgOpacityNum) els.bgOpacityNum.value = String(pct);
  }
  function syncAppearanceErrors() {
    const scope = document.querySelectorAll('#tab-appearance .field[data-error-path]');
    scope.forEach(function (wrapper) {
      const path = wrapper.getAttribute('data-error-path');
      const msg = FD.store.getError(path);
      wrapper.classList.toggle('has-error', !!msg);
      let fe = wrapper.querySelector(':scope > .field-error');
      if (msg) {
        if (!fe) { fe = document.createElement('div'); fe.className = 'field-error'; wrapper.appendChild(fe); }
        fe.textContent = msg;
        fe.hidden = false;
      } else if (fe) {
        fe.textContent = '';
        fe.hidden = true;
      }
    });
    syncStaticFieldError('menu.cols');
    syncStaticFieldError('menu.rows');
  }
  function afterAppearanceGeometryChange() {
    syncAppearanceInputs();
    FD.bgEditor.refresh();
    if (els.menuGrid) renderMenuGrid();
  }
  function bindAppearance() {
    els.enabledSwitch.addEventListener('change', function () {
      draft().enabled = !!els.enabledSwitch.checked;
      FD.store.clearError('enabled');
      FD.store.touch('appearance-enabled');
    });

    // 球直径
    function setDiameter(v) {
      v = U.clamp(Math.round(v), 48, 120);
      if (draft().ball.diameter === v) return;
      draft().ball.diameter = v;
      FD.store.clearError('ball.diameter');
      FD.store.touch('appearance-diameter');
      afterAppearanceGeometryChange();
    }
    els.ballDiameterRange.addEventListener('input', function () {
      setDiameter(Number(els.ballDiameterRange.value));
    });
    els.ballDiameterNum.addEventListener('input', function () {
      const raw = els.ballDiameterNum.value.trim();
      if (raw === '' || !isFinite(Number(raw))) return;
      const v = Number(raw);
      if (Math.floor(v) !== v) return;
      if (v < 48 || v > 120) { markField(els.ballDiameterNum.closest('.field'), '球直径需在 48–120 之间'); return; }
      unmarkField(els.ballDiameterNum.closest('.field'));
      if (draft().ball.diameter === v) { els.ballDiameterRange.value = String(v); return; }
      draft().ball.diameter = v;
      FD.store.clearError('ball.diameter');
      FD.store.touch('appearance-diameter');
      els.ballDiameterRange.value = String(v);
      FD.bgEditor.refresh();
    });
    els.ballDiameterNum.addEventListener('change', function () {
      let v = Number(els.ballDiameterNum.value);
      if (!isFinite(v)) v = draft().ball.diameter;
      v = U.clamp(Math.round(v), 48, 120);
      els.ballDiameterNum.value = String(v);
      unmarkField(els.ballDiameterNum.closest('.field'));
      setDiameter(v);
    });

    // 菜单宽 / 高
    function bindMenuSize(input, key, min, max, label) {
      input.addEventListener('input', function () {
        const raw = input.value.trim();
        const field = input.closest('.field');
        if (raw === '' || !isFinite(Number(raw))) return;
        const v = Number(raw);
        if (Math.floor(v) !== v) { markField(field, label + '需为整数'); return; }
        if (v < min || v > max) { markField(field, '范围 ' + min + '–' + max + ' px'); return; }
        unmarkField(field);
        if (draft().menu[key] === v) return;
        draft().menu[key] = v;
        FD.store.clearError('menu.' + key);
        FD.store.touch('appearance-menu-size');
        FD.bgEditor.refresh();
        renderMenuGrid();
      });
      input.addEventListener('change', function () {
        let v = Number(input.value);
        if (!isFinite(v)) v = draft().menu[key];
        v = U.clamp(Math.round(v), min, max);
        input.value = String(v);
        unmarkField(input.closest('.field'));
        if (draft().menu[key] !== v) {
          draft().menu[key] = v;
          FD.store.clearError('menu.' + key);
          FD.store.touch('appearance-menu-size');
          FD.bgEditor.refresh();
          renderMenuGrid();
        }
      });
    }
    bindMenuSize(els.menuWidthNum, 'width', 120, 480, '菜单宽度');
    bindMenuSize(els.menuHeightNum, 'height', 48, 480, '菜单高度');

    // 背景颜色
    els.bgColorPicker.addEventListener('input', function () {
      const hex = String(els.bgColorPicker.value || '').toUpperCase();
      if (!U.isHexColor(hex)) return;
      draft().background.color = hex;
      els.bgColorHex.value = hex;
      unmarkField(els.bgColorHex.closest('.field'));
      FD.store.clearError('background.color');
      FD.store.touch('appearance-color');
      FD.bgEditor.refresh();
    });
    els.bgColorHex.addEventListener('input', function () {
      const raw = els.bgColorHex.value.trim();
      const field = els.bgColorHex.closest('.field');
      draft().background.color = raw;
      if (U.isHexColor(raw)) {
        unmarkField(field);
        FD.store.clearError('background.color');
        els.bgColorPicker.value = U.pickerHex(raw, '#1e90ff');
      } else {
        markField(field, '格式： #RRGGBB 或 #RRGGBBAA');
      }
      FD.store.touch('appearance-color');
      FD.bgEditor.refresh();
    });
    els.bgColorHex.addEventListener('change', function () {
      const raw = els.bgColorHex.value.trim();
      const field = els.bgColorHex.closest('.field');
      if (U.isHexColor(raw)) {
        const up = raw.toUpperCase();
        els.bgColorHex.value = up;
        draft().background.color = up;
        els.bgColorPicker.value = U.pickerHex(up, '#1e90ff');
        unmarkField(field);
        FD.store.clearError('background.color');
        FD.store.touch('appearance-color');
        FD.bgEditor.refresh();
      }
    });

    // 悬浮球内部图案颜色
    els.ballContentColorPicker.addEventListener('input', function () {
      const hex = String(els.ballContentColorPicker.value || '').toUpperCase();
      if (!U.isHexColor(hex)) return;
      draft().ball.content_color = hex;
      els.ballContentColorHex.value = hex;
      unmarkField(els.ballContentColorHex.closest('.field'));
      FD.store.clearError('ball.content_color');
      FD.store.touch('appearance-content-color');
    });
    els.ballContentColorHex.addEventListener('input', function () {
      const raw = els.ballContentColorHex.value.trim();
      const field = els.ballContentColorHex.closest('.field');
      draft().ball.content_color = raw;
      if (U.isHexColor(raw)) {
        unmarkField(field);
        FD.store.clearError('ball.content_color');
        els.ballContentColorPicker.value = U.pickerHex(raw, '#ffffff');
      } else {
        markField(field, '格式： #RRGGBB 或 #RRGGBBAA');
      }
      FD.store.touch('appearance-content-color');
    });
    els.ballContentColorHex.addEventListener('change', function () {
      const raw = els.ballContentColorHex.value.trim();
      const field = els.ballContentColorHex.closest('.field');
      if (!U.isHexColor(raw)) {
        markField(field, '格式： #RRGGBB 或 #RRGGBBAA');
        return;
      }
      const up = raw.toUpperCase();
      els.ballContentColorHex.value = up;
      draft().ball.content_color = up;
      els.ballContentColorPicker.value = U.pickerHex(up, '#ffffff');
      unmarkField(field);
      FD.store.clearError('ball.content_color');
      FD.store.touch('appearance-content-color');
    });

    // 背景不透明度
    function setOpacityPct(pct) {
      pct = U.clamp(Math.round(pct), 0, 100);
      const val = U.round(pct / 100, 2);
      if (draft().background.opacity === val) return;
      draft().background.opacity = val;
      FD.store.clearError('background.opacity');
      FD.store.touch('appearance-opacity');
      els.bgOpacityRange.value = String(pct);
      FD.bgEditor.refresh();
    }
    els.bgOpacityRange.addEventListener('input', function () {
      const pct = U.clamp(Math.round(Number(els.bgOpacityRange.value) || 0), 0, 100);
      els.bgOpacityNum.value = String(pct);
      setOpacityPct(pct);
    });
    els.bgOpacityNum.addEventListener('input', function () {
      const raw = els.bgOpacityNum.value.trim();
      const field = els.bgOpacityNum.closest('.field');
      if (raw === '' || !isFinite(Number(raw))) return;
      const v = Number(raw);
      if (Math.floor(v) !== v || v < 0 || v > 100) { markField(field, '范围 0–100'); return; }
      unmarkField(field);
      setOpacityPct(v);
    });
    els.bgOpacityNum.addEventListener('change', function () {
      let v = Number(els.bgOpacityNum.value);
      if (!isFinite(v)) v = Math.round((Number(draft().background.opacity) || 0) * 100);
      v = U.clamp(Math.round(v), 0, 100);
      els.bgOpacityNum.value = String(v);
      unmarkField(els.bgOpacityNum.closest('.field'));
      setOpacityPct(v);
    });
  }

  /* ================= 错误展示 / 定位 ================= */
  function tabForPath(path) {
    const p = U.normPath(path);
    if (!p) return ui().activeTab;
    if (p.indexOf('menu.buttons') === 0 || p === 'menu.rows' || p === 'menu.cols' || p.indexOf('menu.rows.') === 0 || p.indexOf('menu.cols.') === 0) return 'buttons';
    if (p.indexOf('reveal_templates') === 0 || p.indexOf('fonts') === 0) return 'templates';
    return 'appearance';
  }
  function locateButtonError(path) {
    const p = U.normPath(path);
    const m = /^menu\.buttons\.(\d+)/.exec(p);
    if (!m) return;
    const idx = Number(m[1]);
    const buttons = (draft().menu && draft().menu.buttons) || [];
    if (buttons[idx]) {
      ui().selectedButtonId = buttons[idx].id;
      ui().emptyCell = null;
      ui().openDropdown = null;
    }
  }
  function scrollToField(path) {
    if (!path) return;
    setTimeout(function () {
      let el = document.querySelector('[data-error-path="' + String(path).replace(/["\\]/g, '\\$&') + '"]');
      if (!el) {
        const all = Array.prototype.slice.call(document.querySelectorAll('[data-error-path]'));
        el = all.find(function (c) {
          const cp = c.getAttribute('data-error-path');
          return path.indexOf(cp + '.') === 0 || cp.indexOf(path + '.') === 0;
        }) || null;
      }
      if (!el) return;
      try { el.scrollIntoView({ block: 'center', behavior: 'smooth' }); } catch (e) { el.scrollIntoView(); }
      el.classList.add('flash-error');
      setTimeout(function () { el.classList.remove('flash-error'); }, 1600);
      const input = el.querySelector('input:not([type="hidden"]), select, textarea');
      if (input) { try { input.focus({ preventScroll: true }); } catch (e) { /* ignore */ } }
    }, 80);
  }
  function renderErrorBanner() {
    const el = els.errorBanner;
    if (!el) return;
    const list = ui().errorList || [];
    if (!list.length) {
      el.hidden = true;
      el.innerHTML = '';
      return;
    }
    el.hidden = false;
    el.innerHTML = '<div class="error-banner-head"><strong>发现 ' + list.length + ' 个需要修正的问题</strong>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-banner-act="clear">清除提示</button></div>' +
      '<ul>' + list.map(function (e) {
        return '<li>' + (e.path ? '<code>' + U.esc(e.path) + '</code>' : '') + U.esc(e.message || '') + '</li>';
      }).join('') + '</ul>';
  }
  function presentErrors(errors, toastText) {
    FD.store.setErrors(errors || []);
    const first = (errors && errors[0]) || null;
    if (first && first.path) {
      const tab = tabForPath(first.path);
      if (ui().activeTab !== tab) {
        activateTab(tab);
      } else if (tab === 'buttons') {
        ensureButtonData();
      } else if (tab === 'templates') {
        FD.templates.onShow();
      }
      if (tab === 'buttons') locateButtonError(first.path);
      if (tab === 'templates') FD.templates.locateError(first.path);
    }
    renderAll();
    renderErrorBanner();
    updateSaveBar();
    renderErrorBanner();
    if (first && first.path) scrollToField(U.normPath(first.path));
    if (toastText) FD.toast(toastText, 'err');
  }
  function onErrorsChanged() {
    renderErrorBanner();
    syncAppearanceErrors();
  }

  /* ================= 顶部状态 / 保存栏 ================= */
  function updateSaveBar() {
    const s = ui();
    const loading = s.loading;
    const saving = !!s.saving;
    const dirty = !loading && !s.loadError && FD.store.isDirty();
    const left = els.savebarLeft;
    if (left) {
      left.classList.toggle('dirty', dirty && !saving);
      left.classList.toggle('busy', saving);
    }
    let statusText;
    if (loading) statusText = '正在加载配置…';
    else if (s.loadError) statusText = '配置加载失败';
    else if (saving) statusText = '正在保存并应用…';
    else if (dirty) statusText = '有未保存的更改';
    else statusText = '所有更改已保存';
    if (els.saveStatus) els.saveStatus.textContent = statusText;
    if (els.saveNote) {
      els.saveNote.textContent = (!loading && !s.loadError && !saving) ? (dirty ? '保存后立即应用到悬浮球' : '') : '';
    }
    if (els.saveBtn) {
      const disabled = loading || !!s.loadError || saving || !dirty;
      els.saveBtn.disabled = disabled;
      els.saveBtn.classList.toggle('loading', saving);
    }
    if (els.saveBtnLabel) els.saveBtnLabel.textContent = saving ? '保存中…' : '保存并应用';
    if (els.resetBtn) els.resetBtn.disabled = loading || !!s.loadError || saving || !dirty;
    const pill = els.topStatus;
    if (pill) {
      pill.className = 'status-pill';
      if (loading) { pill.textContent = '正在加载…'; }
      else if (s.loadError) { pill.classList.add('err'); pill.textContent = '加载失败'; }
      else if (saving) { pill.classList.add('dirty'); pill.textContent = '保存中…'; }
      else if (dirty) { pill.classList.add('dirty'); pill.textContent = '有未保存的更改'; }
      else { pill.classList.add('ok'); pill.textContent = '已与悬浮球同步'; }
    }
  }

  /* ================= 保存 / 重置 / 加载 ================= */
  function validateCtx() {
    return {
      findShortcut: findShortcut,
      getRosterListCount: getRosterListCount
    };
  }
  async function onSave() {
    const s = ui();
    if (s.saving || s.loading || s.loadError || !draft()) return;
    const errors = FD.validateConfig(draft(), validateCtx());
    if (errors.length) {
      presentErrors(errors, '保存失败：请先修正表单中的错误');
      return;
    }
    FD.store.clearAllErrors();
    s.saving = true;
    s.openDropdown = null;
    updateSaveBar();
    const res = await FD.api.putConfig(draft());
    s.saving = false;
    if (res.ok && res.data && res.data.ok === true && res.data.config) {
      FD.store.applySaved(res.data.config);
      FD.bgEditor.resetAll();
      FD.templates.resetAll();
      renderAll();
      updateSaveBar();
      FD.toast('已保存并应用', 'ok');
      const d = draft();
      const cap = d.menu.rows * d.menu.cols;
      const total = (d.menu.buttons || []).length;
      if (total > cap) FD.toast('有 ' + (total - cap) + ' 个按钮超出网格容量，已隐藏', 'info');
      // 后台刷新字体 / 应用 / 快捷操作数据（不阻塞）
      refreshSecondaryData();
      return;
    }
    const errs = (res.data && Array.isArray(res.data.errors) && res.data.errors.length)
      ? res.data.errors
      : [{ path: (res.data && res.data.path) || '', message: (res.data && res.data.error) || res.error || '保存失败，请稍后重试' }];
    s.openDropdown = null;
    presentErrors(errs, '保存失败：' + (errs[0].message || '请检查表单'));
  }
  async function refreshSecondaryData() {
    const s = ui();
    try {
      if (s.apps.status === 'ok') loadApps();
      if (s.shortcuts.status === 'ok') loadShortcuts();
      if (s.fonts.status === 'ok') {
        const res = await FD.api.getFonts();
        if (res.ok && res.data && res.data.ok !== false) {
          s.fonts.system = Array.isArray(res.data.system) ? res.data.system.slice() : [];
          s.fonts.imported = Array.isArray(res.data.imported) ? res.data.imported.slice() : [];
          FD.templates.refresh();
        }
      }
    } catch (e) { /* ignore */ }
  }
  function onReset() {
    const s = ui();
    if (s.loading || s.loadError || s.saving || !FD.store.baseline) return;
    FD.store.resetToBaseline();
    s.openDropdown = null;
    s.iconUploadBusy = false;
    renderAll();
    FD.bgEditor.resetAll();
    FD.templates.resetAll();
    syncAppearanceInputs();
    renderErrorBanner();
    updateSaveBar();
    FD.toast('已重置为已保存的配置', 'ok');
  }
  async function boot() {
    const s = ui();
    s.loading = true;
    s.loadError = '';
    if (els.loadingState) els.loadingState.hidden = false;
    if (els.loadError) els.loadError.hidden = true;
    if (els.editorRoot) els.editorRoot.hidden = true;
    updateSaveBar();
    const res = await FD.api.getConfig();
    if (res.ok && res.data && res.data.ok !== false && res.data.config && typeof res.data.config === 'object') {
      FD.store.init(res.data.config);
      if (els.loadingState) els.loadingState.hidden = true;
      if (els.editorRoot) els.editorRoot.hidden = false;
      renderAll();
      FD.bgEditor.refresh();
      renderMenuSection();
      FD.templates.refresh();
      updateSaveBar();
      activateTab(ui().activeTab, true);
      return;
    }
    s.loading = false;
    s.loadError = (res.data && (res.data.error || res.data.message)) || res.error || '加载配置失败';
    if (els.loadingState) els.loadingState.hidden = true;
    if (els.loadError) els.loadError.hidden = false;
    if (els.loadErrorMsg) els.loadErrorMsg.textContent = s.loadError;
    if (els.editorRoot) els.editorRoot.hidden = true;
    updateSaveBar();
  }

  /* ================= 渲染总控 / 标签页 ================= */
  function renderAll() {
    if (!draft()) { updateSaveBar(); return; }
    syncAppearanceInputs();
    syncAppearanceErrors();
    FD.bgEditor.refresh();
    renderMenuSection();
    FD.templates.refresh();
    renderErrorBanner();
    updateSaveBar();
  }
  function activateTab(tab, silent) {
    const tabs = ['appearance', 'buttons', 'templates'];
    if (tabs.indexOf(tab) < 0) tab = 'appearance';
    ui().activeTab = tab;
    document.querySelectorAll('.tab-btn').forEach(function (b) {
      b.classList.toggle('active', b.getAttribute('data-tab') === tab);
    });
    document.querySelectorAll('.tab-panel').forEach(function (p) {
      p.classList.toggle('active', p.id === 'tab-' + tab);
    });
    if (draft()) {
      if (tab === 'buttons') ensureButtonData();
      if (tab === 'templates') FD.templates.onShow();
    }
    if (!silent && els.main) { try { els.main.scrollTop = 0; } catch (e) { /* ignore */ } }
  }
  function switchTab(tab) {
    if (ui().activeTab === tab) return;
    activateTab(tab);
    if (draft()) {
      renderAll();
      if (tab === 'templates') FD.templates.refresh();
    }
  }
  function bindShell() {
    document.querySelectorAll('.tab-btn').forEach(function (btn) {
      btn.addEventListener('click', function () { switchTab(btn.getAttribute('data-tab')); });
    });
    els.saveBtn.addEventListener('click', onSave);
    els.resetBtn.addEventListener('click', onReset);
    els.loadRetryBtn.addEventListener('click', boot);
    els.btnIconFile.addEventListener('change', function () {
      const f = els.btnIconFile.files && els.btnIconFile.files[0];
      if (f) handleIconUpload(f);
    });
    els.errorBanner.addEventListener('click', function (e) {
      const b = e.target.closest('[data-banner-act="clear"]');
      if (!b) return;
      FD.store.clearAllErrors();
      renderAll();
      FD.templates.refresh();
    });
    // 菜单网格
    els.menuGrid.addEventListener('click', function (e) {
      const cell = e.target.closest('.menu-cell');
      if (!cell) return;
      const s = ui();
      if (cell.hasAttribute('data-cell-btn')) {
        s.selectedButtonId = cell.getAttribute('data-cell-btn');
        s.emptyCell = null;
        s.openDropdown = null;
        renderMenuGrid();
        renderButtonPanel();
      } else if (cell.hasAttribute('data-row')) {
        s.selectedButtonId = null;
        s.emptyCell = { row: Number(cell.getAttribute('data-row')), col: Number(cell.getAttribute('data-col')) };
        s.openDropdown = null;
        renderMenuGrid();
        renderButtonPanel();
      }
    });
    els.overflowButtons.addEventListener('click', function (e) {
      const del = e.target.closest('[data-overflow-delete]');
      const buttons = (draft().menu && draft().menu.buttons) || [];
      if (del) {
        const id = del.getAttribute('data-overflow-delete');
        const idx = buttons.findIndex(function (b) { return b.id === id; });
        if (idx >= 0) deleteButton(idx);
        return;
      }
      const edit = e.target.closest('[data-overflow-edit]');
      const item = e.target.closest('[data-overflow-id]');
      const id = edit ? edit.getAttribute('data-overflow-edit') : (item ? item.getAttribute('data-overflow-id') : null);
      if (id) {
        ui().selectedButtonId = id;
        ui().emptyCell = null;
        ui().openDropdown = null;
        renderMenuGrid();
        renderButtonPanel();
      }
    });
    els.colsSeg.addEventListener('click', function (e) {
      const b = e.target.closest('button[data-cols]');
      if (!b) return;
      const v = Number(b.getAttribute('data-cols'));
      if (draft().menu.cols === v) return;
      draft().menu.cols = v;
      FD.store.clearError('menu.cols');
      FD.store.touch('menu-cols');
      renderMenuGrid();
      renderButtonPanel();
    });
    els.rowsSeg.addEventListener('click', function (e) {
      const b = e.target.closest('button[data-rows]');
      if (!b) return;
      const v = Number(b.getAttribute('data-rows'));
      if (draft().menu.rows === v) return;
      draft().menu.rows = v;
      FD.store.clearError('menu.rows');
      FD.store.touch('menu-rows');
      renderMenuGrid();
      renderButtonPanel();
    });
    // 面板事件
    els.buttonPanel.addEventListener('click', onButtonPanelClick);
    els.buttonPanel.addEventListener('input', onButtonPanelInput);
    els.buttonPanel.addEventListener('change', onButtonPanelChange);
    // 下拉框外部点击关闭
    document.addEventListener('click', function (e) {
      const s = ui();
      if (!s.openDropdown) return;
      const t = e.target;
      if (!t || !t.isConnected) return;
      if (t.closest && t.closest('#buttonPanel .dropdown')) return;
      s.openDropdown = null;
      if (s.activeTab === 'buttons' && draft()) renderButtonPanel();
    });
    // 草稿脏状态
    FD.store.on('dirty', function () { updateSaveBar(); });
    FD.store.on('errors', function () { onErrorsChanged(); });
    // 离开提示
    window.addEventListener('beforeunload', function (e) {
      if (draft() && FD.store.isDirty()) {
        e.preventDefault();
        e.returnValue = '';
        return '';
      }
      return undefined;
    });
  }

  /* ================= 启动 ================= */
  function init() {
    els.topStatus = $('topStatus');
    els.loadingState = $('loadingState');
    els.loadError = $('loadError');
    els.loadErrorMsg = $('loadErrorMsg');
    els.loadRetryBtn = $('loadRetryBtn');
    els.editorRoot = $('editorRoot');
    els.errorBanner = $('errorBanner');
    els.main = $('main');
    els.savebarLeft = $('savebarLeft');
    els.saveStatus = $('saveStatus');
    els.saveNote = $('saveNote');
    els.resetBtn = $('resetBtn');
    els.saveBtn = $('saveBtn');
    els.saveBtnLabel = $('saveBtnLabel');
    // 外观
    els.enabledSwitch = $('enabledSwitch');
    els.ballDiameterRange = $('ballDiameterRange');
    els.ballDiameterNum = $('ballDiameterNum');
    els.menuWidthNum = $('menuWidthNum');
    els.menuHeightNum = $('menuHeightNum');
    els.bgColorPicker = $('bgColorPicker');
    els.bgColorHex = $('bgColorHex');
    els.ballContentColorPicker = $('ballContentColorPicker');
    els.ballContentColorHex = $('ballContentColorHex');
    els.bgOpacityRange = $('bgOpacityRange');
    els.bgOpacityNum = $('bgOpacityNum');
    // 按钮
    els.menuGrid = $('menuGrid');
    els.menuSizeHint = $('menuSizeHint');
    els.overflowButtons = $('overflowButtons');
    els.buttonPanel = $('buttonPanel');
    els.colsSeg = $('colsSeg');
    els.rowsSeg = $('rowsSeg');
    els.btnIconFile = $('btnIconFile');

    ui().iconUploadBusy = false;
    pendingIconBtnId = null;

    bindShell();
    bindAppearance();
    FD.bgEditor.mount($('bgEditorRoot'));
    FD.templates.init($('tab-templates'));
    boot();
  }

  let pendingIconBtnId = null;

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})();
