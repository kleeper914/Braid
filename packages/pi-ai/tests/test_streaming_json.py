"""S03 契约测试（一）：流式 JSON 的容错解析。

这里断言的是**预览语义**，不是实现细节：任何前缀都不能抛异常，能看见多少给多少。
最后一条测试用 ``json.loads`` 做对拍——合法 JSON 上，扫描器必须与标准库给出一模一样
的结果，否则"预览"会悄悄污染转录（因为最终值可能被误用）。
"""

from __future__ import annotations

import json

import pytest

from pi_ai.streaming_json import StreamingJsonParser, ToolCallArgumentsStream
from pi_ai.utils.json import json_text, parse_tool_call_arguments, repair_json


def snapshot_of(*pieces: str) -> object:
    parser = StreamingJsonParser()
    for piece in pieces:
        parser.append(piece)
    return parser.snapshot()


# --------------------------------------------------------------------- 基础契约


def test_before_any_text_there_is_no_value() -> None:
    assert StreamingJsonParser().snapshot() is None
    assert snapshot_of("   ") is None


def test_empty_append_is_a_no_op() -> None:
    parser = StreamingJsonParser()
    parser.append('{"a": 1}')
    assert parser.snapshot() == {"a": 1}
    parser.append("")
    assert parser.snapshot() == {"a": 1}


def test_partial_object_grows_with_each_delta() -> None:
    """工具参数到达的真实形状：键先到、值半截、最后闭合。"""
    parser = StreamingJsonParser()
    seen: list[object] = []
    for piece in ('{"pa', 'th": "a.tx', 't", "lim', 'it": 10}'):
        parser.append(piece)
        seen.append(parser.snapshot())
    assert seen == [
        {},
        {"path": "a.tx"},
        {"path": "a.txt"},
        {"path": "a.txt", "limit": 10},
    ]


def test_unterminated_string_shows_the_characters_read_so_far() -> None:
    assert snapshot_of('{"q": "abc') == {"q": "abc"}


def test_unterminated_escape_is_held_back() -> None:
    """末尾孤立反斜杠可能开启任意字符，先不显示。"""
    assert snapshot_of('{"q": "abc\\') == {"q": "abc"}
    assert snapshot_of('{"q": "abc\\n') == {"q": "abc\n"}
    assert snapshot_of('{"q": "abc\\u00') == {"q": "abc"}


def test_unicode_escape_and_surrogate_pair_decode() -> None:
    assert snapshot_of('{"q": "\\u4f60\\u597d"}') == {"q": "你好"}
    assert snapshot_of('{"q": "\\ud83d\\ude00"}') == {"q": "😀"}
    # 孤立代理项替换成 U+FFFD：Python 的孤立代理项无法编码成 UTF-8。
    assert snapshot_of('{"q": "\\ud83d"}') == {"q": "\ufffd"}


def test_member_without_value_is_omitted() -> None:
    assert snapshot_of('{"a": 1, "b') == {"a": 1}
    assert snapshot_of('{"a": 1, "b"') == {"a": 1}
    assert snapshot_of('{"a": 1, "b":') == {"a": 1}


def test_unterminated_literal_shows_its_value_once_it_is_a_prefix() -> None:
    assert snapshot_of('{"ok": tru') == {"ok": True}
    assert snapshot_of('{"ok": fals') == {"ok": False}
    assert snapshot_of('{"ok": nul') == {"ok": None}


def test_unterminated_number_shows_only_what_is_already_valid() -> None:
    assert snapshot_of('{"n": 12') == {"n": 12}
    assert snapshot_of('{"n": 12.') == {}
    assert snapshot_of('{"n": -3.5e') == {}


def test_nested_containers_and_arrays() -> None:
    text = '{"files": [{"path": "a"}, {"path": "b"'
    # 未闭合的**值字符串**照样显示已读到的字符；只有连键都没读完的成员才整条省略。
    assert snapshot_of(text) == {"files": [{"path": "a"}, {"path": "b"}]}
    assert snapshot_of(text + "}]}") == {"files": [{"path": "a"}, {"path": "b"}]}


def test_root_scalar_and_array_are_parsed_too() -> None:
    assert snapshot_of("42") == 42
    assert snapshot_of("[1, 2") == [1, 2]


def test_text_after_the_root_value_is_ignored() -> None:
    assert snapshot_of('{"a": 1} trailing garbage') == {"a": 1}


# ------------------------------------------------------------------- 容错路径


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a" 1}', {"a": 1}),  # 缺冒号
        ('{"a": 1 "b": 2}', {"a": 1, "b": 2}),  # 缺逗号
        ('{"a": 1,}', {"a": 1}),  # 多余逗号
        ('{,"a": 1}', {"a": 1}),  # 开头的多余逗号
        ('{"a": [1, 2,]}', {"a": [1, 2]}),
        ('{"a": 1, "b": @}', {"a": 1}),  # 未知记号被丢弃
        ('{"a": 1} {"b": 2}', {"a": 1}),
        ("", None),
        ("not json at all", None),
    ],
)
def test_malformed_text_never_raises_and_drops_what_it_cannot_read(
    text: str, expected: object
) -> None:
    parser = StreamingJsonParser()
    parser.append(text)
    assert parser.snapshot() == expected


def test_snapshot_is_a_fresh_value() -> None:
    """快照不能被后续 append 改到：订阅者会把它存起来稍后比较。"""
    parser = StreamingJsonParser()
    parser.append('{"a": 1')
    first = parser.snapshot()
    parser.append(', "b": 2}')
    assert first == {"a": 1}
    assert parser.snapshot() == {"a": 1, "b": 2}


def test_snapshot_matches_json_loads_on_valid_documents() -> None:
    """对拍：合法 JSON 上，扫描器的结果必须与标准库逐值相等。"""
    documents = [
        "{}",
        "[]",
        "null",
        "true",
        "-0.5",
        "1e3",
        '{"a": {"b": [1, "x", null, false]}, "c": "\\u4f60\\n"}',
        '{"n": 12345678901234567890}',  # 超出 double 精度也要与 json.loads 一致
    ]
    for document in documents:
        parser = StreamingJsonParser()
        parser.append(document)
        assert parser.snapshot() == json.loads(document), document


# ------------------------------------------------------- ToolCallArgumentsStream


def test_arguments_stream_yields_only_objects() -> None:
    stream = ToolCallArgumentsStream()
    assert stream.append("[1, ") == {}  # 数组不是合法参数形状，保持空对象
    assert stream.append("2]") == {}
    arguments, error = stream.finish()
    assert arguments == {}
    assert error is not None and "must be a JSON object" in error


def test_arguments_stream_finish_reports_malformed_json_with_the_raw_text() -> None:
    stream = ToolCallArgumentsStream()
    stream.append('{"path": "a.txt"')
    arguments, error = stream.finish()
    assert arguments == {}
    assert error is not None
    assert error.endswith('Received arguments:\n{"path": "a.txt"')


def test_arguments_stream_finish_accepts_empty_text_as_no_arguments() -> None:
    assert ToolCallArgumentsStream().finish() == ({}, None)


# ------------------------------------------------------------- utils.json


def test_json_text_is_compact_and_keeps_non_ascii() -> None:
    assert json_text({"a": 1, "b": [1, 2], "c": "中文"}) == '{"a":1,"b":[1,2],"c":"中文"}'


def test_parse_tool_call_arguments_repairs_raw_control_characters() -> None:
    arguments, error = parse_tool_call_arguments('{"path": "a\nb"}')
    assert error is None
    assert arguments == {"path": "a\nb"}


def test_parse_tool_call_arguments_repairs_invalid_escapes() -> None:
    arguments, error = parse_tool_call_arguments('{"regex": "\\d+"}')
    assert error is None
    assert arguments == {"regex": "\\d+"}


def test_parse_tool_call_arguments_rejects_non_object() -> None:
    arguments, error = parse_tool_call_arguments("[1, 2]")
    assert arguments == {}
    assert error is not None and error.startswith("Tool arguments must be a JSON object")


def test_repair_json_leaves_valid_text_untouched() -> None:
    text = '{"a": "b\\n\\u4f60", "c": 1}'
    assert repair_json(text) == text
