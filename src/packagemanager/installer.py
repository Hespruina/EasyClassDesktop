"""EasyClassPackageManager：云端目录解析、分发源 fallback、多线程下载、安装与快捷方式管理。

对云端的任何请求超时均为 30 秒。
安装包分发支持 metadata.json 中的 distributions 列表（按顺序 fallback）：
- cloud：云端包目录提供的下载地址（相对路径基于 cloud_base 解析）
- http/https：任意 HTTP(S) 外链
- webdav：WebDAV 文件地址（可选 username/password，使用 Basic Auth GET）
下载优先使用 Range 多线程（4 线程）；服务器不支持 Range 时自动回退单线程流式下载。
"""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from easyclass_sdk import cloud

CLOUD_TIMEOUT = 30
DOWNLOAD_THREADS = 4
MULTI_THREAD_MIN_BYTES = 1024 * 1024  # 1MB 以上才启用多线程
START_MENU_GROUP = "EasyClass课易"


def emit(event: str, **data):
    payload = {"event": event, "ts": time.time()}
    payload.update(data)
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _catalog_base(catalog_url: str) -> str:
    """由目录地址推导云端 base（保留 /easycore 等路径前缀，以 / 结尾）。"""
    url = catalog_url.rstrip("/")
    for suffix in ("/api/packages", "api/packages"):
        if url.endswith(suffix):
            return url[: -len(suffix)].rstrip("/") + "/"
    return url + "/"


def _resolve_url(base: str, url: str) -> str:
    url = str(url or "").strip()
    if url.startswith("http://") or url.startswith("https://"):
        return url
    if url.startswith("/"):
        return base.rstrip("/") + url
    return base.rstrip("/") + "/" + url


def resolve_package(catalog_url: str, package_id: str) -> dict:
    candidates = []
    if catalog_url:
        candidates.append(catalog_url)
    for base in cloud.ordered_bases():
        url = f"{base.rstrip('/')}/api/packages"
        if url not in candidates:
            candidates.append(url)
    last_exc = None
    for url in candidates:
        base = _catalog_base(url).rstrip("/")
        try:
            resp = requests.get(url, timeout=CLOUD_TIMEOUT, headers={"Accept": "application/json"})
            if resp.status_code in (502, 503, 504):
                raise cloud.CloudUnavailableError(f"云端返回异常状态: {resp.status_code}")
            resp.raise_for_status()
            data = resp.json()
            packages = data.get("packages") if isinstance(data, dict) else data
            if not isinstance(packages, list):
                raise RuntimeError("云端包目录格式错误")
            target = None
            for item in packages:
                if isinstance(item, dict) and str(item.get("id", "")).lower() == package_id.lower():
                    target = item
                    break
            if not target:
                raise RuntimeError(f"云端未找到应用包: {package_id}")
            cloud.mark_success(base)
            meta = dict(target)
            meta["_catalog_base"] = base
            return meta
        except Exception as exc:  # noqa: BLE001
            if not cloud.is_retryable(exc):
                raise
            last_exc = exc
            cloud.mark_failure(base)
            emit("progress", percent=2, message="主云端不可用，尝试备用云端…")
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("未配置云端地址")


def _safe_member(name: str) -> bool:
    if not name or name.startswith("/") or name.startswith("\\"):
        return False
    parts = name.replace("\\", "/").split("/")
    if any(p == ".." for p in parts):
        return False
    if len(parts[0]) == 2 and parts[0][1] == ":":
        return False
    return True


def _read_manifest_from_zip(zf: zipfile.ZipFile) -> dict:
    names = zf.namelist()
    manifest_name = None
    for n in names:
        if n.replace("\\", "/").lstrip("./") == "ec-package.json" or n == "ec-package.json":
            manifest_name = n
            break
    if not manifest_name:
        raise RuntimeError("安装包缺少 ec-package.json")
    try:
        manifest = json.loads(zf.read(manifest_name).decode("utf-8-sig"))
    except Exception as exc:
        raise RuntimeError(f"ec-package.json 解析失败: {exc}")
    if not isinstance(manifest, dict):
        raise RuntimeError("ec-package.json 格式错误")
    for field in ("id", "name", "version", "entry"):
        if not str(manifest.get(field) or "").strip():
            raise RuntimeError(f"ec-package.json 缺少字段: {field}")
    return manifest


def _validate_zip(zf: zipfile.ZipFile, package_id: str) -> dict:
    names = zf.namelist()
    for n in names:
        if not _safe_member(n):
            raise RuntimeError(f"安装包包含非法路径: {n}")
    manifest = _read_manifest_from_zip(zf)
    if str(manifest["id"]).lower() != package_id.lower():
        raise RuntimeError(f"包标识不匹配: 期望 {package_id}，实际 {manifest['id']}")
    entry = str(manifest["entry"]).replace("\\", "/")
    if entry not in [n.replace("\\", "/") for n in names]:
        raise RuntimeError(f"入口文件不存在: {entry}")
    manifest["_entry_norm"] = entry
    return manifest


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _auth_for(dist: dict):
    username = dist.get("username")
    if username:
        return (str(username), str(dist.get("password") or ""))
    return None


def _download_single(url: str, dest: Path, auth, progress_cb):
    with requests.get(url, stream=True, timeout=CLOUD_TIMEOUT, auth=auth) as resp:
        resp.raise_for_status()
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last_emit = 0.0
        with open(dest, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                fh.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last_emit > 0.12:
                    last_emit = now
                    progress_cb(done, total)
        progress_cb(done, total)
    return dest


def _download_multi(url: str, dest: Path, auth, total: int, progress_cb):
    parts = [dest.with_name(dest.name + f".part{i}") for i in range(DOWNLOAD_THREADS)]
    chunk = total // DOWNLOAD_THREADS
    ranges = []
    for i in range(DOWNLOAD_THREADS):
        start = i * chunk
        end = (start + chunk - 1) if i < DOWNLOAD_THREADS - 1 else total - 1
        ranges.append((i, start, end))
    done_bytes = [0] * DOWNLOAD_THREADS
    lock = __import__("threading").Lock()
    last_emit = [0.0]

    def worker(idx, start, end):
        part = parts[idx]
        headers = {"Range": f"bytes={start}-{end}"}
        with requests.get(url, headers=headers, stream=True, timeout=CLOUD_TIMEOUT, auth=auth) as resp:
            if resp.status_code != 206:
                raise RuntimeError(f"服务器未返回 206（实际 {resp.status_code}）")
            expected = end - start + 1
            written = 0
            with open(part, "wb") as fh:
                for data in resp.iter_content(chunk_size=64 * 1024):
                    if not data:
                        continue
                    fh.write(data)
                    written += len(data)
                    with lock:
                        done_bytes[idx] = written
                        now = time.time()
                        if now - last_emit[0] > 0.12:
                            last_emit[0] = now
                            progress_cb(sum(done_bytes), total)
            if written != expected:
                raise RuntimeError(f"分片大小不符: {written} != {expected}")
        with lock:
            done_bytes[idx] = end - start + 1

    try:
        with ThreadPoolExecutor(max_workers=DOWNLOAD_THREADS) as pool:
            futures = [pool.submit(worker, i, s, e) for i, s, e in ranges]
            for fut in futures:
                fut.result()
        with open(dest, "wb") as out:
            for part in parts:
                with open(part, "rb") as src:
                    shutil.copyfileobj(src, out, 1024 * 1024)
        progress_cb(total, total)
    finally:
        for part in parts:
            try:
                if part.exists():
                    part.unlink()
            except Exception:
                pass
    return dest


def _download_one(url: str, dest: Path, dist: dict, cb_factory):
    auth = _auth_for(dist)
    total = 0
    can_range = False
    try:
        head = requests.head(url, timeout=CLOUD_TIMEOUT, allow_redirects=True, auth=auth)
        if head.status_code < 400:
            total = int(head.headers.get("Content-Length") or 0)
            can_range = "bytes" in str(head.headers.get("Accept-Ranges") or "").lower()
    except Exception:
        pass
    if not can_range or total <= 0:
        # 部分服务器 HEAD 不返回 Accept-Ranges，用 1 字节 Range GET 探测
        try:
            with requests.get(url, headers={"Range": "bytes=0-0"}, stream=True, timeout=CLOUD_TIMEOUT, auth=auth) as probe:
                if probe.status_code == 206:
                    cr = str(probe.headers.get("Content-Range") or "")
                    if "/" in cr:
                        total = int(cr.rsplit("/", 1)[1])
                        can_range = total > 0
        except Exception:
            pass
    if can_range and total >= MULTI_THREAD_MIN_BYTES:
        try:
            emit("progress", percent=_pct(0.02), message=f"正在多线程下载（{DOWNLOAD_THREADS} 线程）…")
            return _download_multi(url, dest, auth, total, cb_factory("正在多线程下载中"))
        except Exception as exc:  # noqa: BLE001
            emit("progress", message=f"多线程下载失败（{exc}），回退单线程…")
            if dest.exists():
                try:
                    dest.unlink()
                except Exception:
                    pass
    return _download_single(url, dest, auth, cb_factory("正在下载安装包"))


_CURRENT_STAGE = {"stage_percent": 0}


def _pct(frac: float) -> int:
    base = _CURRENT_STAGE.get("base", 5)
    span = _CURRENT_STAGE.get("span", 65)
    return int(base + max(0.0, min(1.0, frac)) * span)


def _make_progress_cb(label: str = "正在下载安装包"):
    last = [-1]

    def cb(done, total):
        if total and total > 0:
            percent = _pct(done / total)
        else:
            percent = _pct(min(0.99, done / (40 * 1024 * 1024)))
        if percent != last[0]:
            last[0] = percent
            if total:
                emit("progress", percent=percent, message=f"{label} {done // 1024}KB / {total // 1024}KB")
            else:
                emit("progress", percent=percent, message=f"{label} {done // 1024}KB")

    return cb


def download_package(meta: dict, catalog_url: str, package_id: str):
    """按 metadata distributions 顺序尝试下载（含 fallback 与多线程），并校验 sha256/size。"""
    base = str(meta.get("_catalog_base") or _catalog_base(catalog_url)).rstrip("/")
    distributions = meta.get("distributions")
    if not isinstance(distributions, list) or not distributions:
        distributions = [{"type": "cloud", "url": meta.get("download_url") or ""}]
    default_sha = str(meta.get("sha256") or "").lower()
    default_size = int(meta.get("size") or 0)
    tmp_dir = Path(tempfile.gettempdir()) / "EasyClassPackageManager"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    errors = []
    _CURRENT_STAGE["base"] = 5
    _CURRENT_STAGE["span"] = 65
    for idx, dist in enumerate(distributions):
        if not isinstance(dist, dict):
            continue
        raw_url = str(dist.get("url") or meta.get("download_url") or "").strip()
        if not raw_url:
            continue
        if raw_url.startswith("http://") or raw_url.startswith("https://"):
            url_candidates = [("", raw_url)]
        else:
            bases = [base] + [b for b in cloud.ordered_bases() if b != base]
            url_candidates = [(b, _resolve_url(b, raw_url)) for b in bases]
        expected_sha = str(dist.get("sha256") or default_sha or "").lower()
        expected_size = int(dist.get("size") or default_size or 0)
        for c_idx, (cand_base, url) in enumerate(url_candidates):
            dest = tmp_dir / f"{package_id}-{int(time.time())}-{idx}-{c_idx}.zip"
            if idx > 0:
                emit("progress", percent=_pct(0.0), message=f"尝试备用分发源 #{idx + 1}（{dist.get('type') or 'http'}）…")
            elif c_idx > 0:
                emit("progress", percent=_pct(0.0), message="主云端下载失败，尝试备用云端…")
            try:
                _download_one(url, dest, dist, _make_progress_cb)
                actual_size = dest.stat().st_size
                if expected_size and actual_size != expected_size:
                    raise RuntimeError(f"包大小校验失败: {actual_size} != {expected_size}")
                if expected_sha:
                    actual_sha = _sha256_file(dest).lower()
                    if actual_sha != expected_sha:
                        raise RuntimeError("sha256 校验失败")
                if cand_base:
                    cloud.mark_success(cand_base)
                return dest
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{url}: {exc}")
                if cand_base and cloud.is_retryable(exc):
                    cloud.mark_failure(cand_base)
                try:
                    if dest.exists():
                        dest.unlink()
                except Exception:
                    pass
                emit("progress", percent=_pct(0.0), message=f"分发源失败：{exc}")
    raise RuntimeError("所有分发源均下载失败：" + ("；".join(errors[-3:]) if errors else "无可用分发源"))


def _extract_with_manifest_diff(zf: zipfile.ZipFile, staging: Path, target: Path):
    """按清单差分提取：只写入目标中不存在或 CRC 变化的文件。"""
    changed = 0
    total = 0
    infos = zf.infolist()
    for info in infos:
        name = info.filename
        if not _safe_member(name):
            continue
        norm = name.replace("\\", "/")
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm or norm.endswith("/"):
            (staging / norm).mkdir(parents=True, exist_ok=True)
            continue
        total += 1
        dest = staging / norm
        dest.parent.mkdir(parents=True, exist_ok=True)
        existing = target / norm
        same = False
        if existing.is_file():
            try:
                crc = 0
                with open(existing, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                        crc = zlib.crc32(chunk, crc)
                same = (crc & 0xFFFFFFFF) == (info.CRC & 0xFFFFFFFF)
            except Exception:
                same = False
        if not same:
            with zf.open(info, "r") as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            changed += 1
        elif existing.is_file():
            shutil.copy2(existing, dest)
    return changed, total


def _run_powershell(script: str) -> str:
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        capture_output=True,
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = proc.stdout.decode("utf-8", errors="replace").strip()
    err = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise RuntimeError(f"创建快捷方式失败: {err or out or proc.returncode}")
    return out


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def create_shortcut(target_exe: Path, working_dir: Path, icon_path: Path, name: str, description: str = ""):
    icon_loc = str(icon_path) + ",0"
    lines = [
        "$ws = New-Object -ComObject WScript.Shell",
        "$desktop = [Environment]::GetFolderPath('Desktop')",
        "$programs = [Environment]::GetFolderPath('Programs')",
        f"$name = {_ps_quote(name + '.lnk')}",
        f"$target = {_ps_quote(str(target_exe))}",
        f"$workdir = {_ps_quote(str(working_dir))}",
        f"$icon = {_ps_quote(icon_loc)}",
        f"$desc = {_ps_quote(description)}",
        "$lnk = $ws.CreateShortcut((Join-Path $desktop $name))",
        "$lnk.TargetPath = $target",
        "$lnk.WorkingDirectory = $workdir",
        "$lnk.IconLocation = $icon",
        "$lnk.Description = $desc",
        "$lnk.Save()",
        f"$groupDir = Join-Path $programs {_ps_quote(START_MENU_GROUP)}",
        "New-Item -ItemType Directory -Force -Path $groupDir | Out-Null",
        "$lnk2 = $ws.CreateShortcut((Join-Path $groupDir $name))",
        "$lnk2.TargetPath = $target",
        "$lnk2.WorkingDirectory = $workdir",
        "$lnk2.IconLocation = $icon",
        "$lnk2.Description = $desc",
        "$lnk2.Save()",
    ]
    _run_powershell("\n".join(lines))


def remove_shortcuts(name: str):
    lines = [
        "$desktop = [Environment]::GetFolderPath('Desktop')",
        "$programs = [Environment]::GetFolderPath('Programs')",
        f"$name = {_ps_quote(name + '.lnk')}",
        "$p1 = Join-Path $desktop $name",
        "if (Test-Path $p1) { Remove-Item -Force $p1 }",
        f"$groupDir = Join-Path $programs {_ps_quote(START_MENU_GROUP)}",
        "$p2 = Join-Path $groupDir $name",
        "if (Test-Path $p2) { Remove-Item -Force $p2 }",
        "if ((Test-Path $groupDir) -and (@(Get-ChildItem -Force $groupDir).Count -eq 0)) { Remove-Item -Force $groupDir }",
    ]
    _run_powershell("\n".join(lines))


def install(package_id: str, catalog_url: str, install_root: Path, zip_file: str = None):
    install_root.mkdir(parents=True, exist_ok=True)
    emit("progress", percent=2, message="正在连接云端 EasyCore…")
    if zip_file:
        meta = {"id": package_id, "version": "", "download_url": "", "sha256": ""}
    else:
        meta = resolve_package(catalog_url, package_id)
    emit("progress", percent=4, message="已找到应用，准备下载")

    zip_path = None
    try:
        if zip_file:
            zip_path = Path(zip_file)
        else:
            zip_path = download_package(meta, catalog_url, package_id)

        emit("progress", percent=72, message="正在校验安装包…")
        with zipfile.ZipFile(zip_path, "r") as zf:
            manifest = _validate_zip(zf, package_id)
            canonical_id = str(manifest["id"])
            target = install_root / canonical_id
            staging = install_root / f".staging-{canonical_id}-{os.getpid()}"
            backup = install_root / f".old-{canonical_id}-{os.getpid()}"
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            staging.mkdir(parents=True, exist_ok=True)
            emit("progress", percent=78, message="正在解压应用文件…")
            changed, total = _extract_with_manifest_diff(zf, staging, target)
            emit("progress", percent=90, message=f"文件已就绪（更新 {changed}/{total} 个文件）")

            if target.exists():
                if backup.exists():
                    shutil.rmtree(backup, ignore_errors=True)
                os.replace(target, backup)
            os.replace(staging, target)
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)

        entry_rel = str(manifest["entry"]).replace("\\", "/")
        target_exe = target / entry_rel
        if not target_exe.exists():
            raise RuntimeError(f"安装后未找到入口文件: {target_exe}")
        icon_rel = str(manifest.get("shortcut_icon") or manifest.get("icon") or "").replace("\\", "/")
        icon_path = target / icon_rel if icon_rel and (target / icon_rel).exists() else target_exe
        shortcut_name = str(manifest.get("shortcut_name") or manifest.get("name") or canonical_id)
        emit("progress", percent=94, message="正在创建桌面与开始菜单快捷方式…")
        create_shortcut(
            target_exe,
            target,
            icon_path,
            shortcut_name,
            str(manifest.get("description") or manifest.get("name") or ""),
        )
        emit("progress", percent=99, message="安装完成")
        result = {
            "package_id": canonical_id,
            "name": manifest.get("name") or canonical_id,
            "version": manifest.get("version") or "",
            "install_dir": str(target),
            "entry": str(target_exe),
            "shortcut_name": shortcut_name,
            "changed_files": changed,
            "total_files": total,
        }
        emit("done", **result)
        return result
    finally:
        if zip_path and not zip_file:
            try:
                zip_path.unlink(missing_ok=True)
            except Exception:
                pass


def uninstall(package_id: str, install_root: Path):
    target = install_root / package_id
    shortcut_name = package_id
    manifest_path = target / "ec-package.json"
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            shortcut_name = str(manifest.get("shortcut_name") or manifest.get("name") or package_id)
        except Exception:
            pass
    emit("progress", percent=30, message="正在移除快捷方式…")
    try:
        remove_shortcuts(shortcut_name)
    except Exception:
        pass
    emit("progress", percent=60, message="正在删除应用文件…")
    if target.exists():
        shutil.rmtree(target, ignore_errors=True)
    emit("done", package_id=package_id)
    return {"package_id": package_id}
