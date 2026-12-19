"""易字数本地 API（自研实现）：/api/text-counter/*。"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from flask import Response, jsonify, request

from . import store
from .text_engine import EngineError, THRESHOLDS, TextCounterEngine

MAX_RECORDS = 50
_engine: Optional[TextCounterEngine] = None


def configure(models_dir) -> None:
    global _engine
    path = Path(models_dir) / "textcounter" / "model.onnx" if models_dir else None
    _engine = TextCounterEngine(path)


def engine() -> TextCounterEngine:
    if _engine is None:
        raise EngineError("识别模型未安装，请联系管理员", 503)
    return _engine


def _error(message: str, status: int = 400):
    return jsonify({"success": False, "error": message}), status


def _safe_source_name(raw: Any) -> Optional[str]:
    if not raw:
        return None
    name = str(raw).replace("\\", "/").split("/")[-1].strip()
    name = "".join(ch for ch in name if ch >= " ")
    return name[:120] or None


def _public_record(row) -> Dict[str, Any]:
    return {
        "id": int(row["id"]),
        "char_count": int(row["char_count"]),
        "sensitivity": row["sensitivity"],
        "threshold": float(row["threshold"]),
        "width": int(row["width"]),
        "height": int(row["height"]),
        "source_name": row["source_name"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _save_record(conn, *, result: Dict[str, Any], source_name: Optional[str],
                 record_id: Optional[int]) -> int:
    now = store.now_iso()
    if record_id is not None:
        cur = conn.execute(
            "UPDATE textcounter_records SET char_count=?, sensitivity=?, threshold=?, width=?, "
            "height=?, thumb=?, thumb_mime='image/jpeg', source_name=?, updated_at=? WHERE id=?",
            (
                int(result["count"]), result["sensitivity"], float(result["threshold"]),
                int(result["width"]), int(result["height"]), result["thumb"],
                source_name, now, int(record_id),
            ),
        )
        if cur.rowcount:
            return int(record_id)
        record_id = None
    cur = conn.execute(
        "INSERT INTO textcounter_records (char_count, sensitivity, threshold, width, height, "
        "thumb, thumb_mime, source_name, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            int(result["count"]), result["sensitivity"], float(result["threshold"]),
            int(result["width"]), int(result["height"]), result["thumb"], "image/jpeg",
            source_name, now, now,
        ),
    )
    rid = int(cur.lastrowid)
    conn.execute(
        "DELETE FROM textcounter_records WHERE id NOT IN "
        "(SELECT id FROM textcounter_records ORDER BY id DESC LIMIT ?)",
        (MAX_RECORDS,),
    )
    return rid


def register(app) -> None:
    @app.route("/api/text-counter/count", methods=["POST"])
    def api_textcounter_count():
        upload = request.files.get("image")
        if upload is None or not upload.filename:
            return _error("请选择要识别的图片", 400)
        mime = (upload.mimetype or "").lower()
        if mime and not mime.startswith("image/"):
            return _error("只支持 JPG / PNG / WebP 图片", 415)
        blob = upload.read(8 * 1024 * 1024 + 1)
        if not blob:
            return _error("图片为空，请重新选择", 400)
        if len(blob) > 8 * 1024 * 1024:
            return _error("图片超过 8MB，请压缩后重试", 413)
        sensitivity = (request.form.get("sensitivity") or "standard").strip()
        if sensitivity not in THRESHOLDS:
            return _error("未知的灵敏度档位", 400)
        ephemeral = (request.form.get("ephemeral") or "").strip() == "1"
        raw_rid = (request.form.get("record_id") or "").strip()
        record_id = int(raw_rid) if raw_rid.isdigit() else None
        try:
            result = engine().count(blob, sensitivity, want_thumbnail=True)
        except EngineError as exc:
            return _error(str(exc), getattr(exc, "status", 400))
        except Exception:
            return _error("识别失败，请稍后重试", 500)

        payload = {
            "count": result["count"],
            "boxes": result["boxes"],
            "width": result["width"],
            "height": result["height"],
            "sensitivity": result["sensitivity"],
            "threshold": result["threshold"],
            "elapsed_ms": result["elapsed_ms"],
            "saved": False,
            "record_id": None,
        }
        if ephemeral:
            return jsonify(payload)

        source_name = _safe_source_name(upload.filename)

        def run(conn):
            return _save_record(conn, result=result, source_name=source_name, record_id=record_id)

        try:
            rid = store.get().write(run)
        except Exception:
            return jsonify(payload)
        payload["saved"] = True
        payload["record_id"] = rid
        return jsonify(payload)

    @app.route("/api/text-counter/records", methods=["GET"])
    def api_textcounter_records():
        def q(conn):
            rows = conn.execute(
                "SELECT id, char_count, sensitivity, threshold, width, height, source_name, "
                "created_at, updated_at FROM textcounter_records ORDER BY id DESC LIMIT ?",
                (MAX_RECORDS,),
            ).fetchall()
            out = []
            for r in rows:
                item = _public_record(r)
                item["thumb_url"] = "api/text-counter/records/%d/thumbnail" % item["id"]
                out.append(item)
            return {"records": out, "limit": MAX_RECORDS}

        return jsonify(store.get().read(q))

    @app.route("/api/text-counter/records/<int:record_id>/thumbnail", methods=["GET"])
    def api_textcounter_thumbnail(record_id: int):
        def q(conn):
            row = conn.execute(
                "SELECT thumb, thumb_mime FROM textcounter_records WHERE id=?", (int(record_id),)
            ).fetchone()
            return (bytes(row["thumb"]), row["thumb_mime"] or "image/jpeg") if row else None

        hit = store.get().read(q)
        if not hit:
            return _error("缩略图不存在", 404)
        blob, mime = hit
        resp = Response(blob, mimetype=mime)
        resp.headers["Cache-Control"] = "private, max-age=86400"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    @app.route("/api/text-counter/records/<int:record_id>", methods=["DELETE"])
    def api_textcounter_delete(record_id: int):
        def run(conn):
            cur = conn.execute("DELETE FROM textcounter_records WHERE id=?", (int(record_id),))
            return cur.rowcount > 0

        if not store.get().write(run):
            return _error("历史记录不存在", 404)
        return jsonify({"success": True})
