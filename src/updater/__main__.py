"""EasyClassUpdater CLI。

用法（Inno [Code] PrepareToInstall 调用）：

    EasyClassUpdater.exe check --data-root "<数据根>"
        只读检测：0 健康 / 10 损坏 / 30 异常

    EasyClassUpdater.exe run --data-root "<数据根>" [--corrupt-action repair|reset]
        副本迁移 + 原子替换：0 成功 / 10 未给损坏策略但有损坏 /
        20 修复尝试后仍有损坏 / 30 异常（原目录未动）
"""
import argparse
import logging
import sys
from pathlib import Path

from . import EXIT_ERROR, workflow


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog='EasyClassUpdater',
        description='EasyClass 桌面端安装器内置：数据自检 / 迁移 / 修复（原子替换）')
    parser.add_argument('mode', choices=['check', 'run'], help='check=只读检测；run=迁移并替换')
    parser.add_argument('--data-root', default=None,
                        help='数据根目录（默认 LOCALAPPDATA\\EasyClassDesktop；'
                             'EASYCLASS_DATA_DIR 环境变量优先）')
    parser.add_argument('--corrupt-action', choices=['repair', 'reset'], default='',
                        help='检测到损坏时的处置策略（run 模式；不给则损坏时退出码 10）')
    parser.add_argument('--verbose', action='store_true', help='输出 DEBUG 日志')
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format='%(asctime)s [%(levelname)s] %(name)s: %(message)s')

    data_root = args.data_root
    if not data_root:
        try:
            from easyclass_sdk.paths import data_root as sdk_data_root
            data_root = str(sdk_data_root())
        except Exception:
            import os
            base = os.environ.get('LOCALAPPDATA') or str(Path.home() / 'AppData' / 'Local')
            data_root = str(Path(base) / 'EasyClassDesktop')

    try:
        target_version = _target_version()
    except Exception:
        logging.getLogger('updater.cli').exception('读取目标版本失败')
        return EXIT_ERROR

    if args.mode == 'check':
        return workflow.check(Path(data_root))
    return workflow.run(Path(data_root), target_version,
                        corrupt_action=args.corrupt_action)


def _target_version() -> str:
    """目标版本唯一来源：easyclass_sdk.__version__（与安装包版本同源）。"""
    from easyclass_sdk import __version__
    return __version__


if __name__ == '__main__':
    sys.exit(main())
