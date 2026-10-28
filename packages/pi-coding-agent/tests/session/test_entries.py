"""会话条目与 wire 映射的契约测试：往返相等、未知字段保留、非法输入快速失败。"""

from __future__ import annotations

import pytest

from pi_ai.types import (
    AssistantMessage,
    SystemMessage,
    TextContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from pi_coding_agent.session.entries import (
    CompactionEntry,
    ContextEditEntry,
    ContextReplacement,
    CustomEntry,
    CustomMessage,
    LabelEntry,
    SessionEntry,
    SessionFormatError,
    SessionHeader,
    SessionInfoEntry,
    SessionMessageEntry,
    UnknownEntry,
    entry_from_wire,
    entry_to_wire,
    iso_from_ms,
    ms_from_iso,
    session_entry_to_context_messages,
)


def round_trip(entry: SessionEntry | SessionHeader) -> SessionEntry | SessionHeader:
    """typed → wire → typed。"""
    return entry_from_wire(entry_to_wire(entry))


def user_message(text: str, timestamp: int = 1) -> UserMessage:
    return UserMessage(timestamp=timestamp, content=text)


def assistant_message(text: str, timestamp: int = 2) -> AssistantMessage:
    return AssistantMessage(
        timestamp=timestamp,
        content=[TextContent(text=text)],
        api="openai-completions",
        provider="deepseek",
        model="deepseek-chat",
        usage=Usage(input=1, output=1, total_tokens=2),
        stop_reason="stop",
    )


# ------------------------------------------------------------------ 时间换算


def test_iso_ms_round_trip() -> None:
    assert iso_from_ms(0) == "1970-01-01T00:00:00.000Z"
    assert iso_from_ms(1_733_234_400_123) == "2024-12-03T14:00:00.123Z"
    assert ms_from_iso("2024-12-03T14:00:00.123Z") == 1_733_234_400_123
    assert ms_from_iso("1970-01-01T00:00:00.000Z") == 0


def test_ms_from_iso_rejects_garbage() -> None:
    with pytest.raises(SessionFormatError):
        ms_from_iso("not-a-date")


# ------------------------------------------------------------------ 头与消息条目


def test_header_round_trip() -> None:
    header = SessionHeader(id="s1", timestamp="2026-01-01T00:00:00.000Z", cwd="/proj")
    restored = round_trip(header)
    assert isinstance(restored, SessionHeader)
    assert restored.id == "s1"
    assert restored.version == 3
    assert restored.cwd == "/proj"
    assert restored.parent_session is None


def test_header_keeps_parent_session_and_missing_version() -> None:
    # v1 头没有 version 键；parentSession 指向被 fork 的源文件。
    wire = {
        "type": "session",
        "id": "s1",
        "timestamp": "2026-01-01T00:00:00.000Z",
        "cwd": "/proj",
        "parentSession": "/elsewhere/session.jsonl",
    }
    restored = entry_from_wire(wire)
    assert isinstance(restored, SessionHeader)
    assert restored.version is None
    assert restored.parent_session == "/elsewhere/session.jsonl"
    assert "version" not in entry_to_wire(restored)


def test_message_entries_round_trip_with_original_content_shape() -> None:
    for message in (
        user_message("hello"),
        assistant_message("hi there"),
        SystemMessage(timestamp=0, content="", sections={"preamble": "Be nice."}),
        ToolResultMessage(
            tool_call_id="call_1",
            tool_name="bash",
            timestamp=3,
            content=[TextContent(text="output")],
        ),
        CustomMessage(custom_type="my-ext", timestamp=4, content="injected", display=True),
    ):
        restored = round_trip(
            SessionMessageEntry(
                id="aabbccdd", parent_id=None, timestamp="2026-01-01T00:00:00.000Z", message=message
            )
        )
        assert isinstance(restored, SessionMessageEntry)
        assert restored.message == message


def test_unknown_extra_field_survives_round_trip() -> None:
    wire = {
        "type": "message",
        "id": "aabbccdd",
        "parentId": None,
        "timestamp": "2026-01-01T00:00:00.000Z",
        "futureField": 1,
        "message": {"role": "user", "content": "hi", "timestamp": 1},
    }
    restored = entry_from_wire(wire)
    assert isinstance(restored, SessionMessageEntry)
    assert restored.extra == {"futureField": 1}
    written = entry_to_wire(restored)
    assert written["futureField"] == 1
    assert written["message"] == wire["message"]


def test_unknown_entry_type_stays_a_tree_node() -> None:
    wire = {
        "type": "futureThing",
        "id": "ccddeeff",
        "parentId": None,
        "timestamp": "2026-01-01T00:00:00.000Z",
        "payload": {"deep": True},
    }
    restored = entry_from_wire(wire)
    assert isinstance(restored, UnknownEntry)
    assert restored.id == "ccddeeff"
    assert restored.type == "futureThing"
    assert entry_to_wire(restored) == wire
    # 未知条目仍是树节点，但不贡献上下文
    assert session_entry_to_context_messages(restored) == []


def test_projection_roles_are_rejected_in_message_entries() -> None:
    for role in ("branchSummary", "compactionSummary"):
        wire = {
            "type": "message",
            "id": "aabbccdd",
            "parentId": None,
            "timestamp": "2026-01-01T00:00:00.000Z",
            "message": {"role": role, "summary": "x", "timestamp": 1},
        }
        with pytest.raises(SessionFormatError):
            entry_from_wire(wire)


def test_unknown_message_role_is_rejected() -> None:
    wire = {
        "type": "message",
        "id": "aabbccdd",
        "parentId": None,
        "timestamp": "2026-01-01T00:00:00.000Z",
        "message": {"role": "fromTheFuture", "timestamp": 1},
    }
    with pytest.raises(SessionFormatError):
        entry_from_wire(wire)


def test_custom_message_with_missing_custom_type_is_lenient() -> None:
    # v2 hookMessage 迁移后可能没有 customType；读入宽松，不卡会话恢复。
    wire = {
        "type": "message",
        "id": "aabbccdd",
        "parentId": None,
        "timestamp": "2026-01-01T00:00:00.000Z",
        "message": {"role": "custom", "content": "from a hook", "display": True, "timestamp": 1},
    }
    restored = entry_from_wire(wire)
    assert isinstance(restored, SessionMessageEntry)
    assert isinstance(restored.message, CustomMessage)
    assert restored.message.custom_type == ""
    assert restored.message.display is True


# ------------------------------------------------------------------ 状态条目


def test_compaction_round_trip_with_checkpoint() -> None:
    entry = CompactionEntry(
        id="c1",
        parent_id="p1",
        timestamp="2026-01-01T00:00:00.000Z",
        summary="之前讨论了 X",
        first_kept_entry_id="p1",
        tokens_before=5000,
        usage=Usage(input=10, output=20, total_tokens=30),
        system_message=SystemMessage(timestamp=0, content="You are helpful."),
    )
    assert round_trip(entry) == entry


def test_label_entry_omits_null_label_key() -> None:
    cleared = LabelEntry(
        id="l1", parent_id=None, timestamp="2026-01-01T00:00:00.000Z", target_id="m1", label=None
    )
    written = entry_to_wire(cleared)
    assert "label" not in written  # 与上游 undefined 语义一致：清除时不写键
    assert entry_from_wire(written) == cleared

    labelled = round_trip(
        LabelEntry(
            id="l1",
            parent_id=None,
            timestamp="2026-01-01T00:00:00.000Z",
            target_id="m1",
            label="checkpoint",
        )
    )
    assert isinstance(labelled, LabelEntry)
    assert labelled.label == "checkpoint"


def test_context_edit_round_trip() -> None:
    omitted = ContextEditEntry(
        id="e1",
        parent_id=None,
        timestamp="2026-01-01T00:00:00.000Z",
        target_id="m1",
        replacement=None,
    )
    written = entry_to_wire(omitted)
    assert written["replacement"] is None  # 上游显式写 null
    assert entry_from_wire(written) == omitted

    replaced = round_trip(
        ContextEditEntry(
            id="e2",
            parent_id=None,
            timestamp="2026-01-01T00:00:00.000Z",
            target_id="m1",
            replacement=ContextReplacement(content="new text"),
        )
    )
    assert isinstance(replaced, ContextEditEntry)
    assert replaced.replacement is not None
    assert replaced.replacement.content == "new text"


def test_custom_and_session_info_round_trip() -> None:
    custom = round_trip(
        CustomEntry(
            id="c1",
            parent_id=None,
            timestamp="2026-01-01T00:00:00.000Z",
            custom_type="state",
            data={"n": 1},
        )
    )
    assert isinstance(custom, CustomEntry)
    assert custom.data == {"n": 1}
    info = round_trip(
        SessionInfoEntry(
            id="i1", parent_id=None, timestamp="2026-01-01T00:00:00.000Z", name="重构会话"
        )
    )
    assert isinstance(info, SessionInfoEntry)
    assert info.name == "重构会话"


def test_entry_missing_id_is_rejected() -> None:
    with pytest.raises(SessionFormatError):
        entry_from_wire(
            {
                "type": "label",
                "parentId": None,
                "timestamp": "2026-01-01T00:00:00.000Z",
                "targetId": "m1",
            }
        )
