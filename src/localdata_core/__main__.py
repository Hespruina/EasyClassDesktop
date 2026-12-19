"""桌面端本地数据核入口（EasyClassDesktop 自研独立实现）。

不依赖云端 EasyCore 的任何业务代码：名单、易计票、易任务、易积分、易排座、
小组与易字数识别的本地数据能力全部在本包内独立实现，数据保存在
``<data-dir>/easyclass_local.db``（SQLite）。

启动顺序：
    建目录/初始化 SQLite → 预热易字数 ONNX 模型 → 启动多线程 HTTP/WS 服务
    → 写 runtime/localdata.json → 常驻服务。
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from pathlib import Path

log = logging.getLogger("localdata_core")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="localdata_core")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--config-dir", default="")
    parser.add_argument("--models-dir", default="")
    # 入口由 EasyCore.exe --local-data-core 分发，忽略该标记参数
    args, _unknown = parser.parse_known_args(argv)
    return args


def _prepare_dirs(args):
    data_dir = Path(args.data_dir).expanduser().resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    models_dir = None
    if args.models_dir:
        candidate = Path(args.models_dir).expanduser().resolve()
        if candidate.exists():
            models_dir = candidate
    if models_dir is None:
        for cand in (
            data_dir / "models",
            Path(sys.executable).resolve().parent / "models",
            Path(sys.executable).resolve().parent.parent / "EasyCore" / "models",
        ):
            if (cand / "textcounter").is_dir():
                models_dir = cand
                break
    if models_dir is not None:
        os.environ["EASYCORE_MODELS_DIR"] = str(models_dir)
    return data_dir, models_dir


def main(argv=None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    data_dir, models_dir = _prepare_dirs(args)

    from . import server, store, textcounter_api

    store.init(data_dir)

    sdk_version = ""
    sdk_paths = None
    guard = None
    try:
        from easyclass_sdk import __version__ as sdk_version
        from easyclass_sdk import paths as sdk_paths
        from easyclass_sdk import process as sdk_process

        guard = sdk_process.SingleInstance("EasyClassLocalDataCore")
        if guard.already_running:
            log.info("本地数据核已在运行，当前进程退出")
            return 0
    except Exception:
        sdk_version = ""
        sdk_ready = False
    else:
        sdk_ready = True

    try:
        app = server.create_app(models_dir)

        # 预热易字数 ONNX 模型：让首次识别的耗时统计不含模型加载时间
        try:
            ok = textcounter_api.engine().warmup()
            log.info("易字数本地识别模型预热%s（模型目录 %s）", "完成" if ok else "失败", models_dir)
        except Exception:
            log.exception("易字数模型预热异常（将在首次识别时尝试加载）")

        from werkzeug.serving import make_server

        httpd = make_server("127.0.0.1", int(args.port or 0), app, threaded=True)
        port = int(getattr(httpd, "server_port", None) or 0)
        log.info("本地数据核监听 127.0.0.1:%s（数据目录 %s）", port, data_dir)
        if sdk_paths is not None:
            sdk_paths.write_runtime(
                "localdata",
                {
                    "pid": os.getpid(),
                    "port": port,
                    "url": f"http://127.0.0.1:{port}",
                    "data_dir": str(data_dir),
                    "started_at": time.time(),
                    "version": sdk_version,
                },
            )
        httpd.serve_forever()
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        log.exception("本地数据核启动失败")
        return 1
    finally:
        try:
            if sdk_paths is not None and guard is not None:
                info = sdk_paths.read_runtime("localdata")
                if info and int(info.get("pid") or 0) == os.getpid():
                    sdk_paths.runtime_file("localdata").unlink(missing_ok=True)
                guard.release()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
