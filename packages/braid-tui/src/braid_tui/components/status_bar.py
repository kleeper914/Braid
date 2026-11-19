"""单行状态栏：把模型、上下文、费用、计划、权限与后台任务压进一行。

宽终端完整显示，窄终端按可见宽度截断并加省略号；始终补齐到视口宽，保证
差分渲染时该行内容稳定。
"""

from __future__ import annotations

from braid_tui.layout import pad_to_width, truncate_to_width
from braid_tui.renderer import Component

__all__ = ["StatusBar"]


class StatusBar(Component):
    """恒定一行的状态栏。"""

    def __init__(self, text: str = "") -> None:
        self._text = text
        self._cache_key: tuple[str, int] | None = None
        self._cached_lines: list[str] = []

    @property
    def text(self) -> str:
        return self._text

    def set_text(self, text: str) -> None:
        if text != self._text:
            self._text = text
            self._cache_key = None

    def invalidate(self) -> None:
        self._cache_key = None

    def render(self, width: int) -> list[str]:
        width = max(1, width)
        key = (self._text, width)
        if self._cache_key == key:
            return self._cached_lines
        shown = truncate_to_width(self._text, width, ellipsis="…")
        lines = [pad_to_width(shown, width)]
        self._cache_key = key
        self._cached_lines = lines
        return lines
