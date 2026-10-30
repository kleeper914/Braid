"""S03 契约测试（三）：OpenAI-compatible Provider 的请求映射、事件序列与失败路径。

测试策略分三层，对应三种"可能坏掉的方式"：

1. **请求**：用 ``MockTransport`` 抓下真实的 request body，逐字段断言。请求形状错
   （少一个 ``stream_options``、把工具声明塞进错位置）不会抛异常，只会让服务端
   行为变得莫名其妙，所以必须显式钉住。
2. **响应**：把 ``fixtures/sse/*.sse`` 录制的字节流喂进去，断言事件序列与最终消息。
   分块大小取 37（刻意与任何一帧长度都不同），保证"一帧跨多块"也被覆盖。
3. **失败**：HTTP 错误、错误帧、缺 ``finish_reason``、坏 JSON、取消，都必须是
   ``error`` 事件，不能是异常。

一个刻意的取舍：断言事件类型与关键字段，**不断言时间戳、时长、完整 partial 序列**。
前者由 ``FakeClock`` 固定（已断言），后者每加一个字段就要重录 golden，收益远小于成本。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest

from pi_ai import (
    AssistantMessage,
    CancelToken,
    DoneEvent,
    ErrorEvent,
    FakeClock,
    ImageContent,
    Model,
    ModelCost,
    OpenAICompatConfig,
    OpenAICompatProvider,
    SimpleStreamOptions,
    StartEvent,
    StreamOptions,
    SystemMessage,
    TextContent,
    ThinkingContent,
    Tool,
    ToolCall,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultMessage,
    TranscriptContext,
    UserMessage,
    build_chat_completions_request,
    convert_messages,
    convert_tools,
)
from pi_ai.providers.openai_compat import MissingApiKeyError

SSE_DIR = Path(__file__).resolve().parents[4] / "fixtures" / "sse"
GOLDEN_DIR = Path(__file__).resolve().parents[4] / "fixtures" / "events"

Handler = Callable[[httpx.Request], httpx.Response]

#: 固定时钟：让 ``timestamp`` 与 ``duration_ms`` 可断言，而不是"大约"。
NOW_MS = 1_700_000_000_000


# ------------------------------------------------------------------------- 夹具


def make_model(**overrides: object) -> Model:
    defaults: dict[str, object] = {
        "id": "deepseek-chat",
        "name": "DeepSeek Chat",
        "api": "openai-completions",
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com/v1",
        "reasoning": False,
        "context_window": 65536,
        "max_tokens": 4096,
        "cost": ModelCost(input=1.0, output=2.0, cache_read=0.1),
    }
    defaults.update(overrides)
    return Model(**defaults)  # type: ignore[arg-type]


CONFIG = OpenAICompatConfig(base_url="https://api.deepseek.com/v1", api_key="sk-test")


def sse_body(name: str) -> bytes:
    return (SSE_DIR / name).read_bytes()


def sse_handler(
    body: bytes,
    *,
    chunk_size: int = 37,
    status: int = 200,
    captured: list[httpx.Request] | None = None,
) -> Handler:
    """把一段 SSE 文本按 ``chunk_size`` 切开流出去，模拟真实网络的分块。"""

    async def stream() -> AsyncIterator[bytes]:
        for start in range(0, len(body), chunk_size):
            yield body[start : start + chunk_size]

    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(request)
        return httpx.Response(
            status, content=stream(), headers={"content-type": "text/event-stream"}
        )

    return handler


def frames(*chunks: object, done: bool = True) -> bytes:
    """按 OpenAI 的 chunk 形状拼一段 SSE，用于临时构造边界场景。"""
    body = b""
    for chunk in chunks:
        body += b"data: " + json.dumps(chunk, ensure_ascii=False).encode() + b"\n\n"
    if done:
        body += b"data: [DONE]\n\n"
    return body


def chunk(
    delta: dict[str, object] | None = None, finish: str | None = None, **extra: object
) -> object:
    data: dict[str, object] = {
        "id": "chatcmpl-test",
        "model": "deepseek-chat",
        "choices": [{"index": 0, "delta": delta or {}, "finish_reason": finish}],
    }
    data.update(extra)
    return data


@pytest.fixture
async def open_provider() -> AsyncIterator[Callable[[Handler], OpenAICompatProvider]]:
    """建 Provider 并保证测试结束时关闭注入的 HTTP 客户端。"""
    clients: list[httpx.AsyncClient] = []

    def factory(handler: Handler, config: OpenAICompatConfig = CONFIG) -> OpenAICompatProvider:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        clients.append(client)
        return OpenAICompatProvider(config, client=client, clock=FakeClock(now=NOW_MS))

    yield factory
    for client in clients:
        await client.aclose()


async def collect(stream: object) -> list[object]:
    async with asyncio.timeout(5):
        return [event async for event in stream]  # type: ignore[attr-defined]


async def run_stream(
    provider: OpenAICompatProvider,
    *,
    model: Model | None = None,
    context: TranscriptContext | None = None,
    options: StreamOptions | None = None,
) -> tuple[list[object], AssistantMessage]:
    stream = provider.stream(model or make_model(), context or user_context(), options)
    events = await collect(stream)
    return events, await stream.result()


def user_context(text: str = "hi") -> TranscriptContext:
    return TranscriptContext(messages=[UserMessage(timestamp=0, content=text)])


def event_types(events: list[object]) -> list[str]:
    return [event.type for event in events]  # type: ignore[attr-defined]


def texts(message: AssistantMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


# ------------------------------------------------------------------------ 文本流


async def test_text_stream_event_sequence(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    provider = open_provider(sse_handler(sse_body("text_basic.sse")))
    events, message = await run_stream(provider)

    assert event_types(events) == [
        "start",
        "text_start",
        "text_delta",
        "text_delta",
        "text_delta",
        "text_end",
        "done",
    ]
    assert texts(message) == "Hello, world"
    assert message.stop_reason == "stop"
    assert message.timestamp == NOW_MS
    assert message.api == "openai-completions"
    assert message.provider == "deepseek"
    assert message.model == "deepseek-chat"
    assert message.response_id == "chatcmpl-9f2c"
    # usage 只在最后一个 chunk 出现：不能在第一块就假定它完整。
    assert message.usage.input == 12
    assert message.usage.output == 4
    assert message.usage.total_tokens == 16


async def test_done_event_carries_the_same_message_as_result(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    provider = open_provider(sse_handler(sse_body("text_basic.sse")))
    events, message = await run_stream(provider)

    terminal = events[-1]
    assert isinstance(terminal, DoneEvent)
    assert terminal.message is message
    assert terminal.reason == "stop"


async def test_empty_content_delta_does_not_create_or_extend_a_block(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    """第一个 chunk 通常带一个空 ``content``：它不能产生 ``text_delta``。"""
    provider = open_provider(sse_handler(sse_body("text_basic.sse")))
    events, _ = await run_stream(provider)

    deltas = [event for event in events if event.type == "text_delta"]
    assert [delta.delta for delta in deltas] == ["Hello", ", ", "world"]  # type: ignore[attr-defined]


async def test_cost_is_computed_from_model_catalog(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    provider = open_provider(sse_handler(sse_body("text_basic.sse")))
    _, message = await run_stream(provider)

    assert message.usage.cost.input == pytest.approx(12 / 1_000_000 * 1.0)
    assert message.usage.cost.output == pytest.approx(4 / 1_000_000 * 2.0)
    assert message.usage.cost.total_from_provider is False


async def test_cache_tokens_are_subtracted_from_input(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    """``prompt_tokens`` 含缓存命中，直接当输入会把成本算两遍。"""
    body = frames(
        chunk({"content": "hi"}),
        chunk(
            {},
            "stop",
            usage={
                "prompt_tokens": 100,
                "completion_tokens": 10,
                "prompt_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 5},
                "completion_tokens_details": {"reasoning_tokens": 3},
            },
        ),
    )
    provider = open_provider(sse_handler(body))
    _, message = await run_stream(provider)

    assert message.usage.cache_read == 60
    assert message.usage.cache_write == 5
    assert message.usage.input == 35
    assert message.usage.output == 10
    assert message.usage.reasoning == 3
    assert message.usage.total_tokens == 110


async def test_deepseek_cache_hit_field_is_understood(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    body = frames(
        chunk({"content": "hi"}),
        chunk(
            {},
            "stop",
            usage={"prompt_tokens": 50, "completion_tokens": 5, "prompt_cache_hit_tokens": 40},
        ),
    )
    provider = open_provider(sse_handler(body))
    _, message = await run_stream(provider)

    assert message.usage.cache_read == 40
    assert message.usage.input == 10


# -------------------------------------------------------------------- 思考内容


async def test_reasoning_content_becomes_a_thinking_block(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    provider = open_provider(sse_handler(sse_body("reasoning.sse")))
    events, message = await run_stream(provider)

    assert event_types(events) == [
        "start",
        "thinking_start",
        "thinking_delta",
        "thinking_delta",
        "text_start",
        "text_delta",
        "thinking_end",
        "text_end",
        "done",
    ]
    thinking = message.content[0]
    assert thinking.type == "thinking"
    # 签名记下"这段思考来自哪个字段"，回传时要用它决定发哪个键。
    assert thinking.thinking_signature == "reasoning_content"  # type: ignore[union-attr]
    assert thinking.thinking == "先看用户的问题"  # type: ignore[union-attr]
    assert texts(message) == "答案是 42"


async def test_reasoning_and_content_in_one_delta_put_thinking_first(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    """LiteLLM 之类的网关会把思考和回答塞进同一个 delta。"""
    body = frames(
        chunk({"reasoning_content": "想一想", "content": "答案"}),
        chunk({}, "stop"),
    )
    provider = open_provider(sse_handler(body))
    _, message = await run_stream(provider)

    assert [block.type for block in message.content] == ["thinking", "text"]


# -------------------------------------------------------------------- 工具调用


def project_tool_events(events: list[object]) -> list[dict[str, object]]:
    """把与工具参数有关的事件压成 golden 里的一行。"""
    projected: list[dict[str, object]] = []
    for event in events:
        if isinstance(event, StartEvent):
            projected.append({"event": "start"})
        elif event.type == "text_start":
            projected.append({"event": "text_start", "content_index": event.content_index})  # type: ignore[attr-defined]
        elif event.type == "text_delta":
            projected.append(
                {
                    "event": "text_delta",
                    "content_index": event.content_index,  # type: ignore[attr-defined]
                    "delta": event.delta,  # type: ignore[attr-defined]
                }
            )
        elif isinstance(event, ToolCallStartEvent):
            block = event.partial.content[event.content_index]
            projected.append(
                {
                    "event": "toolcall_start",
                    "content_index": event.content_index,
                    "arguments": getattr(block, "arguments", None),
                }
            )
        elif isinstance(event, ToolCallDeltaEvent):
            block = event.partial.content[event.content_index]
            projected.append(
                {
                    "event": "toolcall_delta",
                    "content_index": event.content_index,
                    "delta": event.delta,
                    "arguments": getattr(block, "arguments", None),
                }
            )
        elif event.type == "text_end":
            projected.append(
                {
                    "event": "text_end",
                    "content_index": event.content_index,  # type: ignore[attr-defined]
                    "content": event.content,  # type: ignore[attr-defined]
                }
            )
        elif isinstance(event, ToolCallEndEvent):
            projected.append(
                {
                    "event": "toolcall_end",
                    "content_index": event.content_index,
                    "name": event.tool_call.name,
                    "arguments": event.tool_call.arguments,
                    "arguments_error": event.tool_call.arguments_error,
                }
            )
        elif isinstance(event, DoneEvent):
            projected.append({"event": "done", "reason": event.reason})
    return projected


async def test_tool_arguments_grow_across_deltas_and_finalize(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    golden = json.loads((GOLDEN_DIR / "s03_tool_single.json").read_text(encoding="utf-8"))
    provider = open_provider(sse_handler(sse_body("tool_single.sse")))
    events, message = await run_stream(provider)

    assert project_tool_events(events) == golden["expected"]

    call = message.content[-1]
    assert isinstance(call, ToolCall)
    assert call.id == "call_1"
    assert call.name == "read"
    assert call.arguments == {"path": "a.txt", "limit": 10}
    assert call.arguments_error is None
    assert message.stop_reason == "toolUse"


async def test_interleaved_tool_calls_stay_separate(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    provider = open_provider(sse_handler(sse_body("tool_multi.sse")))
    events, message = await run_stream(provider)

    assert len([event for event in events if isinstance(event, ToolCallStartEvent)]) == 2
    assert len([event for event in events if isinstance(event, ToolCallEndEvent)]) == 2
    calls = [block for block in message.content if isinstance(block, ToolCall)]
    assert [call.id for call in calls] == ["call_a", "call_b"]
    assert [call.name for call in calls] == ["read", "write"]
    assert calls[0].arguments == {"path": "a.txt"}
    assert calls[1].arguments == {"path": "b.txt", "content": "x"}


async def test_invalid_arguments_are_reported_not_thrown(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    body = frames(
        chunk(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "call_x",
                        "function": {"name": "read", "arguments": '{"path": '},
                    }
                ]
            }
        ),
        chunk({}, "tool_calls"),
    )
    provider = open_provider(sse_handler(body))
    events, message = await run_stream(provider)

    call = message.content[0]
    assert isinstance(call, ToolCall)
    assert call.arguments == {}
    assert call.arguments_error is not None
    assert "Received arguments" in call.arguments_error
    assert message.stop_reason == "toolUse"
    assert event_types(events)[-1] == "done"


async def test_tool_call_without_arguments_is_valid(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    body = frames(
        chunk({"tool_calls": [{"index": 0, "id": "call_y", "function": {"name": "list_dir"}}]}),
        chunk({}, "tool_calls"),
    )
    provider = open_provider(sse_handler(body))
    _, message = await run_stream(provider)

    call = message.content[0]
    assert isinstance(call, ToolCall)
    assert call.arguments == {}
    assert call.arguments_error is None


# ------------------------------------------------------------------ 停止原因映射


async def test_length_finish_reason(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    provider = open_provider(sse_handler(sse_body("length.sse")))
    events, message = await run_stream(provider)

    assert message.stop_reason == "length"
    assert isinstance(events[-1], DoneEvent)
    assert events[-1].reason == "length"
    assert message.raw_stop_reason == "length"


async def test_content_filter_is_an_error_stop_reason(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    body = frames(chunk({"content": "..."}, "content_filter"))
    provider = open_provider(sse_handler(body))
    events, message = await run_stream(provider)

    assert message.stop_reason == "error"
    assert message.error_message == "Provider finish_reason: content_filter"
    terminal = events[-1]
    assert isinstance(terminal, ErrorEvent)
    assert terminal.reason == "error"


async def test_unknown_finish_reason_is_not_silently_accepted(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    body = frames(chunk({"content": "x"}, "refusal"))
    provider = open_provider(sse_handler(body))
    _, message = await run_stream(provider)

    assert message.stop_reason == "error"
    assert message.error_message == "Provider finish_reason: refusal"


# -------------------------------------------------------------------- 失败路径


async def test_http_429_becomes_an_error_event(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    body = (SSE_DIR / "http_429.json").read_bytes()
    provider = open_provider(lambda request: httpx.Response(429, content=body))
    events, message = await run_stream(provider)

    assert [event.type for event in events] == ["error"]
    assert message.stop_reason == "error"
    assert message.error_message is not None
    assert message.error_message.startswith("429: ")
    assert "Rate limit reached" in message.error_message


async def test_stream_without_finish_reason_fails(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    provider = open_provider(sse_handler(sse_body("incomplete.sse")))
    events, message = await run_stream(provider)

    # 已经流出的内容留在消息里（它可能对排查有用），但终止原因是 error。
    assert texts(message) == "说到一半"
    assert message.stop_reason == "error"
    assert message.error_message == "Stream ended without finish_reason"
    assert isinstance(events[-1], ErrorEvent)


async def test_malformed_lines_are_skipped_and_missing_done_still_completes(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    """坏 JSON 是传输噪声，跳过；``finish_reason`` 才是完成信号。"""
    provider = open_provider(sse_handler(sse_body("malformed.sse"), chunk_size=13))
    events, message = await run_stream(provider)

    assert texts(message) == "还能用"
    assert message.stop_reason == "stop"
    assert isinstance(events[-1], DoneEvent)


async def test_error_chunk_in_a_200_response_fails_the_stream(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    """有的网关用 200 + error 帧报错，必须识别，否则会退化成"没有 finish_reason"。"""
    body = frames(
        {"error": {"message": "context length exceeded", "type": "invalid_request_error"}},
        done=False,
    )
    provider = open_provider(sse_handler(body))
    events, message = await run_stream(provider)

    assert isinstance(events[-1], ErrorEvent)
    assert message.error_message is not None
    assert "context length exceeded" in message.error_message


async def test_done_sentinel_stops_reading_immediately(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    body = (
        frames(chunk({"content": "前半"}), chunk({}, "stop"))
        + b"data: [DONE]\n\n"
        + frames(chunk({"content": "不该出现"}), done=False)
    )
    provider = open_provider(sse_handler(body))
    _, message = await run_stream(provider)

    assert texts(message) == "前半"
    assert message.stop_reason == "stop"


async def test_missing_api_key_is_an_error_event(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    provider = open_provider(sse_handler(b""), OpenAICompatConfig(base_url="https://x/v1"))
    events, message = await run_stream(provider)

    assert [event.type for event in events] == ["error"]
    assert message.error_message is not None
    assert "没有可用的 API Key" in message.error_message
    assert "provider=deepseek" in message.error_message


async def test_stream_simple_raises_missing_api_key_synchronously(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    provider = open_provider(sse_handler(b""), OpenAICompatConfig(base_url="https://x/v1"))
    with pytest.raises(MissingApiKeyError):
        provider.stream_simple(make_model(), user_context())


async def test_authorization_header_counts_as_credentials(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    captured: list[httpx.Request] = []
    config = OpenAICompatConfig(
        base_url="https://proxy.local/v1", headers={"Authorization": "Bearer proxy-token"}
    )
    provider = open_provider(sse_handler(sse_body("text_basic.sse"), captured=captured), config)
    _, message = await run_stream(provider)

    assert message.stop_reason == "stop"
    assert captured[0].headers["authorization"] == "Bearer proxy-token"


def test_stream_requires_a_running_event_loop() -> None:
    provider = OpenAICompatProvider(CONFIG)
    with pytest.raises(RuntimeError, match="事件循环"):
        provider.stream(make_model(), user_context())


# ---------------------------------------------------------------------- 取消


async def test_abort_before_the_first_byte_emits_only_error(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    token = CancelToken()
    token.cancel("user")
    provider = open_provider(sse_handler(sse_body("text_basic.sse")))
    events, message = await run_stream(provider, options=StreamOptions(signal=token))

    assert [event.type for event in events] == ["error"]
    assert message.stop_reason == "aborted"
    assert message.error_message == "Request was aborted"


async def test_abort_after_the_first_delta_keeps_partial_content(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    """取消点必须由测试控制：真实流里生产者比消费者快，靠"读到第一个 delta 再取消"
    是竞态。这里用一道闸门卡住第二个网络块，取消一定发生在它被解析之前。
    """
    token = CancelToken()
    gate = asyncio.Event()

    async def gated_stream() -> AsyncIterator[bytes]:
        yield frames(chunk({"content": "前半"}), done=False)
        await gate.wait()
        yield frames(chunk({}, "stop"))

    provider = open_provider(
        lambda request: httpx.Response(
            200, content=gated_stream(), headers={"content-type": "text/event-stream"}
        )
    )
    stream = provider.stream(make_model(), user_context(), StreamOptions(signal=token))

    seen: list[str] = []
    async for event in stream:
        seen.append(event.type)
        if event.type == "text_delta":
            token.cancel("user")
            gate.set()

    assert seen[-1] == "error"
    assert "text_end" not in seen
    message = await stream.result()
    assert message.stop_reason == "aborted"
    # 已经流出的内容保留：UI 上"取消"不该把已经显示的文字抹掉。
    assert texts(message) == "前半"


# ------------------------------------------------------------------ 请求映射


async def test_request_body_for_a_tool_round_trip(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    captured: list[httpx.Request] = []
    provider = open_provider(sse_handler(sse_body("text_basic.sse"), captured=captured), CONFIG)
    tool = Tool(
        name="read",
        description="读文件",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
    )
    context = TranscriptContext(
        messages=[
            SystemMessage(
                timestamp=0, content="你是助手", sections={"rules": "先读再改"}, tools_added=[tool]
            ),
            UserMessage(timestamp=1, content="看看 a.txt"),
            AssistantMessage(
                timestamp=2,
                content=[
                    TextContent(text="读一下"),
                    ToolCall(id="c1", name="read", arguments={"path": "a.txt"}),
                ],
            ),
            ToolResultMessage(
                timestamp=3,
                tool_call_id="c1",
                tool_name="read",
                content=[TextContent(text="hello")],
            ),
        ]
    )
    await run_stream(provider, context=context)

    request = captured[0]
    assert str(request.url) == "https://api.deepseek.com/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer sk-test"
    payload = json.loads(request.content)
    assert payload == {
        "model": "deepseek-chat",
        "messages": [
            {"role": "system", "content": "你是助手\n\n先读再改"},
            {"role": "user", "content": "看看 a.txt"},
            {
                "role": "assistant",
                "content": "读一下",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"path":"a.txt"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "hello"},
        ],
        "stream": True,
        "stream_options": {"include_usage": True},
        "max_tokens": 4096,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "读文件",
                    "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
                },
            }
        ],
    }


async def test_request_omits_unset_options_and_uses_option_overrides(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    captured: list[httpx.Request] = []
    provider = open_provider(sse_handler(sse_body("text_basic.sse"), captured=captured), CONFIG)
    await run_stream(
        provider,
        options=StreamOptions(temperature=0.1, max_tokens=64, tool_choice="none"),
    )

    payload = json.loads(captured[0].content)
    assert payload["temperature"] == 0.1
    assert payload["max_tokens"] == 64  # 选项优先于 model.max_tokens
    assert payload["tool_choice"] == "none"
    assert "tools" not in payload
    assert "reasoning_effort" not in payload


def test_output_budget_defaults_to_the_model_catalog() -> None:
    """不传 ``max_tokens`` 时请求体用模型目录值：目录是端点承诺的能力。"""
    model = make_model(max_tokens=2_048)
    payload = build_chat_completions_request(model, TranscriptContext(messages=[]), None, CONFIG)
    assert payload["max_tokens"] == 2_048


def test_output_budget_option_overrides_the_catalog() -> None:
    """显式选项优先于目录值：CLI 的 ``--max-tokens`` 靠这条接线生效。"""
    model = make_model(max_tokens=2_048)
    payload = build_chat_completions_request(
        model, TranscriptContext(messages=[]), SimpleStreamOptions(max_tokens=128), CONFIG
    )
    assert payload["max_tokens"] == 128


async def test_include_usage_can_be_turned_off(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    captured: list[httpx.Request] = []
    config = OpenAICompatConfig(
        base_url="https://api.deepseek.com/v1", api_key="sk-test", include_usage=False
    )
    provider = open_provider(sse_handler(sse_body("text_basic.sse"), captured=captured), config)
    await run_stream(provider)

    assert "stream_options" not in json.loads(captured[0].content)


async def test_max_tokens_field_is_configurable(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    captured: list[httpx.Request] = []
    config = OpenAICompatConfig(
        base_url="https://api.openai.com/v1",
        api_key="sk-test",
        max_tokens_field="max_completion_tokens",
    )
    provider = open_provider(sse_handler(sse_body("text_basic.sse"), captured=captured), config)
    await run_stream(provider)

    payload = json.loads(captured[0].content)
    assert payload["max_completion_tokens"] == 4096
    assert "max_tokens" not in payload


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://api.deepseek.com/v1", "https://api.deepseek.com/v1/chat/completions"),
        ("https://api.deepseek.com/v1/", "https://api.deepseek.com/v1/chat/completions"),
        ("http://localhost:8000/chat/completions", "http://localhost:8000/chat/completions"),
    ],
)
async def test_endpoint_is_derived_from_base_url(
    open_provider: Callable[[Handler], OpenAICompatProvider],
    base_url: str,
    expected: str,
) -> None:
    captured: list[httpx.Request] = []
    provider = open_provider(
        sse_handler(sse_body("text_basic.sse"), captured=captured),
        OpenAICompatConfig(base_url=base_url, api_key="sk-test"),
    )
    await run_stream(provider, model=make_model(base_url=""))

    assert str(captured[0].url) == expected


async def test_model_base_url_wins_over_config(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    captured: list[httpx.Request] = []
    provider = open_provider(sse_handler(sse_body("text_basic.sse"), captured=captured), CONFIG)
    await run_stream(provider, model=make_model(base_url="https://other.example/v2"))

    assert str(captured[0].url) == "https://other.example/v2/chat/completions"


# --------------------------------------------------------------- stream_simple


async def test_stream_simple_maps_reasoning_to_reasoning_effort(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    captured: list[httpx.Request] = []
    provider = open_provider(sse_handler(sse_body("text_basic.sse"), captured=captured), CONFIG)
    stream = provider.stream_simple(
        make_model(reasoning=True), user_context(), SimpleStreamOptions(reasoning="high")
    )
    await collect(stream)

    assert json.loads(captured[0].content)["reasoning_effort"] == "high"


@pytest.mark.parametrize("reasoning", [None, "off"])
async def test_stream_simple_without_reasoning_sends_no_effort(
    open_provider: Callable[[Handler], OpenAICompatProvider],
    reasoning: str | None,
) -> None:
    captured: list[httpx.Request] = []
    provider = open_provider(sse_handler(sse_body("text_basic.sse"), captured=captured), CONFIG)
    stream = provider.stream_simple(
        make_model(reasoning=True),
        user_context(),
        SimpleStreamOptions(reasoning=reasoning),  # type: ignore[arg-type]
    )
    await collect(stream)

    assert "reasoning_effort" not in json.loads(captured[0].content)


async def test_reasoning_effort_is_ignored_for_non_reasoning_models(
    open_provider: Callable[[Handler], OpenAICompatProvider],
) -> None:
    captured: list[httpx.Request] = []
    provider = open_provider(sse_handler(sse_body("text_basic.sse"), captured=captured), CONFIG)
    stream = provider.stream_simple(
        make_model(reasoning=False), user_context(), SimpleStreamOptions(reasoning="high")
    )
    await collect(stream)

    assert "reasoning_effort" not in json.loads(captured[0].content)


# ------------------------------------------------------------------ 纯函数级测试


def test_convert_messages_drops_empty_assistant_and_user_messages() -> None:
    """空助手消息（取消导致）与空用户消息都会被服务端拒绝，发之前就该丢。"""
    messages = [
        UserMessage(timestamp=0, content=[TextContent(text="")]),
        AssistantMessage(timestamp=1, content=[]),
        UserMessage(timestamp=2, content="ok"),
    ]
    assert convert_messages(messages) == [{"role": "user", "content": "ok"}]


def test_convert_messages_uses_a_placeholder_for_an_empty_tool_result() -> None:
    message = ToolResultMessage(timestamp=0, tool_call_id="c1", tool_name="noop", content=[])
    assert convert_messages([message]) == [
        {"role": "tool", "tool_call_id": "c1", "content": "(no tool output)"}
    ]


def test_convert_messages_describes_image_only_tool_results() -> None:
    message = ToolResultMessage(
        timestamp=0,
        tool_call_id="c1",
        tool_name="screenshot",
        content=[ImageContent(data="QUJD", mime_type="image/png")],
    )
    assert convert_messages([message])[0]["content"] == "(see attached image)"


def test_convert_messages_does_not_replay_thinking_blocks() -> None:
    """**已知差异（PARITY P-12）**：Pi 会按 Provider 能力把 thinking 回传成
    ``reasoning_content``/``reasoning_details``；S03 一律不回传。

    DeepSeek 文档明确说输入里不要带 ``reasoning_content``；其余端点的要求各不相同，
    那属于 compat 矩阵（S04 之后按需补）。这里固定"不发"，避免悄悄发出被拒的字段。
    """
    message = AssistantMessage(
        timestamp=0,
        content=[
            ThinkingContent(thinking="想一想", thinking_signature="reasoning_content"),
            TextContent(text="答案"),
        ],
    )
    assert convert_messages([message]) == [{"role": "assistant", "content": "答案"}]


def test_convert_tools_defaults_empty_parameters_to_an_object_schema() -> None:
    converted = convert_tools([Tool(name="noargs", description="无参数")])
    assert converted[0]["function"]["parameters"] == {"type": "object", "properties": {}}  # type: ignore[index]


def test_build_request_collapses_mid_conversation_system_messages() -> None:
    context = TranscriptContext(
        messages=[
            SystemMessage(timestamp=0, content="第一段"),
            UserMessage(timestamp=1, content="hi"),
            SystemMessage(timestamp=2, content="第二段", sections={"rules": "别偷懒"}),
        ]
    )
    payload = build_chat_completions_request(make_model(), context, None, CONFIG)

    assert payload["messages"] == [
        {"role": "system", "content": "第一段\n\n第二段\n\n别偷懒"},
        {"role": "user", "content": "hi"},
    ]
