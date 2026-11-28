"""契约测试：摘要请求的构造、失败判定与 compact 合并。

覆盖："手动压缩：自定义 instructions 进入摘要 prompt"
（请求形状部分）、"摘要请求禁用 prompt cache 写入"（Python 侧未建模缓存，
以独立请求上下文替代）。模型调用全部走注入的
``stream_fn``，捕获请求上下文做断言，不联网。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from braid_ai.event_stream import AssistantMessageEventStream
from braid_ai.providers.faux import faux_message, faux_thinking
from braid_ai.types import (
    AssistantMessage,
    DoneEvent,
    ErrorEvent,
    Model,
    SimpleStreamOptions,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    TranscriptContext,
    UserMessage,
)
from braid_ai.utils.clock import FakeClock
from braid_coding_agent.compaction import (
    CompactionPreparation,
    FileOperations,
    SummarizationError,
    compact,
    compute_file_lists,
    generate_summary_with_usage,
    get_summarization_failure,
    serialize_conversation,
)
from braid_coding_agent.compaction.prepare import CompactionSettings
from braid_coding_agent.messages import convert_to_llm

CLOCK = FakeClock(now=1_000, monotonic=0)


@dataclass(slots=True)
class CapturedCall:
    """一次摘要请求：上下文与选项。"""

    context: TranscriptContext
    options: SimpleStreamOptions


@dataclass(slots=True)
class FakeModel:
    """按脚本响应的 stream_fn：捕获请求，逐条吐出预设响应。"""

    responses: list[AssistantMessage]
    calls: list[CapturedCall] = field(default_factory=list[CapturedCall])

    def stream_fn(
        self, model: Model, context: TranscriptContext, options: SimpleStreamOptions | None
    ) -> AssistantMessageEventStream:
        del model
        self.calls.append(CapturedCall(context=context, options=options or SimpleStreamOptions()))
        response = (
            self.responses.pop(0)
            if self.responses
            else faux_message(
                "", stop_reason="error", error_message="No more faux responses queued"
            )
        )
        # 直接以单一事件推进到终态：摘要测试只关心请求形状与最终消息。
        stream: AssistantMessageEventStream = AssistantMessageEventStream(CLOCK)
        if response.stop_reason in ("error", "aborted"):
            stream.push(ErrorEvent(reason=response.stop_reason, error=response))  # type: ignore[arg-type]
        else:
            stream.push(DoneEvent(reason=response.stop_reason, message=response))  # type: ignore[arg-type]
        stream.end(response)
        return stream


def model_stub() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        context_window=128_000,
        max_tokens=4_096,
    )


def preparation(**overrides: object) -> CompactionPreparation:
    from braid_ai.types import UserMessage

    defaults: dict[str, object] = {
        "first_kept_entry_id": "entry-keep",
        "messages_to_summarize": [UserMessage(timestamp=0, content="你好")],
        "turn_prefix_messages": [],
        "is_split_turn": False,
        "tokens_before": 1_234,
        "previous_summary": None,
        "file_ops": FileOperations(),
        "settings": CompactionSettings(),
    }
    defaults.update(overrides)
    return CompactionPreparation(**defaults)  # type: ignore[arg-type]


# ------------------------------------------------------------------ 序列化


def test_serialization_labels_roles_and_truncates_tool_results() -> None:
    llm = convert_to_llm(
        [
            UserMessage(timestamp=0, content="第一问"),
            faux_message("第一答"),
            faux_message(
                [ToolCall(id="t1", name="read", arguments={"path": "/a.ts"})],
                stop_reason="toolUse",
            ),
            ToolResultMessage(
                timestamp=0,
                tool_call_id="t1",
                tool_name="read",
                content=[TextContent(text="r" * 2_100)],
            ),
        ]
    )
    text = serialize_conversation(llm)
    assert text.startswith("[User]: 第一问")
    assert "[Assistant]: 第一答" in text
    assert '[Assistant tool calls]: read(path="/a.ts")' in text
    # 工具结果截到 2000 字符并注明截断量。
    assert "[Tool result]: " + "r" * 2_000 in text
    assert "[... 100 more characters truncated]" in text
    # thinking 不进摘要输入：构造一条带 thinking 的响应验证。

    with_thinking = convert_to_llm(
        [faux_message([faux_thinking("内心戏"), TextContent(text="可见")])]
    )
    assert "内心戏" not in serialize_conversation(with_thinking)
    assert "可见" in serialize_conversation(with_thinking)


def test_compute_file_lists_merges_written_and_edited_and_excludes_read() -> None:
    ops = FileOperations(read={"/a.ts", "/b.ts"}, written={"/b.ts"}, edited={"/c.ts"})
    read_only, modified = compute_file_lists(ops)
    assert read_only == ["/a.ts"]
    assert modified == ["/b.ts", "/c.ts"]


# ------------------------------------------------------------------ 失败判定


def test_error_and_length_responses_are_not_valid_checkpoints() -> None:
    error = faux_message("", stop_reason="error", error_message="boom")
    length = faux_message("半截", stop_reason="length")
    ok = faux_message("完整")
    assert get_summarization_failure(error, "Summarization") == "Summarization failed: boom"
    assert (
        get_summarization_failure(length, "Summarization")
        == "Summarization failed: generation hit the token cap and the summary is incomplete"
    )
    assert get_summarization_failure(ok, "Summarization") is None


async def test_summary_request_carries_conversation_previous_summary_and_focus() -> None:
    fake = FakeModel(responses=[faux_message("## Goal\n继续压缩")])
    result = await generate_summary_with_usage(
        [UserMessage(timestamp=0, content="第一问"), faux_message("第一答")],
        model_stub(),
        stream_fn=fake.stream_fn,  # type: ignore[arg-type]
        previous_summary="旧摘要",
        custom_instructions="重点讲压缩",
        clock=CLOCK,
    )
    assert result.text == "## Goal\n继续压缩"

    assert len(fake.calls) == 1
    context = fake.calls[0].context
    # 独立请求上下文：系统提示词 + 单条用户消息。
    assert [message.role for message in context.messages] == ["system", "user"]
    system = context.messages[0]
    assert isinstance(system, SystemMessage)
    assert "Do NOT continue the conversation" in system.content
    user = context.messages[1]
    assert isinstance(user, UserMessage)
    body = user.content[0].text  # type: ignore[union-attr]
    assert "<conversation>" in body and "</conversation>" in body
    assert "[User]: 第一问" in body
    assert "<previous-summary>\n旧摘要\n</previous-summary>" in body
    assert "Additional focus: 重点讲压缩" in body
    assert "Use this EXACT format" in body  # 重复压缩走更新版提示词


async def test_summarization_request_leaves_no_cache_breakpoints() -> None:
    """一次性请求关掉缓存断点：写进缓存要按写的价格多付一次，而那段前缀不再被读。"""
    fake = FakeModel(responses=[faux_message("## Goal\n继续压缩")])
    await generate_summary_with_usage(
        [UserMessage(timestamp=0, content="第一问"), faux_message("第一答")],
        model_stub(),
        stream_fn=fake.stream_fn,  # type: ignore[arg-type]
        clock=CLOCK,
    )

    assert fake.calls[0].options.cache_breakpoints == ()


async def test_summary_of_a_tool_calling_response_is_rejected() -> None:
    fake = FakeModel(
        responses=[
            faux_message([ToolCall(id="t1", name="read", arguments={})], stop_reason="toolUse")
        ]
    )
    try:
        await generate_summary_with_usage(
            [UserMessage(timestamp=0, content="你好")],
            model_stub(),  # type: ignore[arg-type]
            stream_fn=fake.stream_fn,  # type: ignore[arg-type]
            clock=CLOCK,
        )
    except SummarizationError as exc:
        assert "attempted to call a tool" in str(exc)
    else:
        raise AssertionError("摘要试图调用工具应当抛 SummarizationError")


# ------------------------------------------------------------------ compact 合并


async def test_split_turn_merges_history_and_turn_prefix_summaries() -> None:
    fake = FakeModel(responses=[faux_message("历史摘要"), faux_message("前缀摘要")])
    result = await compact(
        preparation(
            is_split_turn=True,
            turn_prefix_messages=[UserMessage(timestamp=0, content="进行中的一问")],
        ),
        model_stub(),  # type: ignore[arg-type]
        stream_fn=fake.stream_fn,  # type: ignore[arg-type]
        clock=CLOCK,
    )
    assert result.summary == ("历史摘要\n\n---\n\n**Turn Context (split turn):**\n\n前缀摘要")
    assert len(fake.calls) == 2
    # 两次请求走的是不同的提示词：历史走标准格式，前缀走回合前缀格式。
    first_body = fake.calls[0].context.messages[1].content[0].text  # type: ignore[union-attr]
    second_body = fake.calls[1].context.messages[1].content[0].text  # type: ignore[union-attr]
    assert "Use this EXACT format" in first_body
    assert "## Original Request" in second_body
    assert result.details == {"readFiles": [], "modifiedFiles": []}


async def test_split_turn_without_history_uses_the_placeholder() -> None:
    fake = FakeModel(responses=[faux_message("只有前缀")])
    result = await compact(
        preparation(
            is_split_turn=True,
            messages_to_summarize=[],
            turn_prefix_messages=[UserMessage(timestamp=0, content="一问")],
        ),
        model_stub(),  # type: ignore[arg-type],
        stream_fn=fake.stream_fn,  # type: ignore[arg-type]
        clock=CLOCK,
    )
    assert result.summary.startswith("No prior history.")
    assert len(fake.calls) == 1  # 历史为空：只发前缀请求。


async def test_file_lists_are_appended_to_the_summary() -> None:
    fake = FakeModel(responses=[faux_message("摘要正文")])
    result = await compact(
        preparation(file_ops=FileOperations(read={"/a.ts"}, edited={"/b.ts"})),
        model_stub(),  # type: ignore[arg-type]
        stream_fn=fake.stream_fn,  # type: ignore[arg-type]
        clock=CLOCK,
    )
    assert result.summary.endswith("<modified-files>\n/b.ts\n</modified-files>")
    assert "<read-files>\n/a.ts\n</read-files>" in result.summary
    assert result.details == {"readFiles": ["/a.ts"], "modifiedFiles": ["/b.ts"]}
    assert result.first_kept_entry_id == "entry-keep"
    assert result.tokens_before == 1_234
