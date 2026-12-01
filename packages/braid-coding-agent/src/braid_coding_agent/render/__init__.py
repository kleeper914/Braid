"""渲染层：会话事件 → 终端输出。

``stream`` 把事件写成终端行，``theme`` 提供主题配色、truecolor 序列与显示宽度工具。
这一层不读时钟、不持有会话、不发请求，可以被单元测试直接喂事件序列。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .stream import (
        RenderStyle,
        StreamRenderer,
        display_width,
        summarize_args,
        wrap_text,
    )
    from .theme import DARK_THEME, LIGHT_THEME, Theme, resolve_theme

_LAZY_EXPORTS: dict[str, str] = {
    "RenderStyle": "braid_coding_agent.render.stream",
    "StreamRenderer": "braid_coding_agent.render.stream",
    "display_width": "braid_coding_agent.render.stream",
    "summarize_args": "braid_coding_agent.render.stream",
    "wrap_text": "braid_coding_agent.render.stream",
    "DARK_THEME": "braid_coding_agent.render.theme",
    "LIGHT_THEME": "braid_coding_agent.render.theme",
    "Theme": "braid_coding_agent.render.theme",
    "resolve_theme": "braid_coding_agent.render.theme",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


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
