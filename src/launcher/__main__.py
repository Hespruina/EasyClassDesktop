"""EasyClassLauncher 入口。"""
import argparse
import logging
import sys
import time
from pathlib import Path

from easyclass_sdk import ipc, lifecycle, log as log_mod, paths, process
from launcher.service import LauncherService

log = logging.getLogger("launcher")


def app_root() -> Path:
    if paths.is_compiled():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="EasyClassLauncher")
    parser.add_argument("--daemon", action="store_true", help="常驻后台启动，不主动显示主窗口")
    args = parser.parse_args(argv)

    log_mod.setup_logging("launcher")
    guard = process.SingleInstance("EasyClassLauncher")
    if guard.already_running:
        log.info("EasyClassLauncher 已在运行，转发显示请求")
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                if process.service_alive("launcher", timeout=1.0):
                    info = paths.read_runtime("launcher")
                    ipc.rpc_call(info["port"], "launcher.show", {}, timeout=15.0)
                    break
            except Exception:
                pass
            time.sleep(0.3)
        return 0

    # 新会话启动：清理上一次退出可能残留的退出意图标记
    lifecycle.clear_shutdown()
    service = LauncherService(app_root() / "web")
    try:
        service.start(show_ui=not args.daemon)
        service.wait()
    except KeyboardInterrupt:
        pass
    finally:
        guard.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
