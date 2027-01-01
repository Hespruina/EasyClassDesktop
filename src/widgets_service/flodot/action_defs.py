"""FloDot 系统操作 / 打开文件动作的共享定义（不依赖 Qt，可被设置页服务导入）。"""

# kind: none = 无参数；confirm = 关机/重启二次确认；command = pwsh/cmd
SYSTEM_ACTIONS = [
    {"id": "explorer", "label": "启动文件资源管理器", "kind": "none"},
    {"id": "taskmgr", "label": "启动任务管理器", "kind": "none"},
    {"id": "control_panel", "label": "打开控制面板", "kind": "none"},
    {"id": "show_desktop", "label": "显示桌面", "kind": "none"},
    {"id": "lock", "label": "锁屏", "kind": "none"},
    {"id": "press_esc", "label": "按下 ESC", "kind": "none"},
    {"id": "press_alt_f4", "label": "按下 Alt+F4", "kind": "none"},
    {"id": "shutdown", "label": "关机", "kind": "confirm"},
    {"id": "restart", "label": "重启", "kind": "confirm"},
    {"id": "pwsh", "label": "执行 pwsh 命令", "kind": "command"},
    {"id": "cmd", "label": "执行 cmd 命令", "kind": "command"},
]

SYSTEM_ACTIONS_BY_ID = {a["id"]: a for a in SYSTEM_ACTIONS}

#: 允许勾选“以管理员权限”的动作类型
ELEVATABLE_TYPES = ("run", "system")
#: 允许勾选管理员权限的系统操作
ELEVATABLE_SYSTEM_IDS = ("pwsh", "cmd")
ELEVATE_MODES = ("instant", "admin_autostart")


def system_label(system_id: str) -> str:
    item = SYSTEM_ACTIONS_BY_ID.get(str(system_id or ""))
    return item["label"] if item else ""


def default_system_params(system_id: str) -> dict:
    sid = str(system_id or "")
    if sid in ("shutdown", "restart"):
        return {"confirm": True}
    if sid in ("pwsh", "cmd"):
        return {
            "command": "",
            "cwd": "",
            "show_window": False,
            "elevate": False,
            "elevate_mode": "instant",
        }
    return {}


def default_run_params() -> dict:
    return {"path": "", "elevate": False, "elevate_mode": "instant"}


def default_action_params(action_type: str, system_id: str = "") -> dict:
    if action_type == "run":
        return default_run_params()
    if action_type == "system":
        return default_system_params(system_id)
    return {}
