"""单行输入组件。

支持：插入/退格/前向删除、左右移动、Home/End、回车提交、转义回调。
光标用 ``CURSOR_MARKER``（APC 零宽序列）标记，渲染器负责把硬件光标定位过去。

字符宽度按 codepoint 处理（Python 无 grapheme 分段器，组合输入法输入的附标字符
会被当作独立 codepoint 编辑，显示宽度仍是 0——列对齐不受影响）。
"""

from __future__ import annotations

from collections.abc import Callable

from braid_tui.layout import (
    ansi_code_length,
    char_width,
    pad_to_width,
    truncate_to_width,
    visible_width,
)
from braid_tui.renderer import CURSOR_MARKER

__all__ = ["Input"]


class Input:
    """单行文本输入，聚焦时在光标位置输出 CURSOR_MARKER。"""

    def __init__(
        self,
        *,
        prompt: str = "> ",
        placeholder: str = "",
        focused: bool = False,
    ) -> None:
        self._value = ""
        #: 光标位置（codepoint 索引，0 ≤ cursor ≤ len(value)）。
        self._cursor = 0
        self._prompt = prompt
        self._placeholder = placeholder
        self.focused = focused
        self.on_submit: Callable[[str], None] | None = None
        self.on_escape: Callable[[], None] | None = None

    # ------------------------------------------------------------------ 状态

    @property
    def value(self) -> str:
        return self._value

    @property
    def cursor(self) -> int:
        return self._cursor

    def set_value(self, value: str, *, cursor: int | None = None) -> None:
        """整体赋值。

        ``cursor=None``（默认）沿用旧语义：把旧光标钳到新长度，不主动移动；
        显式给 ``cursor`` 时按给定 codepoint 索引落位并钳制到 ``[0, len]``。
        补全这类"文本与光标必须一起变"的场景应传 ``cursor``，或直接用
        :meth:`replace_before_cursor`。
        """
        self._value = value
        if cursor is None:
            self._cursor = min(self._cursor, len(value))
        else:
            self._cursor = max(0, min(cursor, len(value)))

    def replace_before_cursor(self, count: int, text: str) -> None:
        """替换光标前 ``count`` 个字符为 ``text``，光标落在插入文本末尾。

        语义取自 prompt_toolkit 的 ``Completion(start_position=-count)``：
        "先删后插"让光标位置由替换结果推导，而不是调用方手算。``count``
        超过实际可用字符时按可用数钳制，不会对光标之前的行首内容越界删除。
        """
        count = max(0, min(count, self._cursor))
        before = self._value[: self._cursor - count]
        after = self._value[self._cursor :]
        self._value = before + text + after
        self._cursor = len(before) + len(text)

    def clear(self) -> None:
        self._value = ""
        self._cursor = 0

    # ------------------------------------------------------------------ 键盘

    def handle_input(self, data: str) -> None:
        """消费一段原始终端输入（raw mode 下逐键调用）。

        返回键（``\\r``）提交、裸 ``\\x1b`` 走 escape 回调、``\\x7f``/``\\x08``
        退格、``\\x1b[3~`` 前向删除、方向/Home/End 移动光标；其余转义序列
        忽略；可打印字符插入。
        """
        if data in ("\r", "\n"):
            if self.on_submit is not None:
                self.on_submit(self._value)
            return
        if data == "\x1b":
            if self.on_escape is not None:
                self.on_escape()
            return
        if data in ("\x7f", "\x08"):  # backspace
            if self._cursor > 0:
                self._value = self._value[: self._cursor - 1] + self._value[self._cursor :]
                self._cursor -= 1
            return
        if data == "\x1b[3~":  # delete（前向）
            if self._cursor < len(self._value):
                self._value = self._value[: self._cursor] + self._value[self._cursor + 1 :]
            return
        if data == "\x1b[D":  # left
            self._cursor = max(0, self._cursor - 1)
            return
        if data == "\x1b[C":  # right
            self._cursor = min(len(self._value), self._cursor + 1)
            return
        if data in ("\x1b[H", "\x1b[1~"):  # home
            self._cursor = 0
            return
        if data in ("\x1b[F", "\x1b[4~"):  # end
            self._cursor = len(self._value)
            return
        if data.startswith("\x1b"):
            return  # 其余转义序列（功能键、修饰键）不消费
        if data.strip() or data == " ":
            self._value = self._value[: self._cursor] + data + self._value[self._cursor :]
            self._cursor += len(data)

    # ------------------------------------------------------------------ 渲染

    def render(self, width: int) -> list[str]:
        if self._value:
            display = self._prompt + self._value
            cursor_index = len(self._prompt) + self._cursor
        else:
            placeholder = self._placeholder
            styled = f"\x1b[90m{placeholder}\x1b[39m" if placeholder else ""
            display = self._prompt + styled
            cursor_index = len(self._prompt)
        line = self._render_line(display, cursor_index, width)
        return [pad_to_width(line, width)]

    def invalidate(self) -> None:
        return  # 无缓存

    def _render_line(self, display: str, cursor_index: int, width: int) -> str:
        """带水平滚动的单行渲染：窗口保证光标可见，marker 插在光标前。

        滚动按可见列计算，起点对齐到字符边界：2 列的宽字符不会被切成
        两半（那会让后半以 1 列错位显示）。
        """
        cursor_col = visible_width(display[:cursor_index])
        if cursor_col < width:
            dropped = 0
        else:
            # 光标在窗口外：右对齐窗口，让光标落在最后一列。
            dropped = _window_start_index(display, cursor_col - (width - 1))
        prefix = display[dropped:cursor_index]
        suffix = display[cursor_index:]
        line = prefix + (CURSOR_MARKER if self.focused else "") + suffix
        if visible_width(line) > width:
            line = truncate_to_width(line, width)
        return line


def _window_start_index(display: str, target_col: int) -> int:
    """累计可见宽度首次越过 ``target_col`` 的 codepoint 索引（字符边界）。

    ANSI 序列零宽直接跳过；宽字符跨越边界时整个保留（从它开始）。
    """
    col = 0
    i = 0
    while i < len(display):
        ch = display[i]
        if ch == "\x1b":
            length = ansi_code_length(display, i)
            if length > 0:
                i += length
                continue
        w = char_width(ch)
        if col + w > target_col:
            return i
        col += w
        i += 1
    return i
