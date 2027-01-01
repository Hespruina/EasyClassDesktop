"""跨进程共享的 Windows 动作原语：URL 判定、命令执行、打开目标、键盘与系统操作。"""
import ctypes
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from ctypes import wintypes

from . import winadmin

log = logging.getLogger("easyclass_sdk.winactions")

#: 这些协议视为“常见网络协议”，配置页不允许勾选以管理员权限
NETWORK_SCHEMES = (
    "http", "https", "ftp", "ftps", "sftp", "smb", "ssh", "telnet", "ws", "wss",
)

_SCHEME_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.\-]*):")
_VK = {
    "esc": 0x1B,
    "f4": 0x73,
    "d": 0x44,
    "alt": 0x12,
    "lwin": 0x5B,
}


def clean_target_text(target) -> str:
    s = str(target or "").strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1].strip()
    return s


def expand_target(target) -> str:
    s = clean_target_text(target)
    if not s:
        return ""
    try:
        return os.path.expandvars(os.path.expanduser(s))
    except Exception:
        return s


def url_scheme(target) -> str:
    """返回 URL scheme（小写）；本地路径（含盘符路径）返回空串。"""
    s = clean_target_text(target)
    if not s:
        return ""
    m = _SCHEME_RE.match(s)
    if not m:
        return ""
    scheme = m.group(1).lower()
    if len(scheme) == 1:
        # 盘符路径，如 C:\foo / C:/foo
        rest = s[2:3]
        if rest in ("\\", "/", ""):
            return ""
    return scheme


def is_url_target(target) -> bool:
    return bool(url_scheme(target))


def is_network_url(target) -> bool:
    return url_scheme(target) in NETWORK_SCHEMES


def _popen_no_window(cmd):
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, **kwargs)


# ---------------------------------------------------------------------------
# 打开目标 / 执行命令
# ---------------------------------------------------------------------------
def open_target(target, elevate: bool = False) -> dict:
    t = expand_target(target)
    if not t:
        return {"ok": False, "error": "未配置要打开的文件或链接"}
    if elevate:
        ok, err, _code = winadmin.shell_execute_runas(t, show=winadmin.SW_SHOWNORMAL)
        if not ok:
            if err == winadmin.ERROR_CANCELLED:
                return {"ok": False, "cancelled": True, "error": "已取消管理员授权"}
            return {"ok": False, "error": f"无法打开（错误码 {err}）"}
        return {"ok": True}
    try:
        os.startfile(t)  # type: ignore[attr-defined]
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"无法打开：{exc}"}


def default_workdir() -> str:
    return expand_target("%USERPROFILE%") or os.path.expanduser("~")


def resolve_command_cwd(cwd) -> tuple:
    """返回 (cwd, error)。留空 = 用户主目录。"""
    raw = clean_target_text(cwd)
    path = expand_target(raw) if raw else default_workdir()
    if not path or not os.path.isdir(path):
        return "", f"工作目录不存在：{path or '(空)'}"
    return path, ""


def _resolve_shell(shell: str):
    """返回 (exe, fallback_used)。"""
    if shell == "cmd":
        exe = os.environ.get("ComSpec") or shutil.which("cmd") or "cmd.exe"
        return exe, False
    exe = shutil.which("pwsh")
    if exe:
        return exe, False
    exe = shutil.which("powershell") or shutil.which("powershell.exe") or "powershell.exe"
    return exe, True


def _write_temp_script(shell: str, command: str) -> str:
    fd, path = tempfile.mkstemp(prefix="easyclass_cmd_", suffix=".ps1" if shell == "pwsh" else ".cmd")
    try:
        if shell == "pwsh":
            # UTF-8 BOM 兼容 Windows PowerShell 5.1
            with os.fdopen(fd, "w", encoding="utf-8-sig", newline="\r\n") as fh:
                fh.write(command)
        else:
            os.close(fd)
            try:
                data = ("@echo off\r\n" + command + "\r\n").encode("mbcs", errors="replace")
            except Exception:
                data = ("@echo off\r\n" + command + "\r\n").encode("utf-8")
            with open(path, "wb") as fh:
                fh.write(data)
    except Exception:
        try:
            os.close(fd)
        except Exception:
            pass
        try:
            os.remove(path)
        except Exception:
            pass
        raise
    return path


def run_script(shell: str, command: str, cwd: str = "", show_window: bool = False,
               timeout: float = None) -> dict:
    """执行 pwsh / cmd 命令并等待结束，返回 {ok, exit_code, error, fallback}。"""
    if shell not in ("pwsh", "cmd"):
        return {"ok": False, "error": f"不支持的命令类型：{shell}"}
    if not str(command or "").strip():
        return {"ok": False, "error": "命令为空"}
    workdir, err = resolve_command_cwd(cwd)
    if err:
        return {"ok": False, "error": err}
    exe, fallback = _resolve_shell(shell)
    script = ""
    try:
        script = _write_temp_script(shell, str(command))
        if shell == "pwsh":
            argv = [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script]
        else:
            argv = [exe, "/d", "/c", script]
        if show_window:
            # 显示窗口模式必须让子进程自己获得新的控制台，不能把 stdout/stderr 重定向到 NUL
            kwargs = {"cwd": workdir}
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NEW_CONSOLE
        else:
            kwargs = {
                "cwd": workdir,
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if os.name == "nt":
                kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
        proc = subprocess.Popen(argv, **kwargs)
        try:
            exit_code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except Exception:
                pass
            return {"ok": False, "error": "命令执行超时", "fallback": fallback}
        return {"ok": True, "exit_code": int(exit_code), "fallback": fallback}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"命令启动失败：{exc}", "fallback": fallback}
    finally:
        if script:
            try:
                os.remove(script)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 窗口与键盘
# ---------------------------------------------------------------------------
def get_foreground_window() -> int:
    if os.name != "nt":
        return 0
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        return int(user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def window_pid(hwnd: int) -> int:
    if os.name != "nt" or not hwnd:
        return 0
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(int(hwnd)), ctypes.byref(pid))
        return int(pid.value)
    except Exception:
        return 0


def get_external_foreground_window() -> int:
    """获取不属于本进程的前台窗口；没有则返回 0。"""
    hwnd = get_foreground_window()
    if not hwnd:
        return 0
    if window_pid(hwnd) == os.getpid():
        return 0
    return hwnd


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def _send_vk(vk: int, up: bool = False) -> bool:
    if os.name != "nt":
        return False
    try:
        inp = INPUT()
        inp.type = 1  # INPUT_KEYBOARD
        inp.ki.wVk = int(vk)
        inp.ki.wScan = 0
        inp.ki.dwFlags = 0x0002 if up else 0  # KEYEVENTF_KEYUP
        inp.ki.time = 0
        inp.ki.dwExtraInfo = 0
        user32 = ctypes.windll.user32
        user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        user32.SendInput.restype = wintypes.UINT
        sent = user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        return int(sent) == 1
    except Exception as exc:  # noqa: BLE001
        log.warning("SendInput 失败: %s", exc)
        return False


def _press(vk: int, hold: float = 0.0) -> bool:
    ok = _send_vk(vk, False)
    if hold:
        time.sleep(hold)
    return _send_vk(vk, True) and ok


def focus_window(hwnd: int) -> bool:
    if os.name != "nt" or not hwnd:
        return False
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        target = wintypes.HWND(int(hwnd))
        if user32.IsIconic(target):
            user32.ShowWindow(target, 9)  # SW_RESTORE
        fg_handle = user32.GetForegroundWindow()
        if int(fg_handle or 0) == int(hwnd):
            return True
        fg_tid = user32.GetWindowThreadProcessId(fg_handle, None) if fg_handle else 0
        cur_tid = kernel32.GetCurrentThreadId()
        attached = False
        if fg_tid and cur_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            user32.BringWindowToTop(target)
            ok = bool(user32.SetForegroundWindow(target))
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        time.sleep(0.12)
        return ok or int(user32.GetForegroundWindow() or 0) == int(hwnd)
    except Exception as exc:  # noqa: BLE001
        log.warning("恢复前台窗口失败: %s", exc)
        return False


def send_keys_to_window(hwnd: int, kind: str) -> dict:
    """向点击前的前台窗口发送 ESC / Alt+F4；kind: esc | alt_f4。"""
    if os.name != "nt":
        return {"ok": False, "error": "仅支持 Windows"}
    try:
        if hwnd:
            focus_window(hwnd)
        time.sleep(0.05)
        if kind == "esc":
            ok = _press(_VK["esc"])
        elif kind == "alt_f4":
            ok = _send_vk(_VK["alt"], False)
            time.sleep(0.02)
            ok = _press(_VK["f4"]) and ok
            time.sleep(0.02)
            ok = _send_vk(_VK["alt"], True) and ok
        else:
            return {"ok": False, "error": f"未知按键：{kind}"}
        if not ok:
            return {"ok": False, "error": "模拟按键失败"}
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"模拟按键失败：{exc}"}


# ---------------------------------------------------------------------------
# 固定系统操作
# ---------------------------------------------------------------------------
def open_tool(name: str) -> dict:
    cmds = {
        "explorer": ["explorer.exe"],
        "taskmgr": ["taskmgr.exe"],
        "control_panel": ["control.exe"],
    }
    cmd = cmds.get(name)
    if not cmd:
        return {"ok": False, "error": f"未知系统工具：{name}"}
    try:
        _popen_no_window(cmd)
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"启动失败：{exc}"}


def tool_exe_path(name: str) -> str:
    """返回系统工具的完整路径（提权启动必须使用完整路径）。"""
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    paths = {
        "taskmgr": os.path.join(system_root, "System32", "taskmgr.exe"),
    }
    return paths.get(name, "")


def open_tool_elevated(name: str) -> dict:
    """以管理员身份启动系统工具（任务管理器等需要提权才能显示完整信息）。"""
    exe = tool_exe_path(name)
    if not exe or not os.path.isfile(exe):
        return {"ok": False, "error": f"找不到系统工具：{name}"}
    ok, err, _code = winadmin.shell_execute_runas(exe)
    if not ok:
        if err == winadmin.ERROR_CANCELLED:
            return {"ok": False, "cancelled": True, "error": "已取消管理员授权"}
        return {"ok": False, "error": f"无法启动（错误码 {err}）"}
    return {"ok": True}


def show_desktop() -> dict:
    if os.name != "nt":
        return {"ok": False, "error": "仅支持 Windows"}
    ok = _send_vk(_VK["lwin"], False)
    time.sleep(0.02)
    ok = _press(_VK["d"]) and ok
    time.sleep(0.02)
    ok = _send_vk(_VK["lwin"], True) and ok
    return {"ok": True} if ok else {"ok": False, "error": "切换桌面失败"}


def lock_workstation() -> dict:
    if os.name != "nt":
        return {"ok": False, "error": "仅支持 Windows"}
    try:
        ok = bool(ctypes.windll.user32.LockWorkStation())
        return {"ok": True} if ok else {"ok": False, "error": "锁屏失败"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"锁屏失败：{exc}"}


def shutdown_computer(mode: str) -> dict:
    args = ["/s", "/t", "0"] if mode == "shutdown" else ["/r", "/t", "0"]
    try:
        proc = subprocess.run(
            ["shutdown.exe", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            timeout=15,
        )
        if proc.returncode != 0:
            return {"ok": False, "error": f"系统命令返回退出码 {proc.returncode}"}
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"执行失败：{exc}"}
