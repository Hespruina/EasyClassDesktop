"""工具应用桌面壳入口（与 Randamer 相同的启动链路）。

启动链路：
  1. 单实例守卫
  2. 确保 EasyClassLauncher 常驻，并向 Launcher 申请 Webview 会话
  3. 启动本地 HTTP 壳服务（静态资源 + 云端/本地代理 + 账号）
  4. 通过 Webview 创建主窗口；窗口关闭即退出
"""
import logging
import os
import sys
import threading
from pathlib import Path

from easyclass_sdk import easycore, launcher, log as log_mod, paths, process
from easyclass_sdk.webview_client import WebviewSession
from tool_app.server import start_http_server
from tool_app.specs import TOOL_SPECS

log = logging.getLogger("tool_app")


def run(tool_id: str) -> int:
    spec = TOOL_SPECS[tool_id]
    log_mod.setup_logging("tool_" + tool_id.lower())
    guard = process.SingleInstance(spec.get("single_instance") or f"EasyClass{tool_id}")
    if guard.already_running:
        log.info("%s 已在运行，当前进程退出", spec.get("title"))
        return 0

    server = None
    session = None
    try:
        process.ensure_launcher(timeout=40)
        launcher.request_webview_session(tool_id, os.getpid(), timeout=45)

        server, port = start_http_server(tool_id)
        easycore.register_tool(tool_id, port, os.getpid(), spec.get("title") or tool_id)
        log.info("%s 本地壳服务监听 127.0.0.1:%s", spec.get("title"), port)

        closed = threading.Event()

        def on_event(name, data):
            log.info("Webview 事件 %s: %s", name, data)
            if name in ("window.closed", "window.evicted"):
                if str((data or {}).get("window_id")) == "main":
                    closed.set()
            elif name == "session.revoked":
                closed.set()

        def session_provider():
            res = launcher.request_webview_session(tool_id, os.getpid(), timeout=45)
            return int(res["port"]), res["token"]

        win = spec.get("window") or {}
        session = WebviewSession(tool_id, on_event=on_event, session_provider=session_provider, auto_reconnect=True)
        session.start()
        session.create_window(
            "main",
            url=f"http://127.0.0.1:{port}/",
            title=spec.get("title") or tool_id,
            width=int(win.get("width") or 1280),
            height=int(win.get("height") or 800),
            min_width=int(win.get("min_width") or 960),
            min_height=int(win.get("min_height") or 640),
            maximized=True,
            capabilities=list(spec.get("capabilities") or ["notify", "fileDialog", "account", "window"]),
        )
        log.info("已请求 Webview 创建 %s 窗口", spec.get("title"))

        while not closed.wait(0.5):
            pass
        log.info("%s 窗口关闭，应用退出", spec.get("title"))
        return 0
    except Exception as exc:  # noqa: BLE001
        log.exception("%s 启动失败: %s", spec.get("title"), exc)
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
            easycore.unregister_tool(tool_id)
        except Exception:
            pass
        guard.release()
