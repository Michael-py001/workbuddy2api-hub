# -*- coding: utf-8 -*-
"""托盘面板的 Material 3 主题数据。

**本模块刻意不 import 任何东西**：CI 的 ubuntu 腿没有 tkinter，界面文件只做
静态检查，而这里的 token 要在那条腿上被真正 import 并断言（键集合一致、对比度
达标）。少一个 import 就多一份能在 Linux 上跑的信心。

颜色不是自己编的：`dashboard.html` 里 `material` 主题的 light/dark 两套 token
就是网页看板正在用的那一组，这里逐字搬过来，托盘与看板视觉一致。深色下原本
是 `rgba(...)` 的几项换成了**预先混合到 `--bg` 的实色**——tk 的控件只吃
`#rrggbb`，画不出半透明，混色结果与网页上肉眼一致（混合公式写在
`_blend_note` 里）。

字号一律用**正数 pt**：正数 pt 会跟随 `tk scaling` 一起放大，像素值不会。
间距用 px，由 `font_scale()` 缩放。

字体只存**候选栈**（`UI_STACK` 等），不存最终族名：Tk 没有 CSS 那种 font stack，
族名不存在时静默换成别的字体、不报错，所以得由 `tray_app.resolve_fonts()` 在
运行期挑第一个真装了的。本模块仍然零 import，Linux 的 CI 腿才能直接断言这些栈。
"""

# ---------------------------------------------------------------- 颜色 token

LIGHT = {
    "--bg": "#fefbff",
    "--panel": "#ffffff",
    "--panel2": "#f5eff7",
    "--panel3": "#ece6f0",
    "--line": "#cac4d0",
    "--line-hover": "#b4aab8",
    "--fg": "#1d1b20",
    "--dim": "#5b5b66",
    "--dim-light": "#767680",
    "--accent": "#6750a4",
    "--accent-hover": "#4f378b",
    "--accent-soft": "#eaddff",
    "--accent-selected-bg": "#e8def8",
    "--accent2": "#006a60",
    "--accent2-soft": "#ccfbee",
    "--bad": "#b3261e",
    "--bad-soft": "#f9dedc",
    "--warn": "#7e5260",
    "--think": "#5e5891",
    "--think-soft": "#e5dffa",
    "--on-accent": "#ffffff",
    "--on-bad": "#ffffff",
}

DARK = {
    "--bg": "#141218",
    "--panel": "#211f26",
    "--panel2": "#2b2930",
    "--panel3": "#36343b",
    "--line": "#49454f",
    "--line-hover": "#5b5963",
    "--fg": "#e6e1e5",
    "--dim": "#c4c5d0",
    "--dim-light": "#928f9a",
    "--accent": "#d0bcff",
    "--accent-hover": "#b9a4fa",
    # 网页里是 rgba(208,188,255,.24) 之类，混合到 #141218 后的实色
    "--accent-soft": "#413b4f",
    "--accent-selected-bg": "#4c455d",
    "--accent2": "#4ecdb4",
    "--accent2-soft": "#223f3d",
    "--bad": "#f2b8b4",
    "--bad-soft": "#493a3d",
    "--warn": "#f2b8b4",
    "--think": "#cfc4f7",
    "--think-soft": "#363240",
    # 深色下 accent 是浅紫，上面的字必须是深色，否则白字配浅紫读不出来
    "--on-accent": "#1d1b20",
    "--on-bad": "#1d1b20",
}

#: 允许的取值。任何别的东西一律回落到 LIGHT（配置文件里一个怪字符串不该让界面起不来）。
MODES = ("light", "dark")

#: 间距，px。
SPACE = {"xs": 4, "sm": 8, "md": 12, "lg": 16, "xl": 24}

#: 圆角，px。tk 控件本身没有圆角，`card` 只用于 Canvas 画的容器，`pill` 用于胶囊。
RADIUS = {"card": 12, "control": 8, "pill": 999}

#: 字号，pt（正数 = 跟随 tk scaling）。MD3 的 title/body/label 三阶够用。
TYPE = {"title": 16, "subtitle": 11, "body": 10, "label": 9, "mono": 9}

#: 界面字体候选栈。顺序有意义：运行期挑第一个真装了的（tray_app.resolve_fonts）。
#:
#: 头一项必须自带中文字形。之前用的是 Segoe UI / Consolas，这两个族**一个汉字
#: 都没有**（GDI 的 GetGlyphIndicesW 对「网」返回 0xFFFF）——界面上的中文全是
#: 系统回退字体画的，跟英文的字重、基线、x-height 都不一致，这才是「看着不好看」
#: 的真因，调字号或加粗都治不了。
#:
#: Noto Sans SC 是本机真实存在的独立字重（不是合成假粗体），MD3 的 Title/Label
#: 本来就是 Medium(500) 而不是 Bold。
#:
#: 日志区也用这一套，不再单独配等宽字体：等宽族（Consolas / Cascadia Mono /
#: Courier New）全都没有中文字形，中文靠回退画出来，一行里两套字形对不齐，比
#: 「列不齐」更难看。ASCII 对齐让位给整体一致。
UI_STACK = ("Noto Sans SC", "Microsoft YaHei UI", "Segoe UI")
UI_BOLD_STACK = ("Noto Sans SC Medium", "Noto Sans SC", "Microsoft YaHei UI",
                 "Segoe UI Semibold", "Segoe UI")

#: 基准 DPI。font_scale() 以它为 1.0。
BASE_DPI = 96.0


def tokens(mode):
    """`"dark"` → DARK，其余（含 None / "" / 拼错）→ LIGHT。

    大小写不敏感，但绝不抛异常：界面的可用性优先于配置的严谨。
    """
    return DARK if str(mode or "").strip().lower() == "dark" else LIGHT


def normalize_mode(mode):
    """把任意输入收敛成 MODES 里的一个值。"""
    return "dark" if str(mode or "").strip().lower() == "dark" else "light"


def font_scale(dpi):
    """DPI → 缩放倍数，钳在 [1.0, 3.0]。

    tk 的 scaling 自己也会缩放 pt 字号；这个倍数只用于 `geometry`、padding 与
    Canvas 尺寸这类写死像素的地方。非数字或非正数一律当 96。
    """
    try:
        value = float(dpi)
    except (TypeError, ValueError):
        value = BASE_DPI
    if value <= 0:
        value = BASE_DPI
    return max(1.0, min(3.0, value / BASE_DPI))


def contrast(fg, bg):
    """WCAG 2.x 对比度，给测试用。

    让「为什么选这个色」变成可验证的断言，而不是靠眼睛看。只接受
    `#rrggbb`；别的形式（rgba / 颜色名）返回 0.0，让调用方的断言自然失败。
    """
    try:
        return _ratio(_luminance(fg), _luminance(bg))
    except (TypeError, ValueError, IndexError):
        return 0.0


def _luminance(hex_color):
    text = str(hex_color).strip().lstrip("#")
    if len(text) != 6:
        raise ValueError("expected #rrggbb, got %r" % (hex_color,))
    channels = [int(text[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
              for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _ratio(a, b):
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)
