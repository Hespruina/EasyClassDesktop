"""易点名（Randamer）应用后端服务。

作为按应用独立的常驻后端进程由 Launcher 拉起，通过本地 TCP JSON-Lines IPC 提供：
- shortcuts.list：快捷操作元数据与参数 schema
- rosters.list：本地 / 云端名单列表
- shortcut.execute：执行“立即随机点名”（保护池按按钮实例持久化，抽选同时随机前缀）

数据访问统一经本地 EasyCore：本地名单 /api/local-lists*，云端经 /api/cloud/forward，
前缀经 /api/local-prefixes/broadcast（云端→缓存→内置兜底由后端最终兜底）。
"""
import base64
import json
import logging
import os
import secrets
import signal
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from easyclass_sdk import easycore, ipc, log as log_mod, paths, process

log = logging.getLogger("randamer_backend")

APP_ID = "Randamer"
RUNTIME_NAME = "backend_randamer"
BUILTIN_PREFIXES = [
    "请 {name} 同学回答",
    "{name} 同学，请你来回答这个问题",
    "幸运之星：{name}",
]

SHORTCUTS = [
    {
        "id": "random_pick",
        "name": "立即随机点名",
        "description": "从选定名单中随机抽取一名学生并在屏幕中央展示名字",
        "icon": None,
        "params_schema": [
            {
                "key": "source",
                "type": "enum",
                "label": "名单来源",
                "required": True,
                "default": "local",
                "options": [
                    {"value": "local", "label": "本地名单"},
                    {"value": "cloud", "label": "云名单"},
                ],
            },
            {
                "key": "list_id",
                "type": "roster",
                "label": "点名名单",
                "required": True,
                "sourceKey": "source",
            },
            {
                "key": "protection_pool_size",
                "type": "integer",
                "label": "保护池大小",
                "required": True,
                "min": 0,
                "default": 5,
                "max_from": "list_count",
                "hint": "0 表示不启用保护；范围 0 ~ 名单人数",
            },
        ],
    }
]


def _now() -> float:
    return time.time()


def _state_path():
    folder = paths.app_data_dir() / "randamer_backend"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "state.json"


def _local_request(method: str, path: str, timeout: float = 20.0):
    """请求本地 EasyCore，返回 (status, data)。"""
    easycore.ensure()
    base = easycore.base_url()
    req = urllib.request.Request(
        base + path,
        headers={"Accept": "application/json"},
        method=method.upper(),
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
    try:
        data = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        data = {}
    return int(status), data if isinstance(data, dict) else {}


def _cloud_forward(method: str, subpath: str, query: str = "", timeout: float = 35.0):
    """经本地 EasyCore /api/cloud/forward 请求云端，返回 (status, data)。

    外层失败时抛出 RuntimeError（携带中文原因）；超时抛出 TimeoutError。
    """
    easycore.ensure()
    # 兼容调用方传入 "/api/xxx" 或 "xxx"，统一规范为单个 "/api/" 前缀
    api_path = "/" + str(subpath or "").lstrip("/")
    if not api_path.startswith("/api/"):
        api_path = "/api" + api_path
    payload = {
        "method": method.upper(),
        "path": api_path,
        "query": query or "",
        "headers": {},
        "body_b64": "",
        "timeout": float(timeout),
    }
    url = easycore.base_url() + "/api/cloud/forward"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    call_timeout = float(timeout) + 10.0
    try:
        with urllib.request.urlopen(req, timeout=call_timeout) as resp:
            outer_raw = resp.read()
            outer_status = resp.status
    except urllib.error.HTTPError as exc:
        outer_raw = exc.read()
        outer_status = exc.code
        try:
            outer = json.loads(outer_raw.decode("utf-8"))
        except Exception:
            outer = None
        if isinstance(outer, dict) and outer.get("error"):
            err = str(outer.get("error"))
            if "超时" in err:
                raise TimeoutError(err)
            raise RuntimeError(err)
        if outer_status == 504:
            raise TimeoutError("云端请求超时")
        raise RuntimeError(f"云端请求失败（HTTP {outer_status}）")
    try:
        outer = json.loads(outer_raw.decode("utf-8"))
    except Exception as exc:
        raise RuntimeError(f"本地 EasyCore 返回格式异常: {exc}")
    if not isinstance(outer, dict) or not outer.get("success"):
        err = (outer or {}).get("error") if isinstance(outer, dict) else None
        err = str(err or "云端请求失败")
        if "超时" in err:
            raise TimeoutError(err)
        raise RuntimeError(err)
    status = int(outer.get("status") or 502)
    try:
        raw_body = base64.b64decode(outer.get("body_b64") or "")
    except Exception:
        raw_body = b""
    data = {}
    if raw_body:
        try:
            parsed = json.loads(raw_body.decode("utf-8"))
            if isinstance(parsed, dict):
                data = parsed
        except Exception:
            data = {}
    return status, data


class RandamerBackend:
    def __init__(self):
        self._lock = threading.RLock()
        self._state_path = _state_path()

    # ---------- 状态文件 ----------
    def _load_state(self):
        data = paths.read_json(self._state_path, None)
        if not isinstance(data, dict):
            return {"schema": 1, "pools": {}}
        pools = data.get("pools")
        if not isinstance(pools, dict):
            pools = {}
        return {"schema": 1, "pools": pools}

    def _save_state(self, state):
        try:
            paths.write_json_atomic(self._state_path, state)
        except Exception:
            log.exception("写入保护池状态失败")

    # ---------- 名册 ----------
    def _fetch_local_names(self, list_id):
        """返回 (names, error_dict)。"""
        raw_id = str(list_id).strip()
        if not raw_id.isdigit():
            return None, {"ok": False, "code": "roster_not_found", "error": "名单不存在或已被删除"}
        try:
            status, data = _local_request("GET", f"/api/local-lists/{int(raw_id)}", timeout=20.0)
        except Exception as exc:  # noqa: BLE001
            return None, {"ok": False, "code": "local_unavailable", "error": f"本地名单服务不可用：{exc}"}
        if status == 404:
            return None, {"ok": False, "code": "roster_not_found", "error": "名单不存在或已被删除"}
        if status != 200:
            err = data.get("error") if isinstance(data, dict) else None
            return None, {
                "ok": False,
                "code": "local_unavailable",
                "error": str(err or f"读取本地名单失败（HTTP {status}）"),
            }
        if data.get("success") is False:
            msg = str(data.get("error") or "名单不存在或已被删除")
            code = "roster_not_found" if ("不存在" in msg or "删除" in msg) else "local_unavailable"
            return None, {"ok": False, "code": code, "error": msg}
        detail = data.get("list") if isinstance(data.get("list"), dict) else {}
        names = detail.get("names")
        if not isinstance(names, list):
            names = data.get("names") if isinstance(data.get("names"), list) else []
        cleaned = []
        for item in names:
            if isinstance(item, str) and item.strip():
                cleaned.append(item.strip())
        return cleaned, None

    def _fetch_cloud_names(self, list_id):
        lid = str(list_id).strip()
        if not lid:
            return None, {"ok": False, "code": "bad_params", "error": "请选择云名单"}
        # 1) pick 获取 token
        try:
            status, data = _cloud_forward(
                "GET",
                "/api/cloud-lists/pick",
                "list_id=" + urllib.parse.quote(lid),
                timeout=35.0,
            )
        except TimeoutError:
            return None, {"ok": False, "code": "cloud_unavailable", "error": "云端请求超时"}
        except Exception as exc:  # noqa: BLE001
            return None, {"ok": False, "code": "cloud_unavailable", "error": f"云端服务不可用：{exc}"}
        if status == 401:
            return None, {"ok": False, "code": "not_logged_in", "error": "请先登录 EasyClass 账号"}
        if status in (403, 404):
            return None, {"ok": False, "code": "roster_not_found", "error": "云名单不存在或已被删除"}
        if status != 200:
            return None, {
                "ok": False,
                "code": "cloud_unavailable",
                "error": f"获取云名单失败（HTTP {status}）",
            }
        token = str(data.get("token") or "")
        if not token:
            return None, {"ok": False, "code": "roster_unavailable", "error": "获取云名单失败：未返回 token"}
        # 2) get_names
        try:
            status, data = _cloud_forward(
                "GET",
                "/api/cloud-lists/get_names",
                "token=" + urllib.parse.quote(token),
                timeout=35.0,
            )
        except TimeoutError:
            return None, {"ok": False, "code": "cloud_unavailable", "error": "云端请求超时"}
        except Exception as exc:  # noqa: BLE001
            return None, {"ok": False, "code": "cloud_unavailable", "error": f"云端服务不可用：{exc}"}
        if status == 401:
            return None, {"ok": False, "code": "not_logged_in", "error": "请先登录 EasyClass 账号"}
        if status != 200:
            err = str(data.get("error") or "") if isinstance(data, dict) else ""
            return None, {
                "ok": False,
                "code": "roster_unavailable",
                "error": f"获取云名单失败：{err or f'HTTP {status}'}",
            }
        names = data.get("names") if isinstance(data, dict) else None
        if not isinstance(names, list):
            return None, {"ok": False, "code": "roster_unavailable", "error": "获取云名单失败：数据格式错误"}
        cleaned = []
        for item in names:
            if isinstance(item, str) and item.strip():
                cleaned.append(item.strip())
        return cleaned, None

    # ---------- 前缀 ----------
    def _pick_prefix(self):
        try:
            status, data = _local_request("GET", "/api/local-prefixes/broadcast", timeout=5.0)
            if status == 200 and isinstance(data, dict) and data.get("success"):
                raw_list = data.get("prefixes")
                prefixes = [str(p) for p in raw_list if isinstance(p, str) and p.strip()] if isinstance(raw_list, list) else []
                if prefixes:
                    source = str(data.get("source") or "cache")
                    return secrets.choice(prefixes), source
        except Exception as exc:  # noqa: BLE001
            log.warning("获取云端前缀失败，使用内置兜底: %s", exc)
        return secrets.choice(BUILTIN_PREFIXES), "builtin"

    # ---------- IPC 方法 ----------
    def shortcuts_list(self):
        return {
            "ok": True,
            "app_id": APP_ID,
            "app_name": "易点名",
            "shortcuts": SHORTCUTS,
        }

    def rosters_list(self, params):
        source = str((params or {}).get("source") or "local").strip().lower()
        if source == "local":
            try:
                status, data = _local_request("GET", "/api/local-lists", timeout=20.0)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "code": "local_unavailable", "error": f"本地名单服务不可用：{exc}"}
            if status != 200 or data.get("success") is False:
                err = data.get("error") if isinstance(data, dict) else None
                return {"ok": False, "code": "local_unavailable", "error": str(err or f"读取本地名单失败（HTTP {status}）")}
            lists = []
            for item in data.get("lists") or []:
                if not isinstance(item, dict):
                    continue
                try:
                    lid = int(item.get("id"))
                except Exception:
                    continue
                lists.append(
                    {
                        "id": lid,
                        "name": str(item.get("name") or ""),
                        "count": int(item.get("count") or 0),
                    }
                )
            return {"ok": True, "source": "local", "lists": lists}
        if source == "cloud":
            try:
                status, data = _cloud_forward("GET", "/api/cloud-lists/list", "", timeout=35.0)
            except TimeoutError:
                return {"ok": False, "code": "cloud_unavailable", "error": "云端请求超时"}
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "code": "cloud_unavailable", "error": f"云端服务不可用：{exc}"}
            if status == 401:
                return {"ok": False, "code": "not_logged_in", "error": "请先登录 EasyClass 账号"}
            if status != 200:
                return {"ok": False, "code": "cloud_unavailable", "error": f"获取云名单失败（HTTP {status}）"}
            lists = []
            for item in data.get("lists") or []:
                if not isinstance(item, dict):
                    continue
                lid = item.get("list_id")
                if lid is None:
                    continue
                lists.append(
                    {
                        "id": str(lid),
                        "name": str(item.get("name") or ""),
                        "count": int(item.get("item_count") or 0),
                    }
                )
            return {"ok": True, "source": "cloud", "lists": lists}
        return {"ok": False, "code": "bad_params", "error": "不支持的名单来源"}

    def shortcut_execute(self, params):
        params = params or {}
        shortcut_id = str(params.get("shortcut_id") or "").strip()
        if shortcut_id != "random_pick":
            return {"ok": False, "code": "unknown_shortcut", "error": "未知快捷操作"}
        instance_id = str(params.get("instance_id") or "default").strip() or "default"
        action_params = params.get("params") if isinstance(params.get("params"), dict) else {}
        source = str(action_params.get("source") or "local").strip().lower()
        raw_list_id = action_params.get("list_id")
        if source not in ("local", "cloud") or raw_list_id in (None, ""):
            return {"ok": False, "code": "bad_params", "error": "参数不完整或格式错误"}
        raw_pool = action_params.get("protection_pool_size", 5)
        if isinstance(raw_pool, bool):
            return {"ok": False, "code": "bad_params", "error": "参数不完整或格式错误"}
        try:
            pool_size_input = int(raw_pool)
        except Exception:
            return {"ok": False, "code": "bad_params", "error": "参数不完整或格式错误"}
        if pool_size_input < 0:
            return {"ok": False, "code": "bad_params", "error": "参数不完整或格式错误"}

        if source == "local":
            names, err = self._fetch_local_names(raw_list_id)
        else:
            names, err = self._fetch_cloud_names(raw_list_id)
        if err is not None:
            return err
        if not names:
            return {"ok": False, "code": "empty_roster", "error": "名单为空，无法点名"}

        roster_key = f"{source}:{raw_list_id}"
        with self._lock:
            state = self._load_state()
            pools = state["pools"]
            entry = pools.get(instance_id) if isinstance(pools.get(instance_id), dict) else None
            pool_names = []
            if entry and str(entry.get("roster_key") or "") == roster_key:
                raw_names = entry.get("names")
                if isinstance(raw_names, list):
                    name_set = set(names)
                    seen = set()
                    for n in raw_names:
                        if isinstance(n, str) and n in name_set and n not in seen:
                            seen.add(n)
                            pool_names.append(n)
            pool_size = max(0, min(pool_size_input, len(names)))
            pool_reset = False
            if pool_size == 0:
                candidates = list(names)
            else:
                excluded = set(pool_names)
                candidates = [n for n in names if n not in excluded]
                if not candidates:
                    # 保护池覆盖全部名单：自动清池后重抽
                    pool_reset = True
                    pool_names = []
                    candidates = list(names)
            picked = secrets.choice(candidates)
            if pool_size > 0:
                pool_names.append(picked)
                while len(pool_names) > pool_size:
                    pool_names.pop(0)
            else:
                pool_names = []
            pools[instance_id] = {
                "roster_key": roster_key,
                "names": pool_names,
                "updated_at": _now(),
            }
            state["pools"] = pools
            self._save_state(state)

        prefix, prefix_source = self._pick_prefix()
        log.info(
            "随机点名完成: source=%s list=%s instance=%s pool=%s reset=%s prefix_source=%s",
            source,
            raw_list_id,
            instance_id,
            pool_size,
            pool_reset,
            prefix_source,
        )
        return {
            "ok": True,
            "name": picked,
            "prefix": prefix,
            "prefix_source": prefix_source,
            "protection_pool_size": pool_size,
            "pool_reset": pool_reset,
        }

    # ---------- IPC 入口 ----------
    def handle_ipc(self, method, params):
        params = params or {}
        try:
            if method == "ping":
                return {"ok": True, "service": "randamer_backend", "app_id": APP_ID, "pid": os.getpid()}
            if method == "shortcuts.list":
                return self.shortcuts_list()
            if method == "rosters.list":
                return self.rosters_list(params)
            if method == "shortcut.execute":
                return self.shortcut_execute(params)
            return {"ok": False, "code": "unknown_method", "error": f"未知方法: {method}"}
        except Exception as exc:  # noqa: BLE001
            log.exception("处理 IPC 方法失败: %s", method)
            return {"ok": False, "code": "internal_error", "error": f"{type(exc).__name__}: {exc}"}


def main() -> int:
    log_mod.setup_logging("randamer_backend")
    guard = process.SingleInstance("EasyClassRandamerBackend")
    if guard.already_running:
        log.info("RandamerBackend 已在运行，当前进程退出")
        return 0

    backend = RandamerBackend()
    server = ipc.RpcServer(backend.handle_ipc)
    server.start_background()
    paths.write_runtime(
        RUNTIME_NAME,
        {
            "app_id": APP_ID,
            "app_name": "易点名",
            "pid": os.getpid(),
            "port": server.port,
            "started_at": time.time(),
            "url": f"http://127.0.0.1:{server.port}",
        },
    )
    log.info("RandamerBackend 启动，IPC 监听 127.0.0.1:%s（PID=%s）", server.port, os.getpid())

    stop = threading.Event()

    def _on_signal(signum, frame):  # noqa: ARG001
        stop.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except Exception:
                pass

    try:
        while not stop.wait(0.5):
            pass
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.shutdown()
        except Exception:
            pass
        info = paths.read_runtime(RUNTIME_NAME)
        if info and int(info.get("pid") or 0) == os.getpid():
            try:
                paths.runtime_file(RUNTIME_NAME).unlink(missing_ok=True)
            except Exception:
                pass
        guard.release()
        log.info("RandamerBackend 已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
