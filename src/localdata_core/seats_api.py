"""易排座本地 API（自研实现）：/api/seat-charts* 与 /api/seat-charts/ws。"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional

from flask import jsonify, request

from . import realtime, store, sync
from .store import ApiError

CHANNEL = "seats"
MAX_CHARTS = 50
MAX_SEATS = 1000
MAX_GROUPS = 200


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


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "no", "off")
    return default


def _list_items(conn: sqlite3.Connection, list_id: int) -> List[Dict[str, Any]]:
    return sync.get_list_items(conn, list_id)


def _list_meta(conn: sqlite3.Connection, list_id: int) -> Dict[str, Any]:
    row = conn.execute("SELECT name FROM lists WHERE id=?", (int(list_id),)).fetchone()
    items = _list_items(conn, list_id) if row else []
    return {
        "name": row["name"] if row else None,
        "item_count": len(items),
        "items": items,
    }


def chart_row(conn: sqlite3.Connection, chart_id: int):
    return conn.execute("SELECT * FROM seat_charts WHERE id=?", (int(chart_id),)).fetchone()


def seats_fit(seat_count: int, item_count: int, allow_empty: bool) -> bool:
    return seat_count >= item_count if allow_empty else seat_count == item_count


def chart_brief(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    layout = store.loads(row["layout"], None)
    arrangement = store.loads(row["arrangement"], None)
    meta = _list_meta(conn, int(row["list_id"]))
    seat_count = len((layout or {}).get("seats") or []) if isinstance(layout, dict) else 0
    return {
        "chart_id": int(row["id"]),
        "user_id": 1,
        "name": row["name"],
        "list_id": int(row["list_id"]),
        "list_name": meta.get("name"),
        "list_item_count": meta.get("item_count") if meta else None,
        "seat_count": seat_count,
        "allow_empty": bool(row["allow_empty"]),
        "has_layout": bool(layout),
        "has_arrangement": bool(arrangement),
        "arranged_at": row["arranged_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def chart_full(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    out = chart_brief(conn, row)
    layout = store.loads(row["layout"], None)
    arrangement = store.loads(row["arrangement"], None)
    out["layout"] = layout
    out["arrangement"] = arrangement
    out["layout_matches_list"] = bool(
        out["has_layout"] and seats_fit(out["seat_count"], out["list_item_count"] or 0, out["allow_empty"])
    )
    return out


def _normalize_name(raw: Any) -> str:
    name = str(raw or "").strip()
    if not (1 <= len(name) <= 30):
        raise ApiError("座位表名长度需为 1-30 个字")
    return name


def _normalize_layout(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ApiError("layout 必须是对象")
    raw_seats = raw.get("seats")
    raw_groups = raw.get("groups") or []
    if not isinstance(raw_seats, list):
        raise ApiError("layout.seats 必须是数组")
    if not isinstance(raw_groups, list):
        raise ApiError("layout.groups 必须是数组")
    if len(raw_seats) > MAX_SEATS:
        raise ApiError(f"座位数超过上限 ({MAX_SEATS})")
    if len(raw_groups) > MAX_GROUPS:
        raise ApiError(f"小组数超过上限 ({MAX_GROUPS})")

    groups: List[Dict[str, Any]] = []
    group_ids = set()
    for g in raw_groups:
        if not isinstance(g, dict):
            raise ApiError("小组项必须是对象")
        gid = _parse_int(g.get("id"))
        if gid is None or gid <= 0:
            raise ApiError("小组成员 id 必须是正整数")
        if gid in group_ids:
            raise ApiError("小组 id 重复")
        group_ids.add(gid)
        name = str(g.get("name") or "").strip()
        if not (1 <= len(name) <= 60):
            raise ApiError("小组名长度需为 1-60 个字")
        item = dict(g)
        item["id"] = gid
        item["name"] = name
        groups.append(item)

    seats: List[Dict[str, Any]] = []
    seat_ids = set()
    for s in raw_seats:
        if not isinstance(s, dict):
            raise ApiError("座位项必须是对象")
        sid = _parse_int(s.get("id"))
        if sid is None or sid <= 0:
            raise ApiError("座位 id 必须是正整数")
        if sid in seat_ids:
            raise ApiError("座位 id 重复")
        seat_ids.add(sid)
        if not (_is_number(s.get("x")) and _is_number(s.get("y"))):
            raise ApiError("座位坐标必须是数字")
        item = dict(s)
        item["id"] = sid
        seats.append(item)

    layout = dict(raw)
    layout["groups"] = groups
    layout["seats"] = seats
    return layout


def _normalize_arrangement(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise ApiError("arrangement 必须是对象")
    raw_seats = raw.get("seats")
    if not isinstance(raw_seats, dict):
        raise ApiError("arrangement.seats 必须是对象")
    seats: Dict[str, str] = {}
    for k, v in raw_seats.items():
        sid = _parse_int(k)
        if sid is None or sid <= 0:
            raise ApiError("排座结果的键必须是座位 id")
        seats[str(sid)] = "" if v is None else str(v).strip()
    roles: Dict[str, str] = {}
    raw_roles = raw.get("roles")
    if raw_roles is not None:
        if not isinstance(raw_roles, dict):
            raise ApiError("arrangement.roles 必须是对象")
        for name, role in raw_roles.items():
            key = str(name).strip()
            if not key:
                continue
            text = "" if role is None else str(role).strip()
            if text:
                roles[key] = text[:30]
    return {"seats": seats, "roles": roles}


def _exclude_conn_id(payload: Dict[str, Any]) -> Optional[str]:
    cid = payload.get("conn_id")
    return cid if isinstance(cid, str) and cid else None


def _broadcast_chart_updated(conn: sqlite3.Connection, row: sqlite3.Row, exclude: Optional[str]) -> None:
    brief = chart_brief(conn, row)
    payload = {
        "type": "chart_updated",
        "chart": {
            "chart_id": brief["chart_id"],
            "name": brief["name"],
            "list_id": brief["list_id"],
            "list_name": brief["list_name"],
            "allow_empty": brief["allow_empty"],
            "seat_count": brief["seat_count"],
            "list_item_count": brief["list_item_count"],
            "layout_matches_list": bool(
                brief["has_layout"]
                and seats_fit(brief["seat_count"], brief["list_item_count"] or 0, brief["allow_empty"])
            ),
        },
    }
    realtime.hub.broadcast(realtime.task_room(CHANNEL, brief["chart_id"]), payload, exclude_conn_id=exclude)


def register(app, sock) -> None:
    @app.route("/api/seat-charts", methods=["GET"])
    def api_seats_list():
        def q(conn):
            rows = conn.execute("SELECT * FROM seat_charts ORDER BY updated_at DESC, id DESC").fetchall()
            return {
                "success": True,
                "seat_charts": [chart_brief(conn, r) for r in rows],
                "max_count": MAX_CHARTS,
            }

        return jsonify(store.get().read(q))

    @app.route("/api/seat-charts", methods=["POST"])
    def api_seats_create():
        data = request.get_json(silent=True) or {}
        name = _normalize_name(data.get("name"))
        list_id = _parse_int(data.get("list_id"))
        if list_id is None:
            raise ApiError("缺少 list_id 参数")
        allow_empty = _as_bool(data.get("allow_empty"), True)

        def run(conn):
            lrow = conn.execute("SELECT * FROM lists WHERE id=?", (int(list_id),)).fetchone()
            if not lrow:
                raise ApiError("名单不存在", 404)
            item_count = len(_list_items(conn, list_id))
            if item_count <= 0:
                raise ApiError("该名单还没有学生，请先往名单里添加学生")
            if item_count > MAX_SEATS:
                raise ApiError(f"名单人数超过上限 ({MAX_SEATS} 人)")
            count = conn.execute("SELECT COUNT(*) FROM seat_charts").fetchone()[0]
            if int(count) >= MAX_CHARTS:
                raise ApiError(f"座位表数量已达上限 ({MAX_CHARTS})")
            now = store.now_iso()
            cur = conn.execute(
                "INSERT INTO seat_charts (name, list_id, allow_empty, created_at, updated_at) "
                "VALUES (?,?,?,?,?)",
                (name, int(list_id), 1 if allow_empty else 0, now, now),
            )
            return chart_brief(conn, chart_row(conn, cur.lastrowid))

        chart = store.get().write(run)
        return jsonify({"success": True, "seat_chart": chart}), 201

    @app.route("/api/seat-charts/<int:chart_id>", methods=["GET"])
    def api_seats_detail(chart_id: int):
        def q(conn):
            row = chart_row(conn, chart_id)
            if not row:
                raise ApiError("座位表不存在", 404)
            full = chart_full(conn, row)
            items = [{"name": it["name"], "gender": it["gender"]} for it in _list_items(conn, int(row["list_id"]))]
            return {"success": True, "seat_chart": full, "items": items}

        return jsonify(store.get().read(q))

    @app.route("/api/seat-charts/<int:chart_id>", methods=["PUT"])
    def api_seats_update(chart_id: int):
        data = request.get_json(silent=True) or {}
        has_name = data.get("name") is not None
        has_allow = data.get("allow_empty") is not None
        has_list = "list_id" in data
        if not has_name and not has_allow and not has_list:
            raise ApiError("缺少要修改的字段（name / allow_empty / list_id）")
        exclude = _exclude_conn_id(data)
        box: Dict[str, Any] = {}

        def run(conn):
            row = chart_row(conn, chart_id)
            if not row:
                raise ApiError("座位表不存在", 404)
            name = row["name"]
            if has_name:
                name = _normalize_name(data.get("name"))
            allow_empty = bool(row["allow_empty"])
            if has_allow:
                allow_empty = _as_bool(data.get("allow_empty"), True)
            pruned = 0
            if has_list:
                raw_list_id = data.get("list_id")
                if raw_list_id is None:
                    raise ApiError("座位表必须绑定一份名单")
                new_list_id = _parse_int(raw_list_id)
                if not new_list_id:
                    raise ApiError("缺少 list_id 参数")
                lrow = conn.execute("SELECT * FROM lists WHERE id=?", (int(new_list_id),)).fetchone()
                if not lrow:
                    raise ApiError("名单不存在", 404)
                if int(new_list_id) != int(row["list_id"]):
                    items = _list_items(conn, int(new_list_id))
                    seat_count = len((store.loads(row["layout"], {}) or {}).get("seats") or [])
                    if row["layout"] and not seats_fit(seat_count, len(items), allow_empty):
                        raise ApiError(
                            f"当前格局有 {seat_count} 个座位，新名单有 {len(items)} 人，坐不下。"
                            f"请先调整格局，或改用人数不超过 {seat_count} 人的名单。"
                        )
                    arr = store.loads(row["arrangement"], None)
                    valid_names = {it["name"] for it in items}
                    if isinstance(arr, dict):
                        old_seats = arr.get("seats") or {}
                        new_seats = {k: v for k, v in old_seats.items() if str(v or "").strip() in valid_names}
                        pruned += len(old_seats) - len(new_seats)
                        arr["seats"] = new_seats
                        old_roles = arr.get("roles") or {}
                        new_roles = {k: v for k, v in old_roles.items() if k in valid_names}
                        pruned += len(old_roles) - len(new_roles)
                        arr["roles"] = new_roles
                        conn.execute(
                            "UPDATE seat_charts SET arrangement=? WHERE id=?",
                            (store.dumps(arr), int(chart_id)),
                        )
                    conn.execute(
                        "UPDATE seat_charts SET name=?, allow_empty=?, list_id=?, updated_at=? WHERE id=?",
                        (name, 1 if allow_empty else 0, int(new_list_id), store.now_iso(), int(chart_id)),
                    )
                else:
                    conn.execute(
                        "UPDATE seat_charts SET name=?, allow_empty=?, updated_at=? WHERE id=?",
                        (name, 1 if allow_empty else 0, store.now_iso(), int(chart_id)),
                    )
            else:
                conn.execute(
                    "UPDATE seat_charts SET name=?, allow_empty=?, updated_at=? WHERE id=?",
                    (name, 1 if allow_empty else 0, store.now_iso(), int(chart_id)),
                )
            fresh = chart_row(conn, chart_id)
            brief = chart_brief(conn, fresh)
            box["result"] = {
                "success": True,
                "seat_chart": brief,
                "seat_count": brief["seat_count"],
                "list_item_count": brief["list_item_count"],
                "arrangement_pruned": pruned,
                "layout_matches_list": bool(
                    brief["has_layout"]
                    and seats_fit(brief["seat_count"], brief["list_item_count"] or 0, brief["allow_empty"])
                ),
            }
            return fresh

        fresh = store.get().write(run)
        store.get().read(lambda c: _broadcast_chart_updated(c, fresh, exclude))
        return jsonify(box["result"])

    @app.route("/api/seat-charts/<int:chart_id>", methods=["DELETE"])
    def api_seats_delete(chart_id: int):
        def run(conn):
            row = chart_row(conn, chart_id)
            if not row:
                raise ApiError("座位表不存在", 404)
            conn.execute("DELETE FROM seat_charts WHERE id=?", (int(chart_id),))

        store.get().write(run)
        realtime.hub.broadcast(
            realtime.task_room(CHANNEL, chart_id),
            {"type": "chart_deleted", "chart_id": int(chart_id)},
        )
        return jsonify({"success": True})

    @app.route("/api/seat-charts/<int:chart_id>/layout", methods=["POST"])
    def api_seats_layout(chart_id: int):
        data = request.get_json(silent=True) or {}
        layout = _normalize_layout(data.get("layout"))
        view_only = _as_bool(data.get("view_only"), False)
        exclude = _exclude_conn_id(data)
        box: Dict[str, Any] = {}

        def run(conn):
            row = chart_row(conn, chart_id)
            if not row:
                raise ApiError("座位表不存在", 404)
            items = _list_items(conn, int(row["list_id"]))
            item_count = len(items)
            allow_empty = bool(row["allow_empty"])
            seat_count = len(layout["seats"])
            if not seats_fit(seat_count, item_count, allow_empty):
                if allow_empty:
                    detail = f"座位数量（{seat_count}）不能少于名单人数（{item_count}）"
                else:
                    detail = f"该座位表设为「仅满座」，座位数量（{seat_count}）必须等于名单人数（{item_count}）"
                raise ApiError(detail)
            now = store.now_iso()
            conn.execute(
                "UPDATE seat_charts SET layout=?, updated_at=? WHERE id=?",
                (store.dumps(layout), now, int(chart_id)),
            )
            arrangement = store.loads(row["arrangement"], None)
            if not view_only and isinstance(arrangement, dict):
                valid_ids = {str(s["id"]) for s in layout["seats"]}
                old_seats = arrangement.get("seats") or {}
                kept = {k: v for k, v in old_seats.items() if k in valid_ids}
                if len(kept) != len(old_seats):
                    arrangement["seats"] = kept
                    arrangement.setdefault("roles", arrangement.get("roles") or {})
                    conn.execute(
                        "UPDATE seat_charts SET arrangement=? WHERE id=?",
                        (store.dumps(arrangement), int(chart_id)),
                    )
            box.update({
                "result": {
                    "success": True, "seat_count": seat_count,
                    "list_item_count": item_count, "allow_empty": allow_empty,
                },
                "layout": layout,
                "arrangement": arrangement,
                "view_only": view_only,
            })

        store.get().write(run)
        if not box["view_only"]:
            realtime.hub.broadcast(
                realtime.task_room(CHANNEL, chart_id),
                {
                    "type": "layout_saved",
                    "chart_id": int(chart_id),
                    "layout": box["layout"],
                    "arrangement": box["arrangement"],
                },
                exclude_conn_id=exclude,
            )
        return jsonify(box["result"])

    @app.route("/api/seat-charts/<int:chart_id>/arrangement", methods=["POST"])
    def api_seats_arrangement(chart_id: int):
        data = request.get_json(silent=True) or {}
        raw = data.get("arrangement")
        if not isinstance(raw, dict):
            raise ApiError("arrangement 必须是对象")
        roles_only = "seats" not in raw
        if roles_only and "roles" not in raw:
            raise ApiError("arrangement 需要 seats 或 roles")
        exclude = _exclude_conn_id(data)

        def run(conn):
            row = chart_row(conn, chart_id)
            if not row:
                raise ApiError("座位表不存在", 404)
            layout = store.loads(row["layout"], None)
            if not layout:
                raise ApiError("该座位表还没有设定座位格局")
            old = store.loads(row["arrangement"], {}) or {}
            payload = raw
            if roles_only:
                payload = {"seats": old.get("seats") or {}, "roles": raw.get("roles")}
            arrangement = _normalize_arrangement(payload)
            now = store.now_iso()
            if roles_only:
                arrangement["at"] = old.get("at") or now
            else:
                arrangement["at"] = now
            valid_ids = {str(s["id"]) for s in layout.get("seats") or []}
            unknown = [k for k in arrangement["seats"] if k not in valid_ids]
            if unknown:
                raise ApiError(f"排座结果包含 {len(unknown)} 个不存在的座位，请刷新后重试")
            conn.execute(
                "UPDATE seat_charts SET arrangement=?, arranged_at=?, updated_at=? WHERE id=?",
                (
                    store.dumps(arrangement),
                    row["arranged_at"] if roles_only else arrangement["at"],
                    now, int(chart_id),
                ),
            )
            return arrangement

        arrangement = store.get().write(run)
        realtime.hub.broadcast(
            realtime.task_room(CHANNEL, chart_id),
            {"type": "arrangement_saved", "chart_id": int(chart_id), "arrangement": arrangement},
            exclude_conn_id=exclude,
        )
        return jsonify({"success": True, "arranged_at": arrangement["at"]})

    @sock.route("/api/seat-charts/ws")
    def seats_ws(ws):
        chart_id = _parse_int(request.args.get("chart_id"))
        peer = realtime.Peer(ws)
        if chart_id is not None:
            realtime.hub.join(realtime.task_room(CHANNEL, chart_id), peer)
        peer.send({"type": "hello", "conn_id": peer.id, "heartbeat": 5})
        try:
            while True:
                try:
                    raw = ws.receive(timeout=30)
                except TimeoutError:
                    continue
                if raw is None:
                    continue
                msg = store.loads(raw, {})
                if not isinstance(msg, dict):
                    continue
                mtype = msg.get("type")
                if mtype == "ping":
                    peer.send({"type": "pong", "ts": msg.get("ts")})
                elif mtype == "state_request" and chart_id is not None:
                    def q(conn):
                        row = chart_row(conn, chart_id)
                        if not row:
                            return None
                        return {
                            "layout": store.loads(row["layout"], None),
                            "arrangement": store.loads(row["arrangement"], None),
                        }

                    snap = store.get().read(q)
                    if snap:
                        peer.send({
                            "type": "snapshot", "chart_id": int(chart_id),
                            "layout": snap["layout"], "arrangement": snap["arrangement"],
                        })
        finally:
            realtime.hub.leave_all(peer)
