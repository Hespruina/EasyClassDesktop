"""统一文件日志与人工测试动作记录。"""
import json
import logging
import os
import re
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler

from . import paths

_SENSITIVE_KEYS = ("password", "passwd", "token", "session", "code", "state", "secret")


def human_test_enabled() -> bool:
    return os.environ.get("EASYCLASS_HUMAN_TEST") == "1"


def _mask_value(value):
    text = str(value)
    if len(text) <= 8:
        return "***"
    return text[:3] + "***" + text[-2:]


def mask_sensitive_text(text: str) -> str:
    """对查询串 / JSON 中的敏感字段做脱敏，避免测试日志泄露会话凭据。"""
    if not text:
        return text
    raw = text
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            def _mask_obj(obj):
                if isinstance(obj, dict):
                    out = {}
                    for k, v in obj.items():
                        key = str(k).lower()
                        if any(s in key for s in _SENSITIVE_KEYS) and not isinstance(v, (dict, list)):
                            out[k] = _mask_value(v) if v not in (None, "") else v
                        else:
                            out[k] = _mask_obj(v)
                    return out
                if isinstance(obj, list):
                    return [_mask_obj(item) for item in obj]
                return obj

            return json.dumps(_mask_obj(parsed), ensure_ascii=False)
    except Exception:
        pass
    def _repl(match):
        return match.group(1) + "=" + _mask_value(match.group(2))
    return re.sub(r"(?i)\b(password|passwd|token|session|code|state|secret)=([^&\s]+)", _repl, raw)


def human_test_action(component: str, method: str, path: str, query: str = "", body: str = "", status=None):
    """向人工测试动作日志追加一条 JSONL 记录。"""
    log_path = os.environ.get("EASYCLASS_HUMAN_ACTION_LOG")
    if not log_path:
        return
    try:
        entry = {
            "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "component": component,
            "method": method,
            "path": path,
            "query": mask_sensitive_text(query or ""),
            "body": mask_sensitive_text((body or "")[:2000]),
            "status": status,
        }
        parent = os.path.dirname(log_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def install_flask_action_logger(app, component: str) -> None:
    """在人工测试模式下记录本地 HTTP 接口访问（即前端/人工操作轨迹）。"""
    if not human_test_enabled():
        return
    from flask import g, request

    _skip_paths = {
        "/health",
        "/favicon.ico",
        "/api/launcher/state",
        "/api/launcher/install_status",
        "/api/user",
        "/api/user/info",
    }

    @app.before_request
    def _human_action_begin():
        if request.headers.get("X-EasyClass-Harness") == "1":
            return
        if request.path in _skip_paths or request.path.startswith("/api/launcher/app_icon/"):
            return
        body = ""
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            try:
                body = request.get_data(cache=True, as_text=True) or ""
            except Exception:
                body = ""
        g._human_action_ctx = {
            "method": request.method,
            "path": request.path,
            "query": request.query_string.decode("utf-8", "replace"),
            "body": body[:2000],
        }

    @app.after_request
    def _human_action_end(resp):
        ctx = getattr(g, "_human_action_ctx", None)
        if ctx:
            human_test_action(
                component,
                ctx["method"],
                ctx["path"],
                ctx.get("query", ""),
                ctx.get("body", ""),
                status=resp.status_code,
            )
        return resp


def setup_logging(name: str, level: int = logging.INFO) -> logging.Logger:
    paths.logs_dir()
    logger = logging.getLogger()
    logger.setLevel(level)
    if not any(isinstance(h, RotatingFileHandler) for h in logger.handlers):
        handler = RotatingFileHandler(
            paths.logs_dir() / f"{name}.log",
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(handler)
    if sys.stderr is not None and not any(isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler) for h in logger.handlers):
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logger.addHandler(stream)
    return logger
