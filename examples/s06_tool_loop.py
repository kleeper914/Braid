"""S06 离线演示：工具调用闭环（顺序执行）。

    uv run python examples/s06_tool_loop.py
    uv run python examples/s06_tool_loop.py --script fixtures/traces/s06_tool_loop/input.json

不联网、不需要 API Key：模型用 Faux Provider（脚本化响应），工具用脚本化假工具，
时钟用 FakeClock，所以事件里的时间戳与耗时都是固定值。

演示三件事：

1. **闭环**：模型发出 ``toolCall`` → 循环校验参数、执行工具、把结果作为 ``toolResult``
   消息送回 → 模型基于结果再回答一句。打印完整事件序列，并与 ``events.jsonl`` 对拍。
2. **失败也是结果**：未知工具、参数非法、工具抛异常，三种失败都变成 ``is_error=True``
   的工具结果，循环继续跑到模型给出回答为止。
3. **截断的调用不执行**：``stop_reason="length"`` 时整批调用判失败，一个都不跑。
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pi_agent import (
    AgentContext,
    AgentEndEvent,
    AgentEvent,
    AgentLoopConfig,
    AgentStartEvent,
    AgentTool,
    AgentToolResult,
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
    FakeClock,
    FauxProvider,
    JsonValue,
    Message,
    Models,
    SystemMessage,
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
from pi_ai.types import StopReason

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCRIPT = ROOT / "fixtures" / "traces" / "s06_tool_loop" / "input.json"


# ------------------------------------------------------------------------ 装配


@dataclass(slots=True)
class Trace:
    script: Path
    clock: FakeClock
    provider: FauxProvider
    models: Models
    context: AgentContext
    prompts: list[Message]
    golden_types: list[str]


def load_trace(script: Path) -> Trace:
    spec = json.loads(script.read_text(encoding="utf-8"))
    clock = FakeClock(now=int(spec["clock_ms"]), monotonic=0)
    provider = FauxProvider(
        seed=int(spec["provider"]["seed"]),
        chunk_size=tuple(spec["provider"]["chunk_size"]),
        clock=clock,
    )
    provider.set_responses([_response(step) for step in spec["script"]])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(provider)
    stamp = clock.now_ms()
    return Trace(
        script=script,
        clock=clock,
        provider=provider,
        models=models,
        context=AgentContext(
            messages=[_message(item, stamp) for item in spec["context"]],
            tools=[_tool(item, clock) for item in spec.get("tools", [])],
        ),
        prompts=[_message(item, stamp) for item in spec["prompts"]],
        golden_types=_golden_types(script.parent / "events.jsonl"),
    )


def _message(spec: dict[str, str], timestamp: int) -> Message:
    if spec["role"] == "system":
        return SystemMessage(timestamp=timestamp, content=spec["content"])
    return UserMessage(timestamp=timestamp, content=spec["content"])


def _response(spec: dict[str, JsonValue]) -> AssistantMessage:
    blocks: list[TextContent | ToolCall] = []
    text = spec.get("text")
    if isinstance(text, str) and text:
        blocks.append(TextContent(text=text))
    raw_calls = spec.get("tool_calls")
    if isinstance(raw_calls, list):
        for raw in raw_calls:
            assert isinstance(raw, dict)
            arguments = raw.get("arguments")
            blocks.append(
                faux_tool_call(
                    str(raw["name"]),
                    arguments if isinstance(arguments, dict) else None,
                    id=str(raw["id"]),
                )
            )
    return faux_message(
        blocks,
        stop_reason=_stop_reason(spec.get("stop_reason")),
        error_message=_error_message(spec.get("error_message")),
    )


def _tool(spec: dict[str, JsonValue], clock: FakeClock) -> AgentTool:
    """按 fixture 造一个脚本化工具：固定结果、固定耗时、可选抛错。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        clock.monotonic += int(spec.get("duration_ms", 0))  # type: ignore[arg-type]
        error = spec.get("error")
        if isinstance(error, str):
            raise RuntimeError(error)
        result = spec.get("result")
        data = result if isinstance(result, dict) else {}
        blocks = data.get("content")
        content = [
            TextContent(text=str(block["text"]))
            for block in blocks or []
            if isinstance(block, dict) and "text" in block
        ]
        return AgentToolResult(content=content, details=data.get("details"))

    parameters = spec.get("parameters")
    return AgentTool(
        name=str(spec["name"]),
        label=str(spec.get("label", spec["name"])),
        description=str(spec.get("description", "")),
        parameters=parameters if isinstance(parameters, dict) else {},  # type: ignore[arg-type]
        execute=execute,  # type: ignore[arg-type]
    )


def _stop_reason(value: JsonValue) -> StopReason:
    if isinstance(value, str) and value in ("stop", "length", "toolUse", "error", "aborted"):
        return value  # type: ignore[return-value]
    return "stop"


def _error_message(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


def _golden_types(path: Path) -> list[str]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [json.loads(line)["type"] for line in lines if line.strip()]


def config(trace: Trace) -> AgentLoopConfig:
    return AgentLoopConfig(
        model=trace.provider.get_model(),
        convert_to_llm=_to_llm,
        clock=trace.clock,
    )


def _to_llm(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]


# ------------------------------------------------------------------------ 打印


def section(title: str) -> None:
    print(f"\n{'=' * 66}\n{title}\n{'=' * 66}")


class EventPrinter:
    """把事件流打印成人能读的行。文本增量直接写出去，工具事件单独成行。"""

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
                partial = text_of_result(event.partial_result)
                print(f"[tool_update]   {event.tool_name} {partial!r}")
            case ToolExecutionEndEvent():
                state = "error" if event.is_error else "ok"
                took = "未执行" if event.duration_ms is None else f"{event.duration_ms}ms"
                print(
                    f"[tool_end]      {event.tool_name} {state} {took}"
                    f" -> {text_of_result(event.result)!r}"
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
            self._streaming = False
            print()


def text_of_result(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def print_transcript(messages: Sequence[object]) -> None:
    print("\n转录：")
    for index, message in enumerate(messages):
        match message:
            case AssistantMessage():
                text = "".join(
                    block.text for block in message.content if isinstance(block, TextContent)
                )
                calls = [
                    f"{call.name}({json.dumps(call.arguments, ensure_ascii=False)})"
                    for call in message.content
                    if isinstance(call, ToolCall)
                ]
                detail = ", ".join(filter(None, [text, *calls]))
                print(f"  {index}. assistant {message.stop_reason:8s} {detail}")
            case ToolResultMessage():
                state = "error" if message.is_error else "ok"
                text = text_of_result_of(message)
                print(f"  {index}. toolResult {message.tool_name} {state} {text!r}")
            case UserMessage() if isinstance(message.content, str):
                print(f"  {index}. user      {message.content!r}")
            case SystemMessage():
                print(f"  {index}. system")
            case _:
                print(f"  {index}. {getattr(message, 'role', '?')}")


def text_of_result_of(message: ToolResultMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


# ------------------------------------------------------------------------ 演示


async def replay(trace: Trace) -> bool:
    section("1. 一次工具调用闭环（FakeClock + 固定分块 + 固定耗时）")
    stream = agent_loop(
        trace.prompts,
        trace.context,
        config(trace),
        stream_fn=trace.models.stream,
    )
    seen: list[str] = []
    printer = EventPrinter()
    async with asyncio.timeout(10):
        async for event in stream:
            seen.append(event.type)
            printer(event)
    result = await stream.result()
    print_transcript(result)

    if not trace.golden_types:
        print("\n（fixture 目录里没有 events.jsonl，跳过 golden 对拍）")
        return True
    matched = seen == trace.golden_types
    print(f"\ngolden 对拍：{len(seen)} 个事件，类型序列{'一致' if matched else '不一致'}")
    if not matched:
        print(f"  实际：{seen}")
        print(f"  期望：{trace.golden_types}")
    return matched


async def demo_failures() -> None:
    section("2. 三种失败：未知工具、参数非法、工具抛异常——都是结果，不是异常")
    clock = FakeClock(now=1_760_000_000_000, monotonic=0)

    def flaky_tool() -> AgentTool:
        async def execute(
            tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
        ) -> AgentToolResult:
            if args.get("path") == "boom.txt":
                raise RuntimeError("Permission denied: boom.txt")
            return AgentToolResult(content=[TextContent(text=f"读到 {args['path']}")])

        return AgentTool(
            name="read",
            label="Read",
            description="读取文本文件",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
            execute=execute,  # type: ignore[arg-type]
        )

    provider = FauxProvider(chunk_size=(4, 4), clock=clock)
    provider.set_responses(
        [
            faux_message(
                [
                    faux_tool_call("nope", {}, id="call_1"),
                    faux_tool_call("read", {"nope": "x"}, id="call_2"),
                    faux_tool_call("read", {"path": "boom.txt"}, id="call_3"),
                ],
                stop_reason="toolUse",
            ),
            faux_message("三个都失败了，我换个办法。"),
        ]
    )
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(provider)
    config = AgentLoopConfig(
        model=provider.get_model(),
        convert_to_llm=_to_llm,
        clock=clock,
    )

    stream = agent_loop(
        [UserMessage(timestamp=clock.now_ms(), content="读三个文件")],
        AgentContext(tools=[flaky_tool()]),
        config,
        stream_fn=models.stream,
    )
    printer = EventPrinter()
    async with asyncio.timeout(10):
        async for event in stream:
            printer(event)
    print_transcript(await stream.result())


async def demo_truncated() -> None:
    section("3. 输出被截断：整批不执行，每个调用得到一条“重新发起”的错误结果")
    clock = FakeClock(now=1_760_000_000_000, monotonic=0)
    executed: list[str] = []

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        executed.append(tool_call_id)
        return AgentToolResult(content=[TextContent(text="不应该被调用")])

    tool = AgentTool(
        name="read",
        label="Read",
        description="读取文本文件",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        execute=execute,  # type: ignore[arg-type]
    )
    provider = FauxProvider(chunk_size=(4, 4), clock=clock)
    provider.set_responses(
        [
            faux_message(
                [faux_tool_call("read", {"path": "a.txt"}, id="call_1")],
                stop_reason="length",
            ),
            faux_message("参数被截断了，我重发一次。"),
        ]
    )
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(provider)
    config = AgentLoopConfig(model=provider.get_model(), convert_to_llm=_to_llm, clock=clock)

    stream = agent_loop(
        [UserMessage(timestamp=clock.now_ms(), content="读 a.txt")],
        AgentContext(tools=[tool]),
        config,
        stream_fn=models.stream,
    )
    printer = EventPrinter()
    async with asyncio.timeout(10):
        async for event in stream:
            printer(event)
    print_transcript(await stream.result())
    print(f"\n工具实际被调用次数：{len(executed)}")


async def main() -> None:
    parser = argparse.ArgumentParser(description="S06 工具调用闭环演示（离线）")
    parser.add_argument(
        "--script",
        type=Path,
        default=DEFAULT_SCRIPT,
        help="trace fixture 的 input.json（默认用 s06_tool_loop）",
    )
    parser.add_argument("--skip-demos", action="store_true", help="只回放 trace，不跑失败路径演示")
    args = parser.parse_args()

    matched = await replay(load_trace(args.script))
    if not args.skip_demos:
        await demo_failures()
        await demo_truncated()

    print("\n完成：以上全部离线运行，没有发出任何网络请求。")
    if not matched:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
