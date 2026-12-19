(function () {
  'use strict';
  window.__EASYCORE_DESKTOP_CONSOLE__ = true;

  if (window.__EC_CONSOLE_ADAPTER_INSTALLED__) return;
  window.__EC_CONSOLE_ADAPTER_INSTALLED__ = true;

  var LOCAL_ID_OFFSET = 900000000;
  var VIRTUAL_LIST_ID = 2147483647;
  var rawFetch = typeof window.fetch === 'function' ? window.fetch.bind(window) : null;

  // 合并列表接口配置：subpath -> 响应字段 / 卡片容器 / 类型
  var MERGE_MAP = {
    'lists': { listKey: 'lists', container: 'listsContainer', kind: 'lists' },
    'score/tables': { listKey: 'tables', container: 'scoreContainer', kind: 'score' },
    'counter/tasks': { listKey: 'tasks', container: 'counterContainer', kind: 'counter' },
    'tasks': { listKey: 'tasks', container: 'tasksContainer', kind: 'tasks' },
    'seat-charts': { listKey: 'seat_charts', container: 'seatsContainer', kind: 'seats' },
    'group-packages': { listKey: 'packages', container: 'groupPackagesContainer', kind: 'group' }
  };

  // 新建弹窗配置
  var MODALS = [
    {
      id: 'scoreCreateModal', kind: 'score', selectId: 'ecSaveSource_score',
      listSelect: 'scoreListSelect',
      isEdit: function (modal) { return /编辑/.test(getModalTitle(modal, 'scoreCreateTitle')); }
    },
    {
      id: 'seatCreateModal', kind: 'seats', selectId: 'ecSaveSource_seats',
      listSelect: 'seatListSelect',
      isEdit: function () { return false; }
    },
    {
      id: 'counterCreateModal', kind: 'counter', selectId: 'ecSaveSource_counter',
      listSelect: 'counterListSelect', listPrefix: 'list:',
      isEdit: function () { return false; }
    },
    {
      id: 'tasksFormModal', kind: 'tasks', selectId: 'ecSaveSource_tasks',
      listSelect: 'tasksListSelect', listPrefix: 'list:',
      isEdit: function (modal) { return /编辑/.test(getModalTitle(modal, 'tasksFormTitle')); }
    },
    {
      id: 'groupCreateModal', kind: 'group', selectId: 'ecSaveSource_group',
      listSelect: 'groupPackageListSelect',
      isEdit: function () { return false; }
    }
  ];
  var MODAL_BY_KIND = {};
  MODALS.forEach(function (cfg) { MODAL_BY_KIND[cfg.kind] = cfg; });

  // POST 集合接口 -> 类型（新建条目）
  var CREATE_ENDPOINTS = {
    'lists': 'list',
    'score/tables': 'score',
    'counter/tasks': 'counter',
    'tasks': 'tasks',
    'seat-charts': 'seats',
    'group-packages': 'group'
  };

  var cloudAvailable = true;
  var lastHealthAt = 0;
  var lastMergedAt = 0;
  var pendingListCreateSource = null;
  var editSources = { score: null, tasks: null };
  var bindContext = null;
  var mergeContextSource = null;
  var processTimer = null;

  var state = {
    listSources: new Map(),    // 名单 id -> 'local' | 'cloud'
    entitySources: new Map(),  // 实体 id -> 'local' | 'cloud'
    containerItems: {}         // 容器 id -> [{name, source}]
  };

  /* ==================== 工具函数 ==================== */

  function isSyntheticId(value) {
    if (value == null || value === '') return false;
    var s = String(value).trim();
    if (!/^\d+$/.test(s)) return false;
    var n = parseInt(s, 10);
    return n >= LOCAL_ID_OFFSET && n !== VIRTUAL_LIST_ID;
  }

  function sourceOfId(id) {
    if (id == null || id === '') return 'cloud';
    var key = String(id);
    if (state.entitySources.has(key)) return state.entitySources.get(key);
    if (state.listSources.has(key)) return state.listSources.get(key);
    if (isSyntheticId(key)) return 'local';
    return 'cloud';
  }

  function getModalTitle(modal, titleId) {
    if (titleId) {
      var el = document.getElementById(titleId);
      if (el) return (el.textContent || '').trim();
    }
    var h = modal ? modal.querySelector('.edit-names-title') : null;
    return h ? (h.textContent || '').trim() : '';
  }

  function resolveUrl(input) {
    try {
      if (typeof input === 'string') return input;
      if (input && typeof input.url === 'string') return input.url;
      return String(input || '');
    } catch (e) { return ''; }
  }

  function apiSubpath(url) {
    try {
      var u = new URL(url, window.location.href);
      if (u.origin !== window.location.origin) return null;
      var prefix = '/easycore/api/';
      if (u.pathname.indexOf(prefix) !== 0) return null;
      return u.pathname.slice(prefix.length).replace(/\/+$/, '');
    } catch (e) { return null; }
  }

  function cloneInit(init) {
    var out = {};
    for (var k in init) {
      if (Object.prototype.hasOwnProperty.call(init, k)) out[k] = init[k];
    }
    return out;
  }

  /* ==================== 云端可用性 ==================== */

  function checkHealth(force) {
    if (!rawFetch) return;
    var now = Date.now();
    if (!force && now - lastHealthAt < 8000) return;
    lastHealthAt = now;
    try {
      rawFetch('/health', { headers: { Accept: 'application/json' }, credentials: 'same-origin' })
        .then(function (res) { return res && res.ok ? res.json() : null; })
        .then(function (data) {
          if (!data || typeof data !== 'object') return;
          var now = Date.now();
          var next = null;
          if (data.cloud_link_connected === true) next = true;
          else if (typeof data.cloud_connected === 'boolean') next = data.cloud_connected;
          if (next === null) return;
          // 合并列表响应里的 _ec_cloud_unavailable 是权威结果；
          // /health 的 cloud_connected 可能滞后，刚拿到合并结果时不用 false 覆盖 true。
          if (next === false && cloudAvailable && now - lastMergedAt < 20000) return;
          if (next !== cloudAvailable) {
            cloudAvailable = next;
            scheduleProcess();
          }
        })
        .catch(function () { /* 忽略健康探测失败 */ });
    } catch (e) { /* 忽略 */ }
  }

  /* ==================== 合并响应摄入 ==================== */

  function ingestMerged(sub, data) {
    var cfg = MERGE_MAP[sub];
    if (!cfg || !data || typeof data !== 'object') return;
    if (typeof data._ec_cloud_unavailable === 'boolean') {
      var next = !data._ec_cloud_unavailable;
      lastMergedAt = Date.now();
      if (next !== cloudAvailable) {
        cloudAvailable = next;
      }
    }
    var rawItems = Array.isArray(data[cfg.listKey]) ? data[cfg.listKey] : [];
    var items = [];
    rawItems.forEach(function (item) {
      if (!item || typeof item !== 'object') return;
      var src = item._ec_source === 'local' || item._ec_source === 'cloud'
        ? item._ec_source
        : (isSyntheticId(item.id != null ? item.id : (item.package_id != null ? item.package_id : item.chart_id)) ? 'local' : 'cloud');
      items.push({ name: String(item.name || '').trim(), source: src });
      ['id', 'package_id', 'seat_chart_id', 'chart_id', 'group_id', 'task_id', 'table_id'].forEach(function (k) {
        if (item[k] != null && item[k] !== '') state.entitySources.set(String(item[k]), src);
      });
      if (cfg.kind === 'lists' && item.id != null) {
        state.listSources.set(String(item.id), src);
      }
    });
    state.containerItems[cfg.container] = items;
    scheduleProcess();
  }

  /* ==================== fetch 拦截 ==================== */

  function decideCreateSource(kind) {
    if (!cloudAvailable) return 'local';
    if (kind === 'list') {
      var pending = pendingListCreateSource;
      pendingListCreateSource = null;
      return pending === 'local' ? 'local' : 'cloud';
    }
    var cfg = MODAL_BY_KIND[kind];
    if (cfg) {
      var modal = document.getElementById(cfg.id);
      if (modal && modal.classList.contains('show')) {
        var isEdit = cfg.isEdit ? cfg.isEdit(modal) : false;
        if (isEdit) return 'cloud';
        var sel = modal.querySelector('#' + cfg.selectId);
        if (sel) return sel.value === 'local' ? 'local' : 'cloud';
      }
    }
    return 'cloud';
  }

  function installFetchWrapper() {
    if (!rawFetch || (typeof window.fetch === 'function' && window.fetch.__ecWrapped)) return;
    var wrapped = function (input, init) {
      init = init || {};
      var url = resolveUrl(input);
      var sub = apiSubpath(url);
      var method = String(init.method || (input && input.method) || 'GET').toUpperCase();
      var nextInit = init;
      if (sub) {
        if (method === 'POST' && Object.prototype.hasOwnProperty.call(CREATE_ENDPOINTS, sub)) {
          var kind = CREATE_ENDPOINTS[sub];
          var desired = decideCreateSource(kind);
          if (desired === 'local') {
            var headers;
            try {
              headers = new Headers(init.headers || (input && input.headers) || undefined);
            } catch (e) {
              headers = null;
            }
            if (headers) {
              headers.set('X-EC-Data-Source', 'local');
              nextInit = cloneInit(init);
              nextInit.headers = headers;
            }
          }
        }
      }
      var promise = rawFetch(input, nextInit);
      if (sub && method === 'GET' && Object.prototype.hasOwnProperty.call(MERGE_MAP, sub)) {
        promise = promise.then(function (res) {
          try {
            if (res && res.ok) {
              var copy = res.clone();
              copy.json().then(function (data) {
                try { ingestMerged(sub, data); } catch (e) { /* 忽略 */ }
              }).catch(function () { /* 忽略 */ });
            }
          } catch (e) { /* 忽略 */ }
          return res;
        });
      }
      return promise;
    };
    wrapped.__ecWrapped = true;
    window.fetch = wrapped;
  }

  /* ==================== 样式与静态 DOM ==================== */

  function injectStyle() {
    if (!document.head || document.getElementById('ec-adapter-style')) return;
    var style = document.createElement('style');
    style.id = 'ec-adapter-style';
    style.textContent = [
      '.ec-source-badge{display:inline-block;margin-left:8px;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:600;line-height:1.6;vertical-align:middle;white-space:nowrap;border:1px solid transparent;}',
      '.ec-source-badge.ec-source-local{color:#4ade80;background:rgba(74,222,128,.12);border-color:rgba(74,222,128,.35);}',
      '.ec-source-badge.ec-source-cloud{color:#7dd3fc;background:rgba(125,211,252,.12);border-color:rgba(125,211,252,.35);}',
      '.ec-save-source-row{margin-bottom:6px;}',
      '.ec-save-source-hint{font-size:12px;color:#94a3b8;margin-top:5px;line-height:1.5;}',
      '.ec-list-create-dialog .ec-field{margin-top:12px;}',
      '.ec-hidden-option{display:none !important;}',
      '.ec-return-home-hidden{display:none !important;}'
    ].join('\n');
    document.head.appendChild(style);
  }

  function rewriteLinks() {
    try {
      // 侧边栏「返回首页/返回主页」按钮直接隐藏
      document.querySelectorAll('.sidebar-footer a[href="/"], .sidebar-footer a[href="/easycore/"], .sidebar-nav a[href="/"], .sidebar-nav a[href="/easycore/"]').forEach(function (a) {
        a.classList.add('ec-return-home-hidden');
        a.style.display = 'none';
        a.setAttribute('aria-hidden', 'true');
      });
      document.querySelectorAll('.sidebar a, .sidebar-footer a').forEach(function (a) {
        var text = (a.textContent || '').replace(/\s+/g, '');
        if (text.indexOf('返回首页') !== -1 || text.indexOf('返回主页') !== -1) {
          a.classList.add('ec-return-home-hidden');
          a.style.display = 'none';
          a.setAttribute('aria-hidden', 'true');
        }
      });
      // 其余指向首页的链接改写回控制台，避免离开桌面端控制台
      document.querySelectorAll('a[href="/"], a[href="/easycore/"]').forEach(function (a) {
        if (a.classList.contains('ec-return-home-hidden')) return;
        if (a.closest && a.closest('.sidebar')) {
          a.classList.add('ec-return-home-hidden');
          a.style.display = 'none';
          return;
        }
        a.setAttribute('href', '/console');
      });
    } catch (e) { /* 忽略 */ }
  }

  /* ==================== 卡片来源标签 ==================== */

  function cardTitleText(titleEl) {
    if (!titleEl) return '';
    try {
      if (titleEl.firstChild && titleEl.firstChild.nodeType === 3) {
        return String(titleEl.firstChild.textContent || '').trim();
      }
      var clone = titleEl.cloneNode(true);
      clone.querySelectorAll('.owner-badge, .ec-source-badge').forEach(function (n) { n.remove(); });
      return String(clone.textContent || '').trim();
    } catch (e) { return ''; }
  }

  function tagCards() {
    try {
      Object.keys(MERGE_MAP).forEach(function (sub) {
        var cid = MERGE_MAP[sub].container;
        var container = document.getElementById(cid);
        if (!container) return;
        var cards = container.querySelectorAll('.list-card');
        if (!cards.length) return;
        var items = state.containerItems[cid] || [];
        var used = {};
        cards.forEach(function (card, idx) {
          if (card.dataset.ecSourceTagged === '1') return;
          var titleEl = card.querySelector('.list-card-title');
          var name = cardTitleText(titleEl);
          var rec = null;
          for (var i = 0; i < items.length; i++) {
            if (used[i]) continue;
            if (items[i].name === name) { rec = items[i]; used[i] = true; break; }
          }
          if (!rec && name && items.length === cards.length && items[idx] && !used[idx] && items[idx].name === name) {
            rec = items[idx]; used[idx] = true;
          }
          if (!rec) return;
          card.dataset.ecSourceTagged = '1';
          card.dataset.ecSource = rec.source;
          if (!titleEl) return;
          var old = titleEl.querySelector('.ec-source-badge');
          if (old) old.remove();
          var badge = document.createElement('span');
          badge.className = 'ec-source-badge ' + (rec.source === 'local' ? 'ec-source-local' : 'ec-source-cloud');
          badge.textContent = rec.source === 'local' ? '本地' : '云端';
          badge.title = rec.source === 'local' ? '数据保存在本地数据核' : '数据保存在云端';
          titleEl.appendChild(badge);
        });
      });
    } catch (e) { /* 忽略 */ }
  }

  /* ==================== 下拉过滤 ==================== */

  function setSelectValue(select, value) {
    if (!select) return;
    if (select.value === value) return;
    select.value = value;
    try {
      select.dispatchEvent(new Event('change', { bubbles: true }));
    } catch (e) { /* 忽略 */ }
  }

  function applyListFilter(select, ctxSource, opts) {
    if (!select) return;
    opts = opts || {};
    var prefix = opts.listPrefix || '';
    var options = Array.prototype.slice.call(select.options);
    var i, opt;
    for (i = 0; i < options.length; i++) {
      opt = options[i];
      if (opt.dataset && opt.dataset.ecTemp === '1') continue;
      var val = opt.value || '';
      var isList = false;
      var rawId = null;
      if (prefix) {
        if (val.indexOf(prefix) === 0) { isList = true; rawId = val.slice(prefix.length); }
      } else if (/^\d+$/.test(val)) {
        isList = true; rawId = val;
      }
      if (!isList || !rawId) continue;
      var src = sourceOfId(rawId);
      var allowed;
      if (opts.sameSourceOnly) {
        allowed = (src === ctxSource);
      } else {
        allowed = !(ctxSource === 'cloud' && src === 'local');
      }
      if (!cloudAvailable && src === 'cloud') allowed = false;
      if (!opt.dataset.ecOrigText) opt.dataset.ecOrigText = opt.textContent;
      var baseText = opt.dataset.ecOrigText;
      var newText = baseText;
      if (baseText.indexOf('（本地）') === -1 && baseText.indexOf('（云端）') === -1) {
        newText = baseText + (src === 'local' ? '（本地）' : '（云端）');
      }
      if (opt.textContent !== newText) opt.textContent = newText;
      if (opt.hidden !== !allowed) opt.hidden = !allowed;
      if (opt.disabled !== !allowed) opt.disabled = !allowed;
      if (opt.classList.contains('ec-hidden-option') === allowed) {
        opt.classList.toggle('ec-hidden-option', !allowed);
      }
    }

    var all = Array.prototype.slice.call(select.options);
    var tempOpt = null;
    for (i = 0; i < all.length; i++) {
      if (all[i].dataset && all[i].dataset.ecTemp === '1') { tempOpt = all[i]; break; }
    }
    var allowedOptions = all.filter(function (o) {
      return !(o.dataset && o.dataset.ecTemp === '1') && !o.hidden && !o.disabled;
    });

    if (allowedOptions.length > 0) {
      if (tempOpt) {
        var hadTempSelected = select.value === '' || !allowedOptions.some(function (o) { return o.value === select.value; });
        tempOpt.remove();
        if (hadTempSelected) setSelectValue(select, allowedOptions[0].value);
      }
      var selected = select.options[select.selectedIndex];
      if (!selected || selected.hidden || selected.disabled || (selected.dataset && selected.dataset.ecTemp === '1')) {
        setSelectValue(select, allowedOptions[0].value);
      }
    } else if (tempOpt) {
      var tempTextExisting = opts.tempText || '（当前没有可用名单）';
      if (select.value !== '') setSelectValue(select, '');
      if (tempOpt.textContent !== tempTextExisting) tempOpt.textContent = tempTextExisting;
    } else if (opts.allowEmptyFallback && options.length > 0) {
      tempOpt = document.createElement('option');
      tempOpt.value = '';
      tempOpt.textContent = opts.tempText || '（当前没有可用名单）';
      tempOpt.dataset.ecTemp = '1';
      select.appendChild(tempOpt);
      setSelectValue(select, '');
    }
  }

  function pickFirstValue(select) {
    if (!select) return '';
    for (var i = 0; i < select.options.length; i++) {
      var o = select.options[i];
      if (!o.hidden && !o.disabled && !(o.dataset && o.dataset.ecTemp === '1')) return o.value;
    }
    return '';
  }

  /* ==================== 新建弹窗：保存位置 ==================== */

  function ensureSaveSourceRow(modal, cfg) {
    var existing = modal.querySelector('#' + cfg.selectId);
    if (existing) return existing;
    var form = modal.querySelector('.seat-form-body');
    if (!form) return null;
    var row = document.createElement('div');
    row.className = 'ec-save-source-row';
    row.setAttribute('data-ec-save-row', cfg.kind);
    var label = document.createElement('label');
    label.className = 'seat-form-label';
    label.setAttribute('for', cfg.selectId);
    label.textContent = '保存位置';
    var select = document.createElement('select');
    select.id = cfg.selectId;
    select.className = 'dialog-input';
    var optCloud = document.createElement('option');
    optCloud.value = 'cloud';
    optCloud.textContent = '云端';
    var optLocal = document.createElement('option');
    optLocal.value = 'local';
    optLocal.textContent = '本地';
    select.appendChild(optCloud);
    select.appendChild(optLocal);
    select.value = cloudAvailable ? 'cloud' : 'local';
    var hint = document.createElement('div');
    hint.className = 'ec-save-source-hint';
    row.appendChild(label);
    row.appendChild(select);
    row.appendChild(hint);
    form.insertBefore(row, form.firstChild);
    select.addEventListener('change', function () {
      syncModal(cfg);
      scheduleProcess();
    });
    return select;
  }

  function syncScoreGroupSelect(source, isEdit) {
    var listSel = document.getElementById('scoreListSelect');
    var groupSel = document.getElementById('scoreGroupSelect');
    if (!groupSel) return;
    var listVal = listSel ? listSel.value : '';
    var listSrc = /^\d+$/.test(listVal) ? sourceOfId(listVal) : 'cloud';
    var options = Array.prototype.slice.call(groupSel.options);
    var allowedAny = false;
    options.forEach(function (opt) {
      var val = opt.value || '';
      if (!val) return; // 空值 = 不按小组分类，始终保留
      var parts = val.split(':');
      var gid = parts.length > 1 ? parts[1] : '';
      var gsrc = sourceOfId(gid);
      var allowed;
      if (source === 'cloud') {
        allowed = (gsrc === 'cloud') && (listSrc === 'cloud');
      } else {
        // 本地项目：本地名单只能绑本地小组包；选中云端名单（将快照）时暂不绑定小组包
        allowed = (listSrc === 'local' && gsrc === 'local');
      }
      if (!cloudAvailable && gsrc === 'cloud') allowed = false;
      if (allowed) allowedAny = true;
      if (opt.hidden !== !allowed) opt.hidden = !allowed;
      if (opt.disabled !== !allowed) opt.disabled = !allowed;
      if (opt.classList.contains('ec-hidden-option') === allowed) {
        opt.classList.toggle('ec-hidden-option', !allowed);
      }
    });
    // 编辑模式下保留原绑定值，避免未改动小组分类时被静默清空
    if (isEdit) return;
    var selected = groupSel.options[groupSel.selectedIndex];
    if (selected && (selected.hidden || selected.disabled)) {
      setSelectValue(groupSel, '');
    } else if (!allowedAny && groupSel.value) {
      setSelectValue(groupSel, '');
    }
  }

  function syncModal(cfg) {
    var modal = document.getElementById(cfg.id);
    if (!modal || !modal.classList.contains('show')) return;
    var isEdit = cfg.isEdit ? cfg.isEdit(modal) : false;
    var selectEl = ensureSaveSourceRow(modal, cfg);
    var row = modal.querySelector('[data-ec-save-row="' + cfg.kind + '"]');
    var source = 'cloud';

    if (isEdit) {
      if (row) row.style.display = 'none';
      source = editSources[cfg.kind] || 'cloud';
      if (source !== 'local' && source !== 'cloud') source = 'cloud';
    } else {
      editSources[cfg.kind] = null;
      if (row) row.style.display = '';
      if (selectEl) {
        var cloudOpt = selectEl.querySelector('option[value="cloud"]');
        if (cloudOpt) {
          if (cloudOpt.disabled !== !cloudAvailable) cloudOpt.disabled = !cloudAvailable;
          var cloudText = cloudAvailable ? '云端' : '云端（不可用）';
          if (cloudOpt.textContent !== cloudText) cloudOpt.textContent = cloudText;
        }
        if (!cloudAvailable && selectEl.value !== 'local') selectEl.value = 'local';
        source = selectEl.value === 'local' ? 'local' : 'cloud';
        var hint = row ? row.querySelector('.ec-save-source-hint') : null;
        if (hint) {
          var hintText = !cloudAvailable
            ? '云端当前不可用，仅可保存到本地数据核。'
            : (source === 'local'
              ? '保存到本地数据核；可绑定本地名单或云端名单（云端名单会自动快照到本地）。'
              : '保存到云端；只能绑定云端名单。');
          if (hint.textContent !== hintText) hint.textContent = hintText;
        }
      } else {
        source = cloudAvailable ? 'cloud' : 'local';
      }
    }

    var listSelect = document.getElementById(cfg.listSelect);
    if (listSelect) {
      applyListFilter(listSelect, source, {
        listPrefix: cfg.listPrefix || '',
        allowEmptyFallback: true,
        tempText: '（当前没有可用名单）'
      });
    }
    if (cfg.kind === 'score') {
      syncScoreGroupSelect(source, isEdit);
    }
  }

  /* ==================== 绑定名单 / 合并名单 / 新建对话框 ==================== */

  function syncBindModal() {
    var modal = document.getElementById('bindListModal');
    if (!modal || !modal.classList.contains('show')) return;
    var select = document.getElementById('bindListSelect');
    if (!select) return;
    var ctxSource = (bindContext && bindContext.source) || 'cloud';
    applyListFilter(select, ctxSource, {
      allowEmptyFallback: true,
      tempText: '（当前没有可用名单）'
    });
  }

  function syncMergeModal() {
    var modal = document.getElementById('listMergeModal');
    if (!modal || !modal.classList.contains('show')) return;
    var select = document.getElementById('mergeListSourceSelect');
    if (!select) return;
    var ctxSource = mergeContextSource || 'cloud';
    applyListFilter(select, ctxSource, {
      sameSourceOnly: true,
      allowEmptyFallback: true,
      tempText: '（没有同来源的可合并名单）'
    });
  }

  function syncListCreateDialog() {
    var overlay = document.querySelector('.ec-list-create-overlay');
    if (!overlay) return;
    var select = overlay.querySelector('select.ec-list-create-source');
    if (!select) return;
    var cloudOpt = select.querySelector('option[value="cloud"]');
    if (cloudOpt) {
      if (cloudOpt.disabled !== !cloudAvailable) cloudOpt.disabled = !cloudAvailable;
      var text = cloudAvailable ? '云端' : '云端（不可用）';
      if (cloudOpt.textContent !== text) cloudOpt.textContent = text;
    }
    if (!cloudAvailable && select.value !== 'local') select.value = 'local';
    var hint = overlay.querySelector('.ec-save-source-hint');
    if (hint) {
      var ht = !cloudAvailable
        ? '云端当前不可用，仅可保存到本地数据核。'
        : (select.value === 'local' ? '保存到本地数据核。' : '保存到云端。');
      if (hint.textContent !== ht) hint.textContent = ht;
    }
  }

  function openListCreateDialog(message, title, defaultValue, placeholder, maxLength) {
    return new Promise(function (resolve) {
      var old = document.querySelector('.ec-list-create-overlay');
      if (old && old.parentNode) old.parentNode.removeChild(old);

      var overlay = document.createElement('div');
      overlay.className = 'modal-overlay dialog-overlay show ec-list-create-overlay';
      var panel = document.createElement('div');
      panel.className = 'dialog-panel ec-list-create-dialog';

      var titleEl = document.createElement('div');
      titleEl.className = 'dialog-title';
      titleEl.textContent = title || '创建名单';
      panel.appendChild(titleEl);

      if (message) {
        var msgEl = document.createElement('div');
        msgEl.className = 'dialog-text';
        msgEl.textContent = message;
        panel.appendChild(msgEl);
      }

      var field1 = document.createElement('div');
      field1.className = 'ec-field';
      var label1 = document.createElement('label');
      label1.className = 'seat-form-label';
      label1.textContent = '名单名称';
      var input = document.createElement('input');
      input.className = 'dialog-input';
      input.type = 'text';
      input.value = defaultValue || '';
      input.placeholder = placeholder || '';
      if (maxLength) input.maxLength = maxLength;
      field1.appendChild(label1);
      field1.appendChild(input);
      panel.appendChild(field1);

      var field2 = document.createElement('div');
      field2.className = 'ec-field';
      var label2 = document.createElement('label');
      label2.className = 'seat-form-label';
      label2.textContent = '保存位置';
      var select = document.createElement('select');
      select.className = 'dialog-input ec-list-create-source';
      var optCloud = document.createElement('option');
      optCloud.value = 'cloud';
      optCloud.textContent = cloudAvailable ? '云端' : '云端（不可用）';
      optCloud.disabled = !cloudAvailable;
      var optLocal = document.createElement('option');
      optLocal.value = 'local';
      optLocal.textContent = '本地';
      select.appendChild(optCloud);
      select.appendChild(optLocal);
      select.value = cloudAvailable ? 'cloud' : 'local';
      var hint = document.createElement('div');
      hint.className = 'ec-save-source-hint';
      hint.textContent = !cloudAvailable
        ? '云端当前不可用，仅可保存到本地数据核。'
        : (select.value === 'local' ? '保存到本地数据核。' : '保存到云端。');
      field2.appendChild(label2);
      field2.appendChild(select);
      field2.appendChild(hint);
      panel.appendChild(field2);

      var groupEl = document.createElement('div');
      groupEl.className = 'dialog-btn-group';
      var cancelBtn = document.createElement('button');
      cancelBtn.type = 'button';
      cancelBtn.className = 'dialog-btn dialog-btn-secondary';
      cancelBtn.textContent = '取消';
      var okBtn = document.createElement('button');
      okBtn.type = 'button';
      okBtn.className = 'dialog-btn dialog-btn-confirm';
      okBtn.textContent = '创建';
      groupEl.appendChild(cancelBtn);
      groupEl.appendChild(okBtn);
      panel.appendChild(groupEl);
      overlay.appendChild(panel);
      document.body.appendChild(overlay);

      var keyHandler = null;
      var finished = false;
      function finish(ok) {
        if (finished) return;
        finished = true;
        if (keyHandler) document.removeEventListener('keydown', keyHandler);
        if (ok && String(input.value || '').trim()) {
          pendingListCreateSource = select.value === 'local' ? 'local' : 'cloud';
        }
        var result = ok ? String(input.value || '').trim() : null;
        overlay.classList.remove('show');
        overlay.classList.add('hiding');
        setTimeout(function () { if (overlay.parentNode) overlay.parentNode.removeChild(overlay); }, 300);
        resolve(result);
      }

      cancelBtn.addEventListener('click', function () { finish(false); });
      okBtn.addEventListener('click', function () { finish(true); });
      select.addEventListener('change', syncListCreateDialog);
      overlay.addEventListener('click', function (e) { if (e.target === overlay) finish(false); });
      input.addEventListener('keydown', function (e) {
        if (e.key === 'Enter') { e.preventDefault(); finish(true); }
        else if (e.key === 'Escape') { e.preventDefault(); finish(false); }
      });
      keyHandler = function (e) {
        if (e.key === 'Escape') finish(false);
      };
      document.addEventListener('keydown', keyHandler);
      setTimeout(function () { try { input.focus(); } catch (e) {} }, 40);
    });
  }

  /* ==================== 原控制台函数包装 ==================== */

  function wrapFunction(name, beforeCall) {
    var orig = window[name];
    if (typeof orig !== 'function' || orig.__ecWrapped) return;
    var wrapper = function () {
      try { if (beforeCall) beforeCall(arguments); } catch (e) { /* 忽略 */ }
      var result = orig.apply(this, arguments);
      try { scheduleProcess(); } catch (e) { /* 忽略 */ }
      if (result && typeof result.then === 'function') {
        result.then(function () { scheduleProcess(); }, function () { scheduleProcess(); });
      }
      return result;
    };
    wrapper.__ecWrapped = true;
    try { window[name] = wrapper; } catch (e) { /* 忽略 */ }
  }

  function installFunctionWrappers() {
    var origPrompt = window.showCustomPrompt;
    if (typeof origPrompt === 'function' && !origPrompt.__ecCreateWrapped) {
      var promptWrapper = function (message, title, defaultValue, placeholder, maxLength) {
        if (typeof title === 'string' && title.indexOf('创建名单') !== -1) {
          return openListCreateDialog(message, title, defaultValue, placeholder, maxLength);
        }
        return origPrompt.apply(this, arguments);
      };
      promptWrapper.__ecCreateWrapped = true;
      try { window.showCustomPrompt = promptWrapper; } catch (e) { /* 忽略 */ }
    }

    var origConfirm = window.showCustomConfirm;
    if (typeof origConfirm === 'function' && !origConfirm.__ecCreateWrapped) {
      var confirmWrapper = function (message) {
        var msg = String(message || '');
        // 新建后留在列表并刷新：跳过“是否立即打开”类跳转确认
        if (msg.indexOf('是否立即打开') !== -1 || msg.indexOf('是否现在去设定座位格局') !== -1) {
          return Promise.resolve(false);
        }
        return origConfirm.apply(this, arguments);
      };
      confirmWrapper.__ecCreateWrapped = true;
      try { window.showCustomConfirm = confirmWrapper; } catch (e) { /* 忽略 */ }
    }

    wrapFunction('openScoreEditModal', function (args) {
      editSources.score = sourceOfId(args[0]);
    });
    wrapFunction('openTasksEditModal', function (args) {
      editSources.tasks = sourceOfId(args[0]);
    });
    wrapFunction('openBindListModal', function (args) {
      bindContext = { kind: args[0], id: args[1], source: sourceOfId(args[1]) };
    });
    wrapFunction('handleMergeList', function (args) {
      mergeContextSource = sourceOfId(args[0]);
    });
  }

  // 桌面端“打开”动作：直接唤起对应桌面应用，当前控制台窗口留在原页面不跳转
  function openDesktopTool(appId, query) {
    if (!rawFetch) return;
    rawFetch('/api/apps/open', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ app_id: appId, query: query })
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        return { ok: res.ok, data: data };
      });
    }).then(function (r) {
      if (!r.ok || !r.data || !r.data.ok) {
        var msg = (r.data && r.data.error) || '无法打开应用';
        if (typeof window.showCustomAlert === 'function') window.showCustomAlert(msg);
        else console.error(msg);
      }
    }).catch(function (err) {
      var msg = String(err && err.message ? err.message : err);
      if (typeof window.showCustomAlert === 'function') window.showCustomAlert(msg);
      else console.error(msg);
    });
  }

  // 控制台里各工具的“打开/编辑/排座”按钮原本会 window.location.href 跳到交接页，
  // 导致控制台窗口被替换（看起来像窗口消失）；这里改为调用桌面启动接口并保留控制台。
  var OPEN_HANDLERS = [
    { re: /handleOpenScore\(\s*['"]?(\d+)/, appId: 'EasyScore', idKey: 'score_id', extra: '' },
    { re: /handleOpenCounterTask\(\s*['"]?(\d+)/, appId: 'EasyCounter', idKey: 'task_id', extra: '' },
    { re: /handleOpenTeachTask\(\s*['"]?(\d+)/, appId: 'EasyTasks', idKey: 'task_id', extra: '' },
    { re: /handleEditSeatChart\(\s*['"]?(\d+)/, appId: 'EasySeats', idKey: 'cloud_seats_id', extra: 'mode=edit_cloud_seats_set&' },
    { re: /handleArrangeSeatChart\(\s*['"]?(\d+)/, appId: 'EasySeats', idKey: 'cloud_seats_id', extra: '' }
  ];

  function tryInterceptOpenClick(e, attr) {
    for (var i = 0; i < OPEN_HANDLERS.length; i++) {
      var cfg = OPEN_HANDLERS[i];
      var m = attr.match(cfg.re);
      if (!m) continue;
      var id = m[1];
      var src = sourceOfId(id);
      var query = cfg.extra + cfg.idKey + '=' + encodeURIComponent(id) + '&source=' + src;
      if (e && e.preventDefault) e.preventDefault();
      if (e && e.stopPropagation) e.stopPropagation();
      if (e && e.stopImmediatePropagation) e.stopImmediatePropagation();
      openDesktopTool(cfg.appId, query);
      return true;
    }
    return false;
  }

  // 捕获阶段兜底：从卡片 inline onclick 提前识别当前操作对象来源
  function installClickCapture() {
    document.addEventListener('click', function (e) {
      try {
        var el = e.target && e.target.closest ? e.target.closest('[onclick]') : null;
        if (!el) return;
        var attr = el.getAttribute('onclick') || '';
        if (tryInterceptOpenClick(e, attr)) return;
        var m;
        m = attr.match(/handleEditScore\(\s*(\d+)/);
        if (m) editSources.score = sourceOfId(m[1]);
        m = attr.match(/openScoreEditModal\(\s*['"]?(\d+)/);
        if (m) editSources.score = sourceOfId(m[1]);
        m = attr.match(/openTasksEditModal\(\s*['"]?(\d+)/);
        if (m) editSources.tasks = sourceOfId(m[1]);
        m = attr.match(/openBindListModal\(\s*['"]([^'"]+)['"]\s*,\s*['"]?(\d+)/);
        if (m) bindContext = { kind: m[1], id: m[2], source: sourceOfId(m[2]) };
        m = attr.match(/handleMergeList\(\s*['"]?(\d+)/);
        if (m) mergeContextSource = sourceOfId(m[1]);
      } catch (err) { /* 忽略 */ }
    }, true);
  }

  /* ==================== 统一处理循环 ==================== */

  function processAll() {
    rewriteLinks();
    for (var i = 0; i < MODALS.length; i++) {
      try { syncModal(MODALS[i]); } catch (e) { /* 忽略单个弹窗错误 */ }
    }
    try { syncBindModal(); } catch (e) { /* 忽略 */ }
    try { syncMergeModal(); } catch (e) { /* 忽略 */ }
    try { syncListCreateDialog(); } catch (e) { /* 忽略 */ }
    try { tagCards(); } catch (e) { /* 忽略 */ }
    checkHealth(false);
  }

  function scheduleProcess() {
    if (processTimer) return;
    processTimer = setTimeout(function () {
      processTimer = null;
      try { processAll(); } catch (e) { /* 忽略 */ }
    }, 50);
  }

  function startObservers() {
    try {
      var observer = new MutationObserver(function () { scheduleProcess(); });
      var target = document.body || document.documentElement;
      if (target) {
        observer.observe(target, {
          childList: true,
          subtree: true,
          attributes: true,
          attributeFilter: ['class']
        });
      }
    } catch (e) { /* 忽略 */ }
    // 兜底轮询：防止事件/第三方渲染导致漏触发
    setInterval(function () {
      try { processAll(); } catch (e) { /* 忽略 */ }
    }, 700);
  }

  /* ==================== 启动 ==================== */

  installFetchWrapper();
  checkHealth(true);

  function onDomReady() {
    try { injectStyle(); } catch (e) { /* 忽略 */ }
    try { rewriteLinks(); } catch (e) { /* 忽略 */ }
    try { installFunctionWrappers(); } catch (e) { /* 忽略 */ }
    try { installClickCapture(); } catch (e) { /* 忽略 */ }
    try { startObservers(); } catch (e) { /* 忽略 */ }
    try { checkHealth(true); } catch (e) { /* 忽略 */ }
    scheduleProcess();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', onDomReady);
  } else {
    onDomReady();
  }
  window.addEventListener('load', function () {
    try { rewriteLinks(); } catch (e) { /* 忽略 */ }
    scheduleProcess();
  });
})();
