"""构建期契约校验测试：installer.iss 与 Python 侧进程清单 / 退出码 / 目录名一致。

运行：python -m unittest test.updater.test_contracts -v
"""
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
SRC = ROOT / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

_spec = importlib.util.spec_from_file_location('easyclass_build', ROOT / 'packaging' / 'build.py')
build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(build)

ISS_TEXT = (ROOT / 'packaging' / 'installer.iss').read_text(encoding='utf-8')


class ContractsTest(unittest.TestCase):
    def test_repo_contracts_hold(self):
        build.validate_contracts(ISS_TEXT)  # 不抛异常即通过

    def test_missing_process_in_iss_detected(self):
        mutated = ISS_TEXT.replace('/IM Randamer.exe', '/IM SomethingElse.exe')
        self.assertNotEqual(mutated, ISS_TEXT)
        with self.assertRaises(SystemExit):
            build.validate_contracts(mutated)

    def test_exit_code_mismatch_detected(self):
        mutated = ISS_TEXT.replace('UpdaterExitLayoutUnsafe = 42;', 'UpdaterExitLayoutUnsafe = 99;')
        self.assertNotEqual(mutated, ISS_TEXT)
        with self.assertRaises(SystemExit):
            build.validate_contracts(mutated)

    def test_directory_contract_mismatch_detected(self):
        mutated = ISS_TEXT.replace('DefaultDirName={localappdata}\\Programs\\EasyClassDesktop',
                                   'DefaultDirName={localappdata}\\EasyClassDesktop')
        self.assertNotEqual(mutated, ISS_TEXT)
        with self.assertRaises(SystemExit):
            build.validate_contracts(mutated)


if __name__ == '__main__':
    unittest.main()
