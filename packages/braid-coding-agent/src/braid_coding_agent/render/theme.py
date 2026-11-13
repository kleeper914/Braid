"""界面主题：两套配色、truecolor ANSI 序列与显示宽度工具。

``display_width`` 放在这里，供 ``stream.py`` 的折行与面板对齐共用；主题模块不依赖
渲染器，因此没有循环导入。颜色只在 ``RenderStyle.color`` 为真时写入输出，
管道与日志采集始终拿到纯文本。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from wcwidth import wcswidth, wcwidth

__all__ = [
    "DARK_THEME",
    "LIGHT_THEME",
    "THEMES",
    "Theme",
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


def resolve_theme(name: str) -> Theme:
    """按名字取主题；未知名字在调用处就地失败。"""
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
