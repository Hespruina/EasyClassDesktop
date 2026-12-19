"""EasyCore 本地服务：云端账号会话托管、云端 app 长连接、工具发现与端口分配。

账号不是本地账号：本地 EasyCore 只保存云端账号登录后获得的云端会话 Cookie，
通过专用的云端 app WebSocket 长连接同步登录态，并代为工具转发云端请求（云名单等）。
云端连接超时 5 秒、读写超时 15 秒，主备地址自动切换/对冲请求。
"""
import base64
import http.client
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from flask import Flask, g, jsonify, redirect, request

from easyclass_sdk import cloud, log as log_mod, paths
from easyclass_sdk.ws_hub import WsHub
from easycore_local import local_lists

log = logging.getLogger("easycore_local")
APP_VERSION = "1.0.0"
CLOUD_CONNECT_TIMEOUT = 5.0
CLOUD_TIMEOUT = 15.0

GUEST_USER = {
    "user_id": 0,
    "id": 0,
    "name": "游客",
    "username": "guest",
    "email": None,
    "avatar_url": None,
    "is_guest": True,
    "is_sub": False,
}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


STALL_LOG_THRESHOLD = 5.0
LONG_REQUEST_PATHS = {
    "/api/cloud/forward",
    "/api/cloud/auth/callback",
    "/api/user/info",
    "/api/cloud/session",
    "/api/user",
}
LONG_REQUEST_THRESHOLD = 40.0


class RequestStallTracker:
    """跟踪在途 HTTP 请求，发现接口长时间阻塞时自动导出全线程堆栈，便于定位卡死点。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._inflight = {}
        self._last_dump = 0.0
        self._started = False

    def begin(self, req_id, path: str) -> None:
        with self._lock:
            self._inflight[req_id] = (path, time.time())

    def end(self, req_id) -> None:
        with self._lock:
            self._inflight.pop(req_id, None)

    def stalled(self):
        now = time.time()
        result = []
        with self._lock:
            items = list(self._inflight.items())
        for req_id, (path, started) in items:
            limit = LONG_REQUEST_THRESHOLD if path in LONG_REQUEST_PATHS else STALL_LOG_THRESHOLD
            age = now - started
            if age >= limit:
                result.append((path, age, limit))
        return result

    def _write_dump(self, stuck) -> None:
        import faulthandler

        log_path = paths.logs_dir() / "easycore_stall.log"
        path_str, age, limit = stuck[0]
        log.error(
            "检测到本地接口卡顿：%s 已阻塞 %.1fs（阈值 %.0fs，共 %d 个阻塞请求），导出线程堆栈到 %s",
            path_str, age, limit, len(stuck), log_path,
        )
        with open(log_path, "a", encoding="utf-8") as fh:
            stamp = datetime.now().astimezone().isoformat(timespec="milliseconds")
            fh.write(f"\n===== {stamp} stalled={stuck} =====\n")
            faulthandler.dump_traceback(file=fh, all_threads=True)
            fh.flush()

    def watchdog_loop(self, interval: float = 2.0) -> None:
        while True:
            time.sleep(interval)
            try:
                stuck = self.stalled()
                if not stuck:
                    continue
                now = time.time()
                if now - self._last_dump < 10.0:
                    continue
                self._last_dump = now
                self._write_dump(stuck)
            except Exception:
                pass

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        threading.Thread(target=self.watchdog_loop, name="request-stall-watchdog", daemon=True).start()


class LocalCoreState:
    def __init__(self, web_dir: Path):
        self.web_dir = web_dir
        self.db_path = paths.app_data_dir() / "easycore_local.db"
        self.port = 0
        self.cloud_link = None
        self._lock = threading.RLock()
        self._user_cache = (0.0, None)
        self._last_cloud_error = None
        self._cloud_connected = None
        self._prefer_http_next = False
        self._tools_count = 0
        self.randamer_relay = None
        self.ws_hub = WsHub()
        self._last_user_published = None
        self.stall_tracker = RequestStallTracker()
        self._init_db()
        # 启动时预载内存缓存，供轻量 /health 直接读取（不访问数据库锁）
        try:
            cached = self.get_setting("cloud_user_json")
            if cached:
                user = json.loads(cached)
                if isinstance(user, dict):
                    self._user_cache = (time.time(), user)
                    self._last_user_published = self._user_key(user)
        except Exception:
            pass
        try:
            with self._connect() as conn:
                self._tools_count = int(conn.execute("SELECT COUNT(*) FROM tools").fetchone()[0])
        except Exception:
            self._tools_count = 0

    def _connect(self):
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self):
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS tools (
                    tool_id TEXT PRIMARY KEY,
                    port INTEGER,
                    pid INTEGER,
                    title TEXT,
                    updated_at TEXT
                );
                CREATE TABLE IF NOT EXISTS ports (
                    port INTEGER PRIMARY KEY,
                    tool_id TEXT,
                    allocated_at TEXT
                );
                """
            )
            local_lists.init_tables(conn)
            conn.commit()

    # ---------- settings ----------
    def get_setting(self, key: str, default=None):
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            return row["value"] if row and row["value"] is not None else default

    def set_setting(self, key: str, value) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
            conn.commit()

    def delete_setting(self, key: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM settings WHERE key=?", (key,))
            conn.commit()

    # ---------- 云端 HTTP（连接 5s / 读写 15s 超时） ----------
    def _cloud_base(self) -> str:
        return cloud.active_base() or paths.load_config()["cloud_base"].rstrip("/")

    def _cloud_base_fast(self) -> str:
        """轻量读取云端地址（不获取云端切换锁，供 /health 等健康探测使用）。"""
        try:
            base = cloud.peek_active_base()
            if base:
                return base
        except Exception:
            pass
        try:
            return paths.load_config()["cloud_base"].rstrip("/")
        except Exception:
            return ""

    def _store_set_cookies(self, cookie_name: str, set_cookies):
        for raw_cookie in set_cookies or []:
            try:
                first = raw_cookie.split(";", 1)[0]
                name, sep, value = first.partition("=")
                name, value = name.strip(), value.strip()
                if not sep or not name:
                    continue
                if value in ('""', ""):
                    if (self.get_setting("cloud_cookie_name") or "easycore_session") == name:
                        self.delete_setting("cloud_session_id")
                    continue
                if name == cookie_name or name == "easycore_session":
                    self.set_setting("cloud_cookie_name", name)
                    self.set_setting("cloud_session_id", value)
            except Exception:
                pass

    def _cloud_http_once(self, base: str, method: str, path: str, body: bytes, content_type: str,
                         timeout: float, with_session: bool):
        parsed = urlsplit(base)
        host = parsed.hostname or "localhost"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        prefix = parsed.path.rstrip("/")
        target_path = path if path.startswith("/") else "/" + path
        target = prefix + target_path
        headers = {"Accept": "application/json", "User-Agent": "EasyClassLocalCore/1.0"}
        if content_type:
            headers["Content-Type"] = content_type
        cookie_name = self.get_setting("cloud_cookie_name") or "easycore_session"
        session_id = self.get_setting("cloud_session_id")
        if with_session and session_id:
            headers["Cookie"] = f"{cookie_name}={session_id}"
        conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
        connect_timeout = min(float(timeout), CLOUD_CONNECT_TIMEOUT)
        conn = conn_cls(host, port, timeout=connect_timeout)
        try:
            conn.connect()
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            conn.request(method.upper(), target, body=body if body else None, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
            status = resp.status
            set_cookies = resp.headers.get_all("Set-Cookie") or []
            out_headers = {}
            ct = resp.getheader("Content-Type")
            if ct:
                out_headers["Content-Type"] = ct
            loc = resp.getheader("Location")
            if loc:
                out_headers["Location"] = loc
        finally:
            conn.close()
        if status in (502, 503, 504):
            raise cloud.CloudUnavailableError(f"云端返回异常状态: {status}")
        return status, out_headers, raw, set_cookies, cookie_name

    def _cloud_http_raw(self, method: str, path: str, body: bytes = b"", content_type: str = None,
                        timeout: float = CLOUD_TIMEOUT, with_session: bool = True,
                        prefer_primary: bool = False, prefer_base: str = None, hedge: bool = False):
        """向云端发请求并返回 (status, headers_dict, raw_bytes)；主地址不可用或过慢时自动切换备用地址。"""
        attempt = lambda base: self._cloud_http_once(  # noqa: E731
            base, method, path, body, content_type, timeout, with_session
        )
        preferred = None
        if prefer_primary:
            preferred = cloud.primary_base()
        elif prefer_base:
            preferred = str(prefer_base).rstrip("/")
        if preferred:
            bases = cloud.bases()
            if not bases:
                raise cloud.CloudUnavailableError("未配置云端地址")
            order = [preferred] + [b for b in bases if b.rstrip("/") != preferred] if preferred in [b.rstrip("/") for b in bases] else bases
            last_exc = None
            result = None
            for base in order:
                try:
                    result = attempt(base)
                except Exception as exc:  # noqa: BLE001
                    if not cloud.is_retryable(exc):
                        raise
                    last_exc = exc
                    cloud.mark_failure(base)
                    continue
                cloud.mark_success(base)
                break
            if result is None:
                raise last_exc or cloud.CloudUnavailableError("云端请求失败")
        elif hedge:
            result, _base = cloud.run_hedged(attempt)
        else:
            result, _base = cloud.run(attempt)
        status, out_headers, raw, set_cookies, cookie_name = result
        self._store_set_cookies(cookie_name, set_cookies)
        return status, out_headers, raw

    def _cloud_request(self, method: str, subpath: str, payload=None,
                       timeout: float = CLOUD_TIMEOUT, with_session: bool = True,
                       prefer_primary: bool = False, prefer_base: str = None, hedge: bool = False):
        """请求云端 JSON 接口，自动捕获云端下发的会话 Cookie。"""
        body = b""
        content_type = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            content_type = "application/json"
        status, _, raw = self._cloud_http_raw(
            method, "/" + subpath.lstrip("/"), body=body, content_type=content_type,
            timeout=timeout, with_session=with_session, prefer_primary=prefer_primary,
            prefer_base=prefer_base, hedge=hedge,
        )
        data = None
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                data = raw
        return status, data

    # ---------- 云端账号 ----------
    def _fallback_user(self):
        cached = self.get_setting("cloud_user_json")
        if cached:
            try:
                user = json.loads(cached)
                if isinstance(user, dict):
                    return user
            except Exception:
                pass
        return dict(GUEST_USER)

    @staticmethod
    def _user_key(user) -> str:
        try:
            return json.dumps(user, ensure_ascii=False, sort_keys=True)
        except Exception:
            return str(user)

    def _publish_user(self, user):
        key = self._user_key(user)
        with self._lock:
            changed = key != self._last_user_published
            self._last_user_published = key
        if changed:
            self.ws_hub.broadcast("user", {"user": user})
            self.ws_hub.broadcast("status", self.health_payload())

    def _set_cloud_connected(self, value):
        changed = self._cloud_connected != value
        self._cloud_connected = value
        if changed and self.ws_hub.has_clients():
            self.ws_hub.broadcast("status", self.health_payload())

    def cached_user(self):
        with self._lock:
            cached = self._user_cache[1] if isinstance(self._user_cache, tuple) else None
        if isinstance(cached, dict):
            return cached
        try:
            raw = self.get_setting("cloud_user_json")
            if raw:
                user = json.loads(raw)
                if isinstance(user, dict):
                    return user
        except Exception:
            pass
        return dict(GUEST_USER)

    def health_payload(self):
        link = self.cloud_link
        cached = self._user_cache[1] if isinstance(self._user_cache, tuple) else None
        user = cached if isinstance(cached, dict) else GUEST_USER
        return {
            "status": "ok",
            "ok": True,
            "service": "easycore-local",
            "version": APP_VERSION,
            "port": self.port,
            "pid": os.getpid(),
            "tools": int(self._tools_count or 0),
            "cloud_base": self._cloud_base_fast(),
            "logged_in": not bool(user.get("is_guest", True)),
            "cloud_connected": self._cloud_connected,
            "cloud_link_connected": bool(link and link.connected),
            "cloud_link_heartbeats": int(link.heartbeats) if link else 0,
            "cloud_link_requests_via_ws": int(link.requests_via_ws) if link else 0,
            "cloud_link_http_fallbacks": int(link.http_fallbacks) if link else 0,
        }

    def _save_user(self, user: dict):
        self.set_setting("cloud_user_json", json.dumps(user, ensure_ascii=False))
        with self._lock:
            self._user_cache = (time.time(), user)
        self._publish_user(user)

    def apply_link_user(self, user):
        """由云端长连接心跳/欢迎帧同步当前用户；None 表示云端会话已失效。"""
        if isinstance(user, dict):
            with self._lock:
                self.set_setting("cloud_user_json", json.dumps(user, ensure_ascii=False))
                self._user_cache = (time.time(), user)
            self._publish_user(user)
        elif user is None:
            self.delete_setting("cloud_session_id")
            self.delete_setting("cloud_user_json")
            with self._lock:
                self._user_cache = (0.0, None)
            self._publish_user(dict(GUEST_USER))

    def get_user(self, force: bool = False, use_link: bool = True):
        """返回云端当前用户（未登录云端时自动获得云端游客会话）。"""
        now = time.time()
        with self._lock:
            ts, cached = self._user_cache
        if not force and cached is not None and now - ts < 1.5:
            return cached

        link = self.cloud_link
        if not force:
            if self._prefer_http_next:
                self._prefer_http_next = False
            elif use_link and link is not None and link.connected:
                if cached is not None:
                    # 长连接心跳会持续同步登录态；直接返回缓存避免阻塞界面
                    with self._lock:
                        self._user_cache = (now, cached)
                    return cached
                try:
                    user = link.get_user(timeout=CLOUD_TIMEOUT)
                    if isinstance(user, dict):
                        self._save_user(user)
                        return user
                    if user is None:
                        self.apply_link_user(None)
                except Exception as exc:  # noqa: BLE001
                    log.warning("通过云端长连接获取用户失败：%s", exc)

        try:
            status, data = self._cloud_request("GET", "/api/user/info", timeout=CLOUD_TIMEOUT, hedge=True)
            self._last_cloud_error = None
            self._set_cloud_connected(True)
            if status == 200 and isinstance(data, dict) and isinstance(data.get("user"), dict):
                user = data["user"]
                self._save_user(user)
                return user
            self._last_cloud_error = f"云端返回异常状态: {status}"
        except Exception as exc:  # noqa: BLE001
            self._last_cloud_error = str(exc)
            self._set_cloud_connected(False)
            log.warning("读取云端用户信息失败: %s", exc)
        user = self._fallback_user()
        with self._lock:
            self._user_cache = (time.time(), user)
        self._publish_user(user)
        return user

    def invalidate_user_cache(self):
        with self._lock:
            self._user_cache = (0.0, None)

    def _notify_link_session_changed(self):
        link = self.cloud_link
        if link is not None:
            try:
                link.on_session_changed()
            except Exception:
                pass

    def cloud_login_url(self) -> str:
        state = secrets.token_urlsafe(24)
        self.set_setting("cloud_login_state", state)
        self.set_setting("cloud_login_state_at", str(time.time()))
        self.invalidate_user_cache()
        callback = f"http://127.0.0.1:{self.port}/api/cloud/auth/callback"
        query = urlencode({"redirect": callback, "state": state})
        # 登录入口使用当前可用地址（主/备均可），避免主地址不可用时卡在登录页；
        # SSO 授权 URL 的 redirect_uri 与登录成功回调的域名改写由 Webview 导航拦截处理。
        login_base = cloud.active_base() or cloud.primary_base() or self._cloud_base()
        self.set_setting("cloud_login_base", login_base)
        try:
            paths.write_json_atomic(
                paths.runtime_dir() / "cloud_login_base.json",
                {"base": login_base, "ts": time.time()},
            )
        except Exception:
            pass
        return f"{login_base}/desktop-login?{query}"

    def complete_cloud_login(self, code: str, state: str):
        expected = self.get_setting("cloud_login_state") or ""
        started_at = self.get_setting("cloud_login_state_at") or "0"
        try:
            fresh = time.time() - float(started_at) < 900
        except Exception:
            fresh = False
        if not expected or not state or not secrets.compare_digest(expected, state) or not fresh:
            raise ValueError("登录状态已失效，请重新点击登录")
        if not code:
            raise ValueError("缺少云端授权码")
        login_base = self.get_setting("cloud_login_base") or cloud.primary_base()
        status, data = self._cloud_request(
            "POST", "/api/desktop-auth/exchange", payload={"code": code}, timeout=CLOUD_TIMEOUT,
            with_session=False, prefer_base=login_base,
        )
        if status != 200 or not isinstance(data, dict) or not data.get("success"):
            message = data.get("error") if isinstance(data, dict) else "云端授权失败"
            raise ValueError(message or "云端授权失败")
        session_id = str(data.get("session_id") or "")
        cookie_name = str(data.get("cookie_name") or "easycore_session")
        user = data.get("user") if isinstance(data.get("user"), dict) else None
        if not session_id or not user:
            raise ValueError("云端授权响应不完整")
        self.set_setting("cloud_cookie_name", cookie_name)
        self.set_setting("cloud_session_id", session_id)
        self._save_user(user)
        self.delete_setting("cloud_login_state")
        self.delete_setting("cloud_login_state_at")
        self.delete_setting("cloud_login_base")
        try:
            (paths.runtime_dir() / "cloud_login_base.json").unlink(missing_ok=True)
        except Exception:
            pass
        log.info("云端账号登录成功：%s (%s)", user.get("username"), user.get("user_id"))
        self._notify_link_session_changed()
        return user

    def cloud_logout(self):
        try:
            self._cloud_request("POST", "/api/logout", payload={}, timeout=CLOUD_TIMEOUT, with_session=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("云端登出请求失败: %s", exc)
        self.delete_setting("cloud_session_id")
        self.delete_setting("cloud_user_json")
        self.invalidate_user_cache()
        self._prefer_http_next = True
        self._notify_link_session_changed()
        self._publish_user(dict(GUEST_USER))
        return True

    def get_cloud_session(self):
        """给本地工具提供云端会话 Cookie（兼容旧接口；新工具应走 /api/cloud/forward）。"""
        session_id = self.get_setting("cloud_session_id")
        cookie_name = self.get_setting("cloud_cookie_name") or "easycore_session"
        if not session_id:
            self.get_user(force=True)
            session_id = self.get_setting("cloud_session_id")
            cookie_name = self.get_setting("cloud_cookie_name") or "easycore_session"
        if not session_id:
            return None
        return {"cookie_name": cookie_name, "session_id": session_id, "user": self.get_user()}

    # ---------- 云端代发（WS 优先，HTTP 回退，超时 30s） ----------
    def cloud_forward(self, method: str, path: str, query: str = "", headers=None, body: bytes = b""):
        method = method.upper()
        link = self.cloud_link
        if link is not None and link.connected:
            try:
                return link.request(method, path, query, headers or {}, body or b"", timeout=CLOUD_TIMEOUT)
            except TimeoutError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("云端长连接代发失败，回退 HTTP：%s", exc)
        if link is not None:
            link.http_fallbacks += 1
        headers = headers or {}
        content_type = headers.get("Content-Type")
        target = path + (("?" + query) if query else "")
        status, out_headers, raw = self._cloud_http_raw(
            method, target, body=body or b"", content_type=content_type, timeout=CLOUD_TIMEOUT
        )
        return {"status": status, "headers": out_headers, "body": raw}

    # ---------- 端口与工具 ----------
    def _free_port(self, conn) -> int:
        used = {int(r["port"]) for r in conn.execute("SELECT port FROM ports").fetchall()}
        for _ in range(200):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                port = int(s.getsockname()[1])
            if port >= 1024 and port not in used:
                return port
        raise RuntimeError("无法分配端口")

    def allocate_port(self, tool_id: str) -> int:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM ports WHERE tool_id=?", (tool_id,))
            port = self._free_port(conn)
            conn.execute(
                "INSERT INTO ports(port, tool_id, allocated_at) VALUES (?,?,?)",
                (port, tool_id, _now()),
            )
            conn.commit()
            return port

    def release_port(self, port=None, tool_id=None) -> None:
        with self._lock, self._connect() as conn:
            if port is not None:
                conn.execute("DELETE FROM ports WHERE port=?", (int(port),))
            if tool_id:
                conn.execute("DELETE FROM ports WHERE tool_id=?", (tool_id,))
            conn.commit()

    def register_tool(self, tool_id: str, port: int, pid: int, title: str = "") -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO tools(tool_id, port, pid, title, updated_at) VALUES (?,?,?,?,?) "
                "ON CONFLICT(tool_id) DO UPDATE SET port=excluded.port, pid=excluded.pid, "
                "title=excluded.title, updated_at=excluded.updated_at",
                (tool_id, int(port or 0), int(pid or 0), title or tool_id, _now()),
            )
            conn.commit()
            self._tools_count = int(conn.execute("SELECT COUNT(*) FROM tools").fetchone()[0])

    def unregister_tool(self, tool_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM tools WHERE tool_id=?", (tool_id,))
            conn.execute("DELETE FROM ports WHERE tool_id=?", (tool_id,))
            conn.commit()
            self._tools_count = int(conn.execute("SELECT COUNT(*) FROM tools").fetchone()[0])

    def list_tools(self):
        # 进程存活检查放到锁外执行，避免单个 PID 检查异常时长时间占住全局锁阻塞其他接口
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM tools ORDER BY tool_id").fetchall()
        result = []
        stale = []
        for row in rows:
            alive = _pid_alive(row["pid"])
            if not alive:
                stale.append(row["tool_id"])
            result.append(
                {
                    "tool_id": row["tool_id"],
                    "title": row["title"],
                    "port": row["port"],
                    "pid": row["pid"],
                    "updated_at": row["updated_at"],
                    "alive": alive,
                }
            )
        if stale:
            with self._lock, self._connect() as conn:
                for tool_id in stale:
                    conn.execute("DELETE FROM tools WHERE tool_id=?", (tool_id,))
                conn.commit()
        alive_tools = [r for r in result if r["alive"]]
        self._tools_count = len(alive_tools)
        return alive_tools


def create_app(state: LocalCoreState) -> Flask:
    web_dir = str(state.web_dir)
    app = Flask(__name__, static_folder=None)
    try:
        app.json.ensure_ascii = False
    except Exception:
        pass
    log_mod.install_flask_action_logger(app, "easycore")

    tracker = state.stall_tracker

    @app.before_request
    def _stall_begin():
        try:
            rid = id(request._get_current_object())
            g._stall_req_id = rid
            tracker.begin(rid, request.path)
        except Exception:
            pass

    @app.teardown_request
    def _stall_end(_exc=None):
        try:
            rid = g.pop("_stall_req_id", None)
            if rid is not None:
                tracker.end(rid)
        except Exception:
            pass

    @app.after_request
    def _no_cache(resp):
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/")
    def index():
        from flask import send_from_directory

        return send_from_directory(web_dir, "index.html")

    @app.route("/local-lists")
    def local_lists_page():
        from flask import send_from_directory

        return send_from_directory(web_dir, "local_lists.html")

    @app.route("/prefixes")
    def prefixes_page():
        from flask import send_from_directory

        return send_from_directory(web_dir, "prefixes.html")

    @app.route("/favicon.ico")
    def favicon():
        from flask import send_from_directory

        for name in ("favicon.ico", "logo.ico"):
            if (Path(web_dir) / name).exists():
                return send_from_directory(web_dir, name)
        icon = paths.resources_dir() / "logo.ico"
        if icon.is_file():
            return send_from_directory(str(icon.parent), icon.name)
        return ("", 404)

    @app.route("/logo.png")
    def logo_png():
        from flask import send_from_directory

        logo = paths.resources_dir() / "logo.png"
        if logo.is_file():
            return send_from_directory(str(logo.parent), logo.name)
        if (Path(web_dir) / "logo.png").is_file():
            return send_from_directory(web_dir, "logo.png")
        return ("", 404)

    @app.route("/health")
    def health():
        # 健康探测必须极轻量：只读内存缓存/普通属性，不获取 state._lock、不访问数据库、不碰云端切换锁
        return jsonify(state.health_payload())

    from flask_sock import Sock

    sock = Sock(app)

    @sock.route("/ws")
    def ws_events(ws):
        initial = [
            ("user", {"user": state.cached_user()}),
            ("status", state.health_payload()),
        ]
        state.ws_hub.add(ws, initial)
        try:
            while True:
                msg = ws.receive(timeout=30)
                if msg is None:
                    continue
                if msg == "ping":
                    state.ws_hub.send_to(ws, "pong", {"ts": time.time()})
        except Exception:
            pass
        finally:
            state.ws_hub.remove(ws)

    @sock.route("/api/randamer/relay-ws")
    def randamer_relay_ws(ws):
        relay = state.randamer_relay
        if relay is None:
            try:
                ws.close()
            except Exception:
                pass
            return
        sub = relay.add_subscriber(ws)
        if sub is None:
            try:
                ws.close()
            except Exception:
                pass
            return
        try:
            while True:
                msg = ws.receive(timeout=30)
                if msg is None:
                    continue
                relay.handle_client_message(sub, msg)
        except Exception:
            pass
        finally:
            relay.remove_subscriber(sub)

    @app.route("/api/user/info")
    def user_info():
        user = state.get_user()
        return jsonify({"success": True, "user": user})

    @app.route("/api/user")
    def user():
        return jsonify(state.get_user())

    @app.route("/api/cloud/login")
    def cloud_login():
        try:
            return redirect(state.cloud_login_url())
        except Exception as exc:  # noqa: BLE001
            return redirect("/?error=" + quote(f"无法发起云端登录：{exc}"))

    @app.route("/api/cloud/auth/callback")
    def cloud_auth_callback():
        code = request.args.get("code") or ""
        state_value = request.args.get("state") or ""
        try:
            state.complete_cloud_login(code, state_value)
            return redirect("/?login=success")
        except Exception as exc:  # noqa: BLE001
            log.warning("云端登录回调失败: %s", exc)
            return redirect("/?error=" + quote(str(exc)))

    @app.route("/api/cloud/link")
    def cloud_link_status():
        link = state.cloud_link
        data = link.status() if link else {"connected": False}
        data["user"] = state.get_user()
        return jsonify({"success": True, **data})

    @app.route("/api/cloud/session")
    def cloud_session():
        sess = state.get_cloud_session()
        if not sess:
            return jsonify({"success": False, "error": "云端会话不可用"})
        return jsonify(
            {
                "success": True,
                "cookie_name": sess["cookie_name"],
                "session_id": sess["session_id"],
                "user": sess.get("user"),
            }
        )

    @app.route("/api/cloud/forward", methods=["POST"])
    def cloud_forward():
        body_req = request.get_json(silent=True) or {}
        method = str(body_req.get("method") or "GET").upper()
        path = str(body_req.get("path") or "")
        query = str(body_req.get("query") or "")
        headers = body_req.get("headers") if isinstance(body_req.get("headers"), dict) else {}
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            return jsonify({"success": False, "error": "method not allowed"}), 405
        if (
            not path.startswith("/api/")
            or ".." in path
            or "://" in path
            or path.startswith("/api/cloud/")
            or path.startswith("/api/desktop")
        ):
            return jsonify({"success": False, "error": "path not allowed"}), 403
        try:
            raw_body = body_req.get("body_b64") or ""
            body = base64.b64decode(raw_body) if raw_body else b""
        except Exception:
            return jsonify({"success": False, "error": "bad body"}), 400
        try:
            result = state.cloud_forward(method, path, query, headers, body)
        except TimeoutError:
            return jsonify({"success": False, "error": f"云端请求超时({int(CLOUD_TIMEOUT)}s)"}), 504
        except Exception as exc:  # noqa: BLE001
            log.warning("云端转发失败 %s %s: %s", method, path, exc)
            return jsonify({"success": False, "error": f"云端请求失败: {exc}"}), 502
        return jsonify(
            {
                "success": True,
                "status": int(result.get("status") or 502),
                "headers": result.get("headers") or {},
                "body_b64": base64.b64encode(result.get("body") or b"").decode("ascii"),
            }
        )

    @app.route("/api/logout", methods=["POST"])
    @app.route("/api/auth/logout", methods=["POST"])
    def logout():
        state.cloud_logout()
        return jsonify({"success": True})

    @app.route("/api/ports/allocate", methods=["POST"])
    def ports_allocate():
        body = request.get_json(silent=True) or {}
        tool_id = str(body.get("tool_id") or "unknown")
        try:
            port = state.allocate_port(tool_id)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": str(exc)}), 500
        return jsonify({"success": True, "port": port})

    @app.route("/api/ports/release", methods=["POST"])
    def ports_release():
        body = request.get_json(silent=True) or {}
        state.release_port(body.get("port"), body.get("tool_id"))
        return jsonify({"success": True})

    @app.route("/api/tools/register", methods=["POST"])
    def tools_register():
        body = request.get_json(silent=True) or {}
        state.register_tool(
            str(body.get("tool_id") or "unknown"),
            int(body.get("port") or 0),
            int(body.get("pid") or 0),
            str(body.get("title") or ""),
        )
        return jsonify({"success": True})

    @app.route("/api/tools/unregister", methods=["POST"])
    def tools_unregister():
        body = request.get_json(silent=True) or {}
        state.unregister_tool(str(body.get("tool_id") or ""))
        return jsonify({"success": True})

    @app.route("/api/tools", methods=["GET"])
    def tools_list():
        return jsonify({"success": True, "tools": state.list_tools()})

    # ---------- 本地名单 ----------
    ACTIVE_LOCAL_LIST_KEY = "active_local_list_id"

    def _active_list_id():
        raw = state.get_setting(ACTIVE_LOCAL_LIST_KEY)
        try:
            return int(raw) if raw else None
        except Exception:
            return None

    def _set_active_list_id(list_id):
        if list_id is None:
            state.delete_setting(ACTIVE_LOCAL_LIST_KEY)
        else:
            state.set_setting(ACTIVE_LOCAL_LIST_KEY, str(int(list_id)))

    @app.route("/api/local-lists", methods=["GET"])
    def local_lists_index():
        active_id = _active_list_id()
        with state._lock, state._connect() as conn:
            items = local_lists.list_lists(conn, active_id)
        return jsonify({"success": True, "lists": items, "active_id": active_id})

    @app.route("/api/local-lists", methods=["POST"])
    def local_lists_create():
        body = request.get_json(silent=True) or {}
        active_id = _active_list_id()
        try:
            with state._lock, state._connect() as conn:
                detail = local_lists.create_list(
                    conn,
                    body.get("name"),
                    names=body.get("names"),
                    genders=body.get("genders"),
                    active_id=active_id,
                )
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        return jsonify({"success": True, "list": detail})

    @app.route("/api/local-lists/active", methods=["GET"])
    def local_lists_active():
        active_id = _active_list_id()
        detail = None
        if active_id is not None:
            with state._lock, state._connect() as conn:
                detail = local_lists.get_list(conn, active_id, active_id)
        return jsonify({"success": True, "list": detail})

    @app.route("/api/local-lists/batch-delete", methods=["POST"])
    def local_lists_batch_delete():
        body = request.get_json(silent=True) or {}
        raw_ids = body.get("ids") or []
        ids = []
        for raw in raw_ids:
            try:
                ids.append(int(raw))
            except Exception:
                continue
        active_id = _active_list_id()
        with state._lock, state._connect() as conn:
            removed = local_lists.delete_lists(conn, ids)
        if active_id is not None and active_id in ids:
            _set_active_list_id(None)
        return jsonify({"success": True, "removed": removed})

    @app.route("/api/local-lists/export", methods=["GET"])
    def local_lists_export_batch():
        fmt = str(request.args.get("format") or "txt").lower()
        raw_ids = str(request.args.get("ids") or "")
        ids = []
        for part in raw_ids.split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
        if not ids:
            return jsonify({"success": False, "error": "请选择要导出的名单"}), 400
        active_id = _active_list_id()
        lists = []
        with state._lock, state._connect() as conn:
            for list_id in ids:
                detail = local_lists.get_list(conn, list_id, active_id)
                if detail:
                    lists.append(detail)
        if not lists:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        from flask import Response

        if fmt in ("xlsx", "excel"):
            data = local_lists.export_xlsx(lists)
            filename = f"本地名单-{len(lists)}份.xlsx" if len(lists) > 1 else f"{lists[0]['name']}.xlsx"
            mimetype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            data = local_lists.export_txt(lists).encode("utf-8-sig")
            filename = f"本地名单-{len(lists)}份.txt" if len(lists) > 1 else f"{lists[0]['name']}.txt"
            mimetype = "text/plain; charset=utf-8"
        safe_name = re.sub(r'[\\/:*?"<>|\r\n]', "_", filename)
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe_name)}"}
        return Response(data, mimetype=mimetype, headers=headers)

    @app.route("/api/local-lists/<int:list_id>/export", methods=["GET"])
    def local_lists_export_single(list_id):
        fmt = str(request.args.get("format") or "txt").lower()
        active_id = _active_list_id()
        with state._lock, state._connect() as conn:
            detail = local_lists.get_list(conn, list_id, active_id)
        if not detail:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        from flask import Response

        if fmt in ("xlsx", "excel"):
            data = local_lists.export_xlsx([detail])
            filename = f"{detail['name']}.xlsx"
            mimetype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        else:
            data = local_lists.export_txt([detail]).encode("utf-8-sig")
            filename = f"{detail['name']}.txt"
            mimetype = "text/plain; charset=utf-8"
        safe_name = re.sub(r'[\\/:*?"<>|\r\n]', "_", filename)
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe_name)}"}
        return Response(data, mimetype=mimetype, headers=headers)

    @app.route("/api/local-lists/<int:list_id>", methods=["GET"])
    def local_lists_get(list_id):
        active_id = _active_list_id()
        with state._lock, state._connect() as conn:
            detail = local_lists.get_list(conn, list_id, active_id)
        if not detail:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        return jsonify({"success": True, "list": detail})

    @app.route("/api/local-lists/<int:list_id>", methods=["PUT"])
    def local_lists_update(list_id):
        body = request.get_json(silent=True) or {}
        active_id = _active_list_id()
        try:
            with state._lock, state._connect() as conn:
                detail = local_lists.update_list(
                    conn,
                    list_id,
                    name=body.get("name") if "name" in body else None,
                    names=body.get("names") if "names" in body else None,
                    genders=body.get("genders") if "genders" in body else None,
                    active_id=active_id,
                )
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        if not detail:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        return jsonify({"success": True, "list": detail})

    @app.route("/api/local-lists/<int:list_id>", methods=["DELETE"])
    def local_lists_delete(list_id):
        active_id = _active_list_id()
        with state._lock, state._connect() as conn:
            ok = local_lists.delete_list(conn, list_id)
        if active_id == list_id:
            _set_active_list_id(None)
        if not ok:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        return jsonify({"success": True})

    @app.route("/api/local-lists/<int:list_id>/use", methods=["POST"])
    def local_lists_use(list_id):
        with state._lock, state._connect() as conn:
            detail = local_lists.get_list(conn, list_id, list_id)
        if not detail:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        _set_active_list_id(list_id)
        detail["active"] = True
        return jsonify({"success": True, "list": detail})

    # ---------- 播报前缀（代理到云端 EasyCore） ----------
    def _forward_prefix_api(method, path, payload=None, query=""):
        body = b""
        headers = {}
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            result = state.cloud_forward(method, path, query, headers, body)
        except TimeoutError:
            return jsonify({"success": False, "error": "云端请求超时"}), 504
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": f"云端请求失败: {exc}"}), 502
        raw = result.get("body") or b""
        data = None
        if raw:
            try:
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                data = {"success": False, "error": raw.decode("utf-8", "replace")[:200]}
        if not isinstance(data, dict):
            data = {"success": False, "error": "云端返回格式异常"}
        status = int(result.get("status") or 502)
        return jsonify(data), status

    @app.route("/api/local-prefixes", methods=["GET"])
    def local_prefixes_get():
        return _forward_prefix_api("GET", "/api/prefixes")

    @app.route("/api/local-prefixes", methods=["POST"])
    def local_prefixes_add():
        body = request.get_json(silent=True) or {}
        return _forward_prefix_api("POST", "/api/prefixes", {"text": body.get("text") or ""})

    @app.route("/api/local-prefixes/<int:prefix_id>", methods=["DELETE"])
    def local_prefixes_delete(prefix_id):
        return _forward_prefix_api("DELETE", f"/api/prefixes/{int(prefix_id)}")

    @app.route("/api/local-prefixes/block", methods=["POST"])
    def local_prefixes_block():
        body = request.get_json(silent=True) or {}
        return _forward_prefix_api("POST", "/api/prefixes/block", {"md5": body.get("md5") or ""})

    @app.route("/api/local-prefixes/unblock", methods=["POST"])
    def local_prefixes_unblock():
        body = request.get_json(silent=True) or {}
        return _forward_prefix_api("POST", "/api/prefixes/unblock", {"md5": body.get("md5") or ""})

    @app.route("/api/shutdown", methods=["POST"])
    def shutdown():
        return jsonify({"success": True, "message": "EasyCore 本地服务即将退出"})

    return app
