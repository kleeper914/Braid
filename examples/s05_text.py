"""S05 离线演示：最小 Agent Loop（无工具）。

    uv run python examples/s05_text.py
    uv run python examples/s05_text.py --script fixtures/traces/s05_text/input.json

不联网、不需要 API Key：模型用 Faux Provider（脚本化响应），时钟用 FakeClock，
所以事件里的时间戳与耗时都是固定值，整条流可以和 golden 逐字段对上。

演示三件事：

1. **一次 prompt 的完整事件序列**：``agent_start → turn_start → 用户消息 →
   助手消息（流式）→ turn_end → agent_end``。边收边打印，看得见增量；
   跑完再和 ``events.jsonl`` 的类型序列对拍——这是 M0 的手工验收路径。
2. **失败是消息**：Provider 报错时不留异常，转录里多一条 ``stop_reason="error"``
   的助手消息，``error_message`` 写清原因。
3. **取消是消息**：第一个 delta 之后取消，最终消息变成 ``aborted``，已产出的
   半句话保留——这正是"失败也写进转录"的用处。

第 2、3 步用的是同一个 Faux Provider：它走与真实 Provider 相同的事件协议，
只有"响应从哪来"不同。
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
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
    agent_loop,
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
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ToolResultMessage,
    UserMessage,
    faux_message,
)
from pi_ai.types import StopReason

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCRIPT = ROOT / "fixtures" / "traces" / "s05_text" / "input.json"


# ------------------------------------------------------------------------ 装配


@dataclass(slots=True)
class Trace:
    script: Path
    clock: FakeClock
    provider: FauxProvider
    models: Models
    context: AgentContext
    prompts: list[object]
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
        context=AgentContext(messages=[_message(item, stamp) for item in spec["context"]]),
        prompts=[_message(item, stamp) for item in spec["prompts"]],
        golden_types=_golden_types(script.parent / "events.jsonl"),
    )


def _message(spec: dict[str, str], timestamp: int) -> Message:
    if spec["role"] == "system":
        return SystemMessage(timestamp=timestamp, content=spec["content"])
    return UserMessage(timestamp=timestamp, content=spec["content"])


def _response(spec: dict[str, JsonValue]) -> AssistantMessage:
    return faux_message(
        str(spec.get("text", "")),
        stop_reason=_stop_reason(spec.get("stop_reason")),
        error_message=_error_message(spec.get("error_message")),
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
    """把事件流打印成人能读的行；文本增量直接写出去，看得见流式效果。

    需要记住"上一段文本是否还没收尾"：取消时不会有 ``text_end``，所以 ``message_end``
    得负责补换行，否则后续输出会接在半句话后面。
    """

    def __init__(self) -> None:
        self._streaming = False

    def __call__(self, event: AgentEvent) -> None:
        match event:
            case AgentStartEvent() | TurnStartEvent() | AgentEndEvent():
                print(f"[{event.type}]")
            case MessageStartEvent():
                print(f"[message_start] {event.message.role} 消息")
            case MessageEndEvent():
                self._finish_line()
                print(f"[message_end]   {event.message.role}")
            case MessageUpdateEvent():
                inner = event.assistant_message_event
                if isinstance(inner, TextStartEvent):
                    print("  ", end="", flush=True)
                    self._streaming = True
                elif isinstance(inner, TextDeltaEvent):
                    print(inner.delta, end="", flush=True)
                elif isinstance(inner, TextEndEvent):
                    self._finish_line()
            case TurnEndEvent():
                message = event.message
                detail = f"stop_reason={message.stop_reason}"
                if message.error_message:
                    detail += f" error={message.error_message}"
                print(f"[turn_end]      {detail} tool_results={len(event.tool_results)}")

    def _finish_line(self) -> None:
        if self._streaming:
            self._streaming = False
            print()


def print_transcript(messages: Sequence[object]) -> None:
    print("\n转录：")
    for index, message in enumerate(messages):
        if isinstance(message, AssistantMessage):
            text = "".join(
                block.text for block in message.content if getattr(block, "type", "") == "text"
            )
            print(f"  {index}. {message.role:9s} {message.stop_reason:8s} {text!r}")
        elif isinstance(message, UserMessage) and isinstance(message.content, str):
            print(f"  {index}. {message.role:9s} {message.content!r}")
        else:
            print(f"  {index}. {getattr(message, 'role', '?')}")


# ------------------------------------------------------------------------ 演示


async def replay(trace: Trace) -> bool:
    section("1. 一次 prompt 的完整事件序列（FakeClock + 固定分块）")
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


async def demo_provider_error() -> None:
    section("2. Provider 报错：错误变成一条助手消息，不抛异常")
    clock = FakeClock(now=1_760_000_000_000, monotonic=0)
    provider = FauxProvider(chunk_size=(4, 4), clock=clock)
    provider.set_responses(
        [faux_message("", stop_reason="error", error_message="upstream exploded")]
    )
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(provider)
    config = AgentLoopConfig(
        model=provider.get_model(),
        convert_to_llm=_to_llm,
        clock=clock,
    )

    stream = agent_loop(
        [UserMessage(timestamp=clock.now_ms(), content="hi")],
        AgentContext(),
        config,
        stream_fn=models.stream,
    )
    printer = EventPrinter()
    async with asyncio.timeout(10):
        async for event in stream:
            printer(event)
    print_transcript(await stream.result())


async def demo_abort() -> None:
    section("3. 取消：第一个 delta 之后取消，已产出的半句话保留")
    clock = FakeClock(now=1_760_000_000_000, monotonic=0)
    provider = FauxProvider(chunk_size=(1, 1), clock=clock)
    provider.set_responses([faux_message("这是一段会被中途取消的长回答，" * 6)])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(provider)
    config = AgentLoopConfig(
        model=provider.get_model(),
        convert_to_llm=_to_llm,
        clock=clock,
    )

    token = CancelToken()
    stream = agent_loop(
        [UserMessage(timestamp=clock.now_ms(), content="说点长的")],
        AgentContext(),
        config,
        stream_fn=models.stream,
        signal=token,
    )
    printer = EventPrinter()
    async with asyncio.timeout(10):
        async for event in stream:
            printer(event)
            if isinstance(event, MessageUpdateEvent) and isinstance(
                event.assistant_message_event, TextDeltaEvent
            ):
                token.cancel(reason="演示中途取消")
    print_transcript(await stream.result())


async def main() -> None:
    parser = argparse.ArgumentParser(description="S05 最小 Agent Loop 演示（离线）")
    parser.add_argument(
        "--script",
        type=Path,
        default=DEFAULT_SCRIPT,
        help="trace fixture 的 input.json（默认用 s05_text）",
    )
    parser.add_argument("--skip-demos", action="store_true", help="只回放 trace，不跑失败路径演示")
    args = parser.parse_args()

    matched = await replay(load_trace(args.script))
    if not args.skip_demos:
        await demo_provider_error()
        await demo_abort()

    print("\n完成：以上全部离线运行，没有发出任何网络请求。")
    if not matched:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
