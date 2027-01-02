"""FloDot 展开菜单布局与按钮内容适配（基准画布 1920×1080）。

所有长度先换算到「基准单位」（1920×1080 画布上的像素）再参与布局/校验，
运行时按所在屏幕的缩放系数整体放大或缩小，因此同一份配置在任何分辨率下
的布局判断完全一致。设置页 menu-editor.js 中有同一套算法的 JS 版本。
"""
import math

BASE_W = 1920.0
BASE_H = 1080.0
# 窗口 / 菜单宽高相对所在屏可用区的运行时上限比例（保存校验同用 90%）
RUNTIME_MAX_FRACTION = 0.9
# 按钮内文字字号阶梯（基准像素；12px≈9pt@96dpi，最小 8px 为基准的 2/3）
FONT_LADDER = (12, 11, 10, 9, 8)
FONT_BASE_PX = FONT_LADDER[0]
ICON_BASE_PX = 24.0
# 左右 / 上下内边距（基准单位）
PAD = 3.0
# 编辑器吸附阈值 / 自动落位间距（基准单位）
SNAP_BASE = 6.0
PLACE_GAP_BASE = 8.0
_EPS = 1e-6


def _num(value, default=0.0):
    try:
        f = float(value)
    except Exception:
        return default
    if not math.isfinite(f):
        return default
    return f


def _int(value, default=1):
    try:
        return int(round(float(value)))
    except Exception:
        return default


def _dict(value):
    return value if isinstance(value, dict) else {}


def screen_scale(avail_w, avail_h):
    """统一缩放系数 s = min(可用宽/1920, 可用高/1080)。"""
    w = _num(avail_w, 0.0)
    h = _num(avail_h, 0.0)
    if w <= 0 or h <= 0:
        return 1.0
    return min(w / BASE_W, h / BASE_H)


def simple_base_size(simple):
    """简易模式的标准按钮与派生菜单尺寸（基准单位）。"""
    simple = _dict(simple)
    cols = max(1, _int(simple.get("cols"), 1))
    rows = max(1, _int(simple.get("rows"), 1))
    cell_w = _num(simple.get("button_width"), 0.0) * BASE_W
    cell_h = _num(simple.get("button_height"), 0.0) * BASE_H
    return {
        "width": cols * cell_w,
        "height": rows * cell_h,
        "cols": cols,
        "rows": rows,
        "cell_width": cell_w,
        "cell_height": cell_h,
    }


def custom_base_size(custom):
    custom = _dict(custom)
    return {
        "width": _num(custom.get("width"), 0.0) * BASE_W,
        "height": _num(custom.get("height"), 0.0) * BASE_H,
    }


def menu_mode(menu):
    return "custom" if _dict(menu).get("mode") == "custom" else "simple"


def menu_base_size(menu):
    """当前模式下的菜单窗口尺寸（基准单位）。"""
    menu = _dict(menu)
    if menu_mode(menu) == "custom":
        return custom_base_size(menu.get("custom"))
    return simple_base_size(menu.get("simple"))


def menu_radius_base(menu):
    """圆角半径（基准单位）：窗口短边 × 圆角比例（0–0.5）。"""
    menu = _dict(menu)
    base = menu_base_size(menu)
    frac = max(0.0, min(0.5, _num(menu.get("radius"), 0.0)))
    return min(base["width"], base["height"]) * frac


def effective_scale(menu, avail_w, avail_h):
    """运行时的有效缩放系数：屏幕统一缩放 × 跨屏 90% 适配因子（≤1）。"""
    base = menu_base_size(menu)
    s = screen_scale(avail_w, avail_h)
    k = 1.0
    aw = _num(avail_w, 0.0)
    ah = _num(avail_h, 0.0)
    if base["width"] > 0 and base["height"] > 0 and aw > 0 and ah > 0:
        k = min(
            1.0,
            (RUNTIME_MAX_FRACTION * aw) / (base["width"] * s),
            (RUNTIME_MAX_FRACTION * ah) / (base["height"] * s),
        )
    return s * max(0.0, k), s, k


def buttons_of(menu):
    buttons = _dict(menu).get("buttons")
    return buttons if isinstance(buttons, list) else []


def button_valid(button):
    """与运行时 _button_valid 一致：有效标签 + 可执行动作才会绘制/响应。"""
    if not isinstance(button, dict):
        return False
    label = button.get("label")
    if not isinstance(label, str) or not label.strip():
        return False
    action = button.get("action") or {}
    return isinstance(action, dict) and action.get("type") in ("open_app", "shortcut", "run", "system")


def button_has_icon_rule(button):
    """保守判定按钮是否带图标（校验用；运行时按实际取到的图标重算）。"""
    if not isinstance(button, dict):
        return False
    icon = button.get("icon") or {}
    if isinstance(icon, dict) and icon.get("mode") == "custom":
        return bool(icon.get("asset"))
    action = button.get("action") or {}
    return isinstance(action, dict) and action.get("type") in ("open_app", "run", "system")


def simple_cells_base(menu):
    """简易模式：rows×cols 个等尺寸格子（基准单位），行优先、无间距。"""
    sb = simple_base_size(_dict(menu).get("simple"))
    out = []
    for r in range(sb["rows"]):
        for c in range(sb["cols"]):
            out.append(
                {
                    "index": r * sb["cols"] + c,
                    "x": c * sb["cell_width"],
                    "y": r * sb["cell_height"],
                    "w": sb["cell_width"],
                    "h": sb["cell_height"],
                }
            )
    return out


def _rect_of(button):
    rect = button.get("rect") if isinstance(button, dict) else None
    if not isinstance(rect, dict):
        return None
    vals = []
    for key in ("x", "y", "w", "h"):
        v = rect.get(key)
        if not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(float(v)):
            return None
        vals.append(float(v))
    return vals


def placed_buttons_base(menu):
    """自定义模式：已放置按钮的基准矩形（按窗口比例换算）。"""
    menu = _dict(menu)
    cb = custom_base_size(menu.get("custom"))
    out = []
    for i, b in enumerate(buttons_of(menu)):
        vals = _rect_of(b)
        if vals is None:
            continue
        x, y, w, h = vals
        if w <= 0 or h <= 0:
            continue
        out.append(
            {
                "index": i,
                "x": x * cb["width"],
                "y": y * cb["height"],
                "w": w * cb["width"],
                "h": h * cb["height"],
            }
        )
    return out


# ---------------------------------------------------------------------------
# 文字测量（Qt，与运行时绘制同一套字体；无 Qt 环境退化为确定性估算）
# ---------------------------------------------------------------------------
_qt_metrics_cache = {}


def _qt_metrics(px):
    px = int(px)
    if px in _qt_metrics_cache:
        return _qt_metrics_cache[px]
    fm = None
    try:
        from PySide6.QtGui import QFont, QFontMetricsF, QGuiApplication

        if QGuiApplication.instance() is not None:
            font = QFont("Microsoft YaHei")
            font.setPixelSize(px)
            font.setBold(True)
            fm = QFontMetricsF(font)
    except Exception:
        fm = None
    _qt_metrics_cache[px] = fm
    return fm


def _fallback_measure(text, px):
    w = 0.0
    for ch in str(text):
        w += float(px) * (1.0 if ord(ch) > 0x2E7F else 0.6)
    return w


def measure_text(text, px):
    fm = _qt_metrics(px)
    if fm is not None:
        try:
            return float(fm.horizontalAdvance(str(text)))
        except Exception:
            pass
    return _fallback_measure(text, px)


def line_height(px):
    fm = _qt_metrics(px)
    if fm is not None:
        try:
            return float(fm.height())
        except Exception:
            pass
    return float(px) * 1.32


# ---------------------------------------------------------------------------
# 按钮内容适配：基准字号单行 → 换行（不限行数）→ 缩字号（图标等比）→ 非法
# ---------------------------------------------------------------------------
def _wrap_lines(text, px, max_w, measure):
    lines = []
    cur = ""
    for ch in text:
        cand = cur + ch
        if measure(cand, px) > max_w + _EPS:
            if not cur:
                return None  # 单个字符都放不下
            lines.append(cur)
            cur = ch
            if measure(cur, px) > max_w + _EPS:
                return None
        else:
            cur = cand
    if cur:
        lines.append(cur)
    return lines or [""]


def fit_button(w_base, h_base, label, has_icon, measure=None, line_height_fn=None):
    """计算按钮内容布局。

    返回 dict：fits / font / icon / lines / line_widths / line_height / block_w / block_h
    坐标与尺寸均为基准单位。无效按钮（无标签/无动作）不参与适配，直接视为放得下。
    """
    measure = measure or measure_text
    line_height_fn = line_height_fn or line_height
    empty = {
        "fits": True,
        "font": 0,
        "icon": 0.0,
        "lines": [],
        "line_widths": [],
        "line_height": 0.0,
        "block_w": 0.0,
        "block_h": 0.0,
        "inner_w": 0.0,
        "inner_h": 0.0,
    }
    try:
        w_base = float(w_base)
        h_base = float(h_base)
    except Exception:
        return dict(empty, fits=False)
    inner_w = w_base - 2.0 * PAD
    inner_h = h_base - 2.0 * PAD
    if inner_w <= 0 or inner_h <= 0:
        return dict(empty, fits=False, inner_w=inner_w, inner_h=inner_h)
    text = str(label)
    best = None
    for px in FONT_LADDER:
        lh = float(line_height_fn(px))
        ipx = float(round(ICON_BASE_PX * px / FONT_BASE_PX)) if has_icon else 0.0
        lines = _wrap_lines(text, px, inner_w, measure)
        if lines is None:
            best = {
                "fits": False,
                "font": px,
                "icon": ipx,
                "lines": [],
                "line_widths": [],
                "line_height": lh,
                "block_w": 0.0,
                "block_h": 0.0,
                "inner_w": inner_w,
                "inner_h": inner_h,
            }
            continue
        widths = [measure(line, px) for line in lines]
        block_w = max([ipx] + widths)
        block_h = ipx + len(lines) * lh
        cand = {
            "fits": block_w <= inner_w + _EPS and block_h <= inner_h + _EPS,
            "font": px,
            "icon": ipx,
            "lines": lines,
            "line_widths": widths,
            "line_height": lh,
            "block_w": block_w,
            "block_h": block_h,
            "inner_w": inner_w,
            "inner_h": inner_h,
        }
        if cand["fits"]:
            return cand
        best = cand
    return best or dict(empty, fits=False, inner_w=inner_w, inner_h=inner_h)


def fit_for_menu(menu, mode=None):
    """按当前模式返回需要参与内容适配的按钮与基准尺寸列表。

    每项：{index, w, h, label, has_icon}。简易模式只检查容量内按钮；自定义模式只检查已放置按钮。
    """
    menu = _dict(menu)
    mode = mode or menu_mode(menu)
    buttons = buttons_of(menu)
    out = []
    if mode == "simple":
        sb = simple_base_size(menu.get("simple"))
        cap = sb["cols"] * sb["rows"]
        for i, b in enumerate(buttons):
            if i >= cap:
                continue
            if not button_valid(b):
                continue
            out.append(
                {
                    "index": i,
                    "w": sb["cell_width"],
                    "h": sb["cell_height"],
                    "label": str(b.get("label") or "").strip(),
                    "has_icon": button_has_icon_rule(b),
                }
            )
    else:
        for item in placed_buttons_base(menu):
            i = item["index"]
            b = buttons[i] if 0 <= i < len(buttons) else None
            if not button_valid(b):
                continue
            out.append(
                {
                    "index": i,
                    "w": item["w"],
                    "h": item["h"],
                    "label": str(b.get("label") or "").strip(),
                    "has_icon": button_has_icon_rule(b),
                }
            )
    return out


def rects_overlap(a, b, eps=1e-9):
    """两个 {x,y,w,h} 是否有正面积重叠（共边不算）。"""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return min(ax + aw, bx + bw) - max(ax, bx) > eps and min(ay + ah, by + bh) - max(ay, by) > eps
