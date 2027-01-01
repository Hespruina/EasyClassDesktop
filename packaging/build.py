"""EasyClassDesktop 一键构建脚本。

用法：
  python packaging/build.py                 # 构建全部应用 + Randamer 包 + 安装包
  python packaging/build.py --skip-installer
  python packaging/build.py --only EasyCore,EasyClassLauncher
  python packaging/build.py --skip-build    # 仅组装安装目录 / 包 / 安装器
  NUITKA_JOBS=4 python packaging/build.py   # 显式指定 C 编译并行数（CI 用）
  NUITKA_LTO=yes python packaging/build.py  # 覆盖默认，开启链接时优化

编译缓存：MSVC 下 Nuitka 使用内联 clcache 缓存 C 编译产物，缓存目录由
CLCACHE_DIR 环境变量控制（Nuitka 没有 --cache-dir 参数）。本脚本默认指向
build/clcache，CI 可覆盖为 actions/cache 的目录以复用编译中间产物。
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
ENTRIES = ROOT / "packaging" / "entries"
BUILD_DIR = ROOT / "build" / "nuitka"
DIST = ROOT / "dist"
INSTALL_STAGE = DIST / "install"
CLCACHE_DIR = ROOT / "build" / "clcache"


def _find_iscc() -> Path:
    candidates = []
    env_path = os.environ.get("ISCC_PATH")
    if env_path:
        candidates.append(env_path)
    for version in ("7", "6"):
        candidates.append(rf"C:\Program Files (x86)\Inno Setup {version}\ISCC.exe")
        candidates.append(rf"C:\Program Files\Inno Setup {version}\ISCC.exe")
    found = shutil.which("ISCC")
    if found:
        candidates.append(found)
    for cand in candidates:
        if cand and Path(cand).is_file():
            return Path(cand)
    return Path(r"C:\Program Files (x86)\Inno Setup 7\ISCC.exe")


ISCC = _find_iscc()
ECLOUD_ROOT = ROOT.parent / "EasyCore"
RANDAMER_SRC = ROOT.parent / "randamer"
MANIFEST_PATH = ROOT / "tools" / "randamer" / "ec-package.json"

APPS = {
    "EasyCore": {
        "entry": "EasyCore.py",
        "data": [
            ("resources", "resources"),
            ("src/easycore_local/web", "web"),
            ("../EasyCore/models", "models"),
        ],
        "files": [("../EasyCore/public/console.html", "web/console.html")],
        "console": "disable",
        "icon": "resources/logo.ico",
        "plugins": [
            "--include-package=onnxruntime",
            "--include-package-data=onnxruntime",
            "--include-package-data=pypinyin",
        ],
    },
    "EasyClassLauncher": {
        "entry": "EasyClassLauncher.py",
        "data": [("resources", "resources"), ("src/launcher/web", "web")],
        "console": "disable",
        "icon": "resources/logo.ico",
    },
    "EasyClassWebview": {
        "entry": "EasyClassWebview.py",
        "data": [("resources", "resources")],
        "console": "disable",
        "icon": "resources/logo.ico",
    },
    "EasyClassWidgets": {
        "entry": "EasyClassWidgets.py",
        "data": [("resources", "resources")],
        "console": "disable",
        "icon": "resources/logo.ico",
        "plugins": ["--enable-plugin=pyside6", "--include-module=PySide6.QtSvg"],
    },
    "EasyClassAdministratorTool": {
        "entry": "EasyClassAdministratorTool.py",
        "data": [("resources", "resources")],
        "console": "disable",
        "icon": "resources/logo.ico",
    },
    "EasyClassPackageManager": {
        "entry": "EasyClassPackageManager.py",
        "data": [("resources", "resources")],
        "console": "force",
        "icon": "resources/logo.ico",
    },
    # EasyClassUpdater：仅存在于安装程序内（释放到 Inno 临时目录，不落地 {app}），
    # 每次安装/更新运行一次：数据自检 / 目录整理 / 链式迁移 / 损坏修复与原子替换。
    "EasyClassUpdater": {
        "entry": "EasyClassUpdater.py",
        "data": [],
        "console": "force",
        "icon": "resources/logo.ico",
    },
    "Randamer": {
        "entry": "Randamer.py",
        "data": [("../randamer", "randamer"), ("resources", "resources")],
        "files": [("../randamer/favicon.ico", "logo.ico"), ("../randamer/logo.png", "logo.png")],
        "console": "disable",
        "icon": "../randamer/favicon.ico",
    },
    "RandamerBackend": {
        "entry": "RandamerBackend.py",
        "data": [],
        "console": "disable",
        "icon": "../randamer/favicon.ico",
    },
    "EasyCounter": {
        "entry": "EasyCounter.py",
        "data": [
            ("../easycounter", "easycounter"),
            ("../assets", "assets"),
            ("src/tool_app/web", "web"),
            ("resources", "resources"),
        ],
        "files": [("../easycounter/favicon.ico", "logo.ico"), ("../easycounter/logo.png", "logo.png")],
        "console": "disable",
        "icon": "../easycounter/favicon.ico",
    },
    "EasyTasks": {
        "entry": "EasyTasks.py",
        "data": [("../easytasks", "easytasks"), ("src/tool_app/web", "web"), ("resources", "resources")],
        "files": [("../easytasks/favicon.ico", "logo.ico"), ("../easytasks/logo.png", "logo.png")],
        "console": "disable",
        "icon": "../easytasks/favicon.ico",
    },
    "EasySeats": {
        "entry": "EasySeats.py",
        "data": [("../easyseats", "easyseats"), ("src/tool_app/web", "web"), ("resources", "resources")],
        "files": [("../easyseats/favicon.ico", "logo.ico"), ("../easyseats/logo.png", "logo.png")],
        "console": "disable",
        "icon": "../easyseats/favicon.ico",
    },
    "EasyScore": {
        "entry": "EasyScore.py",
        "data": [("../easyscore", "easyscore"), ("src/tool_app/web", "web"), ("resources", "resources")],
        "files": [("../easyscore/favicon.ico", "logo.ico"), ("../easyscore/logo.png", "logo.png")],
        "console": "disable",
        "icon": "../easyscore/favicon.ico",
    },
    "EasyTextCounter": {
        "entry": "EasyTextCounter.py",
        "data": [("../easytextcounter", "easytextcounter"), ("src/tool_app/web", "web"), ("resources", "resources")],
        "files": [("../easytextcounter/favicon.ico", "logo.ico"), ("../easytextcounter/logo.png", "logo.png")],
        "console": "disable",
        "icon": "../easytextcounter/favicon.ico",
    },
    "FloDot": {
        "entry": "FloDot.py",
        "data": [("src/flodot_app/web", "web"), ("resources", "resources")],
        "files": [("tools/flodot/logo.png", "logo.png"), ("tools/flodot/logo.ico", "logo.ico")],
        "console": "disable",
        "icon": "tools/flodot/logo.ico",
    },
}

# 工具应用（独立安装包）-> 包源目录名（tools/<目录>/ec-package.json）
PACKAGE_APPS = {
    "Randamer": "randamer",
    "EasyCounter": "easycounter",
    "EasyTasks": "easytasks",
    "EasySeats": "easyseats",
    "EasyScore": "easyscore",
    "EasyTextCounter": "easytextcounter",
}


def run(cmd, cwd=None, env=None):
    print("\n>>>", " ".join(str(c) for c in cmd), flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd or ROOT), env=env)
    if proc.returncode != 0:
        raise SystemExit(f"命令失败（{proc.returncode}）: {cmd[0]}")


def _validate_easycore_sources():
    """构建 EasyCore 前确认所需资源齐全，避免静默产出缺模型/控制台的发布包。

    本地数据核为桌面端自研独立实现（src/localdata_core），不依赖上游 EasyCore/app。
    """
    upstream = ROOT.parent / "EasyCore"
    missing = []
    if not (upstream / "models" / "textcounter" / "model.onnx").is_file():
        missing.append(f"{upstream / 'models' / 'textcounter' / 'model.onnx'}（易字数本地识别模型）")
    if not (upstream / "public" / "console.html").is_file():
        missing.append(f"{upstream / 'public' / 'console.html'}（管理控制台页面）")
    if missing:
        raise SystemExit(
            "构建 EasyCore 缺少所需资源（请先准备同级 ../EasyCore 目录）:\n  - "
            + "\n  - ".join(missing)
        )


def build_app(name: str):
    spec = APPS[name]
    if name == "EasyCore":
        _validate_easycore_sources()
    # 自动构建默认关 LTO（链接快）；手动触发可经 NUITKA_LTO=yes 开启（产物更小）。
    lto = os.environ.get("NUITKA_LTO", "no").strip() or "no"
    cmd = [
        sys.executable,
        "-m",
        "nuitka",
        "--standalone",
        "--msvc=latest",
        "--assume-yes-for-downloads",
        f"--output-dir={BUILD_DIR}",
        f"--lto={lto}",
        "--windows-console-mode=" + spec.get("console", "disable"),
        f"--windows-icon-from-ico={spec['icon']}",
    ]
    jobs = os.environ.get("NUITKA_JOBS", "").strip()
    if jobs:
        cmd.append(f"--jobs={jobs}")
    cmd += spec.get("plugins", [])
    for src, dest in spec.get("data", []):
        cmd.append(f"--include-data-dir={src}={dest}")
    for src, dest in spec.get("files", []):
        cmd.append(f"--include-data-files={src}={dest}")
    cmd.append(str(ENTRIES / spec["entry"]))
    env = dict(**os.environ)
    py_paths = [str(SRC)]
    upstream_easycore = ROOT.parent / "EasyCore"
    if upstream_easycore.is_dir():
        py_paths.append(str(upstream_easycore))
    if env.get("PYTHONPATH"):
        py_paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = ";".join(py_paths)
    # clcache 默认落在用户目录，CI 每次 runner 都是干净的；显式指向工作区目录，
    # 让 actions/cache 能持久化。只设默认值，不覆盖外部显式指定的 CLCACHE_DIR。
    env.setdefault("CLCACHE_DIR", str(CLCACHE_DIR))
    run(cmd, cwd=ROOT, env=env)


def assemble_install_stage():
    if INSTALL_STAGE.exists():
        shutil.rmtree(INSTALL_STAGE)
    INSTALL_STAGE.mkdir(parents=True, exist_ok=True)
    for name in (
        "EasyClassLauncher",
        "EasyClassAdministratorTool",
        "EasyCore",
        "EasyClassWebview",
        "EasyClassWidgets",
        "EasyClassPackageManager",
    ):
        src = BUILD_DIR / f"{name}.dist"
        if not src.exists():
            raise SystemExit(f"缺少构建产物: {src}")
        shutil.copytree(src, INSTALL_STAGE / name)
    apps_stage = INSTALL_STAGE / "apps"
    apps_stage.mkdir(exist_ok=True)
    # 内置应用：随桌面安装包自带，无需通过应用中心手动安装
    builtin_apps = {"FloDot": "flodot"}
    for app_id, source_name in builtin_apps.items():
        src = BUILD_DIR / f"{app_id}.dist"
        if not src.is_dir():
            raise SystemExit(f"缺少内置应用构建产物: {src}")
        dst = apps_stage / app_id
        shutil.copytree(src, dst)
        manifest_src = ROOT / "tools" / source_name / "ec-package.json"
        if not manifest_src.is_file():
            raise SystemExit(f"缺少内置应用清单: {manifest_src}")
        shutil.copy2(manifest_src, dst / "ec-package.json")
        for file_name in ("logo.png", "logo.ico"):
            fsrc = ROOT / "tools" / source_name / file_name
            if fsrc.is_file() and not (dst / file_name).exists():
                shutil.copy2(fsrc, dst / file_name)
        print("已安装内置应用:", dst)

    # EasyClassUpdater：独立 staging（不进 INSTALL_STAGE —— 它不落地 {app}，
    # 由 installer.iss 经 [Files] DestDir={tmp}\EasyClassUpdater +
    # ExtractTemporaryFiles 释放到临时目录）。Nuitka 产物是 standalone 目录：exe 依赖
    # 同目录的 python313.dll 等运行时文件，必须整目录进安装包；只拷 exe 会在安装时
    # 因缺少 python313.dll 无法启动。
    updater_dist = BUILD_DIR / "EasyClassUpdater.dist"
    if not (updater_dist / "EasyClassUpdater.exe").is_file():
        raise SystemExit(f"缺少构建产物: {updater_dist}")
    updater_stage = DIST / "updater"
    if updater_stage.exists():
        shutil.rmtree(updater_stage)
    shutil.copytree(updater_dist, updater_stage)
    print("已组装更新器:", updater_stage)
    print("已组装安装目录:", INSTALL_STAGE)


def _merge_randamer_backend(dist_dir: Path):
    """打包 Randamer 前把 RandamerBackend 构建产物并入 backend/ 子目录。"""
    src = BUILD_DIR / "RandamerBackend.dist"
    if not src.is_dir():
        print(f"警告：缺少 RandamerBackend 构建产物 {src}，Randamer 包将不包含应用后端")
        return
    dst = dist_dir / "backend"
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst)
    print("已并入 Randamer 应用后端:", dst)


def build_tool_package(app_id: str):
    """将一个工具应用（dist 目录）打包成应用中心可安装的 package.zip + metadata.json。"""
    import hashlib
    import json

    source_name = PACKAGE_APPS.get(app_id)
    if not source_name:
        return None
    manifest_path = ROOT / "tools" / source_name / "ec-package.json"
    dist_dir = BUILD_DIR / f"{app_id}.dist"
    if not manifest_path.exists():
        print(f"跳过 {app_id}：缺少清单 {manifest_path}")
        return None
    if not (dist_dir / f"{app_id}.exe").exists():
        print(f"跳过 {app_id}：缺少构建产物 {dist_dir}")
        return None
    if app_id == "Randamer":
        _merge_randamer_backend(dist_dir)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    package_id = str(manifest["id"])
    out_dir = DIST / "packages" / package_id
    out_dir.mkdir(parents=True, exist_ok=True)
    # 清理该应用目录下的旧产物
    for old in out_dir.glob("*"):
        if old.is_file():
            old.unlink()
    zip_path = out_dir / "package.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(manifest_path, "ec-package.json")
        for file in sorted(dist_dir.rglob("*")):
            if file.is_file():
                rel = file.relative_to(dist_dir).as_posix()
                if rel == "ec-package.json":
                    continue
                zf.write(file, rel)

    digest = hashlib.sha256()
    with open(zip_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    sha256 = digest.hexdigest()
    size = zip_path.stat().st_size

    # 图标优先取 dist 根目录（构建时已随 files 复制），兼容从同级源码目录取
    logo_candidates = [
        dist_dir / "logo.png",
        ROOT.parent / source_name / "logo.png",
        DIST / "packages" / package_id / "logo.png",
    ]
    logo_dst = out_dir / "logo.png"
    for logo_src in logo_candidates:
        if logo_src.exists():
            if logo_src.resolve() != logo_dst.resolve():
                shutil.copy2(logo_src, logo_dst)
            break
    # dist 根目录若没有图标文件，补充到发布目录
    if not (dist_dir / "logo.ico").exists():
        ico_src = ROOT.parent / source_name / "favicon.ico"
        if ico_src.exists():
            shutil.copy2(ico_src, dist_dir / "logo.ico")

    metadata = dict(manifest)
    metadata["icon"] = "logo.png"
    metadata["logo"] = "logo.png"
    metadata["filename"] = "package.zip"
    metadata["sha256"] = sha256
    metadata["size"] = size
    distributions = [
        {
            "type": "cloud",
            "url": f"/api/packages/{package_id}/download",
            "sha256": sha256,
            "size": size,
        }
    ]
    extra_dist_file = ROOT / "tools" / source_name / "distributions.json"
    if extra_dist_file.exists():
        try:
            extra = json.loads(extra_dist_file.read_text(encoding="utf-8"))
            if isinstance(extra, list):
                distributions.extend(extra)
        except Exception as exc:
            print("警告：distributions.json 解析失败，已忽略:", exc)
    metadata["distributions"] = distributions
    metadata_path = out_dir / "metadata.json"
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    print("已生成应用包目录:", out_dir, f"({size/1024/1024:.1f} MB)")

    if ECLOUD_ROOT.is_dir():
        cloud_dir = ECLOUD_ROOT / "packages" / package_id
        cloud_dir.mkdir(parents=True, exist_ok=True)
        for old in cloud_dir.glob("*"):
            if old.is_file():
                old.unlink()
        for name in ("package.zip", "logo.png", "metadata.json"):
            src = out_dir / name
            if src.exists():
                shutil.copy2(src, cloud_dir / name)
        print("已同步云端 EasyCore 包目录:", cloud_dir)
    return zip_path


def build_randamer_package():
    return build_tool_package("Randamer")


def app_version() -> str:
    """读取唯一版本来源 src/easyclass_sdk/__init__.py 的 __version__。"""
    version_file = SRC / "easyclass_sdk" / "__init__.py"
    text = version_file.read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*["\']([^"\']+)["\']', text, re.MULTILINE)
    if not match:
        raise SystemExit(f"无法从 {version_file} 读取 __version__")
    return match.group(1)


def _iss_section(text: str, name: str) -> str:
    """提取 installer.iss 中 [name] 段的正文（不含标题行）。"""
    lines = []
    in_section = False
    want = "[" + name + "]"
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_section = stripped.lower() == want.lower()
            continue
        if in_section:
            lines.append(line)
    return "\n".join(lines)


def _iss_directive(text: str, key: str) -> str:
    match = re.search(r"^\s*" + re.escape(key) + r"\s*=\s*(.+?)\s*$", text, re.MULTILINE)
    return match.group(1).strip() if match else ""


def validate_contracts(iss_text=None):
    """构建期契约校验：installer.iss 与 Python 侧的手工同步项必须一致。

    包括：进程清单（[UninstallRun] taskkill vs workflow.PROCESS_NAMES）、
    updater 退出码常量、安装目录/数据根/迁移子目录名与 AppId。
    不一致直接终止构建，避免运行时静默走错分支或漏杀进程。
    """
    if iss_text is None:
        iss_text = (ROOT / "packaging" / "installer.iss").read_text(encoding="utf-8")
    if str(SRC) not in sys.path:
        sys.path.insert(0, str(SRC))
    from easyclass_sdk import paths as sdk_paths
    from updater import (EXIT_CORRUPT, EXIT_ERROR, EXIT_LAYOUT_CANCELLED,
                         EXIT_LAYOUT_REPAIRED, EXIT_LAYOUT_UNSAFE, EXIT_OK,
                         EXIT_REPAIR_FAILED)
    from updater import layout, workflow

    problems = []

    # 1) 进程清单：[UninstallRun] 的 taskkill /IM 与 workflow.PROCESS_NAMES 一致
    uninstall_section = _iss_section(iss_text, "UninstallRun")
    iss_procs = re.findall(r'/IM\s+"?([^\s"/]+\.exe)"?', uninstall_section, re.IGNORECASE)
    py_procs = list(workflow.PROCESS_NAMES)
    if len(iss_procs) != len(set(iss_procs)):
        problems.append("installer.iss [UninstallRun] 存在重复的 taskkill 进程名")
    if set(iss_procs) != set(py_procs):
        missing = sorted(set(py_procs) - set(iss_procs))
        extra = sorted(set(iss_procs) - set(py_procs))
        problems.append("进程清单不一致：iss 缺少 %s，python 缺少 %s" % (missing, extra))

    # 2) 退出码常量
    expected_codes = {
        "UpdaterExitOk": EXIT_OK,
        "UpdaterExitCorrupt": EXIT_CORRUPT,
        "UpdaterExitRepairFailed": EXIT_REPAIR_FAILED,
        "UpdaterExitError": EXIT_ERROR,
        "UpdaterExitLayoutCancelled": EXIT_LAYOUT_CANCELLED,
        "UpdaterExitLayoutRepaired": EXIT_LAYOUT_REPAIRED,
        "UpdaterExitLayoutUnsafe": EXIT_LAYOUT_UNSAFE,
    }
    code_section = _iss_section(iss_text, "Code")
    actual_codes = {name: int(value) for name, value in re.findall(
        r"\b(UpdaterExit\w+)\s*=\s*(\d+)\s*;", code_section)}
    for name, val in expected_codes.items():
        if actual_codes.get(name) != val:
            problems.append("退出码不一致：iss %s=%s，python=%s"
                            % (name, actual_codes.get(name), val))
    extra_codes = sorted(set(actual_codes) - set(expected_codes))
    if extra_codes:
        problems.append("iss 存在未登记的退出码常量：%s" % "、".join(extra_codes))

    # 3) 目录名与路径：安装目录 / 数据根 / 迁移子目录
    app_dir = sdk_paths.APP_DIR_NAME
    if layout.DEFAULT_SUBDIR.lower() != app_dir.lower():
        problems.append("迁移子目录名不一致：layout.DEFAULT_SUBDIR=%s，paths.APP_DIR_NAME=%s"
                        % (layout.DEFAULT_SUBDIR, app_dir))
    default_dir = _iss_directive(iss_text, "DefaultDirName")
    default_norm = default_dir.replace("/", "\\").rstrip("\\").lower()
    if not default_norm.endswith(("programs\\" + app_dir).lower()):
        problems.append("installer.iss DefaultDirName 不是 <localappdata>\\Programs\\%s：%r"
                        % (app_dir, default_dir))
    m = re.search(
        r"function\s+DataRootDir\s*\(\s*\)\s*:\s*String\s*;.*?ExpandConstant\('([^']+)'\)",
        iss_text, re.DOTALL | re.IGNORECASE)
    data_root_expr = m.group(1) if m else ""
    if not data_root_expr.replace("/", "\\").rstrip("\\").lower().endswith("\\" + app_dir.lower()):
        problems.append("installer.iss DataRootDir 末级不是 %s：%r" % (app_dir, data_root_expr))
    if default_norm and default_norm == data_root_expr.replace("/", "\\").rstrip("\\").lower():
        problems.append("installer.iss 安装目录与数据根不能相同：%s" % default_dir)

    # 4) AppId
    if layout.APP_ID not in iss_text:
        problems.append("installer.iss 的 AppId 与 layout.APP_ID 不一致")

    if problems:
        raise SystemExit("构建契约校验失败：\n  - " + "\n  - ".join(problems))


def build_installer():
    if not ISCC.exists():
        raise SystemExit(f"未找到 Inno Setup 编译器: {ISCC}")
    validate_contracts()
    version = app_version()
    run([str(ISCC), f"/DMyAppVersion={version}", str(ROOT / "packaging" / "installer.iss")])
    outputs = sorted(DIST.glob("EasyClassDesktop-Setup-*.exe"))
    if outputs:
        print("安装包:", outputs[-1])
    else:
        raise SystemExit("未找到安装包输出")


def _reconfigure_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv=None):
    _reconfigure_stdio()
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="")
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--skip-installer", action="store_true")
    parser.add_argument("--skip-assemble", action="store_true")
    args = parser.parse_args(argv)

    validate_contracts()

    names = [n.strip() for n in args.only.split(",") if n.strip()]
    if not args.skip_build:
        targets = names or list(APPS.keys())
        for name in targets:
            if name not in APPS:
                raise SystemExit(f"未知应用: {name}")
            print(f"\n===== 构建 {name} =====", flush=True)
            build_app(name)

    if names and not args.skip_assemble:
        # 若仅构建了部分应用，则跳过整体组装（除非产物齐全）
        pass

    if not args.skip_assemble and not names:
        assemble_install_stage()
    # 构建所有已具备 dist 产物的工具应用包（支持单独 --only 构建与组装阶段）
    for _app_id in PACKAGE_APPS:
        if names and _app_id not in names:
            continue
        if (BUILD_DIR / f"{_app_id}.dist" / f"{_app_id}.exe").exists():
            build_tool_package(_app_id)
    if not args.skip_installer and not names:
        build_installer()
    print("\n构建流程结束")


if __name__ == "__main__":
    main()
