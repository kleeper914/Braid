"""工具输出的截断：两条独立上限，谁先到谁生效。

这个文件里没有任何 I/O，全是纯函数，所以它的
测试不需要临时目录、不需要事件循环，也不该有失败路径之外的分支。

## 为什么是"行数 + 字节"两条线

- 只按行数限：一行 200KB 的压缩产物（minified JS、单行 JSON）照样能把上下文撑爆；
- 只按字节限：可能出现"看起来只有 3 行"但每行都很长的情况，模型读起来仍然费劲。

两条线同时生效，取先触发的那一条，并把"被哪条线截断"写进 :class:`TruncationResult`：
调用方据此给出不同的继续提示（``offset=<n>`` 对应行数，``<n>KB limit`` 对应字节）。

## 三条硬规则

1. **不返回半行**（唯一的例外是 :func:`truncate_tail` 的单行超限：那时整段输出只有
   一行，不切开就等于什么都不给）。
2. **字节按 UTF-8 计**，不按字符计。``len("中")`` 是 1，但它是 3 个字节；用字符数
   当字节数，中文文件会被放行到实际限制的三倍。
3. **首行超限时返回空内容并置位**，让调用方给出 ``sed`` 回退命令。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from braid_ai.types import JsonValue

#: 单次工具输出最多返回的行数。
DEFAULT_MAX_LINES: Final[int] = 2000
#: 单次工具输出最多返回的字节数（50KB）。
DEFAULT_MAX_BYTES: Final[int] = 50 * 1024
#: grep 匹配行的最大字符数；超出的部分被替换成 ``... [truncated]``。
GREP_MAX_LINE_LENGTH: Final[int] = 500

#: 被哪条上限截断。``None`` 表示没有截断。
type TruncatedBy = Literal["lines", "bytes"]


@dataclass(slots=True, frozen=True)
class TruncationResult:
    """一次截断的完整账目：输入多大、输出多大、被谁截断、是否需要继续提示。

    ``output_lines`` 是**完整行**的数量；``last_line_partial`` 只在
    :func:`truncate_tail` 遇到"最后一行本身就超字节上限"时为真。
    """

    content: str
    truncated: bool
    truncated_by: TruncatedBy | None
    total_lines: int
    total_bytes: int
    output_lines: int
    output_bytes: int
    last_line_partial: bool
    first_line_exceeds_limit: bool
    max_lines: int
    max_bytes: int

    def to_details(self) -> dict[str, JsonValue]:
        """转成可以塞进 ``AgentToolResult.details`` 的结构。

        键名用 ``snake_case``：``details`` 是 Python 侧的 UI/程序化调用契约，
        不经过 wire 映射，与内部字段同名比翻译成 ``camelCase`` 更不容易写错。
        """
        return {
            "content": self.content,
            "truncated": self.truncated,
            "truncated_by": self.truncated_by,
            "total_lines": self.total_lines,
            "total_bytes": self.total_bytes,
            "output_lines": self.output_lines,
            "output_bytes": self.output_bytes,
            "last_line_partial": self.last_line_partial,
            "first_line_exceeds_limit": self.first_line_exceeds_limit,
            "max_lines": self.max_lines,
            "max_bytes": self.max_bytes,
        }


def byte_length(text: str) -> int:
    """UTF-8 字节数。截断的所有上限都以它为准。"""
    return len(text.encode("utf-8"))


def split_lines_for_counting(content: str) -> list[str]:
    """按 ``\\n`` 切行，去掉结尾换行造成的空串。

    ``"a\\nb\\n"`` 是 2 行不是 3 行；``""`` 是 0 行不是 1 行。尾部连续换行会留下
    空行，因为那确实是文件里的空行。
    """
    if not content:
        return []
    lines = content.split("\n")
    if content.endswith("\n"):
        lines.pop()
    return lines


def format_size(size: int) -> str:
    """人类可读的字节数：``512B``、``1.5KB``、``2.0MB``。"""
    if size < 1024:
        return f"{size}B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f}KB"
    return f"{size / (1024 * 1024):.1f}MB"


def truncate_head(
    content: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> TruncationResult:
    """保留**开头**，用于文件读取。

    首行本身就超字节上限时返回空内容并置 ``first_line_exceeds_limit``：这时任何
    "前 N 个字节"都不是完整行，读出来也没法解释。调用方应当引导模型改用 ``bash``
    的单行切片命令。
    """
    total_bytes = byte_length(content)
    lines = split_lines_for_counting(content)
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return TruncationResult(
            content=content,
            truncated=False,
            truncated_by=None,
            total_lines=total_lines,
            total_bytes=total_bytes,
            output_lines=total_lines,
            output_bytes=total_bytes,
            last_line_partial=False,
            first_line_exceeds_limit=False,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    if lines and byte_length(lines[0]) > max_bytes:
        return TruncationResult(
            content="",
            truncated=True,
            truncated_by="bytes",
            total_lines=total_lines,
            total_bytes=total_bytes,
            output_lines=0,
            output_bytes=0,
            last_line_partial=False,
            first_line_exceeds_limit=True,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    kept: list[str] = []
    kept_bytes = 0
    truncated_by: TruncatedBy = "lines"
    for index, line in enumerate(lines):
        if index >= max_lines:
            break
        # 行与行之间的分隔符也要占一个字节，否则 2000 行会超出上限 1999 字节。
        line_bytes = byte_length(line) + (1 if index > 0 else 0)
        if kept_bytes + line_bytes > max_bytes:
            truncated_by = "bytes"
            break
        kept.append(line)
        kept_bytes += line_bytes

    output = "\n".join(kept)
    return TruncationResult(
        content=output,
        truncated=True,
        truncated_by=truncated_by,
        total_lines=total_lines,
        total_bytes=total_bytes,
        output_lines=len(kept),
        output_bytes=byte_length(output),
        last_line_partial=False,
        first_line_exceeds_limit=False,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )


def truncate_tail(
    content: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> TruncationResult:
    """保留**结尾**，用于命令输出（错误和最终结果都在尾部）。

    与 :func:`truncate_head` 的唯一不对称：当"最后一行自身"就超过字节上限时，
    取它的末尾若干字节并置 ``last_line_partial``。命令行工具经常把最关键的信息
    （一条超长的报错、一段压缩 JSON）放在最后一行，整行丢掉比给半行更糟。
    """
    total_bytes = byte_length(content)
    lines = split_lines_for_counting(content)
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return TruncationResult(
            content=content,
            truncated=False,
            truncated_by=None,
            total_lines=total_lines,
            total_bytes=total_bytes,
            output_lines=total_lines,
            output_bytes=total_bytes,
            last_line_partial=False,
            first_line_exceeds_limit=False,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    kept: list[str] = []
    kept_bytes = 0
    truncated_by: TruncatedBy = "lines"
    last_line_partial = False

    for index in range(len(lines) - 1, -1, -1):
        if len(kept) >= max_lines:
            break
        line = lines[index]
        line_bytes = byte_length(line) + (1 if kept else 0)
        if kept_bytes + line_bytes > max_bytes:
            truncated_by = "bytes"
            if not kept:
                partial = truncate_string_to_bytes_from_end(line, max_bytes)
                kept.insert(0, partial)
                kept_bytes = byte_length(partial)
                last_line_partial = True
            break
        kept.insert(0, line)
        kept_bytes += line_bytes

    output = "\n".join(kept)
    return TruncationResult(
        content=output,
        truncated=True,
        truncated_by=truncated_by,
        total_lines=total_lines,
        total_bytes=total_bytes,
        output_lines=len(kept),
        output_bytes=byte_length(output),
        last_line_partial=last_line_partial,
        first_line_exceeds_limit=False,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )


def clip_tail(
    content: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> str:
    """把一段命令输出收成尾部若干行，并在开头注明丢了多少。

    ``verify`` 与 ``format`` 都需要"给模型看一小段命令输出"。截断本身由
    :func:`truncate_tail` 做，这里只负责补那句"你看到的是最后 N 行"——
    两个工具各写一遍，注明的措辞迟早会不一致。
    """
    result = truncate_tail(content, max_lines=max_lines, max_bytes=max_bytes)
    if not result.truncated:
        return result.content
    return (
        f"[... showing the last {result.output_lines} lines of {result.total_lines} ...]\n"
        f"{result.content}"
    )


def truncate_middle(
    content: str,
    *,
    max_lines: int = DEFAULT_MAX_LINES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> TruncationResult:
    """保留**开头与结尾**，丢掉中间，用于外部工具结果。

    为什么两头都留：一次外部调用的开头通常是"这是什么"（查询条件、结果表头），
    结尾通常是"结论"（汇总、最后一条错误），中间才是重复的长列表。只留尾部会让
    模型看不出结果的结构，只留头部会让它看不到结论。

    预算按两半分配：行数与字节各一半给开头，另一半给结尾。结尾一侧沿用
    :func:`truncate_tail` 的例外——最后一行自身超过一半预算时取它的末尾若干字节，
    并置 ``last_line_partial``。

    首行本身就超过一半字节预算时返回空内容并置 ``first_line_exceeds_limit``：
    这时连"结果长什么样"都表达不了，调用方应当引导模型去读完整输出文件。
    """
    total_bytes = byte_length(content)
    lines = split_lines_for_counting(content)
    total_lines = len(lines)

    if total_lines <= max_lines and total_bytes <= max_bytes:
        return TruncationResult(
            content=content,
            truncated=False,
            truncated_by=None,
            total_lines=total_lines,
            total_bytes=total_bytes,
            output_lines=total_lines,
            output_bytes=total_bytes,
            last_line_partial=False,
            first_line_exceeds_limit=False,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    if lines and byte_length(lines[0]) > max_bytes // 2:
        return TruncationResult(
            content="",
            truncated=True,
            truncated_by="bytes",
            total_lines=total_lines,
            total_bytes=total_bytes,
            output_lines=0,
            output_bytes=0,
            last_line_partial=False,
            first_line_exceeds_limit=True,
            max_lines=max_lines,
            max_bytes=max_bytes,
        )

    head_line_budget = max_lines // 2
    tail_line_budget = max_lines - head_line_budget
    head_byte_budget = max_bytes // 2
    tail_byte_budget = max_bytes - head_byte_budget

    head: list[str] = []
    head_bytes = 0
    truncated_by: TruncatedBy = "lines"
    for index, line in enumerate(lines):
        if len(head) >= head_line_budget:
            break
        line_bytes = byte_length(line) + (1 if index > 0 else 0)
        if head_bytes + line_bytes > head_byte_budget:
            truncated_by = "bytes"
            break
        head.append(line)
        head_bytes += line_bytes

    tail: list[str] = []
    tail_bytes = 0
    last_line_partial = False
    for index in range(len(lines) - 1, -1, -1):
        if len(tail) >= tail_line_budget:
            break
        line = lines[index]
        line_bytes = byte_length(line) + (1 if tail else 0)
        if tail_bytes + line_bytes > tail_byte_budget:
            truncated_by = "bytes"
            if not tail:
                partial = truncate_string_to_bytes_from_end(line, tail_byte_budget)
                tail.insert(0, partial)
                tail_bytes = byte_length(partial)
                last_line_partial = True
            break
        tail.insert(0, line)
        tail_bytes += line_bytes

    keeplines = [*head, *tail]
    output = "\n".join(keeplines)
    return TruncationResult(
        content=output,
        truncated=True,
        truncated_by=truncated_by,
        total_lines=total_lines,
        total_bytes=total_bytes,
        output_lines=len(keeplines),
        output_bytes=byte_length(output),
        last_line_partial=last_line_partial,
        first_line_exceeds_limit=False,
        max_lines=max_lines,
        max_bytes=max_bytes,
    )


def truncate_string_to_bytes_from_end(text: str, max_bytes: int) -> str:
    """从尾部截到不超过 ``max_bytes`` 个 UTF-8 字节，且不切开字符。"""
    if byte_length(text) <= max_bytes:
        return text
    raw = text.encode("utf-8")
    start = len(raw) - max_bytes
    # 0b10xxxxxx 是 UTF-8 的续字节，不是字符起点：往后挪到下一个字符边界。
    while start < len(raw) and (raw[start] & 0xC0) == 0x80:
        start += 1
    return raw[start:].decode("utf-8")


def truncate_line(
    line: str,
    max_chars: int = GREP_MAX_LINE_LENGTH,
) -> tuple[str, bool]:
    """把单行截到 ``max_chars`` 个字符，返回 ``(文本, 是否截断)``。

    只用于 grep 的匹配行：一行的前半段通常就够模型判断"这是不是我要找的地方"，
    真要看全文它会用 ``read``。
    """
    if len(line) <= max_chars:
        return line, False
    return f"{line[:max_chars]}... [truncated]", True


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_LINES",
    "GREP_MAX_LINE_LENGTH",
    "TruncatedBy",
    "TruncationResult",
    "byte_length",
    "clip_tail",
    "format_size",
    "split_lines_for_counting",
    "truncate_head",
    "truncate_line",
    "truncate_middle",
    "truncate_string_to_bytes_from_end",
    "truncate_tail",
]
