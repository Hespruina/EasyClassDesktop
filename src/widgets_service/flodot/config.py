"""FloDot 配置模型、校验与资产/字体管理。

配置权威位于 Widgets 进程，持久化到 ``<data>/flodot/config.json``，
资产文件保存在 ``<data>/flodot/assets/``（配置中只保存纯文件名）。
"""
import copy
import json
import logging
import math
import os
import re
import shutil
from pathlib import Path

from easyclass_sdk import paths, winactions

from . import action_defs
from . import layout as layout_mod

log = logging.getLogger("widgets_service.flodot.config")

SCHEMA = 2
# 默认菜单圆角：旧版 15px / 默认菜单短边 80px = 18.75%
DEFAULT_MENU_RADIUS = 15.0 / 80.0
DEFAULT_BUTTON_W = 180.0 / 1920.0
DEFAULT_BUTTON_H = 40.0 / 1080.0
DEFAULT_CUSTOM_W = 180.0 / 1920.0
DEFAULT_CUSTOM_H = 80.0 / 1080.0

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_TEXT_TYPES = ("name", "text", "random_prefix")
_ELEMENT_TYPES = ("name", "text", "random_prefix", "image", "svg")
_FONT_EXTS = (".ttf", ".otf")


# ---------------------------------------------------------------------------
# 路径
# ---------------------------------------------------------------------------
def root_dir() -> Path:
    return paths.app_data_dir() / "flodot"


def config_path() -> Path:
    return root_dir() / "config.json"


def assets_dir() -> Path:
    p = root_dir() / "assets"
    p.mkdir(parents=True, exist_ok=True)
    return p


# ---------------------------------------------------------------------------
# 默认配置
# ---------------------------------------------------------------------------
def default_template() -> dict:
    return {
        "id": "default",
        "name": "默认模板",
        "window": {"width": 360, "height": 160, "border_radius": 16, "opacity": 1.0},
        "background": {
            "mode": "solid",
            "color": "#161D24",
            "gradient": {
                "start_color": "#161D24",
                "end_color": "#0F1419",
                "angle": 0,
                "center_x": 50,
                "center_y": 50,
            },
            "image": {"asset": None, "opacity": 1.0},
        },
        "elements": [
            {
                "id": "default_name",
                "type": "name",
                "text": "",
                "x": 20,
                "y": 30,
                "width": 320,
                "height": 100,
                "rotation": 0,
                "opacity": 1.0,
                "font_family": "Microsoft YaHei",
                "font_size": 48,
                "color": "#FFFFFF",
                "bold": True,
                "italic": False,
                "halign": "center",
                "valign": "middle",
                "fit_mode": "shrink",
                "asset": None,
            }
        ],
    }


def builtin_fallback_template() -> dict:
    """内置极简模板：360×160 深色卡片 + 居中白字姓名。"""
    tpl = default_template()
    tpl["id"] = "builtin"
    tpl["name"] = "内置模板"
    return tpl


def default_config() -> dict:
    return {
        "schema": SCHEMA,
        "enabled": True,
        "ball": {
            "diameter": 80, "x": 0, "y": 0, "snapped": True, "snap_side": "right",
            "content_color": "#FFFFFF",
        },
        "background": {
            "color": "#1E90FF",
            "opacity": 0.85,
            "image": {
                "asset": None,
                "states": {
                    "normal": {"offset_x": 0, "offset_y": 0, "scale": 1.0},
                    "expanded": {"offset_x": 0, "offset_y": 0, "scale": 1.0},
                    "snap_left": {"offset_x": 0, "offset_y": 0, "scale": 1.0},
                    "snap_right": {"offset_x": 0, "offset_y": 0, "scale": 1.0},
                },
            },
        },
        "menu": default_menu(),
        "fonts": [],
        "reveal_templates": [default_template()],
    }


def default_menu() -> dict:
    """简易模式（默认）的菜单配置；custom 块在首次切到完全自定义时生成。"""
    return {
        "mode": "simple",
        "radius": DEFAULT_MENU_RADIUS,
        "simple": {
            "rows": 2,
            "cols": 1,
            "button_width": DEFAULT_BUTTON_W,
            "button_height": DEFAULT_BUTTON_H,
        },
        "buttons": [],
    }


def snap_ball_x(diameter: int, geo, side: str = "right") -> int:
    """计算贴边时悬浮球窗口的精确 x 坐标（可见半圆的平直边与屏幕边缘严格重合）。

    贴边后窗口有一半位于屏幕外：
      * 左贴边：窗口左半部分被裁掉，可见部分从窗口第 ``d // 2`` 列开始；
      * 右贴边：窗口右半部分被裁掉，可见部分到窗口第 ``d - d // 2`` 列结束。
    按 Qt 的整数坐标约定（``QRect.right()`` 为闭区间最右列，屏幕右边界是其 +1），
    以此反推窗口 x，保证贴边后不残留任何像素空隙。
    """
    d = max(1, int(diameter))
    if side == "left":
        return int(geo.left()) - d // 2
    visible = d - d // 2
    return int(geo.right()) + 1 - visible


def default_ball_position(diameter: int, geo, side: str = "right"):
    """根据屏幕 availableGeometry（QRect）计算默认右侧/左侧贴边垂直居中位置。"""
    d = max(1, int(diameter))
    x = snap_ball_x(d, geo, side)
    y = geo.center().y() - d // 2
    return int(x), int(y)


# ---------------------------------------------------------------------------
# 默认值补齐（缺失字段补默认值，未知字段忽略）
# ---------------------------------------------------------------------------
def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _merge_state(value) -> dict:
    d = _dict(value)
    return {
        "offset_x": d.get("offset_x", 0),
        "offset_y": d.get("offset_y", 0),
        "scale": d.get("scale", 1.0),
    }


def merge_button_defaults(item) -> dict:
    item = _dict(item)
    action = _dict(item.get("action"))
    atype = action.get("type", "none")
    system_id = action.get("system_id", "")
    if not isinstance(system_id, str):
        system_id = ""
    params = action.get("params", {})
    if not isinstance(params, dict):
        params = {}
    else:
        params = dict(params)
    if atype == "run":
        for key, value in action_defs.default_run_params().items():
            params.setdefault(key, value)
    elif atype == "system" and system_id in action_defs.SYSTEM_ACTIONS_BY_ID:
        for key, value in action_defs.default_system_params(system_id).items():
            params.setdefault(key, value)
    icon = _dict(item.get("icon"))
    rect = item.get("rect")
    if isinstance(rect, dict):
        rect_out = dict(rect)
    elif rect is None:
        rect_out = None
    else:
        rect_out = rect  # 保留原始值，交给校验报错
    return {
        "id": item.get("id", ""),
        "action": {
            "type": atype,
            "app_id": action.get("app_id", ""),
            "shortcut_id": action.get("shortcut_id", ""),
            "system_id": system_id,
            "params": params,
            "template_id": action.get("template_id", "default"),
        },
        "label": item.get("label", ""),
        "icon": {"mode": icon.get("mode", "auto"), "asset": icon.get("asset", None)},
        "rect": rect_out,
    }


def merge_element_defaults(item) -> dict:
    item = _dict(item)
    return {
        "id": item.get("id", ""),
        "type": item.get("type", "name"),
        "text": item.get("text", ""),
        "x": item.get("x", 0),
        "y": item.get("y", 0),
        "width": item.get("width", 240),
        "height": item.get("height", 80),
        "rotation": item.get("rotation", 0),
        "opacity": item.get("opacity", 1.0),
        "font_family": item.get("font_family", "Microsoft YaHei"),
        "font_size": item.get("font_size", 48),
        "color": item.get("color", "#FFFFFF"),
        "bold": item.get("bold", False),
        "italic": item.get("italic", False),
        "halign": item.get("halign", "center"),
        "valign": item.get("valign", "middle"),
        "fit_mode": item.get("fit_mode", "shrink"),
        "asset": item.get("asset", None),
    }


def merge_template_defaults(item, fallback_id: str = "", fallback_name: str = "") -> dict:
    item = _dict(item)
    window = _dict(item.get("window"))
    bg = _dict(item.get("background"))
    grad = _dict(bg.get("gradient"))
    bg_img = _dict(bg.get("image"))
    elements = item.get("elements")
    if not isinstance(elements, list):
        elements = []
    return {
        "id": item.get("id", fallback_id),
        "name": item.get("name", fallback_name),
        "window": {
            "width": window.get("width", 360),
            "height": window.get("height", 160),
            "border_radius": window.get("border_radius", 16),
            "opacity": window.get("opacity", 1.0),
        },
        "background": {
            "mode": bg.get("mode", "solid"),
            "color": bg.get("color", "#161D24"),
            "gradient": {
                "start_color": grad.get("start_color", "#161D24"),
                "end_color": grad.get("end_color", "#0F1419"),
                "angle": grad.get("angle", 0),
                "center_x": grad.get("center_x", 50),
                "center_y": grad.get("center_y", 50),
            },
            "image": {
                "asset": bg_img.get("asset", None),
                "opacity": bg_img.get("opacity", 1.0),
            },
        },
        "elements": [merge_element_defaults(e) for e in elements],
    }


def merge_config_defaults(draft) -> dict:
    draft = _dict(draft)
    ball = _dict(draft.get("ball"))
    background = _dict(draft.get("background"))
    image = _dict(background.get("image"))
    states = _dict(image.get("states"))
    menu = _dict(draft.get("menu"))

    raw_buttons = menu.get("buttons")
    if not isinstance(raw_buttons, list):
        raw_buttons = []
    simple_raw = _dict(menu.get("simple"))
    simple = {
        "rows": simple_raw.get("rows", 2),
        "cols": simple_raw.get("cols", 1),
        "button_width": simple_raw.get("button_width", DEFAULT_BUTTON_W),
        "button_height": simple_raw.get("button_height", DEFAULT_BUTTON_H),
    }
    custom_raw = menu.get("custom")
    if isinstance(custom_raw, dict):
        custom = {
            "width": custom_raw.get("width", DEFAULT_CUSTOM_W),
            "height": custom_raw.get("height", DEFAULT_CUSTOM_H),
        }
    else:
        custom = custom_raw  # None 或非法值原样保留

    raw_fonts = draft.get("fonts")
    if not isinstance(raw_fonts, list):
        raw_fonts = []
    fonts = []
    for f in raw_fonts:
        f = _dict(f)
        fonts.append({"asset": f.get("asset", None), "name": f.get("name", "")})

    if "reveal_templates" in draft:
        raw_templates = draft.get("reveal_templates")
        templates = [merge_template_defaults(t) for t in raw_templates] if isinstance(raw_templates, list) else []
    else:
        templates = [default_template()]

    enabled_raw = draft.get("enabled", True)
    if isinstance(enabled_raw, str):
        enabled = enabled_raw.strip().lower() not in ("", "0", "false", "no")
    else:
        enabled = bool(enabled_raw)

    return {
        "schema": SCHEMA,
        "enabled": enabled,
        "ball": {
            "diameter": ball.get("diameter", 80),
            "x": ball.get("x", 0),
            "y": ball.get("y", 0),
            "snapped": ball.get("snapped", True),
            "snap_side": ball.get("snap_side", "right"),
            "content_color": ball.get("content_color", "#FFFFFF"),
        },
        "background": {
            "color": background.get("color", "#1E90FF"),
            "opacity": background.get("opacity", 0.85),
            "image": {
                "asset": image.get("asset", None),
                "states": {
                    "normal": _merge_state(states.get("normal")),
                    "expanded": _merge_state(states.get("expanded")),
                    "snap_left": _merge_state(states.get("snap_left")),
                    "snap_right": _merge_state(states.get("snap_right")),
                },
            },
        },
        "menu": {
            "mode": menu.get("mode", "simple"),
            "radius": menu.get("radius", DEFAULT_MENU_RADIUS),
            "simple": simple,
            "custom": custom,
            "buttons": [merge_button_defaults(b) for b in raw_buttons],
        },
        "fonts": fonts,
        "reveal_templates": templates,
    }


# ---------------------------------------------------------------------------
# 校验辅助
# ---------------------------------------------------------------------------
def _nonempty_str(value) -> bool:
    return isinstance(value, str) and bool(value.replace("\x00", "").strip())


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _is_int_like(value) -> bool:
    return _is_number(value) and float(value).is_integer()


def _is_hex_color(value) -> bool:
    return isinstance(value, str) and bool(_HEX_RE.match(value.strip()))


def asset_exists(name) -> bool:
    if not isinstance(name, str):
        return False
    name = name.replace("\x00", "").strip()
    if not name or name in (".", ".."):
        return False
    if "/" in name or "\\" in name or ":" in name:
        return False
    if Path(name).name != name:
        return False
    try:
        return (assets_dir() / name).is_file()
    except Exception:
        return False


def _validate_template_fields(tpl: dict, p: str, errors: list) -> None:
    def err(path: str, message: str):
        errors.append({"path": f"{p}.{path}" if path else p, "message": message})

    name = tpl.get("name")
    if not isinstance(name, str) or not (1 <= len(name.replace("\x00", "").strip()) <= 30):
        err("name", "模板名称长度需为 1–30 个字符")

    win = _dict(tpl.get("window"))
    w = win.get("width")
    h = win.get("height")
    w_ok = _is_int_like(w) and 64 <= float(w) <= 1920
    h_ok = _is_int_like(h) and 64 <= float(h) <= 1920
    if not w_ok:
        err("window.width", "窗口宽度必须为 64–1920 的整数")
    if not h_ok:
        err("window.height", "窗口高度必须为 64–1920 的整数")
    radius = win.get("border_radius")
    if w_ok and h_ok:
        max_r = min(float(w), float(h)) / 2.0
        if not (_is_number(radius) and 0 <= float(radius) <= max_r):
            err("window.border_radius", "圆角半径超出允许范围（0–min(宽,高)/2）")
    elif not (_is_number(radius) and float(radius) >= 0):
        err("window.border_radius", "圆角半径不能为负数")
    opacity = win.get("opacity")
    if not (_is_number(opacity) and 0 <= float(opacity) <= 1):
        err("window.opacity", "整体透明度必须为 0–1")

    bg = _dict(tpl.get("background"))
    if bg.get("mode") not in ("solid", "linear", "radial"):
        err("background.mode", "背景模式必须为 solid、linear 或 radial")
    if not _is_hex_color(bg.get("color")):
        err("background.color", "背景颜色格式无效，应为 #RRGGBB 或 #RRGGBBAA")
    grad = _dict(bg.get("gradient"))
    if not _is_hex_color(grad.get("start_color")):
        err("background.gradient.start_color", "渐变起始颜色格式无效")
    if not _is_hex_color(grad.get("end_color")):
        err("background.gradient.end_color", "渐变结束颜色格式无效")
    angle = grad.get("angle")
    if not (_is_number(angle) and 0 <= float(angle) <= 360):
        err("background.gradient.angle", "渐变角度必须为 0–360")
    cx = grad.get("center_x")
    if not (_is_number(cx) and 0 <= float(cx) <= 100):
        err("background.gradient.center_x", "径向渐变中心 X 必须为 0–100")
    cy = grad.get("center_y")
    if not (_is_number(cy) and 0 <= float(cy) <= 100):
        err("background.gradient.center_y", "径向渐变中心 Y 必须为 0–100")
    bg_img = _dict(bg.get("image"))
    bg_asset = bg_img.get("asset")
    if bg_asset not in (None, "") and not asset_exists(bg_asset):
        err("background.image.asset", "背景图片不存在")
    img_opacity = bg_img.get("opacity")
    if not (_is_number(img_opacity) and 0 <= float(img_opacity) <= 1):
        err("background.image.opacity", "背景图片透明度必须为 0–1")

    elements = tpl.get("elements")
    if not isinstance(elements, list):
        elements = []
    seen_ids = set()
    for j, e in enumerate(elements):
        e = _dict(e)
        ep = f"elements[{j}]"
        eid = e.get("id")
        if not _nonempty_str(eid):
            err(f"{ep}.id", "元素 id 不能为空")
        else:
            sid = eid.replace("\x00", "").strip()
            if sid in seen_ids:
                err(f"{ep}.id", "元素 id 在模板内重复")
            else:
                seen_ids.add(sid)
        etype = e.get("type")
        if etype not in _ELEMENT_TYPES:
            err(f"{ep}.type", "元素类型必须为 name、text、random_prefix、image 或 svg")
        for key, label in (("x", "X 坐标"), ("y", "Y 坐标")):
            v = e.get(key)
            if not (_is_number(v) and -4000 <= float(v) <= 4000):
                err(f"{ep}.{key}", f"{label}必须为 -4000–4000 的数值")
        for key, label in (("width", "宽度"), ("height", "高度")):
            v = e.get(key)
            if not (_is_number(v) and 1 <= float(v) <= 2000):
                err(f"{ep}.{key}", f"{label}必须为 1–2000 的数值")
        rotation = e.get("rotation")
        if not (_is_number(rotation) and 0 <= float(rotation) <= 360):
            err(f"{ep}.rotation", "旋转角度必须为 0–360")
        eop = e.get("opacity")
        if not (_is_number(eop) and 0 <= float(eop) <= 1):
            err(f"{ep}.opacity", "元素不透明度必须为 0–1")
        if etype in _TEXT_TYPES:
            fs = e.get("font_size")
            if not (_is_number(fs) and 8 <= float(fs) <= 400):
                err(f"{ep}.font_size", "字号必须为 8–400")
            if e.get("halign") not in ("left", "center", "right"):
                err(f"{ep}.halign", "水平对齐必须为 left、center 或 right")
            if e.get("valign") not in ("top", "middle", "bottom"):
                err(f"{ep}.valign", "垂直对齐必须为 top、middle 或 bottom")
            if e.get("fit_mode") not in ("shrink", "clip", "wrap"):
                err(f"{ep}.fit_mode", "适配方式必须为 shrink、clip 或 wrap")
            if not _is_hex_color(e.get("color")):
                err(f"{ep}.color", "文字颜色格式无效，应为 #RRGGBB 或 #RRGGBBAA")
        if etype in ("image", "svg"):
            asset = e.get("asset")
            if not asset_exists(asset):
                err(f"{ep}.asset", "资源文件不存在")
            elif etype == "svg" and Path(str(asset).replace("\x00", "").strip()).suffix.lower() != ".svg":
                err(f"{ep}.asset", "SVG 元素资源扩展名必须为 .svg")


def _validate_elevate_fields(params: dict, sp: str, err) -> None:
    elevate = params.get("elevate")
    if not isinstance(elevate, bool):
        err(f"{sp}.elevate", "以管理员权限必须为布尔值")
    mode = params.get("elevate_mode")
    if mode not in action_defs.ELEVATE_MODES:
        err(f"{sp}.elevate_mode", "提权方式必须为 instant 或 admin_autostart")


def _validate_run_action(action: dict, sp: str, err) -> None:
    params = _dict(action.get("params"))
    path = params.get("path")
    if not isinstance(path, str) or not path.replace("\x00", "").strip():
        err(f"{sp}.params.path", "请选择要打开的文件、文件夹或链接")
    else:
        cleaned = winactions.clean_target_text(path)
        scheme = winactions.url_scheme(cleaned)
        if scheme:
            if scheme in winactions.NETWORK_SCHEMES and params.get("elevate") is True:
                err(f"{sp}.params.elevate", "网络协议链接不支持以管理员权限打开")
        else:
            expanded = winactions.expand_target(cleaned)
            if not expanded or not os.path.exists(expanded):
                err(f"{sp}.params.path", "路径不存在")
    _validate_elevate_fields(params, f"{sp}.params", err)


def _validate_system_action(action: dict, sp: str, err) -> None:
    system_id = action.get("system_id")
    spec = action_defs.SYSTEM_ACTIONS_BY_ID.get(system_id) if isinstance(system_id, str) else None
    if spec is None:
        err(f"{sp}.system_id", "请选择系统操作")
        return
    params = _dict(action.get("params"))
    kind = spec.get("kind")
    if kind == "confirm":
        if not isinstance(params.get("confirm"), bool):
            err(f"{sp}.params.confirm", "二次确认必须为布尔值")
    elif kind == "command":
        command = params.get("command")
        if not isinstance(command, str) or not command.replace("\x00", "").strip():
            err(f"{sp}.params.command", "请输入要执行的命令")
        cwd = params.get("cwd")
        if cwd not in (None, ""):
            if not isinstance(cwd, str):
                err(f"{sp}.params.cwd", "工作目录格式无效")
            else:
                expanded = winactions.expand_target(cwd)
                if not expanded or not os.path.isdir(expanded):
                    err(f"{sp}.params.cwd", "工作目录不存在")
        if not isinstance(params.get("show_window"), bool):
            err(f"{sp}.params.show_window", "显示窗口必须为布尔值")
        _validate_elevate_fields(params, f"{sp}.params", err)


def validate_config(cfg: dict, screen_size=None, check_fit=True) -> list:
    """校验补齐默认值后的完整配置，返回 [{path, message}]。

    screen_size：可选 (可用宽, 可用高)（球所在屏幕的逻辑像素），传入时额外校验
    当前模式窗口（或简易模式派生菜单）不超过该屏可用区的 90%。
    check_fit：是否校验按钮内容适配下限（加载旧配置时放宽，仅保存时强制）。
    """
    errors = []

    def err(path: str, message: str):
        errors.append({"path": path, "message": message})

    ball = _dict(cfg.get("ball"))
    diameter = ball.get("diameter")
    if not (_is_int_like(diameter) and 48 <= float(diameter) <= 120):
        err("ball.diameter", "球直径必须为 48–120 的整数")
    for key, label in (("x", "X 坐标"), ("y", "Y 坐标")):
        if not _is_number(ball.get(key)):
            err(f"ball.{key}", f"悬浮球{label}必须为数值")
    if not isinstance(ball.get("snapped"), bool):
        err("ball.snapped", "snapped 必须为布尔值")
    if ball.get("snap_side") not in (None, "left", "right"):
        err("ball.snap_side", "snap_side 必须为 left、right 或 null")
    if not _is_hex_color(ball.get("content_color")):
        err("ball.content_color", "悬浮球内部图案颜色格式无效，应为 #RRGGBB 或 #RRGGBBAA")

    bg = _dict(cfg.get("background"))
    if not _is_hex_color(bg.get("color")):
        err("background.color", "背景颜色格式无效，应为 #RRGGBB 或 #RRGGBBAA")
    if not (_is_number(bg.get("opacity")) and 0 <= float(bg["opacity"]) <= 1):
        err("background.opacity", "背景透明度必须为 0–1")
    image = _dict(bg.get("image"))
    asset = image.get("asset")
    if asset not in (None, "") and not asset_exists(asset):
        err("background.image.asset", "背景图片不存在")
    states = _dict(image.get("states"))
    for state in ("normal", "expanded", "snap_left", "snap_right"):
        st = _dict(states.get(state))
        sp = f"background.image.states.{state}"
        for key in ("offset_x", "offset_y"):
            v = st.get(key)
            if not (_is_number(v) and -4000 <= float(v) <= 4000):
                err(f"{sp}.{key}", "偏移量必须为 -4000–4000 的数值")
        scale = st.get("scale")
        if not (_is_number(scale) and 0.1 <= float(scale) <= 5.0):
            err(f"{sp}.scale", "缩放比例必须为 0.1–5.0")

    menu = _dict(cfg.get("menu"))
    mode = menu.get("mode")
    if mode not in ("simple", "custom"):
        err("menu.mode", "编排模式必须为 simple 或 custom")
    radius = menu.get("radius")
    if not (_is_number(radius) and 0 <= float(radius) <= 0.5):
        err("menu.radius", "圆角需为 0–50% 的数值（占窗口短边比例）")
    simple = menu.get("simple")
    simple_ok = isinstance(simple, dict)
    if not simple_ok:
        err("menu.simple", "缺少简易模式配置")
        simple = {}
    for key, label in (("rows", "行数"), ("cols", "列数")):
        v = simple.get(key)
        if not (_is_int_like(v) and 1 <= float(v) <= 5):
            err(f"menu.simple.{key}", f"{label}必须为 1–5 的整数")
            simple_ok = False
    for key, label in (("button_width", "标准按钮宽度"), ("button_height", "标准按钮高度")):
        v = simple.get(key)
        if not (_is_number(v) and float(v) > 0):
            err(f"menu.simple.{key}", f"{label}必须为大于 0 的比例值")
            simple_ok = False
    custom = menu.get("custom")
    custom_ok = False
    if custom is None:
        if mode == "custom":
            err("menu.custom", "完全自定义模式缺少窗口尺寸配置")
    elif not isinstance(custom, dict):
        err("menu.custom", "自定义窗口配置格式无效")
    else:
        custom_ok = True
        for key, label in (("width", "窗口宽度"), ("height", "窗口高度")):
            v = custom.get(key)
            if not (_is_number(v) and float(v) > 0):
                err(f"menu.custom.{key}", f"{label}必须为大于 0 的比例值")
                custom_ok = False

    templates = cfg.get("reveal_templates")
    if not isinstance(templates, list):
        templates = []
    template_ids = set()
    for i, tpl in enumerate(templates):
        tpl = _dict(tpl)
        p = f"reveal_templates[{i}]"
        tid = tpl.get("id")
        if not _nonempty_str(tid):
            err(f"{p}.id", "模板 id 不能为空")
        else:
            sid = tid.replace("\x00", "").strip()
            if sid in template_ids:
                err(f"{p}.id", "模板 id 重复")
            else:
                template_ids.add(sid)
        _validate_template_fields(tpl, p, errors)
    if "default" not in template_ids:
        err("reveal_templates", "必须存在 id 为 default 的默认模板")

    buttons = menu.get("buttons")
    if not isinstance(buttons, list):
        err("menu.buttons", "按钮列表格式无效")
        buttons = []
    if len(buttons) > 25:
        err("menu.buttons", "按钮数量不能超过 25 个")
    seen_button_ids = set()
    placed_rects = []
    for i, b in enumerate(buttons):
        p = f"menu.buttons[{i}]"
        b = _dict(b)
        bid = b.get("id")
        if not _nonempty_str(bid):
            err(f"{p}.id", "按钮 id 不能为空")
        else:
            sid = bid.replace("\x00", "").strip()
            if sid in seen_button_ids:
                err(f"{p}.id", "按钮 id 重复")
            else:
                seen_button_ids.add(sid)
        action = _dict(b.get("action"))
        atype = action.get("type")
        if atype not in ("none", "open_app", "shortcut", "run", "system"):
            err(f"{p}.action.type", "动作类型必须为 none、open_app、shortcut、run 或 system")
        elif atype == "open_app":
            if not _nonempty_str(action.get("app_id")):
                err(f"{p}.action.app_id", "请选择要打开的应用")
        elif atype == "shortcut":
            if not _nonempty_str(action.get("app_id")):
                err(f"{p}.action.app_id", "请选择快捷操作所属应用")
            if not _nonempty_str(action.get("shortcut_id")):
                err(f"{p}.action.shortcut_id", "请选择快捷操作")
            if not isinstance(action.get("params"), dict):
                err(f"{p}.action.params", "快捷操作参数必须为对象")
            tid = action.get("template_id")
            if not isinstance(tid, str) or not tid.replace("\x00", "").strip() or tid.replace("\x00", "").strip() not in template_ids:
                err(f"{p}.action.template_id", "展示模板不存在")
        elif atype == "run":
            _validate_run_action(action, f"{p}.action", err)
        elif atype == "system":
            _validate_system_action(action, f"{p}.action", err)
        label = b.get("label")
        if not isinstance(label, str) or not (1 <= len(label.replace("\x00", "").strip()) <= 20):
            err(f"{p}.label", "按钮文字长度需为 1–20 个字符")
        icon = _dict(b.get("icon"))
        icon_mode = icon.get("mode")
        if icon_mode not in ("auto", "custom"):
            err(f"{p}.icon.mode", "图标模式必须为 auto 或 custom")
        elif icon_mode == "custom":
            if not asset_exists(icon.get("asset")):
                err(f"{p}.icon.asset", "自定义图标文件不存在")
        rect = b.get("rect")
        if rect is not None:
            rp = f"{p}.rect"
            if not isinstance(rect, dict):
                err(rp, "触发区格式无效")
            else:
                vals = []
                rect_ok = True
                for key, label in (("x", "X"), ("y", "Y"), ("w", "宽度"), ("h", "高度")):
                    v = rect.get(key)
                    if not _is_number(v):
                        err(f"{rp}.{key}", f"触发区{label}必须为数值")
                        rect_ok = False
                    else:
                        vals.append(float(v))
                if rect_ok:
                    x, y, w, h = vals
                    if w <= 0 or h <= 0:
                        err(rp, "触发区宽高必须大于 0")
                    elif x < -1e-6 or y < -1e-6 or x + w > 1 + 1e-6 or y + h > 1 + 1e-6:
                        err(rp, "触发区必须完整位于窗口内（坐标与宽高均为相对窗口的 0–1 比例）")
                    else:
                        placed_rects.append((i, str(b.get("label") or "").strip(), (x, y, w, h)))

    for a in range(len(placed_rects)):
        ia, la, ra = placed_rects[a]
        for bidx in range(a + 1, len(placed_rects)):
            ib, lb, rb = placed_rects[bidx]
            if layout_mod.rects_overlap(ra, rb):
                name_a = la or f"第 {ia + 1} 个按钮"
                name_b = lb or f"第 {ib + 1} 个按钮"
                err(f"menu.buttons[{ib}].rect", f"触发区与按钮「{name_a}」重叠，不同按钮不可交叉")
                err(f"menu.buttons[{ia}].rect", f"触发区与按钮「{name_b}」重叠，不同按钮不可交叉")

    # 窗口 / 派生菜单不得超当前屏可用区 90%
    if screen_size is not None:
        try:
            avail_w, avail_h = float(screen_size[0]), float(screen_size[1])
        except Exception:
            avail_w = avail_h = 0.0
        if avail_w > 0 and avail_h > 0:
            s = layout_mod.screen_scale(avail_w, avail_h)
            if mode == "custom" and custom_ok:
                base = layout_mod.custom_base_size(custom)
                if base["width"] * s > layout_mod.RUNTIME_MAX_FRACTION * avail_w + 1e-6:
                    err("menu.custom.width", "按当前屏幕换算后窗口宽度超过屏幕可用区宽度的 90%")
                if base["height"] * s > layout_mod.RUNTIME_MAX_FRACTION * avail_h + 1e-6:
                    err("menu.custom.height", "按当前屏幕换算后窗口高度超过屏幕可用区高度的 90%")
            if mode == "simple" and simple_ok:
                base = layout_mod.simple_base_size(simple)
                if base["width"] * s > layout_mod.RUNTIME_MAX_FRACTION * avail_w + 1e-6:
                    err("menu.simple.button_width", "按钮宽度 × 列数 按当前屏幕换算后超过屏幕可用区宽度的 90%")
                if base["height"] * s > layout_mod.RUNTIME_MAX_FRACTION * avail_h + 1e-6:
                    err("menu.simple.button_height", "按钮高度 × 行数 按当前屏幕换算后超过屏幕可用区高度的 90%")

    # 图标 + 文字内容适配（字号可缩到基准 2/3，仍放不下即非法）
    fit_menu = {"mode": mode, "simple": simple, "custom": custom, "buttons": buttons}
    try:
        if check_fit and ((mode == "simple" and simple_ok) or (mode == "custom" and custom_ok)):
            fit_items = layout_mod.fit_for_menu(fit_menu, mode)
        else:
            fit_items = []
    except Exception:
        fit_items = []
    for item in fit_items:
        res = layout_mod.fit_button(item["w"], item["h"], item["label"], item["has_icon"])
        if res.get("fits"):
            continue
        i = item["index"]
        name = item["label"] or f"第 {i + 1} 个按钮"
        if mode == "simple":
            err(
                f"menu.buttons[{i}].label",
                f"当前标准按钮尺寸放不下按钮「{name}」的图标与文字（字号已缩到下限），请缩短标签或放大按钮",
            )
        else:
            err(
                f"menu.buttons[{i}].rect",
                f"触发区尺寸放不下按钮「{name}」的图标与文字（字号已缩到下限），请放大触发区或缩短标签",
            )

    fonts = cfg.get("fonts")
    if not isinstance(fonts, list):
        err("fonts", "字体列表格式无效")
        fonts = []
    for i, f in enumerate(fonts):
        f = _dict(f)
        p = f"fonts[{i}].asset"
        asset = f.get("asset")
        if not asset_exists(asset):
            err(p, "字体文件不存在")
        elif Path(str(asset).replace("\x00", "").strip()).suffix.lower() not in _FONT_EXTS:
            err(p, "字体文件必须为 .ttf 或 .otf")

    return errors


def validate_template_draft(draft) -> tuple:
    """校验单个模板草稿，返回 (merged_template, errors)。"""
    merged = merge_template_defaults(draft)
    errors = []
    tid = merged.get("id")
    if not _nonempty_str(tid):
        errors.append({"path": "template.id", "message": "模板 id 不能为空"})
    _validate_template_fields(merged, "template", errors)
    return merged, errors


# ---------------------------------------------------------------------------
# 规范化
# ---------------------------------------------------------------------------
def _strip_nulls(value):
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, list):
        return [_strip_nulls(v) for v in value]
    if isinstance(value, dict):
        return {k: _strip_nulls(v) for k, v in value.items()}
    return value


def _clean_str(value, default: str = "") -> str:
    if not isinstance(value, str):
        return default
    return value.replace("\x00", "")


def _clean_asset(value):
    if not isinstance(value, str):
        return None
    v = value.replace("\x00", "").strip()
    return v or None


def _num(value, default=0):
    try:
        f = float(value)
    except Exception:
        return default
    if not math.isfinite(f):
        return default
    return int(f) if f.is_integer() else f


def _as_int(value, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except Exception:
        return default


def _clean_elevate_params(params: dict) -> dict:
    mode = _clean_str(params.get("elevate_mode"), "instant").strip()
    if mode not in action_defs.ELEVATE_MODES:
        mode = "instant"
    return {"elevate": bool(params.get("elevate")), "elevate_mode": mode}


def _clean_action_params(action_type: str, system_id: str, params) -> dict:
    params = params if isinstance(params, dict) else {}
    if action_type == "run":
        out = {"path": _clean_str(params.get("path")).strip()}
        out.update(_clean_elevate_params(params))
        if winactions.is_network_url(out.get("path")):
            out["elevate"] = False
            out["elevate_mode"] = "instant"
        return out
    if action_type == "system":
        spec = action_defs.SYSTEM_ACTIONS_BY_ID.get(system_id)
        kind = spec.get("kind") if spec else ""
        if kind == "confirm":
            return {"confirm": bool(params.get("confirm", True))}
        if kind == "command":
            out = {
                "command": _clean_str(params.get("command")),
                "cwd": _clean_str(params.get("cwd")).strip(),
                "show_window": bool(params.get("show_window")),
            }
            out.update(_clean_elevate_params(params))
            return out
        return {}
    return _strip_nulls(copy.deepcopy(params))


def clean_button(b: dict) -> dict:
    b = merge_button_defaults(b)
    action = b.get("action") or {}
    params = action.get("params")
    if not isinstance(params, dict):
        params = {}
    icon = _dict(b.get("icon"))
    mode = _clean_str(icon.get("mode"), "auto").strip() or "auto"
    atype = _clean_str(action.get("type"), "none").strip() or "none"
    system_id = _clean_str(action.get("system_id")).strip()
    out = {
        "id": _clean_str(b.get("id")).strip(),
        "action": {
            "type": atype,
            "app_id": _clean_str(action.get("app_id")).strip(),
            "shortcut_id": _clean_str(action.get("shortcut_id")).strip(),
            "system_id": system_id,
            "params": _clean_action_params(atype, system_id, params),
            "template_id": _clean_str(action.get("template_id"), "default").strip() or "default",
        },
        "label": _clean_str(b.get("label")).strip(),
        "icon": {
            "mode": mode,
            "asset": _clean_asset(icon.get("asset")) if mode == "custom" else None,
        },
    }
    rect = b.get("rect")
    if isinstance(rect, dict):
        out["rect"] = {
            "x": _num(rect.get("x"), 0),
            "y": _num(rect.get("y"), 0),
            "w": _num(rect.get("w"), 0),
            "h": _num(rect.get("h"), 0),
        }
    return out


def clean_element(e: dict) -> dict:
    e = merge_element_defaults(e)
    etype = _clean_str(e.get("type"), "name").strip() or "name"
    return {
        "id": _clean_str(e.get("id")).strip(),
        "type": etype,
        "text": _clean_str(e.get("text")),
        "x": _num(e.get("x"), 0),
        "y": _num(e.get("y"), 0),
        "width": _num(e.get("width"), 240),
        "height": _num(e.get("height"), 80),
        "rotation": _num(e.get("rotation"), 0),
        "opacity": _num(e.get("opacity"), 1.0),
        "font_family": _clean_str(e.get("font_family"), "Microsoft YaHei").strip() or "Microsoft YaHei",
        "font_size": _num(e.get("font_size"), 48),
        "color": _clean_str(e.get("color"), "#FFFFFF").strip() or "#FFFFFF",
        "bold": bool(e.get("bold")),
        "italic": bool(e.get("italic")),
        "halign": _clean_str(e.get("halign"), "center").strip() or "center",
        "valign": _clean_str(e.get("valign"), "middle").strip() or "middle",
        "fit_mode": _clean_str(e.get("fit_mode"), "shrink").strip() or "shrink",
        "asset": _clean_asset(e.get("asset")) if etype in ("image", "svg") else None,
    }


def clean_template(t: dict) -> dict:
    t = merge_template_defaults(t)
    window = _dict(t.get("window"))
    bg = _dict(t.get("background"))
    grad = _dict(bg.get("gradient"))
    image = _dict(bg.get("image"))
    return {
        "id": _clean_str(t.get("id")).strip(),
        "name": _clean_str(t.get("name")).strip(),
        "window": {
            "width": _as_int(window.get("width"), 360),
            "height": _as_int(window.get("height"), 160),
            "border_radius": _num(window.get("border_radius"), 16),
            "opacity": _num(window.get("opacity"), 1.0),
        },
        "background": {
            "mode": _clean_str(bg.get("mode"), "solid").strip() or "solid",
            "color": _clean_str(bg.get("color"), "#161D24").strip() or "#161D24",
            "gradient": {
                "start_color": _clean_str(grad.get("start_color"), "#161D24").strip() or "#161D24",
                "end_color": _clean_str(grad.get("end_color"), "#0F1419").strip() or "#0F1419",
                "angle": _num(grad.get("angle"), 0),
                "center_x": _num(grad.get("center_x"), 50),
                "center_y": _num(grad.get("center_y"), 50),
            },
            "image": {
                "asset": _clean_asset(image.get("asset")),
                "opacity": _num(image.get("opacity"), 1.0),
            },
        },
        "elements": [clean_element(e) for e in (t.get("elements") or []) if isinstance(e, dict)],
    }


def clean_config(cfg: dict) -> dict:
    cfg = _dict(cfg)
    ball = _dict(cfg.get("ball"))
    bg = _dict(cfg.get("background"))
    image = _dict(bg.get("image"))
    states = _dict(image.get("states"))
    menu = _dict(cfg.get("menu"))
    snap_side = ball.get("snap_side")
    mode = _clean_str(menu.get("mode"), "simple").strip() or "simple"
    if mode not in ("simple", "custom"):
        mode = "simple"
    simple_raw = _dict(menu.get("simple"))
    custom_raw = menu.get("custom")
    cleaned_menu = {
        "mode": mode,
        "radius": _num(menu.get("radius"), DEFAULT_MENU_RADIUS),
        "simple": {
            "rows": _as_int(simple_raw.get("rows"), 2),
            "cols": _as_int(simple_raw.get("cols"), 1),
            "button_width": _num(simple_raw.get("button_width"), DEFAULT_BUTTON_W),
            "button_height": _num(simple_raw.get("button_height"), DEFAULT_BUTTON_H),
        },
        "buttons": [clean_button(b) for b in (menu.get("buttons") or [])],
    }
    if isinstance(custom_raw, dict):
        cleaned_menu["custom"] = {
            "width": _num(custom_raw.get("width"), DEFAULT_CUSTOM_W),
            "height": _num(custom_raw.get("height"), DEFAULT_CUSTOM_H),
        }
    return {
        "schema": SCHEMA,
        "enabled": bool(cfg.get("enabled", True)),
        "ball": {
            "diameter": _as_int(ball.get("diameter"), 80),
            "x": _as_int(ball.get("x"), 0),
            "y": _as_int(ball.get("y"), 0),
            "snapped": bool(ball.get("snapped", True)),
            "snap_side": snap_side if snap_side in ("left", "right") else None,
            "content_color": _clean_str(ball.get("content_color"), "#FFFFFF").strip() or "#FFFFFF",
        },
        "background": {
            "color": _clean_str(bg.get("color"), "#1E90FF").strip() or "#1E90FF",
            "opacity": _num(bg.get("opacity"), 0.85),
            "image": {
                "asset": _clean_asset(image.get("asset")),
                "states": {
                    key: {
                        "offset_x": _num(_dict(states.get(key)).get("offset_x"), 0),
                        "offset_y": _num(_dict(states.get(key)).get("offset_y"), 0),
                        "scale": _num(_dict(states.get(key)).get("scale"), 1.0),
                    }
                    for key in ("normal", "expanded", "snap_left", "snap_right")
                },
            },
        },
        "menu": cleaned_menu,
        "fonts": [
            {"asset": _clean_asset(_dict(f).get("asset")), "name": _clean_str(_dict(f).get("name"))}
            for f in (cfg.get("fonts") or [])
        ],
        "reveal_templates": [clean_template(t) for t in (cfg.get("reveal_templates") or []) if isinstance(t, dict)],
    }


# ---------------------------------------------------------------------------
# 读取与保存
# ---------------------------------------------------------------------------
def _backup_corrupt(path: Path) -> None:
    try:
        backup = path.with_name(path.name + ".corrupt")
        shutil.copyfile(path, backup)
        log.warning("FloDot 配置文件损坏，已备份到 %s", backup)
    except Exception as exc:
        log.warning("备份损坏的 FloDot 配置失败: %s", exc)


def _is_legacy_menu(data: dict) -> bool:
    """是否为 schema 1 的等分网格菜单（menu 里是像素宽高 + rows/cols，无 mode/simple）。"""
    menu = data.get("menu")
    if not isinstance(menu, dict):
        return False
    if "mode" in menu or "simple" in menu or "custom" in menu:
        return False
    return any(k in menu for k in ("width", "height", "rows", "cols"))


def migrate_legacy_menu(data: dict, avail_w: float, avail_h: float) -> dict:
    """把旧版像素菜单折算为基准画布比例（按迁移时球所在屏的统一缩放系数）。

    返回迁移后的新配置副本：转换后在当前屏上的像素尺寸与原配置一致；
    圆角按旧版固定 15px / 旧菜单短边换算为窗口短边比例。
    """
    data = copy.deepcopy(_dict(data))
    menu = _dict(data.get("menu"))
    s = layout_mod.screen_scale(avail_w, avail_h)
    if s <= 0:
        s = 1.0
    mw_px = max(1.0, _num(menu.get("width"), 180.0))
    mh_px = max(1.0, _num(menu.get("height"), 80.0))
    rows = _as_int(menu.get("rows"), 2)
    cols = _as_int(menu.get("cols"), 1)
    rows = rows if rows >= 1 else 1
    cols = cols if cols >= 1 else 1
    w_frac = (mw_px / s) / layout_mod.BASE_W
    h_frac = (mh_px / s) / layout_mod.BASE_H
    radius = min(0.5, max(0.0, 15.0 / max(1.0, min(mw_px, mh_px))))
    buttons = menu.get("buttons")
    if not isinstance(buttons, list):
        buttons = []
    data["menu"] = {
        "mode": "simple",
        "radius": radius,
        "simple": {
            "rows": rows,
            "cols": cols,
            "button_width": w_frac / cols,
            "button_height": h_frac / rows,
        },
        "buttons": copy.deepcopy(buttons),
    }
    data["schema"] = SCHEMA
    return data


def load_config(screen_provider=None) -> tuple:
    """读取配置，返回 (config, needs_init, migrated)。

    needs_init 为 True 表示配置文件不存在或损坏回退为默认配置，
    控制器应计算首启默认位置并立即持久化。
    migrated 为 True 表示旧版像素菜单已折算为比例配置，控制器应立即回写。
    screen_provider(ball) -> (可用宽, 可用高) 用于旧配置迁移时分母（球所在屏）。
    """
    path = config_path()
    if not path.exists():
        return default_config(), True, False
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        log.warning("读取 FloDot 配置失败: %s", exc)
        _backup_corrupt(path)
        return default_config(), True, False
    if not isinstance(data, dict):
        log.warning("FloDot 配置格式无效（非 JSON 对象）")
        _backup_corrupt(path)
        return default_config(), True, False
    migrated = False
    if _is_legacy_menu(data):
        avail = None
        if screen_provider is not None:
            try:
                avail = screen_provider(_dict(data.get("ball")))
            except Exception as exc:  # noqa: BLE001
                log.warning("迁移 FloDot 配置时获取屏幕信息失败: %s", exc)
        try:
            aw, ah = (float(avail[0]), float(avail[1])) if avail else (layout_mod.BASE_W, layout_mod.BASE_H)
        except Exception:
            aw, ah = layout_mod.BASE_W, layout_mod.BASE_H
        if aw <= 0 or ah <= 0:
            aw, ah = layout_mod.BASE_W, layout_mod.BASE_H
        data = migrate_legacy_menu(data, aw, ah)
        migrated = True
        log.info(
            "已将旧版 FloDot 像素菜单配置迁移为比例配置（参考屏 %sx%s，缩放 %.4f）",
            aw, ah, layout_mod.screen_scale(aw, ah),
        )
    merged = merge_config_defaults(data)
    # 加载时不因内容适配下限拒绝旧配置/手改配置（运行时按最小字号裁剪兜底），保存时强制校验
    errors = validate_config(merged, check_fit=False)
    if errors:
        log.warning("FloDot 配置校验未通过，回退默认配置: %s", errors[:3])
        _backup_corrupt(path)
        return default_config(), True, False
    if migrated:
        try:
            backup = path.with_name(path.name + ".v1.bak")
            if not backup.exists():
                shutil.copyfile(path, backup)
                log.info("已将旧版 FloDot 配置备份到 %s", backup)
        except Exception as exc:
            log.warning("备份旧版 FloDot 配置失败: %s", exc)
    return clean_config(merged), False, migrated


def save_config(cfg: dict) -> None:
    paths.write_json_atomic(config_path(), cfg)


# ---------------------------------------------------------------------------
# 资产引用与孤儿清理
# ---------------------------------------------------------------------------
def referenced_assets(cfg: dict) -> set:
    refs = set()

    def add(value):
        if isinstance(value, str):
            v = value.replace("\x00", "").strip()
            if v:
                refs.add(v)

    cfg = _dict(cfg)
    add(_dict(_dict(cfg.get("background")).get("image")).get("asset"))
    for b in (_dict(cfg.get("menu")).get("buttons") or []):
        b = _dict(b)
        icon = _dict(b.get("icon"))
        if icon.get("mode") == "custom":
            add(icon.get("asset"))
    for f in (cfg.get("fonts") or []):
        add(_dict(f).get("asset"))
    for t in (cfg.get("reveal_templates") or []):
        t = _dict(t)
        add(_dict(_dict(t.get("background")).get("image")).get("asset"))
        for e in (t.get("elements") or []):
            e = _dict(e)
            if e.get("type") in ("image", "svg"):
                add(e.get("asset"))
    return refs


def cleanup_orphan_assets(cfg: dict) -> list:
    refs = referenced_assets(cfg)
    removed = []
    folder = assets_dir()
    try:
        entries = list(folder.iterdir())
    except Exception:
        return removed
    for p in entries:
        try:
            if not p.is_file() or p.name in refs:
                continue
            p.unlink()
            removed.append(p.name)
        except Exception as exc:
            log.warning("清理孤儿资产失败 %s: %s", p, exc)
    if removed:
        log.info("已清理 FloDot 孤儿资产: %s", removed)
    return removed


# ---------------------------------------------------------------------------
# 字体管理
# ---------------------------------------------------------------------------
def validate_fonts_qt(fonts) -> list:
    """逐个经 QFontDatabase.addApplicationFont 加载校验字体，失败返回错误列表。"""
    try:
        from PySide6.QtGui import QFontDatabase
    except Exception as exc:
        log.warning("无法加载 QFontDatabase: %s", exc)
        return []
    errors = []
    for i, f in enumerate(fonts or []):
        f = _dict(f)
        asset = f.get("asset")
        if not asset_exists(asset):
            continue  # 基础校验已报错
        path = str(assets_dir() / str(asset).replace("\x00", "").strip())
        try:
            font_id = QFontDatabase.addApplicationFont(path)
        except Exception as exc:
            log.warning("加载字体异常 %s: %s", asset, exc)
            font_id = -1
        if font_id is None or font_id < 0:
            errors.append({"path": f"fonts[{i}].asset", "message": "字体无效，无法加载"})
    return errors


def ensure_fonts_loaded(fonts) -> None:
    """渲染前确保配置引用的字体已注册到 Qt。"""
    try:
        from PySide6.QtGui import QFontDatabase
    except Exception:
        return
    for f in fonts or []:
        f = _dict(f)
        asset = f.get("asset")
        if not asset_exists(asset):
            continue
        try:
            QFontDatabase.addApplicationFont(str(assets_dir() / str(asset).replace("\x00", "").strip()))
        except Exception as exc:
            log.warning("加载字体失败 %s: %s", asset, exc)


def register_fonts(fonts) -> list:
    """加载配置字体，返回 [{asset, name, family}]。"""
    try:
        from PySide6.QtGui import QFontDatabase
    except Exception:
        QFontDatabase = None
    out = []
    for f in fonts or []:
        if not isinstance(f, dict):
            continue
        asset = f.get("asset")
        name = str(f.get("name") or asset or "")
        family = None
        if QFontDatabase is not None and asset_exists(asset):
            try:
                path = str(assets_dir() / str(asset).replace("\x00", "").strip())
                font_id = QFontDatabase.addApplicationFont(path)
                if font_id is not None and font_id >= 0:
                    families = QFontDatabase.applicationFontFamilies(font_id)
                    if families:
                        family = str(families[0])
            except Exception as exc:
                log.warning("字体加载失败 %s: %s", asset, exc)
        out.append({"asset": asset, "name": name, "family": family if family else name})
    return out


# ---------------------------------------------------------------------------
# 位置可见性
# ---------------------------------------------------------------------------
def ball_visible_on_any_screen(ball: dict, screen_geos) -> bool:
    """判断保存的悬浮球位置是否与任意屏幕 availableGeometry 有可见交集。"""
    ball = _dict(ball)
    d = _as_int(ball.get("diameter"), 80)
    x = _as_int(ball.get("x"), 0)
    y = _as_int(ball.get("y"), 0)
    left, top, right, bottom = x, y, x + d - 1, y + d - 1
    for geo in screen_geos or []:
        try:
            ix1 = max(left, geo.left())
            iy1 = max(top, geo.top())
            ix2 = min(right, geo.right())
            iy2 = min(bottom, geo.bottom())
            if ix2 >= ix1 and iy2 >= iy1:
                return True
        except Exception:
            continue
    return False
