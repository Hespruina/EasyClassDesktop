/* FloDot 设置页 — 菜单编排编辑器（简易模式 / 完全自定义模式）
 *
 * 布局算法与 widgets_service/flodot/layout.py 保持一致：配置里存相对 1920×1080
 * 基准画布的比例，运行时按球所在屏幕统一缩放；按钮内容按 12→8px 字号阶梯适配。
 */
(function () {
  'use strict';
  const FD = window.FD = window.FD || {};
  const U = FD.util;

  /* ================= 常量 ================= */
  const BASE_W = 1920, BASE_H = 1080, MAX_FRAC = 0.9;
  const PAD = 3, FONT_BASE = 12, ICON_BASE = 24;
  const FONT_LADDER = [12, 11, 10, 9, 8];
  /* 与 Qt QFontMetricsF(微软雅黑 Bold) 实测的行高一致（基准像素） */
  const LINE_HEIGHTS = { 12: 16, 11: 15, 10: 14, 9: 12, 8: 10 };
  const SNAP_BASE = 6, PLACE_GAP = 8;
  const MIN_BUTTON_BASE = 8;
  const DEFAULT_RADIUS = 0.1875, DEFAULT_BW = 180 / 1920, DEFAULT_BH = 40 / 1080;
  const DEFAULT_CW = 180 / 1920, DEFAULT_CH = 80 / 1080;
  const EPS = 1e-9;

  function isNum(v) { return typeof v === 'number' && isFinite(v); }
  function num(v, d) { const n = Number(v); return isFinite(n) ? n : d; }
  function clamp(n, lo, hi) { return Math.min(hi, Math.max(lo, n)); }
  function round(n, digits) { const p = Math.pow(10, digits == null ? 2 : digits); return Math.round(Number(n) * p) / p; }

  /* ================= 纯函数模型（FD.menuModel） ================= */
  function menuMode(menu) { return menu && menu.mode === 'custom' ? 'custom' : 'simple'; }
  function simpleOf(menu) {
    const s = (menu && menu.simple) || {};
    return {
      rows: clamp(Math.round(num(s.rows, 2)), 1, 5),
      cols: clamp(Math.round(num(s.cols, 1)), 1, 5),
      bw: isNum(s.button_width) && s.button_width > 0 ? s.button_width : DEFAULT_BW,
      bh: isNum(s.button_height) && s.button_height > 0 ? s.button_height : DEFAULT_BH
    };
  }
  function simpleBase(menu) {
    const s = simpleOf(menu);
    const cellW = s.bw * BASE_W, cellH = s.bh * BASE_H;
    return { width: s.cols * cellW, height: s.rows * cellH, cols: s.cols, rows: s.rows, cellW: cellW, cellH: cellH };
  }
  function customOf(menu) {
    const c = (menu && menu.custom) || {};
    return {
      width: isNum(c.width) && c.width > 0 ? c.width : DEFAULT_CW,
      height: isNum(c.height) && c.height > 0 ? c.height : DEFAULT_CH
    };
  }
  function customBase(menu) { const c = customOf(menu); return { width: c.width * BASE_W, height: c.height * BASE_H }; }
  function menuBase(menu) { return menuMode(menu) === 'custom' ? customBase(menu) : simpleBase(menu); }
  function radiusFrac(menu) { return clamp(isNum(menu && menu.radius) ? menu.radius : DEFAULT_RADIUS, 0, 0.5); }
  function screenScale(w, h) {
    w = num(w, 0); h = num(h, 0);
    if (w <= 0 || h <= 0) return 1;
    return Math.min(w / BASE_W, h / BASE_H);
  }
  function runtimeMetrics(menu, scr) {
    scr = scr || currentScreen();
    const base = menuBase(menu);
    const s = screenScale(scr.width, scr.height);
    let k = 1;
    if (base.width > 0 && base.height > 0 && scr.width > 0 && scr.height > 0) {
      k = Math.min(1, MAX_FRAC * scr.width / (base.width * s), MAX_FRAC * scr.height / (base.height * s));
    }
    k = Math.max(0, k);
    const eff = s * k;
    const minSide = Math.min(base.width, base.height);
    return {
      baseW: base.width, baseH: base.height, cols: base.cols, rows: base.rows,
      cellW: base.cellW, cellH: base.cellH,
      scale: s, fit: k, eff: eff,
      pxW: Math.max(1, Math.round(base.width * eff)), pxH: Math.max(1, Math.round(base.height * eff)),
      radius: minSide * radiusFrac(menu) * eff
    };
  }

  /* ---- 文字测量与适配（与 layout.py 同算法） ---- */
  let measureCtx = null;
  function measureText(text, px) {
    if (!measureCtx) measureCtx = document.createElement('canvas').getContext('2d');
    measureCtx.font = 'bold ' + px + 'px "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", sans-serif';
    return measureCtx.measureText(String(text)).width;
  }
  function lineHeight(px) { return LINE_HEIGHTS[px] || Math.round(px * 1.33); }
  function wrapLines(text, px, maxW) {
    const lines = [];
    let cur = '';
    const chars = Array.from(String(text));
    for (let i = 0; i < chars.length; i++) {
      const ch = chars[i];
      const cand = cur + ch;
      if (measureText(cand, px) > maxW + 1e-6) {
        if (!cur) return null;
        lines.push(cur);
        cur = ch;
        if (measureText(cur, px) > maxW + 1e-6) return null;
      } else {
        cur = cand;
      }
    }
    if (cur) lines.push(cur);
    return lines.length ? lines : [''];
  }
  function fitButton(w, h, label, hasIcon) {
    const empty = { fits: true, font: 0, icon: 0, lines: [], line_widths: [], line_height: 0, block_w: 0, block_h: 0, inner_w: 0, inner_h: 0 };
    if (!(w > 0) || !(h > 0)) return Object.assign({}, empty, { fits: false });
    const innerW = w - 2 * PAD, innerH = h - 2 * PAD;
    if (innerW <= 0 || innerH <= 0) return Object.assign({}, empty, { fits: false, inner_w: innerW, inner_h: innerH });
    const text = String(label == null ? '' : label);
    let best = null;
    for (let i = 0; i < FONT_LADDER.length; i++) {
      const px = FONT_LADDER[i];
      const lh = lineHeight(px);
      const ipx = hasIcon ? Math.round(ICON_BASE * px / FONT_BASE) : 0;
      const lines = wrapLines(text, px, innerW);
      if (lines === null) {
        best = { fits: false, font: px, icon: ipx, lines: [], line_widths: [], line_height: lh, block_w: 0, block_h: 0, inner_w: innerW, inner_h: innerH };
        continue;
      }
      const widths = lines.map(function (l) { return measureText(l, px); });
      const blockW = Math.max.apply(null, [ipx].concat(widths));
      const blockH = ipx + lines.length * lh;
      const cand = {
        fits: blockW <= innerW + 1e-6 && blockH <= innerH + 1e-6,
        font: px, icon: ipx, lines: lines, line_widths: widths, line_height: lh,
        block_w: blockW, block_h: blockH, inner_w: innerW, inner_h: innerH
      };
      if (cand.fits) return cand;
      best = cand;
    }
    return best || Object.assign({}, empty, { fits: false, inner_w: innerW, inner_h: innerH });
  }

  /* ---- 按钮判定 ---- */
  function buttonValid(btn) {
    if (!btn || typeof btn !== 'object') return false;
    const label = typeof btn.label === 'string' ? btn.label.trim() : '';
    if (!label) return false;
    const a = btn.action || {};
    return ['open_app', 'shortcut', 'run', 'system'].indexOf(a.type) >= 0;
  }
  function buttonHasIcon(btn) {
    if (!btn || typeof btn !== 'object') return false;
    const ic = btn.icon || {};
    if (ic.mode === 'custom') return !!ic.asset;
    const a = btn.action || {};
    return ['open_app', 'run', 'system'].indexOf(a.type) >= 0;
  }
  function buttonLabel(btn) { return btn && typeof btn.label === 'string' ? btn.label.trim() : ''; }

  function shareRect(r) {
    if (!r || typeof r !== 'object') return null;
    const x = Number(r.x), y = Number(r.y), w = Number(r.w), h = Number(r.h);
    if (![x, y, w, h].every(isFinite)) return null;
    return { x: x, y: y, w: w, h: h };
  }
  function cellsBase(menu) {
    const sb = simpleBase(menu);
    const out = [];
    for (let r = 0; r < sb.rows; r++) {
      for (let c = 0; c < sb.cols; c++) {
        out.push({ index: r * sb.cols + c, x: c * sb.cellW, y: r * sb.cellH, w: sb.cellW, h: sb.cellH });
      }
    }
    return out;
  }
  function placedBase(menu) {
    const cb = customBase(menu);
    const buttons = (menu && menu.buttons) || [];
    const out = [];
    buttons.forEach(function (b, i) {
      const r = shareRect(b && b.rect);
      if (!r || r.w <= 0 || r.h <= 0) return;
      out.push({ index: i, x: r.x * cb.width, y: r.y * cb.height, w: r.w * cb.width, h: r.h * cb.height });
    });
    return out;
  }
  function rectsOverlap(a, b) {
    return Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x) > EPS && Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y) > EPS;
  }
  function rectToFracRaw(menu, r) {
    const cb = customBase(menu);
    return { x: r.x / cb.width, y: r.y / cb.height, w: r.w / cb.width, h: r.h / cb.height };
  }
  function rectToFracClamped(menu, r) {
    const cb = customBase(menu);
    const x = clamp(r.x / cb.width, 0, 1), y = clamp(r.y / cb.height, 0, 1);
    return {
      x: x, y: y,
      w: clamp(r.w / cb.width, 1e-9, 1 - x),
      h: clamp(r.h / cb.height, 1e-9, 1 - y)
    };
  }
  function maxBaseDims(scr) {
    scr = scr || currentScreen();
    const s = screenScale(scr.width, scr.height);
    return { maxW: MAX_FRAC * scr.width / s, maxH: MAX_FRAC * scr.height / s };
  }
  function visibleSimpleItems(menu) {
    const sb = simpleBase(menu);
    const cap = sb.cols * sb.rows;
    const out = [];
    ((menu && menu.buttons) || []).forEach(function (b, i) {
      if (i >= cap) return;
      if (!buttonValid(b)) return;
      out.push({ index: i, label: buttonLabel(b), hasIcon: buttonHasIcon(b) });
    });
    return out;
  }
  function stdSizeFits(menu, w, h) {
    const items = visibleSimpleItems(menu);
    for (let i = 0; i < items.length; i++) {
      if (!fitButton(w, h, items[i].label, items[i].hasIcon).fits) return false;
    }
    return true;
  }
  function seedCustomFromSimple(menu) {
    const sb = simpleBase(menu);
    menu.custom = { width: sb.width / BASE_W, height: sb.height / BASE_H };
    const buttons = menu.buttons || (menu.buttons = []);
    const cap = sb.cols * sb.rows;
    for (let i = 0; i < buttons.length && i < cap; i++) {
      const b = buttons[i];
      if (b && typeof b === 'object' && !b.rect) {
        b.rect = {
          x: (i % sb.cols) / sb.cols,
          y: Math.floor(i / sb.cols) / sb.rows,
          w: 1 / sb.cols,
          h: 1 / sb.rows
        };
      }
    }
  }

  /* ================= 屏幕信息 ================= */
  let screenInfo = null;
  function defaultScreen() {
    return {
      width: (window.screen && (window.screen.availWidth || window.screen.width)) || 1920,
      height: (window.screen && (window.screen.availHeight || window.screen.height)) || 1080,
      fallback: true
    };
  }
  function currentScreen() {
    if (screenInfo && screenInfo.width > 0 && screenInfo.height > 0) return screenInfo;
    return defaultScreen();
  }
  async function initScreen() {
    try {
      const res = await FD.api.getScreenInfo();
      const d = res && res.data;
      if (res && res.ok && d && d.ok !== false && Number(d.width) > 0 && Number(d.height) > 0) {
        screenInfo = { width: Number(d.width), height: Number(d.height), dpr: Number(d.dpr) || 1, name: d.name || '', fallback: false };
      } else {
        screenInfo = defaultScreen();
      }
    } catch (e) {
      screenInfo = defaultScreen();
    }
    return screenInfo;
  }
  async function refreshScreenInfo() {
    const before = currentScreen();
    const key = before.width + 'x' + before.height;
    await initScreen();
    const after = currentScreen();
    if (key !== after.width + 'x' + after.height && FD.store.draft) refresh();
  }

  FD.menuModel = {
    BASE_W: BASE_W, BASE_H: BASE_H, MAX_FRAC: MAX_FRAC, SNAP_BASE: SNAP_BASE, PLACE_GAP: PLACE_GAP,
    menuMode: menuMode, simpleOf: simpleOf, simpleBase: simpleBase, customOf: customOf, customBase: customBase,
    menuBase: menuBase, radiusFrac: radiusFrac, screenScale: screenScale, screen: currentScreen,
    runtimeMetrics: runtimeMetrics, fitButton: fitButton, measureText: measureText,
    buttonValid: buttonValid, buttonHasIcon: buttonHasIcon, cellsBase: cellsBase, placedBase: placedBase,
    rectsOverlap: rectsOverlap, maxBaseDims: maxBaseDims, stdSizeFits: stdSizeFits,
    rectToFracRaw: rectToFracRaw, rectToFracClamped: rectToFracClamped, shareRect: shareRect
  };

  /* ================= 编辑器状态 ================= */
  const state = {
    root: null,
    mounted: false,
    zoom: 1,
    drag: null,
    bgImage: { asset: null, src: null, w: 0, h: 0, status: 'idle' },
    dndId: null,
    immersive: false,
    immEl: null
  };
  let immersiveOrig = null;
  let resizeTimer = null;

  function draft() { return FD.store.draft; }
  function ui() { return FD.store.ui; }

  function errOf(path) {
    const exact = FD.store.getError(path);
    if (exact) return exact;
    const list = ui().errorList || [];
    for (let i = 0; i < list.length; i++) {
      if (list[i].path && list[i].path.indexOf(path + '.') === 0) return list[i].message;
    }
    return '';
  }
  function fieldErr(path) {
    const msg = errOf(path);
    return '<div class="field-error"' + (msg ? '' : ' hidden') + '>' + U.esc(msg) + '</div>';
  }
  function fieldErrClass(path) { return errOf(path) ? ' has-error' : ''; }

  function iconInfoFor(btn) {
    if (FD.app && typeof FD.app.iconInfoFor === 'function') return FD.app.iconInfoFor(btn);
    const ic = (btn && btn.icon) || {};
    if (ic.mode === 'custom') {
      return ic.asset ? { url: FD.api.assetUrl(ic.asset), text: btn.label || '图' } : null;
    }
    return null;
  }
  function smallIconHtml(btn) {
    const info = iconInfoFor(btn);
    const text = buttonLabel(btn) || '按';
    if (info && info.url) {
      return '<span class="icon-wrap sm"><img src="' + U.esc(info.url) + '" alt="" draggable="false"></span>';
    }
    return '<span class="icon-wrap sm no-img"><span class="icon-badge">' + U.esc(U.firstChar(text)) + '</span></span>';
  }

  /* ================= 画布渲染 ================= */
  function computeZoom(m) {
    if (state.immersive) {
      // 沉浸式编辑器：按舞台视口实测可用宽高缩放（首轮尚无 DOM 时用估算，refresh 会二次校正）
      const host = state.root && state.root.querySelector ? state.root.querySelector('[data-menu-stage-host]') : null;
      const availW = Math.max(200, ((host && host.clientWidth) ? host.clientWidth : (Math.max(480, (state.root && state.root.clientWidth) || 860) - 16)) - 40);
      const availH = Math.max(200, ((host && host.clientHeight) ? host.clientHeight : Math.max(280, (window.innerHeight || 840) - 450)) - 40);
      return Math.max(0.05, Math.min(1, availW / Math.max(1, m.pxW), availH / Math.max(1, m.pxH)));
    }
    // 卡片左右内边距 18×2 + 边框 2 + 舞台视口内边距 16×2 + 余量 ≈ 76
    const avail = Math.max(180, ((state.root && state.root.clientWidth) || 430) - 76);
    const maxH = 400;
    return Math.max(0.05, Math.min(1, avail / Math.max(1, m.pxW), maxH / Math.max(1, m.pxH)));
  }
  function colorCss(hex, opacity) {
    const v = String(hex || '').trim();
    const m = /^#([0-9a-fA-F]{6})([0-9a-fA-F]{2})?$/.exec(v);
    const op = clamp(num(opacity, 0.85), 0, 1);
    if (!m) return 'rgba(30,144,255,' + round(op, 3) + ')';
    const r = parseInt(m[1].slice(0, 2), 16), g = parseInt(m[1].slice(2, 4), 16), b = parseInt(m[1].slice(4, 6), 16);
    const a = m[2] ? parseInt(m[2], 16) / 255 : 1;
    return 'rgba(' + r + ',' + g + ',' + b + ',' + round(clamp(a * op, 0, 1), 3) + ')';
  }
  function syncBgImage() {
    const d = draft(); if (!d) return;
    const bg = d.background || {};
    const asset = (bg.image && bg.image.asset) || null;
    if (asset === state.bgImage.asset) return;
    state.bgImage = { asset: asset, src: asset ? FD.api.assetUrl(asset) : null, w: 0, h: 0, status: asset ? 'loading' : 'idle' };
    if (!asset) return;
    const token = state.bgImage;
    const img = new Image();
    img.onload = function () {
      if (state.bgImage !== token) return;
      token.w = img.naturalWidth || 1; token.h = img.naturalHeight || 1; token.status = 'ok';
      renderStageOnly();
    };
    img.onerror = function () {
      if (state.bgImage !== token) return;
      token.status = 'error';
      renderStageOnly();
    };
    img.src = token.src;
  }
  function bgLayersHtml(bg, pxW, pxH, z) {
    const op = clamp(num(bg.opacity, 0.85), 0, 1);
    let html = '<div class="me-bg-color" style="background:' + colorCss(bg.color, op) + '"></div>';
    const img = state.bgImage;
    if (img.asset && img.status === 'ok' && img.w > 0 && img.h > 0) {
      const st = (((bg.image || {}).states || {}).expanded) || {};
      const scale = clamp(num(st.scale, 1), 0.1, 5);
      const cover = Math.max(pxW / img.w, pxH / img.h) * scale;
      const wPx = img.w * cover, hPx = img.h * cover;
      const left = (pxW - wPx) / 2 + num(st.offset_x, 0);
      const top = (pxH - hPx) / 2 + num(st.offset_y, 0);
      html += '<img class="me-bg-image" src="' + U.esc(img.src) + '" alt="" draggable="false" style="left:' + round(left * z, 2) + 'px;top:' + round(top * z, 2) + 'px;width:' + round(wPx * z, 2) + 'px;height:' + round(hPx * z, 2) + 'px;opacity:' + op + '">';
    }
    return html;
  }
  function contentHtml(btn, baseW, baseH, k, forcePlaceholder) {
    const label = buttonLabel(btn);
    if (forcePlaceholder || !buttonValid(btn)) {
      const txt = label || '未命名';
      const flag = !label ? '缺标签' : (btn && btn.action && btn.action.type === 'none' ? '空动作' : '待配置');
      return '<span class="me-placeholder">' + U.esc(txt) + '</span><span class="me-flag">' + flag + '</span>';
    }
    const hasIcon = buttonHasIcon(btn);
    const fit = fitButton(baseW, baseH, label, hasIcon);
    if (!fit.lines || !fit.lines.length) {
      return '<span class="me-placeholder">' + U.esc(label) + '</span>';
    }
    if (!fit.fits) {
      return '<span class="me-placeholder">' + U.esc(label) + '</span><span class="me-flag warn">放不下</span>';
    }
    const blockW = fit.block_w * k, blockH = fit.block_h * k;
    let inner = '';
    if (hasIcon) {
      const ipx = fit.icon * k;
      const info = iconInfoFor(btn);
      const text = (info && info.text) || label || '图';
      if (info && info.url) {
        inner += '<img class="me-icon" src="' + U.esc(info.url) + '" alt="" draggable="false" style="width:' + round(ipx, 2) + 'px;height:' + round(ipx, 2) + 'px">';
      } else {
        inner += '<span class="me-icon me-icon-badge" style="width:' + round(ipx, 2) + 'px;height:' + round(ipx, 2) + 'px;font-size:' + round(ipx * 0.52, 2) + 'px;line-height:' + round(ipx, 2) + 'px">' + U.esc(U.firstChar(text)) + '</span>';
      }
    }
    (fit.lines || []).forEach(function (line) {
      inner += '<span class="me-line" style="font-size:' + round(fit.font * k, 2) + 'px;line-height:' + round(fit.line_height * k, 2) + 'px;height:' + round(fit.line_height * k, 2) + 'px">' + U.esc(line) + '</span>';
    });
    return '<span class="me-content-box" style="width:' + round(blockW, 2) + 'px;height:' + round(blockH, 2) + 'px">' + inner + '</span>';
  }
  function handlesHtml(kind) {
    return ['nw', 'n', 'ne', 'e', 'se', 's', 'sw', 'w'].map(function (h) {
      return '<span class="me-handle" data-' + kind + '-handle="' + h + '"></span>';
    }).join('');
  }
  function stageHtml(menu, m, d) {
    const z = state.zoom;
    const k = m.eff * z;
    const base = menuBase(menu);
    const cssW = round(base.width * k, 2), cssH = round(base.height * k, 2);
    const radiusBase = Math.min(base.width, base.height) * radiusFrac(menu);
    const radiusCss = round(radiusBase * k, 2);
    const mode = menuMode(menu);
    const buttons = (menu && menu.buttons) || [];
    const selId = ui().selectedButtonId;
    const drag = state.drag;
    const invalidIdx = drag && drag.invalid && typeof drag.index === 'number' ? drag.index : -1;
    const bg = d.background || {};
    let html = '';
    html += '<div class="me-stage" id="menuStage" data-menu-stage="1" style="width:' + cssW + 'px;height:' + cssH + 'px">';
    html += '<div class="me-window" data-menu-window="1" style="width:' + cssW + 'px;height:' + cssH + 'px">';
    html += '<div class="me-bg-clip" style="border-radius:' + radiusCss + 'px">' + bgLayersHtml(bg, m.pxW, m.pxH, z) + '</div>';
    html += '<div class="me-outline" style="border-radius:' + radiusCss + 'px"></div>';
    html += '<div class="me-content">';
    if (mode === 'simple') {
      const sb = simpleBase(menu);
      const cells = cellsBase(menu);
      for (let c = 1; c < sb.cols; c++) {
        html += '<div class="me-sep me-sep-v" style="left:' + round(c * sb.cellW * k, 2) + 'px;top:0;height:' + cssH + 'px"></div>';
      }
      for (let r = 1; r < sb.rows; r++) {
        html += '<div class="me-sep me-sep-h" style="top:' + round(r * sb.cellH * k, 2) + 'px;left:0;width:' + cssW + 'px"></div>';
      }
      cells.forEach(function (cell) {
        const style = 'left:' + round(cell.x * k, 2) + 'px;top:' + round(cell.y * k, 2) + 'px;width:' + round(cell.w * k, 2) + 'px;height:' + round(cell.h * k, 2) + 'px';
        const idx = cell.index;
        const b = idx < buttons.length ? buttons[idx] : null;
        if (!b || typeof b !== 'object') {
          const row = Math.floor(idx / sb.cols), col = idx % sb.cols;
          const selEmpty = ui().emptyCell && ui().emptyCell.row === row && ui().emptyCell.col === col;
          html += '<div class="me-cell me-cell-empty' + (selEmpty ? ' selected' : '') + '" data-empty-row="' + row + '" data-empty-col="' + col + '" style="' + style + '" title="空白格，点击添加按钮"><span class="me-cell-plus">＋</span></div>';
        } else {
          const sel = selId === b.id;
          const cls = 'me-cell me-cell-btn' + (sel ? ' selected' : '') + (buttonValid(b) ? '' : ' is-inert');
          html += '<div class="' + cls + '" data-menu-btn="' + idx + '" style="' + style + '" title="' + U.esc(buttonLabel(b) || '未命名按钮') + '">' + contentHtml(b, cell.w, cell.h, k) + '</div>';
        }
      });
    } else {
      placedBase(menu).forEach(function (it) {
        const idx = it.index;
        const b = buttons[idx];
        if (!b) return;
        const sel = selId === b.id;
        const invalid = idx === invalidIdx;
        const cls = 'me-btn' + (sel ? ' selected' : '') + (buttonValid(b) ? '' : ' is-inert') + (invalid ? ' invalid' : '');
        html += '<div class="' + cls + '" data-menu-btn="' + idx + '" style="left:' + round(it.x * k, 2) + 'px;top:' + round(it.y * k, 2) + 'px;width:' + round(it.w * k, 2) + 'px;height:' + round(it.h * k, 2) + 'px" title="' + U.esc(buttonLabel(b) || '未命名按钮') + '">' + contentHtml(b, it.w, it.h, k) + (sel ? handlesHtml('btn') : '') + '</div>';
      });
      if (drag && drag.guides && drag.guides.length) {
        drag.guides.forEach(function (g) {
          if (g.axis === 'v') html += '<div class="me-guide me-guide-v" style="left:' + round(g.pos * k, 1) + 'px;top:0;height:' + cssH + 'px"></div>';
          else html += '<div class="me-guide me-guide-h" style="top:' + round(g.pos * k, 1) + 'px;left:0;width:' + cssW + 'px"></div>';
        });
      }
    }
    html += '</div>';
    html += '<span class="me-radius-handle" data-radius-handle="1" title="拖动调整圆角" style="left:' + round(radiusBase * k, 2) + 'px;top:' + round(radiusBase * k, 2) + 'px"></span>';
    if (mode === 'custom') html += handlesHtml('win');
    html += '</div></div>';
    return html;
  }
  function sizeHintText(menu, m, scr) {
    const pctW = scr.width > 0 ? Math.round((m.pxW / scr.width) * 100) : 0;
    const pctH = scr.height > 0 ? Math.round((m.pxH / scr.height) * 100) : 0;
    let extra = '';
    if (menuMode(menu) === 'simple') {
      const sb = simpleBase(menu);
      extra = ' · ' + sb.cols + ' 列 × ' + sb.rows + ' 行';
    }
    return m.pxW + ' × ' + m.pxH + ' px · 占屏 ' + pctW + '% × ' + pctH + '%' + extra;
  }

  function firstVisibleButton(menu, sb) {
    const buttons = (menu && menu.buttons) || [];
    const cap = sb.cols * sb.rows;
    for (let i = 0; i < buttons.length && i < cap; i++) {
      if (buttonValid(buttons[i])) return buttons[i];
    }
    for (let i = 0; i < buttons.length && i < cap; i++) {
      if (buttons[i] && typeof buttons[i] === 'object') return buttons[i];
    }
    return buttons.length ? buttons[0] : null;
  }

  function stdSectionHtml(menu, sb, selBtn, m) {
    const z = state.zoom, s = m.scale, k = m.eff * z;
    const cssW = round(sb.cellW * k, 2), cssH = round(sb.cellH * k, 2);
    const btn = selBtn || firstVisibleButton(menu, sb);
    const content = btn ? contentHtml(btn, sb.cellW, sb.cellH, k) : '<span class="me-placeholder">标准按钮</span>';
    return '<div class="me-std-wrap">' +
      '<div class="me-std-info"><div class="me-section-title">标准按钮</div><div class="hint">拖动 8 个手柄改宽高，所有格子共用这一尺寸。<br>当前屏等效 ' + Math.round(sb.cellW * s) + ' × ' + Math.round(sb.cellH * s) + ' px · 基准 ' + Math.round(sb.cellW) + ' × ' + Math.round(sb.cellH) + '</div></div>' +
      '<div class="me-std-stage"><div class="me-std-box' + (btn ? ' selected' : '') + '" style="width:' + cssW + 'px;height:' + cssH + 'px" data-std-box="1">' + content + handlesHtml('std') + '</div></div>' +
      '</div>';
  }

  function geomInput(key, label, val) {
    return '<label class="me-geom-item"><span class="field-label">' + label + '</span><span class="me-geom-ctl"><input type="number" data-btn-geom="' + key + '" min="0" step="1" value="' + val + '"><span class="unit">px</span></span></label>';
  }

  function simpleControlsHtml(menu, sb, m, selIdx) {
    const s = m.scale;
    const rows = sb.rows, cols = sb.cols;
    let html = '<div class="field-row me-simple-row">';
    html += '<div class="field' + fieldErrClass('menu.simple.cols') + '" data-error-path="menu.simple.cols"><div class="field-label">列数</div><div class="segmented">' + [1, 2, 3, 4, 5].map(function (n) {
      return '<button type="button" class="' + (cols === n ? 'active' : '') + '" data-simple-cols="' + n + '">' + n + '</button>';
    }).join('') + '</div>' + fieldErr('menu.simple.cols') + '</div>';
    html += '<div class="field' + fieldErrClass('menu.simple.rows') + '" data-error-path="menu.simple.rows"><div class="field-label">行数</div><div class="segmented">' + [1, 2, 3, 4, 5].map(function (n) {
      return '<button type="button" class="' + (rows === n ? 'active' : '') + '" data-simple-rows="' + n + '">' + n + '</button>';
    }).join('') + '</div>' + fieldErr('menu.simple.rows') + '</div>';
    html += '</div>';
    html += '<div class="field-row me-simple-size">' +
      '<div class="field' + fieldErrClass('menu.simple.button_width') + '" data-error-path="menu.simple.button_width"><label class="field-label">标准按钮宽度</label><div class="inline-ctl"><input type="number" data-std-size="w" min="1" step="1" value="' + Math.round(sb.cellW * s) + '"><span class="unit">px</span></div><div class="field-hint">当前屏实际像素 · 基准 ' + round(sb.cellW, 2) + '</div>' + fieldErr('menu.simple.button_width') + '</div>' +
      '<div class="field' + fieldErrClass('menu.simple.button_height') + '" data-error-path="menu.simple.button_height"><label class="field-label">标准按钮高度</label><div class="inline-ctl"><input type="number" data-std-size="h" min="1" step="1" value="' + Math.round(sb.cellH * s) + '"><span class="unit">px</span></div><div class="field-hint">当前屏实际像素 · 基准 ' + round(sb.cellH, 2) + '</div>' + fieldErr('menu.simple.button_height') + '</div>' +
      '</div>';
    if (selIdx >= 0) {
      const cap = cols * rows;
      const hidden = selIdx >= cap;
      html += '<div class="hint me-sel-info">已选第 ' + (selIdx + 1) + ' 个按钮：' + (hidden ? '超出当前行列容量，已隐藏' : '第 ' + (Math.floor(selIdx / cols) + 1) + ' 行第 ' + (selIdx % cols + 1) + ' 列') + '；在右侧属性面板用「上移 / 下移」调整顺序。</div>';
    }
    return html;
  }

  function customControlsHtml(menu, m, selIdx, selBtn) {
    const s = m.scale, scr = currentScreen();
    const cb = customBase(menu);
    const pctW = scr.width > 0 ? Math.round((cb.width * s / scr.width) * 1000) / 10 : 0;
    const pctH = scr.height > 0 ? Math.round((cb.height * s / scr.height) * 1000) / 10 : 0;
    let html = '<div class="field-row me-custom-size">' +
      '<div class="field' + fieldErrClass('menu.custom.width') + '" data-error-path="menu.custom.width"><label class="field-label">窗口宽度</label><div class="inline-ctl"><input type="number" data-custom-size="w" min="1" step="1" value="' + Math.round(cb.width * s) + '"><span class="unit">px</span></div><div class="field-hint">当前屏实际像素 · 占屏宽 ' + pctW + '%（上限 90%）</div>' + fieldErr('menu.custom.width') + '</div>' +
      '<div class="field' + fieldErrClass('menu.custom.height') + '" data-error-path="menu.custom.height"><label class="field-label">窗口高度</label><div class="inline-ctl"><input type="number" data-custom-size="h" min="1" step="1" value="' + Math.round(cb.height * s) + '"><span class="unit">px</span></div><div class="field-hint">当前屏实际像素 · 占屏高 ' + pctH + '%（上限 90%）</div>' + fieldErr('menu.custom.height') + '</div>' +
      '</div>';
    if (selIdx >= 0 && selBtn) {
      const r = shareRect(selBtn.rect);
      if (r) {
        const path = 'menu.buttons.' + selIdx + '.rect';
        html += '<div class="field me-btn-geom' + fieldErrClass(path) + '" data-error-path="' + path + '"><div class="field-label"><span>选中按钮的触发区</span><span class="muted mono">' + Math.round(r.x * cb.width * s) + ', ' + Math.round(r.y * cb.height * s) + ' · ' + Math.round(r.w * cb.width * s) + ' × ' + Math.round(r.h * cb.height * s) + ' px</span></div>' +
          '<div class="me-geom-grid">' + geomInput('x', 'X', Math.round(r.x * cb.width * s)) + geomInput('y', 'Y', Math.round(r.y * cb.height * s)) + geomInput('w', '宽', Math.round(r.w * cb.width * s)) + geomInput('h', '高', Math.round(r.h * cb.height * s)) + '</div>' +
          '<div class="field-hint">当前屏实际像素；图标与文字必须放得下，按钮之间不可交叉，可共边相贴。</div>' + fieldErr(path) + '</div>';
      } else {
        html += '<div class="hint me-sel-info">已选第 ' + (selIdx + 1) + ' 个按钮：尚未放入画布（见下方未放置列表）。</div>';
      }
    } else {
      html += '<div class="hint me-sel-info">未选择按钮：点击画布中的按钮选择；新按钮点「添加按钮」后会先进入下方未放置列表。</div>';
    }
    return html;
  }

  function listHtml(menu, mode) {
    const buttons = (menu && menu.buttons) || [];
    const selId = ui().selectedButtonId;
    if (mode === 'simple') {
      const sb = simpleBase(menu);
      const cap = sb.cols * sb.rows;
      const hidden = [];
      for (let i = cap; i < buttons.length; i++) hidden.push({ b: buttons[i], i: i });
      if (!hidden.length) return '';
      return '<div class="overflow-title">已隐藏（超出当前网格容量）<span class="count">' + hidden.length + '</span></div><div class="overflow-list">' + hidden.map(function (u) {
        const b = u.b, i = u.i;
        const lbl = buttonLabel(b) || '未命名按钮';
        return '<div class="overflow-item' + (selId === b.id ? ' selected' : '') + '" data-overflow-id="' + U.esc(b.id) + '">' +
          '<span class="overflow-idx">' + (i + 1) + '</span>' + smallIconHtml(b) +
          '<span class="overflow-label">' + U.esc(lbl) + '</span>' +
          '<button type="button" class="btn btn-ghost btn-sm" data-overflow-edit="' + U.esc(b.id) + '">编辑</button>' +
          '<button type="button" class="btn btn-danger btn-sm" data-overflow-delete="' + U.esc(b.id) + '">删除</button>' +
          '</div>';
      }).join('') + '</div>';
    }
    const unplaced = [];
    buttons.forEach(function (b, i) {
      if (!b || typeof b !== 'object') return;
      if (!shareRect(b.rect)) unplaced.push({ b: b, i: i });
    });
    let html = '<div class="overflow-title unplaced-title">未放置的按钮<span class="count">' + unplaced.length + '</span></div>';
    html += '<div class="hint">把按钮拖进画布，或点「放入画布」自动找空位；已放置的按钮可拖回这里取消放置。</div>';
    html += '<div class="unplaced-list' + (unplaced.length ? '' : ' is-empty') + '" data-unplaced-list="1">';
    if (!unplaced.length) {
      html += '<div class="unplaced-empty">没有未放置的按钮——把画布里的按钮拖到这里可取消放置。</div>';
    } else {
      html += unplaced.map(function (u) {
        const b = u.b, i = u.i;
        const lbl = buttonLabel(b) || '未命名按钮';
        return '<div class="overflow-item unplaced-item' + (selId === b.id ? ' selected' : '') + '" draggable="true" data-unplaced-id="' + U.esc(b.id) + '" data-unplaced-index="' + i + '">' +
          '<span class="overflow-idx">' + (i + 1) + '</span>' + smallIconHtml(b) +
          '<span class="overflow-label">' + U.esc(lbl) + '</span>' +
          '<button type="button" class="btn btn-primary btn-sm" data-unplaced-place="' + U.esc(b.id) + '">放入画布</button>' +
          '<button type="button" class="btn btn-danger btn-sm" data-overflow-delete="' + U.esc(b.id) + '">删除</button>' +
          '</div>';
      }).join('');
    }
    html += '</div>';
    return html;
  }

  function toolsRowHtml(menu, mode, selBtn, buttons) {
    let html = '<div class="me-tools">';
    html += '<button type="button" class="btn btn-ghost btn-sm" data-act="menu-add-button"' + (buttons.length >= 25 ? ' disabled' : '') + '>＋ 添加按钮</button>';
    if (mode === 'custom' && selBtn && shareRect(selBtn.rect)) {
      html += '<button type="button" class="btn btn-ghost btn-sm" data-act="menu-unplace">移出画布</button>';
    }
    if (mode === 'custom' && !state.immersive) {
      html += '<button type="button" class="btn btn-ghost btn-sm" data-act="menu-immersive" title="占满整个设置窗口，沉浸式编辑展开窗">沉浸式编辑</button>';
    }
    html += '<span class="hint">' + (buttons.length >= 25 ? '按钮数量已达上限（25 个）' : '') + '</span></div>';
    return html;
  }

  function radiusFieldHtml(menu) {
    const radiusPct = Math.round(radiusFrac(menu) * 1000) / 10;
    return '<div class="field me-radius-field' + fieldErrClass('menu.radius') + '" data-error-path="menu.radius">' +
      '<div class="field-label"><span>圆角</span><span class="mono" data-radius-pct-label="1">' + radiusPct + '%</span></div>' +
      '<div class="inline-ctl"><input type="range" data-menu-radius-range min="0" max="50" step="0.5" value="' + radiusPct + '" aria-label="圆角百分比"><input type="number" data-menu-radius-num class="num-sm" min="0" max="50" step="0.5" value="' + radiusPct + '" aria-label="圆角百分比数值"><span class="unit">% 短边</span></div>' +
      '<div class="field-hint">按窗口短边百分比，0–50%（50% 时短边两端全圆角、胶囊形）；两种模式共用。</div>' + fieldErr('menu.radius') + '</div>';
  }

  function screenHintText(scr) {
    return '按球所在屏 ' + scr.width + ' × ' + scr.height + ' 换算（逻辑像素）' + (scr.fallback ? ' · 未取到球所在屏信息，暂用设置窗口所在屏' : '') + ' · 预览缩放 ' + Math.round(state.zoom * 100) + '%';
  }

  function immersiveCardHtml(menu, m, scr, d, selIdx, selBtn) {
    const buttons = (menu && menu.buttons) || [];
    return '<div class="me-imm-card">' +
      '<div class="me-imm-head"><div class="me-imm-head-left"><span class="me-section-title">展开窗画布</span><span class="muted mono me-size-hint" data-menu-size-hint="1">' + U.esc(sizeHintText(menu, m, scr)) + '</span></div>' +
      '<div class="me-imm-head-tools">' + toolsRowHtml(menu, 'custom', selBtn, buttons) + '</div></div>' +
      '<div class="me-imm-main"><div class="me-stage-viewport me-imm-stage" data-menu-stage-host="1">' + stageHtml(menu, m, d) + '</div>' +
      '<div class="hint me-stage-tip">虚线框为按钮触发区；拖动窗口边/角改宽高，拖动按钮可穿过或拖出窗口（实时红框），松手非法会退回上一合法位置；按住 Alt 关闭吸附，方向键微调 1/10 基准单位，Esc 退出沉浸式编辑。</div></div>' +
      '<div class="me-imm-bottom">' +
      '<div class="me-imm-ctl">' + radiusFieldHtml(menu) + customControlsHtml(menu, m, selIdx, selBtn) + '</div>' +
      '<div class="me-imm-list">' + listHtml(menu, 'custom') + '</div>' +
      '</div>' +
      '<div class="hint me-screen-hint">' + U.esc(screenHintText(scr)) + '</div>' +
      '</div>';
  }

  function cardHtml() {
    const d = draft();
    if (!d) return '';
    const menu = d.menu || {};
    const scr = currentScreen();
    const m = runtimeMetrics(menu, scr);
    const z = computeZoom(m);
    state.zoom = z;
    const mode = menuMode(menu);
    const sb = simpleBase(menu);
    const buttons = (menu && menu.buttons) || [];
    const selId = ui().selectedButtonId;
    const selIdx = buttons.findIndex(function (b) { return b && b.id === selId; });
    const selBtn = selIdx >= 0 ? buttons[selIdx] : null;
    if (mode === 'custom' && state.immersive) {
      return immersiveCardHtml(menu, m, scr, d, selIdx, selBtn);
    }
    let html = '';
    html += '<div class="card-head"><h2>菜单编排</h2><span class="muted mono me-size-hint" data-menu-size-hint="1">' + U.esc(sizeHintText(menu, m, scr)) + '</span></div>';
    html += '<div class="field' + fieldErrClass('menu.mode') + '" data-error-path="menu.mode"><div class="segmented me-mode-seg" role="group" aria-label="编排模式">' +
      '<button type="button" class="' + (mode === 'simple' ? 'active' : '') + '" data-menu-mode="simple">简易模式</button>' +
      '<button type="button" class="' + (mode === 'custom' ? 'active' : '') + '" data-menu-mode="custom">完全自定义</button></div>' +
      '<div class="hint">' + (mode === 'simple'
        ? '只调一个标准按钮的宽高，设置行列数后按行列自动拼装成展开菜单，所有按钮同尺寸。'
        : '按真实展开窗自由摆放：拖动窗口边/角改宽高，拖动按钮改位置与触发区，按钮之间不可交叉。') + '</div>' + fieldErr('menu.mode') + '</div>';
    html += '<div class="hint me-screen-hint">' + U.esc(screenHintText(scr)) + '</div>';
    if (mode === 'simple') {
      html += stdSectionHtml(menu, sb, selBtn, m);
    }
    html += '<div class="me-stage-viewport" data-menu-stage-host="1">' + stageHtml(menu, m, d) + '</div>';
    html += '<div class="hint me-stage-tip">' + (mode === 'simple'
      ? '预览按当前屏实际像素等比缩放显示；点击格子选中按钮，点击空白格添加按钮。'
      : '虚线框为按钮触发区；拖动按钮可穿过其他按钮或拖出窗口（实时红框），松手非法会退回上一个合法位置；按住 Alt 临时关闭吸附；选中后方向键微调 1 基准单位、Shift+方向键 10。') + '</div>';
    html += toolsRowHtml(menu, mode, selBtn, buttons);
    html += radiusFieldHtml(menu);
    if (mode === 'simple') {
      html += simpleControlsHtml(menu, sb, m, selIdx);
    } else {
      html += customControlsHtml(menu, m, selIdx, selBtn);
    }
    html += listHtml(menu, mode);
    return html;
  }

  /* ================= 渲染入口 ================= */
  function refresh() {
    if (!state.root || !draft()) return;
    state.root.innerHTML = cardHtml();
    // 沉浸式编辑下舞台视口尺寸在首轮 HTML 插入后才可测，按实测再校正一次缩放
    if (state.immersive) {
      const dm = runtimeMetrics(draft().menu || {}, currentScreen());
      const z2 = computeZoom(dm);
      if (Math.abs(z2 - state.zoom) > 0.001) {
        state.zoom = z2;
        state.root.innerHTML = cardHtml();
      }
    }
    syncBgImage();
  }

  function renderStageOnly() {
    if (!state.root || !draft()) return;
    const host = state.root.querySelector('[data-menu-stage-host]');
    if (!host) { refresh(); return; }
    const d = draft();
    const menu = d.menu || {};
    const scr = currentScreen();
    const m = runtimeMetrics(menu, scr);
    host.innerHTML = stageHtml(menu, m, d);
    const hint = state.root.querySelector('[data-menu-size-hint]');
    if (hint) hint.textContent = sizeHintText(menu, m, scr);
    syncGeometryInputsDom(menu, m);
    syncRadiusDom();
  }

  function syncRadiusDom() {
    if (!state.root || !draft()) return;
    const pct = Math.round(radiusFrac(draft().menu) * 1000) / 10;
    const range = state.root.querySelector('[data-menu-radius-range]');
    if (range) range.value = String(pct);
    const numEl = state.root.querySelector('[data-menu-radius-num]');
    if (numEl) numEl.value = String(pct);
    const lbl = state.root.querySelector('[data-radius-pct-label]');
    if (lbl) lbl.textContent = pct + '%';
  }

  function syncGeometryInputsDom(menu, m) {
    if (!state.root) return;
    const s = m.scale;
    const mode = menuMode(menu);
    if (mode === 'simple') {
      const sb = simpleBase(menu);
      const w = state.root.querySelector('[data-std-size="w"]');
      const h = state.root.querySelector('[data-std-size="h"]');
      if (w) w.value = String(Math.round(sb.cellW * s));
      if (h) h.value = String(Math.round(sb.cellH * s));
    } else {
      const cb = customBase(menu);
      const w = state.root.querySelector('[data-custom-size="w"]');
      const h = state.root.querySelector('[data-custom-size="h"]');
      if (w) w.value = String(Math.round(cb.width * s));
      if (h) h.value = String(Math.round(cb.height * s));
      const selId = ui().selectedButtonId;
      const buttons = (menu && menu.buttons) || [];
      const idx = buttons.findIndex(function (b) { return b && b.id === selId; });
      const r = idx >= 0 ? shareRect(buttons[idx].rect) : null;
      if (r) {
        const map = { x: r.x * cb.width * s, y: r.y * cb.height * s, w: r.w * cb.width * s, h: r.h * cb.height * s };
        ['x', 'y', 'w', 'h'].forEach(function (key) {
          const inp = state.root.querySelector('[data-btn-geom="' + key + '"]');
          if (inp) inp.value = String(Math.round(map[key]));
        });
      }
    }
  }

  function syncErrors() {
    if (!state.root) return;
    state.root.querySelectorAll('[data-error-path]').forEach(function (w) {
      const path = w.getAttribute('data-error-path');
      const msg = errOf(path);
      w.classList.toggle('has-error', !!msg);
      let fe = w.querySelector(':scope > .field-error');
      if (msg) {
        if (!fe) { fe = document.createElement('div'); fe.className = 'field-error'; w.appendChild(fe); }
        fe.textContent = msg; fe.hidden = false;
      } else if (fe) {
        fe.textContent = ''; fe.hidden = true;
      }
    });
  }

  /* ================= 交互：模式 / 行列 / 数值 ================= */
  function rerenderAll() {
    if (FD.app && typeof FD.app.refreshMenu === 'function') FD.app.refreshMenu();
    else refresh();
  }

  /* ================= 沉浸式编辑 ================= */
  function onImmersiveBarClick(e) {
    const t = e.target && e.target.closest ? e.target.closest('[data-immersive-exit],[data-immersive-save],[data-immersive-reset]') : null;
    if (!t) return;
    if (t.hasAttribute('data-immersive-exit')) { exitImmersive(); return; }
    if (t.hasAttribute('data-immersive-save')) {
      if (t.disabled) return;
      if (FD.app && typeof FD.app.save === 'function') {
        let p = null;
        try { p = FD.app.save(); } catch (err) { p = null; }
        syncImmersiveBar();
        Promise.resolve(p).then(syncImmersiveBar, syncImmersiveBar);
      }
      return;
    }
    if (t.hasAttribute('data-immersive-reset')) {
      if (t.disabled) return;
      if (FD.app && typeof FD.app.reset === 'function') {
        FD.app.reset();
        syncImmersiveBar();
      }
    }
  }

  function syncImmersiveBar() {
    if (!state.immEl) return;
    const s = ui();
    const dirty = !s.loading && !s.loadError && FD.store.isDirty();
    const status = state.immEl.querySelector('[data-imm-status]');
    const saveBtn = state.immEl.querySelector('[data-immersive-save]');
    const resetBtn = state.immEl.querySelector('[data-immersive-reset]');
    if (status) status.textContent = s.saving ? '正在保存并应用…' : (dirty ? '有未保存的更改' : '所有更改已保存');
    if (saveBtn) {
      saveBtn.disabled = !!s.saving || !dirty;
      saveBtn.classList.toggle('loading', !!s.saving);
    }
    if (resetBtn) resetBtn.disabled = !!s.saving || !dirty;
  }

  function enterImmersive() {
    if (state.immersive || !draft()) return;
    const menu = draft().menu;
    if (menuMode(menu) !== 'custom') return;
    const root = state.root;
    const panel = document.getElementById('buttonPanel');
    if (!root || !panel) return;
    const layout = root.parentElement;
    if (!layout) return;
    const overlay = document.createElement('div');
    overlay.className = 'me-immersive';
    overlay.id = 'menuImmersive';
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-label', '完全自定义菜单 · 沉浸式编辑');
    overlay.innerHTML = '<div class="me-immersive-bar">' +
      '<div class="me-immersive-title"><strong>完全自定义 · 沉浸式编辑</strong><span class="hint me-imm-tip">拖动窗口/按钮调整 · 按住 Alt 关闭吸附 · 方向键微调 · Esc 退出</span></div>' +
      '<div class="me-immersive-actions"><span class="me-imm-status" data-imm-status="1"></span>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-immersive-reset="1">重置为已保存</button>' +
      '<button type="button" class="btn btn-primary btn-sm" data-immersive-save="1"><span class="btn-label">保存并应用</span></button>' +
      '<button type="button" class="btn btn-ghost btn-sm" data-immersive-exit="1">退出沉浸式编辑</button></div></div>' +
      '<div class="me-immersive-body"><div class="me-immersive-main" data-imm-main="1"></div><div class="me-immersive-panel" data-imm-panel="1"></div></div>';
    overlay.addEventListener('click', onImmersiveBarClick);
    document.body.appendChild(overlay);
    const mainSlot = overlay.querySelector('[data-imm-main]');
    const panelSlot = overlay.querySelector('[data-imm-panel]');
    if (!mainSlot || !panelSlot) {
      if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
      return;
    }
    immersiveOrig = { layout: layout, root: root, panel: panel };
    mainSlot.appendChild(root);
    panelSlot.appendChild(panel);
    root.classList.add('me-card-immersive');
    state.immersive = true;
    state.immEl = overlay;
    document.body.classList.add('me-immersive-on');
    rerenderAll();
    syncImmersiveBar();
  }

  function exitImmersive() {
    if (!state.immersive) return;
    const root = state.root;
    const panel = document.getElementById('buttonPanel');
    const layout = immersiveOrig && immersiveOrig.layout;
    state.immersive = false;
    if (layout) {
      if (root) layout.appendChild(root);
      if (panel) layout.appendChild(panel);
    }
    if (root) root.classList.remove('me-card-immersive');
    if (state.immEl && state.immEl.parentNode) state.immEl.parentNode.removeChild(state.immEl);
    state.immEl = null;
    immersiveOrig = null;
    document.body.classList.remove('me-immersive-on');
    rerenderAll();
  }

  function onWinResize() {
    if (!state.immersive) return;
    if (resizeTimer) clearTimeout(resizeTimer);
    resizeTimer = setTimeout(function () {
      resizeTimer = null;
      if (state.immersive && draft()) refresh();
    }, 120);
  }

  function switchMode(target) {
    if (!draft()) return;
    if (target !== 'custom' && state.immersive) exitImmersive();
    const menu = draft().menu;
    const cur = menuMode(menu);
    if (target === cur) return;
    if (target === 'custom') {
      if (!menu.custom || typeof menu.custom !== 'object' || !isNum(menu.custom.width) || !isNum(menu.custom.height)) {
        seedCustomFromSimple(menu);
      }
      menu.mode = 'custom';
    } else {
      menu.mode = 'simple';
    }
    ui().emptyCell = null;
    FD.store.clearErrorsByPrefix('menu.buttons');
    FD.store.clearError('menu.mode');
    FD.store.clearError('menu.custom');
    FD.store.touch('menu-mode');
    rerenderAll();
    if (FD.bgEditor) FD.bgEditor.refresh();
  }

  function changeGrid(axis, value) {
    const menu = draft().menu;
    const sb = simpleBase(menu);
    const next = Object.assign({}, sb, {});
    next[axis] = value;
    const scr = currentScreen();
    const max = maxBaseDims(scr);
    if (next.cols * sb.cellW > max.maxW + 1e-6 || next.rows * sb.cellH > max.maxH + 1e-6) {
      FD.toast('当前按钮尺寸下，该行列数会让菜单超过屏幕可用区的 90%，请先缩小标准按钮', 'err');
      return;
    }
    if (sb[axis] === value) return;
    menu.simple[axis] = value;
    ui().emptyCell = null;
    FD.store.clearError('menu.simple.' + axis);
    FD.store.touch('menu-' + axis);
    rerenderAll();
    if (FD.bgEditor) FD.bgEditor.refresh();
  }

  function applyRadiusFrac(frac) {
    const menu = draft().menu;
    frac = clamp(frac, 0, 0.5);
    if (Math.abs(radiusFrac(menu) - frac) < 1e-6) return false;
    menu.radius = frac;
    FD.store.clearError('menu.radius');
    FD.store.touch('menu-radius');
    return true;
  }

  function applyStdSize(w, h, clampMode) {
    const menu = draft().menu;
    const sb = simpleBase(menu);
    const max = maxBaseDims(currentScreen());
    const maxW = max.maxW / sb.cols, maxH = max.maxH / sb.rows;
    if (!isFinite(w) || !isFinite(h) || w < 0.5 || h < 0.5) return { ok: false, msg: '按钮宽高必须大于 0' };
    if (w < MIN_BUTTON_BASE || h < MIN_BUTTON_BASE) return { ok: false, msg: '按钮宽高不能小于 ' + MIN_BUTTON_BASE + ' 基准单位' };
    if (w > maxW + 1e-9) {
      if (clampMode) w = maxW;
      else return { ok: false, msg: '按钮宽度 × 列数 超过当前屏幕可用区宽度的 90%' };
    }
    if (h > maxH + 1e-9) {
      if (clampMode) h = maxH;
      else return { ok: false, msg: '按钮高度 × 行数 超过当前屏幕可用区高度的 90%' };
    }
    // 已放得下的按钮不能因缩放跌破下限；旧配置里本就放不下的按钮不阻止继续调整（需修正后才能保存）
    const items = visibleSimpleItems(menu);
    for (let i = 0; i < items.length; i++) {
      const it = items[i];
      const curFit = fitButton(sb.cellW, sb.cellH, it.label, it.hasIcon).fits;
      const newFit = fitButton(w, h, it.label, it.hasIcon).fits;
      if (curFit && !newFit) {
        return { ok: false, msg: '该尺寸放不下按钮「' + (it.label || ('第 ' + (it.index + 1) + ' 个按钮')) + '」的图标与文字（字号已到下限），请先缩短标签或减少按钮' };
      }
    }
    menu.simple.button_width = w / BASE_W;
    menu.simple.button_height = h / BASE_H;
    return { ok: true, msg: '' };
  }

  function applyCustomSize(w, h, clampMode) {
    const menu = draft().menu;
    const cb = customBase(menu);
    const scr = currentScreen();
    const max = maxBaseDims(scr);
    if (!isFinite(w) || !isFinite(h) || w <= 0 || h <= 0) return { ok: false, msg: '窗口宽高必须大于 0' };
    if (w > max.maxW + 1e-9) {
      if (clampMode) w = max.maxW;
      else return { ok: false, msg: '窗口宽度超过当前屏幕可用区宽度的 90%' };
    }
    if (h > max.maxH + 1e-9) {
      if (clampMode) h = max.maxH;
      else return { ok: false, msg: '窗口高度超过当前屏幕可用区高度的 90%' };
    }
    if (w * screenScale(scr.width, scr.height) < 16 || h * screenScale(scr.width, scr.height) < 16) {
      return { ok: false, msg: '窗口太小（当前屏等效不能小于 16 px）' };
    }
    const rx = w / cb.width, ry = h / cb.height;
    const placed = placedBase(menu);
    const buttons = (menu && menu.buttons) || [];
    for (let i = 0; i < placed.length; i++) {
      const it = placed[i];
      const b = buttons[it.index];
      if (!buttonValid(b)) continue;
      const label = buttonLabel(b), hasIcon = buttonHasIcon(b);
      const curFit = fitButton(it.w, it.h, label, hasIcon).fits;
      const newFit = fitButton(it.w * rx, it.h * ry, label, hasIcon).fits;
      if (curFit && !newFit) {
        return { ok: false, msg: '再缩小会有按钮放不下图标与文字（字号已到下限）' };
      }
    }
    menu.custom = menu.custom || {};
    menu.custom.width = w / BASE_W;
    menu.custom.height = h / BASE_H;
    return { ok: true, msg: '' };
  }

  function visibleItemsError(menu) {
    const items = visibleSimpleItems(menu);
    for (let i = 0; i < items.length; i++) {
      const it = items[i];
      const sb = simpleBase(menu);
      if (!fitButton(sb.cellW, sb.cellH, it.label, it.hasIcon).fits) return '当前标准按钮尺寸放不下按钮「' + (it.label || ('第 ' + (it.index + 1) + ' 个按钮')) + '」的图标与文字（字号已到下限），请缩短标签或放大按钮';
    }
    return '';
  }

  /* ================= 拖拽 / 缩放 ================= */
  function stageEl() { return state.root ? state.root.querySelector('#menuStage') : null; }

  function measureK(menu) {
    const m = runtimeMetrics(menu, currentScreen());
    return { m: m, k: m.eff * state.zoom };
  }

  function beginDrag(e, kind, extra) {
    const d = draft();
    if (!d) return;
    if (state.drag) {
      state.drag = null;
      endDrag();
    }
    const menu = d.menu;
    const mm = measureK(menu);
    const drag = Object.assign({
      kind: kind, pointerId: e.pointerId,
      startClient: { x: e.clientX, y: e.clientY },
      k: mm.k, eff: mm.m.eff,
      startBase: null, current: null, lastValid: null,
      invalid: false, guides: [], moved: false
    }, extra || {});
    state.drag = drag;
    document.body.classList.add('me-dragging');
    window.addEventListener('pointermove', onDragMove);
    window.addEventListener('pointerup', onDragEnd);
    window.addEventListener('pointercancel', onDragCancel);
  }

  function endDrag() {
    window.removeEventListener('pointermove', onDragMove);
    window.removeEventListener('pointerup', onDragEnd);
    window.removeEventListener('pointercancel', onDragCancel);
    document.body.classList.remove('me-dragging');
  }

  function candidateStatus(menu, cand, exceptIdx, checkFit) {
    const cb = customBase(menu);
    const out = {
      inBounds: cand.x >= -EPS && cand.y >= -EPS && cand.x + cand.w <= cb.width + EPS && cand.y + cand.h <= cb.height + EPS,
      overlap: false, fit: true
    };
    const others = placedBase(menu).filter(function (it) { return it.index !== exceptIdx; });
    for (let i = 0; i < others.length; i++) {
      if (rectsOverlap(cand, others[i])) { out.overlap = true; break; }
    }
    if (checkFit) {
      const b = (menu.buttons || [])[exceptIdx];
      if (buttonValid(b)) out.fit = fitButton(cand.w, cand.h, buttonLabel(b), buttonHasIcon(b)).fits;
    }
    return out;
  }

  function collectTargets(menu, exceptIdx) {
    const cb = customBase(menu);
    const xs = [0, cb.width, cb.width / 2];
    const ys = [0, cb.height, cb.height / 2];
    placedBase(menu).forEach(function (it) {
      if (it.index === exceptIdx) return;
      xs.push(it.x, it.x + it.w / 2, it.x + it.w);
      ys.push(it.y, it.y + it.h / 2, it.y + it.h);
    });
    return { xs: xs, ys: ys };
  }
  function nearestSnap(edges, targets, threshold) {
    let best = null;
    for (let i = 0; i < edges.length; i++) {
      for (let j = 0; j < targets.length; j++) {
        const d = targets[j] - edges[i].pos;
        if (Math.abs(d) <= threshold && (best === null || Math.abs(d) < Math.abs(best.d))) {
          best = { d: d, target: targets[j] };
        }
      }
    }
    return best;
  }

  function onDragMove(e) {
    const drag = state.drag;
    if (!drag || !draft()) return;
    const d = draft();
    const menu = d.menu;
    const dxCss = e.clientX - drag.startClient.x, dyCss = e.clientY - drag.startClient.y;
    if (!drag.moved && Math.sqrt(dxCss * dxCss + dyCss * dyCss) < 3) return;
    drag.moved = true;
    const dx = dxCss / drag.k, dy = dyCss / drag.k;
    const alt = !!e.altKey;
    if (drag.kind === 'button-move' || drag.kind === 'button-resize') {
      const idx = drag.index;
      const btn = (menu.buttons || [])[idx];
      if (!btn) return;
      let cand;
      let guides = [];
      if (drag.kind === 'button-move') {
        cand = { x: drag.startBase.x + dx, y: drag.startBase.y + dy, w: drag.startBase.w, h: drag.startBase.h };
        if (!alt) {
          const t = collectTargets(menu, idx);
          const sx = nearestSnap([{ pos: cand.x }, { pos: cand.x + cand.w / 2 }, { pos: cand.x + cand.w }], t.xs, SNAP_BASE);
          const sy = nearestSnap([{ pos: cand.y }, { pos: cand.y + cand.h / 2 }, { pos: cand.y + cand.h }], t.ys, SNAP_BASE);
          if (sx) { cand.x += sx.d; guides.push({ axis: 'v', pos: sx.target }); }
          if (sy) { cand.y += sy.d; guides.push({ axis: 'h', pos: sy.target }); }
        }
      } else {
        const h = drag.handle || 'se';
        let left = drag.startBase.x, top = drag.startBase.y;
        let right = drag.startBase.x + drag.startBase.w, bottom = drag.startBase.y + drag.startBase.h;
        if (h.indexOf('w') >= 0) left += dx;
        if (h.indexOf('e') >= 0) right += dx;
        if (h.indexOf('n') >= 0) top += dy;
        if (h.indexOf('s') >= 0) bottom += dy;
        let w = right - left, hh = bottom - top;
        if (w < MIN_BUTTON_BASE || hh < MIN_BUTTON_BASE) return;
        if (buttonValid(btn) && !fitButton(w, hh, buttonLabel(btn), buttonHasIcon(btn)).fits) return;
        if (!alt) {
          const t = collectTargets(menu, idx);
          let snapped = false;
          let nx = { left: left, right: right }, ny = { top: top, bottom: bottom };
          const xEdges = [];
          if (h.indexOf('w') >= 0) xEdges.push({ pos: left, key: 'left' });
          if (h.indexOf('e') >= 0) xEdges.push({ pos: right, key: 'right' });
          const yEdges = [];
          if (h.indexOf('n') >= 0) yEdges.push({ pos: top, key: 'top' });
          if (h.indexOf('s') >= 0) yEdges.push({ pos: bottom, key: 'bottom' });
          const sx = xEdges.length ? nearestSnap(xEdges, t.xs, SNAP_BASE) : null;
          const sy = yEdges.length ? nearestSnap(yEdges, t.ys, SNAP_BASE) : null;
          if (sx) {
            if (h.indexOf('w') >= 0) nx.left += sx.d;
            if (h.indexOf('e') >= 0) nx.right += sx.d;
            snapped = true;
          }
          if (sy) {
            if (h.indexOf('n') >= 0) ny.top += sy.d;
            if (h.indexOf('s') >= 0) ny.bottom += sy.d;
            snapped = true;
          }
          if (snapped) {
            const sw = nx.right - nx.left, sh = ny.bottom - ny.top;
            if (sw >= MIN_BUTTON_BASE && sh >= MIN_BUTTON_BASE && (!buttonValid(btn) || fitButton(sw, sh, buttonLabel(btn), buttonHasIcon(btn)).fits)) {
              if (sx) guides.push({ axis: 'v', pos: sx.target });
              if (sy) guides.push({ axis: 'h', pos: sy.target });
              left = nx.left; right = nx.right; top = ny.top; bottom = ny.bottom;
            }
          }
        }
        cand = { x: left, y: top, w: right - left, h: bottom - top };
      }
      const st = candidateStatus(menu, cand, idx, drag.kind === 'button-resize');
      const invalid = !st.inBounds || st.overlap || !st.fit;
      btn.rect = rectToFracRaw(menu, cand);
      if (!invalid) drag.lastValid = { x: cand.x, y: cand.y, w: cand.w, h: cand.h };
      drag.current = cand;
      drag.invalid = invalid;
      drag.guides = guides;
      drag.index = idx;
      FD.store.touch('menu-drag');
      renderStageOnly();
      return;
    }
    if (drag.kind === 'window-resize') {
      const h = drag.handle || 'se';
      let w = drag.startBase.w, hh = drag.startBase.h;
      if (h.indexOf('e') >= 0) w += dx;
      if (h.indexOf('w') >= 0) w -= dx;
      if (h.indexOf('s') >= 0) hh += dy;
      if (h.indexOf('n') >= 0) hh -= dy;
      if (w < 1 || hh < 1) return;
      const before = customBase(menu);
      const res = applyCustomSize(w, hh, true);
      if (!res.ok) return;
      const after = customBase(menu);
      if (Math.abs(after.width - before.width) < 1e-9 && Math.abs(after.height - before.height) < 1e-6) return;
      drag.current = { w: after.width, h: after.height };
      drag.guides = [];
      FD.store.touch('menu-drag');
      renderStageOnly();
      return;
    }
    if (drag.kind === 'std-resize') {
      const h = drag.handle || 'se';
      let w = drag.startBase.w, hh = drag.startBase.h;
      if (h.indexOf('e') >= 0) w += dx;
      if (h.indexOf('w') >= 0) w -= dx;
      if (h.indexOf('s') >= 0) hh += dy;
      if (h.indexOf('n') >= 0) hh -= dy;
      if (w < MIN_BUTTON_BASE || hh < MIN_BUTTON_BASE) return;
      const before = simpleBase(menu);
      const res = applyStdSize(w, hh, true);
      if (!res.ok) return;
      const after = simpleBase(menu);
      if (Math.abs(after.cellW - before.cellW) < 1e-9 && Math.abs(after.cellH - before.cellH) < 1e-9) return;
      drag.current = { w: after.cellW, h: after.cellH };
      drag.guides = [];
      FD.store.touch('menu-drag');
      renderStageOnly();
      return;
    }
    if (drag.kind === 'radius') {
      const stage = stageEl();
      if (!stage) return;
      const r = stage.getBoundingClientRect();
      const px = (e.clientX - r.left) / drag.k, py = (e.clientY - r.top) / drag.k;
      const base = menuBase(menu);
      const minSide = Math.min(base.width, base.height);
      if (minSide <= 0) return;
      const rb = clamp((px + py) / 2, 0, 0.5 * minSide);
      if (!applyRadiusFrac(rb / minSide)) return;
      syncRadiusDom();
      renderStageOnly();
      return;
    }
  }

  function restoreLastValid(drag) {
    const d = draft();
    const menu = d.menu;
    const idx = drag.index;
    const btn = (menu.buttons || [])[idx];
    if (!btn) return;
    if (drag.lastValid) btn.rect = rectToFracClamped(menu, drag.lastValid);
  }

  function onDragEnd(e) {
    const drag = state.drag;
    if (!drag) return;
    state.drag = null;
    endDrag();
    if (!draft()) return;
    const d = draft();
    const menu = d.menu;
    let changed = drag.moved;
    if (drag.kind === 'button-move' || drag.kind === 'button-resize') {
      const btn = (menu.buttons || [])[drag.index];
      if (btn) {
        if (drag.kind === 'button-move' && drag.moved) {
          const el = document.elementFromPoint(e.clientX, e.clientY);
          if (el && el.closest && el.closest('[data-unplaced-list]')) {
            delete btn.rect;
            FD.store.clearErrorsByPrefix('menu.buttons.' + drag.index + '.rect');
            FD.toast('已移出画布，按钮进入未放置列表', 'info');
          } else if (drag.invalid) {
            restoreLastValid(drag);
          }
        } else if (drag.invalid) {
          restoreLastValid(drag);
        }
        if (drag.kind === 'button-resize' && drag.moved && !drag.invalid) {
          FD.store.clearErrorsByPrefix('menu.buttons.' + drag.index + '.rect');
        }
      }
    }
    if (drag.moved) {
      FD.store.clearError('menu.radius');
      if (drag.kind === 'std-resize') FD.store.clearErrorsByPrefix('menu.simple');
      if (drag.kind === 'window-resize') FD.store.clearErrorsByPrefix('menu.custom');
    }
    if (changed) {
      FD.store.touch('menu-drag-end');
      rerenderAll();
      if (FD.bgEditor) FD.bgEditor.refresh();
    } else {
      renderStageOnly();
    }
  }
  function onDragCancel() {
    const drag = state.drag;
    if (!drag) return;
    state.drag = null;
    endDrag();
    if (drag.kind === 'button-move' || drag.kind === 'button-resize') restoreLastValid(drag);
    renderStageOnly();
  }

  /* ---- 指针按下：选择 / 开始拖动或缩放 ---- */
  function selectButtonById(id) {
    if (ui().selectedButtonId === id) return false;
    ui().selectedButtonId = id;
    ui().emptyCell = null;
    ui().openDropdown = null;
    return true;
  }
  function selectEmptyCell(row, col) {
    ui().selectedButtonId = null;
    ui().emptyCell = { row: row, col: col };
    ui().openDropdown = null;
    rerenderAll();
  }

  function onRootPointerDown(e) {
    if (!draft() || e.button !== 0) return;
    const t = e.target;
    if (!t || !t.closest) return;
    const menu = draft().menu;
    const mode = menuMode(menu);
    const handle = t.closest('[data-radius-handle]');
    if (handle) {
      e.preventDefault();
      const base = menuBase(menu);
      beginDrag(e, 'radius', { startBase: { minSide: Math.min(base.width, base.height) } });
      return;
    }
    if (mode === 'simple') {
      const stdH = t.closest('[data-std-handle]');
      if (stdH) {
        e.preventDefault();
        const sb = simpleBase(menu);
        beginDrag(e, 'std-resize', { handle: stdH.getAttribute('data-std-handle'), startBase: { w: sb.cellW, h: sb.cellH } });
      }
      return;
    }
    const winH = t.closest('[data-win-handle]');
    if (winH) {
      e.preventDefault();
      const cb = customBase(menu);
      beginDrag(e, 'window-resize', { handle: winH.getAttribute('data-win-handle'), startBase: { w: cb.width, h: cb.height } });
      return;
    }
    const btnH = t.closest('[data-btn-handle]');
    if (btnH) {
      e.preventDefault();
      const btnEl = btnH.closest('[data-menu-btn]');
      const idx = btnEl ? Number(btnEl.getAttribute('data-menu-btn')) : -1;
      const b = (menu.buttons || [])[idx];
      const r = b ? shareRect(b.rect) : null;
      if (!r) return;
      const cb = customBase(menu);
      selectButtonById(b.id);
      FD.app && FD.app.refreshMenu ? FD.app.refreshMenu() : null;
      beginDrag(e, 'button-resize', {
        handle: btnH.getAttribute('data-btn-handle'), index: idx,
        startBase: { x: r.x * cb.width, y: r.y * cb.height, w: r.w * cb.width, h: r.h * cb.height },
        lastValid: { x: r.x * cb.width, y: r.y * cb.height, w: r.w * cb.width, h: r.h * cb.height }
      });
      return;
    }
    const btnEl = t.closest('[data-menu-btn]');
    if (btnEl) {
      const idx = Number(btnEl.getAttribute('data-menu-btn'));
      const b = (menu.buttons || [])[idx];
      if (!b) return;
      const r = shareRect(b.rect);
      e.preventDefault();
      selectButtonById(b.id);
      rerenderAll();
      if (!r) return;
      const cb = customBase(menu);
      beginDrag(e, 'button-move', {
        index: idx,
        startBase: { x: r.x * cb.width, y: r.y * cb.height, w: r.w * cb.width, h: r.h * cb.height },
        lastValid: { x: r.x * cb.width, y: r.y * cb.height, w: r.w * cb.width, h: r.h * cb.height }
      });
      return;
    }
  }

  function onRootClick(e) {
    if (!draft()) return;
    const t = e.target;
    if (!t || !t.closest) return;
    const menu = draft().menu;
    const mode = menuMode(menu);
    const buttons = (menu && menu.buttons) || [];
    let el;
    if ((el = t.closest('[data-menu-mode]'))) { switchMode(el.getAttribute('data-menu-mode')); return; }
    if ((el = t.closest('[data-act="menu-immersive"]'))) { enterImmersive(); return; }
    if ((el = t.closest('[data-simple-cols]'))) { changeGrid('cols', Number(el.getAttribute('data-simple-cols'))); return; }
    if ((el = t.closest('[data-simple-rows]'))) { changeGrid('rows', Number(el.getAttribute('data-simple-rows'))); return; }
    if ((el = t.closest('[data-act="menu-add-button"]'))) {
      if (FD.app && typeof FD.app.addButton === 'function') FD.app.addButton();
      else FD.toast('添加按钮入口不可用', 'err');
      return;
    }
    if ((el = t.closest('[data-act="menu-unplace"]'))) {
      const selId = ui().selectedButtonId;
      const idx = buttons.findIndex(function (b) { return b && b.id === selId; });
      if (idx >= 0) {
        delete buttons[idx].rect;
        FD.store.clearErrorsByPrefix('menu.buttons.' + idx + '.rect');
        FD.store.touch('menu-unplace');
        FD.toast('已移出画布，按钮进入未放置列表', 'info');
        rerenderAll();
      }
      return;
    }
    if ((el = t.closest('[data-unplaced-place]'))) {
      const id = el.getAttribute('data-unplaced-place');
      const idx = buttons.findIndex(function (b) { return b && b.id === id; });
      if (idx >= 0) placeAuto(idx);
      return;
    }
    if ((el = t.closest('[data-overflow-delete]'))) {
      const id = el.getAttribute('data-overflow-delete');
      const idx = buttons.findIndex(function (b) { return b && b.id === id; });
      if (idx >= 0 && FD.app && typeof FD.app.deleteButton === 'function') FD.app.deleteButton(idx);
      return;
    }
    if ((el = t.closest('[data-overflow-edit]'))) {
      const id = el.getAttribute('data-overflow-edit');
      if (selectButtonById(id)) rerenderAll();
      return;
    }
    if ((el = t.closest('[data-overflow-id]'))) {
      const id = el.getAttribute('data-overflow-id');
      if (selectButtonById(id)) rerenderAll();
      return;
    }
    if ((el = t.closest('[data-unplaced-id]'))) {
      if (t.closest('button')) return;
      const id = el.getAttribute('data-unplaced-id');
      if (selectButtonById(id)) rerenderAll();
      return;
    }
    if ((el = t.closest('[data-empty-row]'))) {
      if (mode !== 'simple') return;
      selectEmptyCell(Number(el.getAttribute('data-empty-row')), Number(el.getAttribute('data-empty-col')));
      return;
    }
    if (mode === 'simple' && (el = t.closest('[data-menu-btn]'))) {
      const idx = Number(el.getAttribute('data-menu-btn'));
      const b = buttons[idx];
      if (b) { selectButtonById(b.id); ui().emptyCell = null; rerenderAll(); }
      return;
    }
    // 画布空白处点击：取消选择
    if (t.closest('[data-menu-stage]') && !t.closest('[data-menu-btn]')) {
      if (ui().selectedButtonId || ui().emptyCell) {
        ui().selectedButtonId = null;
        ui().emptyCell = null;
        ui().openDropdown = null;
        rerenderAll();
      }
    }
  }

  function placeButtonAt(menu, btn, r, msg) {
    btn.rect = rectToFracClamped(menu, r);
    const idx = (menu.buttons || []).indexOf(btn);
    if (idx >= 0) FD.store.clearErrorsByPrefix('menu.buttons.' + idx + '.rect');
    ui().selectedButtonId = btn.id;
    ui().emptyCell = null;
    FD.store.touch('menu-place');
    rerenderAll();
    if (msg) FD.toast(msg, 'ok');
  }

  function defaultPlaceSize(menu, btn) {
    const sb = simpleBase(menu);
    const cb = customBase(menu);
    let w = sb.cellW, h = sb.cellH;
    const scale = Math.min(1, cb.width / w, cb.height / h);
    if (!(scale > 0)) return null;
    w *= scale; h *= scale;
    if (w < MIN_BUTTON_BASE || h < MIN_BUTTON_BASE) return null;
    if (buttonValid(btn) && !fitButton(w, h, buttonLabel(btn), buttonHasIcon(btn)).fits) return null;
    return { w: w, h: h };
  }

  function findFreeSpot(menu, baseW, baseH, gap) {
    const cb = customBase(menu);
    const half = gap / 2;
    const others = placedBase(menu).map(function (it) {
      return { x: it.x - half, y: it.y - half, w: it.w + gap, h: it.h + gap };
    });
    const maxX = cb.width - baseW, maxY = cb.height - baseH;
    if (maxX < -EPS || maxY < -EPS) return null;
    const nx = Math.floor(maxX / gap + EPS), ny = Math.floor(maxY / gap + EPS);
    for (let iy = 0; iy <= ny; iy++) {
      const y = iy * gap;
      for (let ix = 0; ix <= nx; ix++) {
        const x = ix * gap;
        const cand = { x: x, y: y, w: baseW, h: baseH };
        let bad = false;
        for (let k = 0; k < others.length; k++) {
          if (rectsOverlap(cand, others[k])) { bad = true; break; }
        }
        if (!bad) return cand;
      }
    }
    return null;
  }

  function placeAuto(idx) {
    const menu = draft().menu;
    const btn = (menu.buttons || [])[idx];
    if (!btn) return;
    const size = defaultPlaceSize(menu, btn);
    if (!size) {
      FD.toast('当前画布放不下该按钮的图标与文字，请先放大窗口或缩短标签', 'err');
      return;
    }
    const gap = PLACE_GAP;
    const spot = findFreeSpot(menu, size.w, size.h, gap);
    if (!spot) {
      FD.toast('画布上没有足够的空位（自动放置会留 ' + gap + ' 基准单位间距），请先放大窗口或调整现有按钮', 'err');
      return;
    }
    placeButtonAt(menu, btn, { x: spot.x, y: spot.y, w: size.w, h: size.h }, '已放入画布');
  }

  /* ---- 数值输入提交 ---- */
  function clearFieldMsg(path) {
    FD.store.clearError(path);
  }
  function commitRadiusNum(raw) {
    const v = Number(raw);
    if (raw === '' || !isFinite(v)) { syncRadiusDom(); return; }
    const pct = clamp(v, 0, 50);
    applyRadiusFrac(pct / 100);
    syncRadiusDom();
    renderStageOnly();
    if (FD.bgEditor) FD.bgEditor.refresh();
  }
  function commitStdSize(axis, raw) {
    const menu = draft().menu;
    const sb = simpleBase(menu);
    const s = screenScale(currentScreen().width, currentScreen().height);
    const v = Number(raw);
    const val = sb.cellW * s;
    const valH = sb.cellH * s;
    const revert = function () { syncGeometryInputsDom(menu, runtimeMetrics(menu, currentScreen())); };
    if (raw === '' || !isFinite(v) || v <= 0) { revert(); return; }
    const px = Math.round(v);
    const wBase = axis === 'w' ? px / s : sb.cellW;
    const hBase = axis === 'h' ? px / s : sb.cellH;
    const res = applyStdSize(wBase, hBase, false);
    if (!res.ok) {
      FD.store.setFieldError('menu.simple.button_' + (axis === 'w' ? 'width' : 'height'), res.msg);
      // 保留输入框内容供用户修改；仅更新另一轴
      if (axis === 'w') { const h = state.root.querySelector('[data-std-size="h"]'); if (h) h.value = String(Math.round(valH)); }
      else { const w = state.root.querySelector('[data-std-size="w"]'); if (w) w.value = String(Math.round(val)); }
      syncErrors();
      return;
    }
    FD.store.clearErrorsByPrefix('menu.simple');
    FD.store.touch('menu-std-size');
    rerenderAll();
    if (FD.bgEditor) FD.bgEditor.refresh();
  }
  function commitCustomSize(axis, raw) {
    const menu = draft().menu;
    const cb = customBase(menu);
    const s = screenScale(currentScreen().width, currentScreen().height);
    const v = Number(raw);
    const revert = function () { syncGeometryInputsDom(menu, runtimeMetrics(menu, currentScreen())); };
    if (raw === '' || !isFinite(v) || v <= 0) { revert(); return; }
    const px = Math.round(v);
    const wBase = axis === 'w' ? px / s : cb.width;
    const hBase = axis === 'h' ? px / s : cb.height;
    const res = applyCustomSize(wBase, hBase, false);
    if (!res.ok) {
      FD.store.setFieldError('menu.custom.' + (axis === 'w' ? 'width' : 'height'), res.msg);
      syncErrors();
      return;
    }
    FD.store.clearErrorsByPrefix('menu.custom');
    FD.store.touch('menu-custom-size');
    rerenderAll();
    if (FD.bgEditor) FD.bgEditor.refresh();
  }
  function commitBtnGeom() {
    const menu = draft().menu;
    const buttons = (menu && menu.buttons) || [];
    const idx = buttons.findIndex(function (b) { return b && b.id === ui().selectedButtonId; });
    if (idx < 0) return;
    const btn = buttons[idx];
    const cb = customBase(menu);
    const s = screenScale(currentScreen().width, currentScreen().height);
    const inputs = {};
    ['x', 'y', 'w', 'h'].forEach(function (key) {
      const el = state.root.querySelector('[data-btn-geom="' + key + '"]');
      inputs[key] = el ? Number(el.value) : NaN;
    });
    const path = 'menu.buttons.' + idx + '.rect';
    if (!['x', 'y', 'w', 'h'].every(function (k) { return isFinite(inputs[k]); })) {
      FD.store.setFieldError(path, 'X / Y / 宽 / 高 都必须是数值');
      syncErrors();
      return;
    }
    const cand = { x: inputs.x / s, y: inputs.y / s, w: inputs.w / s, h: inputs.h / s };
    if (cand.w < MIN_BUTTON_BASE || cand.h < MIN_BUTTON_BASE) {
      FD.store.setFieldError(path, '触发区宽高不能小于 ' + MIN_BUTTON_BASE + ' 基准单位');
      syncErrors();
      return;
    }
    const st = candidateStatus(menu, cand, idx, true);
    if (!st.inBounds) { FD.store.setFieldError(path, '触发区必须完整位于窗口内'); syncErrors(); return; }
    if (st.overlap) { FD.store.setFieldError(path, '触发区与其他按钮交叉，不同按钮不可交叉（可共边相贴）'); syncErrors(); return; }
    if (!st.fit) { FD.store.setFieldError(path, '触发区尺寸放不下图标与文字（字号已到下限）'); syncErrors(); return; }
    btn.rect = rectToFracClamped(menu, cand);
    FD.store.clearErrorsByPrefix('menu.buttons.' + idx + '.rect');
    FD.store.touch('menu-btn-geom');
    rerenderAll();
  }

  function onRootInput(e) {
    const t = e.target;
    if (!t || !t.matches || !draft()) return;
    if (t.matches('[data-menu-radius-range]')) {
      applyRadiusFrac(clamp(Number(t.value), 0, 50) / 100);
      syncRadiusDom();
      renderStageOnly();
      if (FD.bgEditor) FD.bgEditor.refresh();
    }
  }
  function onRootChange(e) {
    const t = e.target;
    if (!t || !t.matches || !draft()) return;
    if (t.matches('[data-menu-radius-num]')) { commitRadiusNum(t.value); return; }
    if (t.matches('[data-std-size]')) { commitStdSize(t.getAttribute('data-std-size'), t.value); return; }
    if (t.matches('[data-custom-size]')) { commitCustomSize(t.getAttribute('data-custom-size'), t.value); return; }
    if (t.matches('[data-btn-geom]')) { commitBtnGeom(); return; }
  }
  function onRootKeydown(e) {
    const t = e.target;
    if (!t || !t.matches || !t.matches('input[data-menu-radius-num],input[data-std-size],input[data-custom-size],input[data-btn-geom]')) return;
    if (e.key === 'Enter') { e.preventDefault(); t.blur(); }
    else if (e.key === 'Escape') {
      e.preventDefault();
      // 还原为草稿里的当前值，再失焦（change 提交同值即为无操作）
      if (draft()) {
        const menu = draft().menu;
        syncRadiusDom();
        syncGeometryInputsDom(menu, runtimeMetrics(menu, currentScreen()));
      }
      t.blur();
    }
  }

  /* ---- 未放置列表 → 画布 HTML5 拖放 ---- */
  function onRootDragStart(e) {
    const t = e.target;
    if (!t || !t.closest) return;
    const item = t.closest('[data-unplaced-id]');
    if (!item) return;
    state.dndId = item.getAttribute('data-unplaced-id');
    try {
      e.dataTransfer.effectAllowed = 'move';
      e.dataTransfer.setData('text/plain', state.dndId);
    } catch (err) { /* ignore */ }
  }
  function onRootDragOver(e) {
    if (!state.dndId) return;
    const stage = e.target.closest ? e.target.closest('[data-menu-stage]') : null;
    if (!stage) return;
    e.preventDefault();
    try { e.dataTransfer.dropEffect = 'move'; } catch (err) { /* ignore */ }
  }
  function onRootDrop(e) {
    if (!state.dndId) return;
    const stage = e.target.closest ? e.target.closest('[data-menu-stage]') : null;
    if (!stage) return;
    e.preventDefault();
    const menu = draft().menu;
    const buttons = (menu && menu.buttons) || [];
    const id = state.dndId;
    state.dndId = null;
    const idx = buttons.findIndex(function (b) { return b && b.id === id; });
    if (idx < 0) return;
    const btn = buttons[idx];
    const size = defaultPlaceSize(menu, btn);
    if (!size) { FD.toast('当前画布放不下该按钮的图标与文字，请先放大窗口或缩短标签', 'err'); return; }
    const k = measureK(menu).k;
    const r = stage.getBoundingClientRect();
    const bx = (e.clientX - r.left) / k - size.w / 2;
    const by = (e.clientY - r.top) / k - size.h / 2;
    const cb = customBase(menu);
    const cand = {
      x: clamp(bx, 0, Math.max(0, cb.width - size.w)),
      y: clamp(by, 0, Math.max(0, cb.height - size.h)),
      w: size.w, h: size.h
    };
    const st = candidateStatus(menu, cand, idx, true);
    if (!st.inBounds || st.overlap || !st.fit) {
      FD.toast('此处放不下：会越界、与其他按钮交叉或内容放不下，请换个位置', 'err');
      return;
    }
    placeButtonAt(menu, btn, cand, '已放入画布');
  }
  function onRootDragEnd() { state.dndId = null; }

  /* ---- 方向键微调 ---- */
  function onDocKeydown(e) {
    if (e.key === 'Escape' && state.immersive && !state.drag) {
      const tg = e.target;
      if (!(tg && (tg.tagName === 'INPUT' || tg.tagName === 'TEXTAREA' || tg.tagName === 'SELECT' || tg.isContentEditable))) {
        e.preventDefault();
        exitImmersive();
        return;
      }
    }
    if (!draft() || ui().activeTab !== 'buttons' || state.drag) return;
    const menu = draft().menu;
    if (menuMode(menu) !== 'custom') return;
    const t = e.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
    const keys = ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown'];
    if (keys.indexOf(e.key) < 0) return;
    const buttons = (menu && menu.buttons) || [];
    const idx = buttons.findIndex(function (b) { return b && b.id === ui().selectedButtonId; });
    if (idx < 0) return;
    const btn = buttons[idx];
    const r = shareRect(btn.rect);
    if (!r) return;
    e.preventDefault();
    const step = e.shiftKey ? 10 : 1;
    let dx = 0, dy = 0;
    if (e.key === 'ArrowLeft') dx = -step;
    else if (e.key === 'ArrowRight') dx = step;
    else if (e.key === 'ArrowUp') dy = -step;
    else if (e.key === 'ArrowDown') dy = step;
    const cb = customBase(menu);
    const cand = { x: r.x * cb.width + dx, y: r.y * cb.height + dy, w: r.w * cb.width, h: r.h * cb.height };
    const st = candidateStatus(menu, cand, idx, false);
    if (!st.inBounds || st.overlap) return;
    btn.rect = rectToFracClamped(menu, cand);
    FD.store.clearErrorsByPrefix('menu.buttons.' + idx + '.rect');
    FD.store.touch('menu-nudge');
    renderStageOnly();
    if (FD.app && typeof FD.app.refreshPanel === 'function') FD.app.refreshPanel();
  }

  /* ================= 挂载 ================= */
  function mount(el) {
    if (!el) return;
    state.root = el;
    if (state.mounted) return;
    state.mounted = true;
    el.addEventListener('click', onRootClick);
    el.addEventListener('pointerdown', onRootPointerDown);
    el.addEventListener('input', onRootInput);
    el.addEventListener('change', onRootChange);
    el.addEventListener('keydown', onRootKeydown);
    el.addEventListener('dragstart', onRootDragStart);
    el.addEventListener('dragover', onRootDragOver);
    el.addEventListener('drop', onRootDrop);
    el.addEventListener('dragend', onRootDragEnd);
    document.addEventListener('keydown', onDocKeydown);
    FD.store.on('errors', function () { syncErrors(); });
    FD.store.on('dirty', function () { syncImmersiveBar(); });
    window.addEventListener('resize', onWinResize);
  }

  FD.menuEditor = {
    mount: mount,
    refresh: refresh,
    refreshCanvas: refresh,
    refreshScreenInfo: refreshScreenInfo,
    initScreen: initScreen,
    isImmersive: function () { return state.immersive; }
  };
})();
