"""EasyCore 本地服务入口。"""
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from werkzeug.serving import make_server

from easyclass_sdk import __version__, log as log_mod
from easyclass_sdk import paths, process, supervision
from easycore_local.cloud_link import CloudLink
from easycore_local import localdata
from easycore_local.randamer_relay import RandamerRelay
from easycore_local.service import LocalCoreState, create_app

log = logging.getLogger("easycore_local")


def app_root() -> Path:
    if paths.is_compiled():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def main() -> int:
    log_mod.setup_logging("easycore_local")
    guard = process.SingleInstance("EasyClassLocalCore")
    if guard.already_running:
        log.info("EasyCore 本地服务已在运行，当前进程退出")
        return 0

    state = LocalCoreState(app_root() / "web")
    app = create_app(state)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    state.port = int(server.server_port)
    paths.write_runtime(
        "easycore",
        {
            "pid": os.getpid(),
            "port": state.port,
            "started_at": time.time(),
            "version": __version__,
            "url": f"http://127.0.0.1:{state.port}",
        },
    )
    log.info("EasyCore 本地服务监听 127.0.0.1:%s", state.port)

    stop_evt = threading.Event()

    def _graceful(*_args):
        stop_evt.set()

    try:
        signal.signal(signal.SIGTERM, _graceful)
        signal.signal(signal.SIGINT, _graceful)
    except Exception:
        pass

    def _serve():
        try:
            server.serve_forever()
        except Exception:
            log.exception("EasyCore 本地服务异常")
        finally:
            stop_evt.set()

    threading.Thread(target=_serve, name="easycore-http", daemon=True).start()
    state.stall_tracker.start()
    # 对等互监：EasyCore 参与核心进程互保，并负责按需常驻的本地数据核
    supervision.start_watchdog("easycore", ensurers={"localdata": lambda: localdata.ensure()})

    # 与云端保持专用 app WebSocket 长连接（心跳同步登录态、代发云名单等请求）
    state.cloud_link = CloudLink(state)
    state.cloud_link.start()

    # 常驻易点名云端遥控 WS 中继：提前获取并缓存遥控码，供 Randamer 页面直接复用
    state.randamer_relay = RandamerRelay()
    state.randamer_relay.start()

    while not stop_evt.wait(0.5):
        pass

    try:
        supervision.stop_all()
    except Exception:
        pass
    try:
        if state.randamer_relay is not None:
            state.randamer_relay.stop()
    except Exception:
        pass
    try:
        localdata.stop()
    except Exception:
        pass
    try:
        server.shutdown()
    except Exception:
        pass
    if paths.read_runtime("easycore") and paths.read_runtime("easycore").get("pid") == os.getpid():
        try:
            paths.runtime_file("easycore").unlink(missing_ok=True)
        except Exception:
            pass
    guard.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
