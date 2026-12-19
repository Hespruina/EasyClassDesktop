"""云端地址管理与主备自动切换。

主地址（阿里云）连接失败、超时或返回网关异常时，自动尝试备用地址；
备用地址生效期间每隔一段时间重新探测主地址，主地址恢复后自动切回。
"""
import http.client
import socket
import ssl
import threading
import time

from . import paths

PRIMARY_RETRY_INTERVAL = 60.0


class CloudUnavailableError(RuntimeError):
    """云端暂时不可用（连接失败或网关异常），可切换备用地址重试。"""


class CloudFailover:
    def __init__(self):
        self._lock = threading.Lock()
        self._active = ""
        self._retry_primary_at = 0.0

    def bases(self):
        return paths.cloud_bases()

    def ordered_bases(self):
        bases = self.bases()
        if len(bases) <= 1:
            return bases
        now = time.time()
        with self._lock:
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

    def mark_success(self, base):
        base = str(base or "").rstrip("/")
        bases = self.bases()
        with self._lock:
            self._active = base
            if bases and base == bases[0]:
                self._retry_primary_at = 0.0

    def mark_failure(self, base):
        base = str(base or "").rstrip("/")
        bases = self.bases()
        if base not in bases:
            return
        idx = bases.index(base)
        now = time.time()
        with self._lock:
            if idx + 1 < len(bases):
                self._active = bases[idx + 1]
                self._retry_primary_at = now + PRIMARY_RETRY_INTERVAL
            else:
                self._active = base
                self._retry_primary_at = 0.0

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

    def reset(self):
        with self._lock:
            self._active = ""
            self._retry_primary_at = 0.0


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


def mark_success(base):
    _manager.mark_success(base)


def mark_failure(base):
    _manager.mark_failure(base)


def run(attempt, retryable=None):
    return _manager.run(attempt, retryable)


def is_retryable(exc) -> bool:
    return is_retryable_error(exc)
