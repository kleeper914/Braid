"""S08 离线演示：有状态 Agent 的订阅、steering、follow-up 与取消。

    uv run python examples/s08_steering.py

不联网、不需要 API Key：模型用 Faux Provider（脚本化响应），工具是本地假工具。
演示四件事：

1. **steering 在回合边界注入**：工具执行期间插话，这条消息排在工具结果之后、下一次请求
   之前。打印每次请求的上下文，能直接看到模型第几回合读到了哪句话。
2. **follow-up 只在将要停下时注入**：同样在工具执行期间排队，它不会进入"工具结果引出"
   的下一回合，而要等到没有工具调用时。
3. **订阅者是 run 的一部分**：``agent_end`` 的监听器还在跑的时候，``is_streaming`` 仍是
   ``True``，``wait_for_idle`` 也要等它。
4. **取消是数据**：``abort()`` 之后转录里是一条 ``stop_reason="aborted"`` 的助手消息，
   Agent 自己回到空闲。
"""

from __future__ import annotations

import asyncio
import copy
import json
import time

from pi_agent import (
    Agent,
    AgentEndEvent,
    AgentEvent,
    AgentStartEvent,
    AgentTool,
    AgentToolResult,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from pi_ai import (
    AssistantMessage,
    AssistantMessageEvent,
    AssistantMessageEventStream,
    EnvAuthResolver,
    ErrorEvent,
    FauxProvider,
    JsonValue,
    Message,
    Model,
    Models,
    SimpleStreamOptions,
    StartEvent,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ToolResultMessage,
    TranscriptContext,
    UserMessage,
    faux_message,
    faux_tool_call,
)

T0 = 1_760_000_000_000

PATH_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}

_background: set[asyncio.Task[None]] = set()


class DemoClock:
    """墙上时间固定、单调时间真实。理由与 S07 示例相同。"""

    __slots__ = ("_now", "_origin")

    def __init__(self, now: int) -> None:
        self._now = now
        self._origin = time.monotonic()

    def now_ms(self) -> int:
        return self._now

    def monotonic_ms(self) -> int:
        return int((time.monotonic() - self._origin) * 1000)


def to_llm(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


def text_of(message: object) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(block.text for block in content if isinstance(block, TextContent))


def section(title: str) -> None:
    print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


class EventPrinter:
    """把 Agent 事件打印成短行；助手文本边流边写。"""

    def __init__(self) -> None:
        self._streaming = False

    def __call__(self, event: AgentEvent, signal: object) -> None:
        match event:
            case AgentStartEvent() | AgentEndEvent() | TurnStartEvent() | TurnEndEvent():
                print(f"[{event.type}]")
            case MessageStartEvent():
                print(f"[message_start] {event.message.role}")
            case MessageEndEvent():
                self._finish_line()
            case MessageUpdateEvent():
                self._print_update(event.assistant_message_event)
            case ToolExecutionStartEvent():
                args = json.dumps(event.args, ensure_ascii=False)
                print(f"[tool_start]    {event.tool_name} {args}")
            case ToolExecutionEndEvent():
                print(f"[tool_end]      {event.tool_name} -> {text_of(event.result)!r}")

    def _print_update(self, event: AssistantMessageEvent) -> None:
        match event:
            case TextStartEvent():
                print("  ", end="", flush=True)
                self._streaming = True
            case TextDeltaEvent():
                print(event.delta, end="", flush=True)
            case TextEndEvent():
                self._finish_line()

    def _finish_line(self) -> None:
        if self._streaming:
            print()
            self._streaming = False


def print_transcript(messages: list[object]) -> None:
    print("\n转录：")
    for index, message in enumerate(messages):
        role = getattr(message, "role", "?")
        if isinstance(message, AssistantMessage):
            calls = [block for block in message.content if hasattr(block, "name")]
            if calls:
                shown = ", ".join(
                    f"{call.name}({json.dumps(call.arguments, ensure_ascii=False)})"  # type: ignore[attr-defined]
                    for call in calls
                )
                print(f"  {index}. assistant {message.stop_reason:8} {shown}")
            else:
                print(f"  {index}. assistant {message.stop_reason:8} {text_of(message)}")
        else:
            print(f"  {index}. {role:9} {text_of(message)}")


def build_agent(
    *,
    responses: list[AssistantMessage],
    messages: list[Message] | None = None,
    tools: list[AgentTool] | None = None,
    stream_fn: object = None,
) -> tuple[Agent, list[list[str]], DemoClock, FauxProvider]:
    """装配一个 Agent，并记录"每次请求模型看到了哪些消息"。"""
    clock = DemoClock(T0)
    faux = FauxProvider(chunk_size=(6, 6), clock=clock)
    faux.set_responses(responses)
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)

    requests: list[list[str]] = []

    def recording_stream(model: Model, context: TranscriptContext, options: object) -> object:
        requests.append([text_of(message) for message in context.messages])
        if stream_fn is not None:
            return stream_fn(model, context, options)  # type: ignore[operator]
        return models.stream(model, context, options)  # type: ignore[arg-type]

    agent = Agent(
        stream_fn=recording_stream,  # type: ignore[arg-type]
        model=faux.get_model(),
        clock=clock,
        messages=(
            messages
            if messages is not None
            else [SystemMessage(timestamp=T0, content="回答简短。")]
        ),
        tools=tools or [],
    )
    return agent, requests, clock, faux


def make_tool(on_execute: object, *, name: str = "read", cost_ms: int = 10) -> AgentTool:
    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        await asyncio.sleep(cost_ms / 1000)
        on_execute()  # type: ignore[operator]
        return AgentToolResult(content=[TextContent(text=f"读完了 {args.get('path', '')}")])

    return AgentTool(
        name=name,
        label=name.title(),
        description=f"{name} tool",
        parameters=PATH_SCHEMA,
        execute=execute,
    )


def calls_read() -> AssistantMessage:
    return faux_message(
        [faux_tool_call("read", {"path": "a.txt"}, id="call_1")], stop_reason="toolUse"
    )


# ---------------------------------------------------------------- 1. steering


async def demo_steering() -> None:
    section("1. 工具执行中 steer：注入到下一回合，不打断正在跑的批")

    holder: dict[str, Agent] = {}

    def interrupt() -> None:
        print("\n  ← 工具执行期间，用户插了一句「改读 b.txt」")
        holder["agent"].steer(UserMessage(timestamp=T0, content="改读 b.txt"))

    tool = make_tool(interrupt)
    agent, requests, _clock, _faux = build_agent(
        responses=[calls_read(), faux_message("好，改读 b.txt。")], tools=[tool]
    )
    holder["agent"] = agent
    agent.subscribe(EventPrinter())

    await agent.prompt("读 a.txt")

    print_transcript(agent.state.messages)
    print("\n每次请求里模型看到的消息：")
    for index, seen in enumerate(requests):
        print(f"  第 {index + 1} 次请求：{seen}")


# --------------------------------------------------------------- 2. follow-up


async def demo_follow_up() -> None:
    section("2. 工具执行中 follow_up：等到没有工具调用时才注入")

    holder: dict[str, Agent] = {}

    def queue_follow_up() -> None:
        print("\n  ← 工具执行期间，用户追加「顺便说一下用了哪个文件」")
        holder["agent"].follow_up(UserMessage(timestamp=T0, content="顺便说一下用了哪个文件"))

    tool = make_tool(queue_follow_up)
    agent, requests, _clock, _faux = build_agent(
        responses=[calls_read(), faux_message("读完了 a.txt。"), faux_message("用的是 a.txt。")],
        tools=[tool],
    )
    holder["agent"] = agent
    agent.subscribe(EventPrinter())

    await agent.prompt("读 a.txt")

    print_transcript(agent.state.messages)
    print("\n每次请求里模型看到的消息：")
    for index, seen in enumerate(requests):
        print(f"  第 {index + 1} 次请求：{seen}")
    print("\n注意：第 2 次请求（由工具结果引出）里没有那句追问，第 3 次才有。")


# ------------------------------------------------------- 3. 订阅者是 run 的一部分


async def demo_listener_barrier() -> None:
    section("3. agent_end 的监听器还在跑时，Agent 还没空闲")

    agent, _requests, _clock, _faux = build_agent(responses=[faux_message("好")])

    async def slow_listener(event: AgentEvent, signal: object) -> None:
        if isinstance(event, AgentEndEvent):
            print(f"  [监听器] agent_end 收到，is_streaming={agent.state.is_streaming}")
            await asyncio.sleep(0.02)
            print("  [监听器] 收尾完成（例如写完会话文件）")

    agent.subscribe(slow_listener)
    await agent.prompt("在吗")
    print(f"  prompt 返回后 is_streaming={agent.state.is_streaming}")
    await agent.wait_for_idle()
    print("  wait_for_idle 返回：此刻才真的空闲")


# ------------------------------------------------------------------ 4. 取消


def abortable_stream(
    model: Model,
    context: TranscriptContext,
    options: SimpleStreamOptions | None,
) -> AssistantMessageEventStream:
    """一个"边写边检查取消"的流，模拟真实 Provider 的协作式取消。"""
    stream = AssistantMessageEventStream()
    pending = AssistantMessage(
        timestamp=T0,
        content=[],
        api=model.api,
        provider=model.provider,
        model=model.id,
        stop_reason="pending",
    )

    async def produce() -> None:
        stream.push(StartEvent(partial=copy.deepcopy(pending)))
        partial = copy.deepcopy(pending)
        partial.content = [TextContent(text="")]
        stream.push(TextStartEvent(content_index=0, partial=copy.deepcopy(partial)))

        signal = options.signal if options is not None else None
        for word in ["正在", "写一篇", "很长", "很长的", "文章"]:
            if signal is not None and signal.cancelled:
                break
            partial.content = [TextContent(text=partial.content[0].text + word)]
            stream.push(TextDeltaEvent(content_index=0, delta=word, partial=copy.deepcopy(partial)))
            await asyncio.sleep(0.02)

        if signal is not None and signal.cancelled:
            aborted = copy.deepcopy(partial)
            aborted.stop_reason = "aborted"
            aborted.error_message = "Aborted by user"
            stream.push(ErrorEvent(reason="aborted", error=aborted))
            stream.end(aborted)
            return

        done = copy.deepcopy(partial)
        done.stop_reason = "stop"
        stream.end(done)

    task = asyncio.get_running_loop().create_task(produce())
    _background.add(task)
    task.add_done_callback(_background.discard)
    return stream


async def demo_abort() -> None:
    section("4. abort：取消变成一条 aborted 消息，Agent 自己回到空闲")

    agent, _requests, _clock, _faux = build_agent(responses=[], stream_fn=abortable_stream)
    agent.subscribe(EventPrinter())

    async def stop_soon() -> None:
        await asyncio.sleep(0.05)
        print("\n  ← 用户按下取消")
        agent.abort()

    stopper = asyncio.create_task(stop_soon())
    await agent.prompt("写一篇很长的文章")
    await stopper

    last = agent.state.messages[-1]
    print(
        f"\n最后一条消息：{last.role} stop_reason={getattr(last, 'stop_reason', None)} "
        f"error={getattr(last, 'error_message', None)!r}"
    )
    print(f"is_streaming={agent.state.is_streaming}")
    print(f"pending_tool_calls={agent.state.pending_tool_calls}")


async def main() -> None:
    await demo_steering()
    await demo_follow_up()
    await demo_listener_barrier()
    await demo_abort()
    print("\n完成：以上全部离线运行，没有发出任何网络请求。")


if __name__ == "__main__":
    asyncio.run(main())
