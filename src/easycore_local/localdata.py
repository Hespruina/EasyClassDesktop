"""本地数据核（localdata_core）进程管理、HTTP 转发与本地名单适配。

本地数据核（src/localdata_core）是桌面端自研的独立本地数据服务，在独立进程里以
单用户模式运行；本模块负责按需拉起它、健康检查、HTTP 请求转发，
并把旧的 easycore_local 本地名单接口适配到本地数据核的 /api/lists。
"""
import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from easyclass_sdk import paths, process
from easycore_local import local_lists as local_lists_store

log = logging.getLogger("easycore_local.localdata")

_LOCAL_CONFIG_TEXT = """\
# 桌面端本地数据核配置（自动生成，勿手工修改）
app:
  secret_key: easyclass-desktop-local-data
sso: {}
security:
  allowed_origins: []
  cookie_secure: false
  cookie_httponly: true
  cookie_samesite: Lax
ratelimit:
  enabled: false
limits:
  max_lists_per_user: 500
  max_items_per_list: 1000
  min_name_length: 1
  max_name_length: 20
textcounter:
  cache:
    enabled: true
"""

_ensure_lock = threading.RLock()


def data_dir() -> Path:
    p = paths.app_data_dir() / "local_data"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _config_file() -> Path:
    cfg = data_dir() / "config.yml"
    if not cfg.exists():
        cfg.write_text(_LOCAL_CONFIG_TEXT, encoding="utf-8")
    return cfg


def _models_dir():
    root = Path(__file__).resolve().parents[2]
    candidates = []
    if paths.is_compiled():
        exe_dir = Path(sys.executable).resolve().parent
        candidates.extend([exe_dir / "models", exe_dir.parent / "EasyCore" / "models"])
    candidates.extend([
        root.parent / "EasyCore" / "models",
        root / "EasyCore" / "models",
    ])
    env_dir = os.environ.get("EASYCORE_MODELS_DIR")
    if env_dir:
        candidates.insert(0, Path(env_dir))
    for cand in candidates:
        try:
            if (cand / "textcounter").is_dir():
                return cand
        except Exception:
            continue
    return None


def _spawn_env() -> dict:
    env = paths.source_env()
    ddir = data_dir()
    root = Path(__file__).resolve().parents[2]
    upstream = root.parent / "EasyCore"
    env.update({
        "EASYCORE_LOCAL_MODE": "1",
        "EASYCORE_DATA_DIR": str(ddir),
        "EASYCORE_CONFIG": str(_config_file()),
        "EASYCORE_CONFIG_DIR": str(ddir),
        "EASYCORE_PUBLIC_DIR": str(ddir / "public"),
        "EASYCORE_PACKAGES_DIR": str(ddir / "packages"),
        "EASYCORE_LEGACY_DIR": str(ddir),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    })
    if upstream.is_dir():
        env["EASYCORE_UPSTREAM_DIR"] = str(upstream)
    models = _models_dir()
    if models is not None:
        env["EASYCORE_MODELS_DIR"] = str(models)
    return env


def _healthy(info: dict, timeout: float = 1.0) -> bool:
    try:
        port = int(info.get("port") or 0)
        if port <= 0:
            return False
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/health", headers={"Accept": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return isinstance(data, dict) and bool(data.get("ok") or data.get("status") == "ok")
    except Exception:
        return False


def _ensure_process(timeout: float = 30.0) -> dict:
    with _ensure_lock:
        info = paths.read_runtime("localdata")
        if info and _healthy(info):
            return info
        stale_pid = int(info.get("pid") or 0) if info else 0
        if stale_pid > 0 and process.pid_alive(stale_pid):
            try:
                process.kill_pid(stale_pid)
            except Exception:
                pass
        try:
            paths.runtime_file("localdata").unlink(missing_ok=True)
        except Exception:
            pass

        base_cmd, cwd = paths.service_command("localdata")
        port = process.allocate_free_port()
        cmd = [
            *base_cmd,
            "--port", str(port),
            "--data-dir", str(data_dir()),
            "--config-dir", str(data_dir()),
        ]
        models = _models_dir()
        if models is not None:
            cmd += ["--models-dir", str(models)]
        log.info("启动本地数据核: %s", " ".join(str(c) for c in cmd))
        process.spawn_detached_command(
            cmd, cwd=cwd, env=_spawn_env(), log_name="EasyCore-localdata"
        )
        deadline = time.time() + max(1.0, float(timeout))
        while time.time() < deadline:
            info = paths.read_runtime("localdata")
            if info and _healthy(info):
                log.info("本地数据核已就绪：PID=%s 端口=%s", info.get("pid"), info.get("port"))
                return info
            time.sleep(0.2)
        raise TimeoutError("本地数据核启动超时")


def ensure(state=None) -> dict:
    info = _ensure_process()
    if state is not None:
        try:
            _migrate_legacy_local_lists(state, int(info["port"]))
        except Exception:
            log.exception("迁移旧本地名单失败")
    return info


def stop() -> None:
    try:
        info = paths.read_runtime("localdata")
        if info and int(info.get("pid") or 0) > 0:
            process.kill_pid(int(info["pid"]))
        paths.runtime_file("localdata").unlink(missing_ok=True)
    except Exception:
        pass


# ==================== HTTP 请求辅助 ====================

def _http_json(port: int, method: str, path: str, payload=None, timeout: float = 60.0):
    url = f"http://127.0.0.1:{int(port)}{path}"
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        parsed = {"success": False, "error": raw.decode("utf-8", "replace")[:300]}
    return status, parsed if isinstance(parsed, dict) else {"data": parsed}


def forward(method: str, subpath: str, query: str = "", headers=None, body: bytes = b"",
            timeout: float = 180.0) -> dict:
    """把请求转发给本地数据核（用于桌面应用壳的 /local-api/* 代理）。"""
    info = ensure()
    url = info["url"] + subpath
    if query:
        url += "?" + query
    req_headers = {"Accept": "application/json"}
    content_type = (headers or {}).get("Content-Type")
    if content_type:
        req_headers["Content-Type"] = content_type
    method = method.upper()
    data = body if method not in ("GET", "HEAD") else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
            out_headers = {}
            ct = resp.headers.get("Content-Type")
            if ct:
                out_headers["Content-Type"] = ct
            loc = resp.headers.get("Location")
            if loc:
                out_headers["Location"] = loc
        return {"status": int(status), "headers": out_headers, "body": raw}
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        out_headers = {}
        ct = exc.headers.get("Content-Type")
        if ct:
            out_headers["Content-Type"] = ct
        loc = exc.headers.get("Location")
        if loc:
            out_headers["Location"] = loc
        return {"status": int(exc.code), "headers": out_headers, "body": raw}
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"本地数据核请求失败: {exc}") from exc


# ==================== 本地名单适配（/api/local-lists -> 本地数据核 /api/lists） ====================

ACTIVE_KEY = "active_local_list_id"


def _active_id(state):
    raw = state.get_setting(ACTIVE_KEY)
    try:
        return int(raw) if raw else None
    except Exception:
        return None


def _set_active_id(state, list_id):
    if list_id is None:
        state.delete_setting(ACTIVE_KEY)
    else:
        state.set_setting(ACTIVE_KEY, str(int(list_id)))


def _list_detail(port: int, list_id: int, active_id):
    status, data = _http_json(port, "GET", f"/api/lists/{int(list_id)}")
    if status != 200 or not isinstance(data.get("list"), dict):
        return None
    row = data["list"]
    items = data.get("items") or []
    names = []
    genders = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = it.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        names.append(name.strip())
        gender = it.get("gender")
        genders.append(gender if gender in ("male", "female") else None)
    return {
        "id": int(row["id"]),
        "name": row.get("name") or "",
        "names": names,
        "genders": genders,
        "count": len(names),
        "created_at": row.get("created_at") or "",
        "updated_at": row.get("updated_at") or "",
        "active": active_id is not None and int(active_id) == int(row["id"]),
    }


def _replace_items(port: int, list_id: int, names, genders):
    cleaned_names = local_lists_store.normalize_names(names)
    cleaned_genders = local_lists_store.normalize_genders(genders, len(cleaned_names))
    items = [
        {"name": n, "gender": g}
        for n, g in zip(cleaned_names, cleaned_genders)
    ]
    status, data = _http_json(port, "POST", f"/api/lists/{int(list_id)}/items", {"items": items})
    if status not in (200, 201):
        raise ValueError(data.get("error") or "保存名单内容失败")


def _list_name_exists(port: int, name: str, exclude_id=None):
    target = str(name or "").strip().lower()
    status, data = _http_json(port, "GET", "/api/lists")
    if status != 200:
        return False
    for row in data.get("lists") or []:
        if not isinstance(row, dict):
            continue
        row_id = row.get("id")
        if exclude_id is not None and row_id is not None and int(row_id) == int(exclude_id):
            continue
        if str(row.get("name") or "").strip().lower() == target:
            return True
    return False


def local_lists_index(state):
    info = ensure(state)
    port = int(info["port"])
    active_id = _active_id(state)
    status, data = _http_json(port, "GET", "/api/lists")
    if status != 200:
        raise ValueError(data.get("error") or "读取本地名单失败")
    lists = []
    for row in data.get("lists") or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("name") or "").startswith("__virtual__"):
            continue
        list_id = row.get("id")
        if list_id is None:
            continue
        lists.append({
            "id": int(list_id),
            "name": row.get("name") or "",
            "count": int(row.get("item_count") or 0),
            "created_at": row.get("created_at") or "",
            "updated_at": row.get("updated_at") or "",
            "active": active_id is not None and int(active_id) == int(list_id),
        })
    lists.sort(key=lambda x: (x["updated_at"], x["id"]), reverse=True)
    return lists


def get_local_list(state, list_id, require_active=True):
    info = ensure(state)
    port = int(info["port"])
    active_id = _active_id(state) if require_active else None
    return _list_detail(port, int(list_id), active_id)


def get_active_local_list(state):
    active_id = _active_id(state)
    if active_id is None:
        return None
    return get_local_list(state, active_id, require_active=True)


def create_local_list(state, name, names=None, genders=None):
    port = int(ensure(state)["port"])
    clean_name = local_lists_store._clean_list_name(name)
    if _list_name_exists(port, clean_name):
        raise ValueError("已存在同名名单")
    status, data = _http_json(port, "POST", "/api/lists", {"name": clean_name})
    if status not in (200, 201) or not isinstance(data.get("list"), dict):
        raise ValueError(data.get("error") or "创建名单失败")
    list_id = int(data["list"]["id"])
    try:
        _replace_items(port, list_id, names, genders)
    except Exception:
        try:
            _http_json(port, "DELETE", f"/api/lists/{list_id}")
        except Exception:
            pass
        raise
    return _list_detail(port, list_id, _active_id(state))


def update_local_list(state, list_id, name=None, names=None, genders=None):
    port = int(ensure(state)["port"])
    active_id = _active_id(state)
    existing = _list_detail(port, int(list_id), active_id)
    if existing is None:
        return None
    if name is not None:
        clean_name = local_lists_store._clean_list_name(name)
        if clean_name != existing["name"]:
            if _list_name_exists(port, clean_name, exclude_id=list_id):
                raise ValueError("已存在同名名单")
            status, data = _http_json(port, "PUT", f"/api/lists/{int(list_id)}", {"name": clean_name})
            if status != 200:
                raise ValueError(data.get("error") or "更新名单名称失败")
    if names is not None:
        _replace_items(port, int(list_id), names, genders)
    return _list_detail(port, int(list_id), _active_id(state))


def delete_local_list(state, list_id):
    port = int(ensure(state)["port"])
    status, _data = _http_json(port, "DELETE", f"/api/lists/{int(list_id)}")
    return status in (200, 204)


def delete_local_lists(state, ids):
    removed = 0
    for list_id in ids or []:
        try:
            int_id = int(list_id)
        except Exception:
            continue
        if delete_local_list(state, int_id):
            removed += 1
            if _active_id(state) == int_id:
                _set_active_id(state, None)
    return removed


def use_local_list(state, list_id):
    detail = get_local_list(state, int(list_id), require_active=True)
    if detail is None:
        return None
    _set_active_id(state, int(list_id))
    detail["active"] = True
    return detail


def _migrate_legacy_local_lists(state, port: int):
    marker = "local_lists_migrated_v1"
    if state.get_setting(marker) == "1":
        return
    rows = []
    try:
        with state._connect() as conn:
            try:
                rows = conn.execute(
                    "SELECT id, name, names_json, genders_json FROM local_lists ORDER BY id"
                ).fetchall()
            except Exception:
                rows = []
    except Exception:
        rows = []
    old_active = _active_id(state)
    id_map = {}
    for row in rows:
        try:
            old_id = int(row["id"])
            name = str(row["name"] or "").strip() or f"本地名单{old_id}"
            names = json.loads(row["names_json"] or "[]")
            genders = json.loads(row["genders_json"] or "[]")
        except Exception:
            continue
        target_name = name
        if _list_name_exists(port, target_name):
            target_name = f"{name}（本地）"
        status, data = _http_json(port, "POST", "/api/lists", {"name": target_name})
        if status not in (200, 201) or not isinstance(data.get("list"), dict):
            log.warning("迁移本地名单失败: %s (%s)", name, data)
            continue
        new_id = int(data["list"]["id"])
        try:
            _replace_items(port, new_id, names, genders)
        except Exception:
            log.exception("迁移本地名单内容失败: %s", name)
            try:
                _http_json(port, "DELETE", f"/api/lists/{new_id}")
            except Exception:
                pass
            continue
        id_map[old_id] = new_id
    if old_active is not None:
        if old_active in id_map:
            _set_active_id(state, id_map[old_active])
        else:
            _set_active_id(state, None)
    state.set_setting(marker, "1")
    if id_map:
        log.info("已迁移 %d 份旧本地名单到本地数据核", len(id_map))
