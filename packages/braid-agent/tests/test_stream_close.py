"""消费者退出时的流收尾：``aclose()`` 必须把"停止"传到生产者。

Agent Loop 是模型流唯一的消费者。它拿到终态事件会 ``break``，遇到异常或取消会带着
异常离开循环——三条路都不走 `async for` 的自然结束。少一次 ``aclose()``，生产者就
继续把整个响应读完，事件堆在没人取的缓冲区里（P2-12）。

这里直接测 ``_stream_assistant_response``：要断言的正是"消费侧怎么退出"，绕开
回合状态机才能把三条退出路径各测一遍而不牵扯工具与护栏。
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from braid_agent import AgentContext, AgentEvent, AgentLoopConfig
from braid_agent.loop import _stream_assistant_response
from braid_ai import (
    AssistantMessage,
    AssistantMessageEventStream,
    CancelToken,
    DoneEvent,
    FakeClock,
    Message,
    Model,
    StartEvent,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    ToolResultMessage,
    UserMessage,
)

T0 = 1_760_000_000_000


def llm_messages(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def make_config(clock: FakeClock) -> AgentLoopConfig:
    return AgentLoopConfig(
        model=Model(id="m", name="m", api="openai-completions", provider="p"),
        convert_to_llm=llm_messages,
        clock=clock,
    )


def partial() -> AssistantMessage:
    return AssistantMessage(timestamp=T0, api="openai-completions", provider="p", model="m")


async def waiting_stream(
    clock: FakeClock,
) -> tuple[AssistantMessageEventStream, asyncio.Event]:
    """推一条增量后挂住的流，外加"生产者被取消"的信号。"""
    stream = AssistantMessageEventStream(clock)
    stopped = asyncio.Event()
    message = partial()
    message.content.append(TextContent())
    stream.push(StartEvent(partial=copy.deepcopy(message)))
    stream.push(TextDeltaEvent(content_index=0, delta="半句", partial=copy.deepcopy(message)))

    async def producer() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            stopped.set()
            raise

    task = asyncio.create_task(producer())
    stream.close_with(task)
    # 让生产者真的进到 sleep 里：没启动的任务被 cancel() 时不会跑 except/finally。
    await asyncio.sleep(0)
    return stream, stopped


async def test_emitting_failure_closes_the_response_stream() -> None:
    """事件处理器抛异常：这一次请求没有结果，生产者必须被停掉。"""
    clock = FakeClock(now=T0, monotonic=0)
    stream, stopped = await waiting_stream(clock)
    seen: list[str] = []

    async def emit(event: AgentEvent) -> None:
        seen.append(event.type)
        if len(seen) == 2:  # 第一条是 message_start，第二条是增量
            raise RuntimeError("sink failure")

    with pytest.raises(RuntimeError, match="sink failure"):
        await _stream_assistant_response(
            AgentContext(messages=[UserMessage(timestamp=T0, content="hi")]),
            make_config(clock),
            None,
            emit,
            lambda _model, _context, _options: stream,
        )

    await asyncio.wait_for(stopped.wait(), timeout=0.5)
    assert stream.closed


async def test_cancellation_closes_the_response_stream() -> None:
    """消费者被取消（Ctrl+C 走的路径）：同样要停掉生产者。"""
    clock = FakeClock(now=T0, monotonic=0)
    stream, stopped = await waiting_stream(clock)
    token = CancelToken()
    consumer = asyncio.create_task(
        _stream_assistant_response(
            AgentContext(messages=[UserMessage(timestamp=T0, content="hi")]),
            make_config(clock),
            token,
            _noop_emit,
            lambda _model, _context, _options: stream,
        )
    )
    await asyncio.sleep(0.02)

    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await consumer

    await asyncio.wait_for(stopped.wait(), timeout=0.5)


async def test_terminal_event_closes_without_cancelling_the_producer() -> None:
    """正常结束：终态已到，生产者正在收尾，这时不该再取消它。"""
    clock = FakeClock(now=T0, monotonic=0)
    stream, stopped = await waiting_stream(clock)
    final = partial()
    final.content.append(TextContent(text="半句"))
    final.stop_reason = "stop"

    consumer = asyncio.create_task(
        _stream_assistant_response(
            AgentContext(messages=[UserMessage(timestamp=T0, content="hi")]),
            make_config(clock),
            None,
            _noop_emit,
            lambda _model, _context, _options: stream,
        )
    )
    await asyncio.sleep(0.02)
    stream.push(DoneEvent(reason="stop", message=final))

    result = await asyncio.wait_for(consumer, timeout=0.5)

    assert result is final
    assert not stopped.is_set()
    assert stream.closed


async def _noop_emit(event: AgentEvent) -> None:
    return None
