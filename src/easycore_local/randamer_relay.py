"""本地 EasyCore 驻留的易点名云端遥控 WS 中继。

只有本地 Randamer 页面接入（`/api/randamer/relay-ws` 有订阅者）时，中继才
连接云端 `/api/randamer/ws` 并申请遥控码；最后一个订阅者离开后经过空闲宽限
即断开云端连接并释放遥控码。Randamer 未启动/未安装时不会向云端申请任何 code，
也不会占用云端长连接。
"""
import json
import logging
import threading
import time
from urllib.parse import urlsplit

from websockets.sync.client import connect as ws_connect

from easyclass_sdk import cloud

log = logging.getLogger("easycore_local.randamer_relay")

CONNECT_TIMEOUT = 8.0
RECV_TIMEOUT = 1.0
# 最后一个本地订阅者断开后，保留云端连接与遥控码的空闲宽限（秒），
# 用于覆盖页面刷新/短暂重连；超时即断开云端并释放 code。
IDLE_GRACE = 20.0


class Subscriber:
    def __init__(self, ws):
        self.ws = ws
        self.lock = threading.Lock()
        self.alive = True

    def send(self, raw: str) -> bool:
        if not self.alive:
            return False
        with self.lock:
            if not self.alive:
                return False
            try:
                self.ws.send(raw)
                return True
            except Exception:
                self.alive = False
                return False

    def close(self):
        self.alive = False
        try:
            self.ws.close()
        except Exception:
            pass


class RandamerRelay:
    def __init__(self):
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._subs = {}  # id(sub) -> Subscriber
        self._ws = None
        self._connected = False
        self._connected_evt = threading.Event()
        self._wake = threading.Event()
        self._thread = None
        self._idle_since = None
        self.code = None

    # ---------- 生命周期 ----------
    def start(self):
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="randamer-relay", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        self._wake.set()
        self._connected_evt.set()
        self._close_ws()
        self._close_subscribers()

    def _close_ws(self):
        with self._lock:
            ws = self._ws
            self._ws = None
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _ws_url(self, base: str) -> str:
        parts = urlsplit(base.rstrip("/"))
        scheme = "wss" if parts.scheme == "https" else "ws"
        prefix = parts.path.rstrip("/")
        return f"{scheme}://{parts.netloc}{prefix}/api/randamer/ws"

    def _has_subscribers(self):
        with self._lock:
            return bool(self._subs)

    def _idle_expired(self):
        with self._lock:
            if self._subs:
                return False
            since = self._idle_since
        return since is not None and (time.time() - since) >= IDLE_GRACE

    def _run(self):
        backoff = 0.5
        while not self._stop.is_set():
            # 没有本地 Randamer 页面订阅时，不连接云端、不申请遥控码
            if not self._has_subscribers():
                self._wake.wait(0.5)
                self._wake.clear()
                backoff = 0.5
                continue
            ws = None
            try:
                bases = cloud.ordered_bases()
                if not bases:
                    raise RuntimeError("未配置云端地址")
                last_exc = None
                for base in bases:
                    if self._stop.is_set():
                        break
                    try:
                        ws = ws_connect(
                            self._ws_url(base),
                            open_timeout=CONNECT_TIMEOUT,
                            close_timeout=3,
                            ping_interval=None,
                            max_size=16 * 1024 * 1024,
                        )
                    except Exception as exc:  # noqa: BLE001
                        last_exc = exc
                        cloud.mark_failure(base)
                        log.info("易点名中继连接云端失败（%s）：%s", base, exc)
                        ws = None
                        continue
                    cloud.mark_success(base)
                    break
                if ws is None:
                    raise last_exc or RuntimeError("云端长连接未建立")
                if not self._has_subscribers():
                    # 连接期间页面已关闭：不申请遥控码
                    break
                with self._lock:
                    self._ws = ws
                self.code = None
                self._connected = True
                self._connected_evt.set()
                backoff = 0.5
                log.info("易点名云端遥控中继已连接")
                self._send_cloud_raw(json.dumps({"type": "get_code"}, ensure_ascii=False))
                while not self._stop.is_set():
                    if self._idle_expired():
                        log.info("易点名中继空闲，断开云端连接并释放遥控码")
                        break
                    try:
                        raw = ws.recv(timeout=RECV_TIMEOUT)
                    except TimeoutError:
                        continue
                    except Exception as exc:  # noqa: BLE001
                        log.info("易点名中继连接断开：%s", exc)
                        break
                    if isinstance(raw, bytes):
                        raw = raw.decode("utf-8", "replace")
                    self._handle_cloud_frame(raw)
            except Exception as exc:  # noqa: BLE001
                log.info("易点名中继连接异常：%s", exc)
            finally:
                self._connected = False
                self._connected_evt.clear()
                with self._lock:
                    self._ws = None
                if ws is not None:
                    try:
                        ws.close()
                    except Exception:
                        pass
                self.code = None
                self._close_subscribers()
            if self._stop.is_set():
                break
            time.sleep(backoff)
            backoff = min(backoff * 1.6, 3.0)

    # ---------- 云端帧处理 ----------
    def _send_cloud_raw(self, raw: str) -> bool:
        with self._lock:
            ws = self._ws
        if ws is None:
            return False
        try:
            with self._send_lock:
                ws.send(raw)
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("易点名中继发送云端失败：%s", exc)
            return False

    def _handle_cloud_frame(self, raw: str):
        try:
            data = json.loads(raw)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        mtype = data.get("type")
        if mtype == "ping":
            self._send_cloud_raw(json.dumps({"type": "pong", "ts": data.get("ts")}, ensure_ascii=False))
            return
        if mtype == "pong":
            return
        if mtype == "set_code" and data.get("code"):
            self.code = str(data["code"])
        elif mtype == "reconnect_success" and data.get("code"):
            self.code = str(data["code"])
        elif mtype == "code_refreshed" and data.get("new_code"):
            self.code = str(data["new_code"])
        elif mtype in ("reconnect_failed", "refuse_bcs_no_code_can_give"):
            self.code = None
            threading.Timer(1.5, self._request_new_code).start()
        self._broadcast(raw)

    def _request_new_code(self):
        if self._stop.is_set() or not self._connected or self.code:
            return
        self._send_cloud_raw(json.dumps({"type": "get_code"}, ensure_ascii=False))

    # ---------- 本地页面订阅 ----------
    def _broadcast(self, raw: str):
        with self._lock:
            subs = list(self._subs.values())
        for sub in subs:
            if not sub.send(raw):
                self.remove_subscriber(sub)

    def add_subscriber(self, ws):
        # 先把订阅者登记为“需求”，再按需拉起中继线程，避免线程在订阅者
        # 登记前看到空订阅而一直不连接云端。
        sub = Subscriber(ws)
        with self._lock:
            self._subs[id(sub)] = sub
            self._idle_since = None
        self.start()
        self._wake.set()
        self._connected_evt.wait(2.5)
        if not self._connected:
            self.remove_subscriber(sub)
            return None
        return sub

    def remove_subscriber(self, sub):
        if sub is None:
            return
        with self._lock:
            self._subs.pop(id(sub), None)
            if not self._subs and self._idle_since is None:
                self._idle_since = time.time()
        sub.alive = False

    def _close_subscribers(self):
        with self._lock:
            subs = list(self._subs.values())
            self._subs.clear()
            self._idle_since = None
        for sub in subs:
            sub.close()

    def handle_client_message(self, sub, raw):
        if sub is None:
            return
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        if not isinstance(raw, str):
            return
        try:
            data = json.loads(raw)
        except Exception:
            return
        if not isinstance(data, dict):
            return
        mtype = data.get("type")
        if mtype == "pong":
            return
        if mtype == "ping":
            sub.send(json.dumps({"type": "pong", "ts": data.get("ts")}, ensure_ascii=False))
            return
        if mtype == "get_code":
            if self.code:
                sub.send(json.dumps({"type": "set_code", "code": self.code}, ensure_ascii=False))
            # 尚无缓存码时忽略：中继连上云端时已发 get_code，拿到 set_code 会广播给订阅者
            return
        if self.code and mtype == "reconnect":
            sub.send(json.dumps({"type": "reconnect_success", "code": self.code}, ensure_ascii=False))
            return
        self._send_cloud_raw(raw)
