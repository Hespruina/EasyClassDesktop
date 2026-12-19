"""桌面端本地数据核入口。

启动顺序（与云端 EasyCore 一致，不能调换）：
    monkey.patch_all()  → 配置本地目录环境变量 → 建表 → 建本地单用户 → 注册业务蓝图 → WSGIServer

本地数据核复用云端 EasyCore 的业务蓝图 / 服务 / SQLite 模型：
- 计票、任务、积分表、座位表、名单、小组包、易字数识别与历史；
- 独立的本地数据目录（%LOCALAPPDATA%/EasyClassDesktop/data/local_data），与云端完全隔离；
- 本地模式不需要登录，所有请求固定绑定本机单用户（user_id=1）。
"""
from gevent import monkey

monkey.patch_all()  # noqa: E402 —— 必须在其它 import 之前

import argparse  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import sqlite3  # noqa: E402
import sys  # noqa: E402
import time  # noqa: E402
from pathlib import Path  # noqa: E402

log = logging.getLogger("localdata_core")

LOCAL_USER_ID = 1
LOCAL_CONFIG_TEXT = """\
# 桌面端本地数据核配置（自动生成，勿手工修改）
app:
  secret_key: easyclass-desktop-local-data
sso: {}
security:
  allowed_origins: []
  cookie_secure: false
  cookie_httponly: true
  cookie_samesite: Lax
ratelimit:
  enabled: false
limits:
  max_lists_per_user: 500
  max_items_per_list: 1000
  min_name_length: 1
  max_name_length: 20
textcounter:
  cache:
    enabled: true
"""


def _add_upstream_to_path():
    """源码直跑模式：把同级 EasyCore 目录加入 sys.path，便于 import app。"""
    here = Path(__file__).resolve()
    candidates = []
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "EasyCore")
    env_dir = os.environ.get("EASYCORE_UPSTREAM_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    for cand in candidates:
        try:
            if (cand / "app").is_dir():
                text = str(cand)
                if text not in sys.path:
                    sys.path.insert(0, text)
                return
        except Exception:
            continue


def _prepare_dirs(args):
    data_dir = Path(args.data_dir).expanduser().resolve()
    config_dir = Path(args.config_dir).expanduser().resolve() if args.config_dir else data_dir
    models_dir = Path(args.models_dir).expanduser().resolve() if args.models_dir else None
    public_dir = data_dir / "public"
    packages_dir = data_dir / "packages"
    for folder in (data_dir, config_dir, public_dir, packages_dir):
        folder.mkdir(parents=True, exist_ok=True)

    config_file = config_dir / "config.yml"
    if not config_file.exists():
        config_file.write_text(LOCAL_CONFIG_TEXT, encoding="utf-8")

    os.environ["EASYCORE_LOCAL_MODE"] = "1"
    os.environ["EASYCORE_DATA_DIR"] = str(data_dir)
    os.environ["EASYCORE_CONFIG"] = str(config_file)
    os.environ["EASYCORE_CONFIG_DIR"] = str(config_dir)
    os.environ["EASYCORE_PUBLIC_DIR"] = str(public_dir)
    os.environ["EASYCORE_PACKAGES_DIR"] = str(packages_dir)
    os.environ["EASYCORE_LEGACY_DIR"] = str(data_dir)
    if models_dir is not None:
        os.environ["EASYCORE_MODELS_DIR"] = str(models_dir)
    # 本地数据核不需要任何云端地址配置，避免误连
    os.environ.pop("EASYCORE_PATH_PREFIX", None)
    return data_dir


def _ensure_local_user():
    from app import paths
    from app.db import sqlite_gate

    sqlite_gate.initialize()
    conn = sqlite3.connect(str(paths.DB_FILES["user"]), timeout=10)
    try:
        conn.execute(
            "INSERT OR IGNORE INTO users "
            "(id, username, sso_provider, sso_user_id, display_name, is_active) "
            "VALUES (?, ?, 'local', 'local', ?, 1)",
            (LOCAL_USER_ID, "local", "本地用户"),
        )
        conn.commit()
    finally:
        conn.close()


def create_app():
    from flask import Flask, jsonify

    from app import errors
    from app.db import seats_db
    from app.extensions import sock
    from app.blueprints import counter, groups, lists, score, seats, tasks, textcounter

    app = Flask(__name__, static_folder=None)
    try:
        app.json.ensure_ascii = False
    except Exception:
        pass
    app.secret_key = "easyclass-desktop-local-data"

    sock.init_app(app)
    errors.register_error_handlers(app)
    errors.register_layout_error_handler(app, seats_db.SeatLayoutError)

    # 只注册本地模式需要的业务蓝图（路径与云端 API 保持一致）
    for bp in (counter.bp, tasks.bp, score.bp, seats.bp, lists.bp, groups.bp, textcounter.bp):
        app.register_blueprint(bp)

    @app.after_request
    def _no_cache(resp):
        try:
            from flask import request

            if request.path.startswith("/api/"):
                resp.headers["Cache-Control"] = "no-store"
        except Exception:
            pass
        return resp

    @app.route("/health")
    def health():
        return jsonify({"ok": True, "status": "ok", "service": "localdata", "pid": os.getpid()})

    return app


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="localdata_core")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--data-dir", required=True)
    parser.add_argument("--config-dir", default="")
    parser.add_argument("--models-dir", default="")
    # 入口由 EasyCore.exe --local-data-core 分发，忽略该标记参数
    args, _unknown = parser.parse_known_args(argv)
    return args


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

    _prepare_dirs(args)
    _add_upstream_to_path()

    sdk_version = ""
    try:
        from easyclass_sdk import __version__ as sdk_version
        from easyclass_sdk import paths as sdk_paths
        from easyclass_sdk import process as sdk_process

        guard = sdk_process.SingleInstance("EasyClassLocalDataCore")
        if guard.already_running:
            log.info("本地数据核已在运行，当前进程退出")
            return 0
    except Exception:
        sdk_paths = None
        guard = None

    try:
        _ensure_local_user()
        app = create_app()

        from gevent.pywsgi import WSGIServer

        # 预热易字数 ONNX 模型：本地推理首次请求不计入模型加载耗时（性能评估“帮我决定”）
        try:
            from app.services import textcounter as textcounter_service

            textcounter_service.warmup()
        except Exception:
            log.exception("易字数模型预热异常")

        server = WSGIServer(("127.0.0.1", int(args.port or 0)), app, log=None, error_log=None)
        server.start()
        port = int(getattr(server, "server_port", None) or server.address[1])
        log.info("本地数据核监听 127.0.0.1:%s（数据目录 %s）", port, args.data_dir)
        if sdk_paths is not None:
            sdk_paths.write_runtime(
                "localdata",
                {
                    "pid": os.getpid(),
                    "port": port,
                    "url": f"http://127.0.0.1:{port}",
                    "data_dir": str(Path(args.data_dir).resolve()),
                    "started_at": time.time(),
                    "version": sdk_version,
                },
            )
        while True:
            time.sleep(1.0)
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
