"""S05 契约测试：无工具的回合状态机。

覆盖四类不变量：

1. **事件顺序**：``agent_start → turn_start → 消息 → 助手流 → turn_end → agent_end``。
2. **失败是消息**：Provider error、取消、编程错误都不抛穿，而是变成转录里的一条助手消息。
3. **投影边界**：``transform_context`` 在 ``convert_to_llm`` 之前，每次请求各一次。
4. **快照语义**：事件里的消息是副本，订阅者改不到转录。

全部离线：Faux Provider + 注入时钟，不发任何网络请求。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

import pytest

from pi_agent import (
    AgentContext,
    AgentEvent,
    AgentLoopConfig,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    TurnEndEvent,
    agent_loop,
    agent_loop_continue,
)
from pi_ai import (
    AssistantMessage,
    AssistantMessageEventStream,
    CancelToken,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Message,
    Models,
    SimpleStreamOptions,
    StartEvent,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    ToolResultMessage,
    UserMessage,
    faux_message,
)
from pi_ai.types import AssistantMessageEvent

CHUNK = (4, 4)
"""4 token × 4 字符 = 每块 16 字符。固定下来，delta 边界才可断言。"""

T0 = 1_760_000_000_000


# ------------------------------------------------------------------------ 装配


def llm_messages(messages: list[object]) -> list[Message]:
    """S05 的 ``convert_to_llm``：只做过滤，没有自定义角色需要转换。"""
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


class Harness:
    """一次 run 的装配：Faux Provider + Models + 配置 + 事件记录。"""

    def __init__(
        self,
        *,
        responses: Sequence[object] = (),
        chunk_size: tuple[int, int] = CHUNK,
        clock: FakeClock | None = None,
    ) -> None:
        self.clock = clock if clock is not None else FakeClock(now=T0, monotonic=0)
        self.faux = FauxProvider(chunk_size=chunk_size, clock=self.clock)
        self.faux.set_responses(list(responses))  # type: ignore[arg-type]
        self.models = Models(auth=EnvAuthResolver({}))
        self.models.set_provider(self.faux)
        self.events: list[AgentEvent] = []

    @property
    def model(self) -> object:
        return self.faux.get_model()

    def config(self, **overrides: object) -> AgentLoopConfig:
        settings: dict[str, object] = {
            "model": self.model,
            "convert_to_llm": llm_messages,
            "clock": self.clock,
        }
        settings.update(overrides)
        return AgentLoopConfig(**settings)  # type: ignore[arg-type]

    async def run(
        self,
        prompts: Sequence[object],
        context: AgentContext | None = None,
        *,
        signal: CancelToken | None = None,
        **overrides: object,
    ) -> list[object]:
        stream = agent_loop(
            prompts,  # type: ignore[arg-type]
            context if context is not None else AgentContext(),
            self.config(**overrides),
            stream_fn=self.models.stream,
            signal=signal,
        )
        async with asyncio.timeout(5):
            async for event in stream:
                self.events.append(event)
        return await stream.result()

    def types(self) -> list[str]:
        return [event.type for event in self.events]

    def updates(self) -> list[AssistantMessageEvent]:
        return [
            event.assistant_message_event
            for event in self.events
            if isinstance(event, MessageUpdateEvent)
        ]


def user(text: str) -> UserMessage:
    return UserMessage(timestamp=T0, content=text)


def system(text: str) -> SystemMessage:
    return SystemMessage(timestamp=T0, content=text)


def text_of(message: object) -> str:
    assert isinstance(message, AssistantMessage)
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def recording_factory(seen: list[list[object]], answer: str) -> object:
    """脚本化响应的函数形式：顺便把 Provider 收到的上下文记下来。"""

    def factory(context: object, options: object, state: object, model: object) -> AssistantMessage:
        seen.append(list(context.messages))  # type: ignore[attr-defined]
        return faux_message(answer)

    return factory


# ---------------------------------------------------------------------- 正常路径

ANSWER = "Hello, pi agent loop."
"""21 个字符 → 16 + 5，两块 delta。"""


async def test_text_turn_event_order() -> None:
    harness = Harness(responses=[faux_message(ANSWER)])
    messages = await harness.run([user("hi")])

    assert harness.types() == [
        "agent_start",
        "turn_start",
        "message_start",  # 用户消息
        "message_end",
        "message_start",  # 助手消息开始（partial）
        "message_update",  # text_start
        "message_update",  # text_delta 16 字符
        "message_update",  # text_delta 5 字符
        "message_update",  # text_end
        "message_end",
        "turn_end",
        "agent_end",
    ]

    enter, leave = harness.events[2], harness.events[3]
    assert isinstance(enter, MessageStartEvent) and isinstance(enter.message, UserMessage)
    assert isinstance(leave, MessageEndEvent)

    assert [type(message) for message in messages] == [UserMessage, AssistantMessage]
    answer = messages[1]
    assert isinstance(answer, AssistantMessage)
    assert text_of(answer) == ANSWER
    assert answer.stop_reason == "stop"
    # 循环记录的是**请求的**思考级别；没要求就是 off（与上游一致）。
    assert answer.thinking_level == "off"

    deltas = [event for event in harness.updates() if isinstance(event, TextDeltaEvent)]
    assert [delta.delta for delta in deltas] == ["Hello, pi agent ", "loop."]

    turn_end = harness.events[-2]
    assert isinstance(turn_end, TurnEndEvent) and turn_end.tool_results == []


async def test_prompt_messages_enter_the_transcript_before_the_request() -> None:
    seen: list[list[object]] = []
    harness = Harness(responses=[recording_factory(seen, "ok")])  # type: ignore[list-item]
    await harness.run([system("be brief"), user("hi")])

    assert [message.role for message in seen[0]] == ["system", "user"]  # type: ignore[attr-defined]


async def test_second_prompt_continues_the_transcript() -> None:
    seen: list[list[object]] = []
    harness = Harness(
        responses=[
            recording_factory(seen, "first answer"),
            recording_factory(seen, "second answer"),
        ]
    )  # type: ignore[list-item]
    context = AgentContext(messages=[system("be brief")])

    first = await harness.run([user("first")], context)
    context = AgentContext(messages=[*context.messages, *first])  # type: ignore[arg-type]
    second = await harness.run([user("second")], context)

    assert [message.role for message in seen[1]] == [  # type: ignore[attr-defined]
        "system",
        "user",
        "assistant",
        "user",
    ]
    assert [message.role for message in second] == ["user", "assistant"]


# ---------------------------------------------------------------------- 失败路径


async def test_provider_error_is_a_message_not_an_exception() -> None:
    harness = Harness(
        responses=[faux_message("", stop_reason="error", error_message="upstream exploded")]
    )
    messages = await harness.run([user("hi")])

    assert harness.types() == [
        "agent_start",
        "turn_start",
        "message_start",
        "message_end",
        "message_start",
        "message_update",  # 空文本块也有 start/delta/end
        "message_update",
        "message_update",
        "message_end",
        "turn_end",
        "agent_end",
    ]
    answer = messages[-1]
    assert isinstance(answer, AssistantMessage)
    assert answer.stop_reason == "error"
    assert answer.error_message == "upstream exploded"


async def test_abort_mid_stream_keeps_partial_text_and_ends_the_run() -> None:
    harness = Harness(responses=[faux_message("x" * 200)], chunk_size=(1, 1))
    token = CancelToken()
    stream = agent_loop(
        [user("hi")],
        AgentContext(),
        harness.config(),
        stream_fn=harness.models.stream,
        signal=token,
    )

    async with asyncio.timeout(5):
        async for event in stream:
            harness.events.append(event)
            if isinstance(event, MessageUpdateEvent) and isinstance(
                event.assistant_message_event, TextDeltaEvent
            ):
                token.cancel()
    messages = await stream.result()

    assert harness.types()[-1] == "agent_end"
    answer = messages[-1]
    assert isinstance(answer, AssistantMessage)
    assert answer.stop_reason == "aborted"
    assert 0 < len(text_of(answer)) < 200
    # 没有 done：没有任何一条助手消息以 stop 收尾。
    assert not any(
        isinstance(message, AssistantMessage) and message.stop_reason == "stop"
        for message in messages
    )


async def test_convert_to_llm_failure_becomes_an_error_message() -> None:
    harness = Harness(responses=[faux_message("never reached")])

    def boom(messages: list[object]) -> list[Message]:
        raise RuntimeError("convert 违约")

    messages = await harness.run([user("hi")], convert_to_llm=boom)

    assert harness.types() == [
        "agent_start",
        "turn_start",
        "message_start",  # 用户消息已经进过转录
        "message_end",
        "message_start",  # 失败消息
        "message_end",
        "turn_end",
        "agent_end",
    ]
    failure = messages[-1]
    assert isinstance(failure, AssistantMessage)
    assert failure.stop_reason == "error"
    assert failure.error_message == "convert 违约"
    assert failure.timestamp == T0  # 失败消息用注入的时钟
    assert harness.faux.state.call_count == 0  # 请求根本没发出去


async def test_stream_without_terminal_event_is_reported_as_error() -> None:
    harness = Harness()

    def broken_stream(model: object, context: object, options: object) -> object:
        stream = AssistantMessageEventStream(harness.clock)
        partial = AssistantMessage(
            timestamp=T0, api="faux", provider="faux", model="faux-1", stop_reason="pending"
        )
        stream.push(StartEvent(partial=partial))
        stream.end()  # 没有 done/error，也没有结果
        return stream

    stream = agent_loop(
        [user("hi")],
        AgentContext(),
        harness.config(),
        stream_fn=broken_stream,  # type: ignore[arg-type]
    )
    async with asyncio.timeout(5):
        async for event in stream:
            harness.events.append(event)
    result = await stream.result()

    assert harness.types()[-1] == "agent_end"
    failure = result[-1]
    assert isinstance(failure, AssistantMessage)
    assert failure.stop_reason == "error"
    assert failure.error_message


# ---------------------------------------------------------------------- 投影边界


async def test_transform_runs_before_convert_once_per_request() -> None:
    calls: list[str] = []
    seen: list[list[object]] = []

    async def transform(messages: list[object], signal: object) -> list[object]:
        calls.append("transform")
        return messages[1:]  # 丢掉首条系统消息

    def convert(messages: list[object]) -> list[Message]:
        calls.append("convert")
        return llm_messages(messages)

    harness = Harness(responses=[recording_factory(seen, "ok")])  # type: ignore[list-item]
    await harness.run(
        [user("hi")],
        AgentContext(messages=[system("dropped")]),
        transform_context=transform,
        convert_to_llm=convert,
    )

    assert calls == ["transform", "convert"]
    assert [message.role for message in seen[0]] == ["user"]  # type: ignore[attr-defined]


async def test_get_api_key_wins_over_explicit_options() -> None:
    seen: list[SimpleStreamOptions | None] = []
    harness = Harness(responses=[faux_message("ok"), faux_message("ok")])

    def stream_fn(model: object, context: object, options: SimpleStreamOptions | None) -> object:
        seen.append(options)
        return harness.models.stream(model, context, options)  # type: ignore[arg-type]

    async def run(**overrides: object) -> None:
        stream = agent_loop(
            [user("hi")],
            AgentContext(),
            harness.config(**overrides),
            stream_fn=stream_fn,  # type: ignore[arg-type]
        )
        async with asyncio.timeout(5):
            async for _event in stream:
                pass

    await run(
        stream_options=SimpleStreamOptions(api_key="from-options"),
        get_api_key=lambda provider: f"key-for-{provider}",
    )
    await run(
        stream_options=SimpleStreamOptions(api_key="from-options"),
        get_api_key=lambda provider: None,
    )

    assert seen[0] is not None and seen[0].api_key == "key-for-faux"
    assert seen[1] is not None and seen[1].api_key == "from-options"


# ---------------------------------------------------------------------- 快照语义


async def test_event_messages_are_snapshots() -> None:
    harness = Harness(responses=[faux_message(ANSWER)])
    stream = agent_loop(
        [user("hi")], AgentContext(), harness.config(), stream_fn=harness.models.stream
    )

    async with asyncio.timeout(5):
        async for event in stream:
            harness.events.append(event)
            if isinstance(event, MessageEndEvent) and isinstance(event.message, AssistantMessage):
                event.message.content.clear()  # 订阅者手欠
    messages = await stream.result()

    assert text_of(messages[-1]) == ANSWER


# ---------------------------------------------------------------------- 继续与前置条件


async def test_agent_loop_continue_uses_existing_transcript() -> None:
    harness = Harness(responses=[faux_message("continued")])
    context = AgentContext(messages=[system("be brief"), user("first")])

    stream = agent_loop_continue(context, harness.config(), stream_fn=harness.models.stream)
    async with asyncio.timeout(5):
        async for event in stream:
            harness.events.append(event)
    messages = await stream.result()

    assert harness.types()[:2] == ["agent_start", "turn_start"]
    assert harness.types()[-1] == "agent_end"
    assert [message.role for message in messages] == ["assistant"]
    assert text_of(messages[0]) == "continued"


def test_agent_loop_continue_rejects_invalid_tails() -> None:
    harness = Harness()
    with pytest.raises(ValueError, match="no messages in context"):
        agent_loop_continue(AgentContext(), harness.config(), stream_fn=harness.models.stream)

    finished = AgentContext(
        messages=[user("hi"), AssistantMessage(timestamp=T0, stop_reason="stop")]
    )
    with pytest.raises(ValueError, match="message role: assistant"):
        agent_loop_continue(finished, harness.config(), stream_fn=harness.models.stream)


def test_agent_loop_requires_a_running_loop() -> None:
    harness = Harness()
    with pytest.raises(RuntimeError, match="必须在事件循环内调用"):
        agent_loop([user("hi")], AgentContext(), harness.config(), stream_fn=harness.models.stream)
