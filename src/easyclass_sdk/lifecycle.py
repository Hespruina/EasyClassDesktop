"""核心进程生命周期协同。

用运行时目录里的退出意图标记协调所有常驻进程：
- 用户主动退出时先写入标记，互监线程看到标记后暂停拉起，避免“刚退出又被拉起来”；
- 标记带有效期，防止异常中断留下的陈旧标记长期阻塞后续启动；
- 新的用户会话由 Launcher 入口清理标记。
"""
import os
import time

from . import paths

SHUTDOWN_FILE = "shutdown.json"
SHUTDOWN_TTL = 30.0


def _marker_path():
    return paths.runtime_dir() / SHUTDOWN_FILE


def request_shutdown(reason: str = "", by_pid: int = None) -> None:
    """写入全局退出意图，通知所有核心进程停止互救并配合退出。"""
    try:
        paths.write_json_atomic(
            _marker_path(),
            {
                "requested_at": time.time(),
                "reason": str(reason or ""),
                "pid": int(by_pid if by_pid is not None else os.getpid()),
            },
        )
    except Exception:
        pass


def clear_shutdown() -> None:
    """清理退出意图（用户重新启动会话时调用）。"""
    marker = _marker_path()
    for _ in range(5):
        try:
            marker.unlink(missing_ok=True)
            return
        except Exception:
            time.sleep(0.05)
            try:
                if not marker.exists():
                    return
            except Exception:
                pass


def shutdown_state():
    """返回当前生效的退出意图；不存在或已过期时返回 None。"""
    data = paths.read_json(_marker_path())
    if not isinstance(data, dict):
        return None
    try:
        requested_at = float(data.get("requested_at") or 0)
    except Exception:
        return None
    if requested_at <= 0 or time.time() - requested_at > SHUTDOWN_TTL:
        return None
    return data


def is_shutting_down() -> bool:
    return shutdown_state() is not None
