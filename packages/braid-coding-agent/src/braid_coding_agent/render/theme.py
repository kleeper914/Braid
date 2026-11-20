"""界面主题：两套配色、truecolor ANSI 序列与显示宽度工具。

``display_width`` 放在这里，供 ``stream.py`` 的折行与面板对齐共用；主题模块不依赖
渲染器，因此没有循环导入。颜色只在 ``RenderStyle.color`` 为真时写入输出，
管道与日志采集始终拿到纯文本。

## 主题怎么选

``--theme`` 的默认值是 ``auto``：先读 ``BRAID_THEME``，再用 OSC 11 向终端查询
背景色，按亮度选浅色或深色配色；查询不到时默认深色。显式 ``light`` / ``dark``
永远优先——auto 的探测会读 stdin，用户已经明确指定时不该冒这个险。

为什么默认深色：浅色配色的正文是近黑色 ``#1f2328``，在深色终端背景上对比度不足
2:1，等于看不见；反过来深色配色的浅色正文在浅色背景上同样不可用，但开发终端以
深色为主。探测成功时按背景选，探测失败就挑覆盖更广的那一套。
"""

from __future__ import annotations

import os
import re
import select
import sys
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass

from wcwidth import wcswidth, wcwidth

__all__ = [
    "DARK_THEME",
    "LIGHT_THEME",
    "THEMES",
    "THEME_NAMES",
    "Theme",
    "detect_theme",
    "display_width",
    "pad_to_width",
    "paint",
    "progress_bar",
    "resolve_theme",
]

_RESET = "\x1b[0m"


@dataclass(slots=True, frozen=True)
class Theme:
    """一套终端配色。``palette`` 的键是角色名，值是 ``#rrggbb``。"""

    name: str
    palette: Mapping[str, str]

    def color(self, role: str) -> str:
        """取角色对应的颜色；未知角色在调用处就地失败。"""
        return self.palette[role]


LIGHT_THEME = Theme(
    "light",
    {
        "bg": "#f7f8fa",
        "panel": "#ffffff",
        "fg": "#1f2328",
        "muted": "#6b7280",
        "accent": "#5b5bd6",
        "user": "#0969da",
        "ok": "#1a7f37",
        "warn": "#9a6700",
        "err": "#cf222e",
        "border": "#d8dee4",
        "sel": "#eef2ff",
        "add_bg": "#e6ffec",
        "del_bg": "#ffebe9",
    },
)

DARK_THEME = Theme(
    "dark",
    {
        "bg": "#16181d",
        "panel": "#1d2027",
        "fg": "#e6e8eb",
        "muted": "#8b949e",
        "accent": "#a78bfa",
        "user": "#79c0ff",
        "ok": "#3fb950",
        "warn": "#d29922",
        "err": "#f85149",
        "border": "#30363d",
        "sel": "#2d2f45",
        "add_bg": "#1a3324",
        "del_bg": "#3a1f22",
    },
)

THEMES: dict[str, Theme] = {"light": LIGHT_THEME, "dark": DARK_THEME}
#: CLI 可选的三个值。auto 按终端背景探测，探测不到时取深色。
THEME_NAMES: tuple[str, ...] = ("auto", "light", "dark")
#: 显式指定主题的环境变量（低优先于命令行）。
ENV_THEME = "BRAID_THEME"

#: OSC 11 的应答形如 ``\x1b]11;rgb:1f1f/1f1f/2828\x07``；颜色分量可能是 2 或 4 位十六进制。
_OSC11 = re.compile(r"rgb:([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})/([0-9a-fA-F]{2,4})")
_HEX_RGB = re.compile(r"#([0-9a-fA-F]{6})\b")


def _channel(value: str) -> int:
    """把 2 或 4 位十六进制颜色分量归一到 0-255。"""
    if len(value) == 2:
        return int(value, 16)
    return int(value[:2], 16)


def _background_rgb(reply: str | None) -> tuple[int, int, int] | None:
    """从 OSC 11 应答里解出背景 RGB；不是颜色应答就返回 ``None``。"""
    if not reply:
        return None
    match = _OSC11.search(reply)
    if match:
        return tuple(_channel(part) for part in match.groups())  # type: ignore[return-value]
    match = _HEX_RGB.search(reply)
    if match:
        value = match.group(1)
        return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
    return None


def _is_dark(rgb: tuple[int, int, int]) -> bool:
    """按 sRGB 相对亮度判断背景深浅。阈值 0.5 接近人眼对"深色背景"的判断。"""
    linear: list[float] = []
    for component in rgb:
        scaled = component / 255
        linear.append(scaled / 12.92 if scaled <= 0.04045 else ((scaled + 0.055) / 1.055) ** 2.4)
    red, green, blue = linear[0], linear[1], linear[2]
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue < 0.5


def _osc11_probe() -> str | None:
    """向终端查询背景色。非 TTY、超时或答非所问都直接放弃，不阻塞启动。

    OSC 应答不带换行，规范模式的 stdin 读不到它，所以查询前后短暂切 raw 模式并
    恢复。逐字节读而不是一次读 64：查询发生在输入循环启动之前，用户可能已经开始
    打字；第一个字节不是 ESC 就立刻停手，最多吃掉一个字符。
    """
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return None
    try:
        import termios
    except ImportError:  # Windows：没有 termios，放弃探测
        return None
    try:
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
    except (OSError, ValueError, termios.error):
        return None
    try:
        # 只关规范输入与回显，保留 ISIG 与输出标志；VMIN=1 / VTIME=0 配合 select。
        raw = list(saved)
        raw[0] &= ~(termios.IGNBRK | termios.BRKINT | termios.ICRNL)
        raw[3] &= ~(termios.ICANON | termios.ECHO)
        cc = list(saved[6])
        cc[termios.VMIN] = 1
        cc[termios.VTIME] = 0
        raw[6] = cc
        termios.tcsetattr(fd, termios.TCSANOW, raw)
        sys.stdout.write("\x1b]11;?\x07")
        sys.stdout.flush()
        data = ""
        while len(data) < 64:
            readable, _, _ = select.select([sys.stdin], [], [], 0.15)
            if not readable:
                return None
            byte = os.read(fd, 1)
            if not byte:
                return None
            data += byte.decode("utf-8", "replace")
            if not data.startswith("\x1b"):
                return None
            if data.endswith("\x07") or data.endswith("\x1b\\"):
                return data
    except (OSError, ValueError, termios.error):
        return None
    finally:
        with suppress(OSError, ValueError, termios.error):
            termios.tcsetattr(fd, termios.TCSANOW, saved)
    return None


def detect_theme(
    *, env: Mapping[str, str] | None = None, probe: Callable[[], str | None] | None = None
) -> Theme:
    """按环境变量与终端背景选主题；探测失败取深色。

    :param env: 环境变量表，缺省读 ``os.environ``；测试可注入普通字典。
    :param probe: OSC 11 查询函数，注入后不再碰真实终端。
    """
    values = os.environ if env is None else env
    override = values.get(ENV_THEME)
    if override in THEMES:
        return THEMES[override]
    rgb = _background_rgb((probe if probe is not None else _osc11_probe)())
    return DARK_THEME if rgb is None or _is_dark(rgb) else LIGHT_THEME


def resolve_theme(
    name: str,
    *,
    env: Mapping[str, str] | None = None,
    probe: Callable[[], str | None] | None = None,
) -> Theme:
    """按名字取主题；``auto`` 走 :func:`detect_theme`，未知名字就地失败。"""
    if name == "auto":
        return detect_theme(env=env, probe=probe)
    return THEMES[name]


def display_width(text: str) -> int:
    """字符串在等宽终端里占的列数。控制字符按 1 列算。"""
    width = wcswidth(text)
    return width if width >= 0 else sum(max(wcwidth(char), 1) for char in text)


def pad_to_width(text: str, width: int) -> str:
    """按显示宽度补空格；超长文本保持原样。"""
    return text + " " * max(0, width - display_width(text))


def progress_bar(percent: float, width: int = 20) -> str:
    """生成不带颜色的进度条，颜色由 :func:`paint` 负责。"""
    filled = max(0, min(width, round(width * percent / 100)))
    return "█" * filled + "░" * (width - filled)


def _rgb(value: str) -> tuple[int, int, int]:
    return int(value[1:3], 16), int(value[3:5], 16), int(value[5:7], 16)


def paint(text: str, role: str, theme: Theme, *, bold: bool = False) -> str:
    """用 truecolor 前景色包住一段文字，末尾复位。"""
    red, green, blue = _rgb(theme.color(role))
    prefix = "\x1b[1m" if bold else ""
    return f"{prefix}\x1b[38;2;{red};{green};{blue}m{text}{_RESET}"
