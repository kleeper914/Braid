"""SDK 的 SSE 解析与文本提取。

服务端一帧是 ``id`` / ``event`` / ``data`` 三个字段，多行 ``data`` 要拼起来，注释行
忽略，流结束时没有空行收尾也要交付。这些规则只有逐帧构造才能验。
"""

from __future__ import annotations

from braid_coding_agent.sdk.events import (
    Event,
    FrameParser,
    last_assistant_text,
    parse_frames,
    text_of,
)
from braid_coding_agent.sdk.types import Session


def test_parse_single_frame() -> None:
    lines = ["id: 7", "event: message_end", 'data: {"seq": 7, "type": "message_end"}', ""]
    events = list(parse_frames(lines))
    assert events == [Event(type="message_end", data={"seq": 7, "type": "message_end"}, id="7")]


def test_parse_multiline_data_and_keepalive_comments() -> None:
    lines = [
        ": keepalive",
        "event: plan_update",
        'data: {"seq": 3,',
        'data:  "type": "plan_update"}',
        "",
    ]
    events = list(parse_frames(lines))
    assert len(events) == 1
    assert events[0].type == "plan_update"
    assert events[0].data == {"seq": 3, "type": "plan_update"}


def test_tail_frame_without_blank_line_is_delivered() -> None:
    events = list(parse_frames(["event: ready", 'data: {"seq": 0}']))
    assert [event.type for event in events] == ["ready"]


def test_non_object_data_is_wrapped() -> None:
    events = list(parse_frames(["data: 42", ""]))
    assert events[0].data == {"value": 42}


def test_invalid_json_is_kept_as_text() -> None:
    events = list(parse_frames(["data: not-json", ""]))
    assert events[0].data == {"value": "not-json"}


def test_event_seq_prefers_data_then_id() -> None:
    assert Event(type="x", data={"seq": 5}).seq == 5
    assert Event(type="x", data={}, id="9").seq == 9
    assert Event(type="x", data={}).seq is None


def test_frame_parser_resets_between_frames() -> None:
    parser = FrameParser()
    assert parser.feed("event: a") is None
    assert parser.feed('data: {"seq": 1}') is None
    first = parser.feed("")
    assert first is not None and first.type == "a"
    assert parser.feed("event: b") is None
    assert parser.feed("data: {}") is None
    second = parser.flush()
    assert second is not None and second.type == "b"


def test_text_of_joins_text_blocks_only() -> None:
    message = {
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "想一下"},
            {"type": "text", "text": "第一段"},
            {"type": "text", "text": "第二段"},
        ],
    }
    assert text_of(message) == "第一段第二段"


def test_last_assistant_text_ignores_user_messages() -> None:
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "问"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "答一"}]},
        {"role": "assistant", "content": [{"type": "text", "text": "答二"}]},
        {"role": "user", "content": [{"type": "text", "text": "再问"}]},
    ]
    assert last_assistant_text(messages) == "答二"


def test_session_from_wire_tolerates_missing_fields() -> None:
    session = Session.from_wire({"id": "abc", "cwd": "/proj"})
    assert session.id == "abc"
    assert session.name is None
    assert session.message_count == 0
    assert session.live is False
