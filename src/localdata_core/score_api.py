"""易积分本地 API（自研实现）：/api/score/* 与 /api/score/ws。

数据模型（与云端不同的独立实现）：
- score_tables   ：积分表配置
- score_students ：每张表的学生（对应名单项 item_id / 姓名 / 加分池 / 扣分池）
- score_ledger   ：当前周期流水（add / deduct / offset）
- score_archives ：归档快照
- score_reasons  ：常用理由
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from flask import jsonify, request

from . import realtime, store, sync
from .store import ApiError

CHANNEL = "score"
MAX_TABLES = 50
MAX_STUDENTS = 1000
MAX_VALUE = 100000
OFFSET_MODES = ("none", "ratio", "direct")
ARCHIVE_CYCLES = ("week", "month", "year", "lunar", "days", "manual")
VALID_OPS = ("add", "deduct", "archive", "reset", "branch")
_CN = ZoneInfo("Asia/Shanghai")


# ==================== 小工具 ====================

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


def _clamp_int(value: Any, lo: int, hi: int, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


def _norm_table_name(raw: Any) -> str:
    name = str(raw or "").strip()[:30]
    return name or "未命名积分表"


def _norm_mode(raw: Any) -> str:
    return raw if raw in OFFSET_MODES else "none"


def _norm_pair(plus: Any, minus: Any, mode: str) -> Tuple[int, int]:
    if mode != "ratio":
        return 1, 1
    return _clamp_int(plus, 1, 50, 1), _clamp_int(minus, 1, 50, 1)


def _norm_cycle(raw: Any) -> str:
    return raw if raw in ARCHIVE_CYCLES else "manual"


def _norm_days(raw: Any, cycle: str) -> Optional[int]:
    if cycle != "days":
        return None
    return _clamp_int(raw, 1, 3650, 7)


def _norm_initial(raw: Any) -> int:
    return _clamp_int(raw, -100000, 100000, 0)


def _norm_value(raw: Any) -> int:
    if isinstance(raw, bool):
        raise ApiError("请输入有效分值")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ApiError("请输入有效分值")
    if value < 1:
        raise ApiError("分值必须为正整数")
    if value > MAX_VALUE:
        raise ApiError(f"分值超过上限 ({MAX_VALUE})")
    return value


def _norm_reason(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    text = str(raw).strip()[:200]
    return text or None


def _cycle_label(cycle: str, days: Optional[int]) -> str:
    return {
        "week": "自然周", "month": "自然月", "year": "自然年",
        "lunar": "中国传统年", "days": f"每 {days or 7} 天", "manual": "手动归档",
    }.get(cycle, "手动归档")


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compute_next_archive_at(cycle: str, days: Optional[int] = None,
                            now: Optional[datetime] = None) -> Optional[str]:
    cycle = str(cycle or "").strip().lower()
    if cycle == "manual" or cycle not in ARCHIVE_CYCLES:
        return None
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local = now.astimezone(_CN)
    if cycle == "days":
        n = max(1, min(int(days or 7), 3650))
        return _iso(now + timedelta(days=n))
    if cycle == "week":
        ahead = (7 - local.weekday()) % 7 or 7
        nxt = (local + timedelta(days=ahead)).replace(hour=0, minute=0, second=0, microsecond=0)
        return _iso(nxt)
    if cycle == "month":
        nxt = (local.replace(day=1) + timedelta(days=32)).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0)
        return _iso(nxt)
    if cycle == "year":
        nxt = local.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        if nxt <= local:
            nxt = nxt.replace(year=nxt.year + 1)
        return _iso(nxt)
    if cycle == "lunar":
        try:
            from zhdate import ZhDate
        except Exception:
            ZhDate = None
        naive = local.replace(tzinfo=None)
        if ZhDate is not None:
            try:
                cur = ZhDate.from_datetime(naive)
                for year in range(cur.lunar_year, cur.lunar_year + 2):
                    newyear = ZhDate(year, 1, 1).to_datetime()
                    if newyear > naive:
                        return _iso(newyear.replace(tzinfo=_CN))
            except Exception:
                pass
        fallback = local.replace(year=local.year + 1, month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        return _iso(fallback)
    return None


# ==================== 序列化 ====================

def _list_name(conn: sqlite3.Connection, list_id: int) -> Optional[str]:
    row = conn.execute("SELECT name FROM lists WHERE id=?", (int(list_id),)).fetchone()
    return row["name"] if row else None


def _balances(conn: sqlite3.Connection, row: sqlite3.Row) -> List[Dict[str, Any]]:
    initial = int(row["initial_score"] or 0)
    students = conn.execute(
        "SELECT * FROM score_students WHERE table_id=? ORDER BY id ASC", (int(row["id"]),)
    ).fetchall()
    return [
        {
            "id": int(s["id"]),
            "table_id": int(row["id"]),
            "item_id": int(s["item_id"]) if s["item_id"] is not None else None,
            "name": s["name"],
            "gender": s["gender"],
            "initial_score": initial,
            "add_score": int(s["add_score"] or 0),
            "deduct_score": int(s["deduct_score"] or 0),
            "created_at": s["created_at"],
            "updated_at": s["updated_at"],
        }
        for s in students
    ]


def table_public(conn: sqlite3.Connection, row: sqlite3.Row, with_balances: bool = False) -> Dict[str, Any]:
    out = {
        "id": int(row["id"]),
        "name": row["name"],
        "list_id": int(row["list_id"]),
        "list_name": _list_name(conn, int(row["list_id"])),
        "offset_mode": row["offset_mode"],
        "offset_plus": int(row["offset_plus"] or 1),
        "offset_minus": int(row["offset_minus"] or 1),
        "archive_cycle": row["archive_cycle"],
        "archive_days": int(row["archive_days"]) if row["archive_days"] is not None else None,
        "initial_score": int(row["initial_score"] or 0),
        "next_archive_at": row["next_archive_at"],
        "group_package_kind": row["group_package_kind"],
        "group_package_id": int(row["group_package_id"]) if row["group_package_id"] is not None else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if with_balances:
        out["balances"] = _balances(conn, row)
    return out


def table_full(conn: sqlite3.Connection, table_id: int, with_balances: bool = True) -> Optional[Dict[str, Any]]:
    row = _table_row(conn, table_id)
    if not row:
        return None
    return table_public(conn, row, with_balances=with_balances)


def _table_row(conn: sqlite3.Connection, table_id: int):
    return conn.execute("SELECT * FROM score_tables WHERE id=?", (int(table_id),)).fetchone()


def _table_or_404(conn: sqlite3.Connection, table_id: int) -> sqlite3.Row:
    row = _table_row(conn, table_id)
    if not row:
        raise ApiError("积分表不存在", 404)
    return row


def broadcast_state(conn: sqlite3.Connection, table_id: int) -> None:
    full = table_full(conn, table_id, with_balances=True)
    if full:
        realtime.hub.broadcast(realtime.task_room(CHANNEL, table_id), {"type": "state", "table": full})


def broadcast_states(table_ids) -> None:
    def q(conn):
        for tid in table_ids or []:
            broadcast_state(conn, tid)

    store.get().read(q)


# ==================== 流水读取与统计 ====================

def _all_ledger(conn: sqlite3.Connection, table_id: int) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT l.*, s.name AS s_name, s.item_id AS s_item_id FROM score_ledger l "
        "LEFT JOIN score_students s ON s.id = l.student_id "
        "WHERE l.table_id=? ORDER BY l.id ASC",
        (int(table_id),),
    ).fetchall()
    entries: List[Dict[str, Any]] = []
    for r in rows:
        extra = store.loads(r["extra"], None)
        entries.append({
            "id": int(r["id"]),
            "table_id": int(r["table_id"]),
            "student_id": int(r["student_id"]),
            "item_id": r["s_item_id"],
            "name": r["s_name"],
            "kind": r["kind"],
            "value": int(r["value"] or 0),
            "reason": r["reason"],
            "extra": extra if isinstance(extra, dict) else None,
            "origin_id": r["origin_id"],
            "created_at": r["created_at"],
            "revoked_at": r["revoked_at"],
            "is_revoked": bool(r["revoked_at"]),
        })
    offsets: Dict[int, Dict[str, int]] = {}
    for e in entries:
        if e["kind"] == "offset" and not e["is_revoked"] and e["origin_id"]:
            extra = e["extra"] or {}
            offsets[int(e["origin_id"])] = {
                "entry_id": e["id"],
                "add": int(extra.get("add") or e["value"] or 0),
                "deduct": int(extra.get("deduct") or e["value"] or 0),
            }
    for e in entries:
        e["offset"] = offsets.get(e["id"]) if e["kind"] in ("add", "deduct") else None
    return entries


def _parse_score_filter(raw: str) -> Tuple[Optional[int], Optional[str], bool]:
    text = (raw or "").strip()
    if not text:
        return None, None, True
    table = str.maketrans("０１２３４５６７８９＋－−", "0123456789+--")
    text = text.translate(table)
    kind = None
    if text[0] in "+-":
        kind = "add" if text[0] == "+" else "deduct"
        text = text[1:].strip()
    if not text.isdigit():
        return None, None, False
    return int(text), kind, True


def _apply_offset(add: int, deduct: int, mode: str, plus: int, minus: int):
    if mode == "none" or add <= 0 or deduct <= 0:
        return add, deduct, 0, 0
    if mode == "direct":
        k = min(add, deduct)
        return add - k, deduct - k, k, k
    if mode == "ratio":
        p = max(1, int(plus or 1))
        m = max(1, int(minus or 1))
        k = min(add // p, deduct // m)
        return add - k * p, deduct - k * m, k * p, k * m
    return add, deduct, 0, 0


def _do_archive(conn: sqlite3.Connection, row: sqlite3.Row, label: str, now_text: str) -> int:
    tid = int(row["id"])
    students = conn.execute(
        "SELECT * FROM score_students WHERE table_id=? ORDER BY id ASC", (tid,)
    ).fetchall()
    ledger = _all_ledger(conn, tid)
    snap_balances = [
        {
            "item_id": s["item_id"], "name": s["name"], "gender": s["gender"],
            "initial_score": int(row["initial_score"] or 0),
            "add_score": int(s["add_score"] or 0), "deduct_score": int(s["deduct_score"] or 0),
        }
        for s in students
    ]
    snap_ledger = [
        {
            "item_id": e["item_id"], "name": e["name"], "kind": e["kind"], "value": e["value"],
            "extra": e["extra"], "reason": e["reason"], "revoked_at": e["revoked_at"],
            "created_at": e["created_at"],
        }
        for e in ledger
    ]
    total_add = sum(int(s["add_score"] or 0) for s in students)
    total_deduct = sum(int(s["deduct_score"] or 0) for s in students)
    cur = conn.execute(
        "INSERT INTO score_archives (table_id, label, student_count, total_add, total_deduct, "
        "snapshot, archived_at) VALUES (?,?,?,?,?,?,?)",
        (
            tid, label, len(students), total_add, total_deduct,
            store.dumps({"balances": snap_balances, "ledger": snap_ledger}), now_text,
        ),
    )
    conn.execute(
        "UPDATE score_students SET add_score=?, deduct_score=0, updated_at=? WHERE table_id=?",
        (int(row["initial_score"] or 0), now_text, tid),
    )
    conn.execute("DELETE FROM score_ledger WHERE table_id=?", (tid,))
    nxt = compute_next_archive_at(row["archive_cycle"], row["archive_days"])
    conn.execute(
        "UPDATE score_tables SET next_archive_at=?, updated_at=? WHERE id=?", (nxt, now_text, tid)
    )
    return int(cur.lastrowid)


def _maybe_auto_archive(conn: sqlite3.Connection, row: sqlite3.Row, now_text: str) -> sqlite3.Row:
    nxt = row["next_archive_at"]
    if not nxt or now_text < nxt:
        return row
    _do_archive(conn, row, _cycle_label(row["archive_cycle"], row["archive_days"]), now_text)
    return _table_row(conn, int(row["id"]))


def _resolve_group_binding(conn: sqlite3.Connection, list_id: int, kind: Any, package_id: Any):
    pid = _parse_int(package_id)
    if kind not in ("manual", "auto") or not pid or pid <= 0:
        return None, None
    if kind == "manual":
        pkg = conn.execute("SELECT * FROM group_packages WHERE id=?", (pid,)).fetchone()
        if not pkg:
            raise ApiError("所选小组包不存在")
        owner_list_id = int(pkg["list_id"])
        label = "小组包"
    else:
        chart = conn.execute("SELECT * FROM seat_charts WHERE id=?", (pid,)).fetchone()
        if not chart:
            raise ApiError("所选座位表不存在")
        owner_list_id = int(chart["list_id"])
        label = "座位表"
    if owner_list_id != int(list_id):
        raise ApiError(f"所选{label}绑定的名单与这张积分表的名单不一致，只能选同一份名单的{label}")
    return kind, pid


def _reconcile_if_bound(conn: sqlite3.Connection, row: sqlite3.Row) -> sqlite3.Row:
    if row["list_id"] and sync.reconcile_score_table(conn, row):
        return _table_row(conn, int(row["id"]))
    return row


def _reason_upsert(conn: sqlite3.Connection, text: str, now: str) -> None:
    cur = conn.execute(
        "UPDATE score_reasons SET last_used_at=?, use_count=use_count+1 WHERE text=?", (now, text)
    )
    if cur.rowcount == 0:
        conn.execute(
            "INSERT INTO score_reasons (text, last_used_at, use_count) VALUES (?,?,1)", (text, now)
        )


# ==================== 路由 ====================

def register(app, sock) -> None:
    @app.route("/api/score/tables", methods=["GET"])
    def api_score_list():
        def q(conn):
            rows = conn.execute("SELECT * FROM score_tables ORDER BY updated_at DESC, id DESC").fetchall()
            now = store.now_iso()
            tables = []
            for row in rows:
                if row["next_archive_at"] and now >= row["next_archive_at"]:
                    _maybe_auto_archive(conn, row, now)
                    row = _table_row(conn, int(row["id"]))
                    if not row:
                        continue
                public = table_public(conn, row, with_balances=False)
                agg = conn.execute(
                    "SELECT COUNT(*) AS n, COALESCE(SUM(add_score),0) AS ta, "
                    "COALESCE(SUM(deduct_score),0) AS td FROM score_students WHERE table_id=?",
                    (int(row["id"]),),
                ).fetchone()
                public["item_count"] = int(agg["n"] or 0)
                public["total_add"] = int(agg["ta"] or 0)
                public["total_deduct"] = int(agg["td"] or 0)
                tables.append(public)
            return {"success": True, "tables": tables, "max_count": MAX_TABLES}

        return jsonify(store.get().write(q))

    @app.route("/api/score/tables", methods=["POST"])
    def api_score_create():
        data = request.get_json(silent=True) or {}
        list_id = _parse_int(data.get("list_id"))
        if list_id is None:
            raise ApiError("缺少 list_id 参数")
        mode = _norm_mode(data.get("offset_mode"))
        plus, minus = _norm_pair(data.get("offset_plus"), data.get("offset_minus"), mode)
        cycle = _norm_cycle(data.get("archive_cycle"))
        days = _norm_days(data.get("archive_days"), cycle)
        initial = _norm_initial(data.get("initial_score"))
        name = _norm_table_name(data.get("name"))

        def run(conn):
            if not conn.execute("SELECT 1 FROM lists WHERE id=?", (int(list_id),)).fetchone():
                raise ApiError("名单不存在", 404)
            items = sync.get_list_items(conn, int(list_id))
            if not items:
                raise ApiError("该名单还没有学生，请先往名单里添加学生")
            if len(items) > MAX_STUDENTS:
                raise ApiError(f"名单人数超过上限 ({MAX_STUDENTS} 人)")
            count = conn.execute("SELECT COUNT(*) FROM score_tables").fetchone()[0]
            if int(count) >= MAX_TABLES:
                raise ApiError(f"积分表数量已达上限 ({MAX_TABLES})")
            gp_kind, gp_id = _resolve_group_binding(
                conn, int(list_id), data.get("group_package_kind"), data.get("group_package_id")
            )
            now = store.now_iso()
            next_at = compute_next_archive_at(cycle, days)
            cur = conn.execute(
                "INSERT INTO score_tables (name, list_id, offset_mode, offset_plus, offset_minus, "
                "archive_cycle, archive_days, initial_score, next_archive_at, group_package_kind, "
                "group_package_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    name, int(list_id), mode, plus, minus, cycle, days, initial, next_at,
                    gp_kind, gp_id, now, now,
                ),
            )
            tid = int(cur.lastrowid)
            for it in items:
                conn.execute(
                    "INSERT INTO score_students (table_id, item_id, name, gender, add_score, "
                    "deduct_score, created_at, updated_at) VALUES (?,?,?,?,?,0,?,?)",
                    (tid, int(it["id"]), it["name"], it["gender"], initial, now, now),
                )
            return table_public(conn, _table_row(conn, tid), with_balances=True)

        table = store.get().write(run)
        realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tables_changed"})
        return jsonify({"success": True, "table": table}), 201

    @app.route("/api/score/tables/<int:table_id>", methods=["GET"])
    def api_score_get(table_id: int):
        def run(conn):
            row = _reconcile_if_bound(conn, _table_or_404(conn, table_id))
            public = table_public(conn, row, with_balances=True)
            public["access"] = "write"
            return public

        return jsonify({"success": True, "table": store.get().write(run)})

    @app.route("/api/score/tables/<int:table_id>", methods=["PUT"])
    def api_score_update(table_id: int):
        data = request.get_json(silent=True) or {}
        allowed = (
            "name", "offset_mode", "offset_plus", "offset_minus", "archive_cycle",
            "archive_days", "initial_score", "list_id", "group_package_kind", "group_package_id",
        )
        if not any(k in data for k in allowed):
            raise ApiError("缺少要修改的字段")

        def run(conn):
            cur_row = _table_or_404(conn, table_id)
            mode = _norm_mode(data["offset_mode"]) if data.get("offset_mode") is not None else cur_row["offset_mode"]
            raw_plus = data.get("offset_plus") if data.get("offset_plus") is not None else cur_row["offset_plus"]
            raw_minus = data.get("offset_minus") if data.get("offset_minus") is not None else cur_row["offset_minus"]
            plus, minus = _norm_pair(raw_plus, raw_minus, mode)
            new_name = _norm_table_name(data.get("name")) if data.get("name") is not None else cur_row["name"]
            cycle = _norm_cycle(data["archive_cycle"]) if data.get("archive_cycle") is not None else cur_row["archive_cycle"]
            raw_days = data.get("archive_days") if data.get("archive_days") is not None else cur_row["archive_days"]
            days = _norm_days(raw_days, cycle)
            cycle_changed = any(k in data for k in ("archive_cycle", "archive_days"))
            next_at = compute_next_archive_at(cycle, days) if cycle_changed else cur_row["next_archive_at"]
            initial = _norm_initial(data["initial_score"]) if data.get("initial_score") is not None else int(cur_row["initial_score"] or 0)

            rebind = "list_id" in data
            new_list_id = int(cur_row["list_id"])
            list_changed = False
            if rebind:
                parsed = _parse_int(data.get("list_id"))
                if parsed is None:
                    raise ApiError("缺少 list_id 参数")
                if parsed != new_list_id:
                    if not conn.execute("SELECT 1 FROM lists WHERE id=?", (parsed,)).fetchone():
                        raise ApiError("名单不存在", 404)
                    items = sync.get_list_items(conn, parsed)
                    if not items:
                        raise ApiError("该名单还没有学生，请先往名单里添加学生")
                    if len(items) > MAX_STUDENTS:
                        raise ApiError(f"名单人数超过上限 ({MAX_STUDENTS} 人)")
                    new_list_id = parsed
                    list_changed = True

            if "group_package_id" in data or "group_package_kind" in data:
                gp_kind, gp_id = _resolve_group_binding(
                    conn, new_list_id, data.get("group_package_kind"), data.get("group_package_id")
                )
            else:
                gp_kind, gp_id = cur_row["group_package_kind"], cur_row["group_package_id"]
                if list_changed and gp_id is not None:
                    gp_kind, gp_id = None, None

            now = store.now_iso()
            conn.execute(
                "UPDATE score_tables SET name=?, list_id=?, offset_mode=?, offset_plus=?, offset_minus=?, "
                "archive_cycle=?, archive_days=?, initial_score=?, next_archive_at=?, "
                "group_package_kind=?, group_package_id=?, updated_at=? WHERE id=?",
                (
                    new_name, new_list_id, mode, plus, minus, cycle, days, initial, next_at,
                    gp_kind, gp_id, now, int(table_id),
                ),
            )
            row = _table_row(conn, table_id)
            if list_changed:
                if sync.reconcile_score_table(conn, row):
                    row = _table_row(conn, table_id)
            return table_public(conn, row, with_balances=True)

        table = store.get().write(run)
        realtime.hub.broadcast(realtime.task_room(CHANNEL, table_id), {"type": "state", "table": table})
        realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tables_changed"})
        return jsonify({"success": True, "table": table})

    @app.route("/api/score/tables/<int:table_id>", methods=["DELETE"])
    def api_score_delete(table_id: int):
        def run(conn):
            _table_or_404(conn, table_id)
            conn.execute("DELETE FROM score_ledger WHERE table_id=?", (int(table_id),))
            conn.execute("DELETE FROM score_archives WHERE table_id=?", (int(table_id),))
            conn.execute("DELETE FROM score_students WHERE table_id=?", (int(table_id),))
            conn.execute("DELETE FROM score_tables WHERE id=?", (int(table_id),))

        store.get().write(run)
        realtime.hub.broadcast(
            realtime.task_room(CHANNEL, table_id),
            {"type": "table_deleted", "table_id": int(table_id)},
        )
        realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tables_changed"})
        return jsonify({"success": True})

    @app.route("/api/score/tables/<int:table_id>/ops", methods=["POST"])
    def api_score_ops(table_id: int):
        data = request.get_json(silent=True) or {}
        op = data.get("op")
        if op not in VALID_OPS:
            raise ApiError("未知操作类型")
        conn_id = data.get("conn_id")
        exclude = conn_id if isinstance(conn_id, str) and conn_id else None

        def run(conn):
            row = _table_or_404(conn, table_id)
            row = _maybe_auto_archive(conn, row, store.now_iso())
            now = store.now_iso()

            if op in ("add", "deduct"):
                row = _reconcile_if_bound(conn, row)
                value = _norm_value(data.get("value"))
                raw_items = data.get("items") or []
                if not isinstance(raw_items, list):
                    raise ApiError("缺少要操作的学生")
                item_ids = []
                for i in raw_items:
                    iv = _parse_int(i)
                    if iv is not None and iv not in item_ids:
                        item_ids.append(iv)
                if not item_ids:
                    raise ApiError("缺少要操作的学生")
                reason = _norm_reason(data.get("reason"))
                mode = row["offset_mode"]
                plus = int(row["offset_plus"] or 1)
                minus = int(row["offset_minus"] or 1)
                for item_id in item_ids:
                    student = conn.execute(
                        "SELECT * FROM score_students WHERE table_id=? AND item_id=?",
                        (int(table_id), item_id),
                    ).fetchone()
                    if not student:
                        raise ApiError("存在不在该积分表中的学生")
                    add = int(student["add_score"] or 0)
                    deduct = int(student["deduct_score"] or 0)
                    if op == "add":
                        add += value
                    else:
                        deduct += value
                    cur = conn.execute(
                        "INSERT INTO score_ledger (table_id, student_id, kind, value, reason, "
                        "offset_mode, offset_plus, offset_minus, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                        (int(table_id), int(student["id"]), op, value, reason, mode, plus, minus, now),
                    )
                    entry_id = int(cur.lastrowid)
                    add, deduct, off_add, off_deduct = _apply_offset(add, deduct, mode, plus, minus)
                    if off_add > 0:
                        conn.execute(
                            "INSERT INTO score_ledger (table_id, student_id, kind, value, extra, "
                            "reason, origin_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                            (
                                int(table_id), int(student["id"]), "offset", off_add,
                                store.dumps({"add": off_add, "deduct": off_deduct}),
                                "加分抵扣扣分", entry_id, now,
                            ),
                        )
                    conn.execute(
                        "UPDATE score_students SET add_score=?, deduct_score=?, updated_at=? WHERE id=?",
                        (add, deduct, now, int(student["id"])),
                    )
                if reason:
                    _reason_upsert(conn, reason, now)
                conn.execute("UPDATE score_tables SET updated_at=? WHERE id=?", (now, int(table_id)))
                return table_public(conn, _table_row(conn, table_id), with_balances=True)

            if op == "archive":
                row = _reconcile_if_bound(conn, row)
                label = _cycle_label(row["archive_cycle"], row["archive_days"])
                archive_id = _do_archive(conn, row, label, now)
                return int(archive_id)

            if op == "reset":
                row = _reconcile_if_bound(conn, row)
                conn.execute(
                    "UPDATE score_students SET add_score=?, deduct_score=0, updated_at=? WHERE table_id=?",
                    (int(row["initial_score"] or 0), now, int(table_id)),
                )
                conn.execute("DELETE FROM score_ledger WHERE table_id=?", (int(table_id),))
                nxt = compute_next_archive_at(row["archive_cycle"], row["archive_days"])
                conn.execute(
                    "UPDATE score_tables SET next_archive_at=?, updated_at=? WHERE id=?",
                    (nxt, now, int(table_id)),
                )
                return None

            if op == "branch":
                archive_id = _parse_int(data.get("archive_id"))
                if archive_id is None:
                    raise ApiError("缺少 archive_id 参数")
                arch = conn.execute(
                    "SELECT * FROM score_archives WHERE id=? AND table_id=?",
                    (archive_id, int(table_id)),
                ).fetchone()
                if not arch:
                    raise ApiError("归档记录不存在或无权访问", 404)
                count = conn.execute("SELECT COUNT(*) FROM score_tables").fetchone()[0]
                if int(count) >= MAX_TABLES:
                    raise ApiError(f"积分表数量已达上限 ({MAX_TABLES})")
                src = _table_row(conn, table_id)
                snap = store.loads(arch["snapshot"], {}) or {}
                new_name = str(data.get("name") or "").strip()[:30] or f"{src['name']}（分支）"
                cur = conn.execute(
                    "INSERT INTO score_tables (name, list_id, offset_mode, offset_plus, offset_minus, "
                    "archive_cycle, archive_days, initial_score, next_archive_at, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,NULL,?,?)",
                    (
                        new_name, int(src["list_id"]), src["offset_mode"], src["offset_plus"],
                        src["offset_minus"], src["archive_cycle"], src["archive_days"],
                        int(src["initial_score"] or 0), now, now,
                    ),
                )
                new_id = int(cur.lastrowid)
                for b in snap.get("balances") or []:
                    if not isinstance(b, dict):
                        continue
                    conn.execute(
                        "INSERT INTO score_students (table_id, item_id, name, gender, add_score, "
                        "deduct_score, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                        (
                            new_id, b.get("item_id"), b.get("name"), b.get("gender"),
                            int(b.get("add_score") or 0), int(b.get("deduct_score") or 0), now, now,
                        ),
                    )
                return table_public(conn, _table_row(conn, new_id), with_balances=True)

            raise ApiError("未知操作类型")

        result = store.get().write(run)
        if op in ("add", "deduct"):
            public = result
            realtime.hub.broadcast(
                realtime.task_room(CHANNEL, table_id), {"type": "state", "table": public},
                exclude_conn_id=exclude,
            )
            realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tables_changed"})
            return jsonify({"success": True, "table": public})
        if op == "archive":
            realtime.hub.broadcast(
                realtime.task_room(CHANNEL, table_id),
                {"type": "state", "table": store.get().read(lambda c: table_full(c, table_id))},
                exclude_conn_id=exclude,
            )
            realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tables_changed"})
            return jsonify({"success": True, "archive_id": result})
        if op == "reset":
            realtime.hub.broadcast(
                realtime.task_room(CHANNEL, table_id),
                {"type": "state", "table": store.get().read(lambda c: table_full(c, table_id))},
                exclude_conn_id=exclude,
            )
            realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tables_changed"})
            return jsonify({"success": True})
        realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tables_changed"})
        return jsonify({"success": True, "table": result}), 201

    @app.route("/api/score/tables/<int:table_id>/ledger", methods=["GET"])
    def api_score_ledger(table_id: int):
        args = request.args

        def q(conn):
            row = _reconcile_if_bound(conn, _table_or_404(conn, table_id))
            entries = _all_ledger(conn, table_id)
            since = args.get("from")
            until = args.get("to")
            limit = _parse_int(args.get("limit")) or 500
            limit = max(1, min(limit, 2000))
            name_q = (args.get("name") or args.get("n") or "").strip()
            reason_q = (args.get("reason") or args.get("r") or "").strip()
            score_raw = (args.get("score") or args.get("s") or "").strip()
            keywords = [k.strip() for k in args.getlist("q") if k and k.strip()]
            score_val, score_kind, valid = _parse_score_filter(score_raw)
            if not valid:
                return {"success": True, "ledger": [], "count": 0}

            def match(e: Dict[str, Any]) -> bool:
                if since and (e["created_at"] or "") < since:
                    return False
                if until and (e["created_at"] or "") > until:
                    return False
                if name_q and name_q.casefold() not in str(e["name"] or "").casefold():
                    return False
                if reason_q and reason_q.casefold() not in str(e["reason"] or "").casefold():
                    return False
                if score_val is not None:
                    if int(e["value"] or 0) != int(score_val):
                        return False
                    if score_kind and e["kind"] != score_kind:
                        return False
                for kw in keywords:
                    hay_name = str(e["name"] or "").casefold()
                    hay_reason = str(e["reason"] or "").casefold()
                    low = kw.casefold()
                    if low not in hay_name and low not in hay_reason:
                        return False
                return True

            filtered = [e for e in entries if match(e)]
            filtered.sort(key=lambda e: (e["created_at"] or "", e["id"]), reverse=True)
            filtered = filtered[:limit]
            for e in filtered:
                e.pop("student_id", None)
            return {"success": True, "ledger": filtered, "count": len(filtered)}

        return jsonify(store.get().read(q))

    @app.route("/api/score/tables/<int:table_id>/ledger/<int:entry_id>/revoke", methods=["POST"])
    def api_score_revoke(table_id: int, entry_id: int):
        data = request.get_json(silent=True) or {}
        conn_id = data.get("conn_id")
        exclude = conn_id if isinstance(conn_id, str) and conn_id else None

        def run(conn):
            row = _table_row(conn, table_id)
            if not row:
                raise ApiError("该记录已不存在（可能已被归档或随名单变动移除）", 404)
            row = _maybe_auto_archive(conn, row, store.now_iso())
            entry = conn.execute(
                "SELECT * FROM score_ledger WHERE id=? AND table_id=?", (int(entry_id), int(table_id))
            ).fetchone()
            if not entry:
                raise ApiError("该记录已不存在（可能已被归档或随名单变动移除）", 404)
            if entry["revoked_at"]:
                raise ApiError("该记录已经撤回过了", 409)
            if entry["kind"] == "offset":
                raise ApiError("自动抵扣由加分/扣分派生，请撤回触发它的那条记录")
            now = store.now_iso()
            conn.execute("UPDATE score_ledger SET revoked_at=? WHERE id=?", (now, int(entry_id)))

            students = conn.execute(
                "SELECT * FROM score_students WHERE table_id=? ORDER BY id ASC", (int(table_id),)
            ).fetchall()
            initial = int(row["initial_score"] or 0)
            pools: Dict[int, List[int]] = {int(s["id"]): [initial, 0] for s in students}
            rows = conn.execute(
                "SELECT * FROM score_ledger WHERE table_id=? AND kind IN ('add','deduct') "
                "AND revoked_at IS NULL ORDER BY id ASC",
                (int(table_id),),
            ).fetchall()
            planned: List[Tuple[int, int, int, int, str]] = []
            for r in rows:
                sid = int(r["student_id"])
                if sid not in pools:
                    continue
                mode = r["offset_mode"] or row["offset_mode"]
                plus = r["offset_plus"] if r["offset_plus"] is not None else row["offset_plus"]
                minus = r["offset_minus"] if r["offset_minus"] is not None else row["offset_minus"]
                if r["kind"] == "add":
                    pools[sid][0] += int(r["value"] or 0)
                else:
                    pools[sid][1] += int(r["value"] or 0)
                a, d, off_add, off_deduct = _apply_offset(
                    pools[sid][0], pools[sid][1], mode, int(plus or 1), int(minus or 1)
                )
                pools[sid][0], pools[sid][1] = a, d
                if off_add > 0:
                    planned.append((sid, int(r["id"]), off_add, off_deduct, r["created_at"]))

            reusable: Dict[int, List[int]] = {}
            existing_offsets = conn.execute(
                "SELECT id, origin_id FROM score_ledger WHERE table_id=? AND kind='offset' "
                "AND revoked_at IS NULL ORDER BY id ASC",
                (int(table_id),),
            ).fetchall()
            for o in existing_offsets:
                origin = int(o["origin_id"]) if o["origin_id"] is not None else 0
                reusable.setdefault(origin, []).append(int(o["id"]))
            for sid, origin_id, off_add, off_deduct, created_at in planned:
                extra = store.dumps({"add": off_add, "deduct": off_deduct})
                bucket = reusable.get(origin_id) or []
                if bucket:
                    oid = bucket.pop(0)
                    conn.execute(
                        "UPDATE score_ledger SET student_id=?, value=?, extra=?, created_at=? WHERE id=?",
                        (sid, off_add, extra, created_at, oid),
                    )
                else:
                    conn.execute(
                        "INSERT INTO score_ledger (table_id, student_id, kind, value, extra, reason, "
                        "origin_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                        (int(table_id), sid, "offset", off_add, extra, "加分抵扣扣分", origin_id, created_at),
                    )
            for bucket in reusable.values():
                for oid in bucket:
                    conn.execute("DELETE FROM score_ledger WHERE id=?", (oid,))
            for s in students:
                conn.execute(
                    "UPDATE score_students SET add_score=?, deduct_score=?, updated_at=? WHERE id=?",
                    (pools[int(s["id"])][0], pools[int(s["id"])][1], now, int(s["id"])),
                )
            conn.execute("UPDATE score_tables SET updated_at=? WHERE id=?", (now, int(table_id)))
            return table_public(conn, _table_row(conn, table_id), with_balances=True)

        table = store.get().write(run)
        realtime.hub.broadcast(
            realtime.task_room(CHANNEL, table_id), {"type": "state", "table": table},
            exclude_conn_id=exclude,
        )
        realtime.hub.broadcast(realtime.list_room(CHANNEL), {"type": "tables_changed"})
        return jsonify({"success": True, "revoked": [int(entry_id)], "table": table})

    @app.route("/api/score/tables/<int:table_id>/overview", methods=["GET"])
    def api_score_overview(table_id: int):
        args = request.args

        def q(conn):
            row = _reconcile_if_bound(conn, _table_or_404(conn, table_id))
            since = args.get("from")
            until = args.get("to")
            include_archived = args.get("include_archived") in ("1", "true", "yes", "on")
            students = conn.execute(
                "SELECT * FROM score_students WHERE table_id=? ORDER BY id ASC", (int(table_id),)
            ).fetchall()
            add_map: Dict[int, int] = {}
            deduct_map: Dict[int, int] = {}
            entries = _all_ledger(conn, table_id)
            for e in entries:
                if e["is_revoked"] or e["kind"] not in ("add", "deduct"):
                    continue
                created = e["created_at"] or ""
                if since and created < since:
                    continue
                if until and created > until:
                    continue
                sid = e["student_id"]
                if e["kind"] == "add":
                    add_map[sid] = add_map.get(sid, 0) + int(e["value"] or 0)
                else:
                    deduct_map[sid] = deduct_map.get(sid, 0) + int(e["value"] or 0)

            rows: List[Dict[str, Any]] = []
            if include_archived:
                by_name_add: Dict[str, int] = {}
                by_name_deduct: Dict[str, int] = {}
                item_by_name: Dict[str, Any] = {}
                gender_by_name: Dict[str, Any] = {}
                for s in students:
                    n = s["name"]
                    by_name_add[n] = by_name_add.get(n, 0) + add_map.get(int(s["id"]), 0)
                    by_name_deduct[n] = by_name_deduct.get(n, 0) + deduct_map.get(int(s["id"]), 0)
                    item_by_name[n] = s["item_id"]
                    gender_by_name[n] = s["gender"]
                archives = conn.execute(
                    "SELECT snapshot FROM score_archives WHERE table_id=? ORDER BY id ASC", (int(table_id),)
                ).fetchall()
                for a in archives:
                    snap = store.loads(a["snapshot"], {}) or {}
                    id_to_name = {}
                    for b in snap.get("balances") or []:
                        if isinstance(b, dict) and b.get("name"):
                            id_to_name[b.get("item_id")] = b.get("name")
                            item_by_name.setdefault(b.get("name"), b.get("item_id"))
                    for e in snap.get("ledger") or []:
                        if not isinstance(e, dict) or e.get("revoked_at"):
                            continue
                        if e.get("kind") not in ("add", "deduct"):
                            continue
                        created = str(e.get("created_at") or "")
                        if since and created < since:
                            continue
                        if until and created > until:
                            continue
                        name = id_to_name.get(e.get("item_id")) or e.get("name")
                        if not name:
                            continue
                        val = int(e.get("value") or 0)
                        if e["kind"] == "add":
                            by_name_add[name] = by_name_add.get(name, 0) + val
                        else:
                            by_name_deduct[name] = by_name_deduct.get(name, 0) + val
                extra_names = sorted(
                    n for n in set(by_name_add) | set(by_name_deduct) if n not in item_by_name
                )
                seen = set()
                for name in [s["name"] for s in students] + extra_names:
                    if name in seen:
                        continue
                    seen.add(name)
                    rows.append({
                        "item_id": item_by_name.get(name),
                        "name": name,
                        "gender": gender_by_name.get(name),
                        "add": by_name_add.get(name, 0),
                        "deduct": by_name_deduct.get(name, 0),
                    })
            else:
                for s in students:
                    rows.append({
                        "item_id": s["item_id"],
                        "name": s["name"],
                        "gender": s["gender"],
                        "add": add_map.get(int(s["id"]), 0),
                        "deduct": deduct_map.get(int(s["id"]), 0),
                    })

            n = len(rows) if rows else 1
            avg_add = round(sum(r["add"] for r in rows) / n, 2)
            avg_deduct = round(sum(r["deduct"] for r in rows) / n, 2)
            top_add = sorted(rows, key=lambda r: (-r["add"], r["name"]))[:10]
            top_deduct = sorted(rows, key=lambda r: (-r["deduct"], r["name"]))[:10]
            return {
                "success": True,
                "overview": {
                    "avg_add": avg_add,
                    "avg_deduct": avg_deduct,
                    "top_add": top_add,
                    "top_deduct": top_deduct,
                    "rows": rows,
                    "student_count": len(rows),
                },
            }

        return jsonify(store.get().read(q))

    @app.route("/api/score/tables/<int:table_id>/archives", methods=["GET"])
    def api_score_archives(table_id: int):
        def q(conn):
            _table_or_404(conn, table_id)
            rows = conn.execute(
                "SELECT id, label, student_count, total_add, total_deduct, archived_at "
                "FROM score_archives WHERE table_id=? ORDER BY id DESC",
                (int(table_id),),
            ).fetchall()
            return {
                "success": True,
                "archives": [
                    {
                        "id": int(r["id"]), "label": r["label"],
                        "student_count": int(r["student_count"] or 0),
                        "total_add": int(r["total_add"] or 0),
                        "total_deduct": int(r["total_deduct"] or 0),
                        "archived_at": r["archived_at"],
                    }
                    for r in rows
                ],
            }

        return jsonify(store.get().read(q))

    @app.route("/api/score/reasons", methods=["GET"])
    def api_score_reasons():
        limit = _parse_int(request.args.get("limit")) or 20
        limit = max(1, min(limit, 100))

        def q(conn):
            rows = conn.execute(
                "SELECT text, last_used_at, use_count FROM score_reasons "
                "ORDER BY last_used_at DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return {
                "success": True,
                "reasons": [
                    {"text": r["text"], "last_used_at": r["last_used_at"], "use_count": int(r["use_count"] or 0)}
                    for r in rows
                ],
            }

        return jsonify(store.get().read(q))

    @sock.route("/api/score/ws")
    def score_ws(ws):
        table_id = _parse_int(request.args.get("table_id"))
        peer = realtime.Peer(ws)
        if table_id is not None:
            realtime.hub.join(realtime.task_room(CHANNEL, table_id), peer)
        else:
            realtime.hub.join(realtime.list_room(CHANNEL), peer)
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
                elif mtype == "state_request":
                    if table_id is not None:
                        def q(conn):
                            row = _table_row(conn, table_id)
                            if row and row["list_id"] and sync.reconcile_score_table(conn, row):
                                row = _table_row(conn, table_id)
                            return table_public(conn, row, with_balances=True) if row else None

                        table = store.get().write(q)
                        if table:
                            peer.send({"type": "state", "table": table})
        finally:
            realtime.hub.leave_all(peer)
