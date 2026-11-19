"""全屏布局：历史滚动区 + 活动卡片区 + 状态栏 + 输入框。

帧行数恒等于 ``layout(rows)`` 给出的 ``rows``，输入框永远在最后一行。
这样渲染器的光标不变量（渲染结束光标停在内容最后一行）直接保证"输入框恒定
在终端最下侧"；宽度或高度变化由渲染器检测并全量重绘，历史内容按新宽度重折行。

区高度分配（``rows`` 固定）：

    history_viewport = rows - activity_height - status(1) - input_height

浮层（``set_overlay``）出现时占用活动区，用于 /models、/sessions 选择器。
"""

from __future__ import annotations

from braid_tui.components.fixed_height import FixedHeight
from braid_tui.components.status_bar import StatusBar
from braid_tui.layout import visible_width
from braid_tui.renderer import Component

__all__ = ["Screen"]


class Screen(Component):
    """把历史、活动、状态与输入组合成一帧固定高度画面。"""

    def __init__(
        self,
        *,
        history: Component,
        activity: Component,
        status: StatusBar,
        input: Component,
        input_height: int = 1,
    ) -> None:
        self._history = history
        self._activity = activity
        self._status = status
        self._input = input
        self._input_height = max(1, input_height)
        self._overlay: Component | None = None
        self._rows = 24
        self._activity_height = self._measure(activity)
        self._history_viewport = 1
        self._recompute()

    @staticmethod
    def _measure(component: Component, width: int = 80) -> int:
        if isinstance(component, FixedHeight):
            return component.height
        return len(component.render(width))

    # ---------------------------------------------------------------- 状态

    def layout(self, *, rows: int) -> None:
        """设置终端行数并重算历史视口高度。"""
        self._rows = max(4, rows)
        self._activity_height = self._measured_activity_height
        self._recompute()

    @property
    def _measured_activity_height(self) -> int:
        if isinstance(self._activity, FixedHeight):
            return self._activity.height
        return self._activity_height

    def set_overlay(self, overlay: Component | None) -> None:
        """设置/清除浮层；浮层占用活动区的位置。"""
        self._overlay = overlay

    def set_activity(self, activity: Component) -> None:
        """替换活动区组件（活动卡片数变化时调用）。"""
        self._activity = activity
        self._activity_height = self._measured_activity_height

    @property
    def overlay(self) -> Component | None:
        return self._overlay

    @property
    def status(self) -> StatusBar:
        return self._status

    @property
    def history_viewport(self) -> int:
        return self._history_viewport

    def invalidate(self) -> None:
        self._history.invalidate()
        self._activity.invalidate()
        self._status.invalidate()
        if hasattr(self._input, "invalidate"):
            self._input.invalidate()
        if self._overlay is not None:
            self._overlay.invalidate()

    # ---------------------------------------------------------------- 内部

    def _recompute(self) -> None:
        fixed = self._measured_activity_height + 1 + self._input_height
        self._history_viewport = max(1, self._rows - fixed)

    def _set_history_viewport(self) -> None:
        if isinstance(self._history, FixedHeight):
            self._history.set_height(self._history_viewport)
        elif hasattr(self._history, "update_layout"):
            self._history.update_layout(viewport_height=self._history_viewport)  # type: ignore[attr-defined]

    # ---------------------------------------------------------------- 渲染

    def render(self, width: int) -> list[str]:
        width = max(1, width)
        self._activity_height = self._measured_activity_height
        self._recompute()
        self._set_history_viewport()

        history_lines = list(self._history.render(width))
        # 历史区补齐到视口高度，帧行数才恒定。
        if len(history_lines) < self._history_viewport:
            history_lines.extend([""] * (self._history_viewport - len(history_lines)))
        elif len(history_lines) > self._history_viewport:
            history_lines = history_lines[: self._history_viewport]

        region = self._overlay if self._overlay is not None else self._activity
        activity_lines = list(region.render(width))
        activity_height = self._measured_activity_height
        if len(activity_lines) < activity_height:
            activity_lines.extend([""] * (activity_height - len(activity_lines)))
        elif len(activity_lines) > activity_height:
            activity_lines = activity_lines[:activity_height]

        status_lines = self._status.render(width)
        input_lines = list(self._input.render(width))
        if len(input_lines) < self._input_height:
            input_lines.extend([""] * (self._input_height - len(input_lines)))

        lines = [*history_lines, *activity_lines, *status_lines, *input_lines]
        # 防御：渲染器也会归一化，这里保证交给它之前每行不超宽。
        return [line if visible_width(line) <= width else line[:width] for line in lines][
            : self._rows
        ]
