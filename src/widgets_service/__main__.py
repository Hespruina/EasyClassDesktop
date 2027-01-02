"""EasyClassWidgets：常驻原生窗口服务（PySide6）。

职责：系统托盘、悬浮窗、通知、文件对话框。通过本地 TCP JSON-Lines IPC 暴露能力。
"""
import ctypes
import json
import logging
import os
import queue
import sys
import time
import threading
from pathlib import Path

from PySide6.QtCore import QPoint, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QColor, QCursor, QFont, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel, QMenu, QSystemTrayIcon

from easyclass_sdk import ipc, launcher, lifecycle, log as log_mod, paths, process, supervision
from widgets_service.flodot.controller import FloDotController

log = logging.getLogger("widgets_service")


class Task:
    def __init__(self, method, params):
        self.method = method
        self.params = params or {}
        self.event = threading.Event()
        self.result = None
        self.error = None


def _load_icon() -> QIcon:
    icon_path = paths.resources_dir() / "logo.ico"
    if icon_path.exists():
        icon = QIcon(str(icon_path))
        if not icon.isNull():
            return icon
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor("#45f3ff"))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 12, 12)
    p.setPen(QColor("#062329"))
    font = QFont("Microsoft YaHei", 22, QFont.Bold)
    p.setFont(font)
    p.drawText(pm.rect(), Qt.AlignCenter, "易")
    p.end()
    return QIcon(pm)


def _scan_apps():
    root = paths.apps_dir()
    out = []
    if not root.exists():
        return out
    for d in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not d.is_dir() or d.name.startswith("."):
            continue
        manifest_path = d / "ec-package.json"
        if not manifest_path.exists():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(manifest, dict):
            continue
        out.append(
            {
                "id": str(manifest.get("id") or d.name),
                "name": str(manifest.get("name") or d.name),
                "icon": str(manifest.get("icon") or ""),
                "shortcut_icon": str(manifest.get("shortcut_icon") or ""),
                "entry": str(manifest.get("entry") or ""),
                "backend": str(manifest.get("backend") or ""),
                "install_dir": str(d),
            }
        )
    return out


def _icon_for_app(app: dict, fallback: QIcon) -> QIcon:
    install_dir = Path(app.get("install_dir") or "")
    candidates = []
    for key in ("shortcut_icon", "icon"):
        rel = app.get(key)
        if rel:
            candidates.append(install_dir / rel)
    entry = app.get("entry")
    if entry:
        candidates.append(install_dir / entry)
    for cand in candidates:
        try:
            if cand.is_file():
                icon = QIcon(str(cand))
                if not icon.isNull():
                    return icon
        except Exception:
            continue
    return fallback


class FloatingWindow(QLabel):
    def __init__(self):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setStyleSheet(
            "background: rgba(22,29,36,0.94); color: #e7edf3; border: 1px solid #45f3ff;"
            "border-radius: 8px; padding: 10px 16px; font-family: 'Microsoft YaHei'; font-size: 13px;"
        )
        self.setText("EasyClass 运行中")
        self.adjustSize()
        self._drag_pos = None

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event):
        if self._drag_pos is not None and event.buttons() & Qt.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, event):
        self._drag_pos = None


def _flodot_main_hwnd() -> int:
    """从 Webview 服务查询 FloDot 主窗口 HWND；失败时返回 0。"""
    try:
        info = paths.read_runtime("webview") or {}
        port = int(info.get("port") or 0)
        token = str(info.get("admin_token") or "")
        if port <= 0 or not token:
            return 0
        res = ipc.hello_call(
            port,
            {"role": "admin", "token": token},
            "window.hwnd",
            {"tool_id": "FloDot", "window_id": "main"},
            timeout=2.0,
        )
        if isinstance(res, dict):
            return int(res.get("hwnd") or 0)
    except Exception as exc:  # noqa: BLE001
        log.warning("查询 FloDot 窗口句柄失败: %s", exc)
    return 0


def _set_owner_and_topmost(dialog_hwnd: int, owner_hwnd: int) -> None:
    """把对话框的原生 Owner 设为 FloDot 主窗口并临时置顶，压过悬浮球等置顶窗口。"""
    if os.name != "nt" or not dialog_hwnd:
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        GWLP_HWNDPARENT = -8
        if owner_hwnd:
            if hasattr(user32, "SetWindowLongPtrW"):
                user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                user32.SetWindowLongPtrW.restype = ctypes.c_void_p
                user32.SetWindowLongPtrW(ctypes.c_void_p(dialog_hwnd), GWLP_HWNDPARENT, ctypes.c_void_p(owner_hwnd))
            else:
                user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                user32.SetWindowLongW.restype = ctypes.c_void_p
                user32.SetWindowLongW(ctypes.c_void_p(dialog_hwnd), GWLP_HWNDPARENT, ctypes.c_void_p(owner_hwnd))
        user32.SetWindowPos.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint
        ]
        user32.SetWindowPos.restype = ctypes.c_int
        HWND_TOPMOST = -1
        SWP_NOSIZE, SWP_NOMOVE, SWP_SHOWWINDOW = 0x0001, 0x0002, 0x0040
        user32.SetWindowPos(
            ctypes.c_void_p(dialog_hwnd),
            ctypes.c_void_p(HWND_TOPMOST),
            0, 0, 0, 0,
            SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW,
        )
        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        user32.SetForegroundWindow.restype = ctypes.c_int
        user32.SetForegroundWindow(ctypes.c_void_p(dialog_hwnd))
    except Exception:
        log.exception("设置对话框 Owner/置顶失败")


class WidgetsApp:
    def __init__(self):
        self.app = QApplication(sys.argv[:1])
        self.app.setApplicationName("EasyClassWidgets")
        self.app.setQuitOnLastWindowClosed(False)
        self.icon = _load_icon()
        self.app.setWindowIcon(self.icon)

        self.tasks = queue.Queue()
        self.floating = FloatingWindow()

        self.tray = QSystemTrayIcon(self.icon, self.app)
        self.tray.setToolTip("EasyClass 课易")
        # 不调用 tray.setContextMenu()：Windows 上 Qt 会给托盘挂原生 QWindowsPopupMenu(HMENU)，
        # 右键时先 emit aboutToShow 再 TrackPopupMenu 已生成的菜单句柄；此时在 aboutToShow 里
        # 重建 QMenu（clear() 会同步删除动作）菜单句柄与平台菜单项不同步，表现为第一次右键不弹菜单。
        # 改为由 activated(Context) 手动重建并 popup，走 Qt 自绘 QMenu 弹窗，每次右键都能拿到最新菜单。
        self.menu = QMenu()
        self._flodot_submenu = None
        self.flodot = None
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

        try:
            self.flodot = FloDotController(self.app, self.tray)
        except Exception:
            log.exception("初始化 FloDot 控制器失败")
            self.flodot = None

        self.timer = QTimer()
        self.timer.timeout.connect(self._drain_tasks)
        self.timer.start(25)

    def _rebuild_menu(self):
        # QMenu.clear() 会同步 delete 掉以 self.menu 为父对象的旧 QAction，不能再对旧动作调用 deleteLater()
        self.menu.clear()
        if self._flodot_submenu is not None:
            try:
                self._flodot_submenu.deleteLater()
            except Exception:
                pass
            self._flodot_submenu = None
        act_open = QAction(self.icon, "课易", self.menu)
        act_open.triggered.connect(lambda: self._call_launcher_async("launcher.show"))
        self.menu.addAction(act_open)
        act_account = QAction(self.icon, "账户中心", self.menu)
        act_account.triggered.connect(lambda: self._call_launcher_async("easycore.open"))
        self.menu.addAction(act_account)
        apps = _scan_apps()
        if apps:
            self.menu.addSeparator()
            for app in apps:
                icon = _icon_for_app(app, self.icon)
                action = QAction(icon, app["name"], self.menu)
                package_id = app["id"]
                action.triggered.connect(
                    lambda checked=False, pid=package_id: self._launch_app_async(pid)
                )
                self.menu.addAction(action)
        if self.flodot is not None:
            submenu = QMenu("易点 FloDot", self.menu)
            act_show = QAction("显示悬浮球", submenu)
            act_show.setCheckable(True)
            try:
                act_show.setChecked(self.flodot.is_enabled())
            except Exception:
                log.exception("读取 FloDot 显隐状态失败")
            act_show.triggered.connect(
                lambda checked=False: self._set_flodot_enabled(bool(checked))
            )
            submenu.addAction(act_show)
            act_settings = QAction("打开设置", submenu)
            act_settings.triggered.connect(lambda checked=False: self._open_flodot_settings())
            submenu.addAction(act_settings)
            self._flodot_submenu = submenu
            self.menu.addMenu(submenu)
        self.menu.addSeparator()
        act_quit = QAction("退出 EasyClass", self.menu)
        act_quit.triggered.connect(self._quit_all)
        self.menu.addAction(act_quit)

    def _set_flodot_enabled(self, enabled: bool):
        if self.flodot is None:
            return
        try:
            self.flodot.set_enabled(bool(enabled))
        except Exception:
            log.exception("切换易点悬浮球显隐失败")

    def _open_flodot_settings(self):
        if self.flodot is None:
            return
        try:
            self.flodot.open_settings()
        except Exception:
            log.exception("打开易点设置失败")

    def _shutdown_flodot(self):
        if getattr(self, "flodot", None) is not None:
            try:
                self.flodot.shutdown()
            except Exception:
                log.exception("关闭 FloDot 失败")

    def _launch_app_async(self, package_id: str):
        def _work():
            try:
                launcher.call("app.launch", {"package_id": package_id}, timeout=30.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("托盘启动组件失败(%s): %s", package_id, exc)

        threading.Thread(target=_work, daemon=True).start()

    def _call_launcher_async(self, method):
        def _work():
            try:
                launcher.call(method, {}, timeout=30.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("托盘调用 Launcher 失败(%s): %s", method, exc)

        threading.Thread(target=_work, daemon=True).start()

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.Context:
            self._show_tray_menu()
        elif reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._call_launcher_async("launcher.show")

    def _show_tray_menu(self):
        try:
            if self.menu.isVisible():
                self.menu.close()
                return
            self._rebuild_menu()
            self.menu.popup(QCursor.pos())
        except Exception:
            log.exception("显示托盘菜单失败")

    def _quit_all(self):
        """托盘退出：后台通知 Launcher 统一清理，避免阻塞托盘线程或退出时反向拉起服务。"""

        def _work():
            try:
                launcher.call("shutdown", {}, timeout=5.0, ensure_running=False)
            except Exception as exc:  # noqa: BLE001
                log.warning("通知 Launcher 退出失败，执行本地兜底清理: %s", exc)
                try:
                    lifecycle.request_shutdown("tray fallback quit")
                    supervision.stop_all()
                except Exception:
                    pass
                try:
                    process.kill_processes_in_dir(paths.apps_dir())
                except Exception:
                    pass
                try:
                    process.kill_runtime_services()
                except Exception:
                    pass
            task = Task("__ui_quit__", {})
            task.event.set()
            self.tasks.put(task)

        threading.Thread(target=_work, name="widgets-quit-all", daemon=True).start()

    def _drain_tasks(self):
        for _ in range(20):
            try:
                task = self.tasks.get_nowait()
            except queue.Empty:
                break
            try:
                task.result = self._execute(task.method, task.params)
            except Exception as exc:  # noqa: BLE001
                task.error = f"{type(exc).__name__}: {exc}"
            finally:
                task.event.set()

    def _execute(self, method, params):
        if method.startswith("flodot."):
            if self.flodot is None:
                raise ValueError("FloDot 控制器未初始化")
            if method == "flodot.get_config":
                return self.flodot.get_config()
            if method == "flodot.apply_config":
                return self.flodot.apply_config(params)
            if method == "flodot.preview_reveal":
                return self.flodot.preview_reveal(params)
            if method == "flodot.list_fonts":
                return self.flodot.list_fonts(params)
            if method == "flodot.get_screen_info":
                return self.flodot.get_screen_info(params)
            raise ValueError(f"未知方法: {method}")
        if method == "notify":
            title = str(params.get("title") or "EasyClass")
            message = str(params.get("message") or "")
            self.tray.showMessage(title, message, QSystemTrayIcon.Information, int(params.get("duration_ms") or 5000))
            return {"ok": True}
        if method == "open_file_dialog":
            title = str(params.get("title") or "选择文件")
            directory = str(params.get("directory") or "")
            filters = str(params.get("filters") or "所有文件 (*.*)")
            path = self._run_modal_dialog(title, directory, filters, folder=False)
            return {"ok": True, "path": path or None}
        if method == "open_folder_dialog":
            title = str(params.get("title") or "选择文件夹")
            directory = str(params.get("directory") or "")
            path = self._run_modal_dialog(title, directory, "", folder=True)
            return {"ok": True, "path": path or None}
        if method == "floating.show":
            text = str(params.get("text") or "EasyClass 运行中")
            self.floating.setText(text)
            self.floating.adjustSize()
            x = params.get("x")
            y = params.get("y")
            if x is not None and y is not None:
                self.floating.move(int(x), int(y))
            else:
                screen = self.app.primaryScreen().availableGeometry()
                self.floating.move(screen.right() - self.floating.width() - 24, screen.bottom() - self.floating.height() - 24)
            self.floating.show()
            self.floating.raise_()
            return {"ok": True}
        if method == "floating.hide":
            self.floating.hide()
            return {"ok": True}
        if method == "quit":
            self._shutdown_flodot()
            QTimer.singleShot(200, self.app.quit)
            return {"ok": True}
        if method == "__ui_quit__":
            self._shutdown_flodot()
            self.app.quit()
            return {"ok": True}
        raise ValueError(f"未知方法: {method}")

    def _run_modal_dialog(self, title: str, directory: str, filters: str, folder: bool = False) -> str:
        """以 FloDot 主窗口为 Owner 打开应用级模态文件对话框，打开期间禁用主窗口与置顶悬浮窗。"""
        owner = _flodot_main_hwnd()
        disabled = []
        user32 = None
        if os.name == "nt":
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                user32.EnableWindow.argtypes = [ctypes.c_void_p, ctypes.c_bool]
                user32.EnableWindow.restype = ctypes.c_bool
                user32.IsWindow.argtypes = [ctypes.c_void_p]
                user32.IsWindow.restype = ctypes.c_bool
                user32.IsWindowEnabled.argtypes = [ctypes.c_void_p]
                user32.IsWindowEnabled.restype = ctypes.c_bool
            except Exception:
                user32 = None
        if user32 is not None:
            targets = []
            if owner:
                targets.append(owner)
            for widget in QApplication.topLevelWidgets():
                try:
                    if widget.isVisible():
                        hwnd = int(widget.winId())
                        if hwnd and hwnd not in targets:
                            targets.append(hwnd)
                except Exception:
                    continue
            for hwnd in targets:
                try:
                    if user32.IsWindow(ctypes.c_void_p(hwnd)) and user32.IsWindowEnabled(ctypes.c_void_p(hwnd)):
                        if user32.EnableWindow(ctypes.c_void_p(hwnd), False):
                            disabled.append(hwnd)
                except Exception:
                    pass

        dlg = QFileDialog(None, title, directory)
        if folder:
            dlg.setOption(QFileDialog.Option.ShowDirsOnly, True)
            dlg.setFileMode(QFileDialog.FileMode.Directory)
        else:
            dlg.setFileMode(QFileDialog.FileMode.ExistingFile)
            dlg.setNameFilter(filters or "所有文件 (*.*)")
        try:
            dlg.setOption(QFileDialog.Option.DontUseNativeDialog, False)
        except Exception:
            pass
        dlg.setWindowModality(Qt.WindowModality.ApplicationModal)
        dlg.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)

        def _attach():
            try:
                hwnd = int(dlg.winId())
                if hwnd:
                    _set_owner_and_topmost(hwnd, owner)
            except Exception:
                log.debug("附加对话框 Owner 失败", exc_info=True)

        timer = None
        if owner:
            timer = QTimer(dlg)
            timer.timeout.connect(_attach)
            timer.start(40)
            QTimer.singleShot(0, _attach)

        path = ""
        try:
            if dlg.exec() == QFileDialog.DialogCode.Accepted:
                files = dlg.selectedFiles()
                path = files[0] if files else ""
        finally:
            if timer is not None:
                timer.stop()
            if user32 is not None:
                for hwnd in disabled:
                    try:
                        if user32.IsWindow(ctypes.c_void_p(hwnd)):
                            user32.EnableWindow(ctypes.c_void_p(hwnd), True)
                    except Exception:
                        pass
                if owner:
                    try:
                        user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
                        user32.SetForegroundWindow.restype = ctypes.c_int
                        user32.SetForegroundWindow(ctypes.c_void_p(owner))
                    except Exception:
                        pass
            try:
                dlg.deleteLater()
            except Exception:
                pass
        return path

    def handle_ipc(self, method, params):
        if method == "ping":
            return {"ok": True, "service": "widgets", "pid": os.getpid()}
        task = Task(method, params)
        self.tasks.put(task)
        if not task.event.wait(15.0 if method not in ("open_file_dialog", "open_folder_dialog") else 600.0):
            raise ipc.IpcError(f"Widgets 处理超时: {method}")
        if task.error:
            raise ipc.IpcError(task.error)
        return task.result

    def run(self):
        self.tray.show()
        QTimer.singleShot(0, lambda: None)
        return self.app.exec()


def main() -> int:
    log_mod.setup_logging("widgets_service")
    guard = process.SingleInstance("EasyClassWidgets")
    if guard.already_running:
        log.info("EasyClassWidgets 已在运行，当前进程退出")
        return 0

    widgets = WidgetsApp()

    server = ipc.RpcServer(widgets.handle_ipc)
    server.start_background()
    paths.write_runtime(
        "widgets",
        {
            "pid": os.getpid(),
            "port": server.port,
            "started_at": time.time(),
            "url": f"http://127.0.0.1:{server.port}",
        },
    )
    log.info("EasyClassWidgets IPC 监听 127.0.0.1:%s", server.port)
    supervision.start_watchdog("widgets")

    try:
        return widgets.run()
    finally:
        widgets._shutdown_flodot()
        try:
            supervision.stop_all()
        except Exception:
            pass
        server.shutdown()
        info = paths.read_runtime("widgets")
        if info and info.get("pid") == os.getpid():
            try:
                paths.runtime_file("widgets").unlink(missing_ok=True)
            except Exception:
                pass
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
