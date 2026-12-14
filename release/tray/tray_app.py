#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WorkBuddy 托盘面板 —— 单文件 GUI，控网关的起停、看实时日志。

    WorkBuddyTray.exe            打开窗口（关掉窗口＝收进托盘，网关继续跑）
    WorkBuddyTray.exe --tray     直接进托盘并自动启动网关（开机自启用的就是它）
    WorkBuddyTray.exe --selftest 只做环境自检，打印一行，不开窗口

控制逻辑全在 tray_launcher.py；这里只管画界面、管托盘图标、把耗时操作放到
后台线程。只用标准库 + tkinter + ctypes，没有任何第三方依赖。
"""

import math
import os
import queue
import subprocess
import sys
import threading
import time

import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tray_icon as icon
import tray_launcher as launcher
import tray_theme as theme

APP_TITLE = "WorkBuddy 网关"
POLL_MS = 1000          # 后台轮询周期：状态 + 日志
DRAIN_MS = 150          # 界面从队列取结果的周期
MAX_LOG_LINES = 2000
#: 扫别的端口的间隔。扫一次约 0.2 秒，5 秒一次既不卡也不迟钝。
SCAN_SECS = 5.0
#: 端口输入框的防抖：停手 0.6 秒才切，否则输入 8788 会切四次端口。
PORT_DEBOUNCE_MS = 600

#: 实际使用的字体族，由 resolve_fonts() 在根窗口建好后定下来。这里先给栈头当
#: 默认值：控件类的 `font=None` 兜底要在模块加载时就能取到东西。
FONT_UI = theme.UI_STACK[0]
FONT_UI_BOLD = theme.UI_BOLD_STACK[0]


def resolve_fonts(root):
    """把候选栈收敛成这台机器上真装了的那个族，写进模块级 FONT_UI / FONT_UI_BOLD 。

    Tk 没有 CSS 那种 font stack：族名不存在时它静默换成别的字体，不报错、只是
    悄悄变样。所以只能自己挑。建完根窗口、任何控件之前调一次。

    为什么头一项非要是带中文字形的族：Segoe UI 与 Consolas 一个汉字都没有，
    界面上的中文全是系统回退字体画的，跟英文的字重、基线、x-height 都对不齐。
    """
    available = set(tkfont.families(root))

    def pick(stack):
        for name in stack:
            if name in available:
                return name
        return stack[0]

    global FONT_UI, FONT_UI_BOLD
    FONT_UI = pick(theme.UI_STACK)
    FONT_UI_BOLD = pick(theme.UI_BOLD_STACK)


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

    def _make_icon(self, size=None):
        """把 tray_icon 的像素装进一个 HICON。

        像素只在 tray_icon 里定义一份：exe 图标（build.py 写 ICO）与这里的
        托盘图标必须同一张图，否则就是「托盘一个、任务栏另一个」。
        """
        import ctypes
        from ctypes import wintypes
        user32 = self._user32
        gdi32 = ctypes.windll.gdi32

        size = int(size or icon.SIZE)
        # GDI 要 BGRA，自上而下（下面 biHeight 是负数）。
        buffer = (ctypes.c_ubyte * (size * size * 4))()
        idx = 0
        for row in icon.pixels(size):
            for r, g, b, a in row:
                buffer[idx] = b
                buffer[idx + 1] = g
                buffer[idx + 2] = r
                buffer[idx + 3] = a
                idx += 4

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
        ctypes.memmove(bits, buffer, len(buffer))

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
    def apply_to_window(self, root):
        """把托盘那颗 HICON 也交给主窗口，任务栏与托盘才是同一个图标。

        不设的话 WM_GETICON 返回 0，任务栏回退到 exe 的资源图标——那是另一条
        通路，虽然现在同源，但没人保证以后还一致。这里显式钉死。

        `winfo_id()` 拿到的是 Tk 的内部子窗口，真正的顶层要用 GetAncestor
        (GA_ROOT)；`apply_titlebar` 踩过同一个坑。
        """
        if not self.ok or not self._hicon:
            return
        try:
            import ctypes
            from ctypes import wintypes
            user32 = self._user32
            user32.GetAncestor.restype = wintypes.HWND
            user32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
            user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                            ctypes.c_size_t, ctypes.c_ssize_t]
            user32.SendMessageW.restype = ctypes.c_ssize_t
            hwnd = user32.GetAncestor(root.winfo_id(), 2)      # GA_ROOT
            if not hwnd:
                return
            # ICON_BIG = 1（Alt+Tab、任务栏大图标），ICON_SMALL = 0（标题栏）。
            for which in (1, 0):
                user32.SendMessageW(hwnd, 0x0080, which, self._hicon)  # WM_SETICON
        except Exception:
            pass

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

class FlatButton(tk.Button):
    """扁平矩形按钮。

    不用 Canvas 自绘：Tk 的 Canvas 完全没有抗锯齿，任何圆角都会露阶梯状锯齿，
    而自己写像素级抗锯齿（PhotoImage 逐像素混色）既慢又容易在布局未完成时
    画错尺寸。矩形按钮没有这个问题——直边本来就不需要抗锯齿。

    `tk.Button` 配 `relief="flat"` 就是纯色块，配 hover 变色即可。
    """

    def __init__(self, master, text, command=None, *, colors,
                 font=None, padding=(16, 8), bg=None, anchor="center"):
        self.colors = dict(colors)          # bg/fg/hover/disabled_bg/disabled_fg
        self._bg = bg
        self._enabled = True
        super(FlatButton, self).__init__(
            master, text=text, command=self._on_click,
            relief="flat", borderwidth=0, highlightthickness=0,
            padx=padding[0], pady=padding[1], anchor=anchor,
            cursor="hand2",
            bg=self.colors["bg"], fg=self.colors["fg"],
            activebackground=self.colors.get("hover", self.colors["bg"]),
            activeforeground=self.colors["fg"],
            disabledforeground=self.colors.get("disabled_fg", self.colors["fg"]),
            font=font or (FONT_UI, theme.TYPE["body"]))
        self._command = command
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)

    def _on_click(self):
        if self._enabled and self._command:
            self._command()

    def _on_enter(self, _event):
        if self._enabled:
            self.configure(bg=self.colors.get("hover", self.colors["bg"]),
                           cursor="hand2")

    def _on_leave(self, _event):
        if self._enabled:
            self.configure(bg=self.colors["bg"])

    def set_text(self, text):
        self.configure(text=text)

    def set_enabled(self, enabled):
        enabled = bool(enabled)
        if enabled == self._enabled:
            return
        self._enabled = enabled
        self.configure(state="normal" if enabled else "disabled",
                       bg=self.colors["bg"] if enabled
                       else self.colors.get("disabled_bg", self.colors["bg"]),
                       cursor="hand2" if enabled else "")

    def set_colors(self, colors, bg=None):
        self.colors = dict(colors)
        if bg is not None:
            self._bg = bg
        self.configure(bg=self.colors["bg"], fg=self.colors["fg"],
                       activebackground=self.colors.get("hover", self.colors["bg"]),
                       activeforeground=self.colors["fg"],
                       disabledforeground=self.colors.get(
                           "disabled_fg", self.colors["fg"]))
        if not self._enabled:
            self.configure(bg=self.colors.get("disabled_bg", self.colors["bg"]))


class CheckRow(tk.Frame):
    """复选框：方框 + 文字，点击切换。

    clam 的 Checkbutton 指示器是位图元素，`indicatorbackground` 写进去也不
    生效（实测能查出来、画出来还是灰方块）。这里用两个矩形自绘：未选中是
    浅色块，选中是主色块 + 一个勾。矩形没有圆角，因此没有锯齿问题。
    """

    BOX = 16

    def __init__(self, master, text, variable, command=None, *, colors,
                 font=None, bg=None):
        self.colors = dict(colors)
        self.variable = variable
        self._command = command
        self._text = text
        self._font = font or (FONT_UI, theme.TYPE["body"])
        self._bg = bg
        super(CheckRow, self).__init__(master, bg=bg, cursor="hand2")
        self._box = tk.Canvas(self, width=self.BOX, height=self.BOX,
                              highlightthickness=0, borderwidth=0, bg=bg)
        self._box.pack(side="left")
        self._label = tk.Label(self, text=text, bg=bg, fg=self.colors["fg"],
                               font=self._font)
        self._label.pack(side="left", padx=(8, 0))
        for widget in (self, self._box, self._label):
            widget.bind("<Button-1>", self._toggle)
        self.variable.trace_add("write", lambda *_: self._redraw())
        self._redraw()

    def _toggle(self, _event=None):
        self.variable.set(not bool(self.variable.get()))
        if self._command:
            self._command()

    def _redraw(self):
        self._box.delete("all")
        size = self.BOX
        checked = bool(self.variable.get())
        fill = self.colors["accent"] if checked else self.colors["surface"]
        self._box.create_rectangle(0, 0, size, size, fill=fill, outline=fill)
        if checked:
            self._box.create_line(
                size * 0.26, size * 0.52, size * 0.44, size * 0.72,
                size * 0.76, size * 0.30,
                fill=self.colors["on_accent"], width=2,
                capstyle="projecting", joinstyle="miter")

    def set_colors(self, colors, bg=None):
        self.colors = dict(colors)
        if bg is not None:
            self._bg = bg
            self.configure(bg=bg)
            self._box.configure(bg=bg)
            self._label.configure(bg=bg)
        self._label.configure(fg=self.colors["fg"])
        self._redraw()


def _hex_to_colorref(hex_color):
    """`#rrggbb` → Win32 的 COLORREF（0x00BBGGRR）。"""
    text = hex_color.lstrip("#")
    r, g, b = (int(text[i:i + 2], 16) for i in (0, 2, 4))
    return (b << 16) | (g << 8) | r


def apply_titlebar(root, dark):
    """让 Windows 的标题栏跟随深浅色。

    不处理的话，深色主题配一条雪白的标题栏，比整个界面没换主题还扎眼。
    Win10 1809+ 走 DWMWA_USE_IMMERSIVE_DARK_MODE，老系统上这个调用直接失败，
    静默忽略即可——标题栏保持系统原样，功能不受影响。

    句柄必须取**顶层**窗口：`winfo_id()` 给的是 Tk 的内部子窗口，DWM 属性
    打在它上面没有效果。GetAncestor(GA_ROOT) 才拿得到带标题栏的那个。
    调用也要等窗口真正映射出来之后（见 `_apply_titlebar_soon`）。
    """
    if os.name != "nt":
        return
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetAncestor(root.winfo_id(), 2)   # GA_ROOT
        if not hwnd:
            return
        value = ctypes.c_int(1 if dark else 0)
        for attribute in (20, 19):        # 20 = 新版, 19 = 1809~1903
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                    hwnd, attribute, ctypes.byref(value),
                    ctypes.sizeof(value)) == 0:
                return
    except Exception:
        pass


def _apply_titlebar_soon(root, dark, attempts=6):
    """映射完成后再刷标题栏。

    Tk 建窗口和窗口真正被 DWM 合成之间有几帧的空档，太早调用会被静默丢弃。
    重试几次比睡一个固定时长更稳——慢机器上也不会漏。
    """
    def tick(left):
        apply_titlebar(root, dark)
        if left > 1:
            root.after(120, lambda: tick(left - 1))
    tick(attempts)


def enable_dpi_awareness():
    """让 Windows 把本进程当 DPI-aware，返回它报告的 DPI。

    不调这个，150% 缩放的机器上整个窗口是位图拉伸出来的——字发虚、比例偏小，
    换什么配色都救不回来。必须在创建 Tk 根窗口**之前**调用。

    先试 per-monitor v2（shcore），再退回系统级（user32），都失败就静默继续：
    非 Windows 或老系统上界面仍然可用，只是不缩放。
    """
    if os.name != "nt":
        return theme.BASE_DPI
    try:
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            ctypes.windll.user32.SetProcessDPIAware()
        hdc = ctypes.windll.user32.GetDC(0)
        try:
            dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)   # LOGPIXELSX
        finally:
            ctypes.windll.user32.ReleaseDC(0, hdc)
        return float(dpi) if dpi and dpi > 0 else theme.BASE_DPI
    except Exception:
        return theme.BASE_DPI


class TrayApp(object):
    def __init__(self, root, start_hidden=False):
        self.root = root
        self.events = queue.Queue()
        self.busy = False
        self.stop_poll = threading.Event()
        self.since_id = 0
        self.session_lost = False
        # 扫描别的端口：只在「本端口不是我们」时跑，每 5 秒一次；发现结果变了
        # 才推给界面，免得每秒重建按钮。_scan_ports 归后台线程（去重用），
        # _found_ports 归界面线程（重涂主题时要用）——两者分开，不跨线程写。
        self._last_scan = 0.0
        self._scan_ports = []
        self._found_ports = []
        self._external_noted = False
        self._port_timer = None

        cfg = launcher.load_config()
        self.gateway = launcher.Gateway(port=cfg["port"])
        self.lan = tk.BooleanVar(value=cfg["lan"])
        self.port = tk.StringVar(value=str(cfg["port"]))
        self.autoscroll = tk.BooleanVar(value=True)
        self.autostart = tk.BooleanVar(value=launcher.autostart_enabled())
        self.status_text = tk.StringVar(value="正在检查…")
        self.status_kind = "idle"
        self.key_text = tk.StringVar(value="")
        self.mode = theme.normalize_mode(cfg.get("theme"))
        self.scale = theme.font_scale(root.winfo_fpixels("1i"))
        self.t = theme.tokens(self.mode)

        self._build()
        # 托盘回调要把事件名包成元组：队列统一是「(标签, 参数…)」，消费端
        # 按 item[0] 分派。裸字符串进去，item[0] 只取到首字母（"menu" -> "m"），
        # 三条分支全落空——右键不出菜单、点托盘唤不回窗口。
        self.tray = TrayIcon(lambda kind: self.events.put((kind,)))
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        # 任务栏 / Alt+Tab 用同一颗图标。窗口 map 之后 Tk 才建真正的顶层，
        # 而且它自己也会设一次图标，所以延后一拍、再补一次。
        self.root.after(0, lambda: self.tray.apply_to_window(self.root))
        self.root.after(400, lambda: self.tray.apply_to_window(self.root))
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
        t = self.t
        self.root.title(APP_TITLE)
        self.root.configure(bg=t["--bg"])
        s = self.scale
        self.root.geometry("%dx%d" % (int(1000 * s), int(660 * s)))
        self.root.minsize(int(860 * s), int(560 * s))

        self._apply_style()

        pad = int(theme.SPACE["lg"] * s)
        outer = self._tag_role(tk.Frame(self.root, bg=t["--bg"]), "--bg")
        outer.pack(fill="both", expand=True, padx=pad, pady=pad)

        # ---- 顶部 app bar ----
        bar = self._tag_role(tk.Frame(outer, bg=t["--bg"]), "--bg")
        bar.pack(fill="x", pady=(0, int(theme.SPACE["md"] * s)))
        self._tag_role(tk.Label(bar, text="WorkBuddy", bg=t["--bg"], fg=t["--fg"],
                                font=(FONT_UI_BOLD, theme.TYPE["title"])),
                       "--bg", "--fg").pack(side="left")
        self._tag_role(tk.Label(bar, text="网关控制台", bg=t["--bg"], fg=t["--dim"],
                                font=(FONT_UI, theme.TYPE["body"])),
                       "--bg", "--dim").pack(
            side="left", padx=(int(theme.SPACE["sm"] * s), 0), pady=(6, 0))

        self.btn_mode = FlatButton(
            bar, self._mode_label(), command=self.toggle_mode,
            colors=self._ghost_colors(), font=(FONT_UI, theme.TYPE["label"]),
            padding=(int(12 * s), int(5 * s)), bg=t["--bg"])
        self.btn_mode.pack(side="right")
        self.btn_dashboard = FlatButton(
            bar, "打开看板", command=self.open_dashboard,
            colors=self._secondary_colors(), font=(FONT_UI, theme.TYPE["label"]),
            padding=(int(14 * s), int(6 * s)), bg=t["--bg"])
        self.btn_dashboard.pack(side="right", padx=(0, int(theme.SPACE["sm"] * s)))

        # ---- 主体：左控制列 / 右日志 ----
        body = self._tag_role(tk.Frame(outer, bg=t["--bg"]), "--bg")
        body.pack(fill="both", expand=True)

        # 卡片是矩形：直角边框是纯水平/垂直线，不受 Canvas 抗锯齿影响，
        # 所以这里可以用 1px 描边把卡片和背景分开（圆角控件则不行）。
        left = self._tag_role(tk.Frame(body, bg=t["--panel"],
                                       padx=int(theme.SPACE["lg"] * s),
                                       pady=int(theme.SPACE["lg"] * s),
                                       highlightthickness=1,
                                       highlightbackground=t["--line"],
                                       highlightcolor=t["--line"]), "--panel")
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        left.configure(width=int(300 * s))
        self._card = left

        # 状态胶囊
        self.status_pill = FlatButton(
            left, "正在检查…", colors=self._status_colors("idle"),
            font=(FONT_UI_BOLD, theme.TYPE["body"]),
            padding=(int(14 * s), int(7 * s)), bg=t["--panel"])
        self.status_pill.pack(anchor="w", pady=(0, int(theme.SPACE["lg"] * s)))

        # 端口
        row = self._tag_role(tk.Frame(left, bg=t["--panel"]), "--panel")
        row.pack(anchor="w", fill="x")
        self._tag_role(tk.Label(row, text="端口", bg=t["--panel"], fg=t["--dim"],
                                font=(FONT_UI, theme.TYPE["body"])),
                       "--panel", "--dim").pack(side="left")
        self.port_entry = ttk.Entry(row, textvariable=self.port, width=8,
                                    style="Md3.TEntry")
        self.port_entry.pack(side="left", padx=(int(theme.SPACE["sm"] * s), 0))
        # 改端口立即生效：轮询读的是 gateway.port，而它原先只在点启动/停止/
        # 重启时才从输入框同步，于是手填端口后界面纹丝不动。
        self.port.trace_add("write", self._on_port_typed)

        # 「检测到别的网关」：平时不占地方，扫到东西才 pack 出来。
        self.found_row = self._tag_role(tk.Frame(left, bg=t["--panel"]), "--panel")
        self.found_label = self._tag_role(
            tk.Label(self.found_row, text="", anchor="w", justify="left",
                     wraplength=int(260 * s), bg=t["--panel"], fg=t["--dim"],
                     font=(FONT_UI, theme.TYPE["body"])),
            "--panel", "--dim")
        self.found_label.pack(anchor="w")
        self.found_buttons = self._tag_role(
            tk.Frame(self.found_row, bg=t["--panel"]), "--panel")
        self.found_buttons.pack(anchor="w", pady=(int(theme.SPACE["xs"] * s), 0))

        self.chk_lan = CheckRow(
            left, "局域网可访问（强制 API Key）", self.lan,
            command=self._on_lan_toggle, colors=self._check_colors(),
            font=(FONT_UI, theme.TYPE["body"]), bg=t["--panel"])
        self.chk_lan.pack(anchor="w", pady=(int(theme.SPACE["md"] * s), 0))

        # 主操作
        self.btn_start = FlatButton(
            left, "启动网关", command=self.start_gateway,
            colors=self._primary_colors(),
            font=(FONT_UI_BOLD, theme.TYPE["subtitle"]),
            padding=(int(16 * s), int(10 * s)), bg=t["--panel"])
        self.btn_start.pack(fill="x", pady=(int(theme.SPACE["lg"] * s), int(theme.SPACE["sm"] * s)))

        for text, cmd in (("停止", self.stop_gateway), ("重启", self.restart_gateway)):
            btn = FlatButton(left, text, command=cmd, colors=self._secondary_colors(),
                             font=(FONT_UI, theme.TYPE["body"]),
                             padding=(int(16 * s), int(8 * s)), bg=t["--panel"])
            btn.pack(fill="x", pady=int(theme.SPACE["xs"] * s))
            if text == "停止":
                self.btn_stop = btn
            else:
                self.btn_restart = btn

        self.chk_autostart = CheckRow(
            left, "开机自动启动到托盘", self.autostart,
            command=self._on_autostart, colors=self._check_colors(),
            font=(FONT_UI, theme.TYPE["body"]), bg=t["--panel"])
        self.chk_autostart.pack(anchor="w", pady=(int(theme.SPACE["lg"] * s), 0))

        self.key_label = self._tag_role(
            tk.Label(left, textvariable=self.key_text, anchor="w",
                     justify="left", wraplength=int(260 * s),
                     bg=t["--panel"], fg=t["--dim"],
                     font=(FONT_UI, theme.TYPE["mono"])),
            "--panel", "--dim")
        self.key_label.pack(anchor="w", pady=(int(theme.SPACE["md"] * s), 0))

        # ---- 日志卡片 ----
        right = self._tag_role(tk.Frame(body, bg=t["--panel"],
                                        padx=int(theme.SPACE["md"] * s),
                                        pady=int(theme.SPACE["md"] * s),
                                        highlightthickness=1,
                                        highlightbackground=t["--line"],
                                        highlightcolor=t["--line"]), "--panel")
        right.pack(side="left", fill="both", expand=True,
                   padx=(int(theme.SPACE["md"] * s), 0))
        self._log_card = right

        head = self._tag_role(tk.Frame(right, bg=t["--panel"]), "--panel")
        head.pack(fill="x", pady=(0, int(theme.SPACE["sm"] * s)))
        self._tag_role(tk.Label(head, text="运行日志", bg=t["--panel"], fg=t["--fg"],
                                font=(FONT_UI_BOLD, theme.TYPE["subtitle"])),
                       "--panel", "--fg").pack(side="left")
        for text, cmd in (("清空", self.clear_logs), ("复制", self.copy_logs)):
            FlatButton(head, text, command=cmd, colors=self._ghost_colors(),
                       font=(FONT_UI, theme.TYPE["label"]),
                       padding=(int(10 * s), int(4 * s)), bg=t["--panel"]).pack(
                side="right", padx=(int(theme.SPACE["xs"] * s), 0))
        self.chk_scroll = CheckRow(
            head, "自动滚动", self.autoscroll, colors=self._check_colors(),
            font=(FONT_UI, theme.TYPE["label"]), bg=t["--panel"])
        self.chk_scroll.pack(side="right", padx=(0, int(theme.SPACE["sm"] * s)))

        # 日志与界面同一套字体：混排等宽字体时中文要靠回退，一行里两套字形
        # 对不齐，看着比"列不齐"更糟。wrap="none" 仍保留，长行靠横向滚动。
        self.log = tk.Text(right, wrap="none", borderwidth=0, highlightthickness=0,
                           font=(FONT_UI, theme.TYPE["mono"]),
                           padx=int(theme.SPACE["sm"] * s), pady=int(theme.SPACE["sm"] * s))
        scroll = ttk.Scrollbar(right, orient="vertical", command=self.log.yview,
                               style="Md3.Vertical.TScrollbar")
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(side="left", fill="both", expand=True)
        self.log.configure(state="disabled")
        self._paint_log()

        self._hint("关闭本窗口只会收进托盘，网关继续运行；"
                   "要真正退出请用托盘菜单的「退出」。")
        _apply_titlebar_soon(self.root, self.mode == "dark")

    # ---- 主题 ----
    def _mode_label(self):
        return "深色" if self.mode == "dark" else "浅色"

    def _primary_colors(self):
        t = self.t
        return {"bg": t["--accent"], "fg": t["--on-accent"],
                "hover": t["--accent-hover"],
                "disabled_bg": t["--panel3"], "disabled_fg": t["--dim-light"]}

    def _secondary_colors(self):
        t = self.t
        # 不用描边：Canvas 无抗锯齿，1px 圆角边会露锯齿。改用 panel3 的
        # 色块与 panel 卡片拉开层次，这正是 Material 3 的 filled 按钮做法。
        return {"bg": t["--panel3"], "fg": t["--fg"],
                "hover": t["--line"],
                "disabled_bg": t["--panel2"], "disabled_fg": t["--dim-light"]}

    def _ghost_colors(self):
        t = self.t
        return {"bg": t["--panel"], "fg": t["--dim"], "hover": t["--panel3"],
                "disabled_bg": t["--panel"], "disabled_fg": t["--dim-light"]}

    def _check_colors(self):
        t = self.t
        return {"accent": t["--accent"], "on_accent": t["--on-accent"],
                "surface": t["--panel3"], "surface_bg": t["--panel"],
                "line": t["--line"], "fg": t["--fg"]}

    def _status_colors(self, kind):
        t = self.t
        if kind == "running":
            return {"bg": t["--accent2-soft"], "fg": t["--accent2"]}
        if kind == "error":
            return {"bg": t["--bad-soft"], "fg": t["--bad"]}
        if kind == "starting":
            return {"bg": t["--think-soft"], "fg": t["--think"]}
        return {"bg": t["--panel2"], "fg": t["--dim"]}

    def _apply_style(self):
        """把 token 灌进 ttk。clam 是唯一允许改颜色的内置主题。"""
        t = self.t
        s = self.scale
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(".", background=t["--bg"], foreground=t["--fg"],
                        fieldbackground=t["--panel2"], bordercolor=t["--line"],
                        font=(FONT_UI, theme.TYPE["body"]))
        style.configure("TFrame", background=t["--bg"])
        style.configure("TLabel", background=t["--bg"], foreground=t["--fg"])
        style.configure("Md3.TEntry", fieldbackground=t["--panel2"],
                        background=t["--panel2"], foreground=t["--fg"],
                        bordercolor=t["--line"], lightcolor=t["--panel2"],
                        darkcolor=t["--panel2"],
                        insertcolor=t["--fg"], padding=int(6 * s))
        style.map("Md3.TEntry",
                  bordercolor=[("focus", t["--accent"]), ("!focus", t["--line"])],
                  lightcolor=[("focus", t["--accent"]), ("!focus", t["--panel2"])],
                  darkcolor=[("focus", t["--accent"]), ("!focus", t["--panel2"])])
        style.configure("Md3.TCheckbutton", background=t["--panel"],
                        foreground=t["--fg"], focuscolor=t["--panel"],
                        indicatorbackground=t["--panel2"],
                        indicatorforeground=t["--accent"],
                        upperbordercolor=t["--line"],
                        lowerbordercolor=t["--line"],
                        font=(FONT_UI, theme.TYPE["body"]))
        style.map("Md3.TCheckbutton",
                  background=[("active", t["--panel"])],
                  indicatorbackground=[("selected", t["--accent"]),
                                       ("active", t["--panel3"]),
                                       ("!selected", t["--panel2"])],
                  indicatorforeground=[("selected", t["--on-accent"])],
                  upperbordercolor=[("selected", t["--accent"]),
                                    ("!selected", t["--line"])],
                  lowerbordercolor=[("selected", t["--accent"]),
                                    ("!selected", t["--line"])],
                  foreground=[("disabled", t["--dim-light"]),
                              ("!disabled", t["--fg"])])
        style.configure("Md3.Vertical.TScrollbar",
                        background=t["--line"], troughcolor=t["--panel2"],
                        bordercolor=t["--panel2"],
                        lightcolor=t["--line"], darkcolor=t["--line"],
                        arrowcolor=t["--dim"], gripcount=0,
                        width=int(10 * s))
        style.map("Md3.Vertical.TScrollbar",
                  background=[("active", t["--line-hover"]),
                              ("!active", t["--line"])],
                  lightcolor=[("active", t["--line-hover"]),
                              ("!active", t["--line"])],
                  darkcolor=[("active", t["--line-hover"]),
                             ("!active", t["--line"])])
        style.configure("TSeparator", background=t["--line"])

    def _paint_log(self):
        t = self.t
        self.log.configure(background=t["--panel2"], foreground=t["--fg"],
                           insertbackground=t["--fg"],
                           selectbackground=t["--accent-soft"],
                           selectforeground=t["--fg"])
        self.log.tag_configure("ERROR", foreground=t["--bad"])
        self.log.tag_configure("WARN", foreground=t["--warn"])
        self.log.tag_configure("INFO", foreground=t["--fg"])
        self.log.tag_configure("hint", foreground=t["--dim"])

    def _repaint(self):
        """换主题后把已建好的控件重新上色。

        ttk 的控件跟随 style 自动更新，tk 的不会——所以这里要**递归**走一遍：
        只处理顶层 Frame 会留下内层旧底色（截图里那种黑条就是这么来的）。
        每个控件建的时候用 `_tag_role()` 记下自己的角色，重涂时按角色取色。
        """
        t = self.t
        self.root.configure(bg=t["--bg"])

        def walk(widget):
            role = getattr(widget, "_md3_role", None)
            if role and not isinstance(widget, (FlatButton, ttk.Widget)):
                color = t[role]
                try:
                    widget.configure(bg=color)
                    if isinstance(widget, tk.Label) or isinstance(widget, tk.Text):
                        widget.configure(fg=t[getattr(widget, "_md3_fg", "--fg")])
                except tk.TclError:
                    pass
            for child in widget.winfo_children():
                walk(child)

        walk(self.root)
        # 卡片那 1px 边框是 highlightbackground，不是 bg，得单独换色，
        # 否则换主题后边框还留着上一套的灰。
        for card in (getattr(self, "_card", None), getattr(self, "_log_card", None)):
            if card is not None:
                card.configure(highlightbackground=t["--line"],
                               highlightcolor=t["--line"])
        self.key_label.configure(bg=t["--panel"], fg=t["--dim"])
        self._paint_log()
        self.status_pill.set_colors(self._status_colors(self.status_kind), bg=t["--panel"])
        self.btn_start.set_colors(self._primary_colors(), bg=t["--panel"])
        self.btn_stop.set_colors(self._secondary_colors(), bg=t["--panel"])
        self.btn_restart.set_colors(self._secondary_colors(), bg=t["--panel"])
        self.btn_dashboard.set_colors(self._secondary_colors(), bg=t["--bg"])
        self.btn_mode.set_colors(self._ghost_colors(), bg=t["--bg"])
        self.btn_mode.set_text(self._mode_label())
        for check in (getattr(self, "chk_lan", None), getattr(self, "chk_autostart", None),
                      getattr(self, "chk_scroll", None)):
            if check is not None:
                check.set_colors(self._check_colors(), bg=t["--panel"])
        # 日志卡片头上那两个胶囊按钮也建在同一层，走同一套 ghost 配色。
        for widget in self._log_card.winfo_children():
            for child in widget.winfo_children():
                if isinstance(child, FlatButton):
                    child.set_colors(self._ghost_colors(), bg=t["--panel"])
        # 「检测到别的网关」里的切换按钮是动态建的，按端口重建一次让它们跟上新主题。
        if self._found_ports:
            self._show_found(self._found_ports)
        self._apply_style()
        _apply_titlebar_soon(self.root, self.mode == "dark")

    @staticmethod
    def _tag_role(widget, role, fg="--fg"):
        """给 tk 控件记下它在主题里的底色/字色角色，换主题时据此重涂。"""
        widget._md3_role = role
        widget._md3_fg = fg
        return widget

    def toggle_mode(self):
        self.mode = "light" if self.mode == "dark" else "dark"
        self.t = theme.tokens(self.mode)
        launcher.save_config(self._current_port(), bool(self.lan.get()),
                             theme=self.mode)
        self._repaint()
        self._hint("已切换到%s主题" % ("深色" if self.mode == "dark" else "浅色"))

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
        self.status_kind = kind
        self.status_pill.set_text(text)
        self.status_pill.set_colors(self._status_colors(kind),
                                    bg=self.t["--panel"])

    def _set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for btn in (self.btn_start, self.btn_stop, self.btn_restart):
            btn.set_enabled(not busy)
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

    def _on_port_typed(self, *_args):
        """输入框一改就把端口交给轮询用，不用等点按钮。

        边打边改会有中间态（"8"、"87"），所以这里**只排一个防抖定时器**：
        停手 PORT_DEBOUNCE_MS 之后才真正切过去。否则输入 8788 会依次切到 8、
        87、878、8788 四个端口，每次都要重置日志位置、重扫、再提示一遍
        「这是外部启动的」——日志里就是四行重复。
        """
        if self._port_timer is not None:
            try:
                self.root.after_cancel(self._port_timer)
            except (AttributeError, tk.TclError):
                pass
        self._port_timer = self.root.after(PORT_DEBOUNCE_MS, self._apply_typed_port)

    def _apply_typed_port(self):
        self._port_timer = None
        try:
            port = int(self.port.get())
        except (TypeError, ValueError):
            return
        if not 1 <= port <= 65535:
            return
        if port == self.gateway.port:
            return
        self.gateway.port = port
        # 换了端口就是换了目标：旧会话与旧日志位置都不作数了。
        self.session_lost = False
        self._external_noted = False
        self.since_id = 0
        self._found_ports = []
        self._scan_ports = []
        self._last_scan = 0.0
        self._hide_found()
        launcher.save_config(port, bool(self.lan.get()))

    # ---- 发现别的网关 ----
    def _show_found(self, ports):
        """把「检测到 N 端口上还有网关」那一行画出来。只在新结果时调用。"""
        # 切过去之后队列里可能还压着一个切换前扫到的旧事件；画之前先把当前
        # 端口剔掉，否则「检测到 8788」会一直挂在自己就是 8788 的界面上。
        ports = [p for p in ports if p != self.gateway.port]
        self._found_ports = ports
        for child in self.found_buttons.winfo_children():
            child.destroy()
        if not ports:
            self._hide_found()
            return
        self.found_label.configure(
            text="检测到 %s 上还有网关（外部启动）" % "、".join(str(p) for p in ports))
        s = self.scale
        for port in ports:
            btn = FlatButton(
                self.found_buttons, "切到 %d" % port,
                command=lambda p=port: self._switch_to(p),
                colors=self._secondary_colors(),
                font=(FONT_UI, theme.TYPE["label"]),
                padding=(int(12 * s), int(5 * s)), bg=self.t["--panel"])
            btn.pack(side="left", padx=(0, int(theme.SPACE["sm"] * s)))
        self.found_row.pack(anchor="w", fill="x",
                            pady=(int(theme.SPACE["md"] * s), 0))

    def _hide_found(self):
        try:
            self.found_row.pack_forget()
        except (AttributeError, tk.TclError):
            pass

    def _switch_to(self, port):
        """切到那个端口：改输入框（trace 会同步 gateway.port 并存盘）。"""
        self.port.set(str(port))
        self._hint("已切到端口 %d —— 这个网关是外部启动的，状态和账号数能看到，"
                   "日志拿不到。" % port)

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
            return

        # 本端口不是我们的网关时，才去找别的端口上有没有人开着。
        # 本端口正常时没必要扫，也就不会每 5 秒白跑一次。
        if state == "ours":
            return
        now = time.time()
        if now - self._last_scan < SCAN_SECS:
            return
        self._last_scan = now
        try:
            found = [p for p, _ in launcher.list_local_gateways(exclude=(port,))]
        except Exception:
            return
        if found != self._scan_ports:
            self._scan_ports = found
            self.events.put(("found", found))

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
                elif kind == "found":
                    self._show_found(item[1])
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
                self._note_external()
        elif state == "foreign":
            self._set_status("端口 %d 被别的程序占用" % self.gateway.port, "error")
        elif state == "silent":
            self._set_status("端口 %d 无响应（可能卡住）" % self.gateway.port, "error")
        else:
            self._set_status("未运行", "stopped")

    def _note_external(self):
        """外部启动的网关拿不到日志——说清原因，只说一次。

        /logs 要面板会话，而 token 是面板拉起网关时经 WB_TRAY_TOKEN 注入的。
        外部实例没有这个 token，只有口令登录这一条路，而面板不存也不问口令。
        """
        if self._external_noted:
            return
        self._external_noted = True
        self._hint("端口 %d 上的网关是外部启动的，面板没有它的会话，所以拿不到日志。"
                   "要看日志：在面板里重启一次网关（会由面板接管），"
                   "或打开网页看板。" % self.gateway.port)

    def _apply_result(self, label, ok, msg):
        self._set_busy(False)
        self._hint(msg)
        if ok:
            if label in ("start", "restart"):
                self._set_status("运行中", "running")
                self.since_id = 0
                self.session_lost = False
                self._external_noted = False
                self._found_ports = []
                self._scan_ports = []
                self._hide_found()
                if self.lan.get():
                    key = launcher.lan_key()
                    if key:
                        self.key_text.set("局域网 API Key：\n" + key)
            elif label == "stop":
                self._set_status("未运行", "stopped")
                self.key_text.set("")
                # 停掉之后立刻重扫，别等下一个 5 秒窗口。
                self._last_scan = 0.0
        else:
            self._set_status("启动失败" if label != "stop" else "停止失败", "error")

    # ---- 托盘菜单 ----
    def show_menu(self):
        self.tray.foreground()
        # 菜单不继承面板的字体，不显式给就用系统默认，跟界面两套字形。
        menu = tk.Menu(self.root, tearoff=0, font=(FONT_UI, theme.TYPE["body"]))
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

    # 必须在建根窗口之前：迟了 Windows 已经把本进程当成不感知 DPI，
    # 整个界面就是位图拉伸出来的，字是糊的。
    enable_dpi_awareness()

    root = tk.Tk()
    # 字体必须在 TrayApp 之前定好：__init__ 第一件事就是 _build()，那时
    # FlatButton / CheckRow / ttk 的 font= 已经按模块级 FONT_* 取过值了。
    resolve_fonts(root)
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
