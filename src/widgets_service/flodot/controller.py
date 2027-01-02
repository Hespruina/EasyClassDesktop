"""FloDot 控制器：配置权威、窗口生命周期、IPC 处理与动作执行。"""
import copy
import logging
import threading

from PySide6.QtCore import QObject, QRect, Qt, Signal
from PySide6.QtGui import QFontDatabase
from PySide6.QtWidgets import QApplication, QMessageBox, QSystemTrayIcon

from easyclass_sdk import ipc, launcher, paths

from . import actions as actions_mod
from . import config as config_mod
from . import layout as layout_mod
from .overlay import FloDotOverlay
from .reveal import RevealWindow

log = logging.getLogger("widgets_service.flodot.controller")

SAMPLE_REVEAL_DATA = {"name": "张三", "prefix": "请 {name} 同学回答"}


class FloDotController(QObject):
    """后台线程 -> Qt 主线程的排队信号（控制器本身属于主线程）。"""

    notifyRequested = Signal(str)
    revealRequested = Signal(str, dict)
    confirmRequested = Signal(str, object)

    def __init__(self, app: QApplication, tray: QSystemTrayIcon):
        super().__init__()
        self.app = app
        self.tray = tray
        self._save_lock = threading.Lock()
        self.notifyRequested.connect(self._notify_main, Qt.ConnectionType.QueuedConnection)
        self.revealRequested.connect(self._show_reveal_main, Qt.ConnectionType.QueuedConnection)
        self.confirmRequested.connect(self._confirm_main, Qt.ConnectionType.QueuedConnection)
        self._reveal = None

        self.config, needs_init, migrated = config_mod.load_config(self._screen_avail_for_ball)
        self._init_position(needs_init)
        if migrated:
            self._save_current()
        try:
            config_mod.register_fonts(self.config.get("fonts") or [])
        except Exception:
            log.exception("初始化 FloDot 字体失败")

        self.overlay = FloDotOverlay(self.config)
        self.overlay.actionTriggered.connect(self._on_action_triggered)
        self.overlay.positionChanged.connect(self._on_position_changed)
        self.overlay.hideRequested.connect(self.hide_ball)
        self.overlay.settingsRequested.connect(self.open_settings)

        if self.config.get("enabled", True):
            self.overlay.show_ball()
        log.info(
            "FloDot 控制器已初始化：enabled=%s diameter=%s",
            self.config.get("enabled", True),
            (self.config.get("ball") or {}).get("diameter"),
        )

    # ------------------------------------------------------------------
    # 启动位置与持久化
    # ------------------------------------------------------------------
    def _screen_avail_for_ball(self, ball=None):
        """球所在屏幕的可用区 (宽, 高)（Qt 逻辑像素）：按球矩形与各屏重叠面积最大判定。"""
        try:
            screens = QApplication.screens()
        except Exception:
            screens = []
        if not screens:
            return None
        ball = ball if isinstance(ball, dict) else {}
        try:
            d = max(1, int(ball.get("diameter", 80)))
            x = int(float(ball.get("x", 0)))
            y = int(float(ball.get("y", 0)))
        except Exception:
            x = y = 0
            d = 80
        ball_rect = QRect(x, y, d, d)
        best = None
        best_area = -1
        for scr in screens:
            try:
                inter = scr.geometry().intersected(ball_rect)
                area = inter.width() * inter.height() if inter.isValid() else 0
            except Exception:
                area = 0
            if area > best_area:
                best_area = area
                best = scr
        if best is None:
            best = QApplication.primaryScreen() or screens[0]
        try:
            geo = best.availableGeometry()
            return (int(geo.width()), int(geo.height()))
        except Exception:
            return None

    def _init_position(self, needs_init: bool) -> None:
        screens = QApplication.screens()
        geos = [s.availableGeometry() for s in screens]
        ball = self.config.get("ball") or {}
        d = int(ball.get("diameter", 80))
        ok = bool(geos) and not needs_init and config_mod.ball_visible_on_any_screen(ball, geos)
        if not ok:
            primary = QApplication.primaryScreen() or (screens[0] if screens else None)
            if primary is not None:
                x, y = config_mod.default_ball_position(d, primary.availableGeometry(), "right")
            else:
                x, y = 0, 0
            ball.update({"x": int(x), "y": int(y), "snapped": True, "snap_side": "right"})
            self.config["ball"] = ball
            self._save_current()
            log.info("FloDot 使用默认右侧贴边位置: x=%s y=%s (needs_init=%s)", x, y, needs_init)

    def _save_current(self) -> None:
        try:
            with self._save_lock:
                config_mod.save_config(self.config)
        except Exception as exc:
            log.exception("保存 FloDot 配置失败")
            self._notify_main(f"保存易点配置失败：{exc}")

    def _on_position_changed(self, x: int, y: int, snapped: bool, snap_side: str) -> None:
        ball = self.config.setdefault("ball", {})
        side = snap_side if snap_side in ("left", "right") else None
        try:
            if (
                int(ball.get("x", 0)) == int(x)
                and int(ball.get("y", 0)) == int(y)
                and bool(ball.get("snapped")) == bool(snapped)
                and ball.get("snap_side") == side
            ):
                return
        except Exception:
            pass
        ball.update({"x": int(x), "y": int(y), "snapped": bool(snapped), "snap_side": side})
        self._save_current()

    # ------------------------------------------------------------------
    # 通知与展示窗
    # ------------------------------------------------------------------
    def _notify_main(self, message: str) -> None:
        try:
            self.tray.showMessage("易点", str(message), QSystemTrayIcon.Information, 5000)
        except Exception:
            log.exception("显示易点托盘通知失败")

    def _confirm_main(self, kind: str, holder: dict) -> None:
        """主线程显示关机/重启确认弹窗，结果写入 holder。"""
        try:
            is_shutdown = kind == "shutdown"
            box = QMessageBox()
            box.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint)
            box.setWindowModality(Qt.WindowModality.ApplicationModal)
            box.setWindowTitle("确认关机" if is_shutdown else "确认重启")
            box.setText("将立即关机，未保存的内容可能丢失。" if is_shutdown else "将立即重启，未保存的内容可能丢失。")
            box.setIcon(QMessageBox.Icon.Warning)
            box.setStyleSheet(
                "QMessageBox{background:#161d24;color:#e7edf3;}"
                "QMessageBox QLabel{color:#e7edf3;background:transparent;font-size:14px;}"
                "QPushButton{background:#232e39;color:#e7edf3;border:1px solid #3b4854;"
                "border-radius:6px;padding:6px 16px;min-width:72px;}"
                "QPushButton:hover{border-color:#45f3ff;}"
                "QPushButton:default{border-color:#45f3ff;background:#0d3a42;color:#45f3ff;}"
            )
            cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
            confirm_btn = box.addButton("确认关机" if is_shutdown else "确认重启", QMessageBox.ButtonRole.AcceptRole)
            box.setDefaultButton(cancel_btn)
            box.setEscapeButton(cancel_btn)
            box.exec()
            holder["ok"] = box.clickedButton() is confirm_btn
        except Exception:
            log.exception("显示确认弹窗失败")
            holder["ok"] = False
        finally:
            ev = holder.get("event")
            if ev is not None:
                ev.set()

    def _request_confirm(self, kind: str) -> bool:
        holder = {"event": threading.Event(), "ok": False}
        self.confirmRequested.emit(kind, holder)
        if not holder["event"].wait(600.0):
            return False
        return bool(holder.get("ok"))

    def _reveal_window(self) -> RevealWindow:
        if self._reveal is None:
            self._reveal = RevealWindow()
        return self._reveal

    def _show_reveal(self, template: dict, data: dict) -> None:
        try:
            screen = None
            try:
                screen = self.overlay.current_screen()
            except Exception:
                screen = None
            self._reveal_window().show_reveal(
                template,
                data,
                screen=screen,
                fonts=self.config.get("fonts") or [],
            )
        except Exception:
            log.exception("显示 FloDot 展示窗失败")

    def _resolve_template(self, template_id: str) -> dict:
        templates = self.config.get("reveal_templates") or []
        tid = str(template_id or "").strip()
        for t in templates:
            if isinstance(t, dict) and t.get("id") == tid:
                return copy.deepcopy(t)
        for t in templates:
            if isinstance(t, dict) and t.get("id") == "default":
                return copy.deepcopy(t)
        log.warning("展示窗模板缺失（%s），使用内置极简模板", template_id)
        return config_mod.builtin_fallback_template()

    def _show_reveal_main(self, template_id: str, data: dict) -> None:
        template = self._resolve_template(template_id)
        self._show_reveal(template, data)

    # ------------------------------------------------------------------
    # Widgets IPC 方法（在 Qt 主线程执行）
    # ------------------------------------------------------------------
    def get_config(self) -> dict:
        return {"ok": True, "config": copy.deepcopy(self.config)}

    def apply_config(self, params: dict) -> dict:
        draft = (params or {}).get("config")
        if not isinstance(draft, dict):
            return {"ok": False, "errors": [{"path": "config", "message": "配置格式无效"}]}
        merged = config_mod.merge_config_defaults(draft)
        screen_size = None
        try:
            screen_size = self._screen_avail_for_ball(merged.get("ball") if isinstance(merged, dict) else None)
        except Exception:
            screen_size = None
        errors = config_mod.validate_config(merged, screen_size=screen_size)
        if not errors:
            try:
                errors.extend(config_mod.validate_fonts_qt(merged.get("fonts") or []))
            except Exception as exc:
                log.exception("校验 FloDot 字体失败")
                errors.append({"path": "fonts", "message": f"字体校验失败：{exc}"})
        if errors:
            return {"ok": False, "errors": errors}

        cleaned = config_mod.clean_config(merged)
        try:
            with self._save_lock:
                config_mod.save_config(cleaned)
        except Exception as exc:
            log.exception("保存 FloDot 配置失败")
            return {"ok": False, "errors": [{"path": "config", "message": f"保存配置失败：{exc}"}]}

        self.config = cleaned
        try:
            config_mod.cleanup_orphan_assets(cleaned)
        except Exception:
            log.exception("清理 FloDot 孤儿资产失败")
        try:
            config_mod.register_fonts(cleaned.get("fonts") or [])
        except Exception:
            log.exception("加载 FloDot 字体失败")

        try:
            self.overlay.apply_config(self.config)
        except Exception:
            log.exception("热更新 FloDot 悬浮球失败")
        try:
            if self.config.get("enabled", True):
                self.overlay.show_ball()
            else:
                self.overlay.hide_ball()
        except Exception:
            log.exception("更新 FloDot 悬浮球显隐失败")
        return {"ok": True, "config": copy.deepcopy(self.config)}

    def preview_reveal(self, params: dict) -> dict:
        tpl = (params or {}).get("template")
        if not isinstance(tpl, dict):
            return {"ok": False, "errors": [{"path": "template", "message": "模板格式无效"}]}
        merged, errors = config_mod.validate_template_draft(tpl)
        if errors:
            return {"ok": False, "errors": errors}
        cleaned = config_mod.clean_template(merged)
        self._show_reveal(cleaned, dict(SAMPLE_REVEAL_DATA))
        return {"ok": True}

    def list_fonts(self, params: dict = None) -> dict:
        try:
            families = sorted({str(f) for f in QFontDatabase.families() if str(f)})
        except Exception as exc:
            log.exception("读取系统字体失败")
            return {"ok": False, "error": f"读取系统字体失败：{exc}"}
        try:
            imported = config_mod.register_fonts(self.config.get("fonts") or [])
        except Exception:
            log.exception("读取导入字体失败")
            imported = []
        return {"ok": True, "system": families, "imported": imported}

    def get_screen_info(self, params: dict = None) -> dict:
        """球当前所在屏幕的可用区与缩放：设置页按真实像素预览与输入。"""
        screen = None
        try:
            screen = self.overlay.current_screen() if self.overlay is not None else None
        except Exception:
            screen = None
        try:
            if screen is None:
                screen = QApplication.primaryScreen()
        except Exception:
            screen = None
        width = height = 0
        dpr = 1.0
        name = ""
        try:
            if screen is not None:
                geo = screen.availableGeometry()
                width, height = int(geo.width()), int(geo.height())
                try:
                    dpr = float(screen.devicePixelRatio())
                except Exception:
                    dpr = 1.0
                try:
                    name = str(screen.name() or "")
                except Exception:
                    name = ""
        except Exception:
            log.exception("读取 FloDot 所在屏幕信息失败")
        if width <= 0 or height <= 0:
            return {"ok": False, "error": "无法读取所在屏幕可用区"}
        return {
            "ok": True,
            "width": width,
            "height": height,
            "dpr": dpr,
            "name": name,
            "scale": layout_mod.screen_scale(width, height),
        }

    # ------------------------------------------------------------------
    # 显隐与托盘入口
    # ------------------------------------------------------------------
    def is_enabled(self) -> bool:
        return bool(self.config.get("enabled", True))

    def set_enabled(self, enabled: bool) -> None:
        enabled = bool(enabled)
        if bool(self.config.get("enabled", True)) != enabled:
            self.config["enabled"] = enabled
            self._save_current()
        try:
            if enabled:
                self.overlay.show_ball()
            else:
                self.overlay.hide_ball()
        except Exception:
            log.exception("切换 FloDot 悬浮球显隐失败")

    def hide_ball(self) -> None:
        self.set_enabled(False)

    def open_settings(self) -> None:
        def _work():
            try:
                launcher.call("app.launch", {"package_id": "FloDot"}, timeout=30)
            except Exception as exc:
                log.warning("打开易点设置失败: %s", exc)
                self.notifyRequested.emit(f"打开设置失败：{exc}")

        threading.Thread(target=_work, name="flodot-open-settings", daemon=True).start()

    # ------------------------------------------------------------------
    # 按钮动作（后台线程执行）
    # ------------------------------------------------------------------
    def _on_action_triggered(self, button: dict, foreground_hwnd: int = 0) -> None:
        button = copy.deepcopy(button or {})
        action = button.get("action") or {}
        atype = action.get("type")
        if atype == "none" or atype is None:
            return
        if atype == "open_app":
            app_id = str(action.get("app_id") or "").strip()
            if not app_id:
                self._notify_main("未配置要打开的应用")
                return
            threading.Thread(
                target=self._run_open_app,
                args=(app_id,),
                name="flodot-open-app",
                daemon=True,
            ).start()
            return
        if atype == "shortcut":
            threading.Thread(
                target=self._run_shortcut,
                args=(button,),
                name="flodot-shortcut",
                daemon=True,
            ).start()
            return
        if atype in ("run", "system"):
            threading.Thread(
                target=actions_mod.execute_click,
                args=(
                    button,
                    int(foreground_hwnd or 0),
                    lambda message: self.notifyRequested.emit(str(message)),
                    self._request_confirm,
                ),
                name=f"flodot-{atype}",
                daemon=True,
            ).start()

    def _run_open_app(self, app_id: str) -> None:
        try:
            launcher.call("app.launch", {"package_id": app_id}, timeout=30)
        except Exception as exc:
            log.warning("易点打开应用失败(%s): %s", app_id, exc)
            self.notifyRequested.emit(f"无法打开应用：{exc}")

    def _run_shortcut(self, button: dict) -> None:
        action = button.get("action") or {}
        app_id = str(action.get("app_id") or "").strip()
        shortcut_id = str(action.get("shortcut_id") or "").strip()
        params = action.get("params")
        if not isinstance(params, dict):
            params = {}
        template_id = str(action.get("template_id") or "").strip() or "default"
        if not app_id or not shortcut_id:
            self.notifyRequested.emit("快捷操作配置不完整")
            return
        try:
            launcher.call("backends.ensure", {"app_id": app_id}, timeout=15)
        except Exception as exc:
            log.warning("易点名后台服务不可用(%s): %s", app_id, exc)
            self.notifyRequested.emit(f"易点名后台服务不可用：{exc}")
            return
        runtime = None
        try:
            runtime = paths.read_runtime(f"backend_{app_id.lower()}")
        except Exception as exc:
            log.warning("读取后端 runtime 失败(%s): %s", app_id, exc)
        if not runtime or not runtime.get("port"):
            self.notifyRequested.emit("易点名后台服务不可用")
            return
        try:
            result = ipc.rpc_call(
                int(runtime["port"]),
                "shortcut.execute",
                {
                    "shortcut_id": shortcut_id,
                    "instance_id": str(button.get("id") or ""),
                    "params": params,
                },
                timeout=45,
            )
        except Exception as exc:
            log.warning("执行快捷操作失败(%s/%s): %s", app_id, shortcut_id, exc)
            self.notifyRequested.emit(f"易点名后台服务不可用：{exc}")
            return
        if not isinstance(result, dict) or not result.get("ok"):
            error = None
            if isinstance(result, dict):
                error = result.get("error")
            log.warning("快捷操作返回失败(%s/%s): %s", app_id, shortcut_id, result)
            self.notifyRequested.emit(str(error or "快捷操作执行失败"))
            return
        data = {"name": str(result.get("name") or ""), "prefix": str(result.get("prefix") or "")}
        self.revealRequested.emit(template_id, data)

    # ------------------------------------------------------------------
    # 退出清理
    # ------------------------------------------------------------------
    def shutdown(self) -> None:
        log.info("关闭 FloDot 控制器")
        try:
            self.overlay.shutdown()
        except Exception:
            log.exception("关闭 FloDot 悬浮球失败")
        if self._reveal is not None:
            try:
                self._reveal.shutdown()
                self._reveal.close()
            except Exception:
                log.exception("关闭 FloDot 展示窗失败")
            self._reveal = None
