"""原子替换主工作流：check（只读检测）与 run（副本迁移 + 目录换名）。

## run 的执行序列（用户定版，不可绕过）

1. 杀死原程序（全套桌面进程，避免文件被占用/WAL 悬挂）；
2. 复制数据目录 → `<数据根>_updating`（原目录全程不动 = 回滚保底）；
3. 在副本上识别版本标识（meta.json；缺失/损坏 = 基础版本）；
4. 检测损坏：损坏时按调用方给定的策略处置（repair / reset，均在副本上）；
5. 目录整理（幂等安全清理）+ 按迁移蓝图链式转换；
6. 成功：写 meta 后原子替换 —— 原目录改名备份 → 副本改名回原目录名 → 删除备份
   （见 :func:`_swap`；原目录在替换前全程不动）；
   失败：删除副本，原目录原样保留，按失败类别给退出码。

## 失败时的现场保留

- 返回 20（修复后仍有损坏）或自身异常时，副本里的 `.broken-*` 损坏备份会先复制到
  `<数据根>_updating_failed` 再清理副本，避免安装器循环重试时把唯一留档一起删掉；
- 原目录缺失但存在上次替换遗留的 `_updating_prev` / `_updating` 时，下一次 `run`
  会先把其中一个改回数据根再继续（见 :func:`recover_stranded_root`）。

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
from .migrations import StepContext, run_chain, _version_key

log = logging.getLogger('updater.workflow')

#: 全套桌面进程（与 installer.iss [UninstallRun] 同一份清单，防止进程占文件）
PROCESS_NAMES = (
    'EasyClassLauncher.exe', 'EasyClassAdministratorTool.exe', 'EasyClassPackageManager.exe', 'EasyClassWebview.exe',
    'EasyClassWidgets.exe', 'EasyCore.exe', 'Randamer.exe', 'RandamerBackend.exe',
    'EasyCounter.exe', 'EasyTasks.exe', 'EasySeats.exe', 'EasyScore.exe',
    'EasyTextCounter.exe', 'FloDot.exe',
)

STAGING_SUFFIX = '_updating'
#: 原子替换期间原目录的临时备份名（替换成功并删除旧数据后消失）
STAGING_PREV_SUFFIX = '_updating_prev'
#: 修复失败/异常时损坏文件备份的独立保留目录（不随副本一起被清理）
STAGING_PRESERVE_SUFFIX = '_updating_failed'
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


def _count_files(root: Path) -> int:
    """统计目录下文件数，用于复制进度与耗时日志。"""
    count = 0
    try:
        for path in Path(root).rglob('*'):
            try:
                if path.is_file():
                    count += 1
            except OSError:
                continue
    except OSError:
        pass
    return count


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
    reason = meta_mod.check_meta(data_root)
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
        if meta_mod.check_meta(staging):
            meta_mod.backup_broken_meta(staging)  # 损坏的 meta 同样留档后重建
            meta_mod.write_meta(staging, BASE_VERSION, BASE_VERSION)
    return ok


def _preserve_broken_backups(staging: Path, data_root: Path) -> Optional[Path]:
    """把副本里的 ``.broken-*`` 损坏备份复制到独立保留目录，返回该目录；没有则 None。

    修复失败时副本本身会被安装器的下一次重试清掉，备份必须先搬出来。
    """
    staging = Path(staging)
    preserve = Path(str(data_root) + STAGING_PRESERVE_SUFFIX)
    try:
        if not staging.is_dir():
            return None
        files = [p for p in staging.rglob('*') if p.is_file() and '.broken-' in p.name]
        if not files:
            return None
        if preserve.exists():
            shutil.rmtree(preserve, ignore_errors=True)
        for src in files:
            dest = preserve / src.relative_to(staging)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        return preserve
    except OSError:
        log.exception('保留损坏文件备份失败')
        return None


def recover_stranded_root(data_root: Path) -> Optional[Path]:
    """原目录缺失时，把上次替换遗留的副本/备份改回数据根，返回被改名的目录。

    优先 ``_updating_prev``（替换前的原始数据，最完整），其次 ``_updating``
    （已完成迁移的副本）。没有可用残留返回 None（调用方按首次安装处理）。
    """
    data_root = Path(data_root)
    for candidate in (Path(str(data_root) + STAGING_PREV_SUFFIX),
                      Path(str(data_root) + STAGING_SUFFIX)):
        try:
            if not candidate.is_dir():
                continue
            candidate.rename(data_root)
            return candidate
        except OSError:
            log.exception('恢复残留目录失败：%s', candidate)
    return None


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
            # 上次原子替换失败后原目录可能缺失，而完整数据仍在副本/备份里：先恢复再走正常流程
            recovered = recover_stranded_root(data_root)
            if recovered is None:
                # 首次安装（无历史数据）：只补 meta，不做迁移
                meta_mod.write_meta(data_root, target_version, target_version)
                return EXIT_OK
            log.warning('已恢复上次替换失败遗留的目录：%s -> %s', recovered, data_root)

        # ---- 副本准备：原目录全程不动 ----
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        total = _count_files(data_root)
        done = [0]
        last_log = [time.time()]

        def _copy2(src, dst, *, follow_symlinks=True):
            shutil.copy2(src, dst, follow_symlinks=follow_symlinks)
            done[0] += 1
            now = time.time()
            if done[0] % 200 == 0 or now - last_log[0] >= 5:
                last_log[0] = now
                log.info('复制数据副本进度：%d/%d 个文件', done[0], total)

        log.info('准备数据副本：%s（共 %d 个文件）', staging, total)
        copy_started = time.time()
        shutil.copytree(data_root, staging, copy_function=_copy2)
        log.info('数据副本复制完成：%d 个文件，耗时 %.1fs', total, time.time() - copy_started)

        # ---- 损坏检测与处置（副本上） ----
        reasons = detect(staging)
        if reasons:
            for reason in reasons:
                log.error('副本检测到数据损坏：%s', reason)
            if not corrupt_action:
                return EXIT_CORRUPT  # 副本保留现场，等调用方决策
            if not _fix_corruptions(staging, corrupt_action):
                preserved = _preserve_broken_backups(staging, data_root)
                log.error('损坏处置后仍有损坏（action=%s）；副本保留供排查，损坏备份%s',
                          corrupt_action,
                          '已保留到 %s' % preserved if preserved else '未能保留')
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
        # 降级安装（数据 schema 比目标版本新）时保留较新的 schema 游标，
        # 否则下次升级会把已迁移过的数据再迁移一遍；app_version 如实记为当前目标。
        schema_version = target_version
        if _version_key(from_version) > _version_key(target_version):
            schema_version = from_version
            log.warning('降级安装：保留数据 schema 游标 %s（目标应用版本 %s）',
                        schema_version, target_version)
        meta_mod.write_meta(staging, schema_version, target_version, {
            'action': 'install-migrate',
            'from': from_version,
            'to': target_version,
            'corrupt_action': corrupt_action or 'none',
        })

        # ---- 原子替换：原目录改名备份 → 副本改名原目录 → 删备份 ----
        _swap(data_root, staging)
        log.info('数据迁移与替换完成：%s（corrupt_action=%s）', data_root, corrupt_action or 'none')
        return EXIT_OK
    except Exception:
        log.exception('run 执行异常（可安全重试）')
        staging_path = Path(str(data_root) + STAGING_SUFFIX)
        if data_root.exists():
            _preserve_broken_backups(staging_path, data_root)
            _cleanup_staging(staging_path)
        else:
            # 原目录当前不可用：副本可能是唯一数据，绝不能删除
            log.error('原目录不存在，保留副本供恢复：%s', staging_path)
        return EXIT_ERROR


def _same_volume(a: Path, b: Path) -> bool:
    try:
        return os.stat(a).st_dev == os.stat(b).st_dev
    except OSError:
        return False


def _swap(data_root: Path, staging: Path) -> None:
    """原子替换：原目录先改名备份 → 副本改名为原目录 → 删除旧备份。

    所有 rename 都在同一父目录内完成（必须同卷，跨卷 rename 会失败）。
    任一步失败都尽力回滚，绝不先删除原目录再改名副本 —— 否则副本改名失败时
    原目录已丢，再清理副本会导致数据全部丢失。
    """
    data_root = Path(data_root)
    staging = Path(staging)
    prev = Path(str(data_root) + STAGING_PREV_SUFFIX)
    if data_root.parent != staging.parent or not _same_volume(staging, data_root.parent):
        raise RuntimeError('副本与原目录不在同一卷，拒绝替换：%s' % staging)
    last_error: Optional[Exception] = None
    for attempt in range(3):
        try:
            # 处理上次失败遗留的备份：原目录在则删旧备份，原目录不在则先恢复
            if prev.exists():
                if data_root.exists():
                    shutil.rmtree(prev)
                else:
                    prev.rename(data_root)
            # 1) 原目录 → 备份（此时原目录内容完好，只是改名）
            data_root.rename(prev)
            try:
                # 2) 副本 → 原目录（同卷 rename）
                staging.rename(data_root)
            except OSError:
                # 回滚：把原目录改名回来，重新抛出让外层重试
                prev.rename(data_root)
                raise
            # 3) 新数据已就位，删除旧备份；删不掉只留提示，不影响成功
            try:
                shutil.rmtree(prev)
            except OSError as exc:
                log.warning('删除旧数据备份失败（可手动清理）：%s（%s）', prev, exc)
            return
        except OSError as exc:
            last_error = exc
            log.warning('原子替换第 %d 次失败：%s', attempt + 1, exc)
            time.sleep(1.0)
            # 目录被占用（杀毒/同步盘）：先重杀一次进程再试
            kill_processes()
    # 尽力恢复原目录；数据保留在 prev 或 staging，绝不删除唯一副本
    if prev.exists() and not data_root.exists():
        try:
            prev.rename(data_root)
        except OSError:
            log.error('恢复原目录失败，数据保留在 %s 与 %s', prev, staging)
    raise RuntimeError('原子替换失败（原目录或备份保留，数据未丢失）：%s' % last_error)


def _cleanup_staging(staging: Path) -> None:
    if Path(staging).exists():
        shutil.rmtree(staging, ignore_errors=True)
