"""EasyClassWebview 服务入口。"""
import logging
import sys

from easyclass_sdk import log as log_mod, paths, process
from webview_service.service import run_webview_service

log = logging.getLogger("webview_service")


def main() -> int:
    log_mod.setup_logging("webview_service")
    guard = process.SingleInstance("EasyClassWebview")
    if guard.already_running:
        log.info("EasyClassWebview 已在运行，当前进程退出")
        return 0
    cfg = paths.load_config()
    max_instances = int(cfg.get("webview_max_instances") or 4)
    log.info("启动 EasyClassWebview，WebView2 实例上限=%s", max_instances)
    run_webview_service(max_instances=max_instances)
    return 0


if __name__ == "__main__":
    sys.exit(main())
