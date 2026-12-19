/* FloDot 设置页 — 悬浮球背景图编辑器（常规 / 展开 / 左贴边 / 右贴边 四态镂空画布） */
(function () {
  'use strict';
  const FD = window.FD = window.FD || {};
  const U = FD.util;
  const MENU_RADIUS = 15;
  const STATE_NAMES = ['normal', 'expanded', 'snap_left', 'snap_right'];

  const BG = {
    root: null,
    els: {},
    view: { zoom: 1, panX: 0, panY: 0 },
    selected: 'normal',
    snapSide: 'right',
    snapInit: false,
    img: { src: null, w: 0, h: 0, status: 'idle', token: 0 },
    uploading: false,
    lastAsset: undefined,
    drag: null,
    panDrag: null,
    mounted: false
  };

  function snapStateName() {
    return BG.snapSide === 'left' ? 'snap_left' : 'snap_right';
  }
  function stateDisplayName(name) {
    if (name === 'normal') return '常规形态';
    if (name === 'expanded') return '展开形态';
    if (name === 'snap_left') return '贴边形态（左贴边）';
    if (name === 'snap_right') return '贴边形态（右贴边）';
    return String(name || '');
  }
  function fmtScale(scale) {
    const n = Number(scale);
    if (!isFinite(n)) return '100%';
    return (Math.round(n * 1000) / 10) + '%';
  }
  function stateOf(name) {
    const draft = FD.store.draft;
    const image = draft.background.image = draft.background.image || {};
    const states = image.states = image.states || {};
    if (!states[name] || typeof states[name] !== 'object') states[name] = { offset_x: 0, offset_y: 0, scale: 1.0 };
    const s = states[name];
    if (!isFinite(Number(s.offset_x))) s.offset_x = 0;
    if (!isFinite(Number(s.offset_y))) s.offset_y = 0;
    if (!isFinite(Number(s.scale)) || Number(s.scale) <= 0) s.scale = 1.0;
    return s;
  }
  function resetStates() {
    const image = FD.store.draft.background.image;
    image.states = {
      normal: { offset_x: 0, offset_y: 0, scale: 1.0 },
      expanded: { offset_x: 0, offset_y: 0, scale: 1.0 },
      snap_left: { offset_x: 0, offset_y: 0, scale: 1.0 },
      snap_right: { offset_x: 0, offset_y: 0, scale: 1.0 }
    };
  }
  function computeRect(name) {
    const draft = FD.store.draft;
    if (name === 'expanded') {
      return { w: Math.max(1, Number(draft.menu.width) || 180), h: Math.max(1, Number(draft.menu.height) || 80) };
    }
    const d = Math.max(1, Number(draft.ball.diameter) || 80);
    return { w: d, h: d };
  }
  function computeLayout() {
    const draft = FD.store.draft;
    const exp = computeRect('expanded');
    const normal = computeRect('normal');
    const snap = computeRect('snap_right');
    const PAD = 38, GAP = 96;
    const maxH = Math.max(exp.h, normal.h);
    const normalLeft = PAD;
    const expLeft = normalLeft + normal.w + GAP;
    const snapLeft = expLeft + exp.w + GAP;
    const normalTop = PAD + Math.max(0, Math.round((maxH - normal.h) / 2));
    const snapTop = PAD + Math.max(0, Math.round((maxH - snap.h) / 2));
    const snapPos = { left: snapLeft, top: snapTop, w: snap.w, h: snap.h };
    return {
      normal: { left: normalLeft, top: normalTop, w: normal.w, h: normal.h },
      expanded: { left: expLeft, top: PAD, w: exp.w, h: exp.h },
      snap_left: snapPos,
      snap_right: snapPos
    };
  }
  function metrics(name) {
    const rect = computeRect(name);
    const st = stateOf(name);
    const img = BG.img;
    const w = Math.max(1, img.w || 1), h = Math.max(1, img.h || 1);
    const scale = U.clamp(Number(st.scale) || 1, 0.1, 5);
    const cover = Math.max(rect.w / w, rect.h / h) * scale;
    const drawW = w * cover, drawH = h * cover;
    const cx = rect.w / 2 + (Number(st.offset_x) || 0);
    const cy = rect.h / 2 + (Number(st.offset_y) || 0);
    return {
      rect: rect, drawW: drawW, drawH: drawH,
      left: cx - drawW / 2, top: cy - drawH / 2, cx: cx, cy: cy,
      scale: scale,
      radius: name === 'expanded' ? Math.min(MENU_RADIUS, rect.w / 2, rect.h / 2) : rect.w / 2
    };
  }

  /* ---------------- 图片加载 ---------------- */
  function loadImage(asset) {
    const token = ++BG.img.token;
    const src = FD.api.assetUrl(asset);
    BG.img = { src: src, w: 0, h: 0, status: 'loading', token: token };
    const im = new Image();
    im.onload = function () {
      if (BG.img.token !== token) return;
      BG.img.w = im.naturalWidth || im.width || 1;
      BG.img.h = im.naturalHeight || im.height || 1;
      BG.img.status = 'ok';
      renderAll();
    };
    im.onerror = function () {
      if (BG.img.token !== token) return;
      BG.img.status = 'error';
      renderAll();
    };
    im.src = src;
  }

  /* ---------------- 渲染 ---------------- */
  function sampleHtml(name) {
    const layout = computeLayout()[name];
    const m = metrics(name);
    const draft = FD.store.draft;
    const bg = draft.background || {};
    const op = U.clamp(Number(bg.opacity), 0, 1);
    const color = U.cssColor(bg.color, '#1E90FF');
    const src = BG.img.src;
    const radius = m.radius + 'px';
    const imgStyle = 'left:' + m.left + 'px;top:' + m.top + 'px;width:' + m.drawW + 'px;height:' + m.drawH + 'px';
    const ghostOp = Math.max(0.06, op * 0.25);
    const handles = [
      ['nw', m.left, m.top], ['ne', m.left + m.drawW, m.top],
      ['sw', m.left, m.top + m.drawH], ['se', m.left + m.drawW, m.top + m.drawH]
    ].map(function (h) {
      return '<div class="bg-handle" data-bg-handle="' + h[0] + '" style="left:' + h[1] + 'px;top:' + h[2] + 'px"></div>';
    }).join('');
    return '<div class="bg-sample ' + (BG.selected === name ? 'is-selected' : '') + '" data-bg-sample="' + name + '" style="left:' + layout.left + 'px;top:' + layout.top + 'px;width:' + layout.w + 'px;height:' + layout.h + 'px">' +
      '<img class="bg-ghost" data-bg-drag="' + name + '" data-bg-role="ghost" src="' + U.esc(src) + '" alt="" draggable="false" style="' + imgStyle + ';opacity:' + ghostOp + '">' +
      '<div class="bg-clip" data-bg-drag="' + name + '" data-bg-role="clip" style="border-radius:' + radius + '">' +
        '<div class="bg-fill" style="background-color:' + U.esc(color) + ';opacity:' + op + '"></div>' +
        '<img class="bg-clip-img" src="' + U.esc(src) + '" alt="" draggable="false" style="' + imgStyle + ';opacity:' + op + '">' +
      '</div>' +
      '<div class="bg-outline" style="border-radius:' + radius + '"></div>' +
      handles +
    '</div>';
  }

  function renderBodyHtml() {
    const draft = FD.store.draft;
    const bg = draft.background || {};
    const asset = (bg.image && bg.image.asset) || null;
    const zoomPct = Math.round(BG.view.zoom * 100);
    let h = '<div class="bg-toolbar">' +
      '<div class="group">' +
        (asset
          ? '<button type="button" class="btn btn-ghost btn-sm' + (BG.uploading ? ' loading' : '') + '" data-bg-act="replace" ' + (BG.uploading ? 'disabled' : '') + '><span class="spinner"></span><span class="btn-label">更换图片</span></button>' +
            '<button type="button" class="btn btn-danger btn-sm" data-bg-act="remove" ' + (BG.uploading ? 'disabled' : '') + '>移除图片</button>'
          : '<button type="button" class="btn btn-primary btn-sm' + (BG.uploading ? ' loading' : '') + '" data-bg-act="choose" ' + (BG.uploading ? 'disabled' : '') + '><span class="spinner"></span><span class="btn-label">选择图片</span></button>') +
        (BG.uploading ? '<span class="hint">正在上传图片…</span>' : '') +
      '</div>' +
      (asset
        ? '<div class="group"><span class="hint">视图</span>' +
            '<input type="range" data-bg-zoom min="25" max="400" step="1" value="' + zoomPct + '" aria-label="画布视图缩放">' +
            '<span class="bg-zoom-label" data-bg-zoom-label>' + zoomPct + '%</span>' +
            '<button type="button" class="btn btn-ghost btn-sm" data-bg-act="reset-view">重置视图</button>' +
          '</div>'
        : '') +
    '</div>';

    if (!asset) {
      h += '<div class="bg-empty">' +
        '<div class="bg-empty-title">尚未选择背景图片</div>' +
        '<div class="bg-empty-hint">支持 PNG / JPG / WEBP / GIF / BMP。选择图片后可在画布中分别调整「常规形态」「展开形态」与「贴边形态（左/右贴边）」的偏移与缩放。</div>' +
        '<button type="button" class="btn btn-primary' + (BG.uploading ? ' loading' : '') + '" data-bg-act="choose" ' + (BG.uploading ? 'disabled' : '') + '><span class="spinner"></span><span class="btn-label">选择图片</span></button>' +
      '</div>';
      return h;
    }
    const src = FD.api.assetUrl(asset);
    if (BG.img.status === 'loading' || BG.img.status === 'idle' || (BG.img.status === 'ok' && BG.img.src !== src)) {
      h += '<div class="bg-empty"><span class="spinner inline-spin"></span><div class="bg-empty-hint">正在加载背景图片…</div></div>';
      return h;
    }
    if (BG.img.status === 'error') {
      h += '<div class="bg-empty">' +
        '<div class="bg-empty-title" style="color:var(--danger)">背景图片加载失败</div>' +
        '<div class="bg-empty-hint">资源可能已被移除或无法读取，请重新尝试、更换图片或移除背景图。</div>' +
        '<div class="inline-ctl"><button type="button" class="btn btn-ghost btn-sm" data-bg-act="retry-image">重试加载</button>' +
        '<button type="button" class="btn btn-ghost btn-sm" data-bg-act="replace">更换图片</button>' +
        '<button type="button" class="btn btn-danger btn-sm" data-bg-act="remove">移除图片</button></div>' +
      '</div>';
      return h;
    }
    const snapName = snapStateName();
    const sel = stateOf(BG.selected);
    h += '<div class="bg-subbar">' +
      '<span>点击示例切换编辑对象；拖动图片移动，拖动四角手柄缩放</span>' +
      '<span class="inline-ctl"><span>贴边朝向</span><span class="segmented">' +
        '<button type="button" class="' + (BG.snapSide === 'left' ? 'active' : '') + '" data-bg-act="snap-side" data-side="left">左贴边</button>' +
        '<button type="button" class="' + (BG.snapSide === 'right' ? 'active' : '') + '" data-bg-act="snap-side" data-side="right">右贴边</button>' +
      '</span></span>' +
    '</div>';
    h += '<div class="bg-viewport" data-bg-viewport="1">' +
      '<div class="bg-captions">' +
        '<span class="bg-caption ' + (BG.selected === 'normal' ? 'selected' : '') + '" data-bg-caption="normal">常规形态 · ⌀' + draft.ball.diameter + '</span>' +
        '<span class="bg-caption ' + (BG.selected === 'expanded' ? 'selected' : '') + '" data-bg-caption="expanded">展开形态 · ' + draft.menu.width + '×' + draft.menu.height + '</span>' +
        '<span class="bg-caption ' + (BG.selected === snapName ? 'selected' : '') + '" data-bg-caption="' + snapName + '">贴边形态（' + (BG.snapSide === 'left' ? '左贴边' : '右贴边') + '） · ⌀' + draft.ball.diameter + '</span>' +
      '</div>' +
      '<div class="bg-scene" data-bg-scene="1">' + sampleHtml('normal') + sampleHtml('expanded') + sampleHtml(snapName) + '</div>' +
    '</div>';
    h += '<div class="bg-controls">' +
      '<div class="bg-state-ctl">' +
        '<div class="bg-state-title">当前编辑：<span class="mono" data-bg-sel-name>' + U.esc(stateDisplayName(BG.selected)) + '</span></div>' +
        '<div class="bg-scale-row">' +
          '<span class="hint">缩放</span>' +
          '<input type="range" data-bg-scale min="10" max="500" step="1" value="' + Math.round(sel.scale * 100) + '" aria-label="所选状态缩放">' +
          '<span class="mono" data-bg-scale-label>' + fmtScale(sel.scale) + '</span>' +
          '<button type="button" class="btn btn-ghost btn-sm" data-bg-act="reset-state">重置此状态</button>' +
        '</div>' +
        '<div class="bg-readout" data-bg-readout="selected"></div>' +
      '</div>' +
      '<div class="bg-state-ctl">' +
        '<div class="bg-readouts">' +
          STATE_NAMES.map(function (st) {
            return '<div class="bg-readout-row ' + (BG.selected === st ? 'selected' : '') + '" data-bg-row="' + st + '"><span>' + U.esc(stateDisplayName(st)) + '</span><span class="mono" data-bg-row-val="' + st + '"></span></div>';
          }).join('') +
        '</div>' +
      '</div>' +
    '</div>';
    return h;
  }

  function renderAll() {
    if (!BG.root) return;
    const draft = FD.store.draft;
    if (!draft) return;
    BG.els.body.innerHTML = renderBodyHtml();
    updateViewDom();
    updateReadouts();
  }

  function updateViewDom() {
    if (!BG.root) return;
    const scene = BG.root.querySelector('[data-bg-scene]');
    if (scene) scene.style.transform = 'translate(' + BG.view.panX + 'px,' + BG.view.panY + 'px) scale(' + BG.view.zoom + ')';
    const label = BG.root.querySelector('[data-bg-zoom-label]');
    if (label) label.textContent = Math.round(BG.view.zoom * 100) + '%';
    const slider = BG.root.querySelector('[data-bg-zoom]');
    if (slider && document.activeElement !== slider) slider.value = String(Math.round(BG.view.zoom * 100));
  }

  function updateReadouts() {
    if (!BG.root || !FD.store.draft) return;
    const states = FD.store.draft.background.image.states || {};
    STATE_NAMES.forEach(function (st) {
      const el = BG.root.querySelector('[data-bg-row-val="' + st + '"]');
      if (!el) return;
      const s = states[st] || { offset_x: 0, offset_y: 0, scale: 1 };
      el.textContent = 'X ' + Math.round(Number(s.offset_x) || 0) + ' · Y ' + Math.round(Number(s.offset_y) || 0) + ' · ' + fmtScale(s.scale);
    });
    const sel = BG.selected;
    const s = states[sel] || { offset_x: 0, offset_y: 0, scale: 1 };
    const selEl = BG.root.querySelector('[data-bg-readout="selected"]');
    if (selEl) {
      selEl.textContent = '偏移 X ' + Math.round(Number(s.offset_x) || 0) + ' px · 偏移 Y ' + Math.round(Number(s.offset_y) || 0) + ' px · 缩放 ' + fmtScale(s.scale);
    }
    const scaleSlider = BG.root.querySelector('[data-bg-scale]');
    if (scaleSlider && document.activeElement !== scaleSlider) scaleSlider.value = String(Math.round((Number(s.scale) || 1) * 100));
    const scaleLabel = BG.root.querySelector('[data-bg-scale-label]');
    if (scaleLabel) scaleLabel.textContent = fmtScale(s.scale);
    const nameEl = BG.root.querySelector('[data-bg-sel-name]');
    if (nameEl) nameEl.textContent = stateDisplayName(sel);
    const snapName = snapStateName();
    BG.root.querySelectorAll('.bg-sample').forEach(function (sample) {
      sample.classList.toggle('is-selected', sample.getAttribute('data-bg-sample') === sel);
    });
    BG.root.querySelectorAll('[data-bg-caption]').forEach(function (cap) {
      cap.classList.toggle('selected', cap.getAttribute('data-bg-caption') === sel);
    });
    BG.root.querySelectorAll('.bg-readout-row').forEach(function (row) {
      row.classList.toggle('selected', row.getAttribute('data-bg-row') === sel);
    });
    const snapCaption = BG.root.querySelector('[data-bg-caption="' + snapName + '"]');
    if (snapCaption) snapCaption.classList.toggle('selected', sel === snapName);
  }

  function applySampleStyles(name) {
    if (!BG.root) return;
    const sample = BG.root.querySelector('[data-bg-sample="' + name + '"]');
    if (!sample) return;
    const m = metrics(name);
    const bg = FD.store.draft.background || {};
    const op = U.clamp(Number(bg.opacity), 0, 1);
    const imgStyle = 'left:' + m.left + 'px;top:' + m.top + 'px;width:' + m.drawW + 'px;height:' + m.drawH + 'px';
    const ghost = sample.querySelector('[data-bg-role="ghost"]');
    if (ghost) ghost.style.cssText = imgStyle + ';opacity:' + Math.max(0.06, op * 0.25);
    const clipImg = sample.querySelector('.bg-clip-img');
    if (clipImg) clipImg.style.cssText = imgStyle + ';opacity:' + op;
    const fill = sample.querySelector('.bg-fill');
    if (fill) { fill.style.backgroundColor = U.cssColor(bg.color, '#1E90FF'); fill.style.opacity = String(op); }
    const pts = {
      nw: [m.left, m.top], ne: [m.left + m.drawW, m.top],
      sw: [m.left, m.top + m.drawH], se: [m.left + m.drawW, m.top + m.drawH]
    };
    sample.querySelectorAll('[data-bg-handle]').forEach(function (h) {
      const p = pts[h.getAttribute('data-bg-handle')];
      if (p) { h.style.left = p[0] + 'px'; h.style.top = p[1] + 'px'; }
    });
  }

  function applyAllSamples() {
    ['normal', 'expanded', snapStateName()].forEach(applySampleStyles);
  }

  /* ---------------- 视图缩放 / 平移 ---------------- */
  function setViewZoom(newZoom, px, py) {
    newZoom = U.clamp(newZoom, 0.25, 4);
    if (typeof px === 'number' && typeof py === 'number') {
      const sx = (px - BG.view.panX) / BG.view.zoom;
      const sy = (py - BG.view.panY) / BG.view.zoom;
      BG.view.zoom = newZoom;
      BG.view.panX = px - sx * newZoom;
      BG.view.panY = py - sy * newZoom;
    } else {
      BG.view.zoom = newZoom;
    }
    updateViewDom();
  }

  function attachDrag(move, up) {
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

  function startMoveDrag(e, stateName) {
    const st = stateOf(stateName);
    BG.drag = {
      type: 'move', stateName: stateName,
      startX: e.clientX, startY: e.clientY,
      origX: Number(st.offset_x) || 0, origY: Number(st.offset_y) || 0,
      zoom: BG.view.zoom, moved: false
    };
    attachDrag(function (ev) {
      if (!BG.drag) return;
      const dx = (ev.clientX - BG.drag.startX) / BG.drag.zoom;
      const dy = (ev.clientY - BG.drag.startY) / BG.drag.zoom;
      const s = stateOf(stateName);
      s.offset_x = U.clamp(Math.round(BG.drag.origX + dx), -4000, 4000);
      s.offset_y = U.clamp(Math.round(BG.drag.origY + dy), -4000, 4000);
      BG.drag.moved = true;
      applyAllSamples();
      updateReadouts();
    }, function () {
      const moved = BG.drag && BG.drag.moved;
      BG.drag = null;
      if (moved) FD.store.touch('bg-editor');
    });
  }

  function startScaleDrag(e, stateName, dir) {
    const m = metrics(stateName);
    const sample = BG.root.querySelector('[data-bg-sample="' + stateName + '"]');
    if (!sample) return;
    const st = stateOf(stateName);
    const rect = sample.getBoundingClientRect();
    const zoom = BG.view.zoom;
    const centerClientX = rect.left + (m.rect.w / 2 + (Number(st.offset_x) || 0)) * zoom;
    const centerClientY = rect.top + (m.rect.h / 2 + (Number(st.offset_y) || 0)) * zoom;
    const startDist = Math.max(1, Math.hypot(e.clientX - centerClientX, e.clientY - centerClientY));
    BG.drag = {
      type: 'scale', stateName: stateName, dir: dir,
      startDist: startDist, origScale: Number(st.scale) || 1,
      centerClientX: centerClientX, centerClientY: centerClientY, moved: false
    };
    attachDrag(function (ev) {
      if (!BG.drag) return;
      const dist = Math.hypot(ev.clientX - BG.drag.centerClientX, ev.clientY - BG.drag.centerClientY);
      const ratio = dist / BG.drag.startDist;
      const s = stateOf(stateName);
      s.scale = U.round(U.clamp(BG.drag.origScale * ratio, 0.1, 5.0), 3);
      BG.drag.moved = true;
      applyAllSamples();
      updateReadouts();
    }, function () {
      const moved = BG.drag && BG.drag.moved;
      BG.drag = null;
      if (moved) FD.store.touch('bg-editor');
    });
  }

  function startPan(e, vp) {
    BG.panDrag = { startX: e.clientX, startY: e.clientY, origPanX: BG.view.panX, origPanY: BG.view.panY };
    vp.classList.add('panning');
    attachDrag(function (ev) {
      if (!BG.panDrag) return;
      BG.view.panX = BG.panDrag.origPanX + (ev.clientX - BG.panDrag.startX);
      BG.view.panY = BG.panDrag.origPanY + (ev.clientY - BG.panDrag.startY);
      updateViewDom();
    }, function () {
      BG.panDrag = null;
      vp.classList.remove('panning');
    });
  }

  /* ---------------- 事件 ---------------- */
  function onWheel(e) {
    const vp = e.target.closest && e.target.closest('[data-bg-viewport]');
    if (!vp) return;
    e.preventDefault();
    const rect = vp.getBoundingClientRect();
    const px = e.clientX - rect.left, py = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.1 : 1 / 1.1;
    setViewZoom(BG.view.zoom * factor, px, py);
  }

  function onPointerDown(e) {
    if (!BG.root || !FD.store.draft) return;
    if (e.button !== 0 && e.button !== 1) return;
    const vp = e.target.closest && e.target.closest('[data-bg-viewport]');
    if (!vp) return;
    e.preventDefault();
    const handle = e.target.closest('[data-bg-handle]');
    if (handle) {
      const sample = handle.closest('[data-bg-sample]');
      if (!sample) return;
      const stateName = sample.getAttribute('data-bg-sample');
      if (BG.selected !== stateName) { BG.selected = stateName; updateReadouts(); }
      startScaleDrag(e, stateName, handle.getAttribute('data-bg-handle'));
      return;
    }
    const dragEl = e.target.closest('[data-bg-drag]');
    if (dragEl) {
      const stateName = dragEl.getAttribute('data-bg-drag');
      if (BG.selected !== stateName) { BG.selected = stateName; updateReadouts(); }
      startMoveDrag(e, stateName);
      return;
    }
    startPan(e, vp);
  }

  function onInput(e) {
    const t = e.target;
    if (!t || !t.matches) return;
    if (t.matches('[data-bg-zoom]')) {
      const z = U.clamp(Number(t.value) / 100, 0.25, 4);
      const vp = BG.root.querySelector('[data-bg-viewport]');
      if (vp) {
        const rect = vp.getBoundingClientRect();
        setViewZoom(z, rect.width / 2, rect.height / 2);
      } else {
        setViewZoom(z);
      }
      const label = BG.root.querySelector('[data-bg-zoom-label]');
      if (label) label.textContent = Math.round(BG.view.zoom * 100) + '%';
      return;
    }
    if (t.matches('[data-bg-scale]')) {
      const s = stateOf(BG.selected);
      s.scale = U.round(U.clamp(Number(t.value) / 100, 0.1, 5), 2);
      applyAllSamples();
      updateReadouts();
      FD.store.touch('bg-editor');
    }
  }

  async function handleUpload(file) {
    if (BG.uploading) return;
    if (!/\.(png|jpe?g|webp|gif|bmp)$/i.test(file.name)) {
      FD.toast('背景图仅支持 PNG / JPG / JPEG / WEBP / GIF / BMP', 'err');
      return;
    }
    if (file.size > 20 * 1024 * 1024) {
      FD.toast('图片大小不能超过 20MB', 'err');
      return;
    }
    BG.uploading = true;
    renderAll();
    const res = await FD.api.uploadAsset('background', file);
    BG.uploading = false;
    if (!res.ok || !res.data || res.data.ok !== true || !res.data.asset) {
      renderAll();
      FD.toast('上传失败：' + (res.error || (res.data && res.data.error) || '请稍后重试'), 'err');
      return;
    }
    const asset = res.data.asset;
    const image = FD.store.draft.background.image;
    if (image.asset) {
      renderAll();
      const choice = await FD.modal({
        title: '更换背景图',
        message: '是否重置四态（常规形态 / 展开形态 / 左贴边 / 右贴边）的偏移与缩放？',
        buttons: [
          { label: '重置为默认', value: 'reset', kind: 'primary' },
          { label: '保留当前变换', value: 'keep', kind: 'ghost' },
          { label: '取消', value: 'cancel', kind: 'ghost' }
        ]
      });
      if (choice === 'reset') {
        resetStates();
        image.asset = asset;
        FD.store.clearError('background.image.asset');
        FD.store.touch('bg-asset');
        BG.lastAsset = undefined;
        refresh();
        FD.toast('已更换背景图并重置四态变换', 'ok');
      } else if (choice === 'keep') {
        image.asset = asset;
        FD.store.clearError('background.image.asset');
        FD.store.touch('bg-asset');
        BG.lastAsset = undefined;
        refresh();
        FD.toast('已更换背景图，保留当前变换', 'ok');
      } else {
        renderAll();
        FD.toast('已取消更换图片，保留原背景图', 'info');
      }
    } else {
      resetStates();
      image.asset = asset;
      FD.store.clearError('background.image.asset');
      FD.store.touch('bg-asset');
      BG.lastAsset = undefined;
      refresh();
      FD.toast('已选择背景图，四态变换已初始化为默认值', 'ok');
    }
  }

  function onFilePicked() {
    const input = BG.fileInput;
    const file = input.files && input.files[0];
    input.value = '';
    if (file) handleUpload(file);
  }

  async function onClick(e) {
    const btn = e.target.closest && e.target.closest('[data-bg-act]');
    if (!btn || !BG.root.contains(btn)) return;
    const act = btn.getAttribute('data-bg-act');
    if (act === 'choose' || act === 'replace') {
      if (BG.uploading) return;
      BG.fileInput.value = '';
      BG.fileInput.click();
      return;
    }
    if (act === 'retry-image') {
      if (BG.lastAsset) { loadImage(BG.lastAsset); renderAll(); }
      return;
    }
    if (act === 'reset-view') {
      BG.view.zoom = 1; BG.view.panX = 0; BG.view.panY = 0;
      updateViewDom();
      return;
    }
    if (act === 'snap-side') {
      const side = btn.getAttribute('data-side') === 'left' ? 'left' : 'right';
      BG.snapSide = side;
      BG.selected = snapStateName();
      renderAll();
      return;
    }
    if (act === 'reset-state') {
      const s = stateOf(BG.selected);
      s.offset_x = 0; s.offset_y = 0; s.scale = 1.0;
      applyAllSamples();
      updateReadouts();
      FD.store.touch('bg-editor');
      return;
    }
    if (act === 'remove') {
      if (BG.uploading) return;
      const choice = await FD.modal({
        title: '移除背景图',
        message: '移除后悬浮球只显示背景色，四态偏移与缩放会重置为默认值。此操作仅修改草稿，保存并应用后生效。',
        buttons: [
          { label: '取消', value: 'cancel', kind: 'ghost' },
          { label: '移除', value: 'remove', kind: 'danger' }
        ]
      });
      if (choice !== 'remove') return;
      const image = FD.store.draft.background.image;
      image.asset = null;
      resetStates();
      FD.store.touch('bg-remove');
      BG.lastAsset = undefined;
      BG.selected = 'normal';
      refresh();
      FD.toast('已移除背景图', 'ok');
    }
  }

  /* ---------------- 对外接口 ---------------- */
  function refresh() {
    if (!BG.root) return;
    const draft = FD.store.draft;
    if (!draft) return;
    const image = draft.background.image = draft.background.image || {};
    if (!BG.snapInit) {
      BG.snapInit = true;
      BG.snapSide = (draft.ball && draft.ball.snap_side === 'left') ? 'left' : 'right';
    }
    if (BG.selected !== 'normal' && BG.selected !== 'expanded' && BG.selected !== snapStateName()) {
      BG.selected = 'normal';
    }
    const asset = image.asset || null;
    if (!asset) {
      BG.img = { src: null, w: 0, h: 0, status: 'idle', token: BG.img.token + 1 };
      BG.lastAsset = null;
    } else if (asset !== BG.lastAsset || BG.img.status === 'idle') {
      BG.lastAsset = asset;
      loadImage(asset);
    }
    renderAll();
  }

  function resetAll() {
    BG.snapInit = false;
    BG.lastAsset = undefined;
    BG.selected = 'normal';
    BG.snapSide = 'right';
    BG.view = { zoom: 1, panX: 0, panY: 0 };
    refresh();
  }

  function mount(root) {
    BG.root = root;
    root.innerHTML = '<div class="bg-editor" id="bgEditor">' +
      '<input type="file" id="bgFileInput" accept=".png,.jpg,.jpeg,.webp,.gif,.bmp" hidden>' +
      '<div id="bgEditorBody"></div>' +
      '</div>';
    BG.els.body = root.querySelector('#bgEditorBody');
    BG.fileInput = root.querySelector('#bgFileInput');
    BG.fileInput.addEventListener('change', onFilePicked);
    root.addEventListener('click', onClick);
    root.addEventListener('input', onInput);
    root.addEventListener('wheel', onWheel, { passive: false });
    root.addEventListener('pointerdown', onPointerDown);
    BG.mounted = true;
  }

  FD.bgEditor = {
    mount: mount,
    refresh: refresh,
    resetAll: resetAll
  };
})();
