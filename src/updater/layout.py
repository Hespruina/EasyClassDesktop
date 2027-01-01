"""安装目录布局安全：检测危险安装位置，并把 EasyClass 内容迁移进独立子目录。

背景：旧版安装器只依赖 Inno Setup 的 ``AppendDefaultDirName`` 默认行为，
该行为只在「浏览…」按钮选目录时追加深层子目录；用户在路径框里手输目录
（或命令行 ``/DIR=`` 指定）时不会追加。部分用户因此把 EasyClass 直接装进
了磁盘根目录（如 ``D:\\``）或与其它项目共用的目录（如 ``D:\\Tools``）。
旧版卸载脚本 ``[UninstallDelete]`` 会递归清空整个 ``{app}``，从而误删用户
自己的文件。

本模块由安装器在释放新文件之前调用（``EasyClassUpdater.exe layout``）：

- :func:`inspect_layout` 只读检测：安装目录位于盘符根目录、末级目录名不是
  ``EasyClassDesktop``，或存在**任何不属于 EasyClass 的条目**（卸载会整目录
  删除 ``{app}``，用户放进来的文件同样会被连带删掉）即判定有风险；
- :func:`repair_layout` 把属于 EasyClass 的内容复制到
  ``<安装目录>\\EasyClassDesktop`` 子目录，随后同步更新快捷方式指向、
  开机自启动与卸载登记，最后清理原位置的自有内容；
- 退出码通知安装器：``EXIT_LAYOUT_REPAIRED`` 时安装器把 ``{app}`` 切到
  ``<原安装目录>\\EasyClassDesktop``，本次更新及后续更新都落入子目录。

迁移只触碰 EasyClass 自有条目（见 :data:`OWNED_DIRS` / :data:`OWNED_FILES`），
用户自己的文件与目录原样保留在原位置。
"""
import base64
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import (EXIT_ERROR, EXIT_LAYOUT_CANCELLED, EXIT_LAYOUT_REPAIRED,
               EXIT_LAYOUT_UNSAFE, EXIT_OK)

log = logging.getLogger('updater.layout')

#: 迁移目标子目录名（与安装器 ``DefaultDirName`` 的末级目录名保持一致）
DEFAULT_SUBDIR = 'EasyClassDesktop'

#: 安装目录下属于 EasyClass 的顶层目录（小写比较）
OWNED_DIRS = frozenset({
    'easyclasslauncher',
    'easycore',
    'easyclasswebview',
    'easyclasswidgets',
    'easyclasspackagemanager',
    'apps',
})
#: 安装目录下属于 EasyClass 的顶层文件（小写比较）
OWNED_FILES = frozenset({'license'})
#: Inno Setup 生成的卸载器文件前缀（unins000.exe / .dat / .msg）
OWNED_FILE_PREFIXES = ('unins',)
#: Windows 自己生成、可随时重建的系统文件：不算用户数据，不触发风险
IGNORED_SYSTEM_FILES = frozenset({'desktop.ini', 'thumbs.db'})

#: 与 installer.iss 的 AppId / 自启动登记保持一致的注册表位置
APP_ID = '{8E4B6F2A-5C3D-4A1E-9F60-7B2C1D9E4A55}'
UNINSTALL_KEY = ('Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\'
                 + APP_ID + '_is1')
AUTOSTART_KEY = 'Software\\Microsoft\\Windows\\CurrentVersion\\Run'
AUTOSTART_NAME = 'EasyClassDesktop'

#: 路径之后允许出现的分隔符（例如快捷方式参数、图标索引 ",0"）
_PATH_BOUNDARY = '"\', ;\t\r\n'


# ---------------------------------------------------------------------------
# 检测
# ---------------------------------------------------------------------------

def is_drive_root(path) -> bool:
    """是否为盘符根目录（如 ``D:\\``）。"""
    try:
        p = Path(path)
        return p.parent == p
    except Exception:
        return False


def inspect_layout(install_dir) -> list:
    """返回安装目录的风险原因列表；空列表表示布局安全。"""
    root = Path(install_dir)
    reasons = []
    try:
        if not root.is_dir():
            return reasons
    except OSError:
        return reasons

    if is_drive_root(root):
        reasons.append('安装目录位于磁盘根目录：%s' % root)
    elif root.name.lower() != DEFAULT_SUBDIR.lower():
        # 末级不是独立子目录 EasyClassDesktop：即使是空目录（如 D:\Tools），
        # 卸载时 [UninstallDelete] 会整目录删除，用户后放入的文件会被连带误删
        reasons.append('安装目录末级不是独立子目录 %s：%s' % (DEFAULT_SUBDIR, root))

    foreign = []
    try:
        entries = list(root.iterdir())
    except OSError:
        entries = []
    for child in entries:
        name = child.name.lower()
        if name in IGNORED_SYSTEM_FILES:
            continue
        try:
            is_dir = child.is_dir()
        except OSError:
            continue
        if is_dir and name in OWNED_DIRS:
            continue
        if not is_dir and _is_owned_name(child.name):
            continue
        foreign.append(child.name)
    if foreign:
        listed = '、'.join(foreign[:5])
        if len(foreign) > 5:
            listed += ' 等 %d 个' % len(foreign)
        reasons.append('安装目录下存在不属于 EasyClass 的文件或文件夹：%s' % listed)
    return reasons


# ---------------------------------------------------------------------------
# 路径改写（供快捷方式与注册表共用，纯函数便于测试）
# ---------------------------------------------------------------------------

def _is_owned_name(name: str) -> bool:
    low = (name or '').lower()
    return (low in OWNED_DIRS or low in OWNED_FILES
            or low.startswith(OWNED_FILE_PREFIXES))


def rewrite_text(text: str, old_root, new_root) -> str:
    """把 text 中指向 old_root 下 EasyClass 自有条目的路径改写为 new_root。

    仅改写两类路径，避免误改用户其它项目的路径：

    - 等于 old_root 本身（如快捷方式工作目录、卸载登记 InstallLocation）；
    - old_root 之后的首个路径分量属于 EasyClass 自有条目（apps\\...、
      EasyClassLauncher\\...、unins000.exe 等）。

    返回值与输入相同表示没有可替换内容。
    """
    if not text:
        return text
    old_s = str(old_root).replace('/', '\\').rstrip('\\')
    if not old_s:
        return text
    new_s = str(new_root).replace('/', '\\').rstrip('\\')

    low_text = text.lower()
    low_old = old_s.lower()
    out = []
    i = 0
    n = len(text)
    while True:
        idx = low_text.find(low_old, i)
        if idx < 0:
            out.append(text[i:])
            break
        after = idx + len(old_s)
        nxt = text[after] if after < n else ''
        matched = False
        if nxt in ('\\', '/'):
            tail = text[after:].replace('/', '\\').lstrip('\\')
            first = tail.split('\\', 1)[0]
            if not first or _is_owned_name(first):
                matched = True
        elif nxt == '' or nxt in _PATH_BOUNDARY:
            matched = True
        if matched:
            out.append(text[i:idx])
            out.append(new_s)
        else:
            out.append(text[i:after])
        i = after
    return ''.join(out)


# ---------------------------------------------------------------------------
# 修复：复制到子目录 + 更新系统指向
# ---------------------------------------------------------------------------

def choose_target(root) -> Path:
    """目标子目录：``<安装目录>\\EasyClassDesktop``（与安装器通知约定一致）。"""
    return Path(root) / DEFAULT_SUBDIR


def _owned_children(root: Path):
    dirs, files = [], []
    try:
        children = list(root.iterdir())
    except OSError:
        return dirs, files
    for child in children:
        low = child.name.lower()
        try:
            # 符号链接目录也纳入（否则该部分会滞留在旧位置）；复制时按链接指向的内容搬运
            if child.is_dir() and low in OWNED_DIRS:
                dirs.append(child)
            elif child.is_file() and (low in OWNED_FILES
                                      or low.startswith(OWNED_FILE_PREFIXES)):
                files.append(child)
        except OSError:
            continue
    return dirs, files


def _copy_owned(root: Path, target: Path):
    """复制自有内容到 target，返回原位置条目列表。

    - target 不存在 / 是空目录：新建后复制，中途失败回滚删除本次新建的 target；
    - target 已存在且只含 EasyClass 自有条目：视为上次迁移被中断的残留，逐项
      合并覆盖后续传（幂等，可重试）；失败时保留目标便于再次续传；
    - target 含非自有条目或无法访问：拒绝并抛错。

    任何情况下原位置内容都不会被本函数删除或改动。
    """
    dirs, files = _owned_children(root)
    sources = dirs + files
    if not sources:
        raise RuntimeError('未在 %s 中找到 EasyClass 安装内容' % root)
    existed = target.exists()
    if existed:
        try:
            children = list(target.iterdir())
        except OSError as exc:
            raise RuntimeError('无法访问目标子目录 %s：%s' % (target, exc)) from exc
        foreign = [child.name for child in children if not _is_owned_name(child.name)]
        if foreign:
            raise RuntimeError('目标子目录已存在非 EasyClass 内容：%s（%s）'
                               % (target, '、'.join(foreign[:5])))
        if not children:
            target.rmdir()  # 空目录：删掉后按新建处理
            existed = False
    if not target.exists():
        target.mkdir(parents=False, exist_ok=False)
    try:
        for src in sources:
            dst = target / src.name
            if src.is_dir():
                shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
    except Exception:
        if not existed:
            shutil.rmtree(target, ignore_errors=True)
        raise
    return sources


def _remove_owned_sources(sources):
    warnings = []
    for src in sources:
        try:
            if src.is_symlink():
                src.unlink()  # 只移除链接本身，链接目标的数据不动
            elif src.is_dir():
                shutil.rmtree(src)
            else:
                src.unlink()
        except OSError as exc:
            warnings.append('清理旧位置失败：%s（%s）' % (src, exc))
    return warnings


def plan_shortcut_updates(records, old_root, new_root) -> list:
    """给定快捷方式属性记录，返回需要更新的条目（纯函数）。"""
    plans = []
    for rec in records or []:
        if not isinstance(rec, dict):
            continue
        path = rec.get('path')
        if not path:
            continue
        changed = {}
        for field in ('target', 'args', 'workdir', 'icon'):
            val = rec.get(field) or ''
            if not val:
                continue
            new_val = rewrite_text(val, old_root, new_root)
            if new_val != val:
                changed[field] = new_val
        if changed:
            plan = {'path': path}
            plan.update(changed)
            plans.append(plan)
    return plans


def _run_powershell(script: str) -> str:
    encoded = base64.b64encode(script.encode('utf-16le')).decode('ascii')
    proc = subprocess.run(
        ['powershell', '-NoProfile', '-NonInteractive',
         '-ExecutionPolicy', 'Bypass', '-EncodedCommand', encoded],
        capture_output=True, timeout=120,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
    )
    out = proc.stdout.decode('utf-8', errors='replace').strip()
    err = proc.stderr.decode('utf-8', errors='replace').strip()
    if proc.returncode != 0:
        raise RuntimeError(err or out or ('powershell exit %d' % proc.returncode))
    return out


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


_ENUM_LNK_SCRIPT = r'''
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'SilentlyContinue'
$ws = New-Object -ComObject WScript.Shell
$dirs = @()
foreach ($n in @('Desktop', 'Programs', 'CommonDesktopDirectory', 'CommonPrograms')) {
  $p = [Environment]::GetFolderPath($n)
  if ($p -and (Test-Path -LiteralPath $p)) { $dirs += $p }
}
$appdata = [Environment]::GetFolderPath('ApplicationData')
if ($appdata) {
  $pinned = Join-Path $appdata 'Microsoft\Internet Explorer\Quick Launch\User Pinned'
  if (Test-Path -LiteralPath $pinned) { $dirs += $pinned }
}
$out = @()
foreach ($d in ($dirs | Select-Object -Unique)) {
  Get-ChildItem -LiteralPath $d -Filter '*.lnk' -Recurse -File -Force -ErrorAction SilentlyContinue | ForEach-Object {
    try {
      $l = $ws.CreateShortcut($_.FullName)
      $out += [pscustomobject]@{
        path = $_.FullName
        target = $l.TargetPath
        args = $l.Arguments
        workdir = $l.WorkingDirectory
        icon = $l.IconLocation
      }
    } catch {}
  }
}
if ($out.Count -eq 0) { '[]' } else { ConvertTo-Json -InputObject @($out) -Compress -Depth 4 }
'''


def list_shortcuts() -> list:
    """枚举桌面 / 开始菜单 / 固定到任务栏与开始屏幕的快捷方式属性。"""
    raw = _run_powershell(_ENUM_LNK_SCRIPT)
    if not raw:
        return []
    data = json.loads(raw)
    if isinstance(data, dict):
        data = [data]
    return [item for item in data if isinstance(item, dict) and item.get('path')]


def _apply_shortcut_updates(plans):
    if not plans:
        return
    fd, payload = tempfile.mkstemp(prefix='ec_lnk_', suffix='.json')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            json.dump(plans, fh, ensure_ascii=False)
        script = '\n'.join([
            "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
            "$ErrorActionPreference = 'Stop'",
            "$items = Get-Content -LiteralPath %s -Raw -Encoding UTF8 | ConvertFrom-Json" % _ps_quote(payload),
            "$ws = New-Object -ComObject WScript.Shell",
            "foreach ($item in @($items)) {",
            "  $l = $ws.CreateShortcut($item.path)",
            "  if ($item.PSObject.Properties['target'] -and $item.target) { $l.TargetPath = $item.target }",
            "  if ($item.PSObject.Properties['args'] -and $item.args) { $l.Arguments = $item.args }",
            "  if ($item.PSObject.Properties['workdir'] -and $item.workdir) { $l.WorkingDirectory = $item.workdir }",
            "  if ($item.PSObject.Properties['icon'] -and $item.icon) { $l.IconLocation = $item.icon }",
            "  $l.Save()",
            "}",
        ])
        _run_powershell(script)
    finally:
        try:
            os.unlink(payload)
        except OSError:
            pass


def update_shortcuts(old_root, new_root):
    """更新所有指向旧安装目录自有内容的 .lnk；返回 (已更新路径, 警告)。"""
    try:
        records = list_shortcuts()
    except Exception as exc:  # noqa: BLE001
        return [], ['枚举快捷方式失败：%s' % exc]
    plans = plan_shortcut_updates(records, old_root, new_root)
    if not plans:
        return [], []
    updated = [item['path'] for item in plans]
    try:
        _apply_shortcut_updates(plans)
    except Exception as exc:  # noqa: BLE001
        return [], ['更新快捷方式失败：%s（%s）' % (', '.join(updated), exc)]
    return updated, []


def _registry_view_flags():
    import winreg
    flags = [0]
    for name in ('KEY_WOW64_64KEY', 'KEY_WOW64_32KEY'):
        val = getattr(winreg, name, 0)
        if val and val not in flags:
            flags.append(val)
    return flags


def _enum_registry_values(key):
    out = []
    idx = 0
    import winreg
    while True:
        try:
            out.append(winreg.EnumValue(key, idx))
        except OSError:
            break
        idx += 1
    return out


def update_registry(old_root, new_root, dry_run: bool = False):
    """更新开机自启动与卸载登记中的旧路径；返回 (已更新项描述, 警告)。"""
    updates, warnings = [], []
    if sys.platform != 'win32':
        return updates, warnings
    try:
        import winreg
    except ImportError:
        return updates, warnings

    flags = _registry_view_flags()
    hives = (('HKCU', winreg.HKEY_CURRENT_USER),
             ('HKLM', winreg.HKEY_LOCAL_MACHINE))

    # ---- 开机自启动 ----
    for hive_name, hive in hives:
        for flag in flags:
            try:
                with winreg.OpenKey(hive, AUTOSTART_KEY, 0,
                                    winreg.KEY_READ | flag) as key:
                    value, vtype = winreg.QueryValueEx(key, AUTOSTART_NAME)
            except OSError:
                continue
            if not isinstance(value, str):
                continue
            new_value = rewrite_text(value, old_root, new_root)
            if new_value == value:
                continue
            label = '%s\\Run\\%s' % (hive_name, AUTOSTART_NAME)
            updates.append(label)
            if dry_run:
                continue
            try:
                with winreg.OpenKey(hive, AUTOSTART_KEY, 0,
                                    winreg.KEY_SET_VALUE | flag) as key:
                    winreg.SetValueEx(key, AUTOSTART_NAME, 0,
                                      vtype or winreg.REG_SZ, new_value)
            except OSError as exc:
                warnings.append('更新开机自启动失败（%s）：%s' % (hive_name, exc))

    # ---- 卸载登记（Inno Setup 的 {AppId}_is1 项） ----
    allowed_types = (winreg.REG_SZ, winreg.REG_EXPAND_SZ)
    for hive_name, hive in hives:
        for flag in flags:
            try:
                with winreg.OpenKey(hive, UNINSTALL_KEY, 0,
                                    winreg.KEY_READ | flag) as key:
                    values = _enum_registry_values(key)
            except OSError:
                continue
            for name, value, vtype in values:
                if not isinstance(value, str) or vtype not in allowed_types:
                    continue
                new_value = rewrite_text(value, old_root, new_root)
                if new_value == value:
                    continue
                label = '%s\\Uninstall\\%s\\%s' % (hive_name, APP_ID, name)
                updates.append(label)
                if dry_run:
                    continue
                try:
                    with winreg.OpenKey(hive, UNINSTALL_KEY, 0,
                                        winreg.KEY_SET_VALUE | flag) as key:
                        winreg.SetValueEx(key, name, 0, vtype, new_value)
                except OSError as exc:
                    warnings.append('更新卸载登记 %s 失败：%s' % (name, exc))
    return updates, warnings


# ---------------------------------------------------------------------------
# 交互询问与修复主流程
# ---------------------------------------------------------------------------

def _default_prompt(root, target, reasons) -> str:
    lines = [
        '检测到 EasyClass 当前安装目录存在安全风险：',
        '',
    ]
    lines += ['  - %s' % item for item in reasons]
    lines += [
        '',
        '在该目录安装/更新后，卸载时会误删不属于 EasyClass 的文件。',
        '建议立即修复：将 EasyClass 迁移到独立子目录',
        '  %s' % target,
        '',
        '「是」立即修复并继续安装/更新（推荐）',
        '「否」暂不修复，终止本次安装/更新（需先手动迁移到独立子目录）',
        '「取消」退出安装/更新',
    ]
    # MB_YESNOCANCEL | MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST
    flags = 0x00000003 | 0x00000030 | 0x00010000 | 0x00040000
    try:
        import ctypes
        rc = ctypes.windll.user32.MessageBoxW(
            None, '\n'.join(lines), 'EasyClass 安装目录安全警告', flags)
    except Exception:  # noqa: BLE001
        log.exception('无法弹出修复确认对话框，按取消处理')
        return 'cancel'
    if rc == 6:   # IDYES
        return 'yes'
    if rc == 7:   # IDNO
        return 'no'
    return 'cancel'


def repair_layout(install_dir, target=None, *, kill=True,
                  update_links=True, update_reg=True):
    """把 EasyClass 自有内容复制到子目录并同步系统指向。

    返回 ``{'install_dir', 'moved', 'updated', 'warnings'}``；
    复制失败时抛出异常且目标子目录已回滚，原位置内容未被删除。
    """
    root = Path(install_dir)
    target = Path(target) if target is not None else choose_target(root)
    if kill:
        from .workflow import kill_processes
        kill_processes()

    sources = _copy_owned(root, target)
    updates, warnings = [], []
    if update_links:
        u, w = update_shortcuts(root, target)
        updates += u
        warnings += w
    if update_reg:
        u, w = update_registry(root, target)
        updates += u
        warnings += w
    warnings += _remove_owned_sources(sources)
    return {
        'install_dir': str(target),
        'moved': [src.name for src in sources],
        'updated': updates,
        'warnings': warnings,
    }


def run_layout(install_dir, *, interactive=True, ask=None) -> int:
    """layout 模式入口：返回安装器约定的退出码。"""
    root = Path(install_dir)
    try:
        if not root.is_dir():
            return EXIT_OK          # 首次安装（目标尚不存在）：无风险
        reasons = inspect_layout(root)
        if not reasons:
            return EXIT_OK
        for reason in reasons:
            log.warning('安装目录风险：%s', reason)
        target = choose_target(root)
        if interactive:
            asker = ask or _default_prompt
            choice = asker(root, target, reasons)
            if choice == 'cancel':
                log.warning('用户取消：安装目录存在风险且未修复')
                return EXIT_LAYOUT_CANCELLED
            if choice == 'no':
                log.warning('用户选择暂不修复，安装目录风险未消除，终止安装')
                return EXIT_LAYOUT_UNSAFE
        try:
            result = repair_layout(root, target=target)
        except Exception:  # noqa: BLE001
            log.exception('安装目录迁移失败（原位置内容未被删除）')
            return EXIT_ERROR
        for item in result.get('warnings') or []:
            log.warning('迁移警告：%s', item)
        log.info('安装目录已迁移：%s -> %s（已更新 %d 项系统指向）',
                 root, target, len(result.get('updated') or []))
        return EXIT_LAYOUT_REPAIRED
    except Exception:  # noqa: BLE001
        log.exception('安装目录布局检查异常')
        return EXIT_ERROR
