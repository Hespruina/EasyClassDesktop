"""Windows 管理员权限相关辅助：UAC 检测、ShellExecuteEx、计划任务管理。"""
import ctypes
import logging
import os
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from xml.sax.saxutils import escape as _xml_escape

log = logging.getLogger("easyclass_sdk.winadmin")

ADMIN_TASK_NAME = "EasyClassDesktopAdmin"
ADMIN_TASK_DESCRIPTION = "EasyClass 课易以管理员权限自启动"
UAC_POLICY_KEY = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Policies\System"

SEE_MASK_NOCLOSEPROCESS = 0x00000040
SEE_MASK_FLAG_NO_UI = 0x00000400
SW_HIDE = 0
SW_SHOWNORMAL = 1
ERROR_CANCELLED = 1223


class SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


def is_admin() -> bool:
    """当前进程是否已提权。"""
    if os.name != "nt":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def shell_execute_ex(verb: str, filename: str, params: str = "", cwd: str = None,
                     show: int = SW_SHOWNORMAL, wait: bool = False):
    """ShellExecuteExW 封装。

    返回 ``(ok, error_code, exit_code)``：
    - 用户取消 UAC 时 ok=False、error_code=1223；
    - wait=True 时等待进程结束并返回退出码，否则 exit_code 为 None。
    """
    if os.name != "nt":
        return False, 0, None
    com_initialized = False
    try:
        try:
            ole32 = ctypes.WinDLL("ole32", use_last_error=True)
            hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
            com_initialized = int(hr) in (0, 1)  # S_OK / S_FALSE
        except Exception:
            com_initialized = False
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        sei = SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
        sei.fMask = SEE_MASK_NOCLOSEPROCESS | SEE_MASK_FLAG_NO_UI
        sei.hwnd = None
        sei.lpVerb = verb or None
        sei.lpFile = str(filename)
        sei.lpParameters = params or None
        sei.lpDirectory = cwd or None
        sei.nShow = int(show)
        shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(SHELLEXECUTEINFOW)]
        shell32.ShellExecuteExW.restype = wintypes.BOOL
        ok = bool(shell32.ShellExecuteExW(ctypes.byref(sei)))
        err = ctypes.get_last_error() if not ok else 0
        if not ok:
            return False, int(err), None
        exit_code = None
        handle = sei.hProcess
        try:
            if wait and handle:
                kernel32.WaitForSingleObject(ctypes.c_void_p(handle), 0xFFFFFFFF)
                code = wintypes.DWORD(0)
                if kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)):
                    exit_code = int(code.value)
        finally:
            if handle:
                try:
                    kernel32.CloseHandle(ctypes.c_void_p(handle))
                except Exception:
                    pass
        return True, 0, exit_code
    except Exception as exc:  # noqa: BLE001
        log.warning("ShellExecuteEx 调用失败 (%s %s): %s", verb, filename, exc)
        return False, 0, None
    finally:
        if com_initialized:
            try:
                ctypes.WinDLL("ole32").CoUninitialize()
            except Exception:
                pass


def shell_execute_runas(filename: str, params: str = "", cwd: str = None,
                        show: int = SW_SHOWNORMAL, wait: bool = False):
    """以管理员身份（runas）启动目标；返回 (ok, error_code, exit_code)。"""
    return shell_execute_ex("runas", filename, params, cwd, show, wait)


def uac_prompt_disabled() -> bool:
    """当前系统 UAC 是否设置为“不提示”（EnableLUA=0 或 ConsentPromptBehaviorAdmin=0）。"""
    if os.name != "nt":
        return False
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, UAC_POLICY_KEY, 0, winreg.KEY_READ) as key:
            try:
                enable_lua, _ = winreg.QueryValueEx(key, "EnableLUA")
            except OSError:
                enable_lua = None
            try:
                consent, _ = winreg.QueryValueEx(key, "ConsentPromptBehaviorAdmin")
            except OSError:
                consent = None
        if enable_lua is not None and int(enable_lua) == 0:
            return True
        if consent is not None and int(consent) == 0:
            return True
        return False
    except Exception:
        return False


def current_user_id() -> str:
    domain = os.environ.get("USERDOMAIN") or ""
    user = os.environ.get("USERNAME") or ""
    if domain and user:
        return f"{domain}\\{user}"
    return user or ""


def _run_schtasks(args, timeout: float = 20.0):
    try:
        proc = subprocess.run(
            ["schtasks.exe", *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    output = ""
    try:
        raw = proc.stdout or b""
        if isinstance(raw, bytes):
            for enc in ("mbcs", "utf-8", "oem"):
                try:
                    output = raw.decode(enc, errors="replace")
                    break
                except Exception:
                    continue
        else:
            output = str(raw)
    except Exception:
        output = ""
    return proc.returncode == 0, output.strip()


def task_installed(name: str = ADMIN_TASK_NAME) -> bool:
    """查询计划任务是否存在（非提权可查询当前用户任务）。"""
    if os.name != "nt":
        return False
    ok, _ = _run_schtasks(["/Query", "/TN", name])
    return bool(ok)


def task_xml(launcher_exe: str, user_id: str = "", arguments: str = "--daemon") -> str:
    user = user_id or current_user_id()
    exe = _xml_escape(str(launcher_exe))
    uid = _xml_escape(user)
    args = _xml_escape(arguments or "")
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        "  <RegistrationInfo>\n"
        f"    <Description>{_xml_escape(ADMIN_TASK_DESCRIPTION)}</Description>\n"
        "  </RegistrationInfo>\n"
        "  <Triggers>\n"
        "    <LogonTrigger>\n"
        "      <Enabled>true</Enabled>\n"
        f"      <UserId>{uid}</UserId>\n"
        "    </LogonTrigger>\n"
        "  </Triggers>\n"
        "  <Principals>\n"
        '    <Principal id="Author">\n'
        f"      <UserId>{uid}</UserId>\n"
        "      <LogonType>InteractiveToken</LogonType>\n"
        "      <RunLevel>HighestAvailable</RunLevel>\n"
        "    </Principal>\n"
        "  </Principals>\n"
        "  <Settings>\n"
        "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
        "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
        "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
        "    <AllowHardTerminate>true</AllowHardTerminate>\n"
        "    <StartWhenAvailable>false</StartWhenAvailable>\n"
        "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
        "    <IdleSettings>\n"
        "      <StopOnIdleEnd>false</StopOnIdleEnd>\n"
        "      <RestartOnIdle>false</RestartOnIdle>\n"
        "    </IdleSettings>\n"
        "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
        "    <Enabled>true</Enabled>\n"
        "    <Hidden>false</Hidden>\n"
        "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
        "    <WakeToRun>false</WakeToRun>\n"
        "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
        "    <Priority>7</Priority>\n"
        "  </Settings>\n"
        '  <Actions Context="Author">\n'
        "    <Exec>\n"
        f"      <Command>{exe}</Command>\n"
        f"      <Arguments>{args}</Arguments>\n"
        "    </Exec>\n"
        "  </Actions>\n"
        "</Task>\n"
    )


def create_task(launcher_exe: str, name: str = ADMIN_TASK_NAME) -> tuple:
    """创建登录时以最高权限运行 Launcher 的计划任务；需要管理员权限。"""
    if os.name != "nt":
        return False, "仅支持 Windows"
    if not is_admin():
        return False, "需要管理员权限"
    xml = task_xml(launcher_exe)
    tmp_path = ""
    try:
        fd, tmp_path = tempfile.mkstemp(prefix="easyclass_admin_task_", suffix=".xml")
        with os.fdopen(fd, "w", encoding="utf-16") as fh:
            fh.write(xml)
        ok, out = _run_schtasks(["/Create", "/TN", name, "/XML", tmp_path, "/F"])
        if not ok:
            return False, out or "创建计划任务失败"
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except Exception:
                pass


def delete_task(name: str = ADMIN_TASK_NAME) -> tuple:
    if os.name != "nt":
        return False, "仅支持 Windows"
    if not is_admin():
        return False, "需要管理员权限"
    ok, out = _run_schtasks(["/Delete", "/TN", name, "/F"])
    if ok:
        return True, ""
    # 任务本来就不存在也视为成功
    if not task_installed(name):
        return True, ""
    return False, out or "删除计划任务失败"


def wait_for_pid_exit(pid: int, timeout: float = 5.0) -> bool:
    """等待指定 PID 退出；仅用于 CLI 一次性模式。"""
    if not pid:
        return True
    deadline = time.time() + timeout
    while time.time() < deadline:
        if sys.platform == "win32":
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.OpenProcess.restype = ctypes.c_void_p
                h = kernel32.OpenProcess(0x1000, 0, int(pid))
                if not h:
                    return True
                try:
                    code = wintypes.DWORD(0)
                    if kernel32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
                        if code.value != 259:  # STILL_ACTIVE
                            return True
                finally:
                    kernel32.CloseHandle(ctypes.c_void_p(h))
            except Exception:
                pass
        time.sleep(0.1)
    return False
