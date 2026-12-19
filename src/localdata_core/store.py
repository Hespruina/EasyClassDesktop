"""本地数据核的 SQLite 存储层。

桌面端自研实现：所有业务数据保存在单个本地 SQLite 文件
（``<data-dir>/easyclass_local.db``）中，与云端 EasyCore 的表结构无关。
表结构以 JSON 文档为主，方便独立演进。
"""
from __future__ import annotations

import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

LOCK = threading.RLock()
_STORE = None


class ApiError(Exception):
    """业务错误：由 Flask 错误处理器统一转成 {'success': False, 'error': ...}。"""

    def __init__(self, message: str, status: int = 400, code: Optional[str] = None):
        super().__init__(message)
        self.status = int(status)
        self.code = code

SCHEMA = """
CREATE TABLE IF NOT EXISTS lists (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS list_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    list_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    gender TEXT,
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_list_items_list ON list_items(list_id, position, id);

CREATE TABLE IF NOT EXISTS counter_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    roster TEXT NOT NULL,
    votes TEXT NOT NULL DEFAULT '{}',
    list_id INTEGER,
    list_sig TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    total_votes INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS counter_device_seq (
    task_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    last_seq INTEGER NOT NULL DEFAULT 0,
    last_revision INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, device_id)
);

CREATE TABLE IF NOT EXISTS teach_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    roster TEXT NOT NULL,
    progress TEXT NOT NULL DEFAULT '{}',
    stars TEXT NOT NULL DEFAULT '{}',
    list_id INTEGER,
    list_sig TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS teach_device_seq (
    task_id INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    last_seq INTEGER NOT NULL DEFAULT 0,
    last_revision INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (task_id, device_id)
);

CREATE TABLE IF NOT EXISTS score_tables (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    list_id INTEGER NOT NULL,
    offset_mode TEXT NOT NULL DEFAULT 'none',
    offset_plus INTEGER NOT NULL DEFAULT 1,
    offset_minus INTEGER NOT NULL DEFAULT 1,
    archive_cycle TEXT NOT NULL DEFAULT 'manual',
    archive_days INTEGER,
    initial_score INTEGER NOT NULL DEFAULT 0,
    next_archive_at TEXT,
    group_package_kind TEXT,
    group_package_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS score_students (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_id INTEGER NOT NULL,
    item_id INTEGER,
    name TEXT NOT NULL,
    gender TEXT,
    add_score INTEGER NOT NULL DEFAULT 0,
    deduct_score INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_score_students_table ON score_students(table_id, id);
CREATE TABLE IF NOT EXISTS score_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_id INTEGER NOT NULL,
    student_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    value INTEGER NOT NULL,
    reason TEXT,
    extra TEXT,
    offset_mode TEXT,
    offset_plus INTEGER,
    offset_minus INTEGER,
    origin_id INTEGER,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_score_ledger_table ON score_ledger(table_id, id);
CREATE TABLE IF NOT EXISTS score_archives (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_id INTEGER NOT NULL,
    label TEXT,
    student_count INTEGER NOT NULL DEFAULT 0,
    total_add INTEGER NOT NULL DEFAULT 0,
    total_deduct INTEGER NOT NULL DEFAULT 0,
    snapshot TEXT NOT NULL,
    archived_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS score_reasons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL UNIQUE,
    last_used_at TEXT NOT NULL,
    use_count INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS seat_charts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    list_id INTEGER NOT NULL,
    allow_empty INTEGER NOT NULL DEFAULT 1,
    layout TEXT,
    arrangement TEXT,
    arranged_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS group_packages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    list_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS student_groups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    package_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS group_members (
    group_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, name)
);

CREATE TABLE IF NOT EXISTS textcounter_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    char_count INTEGER NOT NULL,
    sensitivity TEXT NOT NULL,
    threshold REAL NOT NULL,
    width INTEGER NOT NULL,
    height INTEGER NOT NULL,
    thumb BLOB NOT NULL,
    thumb_mime TEXT NOT NULL DEFAULT 'image/jpeg',
    source_name TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def dumps(value: Any) -> str:
    import json

    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(text: Any, default: Any = None) -> Any:
    import json

    if text is None or text == "":
        return default
    if isinstance(text, (dict, list)):
        return text
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


class Store:
    """串行化的 SQLite 访问入口（进程内所有写操作共用一把可重入锁）。"""

    def __init__(self, db_path: str | os.PathLike):
        self.path = str(db_path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with LOCK:
            conn = self._connect()
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.executescript(SCHEMA)
                conn.commit()
            finally:
                conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def read(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        with LOCK:
            conn = self._connect()
            try:
                return fn(conn)
            finally:
                conn.close()

    def write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        with LOCK:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                result = fn(conn)
                conn.execute("COMMIT")
                return result
            except BaseException:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
            finally:
                conn.close()


def init(data_dir: str | os.PathLike) -> Store:
    global _STORE
    _STORE = Store(Path(data_dir) / "easyclass_local.db")
    return _STORE


def get() -> Store:
    if _STORE is None:
        raise RuntimeError("localdata store 尚未初始化")
    return _STORE
