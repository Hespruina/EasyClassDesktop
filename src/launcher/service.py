"""EasyClassLauncher 服务：常驻协调器、本地 HTTP 界面、安装任务与窗口托管。"""
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path

import requests
from flask import Flask, jsonify, request, send_from_directory
from werkzeug.serving import make_server

from easyclass_sdk import (
    __version__,
    administrator,
    cloud,
    easycore,
    ipc,
    lifecycle,
    log as log_mod,
    paths,
    process,
    supervision,
    widgets,
    winadmin,
)
from easyclass_sdk.webview_client import WebviewSession
from easyclass_sdk.ws_hub import WsHub

log = logging.getLogger("launcher")

LAUNCHER_TOOL_ID = "EasyClassLauncher"
LAUNCHER_VERSION = __version__

# 开机自启动：当前用户 Run 键，与安装器 installer.iss 共用同一值名
AUTOSTART_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_VALUE_NAME = "EasyClassDesktop"

# 自动更新巡检：启动后延迟首检，之后每 30 分钟检查一次；目录拉取失败 5 分钟后重试
AUTO_UPDATE_START_DELAY = 5.0
AUTO_UPDATE_INTERVAL = 1800.0
AUTO_UPDATE_RETRY_INTERVAL = 300.0

# 管理员自启引导高亮时长（秒）
ADMIN_GUIDE_DURATION = 6.0
# 等待用户响应 UAC / 提权助手启动的超时（秒）
ADMIN_ENSURE_TIMEOUT = 3600.0

# 安装/更新共享并发名额：默认 3，可在设置中调整（1-10）
TASK_CONCURRENCY_DEFAULT = 3
TASK_CONCURRENCY_MIN = 1
TASK_CONCURRENCY_MAX = 10
# 已结束任务历史的本地保留条数（按结束时间淘汰）
TASK_HISTORY_KEEP = 200
# 任务状态：运行中与排队中的任务占用同包互斥；安装/更新占用并发名额，卸载不占
TASK_ACTIVE_STATUSES = ("queued", "running")


def _clamp_concurrency(value) -> int:
    try:
        num = int(value)
    except Exception:
        num = TASK_CONCURRENCY_DEFAULT
    return max(TASK_CONCURRENCY_MIN, min(TASK_CONCURRENCY_MAX, num))


def _autostart_supported() -> bool:
    """仅 Windows 打包版可用；源码直跑时不写注册表，避免指向 Python 解释器。"""
    return sys.platform == "win32" and paths.is_compiled()


def _autostart_command() -> str:
    return f'"{Path(sys.executable).resolve()}" --daemon'


def _version_key(value) -> tuple:
    """把版本号拆成可比较的键：数字段按数值比较，字母段按小写字典序，缺失段视为 0。"""
    parts = []
    for token in re.split(r"[^0-9A-Za-z]+", str(value or "").strip().lstrip("vV")):
        if not token:
            continue
        if token.isdigit():
            parts.append((0, int(token), ""))
        else:
            parts.append((1, 0, token.lower()))
    return tuple(parts)


def _version_newer(candidate, current) -> bool:
    """判断 candidate 是否比 current 新；任一为空或无法比较时返回 False（不提示更新）。"""
    cand = str(candidate or "").strip()
    cur = str(current or "").strip()
    if not cand or not cur:
        return False
    try:
        return _version_key(cand) > _version_key(cur)
    except Exception:
        return False


def _command_exe_path(command: str) -> str:
    cmd = (command or "").strip()
    if not cmd:
        return ""
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        return cmd[1:end] if end > 1 else cmd[1:]
    return cmd.split(None, 1)[0]


def _same_windows_path(a, b) -> bool:
    try:
        return os.path.normcase(os.path.normpath(str(a))) == os.path.normcase(os.path.normpath(str(b)))
    except Exception:
        return False


def _scan_installed():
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
                "version": str(manifest.get("version") or ""),
                "description": str(manifest.get("description") or ""),
                "entry": str(manifest.get("entry") or ""),
                "install_dir": str(d),
                "shortcut_name": str(manifest.get("shortcut_name") or manifest.get("name") or d.name),
                "icon": str(manifest.get("icon") or ""),
                "publisher": str(manifest.get("publisher") or ""),
                "backend": str(manifest.get("backend") or ""),
                "builtin": bool(manifest.get("builtin")),
            }
        )
    return out


class LauncherService:
    def __init__(self, web_dir: Path):
        self.web_dir = web_dir
        self.cfg = paths.load_config()
        self.http_port = 0
        self.launcher_url = ""
        self._http_server = None
        self._ipc_server = None
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._catalog_lock = threading.Lock()
        self._catalog_cache = {"ts": 0.0, "packages": None, "error": None}
        # 多任务：task_id -> 任务字典（保持插入顺序，排队按此顺序补位）
        self.tasks = {}
        # task_id -> PackageManager 子进程
        self._pm_procs = {}
        self._history_path = paths.app_data_dir() / "launcher_tasks.json"
        self._load_task_history()
        self.main_window_requested = False
        self._shutting_down = False
        self._backend_spawn_lock = threading.Lock()
        self._backend_failures = {}
        self._backend_next_try = {}
        self._webview_session = None
        self._admin_ensure_lock = threading.Lock()
        self._admin_guide_until = 0.0
        self.ws_hub = WsHub()
        # 正在更新中的组件（小写 id）：暂停后端巡检自动拉起，避免文件替换期间被占用
        self._paused_backends = set()
        self._update_wake = threading.Event()
        self._account_cache = {
            "user_id": 0,
            "name": "游客",
            "username": "guest",
            "is_guest": True,
        }
        self._account_cache_at = 0.0

    # ---------- 任务历史与并发设置 ----------
    def _load_task_history(self):
        data = paths.read_json(self._history_path, {})
        raw = data.get("tasks") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            return
        now = time.time()
        for item in raw:
            if not isinstance(item, dict):
                continue
            task_id = str(item.get("task_id") or "").strip()
            package_id = str(item.get("package_id") or "").strip()
            mode = str(item.get("mode") or "").strip()
            if not task_id or not package_id or mode not in ("install", "update", "uninstall") or task_id in self.tasks:
                continue
            status = str(item.get("status") or "error")
            task = {
                "task_id": task_id,
                "mode": mode,
                "package_id": package_id,
                "package_name": str(item.get("package_name") or package_id),
                "status": status,
                "percent": int(item.get("percent") or 0),
                "message": str(item.get("message") or ""),
                "error": item.get("error"),
                "queued_at": float(item.get("queued_at") or item.get("started_at") or now),
                "started_at": item.get("started_at"),
                "finished_at": item.get("finished_at"),
                "cancel_requested": False,
                "installed_before": bool(item.get("installed_before")),
            }
            if status in TASK_ACTIVE_STATUSES:
                # 上次退出时未结束的任务：统一标记为已中断，不自动恢复
                task["status"] = "interrupted"
                task["message"] = "已中断"
                task["finished_at"] = now
            self.tasks[task_id] = task
        self._prune_history_locked()

    def _task_to_record(self, task) -> dict:
        return {
            "task_id": task["task_id"],
            "mode": task["mode"],
            "package_id": task["package_id"],
            "package_name": task.get("package_name") or task["package_id"],
            "status": task["status"],
            "percent": int(task.get("percent") or 0),
            "message": task.get("message") or "",
            "error": task.get("error"),
            "queued_at": task.get("queued_at"),
            "started_at": task.get("started_at"),
            "finished_at": task.get("finished_at"),
            "installed_before": bool(task.get("installed_before")),
        }

    def _prune_history_locked(self):
        finished = [t for t in self.tasks.values() if t["status"] not in TASK_ACTIVE_STATUSES]
        if len(finished) <= TASK_HISTORY_KEEP:
            return
        finished.sort(key=lambda t: float(t.get("finished_at") or 0.0))
        for task in finished[: len(finished) - TASK_HISTORY_KEEP]:
            self.tasks.pop(task["task_id"], None)

    def _save_task_history(self):
        with self._lock:
            self._prune_history_locked()
            records = [self._task_to_record(t) for t in self.tasks.values()]
        try:
            paths.write_json_atomic(self._history_path, {"version": 1, "tasks": records})
        except Exception:
            log.exception("保存任务历史失败")

    def get_concurrency(self) -> int:
        return _clamp_concurrency(self.cfg.get("task_concurrency", TASK_CONCURRENCY_DEFAULT))

    def set_concurrency(self, limit) -> int:
        value = _clamp_concurrency(limit)
        self.cfg["task_concurrency"] = value
        paths.save_config({"task_concurrency": value})
        self._schedule_tasks()
        self._broadcast_tasks()
        log.info("安装/更新并发上限已调整为 %s", value)
        return value

    # ---------- 启动 ----------
    def start(self, show_ui: bool = True):
        self._boot_services()
        self._ensure_http()
        self._ensure_ipc()
        supervision.start_watchdog("launcher")
        threading.Thread(target=self._watch_apps_loop, name="launcher-watch-apps", daemon=True).start()
        threading.Thread(target=self._watch_backends_loop, name="launcher-watch-backends", daemon=True).start()
        threading.Thread(target=self._watch_account_loop, name="launcher-watch-account", daemon=True).start()
        threading.Thread(target=self._auto_update_loop, name="launcher-auto-update", daemon=True).start()
        self._webview_session = WebviewSession(
            LAUNCHER_TOOL_ID,
            on_event=self._on_webview_event,
            session_provider=self._provide_webview_session,
            auto_reconnect=True,
        )
        self._webview_session.start()
        if show_ui:
            threading.Thread(target=self.show_launcher, name="launcher-show", daemon=True).start()
        threading.Thread(
            target=self._maybe_start_admin_helper,
            name="launcher-admin-helper",
            daemon=True,
        ).start()

    def _boot_services(self):
        # 本地 EasyCore 负责账号与端口分配
        try:
            process.ensure_service("easycore", timeout=30)
            self._easycore_port = easycore.allocate_port(LAUNCHER_TOOL_ID)
        except Exception as exc:  # noqa: BLE001
            log.warning("EasyCore 启动失败，回退本地端口: %s", exc)
            self._easycore_port = process.allocate_free_port()
        # 原生窗口服务（托盘/通知/文件对话框/悬浮窗）随桌面启动常驻
        try:
            process.ensure_service("widgets", timeout=30)
        except Exception as exc:  # noqa: BLE001
            log.warning("EasyClassWidgets 启动失败: %s", exc)

    def _ensure_http(self):
        launcher = self
        app = Flask(__name__, static_folder=None)
        try:
            app.json.ensure_ascii = False
        except Exception:
            pass
        log_mod.install_flask_action_logger(app, "launcher")

        @app.after_request
        def _no_cache(resp):
            if request.path.startswith("/api/"):
                resp.headers["Cache-Control"] = "no-store"
            return resp

        @app.route("/")
        def index():
            return send_from_directory(str(launcher.web_dir), "index.html")

        @app.route("/install")
        def install_page():
            return send_from_directory(str(launcher.web_dir), "install.html")

        @app.route("/settings")
        def settings_page():
            return send_from_directory(str(launcher.web_dir), "settings.html")

        @app.route("/tasks")
        def tasks_page():
            return send_from_directory(str(launcher.web_dir), "tasks.html")

        @app.route("/welcome")
        def welcome_page():
            return send_from_directory(str(launcher.web_dir), "welcome.html")

        @app.route("/logo.png")
        def logo_png():
            logo = paths.resources_dir() / "logo.png"
            if logo.is_file():
                return send_from_directory(str(logo.parent), logo.name)
            return ("", 404)

        @app.route("/favicon.ico")
        def favicon():
            icon = paths.resources_dir() / "logo.ico"
            if icon.is_file():
                return send_from_directory(str(icon.parent), icon.name)
            return ("", 404)

        @app.route("/api/launcher/state", methods=["GET"])
        def api_state():
            return jsonify(launcher.get_state())

        @app.route("/api/launcher/catalog", methods=["GET"])
        def api_catalog():
            force = request.args.get("refresh") in ("1", "true", "yes")
            data = launcher.get_catalog(force=force)
            return jsonify({"ok": True, "catalog": data["packages"], "error": data["error"]})

        @app.route("/api/launcher/refresh", methods=["POST"])
        def api_refresh():
            data = launcher.get_catalog(force=True)
            return jsonify({"ok": True, "catalog": data["packages"], "error": data["error"]})

        @app.route("/api/launcher/install_window", methods=["POST"])
        def api_install_window():
            try:
                launcher.open_install_window()
                return jsonify({"ok": True})
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False, "error": str(exc)}), 500

        @app.route("/api/launcher/settings_window", methods=["POST"])
        def api_settings_window():
            try:
                launcher.open_settings_window()
                return jsonify({"ok": True})
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False, "error": str(exc)}), 500

        @app.route("/api/launcher/tasks_window", methods=["POST"])
        def api_tasks_window():
            try:
                launcher.open_tasks_window()
                return jsonify({"ok": True})
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False, "error": str(exc)}), 500

        @app.route("/api/launcher/tasks", methods=["GET"])
        def api_tasks():
            return jsonify({"ok": True, **launcher.get_tasks_payload()})

        @app.route("/api/launcher/retry", methods=["POST"])
        def api_retry():
            body = request.get_json(silent=True) or {}
            task_id = str(body.get("task_id") or "").strip()
            if not task_id:
                return jsonify({"ok": False, "error": "缺少 task_id"}), 400
            ok, payload = launcher.retry_task(task_id)
            status = 200 if ok else 409
            return jsonify({"ok": ok, "task": payload, "error": None if ok else payload.get("message")}), status

        @app.route("/api/launcher/settings/concurrency", methods=["GET"])
        def api_concurrency_get():
            return jsonify(
                {
                    "ok": True,
                    "limit": launcher.get_concurrency(),
                    "min": TASK_CONCURRENCY_MIN,
                    "max": TASK_CONCURRENCY_MAX,
                }
            )

        @app.route("/api/launcher/settings/concurrency", methods=["POST"])
        def api_concurrency_set():
            body = request.get_json(silent=True) or {}
            if "limit" not in body:
                return jsonify({"ok": False, "error": "缺少 limit 参数"}), 400
            try:
                value = int(body.get("limit"))
            except Exception:
                return jsonify({"ok": False, "error": "limit 参数格式无效"}), 400
            if value < TASK_CONCURRENCY_MIN or value > TASK_CONCURRENCY_MAX:
                return jsonify(
                    {"ok": False, "error": f"并发上限需在 {TASK_CONCURRENCY_MIN}–{TASK_CONCURRENCY_MAX} 之间"}
                ), 400
            limit = launcher.set_concurrency(value)
            return jsonify({"ok": True, "limit": limit})

        @app.route("/api/launcher/welcome", methods=["GET"])
        def api_welcome():
            force = request.args.get("refresh") in ("1", "true", "yes")
            return jsonify({"ok": True, **launcher.get_welcome_state(force=force)})

        @app.route("/api/launcher/welcome/install", methods=["POST"])
        def api_welcome_install():
            body = request.get_json(silent=True) or {}
            ids = body.get("package_ids")
            if not isinstance(ids, list) or not ids:
                return jsonify({"ok": False, "error": "请至少选择一个要安装的组件"}), 400
            names = body.get("names") if isinstance(body.get("names"), dict) else {}
            return jsonify(launcher.start_welcome_installs(ids, names))

        @app.route("/api/launcher/welcome/complete", methods=["POST"])
        def api_welcome_complete():
            launcher.mark_welcome_done()
            return jsonify({"ok": True, "done": True})

        @app.route("/api/launcher/settings/autostart", methods=["GET"])
        def api_autostart_get():
            return jsonify({"ok": True, **launcher.get_autostart_state()})

        @app.route("/api/launcher/settings/autostart", methods=["POST"])
        def api_autostart_set():
            body = request.get_json(silent=True) or {}
            if not isinstance(body.get("enabled"), bool):
                return jsonify({"ok": False, "error": "缺少 enabled 参数"}), 400
            admin = body.get("admin", False)
            if not isinstance(admin, bool):
                return jsonify({"ok": False, "error": "admin 参数格式无效"}), 400
            try:
                state = launcher.set_autostart_config(body["enabled"], admin)
                return jsonify({"ok": True, **state})
            except RuntimeError as exc:
                return jsonify({"ok": False, "error": str(exc)}), 400
            except Exception as exc:  # noqa: BLE001
                log.exception("写入开机自启动设置失败")
                return jsonify({"ok": False, "error": f"写入自启动设置失败: {exc}"}), 500

        @app.route("/api/launcher/settings/guide", methods=["GET"])
        def api_guide():
            until = float(launcher._admin_guide_until or 0.0)
            active = until > time.time()
            return jsonify(
                {
                    "ok": True,
                    "highlight": "admin_autostart" if active else "",
                    "until": until if active else 0.0,
                }
            )

        @app.route("/api/launcher/settings/auto_update", methods=["GET"])
        def api_auto_update_get():
            return jsonify({"ok": True, **launcher.get_auto_update_state()})

        @app.route("/api/launcher/settings/auto_update", methods=["POST"])
        def api_auto_update_set():
            body = request.get_json(silent=True) or {}
            if not isinstance(body.get("enabled"), bool):
                return jsonify({"ok": False, "error": "缺少 enabled 参数"}), 400
            try:
                state = launcher.set_auto_update(body["enabled"])
                return jsonify({"ok": True, **state})
            except Exception as exc:  # noqa: BLE001
                log.exception("写入自动更新设置失败")
                return jsonify({"ok": False, "error": f"写入自动更新设置失败: {exc}"}), 500

        @app.route("/api/launcher/update", methods=["POST"])
        def api_update():
            body = request.get_json(silent=True) or {}
            package_id = str(body.get("package_id") or "").strip()
            if not package_id:
                return jsonify({"ok": False, "error": "缺少 package_id"}), 400
            ok, payload = launcher.start_task(
                "update", package_id, package_name=str(body.get("package_name") or "").strip()
            )
            status = 200 if ok else 409
            return jsonify({"ok": ok, "task": payload, "error": None if ok else payload.get("message")}), status

        @app.route("/api/launcher/cancel", methods=["POST"])
        def api_cancel():
            body = request.get_json(silent=True) or {}
            task_id = str(body.get("task_id") or "").strip() or None
            ok, payload = launcher.cancel_task(task_id)
            return jsonify({"ok": ok, "task": payload, "error": None if ok else payload.get("message")})

        @app.route("/api/launcher/install", methods=["POST"])
        def api_install():
            body = request.get_json(silent=True) or {}
            package_id = str(body.get("package_id") or "").strip()
            if not package_id:
                return jsonify({"ok": False, "error": "缺少 package_id"}), 400
            ok, payload = launcher.start_task(
                "install", package_id, package_name=str(body.get("package_name") or "").strip()
            )
            status = 200 if ok else 409
            return jsonify({"ok": ok, "task": payload, "error": None if ok else payload.get("message")}), status

        @app.route("/api/launcher/install_status", methods=["GET"])
        def api_install_status():
            task_id = request.args.get("task_id")
            return jsonify({"ok": True, "task": launcher.get_task(task_id)})

        @app.route("/api/launcher/uninstall", methods=["POST"])
        def api_uninstall():
            body = request.get_json(silent=True) or {}
            package_id = str(body.get("package_id") or "").strip()
            if not package_id:
                return jsonify({"ok": False, "error": "缺少 package_id"}), 400
            ok, payload = launcher.start_task(
                "uninstall", package_id, package_name=str(body.get("package_name") or "").strip()
            )
            status = 200 if ok else 409
            return jsonify({"ok": ok, "task": payload, "error": None if ok else payload.get("message")}), status

        @app.route("/api/launcher/launch", methods=["POST"])
        def api_launch():
            body = request.get_json(silent=True) or {}
            package_id = str(body.get("package_id") or "").strip()
            ok, err = launcher.launch_app(package_id)
            if not ok:
                return jsonify({"ok": False, "error": err}), 400
            return jsonify({"ok": True})

        @app.route("/api/launcher/account", methods=["GET"])
        def api_account():
            return jsonify({"ok": True, "user": launcher.get_account()})

        @app.route("/api/launcher/account/open", methods=["POST"])
        def api_account_open():
            try:
                launcher.open_easycore()
                return jsonify({"ok": True})
            except Exception as exc:  # noqa: BLE001
                return jsonify({"ok": False, "error": str(exc)}), 500

        @app.route("/api/launcher/app_icon/<package_id>", methods=["GET"])
        def api_app_icon(package_id):
            for app in _scan_installed():
                if app["id"].lower() == package_id.lower():
                    if app["icon"]:
                        icon_path = Path(app["install_dir"]) / app["icon"]
                        if icon_path.is_file():
                            return send_from_directory(str(icon_path.parent), icon_path.name)
            return ("", 404)

        @app.route("/health", methods=["GET"])
        def health():
            return jsonify({"ok": True, "status": "ok", "service": "launcher", "pid": os.getpid(), "port": launcher.http_port})

        from flask_sock import Sock

        sock = Sock(app)

        @sock.route("/ws")
        def ws_events(ws):
            initial = [("state", launcher.get_state()), ("tasks", launcher.get_tasks_payload())]
            cached = launcher.get_cached_catalog()
            if cached is not None:
                initial.append(("catalog", cached))
            launcher.ws_hub.add(ws, initial)
            try:
                while True:
                    msg = ws.receive(timeout=30)
                    if msg is None:
                        continue
                    if msg == "ping":
                        launcher.ws_hub.send_to(ws, "pong", {"ts": time.time()})
            except Exception:
                pass
            finally:
                launcher.ws_hub.remove(ws)

        bind_port = int(getattr(self, "_easycore_port", 0) or 0)
        try:
            server = make_server("127.0.0.1", bind_port, app, threaded=True)
        except OSError:
            server = make_server("127.0.0.1", 0, app, threaded=True)
        # 绑定后再写端口；注册工具需要真实端口
        self.http_port = int(server.server_port)
        self.launcher_url = f"http://127.0.0.1:{self.http_port}/"
        self._http_server = server
        threading.Thread(target=server.serve_forever, name="launcher-http", daemon=True).start()
        try:
            easycore.register_tool("EasyClassLauncher", self.http_port, os.getpid(), "课易应用中心")
        except Exception:
            pass
        log.info("Launcher 界面服务监听 %s", self.launcher_url)

    def _ensure_ipc(self):
        server = ipc.RpcServer(self._handle_ipc)
        self._ipc_server = server
        server.start_background()
        paths.write_runtime(
            "launcher",
            {
                "pid": os.getpid(),
                "ipc_port": server.port,
                "port": server.port,
                "http_port": self.http_port,
                "url": self.launcher_url,
                "started_at": time.time(),
                "version": LAUNCHER_VERSION,
            },
        )
        log.info("Launcher IPC 监听 127.0.0.1:%s", server.port)

    # ---------- IPC ----------
    def _handle_ipc(self, method, params):
        params = params or {}
        if method == "ping":
            return {"ok": True, "service": "launcher", "pid": os.getpid()}
        if self._shutting_down:
            raise ipc.IpcError("EasyClass 正在退出")
        if method == "launcher.show":
            threading.Thread(target=self.show_launcher, name="launcher-show", daemon=True).start()
            return {"ok": True}
        if method == "webview.session":
            tool_id = str(params.get("tool_id") or "unknown")
            pid = int(params.get("pid") or 0)
            return self.create_webview_session(tool_id, pid)
        if method == "service.ensure":
            name = str(params.get("name") or "")
            if name not in ("easycore", "widgets", "webview"):
                raise ipc.IpcError(f"不支持的服务: {name}")
            info = process.ensure_service(name)
            return {"name": name, "port": info.get("port"), "pid": info.get("pid")}
        if method == "easycore.open":
            threading.Thread(target=self.open_easycore, name="easycore-open", daemon=True).start()
            return {"ok": True}
        if method == "console.open":
            tab = str(params.get("tab") or "").strip().lower()
            allowed_tabs = ("account", "lists", "groups", "seats", "counter", "tasks", "score", "prefixes", "subusers")
            if tab not in allowed_tabs:
                tab = ""
            threading.Thread(target=self.open_console, args=(tab,), name="console-open", daemon=True).start()
            return {"ok": True}
        if method == "app.launch":
            package_id = str(params.get("package_id") or "").strip()
            ok, err = self.launch_app(package_id)
            if not ok:
                raise ipc.IpcError(err or "启动失败")
            return {"ok": True}
        if method == "apps.list":
            return {"ok": True, "apps": self._installed_apps()}
        if method == "backends.list":
            return {"ok": True, "backends": self._installed_backends()}
        if method == "backends.ensure":
            return self.backends_ensure(str(params.get("app_id") or ""))
        if method == "admin.state":
            state = self.get_autostart_state()
            return {
                "ok": True,
                "enabled": bool(state.get("admin_enabled")),
                "admin_enabled": bool(state.get("admin_enabled")),
                "normal_enabled": bool(state.get("enabled")),
                "helper_alive": administrator.service_alive(timeout=0.6),
                "uac_prompt_disabled": bool(state.get("uac_prompt_disabled")),
                "process_elevated": winadmin.is_admin(),
            }
        if method == "admin.ensure":
            try:
                return self.ensure_admin_helper()
            except RuntimeError as exc:
                raise ipc.IpcError(str(exc))
        if method == "admin.guide":
            self.show_admin_guide()
            return {"ok": True}
        if method == "admin.autostart.set":
            enabled = bool(params.get("enabled"))
            try:
                if enabled:
                    self.set_autostart_config(True, True)
                else:
                    # 关闭管理员自启子选项：恢复普通自启（总开关保持开）
                    self.set_autostart_config(True, False)
            except RuntimeError as exc:
                raise ipc.IpcError(str(exc))
            return {"ok": True, **self.get_autostart_state()}
        if method == "shutdown":
            threading.Thread(target=self._shutdown_guarded, name="launcher-shutdown", daemon=True).start()
            return {"ok": True}
        raise ipc.IpcError(f"未知方法: {method}")

    def create_webview_session(self, tool_id: str, pid: int = 0):
        if self._shutting_down:
            raise ipc.IpcError("EasyClass 正在退出")
        info = process.ensure_service("webview", timeout=45)
        port = int(info["port"])
        admin_token = str(info.get("admin_token") or "")
        res = ipc.hello_call(
            port,
            {"role": "admin", "token": admin_token},
            "session.create",
            {"tool_id": tool_id, "pid": int(pid or 0)},
            timeout=15.0,
        )
        return {"port": port, "token": res["token"], "tool_id": tool_id}

    def _provide_webview_session(self):
        res = self.create_webview_session(LAUNCHER_TOOL_ID, os.getpid())
        return int(res["port"]), res["token"]

    # ---------- 窗口 ----------
    def show_launcher(self):
        session = self._webview_session
        if session is None:
            return
        with self._lock:
            has_main = "main" in session.desired
            if has_main:
                try:
                    session.focus_window("main")
                    return
                except Exception:
                    pass
            self.main_window_requested = True
        main_url = self.launcher_url
        if not bool(self.cfg.get("welcome_done")):
            main_url = self.launcher_url.rstrip("/") + "/welcome"
        session.create_window(
            "main",
            url=main_url,
            title="EasyClass 课易",
            width=1180,
            height=780,
            min_width=960,
            min_height=640,
            capabilities=["notify", "fileDialog", "account", "window"],
        )
        log.info("已请求显示课易主窗口 -> %s", main_url)

    def open_easycore(self):
        session = self._webview_session
        if session is None:
            return
        info = process.ensure_service("easycore", timeout=30)
        url = f"http://127.0.0.1:{info['port']}/"
        with self._lock:
            if "easycore" in session.desired:
                try:
                    session.focus_window("easycore")
                    return
                except Exception:
                    pass
        session.create_window(
            "easycore",
            url=url,
            title="EasyClass 账户中心",
            width=900,
            height=720,
            min_width=700,
            min_height=560,
            capabilities=["notify", "fileDialog", "account", "window"],
        )
        log.info("已请求打开 EasyCore 账户中心窗口 -> %s", url)

    def open_console(self, tab: str = ""):
        """打开本地 EasyCore 托管的云端数据管理控制台（完整对齐云端控制台）。"""
        session = self._webview_session
        if session is None:
            return
        info = process.ensure_service("easycore", timeout=30)
        url = f"http://127.0.0.1:{info['port']}/console"
        if tab:
            url += f"?tab={tab}"
        with self._lock:
            if "console" in session.desired:
                try:
                    session.focus_window("console")
                    return
                except Exception:
                    pass
        session.create_window(
            "console",
            url=url,
            title="EasyClass 管理控制台",
            width=1280,
            height=860,
            min_width=960,
            min_height=640,
            capabilities=["notify", "fileDialog", "account", "window"],
        )
        log.info("已请求打开本地管理控制台窗口 -> %s", url)

    def open_install_window(self):
        session = self._webview_session
        if session is None:
            return
        with self._lock:
            if "install" in session.desired:
                try:
                    session.focus_window("install")
                    return
                except Exception:
                    pass
        url = self.launcher_url.rstrip("/") + "/install"
        session.create_window(
            "install",
            url=url,
            title="安装组件",
            width=960,
            height=760,
            min_width=760,
            min_height=560,
            capabilities=["notify", "window"],
            persist=False,
        )
        log.info("已请求打开安装组件窗口 -> %s", url)

    def open_settings_window(self):
        session = self._webview_session
        if session is None:
            return
        with self._lock:
            if "settings" in session.desired:
                try:
                    session.focus_window("settings")
                    return
                except Exception:
                    pass
        url = self.launcher_url.rstrip("/") + "/settings"
        session.create_window(
            "settings",
            url=url,
            title="设置",
            width=720,
            height=560,
            min_width=560,
            min_height=460,
            capabilities=["notify", "window"],
            persist=False,
        )
        log.info("已请求打开设置窗口 -> %s", url)

    def open_tasks_window(self):
        session = self._webview_session
        if session is None:
            return
        with self._lock:
            if "tasks" in session.desired:
                try:
                    session.focus_window("tasks")
                    return
                except Exception:
                    pass
        url = self.launcher_url.rstrip("/") + "/tasks"
        session.create_window(
            "tasks",
            url=url,
            title="任务中心",
            width=900,
            height=680,
            min_width=640,
            min_height=500,
            capabilities=["notify", "window"],
            persist=False,
        )
        log.info("已请求打开任务中心窗口 -> %s", url)

    # ---------- 设置：开机自动启动 ----------
    def _read_normal_autostart(self) -> bool:
        if not _autostart_supported():
            return False
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, AUTOSTART_VALUE_NAME)
        except OSError:
            return False
        exe = _command_exe_path(str(value or ""))
        return bool(exe) and _same_windows_path(exe, Path(sys.executable).resolve())

    def _write_normal_autostart(self, enabled: bool) -> None:
        if not _autostart_supported():
            raise RuntimeError("仅安装版可用")
        import winreg

        if enabled:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, AUTOSTART_VALUE_NAME, 0, winreg.REG_SZ, _autostart_command())
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                    winreg.DeleteValue(key, AUTOSTART_VALUE_NAME)
            except FileNotFoundError:
                pass

    def get_autostart_state(self):
        """返回开机自启状态：普通 Run 项与管理员计划任务分别标记。"""
        uac_no_prompt = winadmin.uac_prompt_disabled()
        if not _autostart_supported():
            return {
                "supported": False,
                "enabled": False,
                "admin_enabled": False,
                "on": False,
                "admin_task": winadmin.ADMIN_TASK_NAME,
                "uac_prompt_disabled": uac_no_prompt,
            }
        normal = self._read_normal_autostart()
        try:
            admin_task = winadmin.task_installed()
        except Exception:
            admin_task = False
        return {
            "supported": True,
            "enabled": normal,
            "admin_enabled": admin_task,
            "on": bool(normal or admin_task),
            "admin_task": winadmin.ADMIN_TASK_NAME,
            "uac_prompt_disabled": uac_no_prompt,
        }

    def ensure_admin_helper(self, timeout: float = None) -> dict:
        """确保提权助手 AdministratorTool 正在运行；必要时触发 UAC。"""
        wait_timeout = float(timeout if timeout is not None else ADMIN_ENSURE_TIMEOUT)
        if administrator.service_alive(timeout=0.8):
            rt = dict(administrator.info() or {})
            rt["ok"] = True
            return rt
        with self._admin_ensure_lock:
            if administrator.service_alive(timeout=0.8):
                rt = dict(administrator.info() or {})
                rt["ok"] = True
                return rt
            if lifecycle.is_shutting_down():
                raise RuntimeError("EasyClass 正在退出")
            cmd = administrator.helper_command()
            exe = Path(cmd[0]) if cmd else Path("")
            compiled_helper = len(cmd) == 1
            if compiled_helper and (not cmd or not exe.exists()):
                raise RuntimeError(f"找不到管理员助手程序：{exe}")
            if compiled_helper:
                cwd = str(exe.parent)
            else:
                cwd = str(paths.source_root() or Path.cwd())
            if winadmin.is_admin():
                process.spawn_detached_command(
                    cmd,
                    cwd=cwd,
                    env=paths.source_env(),
                    log_name="administrator_tool",
                )
            else:
                params = subprocess.list2cmdline(cmd[1:]) if len(cmd) > 1 else ""
                ok, err, _code = winadmin.shell_execute_runas(
                    cmd[0], params, cwd=cwd, show=winadmin.SW_HIDE
                )
                if not ok:
                    if err == winadmin.ERROR_CANCELLED:
                        raise RuntimeError("已取消管理员授权")
                    raise RuntimeError(f"无法启动管理员助手（错误码 {err}）")
            deadline = time.time() + wait_timeout
            while time.time() < deadline:
                if lifecycle.is_shutting_down():
                    raise RuntimeError("EasyClass 正在退出")
                if administrator.service_alive(timeout=0.6):
                    rt = dict(administrator.info() or {})
                    rt["ok"] = True
                    return rt
                time.sleep(0.2)
            raise RuntimeError("等待管理员助手启动超时")

    def _set_admin_task(self, enabled: bool) -> None:
        rt = self.ensure_admin_helper()
        try:
            res = administrator.call(
                "autostart.set", {"enabled": bool(enabled)}, timeout=60.0, runtime=rt
            )
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(str(exc))
        if not isinstance(res, dict) or not res.get("ok"):
            msg = (res or {}).get("error") if isinstance(res, dict) else None
            raise RuntimeError(str(msg or "更新管理员自启任务失败"))

    def set_autostart_config(self, enabled: bool, admin: bool = False):
        """总开关 + 管理员子选项：关闭总开关时两者都取消。"""
        if not _autostart_supported():
            raise RuntimeError("仅安装版可用")
        enabled = bool(enabled)
        admin = bool(admin) and enabled
        try:
            task_now = winadmin.task_installed()
        except Exception:
            task_now = False
        if admin:
            if not task_now:
                self._set_admin_task(True)
            self._write_normal_autostart(False)
        elif enabled:
            if task_now:
                self._set_admin_task(False)
            self._write_normal_autostart(True)
        else:
            if task_now:
                self._set_admin_task(False)
            self._write_normal_autostart(False)
        return self.get_autostart_state()

    def set_autostart(self, enabled: bool):
        return self.set_autostart_config(enabled, False)

    def _maybe_start_admin_helper(self) -> None:
        """管理员自启开关开启时，手动启动也异步尝试一次提权（不强制）。"""
        if not _autostart_supported() or lifecycle.is_shutting_down():
            return
        try:
            if not winadmin.task_installed():
                return
        except Exception:
            return
        try:
            self.ensure_admin_helper(timeout=ADMIN_ENSURE_TIMEOUT)
            log.info("管理员自启已开启：管理员助手已就绪")
        except Exception as exc:  # noqa: BLE001
            log.info("手动启动尝试提权未完成（可稍后点击特权按钮重试）: %s", exc)

    def show_admin_guide(self) -> None:
        """唤起设置窗口并高亮“以管理员权限自启动”开关。"""
        self._admin_guide_until = time.time() + ADMIN_GUIDE_DURATION
        threading.Thread(
            target=self.open_settings_window, name="launcher-guide-settings", daemon=True
        ).start()

    # ---------- 设置：自动更新 ----------
    def get_auto_update_state(self):
        return {"enabled": bool(self.cfg.get("auto_update"))}

    def set_auto_update(self, enabled: bool):
        enabled = bool(enabled)
        self.cfg["auto_update"] = enabled
        paths.save_config({"auto_update": enabled})
        self._update_wake.set()
        self._broadcast_state()
        log.info("自动更新组件已%s", "开启" if enabled else "关闭")
        return self.get_auto_update_state()

    def _on_webview_event(self, name: str, data: dict):
        log.info("Webview 事件 %s: %s", name, data)
        if name in ("window.closed", "window.evicted"):
            window_id = str((data or {}).get("window_id") or "")
            session = self._webview_session
            if session and window_id:
                session.forget_window(window_id)
            if window_id == "main":
                with self._lock:
                    self.main_window_requested = False

    # ---------- 账户 ----------
    def get_account(self, force: bool = False, timeout: float = 35.0):
        now = time.time()
        with self._lock:
            if not force and now - self._account_cache_at < 2.0:
                return dict(self._account_cache)
        try:
            user = easycore.get_user_info(timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            # 本地 EasyCore 暂时不可达（如重启中）：保留上次已知账号，不回落成游客
            log.debug("读取本地账号信息失败，沿用缓存: %s", exc)
            with self._lock:
                cached = dict(self._account_cache)
                cached["cloud_connected"] = False
            return cached
        with self._lock:
            self._account_cache = dict(user)
            self._account_cache_at = time.time()
        return dict(user)

    def get_cached_catalog(self):
        with self._catalog_lock:
            if self._catalog_cache["packages"] is None:
                return None
            return {"catalog": self._catalog_cache["packages"], "error": self._catalog_cache["error"]}

    # ---------- 目录 ----------
    def get_catalog(self, force: bool = False):
        now = time.time()
        with self._catalog_lock:
            if not force and self._catalog_cache["packages"] is not None and now - self._catalog_cache["ts"] < 15:
                return {"packages": self._catalog_cache["packages"], "error": self._catalog_cache["error"]}
        packages = []
        error = None

        def _fetch(base: str):
            resp = requests.get(
                f"{base}/api/packages",
                timeout=(5, 15),
                headers={"Accept": "application/json"},
            )
            if resp.status_code in (502, 503, 504):
                raise cloud.CloudUnavailableError(f"云端返回异常状态: {resp.status_code}")
            resp.raise_for_status()
            data = resp.json()
            items = data.get("packages") if isinstance(data, dict) else data
            if not isinstance(items, list):
                raise ValueError("云端返回的目录格式不正确")
            result = []
            for p in items:
                if isinstance(p, dict) and p.get("id"):
                    icon_url = str(p.get("icon_url") or "")
                    if icon_url.startswith("/"):
                        icon_url = base.rstrip("/") + icon_url
                    result.append(
                        {
                            "id": str(p.get("id")),
                            "name": str(p.get("name") or p.get("id")),
                            "version": str(p.get("version") or ""),
                            "description": str(p.get("description") or ""),
                            "publisher": str(p.get("publisher") or ""),
                            "size": int(p.get("size") or 0),
                            "icon_url": icon_url,
                            "updated_at": p.get("updated_at") or "",
                        }
                    )
            return result

        try:
            packages, _base = cloud.run_hedged(_fetch, hedge_delay=1.5)
        except Exception as exc:  # noqa: BLE001
            error = f"无法连接云端 EasyCore：{exc}"
        with self._catalog_lock:
            self._catalog_cache = {"ts": time.time(), "packages": packages, "error": error}
        self.ws_hub.broadcast("catalog", {"catalog": packages, "error": error})
        # 目录更新后重新计算可更新组件并推送 state（主界面/安装页据此显示“更新”）
        self._broadcast_state()
        return {"packages": packages, "error": error}

    def _available_updates(self):
        """比较已安装组件版本与云端目录版本，返回可更新的组件列表。"""
        with self._catalog_lock:
            packages = self._catalog_cache["packages"]
        if not packages:
            return []
        cmap = {
            str(p.get("id") or "").lower(): p
            for p in packages
            if isinstance(p, dict) and p.get("id")
        }
        out = []
        for app in _scan_installed():
            if app.get("builtin"):
                # 内置组件（FloDot）随客户端安装包更新，不参与云端组件更新
                continue
            pkg = cmap.get(str(app["id"]).lower())
            if not pkg:
                continue
            if not _version_newer(pkg.get("version"), app.get("version")):
                continue
            out.append(
                {
                    "id": app["id"],
                    "name": app.get("name") or pkg.get("name") or app["id"],
                    "installed_version": app.get("version") or "",
                    "version": str(pkg.get("version") or ""),
                    "description": pkg.get("description") or app.get("description") or "",
                    "size": int(pkg.get("size") or 0),
                    "builtin": bool(app.get("builtin")),
                }
            )
        return out

    def get_state(self):
        return self._make_state(account=self.get_account())

    def _cached_account(self):
        with self._lock:
            return dict(self._account_cache)

    def _make_state(self, installed=None, account=None):
        return {
            "ok": True,
            "launcher": {"version": LAUNCHER_VERSION, "pid": os.getpid(), "url": self.launcher_url},
            "installed": _scan_installed() if installed is None else installed,
            "install_task": self.get_task(),
            "tasks": self.get_tasks(),
            "concurrency": self.get_concurrency(),
            "account": self._cached_account() if account is None else account,
            "updates": self._available_updates(),
            "auto_update": bool(self.cfg.get("auto_update")),
        }

    def _watch_apps_loop(self):
        """监听本地应用目录变化，变化时通过 WebSocket 立即推送本地应用列表。"""
        last_key = None
        while not self._stop.wait(0.8):
            try:
                if not self.ws_hub.has_clients():
                    last_key = None
                    continue
                installed = _scan_installed()
                key = [(a["id"], a["name"], a["version"], a["icon"]) for a in installed]
                if key != last_key:
                    last_key = key
                    self.ws_hub.broadcast("state", self._make_state(installed=installed))
            except Exception:
                log.exception("Launcher 本地应用监听异常")

    # ---------- 应用后端进程（BackendService）发现与监管 ----------
    @staticmethod
    def _backend_runtime_name(app_id: str) -> str:
        return "backend_" + str(app_id or "").strip().lower()

    @staticmethod
    def _backend_ping(info) -> bool:
        try:
            if not isinstance(info, dict):
                return False
            port = int(info.get("port") or 0)
            if port <= 0:
                return False
            pid = int(info.get("pid") or 0)
            if pid > 0 and not process.pid_alive(pid):
                return False
            res = ipc.rpc_call(port, "ping", {}, timeout=1.5)
            return isinstance(res, dict) and bool(res.get("ok", True))
        except Exception:
            return False

    def _backend_info(self, app_id: str):
        runtime_name = self._backend_runtime_name(app_id)
        info = paths.read_runtime(runtime_name) or {}
        alive = self._backend_ping(info) if info else False
        return runtime_name, info, alive

    @staticmethod
    def _backend_entry_path(app: dict):
        rel = str(app.get("backend") or "").strip()
        if not rel:
            return None
        return (Path(app["install_dir"]) / rel).resolve()

    @staticmethod
    def _kill_backend_info(info) -> None:
        try:
            pid = int((info or {}).get("pid") or 0)
        except Exception:
            pid = 0
        if pid > 0 and pid != os.getpid() and process.pid_alive(pid):
            process.kill_pid(pid)
            process.wait_pid_exit(pid, 2.0)

    def _spawn_backend(self, app: dict):
        entry = self._backend_entry_path(app)
        if entry is None:
            return False, "未声明后端"
        if not entry.exists():
            return False, f"后端入口不存在: {entry}"
        try:
            proc = process.spawn_detached(
                entry,
                [],
                cwd=entry.parent,
                env=paths.source_env(),
                log_name=f"backend_{app['id']}",
            )
            log.info("已启动应用后端 %s（PID=%s）: %s", app["id"], proc.pid, entry)
            return True, None
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    def _installed_apps(self):
        return [
            {
                "id": a["id"],
                "name": a["name"],
                "version": a.get("version", ""),
                "description": a.get("description", ""),
                "entry": a.get("entry", ""),
                "shortcut_name": a.get("shortcut_name", ""),
                "icon": a.get("icon", ""),
                "publisher": a.get("publisher", ""),
                "backend": a.get("backend", ""),
                "builtin": bool(a.get("builtin")),
            }
            for a in _scan_installed()
        ]

    def _installed_backends(self):
        out = []
        for app in _scan_installed():
            entry_rel = str(app.get("backend") or "").strip()
            if not entry_rel:
                continue
            runtime_name, info, alive = self._backend_info(app["id"])
            out.append(
                {
                    "app_id": app["id"],
                    "app_name": app["name"],
                    "package_id": app["id"],
                    "entry": entry_rel,
                    "runtime_name": runtime_name,
                    "port": int(info.get("port") or 0) if info else None,
                    "pid": int(info.get("pid") or 0) if info and info.get("pid") else None,
                    "alive": bool(alive),
                }
            )
        return out

    def backends_ensure(self, app_id: str):
        if self._shutting_down or lifecycle.is_shutting_down():
            raise ipc.IpcError("EasyClass 正在退出")
        target = str(app_id or "").strip()
        apps = {a["id"].lower(): a for a in _scan_installed()}
        app = apps.get(target.lower())
        if not app:
            raise ipc.IpcError(f"应用未安装: {target}")
        if not str(app.get("backend") or "").strip():
            raise ipc.IpcError(f"应用未声明后端: {target}")
        runtime_name, info, alive = self._backend_info(app["id"])
        if not alive:
            if info:
                try:
                    paths.runtime_file(runtime_name).unlink(missing_ok=True)
                except Exception:
                    pass
                self._kill_backend_info(info)
            with self._backend_spawn_lock:
                _, _, alive2 = self._backend_info(app["id"])
                if not alive2:
                    ok, err = self._spawn_backend(app)
                    if not ok:
                        raise ipc.IpcError(err or "启动后端失败")
        deadline = time.time() + 12.0
        while time.time() < deadline:
            if self._shutting_down or lifecycle.is_shutting_down():
                raise ipc.IpcError("EasyClass 正在退出")
            _, info, alive = self._backend_info(app["id"])
            if alive:
                return {
                    "ok": True,
                    "app_id": app["id"],
                    "port": int(info.get("port") or 0),
                    "pid": int(info.get("pid") or 0),
                }
            time.sleep(0.25)
        raise ipc.IpcError(f"应用后端启动超时: {app['id']}")

    def _watch_backends_loop(self):
        unhealthy = {}
        while not self._stop.wait(1.5):
            try:
                if lifecycle.is_shutting_down():
                    unhealthy.clear()
                    continue
                installed = _scan_installed()
                declared = {
                    a["id"]: a for a in installed if str(a.get("backend") or "").strip()
                }
                # 清理已卸载应用的后端进程与 runtime
                try:
                    for rf in paths.runtime_dir().glob("backend_*.json"):
                        info = paths.read_json(rf, None)
                        if not isinstance(info, dict):
                            continue
                        app_id = str(info.get("app_id") or "").strip()
                        if not app_id:
                            continue
                        if app_id not in declared:
                            self._kill_backend_info(info)
                            try:
                                rf.unlink(missing_ok=True)
                            except Exception:
                                pass
                            self._backend_failures.pop(app_id, None)
                            self._backend_next_try.pop(app_id, None)
                            unhealthy.pop(app_id, None)
                            log.info("已清理已卸载应用后端: %s", app_id)
                except Exception:
                    log.exception("清理已卸载应用后端失败")

                for app_id, app in declared.items():
                    if str(app_id).lower() in self._paused_backends:
                        # 组件正在更新：后台巡检不拉起其后端，避免占用待替换文件
                        continue
                    runtime_name, info, alive = self._backend_info(app_id)
                    if alive:
                        unhealthy.pop(app_id, None)
                        self._backend_failures.pop(app_id, None)
                        self._backend_next_try.pop(app_id, None)
                        continue
                    try:
                        pid = int((info or {}).get("pid") or 0)
                    except Exception:
                        pid = 0
                    dead = pid <= 0 or not process.pid_alive(pid)
                    if not dead:
                        cnt = unhealthy.get(app_id, 0) + 1
                        unhealthy[app_id] = cnt
                        if cnt < 2:
                            continue
                    unhealthy.pop(app_id, None)
                    now = time.time()
                    next_try = self._backend_next_try.get(app_id, 0.0)
                    if next_try and now < next_try:
                        continue
                    if not dead:
                        self._kill_backend_info(info)
                    try:
                        paths.runtime_file(runtime_name).unlink(missing_ok=True)
                    except Exception:
                        pass
                    with self._backend_spawn_lock:
                        _, _, alive2 = self._backend_info(app_id)
                        if alive2:
                            continue
                        ok, err = self._spawn_backend(app)
                    if not ok:
                        fails = self._backend_failures.get(app_id, 0) + 1
                        self._backend_failures[app_id] = fails
                        delay = min(30.0, float(2 ** min(fails, 4)))
                        self._backend_next_try[app_id] = time.time() + delay
                        log.warning("启动应用后端 %s 失败（%s），%.0fs 后重试", app_id, err, delay)
                    else:
                        self._backend_failures.pop(app_id, None)
                        # 刚拉起时给后端留出写 runtime 的时间
                        self._backend_next_try[app_id] = time.time() + 2.5
            except Exception:
                log.exception("Launcher 应用后端巡检异常")

    def _watch_account_loop(self):
        """监听账号状态变化，变化时通过 WebSocket 立即推送。"""
        last_key = None
        while not self._stop.wait(2.0):
            try:
                if not self.ws_hub.has_clients():
                    last_key = None
                    continue
                account = self.get_account(force=True, timeout=1.5)
                key = (
                    account.get("user_id"),
                    account.get("username"),
                    account.get("name"),
                    bool(account.get("is_guest")),
                    account.get("cloud_connected"),
                )
                if key != last_key:
                    last_key = key
                    self.ws_hub.broadcast("state", self._make_state(account=account))
            except Exception:
                log.exception("Launcher 账号状态监听异常")

    # ---------- 自动更新 ----------
    def _auto_update_enabled(self) -> bool:
        return bool(self.cfg.get("auto_update"))

    def _auto_update_loop(self):
        """周期性拉取云端组件目录；开启自动更新时依次更新有新版本的组件。"""
        delay = AUTO_UPDATE_START_DELAY
        while not self._stop.is_set():
            woken = self._update_wake.wait(timeout=delay)
            if woken:
                self._update_wake.clear()
            if self._stop.is_set():
                break
            delay = AUTO_UPDATE_INTERVAL
            try:
                data = self.get_catalog(force=bool(woken))
                if data.get("error"):
                    delay = AUTO_UPDATE_RETRY_INTERVAL
                    continue
                if not self._auto_update_enabled():
                    continue
                for item in self._available_updates():
                    if self._stop.is_set() or not self._auto_update_enabled():
                        break
                    if item.get("builtin"):
                        continue
                    app_id = str(item.get("id") or "")
                    if not app_id:
                        continue
                    # 等待同一组件先前的任务结束（同包互斥）
                    while not self._stop.is_set():
                        with self._lock:
                            busy_same = any(
                                str(t.get("package_id") or "").lower() == app_id.lower()
                                and t.get("status") in TASK_ACTIVE_STATUSES
                                for t in self.tasks.values()
                            )
                        if not busy_same:
                            break
                        time.sleep(1.0)
                    if self._stop.is_set() or not self._auto_update_enabled():
                        break
                    ok, task = self.start_task(
                        "update", app_id, package_name=str(item.get("name") or "")
                    )
                    if not ok:
                        log.info("自动更新跳过 %s: %s", app_id, (task or {}).get("message"))
                        continue
                    log.info("自动更新开始: %s -> v%s", app_id, item.get("version"))
                    task_id = task.get("task_id")
                    while not self._stop.is_set():
                        with self._lock:
                            cur = self.tasks.get(task_id)
                            active = bool(cur and cur.get("status") in TASK_ACTIVE_STATUSES)
                        if not active:
                            break
                        time.sleep(0.5)
                    with self._lock:
                        cur = self.tasks.get(task_id)
                        done = dict(cur) if cur else None
                    if done and done.get("status") == "success":
                        log.info("自动更新完成: %s -> v%s", app_id, item.get("version"))
                        try:
                            widgets.notify(
                                "组件已更新",
                                f"{item.get('name') or app_id} 已更新到 v{item.get('version') or ''}",
                            )
                        except Exception:
                            pass
                    elif done and done.get("status") == "error":
                        log.warning("自动更新失败: %s: %s", app_id, done.get("error"))
            except Exception:
                log.exception("自动更新巡检异常")
                delay = AUTO_UPDATE_RETRY_INTERVAL

    # ---------- 欢迎页 ----------
    def get_welcome_state(self, force: bool = False):
        data = self.get_catalog(force=force)
        installed_ids = {str(a.get("id") or "").lower() for a in _scan_installed()}
        installed_ids.discard("")
        packages = [
            p
            for p in (data.get("packages") or [])
            if str(p.get("id") or "").lower() not in installed_ids
        ]
        return {
            "done": bool(self.cfg.get("welcome_done")),
            "packages": packages,
            "error": data.get("error"),
        }

    def mark_welcome_done(self):
        self.cfg["welcome_done"] = True
        paths.save_config({"welcome_done": True})
        log.info("已写入首次引导完成标记")

    def start_welcome_installs(self, package_ids, names=None):
        names = names or {}
        started = []
        errors = []
        for raw in package_ids:
            pid = str(raw or "").strip()
            if not pid:
                continue
            name = str(names.get(pid) or names.get(pid.lower()) or pid)
            ok, payload = self.start_task("install", pid, package_name=name)
            if ok:
                started.append(payload)
            else:
                errors.append(
                    {
                        "package_id": pid,
                        "package_name": name,
                        "message": (payload or {}).get("message") if isinstance(payload, dict) else "启动失败",
                    }
                )
        return {"ok": True, "started": started, "errors": errors}

    # ---------- 安装/卸载/更新任务 ----------
    @staticmethod
    def _task_snapshot(task) -> dict:
        return {
            "task_id": task["task_id"],
            "mode": task["mode"],
            "package_id": task["package_id"],
            "package_name": task.get("package_name") or task["package_id"],
            "status": task["status"],
            "percent": int(task.get("percent") or 0),
            "message": task.get("message") or "",
            "error": task.get("error"),
            "queued_at": task.get("queued_at"),
            "started_at": task.get("started_at"),
            "finished_at": task.get("finished_at"),
            "cancel_requested": bool(task.get("cancel_requested")),
        }

    def get_tasks(self):
        with self._lock:
            return [self._task_snapshot(t) for t in self.tasks.values()]

    def get_tasks_payload(self):
        with self._lock:
            tasks = [self._task_snapshot(t) for t in self.tasks.values()]
            running = sum(1 for t in tasks if t["status"] == "running")
            queued = sum(1 for t in tasks if t["status"] == "queued")
            limit = self.get_concurrency()
        return {"tasks": tasks, "concurrency": limit, "running": running, "queued": queued}

    def _broadcast_tasks(self):
        try:
            self.ws_hub.broadcast("tasks", self.get_tasks_payload())
        except Exception:
            log.exception("广播任务列表失败")

    def _broadcast_task(self, snapshot):
        try:
            self.ws_hub.broadcast("task", snapshot)
        except Exception:
            log.exception("广播任务状态失败")

    def _active_package_busy_locked(self, package_id: str, exclude_task_id: str = "") -> bool:
        key = str(package_id or "").lower()
        for tid, t in self.tasks.items():
            if tid == exclude_task_id:
                continue
            if str(t.get("package_id") or "").lower() == key and t.get("status") in TASK_ACTIVE_STATUSES:
                return True
        return False

    def _occupied_slots_locked(self) -> int:
        """统计安装/更新正在占用的并发名额；卸载不占名额、不受并发上限限制。"""
        return sum(
            1
            for t in self.tasks.values()
            if t.get("mode") in ("install", "update") and t.get("status") == "running"
        )

    def start_task(self, mode: str, package_id: str, package_name: str = ""):
        package_id = str(package_id or "").strip()
        if mode not in ("install", "uninstall", "update"):
            return False, {"message": f"不支持的任务类型: {mode}"}
        if not package_id:
            return False, {"message": "缺少软件包 ID"}
        with self._lock:
            installed_list = _scan_installed()
            pid_key = package_id.lower()
            target_app = next((a for a in installed_list if a["id"].lower() == pid_key), None)
            if mode == "uninstall" and target_app and target_app.get("builtin"):
                return False, {"message": "内置应用不可卸载"}
            if mode == "update":
                if target_app is None:
                    return False, {"message": "应用未安装，无法更新"}
                if target_app.get("builtin"):
                    return False, {"message": "内置组件随客户端一起更新"}
                # 更新目标统一使用已安装清单中的真实 id（大小写一致）
                package_id = target_app["id"]
            if self._active_package_busy_locked(package_id):
                return False, {"message": f"「{package_name or package_id}」已有任务正在进行或排队中"}
            now = time.time()
            task = {
                "task_id": uuid.uuid4().hex[:12],
                "mode": mode,
                "package_id": package_id,
                "package_name": str(package_name or (target_app or {}).get("name") or package_id),
                "status": "queued",
                "percent": 0,
                "message": "排队中…",
                "error": None,
                "queued_at": now,
                "started_at": None,
                "finished_at": None,
                "cancel_requested": False,
                "installed_before": target_app is not None,
            }
            self.tasks[task["task_id"]] = task
            snapshot = self._task_snapshot(task)
        self._save_task_history()
        self._broadcast_task(snapshot)
        self._schedule_tasks()
        with self._lock:
            current = self.tasks.get(task["task_id"])
            final = self._task_snapshot(current) if current else snapshot
        return True, final

    def _schedule_tasks(self):
        """按队列顺序补位：安装/更新受并发上限约束，卸载立即执行。"""
        to_run = []
        snapshots = []
        with self._lock:
            limit = self.get_concurrency()
            slots = self._occupied_slots_locked()
            for task in self.tasks.values():
                if task.get("status") != "queued" or task.get("cancel_requested"):
                    continue
                if task.get("mode") in ("install", "update"):
                    if slots >= limit:
                        continue
                    slots += 1
                task["status"] = "running"
                task["started_at"] = time.time()
                task["message"] = "准备中…"
                to_run.append(task)
                snapshots.append(self._task_snapshot(task))
        if not to_run:
            return
        self._save_task_history()
        for snap in snapshots:
            self._broadcast_task(snap)
        for task in to_run:
            threading.Thread(
                target=self._run_task, args=(task,), name=f"pm-{task['task_id']}", daemon=True
            ).start()
        self._broadcast_tasks()

    def _run_task(self, task):
        try:
            self._run_package_manager(task)
        except Exception as exc:  # noqa: BLE001
            log.exception("任务执行异常: %s", task.get("task_id"))
            if task.get("status") in TASK_ACTIVE_STATUSES:
                self._update_task(task, status="error", error=str(exc), message="安装进程异常")
        finally:
            with self._lock:
                self._pm_procs.pop(task.get("task_id"), None)
            self._schedule_tasks()
            self._broadcast_tasks()

    def get_task(self, task_id=None):
        with self._lock:
            if task_id:
                task = self.tasks.get(task_id)
                return self._task_snapshot(task) if task else None
            # 无 task_id：优先返回运行中/排队中的任务，其次返回最近一条任务记录
            active = [t for t in self.tasks.values() if t.get("status") in TASK_ACTIVE_STATUSES]
            if active:
                return self._task_snapshot(active[0])
            if self.tasks:
                return self._task_snapshot(list(self.tasks.values())[-1])
            return None

    def _update_task(self, task, **changes):
        with self._lock:
            current = self.tasks.get(task.get("task_id"))
            if current is not task:
                return
            old_status = task.get("status")
            task.update(changes)
            new_status = task.get("status")
            if new_status in ("success", "error", "cancelled", "interrupted") and old_status in TASK_ACTIVE_STATUSES:
                if not task.get("finished_at"):
                    task["finished_at"] = time.time()
            status_changed = new_status != old_status
            snapshot = self._task_snapshot(task)
        if (
            status_changed
            and snapshot["status"] in ("success", "error", "cancelled", "interrupted")
            and snapshot["mode"] == "update"
        ):
            # 更新结束后恢复该组件的后端巡检（成功时会自动拉起新版本后端）
            self._paused_backends.discard(str(snapshot["package_id"]).lower())
        if status_changed:
            self._save_task_history()
        self._broadcast_task(snapshot)
        if status_changed:
            self._broadcast_tasks()
            if snapshot["status"] in ("success", "error", "cancelled", "interrupted"):
                self._broadcast_state()

    def _broadcast_state(self):
        if not self.ws_hub.has_clients():
            return
        self.ws_hub.broadcast("state", self._make_state())

    def cancel_task(self, task_id=None):
        cancelled_queued = False
        proc = None
        with self._lock:
            target = None
            if task_id:
                target = self.tasks.get(task_id)
            else:
                for t in self.tasks.values():
                    if t.get("status") in TASK_ACTIVE_STATUSES:
                        target = t
                        break
            if target is None or target.get("status") not in TASK_ACTIVE_STATUSES:
                return False, {"message": "当前没有可中止的任务"}
            if target.get("status") == "queued":
                target["cancel_requested"] = True
                target["status"] = "cancelled"
                target["finished_at"] = time.time()
                target["message"] = "已取消排队"
                target["error"] = None
                cancelled_queued = True
            else:
                target["cancel_requested"] = True
                target["message"] = "正在中止并清理…"
                proc = self._pm_procs.get(target["task_id"])
            snapshot = self._task_snapshot(target)
        if cancelled_queued:
            self._save_task_history()
        self._broadcast_task(snapshot)
        self._broadcast_tasks()
        if not cancelled_queued and proc is not None and proc.poll() is None:
            process.kill_pid(proc.pid)
        if cancelled_queued:
            self._broadcast_state()
        return True, snapshot

    def retry_task(self, task_id: str):
        with self._lock:
            task = self.tasks.get(str(task_id or "").strip())
            if task is None:
                return False, {"message": "任务不存在"}
            if task.get("status") not in ("error", "interrupted"):
                return False, {"message": "仅失败或已中断的任务可重试"}
            mode = task["mode"]
            package_id = task["package_id"]
            package_name = task.get("package_name") or package_id
        return self.start_task(mode, package_id, package_name=package_name)

    def _cleanup_aborted(self, task):
        mode = task.get("mode")
        package_id = str(task.get("package_id") or "")
        apps_dir = paths.apps_dir()
        if not package_id or not apps_dir.exists():
            return
        pid_l = package_id.lower()
        try:
            entries = list(apps_dir.iterdir())
            target = None
            for entry in entries:
                lname = entry.name.lower()
                if entry.is_dir() and lname == pid_l and not lname.startswith("."):
                    target = entry
                    break
            for entry in entries:
                lname = entry.name.lower()
                if lname.startswith(".staging-" + pid_l + "-"):
                    shutil.rmtree(entry, ignore_errors=True)
                elif lname.startswith(".old-" + pid_l + "-"):
                    if target is None:
                        try:
                            os.replace(entry, apps_dir / package_id)
                            target = apps_dir / package_id
                        except Exception:
                            shutil.rmtree(entry, ignore_errors=True)
                    else:
                        shutil.rmtree(entry, ignore_errors=True)
            if mode in ("install", "update"):
                if not task.get("installed_before") and target is not None:
                    shutil.rmtree(target, ignore_errors=True)
            elif mode == "uninstall":
                if target is not None:
                    shutil.rmtree(target, ignore_errors=True)
        except Exception:
            log.exception("中止后清理应用目录失败: %s", package_id)
        try:
            tmp_dir = Path(tempfile.gettempdir()) / "EasyClassPackageManager"
            if tmp_dir.exists():
                prefix = f"{package_id.lower()}-"
                for item in tmp_dir.iterdir():
                    if item.is_file() and item.name.lower().startswith(prefix):
                        try:
                            item.unlink(missing_ok=True)
                        except Exception:
                            pass
        except Exception:
            pass

    def _stop_app_for_update(self, package_id: str):
        """更新前结束目标组件的运行进程/后端并关闭其 WebView 窗口，避免替换文件被占用。"""
        apps = {a["id"].lower(): a for a in _scan_installed()}
        app = apps.get(str(package_id or "").lower())
        if not app:
            return
        app_id = app["id"]
        # 先暂停后端巡检，防止更新期间被自动拉起
        self._paused_backends.add(app_id.lower())
        # 通知 Webview 关闭该组件的工具窗口（旧版 Webview 未实现该方法时忽略）
        try:
            winfo = paths.read_runtime("webview")
            if winfo and winfo.get("port") and winfo.get("admin_token"):
                ipc.hello_call(
                    int(winfo["port"]),
                    {"role": "admin", "token": str(winfo["admin_token"])},
                    "tool.close_windows",
                    {"tool_id": app_id},
                    timeout=2.0,
                )
        except Exception:
            log.debug("通知 Webview 关闭组件窗口失败: %s", app_id, exc_info=True)
        runtime_name, info, _alive = self._backend_info(app_id)
        if info:
            self._kill_backend_info(info)
            try:
                paths.runtime_file(runtime_name).unlink(missing_ok=True)
            except Exception:
                pass
        try:
            killed = process.kill_processes_in_dir(app["install_dir"])
            if killed:
                log.info("更新前已结束组件 %s 的 %s 个进程", app_id, killed)
                time.sleep(0.4)
        except Exception:
            log.exception("更新前结束组件进程失败: %s", app_id)

    def _run_package_manager(self, task):
        mode = task["mode"]
        package_id = task["package_id"]
        try:
            base_cmd, cwd = paths.service_command("packagemanager")
        except FileNotFoundError as exc:
            self._update_task(task, status="error", error=str(exc), message="安装程序缺失")
            return
        if mode == "update":
            self._update_task(task, message="正在结束目标组件进程…")
            self._stop_app_for_update(package_id)
        cloud_base = cloud.active_base() or paths.load_config()["cloud_base"]
        # 更新复用安装流程：PackageManager 的 install 子命令会按清单差异覆盖并保留其余文件
        pm_mode = "install" if mode == "update" else mode
        args = [*base_cmd, pm_mode, "--package-id", package_id, "--install-root", str(paths.apps_dir())]
        if pm_mode == "install":
            args += ["--catalog-url", f"{cloud_base}/api/packages"]
        log.info("启动 PackageManager: %s", " ".join(str(a) for a in args))
        try:
            proc = subprocess.Popen(
                [str(a) for a in args],
                cwd=str(cwd),
                env=paths.source_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            process.record_test_pid(proc.pid)
        except Exception as exc:  # noqa: BLE001
            self._update_task(task, status="error", error=str(exc), message="无法启动安装程序")
            return

        with self._lock:
            self._pm_procs[task["task_id"]] = proc
            cancel_now = bool(task.get("cancel_requested"))
        if cancel_now:
            process.kill_pid(proc.pid)

        err_lines = []

        def _read_err():
            try:
                for line in proc.stderr:
                    if line.strip():
                        err_lines.append(line.strip())
                        log.warning("PackageManager stderr: %s", line.strip())
            except Exception:
                pass

        threading.Thread(target=_read_err, daemon=True).start()
        final_status = None
        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                log.info("PackageManager 事件: %s", line)
                try:
                    evt = json.loads(line)
                except Exception:
                    log.info("PackageManager: %s", line)
                    continue
                kind = evt.get("event")
                if kind == "progress":
                    if task.get("cancel_requested"):
                        continue
                    self._update_task(
                        task,
                        percent=int(evt.get("percent") or task.get("percent") or 0),
                        message=str(evt.get("message") or ""),
                    )
                elif kind == "done":
                    final_status = "success"
                    message = {"uninstall": "卸载完成", "update": "更新完成"}.get(mode, "安装完成")
                    self._update_task(task, status="success", percent=100, message=message)
                elif kind == "error":
                    final_status = "error"
                    self._update_task(task, status="error", error=str(evt.get("message") or "操作失败"), message="操作失败")
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill_pid(proc.pid)
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass
        except Exception as exc:  # noqa: BLE001
            if not task.get("cancel_requested"):
                self._update_task(task, status="error", error=str(exc), message="安装进程异常")
        finally:
            with self._lock:
                if self._pm_procs.get(task["task_id"]) is proc:
                    self._pm_procs.pop(task["task_id"], None)

        if task.get("cancel_requested") and final_status != "success":
            self._cleanup_aborted(task)
            message = {"uninstall": "已中止卸载并清理", "update": "已中止更新并清理"}.get(mode, "已中止安装并清理")
            self._update_task(task, status="cancelled", message=message, error=None)
            log.info("PackageManager 已中止并清理: package=%s mode=%s", package_id, mode)
            return

        if final_status is None:
            with self._lock:
                current_status = task.get("status")
            if current_status == "running":
                detail = err_lines[-1] if err_lines else f"退出码 {proc.returncode}"
                self._update_task(task, status="error", error=detail, message="操作失败")
        log.info("PackageManager 结束: status=%s", task.get("status"))

    # ---------- 启动已安装应用 ----------
    def launch_app(self, package_id: str):
        apps = {a["id"].lower(): a for a in _scan_installed()}
        app = apps.get(package_id.lower())
        if not app:
            return False, "应用未安装"
        entry = Path(app["install_dir"]) / app["entry"]
        source_entry = None
        if not entry.exists():
            # 源码直跑模式（human-test 等）：回退到打包入口脚本
            src_root = paths.source_root()
            if src_root:
                dev_entry = src_root / "packaging" / "entries" / f"{app['id']}.py"
                if dev_entry.is_file():
                    source_entry = dev_entry
            if source_entry is None:
                return False, f"入口文件不存在: {entry}"
        try:
            winfo = paths.read_runtime("webview")
            if winfo and winfo.get("port") and winfo.get("admin_token"):
                res = ipc.hello_call(
                    int(winfo["port"]),
                    {"role": "admin", "token": str(winfo["admin_token"])},
                    "window.focus_tool",
                    {"tool_id": app["id"], "window_id": "main"},
                    timeout=2.0,
                )
                if res and res.get("focused"):
                    log.info("应用 %s 已在运行，聚焦现有窗口", package_id)
                    return True, None
        except Exception:
            pass
        try:
            if source_entry is not None:
                proc = process.spawn_detached_command(
                    [sys.executable, str(source_entry)],
                    cwd=str(paths.source_root()),
                    env=paths.source_env(),
                    log_name=f"app_{app['id']}",
                )
                log.info("已启动应用 %s（源码模式，PID=%s）: %s", package_id, proc.pid, source_entry)
            else:
                proc = process.spawn_detached(entry, [], cwd=entry.parent)
                log.info("已启动应用 %s（PID=%s）: %s", package_id, proc.pid, entry)
            return True, None
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    # ---------- 退出 ----------
    @staticmethod
    def _ensure_pid_dead(pid, wait_timeout: float = 0.0):
        try:
            pid = int(pid or 0)
        except Exception:
            return
        if pid <= 0 or pid == os.getpid():
            return
        if wait_timeout > 0 and process.wait_pid_exit(pid, wait_timeout):
            return
        if process.pid_alive(pid):
            process.kill_pid(pid)
            process.wait_pid_exit(pid, 2.0)

    def _shutdown_guarded(self):
        try:
            self._shutdown()
        except Exception:
            log.exception("EasyClass 关闭流程异常，强制结束 Launcher")
            try:
                os._exit(1)
            except Exception:
                pass

    def _shutdown(self):
        log.info("收到退出指令，正在关闭 EasyClass 桌面服务…")
        with self._lock:
            if self._shutting_down:
                return
            self._shutting_down = True
        # 先写入全局退出意图并停止本进程互监，防止清理过程中被其他核心进程或自身巡检拉起
        lifecycle.request_shutdown("launcher shutdown")
        try:
            supervision.stop_all()
        except Exception:
            pass
        self._stop.set()
        try:
            if self._webview_session:
                self._webview_session.stop()
        except Exception:
            pass
        # 若安装任务仍在运行，先结束所有 PackageManager 子进程
        try:
            for proc in list(self._pm_procs.values()):
                if proc is not None and proc.poll() is None:
                    process.kill_pid(proc.pid)
        except Exception:
            pass
        # 先结束已安装应用（如易点名），避免其在服务退出过程中自动重连并重新拉起服务
        try:
            killed = process.kill_processes_in_dir(paths.apps_dir())
            if killed:
                log.info("已结束 %s 个已安装应用进程", killed)
        except Exception:
            log.exception("结束已安装应用进程失败")
        # 关闭 Webview：先优雅通知，超时后兜底结束
        try:
            info = paths.read_runtime("webview")
            if info:
                try:
                    ipc.hello_call(
                        info["port"],
                        {"role": "admin", "token": info.get("admin_token", "")},
                        "shutdown",
                        {},
                        timeout=3.0,
                    )
                except Exception:
                    pass
                self._ensure_pid_dead(info.get("pid"), wait_timeout=3.0)
        except Exception:
            pass
        # 让托盘服务退出
        try:
            info = paths.read_runtime("widgets")
            if info:
                try:
                    ipc.rpc_call(info["port"], "quit", {}, timeout=2.0)
                except Exception:
                    pass
                self._ensure_pid_dead(info.get("pid"), wait_timeout=3.0)
        except Exception:
            pass
        # 通知提权助手退出（若在运行）；失败时由助手自身的 Launcher 存活巡检兜底退出
        try:
            rt = administrator.info()
            if rt:
                try:
                    administrator.call("shutdown", {}, timeout=2.0, runtime=rt)
                except Exception:
                    pass
                self._ensure_pid_dead(rt.get("pid"), wait_timeout=3.0)
        except Exception:
            pass
        # 本地数据核（EasyCore 子进程）直接结束
        try:
            info = paths.read_runtime("localdata")
            if info:
                self._ensure_pid_dead(info.get("pid"))
        except Exception:
            pass
        # EasyCore 直接结束
        try:
            info = paths.read_runtime("easycore")
            if info:
                self._ensure_pid_dead(info.get("pid"))
        except Exception:
            pass
        # 兜底扫尾：退出过程中可能仍有并发拉起的核心服务（如刚启动尚未写入运行时的 Webview）
        sweep_deadline = time.time() + 3.0
        while time.time() < sweep_deadline:
            remaining = False
            for name in ("webview", "widgets", "localdata", "easycore"):
                try:
                    info = paths.read_runtime(name)
                except Exception:
                    info = None
                if not info:
                    continue
                try:
                    pid = int(info.get("pid") or 0)
                except Exception:
                    pid = 0
                if pid > 0 and pid != os.getpid() and process.pid_alive(pid):
                    remaining = True
                    self._ensure_pid_dead(pid)
            if not remaining:
                break
            time.sleep(0.2)
        try:
            if self._ipc_server:
                self._ipc_server.shutdown()
        except Exception:
            pass
        time.sleep(0.2)
        for _ in range(6):
            remaining = []
            targets = [
                paths.runtime_file(name)
                for name in ("launcher", "easycore", "localdata", "widgets", "webview", "administrator_tool")
            ]
            try:
                targets.extend(paths.runtime_dir().glob("backend_*.json"))
            except Exception:
                pass
            for target in targets:
                try:
                    target.unlink(missing_ok=True)
                except Exception:
                    remaining.append(target)
            if not remaining:
                break
            time.sleep(0.1)
        # 所有核心进程已结束，清理退出意图，避免影响用户下一次启动
        lifecycle.clear_shutdown()
        os._exit(0)

    def wait(self):
        # 主线程必须存活到 _shutdown 完成（_shutdown 末尾通过 os._exit 退出进程）；
        # 不能复用 self._stop，否则 IPC 触发退出时主线程提前返回会中断清理流程。
        while True:
            time.sleep(0.5)
