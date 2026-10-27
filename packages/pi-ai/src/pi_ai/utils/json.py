"""JSON 的三个小工具：紧凑序列化、坏字符串修补、工具参数解析。

为什么单独一个模块而不是塞进 Provider：这三件事都发生在"模型的输出不完全可靠"的
边界上，与哪个 Provider 无关。上游也拆成两份（``utils/json-parse.ts`` 负责修补与
解析，各 Provider 各自 ``JSON.stringify``），Python 侧合成一个文件，因为它们共享
同一个"不抛异常"的约束。

三个函数的分工，对应三种可信度：

| 函数 | 输入来源 | 失败时 |
|---|---|---|
| :func:`json_text` | 我们自己构造的对象 | 不该失败；失败就是 bug，让它抛 |
| :func:`repair_json` | 模型输出的**字符串** | 永不出错，只做字符级修补 |
| :func:`parse_tool_call_arguments` | 模型输出的**完整参数** | 不抛异常，把问题写进返回值 |

``repair_json`` 与 ``parse_tool_call_arguments`` 的"不抛"是刻意的：工具参数来自模型，
模型会写出裸控制字符、``\\d`` 这种不存在的转义、缺逗号的对象。把它当作异常处理，
就得在 Provider、Agent Loop、工具执行三处都写 try/except，而正确的处置是**把它变成
一条错误结果告诉模型**（PLAN §1.3 不变量 2：失败是数据）。
"""

from __future__ import annotations

import json
from typing import cast

from pi_ai.types import JsonValue

#: JSON 合法的单字符转义。``\uXXXX`` 单独处理（四位十六进制）。
_VALID_ESCAPES = frozenset({'"', "\\", "/", "b", "f", "n", "r", "t"})

_CONTROL_ESCAPES = {
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


def json_text(value: object) -> str:
    """等价于 JS 的 ``JSON.stringify``：紧凑分隔符，不转义非 ASCII。

    ``ensure_ascii=False`` 很重要：中文被转成 ``\\u4f60`` 后，同一个参数在不同
    Provider 上会序列化成不同字节，golden 与缓存都失去可比性。
    """
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def repair_json(text: str) -> str:
    """修补字符串字面量里的两处常见非法：裸控制字符、无效转义。

    - 字符串内的裸控制字符（``\\x00``–``\\x1f``，例如模型直接换行而不写 ``\\n``）
      被替换成对应的转义形式；
    - ``\\`` 后面跟着非法转义字符（例如 ``\\d``）时，把 ``\\`` 自身转义，让其
      作为普通字符保留下来——丢掉它会静默改变模型给出的内容。

    与上游 ``repairJson()`` 一致：只处理字符串内部，结构层面（缺逗号、缺括号）
    不修补，那是 :class:`pi_ai.streaming_json.StreamingJsonParser` 的职责。
    """
    repaired: list[str] = []
    in_string = False
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if not in_string:
            repaired.append(char)
            if char == '"':
                in_string = True
            index += 1
            continue
        if char == '"':
            repaired.append(char)
            in_string = False
            index += 1
            continue
        if char != "\\":
            repaired.append(_escape_control(char))
            index += 1
            continue
        next_char = text[index + 1] if index + 1 < length else ""
        if next_char == "":
            # 结尾孤零零的反斜杠：转义它，否则 JSON 一定解析失败。
            repaired.append("\\\\")
            index += 1
            continue
        if next_char == "u":
            digits = text[index + 2 : index + 6]
            if len(digits) == 4 and all(c in "0123456789abcdefABCDEF" for c in digits):
                repaired.append(f"\\u{digits}")
                index += 6
                continue
        if next_char in _VALID_ESCAPES:
            repaired.append(f"\\{next_char}")
            index += 2
            continue
        repaired.append("\\\\")
        index += 1
    return "".join(repaired)


def parse_tool_call_arguments(text: str | None) -> tuple[dict[str, JsonValue], str | None]:
    """解析一次**已完成**的工具调用参数。

    返回 ``(arguments, arguments_error)``：

    - 一份合法 JSON 对象 → ``(对象, None)``；
    - 空/全空白 → ``({}, None)``：无参数工具是合法的，不是错误；
    - 其它情况 → ``({}, 说明)``。说明里带上模型原文，Agent Loop 会把它作为参数
      校验失败的原因回给模型，模型据此重发（S06）。

    为什么参数非法时返回 ``{}`` 而不是"尽力解析出半个对象"：半个对象会让工具拿到
    一个语义不完整的参数并**真的执行**（删错文件、写错路径）。宁可让校验拒绝它。
    """
    if text is None or not text.strip():
        return {}, None
    parsed, error = _loads(text)
    if error is None and not isinstance(parsed, dict):
        error = "Tool arguments must be a JSON object"
    if error is not None:
        return {}, f"{error}\n\nReceived arguments:\n{text}"
    return cast("dict[str, JsonValue]", parsed), None


def _loads(text: str) -> tuple[object, str | None]:
    """先严格解析，失败再修补后解析。返回 ``(值, 错误说明)``，从不抛异常。"""
    try:
        return json.loads(text), None
    except json.JSONDecodeError as strict_error:
        repaired = repair_json(text)
        if repaired == text:
            return None, strict_error.msg
        try:
            return json.loads(repaired), None
        except json.JSONDecodeError:
            return None, strict_error.msg


def _escape_control(char: str) -> str:
    if char in _CONTROL_ESCAPES:
        return _CONTROL_ESCAPES[char]
    code = ord(char)
    if code <= 0x1F:
        return f"\\u{code:04x}"
    return char


__all__ = ["json_text", "parse_tool_call_arguments", "repair_json"]
