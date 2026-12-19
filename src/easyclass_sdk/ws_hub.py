"""本地页面 WebSocket 事件推送中心：串行发送、断线自动清理。"""
import json
import logging
import queue
import threading

log = logging.getLogger("easyclass.ws_hub")


def encode_event(event: str, data=None) -> str:
    return json.dumps({"event": event, "data": data if data is not None else {}}, ensure_ascii=False)


class WsHub:
    def __init__(self):
        self._lock = threading.RLock()
        self._clients = {}  # id(ws) -> {"ws", "queue"}

    def add(self, ws, initial=None):
        """注册客户端；initial 为 [(event, data), ...]，会先于后续广播发送。"""
        q = queue.Queue(maxsize=500)
        for event, data in initial or []:
            try:
                q.put_nowait(encode_event(event, data))
            except queue.Full:
                break
        client = {"ws": ws, "queue": q}
        thread = threading.Thread(
            target=self._sender_loop,
            args=(ws, q),
            name="ws-hub-sender",
            daemon=True,
        )
        thread.start()
        with self._lock:
            self._clients[id(ws)] = client
        return client

    def remove(self, ws):
        with self._lock:
            client = self._clients.pop(id(ws), None)
        if client is not None:
            try:
                client["queue"].put_nowait(None)
            except Exception:
                pass

    def has_clients(self) -> bool:
        with self._lock:
            return bool(self._clients)

    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    def send_to(self, ws, event: str, data=None):
        msg = encode_event(event, data)
        with self._lock:
            client = self._clients.get(id(ws))
        if client is not None:
            self._enqueue(client, msg)

    def broadcast(self, event: str, data=None):
        with self._lock:
            clients = list(self._clients.values())
        if not clients:
            return
        msg = encode_event(event, data)
        for client in clients:
            self._enqueue(client, msg)

    def _enqueue(self, client, msg):
        try:
            client["queue"].put_nowait(msg)
        except queue.Full:
            # 客户端处理过慢时丢弃新消息，避免阻塞业务线程
            pass

    def _sender_loop(self, ws, q):
        while True:
            try:
                msg = q.get()
            except Exception:
                break
            if msg is None:
                break
            try:
                ws.send(msg)
            except Exception:
                with self._lock:
                    self._clients.pop(id(ws), None)
                break
