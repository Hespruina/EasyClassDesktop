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

LOGIN_WINDOW_ID = "account_login"
LOGIN_WINDOW_TITLE = "账号登录页"
ACCOUNT_MODAL_WINDOW_ID = "account_modal"
LOCAL_LISTS_WINDOW_ID = "local_lists"
PREFIXES_MODAL_WINDOW_ID = "prefixes_modal"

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
    2. SSO 登录成功后浏览器回跳主地址 /easycore/callback?... 时，拦截并把域名
       easyclass.zhrhello.top 改写为备用 CF 域名 easyclass-cf.zhrhello.top
       （保留路径与全部查询参数 code/state/session_state/iss 等），
       避免部分环境主站超时/无法访问导致登录卡住。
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

    # 2) SSO 登录成功后回跳主地址 /easycore/callback?... 时，一律拦截并改写为备用 CF 域名，
    #    保留完整路径与查询参数（state、session_state、iss、code…）。
    #    这样部分环境无法访问/主站超时时仍可在 easyclass-cf 完成登录。
    if backup and backup.netloc and backup.netloc.lower() != primary.netloc.lower() and parsed.hostname:
        primary_prefix = primary.path.rstrip("/")  # 形如 /easycore
        callback_path = f"{primary_prefix}/callback"
        current_path = (parsed.path or "").rstrip("/") or "/"
        if parsed.netloc.lower() == primary.netloc.lower() and current_path == callback_path:
            backup_prefix = backup.path.rstrip("/")
            rest = parsed.path[len(primary_prefix):] if primary_prefix and parsed.path.startswith(primary_prefix) else parsed.path
            new_path = backup_prefix + rest
            return urlunsplit((backup.scheme or parsed.scheme, backup.netloc, new_path, parsed.query, parsed.fragment))
    return url


def _is_sso_login_url(url: str) -> bool:
    """判断是否为 SSO 授权登录页地址（如 Keycloak 的 openid-connect/auth）。"""
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except Exception:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    if not host or host in ("127.0.0.1", "localhost", "::1"):
        return False
    try:
        for base in paths.cloud_bases():
            if (urlsplit(base).hostname or "").lower() == host:
                return False
    except Exception:
        pass
    path = (parsed.path or "").lower()
    if "/protocol/openid-connect/auth" in path:
        return True
    if "/realms/" in path and path.endswith("/auth"):
        return True
    return False


def _is_local_final_url(url: str) -> bool:
    """判断登录窗口是否已回跳到本机 EasyCore 的最终页面（登录完成或失败提示页）。"""
    if not url:
        return False
    try:
        parsed = urlsplit(url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost"):
        return False
    path = (parsed.path or "/").rstrip("/") or "/"
    return path in ("/", "/index.html", "/account", "/account.html", "/console")


def install_cloud_login_navigation_rewrite(service=None):
    """包装 pywebview EdgeChromium 的导航事件，实现登录地址改写与 SSO 模态登录页。"""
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
    original_completed = getattr(cls, "on_navigation_completed", None)

    def _cancel_navigation(args):
        try:
            args.Cancel = True
        except Exception:
            try:
                args.set_Cancel(True)
            except Exception:
                pass

    def _on_navigation_start(self, sender, args):
        try:
            try:
                old_url = str(args.Uri)
            except Exception:
                old_url = str(args.get_Uri())
            new_url = rewrite_cloud_login_navigation(old_url)
            win = getattr(self, "pywebview_window", None)
            window_id = getattr(win, "_ec_window_id", None)
            if (
                service is not None
                and window_id in ("easycore", ACCOUNT_MODAL_WINDOW_ID)
                and _is_sso_login_url(new_url)
            ):
                _cancel_navigation(args)
                tool_id = getattr(win, "_ec_tool_id", "")
                log.info("检测到跳转 SSO 登录页，打开账号登录页模态窗口：%s", new_url)
                threading.Thread(
                    target=service.open_login_window,
                    args=(tool_id, window_id, new_url),
                    name="sso-login-open",
                    daemon=True,
                ).start()
                return
            if new_url and new_url != old_url:
                _cancel_navigation(args)
                log.info("登录导航地址改写：%s -> %s", old_url, new_url)
                sender.CoreWebView2.Navigate(new_url)
                return
        except Exception:
            log.exception("登录导航地址改写失败")
        return original(self, sender, args)

    cls.on_navigation_start = _on_navigation_start

    def _on_navigation_completed(self, sender, args):
        result = None
        if original_completed is not None:
            try:
                result = original_completed(self, sender, args)
            except Exception:
                log.exception("窗口导航完成处理失败")
        try:
            win = getattr(self, "pywebview_window", None)
            if (
                service is not None
                and win is not None
                and getattr(win, "_ec_login_parent", None)
                and not getattr(win, "_ec_login_completed", False)
            ):
                url = str(getattr(sender, "Source", "") or "")
                if _is_local_final_url(url):
                    win._ec_login_completed = True
                    log.info("账号登录页已重定向到本机账户中心，自动关闭：%s", url)
                    threading.Thread(
                        target=service.complete_login_window,
                        args=(
                            getattr(win, "_ec_tool_id", ""),
                            getattr(win, "_ec_window_id", ""),
                            url,
                        ),
                        name="sso-login-close",
                        daemon=True,
                    ).start()
        except Exception:
            log.exception("账号登录页完成检测失败")
        return result

    if original_completed is not None:
        cls.on_navigation_completed = _on_navigation_completed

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
    def __init__(
        self,
        tool_id,
        window_id,
        descriptor,
        window,
        modal_parent=None,
        persist=True,
        modal_reload=True,
        modal_close_js=None,
    ):
        self.tool_id = tool_id
        self.window_id = window_id
        self.descriptor = descriptor
        self.window = window
        self.last_used = time.time()
        self.created_at = time.time()
        self.modal_parent = tuple(modal_parent) if modal_parent else None
        self.persist = bool(persist)
        self.modal_navigate_url = None
        self.modal_reload = bool(modal_reload)
        self.modal_close_js = modal_close_js
        self._modal_released = False
        self.maximized = bool((descriptor or {}).get("maximized", False))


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
    def __init__(self, max_instances: int = 0):
        # 0 表示不限制窗口数量
        self.max_instances = max(0, int(max_instances or 0))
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
        modal_parent = desc.get("_modal_parent")
        modal_reload = desc.get("_modal_reload", True) is not False
        modal_close_js = desc.get("_modal_close_js")
        persist = desc.get("persist", True) is not False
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
                if existing.persist:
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
                    if self.max_instances > 0 and self._count_windows_locked() >= self.max_instances:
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

            try:
                win._ec_tool_id = tool_id
                win._ec_window_id = window_id
            except Exception:
                pass
            entry = ManagedWindow(
                tool_id, window_id, descriptor, win,
                modal_parent=modal_parent, persist=persist,
                modal_reload=modal_reload, modal_close_js=modal_close_js,
            )
            if entry.modal_parent and window_id == LOGIN_WINDOW_ID:
                try:
                    win._ec_login_parent = entry.modal_parent
                except Exception:
                    pass
            with self._lock:
                self._windows.setdefault(tool_id, {})[window_id] = entry
                if persist:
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
            if entry.modal_parent:
                self._apply_modal(entry)
                try:
                    # 原生关闭按钮触发 FormClosing 时，先恢复父窗口可用状态，
                    # 否则系统会在父窗口禁用时把焦点交给其他窗口（如 Launcher）。
                    win.events.closing += lambda: self._enable_modal_parent(entry)
                except Exception:
                    log.exception("绑定模态窗口关闭事件失败")
            log.info("已创建窗口 %s/%s -> %s", tool_id, window_id, descriptor["url"])
        return {"window_id": window_id, "existed": False}

    # ---------- 模态登录窗口 ----------
    def _set_native_enabled(self, entry, enabled: bool):
        if os.name != "nt" or entry is None:
            return
        try:
            native = entry.window.native
            if native is None:
                return
            hwnd = native.Handle.ToInt32()
            import ctypes

            user32 = ctypes.windll.user32
            user32.EnableWindow.argtypes = [ctypes.c_void_p, ctypes.c_bool]
            user32.EnableWindow.restype = ctypes.c_bool
            user32.EnableWindow(ctypes.c_void_p(hwnd), bool(enabled))
        except Exception:
            log.exception("切换窗口可用状态失败: %s/%s", entry.tool_id, entry.window_id)

    def _apply_modal(self, entry):
        if not entry.modal_parent:
            return
        parent_tool, parent_wid = entry.modal_parent
        with self._lock:
            parent = self._windows.get(parent_tool, {}).get(parent_wid)
        if parent is None:
            return
        self._set_native_enabled(parent, False)
        if os.name != "nt":
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32
            p_hwnd = parent.window.native.Handle.ToInt32()
            c_hwnd = entry.window.native.Handle.ToInt32()
            if hasattr(user32, "SetWindowLongPtrW"):
                user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                user32.SetWindowLongPtrW.restype = ctypes.c_void_p
                user32.SetWindowLongPtrW(ctypes.c_void_p(c_hwnd), -8, ctypes.c_void_p(p_hwnd))
            else:
                user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
                user32.SetWindowLongW.restype = ctypes.c_void_p
                user32.SetWindowLongW(ctypes.c_void_p(c_hwnd), -8, ctypes.c_void_p(p_hwnd))
        except Exception:
            log.exception("设置模态窗口属主失败")

    def _enable_modal_parent(self, entry):
        """在模态窗口关闭前恢复父窗口的可用状态，避免焦点被系统转交给其他窗口。"""
        if entry is None or not entry.modal_parent:
            return None
        parent_tool, parent_wid = entry.modal_parent
        with self._lock:
            parent = self._windows.get(parent_tool, {}).get(parent_wid)
        if parent is not None:
            self._set_native_enabled(parent, True)
        return parent

    def _activate_native_window(self, entry):
        """将窗口提到普通窗口层级最前并激活（不改变置顶属性）。"""
        if os.name != "nt" or entry is None:
            return
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = entry.window.native.Handle.ToInt32()
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            SWP_NOSIZE = 0x0001
            SWP_NOMOVE = 0x0002
            SWP_SHOWWINDOW = 0x0040
            user32.SetWindowPos(
                ctypes.c_void_p(hwnd),
                ctypes.c_void_p(0),  # HWND_TOP
                0,
                0,
                0,
                0,
                SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW,
            )
            user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
        except Exception:
            log.exception("激活父窗口失败: %s/%s", entry.tool_id, entry.window_id)

    def _release_modal_parent(self, entry):
        if entry is None or getattr(entry, "_modal_released", False):
            return
        entry._modal_released = True
        if not entry.modal_parent:
            return
        parent_tool, parent_wid = entry.modal_parent
        with self._lock:
            parent = self._windows.get(parent_tool, {}).get(parent_wid)
        if parent is None:
            return
        self._set_native_enabled(parent, True)
        self._activate_native_window(parent)
        if entry.modal_reload:
            target = getattr(entry, "modal_navigate_url", None) or parent.descriptor.get("url")
            if not target:
                return

            def _reload_parent():
                try:
                    parent.window.load_url(target)
                except Exception:
                    log.exception("恢复父窗口页面失败: %s/%s", parent_tool, parent_wid)

            threading.Thread(target=_reload_parent, name="modal-parent-reload", daemon=True).start()
            return
        js = getattr(entry, "modal_close_js", None)
        if js:
            def _notify_parent():
                time.sleep(0.08)
                try:
                    parent.window.evaluate_js(js)
                except Exception:
                    log.exception("模态窗口关闭回调失败: %s/%s", parent_tool, parent_wid)

            threading.Thread(target=_notify_parent, name="modal-parent-callback", daemon=True).start()

    def _close_modal_children(self, tool_id, window_id):
        with self._lock:
            children = [
                (tid, wid)
                for tid, bucket in self._windows.items()
                for wid, entry in bucket.items()
                if entry.modal_parent == (tool_id, window_id)
            ]
        for tid, wid in children:
            with self._lock:
                child = self._windows.get(tid, {}).get(wid)
                if child is not None:
                    child.modal_parent = None
                    child._modal_released = True
            self._destroy_window(tid, wid, reason="parent_closed", notify=False)

    def open_login_window(self, parent_tool: str, parent_window_id: str, sso_url: str):
        with self._lock:
            existing = self._windows.get(parent_tool, {}).get(LOGIN_WINDOW_ID)
        if existing is not None:
            try:
                self.focus_window(parent_tool, LOGIN_WINDOW_ID)
            except Exception:
                pass
            return
        try:
            self.create_window(
                parent_tool,
                {
                    "window_id": LOGIN_WINDOW_ID,
                    "url": sso_url,
                    "title": LOGIN_WINDOW_TITLE,
                    "width": 520,
                    "height": 720,
                    "min_width": 420,
                    "min_height": 560,
                    "capabilities": ["window"],
                    "persist": False,
                    "on_top": True,
                    "_modal_parent": [parent_tool, parent_window_id],
                },
            )
            log.info("已打开账号登录页模态窗口 -> %s", sso_url)
        except Exception:
            log.exception("打开账号登录页模态窗口失败")
            with self._lock:
                parent = self._windows.get(parent_tool, {}).get(parent_window_id)
            if parent is not None:
                self._set_native_enabled(parent, True)
            return
        # 父窗口取消跳转后可能停留在空白/跳转页，恢复其正常页面
        with self._lock:
            parent = self._windows.get(parent_tool, {}).get(parent_window_id)
        if parent is not None:
            base_url = parent.descriptor.get("url")
            if base_url:
                def _reload_parent():
                    time.sleep(0.1)
                    try:
                        parent.window.load_url(base_url)
                    except Exception:
                        log.exception("恢复账户中心页面失败")

                threading.Thread(target=_reload_parent, name="modal-parent-restore", daemon=True).start()

    def complete_login_window(self, tool_id: str, window_id: str, final_url: str):
        with self._lock:
            entry = self._windows.get(tool_id, {}).get(window_id)
        if entry is None or not entry.modal_parent:
            return
        entry.modal_navigate_url = final_url
        self._destroy_window(tool_id, window_id, reason="login_complete", notify=False)
        log.info("账号登录页已完成登录并自动关闭：%s", final_url)

    def open_account_modal(self, parent_tool: str, parent_window_id: str):
        with self._lock:
            existing = self._windows.get(parent_tool, {}).get(ACCOUNT_MODAL_WINDOW_ID)
        if existing is not None:
            try:
                self.focus_window(parent_tool, ACCOUNT_MODAL_WINDOW_ID)
            except Exception:
                pass
            return
        info = easycore.ensure()
        url = f"http://127.0.0.1:{int(info['port'])}/account.html"
        self.create_window(
            parent_tool,
            {
                "window_id": ACCOUNT_MODAL_WINDOW_ID,
                "url": url,
                "title": "EasyClass 账户中心",
                "width": 900,
                "height": 720,
                "min_width": 700,
                "min_height": 560,
                "capabilities": ["notify", "fileDialog", "account", "window"],
                "persist": False,
                "on_top": True,
                "_modal_parent": [parent_tool, parent_window_id],
                "_modal_reload": False,
                "_modal_close_js": "window.__EASYCLASS_ACCOUNT_MODAL_CLOSED__ && window.__EASYCLASS_ACCOUNT_MODAL_CLOSED__()",
            },
        )
        log.info("已打开账户中心模态窗口 -> %s", url)

    def open_local_lists_modal(self, parent_tool: str, parent_window_id: str):
        with self._lock:
            existing = self._windows.get(parent_tool, {}).get(LOCAL_LISTS_WINDOW_ID)
        if existing is not None:
            try:
                self.focus_window(parent_tool, LOCAL_LISTS_WINDOW_ID)
            except Exception:
                pass
            return
        info = easycore.ensure()
        url = f"http://127.0.0.1:{int(info['port'])}/local-lists"
        self.create_window(
            parent_tool,
            {
                "window_id": LOCAL_LISTS_WINDOW_ID,
                "url": url,
                "title": "本地名单",
                "width": 1040,
                "height": 760,
                "min_width": 820,
                "min_height": 600,
                "capabilities": ["window", "localLists"],
                "persist": False,
                "on_top": True,
                "_modal_parent": [parent_tool, parent_window_id],
                "_modal_reload": False,
            },
        )
        log.info("已打开本地名单模态窗口 -> %s", url)

    def open_prefixes_modal(self, parent_tool: str, parent_window_id: str):
        with self._lock:
            existing = self._windows.get(parent_tool, {}).get(PREFIXES_MODAL_WINDOW_ID)
        if existing is not None:
            try:
                self.focus_window(parent_tool, PREFIXES_MODAL_WINDOW_ID)
            except Exception:
                pass
            return
        info = easycore.ensure()
        url = f"http://127.0.0.1:{int(info['port'])}/prefixes"
        self.create_window(
            parent_tool,
            {
                "window_id": PREFIXES_MODAL_WINDOW_ID,
                "url": url,
                "title": "播报前缀",
                "width": 820,
                "height": 700,
                "min_width": 640,
                "min_height": 520,
                "capabilities": ["window", "account"],
                "persist": False,
                "on_top": True,
                "_modal_parent": [parent_tool, parent_window_id],
                "_modal_reload": False,
                "_modal_close_js": "window.__EASYCLASS_PREFIXES_CHANGED__ && window.__EASYCLASS_PREFIXES_CHANGED__()",
            },
        )
        log.info("已打开播报前缀模态窗口 -> %s", url)

    def use_local_list_modal(self, tool_id: str, window_id: str, payload: dict):
        with self._lock:
            entry = self._windows.get(tool_id, {}).get(window_id)
        if entry is None or not entry.modal_parent:
            raise ipc.IpcError("当前窗口不是本地名单模态窗口")
        data_json = json.dumps(payload, ensure_ascii=False).replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
        entry.modal_reload = False
        entry.modal_close_js = (
            "window.__EASYCLASS_LOAD_LOCAL_LIST__ && "
            f"window.__EASYCLASS_LOAD_LOCAL_LIST__({data_json})"
        )

        def _close_modal():
            time.sleep(0.08)
            self._destroy_window(tool_id, window_id, reason="local_list_selected", notify=False)

        threading.Thread(target=_close_modal, name="local-list-use-close", daemon=True).start()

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
        # 模态窗口销毁前先恢复父窗口可用，避免关闭瞬间系统把焦点交给 Launcher 等窗口
        if entry.modal_parent:
            self._enable_modal_parent(entry)
        try:
            entry.window.destroy()
        except Exception:
            log.exception("销毁窗口异常: %s/%s", tool_id, window_id)
        self._release_modal_parent(entry)
        self._close_modal_children(tool_id, window_id)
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
        self._release_modal_parent(entry)
        self._close_modal_children(tool_id, window_id)
        log.info("窗口已关闭 %s/%s", tool_id, window_id)
        if conn and conn.alive:
            conn.send_event("window.closed", {"window_id": window_id, "reason": "user"})

    def _touch_window(self, tool_id, window_id):
        with self._lock:
            entry = self._windows.get(tool_id, {}).get(window_id)
            if entry:
                entry.last_used = time.time()
            return entry

    @staticmethod
    def _window_is_maximized(entry) -> bool:
        """判断窗口当前是否处于最大化状态（Windows 下查询原生窗口，失败时回退记录值）。"""
        if entry is None:
            return False
        try:
            if os.name == "nt":
                native = getattr(entry.window, "native", None)
                if native is not None:
                    import ctypes

                    hwnd = native.Handle.ToInt32()
                    user32 = ctypes.windll.user32
                    if user32.IsZoomed(hwnd):
                        return True
                    if user32.IsIconic(hwnd) and getattr(entry, "maximized", False):
                        return True
                    return False
        except Exception:
            pass
        return bool(getattr(entry, "maximized", False))

    def focus_window(self, tool_id, window_id):
        entry = self._touch_window(tool_id, window_id)
        if not entry:
            raise ipc.IpcError("窗口不存在")
        # restore() 会把最大化的窗口降为普通窗口；聚焦前记录最大化状态，恢复后补回最大化
        was_maximized = self._window_is_maximized(entry)
        try:
            entry.window.restore()
        except Exception:
            pass
        if was_maximized:
            try:
                entry.window.maximize()
            except Exception:
                pass
            entry.maximized = True
        else:
            entry.maximized = False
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
            entry.maximized = True
        elif action == "restore":
            win.restore()
            entry.maximized = False
        elif action == "focus":
            return self.focus_window(tool_id, window_id)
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
            if method == "openAccount":
                if "account" not in capabilities:
                    return {"ok": False, "error": "未声明能力: account"}
                self.open_account_modal(tool_id, window_id)
                return {"ok": True}
            if method == "openLocalLists":
                if "localLists" not in capabilities and "account" not in capabilities:
                    return {"ok": False, "error": "未声明能力: localLists"}
                self.open_local_lists_modal(tool_id, window_id)
                return {"ok": True}
            if method == "openConsole":
                if "account" not in capabilities and "window" not in capabilities:
                    return {"ok": False, "error": "未声明能力: account"}
                from easyclass_sdk import launcher

                tab = str(params.get("tab") or "").strip().lower()
                launcher.open_console(tab)
                return {"ok": True}
            if method == "openPrefixes":
                if "account" not in capabilities and "localLists" not in capabilities:
                    return {"ok": False, "error": "未声明能力: account"}
                self.open_prefixes_modal(tool_id, window_id)
                return {"ok": True}
            if method == "useLocalList":
                if "localLists" not in capabilities:
                    return {"ok": False, "error": "未声明能力: localLists"}
                payload = params.get("list")
                if not isinstance(payload, dict):
                    return {"ok": False, "error": "缺少名单数据"}
                self.use_local_list_modal(tool_id, window_id, payload)
                return {"ok": True}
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
                self.max_instances = max(0, int(params.get("max_instances") or 0))
            return {"max_instances": self.max_instances}
        if method == "window.hwnd":
            tool_id = str(params.get("tool_id") or "")
            window_id = str(params.get("window_id") or "main")
            with self._lock:
                entry = self._windows.get(tool_id, {}).get(window_id)
            if entry is None:
                return {"hwnd": 0, "exists": False}
            try:
                native = entry.window.native
                hwnd = int(native.Handle.ToInt64()) if native is not None else 0
            except Exception:
                hwnd = 0
            return {"hwnd": hwnd, "exists": bool(hwnd)}
        if method == "window.focus_tool":
            tool_id = str(params.get("tool_id") or "")
            window_id = str(params.get("window_id") or "main")
            with self._lock:
                exists = window_id in self._windows.get(tool_id, {})
            if not exists:
                return {"focused": False}
            self.focus_window(tool_id, window_id)
            return {"focused": True}
        if method == "tool.close_windows":
            tool_id = str(params.get("tool_id") or "")
            if not tool_id:
                raise ipc.IpcError("缺少 tool_id")
            self.close_tool_windows(tool_id, notify=False)
            return {"ok": True}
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
        limit_text = "不限制" if self.max_instances <= 0 else self.max_instances
        log.info("EasyClassWebview IPC 监听 127.0.0.1:%s（窗口数量上限：%s）", self.port, limit_text)
        self._server.serve_forever()

    def start_and_wait(self):
        try:
            self.start_ipc_server()
        except Exception:
            log.exception("Webview IPC 服务异常退出")


def run_webview_service(max_instances: int = 0):
    service = WebviewService(max_instances=max_instances)
    try:
        webview.settings["ALLOW_DOWNLOADS"] = True
    except Exception:
        pass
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
    install_cloud_login_navigation_rewrite(service)
    webview.start(
        func=service.start_and_wait,
        gui="edgechromium",
        debug=False,
        private_mode=False,
        storage_path=str(storage),
    )
