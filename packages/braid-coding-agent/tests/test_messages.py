"""契约测试：编码层的 ``convert_to_llm``。

四条规则：

1. 四种 LLM 角色**原样通过**（同一个对象，不做复制）；
2. ``custom`` 折成 user，字符串内容归一成单块数组，时间戳保留；
3. 两类摘要折成带 ``<summary>`` 包裹的 user 消息，引导语各自不同；
4. 认不出的角色被丢弃——猜一个转换方式等于让模型读到语义错误的上下文。
"""

from __future__ import annotations

from braid_ai import AssistantMessage, SystemMessage, TextContent, ToolResultMessage, UserMessage
from braid_coding_agent.messages import (
    BRANCH_SUMMARY_PREFIX,
    COMPACTION_SUMMARY_PREFIX,
    convert_to_llm,
)
from braid_coding_agent.session.entries import (
    BranchSummaryMessage,
    CompactionSummaryMessage,
    CustomMessage,
)

T0 = 1_760_000_000_000


class NotAMessage:
    """结构上不满足 ``CustomAgentMessage``：没有 ``role``。"""


class UnknownRole:
    role = "bashExecution"
    content = "ls"
    timestamp = T0


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(
        block.text
        for block in content  # type: ignore[attr-defined]
        if isinstance(block, TextContent)
    )


def test_llm_roles_pass_through_unchanged() -> None:
    messages = [
        SystemMessage(timestamp=T0, content="你是助手"),
        UserMessage(timestamp=T0, content="你好"),
        AssistantMessage(timestamp=T0, content=[TextContent(text="在")]),
        ToolResultMessage(tool_call_id="c1", tool_name="read", timestamp=T0, content=[]),
    ]

    converted = convert_to_llm(messages)

    assert converted == messages
    assert all(left is right for left, right in zip(converted, messages, strict=True))


def test_custom_message_becomes_a_user_message() -> None:
    custom = CustomMessage(
        custom_type="note", timestamp=T0, content="外部注入的一段话", display=True
    )

    [converted] = convert_to_llm([custom])

    assert isinstance(converted, UserMessage)
    assert converted.timestamp == T0
    assert converted.content == [TextContent(text="外部注入的一段话")]


def test_custom_message_keeps_block_content() -> None:
    blocks = [TextContent(text="一"), TextContent(text="二")]
    custom = CustomMessage(custom_type="note", timestamp=T0, content=blocks)

    [converted] = convert_to_llm([custom])

    assert isinstance(converted, UserMessage)
    assert converted.content == blocks
    assert converted.content is not blocks  # 新建列表，改它不影响会话条目


def test_summary_messages_are_wrapped_as_user_messages() -> None:
    branch = BranchSummaryMessage(summary="被放弃的分支做了什么", from_id="e1", timestamp=T0)
    compaction = CompactionSummaryMessage(summary="被压缩的历史", tokens_before=900, timestamp=T0)

    converted = convert_to_llm([branch, compaction])

    assert all(isinstance(message, UserMessage) for message in converted)
    assert text_of(converted[0]).startswith(BRANCH_SUMMARY_PREFIX)
    assert text_of(converted[0]).endswith("</summary>")
    assert text_of(converted[0]).endswith("被放弃的分支做了什么</summary>")
    assert text_of(converted[1]).startswith(COMPACTION_SUMMARY_PREFIX)
    assert "被压缩的历史" in text_of(converted[1])


def test_unknown_roles_are_dropped() -> None:
    converted = convert_to_llm(
        [UnknownRole(), UserMessage(timestamp=T0, content="留下"), NotAMessage()]
    )

    assert len(converted) == 1
    assert text_of(converted[0]) == "留下"


def test_empty_transcript_stays_empty() -> None:
    assert convert_to_llm([]) == []
