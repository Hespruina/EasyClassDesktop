/* FloDot 设置页 — 保存前前端基础校验（与后端校验规则保持一致） */
(function () {
  'use strict';
  const FD = window.FD = window.FD || {};
  const U = FD.util;

  function isNum(v) { return typeof v === 'number' && isFinite(v); }
  function isInt(v) { return isNum(v) && Math.floor(v) === v; }

  const SYSTEM_ACTION_IDS = [
    'explorer', 'taskmgr', 'control_panel', 'show_desktop', 'lock',
    'press_esc', 'press_alt_f4', 'shutdown', 'restart', 'pwsh', 'cmd'
  ];
  const NETWORK_SCHEMES = ['http', 'https', 'ftp', 'ftps', 'sftp', 'smb', 'ssh', 'telnet', 'ws', 'wss'];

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
  function isBool(v) { return typeof v === 'boolean'; }

  function resolveRosterCount(ctx) {
    // ctx: {schema, params, appId, opts}
    const rosterField = (ctx.schema || []).find(function (x) { return x.type === 'roster'; });
    if (!rosterField || !ctx.opts || typeof ctx.opts.getRosterListCount !== 'function') return null;
    let source = 'local';
    if (rosterField.sourceKey) {
      const sf = ctx.schema.find(function (x) { return x.key === rosterField.sourceKey; });
      source = ctx.params[rosterField.sourceKey];
      if (source === undefined || source === null || source === '') source = sf && sf.default != null ? sf.default : '';
    }
    const listId = ctx.params[rosterField.key];
    if (source === '' || listId === undefined || listId === null || listId === '') return null;
    return ctx.opts.getRosterListCount(ctx.appId, source, listId);
  }

  function validateSchema(schema, params, basePath, add, ctx) {
    (schema || []).forEach(function (f) {
      if (!f || !f.key) return;
      const label = f.label || f.key;
      const val = params[f.key];
      const p = basePath + '.' + f.key;
      const empty = val === undefined || val === null || val === '';
      if (f.type === 'enum') {
        const opts = Array.isArray(f.options) ? f.options : [];
        if (f.required && empty) { add(p, '请选择' + label); return; }
        if (!empty && opts.length && !opts.some(function (o) { return String(o.value) === String(val); })) {
          add(p, label + '选项无效');
        }
      } else if (f.type === 'integer') {
        if (empty) { if (f.required) add(p, '请输入' + label); return; }
        const n = Number(val);
        if (!isFinite(n) || Math.floor(n) !== n) { add(p, label + '需为整数'); return; }
        const min = typeof f.min === 'number' ? f.min : null;
        if (min !== null && n < min) { add(p, label + '不能小于 ' + min); return; }
        let max = typeof f.max === 'number' ? f.max : null;
        if (f.max_from) {
          const cnt = resolveRosterCount(ctx);
          if (cnt !== null && cnt !== undefined) max = max === null ? cnt : Math.min(max, cnt);
        }
        if (max !== null && n > max) add(p, label + '不能超过 ' + max);
      } else if (f.type === 'roster') {
        if (f.required && empty) add(p, '请选择' + label);
      }
    });
  }

  /**
   * @param {object} draft 草稿配置
   * @param {object} opts { findShortcut(appId, shortcutId), getRosterListCount(appId, source, listId) }
   * @returns {Array<{path:string,message:string}>}
   */
  function validateConfig(draft, opts) {
    opts = opts || {};
    const errors = [];
    function add(path, message) { errors.push({ path: path, message: message }); }
    function hex(v) { return U.isHexColor(v); }
    if (!draft || typeof draft !== 'object') { add('', '配置格式错误'); return errors; }

    /* ---- 悬浮球 / 菜单 ---- */
    const ball = draft.ball || {};
    if (!isInt(ball.diameter) || ball.diameter < 48 || ball.diameter > 120) add('ball.diameter', '球直径需为 48–120 的整数');
    if (!hex(ball.content_color)) add('ball.content_color', '悬浮球内部图案颜色需为 #RRGGBB 或 #RRGGBBAA 格式');
    const menu = draft.menu || {};
    /* 菜单编排：与后端 validate_config / layout.py 保持同一套规则 */
    (function validateMenu() {
      const M = FD.menuModel;
      if (!M) return;
      if (menu.mode !== 'simple' && menu.mode !== 'custom') add('menu.mode', '编排模式必须为 simple 或 custom');
      const mode = menu.mode === 'custom' ? 'custom' : 'simple';
      if (!isNum(menu.radius) || menu.radius < 0 || menu.radius > 0.5) add('menu.radius', '圆角需为 0–50% 的数值（占窗口短边比例）');
      const simple = menu.simple;
      let simpleOk = !!simple && typeof simple === 'object' && !Array.isArray(simple);
      if (!simpleOk) add('menu.simple', '缺少简易模式配置');
      const sObj = simpleOk ? simple : {};
      if (!isInt(sObj.rows) || sObj.rows < 1 || sObj.rows > 5) { add('menu.simple.rows', '行数需为 1–5 的整数'); simpleOk = false; }
      if (!isInt(sObj.cols) || sObj.cols < 1 || sObj.cols > 5) { add('menu.simple.cols', '列数需为 1–5 的整数'); simpleOk = false; }
      if (!isNum(sObj.button_width) || sObj.button_width <= 0) { add('menu.simple.button_width', '标准按钮宽度需为大于 0 的比例值'); simpleOk = false; }
      if (!isNum(sObj.button_height) || sObj.button_height <= 0) { add('menu.simple.button_height', '标准按钮高度需为大于 0 的比例值'); simpleOk = false; }
      const custom = menu.custom;
      let customOk = false;
      if (custom === undefined || custom === null) {
        if (mode === 'custom') add('menu.custom', '完全自定义模式缺少窗口尺寸配置');
      } else if (typeof custom !== 'object' || Array.isArray(custom)) {
        add('menu.custom', '自定义窗口配置格式无效');
      } else {
        customOk = true;
        if (!isNum(custom.width) || custom.width <= 0) { add('menu.custom.width', '窗口宽度需为大于 0 的比例值'); customOk = false; }
        if (!isNum(custom.height) || custom.height <= 0) { add('menu.custom.height', '窗口高度需为大于 0 的比例值'); customOk = false; }
      }
      const menuButtons = Array.isArray(menu.buttons) ? menu.buttons : [];
      const placed = [];
      menuButtons.forEach(function (b, i) {
        if (!b || typeof b !== 'object') return;
        const r = b.rect;
        if (r === undefined || r === null) return;
        const p = 'menu.buttons.' + i + '.rect';
        if (typeof r !== 'object' || Array.isArray(r)) { add(p, '触发区格式无效'); return; }
        let ok = true;
        [['x', 'X'], ['y', 'Y'], ['w', '宽度'], ['h', '高度']].forEach(function (kv) {
          if (!isNum(r[kv[0]])) { add(p + '.' + kv[0], '触发区' + kv[1] + '必须为数值'); ok = false; }
        });
        if (!ok) return;
        if (r.w <= 0 || r.h <= 0) { add(p, '触发区宽高必须大于 0'); return; }
        if (r.x < -1e-6 || r.y < -1e-6 || r.x + r.w > 1 + 1e-6 || r.y + r.h > 1 + 1e-6) { add(p, '触发区必须完整位于窗口内'); return; }
        placed.push({ i: i, label: String(b.label || '').trim(), r: { x: r.x, y: r.y, w: r.w, h: r.h } });
      });
      for (let a = 0; a < placed.length; a++) {
        for (let b2 = a + 1; b2 < placed.length; b2++) {
          if (M.rectsOverlap(placed[a].r, placed[b2].r)) {
            const na = placed[a].label || ('第 ' + (placed[a].i + 1) + ' 个按钮');
            const nb = placed[b2].label || ('第 ' + (placed[b2].i + 1) + ' 个按钮');
            add('menu.buttons.' + placed[b2].i + '.rect', '触发区与按钮「' + na + '」重叠，不同按钮不可交叉');
            add('menu.buttons.' + placed[a].i + '.rect', '触发区与按钮「' + nb + '」重叠，不同按钮不可交叉');
          }
        }
      }
      const scr = M.screen();
      if (scr && scr.width > 0 && scr.height > 0) {
        const sc = M.screenScale(scr.width, scr.height);
        if (mode === 'custom' && customOk) {
          const cb = M.customBase(menu);
          if (cb.width * sc > 0.9 * scr.width + 1e-6) add('menu.custom.width', '按当前屏幕换算后窗口宽度超过屏幕可用区宽度的 90%');
          if (cb.height * sc > 0.9 * scr.height + 1e-6) add('menu.custom.height', '按当前屏幕换算后窗口高度超过屏幕可用区高度的 90%');
        }
        if (mode === 'simple' && simpleOk) {
          const sb = M.simpleBase(menu);
          if (sb.width * sc > 0.9 * scr.width + 1e-6) add('menu.simple.button_width', '按钮宽度 × 列数 按当前屏幕换算后超过屏幕可用区宽度的 90%');
          if (sb.height * sc > 0.9 * scr.height + 1e-6) add('menu.simple.button_height', '按钮高度 × 行数 按当前屏幕换算后超过屏幕可用区高度的 90%');
        }
      }
      if ((mode === 'simple' && simpleOk) || (mode === 'custom' && customOk)) {
        const items = [];
        if (mode === 'simple') {
          const sb = M.simpleBase(menu);
          const cap = sb.cols * sb.rows;
          menuButtons.forEach(function (b, i) {
            if (i >= cap || !M.buttonValid(b)) return;
            items.push({ i: i, w: sb.cellW, h: sb.cellH, label: String(b.label || '').trim(), icon: M.buttonHasIcon(b) });
          });
        } else {
          const cb = M.customBase(menu);
          menuButtons.forEach(function (b, i) {
            const r = b && b.rect;
            if (!r || typeof r !== 'object' || !M.buttonValid(b)) return;
            if (!isNum(r.w) || !isNum(r.h)) return;
            items.push({ i: i, w: r.w * cb.width, h: r.h * cb.height, label: String(b.label || '').trim(), icon: M.buttonHasIcon(b) });
          });
        }
        items.forEach(function (it) {
          if (M.fitButton(it.w, it.h, it.label, it.icon).fits) return;
          const nm = it.label || ('第 ' + (it.i + 1) + ' 个按钮');
          if (mode === 'simple') add('menu.buttons.' + it.i + '.label', '当前标准按钮尺寸放不下按钮「' + nm + '」的图标与文字（字号已到下限），请缩短标签或放大按钮');
          else add('menu.buttons.' + it.i + '.rect', '触发区尺寸放不下按钮「' + nm + '」的图标与文字（字号已到下限），请放大触发区或缩短标签');
        });
      }
    })();

    /* ---- 背景与四态背景图 ---- */
    const bg = draft.background || {};
    if (!hex(bg.color)) add('background.color', '背景色需为 #RRGGBB 或 #RRGGBBAA 格式');
    if (!isNum(bg.opacity) || bg.opacity < 0 || bg.opacity > 1) add('background.opacity', '背景透明度需在 0–100% 之间');
    const bimg = bg.image || {};
    ['normal', 'expanded', 'snap_left', 'snap_right'].forEach(function (st) {
      const s = bimg.states && bimg.states[st];
      if (!s) { add('background.image.states.' + st, '缺少背景图状态变换（' + st + '）'); return; }
      if (!isNum(s.offset_x) || s.offset_x < -4000 || s.offset_x > 4000) add('background.image.states.' + st + '.offset_x', '偏移 X 需在 -4000–4000 之间');
      if (!isNum(s.offset_y) || s.offset_y < -4000 || s.offset_y > 4000) add('background.image.states.' + st + '.offset_y', '偏移 Y 需在 -4000–4000 之间');
      if (!isNum(s.scale) || s.scale < 0.1 || s.scale > 5) add('background.image.states.' + st + '.scale', '缩放需在 10%–500% 之间');
    });

    /* ---- 模板（先收集模板 ID 供按钮引用校验） ---- */
    const templates = Array.isArray(draft.reveal_templates) ? draft.reveal_templates : [];
    const tplIds = new Set();
    let hasDefault = false;
    if (!templates.length) add('reveal_templates', '至少需要一个展示窗模板');
    templates.forEach(function (t, ti) {
      const p = 'reveal_templates.' + ti;
      if (!t || typeof t !== 'object') { add(p, '模板格式错误'); return; }
      if (!t.id) add(p + '.id', '模板 ID 无效');
      else if (tplIds.has(t.id)) add(p + '.id', '模板 ID 重复');
      else tplIds.add(t.id);
      if (t.id === 'default') hasDefault = true;
      const name = typeof t.name === 'string' ? t.name.trim() : '';
      if (name.length < 1 || name.length > 30) add(p + '.name', '模板名称需为 1–30 个字符');

      const w = t.window || {};
      if (!isInt(w.width) || w.width < 64 || w.width > 1920) add(p + '.window.width', '窗口宽度需为 64–1920 的整数');
      if (!isInt(w.height) || w.height < 64 || w.height > 1920) add(p + '.window.height', '窗口高度需为 64–1920 的整数');
      const maxR = Math.min(isNum(w.width) ? w.width : 64, isNum(w.height) ? w.height : 64) / 2;
      if (!isNum(w.border_radius) || w.border_radius < 0 || w.border_radius > maxR) add(p + '.window.border_radius', '圆角需在 0–' + Math.floor(maxR) + ' 之间');
      if (!isNum(w.opacity) || w.opacity < 0 || w.opacity > 1) add(p + '.window.opacity', '整体透明度需在 0–100% 之间');

      const tbg = t.background || {};
      const g = tbg.gradient || {};
      if (['solid', 'linear', 'radial'].indexOf(tbg.mode) < 0) add(p + '.background.mode', '背景模式无效');
      else if (tbg.mode === 'solid') {
        if (!hex(tbg.color)) add(p + '.background.color', '背景颜色需为 #RRGGBB 或 #RRGGBBAA 格式');
      } else {
        if (!hex(g.start_color)) add(p + '.background.gradient.start_color', '起始色需为 #RRGGBB 或 #RRGGBBAA 格式');
        if (!hex(g.end_color)) add(p + '.background.gradient.end_color', '结束色需为 #RRGGBB 或 #RRGGBBAA 格式');
        if (tbg.mode === 'linear') {
          if (!isNum(g.angle) || g.angle < 0 || g.angle > 360) add(p + '.background.gradient.angle', '渐变角度需在 0–360 之间');
        } else {
          if (!isNum(g.center_x) || g.center_x < 0 || g.center_x > 100) add(p + '.background.gradient.center_x', '渐变中心 X 需在 0–100% 之间');
          if (!isNum(g.center_y) || g.center_y < 0 || g.center_y > 100) add(p + '.background.gradient.center_y', '渐变中心 Y 需在 0–100% 之间');
        }
      }
      const timg = tbg.image || {};
      if (!isNum(timg.opacity) || timg.opacity < 0 || timg.opacity > 1) add(p + '.background.image.opacity', '背景图透明度需在 0–100% 之间');

      const els = Array.isArray(t.elements) ? t.elements : [];
      const elIds = new Set();
      els.forEach(function (el, ei) {
        const ep = p + '.elements.' + ei;
        if (!el || typeof el !== 'object') { add(ep, '元素格式错误'); return; }
        if (!el.id) add(ep + '.id', '元素 ID 无效');
        else if (elIds.has(el.id)) add(ep + '.id', '元素 ID 重复');
        else elIds.add(el.id);
        const type = el.type;
        if (['name', 'text', 'random_prefix', 'image', 'svg'].indexOf(type) < 0) { add(ep + '.type', '元素类型无效'); return; }
        if (!isInt(el.width) || el.width < 1 || el.width > 2000) add(ep + '.width', '宽度需为 1–2000 的整数');
        if (!isInt(el.height) || el.height < 1 || el.height > 2000) add(ep + '.height', '高度需为 1–2000 的整数');
        if (!isNum(el.x) || el.x < -4000 || el.x > 4000) add(ep + '.x', 'X 坐标需在 -4000–4000 之间');
        if (!isNum(el.y) || el.y < -4000 || el.y > 4000) add(ep + '.y', 'Y 坐标需在 -4000–4000 之间');
        if (!isNum(el.rotation) || el.rotation < 0 || el.rotation > 360) add(ep + '.rotation', '旋转角度需在 0–360 之间');
        if (!isNum(el.opacity) || el.opacity < 0 || el.opacity > 1) add(ep + '.opacity', '不透明度需在 0–100% 之间');
        if (['name', 'text', 'random_prefix'].indexOf(type) >= 0) {
          if (!isInt(el.font_size) || el.font_size < 8 || el.font_size > 400) add(ep + '.font_size', '字号需为 8–400 的整数');
          if (!hex(el.color)) add(ep + '.color', '字色需为 #RRGGBB 或 #RRGGBBAA 格式');
          if (['left', 'center', 'right'].indexOf(el.halign) < 0) add(ep + '.halign', '水平对齐无效');
          if (['top', 'middle', 'bottom'].indexOf(el.valign) < 0) add(ep + '.valign', '垂直对齐无效');
          if (['shrink', 'clip', 'wrap'].indexOf(el.fit_mode) < 0) add(ep + '.fit_mode', '适配方式无效');
        } else {
          if (!el.asset) add(ep + '.asset', type === 'svg' ? '请选择 SVG 资源' : '请选择图片资源');
          else if (type === 'svg' && !/\.svg$/i.test(String(el.asset))) add(ep + '.asset', 'SVG 元素资源必须为 .svg 文件');
          else if (type === 'image' && /\.svg$/i.test(String(el.asset))) add(ep + '.asset', '图片元素不支持 SVG 资源，请使用 SVG 元素');
        }
      });
    });
    if (templates.length && !hasDefault) add('reveal_templates', '缺少默认模板（default）');

    /* ---- 按钮 ---- */
    const buttons = Array.isArray(menu.buttons) ? menu.buttons : [];
    if (buttons.length > 25) add('menu.buttons', '按钮数量最多 25 个');
    const btnIds = new Set();
    buttons.forEach(function (b, i) {
      const p = 'menu.buttons.' + i;
      if (!b || typeof b !== 'object') { add(p, '按钮格式错误'); return; }
      if (!b.id || typeof b.id !== 'string') add(p + '.id', '按钮 ID 无效');
      else if (btnIds.has(b.id)) add(p + '.id', '按钮 ID 重复');
      else btnIds.add(b.id);
      const label = typeof b.label === 'string' ? b.label.trim() : '';
      if (label.length < 1) add(p + '.label', '请输入按钮标签');
      else if (label.length > 20) add(p + '.label', '按钮标签最多 20 个字符');

      const a = b.action || {};
      const type = a.type;
      if (['none', 'open_app', 'shortcut', 'run', 'system'].indexOf(type) < 0) add(p + '.action.type', '动作类型无效');
      if (type === 'open_app') {
        if (!a.app_id) add(p + '.action.app_id', '请选择要打开的应用');
      } else if (type === 'shortcut') {
        if (!a.app_id) add(p + '.action.app_id', '请选择快捷操作所属应用');
        if (!a.shortcut_id) add(p + '.action.shortcut_id', '请选择快捷操作');
        if (!a.params || typeof a.params !== 'object' || Array.isArray(a.params)) {
          add(p + '.params', '快捷操作参数格式错误');
        } else if (a.app_id && a.shortcut_id && typeof opts.findShortcut === 'function') {
          const sc = opts.findShortcut(a.app_id, a.shortcut_id);
          if (sc && Array.isArray(sc.params_schema)) {
            validateSchema(sc.params_schema, a.params, p + '.params', add, {
              schema: sc.params_schema, params: a.params, appId: a.app_id, opts: opts
            });
          }
        }
      } else if (type === 'run') {
        const params = a.params;
        if (!params || typeof params !== 'object' || Array.isArray(params)) {
          add(p + '.action.params', '打开文件参数格式错误');
        } else {
          const target = typeof params.path === 'string' ? params.path.trim() : '';
          if (!target) add(p + '.action.params.path', '请选择要打开的文件、文件夹或链接');
          else {
            const scheme = urlScheme(target);
            if (scheme && NETWORK_SCHEMES.indexOf(scheme) >= 0 && params.elevate === true) {
              add(p + '.action.params.elevate', '网络协议链接不支持以管理员权限打开');
            }
          }
          if (!isBool(params.elevate)) add(p + '.action.params.elevate', '以管理员权限必须为布尔值');
          if (params.elevate_mode !== 'instant' && params.elevate_mode !== 'admin_autostart') {
            add(p + '.action.params.elevate_mode', '提权方式无效');
          }
        }
      } else if (type === 'system') {
        const params = (!a.params || typeof a.params !== 'object' || Array.isArray(a.params)) ? null : a.params;
        if (SYSTEM_ACTION_IDS.indexOf(a.system_id) < 0) add(p + '.action.system_id', '请选择系统操作');
        else if (!params) {
          add(p + '.action.params', '系统操作参数格式错误');
        } else {
          const sid = a.system_id;
          if (sid === 'shutdown' || sid === 'restart') {
            if (!isBool(params.confirm)) add(p + '.action.params.confirm', '二次确认必须为布尔值');
          } else if (sid === 'pwsh' || sid === 'cmd') {
            if (typeof params.command !== 'string' || !params.command.trim()) add(p + '.action.params.command', '请输入要执行的命令');
            if (!isBool(params.show_window)) add(p + '.action.params.show_window', '显示窗口必须为布尔值');
            if (!isBool(params.elevate)) add(p + '.action.params.elevate', '以管理员权限必须为布尔值');
            if (params.elevate_mode !== 'instant' && params.elevate_mode !== 'admin_autostart') {
              add(p + '.action.params.elevate_mode', '提权方式无效');
            }
          }
        }
      }
      if (a.template_id) {
        if (!tplIds.has(a.template_id)) add(p + '.action.template_id', '所选展示窗模板不存在');
      } else if (type === 'shortcut') {
        add(p + '.action.template_id', '请选择展示窗模板');
      }
      const ic = b.icon || {};
      if (['auto', 'custom'].indexOf(ic.mode) < 0) add(p + '.icon.mode', '图标模式无效');
      if (ic.mode === 'custom' && !ic.asset) add(p + '.icon.asset', '请上传自定义图标');
    });

    /* ---- 导入字体 ---- */
    const fonts = Array.isArray(draft.fonts) ? draft.fonts : [];
    fonts.forEach(function (f, i) {
      if (!f || !f.asset) add('fonts.' + i + '.asset', '字体资源无效');
      else if (!/\.(ttf|otf)$/i.test(String(f.asset))) add('fonts.' + i + '.asset', '字体仅支持 .ttf / .otf');
    });

    return errors;
  }

  FD.validateConfig = validateConfig;
})();
