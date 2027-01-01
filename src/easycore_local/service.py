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
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

from flask import Flask, Response, g, jsonify, redirect, request, send_from_directory

from easyclass_sdk import __version__, cloud, log as log_mod, paths
from easyclass_sdk.ws_hub import WsHub
from easycore_local import console_bridge, local_lists, localdata, prefix_cache

log = logging.getLogger("easycore_local")
APP_VERSION = __version__
CLOUD_CONNECT_TIMEOUT = 5.0
CLOUD_TIMEOUT = 15.0
# 有本地用户缓存时的后台云端校验间隔：成功 30s，失败 15s 冷却，避免离线时反复打网络
USER_REFRESH_TTL = 30.0
USER_REFRESH_FAIL_COOLDOWN = 15.0


def _probe_cloud_login_base(base: str, timeout: float = 2.5) -> bool:
    """探测云端主站登录页是否可达（超时/异常返回 False，用于登录入口切备用站）。"""
    try:
        url = str(base or "").rstrip("/") + "/login"
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": "EasyClassDesktop/1.0",
                "Accept": "text/html,application/xhtml+xml",
            },
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            try:
                resp.read(64)
            except Exception:
                pass
            return 200 <= int(resp.status) < 500
    except urllib.error.HTTPError as exc:
        return 200 <= int(exc.code) < 500
    except Exception:
        return False


def _normalize_handoff_query(query: str) -> str:
    """控制台打开工具时传出的查询参数：把合成本地 ID 还原为本地 ID 并附带 source。"""
    text = str(query or "").strip().lstrip("?")
    if not text:
        return ""
    id_params = {"task_id", "score_id", "cloud_seats_id", "chart_id", "table_id"}
    pairs = parse_qsl(text, keep_blank_values=True)
    out = []
    source = None
    has_id = False
    explicit_source = False
    for key, value in pairs:
        if key == "source":
            explicit_source = True
            source = str(value or "").lower()
            out.append((key, value))
            continue
        if key in id_params and str(value).isdigit():
            has_id = True
            num = int(value)
            if num >= console_bridge.LOCAL_ID_OFFSET:
                num -= console_bridge.LOCAL_ID_OFFSET
                source = "local"
            elif source != "local":
                source = source or "cloud"
            out.append((key, str(num)))
        else:
            out.append((key, value))
    if has_id and not explicit_source:
        out.append(("source", source or "cloud"))
    return urlencode(out)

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
        self._user_refresh_inflight = False
        self._user_refresh_not_before = 0.0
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

    def _store_device_token(self, data):
        """云端响应携带 device token（新协议）时收下并清除会话 Cookie 残留。"""
        try:
            token = str((data or {}).get("device_token") or "")
            if not token:
                return False
            self.set_setting("cloud_device_token", token)
            self.delete_setting("cloud_session_id")
            self.delete_setting("cloud_cookie_name")
            return True
        except Exception:
            return False

    def _cloud_http_once(self, base: str, method: str, path: str, body: bytes, content_type: str,
                         timeout: float, with_session: bool):
        parsed = urlsplit(base)
        host = parsed.hostname or "localhost"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        prefix = parsed.path.rstrip("/")
        target_path = path if path.startswith("/") else "/" + path
        target = prefix + target_path
        headers = {"Accept": "application/json", "User-Agent": "EasyClassLocalCore/1.0",
                   "X-Client-Version": APP_VERSION}
        if content_type:
            headers["Content-Type"] = content_type
        # 凭证优先级：device token（新协议）> 会话 Cookie（旧云端兼容）
        cookie_name = self.get_setting("cloud_cookie_name") or "easycore_session"
        device_token = self.get_setting("cloud_device_token")
        if device_token:
            headers["Authorization"] = f"Bearer {device_token}"
        else:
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
    def _load_cached_user(self):
        """读取上次成功同步并落盘的云端用户（只读本地设置表，不访问云端）。"""
        try:
            raw = self.get_setting("cloud_user_json")
            if raw:
                user = json.loads(raw)
                if isinstance(user, dict):
                    return user
        except Exception:
            pass
        return None

    def _fallback_user(self):
        """云端不可达时的兜底：优先返回内存/落盘的最近用户，绝不把已登录账号改写成游客。"""
        with self._lock:
            cached = self._user_cache[1] if isinstance(self._user_cache, tuple) else None
        if isinstance(cached, dict):
            return dict(cached)
        cached = self._load_cached_user()
        if isinstance(cached, dict):
            return cached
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

    def cloud_connected(self):
        """云端当前是否可达：长连接在线，或最近一次 HTTP 探测成功（None 表示尚未探测）。"""
        link = self.cloud_link
        if link is not None and link.connected:
            return True
        return self._cloud_connected

    def cached_user(self):
        with self._lock:
            cached = self._user_cache[1] if isinstance(self._user_cache, tuple) else None
        if isinstance(cached, dict):
            return cached
        cached = self._load_cached_user()
        if isinstance(cached, dict):
            # 回填内存缓存（ts=0 表示尚未经云端验证），避免 /health 反复读数据库
            with self._lock:
                if self._user_cache[1] is None:
                    self._user_cache = (0.0, cached)
            return cached
        return dict(GUEST_USER)

    def health_payload(self):
        link = self.cloud_link
        user = self.cached_user()
        return {
            "status": "ok",
            "ok": True,
            "service": "easycore-local",
            "version": APP_VERSION,
            "port": self.port,
            "pid": os.getpid(),
            "tools": int(self._tools_count or 0),
            "cloud_base": self._cloud_base_fast(),
            # 离线时沿用最近一次同步的本地账号缓存，不把已登录账号判成未登录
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

    def _fetch_cloud_user(self, timeout: float = CLOUD_TIMEOUT):
        """向云端拉取当前用户并落盘。

        返回 (ok, user, rejected)：ok=True 表示云端给出了明确答复并已更新缓存；
        rejected=True 表示云端明确拒绝当前凭证（401/403）；其余失败一律视为网络/服务不可达，
        此时保留本地已有账号缓存，绝不改写成游客。
        """
        try:
            status, data = self._cloud_request("GET", "/api/user/info", timeout=timeout, hedge=True)
        except Exception as exc:  # noqa: BLE001
            self._last_cloud_error = str(exc)
            self._set_cloud_connected(False)
            log.warning("读取云端用户信息失败: %s", exc)
            return False, None, False
        if status in (401, 403):
            self._last_cloud_error = f"云端返回异常状态: {status}"
            self._set_cloud_connected(True)
            return False, None, True
        if status == 200 and isinstance(data, dict) and isinstance(data.get("user"), dict):
            self._last_cloud_error = None
            self._set_cloud_connected(True)
            user = data["user"]
            self._save_user(user)
            return True, user, False
        self._last_cloud_error = f"云端返回异常状态: {status}"
        return False, None, False

    def _clear_cloud_identity(self):
        """云端明确判定凭证失效时清理本地登录态并广播游客。"""
        self.delete_setting("cloud_device_token")
        self.delete_setting("cloud_session_id")
        self.delete_setting("cloud_cookie_name")
        self.delete_setting("cloud_user_json")
        with self._lock:
            self._user_cache = (0.0, None)
            self._user_refresh_not_before = 0.0
        self._publish_user(dict(GUEST_USER))

    def _refresh_user_async(self):
        """已有本地账号缓存时后台刷新云端登录态，避免离线/慢网阻塞请求线程。"""
        now = time.time()
        with self._lock:
            if self._user_refresh_inflight or now < self._user_refresh_not_before:
                return
            self._user_refresh_inflight = True

        def _worker():
            try:
                ok, _user, rejected = self._fetch_cloud_user(timeout=CLOUD_TIMEOUT)
                with self._lock:
                    if ok:
                        self._user_refresh_not_before = time.time() + USER_REFRESH_TTL
                    elif rejected:
                        self._user_refresh_not_before = 0.0
                    else:
                        self._user_refresh_not_before = time.time() + USER_REFRESH_FAIL_COOLDOWN
                if rejected:
                    self._clear_cloud_identity()
            except Exception:
                log.exception("后台刷新云端用户失败")
                with self._lock:
                    self._user_refresh_not_before = time.time() + USER_REFRESH_FAIL_COOLDOWN
            finally:
                with self._lock:
                    self._user_refresh_inflight = False

        threading.Thread(target=_worker, name="easycore-user-refresh", daemon=True).start()

    def get_user(self, force: bool = False, use_link: bool = True):
        """返回云端当前用户。

        云端不可达时返回最近一次同步的账号（内存缓存优先，其次落盘的 cloud_user_json），
        不把已登录账号改写成游客；只有云端明确返回游客、凭证被拒绝或主动登出时才切回游客。
        """
        now = time.time()
        with self._lock:
            ts, cached = self._user_cache
            if cached is None:
                disk_user = self._load_cached_user()
                if isinstance(disk_user, dict):
                    cached = disk_user
                    ts = 0.0
                    self._user_cache = (ts, cached)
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
            if cached is not None:
                # 已有本地账号：立即返回缓存并触发后台刷新，离线时界面不再等待网络超时
                self._refresh_user_async()
                return cached

        if not force:
            # 本地没有任何账号缓存（首次启动）：先同步获取一次，同时领取云端游客会话
            with self._lock:
                if self._user_refresh_inflight or now < self._user_refresh_not_before:
                    return self._fallback_user()
                self._user_refresh_inflight = True
            try:
                ok, user, rejected = self._fetch_cloud_user(timeout=CLOUD_TIMEOUT)
            finally:
                with self._lock:
                    self._user_refresh_inflight = False
        else:
            ok, user, rejected = self._fetch_cloud_user(timeout=CLOUD_TIMEOUT)
        if ok:
            with self._lock:
                self._user_refresh_not_before = time.time() + USER_REFRESH_TTL
            return user
        if rejected:
            self._clear_cloud_identity()
            return dict(GUEST_USER)
        with self._lock:
            self._user_refresh_not_before = time.time() + USER_REFRESH_FAIL_COOLDOWN
        return self._fallback_user()

    def invalidate_user_cache(self):
        with self._lock:
            self._user_cache = (0.0, None)
            self._user_refresh_not_before = 0.0

    def _notify_link_session_changed(self):
        link = self.cloud_link
        if link is not None:
            try:
                link.on_session_changed()
            except Exception:
                pass

    @staticmethod
    def _safe_next_path(raw) -> str:
        text = str(raw or "").strip()
        if not text.startswith("/") or text.startswith("//") or "://" in text or "\\" in text:
            return "/"
        if any(ch in text for ch in ("\r", "\n")):
            return "/"
        return text

    def cloud_login_url(self, next_path: str = None, login_method: str = None) -> str:
        state = secrets.token_urlsafe(24)
        self.set_setting("cloud_login_state", state)
        self.set_setting("cloud_login_state_at", str(time.time()))
        # 默认登录完成后回到账号中心（/account.html）；控制台登录会显式传入 next
        self.set_setting("cloud_login_next", self._safe_next_path(next_path) if next_path else "/account.html")
        self.invalidate_user_cache()
        callback = f"http://127.0.0.1:{self.port}/api/cloud/auth/callback"
        # 云端 /desktop-login 默认走 SSO；子用户与设备授权由本地账户页 + 本地后端代理完成。
        query = urlencode({"redirect": callback, "state": state})
        # 登录入口优先使用主站；主站探测超时/不可达时自动切换备用站。
        # SSO 授权 URL 的 redirect_uri 与登录成功回调的域名改写由 Webview 导航拦截处理。
        ordered_bases = cloud.ordered_bases()
        login_base = ordered_bases[0] if ordered_bases else (cloud.active_base() or cloud.primary_base() or self._cloud_base())
        if len(ordered_bases) > 1 and login_base.rstrip("/") == ordered_bases[0].rstrip("/"):
            if not _probe_cloud_login_base(login_base, timeout=2.5):
                backup_base = ordered_bases[1]
                log.warning("云端主站登录页探测超时/不可达，切换备用站：%s -> %s", login_base, backup_base)
                try:
                    cloud.mark_failure(ordered_bases[0])
                except Exception:
                    pass
                login_base = backup_base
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
        # SSO 回调可能被改写到备用 CF 域名处理，授权码可能签发在备用站进程中：
        # 兑换时依次尝试登录入口所在站与其它云端站，直到某个站成功消费该一次性授权码。
        bases_to_try = []
        for cand in [login_base, *paths.cloud_bases(), cloud.active_base(), cloud.primary_base()]:
            cand = str(cand or "").rstrip("/")
            if cand and cand not in bases_to_try:
                bases_to_try.append(cand)
        status, data = 0, None
        last_message = "云端授权失败"
        for base in bases_to_try:
            try:
                status, data = self._cloud_request(
                    "POST", "/api/desktop-auth/exchange", payload={"code": code}, timeout=CLOUD_TIMEOUT,
                    with_session=False, prefer_base=base,
                )
            except Exception as exc:  # noqa: BLE001
                last_message = str(exc) or last_message
                continue
            if status == 200 and isinstance(data, dict) and data.get("success"):
                break
            message = data.get("error") if isinstance(data, dict) else None
            if message:
                last_message = message
            # 码不存在/失效等业务错误时继续尝试备用站（可能由备用站签发）
        if status != 200 or not isinstance(data, dict) or not data.get("success"):
            raise ValueError(last_message or "云端授权失败")
        user = data.get("user") if isinstance(data.get("user"), dict) else None
        if self._store_device_token(data):
            # 新协议：云端签发了专用 device token，本地不再持有任何会话 Cookie
            pass
        else:
            # 旧云端兼容：仍是 session_id + cookie_name
            session_id = str(data.get("session_id") or "")
            cookie_name = str(data.get("cookie_name") or "easycore_session")
            if not session_id or not user:
                raise ValueError("云端授权响应不完整")
            self.set_setting("cloud_cookie_name", cookie_name)
            self.set_setting("cloud_session_id", session_id)
        if not user:
            raise ValueError("云端授权响应不完整")
        self._save_user(user)
        self.delete_setting("cloud_login_state")
        self.delete_setting("cloud_login_state_at")
        self.delete_setting("cloud_login_base")
        # cloud_login_next 由回调路由消费后清除
        try:
            (paths.runtime_dir() / "cloud_login_base.json").unlink(missing_ok=True)
        except Exception:
            pass
        log.info("云端账号登录成功：%s (%s)", user.get("username"), user.get("user_id"))
        self._notify_link_session_changed()
        return user

    def _adopt_cloud_session(self, fallback_user=None):
        """云端已通过 Set-Cookie / device token 下发新会话后，同步本地缓存的云端用户信息。"""
        self._prefer_http_next = True
        ok, user, _rejected = self._fetch_cloud_user(timeout=CLOUD_TIMEOUT)
        if not ok:
            user = None
        if (not isinstance(user, dict) or user.get("is_guest")) and isinstance(fallback_user, dict):
            raw = dict(fallback_user)
            uid = raw.get("user_id", raw.get("id", 0))
            name = raw.get("name") or raw.get("display_name") or raw.get("username") or "用户"
            user = {
                "user_id": uid,
                "id": uid,
                "name": name,
                "username": raw.get("username") or "",
                "email": raw.get("email"),
                "avatar_url": None,
                "is_guest": False,
                "is_sub": bool(raw.get("is_sub", False)),
            }
            self._save_user(user)
        if not isinstance(user, dict):
            user = self._fallback_user()
        if isinstance(user, dict) and not user.get("is_guest"):
            with self._lock:
                self._user_refresh_not_before = time.time() + USER_REFRESH_TTL
        self._notify_link_session_changed()
        return user

    def cloud_login_subuser(self, username, password):
        """子用户登录：本地后端代调云端 /api/sub-auth/login 并捕获云端会话 Cookie。"""
        username = str(username or "").strip()
        password = str(password or "")
        if not username or not password:
            raise ValueError("请输入用户名和密码")
        status, data = self._cloud_request(
            "POST", "/api/sub-auth/login",
            payload={"username": username, "password": password},
            timeout=CLOUD_TIMEOUT, with_session=False,
        )
        if status != 200 or not isinstance(data, dict) or not data.get("success"):
            message = data.get("error") if isinstance(data, dict) else None
            raise ValueError(message or "用户名或密码错误")
        # 新协议：云端已签发 device token，收下并清除 Cookie 残留
        self._store_device_token(data)
        fallback = data.get("user") if isinstance(data.get("user"), dict) else None
        if fallback is not None:
            fallback = dict(fallback)
            fallback["is_sub"] = True
        user = self._adopt_cloud_session(fallback)
        log.info("云端子用户登录成功：%s", user.get("username"))
        return user

    def cloud_device_code(self):
        """设备授权登录第一步：代云端申请 6 位验证码。"""
        status, data = self._cloud_request(
            "POST", "/api/device-auth/code", payload={},
            timeout=CLOUD_TIMEOUT, with_session=False,
        )
        if status != 200 or not isinstance(data, dict) or not data.get("code") or not data.get("poll_token"):
            message = data.get("error") if isinstance(data, dict) else None
            raise ValueError(message or "获取验证码失败")
        return {
            "code": str(data.get("code")),
            "poll_token": str(data.get("poll_token")),
            "expires_in": int(data.get("expires_in", 300) or 300),
        }

    def cloud_device_poll(self, code, token):
        """设备授权登录轮询：已授权时捕获云端会话 Cookie 并同步用户信息。"""
        code = str(code or "").strip()
        token = str(token or "").strip()
        if not code or not token:
            return {"status": "invalid"}
        status, data = self._cloud_request(
            "POST", "/api/device-auth/poll",
            payload={"code": code, "token": token},
            timeout=CLOUD_TIMEOUT, with_session=False,
        )
        if not isinstance(data, dict):
            return {"status": "invalid"}
        state_value = str(data.get("status") or "")
        if state_value == "pending":
            return {"status": "pending", "expires_in": int(data.get("expires_in", 0) or 0)}
        if state_value != "approved":
            return {"status": "invalid"}
        # 新协议：云端已签发 device token，收下并清除 Cookie 残留
        self._store_device_token(data)
        fallback = data.get("user") if isinstance(data.get("user"), dict) else None
        user = self._adopt_cloud_session(fallback)
        log.info("云端设备授权登录成功：%s", user.get("username"))
        return {"status": "approved", "user": user}

    def cloud_logout(self):
        try:
            self._cloud_request("POST", "/api/logout", payload={}, timeout=CLOUD_TIMEOUT, with_session=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("云端登出请求失败: %s", exc)
        self.delete_setting("cloud_device_token")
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
    # ---------- 云端结构化 RPC 映射 ----------
    # 新协议：WS 上不再有 http 帧，固定的热点接口映射为专用 RPC 消息（云端直调
    # service 层）；未映射的路径自动改走 Bearer HTTP 直连，云端新增能力不被卡死。
    _RPC_FIXED_ACTIONS = {
        ("GET", "/api/cloud-lists/list"): "cloud_lists.list",
        ("GET", "/api/lists"): "lists.list",
        ("GET", "/api/prefixes"): "prefixes.list",
        ("GET", "/api/prefixes/default"): "prefixes.default",
        ("POST", "/api/prefixes"): "prefixes.create",
        ("POST", "/api/prefixes/block"): "prefixes.block",
        ("POST", "/api/prefixes/unblock"): "prefixes.unblock",
    }

    def _parse_query_params(self, query: str) -> dict:
        params = {}
        for chunk in (query or "").split("&"):
            if not chunk:
                continue
            name, _, value = chunk.partition("=")
            try:
                params[urllib.parse.unquote(name)] = urllib.parse.unquote(value)
            except Exception:
                params[name] = value
        return params

    def _rpc_for(self, method: str, path: str, query: str, body: bytes):
        """把 (method, path, query, body) 映射为 RPC 调用；未映射返回 None。"""
        clean = path.split("?", 1)[0].rstrip("/")
        action = self._RPC_FIXED_ACTIONS.get((method, clean))
        if action:
            params = self._parse_query_params(query)
            if method == "POST":
                try:
                    payload = json.loads(body.decode("utf-8")) if body else {}
                except Exception:
                    payload = {}
                if isinstance(payload, dict):
                    params.update(payload)
            return {"action": action, "params": params}
        # 动态形状：一次性 token 取名单（token 即凭证）
        if method == "GET" and clean == "/api/cloud-lists/pick":
            return {"action": "cloud_lists.pick",
                    "params": self._parse_query_params(query)}
        if method == "GET" and clean == "/api/cloud-lists/get_names":
            return {"action": "cloud_lists.get_names",
                    "params": self._parse_query_params(query)}
        # 动态形状：删除单条前缀
        if method == "DELETE" and clean.startswith("/api/prefixes/"):
            tail = clean[len("/api/prefixes/"):].strip("/")
            if tail.isdigit():
                return {"action": "prefixes.delete",
                        "params": {"prefix_id": int(tail)}}
        return None

    def cloud_forward(self, method: str, path: str, query: str = "", headers=None, body: bytes = b"",
                      timeout: float = CLOUD_TIMEOUT):
        method = method.upper()
        timeout = float(timeout or CLOUD_TIMEOUT)
        link = self.cloud_link
        # 易字数云端识别耗时可达 30s 以上：长连接会阻塞该连接的收发（心跳超时），
        # 这类长耗时请求直接走 Bearer HTTP 并延长读写超时。
        long_running_text = path.rstrip("/") == "/api/text-counter/count" and timeout > 30.0
        if link is not None and link.connected and not long_running_text:
            rpc_call = self._rpc_for(method, path, query, body or b"")
            if rpc_call is not None:
                try:
                    result = link.rpc(rpc_call["action"], rpc_call["params"], timeout=timeout)
                    raw = json.dumps(result.get("body") or {}, ensure_ascii=False).encode("utf-8")
                    return {
                        "status": int(result.get("status") or 500),
                        "headers": {"Content-Type": "application/json; charset=utf-8"},
                        "body": raw,
                    }
                except TimeoutError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.warning("云端 RPC 失败，回退 Bearer HTTP：%s", exc)
            else:
                log.debug("未映射 RPC 的云端路径，走 Bearer HTTP：%s %s", method, path)
        if link is not None:
            link.http_fallbacks += 1
        headers = headers or {}
        content_type = headers.get("Content-Type")
        target = path + (("?" + query) if query else "")
        status, out_headers, raw = self._cloud_http_raw(
            method, target, body=body or b"", content_type=content_type, timeout=timeout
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
        # 桌面端本地 EasyCore 首页直接就是管理控制台
        return redirect("/console")

    @app.route("/account.html")
    @app.route("/account")
    def account_page():
        from flask import send_from_directory

        return send_from_directory(web_dir, "account.html")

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
        return jsonify({"success": True, "user": user, "cloud_connected": state.cloud_connected()})

    @app.route("/api/user")
    def user():
        return jsonify(state.get_user())

    @app.route("/api/cloud/login")
    def cloud_login():
        try:
            next_path = request.args.get("next") or ""
            return redirect(state.cloud_login_url(next_path))
        except Exception as exc:  # noqa: BLE001
            return redirect("/account.html?error=" + quote(f"无法发起云端登录：{exc}"))

    @app.route("/api/cloud/login/subuser", methods=["POST"])
    def cloud_login_subuser():
        payload = request.get_json(silent=True) or {}
        try:
            user = state.cloud_login_subuser(payload.get("username"), payload.get("password"))
            return jsonify({"success": True, "user": user})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": str(exc)}), 400

    @app.route("/api/cloud/login/device/code", methods=["POST"])
    def cloud_login_device_code():
        try:
            return jsonify({"success": True, **state.cloud_device_code()})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": str(exc)}), 400

    @app.route("/api/cloud/login/device/poll", methods=["POST"])
    def cloud_login_device_poll():
        payload = request.get_json(silent=True) or {}
        try:
            result = state.cloud_device_poll(payload.get("code"), payload.get("token"))
            return jsonify({"success": True, **result})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "status": "invalid", "error": str(exc)}), 400

    @app.route("/api/cloud/auth/callback")
    def cloud_auth_callback():
        code = request.args.get("code") or ""
        state_value = request.args.get("state") or ""
        try:
            state.complete_cloud_login(code, state_value)
            next_path = state._safe_next_path(state.get_setting("cloud_login_next") or "/account.html")
            state.delete_setting("cloud_login_next")
            sep = "&" if "?" in next_path else "?"
            target = next_path + (sep + "login=success" if next_path != "/" else "?login=success")
            return redirect(target)
        except Exception as exc:  # noqa: BLE001
            state.delete_setting("cloud_login_next")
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
            raw_timeout = body_req.get("timeout")
            try:
                timeout = float(raw_timeout) if raw_timeout is not None else CLOUD_TIMEOUT
            except Exception:
                timeout = CLOUD_TIMEOUT
            timeout = max(5.0, min(300.0, timeout))
            result = state.cloud_forward(method, path, query, headers, body, timeout=timeout)
        except TimeoutError:
            return jsonify({"success": False, "error": f"云端请求超时({int(timeout)}s)"}), 504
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

    # ---------- 本地名单（数据统一存放在本地数据核的 lists.db，与计票/任务/积分/座位表共用） ----------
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
        try:
            items = localdata.local_lists_index(state)
        except Exception as exc:  # noqa: BLE001
            log.warning("读取本地名单失败: %s", exc)
            return jsonify({"success": False, "error": f"读取本地名单失败: {exc}"}), 503
        return jsonify({"success": True, "lists": items, "active_id": active_id})

    @app.route("/api/local-lists", methods=["POST"])
    def local_lists_create():
        body = request.get_json(silent=True) or {}
        try:
            detail = localdata.create_local_list(
                state,
                body.get("name"),
                names=body.get("names"),
                genders=body.get("genders"),
            )
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            log.warning("创建本地名单失败: %s", exc)
            return jsonify({"success": False, "error": f"创建本地名单失败: {exc}"}), 503
        return jsonify({"success": True, "list": detail})

    @app.route("/api/local-lists/active", methods=["GET"])
    def local_lists_active():
        try:
            detail = localdata.get_active_local_list(state)
        except Exception as exc:  # noqa: BLE001
            log.warning("读取激活本地名单失败: %s", exc)
            detail = None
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
        try:
            removed = localdata.delete_local_lists(state, ids)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": f"删除本地名单失败: {exc}"}), 503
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
        for list_id in ids:
            try:
                detail = localdata.get_local_list(state, list_id, require_active=True)
            except Exception:
                detail = None
            if detail:
                detail["active"] = active_id == int(list_id)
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
        try:
            detail = localdata.get_local_list(state, list_id, require_active=True)
        except Exception:
            detail = None
        if not detail:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        detail["active"] = active_id == list_id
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
        try:
            detail = localdata.get_local_list(state, list_id, require_active=True)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": f"读取本地名单失败: {exc}"}), 503
        if not detail:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        detail["active"] = _active_list_id() == list_id
        return jsonify({"success": True, "list": detail})

    @app.route("/api/local-lists/<int:list_id>", methods=["PUT"])
    def local_lists_update(list_id):
        body = request.get_json(silent=True) or {}
        try:
            detail = localdata.update_local_list(
                state,
                list_id,
                name=body.get("name") if "name" in body else None,
                names=body.get("names") if "names" in body else None,
                genders=body.get("genders") if "genders" in body else None,
            )
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": f"更新本地名单失败: {exc}"}), 503
        if not detail:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        return jsonify({"success": True, "list": detail})

    @app.route("/api/local-lists/<int:list_id>", methods=["DELETE"])
    def local_lists_delete(list_id):
        active_id = _active_list_id()
        try:
            ok = localdata.delete_local_list(state, list_id)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": f"删除本地名单失败: {exc}"}), 503
        if active_id == list_id:
            _set_active_list_id(None)
        if not ok:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        return jsonify({"success": True})

    @app.route("/api/local-lists/<int:list_id>/use", methods=["POST"])
    def local_lists_use(list_id):
        try:
            detail = localdata.use_local_list(state, list_id)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": f"切换本地名单失败: {exc}"}), 503
        if not detail:
            return jsonify({"success": False, "error": "名单不存在"}), 404
        return jsonify({"success": True, "list": detail})

    # ---------- 播报前缀（云端优先，失败回退本地 EasyCore 缓存；全桌面共用） ----------
    def _cloud_prefix_raw(method, path, payload=None, query=""):
        """请求云端前缀接口，返回 (status, data)，异常直接抛出。"""
        body = b""
        headers = {}
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        result = state.cloud_forward(method, path, query, headers, body)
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
        return status, data

    def _refresh_personal_prefix_cache():
        try:
            st, fresh = _cloud_prefix_raw("GET", "/api/prefixes")
        except Exception:
            return
        if st == 200 and isinstance(fresh, dict) and fresh.get("success") is not False:
            prefix_cache.set_personal(fresh)

    def _forward_prefix_api(method, path, payload=None, query="", refresh_personal=False):
        try:
            status, data = _cloud_prefix_raw(method, path, payload, query)
        except TimeoutError:
            return jsonify({"success": False, "error": "云端请求超时"}), 504
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": f"云端请求失败: {exc}"}), 502
        if (
            refresh_personal
            and status in (200, 201)
            and isinstance(data, dict)
            and data.get("success") is not False
        ):
            # 写操作成功后尽力刷新个人前缀缓存，失败则保留旧缓存
            _refresh_personal_prefix_cache()
        return jsonify(data), status

    @app.route("/api/local-prefixes", methods=["GET"])
    def local_prefixes_get():
        try:
            status, data = _cloud_prefix_raw("GET", "/api/prefixes")
        except TimeoutError:
            status, data = 504, {"success": False, "error": "云端请求超时"}
        except Exception as exc:  # noqa: BLE001
            status, data = 502, {"success": False, "error": f"云端请求失败: {exc}"}
        if status == 200 and isinstance(data, dict) and data.get("success") is not False:
            prefix_cache.set_personal(data)
            return jsonify(data), 200
        if status in (401, 403):
            # 未登录 / 无权限：原样透传且不覆盖缓存
            return jsonify(data), status
        cached = prefix_cache.get_personal()
        if isinstance(cached, dict):
            payload = dict(cached)
            payload["cached"] = True
            return jsonify(payload), 200
        return jsonify(data), status

    @app.route("/api/local-prefixes/default", methods=["GET"])
    def local_prefixes_default():
        try:
            status, data = _cloud_prefix_raw("GET", "/api/prefixes/default")
        except TimeoutError:
            status, data = 504, {"success": False, "error": "云端请求超时"}
        except Exception as exc:  # noqa: BLE001
            status, data = 502, {"success": False, "error": f"云端请求失败: {exc}"}
        if status == 200 and isinstance(data, dict) and data.get("success") is not False:
            prefix_cache.set_default(data)
            return jsonify(data), 200
        cached = prefix_cache.get_default()
        if isinstance(cached, dict):
            payload = dict(cached)
            payload["cached"] = True
            return jsonify(payload), 200
        return jsonify(data), status

    @app.route("/api/local-prefixes/broadcast", methods=["GET"])
    def local_prefixes_broadcast():
        # 1) 云端个人前缀
        try:
            status, data = _cloud_prefix_raw("GET", "/api/prefixes")
        except Exception:
            status, data = 0, None
        if status == 200 and isinstance(data, dict) and data.get("success") is not False:
            prefix_cache.set_personal(data)
            texts = prefix_cache.broadcast_texts_from_personal(data)
            if texts:
                return jsonify({"success": True, "prefixes": texts, "source": "cloud_personal"})
        # 2) 云端系统默认前缀
        try:
            status, data = _cloud_prefix_raw("GET", "/api/prefixes/default")
        except Exception:
            status, data = 0, None
        if status == 200 and isinstance(data, dict) and data.get("success") is not False:
            prefix_cache.set_default(data)
            prefixes = prefix_cache.broadcast_texts_from_default(data)
            if prefixes:
                return jsonify({"success": True, "prefixes": prefixes, "source": "cloud_default"})
        # 3) 缓存个人前缀
        cached_personal = prefix_cache.get_personal()
        if isinstance(cached_personal, dict):
            texts = prefix_cache.broadcast_texts_from_personal(cached_personal)
            if texts:
                return jsonify(
                    {"success": True, "prefixes": texts, "source": "cache_personal", "cached": True}
                )
        # 4) 缓存系统默认前缀
        cached_default = prefix_cache.get_default()
        if isinstance(cached_default, dict):
            prefixes = prefix_cache.broadcast_texts_from_default(cached_default)
            if prefixes:
                return jsonify(
                    {"success": True, "prefixes": prefixes, "source": "cache_default", "cached": True}
                )
        return jsonify({"success": False, "error": "暂无可用前缀"})

    @app.route("/api/local-prefixes", methods=["POST"])
    def local_prefixes_add():
        body = request.get_json(silent=True) or {}
        return _forward_prefix_api(
            "POST", "/api/prefixes", {"text": body.get("text") or ""}, refresh_personal=True
        )

    @app.route("/api/local-prefixes/<int:prefix_id>", methods=["DELETE"])
    def local_prefixes_delete(prefix_id):
        return _forward_prefix_api(
            "DELETE", f"/api/prefixes/{int(prefix_id)}", refresh_personal=True
        )

    @app.route("/api/local-prefixes/block", methods=["POST"])
    def local_prefixes_block():
        body = request.get_json(silent=True) or {}
        return _forward_prefix_api(
            "POST", "/api/prefixes/block", {"md5": body.get("md5") or ""}, refresh_personal=True
        )

    @app.route("/api/local-prefixes/unblock", methods=["POST"])
    def local_prefixes_unblock():
        body = request.get_json(silent=True) or {}
        return _forward_prefix_api(
            "POST", "/api/prefixes/unblock", {"md5": body.get("md5") or ""}, refresh_personal=True
        )

    # ---------- 桌面端偏好设置（全局初选模式 / 各应用模式与设置） ----------
    GLOBAL_MODE_KEY = "desktop_global_mode_initial"

    def _app_key(app_id: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(app_id or ""))
        if not cleaned:
            raise ValueError("无效的应用标识")
        return cleaned.lower()

    def _read_app_settings(app_key: str) -> dict:
        raw = state.get_setting(f"desktop_app_settings_{app_key}")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _app_prefs_snapshot(app_id: str) -> dict:
        app_key = _app_key(app_id)
        return {
            "success": True,
            "app_id": app_id,
            "global_initial_mode": state.get_setting(GLOBAL_MODE_KEY) or None,
            "mode": state.get_setting(f"desktop_app_mode_{app_key}") or None,
            "settings": _read_app_settings(app_key),
        }

    @app.route("/api/app-prefs/<app_id>", methods=["GET"])
    def app_prefs_get(app_id):
        try:
            return jsonify(_app_prefs_snapshot(app_id))
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400

    @app.route("/api/app-prefs/<app_id>", methods=["POST"])
    def app_prefs_set(app_id):
        try:
            app_key = _app_key(app_id)
        except ValueError as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        body = request.get_json(silent=True) or {}
        if "global_initial_mode" in body:
            raw = body.get("global_initial_mode")
            if raw in ("local", "cloud"):
                state.set_setting(GLOBAL_MODE_KEY, raw)
            elif raw in (None, ""):
                state.delete_setting(GLOBAL_MODE_KEY)
            else:
                return jsonify({"success": False, "error": "无效的模式值"}), 400
        if "mode" in body:
            raw = body.get("mode")
            if raw in ("local", "cloud"):
                state.set_setting(f"desktop_app_mode_{app_key}", raw)
            elif raw in (None, ""):
                state.delete_setting(f"desktop_app_mode_{app_key}")
            else:
                return jsonify({"success": False, "error": "无效的模式值"}), 400
        if "settings" in body:
            if not isinstance(body.get("settings"), dict):
                return jsonify({"success": False, "error": "settings 必须是对象"}), 400
            merged = _read_app_settings(app_key)
            for k, v in body["settings"].items():
                key = re.sub(r"[^A-Za-z0-9_.-]", "", str(k))[:64]
                if not key:
                    continue
                if v is None:
                    merged.pop(key, None)
                else:
                    merged[key] = v
            state.set_setting(
                f"desktop_app_settings_{app_key}",
                json.dumps(merged, ensure_ascii=False),
            )
        return jsonify(_app_prefs_snapshot(app_id))

    # ---------- 本地数据核（复用云端 EasyCore 业务模块的本地单用户实例） ----------
    @app.route("/api/localdata/ensure", methods=["GET"])
    def localdata_ensure():
        try:
            info = localdata.ensure(state)
            return jsonify({"success": True, "port": info.get("port"), "pid": info.get("pid")})
        except Exception as exc:  # noqa: BLE001
            log.warning("本地数据核启动失败: %s", exc)
            return jsonify({"success": False, "error": f"本地数据核不可用: {exc}"}), 503

    @app.route("/api/localdata/forward", methods=["POST"])
    def localdata_forward():
        body_req = request.get_json(silent=True) or {}
        method = str(body_req.get("method") or "GET").upper()
        path = str(body_req.get("path") or "")
        query = str(body_req.get("query") or "")
        headers = body_req.get("headers") if isinstance(body_req.get("headers"), dict) else {}
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            return jsonify({"success": False, "error": "method not allowed"}), 405
        if not path.startswith("/api/") or ".." in path or "://" in path:
            return jsonify({"success": False, "error": "path not allowed"}), 403
        try:
            raw_body = body_req.get("body_b64") or ""
            data = base64.b64decode(raw_body) if raw_body else b""
        except Exception:
            return jsonify({"success": False, "error": "bad body"}), 400
        try:
            result = localdata.forward(method, path, query, headers, data, timeout=180.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("本地数据核转发失败 %s %s: %s", method, path, exc)
            return jsonify({"success": False, "error": f"本地数据核请求失败: {exc}"}), 502
        return jsonify({
            "success": True,
            "status": int(result.get("status") or 502),
            "headers": result.get("headers") or {},
            "body_b64": base64.b64encode(result.get("body") or b"").decode("ascii"),
        })

    # ---------- 桌面端云端管理控制台（复用云端 console.html，经本地代理访问云端） ----------
    def _console_file() -> Path:
        candidates = [Path(state.web_dir) / "console.html"]
        try:
            candidates.append(Path(state.web_dir).parents[3] / "EasyCore" / "public" / "console.html")
        except Exception:
            pass
        for cand in candidates:
            if cand.is_file():
                return cand
        return candidates[0]

    @app.route("/console")
    def desktop_console():
        console_path = _console_file()
        if not console_path.is_file():
            return ("管理控制台页面缺失", 404)
        try:
            html = console_path.read_text(encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            return (f"读取管理控制台页面失败: {exc}", 500)
        inject = '<script>window.__EASYCORE_DESKTOP_CONSOLE__=true;</script>\n<script src="/console-adapter.js"></script>'
        if "/console-adapter.js" not in html:
            # 适配脚本需在控制台主脚本（页面底部内联脚本）之前加载，
            # 才能拦截首屏（?tab=xxx 直达）发出的 fetch 请求并标记本地/云端来源。
            if "</head>" in html:
                html = html.replace("</head>", inject + "\n</head>", 1)
            elif "</body>" in html:
                html = html.replace("</body>", inject + "\n</body>", 1)
            else:
                html += "\n" + inject
        resp = Response(html, mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/console-adapter.js")
    def desktop_console_adapter():
        adapter = Path(state.web_dir) / "console_adapter.js"
        if not adapter.is_file():
            return ("", 404)
        resp = Response(adapter.read_text(encoding="utf-8"), mimetype="application/javascript")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/easycore/favicon.ico")
    def easycore_favicon():
        for cand in (Path(state.web_dir) / "favicon.ico", paths.resources_dir() / "logo.ico"):
            if cand.is_file():
                return send_from_directory(str(cand.parent), cand.name)
        return ("", 404)

    @app.route("/easycore/logo.png")
    def easycore_logo():
        for cand in (Path(state.web_dir) / "logo.png", paths.resources_dir() / "logo.png"):
            if cand.is_file():
                return send_from_directory(str(cand.parent), cand.name)
        return ("", 404)

    def _console_next_from_request() -> str:
        explicit = request.args.get("next")
        if explicit:
            return state._safe_next_path(explicit)
        ref = request.headers.get("Referer") or ""
        if ref:
            try:
                parts = urlsplit(ref)
                if parts.path.startswith("/console"):
                    target = parts.path + (("?" + parts.query) if parts.query else "")
                    return state._safe_next_path(target)
            except Exception:
                pass
        return "/console"

    @app.route("/easycore/login")
    def desktop_console_login():
        # 控制台点击登录先打开本地账号中心页（account.html，原 index.html），
        # 由账号中心页发起云端登录并在成功后携带 next 回到控制台。
        try:
            return redirect("/account.html?next=" + quote(_console_next_from_request(), safe=""))
        except Exception as exc:  # noqa: BLE001
            return redirect("/console?error=" + quote(f"无法发起云端登录：{exc}"))

    @app.route("/easycore/logout")
    def desktop_console_logout():
        try:
            state.cloud_logout()
        except Exception:
            pass
        return redirect("/console")

    @app.route("/easycore/", strict_slashes=False)
    def desktop_console_home():
        """管理控制台返回首页/登录后回跳都落到本地管理控制台。"""
        tab = str(request.args.get("tab") or "").strip().lower()
        if tab:
            return redirect("/console?tab=" + quote(tab))
        return redirect("/console")

    @app.route("/easycore/api/user", methods=["GET"])
    def desktop_console_user():
        try:
            user = state.get_user()
        except Exception:
            user = dict(GUEST_USER)
        payload = {
            "id": user.get("user_id", user.get("id", 0)),
            "username": user.get("username") or "guest",
            "email": user.get("email"),
            "display_name": user.get("name") or user.get("display_name") or user.get("username") or "游客",
            "is_guest": bool(user.get("is_guest", True)),
            "is_sub": bool(user.get("is_sub", False)),
            "can_manage_subs": False,
        }
        return jsonify(payload)

    @app.route("/easycore/api/logout", methods=["POST"])
    def desktop_console_api_logout():
        state.cloud_logout()
        return jsonify({"success": True})

    @app.route(
        "/easycore/api/<path:subpath>",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
    )
    def desktop_console_api_proxy(subpath):
        path = "/api/" + str(subpath or "").lstrip("/")
        if ".." in path or "://" in path or path.startswith("/api/cloud/") or path.startswith("/api/desktop"):
            return jsonify({"success": False, "error": "path not allowed"}), 403
        method = request.method.upper()
        body = request.get_data(cache=False) or b""
        headers = {}
        ct = request.headers.get("Content-Type")
        if ct:
            headers["Content-Type"] = ct
        data_source = request.headers.get("X-EC-Data-Source")
        if data_source:
            headers["X-EC-Data-Source"] = data_source
        query = request.query_string.decode("utf-8", "replace")
        try:
            status, out_headers, raw = console_bridge.handle(
                state, method, str(subpath or ""), query, headers, body
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("管理控制台代理失败 %s %s: %s", method, path, exc)
            return jsonify({"success": False, "error": f"管理控制台请求失败: {exc}"}), 502
        resp = Response(raw, status=int(status or 502))
        resp.headers["Content-Type"] = (out_headers or {}).get("Content-Type") or "application/json; charset=utf-8"
        if (out_headers or {}).get("Location"):
            resp.headers["Location"] = out_headers["Location"]
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------- 供本地 EasyCore 页面（名单管理模态等）显式访问云端 API（不合并本地数据） ----------
    @app.route(
        "/cloud-api/<path:subpath>",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
    )
    def local_page_cloud_proxy(subpath):
        path = "/api/" + str(subpath or "").lstrip("/")
        if ".." in path or "://" in path or path.startswith("/api/cloud/") or path.startswith("/api/desktop"):
            return jsonify({"success": False, "error": "path not allowed"}), 403
        method = request.method.upper()
        body = request.get_data(cache=False) or b""
        headers = {}
        ct = request.headers.get("Content-Type")
        if ct:
            headers["Content-Type"] = ct
        query = request.query_string.decode("utf-8", "replace")
        try:
            result = state.cloud_forward(method, path, query, headers, body)
        except TimeoutError:
            return jsonify({"success": False, "error": "云端请求超时"}), 504
        except Exception as exc:  # noqa: BLE001
            return jsonify({"success": False, "error": f"云端请求失败: {exc}"}), 502
        raw = result.get("body") or b""
        status = int(result.get("status") or 502)
        out_headers = result.get("headers") or {}
        resp = Response(raw, status=status)
        resp.headers["Content-Type"] = out_headers.get("Content-Type") or "application/json; charset=utf-8"
        if out_headers.get("Location"):
            resp.headers["Location"] = out_headers["Location"]
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------- 桌面对应工具页面（控制台里的“打开”动作经 Launcher 唤起桌面应用云模式） ----------
    LINK_APPS = {
        "/easycounter": ("EasyCounter", "易计票"),
        "/easytasks": ("EasyTasks", "易任务"),
        "/easyscore": ("EasyScore", "易积分"),
        "/easyseats": ("EasySeats", "易排座"),
        "/easytextcounter": ("EasyTextCounter", "易字数"),
    }

    def _handoff_html(app_id: str, app_name: str) -> str:
        app_js = json.dumps(app_id)
        name_js = json.dumps(app_name, ensure_ascii=False)
        return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>正在打开 {app_name}</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0f172a;color:#e2e8f0;font-family:-apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}
.card{{background:#1e293b;border:1px solid #334155;border-radius:14px;padding:28px 32px;max-width:420px;text-align:center}}
h1{{font-size:18px;margin:0 0 10px}} p{{font-size:13px;color:#94a3b8;line-height:1.7;margin:0}}
.btn{{display:inline-block;margin-top:16px;padding:8px 18px;border-radius:8px;background:#2563eb;color:#fff;text-decoration:none;font-size:13px}}
</style>
</head>
<body>
<div class="card">
  <h1 id="title">正在打开 {app_name}…</h1>
  <p id="desc">正在通过桌面端启动应用并载入所选数据。</p>
  <a class="btn" id="backBtn" href="/console" style="display:none">返回控制台</a>
</div>
<script>
(function(){{
  var appId = {app_js};
  var appName = {name_js};
  var titleEl = document.getElementById('title');
  var descEl = document.getElementById('desc');
  var backBtn = document.getElementById('backBtn');
  var query = (location.search || '').replace(/^\\?/, '');
  fetch('/api/apps/open', {{
    method: 'POST',
    credentials: 'include',
    headers: {{'Content-Type': 'application/json'}},
    body: JSON.stringify({{app_id: appId, query: query}})
  }}).then(function(res){{ return res.json().catch(function(){{ return {{}}; }}).then(function(data){{ return {{ok: res.ok, data: data}}; }}); }})
  .then(function(r){{
    if (r.ok && r.data && r.data.ok) {{
      titleEl.textContent = '已打开 ' + appName;
      descEl.textContent = '应用已启动，可返回控制台继续管理。';
      backBtn.style.display = 'inline-block';
    }} else {{
      titleEl.textContent = '打开 ' + appName + ' 失败';
      descEl.textContent = (r.data && r.data.error) || '请确认已安装该应用后重试。';
      backBtn.style.display = 'inline-block';
    }}
  }}).catch(function(err){{
    titleEl.textContent = '打开 ' + appName + ' 失败';
    descEl.textContent = String(err && err.message ? err.message : err);
    backBtn.style.display = 'inline-block';
  }});
}})();
</script>
</body>
</html>"""

    for _prefix, (_app_id, _app_name) in LINK_APPS.items():
        _endpoint = "desktop_handoff_" + _app_id

        def _make_handler(app_id=_app_id, app_name=_app_name):
            def _handler():
                resp = Response(_handoff_html(app_id, app_name), mimetype="text/html")
                resp.headers["Cache-Control"] = "no-store"
                return resp

            return _handler

        app.add_url_rule(
            _prefix,
            endpoint=_endpoint,
            view_func=_make_handler(),
            methods=["GET"],
            strict_slashes=False,
        )

    @app.route("/api/apps/open", methods=["POST"])
    def desktop_apps_open():
        body = request.get_json(silent=True) or {}
        app_id = str(body.get("app_id") or "").strip()
        allowed = {v[0] for v in LINK_APPS.values()}
        if app_id not in allowed:
            return jsonify({"ok": False, "error": "未知应用"}), 400
        query = str(body.get("query") or "")
        if ".." in query or len(query) > 2000:
            query = ""
        query = _normalize_handoff_query(query)
        state.set_setting(
            f"app_pending_open_{app_id}",
            json.dumps({"query": query, "ts": time.time()}, ensure_ascii=False),
        )
        try:
            from easyclass_sdk import launcher

            launcher.call("app.launch", {"package_id": app_id}, timeout=25.0)
        except Exception as exc:  # noqa: BLE001
            state.delete_setting(f"app_pending_open_{app_id}")
            log.warning("唤起桌面应用失败 %s: %s", app_id, exc)
            return jsonify({"ok": False, "error": f"无法启动应用（可能尚未安装）: {exc}"}), 400
        return jsonify({"ok": True})

    @app.route("/api/apps/launch-context", methods=["GET"])
    def desktop_apps_launch_context():
        app_id = str(request.args.get("app_id") or "").strip()
        allowed = {v[0] for v in LINK_APPS.values()}
        if app_id not in allowed:
            return jsonify({"ok": False, "error": "未知应用"}), 400
        key = f"app_pending_open_{app_id}"
        raw = state.get_setting(key)
        if not raw:
            return jsonify({"ok": True, "context": None})
        state.delete_setting(key)
        try:
            ctx = json.loads(raw)
            if not isinstance(ctx, dict):
                ctx = None
        except Exception:
            ctx = None
        return jsonify({"ok": True, "context": ctx})

    @app.route("/api/apps/open-console", methods=["POST"])
    def desktop_apps_open_console():
        body = request.get_json(silent=True) or {}
        tab = str(body.get("tab") or "").strip().lower()
        try:
            from easyclass_sdk import launcher

            launcher.call("console.open", {"tab": tab}, timeout=20.0)
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": f"无法打开管理控制台: {exc}"}), 500
        return jsonify({"ok": True})

    @app.route("/api/shutdown", methods=["POST"])
    def shutdown():
        return jsonify({"success": True, "message": "EasyCore 本地服务即将退出"})

    return app
