"""S15 契约测试：切点查找与压缩准备。

对应 PLAN S15 测试清单："构造 20 条消息，阈值调低：断言切点、保留条数"；
"切点落在 toolResult：自动前移到 assistant"；"重复压缩：第二次的摘要输入
包含第一次保留的消息"。全部在内存会话上构造，不经过模型。
"""

from __future__ import annotations

from pi_ai.types import (
    AssistantMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from pi_coding_agent.compaction import CompactionSettings, prepare_compaction
from pi_coding_agent.session import SessionManager

BIG = "x" * 36  # 36 字符 → 9 token；配合 3 字符前缀凑 10 token。
FILLER = "a" * 40  # 40 字符 → 10 token。


def turn(manager: SessionManager, label: str, *, tool_call: bool = False) -> tuple[str, str | None]:
    """追加一轮 user + assistant（可选带工具调用与结果），返回两条目的 id。"""
    user_id = manager.append_message(
        UserMessage(timestamp=0, content=[TextContent(text=f"{label}{BIG}")])
    )
    if not tool_call:
        assistant_id = manager.append_message(
            AssistantMessage(
                timestamp=0,
                content=[TextContent(text=FILLER)],
                api="faux",
                provider="faux",
                model="faux-1",
                stop_reason="stop",
            )
        )
        return user_id, assistant_id
    call = ToolCall(id=f"tool:{label}", name="read", arguments={"path": f"/{label}.txt"})
    assistant_id = manager.append_message(
        AssistantMessage(
            timestamp=0,
            content=[call],
            api="faux",
            provider="faux",
            model="faux-1",
            stop_reason="toolUse",
        )
    )
    manager.append_message(
        ToolResultMessage(
            timestamp=0, tool_call_id=call.id, tool_name="read", content=[TextContent(text=FILLER)]
        )
    )
    return user_id, assistant_id


def entry_ids(manager: SessionManager) -> list[str]:
    return [entry.id for entry in manager.get_branch()]


# ------------------------------------------------------------------ 预算内的切点


def test_cut_point_keeps_the_recent_budget_at_user_boundaries() -> None:
    manager = SessionManager.in_memory()
    turn(manager, "u1")
    turn(manager, "u2")
    u3, _ = turn(manager, "u3")

    preparation = prepare_compaction(
        manager.get_branch(), CompactionSettings(keep_recent_tokens=20)
    )

    assert preparation is not None
    assert preparation.first_kept_entry_id == u3
    assert preparation.is_split_turn is False
    summarized_roles = [message.role for message in preparation.messages_to_summarize]
    # 切在第三轮的 user 前：前两轮全部被摘要。
    assert summarized_roles == ["user", "assistant", "user", "assistant"]
    assert preparation.turn_prefix_messages == []


# ------------------------------------------------------------------ toolResult 不做切点


def test_cut_point_moves_off_a_tool_result_to_its_assistant() -> None:
    manager = SessionManager.in_memory()
    turn(manager, "u1", tool_call=True)
    _, a2 = turn(manager, "u2", tool_call=True)

    preparation = prepare_compaction(
        manager.get_branch(), CompactionSettings(keep_recent_tokens=10)
    )

    assert preparation is not None
    # 尾部的 toolResult 自己就超了预算：切点前移到它的 assistant 工具调用上，
    # 绝不能把结果和调用分家。切在 assistant 上构成 split turn：
    # 被切断回合的前缀（u2）单独成段，进回合前缀摘要。
    assert preparation.first_kept_entry_id == a2
    assert preparation.is_split_turn is True
    assert [message.role for message in preparation.messages_to_summarize] == [
        "user",
        "assistant",
        "toolResult",
    ]
    assert [message.role for message in preparation.turn_prefix_messages] == ["user"]


# ------------------------------------------------------------------ split turn


def test_single_span_exceeding_budget_becomes_a_split_turn() -> None:
    manager = SessionManager.in_memory()
    # 一轮巨大的 user span：u1 (100 token) + a1 + a2（各 10 token）。
    manager.append_message(UserMessage(timestamp=0, content="x" * 400))
    manager.append_message(
        AssistantMessage(
            timestamp=0,
            content=[TextContent(text=FILLER)],
            api="faux",
            provider="faux",
            model="faux-1",
            stop_reason="stop",
        )
    )
    a2 = manager.append_message(
        AssistantMessage(
            timestamp=0,
            content=[TextContent(text=FILLER)],
            api="faux",
            provider="faux",
            model="faux-1",
            stop_reason="stop",
        )
    )

    preparation = prepare_compaction(
        manager.get_branch(), CompactionSettings(keep_recent_tokens=10)
    )

    assert preparation is not None
    assert preparation.is_split_turn is True
    # a2 是切点（保留），u1..a2 之前的区间是回合前缀；没有更早的历史，摘要输入为空。
    assert preparation.first_kept_entry_id == a2
    assert preparation.messages_to_summarize == []
    assert [message.role for message in preparation.turn_prefix_messages] == ["user", "assistant"]


# ------------------------------------------------------------------ 重复压缩


def test_repeated_compaction_resumes_from_the_previous_boundary() -> None:
    manager = SessionManager.in_memory()
    turn(manager, "u1")
    _, a2 = turn(manager, "u2")
    manager.append_compaction(summary="第一次摘要", tokens_before=42, first_kept_entry_id=a2)
    turn(manager, "u3")

    preparation = prepare_compaction(
        manager.get_branch(), CompactionSettings(keep_recent_tokens=10)
    )

    assert preparation is not None
    # 摘要从上次压缩的保留边界（a2）开始，而不是从压缩条目开始：
    # u1/u2 已被上一次压缩替换出投影，这次能摘要的只有上次幸存的消息。
    assert preparation.previous_summary == "第一次摘要"
    assert [message.role for message in preparation.messages_to_summarize] == ["assistant"]


def test_no_second_compaction_when_the_branch_ends_with_one() -> None:
    manager = SessionManager.in_memory()
    turn(manager, "u1")
    manager.append_compaction(summary="只有一次", tokens_before=42, first_kept_entry_id="whatever")

    assert prepare_compaction(manager.get_branch(), CompactionSettings()) is None


# ------------------------------------------------------------------ 恢复省略与元数据


def test_omitted_recovery_attempt_is_swept_into_the_summarized_span() -> None:
    manager = SessionManager.in_memory()
    manager.append_message(UserMessage(timestamp=0, content="x" * 400))
    a1 = manager.append_message(
        AssistantMessage(
            timestamp=0,
            content=[TextContent(text=FILLER)],
            api="faux",
            provider="faux",
            model="faux-1",
            stop_reason="stop",
        )
    )
    manager.append_context_edit(a1, None)  # S14 的恢复省略：失败尝试离开投影。

    preparation = prepare_compaction(
        manager.get_branch(), CompactionSettings(keep_recent_tokens=50)
    )

    assert preparation is not None
    # 预算在可见区间里爆掉，切点之后的尾缀恰好是"被省略的失败尝试 + 它的
    # omission 编辑"：整体前移一格，失败尝试划进回合前缀摘要而不是保留区。
    assert preparation.first_kept_entry_id == a1
    assert preparation.is_split_turn is True
    assert preparation.messages_to_summarize == []
    assert [message.role for message in preparation.turn_prefix_messages] == ["user"]


def test_visible_input_after_the_budget_blocks_the_suffix_advance() -> None:
    manager = SessionManager.in_memory()
    manager.append_message(UserMessage(timestamp=0, content="x" * 400))
    turn(manager, "u2")  # 可见的用户输入：绝不能因为省略尾缀被划进摘要。
    _, a3 = turn(manager, "u3")
    manager.append_context_edit(a3, None)

    # 尾缀里有未省略的可见输入：不前移。切点停在第一条 user 之前，
    # 摘要输入为空 → 没什么可压缩。
    assert (
        prepare_compaction(manager.get_branch(), CompactionSettings(keep_recent_tokens=50)) is None
    )


def test_metadata_entries_before_the_cut_stay_with_the_kept_range() -> None:
    manager = SessionManager.in_memory()
    turn(manager, "u1")
    _, a1 = turn(manager, "u2")
    label_id = manager.append_label(a1, "checkpoint")
    # 两条 15 token 的大消息，把预算逼到在 u2 处爆掉。
    manager.append_message(UserMessage(timestamp=0, content="u2" + "x" * 55))
    manager.append_message(
        AssistantMessage(
            timestamp=0,
            content=[TextContent(text="a" * 57)],
            api="faux",
            provider="faux",
            model="faux-1",
            stop_reason="stop",
        )
    )

    preparation = prepare_compaction(
        manager.get_branch(), CompactionSettings(keep_recent_tokens=20)
    )

    assert preparation is not None
    # label 在切点之前且不影响上下文：切点回退到它，让保留区贴着元数据一起走。
    assert preparation.first_kept_entry_id == label_id
    assert [message.role for message in preparation.messages_to_summarize] == ["user", "assistant"]


# ------------------------------------------------------------------ 拒绝压缩的情形


def test_tiny_session_has_nothing_to_compact() -> None:
    manager = SessionManager.in_memory()
    manager.append_message(UserMessage(timestamp=0, content="你好"))

    # 预算永远达不到：切点停在第一条 user 前，摘要输入为空 → None。
    assert prepare_compaction(manager.get_branch(), CompactionSettings()) is None


def test_file_operations_accumulate_across_compactions() -> None:
    manager = SessionManager.in_memory()
    manager.append_message(UserMessage(timestamp=0, content="u1" + BIG))
    manager.append_message(
        AssistantMessage(
            timestamp=0,
            content=[
                ToolCall(id="t1", name="read", arguments={"path": "/a.ts"}),
                ToolCall(id="t2", name="edit", arguments={"path": "/b.ts"}),
                ToolCall(id="t3", name="grep", arguments={"pattern": "x"}),
            ],
            api="faux",
            provider="faux",
            model="faux-1",
            stop_reason="toolUse",
        )
    )
    turn(manager, "u2")
    preparation = prepare_compaction(
        manager.get_branch(), CompactionSettings(keep_recent_tokens=20)
    )

    assert preparation is not None
    # 工具调用所在的助手消息落在摘要区间里，它的文件操作被收集；
    # read 与 edit 各自入册，grep 没有路径参数，不参与。
    assert preparation.file_ops.read == {"/a.ts"}
    assert preparation.file_ops.edited == {"/b.ts"}
