"""EasyClassWidgets IPC 客户端。"""
from . import ipc, paths, process


def call(method: str, params=None, timeout: float = 30.0):
    if not process.service_alive("widgets", timeout=0.8):
        process.ensure_service("widgets")
    info = paths.read_runtime("widgets")
    if not info:
        raise ipc.IpcError("EasyClassWidgets 未运行")
    return ipc.rpc_call(info["port"], method, params or {}, timeout=timeout)


def notify(title: str, message: str):
    return call("notify", {"title": title, "message": message}, timeout=8.0)


def open_file(title: str = "选择文件", directory: str = "", filters: str = ""):
    result = call(
        "open_file_dialog",
        {"title": title, "directory": directory, "filters": filters},
        timeout=600.0,
    )
    return (result or {}).get("path")
