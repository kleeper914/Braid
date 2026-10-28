"""S08 契约测试（一）：队列的注入时机与 ``finish_turn`` 的决策。

这一组测试全部落在**循环层**，不经过 ``Agent``。原因很简单：注入时机是循环的规则，
``Agent`` 只是把队列接上去。在循环层断言，失败时能直接看出是哪一次轮询错了；经过
``Agent`` 断言，同样的失败会表现成"第二个回合的内容不对"，排查要多绕一层。

断言的四条规则：

1. **steering 在回合边界注入**：工具批次执行完、下一次请求之前。用户在模型干活时插入的
   指令，模型在下一回合就能看到，且不会打断正在跑的批。
2. **follow-up 只在要停下时注入**：有工具结果能引出下一回合时不注入。这是它与 steering
   的唯一行为差别，也是"等它干完"与"打断它"的分界线。
3. **``finish_turn`` 的 ``end`` 早于队列轮询**：它结束的是这次 run，队列里的消息留到下次。
4. **``continue`` 只保证"再请求一次"**：工具结果、steering、follow-up 已经能引出请求时不
   额外请求。

请求次数由 Faux Provider 的脚本条数与"被消费到第几条"共同固定：多请求一次就会拿到
"没有更多脚本"的错误消息，测试会立刻变红。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from pi_agent import (
    AgentContext,
    AgentEvent,
    AgentLoopConfig,
    AgentMessage,
    AgentTool,
    AgentToolResult,
    AgentTurnContext,
    MessageUpdateEvent,
    PendingMessageQueue,
    TurnAction,
    agent_loop,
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
    ToolResultMessage,
    TranscriptContext,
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


# ------------------------------------------------------------------------ 装配


def llm_messages(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def user(text: str) -> UserMessage:
    return UserMessage(timestamp=T0, content=text)


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(block.text for block in content if isinstance(block, TextContent))


def tool_call_message(name: str = "read") -> AssistantMessage:
    return faux_message(
        [faux_tool_call(name, {"path": "a.txt"}, id="call_1")],
        stop_reason="toolUse",
    )


@dataclass(slots=True)
class Harness:
    """记录"每一次请求里模型看到了什么"，并让工具执行时能往队列里塞消息。"""

    clock: FakeClock
    faux: FauxProvider
    models: Models
    context: AgentContext
    requests: list[list[str]] = field(default_factory=list[list[str]])

    @classmethod
    def build(cls, *, tools: list[AgentTool] | None = None) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(chunk_size=CHUNK, clock=clock)
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        return cls(
            clock=clock,
            faux=faux,
            models=models,
            context=AgentContext(
                messages=[
                    SystemMessage(
                        timestamp=T0,
                        content="回答简短。",
                        tools_added=tool_declarations(tools) if tools else None,
                    )
                ],
                tools=tools or [],
            ),
        )

    def respond(self, *responses: AssistantMessage) -> None:
        """装上脚本响应；每次请求记录一份"模型看到的消息文本"。"""

        def scripted(response: AssistantMessage) -> Callable[..., AssistantMessage]:
            def factory(
                context: TranscriptContext, options: object, state: object, model: object
            ) -> AssistantMessage:
                self.requests.append([text_of(message) for message in context.messages])
                return response

            return factory

        self.faux.set_responses([scripted(response) for response in responses])

    async def run(
        self,
        *prompts: UserMessage,
        steering: PendingMessageQueue | None = None,
        follow_up: PendingMessageQueue | None = None,
        **overrides: object,
    ) -> tuple[list[AgentMessage], list[AgentEvent]]:
        settings: dict[str, object] = {
            "model": self.faux.get_model(),
            "convert_to_llm": llm_messages,
            "clock": self.clock,
        }
        if steering is not None:
            settings["get_steering_messages"] = steering.drain
        if follow_up is not None:
            settings["get_follow_up_messages"] = follow_up.drain
        settings.update(overrides)

        events: list[AgentEvent] = []
        stream = agent_loop(
            list(prompts),
            self.context,
            AgentLoopConfig(**settings),  # type: ignore[arg-type]
            stream_fn=self.models.stream,
        )
        async with asyncio.timeout(5):
            async for event in stream:
                events.append(event)
        return await stream.result(), events


def make_tool(on_execute: Callable[[], None]) -> AgentTool:
    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: object,
        on_update: object,
    ) -> AgentToolResult:
        on_execute()
        return AgentToolResult(content=[TextContent(text="ok")])

    return AgentTool(
        name="read",
        label="Read",
        description="read",
        parameters=PATH_SCHEMA,
        execute=execute,
    )


def visible(events: list[AgentEvent]) -> list[AgentEvent]:
    return [event for event in events if not isinstance(event, MessageUpdateEvent)]


def kinds(events: list[AgentEvent]) -> list[str]:
    return [event.type for event in visible(events)]


def roles(messages: list[object]) -> list[str]:
    return [message.role for message in messages]  # type: ignore[attr-defined]


# ------------------------------------------------------- 1. steering 的注入点


async def test_steering_is_injected_after_the_tool_batch_and_before_the_next_request() -> None:
    """用户在工具执行期间插话：这条消息排在工具结果之后、下一次请求之前。"""
    queue = PendingMessageQueue()
    harness = Harness.build(tools=[make_tool(lambda: queue.enqueue(user("改读 b.txt")))])
    harness.respond(tool_call_message(), faux_message("done"))

    messages, events = await harness.run(user("读 a.txt"), steering=queue)

    assert len(harness.requests) == 2
    assert harness.requests[0][-1] == "读 a.txt"
    # 第二次请求：工具结果之后多了一条 steer 消息，且它在最后。
    assert harness.requests[1][-1] == "改读 b.txt"
    assert roles(messages) == ["user", "assistant", "toolResult", "user", "assistant"]
    assert kinds(events).count("turn_start") == 2
    assert not queue.has_items()


async def test_steering_queued_before_the_run_is_injected_before_the_first_request() -> None:
    """用户先排队再 prompt：这条消息跟着第一条用户消息一起进第一个请求。"""
    queue = PendingMessageQueue()
    queue.enqueue(user("顺便说一下，用中文回答"))
    harness = Harness.build()
    harness.respond(faux_message("好"))

    await harness.run(user("介绍一下自己"), steering=queue)

    assert len(harness.requests) == 1
    assert harness.requests[0][-2:] == ["介绍一下自己", "顺便说一下，用中文回答"]


# ------------------------------------------------------ 2. follow-up 的注入点


async def test_follow_up_waits_until_the_agent_would_stop() -> None:
    """工具结果已经能引出下一回合，follow-up 不抢在它前面注入。"""
    follow_up = PendingMessageQueue()
    harness = Harness.build(tools=[make_tool(lambda: follow_up.enqueue(user("再补一句")))])
    harness.respond(tool_call_message(), faux_message("tool done"), faux_message("followed up"))

    messages, _events = await harness.run(user("读 a.txt"), follow_up=follow_up)

    assert len(harness.requests) == 3
    # 第二回合（由工具结果引出）没有 follow-up；第三回合才有。
    assert "再补一句" not in harness.requests[1]
    assert harness.requests[2][-1] == "再补一句"
    assert roles(messages) == [
        "user",
        "assistant",
        "toolResult",
        "assistant",
        "user",
        "assistant",
    ]


async def test_follow_up_queued_from_the_start_waits_for_the_natural_stop() -> None:
    """没有工具时，follow-up 在第一个回合自然停下后才生效。"""
    follow_up = PendingMessageQueue()
    follow_up.enqueue(user("再说一句"))
    harness = Harness.build()
    harness.respond(faux_message("好"), faux_message("补上了"))

    messages, _events = await harness.run(user("开始"), follow_up=follow_up)

    assert len(harness.requests) == 2
    assert "再说一句" not in harness.requests[0]
    assert harness.requests[1][-1] == "再说一句"
    assert roles(messages) == ["user", "assistant", "user", "assistant"]


# ------------------------------------------------------------- 3. 队列模式


async def test_one_at_a_time_injects_one_message_per_turn() -> None:
    queue = PendingMessageQueue(mode="one-at-a-time")
    queue.enqueue(user("第一条"))
    queue.enqueue(user("第二条"))
    harness = Harness.build()
    harness.respond(faux_message("一"), faux_message("二"))

    await harness.run(user("开始"), steering=queue)

    assert len(harness.requests) == 2
    assert harness.requests[0][-1] == "第一条"
    assert "第二条" not in harness.requests[0]
    assert harness.requests[1][-1] == "第二条"
    assert not queue.has_items()


async def test_all_mode_injects_the_whole_queue_at_once() -> None:
    queue = PendingMessageQueue(mode="all")
    queue.enqueue(user("第一条"))
    queue.enqueue(user("第二条"))
    harness = Harness.build()
    harness.respond(faux_message("都看到了"))

    await harness.run(user("开始"), steering=queue)

    assert len(harness.requests) == 1
    assert harness.requests[0][-2:] == ["第一条", "第二条"]


# --------------------------------------------------------- 4. finish_turn 决策


async def test_finish_turn_end_stops_before_polling_the_queues() -> None:
    """``end`` 是硬出口：队列里的消息留到下一次 run，不再注入。"""
    queue = PendingMessageQueue()
    decided: list[AgentTurnContext] = []

    def finish_turn(turn: AgentTurnContext, signal: object) -> TurnAction:
        decided.append(turn)
        return "end"

    harness = Harness.build(tools=[make_tool(lambda: queue.enqueue(user("别跑下一回合")))])
    harness.respond(tool_call_message())

    messages, events = await harness.run(user("读 a.txt"), steering=queue, finish_turn=finish_turn)

    assert len(harness.requests) == 1
    assert kinds(events)[-1] == "agent_end"
    assert kinds(events).count("turn_start") == 1
    assert roles(messages) == ["user", "assistant", "toolResult"]
    assert queue.has_items(), "end 之后不应再轮询 steering"
    assert decided[0].tool_results[0].role == "toolResult"


async def test_finish_turn_continue_forces_one_more_request_without_new_messages() -> None:
    """``continue`` 在没有新消息可用时自己兑现一次"空回合"请求。"""
    calls: list[int] = []

    def finish_turn(turn: AgentTurnContext, signal: object) -> TurnAction | None:
        calls.append(len(calls))
        return "continue" if len(calls) == 1 else None

    harness = Harness.build()
    harness.respond(faux_message("第一次"), faux_message("第二次"))

    messages, events = await harness.run(user("开始"), finish_turn=finish_turn)

    assert len(harness.requests) == 2
    # 空回合只多了一条助手消息（第一回合的回答），没有任何新的用户输入。
    assert harness.requests[1] == [*harness.requests[0], "第一次"]
    assert roles(messages) == ["user", "assistant", "assistant"]
    assert kinds(events).count("turn_start") == 2


async def test_finish_turn_is_called_for_failed_turns_and_the_run_still_ends() -> None:
    seen: list[str] = []

    def finish_turn(turn: AgentTurnContext, signal: object) -> TurnAction:
        seen.append(turn.message.stop_reason)
        return "continue"  # 失败回合的决策被忽略

    harness = Harness.build()
    harness.respond(faux_message("boom", stop_reason="error", error_message="provider down"))

    messages, events = await harness.run(user("开始"), finish_turn=finish_turn)

    assert len(harness.requests) == 1
    assert seen == ["error"]
    assert kinds(events)[-2:] == ["turn_end", "agent_end"]
    last = messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.stop_reason == "error"
    assert last.error_message == "provider down"
