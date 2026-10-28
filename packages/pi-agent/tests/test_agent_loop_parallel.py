"""S07 契约测试：并行工具执行与 before/after 钩子。

断言的是三组**可观察**的规则，不是实现细节：

1. **两套顺序**：``tool_execution_start`` 按源顺序（预检串行），``tool_execution_end``
   按完成顺序（执行并发），工具结果消息又回到源顺序（转录是下一回合的输入）。
   把三者混成一套，UI 会失去实时性，或者模型看到结果与调用错位。
2. **钩子的两个方向**：``before_tool_call`` 只能"拦或不拦"，拦截仍产出一条
   ``is_error`` 结果；``after_tool_call`` 只能"字段级替换"，未提供的字段保持原值。
3. **早停的条件**：``terminate`` 只有整批结果都为真才生效。

全部离线：Faux Provider + 注入时钟 + 脚本工具。并发证据用 ``asyncio.Event`` 让两个工具
互相等待——串行执行会让第一个超时，而不是靠"谁先谁后"这种调度器相关的观察。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from pi_agent import (
    AfterToolCallContext,
    AfterToolCallResult,
    AgentContext,
    AgentEvent,
    AgentLoopConfig,
    AgentTool,
    AgentToolResult,
    BeforeToolCallContext,
    BeforeToolCallResult,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionMode,
    TurnEndEvent,
    agent_loop,
    run_tool_call,
    tool_declarations,
)
from pi_ai import (
    AssistantMessage,
    CancelToken,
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
    Usage,
    UserMessage,
    faux_message,
    faux_tool_call,
)

CHUNK = (4, 4)
T0 = 1_760_000_000_000

PATH_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}

type Execute = Callable[[str, dict[str, JsonValue], object, object], Awaitable[AgentToolResult]]


# ------------------------------------------------------------------------ 装配


def llm_messages(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def user(text: str) -> UserMessage:
    return UserMessage(timestamp=T0, content=text)


def calls_tools(*calls: tuple[str, str]) -> AssistantMessage:
    """一轮"模型要求调用多个工具"的脚本响应。``calls`` 是 ``(工具名, path 参数值)``。"""
    blocks = [
        faux_tool_call(name, {"path": value}, id=f"call_{index}")
        for index, (name, value) in enumerate(calls, 1)
    ]
    return faux_message(blocks, stop_reason="toolUse")


def make_tool(
    execute: Execute,
    *,
    name: str = "read",
    execution_mode: ToolExecutionMode | None = None,
    prepare: Callable[[dict[str, JsonValue]], dict[str, JsonValue]] | None = None,
) -> AgentTool:
    return AgentTool(
        name=name,
        label=name.title(),
        description=f"{name} tool",
        parameters=PATH_SCHEMA,
        execute=execute,
        prepare_arguments=prepare,
        execution_mode=execution_mode,
    )


def returns(text: str, **extra: object) -> Execute:
    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        return AgentToolResult(content=[TextContent(text=text)], **extra)  # type: ignore[arg-type]

    return execute


@dataclass(slots=True)
class Harness:
    clock: FakeClock
    faux: FauxProvider
    models: Models
    context: AgentContext

    @classmethod
    def build(
        cls,
        *,
        responses: Sequence[object] = (),
        tools: Sequence[AgentTool] = (),
        messages: Sequence[Message] = (),
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(chunk_size=CHUNK, clock=clock)
        faux.set_responses(list(responses))  # type: ignore[arg-type]
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        # 工具声明先落进转录，循环才不会在 run 开头补一条（PLAN §1.6-6）。
        prelude = (
            [SystemMessage(timestamp=T0, content="", tools_added=tool_declarations(tools))]
            if tools
            else []
        )
        return cls(
            clock=clock,
            faux=faux,
            models=models,
            context=AgentContext(messages=[*prelude, *messages], tools=list(tools)),
        )

    def config(self, **overrides: object) -> AgentLoopConfig:
        settings: dict[str, object] = {
            "model": self.faux.get_model(),
            "convert_to_llm": llm_messages,
            "clock": self.clock,
        }
        settings.update(overrides)
        return AgentLoopConfig(**settings)  # type: ignore[arg-type]

    async def run(
        self,
        prompts: Sequence[object] = (),
        *,
        signal: CancelToken | None = None,
        **overrides: object,
    ) -> tuple[list[object], list[AgentEvent]]:
        events: list[AgentEvent] = []
        stream = agent_loop(
            prompts,  # type: ignore[arg-type]
            self.context,
            self.config(**overrides),
            stream_fn=self.models.stream,
            signal=signal,
        )
        async with asyncio.timeout(5):
            async for event in stream:
                events.append(event)
        return await stream.result(), events  # type: ignore[return-value]


def roles(messages: Sequence[object]) -> list[str]:
    return [message.role for message in messages]  # type: ignore[attr-defined]


def text_of_result(message: ToolResultMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def result_ids(messages: Sequence[object]) -> list[str]:
    return [message.tool_call_id for message in messages if isinstance(message, ToolResultMessage)]


def result_texts(messages: Sequence[object]) -> list[str]:
    return [
        text_of_result(message) for message in messages if isinstance(message, ToolResultMessage)
    ]


def end_events(events: Sequence[AgentEvent]) -> list[ToolExecutionEndEvent]:
    return [event for event in events if isinstance(event, ToolExecutionEndEvent)]


def visible(events: Sequence[AgentEvent]) -> list[AgentEvent]:
    return [event for event in events if not isinstance(event, MessageUpdateEvent)]


def kind_counts(events: Sequence[AgentEvent]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for event in visible(events):
        counts[event.type] = counts.get(event.type, 0) + 1
    return counts


# -------------------------------------------------------------------- 两套顺序


async def test_preflight_is_serial_and_execution_is_concurrent() -> None:
    """两个开始事件都先发出，执行才并发开始。"""
    gate = asyncio.Event()
    arrived: list[str] = []

    def tool(name: str) -> AgentTool:
        async def execute(
            tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
        ) -> AgentToolResult:
            arrived.append(name)
            if len(arrived) == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), timeout=1)
            return AgentToolResult(content=[TextContent(text=name)])

        return make_tool(execute, name=name)

    harness = Harness.build(
        responses=[calls_tools(("first", "a"), ("second", "b")), faux_message("done")],
        tools=[tool("first"), tool("second")],
    )
    _, events = await harness.run([user("hi")])

    kinds = [event.type for event in visible(events)]
    starts = [index for index, kind in enumerate(kinds) if kind == "tool_execution_start"]
    first_end = kinds.index("tool_execution_end")
    assert len(starts) == 2
    # 两个 start 都在第一个 end 之前：预检跑完才开始执行。
    assert max(starts) < first_end
    assert arrived == ["first", "second"]


async def test_end_events_follow_completion_order_while_messages_follow_source_order() -> None:
    """A 先开始但后完成：结束事件是 B、A，结果消息是 A、B。"""
    b_done = asyncio.Event()

    async def slow(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        # A 等 B 跑完，保证"先开始的最后结束"。
        await asyncio.wait_for(b_done.wait(), timeout=1)
        return AgentToolResult(content=[TextContent(text="A")])

    async def fast(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        b_done.set()
        return AgentToolResult(content=[TextContent(text="B")])

    harness = Harness.build(
        responses=[calls_tools(("slow", "a"), ("fast", "b")), faux_message("done")],
        tools=[make_tool(slow, name="slow"), make_tool(fast, name="fast")],
    )
    messages, events = await harness.run([user("hi")])

    assert [event.tool_call_id for event in end_events(events)] == ["call_2", "call_1"]
    # 消息按助手消息里的调用顺序：模型看到的结果与它发出的调用一一对位。
    assert result_ids(messages) == ["call_1", "call_2"]
    assert result_texts(messages) == ["A", "B"]

    turn_end = next(event for event in events if isinstance(event, TurnEndEvent))
    assert [result.tool_call_id for result in turn_end.tool_results] == ["call_1", "call_2"]


# ---------------------------------------------------------------- 执行方式覆盖


async def test_tool_declared_sequential_makes_the_whole_batch_sequential() -> None:
    """一个工具要求独占，另一个也不能先跑：整批退化。"""
    order: list[str] = []
    inflight = 0

    def tool(name: str, mode: ToolExecutionMode | None) -> AgentTool:
        async def execute(
            tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
        ) -> AgentToolResult:
            nonlocal inflight
            inflight += 1
            # 串行的不变量：任何时刻最多一个 execute 在跑。
            assert inflight == 1, f"{name} 开始时已有 {inflight} 个工具在执行"
            try:
                order.append(f"{name}:start")
                await asyncio.sleep(0)
                order.append(f"{name}:end")
            finally:
                inflight -= 1
            return AgentToolResult(content=[TextContent(text=name)])

        return make_tool(execute, name=name, execution_mode=mode)

    harness = Harness.build(
        responses=[calls_tools(("plain", "a"), ("exclusive", "b")), faux_message("done")],
        tools=[tool("plain", None), tool("exclusive", "sequential")],
    )
    await harness.run([user("hi")])

    assert order == ["plain:start", "plain:end", "exclusive:start", "exclusive:end"]


async def test_config_sequential_runs_the_batch_one_at_a_time() -> None:
    order: list[str] = []
    inflight = 0

    def tool(name: str) -> AgentTool:
        async def execute(
            tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
        ) -> AgentToolResult:
            nonlocal inflight
            inflight += 1
            assert inflight == 1, f"{name} 开始时已有 {inflight} 个工具在执行"
            try:
                order.append(f"{name}:start")
                await asyncio.sleep(0)
                order.append(f"{name}:end")
            finally:
                inflight -= 1
            return AgentToolResult(content=[TextContent(text=name)])

        return make_tool(execute, name=name)

    harness = Harness.build(
        responses=[calls_tools(("first", "a"), ("second", "b")), faux_message("done")],
        tools=[tool("first"), tool("second")],
    )
    await harness.run([user("hi")], tool_execution="sequential")

    assert order == ["first:start", "first:end", "second:start", "second:end"]


# ---------------------------------------------------------------------- 前置钩子


async def test_before_hook_blocks_execution_and_reports_the_reason() -> None:
    executed: list[str] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(tool_call_id)
        return AgentToolResult()

    def before(context: BeforeToolCallContext, signal: CancelToken | None) -> BeforeToolCallResult:
        assert context.tool_call.name == "read"
        assert context.args == {"path": "secret.txt"}
        return BeforeToolCallResult(block=True, reason="denied by policy")

    harness = Harness.build(
        responses=[calls_tools(("read", "secret.txt")), faux_message("那我换个文件")],
        tools=[make_tool(execute)],
    )
    messages, _ = await harness.run([user("hi")], before_tool_call=before)

    assert executed == []
    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert text_of_result(result) == "denied by policy"
    # 拦截不中断循环：模型看到了拒绝原因，可以换一种做法。
    assert roles(messages) == ["user", "assistant", "toolResult", "assistant"]


async def test_before_hook_default_reason() -> None:
    harness = Harness.build(
        responses=[calls_tools(("read", "a.txt")), faux_message("ok")],
        tools=[make_tool(returns("never runs"))],
    )
    messages, _ = await harness.run(
        [user("hi")], before_tool_call=lambda context, signal: BeforeToolCallResult(block=True)
    )

    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert text_of_result(result) == "Tool execution was blocked"
    # 没执行就没有耗时。
    assert result.duration_ms is None


async def test_before_hook_sees_patched_and_validated_arguments() -> None:
    """钩子拿到的是修补并校验之后的参数，原始调用块保持模型写的样子。"""
    seen: list[tuple[dict[str, JsonValue], dict[str, JsonValue]]] = []

    def prepare(arguments: dict[str, JsonValue]) -> dict[str, JsonValue]:
        return {"path": arguments["file"]} if "file" in arguments else arguments

    def before(context: BeforeToolCallContext, signal: CancelToken | None) -> None:
        seen.append((dict(context.args), dict(context.tool_call.arguments)))

    harness = Harness.build(
        responses=[
            faux_message(
                [faux_tool_call("read", {"file": "a.txt"}, id="call_1")], stop_reason="toolUse"
            ),
            faux_message("ok"),
        ],
        tools=[make_tool(returns("body"), prepare=prepare)],
    )
    await harness.run([user("hi")], before_tool_call=before)

    assert seen == [({"path": "a.txt"}, {"file": "a.txt"})]


async def test_before_hook_can_terminate_the_batch() -> None:
    """被拦截的结果也能要求早停：单个调用时整批都"终止"，于是不再请求模型。"""
    harness = Harness.build(
        responses=[calls_tools(("read", "a.txt")), faux_message("不应该被请求")],
        tools=[make_tool(returns("never"))],
    )
    messages, events = await harness.run(
        [user("hi")],
        before_tool_call=lambda context, signal: BeforeToolCallResult(
            block=True, reason="done already", terminate=True
        ),
    )

    assert kind_counts(events).get("turn_start") == 1
    assert roles(messages) == ["user", "assistant", "toolResult"]
    assert harness.faux.state.call_count == 1


# ---------------------------------------------------------------------- 后置钩子


async def test_after_hook_overrides_fields() -> None:
    usage = Usage(input=7, output=3)

    def after(context: AfterToolCallContext, signal: CancelToken | None) -> AfterToolCallResult:
        assert context.is_error is False
        return AfterToolCallResult(
            content=[TextContent(text="rewritten")],
            details={"by": "hook"},
            is_error=True,
            usage=usage,
            terminate=True,
        )

    harness = Harness.build(
        responses=[calls_tools(("read", "a.txt")), faux_message("ok")],
        tools=[make_tool(returns("original", details={"lines": 1}))],
    )
    messages, events = await harness.run([user("hi")], after_tool_call=after)

    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert text_of_result(result) == "rewritten"
    assert result.details == {"by": "hook"}
    assert result.is_error is True
    assert result.usage == usage

    assert end_events(events)[0].result.terminate is True
    # terminate 生效：只有一个回合。
    assert harness.faux.state.call_count == 1


async def test_after_hook_keeps_omitted_fields() -> None:
    def after(context: AfterToolCallContext, signal: CancelToken | None) -> AfterToolCallResult:
        return AfterToolCallResult(details={"checked": True})

    harness = Harness.build(
        responses=[calls_tools(("read", "a.txt")), faux_message("ok")],
        tools=[make_tool(returns("original", usage=Usage(input=1)))],
    )
    messages, _ = await harness.run([user("hi")], after_tool_call=after)

    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert text_of_result(result) == "original"
    assert result.details == {"checked": True}
    assert result.is_error is False
    assert result.usage is not None and result.usage.input == 1


async def test_after_hook_drops_structured_content_when_content_changes() -> None:
    """覆盖了 content 却没给 structured_content：旧的结构化结果必须丢弃。"""
    harness = Harness.build(
        responses=[calls_tools(("read", "a.txt")), faux_message("ok")],
        tools=[make_tool(returns("original", structured_content={"kept": True}))],
    )

    def only_content(
        context: AfterToolCallContext, signal: CancelToken | None
    ) -> AfterToolCallResult:
        return AfterToolCallResult(content=[TextContent(text="new")])

    _, events = await harness.run([user("hi")], after_tool_call=only_content)
    assert end_events(events)[0].result.structured_content is None


async def test_after_hook_keeps_structured_content_when_both_are_given() -> None:
    harness = Harness.build(
        responses=[calls_tools(("read", "a.txt")), faux_message("ok")],
        tools=[make_tool(returns("original", structured_content={"kept": True}))],
    )

    def both(context: AfterToolCallContext, signal: CancelToken | None) -> AfterToolCallResult:
        return AfterToolCallResult(
            content=[TextContent(text="new")], structured_content={"kept": False}
        )

    _, events = await harness.run([user("hi")], after_tool_call=both)
    assert end_events(events)[0].result.structured_content == {"kept": False}


async def test_after_hook_exception_replaces_the_whole_result() -> None:
    def after(context: AfterToolCallContext, signal: CancelToken | None) -> AfterToolCallResult:
        raise RuntimeError("hook exploded")

    harness = Harness.build(
        responses=[calls_tools(("read", "a.txt")), faux_message("ok")],
        tools=[make_tool(returns("original", details={"lines": 9}))],
    )
    messages, _ = await harness.run([user("hi")], after_tool_call=after)

    result = messages[2]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert text_of_result(result) == "hook exploded"
    # 不留半覆盖的字段：details 换成错误结果的空对象。
    assert result.details == {}


# ------------------------------------------------------------------------ 早停


async def test_terminate_requires_every_result_in_the_batch() -> None:
    """一个 true 一个 false：继续下一回合。"""

    def tool(name: str, terminate: bool) -> AgentTool:
        return make_tool(returns(name, terminate=terminate), name=name)

    harness = Harness.build(
        responses=[calls_tools(("a", "1"), ("b", "2")), faux_message("继续")],
        tools=[tool("a", True), tool("b", False)],
    )
    messages, _ = await harness.run([user("hi")])

    assert harness.faux.state.call_count == 2
    assert roles(messages)[-1] == "assistant"


async def test_all_results_terminate_stops_before_the_next_request() -> None:
    def tool(name: str) -> AgentTool:
        return make_tool(returns(name, terminate=True), name=name)

    harness = Harness.build(
        responses=[calls_tools(("a", "1"), ("b", "2")), faux_message("不应该被请求")],
        tools=[tool("a"), tool("b")],
    )
    messages, events = await harness.run([user("hi")])

    assert harness.faux.state.call_count == 1
    assert kind_counts(events).get("turn_start") == 1
    assert roles(messages) == ["user", "assistant", "toolResult", "toolResult"]


async def test_mixed_immediate_and_executed_results_can_terminate_the_batch() -> None:
    """被拦截的调用与执行的调用一起参与"整批都为真"的判定。"""

    def before(context: BeforeToolCallContext, signal: CancelToken | None) -> BeforeToolCallResult:
        if context.tool_call.name == "blocked":
            return BeforeToolCallResult(block=True, reason="no", terminate=True)
        return BeforeToolCallResult()

    harness = Harness.build(
        responses=[calls_tools(("blocked", "1"), ("allowed", "2")), faux_message("不应该被请求")],
        tools=[
            make_tool(returns("never"), name="blocked"),
            make_tool(returns("ok", terminate=True), name="allowed"),
        ],
    )
    messages, _ = await harness.run([user("hi")], before_tool_call=before)

    assert harness.faux.state.call_count == 1
    assert roles(messages) == ["user", "assistant", "toolResult", "toolResult"]


# ------------------------------------------------------------------------ 取消


async def test_cancelled_batch_still_produces_a_result_for_every_call() -> None:
    """第一个工具取消了批次：后面的调用不再启动，但**仍然**各得一条 aborted 结果。

    上游在取消时直接跳出批次循环，剩下的调用既没有结果消息也没有结束事件，转录里留下
    悬空的 toolCall（PARITY P-25）。这里让每个调用都有结果，下一回合的请求才成立。
    """
    token = CancelToken()
    executed: list[str] = []

    async def cancelling(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(tool_call_id)
        token.cancel("user pressed ctrl+c")
        return AgentToolResult(content=[TextContent(text="stopped early")])

    async def later(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(tool_call_id)
        return AgentToolResult(content=[TextContent(text="不该跑到这里")])

    harness = Harness.build(
        responses=[calls_tools(("a", "1"), ("b", "2")), faux_message("ok")],
        tools=[make_tool(cancelling, name="a"), make_tool(later, name="b")],
    )
    messages, _ = await harness.run([user("hi")], signal=token, tool_execution="sequential")

    assert executed == ["call_1"]
    assert result_ids(messages) == ["call_1", "call_2"]
    assert result_texts(messages) == ["stopped early", "Operation aborted"]


async def test_cancellation_between_preflight_and_execution_aborts_the_batch() -> None:
    """预检通过、轮到自己执行时已被取消：不启动副作用，仍给一条结果。"""
    token = CancelToken()
    executed: list[str] = []
    hooked: list[str] = []

    def before(context: BeforeToolCallContext, signal: CancelToken | None) -> None:
        hooked.append(context.tool_call.id)
        if len(hooked) == 2:
            # 第二个调用在预检里取消了整批；第一个调用还没开始执行。
            token.cancel("policy changed mid-batch")

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(tool_call_id)
        return AgentToolResult()

    harness = Harness.build(
        responses=[calls_tools(("a", "1"), ("b", "2")), faux_message("ok")],
        tools=[make_tool(execute, name="a"), make_tool(execute, name="b")],
    )
    messages, _ = await harness.run([user("hi")], signal=token, before_tool_call=before)

    assert hooked == ["call_1", "call_2"]
    assert executed == []
    assert result_texts(messages) == ["Operation aborted", "Operation aborted"]


async def test_cancel_from_the_first_hook_aborts_the_remaining_calls() -> None:
    """钩子在第一次预检里取消整批：后面的调用连钩子都不跑，但都拿到 aborted 结果。

    这条路径是"批次还没开始就被取消"的真实形态：令牌在这批调用之前还有效（否则请求
    本身就会 aborted），是钩子里的策略检查决定不做了。
    """
    token = CancelToken()
    executed: list[str] = []
    hooked: list[str] = []

    def before(context: BeforeToolCallContext, signal: CancelToken | None) -> None:
        hooked.append(context.tool_call.id)
        token.cancel("policy changed")

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(tool_call_id)
        return AgentToolResult()

    harness = Harness.build(
        responses=[calls_tools(("a", "1"), ("b", "2")), faux_message("ok")],
        tools=[make_tool(execute, name="a"), make_tool(execute, name="b")],
    )
    messages, _ = await harness.run([user("hi")], signal=token, before_tool_call=before)

    assert hooked == ["call_1"]
    assert executed == []
    assert result_texts(messages) == ["Operation aborted", "Operation aborted"]


# -------------------------------------------------------------------- 单独调用


async def test_run_tool_call_applies_hooks_without_emitting_events() -> None:
    """工具内部再调用别的工具时走同一段逻辑，权限钩子不会漏。"""
    seen: list[str] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        seen.append(tool_call_id)
        return AgentToolResult(content=[TextContent(text="ran")])

    def before(context: BeforeToolCallContext, signal: CancelToken | None) -> BeforeToolCallResult:
        return BeforeToolCallResult(block=True, reason="nested calls disabled")

    harness = Harness.build(tools=[make_tool(execute)])
    outcome = await run_tool_call(
        ToolCall(id="call_9", name="read", arguments={"path": "a.txt"}),
        tools=harness.context.tools,
        assistant_message=faux_message("请调用 read"),
        context=harness.context,
        clock=harness.clock,
        before_tool_call=before,
    )

    assert seen == []
    assert outcome.is_error is True
    assert outcome.result.content == [TextContent(text="nested calls disabled")]
