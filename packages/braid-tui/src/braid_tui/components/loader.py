"""加载指示器。

动画由调用方通过 ``advance()`` 驱动（事件循环 / 测试手动 tick），保证确定性：
渲染库不拥有定时器，谁拥有帧率谁负责推进。
"""

from __future__ import annotations

from collections.abc import Sequence

from braid_tui.components.text import Text

__all__ = ["DEFAULT_FRAMES", "Loader"]

#: 盲文 spinner（十帧）。
DEFAULT_FRAMES: tuple[str, ...] = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")


class Loader(Text):
    """spinner + 消息的单行指示器；渲染时上方多留一个空行。"""

    def __init__(
        self,
        message: str = "Loading...",
        *,
        frames: Sequence[str] = DEFAULT_FRAMES,
        padding_x: int = 1,
        padding_y: int = 0,
    ) -> None:
        # Loader 自身管理文本，padding_y 固定 0（上方空行由 render 补）。
        super().__init__("", padding_x=padding_x, padding_y=padding_y)
        self._frames: tuple[str, ...] = tuple(frames) if frames else DEFAULT_FRAMES
        self._frame_index = 0
        self._message = message
        self._update()

    def set_message(self, message: str) -> None:
        if message == self._message:
            return
        self._message = message
        self._update()

    def advance(self) -> None:
        """推进到下一帧（由调用方驱动）。"""
        self._frame_index = (self._frame_index + 1) % len(self._frames)
        self._update()

    def invalidate(self) -> None:
        super().invalidate()
        self._update()

    def render(self, width: int) -> list[str]:
        return ["", *super().render(width)]

    def _update(self) -> None:
        frame = self._frames[self._frame_index]
        prefix = f"{frame} " if frame else ""
        self.set_text(prefix + self._message)
