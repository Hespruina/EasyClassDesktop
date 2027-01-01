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
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional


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


def _connect_readonly(path: Path) -> sqlite3.Connection:
    """以只读 URI 打开数据库：不写库内容、不做检查点。

    注意 SQLite 只读打开 WAL 库时仍可能创建/使用 ``-shm`` 共享内存锁索引
    （不是数据），因此 ``check`` 保证的是“数据库内容不被改写”。
    """
    uri = Path(path).resolve().as_uri() + '?mode=ro'
    return sqlite3.connect(uri, uri=True, timeout=10.0)


def check_db(path: Path) -> Optional[str]:
    """库是否健康。健康返回 None；损坏返回原因描述；不存在视为健康。

    优先使用只读 URI 打开，保证检测不改动原文件；只读打开不可行时（例如
    WAL 库缺少 -shm 且无法创建）退回普通连接 —— 打不开不能当作损坏。
    """
    path = Path(path)
    if not path.exists():
        return None
    try:
        try:
            conn = _connect_readonly(path)
        except sqlite3.DatabaseError:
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


def _unlink_quiet(path: Path) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


def repair_db(path: Path, rebuild_empty: Callable[[Path], None]) -> bool:
    """逐表抢救式修复（流式搬运，不把整库读入内存）。

    新库先写在旁边的 ``<库名>.repairing``（当前版本标准空库打底，含最新
    SCHEMA），随后逐表从损坏库分批读取、写入新库；**全部成功后才**备份并
    替换原文件。新库 integrity ok 返回 True；否则删除临时库、原文件保持
    不动并返回 False（调用方走重置）。
    """
    path = Path(path)
    tmp = path.with_name(path.name + '.repairing')
    _unlink_quiet(tmp)
    for suffix in ('-wal', '-shm'):
        _unlink_quiet(Path(str(tmp) + suffix))
    rebuild_empty(tmp)  # 当前版本的标准空库打底（含最新 SCHEMA）

    ok = False
    old = None
    new = None
    try:
        old = sqlite3.connect(str(path), timeout=10.0)
        new = sqlite3.connect(str(tmp), timeout=10.0)
        try:
            master = old.execute(
                "SELECT type, name, sql FROM sqlite_master "
                "WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'").fetchall()
        except sqlite3.DatabaseError:
            master = []  # sqlite_master 本身不可读：抢救不到任何表
        creates = {name: sql for kind, name, sql in master if kind == 'table' and sql}
        existing = {row[0] for row in new.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for name, create_sql in creates.items():
            quoted = name.replace('"', '""')
            try:
                if name not in existing:
                    new.execute(create_sql)
                    existing.add(name)
                cursor = old.execute('SELECT * FROM "%s"' % quoted)
                cols = [d[0] for d in new.execute(
                    'SELECT * FROM "%s" LIMIT 0' % quoted).description]
                width = len(cols)
                insert_sql = 'INSERT INTO "%s" VALUES (%s)' % (
                    quoted, ','.join('?' * width))
                while True:
                    rows = cursor.fetchmany(500)
                    if not rows:
                        break
                    new.executemany(insert_sql, [tuple(r)[:width] for r in rows])
            except sqlite3.DatabaseError:
                continue  # 单表失败不影响其它表的抢救结果
        new.commit()
        try:
            new.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        except sqlite3.DatabaseError:
            pass
        row = new.execute('PRAGMA integrity_check').fetchone()
        ok = bool(row) and row[0] == 'ok'
    except sqlite3.DatabaseError:
        ok = False
    finally:
        for conn in (new, old):
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass

    for suffix in ('-wal', '-shm'):
        _unlink_quiet(Path(str(tmp) + suffix))
    if not ok:
        _unlink_quiet(tmp)
        return False
    # 新库健康：损坏原文件留档后替换（此前原文件全程未被改动）
    backup_corrupted(path)
    try:
        os.replace(tmp, path)
    except OSError:
        _unlink_quiet(tmp)
        return False
    return True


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
