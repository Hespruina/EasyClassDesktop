"""EasyClassWebview 核心：WebView2 多窗口持有、IPC、持久化重放与能力桥接。"""
import json
import logging
import os
import secrets
import socket
import socketserver
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import webview

from easyclass_sdk import easycore, ipc, paths, widgets

log = logging.getLogger("webview_service")

BRIDGE_JS = """
(function(){
  try {
    if (!window.pywebview || !window.pywebview.api) { return false; }
    if (!window.easyclass) {
      window.easyclass = {
        call: function(method, params){ return window.pywebview.api.ec_call(method, params || {}); },
        ready: true,
        tool: %s,
        windowId: %s
      };
      try { window.dispatchEvent(new CustomEvent('easyclassready', {detail: {tool: %s, windowId: %s}})); } catch(e) {}
    }
    return true;
  } catch(e) { return false; }
})()
"""


def _encode(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def _login_started_on_backup(backup) -> bool:
    if not backup or not backup.netloc:
        return False
    target_netloc = backup.netloc.lower()
    try:
        data = paths.read_json(paths.runtime_dir() / "cloud_login_base.json", None)
        if isinstance(data, dict) and data.get("base"):
            base = str(data["base"]).rstrip("/")
            if urlsplit(base).netloc.lower() == target_netloc:
                return True
            return False
    except Exception:
        pass
    try:
        from easyclass_sdk import cloud

        active = cloud.active_base()
        if active:
            return urlsplit(active.rstrip("/")).netloc.lower() == target_netloc
    except Exception:
        pass
    return False


def rewrite_cloud_login_navigation(url: str):
    """登录流程导航地址改写：
    1. SSO 授权 URL 内的 redirect_uri 强制指向主地址（SSO 只认主域名）；
    2. 若本次登录入口走备用地址，SSO 登录成功后回跳主地址 /callback 时改写为备用 CF 域名，
       绕过可能不可用、超时的主地址。
    """
    if not url:
        return url
    bases = paths.cloud_bases()
    if not bases:
        return url
    try:
        primary = urlsplit(bases[0].rstrip("/"))
        backup = urlsplit(bases[1].rstrip("/")) if len(bases) > 1 else None
        parsed = urlsplit(url)
    except Exception:
        return url
    if not parsed.scheme or not parsed.netloc:
        return url

    # 1) SSO 授权 URL 中的 redirect_uri 参数改为主地址
    if parsed.query:
        params = parse_qsl(parsed.query, keep_blank_values=True)
        changed = False
        new_params = []
        for key, value in params:
            if key == "redirect_uri" and value:
                try:
                    target = urlsplit(value)
                except Exception:
                    target = None
                if target and target.netloc and target.netloc.lower() in (
                    primary.netloc.lower(),
                    backup.netloc.lower() if backup else primary.netloc.lower(),
                ):
                    fixed = urlunsplit(
                        (primary.scheme, primary.netloc, target.path, target.query, target.fragment)
                    )
                    if fixed != value:
                        value = fixed
                        changed = True
            new_params.append((key, value))
        if changed:
            query = urlencode(new_params)
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, parsed.fragment))

    # 2) 登录入口走备用地址时，SSO 登录成功后回跳主地址 callback 改写为备用地址
    if backup and backup.netloc and parsed.hostname:
        primary_prefix = primary.path.rstrip("/")
        callback_path = f"{primary_prefix}/callback"
        if (
            parsed.netloc.lower() == primary.netloc.lower()
            and parsed.path.rstrip("/") == callback_path
            and _login_started_on_backup(backup)
        ):
            backup_prefix = backup.path.rstrip("/")
            rest = parsed.path[len(primary_prefix):] if primary_prefix and parsed.path.startswith(primary_prefix) else parsed.path
            new_path = backup_prefix + rest
            return urlunsplit((backup.scheme or parsed.scheme, backup.netloc, new_path, parsed.query, parsed.fragment))
    return url


def install_cloud_login_navigation_rewrite():
    """包装 pywebview EdgeChromium 的 NavigationStarting 事件，实现登录导航地址改写。"""
    if os.name != "nt":
        return
    try:
        from webview.platforms import edgechromium
    except Exception as exc:  # noqa: BLE001
        log.warning("加载 pywebview EdgeChromium 后端失败，跳过登录地址改写: %s", exc)
        return
    cls = getattr(edgechromium, "EdgeChrome", None)
    if cls is None or getattr(cls, "_easyclass_login_rewrite", False):
        return
    original = cls.on_navigation_start

    def _on_navigation_start(self, sender, args):
        try:
            try:
                old_url = str(args.Uri)
            except Exception:
                old_url = str(args.get_Uri())
            new_url = rewrite_cloud_login_navigation(old_url)
            if new_url and new_url != old_url:
                try:
                    args.Cancel = True
                except Exception:
                    args.set_Cancel(True)
                log.info("登录导航地址改写：%s -> %s", old_url, new_url)
                sender.CoreWebView2.Navigate(new_url)
                return
        except Exception:
            log.exception("登录导航地址改写失败")
        return original(self, sender, args)

    cls.on_navigation_start = _on_navigation_start

    original_request = getattr(cls, "on_web_resource_request", None)

    def _on_web_resource_request(self, sender, args):
        try:
            request = getattr(args, "Request", None)
            if request is not None:
                old_uri = str(request.Uri)
                new_uri = rewrite_cloud_login_navigation(old_uri)
                if new_uri and new_uri != old_uri:
                    log.info("登录资源请求地址改写：%s -> %s", old_uri, new_uri)
                    try:
                        request.Uri = new_uri
                    except Exception:
                        request.set_Uri(new_uri)
        except Exception:
            log.exception("登录资源请求地址改写失败")
        if original_request is not None:
            return original_request(self, sender, args)

    if original_request is not None:
        cls.on_web_resource_request = _on_web_resource_request
    cls._easyclass_login_rewrite = True


class ManagedWindow:
    def __init__(self, tool_id, window_id, descriptor, window):
        self.tool_id = tool_id
        self.window_id = window_id
        self.descriptor = descriptor
        self.window = window
        self.last_used = time.time()
        self.created_at = time.time()


class ToolConnection:
    def __init__(self, sock, rfile, wfile, service):
        self.sock = sock
        self.rfile = rfile
        self.wfile = wfile
        self.service = service
        self.role = None
        self.tool_id = None
        self._send_lock = threading.Lock()
        self.alive = True
        self.superseded = False

    def send(self, obj):
        if not self.alive:
            return False
        try:
            data = _encode(obj)
            with self._send_lock:
                self.wfile.write(data)
                self.wfile.flush()
            return True
        except Exception:
            self.alive = False
            return False

    def send_event(self, event, data=None):
        return self.send({"event": event, "data": data or {}})

    def close(self):
        self.alive = False
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    def mark_superseded(self):
        self.superseded = True
        self.close()


class WindowBridge:
    """注入到前端 window.pywebview.api 的对象；只暴露 ec_call 一个方法。"""

    def __init__(self, service, tool_id, window_id, capabilities):
        self._service = service
        self._tool_id = tool_id
        self._window_id = window_id
        self._capabilities = set(capabilities or [])

    def ec_call(self, method, params):
        return self._service.capability_call(self._tool_id, self._window_id, self._capabilities, method, params)


class WebviewService:
    def __init__(self, max_instances: int = 4):
        self.max_instances = max(1, int(max_instances))
        self.admin_token = secrets.token_urlsafe(24)
        self._lock = threading.RLock()
        self._create_lock = threading.Lock()
        self._sessions = {}  # token -> {"tool_id", "pid", "created_at"}
        self._windows = {}  # tool_id -> {window_id: ManagedWindow}
        self._conns = {}  # tool_id -> ToolConnection
        self._persist_path = paths.runtime_dir() / "webview_windows.json"
        self._persisted = self._load_persisted()
        self._server = None
        self.port = 0

    # ---------- 持久化 ----------
    def _load_persisted(self):
        data = paths.read_json(self._persist_path, {})
        if not isinstance(data, dict):
            return {}
        out = {}
        for tool_id, windows in data.items():
            if isinstance(windows, dict):
                out[tool_id] = {k: v for k, v in windows.items() if isinstance(v, dict)}
        return out

    def _persist_locked(self):
        try:
            paths.write_json_atomic(self._persist_path, self._persisted)
        except Exception:
            log.exception("持久化窗口描述失败")

    def _remember_descriptor(self, tool_id, descriptor):
        with self._lock:
            self._persisted.setdefault(tool_id, {})[descriptor["window_id"]] = dict(descriptor)
            self._persist_locked()

    def _forget_descriptor(self, tool_id, window_id):
        with self._lock:
            bucket = self._persisted.get(tool_id)
            if bucket and window_id in bucket:
                bucket.pop(window_id, None)
                if not bucket:
                    self._persisted.pop(tool_id, None)
                self._persist_locked()

    # ---------- 会话 ----------
    def create_session(self, tool_id, pid=0):
        token = secrets.token_urlsafe(24)
        with self._lock:
            self._sessions[token] = {"tool_id": tool_id, "pid": int(pid or 0), "created_at": time.time()}
        return {"token": token, "tool_id": tool_id}

    def revoke_session(self, token=None, tool_id=None):
        targets = []
        with self._lock:
            for t, info in list(self._sessions.items()):
                if (token and t == token) or (tool_id and info["tool_id"] == tool_id):
                    targets.append((t, info["tool_id"]))
                    self._sessions.pop(t, None)
        for _, tid in targets:
            conn = self._conns.get(tid)
            if conn:
                conn.send_event("session.revoked", {})
                conn.close()

    # ---------- 窗口管理 ----------
    def _count_windows_locked(self):
        return sum(len(v) for v in self._windows.values())

    def _find_lru_locked(self):
        candidate = None
        for windows in self._windows.values():
            for entry in windows.values():
                if candidate is None or entry.last_used < candidate.last_used:
                    candidate = entry
        return candidate

    def create_window(self, tool_id, desc):
        window_id = str(desc.get("window_id") or "")
        if not window_id:
            raise ipc.IpcError("缺少 window_id")
        url = str(desc.get("url") or "")
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ipc.IpcError("仅允许 http/https URL")
        descriptor = {
            "window_id": window_id,
            "url": url,
            "title": str(desc.get("title") or "EasyClass"),
            "width": max(300, min(4000, int(desc.get("width") or 1000))),
            "height": max(200, min(3000, int(desc.get("height") or 700))),
            "capabilities": [str(c) for c in (desc.get("capabilities") or [])],
        }
        for key in ("x", "y", "min_width", "min_height", "resizable", "maximized", "on_top"):
            if key in desc and desc[key] is not None:
                descriptor[key] = desc[key]

        with self._lock:
            existing = self._windows.get(tool_id, {}).get(window_id)
            if existing:
                existing.last_used = time.time()
                existing.descriptor = descriptor
                self._remember_descriptor(tool_id, descriptor)
                return {"window_id": window_id, "existed": True}

        with self._create_lock:
            while True:
                lru = None
                with self._lock:
                    existing = self._windows.get(tool_id, {}).get(window_id)
                    if existing:
                        existing.last_used = time.time()
                        return {"window_id": window_id, "existed": True}
                    if self._count_windows_locked() >= self.max_instances:
                        lru = self._find_lru_locked()
                if lru is None:
                    break
                log.info(
                    "WebView2 实例达到上限 %s，LRU 销毁窗口 %s/%s",
                    self.max_instances,
                    lru.tool_id,
                    lru.window_id,
                )
                # 注意：销毁必须在锁外执行，销毁会同步回调 GUI 线程的 closed 事件
                self._destroy_window(lru.tool_id, lru.window_id, reason="lru", notify=True)

            capabilities = descriptor.get("capabilities") or []
            bridge = WindowBridge(self, tool_id, window_id, capabilities)
            options = {
                "title": descriptor["title"],
                "url": descriptor["url"],
                "width": descriptor["width"],
                "height": descriptor["height"],
                "js_api": bridge,
                "min_size": (int(descriptor.get("min_width") or 400), int(descriptor.get("min_height") or 300)),
                "resizable": bool(descriptor.get("resizable", True)),
                "maximized": bool(descriptor.get("maximized", False)),
                "on_top": bool(descriptor.get("on_top", False)),
                "background_color": "#0f1419",
                "text_select": True,
                "focus": True,
                "hidden": False,
            }
            if descriptor.get("x") is not None and descriptor.get("y") is not None:
                options["x"] = int(descriptor["x"])
                options["y"] = int(descriptor["y"])
            try:
                win = webview.create_window(**options)
            except Exception as exc:  # noqa: BLE001
                log.exception("创建 WebView2 窗口失败")
                raise ipc.IpcError(f"创建窗口失败: {exc}")
            if win is None:
                raise ipc.IpcError("窗口创建被取消")

            entry = ManagedWindow(tool_id, window_id, descriptor, win)
            with self._lock:
                self._windows.setdefault(tool_id, {})[window_id] = entry
                self._remember_descriptor(tool_id, descriptor)

            def _on_closed():
                self._on_window_closed(tool_id, window_id, win)

            def _on_loaded():
                self._inject_bridge(tool_id, window_id, win)

            try:
                win.events.closed += _on_closed
                win.events.loaded += _on_loaded
            except Exception:
                log.exception("绑定窗口事件失败")
            log.info("已创建窗口 %s/%s -> %s", tool_id, window_id, descriptor["url"])
        return {"window_id": window_id, "existed": False}

    def _inject_bridge(self, tool_id, window_id, win):
        with self._lock:
            entry = self._windows.get(tool_id, {}).get(window_id)
            if not entry or entry.window is not win:
                return
        script = BRIDGE_JS % (
            json.dumps(tool_id),
            json.dumps(window_id),
            json.dumps(tool_id),
            json.dumps(window_id),
        )
        try:
            win.evaluate_js(script)
        except Exception:
            log.exception("注入 easyclass 桥接失败")

    def _destroy_window(self, tool_id, window_id, reason="closed", notify=True):
        with self._lock:
            entry = self._windows.get(tool_id, {}).pop(window_id, None)
            if not entry:
                return False
            conn = self._conns.get(tool_id)
        self._forget_descriptor(tool_id, window_id)
        try:
            entry.window.destroy()
        except Exception:
            log.exception("销毁窗口异常: %s/%s", tool_id, window_id)
        if notify and conn:
            if reason == "lru":
                conn.send_event("window.evicted", {"window_id": window_id, "reason": reason})
            else:
                conn.send_event("window.closed", {"window_id": window_id, "reason": reason})
        return True

    def _on_window_closed(self, tool_id, window_id, win):
        """用户点击关闭后的回调。"""
        with self._lock:
            entry = self._windows.get(tool_id, {}).get(window_id)
            if not entry or entry.window is not win:
                return
            self._windows[tool_id].pop(window_id, None)
            if not self._windows[tool_id]:
                self._windows.pop(tool_id, None)
            conn = self._conns.get(tool_id)
        self._forget_descriptor(tool_id, window_id)
        log.info("窗口已关闭 %s/%s", tool_id, window_id)
        if conn and conn.alive:
            conn.send_event("window.closed", {"window_id": window_id, "reason": "user"})

    def _touch_window(self, tool_id, window_id):
        with self._lock:
            entry = self._windows.get(tool_id, {}).get(window_id)
            if entry:
                entry.last_used = time.time()
            return entry

    def focus_window(self, tool_id, window_id):
        entry = self._touch_window(tool_id, window_id)
        if not entry:
            raise ipc.IpcError("窗口不存在")
        try:
            entry.window.restore()
        except Exception:
            pass
        try:
            entry.window.show()
        except Exception:
            pass
        return {"window_id": window_id, "focused": True}

    def window_control(self, tool_id, window_id, action):
        entry = self._touch_window(tool_id, window_id)
        if not entry:
            raise ipc.IpcError("窗口不存在")
        win = entry.window
        if action == "minimize":
            win.minimize()
        elif action == "maximize":
            win.maximize()
        elif action == "restore":
            win.restore()
        elif action == "focus":
            try:
                win.restore()
            except Exception:
                pass
            win.show()
        elif action == "close":
            self._destroy_window(tool_id, window_id, reason="api", notify=True)
        else:
            raise ipc.IpcError(f"未知窗口操作: {action}")
        return {"window_id": window_id, "action": action}

    def close_tool_windows(self, tool_id, notify=False):
        with self._lock:
            window_ids = list(self._windows.get(tool_id, {}).keys())
        for window_id in window_ids:
            self._destroy_window(tool_id, window_id, reason="disconnected", notify=notify)
        with self._lock:
            self._windows.pop(tool_id, None)
            self._persisted.pop(tool_id, None)
            self._persist_locked()

    # ---------- 工具连接生命周期 ----------
    def attach_tool_conn(self, conn, tool_id, restore=True):
        old = None
        with self._lock:
            old = self._conns.get(tool_id)
            self._conns[tool_id] = conn
            conn.tool_id = tool_id
            descriptors = []
            if restore:
                bucket = self._persisted.get(tool_id) or {}
                descriptors = [dict(v) for v in bucket.values()]
        if old is not None and old is not conn:
            log.info("工具 %s 新连接替换旧连接", tool_id)
            old.mark_superseded()
        for desc in descriptors:
            try:
                self.create_window(tool_id, desc)
                log.info("已重放窗口描述 %s/%s", tool_id, desc.get("window_id"))
            except Exception:
                log.exception("重放窗口描述失败: %s/%s", tool_id, desc.get("window_id"))

    def detach_tool_conn(self, conn, tool_id):
        with self._lock:
            if self._conns.get(tool_id) is not conn:
                return
            self._conns.pop(tool_id, None)
        if conn.superseded:
            return
        log.info("工具 %s 断开连接，清理其窗口", tool_id)
        self.close_tool_windows(tool_id, notify=False)

    # ---------- 能力桥 ----------
    def capability_call(self, tool_id, window_id, capabilities, method, params):
        try:
            method = str(method or "")
            params = params if isinstance(params, dict) else {}
            if method == "ping":
                return {"ok": True, "tool": tool_id, "window_id": window_id}
            if method == "notify":
                if "notify" not in capabilities:
                    return {"ok": False, "error": "未声明能力: notify"}
                widgets.notify(str(params.get("title") or "EasyClass"), str(params.get("message") or ""))
                return {"ok": True}
            if method == "openFile":
                if "fileDialog" not in capabilities:
                    return {"ok": False, "error": "未声明能力: fileDialog"}
                path = widgets.open_file(
                    str(params.get("title") or "选择文件"),
                    str(params.get("directory") or ""),
                    str(params.get("filters") or ""),
                )
                return {"ok": True, "path": path}
            if method == "getUserInfo":
                if "account" not in capabilities:
                    return {"ok": False, "error": "未声明能力: account"}
                easycore.ensure()
                return {"ok": True, "user": easycore.get_user_info()}
            if method.startswith("window."):
                if "window" not in capabilities:
                    return {"ok": False, "error": "未声明能力: window"}
                action = method.split(".", 1)[1]
                self.window_control(tool_id, window_id, action)
                return {"ok": True}
            return {"ok": False, "error": f"未知方法: {method}"}
        except Exception as exc:  # noqa: BLE001
            log.exception("原生能力调用失败: %s", method)
            return {"ok": False, "error": str(exc)}

    # ---------- 请求分发 ----------
    def handle_tool_request(self, conn, method, params):
        tool_id = conn.tool_id
        params = params or {}
        if method == "window.create":
            return self.create_window(tool_id, params)
        if method == "window.close":
            window_id = str(params.get("window_id") or "")
            ok = self._destroy_window(tool_id, window_id, reason="tool", notify=True)
            return {"window_id": window_id, "closed": ok}
        if method == "window.focus":
            return self.focus_window(tool_id, str(params.get("window_id") or ""))
        if method == "window.list":
            with self._lock:
                items = list(self._windows.get(tool_id, {}).values())
            return [
                {"window_id": w.window_id, "url": w.descriptor["url"], "title": w.descriptor["title"]}
                for w in items
            ]
        if method == "window.get_bounds":
            entry = self._touch_window(tool_id, str(params.get("window_id") or ""))
            if not entry:
                raise ipc.IpcError("窗口不存在")
            win = entry.window
            out = {"window_id": entry.window_id}
            for attr in ("x", "y", "width", "height"):
                try:
                    out[attr] = getattr(win, attr)
                except Exception:
                    out[attr] = None
            return out
        if method == "window.set_bounds":
            entry = self._touch_window(tool_id, str(params.get("window_id") or ""))
            if not entry:
                raise ipc.IpcError("窗口不存在")
            win = entry.window
            for attr in ("x", "y", "width", "height"):
                if params.get(attr) is not None:
                    try:
                        setattr(win, attr, int(params[attr]))
                    except Exception:
                        pass
            return {"window_id": entry.window_id}
        if method == "ping":
            return {"ok": True, "tool_id": tool_id, "windows": len(self._windows.get(tool_id, {}))}
        raise ipc.IpcError(f"未知方法: {method}")

    def handle_admin_request(self, method, params):
        params = params or {}
        if method == "session.create":
            return self.create_session(str(params.get("tool_id") or "unknown"), params.get("pid") or 0)
        if method == "session.revoke":
            self.revoke_session(params.get("token"), params.get("tool_id"))
            return {"ok": True}
        if method == "stats":
            with self._lock:
                windows = [
                    {
                        "tool_id": e.tool_id,
                        "window_id": e.window_id,
                        "url": e.descriptor["url"],
                        "last_used": e.last_used,
                    }
                    for bucket in self._windows.values()
                    for e in bucket.values()
                ]
                session_count = len(self._sessions)
                persisted = {k: list(v.keys()) for k, v in self._persisted.items()}
            return {
                "pid": os.getpid(),
                "port": self.port,
                "max_instances": self.max_instances,
                "windows": windows,
                "sessions": session_count,
                "persisted": persisted,
            }
        if method == "config.set_max":
            with self._lock:
                self.max_instances = max(1, int(params.get("max_instances") or self.max_instances))
            return {"max_instances": self.max_instances}
        if method == "shutdown":
            threading.Thread(target=self._delayed_exit, daemon=True).start()
            return {"ok": True, "message": "EasyClassWebview 即将退出"}
        raise ipc.IpcError(f"未知管理方法: {method}")

    def _delayed_exit(self):
        time.sleep(0.35)
        try:
            self.close_all()
        except Exception:
            pass
        try:
            paths.runtime_file("webview").unlink(missing_ok=True)
        except Exception:
            pass
        os._exit(0)

    def close_all(self):
        with self._lock:
            pairs = [(tid, wid) for tid, bucket in self._windows.items() for wid in list(bucket.keys())]
        for tid, wid in pairs:
            self._destroy_window(tid, wid, reason="shutdown", notify=False)

    # ---------- TCP 服务 ----------
    def start_ipc_server(self):
        service = self

        class _Server(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True

        class _Handler(socketserver.StreamRequestHandler):
            disable_nagle_algorithm = True

            def handle(self):
                conn = ToolConnection(self.request, self.rfile, self.wfile, service)
                try:
                    for raw in self.rfile:
                        if not raw.strip():
                            continue
                        rid = None
                        try:
                            req = json.loads(raw.decode("utf-8"))
                            rid = req.get("id")
                            method = str(req.get("method") or "")
                            params = req.get("params") or {}
                            if method == "ping":
                                conn.send(
                                    {
                                        "id": rid,
                                        "ok": True,
                                        "result": {"ok": True, "service": "webview", "pid": os.getpid()},
                                    }
                                )
                                continue
                            if method == "hello":
                                result = self._do_hello(conn, params)
                                if result is not None:
                                    conn.send({"id": rid, "ok": True, "result": result})
                                continue
                            if conn.role == "admin":
                                result = service.handle_admin_request(method, params)
                            elif conn.role == "tool":
                                result = service.handle_tool_request(conn, method, params)
                            else:
                                raise ipc.IpcError("未认证")
                            conn.send({"id": rid, "ok": True, "result": result})
                        except ipc.IpcError as exc:
                            conn.send({"id": rid, "ok": False, "error": str(exc)})
                        except Exception as exc:  # noqa: BLE001
                            log.exception("处理 IPC 请求失败")
                            conn.send({"id": rid, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
                except Exception:
                    pass
                finally:
                    conn.alive = False
                    if conn.role == "tool" and conn.tool_id:
                        service.detach_tool_conn(conn, conn.tool_id)
                    try:
                        self.request.close()
                    except Exception:
                        pass

            def _do_hello(self, conn, params):
                role = str(params.get("role") or "")
                token = str(params.get("token") or "")
                if role == "admin":
                    if not secrets.compare_digest(token, service.admin_token):
                        raise ipc.IpcError("管理员令牌无效")
                    conn.role = "admin"
                    return {"role": "admin", "pid": os.getpid(), "max_instances": service.max_instances}
                if role == "tool":
                    with service._lock:
                        info = service._sessions.get(token)
                    if not info:
                        raise ipc.IpcError("工具会话令牌无效或已过期")
                    tool_id = str(params.get("tool_id") or info["tool_id"])
                    if tool_id != info["tool_id"]:
                        raise ipc.IpcError("工具标识与会话令牌不匹配")
                    conn.role = "tool"
                    conn.tool_id = tool_id
                    # hello 响应先单独发出（外层收到 None 不再重复发送），
                    # 随后立即按持久化描述重放窗口。
                    conn.send({"id": "hello", "ok": True, "result": {"role": "tool", "tool_id": tool_id}})
                    service.attach_tool_conn(conn, tool_id, restore=bool(params.get("restore", True)))
                    return None
                raise ipc.IpcError("未知角色")

        self._server = _Server(("127.0.0.1", 0), _Handler)
        self.port = int(self._server.server_address[1])
        paths.write_runtime(
            "webview",
            {
                "pid": os.getpid(),
                "port": self.port,
                "admin_token": self.admin_token,
                "started_at": time.time(),
                "max_instances": self.max_instances,
            },
        )
        log.info("EasyClassWebview IPC 监听 127.0.0.1:%s（实例上限 %s）", self.port, self.max_instances)
        self._server.serve_forever()

    def start_and_wait(self):
        try:
            self.start_ipc_server()
        except Exception:
            log.exception("Webview IPC 服务异常退出")


def run_webview_service(max_instances: int = 4):
    service = WebviewService(max_instances=max_instances)
    # 隐藏 master 窗口用于启动 WebView2 消息循环，保证全部子窗口关闭后服务仍常驻
    webview.create_window(
        "EasyClassWebview",
        html="<html><body style='background:#0f1419'></body></html>",
        hidden=True,
        width=1,
        height=1,
        background_color="#0f1419",
    )
    storage = paths.app_data_dir() / "webview_profile"
    storage.mkdir(parents=True, exist_ok=True)
    install_cloud_login_navigation_rewrite()
    webview.start(
        func=service.start_and_wait,
        gui="edgechromium",
        debug=False,
        private_mode=False,
        storage_path=str(storage),
    )
