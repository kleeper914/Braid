"""prompt_toolkit 的 Rich 内容控件。

``UIControl`` 是 prompt_toolkit 留给"内容生成"的扩展点：它拿到的宽度是窗口
内容区的真实宽度，返回的 ``UIContent`` 只需要提供行数与按行取片段的回调。
Rich 在这里按宽度渲染并折行，窗口本身关闭 ``wrap_lines``，避免二次折行。

**光标与滚动**：prompt_toolkit 的无折行滚动算法会把滚动位置拉回光标所在行。
内容控件的 ``cursor_position`` 因此必须落在当前视口内，否则每次上滚都会被重置
为 0。``scroll_hint`` 由外层在渲染前写入目标位置，这里原样作为光标行，窗口
只负责执行滚动。

缓存按 ``(宽度, 来源键)`` 只保留最近一帧：来源键由调用方构造，通常包含快照
版本号，因此按键重绘不会重新渲染，状态变化则必然重新渲染。
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
from typing import cast

from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.layout.controls import UIContent, UIControl

from .tui_rich import FragmentLine

__all__ = ["RichControl"]


class RichControl(UIControl):
    """把 ``(键, 行片段)`` 的来源接成 prompt_toolkit 的内容控件。"""

    def __init__(
        self,
        source: Callable[[int], tuple[Hashable, list[FragmentLine]]],
        *,
        focusable: bool = False,
    ) -> None:
        self._source = source
        self._focusable = focusable
        self._cache_key: tuple[int, Hashable] | None = None
        self._cache_lines: list[FragmentLine] = [[]]
        #: 外层写入的滚动位置：UIContent 的光标行，保证滚动不被拉回顶部。
        self.scroll_hint = 0

    def is_focusable(self) -> bool:
        return self._focusable

    def _lines(self, width: int) -> list[FragmentLine]:
        key, lines = self._source(width)
        cache_key = (width, key)
        if self._cache_key == cache_key:
            return self._cache_lines
        self._cache_key = cache_key
        self._cache_lines = lines or [[]]
        return self._cache_lines

    def line_count(self, width: int) -> int:
        """当前内容的行数。外层用它算滚动边界，避免用上一帧的高度。"""
        return len(self._lines(max(1, width)))

    def create_content(self, width: int, height: int | None) -> UIContent:
        del height
        lines = self._lines(max(1, width))

        def get_line(lineno: int) -> StyleAndTextTuples:
            if 0 <= lineno < len(lines):
                return cast(StyleAndTextTuples, lines[lineno])
            return []

        return UIContent(
            get_line=get_line,
            line_count=len(lines),
            cursor_position=Point(x=0, y=min(self.scroll_hint, max(0, len(lines) - 1))),
            show_cursor=False,
        )

    def preferred_width(self, max_available_width: int) -> int | None:
        del max_available_width
        return None

    def preferred_height(
        self,
        width: int,
        max_available_height: int,
        wrap_lines: bool,
        get_line_prefix: object | None,
    ) -> int | None:
        del wrap_lines, get_line_prefix
        return min(len(self._lines(max(1, width))), max_available_height)
