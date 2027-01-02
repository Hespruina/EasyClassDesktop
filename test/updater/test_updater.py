"""EasyClassUpdater 单元测试（纯 Python，不需要 Nuitka 构建产物）。

覆盖：meta 读写与损坏判定 / 版本链解析 / 损坏检测 / 逐表抢救式修复 /
重置损坏部分 / 原子替换工作流（含损坏路径与备份留档）。

运行：python -m unittest test.updater.test_updater -v
（需把 src 加进 sys.path，见 setUpModule；依赖仅为标准库 + easyclass_sdk +
localdata_core，无第三方依赖。）
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent.parent / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from updater import (EXIT_CORRUPT, EXIT_ERROR, EXIT_OK, EXIT_REPAIR_FAILED,
                     BASE_VERSION)
from updater import dbhealth, meta as meta_mod, migrations, workflow


def make_store(path: Path):
    """按当前版本标准 SCHEMA 建核心库（与 workflow._rebuild_core_db 同源）。"""
    from localdata_core.store import Store
    return Store(path)


def healthy_data_root(root: Path) -> Path:
    """构造一个健康的数据根：核心库 + 日志 + runtime json，无 meta（旧版形态）。"""
    data = root / 'data'
    data.mkdir(parents=True, exist_ok=True)
    store = make_store(data / 'easyclass_local.db')
    store.write(lambda conn: conn.execute(
        "INSERT INTO lists (name, created_at, updated_at) VALUES ('本地名单A', 't', 't')"))
    logs = root / 'logs'
    logs.mkdir(parents=True, exist_ok=True)
    (logs / 'old.log').write_text('x', encoding='utf-8')
    runtime = root / 'runtime'
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / 'easycore.json').write_text('{"port": 5010}', encoding='utf-8')
    return root


def corrupt_db(path: Path):
    """把一个健康库改成损坏文件（覆写文件体，保留 SQLite 头以区分"损坏"与"非库"）。"""
    raw = bytearray(path.read_bytes())
    for i in range(512, min(len(raw), 4096)):
        raw[i] = 0xAB
    path.write_bytes(bytes(raw))


class MetaTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='updater_meta_'))

    def test_missing_meta_returns_none(self):
        self.assertIsNone(meta_mod.read_version(self.root))
        self.assertIsNone(meta_mod.read_meta(self.root))

    def test_write_and_read_roundtrip(self):
        meta_mod.write_meta(self.root, '0.0.7', '0.0.7',
                            {'from': '0.0.0', 'to': '0.0.7'})
        self.assertEqual(meta_mod.read_version(self.root), '0.0.7')
        history = meta_mod.migration_history(self.root)
        self.assertEqual(history[0]['from'], '0.0.0')

    def test_broken_meta_is_detected_as_missing(self):
        (self.root / 'meta.json').write_text('{not json', encoding='utf-8')
        self.assertIsNone(meta_mod.read_meta(self.root))
        # 缺失/损坏的 meta 不阻塞写回（视为基础版本的工作流会重写它）
        meta_mod.write_meta(self.root, '0.0.7', '0.0.7')
        self.assertEqual(meta_mod.read_version(self.root), '0.0.7')


class ChainTest(unittest.TestCase):
    def test_empty_chain_when_at_target(self):
        self.assertEqual(migrations.chain_steps('0.0.7', '0.0.7'), [])

    def test_chain_walks_registry_order(self):
        registry = {
            '0.0.0': migrations.MigrationStep(to='0.0.1', steps=[lambda ctx: None]),
            '0.0.1': migrations.MigrationStep(to='0.0.2', steps=[lambda ctx: None]),
        }
        chain = migrations.chain_steps('0.0.0', '0.0.2', registry)
        self.assertEqual([frm for frm, _ in chain], ['0.0.0', '0.0.1'])

    def test_missing_blueprint_raises(self):
        # 低于目标版本但蓝图缺失（断链）：必须报错而不是静默跳过
        with self.assertRaises(LookupError):
            migrations.chain_steps('0.0.5', '0.0.7')

    def test_downgrade_returns_empty_chain(self):
        registry = {
            '0.0.9': migrations.MigrationStep(to='0.0.10', steps=[lambda ctx: None]),
        }
        # 0.0.9 / 0.0.10 均高于目标：数值比较（0.0.10 > 0.0.7，字符串比较会判错）
        self.assertEqual(migrations.chain_steps('0.0.9', '0.0.7', registry), [])

    def test_version_key_numeric_order(self):
        self.assertGreater(migrations._version_key('0.0.10'),
                           migrations._version_key('0.0.7'))

    def test_overshoot_blueprint_raises(self):
        # 蓝图 to 越过目标版本（目标 0.0.7 却登记 0.0.0 -> 0.0.9）：必须报错，
        # 既不能把越级步骤放进链，也不能静默截断
        registry = {
            '0.0.0': migrations.MigrationStep(to='0.0.9', steps=[lambda ctx: None]),
        }
        with self.assertRaises(LookupError):
            migrations.chain_steps('0.0.0', '0.0.7', registry)

    def test_real_chain_base_to_current(self):
        from easyclass_sdk import __version__ as current_version
        chain = migrations.chain_steps(BASE_VERSION, current_version)
        self.assertEqual([(frm, step.to) for frm, step in chain],
                         [('0.0.0', '0.0.7'), ('0.0.7', '0.0.8'), ('0.0.8', '0.0.9'),
                          ('0.0.9', '0.0.10'), ('0.0.10', '0.0.11'), ('0.0.11', '0.0.12'),
                          ('0.0.12', '0.0.13')])
        # 已装 0.0.12 用户升级到当前版本链路可达
        self.assertEqual([(frm, step.to) for frm, step in chain][-1][1], current_version)


class DetectTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='updater_detect_'))
        healthy_data_root(self.root)

    def test_healthy_root_is_clean(self):
        self.assertEqual(workflow.detect(self.root), [])

    def test_corrupt_db_detected(self):
        corrupt_db(self.root / 'data' / 'easyclass_local.db')
        reasons = workflow.detect(self.root)
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn('easyclass_local.db', reasons[0])

    def test_broken_meta_detected(self):
        (self.root / 'meta.json').write_text('garbage{', encoding='utf-8')
        self.assertEqual(len(workflow.detect(self.root)), 1)

    def test_missing_meta_not_corrupt(self):
        self.assertEqual(workflow.detect(self.root), [])

    def test_wrong_shape_meta_is_corrupt(self):
        # 合法 JSON 但形状不对：detect 必须与 read_meta 的判定一致
        (self.root / 'meta.json').write_text('[]', encoding='utf-8')
        self.assertEqual(len(workflow.detect(self.root)), 1)
        (self.root / 'meta.json').write_text('{"schema_version": 5}', encoding='utf-8')
        self.assertEqual(len(workflow.detect(self.root)), 1)

    def test_corrupt_runtime_json_not_data_corruption(self):
        (self.root / 'runtime' / 'easycore.json').write_text('{bad', encoding='utf-8')
        self.assertEqual(workflow.detect(self.root), [])

    def test_check_does_not_modify_database(self):
        # 只读检测不得改写库文件与 WAL 内容（SQLite 可能补建 -shm 锁索引，不算数据）
        data_dir = self.root / 'data'

        def snapshot():
            return {p.name: p.read_bytes() for p in data_dir.glob('easyclass_local.db*')
                    if p.is_file() and not p.name.endswith('-shm')}

        before = snapshot()
        self.assertEqual(workflow.check(self.root), EXIT_OK)
        after = snapshot()
        # 检测前已存在的库/WAL 内容必须逐字节不变（SQLite 可能新建空的 -wal/-shm 伴随文件）
        for name, data in before.items():
            self.assertEqual(after.get(name), data, name)


class RepairTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='updater_repair_'))
        healthy_data_root(self.root)
        self.db = self.root / 'data' / 'easyclass_local.db'

    def _rebuild(self, path):
        make_store(path)

    def test_repair_produces_healthy_db_and_backup(self):
        corrupt_db(self.db)
        self.assertIsNotNone(dbhealth.check_db(self.db))
        ok = dbhealth.repair_db(self.db, self._rebuild)
        self.assertTrue(ok)
        self.assertIsNone(dbhealth.check_db(self.db))
        backups = list((self.root / 'data').glob('*.broken-*'))
        self.assertGreaterEqual(len(backups), 1, '损坏文件必须留档')

    def test_repair_salvages_readable_tables(self):
        # 损坏文件尾部页（大表所在页），可读的 lists 表必须被真正救回
        store = make_store(self.db)
        for i in range(30):
            store.write(lambda conn, i=i: conn.execute(
                "INSERT INTO lists (name, created_at, updated_at) VALUES ('名单%d', 't', 't')" % i))
        store.write(lambda conn: conn.execute(
            "INSERT INTO textcounter_records "
            "(char_count, sensitivity, threshold, width, height, thumb, created_at, updated_at) "
            "VALUES (1, 'x', 0.5, 1, 1, ?, 't', 't')", (bytes(200000),)))
        expected = store.read(lambda conn: conn.execute('SELECT COUNT(*) c FROM lists').fetchone())['c']
        raw = bytearray(self.db.read_bytes())
        page = 4096
        last = (len(raw) // page - 1) * page
        for i in range(last, min(len(raw), last + 2048)):
            raw[i] = 0xAB
        self.db.write_bytes(bytes(raw))
        self.assertIsNotNone(dbhealth.check_db(self.db))
        ok = dbhealth.repair_db(self.db, self._rebuild)
        self.assertTrue(ok)
        self.assertIsNone(dbhealth.check_db(self.db))
        store = make_store(self.db)
        count = store.read(lambda conn: conn.execute('SELECT COUNT(*) c FROM lists').fetchone())
        self.assertEqual(count['c'], expected)

    def test_reset_rebuilds_empty_store(self):
        corrupt_db(self.db)
        ok = dbhealth.reset_db(self.db, self._rebuild)
        self.assertTrue(ok)
        self.assertIsNone(dbhealth.check_db(self.db))
        store = make_store(self.db)
        count = store.read(lambda conn: conn.execute('SELECT COUNT(*) c FROM lists').fetchone())
        self.assertEqual(count['c'], 0)
        self.assertTrue(list((self.root / 'data').glob('*.broken-*')))


class WorkflowTest(unittest.TestCase):
    """原子替换工作流：杀进程在测试环境是空操作级失败（taskkill 找不到进程不报错）。"""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='updater_wf_'))
        self.data_root = self.root / 'EasyClassDesktop'
        healthy_data_root(self.data_root)

    def _run(self, action=''):
        return workflow.run(self.data_root, '0.0.7', corrupt_action=action)

    def test_healthy_run_swaps_and_writes_meta(self):
        code = self._run()
        self.assertEqual(code, EXIT_OK, code)
        # 原子替换完成：_updating 消失，meta 落地
        self.assertFalse(Path(str(self.data_root) + '_updating').exists())
        self.assertEqual(meta_mod.read_version(self.data_root), '0.0.7')
        # 业务数据仍在（副本迁移后换名回来）
        store = make_store(self.data_root / 'data' / 'easyclass_local.db')
        count = store.read(lambda conn: conn.execute('SELECT COUNT(*) c FROM lists').fetchone())
        self.assertEqual(count['c'], 1)
        # 目录整理仍保留 30 天内日志
        self.assertTrue((self.data_root / 'logs' / 'old.log').exists())
        # 原子替换的旧备份已删除
        self.assertFalse(Path(str(self.data_root) + workflow.STAGING_PREV_SUFFIX).exists())

    def test_corrupt_without_action_returns_corrupt_code(self):
        corrupt_db(self.data_root / 'data' / 'easyclass_local.db')
        code = self._run()
        self.assertEqual(code, EXIT_CORRUPT, code)
        # 原目录未被改动（损坏文件还在原处）
        self.assertTrue((self.data_root / 'data' / 'easyclass_local.db').exists())
        self.assertFalse(meta_mod.meta_path(self.data_root).exists())

    def test_corrupt_with_reset_succeeds_and_backs_up(self):
        corrupt_db(self.data_root / 'data' / 'easyclass_local.db')
        code = self._run('reset')
        self.assertEqual(code, EXIT_OK, code)
        self.assertEqual(meta_mod.read_version(self.data_root), '0.0.7')
        # 损坏文件备份随替换进入新数据根
        backups = list((self.data_root / 'data').glob('*.broken-*'))
        self.assertGreaterEqual(len(backups), 1)
        # 新库健康且为空
        store = make_store(self.data_root / 'data' / 'easyclass_local.db')
        count = store.read(lambda conn: conn.execute('SELECT COUNT(*) c FROM lists').fetchone())
        self.assertEqual(count['c'], 0)

    def test_check_mode_codes(self):
        self.assertEqual(workflow.check(self.data_root), EXIT_OK)
        corrupt_db(self.data_root / 'data' / 'easyclass_local.db')
        self.assertEqual(workflow.check(self.data_root), EXIT_CORRUPT)

    def test_missing_data_root_initializes_meta(self):
        fresh = self.root / 'FreshInstall'
        code = workflow.run(fresh, '0.0.7')
        self.assertEqual(code, EXIT_OK)
        self.assertEqual(meta_mod.read_version(fresh), '0.0.7')

    def test_swap_failure_keeps_original_intact(self):
        # 用同名文件占住备份路径，使替换在第一步之前失败；原目录必须完好保留
        prev = Path(str(self.data_root) + workflow.STAGING_PREV_SUFFIX)
        prev.write_text('blocker', encoding='utf-8')
        staging = Path(str(self.data_root) + '_updating')
        shutil.copytree(self.data_root, staging)
        with mock.patch.object(workflow.time, 'sleep'), \
             mock.patch.object(workflow, 'kill_processes'):
            with self.assertRaises(RuntimeError):
                workflow._swap(self.data_root, staging)
        self.assertTrue((self.data_root / 'data' / 'easyclass_local.db').exists())
        self.assertTrue(staging.is_dir())  # 唯一副本未被清理

    def test_repair_action_succeeds(self):
        corrupt_db(self.data_root / 'data' / 'easyclass_local.db')
        with mock.patch.object(workflow, 'kill_processes', return_value=None):
            code = self._run('repair')
        self.assertEqual(code, EXIT_OK, code)
        self.assertEqual(meta_mod.read_version(self.data_root), '0.0.7')
        self.assertTrue(list((self.data_root / 'data').glob('*.broken-*')))

    def test_repair_failure_preserves_broken_backups(self):
        # 修复后仍有损坏（20）：损坏备份必须被搬到独立目录，不能随副本一起被清掉
        corrupt_db(self.data_root / 'data' / 'easyclass_local.db')
        real_reset = workflow.dbhealth.reset_db

        def failing_reset(path, rebuild):
            real_reset(path, rebuild)
            return False

        with mock.patch.object(workflow, 'kill_processes', return_value=None), \
             mock.patch.object(workflow.dbhealth, 'repair_db', return_value=False), \
             mock.patch.object(workflow.dbhealth, 'reset_db', side_effect=failing_reset):
            code = self._run('repair')
        self.assertEqual(code, EXIT_REPAIR_FAILED)
        self.assertTrue((self.data_root / 'data' / 'easyclass_local.db').exists())  # 原目录未动
        preserved = Path(str(self.data_root) + workflow.STAGING_PRESERVE_SUFFIX)
        self.assertTrue(list(preserved.rglob('*.broken-*')), '修复失败时损坏备份必须被保留')

    def test_downgrade_keeps_schema_cursor(self):
        # meta 记录的是更新的 schema（0.0.10），目标更旧（0.0.8）：游标不能被降回去
        meta_mod.write_meta(self.data_root, '0.0.10', '0.0.10')
        with mock.patch.object(workflow, 'kill_processes', return_value=None):
            code = workflow.run(self.data_root, '0.0.8', corrupt_action='')
        self.assertEqual(code, EXIT_OK, code)
        self.assertEqual(meta_mod.read_version(self.data_root), '0.0.10')
        self.assertEqual(meta_mod.read_meta(self.data_root)['app_version'], '0.0.8')

    def test_missing_root_recovers_stranded_prev(self):
        # 上次替换失败后原目录缺失、原始数据还在 _updating_prev：run 必须恢复后继续
        data_root = self.root / 'Stranded'
        prev = Path(str(data_root) + workflow.STAGING_PREV_SUFFIX)
        healthy_data_root(prev)
        self.assertFalse(data_root.exists())
        with mock.patch.object(workflow, 'kill_processes', return_value=None):
            code = workflow.run(data_root, '0.0.7')
        self.assertEqual(code, EXIT_OK, code)
        self.assertFalse(prev.exists())
        store = make_store(data_root / 'data' / 'easyclass_local.db')
        count = store.read(lambda conn: conn.execute('SELECT COUNT(*) c FROM lists').fetchone())
        self.assertEqual(count['c'], 1)
        self.assertEqual(meta_mod.read_version(data_root), '0.0.7')

    def test_migration_failure_keeps_original(self):
        with mock.patch.object(workflow, 'kill_processes', return_value=None), \
             mock.patch.object(workflow, 'run_chain', side_effect=RuntimeError('boom')):
            code = self._run()
        self.assertEqual(code, EXIT_ERROR)
        self.assertTrue((self.data_root / 'data' / 'easyclass_local.db').exists())
        self.assertFalse(meta_mod.meta_path(self.data_root).exists())
        self.assertFalse(Path(str(self.data_root) + workflow.STAGING_SUFFIX).exists())

    def test_tidy_removes_expired_logs(self):
        old = self.data_root / 'logs' / 'ancient.log'
        old.write_text('x', encoding='utf-8')
        past = time.time() - 40 * 86400
        os.utime(old, (past, past))
        with mock.patch.object(workflow, 'kill_processes', return_value=None):
            self.assertEqual(self._run(), EXIT_OK)
        self.assertFalse(old.exists())
        self.assertTrue((self.data_root / 'logs' / 'old.log').exists())


class CliTest(unittest.TestCase):
    def test_cli_check_and_run_exit_codes(self):
        import subprocess
        root = Path(tempfile.mkdtemp(prefix='updater_cli_'))
        healthy_data_root(root)
        base = [sys.executable, '-m', 'updater']
        env = dict(__import__('os').environ, PYTHONPATH=str(SRC))
        p = subprocess.run(base + ['check', '--data-root', str(root)],
                           capture_output=True, env=env, timeout=60)
        self.assertEqual(p.returncode, EXIT_OK, p.stderr.decode('utf-8', 'replace'))
        p = subprocess.run(base + ['run', '--data-root', str(root)],
                           capture_output=True, env=env, timeout=120)
        self.assertEqual(p.returncode, EXIT_OK, p.stderr.decode('utf-8', 'replace'))
        from easyclass_sdk import __version__ as current_version
        self.assertEqual(meta_mod.read_version(root), current_version)


if __name__ == '__main__':
    unittest.main()
