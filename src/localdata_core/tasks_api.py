"""易任务本地 API（自研实现）：/api/tasks* 与 /api/tasks/ws。"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional

from flask import jsonify, request

from . import names as names_mod
from . import realtime, store, sync
from .store import ApiError

CHANNEL = "tasks"
MAX_TASKS = 50
VALID_OPS = ("set_progress", "set_stars", "reset", "set_names")
VALID_MODES = ("percent", "steps", "once")
MAX_OPS_PER_BATCH = 100


def _norm_mode(raw: Any) -> str:
    return raw if raw in VALID_MODES else "percent"


def _norm_steps(raw: Any) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return 3
    try:
        value = int(float(raw))
    except (TypeError, ValueError):
        return 3
    return max(2, min(20, value))


def _roster_of(row: sqlite3.Row) -> Dict[str, Any]:
    roster = store.loads(row["roster"], {}) or {}
    roster.setdefault("namesData", [])
    roster.setdefault("groupedByLetter", {})
    roster.setdefault("availableLetters", [])
    roster["mode"] = _norm_mode(roster.get("mode"))
    roster["steps"] = _norm_steps(roster.get("steps"))
    return roster


def _clamped_map(raw: Any, names: List[str], hi: int) -> Dict[str, int]:
    data = raw if isinstance(raw, dict) else {}
    out = {}
    for name in names:
        try:
            value = int(round(float(data.get(name, 0) or 0)))
        except (TypeError, ValueError):
            value = 0
        out[name] = max(0, min(hi, value))
    return out


def _state_of(row: sqlite3.Row) -> Dict[str, Any]:
    roster = _roster_of(row)
    names = names_mod.roster_names(roster)
    state = dict(roster)
    state["progress"] = _clamped_map(store.loads(row["progress"], {}), names, 100)
    state["stars"] = _clamped_map(store.loads(row["stars"], {}), names, 5)
    return state


def _list_meta(conn: sqlite3.Connection, list_id: Optional[int]) -> Dict[str, Any]:
    if not list_id:
        return {}
    row = conn.execute("SELECT name FROM lists WHERE id=?", (int(list_id),)).fetchone()
    return {"name": row["name"]} if row else {}


def _summarize(state: Dict[str, Any]) -> Dict[str, int]:
    names = [it["name"] for it in state.get("namesData") or [] if isinstance(it, dict)]
    progress = state.get("progress") or {}
    values = [int(progress.get(n, 0) or 0) for n in names]
    total = len(names)
    completed = sum(1 for v in values if v >= 100)
    percent = int(round(sum(values) / total)) if total else 0
    return {
        "item_count": total,
        "completed_count": completed,
        "progress_percent": max(0, min(100, percent)),
    }


def _brief(conn: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    state = _state_of(row)
    summary = _summarize(state)
    meta = _list_meta(conn, row["list_id"])
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "mode": state["mode"],
        "steps": state["steps"],
        "item_count": summary["item_count"],
        "completed_count": summary["completed_count"],
        "progress_percent": summary["progress_percent"],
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
    return conn.execute("SELECT * FROM teach_tasks WHERE id=?", (int(task_id),)).fetchone()


def _get_task_or_404(conn: sqlite3.Connection, task_id: int) -> sqlite3.Row:
    row = _task_row(conn, task_id)
    if not row:
        raise ApiError("任务不存在", 404)
    return row


def _resolve_bound_list(conn: sqlite3.Connection, raw_list_id: Any):
    try:
        list_id = int(str(raw_list_id).strip())
    except (TypeError, ValueError):
        raise ApiError("缺少 list_id 参数")
    row = conn.execute("SELECT * FROM lists WHERE id=?", (list_id,)).fetchone()
    if not row:
        raise ApiError("名单不存在", 404)
    items = sync.get_list_items(conn, list_id)
    if not items:
        raise ApiError("该名单还没有学生，请先往名单里添加学生")
    return list_id, [it["name"] for it in items], sync.list_signature(conn, list_id)


def _build_roster(raw_names: Any, mode: Any = "percent", steps: Any = 3) -> Dict[str, Any]:
    if not isinstance(raw_names, list):
        raise ApiError("names 必须是数组")
    roster = names_mod.build_roster(raw_names)
    roster["mode"] = _norm_mode(mode)
    roster["steps"] = _norm_steps(steps)
    return roster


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


def _sync_row(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
    if row["list_id"] and sync.reconcile_teach_row(conn, row):
        return _task_row(conn, int(row["id"]))
    return row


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


def _overview(conn: sqlite3.Connection, rows: List[sqlite3.Row]) -> Dict[str, Any]:
    tasks: List[Dict[str, Any]] = []
    task_count = len(rows)
    per_student: Dict[str, List[int]] = {}
    for idx, row in enumerate(rows):
        brief = _brief(conn, row)
        tasks.append(brief)
        state = _state_of(row)
        progress = state.get("progress") or {}
        for it in state.get("namesData") or []:
            name = it["name"]
            bucket = per_student.setdefault(name, [0] * task_count)
            bucket[idx] = int(progress.get(name, 0) or 0)

    fully_completed = sum(
        1 for t in tasks if t["item_count"] > 0 and t["completed_count"] == t["item_count"]
    )
    ranked = []
    all_completed = 0
    none_done = 0
    for name, values in per_student.items():
        avg = int(round(sum(values) / task_count)) if task_count else 0
        avg = max(0, min(100, avg))
        ranked.append({"name": name, "progress": avg})
        if task_count and all(v >= 100 for v in values):
            all_completed += 1
        if task_count and all(v <= 0 for v in values):
            none_done += 1
    fastest = sorted(ranked, key=lambda r: (-r["progress"], r["name"]))[:5]
    slowest = sorted(ranked, key=lambda r: (r["progress"], r["name"]))[:5]
    return {
        "tasks": tasks,
        "summary": {
            "task_count": task_count,
            "fully_completed_tasks": fully_completed,
            "student_total": len(per_student),
            "students_all_completed": all_completed,
            "students_none": none_done,
        },
        "fastest": fastest,
        "slowest": slowest,
    }


def register(app, sock) -> None:
    @app.route("/api/tasks", methods=["GET"])
    def api_tasks_list():
        def q(conn):
            rows = conn.execute(
                "SELECT * FROM teach_tasks ORDER BY created_at DESC, id DESC"
            ).fetchall()
            data = _overview(conn, list(rows))
            return {
                "success": True,
                "tasks": data["tasks"],
                "summary": data["summary"],
                "fastest": data["fastest"],
                "slowest": data["slowest"],
                "max_count": MAX_TASKS,
            }

        return jsonify(store.get().read(q))

    @app.route("/api/tasks", methods=["POST"])
    def api_tasks_create():
        data = request.get_json(silent=True) or {}

        def run(conn):
            count = conn.execute("SELECT COUNT(*) FROM teach_tasks").fetchone()[0]
            if int(count) >= MAX_TASKS:
                raise ApiError(f"任务数量已达上限 ({MAX_TASKS})")
            bound_list_id = None
            list_sig = None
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
            roster = _build_roster(names, data.get("mode"), data.get("steps"))
            name = str(data.get("name") or "").strip()[: names_mod.MAX_TASK_NAME_LENGTH] or "未命名任务"
            all_names = names_mod.roster_names(roster)
            now = store.now_iso()
            cur = conn.execute(
                "INSERT INTO teach_tasks (name, roster, progress, stars, list_id, list_sig, "
                "revision, created_at, updated_at) VALUES (?,?,?,?,?,?,0,?,?)",
                (
                    name, store.dumps(roster),
                    store.dumps({n: 0 for n in all_names}), store.dumps({n: 0 for n in all_names}),
                    bound_list_id, list_sig, now, now,
                ),
            )
            return task_full(conn, _task_row(conn, cur.lastrowid))

        task = store.get().write(run)
        realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tasks_changed"})
        return jsonify({"success": True, "task": task}), 201

    @app.route("/api/tasks/<int:task_id>", methods=["GET"])
    def api_tasks_get(task_id: int):
        def run(conn):
            row = _sync_row(conn, _get_task_or_404(conn, task_id))
            return task_full(conn, row)

        return jsonify({"success": True, "task": store.get().write(run)})

    @app.route("/api/tasks/<int:task_id>", methods=["PUT"])
    def api_tasks_update(task_id: int):
        data = request.get_json(silent=True) or {}
        raw_name = data.get("name")
        raw_mode = data.get("mode")
        raw_steps = data.get("steps")
        rebind = "list_id" in data
        if raw_name is None and raw_mode is None and raw_steps is None and not rebind:
            raise ApiError("缺少要修改的内容")
        conn_id = data.get("conn_id")
        exclude = conn_id if isinstance(conn_id, str) and conn_id else None

        def run(conn):
            row = _get_task_or_404(conn, task_id)
            roster = _roster_of(row)
            progress = store.loads(row["progress"], {}) or {}
            stars = store.loads(row["stars"], {}) or {}
            if raw_name is not None:
                name = str(raw_name).strip()[: names_mod.MAX_TASK_NAME_LENGTH] or row["name"]
            else:
                name = row["name"]
            if raw_mode is not None:
                roster["mode"] = _norm_mode(raw_mode)
            if raw_steps is not None:
                roster["steps"] = _norm_steps(raw_steps)
            new_list_id, new_sig = row["list_id"], row["list_sig"]
            if rebind:
                if data.get("list_id") is None:
                    new_list_id, new_sig = None, None
                else:
                    new_list_id, _n, new_sig = _resolve_bound_list(conn, data.get("list_id"))
            now = store.now_iso()
            conn.execute(
                "UPDATE teach_tasks SET name=?, roster=?, list_id=?, list_sig=?, "
                "revision=revision+1, updated_at=? WHERE id=?",
                (name, store.dumps(roster), new_list_id, new_sig, now, int(task_id)),
            )
            row = _task_row(conn, task_id)
            if rebind and new_list_id:
                if sync.reconcile_teach_row(conn, row):
                    row = _task_row(conn, task_id)
            return task_full(conn, row)

        task = store.get().write(run)
        realtime.hub.broadcast(
            realtime.task_room(CHANNEL, task_id), {"type": "state", "task": task},
            exclude_conn_id=exclude,
        )
        realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tasks_changed"})
        return jsonify({"success": True, "task": task})

    @app.route("/api/tasks/<int:task_id>", methods=["DELETE"])
    def api_tasks_delete(task_id: int):
        def run(conn):
            _get_task_or_404(conn, task_id)
            conn.execute("DELETE FROM teach_device_seq WHERE task_id=?", (int(task_id),))
            conn.execute("DELETE FROM teach_tasks WHERE id=?", (int(task_id),))

        store.get().write(run)
        realtime.hub.broadcast(
            realtime.task_room(CHANNEL, task_id),
            {"type": "task_deleted", "task_id": int(task_id)},
        )
        realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tasks_changed"})
        return jsonify({"success": True})

    @app.route("/api/tasks/<int:task_id>/ops", methods=["POST"])
    def api_tasks_ops(task_id: int):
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
                "op": op, "seq": _safe_seq(entry.get("seq")),
                "name": entry.get("name"), "value": entry.get("value"),
            }
            if op == "set_names":
                raw_names = entry.get("names")
                if raw_names is None and isinstance(entry.get("state"), dict):
                    raw_names = [
                        it.get("name")
                        for it in entry["state"].get("namesData", [])
                        if isinstance(it, dict)
                    ]
                item["names"] = raw_names
            parsed.append(item)

        box: Dict[str, Any] = {}

        def run(conn):
            row = _sync_row(conn, _get_task_or_404(conn, task_id))
            roster = _roster_of(row)
            names_now = names_mod.roster_names(roster)
            progress = _clamped_map(store.loads(row["progress"], {}), names_now, 100)
            stars = _clamped_map(store.loads(row["stars"], {}), names_now, 5)
            revision = int(row["revision"] or 0)
            last_seq = 0
            if device_id:
                hit = conn.execute(
                    "SELECT last_seq FROM teach_device_seq WHERE task_id=? AND device_id=?",
                    (int(task_id), device_id),
                ).fetchone()
                if hit:
                    last_seq = int(hit["last_seq"] or 0)

            acks: List[Dict[str, Any]] = []
            applied_any = False
            absolute = False
            rev_start = revision
            first_new_from: Optional[int] = None
            deltas: List[Dict[str, Any]] = []
            list_id, list_sig = row["list_id"], row["list_sig"]

            for item in parsed:
                op, seq = item["op"], item["seq"]
                duplicate = False
                if device_id and seq is not None:
                    if seq <= last_seq:
                        duplicate = True
                    elif seq != last_seq + 1:
                        raise ApiError("同步序号异常，请刷新后重试", 409, code="seq_gap")
                if duplicate:
                    if op == "set_progress":
                        acks.append({
                            "seq": seq, "op": op, "name": item["name"],
                            "value": progress.get(item["name"], 0), "duplicate": True,
                        })
                    elif op == "set_stars":
                        acks.append({
                            "seq": seq, "op": op, "name": item["name"],
                            "value": stars.get(item["name"], 0), "duplicate": True,
                        })
                    continue

                if op in ("set_progress", "set_stars"):
                    name = item["name"]
                    if not isinstance(name, str) or name not in progress:
                        raise ApiError("该学生不在名单中")
                    try:
                        value = int(round(float(item["value"])))
                    except (TypeError, ValueError):
                        raise ApiError("无效的分值")
                    if op == "set_progress":
                        value = max(0, min(100, value))
                        progress[name] = value
                    else:
                        value = max(0, min(5, value))
                        stars[name] = value
                    if first_new_from is None:
                        first_new_from = revision + 1
                    revision += 1
                    applied_any = True
                    acks.append({"seq": seq, "op": op, "name": name, "value": value})
                    deltas.append({"name": name, "op": op, "value": value})
                elif op == "reset":
                    progress = {n: 0 for n in names_now}
                    stars = {n: 0 for n in names_now}
                    if first_new_from is None:
                        first_new_from = revision + 1
                    revision += 1
                    applied_any = True
                    absolute = True
                    acks.append({"seq": seq, "op": "reset", "duplicate": False})
                elif op == "set_names":
                    new_roster = _build_roster(item["names"], roster["mode"], roster["steps"])
                    new_names = names_mod.roster_names(new_roster)
                    progress = {n: int(progress.get(n, 0)) for n in new_names}
                    stars = {n: int(stars.get(n, 0)) for n in new_names}
                    roster = new_roster
                    names_now = new_names
                    list_id, list_sig = None, None
                    if first_new_from is None:
                        first_new_from = revision + 1
                    revision += 1
                    applied_any = True
                    absolute = True
                    acks.append({"seq": seq, "op": "set_names", "duplicate": False})

                if device_id and seq is not None and seq > last_seq:
                    last_seq = seq

            now = store.now_iso()
            conn.execute(
                "UPDATE teach_tasks SET roster=?, progress=?, stars=?, revision=?, "
                "list_id=?, list_sig=?, updated_at=? WHERE id=?",
                (
                    store.dumps(roster), store.dumps(progress), store.dumps(stars), revision,
                    list_id, list_sig, now, int(task_id),
                ),
            )
            if device_id:
                conn.execute(
                    "INSERT INTO teach_device_seq (task_id, device_id, last_seq, last_revision) "
                    "VALUES (?,?,?,?) ON CONFLICT(task_id, device_id) DO UPDATE SET "
                    "last_seq=excluded.last_seq, last_revision=excluded.last_revision",
                    (int(task_id), device_id, last_seq, revision),
                )
            box.update({
                "task": task_full(conn, _task_row(conn, task_id)) if absolute else None,
                "acks": acks,
                "applied_any": applied_any,
                "absolute": absolute,
                "deltas": deltas,
                "revision": revision,
                "from_revision": (first_new_from or 0) if applied_any else 0,
            })

        store.get().write(run)
        if box["absolute"]:
            realtime.hub.broadcast(
                realtime.task_room(CHANNEL, task_id),
                {"type": "state", "task": box["task"]},
                exclude_conn_id=exclude,
            )
        elif box["applied_any"]:
            realtime.hub.broadcast(
                realtime.task_room(CHANNEL, task_id),
                {
                    "type": "ops",
                    "task_id": int(task_id),
                    "from_revision": box["from_revision"],
                    "revision": box["revision"],
                    "ops": box["deltas"],
                },
                exclude_conn_id=exclude,
            )
        if box["applied_any"]:
            realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tasks_changed"})
        return jsonify({
            "success": True,
            "revision": box["revision"],
            "from_revision": box["from_revision"],
            "ops": box["acks"],
            "task": box["task"],
            "tag": tag,
        })

    @sock.route("/api/tasks/ws")
    def tasks_ws(ws):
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
                                    "SELECT last_seq, last_revision FROM teach_device_seq "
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
