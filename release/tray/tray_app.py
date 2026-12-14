#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 托盘面板 —— 单文件 GUI，控网关的起停、看实时日志。

    WorkBuddyTray.exe            打开窗口（关掉窗口＝收进托盘，网关继续跑）
    WorkBuddyTray.exe --tray     直接进托盘并自动启动网关（开机自启用的就是它）
    WorkBuddyTray.exe --selftest 只做环境自检，打印一行，不开窗口

控制逻辑全在 tray_launcher.py；这里只管画界面、管托盘图标、把耗时操作放到
后台线程。只用标准库 + tkinter + ctypes，没有任何第三方依赖。
"""

import os
import queue
import subprocess
import sys
import threading
import time

import tkinter as tk
from tkinter import messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tray_launcher as launcher

APP_TITLE = "WorkBuddy 网关"
POLL_MS = 1000          # 后台轮询周期：状态 + 日志
DRAIN_MS = 150          # 界面从队列取结果的周期
MAX_LOG_LINES = 2000

WM_TRAY = 0x8001        # 自定义回调消息
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_DESTROY = 0x0002
WM_NULL = 0x0000
WM_CLOSE = 0x0010
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4


# ------------------------------------------------------------------ 托盘图标

class TrayIcon(object):
    """ctypes 版 Shell_NotifyIcon。

    不需要 pystray：托盘只要一个隐藏窗口 + 一条回调消息。Tk 的 mainloop 在
    Windows 上就是本线程的 GetMessage/DispatchMessage，所以窗口建在主线程、
    消息就会被 Tk 的事件循环派发到我们的 WindowProc 里。WindowProc 里**只**
    往队列塞事件，绝不碰 Tk 控件——它是在 Tk 的循环里被重入调用的。
    """

    def __init__(self, on_event, tooltip=APP_TITLE):
        self.ok = False
        self._on_event = on_event
        self._hwnd = None
        self._hicon = None
        self._nid = None
        self._taskbar_created = 0
        self._proc = None
        if os.name != "nt":
            return
        try:
            self._install(tooltip)
            self.ok = True
        except Exception:
            # 托盘不可用时界面照常工作，只是关窗不能隐藏。
            self.ok = False

    # ---- Win32 结构 ----
    def _install(self, tooltip):
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128),
                ("dwState", wintypes.DWORD),
                ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256),
                ("uVersion", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD),
            ]

        self._ctypes = ctypes
        self._user32 = user32
        self._shell32 = shell32
        self._kernel32 = kernel32
        self._NID = NOTIFYICONDATAW

        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND,
                                     wintypes.UINT, ctypes.c_size_t,
                                     ctypes.c_ssize_t)
        self._WNDPROC = WNDPROC
        self._taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

        # 没有 argtypes 时 ctypes 按 C int 转换，lparam 这种 64 位鼠标坐标会
        # 抛 OverflowError（"int too long to convert"），回调直接失效、托盘
        # 图标点了没反应。显式声明指针宽度是必须的，不是洁癖。
        LRESULT = ctypes.c_ssize_t
        user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                          ctypes.c_size_t, ctypes.c_ssize_t]
        user32.DefWindowProcW.restype = LRESULT
        user32.CreateWindowExW.restype = wintypes.HWND

        def _proc(hwnd, msg, wparam, lparam):
            try:
                if msg == WM_TRAY:
                    if lparam in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                        self._on_event("show")
                    elif lparam == WM_RBUTTONUP:
                        self._on_event("menu")
                elif msg == self._taskbar_created and self._taskbar_created:
                    # explorer 重启过：图标没了，重新加一遍。
                    self._add()
                elif msg == WM_CLOSE:
                    self._on_event("hide")
                    return 0
            except Exception:
                pass
            return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam) or 0)

        self._wndproc = WNDPROC(_proc)      # 必须持引用，否则回调被回收就崩
        hinst = kernel32.GetModuleHandleW(None)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        self._cls = WNDCLASSW()
        self._cls.lpfnWndProc = self._wndproc
        self._cls.hInstance = hinst
        self._cls.lpszClassName = "WorkBuddyTrayWnd"
        user32.RegisterClassW(ctypes.byref(self._cls))
        self._hwnd = user32.CreateWindowExW(
            0, "WorkBuddyTrayWnd", APP_TITLE, 0, 0, 0, 0, 0,
            None, None, hinst, None)
        if not self._hwnd:
            raise OSError("CreateWindowExW failed")

        self._hicon = self._make_icon()
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = self._hicon
        nid.szTip = tooltip[:127]
        self._nid = nid
        self._add()

    def _add(self):
        if self._nid is None:
            return
        self._shell32.Shell_NotifyIconW(NIM_ADD, self._ctypes.byref(self._nid))

    def _make_icon(self):
        """画一个 32×32 的图标（蓝底 + 白色播放三角），不引入二进制资源。"""
        import ctypes
        from ctypes import wintypes
        user32 = self._user32
        gdi32 = ctypes.windll.gdi32

        size = 32
        pixels = (ctypes.c_ubyte * (size * size * 4))()

        def in_triangle(x, y):
            # 三角形 (11,9) (11,23) (23,16)
            def sign(ax, ay, bx, by, px, py):
                return (px - bx) * (ay - by) - (ax - bx) * (py - by)
            d1 = sign(11, 9, 11, 23, x, y)
            d2 = sign(11, 23, 23, 16, x, y)
            d3 = sign(23, 16, 11, 9, x, y)
            neg = (d1 < 0) or (d2 < 0) or (d3 < 0)
            pos = (d1 > 0) or (d2 > 0) or (d3 > 0)
            return not (neg and pos)

        cx = cy = 15.5
        for y in range(size):
            for x in range(size):
                dx, dy = x - cx, y - cy
                dist = (dx * dx + dy * dy) ** 0.5
                idx = (y * size + x) * 4
                if dist > 15.2:
                    continue
                alpha = 255 if dist <= 14.4 else int(255 * (15.2 - dist) / 0.8)
                if in_triangle(x, y):
                    b, g, r = 255, 255, 255
                else:
                    b, g, r = 190, 110, 40      # BGRA: 暖蓝
                pixels[idx] = b
                pixels[idx + 1] = g
                pixels[idx + 2] = r
                pixels[idx + 3] = max(0, min(255, alpha))

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
            ]

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = size
        bmi.biHeight = -size       # 负数 = 自上而下，与我们的行序一致
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0      # BI_RGB

        bits = ctypes.c_void_p()
        hdc = user32.GetDC(None)
        hbm_color = gdi32.CreateDIBSection(
            hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        user32.ReleaseDC(None, hdc)
        ctypes.memmove(bits, pixels, len(pixels))

        # 32bpp + alpha 的图标仍要一张掩码位图，全 0 即可（alpha 说了算）。
        hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, None)

        class ICONINFO(ctypes.Structure):
            _fields_ = [
                ("fIcon", wintypes.BOOL), ("xHotspot", wintypes.DWORD),
                ("yHotspot", wintypes.DWORD), ("hbmMask", wintypes.HBITMAP),
                ("hbmColor", wintypes.HBITMAP),
            ]

        info = ICONINFO()
        info.fIcon = 1
        info.hbmMask = hbm_mask
        info.hbmColor = hbm_color
        hicon = user32.CreateIconIndirect(ctypes.byref(info))
        gdi32.DeleteObject(hbm_mask)
        gdi32.DeleteObject(hbm_color)
        return hicon

    # ---- 对外 ----
    def balloon(self, title, text):
        if not self.ok:
            return
        try:
            self._nid.uFlags = NIF_INFO
            self._nid.szInfoTitle = str(title)[:63]
            self._nid.szInfo = str(text)[:255]
            self._nid.dwInfoFlags = 0x1        # NIIF_INFO
            self._shell32.Shell_NotifyIconW(
                NIM_MODIFY, self._ctypes.byref(self._nid))
            self._nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        except Exception:
            pass

    def foreground(self):
        """弹出右键菜单前把隐藏窗口顶到前台，否则菜单点外面不会消失。"""
        if not self.ok:
            return
        try:
            self._user32.SetForegroundWindow(self._hwnd)
        except Exception:
            pass

    def post_null(self):
        if not self.ok:
            return
        try:
            self._user32.PostMessageW(self._hwnd, WM_NULL, 0, 0)
        except Exception:
            pass

    def destroy(self):
        if not self.ok:
            return
        try:
            self._shell32.Shell_NotifyIconW(
                NIM_DELETE, self._ctypes.byref(self._nid))
        except Exception:
            pass
        try:
            if self._hicon:
                self._user32.DestroyIcon(self._hicon)
        except Exception:
            pass
        self.ok = False


# ------------------------------------------------------------------- 主窗口

class TrayApp(object):
    def __init__(self, root, start_hidden=False):
        self.root = root
        self.events = queue.Queue()
        self.busy = False
        self.stop_poll = threading.Event()
        self.since_id = 0
        self.session_lost = False

        cfg = launcher.load_config()
        self.gateway = launcher.Gateway(port=cfg["port"])
        self.lan = tk.BooleanVar(value=cfg["lan"])
        self.port = tk.StringVar(value=str(cfg["port"]))
        self.autoscroll = tk.BooleanVar(value=True)
        self.autostart = tk.BooleanVar(value=launcher.autostart_enabled())
        self.status_text = tk.StringVar(value="正在检查…")
        self.status_kind = "idle"
        self.key_text = tk.StringVar(value="")

        self._build()
        self.tray = TrayIcon(self.events.put)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        if start_hidden and self.tray.ok:
            self.root.withdraw()
        elif start_hidden:
            self.root.iconify()

        self.root.after(DRAIN_MS, self._drain)
        threading.Thread(target=self._poll_loop, daemon=True).start()

        if start_hidden:
            self.root.after(300, self.start_gateway)

    # ---- 界面 ----
    def _build(self):
        self.root.title(APP_TITLE)
        self.root.geometry("960x620")
        self.root.minsize(820, 520)

        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)

        left = ttk.Frame(outer, width=290)
        left.pack(side="left", fill="y", padx=(0, 12))
        left.pack_propagate(False)

        ttk.Label(left, text="状态", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        self.status_label = tk.Label(left, textvariable=self.status_text,
                                     anchor="w", justify="left", wraplength=270,
                                     font=("Segoe UI", 11, "bold"), fg="#666")
        self.status_label.pack(anchor="w", pady=(2, 10))

        row = ttk.Frame(left)
        row.pack(anchor="w", fill="x")
        ttk.Label(row, text="端口").pack(side="left")
        self.port_entry = ttk.Entry(row, textvariable=self.port, width=8)
        self.port_entry.pack(side="left", padx=(6, 0))

        ttk.Checkbutton(left, text="局域网可访问（强制 API Key）",
                        variable=self.lan,
                        command=self._on_lan_toggle).pack(anchor="w", pady=(8, 0))

        btns = ttk.Frame(left)
        btns.pack(anchor="w", fill="x", pady=(12, 0))
        self.btn_start = ttk.Button(btns, text="启动", command=self.start_gateway)
        self.btn_start.pack(fill="x", pady=2)
        self.btn_stop = ttk.Button(btns, text="停止", command=self.stop_gateway)
        self.btn_stop.pack(fill="x", pady=2)
        self.btn_restart = ttk.Button(btns, text="重启", command=self.restart_gateway)
        self.btn_restart.pack(fill="x", pady=2)
        ttk.Button(btns, text="打开网页看板", command=self.open_dashboard).pack(
            fill="x", pady=(10, 2))

        ttk.Separator(left).pack(fill="x", pady=12)
        ttk.Checkbutton(left, text="开机自动启动到托盘",
                        variable=self.autostart,
                        command=self._on_autostart).pack(anchor="w")

        self.key_label = tk.Label(left, textvariable=self.key_text, anchor="w",
                                  justify="left", wraplength=270,
                                  font=("Consolas", 8), fg="#444")
        self.key_label.pack(anchor="w", pady=(10, 0))

        right = ttk.Frame(outer)
        right.pack(side="left", fill="both", expand=True)

        bar = ttk.Frame(right)
        bar.pack(fill="x", pady=(0, 6))
        ttk.Label(bar, text="运行日志").pack(side="left")
        ttk.Button(bar, text="清空", width=6,
                   command=self.clear_logs).pack(side="right", padx=(6, 0))
        ttk.Button(bar, text="复制", width=6,
                   command=self.copy_logs).pack(side="right")
        ttk.Checkbutton(bar, text="自动滚动",
                        variable=self.autoscroll).pack(side="right", padx=(0, 10))

        self.log = tk.Text(right, wrap="none", font=("Consolas", 9),
                           background="#1e1e1e", foreground="#d4d4d4",
                           insertbackground="#d4d4d4", borderwidth=0)
        scroll = ttk.Scrollbar(right, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)
        self.log.tag_configure("ERROR", foreground="#f48771")
        self.log.tag_configure("WARN", foreground="#dcdcaa")
        self.log.tag_configure("INFO", foreground="#d4d4d4")
        self.log.tag_configure("hint", foreground="#7f9fbf")
        self.log.configure(state="disabled")

        self._hint("关闭本窗口只会收进托盘，网关继续运行；"
                   "要真正退出请用托盘菜单的「退出」。")

    # ---- 日志 ----
    def _append(self, text, tag="INFO"):
        self.log.configure(state="normal")
        self.log.insert("end", text.rstrip() + "\n", tag)
        lines = int(self.log.index("end-1c").split(".")[0])
        if lines > MAX_LOG_LINES:
            self.log.delete("1.0", "%d.0" % (lines - MAX_LOG_LINES + 1))
        self.log.configure(state="disabled")
        if self.autoscroll.get():
            self.log.see("end")

    def _hint(self, text):
        self._append("· " + text, "hint")

    def clear_logs(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def copy_logs(self):
        text = self.log.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._hint("日志已复制到剪贴板")

    # ---- 状态 ----
    def _set_status(self, text, kind="idle"):
        self.status_text.set(text)
        colors = {"running": "#2e7d32", "starting": "#b26a00",
                  "stopped": "#666", "error": "#c62828", "idle": "#666"}
        self.status_label.configure(fg=colors.get(kind, "#666"))

    def _set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for btn in (self.btn_start, self.btn_stop, self.btn_restart):
            btn.configure(state=state)
        self.port_entry.configure(state=state)

    # ---- 命令（全部走后台线程，界面不假死）----
    def _run(self, label, fn):
        if self.busy:
            return
        self._set_busy(True)

        def work():
            try:
                ok, msg = fn()
            except Exception as exc:            # 兜底：任何异常都要回界面
                ok, msg = False, "出错：%s" % exc
            self.events.put(("result", label, ok, msg))

        threading.Thread(target=work, daemon=True).start()

    def _current_port(self):
        try:
            port = int(self.port.get())
        except (TypeError, ValueError):
            port = 0
        if not 1 <= port <= 65535:
            self._hint("端口不合法，改用 8788")
            port = 8788
            self.port.set("8788")
        return port

    def start_gateway(self):
        if self.busy:
            return
        port = self._current_port()
        self.gateway.port = port
        # Tk 变量只能在主线程读：后台线程碰 .get() 会抛
        # "main thread is not in main loop"。所以先在这里取好再交给工作线程。
        lan = bool(self.lan.get())
        launcher.save_config(port, lan)
        self._set_status("启动中…", "starting")

        def work():
            return self.gateway.start(lan=lan)

        self._run("start", work)

    def stop_gateway(self):
        if self.busy:
            return
        self.gateway.port = self._current_port()
        self._set_status("停止中…", "starting")
        self._run("stop", self.gateway.stop)

    def restart_gateway(self):
        if self.busy:
            return
        port = self._current_port()
        self.gateway.port = port
        lan = bool(self.lan.get())
        launcher.save_config(port, lan)
        self._set_status("重启中…", "starting")
        self._run("restart", lambda: self.gateway.restart(lan=lan))

    def open_dashboard(self):
        url = "http://127.0.0.1:%d/" % self._current_port()
        try:
            if os.name == "nt":
                os.startfile(url)                       # noqa: S606 - 本机看板
            elif sys.platform == "darwin":
                subprocess.Popen(["open", url])
            else:
                subprocess.Popen(["xdg-open", url],
                                 stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        except Exception as exc:
            self._hint("打不开浏览器：%s（地址 %s）" % (exc, url))

    def _on_autostart(self):
        ok, msg = launcher.set_autostart(self.autostart.get())
        self._hint(msg)
        if not ok:
            self.autostart.set(launcher.autostart_enabled())

    def _on_lan_toggle(self):
        launcher.save_config(self._current_port(), self.lan.get())
        if self.lan.get():
            self._hint("局域网模式下，其它设备用 http://<本机IP>:端口/v1 访问；"
                       "启动后会在这里显示 API Key。")

    # ---- 轮询：状态 + 日志 ----
    def _poll_loop(self):
        while not self.stop_poll.is_set():
            try:
                if not self.busy:
                    self._poll_once()
            except Exception:
                pass
            # Event.wait 的单位是**秒**，而 POLL_MS 是给 Tk 的 after() 用的
            # 毫秒——直接传进去就是每 16 分钟才轮询一次。
            self.stop_poll.wait(POLL_MS / 1000.0)

    def _poll_once(self):
        port = self.gateway.port
        state, data = launcher.probe(port, timeout=1.0)
        self.events.put(("status", state, data))
        if state == "ours" and self.gateway.token and not self.session_lost:
            try:
                page = self.gateway.logs(self.since_id)
            except launcher.PanelSessionLost as exc:
                self.session_lost = True
                self.events.put(("session", str(exc)))
                return
            except Exception:
                return
            entries = page.get("logs") or []
            if entries:
                self.since_id = max(self.since_id,
                                    max(e.get("id", 0) for e in entries))
                self.events.put(("logs", entries))

    # ---- 队列消费（Tk 线程）----
    def _drain(self):
        try:
            while True:
                item = self.events.get_nowait()
                kind = item[0]
                if kind == "logs":
                    for entry in item[1]:
                        self._append_entry(entry)
                elif kind == "status":
                    self._apply_status(item[1], item[2])
                elif kind == "result":
                    self._apply_result(item[1], item[2], item[3])
                elif kind == "session":
                    self._hint(item[1])
                elif kind == "show":
                    self.show_window()
                elif kind == "menu":
                    self.show_menu()
                elif kind == "hide":
                    self.on_close()
        except queue.Empty:
            pass
        self.root.after(DRAIN_MS, self._drain)

    def _append_entry(self, entry):
        level = (entry.get("level") or "INFO").upper()
        tag = level if level in ("ERROR", "WARN") else "INFO"
        line = "%s [%s] %s" % (entry.get("time", ""), level, entry.get("msg", ""))
        self._append(line, tag)

    def _apply_status(self, state, data):
        if self.busy:
            return
        if state == "ours":
            accounts = data.get("accounts", 0)
            ready = data.get("accounts_ready", 0)
            if self.gateway.token:
                self._set_status("运行中 · %d 个账号（就绪 %d）" % (accounts, ready),
                                 "running")
            else:
                self._set_status("已在运行（外部启动）· %d 个账号" % accounts,
                                 "running")
        elif state == "foreign":
            self._set_status("端口 %d 被别的程序占用" % self.gateway.port, "error")
        elif state == "silent":
            self._set_status("端口 %d 无响应（可能卡住）" % self.gateway.port, "error")
        else:
            self._set_status("未运行", "stopped")

    def _apply_result(self, label, ok, msg):
        self._set_busy(False)
        self._hint(msg)
        if ok:
            if label in ("start", "restart"):
                self._set_status("运行中", "running")
                self.since_id = 0
                self.session_lost = False
                if self.lan.get():
                    key = launcher.lan_key()
                    if key:
                        self.key_text.set("局域网 API Key：\n" + key)
            elif label == "stop":
                self._set_status("未运行", "stopped")
                self.key_text.set("")
        else:
            self._set_status("启动失败" if label != "stop" else "停止失败", "error")

    # ---- 托盘菜单 ----
    def show_menu(self):
        self.tray.foreground()
        menu = tk.Menu(self.root, tearoff=0)
        menu.add_command(label="显示面板", command=self.show_window)
        menu.add_command(label="打开网页看板", command=self.open_dashboard)
        menu.add_separator()
        menu.add_command(label="启动网关", command=self.start_gateway)
        menu.add_command(label="停止网关", command=self.stop_gateway)
        menu.add_command(label="重启网关", command=self.restart_gateway)
        menu.add_separator()
        menu.add_command(label="退出", command=self.quit_app)
        try:
            menu.tk_popup(self.root.winfo_pointerx(), self.root.winfo_pointery())
        finally:
            menu.grab_release()
            self.tray.post_null()

    def show_window(self):
        self.root.deiconify()
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(200, lambda: self.root.attributes("-topmost", False))
        self.root.focus_force()

    def on_close(self):
        """关窗 = 收进托盘（Windows）；没有托盘时按退出处理。"""
        if self.tray.ok:
            self.root.withdraw()
            self.tray.balloon(APP_TITLE, "已最小化到托盘，网关继续运行。")
        else:
            self.quit_app()

    def quit_app(self):
        self.stop_poll.set()
        try:
            self.tray.destroy()
        except Exception:
            pass
        # 只停本面板拉起的那一个；外部启动的网关不动。
        if self.gateway.owned:
            try:
                self.gateway.stop()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass


# --------------------------------------------------------------------- 入口

def _single_instance():
    """同名互斥体：第二次双击只把已有窗口叫出来，不重复起托盘。"""
    if os.name != "nt":
        return True
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, "Local\\WorkBuddyTray")
        if not handle:
            return True
        if kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
            return False
        return True
    except Exception:
        return True


def selftest():
    home = launcher.home_dir()
    pythonw = launcher.find_pythonw()
    print("frozen      : %s" % launcher.frozen())
    print("exe         : %s" % launcher.exe_path())
    print("home        : %s" % (home or "NOT FOUND"))
    print("pythonw     : %s" % (pythonw or "NOT FOUND"))
    print("tk          : %s" % tk.TkVersion)
    ok = bool(home and pythonw)
    print("selftest    : %s" % ("OK" if ok else "MISSING COMPONENTS"))
    return 0 if ok else 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--selftest" in argv:
        return selftest()

    start_hidden = "--tray" in argv

    if not _single_instance():
        # 已有实例在跑：把窗口叫起来就够了（这里没法跨进程直接唤起，提示即可）。
        try:
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo(APP_TITLE, "托盘面板已经在运行了，"
                                          "请从系统托盘里打开它。")
            root.destroy()
        except Exception:
            pass
        return 0

    root = tk.Tk()
    app = TrayApp(root, start_hidden=start_hidden)
    try:
        root.mainloop()
    finally:
        if app.gateway.owned:
            try:
                app.gateway.stop()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
