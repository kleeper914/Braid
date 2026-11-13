"""渲染层：会话事件 → 终端输出。

``stream`` 把事件写成终端行，``theme`` 提供主题配色、truecolor 序列与显示宽度工具。
这一层不读时钟、不持有会话、不发请求，可以被单元测试直接喂事件序列。
"""

from __future__ import annotations

from .stream import RenderStyle, StreamRenderer, display_width, summarize_args, wrap_text
from .theme import DARK_THEME, LIGHT_THEME, Theme, resolve_theme

__all__ = [
    "DARK_THEME",
    "LIGHT_THEME",
    "RenderStyle",
    "StreamRenderer",
    "Theme",
    "display_width",
    "resolve_theme",
    "summarize_args",
    "wrap_text",
]
