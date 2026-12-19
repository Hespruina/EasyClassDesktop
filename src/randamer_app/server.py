"""易点名（Randamer）应用本地服务（仅使用 Python 标准库）。

定位：只是本地 UI 宿主与透明传输层，**不替代云端 EasyCore**：
- 静态资源：托管应用内打包的 randamer 前端文件
- `/api/user/info`、`/api/logout`、`/login`：读取/操作本地 EasyCore 的登录态
- 其他 `/api/*`：透明 HTTP 反向代理到云端 EasyCore（code、云名单等业务仍以云端为准）
- 遥控/云名单 WebSocket 不经过本地：前端适配脚本让 WebSocket 直连云端
- 脱机时仅关闭启动遮罩，本地名单点名可用；不生成 code、不伪造云端响应
"""
import base64
import json
import logging
import mimetypes
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from easyclass_sdk import cloud, easycore, paths

log = logging.getLogger("randamer_app")

GUEST_USER = {
    "user_id": 0,
    "id": 0,
    "name": "游客",
    "username": "guest",
    "email": None,
    "avatar_url": None,
    "is_guest": True,
    "is_sub": False,
}

ADAPTER_JS_TEMPLATE = """
(function(){
  window.__EASYCLASS_APP__ = true;
  window.__EASYCLASS_CLOUD_WS_BASES__ = __WS_BASES__;
  window.__EASYCLASS_CLOUD_ORIGINS__ = __ORIGINS__;
  window.__EASYCLASS_CLOUD_INDEX__ = 0;
  window.__EASYCLASS_CLOUD_WS_BASE__ = __WS_BASE__;
  window.__EASYCLASS_CLOUD_ORIGIN__ = __CLOUD_ORIGIN__;
  window.__EASYCLASS_WS_OPEN__ = false;

  function syncCloudBase(){
    var bases = window.__EASYCLASS_CLOUD_WS_BASES__ || [];
    if (!bases.length) return;
    var idx = (Number(window.__EASYCLASS_CLOUD_INDEX__) || 0) % bases.length;
    window.__EASYCLASS_CLOUD_WS_BASE__ = bases[idx];
    var origins = window.__EASYCLASS_CLOUD_ORIGINS__ || [];
    if (origins.length) window.__EASYCLASS_CLOUD_ORIGIN__ = origins[idx % origins.length];
  }
  function rotateCloudBase(){
    var bases = window.__EASYCLASS_CLOUD_WS_BASES__ || [];
    if (bases.length > 1) {
      window.__EASYCLASS_CLOUD_INDEX__ = ((Number(window.__EASYCLASS_CLOUD_INDEX__) || 0) + 1) % bases.length;
    }
    syncCloudBase();
  }
  syncCloudBase();

  // 记录 WebSocket 是否已连上云端（仅用于离线提示，不改变连接目标）；
  // 主云端连接失败时自动轮换到备用云端，下次重连走备用地址
  try {
    var NativeWS = window.WebSocket;
    if (NativeWS) {
      var ECWebSocket = function(url, protocols){
        var sock = protocols === undefined ? new NativeWS(url) : new NativeWS(url, protocols);
        sock.__easyclassOpened = false;
        sock.addEventListener('open', function(){
          sock.__easyclassOpened = true;
          window.__EASYCLASS_WS_OPEN__ = true;
        });
        sock.addEventListener('close', function(){
          window.__EASYCLASS_WS_OPEN__ = false;
          if (!sock.__easyclassOpened) rotateCloudBase();
        });
        return sock;
      };
      ECWebSocket.prototype = NativeWS.prototype;
      ['CONNECTING','OPEN','CLOSING','CLOSED'].forEach(function(k){ ECWebSocket[k] = NativeWS[k]; });
      window.WebSocket = ECWebSocket;
    }
  } catch(e) {}

  // 遥控/云名单 WebSocket：桌面端优先连接本地 EasyCore 常驻中继（复用其云端长连接），在线模式直连云端
  window.getWsUrl = function(params){
    var query = new URLSearchParams(params || {}).toString();
    if (window.__EASYCLASS_LOCAL_WS_URL__) {
      return window.__EASYCLASS_LOCAL_WS_URL__ + (query ? '?' + query : '');
    }
    return window.__EASYCLASS_CLOUD_WS_BASE__ + '/api/randamer/ws' + (query ? '?' + query : '');
  };

  // 原生能力桥接自检
  function markBridge(){
    if (window.easyclass && !window.__EASYCLASS_BRIDGE_OK__) {
      try {
        window.easyclass.call('ping', {}).then(function(res){
          if (res && res.ok) { window.__EASYCLASS_BRIDGE_OK__ = true; }
        }).catch(function(){});
      } catch(e) {}
    }
  }
  markBridge();
  window.addEventListener('easyclassready', markBridge);
  window.addEventListener('pywebviewready', markBridge);

  // 脱机可用：不强制获得 code 或连接云端；云端不可达时自动关闭启动遮罩
  function offlineFallback(){
    setTimeout(function(){
      try {
        var overlay = document.getElementById('loadingOverlay');
        if (!overlay || overlay.classList.contains('hidden')) return;
        var codeEl = document.getElementById('yuanchengma');
        var code = codeEl ? (codeEl.textContent || '').trim() : '';
        if (code || window.__EASYCLASS_WS_OPEN__) return;
        overlay.classList.add('hidden');
        var qr = document.querySelector('.erweimacontaner');
        if (qr) qr.classList.add('hidden');
        var status = document.getElementById('statusText');
        if (status) {
          status.textContent = '离线模式 · 本地可用';
          status.classList.add('disconnected');
        }
      } catch(e) {}
    }, 3600);
  }
  if (document.readyState === 'complete') { offlineFallback(); }
  else { window.addEventListener('load', offlineFallback); }
})();
"""


def find_randamer_dir(app_root: Path) -> Path:
    candidates = [app_root / "randamer"]
    try:
        candidates.append(app_root.parents[2] / "randamer")
    except Exception:
        pass
    for cand in candidates:
        if (cand / "index.html").exists():
            return cand
    return candidates[0]


# ---------- 用户上传的背景音乐（桌面端存 EasyClassDesktop 数据目录） ----------
# 目录：<EasyClassDesktop 数据目录>/data/randamer/music
MUSIC_ROLES = ("idle", "draw")
MUSIC_MAX_BYTES = 200 * 1024 * 1024
MUSIC_ALLOWED_EXTS = {".mp3", ".wav", ".ogg", ".oga", ".m4a", ".aac", ".flac", ".opus", ".webm"}
MUSIC_EXT_BY_MIME = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/ogg": ".ogg",
    "audio/oga": ".oga",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/aac": ".aac",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/opus": ".opus",
    "audio/webm": ".webm",
}


def music_dir() -> Path:
    p = paths.app_data_dir() / "randamer" / "music"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _music_library_path() -> Path:
    return music_dir() / "library.json"


def load_music_library() -> dict:
    data = paths.read_json(_music_library_path(), {})
    tracks = data.get("tracks") if isinstance(data, dict) else None
    if not isinstance(tracks, dict):
        tracks = {}
    return {"tracks": tracks}


def save_music_library(data: dict) -> None:
    paths.write_json_atomic(_music_library_path(), data)


def _safe_music_file(name, folder: Path):
    if not isinstance(name, str) or not name:
        return None
    candidate = (folder / Path(name).name).resolve()
    try:
        candidate.relative_to(folder.resolve())
    except ValueError:
        return None
    return candidate


def music_track_info(role: str, library: dict):
    entry = (library.get("tracks") or {}).get(role)
    if not isinstance(entry, dict):
        return None
    folder = music_dir()
    path = _safe_music_file(entry.get("file") or "", folder)
    if path is None or not path.is_file():
        return None
    try:
        size = path.stat().st_size
    except OSError:
        return None
    if size <= 0:
        return None
    return {
        "name": str(entry.get("name") or path.name),
        "size": size,
        "type": str(entry.get("type") or "audio/mpeg"),
        "updatedAt": int(entry.get("updatedAt") or 0),
        "file": path.name,
    }


def music_public_tracks(library: dict) -> dict:
    out = {}
    for role in MUSIC_ROLES:
        info = music_track_info(role, library)
        if info:
            info = {k: info[k] for k in ("name", "size", "type", "updatedAt")}
        out[role] = info
    return out


class CloudProxy:
    """所有云端 API 请求均转交本地 EasyCore 代为请求云端。

    本地 EasyCore 通过专用 app WebSocket 长连接把请求发往云端执行（低延迟），
    同时由云端会话鉴权；连接不可用时本地 EasyCore 内部会自动回退 HTTP 并切换主备地址。
    """

    def __init__(self, cloud_base: str):
        self.cloud_base = cloud_base.rstrip("/")

    def request(self, method: str, subpath: str, query: str, headers_in, body):
        content_type = headers_in.get("Content-Type") if headers_in else None
        payload = {
            "method": method.upper(),
            "path": "/api/" + subpath.lstrip("/"),
            "query": query or "",
            "headers": {"Content-Type": content_type} if content_type else {},
            "body_b64": base64.b64encode(body or b"").decode("ascii"),
        }
        try:
            url = easycore.base_url() + "/api/cloud/forward"
        except Exception as exc:  # noqa: BLE001
            return 503, "application/json; charset=utf-8", None, json.dumps(
                {"success": False, "error": f"本地 EasyCore 不可用: {exc}"}, ensure_ascii=False
            ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=35.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                data = json.loads(exc.read().decode("utf-8"))
            except Exception:
                data = {"success": False, "error": f"本地 EasyCore 返回 HTTP {exc.code}"}
        except Exception as exc:  # noqa: BLE001
            return 502, "application/json; charset=utf-8", None, json.dumps(
                {"success": False, "error": f"本地 EasyCore 请求失败: {exc}"}, ensure_ascii=False
            ).encode("utf-8")
        if not isinstance(data, dict) or not data.get("success"):
            err = (data or {}).get("error") if isinstance(data, dict) else "云端请求失败"
            err = err or "云端请求失败"
            status = 504 if "超时" in err else 502
            return status, "application/json; charset=utf-8", None, json.dumps(
                {"success": False, "error": err}, ensure_ascii=False
            ).encode("utf-8")
        status = int(data.get("status") or 502)
        resp_headers = data.get("headers") or {}
        resp_content_type = resp_headers.get("Content-Type") or "application/json"
        location = resp_headers.get("Location")
        try:
            resp_body = base64.b64decode(data.get("body_b64") or "")
        except Exception:
            resp_body = b""
        return status, resp_content_type, location, resp_body


class RandamerServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, randamer_dir: Path, cloud_base: str):
        super().__init__(address, RandamerRequestHandler)
        self.randamer_dir = Path(randamer_dir)
        primary = (cloud_base or "").rstrip("/")
        bases = cloud.bases()
        if primary and primary not in bases:
            bases = [primary] + bases
        if not bases and primary:
            bases = [primary]
        self.cloud_bases = bases
        self.cloud_base = bases[0] if bases else primary
        self.cloud_proxy = CloudProxy(self.cloud_base)
        self.cloud_origins = []
        self.cloud_ws_bases = []
        for base in bases:
            parsed = urllib.parse.urlsplit(base)
            self.cloud_origins.append(f"{parsed.scheme}://{parsed.netloc}")
            ws_scheme = "wss" if parsed.scheme == "https" else "ws"
            self.cloud_ws_bases.append(f"{ws_scheme}://{parsed.netloc}{parsed.path.rstrip('/')}")
        self.cloud_origin = self.cloud_origins[0] if self.cloud_origins else ""
        self.cloud_ws_base = self.cloud_ws_bases[0] if self.cloud_ws_bases else ""
        self.cloud_host = urllib.parse.urlsplit(self.cloud_base).netloc if self.cloud_base else ""
        adapter = ADAPTER_JS_TEMPLATE.replace("__WS_BASES__", json.dumps(self.cloud_ws_bases))
        adapter = adapter.replace("__ORIGINS__", json.dumps(self.cloud_origins))
        adapter = adapter.replace("__WS_BASE__", json.dumps(self.cloud_ws_base))
        adapter = adapter.replace("__CLOUD_ORIGIN__", json.dumps(self.cloud_origin))
        self.adapter_js = adapter.encode("utf-8")
        env_values = {
            "__EASYCLASS_DESKTOP__": True,
            "__EASYCLASS_APP__": True,
            "__EASYCLASS_CLOUD_WS_BASES__": self.cloud_ws_bases,
            "__EASYCLASS_CLOUD_ORIGINS__": self.cloud_origins,
            "__EASYCLASS_CLOUD_WS_BASE__": self.cloud_ws_base,
            "__EASYCLASS_CLOUD_ORIGIN__": self.cloud_origin,
        }
        env_script = "<script>" + "".join(
            f"window.{key}={json.dumps(value, ensure_ascii=False)};"
            for key, value in env_values.items()
        ) + "</script>"
        self.env_script = env_script


class RandamerRequestHandler(BaseHTTPRequestHandler):
    server_version = "EasyClassRandamer/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003
        log.debug("http: " + fmt, *args)

    # ---------- 响应工具 ----------
    def _send(self, status: int, body: bytes, content_type: str, extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _send_json(self, status: int, data):
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    # ---------- HTML / 脚本改写 ----------
    def _html_bytes(self, path: Path) -> bytes:
        html = path.read_text(encoding="utf-8")
        srv = self.server
        # 桌面环境标记必须在页面脚本执行前注入，H5 据此切换为 EasyClassDesktop 模式
        if "window.__EASYCLASS_DESKTOP__" not in html:
            relay_ws = ""
            try:
                info = paths.read_runtime("easycore") or {}
                if info.get("port"):
                    relay_ws = f"ws://127.0.0.1:{int(info['port'])}/api/randamer/relay-ws"
            except Exception:
                relay_ws = ""
            env_script = srv.env_script[:-len("</script>")] + (
                f"window.__EASYCLASS_LOCAL_WS_URL__={json.dumps(relay_ws, ensure_ascii=False)};</script>"
            )
            if "<head>" in html:
                html = html.replace("<head>", "<head>\n" + env_script, 1)
            else:
                html = env_script + "\n" + html
        inject = '<script src="/__easyclass/adapter.js"></script>'
        if inject not in html:
            if "</body>" in html:
                html = html.replace("</body>", inject + "\n</body>", 1)
            else:
                html += inject
        # 扫码遥控页面仍指向云端（电话端从云端访问），云端不可达时不影响本地点名
        html = html.replace(
            "https://easyclass.zhrhello.top/randamer/phone/index.html",
            f"{srv.cloud_origin}/randamer/phone/index.html",
        )
        html = html.replace("https://easyclass.zhrhello.top/easycore/", "/")
        return html.encode("utf-8")

    def _script_js_bytes(self) -> bytes:
        srv = self.server
        path = srv.randamer_dir / "js" / "script.js"
        text = path.read_text(encoding="utf-8")
        # API 请求走本地透明代理（云端为唯一业务来源）
        text = text.replace("https://easyclass.zhrhello.top/easycore/", "/")
        # 二维码里的手机端页面地址指向云端站点（不是 127.0.0.1）
        text = text.replace(
            "https://${window.location.host}/randamer/phone/index.html?code=${yuanchengma}",
            "${window.__EASYCLASS_CLOUD_ORIGIN__}/randamer/phone/index.html?code=${yuanchengma}",
        )
        return text.encode("utf-8")

    # ---------- 本地 EasyCore 账号 ----------
    def _local_user(self):
        try:
            easycore.ensure()
            info = paths.read_runtime("easycore") or {}
            url = f"http://127.0.0.1:{int(info['port'])}/api/user/info"
            with urllib.request.urlopen(url, timeout=35.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            user = data.get("user") if isinstance(data, dict) else None
            if isinstance(user, dict):
                return user
        except Exception:
            pass
        return dict(GUEST_USER)

    def _local_logout(self):
        try:
            info = easycore.ensure()
            url = f"http://127.0.0.1:{int(info['port'])}/api/auth/logout"
            req = urllib.request.Request(
                url,
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=35.0):
                pass
        except Exception:
            pass

    # ---------- 本地背景音乐（用户自行上传） ----------
    def _local_music_library(self):
        library = load_music_library()
        self._send_json(200, {
            "success": True,
            "desktop": True,
            "dir": str(music_dir()),
            "tracks": music_public_tracks(library),
        })

    def _local_music_file(self, role: str):
        if role not in MUSIC_ROLES:
            return self._send_json(404, {"success": False, "error": "未知的音乐角色"})
        library = load_music_library()
        info = music_track_info(role, library)
        if not info:
            return self._send_json(404, {"success": False, "error": "尚未上传该音乐"})
        path = music_dir() / info["file"]
        try:
            body = path.read_bytes()
        except OSError:
            return self._send_json(404, {"success": False, "error": "音乐文件不存在"})
        mime = info["type"] or mimetypes.guess_type(str(path))[0] or "audio/mpeg"
        return self._send(200, body, mime)

    def _local_music_upload(self, role: str):
        if role not in MUSIC_ROLES:
            return self._send_json(404, {"success": False, "error": "未知的音乐角色"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._send_json(400, {"success": False, "error": "音频文件为空，请选择有效的音频文件"})
        if length > MUSIC_MAX_BYTES:
            return self._send_json(413, {"success": False, "error": "音频文件过大（上限 200 MB）"})
        raw_name = self.headers.get("X-File-Name") or ""
        try:
            name = urllib.parse.unquote(raw_name).strip()
        except Exception:
            name = raw_name.strip()
        name = Path(name.replace("\\", "/")).name.strip() or f"{role}.mp3"
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        ext = Path(name).suffix.lower()
        if ext not in MUSIC_ALLOWED_EXTS:
            ext = MUSIC_EXT_BY_MIME.get(content_type, "")
        if ext not in MUSIC_ALLOWED_EXTS:
            return self._send_json(415, {
                "success": False,
                "error": "不支持的音频格式（支持 MP3 / WAV / OGG / M4A / AAC / FLAC / OPUS / WEBM）",
            })
        if not content_type.startswith("audio/"):
            content_type = mimetypes.types_map.get(ext) or "audio/mpeg"
        if Path(name).suffix.lower() not in MUSIC_ALLOWED_EXTS:
            name = Path(name).stem + ext
        display_name = name[:200]

        folder = music_dir()
        target = folder / f"{role}{ext}"
        tmp = folder / f".{role}.{int(time.time() * 1000)}.upload.tmp"
        try:
            remaining = length
            with open(tmp, "wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            if remaining != 0 or tmp.stat().st_size <= 0:
                raise IOError("上传中断或文件为空")
            tmp.replace(target)
            # 清理该角色此前留下的其它扩展名文件
            for candidate in folder.glob(f"{role}.*"):
                if candidate != target and candidate.suffix.lower() in MUSIC_ALLOWED_EXTS:
                    try:
                        candidate.unlink()
                    except OSError:
                        pass
            library = load_music_library()
            tracks = library.setdefault("tracks", {})
            tracks[role] = {
                "file": target.name,
                "name": display_name,
                "type": content_type,
                "size": target.stat().st_size,
                "updatedAt": int(time.time() * 1000),
            }
            save_music_library(library)
        except Exception as exc:  # noqa: BLE001
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            log.warning("保存本地音乐失败 %s: %s", role, exc)
            return self._send_json(500, {"success": False, "error": f"保存音乐失败: {exc}"})
        info = music_track_info(role, library)
        public = {k: info[k] for k in ("name", "size", "type", "updatedAt")} if info else None
        return self._send_json(200, {"success": True, "track": public, "dir": str(folder)})

    def _local_music_delete(self, role: str):
        if role not in MUSIC_ROLES:
            return self._send_json(404, {"success": False, "error": "未知的音乐角色"})
        library = load_music_library()
        tracks = library.setdefault("tracks", {})
        entry = tracks.pop(role, None)
        folder = music_dir()
        if isinstance(entry, dict):
            path = _safe_music_file(entry.get("file") or "", folder)
            if path is not None:
                try:
                    if path.is_file():
                        path.unlink()
                except OSError as exc:
                    log.warning("删除本地音乐失败 %s: %s", role, exc)
        for candidate in folder.glob(f"{role}.*"):
            if candidate.suffix.lower() in MUSIC_ALLOWED_EXTS:
                try:
                    candidate.unlink()
                except OSError:
                    pass
        save_music_library(library)
        return self._send_json(200, {"success": True})

    # ---------- 路由分发 ----------
    def do_GET(self):  # noqa: N802
        self._dispatch("GET")

    def do_HEAD(self):  # noqa: N802
        self._dispatch("HEAD")

    def do_POST(self):  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self):  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self):  # noqa: N802
        self._dispatch("DELETE")

    def do_PATCH(self):  # noqa: N802
        self._dispatch("PATCH")

    def _dispatch(self, method: str):
        srv = self.server
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = parsed.query
        try:
            if method in ("GET", "HEAD"):
                if path in ("/", "/index.html"):
                    return self._send(200, self._html_bytes(srv.randamer_dir / "index.html"), "text/html; charset=utf-8")
                if path in ("/phone", "/phone/", "/phone/index.html"):
                    return self._send(200, self._html_bytes(srv.randamer_dir / "phone" / "index.html"), "text/html; charset=utf-8")
                if path in ("/upload_names", "/upload_names/", "/upload_names/index.html"):
                    return self._send(200, self._html_bytes(srv.randamer_dir / "upload_names" / "index.html"), "text/html; charset=utf-8")
                if path == "/__easyclass/adapter.js":
                    return self._send(200, srv.adapter_js, "application/javascript; charset=utf-8")
                if path == "/js/script.js":
                    return self._send(200, self._script_js_bytes(), "application/javascript; charset=utf-8")
                if path == "/login":
                    try:
                        easycore.ensure()
                        target = f"http://127.0.0.1:{int((paths.read_runtime('easycore') or {})['port'])}/account.html"
                    except Exception:
                        target = "http://127.0.0.1/"
                    return self._send(302, b"", "text/plain; charset=utf-8", {"Location": target})
                if path == "/api/user/info":
                    return self._send_json(200, {"success": True, "user": self._local_user()})
                if path == "/api/user":
                    return self._send_json(200, self._local_user())
                if path == "/api/local-music/library":
                    return self._local_music_library()
                if path.startswith("/api/local-music/file/"):
                    return self._local_music_file(path[len("/api/local-music/file/"):])
                if path == "/api/local-lists" or path.startswith("/api/local-lists/"):
                    return self._local_easycore_proxy("GET" if method == "GET" else "HEAD", path, query, b"")
                if path == "/api/randamer/ws":
                    # 本地不提供 WebSocket 服务；前端适配脚本已让 WS 直连云端 EasyCore
                    return self._send_json(404, {"success": False, "error": "WebSocket 直连云端，本地不提供"})
                if path in ("/api/prefixes", "/api/prefixes/default"):
                    # 前缀统一走本地 EasyCore（云端优先 + 本地缓存回退，全桌面共用）
                    local_path = (
                        "/api/local-prefixes"
                        if path == "/api/prefixes"
                        else "/api/local-prefixes/default"
                    )
                    return self._local_easycore_proxy("GET" if method == "GET" else "HEAD", local_path, query, b"")
                if path.startswith("/api/"):
                    return self._proxy("GET" if method == "GET" else "HEAD", path[5:], query, b"")
                return self._static(path)
            else:
                if path.startswith("/api/local-music/file/"):
                    role = path[len("/api/local-music/file/"):]
                    if method in ("PUT", "POST"):
                        return self._local_music_upload(role)
                    if method == "DELETE":
                        return self._local_music_delete(role)
                    return self._send_json(405, {"success": False, "error": "不支持的请求方法"})
                body = self._read_body()
                if path == "/api/logout":
                    self._local_logout()
                    return self._send_json(200, {"success": True})
                if path == "/api/local-lists" or path.startswith("/api/local-lists/"):
                    return self._local_easycore_proxy(method, path, query, body)
                if path == "/api/randamer/ws":
                    return self._send_json(404, {"success": False, "error": "WebSocket 直连云端，本地不提供"})
                if path.startswith("/api/"):
                    return self._proxy(method, path[5:], query, body)
                return self._send_json(404, {"success": False, "error": "Not Found"})
        except Exception as exc:  # noqa: BLE001
            log.exception("请求处理失败 %s %s", method, self.path)
            try:
                self._send_json(500, {"success": False, "error": f"local proxy error: {exc}"})
            except Exception:
                pass

    def _proxy(self, method: str, subpath: str, query: str, body: bytes):
        srv = self.server
        status, content_type, location, data = srv.cloud_proxy.request(
            method, subpath, query, self.headers, body
        )
        extra = {"Location": location} if location else None
        self._send(status, data, content_type, extra)

    def _local_easycore_proxy(self, method: str, path: str, query: str, body: bytes):
        """本地名单等数据存放在本地 EasyCore，直接转发给本机 EasyCore 处理。"""
        try:
            info = easycore.ensure()
            port = int(info["port"])
        except Exception as exc:  # noqa: BLE001
            return self._send_json(503, {"success": False, "error": f"本地 EasyCore 不可用: {exc}"})
        url = f"http://127.0.0.1:{port}{path}"
        if query:
            url += "?" + query
        headers = {"Accept": "application/json"}
        content_type = self.headers.get("Content-Type")
        if content_type:
            headers["Content-Type"] = content_type
        data = body if method not in ("GET", "HEAD") else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=20.0) as resp:
                resp_body = resp.read()
                status = resp.status
                resp_type = resp.headers.get("Content-Type") or "application/json; charset=utf-8"
                location = resp.headers.get("Location")
                disposition = resp.headers.get("Content-Disposition")
        except urllib.error.HTTPError as exc:
            resp_body = exc.read()
            status = exc.code
            resp_type = exc.headers.get("Content-Type") or "application/json; charset=utf-8"
            location = exc.headers.get("Location")
            disposition = exc.headers.get("Content-Disposition")
        except Exception as exc:  # noqa: BLE001
            return self._send_json(502, {"success": False, "error": f"本地 EasyCore 请求失败: {exc}"})
        extra = {}
        if location:
            extra["Location"] = location
        if disposition:
            extra["Content-Disposition"] = disposition
        self._send(status, resp_body, resp_type, extra or None)

    def _static(self, path: str):
        srv = self.server
        root = srv.randamer_dir.resolve()
        rel = path.lstrip("/")
        if rel.startswith("api/") or rel.startswith("__easyclass/"):
            return self._send_json(404, {"success": False, "error": "Not Found"})
        candidate = (root / rel).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            return self._send_json(403, {"success": False, "error": "Forbidden"})
        if candidate.is_dir():
            index = candidate / "index.html"
            if index.exists():
                return self._send(200, self._html_bytes(index), "text/html; charset=utf-8")
            return self._send_json(404, {"success": False, "error": "Not Found"})
        if not candidate.is_file():
            return self._send_json(404, {"success": False, "error": "Not Found"})
        mime, _ = mimetypes.guess_type(str(candidate))
        content_type = mime or "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
            content_type += "; charset=utf-8"
        if candidate.suffix.lower() == ".html":
            return self._send(200, self._html_bytes(candidate), "text/html; charset=utf-8")
        return self._send(200, candidate.read_bytes(), content_type)


def create_server(address, randamer_dir: Path, cloud_base: str) -> RandamerServer:
    return RandamerServer(address, randamer_dir, cloud_base)
