"""EasyClassAdministratorTool 入口。

普通启动：作为提权常驻助手运行（需管理员权限）。
--install-autostart / --uninstall-autostart：供安装器以管理员身份调用的一次性任务管理。
"""
import argparse
import logging
import os
import sys

from easyclass_sdk import log as log_mod, paths, process, winadmin
from administrator_tool.service import AdminToolService

log = logging.getLogger("administrator_tool")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="EasyClassAdministratorTool")
    parser.add_argument("--elevated", action="store_true", help="由 UAC 提权启动（忽略）")
    parser.add_argument("--install-autostart", action="store_true", help="创建管理员自启计划任务后退出")
    parser.add_argument("--uninstall-autostart", action="store_true", help="删除管理员自启计划任务后退出")
    parser.add_argument("--launcher-exe", default="", help="启动器可执行文件路径（可选）")
    args = parser.parse_args(argv)

    log_mod.setup_logging("administrator_tool")

    if args.install_autostart or args.uninstall_autostart:
        if args.install_autostart:
            launcher_exe = args.launcher_exe or str(paths.core_exe("EasyClassLauncher"))
            ok, msg = winadmin.create_task(launcher_exe)
            if not ok:
                log.warning("创建管理员自启任务失败：%s", msg)
                print(msg)
                return 2
            print("OK")
            return 0
        ok, msg = winadmin.delete_task()
        if not ok:
            log.warning("删除管理员自启任务失败：%s", msg)
            print(msg)
            return 3
        print("OK")
        return 0

    if not winadmin.is_admin():
        log.warning("AdministratorTool 需要管理员权限才能运行")
        return 1

    guard = process.SingleInstance("EasyClassAdministratorTool")
    if guard.already_running:
        log.info("AdministratorTool 已在运行，当前进程退出")
        return 0

    service = AdminToolService()
    try:
        return service.start()
    except KeyboardInterrupt:
        return 0
    finally:
        service.cleanup()
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
