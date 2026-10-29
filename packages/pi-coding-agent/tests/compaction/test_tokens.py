"""S15 契约测试：token 估算与触发判断。

对应 PLAN S15 测试清单的最后一条："token 估算：中英文混合、空消息、图片占位"，
外加 ``should_compact`` 的边界与 ``estimate_context_tokens`` 的混合策略。
"""

from __future__ import annotations

import json
import math

from pi_ai.types import (
    AssistantMessage,
    ImageContent,
    JsonValue,
    SystemMessage,
    TextContent,
    Tool,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from pi_coding_agent.compaction import (
    calculate_context_tokens,
    estimate_context_tokens,
    estimate_tokens,
    should_compact,
)
from pi_coding_agent.compaction.prepare import CompactionSettings
from pi_coding_agent.session.entries import CompactionSummaryMessage


def assistant(
    text: str, *, stop_reason: str = "stop", usage: Usage | None = None
) -> AssistantMessage:
    message = AssistantMessage(
        timestamp=0,
        content=[TextContent(text=text)],
        api="faux",
        provider="faux",
        model="faux-1",
        stop_reason=stop_reason,  # type: ignore[arg-type]
    )
    if usage is not None:
        message.usage = usage
    return message


# ------------------------------------------------------------------ 单条估算


def test_mixed_chinese_and_english_uses_chars_over_four() -> None:
    # 8 个 ASCII 字符 + 6 个汉字 = 14 字符 → ceil(14/4) = 4。
    message = UserMessage(timestamp=0, content=[TextContent(text="abcdefgh上下文压缩")])
    assert estimate_tokens(message) == math.ceil(14 / 4)


def test_empty_messages_estimate_to_zero() -> None:
    assert estimate_tokens(UserMessage(timestamp=0, content="")) == 0
    assert estimate_tokens(assistant("")) == 0
    assert estimate_tokens(ToolResultMessage(timestamp=0, tool_name="read", tool_call_id="t1")) == 0


def test_image_counts_as_a_fixed_placeholder() -> None:
    message = UserMessage(
        timestamp=0,
        content=[ImageContent(data="a" * 10_000, mime_type="image/png")],
    )
    # 图片按固定 4800 字符占位，与 base64 的真实长度无关。
    assert estimate_tokens(message) == math.ceil(4800 / 4)


def test_system_message_counts_sections_and_tool_declarations() -> None:
    message = SystemMessage(timestamp=0, content="", sections={"tools": "x" * 40})
    # content 0 + section 40 → ceil(40/4) = 10；tools_added 缺省不计。
    assert estimate_tokens(message) == 10


def test_tool_declarations_are_measured_through_the_wire_shape() -> None:
    """``tools_added`` 存的是 ``Tool`` 数据类，必须按 wire 形状计数（S16 修）。

    直接 ``json.dumps(message.tools_added)`` 会抛
    “Object of type Tool is not JSON serializable”；而估算路径只在 usage 缺失或
    错误响应时才走到，S15 的测试因此没暴露它，直到 REPL 给会话接上带工具声明的
    提示词基线才踩到。
    """
    parameters: dict[str, JsonValue] = {
        "type": "object",
        "properties": {"path": {"type": "string"}},
    }
    message = SystemMessage(
        timestamp=0,
        content="",
        tools_added=[Tool(name="read", description="读取文件", parameters=parameters)],
    )
    expected = len(
        json.dumps(
            {"name": "read", "description": "读取文件", "parameters": parameters},
            ensure_ascii=False,
        )
    )
    assert estimate_tokens(message) == math.ceil(expected / 4)


def test_tool_call_counts_name_and_argument_json() -> None:
    message = assistant("")
    message.content = [ToolCall(id="t1", name="read", arguments={"path": "/tmp/a"})]
    import json

    expected = len("read") + len(json.dumps({"path": "/tmp/a"}, ensure_ascii=False))
    assert estimate_tokens(message) == math.ceil(expected / 4)


def test_compaction_summary_counts_its_text() -> None:
    message = CompactionSummaryMessage(summary="z" * 20, tokens_before=1, timestamp=0)
    assert estimate_tokens(message) == 5


def test_unknown_message_role_estimates_to_zero() -> None:
    class Future:
        role = "future"

    assert estimate_tokens(Future()) == 0


# ------------------------------------------------------------------ 上下文估算


def test_usage_backed_estimate_prefers_provider_totals() -> None:
    usage = Usage(input=1_000, output=100, total_tokens=1_100)
    messages: list[object] = [
        UserMessage(timestamp=0, content="x" * 8_000),  # 估算约 2000 token，不应被采用
        assistant("回答", usage=usage),
    ]
    estimate = estimate_context_tokens(messages)
    assert estimate.tokens == 1_100
    assert estimate.usage_tokens == 1_100
    assert estimate.trailing_tokens == 0
    assert estimate.last_usage_index == 1


def test_trailing_messages_are_estimated_on_top_of_usage() -> None:
    usage = Usage(input=1_000, output=100, total_tokens=1_100)
    messages: list[object] = [
        assistant("回答", usage=usage),
        UserMessage(timestamp=0, content="y" * 40),  # 10 token
    ]
    estimate = estimate_context_tokens(messages)
    assert estimate.tokens == 1_100 + 10
    assert estimate.trailing_tokens == 10
    assert estimate.last_usage_index == 0


def test_estimate_falls_back_to_pure_estimation_without_usage() -> None:
    messages: list[object] = [
        UserMessage(timestamp=0, content="x" * 40),
        assistant("a" * 8),
    ]
    estimate = estimate_context_tokens(messages)
    assert estimate.tokens == 10 + 2
    assert estimate.last_usage_index is None


def test_aborted_and_error_usage_is_not_trusted() -> None:
    usage = Usage(input=1_000, output=100, total_tokens=1_100)
    messages: list[object] = [
        assistant("坏", stop_reason="error", usage=usage),
        assistant("取消", stop_reason="aborted", usage=usage),
    ]
    estimate = estimate_context_tokens(messages)
    assert estimate.last_usage_index is None
    assert estimate.tokens == 2


def test_calculate_context_tokens_falls_back_when_total_is_zero() -> None:
    assert calculate_context_tokens(Usage(input=10, output=5, cache_read=2, cache_write=1)) == 18
    assert calculate_context_tokens(Usage(total_tokens=99, input=10)) == 99


# ------------------------------------------------------------------ 触发判断


def test_should_compact_respects_the_threshold() -> None:
    settings = CompactionSettings(reserve_tokens=1_000)
    assert should_compact(4_001, 5_000, settings) is True
    assert should_compact(4_000, 5_000, settings) is False


def test_should_compact_disabled_never_triggers() -> None:
    settings = CompactionSettings(enabled=False, reserve_tokens=1_000)
    assert should_compact(9_999, 5_000, settings) is False
