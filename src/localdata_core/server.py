"""本地数据核 Flask 应用装配（桌面端自研独立实现）。"""
from __future__ import annotations

import logging
import os

from flask import Flask, jsonify, request
from flask_sock import Sock
from werkzeug.exceptions import HTTPException

from . import (
    counter_api,
    groups_api,
    lists_api,
    score_api,
    seats_api,
    store,
    tasks_api,
    textcounter_api,
)
from .store import ApiError

log = logging.getLogger("localdata_core")


def create_app(models_dir=None) -> Flask:
    app = Flask(__name__, static_folder=None)
    try:
        app.json.ensure_ascii = False
    except Exception:
        pass
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
    sock = Sock(app)

    textcounter_api.configure(models_dir)
    lists_api.register(app)
    counter_api.register(app, sock)
    tasks_api.register(app, sock)
    seats_api.register(app, sock)
    groups_api.register(app)
    score_api.register(app, sock)
    textcounter_api.register(app)

    @app.errorhandler(ApiError)
    def _on_api_error(exc: ApiError):
        payload = {"success": False, "error": str(exc)}
        if getattr(exc, "code", None):
            payload["code"] = exc.code
        return jsonify(payload), exc.status

    @app.errorhandler(404)
    def _on_404(_exc):
        return jsonify({"success": False, "error": "接口不存在"}), 404

    @app.errorhandler(405)
    def _on_405(_exc):
        return jsonify({"success": False, "error": "请求方法不允许"}), 405

    @app.errorhandler(413)
    def _on_413(_exc):
        return jsonify({"success": False, "error": "上传内容过大"}), 413

    @app.errorhandler(Exception)
    def _on_error(exc: Exception):
        if isinstance(exc, ApiError):
            return _on_api_error(exc)
        if isinstance(exc, HTTPException):
            return exc
        log.exception("本地数据核请求处理异常：%s %s", request.method, request.path)
        return jsonify({"success": False, "error": "本地数据核内部错误"}), 500

    @app.after_request
    def _no_store(resp):
        if request.path.startswith("/api/"):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.route("/health")
    def health():
        return jsonify({"ok": True, "status": "ok", "service": "localdata", "pid": os.getpid()})

    return app
