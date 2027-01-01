"""服务发现、端口分配与进程拉起。"""
import contextlib
import ctypes
import json
import logging
import os
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from . import ipc, lifecycle, paths

log = logging.getLogger("easyclass_sdk.process")
_STILL_ACTIVE = 259
_PROCESS_LOCKS = {}
_PROCESS_LOCKS_GUARD = threading.Lock()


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


def _pid_alive(pid) -> bool:
    """判断进程是否仍存活。"""
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
        kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, 0, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == _STILL_ACTIVE
            return True
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


pid_alive = _pid_alive


def wait_pid_exit(pid: int, timeout: float) -> bool:
    return _wait_pid_exit(pid, timeout)


def service_alive(name: str, timeout: float = 1.0) -> bool:
    info = paths.read_runtime(name)
    if not info or not info.get("port"):
        return False
    pid = info.get("pid")
    if pid and not _pid_alive(pid):
        return False
    try:
        if name in ("easycore", "localdata"):
            data = http_get_json(f"http://127.0.0.1:{info['port']}/health", timeout=timeout)
            return bool(data.get("ok") or data.get("status") == "ok")
        res = ipc.rpc_call(info["port"], "ping", {}, timeout=timeout)
        return isinstance(res, dict) and res.get("ok", True)
    except Exception:
        return False


def record_test_pid(pid) -> None:
    """人工测试模式下记录所有派生进程 PID，便于测试结束时完整清理。"""
    path = os.environ.get("EASYCLASS_TEST_PID_FILE")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(f"{int(pid)}\n")
    except Exception:
        pass


def _stdio_log_file(log_name):
    log_dir = os.environ.get("EASYCLASS_TEST_STDIO_LOG_DIR")
    if not log_dir:
        return None
    try:
        folder = Path(log_dir)
        folder.mkdir(parents=True, exist_ok=True)
        return open(folder / f"{log_name or 'service'}.stdio.log", "a", encoding="utf-8", errors="replace")
    except Exception:
        return None


def spawn_detached_command(cmd, cwd=None, env=None, log_name=None) -> subprocess.Popen:
    creationflags = 0
    if os.name == "nt":
        creationflags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    stdio_file = _stdio_log_file(log_name)
    try:
        proc = subprocess.Popen(
            [str(part) for part in cmd],
            cwd=str(cwd or "."),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=stdio_file or subprocess.DEVNULL,
            stderr=subprocess.STDOUT if stdio_file else subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
    finally:
        if stdio_file is not None:
            try:
                stdio_file.close()
            except Exception:
                pass
    record_test_pid(proc.pid)
    return proc


def spawn_detached(exe_path, args=None, cwd=None, env=None, log_name=None) -> subprocess.Popen:
    exe = str(exe_path)
    return spawn_detached_command(
        [exe, *(args or [])],
        cwd=cwd or os.path.dirname(exe) or ".",
        env=env,
        log_name=log_name,
    )


def _clear_runtime(name: str) -> None:
    try:
        paths.runtime_file(name).unlink(missing_ok=True)
    except Exception:
        pass


def _wait_pid_exit(pid: int, timeout: float) -> bool:
    deadline = time.time() + max(0.0, timeout)
    while time.time() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.1)
    return not _pid_alive(pid)


def _force_stop_stale(name: str, pid: int) -> None:
    """强制结束存活但已无响应的旧服务进程。"""
    if pid <= 0 or pid == os.getpid():
        return
    log.warning("服务 %s 进程存活但健康检查失败，强制结束旧进程（PID=%s）", name, pid)
    kill_pid(pid)
    if not _wait_pid_exit(pid, 3.0):
        log.warning("服务 %s 旧进程未能及时退出（PID=%s）", name, pid)


def _thread_lock_for(name: str) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(name)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[name] = lock
        return lock


@contextlib.contextmanager
def _ensure_guard(name: str, deadline: float):
    """进程内 + 跨进程串行化服务拉起，避免并发健康检查失败时拉起大量重复进程。"""
    tlock = _thread_lock_for(name)
    if not tlock.acquire(timeout=max(0.1, deadline - time.time())):
        raise TimeoutError(f"服务启动等待超时: {name}")
    lock_file = None
    try:
        lock_path = paths.runtime_dir() / f"{name}.ensure.lock"
        lock_file = open(lock_path, "a+b")
        lock_file.seek(0, os.SEEK_END)
        if lock_file.tell() == 0:
            lock_file.write(b"\0")
            lock_file.flush()
        acquired = False
        while time.time() < deadline:
            try:
                lock_file.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                time.sleep(0.05)
        if not acquired:
            raise TimeoutError(f"服务启动等待超时: {name}")
        try:
            yield
        finally:
            try:
                lock_file.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
    finally:
        if lock_file is not None:
            try:
                lock_file.close()
            except Exception:
                pass
        tlock.release()


def ensure_service(name: str, timeout: float = 30.0) -> dict:
    """确保常驻服务可用，返回其运行时信息（含 port/pid）。

    若服务进程仍存活但健康检查持续失败（接口挂死），会强制结束旧进程并重新拉起，
    以实现自动恢复；并发调用会串行化，避免拉起大量重复进程。
    """
    deadline = time.time() + max(0.1, float(timeout))
    if service_alive(name):
        info = paths.read_runtime(name)
        if info:
            return info
    spec = paths.SERVICE_SPECS.get(name)
    if not spec:
        raise ValueError(f"未知服务: {name}")
    if lifecycle.is_shutting_down():
        raise RuntimeError(f"EasyClass 正在退出，已阻止拉起服务: {name}")

    with _ensure_guard(name, deadline):
        # 拿到锁后再次确认，可能已被其他并发请求拉起恢复
        if service_alive(name):
            info = paths.read_runtime(name)
            if info:
                return info
        if lifecycle.is_shutting_down():
            raise RuntimeError(f"EasyClass 正在退出，已阻止拉起服务: {name}")

        info = paths.read_runtime(name)
        pid = int(info.get("pid") or 0) if info else 0
        if pid > 0 and _pid_alive(pid):
            # 进程存活但健康检查失败：短暂复测，确认确实无响应后再强制重启
            recovered = False
            for _ in range(2):
                time.sleep(0.25)
                if service_alive(name):
                    recovered = True
                    break
            if recovered:
                info = paths.read_runtime(name)
                if info:
                    return info
            _force_stop_stale(name, pid)
        _clear_runtime(name)

        cmd, cwd = paths.service_command(name)
        proc = spawn_detached_command(
            cmd,
            cwd=cwd,
            env=paths.source_env(),
            log_name=spec.get("exe") or name,
        )
        while time.time() < deadline:
            if lifecycle.is_shutting_down():
                log.warning("退出过程中阻止服务 %s 启动，结束新进程（PID=%s）", name, proc.pid)
                kill_pid(proc.pid)
                raise RuntimeError(f"EasyClass 正在退出，已取消拉起服务: {name}")
            if service_alive(name):
                info = paths.read_runtime(name)
                if info:
                    log.info("服务 %s 已就绪（PID=%s，端口=%s）", name, info.get("pid"), info.get("port"))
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
            suffix = os.environ.get("EASYCLASS_INSTANCE_SUFFIX") or ""
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            handle = kernel32.CreateMutexW(None, False, f"Local\\{name}{suffix}")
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


def _iter_windows_processes():
    """遍历 Windows 进程，返回 (pid, 可执行文件路径或名称)。"""
    if os.name != "nt":
        return
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    TH32CS_SNAPPROCESS = 0x00000002
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            pid = int(entry.th32ProcessID)
            path = ""
            if pid and pid != os.getpid():
                handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
                if handle:
                    try:
                        buf = ctypes.create_unicode_buffer(32768)
                        size = wintypes.DWORD(len(buf))
                        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                            path = buf.value
                    finally:
                        kernel32.CloseHandle(handle)
            yield pid, path or entry.szExeFile
            ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snap)


def kill_processes_in_dir(root) -> int:
    """结束可执行文件位于指定目录（含子目录）下的进程，返回结束的进程数。"""
    if os.name != "nt":
        return 0
    try:
        base = Path(root).resolve()
    except Exception:
        return 0
    prefix = str(base).lower().rstrip("\\/") + "\\"
    killed = 0
    for pid, path in _iter_windows_processes():
        if not pid or pid == os.getpid():
            continue
        try:
            full = str(Path(path).resolve()).lower()
        except Exception:
            full = str(path).lower()
        if full.startswith(prefix):
            kill_pid(pid)
            killed += 1
    return killed


def kill_runtime_services(exclude=()) -> int:
    """按运行时记录兜底结束残留服务进程（用于 Launcher 不可用时的退出清理）。"""
    skip = {int(p) for p in (exclude or []) if p} | {os.getpid()}
    killed = 0
    for name in ("webview", "easycore", "widgets", "launcher", "administrator_tool"):
        info = paths.read_runtime(name)
        if not info:
            continue
        try:
            pid = int(info.get("pid") or 0)
        except Exception:
            pid = 0
        if not pid or pid in skip:
            continue
        if _pid_alive(pid):
            kill_pid(pid)
            killed += 1
        try:
            paths.runtime_file(name).unlink(missing_ok=True)
        except Exception:
            pass
    # 应用后端进程（runtime/backend_<appid>.json）兜底清理
    try:
        for rf in paths.runtime_dir().glob("backend_*.json"):
            info = paths.read_json(rf, None)
            if isinstance(info, dict):
                try:
                    pid = int(info.get("pid") or 0)
                except Exception:
                    pid = 0
                if pid > 0 and pid not in skip and _pid_alive(pid):
                    kill_pid(pid)
                    killed += 1
            try:
                rf.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass
    return killed
