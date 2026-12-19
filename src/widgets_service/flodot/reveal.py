"""FloDot 展示窗：模板渲染与展示行为。"""
import copy
import logging
import math

from PySide6.QtCore import (
    QEasingCurve,
    QPointF,
    QRectF,
    Qt,
    QTimer,
    QVariantAnimation,
)
from PySide6.QtGui import (
    QFont,
    QFontMetricsF,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import QApplication, QWidget

from . import config as config_mod
from .render_util import asset_path, load_pixmap, parse_color

log = logging.getLogger("widgets_service.flodot.reveal")

REVEAL_AUTO_CLOSE_MS = 3000
FADE_IN_DURATION = 160
SCALE_IN_DURATION = 180
FADE_OUT_DURATION = 200
ENTER_SCALE_FROM = 0.92


class RevealWindow(QWidget):
    def __init__(self):
        super().__init__(None)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._template = None
        self._data = {"name": "", "prefix": ""}
        self._fonts = []
        self._pixmap_cache = {}
        self._svg_cache = {}
        self._opacity_factor = 0.0
        self._scale_factor = ENTER_SCALE_FROM
        self._base_opacity = 1.0
        self._closing = False
        self._fade_mode = "in"

        self._auto_close_timer = QTimer(self)
        self._auto_close_timer.setSingleShot(True)
        self._auto_close_timer.timeout.connect(self._start_close)

        self._opacity_anim = QVariantAnimation(self)
        self._opacity_anim.valueChanged.connect(self._on_opacity_anim_changed)
        self._opacity_anim.finished.connect(self._on_opacity_anim_finished)

        self._scale_anim = QVariantAnimation(self)
        self._scale_anim.setDuration(SCALE_IN_DURATION)
        self._scale_anim.setEasingCurve(QEasingCurve(QEasingCurve.Type.OutCubic))
        self._scale_anim.valueChanged.connect(self._on_scale_anim_changed)

    # ------------------------------------------------------------------
    # 展示生命周期
    # ------------------------------------------------------------------
    def show_reveal(self, template: dict, data: dict, screen=None, fonts=None) -> None:
        """展示抽中结果（或预览）；连续触发时复用单窗并重置计时与入场表现。"""
        try:
            self._opacity_anim.stop()
            self._scale_anim.stop()
        except Exception:
            pass
        self._auto_close_timer.stop()
        self._closing = False
        self._template = copy.deepcopy(template)
        data = data or {}
        self._data = {"name": str(data.get("name") or ""), "prefix": str(data.get("prefix") or "")}
        self._fonts = list(fonts or [])
        self._pixmap_cache = {}
        self._svg_cache = {}
        try:
            config_mod.ensure_fonts_loaded(self._fonts)
        except Exception:
            log.exception("加载展示窗字体失败")

        window = self._template.get("window") or {}
        try:
            width = max(1, int(window.get("width", 360)))
            height = max(1, int(window.get("height", 160)))
        except Exception:
            width, height = 360, 160
        self.setFixedSize(width, height)

        if screen is None:
            screen = QApplication.primaryScreen()
        if screen is None:
            screens = QApplication.screens()
            screen = screens[0] if screens else None
        if screen is not None:
            try:
                geo = screen.availableGeometry()
                x = geo.center().x() - width // 2
                y = geo.center().y() - height // 2
                x = max(geo.left(), min(x, geo.right() - width + 1))
                y = max(geo.top(), min(y, geo.bottom() - height + 1))
                self.move(int(x), int(y))
            except Exception:
                log.exception("定位展示窗失败")

        # 入场：淡入 + 轻微放大
        self._opacity_factor = 0.0
        self._scale_factor = ENTER_SCALE_FROM
        self._fade_mode = "in"
        self._scale_anim.stop()
        self._scale_anim.setStartValue(ENTER_SCALE_FROM)
        self._scale_anim.setEndValue(1.0)
        self._scale_anim.start()
        self._opacity_anim.stop()
        self._opacity_anim.setDuration(FADE_IN_DURATION)
        self._opacity_anim.setEasingCurve(QEasingCurve(QEasingCurve.Type.OutCubic))
        self._opacity_anim.setStartValue(0.0)
        self._opacity_anim.setEndValue(1.0)
        self._opacity_anim.start()

        if not self.isVisible():
            self.show()
        self.raise_()
        self.update()
        self._auto_close_timer.start(REVEAL_AUTO_CLOSE_MS)

    def _start_close(self) -> None:
        if self._template is None or self._closing or not self.isVisible():
            return
        self._closing = True
        self._auto_close_timer.stop()
        try:
            self._scale_anim.stop()
            self._opacity_anim.stop()
        except Exception:
            pass
        if self._opacity_factor <= 0.001:
            self._finish_close()
            return
        self._fade_mode = "out"
        self._opacity_anim.setDuration(FADE_OUT_DURATION)
        self._opacity_anim.setEasingCurve(QEasingCurve(QEasingCurve.Type.InCubic))
        self._opacity_anim.setStartValue(self._opacity_factor)
        self._opacity_anim.setEndValue(0.0)
        self._opacity_anim.start()

    def _finish_close(self) -> None:
        self._closing = False
        self.hide()

    def _on_opacity_anim_changed(self, value) -> None:
        try:
            self._opacity_factor = float(value)
        except Exception:
            self._opacity_factor = 0.0
        self.update()

    def _on_scale_anim_changed(self, value) -> None:
        try:
            self._scale_factor = float(value)
        except Exception:
            self._scale_factor = 1.0
        self.update()

    def _on_opacity_anim_finished(self) -> None:
        if self._fade_mode == "out" and self._closing:
            self._finish_close()

    def shutdown(self) -> None:
        try:
            self._auto_close_timer.stop()
            self._opacity_anim.stop()
            self._scale_anim.stop()
        except Exception:
            pass
        self._closing = False
        self.hide()
        self._template = None

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._start_close()
            event.accept()
            return
        # 右键不做处理
        event.ignore()

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        template = self._template
        if template is None:
            painter.end()
            return
        rect = QRectF(self.rect())
        window_cfg = template.get("window") or {}
        try:
            radius = float(window_cfg.get("border_radius", 16) or 0)
        except Exception:
            radius = 16.0
        radius = max(0.0, min(radius, min(rect.width(), rect.height()) / 2.0))
        try:
            window_opacity = float(window_cfg.get("opacity", 1.0))
        except Exception:
            window_opacity = 1.0
        base_opacity = max(0.0, min(1.0, window_opacity)) * max(0.0, min(1.0, self._opacity_factor))
        if base_opacity <= 0.0:
            painter.end()
            return
        self._base_opacity = base_opacity

        if abs(self._scale_factor - 1.0) > 1e-6:
            center = rect.center()
            painter.translate(center)
            painter.scale(self._scale_factor, self._scale_factor)
            painter.translate(-center)

        painter.setOpacity(base_opacity)
        clip_path = QPainterPath()
        clip_path.addRoundedRect(rect, radius, radius)
        painter.setClipPath(clip_path)
        self._paint_background(painter, rect, radius)

        for element in template.get("elements") or []:
            if isinstance(element, dict):
                try:
                    self._paint_element(painter, element)
                except Exception:
                    log.exception("绘制展示窗元素失败: %s", element.get("id"))
        painter.end()

    def _paint_background(self, painter: QPainter, rect: QRectF, radius: float) -> None:
        bg = self._template.get("background") or {}
        mode = bg.get("mode", "solid")
        grad = bg.get("gradient") or {}
        if mode == "linear":
            try:
                angle = math.radians(float(grad.get("angle", 0)))
            except Exception:
                angle = 0.0
            dx, dy = math.cos(angle), math.sin(angle)
            center = rect.center()
            half = (abs(rect.width() * dx) + abs(rect.height() * dy)) / 2.0
            start = QPointF(center.x() - dx * half, center.y() - dy * half)
            end = QPointF(center.x() + dx * half, center.y() + dy * half)
            gradient = QLinearGradient(start, end)
            gradient.setColorAt(0.0, parse_color(grad.get("start_color"), 1.0))
            gradient.setColorAt(1.0, parse_color(grad.get("end_color"), 1.0))
            painter.fillRect(rect, gradient)
        elif mode == "radial":
            try:
                cx_pct = float(grad.get("center_x", 50))
                cy_pct = float(grad.get("center_y", 50))
            except Exception:
                cx_pct, cy_pct = 50.0, 50.0
            cx = rect.x() + rect.width() * cx_pct / 100.0
            cy = rect.y() + rect.height() * cy_pct / 100.0
            c = QPointF(cx, cy)
            radius = max(
                math.hypot(cx - rect.left(), cy - rect.top()),
                math.hypot(cx - rect.right(), cy - rect.top()),
                math.hypot(cx - rect.left(), cy - rect.bottom()),
                math.hypot(cx - rect.right(), cy - rect.bottom()),
            )
            gradient = QRadialGradient(c, max(1.0, radius))
            gradient.setColorAt(0.0, parse_color(grad.get("start_color"), 1.0))
            gradient.setColorAt(1.0, parse_color(grad.get("end_color"), 1.0))
            painter.fillRect(rect, gradient)
        else:
            painter.fillRect(rect, parse_color(bg.get("color"), 1.0))

        image_cfg = bg.get("image") or {}
        asset = image_cfg.get("asset")
        if asset:
            pm = self._get_pixmap(asset)
            if pm is not None:
                try:
                    img_opacity = max(0.0, min(1.0, float(image_cfg.get("opacity", 1.0))))
                except Exception:
                    img_opacity = 1.0
                if img_opacity > 0.0:
                    iw = float(pm.width())
                    ih = float(pm.height())
                    if iw > 0 and ih > 0:
                        painter.save()
                        painter.setOpacity(painter.opacity() * img_opacity)
                        scale = max(rect.width() / iw, rect.height() / ih)
                        dw = iw * scale
                        dh = ih * scale
                        target = QRectF(
                            rect.center().x() - dw / 2.0,
                            rect.center().y() - dh / 2.0,
                            dw,
                            dh,
                        )
                        painter.drawPixmap(target, pm, QRectF(pm.rect()))
                        painter.restore()

    # ------------------------------------------------------------------
    # 元素渲染
    # ------------------------------------------------------------------
    def _element_text(self, e: dict) -> str:
        etype = e.get("type")
        if etype == "name":
            return str(self._data.get("name") or "")
        if etype == "text":
            return str(e.get("text") or "")
        if etype == "random_prefix":
            prefix = str(self._data.get("prefix") or "")
            name = str(self._data.get("name") or "")
            return prefix.replace("{name}", name)
        return ""

    @staticmethod
    def _element_font(e: dict) -> QFont:
        family = str(e.get("font_family") or "").strip() or "Microsoft YaHei"
        try:
            size = float(e.get("font_size", 48))
        except Exception:
            size = 48.0
        font = QFont(family)
        font.setPixelSize(max(1, int(round(size))))
        font.setBold(bool(e.get("bold")))
        font.setItalic(bool(e.get("italic")))
        return font

    def _paint_element(self, painter: QPainter, e: dict) -> None:
        etype = e.get("type")
        try:
            x = float(e.get("x", 0))
            y = float(e.get("y", 0))
            w = float(e.get("width", 1))
            h = float(e.get("height", 1))
            opacity = max(0.0, min(1.0, float(e.get("opacity", 1.0))))
            rotation = float(e.get("rotation", 0) or 0)
        except Exception:
            log.warning("展示窗元素参数无效，跳过: %s", e.get("id"))
            return
        if w <= 0 or h <= 0:
            return
        painter.save()
        painter.setOpacity(self._base_opacity * opacity)
        if rotation:
            cx = x + w / 2.0
            cy = y + h / 2.0
            painter.translate(cx, cy)
            painter.rotate(rotation)
            painter.translate(-cx, -cy)
        elem_rect = QRectF(x, y, w, h)
        if etype in ("name", "text", "random_prefix"):
            self._paint_text(painter, e, elem_rect)
        elif etype == "image":
            self._paint_image(painter, e, elem_rect)
        elif etype == "svg":
            self._paint_svg(painter, e, elem_rect)
        painter.restore()

    @staticmethod
    def _halign_flag(e: dict) -> int:
        halign = e.get("halign", "center")
        if halign == "left":
            return int(Qt.AlignmentFlag.AlignLeft)
        if halign == "right":
            return int(Qt.AlignmentFlag.AlignRight)
        return int(Qt.AlignmentFlag.AlignHCenter)

    @staticmethod
    def _valign_flag(e: dict) -> int:
        valign = e.get("valign", "middle")
        if valign == "top":
            return int(Qt.AlignmentFlag.AlignTop)
        if valign == "bottom":
            return int(Qt.AlignmentFlag.AlignBottom)
        return int(Qt.AlignmentFlag.AlignVCenter)

    def _paint_text(self, painter: QPainter, e: dict, rect: QRectF) -> None:
        text = self._element_text(e)
        if text == "":
            return
        color = parse_color(e.get("color"), 1.0)
        fit_mode = e.get("fit_mode", "shrink")
        font = self._element_font(e)
        flags_h = self._halign_flag(e)
        flags_v = self._valign_flag(e)
        single_line = int(Qt.TextFlag.TextSingleLine)
        word_wrap = int(Qt.TextFlag.TextWordWrap)

        painter.save()
        painter.setPen(QPen(color))
        painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)

        if fit_mode == "wrap":
            painter.setFont(font)
            metrics = QFontMetricsF(font)
            bound = metrics.boundingRect(
                QRectF(0.0, 0.0, rect.width(), max(rect.height(), 100000.0)),
                flags_h | word_wrap,
                text,
            )
            block_h = max(bound.height(), 1.0)
            valign = e.get("valign", "middle")
            if valign == "top":
                draw_rect = QRectF(rect.x(), rect.y(), rect.width(), max(block_h, rect.height()))
            elif valign == "bottom":
                draw_rect = QRectF(rect.x(), rect.y() + rect.height() - block_h, rect.width(), block_h + 2.0)
            else:
                draw_rect = QRectF(
                    rect.x(), rect.y() + (rect.height() - block_h) / 2.0, rect.width(), block_h + 2.0
                )
            painter.drawText(draw_rect, flags_h | word_wrap, text)
        elif fit_mode == "clip":
            painter.setFont(font)
            painter.drawText(rect, flags_h | flags_v | single_line, text)
        else:  # shrink
            try:
                size = float(e.get("font_size", 48))
            except Exception:
                size = 48.0
            min_size = max(1.0, size * 0.4)
            metrics = QFontMetricsF(font)
            avail = rect.width()
            text_w = metrics.horizontalAdvance(text)
            if avail > 0 and text_w > avail:
                scaled = size * (avail / text_w)
                new_size = max(min_size, scaled)
                font.setPixelSize(max(1, int(math.floor(new_size))))
            painter.setFont(font)
            painter.drawText(rect, flags_h | flags_v | single_line, text)
        painter.restore()

    def _paint_image(self, painter: QPainter, e: dict, rect: QRectF) -> None:
        asset = e.get("asset")
        if not asset:
            log.debug("展示窗图片元素缺少资源，跳过: %s", e.get("id"))
            return
        pm = self._get_pixmap(asset)
        if pm is None:
            log.debug("展示窗跳过缺失图片: %s", asset)
            return
        painter.drawPixmap(rect, pm, QRectF(pm.rect()))

    def _paint_svg(self, painter: QPainter, e: dict, rect: QRectF) -> None:
        asset = e.get("asset")
        if not asset:
            log.debug("展示窗 SVG 元素缺少资源，跳过: %s", e.get("id"))
            return
        renderer = self._get_svg(asset)
        if renderer is None:
            log.debug("展示窗跳过缺失 SVG: %s", asset)
            return
        try:
            renderer.render(painter, rect)
        except Exception as exc:
            log.warning("SVG 渲染失败 %s: %s", asset, exc)

    def _get_pixmap(self, asset):
        if asset in self._pixmap_cache:
            return self._pixmap_cache[asset]
        pm = load_pixmap(asset)
        self._pixmap_cache[asset] = pm
        return pm

    def _get_svg(self, asset):
        if asset in self._svg_cache:
            return self._svg_cache[asset]
        renderer = None
        path = asset_path(asset)
        if path is not None:
            try:
                from PySide6.QtSvg import QSvgRenderer

                r = QSvgRenderer(str(path))
                if r.isValid():
                    renderer = r
                else:
                    log.warning("SVG 资源无效: %s", asset)
            except Exception as exc:
                log.warning("SVG 加载失败 %s: %s", asset, exc)
        self._svg_cache[asset] = renderer
        return renderer
