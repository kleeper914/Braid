"""``edit`` 的匹配、替换与 diff 生成。

对应上游 ``core/tools/edit-diff.ts``。这个模块只有纯函数：给一段原文和若干
"旧文本 → 新文本"，要么返回新内容与两份 diff，要么抛出**模型能读懂**的错误。

## 匹配为什么必须在原文上做

「所有 ``oldText`` 都对着**同一份原文**匹配」是这条工具最容易写错的地方。边改边匹配
会让第二段的偏移量建立在第一段替换后的文本上：两段相邻、第二段位于第一段之后时，
结果会错位；两段重叠时，重叠部分被改两次。上游的做法是先把全部匹配位置算出来、
按位置排序、检查重叠，最后**从后往前**替换——倒序替换时前面的偏移量不受影响。

## 只做精确匹配

上游在精确匹配失败后会退到"模糊匹配"：把两边都做 NFKC 归一化、去掉行尾空白、
把弯引号和长短破折号换成 ASCII，再匹配；命中后按行把改动叠回原文。ppi 不做这一步
（PARITY P-38）：模糊匹配会写入模型没有逐字给出的内容，而 ``details.diff`` 又是
给人看的"我要改什么"，两者一旦不一致，确认就失去意义。模型写错空白时应当看到
"没找到，必须逐字匹配"，把原文重新读一遍。

## 换行与 BOM

匹配前统一转成 LF，写回时按原文件的风格还原：一个 CRLF 文件不能因为一次编辑变成
混合换行。BOM 在匹配前剥掉、写回时补上——模型看不到 BOM，``oldText`` 里当然也没有。
"""

from __future__ import annotations

import difflib
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Final, Literal

#: UTF-8 BOM。它在文本里不可见，但会让 `oldText` 的首行匹配失败。
BOM: Final[str] = "\ufeff"

#: diff 上下文行数（与上游一致）。
CONTEXT_LINES: Final[int] = 4

type LineEnding = Literal["\r\n", "\n"]


def split_bom(content: str) -> tuple[str, str]:
    """拆出 ``(BOM, 正文)``；没有 BOM 时返回 ``("", content)``。"""
    if content.startswith(BOM):
        return BOM, content[len(BOM) :]
    return "", content


def detect_line_ending(content: str) -> LineEnding:
    """看第一个换行是 CRLF 还是 LF。没有换行时按 LF 处理。"""
    crlf = content.find("\r\n")
    lf = content.find("\n")
    if lf == -1 or crlf == -1:
        return "\n"
    return "\r\n" if crlf < lf else "\n"


def normalize_to_lf(text: str) -> str:
    """CRLF 与孤立 CR 都变成 LF。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def restore_line_endings(text: str, ending: LineEnding) -> str:
    """把 LF 还原成原文件的换行风格。"""
    return text.replace("\n", "\r\n") if ending == "\r\n" else text


@dataclass(slots=True, frozen=True)
class Edit:
    """一段精确替换。``old_text`` 必须在原文中唯一出现。"""

    old_text: str
    new_text: str


@dataclass(slots=True, frozen=True)
class AppliedEdits:
    """一次 ``edit`` 的完整产出：改前、改后、第一处改动的行号、两份 diff。"""

    base_content: str
    new_content: str
    first_changed_line: int | None
    diff: str
    patch: str


class EditError(ValueError):
    """编辑无法应用。消息会原样进工具结果，因此必须说清"哪一段、为什么"。"""


def _not_found(path: str, index: int, total: int) -> EditError:
    if total == 1:
        return EditError(
            f"Could not find the exact text in {path}. "
            "The old text must match exactly including all whitespace and newlines."
        )
    return EditError(
        f"Could not find edits[{index}] in {path}. "
        "The oldText must match exactly including all whitespace and newlines."
    )


def _not_unique(path: str, index: int, total: int, occurrences: int) -> EditError:
    if total == 1:
        return EditError(
            f"Found {occurrences} occurrences of the text in {path}. "
            "The text must be unique. Please provide more context to make it unique."
        )
    return EditError(
        f"Found {occurrences} occurrences of edits[{index}] in {path}. "
        "Each oldText must be unique. Please provide more context to make it unique."
    )


def _empty_old_text(path: str, index: int, total: int) -> EditError:
    if total == 1:
        return EditError(f"oldText must not be empty in {path}.")
    return EditError(f"edits[{index}].oldText must not be empty in {path}.")


def _no_change(path: str, total: int) -> EditError:
    if total == 1:
        return EditError(
            f"No changes made to {path}. The replacement produced identical content. "
            "This might indicate an issue with special characters or the text not existing "
            "as expected."
        )
    return EditError(f"No changes made to {path}. The replacements produced identical content.")


def apply_edits(
    normalized_content: str,
    edits: Sequence[Edit],
    path: str,
    *,
    context_lines: int = CONTEXT_LINES,
) -> AppliedEdits:
    """把 ``edits`` 应用到 LF 归一化后的原文上。

    :param normalized_content: 已转成 LF 的原文（BOM 已剥掉）。
    :param path: 只用于错误消息与 patch 头，不做 I/O。
    :raises EditError: 空 ``old_text``、找不到、不唯一、重叠、替换后无变化。
    """
    if not edits:
        raise EditError("Edit tool input is invalid. edits must contain at least one replacement.")

    normalized = [Edit(normalize_to_lf(e.old_text), normalize_to_lf(e.new_text)) for e in edits]
    total = len(normalized)
    for index, edit in enumerate(normalized):
        if not edit.old_text:
            raise _empty_old_text(path, index, total)

    matches: list[tuple[int, int, str, int]] = []
    for index, edit in enumerate(normalized):
        occurrences = normalized_content.count(edit.old_text)
        if occurrences == 0:
            raise _not_found(path, index, total)
        if occurrences > 1:
            raise _not_unique(path, index, total, occurrences)
        start = normalized_content.index(edit.old_text)
        matches.append((start, len(edit.old_text), edit.new_text, index))

    matches.sort(key=lambda item: item[0])
    for previous, current in pairwise(matches):
        if previous[0] + previous[1] > current[0]:
            raise EditError(
                f"edits[{previous[3]}] and edits[{current[3]}] overlap in {path}. "
                "Merge them into one edit or target disjoint regions."
            )

    new_content = normalized_content
    # 倒序替换：每次替换都不影响尚未处理的那几段的下标。
    for start, length, replacement, _ in reversed(matches):
        new_content = new_content[:start] + replacement + new_content[start + length :]

    if new_content == normalized_content:
        raise _no_change(path, total)

    diff, first_changed_line = generate_diff_string(normalized_content, new_content, context_lines)
    return AppliedEdits(
        base_content=normalized_content,
        new_content=new_content,
        first_changed_line=first_changed_line,
        diff=diff,
        patch=generate_unified_patch(path, normalized_content, new_content, context_lines),
    )


type _PartTag = Literal["equal", "insert", "delete"]


@dataclass(slots=True, frozen=True)
class _Part:
    """diff 的一段：连续的相同行、新增行或删除行。"""

    tag: _PartTag
    lines: list[str]


def _diff_parts(old_content: str, new_content: str) -> list[_Part]:
    """按行做 LCS 差分，返回等价的"分段"序列。

    ``replace`` 被拆成"先删后增"，与 ``diff`` 包的输出形状一致：阅读 diff 时，
    同一段里新旧内容并排出现。
    """
    old_lines = old_content.split("\n")
    new_lines = new_content.split("\n")
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    parts: list[_Part] = []
    for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if tag == "equal":
            parts.append(_Part("equal", old_lines[old_start:old_end]))
        elif tag == "delete":
            parts.append(_Part("delete", old_lines[old_start:old_end]))
        elif tag == "insert":
            parts.append(_Part("insert", new_lines[new_start:new_end]))
        else:
            parts.append(_Part("delete", old_lines[old_start:old_end]))
            parts.append(_Part("insert", new_lines[new_start:new_end]))
    return parts


def generate_diff_string(
    old_content: str, new_content: str, context_lines: int = CONTEXT_LINES
) -> tuple[str, int | None]:
    """生成带行号的展示型 diff，返回 ``(文本, 第一处改动的行号)``。

    只显示变化附近 ``context_lines`` 行；两段变化之间的空白折叠成一行 ``...``。
    行号是新旧两套：删除行用旧行号，新增行与上下文行用新行号——与 ``git diff``
    的读法一致。``first_changed_line`` 是新文件里的行号，供 UI 跳转。
    """
    parts = _diff_parts(old_content, new_content)
    old_total = len(old_content.split("\n"))
    new_total = len(new_content.split("\n"))
    width = len(str(max(old_total, new_total)))

    output: list[str] = []
    old_line = 1
    new_line = 1
    last_was_change = False
    first_changed: int | None = None

    for index, part in enumerate(parts):
        if part.tag != "equal":
            if first_changed is None:
                first_changed = new_line
            for line in part.lines:
                if part.tag == "insert":
                    output.append(f"+{new_line:>{width}} {line}")
                    new_line += 1
                else:
                    output.append(f"-{old_line:>{width}} {line}")
                    old_line += 1
            last_was_change = True
            continue

        next_is_change = index < len(parts) - 1 and parts[index + 1].tag != "equal"
        lines = part.lines
        if last_was_change and next_is_change:
            if len(lines) <= context_lines * 2:
                for line in lines:
                    output.append(f" {old_line:>{width}} {line}")
                    old_line += 1
                    new_line += 1
            else:
                for line in lines[:context_lines]:
                    output.append(f" {old_line:>{width}} {line}")
                    old_line += 1
                    new_line += 1
                output.append(f" {'':>{width}} ...")
                skipped = len(lines) - context_lines * 2
                old_line += skipped
                new_line += skipped
                for line in lines[len(lines) - context_lines :]:
                    output.append(f" {old_line:>{width}} {line}")
                    old_line += 1
                    new_line += 1
        elif last_was_change:
            shown = lines[:context_lines]
            for line in shown:
                output.append(f" {old_line:>{width}} {line}")
                old_line += 1
                new_line += 1
            skipped = len(lines) - len(shown)
            if skipped > 0:
                output.append(f" {'':>{width}} ...")
                old_line += skipped
                new_line += skipped
        elif next_is_change:
            skipped = max(0, len(lines) - context_lines)
            if skipped > 0:
                output.append(f" {'':>{width}} ...")
                old_line += skipped
                new_line += skipped
            for line in lines[skipped:]:
                output.append(f" {old_line:>{width}} {line}")
                old_line += 1
                new_line += 1
        else:
            old_line += len(lines)
            new_line += len(lines)
        last_was_change = False

    return "\n".join(output), first_changed


def generate_unified_patch(
    path: str,
    old_content: str,
    new_content: str,
    context_lines: int = CONTEXT_LINES,
) -> str:
    """标准 unified diff（``--- / +++ / @@``），可以交给 ``git apply`` 或 ``patch``。

    只用 ``difflib``：格式是 RFC 级别的常识，自己拼字符串迟早会在"文件没有结尾换行"
    这类细节上出错。与上游（``diff`` 包）的差异只在头部不写时间戳，见 PARITY P-38。
    """
    old_lines = old_content.split("\n")
    new_lines = new_content.split("\n")
    patch_lines = difflib.unified_diff(
        old_lines,
        new_lines,
        fromfile=path,
        tofile=path,
        n=context_lines,
        lineterm="",
    )
    return "\n".join(patch_lines)


__all__ = [
    "BOM",
    "CONTEXT_LINES",
    "AppliedEdits",
    "Edit",
    "EditError",
    "LineEnding",
    "apply_edits",
    "detect_line_ending",
    "generate_diff_string",
    "generate_unified_patch",
    "normalize_to_lf",
    "restore_line_endings",
    "split_bom",
]
