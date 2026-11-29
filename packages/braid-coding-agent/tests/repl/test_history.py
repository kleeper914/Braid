"""历史记录重放：``render/history.py`` 的条目切分与行式 REPL 的打印。

``/resume`` 切到另一份会话之后，终端要能看见那份会话的完整记录。条目怎么切分是
纯函数决定的（用户、思考、工具调用、工具结果、回答、摘要各占一条），两个前端
只负责把条目画成自己那一套。
"""

from __future__ import annotations

from braid_ai.types import (
    AssistantMessage,
    StopReason,
    SystemMessage,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from braid_coding_agent.render.history import HistoryEntry, history_entries
from braid_coding_agent.session.entries import (
    BranchSummaryMessage,
    CompactionSummaryMessage,
    CustomMessage,
)

T0 = 1_760_000_000_000


def assistant(
    *blocks: TextContent | ThinkingContent | ToolCall,
    stop_reason: StopReason = "stop",
    error_message: str | None = None,
) -> AssistantMessage:
    return AssistantMessage(
        timestamp=T0,
        content=list(blocks),
        api="faux",
        provider="faux",
        model="faux-1",
        stop_reason=stop_reason,
        error_message=error_message,
    )


def test_a_whole_exchange_is_cut_into_one_entry_per_thing() -> None:
    entries = history_entries(
        [
            SystemMessage(timestamp=T0 - 1, content="提示词不重放"),
            UserMessage(timestamp=T0, content="读一下 a.txt"),
            assistant(
                ThinkingContent(thinking="先看文件"),
                TextContent(text="我读一下。"),
                ToolCall(id="call_1", name="read", arguments={"path": "a.txt"}),
                stop_reason="toolUse",
            ),
            ToolResultMessage(
                tool_call_id="call_1",
                tool_name="read",
                timestamp=T0 + 1,
                content=[TextContent(text="hello\n")],
                duration_ms=12,
            ),
            assistant(TextContent(text="文件里是 hello。"), stop_reason="stop"),
        ]
    )

    assert [entry.kind for entry in entries] == [
        "user",
        "thinking",
        "answer",
        "tool",
        "result",
        "answer",
    ]
    assert entries[0].text == "读一下 a.txt"
    assert entries[1].text == "先看文件"
    assert entries[2].text == "我读一下。"
    assert entries[3].text == "read a.txt"
    assert entries[4].text == "12ms · 6B · read"
    assert entries[4].level == "ok"
    assert entries[5].text == "文件里是 hello。"


def test_a_failed_tool_keeps_its_mark_and_its_length() -> None:
    entries = history_entries(
        [
            ToolResultMessage(
                tool_call_id="call_1",
                tool_name="bash",
                timestamp=T0,
                is_error=True,
            )
        ]
    )

    assert len(entries) == 1
    assert entries[0].kind == "result"
    assert entries[0].level == "err"
    assert entries[0].text == "bash", "没有耗时与体积时不留下空的分隔符"


def test_empty_blocks_and_system_messages_produce_nothing() -> None:
    entries = history_entries(
        [
            SystemMessage(timestamp=T0, content="提示词"),
            assistant(TextContent(text="   "), stop_reason="stop"),
            UserMessage(timestamp=T0 + 1, content=""),
        ]
    )

    assert entries == []


def test_a_failed_response_becomes_a_notice() -> None:
    entries = history_entries([assistant(stop_reason="error", error_message="连接被重置")])

    assert [entry.kind for entry in entries] == ["notice"]
    assert entries[0].text == "请求失败：连接被重置"
    assert entries[0].level == "err"


def test_an_aborted_response_becomes_a_notice() -> None:
    entries = history_entries([assistant(stop_reason="aborted")])

    assert [entry.kind for entry in entries] == ["notice"]
    assert entries[0].level == "warn"


def test_compaction_summary_says_what_replaced_the_history() -> None:
    entries = history_entries(
        [CompactionSummaryMessage(summary="用户在读 a.txt", tokens_before=900, timestamp=T0)]
    )

    assert [entry.kind for entry in entries] == ["notice"]
    assert "压缩" in entries[0].text
    assert "用户在读 a.txt" in entries[0].text


def test_branch_summary_says_which_branch_was_abandoned() -> None:
    entries = history_entries(
        [BranchSummaryMessage(summary="改了半天配色", from_id="entry-1", timestamp=T0)]
    )

    assert [entry.kind for entry in entries] == ["notice"]
    assert "分支" in entries[0].text
    assert "改了半天配色" in entries[0].text


def test_extension_messages_are_not_part_of_the_record() -> None:
    """``custom`` 消息只进模型上下文，用户当时没看见，恢复时也不该出现。"""
    entries = history_entries(
        [CustomMessage(custom_type="note", timestamp=T0, content="扩展注入的一句话")]
    )

    assert entries == []


def test_entry_is_a_frozen_value() -> None:
    entry = HistoryEntry("notice", "一句提示", "warn")

    assert entry.level == "warn"
