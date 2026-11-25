"""循环护栏：让"停不下来"变成一个有上界、有诊断的状态。

四组断言，每组对应一道闸门或多道闸门之间的一条关系：

1. **回合上限**：请求次数精确等于上限，最后一条消息是 ``error`` 且写明上限，事件流里
   有 ``loop_guard_triggered(guard="max_turns")``。断言"精确等于"而不是"不超过"：
   多一次就是多花一次钱。
2. **请求预算**：与回合上限分开计数。把回合上限放得很宽、预算设成 1，事件必须是
   ``request_budget``——两条闸门如果共用一个计数器，这条用例会拿到 ``max_turns``。
3. **重复调用**：第 3 次相同调用不执行，结果里带上前两次的摘要；参数变了、用户插话
   都会重新计数。
4. **真的会停**：脚本无限产出同一个工具调用（工厂式响应，不是有限脚本），整次 run
   必须在有限时间内结束。

全部离线：Faux Provider + 注入时钟，不发任何网络请求。
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence

import pytest

from braid_agent import (
    Agent,
    AgentContext,
    AgentEvent,
    AgentLoopConfig,
    AgentTool,
    AgentToolResult,
    LoopGuardTriggeredEvent,
    MessageEndEvent,
    MessageStartEvent,
    ToolExecutionEndEvent,
    TurnEndEvent,
    agent_loop,
    tool_declarations,
)
from braid_ai import (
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


def calls_tool(
    name: str, arguments: dict[str, JsonValue], *, id: str = "call_1"
) -> AssistantMessage:
    return faux_message([faux_tool_call(name, arguments, id=id)], stop_reason="toolUse")


type Execute = Callable[[str, dict[str, JsonValue], object, object], Awaitable[AgentToolResult]]


def make_tool(execute: Execute, *, name: str = "read") -> AgentTool:
    return AgentTool(
        name=name,
        label=name.title(),
        description=f"{name} tool",
        parameters=READ_SCHEMA,
        execute=execute,  # type: ignore[arg-type]
    )


def echoing_tool(seen: list[dict[str, JsonValue]] | None = None) -> AgentTool:
    """每次都返回同一段文本，并记录它被真正执行了几次。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        if seen is not None:
            seen.append(args)
        return AgentToolResult(content=[TextContent(text=f"内容 {args}")])

    return make_tool(execute)


class Harness:
    def __init__(
        self,
        *,
        responses: Sequence[object] = (),
        tools: Sequence[AgentTool] = (),
        messages: Sequence[Message] = (),
    ) -> None:
        self.clock = FakeClock(now=T0, monotonic=0)
        self.faux = FauxProvider(chunk_size=CHUNK, clock=self.clock)
        self.faux.set_responses(list(responses))  # type: ignore[arg-type]
        self.models = Models(auth=EnvAuthResolver({}))
        self.models.set_provider(self.faux)
        prelude = (
            [SystemMessage(timestamp=T0, content="", tools_added=tool_declarations(tools))]
            if tools
            else []
        )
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

    def guard_events(self) -> list[LoopGuardTriggeredEvent]:
        return [event for event in self.events if isinstance(event, LoopGuardTriggeredEvent)]

    def types(self) -> list[str]:
        return [event.type for event in self.events if event.type != "message_update"]


def text_of(message: object) -> str:
    assert isinstance(message, AssistantMessage)
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def text_of_result(message: object) -> str:
    assert isinstance(message, ToolResultMessage)
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def repeated_responses(count: int, *, path: str = "README.md") -> list[object]:
    """``count`` 步完全相同的工具调用，每步换一个 id（id 不参与"是否相同"的判定）。"""
    return [calls_tool("read", {"path": path}, id=f"call_{index}") for index in range(count)]


# -------------------------------------------------------------------- 回合上限


async def test_turn_limit_stops_before_the_extra_request() -> None:
    harness = Harness(responses=repeated_responses(10), tools=[echoing_tool()])

    messages = await harness.run([user("一直读同一个文件")], max_turns=2)

    assert harness.faux.state.call_count == 2, "多请求一次就是多花一次钱"
    final = messages[-1]
    assert isinstance(final, AssistantMessage)
    assert final.stop_reason == "error"
    assert "Turn limit reached" in (final.error_message or "")
    assert "used 2 of 2 allowed turns" in (final.error_message or "")
    # 正文不能为空：空正文的失败消息会在下一次请求的转换里被整条丢弃。
    assert "".join(block.text for block in final.content) == (f"[error] {final.error_message}")

    guards = harness.guard_events()
    assert len(guards) == 1
    assert guards[0].guard == "max_turns"
    assert guards[0].limit == 2
    assert guards[0].used == 2

    types = harness.types()
    assert types[-1] == "agent_end"
    assert "loop_guard_triggered" in types
    # 护栏事件必须排在它解释的那次请求之前、上一次 turn_end 之后。
    guard_index = types.index("loop_guard_triggered")
    assert types[guard_index - 1] == "turn_start"
    assert types[-4:] == ["message_start", "message_end", "turn_end", "agent_end"]


async def test_turn_limit_of_one_allows_exactly_one_request() -> None:
    """上界是 1 时第一次请求必须被放行：护栏拦的是"下一次"，不是"这一次"。"""
    harness = Harness(responses=[faux_message("直接回答")], tools=[echoing_tool()])

    messages = await harness.run([user("hello")], max_turns=1)

    assert harness.faux.state.call_count == 1
    assert harness.guard_events() == []
    assert text_of(messages[-1]) == "直接回答"


# -------------------------------------------------------------------- 请求预算


async def test_request_budget_is_a_separate_counter() -> None:
    harness = Harness(responses=repeated_responses(10), tools=[echoing_tool()])

    await harness.run([user("一直读同一个文件")], max_turns=1000, max_requests_per_run=1)

    assert harness.faux.state.call_count == 1
    guards = harness.guard_events()
    assert len(guards) == 1
    assert guards[0].guard == "request_budget"
    assert guards[0].limit == 1
    assert guards[0].used == 1


# -------------------------------------------------------------------- 重复调用


async def test_third_identical_call_is_blocked_with_the_earlier_results() -> None:
    executed: list[dict[str, JsonValue]] = []
    harness = Harness(
        responses=[*repeated_responses(3), faux_message("不读了")],
        tools=[echoing_tool(executed)],
    )

    messages = await harness.run([user("一直读同一个文件")])

    assert len(executed) == 2, "第 3 次相同调用不该真的执行"

    blocked = messages[6]
    assert isinstance(blocked, ToolResultMessage)
    assert blocked.is_error is True
    text = text_of_result(blocked)
    assert "requested 3 times in a row" in text
    assert "Previous attempts:" in text
    assert text.count("ok:") == 2, "摘要里要有前两次的结果"
    assert text.index("ok:") > text.index("Previous attempts:")

    guards = harness.guard_events()
    assert len(guards) == 1
    assert guards[0].guard == "repeated_tool_call"
    assert guards[0].repeats == 3
    assert guards[0].tool_name == "read"

    # 被拦的调用仍然走完 start / end，模型才不会以为它还在排队。
    types = harness.types()
    guard_index = types.index("loop_guard_triggered")
    assert types[guard_index - 1] == "tool_execution_start"
    assert types[guard_index + 1] == "tool_execution_end"
    assert text_of(messages[-1]) == "不读了"


async def test_different_arguments_reset_the_streak() -> None:
    executed: list[dict[str, JsonValue]] = []
    responses: list[object] = [
        calls_tool("read", {"path": "a.txt"}, id="call_1"),
        calls_tool("read", {"path": "b.txt"}, id="call_2"),
        calls_tool("read", {"path": "a.txt"}, id="call_3"),
        calls_tool("read", {"path": "b.txt"}, id="call_4"),
        faux_message("看完了"),
    ]
    harness = Harness(responses=responses, tools=[echoing_tool(executed)])

    await harness.run([user("换着读")])

    assert harness.guard_events() == []
    assert [args["path"] for args in executed] == ["a.txt", "b.txt", "a.txt", "b.txt"]


async def test_argument_key_order_does_not_make_a_new_call() -> None:
    """键序不同不算变化：模型换个顺序重发，仍然是同一个调用。"""
    executed: list[dict[str, JsonValue]] = []
    responses: list[object] = [
        calls_tool("read", {"path": "a.txt"}, id="call_1"),
        calls_tool("read", {"path": "a.txt"}, id="call_2"),
        calls_tool("read", {"path": "a.txt"}, id="call_3"),
        faux_message("停"),
    ]
    harness = Harness(responses=responses, tools=[echoing_tool(executed)])

    await harness.run([user("一直读")])

    assert len(executed) == 2
    assert harness.guard_events()[0].repeats == 3


async def test_steering_resets_the_repeat_counter() -> None:
    """用户插话之后，同一个调用再发一次是有理由的（"再读一遍"）。

    脚本是 4 次相同调用，插话插在第 1 个回合之后：
    - 不重置：第 3 次就被拦，只有 2 次真的执行；
    - 重置：第 2 次重新从 1 数起，前 3 次都执行，第 4 次才被拦。
    所以"执行了 3 次"这条断言只有重置成立时才通过。
    """
    executed: list[dict[str, JsonValue]] = []
    polls: list[list[object]] = [[], [user("再读一遍，文件刚改过")]]

    async def poll() -> list[object]:
        return polls.pop(0) if polls else []

    harness = Harness(
        responses=[*repeated_responses(4), faux_message("好")],
        tools=[echoing_tool(executed)],
    )

    messages = await harness.run([user("读文件")], get_steering_messages=poll)

    assert len(executed) == 3
    guards = harness.guard_events()
    assert [event.repeats for event in guards] == [3]
    assert any(
        isinstance(message, UserMessage) and "再读一遍" in text_of_user(message)
        for message in messages
    )


def text_of_user(message: UserMessage) -> str:
    if isinstance(message.content, str):
        return message.content
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


async def test_repeat_guard_applies_in_sequential_mode() -> None:
    executed: list[dict[str, JsonValue]] = []
    harness = Harness(
        responses=[*repeated_responses(3), faux_message("停")],
        tools=[echoing_tool(executed)],
    )

    await harness.run([user("一直读")], tool_execution="sequential")

    assert len(executed) == 2
    assert harness.guard_events()[0].guard == "repeated_tool_call"


async def test_three_identical_calls_in_one_batch_are_caught() -> None:
    """一次消息里发三个一样的调用：第三个也拦，不必等到下一回合。"""
    executed: list[dict[str, JsonValue]] = []
    batch = faux_message(
        [
            faux_tool_call("read", {"path": "README.md"}, id="call_1"),
            faux_tool_call("read", {"path": "README.md"}, id="call_2"),
            faux_tool_call("read", {"path": "README.md"}, id="call_3"),
        ],
        stop_reason="toolUse",
    )
    harness = Harness(responses=[batch, faux_message("停")], tools=[echoing_tool(executed)])

    messages = await harness.run([user("读三次")])

    assert len(executed) == 2
    blocked = [message for message in messages if isinstance(message, ToolResultMessage)][-1]
    assert blocked.tool_call_id == "call_3"
    assert blocked.is_error is True
    assert harness.guard_events()[0].repeats == 3


# ---------------------------------------------------------------- 真的会停


async def test_infinite_tool_script_terminates() -> None:
    """工厂式响应：每次请求都产出同一个工具调用，脚本自己给自己续一步，没有尽头。"""
    calls: list[int] = []
    harness = Harness(tools=[echoing_tool()])

    def forever(context: object, options: object, state: object, model: object) -> AssistantMessage:
        del context, options, model
        calls.append(1)
        # 每次被取走一步就补一步：脚本队列永远不空，等同于"模型永远在调同一个工具"。
        harness.faux.append_responses([forever])
        return calls_tool("read", {"path": "README.md"}, id=f"call_{len(calls)}")

    harness.faux.set_responses([forever])

    async with asyncio.timeout(5):
        messages = await harness.run([user("读不完")], max_turns=6)

    assert len(calls) == 6
    guards = harness.guard_events()
    # 第 3 次起每次都拦，共 4 次（回合 3、4、5、6），第 7 个回合被上限挡下。
    assert [event.guard for event in guards] == [
        "repeated_tool_call",
        "repeated_tool_call",
        "repeated_tool_call",
        "repeated_tool_call",
        "max_turns",
    ]
    assert isinstance(messages[-1], AssistantMessage)
    assert "Turn limit reached" in (messages[-1].error_message or "")


# -------------------------------------------------------------------- 配置面


def test_default_limits_match_the_documented_numbers() -> None:
    config = AgentLoopConfig(model=FauxProvider().get_model(), convert_to_llm=llm_messages)
    assert config.max_turns == 200
    assert config.max_requests_per_run == 200
    assert config.max_repeated_tool_calls == 3


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"max_turns": 0}, "max_turns 必须是正整数或 None"),
        ({"max_requests_per_run": -1}, "max_requests_per_run 必须是正整数或 None"),
        ({"max_repeated_tool_calls": 1}, "max_repeated_tool_calls 必须 >= 2"),
    ],
)
def test_invalid_limits_fail_fast(overrides: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        AgentLoopConfig(
            model=FauxProvider().get_model(),
            convert_to_llm=llm_messages,
            **overrides,  # type: ignore[arg-type]
        )


def test_none_disables_a_limit() -> None:
    """``None`` 是"调用方自己负责"，不是"用默认值"：两者混淆会让关闭失效。"""
    config = AgentLoopConfig(
        model=FauxProvider().get_model(),
        convert_to_llm=llm_messages,
        max_turns=None,
        max_requests_per_run=None,
    )
    assert config.max_turns is None


def test_agent_rejects_bad_limits_at_construction() -> None:
    """``Agent`` 在构造时就校验：写错的值不该等到第一次 prompt 才炸。"""
    faux = FauxProvider()
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)

    with pytest.raises(ValueError, match="max_turns 必须是正整数或 None"):
        Agent(stream_fn=models.stream, model=faux.get_model(), max_turns=0)


# -------------------------------------------------------------------- 事件形状


async def test_guard_event_fields_are_snapshotted() -> None:
    """事件在交付前深拷贝：订阅者改它不影响循环自己的判断。"""
    harness = Harness(responses=repeated_responses(10), tools=[echoing_tool()])
    await harness.run([user("读")], max_turns=1)

    guard = harness.guard_events()[0]
    assert guard.limit == 1
    assert guard.tool_name is None
    assert guard.repeats is None


async def test_blocked_call_keeps_the_transcript_consistent() -> None:
    """每个 toolCall 都必须有一条结果：被拦的那次也不例外。"""
    harness = Harness(
        responses=[*repeated_responses(3), faux_message("好")],
        tools=[echoing_tool()],
    )
    messages = await harness.run([user("读")])

    assistant_calls: list[ToolCall] = []
    for message in messages:
        if isinstance(message, AssistantMessage):
            assistant_calls.extend(
                block for block in message.content if isinstance(block, ToolCall)
            )
    results = [message for message in messages if isinstance(message, ToolResultMessage)]
    assert [call.id for call in assistant_calls] == [result.tool_call_id for result in results]


async def test_guard_failure_is_the_last_message_in_the_transcript() -> None:
    """失败消息既进转录也进 ``agent_end.messages``：恢复会话时能看见"为什么停"。"""
    harness = Harness(responses=repeated_responses(10), tools=[echoing_tool()])
    messages = await harness.run([user("读")], max_turns=2)

    ends = [event for event in harness.events if isinstance(event, TurnEndEvent)]
    assert isinstance(ends[-1].message, AssistantMessage)
    assert ends[-1].message.stop_reason == "error"

    last_start = [event for event in harness.events if isinstance(event, MessageStartEvent)][-1]
    last_end = [event for event in harness.events if isinstance(event, MessageEndEvent)][-1]
    assert last_start.message == last_end.message
    assert last_start.message == messages[-1]

    # 被拦下的是回合，不是工具：这两次调用确实执行完了。
    execution_ends = [event for event in harness.events if isinstance(event, ToolExecutionEndEvent)]
    assert len(execution_ends) == 2
    assert all(event.is_error is False for event in execution_ends)
