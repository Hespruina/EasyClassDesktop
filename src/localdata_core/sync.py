"""名单 → 绑定产品（易计票 / 易任务 / 易积分）的联动同步。"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional

from . import names as names_mod
from . import store


def get_list_items(conn: sqlite3.Connection, list_id: int) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT id, list_id, name, gender, position, created_at FROM list_items "
        "WHERE list_id=? ORDER BY position ASC, id ASC",
        (int(list_id),),
    ).fetchall()
    return [
        {
            "id": int(r["id"]),
            "list_id": int(r["list_id"]),
            "name": r["name"],
            "gender": r["gender"],
            "sort_order": int(r["position"] or 0),
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def list_signature(conn: sqlite3.Connection, list_id: int) -> Optional[str]:
    """名单内容签名：人数 + 更新时间 + 成员摘要（防止同秒内改动签名不变）。"""
    import hashlib

    row = conn.execute("SELECT updated_at FROM lists WHERE id=?", (int(list_id),)).fetchone()
    if not row:
        return None
    items = conn.execute(
        "SELECT id, name, gender, position FROM list_items WHERE list_id=? "
        "ORDER BY position ASC, id ASC",
        (int(list_id),),
    ).fetchall()
    digest = hashlib.sha1(
        "|".join(f"{r['id']}:{r['name']}:{r['gender']}:{r['position']}" for r in items).encode("utf-8")
    ).hexdigest()[:12]
    return f"{len(items)}:{digest}"


def touch_list_items_changed(conn: sqlite3.Connection, list_id: int) -> None:
    conn.execute("UPDATE lists SET updated_at=? WHERE id=?", (store.now_iso(), int(list_id)))


# ---------- 易计票 ----------

def reconcile_counter_row(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """把单个计票任务与绑定名单对齐（票数按姓名保留）。返回是否发生变更。"""
    list_id = row["list_id"]
    if not list_id:
        return False
    sig = list_signature(conn, list_id)
    if not sig or row["list_sig"] == sig:
        return False
    items = get_list_items(conn, list_id)
    if not items:
        return False
    incoming = []
    seen = set()
    for it in items:
        if it["name"] not in seen:
            seen.add(it["name"])
            incoming.append(it["name"])
    old_roster = store.loads(row["roster"], {}) or {}
    current = names_mod.roster_names(old_roster)
    now = store.now_iso()
    if set(current) == set(incoming):
        conn.execute("UPDATE counter_tasks SET list_sig=? WHERE id=?", (sig, int(row["id"])))
        return False
    roster = names_mod.build_roster(incoming)
    new_names = set(names_mod.roster_names(roster))
    old_votes = store.loads(row["votes"], {}) or {}
    votes = {n: max(0, int(old_votes.get(n, 0) or 0)) for n in new_names}
    total = sum(votes.values())
    conn.execute(
        "UPDATE counter_tasks SET roster=?, votes=?, total_votes=?, revision=revision+1, "
        "list_sig=?, updated_at=? WHERE id=?",
        (store.dumps(roster), store.dumps(votes), total, sig, now, int(row["id"])),
    )
    return True


def sync_counter_for_list(conn: sqlite3.Connection, list_id: int) -> List[int]:
    rows = conn.execute(
        "SELECT * FROM counter_tasks WHERE list_id=?", (int(list_id),)
    ).fetchall()
    changed = []
    for row in rows:
        if reconcile_counter_row(conn, row):
            changed.append(int(row["id"]))
    return changed


# ---------- 易任务 ----------

def reconcile_teach_row(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    list_id = row["list_id"]
    if not list_id:
        return False
    sig = list_signature(conn, list_id)
    if not sig or row["list_sig"] == sig:
        return False
    items = get_list_items(conn, list_id)
    if not items:
        return False
    incoming = []
    seen = set()
    for it in items:
        if it["name"] not in seen:
            seen.add(it["name"])
            incoming.append(it["name"])
    roster_old = store.loads(row["roster"], {}) or {}
    current = names_mod.roster_names(roster_old)
    now = store.now_iso()
    if set(current) == set(incoming):
        conn.execute("UPDATE teach_tasks SET list_sig=? WHERE id=?", (sig, int(row["id"])))
        return False
    mode = roster_old.get("mode", "percent")
    steps = roster_old.get("steps", 3)
    roster = names_mod.build_roster(incoming)
    roster["mode"] = mode
    roster["steps"] = steps
    new_names = set(names_mod.roster_names(roster))
    old_p = store.loads(row["progress"], {}) or {}
    old_s = store.loads(row["stars"], {}) or {}
    progress = {n: _clamp(old_p.get(n, 0), 0, 100) for n in new_names}
    stars = {n: _clamp(old_s.get(n, 0), 0, 5) for n in new_names}
    conn.execute(
        "UPDATE teach_tasks SET roster=?, progress=?, stars=?, revision=revision+1, "
        "list_sig=?, updated_at=? WHERE id=?",
        (store.dumps(roster), store.dumps(progress), store.dumps(stars), sig, now, int(row["id"])),
    )
    return True


def sync_teach_for_list(conn: sqlite3.Connection, list_id: int) -> List[int]:
    rows = conn.execute(
        "SELECT * FROM teach_tasks WHERE list_id=?", (int(list_id),)
    ).fetchall()
    changed = []
    for row in rows:
        if reconcile_teach_row(conn, row):
            changed.append(int(row["id"]))
    return changed


# ---------- 易积分 ----------

def reconcile_score_table(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """积分表严格跟随名单：按姓名对齐学生，保留加分/扣分；移出名单者连同本周期流水删除。"""
    list_id = row["list_id"]
    if not list_id:
        return False
    items = get_list_items(conn, int(list_id))
    if not items:
        return False
    students = conn.execute(
        "SELECT * FROM score_students WHERE table_id=? ORDER BY id ASC", (int(row["id"]),)
    ).fetchall()
    incoming = [(int(it["id"]), it["name"], it["gender"]) for it in items]
    current = {(s["name"], s["item_id"]) for s in students}
    incoming_set = {(n, iid) for iid, n, _g in incoming}
    if current == incoming_set:
        return False
    now = store.now_iso()
    by_name = {s["name"]: s for s in students}
    used_ids = set()
    for iid, name, gender in incoming:
        hit = by_name.get(name)
        if hit is not None:
            used_ids.add(int(hit["id"]))
            if int(hit["item_id"] or 0) != iid or hit["gender"] != gender:
                conn.execute(
                    "UPDATE score_students SET item_id=?, gender=?, updated_at=? WHERE id=?",
                    (iid, gender, now, int(hit["id"])),
                )
        else:
            conn.execute(
                "INSERT INTO score_students (table_id, item_id, name, gender, add_score, "
                "deduct_score, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (int(row["id"]), iid, name, gender, int(row["initial_score"] or 0), 0, now, now),
            )
    for s in students:
        if int(s["id"]) not in used_ids:
            conn.execute(
                "DELETE FROM score_ledger WHERE table_id=? AND student_id=?",
                (int(row["id"]), int(s["id"])),
            )
            conn.execute("DELETE FROM score_students WHERE id=?", (int(s["id"]),))
    conn.execute("UPDATE score_tables SET updated_at=? WHERE id=?", (now, int(row["id"])))
    return True


def sync_score_for_list(conn: sqlite3.Connection, list_id: int) -> List[int]:
    rows = conn.execute(
        "SELECT * FROM score_tables WHERE list_id=?", (int(list_id),)
    ).fetchall()
    changed = []
    for row in rows:
        if reconcile_score_table(conn, row):
            changed.append(int(row["id"]))
    return changed


def _clamp(value: Any, lo: int, hi: int) -> int:
    try:
        v = int(round(float(value)))
    except (TypeError, ValueError):
        v = 0
    return max(lo, min(hi, v))


def broadcast_state_changes(*, counter_ids=(), teach_ids=(), score_ids=()) -> None:
    """同步产生变更后，向各产品房间广播整份权威快照（需在事务提交后调用）。"""
    if counter_ids:
        from . import counter_api

        counter_api.broadcast_states(counter_ids)
    if teach_ids:
        from . import tasks_api

        tasks_api.broadcast_states(teach_ids)
    if score_ids:
        from . import score_api

        score_api.broadcast_states(score_ids)
