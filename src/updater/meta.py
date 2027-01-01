"""数据根目录的 meta.json：schema 版本标记与迁移历史。

## 为什么不放进 settings 表

迁移/修复场景下核心库可能已经损坏 —— 版本标记不能依赖"库可用"自证。
meta.json 是独立文件，库损坏时依旧可读写；它自己损坏则按"待检测状态"
处理（视为基础版本，走全链迁移 + 损坏处置）。
"""
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

META_NAME = 'meta.json'


def meta_path(data_root: Path) -> Path:
    return Path(data_root) / META_NAME


def _empty(version: str) -> Dict[str, Any]:
    return {
        'schema_version': version,
        'app_version': version,
        'created_at': _now(),
        'updated_at': _now(),
        'migrations': [],
    }


def _now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def read_meta(data_root: Path) -> Optional[Dict[str, Any]]:
    """读 meta.json；缺失返回 None，损坏（不可解析/形状不对）也返回 None
    —— 调用方据此走基础版本 + 损坏处置，而不是猜一个版本号。"""
    path = meta_path(data_root)
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    version = raw.get('schema_version')
    if not isinstance(version, str) or not version:
        return None
    if not isinstance(raw.get('migrations'), list):
        raw['migrations'] = []
    return raw


def read_version(data_root: Path) -> Optional[str]:
    """已登记的 schema 版本；缺失/损坏返回 None（= 待检测状态）。"""
    meta = read_meta(data_root)
    return meta['schema_version'] if meta else None


def check_meta(data_root: Path) -> Optional[str]:
    """meta.json 健康检查：缺失或形状正确返回 None；存在但不可解析/形状不对返回原因。

    ``read_meta`` 只能给出"是不是可用"，这里把"不可用"拆成可读的原因，供
    workflow.detect 判定损坏并触发备份/处置。
    """
    path = meta_path(data_root)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return 'parse failed'
    if not isinstance(raw, dict):
        return '格式错误：顶层不是对象'
    version = raw.get('schema_version')
    if not isinstance(version, str) or not version.strip():
        return '格式错误：schema_version 缺失或不是字符串'
    return None


def backup_broken_meta(data_root: Path) -> Optional[Path]:
    """把损坏的 meta.json 改名留档（``meta.json.broken-<时间戳>``）；缺失返回 None。

    与损坏 SQLite 库的留档约定保持一致：覆盖前先保留原文件，事后可人工恢复。
    """
    path = meta_path(data_root)
    if not path.exists():
        return None
    backup = path.with_name(path.name + '.broken-' + time.strftime('%Y%m%d-%H%M%S'))
    try:
        path.replace(backup)
    except OSError:
        return None
    return backup


def write_meta(data_root: Path, schema_version: str, app_version: str,
               migration_record: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """写 meta.json（原子替换）。已有内容尽量保留（迁移历史追加）。"""
    data_root = Path(data_root)
    data_root.mkdir(parents=True, exist_ok=True)
    meta = read_meta(data_root) or _empty(schema_version)
    meta['schema_version'] = schema_version
    meta['app_version'] = app_version
    meta['updated_at'] = _now()
    if migration_record:
        record = dict(migration_record)
        record.setdefault('at', _now())
        meta['migrations'] = (meta.get('migrations') or [])[-49:] + [record]
    tmp = data_root / (META_NAME + '.tmp-%d' % int(time.time() * 1000))
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(meta_path(data_root))
    return meta


def append_migration_record(data_root: Path, record: Dict[str, Any]) -> None:
    meta = read_meta(data_root)
    if meta is None:
        return
    meta['migrations'] = (meta.get('migrations') or [])[-49:] + [record]
    path = meta_path(data_root)
    tmp = path.with_suffix('.json.tmp-%d' % int(time.time() * 1000))
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def migration_history(data_root: Path) -> List[Dict[str, Any]]:
    meta = read_meta(data_root)
    return list(meta.get('migrations') or []) if meta else []
