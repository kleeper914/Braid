"""S02 契约测试（二）：Faux Provider 的事件序列与失败路径。

这里断言的是**协议行为**，不是实现细节：

- 事件顺序 ``start → 每个内容块的 *_start/*_delta/*_end → done|error``；
- ``partial`` 是快照（深拷贝），不是共享引用；
- 取消只产生 ``error(aborted)``，没有 ``*_end``、没有 ``done``；
- 脚本耗尽、工厂抛错、脚本缺终态，全部变成 ``error`` 事件，而不是异常穿透。

golden（``fixtures/events/text_basic.json``）固定"纯文本 + 固定分块"的完整序列；
其余用例只断言与契约有关的那几条事件，避免 golden 变成"任何改动都要重录"的负担。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from pi_ai import (
    AssistantMessage,
    AssistantMessageEvent,
    AssistantMessageEventStream,
    CancelToken,
    DoneEvent,
    ErrorEvent,
    FakeClock,
    FauxProvider,
    StartEvent,
    StreamOptions,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    TranscriptContext,
    UserMessage,
    faux_message,
    faux_text,
    faux_thinking,
    faux_tool_call,
)

GOLDEN_PATH = Path(__file__).resolve().parents[3] / "fixtures" / "events" / "text_basic.json"


# --------------------------------------------------------------------------- 工具


def user_context(text: str = "hi") -> TranscriptContext:
    return TranscriptContext(messages=[UserMessage(timestamp=0, content=text)])


async def collect(stream: AssistantMessageEventStream) -> list[AssistantMessageEvent]:
    """排空事件流。

    ``asyncio.timeout`` 是安全网：流没能关闭的 bug 会表现成**挂起**，没有超时的话
    CI 只会卡住，看不出是哪条契约破了。
    """
    async with asyncio.timeout(5):
        return [event async for event in stream]


async def run(
    faux: FauxProvider, context: TranscriptContext | None = None
) -> tuple[list[AssistantMessageEvent], AssistantMessage]:
    stream = faux.stream(faux.get_model(), context or user_context())
    events = await collect(stream)
    return events, await stream.result()


def block_text(message: AssistantMessage, index: int) -> str:
    block = message.content[index]
    assert isinstance(block, TextContent)
    return block.text


def project(event: AssistantMessageEvent) -> dict[str, object]:
    """把事件压成 golden 里的一行。只投影与契约有关的字段。"""
    match event:
        case StartEvent():
            return {
                "event": "start",
                "stop_reason": event.partial.stop_reason,
                "blocks": [block.type for block in event.partial.content],
            }
        case TextStartEvent():
            return {
                "event": "text_start",
                "content_index": event.content_index,
                "text": block_text(event.partial, event.content_index),
            }
        case TextDeltaEvent():
            return {
                "event": "text_delta",
                "content_index": event.content_index,
                "delta": event.delta,
                "text": block_text(event.partial, event.content_index),
            }
        case TextEndEvent():
            return {
                "event": "text_end",
                "content_index": event.content_index,
                "text": event.content,
            }
        case DoneEvent():
            return {
                "event": "done",
                "reason": event.reason,
                "stop_reason": event.message.stop_reason,
            }
        case _:
            raise AssertionError(f"golden 里不应出现 {event.type} 事件")


# ------------------------------------------------------------------------ golden


async def test_golden_text_stream_matches_fixture() -> None:
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    faux = FauxProvider(chunk_size=tuple(golden["chunk_size"]), clock=FakeClock())
    faux.set_responses([faux_message(golden["text"])])

    events, message = await run(faux, user_context(golden["prompt"]))

    assert [project(event) for event in events] == golden["expected"]

    final = golden["final"]
    assert message.api == final["api"]
    assert message.provider == final["provider"]
    assert message.model == final["model"]
    assert message.stop_reason == final["stop_reason"]
    assert block_text(message, 0) == final["text"]
    assert message.usage.input == final["usage"]["input"]
    assert message.usage.output == final["usage"]["output"]
    assert message.usage.total_tokens == final["usage"]["total_tokens"]
    assert message.duration_ms == final["duration_ms"]


async def test_result_equals_the_done_message() -> None:
    """``result()`` 必须是 ``done`` 携带的同一条最终消息，不是另一份副本。"""
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message("hello world")])

    events, message = await run(faux)

    done = events[-1]
    assert isinstance(done, DoneEvent)
    assert done.message is message
    assert block_text(message, 0) == "hello world"


# ------------------------------------------------------------------ 块顺序与工具


async def test_thinking_then_text_keeps_block_order_and_content_index() -> None:
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message([faux_thinking("think"), faux_text("answer")])])

    events, message = await run(faux)

    assert [event.type for event in events] == [
        "start",
        "thinking_start",
        "thinking_delta",
        "thinking_end",
        "text_start",
        "text_delta",
        "text_end",
        "done",
    ]
    indices = [getattr(event, "content_index", None) for event in events]
    assert indices[1:4] == [0, 0, 0]  # thinking 块：start / delta / end
    assert indices[4:7] == [1, 1, 1]  # text 块：同一个 content_index 空间里递增
    assert [block.type for block in message.content] == ["thinking", "text"]


async def test_tool_call_deltas_carry_json_and_partial_arguments_stay_empty() -> None:
    """S02 没有 streaming JSON 解析器：增量期间 partial 的 arguments 恒为 {}。"""
    faux = FauxProvider(chunk_size=(1, 1), clock=FakeClock())
    call = faux_tool_call("read", {"path": "a.txt", "limit": 10}, id="call-1")
    faux.set_responses([faux_message(call, stop_reason="toolUse")])

    events, message = await run(faux)

    deltas = [event for event in events if isinstance(event, ToolCallDeltaEvent)]
    assert len(deltas) > 1
    assert join_deltas(deltas) == '{"path":"a.txt","limit":10}'
    for event in deltas:
        assert event.partial.content[event.content_index].arguments == {}

    ends = [event for event in events if isinstance(event, ToolCallEndEvent)]
    assert len(ends) == 1
    assert ends[0].tool_call.id == "call-1"
    assert ends[0].tool_call.arguments == {"path": "a.txt", "limit": 10}
    assert message.stop_reason == "toolUse"
    assert message.content[0].arguments == {"path": "a.txt", "limit": 10}  # type: ignore[union-attr]


def join_deltas(deltas: list[ToolCallDeltaEvent]) -> str:
    return "".join(event.delta for event in deltas)


async def test_multiple_tool_calls_emit_one_start_and_end_each() -> None:
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses(
        [
            faux_message(
                [
                    faux_tool_call("one", {"n": 1}, id="call-1"),
                    faux_tool_call("two", {"n": 2}, id="call-2"),
                ],
                stop_reason="toolUse",
            )
        ]
    )

    events, message = await run(faux)

    assert len([event for event in events if isinstance(event, ToolCallStartEvent)]) == 2
    assert len([event for event in events if isinstance(event, ToolCallEndEvent)]) == 2
    assert [block.id for block in message.content] == ["call-1", "call-2"]  # type: ignore[union-attr]


async def test_empty_text_block_still_emits_one_empty_delta() -> None:
    """与上游一致：空串切成 ``[""]``，因此有一个空 delta（不是零个）。"""
    faux = FauxProvider(clock=FakeClock())
    faux.set_responses([faux_message(faux_text(""))])

    events, _ = await run(faux)

    assert [event.type for event in events] == [
        "start",
        "text_start",
        "text_delta",
        "text_end",
        "done",
    ]
    delta = events[2]
    assert isinstance(delta, TextDeltaEvent)
    assert delta.delta == ""


async def test_chunks_count_code_points_not_utf16_units() -> None:
    """**已知差异（PARITY P-07）**：Python 按码点切，JS 按 UTF-16 码元切。

    10 个 emoji 在 Python 里是 10 个码点，在 JS 里是 20 个码元。``chunk_size=(3, 3)``
    每块 12，所以 Python 一块就装完，JS 要两块。拼回去的文本一样，只有 delta 边界不同。
    """
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message("😀" * 10)])

    events, message = await run(faux)

    deltas = [event for event in events if isinstance(event, TextDeltaEvent)]
    assert [len(event.delta) for event in deltas] == [10]
    assert block_text(message, 0) == "😀" * 10


# ---------------------------------------------------------------- partial 是快照


async def test_partial_is_a_snapshot_not_a_shared_reference() -> None:
    """每个事件的 ``partial`` 都是深拷贝：后到的增量不会改到已经发出的事件。"""
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message("abcdefghijklmnopqrstuvwxyz")])

    events, message = await run(faux)

    deltas = [event for event in events if isinstance(event, TextDeltaEvent)]
    assert [block_text(event.partial, 0) for event in deltas] == [
        "abcdefghijkl",  # 12 字符一块
        "abcdefghijklmnopqrstuvwx",
        "abcdefghijklmnopqrstuvwxyz",
    ]

    # 订阅者改坏自己手里的 partial，不能影响别的快照，也不能影响最终消息。
    deltas[0].partial.content[0] = TextContent(text="mutated")
    assert block_text(deltas[1].partial, 0) == "abcdefghijklmnopqrstuvwx"
    assert block_text(message, 0) == "abcdefghijklmnopqrstuvwxyz"


# --------------------------------------------------------------------- 取消路径


async def test_abort_before_the_first_chunk_emits_only_error() -> None:
    token = CancelToken()
    token.cancel("user")
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message("abcdefghijklmnopqrstuvwxyz")])

    stream = faux.stream(faux.get_model(), user_context(), StreamOptions(signal=token))
    events = await collect(stream)
    message = await stream.result()

    assert [event.type for event in events] == ["error"]
    terminal = events[0]
    assert isinstance(terminal, ErrorEvent)
    assert terminal.reason == "aborted"
    assert message.stop_reason == "aborted"
    assert message.error_message == "Request was aborted"


async def test_abort_after_the_first_delta_stops_without_text_end() -> None:
    """在第一个 delta 之后取消：保留已流出的内容，没有 ``text_end``，没有 ``done``。"""
    token = CancelToken()
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message("abcdefghijklmnopqrstuvwxyz")])

    stream = faux.stream(faux.get_model(), user_context(), StreamOptions(signal=token))
    seen: list[str] = []
    async for event in stream:
        seen.append(event.type)
        if event.type == "text_delta":
            token.cancel("user")

    assert seen == ["start", "text_start", "text_delta", "error"]
    message = await stream.result()
    assert message.stop_reason == "aborted"
    assert block_text(message, 0) == "abcdefghijkl"


# --------------------------------------------------------------------- 失败路径


async def test_no_queued_response_becomes_an_error_message() -> None:
    """脚本耗尽不是异常，而是一条 error 消息（PLAN S02 契约）。"""
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())

    events, message = await run(faux)

    assert [event.type for event in events] == ["error"]
    assert message.stop_reason == "error"
    assert message.error_message == "No more faux responses queued"
    assert message.usage.input > 0  # 失败响应也要有用量，便于统计


async def test_factory_exception_becomes_an_error_event() -> None:
    def explode(*_args: object) -> AssistantMessage:
        raise RuntimeError("boom")

    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([explode])

    events, message = await run(faux)

    assert [event.type for event in events] == ["error"]
    assert message.stop_reason == "error"
    assert message.error_message == "boom"


async def test_response_without_terminal_stop_reason_is_rejected() -> None:
    faux = FauxProvider(chunk_size=(2, 2), clock=FakeClock())
    faux.set_responses([faux_message("partial", stop_reason="pending")])

    events, message = await run(faux)

    assert "done" not in [event.type for event in events]
    assert message.stop_reason == "error"
    assert message.error_message == "Faux response ended without a stop reason"


@pytest.mark.parametrize(
    ("stop_reason", "reason"),
    [("error", "error"), ("aborted", "aborted")],
)
async def test_explicit_terminal_failure_streams_content_then_fails(
    stop_reason: str, reason: str
) -> None:
    """脚本显式声明失败：先正常流出内容，再以 ``error`` 终止。"""
    faux = FauxProvider(chunk_size=(2, 2), clock=FakeClock())
    faux.set_responses(
        [
            faux_message(
                "partial",
                stop_reason=stop_reason,  # type: ignore[arg-type]
                error_message="upstream failed",
            )
        ]
    )

    events, message = await run(faux)

    assert [event.type for event in events] == [
        "start",
        "text_start",
        "text_delta",
        "text_end",
        "error",
    ]
    terminal = events[-1]
    assert isinstance(terminal, ErrorEvent)
    assert terminal.reason == reason
    assert message.stop_reason == stop_reason
    assert message.error_message == "upstream failed"


async def test_unknown_model_id_raises_lookup_error() -> None:
    faux = FauxProvider()
    with pytest.raises(LookupError, match="未知 faux 模型"):
        faux.get_model("nope")


def test_stream_requires_a_running_event_loop() -> None:
    """上游的 ``queueMicrotask`` 由 JS 运行时隐式提供；Python 必须有 loop。"""
    faux = FauxProvider()
    with pytest.raises(RuntimeError, match="事件循环"):
        faux.stream(faux.get_model(), user_context())


# ----------------------------------------------------------------------- 其他契约


async def test_async_factory_sees_context_state_and_model() -> None:
    async def factory(
        context: TranscriptContext,
        options: object,
        state: object,
        model: object,
    ) -> AssistantMessage:
        call_count = state.call_count  # type: ignore[attr-defined]
        model_id = model.id  # type: ignore[attr-defined]
        return faux_message(f"{len(context.messages)}:{call_count}:{model_id}")

    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([factory])

    _, message = await run(faux)

    assert block_text(message, 0) == "1:1:faux-1"


async def test_usage_estimate_uses_the_whole_prompt_and_output_text() -> None:
    """prompt 文本 = 每条消息 ``role:text`` 用空行连接；4 字符 ≈ 1 token。"""
    from pi_ai import SystemMessage

    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message("done")])
    context = TranscriptContext(
        messages=[
            SystemMessage(timestamp=0, content="sys"),
            UserMessage(timestamp=0, content="hello"),
        ]
    )

    _, message = await run(faux, context)

    # "system:sys"(10) + "\n\n"(2) + "user:hello"(10) = 22 → ceil(22/4) = 6
    assert message.usage.input == 6
    # "done"(4) → ceil(4/4) = 1
    assert message.usage.output == 1
    assert message.usage.total_tokens == 7
    # 已知差异（PARITY P-10）：不做 prompt cache 模拟，缓存两项恒为 0。
    assert message.usage.cache_read == 0
    assert message.usage.cache_write == 0


async def test_api_provider_and_model_are_rewritten_on_the_response() -> None:
    faux = FauxProvider(
        chunk_size=(3, 3),
        clock=FakeClock(),
        api="faux:test",
        provider="faux-provider",
    )
    faux.set_responses([faux_message("hello")])

    _, message = await run(faux)

    assert message.api == "faux:test"
    assert message.provider == "faux-provider"
    assert message.model == "faux-1"


async def test_set_append_and_pending_count() -> None:
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message("first")])
    assert faux.pending_response_count == 1

    _, first = await run(faux)
    assert block_text(first, 0) == "first"
    assert faux.pending_response_count == 0
    assert faux.state.call_count == 1

    faux.append_responses([faux_message("second"), faux_message("third")])
    assert faux.pending_response_count == 2

    _, second = await run(faux)
    assert block_text(second, 0) == "second"
    assert faux.pending_response_count == 1


async def test_stream_simple_behaves_like_stream() -> None:
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message("via simple")])

    stream = faux.stream_simple(faux.get_model(), user_context())
    events = await collect(stream)

    assert events[-1].type == "done"
    assert block_text(await stream.result(), 0) == "via simple"


async def test_scripted_message_can_be_replayed_without_leaking_duration() -> None:
    """脚本消息被深拷贝：同一份消息脚本跑两次，第二次不会带着上一次的 ``duration_ms``。"""
    clock = FakeClock()
    scripted = faux_message("same")
    faux = FauxProvider(chunk_size=(3, 3), clock=clock)
    faux.set_responses([scripted, scripted])
    context = user_context()

    # 先创建流（started_at=0），再推进时钟——生产者此时还没跑，所以耗时从 0 走到 30。
    first_stream = faux.stream(faux.get_model(), context)
    clock.advance(30)
    await collect(first_stream)
    first = await first_stream.result()

    second_stream = faux.stream(faux.get_model(), context)
    await collect(second_stream)
    second = await second_stream.result()

    assert first.duration_ms == 30
    # 没有深拷贝的话，第二次会沿用脚本消息上已被写入的 30。
    assert second.duration_ms == 0
    assert scripted.duration_ms is None
