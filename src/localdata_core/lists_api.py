"""名单 API（自研实现）：/api/lists 及 /api/lists/<id>/items、/merge。"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional

from flask import jsonify, request

from . import names as names_mod
from . import store, sync
from .store import ApiError

MAX_LISTS = 500


def parse_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("+-").isdigit():
            return int(text)
    return None


def _serialize_list(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    lid = int(row["id"])
    item_count = conn.execute(
        "SELECT COUNT(*) FROM list_items WHERE list_id=?", (lid,)
    ).fetchone()[0]
    seat_count = conn.execute(
        "SELECT COUNT(*) FROM seat_charts WHERE list_id=?", (lid,)
    ).fetchone()[0]
    score_count = conn.execute(
        "SELECT COUNT(*) FROM score_tables WHERE list_id=?", (lid,)
    ).fetchone()[0]
    return {
        "id": lid,
        "user_id": 1,
        "name": row["name"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "item_count": int(item_count),
        "seat_chart_count": int(seat_count),
        "score_table_count": int(score_count),
    }


def get_list_row(conn: sqlite3.Connection, list_id: int):
    return conn.execute("SELECT * FROM lists WHERE id=?", (int(list_id),)).fetchone()


def _clean_items(raw_items: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_items, list):
        raise ApiError("缺少 items 数组")
    if len(raw_items) > names_mod.MAX_LIST_ITEMS:
        raise ApiError(f"名单人数超过上限 ({names_mod.MAX_LIST_ITEMS} 人)")
    cleaned: List[Dict[str, Any]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise ApiError("每个项目必须包含 name 字段")
        raw_name = item.get("name")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ApiError("每个项目必须包含 name 字段")
        name = raw_name.strip()
        if not names_mod.list_name_ok(name):
            raise ApiError(
                f"名字长度需为 {names_mod.MIN_LIST_NAME_LENGTH}-{names_mod.MAX_LIST_NAME_LENGTH} "
                "个字（英文等半角字符按半个字计）"
            )
        gender = item.get("gender")
        if gender not in ("male", "female"):
            gender = None
        cleaned.append({"name": name, "gender": gender})
    cleaned.sort(key=lambda it: names_mod.name_sort_key(it["name"]))
    return cleaned


def _replace_items_txn(conn: sqlite3.Connection, list_id: int, cleaned: List[Dict[str, Any]]) -> None:
    now = store.now_iso()
    conn.execute("DELETE FROM list_items WHERE list_id=?", (int(list_id),))
    for idx, it in enumerate(cleaned):
        conn.execute(
            "INSERT INTO list_items (list_id, name, gender, position, created_at) VALUES (?,?,?,?,?)",
            (int(list_id), it["name"], it["gender"], idx, now),
        )
    conn.execute("UPDATE lists SET updated_at=? WHERE id=?", (now, int(list_id)))


def _sync_after_list_change(conn: sqlite3.Connection, list_id: int) -> Dict[str, List[int]]:
    return {
        "counter_ids": sync.sync_counter_for_list(conn, list_id),
        "teach_ids": sync.sync_teach_for_list(conn, list_id),
        "score_ids": sync.sync_score_for_list(conn, list_id),
    }


def _broadcast_after_list_change(changes: Dict[str, List[int]]) -> None:
    if not changes:
        return
    sync.broadcast_state_changes(
        counter_ids=changes.get("counter_ids") or [],
        teach_ids=changes.get("teach_ids") or [],
        score_ids=changes.get("score_ids") or [],
    )


def register(app) -> None:
    @app.route("/api/lists", methods=["GET"])
    def api_lists_get():
        def q(conn):
            rows = conn.execute("SELECT * FROM lists ORDER BY updated_at DESC, id DESC").fetchall()
            return [_serialize_list(conn, r) for r in rows]

        return jsonify({"lists": store.get().read(q)})

    @app.route("/api/lists", methods=["POST"])
    def api_lists_create():
        data = request.get_json(silent=True) or {}
        name = str(data.get("name") or "").strip()
        if not name:
            raise ApiError("缺少列表名称")

        def run(conn):
            count = conn.execute("SELECT COUNT(*) FROM lists").fetchone()[0]
            if int(count) >= MAX_LISTS:
                raise ApiError(f"列表数量已达上限 ({MAX_LISTS})")
            now = store.now_iso()
            cur = conn.execute(
                "INSERT INTO lists (name, created_at, updated_at) VALUES (?,?,?)",
                (name, now, now),
            )
            return _serialize_list(conn, get_list_row(conn, cur.lastrowid))

        return jsonify({"list": store.get().write(run)}), 201

    @app.route("/api/lists/<int:list_id>", methods=["GET"])
    def api_lists_detail(list_id: int):
        def q(conn):
            row = get_list_row(conn, list_id)
            if not row:
                raise ApiError("列表不存在", 404)
            return {"list": _serialize_list(conn, row), "items": sync.get_list_items(conn, list_id)}

        return jsonify(store.get().read(q))

    @app.route("/api/lists/<int:list_id>", methods=["PUT"])
    def api_lists_update(list_id: int):
        payload = request.get_json(silent=True) or {}
        name = str(payload.get("name") or "").strip()
        if not name:
            raise ApiError("缺少列表名称")

        def run(conn):
            row = get_list_row(conn, list_id)
            if not row:
                raise ApiError("列表不存在", 404)
            conn.execute(
                "UPDATE lists SET name=?, updated_at=? WHERE id=?",
                (name, store.now_iso(), int(list_id)),
            )
            return _serialize_list(conn, get_list_row(conn, list_id))

        return jsonify({"list": store.get().write(run)})

    @app.route("/api/lists/<int:list_id>", methods=["DELETE"])
    def api_lists_delete(list_id: int):
        def run(conn):
            row = get_list_row(conn, list_id)
            if not row:
                raise ApiError("列表不存在", 404)
            lid = int(list_id)
            seat_ids = [
                int(r["id"])
                for r in conn.execute("SELECT id FROM seat_charts WHERE list_id=?", (lid,)).fetchall()
            ]
            score_ids = [
                int(r["id"])
                for r in conn.execute("SELECT id FROM score_tables WHERE list_id=?", (lid,)).fetchall()
            ]
            for cid in seat_ids:
                conn.execute("DELETE FROM seat_charts WHERE id=?", (cid,))
            for tid in score_ids:
                conn.execute("DELETE FROM score_ledger WHERE table_id=?", (tid,))
                conn.execute("DELETE FROM score_archives WHERE table_id=?", (tid,))
                conn.execute("DELETE FROM score_students WHERE table_id=?", (tid,))
                conn.execute("DELETE FROM score_tables WHERE id=?", (tid,))
            counter_unbound = conn.execute(
                "UPDATE counter_tasks SET list_id=NULL, list_sig=NULL WHERE list_id=?", (lid,)
            ).rowcount
            tasks_unbound = conn.execute(
                "UPDATE teach_tasks SET list_id=NULL, list_sig=NULL WHERE list_id=?", (lid,)
            ).rowcount
            pkg_ids = [
                int(r["id"])
                for r in conn.execute(
                    "SELECT id FROM group_packages WHERE list_id=?", (lid,)
                ).fetchall()
            ]
            for pid in pkg_ids:
                conn.execute(
                    "DELETE FROM group_members WHERE group_id IN "
                    "(SELECT id FROM student_groups WHERE package_id=?)",
                    (pid,),
                )
                conn.execute("DELETE FROM student_groups WHERE package_id=?", (pid,))
                conn.execute("DELETE FROM group_packages WHERE id=?", (pid,))
            conn.execute("DELETE FROM list_items WHERE list_id=?", (lid,))
            conn.execute("DELETE FROM lists WHERE id=?", (lid,))
            return {
                "success": True,
                "seat_charts_deleted": len(seat_ids),
                "score_tables_deleted": len(score_ids),
                "counter_tasks_unbound": int(counter_unbound or 0),
                "tasks_unbound": int(tasks_unbound or 0),
            }

        return jsonify(store.get().write(run))

    @app.route("/api/lists/<int:list_id>/items", methods=["POST"])
    def api_lists_replace_items(list_id: int):
        payload = request.get_json(silent=True) or {}
        cleaned = _clean_items(payload.get("items"))
        box: Dict[str, Any] = {}

        def run(conn):
            if not get_list_row(conn, list_id):
                raise ApiError("列表不存在", 404)
            _replace_items_txn(conn, list_id, cleaned)
            box["changes"] = _sync_after_list_change(conn, list_id)
            return sync.get_list_items(conn, list_id)

        items = store.get().write(run)
        _broadcast_after_list_change(box.get("changes") or {})
        return jsonify({"items": items})

    @app.route("/api/lists/<int:list_id>/merge", methods=["POST"])
    def api_lists_merge(list_id: int):
        data = request.get_json(silent=True) or {}
        source_id = parse_int(data.get("source_id"))
        if not source_id:
            raise ApiError("缺少 source_id 参数")
        if int(source_id) == int(list_id):
            raise ApiError("不能把名单合并到自己")
        box: Dict[str, Any] = {}

        def run(conn):
            target = get_list_row(conn, list_id)
            if not target:
                raise ApiError("目标名单不存在", 404)
            source = get_list_row(conn, source_id)
            if not source:
                raise ApiError("要合并进来的名单不存在", 404)

            merged: Dict[str, Dict[str, Any]] = {}
            order: List[str] = []
            for it in sync.get_list_items(conn, list_id) + sync.get_list_items(conn, source_id):
                name = str(it.get("name") or "").strip()
                if not name:
                    continue
                if name not in merged:
                    merged[name] = {"name": name, "gender": it.get("gender")}
                    order.append(name)
                elif not merged[name].get("gender") and it.get("gender"):
                    merged[name]["gender"] = it["gender"]
            combined = [merged[n] for n in order]
            combined.sort(key=lambda it: names_mod.name_sort_key(it["name"]))
            if len(combined) > names_mod.MAX_LIST_ITEMS:
                raise ApiError(
                    f"合并后名单人数为 {len(combined)} 人，超过上限（{names_mod.MAX_LIST_ITEMS} 人）"
                )

            new_name = str(data.get("name") or "").strip()
            if new_name and new_name != target["name"]:
                conn.execute("UPDATE lists SET name=? WHERE id=?", (new_name, int(list_id)))
            _replace_items_txn(conn, list_id, combined)

            moved = {
                "seat_charts_moved": conn.execute(
                    "UPDATE seat_charts SET list_id=? WHERE list_id=?",
                    (int(list_id), int(source_id)),
                ).rowcount,
                "score_tables_moved": conn.execute(
                    "UPDATE score_tables SET list_id=? WHERE list_id=?",
                    (int(list_id), int(source_id)),
                ).rowcount,
                "group_packages_moved": conn.execute(
                    "UPDATE group_packages SET list_id=? WHERE list_id=?",
                    (int(list_id), int(source_id)),
                ).rowcount,
                "counter_tasks_moved": conn.execute(
                    "UPDATE counter_tasks SET list_id=?, list_sig=NULL WHERE list_id=?",
                    (int(list_id), int(source_id)),
                ).rowcount,
                "tasks_moved": conn.execute(
                    "UPDATE teach_tasks SET list_id=?, list_sig=NULL WHERE list_id=?",
                    (int(list_id), int(source_id)),
                ).rowcount,
            }
            conn.execute("DELETE FROM list_items WHERE list_id=?", (int(source_id),))
            conn.execute("DELETE FROM lists WHERE id=?", (int(source_id),))
            box["changes"] = _sync_after_list_change(conn, list_id)
            return {
                "success": True,
                "list_id": int(list_id),
                "students": len(combined),
                **{k: int(v or 0) for k, v in moved.items()},
            }

        result = store.get().write(run)
        _broadcast_after_list_change(box.get("changes") or {})
        return jsonify(result)
