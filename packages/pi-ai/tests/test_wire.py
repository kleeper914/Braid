"""S01 契约测试：消息协议的 JSON 往返。

四组断言，对应 PLAN S01 的四条契约：

1. **往返**：13 份真实形状的 fixture，读入再写回，结构完全相等。
2. **形态保持**：``content`` 的字符串 / 数组两种形态不被改写，但文本语义一致。
3. **前向兼容**：未知字段进 ``extra`` 并原样写回；显式字段不会被 ``extra`` 覆盖。
4. **失败路径**：时间戳、role、块类型放错位置都必须抛 ``WireError``，而不是静默降级。

golden 就是 ``fixtures/messages/*.json`` 本身：它们是"上游 TS 会写出的样子"，
所以断言写成 ``to_wire(from_wire(raw)) == raw``，而不是另存一份期望值。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from pi_ai.types import (
    AssistantMessage,
    ImageContent,
    JsonValue,
    Message,
    StopReason,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from pi_ai.wire import (
    WireError,
    content_text,
    message_from_wire,
    message_to_wire,
    system_message_text,
)

FIXTURE_DIR = Path(__file__).resolve().parents[3] / "fixtures" / "messages"

ROLE_TO_TYPE: dict[str, type[Message]] = {
    "system": SystemMessage,
    "user": UserMessage,
    "assistant": AssistantMessage,
    "toolResult": ToolResultMessage,
}


def fixture_paths() -> list[Path]:
    paths = sorted(FIXTURE_DIR.glob("*.json"))
    assert len(paths) >= 8, "PLAN S01 要求至少 8 份 fixture"
    return paths


def load_raw(name: str) -> dict[str, Any]:
    return json.loads((FIXTURE_DIR / name).read_text(encoding="utf-8"))


def load_message(name: str) -> Message:
    return message_from_wire(load_raw(name))


# --------------------------------------------------------------------- 1. 往返


@pytest.mark.parametrize("path", fixture_paths(), ids=lambda p: p.stem)
def test_round_trip_preserves_structure(path: Path) -> None:
    """读入再写回，必须与原 JSON 结构相等（不比较键顺序）。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert message_to_wire(message_from_wire(raw)) == raw


@pytest.mark.parametrize("path", fixture_paths(), ids=lambda p: p.stem)
def test_role_maps_to_expected_class(path: Path) -> None:
    raw = json.loads(path.read_text(encoding="utf-8"))
    message = message_from_wire(raw)
    assert isinstance(message, ROLE_TO_TYPE[raw["role"]])
    assert message.role == raw["role"]


def test_wire_omits_none_values() -> None:
    """``None`` 表示"不存在"，写回时省略键；唯一的 null 出现在 extra 里。

    ``user_future_fields.json`` 被排除：未知字段是**原样保留**的，里面本来就
    可能带 null（上游写法如此）。这与"显式字段省略 None"是两条不同的规则。
    """
    for path in fixture_paths():
        if path.stem == "user_future_fields":
            continue
        raw = json.loads(path.read_text(encoding="utf-8"))
        wire = message_to_wire(message_from_wire(raw))
        # sections 的值允许是 null：它表示"删除这一节"，是内容而不是缺失。
        nones = [p for p in _find_nones(wire) if not p.startswith("$.sections.")]
        assert nones == [], f"{path.stem} 写出了 null: {nones}"


# ----------------------------------------------------------------- 2. 形态保持


def test_user_text_content_stays_string() -> None:
    message = load_message("user_text.json")
    assert isinstance(message, UserMessage)
    assert isinstance(message.content, str)
    assert message_to_wire(message)["content"] == message.content


def test_user_blocks_content_stays_list() -> None:
    message = load_message("user_image.json")
    assert isinstance(message, UserMessage)
    assert isinstance(message.content, list)
    assert isinstance(message.content[0], TextContent)
    assert isinstance(message.content[1], ImageContent)
    assert message.content[1].mime_type == "image/png"


def test_system_string_content_stays_string() -> None:
    message = load_message("system_instructions.json")
    assert isinstance(message, SystemMessage)
    assert isinstance(message.content, str)
    assert message.sections is None


def test_content_text_is_form_agnostic() -> None:
    """同一段文本的两种形态，``content_text`` 结果一致。"""
    as_string = SystemMessage(timestamp=0, content="hello world")
    as_blocks = SystemMessage(
        timestamp=0, content=[TextContent(text="hello"), TextContent(text="world")]
    )
    assert content_text(as_string.content) == "hello world"
    assert content_text(as_blocks.content) == "hello\nworld"
    assert content_text(as_blocks.content, separator=" ") == "hello world"


def test_content_text_ignores_non_text_blocks() -> None:
    message = load_message("assistant_thinking.json")
    assert isinstance(message, AssistantMessage)
    assert content_text(message.content) == "It parses CLI flags, then hands control to `runAgent`."


def test_assistant_blocks_keep_order_and_signatures() -> None:
    message = load_message("assistant_thinking.json")
    assert isinstance(message, AssistantMessage)
    thinking, text = message.content
    assert isinstance(thinking, ThinkingContent)
    assert isinstance(text, TextContent)
    assert thinking.thinking_signature is not None
    assert thinking.redacted is False
    assert message.thinking_level == "medium"
    assert message.provider_thinking_level == "medium"
    assert message.response_model == "claude-sonnet-4-5-20250929"


def test_system_message_text_order() -> None:
    """``content`` 在前，``sections`` 按声明顺序在后，用空行分隔。"""
    message = SystemMessage(
        timestamp=0,
        content="base prompt",
        sections={"preamble": "P", "tools": "T", "removed": None, "empty": ""},
    )
    assert system_message_text(message) == "base prompt\n\nP\n\nT"


def test_system_message_text_skips_empty_content() -> None:
    message = load_message("system_section_patch.json")
    assert isinstance(message, SystemMessage)
    # content 是空字符串；docs 被置为 null 表示删除，不参与重放。
    assert system_message_text(message) == message.sections["skills"]  # type: ignore[index]


def test_system_message_text_replays_real_fixture() -> None:
    message = load_message("system_prompt_sections.json")
    assert isinstance(message, SystemMessage)
    text = system_message_text(message)
    sections = message.sections
    assert sections is not None
    preamble_at = text.index(sections["preamble"])
    tools_at = text.index(sections["tools"])
    cwd_at = text.index(sections["cwd"])
    assert preamble_at < tools_at < cwd_at
    assert text.startswith(sections["preamble"])


# ----------------------------------------------------------- 3. 前向兼容 / extra


def test_unknown_top_level_fields_are_preserved() -> None:
    raw = load_raw("user_future_fields.json")
    message = load_message("user_future_fields.json")
    assert message.extra == {"futureField": 1, "futureNested": {"a": [1, 2, 3], "b": None}}
    assert message_to_wire(message) == raw


def test_unknown_content_block_fields_are_preserved() -> None:
    """``thoughtSignature`` / ``namespace`` 不建模，但要原样带回去（PLAN §2.6）。"""
    message = load_message("assistant_tool_call_unparsed.json")
    assert isinstance(message, AssistantMessage)
    call = message.content[0]
    assert isinstance(call, ToolCall)
    assert call.extra["namespace"] == "mcp__fs"
    assert call.extra["thoughtSignature"].startswith("CikB")  # type: ignore[union-attr]
    assert call.arguments == {}
    assert call.arguments_error is not None and "not a JSON object" in call.arguments_error


def test_explicit_field_wins_over_extra() -> None:
    message = SystemMessage(
        timestamp=1, content="real", extra={"role": "user", "content": "fake", "futureField": 1}
    )
    wire = message_to_wire(message)
    assert wire["role"] == "system"
    assert wire["content"] == "real"
    assert wire["futureField"] == 1


def test_extra_takes_part_in_equality() -> None:
    """``extra`` 参与 ``__eq__``：否则"未知字段被丢掉"的测试会假通过。"""
    base = UserMessage(timestamp=1, content="hi")
    other = UserMessage(timestamp=1, content="hi", extra={"futureField": 1})
    assert base != other
    assert base == UserMessage(timestamp=1, content="hi")


# ------------------------------------------------------------------- 4. 失败路径


def test_unknown_role_is_rejected() -> None:
    with pytest.raises(WireError, match="未知消息 role"):
        message_from_wire({"role": "narrator", "content": "", "timestamp": 0})


def test_non_object_wire_is_rejected() -> None:
    with pytest.raises(WireError, match="必须是 JSON 对象"):
        message_from_wire([{"role": "user"}])  # type: ignore[arg-type]


def test_missing_timestamp_is_rejected() -> None:
    with pytest.raises(WireError, match="缺少 timestamp"):
        message_from_wire({"role": "user", "content": "hi"})


def test_iso_string_timestamp_is_rejected() -> None:
    """会话 entry 用 ISO 字符串，消息用毫秒整数；混用要报出可读原因。"""
    with pytest.raises(WireError, match="ISO 8601"):
        message_from_wire(
            {"role": "user", "content": "hi", "timestamp": "2024-12-03T14:00:00.000Z"}
        )


def test_bool_timestamp_is_rejected() -> None:
    with pytest.raises(WireError, match="bool"):
        message_from_wire({"role": "user", "content": "hi", "timestamp": True})


def test_fractional_timestamp_is_rejected() -> None:
    with pytest.raises(WireError, match="必须是整数"):
        message_from_wire({"role": "user", "content": "hi", "timestamp": 1733234400000.5})


def test_integral_float_timestamp_is_coerced() -> None:
    """JSON 里的 ``1e12`` 或 ``1.0`` 会被解析成 float，语义上仍是整数毫秒。"""
    message = message_from_wire({"role": "user", "content": "hi", "timestamp": 1733234400000.0})
    assert type(message.timestamp) is int
    assert message_to_wire(message)["timestamp"] == 1733234400000


def test_unknown_block_type_is_rejected() -> None:
    with pytest.raises(WireError, match=r"user.content\[0\].type 未知"):
        message_from_wire(
            {"role": "user", "content": [{"type": "audio", "data": "..."}], "timestamp": 0}
        )


def test_image_block_in_system_message_is_rejected() -> None:
    with pytest.raises(WireError, match="系统消息只装文本"):
        message_from_wire(
            {
                "role": "system",
                "content": [{"type": "image", "data": "AAA", "mimeType": "image/png"}],
                "timestamp": 0,
            }
        )


def test_thinking_block_in_user_message_is_rejected() -> None:
    with pytest.raises(WireError, match="只接受 text/image"):
        message_from_wire(
            {"role": "user", "content": [{"type": "thinking", "thinking": "x"}], "timestamp": 0}
        )


def test_assistant_content_must_be_blocks() -> None:
    with pytest.raises(WireError, match=r"assistant\.content 必须是内容块数组"):
        message_from_wire({"role": "assistant", "content": "plain text", "timestamp": 0})


def test_tool_result_content_is_required() -> None:
    with pytest.raises(WireError, match=r"toolResult\.content 必须是内容块数组"):
        message_from_wire(
            {"role": "toolResult", "toolCallId": "c1", "toolName": "read", "timestamp": 0}
        )


def test_invalid_stop_reason_is_rejected() -> None:
    with pytest.raises(WireError, match="stopReason 非法"):
        message_from_wire(
            {"role": "assistant", "content": [], "stopReason": "finished", "timestamp": 0}
        )


def test_non_object_arguments_is_rejected() -> None:
    with pytest.raises(WireError, match="必须是 JSON 对象"):
        message_from_wire(
            {
                "role": "assistant",
                "content": [{"type": "toolCall", "id": "c", "name": "read", "arguments": [1, 2]}],
                "timestamp": 0,
            }
        )


def test_write_rejects_non_message() -> None:
    with pytest.raises(TypeError, match="不是协议消息"):
        message_to_wire("hello")  # type: ignore[arg-type]


# --------------------------------------------------------------------- 其它细节


def test_stop_reason_literals_match_upstream() -> None:
    reasons: set[StopReason] = {
        "pending",
        "stop",
        "length",
        "toolUse",
        "error",
        "aborted",
        "deferred",
    }
    assert len(reasons) == 7


def test_tool_result_details_round_trip() -> None:
    message = load_message("tool_result_error.json")
    assert isinstance(message, ToolResultMessage)
    assert message.is_error is True
    assert message.details == {"exitCode": 1, "cancelled": False, "truncated": False}
    assert message.duration_ms == 12


def test_usage_numbers_stay_int() -> None:
    message = load_message("assistant_text.json")
    assert isinstance(message, AssistantMessage)
    usage = message.usage
    assert (usage.input, usage.output, usage.cache_read, usage.total_tokens) == (
        1284,
        62,
        1024,
        2370,
    )
    assert type(usage.input) is int
    assert usage.cost.total > 0


def test_usage_optional_counters_are_omitted_when_absent() -> None:
    message = load_message("assistant_text.json")
    wire = message_to_wire(message)
    usage = wire["usage"]
    assert isinstance(usage, dict)
    assert "reasoning" not in usage
    assert "cacheWrite1h" not in usage


def test_details_null_loses_the_key() -> None:
    """已知差异（PARITY.md P-01）：``details: null`` 读入后视为"没有 details"。

    上游 TS 区分 ``undefined``（键不存在）与 ``null``（键存在但为空）。Python 侧
    两者的语义都是"没有结构化细节"，因此统一成 ``None``，写回时省略键。
    这条测试固定的是**已知差异**，不是 bug；如果哪天引入 MISSING 哨兵，改这里。
    """
    raw = {
        "role": "toolResult",
        "toolCallId": "c1",
        "toolName": "read",
        "content": [],
        "details": None,
        "isError": False,
        "timestamp": 0,
    }
    wire = message_to_wire(message_from_wire(raw))
    assert "details" not in wire


def test_thinking_redacted_is_only_written_when_true() -> None:
    """上游只在被遮蔽时写 ``redacted: true``；写 false 会多出 TS 不产生的键。"""
    assert "redacted" not in message_to_wire(_assistant_with(ThinkingContent(thinking="x")))
    assert message_to_wire(_assistant_with(ThinkingContent(thinking="x", redacted=True)))[
        "content"
    ] == [{"type": "thinking", "thinking": "x", "redacted": True}]


def _assistant_with(block: ThinkingContent) -> AssistantMessage:
    return AssistantMessage(timestamp=0, content=[block])


def test_nested_json_values_survive_round_trip() -> None:
    """``JsonValue`` 递归别名要能承载任意嵌套（工具 schema 就是这么用的）。"""
    message = load_message("system_prompt_sections.json")
    assert isinstance(message, SystemMessage)
    assert message.tools_added is not None
    params = message.tools_added[0].parameters
    assert params["properties"]["path"] == {
        "type": "string",
        "description": "Path to the file to read",
    }
    assert (
        message_to_wire(message)["toolsAdded"]
        == load_raw("system_prompt_sections.json")["toolsAdded"]
    )


def _find_nones(value: JsonValue, path: str = "$") -> list[str]:
    found: list[str] = []
    if value is None:
        found.append(path)
    elif isinstance(value, dict):
        for key, item in value.items():
            found.extend(_find_nones(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_find_nones(item, f"{path}[{index}]"))
    return found


def test_find_nones_helper_is_not_vacuous() -> None:
    """确保上一条测试用的工具本身有效（避免它永远返回空列表）。"""
    assert _find_nones({"a": None, "b": [None, 1]}) == ["$.a", "$.b[0]"]
