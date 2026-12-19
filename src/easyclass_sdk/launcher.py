"""EasyClassLauncher IPC 客户端。"""
import os

from . import ipc, paths, process


def info():
    return paths.read_runtime("launcher")


def ensure(timeout: float = 30.0):
    return process.ensure_launcher(timeout=timeout)


def call(method: str, params=None, timeout: float = 10.0, ensure_running: bool = True):
    if ensure_running and not process.service_alive("launcher", timeout=0.8):
        ensure()
    info_now = info()
    if not info_now:
        raise ipc.IpcError("EasyClassLauncher 未运行")
    return ipc.rpc_call(info_now["port"], method, params or {}, timeout=timeout)


def show_launcher(timeout: float = 15.0):
    return call("launcher.show", {}, timeout=timeout)


def request_webview_session(tool_id: str, pid: int = None, timeout: float = 40.0):
    """向 Launcher 申请与 Webview 建立 IPC 的会话。

    返回 {"port": ..., "token": ..., "tool_id": ...}
    """
    return call(
        "webview.session",
        {"tool_id": tool_id, "pid": int(pid or os.getpid())},
        timeout=timeout,
    )


def ensure_service(name: str, timeout: float = 30.0):
    return call("service.ensure", {"name": name}, timeout=timeout)


def open_easycore(timeout: float = 40.0):
    return call("easycore.open", {}, timeout=timeout)


def open_console(tab: str = "", timeout: float = 40.0):
    """打开（或聚焦）本地 EasyCore 的云端数据管理控制台窗口。"""
    return call("console.open", {"tab": str(tab or "")}, timeout=timeout)


def launch_app(package_id: str, timeout: float = 40.0):
    """启动（或聚焦）已安装的桌面应用。"""
    return call("app.launch", {"package_id": package_id}, timeout=timeout)
