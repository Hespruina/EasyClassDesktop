"""FloDot 悬浮球与展开菜单窗口。

移植自 demo 的 FloatingWidget，保留拖拽、贴边半隐藏、菜单展开/收起、
菜单拖回球、多屏跟随等交互，并将尺寸/颜色/透明度/背景图变换/菜单网格配置化。
"""
import copy
import json
import logging

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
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
    QFontMetrics,
    QPainter,
    QPainterPath,
    QPen,
    QRegion,
)
from PySide6.QtWidgets import QApplication, QMenu, QWidget

from easyclass_sdk import paths

from . import config as config_mod
from .render_util import load_pixmap, load_pixmap_from_path, parse_color

log = logging.getLogger("widgets_service.flodot.overlay")

MIN_RADIUS = 18
SNAP_DISTANCE = 25
EDGE_OFFSET = config_mod.EDGE_OFFSET
MENU_RADIUS = 15
MENU_LEAVE_TIMEOUT = 1500
MENU_ANIM_DURATION = 300
MENU_DRAG_THRESHOLD = 15
MENU_TO_BALL_ANIM_DURATION = 200
ELEMENT_FADE_DURATION = 100
MORPH_ANIM_DURATION = 500
SNAP_DRAG_PROGRESS_DISTANCE = 40
MENU_ICON_SIZE = 24


class FloDotOverlay(QWidget):
    actionTriggered = Signal(dict)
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
        self._rows = 2
        self._cols = 1
        self._buttons = []
        self._icon_cache = {}
        self._app_icon_cache = None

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
        self._drag_snap_rect_value = None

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

        # 菜单项区域（实时计算）
        self._menu_items = []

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
        self._img_m2b_from = None
        self._img_m2b_to = None
        self._img_m2b_progress = 0.0

        self._context_menu = None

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
        self._menu_w = max(1, int(menu.get("width", 180)))
        self._menu_h = max(1, int(menu.get("height", 80)))
        self._rows = max(1, int(menu.get("rows", 2)))
        self._cols = max(1, int(menu.get("cols", 1)))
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

    def apply_config(self, config: dict) -> None:
        """热更新配置：重绘/调整尺寸/颜色/透明度/背景图/菜单网格。"""
        self._config = copy.deepcopy(config)
        self._stop_animations()
        self._force_close_menu()
        self._load_visual_config(self._config)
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
                if side == "left":
                    x = geo.left() - d // 2 + EDGE_OFFSET
                else:
                    x = geo.right() - d // 2 - EDGE_OFFSET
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
        self._img_m2b_from = self._img_m2b_to = None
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
        path = QPainterPath()
        path.addRoundedRect(rect, self._corner_radius, self._corner_radius)
        need_clip = (
            self._clip_factor > 0
            and not self._menu_open
            and (not self._menu_animating or self._close_to_snap)
            and not self._menu_to_ball_animating
        )
        if need_clip:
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

    # ---------- 菜单位置网格与菜单绘制 ----------
    def _menu_grid(self) -> list:
        rect = self.rect()
        rows, cols = max(1, self._rows), max(1, self._cols)
        col_edges = [int(round(rect.width() * c / cols)) for c in range(cols + 1)]
        row_edges = [int(round(rect.height() * r / rows)) for r in range(rows + 1)]
        cells = []
        for r in range(rows):
            for c in range(cols):
                cells.append(
                    QRect(
                        col_edges[c],
                        row_edges[r],
                        max(1, col_edges[c + 1] - col_edges[c]),
                        max(1, row_edges[r + 1] - row_edges[r]),
                    )
                )
        return cells

    def _button_valid(self, button) -> bool:
        if not isinstance(button, dict):
            return False
        label = button.get("label")
        if not isinstance(label, str) or not label.strip():
            return False
        action = button.get("action") or {}
        return action.get("type") in ("open_app", "shortcut")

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
        path = self._auto_icon_path(button)
        if not path:
            return None
        key = f"path:{path}"
        if key not in self._icon_cache:
            self._icon_cache[key] = load_pixmap_from_path(path)
        return self._icon_cache[key]

    def _draw_menu_elements(self, painter: QPainter, rect: QRect) -> None:
        cells = self._menu_grid()
        self._menu_items = cells
        rows, cols = max(1, self._rows), max(1, self._cols)
        painter.setPen(QPen(QColor(255, 255, 255, 100), 1))
        for c in range(1, cols):
            x = int(round(rect.width() * c / cols))
            painter.drawLine(x, 0, x, rect.height())
        for r in range(1, rows):
            y = int(round(rect.height() * r / rows))
            painter.drawLine(0, y, rect.width(), y)
        if not self._buttons:
            return
        font = QFont("Microsoft YaHei")
        font.setPointSize(9)
        font.setBold(True)
        painter.setFont(font)
        fm = QFontMetrics(font)
        text_h = fm.height()
        pen = QPen(QColor(255, 255, 255, 230), 1)
        for i, cell in enumerate(cells):
            if i >= len(self._buttons):
                break
            button = self._buttons[i]
            if not self._button_valid(button):
                continue
            label = str(button.get("label") or "").strip()
            icon_pm = self._button_icon(button)
            has_icon = icon_pm is not None and not icon_pm.isNull() and cell.height() >= MENU_ICON_SIZE + 11
            if has_icon:
                top = cell.top() + max(1, (cell.height() - MENU_ICON_SIZE - text_h) // 2)
                icon_rect = QRect(cell.center().x() - MENU_ICON_SIZE // 2, top, MENU_ICON_SIZE, MENU_ICON_SIZE)
                scaled = icon_pm.scaled(
                    MENU_ICON_SIZE,
                    MENU_ICON_SIZE,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
                painter.drawPixmap(
                    QRect(
                        icon_rect.center().x() - scaled.width() // 2,
                        icon_rect.center().y() - scaled.height() // 2,
                        scaled.width(),
                        scaled.height(),
                    ),
                    scaled,
                )
                text_top = top + MENU_ICON_SIZE
                text_rect = QRect(
                    cell.left() + 3,
                    text_top,
                    max(1, cell.width() - 6),
                    max(text_h, cell.bottom() + 1 - text_top),
                )
            else:
                text_rect = QRect(cell.left() + 3, cell.top(), max(1, cell.width() - 6), cell.height())
            elided = fm.elidedText(label, Qt.TextElideMode.ElideRight, text_rect.width())
            painter.setPen(pen)
            painter.drawText(
                text_rect,
                int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter),
                elided,
            )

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

    def _placement_for_state(self, state: str, rect: QRectF):
        if self._bg_image is None or self._bg_image.isNull():
            return None
        iw = float(self._bg_image.width())
        ih = float(self._bg_image.height())
        if iw <= 0 or ih <= 0:
            return None
        st = self._states.get(state) or {"offset_x": 0.0, "offset_y": 0.0, "scale": 1.0}
        base = max(rect.width() / iw, rect.height() / ih) * float(st["scale"])
        w = iw * base
        h = ih * base
        cx = rect.x() + rect.width() / 2.0 + float(st["offset_x"])
        cy = rect.y() + rect.height() / 2.0 + float(st["offset_y"])
        return (cx, cy, w, h)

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
        geo = self._screen_geo()
        if self._menu_to_ball_animating:
            return self._lerp_placement(self._img_m2b_from, self._img_m2b_to, self._img_m2b_progress)
        if self._morph_anim.state() == QVariantAnimation.State.Running and self._img_morph_from is not None:
            return self._lerp_placement(self._img_morph_from, self._img_morph_to, self._img_morph_progress)
        if self._menu_animating:
            return self._lerp_placement(self._img_menu_from, self._img_menu_to, self._img_menu_progress)
        if self._menu_open:
            return self._placement_for_state("expanded", QRectF(self.frameGeometry()))
        if self._drag_from_snap:
            side = self._drag_start_snap_side if self._drag_start_snap_side in ("left", "right") else "right"
            start_rect = self._drag_snap_rect_value
            if start_rect is None:
                start_rect = QRectF(self._window_start_pos.x(), self._window_start_pos.y(), self._diameter, self._diameter)
            start = self._placement_for_state(f"snap_{side}", start_rect)
            target = self._placement_for_state("normal", QRectF(self.frameGeometry()))
            return self._lerp_placement(start, target, 1.0 - self._clip_factor)
        if self._is_snapped and self._snap_side in ("left", "right"):
            return self._placement_for_state(f"snap_{self._snap_side}", QRectF(self.frameGeometry()))
        return self._placement_for_state("normal", QRectF(self.frameGeometry()))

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
            self._menu_target_radius = float(MENU_RADIUS)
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
                    if self._close_to_snap_side == "left":
                        target_x = geo.left() - self._diameter // 2 + EDGE_OFFSET
                    else:
                        target_x = geo.right() - self._diameter // 2 - EDGE_OFFSET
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
        if not self._menu_open:
            # 展开完成
            self._menu_open = True
            self.setFixedSize(self._menu_w, self._menu_h)
            self._corner_radius = float(MENU_RADIUS)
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
    def _start_menu_to_ball_animation(self, from_placement=None):
        if self._menu_to_ball_anim.state() == QVariantAnimation.State.Running:
            self._menu_to_ball_anim.stop()
        if from_placement is None:
            from_placement = self._image_placement()
        self._menu_to_ball_start_size = (self.width(), self.height())
        self._menu_to_ball_start_radius = self._corner_radius
        self._menu_to_ball_animating = True
        final_ball_rect = QRect(self.x(), self.y(), self._diameter, self._diameter)
        self._img_m2b_from = from_placement
        self._img_m2b_to = self._placement_for_state("normal", QRectF(final_ball_rect))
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
        self._img_m2b_from = self._img_m2b_to = None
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
        if side == "left":
            target_x = geo.left() - self._diameter // 2 + EDGE_OFFSET
        else:
            target_x = geo.right() - self._diameter // 2 - EDGE_OFFSET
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
        self._drag_snap_rect_value = QRectF(
            self._window_start_pos.x(),
            self._window_start_pos.y(),
            self._diameter,
            self._diameter,
        )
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
                from_placement = self._image_placement()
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
                self._start_menu_to_ball_animation(from_placement=from_placement)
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
                target_x = geo.left() - self._diameter // 2 + EDGE_OFFSET
                min_x = target_x
                max_x = geo.right() - self._diameter
                new_x = max(min_x, min(new_pos.x(), max_x))
            else:
                target_x = geo.right() - self._diameter // 2 - EDGE_OFFSET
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
                cells = self._menu_grid()
                self._menu_items = cells
                for i, cell in enumerate(cells):
                    if cell.contains(pos):
                        if i < len(self._buttons):
                            button = self._buttons[i]
                            if self._button_valid(button):
                                self.close_menu()
                                self.actionTriggered.emit(copy.deepcopy(button))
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
            target_x = geo.left() - self._diameter // 2 + EDGE_OFFSET
        else:
            target_x = geo.right() - self._diameter // 2 - EDGE_OFFSET
        dist = abs(current_x - target_x)
        snap_tolerance = SNAP_DISTANCE + (self._diameter // 2 - EDGE_OFFSET)
        if dist < snap_tolerance:
            self._start_snap_animation(self._drag_start_snap_side)
            return
        other_side = "right" if self._drag_start_snap_side == "left" else "left"
        if other_side == "right":
            other_target_x = geo.right() - self._diameter // 2 - EDGE_OFFSET
        else:
            other_target_x = geo.left() - self._diameter // 2 + EDGE_OFFSET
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
        self._screens = QApplication.screens()
        pos = self.frameGeometry().center()
        for screen in self._screens:
            if screen.geometry().contains(pos):
                self._current_screen = screen
                break
