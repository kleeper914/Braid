"""投影契约测试：从裸条目列表算模型上下文。

对应上游 ``test/session-manager/build-context.test.ts`` 的全部场景，外加
context_edit 与"更早压缩条目不贡献消息"两个分支。
"""

from __future__ import annotations

from pi_ai.types import AssistantMessage, SystemMessage, TextContent, Usage, UserMessage
from pi_coding_agent.session.entries import (
    BranchSummaryEntry,
    CompactionEntry,
    ContextEditEntry,
    ContextReplacement,
    CustomEntry,
    ModelChangeEntry,
    SessionEntry,
    SessionMessageEntry,
    ThinkingLevelChangeEntry,
)
from pi_coding_agent.session.projection import build_context_entries, build_session_context


def msg(id: str, parent_id: str | None, role: str, text: str) -> SessionMessageEntry:
    base = {"id": id, "parent_id": parent_id, "timestamp": "2025-01-01T00:00:00.000Z"}
    if role == "user":
        return SessionMessageEntry(message=UserMessage(timestamp=1, content=text), **base)
    return SessionMessageEntry(
        message=AssistantMessage(
            timestamp=1,
            content=[TextContent(text=text)],
            api="anthropic-messages",
            provider="anthropic",
            model="claude-test",
            usage=Usage(input=1, output=1, total_tokens=2),
            stop_reason="stop",
        ),
        **base,
    )


def compaction(
    id: str, parent_id: str | None, summary: str, first_kept_entry_id: str
) -> CompactionEntry:
    return CompactionEntry(
        id=id,
        parent_id=parent_id,
        timestamp="2025-01-01T00:00:00.000Z",
        summary=summary,
        first_kept_entry_id=first_kept_entry_id,
        tokens_before=1000,
    )


def branch_summary(
    id: str, parent_id: str | None, summary: str, from_id: str
) -> BranchSummaryEntry:
    return BranchSummaryEntry(
        id=id,
        parent_id=parent_id,
        timestamp="2025-01-01T00:00:00.000Z",
        from_id=from_id,
        summary=summary,
    )


def custom(id: str, parent_id: str | None, custom_type: str, data: object = None) -> CustomEntry:
    return CustomEntry(
        id=id,
        parent_id=parent_id,
        timestamp="2025-01-01T00:00:00.000Z",
        custom_type=custom_type,
        data=data,  # type: ignore[arg-type]
    )


def thinking_level(id: str, parent_id: str | None, level: str) -> ThinkingLevelChangeEntry:
    return ThinkingLevelChangeEntry(
        id=id, parent_id=parent_id, timestamp="2025-01-01T00:00:00.000Z", thinking_level=level
    )


def model_change(id: str, parent_id: str | None, provider: str, model_id: str) -> ModelChangeEntry:
    return ModelChangeEntry(
        id=id,
        parent_id=parent_id,
        timestamp="2025-01-01T00:00:00.000Z",
        provider=provider,
        model_id=model_id,
    )


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(block.text for block in content if isinstance(block, TextContent))


# ------------------------------------------------------------------ 平凡场景


def test_empty_entries_give_empty_context() -> None:
    context = build_session_context([])
    assert context.messages == []
    assert context.thinking_level == "off"
    assert context.model is None


def test_simple_conversation() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        msg("2", "1", "assistant", "hi there"),
        msg("3", "2", "user", "how are you"),
        msg("4", "3", "assistant", "great"),
    ]
    context = build_session_context(entries)
    assert [message.role for message in context.messages] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]


def test_tracks_thinking_level_changes() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        thinking_level("2", "1", "high"),
        msg("3", "2", "assistant", "thinking hard"),
    ]
    context = build_session_context(entries)
    assert context.thinking_level == "high"
    assert len(context.messages) == 2


def test_tracks_model_from_assistant_message() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        msg("2", "1", "assistant", "hi"),
    ]
    context = build_session_context(entries)
    assert context.model is not None
    assert (context.model.provider, context.model.model_id) == ("anthropic", "claude-test")


def test_assistant_message_overrides_model_change() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        model_change("2", "1", "openai", "gpt-4"),
        msg("3", "2", "assistant", "hi"),
    ]
    context = build_session_context(entries)
    assert context.model is not None
    assert (context.model.provider, context.model.model_id) == ("anthropic", "claude-test")


# ------------------------------------------------------------------ 压缩


def test_compaction_replaces_summarized_range() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "first"),
        msg("2", "1", "assistant", "response1"),
        msg("3", "2", "user", "second"),
        msg("4", "3", "assistant", "response2"),
        compaction("5", "4", "Summary of first two turns", "3"),
        msg("6", "5", "user", "third"),
        msg("7", "6", "assistant", "response3"),
    ]
    context = build_session_context(entries)
    # 摘要 + 保留(3,4) + 之后(6,7)
    assert len(context.messages) == 5
    assert "Summary of first two turns" in context.messages[0].summary
    assert text_of(context.messages[1]) == "second"
    assert text_of(context.messages[2]) == "response2"
    assert text_of(context.messages[3]) == "third"
    assert text_of(context.messages[4]) == "response3"


def test_compaction_keeping_from_first_message() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "first"),
        msg("2", "1", "assistant", "response"),
        compaction("3", "2", "Empty summary", "1"),
        msg("4", "3", "user", "second"),
    ]
    context = build_session_context(entries)
    assert len(context.messages) == 4
    assert "Empty summary" in context.messages[0].summary


def test_multiple_compactions_use_latest() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "a"),
        msg("2", "1", "assistant", "b"),
        compaction("3", "2", "First summary", "1"),
        msg("4", "3", "user", "c"),
        msg("5", "4", "assistant", "d"),
        compaction("6", "5", "Second summary", "4"),
        msg("7", "6", "user", "e"),
    ]
    context = build_session_context(entries)
    assert len(context.messages) == 4
    assert "Second summary" in context.messages[0].summary


def test_context_entries_keep_custom_entries_and_skip_messages_for_them() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "first"),
        custom("2", "1", "old-state", {"hidden": True}),
        msg("3", "2", "assistant", "response1"),
        custom("4", "3", "kept-card", {"title": "Kept"}),
        msg("5", "4", "user", "second"),
        compaction("6", "5", "Summary", "4"),
        custom("7", "6", "after-card", {"title": "After"}),
        msg("8", "7", "assistant", "response2"),
    ]
    assert [entry.id for entry in build_context_entries(entries)] == ["6", "4", "5", "7", "8"]
    context = build_session_context(entries)
    assert [message.role for message in context.messages] == [
        "compactionSummary",
        "user",
        "assistant",
    ]


def test_settings_read_from_full_path_even_before_compaction() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "first"),
        thinking_level("2", "1", "high"),
        msg("3", "2", "assistant", "response1"),
        msg("4", "3", "user", "second"),
        compaction("5", "4", "Summary", "4"),
    ]
    context = build_session_context(entries)
    assert context.thinking_level == "high"
    assert [message.role for message in context.messages] == ["compactionSummary", "user"]


def test_older_compaction_on_path_contributes_no_messages() -> None:
    # 保留区间横跨了更早的压缩条目：它仍占树位，但模型只看到最新检查点与摘要。
    entries: list[SessionEntry] = [
        msg("1", None, "user", "a"),
        compaction("2", "1", "old summary", "1"),
        msg("3", "2", "user", "b"),
        msg("4", "3", "assistant", "c"),
        compaction("5", "4", "new summary", "3"),
        msg("6", "5", "user", "d"),
    ]
    context = build_session_context(entries)
    assert [message.role for message in context.messages] == [
        "compactionSummary",
        "user",
        "assistant",
        "user",
    ]
    assert "new summary" in context.messages[0].summary


# ------------------------------------------------------------------ 分支


def test_follows_path_to_specified_leaf() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "start"),
        msg("2", "1", "assistant", "response"),
        msg("3", "2", "user", "branch A"),
        msg("4", "2", "user", "branch B"),
    ]
    context_a = build_session_context(entries, "3")
    assert len(context_a.messages) == 3
    assert text_of(context_a.messages[2]) == "branch A"

    context_b = build_session_context(entries, "4")
    assert len(context_b.messages) == 3
    assert text_of(context_b.messages[2]) == "branch B"


def test_branch_summary_joins_the_path() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "start"),
        msg("2", "1", "assistant", "response"),
        msg("3", "2", "user", "abandoned path"),
        branch_summary("4", "2", "Summary of abandoned work", "3"),
        msg("5", "4", "user", "new direction"),
    ]
    context = build_session_context(entries, "5")
    assert len(context.messages) == 4
    assert "Summary of abandoned work" in context.messages[2].summary
    assert text_of(context.messages[3]) == "new direction"


def test_complex_tree_with_branches_and_compaction() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "start"),
        msg("2", "1", "assistant", "r1"),
        msg("3", "2", "user", "q2"),
        msg("4", "3", "assistant", "r2"),
        compaction("5", "4", "Compacted history", "3"),
        msg("6", "5", "user", "q3"),
        msg("7", "6", "assistant", "r3"),
        # 从 3 分出的被放弃分支
        msg("8", "3", "user", "wrong path"),
        msg("9", "8", "assistant", "wrong response"),
        # 回到 3，带分支摘要
        branch_summary("10", "3", "Tried wrong approach", "9"),
        msg("11", "10", "user", "better approach"),
    ]
    context_main = build_session_context(entries, "7")
    assert len(context_main.messages) == 5
    assert "Compacted history" in context_main.messages[0].summary
    assert text_of(context_main.messages[1]) == "q2"
    assert text_of(context_main.messages[2]) == "r2"
    assert text_of(context_main.messages[3]) == "q3"
    assert text_of(context_main.messages[4]) == "r3"

    context_branch = build_session_context(entries, "11")
    assert len(context_branch.messages) == 5
    assert text_of(context_branch.messages[0]) == "start"
    assert text_of(context_branch.messages[1]) == "r1"
    assert text_of(context_branch.messages[2]) == "q2"
    assert "Tried wrong approach" in context_branch.messages[3].summary
    assert text_of(context_branch.messages[4]) == "better approach"


# ------------------------------------------------------------------ 边界


def test_unknown_leaf_id_falls_back_to_last_entry() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        msg("2", "1", "assistant", "hi"),
    ]
    context = build_session_context(entries, "nonexistent")
    assert len(context.messages) == 2


def test_orphan_entry_stands_alone() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        msg("2", "missing", "assistant", "orphan"),
    ]
    context = build_session_context(entries, "2")
    assert len(context.messages) == 1


# ------------------------------------------------------------------ context_edit


def test_context_edit_omits_target_from_context() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        msg("2", "1", "assistant", "to be omitted"),
        msg("3", "2", "user", "next"),
    ]
    entries.append(
        ContextEditEntry(
            id="4",
            parent_id="3",
            timestamp="2025-01-01T00:00:00.000Z",
            target_id="2",
            replacement=None,
        )
    )
    context = build_session_context(entries)
    assert [text_of(message) for message in context.messages] == ["hello", "next"]


def test_context_edit_replaces_only_content() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        msg("2", "1", "assistant", "original"),
    ]
    entries.append(
        ContextEditEntry(
            id="3",
            parent_id="2",
            timestamp="2025-01-01T00:00:00.000Z",
            target_id="2",
            replacement=ContextReplacement(content="edited"),
        )
    )
    context = build_session_context(entries)
    assistant = context.messages[1]
    assert isinstance(assistant, AssistantMessage)
    # 字符串替换对 assistant 归一成一个 text 块，角色与元数据保留
    assert text_of(assistant) == "edited"
    assert assistant.provider == "anthropic"
    assert assistant.model == "claude-test"


def test_latest_context_edit_wins() -> None:
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        msg("2", "1", "assistant", "original"),
        ContextEditEntry(
            id="3",
            parent_id="2",
            timestamp="2025-01-01T00:00:00.000Z",
            target_id="2",
            replacement=ContextReplacement(content="first edit"),
        ),
        ContextEditEntry(
            id="4",
            parent_id="3",
            timestamp="2025-01-01T00:00:00.000Z",
            target_id="2",
            replacement=ContextReplacement(content="second edit"),
        ),
    ]
    context = build_session_context(entries)
    assert text_of(context.messages[1]) == "second edit"


def test_context_edit_is_branch_relative() -> None:
    # 编辑在分支上；导航到编辑之前的点，目标条目恢复原样。
    entries: list[SessionEntry] = [
        msg("1", None, "user", "hello"),
        msg("2", "1", "assistant", "original"),
        msg("3", "2", "user", "next"),
    ]
    entries.append(
        ContextEditEntry(
            id="4",
            parent_id="3",
            timestamp="2025-01-01T00:00:00.000Z",
            target_id="2",
            replacement=ContextReplacement(content="edited"),
        )
    )
    before_edit = build_session_context(entries, "3")
    assert text_of(before_edit.messages[1]) == "original"
    after_edit = build_session_context(entries)  # 叶子是编辑条目
    assert text_of(after_edit.messages[1]) == "edited"


def test_system_message_is_not_editable_target() -> None:
    # context_edit 的目标校验在 manager 层；投影层对系统消息原样保留替换免疫。
    entries: list[SessionEntry] = [
        SessionMessageEntry(
            id="1",
            parent_id=None,
            timestamp="2025-01-01T00:00:00.000Z",
            message=SystemMessage(timestamp=0, content="keep me"),
        ),
        msg("2", "1", "user", "hello"),
        ContextEditEntry(
            id="3",
            parent_id="2",
            timestamp="2025-01-01T00:00:00.000Z",
            target_id="1",
            replacement=ContextReplacement(content="should not apply"),
        ),
    ]
    context = build_session_context(entries)
    system = context.messages[0]
    assert isinstance(system, SystemMessage)
    assert system.content == "keep me"
