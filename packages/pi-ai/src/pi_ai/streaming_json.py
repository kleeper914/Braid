"""流式 JSON 的容错解析：工具参数是"边生成边到"的半截 JSON。

上游有两套解析器，分工不同：

- ``utils/streaming-json.ts`` 的 ``StreamingJsonParser`` / ``ToolCallArgumentsStream``：
  流式期间给**预览**，读一次文本、产一次快照，永不抛异常；
- ``utils/json-parse.ts`` 的 ``parseToolCallArguments``：结束时给**判定**，不合法就是
  不合法，把原文和原因一起交回去。

Python 侧保留同一分工，但实现策略不同——这里用"每次快照重新扫一遍累积文本"的
单遍扫描器，而不是上游那套带写时复制与配额账本的增量状态机（约 450 行 TS）。
代价与收益写在下面「实现取舍」里。

## 契约（与上游一致的部分）

- **永不抛异常**。半截 JSON、缺逗号缺冒号、裸控制字符、``\\d`` 这种非法转义、
  根值之后的垃圾文本，都只能导致"这个值暂时看不见"，不能导致异常。
- **字符串未闭合时显示已读到的字符**；末尾未完成的转义先不显示（它可能变成任何字符）。
- **容器未闭合时显示已读到的成员/元素**；键或值还没开始的成员整条省略。
- **字面量未闭合时，只要是 ``true``/``false``/``null`` 的前缀就显示其值**；
  **数字未闭合时，只有已读部分本身是合法数字才显示**（``12.`` 不显示）。
- **快照是不可变值**：返回的是新构造的容器，后续 ``append`` 不会改到已发出的快照。

## 实现取舍：重扫 vs 增量

上游的增量解析器为每个 ``append`` 记账、快照时只复制"仍打开的路径"，总开销与文本
长度线性相关；代价是 450 行状态机，且需要维护"复制配额"这种与业务无关的机制。

这里选择**每次 ``snapshot()`` 重扫累积文本**：

| | 上游增量 | 本实现重扫 |
|---|---|---|
| 复杂度 | O(总文本)，与快照次数无关 | O(文本 × 快照次数) |
| 代码量 | 约 450 行 | 约 200 行 |
| 正确性 | 状态迁移多，边界多 | 单一纯函数，可用"与 ``json.loads`` 对拍"固定 |

工具参数在实践中是几十到几千字符、几十个 delta，重扫的成本可以忽略；而"能不能读懂"
的价值远高于那点 CPU。若将来参数规模上升到几百 KB，正确的优化是**降低快照频率**
（例如每 N 个 delta 或每 16ms 一次），而不是把状态机搬过来——预览本来就不需要逐字符
精确。

## 已知差异（与上游）

- 孤立代理项（``\\ud83d`` 不带低位）输出 ``U+FFFD``，而不是保留非法码元。Python 的
  ``str`` 允许孤立代理项，但一旦编码成 UTF-8 就会抛错；预览阶段替换更安全。
- ``snapshot()`` 用 ``None`` 同时表示"还没有值"和 JSON ``null``：对工具参数而言
  两者都等于"没有参数"，不值得为此引入哨兵类型。
"""

from __future__ import annotations

import json
from typing import cast

from pi_ai.types import JsonValue
from pi_ai.utils.json import parse_tool_call_arguments

#: "这个位置还没有值"的标记。与 JSON 的 ``null``（``None``）区分开：
#: 前者表示"键/元素还没开始"，后者是一个真实的值。
#: 声明成 ``JsonValue`` 是为了让扫描器只用一种返回类型；比较一律用 ``is``，
#: 因此这个哨兵不会被当成真实值处理。
_MISSING: JsonValue = cast("JsonValue", object())

_SIMPLE_ESCAPES = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
}

_LITERALS: tuple[tuple[str, JsonValue], ...] = (("true", True), ("false", False), ("null", None))

#: 值的终止符。与上游 ``isDelimiter`` 一致：空白、结构字符、引号都终止裸标量。
_DELIMITERS = frozenset(' \t\n\r,:{}[]"')
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


class StreamingJsonParser:
    """累积 JSON 文本，随时给出"到目前为止能看见的值"。

    用法::

        parser = StreamingJsonParser()
        parser.append('{"path": "a')
        parser.snapshot()          # {"path": "a"}
        parser.append('.txt"}')
        parser.snapshot()          # {"path": "a.txt"}
    """

    __slots__ = ("_dirty", "_snapshot", "_text")

    def __init__(self) -> None:
        self._text = ""
        self._snapshot: JsonValue = None
        self._dirty = False

    @property
    def text(self) -> str:
        """已累积的原始文本。结束时用 :func:`pi_ai.utils.json.parse_tool_call_arguments`
        做权威解析。"""
        return self._text

    def append(self, text: str) -> None:
        """追加一段文本。空串是合法输入（有些 Provider 会发空 delta）。"""
        if not text:
            return
        self._text += text
        self._dirty = True

    def snapshot(self) -> JsonValue | None:
        """文本读到现在的值；还没有可用的值时返回 ``None``。

        返回值是**新构造**的 JSON 值：之后继续 ``append`` 不会改到它。
        """
        if self._dirty:
            value, _complete = _Scanner(self._text).parse()
            self._dirty = False
            self._snapshot = None if value is _MISSING else value
        return self._snapshot


class ToolCallArgumentsStream:
    """一次工具调用的参数流：累积原文 + 给出可用的部分参数。

    上游把两份状态（原文、增量解析器）藏在 Provider 的流状态里，不让它们进入内容块，
    这样 ``partial`` 里永远只有"能解析出的对象"，原文不会污染转录与事件体积。
    这里用同一个形状：原文留在本对象里，:meth:`finish` 才做一次权威解析。
    """

    __slots__ = ("_arguments", "_parser")

    def __init__(self) -> None:
        self._parser = StreamingJsonParser()
        self._arguments: dict[str, JsonValue] = {}

    @property
    def text(self) -> str:
        """收到的完整参数原文。"""
        return self._parser.text

    def append(self, delta: str) -> dict[str, JsonValue]:
        """追加一段参数文本，返回"目前能解析出的对象"。

        解析结果不是 JSON 对象时（还没开始、是数组、是标量）保持上一次的对象不变：
        工具参数只能是对象，半个数组对调用方没有意义。
        """
        self._parser.append(delta)
        snapshot = self._parser.snapshot()
        if isinstance(snapshot, dict):
            self._arguments = snapshot
        return self._arguments

    def finish(self) -> tuple[dict[str, JsonValue], str | None]:
        """结束：一次权威解析，返回 ``(参数, 错误说明)``。

        注意这里**不再**返回部分结果：调用结束了，模型给的参数要么是合法对象，
        要么就是坏的，必须让上层按"参数校验失败"处理（S06）。
        """
        return parse_tool_call_arguments(self._parser.text)


# --------------------------------------------------------------------- 扫描器


class _Scanner:
    """单遍容错扫描器。永不抛异常，任何非法输入都退化成"看得见的部分"。"""

    __slots__ = ("_length", "_pos", "_text")

    def __init__(self, text: str) -> None:
        self._text = text
        self._pos = 0
        self._length = len(text)

    def parse(self) -> tuple[JsonValue, bool]:
        """返回 ``(值, 是否完整)``。根值之后的文本按契约忽略。"""
        value, complete = self._value()
        self._skip_ws()
        return value, complete and self._at_end()

    # ----------------------------------------------------------------- 基础

    def _at_end(self) -> bool:
        return self._pos >= self._length

    def _skip_ws(self) -> None:
        text = self._text
        while self._pos < self._length and text[self._pos] in " \t\n\r":
            self._pos += 1

    # ----------------------------------------------------------------- 值

    def _value(self) -> tuple[JsonValue, bool]:
        self._skip_ws()
        if self._at_end():
            return _MISSING, False
        char = self._text[self._pos]
        if char == "{":
            return self._object()
        if char == "[":
            return self._array()
        if char == '"':
            return self._string()
        return self._scalar()

    def _object(self) -> tuple[JsonValue, bool]:
        self._pos += 1  # "{"
        result: dict[str, JsonValue] = {}
        while True:
            self._skip_ws()
            if self._at_end():
                return result, False
            char = self._text[self._pos]
            if char == "}":
                self._pos += 1
                return result, True
            if char == ",":
                self._pos += 1
                continue
            if char != '"':
                # 键的位置上出现别的字符：真正的非法字符直接跳过，保证每次循环都有进展。
                self._pos += 1
                continue
            key, key_complete = self._string()
            if not key_complete:
                # 键还没读完：整个成员先不出现（契约：键没开始的成员省略）。
                return result, False
            self._skip_ws()
            if not self._at_end() and self._text[self._pos] == ":":
                self._pos += 1
            value, complete = self._value()
            if value is not _MISSING:
                result[key] = value
            if not complete:
                return result, False
            self._skip_ws()
            if self._at_end():
                return result, False
            if self._text[self._pos] == "}":
                self._pos += 1
                return result, True
            # 逗号与缺逗号都在下一轮处理。

    def _array(self) -> tuple[JsonValue, bool]:
        self._pos += 1  # "["
        result: list[JsonValue] = []
        while True:
            self._skip_ws()
            if self._at_end():
                return result, False
            char = self._text[self._pos]
            if char == "]":
                self._pos += 1
                return result, True
            if char == ",":
                self._pos += 1
                continue
            value, complete = self._value()
            if value is not _MISSING:
                result.append(value)
            if not complete:
                return result, False
            self._skip_ws()
            if self._at_end():
                return result, False
            char = self._text[self._pos]
            if char == "]":
                self._pos += 1
                return result, True

    def _string(self) -> tuple[str, bool]:
        self._pos += 1  # 开引号
        out: list[str] = []
        while not self._at_end():
            char = self._text[self._pos]
            if char == '"':
                self._pos += 1
                return "".join(out), True
            if char != "\\":
                out.append(char)
                self._pos += 1
                continue
            if self._pos + 1 >= self._length:
                # 末尾孤立反斜杠：它可能开启一个转义，先不显示。
                self._pos = self._length
                return "".join(out), False
            nxt = self._text[self._pos + 1]
            if nxt == "u":
                escape = self._unicode_escape()
                if escape is None:
                    # 四位十六进制没读全：等后续文本。
                    self._pos = self._length
                    return "".join(out), False
                decoded, consumed = escape
                out.append(decoded)
                self._pos += consumed
                continue
            if nxt in _SIMPLE_ESCAPES:
                out.append(_SIMPLE_ESCAPES[nxt])
                self._pos += 2
                continue
            # 非法转义：保留反斜杠字面量，字符本身下一轮正常读取。
            out.append("\\")
            self._pos += 1
        return "".join(out), False

    def _unicode_escape(self) -> tuple[str, int] | None:
        """解析 ``\\uXXXX``（可能带低位代理）。返回 ``(字符, 消耗长度)``。

        ``None`` 表示四位十六进制还没读全，调用方应当等更多文本；十六进制非法时
        返回 ``("\\\\", 1)``，让反斜杠按字面量保留。
        """
        start = self._pos + 2
        digits = self._text[start : start + 4]
        if len(digits) < 4:
            return None
        if not all(digit in _HEX_DIGITS for digit in digits):
            return "\\", 1
        code = int(digits, 16)
        if 0xD800 <= code <= 0xDBFF:
            low_start = start + 4
            low_digits = self._text[low_start + 2 : low_start + 6]
            if self._text[low_start : low_start + 2] == "\\u" and _is_hex(low_digits):
                low = int(low_digits, 16)
                if 0xDC00 <= low <= 0xDFFF:
                    return chr(0x10000 + ((code - 0xD800) << 10) + (low - 0xDC00)), 12
            return "\ufffd", 6
        if 0xDC00 <= code <= 0xDFFF:
            return "\ufffd", 6
        return chr(code), 6

    def _scalar(self) -> tuple[JsonValue, bool]:
        text = self._text
        start = self._pos
        while self._pos < self._length and text[self._pos] not in _DELIMITERS:
            self._pos += 1
        token = text[start : self._pos]
        if not token:
            # 当前字符不能开启一个值（例如多余的 ":"）：吃掉它，保证有进展。
            self._pos += 1
            return _MISSING, True
        if not self._at_end():
            return _complete_scalar(token), True
        return _pending_scalar(token), False


# ----------------------------------------------------------------- 标量解析


def _complete_scalar(token: str) -> JsonValue:
    for literal, value in _LITERALS:
        if token == literal:
            return value
    return _parse_number(token)


def _pending_scalar(token: str) -> JsonValue:
    """未闭合字面量/数字显示什么：前缀就显示值，数字合法就显示数字。"""
    for literal, value in _LITERALS:
        if literal.startswith(token):
            return value
    return _parse_number(token)


def _parse_number(token: str) -> JsonValue:
    """严格 JSON 数字；不合法返回 ``_MISSING``。

    直接用 ``json.loads`` 而不是自己写正则：语法边界（``01``、``1.``、``1e``）由标准库
    保证，与 :func:`pi_ai.utils.json.parse_tool_call_arguments` 的判定完全一致。
    """
    if not token or token[0] not in "-0123456789":
        return _MISSING
    try:
        return cast("JsonValue", json.loads(token))
    except ValueError:
        return _MISSING


def _is_hex(digits: str) -> bool:
    return len(digits) == 4 and all(digit in _HEX_DIGITS for digit in digits)


__all__ = ["StreamingJsonParser", "ToolCallArgumentsStream"]
