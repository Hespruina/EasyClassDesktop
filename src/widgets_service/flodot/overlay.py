"""FloDot 悬浮球与展开菜单窗口。

移植自 demo 的 FloatingWidget，保留拖拽、贴边半隐藏、菜单展开/收起、
菜单拖回球、多屏跟随等交互，并将尺寸/颜色/透明度/背景图变换/菜单网格配置化。
"""
import copy
import json
import logging
import os

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QFileInfo,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QCursor,
    QFont,
    QPainter,
    QPainterPath,
    QPen,
    QRegion,
)
from PySide6.QtWidgets import QApplication, QMenu, QWidget
from PySide6.QtWidgets import QFileIconProvider

from easyclass_sdk import paths, winactions

from . import action_defs
from . import config as config_mod
from . import layout as layout_mod
from .render_util import load_pixmap, load_pixmap_from_path, load_svg_pixmap, parse_color

log = logging.getLogger("widgets_service.flodot.overlay")

MIN_RADIUS = 18
SNAP_DISTANCE = 25
MENU_LEAVE_TIMEOUT = 1500
MENU_ANIM_DURATION = 300
MENU_DRAG_THRESHOLD = 15
MENU_TO_BALL_ANIM_DURATION = 200
ELEMENT_FADE_DURATION = 100
MORPH_ANIM_DURATION = 500
SNAP_DRAG_PROGRESS_DISTANCE = 40


class FloDotOverlay(QWidget):
    actionTriggered = Signal(dict, int)
    positionChanged = Signal(int, int, bool, str)
    hideRequested = Signal()
    settingsRequested = Signal()

    def __init__(self, config: dict):
        super().__init__()
        self._config = copy.deepcopy(config)

        # 配置派生参数（由 _load_visual_config 填充）
        self._diameter = 80
        self._max_radius = 40.0
        self._bg_color = "#1E90FF"
        self._bg_opacity = 0.85
        self._content_color = "#FFFFFF"
        self._bg_image = None
        self._states = {}
        self._menu_w = 180
        self._menu_h = 80
        self._menu_base_w = 180.0
        self._menu_base_h = 80.0
        self._menu_scale = 1.0
        self._menu_radius = 15.0
        self._menu_mode = "simple"
        self._menu_cfg = None
        self._menu_hits = []
        self._buttons = []
        self._icon_cache = {}
        self._app_icon_cache = None
        self._file_icon_provider = None

        # 交互/动画状态（沿用 demo）
        self._is_dragging = False
        self._drag_start_pos = QPoint()
        self._window_start_pos = QPoint()
        self._is_snapped = False
        self._snap_side = None

        self._screens = []
        self._current_screen = None

        self._corner_radius = float(MIN_RADIUS)
        self._clip_factor = 0.0

        self._drag_from_snap = False
        self._drag_start_snap_side = None

        # 形态切换动画（贴边/取消贴边）
        self._morph_anim = QVariantAnimation(self)
        self._morph_anim.setDuration(MORPH_ANIM_DURATION)
        morph_curve = QEasingCurve(QEasingCurve.Type.OutBack)
        morph_curve.setOvershoot(0.7)
        self._morph_anim.setEasingCurve(morph_curve)
        self._morph_anim.valueChanged.connect(self._on_morph_anim_value_changed)
        self._morph_anim.finished.connect(self._on_morph_anim_finished)

        self._anim_start_pos = QPoint()
        self._anim_target_pos = QPoint()
        self._anim_is_snap = False
        self._anim_snap_side = None

        # 菜单状态
        self._menu_open = False
        self._menu_animating = False
        self._menu_anim = QVariantAnimation(self)
        self._menu_anim.setDuration(MENU_ANIM_DURATION)
        menu_curve = QEasingCurve(QEasingCurve.Type.OutBack)
        menu_curve.setOvershoot(0.7)
        self._menu_anim.setEasingCurve(menu_curve)
        self._menu_anim.valueChanged.connect(self._on_menu_anim_value_changed)
        self._menu_anim.finished.connect(self._on_menu_anim_finished)
        self._menu_start_rect = QRect()
        self._menu_target_rect = QRect()
        self._menu_start_radius = float(MIN_RADIUS)
        self._menu_target_radius = float(MIN_RADIUS)

        # 菜单拖拽转换为悬浮球的动画
        self._menu_to_ball_animating = False
        self._menu_to_ball_anim = QVariantAnimation(self)
        self._menu_to_ball_anim.setDuration(MENU_TO_BALL_ANIM_DURATION)
        ball_curve = QEasingCurve(QEasingCurve.Type.OutBack)
        ball_curve.setOvershoot(0.7)
        self._menu_to_ball_anim.setEasingCurve(ball_curve)
        self._menu_to_ball_anim.valueChanged.connect(self._on_menu_to_ball_anim_value_changed)
        self._menu_to_ball_anim.finished.connect(self._on_menu_to_ball_anim_finished)
        self._menu_to_ball_start_size = (self._diameter, self._diameter)
        self._menu_to_ball_start_radius = float(MIN_RADIUS)

        # 菜单拖拽相关
        self._menu_mouse_press = False
        self._menu_press_global = QPoint()
        self._from_menu_drag = False

        # 贴边打开菜单的可靠记录
        self._opened_from_snap_side = None
        self._menu_dragged = False
        self._snap_ball_geo_before_menu = None

        # 关闭菜单直接缩成贴边的动画标志
        self._close_to_snap = False
        self._close_to_snap_side = None
        self._close_to_snap_clip_start = 0.0
        self._close_to_snap_clip_end = 0.0
        self._menu_from_snap_side_for_anim = None

        # 贴边单击打开菜单相关（沿用 demo）
        self._menu_from_snap = False
        self._menu_from_snap_side = None

        # 鼠标离开菜单定时器
        self._menu_leave_timer = QTimer(self)
        self._menu_leave_timer.setSingleShot(True)
        self._menu_leave_timer.timeout.connect(self._close_menu_from_timer)

        # 元素透明度与动画
        self._ball_opacity = 1.0
        self._menu_opacity = 0.0
        self._ball_opacity_anim = QVariantAnimation(self)
        self._ball_opacity_anim.setDuration(ELEMENT_FADE_DURATION)
        self._ball_opacity_anim.valueChanged.connect(self._on_ball_opacity_changed)
        self._menu_opacity_anim = QVariantAnimation(self)
        self._menu_opacity_anim.setDuration(ELEMENT_FADE_DURATION)
        self._menu_opacity_anim.valueChanged.connect(self._on_menu_opacity_changed)

        # 背景图屏幕坐标放置的插值快照
        self._img_morph_from = None
        self._img_morph_to = None
        self._img_morph_progress = 0.0
        self._img_menu_from = None
        self._img_menu_to = None
        self._img_menu_progress = 0.0
        self._img_m2b_progress = 0.0

        self._context_menu = None
        self._action_foreground_hwnd = 0

        self._load_visual_config(self._config)
        self._init_ui()
        self._init_position_from_config(self._config.get("ball") or {})
        self._update_mask()

    # ------------------------------------------------------------------
    # 初始化与配置
    # ------------------------------------------------------------------
    def _load_visual_config(self, cfg: dict) -> None:
        ball = cfg.get("ball") or {}
        bg = cfg.get("background") or {}
        menu = cfg.get("menu") or {}
        self._diameter = max(1, int(ball.get("diameter", 80)))
        self._max_radius = self._diameter / 2.0
        self._bg_color = str(bg.get("color") or "#1E90FF")
        self._content_color = str(ball.get("content_color") or "#FFFFFF")
        try:
            self._bg_opacity = max(0.0, min(1.0, float(bg.get("opacity", 0.85))))
        except Exception:
            self._bg_opacity = 0.85
        image = bg.get("image") or {}
        states = image.get("states") or {}
        self._states = {}
        for key in ("normal", "expanded", "snap_left", "snap_right"):
            st = states.get(key) if isinstance(states.get(key), dict) else {}
            try:
                self._states[key] = {
                    "offset_x": float(st.get("offset_x", 0)),
                    "offset_y": float(st.get("offset_y", 0)),
                    "scale": float(st.get("scale", 1.0)),
                }
            except Exception:
                self._states[key] = {"offset_x": 0.0, "offset_y": 0.0, "scale": 1.0}
        asset = image.get("asset")
        self._bg_image = load_pixmap(asset) if asset else None
        self._menu_cfg = copy.deepcopy(menu) if isinstance(menu, dict) else {}
        self._recompute_menu_metrics()
        buttons = menu.get("buttons")
        self._buttons = copy.deepcopy(buttons) if isinstance(buttons, list) else []
        self._icon_cache = {}
        self._app_icon_cache = None

    def _init_ui(self) -> None:
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(self._diameter, self._diameter)
        self.setMouseTracking(True)
        self.setCursor(QCursor(Qt.CursorShape.OpenHandCursor))

    def _init_position_from_config(self, ball: dict) -> None:
        self._screens = QApplication.screens()
        self._current_screen = QApplication.primaryScreen()
        if not self._screens:
            return
        x = int(ball.get("x", 0))
        y = int(ball.get("y", 0))
        snapped = bool(ball.get("snapped")) and ball.get("snap_side") in ("left", "right")
        if snapped:
            self._is_snapped = True
            self._snap_side = ball.get("snap_side")
            self._clip_factor = 1.0
            self._corner_radius = self._max_radius
        else:
            self._is_snapped = False
            self._snap_side = None
            self._clip_factor = 0.0
            self._corner_radius = float(MIN_RADIUS)
        self.move(x, y)
        self._update_current_screen()
        if snapped and self._current_screen is not None:
            # 贴边位置始终按当前屏幕可用区域重新对齐，
            # 顺带修正旧版配置里带有 EDGE_OFFSET 残留空隙的贴边坐标。
            geo = self._current_screen.availableGeometry()
            y = max(geo.top(), min(y, max(geo.top(), geo.bottom() - self._diameter + 1)))
            self.move(int(self._snap_x(geo, self._snap_side)), int(y))
            self._update_current_screen()

    def apply_config(self, config: dict) -> None:
        """热更新配置：重绘/调整尺寸/颜色/透明度/背景图/菜单网格。"""
        self._config = copy.deepcopy(config)
        self._stop_animations()
        self._force_close_menu()
        self._load_visual_config(self._config)
        self._recompute_menu_metrics()
        ball = config.get("ball") or {}
        screens = QApplication.screens()
        self._screens = screens
        screen = self._current_screen or QApplication.primaryScreen()
        if screen is None and screens:
            screen = screens[0]
        self._current_screen = screen
        d = self._diameter
        snapped = bool(ball.get("snapped")) and ball.get("snap_side") in ("left", "right")
        if screen is not None:
            geo = screen.availableGeometry()
            if snapped:
                side = ball.get("snap_side")
                x = self._snap_x(geo, side)
                try:
                    y = int(ball.get("y", 0))
                except Exception:
                    y = geo.center().y() - d // 2
                y = max(geo.top(), min(y, max(geo.top(), geo.bottom() - d + 1)))
                self._is_snapped = True
                self._snap_side = side
                self._clip_factor = 1.0
                self._corner_radius = self._max_radius
            else:
                try:
                    x = int(ball.get("x", 0))
                    y = int(ball.get("y", 0))
                except Exception:
                    x = geo.center().x() - d // 2
                    y = geo.center().y() - d // 2
                x = max(geo.left(), min(x, max(geo.left(), geo.right() - d + 1)))
                y = max(geo.top(), min(y, max(geo.top(), geo.bottom() - d + 1)))
                self._is_snapped = False
                self._snap_side = None
                self._clip_factor = 0.0
                self._corner_radius = float(MIN_RADIUS)
            self.setFixedSize(d, d)
            self.move(int(x), int(y))
            self._update_current_screen()
            try:
                # 让覆盖层持有的配置副本与刚对齐后的实际位置保持一致，
                # 避免菜单收起等回退路径又用旧坐标还原出贴边空隙。
                ball_ref = self._config.setdefault("ball", {})
                ball_ref.update({
                    "x": int(x),
                    "y": int(y),
                    "snapped": bool(self._is_snapped),
                    "snap_side": self._snap_side,
                })
            except Exception:
                pass
            try:
                same_as_saved = (
                    int(ball.get("x", 0)) == int(x)
                    and int(ball.get("y", 0)) == int(y)
                    and bool(ball.get("snapped")) == bool(snapped)
                    and (not snapped or ball.get("snap_side") == self._snap_side)
                )
            except Exception:
                same_as_saved = False
            if not same_as_saved:
                self.positionChanged.emit(int(x), int(y), bool(self._is_snapped), self._snap_side or "")
        else:
            self.setFixedSize(d, d)
        self._recompute_menu_metrics()
        self._update_mask()
        self.update()

    def show_ball(self) -> None:
        self.show()
        self.raise_()

    def hide_ball(self) -> None:
        self._stop_animations()
        self._force_close_menu()
        self.setFixedSize(self._diameter, self._diameter)
        self._corner_radius = self._max_radius if self._is_snapped else float(MIN_RADIUS)
        self._clip_factor = 1.0 if self._is_snapped else 0.0
        self._ball_opacity = 1.0
        self._menu_opacity = 0.0
        self.hide()

    def reset_position(self) -> None:
        """恢复默认右侧贴边垂直居中并持久化。"""
        self._stop_animations()
        self._force_close_menu()
        self._screens = QApplication.screens()
        screen = QApplication.primaryScreen() or (self._screens[0] if self._screens else None)
        if screen is None:
            return
        self._current_screen = screen
        geo = screen.availableGeometry()
        x, y = config_mod.default_ball_position(self._diameter, geo, "right")
        self._is_snapped = True
        self._snap_side = "right"
        self._clip_factor = 1.0
        self._corner_radius = self._max_radius
        self.setFixedSize(self._diameter, self._diameter)
        self.move(int(x), int(y))
        self._update_mask()
        self.update()
        self.positionChanged.emit(int(x), int(y), True, "right")

    def current_screen(self):
        if self._current_screen is not None:
            return self._current_screen
        return QApplication.primaryScreen()

    def _snap_x(self, geo, side: str) -> int:
        """贴边时悬浮球窗口的 x 坐标：可见半圆的平直边与屏幕边缘严格重合，不留空隙。"""
        return config_mod.snap_ball_x(self._diameter, geo, side)

    def _visible_width(self) -> int:
        """贴边后可见部分的宽度（裁掉 d // 2 宽的半圆后剩余的宽度）。"""
        return self._diameter - self._diameter // 2

    def shutdown(self) -> None:
        self._stop_animations()
        self._force_close_menu()
        try:
            if self._context_menu is not None:
                self._context_menu.close()
                self._context_menu.deleteLater()
                self._context_menu = None
        except Exception:
            pass
        self.hide()
        self.close()

    def _stop_animations(self) -> None:
        for anim in (
            self._morph_anim,
            self._menu_anim,
            self._menu_to_ball_anim,
            self._ball_opacity_anim,
            self._menu_opacity_anim,
        ):
            try:
                anim.stop()
            except Exception:
                pass
        self._menu_leave_timer.stop()
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass

    def _force_close_menu(self) -> None:
        """立即结束菜单/动画状态并恢复球态几何（不写配置）。"""
        was_menu = self._menu_open or self._menu_animating or self._menu_to_ball_animating
        try:
            self._menu_anim.stop()
            self._menu_to_ball_anim.stop()
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass
        self._menu_leave_timer.stop()
        self._menu_open = False
        self._menu_animating = False
        self._menu_to_ball_animating = False
        self._menu_mouse_press = False
        self._drag_from_snap = False
        self._is_dragging = False
        self._from_menu_drag = False
        self._menu_dragged = False
        self._close_to_snap = False
        self._close_to_snap_side = None
        self._menu_from_snap = False
        self._menu_from_snap_side = None
        self._menu_from_snap_side_for_anim = None
        self._opened_from_snap_side = None
        self._snap_ball_geo_before_menu = None
        self._img_menu_from = self._img_menu_to = None
        if was_menu:
            # 恢复为配置中记录的球态位置（控制器始终与配置保持同步）
            d = self._diameter
            ball = (self._config or {}).get("ball") or {}
            saved_snapped = bool(ball.get("snapped")) and ball.get("snap_side") in ("left", "right")
            self.setFixedSize(d, d)
            try:
                bx = int(ball.get("x", self.x()))
                by = int(ball.get("y", self.y()))
            except Exception:
                bx, by = self.x(), self.y()
            if saved_snapped:
                # 贴边位置一律按屏幕几何重新求值，不依赖可能过期的持久化坐标
                geo = self._screen_geo()
                bx = self._snap_x(geo, ball.get("snap_side"))
                by = max(geo.top(), min(by, max(geo.top(), geo.bottom() - d + 1)))
            self.move(bx, by)
            if saved_snapped:
                self._is_snapped = True
                self._snap_side = ball.get("snap_side")
                self._clip_factor = 1.0
                self._corner_radius = self._max_radius
            else:
                self._is_snapped = False
                self._snap_side = None
                self._clip_factor = 0.0
                self._corner_radius = float(MIN_RADIUS)
        self._ball_opacity = 1.0
        self._menu_opacity = 0.0
        self._update_current_screen()
        self._update_mask()
        self.update()

    # ------------------------------------------------------------------
    # 遮罩与绘制
    # ------------------------------------------------------------------
    def _effective_side(self):
        if self._close_to_snap and self._close_to_snap_side:
            return self._close_to_snap_side
        if self._menu_from_snap_side_for_anim:
            return self._menu_from_snap_side_for_anim
        if self._morph_anim.state() == QVariantAnimation.State.Running and self._anim_is_snap:
            return self._anim_snap_side
        return self._snap_side

    def _update_mask(self) -> None:
        rect = QRectF(self.rect())
        need_clip = (
            self._clip_factor > 0
            and not self._menu_open
            and (not self._menu_animating or self._close_to_snap)
            and not self._menu_to_ball_animating
        )
        # 窗口蒙版是 1 位 QRegion，会把圆角/胶囊边缘裁成阶梯状锯齿（丢失抗锯齿）。
        # 只在真正的贴边裁切过程（裁切动画或拖动贴边进度中）才需要蒙版；
        # 常规球、展开菜单、淡入/缩放动画以及稳定贴边态（隐藏半边已在屏幕外）
        # 一律不用蒙版，形状由带抗锯齿的半透明绘制决定，透明像素不显示也不拦截点击。
        anim_active = (
            self._menu_animating
            or self._menu_to_ball_animating
            or self._morph_anim.state() == QVariantAnimation.State.Running
        )
        if not need_clip or not (anim_active or self._is_dragging or self._drag_from_snap):
            self.clearMask()
            return
        path = QPainterPath()
        path.addRoundedRect(rect, self._corner_radius, self._corner_radius)
        clip_width = int(rect.width() // 2 * self._clip_factor)
        side = self._effective_side()
        if side == "left":
            clip_rect = QRect(0, 0, clip_width, int(rect.height()))
        else:
            clip_rect = QRect(int(rect.width()) - clip_width, 0, clip_width, int(rect.height()))
        clip_path = QPainterPath()
        clip_path.addRect(QRectF(clip_rect))
        path = path.subtracted(clip_path)
        self.setMask(QRegion(path.toFillPolygon().toPolygon()))

    def _draw_clip_active(self) -> bool:
        if self._close_to_snap and self._menu_animating:
            return True
        if (
            self._clip_factor > 0.0
            and not self._menu_animating
            and not self._menu_open
            and not self._menu_to_ball_animating
        ):
            return True
        return False

    def _draw_shape_path(self, rect: QRect) -> QPainterPath:
        rectf = QRectF(rect)
        path = QPainterPath()
        path.addRoundedRect(rectf, self._corner_radius, self._corner_radius)
        if self._draw_clip_active() and self._clip_factor > 0.0:
            clip_width = int(rectf.width() // 2 * self._clip_factor)
            side = self._effective_side()
            if side == "left":
                clip_rect = QRectF(0, 0, clip_width, rectf.height())
            else:
                clip_rect = QRectF(rectf.width() - clip_width, 0, clip_width, rectf.height())
            clip_path = QPainterPath()
            clip_path.addRect(clip_rect)
            path = path.subtracted(clip_path)
        return path

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = self.rect()
        self._draw_background(painter, rect)
        if self._ball_opacity > 0.0:
            painter.save()
            painter.setOpacity(self._ball_opacity)
            self._draw_inner_elements(painter, rect)
            painter.restore()
        if self._menu_opacity > 0.0:
            painter.save()
            painter.setOpacity(self._menu_opacity)
            self._draw_menu_elements(painter, rect)
            painter.restore()
        painter.end()

    def _draw_background(self, painter: QPainter, rect: QRect) -> None:
        path = self._draw_shape_path(rect)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setOpacity(self._bg_opacity)
        painter.setBrush(QBrush(parse_color(self._bg_color, 1.0)))
        painter.drawPath(path)
        if self._bg_image is not None and not self._bg_image.isNull():
            placement = self._image_placement()
            if placement is not None:
                cx, cy, w, h = placement
                wx = float(self.x())
                wy = float(self.y())
                target = QRectF(cx - w / 2.0 - wx, cy - h / 2.0 - wy, w, h)
                painter.setClipPath(path, Qt.ClipOperation.IntersectClip)
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                painter.drawPixmap(target, self._bg_image, QRectF(self._bg_image.rect()))
        painter.restore()

    def _draw_inner_elements(self, painter: QPainter, rect: QRect) -> None:
        center = rect.center()
        icon_size = 24
        offset_icon = False
        if self._close_to_snap and self._menu_animating and self._clip_factor > 0:
            offset_icon = True
        elif (
            not self._menu_animating
            and not self._menu_open
            and not self._menu_to_ball_animating
            and self._clip_factor > 0
        ):
            offset_icon = True
        if offset_icon:
            side = self._effective_side()
            clip_width = int(rect.width() // 2 * self._clip_factor)
            if side == "left":
                icon_cx = (rect.width() + clip_width) / 2.0
            else:
                icon_cx = (rect.width() - clip_width) / 2.0
        else:
            icon_cx = center.x()
        icon_rect = QRect(
            int(icon_cx - icon_size // 2),
            center.y() - icon_size // 2,
            icon_size,
            icon_size,
        )
        # 悬浮球内部图案颜色可配置（默认白色）；浅色背景图下可改为深色以保证可读性
        base = parse_color(self._content_color, 1.0)
        ring_color = QColor(base)
        ring_color.setAlpha(int(round(base.alpha() * 200 / 255)))
        inner_color = QColor(base)
        inner_color.setAlpha(int(round(base.alpha() * 150 / 255)))
        dot_color = QColor(base)
        dot_color.setAlpha(int(round(base.alpha() * 200 / 255)))
        painter.setPen(QPen(ring_color, 2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(icon_rect)
        painter.setPen(QPen(inner_color, 1))
        dot_rect = QRect(int(icon_cx - 3), center.y() - 3, 6, 6)
        painter.setBrush(QBrush(dot_color))
        painter.drawEllipse(dot_rect)

    # ---------- 菜单比例布局、命中矩形与菜单绘制 ----------
    def _recompute_menu_metrics(self) -> None:
        """按当前屏与菜单配置重算菜单像素尺寸、圆角与按钮命中矩形。

        配置里存的是相对 1920×1080 基准画布的比例；运行时乘所在屏的统一缩放
        系数 s = min(可用宽/1920, 可用高/1080)，若仍超过当前屏可用区 90%
        再整体等比缩小（不改配置），保证换到更小/不同长宽比的屏也能完整显示。
        """
        menu = self._menu_cfg if isinstance(getattr(self, "_menu_cfg", None), dict) else {}
        base = layout_mod.menu_base_size(menu)
        self._menu_base_w = float(base["width"])
        self._menu_base_h = float(base["height"])
        try:
            geo = self._screen_geo()
            eff, _s, _k = layout_mod.effective_scale(menu, geo.width(), geo.height())
        except Exception:
            eff = 1.0
        self._menu_scale = float(eff) if eff > 0 else 1.0
        self._menu_w = max(1, int(round(self._menu_base_w * self._menu_scale)))
        self._menu_h = max(1, int(round(self._menu_base_h * self._menu_scale)))
        self._menu_radius = max(0.0, layout_mod.menu_radius_base(menu) * self._menu_scale)
        self._menu_mode = layout_mod.menu_mode(menu)
        self._menu_hits = self._build_menu_hits(menu)

    def _build_menu_hits(self, menu=None):
        if menu is None:
            menu = self._menu_cfg if isinstance(getattr(self, "_menu_cfg", None), dict) else {}
        eff = self._menu_scale
        hits = []
        if self._menu_mode == "custom":
            items = layout_mod.placed_buttons_base(menu)
        else:
            items = layout_mod.simple_cells_base(menu)
        for item in items:
            left = int(round(item["x"] * eff))
            top = int(round(item["y"] * eff))
            right = int(round((item["x"] + item["w"]) * eff))
            bottom = int(round((item["y"] + item["h"]) * eff))
            hits.append(
                (
                    int(item["index"]),
                    QRect(left, top, max(1, right - left), max(1, bottom - top)),
                )
            )
        return hits

    def _button_valid(self, button) -> bool:
        if not isinstance(button, dict):
            return False
        label = button.get("label")
        if not isinstance(label, str) or not label.strip():
            return False
        action = button.get("action") or {}
        return action.get("type") in ("open_app", "shortcut", "run", "system")

    def _auto_icon_path(self, button) -> str:
        action = button.get("action") or {}
        if action.get("type") != "open_app":
            return ""
        app_id = str(action.get("app_id") or "").strip().lower()
        if not app_id:
            return ""
        if self._app_icon_cache is None:
            cache = {}
            root = paths.apps_dir()
            try:
                if root.exists():
                    for d in root.iterdir():
                        if not d.is_dir():
                            continue
                        mf = d / "ec-package.json"
                        if not mf.is_file():
                            continue
                        try:
                            manifest = json.loads(mf.read_text(encoding="utf-8-sig"))
                        except Exception:
                            continue
                        if not isinstance(manifest, dict):
                            continue
                        aid = str(manifest.get("id") or d.name).strip().lower()
                        for key in ("shortcut_icon", "icon", "entry"):
                            rel = manifest.get(key)
                            if rel and (d / rel).is_file():
                                cache[aid] = str(d / rel)
                                break
            except Exception as exc:
                log.warning("扫描应用图标失败: %s", exc)
            self._app_icon_cache = cache
        return self._app_icon_cache.get(app_id, "")

    def _button_icon(self, button):
        icon = button.get("icon") or {}
        mode = icon.get("mode") or "auto"
        if mode == "custom":
            asset = icon.get("asset")
            if not asset:
                return None
            key = f"asset:{asset}"
            if key not in self._icon_cache:
                self._icon_cache[key] = load_pixmap(asset)
            return self._icon_cache[key]
        action = button.get("action") or {}
        atype = action.get("type")
        if atype == "system":
            system_id = str(action.get("system_id") or "").strip()
            return self._system_icon_pixmap(system_id)
        if atype == "run":
            params = action.get("params") if isinstance(action.get("params"), dict) else {}
            target = str(params.get("path") or "").strip()
            if not target or winactions.url_scheme(target):
                return self._system_icon_pixmap("generic_file")
            expanded = winactions.expand_target(target)
            if not expanded or not os.path.exists(expanded):
                return self._system_icon_pixmap("generic_file")
            key = f"fileicon:{expanded.lower()}"
            if key not in self._icon_cache:
                pm = None
                try:
                    if self._file_icon_provider is None:
                        self._file_icon_provider = QFileIconProvider()
                    qicon = self._file_icon_provider.icon(QFileInfo(expanded))
                    if qicon is not None and not qicon.isNull():
                        pm = qicon.pixmap(64, 64)
                except Exception as exc:  # noqa: BLE001
                    log.warning("读取文件图标失败 %s: %s", expanded, exc)
                if pm is None or pm.isNull():
                    pm = self._system_icon_pixmap("generic_file")
                self._icon_cache[key] = pm
            return self._icon_cache[key]
        path = self._auto_icon_path(button)
        if not path:
            return None
        key = f"path:{path}"
        if key not in self._icon_cache:
            self._icon_cache[key] = load_pixmap_from_path(path)
        return self._icon_cache[key]

    def _system_icon_pixmap(self, name: str):
        key = f"sysicon:{name}"
        if key in self._icon_cache:
            return self._icon_cache[key]
        pm = None
        try:
            path = paths.resources_dir() / "system_icons" / f"{name}.svg"
            if path.is_file():
                pm = load_svg_pixmap(path, 64)
        except Exception as exc:  # noqa: BLE001
            log.warning("加载系统操作图标失败 %s: %s", name, exc)
        self._icon_cache[key] = pm
        return pm

    def _draw_menu_elements(self, painter: QPainter, rect: QRect) -> None:
        """在基准坐标里绘制菜单内容，再由 painter.scale 统一放大到像素。

        图标与文字按 layout.fit_button 的结果排版：字号阶梯 12→8px（基准），
        放不下先换行，再缩字号（图标等比），最小字号仍放不下则认为该尺寸非法。
        """
        menu = self._menu_cfg if isinstance(self._menu_cfg, dict) else {}
        eff = float(self._menu_scale or 0.0)
        if eff <= 0:
            return
        buttons = layout_mod.buttons_of(menu)
        painter.save()
        painter.scale(eff, eff)
        if self._menu_mode == "custom":
            items = layout_mod.placed_buttons_base(menu)
        else:
            sb = layout_mod.simple_base_size(menu.get("simple"))
            painter.setPen(QPen(QColor(255, 255, 255, 100), 1))
            for c in range(1, sb["cols"]):
                x = c * sb["cell_width"]
                painter.drawLine(QPointF(x, 0.0), QPointF(x, sb["height"]))
            for r in range(1, sb["rows"]):
                y = r * sb["cell_height"]
                painter.drawLine(QPointF(0.0, y), QPointF(sb["width"], y))
            items = layout_mod.simple_cells_base(menu)
        pen = QPen(QColor(255, 255, 255, 230), 1)
        for item in items:
            i = int(item["index"])
            if i < 0 or i >= len(buttons):
                continue
            button = buttons[i]
            if not layout_mod.button_valid(button):
                continue
            label = str(button.get("label") or "").strip()
            icon_pm = self._button_icon(button)
            has_icon_actual = icon_pm is not None and not icon_pm.isNull()
            has_icon_rule = layout_mod.button_has_icon_rule(button)
            fit = layout_mod.fit_button(item["w"], item["h"], label, has_icon_actual)
            if not fit.get("fits") and has_icon_rule:
                fit = layout_mod.fit_button(item["w"], item["h"], label, has_icon_rule)
            lines = fit.get("lines") or []
            fpx = int(fit.get("font") or 0)
            if fpx <= 0 or not lines:
                continue
            need_clip = not fit.get("fits")
            if need_clip:
                # 旧配置/手改配置可能低于可读下限：按最小字号裁剪到触发区内，绝不溢出
                painter.save()
                painter.setClipRect(
                    QRectF(float(item["x"]), float(item["y"]), float(item["w"]), float(item["h"]))
                )
            lh = float(fit.get("line_height") or 0.0)
            block_w = float(fit.get("block_w") or 0.0)
            block_h = float(fit.get("block_h") or 0.0)
            bx = float(item["x"]) + (float(item["w"]) - block_w) / 2.0
            by = float(item["y"]) + (float(item["h"]) - block_h) / 2.0
            ipx = float(fit.get("icon") or 0.0) if has_icon_actual else 0.0
            if has_icon_actual and ipx > 0:
                icon_x = bx + (block_w - ipx) / 2.0
                target_px = max(1, int(round(ipx * eff)))
                try:
                    scaled = icon_pm.scaled(
                        target_px,
                        target_px,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    w_base = scaled.width() / eff
                    h_base = scaled.height() / eff
                    cx = icon_x + ipx / 2.0
                    cy = by + ipx / 2.0
                    painter.drawPixmap(
                        QRectF(cx - w_base / 2.0, cy - h_base / 2.0, w_base, h_base),
                        scaled,
                        QRectF(scaled.rect()),
                    )
                except Exception:
                    log.exception("绘制 FloDot 按钮图标失败: %s", button.get("id"))
            if lines:
                font = QFont("Microsoft YaHei")
                font.setPixelSize(fpx)
                font.setBold(True)
                painter.setFont(font)
                painter.setPen(pen)
                text_y = by + (ipx if has_icon_actual else 0.0)
                for k, line in enumerate(lines):
                    painter.drawText(
                        QRectF(bx, text_y + k * lh, block_w, lh),
                        int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
                        line,
                    )
            if need_clip:
                painter.restore()
        painter.restore()

    # ------------------------------------------------------------------
    # 背景图屏幕坐标放置与三态线性插值
    # ------------------------------------------------------------------
    def _screen_geo(self) -> QRect:
        screen = self._current_screen or QApplication.primaryScreen()
        if screen is None:
            return QRect(0, 0, 1920, 1080)
        return screen.availableGeometry()

    def _expanded_rect_for_center(self, center: QPoint, geo: QRect) -> QRectF:
        mw, mh = self._menu_w, self._menu_h
        tx = center.x() - mw // 2
        ty = center.y() - mh // 2
        tx = max(geo.left(), min(tx, geo.right() - mw))
        ty = max(geo.top(), min(ty, geo.bottom() - mh))
        return QRectF(tx, ty, mw, mh)

    def _expanded_rect_for_ball_geometry(self, ball_rect: QRect, geo: QRect = None) -> QRectF:
        geo = geo or self._screen_geo()
        return self._expanded_rect_for_center(ball_rect.center(), geo)

    def _state_style(self, state: str):
        """返回某形态的图片变换 (offset_x, offset_y, scale)。"""
        st = self._states.get(state) or {"offset_x": 0.0, "offset_y": 0.0, "scale": 1.0}
        return (float(st["offset_x"]), float(st["offset_y"]), float(st["scale"]))

    @staticmethod
    def _blend_styles(a, b, t):
        try:
            t = max(0.0, min(1.0, float(t)))
        except Exception:
            t = 0.0
        return (
            a[0] + (b[0] - a[0]) * t,
            a[1] + (b[1] - a[1]) * t,
            a[2] + (b[2] - a[2]) * t,
        )

    def _placement_for_style(self, style, rect: QRectF):
        if self._bg_image is None or self._bg_image.isNull():
            return None
        iw = float(self._bg_image.width())
        ih = float(self._bg_image.height())
        if iw <= 0 or ih <= 0:
            return None
        off_x, off_y, scale = style
        base = max(rect.width() / iw, rect.height() / ih) * float(scale)
        w = iw * base
        h = ih * base
        cx = rect.x() + rect.width() / 2.0 + float(off_x)
        cy = rect.y() + rect.height() / 2.0 + float(off_y)
        return (cx, cy, w, h)

    def _placement_for_state(self, state: str, rect: QRectF):
        return self._placement_for_style(self._state_style(state), rect)

    def _placement_for_blend(self, state_a: str, state_b: str, t: float, rect: QRectF):
        """按 t 混合两个状态的偏移/缩放，并直接定位在当前窗口几何 rect 上。

        拖动过程中窗口会随鼠标移动/缩放；若沿用拖动开始时的旧矩形做插值，图片会滞后于
        窗口，把窗口底下那层背景色露出来。以当前 rect 为锚点混合状态参数即可保证
        图片始终贴着窗口几何走。
        """
        return self._placement_for_style(
            self._blend_styles(self._state_style(state_a), self._state_style(state_b), t),
            rect,
        )

    @staticmethod
    def _lerp_placement(a, b, t):
        if a is None:
            return b
        if b is None:
            return a
        try:
            t = max(0.0, min(1.0, float(t)))
        except Exception:
            t = 0.0
        return (
            a[0] + (b[0] - a[0]) * t,
            a[1] + (b[1] - a[1]) * t,
            a[2] + (b[2] - a[2]) * t,
            a[3] + (b[3] - a[3]) * t,
        )

    def _image_placement(self):
        """返回当前帧背景图在屏幕坐标中的放置 (center_x, center_y, w, h)。"""
        if self._bg_image is None or self._bg_image.isNull():
            return None
        frame = QRectF(self.frameGeometry())
        if self._menu_to_ball_animating:
            # 菜单拖成球：窗口一边跟随鼠标一边缩小，图片端点必须锚在当前窗口几何上
            return self._placement_for_blend("expanded", "normal", self._img_m2b_progress, frame)
        if self._morph_anim.state() == QVariantAnimation.State.Running and self._img_morph_from is not None:
            return self._lerp_placement(self._img_morph_from, self._img_morph_to, self._img_morph_progress)
        if self._menu_animating:
            return self._lerp_placement(self._img_menu_from, self._img_menu_to, self._img_menu_progress)
        if self._menu_open:
            return self._placement_for_state("expanded", frame)
        if self._drag_from_snap:
            # 拖出贴边：窗口随鼠标移动，贴边态/常规态都按当前窗口几何定位后再按裁切进度混合，
            # 不能再用拖动开始时的旧窗口矩形，否则图片会滞后于窗口并露出底色
            side = self._drag_start_snap_side if self._drag_start_snap_side in ("left", "right") else "right"
            return self._placement_for_blend(f"snap_{side}", "normal", 1.0 - self._clip_factor, frame)
        if self._is_snapped and self._snap_side in ("left", "right"):
            return self._placement_for_state(f"snap_{self._snap_side}", frame)
        return self._placement_for_state("normal", frame)

    # ------------------------------------------------------------------
    # 元素淡入淡出动画
    # ------------------------------------------------------------------
    def _on_ball_opacity_changed(self, value):
        self._ball_opacity = float(value)
        self.update()

    def _on_menu_opacity_changed(self, value):
        self._menu_opacity = float(value)
        self.update()

    def _fade_to_menu(self):
        self._ball_opacity_anim.stop()
        self._menu_opacity_anim.stop()
        if self._ball_opacity != 0.0:
            self._ball_opacity_anim.setStartValue(self._ball_opacity)
            self._ball_opacity_anim.setEndValue(0.0)
            self._ball_opacity_anim.start()
        if self._menu_opacity != 1.0:
            self._menu_opacity_anim.setStartValue(self._menu_opacity)
            self._menu_opacity_anim.setEndValue(1.0)
            self._menu_opacity_anim.start()

    def _fade_to_ball(self):
        self._ball_opacity_anim.stop()
        self._menu_opacity_anim.stop()
        if self._menu_opacity != 0.0:
            self._menu_opacity_anim.setStartValue(self._menu_opacity)
            self._menu_opacity_anim.setEndValue(0.0)
            self._menu_opacity_anim.start()
        if self._ball_opacity != 1.0:
            self._ball_opacity_anim.setStartValue(self._ball_opacity)
            self._ball_opacity_anim.setEndValue(1.0)
            self._ball_opacity_anim.start()

    # ------------------------------------------------------------------
    # 菜单动画
    # ------------------------------------------------------------------
    def _start_menu_animation(self, opening: bool, from_snap_side=None):
        self._menu_anim.stop()
        self._morph_anim.stop()
        current_geo = self.geometry()
        current_center = current_geo.center()
        current_radius = self._corner_radius
        geo = self._screen_geo()

        if opening:
            if from_snap_side:
                current_radius = self._max_radius
                self._clip_factor = 1.0
            self._menu_start_rect = current_geo
            self._menu_start_radius = current_radius
            target_width = self._menu_w
            target_height = self._menu_h
            target_x = current_center.x() - target_width // 2
            target_y = current_center.y() - target_height // 2
            if self._current_screen:
                target_x = max(geo.left(), min(target_x, geo.right() - target_width))
                target_y = max(geo.top(), min(target_y, geo.bottom() - target_height))
            self._menu_target_rect = QRect(target_x, target_y, target_width, target_height)
            self._menu_target_radius = float(self._menu_radius)
            self._menu_from_snap_side_for_anim = from_snap_side if from_snap_side else None
            self._close_to_snap = False
            if from_snap_side:
                self._img_menu_from = self._placement_for_state(
                    f"snap_{from_snap_side}", QRectF(current_geo)
                )
            else:
                self._img_menu_from = self._placement_for_state("normal", QRectF(current_geo))
            self._img_menu_to = self._placement_for_state("expanded", QRectF(self._menu_target_rect))
        else:
            self._menu_start_rect = current_geo
            self._menu_start_radius = current_radius
            if self._opened_from_snap_side is not None and not self._menu_dragged:
                self._close_to_snap = True
                self._close_to_snap_side = self._opened_from_snap_side
                if self._snap_ball_geo_before_menu:
                    self._menu_target_rect = self._snap_ball_geo_before_menu
                else:
                    target_x = self._snap_x(geo, self._close_to_snap_side)
                    target_y = max(
                        geo.top(),
                        min(current_center.y() - self._diameter // 2, geo.bottom() - self._diameter),
                    )
                    self._menu_target_rect = QRect(target_x, target_y, self._diameter, self._diameter)
                self._menu_target_radius = self._max_radius
                self._close_to_snap_clip_start = self._clip_factor
                self._close_to_snap_clip_end = 1.0
                self._menu_from_snap_side_for_anim = None
                self._img_menu_from = self._placement_for_state("expanded", QRectF(current_geo))
                self._img_menu_to = self._placement_for_state(
                    f"snap_{self._close_to_snap_side}", QRectF(self._menu_target_rect)
                )
            else:
                self._close_to_snap = False
                target_width = self._diameter
                target_height = self._diameter
                target_x = current_center.x() - target_width // 2
                target_y = current_center.y() - target_height // 2
                if self._current_screen:
                    target_x = max(geo.left(), min(target_x, geo.right() - target_width))
                    target_y = max(geo.top(), min(target_y, geo.bottom() - target_height))
                self._menu_target_rect = QRect(target_x, target_y, target_width, target_height)
                self._menu_target_radius = float(MIN_RADIUS)
                self._menu_from_snap_side_for_anim = None
                self._img_menu_from = self._placement_for_state("expanded", QRectF(current_geo))
                self._img_menu_to = self._placement_for_state("normal", QRectF(self._menu_target_rect))

        self._img_menu_progress = 0.0
        self._menu_animating = True
        self._menu_anim.setStartValue(0.0)
        self._menu_anim.setEndValue(1.0)
        self._menu_anim.start()

    def _on_menu_anim_value_changed(self, value):
        if not self._menu_animating:
            return
        try:
            self._img_menu_progress = float(value)
        except Exception:
            self._img_menu_progress = 0.0
        x = self._menu_start_rect.x() + (self._menu_target_rect.x() - self._menu_start_rect.x()) * value
        y = self._menu_start_rect.y() + (self._menu_target_rect.y() - self._menu_start_rect.y()) * value
        w = self._menu_start_rect.width() + (self._menu_target_rect.width() - self._menu_start_rect.width()) * value
        h = self._menu_start_rect.height() + (self._menu_target_rect.height() - self._menu_start_rect.height()) * value
        self.setFixedSize(max(1, int(w)), max(1, int(h)))
        self.move(int(x), int(y))
        self._corner_radius = self._menu_start_radius + (self._menu_target_radius - self._menu_start_radius) * value
        if self._menu_from_snap_side_for_anim:
            self._clip_factor = 1.0 - value
        elif self._close_to_snap:
            self._clip_factor = self._close_to_snap_clip_start + (
                self._close_to_snap_clip_end - self._close_to_snap_clip_start
            ) * value
        self._update_mask()
        self.update()

    def _on_menu_anim_finished(self):
        self._menu_animating = False
        self._img_menu_from = self._img_menu_to = None
        # 对齐到动画目标位置：int() 截断在负坐标或浮点误差下可能差 1px，贴边时会表现为空隙。
        self.move(self._menu_target_rect.x(), self._menu_target_rect.y())
        if not self._menu_open:
            # 展开完成
            self._menu_open = True
            self.setFixedSize(self._menu_w, self._menu_h)
            self._corner_radius = float(self._menu_radius)
            self._clip_factor = 0.0
            self._menu_from_snap_side_for_anim = None
            self._close_to_snap = False
            app = QApplication.instance()
            if app is not None:
                app.installEventFilter(self)
            if not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
                self._menu_leave_timer.start(MENU_LEAVE_TIMEOUT)
        else:
            # 收起完成
            self._menu_open = False
            app = QApplication.instance()
            if app is not None:
                app.removeEventFilter(self)
            self._menu_leave_timer.stop()
            self.setFixedSize(self._diameter, self._diameter)
            if self._close_to_snap:
                self._is_snapped = True
                self._snap_side = self._close_to_snap_side
                self._clip_factor = 1.0
                self._corner_radius = self._max_radius
                self._close_to_snap = False
                self._close_to_snap_side = None
                self._update_mask()
                self.update()
                self._emit_position()
            else:
                self._corner_radius = float(MIN_RADIUS)
                self._clip_factor = 0.0
                self._is_snapped = False
                self._snap_side = None
                started = False
                if self._menu_from_snap:
                    side = self._menu_from_snap_side
                    self._menu_from_snap = False
                    self._menu_from_snap_side = None
                    if side in ("left", "right"):
                        self._start_snap_animation(side)
                        started = True
                if not started:
                    started = self._check_snap()
                if not started:
                    self._update_mask()
                    self.update()
                    self._emit_position()
            # 清除菜单打开记录
            self._opened_from_snap_side = None
            self._snap_ball_geo_before_menu = None
            self._menu_dragged = False

        self._update_mask()
        self.update()

    def open_menu(self, from_snap_side=None):
        if self._menu_open or self._menu_animating:
            return
        self._morph_anim.stop()
        self._is_dragging = False
        self._drag_from_snap = False
        self._opened_from_snap_side = from_snap_side
        if from_snap_side:
            self._snap_ball_geo_before_menu = self.geometry()
        else:
            self._snap_ball_geo_before_menu = None
        self._menu_dragged = False
        self._fade_to_menu()
        self._start_menu_animation(opening=True, from_snap_side=from_snap_side)

    def close_menu(self):
        if not self._menu_open or self._menu_animating:
            return
        self._fade_to_ball()
        self._start_menu_animation(opening=False)

    def _close_menu_from_timer(self):
        if self._menu_open and not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
            self.close_menu()

    # ------------------------------------------------------------------
    # 菜单拖拽缩小动画
    # ------------------------------------------------------------------
    def _start_menu_to_ball_animation(self):
        if self._menu_to_ball_anim.state() == QVariantAnimation.State.Running:
            self._menu_to_ball_anim.stop()
        self._menu_to_ball_start_size = (self.width(), self.height())
        self._menu_to_ball_start_radius = self._corner_radius
        self._menu_to_ball_animating = True
        self._img_m2b_progress = 0.0
        self._fade_to_ball()
        self._menu_to_ball_anim.setStartValue(0.0)
        self._menu_to_ball_anim.setEndValue(1.0)
        self._menu_to_ball_anim.start()

    def _on_menu_to_ball_anim_value_changed(self, value):
        try:
            self._img_m2b_progress = float(value)
        except Exception:
            self._img_m2b_progress = 0.0
        start_w, start_h = self._menu_to_ball_start_size
        w = int(start_w + (self._diameter - start_w) * value)
        h = int(start_h + (self._diameter - start_h) * value)
        self.setFixedSize(max(1, w), max(1, h))
        self._corner_radius = self._menu_to_ball_start_radius + (
            float(MIN_RADIUS) - self._menu_to_ball_start_radius
        ) * value
        self._update_mask()
        self.update()

    def _on_menu_to_ball_anim_finished(self):
        self._menu_to_ball_animating = False
        self.setFixedSize(self._diameter, self._diameter)
        self._corner_radius = float(MIN_RADIUS)
        self._clip_factor = 0.0
        self._update_mask()
        self.update()
        started = False
        if not self._is_dragging:
            started = self._check_snap()
        if not started:
            self._emit_position()

    # ------------------------------------------------------------------
    # 全局事件过滤
    # ------------------------------------------------------------------
    def eventFilter(self, watched, event):
        if self._menu_open and event.type() == QEvent.Type.MouseButtonPress:
            try:
                global_pos = event.globalPosition().toPoint()
            except Exception:
                global_pos = None
            if global_pos is not None and not self.geometry().contains(global_pos):
                self.close_menu()
                return False
        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------
    # 鼠标进出
    # ------------------------------------------------------------------
    def enterEvent(self, event):
        if self._menu_open:
            self._menu_leave_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event):
        if self._menu_open:
            if not self.rect().contains(self.mapFromGlobal(QCursor.pos())):
                self._menu_leave_timer.start(MENU_LEAVE_TIMEOUT)
        super().leaveEvent(event)

    # ------------------------------------------------------------------
    # 贴边/展开动画
    # ------------------------------------------------------------------
    def _compute_morph_start_value(self):
        if self._clip_factor > 0:
            return 0.4 + self._clip_factor * 0.6
        if self._max_radius != MIN_RADIUS:
            return (self._corner_radius - MIN_RADIUS) / (self._max_radius - MIN_RADIUS) * 0.4
        return 0.0

    def _compute_unsnap_start_value(self):
        if self._clip_factor > 0:
            return (1 - self._clip_factor) * 0.6
        if self._max_radius != MIN_RADIUS:
            return 0.6 + (self._max_radius - self._corner_radius) / (self._max_radius - MIN_RADIUS) * 0.4
        return 0.6

    def _start_snap_animation(self, side):
        if self._morph_anim.state() == QVariantAnimation.State.Running:
            self._morph_anim.stop()
        from_placement = self._image_placement()
        self._anim_is_snap = True
        self._anim_snap_side = side
        self._anim_start_pos = self.frameGeometry().topLeft()
        geo = self._screen_geo()
        target_x = self._snap_x(geo, side)
        target_y = max(geo.top(), min(self._anim_start_pos.y(), geo.bottom() - self._diameter))
        self._anim_target_pos = QPoint(int(target_x), int(target_y))
        target_rect = QRectF(self._anim_target_pos.x(), self._anim_target_pos.y(), self._diameter, self._diameter)
        self._img_morph_from = from_placement
        self._img_morph_to = self._placement_for_state(f"snap_{side}", target_rect)
        self._img_morph_progress = 0.0
        start_val = max(0.0, min(self._compute_morph_start_value(), 1.0))
        self._morph_anim.setStartValue(start_val)
        self._morph_anim.setEndValue(1.0)
        self._morph_anim.start()

    def _start_unsnap_animation(self):
        if self._morph_anim.state() == QVariantAnimation.State.Running:
            self._morph_anim.stop()
        from_placement = self._image_placement()
        self._anim_is_snap = False
        self._anim_start_pos = self.frameGeometry().topLeft()
        geo = self._screen_geo()
        widget_center_x = self.frameGeometry().center().x()
        screen_center_x = geo.center().x()
        if widget_center_x < screen_center_x:
            target_x = geo.left() + 20
        else:
            target_x = geo.right() - self._diameter - 20
        target_y = max(geo.top(), min(self._anim_start_pos.y(), geo.bottom() - self._diameter))
        self._anim_target_pos = QPoint(int(target_x), int(target_y))
        target_ball = QRect(self._anim_target_pos.x(), self._anim_target_pos.y(), self._diameter, self._diameter)
        self._img_morph_from = from_placement
        self._img_morph_to = self._placement_for_state("normal", QRectF(target_ball))
        self._img_morph_progress = 0.0
        start_val = max(0.0, min(self._compute_unsnap_start_value(), 1.0))
        self._morph_anim.setStartValue(start_val)
        self._morph_anim.setEndValue(1.0)
        self._morph_anim.start()

    def _on_morph_anim_value_changed(self, value):
        if self._anim_is_snap:
            if value <= 0.4:
                t = value / 0.4
                self._corner_radius = MIN_RADIUS + (self._max_radius - MIN_RADIUS) * t
                self._clip_factor = 0.0
                self.move(self._anim_start_pos)
                self._img_morph_progress = 0.0
            else:
                t = (value - 0.4) / 0.6
                self._corner_radius = self._max_radius
                self._clip_factor = t
                new_x = self._anim_start_pos.x() + (self._anim_target_pos.x() - self._anim_start_pos.x()) * t
                new_y = self._anim_start_pos.y() + (self._anim_target_pos.y() - self._anim_start_pos.y()) * t
                self.move(int(new_x), int(new_y))
                self._img_morph_progress = t
        else:
            if value <= 0.6:
                t = value / 0.6
                self._clip_factor = 1.0 - t
                self._corner_radius = self._max_radius
                new_x = self._anim_start_pos.x() + (self._anim_target_pos.x() - self._anim_start_pos.x()) * t
                new_y = self._anim_start_pos.y() + (self._anim_target_pos.y() - self._anim_start_pos.y()) * t
                self.move(int(new_x), int(new_y))
                self._img_morph_progress = t
            else:
                t = (value - 0.6) / 0.4
                self._clip_factor = 0.0
                self._corner_radius = self._max_radius - (self._max_radius - MIN_RADIUS) * t
                self.move(self._anim_target_pos)
                self._img_morph_progress = 1.0
        self._update_mask()
        self.update()

    def _on_morph_anim_finished(self):
        self._img_morph_from = self._img_morph_to = None
        self._img_morph_progress = 0.0
        # 动画最后一帧的 int() 截断可能残留 1px 偏差，这里直接对齐到精确目标。
        self.move(self._anim_target_pos)
        if self._anim_is_snap:
            self._is_snapped = True
            self._snap_side = self._anim_snap_side
            self._clip_factor = 1.0
            self._corner_radius = self._max_radius
        else:
            self._is_snapped = False
            self._snap_side = None
            self._clip_factor = 0.0
            self._corner_radius = float(MIN_RADIUS)
        self._update_mask()
        self.update()
        self._emit_position()

    def _emit_position(self):
        geo = self.frameGeometry()
        side = self._snap_side if self._is_snapped and self._snap_side in ("left", "right") else ""
        self.positionChanged.emit(int(geo.x()), int(geo.y()), bool(self._is_snapped), side)

    # ------------------------------------------------------------------
    # 鼠标事件
    # ------------------------------------------------------------------
    def _show_context_menu(self, global_pos: QPoint) -> None:
        if self._context_menu is not None:
            try:
                self._context_menu.close()
                self._context_menu.deleteLater()
            except Exception:
                pass
        menu = QMenu(self)
        act_settings = QAction("打开设置", menu)
        act_settings.triggered.connect(lambda checked=False: self.settingsRequested.emit())
        menu.addAction(act_settings)
        act_hide = QAction("隐藏悬浮窗", menu)
        act_hide.triggered.connect(lambda checked=False: self.hideRequested.emit())
        menu.addAction(act_hide)
        act_reset = QAction("重置位置", menu)
        act_reset.triggered.connect(lambda checked=False: self.reset_position())
        menu.addAction(act_reset)
        self._context_menu = menu
        menu.popup(global_pos)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self._show_context_menu(event.globalPosition().toPoint())
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        try:
            self._action_foreground_hwnd = int(winactions.get_external_foreground_window() or 0)
        except Exception:
            self._action_foreground_hwnd = 0
        if self._menu_animating or self._menu_to_ball_animating:
            return
        if self._menu_open:
            self._menu_mouse_press = True
            self._menu_press_global = event.globalPosition().toPoint()
            self._drag_start_pos = self._menu_press_global
            self._window_start_pos = self.frameGeometry().topLeft()
            return
        self._morph_anim.stop()
        self._is_dragging = True
        self._drag_start_pos = event.globalPosition().toPoint()
        self._window_start_pos = self.frameGeometry().topLeft()
        self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))
        if self._is_snapped:
            self._drag_from_snap = True
            self._drag_start_snap_side = self._snap_side
        else:
            self._drag_from_snap = False
            self._drag_start_snap_side = None

    def mouseMoveEvent(self, event):
        if self._menu_animating:
            return
        if self._menu_open and self._menu_mouse_press and not self._menu_to_ball_animating:
            delta = event.globalPosition().toPoint() - self._menu_press_global
            if delta.manhattanLength() > MENU_DRAG_THRESHOLD:
                self._menu_dragged = True
                self._menu_mouse_press = False
                self._menu_anim.stop()
                self._menu_open = False
                app = QApplication.instance()
                if app is not None:
                    app.removeEventFilter(self)
                self._menu_leave_timer.stop()
                mouse_global = event.globalPosition().toPoint()
                target_x = mouse_global.x() - self._diameter // 2
                target_y = mouse_global.y() - self._diameter // 2
                if self._current_screen:
                    geo = self._current_screen.availableGeometry()
                    target_x = max(geo.left(), min(target_x, geo.right() - self._diameter))
                    target_y = max(geo.top(), min(target_y, geo.bottom() - self._diameter))
                self.move(target_x, target_y)
                self._is_dragging = True
                self._drag_from_snap = False
                self._from_menu_drag = True
                self._snap_side = None
                self._is_snapped = False
                self._drag_start_pos = mouse_global
                self._window_start_pos = self.frameGeometry().topLeft()
                self.setCursor(QCursor(Qt.CursorShape.ClosedHandCursor))
                self._menu_from_snap = False
                self._menu_from_snap_side = None
                self._opened_from_snap_side = None
                self._snap_ball_geo_before_menu = None
                self._start_menu_to_ball_animation()
                self._update_mask()
                self.update()
            return
        if not self._is_dragging:
            return
        self._morph_anim.stop()
        if self._drag_from_snap:
            self._is_snapped = False
            self._update_current_screen()
            if not self._current_screen:
                return
            geo = self._current_screen.availableGeometry()
            delta = event.globalPosition().toPoint() - self._drag_start_pos
            new_pos = self._window_start_pos + delta
            if self._snap_side == "left":
                target_x = self._snap_x(geo, "left")
                min_x = target_x
                max_x = geo.right() - self._diameter
                new_x = max(min_x, min(new_pos.x(), max_x))
            else:
                target_x = self._snap_x(geo, "right")
                min_x = geo.left()
                max_x = target_x
                new_x = max(min_x, min(new_pos.x(), max_x))
            new_y = max(geo.top(), min(new_pos.y(), geo.bottom() - self._diameter))
            new_pos = QPoint(int(new_x), int(new_y))
            self.move(new_pos)
            if self._snap_side == "left":
                dx = new_pos.x() - target_x
            else:
                dx = target_x - new_pos.x()
            if dx < 0:
                dx = 0
            progress = min(dx / SNAP_DRAG_PROGRESS_DISTANCE, 1.0)
            self._clip_factor = 1.0 - progress
            self._corner_radius = self._max_radius - (self._max_radius - MIN_RADIUS) * progress
            self._update_mask()
            self.update()
        else:
            self._is_snapped = False
            self._snap_side = None
            self._clip_factor = 0.0
            self._corner_radius = float(MIN_RADIUS)
            self._update_mask()
            delta = event.globalPosition().toPoint() - self._drag_start_pos
            new_pos = self._window_start_pos + delta
            new_pos = self._constrain_to_screen(new_pos)
            self.move(new_pos)
            self._update_current_screen()
            self.update()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self._menu_animating:
            return
        if self._menu_open and self._menu_mouse_press:
            self._menu_mouse_press = False
            delta = event.globalPosition().toPoint() - self._menu_press_global
            if delta.manhattanLength() <= MENU_DRAG_THRESHOLD:
                pos = self.mapFromGlobal(event.globalPosition().toPoint())
                for i, hit_rect in self._menu_hits:
                    if hit_rect.contains(pos):
                        if 0 <= i < len(self._buttons):
                            button = self._buttons[i]
                            if self._button_valid(button):
                                self.close_menu()
                                self.actionTriggered.emit(copy.deepcopy(button), int(self._action_foreground_hwnd or 0))
                        break
            return
        if not self._is_dragging:
            return
        self._is_dragging = False
        self.setCursor(QCursor(Qt.CursorShape.OpenHandCursor))
        delta = event.globalPosition().toPoint() - self._drag_start_pos
        dragged = delta.manhattanLength() > 3
        if self._from_menu_drag:
            self._from_menu_drag = False
            if not self._menu_to_ball_animating:
                if not self._check_snap():
                    self._emit_position()
            return
        if self._drag_from_snap:
            if not dragged:
                self._menu_from_snap = True
                self._menu_from_snap_side = self._drag_start_snap_side
                self.open_menu(from_snap_side=self._drag_start_snap_side)
                self._drag_from_snap = False
                self._drag_start_snap_side = None
            else:
                side = self._drag_start_snap_side
                self._resolve_drag_from_snap()
                self._drag_from_snap = False
                self._drag_start_snap_side = None
                if not self._menu_animating and self._morph_anim.state() != QVariantAnimation.State.Running:
                    # 既未触发贴边/回弹动画：直接持久化当前位置
                    self._emit_position()
            return
        if not dragged and not self._is_snapped:
            self.open_menu()
        else:
            started = self._check_snap()
            if not started:
                self._emit_position()

    def _resolve_drag_from_snap(self):
        if not self._current_screen:
            return
        geo = self._current_screen.availableGeometry()
        current_x = self.frameGeometry().x()
        if self._drag_start_snap_side == "left":
            target_x = self._snap_x(geo, "left")
        else:
            target_x = self._snap_x(geo, "right")
        dist = abs(current_x - target_x)
        snap_tolerance = SNAP_DISTANCE + self._diameter // 2
        if dist < snap_tolerance:
            self._start_snap_animation(self._drag_start_snap_side)
            return
        other_side = "right" if self._drag_start_snap_side == "left" else "left"
        other_target_x = self._snap_x(geo, other_side)
        if abs(current_x - other_target_x) < snap_tolerance:
            self._start_snap_animation(other_side)
        elif self._clip_factor > 0:
            self._start_unsnap_animation()

    def _check_snap(self) -> bool:
        if not self._current_screen:
            return False
        geo = self._current_screen.availableGeometry()
        widget_geo = self.frameGeometry()
        left_dist = abs(widget_geo.left() - geo.left())
        right_dist = abs(widget_geo.right() - geo.right())
        if left_dist < SNAP_DISTANCE:
            self._start_snap_animation("left")
            return True
        if right_dist < SNAP_DISTANCE:
            self._start_snap_animation("right")
            return True
        return False

    def _constrain_to_screen(self, pos: QPoint) -> QPoint:
        if not self._current_screen:
            return pos
        geo = self._current_screen.availableGeometry()
        x = max(geo.left(), min(pos.x(), geo.right() - self._diameter))
        y = max(geo.top(), min(pos.y(), geo.bottom() - self._diameter))
        return QPoint(int(x), int(y))

    def _update_current_screen(self):
        """按与窗口重叠面积最大的屏幕判定当前屏幕，并优先与贴边缝对齐的屏幕。

        贴边后窗口有一半在屏幕外，frameGeometry().center() 会正好压在屏幕边界上
        （甚至被算进相邻屏幕），因此不能只按中心点是否落在屏幕内来判定。
        """
        self._screens = QApplication.screens()
        if not self._screens:
            self._current_screen = None
            return
        frame = self.frameGeometry()
        side = self._effective_side() if self._is_snapped else None
        best = None
        best_key = None
        for screen in self._screens:
            inter = screen.geometry().intersected(frame)
            area = inter.width() * inter.height() if inter.isValid() else 0
            edge_match = 0
            if side == "right":
                edge_match = 1 if frame.x() + self._visible_width() == screen.availableGeometry().right() + 1 else 0
            elif side == "left":
                edge_match = 1 if frame.x() + self._diameter // 2 == screen.availableGeometry().left() else 0
            key = (edge_match, area)
            if best_key is None or key > best_key:
                best_key = key
                best = screen
        if best is not None:
            changed = best is not self._current_screen
            self._current_screen = best
            if (
                changed
                and isinstance(getattr(self, "_menu_cfg", None), dict)
                and not self._menu_open
                and not self._menu_animating
            ):
                try:
                    self._recompute_menu_metrics()
                except Exception:
                    log.exception("切换屏幕后重算 FloDot 菜单布局失败")
