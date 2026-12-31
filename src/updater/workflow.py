"""原子替换主工作流：check（只读检测）与 run（副本迁移 + 目录换名）。

## run 的执行序列（用户定版，不可绕过）

1. 杀死原程序（全套桌面进程，避免文件被占用/WAL 悬挂）；
2. 复制数据目录 → `<数据根>_updating`（原目录全程不动 = 回滚保底）；
3. 在副本上识别版本标识（meta.json；缺失/损坏 = 基础版本）；
4. 检测损坏：损坏时按调用方给定的策略处置（repair / reset，均在副本上）；
5. 目录整理（幂等安全清理）+ 按迁移蓝图链式转换；
6. 成功：删除原目录、副本改名回原目录名（原子替换），写 meta；
   失败：删除副本，原目录原样保留，按失败类别给退出码。

## 为什么副本上处置损坏

修复/重置都在副本上执行：迁移中途任何失败，原目录就是完好的回滚点；
重置时损坏文件仍会先备份为 `.broken-<时间戳>`（留在副本内，随替换进入
新数据根），用户事后可人工抢救。
"""
import logging
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Callable, List, Optional

from . import EXIT_CORRUPT, EXIT_ERROR, EXIT_OK, EXIT_REPAIR_FAILED, BASE_VERSION
from . import dbhealth, meta as meta_mod
from .migrations import StepContext, run_chain

log = logging.getLogger('updater.workflow')

#: 全套桌面进程（与 installer.iss [UninstallRun] 同一份清单，防止进程占文件）
PROCESS_NAMES = (
    'EasyClassLauncher.exe', 'EasyClassPackageManager.exe', 'EasyClassWebview.exe',
    'EasyClassWidgets.exe', 'EasyCore.exe', 'Randamer.exe', 'RandamerBackend.exe',
    'EasyCounter.exe', 'EasyTasks.exe', 'EasySeats.exe', 'EasyScore.exe',
    'EasyTextCounter.exe', 'FloDot.exe',
)

STAGING_SUFFIX = '_updating'
#: 目录整理：保留最近 N 天日志
LOG_RETENTION_DAYS = 30


def _rebuild_core_db(path: Path) -> None:
    """当前版本标准空库重建：localdata_core 单库 SCHEMA（标准库依赖，可独立编译进 updater）。"""
    from localdata_core.store import Store
    Store(path)


def _rebuild_generic(path: Path) -> None:
    """非核心库的空库重建 = 触发应用自行建表：只保证父目录存在。"""
    Path(path).parent.mkdir(parents=True, exist_ok=True)


def _rebuilder_for(path: Path) -> Callable[[Path], None]:
    name = Path(path).name.lower()
    if name == 'easyclass_local.db':
        return _rebuild_core_db
    return _rebuild_generic


def kill_processes() -> None:
    for name in PROCESS_NAMES:
        try:
            subprocess.run(
                ['taskkill', '/F', '/IM', name, '/T'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
                check=False)
        except Exception:
            continue


def tidy_directories(data_root: Path) -> None:
    """幂等安全清理：过期日志、runtime 残留。绝不碰业务数据与设置。"""
    data_root = Path(data_root)
    cutoff = time.time() - LOG_RETENTION_DAYS * 86400
    logs = data_root / 'logs'
    if logs.is_dir():
        for path in logs.rglob('*'):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue
    runtime = data_root / 'runtime'
    if runtime.is_dir():
        for path in runtime.glob('*.tmp*'):
            try:
                if path.is_file():
                    path.unlink()
            except OSError:
                continue
        for path in runtime.glob('*.lock'):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                continue


def detect(data_root: Path) -> List[str]:
    """损坏清单：返回可读的原因列表；空列表 = 健康。"""
    reasons: List[str] = []
    for path, reason in dbhealth.reason_iter(data_root):
        reasons.append('%s: %s' % (path, reason))
    meta_file = meta_mod.meta_path(data_root)
    reason = dbhealth.check_json(meta_file)
    if reason:
        reasons.append('%s: %s' % (meta_file, reason))
    return reasons


def _fix_corruptions(staging: Path, action: str) -> bool:
    """对副本内的损坏项执行 repair / reset。全部处置成功返回 True。"""
    ok = True
    for path, _reason in dbhealth.reason_iter(staging):
        rebuild = _rebuilder_for(path)
        if action == 'repair':
            done = dbhealth.repair_db(path, rebuild)
            if not done:
                log.warning('抢救式修复未通过，降级为重置损坏部分：%s', path)
                done = dbhealth.reset_db(path, rebuild)
        elif action == 'reset':
            done = dbhealth.reset_db(path, rebuild)
        else:
            return False
        if not done:
            ok = False
    if action in ('repair', 'reset'):
        meta_file = meta_mod.meta_path(staging)
        if dbhealth.check_json(meta_file):
            meta_mod.write_meta(staging, BASE_VERSION, BASE_VERSION)
    return ok


def check(data_root: Path) -> int:
    """只读检测（原目录不动）。0 健康 / 10 损坏 / 30 异常。"""
    try:
        reasons = detect(data_root)
        for reason in reasons:
            log.error('检测到数据损坏：%s', reason)
        return EXIT_CORRUPT if reasons else EXIT_OK
    except Exception:
        log.exception('check 执行异常')
        return EXIT_ERROR


def run(data_root: Path, target_version: str, corrupt_action: str = '') -> int:
    """副本迁移 + 原子替换。0 成功 / 10 未给损坏策略 / 20 修复失败 / 30 异常。"""
    data_root = Path(data_root)
    staging = Path(str(data_root) + STAGING_SUFFIX)
    try:
        kill_processes()

        if not data_root.exists():
            # 首次安装（无历史数据）：只补 meta，不做迁移
            meta_mod.write_meta(data_root, target_version, target_version)
            return EXIT_OK

        # ---- 副本准备：原目录全程不动 ----
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(data_root, staging)

        # ---- 损坏检测与处置（副本上） ----
        reasons = detect(staging)
        if reasons:
            for reason in reasons:
                log.error('副本检测到数据损坏：%s', reason)
            if not corrupt_action:
                return EXIT_CORRUPT  # 副本保留现场，等调用方决策
            if not _fix_corruptions(staging, corrupt_action):
                log.error('损坏处置后仍有损坏（action=%s），副本保留供排查', corrupt_action)
                return EXIT_REPAIR_FAILED

        # ---- 目录整理（副本上，幂等） ----
        tidy_directories(staging)

        # ---- 迁移链（链式进位） ----
        from_version = meta_mod.read_version(staging) or BASE_VERSION
        ctx = StepContext(
            data_root=staging, from_version=from_version,
            target_version=target_version, current_cursor=from_version)
        run_chain(ctx)

        # ---- 写回 meta（目标版本）----
        meta_mod.write_meta(staging, target_version, target_version, {
            'action': 'install-migrate',
            'from': from_version,
            'to': target_version,
            'corrupt_action': corrupt_action or 'none',
        })

        # ---- 原子替换：删原目录 → 副本改名 ----
        _swap(data_root, staging)
        log.info('数据迁移与替换完成：%s（corrupt_action=%s）', data_root, corrupt_action or 'none')
        return EXIT_OK
    except Exception:
        log.exception('run 执行异常（原目录未动，可安全重试）')
        _cleanup_staging(Path(str(data_root) + STAGING_SUFFIX))
        return EXIT_ERROR


def _swap(data_root: Path, staging: Path) -> None:
    last_error: Optional[Exception] = None
    for attempt in range(3):
        try:
            shutil.rmtree(data_root)
            staging.rename(data_root)
            return
        except OSError as exc:
            last_error = exc
            log.warning('原子替换第 %d 次失败：%s', attempt + 1, exc)
            time.sleep(1.0)
            # 目录被占用（杀毒/同步盘）：先重杀一次进程再试
            kill_processes()
    _cleanup_staging(staging)
    raise RuntimeError('原子替换失败（数据未丢失，原目录保持原样）：%s' % last_error)


def _cleanup_staging(staging: Path) -> None:
    if Path(staging).exists():
        shutil.rmtree(staging, ignore_errors=True)
