"""本地 EasyCore 客户端。"""
import urllib.request

from . import paths, process


def ensure():
    return process.ensure_service("easycore")


def port():
    info = paths.read_runtime("easycore")
    if not info:
        info = ensure()
    return int(info["port"])


def base_url() -> str:
    return f"http://127.0.0.1:{port()}"


def _request(method: str, path: str, payload=None, timeout: float = 3.0):
    url = base_url() + path
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        import json

        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return __import__("json").loads(resp.read().decode("utf-8"))


def get_user_info(timeout: float = 3.0):
    """读取本地 EasyCore 托管的云端账号。

    离线时本地 EasyCore 会返回最近一次同步并落盘的账号，不应由本函数改写成游客；
    本地 EasyCore 不可达时抛出异常，由调用方保留上次已知账号。
    """
    data = _request("GET", "/api/user/info", timeout=timeout)
    user = data.get("user") if isinstance(data, dict) else None
    if not isinstance(user, dict):
        raise RuntimeError("本地 EasyCore 返回的账号信息无效")
    result = dict(user)
    if isinstance(data, dict):
        result["cloud_connected"] = data.get("cloud_connected")
    return result


def cloud_session(timeout: float = 2.5):
    """获取本地 EasyCore 托管的云端账号会话 Cookie（供工具代理云端接口）。"""
    try:
        data = _request("GET", "/api/cloud/session", timeout=timeout)
        if isinstance(data, dict) and data.get("success") and data.get("session_id"):
            return data
    except Exception:
        pass
    return None


def allocate_port(tool_id: str) -> int:
    try:
        data = _request("POST", "/api/ports/allocate", {"tool_id": tool_id}, timeout=3.0)
        if data.get("success") and data.get("port"):
            return int(data["port"])
    except Exception:
        pass
    return process.allocate_free_port()


def register_tool(tool_id: str, port: int, pid: int, title: str = "") -> bool:
    try:
        _request("POST", "/api/tools/register", {"tool_id": tool_id, "port": port, "pid": pid, "title": title})
        return True
    except Exception:
        return False


def unregister_tool(tool_id: str) -> bool:
    try:
        _request("POST", "/api/tools/unregister", {"tool_id": tool_id})
        return True
    except Exception:
        return False


def list_tools():
    try:
        data = _request("GET", "/api/tools")
        return data.get("tools") or []
    except Exception:
        return []
