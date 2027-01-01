"""FloDot 系统操作 / 打开文件 / 命令的执行分派。"""
import logging

from easyclass_sdk import administrator, launcher, winactions

from . import action_defs

log = logging.getLogger("widgets_service.flodot.actions")


def _safe_notify(notify, message: str) -> None:
    try:
        notify(str(message))
    except Exception:
        log.exception("FloDot 通知失败: %s", message)


def _admin_state():
    return launcher.call("admin.state", {}, timeout=10)


def _ensure_helper(notify):
    """确保提权助手运行；成功返回 runtime，失败返回 None（已通知）。"""
    try:
        return administrator.ensure(timeout=3600)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        low = msg.lower()
        if "取消" in msg or "cancel" in low or "1223" in msg:
            _safe_notify(notify, "已取消管理员授权")
        else:
            _safe_notify(notify, f"无法启动管理员助手：{msg}")
        return None


def _run_admin(kind: str, params: dict, notify) -> None:
    runtime = _ensure_helper(notify)
    if runtime is None:
        return
    payload = {"kind": kind}
    if kind == "run":
        payload["target"] = str(params.get("path") or "")
    elif kind == "tool":
        payload["name"] = str(params.get("name") or "")
    else:
        payload["command"] = str(params.get("command") or "")
        payload["cwd"] = str(params.get("cwd") or "")
        payload["show_window"] = bool(params.get("show_window"))
    try:
        res = administrator.call("exec", payload, timeout=86400, runtime=runtime)
    except Exception as exc:  # noqa: BLE001
        _safe_notify(notify, f"管理员操作失败：{exc}")
        return
    if not isinstance(res, dict):
        _safe_notify(notify, "管理员助手响应异常")
        return
    if not res.get("ok"):
        if res.get("cancelled"):
            _safe_notify(notify, "已取消管理员授权")
        else:
            _safe_notify(notify, str(res.get("error") or "执行失败"))
        return
    if kind in ("pwsh", "cmd"):
        if res.get("fallback"):
            _safe_notify(notify, "未检测到 PowerShell 7（pwsh），已使用 Windows PowerShell 5.1 执行")
        if res.get("exit_code") not in (None, 0):
            _safe_notify(notify, f"命令执行失败（退出码 {res.get('exit_code')}）")


def _run_non_admin(kind: str, params: dict, notify) -> None:
    if kind == "run":
        res = winactions.open_target(params.get("path"), elevate=False)
    else:
        res = winactions.run_script(
            kind,
            str(params.get("command") or ""),
            str(params.get("cwd") or ""),
            bool(params.get("show_window")),
        )
    if not isinstance(res, dict):
        return
    if not res.get("ok"):
        _safe_notify(notify, str(res.get("error") or "执行失败"))
        return
    if kind in ("pwsh", "cmd"):
        if res.get("fallback"):
            _safe_notify(notify, "未检测到 PowerShell 7（pwsh），已使用 Windows PowerShell 5.1 执行")
        if res.get("exit_code") not in (None, 0):
            _safe_notify(notify, f"命令执行失败（退出码 {res.get('exit_code')}）")


def _run_elevatable(kind: str, params: dict, notify) -> None:
    if not bool(params.get("elevate")):
        _run_non_admin(kind, params, notify)
        return
    mode = str(params.get("elevate_mode") or "instant")
    if mode == "admin_autostart":
        try:
            state = _admin_state()
        except Exception as exc:  # noqa: BLE001
            _safe_notify(notify, f"无法读取管理员自启状态：{exc}")
            return
        if not bool(state.get("enabled")):
            _safe_notify(notify, "请先在设置中开启“以管理员权限自启动”")
            try:
                launcher.call("admin.guide", {}, timeout=15)
            except Exception as exc:  # noqa: BLE001
                log.warning("打开管理员自启引导失败: %s", exc)
            return
    _run_admin(kind, params, notify)


def execute_click(button: dict, foreground_hwnd: int, notify, confirm) -> None:
    """后台线程入口：执行按钮对应的 run / system 动作。"""
    action = button.get("action") or {}
    atype = action.get("type")
    params = action.get("params") if isinstance(action.get("params"), dict) else {}

    if atype == "run":
        _run_elevatable("run", params, notify)
        return

    if atype != "system":
        return

    system_id = str(action.get("system_id") or "")
    if system_id == "taskmgr":
        # 任务管理器需要管理员权限才能显示完整信息：固定走提权助手
        _run_admin("tool", {"name": "taskmgr"}, notify)
        return
    if system_id in ("explorer", "control_panel"):
        res = winactions.open_tool(system_id)
        if not res.get("ok"):
            _safe_notify(notify, str(res.get("error") or "启动失败"))
        return
    if system_id == "show_desktop":
        res = winactions.show_desktop()
        if not res.get("ok"):
            _safe_notify(notify, str(res.get("error") or "显示桌面失败"))
        return
    if system_id == "lock":
        res = winactions.lock_workstation()
        if not res.get("ok"):
            _safe_notify(notify, str(res.get("error") or "锁屏失败"))
        return
    if system_id in ("press_esc", "press_alt_f4"):
        kind = "esc" if system_id == "press_esc" else "alt_f4"
        res = winactions.send_keys_to_window(int(foreground_hwnd or 0), kind)
        if not res.get("ok"):
            _safe_notify(notify, str(res.get("error") or "模拟按键失败"))
        return
    if system_id in ("shutdown", "restart"):
        if bool(params.get("confirm")):
            try:
                ok = confirm(system_id)
            except Exception as exc:  # noqa: BLE001
                log.exception("显示关机/重启确认弹窗失败: %s", exc)
                return
            if not ok:
                return
        res = winactions.shutdown_computer(system_id)
        if not res.get("ok"):
            _safe_notify(notify, str(res.get("error") or "执行失败"))
        return
    if system_id in ("pwsh", "cmd"):
        _run_elevatable(system_id, params, notify)
        return
    _safe_notify(notify, "未知的系统操作")
