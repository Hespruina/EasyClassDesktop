"""本地 TCP JSON-Lines IPC 通用实现。"""
import json
import socket
import socketserver
import threading
import uuid


class IpcError(Exception):
    pass


def _encode(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def rpc_call(port: int, method: str, params=None, timeout: float = 10.0, host: str = "127.0.0.1"):
    """短连接请求/响应。"""
    rid = uuid.uuid4().hex
    with socket.create_connection((host, int(port)), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(_encode({"id": rid, "method": method, "params": params or {}}))
        fh = sock.makefile("rb")
        line = fh.readline()
    if not line:
        raise IpcError("连接已关闭")
    try:
        resp = json.loads(line.decode("utf-8"))
    except Exception as exc:
        raise IpcError(f"响应解析失败: {exc}")
    if resp.get("id") not in (None, rid) and resp.get("id") != "hello":
        # 部分服务 hello 后 id 对齐即可，不对齐仍按 ok 判断
        pass
    if not resp.get("ok", False):
        raise IpcError(resp.get("error") or "IPC 调用失败")
    return resp.get("result")


def hello_call(port: int, hello_params: dict, method: str, params=None, timeout: float = 15.0, host: str = "127.0.0.1"):
    """先发 hello 再发一次业务请求，用于 Webview admin 短连接。"""
    with socket.create_connection((host, int(port)), timeout=timeout) as sock:
        sock.settimeout(timeout)
        fh = sock.makefile("rwb")
        fh.write(_encode({"id": "hello", "method": "hello", "params": hello_params}))
        fh.flush()
        line = fh.readline()
        if not line:
            raise IpcError("连接已关闭")
        resp = json.loads(line.decode("utf-8"))
        if not resp.get("ok", False):
            raise IpcError(resp.get("error") or "握手失败")
        rid = uuid.uuid4().hex
        fh.write(_encode({"id": rid, "method": method, "params": params or {}}))
        fh.flush()
        line = fh.readline()
        if not line:
            raise IpcError("连接已关闭")
        resp = json.loads(line.decode("utf-8"))
        if not resp.get("ok", False):
            raise IpcError(resp.get("error") or "IPC 调用失败")
        return resp.get("result")


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class RpcServer:
    """多变连接请求/响应服务端。

    handler(method, params) -> 可 JSON 序列化的结果。
    """

    def __init__(self, handler, host: str = "127.0.0.1", port: int = 0):
        self._handler = handler
        outer = self

        class _Handler(socketserver.StreamRequestHandler):
            disable_nagle_algorithm = True

            def handle(self):
                for raw in self.rfile:
                    if not raw.strip():
                        continue
                    rid = None
                    try:
                        req = json.loads(raw.decode("utf-8"))
                        rid = req.get("id")
                        method = req.get("method")
                        params = req.get("params") or {}
                        result = outer._handler(method, params)
                        resp = {"id": rid, "ok": True, "result": result}
                    except IpcError as exc:
                        resp = {"id": rid, "ok": False, "error": str(exc)}
                    except Exception as exc:  # noqa: BLE001
                        resp = {"id": rid, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
                    try:
                        self.wfile.write(_encode(resp))
                        self.wfile.flush()
                    except Exception:
                        break

        self._server = _Server((host, port), _Handler)
        self.host, self.port = self._server.server_address[0], self._server.server_address[1]

    def start_background(self) -> threading.Thread:
        t = threading.Thread(target=self._server.serve_forever, name="rpc-server", daemon=True)
        t.start()
        return t

    def serve_forever(self) -> None:
        self._server.serve_forever()

    def shutdown(self) -> None:
        try:
            self._server.shutdown()
            self._server.server_close()
        except Exception:
            pass
