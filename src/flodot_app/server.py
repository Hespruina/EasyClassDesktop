"""易点（FloDot）设置入口本地服务（Flask）。

职责：
- 托管打包的 `web/` 静态设置页面（无外部 CDN 依赖）
- 配置读取/保存与展示窗预览：代理到 EasyClassWidgets 的 FloDot IPC（配置权威在 Widgets）
- 资产上传/读取：保存到 `<data>/flodot/assets/`
- 应用列表/图标、快捷操作、名单列表：代理到 EasyClassLauncher / 应用后端 IPC
- 打开账户中心：异步调用 Launcher
"""
import logging
import mimetypes
import re
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from flask import Flask, Response, jsonify, request
from werkzeug.serving import make_server

from easyclass_sdk import ipc, launcher, paths, widgets, winactions
from widgets_service.flodot import action_defs

log = logging.getLogger("flodot_app.server")

MAX_ASSET_SIZE = 20 * 1024 * 1024
ALLOWED_ASSET_EXTS = {
    "background": {"png", "jpg", "jpeg", "webp", "gif", "bmp"},
    "template_bg": {"png", "jpg", "jpeg", "webp", "gif", "bmp"},
    "image": {"png", "jpg", "jpeg", "webp", "gif", "bmp"},
    "svg": {"svg"},
    "icon": {"png", "jpg", "jpeg", "webp"},
    "font": {"ttf", "otf"},
}
_MIME_OVERRIDES = {
    ".html": "text/html",
    ".htm": "text/html",
    ".css": "text/css",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".ico": "image/x-icon",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
}
_ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def find_web_dir(app_root: Path) -> Path:
    root = Path(app_root)
    candidates = [root / "web"]
    try:
        candidates.append(root.parents[2] / "web")
    except Exception:
        pass
    module_web = Path(__file__).resolve().parent / "web"
    if module_web not in candidates:
        candidates.append(module_web)
    for cand in candidates:
        try:
            if (cand / "index.html").is_file():
                return cand
        except Exception:
            continue
    return candidates[0]


def assets_dir() -> Path:
    folder = paths.app_data_dir() / "flodot" / "assets"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _guess_content_type(path: Path) -> str:
    ext = path.suffix.lower()
    content_type = _MIME_OVERRIDES.get(ext)
    if not content_type:
        content_type, _ = mimetypes.guess_type(str(path))
        content_type = content_type or "application/octet-stream"
    if content_type.startswith("text/") or content_type in (
        "application/javascript",
        "application/json",
        "image/svg+xml",
    ):
        content_type += "; charset=utf-8"
    return content_type


def _safe_asset_path(root: Path, name: str):
    name = str(name or "")
    if not _ASSET_NAME_RE.match(name) or ".." in name:
        return None
    base = root.resolve()
    candidate = (base / name).resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        return None
    return candidate


def _json_error(status: int, message: str, **extra):
    payload = {"ok": False, "error": message}
    payload.update(extra)
    return jsonify(payload), int(status)


def create_app(web_dir: Path) -> Flask:
    web_dir = Path(web_dir)
    app = Flask(__name__, static_folder=None)
    try:
        app.json.ensure_ascii = False
        app.json.sort_keys = False
    except Exception:
        pass

    # ---------- 通用工具 ----------
    def _serve_web_file(rel: str):
        root = web_dir.resolve()
        try:
            candidate = (root / rel).resolve()
            candidate.relative_to(root)
        except Exception:
            return Response("Forbidden", status=403, mimetype="text/plain")
        if not candidate.is_file():
            return Response("Not Found", status=404, mimetype="text/plain")
        content_type = _guess_content_type(candidate)
        try:
            body = candidate.read_bytes()
        except OSError:
            return Response("Not Found", status=404, mimetype="text/plain")
        resp = Response(body, status=200, content_type=content_type)
        if candidate.suffix.lower() in (".html", ".htm"):
            resp.headers["Cache-Control"] = "no-store"
        else:
            resp.headers["Cache-Control"] = "no-cache"
        return resp

    def _widgets_proxy(method: str, params=None, timeout: float = 30.0):
        try:
            result = widgets.call(method, params or {}, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            log.warning("Widgets IPC %s 调用失败: %s", method, exc)
            return _json_error(503, f"EasyClassWidgets 不可用: {exc}")
        if not isinstance(result, dict):
            return _json_error(502, "EasyClassWidgets 响应异常")
        return jsonify(result), 200

    def _launcher_call(method: str, params=None, timeout: float = 10.0):
        try:
            result = launcher.call(method, params or {}, timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            log.warning("Launcher IPC %s 调用失败: %s", method, exc)
            return None, str(exc)
        return result, None

    def _launcher_backends():
        result, err = _launcher_call("backends.list", {}, timeout=10.0)
        if err is not None:
            return None, f"EasyClassLauncher 不可用: {err}"
        if not isinstance(result, dict) or result.get("ok") is False:
            message = result.get("error") if isinstance(result, dict) else None
            return None, str(message or "获取应用后端列表失败")
        backends = result.get("backends")
        return (backends if isinstance(backends, list) else []), None

    def _backend_port(backend: dict) -> int:
        try:
            port = int(backend.get("port") or 0)
        except Exception:
            port = 0
        if port > 0:
            return port
        app_id = str(backend.get("app_id") or "").strip().lower()
        runtime_name = str(backend.get("runtime_name") or f"backend_{app_id}")
        try:
            info = paths.read_runtime(runtime_name) or {}
            return int(info.get("port") or 0)
        except Exception:
            return 0

    def _launcher_http_base():
        try:
            info = paths.read_runtime("launcher")
        except Exception:
            info = None
        if not info:
            try:
                info = launcher.ensure(timeout=10.0)
            except Exception:
                info = None
        if not isinstance(info, dict):
            return None
        port = info.get("http_port")
        if not port:
            url = str(info.get("url") or "")
            if url:
                try:
                    port = urllib.parse.urlsplit(url).port
                except Exception:
                    port = None
        try:
            port = int(port or 0)
        except Exception:
            port = 0
        if port <= 0:
            return None
        return f"http://127.0.0.1:{port}"

    # ---------- 页面与静态资源 ----------
    @app.route("/", methods=["GET"])
    @app.route("/index.html", methods=["GET"])
    def index():
        return _serve_web_file("index.html")

    @app.route("/static/<path:subpath>", methods=["GET"])
    def static_files(subpath):
        return _serve_web_file(subpath)

    @app.route("/<path:subpath>", methods=["GET"])
    def web_files(subpath):
        if subpath.startswith("api/"):
            return _json_error(404, "Not Found")
        if (web_dir / subpath).is_dir():
            return _serve_web_file(str(Path(subpath) / "index.html"))
        return _serve_web_file(subpath)

    # ---------- 配置与预览（代理 Widgets） ----------
    @app.route("/api/flodot/config", methods=["GET"])
    def get_config():
        return _widgets_proxy("flodot.get_config", {}, timeout=30.0)

    @app.route("/api/flodot/config", methods=["PUT"])
    def put_config():
        draft = request.get_json(silent=True, force=True)
        if not isinstance(draft, dict):
            return jsonify(
                {"ok": False, "errors": [{"path": "", "message": "请求体不是合法的配置 JSON"}]}
            ), 400
        try:
            result = widgets.call("flodot.apply_config", {"config": draft}, timeout=60.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("Widgets apply_config 调用失败: %s", exc)
            return _json_error(503, f"EasyClassWidgets 不可用: {exc}")
        if not isinstance(result, dict):
            return _json_error(502, "EasyClassWidgets 响应异常")
        if result.get("ok") is False:
            return jsonify(result), 400
        return jsonify(result), 200

    @app.route("/api/flodot/preview-reveal", methods=["POST"])
    def preview_reveal():
        body = request.get_json(silent=True, force=True)
        template = body.get("template") if isinstance(body, dict) else None
        if not isinstance(template, dict):
            return jsonify(
                {"ok": False, "errors": [{"path": "template", "message": "缺少模板数据"}]}
            ), 400
        try:
            result = widgets.call("flodot.preview_reveal", {"template": template}, timeout=30.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("Widgets preview_reveal 调用失败: %s", exc)
            return _json_error(503, f"EasyClassWidgets 不可用: {exc}")
        if not isinstance(result, dict):
            return _json_error(502, "EasyClassWidgets 响应异常")
        if result.get("ok") is False:
            return jsonify(result), 400
        return jsonify(result), 200

    @app.route("/api/flodot/screen-info", methods=["GET"])
    def screen_info():
        return _widgets_proxy("flodot.get_screen_info", {}, timeout=10.0)

    # ---------- 资产上传与读取 ----------
    @app.route("/api/flodot/assets", methods=["POST"])
    def upload_asset():
        kind = str(request.args.get("kind") or "").strip().lower()
        allowed = ALLOWED_ASSET_EXTS.get(kind)
        if not allowed:
            return _json_error(400, "未知的资产类型")
        upload = request.files.get("file")
        if upload is None:
            return _json_error(400, "缺少上传文件")
        filename = str(upload.filename or "")
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if not ext or ext not in allowed:
            return _json_error(
                400,
                f"不支持的文件格式（允许：{'/'.join(sorted(allowed))}）",
            )
        data = upload.read(MAX_ASSET_SIZE + 1)
        if len(data) > MAX_ASSET_SIZE:
            return _json_error(400, "文件过大（最大 20MB）")
        folder = assets_dir()
        for _ in range(8):
            name = f"{uuid.uuid4().hex[:8]}.{ext}"
            target = folder / name
            if not target.exists():
                break
        else:
            return _json_error(500, "无法生成资产文件名")
        try:
            target.write_bytes(data)
        except OSError as exc:
            log.exception("保存资产文件失败: %s", target)
            return _json_error(500, f"保存资产文件失败: {exc}")
        return jsonify({
            "ok": True,
            "asset": name,
            "url": f"/api/flodot/assets/{name}",
        })

    @app.route("/api/flodot/assets/<path:asset>", methods=["GET"])
    def get_asset(asset):
        target = _safe_asset_path(assets_dir(), asset)
        if target is None:
            return _json_error(404, "Not Found")
        if not target.is_file():
            return _json_error(404, "资产不存在")
        try:
            body = target.read_bytes()
        except OSError:
            return _json_error(404, "资产不存在")
        resp = Response(body, status=200, content_type=_guess_content_type(target))
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    # ---------- 应用列表与图标（代理 Launcher） ----------
    @app.route("/api/flodot/apps", methods=["GET"])
    def list_apps():
        result, err = _launcher_call("apps.list", {}, timeout=10.0)
        if err is not None:
            return _json_error(503, f"EasyClassLauncher 不可用: {err}")
        if not isinstance(result, dict) or result.get("ok") is False:
            message = result.get("error") if isinstance(result, dict) else None
            return _json_error(502, str(message or "获取应用列表失败"))
        apps = []
        for item in result.get("apps") or []:
            if not isinstance(item, dict):
                continue
            app_id = str(item.get("id") or "").strip()
            if not app_id:
                continue
            apps.append({
                "id": app_id,
                "name": str(item.get("name") or app_id),
                "icon_url": "/api/flodot/apps/" + urllib.parse.quote(app_id, safe="") + "/icon",
            })
        return jsonify({"ok": True, "apps": apps})

    @app.route("/api/flodot/apps/<app_id>/icon", methods=["GET"])
    def app_icon(app_id):
        base = _launcher_http_base()
        if not base:
            return _json_error(404, "应用图标不存在")
        url = base + "/api/launcher/app_icon/" + urllib.parse.quote(str(app_id), safe="")
        try:
            req = urllib.request.Request(url, headers={"Accept": "image/*"}, method="GET")
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                data = resp.read()
                content_type = resp.headers.get("Content-Type") or ""
        except urllib.error.HTTPError:
            return _json_error(404, "应用图标不存在")
        except Exception as exc:  # noqa: BLE001
            log.warning("获取应用图标失败 %s: %s", app_id, exc)
            return _json_error(404, "应用图标不存在")
        if not data:
            return _json_error(404, "应用图标不存在")
        resp = Response(data, status=200, content_type=content_type or "image/png")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    # ---------- 快捷操作与后端名单 ----------
    @app.route("/api/flodot/shortcuts", methods=["GET"])
    def list_shortcuts():
        backends, err = _launcher_backends()
        if err is not None:
            return _json_error(503, err)
        shortcuts = []
        backend_status = []
        for backend in backends:
            if not isinstance(backend, dict):
                continue
            app_id = str(backend.get("app_id") or "")
            app_name = str(backend.get("app_name") or app_id)
            package_id = str(backend.get("package_id") or app_id)
            alive = bool(backend.get("alive"))
            entry = {"app_id": app_id, "app_name": app_name, "alive": alive, "error": None}
            if not alive:
                entry["error"] = "后台服务未运行"
                backend_status.append(entry)
                continue
            port = _backend_port(backend)
            if port <= 0:
                entry["error"] = "后台服务端口不可用"
                backend_status.append(entry)
                continue
            try:
                result = ipc.rpc_call(port, "shortcuts.list", {}, timeout=3.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("后端 %s shortcuts.list 调用失败: %s", app_id, exc)
                entry["error"] = f"快捷操作获取失败: {exc}"
                backend_status.append(entry)
                continue
            if not isinstance(result, dict) or result.get("ok") is False:
                message = result.get("error") if isinstance(result, dict) else None
                entry["error"] = str(message or "后台服务响应异常")
                backend_status.append(entry)
                continue
            result_app_id = str(result.get("app_id") or app_id)
            result_app_name = str(result.get("app_name") or app_name)
            raw_shortcuts = result.get("shortcuts")
            for shortcut in raw_shortcuts if isinstance(raw_shortcuts, list) else []:
                if not isinstance(shortcut, dict):
                    continue
                shortcut_id = str(shortcut.get("id") or "").strip()
                if not shortcut_id:
                    continue
                schema = shortcut.get("params_schema")
                shortcuts.append({
                    "app_id": result_app_id,
                    "app_name": result_app_name,
                    "package_id": package_id,
                    "id": shortcut_id,
                    "name": str(shortcut.get("name") or shortcut_id),
                    "description": str(shortcut.get("description") or ""),
                    "icon": shortcut.get("icon"),
                    "params_schema": schema if isinstance(schema, list) else [],
                })
            backend_status.append(entry)
        return jsonify({"ok": True, "shortcuts": shortcuts, "backends": backend_status})

    @app.route("/api/flodot/backends/<app_id>/rosters", methods=["GET"])
    def backend_rosters(app_id):
        source = str(request.args.get("source") or "").strip().lower()
        if source not in ("local", "cloud"):
            return jsonify({"ok": False, "code": "bad_params", "error": "参数不完整或格式错误"}), 400
        backends, err = _launcher_backends()
        if err is not None:
            return jsonify({"ok": False, "code": "backend_unavailable", "error": err}), 503
        target = None
        for backend in backends:
            if isinstance(backend, dict) and str(backend.get("app_id") or "").lower() == str(app_id).lower():
                target = backend
                break
        if target is None:
            return jsonify({"ok": False, "code": "backend_not_found", "error": f"未找到应用后端: {app_id}"}), 503
        if not target.get("alive"):
            return jsonify({"ok": False, "code": "backend_unavailable", "error": "应用后台服务未运行"}), 503
        port = _backend_port(target)
        if port <= 0:
            return jsonify({"ok": False, "code": "backend_unavailable", "error": "应用后台服务端口不可用"}), 503
        try:
            result = ipc.rpc_call(port, "rosters.list", {"source": source}, timeout=40.0)
        except Exception as exc:  # noqa: BLE001
            log.warning("后端 %s rosters.list 调用失败: %s", app_id, exc)
            return jsonify({"ok": False, "code": "backend_unavailable", "error": f"应用后台服务不可用: {exc}"}), 503
        if not isinstance(result, dict):
            return jsonify({"ok": False, "code": "backend_unavailable", "error": "应用后台服务响应异常"}), 502
        return jsonify(result), 200

    # ---------- 打开账户中心 ----------
    @app.route("/api/flodot/open-account", methods=["POST"])
    def open_account():
        def _run():
            try:
                launcher.call("easycore.open", {}, timeout=40.0)
            except Exception as exc:  # noqa: BLE001
                log.warning("打开账户中心失败: %s", exc)

        threading.Thread(target=_run, name="flodot-open-account", daemon=True).start()
        return jsonify({"ok": True})

    # ---------- 系统操作 / 打开文件辅助 ----------
    @app.route("/api/flodot/system-actions", methods=["GET"])
    def system_actions():
        return jsonify({
            "ok": True,
            "actions": action_defs.SYSTEM_ACTIONS,
            "network_schemes": list(winactions.NETWORK_SCHEMES),
        })

    @app.route("/api/flodot/system-icon/<system_id>", methods=["GET"])
    def system_icon(system_id):
        sid = str(system_id or "").strip()
        allowed = set(action_defs.SYSTEM_ACTIONS_BY_ID.keys()) | {"generic_file"}
        if sid not in allowed:
            return _json_error(404, "图标不存在")
        path = paths.resources_dir() / "system_icons" / f"{sid}.svg"
        if not path.is_file():
            return _json_error(404, "图标不存在")
        try:
            data = path.read_bytes()
        except OSError:
            return _json_error(404, "图标不存在")
        resp = Response(data, status=200, mimetype="image/svg+xml")
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @app.route("/api/flodot/dialog/file", methods=["POST"])
    def dialog_file():
        body = request.get_json(silent=True) or {}
        title = str(body.get("title") or "选择文件")
        try:
            result = widgets.call(
                "open_file_dialog",
                {"title": title, "directory": "", "filters": "所有文件 (*.*)"},
                timeout=610.0,
            )
        except Exception as exc:  # noqa: BLE001
            return _json_error(503, f"打开文件选择框失败：{exc}")
        return jsonify({"ok": True, "path": (result or {}).get("path")})

    @app.route("/api/flodot/dialog/folder", methods=["POST"])
    def dialog_folder():
        body = request.get_json(silent=True) or {}
        title = str(body.get("title") or "选择文件夹")
        try:
            result = widgets.call(
                "open_folder_dialog",
                {"title": title, "directory": ""},
                timeout=610.0,
            )
        except Exception as exc:  # noqa: BLE001
            return _json_error(503, f"打开文件夹选择框失败：{exc}")
        return jsonify({"ok": True, "path": (result or {}).get("path")})

    @app.route("/api/flodot/admin/autostart", methods=["POST"])
    def admin_autostart():
        body = request.get_json(silent=True) or {}
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            return _json_error(400, "缺少 enabled 参数")
        result, err = _launcher_call("admin.autostart.set", {"enabled": enabled}, timeout=3600.0)
        if err is not None:
            return _json_error(400, err)
        if not isinstance(result, dict) or result.get("ok") is False:
            msg = result.get("error") if isinstance(result, dict) else None
            return _json_error(400, str(msg or "更新管理员自启失败"))
        return jsonify(result), 200

    @app.route("/api/flodot/admin/state", methods=["GET"])
    def admin_state():
        result, err = _launcher_call("admin.state", {}, timeout=10.0)
        if err is not None:
            return _json_error(503, err)
        if not isinstance(result, dict):
            return _json_error(502, "管理员状态响应异常")
        return jsonify(result), 200

    # ---------- 字体列表（代理 Widgets） ----------
    @app.route("/api/flodot/fonts", methods=["GET"])
    def list_fonts():
        return _widgets_proxy("flodot.list_fonts", {}, timeout=30.0)

    return app


def create_server(address, web_dir: Path):
    app = create_app(web_dir)
    return make_server(address[0], int(address[1]), app, threaded=True)
