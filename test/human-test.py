#!/usr/bin/env python3
"""EasyClassDesktop 人工测试启动器（源码直跑，连接真实云端 EasyCore）。

功能：
- 以源码直跑方式启动测试客户端（EasyClassLauncher / EasyCore 本地服务 / Webview / Widgets / PackageManager）
- 使用真实云端 EasyCore（不启动虚拟云），配置沿用默认主备云端地址
- 模拟安装目录放在 test/testing-env/，应用安装、启动、卸载均走真实流程，
  但跳过桌面与开始菜单快捷方式等真机操作
- 记录完整测试日志：
  - test/testing-logs/<run-id>/harness.log        测试框架事件、进程/服务/窗口/应用状态变化
  - test/testing-logs/<run-id>/human-actions.log  人工操作触发的本地 HTTP 请求（JSONL）
  - test/testing-logs/<run-id>/components/        各组件日志（launcher、easycore_local、webview_service 等）
  - test/testing-logs/<run-id>/stdio/             各组件标准输出/错误日志
  - test/testing-logs/<run-id>/summary.json       本次测试摘要
- 在终端按 Ctrl+C 结束测试：自动关闭测试进程、收集日志并还原测试前环境
"""
import ctypes
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
TEST_DIR = REPO_ROOT / "test"
ENV_DIR = TEST_DIR / "testing-env"
LOGS_ROOT = TEST_DIR / "testing-logs"

RUN_TS = datetime.now().strftime("%Y%m%d-%H%M%S")
RUN_ID = f"{RUN_TS}-{os.getpid()}"
LOG_DIR = LOGS_ROOT / RUN_ID
HARNESS_LOG = LOG_DIR / "harness.log"
HUMAN_ACTION_LOG = LOG_DIR / "human-actions.log"
PID_FILE = LOG_DIR / "pids.log"
STDIO_DIR = LOG_DIR / "stdio"
COMPONENT_LOG_DIR = LOG_DIR / "components"
SUMMARY_PATH = LOG_DIR / "summary.json"

DATA_DIR = ENV_DIR / "data"
RUNTIME_DIR = DATA_DIR / "runtime"
DATA_LOGS_DIR = DATA_DIR / "logs"


def reconfigure_stdio():
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding="utf-8", errors="replace")
            elif stream is not None:
                stream.reconfigure(errors="replace")
        except Exception:
            pass


def now_iso():
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def append_jsonl(path: Path, data: dict):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(data, ensure_ascii=False) + "\n")
    except Exception:
        pass


def pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            try:
                kernel32.CloseHandle(ctypes.c_void_p(handle))
            except Exception:
                pass
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


class HumanTest:
    def __init__(self):
        self.env = {}
        self.backup_env = None
        self.launcher_proc = None
        self.tracked_pids = set()
        self.stop_event = False
        self.stop_signal = None
        self.started_at = time.time()
        self.ipc = None
        self.paths = None
        self.cloud_bases = []
        self._last_services = None
        self._last_windows = None
        self._last_apps = None
        self._last_launcher_alive = None
        self._last_sync = 0.0
        self._cleaned = False

    # ---------- 日志 ----------
    def log_event(self, event: str, **fields):
        entry = {"ts": now_iso(), "event": event}
        entry.update(fields)
        append_jsonl(HARNESS_LOG, entry)

    def console(self, text: str = ""):
        print(text, flush=True)

    def sync_component_logs(self):
        try:
            if not DATA_LOGS_DIR.is_dir():
                return
            COMPONENT_LOG_DIR.mkdir(parents=True, exist_ok=True)
            for src in DATA_LOGS_DIR.iterdir():
                if not src.is_file():
                    continue
                try:
                    shutil.copy2(src, COMPONENT_LOG_DIR / src.name)
                except Exception:
                    pass
        except Exception:
            pass

    # ---------- 环境准备 / 还原 ----------
    def build_env(self) -> dict:
        env = dict(os.environ)
        env["EASYCLASS_SOURCE_ROOT"] = str(REPO_ROOT)
        env["EASYCLASS_INSTALL_DIR"] = str(ENV_DIR)
        env["EASYCLASS_DATA_DIR"] = str(DATA_DIR)
        env["EASYCLASS_HUMAN_TEST"] = "1"
        env["EASYCLASS_NO_SHORTCUTS"] = "1"
        env["EASYCLASS_INSTANCE_SUFFIX"] = f"-HumanTest-{RUN_ID}"
        env["EASYCLASS_HUMAN_ACTION_LOG"] = str(HUMAN_ACTION_LOG)
        env["EASYCLASS_TEST_STDIO_LOG_DIR"] = str(STDIO_DIR)
        env["EASYCLASS_TEST_PID_FILE"] = str(PID_FILE)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        # 强制使用默认真实云端地址，避免被外部环境变量指向虚拟云
        env.pop("EASYCLASS_CLOUD_BASE", None)
        env.pop("EASYCLASS_CLOUD_BACKUP_BASE", None)
        existing = str(env.get("PYTHONPATH") or "")
        parts = [p for p in existing.split(os.pathsep) if p]
        src = str(SRC_DIR)
        if src not in parts:
            parts.insert(0, src)
        env["PYTHONPATH"] = os.pathsep.join(parts)
        return env

    def prepare_env(self):
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        STDIO_DIR.mkdir(parents=True, exist_ok=True)
        COMPONENT_LOG_DIR.mkdir(parents=True, exist_ok=True)

        if ENV_DIR.exists():
            backup = TEST_DIR / f".testing-env-backup-{RUN_ID}"
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
            os.replace(ENV_DIR, backup)
            self.backup_env = backup
            self.log_event("env_backed_up", original=str(ENV_DIR), backup=str(backup))

        ENV_DIR.mkdir(parents=True, exist_ok=True)
        (ENV_DIR / "apps").mkdir(parents=True, exist_ok=True)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        seeded_builtin = self._seed_builtin_apps()
        self.log_event(
            "env_prepared",
            install_dir=str(ENV_DIR),
            apps_dir=str(ENV_DIR / "apps"),
            data_dir=str(DATA_DIR),
            builtin_apps=seeded_builtin,
        )

    def _seed_builtin_apps(self):
        """把带 builtin 标记的内置应用预置进模拟安装目录（随客户端自带）。"""
        seeded = []
        tools_dir = REPO_ROOT / "tools"
        apps_dir = ENV_DIR / "apps"
        if not tools_dir.is_dir():
            return seeded
        for manifest_path in sorted(tools_dir.glob("*/ec-package.json")):
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if not isinstance(manifest, dict) or not manifest.get("builtin"):
                continue
            app_id = str(manifest.get("id") or manifest_path.parent.name).strip()
            if not app_id:
                continue
            target = apps_dir / app_id
            target.mkdir(parents=True, exist_ok=True)
            try:
                shutil.copy2(manifest_path, target / "ec-package.json")
            except Exception:
                continue
            for key in ("icon", "shortcut_icon"):
                rel = manifest.get(key)
                if not isinstance(rel, str) or not rel:
                    continue
                src = manifest_path.parent / rel
                if src.is_file():
                    try:
                        shutil.copy2(src, target / rel)
                    except Exception:
                        pass
            seeded.append(app_id)
        return seeded

    def restore_env(self) -> bool:
        ok = True
        if ENV_DIR.exists():
            removed = False
            for _ in range(12):
                try:
                    shutil.rmtree(ENV_DIR)
                    removed = True
                    break
                except Exception:
                    time.sleep(0.4)
            if not removed:
                ok = False
                self.log_event("env_remove_failed", path=str(ENV_DIR))
        if self.backup_env and self.backup_env.exists():
            try:
                if ENV_DIR.exists():
                    ok = False
                    self.log_event(
                        "env_restore_failed",
                        reason="testing-env 仍被占用，无法还原备份",
                        backup=str(self.backup_env),
                    )
                else:
                    os.replace(self.backup_env, ENV_DIR)
                    self.log_event("env_backup_restored", path=str(ENV_DIR))
            except Exception as exc:
                ok = False
                self.log_event("env_restore_failed", error=str(exc), backup=str(self.backup_env))
        self.log_event("env_restored", ok=ok, backup_restored=bool(self.backup_env and not self.backup_env.exists()))
        return ok

    # ---------- 进程与状态 ----------
    def record_pid(self, pid):
        try:
            pid = int(pid)
        except Exception:
            return
        if pid <= 0 or pid == os.getpid():
            return
        self.tracked_pids.add(pid)
        try:
            with open(PID_FILE, "a", encoding="utf-8") as fh:
                fh.write(f"{pid}\n")
        except Exception:
            pass

    def read_runtime(self, name: str):
        path = RUNTIME_DIR / f"{name}.json"
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
        return None

    def http_json(self, url: str, headers=None, timeout=2.0):
        req = urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def launcher_health(self, port) -> bool:
        try:
            data = self.http_json(
                f"http://127.0.0.1:{int(port)}/health",
                headers={"X-EasyClass-Harness": "1"},
                timeout=1.2,
            )
            return bool(data.get("ok") or data.get("status") == "ok")
        except Exception:
            return False

    def webview_windows_snapshot(self):
        if self.ipc is None:
            return None
        info = self.read_runtime("webview")
        if not info or not pid_alive(info.get("pid")):
            return []
        try:
            stats = self.ipc.hello_call(
                int(info["port"]),
                {"role": "admin", "token": str(info.get("admin_token") or "")},
                "stats",
                {},
                timeout=0.8,
            )
            windows = []
            for item in (stats or {}).get("windows") or []:
                windows.append(
                    {
                        "tool_id": str(item.get("tool_id") or ""),
                        "window_id": str(item.get("window_id") or ""),
                        "url": str(item.get("url") or ""),
                    }
                )
            windows.sort(key=lambda w: (w["tool_id"], w["window_id"]))
            return windows
        except Exception:
            return None

    def services_snapshot(self):
        result = {}
        for name in ("launcher", "easycore", "webview", "widgets"):
            info = self.read_runtime(name)
            if not info:
                result[name] = {"up": False}
                continue
            result[name] = {
                "up": pid_alive(info.get("pid")),
                "pid": info.get("pid"),
                "port": info.get("port"),
            }
        return result

    def installed_apps_snapshot(self):
        apps_dir = ENV_DIR / "apps"
        result = {}
        if not apps_dir.is_dir():
            return result
        try:
            for folder in sorted(apps_dir.iterdir(), key=lambda p: p.name.lower()):
                if not folder.is_dir() or folder.name.startswith("."):
                    continue
                manifest_path = folder / "ec-package.json"
                manifest = {}
                try:
                    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                except Exception:
                    manifest = {}
                result[folder.name] = {
                    "id": manifest.get("id") or folder.name,
                    "name": manifest.get("name") or folder.name,
                    "version": manifest.get("version") or "",
                }
        except Exception:
            pass
        return result

    def poll_state(self, force=False):
        services = self.services_snapshot()
        if force or services != self._last_services:
            self._last_services = services
            self.log_event("services_changed", services=services)

        windows = self.webview_windows_snapshot()
        if windows is not None and (force or windows != self._last_windows):
            self._last_windows = windows
            self.log_event("windows_changed", windows=windows)

        apps = self.installed_apps_snapshot()
        if force or apps != self._last_apps:
            self._last_apps = apps
            self.log_event("installed_apps_changed", apps=apps)

        alive = bool(self.launcher_proc and self.launcher_proc.poll() is None)
        if force or alive != self._last_launcher_alive:
            self._last_launcher_alive = alive
            self.log_event(
                "launcher_process_changed",
                alive=alive,
                pid=self.launcher_proc.pid if self.launcher_proc else None,
                returncode=self.launcher_proc.poll() if self.launcher_proc else None,
            )

    # ---------- 启动客户端 ----------
    def start_client(self) -> bool:
        entry = REPO_ROOT / "packaging" / "entries" / "EasyClassLauncher.py"
        if not entry.is_file():
            self.log_event("client_start_failed", error=f"入口不存在: {entry}")
            return False
        cmd = [sys.executable, str(entry)]
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(
                subprocess, "CREATE_NO_WINDOW", 0
            )
        stdio_path = STDIO_DIR / "EasyClassLauncher.stdio.log"
        self.log_event(
            "client_starting",
            cmd=cmd,
            cwd=str(REPO_ROOT),
            stdio_log=str(stdio_path),
            source_root=str(REPO_ROOT),
            install_dir=str(ENV_DIR),
            data_dir=str(DATA_DIR),
            cloud_bases=self.cloud_bases,
        )
        try:
            stdio_fh = open(stdio_path, "a", encoding="utf-8", errors="replace")
        except Exception:
            stdio_fh = None
        try:
            self.launcher_proc = subprocess.Popen(
                cmd,
                cwd=str(REPO_ROOT),
                env=self.env,
                stdin=subprocess.DEVNULL,
                stdout=stdio_fh or subprocess.DEVNULL,
                stderr=subprocess.STDOUT if stdio_fh else subprocess.DEVNULL,
                creationflags=creationflags,
                close_fds=True,
            )
        except Exception as exc:
            self.log_event("client_spawn_failed", error=str(exc))
            return False
        finally:
            if stdio_fh is not None:
                try:
                    stdio_fh.close()
                except Exception:
                    pass
        self.record_pid(self.launcher_proc.pid)
        self.log_event("client_spawned", pid=self.launcher_proc.pid)

        deadline = time.time() + 120.0
        launcher_ready = False
        while time.time() < deadline:
            if self.stop_event:
                self.log_event("client_start_cancelled")
                return False
            if self.launcher_proc.poll() is not None:
                self.log_event(
                    "client_exited_during_start",
                    returncode=self.launcher_proc.returncode,
                )
                return False
            info = self.read_runtime("launcher")
            http_port = (info or {}).get("http_port") or (info or {}).get("port")
            if info and http_port and self.launcher_health(http_port):
                launcher_ready = True
                self.log_event(
                    "launcher_ready",
                    pid=info.get("pid"),
                    ipc_port=info.get("port"),
                    http_port=http_port,
                )
                break
            time.sleep(0.25)

        if not launcher_ready:
            self.log_event("launcher_ready_timeout")
            return False

        # 等待主窗口创建完成（如 webview 启动较慢则继续等待一段时间）
        window_deadline = time.time() + 60.0
        while time.time() < window_deadline:
            if self.stop_event:
                return False
            if self.launcher_proc.poll() is not None:
                self.log_event("client_exited_before_window", returncode=self.launcher_proc.returncode)
                return False
            windows = self.webview_windows_snapshot()
            if windows:
                self.log_event("main_window_ready", windows=windows)
                break
            time.sleep(0.3)
        else:
            self.log_event("main_window_ready_timeout")

        self.poll_state(force=True)
        return True

    # ---------- 清理 ----------
    def collect_tool_pids(self):
        pids = []
        info = self.read_runtime("easycore")
        if not info or not info.get("port"):
            return pids
        try:
            data = self.http_json(
                f"http://127.0.0.1:{int(info['port'])}/api/tools",
                headers={"X-EasyClass-Harness": "1"},
                timeout=1.5,
            )
            for tool in data.get("tools") or []:
                try:
                    pid = int(tool.get("pid") or 0)
                except Exception:
                    pid = 0
                if pid > 0:
                    pids.append(pid)
        except Exception:
            pass
        return pids

    def kill_pid(self, pid):
        try:
            pid = int(pid)
        except Exception:
            return
        if pid <= 0 or pid == os.getpid():
            return
        if not pid_alive(pid):
            return
        self.log_event("process_kill", pid=pid)
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=15,
                )
            else:
                os.kill(pid, signal.SIGTERM)
        except Exception as exc:
            self.log_event("process_kill_failed", pid=pid, error=str(exc))

    def collect_all_pids(self):
        pids = set(self.tracked_pids)
        if self.launcher_proc:
            pids.add(int(self.launcher_proc.pid))
        try:
            if PID_FILE.exists():
                for line in PID_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
                    try:
                        pid = int(line.strip())
                        if pid > 0:
                            pids.add(pid)
                    except Exception:
                        pass
        except Exception:
            pass
        for name in ("launcher", "easycore", "webview", "widgets"):
            info = self.read_runtime(name)
            if info and info.get("pid"):
                try:
                    pids.add(int(info["pid"]))
                except Exception:
                    pass
        pids.discard(os.getpid())
        return pids

    def write_env_layout(self):
        try:
            lines = []
            if ENV_DIR.exists():
                for item in sorted(ENV_DIR.iterdir(), key=lambda p: p.name.lower()):
                    lines.append(item.name + ("/" if item.is_dir() else ""))
                apps_dir = ENV_DIR / "apps"
                if apps_dir.is_dir():
                    for app_dir in sorted(apps_dir.iterdir(), key=lambda p: p.name.lower()):
                        if not app_dir.is_dir():
                            continue
                        lines.append(f"apps/{app_dir.name}/")
                        for sub in sorted(app_dir.rglob("*"), key=lambda p: str(p).lower()):
                            try:
                                rel = sub.relative_to(ENV_DIR)
                            except Exception:
                                continue
                            if len(lines) > 2000:
                                lines.append("... (truncated)")
                                break
                            lines.append(str(rel).replace("\\", "/") + ("/" if sub.is_dir() else ""))
            (LOG_DIR / "testing-env-layout.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            pass

    def kill_remaining(self):
        # 先杀掉 launcher（避免它重新拉起服务），再清理其他残留进程
        pids = self.collect_all_pids()
        launcher_info = self.read_runtime("launcher")
        launcher_pid = int(launcher_info.get("pid") or 0) if launcher_info else 0
        if self.launcher_proc:
            launcher_pid = int(self.launcher_proc.pid) if self.launcher_proc.poll() is None else launcher_pid
        ordered = []
        if launcher_pid and launcher_pid in pids:
            ordered.append(launcher_pid)
            pids.discard(launcher_pid)
        ordered.extend(sorted(pids))
        for pid in ordered:
            if pid_alive(pid):
                self.kill_pid(pid)
        time.sleep(0.8)
        # 二次清理可能残留的子进程
        for pid in sorted(self.collect_all_pids()):
            if pid_alive(pid):
                self.kill_pid(pid)

    def cleanup(self):
        if self._cleaned:
            return
        self._cleaned = True
        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, signal.SIG_IGN)
                except Exception:
                    pass

        self.log_event("cleanup_start", signal=self.stop_signal)
        self.console("\n正在结束测试进程并收集日志…")
        try:
            self.sync_component_logs()
        except Exception:
            pass

        # 先收集当前工具进程（如 Randamer）PID
        for pid in self.collect_tool_pids():
            self.record_pid(pid)

        launcher_info = self.read_runtime("launcher")
        if launcher_info and launcher_info.get("pid") and pid_alive(launcher_info["pid"]):
            try:
                if self.ipc is not None and launcher_info.get("port"):
                    self.ipc.rpc_call(int(launcher_info["port"]), "shutdown", {}, timeout=5.0)
                    self.log_event("launcher_shutdown_requested", pid=launcher_info.get("pid"))
                    deadline = time.time() + 6.0
                    while time.time() < deadline and pid_alive(launcher_info["pid"]):
                        time.sleep(0.2)
                else:
                    self.kill_pid(launcher_info["pid"])
            except Exception as exc:
                self.log_event("launcher_shutdown_failed", error=str(exc))
                self.kill_pid(launcher_info["pid"])

        self.kill_remaining()
        time.sleep(1.0)
        try:
            self.sync_component_logs()
        except Exception:
            pass
        self.write_env_layout()

        human_actions = 0
        try:
            if HUMAN_ACTION_LOG.exists():
                human_actions = sum(1 for _ in HUMAN_ACTION_LOG.open("r", encoding="utf-8", errors="replace"))
        except Exception:
            pass

        summary = {
            "run_id": RUN_ID,
            "started_at": datetime.fromtimestamp(self.started_at).astimezone().isoformat(timespec="seconds"),
            "stopped_at": now_iso(),
            "duration_seconds": round(time.time() - self.started_at, 1),
            "source_root": str(REPO_ROOT),
            "install_dir": str(ENV_DIR),
            "data_dir": str(DATA_DIR),
            "logs_dir": str(LOG_DIR),
            "cloud_bases": self.cloud_bases,
            "launcher_pid": self.launcher_proc.pid if self.launcher_proc else None,
            "human_actions_count": human_actions,
            "component_logs": sorted(
                p.name for p in COMPONENT_LOG_DIR.glob("*") if p.is_file()
            ) if COMPONENT_LOG_DIR.is_dir() else [],
            "stdio_logs": sorted(p.name for p in STDIO_DIR.glob("*") if p.is_file()) if STDIO_DIR.is_dir() else [],
            "human_actions_log": str(HUMAN_ACTION_LOG),
            "harness_log": str(HARNESS_LOG),
        }
        try:
            SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass

        restored = self.restore_env()
        summary["env_restored"] = restored
        try:
            SUMMARY_PATH.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
        self.log_event("cleanup_finished", env_restored=restored, human_actions=human_actions)

        self.console("测试结束")
        self.console(f"  日志目录：{LOG_DIR}")
        self.console(f"  人工操作日志：{HUMAN_ACTION_LOG}")
        self.console(f"  环境还原：{'成功' if restored else '未完全还原，请检查'}")

    # ---------- 主流程 ----------
    def on_signal(self, signum, _frame):
        self.stop_signal = signum
        self.stop_event = True

    def run(self) -> int:
        self.env = self.build_env()
        os.environ.update(self.env)
        sys.path.insert(0, str(SRC_DIR))
        from easyclass_sdk import ipc, paths

        self.ipc = ipc
        self.paths = paths
        self.cloud_bases = paths.cloud_bases()

        self.prepare_env()
        self.log_event(
            "test_started",
            run_id=RUN_ID,
            python=sys.executable,
            repo_root=str(REPO_ROOT),
            cloud_bases=self.cloud_bases,
        )
        for bad in self.cloud_bases:
            if "127.0.0.1" in bad or "localhost" in bad:
                self.log_event("cloud_base_warning", message="检测到本地云端地址，可能不是真实云端", base=bad)

        for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    signal.signal(sig, self.on_signal)
                except Exception:
                    pass

        self.console("=" * 64)
        self.console("EasyClassDesktop 人工测试（源码直跑 · 真实云端 EasyCore）")
        self.console(f"模拟安装目录：{ENV_DIR}")
        self.console(f"真实云端地址：{', '.join(self.cloud_bases)}")
        self.console(f"测试日志目录：{LOG_DIR}")
        self.console("=" * 64)
        try:
            ok = self.start_client()
        except KeyboardInterrupt:
            ok = False
        except Exception as exc:
            self.log_event("client_start_exception", error=f"{type(exc).__name__}: {exc}")
            ok = False

        if not ok:
            if self.stop_event:
                self.console("启动已取消。")
            else:
                self.console("测试客户端启动失败，请查看日志：")
                self.console(f"  {STDIO_DIR / 'EasyClassLauncher.stdio.log'}")
                self.console(f"  {LOG_DIR / 'harness.log'}")
            try:
                self.cleanup()
            except Exception:
                pass
            return 1

        self.console("测试客户端已启动（源码直跑）。")
        self.console("请在打开的客户端窗口中完成人工测试；测试完成后回到此终端按 Ctrl+C 结束并自动还原。")
        self.console(f"人工操作实时日志：{HUMAN_ACTION_LOG}")
        self.console("")
        try:
            while not self.stop_event:
                try:
                    self.poll_state()
                except Exception as exc:
                    self.log_event("poll_error", error=str(exc))
                now = time.time()
                if now - self._last_sync >= 2.0:
                    self.sync_component_logs()
                    self._last_sync = now
                # 每 0.5s 轮询一次，同时保持对 Ctrl+C 的响应
                for _ in range(5):
                    if self.stop_event:
                        break
                    time.sleep(0.1)
        except KeyboardInterrupt:
            self.stop_signal = self.stop_signal or 2
        finally:
            self.cleanup()
        return 0


def main() -> int:
    reconfigure_stdio()
    harness = HumanTest()
    return harness.run()


if __name__ == "__main__":
    raise SystemExit(main())
