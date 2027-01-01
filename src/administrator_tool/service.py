"""AdministratorTool 服务实现：提权执行与管理员自启计划任务管理。"""
import hmac
import logging
import os
import secrets
import threading
import time

from easyclass_sdk import ipc, lifecycle, paths, process, winadmin, winactions
from easyclass_sdk.administrator import RUNTIME_NAME

log = logging.getLogger("administrator_tool.service")


class AdminToolService:
    def __init__(self):
        self.token = secrets.token_urlsafe(24)
        self.port = 0
        self.stop_event = threading.Event()
        self._server = None

    # ------------------------------------------------------------------
    # IPC
    # ------------------------------------------------------------------
    def handle_ipc(self, method, params):
        params = params or {}
        if method == "ping":
            return {"ok": True, "service": "administrator_tool", "pid": os.getpid(),
                    "elevated": winadmin.is_admin()}
        token = str(params.get("token") or "")
        if not token or not hmac.compare_digest(token, self.token):
            raise ipc.IpcError("管理员助手令牌无效")
        if method == "status":
            return {
                "ok": True,
                "elevated": winadmin.is_admin(),
                "task_installed": winadmin.task_installed(),
                "uac_prompt_disabled": winadmin.uac_prompt_disabled(),
            }
        if method == "autostart.set":
            return self._set_autostart(bool(params.get("enabled")))
        if method == "exec":
            return self._exec(params)
        if method == "shutdown":
            self.stop_event.set()
            return {"ok": True}
        raise ipc.IpcError(f"未知方法: {method}")

    def _set_autostart(self, enabled: bool):
        if enabled:
            launcher_exe = paths.core_exe("EasyClassLauncher")
            if not launcher_exe.exists():
                raise ipc.IpcError(f"找不到启动器程序：{launcher_exe}")
            ok, msg = winadmin.create_task(str(launcher_exe))
            if not ok:
                raise ipc.IpcError(msg or "创建管理员自启任务失败")
            log.info("已创建管理员自启计划任务 %s -> %s", winadmin.ADMIN_TASK_NAME, launcher_exe)
        else:
            ok, msg = winadmin.delete_task()
            if not ok:
                raise ipc.IpcError(msg or "删除管理员自启任务失败")
            log.info("已删除管理员自启计划任务 %s", winadmin.ADMIN_TASK_NAME)
        return {
            "ok": True,
            "installed": winadmin.task_installed(),
            "uac_prompt_disabled": winadmin.uac_prompt_disabled(),
        }

    @staticmethod
    def _exec(params):
        kind = str(params.get("kind") or "").strip()
        if kind == "run":
            return winactions.open_target(params.get("target"), elevate=True)
        if kind == "tool":
            name = str(params.get("name") or "").strip()
            if name != "taskmgr":
                raise ipc.IpcError(f"不支持的特权系统工具：{name}")
            return winactions.open_tool_elevated(name)
        if kind in ("pwsh", "cmd"):
            return winactions.run_script(
                kind,
                str(params.get("command") or ""),
                str(params.get("cwd") or ""),
                bool(params.get("show_window")),
            )
        raise ipc.IpcError(f"不支持的特权动作：{kind}")

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def _launcher_alive(self) -> bool:
        rt = paths.read_runtime("launcher")
        if not rt:
            return False
        pid = int(rt.get("pid") or 0)
        if pid and not process.pid_alive(pid):
            return False
        try:
            ipc.rpc_call(rt["port"], "ping", {}, timeout=1.0)
            return True
        except Exception:
            return False

    def _watch_launcher(self):
        """Launcher 异常消失且一段时间内没有任何 EasyClass 存活时自动退出。"""
        misses = 0
        while not self.stop_event.wait(2.0):
            if lifecycle.is_shutting_down():
                self.stop_event.set()
                break
            if self._launcher_alive():
                misses = 0
                continue
            misses += 1
            if misses >= 5:  # 约 10 秒宽限
                log.info("检测到 EasyClassLauncher 已不存在，AdministratorTool 自动退出")
                self.stop_event.set()

    def start(self) -> int:
        self._server = ipc.RpcServer(self.handle_ipc)
        self.port = int(self._server.port)
        self._server.start_background()
        paths.write_runtime(
            RUNTIME_NAME,
            {
                "pid": os.getpid(),
                "port": self.port,
                "token": self.token,
                "elevated": winadmin.is_admin(),
                "started_at": time.time(),
            },
        )
        threading.Thread(target=self._watch_launcher, name="admin-tool-watch", daemon=True).start()
        log.info("AdministratorTool IPC 监听 127.0.0.1:%s（elevated=%s）", self.port, winadmin.is_admin())
        self.stop_event.wait()
        return 0

    def cleanup(self):
        try:
            if self._server is not None:
                self._server.shutdown()
        except Exception:
            pass
        rt = paths.read_runtime(RUNTIME_NAME)
        if rt and int(rt.get("pid") or 0) == os.getpid():
            try:
                paths.runtime_file(RUNTIME_NAME).unlink(missing_ok=True)
            except Exception:
                pass
