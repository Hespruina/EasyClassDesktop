"""EasyClassUpdater 安装目录布局检测 / 迁移测试（不触碰真实注册表与快捷方式）。

运行：python -m unittest test.updater.test_layout -v
"""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SRC = Path(__file__).resolve().parent.parent.parent / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from updater import (EXIT_ERROR, EXIT_LAYOUT_CANCELLED, EXIT_LAYOUT_REPAIRED,
                     EXIT_LAYOUT_UNSAFE, EXIT_OK, layout)


def make_install(root: Path):
    """构造一个 EasyClass 安装目录（含自有目录与文件）。"""
    (root / 'EasyClassLauncher').mkdir(parents=True)
    (root / 'EasyClassLauncher' / 'EasyClassLauncher.exe').write_bytes(b'MZ')
    (root / 'EasyCore').mkdir()
    (root / 'EasyCore' / 'EasyCore.exe').write_bytes(b'MZ')
    (root / 'apps' / 'FloDot').mkdir(parents=True)
    (root / 'apps' / 'FloDot' / 'FloDot.exe').write_bytes(b'MZ')
    (root / 'LICENSE').write_text('GPL', encoding='utf-8')
    (root / 'unins000.exe').write_bytes(b'MZ')
    (root / 'unins000.dat').write_bytes(b'x')
    return root


class InspectLayoutTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='updater_layout_')) / 'EasyClassDesktop'

    def test_clean_layout(self):
        make_install(self.root)
        self.assertEqual(layout.inspect_layout(self.root), [])

    def test_foreign_dir_without_subdir_is_risky(self):
        # 卸载 [UninstallDelete] 会整目录删除 {app}：外部目录即使只含散文件也会被连带删除
        make_install(self.root)
        (self.root / 'Notes').mkdir()
        (self.root / 'Notes' / 'readme.txt').write_text('x', encoding='utf-8')
        reasons = layout.inspect_layout(self.root)
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn('Notes', reasons[0])

    def test_foreign_dir_with_subdir_is_risky(self):
        make_install(self.root)
        (self.root / 'MyProject' / 'src').mkdir(parents=True)
        reasons = layout.inspect_layout(self.root)
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn('MyProject', reasons[0])

    def test_foreign_file_is_risky(self):
        make_install(self.root)
        (self.root / 'random.txt').write_text('x', encoding='utf-8')
        reasons = layout.inspect_layout(self.root)
        self.assertEqual(len(reasons), 1, reasons)
        self.assertIn('random.txt', reasons[0])

    def test_system_files_ignored(self):
        # Windows 自己生成的可重建文件不算用户数据
        make_install(self.root)
        (self.root / 'desktop.ini').write_text('x', encoding='utf-8')
        self.assertEqual(layout.inspect_layout(self.root), [])

    def test_drive_root_detected(self):
        self.assertTrue(layout.is_drive_root(Path('D:/')))
        self.assertFalse(layout.is_drive_root(self.root))

    def test_non_standard_dir_name_is_risky(self):
        # 即使目录里没有外部子目录（如 D:\Tools 或 D:\Tools 只有散文件），
        # 末级不是 EasyClassDesktop 也会被卸载整目录删除，必须判定风险
        tools = Path(tempfile.mkdtemp(prefix='updater_tools_')) / 'Tools'
        make_install(tools)
        (tools / 'notes.txt').write_text('x', encoding='utf-8')
        reasons = layout.inspect_layout(tools)
        self.assertTrue(any('EasyClassDesktop' in reason for reason in reasons), reasons)
        self.assertTrue(any('notes.txt' in reason for reason in reasons), reasons)


class RewriteTextTest(unittest.TestCase):
    OLD = Path(r'D:\Tools')
    NEW = Path(r'D:\Tools\EasyClassDesktop')

    def test_launcher_exe_rewritten(self):
        old = r'D:\Tools\EasyClassLauncher\resources\logo.ico,0'
        new = r'D:\Tools\EasyClassDesktop\EasyClassLauncher\resources\logo.ico,0'
        self.assertEqual(layout.rewrite_text(old, self.OLD, self.NEW), new)

    def test_args_and_workdir(self):
        self.assertEqual(
            layout.rewrite_text(r'"D:\Tools\EasyClassLauncher\EasyClassLauncher.exe" --daemon',
                                self.OLD, self.NEW),
            r'"D:\Tools\EasyClassDesktop\EasyClassLauncher\EasyClassLauncher.exe" --daemon')
        self.assertEqual(layout.rewrite_text(r'D:\Tools', self.OLD, self.NEW),
                         r'D:\Tools\EasyClassDesktop')
        self.assertEqual(layout.rewrite_text('D:\\Tools\\', self.OLD, self.NEW),
                         'D:\\Tools\\EasyClassDesktop\\')

    def test_apps_path_rewritten(self):
        self.assertEqual(
            layout.rewrite_text(r'D:\Tools\apps\Randamer\Randamer.exe', self.OLD, self.NEW),
            r'D:\Tools\EasyClassDesktop\apps\Randamer\Randamer.exe')

    def test_foreign_path_untouched(self):
        self.assertEqual(
            layout.rewrite_text(r'D:\Tools\MyProject\src\main.py', self.OLD, self.NEW),
            r'D:\Tools\MyProject\src\main.py')
        self.assertEqual(layout.rewrite_text(r'D:\Tools2\EasyCore\x.exe', self.OLD, self.NEW),
                         r'D:\Tools2\EasyCore\x.exe')

    def test_drive_root_old_rewrites_only_owned(self):
        old_root = Path('D:/')
        new_root = Path(r'D:\EasyClassDesktop')
        self.assertEqual(
            layout.rewrite_text(r'D:\EasyClassLauncher\EasyClassLauncher.exe', old_root, new_root),
            r'D:\EasyClassDesktop\EasyClassLauncher\EasyClassLauncher.exe')
        self.assertEqual(
            layout.rewrite_text(r'D:\Other\app.exe', old_root, new_root),
            r'D:\Other\app.exe')

    def test_plan_shortcut_updates_filters_non_matching(self):
        records = [
            {'path': r'C:\Users\u\Desktop\EasyClass.lnk',
             'target': r'D:\Tools\EasyClassLauncher\EasyClassLauncher.exe',
             'workdir': r'D:\Tools', 'icon': r'D:\Tools\EasyClassLauncher\resources\logo.ico,0',
             'args': ''},
            {'path': r'C:\Users\u\Desktop\Other.lnk',
             'target': r'D:\Tools\MyProject\app.exe', 'workdir': r'D:\Tools\MyProject',
             'icon': '', 'args': ''},
        ]
        plans = layout.plan_shortcut_updates(records, self.OLD, self.NEW)
        self.assertEqual(len(plans), 1)
        plan = plans[0]
        self.assertEqual(plan['path'], records[0]['path'])
        self.assertEqual(plan['target'],
                         r'D:\Tools\EasyClassDesktop\EasyClassLauncher\EasyClassLauncher.exe')
        self.assertEqual(plan['workdir'], r'D:\Tools\EasyClassDesktop')


class RepairLayoutTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='updater_relocate_'))

    def test_relocate_moves_owned_and_keeps_foreign(self):
        make_install(self.root)
        foreign = self.root / 'MyProject' / 'src'
        foreign.mkdir(parents=True)
        (foreign / 'main.py').write_text('print(1)', encoding='utf-8')

        result = layout.repair_layout(self.root, kill=False,
                                      update_links=False, update_reg=False)
        target = self.root / 'EasyClassDesktop'
        self.assertEqual(Path(result['install_dir']), target)
        self.assertTrue((target / 'EasyClassLauncher' / 'EasyClassLauncher.exe').is_file())
        self.assertTrue((target / 'EasyCore' / 'EasyCore.exe').is_file())
        self.assertTrue((target / 'apps' / 'FloDot' / 'FloDot.exe').is_file())
        self.assertTrue((target / 'LICENSE').is_file())
        self.assertTrue((target / 'unins000.exe').is_file())
        # 原位置自有内容已清理，用户目录原样保留
        self.assertFalse((self.root / 'EasyClassLauncher').exists())
        self.assertFalse((self.root / 'EasyCore').exists())
        self.assertFalse((self.root / 'apps').exists())
        self.assertFalse((self.root / 'LICENSE').exists())
        self.assertTrue((foreign / 'main.py').is_file())

        # 迁移完成后在新目录检查为安全布局
        self.assertEqual(layout.inspect_layout(target), [])

    def test_existing_nonempty_target_fails_without_touching_source(self):
        make_install(self.root)
        target = self.root / 'EasyClassDesktop'
        target.mkdir()
        (target / 'keep.txt').write_text('x', encoding='utf-8')
        with self.assertRaises(Exception):
            layout.repair_layout(self.root, kill=False,
                                 update_links=False, update_reg=False)
        self.assertTrue((self.root / 'EasyClassLauncher' / 'EasyClassLauncher.exe').is_file())
        self.assertTrue((target / 'keep.txt').is_file())

    def test_resume_after_interrupted_migration(self):
        # 上次迁移复制了一部分后中断：目标非空但只含自有条目 → 允许合并续传
        make_install(self.root)
        target = self.root / 'EasyClassDesktop'
        (target / 'EasyClassLauncher').mkdir(parents=True)
        (target / 'EasyClassLauncher' / 'EasyClassLauncher.exe').write_bytes(b'MZ')
        foreign = self.root / 'Other' / 'sub'
        foreign.mkdir(parents=True)
        result = layout.repair_layout(self.root, kill=False,
                                      update_links=False, update_reg=False)
        self.assertEqual(Path(result['install_dir']), target)
        for rel in ('EasyClassLauncher/EasyClassLauncher.exe', 'EasyCore/EasyCore.exe',
                    'apps/FloDot/FloDot.exe', 'LICENSE', 'unins000.exe'):
            self.assertTrue((target / rel).is_file(), rel)
        self.assertFalse((self.root / 'EasyClassLauncher').exists())
        self.assertTrue(foreign.is_dir())


class RunLayoutFlowTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='updater_layoutflow_'))
        make_install(self.root)
        (self.root / 'Other' / 'sub').mkdir(parents=True)

    def test_clean_dir_returns_ok(self):
        clean = Path(tempfile.mkdtemp(prefix='updater_clean_')) / 'EasyClassDesktop'
        make_install(clean)
        self.assertEqual(layout.run_layout(clean), EXIT_OK)

    def test_cancel_returns_cancelled_without_changes(self):
        code = layout.run_layout(self.root, interactive=True, ask=lambda r, t, why: 'cancel')
        self.assertEqual(code, EXIT_LAYOUT_CANCELLED)
        self.assertTrue((self.root / 'EasyClassLauncher').is_dir())

    def test_no_returns_unsafe_without_changes(self):
        code = layout.run_layout(self.root, interactive=True, ask=lambda r, t, why: 'no')
        self.assertEqual(code, EXIT_LAYOUT_UNSAFE)
        self.assertTrue((self.root / 'EasyClassLauncher').is_dir())
        self.assertFalse((self.root / 'EasyClassDesktop').exists())

    def test_yes_repairs_and_returns_repaired(self):
        with mock.patch.object(layout, 'update_shortcuts', return_value=([], [])), \
             mock.patch.object(layout, 'update_registry', return_value=([], [])), \
             mock.patch('updater.workflow.kill_processes', return_value=None):
            code = layout.run_layout(self.root, interactive=True,
                                     ask=lambda r, t, why: 'yes')
        self.assertEqual(code, EXIT_LAYOUT_REPAIRED)
        self.assertTrue((self.root / 'EasyClassDesktop' / 'EasyClassLauncher'
                         / 'EasyClassLauncher.exe').is_file())
        self.assertTrue((self.root / 'Other' / 'sub').is_dir())

    def test_silent_mode_repairs_without_asking(self):
        with mock.patch.object(layout, 'update_shortcuts', return_value=([], [])), \
             mock.patch.object(layout, 'update_registry', return_value=([], [])), \
             mock.patch('updater.workflow.kill_processes', return_value=None):
            code = layout.run_layout(self.root, interactive=False)
        self.assertEqual(code, EXIT_LAYOUT_REPAIRED)
        self.assertTrue((self.root / 'EasyClassDesktop' / 'EasyClassLauncher'
                         / 'EasyClassLauncher.exe').is_file())

    def test_repair_error_returns_error_code(self):
        with mock.patch.object(layout, '_copy_owned', side_effect=RuntimeError('boom')), \
             mock.patch('updater.workflow.kill_processes', return_value=None):
            code = layout.run_layout(self.root, interactive=True,
                                     ask=lambda r, t, why: 'yes')
        self.assertEqual(code, EXIT_ERROR)
        self.assertTrue((self.root / 'EasyClassLauncher').is_dir())


class RegistryRewriteTest(unittest.TestCase):
    def test_registry_rewrite_dry_run_on_this_platform(self):
        # dry_run 不写注册表；无匹配时应返回空更新
        updates, warnings = layout.update_registry(
            Path(r'Z:\definitely\not\an\install'), Path(r'Z:\definitely\not\an\install2'),
            dry_run=True)
        self.assertEqual(updates, [])
        self.assertEqual(warnings, [])


if __name__ == '__main__':
    unittest.main()
