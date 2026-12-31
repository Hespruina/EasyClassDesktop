"""本地 EasyCore 与云端的专用 app WebSocket 长连接客户端。

职责：
- 常驻连接云端 `/api/desktop/ws`，每 20s 发送应用层心跳并接收云端用户信息（同步登录态）；
- 结构化 RPC：云名单 / 前缀等业务经专用消息类型直取（新协议，device token 鉴权）；
- 断线自动重连；云端凭证变化（登录/登出）后立即用新凭证重连。

凭证优先级：device token（Authorization: Bearer）> 会话 Cookie（旧云端兼容）。
"""
import base64
import json
import logging
import threading
import time
import uuid
from urllib.parse import urlsplit

from websockets.sync.client import connect as ws_connect

from easyclass_sdk import __version__, cloud, paths

log = logging.getLogger("easycore_local.cloud_link")

CLOUD_TIMEOUT = 15.0
WS_CONNECT_TIMEOUT = 8.0
WS_PING_TIMEOUT = 15.0
HEARTBEAT_INTERVAL = 20.0


class CloudLink:
    def __init__(self, state):
        self.state = state
        self._stop = threading.Event()
        self._reconnect_evt = threading.Event()
        self._ws = None
        self._ws_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._pending = {}
        self._pending_lock = threading.Lock()
        self._thread = None
        self._hb_thread = None
        self._connected = False
        self.last_pong = 0.0
        self.last_error = None
        self.heartbeats = 0
        self.pongs = 0
        self.requests_via_ws = 0
        self.http_fallbacks = 0
        self.started_at = 0.0
        self._current_base = ""

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._run, name="cloud-link", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._reconnect_evt.set()
        self._close_ws()

    def on_session_changed(self):
        """云端会话变化（登录/登出）后触发重连，使用新的会话 Cookie。"""
        self._reconnect_evt.set()
        self._close_ws()

    def _close_ws(self):
        with self._ws_lock:
            ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _ws_url(self, base: str = None) -> str:
        base = (base or cloud.active_base() or paths.load_config()["cloud_base"]).rstrip("/")
        parts = urlsplit(base)
        scheme = "wss" if parts.scheme == "https" else "ws"
        prefix = parts.path.rstrip("/")
        return f"{scheme}://{parts.netloc}{prefix}/api/desktop/ws"

    def _cookie_header(self):
        session_id = self.state.get_setting("cloud_session_id")
        if not session_id:
            return None
        cookie_name = self.state.get_setting("cloud_cookie_name") or "easycore_session"
        return f"{cookie_name}={session_id}"

    def _auth_headers(self):
        """握手头：device token 优先（新协议），回退会话 Cookie（旧云端兼容）。

        `X-Client-Version` 是新协议的强制标识：云端按它签发/校验桌面凭证，
        也用于双轨期观察与最低版本门禁。
        """
        headers = {"X-Client-Version": __version__}
        token = self.state.get_setting("cloud_device_token")
        if token:
            headers["Authorization"] = f"Bearer {token}"
            return headers
        cookie = self._cookie_header()
        if cookie:
            headers["Cookie"] = cookie
            return headers
        return None

    def _ensure_auth(self):
        headers = self._auth_headers()
        if headers:
            return headers
        # 没有任何云端凭证时先通过 HTTP 向云端领取游客会话（旧云端兼容路径）
        try:
            self.state.get_user(force=True, use_link=False)
        except Exception:
            pass
        return self._auth_headers()

    # ---------- 主循环 ----------
    def _run(self):
        backoff = 0.5
        while not self._stop.is_set():
            self._reconnect_evt.clear()
            ws = None
            try:
                headers = self._ensure_auth()
                if not headers:
                    raise RuntimeError("尚未取得云端凭证")
                last_exc = None
                for base in cloud.ordered_bases():
                    if self._stop.is_set():
                        break
                    try:
                        ws = ws_connect(
                            self._ws_url(base),
                            additional_headers=headers,
                            open_timeout=WS_CONNECT_TIMEOUT,
                            close_timeout=5,
                            ping_interval=20,
                            ping_timeout=WS_PING_TIMEOUT,
                            max_size=32 * 1024 * 1024,
                        )
                    except Exception as exc:  # noqa: BLE001
                        last_exc = exc
                        self.last_error = str(exc)
                        cloud.mark_failure(base)
                        log.info("云端 app WS 连接失败（%s）：%s", base, exc)
                        ws = None
                        continue
                    cloud.mark_success(base)
                    self._current_base = base
                    break
                if ws is None:
                    raise last_exc or RuntimeError("云端长连接未建立")
                with self._ws_lock:
                    self._ws = ws
                self._connected = True
                self.last_pong = time.time()
                self.last_error = None
                backoff = 0.5
                self._reconnect_evt.clear()
                hb = threading.Thread(target=self._heartbeat_loop, args=(ws,), name="cloud-link-hb", daemon=True)
                hb.start()
                self._hb_thread = hb
                while not self._stop.is_set():
                    if self._reconnect_evt.is_set():
                        break
                    try:
                        raw = ws.recv(timeout=1.0)
                    except TimeoutError:
                        continue
                    except Exception as exc:  # noqa: BLE001
                        self.last_error = str(exc)
                        break
                    self._handle_message(raw)
                try:
                    ws.close()
                except Exception:
                    pass
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                log.info("云端 app WS 连接失败：%s", exc)
            finally:
                self._fail_pending("云端长连接已断开")
                self._connected = False
                with self._ws_lock:
                    self._ws = None
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
            if self._stop.is_set():
                break
            self._reconnect_evt.wait(backoff)
            backoff = min(backoff * 1.6, 5.0)

    def _heartbeat_loop(self, ws):
        self._send_json(ws, {"type": "ping", "ts": int(time.time() * 1000)})
        while not self._stop.is_set() and self._connected:
            if self._ws is not ws:
                break
            if self._reconnect_evt.wait(HEARTBEAT_INTERVAL):
                break
            if not self._connected or self._ws is not ws:
                break
            if time.time() - self.last_pong > HEARTBEAT_INTERVAL * 3 + 5:
                self.last_error = "心跳超时"
                try:
                    ws.close()
                except Exception:
                    pass
                break
            self._send_json(ws, {"type": "ping", "ts": int(time.time() * 1000)})

    def _handle_message(self, raw):
        try:
            msg = json.loads(raw if isinstance(raw, str) else raw.decode("utf-8"))
        except Exception:
            return
        if not isinstance(msg, dict):
            return
        mtype = msg.get("type")
        if mtype == "welcome":
            self.last_pong = time.time()
            self.heartbeats += 1
            if "user" in msg:
                self.state.apply_link_user(msg.get("user"))
            return
        if mtype == "pong":
            self.last_pong = time.time()
            self.pongs += 1
            self.heartbeats += 1
            if "user" in msg:
                self.state.apply_link_user(msg.get("user"))
                if msg.get("session_valid") is False or msg.get("user") is None:
                    self._reconnect_evt.set()
            return
        if mtype == "user":
            self._resolve(msg.get("id"), {"user": msg.get("user")})
            return
        if mtype == "rpc_result":
            self.requests_via_ws += 1
            self._resolve(
                msg.get("id"),
                {
                    "status": int(msg.get("status") or 500),
                    "body": msg.get("body") if isinstance(msg.get("body"), dict) else {},
                },
            )
            return
        if mtype == "http_result":
            try:
                body = base64.b64decode(msg.get("body_b64") or "")
            except Exception:
                body = b""
            self.requests_via_ws += 1
            self._resolve(
                msg.get("id"),
                {
                    "status": int(msg.get("status") or 502),
                    "headers": msg.get("headers") or {},
                    "body": body,
                },
            )
            return
        if mtype == "error":
            rid = msg.get("id")
            if rid:
                self._resolve_error(rid, msg.get("error") or "云端返回错误")
            else:
                log.warning("云端 app WS 错误：%s", msg.get("error"))

    # ---------- RPC ----------
    def _send_json(self, ws, payload) -> bool:
        try:
            data = json.dumps(payload, ensure_ascii=False)
            with self._send_lock:
                ws.send(data)
            return True
        except Exception as exc:  # noqa: BLE001
            self.last_error = str(exc)
            return False

    def _resolve(self, rid, result):
        with self._pending_lock:
            item = self._pending.get(rid)
        if not item:
            return
        evt, holder = item
        holder["result"] = result
        evt.set()

    def _resolve_error(self, rid, message):
        with self._pending_lock:
            item = self._pending.get(rid)
        if not item:
            return
        evt, holder = item
        holder["error"] = message
        evt.set()

    def _fail_pending(self, message):
        with self._pending_lock:
            items = list(self._pending.values())
        for evt, holder in items:
            holder["error"] = message
            evt.set()

    def _call(self, payload, timeout: float = CLOUD_TIMEOUT):
        with self._ws_lock:
            ws = self._ws
        if not self._connected or ws is None:
            raise ConnectionError("云端长连接未建立")
        rid = uuid.uuid4().hex
        data = dict(payload)
        data["id"] = rid
        evt = threading.Event()
        holder = {}
        with self._pending_lock:
            self._pending[rid] = (evt, holder)
        try:
            if not self._send_json(ws, data):
                raise ConnectionError("云端长连接发送失败")
            if not evt.wait(timeout):
                raise TimeoutError(f"云端请求超时({int(timeout)}s)")
            if "error" in holder:
                raise ConnectionError(holder["error"])
            return holder.get("result")
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)

    def get_user(self, timeout: float = CLOUD_TIMEOUT):
        result = self._call({"type": "user.get"}, timeout=timeout)
        if isinstance(result, dict):
            return result.get("user")
        return None

    def request(self, method: str, path: str, query: str = "", headers=None, body: bytes = b"", timeout: float = CLOUD_TIMEOUT):
        """旧协议 http 帧（仅兼容未升级的云端站；新云端在 token 模式下会拒绝）。"""
        payload = {
            "type": "http",
            "method": method.upper(),
            "path": path,
            "query": query or "",
            "headers": headers or {},
            "body_b64": base64.b64encode(body or b"").decode("ascii"),
        }
        return self._call(payload, timeout=timeout)

    def rpc(self, action: str, params=None, timeout: float = CLOUD_TIMEOUT):
        """新协议结构化 RPC：返回 {"status": int, "body": dict}，失败抛异常。"""
        result = self._call(
            {"type": "rpc", "action": action, "params": params or {}},
            timeout=timeout,
        )
        if not isinstance(result, dict):
            raise ConnectionError("云端 RPC 响应格式错误")
        return result

    def status(self) -> dict:
        return {
            "connected": self._connected,
            "url": self._ws_url(),
            "heartbeats": self.heartbeats,
            "pongs": self.pongs,
            "requests_via_ws": self.requests_via_ws,
            "http_fallbacks": self.http_fallbacks,
            "last_pong": self.last_pong,
            "last_error": self.last_error,
            "heartbeat_interval": HEARTBEAT_INTERVAL,
        }
