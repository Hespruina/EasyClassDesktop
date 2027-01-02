/* FloDot 设置页 — 设置服务 API 封装（全部异步，不抛出异常） */
(function () {
  'use strict';
  const FD = window.FD = window.FD || {};

  async function request(url, options) {
    let res;
    try {
      res = await fetch(url, Object.assign({ credentials: 'same-origin', headers: { 'Accept': 'application/json' } }, options || {}));
    } catch (err) {
      return { ok: false, status: 0, data: null, error: '无法连接设置服务，请确认应用正在运行' };
    }
    let data = null;
    const ct = res.headers ? (res.headers.get('content-type') || '') : '';
    if (ct.indexOf('json') >= 0) {
      try { data = await res.json(); } catch (e) { data = null; }
    } else {
      try {
        const text = await res.text();
        if (text) { try { data = JSON.parse(text); } catch (e) { data = null; } }
      } catch (e) { data = null; }
    }
    let error = '';
    if (!res.ok) {
      if (data && Array.isArray(data.errors) && data.errors.length) {
        error = data.errors[0].message || data.errors[0].error || '';
      } else if (data && data.error) {
        error = data.error;
      } else if (res.status === 404) {
        error = '接口不存在（HTTP 404）';
      } else {
        error = '请求失败（HTTP ' + res.status + '）';
      }
    } else if (data && data.ok === false) {
      error = data.error || (data.errors && data.errors[0] && data.errors[0].message) || '';
    }
    return { ok: res.ok, status: res.status, data: data, error: error };
  }

  const api = {
    request: request,
    getConfig: function () {
      return request('/api/flodot/config', { method: 'GET' });
    },
    getScreenInfo: function () {
      return request('/api/flodot/screen-info', { method: 'GET' });
    },
    putConfig: function (config) {
      return request('/api/flodot/config', {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify(config)
      });
    },
    previewReveal: function (template) {
      return request('/api/flodot/preview-reveal', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify({ template: template })
      });
    },
    uploadAsset: function (kind, file) {
      const fd = new FormData();
      fd.append('file', file, file.name);
      return request('/api/flodot/assets?kind=' + encodeURIComponent(kind), { method: 'POST', body: fd });
    },
    assetUrl: function (asset) {
      return '/api/flodot/assets/' + encodeURIComponent(String(asset || ''));
    },
    getApps: function () {
      return request('/api/flodot/apps', { method: 'GET' });
    },
    appIconUrl: function (id) {
      return '/api/flodot/apps/' + encodeURIComponent(String(id || '')) + '/icon';
    },
    getShortcuts: function () {
      return request('/api/flodot/shortcuts', { method: 'GET' });
    },
    getRosters: function (appId, source) {
      return request('/api/flodot/backends/' + encodeURIComponent(String(appId || '')) + '/rosters?source=' + encodeURIComponent(String(source || '')), { method: 'GET' });
    },
    openAccount: function () {
      return request('/api/flodot/open-account', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: '{}'
      });
    },
    pickFile: function () {
      return request('/api/flodot/dialog/file', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify({ title: '选择要打开的文件' })
      });
    },
    pickFolder: function () {
      return request('/api/flodot/dialog/folder', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify({ title: '选择要打开的文件夹' })
      });
    },
    enableAdminAutostart: function (enabled) {
      return request('/api/flodot/admin/autostart', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
        body: JSON.stringify({ enabled: !!enabled })
      });
    },
    getAdminState: function () {
      return request('/api/flodot/admin/state', { method: 'GET' });
    },
    getFonts: function () {
      return request('/api/flodot/fonts', { method: 'GET' });
    }
  };

  FD.api = api;
})();
