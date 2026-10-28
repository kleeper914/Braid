"""S06 契约测试：工具调用闭环（顺序执行）。

断言的是**闭环**，不是"函数被调用了"：

1. **消息序列**：``user → assistant(toolCall) → toolResult → assistant(text)``。工具结果
   必须是独立消息，否则下一回合的请求带不上它，模型会重复调用同一个工具。
2. **事件顺序**：``tool_execution_start → end → 工具结果消息 → turn_end → turn_start``。
   顺序换了，UI 会先看到"结果进转录"再看到"执行结束"。
3. **失败即结果**：未知工具、参数非法、工具抛异常、输出被截断，四种失败都变成
   ``is_error=True`` 的工具结果，循环继续，run 不中断。
4. **批内并发**：默认两个独立调用会同时执行（S07 起与上游对齐），结果消息仍按源顺序。

全部离线：Faux Provider + 注入时钟 + 脚本工具，不发任何网络请求。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

import pytest

from pi_agent import (
    AgentContext,
    AgentEvent,
    AgentLoopConfig,
    AgentTool,
    AgentToolResult,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    agent_loop,
    run_agent_loop,
    tool_declarations,
)
from pi_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Message,
    Models,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
    faux_message,
    faux_tool_call,
)

CHUNK = (4, 4)
T0 = 1_760_000_000_000

READ_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}


# ------------------------------------------------------------------------ 装配


def llm_messages(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def user(text: str) -> UserMessage:
    return UserMessage(timestamp=T0, content=text)


def tool_call(name: str, arguments: dict[str, JsonValue], *, id: str = "call_1") -> ToolCall:
    return ToolCall(id=id, name=name, arguments=arguments)


def calls_tool(
    name: str, arguments: dict[str, JsonValue], *, id: str = "call_1"
) -> AssistantMessage:
    """一轮"模型要求调用工具"的脚本响应。"""
    return faux_message([faux_tool_call(name, arguments, id=id)], stop_reason="toolUse")


type Execute = Callable[[str, dict[str, JsonValue], object, object], Awaitable[AgentToolResult]]


def make_tool(
    execute: Execute,
    *,
    name: str = "read",
    parameters: dict[str, JsonValue] | None = None,
    prepare: Callable[[dict[str, JsonValue]], dict[str, JsonValue]] | None = None,
) -> AgentTool:
    return AgentTool(
        name=name,
        label=name.title(),
        description=f"{name} tool",
        parameters=READ_SCHEMA if parameters is None else parameters,
        execute=execute,  # type: ignore[arg-type]
        prepare_arguments=prepare,
    )


def returns(text: str, **extra: object) -> Execute:
    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        return AgentToolResult(content=[TextContent(text=text)], **extra)  # type: ignore[arg-type]

    return execute


def _declaring_system(tools: Sequence[AgentTool]) -> SystemMessage:
    """首条系统消息：声明这些工具可用。"""
    return SystemMessage(timestamp=T0, content="", tools_added=tool_declarations(tools))


class Harness:
    def __init__(
        self,
        *,
        responses: Sequence[object] = (),
        tools: Sequence[AgentTool] = (),
        messages: Sequence[Message] = (),
        clock: FakeClock | None = None,
    ) -> None:
        self.clock = clock if clock is not None else FakeClock(now=T0, monotonic=0)
        self.faux = FauxProvider(chunk_size=CHUNK, clock=self.clock)
        self.faux.set_responses(list(responses))  # type: ignore[arg-type]
        self.models = Models(auth=EnvAuthResolver({}))
        self.models.set_provider(self.faux)
        # 工具声明写在转录里（PLAN §1.6-6）：真实的组装点总是先落一条系统消息再跑循环，
        # 否则循环会在每次 run 开头补一条"这些工具现在可用了"，把消息序列的断言搅乱。
        prelude = [_declaring_system(tools)] if tools else []
        self.context = AgentContext(messages=[*prelude, *messages], tools=list(tools))
        self.events: list[AgentEvent] = []

    def config(self, **overrides: object) -> AgentLoopConfig:
        settings: dict[str, object] = {
            "model": self.faux.get_model(),
            "convert_to_llm": llm_messages,
            "clock": self.clock,
        }
        settings.update(overrides)
        return AgentLoopConfig(**settings)  # type: ignore[arg-type]

    async def run(self, prompts: Sequence[object] = (), **overrides: object) -> list[object]:
        stream = agent_loop(
            prompts,  # type: ignore[arg-type]
            self.context,
            self.config(**overrides),
            stream_fn=self.models.stream,
        )
        async with asyncio.timeout(5):
            async for event in stream:
                self.events.append(event)
        return await stream.result()  # type: ignore[return-value]

    def types(self, *, include_updates: bool = True) -> list[str]:
        return [
            event.type for event in self.events if include_updates or event.type != "message_update"
        ]


def roles(messages: Sequence[object]) -> list[str]:
    return [message.role for message in messages]  # type: ignore[attr-defined]


def text_of(message: object) -> str:
    assert isinstance(message, AssistantMessage)
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def tool_result(messages: Sequence[object], index: int) -> ToolResultMessage:
    message = messages[index]
    assert isinstance(message, ToolResultMessage)
    return message


# ---------------------------------------------------------------------- 正常路径


async def test_tool_round_trip_message_sequence() -> None:
    seen: list[dict[str, JsonValue]] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        seen.append(args)
        assert tool_call_id == "call_1"
        return AgentToolResult(content=[TextContent(text="# ppi\n项目说明")])

    harness = Harness(
        responses=[calls_tool("read", {"path": "README.md"}), faux_message("看过了，是一份说明。")],
        tools=[make_tool(execute)],
    )
    messages = await harness.run([user("读一下 README")])

    assert roles(messages) == ["user", "assistant", "toolResult", "assistant"]
    assert seen == [{"path": "README.md"}]

    result = tool_result(messages, 2)
    assert result.tool_call_id == "call_1"
    assert result.tool_name == "read"
    assert result.is_error is False
    assert text_of_result(result) == "# ppi\n项目说明"

    assert text_of(messages[3]) == "看过了，是一份说明。"


def text_of_result(message: ToolResultMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


async def test_tool_round_trip_event_order() -> None:
    harness = Harness(
        responses=[calls_tool("read", {"path": "README.md"}), faux_message("done")],
        tools=[make_tool(returns("ok"))],
    )
    await harness.run([user("hi")])

    assert harness.types(include_updates=False) == [
        "agent_start",
        "turn_start",
        "message_start",  # user
        "message_end",
        "message_start",  # assistant(toolCall)
        "message_end",
        "tool_execution_start",
        "tool_execution_end",
        "message_start",  # toolResult
        "message_end",
        "turn_end",
        "turn_start",  # 第二回合：工具结果引出的请求
        "message_start",  # assistant(text)
        "message_end",
        "turn_end",
        "agent_end",
    ]

    first_turn_end = next(event for event in harness.events if isinstance(event, TurnEndEvent))
    assert len(first_turn_end.tool_results) == 1


async def test_second_request_carries_the_tool_result() -> None:
    seen: list[list[Message]] = []

    def record(context: object, options: object, state: object, model: object) -> AssistantMessage:
        seen.append(list(context.messages))  # type: ignore[attr-defined]
        return faux_message("done")

    harness = Harness(
        responses=[calls_tool("read", {"path": "README.md"}), record],
        tools=[make_tool(returns("file body"))],
    )
    await harness.run([user("hi")])

    # 首条是声明工具的系统消息：模型能看到"read 可用"，才可能调用它。
    assert [[message.role for message in batch] for batch in seen] == [
        ["system", "user", "assistant", "toolResult"],
    ]
    assert tool_result(seen[0], 3).tool_call_id == "call_1"


# ---------------------------------------------------------------------- 失败路径


async def test_unknown_tool_is_an_error_result_and_the_loop_continues() -> None:
    harness = Harness(responses=[calls_tool("nope", {}), faux_message("换个方式回答")])
    messages = await harness.run([user("hi")])

    result = tool_result(messages, 2)
    assert result.is_error is True
    assert text_of_result(result) == "Tool nope not found"
    # 工具不存在也要继续：模型需要看到错误，才可能改用别的工具或直接回答。
    assert roles(messages) == ["user", "assistant", "toolResult", "assistant"]
    assert text_of(messages[-1]) == "换个方式回答"


async def test_invalid_arguments_fail_before_execution() -> None:
    executed: list[dict[str, JsonValue]] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(args)
        return AgentToolResult()

    harness = Harness(
        responses=[calls_tool("read", {}), faux_message("参数不对")],
        tools=[make_tool(execute)],
    )
    messages = await harness.run([user("hi")])

    assert executed == []
    result = tool_result(messages, 2)
    assert result.is_error is True
    assert 'Validation failed for tool "read":' in text_of_result(result)
    assert "  - path: 'path' is a required property" in text_of_result(result)
    # 没执行就没有耗时：省略字段，而不是写 0。
    assert result.duration_ms is None


async def test_argument_parse_error_from_provider_is_reported() -> None:
    """Provider 解析不出参数时不能让工具"带着空参数"跑起来。"""
    broken = AssistantMessage(
        timestamp=T0,
        content=[ToolCall(id="call_1", name="read", arguments_error="Unterminated string")],
        stop_reason="toolUse",
    )
    harness = Harness(responses=[broken, faux_message("重试")], tools=[make_tool(returns("ok"))])
    messages = await harness.run([user("hi")])

    result = tool_result(messages, 2)
    assert result.is_error is True
    assert text_of_result(result) == 'Invalid arguments for tool "read": Unterminated string'


async def test_prepare_arguments_fixes_legacy_field_names() -> None:
    seen: list[dict[str, JsonValue]] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        seen.append(args)
        return AgentToolResult(content=[TextContent(text="ok")])

    def prepare(arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
        if "file" in arguments:
            return {"path": arguments["file"]}
        return arguments

    harness = Harness(
        responses=[calls_tool("read", {"file": "README.md"}), faux_message("done")],
        tools=[make_tool(execute, prepare=prepare)],
    )
    await harness.run([user("hi")])

    # 旧字段名被修补成新字段名，校验通过，工具拿到的是修补后的参数。
    assert seen == [{"path": "README.md"}]


async def test_tool_exception_is_an_error_result() -> None:
    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        raise FileNotFoundError("README.md 不存在")

    harness = Harness(
        responses=[calls_tool("read", {"path": "README.md"}), faux_message("那就换个文件")],
        tools=[make_tool(execute)],
    )
    messages = await harness.run([user("hi")])

    result = tool_result(messages, 2)
    assert result.is_error is True
    assert text_of_result(result) == "README.md 不存在"
    # 执行过就有耗时（哪怕是失败）。
    assert result.duration_ms == 0


async def test_tool_reported_error_keeps_details_and_structured_content() -> None:
    """``is_error=True`` 的结果要保留结构化信息：UI 靠它渲染，模型只看 content。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        return AgentToolResult(
            content=[TextContent(text="权限不足")],
            details={"code": "EACCES", "path": args["path"]},
            structured_content={"retryable": False},
            is_error=True,
        )

    harness = Harness(
        responses=[calls_tool("read", {"path": "/root/x"}), faux_message("知道了")],
        tools=[make_tool(execute)],
    )
    messages = await harness.run([user("hi")])

    result = tool_result(messages, 2)
    assert result.is_error is True
    assert result.details == {"code": "EACCES", "path": "/root/x"}
    assert result.content == [TextContent(text="权限不足")]


async def test_truncated_tool_calls_are_all_failed() -> None:
    """``stop_reason="length"``：整批不执行，每个调用都得到一条"重新发起"的错误结果。"""
    executed: list[str] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(tool_call_id)
        return AgentToolResult()

    truncated = faux_message(
        [
            faux_tool_call("read", {"path": "a.txt"}, id="call_1"),
            faux_tool_call("read", {"path": "b.txt"}, id="call_2"),
        ],
        stop_reason="length",
    )
    harness = Harness(
        responses=[truncated, faux_message("重发一次")],
        tools=[make_tool(execute)],
    )
    messages = await harness.run([user("hi")])

    assert executed == []
    assert roles(messages) == ["user", "assistant", "toolResult", "toolResult", "assistant"]
    for index in (2, 3):
        result = tool_result(messages, index)
        assert result.is_error is True
        assert "output token limit" in text_of_result(result)
        assert result.duration_ms is None


async def test_error_turn_does_not_execute_tool_calls() -> None:
    """``stop_reason="error"`` 是硬退出：即使消息里带着工具调用也不能执行。"""
    executed: list[str] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(tool_call_id)
        return AgentToolResult()

    failed = faux_message(
        [faux_tool_call("read", {"path": "a.txt"}, id="call_1")],
        stop_reason="error",
        error_message="upstream exploded",
    )
    harness = Harness(responses=[failed], tools=[make_tool(execute)])
    messages = await harness.run([user("hi")])

    assert executed == []
    assert roles(messages) == ["user", "assistant"]
    assert harness.types(include_updates=False)[-2:] == ["turn_end", "agent_end"]


# -------------------------------------------------------------------- 结果细节


async def test_empty_tool_content_becomes_an_empty_list() -> None:
    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        return AgentToolResult(details={"wrote": "a.txt"})

    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(execute)],
    )
    messages = await harness.run([user("hi")])

    result = tool_result(messages, 2)
    assert result.content == []
    assert result.details == {"wrote": "a.txt"}


async def test_tool_result_message_carries_usage_and_the_injected_clock() -> None:
    clock = FakeClock(now=T0, monotonic=0)

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        return AgentToolResult(
            content=[TextContent(text="ok")],
            details={"lines": 3},
            usage=None,
        )

    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(execute)],
        clock=clock,
    )
    messages = await harness.run([user("hi")])

    result = tool_result(messages, 2)
    assert result.timestamp == T0
    assert result.details == {"lines": 3}


async def test_duration_is_measured_with_the_monotonic_clock() -> None:
    clock = FakeClock(now=T0, monotonic=100)

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        clock.monotonic += 25
        return AgentToolResult(content=[TextContent(text="ok")])

    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(execute)],
        clock=clock,
    )
    messages = await harness.run([user("hi")])

    assert tool_result(messages, 2).duration_ms == 25

    end = next(event for event in harness.events if isinstance(event, ToolExecutionEndEvent))
    assert end.duration_ms == 25


async def test_tool_progress_updates_are_forwarded() -> None:
    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        assert isinstance(on_update, Callable)
        await on_update(AgentToolResult(content=[TextContent(text="已读 1/2")]))
        await on_update(AgentToolResult(content=[TextContent(text="已读 2/2")]))
        return AgentToolResult(content=[TextContent(text="两行")])

    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(execute)],
    )
    messages = await harness.run([user("hi")])

    updates = [event for event in harness.events if isinstance(event, ToolExecutionUpdateEvent)]
    assert [text_of_result_of(event.partial_result) for event in updates] == [
        "已读 1/2",
        "已读 2/2",
    ]
    # 进度只是给 UI 看的：转录里只有最终结果。
    assert text_of_result(tool_result(messages, 2)) == "两行"


def text_of_result_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


# -------------------------------------------------------------------- 顺序与快照


async def test_multiple_tool_calls_run_concurrently() -> None:
    """默认并发：两个调用互相等对方开始，任意一个被串行执行都会超时。

    S06 曾固定串行（PARITY P-22 已删除），S07 起与上游对齐为 ``"parallel"``。断言用
    "互等"而不是"看谁先结束"：完成顺序取决于调度器，真正要证明的是两个 ``execute``
    的时间区间有重叠。
    """
    both_started = asyncio.Event()
    started: list[str] = []

    def tool(name: str) -> AgentTool:
        async def execute(
            tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
        ) -> AgentToolResult:
            started.append(name)
            if len(started) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1)
            return AgentToolResult(content=[TextContent(text=name)])

        return make_tool(execute, name=name)

    harness = Harness(
        responses=[
            faux_message(
                [
                    faux_tool_call("first", {"path": "1"}, id="call_1"),
                    faux_tool_call("second", {"path": "2"}, id="call_2"),
                ],
                stop_reason="toolUse",
            ),
            faux_message("done"),
        ],
        tools=[tool("first"), tool("second")],
    )
    messages = await harness.run([user("hi")])

    # 两个 execute 都跑起来了，而且都等到了对方：串行执行会让第一个超时。
    assert started == ["first", "second"]
    # 结果消息仍按源顺序。
    assert [
        message.tool_call_id for message in messages if isinstance(message, ToolResultMessage)
    ] == [
        "call_1",
        "call_2",
    ]

    starts = [event for event in harness.events if isinstance(event, ToolExecutionStartEvent)]
    assert [event.tool_call_id for event in starts] == ["call_1", "call_2"]


async def test_tool_events_are_snapshots() -> None:
    """订阅者把事件里的结果改坏，不能影响转录（与 P-20 同一条规则）。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        return AgentToolResult(content=[TextContent(text="original")])

    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(execute)],
    )
    stream = agent_loop(
        [user("hi")], harness.context, harness.config(), stream_fn=harness.models.stream
    )
    async with asyncio.timeout(5):
        async for event in stream:
            harness.events.append(event)
            if isinstance(event, ToolExecutionEndEvent):
                event.result.content.clear()
            if isinstance(event, MessageEndEvent) and isinstance(event.message, ToolResultMessage):
                event.message.content.clear()
    messages = await stream.result()

    result = tool_result(messages, 2)
    assert text_of_result(result) == "original"


async def test_tool_result_is_copied_into_the_transcript() -> None:
    """工具手里留着结果对象也改不动转录：进消息时内容列表是复制的。

    真实场景：工具把结果交给一个后台汇报者，汇报者在 run 结束后往里追加了一行日志。
    没有这次复制，转录里那条 ``toolResult`` 会莫名其妙多出一行。
    """
    kept: list[list[TextContent]] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        result = AgentToolResult(content=[TextContent(text="original")])
        kept.append(result.content)
        return result

    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(execute)],
    )
    messages = await harness.run([user("hi")])

    kept[0].append(TextContent(text="late log line"))

    assert text_of_result(tool_result(messages, 2)) == "original"


async def test_async_event_sink_cannot_corrupt_the_tool_result() -> None:
    """异步接收器在事件处理中改结果，也不能影响随后造出来的工具结果消息。

    这条路径用 ``run_agent_loop`` 直接注入 emit：``agent_loop`` 的接收器是同步的
    ``stream.push``，订阅者的改写发生在消息造好之后，碰不到这个时序。S08 的 ``Agent``
    会 ``await`` 每一个订阅者，那时"事件处理期间"就是真实存在的时间窗口。
    """

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        return AgentToolResult(content=[TextContent(text="original")])

    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(execute)],
    )

    async def emit(event: AgentEvent) -> None:
        if isinstance(event, ToolExecutionEndEvent):
            event.result.content.clear()

    messages = await run_agent_loop(
        [user("hi")], harness.context, harness.config(), emit, stream_fn=harness.models.stream
    )

    assert text_of_result(tool_result(messages, 2)) == "original"


async def test_tool_message_events_are_preceded_by_execution_end() -> None:
    """``message_start`` 之前必须有同一调用的 ``tool_execution_end``，否则 UI 会先看到结果。"""
    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(returns("ok"))],
    )
    await harness.run([user("hi")])

    stream_events = [event for event in harness.events if not isinstance(event, MessageUpdateEvent)]
    end = next(
        index
        for index, event in enumerate(stream_events)
        if isinstance(event, ToolExecutionEndEvent)
    )
    assert isinstance(stream_events[end + 1], MessageStartEvent)
    assert isinstance(stream_events[end + 2], MessageEndEvent)
    assert isinstance(stream_events[end + 2].message, ToolResultMessage)


async def test_message_update_events_still_cover_the_tool_call_block() -> None:
    """工具调用块的流式事件不能被工具执行吞掉：UI 要靠它显示"正在调用"。"""
    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(returns("ok"))],
    )
    await harness.run([user("hi")])

    inner = [
        event.assistant_message_event.type
        for event in harness.events
        if isinstance(event, MessageUpdateEvent)
    ]
    assert "toolcall_start" in inner
    assert "toolcall_delta" in inner
    assert "toolcall_end" in inner


async def test_transcript_keeps_the_assistant_tool_call_message() -> None:
    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(returns("ok"))],
    )
    messages = await harness.run([user("hi")])

    assert isinstance(messages[1], AssistantMessage)
    calls = [block for block in messages[1].content if isinstance(block, ToolCall)]
    assert [(call.id, call.name, call.arguments) for call in calls] == [
        ("call_1", "read", {"path": "a.txt"})
    ]
    assert messages[1].stop_reason == "toolUse"


async def test_batch_loop_terminates_when_the_model_stops_calling_tools() -> None:
    """工具结果之后模型不再调用工具，run 就结束——不能无限循环。"""
    harness = Harness(
        responses=[calls_tool("read", {"path": "a.txt"}), faux_message("done")],
        tools=[make_tool(returns("ok"))],
    )
    await harness.run([user("hi")])

    assert harness.types(include_updates=False).count("turn_start") == 2
    assert harness.types(include_updates=False).count("turn_end") == 2
    # 第二个响应没有工具调用，所以只请求了两次模型。
    assert harness.faux.state.call_count == 2


@pytest.mark.parametrize("stop_reason", ["stop", "toolUse"])
async def test_tool_calls_are_honored_regardless_of_stop_reason(stop_reason: str) -> None:
    """有的 Provider 在有工具调用时仍报 ``stop``；判断依据是消息内容，不是终止原因。"""
    response = faux_message(
        [faux_tool_call("read", {"path": "a.txt"}, id="call_1")], stop_reason=stop_reason
    )
    executed: list[str] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(tool_call_id)
        return AgentToolResult()

    harness = Harness(responses=[response, faux_message("done")], tools=[make_tool(execute)])
    await harness.run([user("hi")])

    assert executed == ["call_1"]
