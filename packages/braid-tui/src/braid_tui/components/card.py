"""卡片：带标题的边框小卡，支持折叠、行尾滚动与定宽截断。

思考过程与工具调用都用卡片呈现：内容可能很长，但卡片只占固定行数并滚动显示
末尾几行——这样界面不会被一次长思考或大段工具输出顶满。所有行都按可见宽度
对齐到视口宽，中文、emoji 与 ANSI 颜色都不会越界。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence

from braid_tui.layout import pad_to_width, truncate_to_width, visible_width
from braid_tui.renderer import Component

__all__ = ["Card"]

_TOP_LEFT = "╭"
_TOP_RIGHT = "╮"
_BOTTOM_LEFT = "╰"
_BOTTOM_RIGHT = "╯"
_H_LINE = "─"


class Card(Component):
    """带边框的小卡片。

    - ``collapsed=True`` 时只渲染一行（标题 + 首行摘要）；
    - 展开时渲染顶边、``max_lines`` 行正文与底边；
    - ``append_line`` 只保留末尾 ``max_lines`` 行，形成滚动窗口。
    """

    def __init__(
        self,
        title: str = "",
        *,
        lines: Sequence[str] | None = None,
        collapsed: bool = True,
        max_lines: int = 6,
    ) -> None:
        self._title = title
        self._lines: deque[str] = deque(lines or [], maxlen=max(1, max_lines))
        self._collapsed = collapsed
        self._max_lines = max(1, max_lines)
        self._cache_key: tuple[str, tuple[str, ...], bool, int] | None = None
        self._cached_lines: list[str] = []

    # ---------------------------------------------------------------- 状态

    @property
    def title(self) -> str:
        return self._title

    @property
    def collapsed(self) -> bool:
        return self._collapsed

    @property
    def max_lines(self) -> int:
        return self._max_lines

    def lines(self) -> list[str]:
        return list(self._lines)

    def set_title(self, title: str) -> None:
        if title != self._title:
            self._title = title
            self._cache_key = None

    def set_lines(self, lines: Sequence[str]) -> None:
        self._lines = deque(lines, maxlen=self._max_lines)
        self._cache_key = None

    def append_line(self, line: str) -> None:
        self._lines.append(line)
        self._cache_key = None

    def set_collapsed(self, collapsed: bool) -> None:
        if collapsed != self._collapsed:
            self._collapsed = collapsed
            self._cache_key = None

    def toggle(self) -> None:
        self.set_collapsed(not self._collapsed)

    def invalidate(self) -> None:
        self._cache_key = None

    # ---------------------------------------------------------------- 渲染

    def render(self, width: int) -> list[str]:
        width = max(1, width)
        body = list(self._lines)
        key = (self._title, tuple(body), self._collapsed, width)
        if self._cache_key == key:
            return self._cached_lines
        lines = self._render_uncached(width, body)
        self._cache_key = key
        self._cached_lines = lines
        return lines

    def _render_uncached(self, width: int, body: list[str]) -> list[str]:
        if self._collapsed:
            summary = body[0] if body else ""
            if self._title and summary:
                label = f"{self._title} · {summary}"
            else:
                label = self._title or summary
            return [self._border_row(width, label)]
        top = self._border_row(width, self._title, left=_TOP_LEFT, right=_TOP_RIGHT)
        bottom = self._border_row(width, "", left=_BOTTOM_LEFT, right=_BOTTOM_RIGHT, fill=_H_LINE)
        shown = body[: self._max_lines]
        middle = [self._content_row(line, width) for line in shown]
        return [top, *middle, bottom]

    def _border_row(
        self,
        width: int,
        label: str,
        *,
        left: str = _TOP_LEFT,
        right: str = _TOP_RIGHT,
        fill: str = _H_LINE,
    ) -> str:
        inner = max(0, width - 2)
        if not label:
            return left + fill * inner + right
        text = f" {label} "
        if visible_width(text) >= inner:
            text = truncate_to_width(text, max(1, inner - 1))
        fill_width = max(0, inner - visible_width(text))
        # 折叠行左端用三角标记，展开边框保持方框。
        prefix = "▸" if self._collapsed and left == _TOP_LEFT else left
        return prefix + text + fill * fill_width + right

    def _content_row(self, line: str, width: int) -> str:
        inner = max(0, width - 2)
        body = truncate_to_width(line, inner) if visible_width(line) > inner else line
        return "│" + pad_to_width(body, inner) + "│"
