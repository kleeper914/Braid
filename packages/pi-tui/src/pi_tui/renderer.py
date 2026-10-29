"""差分渲染器（S20 方案 A 的核心）。

对应上游 ``pi/packages/tui/src/tui-main-screen.ts`` 的 ``doRender`` 与
``tui.ts`` 的 ``Container``/``CURSOR_MARKER`` 机制，做了最小化裁剪（见模块
末尾「与上游的差异」）。

渲染模型
========

1. **组件树 → 逻辑帧**：``root.render(width)`` 产出整屏行（每行可见宽度
   ≤ ``width``，由 :func:`pi_tui.layout.wrap_text` / ``truncate_to_width``
   保证，渲染器再做一次防御性归一化）。
2. **逻辑帧 → 终端字节**：与上一帧逐行比较，找出 ``first_changed`` /
   ``last_changed``；只输出变更区间，用 ``\\x1b[2K`` 清行 + 内容 + ``\\r\\n``
   换行，整个输出包在 CSI 2026 同步输出（``\\x1b[?2026h`` … ``\\x1b[?2026l``）
   里，避免终端渲染到一半的中间态被用户看见。
3. **光标不变量**：每次渲染结束时终端光标停在"内容最后一行"（内容长度
   ≥ 终端高度时该行显示在屏幕底行，超出部分已进入 scrollback）。差分时
   光标移动全部用相对序列：向下 ``\\x1b[nB``（到屏幕底即止），需要更靠下
   时用 ``\\r\\n`` 推动滚动；向上 ``\\x1b[nA``，目标在屏幕顶之上（已滚出
   屏幕）则够不到 —— 触发全量重绘。

全量重绘触发条件（与上游一致）：首帧（不 clear）、宽度/高度变化（clear）、
``force``（clear）、变更行已滚出屏幕（clear）。

与上游 ``TuiMainScreen`` 的差异（PARITY P-79）
=============================================

- 没有 Kitty 图像、overlay 合成、主题色查询、Termux 特判、
  ``clearOnShrink``（收缩总是用局部清行，不整屏重绘）；
- 超宽行防御性截断并记 warning，而不是写 crash log 后抛异常；
- 渲染节流（上游 16ms 合帧）不内置：``render()`` 由调用方驱动，
  什么时候合帧是交互层的职责；
- ``CURSOR_MARKER`` 机制保留（``Input`` 组件需要），但 fake cursor
  （反色假光标）与 IME 焦点链不做。
"""

from __future__ import annotations

import logging
import shutil
import sys
from typing import Protocol, runtime_checkable

from pi_tui.layout import (
    SEGMENT_RESET,
    TAB_WIDTH,
    truncate_to_width,
    visible_width,
)

__all__ = [
    "CURSOR_MARKER",
    "Component",
    "FakeTerminal",
    "Renderer",
    "StdoutTerminal",
    "Terminal",
]

_logger = logging.getLogger(__name__)

#: 硬件光标标记（APC 序列，零宽）：聚焦的 :class:`~pi_tui.components.input.Input`
#: 在光标位置输出它，渲染器找到后剥离并把终端光标定位过去（上游 ``CURSOR_MARKER``）。
CURSOR_MARKER = "\x1b_pi:c\x07"

_SYNC_BEGIN = "\x1b[?2026h"
_SYNC_END = "\x1b[?2026l"
_CLEAR_SCREEN = "\x1b[2J\x1b[H"
_HIDE_CURSOR = "\x1b[?25l"
_SHOW_CURSOR = "\x1b[?25h"


@runtime_checkable
class Component(Protocol):
    """渲染组件协议：给定视口宽度，产出整屏逻辑行。"""

    def render(self, width: int) -> list[str]:
        """渲染为行数组；每行可见宽度必须 ≤ ``width``。"""
        ...

    def invalidate(self) -> None:
        """丢弃渲染缓存（文本/宽度变化时由调用方触发）。"""
        ...


@runtime_checkable
class Terminal(Protocol):
    """终端抽象：写入字节 + 尺寸。测试注入 :class:`FakeTerminal`。"""

    def write(self, data: str) -> None:
        """把字节写到终端（同步、有序）。"""
        ...

    @property
    def columns(self) -> int:
        """视口列数。"""
        ...

    @property
    def rows(self) -> int:
        """视口行数。"""
        ...


class FakeTerminal:
    """内存终端：捕获全部写入，尺寸可变（模拟 resize）。

    测试帧断言用 :attr:`output`；``reset_output()`` 只清写入记录、不动尺寸，
    便于逐帧检查"这一帧写了多少字节"。
    """

    def __init__(self, columns: int = 80, rows: int = 24) -> None:
        self._columns = columns
        self._rows = rows
        self.writes: list[str] = []

    def write(self, data: str) -> None:
        self.writes.append(data)

    @property
    def columns(self) -> int:
        return self._columns

    @property
    def rows(self) -> int:
        return self._rows

    @property
    def output(self) -> str:
        return "".join(self.writes)

    def resize(self, columns: int, rows: int) -> None:
        self._columns = columns
        self._rows = rows

    def reset_output(self) -> None:
        self.writes.clear()


class StdoutTerminal:
    """真实 stdout 终端：尺寸取 ``COLUMNS``/``LINES`` 环境变量或 tty 探测。

    非 tty（管道）时 ``shutil.get_terminal_size`` 回退 (80, 24)。ANSI 支持
    检测只覆盖 macOS/Linux；Windows 不在本切片支持范围（PLAN S20 坑位表）。
    """

    def write(self, data: str) -> None:
        sys.stdout.write(data)
        sys.stdout.flush()

    @property
    def columns(self) -> int:
        size = shutil.get_terminal_size()
        return size.columns

    @property
    def rows(self) -> int:
        size = shutil.get_terminal_size()
        return size.lines


class Renderer:
    """差分渲染器：维护上一帧，把组件树的变化以最小 ANSI 输出写到终端。

    用法::

        renderer = Renderer(terminal)
        renderer.render(root)          # 首帧：全量写出
        text.set_text("hello!")        # 组件变化
        renderer.render(root)          # 差分：只写变化的行
        renderer.render(root)          # 幂等：这次不产生任何输出

    契约（PLAN S20）：

    - 帧输出幂等：同样状态渲染两次，第二次返回空串；
    - resize 后正确重排（全量重绘，不丢内容）；
    - 宽字符/emoji 不破坏列对齐（归一化按可见宽度截断）；
    - 组件滚动（ScrollView 改变 scrollTop）只产生局部 diff，不触发全量重绘。
    """

    def __init__(self, terminal: Terminal) -> None:
        self._terminal = terminal
        self._previous_lines: list[str] = []
        self._previous_width = 0
        self._previous_height = 0
        #: 终端光标当前所在的内容行（渲染不变量：结束时 = 内容最后一行）。
        self._cursor_row = 0
        self._full_renders = 0
        self._last_cursor_target: tuple[int, int] | None = None
        self._cursor_visible = True

    # ------------------------------------------------------------------ 只读状态

    @property
    def frame(self) -> list[str]:
        """当前逻辑帧（上一次渲染的行数组副本，测试帧快照用）。"""
        return list(self._previous_lines)

    @property
    def full_renders(self) -> int:
        """自构造以来的全量重绘次数（差分效率的观测量）。"""
        return self._full_renders

    # ------------------------------------------------------------------ 主入口

    def render(self, root: Component, *, force: bool = False) -> str:
        """渲染一帧，返回写入终端的字节串（同时已写入 ``terminal``）。

        ``force=True`` 丢弃全部历史状态做全量重绘（clear 屏幕）。
        """
        if force:
            self._reset()
        width = self._terminal.columns
        height = self._terminal.rows
        new_lines = [self._normalize(line, width) for line in root.render(width)]
        cursor_pos = self._extract_cursor(new_lines, height)

        first_render = self._previous_width == 0
        width_changed = self._previous_width != 0 and self._previous_width != width
        height_changed = self._previous_height != 0 and self._previous_height != height
        if force:
            output = self._full_render(new_lines, clear=True)
        elif first_render:
            output = self._full_render(new_lines, clear=False)
        elif width_changed or height_changed:
            output = self._full_render(new_lines, clear=True)
        else:
            output = self._diff_render(new_lines, height)

        self._terminal.write(output)
        self._position_cursor(cursor_pos, len(new_lines), dirty=bool(output))
        return output

    def reset(self) -> None:
        """丢弃差分历史（下一次渲染退化为首帧全量）。"""
        self._reset()

    def _reset(self) -> None:
        self._previous_lines = []
        self._previous_width = 0
        self._previous_height = 0
        self._cursor_row = 0
        self._last_cursor_target = None

    # ------------------------------------------------------------------ 归一化

    def _normalize(self, line: str, width: int) -> str:
        """防御性归一化：tab 展开、剥换行控制符、超宽截断、行尾 SGR 重置。"""
        if not line:
            return SEGMENT_RESET
        normalized = line.replace("\t", " " * TAB_WIDTH).replace("\r", " ").replace("\n", " ")
        if visible_width(normalized) > width:
            # 上游在这里抛异常并写 crash log；最小版选择截断 + warning：
            # 渲染器崩溃会把用户的终端留在 raw 状态，代价高于一行截断。
            _logger.warning("渲染行宽 %d 超过终端宽度 %d，已截断", visible_width(normalized), width)
            normalized = truncate_to_width(normalized, width)
        return normalized + SEGMENT_RESET

    # ------------------------------------------------------------------ 光标标记

    def _extract_cursor(self, lines: list[str], height: int) -> tuple[int, int] | None:
        """从帧尾 ``height`` 行内找 CURSOR_MARKER，剥离并返回 (row, col)。"""
        top = max(0, len(lines) - height)
        for row in range(len(lines) - 1, top - 1, -1):
            line = lines[row]
            index = line.find(CURSOR_MARKER)
            if index == -1:
                continue
            col = visible_width(line[:index])
            lines[row] = line[:index] + line[index + len(CURSOR_MARKER) :]
            return (row, col)
        return None

    def _position_cursor(
        self,
        cursor_pos: tuple[int, int] | None,
        total_lines: int,
        *,
        dirty: bool,
    ) -> None:
        """渲染后把硬件光标定位到 CURSOR_MARKER 处（Input 的可见光标/IME）。

        帧里有 marker → 显示并定位硬件光标；没有 → 隐藏。
        幂等性：目标与上次相同且主输出为空（光标没被移动过）时不产生输出；
        主输出非空时光标必然被移动过，必须重新定位。
        """
        if cursor_pos is None or total_lines <= 0:
            if self._cursor_visible:
                self._terminal.write(_HIDE_CURSOR)
                self._cursor_visible = False
                self._last_cursor_target = None
            return
        row, col = cursor_pos
        if self._last_cursor_target == (row, col) and not dirty:
            return
        parts: list[str] = ["\r"]
        delta = row - self._cursor_row
        if delta > 0:
            parts.append(f"\x1b[{delta}B")
        elif delta < 0:
            parts.append(f"\x1b[{-delta}A")
        if col > 0:
            parts.append(f"\x1b[{col + 1}G")
        parts.append(_SHOW_CURSOR)
        self._cursor_visible = True
        self._terminal.write("".join(parts))
        self._cursor_row = row
        self._last_cursor_target = (row, col)

    # ------------------------------------------------------------------ 全量重绘

    def _full_render(self, new_lines: list[str], *, clear: bool) -> str:
        """全量重绘：从屏幕光标处（或清屏后从 0,0）写出全部行。"""
        self._full_renders += 1
        parts: list[str] = [_SYNC_BEGIN]
        if clear:
            parts.append(_CLEAR_SCREEN)
        else:
            parts.append("\r")  # 回到当前行行首（调用方保证光标在可用行上）
        for i, line in enumerate(new_lines):
            if i > 0:
                parts.append("\r\n")
            parts.append(line)
        parts.append(_SYNC_END)
        self._commit(new_lines)
        self._cursor_row = max(0, len(new_lines) - 1)
        return "".join(parts)

    # ------------------------------------------------------------------ 差分渲染

    def _diff_render(self, new_lines: list[str], height: int) -> str:
        """与上一帧比较，输出最小变更；无变更返回空串（幂等契约）。"""
        previous = self._previous_lines
        first_changed, last_changed = _changed_range(previous, new_lines)
        appended = len(new_lines) > len(previous)
        if appended:
            if first_changed == -1:
                first_changed = len(previous)
            last_changed = len(new_lines) - 1

        if first_changed == -1:
            return ""  # 幂等：内容完全一致

        if first_changed >= len(new_lines):
            return self._shrink_render(new_lines, height)

        # 变更行已滚出屏幕（在硬件光标 height 行之外）→ 差分够不到，全量重绘。
        if self._cursor_row - first_changed > height - 1:
            return self._full_render(new_lines, clear=True)

        return self._partial_render(new_lines, first_changed, last_changed, height)

    def _partial_render(
        self,
        new_lines: list[str],
        first_changed: int,
        last_changed: int,
        height: int,
    ) -> str:
        """写出 [first_changed, last_changed] 区间，处理尾部收缩。"""
        previous = self._previous_lines
        pure_append = len(new_lines) > len(previous) and first_changed == len(previous)
        # 纯追加时光标先移到旧内容最后一行，再 \r\n 进入第一个新行。
        move_target = first_changed - 1 if pure_append and first_changed > 0 else first_changed
        if move_target < 0:
            move_target = 0

        parts: list[str] = [_SYNC_BEGIN]
        parts.extend(self._move_to(move_target, height))
        parts.append("\r\n" if pure_append and first_changed > 0 else "\r")

        render_end = min(last_changed, len(new_lines) - 1)
        for i in range(first_changed, render_end + 1):
            if i > first_changed:
                parts.append("\r\n")
            parts.append("\x1b[2K")
            parts.append(new_lines[i])
        end_cursor_row = render_end if render_end >= 0 else 0

        # 尾部收缩：旧帧多出来的行逐行清空并回到内容尾。
        extra = len(previous) - len(new_lines)
        if extra > 0:
            if end_cursor_row < len(new_lines) - 1:
                parts.append(f"\x1b[{len(new_lines) - 1 - end_cursor_row}B")
                end_cursor_row = len(new_lines) - 1
            for _ in range(extra):
                parts.append("\r\n\x1b[2K")
            parts.append(f"\x1b[{extra}A")
            end_cursor_row = len(new_lines) - 1

        parts.append(_SYNC_END)
        self._commit(new_lines)
        self._cursor_row = max(0, end_cursor_row)
        return "".join(parts)

    def _shrink_render(self, new_lines: list[str], height: int) -> str:
        """所有变更都在删除区（first_changed ≥ 新帧长度）：只清多余行。"""
        previous = self._previous_lines
        target = max(0, len(new_lines) - 1)
        if self._cursor_row - target > height - 1:
            # 目标行滚出屏幕，局部清行够不到。
            return self._full_render(new_lines, clear=True)
        extra = len(previous) - len(new_lines)
        parts: list[str] = [_SYNC_BEGIN]
        parts.extend(self._move_to(target, height))
        parts.append("\r")
        for i in range(extra):
            parts.append("\x1b[2K")
            if i < extra - 1:
                parts.append("\x1b[1B")  # B 不滚动，避免把可见内容推进 scrollback
        move_back = max(0, extra - 1)
        if move_back > 0:
            parts.append(f"\x1b[{move_back}A")
        parts.append(_SYNC_END)
        self._commit(new_lines)
        self._cursor_row = target
        return "".join(parts)

    def _move_to(self, target_row: int, height: int) -> list[str]:
        """把光标从 ``self._cursor_row`` 移到 ``target_row``（内容坐标）。

        向下超出屏幕底时用 ``\\r\\n`` 推动滚动（内容进入 scrollback）；
        向上超出屏幕顶（调用方已保证不会）走全量重绘。
        """
        delta = target_row - self._cursor_row
        if delta == 0:
            return []
        if delta > 0:
            on_screen = min(delta, height - 1)
            parts = [f"\x1b[{on_screen}B"] if on_screen > 0 else []
            scroll = delta - on_screen
            if scroll > 0:
                parts.append("\r\n" * scroll)
            self._cursor_row = target_row
            return parts
        parts = [f"\x1b[{-delta}A"]
        self._cursor_row = target_row
        return parts

    def _commit(self, new_lines: list[str]) -> None:
        self._previous_lines = new_lines
        self._previous_width = self._terminal.columns
        self._previous_height = self._terminal.rows


def _changed_range(previous: list[str], new: list[str]) -> tuple[int, int]:
    """返回首/末变更行索引；完全一致返回 (-1, -1)。

    对应上游 ``doRender`` 的 firstChanged/lastChanged 扫描。
    """
    first = -1
    last = -1
    for i in range(max(len(previous), len(new))):
        old_line = previous[i] if i < len(previous) else ""
        new_line = new[i] if i < len(new) else ""
        if old_line != new_line:
            if first == -1:
                first = i
            last = i
    return first, last
