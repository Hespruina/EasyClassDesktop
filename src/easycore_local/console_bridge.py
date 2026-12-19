"""桌面端管理控制台（复用云端 console.html）与本地/云端统一数据桥接。

控制台页面只认云端 API（/easycore/api/*）与普通数字 ID。本模块在代理层做：
- 本地数据核（本地）与云端数据（云端）列表合并：本地条目映射为合成 ID
  （LOCAL_ID_OFFSET + 本地 ID）并带上 _ec_source="local"；
- 按合成 ID / X-EC-Data-Source 头把控制台请求路由到本地数据核或云端；
- 本地项目绑定云名单时自动创建本地名单快照；云端项目禁止绑定本地名单；
- 云端不可用时列表接口降级为仅返回本地条目。
"""
import json
import re
import urllib.error
import urllib.parse

from easycore_local import localdata

LOCAL_ID_OFFSET = 900000000

# 合并列表的 GET 接口： subpath -> 列表在响应 JSON 中的字段名
MERGE_PATHS = {
    "lists": "lists",
    "score/tables": "tables",
    "counter/tasks": "tasks",
    "tasks": "tasks",
    "seat-charts": "seat_charts",
    "group-packages": "packages",
}

# 需要做本地/合成 ID 双向映射的字段
_ID_KEYS = {
    "id",
    "list_id",
    "task_id",
    "table_id",
    "chart_id",
    "chartId",
    "group_id",
    "package_id",
    "group_package_id",
    "archive_id",
    "score_table_id",
    "seat_chart_id",
    "counter_task_id",
    "item_id",
    "source_id",
    "target_id",
    "bound_list_id",
}
_SKIP_ID_KEYS = {
    "user_id",
    "owner_user_id",
    "parent_user_id",
    "owner_id",
    "sso_user_id",
    "created_by",
}
_SNAPSHOT_SETTING = "cloud_list_snapshots"


def is_local_id(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value >= LOCAL_ID_OFFSET
    if isinstance(value, float) and value.is_integer():
        return int(value) >= LOCAL_ID_OFFSET
    if isinstance(value, str) and value.isdigit() and len(value) >= 9:
        return int(value) >= LOCAL_ID_OFFSET
    return False


def _to_int(value):
    try:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value.is_integer():
            return int(value)
        if isinstance(value, str) and value.strip().isdigit():
            return int(value.strip())
    except Exception:
        pass
    return None


def _id_key(name: str) -> bool:
    if name in _SKIP_ID_KEYS:
        return False
    return name in _ID_KEYS or name.endswith("_id")


def encode_ids(value):
    """本地数据核响应 → 给所有实体 ID 加上偏移，生成控制台可用的合成 ID。"""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(v, (dict, list)):
                out[k] = encode_ids(v)
            elif _id_key(str(k)):
                iv = _to_int(v)
                out[k] = (iv + LOCAL_ID_OFFSET) if (iv is not None and iv > 0) else v
            else:
                out[k] = v
        return out
    if isinstance(value, list):
        return [encode_ids(v) for v in value]
    return value


def decode_ids(value):
    """合成 ID → 本地数据核 ID（用于发往本地数据核的请求体）。"""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if isinstance(v, (dict, list)):
                out[k] = decode_ids(v)
            elif _id_key(str(k)) and is_local_id(v):
                out[k] = int(v) - LOCAL_ID_OFFSET
            else:
                out[k] = v
        return out
    if isinstance(value, list):
        return [decode_ids(v) for v in value]
    return value


def has_synthetic_ids(value) -> bool:
    if isinstance(value, dict):
        for k, v in value.items():
            if isinstance(v, (dict, list)):
                if has_synthetic_ids(v):
                    return True
            elif _id_key(str(k)) and is_local_id(v):
                return True
        return False
    if isinstance(value, list):
        return any(has_synthetic_ids(v) for v in value)
    return False


def _decode_path_segment(segment: str) -> str:
    if segment.isdigit() and int(segment) >= LOCAL_ID_OFFSET:
        return str(int(segment) - LOCAL_ID_OFFSET)
    return segment


def _decode_path(subpath: str) -> str:
    return "/".join(_decode_path_segment(seg) for seg in subpath.split("/"))


def _decode_query(query: str) -> str:
    if not query:
        return query
    pairs = urllib.parse.parse_qsl(query, keep_blank_values=True)
    out = []
    for k, v in pairs:
        if v.isdigit() and int(v) >= LOCAL_ID_OFFSET:
            v = str(int(v) - LOCAL_ID_OFFSET)
        out.append((k, v))
    return urllib.parse.urlencode(out)


def _query_has_synthetic(query: str) -> bool:
    if not query:
        return False
    for _k, v in urllib.parse.parse_qsl(query, keep_blank_values=True):
        if v.isdigit() and int(v) >= LOCAL_ID_OFFSET:
            return True
    return False


def _path_has_synthetic(subpath: str) -> bool:
    return any(seg.isdigit() and int(seg) >= LOCAL_ID_OFFSET for seg in subpath.split("/"))


def _json_or_none(raw: bytes):
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _resp_json(status: int, payload) -> tuple:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return int(status), {"Content-Type": "application/json; charset=utf-8"}, body


def _error(status: int, message: str) -> tuple:
    return _resp_json(status, {"success": False, "error": message})


def _snapshot_cloud_list(state, cloud_list_id: int):
    """本地项目选中云名单时，按快照复制到本地名单库并返回本地名单 ID。"""
    try:
        cached = json.loads(state.get_setting(_SNAPSHOT_SETTING) or "{}")
        if not isinstance(cached, dict):
            cached = {}
    except Exception:
        cached = {}
    cache_key = str(int(cloud_list_id))
    old_id = _to_int(cached.get(cache_key))
    if old_id:
        try:
            check = localdata.forward("GET", f"/api/lists/{old_id}", timeout=30.0)
            if int(check.get("status") or 0) == 200:
                return old_id
        except Exception:
            pass

    try:
        cloud_res = state.cloud_forward(
            "GET", f"/api/lists/{int(cloud_list_id)}", "", {"Accept": "application/json"}, b"", timeout=20.0
        )
    except Exception:
        return None
    if int(cloud_res.get("status") or 0) != 200:
        return None
    cloud_data = _json_or_none(cloud_res.get("body") or b"") or {}
    list_row = cloud_data.get("list") if isinstance(cloud_data.get("list"), dict) else {}
    items = cloud_data.get("items") if isinstance(cloud_data.get("items"), list) else []
    base_name = str(list_row.get("name") or f"云名单{cloud_list_id}").strip() or f"云名单{cloud_list_id}"

    # 选择不冲突的本地名单名
    existing_names = set()
    try:
        listed = localdata.forward("GET", "/api/lists", timeout=30.0)
        listed_data = _json_or_none(listed.get("body") or b"") or {}
        for row in listed_data.get("lists") or []:
            if isinstance(row, dict) and row.get("name"):
                existing_names.add(str(row["name"]).strip())
    except Exception:
        pass
    local_name = base_name
    if local_name in existing_names:
        local_name = f"{base_name}（云名单）"
        seq = 2
        while local_name in existing_names:
            local_name = f"{base_name}（云名单{seq}）"
            seq += 1

    try:
        created = localdata.forward(
            "POST", "/api/lists", "",
            {"Content-Type": "application/json"},
            json.dumps({"name": local_name}, ensure_ascii=False).encode("utf-8"),
            timeout=30.0,
        )
    except Exception:
        return None
    created_data = _json_or_none(created.get("body") or b"") or {}
    new_list = created_data.get("list") if isinstance(created_data.get("list"), dict) else {}
    new_id = _to_int(new_list.get("id"))
    if int(created.get("status") or 0) not in (200, 201) or not new_id:
        return None

    payload_items = []
    for it in items:
        if not isinstance(it, dict):
            continue
        name = it.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        gender = it.get("gender") if it.get("gender") in ("male", "female") else None
        payload_items.append({"name": name.strip(), "gender": gender})
    if payload_items:
        try:
            saved = localdata.forward(
                "POST", f"/api/lists/{new_id}/items", "",
                {"Content-Type": "application/json"},
                json.dumps({"items": payload_items}, ensure_ascii=False).encode("utf-8"),
                timeout=30.0,
            )
            if int(saved.get("status") or 0) not in (200, 201):
                localdata.forward("DELETE", f"/api/lists/{new_id}", timeout=30.0)
                return None
        except Exception:
            try:
                localdata.forward("DELETE", f"/api/lists/{new_id}", timeout=30.0)
            except Exception:
                pass
            return None

    cached[cache_key] = int(new_id)
    try:
        state.set_setting(_SNAPSHOT_SETTING, json.dumps(cached, ensure_ascii=False))
    except Exception:
        pass
    return int(new_id)


def _handle_merge_get(state, subpath: str, query: str, headers: dict) -> tuple:
    list_key = MERGE_PATHS[subpath.strip("/")]
    cloud_ok = False
    cloud_data = {}
    try:
        cloud_res = state.cloud_forward(
            "GET", "/api/" + subpath, query, {"Accept": "application/json"}, b"", timeout=15.0
        )
        if int(cloud_res.get("status") or 0) == 200:
            parsed = _json_or_none(cloud_res.get("body") or b"")
            if isinstance(parsed, dict):
                cloud_data = parsed
                cloud_ok = True
    except Exception:
        cloud_ok = False

    local_data = {}
    try:
        local_res = localdata.forward(
            "GET", "/api/" + subpath, query, {"Accept": "application/json"}, b"", timeout=60.0
        )
        if int(local_res.get("status") or 0) == 200:
            parsed = _json_or_none(local_res.get("body") or b"")
            if isinstance(parsed, dict):
                local_data = encode_ids(parsed)
    except Exception:
        local_data = {}

    base = dict(cloud_data) if cloud_ok else {}
    if not base:
        base = dict(local_data)
    cloud_items = []
    for item in (cloud_data.get(list_key) or []):
        if isinstance(item, dict):
            row = dict(item)
            row["_ec_source"] = "cloud"
            cloud_items.append(row)
    local_items = []
    for item in (local_data.get(list_key) or []):
        if isinstance(item, dict):
            row = dict(item)
            row["_ec_source"] = "local"
            local_items.append(row)
    base[list_key] = local_items + cloud_items
    base["_ec_cloud_unavailable"] = not cloud_ok
    return _resp_json(200, base)


def _handle_local(state, method: str, raw_subpath: str, subpath: str, query: str, headers: dict,
                  body: bytes, body_obj, body_is_json: bool) -> tuple:
    local_path = "/api/" + _decode_path(subpath)
    local_query = _decode_query(query)
    local_headers = {}
    if headers.get("Content-Type"):
        local_headers["Content-Type"] = headers.get("Content-Type")
    local_body = body
    if body_is_json and isinstance(body_obj, (dict, list)) and method in ("POST", "PUT", "PATCH"):
        decoded = decode_ids(body_obj)
        if isinstance(decoded, dict) and "list_id" in decoded and not raw_subpath.startswith("lists"):
            raw_list = body_obj.get("list_id")
            if is_local_id(raw_list):
                # decode_ids 已经换算为本地名单 ID
                pass
            else:
                lid = _to_int(raw_list)
                if lid and lid > 0:
                    snap_id = _snapshot_cloud_list(state, lid)
                    if not snap_id:
                        return _error(400, "无法读取所选云端名单，不能绑定到本地项目")
                    decoded["list_id"] = snap_id
        local_body = json.dumps(decoded, ensure_ascii=False).encode("utf-8")
        local_headers["Content-Type"] = "application/json"
    try:
        result = localdata.forward(method, local_path, local_query, local_headers, local_body, timeout=120.0)
    except Exception as exc:  # noqa: BLE001
        return _error(502, f"本地数据核请求失败: {exc}")
    status = int(result.get("status") or 502)
    out_headers = dict(result.get("headers") or {})
    raw = result.get("body") or b""
    if out_headers.get("Content-Type", "").startswith("application/json") or raw[:1] in (b"{", b"["):
        parsed = _json_or_none(raw)
        if parsed is not None:
            parsed = encode_ids(parsed)
            return _resp_json(status, parsed)
    return status, out_headers, raw


def handle(state, method: str, subpath: str, query: str, headers: dict, body: bytes) -> tuple:
    """处理一条控制台 API 请求（/easycore/api/<subpath>）。"""
    method = method.upper()
    sub_norm = str(subpath or "").strip("/")
    headers = headers or {}

    # 合并列表 GET：本地 + 云端，各自带 _ec_source 标签
    if method == "GET" and sub_norm in MERGE_PATHS:
        return _handle_merge_get(state, sub_norm, query, headers)

    body_obj = _json_or_none(body)
    body_is_json = body_obj is not None
    header_source = str(headers.get("X-EC-Data-Source") or "").strip().lower()
    path_synth = _path_has_synthetic(sub_norm)
    query_synth = _query_has_synthetic(query)
    body_synth = has_synthetic_ids(body_obj) if body_is_json else False

    is_local = path_synth or query_synth or header_source == "local"
    if is_local:
        return _handle_local(state, method, sub_norm, sub_norm, query, headers, body, body_obj, body_is_json)

    # 云端项目：禁止绑定本地名单（请求体带本地合成名单 ID）
    if body_synth:
        return _error(400, "云端项目不能绑定本地名单")

    cloud_headers = {}
    if headers.get("Content-Type"):
        cloud_headers["Content-Type"] = headers.get("Content-Type")
    try:
        result = state.cloud_forward(method, "/api/" + sub_norm, query, cloud_headers, body)
    except TimeoutError:
        return _error(504, "云端请求超时")
    except Exception as exc:  # noqa: BLE001
        return _error(502, f"云端请求失败: {exc}")
    status = int(result.get("status") or 502)
    out_headers = dict(result.get("headers") or {})
    raw = result.get("body") or b""
    return status, out_headers, raw
