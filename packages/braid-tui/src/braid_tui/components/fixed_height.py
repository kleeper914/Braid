"""定高视口：把任意子组件裁成固定行数（不足补空行，超出截断）。

全屏布局里活动卡片区与选择器浮层都占固定行数，这样历史区高度只由终端行数
决定，差分渲染的行号才稳定。不缓存：子组件自己负责缓存，固定高度每次直接
读取最新内容，避免动态卡片内容被视口缓存挡住。
"""

from __future__ import annotations

from braid_tui.layout import truncate_to_width
from braid_tui.renderer import Component

__all__ = ["FixedHeight"]


class FixedHeight(Component):
    """把子组件输出钳制到 ``height`` 行。"""

    def __init__(self, child: Component, height: int) -> None:
        self._child = child
        self._height = max(0, height)

    @property
    def height(self) -> int:
        return self._height

    def set_height(self, height: int) -> None:
        self._height = max(0, height)

    def child(self) -> Component:
        return self._child

    def invalidate(self) -> None:
        self._child.invalidate()

    def render(self, width: int) -> list[str]:
        raw = list(self._child.render(width))
        if len(raw) < self._height:
            return [*raw, *("" for _ in range(self._height - len(raw)))]
        if len(raw) > self._height:
            raw = raw[: self._height]
            if raw:
                raw[-1] = truncate_to_width(raw[-1], width)
        return raw
