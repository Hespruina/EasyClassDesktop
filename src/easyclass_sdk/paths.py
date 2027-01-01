"""路径、运行时状态与配置解析。"""
import json
import os
import sys
import time
from pathlib import Path

COMPILED = "__compiled__" in globals()

#: 安装目录与数据根默认末级同名但位置不同，切勿混用：
#: - 安装目录：%LOCALAPPDATA%\Programs\EasyClassDesktop（install_dir()）
#: - 数据根：  %LOCALAPPDATA%\EasyClassDesktop（data_root()）
APP_DIR_NAME = "EasyClassDesktop"
#: 安装目录相对 LOCALAPPDATA 的子路径
DEFAULT_INSTALL_SUBPATH = ("Programs", APP_DIR_NAME)

SERVICE_SPECS = {
    "easycore": {"exe": "EasyCore", "runtime": "easycore", "args": ["--daemon"], "title": "EasyCore"},
    # 本地数据核复用云端 EasyCore 业务模块（同一 EasyCore 可执行文件按参数切换入口）
    "localdata": {"exe": "EasyCore", "runtime": "localdata", "args": ["--local-data-core"], "title": "EasyClassLocalDataCore"},
    "webview": {"exe": "EasyClassWebview", "runtime": "webview", "args": ["--daemon"], "title": "EasyClassWebview"},
    "widgets": {"exe": "EasyClassWidgets", "runtime": "widgets", "args": ["--daemon"], "title": "EasyClassWidgets"},
    "launcher": {"exe": "EasyClassLauncher", "runtime": "launcher", "args": ["--daemon"], "title": "EasyClassLauncher"},
    "packagemanager": {"exe": "EasyClassPackageManager", "runtime": "packagemanager", "args": [], "title": "EasyClassPackageManager"},
}

DEFAULT_CONFIG = {
    "cloud_base": "https://easyclass.zhrhello.top/easycore",
    "cloud_backup_base": "https://easyclass-cf.zhrhello.top/easycore",
    # 0 表示不限制 WebView 窗口数量
    "webview_max_instances": 0,
    # 自动更新组件（默认关闭，由设置页开关控制）
    "auto_update": False,
}


def is_compiled() -> bool:
    return COMPILED


def local_appdata() -> Path:
    raw = os.environ.get("LOCALAPPDATA")
    if raw:
        return Path(raw)
    return Path.home() / "AppData" / "Local"


def data_root() -> Path:
    """用户数据根（LOCALAPPDATA\\EasyClassDesktop），与安装目录无关。"""
    raw = os.environ.get("EASYCLASS_DATA_DIR")
    if raw:
        return Path(raw).expanduser().resolve()
    return local_appdata() / APP_DIR_NAME


def runtime_dir() -> Path:
    p = data_root() / "runtime"
    p.mkdir(parents=True, exist_ok=True)
    return p


def logs_dir() -> Path:
    p = data_root() / "logs"
    p.mkdir(parents=True, exist_ok=True)
    return p


def app_data_dir() -> Path:
    p = data_root() / "data"
    p.mkdir(parents=True, exist_ok=True)
    return p


def install_dir() -> Path:
    """程序安装目录（LOCALAPPDATA\\Programs\\EasyClassDesktop），注意不是 data_root()。"""
    raw = os.environ.get("EASYCLASS_INSTALL_DIR")
    if raw:
        return Path(raw).expanduser().resolve()
    if COMPILED:
        here = Path(sys.executable).resolve().parent
        for cand in [here, *here.parents]:
            # 安装根目录的判定：必须同时存在核心应用与 apps 目录（或其它核心应用），
            # 避免把 <安装目录>/EasyClassLauncher 误判为安装根（其内也有同名 exe）。
            has_core = (cand / "EasyCore").is_dir() or (cand / "EasyCore.exe").exists()
            has_root_layout = (
                (cand / "apps").is_dir()
                or (cand / "EasyClassWebview").is_dir()
                or (cand / "EasyClassWebview.exe").exists()
            )
            if has_core and has_root_layout:
                return cand
    return local_appdata().joinpath(*DEFAULT_INSTALL_SUBPATH)


def apps_dir() -> Path:
    p = install_dir() / "apps"
    return p


def core_exe(name: str) -> Path:
    """核心/管理端可执行文件路径（兼容子目录与根目录两种布局）。"""
    root = install_dir()
    sub = root / name / f"{name}.exe"
    if sub.exists():
        return sub
    flat = root / f"{name}.exe"
    if flat.exists():
        return flat
    return sub


def service_exe(service: str) -> Path:
    return core_exe(SERVICE_SPECS[service]["exe"])


def source_root():
    """源码直跑模式根目录（设置 EASYCLASS_SOURCE_ROOT 时生效）。"""
    raw = os.environ.get("EASYCLASS_SOURCE_ROOT")
    if not raw:
        return None
    try:
        root = Path(raw).expanduser().resolve()
    except Exception:
        return None
    return root if root.is_dir() else None


def source_env(base=None) -> dict:
    env = dict(base if base is not None else os.environ)
    root = source_root()
    if root:
        src = str(root / "src")
        existing = str(env.get("PYTHONPATH") or "")
        parts = [p for p in existing.split(os.pathsep) if p]
        if src not in parts:
            parts.insert(0, src)
        env["PYTHONPATH"] = os.pathsep.join(parts)
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def service_command(service: str):
    """返回 (命令参数列表, 工作目录)：优先已安装可执行文件，源码直跑模式回退到源码入口。"""
    spec = SERVICE_SPECS[service]
    exe = service_exe(service)
    args = list(spec.get("args") or [])
    if exe.exists():
        return [str(exe), *args], exe.parent
    root = source_root()
    if root:
        entry = root / "packaging" / "entries" / f"{spec['exe']}.py"
        if entry.is_file():
            return [sys.executable, str(entry), *args], root
    raise FileNotFoundError(f"找不到服务程序: {exe}")


def resources_dir() -> Path:
    if COMPILED:
        return Path(sys.executable).resolve().parent / "resources"
    return Path(__file__).resolve().parents[2] / "resources"


def runtime_file(name: str) -> Path:
    return runtime_dir() / f"{name}.json"


def read_json(path: Path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def write_json_atomic(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    # Windows 上目标文件正被其他进程读取时 os.replace 可能短暂失败，重试几次
    last_err = None
    for _ in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError as exc:
            last_err = exc
            time.sleep(0.03)
    try:
        tmp.unlink(missing_ok=True)
    except Exception:
        pass
    if last_err is not None:
        raise last_err


def read_runtime(name: str):
    data = read_json(runtime_file(name))
    if not isinstance(data, dict):
        return None
    try:
        data["port"] = int(data["port"])
    except Exception:
        return None
    return data


def write_runtime(name: str, data: dict) -> None:
    write_json_atomic(runtime_file(name), data)


def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    stored = read_json(data_root() / "config.json")
    if isinstance(stored, dict):
        cfg.update(stored)
    env_cloud = os.environ.get("EASYCLASS_CLOUD_BASE")
    if env_cloud:
        cfg["cloud_base"] = env_cloud
    env_cloud_backup = os.environ.get("EASYCLASS_CLOUD_BACKUP_BASE")
    if env_cloud_backup:
        cfg["cloud_backup_base"] = env_cloud_backup
    env_max = os.environ.get("EASYCLASS_WEBVIEW_MAX")
    if env_max:
        try:
            cfg["webview_max_instances"] = int(env_max)
        except ValueError:
            pass
    cfg["cloud_base"] = str(cfg.get("cloud_base") or DEFAULT_CONFIG["cloud_base"]).rstrip("/")
    cfg["cloud_backup_base"] = str(
        cfg.get("cloud_backup_base") or DEFAULT_CONFIG["cloud_backup_base"]
    ).rstrip("/")
    try:
        raw_max = cfg.get("webview_max_instances")
        cfg["webview_max_instances"] = max(0, int(raw_max if raw_max is not None else 0))
    except Exception:
        cfg["webview_max_instances"] = 0
    raw_auto_update = cfg.get("auto_update")
    if isinstance(raw_auto_update, bool):
        cfg["auto_update"] = raw_auto_update
    else:
        cfg["auto_update"] = str(raw_auto_update or "").strip().lower() in ("1", "true", "yes", "on")
    return cfg


def cloud_bases(cfg: dict = None) -> list:
    """返回云端地址列表：[主地址, 备用地址]（去重）。"""
    cfg = cfg or load_config()
    bases = []
    for key in ("cloud_base", "cloud_backup_base"):
        base = str(cfg.get(key) or "").strip().rstrip("/")
        if base and base not in bases:
            bases.append(base)
    return bases


def save_config(updates: dict) -> dict:
    cfg = load_config()
    cfg.update(updates or {})
    write_json_atomic(data_root() / "config.json", cfg)
    return cfg
