"""本地 WebSocket 广播中心（供易计票 / 易任务 / 易排座 / 易积分实时同步使用）。"""
from __future__ import annotations

import json
import threading
import uuid
from collections import defaultdict
from typing import Any, Dict, Optional, Set


class Peer:
    """一条 WebSocket 连接。"""

    def __init__(self, ws):
        self.ws = ws
        self.id = uuid.uuid4().hex[:12]
        self.device_id: Optional[str] = None
        self._lock = threading.Lock()

    def send(self, payload: Dict[str, Any]) -> bool:
        data = json.dumps(payload, ensure_ascii=False)
        with self._lock:
            try:
                self.ws.send(data)
                return True
            except Exception:
                return False


class Hub:
    def __init__(self):
        self._lock = threading.Lock()
        self._rooms: Dict[str, Set[Peer]] = defaultdict(set)

    def join(self, room: str, peer: Peer) -> None:
        with self._lock:
            self._rooms.setdefault(room, set()).add(peer)

    def leave(self, room: str, peer: Peer) -> None:
        with self._lock:
            bucket = self._rooms.get(room)
            if bucket:
                bucket.discard(peer)
                if not bucket:
                    self._rooms.pop(room, None)

    def leave_all(self, peer: Peer) -> None:
        with self._lock:
            empty = []
            for key, bucket in self._rooms.items():
                bucket.discard(peer)
                if not bucket:
                    empty.append(key)
            for key in empty:
                self._rooms.pop(key, None)

    def broadcast(self, room: str, payload: Dict[str, Any], *, exclude_conn_id: Optional[str] = None) -> int:
        with self._lock:
            peers = list(self._rooms.get(room) or ())
        sent = 0
        for peer in peers:
            if exclude_conn_id and peer.id == exclude_conn_id:
                continue
            if peer.send(payload):
                sent += 1
        return sent

    def send_to(self, peer: Peer, payload: Dict[str, Any]) -> bool:
        return peer.send(payload)


hub = Hub()


def task_room(channel: str, task_id: Any) -> str:
    return f"{channel}:task:{int(task_id)}"


def list_room(channel: str) -> str:
    return f"{channel}:list"
