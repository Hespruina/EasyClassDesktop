/* FloDot 设置页 — 工具函数、草稿/基线状态模型与事件 */
(function () {
  'use strict';
  const FD = window.FD = window.FD || {};

  /* ---------------- 工具函数 ---------------- */
  function deepClone(obj) {
    if (obj === undefined) return undefined;
    return JSON.parse(JSON.stringify(obj));
  }
  function deepEqual(a, b) {
    if (a === b) return true;
    if (typeof a !== typeof b) return false;
    if (a === null || b === null || typeof a !== 'object') return false;
    const aArr = Array.isArray(a), bArr = Array.isArray(b);
    if (aArr !== bArr) return false;
    if (aArr) {
      if (a.length !== b.length) return false;
      for (let i = 0; i < a.length; i++) if (!deepEqual(a[i], b[i])) return false;
      return true;
    }
    const ka = Object.keys(a), kb = Object.keys(b);
    if (ka.length !== kb.length) return false;
    for (let i = 0; i < ka.length; i++) {
      const k = ka[i];
      if (!Object.prototype.hasOwnProperty.call(b, k)) return false;
      if (!deepEqual(a[k], b[k])) return false;
    }
    return true;
  }
  function uuid() {
    try {
      if (window.crypto && typeof window.crypto.randomUUID === 'function') return window.crypto.randomUUID();
    } catch (e) { /* ignore */ }
    const bytes = new Uint8Array(16);
    if (window.crypto && typeof window.crypto.getRandomValues === 'function') {
      window.crypto.getRandomValues(bytes);
    } else {
      for (let i = 0; i < 16; i++) bytes[i] = Math.floor(Math.random() * 256);
    }
    bytes[6] = (bytes[6] & 0x0f) | 0x40;
    bytes[8] = (bytes[8] & 0x3f) | 0x80;
    const hex = Array.prototype.map.call(bytes, function (b) { return b.toString(16).padStart(2, '0'); }).join('');
    return hex.slice(0, 8) + '-' + hex.slice(8, 12) + '-' + hex.slice(12, 16) + '-' + hex.slice(16, 20) + '-' + hex.slice(20);
  }
  function esc(s) {
    return String(s === null || s === undefined ? '' : s).replace(/[&<>"']/g, function (c) {
      return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c];
    });
  }
  function clamp(n, min, max) {
    return Math.min(max, Math.max(min, n));
  }
  function isHexColor(v) {
    return typeof v === 'string' && /^#([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/.test(v.trim());
  }
  function pickerHex(v, fallback) {
    if (typeof v === 'string') {
      const s = v.trim();
      if (/^#[0-9a-fA-F]{6}$/.test(s)) return s.toLowerCase();
      if (/^#[0-9a-fA-F]{8}$/.test(s)) return s.slice(0, 7).toLowerCase();
    }
    return fallback || '#000000';
  }
  function cssColor(v, fallback) {
    return isHexColor(v) ? String(v).trim() : (fallback || 'transparent');
  }
  function normPath(p) {
    return String(p === null || p === undefined ? '' : p).replace(/\[(\d+)\]/g, '.$1').replace(/^\.+/, '').replace(/\.+/g, '.');
  }
  function firstChar(s) {
    const t = String(s === null || s === undefined ? '' : s).trim();
    if (!t) return '?';
    try { return Array.from(t)[0]; } catch (e) { return t.slice(0, 1); }
  }
  function round(n, digits) {
    const p = Math.pow(10, digits || 0);
    return Math.round(Number(n) * p) / p;
  }
  function isImageRef(v) {
    return typeof v === 'string' && /^(https?:\/\/|\/|data:image\/)/i.test(v.trim());
  }
  function builtinDefaultTemplate() {
    return {
      id: 'default',
      name: '默认模板',
      window: { width: 360, height: 160, border_radius: 16, opacity: 1.0 },
      background: {
        mode: 'solid',
        color: '#161D24',
        gradient: { start_color: '#161D24', end_color: '#0F1419', angle: 0, center_x: 50, center_y: 50 },
        image: { asset: null, opacity: 1.0 }
      },
      elements: [
        {
          id: uuid(), type: 'name', text: '',
          x: 20, y: 30, width: 320, height: 100,
          rotation: 0, opacity: 1.0,
          font_family: 'Microsoft YaHei', font_size: 48, color: '#FFFFFF',
          bold: true, italic: false, halign: 'center', valign: 'middle', fit_mode: 'shrink',
          asset: null
        }
      ]
    };
  }

  FD.util = {
    deepClone: deepClone, deepEqual: deepEqual, uuid: uuid, esc: esc, clamp: clamp,
    isHexColor: isHexColor, pickerHex: pickerHex, cssColor: cssColor, normPath: normPath,
    firstChar: firstChar, round: round, isImageRef: isImageRef,
    builtinDefaultTemplate: builtinDefaultTemplate
  };

  /* ---------------- 草稿 / 基线状态 ---------------- */
  const listeners = {};

  const store = {
    baseline: null,
    draft: null,
    ui: {
      activeTab: 'appearance',
      loading: true,
      loadError: '',
      saving: false,
      errors: {},        // 规范化 path -> message
      errorList: [],     // [{path, message}]
      // 菜单与按钮
      selectedButtonId: null,
      emptyCell: null,   // {row, col}
      openDropdown: null,
      apps: { status: 'idle', items: [], error: '' },
      shortcuts: { status: 'idle', shortcuts: [], backends: [], error: '' },
      rosterCache: {},
      rosterTokens: {},
      // 展示窗模板
      selectedTemplateId: 'default',
      selectedElementId: null,
      propTab: 'element',
      fonts: { status: 'idle', system: [], imported: [], error: '' },
      previewBusy: false,
      previewErrors: []
    },

    on: function (evt, fn) {
      (listeners[evt] = listeners[evt] || []).push(fn);
    },
    emit: function (evt, data) {
      const list = (listeners[evt] || []).slice();
      for (let i = 0; i < list.length; i++) {
        try { list[i](data); } catch (e) { console.error('[FloDot] listener error', e); }
      }
    },

    _fixSelections: function () {
      const ui = this.ui, d = this.draft;
      if (!d) return;
      const buttons = (d.menu && d.menu.buttons) || [];
      if (ui.selectedButtonId && !buttons.some(function (b) { return b.id === ui.selectedButtonId; })) {
        ui.selectedButtonId = null;
      }
      const templates = d.reveal_templates || [];
      if (!templates.some(function (t) { return t.id === ui.selectedTemplateId; })) {
        ui.selectedTemplateId = templates.length ? templates[0].id : null;
      }
      const tpl = templates.find(function (t) { return t.id === ui.selectedTemplateId; });
      if (!tpl || !(tpl.elements || []).some(function (e) { return e.id === ui.selectedElementId; })) {
        ui.selectedElementId = null;
      }
      ui.emptyCell = null;
      ui.openDropdown = null;
      ui.previewErrors = [];
    },

    init: function (config) {
      this.baseline = deepClone(config);
      this.draft = deepClone(config);
      this.ui.loading = false;
      this.ui.loadError = '';
      this.ui.errors = {};
      this.ui.errorList = [];
      this.ui.selectedButtonId = null;
      this.ui.emptyCell = null;
      this.ui.openDropdown = null;
      this.ui.previewErrors = [];
      this.ui.selectedTemplateId = 'default';
      const templates = config.reveal_templates || [];
      if (!templates.some(function (t) { return t.id === 'default'; }) && templates.length) {
        this.ui.selectedTemplateId = templates[0].id;
      }
      this.ui.selectedElementId = null;
      this.ui.propTab = 'element';
      this._fixSelections();
    },

    isDirty: function () {
      if (!this.draft || !this.baseline) return false;
      return !deepEqual(this.draft, this.baseline);
    },

    touch: function (source) {
      this.ui.openDropdown = null;
      this.emit('dirty', { dirty: this.isDirty(), source: source || '' });
    },

    applySaved: function (config) {
      this.baseline = deepClone(config);
      this.draft = deepClone(config);
      this.ui.errors = {};
      this.ui.errorList = [];
      this._fixSelections();
    },

    resetToBaseline: function () {
      if (!this.baseline) return;
      this.draft = deepClone(this.baseline);
      this.ui.errors = {};
      this.ui.errorList = [];
      this._fixSelections();
    },

    /* ----- 错误定位 ----- */
    setErrors: function (errors) {
      const map = {}, list = [];
      (errors || []).forEach(function (e) {
        if (!e) return;
        const message = e.message || e.error || String(e);
        const path = e.path ? normPath(e.path) : '';
        list.push({ path: path, message: message });
        if (path) map[path] = message;
      });
      this.ui.errors = map;
      this.ui.errorList = list;
      this.emit('errors', { list: list });
    },
    getError: function (path) {
      const key = normPath(path);
      return this.ui.errors[key] || null;
    },
    clearError: function (path) {
      const key = normPath(path);
      if (!Object.prototype.hasOwnProperty.call(this.ui.errors, key)) return;
      delete this.ui.errors[key];
      this.ui.errorList = this.ui.errorList.filter(function (e) { return e.path !== key; });
      this.emit('errors', { list: this.ui.errorList });
    },
    clearErrorsByPrefix: function (prefix) {
      const p = normPath(prefix);
      let changed = false;
      const self = this;
      Object.keys(this.ui.errors).forEach(function (k) {
        if (k === p || k.indexOf(p + '.') === 0 || k.indexOf(p) === 0) {
          delete self.ui.errors[k];
          changed = true;
        }
      });
      if (changed) {
        this.ui.errorList = this.ui.errorList.filter(function (e) { return !e.path || self.ui.errors[e.path]; });
        this.emit('errors', { list: this.ui.errorList });
      }
    },
    clearAllErrors: function () {
      if (!this.ui.errorList.length && !Object.keys(this.ui.errors).length) return;
      this.ui.errors = {};
      this.ui.errorList = [];
      this.emit('errors', { list: [] });
    },
    setFieldError: function (path, message) {
      const key = normPath(path);
      if (!key) return;
      const exists = Object.prototype.hasOwnProperty.call(this.ui.errors, key);
      this.ui.errors[key] = message;
      if (exists) {
        this.ui.errorList = this.ui.errorList.map(function (e) { return e.path === key ? { path: key, message: message } : e; });
      } else {
        this.ui.errorList.push({ path: key, message: message });
      }
      this.emit('errors', { list: this.ui.errorList });
    }
  };

  FD.store = store;
})();
