"""小组本地 API（自研实现）：/api/group-packages* 与 /api/groups*。"""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Dict, List, Optional

from flask import jsonify, request

from . import store, sync
from .store import ApiError

MAX_GROUPS_PER_PACKAGE = 100
_NUMBERED_RE = re.compile(r"^第\s*(\d+)\s*组$")


def _parse_int(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip().lstrip("+-").isdigit():
        return int(value.strip())
    return None


def _list_meta(conn: sqlite3.Connection, list_id: int) -> Dict[str, Any]:
    row = conn.execute("SELECT name FROM lists WHERE id=?", (int(list_id),)).fetchone()
    items = sync.get_list_items(conn, int(list_id)) if row else []
    return {
        "name": row["name"] if row else None,
        "item_count": len(items),
        "items": items,
        "names": {it["name"] for it in items},
        "genders": {it["name"]: it["gender"] for it in items},
    }


def _package_row(conn: sqlite3.Connection, package_id: int):
    return conn.execute("SELECT * FROM group_packages WHERE id=?", (int(package_id),)).fetchone()


def _group_row(conn: sqlite3.Connection, group_id: int):
    return conn.execute("SELECT * FROM student_groups WHERE id=?", (int(group_id),)).fetchone()


def _group_members_payload(conn: sqlite3.Connection, group: sqlite3.Row, valid_names, genders) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT name, role FROM group_members WHERE group_id=? ORDER BY position ASC, name ASC",
        (int(group["id"]),),
    ).fetchall()
    out = []
    for r in rows:
        name = r["name"]
        if name not in valid_names:
            continue
        out.append({"name": name, "gender": genders.get(name), "role": r["role"] or ""})
    return out


def _group_payload(conn: sqlite3.Connection, group: sqlite3.Row, valid_names, genders) -> Dict[str, Any]:
    return {
        "group_id": int(group["id"]),
        "source_group_id": None,
        "name": group["name"],
        "note": group["note"] or "",
        "members": _group_members_payload(conn, group, valid_names, genders),
    }


def _manual_summary(conn: sqlite3.Connection, pkg: sqlite3.Row) -> Dict[str, Any]:
    meta = _list_meta(conn, int(pkg["list_id"]))
    groups = conn.execute(
        "SELECT id FROM student_groups WHERE package_id=? ORDER BY position ASC, id ASC",
        (int(pkg["id"]),),
    ).fetchall()
    member_count = 0
    group_ids = [int(g["id"]) for g in groups]
    if group_ids:
        placeholders = ",".join("?" for _ in group_ids)
        rows = conn.execute(
            f"SELECT name FROM group_members WHERE group_id IN ({placeholders})", group_ids
        ).fetchall()
        member_count = sum(1 for r in rows if r["name"] in meta["names"])
    return {
        "kind": "manual",
        "package_id": int(pkg["id"]),
        "seat_chart_id": None,
        "name": pkg["name"],
        "list_id": int(pkg["list_id"]),
        "list_name": meta["name"],
        "list_item_count": meta["item_count"],
        "group_count": len(groups),
        "member_count": member_count,
        "updated_at": pkg["updated_at"],
    }


def _auto_members(layout: Dict[str, Any], arrangement: Dict[str, Any]) -> Dict[Any, List[str]]:
    if not isinstance(layout, dict) or not isinstance(arrangement, dict):
        return {}
    arranged = arrangement.get("seats") or {}
    by_group: Dict[Any, List[str]] = {}
    for seat in layout.get("seats") or []:
        if not isinstance(seat, dict):
            continue
        gid = seat.get("group")
        if gid is None:
            continue
        name = arranged.get(str(seat.get("id")))
        if not isinstance(name, str) or not name.strip():
            continue
        bucket = by_group.setdefault(gid, [])
        if name.strip() not in bucket:
            bucket.append(name.strip())
    return by_group


def _auto_groups(conn: sqlite3.Connection, chart: sqlite3.Row, meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    layout = store.loads(chart["layout"], {}) or {}
    arrangement = store.loads(chart["arrangement"], {}) or {}
    members = _auto_members(layout, arrangement)
    roles = arrangement.get("roles") if isinstance(arrangement.get("roles"), dict) else {}
    out = []
    for g in layout.get("groups") or []:
        if not isinstance(g, dict):
            continue
        gid = g.get("id")
        member_list = []
        for name in members.get(gid, []):
            member_list.append({
                "name": name,
                "gender": meta["genders"].get(name),
                "role": str(roles.get(name) or ""),
            })
        out.append({
            "group_id": None,
            "source_group_id": gid,
            "name": g.get("name") or "",
            "note": "",
            "members": member_list,
        })
    return out


def _auto_package_summaries(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute("SELECT * FROM seat_charts ORDER BY updated_at DESC, id DESC").fetchall()
    out = []
    for row in rows:
        layout = store.loads(row["layout"], {}) or {}
        groups = [g for g in (layout.get("groups") or []) if isinstance(g, dict)]
        if not groups:
            continue
        meta = _list_meta(conn, int(row["list_id"]))
        member_count = sum(len(v) for v in _auto_members(layout, store.loads(row["arrangement"], {}) or {}).values())
        out.append({
            "kind": "auto",
            "package_id": None,
            "seat_chart_id": int(row["id"]),
            "name": row["name"],
            "list_id": int(row["list_id"]),
            "list_name": meta["name"],
            "list_item_count": meta["item_count"],
            "group_count": len(groups),
            "member_count": member_count,
            "updated_at": row["updated_at"],
        })
    return out


def _clean_members(raw_members: Any, valid_names: set) -> List[Dict[str, str]]:
    if raw_members is None:
        return []
    if not isinstance(raw_members, list):
        raise ApiError("members 必须是数组")
    out: List[Dict[str, str]] = []
    seen = set()
    for entry in raw_members:
        if isinstance(entry, str):
            name, role = entry.strip(), ""
        elif isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
            role = str(entry.get("role") or "").strip()[:30]
        else:
            continue
        if not name:
            continue
        if name not in valid_names:
            raise ApiError(f"成员「{name}」不在名单中")
        if name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "role": role})
    return out


def register(app) -> None:
    @app.route("/api/group-packages", methods=["GET"])
    def api_group_list():
        def q(conn):
            packages = []
            rows = conn.execute(
                "SELECT * FROM group_packages ORDER BY updated_at DESC, id DESC"
            ).fetchall()
            packages.extend(_manual_summary(conn, r) for r in rows)
            packages.extend(_auto_package_summaries(conn))
            return {"success": True, "packages": packages}

        return jsonify(store.get().read(q))

    @app.route("/api/group-packages", methods=["POST"])
    def api_group_create_package():
        data = request.get_json(silent=True) or {}
        list_id = _parse_int(data.get("list_id"))
        if list_id is None:
            raise ApiError("缺少 list_id 参数")
        name = str(data.get("name") or "").strip()
        if not (1 <= len(name) <= 30):
            raise ApiError("小组包名称长度需为 1-30 个字")

        def run(conn):
            if not conn.execute("SELECT 1 FROM lists WHERE id=?", (int(list_id),)).fetchone():
                raise ApiError("名单不存在", 404)
            now = store.now_iso()
            cur = conn.execute(
                "INSERT INTO group_packages (name, list_id, created_at, updated_at) VALUES (?,?,?,?)",
                (name, int(list_id), now, now),
            )
            return _manual_summary(conn, _package_row(conn, cur.lastrowid))

        pkg = store.get().write(run)
        return jsonify({"success": True, "package": pkg}), 201

    @app.route("/api/group-packages/auto/<int:chart_id>", methods=["GET"])
    def api_group_auto_detail(chart_id: int):
        def q(conn):
            chart = conn.execute("SELECT * FROM seat_charts WHERE id=?", (int(chart_id),)).fetchone()
            if not chart:
                raise ApiError("座位表不存在", 404)
            meta = _list_meta(conn, int(chart["list_id"]))
            groups = _auto_groups(conn, chart, meta)
            return {
                "success": True,
                "package": {
                    "kind": "auto",
                    "package_id": None,
                    "seat_chart_id": int(chart["id"]),
                    "name": chart["name"],
                    "list_id": int(chart["list_id"]),
                    "list_name": meta["name"],
                    "readonly": True,
                },
                "groups": groups,
                "list_items": [],
            }

        return jsonify(store.get().read(q))

    @app.route("/api/group-packages/<int:package_id>", methods=["GET"])
    def api_group_detail(package_id: int):
        def q(conn):
            pkg = _package_row(conn, package_id)
            if not pkg:
                raise ApiError("小组包不存在", 404)
            meta = _list_meta(conn, int(pkg["list_id"]))
            rows = conn.execute(
                "SELECT * FROM student_groups WHERE package_id=? ORDER BY position ASC, id ASC",
                (int(package_id),),
            ).fetchall()
            groups = [_group_payload(conn, g, meta["names"], meta["genders"]) for g in rows]
            member_count = sum(len(g["members"]) for g in groups)
            return {
                "success": True,
                "package": {
                    "kind": "manual",
                    "package_id": int(pkg["id"]),
                    "name": pkg["name"],
                    "list_id": int(pkg["list_id"]),
                    "list_name": meta["name"],
                    "group_count": len(groups),
                    "member_count": member_count,
                    "updated_at": pkg["updated_at"],
                },
                "groups": groups,
                "list_items": [{"name": it["name"], "gender": it["gender"]} for it in meta["items"]],
            }

        return jsonify(store.get().read(q))

    @app.route("/api/group-packages/<int:package_id>", methods=["DELETE"])
    def api_group_delete_package(package_id: int):
        def run(conn):
            if not _package_row(conn, package_id):
                raise ApiError("小组包不存在", 404)
            conn.execute(
                "DELETE FROM group_members WHERE group_id IN "
                "(SELECT id FROM student_groups WHERE package_id=?)",
                (int(package_id),),
            )
            conn.execute("DELETE FROM student_groups WHERE package_id=?", (int(package_id),))
            conn.execute("DELETE FROM group_packages WHERE id=?", (int(package_id),))

        store.get().write(run)
        return jsonify({"success": True})

    @app.route("/api/group-packages/<int:package_id>/groups", methods=["POST"])
    def api_group_create_group(package_id: int):
        def run(conn):
            pkg = _package_row(conn, package_id)
            if not pkg:
                raise ApiError("小组包不存在", 404)
            meta = _list_meta(conn, int(pkg["list_id"]))
            rows = conn.execute(
                "SELECT id, name FROM student_groups WHERE package_id=?", (int(package_id),)
            ).fetchall()
            if len(rows) >= MAX_GROUPS_PER_PACKAGE:
                raise ApiError(f"小组数量已达上限 ({MAX_GROUPS_PER_PACKAGE})")
            largest = 0
            for r in rows:
                m = _NUMBERED_RE.match(str(r["name"] or "").strip())
                if m:
                    largest = max(largest, int(m.group(1)))
            seq = largest + 1 if largest else len(rows) + 1
            existing = {r["name"] for r in rows}
            while f"第 {seq} 组" in existing:
                seq += 1
            name = f"第 {seq} 组"
            now = store.now_iso()
            position = len(rows)
            cur = conn.execute(
                "INSERT INTO student_groups (package_id, name, note, position, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?)",
                (int(package_id), name, "", position, now, now),
            )
            conn.execute("UPDATE group_packages SET updated_at=? WHERE id=?", (now, int(package_id)))
            group = _group_row(conn, cur.lastrowid)
            return _group_payload(conn, group, meta["names"], meta["genders"])

        group = store.get().write(run)
        return jsonify({"success": True, "group": group}), 201

    @app.route("/api/groups/<int:group_id>", methods=["PUT"])
    def api_group_update(group_id: int):
        data = request.get_json(silent=True) or {}
        note = str(data.get("note") or "").strip()[:200]

        def run(conn):
            group = _group_row(conn, group_id)
            if not group:
                raise ApiError("小组不存在", 404)
            pkg = _package_row(conn, int(group["package_id"]))
            if not pkg:
                raise ApiError("小组包不存在", 404)
            now = store.now_iso()
            conn.execute(
                "UPDATE student_groups SET note=?, updated_at=? WHERE id=?", (note, now, int(group_id))
            )
            conn.execute("UPDATE group_packages SET updated_at=? WHERE id=?", (now, int(pkg["id"])))
            meta = _list_meta(conn, int(pkg["list_id"]))
            return _group_payload(conn, _group_row(conn, group_id), meta["names"], meta["genders"])

        group = store.get().write(run)
        return jsonify({"success": True, "group": group})

    @app.route("/api/groups/<int:group_id>", methods=["DELETE"])
    def api_group_delete(group_id: int):
        def run(conn):
            group = _group_row(conn, group_id)
            if not group:
                raise ApiError("小组不存在", 404)
            conn.execute("DELETE FROM group_members WHERE group_id=?", (int(group_id),))
            conn.execute("DELETE FROM student_groups WHERE id=?", (int(group_id),))
            conn.execute(
                "UPDATE group_packages SET updated_at=? WHERE id=?",
                (store.now_iso(), int(group["package_id"])),
            )

        store.get().write(run)
        return jsonify({"success": True})

    @app.route("/api/groups/<int:group_id>/members", methods=["PUT"])
    def api_group_replace_members(group_id: int):
        data = request.get_json(silent=True) or {}

        def run(conn):
            group = _group_row(conn, group_id)
            if not group:
                raise ApiError("小组不存在", 404)
            pkg = _package_row(conn, int(group["package_id"]))
            if not pkg:
                raise ApiError("小组包不存在", 404)
            meta = _list_meta(conn, int(pkg["list_id"]))
            members = _clean_members(data.get("members"), meta["names"])
            conn.execute("DELETE FROM group_members WHERE group_id=?", (int(group_id),))
            for idx, m in enumerate(members):
                conn.execute(
                    "INSERT INTO group_members (group_id, name, role, position) VALUES (?,?,?,?)",
                    (int(group_id), m["name"], m["role"], idx),
                )
            now = store.now_iso()
            conn.execute("UPDATE student_groups SET updated_at=? WHERE id=?", (now, int(group_id)))
            conn.execute("UPDATE group_packages SET updated_at=? WHERE id=?", (now, int(pkg["id"])))
            return _group_payload(conn, _group_row(conn, group_id), meta["names"], meta["genders"])

        group = store.get().write(run)
        return jsonify({"success": True, "group": group})
