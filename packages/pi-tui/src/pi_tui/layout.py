"""宽度计算与文本布局（S20）。

对应上游 ``pi/packages/tui/src/utils.ts`` 的布局相关部分（``visibleWidth`` /
``wrapTextWithAnsi`` / ``truncateToWidth`` / ``sliceByColumn``）。ANSI 转义序列
识别（``ansiCodeLength``）对应上游同名函数，覆盖 CSI / OSC / APC 三类。

与上游的已知简化（PARITY P-78）：

1. 没有 ``Intl.Segmenter`` 的等价物，宽度按 **codepoint** 计算：组合附标
   （Mn/Me）与格式字符（Cf，含 ZWJ、变体选择子）宽度 0；遇到 ZWJ 把后续
   base 吞进同一个 emoji 序列（序列整体仍 2 列）。
2. ``wrapTextWithAnsi`` 的 ``AnsiCodeTracker`` 只跟踪 SGR 基本属性
   （颜色 / 粗体 / 斜体 / 下划线 / 反色 / 暗色 / 删除线），OSC 8 超链接
   不跨行保留（上游保留并重开链接）。
3. 换行处行尾统一补 ``\\x1b[0m`` 全量重置（上游只关下划线以保留背景色），
   新行行首重开全部活跃 SGR。代价是彩色背景的换行处会出现一条基色缝隙。

终端坐标约定：列从 0 数起；``\\x1b[nG`` 是 1 起的，使用方自行 +1。
"""

from __future__ import annotations

import unicodedata
from typing import Final

ESC: Final[str] = "\x1b"
BEL: Final[str] = "\x07"
#: tab 的显示宽度（上游 ``asciiVisibleWidth`` 与 ``normalizeTerminalOutput`` 一致）。
TAB_WIDTH: Final[int] = 3
#: 行尾全量重置（上游 ``SEGMENT_RESET``）：SGR 重置 + OSC 8 关闭。
SEGMENT_RESET: Final[str] = "\x1b[0m\x1b]8;;\x07"

_ZWJ: Final[str] = "\u200d"


def ansi_code_length(text: str, pos: int) -> int:
    """返回 ``text[pos:]`` 起始的 ANSI/OSC/APC 序列长度，无序列返回 0。

    - CSI：``ESC [`` … 以 ``m/G/K/H/J`` 结束；
    - OSC：``ESC ]`` … 以 BEL 或 ``ESC \\`` 结束；
    - APC：``ESC _`` … 以 BEL 或 ``ESC \\`` 结束（光标标记 ``_pi:c`` 用它）。

    与上游一致，识别本渲染器与常见控制序列；CSI 按 final byte（0x40–0x7E，
    含 ``m``、``K``、``G``、``h``、``l`` 等）结束。未知形态返回 0，
    让调用方把它当普通字符处理（宽度计算防御性兜底）。
    """
    if pos >= len(text) or text[pos] != ESC:
        return 0
    if pos + 1 >= len(text):
        return 0
    kind = text[pos + 1]
    if kind == "[":
        for j in range(pos + 2, len(text)):
            code = ord(text[j])
            if 0x40 <= code <= 0x7E:  # final byte：参数/中间字节都小于 0x40
                return j + 1 - pos
        return 0
    if kind in ("]", "_"):
        j = pos + 2
        while j < len(text):
            code = text[j]
            if code == BEL:
                return j + 1 - pos
            if code == ESC and j + 1 < len(text) and text[j + 1] == "\\":
                return j + 2 - pos
            j += 1
        return 0
    return 0


def strip_ansi(text: str) -> str:
    """剥离所有 ANSI/OSC/APC 序列，只留可见文本。"""
    if ESC not in text:
        return text
    result: list[str] = []
    i = 0
    while i < len(text):
        length = ansi_code_length(text, i)
        if length > 0:
            i += length
            continue
        result.append(text[i])
        i += 1
    return "".join(result)


def char_width(ch: str) -> int:
    """单个 codepoint 的终端列宽（不感知 ANSI，ANSI 由 :func:`visible_width` 剥离）。

    公开给组件（Input 的水平滚动需要按单字符宽度找边界）。
    """
    cp = ord(ch)
    if ch == "\t":
        return TAB_WIDTH
    if cp == 0 or cp < 0x20 or cp == 0x7F:
        return 0  # 控制字符
    category = unicodedata.category(ch)
    if category in ("Mn", "Me", "Cf"):
        return 0  # 组合附标与格式字符（ZWJ、变体选择子、词连接符）
    if category == "Cs":
        return 0  # 孤立代理项（防御，正常 str 不会出现）
    # 区域指示符（旗帜的一半）终端普遍按 2 列渲染（上游同款保守值）。
    if 0x1F1E6 <= cp <= 0x1F1FF:
        return 2
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    # Emoji 与象形区块（无 East_Asian_Width=F/W 标注时终端也按 2 列）。
    if 0x1F000 <= cp <= 0x1FAFF or 0x2600 <= cp <= 0x27BF or 0x2B50 <= cp <= 0x2B55:
        return 2
    return 1


def visible_width(text: str) -> int:
    """字符串的终端可见列宽：ANSI 序列 0 列、宽字符 2 列、组合附标 0 列。

    对应上游 ``visibleWidth``。快路径：纯可打印 ASCII（含 ANSI 序列与 tab）
    直接按字符数累计，不查 Unicode 表。
    """
    width = 0
    i = 0
    while i < len(text):
        if text[i] == ESC:
            length = ansi_code_length(text, i)
            if length == 0:
                i += 1
                continue
            i += length
            continue
        ch = text[i]
        w = char_width(ch)
        width += w
        i += 1
        # ZWJ emoji 序列（👨‍👩‍👧）：ZWJ 宽 0，后续 base 与零宽成分整块吞掉，
        # 序列总宽度保持首个 emoji 的 2 列（终端把整族渲染为一个 2 列字形）。
        if ch == _ZWJ and width >= 2:
            while i < len(text):
                nxt = text[i]
                if nxt == _ZWJ or unicodedata.category(nxt) in ("Mn", "Me", "Cf"):
                    i += 1
                    continue
                if char_width(nxt) == 2:
                    i += 1
                    continue
                break
    return width


def _iter_cells(text: str) -> list[str]:
    """把文本切成"可见单元"（codepoint），保留原顺序；ANSI 序列保持为整段。"""
    cells: list[str] = []
    i = 0
    while i < len(text):
        length = ansi_code_length(text, i)
        if length > 0:
            cells.append(text[i : i + length])
            i += length
            continue
        cells.append(text[i])
        i += 1
    return cells


class _SgrTracker:
    """跟踪行内活跃的 SGR 属性，供换行时在下一行行首重开。"""

    _attrs: Final[tuple[str, ...]] = (
        "1",
        "2",
        "3",
        "4",
        "7",
        "9",  # bold/dim/italic/underline/inverse/strike
    )

    def __init__(self) -> None:
        self._active: list[str] = []

    def process(self, code: str) -> None:
        if not (code.startswith(f"{ESC}[") and code.endswith("m")):
            return
        params = code[2:-1]
        if params in ("", "0"):
            self._active.clear()
            return
        parts = params.split(";")
        i = 0
        while i < len(parts):
            token = parts[i]
            if token in ("38", "48"):
                # 38;5;N 或 38;2;R;G;B —— 颜色整体作为一个活跃码。
                if i + 1 < len(parts) and parts[i + 1] == "5" and i + 2 < len(parts):
                    self._active.append(";".join(parts[i : i + 3]))
                    i += 3
                    continue
                if i + 1 < len(parts) and parts[i + 1] == "2" and i + 4 < len(parts):
                    self._active.append(";".join(parts[i : i + 5]))
                    i += 5
                    continue
                i += 1
                continue
            if token in self._attrs:
                self._active.append(token)
            elif token in ("22", "23", "24", "27", "29"):
                off = {"22": ("1", "2"), "23": ("3",), "24": ("4",), "27": ("7",), "29": ("9",)}
                self._active = [a for a in self._active if a not in off[token]]
            elif token == "39" or token == "49":
                self._active = [a for a in self._active if not a.startswith(token[0])]
            elif (
                token[:1] in ("3", "9")
                and token[1].isdigit()
                and len(token) == 2
                and 30 <= int(token) <= 97
            ) or (
                token[:1] in ("4", "1")
                and token[1].isdigit()
                and len(token) == 3
                and 100 <= int(token) <= 107
            ):
                self._active.append(token)
            i += 1

    def active_codes(self) -> str:
        """当前活跃 SGR 的重开序列（无活跃属性时为空串）。"""
        if not self._active:
            return ""
        return f"{ESC}[{' ;'.join(sorted(set(self._active))).replace(' ', '')}m"

    def reset_prefix(self) -> str:
        """换行处的行尾重置（全量 reset，见模块 docstring 的取舍说明）。"""
        return "\x1b[0m" if self._active else ""


def _tokenize(text: str) -> list[str]:
    """词法 token 化：ANSI 附着到后续可见字符；CJK 字符独立成 token；空格归并。

    对应上游 ``splitIntoTokensWithAnsi``：换行可以在 CJK 字符之间、空格与词的
    边界发生，但不能把拉丁词拆开（超长词另走硬断行）。
    """
    tokens: list[str] = []
    pending_ansi = ""
    current = ""
    current_kind: str | None = None

    def flush() -> None:
        nonlocal current, current_kind
        if current:
            tokens.append(current)
        current = ""
        current_kind = None

    for cell in _iter_cells(text):
        if cell.startswith(ESC):
            pending_ansi += cell
            continue
        ch = cell
        kind: str | None
        if unicodedata.east_asian_width(ch) in ("W", "F") or char_width(ch) == 2:
            flush()
            tokens.append(pending_ansi + ch)
            pending_ansi = ""
            continue
        kind = "space" if ch == " " else "word"
        if current and current_kind != kind:
            flush()
        if pending_ansi:
            current += pending_ansi
            pending_ansi = ""
        current_kind = kind
        current += ch
    if pending_ansi:
        if current:
            current += pending_ansi
        elif tokens:
            tokens[-1] += pending_ansi
        else:
            current = pending_ansi
    flush()
    return tokens


def _break_long_token(token: str, width: int) -> list[str]:
    """超过 ``width`` 的 token 按可见单元硬断行（对应上游 ``breakLongWord``）。"""
    lines: list[str] = []
    current = ""
    current_width = 0
    for cell in _iter_cells(token):
        if cell.startswith(ESC):
            current += cell
            continue
        w = char_width(cell)
        if current_width + w > width and current_width > 0:
            lines.append(current)
            current = ""
            current_width = 0
        current += cell
        current_width += w
    if current:
        lines.append(current)
    return lines if lines else [""]


def wrap_text(text: str, width: int) -> list[str]:
    """词法换行：每行可见宽度 ≤ ``width``，行不补空格（调用方按需 pad）。

    对应上游 ``wrapTextWithAnsi``：

    - 先按 ``\\n`` / ``\\r\\n`` 切段，段内再做词法换行；
    - 活跃 SGR 跨行保留：断行处行尾补重置、新行行首重开；
    - 拉丁词整词移动，放不下时硬断；CJK 字符之间允许任意断行；
    - 行尾的空格 token 在断行时丢弃（不把空格带到下一行行首）。

    ``width <= 0`` 时按 1 处理（防御，调用方负责给正宽度）。
    """
    if width <= 0:
        width = 1
    if not text:
        return [""]

    result: list[str] = []
    for segment in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        tracker = _SgrTracker()
        prefix = tracker.active_codes()
        wrapped = _wrap_single_line(prefix + segment, width, tracker)
        result.extend(wrapped)
    return result if result else [""]


def _wrap_single_line(line: str, width: int, tracker: _SgrTracker) -> list[str]:
    if not line:
        return [""]
    if visible_width(line) <= width:
        return [line.rstrip() or ""]

    wrapped: list[str] = []
    current = ""
    current_width = 0

    for token in _tokenize(line):
        token_width = visible_width(token)
        is_space = not strip_ansi(token).strip()

        if token_width > width and not is_space:
            if current:
                wrapped.append(current + tracker.reset_prefix())
                current = ""
                current_width = 0
            broken = _break_long_token(tracker.active_codes() + token, width)
            wrapped.extend(broken[:-1])
            current = broken[-1]
            current_width = visible_width(current)
            _absorb_sgr(token, tracker)
            continue

        if current_width + token_width > width and current_width > 0:
            wrapped.append(current.rstrip() + tracker.reset_prefix())
            if is_space:
                current = tracker.active_codes()
                current_width = 0
            else:
                current = tracker.active_codes() + token
                current_width = token_width
            _absorb_sgr(token, tracker)
            continue

        current += token
        current_width += token_width
        _absorb_sgr(token, tracker)

    if current:
        wrapped.append(current.rstrip() or "")
    return wrapped if wrapped else [""]


def _absorb_sgr(token: str, tracker: _SgrTracker) -> None:
    i = token.find(ESC)
    while i != -1:
        length = ansi_code_length(token, i)
        if length > 0:
            tracker.process(token[i : i + length])
            i += length
        else:
            i += 1
        i = token.find(ESC, i)


def truncate_to_width(text: str, max_width: int, ellipsis: str = "...") -> str:
    """按可见宽度截断，超出时以 ``ellipsis`` 收尾（对应上游 ``truncateToWidth``）。

    ANSI 序列不占宽度：截断点之前的 ANSI 原样保留，之后丢弃。
    不会把结果补齐到 ``max_width``（补齐用 :func:`pad_to_width`）。
    """
    if max_width <= 0:
        return ""
    if visible_width(text) <= max_width:
        return text
    ellipsis_width = visible_width(ellipsis)
    if ellipsis_width >= max_width:
        ellipsis = ellipsis[:max_width] if visible_width(ellipsis[:max_width]) <= max_width else ""
        ellipsis_width = visible_width(ellipsis)
    budget = max_width - ellipsis_width

    result: list[str] = []
    kept = 0
    i = 0
    while i < len(text) and kept < budget:
        if text[i] == ESC:
            length = ansi_code_length(text, i)
            if length == 0:
                i += 1
                continue
            result.append(text[i : i + length])
            i += length
            continue
        w = char_width(text[i])
        if kept + w > budget:
            break
        result.append(text[i])
        kept += w
        i += 1
    return "".join(result) + SEGMENT_RESET + ellipsis


def pad_to_width(line: str, width: int) -> str:
    """把行补齐到恰好 ``width`` 可见列（不足补空格，超出不裁剪）。"""
    missing = width - visible_width(line)
    if missing <= 0:
        return line
    return line + " " * missing


def slice_by_column(line: str, start_col: int, length: int) -> str:
    """按可见列区间 ``[start_col, start_col+length)`` 取子串（对应上游 ``sliceByColumn``）。

    ANSI 序列零宽：区间之前的 ANSI 丢弃（调用方需要前置样式时自行拼接）；
    跨越右边界的宽字符整块不取（避免把 2 列字符切一半产生错位）。
    """
    if length <= 0:
        return ""
    end_col = start_col + length
    result: list[str] = []
    col = 0
    i = 0
    while i < len(line):
        if line[i] == ESC:
            length_seq = ansi_code_length(line, i)
            if length_seq == 0:
                i += 1
                continue
            if start_col <= col < end_col:
                result.append(line[i : i + length_seq])
            i += length_seq
            continue
        w = char_width(line[i])
        if col >= start_col and col + w <= end_col:
            result.append(line[i])
        col += w
        if col >= end_col:
            break
        i += 1
    return "".join(result)
