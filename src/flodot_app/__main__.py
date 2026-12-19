"""易点（FloDot）设置入口应用。

启动链路：
  1. 单实例守卫
  2. 确保 EasyClassLauncher 常驻，并向 Launcher 申请 Webview 会话
  3. 通过本地 EasyCore 分配端口并启动本地 Flask 设置服务
  4. 注册工具并请求 Webview 创建设置窗口；窗口关闭或会话撤销即退出
"""
import logging
import os
import sys
import threading
import time
from pathlib import Path

from easyclass_sdk import easycore, launcher, log as log_mod, paths, process
from easyclass_sdk.webview_client import WebviewSession
from flodot_app.server import create_server, find_web_dir

log = logging.getLogger("flodot_app")

TOOL_ID = "FloDot"


def app_root() -> Path:
    if paths.is_compiled():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _start_http_server(web_dir: Path):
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
            server = create_server(("127.0.0.1", port), web_dir)
            return server, int(server.server_port)
        except OSError as exc:
            last_error = exc
            time.sleep(0.2)
    raise RuntimeError(f"无法启动易点设置服务: {last_error}")


def main() -> int:
    log_mod.setup_logging("flodot_app")
    guard = process.SingleInstance("EasyClassFloDot")
    if guard.already_running:
        log.info("易点设置窗口已在运行，当前进程退出")
        return 0

    server = None
    session = None
    try:
        # 1) 确保 Launcher 常驻
        process.ensure_launcher(timeout=40)
        # 2) 向 Launcher 申请 Webview 会话（Launcher 内部会确保 Webview 已拉起）
        launcher.request_webview_session(TOOL_ID, os.getpid(), timeout=45)

        # 3) 启动本地 Flask 设置服务
        web_dir = find_web_dir(app_root())
        server, port = _start_http_server(web_dir)
        threading.Thread(target=server.serve_forever, name="flodot-http", daemon=True).start()
        easycore.register_tool(TOOL_ID, port, os.getpid(), "易点")
        log.info("易点设置服务监听 127.0.0.1:%s（静态目录 %s）", port, web_dir)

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

        # 4) 请求创建主设置窗口
        session = WebviewSession(TOOL_ID, on_event=on_event, session_provider=session_provider, auto_reconnect=True)
        session.start()
        session.create_window(
            "main",
            url=f"http://127.0.0.1:{port}/",
            title="易点 FloDot",
            width=1280,
            height=840,
            min_width=1024,
            min_height=680,
            capabilities=["notify", "account", "window"],
        )
        log.info("已请求 Webview 创建易点设置窗口")

        while not closed.wait(0.5):
            pass
        log.info("易点设置窗口关闭，应用退出")
        return 0
    except Exception as exc:  # noqa: BLE001
        log.exception("易点设置启动失败: %s", exc)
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
                server.server_close()
        except Exception:
            pass
        try:
            easycore.unregister_tool(TOOL_ID)
        except Exception:
            pass
        guard.release()


if __name__ == "__main__":
    sys.exit(main())
