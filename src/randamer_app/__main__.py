"""易点名（Randamer）桌面应用入口。

启动链路：
  1. 检查 EasyClassLauncher 常驻进程，不存在则拉起
  2. 向 Launcher 申请 Webview 会话（Launcher 负责确保 EasyClassWebview 运行）
  3. 通过本地 EasyCore 分配端口并启动应用自己的本地 HTTP 服务（仅静态资源 + 本地账号 + 云端透明代理）
  4. 与 EasyClassWebview 建立 IPC 并请求创建窗口；窗口关闭即退出
"""
import logging
import os
import sys
import threading
import time
from pathlib import Path

from easyclass_sdk import easycore, launcher, log as log_mod, paths, process
from easyclass_sdk.webview_client import WebviewSession
from randamer_app.server import create_server, find_randamer_dir

log = logging.getLogger("randamer_app")

TOOL_ID = "Randamer"


def app_root() -> Path:
    if paths.is_compiled():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _start_http_server(randamer_dir: Path, cloud_base: str):
    last_error = None
    for attempt in range(4):
        if attempt == 0:
            try:
                port = easycore.allocate_port(TOOL_ID)
            except Exception:
                port = process.allocate_free_port()
        else:
            port = process.allocate_free_port()
        try:
            server = create_server(("127.0.0.1", port), randamer_dir, cloud_base)
            return server, int(server.server_address[1])
        except OSError as exc:
            last_error = exc
            time.sleep(0.2)
    raise RuntimeError(f"无法启动易点名本地服务: {last_error}")


def main() -> int:
    log_mod.setup_logging("randamer_app")
    guard = process.SingleInstance("EasyClassRandamer")
    if guard.already_running:
        log.info("易点名已在运行，当前进程退出")
        return 0

    server = None
    session = None
    try:
        # 1) 确保 Launcher 常驻
        process.ensure_launcher(timeout=40)
        # 2) 向 Launcher 申请 Webview 会话（Launcher 内部会确保 Webview 已拉起）
        launcher.request_webview_session(TOOL_ID, os.getpid(), timeout=45)

        # 3) 启动本地 HTTP 服务（高位端口由本地 EasyCore 分配）
        cfg = paths.load_config()
        randamer_dir = find_randamer_dir(app_root())
        server, port = _start_http_server(randamer_dir, cfg["cloud_base"])
        threading.Thread(target=server.serve_forever, name="randamer-http", daemon=True).start()
        easycore.register_tool(TOOL_ID, port, os.getpid(), "易点名")
        log.info("易点名本地服务监听 127.0.0.1:%s（静态目录 %s，云端 %s）", port, randamer_dir, cfg["cloud_base"])

        closed = threading.Event()

        def on_event(name, data):
            log.info("Webview 事件 %s: %s", name, data)
            if name in ("window.closed", "window.evicted"):
                if str((data or {}).get("window_id")) == "main":
                    closed.set()
            elif name == "session.revoked":
                closed.set()

        def session_provider():
            res = launcher.request_webview_session(TOOL_ID, os.getpid(), timeout=45)
            return int(res["port"]), res["token"]

        session = WebviewSession(TOOL_ID, on_event=on_event, session_provider=session_provider, auto_reconnect=True)
        session.start()
        session.create_window(
            "main",
            url=f"http://127.0.0.1:{port}/",
            title="易点名",
            width=1240,
            height=820,
            min_width=960,
            min_height=640,
            maximized=True,
            capabilities=["notify", "fileDialog", "account", "window", "localLists"],
        )
        log.info("已请求 Webview 创建易点名窗口")

        while not closed.wait(0.5):
            pass
        log.info("易点名窗口关闭，应用退出")
        return 0
    except Exception as exc:  # noqa: BLE001
        log.exception("易点名启动失败: %s", exc)
        return 1
    finally:
        try:
            if session:
                session.stop()
        except Exception:
            pass
        try:
            if server:
                server.shutdown()
        except Exception:
            pass
        try:
            easycore.unregister_tool(TOOL_ID)
        except Exception:
            pass
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
