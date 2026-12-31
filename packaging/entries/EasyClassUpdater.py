"""EasyClassUpdater 构建入口（packaging/build.py 的 Nuitka 编译目标）。

仅存在于安装程序内：由 Inno 释放到临时目录，每次安装/更新运行一次，
不随程序落地安装目录。
"""
import sys

from updater.__main__ import main

if __name__ == '__main__':
    sys.exit(main())
