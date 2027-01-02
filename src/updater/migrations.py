"""迁移蓝图：每个版本到下一版本的全套步骤（检查 / 迁移 / 转换 / 修复 / 整理）。

## 链式执行模型

`MIGRATIONS` 以 from_version 为键。meta 记录的 schema_version 是链上的游标：
已装 0.0.6（无 meta → 基础版本 0.0.0），目标 0.0.8，则依次执行
`0.0.0 → 0.0.7`、`0.0.7 → 0.0.8` 的全部步骤，每步成功后游标进位；
任一步失败整体失败（原目录未动，副本清理，可安全重试）。

## 怎么加新版本

新版本发布时在 MIGRATIONS 里加一项（from = 上一版）：

    "0.0.7": {
        "to": "0.0.8",
        "steps": [rebuild_indexes, convert_settings_json],
    },

步骤签名 `(ctx: StepContext) -> None`，抛异常即失败。步骤运行在
`_updating` 副本上，`ctx.data_root` 指向副本根；需要空库重建的修复
动作通过 `ctx.rebuild_core_db(path)` 拿到当前版本的 SCHEMA 重建器。
"""
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional

from . import meta as meta_mod

log = logging.getLogger('updater.migrations')


@dataclass
class StepContext:
    """一次迁移链执行的运行时环境（全部动作作用于 _updating 副本）。"""
    data_root: Path                  # 副本根（迁移动作的作用范围）
    from_version: str                # 链起点（meta 游标）
    target_version: str              # 目标版本
    current_cursor: str              # 游标（随链进位，步骤间更新）
    history: List[Dict] = field(default_factory=list)

    def core_db(self) -> Path:
        return self.data_root / 'data' / 'easyclass_local.db'


@dataclass
class MigrationStep:
    """from_version -> to 的一个迁移项；steps 顺序执行。"""
    to: str
    steps: List[Callable[[StepContext], None]]


def _step_baseline_0_0_7(ctx: 'StepContext') -> None:
    """0.0.x → 0.0.7 的基线步骤：核心库可用性终检 + 目录整理已完成。

    损坏检测 / 目录整理是每次运行的固定动作（workflow 层），这里只做
    迁移语义上必需的事：本版本没有数据结构变更，meta 由工作流统一写回。
    预留本函数作为后续步骤的样板。
    """
    core = ctx.core_db()
    if core.exists():
        from . import dbhealth
        reason = dbhealth.check_db(core)
        if reason:
            raise RuntimeError('0.0.7 基线自检未通过：%s' % reason)


#: 迁移蓝图注册表。键 = from_version；每项声明 to 与步骤。
#: v0.0.7：首项 = 基础版本补写 meta + 基线自检（此前版本无 meta）。
MIGRATIONS: Dict[str, MigrationStep] = {
    '0.0.0': MigrationStep(to='0.0.7', steps=[_step_baseline_0_0_7]),
    # v0.0.8：无数据结构变更，空步骤占位保证迁移链不断（0.0.7 已装用户可正常升级）
    '0.0.7': MigrationStep(to='0.0.8', steps=[]),
    # v0.0.9：安装目录安全修复（updater layout 模式 + installer 目录规整），无数据结构变更
    '0.0.8': MigrationStep(to='0.0.9', steps=[]),
    # v0.0.10：无数据结构变更，空步骤占位保证迁移链不断（0.0.9 已装用户可正常升级）
    '0.0.9': MigrationStep(to='0.0.10', steps=[]),
    # v0.0.11：FloDot 系统操作/管理员提权（配置在 flodot/config.json，无核心库结构变更）
    '0.0.10': MigrationStep(to='0.0.11', steps=[]),
    # v0.0.12：启动器多任务队列/任务中心/欢迎页与 FloDot 对话框置顶（无核心库结构变更）
    '0.0.11': MigrationStep(to='0.0.12', steps=[]),
    # v0.0.13：FloDot 菜单双模式编排 schema2 与 Randamer 抵扣后排名（无核心库结构变更）
    '0.0.12': MigrationStep(to='0.0.13', steps=[]),
}


def _version_key(version: str) -> tuple:
    """'0.0.10' -> (0, 0, 10)。字符串比较会把 0.0.10 排在 0.0.7 前面，必须数值化。"""
    parts = []
    for chunk in str(version).split('.'):
        digits = ''.join(ch for ch in chunk if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts) or (0,)


def chain_steps(from_version: str, target_version: str,
                registry: Optional[Dict[str, MigrationStep]] = None) -> List[tuple]:
    """解析迁移链：返回 [(from_version, MigrationStep), ...]。

    - from_version == target：空链（无需迁移）；
    - meta 版本比目标还新（降级安装）：空链 + 警告（调用方决定策略）；
    - 游标无对应迁移项（断链）：抛 LookupError —— 蓝图登记遗漏，必须在
      发布前补上，绝不能静默跳过。
    """
    registry = registry if registry is not None else MIGRATIONS
    # 降级安装（meta 版本比目标新）：不迁移，保持原样 —— 刻意在进位前判定
    if _version_key(from_version) > _version_key(target_version):
        log.warning('meta schema_version=%s 高于目标 %s，跳过迁移链（降级安装）',
                    from_version, target_version)
        return []
    chain: List[tuple] = []
    cursor = from_version
    seen = set()
    while cursor != target_version:
        if cursor in seen:
            raise LookupError('迁移链出现环：%s' % cursor)
        seen.add(cursor)
        step = registry.get(cursor)
        if step is None:
            if _version_key(cursor) > _version_key(target_version):
                # meta 版本比目标新（降级安装）：不迁移，保持原样
                log.warning('meta schema_version=%s 高于目标 %s，跳过迁移链（降级安装）',
                            cursor, target_version)
                return chain
            raise LookupError('迁移蓝图缺少 %s -> ? 的条目，请补登记 MIGRATIONS' % cursor)
        if _version_key(step.to) > _version_key(target_version):
            # 蓝图越过目标版本（如目标 0.0.8 却登记了 0.0.7 -> 0.0.9）：
            # 不能把越级步骤放进链里，也不能静默截断 —— 属于蓝图登记错误，必须报错。
            raise LookupError(
                '迁移蓝图越级：%s -> %s 超过目标版本 %s，请检查 MIGRATIONS'
                % (cursor, step.to, target_version))
        chain.append((cursor, step))
        cursor = step.to
    return chain


def run_chain(ctx: StepContext,
              registry: Optional[Dict[str, MigrationStep]] = None) -> None:
    """按链执行迁移；每步成功后游标进位并记录历史。任一步失败抛异常。"""
    from_version = ctx.from_version
    executed = chain_steps(from_version, ctx.target_version, registry)
    for step_from, step in executed:
        log.info('执行迁移 %s -> %s（%d 个步骤）', step_from, step.to, len(step.steps))
        for fn in step.steps:
            fn(ctx)
        ctx.current_cursor = step.to
        ctx.history.append({'from': step_from, 'to': step.to})
        meta_mod.append_migration_record(
            ctx.data_root,
            {'from': step_from, 'to': step.to, 'result': 'ok'})
    if executed:
        log.info('迁移链完成：%s -> %s', from_version, ctx.current_cursor)
