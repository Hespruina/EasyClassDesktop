"""AdministratorTool 本地 IPC 客户端与启动命令解析。"""
import os
import sys

from . import ipc, paths, process

RUNTIME_NAME = "administrator_tool"
TOOL_ID = "EasyClassAdministratorTool"


def info():
    return paths.read_runtime(RUNTIME_NAME)


def helper_command():
    """返回启动 AdministratorTool 的命令参数列表（不含提权参数）。"""
    exe = paths.core_exe(TOOL_ID)
    if exe.exists():
        return [str(exe)]
    root = paths.source_root()
    if root:
        entry = root / "packaging" / "entries" / "EasyClassAdministratorTool.py"
        if entry.is_file():
            return [sys.executable, str(entry)]
    return [str(exe)]


def service_alive(timeout: float = 1.0) -> bool:
    rt = info()
    if not rt or not rt.get("port"):
        return False
    pid = rt.get("pid")
    if pid and not process.pid_alive(pid):
        return False
    try:
        res = ipc.rpc_call(rt["port"], "ping", {}, timeout=timeout)
        return bool(isinstance(res, dict) and res.get("ok", True) and res.get("elevated", True))
    except Exception:
        return False


def call(method: str, params=None, timeout: float = 30.0, runtime=None):
    rt = runtime or info()
    if not rt or not rt.get("port"):
        raise ipc.IpcError("AdministratorTool 未运行")
    payload = dict(params or {})
    payload["token"] = str(rt.get("token") or "")
    return ipc.rpc_call(int(rt["port"]), method, payload, timeout=timeout)


def ensure(timeout: float = 3600.0):
    """经 Launcher 确保提权助手已运行（必要时触发 UAC），返回 runtime 信息。"""
    from . import launcher

    return launcher.call("admin.ensure", {}, timeout=timeout)


def ensure_and_call(method: str, params=None, timeout: float = 3600.0):
    rt = ensure(timeout=timeout)
    return call(method, params, timeout=timeout, runtime=rt)
