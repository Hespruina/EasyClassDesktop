"""服务发现、端口分配与进程拉起。"""
import ctypes
import json
import os
import socket
import subprocess
import time
import urllib.request

from . import ipc, paths


def allocate_free_port() -> int:
    for _ in range(20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        if port >= 1024:
            return int(port)
    raise RuntimeError("无法分配端口")


def http_get_json(url: str, timeout: float = 1.5):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def http_post_json(url: str, payload: dict, timeout: float = 3.0):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def service_alive(name: str, timeout: float = 1.0) -> bool:
    info = paths.read_runtime(name)
    if not info or not info.get("port"):
        return False
    try:
        if name == "easycore":
            data = http_get_json(f"http://127.0.0.1:{info['port']}/health", timeout=timeout)
            return bool(data.get("ok") or data.get("status") == "ok")
        res = ipc.rpc_call(info["port"], "ping", {}, timeout=timeout)
        return isinstance(res, dict) and res.get("ok", True)
    except Exception:
        return False


def spawn_detached(exe_path, args=None, cwd=None, env=None) -> subprocess.Popen:
    exe = str(exe_path)
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(
        [exe, *(args or [])],
        cwd=str(cwd or os.path.dirname(exe) or "."),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )


def ensure_service(name: str, timeout: float = 30.0) -> dict:
    """确保常驻服务可用，返回其运行时信息（含 port/pid）。"""
    if service_alive(name):
        info = paths.read_runtime(name)
        if info:
            return info
    spec = paths.SERVICE_SPECS.get(name)
    if not spec:
        raise ValueError(f"未知服务: {name}")
    exe = paths.service_exe(name)
    if not exe.exists():
        raise FileNotFoundError(f"找不到服务程序: {exe}")
    spawn_detached(exe, spec.get("args") or [])
    deadline = time.time() + timeout
    while time.time() < deadline:
        if service_alive(name):
            info = paths.read_runtime(name)
            if info:
                return info
        time.sleep(0.25)
    raise TimeoutError(f"服务启动超时: {name}")


def ensure_launcher(timeout: float = 30.0) -> dict:
    return ensure_service("launcher", timeout=timeout)


class SingleInstance:
    """基于 Windows 命名互斥体的单实例守卫。"""

    def __init__(self, name: str):
        self.name = name
        self._handle = None
        self.already_running = False
        if os.name == "nt":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            handle = kernel32.CreateMutexW(None, False, f"Local\\{name}")
            self._handle = handle
            self.already_running = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS

    def release(self):
        if self._handle and os.name == "nt":
            try:
                ctypes.WinDLL("kernel32").CloseHandle(ctypes.c_void_p(self._handle))
            except Exception:
                pass
            self._handle = None


def kill_pid(pid: int) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=10,
            )
    except Exception:
        pass
