"""Webview 工具会话客户端：持久 IPC、窗口描述维护与断线重连重放。"""
import json
import logging
import os
import socket
import threading
import time
import uuid

from . import ipc

log = logging.getLogger("easyclass.webview_client")


class WebviewSession:
    """工具与 EasyClassWebview 之间的长连接。

    - 通过 Launcher 申请会话令牌（默认 session_provider -> launcher.request_webview_session）
    - 维护期望窗口描述：desired[window_id] = descriptor
    - 断线（例如 Webview 重启）后自动经 Launcher 重新申请会话并重连，
      重连成功后重发窗口描述（服务端按 window_id 幂等 / 也会重放持久化描述）
    """

    def __init__(self, tool_id: str, on_event=None, session_provider=None, auto_reconnect: bool = True):
        self.tool_id = tool_id
        self.pid = os.getpid()
        self.on_event = on_event
        self.session_provider = session_provider
        self.auto_reconnect = auto_reconnect
        self.desired = {}
        self._desired_lock = threading.RLock()
        self._sock = None
        self._sock_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._pending = {}
        self._pending_lock = threading.Lock()
        self._connected = threading.Event()
        self._closing = False
        self._thread = None
        self.last_error = None

    # ---------- 对外 API ----------
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._closing = False
        self._thread = threading.Thread(target=self._run, name=f"webview-session-{self.tool_id}", daemon=True)
        self._thread.start()

    def stop(self):
        self._closing = True
        self._connected.clear()
        self._close_socket()
        self._fail_pending(ipc.IpcError("会话已关闭"))

    def is_connected(self) -> bool:
        return self._connected.is_set()

    def wait_connected(self, timeout: float = 20.0) -> bool:
        return self._connected.wait(timeout)

    def create_window(self, window_id: str, url: str, title: str, width: int = 1000, height: int = 700, **options):
        descriptor = {
            "window_id": window_id,
            "url": url,
            "title": title,
            "width": int(width),
            "height": int(height),
        }
        descriptor.update(options)
        with self._desired_lock:
            self.desired[window_id] = descriptor
        if self.is_connected():
            try:
                return self.request("window.create", descriptor, timeout=15.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("创建窗口请求失败（等待重连重放）: %s", exc)
                return None
        return None

    def update_window(self, window_id: str, **changes):
        with self._desired_lock:
            if window_id not in self.desired:
                return None
            self.desired[window_id].update(changes)
            descriptor = dict(self.desired[window_id])
        if self.is_connected():
            try:
                return self.request("window.create", descriptor, timeout=10.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("更新窗口请求失败: %s", exc)
        return None

    def forget_window(self, window_id: str):
        """仅从期望列表移除（窗口已被服务端关闭/淘汰时使用，不再发 IPC）。"""
        with self._desired_lock:
            self.desired.pop(window_id, None)

    def close_window(self, window_id: str):
        with self._desired_lock:
            self.desired.pop(window_id, None)
        if self.is_connected():
            try:
                return self.request("window.close", {"window_id": window_id}, timeout=8.0)
            except Exception:
                return None
        return None

    def focus_window(self, window_id: str):
        if self.is_connected():
            try:
                return self.request("window.focus", {"window_id": window_id}, timeout=5.0)
            except Exception:
                return None
        return None

    def get_windows(self):
        try:
            return self.request("window.list", {}, timeout=5.0)
        except Exception:
            return []

    def request(self, method: str, params=None, timeout: float = 10.0):
        if not self.is_connected():
            raise ipc.IpcError("Webview 未连接")
        rid = uuid.uuid4().hex
        evt = threading.Event()
        holder = {}
        with self._pending_lock:
            self._pending[rid] = (evt, holder)
        try:
            self._send({"id": rid, "method": method, "params": params or {}})
            if not evt.wait(timeout):
                raise ipc.IpcError(f"IPC 超时: {method}")
            if "error" in holder:
                raise ipc.IpcError(holder["error"])
            return holder.get("result")
        finally:
            with self._pending_lock:
                self._pending.pop(rid, None)

    # ---------- 内部 ----------
    def _send(self, obj):
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            sock = self._sock
            if sock is None:
                raise ipc.IpcError("连接已断开")
            sock.sendall(data)

    def _close_socket(self):
        with self._sock_lock:
            sock, self._sock = self._sock, None
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

    def _fail_pending(self, exc):
        with self._pending_lock:
            items = list(self._pending.items())
            self._pending.clear()
        for _, (evt, holder) in items:
            holder["error"] = str(exc)
            evt.set()

    def _provider(self):
        if self.session_provider:
            return self.session_provider()
        from . import launcher

        res = launcher.request_webview_session(self.tool_id, self.pid)
        return int(res["port"]), res["token"]

    def _run(self):
        attempt = 0
        while not self._closing:
            try:
                port, token = self._provider()
                sock = socket.create_connection(("127.0.0.1", int(port)), timeout=15.0)
                sock.settimeout(None)
                self._extra_lines = []
                with self._sock_lock:
                    if self._closing:
                        sock.close()
                        return
                    self._sock = sock
                # hello
                self._send(
                    {
                        "id": "hello",
                        "method": "hello",
                        "params": {
                            "role": "tool",
                            "token": token,
                            "tool_id": self.tool_id,
                            "pid": self.pid,
                            "restore": True,
                        },
                    }
                )
                hello_resp = self._read_message(sock)
                if not hello_resp or not hello_resp.get("ok"):
                    raise ipc.IpcError((hello_resp or {}).get("error") or "Webview 握手失败")
                self._connected.set()
                attempt = 0
                self._dispatch("connected", hello_resp.get("result") or {})
                # 必须先进入读循环再重放窗口描述，否则响应无人读取会导致请求超时
                threading.Thread(
                    target=self._replay_desired,
                    name=f"webview-replay-{self.tool_id}",
                    daemon=True,
                ).start()
                self._read_loop(sock)
                raise ipc.IpcError("连接断开")
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                self._connected.clear()
                self._close_socket()
                self._fail_pending(ipc.IpcError(str(exc)))
                if self._closing:
                    break
                self._dispatch("disconnected", {"reason": str(exc)})
                if not self.auto_reconnect:
                    break
                attempt += 1
                delay = min(0.4 * attempt, 2.0)
                time.sleep(delay)

    def _replay_desired(self):
        """连接建立后按期望描述补发窗口创建请求（服务端按 window_id 幂等）。"""
        with self._desired_lock:
            descriptors = list(self.desired.values())
        for desc in descriptors:
            if self._closing or not self.is_connected():
                return
            try:
                self.request("window.create", desc, timeout=15.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("重放窗口失败: %s", exc)

    def _read_message(self, sock):
        buf = bytearray()
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                raise ipc.IpcError("连接已关闭")
            buf.extend(chunk)
            idx = buf.find(b"\n")
            if idx >= 0:
                line = bytes(buf[:idx])
                rest = bytes(buf[idx + 1 :])
                # 极少数情况一次收到多行，塞回不现实；这里拆开逐条处理
                if rest.strip():
                    self._extra_lines = getattr(self, "_extra_lines", [])
                    for part in rest.split(b"\n"):
                        if part.strip():
                            self._extra_lines.append(part)
                return json.loads(line.decode("utf-8")) if line.strip() else None
            if len(buf) > 8 * 1024 * 1024:
                raise ipc.IpcError("消息过大")

    def _read_loop(self, sock):
        # 使用 makefile 简化流式读取；_read_message 仅用于握手阶段
        fh = sock.makefile("rb")
        extra = getattr(self, "_extra_lines", [])
        self._extra_lines = []
        try:
            for line in extra:
                self._handle_line(line)
            for line in fh:
                if not line.strip():
                    continue
                self._handle_line(line)
        except Exception:
            pass
        finally:
            try:
                fh.close()
            except Exception:
                pass

    def _handle_line(self, line):
        try:
            msg = json.loads(line.decode("utf-8"))
        except Exception:
            return
        if "event" in msg:
            self._dispatch(msg["event"], msg.get("data") or {})
            return
        rid = msg.get("id")
        with self._pending_lock:
            item = self._pending.get(rid)
        if not item:
            return
        evt, holder = item
        if msg.get("ok"):
            holder["result"] = msg.get("result")
        else:
            holder["error"] = msg.get("error") or "IPC 错误"
        evt.set()

    def _dispatch(self, event_name: str, data: dict):
        if not self.on_event:
            return
        try:
            self.on_event(event_name, data)
        except Exception:
            log.exception("on_event 回调异常: %s", event_name)
