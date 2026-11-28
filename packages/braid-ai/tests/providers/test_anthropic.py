"""Anthropic Messages Provider：请求映射、缓存断点、SSE 事件序列与失败路径。

三组断言：

1. **请求形状**：系统提示词在顶层、工具用 ``input_schema``、工具结果是一条 user 消息里
   的 ``tool_result`` 块、思考块带签名回传、缓存断点落在声明的位置上。
2. **事件序列**：``message_start``/``content_block_*``/``message_delta``/``message_stop``
   翻译成与另外两个适配器一致的 12 类事件。
3. **失败与取消**：错误帧、HTTP 非 2xx、缺 ``message_stop``、块未收尾、等待数据时取消。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from braid_ai import (
    AnthropicConfig,
    AnthropicProvider,
    AssistantMessage,
    CancelToken,
    DoneEvent,
    ErrorEvent,
    FakeClock,
    ImageContent,
    Model,
    ModelCost,
    ProviderError,
    StartEvent,
    StreamOptions,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingContent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    Tool,
    ToolCall,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultMessage,
    TranscriptContext,
    UserMessage,
)
from braid_ai.providers.anthropic import build_anthropic_request

NOW_MS = 1_700_000_000_000
Handler = Callable[[httpx.Request], httpx.Response]


def make_model(**overrides: object) -> Model:
    defaults: dict[str, object] = {
        "id": "claude-sonnet-4-6",
        "name": "Claude",
        "api": "anthropic-messages",
        "provider": "custom",
        "reasoning": True,
        "context_window": 200_000,
        "max_tokens": 8192,
        "cost": ModelCost(input=3.0, output=15.0, cache_read=0.3, cache_write=3.75),
    }
    defaults.update(overrides)
    return Model(**defaults)  # type: ignore[arg-type]


def context(*messages: object) -> TranscriptContext:
    return TranscriptContext(messages=list(messages))  # type: ignore[arg-type]


def frames(*events: object) -> bytes:
    body = b""
    for event in events:
        body += b"data: " + json.dumps(event, ensure_ascii=False).encode() + b"\n\n"
    return body


def event(event_type: str, **fields: object) -> dict[str, object]:
    return {"type": event_type, **fields}


def message_start(
    *,
    input_tokens: int = 25,
    cache_read: int = 0,
    cache_write: int = 0,
    cache_write_1h: int | None = None,
) -> dict[str, object]:
    usage: dict[str, object] = {
        "input_tokens": input_tokens,
        "output_tokens": 1,
        "cache_read_input_tokens": cache_read,
        "cache_creation_input_tokens": cache_write,
    }
    if cache_write_1h is not None:
        usage["cache_creation"] = {
            "ephemeral_5m_input_tokens": cache_write - cache_write_1h,
            "ephemeral_1h_input_tokens": cache_write_1h,
        }
    return event(
        "message_start",
        message={
            "id": "msg-1",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": [],
            "stop_reason": None,
            "usage": usage,
        },
    )


def block_start(index: int, block: dict[str, object]) -> dict[str, object]:
    return event("content_block_start", index=index, content_block=block)


def text_delta(index: int, text: str) -> dict[str, object]:
    return event("content_block_delta", index=index, delta={"type": "text_delta", "text": text})


def block_stop(index: int) -> dict[str, object]:
    return event("content_block_stop", index=index)


def message_delta(stop_reason: str = "end_turn", output_tokens: int = 7) -> dict[str, object]:
    return event(
        "message_delta",
        delta={"stop_reason": stop_reason, "stop_sequence": None},
        usage={"output_tokens": output_tokens},
    )


def message_stop() -> dict[str, object]:
    return event("message_stop")


def sse_handler(
    body: bytes, captured: list[httpx.Request] | None = None, status: int = 200
) -> Handler:
    async def stream() -> AsyncIterator[bytes]:
        for start in range(0, len(body), 37):
            yield body[start : start + 37]

    def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(request)
        return httpx.Response(
            status, content=stream(), headers={"content-type": "text/event-stream"}
        )

    return handler


@pytest.fixture
async def provider_factory() -> AsyncIterator[Callable[[Handler], AnthropicProvider]]:
    clients: list[httpx.AsyncClient] = []

    def factory(handler: Handler) -> AnthropicProvider:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        clients.append(client)
        return AnthropicProvider(
            AnthropicConfig(base_url="https://api.anthropic.com", api_key="sk-ant-test"),
            client=client,
            clock=FakeClock(now=NOW_MS),
            provider_id="custom",
            env_keys=("CUSTOM_API_KEY",),
            models=[make_model()],
        )

    yield factory
    for client in clients:
        await client.aclose()


async def run(
    factory: Callable[[Handler], AnthropicProvider],
    body: bytes,
    *,
    ctx: TranscriptContext | None = None,
    options: StreamOptions | None = None,
    captured: list[httpx.Request] | None = None,
    status: int = 200,
) -> tuple[list[object], AssistantMessage]:
    provider = factory(sse_handler(body, captured=captured, status=status))
    stream = provider.stream(
        make_model(), ctx or context(UserMessage(timestamp=0, content="hi")), options
    )
    async with asyncio.timeout(5):
        events = [item async for item in stream]
    return events, await stream.result()


def types(events: list[object]) -> list[str]:
    return [item.type for item in events]  # type: ignore[attr-defined]


def text_of(message: AssistantMessage) -> str:
    return "".join(block.text for block in message.content if isinstance(block, TextContent))


# ----------------------------------------------------------------- 请求构造


def test_request_shape_maps_system_messages_and_tools() -> None:
    ctx = context(
        SystemMessage(
            timestamp=0,
            content="be terse",
            tools_added=[
                Tool(name="read", description="read a file", parameters={"type": "object"})
            ],
        ),
        UserMessage(timestamp=1, content="hi"),
        AssistantMessage(
            timestamp=2,
            content=[
                ThinkingContent(thinking="plan", thinking_signature="sig-1"),
                TextContent(text="let me read"),
                ToolCall(id="toolu-1", name="read", arguments={"path": "a.txt"}),
            ],
        ),
        ToolResultMessage(
            timestamp=3,
            tool_call_id="toolu-1",
            tool_name="read",
            content=[TextContent(text="body")],
        ),
    )
    payload = build_anthropic_request(
        make_model(),
        ctx,
        StreamOptions(api_key="k", max_tokens=500),
        AnthropicConfig(base_url="https://api.anthropic.com"),
    )

    assert payload["model"] == "claude-sonnet-4-6"
    assert payload["max_tokens"] == 500
    assert payload["stream"] is True
    assert payload["system"] == [{"type": "text", "text": "be terse"}]
    messages = payload["messages"]
    assert messages[0] == {"role": "user", "content": [{"type": "text", "text": "hi"}]}
    assert messages[1] == {
        "role": "assistant",
        "content": [
            {"type": "thinking", "thinking": "plan", "signature": "sig-1"},
            {"type": "text", "text": "let me read"},
            {"type": "tool_use", "id": "toolu-1", "name": "read", "input": {"path": "a.txt"}},
        ],
    }
    assert messages[2] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu-1",
                "content": [{"type": "text", "text": "body"}],
            }
        ],
    }
    assert payload["tools"] == [
        {"name": "read", "description": "read a file", "input_schema": {"type": "object"}}
    ]
    # 配置里没声明断点：一个 cache_control 都不该出现。
    assert "cache_control" not in payload["tools"][0]
    assert "cache_control" not in payload["system"][0]


def test_two_tool_results_merge_into_one_user_message() -> None:
    ctx = context(
        UserMessage(timestamp=0, content="go"),
        AssistantMessage(
            timestamp=1,
            content=[
                ToolCall(id="c1", name="read", arguments={"path": "a"}),
                ToolCall(id="c2", name="read", arguments={"path": "b"}),
            ],
        ),
        ToolResultMessage(
            timestamp=2, tool_call_id="c1", tool_name="read", content=[TextContent(text="A")]
        ),
        ToolResultMessage(
            timestamp=3, tool_call_id="c2", tool_name="read", content=[TextContent(text="B")]
        ),
    )
    payload = build_anthropic_request(
        make_model(), ctx, None, AnthropicConfig(base_url="https://api.anthropic.com")
    )

    messages = payload["messages"]
    assert len(messages) == 3
    assert messages[2]["role"] == "user"
    blocks = messages[2]["content"]
    assert [block["tool_use_id"] for block in blocks] == ["c1", "c2"]


def test_empty_tool_output_and_error_flag() -> None:
    ctx = context(
        ToolResultMessage(
            timestamp=0, tool_call_id="c1", tool_name="bash", content=[], is_error=True
        )
    )
    payload = build_anthropic_request(
        make_model(), ctx, None, AnthropicConfig(base_url="https://api.anthropic.com")
    )

    result = payload["messages"][0]["content"][0]
    assert result["content"] == [{"type": "text", "text": "(no tool output)"}]
    assert result["is_error"] is True


def test_images_use_base64_source() -> None:
    ctx = context(
        UserMessage(timestamp=0, content=[ImageContent(data="AAA", mime_type="image/png")]),
        ToolResultMessage(
            timestamp=1,
            tool_call_id="c1",
            tool_name="read",
            content=[TextContent(text="see"), ImageContent(data="BBB", mime_type="image/jpeg")],
        ),
    )
    payload = build_anthropic_request(
        make_model(), ctx, None, AnthropicConfig(base_url="https://api.anthropic.com")
    )

    # 两条 user 消息（图片、工具结果）合并成一条：连续同角色合并是这一层的规则。
    assert len(payload["messages"]) == 1
    blocks = payload["messages"][0]["content"]
    assert blocks[0] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAA"},
    }
    assert blocks[1]["content"][1]["source"]["media_type"] == "image/jpeg"


def test_redacted_thinking_is_replayed_as_an_opaque_block() -> None:
    ctx = context(
        AssistantMessage(
            timestamp=0,
            content=[ThinkingContent(thinking="", thinking_signature="blob", redacted=True)],
        )
    )
    payload = build_anthropic_request(
        make_model(), ctx, None, AnthropicConfig(base_url="https://api.anthropic.com")
    )

    assert payload["messages"][0]["content"] == [{"type": "redacted_thinking", "data": "blob"}]


# --------------------------------------------------------------- 缓存断点


def test_cache_breakpoints_land_on_tools_system_and_last_message() -> None:
    ctx = context(
        SystemMessage(
            timestamp=0,
            content="be terse",
            tools_added=[Tool(name="read", description="r", parameters={"type": "object"})],
        ),
        UserMessage(timestamp=1, content="hi"),
    )
    payload = build_anthropic_request(
        make_model(),
        ctx,
        None,
        AnthropicConfig(
            base_url="https://api.anthropic.com",
            cache_breakpoints=("tools", "system", "messages"),
        ),
    )

    assert payload["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert payload["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert payload["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}


def test_options_can_narrow_and_disable_the_breakpoints() -> None:
    ctx = context(
        SystemMessage(
            timestamp=0,
            content="be terse",
            tools_added=[Tool(name="read", description="r", parameters={"type": "object"})],
        ),
        UserMessage(timestamp=1, content="hi"),
    )
    config = AnthropicConfig(
        base_url="https://api.anthropic.com", cache_breakpoints=("tools", "system", "messages")
    )

    narrowed = build_anthropic_request(
        make_model(), ctx, StreamOptions(cache_breakpoints=("system",)), config
    )
    assert narrowed["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in narrowed["tools"][-1]
    assert "cache_control" not in narrowed["messages"][-1]["content"][-1]

    disabled = build_anthropic_request(
        make_model(), ctx, StreamOptions(cache_breakpoints=()), config
    )
    assert "cache_control" not in disabled["tools"][-1]
    assert "cache_control" not in disabled["messages"][-1]["content"][-1]


# --------------------------------------------------------------- 思考与工具选择


def test_thinking_budget_follows_the_effort_and_keeps_temperature_out() -> None:
    ctx = context(UserMessage(timestamp=0, content="hi"))
    payload = build_anthropic_request(
        make_model(),
        ctx,
        StreamOptions(reasoning_effort="high", temperature=0.5, max_tokens=16_000),
        AnthropicConfig(base_url="https://api.anthropic.com"),
    )

    assert payload["thinking"] == {"type": "enabled", "budget_tokens": 8192}
    # 开启思考时协议只接受默认温度：两个字段设在一起会被端点以 400 拒绝。
    assert "temperature" not in payload


def test_thinking_is_dropped_when_the_output_budget_cannot_hold_it() -> None:
    ctx = context(UserMessage(timestamp=0, content="hi"))
    payload = build_anthropic_request(
        make_model(),
        ctx,
        StreamOptions(reasoning_effort="high", temperature=0.5, max_tokens=1000),
        AnthropicConfig(base_url="https://api.anthropic.com"),
    )

    assert "thinking" not in payload
    assert payload["temperature"] == 0.5


def test_thinking_is_not_sent_to_a_model_without_reasoning() -> None:
    ctx = context(UserMessage(timestamp=0, content="hi"))
    payload = build_anthropic_request(
        make_model(reasoning=False),
        ctx,
        StreamOptions(reasoning_effort="high"),
        AnthropicConfig(base_url="https://api.anthropic.com"),
    )

    assert "thinking" not in payload


def test_tool_choice_is_translated_to_the_anthropic_vocabulary() -> None:
    ctx = context(UserMessage(timestamp=0, content="hi"))
    config = AnthropicConfig(base_url="https://api.anthropic.com")

    assert build_anthropic_request(
        make_model(), ctx, StreamOptions(tool_choice="required"), config
    )["tool_choice"] == {"type": "any"}
    assert build_anthropic_request(make_model(), ctx, StreamOptions(tool_choice="none"), config)[
        "tool_choice"
    ] == {"type": "none"}
    assert build_anthropic_request(
        make_model(),
        ctx,
        StreamOptions(tool_choice={"type": "function", "function": {"name": "read"}}),
        config,
    )["tool_choice"] == {"type": "tool", "name": "read"}


def test_unknown_tool_choice_is_rejected() -> None:
    ctx = context(UserMessage(timestamp=0, content="hi"))
    with pytest.raises(ProviderError, match="tool_choice"):
        build_anthropic_request(
            make_model(),
            ctx,
            StreamOptions(tool_choice={"type": "mystery"}),
            AnthropicConfig(base_url="https://api.anthropic.com"),
        )


# ----------------------------------------------------------------- 响应消费


async def test_text_stream_maps_to_unified_events(provider_factory: object) -> None:
    body = frames(
        message_start(input_tokens=25, cache_read=20, cache_write=5),
        event("ping"),
        block_start(0, {"type": "text", "text": ""}),
        text_delta(0, "Hello "),
        text_delta(0, "world"),
        block_stop(0),
        message_delta(output_tokens=9),
        message_stop(),
    )
    captured: list[httpx.Request] = []
    events, message = await run(provider_factory, body, captured=captured)  # type: ignore[arg-type]

    assert captured[0].url.path == "/v1/messages"
    assert captured[0].headers["x-api-key"] == "sk-ant-test"
    assert captured[0].headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in captured[0].headers
    assert types(events) == ["start", "text_start", "text_delta", "text_delta", "text_end", "done"]
    assert isinstance(events[0], StartEvent)
    assert isinstance(events[1], TextStartEvent)
    assert isinstance(events[2], TextDeltaEvent) and events[2].delta == "Hello "
    assert isinstance(events[4], TextEndEvent) and events[4].content == "Hello world"
    assert isinstance(events[-1], DoneEvent) and events[-1].reason == "stop"
    assert text_of(message) == "Hello world"
    assert message.response_id == "msg-1"
    # Anthropic 的 input_tokens 不含缓存部分，四个分量直接相加就是总量。
    assert message.usage.input == 25
    assert message.usage.cache_read == 20
    assert message.usage.cache_write == 5
    assert message.usage.output == 9
    assert message.usage.total_tokens == 59
    assert message.usage.cost.total_from_provider is False


async def test_cache_creation_is_split_into_the_one_hour_bucket(
    provider_factory: object,
) -> None:
    body = frames(
        message_start(input_tokens=10, cache_write=8, cache_write_1h=6),
        block_start(0, {"type": "text", "text": ""}),
        text_delta(0, "ok"),
        block_stop(0),
        message_delta(),
        message_stop(),
    )
    _events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert message.usage.cache_write == 8
    assert message.usage.cache_write_1h == 6


async def test_thinking_signature_is_kept_on_the_block(provider_factory: object) -> None:
    body = frames(
        message_start(),
        block_start(0, {"type": "thinking", "thinking": ""}),
        event("content_block_delta", index=0, delta={"type": "thinking_delta", "thinking": "思考"}),
        event(
            "content_block_delta", index=0, delta={"type": "signature_delta", "signature": "sig-9"}
        ),
        block_stop(0),
        block_start(1, {"type": "text", "text": ""}),
        text_delta(1, "answer"),
        block_stop(1),
        message_delta(),
        message_stop(),
    )
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events)[:3] == ["start", "thinking_start", "thinking_delta"]
    assert isinstance(events[2], ThinkingDeltaEvent) and events[2].delta == "思考"
    assert isinstance(events[3], ThinkingEndEvent)
    assert isinstance(message.content[0], ThinkingContent)
    assert message.content[0].thinking == "思考"
    assert message.content[0].thinking_signature == "sig-9"


async def test_redacted_thinking_becomes_a_redacted_block(provider_factory: object) -> None:
    body = frames(
        message_start(),
        block_start(0, {"type": "redacted_thinking", "data": "opaque"}),
        block_stop(0),
        message_delta(),
        message_stop(),
    )
    _events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    block = message.content[0]
    assert isinstance(block, ThinkingContent)
    assert block.redacted is True
    assert block.thinking_signature == "opaque"


async def test_tool_use_streams_arguments(provider_factory: object) -> None:
    body = frames(
        message_start(),
        block_start(0, {"type": "tool_use", "id": "toolu-1", "name": "read", "input": {}}),
        event(
            "content_block_delta",
            index=0,
            delta={"type": "input_json_delta", "partial_json": '{"path":'},
        ),
        event(
            "content_block_delta",
            index=0,
            delta={"type": "input_json_delta", "partial_json": ' "a.txt"}'},
        ),
        block_stop(0),
        message_delta(stop_reason="tool_use"),
        message_stop(),
    )
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events) == [
        "start",
        "toolcall_start",
        "toolcall_delta",
        "toolcall_delta",
        "toolcall_end",
        "done",
    ]
    assert isinstance(events[1], ToolCallStartEvent)
    end = events[4]
    assert isinstance(end, ToolCallEndEvent)
    assert end.tool_call.id == "toolu-1"
    assert end.tool_call.arguments == {"path": "a.txt"}
    assert isinstance(events[-1], DoneEvent) and events[-1].reason == "toolUse"
    assert isinstance(message.content[0], ToolCall)


async def test_max_tokens_becomes_length(provider_factory: object) -> None:
    body = frames(
        message_start(),
        block_start(0, {"type": "text", "text": ""}),
        text_delta(0, "半截"),
        block_stop(0),
        message_delta(stop_reason="max_tokens", output_tokens=8192),
        message_stop(),
    )
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    done = events[-1]
    assert isinstance(done, DoneEvent) and done.reason == "length"
    assert message.stop_reason == "length"
    assert message.raw_stop_reason == "max_tokens"


async def test_refusal_and_pause_turn_stay_errors(provider_factory: object) -> None:
    for reason in ("refusal", "pause_turn"):
        body = frames(
            message_start(),
            block_start(0, {"type": "text", "text": ""}),
            text_delta(0, "x"),
            block_stop(0),
            message_delta(stop_reason=reason),
            message_stop(),
        )
        events, message = await run(provider_factory, body)  # type: ignore[arg-type]

        assert types(events)[-1] == "error"
        assert message.stop_reason == "error"
        assert reason in (message.error_message or "")


async def test_error_frame_becomes_an_error_event(provider_factory: object) -> None:
    body = frames(
        message_start(),
        event("error", error={"type": "overloaded_error", "message": "try later"}),
    )
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events) == ["start", "error"]
    assert isinstance(events[-1], ErrorEvent)
    assert message.stop_reason == "error"
    assert "overloaded_error" in (message.error_message or "")
    assert "try later" in (message.error_message or "")


async def test_http_error_becomes_an_error_event(provider_factory: object) -> None:
    events, message = await run(provider_factory, b'{"error":{}}', status=429)  # type: ignore[arg-type]

    assert types(events) == ["error"]
    assert message.stop_reason == "error"
    assert "429" in (message.error_message or "")


async def test_missing_message_stop_is_an_error(provider_factory: object) -> None:
    body = frames(
        message_start(),
        block_start(0, {"type": "text", "text": ""}),
        text_delta(0, "half"),
        block_stop(0),
        message_delta(),
    )
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events)[-1] == "error"
    assert "message_stop" in (message.error_message or "")


async def test_unfinished_content_block_is_an_error(provider_factory: object) -> None:
    """块没收到 ``content_block_stop``：参数可能只有半截，不能交给工具执行。"""
    body = frames(
        message_start(),
        block_start(0, {"type": "tool_use", "id": "toolu-1", "name": "read", "input": {}}),
        event(
            "content_block_delta",
            index=0,
            delta={"type": "input_json_delta", "partial_json": '{"path": "a'},
        ),
        message_delta(stop_reason="tool_use"),
        message_stop(),
    )
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events)[-1] == "error"
    assert "content_block_stop" in (message.error_message or "")


async def test_missing_api_key_fails_synchronously_on_the_simple_entry() -> None:
    provider = AnthropicProvider(
        AnthropicConfig(base_url="https://api.anthropic.com"),
        clock=FakeClock(now=NOW_MS),
        provider_id="custom",
        env_keys=(),
    )
    with pytest.raises(Exception, match="API Key"):
        provider.stream_simple(make_model(), context(UserMessage(timestamp=0, content="hi")))


# ------------------------------------------------------------------- 取消


async def test_cancel_while_waiting_for_data_does_not_wait_for_the_read_timeout(
    provider_factory: object,
) -> None:
    """端点连上了却一个字节都不发：取消必须在读超时之前生效。

    直写 ``async for`` 的取消点只在"读到下一帧之后"，300 秒的读超时会让 Ctrl+C
    之后一直等下去。这里用一个永不产出的流，断言取消在几百毫秒内生效。
    """
    token = CancelToken()

    async def silent() -> AsyncIterator[bytes]:
        await asyncio.sleep(30)
        yield b""  # pragma: no cover - 取消先到，这一行不会执行

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=silent(), headers={"content-type": "text/event-stream"})

    provider = provider_factory(handler)  # type: ignore[operator]
    stream = provider.stream(
        make_model(),
        context(UserMessage(timestamp=0, content="hi")),
        StreamOptions(signal=token),
    )

    async def cancel_soon() -> None:
        await asyncio.sleep(0.05)
        token.cancel("user interrupt")

    canceller = asyncio.create_task(cancel_soon())
    async with asyncio.timeout(5):
        events = [item async for item in stream]
    await canceller

    assert types(events) == ["start", "error"]
    error = events[-1]
    assert isinstance(error, ErrorEvent)
    assert error.reason == "aborted"
    assert error.error.stop_reason == "aborted"


async def test_closing_the_stream_stops_the_request(provider_factory: object) -> None:
    """消费者提前退出：``aclose()`` 之后生产者不再产出，请求随之中断。"""

    async def endless() -> AsyncIterator[bytes]:
        yield b'data: {"type": "message_start", "message": {"id": "m", "usage": {}}}\n\n'
        await asyncio.sleep(30)
        yield b""  # pragma: no cover

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=endless(), headers={"content-type": "text/event-stream"})

    provider = provider_factory(handler)  # type: ignore[operator]
    stream = provider.stream(make_model(), context(UserMessage(timestamp=0, content="hi")))

    async with asyncio.timeout(5):
        async for event in stream:
            assert isinstance(event, StartEvent)
            break
        await stream.aclose()

    # 生产任务已被取消：不会再有事件，也没有最终结果。
    assert stream.closed
    assert [item async for item in stream] == []
