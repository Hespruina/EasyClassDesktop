"""工具应用本地壳服务（Flask + flask-sock）。

路由概览：
- `/` 及静态资源：托管工具前端，并在 HTML 中注入桌面端环境变量；
- `/api/desktop/*`：偏好设置、启动上下文（控制台联动）、打开管理控制台；
- `/api/local-lists*`：转发到本地 EasyCore 的本地名单接口；
- `/easycore/api/user/info|user|logout`、`/easycore/login`：转发/跳转本地 EasyCore 账号；
- `/easycore/api/*`：云端 API 透明代理到云端（经本地 EasyCore）；
- `/local-api/*`：本地模式 API 代理到本地数据核；
- WebSocket：`/easycore/api/{counter,tasks,score,seat-charts}/ws` 桥接云端，
  `/local-api/{...}/ws` 桥接本地数据核。
"""
import base64
import json
import logging
import mimetypes
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from flask import Flask, Response, jsonify, redirect, request
from flask_sock import Sock
from werkzeug.serving import make_server

from easyclass_sdk import cloud, easycore, paths
from tool_app.specs import TOOL_SPECS, WS_SUBPATHS

log = logging.getLogger("tool_app.server")


def _app_root() -> Path:
    import sys

    if paths.is_compiled():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def find_static_dir(static_name: str) -> Path:
    root = _app_root()
    candidates = [root / static_name]
    if len(root.parents) > 2:
        candidates.append(root.parents[2] / static_name)
    for cand in candidates:
        try:
            if (cand / "index.html").is_file():
                return cand
        except Exception:
            continue
    return candidates[0]


def find_assets_dir() -> Path:
    root = _app_root()
    candidates = [root / "assets"]
    if len(root.parents) > 2:
        candidates.append(root.parents[2] / "assets")
    for cand in candidates:
        try:
            if cand.is_dir():
                return cand
        except Exception:
            continue
    return candidates[0]


def _easycore_http(method: str, path: str, payload=None, timeout: float = 40.0, raw_body: bytes = None,
                   content_type: str = None):
    """调用本地 EasyCore 的 JSON 接口。"""
    url = easycore.base_url() + path
    data = None
    headers = {"Accept": "application/json"}
    if raw_body is not None:
        data = raw_body
        if content_type:
            headers["Content-Type"] = content_type
    elif payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        status = resp.status
        out_headers = dict(resp.headers.items())
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
    except Exception:
        parsed = None
    return status, parsed, raw, out_headers


def _proxy_easycore_raw(method: str, path: str, query: str = "", headers=None, body: bytes = b"",
                        timeout: float = 40.0):
    """直接转发到本地 EasyCore（用于账号与本地名单接口），原样返回响应。"""
    url = easycore.base_url() + path
    if query:
        url += "?" + query
    req_headers = {"Accept": (headers or {}).get("Accept") or "application/json"}
    ct = (headers or {}).get("Content-Type")
    if ct:
        req_headers["Content-Type"] = ct
    data = body if method.upper() not in ("GET", "HEAD") else None
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, resp.headers.get("Content-Type") or "application/json; charset=utf-8", raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, exc.headers.get("Content-Type") or "application/json; charset=utf-8", raw
    except Exception as exc:  # noqa: BLE001
        payload = json.dumps({"success": False, "error": f"本地 EasyCore 请求失败: {exc}"}, ensure_ascii=False)
        return 502, "application/json; charset=utf-8", payload.encode("utf-8")


def _proxy_cloud(method: str, subpath: str, query: str, headers: dict, body: bytes,
                 timeout: float = None):
    payload = {
        "method": method.upper(),
        "path": "/api/" + subpath.lstrip("/"),
        "query": query or "",
        "headers": {"Content-Type": headers.get("Content-Type")} if headers.get("Content-Type") else {},
        "body_b64": base64.b64encode(body or b"").decode("ascii"),
    }
    if timeout:
        payload["timeout"] = float(timeout)
    call_timeout = (float(timeout) if timeout else 40.0) + 10.0
    try:
        _status, data, _raw, _h = _easycore_http("POST", "/api/cloud/forward", payload=payload, timeout=call_timeout)
    except Exception as exc:  # noqa: BLE001
        err = json.dumps({"success": False, "error": f"云端转发失败: {exc}"}, ensure_ascii=False)
        return 502, "application/json; charset=utf-8", None, err.encode("utf-8")
    if not isinstance(data, dict) or not data.get("success"):
        err = (data or {}).get("error") if isinstance(data, dict) else "云端请求失败"
        err = err or "云端请求失败"
        status = 504 if "超时" in str(err) else 502
        body_out = json.dumps({"success": False, "error": err}, ensure_ascii=False).encode("utf-8")
        return status, "application/json; charset=utf-8", None, body_out
    status = int(data.get("status") or 502)
    resp_headers = data.get("headers") or {}
    content_type = resp_headers.get("Content-Type") or "application/json; charset=utf-8"
    location = resp_headers.get("Location")
    try:
        raw_body = base64.b64decode(data.get("body_b64") or "")
    except Exception:
        raw_body = b""
    return status, content_type, location, raw_body


def _proxy_localdata(method: str, subpath: str, query: str, headers: dict, body: bytes):
    path = "/api/" + subpath.lstrip("/")
    payload = {
        "method": method.upper(),
        "path": path,
        "query": query or "",
        "headers": {"Content-Type": headers.get("Content-Type")} if headers.get("Content-Type") else {},
        "body_b64": base64.b64encode(body or b"").decode("ascii"),
    }
    try:
        _status, data, _raw, _h = _easycore_http("POST", "/api/localdata/forward", payload=payload, timeout=200.0)
    except Exception as exc:  # noqa: BLE001
        err = json.dumps({"success": False, "error": f"本地数据核请求失败: {exc}"}, ensure_ascii=False)
        return 502, "application/json; charset=utf-8", None, err.encode("utf-8")
    if not isinstance(data, dict) or not data.get("success"):
        err = (data or {}).get("error") if isinstance(data, dict) else "本地数据核请求失败"
        err = err or "本地数据核请求失败"
        body_out = json.dumps({"success": False, "error": err}, ensure_ascii=False).encode("utf-8")
        return 502, "application/json; charset=utf-8", None, body_out
    status = int(data.get("status") or 502)
    resp_headers = data.get("headers") or {}
    content_type = resp_headers.get("Content-Type") or "application/json; charset=utf-8"
    location = resp_headers.get("Location")
    try:
        raw_body = base64.b64decode(data.get("body_b64") or "")
    except Exception:
        raw_body = b""
    return status, content_type, location, raw_body


def _raw_response(status: int, content_type: str, body: bytes, location=None):
    resp = Response(body or b"", status=int(status))
    if content_type:
        resp.headers["Content-Type"] = content_type
    if location:
        resp.headers["Location"] = location
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _bridge_ws(ws, target_urls, headers=None, max_size=16 * 1024 * 1024):
    """在客户端 WebSocket 与上游 WebSocket 之间双向转发消息。"""
    from websockets.sync.client import connect as ws_connect

    upstream = None
    last_err = None
    for url in target_urls:
        if not url:
            continue
        try:
            upstream = ws_connect(
                url,
                additional_headers=headers or {},
                open_timeout=8,
                close_timeout=3,
                ping_interval=None,
                max_size=max_size,
            )
            break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    if upstream is None:
        try:
            ws.send(json.dumps({"type": "error", "error": f"上游连接失败: {last_err}"}, ensure_ascii=False))
        except Exception:
            pass
        try:
            ws.close()
        except Exception:
            pass
        return

    stop = threading.Event()

    def upstream_to_client():
        try:
            while not stop.is_set():
                try:
                    msg = upstream.recv(timeout=1.0)
                except TimeoutError:
                    continue
                except Exception:
                    break
                try:
                    ws.send(msg if isinstance(msg, str) else msg.decode("utf-8", "replace"))
                except Exception:
                    break
        finally:
            stop.set()
            try:
                upstream.close()
            except Exception:
                pass
            try:
                ws.close()
            except Exception:
                pass

    threading.Thread(target=upstream_to_client, name="ws-upstream", daemon=True).start()
    try:
        while not stop.is_set():
            try:
                msg = ws.receive(timeout=1.0)
            except TimeoutError:
                continue
            except Exception:
                break
            if msg is None:
                continue
            try:
                upstream.send(msg)
            except Exception:
                break
    finally:
        stop.set()
        try:
            upstream.close()
        except Exception:
            pass


def _cloud_ws_urls(subpath: str, query: str):
    urls = []
    for base in paths.cloud_bases():
        try:
            parts = urllib.parse.urlsplit(base.rstrip("/"))
            scheme = "wss" if parts.scheme == "https" else "ws"
            prefix = parts.path.rstrip("/")
            url = f"{scheme}://{parts.netloc}{prefix}/api/{subpath}"
            if query:
                url += "?" + query
            urls.append(url)
        except Exception:
            continue
    return urls


def _local_ws_url(subpath: str, query: str):
    try:
        _st, data, _raw, _h = _easycore_http("GET", "/api/localdata/ensure", timeout=60.0)
        port = int((data or {}).get("port") or 0)
    except Exception:
        info = paths.read_runtime("localdata") or {}
        port = int(info.get("port") or 0)
    if port <= 0:
        return ""
    url = f"ws://127.0.0.1:{port}/api/{subpath}"
    if query:
        url += "?" + query
    return url


def _inject_env(html: str, tool_id: str, spec: dict) -> str:
    if "__EASYCLASS_DESKTOP__" in html:
        return html
    cfg = paths.load_config()
    bases = paths.cloud_bases(cfg)
    primary = bases[0] if bases else ""
    origin = ""
    if primary:
        try:
            parsed = urllib.parse.urlsplit(primary)
            origin = f"{parsed.scheme}://{parsed.netloc}"
        except Exception:
            origin = ""
    values = {
        "__EASYCLASS_DESKTOP__": True,
        "__EASYCLASS_APP__": True,
        "__EASYCLASS_TOOL_ID__": tool_id,
        "__EASYCLASS_TOOL_NAME__": spec.get("title") or tool_id,
        "__EASYCLASS_CONSOLE_TAB__": spec.get("console_tab") or "",
        "__EASYCLASS_CLOUD_BASE__": primary,
        "__EASYCLASS_CLOUD_BASES__": bases,
        "__EASYCLASS_CLOUD_ORIGIN__": origin,
    }
    script = "<script>" + "".join(
        f"window.{key}={json.dumps(value, ensure_ascii=False)};" for key, value in values.items()
    ) + '</script>\n<script src="/__desktop/desktop.js"></script>'
    if "<head>" in html:
        return html.replace("<head>", "<head>\n" + script, 1)
    return script + "\n" + html


def create_app(tool_id: str) -> Flask:
    spec = TOOL_SPECS[tool_id]
    static_dir = find_static_dir(spec["static"])
    assets_dir = find_assets_dir()
    app = Flask(__name__, static_folder=None)
    try:
        app.json.ensure_ascii = False
    except Exception:
        pass
    sock = Sock(app)

    def _serve_file(base_dir: Path, rel: str, inject_html: bool = False):
        root = base_dir.resolve()
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return ("Forbidden", 403)
        if not candidate.is_file():
            return ("Not Found", 404)
        if candidate.suffix.lower() == ".html":
            try:
                html = candidate.read_text(encoding="utf-8")
            except Exception:
                return ("Not Found", 404)
            if inject_html:
                html = _inject_env(html, tool_id, spec)
            resp = Response(html, mimetype="text/html")
            resp.headers["Cache-Control"] = "no-store"
            return resp
        mime, _ = mimetypes.guess_type(str(candidate))
        content_type = mime or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
            content_type += "; charset=utf-8"
        resp = Response(candidate.read_bytes(), mimetype=content_type)
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.route("/")
    def index():
        return _serve_file(static_dir, "index.html", inject_html=True)

    @app.route("/assets/<path:subpath>")
    def assets(subpath):
        return _serve_file(assets_dir, subpath)

    @app.route("/__desktop/desktop.js")
    def desktop_js():
        candidates = [
            _app_root() / "web" / "desktop.js",
            Path(__file__).resolve().parent / "web" / "desktop.js",
        ]
        for cand in candidates:
            try:
                if cand.is_file():
                    resp = Response(cand.read_text(encoding="utf-8"), mimetype="application/javascript")
                    resp.headers["Cache-Control"] = "no-store"
                    return resp
            except Exception:
                continue
        return ("Not Found", 404)

    @app.route("/easycore/", strict_slashes=False)
    def legacy_console_entry():
        """前端若仍跳转 /easycore/?tab=...：打开本地管理控制台窗口并返回原页面。"""
        tab = str(request.args.get("tab") or spec.get("console_tab") or "")
        tab_js = json.dumps(tab, ensure_ascii=False)
        html = """<!DOCTYPE html><html><head><meta charset="UTF-8"><title>管理控制台</title></head>
<body><script>
(function(){
  fetch('/api/desktop/open-console', {method:'POST', credentials:'same-origin', headers:{'Content-Type':'application/json'}, body: JSON.stringify({tab: %s})})
    .finally(function(){ if (history.length > 1) history.back(); });
})();
</script></body></html>""" % tab_js
        resp = Response(html, mimetype="text/html")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/<path:subpath>")
    def static_or_spa(subpath):
        # 页面内的相对资源路径（css/js/图标等）
        if subpath.startswith(("api/", "local-api/", "easycore/")):
            return jsonify({"success": False, "error": "Not Found"}), 404
        target = static_dir / subpath
        if target.is_dir():
            return _serve_file(static_dir, str(Path(subpath) / "index.html"), inject_html=True)
        return _serve_file(static_dir, subpath, inject_html=subpath.lower().endswith(".html"))

    # ---------- 桌面上下文与偏好 ----------
    @app.route("/api/desktop/context", methods=["GET"])
    def desktop_context():
        cfg = paths.load_config()
        bases = paths.cloud_bases(cfg)
        primary = bases[0] if bases else ""
        origin = ""
        if primary:
            try:
                parsed = urllib.parse.urlsplit(primary)
                origin = f"{parsed.scheme}://{parsed.netloc}"
            except Exception:
                origin = ""
        return jsonify({
            "ok": True,
            "tool_id": tool_id,
            "title": spec.get("title"),
            "console_tab": spec.get("console_tab") or "",
            "cloud_base": primary,
            "cloud_bases": bases,
            "cloud_origin": origin,
            "has_local_lists": bool(spec.get("has_local_lists")),
        })

    @app.route("/api/desktop/prefs", methods=["GET", "POST"])
    def desktop_prefs():
        if request.method == "GET":
            status, content_type, raw = _proxy_easycore_raw("GET", f"/api/app-prefs/{tool_id}")
        else:
            body = request.get_data(cache=False) or b"{}"
            status, content_type, raw = _proxy_easycore_raw(
                "POST", f"/api/app-prefs/{tool_id}",
                headers={"Content-Type": "application/json"}, body=body,
            )
        return _raw_response(status, content_type, raw)

    @app.route("/api/desktop/launch-context", methods=["GET"])
    def desktop_launch_context():
        status, content_type, raw = _proxy_easycore_raw(
            "GET", f"/api/apps/launch-context?app_id={urllib.parse.quote(tool_id)}"
        )
        return _raw_response(status, content_type, raw)

    @app.route("/api/desktop/open-console", methods=["POST"])
    def desktop_open_console():
        body = request.get_json(silent=True) or {}
        tab = str(body.get("tab") or spec.get("console_tab") or "").strip().lower()
        try:
            _st, data, _raw, _h = _easycore_http(
                "POST", "/api/apps/open-console", payload={"tab": tab}, timeout=25.0
            )
            return jsonify(data if isinstance(data, dict) else {"ok": True})
        except Exception as exc:  # noqa: BLE001
            return jsonify({"ok": False, "error": str(exc)}), 500

    @app.route("/api/desktop/health", methods=["GET"])
    def desktop_health():
        return jsonify({"ok": True, "tool_id": tool_id})

    # ---------- 本地名单（转发本地 EasyCore） ----------
    @app.route("/api/local-lists", methods=["GET", "POST"])
    @app.route("/api/local-lists/<path:subpath>", methods=["GET", "POST", "PUT", "DELETE"])
    def local_lists_proxy(subpath=""):
        path = "/api/local-lists" + (("/" + subpath) if subpath else "")
        query = request.query_string.decode("utf-8", "replace")
        headers = {"Content-Type": request.headers.get("Content-Type")}
        body = request.get_data(cache=False) or b""
        status, content_type, raw = _proxy_easycore_raw(
            request.method, path, query=query, headers=headers, body=body, timeout=60.0
        )
        return _raw_response(status, content_type, raw)

    # ---------- 账号（本地 EasyCore） ----------
    @app.route("/easycore/api/user/info", methods=["GET"])
    def account_user_info():
        return _raw_response(*_proxy_easycore_raw("GET", "/api/user/info"))

    @app.route("/easycore/api/user", methods=["GET"])
    def account_user():
        return _raw_response(*_proxy_easycore_raw("GET", "/api/user"))

    @app.route("/easycore/api/logout", methods=["POST"])
    @app.route("/easycore/api/auth/logout", methods=["POST"])
    def account_logout():
        return _raw_response(*_proxy_easycore_raw("POST", "/api/logout", headers={"Content-Type": "application/json"}, body=b"{}"))

    @app.route("/easycore/login", methods=["GET"])
    def account_login_redirect():
        return redirect(easycore.base_url() + "/account.html")

    # ---------- 云端 API 代理（显式云端入口与兼容前缀） ----------
    def _handle_cloud_proxy(subpath):
        query = request.query_string.decode("utf-8", "replace")
        headers = {}
        ct = request.headers.get("Content-Type")
        if ct:
            headers["Content-Type"] = ct
        body = request.get_data(cache=False) or b""
        timeout = 200.0 if subpath == "text-counter/count" else None
        status, content_type, location, raw = _proxy_cloud(request.method, subpath, query, headers, body, timeout=timeout)
        return _raw_response(status, content_type, raw, location=location)

    @app.route(
        "/easycore/api/<path:subpath>",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
    )
    def cloud_api_proxy(subpath):
        return _handle_cloud_proxy(subpath)

    @app.route(
        "/cloud-api/<path:subpath>",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
    )
    def explicit_cloud_api_proxy(subpath):
        """显式云端数据源 API（供合并列表/新建云端项目使用，不受当前数据源切换影响）。"""
        return _handle_cloud_proxy(subpath)

    @app.route("/api/desktop/cloud-status", methods=["GET"])
    def desktop_cloud_status():
        bases = []
        try:
            for cand in (cloud.active_base(), cloud.primary_base()):
                if cand:
                    bases.append(cand)
        except Exception:
            pass
        try:
            bases.extend(paths.cloud_bases())
        except Exception:
            pass
        seen = set()
        available = False
        for base in bases:
            base = str(base or "").rstrip("/")
            if not base or base in seen:
                continue
            seen.add(base)
            try:
                req = urllib.request.Request(
                    base + "/",
                    headers={"User-Agent": "EasyClassDesktop/1.0", "Accept": "text/html"},
                    method="GET",
                )
                with urllib.request.urlopen(req, timeout=4.0) as resp:
                    try:
                        resp.read(16)
                    except Exception:
                        pass
                    if 200 <= int(resp.status) < 500:
                        available = True
                        break
            except urllib.error.HTTPError as exc:
                # 4xx 说明云端可达
                if 400 <= int(exc.code) < 500:
                    available = True
                    break
            except Exception:
                continue
        return jsonify({"ok": True, "available": bool(available), "ts": time.time()})

    # ---------- 本地模式 API 代理 ----------
    @app.route(
        "/local-api/<path:subpath>",
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
    )
    def local_api_proxy(subpath):
        query = request.query_string.decode("utf-8", "replace")
        headers = {}
        ct = request.headers.get("Content-Type")
        if ct:
            headers["Content-Type"] = ct
        body = request.get_data(cache=False) or b""
        status, content_type, location, raw = _proxy_localdata(request.method, subpath, query, headers, body)
        return _raw_response(status, content_type, raw, location=location)

    # ---------- WebSocket 桥接 ----------
    for _sub in WS_SUBPATHS:
        def _make_cloud_ws(subpath=_sub):
            def _handler(ws):
                query = request.query_string.decode("utf-8", "replace")
                headers = {}
                try:
                    sess = easycore.cloud_session(timeout=4.0)
                    if sess and sess.get("session_id"):
                        headers["Cookie"] = f"{sess.get('cookie_name') or 'easycore_session'}={sess['session_id']}"
                except Exception:
                    pass
                _bridge_ws(ws, _cloud_ws_urls(subpath, query), headers=headers)
            return _handler

        def _make_local_ws(subpath=_sub):
            def _handler(ws):
                query = request.query_string.decode("utf-8", "replace")
                url = _local_ws_url(subpath, query)
                _bridge_ws(ws, [url] if url else [])
            return _handler

        cloud_fn = _make_cloud_ws()
        cloud_fn.__name__ = "ws_cloud_" + _sub.replace("/", "_")
        sock.route(f"/easycore/api/{_sub}")(cloud_fn)
        local_fn = _make_local_ws()
        local_fn.__name__ = "ws_local_" + _sub.replace("/", "_")
        sock.route(f"/local-api/{_sub}")(local_fn)

    return app


def start_http_server(tool_id: str):
    spec = TOOL_SPECS[tool_id]
    app = create_app(tool_id)
    last_error = None
    for attempt in range(4):
        if attempt == 0:
            try:
                port = easycore.allocate_port(tool_id)
            except Exception:
                port = 0
        else:
            port = 0
        try:
            server = make_server("127.0.0.1", int(port), app, threaded=True)
            actual_port = int(server.server_port)
            threading.Thread(target=server.serve_forever, name=f"{tool_id.lower()}-http", daemon=True).start()
            return server, actual_port
        except OSError as exc:
            last_error = exc
            time.sleep(0.2)
    raise RuntimeError(f"无法启动 {spec.get('title')} 本地服务: {last_error}")
