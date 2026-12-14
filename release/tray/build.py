#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把托盘面板打成单文件 WorkBuddyTray.exe（PyInstaller）。

    python release/tray/build.py            # -> dist/WorkBuddyTray.exe

PyInstaller 是**构建期**依赖，不进运行时、不进便携包：exe 里冻结的是 GUI 自己
那份 tkinter，网关仍旧由它旁边的 python/ 或系统 pythonw 跑（薄壳）。所以
release/portable_runtime.py 的裁剪规则保持原样，便携包的 python/ 不需要 tk。

固定版本，不自己联网装：版本漂了，同一个 tag 会打出不同的 exe。缺了就按下面
打印的命令装一次。
"""

import os
import struct
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
BUILD_DIR = os.path.join(ROOT, "build")
DIST_DIR = os.path.join(ROOT, "dist")
ICON_PATH = os.path.join(BUILD_DIR, "tray.ico")
NAME = "WorkBuddyTray"

#: 固定版本。改它要同步 README 的构建说明，并重新验证 exe 能起。
PYINSTALLER = "6.22.3"


def _pixels(size=32):
    """同一个图标：暖蓝圆底 + 白色播放三角。与 tray_app 里 GDI 画的保持一致。"""
    rows = []
    cx = cy = (size - 1) / 2.0

    def in_triangle(x, y):
        def sign(ax, ay, bx, by, px, py):
            return (px - bx) * (ay - by) - (ax - bx) * (py - by)
        d1 = sign(11, 9, 11, 23, x, y)
        d2 = sign(11, 23, 23, 16, x, y)
        d3 = sign(23, 16, 11, 9, x, y)
        return not ((d1 < 0 or d2 < 0 or d3 < 0) and (d1 > 0 or d2 > 0 or d3 > 0))

    for y in range(size):
        row = []
        for x in range(size):
            dist = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            if dist > 15.2:
                row.append((0, 0, 0, 0))
                continue
            alpha = 255 if dist <= 14.4 else int(255 * (15.2 - dist) / 0.8)
            if in_triangle(x, y):
                r, g, b = 255, 255, 255
            else:
                r, g, b = 40, 110, 190
            row.append((r, g, b, max(0, min(255, alpha))))
        rows.append(row)
    # ICO 的 DIB 是自下而上的
    return list(reversed(rows))


def write_icon(path, size=32):
    """手写一个 32bpp ICO，不引入 Pillow，也不提交二进制资源。"""
    rows = _pixels(size)
    xor = bytearray()
    for row in rows:
        for r, g, b, a in row:
            xor += bytes((b, g, r, a))
    and_mask = bytes(((size + 31) // 32) * 4 * size)      # 全 0：alpha 说了算

    header = struct.pack("<IiiHHIIiiII",
                         40, size, size * 2, 1, 32, 0,
                         len(xor) + len(and_mask), 0, 0, 0, 0)
    image = header + bytes(xor) + and_mask

    icondir = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", size, size, 0, 0, 1, 32,
                        len(image), 6 + 16)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(icondir + entry + image)
    return path


def _have_pyinstaller():
    try:
        import PyInstaller  # noqa: F401
    except ImportError:
        return False
    return True


def info():
    """KEY=VALUE lines, so the release workflow reads the pin from one place.

    Same contract as `release/portable_runtime.py info`: the workflow appends
    this to $GITHUB_ENV and installs exactly the version the build insists on.
    """
    return [
        "PYINSTALLER_VERSION=%s" % PYINSTALLER,
        "TRAY_EXE_NAME=%s.exe" % NAME,
    ]


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "info":
        for line in info():
            print(line)
        return 0

    if not _have_pyinstaller():
        print("缺少 PyInstaller。装一次（固定版本）：\n")
        print("    %s -m pip install pyinstaller==%s\n" % (sys.executable, PYINSTALLER))
        return 2

    import PyInstaller
    got = getattr(PyInstaller, "__version__", "")
    if got != PYINSTALLER:
        print("[warn] PyInstaller %s，本脚本固定的是 %s；"
              "同一个 tag 应打出同样的 exe。" % (got, PYINSTALLER))

    icon = write_icon(ICON_PATH)
    print("icon    : %s" % icon)

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--onefile",
        "--noconsole",
        "--noconfirm",
        "--clean",
        "--name", NAME,
        "--icon", icon,
        "--distpath", DIST_DIR,
        "--workpath", os.path.join(BUILD_DIR, "pyi"),
        "--specpath", BUILD_DIR,
        "--paths", HERE,
        os.path.join(HERE, "tray_app.py"),
    ]
    print("build   : %s" % " ".join(cmd))
    code = subprocess.call(cmd)
    if code != 0:
        print("PyInstaller 失败，退出码 %s" % code)
        return code

    exe = os.path.join(DIST_DIR, NAME + (".exe" if os.name == "nt" else ""))
    if not os.path.isfile(exe):
        print("没找到产物：%s" % exe)
        return 1
    mb = os.path.getsize(exe) / (1024.0 * 1024.0)
    print("output  : %s (%.1f MB)" % (exe, mb))
    if mb < 8:
        print("[warn] 不到 8MB，tkinter 可能没冻进去")

    # 自检：单文件真能起、真能找到网关与解释器，才叫打好了。
    print("selftest: %s --selftest" % exe)
    try:
        out = subprocess.run([exe, "--selftest"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, timeout=180)
    except (OSError, subprocess.TimeoutExpired) as exc:
        print("自检失败：%s" % exc)
        return 1
    print((out.stdout or b"").decode("utf-8", "replace"))
    if out.returncode != 0:
        print("自检退出码 %s" % out.returncode)
        return out.returncode
    print("ok      : %s" % exe)
    return 0


if __name__ == "__main__":
    sys.exit(main())
