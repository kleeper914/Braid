"""S07 离线演示：并行工具执行与 before/after 钩子。

    uv run python examples/s07_parallel.py

不联网、不需要 API Key：模型用 Faux Provider（脚本化响应），工具用脚本化假工具。
消息时间戳固定（FakeClock 的墙上时间），工具耗时是真实测量——两者分开，是因为并发下
"共享一个假时钟"会让第二个工具读到前面工具推过的读数，反而不如实测。

演示三件事：

1. **两套顺序**：三个工具同时开始，``tool_execution_end`` 按**完成**顺序（快的先），
   工具结果消息按**源**顺序（模型写的顺序）。把两者混成一套，不是 UI 失去实时性，
   就是模型看到结果与调用错位。
2. **钩子的两个方向**：``before_tool_call`` 拦下一条调用（不执行，仍产出错误结果）；
   ``after_tool_call`` 改写另一条的内容、错误标记与早停建议。
3. **早停**：整批结果都要求 ``terminate`` 时，循环不再请求模型。
"""

from __future__ import annotations

import asyncio
import json
import time

from pi_agent import (
    AfterToolCallContext,
    AfterToolCallResult,
    AgentContext,
    AgentEndEvent,
    AgentEvent,
    AgentLoopConfig,
    AgentStartEvent,
    AgentTool,
    AgentToolResult,
    BeforeToolCallContext,
    BeforeToolCallResult,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
    agent_loop,
)
from pi_ai import (
    AssistantMessage,
    AssistantMessageEvent,
    EnvAuthResolver,
    FauxProvider,
    JsonValue,
    Message,
    Models,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ToolCall,
    ToolResultMessage,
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


# ------------------------------------------------------------------------ 装配


class DemoClock:
    """墙上时间固定、单调时间真实。

    消息时间戳要可复现（所以固定），工具耗时要在并发下仍然有意义（所以用真实单调时间）。
    合成一个时钟只为一处便利：``AgentLoopConfig`` 只要一个 ``Clock``。
    """

    __slots__ = ("_now", "_origin")

    def __init__(self, now: int) -> None:
        self._now = now
        self._origin = time.monotonic()

    def now_ms(self) -> int:
        return self._now

    def monotonic_ms(self) -> int:
        return int((time.monotonic() - self._origin) * 1000)


def _to_llm(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (UserMessage, AssistantMessage, ToolResultMessage))
    ]


def section(title: str) -> None:
    print(f"\n{'=' * 70}\n{title}\n{'=' * 70}")


class EventPrinter:
    """把事件流打印成人能读的行。工具事件单独成行，助手文本边流边写。"""

    def __init__(self) -> None:
        self._streaming = False

    def __call__(self, event: AgentEvent) -> None:
        match event:
            case AgentStartEvent() | AgentEndEvent() | TurnStartEvent() | TurnEndEvent():
                print(f"[{event.type}]")
            case MessageStartEvent():
                print(f"[message_start] {event.message.role} 消息")
            case MessageEndEvent():
                self._finish_line()
                print(f"[message_end]   {event.message.role}")
            case MessageUpdateEvent():
                self._print_update(event.assistant_message_event)
            case ToolExecutionStartEvent():
                args = json.dumps(event.args, ensure_ascii=False)
                print(f"[tool_start]    {event.tool_name} {args}")
            case ToolExecutionUpdateEvent():
                print(f"[tool_update]   {event.tool_name} {text_of(event.partial_result)!r}")
            case ToolExecutionEndEvent():
                state = "error" if event.is_error else "ok"
                took = "未执行" if event.duration_ms is None else f"{event.duration_ms}ms"
                print(
                    f"[tool_end]      {event.tool_name} {state} {took} -> {text_of(event.result)!r}"
                )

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


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def text_of_message(message: ToolResultMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


def make_tool(
    name: str,
    *,
    cost_ms: int,
    text: str,
    terminate: bool = False,
) -> AgentTool:
    """造一个"花 ``cost_ms`` 毫秒"的工具。

    真实等待用 ``asyncio.sleep``：只有真的让出控制权，并发才成立；纯粹的假等待会让
    演示看起来"并发"，实际什么都没验证。
    """

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        await asyncio.sleep(cost_ms / 1000)
        return AgentToolResult(
            content=[TextContent(text=f"{text} {args.get('path', '')}")],
            details={"ms": cost_ms},
            terminate=terminate,
        )

    return AgentTool(
        name=name,
        label=name.title(),
        description=f"{name} tool",
        parameters=PATH_SCHEMA,
        execute=execute,  # type: ignore[arg-type]
    )


async def drive(
    *,
    responses: list[AssistantMessage],
    tools: list[AgentTool],
    prompt: str,
    before: object = None,
    after: object = None,
) -> tuple[list[object], list[AgentEvent]]:
    """跑一次 run，边打印事件边收集。返回（本次 run 产生的消息，全部事件）。"""
    clock = DemoClock(T0)
    provider = FauxProvider(chunk_size=(16, 16), clock=clock)
    provider.set_responses(responses)
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(provider)
    config = AgentLoopConfig(
        model=provider.get_model(),
        convert_to_llm=_to_llm,
        clock=clock,
        before_tool_call=before,  # type: ignore[arg-type]
        after_tool_call=after,  # type: ignore[arg-type]
    )

    events: list[AgentEvent] = []
    printer = EventPrinter()
    stream = agent_loop(
        [UserMessage(timestamp=clock.now_ms(), content=prompt)],
        AgentContext(tools=tools),
        config,
        stream_fn=models.stream,
    )
    async with asyncio.timeout(10):
        async for event in stream:
            events.append(event)
            printer(event)
    return list(await stream.result()), events


def print_transcript(messages: list[object]) -> None:
    print("\n转录：")
    for index, message in enumerate(messages):
        match message:
            case AssistantMessage():
                calls = [block for block in message.content if isinstance(block, ToolCall)]
                if calls:
                    shown = ", ".join(
                        f"{call.name}({json.dumps(call.arguments, ensure_ascii=False)})"
                        for call in calls
                    )
                    print(f"  {index}. assistant {message.stop_reason:8} {shown}")
                else:
                    text = "".join(
                        block.text for block in message.content if isinstance(block, TextContent)
                    )
                    print(f"  {index}. assistant {message.stop_reason:8} {text}")
            case ToolResultMessage():
                state = "error" if message.is_error else "ok"
                print(
                    f"  {index}. toolResult {message.tool_name} {state} "
                    f"{text_of_message(message)!r}"
                )
            case UserMessage():
                print(f"  {index}. user      {message.content!r}")


# ------------------------------------------------------------------ 1. 并发执行


async def demo_concurrent() -> None:
    section("1. 三个工具并发：结束事件按完成顺序，结果消息按源顺序")
    tools = [
        make_tool("slow", cost_ms=90, text="慢的读完了"),
        make_tool("fast", cost_ms=10, text="快的读完了"),
        make_tool("medium", cost_ms=40, text="中等的读完了"),
    ]
    responses = [
        faux_message(
            [
                faux_tool_call("slow", {"path": "a.txt"}, id="call_1"),
                faux_tool_call("fast", {"path": "b.txt"}, id="call_2"),
                faux_tool_call("medium", {"path": "c.txt"}, id="call_3"),
            ],
            stop_reason="toolUse",
        ),
        faux_message("三个文件都看过了。"),
    ]

    messages, events = await drive(responses=responses, tools=tools, prompt="同时读三个文件")
    print_transcript(messages)

    starts = [event.tool_name for event in events if isinstance(event, ToolExecutionStartEvent)]
    ends = [event.tool_name for event in events if isinstance(event, ToolExecutionEndEvent)]
    results = [message.tool_name for message in messages if isinstance(message, ToolResultMessage)]
    print(f"\nstart 顺序（预检串行）：{starts}")
    print(f"end   顺序（执行并发）：{ends}")
    print(f"结果  顺序（按源顺序）：{results}")


# ---------------------------------------------------------------------- 2. 钩子


def deny_writes(context: BeforeToolCallContext, signal: object) -> BeforeToolCallResult:
    """权限钩子：拒绝 read 之外的任何路径。"""
    path = str(context.args.get("path", ""))
    if path.startswith("secrets/"):
        return BeforeToolCallResult(block=True, reason=f"拒绝访问 {path}（权限策略）")
    return BeforeToolCallResult()


def annotate(context: AfterToolCallContext, signal: object) -> AfterToolCallResult:
    """收尾钩子：给成功结果补一行来源说明，并换上新的 details。

    只给 ``content`` 与 ``details``，``is_error`` / ``usage`` / ``terminate`` 保持原值——
    这正是"字段级替换"的意思：没提到的字段不由钩子负责。
    """
    return AfterToolCallResult(
        content=[*context.result.content, TextContent(text="（由 after_tool_call 追加）")],
        details={"reviewed": True},
    )


async def demo_hooks() -> None:
    section("2. before 拦截 + after 改写：拦截也产出结果，改写只换给定字段")
    tools = [make_tool("read", cost_ms=5, text="文件内容：")]
    responses = [
        faux_message(
            [
                faux_tool_call("read", {"path": "secrets/key.pem"}, id="call_1"),
                faux_tool_call("read", {"path": "README.md"}, id="call_2"),
            ],
            stop_reason="toolUse",
        ),
        faux_message("第一个被拦了，第二个拿到了内容。"),
    ]

    messages, _ = await drive(
        responses=responses,
        tools=tools,
        prompt="读两个文件",
        before=deny_writes,
        after=annotate,
    )
    print_transcript(messages)
    print("\n注意：被拦截的调用没有耗时（未执行），被改写的结果保留了 details 的新字段。")


# ------------------------------------------------------------------- 3. 早停


async def demo_terminate() -> None:
    section("3. 整批 terminate：工具说做完了，循环就不再请求模型")
    tools = [
        make_tool("first", cost_ms=5, text="第一步完成", terminate=True),
        make_tool("second", cost_ms=5, text="第二步完成", terminate=True),
    ]
    responses = [
        faux_message(
            [
                faux_tool_call("first", {"path": "1"}, id="call_1"),
                faux_tool_call("second", {"path": "2"}, id="call_2"),
            ],
            stop_reason="toolUse",
        ),
        faux_message("这条响应不应该被请求。"),
    ]

    messages, events = await drive(responses=responses, tools=tools, prompt="跑完这两步就结束")
    print_transcript(messages)
    turns = [event for event in events if isinstance(event, TurnStartEvent)]
    print(f"\n回合数：{len(turns)}（正常要 2 个：工具回合 + 回答回合）")


async def main() -> None:
    await demo_concurrent()
    await demo_hooks()
    await demo_terminate()
    print("\n完成：以上全部离线运行，没有发出任何网络请求。")


if __name__ == "__main__":
    asyncio.run(main())
