"""本地 EasyCore 云端点名前缀缓存（个人前缀 / 系统默认前缀）。

云端接口成功返回时覆盖对应缓存；云端不可达时供前缀接口回退读取。
缓存文件位于本地 EasyCore 数据目录（app_data_dir）下，全桌面共用。
"""
import threading
import time

from easyclass_sdk import paths

CACHE_FILE_NAME = "prefix_cache.json"

_lock = threading.RLock()


def cache_file():
    return paths.app_data_dir() / CACHE_FILE_NAME


def _empty_cache():
    return {
        "schema": 1,
        "personal": {"data": None, "updated_at": 0},
        "default": {"data": None, "updated_at": 0},
    }


def _read_cache():
    data = paths.read_json(cache_file(), None)
    if not isinstance(data, dict):
        return _empty_cache()
    out = _empty_cache()
    for key in ("personal", "default"):
        entry = data.get(key)
        if isinstance(entry, dict):
            out[key] = {
                "data": entry.get("data"),
                "updated_at": entry.get("updated_at") or 0,
            }
    return out


def _write_entry(key: str, data):
    if not isinstance(data, dict):
        return
    with _lock:
        cache = _read_cache()
        cache[key] = {"data": data, "updated_at": time.time()}
        try:
            paths.write_json_atomic(cache_file(), cache)
        except Exception:
            pass


def get_personal():
    with _lock:
        entry = _read_cache().get("personal") or {}
    data = entry.get("data")
    return data if isinstance(data, dict) else None


def set_personal(data):
    _write_entry("personal", data)


def get_default():
    with _lock:
        entry = _read_cache().get("default") or {}
    data = entry.get("data")
    return data if isinstance(data, dict) else None


def set_default(data):
    _write_entry("default", data)


def _clean_text(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def broadcast_texts_from_personal(data):
    """个人前缀接口响应 -> 播报前缀文本列表（defaults + customs，保持顺序）。"""
    if not isinstance(data, dict):
        return []
    out = []
    for key in ("defaults", "customs"):
        for item in data.get(key) or []:
            if isinstance(item, dict):
                text = _clean_text(item.get("text"))
            else:
                text = _clean_text(item)
            if text:
                out.append(text)
    return out


def broadcast_texts_from_default(data):
    """系统默认前缀接口响应 -> 前缀文本列表。"""
    if not isinstance(data, dict):
        return []
    out = []
    for item in data.get("prefixes") or []:
        if isinstance(item, dict):
            text = _clean_text(item.get("text"))
        else:
            text = _clean_text(item)
        if text:
            out.append(text)
    return out
