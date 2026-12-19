"""去中心化核心进程互监互保。

Launcher / EasyCore / Widgets 等常驻核心进程互为对等守护者，各自启动后台巡检线程：
- 任一对端进程退出或健康检查持续失败，由其余存活的核心进程自动拉起；
- 没有单一中心守护进程，任意单个进程被杀都不会让保护失效；
- 对端运行时文件已存在（代表该服务属于当前会话）时才纳入巡检，避免启动阶段互相抢跑；
- 实际拉起统一走 process.ensure_service 的跨进程锁，多个守护者同时发现时也只拉起一份；
- 全局退出意图生效时暂停巡检，避免用户退出后服务又被拉起。
"""
import logging
import threading
import time

from . import lifecycle, paths, process

log = logging.getLogger("easyclass_sdk.supervision")

# 核心进程巡检拓扑：每个常驻核心进程监督其余核心进程及按需常驻的窗口服务
CORE_PEERS = {
    "launcher": ("easycore", "widgets", "webview"),
    "easycore": ("launcher", "widgets", "webview", "localdata"),
    "widgets": ("launcher", "easycore", "webview"),
}

_CHECK_INTERVAL = 1.5
_FIRST_CHECK_DELAY = 0.8
_HEALTH_TIMEOUT = 1.5
_UNHEALTHY_LIMIT = 2
_MAX_BACKOFF = 30.0

_threads = []
_stop_events = []
_started_services = set()
_guard = threading.Lock()


def _default_ensure(peer: str):
    return process.ensure_service(peer, timeout=25.0)


def _watch_loop(service: str, peer: str, ensure_fn, stop_evt: threading.Event):
    failures = 0
    expected = False
    next_try_at = 0.0
    if stop_evt.wait(_FIRST_CHECK_DELAY):
        return
    while not stop_evt.is_set():
        try:
            if lifecycle.is_shutting_down():
                failures = 0
                if stop_evt.wait(_CHECK_INTERVAL):
                    return
                continue
            if not expected:
                if not paths.runtime_file(peer).exists():
                    if stop_evt.wait(_CHECK_INTERVAL):
                        return
                    continue
                expected = True
            if process.service_alive(peer, timeout=_HEALTH_TIMEOUT):
                if failures:
                    log.info("互监[%s]：%s 已恢复健康", service, peer)
                failures = 0
                next_try_at = 0.0
                if stop_evt.wait(_CHECK_INTERVAL):
                    return
                continue
            # 对端不健康：进程已死立即判定；进程仍在但接口无响应需连续确认，避免误杀繁忙但正常的服务
            info = paths.read_runtime(peer)
            pid = int(info.get("pid") or 0) if info else 0
            dead = pid <= 0 or not process.pid_alive(pid)
            if not dead:
                failures += 1
                if failures < _UNHEALTHY_LIMIT:
                    if stop_evt.wait(_CHECK_INTERVAL):
                        return
                    continue
            if lifecycle.is_shutting_down():
                failures = 0
                if stop_evt.wait(_CHECK_INTERVAL):
                    return
                continue
            now = time.time()
            if next_try_at and now < next_try_at:
                if stop_evt.wait(min(_CHECK_INTERVAL, max(0.2, next_try_at - now))):
                    return
                continue
            log.warning("互监[%s]：检测到 %s 不可用（PID=%s），尝试自动拉起", service, peer, pid or "?")
            try:
                info = ensure_fn()
                log.info(
                    "互监[%s]：已自动拉起 %s（PID=%s，端口=%s）",
                    service,
                    peer,
                    (info or {}).get("pid"),
                    (info or {}).get("port"),
                )
                failures = 0
                next_try_at = 0.0
            except Exception as exc:  # noqa: BLE001
                failures += 1
                delay = min(_MAX_BACKOFF, float(2 ** min(failures, 5)))
                next_try_at = time.time() + delay
                log.warning(
                    "互监[%s]：自动拉起 %s 失败（%s），%.0fs 后重试",
                    service,
                    peer,
                    exc,
                    delay,
                )
        except Exception:
            log.exception("互监[%s] 巡检 %s 异常", service, peer)
            if stop_evt.wait(_CHECK_INTERVAL):
                return
        if stop_evt.wait(_CHECK_INTERVAL):
            return


def start_watchdog(service: str, peers=None, ensurers=None):
    """为当前核心进程启动对等互监线程（同一进程内幂等）。"""
    with _guard:
        if service in _started_services:
            return
        _started_services.add(service)
        peer_list = tuple(peers) if peers is not None else CORE_PEERS.get(service, ())
        stop_evt = threading.Event()
        _stop_events.append(stop_evt)
        started = []
        for peer in peer_list:
            if peer == service:
                continue
            ensure_fn = (ensurers or {}).get(peer) or (lambda p=peer: _default_ensure(p))
            thread = threading.Thread(
                target=_watch_loop,
                args=(service, peer, ensure_fn, stop_evt),
                name=f"supervise-{service}-{peer}",
                daemon=True,
            )
            thread.start()
            _threads.append(thread)
            started.append(peer)
        log.info("互监已启动：%s 监督 %s", service, ", ".join(started) or "（无）")


def stop_all():
    """停止本进程内所有互监线程（退出流程中调用）。"""
    with _guard:
        for evt in _stop_events:
            evt.set()
        _stop_events.clear()
        _threads.clear()
        _started_services.clear()
