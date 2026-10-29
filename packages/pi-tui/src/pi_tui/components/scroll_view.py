"""滚动视口（对应上游 ``components/scroll-view.ts`` 的最小子集）。

上游的视口高度由布局引擎（``layout.ts``）计算后经 ``updateLayout`` 注入；
本切片没有布局引擎（PLAN 交付物只到"组件"层），视口高度是构造参数，
``update_layout`` 保留给 resize 场景。滚动语义对齐上游：

- ``scroll_to`` 钳制到 ``[0, content - viewport]``；
- ``follow_end=True`` 时内容增长自动贴底；
- render 输出**恒定** viewport_height 行（不足补空行）——这正是
  "滚动不触发全量重绘"的前提：改 scrollTop 只改变视口内的行，
  帧行数不变，渲染器走纯行 diff。

未做（PARITY P-82）：滚动条、overscroll 链、鼠标滚轮事件、
``scrollbarHideDelay`` 瞬态滚动条。
"""

from __future__ import annotations

from pi_tui.renderer import Component

__all__ = ["ScrollView"]


class ScrollView:
    """单子组件的垂直滚动视口。"""

    def __init__(
        self,
        child: Component,
        *,
        viewport_height: int = 10,
        follow_end: bool = False,
    ) -> None:
        self._child = child
        self._viewport_height = viewport_height
        self._follow_end = follow_end
        self._scroll_top = 0
        self._content_height = 0

    # ------------------------------------------------------------------ 状态

    @property
    def scroll_top(self) -> int:
        return self._scroll_top

    @property
    def viewport_height(self) -> int:
        return self._viewport_height

    @property
    def content_height(self) -> int:
        return self._content_height

    @property
    def follow_end(self) -> bool:
        return self._follow_end

    def scroll_to(self, top: int) -> None:
        """滚动到 ``top``（钳制到合法区间）。"""
        self._scroll_top = self._clamp(top)

    def scroll_by(self, lines: int) -> int:
        """相对滚动；返回实际滚动的行数。"""
        target = self._clamp(self._scroll_top + lines)
        moved = target - self._scroll_top
        self._scroll_top = target
        return moved

    def scroll_to_start(self) -> None:
        self._scroll_top = 0

    def scroll_to_end(self) -> None:
        self._scroll_top = self._max_scroll_top()

    def update_layout(self, *, viewport_height: int | None = None) -> None:
        """resize / 视口变化时调整；follow_end 模式下重新贴底。"""
        if viewport_height is not None:
            self._viewport_height = max(1, viewport_height)
        if self._follow_end:
            self._scroll_top = self._max_scroll_top()
        else:
            self._scroll_top = self._clamp(self._scroll_top)

    # ------------------------------------------------------------------ 渲染

    def render(self, width: int) -> list[str]:
        lines = self._child.render(width)
        self._content_height = len(lines)
        if self._follow_end:
            self._scroll_top = self._max_scroll_top()
        else:
            self._scroll_top = self._clamp(self._scroll_top)
        top = self._scroll_top
        visible = lines[top : top + self._viewport_height]
        # 恒定行数：不足视口补空行（帧 diff 的稳定性契约）。
        while len(visible) < self._viewport_height:
            visible.append("")
        return visible

    def invalidate(self) -> None:
        self._child.invalidate()

    # ------------------------------------------------------------------ 内部

    def _max_scroll_top(self) -> int:
        return max(0, self._content_height - self._viewport_height)

    def _clamp(self, top: int) -> int:
        return max(0, min(self._max_scroll_top(), top))
