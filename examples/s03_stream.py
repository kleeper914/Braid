"""S03 离线演示：把一段**录制好的 SSE** 喂给真实的 Provider 适配器。

    uv run python examples/s03_stream.py --fixture fixtures/sse/tool_single.sse

不联网、不需要 API Key：HTTP 层用 ``httpx.MockTransport`` 换成"读文件"，其余
（请求构造、SSE 分帧、增量 JSON、事件序列、停止原因映射）全是生产代码。

演示四件事：

1. **请求形状**：``messages`` / ``tools`` / ``stream_options`` 实际长什么样；
2. **事件序列**：``start`` → 各块的 ``*_start/*_delta/*_end`` → ``done|error``；
3. **工具参数是增量的**：每个 ``toolcall_delta`` 的 ``partial.arguments`` 是"当时能
   解析出的对象"，不是最终值；
4. **失败进流**：错误帧/缺 ``finish_reason`` 都变成 ``error`` 事件，不抛异常。

传 ``--fixture fixtures/sse/tool_single.sse`` 时还会和
``fixtures/events/s03_tool_single.json`` 逐事件对拍，所以这条命令也是一次 golden 校验。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import httpx

from pi_ai import (
    AssistantMessage,
    AssistantMessageEvent,
    DoneEvent,
    ErrorEvent,
    FakeClock,
    Model,
    ModelCost,
    OpenAICompatConfig,
    OpenAICompatProvider,
    StartEvent,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingContent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ToolCall,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    TranscriptContext,
    UserMessage,
    build_chat_completions_request,
)

ROOT = Path(__file__).resolve().parents[1]
GOLDEN_PATH = ROOT / "fixtures" / "events" / "s03_tool_single.json"


def make_model() -> Model:
    return Model(
        id="deepseek-chat",
        name="DeepSeek Chat",
        api="openai-completions",
        provider="deepseek",
        base_url="https://api.deepseek.com/v1",
        context_window=65536,
        max_tokens=4096,
        cost=ModelCost(input=0.27, output=1.1),
    )


def context() -> TranscriptContext:
    return TranscriptContext(messages=[UserMessage(timestamp=0, content="读一下 a.txt")])


def handler_for(body: bytes, chunk_size: int) -> httpx.MockTransport:
    """把 fixture 字节按 ``chunk_size`` 切开流出去，模拟真实网络分块。"""

    async def stream() -> AsyncIterator[bytes]:
        for start in range(0, len(body), chunk_size):
            yield body[start : start + chunk_size]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=stream(), headers={"content-type": "text/event-stream"})

    return httpx.MockTransport(handler)


def describe(event: AssistantMessageEvent) -> str:
    match event:
        case StartEvent():
            return "start           stop_reason=pending"
        case TextStartEvent():
            return f"text_start      [{event.content_index}]"
        case TextDeltaEvent():
            return f"text_delta      [{event.content_index}] +{event.delta!r}"
        case TextEndEvent():
            return f"text_end        [{event.content_index}] {event.content!r}"
        case ThinkingStartEvent():
            return f"thinking_start  [{event.content_index}]"
        case ThinkingDeltaEvent():
            return f"thinking_delta  [{event.content_index}] +{event.delta!r}"
        case ThinkingEndEvent():
            return f"thinking_end    [{event.content_index}] {event.content!r}"
        case ToolCallStartEvent():
            return f"toolcall_start  [{event.content_index}] arguments={_arguments(event)!r}"
        case ToolCallDeltaEvent():
            return (
                f"toolcall_delta  [{event.content_index}] +{event.delta!r}"
                f"  partial={_arguments(event)!r}"
            )
        case ToolCallEndEvent():
            call = event.tool_call
            return (
                f"toolcall_end    [{event.content_index}] {call.name} id={call.id}"
                f" arguments={call.arguments} error={call.arguments_error!r}"
            )
        case DoneEvent():
            usage = event.message.usage
            return (
                f"done            reason={event.reason}"
                f" usage={usage.input}+{usage.output}={usage.total_tokens}"
                f" cost=${usage.cost.total:.6f} {event.message.duration_ms}ms"
            )
        case ErrorEvent():
            return f"error           reason={event.reason} message={event.error.error_message!r}"


def _arguments(event: ToolCallStartEvent | ToolCallDeltaEvent) -> object:
    block = event.partial.content[event.content_index]
    return block.arguments if isinstance(block, ToolCall) else None


def summary(message: AssistantMessage) -> str:
    blocks: list[str] = []
    for block in message.content:
        match block:
            case TextContent():
                blocks.append(f"text({len(block.text)} 字)")
            case ThinkingContent():
                blocks.append(f"thinking({len(block.thinking)} 字, sig={block.thinking_signature})")
            case ToolCall():
                blocks.append(f"toolCall({block.name}, {block.arguments})")
    return f"stop_reason={message.stop_reason} blocks={blocks} id={message.response_id}"


async def run(fixture: Path, chunk_size: int, show_request: bool) -> int:
    body = fixture.read_bytes()
    client = httpx.AsyncClient(transport=handler_for(body, chunk_size))
    provider = OpenAICompatProvider(
        OpenAICompatConfig(base_url="https://api.deepseek.com/v1", api_key="sk-offline-demo"),
        client=client,
        clock=FakeClock(now=1_700_000_000_000),
    )
    model = make_model()

    if show_request:
        payload = build_chat_completions_request(model, context(), None, provider.config)
        print("── 请求体 " + "─" * 60)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print()

    print(f"── 事件序列（{fixture.name}，每块 {chunk_size} 字节） " + "─" * 20)
    stream = provider.stream(model, context())
    events: list[AssistantMessageEvent] = []
    async for event in stream:
        events.append(event)
        print("  " + describe(event))
    message = await stream.result()
    print(f"  → {summary(message)}")
    await client.aclose()

    if fixture.name == "tool_single.sse":
        return 0 if check_golden(events) else 1
    return 0


def check_golden(events: list[AssistantMessageEvent]) -> bool:
    """与 golden 对拍：只比工具参数相关的事件，忽略时间戳这类易变字段。"""
    golden = json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))["expected"]
    actual: list[dict[str, object]] = []
    for event in events:
        match event:
            case StartEvent():
                actual.append({"event": "start"})
            case TextStartEvent():
                actual.append({"event": "text_start", "content_index": event.content_index})
            case TextDeltaEvent():
                actual.append(
                    {
                        "event": "text_delta",
                        "content_index": event.content_index,
                        "delta": event.delta,
                    }
                )
            case TextEndEvent():
                actual.append(
                    {
                        "event": "text_end",
                        "content_index": event.content_index,
                        "content": event.content,
                    }
                )
            case ToolCallStartEvent():
                actual.append(
                    {
                        "event": "toolcall_start",
                        "content_index": event.content_index,
                        "arguments": _arguments(event),
                    }
                )
            case ToolCallDeltaEvent():
                actual.append(
                    {
                        "event": "toolcall_delta",
                        "content_index": event.content_index,
                        "delta": event.delta,
                        "arguments": _arguments(event),
                    }
                )
            case ToolCallEndEvent():
                actual.append(
                    {
                        "event": "toolcall_end",
                        "content_index": event.content_index,
                        "name": event.tool_call.name,
                        "arguments": event.tool_call.arguments,
                        "arguments_error": event.tool_call.arguments_error,
                    }
                )
            case DoneEvent():
                actual.append({"event": "done", "reason": event.reason})

    ok = actual == golden
    mark = "ok  " if ok else "DIFF"
    print(f"\n── golden 对拍 {mark} {GOLDEN_PATH.relative_to(ROOT)}")
    print(f"  {len(events)} 个事件，{len(actual)} 条投影")
    if not ok:
        print(f"  期望: {json.dumps(golden, ensure_ascii=False)}")
        print(f"  实际: {json.dumps(actual, ensure_ascii=False)}")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description="用录制的 SSE 驱动 OpenAI-compatible Provider")
    parser.add_argument(
        "--fixture",
        default="fixtures/sse/text_basic.sse",
        help="SSE 录制文件（默认 fixtures/sse/text_basic.sse）",
    )
    parser.add_argument("--chunk-size", type=int, default=37, help="每块字节数，默认 37")
    parser.add_argument("--show-request", action="store_true", help="打印构造出的请求体")
    args = parser.parse_args()

    fixture = Path(args.fixture)
    if not fixture.is_absolute():
        fixture = ROOT / fixture
    if not fixture.exists():
        print(f"找不到 fixture: {fixture}", file=sys.stderr)
        return 2
    return asyncio.run(run(fixture, args.chunk_size, args.show_request))


if __name__ == "__main__":
    sys.exit(main())
