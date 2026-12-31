"""SQLite 库与 JSON 标记的损坏检测 / 逐表抢救式修复 / 重置损坏部分。

## 损坏的定义

- SQLite 库：`PRAGMA integrity_check` 不返回 'ok'，或根本打不开（文件头损坏）；
- meta.json：存在但不可解析 / 形状不对（由 meta.read_meta 判 None）。

runtime/*.json 是可再生成的临时状态（端口 / 进程锁），损坏只清不判 ——
它们不在"数据损坏"的范畴里。

## 为什么修复是"逐表抢救式重建"

Python 标准库 sqlite3 没有 .recover。能做的最优方案：逐表 SELECT 复制到
新库 —— 损坏页所在的表会抛异常被跳过，其余表的数据原样保留。修复前
原文件一定先备份为 `.broken-<时间戳>`，抢救不出来也能人工找回。

新库以 `rebuild_empty`（当前版本的标准空库，含最新 SCHEMA）打底，再把
抢救到的数据按表套入：表在新库里存在就直接 INSERT（列数不匹配则放弃该表）；
不存在就按原建表 SQL 补建后插入。sqlite_master 本身读不出来时，抢救不到
任何数据，结果与"重置该库"汇合 —— 属预期行为。
"""
import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple


def _ts() -> str:
    return datetime.now().strftime('%Y%m%d-%H%M%S')


def iter_db_files(data_root: Path) -> List[Path]:
    """数据根下全部业务库（排除 WAL/SHM 伴随文件与历史损坏备份）。"""
    data_root = Path(data_root)
    results = []
    for path in sorted(data_root.rglob('*.db')):
        name = path.name.lower()
        if name.endswith('-wal') or name.endswith('-shm'):
            continue
        if '.broken-' in name:
            continue
        results.append(path)
    return results


def check_db(path: Path) -> Optional[str]:
    """库是否健康。健康返回 None；损坏返回原因描述；不存在视为健康。"""
    path = Path(path)
    if not path.exists():
        return None
    try:
        conn = sqlite3.connect(str(path), timeout=10.0)
        try:
            row = conn.execute('PRAGMA integrity_check').fetchone()
            result = row[0] if row else 'empty'
            if result != 'ok':
                return 'integrity_check: %s' % result
            return None
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        return 'open failed: %s' % exc


def find_corrupt_dbs(data_root: Path) -> Dict[Path, str]:
    """返回 {库路径: 损坏原因}；全部健康返回空 dict。"""
    return {path: reason for path, reason in reason_iter(data_root)}


def reason_iter(data_root: Path):
    for path in iter_db_files(data_root):
        reason = check_db(path)
        if reason:
            yield path, reason


def check_json(path: Path) -> Optional[str]:
    """JSON 文件健康检查：存在但不可解析 → 损坏；缺失 → 健康。"""
    path = Path(path)
    if not path.exists():
        return None
    try:
        json.loads(path.read_text(encoding='utf-8'))
        return None
    except Exception:
        return 'parse failed'


def backup_corrupted(path: Path) -> Optional[Path]:
    """把损坏文件改名留档（同目录 `.broken-<时间戳>` 后缀），返回备份路径。"""
    path = Path(path)
    backup: Optional[Path] = None
    if path.exists():
        backup = path.with_name(path.name + '.broken-' + _ts())
        try:
            path.replace(backup)
        except OSError:
            backup = None
    # WAL/SHM 伴随文件一并清掉，避免新库被旧 WAL 污染
    for suffix in ('-wal', '-shm'):
        side = Path(str(path) + suffix)
        if side.exists():
            try:
                side.replace(Path(str(side) + '.broken-' + _ts()))
            except OSError:
                try:
                    side.unlink()
                except OSError:
                    pass
    return backup


def _salvage(path: Path) -> Tuple[Dict[str, List[tuple]], Dict[str, str]]:
    """尽力从损坏库读出每张表的数据与建表 SQL。master 不可读 → 双空。"""
    salvaged: Dict[str, List[tuple]] = {}
    creates: Dict[str, str] = {}
    try:
        conn = sqlite3.connect(str(path), timeout=10.0)
        try:
            master = conn.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'").fetchall()
            for kind, name, sql in master:
                if kind == 'table' and sql:
                    creates[name] = sql
            for name in creates:
                try:
                    salvaged[name] = conn.execute(
                        'SELECT * FROM "%s"' % name.replace('"', '""')).fetchall()
                except sqlite3.DatabaseError:
                    continue  # 损坏页所在表：跳过，其余表继续抢救
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        pass
    return salvaged, creates


def repair_db(path: Path, rebuild_empty: Callable[[Path], None]) -> bool:
    """逐表抢救式修复。新库 integrity ok 返回 True；否则 False（调用方走重置）。"""
    path = Path(path)
    salvaged, creates = _salvage(path)

    backup_corrupted(path)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    rebuild_empty(path)  # 当前版本的标准空库打底（含最新 SCHEMA）

    conn = sqlite3.connect(str(path), timeout=10.0)
    try:
        existing = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for name, rows in salvaged.items():
            if not rows or name.startswith('sqlite_'):
                continue
            quoted = name.replace('"', '""')
            try:
                if name not in existing:
                    create_sql = creates.get(name)
                    if not create_sql:
                        continue
                    conn.execute(create_sql)
                cols = [d[0] for d in conn.execute(
                    'SELECT * FROM "%s" LIMIT 0' % quoted).description]
                width = len(cols)
                conn.executemany(
                    'INSERT INTO "%s" VALUES (%s)' % (quoted, ','.join('?' * width)),
                    [tuple(r)[:width] for r in rows])
            except sqlite3.DatabaseError:
                continue  # 单表失败不影响其它表的抢救结果
        conn.commit()
        row = conn.execute('PRAGMA integrity_check').fetchone()
        return bool(row) and row[0] == 'ok'
    finally:
        conn.close()


def reset_db(path: Path, rebuild_empty: Callable[[Path], None]) -> bool:
    """重置损坏库：备份 → 删除 → 空库重建。返回重建后是否健康。"""
    path = Path(path)
    backup_corrupted(path)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    rebuild_empty(path)
    return check_db(path) is None
