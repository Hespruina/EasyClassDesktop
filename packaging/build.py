"""EasyClassDesktop 一键构建脚本。

用法：
  python packaging/build.py                 # 构建全部应用 + Randamer 包 + 安装包
  python packaging/build.py --skip-installer
  python packaging/build.py --only EasyCore,EasyClassLauncher
  python packaging/build.py --skip-build    # 仅组装安装目录 / 包 / 安装器
"""
import argparse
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
ISCC = Path(r"C:\Program Files (x86)\Inno Setup 7\ISCC.exe")
ECLOUD_ROOT = ROOT.parent / "EasyCore"
RANDAMER_SRC = ROOT.parent / "randamer"
MANIFEST_PATH = ROOT / "tools" / "randamer" / "ec-package.json"

APPS = {
    "EasyCore": {
        "entry": "EasyCore.py",
        "data": [("resources", "resources"), ("src/easycore_local/web", "web")],
        "console": "disable",
        "icon": "resources/logo.ico",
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
        "plugins": ["--enable-plugin=pyside6"],
    },
    "EasyClassPackageManager": {
        "entry": "EasyClassPackageManager.py",
        "data": [("resources", "resources")],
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
}


def run(cmd, cwd=None, env=None):
    print("\n>>>", " ".join(str(c) for c in cmd), flush=True)
    proc = subprocess.run(cmd, cwd=str(cwd or ROOT), env=env)
    if proc.returncode != 0:
        raise SystemExit(f"命令失败（{proc.returncode}）: {cmd[0]}")


def build_app(name: str):
    spec = APPS[name]
    cmd = [
        sys.executable,
        "-m",
        "nuitka",
        "--standalone",
        "--msvc=latest",
        "--assume-yes-for-downloads",
        f"--output-dir={BUILD_DIR}",
        "--windows-console-mode=" + spec.get("console", "disable"),
        f"--windows-icon-from-ico={spec['icon']}",
    ]
    cmd += spec.get("plugins", [])
    for src, dest in spec.get("data", []):
        cmd.append(f"--include-data-dir={src}={dest}")
    for src, dest in spec.get("files", []):
        cmd.append(f"--include-data-files={src}={dest}")
    cmd.append(str(ENTRIES / spec["entry"]))
    env = dict(**__import__("os").environ)
    env["PYTHONPATH"] = str(SRC) + ((";" + env["PYTHONPATH"]) if env.get("PYTHONPATH") else "")
    run(cmd, cwd=ROOT, env=env)


def assemble_install_stage():
    if INSTALL_STAGE.exists():
        shutil.rmtree(INSTALL_STAGE)
    INSTALL_STAGE.mkdir(parents=True, exist_ok=True)
    for name in ("EasyClassLauncher", "EasyCore", "EasyClassWebview", "EasyClassWidgets", "EasyClassPackageManager"):
        src = BUILD_DIR / f"{name}.dist"
        if not src.exists():
            raise SystemExit(f"缺少构建产物: {src}")
        shutil.copytree(src, INSTALL_STAGE / name)
    (INSTALL_STAGE / "apps").mkdir(exist_ok=True)
    print("已组装安装目录:", INSTALL_STAGE)


def build_randamer_package():
    import hashlib
    import json

    dist_dir = BUILD_DIR / "Randamer.dist"
    if not (dist_dir / "Randamer.exe").exists():
        raise SystemExit(f"缺少 Randamer 构建产物: {dist_dir}")
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    version = str(manifest["version"])
    package_id = str(manifest["id"])
    out_dir = DIST / "packages" / package_id
    out_dir.mkdir(parents=True, exist_ok=True)
    # 清理该应用目录下的旧产物
    for old in out_dir.glob("*"):
        if old.is_file():
            old.unlink()
    zip_path = out_dir / "package.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.write(MANIFEST_PATH, "ec-package.json")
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

    logo_src = RANDAMER_SRC / "logo.png"
    logo_dst = out_dir / "logo.png"
    if logo_src.exists():
        shutil.copy2(logo_src, logo_dst)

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
    extra_dist_file = ROOT / "tools" / "randamer" / "distributions.json"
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
    print("已生成 Randamer 包目录:", out_dir, f"({size/1024/1024:.1f} MB)")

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


def build_installer():
    if not ISCC.exists():
        raise SystemExit(f"未找到 Inno Setup 编译器: {ISCC}")
    run([str(ISCC), str(ROOT / "packaging" / "installer.iss")])
    outputs = sorted(DIST.glob("EasyClassDesktop-Setup-*.exe"))
    if outputs:
        print("安装包:", outputs[-1])
    else:
        raise SystemExit("未找到安装包输出")


def build_cloud_deploy_package():
    """打包云端 EasyCore（含 packages 目录）为可上传服务器的 zip。"""
    out = DIST / "EasyCore-deploy.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    skip_dirs = {"data", "__pycache__", ".git", ".venv", "venv", "tests", "logs"}
    count = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for file in sorted(ECLOUD_ROOT.rglob("*")):
            if not file.is_file():
                continue
            rel = file.relative_to(ECLOUD_ROOT)
            if any(part in skip_dirs for part in rel.parts):
                continue
            if rel.name.endswith((".pyc", ".pyo", ".log")) or rel.name == "EasyCore.zip":
                continue
            zf.write(file, rel.as_posix())
            count += 1
    print("已生成云端 EasyCore 部署包:", out, f"({count} 个文件, {out.stat().st_size/1024/1024:.1f} MB)")


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", default="")
    parser.add_argument("--skip-build", action="store_true")
    parser.add_argument("--skip-installer", action="store_true")
    parser.add_argument("--skip-assemble", action="store_true")
    args = parser.parse_args(argv)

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
    if not args.skip_build or not args.only:
        if (BUILD_DIR / "Randamer.dist" / "Randamer.exe").exists():
            build_randamer_package()
    if not args.skip_assemble and not names:
        build_cloud_deploy_package()
    if not args.skip_installer and not names:
        build_installer()
    print("\n构建流程结束")


if __name__ == "__main__":
    main()
