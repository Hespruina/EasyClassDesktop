"""EasyClassPackageManager：云端目录解析、分发源 fallback、多线程下载、安装与快捷方式管理。

安装包分发支持 metadata.json 中的 distributions 列表（按顺序 fallback）：
- cloud：云端包目录提供的下载地址（相对路径基于 cloud_base 解析，主备云端可同时作为上游）
- http/https：任意 HTTP(S) 外链
- webdav：WebDAV 文件地址（可选 username/password，使用 Basic Auth GET）
客户端内置最高优先级的 WebDAV 源（BUILTIN_WEBDAV_*，按 <base>/<package_id>/package.zip 访问），
始终排在 metadata distributions 之前，失败后回退到其它分发源。
下载流程：
1. 对每个上游分别探测可用性、分片能力与下载速度；
2. 若主备源均支持 Range，则同时将两个源作为上游分片并发下载，速度快的源自动承担更多分片；
3. 单源可用时使用 Range 多线程（4 线程）下载；不支持 Range 时回退单线程流式下载。
"""
import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.parse
import zipfile
import zlib
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

from easyclass_sdk import cloud

CLOUD_CONNECT_TIMEOUT = 5
CLOUD_READ_TIMEOUT = 15
CLOUD_REQUEST_TIMEOUT = (CLOUD_CONNECT_TIMEOUT, CLOUD_READ_TIMEOUT)
PROBE_CONNECT_TIMEOUT = 4
PROBE_READ_TIMEOUT = 8
PROBE_BYTES = 64 * 1024
DOWNLOAD_THREADS = 4
MULTI_THREAD_MIN_BYTES = 1024 * 1024  # 1MB 以上才启用多线程
MIN_CHUNK_BYTES = 128 * 1024
MAX_CHUNK_BYTES = 1024 * 1024
START_MENU_GROUP = "EasyClass课易"
# 内置 WebDAV 分发源（最高优先级）：<BUILTIN_WEBDAV_BASE>/<package_id>/package.zip
BUILTIN_WEBDAV_BASE = "https://drive.zhrhello.top/dav"
BUILTIN_WEBDAV_USERNAME = "EasyClassDownloads"
BUILTIN_WEBDAV_PASSWORD = "EasyClassDownloads"


def emit(event: str, **data):
    payload = {"event": event, "ts": time.time()}
    payload.update(data)
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def _shortcuts_disabled() -> bool:
    return os.environ.get("EASYCLASS_NO_SHORTCUTS") == "1" or os.environ.get("EASYCLASS_HUMAN_TEST") == "1"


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
    def _fetch_catalog(url: str, base: str):
        resp = requests.get(url, timeout=CLOUD_REQUEST_TIMEOUT, headers={"Accept": "application/json"})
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
        meta = dict(target)
        meta["_catalog_base"] = base.rstrip("/")
        return meta

    bases = cloud.bases()
    normalized_bases = [b.rstrip("/") for b in bases]
    catalog_base = _catalog_base(catalog_url).rstrip("/") if catalog_url else ""
    if catalog_base and catalog_base in normalized_bases:
        def _attempt(base):
            base_norm = base.rstrip("/")
            return _fetch_catalog(f"{base_norm}/api/packages", base_norm)
        meta, base = cloud.run_hedged(_attempt, hedge_delay=1.5)
        if base.rstrip("/") != normalized_bases[0]:
            emit("progress", percent=3, message=f"目录请求已切换到备用云端（{base.rstrip('/')}）")
        return meta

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
            meta = _fetch_catalog(url, base)
            cloud.mark_success(base)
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
    with requests.get(
        url, stream=True, timeout=CLOUD_REQUEST_TIMEOUT, auth=auth,
        headers={"Accept-Encoding": "identity"},
    ) as resp:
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
    lock = threading.Lock()
    last_emit = [0.0]

    def worker(idx, start, end):
        part = parts[idx]
        headers = {"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"}
        with requests.get(
            url, headers=headers, stream=True, timeout=CLOUD_REQUEST_TIMEOUT, auth=auth
        ) as resp:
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


def _label_for_base(base: str) -> str:
    bases = cloud.bases()
    if not bases:
        return "云源"
    base = str(base or "").rstrip("/")
    if base == bases[0].rstrip("/"):
        return "主源"
    if len(bases) > 1 and base == bases[1].rstrip("/"):
        return "备源"
    return "云源"


def _build_upstreams(meta: dict, catalog_url: str, raw_url: str, dist: dict = None):
    if raw_url.startswith("http://") or raw_url.startswith("https://"):
        dist_type = str((dist or {}).get("type") or "").strip().lower()
        label = "WebDAV" if dist_type == "webdav" else "分发源"
        return [{"base": "", "url": raw_url, "label": label}]
    base = str(meta.get("_catalog_base") or _catalog_base(catalog_url)).rstrip("/")
    bases = [b.rstrip("/") for b in cloud.bases()]
    if base in bases:
        ordered = list(bases)
    else:
        ordered = [base] + [b for b in bases if b != base]
    mode = os.environ.get("EASYCLASS_DOWNLOAD_SOURCE", "").strip().lower()
    if mode in ("primary", "main", "主源"):
        ordered = ordered[:1]
    elif mode in ("backup", "cf", "备源"):
        ordered = ordered[1:]
    elif mode.startswith("http://") or mode.startswith("https://"):
        target = mode.rstrip("/")
        ordered = [b for b in ordered if b.rstrip("/") == target]
    upstreams = []
    seen = set()
    for item in ordered:
        url = _resolve_url(item, raw_url)
        if url in seen:
            continue
        seen.add(url)
        upstreams.append({"base": item.rstrip("/"), "url": url, "label": _label_for_base(item)})
    if not upstreams:
        fallback_base = base or (bases[0] if bases else "")
        url = _resolve_url(fallback_base, raw_url)
        upstreams.append({"base": fallback_base, "url": url, "label": _label_for_base(fallback_base)})
    return upstreams


def _probe_upstream(upstream: dict, dist: dict) -> dict:
    url = upstream["url"]
    auth = _auth_for(dist)
    result = {
        "ok": False,
        "url": url,
        "base": upstream.get("base") or "",
        "label": upstream.get("label") or "源",
        "status": 0,
        "total": 0,
        "range": False,
        "bytes": 0,
        "elapsed": 0.0,
        "speed": 0.0,
        "error": None,
    }
    started = time.time()
    try:
        headers = {"Range": f"bytes=0-{PROBE_BYTES - 1}", "Accept-Encoding": "identity"}
        with requests.get(
            url, headers=headers, stream=True, auth=auth,
            timeout=(PROBE_CONNECT_TIMEOUT, PROBE_READ_TIMEOUT),
        ) as resp:
            status = resp.status_code
            if status not in (200, 206):
                raise RuntimeError(f"HTTP {status}")
            total = 0
            range_ok = False
            content_range = str(resp.headers.get("Content-Range") or "")
            if "/" in content_range:
                try:
                    total = int(content_range.rsplit("/", 1)[1])
                    range_ok = status == 206 and total > 0
                except Exception:
                    total = 0
            if status == 200:
                try:
                    total = int(resp.headers.get("Content-Length") or 0)
                except Exception:
                    total = 0
            read_bytes = 0
            for chunk in resp.iter_content(chunk_size=16 * 1024):
                if not chunk:
                    continue
                read_bytes += len(chunk)
                if read_bytes >= PROBE_BYTES:
                    break
            elapsed = max(time.time() - started, 0.001)
            result.update(
                ok=True,
                status=status,
                total=int(total or 0),
                range=bool(range_ok),
                bytes=read_bytes,
                elapsed=elapsed,
                speed=(read_bytes / elapsed) if read_bytes > 0 else 0.0,
            )
    except Exception as exc:  # noqa: BLE001
        result.update(error=str(exc), elapsed=time.time() - started)
    return result


def _probe_upstreams(upstreams, dist: dict):
    if not upstreams:
        return []
    emit("progress", percent=_pct(0.005), message=f"正在分别测试 {len(upstreams)} 个下载源…")

    def _one(up):
        return _probe_upstream(up, dist)

    if len(upstreams) == 1:
        results = [_one(upstreams[0])]
    else:
        with ThreadPoolExecutor(max_workers=len(upstreams)) as pool:
            futures = [pool.submit(_one, up) for up in upstreams]
            results = [f.result() for f in futures]
    for r in results:
        host = urllib.parse.urlsplit(r["url"]).hostname or r["url"]
        if r["ok"]:
            speed_kb = float(r.get("speed") or 0.0) / 1024.0
            range_text = "支持分片" if r.get("range") else "不支持分片"
            emit(
                "progress",
                percent=_pct(0.01),
                message=f"源测试：{r['label']}（{host}）可用，约 {speed_kb:.1f}KB/s，{range_text}",
            )
        else:
            emit(
                "progress",
                percent=_pct(0.01),
                message=f"源测试：{r['label']}（{host}）失败：{r.get('error') or '未知错误'}",
            )
    return results


def _update_cloud_state_from_probes(results):
    bases = [b.rstrip("/") for b in cloud.bases()]
    if not bases:
        return
    by_base = {}
    for r in results:
        base = str(r.get("base") or "").rstrip("/")
        if base:
            by_base[base] = r
    primary = bases[0]
    primary_res = by_base.get(primary)
    backup_res = None
    for base in bases[1:]:
        item = by_base.get(base)
        if item and item.get("ok"):
            backup_res = item
            break
    for base, item in by_base.items():
        if not item.get("ok"):
            cloud.mark_failure(base)
    if primary_res and primary_res.get("ok"):
        p_speed = float(primary_res.get("speed") or 0.0)
        b_speed = float(backup_res.get("speed") or 0.0) if backup_res else 0.0
        if len(bases) > 1 and backup_res and p_speed > 0 and b_speed > 0 and p_speed < b_speed * cloud.SLOW_FAILOVER_RATIO:
            cloud.mark_slow(primary)
            emit(
                "progress",
                percent=_pct(0.015),
                message=(
                    f"主源下载测试速度仅 {p_speed / 1024:.1f}KB/s，"
                    f"备源 {b_speed / 1024:.1f}KB/s，已切换备用云端…"
                ),
            )
        else:
            cloud.mark_success(primary)
    elif backup_res:
        if primary in by_base:
            cloud.mark_failure(primary)
        cloud.mark_success(backup_res["base"])
    else:
        ok_items = [r for r in results if r.get("ok") and r.get("base")]
        if ok_items:
            fastest = max(ok_items, key=lambda x: float(x.get("speed") or 0.0))
            cloud.mark_success(fastest["base"])


def _chunk_size_for(total: int) -> int:
    if total <= 0:
        return MIN_CHUNK_BYTES
    return max(MIN_CHUNK_BYTES, min(MAX_CHUNK_BYTES, total // 128 or MIN_CHUNK_BYTES))


def _download_multi_sources(upstreams, dest: Path, dist: dict, total: int, progress_cb):
    """主备多源同时作为上游：分片队列由各源工作线程共享，速度快的源自动领取更多分片。"""
    work_dir = dest.with_name(dest.name + ".chunks")
    if work_dir.exists():
        shutil.rmtree(work_dir, ignore_errors=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    chunk_size = _chunk_size_for(total)
    ranges = []
    pos = 0
    idx = 0
    while pos < total:
        end = min(total - 1, pos + chunk_size - 1)
        ranges.append((idx, pos, end))
        pos = end + 1
        idx += 1
    chunks = deque(ranges)
    q_lock = threading.Lock()
    state_lock = threading.Lock()
    active_bytes = {}
    retry_counts = {}
    fatal_errors = []
    stop_event = threading.Event()
    last_emit = [0.0]
    max_speed = max((float(u.get("speed") or 0.0) for u in upstreams), default=0.0)
    worker_plan = []
    for uid, upstream in enumerate(upstreams):
        if len(upstreams) == 1:
            count = DOWNLOAD_THREADS
        else:
            spd = float(upstream.get("speed") or 0.0)
            count = DOWNLOAD_THREADS if (max_speed <= 0 or spd >= max_speed * 0.3) else 1
        for _ in range(max(1, count)):
            worker_plan.append((uid, upstream))
    auth = _auth_for(dist)

    def report():
        with state_lock:
            done = sum(active_bytes.values())
        now = time.time()
        if now - last_emit[0] > 0.15:
            last_emit[0] = now
            progress_cb(min(done, total), total)

    def worker(uid, upstream):
        session = requests.Session()
        try:
            while not stop_event.is_set():
                with q_lock:
                    if not chunks:
                        return
                    chunk_idx, start, end = chunks.popleft()
                part_path = work_dir / f"{chunk_idx:06d}.part"
                expected_len = end - start + 1
                try:
                    headers = {
                        "Range": f"bytes={start}-{end}",
                        "Accept-Encoding": "identity",
                    }
                    written = 0
                    with session.get(
                        upstream["url"],
                        headers=headers,
                        stream=True,
                        timeout=CLOUD_REQUEST_TIMEOUT,
                        auth=auth,
                    ) as resp:
                        if resp.status_code != 206:
                            raise RuntimeError(f"服务器未返回 206（实际 {resp.status_code}）")
                        with open(part_path, "wb") as fh:
                            for data in resp.iter_content(chunk_size=64 * 1024):
                                if not data:
                                    continue
                                fh.write(data)
                                written += len(data)
                                with state_lock:
                                    active_bytes[chunk_idx] = written
                                report()
                                if stop_event.is_set():
                                    raise RuntimeError("下载已中止")
                    if written != expected_len:
                        raise RuntimeError(f"分片大小不符: {written} != {expected_len}")
                    with state_lock:
                        active_bytes[chunk_idx] = expected_len
                    report()
                except Exception as exc:  # noqa: BLE001
                    try:
                        part_path.unlink(missing_ok=True)
                    except Exception:
                        pass
                    with state_lock:
                        active_bytes[chunk_idx] = 0
                        attempts = retry_counts.get(chunk_idx, 0) + 1
                        retry_counts[chunk_idx] = attempts
                    if attempts >= 3:
                        with state_lock:
                            fatal_errors.append(f"{upstream['label']}: {exc}")
                        stop_event.set()
                        return
                    with q_lock:
                        chunks.appendleft((chunk_idx, start, end))
                    if len(upstreams) > 1:
                        emit(
                            "progress",
                            percent=_pct(0.02),
                            message=f"源 {upstream['label']} 分片下载失败（{exc}），改由其他源继续…",
                        )
                        return
                    emit("progress", percent=_pct(0.02), message=f"分片下载重试中（{exc}）…")
        finally:
            try:
                session.close()
            except Exception:
                pass

    try:
        with ThreadPoolExecutor(max_workers=len(worker_plan)) as pool:
            futures = [pool.submit(worker, uid, up) for uid, up in worker_plan]
            for fut in futures:
                fut.result()
        with state_lock:
            if fatal_errors:
                raise RuntimeError("；".join(fatal_errors[:3]))
        missing = []
        for chunk_idx, start, end in ranges:
            part_path = work_dir / f"{chunk_idx:06d}.part"
            expected_len = end - start + 1
            if not part_path.is_file() or part_path.stat().st_size != expected_len:
                missing.append(chunk_idx)
        if missing:
            raise RuntimeError(f"分片不完整（{len(missing)}/{len(ranges)}）")
        with open(dest, "wb") as out:
            for chunk_idx, _start, _end in ranges:
                with open(work_dir / f"{chunk_idx:06d}.part", "rb") as src:
                    shutil.copyfileobj(src, out, 1024 * 1024)
        progress_cb(total, total)
        return dest
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _verify_download(dest: Path, expected_size: int, expected_sha: str):
    actual_size = dest.stat().st_size
    if expected_size and actual_size != expected_size:
        raise RuntimeError(f"包大小校验失败: {actual_size} != {expected_size}")
    if expected_sha:
        actual_sha = _sha256_file(dest).lower()
        if actual_sha != expected_sha:
            raise RuntimeError("sha256 校验失败")


def _builtin_webdav_distribution(meta: dict, package_id: str):
    base = BUILTIN_WEBDAV_BASE.rstrip("/")
    pkg_id = str(meta.get("id") or package_id or "").strip()
    if not base or not pkg_id:
        return None
    return {
        "type": "webdav",
        "url": f"{base}/{urllib.parse.quote(pkg_id, safe='')}/package.zip",
        "username": BUILTIN_WEBDAV_USERNAME,
        "password": BUILTIN_WEBDAV_PASSWORD,
    }


def _resolve_distributions(meta: dict, package_id: str) -> list:
    """返回按尝试顺序排列的分发源列表：内置 WebDAV 源始终最高优先级。"""
    distributions = meta.get("distributions")
    if not isinstance(distributions, list) or not distributions:
        distributions = [{"type": "cloud", "url": meta.get("download_url") or ""}]
    distributions = [d for d in distributions if isinstance(d, dict)]
    builtin = _builtin_webdav_distribution(meta, package_id)
    if not builtin:
        return distributions
    builtin_url = builtin["url"].rstrip("/")
    rest = [
        d for d in distributions
        if str(d.get("url") or "").strip().rstrip("/") != builtin_url
    ]
    return [builtin] + rest


def test_download_sources(package_id: str, catalog_url: str = ""):
    """分别测试每个下载源的可用性、分片支持与速度，返回探测结果列表。"""
    meta = resolve_package(catalog_url, package_id)
    distributions = _resolve_distributions(meta, package_id)
    all_results = []
    for idx, dist in enumerate(distributions):
        raw_url = str(dist.get("url") or meta.get("download_url") or "").strip()
        if not raw_url:
            continue
        upstreams = _build_upstreams(meta, catalog_url, raw_url, dist)
        results = _probe_upstreams(upstreams, dist)
        for item in results:
            host = urllib.parse.urlsplit(item["url"]).hostname or ""
            emit(
                "source_test",
                package_id=package_id,
                distribution=idx,
                source=item.get("label") or "",
                base=item.get("base") or "",
                host=host,
                ok=bool(item.get("ok")),
                speed_kbps=round(float(item.get("speed") or 0.0) / 1024.0, 1),
                range_supported=bool(item.get("range")),
                total=int(item.get("total") or 0),
                elapsed_seconds=round(float(item.get("elapsed") or 0.0), 3),
                error=item.get("error"),
            )
        all_results.extend(results)
    return all_results


def download_package(meta: dict, catalog_url: str, package_id: str):
    """按分发源顺序尝试下载（内置 WebDAV 最高优先级，其后为 metadata distributions），并校验 sha256/size。"""
    distributions = _resolve_distributions(meta, package_id)
    default_sha = str(meta.get("sha256") or "").lower()
    default_size = int(meta.get("size") or 0)
    tmp_dir = Path(tempfile.gettempdir()) / "EasyClassPackageManager"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    errors = []
    _CURRENT_STAGE["base"] = 5
    _CURRENT_STAGE["span"] = 65
    for idx, dist in enumerate(distributions):
        raw_url = str(dist.get("url") or meta.get("download_url") or "").strip()
        if not raw_url:
            continue
        upstreams = _build_upstreams(meta, catalog_url, raw_url, dist)
        if not upstreams:
            continue
        expected_sha = str(dist.get("sha256") or default_sha or "").lower()
        expected_size = int(dist.get("size") or default_size or 0)
        dest = tmp_dir / f"{package_id}-{int(time.time())}-{idx}.zip"
        try:
            if idx > 0:
                emit(
                    "progress",
                    percent=_pct(0.0),
                    message=f"尝试备用分发源 #{idx + 1}（{dist.get('type') or 'http'}）…",
                )
            results = _probe_upstreams(upstreams, dist)
            _update_cloud_state_from_probes(results)
            ok_results = [r for r in results if r.get("ok")]
            if not ok_results:
                reasons = "；".join(
                    f"{r['label']}: {r.get('error') or '不可用'}" for r in results
                )
                raise RuntimeError("所有下载源测试失败" + (f"：{reasons}" if reasons else ""))

            total = 0
            for item in ok_results:
                if int(item.get("total") or 0) > 0:
                    total = int(item["total"])
                    break
            if total <= 0 and expected_size > 0:
                total = expected_size

            range_upstreams = [
                item for item in ok_results
                if item.get("range") and int(item.get("total") or total or 0) > 0
            ]
            if len(range_upstreams) >= 2 and total >= MULTI_THREAD_MIN_BYTES:
                labels = "+".join(item["label"] for item in range_upstreams)
                emit(
                    "progress",
                    percent=_pct(0.02),
                    message=f"正在使用 {labels} 同时作为上游下载（多源多线程）…",
                )
                try:
                    _download_multi_sources(
                        range_upstreams, dest, dist, total, _make_progress_cb("正在多源下载中")
                    )
                    _verify_download(dest, expected_size, expected_sha)
                    return dest
                except Exception as exc:  # noqa: BLE001
                    emit("progress", percent=_pct(0.0), message=f"多源并行下载失败（{exc}），回退单源下载…")
                    try:
                        dest.unlink(missing_ok=True)
                    except Exception:
                        pass

            single_errors = []
            ranked = sorted(ok_results, key=lambda x: float(x.get("speed") or 0.0), reverse=True)
            for item in ranked:
                url = item["url"]
                up_total = int(item.get("total") or total or 0)
                try:
                    if item.get("range") and up_total >= MULTI_THREAD_MIN_BYTES:
                        emit(
                            "progress",
                            percent=_pct(0.02),
                            message=f"正在从{item['label']}多线程下载（{DOWNLOAD_THREADS} 线程）…",
                        )
                        _download_multi(
                            url, dest, _auth_for(dist), up_total,
                            _make_progress_cb(f"正在从{item['label']}下载中"),
                        )
                    else:
                        emit(
                            "progress",
                            percent=_pct(0.02),
                            message=f"正在从{item['label']}下载安装包…",
                        )
                        _download_single(
                            url, dest, _auth_for(dist),
                            _make_progress_cb(f"正在从{item['label']}下载中"),
                        )
                    _verify_download(dest, expected_size, expected_sha)
                    return dest
                except Exception as exc:  # noqa: BLE001
                    single_errors.append(f"{item['label']}({url}): {exc}")
                    try:
                        dest.unlink(missing_ok=True)
                    except Exception:
                        pass
                    emit("progress", percent=_pct(0.0), message=f"源 {item['label']} 下载失败：{exc}")
            raise RuntimeError("；".join(single_errors[-3:]) if single_errors else "无可用下载源")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"分发源#{idx + 1}: {exc}")
            try:
                dest.unlink(missing_ok=True)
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
    if _shortcuts_disabled():
        return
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
    if _shortcuts_disabled():
        return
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
        if _shortcuts_disabled():
            emit("progress", percent=94, message="测试模式：已忽略桌面与开始菜单快捷方式创建")
        else:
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
    if _shortcuts_disabled():
        emit("progress", percent=30, message="测试模式：已忽略桌面与开始菜单快捷方式移除")
    else:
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
