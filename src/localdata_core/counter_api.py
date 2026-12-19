"""易计票本地 API（自研实现）：/api/counter/tasks* 与 /api/counter/ws。"""
from __future__ import annotations

import sqlite3
import uuid
from typing import Any, Dict, List, Optional

from flask import jsonify, request

from . import names as names_mod
from . import realtime, store, sync
from .store import ApiError

CHANNEL = "counter"
MAX_TASKS = 50
VALID_OPS = ("add", "sub", "reset", "set_names")
MAX_OPS_PER_BATCH = 100


def _list_meta(conn: sqlite3.Connection, list_id: Optional[int]) -> Dict[str, Any]:
    if not list_id:
        return {}
    row = conn.execute("SELECT id, name FROM lists WHERE id=?", (int(list_id),)).fetchone()
    if not row:
        return {}
    count = conn.execute(
        "SELECT COUNT(*) FROM list_items WHERE list_id=?", (int(list_id),)
    ).fetchone()[0]
    return {"name": row["name"], "item_count": int(count)}


def _roster_of(row: sqlite3.Row) -> Dict[str, Any]:
    roster = store.loads(row["roster"], {}) or {}
    roster.setdefault("namesData", [])
    roster.setdefault("groupedByLetter", {})
    roster.setdefault("availableLetters", [])
    return roster


def _votes_of(row: sqlite3.Row) -> Dict[str, int]:
    raw = store.loads(row["votes"], {}) or {}
    return {str(k): max(0, int(v or 0)) for k, v in raw.items()}


def _state_of(row: sqlite3.Row) -> Dict[str, Any]:
    roster = _roster_of(row)
    votes = _votes_of(row)
    names = names_mod.roster_names(roster)
    counts = {n: votes.get(n, 0) for n in names}
    state = dict(roster)
    state["votes"] = counts
    state["totalVotes"] = sum(counts.values())
    return state


def _brief(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    roster = _roster_of(row)
    meta = _list_meta(conn, row["list_id"])
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "total_votes": int(row["total_votes"] or 0),
        "item_count": len(names_mod.roster_names(roster)),
        "list_id": int(row["list_id"]) if row["list_id"] else None,
        "list_name": meta.get("name"),
        "revision": int(row["revision"] or 0),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def task_full(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    out = _brief(conn, row)
    out["state"] = _state_of(row)
    return out


def _task_row(conn: sqlite3.Connection, task_id: int):
    return conn.execute("SELECT * FROM counter_tasks WHERE id=?", (int(task_id),)).fetchone()


def _load_full(conn: sqlite3.Connection, task_id: int) -> Optional[Dict[str, Any]]:
    row = _task_row(conn, task_id)
    return task_full(conn, row) if row else None


def _get_task_or_404(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = _task_row(conn, task_id)
    if not row:
        raise ApiError("计票任务不存在", 404)
    return row


def _resolve_bound_list(conn: sqlite3.Connection, raw_list_id: Any):
    """返回 (list_id, names, sig)。"""
    list_id = raw_list_id
    if not isinstance(list_id, int) or isinstance(list_id, bool):
        try:
            list_id = int(str(list_id).strip())
        except (TypeError, ValueError):
            raise ApiError("缺少 list_id 参数")
    row = conn.execute("SELECT * FROM lists WHERE id=?", (int(list_id),)).fetchone()
    if not row:
        raise ApiError("名单不存在", 404)
    items = sync.get_list_items(conn, list_id)
    if not items:
        raise ApiError("该名单还没有学生，请先往名单里添加学生")
    names = [it["name"] for it in items]
    return int(list_id), names, sync.list_signature(conn, list_id)


def _clean_names(raw: Any) -> List[str]:
    if not isinstance(raw, list):
        raise ApiError("names 必须是数组")
    roster = names_mod.build_roster(raw)
    return names_mod.roster_names(roster)


def _build_state(names: List[str]) -> Dict[str, Any]:
    return names_mod.build_roster(names)


def _normalize_device_id(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if not value or len(value) > 64:
        return None
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-")
    if any(ch not in allowed for ch in value):
        return None
    return value


def _safe_seq(raw: Any) -> Optional[int]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def broadcast_state(conn: sqlite3.Connection, task_id: int) -> None:
    row = _task_row(conn, task_id)
    if row:
        realtime.hub.broadcast(
            realtime.task_room(CHANNEL, task_id),
            {"type": "state", "task": task_full(conn, row)},
        )


def broadcast_states(task_ids) -> None:
    def q(conn):
        for tid in task_ids or []:
            broadcast_state(conn, tid)

    store.get().read(q)


def register(app, sock) -> None:
    @app.route("/api/counter/tasks", methods=["GET"])
    def api_counter_list():
        def q(conn):
            rows = conn.execute(
                "SELECT * FROM counter_tasks ORDER BY created_at DESC, id DESC"
            ).fetchall()
            return {
                "success": True,
                "tasks": [_brief(conn, r) for r in rows],
                "max_count": MAX_TASKS,
            }

        return jsonify(store.get().read(q))

    @app.route("/api/counter/tasks", methods=["POST"])
    def api_counter_create():
        data = request.get_json(silent=True) or {}
        box: Dict[str, Any] = {}

        def run(conn):
            count = conn.execute("SELECT COUNT(*) FROM counter_tasks").fetchone()[0]
            if int(count) >= MAX_TASKS:
                raise ApiError(f"计票任务数量已达上限 ({MAX_TASKS})")
            bound_list_id = None
            list_sig = None
            names = None
            if data.get("list_id") is not None:
                bound_list_id, names, list_sig = _resolve_bound_list(conn, data.get("list_id"))
            else:
                names = data.get("names")
                if names is None and isinstance(data.get("state"), dict):
                    names = [
                        it.get("name")
                        for it in data["state"].get("namesData", [])
                        if isinstance(it, dict)
                    ]
            roster = _build_state(names)
            name = str(data.get("name") or "").strip()[: names_mod.MAX_TASK_NAME_LENGTH] or "未命名计票"
            votes = {n: 0 for n in names_mod.roster_names(roster)}
            now = store.now_iso()
            cur = conn.execute(
                "INSERT INTO counter_tasks (name, roster, votes, list_id, list_sig, revision, "
                "total_votes, created_at, updated_at) VALUES (?,?,?,?,?,0,0,?,?)",
                (name, store.dumps(roster), store.dumps(votes), bound_list_id, list_sig, now, now),
            )
            box["id"] = int(cur.lastrowid)
            return task_full(conn, _task_row(conn, cur.lastrowid))

        task = store.get().write(run)
        realtime.hub.broadcast(
            realtime.list_room(CHANNEL), {"type": "tasks_changed"}, exclude_conn_id=None
        )
        return jsonify({"success": True, "task": task}), 201

    @app.route("/api/counter/tasks/<int:task_id>", methods=["GET"])
    def api_counter_get(task_id: int):
        def run(conn):
            row = _get_task_or_404(conn, task_id)
            if row["list_id"] and sync.reconcile_counter_row(conn, row):
                row = _task_row(conn, task_id)
            return task_full(conn, row)

        return jsonify({"success": True, "task": store.get().write(run)})

    @app.route("/api/counter/tasks/<int:task_id>", methods=["PUT"])
    def api_counter_update(task_id: int):
        data = request.get_json(silent=True) or {}
        if data.get("name") is None and "list_id" not in data:
            raise ApiError("缺少要修改的内容")

        def run(conn):
            row = _get_task_or_404(conn, task_id)
            name = (
                str(data["name"]).strip()[: names_mod.MAX_TASK_NAME_LENGTH]
                if data.get("name") is not None
                else row["name"]
            )
            if not name:
                name = row["name"]
            new_list_id = row["list_id"]
            new_sig = row["list_sig"]
            rebind = "list_id" in data
            if rebind:
                if data.get("list_id") is None:
                    new_list_id, new_sig = None, None
                else:
                    new_list_id, _names, new_sig = _resolve_bound_list(conn, data.get("list_id"))
            now = store.now_iso()
            conn.execute(
                "UPDATE counter_tasks SET name=?, list_id=?, list_sig=?, updated_at=? WHERE id=?",
                (name, new_list_id, new_sig, now, int(task_id)),
            )
            row = _task_row(conn, task_id)
            if rebind and new_list_id and sync.reconcile_counter_row(conn, row):
                row = _task_row(conn, task_id)
            return task_full(conn, row)

        task = store.get().write(run)
        realtime.hub.broadcast(
            realtime.list_room(CHANNEL), {"type": "tasks_changed"}
        )
        realtime.hub.broadcast(
            realtime.task_room(CHANNEL, task_id), {"type": "state", "task": task}
        )
        return jsonify({"success": True, "task": task})

    @app.route("/api/counter/tasks/<int:task_id>", methods=["DELETE"])
    def api_counter_delete(task_id: int):
        def run(conn):
            _get_task_or_404(conn, task_id)
            conn.execute("DELETE FROM counter_device_seq WHERE task_id=?", (int(task_id),))
            conn.execute("DELETE FROM counter_tasks WHERE id=?", (int(task_id),))

        store.get().write(run)
        realtime.hub.broadcast(
            realtime.task_room(CHANNEL, task_id),
            {"type": "task_deleted", "task_id": int(task_id)},
        )
        realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tasks_changed"})
        return jsonify({"success": True})

    @app.route("/api/counter/tasks/<int:task_id>/ops", methods=["POST"])
    def api_counter_ops(task_id: int):
        data = request.get_json(silent=True) or {}
        device_id = _normalize_device_id(data.get("device_id"))
        tag = data.get("tag")
        conn_id = data.get("conn_id")
        exclude = conn_id if isinstance(conn_id, str) and conn_id else None
        raw_ops = data.get("ops")
        if raw_ops is None:
            raw_ops = [data]
        if not isinstance(raw_ops, list) or not raw_ops or len(raw_ops) > MAX_OPS_PER_BATCH:
            raise ApiError("操作格式不正确")

        parsed: List[Dict[str, Any]] = []
        for entry in raw_ops:
            if not isinstance(entry, dict):
                raise ApiError("操作格式不正确")
            op = entry.get("op")
            if op not in VALID_OPS:
                raise ApiError("未知操作类型")
            item: Dict[str, Any] = {
                "op": op,
                "seq": _safe_seq(entry.get("seq")),
                "name": entry.get("name"),
            }
            if op == "set_names":
                raw_names = entry.get("names")
                if raw_names is None and isinstance(entry.get("state"), dict):
                    raw_names = [
                        it.get("name")
                        for it in entry["state"].get("namesData", [])
                        if isinstance(it, dict)
                    ]
                item["roster"] = _build_state(raw_names)
            parsed.append(item)

        box: Dict[str, Any] = {}

        def run(conn):
            row = _get_task_or_404(conn, task_id)
            if row["list_id"] and any(o["op"] in ("add", "sub") for o in parsed):
                if sync.reconcile_counter_row(conn, row):
                    row = _task_row(conn, task_id)
            roster = _roster_of(row)
            names_now = names_mod.roster_names(roster)
            saved_votes = _votes_of(row)
            votes = {n: saved_votes.get(n, 0) for n in names_now}
            revision = int(row["revision"] or 0)
            owner_id = int(task_id)
            last_seq, last_rev = 0, 0
            if device_id:
                hit = conn.execute(
                    "SELECT last_seq, last_revision FROM counter_device_seq "
                    "WHERE task_id=? AND device_id=?",
                    (int(task_id), device_id),
                ).fetchone()
                if hit:
                    last_seq, last_rev = int(hit["last_seq"] or 0), int(hit["last_revision"] or 0)

            acks: List[Dict[str, Any]] = []
            applied_any = False
            absolute_task = None
            rev_start = revision
            first_new_from: Optional[int] = None
            deltas: List[Dict[str, Any]] = []
            list_id, list_sig = row["list_id"], row["list_sig"]

            for item in parsed:
                op = item["op"]
                seq = item["seq"]
                duplicate = False
                if device_id and seq is not None:
                    if seq <= last_seq:
                        duplicate = True
                    elif seq != last_seq + 1:
                        raise ApiError("同步序号异常，请刷新后重试", 409, code="seq_gap")
                if duplicate:
                    if op in ("add", "sub"):
                        acks.append({
                            "seq": seq, "op": op, "name": item["name"],
                            "count": votes.get(item["name"], 0), "delta": 0, "duplicate": True,
                        })
                    continue

                if op in ("add", "sub"):
                    name = item["name"]
                    if not isinstance(name, str) or name not in votes:
                        raise ApiError("该学生不在名单中")
                    before = votes[name]
                    after = before + 1 if op == "add" else max(0, before - 1)
                    votes[name] = after
                    if first_new_from is None:
                        first_new_from = revision + 1
                    revision += 1
                    applied_any = True
                    delta = after - before
                    ack = {"seq": seq, "op": op, "name": name, "delta": delta, "count": after}
                    acks.append(ack)
                    deltas.append({"name": name, "delta": delta, "count": after})
                elif op == "reset":
                    votes = {n: 0 for n in names_now}
                    if first_new_from is None:
                        first_new_from = revision + 1
                    revision += 1
                    applied_any = True
                    acks.append({"seq": seq, "op": "reset", "duplicate": False})
                    absolute_task = True
                elif op == "set_names":
                    new_roster = item["roster"]
                    new_names = names_mod.roster_names(new_roster)
                    votes = {n: int(votes.get(n, 0)) for n in new_names}
                    roster = new_roster
                    names_now = new_names
                    list_id, list_sig = None, None
                    if first_new_from is None:
                        first_new_from = revision + 1
                    revision += 1
                    applied_any = True
                    acks.append({"seq": seq, "op": "set_names", "duplicate": False})
                    absolute_task = True

                if device_id and seq is not None and seq > last_seq:
                    last_seq = seq

            total = sum(votes.values())
            now = store.now_iso()
            conn.execute(
                "UPDATE counter_tasks SET roster=?, votes=?, total_votes=?, revision=?, "
                "list_id=?, list_sig=?, updated_at=? WHERE id=?",
                (
                    store.dumps(roster), store.dumps(votes), total, revision,
                    list_id, list_sig, now, int(task_id),
                ),
            )
            if device_id:
                conn.execute(
                    "INSERT INTO counter_device_seq (task_id, device_id, last_seq, last_revision) "
                    "VALUES (?,?,?,?) ON CONFLICT(task_id, device_id) DO UPDATE SET "
                    "last_seq=excluded.last_seq, last_revision=excluded.last_revision",
                    (int(task_id), device_id, last_seq, revision),
                )
            full_task = task_full(conn, _task_row(conn, task_id))
            box.update({
                "task": full_task if absolute_task else None,
                "acks": acks,
                "applied_any": applied_any,
                "absolute": bool(absolute_task),
                "deltas": deltas,
                "revision": revision,
                "from_revision": (first_new_from or 0) if applied_any else 0,
                "total_votes": total,
            })
            return None

        store.get().write(run)
        if box["absolute"]:
            realtime.hub.broadcast(
                realtime.task_room(CHANNEL, task_id),
                {"type": "state", "task": box["task"]},
                exclude_conn_id=exclude,
            )
            realtime.hub.broadcast(
                realtime.list_room(CHANNEL),
                {"type": "votes_changed", "task_id": int(task_id), "total_votes": box["total_votes"]},
            )
        elif box["applied_any"]:
            realtime.hub.broadcast(
                realtime.task_room(CHANNEL, task_id),
                {
                    "type": "ops",
                    "task_id": int(task_id),
                    "from_revision": box["from_revision"],
                    "revision": box["revision"],
                    "total_votes": box["total_votes"],
                    "ops": box["deltas"],
                },
                exclude_conn_id=exclude,
            )
            realtime.hub.broadcast(
                realtime.list_room(CHANNEL),
                {"type": "votes_changed", "task_id": int(task_id), "total_votes": box["total_votes"]},
            )
        return jsonify({
            "success": True,
            "revision": box["revision"],
            "from_revision": box["from_revision"],
            "total_votes": box["total_votes"],
            "ops": box["acks"],
            "task": box["task"],
            "tag": tag,
        })

    @sock.route("/api/counter/ws")
    def counter_ws(ws):
        task_id = request.args.get("task_id")
        try:
            tid = int(task_id) if task_id not in (None, "") else None
        except (TypeError, ValueError):
            tid = None
        peer = realtime.Peer(ws)
        if tid is not None:
            realtime.hub.join(realtime.task_room(CHANNEL, tid), peer)
        else:
            realtime.hub.join(realtime.list_room(CHANNEL), peer)
        peer.send({"type": "hello", "conn_id": peer.id, "heartbeat": 5, "proto": 2})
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
                elif mtype == "device":
                    peer.device_id = msg.get("device_id")
                elif mtype == "state_request":
                    if tid is not None:
                        def q(conn):
                            row = _task_row(conn, tid)
                            if not row:
                                return None, 0, 0
                            seq = rev = 0
                            if peer.device_id:
                                hit = conn.execute(
                                    "SELECT last_seq, last_revision FROM counter_device_seq "
                                    "WHERE task_id=? AND device_id=?",
                                    (tid, peer.device_id),
                                ).fetchone()
                                if hit:
                                    seq, rev = int(hit["last_seq"] or 0), int(hit["last_revision"] or 0)
                            return task_full(conn, row), seq, rev

                        task, seq, rev = store.get().read(q)
                        if task:
                            peer.send({
                                "type": "state", "task": task,
                                "device_seq": seq, "device_revision": rev,
                            })
                elif mtype == "tasks_request":
                    peer.send({"type": "tasks_changed"})
        finally:
            realtime.hub.leave_all(peer)
