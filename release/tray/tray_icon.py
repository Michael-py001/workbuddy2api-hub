# -*- coding: utf-8 -*-
"""托盘图标与 exe 图标的**唯一**像素来源。

原来有两份几乎一样的绘制代码：`tray_app.TrayIcon._make_icon()` 现画 HICON 给
托盘，`build.build.py._pixels()` 写 ICO 给 exe。数值碰巧一致，但改一边就不一致，
而「托盘一个图标、任务栏另一个」正是这么来的。

这里只放几何与配色。两个消费者各取所需：

  * `tray_app` 把 `pixels()` 装进 HICON，交给 `Shell_NotifyIcon` **和**主窗口
    的 `WM_SETICON`；
  * `build.py` 把 `pixels()` 写成多尺寸 ICO，嵌进 exe。

**只 import math**：它要同时被冻结进 exe、被构建期脚本引用、被 Linux 的 CI 腿
import 做断言。任何平台相关的东西（ctypes / tkinter）都不许进来。

设计：MD3 圆角方底 + 白色「门 + 穿出的箭头」。左边一道竖门柱，右边箭头从门
里穿出去——读作「流量穿过网关」。两笔都够粗，16px 的托盘里也认得出。

门柱刻意做得比箭头窄、且只到箭头的起笔高度，这样中间留出气口，小尺寸下不会
糊成一坨。箭头用两段折线（不是实心三角），转折处有圆角，与 MD3 的笔画一致。
"""

import math

#: 设计网格边长。下面所有坐标都在这个尺度上，渲染到任意尺寸时按比例映射。
DESIGN = 32.0

#: 默认渲染尺寸（托盘用这颗）。
SIZE = 32

#: ICO 里放的尺寸。16/24/32/48 覆盖 100%~300% 缩放的任务栏与资源管理器，
#: 64 给大图标视图。全是 32bpp 位图，加起来约 33 KB。
SIZES = (16, 24, 32, 48, 64)

#: 底色。MD3 紫，比界面 accent (#6750a4) 亮一档——托盘和任务栏都可能是深色底，
#: #6750a4 在深灰上只有 2.5:1，太糊。这个在深底 3.4:1、浅底 4.4:1，两头都够。
BG = (0x7c, 0x5c, 0xd6)
#: 前景。白字配上面那个紫是 4.8:1。
FG = (0xff, 0xff, 0xff)

# ---- 几何（设计网格单位）----
# 圆角方底：2..30 见方，圆角 9。
_BG_CX = _BG_CY = 16.0
_BG_HALF = 14.0
_BG_RADIUS = 9.0

# 门柱：竖着的圆角条，8.5..11.5 × 11.0..21.0，比箭头短一截，中间留气口。
_BAR_CX, _BAR_CY = 10.0, 16.0
_BAR_HW, _BAR_HH, _BAR_R = 1.5, 5.0, 1.5

# 箭头：两段折线，起笔在 (14.5, 10.5)，尖在 (22.0, 16)，收在 (14.5, 21.5)。
_CHEV = ((14.5, 10.5), (22.0, 16.0), (14.5, 21.5))
_CHEV_HALF = 1.7


def _sd_round_rect(x, y, cx, cy, hw, hh, r):
    """圆角矩形的有符号距离：内部为负，边界为 0。"""
    qx = abs(x - cx) - (hw - r)
    qy = abs(y - cy) - (hh - r)
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    inside = min(max(qx, qy), 0.0)
    return outside + inside - r


def _sd_segment(x, y, ax, ay, bx, by):
    """点到线段的最短距离（无符号）。"""
    pax, pay = x - ax, y - ay
    bax, bay = bx - ax, by - ay
    denom = bax * bax + bay * bay
    t = 0.0 if denom == 0.0 else (pax * bax + pay * bay) / denom
    t = max(0.0, min(1.0, t))
    return math.hypot(pax - bax * t, pay - bay * t)


def _coverage(distance, unit):
    """有符号距离 → 覆盖率 0..1。

    `unit` 是一个像素在设计单位里的长度，所以过渡带正好一个像素宽。这是这里
    唯一需要的抗锯齿：形状全用距离场定义，任意尺寸都平滑，不需要降采样。
    """
    return max(0.0, min(1.0, 0.5 - distance / unit))


def _glyph_distance(x, y):
    """前景（门柱 + 箭头）的有符号距离。"""
    bar = _sd_round_rect(x, y, _BAR_CX, _BAR_CY, _BAR_HW, _BAR_HH, _BAR_R)
    (ax, ay), (bx, by), (cx, cy) = _CHEV
    arrow = min(_sd_segment(x, y, ax, ay, bx, by),
                _sd_segment(x, y, bx, by, cx, cy)) - _CHEV_HALF
    return min(bar, arrow)


def _pixel(x, y, unit):
    """采样一个点，返回 RGBA。"""
    bg_alpha = _coverage(_sd_round_rect(x, y, _BG_CX, _BG_CY,
                                        _BG_HALF, _BG_HALF, _BG_RADIUS), unit)
    if bg_alpha <= 0.0:
        return (0, 0, 0, 0)
    fg_alpha = _coverage(_glyph_distance(x, y), unit)
    # 前景是不透明的白，压在底色上；边缘按覆盖率混。
    mix = [BG[i] * (1.0 - fg_alpha) + FG[i] * fg_alpha for i in range(3)]
    return (int(mix[0] + 0.5), int(mix[1] + 0.5), int(mix[2] + 0.5),
            int(bg_alpha * 255.0 + 0.5))


def pixels(size=SIZE):
    """size×size 的 RGBA 像素，**自上而下**，每行是从左到右的 (r, g, b, a)。

    自上而下是自然的读法；ICO 的 DIB 段要自下而上，由调用方自己翻。
    """
    size = int(size)
    if size <= 0:
        return []
    unit = DESIGN / float(size)
    rows = []
    for py in range(size):
        y = (py + 0.5) * unit
        row = []
        for px in range(size):
            row.append(_pixel((px + 0.5) * unit, y, unit))
        rows.append(row)
    return rows
