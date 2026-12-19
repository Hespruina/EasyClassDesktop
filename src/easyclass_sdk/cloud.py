"""云端地址管理与主备自动切换。

主地址（阿里云）连接失败、超时、返回网关异常或明显慢于备用地址时，自动切换备用地址；
备用地址生效期间每隔一段时间重新探测主地址，主地址恢复后自动切回。
主备切换状态写入 runtime/cloud_state.json，供桌面各组件进程共享。
"""
import http.client
import queue
import socket
import ssl
import threading
import time

from . import paths

PRIMARY_RETRY_INTERVAL = 60.0
SLOW_FAILOVER_RATIO = 0.5


class CloudUnavailableError(RuntimeError):
    """云端暂时不可用（连接失败或网关异常），可切换备用地址重试。"""


class CloudFailover:
    def __init__(self):
        self._lock = threading.Lock()
        self._active = ""
        self._retry_primary_at = 0.0
        self._updated_at = 0.0

    def bases(self):
        return paths.cloud_bases()

    def primary_base(self) -> str:
        bases = self.bases()
        return bases[0] if bases else ""

    def _state_file(self):
        try:
            return paths.runtime_dir() / "cloud_state.json"
        except Exception:
            return None

    def _sync_from_disk_locked(self):
        path = self._state_file()
        if not path:
            return
        data = paths.read_json(path, None)
        if not isinstance(data, dict):
            return
        try:
            updated = float(data.get("updated_at") or 0)
        except Exception:
            return
        if updated <= self._updated_at:
            return
        self._active = str(data.get("active") or "").rstrip("/")
        try:
            self._retry_primary_at = float(data.get("retry_primary_at") or 0)
        except Exception:
            self._retry_primary_at = 0.0
        self._updated_at = updated

    def _save_disk_locked(self):
        path = self._state_file()
        if not path:
            return
        try:
            paths.write_json_atomic(
                path,
                {
                    "active": self._active,
                    "retry_primary_at": self._retry_primary_at,
                    "updated_at": self._updated_at,
                },
            )
        except Exception:
            pass

    def ordered_bases(self):
        bases = self.bases()
        if len(bases) <= 1:
            return bases
        now = time.time()
        with self._lock:
            self._sync_from_disk_locked()
            active = self._active
            retry_at = self._retry_primary_at
        if active == bases[0]:
            return bases
        if active in bases and now < retry_at:
            return [active] + [b for b in bases if b != active]
        # 到达重试时间：优先再试主地址，失败后在同一次请求内回退备用地址
        order = [bases[0]]
        if active in bases and active not in order:
            order.append(active)
        for base in bases:
            if base not in order:
                order.append(base)
        return order

    def active_base(self):
        ordered = self.ordered_bases()
        return ordered[0] if ordered else ""

    def peek_active_base(self) -> str:
        """不加锁读取当前活跃云端地址（供健康检查等轻量路径使用）。"""
        base = self._active
        if base:
            return base
        try:
            bases = self.bases()
        except Exception:
            return ""
        return bases[0] if bases else ""

    def is_primary(self, base: str) -> bool:
        bases = self.bases()
        return bool(bases) and str(base or "").rstrip("/") == bases[0]

    def mark_success(self, base):
        base = str(base or "").rstrip("/")
        bases = self.bases()
        now = time.time()
        with self._lock:
            self._sync_from_disk_locked()
            self._active = base
            if bases and base == bases[0]:
                self._retry_primary_at = 0.0
            elif self._retry_primary_at <= now:
                # 明确切到备用地址后保持一段冷却时间，避免下一次请求立刻又打回主地址
                self._retry_primary_at = now + PRIMARY_RETRY_INTERVAL
            self._updated_at = now
            self._save_disk_locked()

    def mark_failure(self, base):
        base = str(base or "").rstrip("/")
        bases = self.bases()
        if base not in bases:
            return
        idx = bases.index(base)
        now = time.time()
        with self._lock:
            self._sync_from_disk_locked()
            if idx + 1 < len(bases):
                self._active = bases[idx + 1]
                self._retry_primary_at = now + PRIMARY_RETRY_INTERVAL
            else:
                self._active = base
                self._retry_primary_at = 0.0
            self._updated_at = now
            self._save_disk_locked()

    def mark_slow(self, base):
        """某源可用但速度明显落后时，主动切到备用地址。"""
        base = str(base or "").rstrip("/")
        bases = self.bases()
        if len(bases) < 2 or base != bases[0]:
            return
        now = time.time()
        with self._lock:
            self._sync_from_disk_locked()
            self._active = bases[1]
            self._retry_primary_at = now + PRIMARY_RETRY_INTERVAL
            self._updated_at = now
            self._save_disk_locked()
        self.mark_success(bases[1])

    def run(self, attempt, retryable=None):
        """按主备顺序执行 attempt(base)，返回 (结果, 实际使用的 base)。"""
        check = retryable or is_retryable_error
        last_exc = None
        for base in self.ordered_bases():
            try:
                result = attempt(base)
            except Exception as exc:  # noqa: BLE001
                if not check(exc):
                    raise
                last_exc = exc
                self.mark_failure(base)
                continue
            self.mark_success(base)
            return result, base
        if last_exc is not None:
            raise last_exc
        raise CloudUnavailableError("未配置云端地址")

    def run_hedged(self, attempt, hedge_delay: float = 1.5, retryable=None):
        """并发对冲请求：先请求首选地址，超过 hedge_delay 仍未完成则同时请求备用地址，先成功者生效。"""
        check = retryable or is_retryable_error
        bases = self.ordered_bases()
        if not bases:
            raise CloudUnavailableError("未配置云端地址")
        if len(bases) == 1:
            return self.run(attempt, retryable=retryable)

        results = queue.Queue()
        threads = []

        def _worker(base):
            try:
                results.put(("ok", base, attempt(base)))
            except Exception as exc:  # noqa: BLE001
                results.put(("err", base, exc))

        def _start(base):
            t = threading.Thread(target=_worker, args=(base,), name=f"cloud-hedge-{len(threads)}", daemon=True)
            t.start()
            threads.append(t)

        _start(bases[0])
        next_idx = 1
        pending = 1
        last_exc = None
        while pending > 0:
            timeout = hedge_delay if next_idx < len(bases) else None
            try:
                status, base, payload = results.get(timeout=timeout)
            except queue.Empty:
                if next_idx < len(bases):
                    _start(bases[next_idx])
                    next_idx += 1
                    pending += 1
                    continue
                status, base, payload = results.get()
            pending -= 1
            if status == "ok":
                self.mark_success(base)
                return payload, base
            exc = payload
            if not check(exc):
                raise exc
            last_exc = exc
            self.mark_failure(base)
            if next_idx < len(bases):
                _start(bases[next_idx])
                next_idx += 1
                pending += 1
        if last_exc is not None:
            raise last_exc
        raise CloudUnavailableError("云端请求失败")

    def reset(self):
        with self._lock:
            self._active = ""
            self._retry_primary_at = 0.0
            self._updated_at = time.time()
            self._save_disk_locked()


def is_retryable_error(exc) -> bool:
    if isinstance(exc, CloudUnavailableError):
        return True
    if isinstance(
        exc,
        (
            ConnectionError,
            TimeoutError,
            socket.timeout,
            socket.gaierror,
            ssl.SSLError,
            http.client.HTTPException,
            OSError,
        ),
    ):
        return True
    try:
        import requests

        if isinstance(
            exc,
            (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
                requests.exceptions.SSLError,
                requests.exceptions.ProxyError,
                requests.exceptions.ChunkedEncodingError,
            ),
        ):
            return True
    except Exception:
        pass
    return False


_manager = CloudFailover()


def bases():
    return _manager.bases()


def ordered_bases():
    return _manager.ordered_bases()


def active_base():
    return _manager.active_base()


def peek_active_base() -> str:
    return _manager.peek_active_base()


def primary_base() -> str:
    return _manager.primary_base()


def is_primary(base: str) -> bool:
    return _manager.is_primary(base)


def mark_success(base):
    _manager.mark_success(base)


def mark_failure(base):
    _manager.mark_failure(base)


def mark_slow(base):
    _manager.mark_slow(base)


def run(attempt, retryable=None):
    return _manager.run(attempt, retryable)


def run_hedged(attempt, hedge_delay: float = 1.5, retryable=None):
    return _manager.run_hedged(attempt, hedge_delay=hedge_delay, retryable=retryable)


def is_retryable(exc) -> bool:
    return is_retryable_error(exc)
