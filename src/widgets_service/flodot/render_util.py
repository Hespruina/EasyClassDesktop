"""FloDot 绘制辅助：颜色解析与资产加载。"""
import logging

from PySide6.QtGui import QColor, QPixmap

from . import config as config_mod

log = logging.getLogger("widgets_service.flodot.render")


def parse_color(value, opacity: float = 1.0) -> QColor:
    """解析 #RRGGBB 或 #RRGGBBAA（CSS 顺序）为 QColor，并乘以额外不透明度。"""
    s = str(value or "").strip()
    r = g = b = 0
    a = 255
    if s.startswith("#") and len(s) in (7, 9):
        h = s[1:]
        try:
            r = int(h[0:2], 16)
            g = int(h[2:4], 16)
            b = int(h[4:6], 16)
            if len(h) == 8:
                a = int(h[6:8], 16)
        except ValueError:
            r = g = b = 0
            a = 255
    else:
        color = QColor(s)
        if color.isValid():
            r, g, b, a = color.red(), color.green(), color.blue(), color.alpha()
    try:
        op = max(0.0, min(1.0, float(opacity)))
    except Exception:
        op = 1.0
    alpha = max(0, min(255, int(round(a * op))))
    return QColor(r, g, b, alpha)


def asset_path(asset):
    if not isinstance(asset, str):
        return None
    name = asset.replace("\x00", "").strip()
    if not name or "/" in name or "\\" in name or ":" in name:
        return None
    p = config_mod.assets_dir() / name
    try:
        return p if p.is_file() else None
    except Exception:
        return None


def load_pixmap_from_path(path) -> object:
    try:
        if str(path).lower().endswith(".svg"):
            svg_pm = load_svg_pixmap(path)
            if svg_pm is not None:
                return svg_pm
        pm = QPixmap(str(path))
        if pm.isNull():
            log.warning("FloDot 图片加载失败: %s", path)
            return None
        return pm
    except Exception as exc:
        log.warning("FloDot 图片加载异常 %s: %s", path, exc)
        return None


def load_svg_pixmap(path, size: int = 64):
    """用 QSvgRenderer 将 SVG 渲染为指定尺寸的透明底 QPixmap。"""
    try:
        from PySide6.QtCore import Qt
        from PySide6.QtGui import QImage, QPainter
        from PySide6.QtSvg import QSvgRenderer
    except Exception as exc:  # noqa: BLE001
        log.warning("无法加载 SVG 渲染器: %s", exc)
        return None
    try:
        renderer = QSvgRenderer(str(path))
        if not renderer.isValid():
            return None
        image = QImage(int(size), int(size), QImage.Format.Format_ARGB32)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        renderer.render(painter)
        painter.end()
        return QPixmap.fromImage(image)
    except Exception as exc:  # noqa: BLE001
        log.warning("SVG 渲染失败 %s: %s", path, exc)
        return None


def load_pixmap(asset):
    path = asset_path(asset)
    if path is None:
        if asset:
            log.warning("FloDot 资源文件不存在: %s", asset)
        return None
    return load_pixmap_from_path(path)
