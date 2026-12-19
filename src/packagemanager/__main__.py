"""EasyClassPackageManager 入口。

用法：
  EasyClassPackageManager install --package-id Randamer --catalog-url <url> --install-root <dir>
  EasyClassPackageManager uninstall --package-id Randamer --install-root <dir>
"""
import argparse
import sys
import traceback
from pathlib import Path

from easyclass_sdk import cloud, paths
from packagemanager import installer


def _reconfigure_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass


def main(argv=None) -> int:
    _reconfigure_stdout()
    parser = argparse.ArgumentParser(prog="EasyClassPackageManager")
    sub = parser.add_subparsers(dest="command")

    p_install = sub.add_parser("install")
    p_install.add_argument("--package-id", required=True)
    p_install.add_argument("--catalog-url", default="")
    p_install.add_argument("--install-root", default="")
    p_install.add_argument("--zip-file", default="")

    p_test = sub.add_parser("test-sources")
    p_test.add_argument("--package-id", required=True)
    p_test.add_argument("--catalog-url", default="")

    p_uninstall = sub.add_parser("uninstall")
    p_uninstall.add_argument("--package-id", required=True)
    p_uninstall.add_argument("--install-root", default="")

    args = parser.parse_args(argv)
    if not args.command:
        parser.print_help()
        return 2

    install_root = paths.apps_dir() if not getattr(args, "install_root", "") else Path(args.install_root)
    try:
        if args.command == "install":
            catalog_url = args.catalog_url or f"{cloud.active_base() or paths.load_config()['cloud_base']}/api/packages"
            installer.install(args.package_id, catalog_url, install_root, zip_file=args.zip_file or None)
        elif args.command == "test-sources":
            catalog_url = args.catalog_url or f"{cloud.active_base() or paths.load_config()['cloud_base']}/api/packages"
            results = installer.test_download_sources(args.package_id, catalog_url)
            return 0 if any(r.get("ok") for r in results) else 1
        elif args.command == "uninstall":
            installer.uninstall(args.package_id, install_root)
        return 0
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        installer.emit("error", message=str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
