"""S02 离线演示：用脚本化 Provider 驱动一次完整的流式助手消息。

    uv run python examples/s02_stream.py

不联网、不调用模型。三件事一次看清：

1. 一次响应的**事件序列**：``start`` → 每个内容块的 ``*_start/*_delta/*_end`` → ``done``；
2. **失败也是事件**：取消得到 ``error(aborted)``，脚本耗尽得到 ``error``，都不抛异常；
3. **partial 是快照**：每行 ``partial`` 都是那一刻的完整消息副本，不是共享引用。

最后一段把 ``fixtures/events/text_basic.json`` 重放一遍并逐事件对拍——所以这条命令
不只是演示，也是一次真实的 golden 校验（不一致时退出码为 1）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from pi_ai import (
    AssistantMessage,
    AssistantMessageEvent,
    CancelToken,
    DoneEvent,
    ErrorEvent,
    FakeClock,
    FauxProvider,
    StartEvent,
    StreamOptions,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingContent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    TranscriptContext,
    UserMessage,
    faux_message,
    faux_text,
    faux_thinking,
    faux_tool_call,
)

GOLDEN_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "events" / "text_basic.json"

TEXT = "The quick brown fox jumps over the lazy dog."


def context(prompt: str = "hi") -> TranscriptContext:
    return TranscriptContext(messages=[UserMessage(timestamp=0, content=prompt)])


def describe(event: AssistantMessageEvent) -> str:
    """一行描述一个事件：类型 + 与契约有关的字段。"""
    match event:
        case StartEvent():
            return f"start          stop_reason={event.partial.stop_reason} blocks=[]"
        case TextStartEvent():
            return f"text_start     [{event.content_index}]"
        case TextDeltaEvent():
            return (
                f"text_delta     [{event.content_index}] +{event.delta!r}"
                f"  partial={_text(event.partial, event.content_index)!r}"
            )
        case TextEndEvent():
            return f"text_end       [{event.content_index}] {event.content!r}"
        case ThinkingDeltaEvent():
            return (
                f"thinking_delta [{event.content_index}] +{event.delta!r}"
                f"  partial={_text(event.partial, event.content_index)!r}"
            )
        case ThinkingStartEvent():
            return f"thinking_start [{event.content_index}]"
        case ThinkingEndEvent():
            return f"thinking_end   [{event.content_index}] {event.content!r}"
        case ToolCallStartEvent():
            return f"toolcall_start [{event.content_index}] arguments={_args(event)!r}"
        case ToolCallDeltaEvent():
            return f"toolcall_delta [{event.content_index}] +{event.delta!r}"
        case ToolCallEndEvent():
            return (
                f"toolcall_end   [{event.content_index}] {event.tool_call.name}"
                f" id={event.tool_call.id} arguments={event.tool_call.arguments}"
            )
        case DoneEvent():
            return (
                f"done           reason={event.reason}"
                f" usage={event.message.usage.input}+{event.message.usage.output}"
                f"={event.message.usage.total_tokens} {event.message.duration_ms}ms"
            )
        case ErrorEvent():
            return f"error          reason={event.reason} message={event.error.error_message!r}"
        case _:
            return event.type


def _text(message: AssistantMessage, index: int) -> str:
    """取出该下标处块的文本：文本块看 ``text``，思考块看 ``thinking``。"""
    match message.content[index]:
        case TextContent() as block:
            return block.text
        case ThinkingContent() as block:
            return block.thinking
        case _:
            return ""


def _args(event: ToolCallStartEvent) -> dict[str, object]:
    block = event.partial.content[event.content_index]
    return getattr(block, "arguments", {})


async def demo_text() -> None:
    print("── 1. 纯文本流（固定 12 字符一块）" + "─" * 34)
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message(TEXT)])
    stream = faux.stream(faux.get_model(), context())
    async for event in stream:
        print("  " + describe(event))
    message = await stream.result()
    print(f"  → result() 与 done.message 是同一条消息: {message.content[0].text!r}")  # type: ignore[union-attr]


async def demo_blocks() -> None:
    print("\n── 2. thinking + text + toolCall（块的顺序就是 content_index 的顺序）" + "─" * 4)
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses(
        [
            faux_message(
                [
                    faux_thinking("先看文件"),
                    faux_text("读一下配置"),
                    faux_tool_call("read", {"path": "config.json"}, id="call-1"),
                ],
                stop_reason="toolUse",
            )
        ]
    )
    stream = faux.stream(faux.get_model(), context("读配置"))
    async for event in stream:
        print("  " + describe(event))


async def demo_abort() -> None:
    print("\n── 3. 在第一个 delta 之后取消（没有 text_end，也没有 done）" + "─" * 12)
    token = CancelToken()
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    faux.set_responses([faux_message("abcdefghijklmnopqrstuvwxyz")])
    stream = faux.stream(faux.get_model(), context(), StreamOptions(signal=token))
    async for event in stream:
        print("  " + describe(event))
        if event.type == "text_delta":
            token.cancel("user")
    message = await stream.result()
    print(f"  → 终止原因={message.stop_reason} 已流出={message.content[0].text!r}")  # type: ignore[union-attr]


async def demo_exhausted() -> None:
    print("\n── 4. 脚本耗尽（失败进流，不抛异常）" + "─" * 26)
    faux = FauxProvider(chunk_size=(3, 3), clock=FakeClock())
    message = await _result(faux)
    print(f"  → stop_reason={message.stop_reason} error_message={message.error_message!r}")


async def _result(faux: FauxProvider) -> AssistantMessage:
    stream = faux.stream(faux.get_model(), context())
    async for event in stream:
        print("  " + describe(event))
    return await stream.result()


async def check_golden() -> bool:
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))
    faux = FauxProvider(chunk_size=tuple(golden["chunk_size"]), clock=FakeClock())
    faux.set_responses([faux_message(golden["text"])])
    stream = faux.stream(faux.get_model(), context(golden["prompt"]))
    events = [event async for event in stream]
    message = await stream.result()

    actual = [_project(event) for event in events]
    ok = actual == golden["expected"] and message.content[0].text == golden["final"]["text"]  # type: ignore[union-attr]
    mark = "ok  " if ok else "DIFF"
    print(f"\n── 5. golden 对拍 {mark} {GOLDEN_PATH.relative_to(GOLDEN_PATH.parents[2])}")
    print(f"  {len(events)} 个事件，最终消息 {len(message.content[0].text)} 字符")  # type: ignore[union-attr]
    if not ok:
        print(f"  期望: {json.dumps(golden['expected'], ensure_ascii=False)}")
        print(f"  实际: {json.dumps(actual, ensure_ascii=False)}")
    return ok


def _project(event: AssistantMessageEvent) -> dict[str, object]:
    match event:
        case StartEvent():
            return {
                "event": "start",
                "stop_reason": event.partial.stop_reason,
                "blocks": [block.type for block in event.partial.content],
            }
        case TextStartEvent():
            return {
                "event": "text_start",
                "content_index": event.content_index,
                "text": _text(event.partial, event.content_index),
            }
        case TextDeltaEvent():
            return {
                "event": "text_delta",
                "content_index": event.content_index,
                "delta": event.delta,
                "text": _text(event.partial, event.content_index),
            }
        case TextEndEvent():
            return {
                "event": "text_end",
                "content_index": event.content_index,
                "text": event.content,
            }
        case DoneEvent():
            return {
                "event": "done",
                "reason": event.reason,
                "stop_reason": event.message.stop_reason,
            }
        case _:
            raise AssertionError(f"golden 里不应出现 {event.type} 事件")


async def main() -> int:
    await demo_text()
    await demo_blocks()
    await demo_abort()
    await demo_exhausted()
    return 0 if await check_golden() else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
