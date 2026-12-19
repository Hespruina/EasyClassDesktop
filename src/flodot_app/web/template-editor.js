/* FloDot 设置页 — 展示窗模板库与所见即所得编排编辑器 */
(function () {
  'use strict';
  const FD = window.FD = window.FD || {};
  const U = FD.util;

  const TYPE_NAMES = { name: '姓名', text: '静态文字', random_prefix: '随机前缀播报', image: '图片', svg: 'SVG' };
  const SAMPLE_NAME = '张三';
  const SAMPLE_PREFIX = '请 {name} 同学回答';
  const HANDLE_DIRS = ['nw', 'n', 'ne', 'e', 'se', 's', 'sw', 'w'];
  const EL_NUM = {
    x: { min: -4000, max: 4000, int: true },
    y: { min: -4000, max: 4000, int: true },
    width: { min: 1, max: 2000, int: true },
    height: { min: 1, max: 2000, int: true },
    rotation: { min: 0, max: 360, int: false },
    font_size: { min: 8, max: 400, int: true },
    opacityPct: { min: 0, max: 100, int: true }
  };
  const TPL_NUM = {
    'window.width': { min: 64, max: 1920, int: true },
    'window.height': { min: 64, max: 1920, int: true },
    'background.gradient.angle': { min: 0, max: 360, int: false },
    'background.gradient.center_x': { min: 0, max: 100, int: true },
    'background.gradient.center_y': { min: 0, max: 100, int: true },
    'window.opacityPct': { min: 0, max: 100, int: true },
    'background.image.opacityPct': { min: 0, max: 100, int: true }
  };

  const view = { zoom: 1, panX: 0, panY: 0, fitted: false };
  const els = {};
  const registeredFonts = {};
  let mounted = false;
  let drag = null;
  let pendingUpload = null;
  let fontUploadBusy = false;
  let assetUploadBusy = false;
  let measureCanvas = null;

  /* ---------------- 基础访问 ---------------- */
  function ui() { return FD.store.ui; }
  function draft() { return FD.store.draft; }
  function templates() {
    const d = draft();
    if (!Array.isArray(d.reveal_templates)) d.reveal_templates = [];
    return d.reveal_templates;
  }
  function getSelectedTemplate() {
    const list = templates();
    return list.find(function (t) { return t.id === ui().selectedTemplateId; }) || list[0] || null;
  }
  function templateIndex(t) { return templates().indexOf(t); }
  function getSelectedElement() {
    const t = getSelectedTemplate();
    if (!t) return null;
    if (!Array.isArray(t.elements)) t.elements = [];
    return t.elements.find(function (e) { return e.id === ui().selectedElementId; }) || null;
  }
  function elementIndex(t, el) { return (t.elements || []).indexOf(el); }
  function findElementById(id) {
    if (!id) return null;
    const t = getSelectedTemplate();
    if (!t || !Array.isArray(t.elements)) return null;
    return t.elements.find(function (e) { return e.id === id; }) || null;
  }
  function numIn(v, min, max, fallback) {
    const n = Number(v);
    if (!isFinite(n)) return fallback;
    return U.clamp(n, min, max);
  }
  function cssAttr(v) { return String(v === null || v === undefined ? '' : v).replace(/["\\]/g, '\\$&'); }
  function getPath(obj, path) {
    return path.split('.').reduce(function (o, k) { return (o === null || o === undefined) ? undefined : o[k]; }, obj);
  }
  function setPath(obj, path, value) {
    const keys = path.split('.');
    let o = obj;
    for (let i = 0; i < keys.length - 1; i++) {
      const k = keys[i];
      if (o[k] === null || o[k] === undefined || typeof o[k] !== 'object') o[k] = {};
      o = o[k];
    }
    o[keys[keys.length - 1]] = value;
  }
  function elErrorPath(field) {
    const t = getSelectedTemplate(), el = getSelectedElement();
    if (!t || !el) return '';
    return 'reveal_templates.' + templateIndex(t) + '.elements.' + elementIndex(t, el) + '.' + field;
  }
  function tplErrorPath(field) {
    const t = getSelectedTemplate();
    if (!t) return '';
    return 'reveal_templates.' + templateIndex(t) + '.' + field;
  }

  /* ---------------- 字体 ---------------- */
  function mergedImportedFonts() {
    const f = ui().fonts;
    const imported = (f.imported || []).slice();
    const draftFonts = draft().fonts || [];
    draftFonts.forEach(function (df) {
      if (!df || !df.asset) return;
      if (!imported.some(function (x) { return x && x.asset === df.asset; })) {
        const fam = String(df.name || df.asset).replace(/\.[^.]+$/, '') || df.asset;
        imported.push({ asset: df.asset, name: df.name || df.asset, family: fam });
      }
    });
    return imported;
  }
  function registerImportedFonts() {
    mergedImportedFonts().forEach(function (f) {
      const fam = f.family || f.name;
      if (!fam) return;
      const key = fam + '|' + f.asset;
      if (registeredFonts[key]) return;
      registeredFonts[key] = true;
      try {
        if (typeof window.FontFace === 'function') {
          const face = new window.FontFace(fam, 'url("' + FD.api.assetUrl(f.asset) + '")');
          face.load().then(function (loaded) {
            try { document.fonts.add(loaded); } catch (e) { /* ignore */ }
            if (els.stage) renderElementsInto();
          }).catch(function () { /* 字体无法在浏览器中预览时忽略 */ });
        }
      } catch (e) { /* ignore */ }
    });
  }
  async function ensureFonts(force) {
    const f = ui().fonts;
    if (!force && (f.status === 'loading' || f.status === 'ok' || f.status === 'error')) return;
    f.status = 'loading';
    f.error = '';
    if (els.props) renderProps();
    const res = await FD.api.getFonts();
    if (res.ok && res.data && res.data.ok !== false) {
      f.system = Array.isArray(res.data.system) ? res.data.system.slice() : [];
      f.imported = Array.isArray(res.data.imported) ? res.data.imported.slice() : [];
      f.status = 'ok';
      f.error = '';
      registerImportedFonts();
    } else {
      f.system = Array.isArray(f.system) ? f.system : [];
      f.imported = Array.isArray(f.imported) ? f.imported : [];
      f.status = 'error';
      f.error = (res.data && (res.data.error || res.data.message)) || res.error || '加载字体列表失败';
    }
    if (els.props) renderProps();
    if (els.stage) renderElementsInto();
  }
  function fontOptionsHtml(current) {
    const f = ui().fonts;
    const cur = current || 'Microsoft YaHei';
    const sys = (f.system || []).slice();
    const imp = mergedImportedFonts();
    const sysSet = {};
    sys.forEach(function (n) { sysSet[n] = true; });
    if (!sysSet['Microsoft YaHei']) sys.unshift('Microsoft YaHei');
    if (cur && !sysSet[cur] && !imp.some(function (x) { return (x.family || x.name) === cur; })) sys.unshift(cur);
    const seen = {};
    let html = '';
    sys.forEach(function (name) {
      if (!name || seen['s:' + name]) return;
      seen['s:' + name] = true;
      html += '<option value="' + U.esc(name) + '"' + (name === cur ? ' selected' : '') + '>' + U.esc(name) + '</option>';
    });
    if (imp.length) {
      html += '<optgroup label="导入字体">';
      imp.forEach(function (x) {
        const fam = x.family || x.name;
        if (!fam || seen['i:' + fam]) return;
        seen['i:' + fam] = true;
        html += '<option value="' + U.esc(fam) + '"' + (fam === cur ? ' selected' : '') + '>' + U.esc(fam) + '（导入）</option>';
      });
      html += '</optgroup>';
    }
    return html;
  }
  function fontHintHtml() {
    const f = ui().fonts;
    if (f.status === 'error') {
      return '字体列表加载失败：' + U.esc(f.error || '') + ' <button type="button" class="btn btn-ghost btn-sm" data-tpl-act="retry-fonts">重试</button>';
    }
    if (f.status === 'loading' || f.status === 'idle') return '正在加载字体列表…';
    return '可选系统字体或已导入的 .ttf / .otf 字体；字体缺失时回退 Microsoft YaHei';
  }
  function cssFontFamily(fam) {
    const f = String(fam || 'Microsoft YaHei').replace(/['"\\]/g, '');
    return "'" + f + "', 'Microsoft YaHei', sans-serif";
  }
  function measureText(text, fontCss) {
    try {
      if (!measureCanvas) measureCanvas = document.createElement('canvas');
      const ctx = measureCanvas.getContext('2d');
      ctx.font = fontCss;
      const lines = String(text).split('\n');
      let max = 0;
      lines.forEach(function (line) {
        const w = ctx.measureText(line || ' ').width;
        if (w > max) max = w;
      });
      return max;
    } catch (e) {
      return String(text).length * 16;
    }
  }

  /* ---------------- 展示窗渲染 ---------------- */
  function sampleText(el) {
    if (el.type === 'name') return SAMPLE_NAME;
    if (el.type === 'random_prefix') return SAMPLE_PREFIX.replace(/\{name\}/g, SAMPLE_NAME);
    return el.text === null || el.text === undefined ? '' : String(el.text);
  }
  function elementInnerHtml(el) {
    if (el.type === 'image' || el.type === 'svg') {
      if (el.asset) {
        return '<img class="tpl-el-asset" src="' + U.esc(FD.api.assetUrl(el.asset)) + '" alt="" draggable="false">';
      }
      return '<div class="tpl-el-placeholder">' + (el.type === 'svg' ? 'SVG 未设置' : '图片未设置') + '</div>';
    }
    const text = sampleText(el);
    const size = Math.max(1, Number(el.font_size) || 32);
    const fam = cssFontFamily(el.font_family);
    const weight = el.bold ? '700' : '400';
    const italic = el.italic ? 'italic' : 'normal';
    const align = el.halign === 'left' ? 'left' : (el.halign === 'right' ? 'right' : 'center');
    const valign = el.valign === 'top' ? 'flex-start' : (el.valign === 'bottom' ? 'flex-end' : 'center');
    const fit = el.fit_mode === 'wrap' ? 'wrap' : (el.fit_mode === 'clip' ? 'clip' : 'shrink');
    const color = U.cssColor(el.color, '#FFFFFF');
    const justify = align === 'left' ? 'flex-start' : (align === 'right' ? 'flex-end' : 'center');
    let effSize = size;
    if (fit === 'shrink') {
      const w = Math.max(1, Number(el.width) || 1);
      const tw = measureText(text, italic + ' ' + weight + ' ' + size + 'px ' + fam);
      if (tw > w) effSize = Math.max(size * 0.4, size * (w / tw));
      effSize = Math.round(effSize * 100) / 100;
    }
    const spanStyle = fit === 'wrap'
      ? 'width:100%;white-space:pre-wrap;overflow-wrap:anywhere;word-break:break-word;max-height:100%;overflow:hidden;text-align:' + align + ';'
      : 'white-space:pre;max-width:100%;overflow:hidden;';
    const textStyle = 'font-family:' + fam + ';font-size:' + effSize + 'px;font-weight:' + weight + ';font-style:' + italic +
      ';color:' + U.esc(color) + ';align-items:' + valign + ';justify-content:' + (fit === 'wrap' ? 'flex-start' : justify) + ';';
    return '<div class="tpl-text" style="' + textStyle + '"><span style="' + spanStyle + '">' + U.esc(text) + '</span></div>';
  }
  function backgroundCss(bg) {
    bg = bg || {};
    if (bg.mode === 'linear') {
      const g = bg.gradient || {};
      const angle = (Number(g.angle) || 0) + 90;
      return 'linear-gradient(' + angle + 'deg, ' + U.cssColor(g.start_color, '#161D24') + ', ' + U.cssColor(g.end_color, '#0F1419') + ')';
    }
    if (bg.mode === 'radial') {
      const g = bg.gradient || {};
      const cx = numIn(g.center_x, 0, 100, 50);
      const cy = numIn(g.center_y, 0, 100, 50);
      return 'radial-gradient(circle farthest-corner at ' + cx + '% ' + cy + '%, ' + U.cssColor(g.start_color, '#161D24') + ', ' + U.cssColor(g.end_color, '#0F1419') + ')';
    }
    return U.cssColor(bg.color, '#161D24');
  }
  function windowStyleCss(t) {
    const win = t.window || {};
    const radius = Math.max(0, Number(win.border_radius) || 0);
    const op = numIn(win.opacity, 0, 1, 1);
    return 'border-radius:' + radius + 'px;opacity:' + op + ';background:' + backgroundCss(t.background) + ';';
  }
  function updateBackgroundImageDom() {
    if (!els.stage) return;
    const t = getSelectedTemplate();
    if (!t) return;
    const win = els.stage.querySelector('.tpl-window');
    if (!win) return;
    const bg = t.background || {};
    const image = bg.image || {};
    let imgEl = win.querySelector('.tpl-bg-img');
    if (image.asset) {
      if (!imgEl) {
        imgEl = document.createElement('img');
        imgEl.className = 'tpl-bg-img';
        imgEl.alt = '';
        imgEl.draggable = false;
        const layer = win.querySelector('.tpl-elements');
        win.insertBefore(imgEl, layer || null);
      }
      const src = FD.api.assetUrl(image.asset);
      if (imgEl.getAttribute('src') !== src) imgEl.setAttribute('src', src);
      imgEl.style.opacity = String(numIn(image.opacity, 0, 1, 1));
    } else if (imgEl) {
      imgEl.remove();
    }
    const winCfg = t.window || {};
    win.style.borderRadius = Math.max(0, Number(winCfg.border_radius) || 0) + 'px';
    win.style.opacity = String(numIn(winCfg.opacity, 0, 1, 1));
    win.style.background = backgroundCss(bg);
    els.stage.style.width = Math.max(64, Number(winCfg.width) || 360) + 'px';
    els.stage.style.height = Math.max(64, Number(winCfg.height) || 160) + 'px';
  }
  function renderElementsInto() {
    if (!els.stage) return;
    const t = getSelectedTemplate();
    if (!t) return;
    const layer = els.stage.querySelector('.tpl-elements');
    const selLayer = els.stage.querySelector('.tpl-sel-layer');
    if (!layer || !selLayer) return;
    const list = Array.isArray(t.elements) ? t.elements : [];
    let html = '';
    list.forEach(function (el) {
      const rot = Number(el.rotation) || 0;
      const op = numIn(el.opacity, 0, 1, 1);
      const isText = ['name', 'text', 'random_prefix'].indexOf(el.type) >= 0;
      html += '<div class="tpl-el ' + (isText ? 'tpl-el-text' : 'tpl-el-media') + ' type-' + U.esc(el.type) + '" data-el-id="' + U.esc(el.id) + '" style="left:' + (Number(el.x) || 0) + 'px;top:' + (Number(el.y) || 0) + 'px;width:' + Math.max(1, Number(el.width) || 1) + 'px;height:' + Math.max(1, Number(el.height) || 1) + 'px;opacity:' + op + ';transform:rotate(' + rot + 'deg)">' + elementInnerHtml(el) + '</div>';
    });
    layer.innerHTML = html;
    const sel = getSelectedElement();
    if (sel) {
      const rot = Number(sel.rotation) || 0;
      selLayer.innerHTML = '<div class="tpl-sel" data-sel-id="' + U.esc(sel.id) + '" style="left:' + (Number(sel.x) || 0) + 'px;top:' + (Number(sel.y) || 0) + 'px;width:' + Math.max(1, Number(sel.width) || 1) + 'px;height:' + Math.max(1, Number(sel.height) || 1) + 'px;transform:rotate(' + rot + 'deg)">' +
        HANDLE_DIRS.map(function (d) { return '<div class="tpl-handle h-' + d + '" data-handle="' + d + '"></div>'; }).join('') +
        '</div>';
    } else {
      selLayer.innerHTML = '';
    }
  }
  function renderStage() {
    if (!els.stage) return;
    const t = getSelectedTemplate();
    if (!t) {
      els.stage.innerHTML = '';
      return;
    }
    const w = Math.max(64, Number(t.window.width) || 360);
    const h = Math.max(64, Number(t.window.height) || 160);
    els.stage.style.width = w + 'px';
    els.stage.style.height = h + 'px';
    els.stage.innerHTML = '<div class="tpl-window" style="' + windowStyleCss(t) + '"><div class="tpl-elements"></div></div>' +
      '<div class="tpl-guides"></div><div class="tpl-sel-layer"></div>';
    updateBackgroundImageDom();
    renderElementsInto();
    applyView();
  }
  function applyView() {
    if (!els.stage) return;
    const z = view.zoom;
    els.stage.style.transform = 'translate(' + view.panX + 'px,' + view.panY + 'px) scale(' + z + ')';
    els.stage.style.setProperty('--inv', String(1 / z));
    const zs = document.getElementById('tplZoomSlider');
    if (zs && document.activeElement !== zs) zs.value = String(Math.round(z * 100));
    const zv = document.getElementById('tplZoomValue');
    if (zv) zv.textContent = Math.round(z * 100) + '%';
  }
  function fitView() {
    if (!els.viewport || !els.stage) return;
    const t = getSelectedTemplate();
    if (!t) return;
    const rect = els.viewport.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) { view.fitted = false; return; }
    const w = Math.max(64, Number(t.window.width) || 360);
    const h = Math.max(64, Number(t.window.height) || 160);
    const pad = 30;
    let z = Math.min((rect.width - pad * 2) / w, (rect.height - pad * 2) / h);
    z = U.clamp(z, 0.25, 2);
    view.zoom = Math.round(z * 100) / 100;
    view.panX = Math.round((rect.width - w * view.zoom) / 2);
    view.panY = Math.round((rect.height - h * view.zoom) / 2);
    view.fitted = true;
    applyView();
  }
  function zoomAt(newZoom, px, py) {
    newZoom = U.clamp(newZoom, 0.25, 2);
    const sx = (px - view.panX) / view.zoom;
    const sy = (py - view.panY) / view.zoom;
    view.zoom = newZoom;
    view.panX = px - sx * newZoom;
    view.panY = py - sy * newZoom;
    applyView();
  }
  function zoomBy(factor) {
    if (!els.viewport) return;
    const rect = els.viewport.getBoundingClientRect();
    zoomAt(view.zoom * factor, rect.width / 2, rect.height / 2);
  }

  /* ---------------- 属性面板 ---------------- */
  function fieldHtml(label, inner, path, hint) {
    const msg = path ? FD.store.getError(path) : null;
    return '<div class="field ' + (msg ? 'has-error' : '') + '"' + (path ? ' data-error-path="' + U.esc(path) + '"' : '') + '>' +
      '<label class="field-label">' + label + '</label>' + inner +
      (hint ? '<div class="field-hint">' + hint + '</div>' : '') +
      '<div class="field-error"' + (msg ? '' : ' hidden') + '>' + (msg ? U.esc(msg) : '') + '</div>' +
      '</div>';
  }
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
  function clearErrorAndSync(path) {
    if (!path) return;
    FD.store.clearError(path);
    if (!els.props) return;
    const wrapper = els.props.querySelector('[data-error-path="' + cssAttr(path) + '"]');
    if (!wrapper) return;
    wrapper.classList.remove('has-error');
    const fe = wrapper.querySelector(':scope > .field-error');
    if (fe) { fe.textContent = ''; fe.hidden = true; }
  }
  function colorCtlHtml(kind, field, value, fallback) {
    const hex = typeof value === 'string' ? value : '';
    const picker = U.pickerHex(hex, fallback || '#ffffff');
    const isEl = kind === 'el';
    return '<div class="color-ctl"><input type="color" ' + (isEl ? 'data-el-color-picker="' + field + '"' : 'data-tpl-color-picker="' + field + '"') +
      ' value="' + picker + '" aria-label="取色器"><input type="text" maxlength="9" spellcheck="false" ' +
      (isEl ? 'data-el-color-text="' + field + '"' : 'data-tpl-color-text="' + field + '"') +
      ' value="' + U.esc(hex) + '" placeholder="#RRGGBB / #RRGGBBAA"></div>';
  }
  function elNumField(label, field, value, min, max, step, path) {
    const v = (value === undefined || value === null) ? '' : value;
    return fieldHtml(label, '<input type="number" data-el-num="' + field + '" min="' + min + '" max="' + max + '" step="' + step + '" value="' + U.esc(v) + '">', path, '');
  }
  function elementPropsHtml(t, el) {
    const ti = templateIndex(t), ei = elementIndex(t, el);
    const base = 'reveal_templates.' + ti + '.elements.' + ei;
    const isText = ['name', 'text', 'random_prefix'].indexOf(el.type) >= 0;
    const opacityPct = Math.round(numIn(el.opacity, 0, 1, 1) * 100);
    let h = '';
    h += '<div class="props-head"><div class="props-head-title">' + U.esc(TYPE_NAMES[el.type] || el.type) +
      '<span class="tag">图层 ' + (ei + 1) + ' / ' + ((t.elements || []).length) + '</span></div></div>';
    h += '<div class="props-group-title">位置与变换</div>';
    h += '<div class="grid-2">';
    h += elNumField('X', 'x', el.x, -4000, 4000, 1, base + '.x');
    h += elNumField('Y', 'y', el.y, -4000, 4000, 1, base + '.y');
    h += elNumField('宽', 'width', el.width, 1, 2000, 1, base + '.width');
    h += elNumField('高', 'height', el.height, 1, 2000, 1, base + '.height');
    h += '</div>';
    h += '<div class="grid-2">';
    h += elNumField('旋转 (°)', 'rotation', el.rotation, 0, 360, 0.1, base + '.rotation');
    h += fieldHtml('不透明度', '<div class="inline-ctl"><input type="range" data-el-range="opacity" min="0" max="100" step="1" value="' + opacityPct + '"><input type="number" class="num-sm" data-el-num="opacityPct" min="0" max="100" step="1" value="' + opacityPct + '"><span class="unit">%</span></div>', base + '.opacity');
    h += '</div>';
    if (isText) {
      h += '<div class="props-group-title">文字</div>';
      if (el.type === 'text') {
        h += fieldHtml('静态文字内容', '<textarea rows="3" data-el-text="text" maxlength="500" placeholder="输入要展示的文字（支持多行）">' + U.esc(el.text || '') + '</textarea>', base + '.text');
      } else if (el.type === 'random_prefix') {
        h += '<div class="props-note">随机前缀播报不提供文案或词池配置，展示时取结果中的前缀并把 <code>{name}</code> 替换为抽中姓名。预览示例：<code>请 张三 同学回答</code></div>';
      }
      h += fieldHtml('字体', '<div class="inline-ctl"><select data-el-select="font_family">' + fontOptionsHtml(el.font_family) + '</select>' +
        '<button type="button" class="btn btn-ghost btn-sm' + (fontUploadBusy ? ' loading' : '') + '" data-tpl-act="import-font" ' + (fontUploadBusy ? 'disabled' : '') + '><span class="spinner"></span><span class="btn-label">' + (fontUploadBusy ? '上传中…' : '导入字体') + '</span></button></div>', base + '.font_family', fontHintHtml());
      h += '<div class="grid-2">';
      h += elNumField('字号 (px)', 'font_size', el.font_size, 8, 400, 1, base + '.font_size');
      h += fieldHtml('字色', colorCtlHtml('el', 'color', el.color, '#ffffff'), base + '.color');
      h += '</div>';
      h += fieldHtml('字形', '<div class="check-row"><label class="check-chip"><input type="checkbox" data-el-check="bold"' + (el.bold ? ' checked' : '') + '><span>加粗</span></label><label class="check-chip"><input type="checkbox" data-el-check="italic"' + (el.italic ? ' checked' : '') + '><span>斜体</span></label></div>', '');
      h += fieldHtml('水平对齐', '<div class="segmented">' + [['left', '左'], ['center', '中'], ['right', '右']].map(function (o) {
        return '<button type="button" class="' + (el.halign === o[0] ? 'active' : '') + '" data-tpl-act="el-align" data-field="halign" data-value="' + o[0] + '">' + o[1] + '</button>';
      }).join('') + '</div>', base + '.halign');
      h += fieldHtml('垂直对齐', '<div class="segmented">' + [['top', '上'], ['middle', '中'], ['bottom', '下']].map(function (o) {
        return '<button type="button" class="' + (el.valign === o[0] ? 'active' : '') + '" data-tpl-act="el-align" data-field="valign" data-value="' + o[0] + '">' + o[1] + '</button>';
      }).join('') + '</div>', base + '.valign');
      h += fieldHtml('适配方式', '<select data-el-select="fit_mode">' + [['shrink', '自动缩小字号'], ['clip', '固定字号裁剪'], ['wrap', '自动换行']].map(function (o) {
        return '<option value="' + o[0] + '"' + (el.fit_mode === o[0] ? ' selected' : '') + '>' + o[1] + '</option>';
      }).join('') + '</select>', base + '.fit_mode', '自动缩小字号：单行，超出宽度时按比例缩小（最小为设定字号的 40%）；固定字号裁剪：保持设定字号单行裁剪；自动换行：按元素宽度换行');
    } else {
      const isSvg = el.type === 'svg';
      h += '<div class="props-group-title">' + (isSvg ? 'SVG 资源' : '图片资源') + '</div>';
      const previewInner = el.asset
        ? '<img src="' + U.esc(FD.api.assetUrl(el.asset)) + '" alt="" onerror="this.parentNode.textContent=\'无法预览\'">'
        : (isSvg ? '未选择 SVG' : '未选择图片');
      h += fieldHtml(isSvg ? 'SVG 文件' : '图片文件',
        '<div class="asset-row"><div class="asset-thumb">' + previewInner + '</div><div class="asset-meta">' +
        '<span class="asset-name">' + (el.asset ? U.esc(el.asset) : '尚未设置资源') + '</span>' +
        '<div class="asset-actions"><button type="button" class="btn btn-ghost btn-sm' + (assetUploadBusy ? ' loading' : '') + '" data-tpl-act="upload-element-asset" ' + (assetUploadBusy ? 'disabled' : '') + '><span class="spinner"></span><span class="btn-label">' + (el.asset ? '替换资源' : (isSvg ? '选择 SVG' : '选择图片')) + '</span></button></div>' +
        '</div></div>', base + '.asset', isSvg ? '仅接受 .svg 文件' : '支持 PNG / JPG / JPEG / WEBP / GIF / BMP（GIF 仅首帧），不接受 .svg');
    }
    return h;
  }
  function tplRange(t, field) {
    if (field === 'window.border_radius') {
      const w = Number(t.window && t.window.width) || 64;
      const h = Number(t.window && t.window.height) || 64;
      return { min: 0, max: Math.floor(Math.min(w, h) / 2), int: true };
    }
    return TPL_NUM[field] || null;
  }
  function templatePropsHtml(t) {
    const ti = templateIndex(t);
    const base = 'reveal_templates.' + ti;
    const win = t.window || {};
    const bg = t.background || {};
    const g = bg.gradient || {};
    const bimg = bg.image || {};
    const wNum = Math.max(64, Number(win.width) || 360);
    const hNum = Math.max(64, Number(win.height) || 160);
    const maxR = Math.floor(Math.min(wNum, hNum) / 2);
    const opPct = Math.round(numIn(win.opacity, 0, 1, 1) * 100);
    const mode = ['solid', 'linear', 'radial'].indexOf(bg.mode) >= 0 ? bg.mode : 'solid';
    const imgOpPct = Math.round(numIn(bimg.opacity, 0, 1, 1) * 100);
    let h = '';
    h += '<div class="props-head"><div class="props-head-title">' + U.esc(t.name || '模板') + '<span class="tag' + (t.id === 'default' ? ' accent' : '') + '">' + (t.id === 'default' ? '默认模板' : '模板') + '</span></div></div>';
    h += '<div class="props-group-title">窗口</div>';
    h += '<div class="grid-2">';
    h += fieldHtml('窗口宽度', '<div class="inline-ctl"><input type="number" data-tpl-num="window.width" min="64" max="1920" step="1" value="' + U.esc(wNum) + '"><span class="unit">px</span></div>', base + '.window.width');
    h += fieldHtml('窗口高度', '<div class="inline-ctl"><input type="number" data-tpl-num="window.height" min="64" max="1920" step="1" value="' + U.esc(hNum) + '"><span class="unit">px</span></div>', base + '.window.height');
    h += '</div>';
    h += '<div class="grid-2">';
    h += fieldHtml('圆角', '<div class="inline-ctl"><input type="number" data-tpl-num="window.border_radius" min="0" max="' + maxR + '" step="1" value="' + U.esc(win.border_radius === undefined ? 0 : win.border_radius) + '"><span class="unit">px</span></div>', base + '.window.border_radius', '范围 0–' + maxR + ' px（不超过短边的一半）');
    h += fieldHtml('整体透明度', '<div class="inline-ctl"><input type="range" data-tpl-range="window.opacity" min="0" max="100" step="1" value="' + opPct + '"><input type="number" class="num-sm" data-tpl-num="window.opacityPct" min="0" max="100" step="1" value="' + opPct + '"><span class="unit">%</span></div>', base + '.window.opacity');
    h += '</div>';
    h += '<div class="props-group-title">背景</div>';
    h += fieldHtml('背景模式', '<div class="segmented">' + [['solid', '纯色'], ['linear', '线性渐变'], ['radial', '径向渐变']].map(function (o) {
      return '<button type="button" class="' + (mode === o[0] ? 'active' : '') + '" data-tpl-act="bg-mode" data-value="' + o[0] + '">' + o[1] + '</button>';
    }).join('') + '</div>', base + '.background.mode');
    if (mode === 'solid') {
      h += fieldHtml('颜色', colorCtlHtml('tpl', 'background.color', bg.color, '#161d24'), base + '.background.color', '支持 #RRGGBB 或 #RRGGBBAA（后两位为透明度）');
    } else {
      h += fieldHtml('起始色', colorCtlHtml('tpl', 'background.gradient.start_color', g.start_color, '#161d24'), base + '.background.gradient.start_color', '支持 #RRGGBB 或 #RRGGBBAA');
      h += fieldHtml('结束色', colorCtlHtml('tpl', 'background.gradient.end_color', g.end_color, '#0f1419'), base + '.background.gradient.end_color', '支持 #RRGGBB 或 #RRGGBBAA');
      if (mode === 'linear') {
        h += fieldHtml('角度 (°)', '<div class="inline-ctl"><input type="number" data-tpl-num="background.gradient.angle" min="0" max="360" step="1" value="' + U.esc(g.angle === undefined ? 0 : g.angle) + '"><span class="unit">°</span></div>', base + '.background.gradient.angle', '0° 表示从左到右，90° 表示从上到下');
      } else {
        h += '<div class="grid-2">';
        h += fieldHtml('中心 X (%)', '<input type="number" data-tpl-num="background.gradient.center_x" min="0" max="100" step="1" value="' + U.esc(g.center_x === undefined ? 50 : g.center_x) + '">', base + '.background.gradient.center_x');
        h += fieldHtml('中心 Y (%)', '<input type="number" data-tpl-num="background.gradient.center_y" min="0" max="100" step="1" value="' + U.esc(g.center_y === undefined ? 50 : g.center_y) + '">', base + '.background.gradient.center_y');
        h += '</div>';
        h += '<div class="field-hint" style="margin:-6px 0 10px">径向渐变从中心点开始，半径覆盖到窗口最远角</div>';
      }
    }
    h += fieldHtml('背景图',
      '<div class="asset-row"><div class="asset-thumb wide">' + (bimg.asset ? '<img src="' + U.esc(FD.api.assetUrl(bimg.asset)) + '" alt="" onerror="this.parentNode.textContent=\'无法预览\'">' : '无背景图') + '</div>' +
      '<div class="asset-meta"><span class="asset-name">' + (bimg.asset ? U.esc(bimg.asset) : '未设置背景图') + '</span>' +
      '<div class="asset-actions"><button type="button" class="btn btn-ghost btn-sm' + (assetUploadBusy ? ' loading' : '') + '" data-tpl-act="upload-template-bg" ' + (assetUploadBusy ? 'disabled' : '') + '><span class="spinner"></span><span class="btn-label">' + (bimg.asset ? '更换背景图' : '上传背景图') + '</span></button>' +
      (bimg.asset ? '<button type="button" class="btn btn-danger btn-sm" data-tpl-act="remove-template-bg">移除</button>' : '') +
      '</div></div></div>', base + '.background.image.asset', '以 cover 方式铺满窗口，叠加在纯色/渐变之上，不参与元素拖拽');
    h += fieldHtml('背景图透明度', '<div class="inline-ctl"><input type="range" data-tpl-range="background.image.opacity" min="0" max="100" step="1" value="' + imgOpPct + '"' + (bimg.asset ? '' : ' disabled') + '><input type="number" class="num-sm" data-tpl-num="background.image.opacityPct" min="0" max="100" step="1" value="' + imgOpPct + '"' + (bimg.asset ? '' : ' disabled') + '><span class="unit">%</span></div>', base + '.background.image.opacity');
    return h;
  }
  function renderProps() {
    if (!els.props) return;
    const t = getSelectedTemplate();
    if (!t) {
      els.props.innerHTML = '<div class="empty">暂无模板</div>';
      return;
    }
    const tab = ui().propTab === 'template' ? 'template' : 'element';
    const el = getSelectedElement();
    let h = '<div class="props-tabs">' +
      '<button type="button" class="props-tab' + (tab === 'element' ? ' active' : '') + '" data-tpl-act="prop-tab" data-value="element">元素属性</button>' +
      '<button type="button" class="props-tab' + (tab === 'template' ? ' active' : '') + '" data-tpl-act="prop-tab" data-value="template">模板设置</button>' +
      '</div>';
    if (tab === 'element') {
      if (!el) {
        h += '<div class="empty-state small"><div class="empty-plus">◇</div><div class="empty-title">未选中元素</div><p class="hint">点击画布中的元素以编辑属性；或使用画布上方工具栏添加元素。</p></div>';
      } else {
        h += elementPropsHtml(t, el);
      }
    } else {
      h += templatePropsHtml(t);
    }
    els.props.innerHTML = h;
  }

  /* ---------------- 模板库 / 工具栏 ---------------- */
  function renderLibrary() {
    if (!els.library) return;
    const list = templates();
    const cur = getSelectedTemplate();
    const curId = cur ? cur.id : null;
    let h = '<div class="card-head"><h2>模板库</h2><button type="button" class="btn btn-ghost btn-sm" data-tpl-act="new-template">＋ 新建</button></div>';
    h += '<div class="tpl-list">' + list.map(function (t) {
      return '<button type="button" class="tpl-item' + (t.id === curId ? ' active' : '') + '" data-tpl-act="select-template" data-id="' + U.esc(t.id) + '" title="' + U.esc(t.name || '') + '">' +
        '<span class="tpl-item-name">' + U.esc(t.name || t.id) + '</span>' + (t.id === 'default' ? '<span class="tag accent">默认</span>' : '') + '</button>';
    }).join('') + '</div>';
    h += '<div class="tpl-lib-actions">' +
      '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="copy-template"' + (curId ? '' : ' disabled') + '>复制</button>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="rename-template"' + (curId ? '' : ' disabled') + '>重命名</button>' +
      '<button type="button" class="btn btn-danger btn-sm" data-tpl-act="delete-template"' + (!curId || curId === 'default' ? ' disabled' : '') + ' title="' + (curId === 'default' ? '默认模板不可删除' : '删除模板') + '">删除</button>' +
      '</div>';
    h += '<div class="tpl-lib-tip">默认模板不可删除；被按钮使用的模板需先更换按钮模板后才能删除。所有修改仅作用于草稿。</div>';
    els.library.innerHTML = h;
  }
  function renderElementBar() {
    if (!els.elementBar) return;
    const t = getSelectedTemplate();
    const el = getSelectedElement();
    if (!t || !el) {
      els.elementBar.innerHTML = '<div class="element-bar-info muted">未选中元素 — 点击画布中的元素进行编辑，或从上方工具栏添加</div><div class="element-bar-actions"></div>';
      return;
    }
    const ei = elementIndex(t, el);
    const n = (t.elements || []).length;
    els.elementBar.innerHTML = '<div class="element-bar-info">已选中：<strong>' + U.esc(TYPE_NAMES[el.type] || el.type) + '</strong> <span class="muted mono">图层 ' + (ei + 1) + '/' + n + '</span></div>' +
      '<div class="element-bar-actions">' +
        '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="dup-element">复制</button>' +
        '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="layer-up"' + (ei >= n - 1 ? ' disabled' : '') + '>上移一层</button>' +
        '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="layer-down"' + (ei <= 0 ? ' disabled' : '') + '>下移一层</button>' +
        '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="layer-top"' + (ei >= n - 1 ? ' disabled' : '') + '>置顶</button>' +
        '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="layer-bottom"' + (ei <= 0 ? ' disabled' : '') + '>置底</button>' +
        '<button type="button" class="btn btn-danger btn-sm" data-tpl-act="del-element">删除</button>' +
      '</div>';
  }
  function renderPreviewMsgs() {
    if (!els.previewMsgs) return;
    const errs = ui().previewErrors || [];
    if (!errs.length) { els.previewMsgs.innerHTML = ''; return; }
    els.previewMsgs.innerHTML = '<div class="tpl-preview-errors"><strong>测试显示失败</strong><ul>' +
      errs.map(function (e) { return '<li>' + (e.path ? '<code>' + U.esc(e.path) + '</code>' : '') + U.esc(e.message || '') + '</li>'; }).join('') +
      '</ul></div>';
  }
  function updateTestBtn() {
    const btn = document.getElementById('tplTestBtn');
    if (!btn) return;
    const busy = !!ui().previewBusy;
    btn.classList.toggle('loading', busy);
    btn.disabled = busy || !getSelectedTemplate();
    const lbl = btn.querySelector('.btn-label');
    if (lbl) lbl.textContent = busy ? '显示中…' : '测试显示';
  }
  function renderAll() {
    if (!mounted) return;
    renderLibrary();
    renderElementBar();
    renderStage();
    renderProps();
    renderPreviewMsgs();
    updateTestBtn();
  }

  /* ---------------- 模板操作 ---------------- */
  function selectTemplate(id) {
    if (ui().selectedTemplateId === id) return;
    if (!templates().some(function (t) { return t.id === id; })) return;
    ui().selectedTemplateId = id;
    ui().selectedElementId = null;
    ui().propTab = 'element';
    ui().previewErrors = [];
    view.fitted = false;
    renderAll();
    if (ui().activeTab === 'templates') fitView();
  }
  function newTemplate() {
    const list = templates();
    const def = list.find(function (t) { return t.id === 'default'; }) || list[0] || U.builtinDefaultTemplate();
    let n = 1;
    const names = {};
    list.forEach(function (t) { names[t.name] = true; });
    while (names['新模板 ' + n]) n++;
    const tpl = U.deepClone(def);
    tpl.id = U.uuid();
    tpl.name = ('新模板 ' + n).slice(0, 30);
    tpl.elements = (Array.isArray(tpl.elements) ? tpl.elements : []).map(function (e) {
      const c = U.deepClone(e);
      c.id = U.uuid();
      return c;
    });
    list.push(tpl);
    ui().selectedTemplateId = tpl.id;
    ui().selectedElementId = null;
    ui().propTab = 'element';
    ui().previewErrors = [];
    view.fitted = false;
    FD.store.touch('template-new');
    renderAll();
    if (ui().activeTab === 'templates') fitView();
    FD.toast('已新建模板「' + tpl.name + '」', 'ok');
  }
  function copyTemplate() {
    const t = getSelectedTemplate();
    if (!t) return;
    const list = templates();
    const idx = list.indexOf(t);
    const copy = U.deepClone(t);
    copy.id = U.uuid();
    copy.name = (String(t.name || '') + ' 副本').slice(0, 30);
    copy.elements = (Array.isArray(copy.elements) ? copy.elements : []).map(function (e) {
      const c = U.deepClone(e);
      c.id = U.uuid();
      return c;
    });
    list.splice(idx + 1, 0, copy);
    ui().selectedTemplateId = copy.id;
    ui().selectedElementId = null;
    ui().propTab = 'element';
    ui().previewErrors = [];
    view.fitted = false;
    FD.store.touch('template-copy');
    renderAll();
    if (ui().activeTab === 'templates') fitView();
    FD.toast('已复制模板「' + copy.name + '」', 'ok');
  }
  async function renameTemplate() {
    const t = getSelectedTemplate();
    if (!t) return;
    const name = await FD.prompt({
      title: '重命名模板',
      label: '模板名称',
      value: t.name || '',
      maxlength: 30,
      placeholder: '1–30 个字符',
      confirmLabel: '保存名称',
      validate: function (v) {
        const s = String(v || '').trim();
        if (!s) return '模板名称不能为空';
        if (s.length > 30) return '模板名称最多 30 个字符';
        return '';
      }
    });
    if (name === null || name === undefined) return;
    const cur = getSelectedTemplate();
    if (!cur || cur.id !== t.id) return;
    cur.name = String(name).trim();
    FD.store.touch('template-rename');
    clearErrorAndSync(tplErrorPath('name'));
    renderLibrary();
    renderProps();
    FD.toast('已重命名为「' + cur.name + '」', 'ok');
  }
  async function deleteTemplate() {
    const t = getSelectedTemplate();
    if (!t) return;
    if (t.id === 'default') { FD.toast('默认模板不可删除', 'err'); return; }
    const buttons = (draft().menu && draft().menu.buttons) || [];
    const used = buttons.filter(function (b) { return b && b.action && b.action.template_id === t.id; });
    if (used.length) {
      const labels = used.map(function (b) { return String(b.label || '').trim() || '未命名按钮'; }).join('、');
      await FD.modal({
        title: '无法删除模板',
        message: '该模板正被按钮 ' + labels + ' 使用，请先更换模板',
        buttons: [{ label: '知道了', value: 'ok', kind: 'primary' }]
      });
      return;
    }
    const choice = await FD.modal({
      title: '删除模板',
      message: '确定要删除模板「' + (t.name || t.id) + '」吗？删除仅在「保存并应用」后生效。',
      buttons: [
        { label: '取消', value: 'cancel', kind: 'ghost' },
        { label: '删除', value: 'delete', kind: 'danger' }
      ]
    });
    if (choice !== 'delete') return;
    const list = templates();
    const idx = list.indexOf(t);
    if (idx < 0) return;
    list.splice(idx, 1);
    const next = list[Math.min(idx, list.length - 1)] || list[0] || null;
    ui().selectedTemplateId = next ? next.id : null;
    ui().selectedElementId = null;
    ui().propTab = 'element';
    ui().previewErrors = [];
    view.fitted = false;
    FD.store.clearErrorsByPrefix('reveal_templates.');
    FD.store.touch('template-delete');
    renderAll();
    if (ui().activeTab === 'templates') fitView();
    FD.toast('已删除模板「' + (t.name || t.id) + '」', 'ok');
  }

  /* ---------------- 元素操作 ---------------- */
  function addElement(type) {
    const t = getSelectedTemplate();
    if (!t) return;
    if (['name', 'text', 'random_prefix', 'image', 'svg'].indexOf(type) < 0) return;
    if (!Array.isArray(t.elements)) t.elements = [];
    const W = Math.max(64, Number(t.window && t.window.width) || 360);
    const H = Math.max(64, Number(t.window && t.window.height) || 160);
    const isMedia = type === 'image' || type === 'svg';
    const w = isMedia ? 160 : 240;
    const h = isMedia ? 120 : 80;
    const el = {
      id: U.uuid(), type: type,
      text: type === 'text' ? '静态文字' : '',
      x: Math.round((W - w) / 2), y: Math.round((H - h) / 2),
      width: w, height: h, rotation: 0, opacity: 1.0,
      font_family: 'Microsoft YaHei',
      font_size: type === 'name' ? 48 : 32,
      color: '#FFFFFF', bold: type === 'name', italic: false,
      halign: 'center', valign: 'middle', fit_mode: 'shrink',
      asset: null
    };
    t.elements.push(el);
    ui().selectedElementId = el.id;
    ui().propTab = 'element';
    FD.store.clearErrorsByPrefix('reveal_templates.');
    FD.store.touch('element-add');
    renderElementsInto();
    renderElementBar();
    renderProps();
    if (isMedia) FD.toast('已添加元素，请在右侧属性面板选择资源文件', 'info');
  }
  function duplicateElement() {
    const t = getSelectedTemplate();
    const el = getSelectedElement();
    if (!t || !el) return;
    const copy = U.deepClone(el);
    copy.id = U.uuid();
    copy.x = U.clamp((Number(copy.x) || 0) + 12, -4000, 4000);
    copy.y = U.clamp((Number(copy.y) || 0) + 12, -4000, 4000);
    const idx = elementIndex(t, el);
    t.elements.splice(idx + 1, 0, copy);
    ui().selectedElementId = copy.id;
    ui().propTab = 'element';
    FD.store.clearErrorsByPrefix('reveal_templates.');
    FD.store.touch('element-dup');
    renderElementsInto();
    renderElementBar();
    renderProps();
  }
  function deleteElement() {
    const t = getSelectedTemplate();
    const el = getSelectedElement();
    if (!t || !el) return;
    const idx = elementIndex(t, el);
    if (idx < 0) return;
    t.elements.splice(idx, 1);
    ui().selectedElementId = null;
    FD.store.clearErrorsByPrefix('reveal_templates.');
    FD.store.touch('element-del');
    renderElementsInto();
    renderElementBar();
    renderProps();
  }
  function moveLayer(delta) {
    const t = getSelectedTemplate();
    const el = getSelectedElement();
    if (!t || !el) return;
    const list = t.elements;
    const idx = list.indexOf(el);
    const ni = idx + delta;
    if (ni < 0 || ni >= list.length) return;
    list.splice(idx, 1);
    list.splice(ni, 0, el);
    FD.store.clearErrorsByPrefix('reveal_templates.');
    FD.store.touch('element-layer');
    renderElementsInto();
    renderElementBar();
    renderProps();
  }
  function moveLayerTo(where) {
    const t = getSelectedTemplate();
    const el = getSelectedElement();
    if (!t || !el) return;
    const list = t.elements;
    const idx = list.indexOf(el);
    const ni = where === 'top' ? list.length - 1 : 0;
    if (ni === idx) return;
    list.splice(idx, 1);
    list.splice(ni, 0, el);
    FD.store.clearErrorsByPrefix('reveal_templates.');
    FD.store.touch('element-layer');
    renderElementsInto();
    renderElementBar();
    renderProps();
  }

  /* ---------------- 拖拽 / 缩放 / 吸附 ---------------- */
  function attachWindowDrag(move, up) {
    const onMove = function (ev) { move(ev); };
    const onUp = function (ev) {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      up(ev);
    };
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
  }
  function bboxOf(el) {
    const rot = (Number(el.rotation) || 0) * Math.PI / 180;
    const w = Number(el.width) || 0, h = Number(el.height) || 0;
    const bw = Math.abs(w * Math.cos(rot)) + Math.abs(h * Math.sin(rot));
    const bh = Math.abs(w * Math.sin(rot)) + Math.abs(h * Math.cos(rot));
    const cx = (Number(el.x) || 0) + w / 2;
    const cy = (Number(el.y) || 0) + h / 2;
    return { left: cx - bw / 2, right: cx + bw / 2, top: cy - bh / 2, bottom: cy + bh / 2, cx: cx, cy: cy };
  }
  function renderGuides(guides) {
    if (!els.stage) return;
    const layer = els.stage.querySelector('.tpl-guides');
    if (!layer) return;
    if (!guides || !guides.length) { layer.innerHTML = ''; return; }
    layer.innerHTML = guides.map(function (g) {
      return g.axis === 'x'
        ? '<div class="tpl-guide v" style="left:' + g.pos + 'px"></div>'
        : '<div class="tpl-guide h" style="top:' + g.pos + 'px"></div>';
    }).join('');
  }
  function computeMoveSnap(t, el, nx, ny) {
    const W = Number(t.window && t.window.width) || 360;
    const H = Number(t.window && t.window.height) || 160;
    const th = 6 / view.zoom;
    const probe = { x: nx, y: ny, width: Number(el.width) || 0, height: Number(el.height) || 0, rotation: Number(el.rotation) || 0 };
    const bb = bboxOf(probe);
    const xTargets = [0, W / 2, W];
    const yTargets = [0, H / 2, H];
    (t.elements || []).forEach(function (o) {
      if (!o || o.id === el.id) return;
      const ob = bboxOf(o);
      xTargets.push(ob.left, ob.cx, ob.right);
      yTargets.push(ob.top, ob.cy, ob.bottom);
    });
    let dx = null, lineX = null;
    const xEdges = [bb.left, bb.cx, bb.right];
    xTargets.forEach(function (line) {
      xEdges.forEach(function (edge) {
        const d = line - edge;
        if (Math.abs(d) <= th && (dx === null || Math.abs(d) < Math.abs(dx))) { dx = d; lineX = line; }
      });
    });
    let dy = null, lineY = null;
    const yEdges = [bb.top, bb.cy, bb.bottom];
    yTargets.forEach(function (line) {
      yEdges.forEach(function (edge) {
        const d = line - edge;
        if (Math.abs(d) <= th && (dy === null || Math.abs(d) < Math.abs(dy))) { dy = d; lineY = line; }
      });
    });
    const guides = [];
    if (dx !== null) { nx += dx; guides.push({ axis: 'x', pos: lineX }); }
    if (dy !== null) { ny += dy; guides.push({ axis: 'y', pos: lineY }); }
    return { x: nx, y: ny, guides: guides };
  }
  function updateElementLive(el) {
    if (!els.stage) return;
    const node = els.stage.querySelector('.tpl-el[data-el-id="' + cssAttr(el.id) + '"]');
    if (node) {
      node.style.left = (Number(el.x) || 0) + 'px';
      node.style.top = (Number(el.y) || 0) + 'px';
      node.style.width = Math.max(1, Number(el.width) || 1) + 'px';
      node.style.height = Math.max(1, Number(el.height) || 1) + 'px';
      node.style.opacity = String(numIn(el.opacity, 0, 1, 1));
      node.style.transform = 'rotate(' + (Number(el.rotation) || 0) + 'deg)';
      node.innerHTML = elementInnerHtml(el);
    }
    const sel = els.stage.querySelector('.tpl-sel');
    if (sel && sel.getAttribute('data-sel-id') === el.id) {
      sel.style.left = (Number(el.x) || 0) + 'px';
      sel.style.top = (Number(el.y) || 0) + 'px';
      sel.style.width = Math.max(1, Number(el.width) || 1) + 'px';
      sel.style.height = Math.max(1, Number(el.height) || 1) + 'px';
      sel.style.transform = 'rotate(' + (Number(el.rotation) || 0) + 'deg)';
    }
  }
  function syncPropsFromElement(el) {
    if (!els.props) return;
    const set = function (sel, val) {
      const inp = els.props.querySelector(sel);
      if (inp && document.activeElement !== inp) inp.value = val;
    };
    set('[data-el-num="x"]', el.x);
    set('[data-el-num="y"]', el.y);
    set('[data-el-num="width"]', el.width);
    set('[data-el-num="height"]', el.height);
  }
  function startMoveDrag(e, el) {
    if (!getSelectedTemplate()) return;
    drag = {
      type: 'move', elId: el.id,
      startClientX: e.clientX, startClientY: e.clientY,
      origX: Number(el.x) || 0, origY: Number(el.y) || 0,
      zoom: view.zoom, guides: [], moved: false
    };
    attachWindowDrag(onDragMove, onDragEnd);
  }
  function startResizeDrag(e, dir, el) {
    const rad = (Number(el.rotation) || 0) * Math.PI / 180;
    const cos = Math.cos(rad), sin = Math.sin(rad);
    const dx = dir.indexOf('e') >= 0 ? 1 : (dir.indexOf('w') >= 0 ? -1 : 0);
    const dy = dir.indexOf('s') >= 0 ? 1 : (dir.indexOf('n') >= 0 ? -1 : 0);
    const w = Math.max(1, Number(el.width) || 1), h = Math.max(1, Number(el.height) || 1);
    const cx = (Number(el.x) || 0) + w / 2, cy = (Number(el.y) || 0) + h / 2;
    const offX = -dx * w / 2, offY = -dy * h / 2;
    const anchorX = cx + offX * cos - offY * sin;
    const anchorY = cy + offX * sin + offY * cos;
    drag = {
      type: 'resize', elId: el.id, dir: dir, dx: dx, dy: dy, cos: cos, sin: sin,
      anchorX: anchorX, anchorY: anchorY, startW: w, startH: h,
      zoom: view.zoom, stageRect: els.stage.getBoundingClientRect(), guides: [], moved: false
    };
    attachWindowDrag(onDragMove, onDragEnd);
  }
  function applyResizeMove(t, el, ev) {
    if (!drag) return;
    const px = (ev.clientX - drag.stageRect.left) / drag.zoom;
    const py = (ev.clientY - drag.stageRect.top) / drag.zoom;
    const vx = px - drag.anchorX, vy = py - drag.anchorY;
    const lx = vx * drag.cos + vy * drag.sin;
    const ly = -vx * drag.sin + vy * drag.cos;
    let newW = drag.dx !== 0 ? Math.max(1, lx * drag.dx) : drag.startW;
    let newH = drag.dy !== 0 ? Math.max(1, ly * drag.dy) : drag.startH;
    drag.guides = [];
    const rotated = Math.abs(drag.sin) > 0.0001 || Math.abs(drag.cos - 1) > 0.0001;
    if (!rotated) {
      const W = Number(t.window && t.window.width) || 360;
      const H = Number(t.window && t.window.height) || 160;
      const th = 6 / drag.zoom;
      if (drag.dx !== 0) {
        const movingEdge = drag.dx > 0 ? drag.anchorX + newW : drag.anchorX - newW;
        const targets = [0, W / 2, W];
        (t.elements || []).forEach(function (o) {
          if (!o || o.id === el.id) return;
          const ob = bboxOf(o);
          targets.push(ob.left, ob.cx, ob.right);
        });
        let best = null, line = null;
        targets.forEach(function (target) {
          const d = target - movingEdge;
          if (Math.abs(d) <= th && (best === null || Math.abs(d) < Math.abs(best))) { best = d; line = target; }
        });
        if (best !== null) {
          newW = drag.dx > 0 ? Math.max(1, newW + best) : Math.max(1, newW - best);
          drag.guides.push({ axis: 'x', pos: line });
        }
      }
      if (drag.dy !== 0) {
        const movingEdge = drag.dy > 0 ? drag.anchorY + newH : drag.anchorY - newH;
        const targets = [0, H / 2, H];
        (t.elements || []).forEach(function (o) {
          if (!o || o.id === el.id) return;
          const ob = bboxOf(o);
          targets.push(ob.top, ob.cy, ob.bottom);
        });
        let best = null, line = null;
        targets.forEach(function (target) {
          const d = target - movingEdge;
          if (Math.abs(d) <= th && (best === null || Math.abs(d) < Math.abs(best))) { best = d; line = target; }
        });
        if (best !== null) {
          newH = drag.dy > 0 ? Math.max(1, newH + best) : Math.max(1, newH - best);
          drag.guides.push({ axis: 'y', pos: line });
        }
      }
    }
    newW = U.round(U.clamp(newW, 1, 2000), 0);
    newH = U.round(U.clamp(newH, 1, 2000), 0);
    const centerX = drag.anchorX + (drag.dx * newW / 2) * drag.cos - (drag.dy * newH / 2) * drag.sin;
    const centerY = drag.anchorY + (drag.dx * newW / 2) * drag.sin + (drag.dy * newH / 2) * drag.cos;
    el.width = newW;
    el.height = newH;
    el.x = U.round(U.clamp(centerX - newW / 2, -4000, 4000), 0);
    el.y = U.round(U.clamp(centerY - newH / 2, -4000, 4000), 0);
    drag.moved = true;
  }
  function onDragMove(ev) {
    if (!drag) return;
    const el = findElementById(drag.elId);
    const t = getSelectedTemplate();
    if (!el || !t) return;
    if (drag.type === 'move') {
      const dx = (ev.clientX - drag.startClientX) / drag.zoom;
      const dy = (ev.clientY - drag.startClientY) / drag.zoom;
      if (Math.abs(dx) > 0.01 || Math.abs(dy) > 0.01) drag.moved = true;
      let nx = drag.origX + dx, ny = drag.origY + dy;
      const snap = computeMoveSnap(t, el, nx, ny);
      nx = snap.x; ny = snap.y;
      drag.guides = snap.guides;
      el.x = U.round(U.clamp(nx, -4000, 4000), 0);
      el.y = U.round(U.clamp(ny, -4000, 4000), 0);
    } else if (drag.type === 'resize') {
      applyResizeMove(t, el, ev);
    }
    updateElementLive(el);
    renderGuides(drag.guides);
    syncPropsFromElement(el);
  }
  function onDragEnd() {
    if (!drag) return;
    const d = drag;
    drag = null;
    renderGuides([]);
    if (d.moved) {
      FD.store.clearErrorsByPrefix('reveal_templates.');
      FD.store.touch('template-drag');
      const el = findElementById(d.elId);
      if (el) syncPropsFromElement(el);
    }
  }
  function onStagePointerDown(e) {
    if (e.button !== 0) return;
    if (!getSelectedTemplate()) return;
    const handle = e.target.closest && e.target.closest('.tpl-handle');
    if (handle) {
      e.stopPropagation();
      e.preventDefault();
      const el = getSelectedElement();
      if (!el) return;
      startResizeDrag(e, handle.getAttribute('data-handle'), el);
      return;
    }
    const elNode = e.target.closest && e.target.closest('.tpl-el');
    if (elNode) {
      e.stopPropagation();
      e.preventDefault();
      const id = elNode.getAttribute('data-el-id');
      const el = findElementById(id);
      if (!el) return;
      if (ui().selectedElementId !== id) {
        ui().selectedElementId = id;
        ui().propTab = 'element';
        renderElementsInto();
        renderElementBar();
        renderProps();
      }
      startMoveDrag(e, el);
    }
  }
  function onViewportWheel(e) {
    if (!els.viewport || !els.viewport.contains(e.target)) return;
    if (!getSelectedTemplate()) return;
    e.preventDefault();
    const rect = els.viewport.getBoundingClientRect();
    const px = e.clientX - rect.left, py = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.1 : 1 / 1.1;
    zoomAt(view.zoom * factor, px, py);
  }
  function onViewportPointerDown(e) {
    if (e.button !== 0 && e.button !== 1) return;
    if (!getSelectedTemplate() || !els.viewport) return;
    if (e.target.closest && e.target.closest('.tpl-handle, .tpl-el')) return;
    e.preventDefault();
    const startX = e.clientX, startY = e.clientY;
    const origX = view.panX, origY = view.panY;
    let moved = false;
    const insideStage = !!(e.target.closest && e.target.closest('.tpl-stage'));
    els.viewport.classList.add('panning');
    attachWindowDrag(function (ev) {
      const dx = ev.clientX - startX, dy = ev.clientY - startY;
      if (Math.abs(dx) > 2 || Math.abs(dy) > 2) moved = true;
      if (moved) {
        view.panX = origX + dx;
        view.panY = origY + dy;
        applyView();
      }
    }, function () {
      els.viewport.classList.remove('panning');
      if (!moved && insideStage && ui().selectedElementId) {
        ui().selectedElementId = null;
        renderElementsInto();
        renderElementBar();
        renderProps();
      }
    });
  }
  function onKeyDown(e) {
    if (ui().activeTab !== 'templates') return;
    const tgt = e.target;
    const tag = (tgt && tgt.tagName ? tgt.tagName : '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select' || (tgt && tgt.isContentEditable)) return;
    if (!ui().selectedElementId) return;
    const map = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
    const mv = map[e.key];
    if (!mv) return;
    const el = getSelectedElement();
    if (!el) return;
    e.preventDefault();
    const step = e.shiftKey ? 10 : 1;
    el.x = U.clamp(Math.round((Number(el.x) || 0) + mv[0] * step), -4000, 4000);
    el.y = U.clamp(Math.round((Number(el.y) || 0) + mv[1] * step), -4000, 4000);
    FD.store.touch('element-nudge');
    clearErrorAndSync(elErrorPath('x'));
    clearErrorAndSync(elErrorPath('y'));
    updateElementLive(el);
    syncPropsFromElement(el);
  }

  /* ---------------- 属性输入处理 ---------------- */
  function restoreElInput(el, field, input) {
    if (field === 'opacityPct') input.value = Math.round(numIn(el.opacity, 0, 1, 1) * 100);
    else input.value = (el[field] === undefined || el[field] === null) ? '' : el[field];
  }
  function syncElPaired(el, field) {
    if (!els.props) return;
    const setVal = function (sel, val) {
      const inp = els.props.querySelector(sel);
      if (inp && document.activeElement !== inp) inp.value = val;
    };
    if (field === 'opacity' || field === 'opacityPct') {
      const pct = Math.round(numIn(el.opacity, 0, 1, 1) * 100);
      const r = els.props.querySelector('[data-el-range="opacity"]');
      if (r && document.activeElement !== r) r.value = String(pct);
      setVal('[data-el-num="opacityPct"]', pct);
    }
    if (['x', 'y', 'width', 'height', 'rotation'].indexOf(field) >= 0) {
      setVal('[data-el-num="' + field + '"]', el[field]);
    }
  }
  function applyElNumInput(el, field, input, isCommit) {
    const cfg = EL_NUM[field];
    if (!cfg) return;
    const raw = String(input.value === undefined || input.value === null ? '' : input.value).trim();
    const fieldEl = input.closest('.field');
    const path = elErrorPath(field === 'opacityPct' ? 'opacity' : field);
    if (raw === '' || !isFinite(Number(raw))) {
      if (isCommit) { restoreElInput(el, field, input); unmarkField(fieldEl); }
      else markField(fieldEl, '请输入数字');
      return;
    }
    let v = Number(raw);
    if (cfg.int && Math.floor(v) !== v) {
      if (!isCommit) { markField(fieldEl, '请输入整数'); return; }
      v = Math.round(v);
    }
    if (v < cfg.min || v > cfg.max) {
      if (!isCommit) { markField(fieldEl, '范围 ' + cfg.min + '–' + cfg.max); return; }
      v = U.clamp(v, cfg.min, cfg.max);
    }
    unmarkField(fieldEl);
    if (field === 'opacityPct') el.opacity = U.round(v / 100, 2);
    else if (field === 'rotation') el.rotation = U.round(v, 2);
    else el[field] = v;
    FD.store.touch('element-prop');
    clearErrorAndSync(path);
    syncElPaired(el, field);
    renderElementsInto();
    if (isCommit) input.value = v;
  }
  function restoreTplInput(t, field, input) {
    if (field === 'window.opacityPct') input.value = Math.round(numIn(getPath(t, 'window.opacity'), 0, 1, 1) * 100);
    else if (field === 'background.image.opacityPct') input.value = Math.round(numIn(getPath(t, 'background.image.opacity'), 0, 1, 1) * 100);
    else {
      const cur = getPath(t, field);
      input.value = (cur === undefined || cur === null) ? '' : cur;
    }
  }
  function syncTplPaired(t, field) {
    if (!els.props) return;
    const setVal = function (sel, val) {
      const inp = els.props.querySelector(sel);
      if (inp && document.activeElement !== inp) inp.value = val;
    };
    if (field === 'window.opacity') {
      const pct = Math.round(numIn(getPath(t, 'window.opacity'), 0, 1, 1) * 100);
      const r = els.props.querySelector('[data-tpl-range="window.opacity"]');
      if (r && document.activeElement !== r) r.value = String(pct);
      setVal('[data-tpl-num="window.opacityPct"]', pct);
    }
    if (field === 'background.image.opacity') {
      const pct = Math.round(numIn(getPath(t, 'background.image.opacity'), 0, 1, 1) * 100);
      const r = els.props.querySelector('[data-tpl-range="background.image.opacity"]');
      if (r && document.activeElement !== r) r.value = String(pct);
      setVal('[data-tpl-num="background.image.opacityPct"]', pct);
    }
  }
  function applyTplNumInput(t, field, input, isCommit) {
    const cfg = tplRange(t, field);
    if (!cfg) return;
    const raw = String(input.value === undefined || input.value === null ? '' : input.value).trim();
    const fieldEl = input.closest('.field');
    const pathField = field === 'window.opacityPct' ? 'window.opacity'
      : (field === 'background.image.opacityPct' ? 'background.image.opacity' : field);
    const path = tplErrorPath(pathField);
    if (raw === '' || !isFinite(Number(raw))) {
      if (isCommit) { restoreTplInput(t, field, input); unmarkField(fieldEl); }
      else markField(fieldEl, '请输入数字');
      return;
    }
    let v = Number(raw);
    if (cfg.int && Math.floor(v) !== v) {
      if (!isCommit) { markField(fieldEl, '请输入整数'); return; }
      v = Math.round(v);
    }
    if (v < cfg.min || v > cfg.max) {
      if (!isCommit) { markField(fieldEl, '范围 ' + cfg.min + '–' + cfg.max); return; }
      v = U.clamp(v, cfg.min, cfg.max);
    }
    unmarkField(fieldEl);
    if (field === 'window.opacityPct') setPath(t, 'window.opacity', U.round(v / 100, 2));
    else if (field === 'background.image.opacityPct') setPath(t, 'background.image.opacity', U.round(v / 100, 2));
    else if (field === 'background.gradient.angle') setPath(t, field, U.round(v, 2));
    else setPath(t, field, v);
    FD.store.touch('template-prop');
    clearErrorAndSync(path);
    if (field === 'window.opacityPct') syncTplPaired(t, 'window.opacity');
    else if (field === 'background.image.opacityPct') syncTplPaired(t, 'background.image.opacity');
    else if (field === 'window.opacity' || field === 'background.image.opacity') syncTplPaired(t, field);
    if (field === 'window.width' || field === 'window.height') {
      const br = els.props.querySelector('[data-tpl-num="window.border_radius"]');
      if (br) {
        const r = tplRange(t, 'window.border_radius');
        br.max = String(r.max);
      }
    }
    updateBackgroundImageDom();
    if (isCommit) input.value = v;
  }
  function applyElColorText(el, field, input) {
    const raw = String(input.value || '').trim();
    const fieldEl = input.closest('.field');
    if (U.isHexColor(raw)) {
      el[field] = raw;
      unmarkField(fieldEl);
      FD.store.touch('element-color');
      clearErrorAndSync(elErrorPath(field));
      const picker = els.props.querySelector('[data-el-color-picker="' + field + '"]');
      if (picker) picker.value = U.pickerHex(raw, '#ffffff');
      renderElementsInto();
    } else {
      markField(fieldEl, '格式： #RRGGBB 或 #RRGGBBAA');
    }
  }
  function applyElColorPicker(el, field, input) {
    const hex = String(input.value || '').toUpperCase();
    if (!U.isHexColor(hex)) return;
    el[field] = hex;
    const txt = els.props.querySelector('[data-el-color-text="' + field + '"]');
    if (txt) txt.value = hex;
    const fieldEl = input.closest('.field');
    if (fieldEl) unmarkField(fieldEl);
    FD.store.touch('element-color');
    clearErrorAndSync(elErrorPath(field));
    renderElementsInto();
  }
  function applyTplColorText(t, path, input) {
    const raw = String(input.value || '').trim();
    const fieldEl = input.closest('.field');
    if (U.isHexColor(raw)) {
      setPath(t, path, raw);
      unmarkField(fieldEl);
      FD.store.touch('template-color');
      clearErrorAndSync(tplErrorPath(path));
      const picker = els.props.querySelector('[data-tpl-color-picker="' + path + '"]');
      if (picker) picker.value = U.pickerHex(raw, '#161d24');
      updateBackgroundImageDom();
    } else {
      markField(fieldEl, '格式： #RRGGBB 或 #RRGGBBAA');
    }
  }
  function applyTplColorPicker(t, path, input) {
    const hex = String(input.value || '').toUpperCase();
    if (!U.isHexColor(hex)) return;
    setPath(t, path, hex);
    const txt = els.props.querySelector('[data-tpl-color-text="' + path + '"]');
    if (txt) txt.value = hex;
    const fieldEl = input.closest('.field');
    if (fieldEl) unmarkField(fieldEl);
    FD.store.touch('template-color');
    clearErrorAndSync(tplErrorPath(path));
    updateBackgroundImageDom();
  }
  function onPropsInput(e) {
    const t = getSelectedTemplate();
    if (!t) return;
    const target = e.target;
    if (!target || !target.matches) return;
    const el = getSelectedElement();
    if (target.matches('[data-el-num]') && el) {
      applyElNumInput(el, target.getAttribute('data-el-num'), target, false);
      return;
    }
    if (target.matches('[data-el-range="opacity"]') && el) {
      const pct = U.clamp(Number(target.value) || 0, 0, 100);
      el.opacity = U.round(pct / 100, 2);
      FD.store.touch('element-opacity');
      clearErrorAndSync(elErrorPath('opacity'));
      syncElPaired(el, 'opacity');
      renderElementsInto();
      return;
    }
    if (target.matches('[data-el-text]') && el) {
      el.text = target.value;
      FD.store.touch('element-text');
      clearErrorAndSync(elErrorPath('text'));
      renderElementsInto();
      return;
    }
    if (target.matches('[data-el-color-picker]') && el) {
      applyElColorPicker(el, target.getAttribute('data-el-color-picker'), target);
      return;
    }
    if (target.matches('[data-el-color-text]') && el) {
      applyElColorText(el, target.getAttribute('data-el-color-text'), target);
      return;
    }
    if (target.matches('[data-tpl-num]')) {
      applyTplNumInput(t, target.getAttribute('data-tpl-num'), target, false);
      return;
    }
    if (target.matches('[data-tpl-range]')) {
      const field = target.getAttribute('data-tpl-range');
      const pct = U.clamp(Number(target.value) || 0, 0, 100);
      if (field === 'window.opacity') setPath(t, 'window.opacity', U.round(pct / 100, 2));
      else if (field === 'background.image.opacity') setPath(t, 'background.image.opacity', U.round(pct / 100, 2));
      FD.store.touch('template-prop');
      clearErrorAndSync(tplErrorPath(field));
      syncTplPaired(t, field);
      updateBackgroundImageDom();
      return;
    }
    if (target.matches('[data-tpl-color-picker]')) {
      applyTplColorPicker(t, target.getAttribute('data-tpl-color-picker'), target);
      return;
    }
    if (target.matches('[data-tpl-color-text]')) {
      applyTplColorText(t, target.getAttribute('data-tpl-color-text'), target);
      return;
    }
  }
  function onPropsChange(e) {
    const t = getSelectedTemplate();
    if (!t) return;
    const target = e.target;
    if (!target || !target.matches) return;
    const el = getSelectedElement();
    if (target.matches('[data-el-num]') && el) {
      applyElNumInput(el, target.getAttribute('data-el-num'), target, true);
      return;
    }
    if (target.matches('[data-tpl-num]')) {
      applyTplNumInput(t, target.getAttribute('data-tpl-num'), target, true);
      return;
    }
    if (target.matches('[data-el-color-text]') && el) {
      const field = target.getAttribute('data-el-color-text');
      const raw = String(target.value || '').trim();
      if (U.isHexColor(raw)) {
        el[field] = raw.toUpperCase();
        target.value = el[field];
        renderElementsInto();
      } else {
        target.value = typeof el[field] === 'string' ? el[field] : '';
        unmarkField(target.closest('.field'));
      }
      return;
    }
    if (target.matches('[data-tpl-color-text]')) {
      const path = target.getAttribute('data-tpl-color-text');
      const raw = String(target.value || '').trim();
      if (U.isHexColor(raw)) {
        setPath(t, path, raw.toUpperCase());
        target.value = raw.toUpperCase();
        updateBackgroundImageDom();
      } else {
        const cur = getPath(t, path);
        target.value = typeof cur === 'string' ? cur : '';
        unmarkField(target.closest('.field'));
      }
      return;
    }
    if (target.matches('[data-el-color-picker]') && el) {
      applyElColorPicker(el, target.getAttribute('data-el-color-picker'), target);
      return;
    }
    if (target.matches('[data-tpl-color-picker]')) {
      applyTplColorPicker(t, target.getAttribute('data-tpl-color-picker'), target);
      return;
    }
    if (target.matches('[data-el-select]') && el) {
      const field = target.getAttribute('data-el-select');
      if (field === 'font_family') { el.font_family = target.value; clearErrorAndSync(elErrorPath('font_family')); }
      else if (field === 'fit_mode') { el.fit_mode = target.value; clearErrorAndSync(elErrorPath('fit_mode')); }
      FD.store.touch('element-select');
      renderElementsInto();
      return;
    }
    if (target.matches('[data-el-check]') && el) {
      const field = target.getAttribute('data-el-check');
      if (field === 'bold' || field === 'italic') {
        el[field] = !!target.checked;
        FD.store.touch('element-style');
        renderElementsInto();
      }
    }
  }

  /* ---------------- 上传 ---------------- */
  function triggerUpload(kind, elId) {
    if (!els.assetFile) return;
    let accept = '.png,.jpg,.jpeg,.webp,.gif,.bmp';
    if (kind === 'svg') accept = '.svg';
    else if (kind === 'font') accept = '.ttf,.otf';
    pendingUpload = { kind: kind, elId: elId || null };
    els.assetFile.setAttribute('accept', accept);
    els.assetFile.value = '';
    els.assetFile.click();
  }
  async function handleFontUpload(file) {
    const selEl = getSelectedElement();
    const targetElId = selEl ? selEl.id : null;
    fontUploadBusy = true;
    renderProps();
    const res = await FD.api.uploadAsset('font', file);
    if (!res.ok || !res.data || res.data.ok !== true || !res.data.asset) {
      fontUploadBusy = false;
      renderProps();
      FD.toast('字体上传失败：' + (res.error || (res.data && res.data.error) || '请稍后重试'), 'err');
      return;
    }
    const asset = res.data.asset;
    const d = draft();
    d.fonts = Array.isArray(d.fonts) ? d.fonts : [];
    if (!d.fonts.some(function (f) { return f && f.asset === asset; })) {
      d.fonts.push({ asset: asset, name: file.name || asset });
    }
    FD.store.touch('font-import');
    await ensureFonts(true);
    fontUploadBusy = false;
    const merged = mergedImportedFonts();
    const found = merged.find(function (f) { return f.asset === asset; });
    const family = found ? (found.family || found.name) : String(file.name || asset).replace(/\.[^.]+$/, '');
    const el = findElementById(targetElId);
    if (el) {
      el.font_family = family;
      FD.store.touch('element-font');
    }
    renderProps();
    renderElementsInto();
    FD.toast('字体「' + family + '」已导入，保存并应用后生效', 'ok');
  }
  async function onAssetFilePicked() {
    const input = els.assetFile;
    const file = input.files && input.files[0];
    input.value = '';
    const job = pendingUpload;
    pendingUpload = null;
    if (!file || !job) return;
    if (file.size > 20 * 1024 * 1024) { FD.toast('文件大小不能超过 20MB', 'err'); return; }
    const name = file.name || '';
    if (job.kind === 'font') {
      if (!/\.(ttf|otf)$/i.test(name)) { FD.toast('字体仅支持 .ttf / .otf 文件', 'err'); return; }
      await handleFontUpload(file);
      return;
    }
    if (job.kind === 'svg') {
      if (!/\.svg$/i.test(name)) { FD.toast('SVG 元素仅接受 .svg 文件', 'err'); return; }
    } else if (job.kind === 'image') {
      if (/\.svg$/i.test(name)) { FD.toast('图片元素不接受 .svg 文件，请使用 SVG 元素', 'err'); return; }
      if (!/\.(png|jpe?g|webp|gif|bmp)$/i.test(name)) { FD.toast('图片仅支持 PNG / JPG / JPEG / WEBP / GIF / BMP', 'err'); return; }
    } else if (job.kind === 'template_bg') {
      if (!/\.(png|jpe?g|webp|gif|bmp)$/i.test(name)) { FD.toast('模板背景图仅支持 PNG / JPG / JPEG / WEBP / GIF / BMP', 'err'); return; }
    }
    assetUploadBusy = true;
    renderProps();
    const res = await FD.api.uploadAsset(job.kind, file);
    assetUploadBusy = false;
    if (!res.ok || !res.data || res.data.ok !== true || !res.data.asset) {
      renderProps();
      FD.toast('上传失败：' + (res.error || (res.data && res.data.error) || '请稍后重试'), 'err');
      return;
    }
    const asset = res.data.asset;
    const t = getSelectedTemplate();
    if (!t) { renderProps(); return; }
    if (job.kind === 'template_bg') {
      if (!t.background || typeof t.background !== 'object') t.background = {};
      if (!t.background.image || typeof t.background.image !== 'object') t.background.image = { asset: null, opacity: 1.0 };
      t.background.image.asset = asset;
      if (typeof t.background.image.opacity !== 'number' || !isFinite(t.background.image.opacity)) t.background.image.opacity = 1.0;
      FD.store.touch('template-bg');
      clearErrorAndSync(tplErrorPath('background.image.asset'));
      renderProps();
      updateBackgroundImageDom();
      FD.toast('模板背景图已更新', 'ok');
      return;
    }
    const el = findElementById(job.elId) || (ui().selectedElementId ? getSelectedElement() : null);
    if (!el) { renderProps(); return; }
    el.asset = asset;
    FD.store.touch('element-asset');
    clearErrorAndSync(elErrorPath('asset'));
    renderElementsInto();
    renderProps();
    FD.toast(job.kind === 'svg' ? 'SVG 资源已更新' : '图片资源已更新', 'ok');
  }
  function removeTemplateBg() {
    const t = getSelectedTemplate();
    if (!t) return;
    if (!t.background) t.background = {};
    if (!t.background.image) t.background.image = { asset: null, opacity: 1.0 };
    if (!t.background.image.asset) return;
    t.background.image.asset = null;
    FD.store.touch('template-bg-remove');
    clearErrorAndSync(tplErrorPath('background.image.asset'));
    updateBackgroundImageDom();
    renderProps();
    FD.toast('已移除模板背景图', 'ok');
  }

  /* ---------------- 测试显示 ---------------- */
  async function testReveal() {
    const t = getSelectedTemplate();
    if (!t) return;
    const s = ui();
    if (s.previewBusy) return;
    s.previewBusy = true;
    s.previewErrors = [];
    updateTestBtn();
    renderPreviewMsgs();
    const res = await FD.api.previewReveal(U.deepClone(t));
    s.previewBusy = false;
    if (res.ok && res.data && res.data.ok) {
      updateTestBtn();
      FD.toast('已在屏幕中央显示测试展示窗（约 3 秒后自动关闭）', 'ok');
    } else {
      let errs = [];
      if (res.data && Array.isArray(res.data.errors) && res.data.errors.length) {
        errs = res.data.errors.map(function (e) {
          return { path: e.path || '', message: e.message || e.error || String(e) };
        });
      } else {
        errs = [{ path: '', message: (res.data && res.data.error) || res.error || '测试显示失败' }];
      }
      s.previewErrors = errs;
      updateTestBtn();
      renderPreviewMsgs();
      FD.toast('测试显示失败：' + (errs[0].message || '未知错误'), 'err');
    }
  }

  /* ---------------- 事件分发 ---------------- */
  function clearTplErrors(fields) {
    fields.forEach(function (f) { clearErrorAndSync(tplErrorPath(f)); });
  }
  function onRootClick(e) {
    const btn = e.target.closest && e.target.closest('[data-tpl-act]');
    if (!btn || !els.root.contains(btn) || btn.disabled) return;
    const act = btn.getAttribute('data-tpl-act');
    const t = getSelectedTemplate();
    switch (act) {
      case 'select-template': selectTemplate(btn.getAttribute('data-id')); break;
      case 'new-template': newTemplate(); break;
      case 'copy-template': copyTemplate(); break;
      case 'rename-template': renameTemplate(); break;
      case 'delete-template': deleteTemplate(); break;
      case 'prop-tab':
        ui().propTab = btn.getAttribute('data-value') === 'template' ? 'template' : 'element';
        renderProps();
        break;
      case 'add-element': addElement(btn.getAttribute('data-type')); break;
      case 'dup-element': duplicateElement(); break;
      case 'del-element': deleteElement(); break;
      case 'layer-up': moveLayer(1); break;
      case 'layer-down': moveLayer(-1); break;
      case 'layer-top': moveLayerTo('top'); break;
      case 'layer-bottom': moveLayerTo('bottom'); break;
      case 'zoom-in': zoomBy(1.25); break;
      case 'zoom-out': zoomBy(1 / 1.25); break;
      case 'fit-view': fitView(); break;
      case 'test-reveal': testReveal(); break;
      case 'el-align': {
        const el = getSelectedElement();
        if (!el) break;
        const field = btn.getAttribute('data-field');
        const value = btn.getAttribute('data-value');
        if (field === 'halign' || field === 'valign') {
          el[field] = value;
          FD.store.touch('element-align');
          clearErrorAndSync(elErrorPath(field));
          renderElementsInto();
          renderProps();
        }
        break;
      }
      case 'import-font': triggerUpload('font'); break;
      case 'upload-element-asset': {
        const el = getSelectedElement();
        if (el) triggerUpload(el.type === 'svg' ? 'svg' : 'image', el.id);
        break;
      }
      case 'upload-template-bg': triggerUpload('template_bg'); break;
      case 'remove-template-bg': removeTemplateBg(); break;
      case 'retry-fonts': ensureFonts(true); break;
      case 'bg-mode': {
        if (!t) break;
        const mode = btn.getAttribute('data-value');
        if (['solid', 'linear', 'radial'].indexOf(mode) < 0 || (t.background && t.background.mode) === mode) break;
        if (!t.background || typeof t.background !== 'object') t.background = {};
        t.background.mode = mode;
        if (!t.background.gradient || typeof t.background.gradient !== 'object') {
          t.background.gradient = { start_color: '#161D24', end_color: '#0F1419', angle: 0, center_x: 50, center_y: 50 };
        }
        FD.store.touch('template-bg-mode');
        clearTplErrors(['background.mode', 'background.color', 'background.gradient.start_color', 'background.gradient.end_color', 'background.gradient.angle', 'background.gradient.center_x', 'background.gradient.center_y']);
        renderProps();
        updateBackgroundImageDom();
        break;
      }
      default: break;
    }
  }

  /* ---------------- 对外接口 ---------------- */
  function refresh() {
    if (!mounted) return;
    const list = templates();
    if (!list.some(function (t) { return t.id === ui().selectedTemplateId; })) {
      ui().selectedTemplateId = list.length ? list[0].id : null;
    }
    const t = getSelectedTemplate();
    if (t) {
      if (!Array.isArray(t.elements)) t.elements = [];
      if (!t.elements.some(function (e) { return e.id === ui().selectedElementId; })) ui().selectedElementId = null;
    } else {
      ui().selectedElementId = null;
    }
    renderAll();
    if (ui().activeTab === 'templates') {
      if (!view.fitted) fitView();
      else applyView();
    }
  }
  function onShow() {
    if (!mounted) return;
    ensureFonts(false);
    refresh();
  }
  function resetAll() {
    view.fitted = false;
    ui().previewErrors = [];
    refresh();
    if (ui().activeTab === 'templates') fitView();
  }
  function locateError(path) {
    const p = U.normPath(path);
    const parts = p.split('.');
    if (parts[0] !== 'reveal_templates') return;
    const idx = Number(parts[1]);
    if (!isFinite(idx) || String(parts[1]) === '') {
      ui().propTab = 'template';
      return;
    }
    const list = templates();
    const t = list[idx];
    if (!t) return;
    ui().selectedTemplateId = t.id;
    if (parts[2] === 'elements' && parts.length >= 4) {
      const ei = Number(parts[3]);
      if (isFinite(ei) && Array.isArray(t.elements) && t.elements[ei]) {
        ui().selectedElementId = t.elements[ei].id;
        ui().propTab = 'element';
      } else {
        ui().selectedElementId = null;
        ui().propTab = 'element';
      }
    } else if (parts[2] === 'window' || parts[2] === 'background' || parts[2] === 'name') {
      ui().selectedElementId = null;
      ui().propTab = 'template';
    }
    view.fitted = false;
  }
  function init(root) {
    els.root = root;
    root.innerHTML =
      '<div class="tpl-layout">' +
        '<aside class="card tpl-library" id="tplLibrary"></aside>' +
        '<div class="card tpl-canvas-card">' +
          '<div class="tpl-toolbar">' +
            '<div class="tpl-toolbar-group">' +
              '<span class="toolbar-label">添加元素</span>' +
              '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="add-element" data-type="name">＋ 姓名</button>' +
              '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="add-element" data-type="text">＋ 静态文字</button>' +
              '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="add-element" data-type="random_prefix">＋ 随机前缀播报</button>' +
              '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="add-element" data-type="image">＋ 图片</button>' +
              '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="add-element" data-type="svg">＋ SVG</button>' +
            '</div>' +
            '<div class="tpl-toolbar-group view-group">' +
              '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="zoom-out" title="缩小视图">−</button>' +
              '<input type="range" id="tplZoomSlider" data-view-zoom min="25" max="200" step="1" value="100" aria-label="画布视图缩放">' +
              '<span class="zoom-value mono" id="tplZoomValue">100%</span>' +
              '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="zoom-in" title="放大视图">＋</button>' +
              '<button type="button" class="btn btn-ghost btn-sm" data-tpl-act="fit-view">适应窗口</button>' +
              '<button type="button" class="btn btn-primary btn-sm" id="tplTestBtn" data-tpl-act="test-reveal"><span class="spinner"></span><span class="btn-label">测试显示</span></button>' +
            '</div>' +
          '</div>' +
          '<div class="tpl-elementbar" id="tplElementBar"></div>' +
          '<div class="tpl-viewport" id="tplViewport"><div class="tpl-stage" id="tplStage"></div></div>' +
          '<div class="tpl-preview-msgs" id="tplPreviewMsgs"></div>' +
          '<div class="tpl-hint">提示：拖动元素移动并自动吸附对齐参考线；拖动 8 个手柄缩放；方向键微调 1px（按住 Shift 为 10px）；拖动空白区域平移画布，滚轮缩放视图。预览使用示例数据：姓名「张三」、随机前缀「请 张三 同学回答」。</div>' +
        '</div>' +
        '<aside class="card tpl-props" id="tplProps"></aside>' +
      '</div>' +
      '<input type="file" id="tplAssetFile" hidden>';
    els.library = root.querySelector('#tplLibrary');
    els.elementBar = root.querySelector('#tplElementBar');
    els.viewport = root.querySelector('#tplViewport');
    els.stage = root.querySelector('#tplStage');
    els.previewMsgs = root.querySelector('#tplPreviewMsgs');
    els.props = root.querySelector('#tplProps');
    els.assetFile = root.querySelector('#tplAssetFile');
    els.zoomSlider = root.querySelector('#tplZoomSlider');
    root.addEventListener('click', onRootClick);
    els.viewport.addEventListener('wheel', onViewportWheel, { passive: false });
    els.viewport.addEventListener('pointerdown', onViewportPointerDown);
    els.stage.addEventListener('pointerdown', onStagePointerDown);
    els.props.addEventListener('input', onPropsInput);
    els.props.addEventListener('change', onPropsChange);
    els.assetFile.addEventListener('change', onAssetFilePicked);
    els.zoomSlider.addEventListener('input', function () {
      const z = U.clamp(Number(els.zoomSlider.value) / 100, 0.25, 2);
      const rect = els.viewport.getBoundingClientRect();
      if (rect.width > 0) zoomAt(z, rect.width / 2, rect.height / 2);
      else { view.zoom = z; applyView(); }
    });
    document.addEventListener('keydown', onKeyDown);
    mounted = true;
  }

  FD.templates = {
    init: init,
    refresh: refresh,
    onShow: onShow,
    resetAll: resetAll,
    locateError: locateError
  };
})();
