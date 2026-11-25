"""OpenAI Responses Provider：请求映射、SSE 事件序列与失败路径。

Responses API 的帧形状与 chat/completions 完全不同（``response.output_item.added``、
``response.output_text.delta``、``response.completed``），所以这里断言的是"翻译之后
对外仍是一模一样的统一事件序列"，而不是复用 completion 的 golden。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from braid_ai import (
    AssistantMessage,
    DoneEvent,
    ErrorEvent,
    FakeClock,
    Model,
    ModelCost,
    OpenAICompatConfig,
    StartEvent,
    StreamOptions,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingContent,
    Tool,
    ToolCall,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultMessage,
    TranscriptContext,
    UserMessage,
)
from braid_ai.providers.openai_responses import (
    OpenAIResponsesProvider,
    build_responses_request,
    convert_responses_input,
)

NOW_MS = 1_700_000_000_000
Handler = Callable[[httpx.Request], httpx.Response]


def make_model(**overrides: object) -> Model:
    defaults: dict[str, object] = {
        "id": "gpt-6.1-sol",
        "name": "GPT",
        "api": "openai-responses",
        "provider": "custom",
        "reasoning": True,
        "context_window": 100_000,
        "max_tokens": 1000,
        "cost": ModelCost(input=1.0, output=2.0),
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


def created(response_id: str = "resp-1", model: str = "gpt-6.1-sol") -> dict[str, object]:
    return event(
        "response.created",
        response={"id": response_id, "model": model, "status": "in_progress", "output": []},
    )


def completed(
    *,
    input_tokens: int = 10,
    output_tokens: int = 4,
    cached: int = 2,
    status: str = "completed",
    output: list[object] | None = None,
) -> dict[str, object]:
    return event(
        "response.completed",
        response={
            "id": "resp-1",
            "status": status,
            "output": output or [],
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "input_tokens_details": {"cached_tokens": cached},
                "output_tokens_details": {"reasoning_tokens": 1},
            },
        },
    )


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
async def provider_factory() -> AsyncIterator[Callable[[Handler], OpenAIResponsesProvider]]:
    clients: list[httpx.AsyncClient] = []

    def factory(handler: Handler) -> OpenAIResponsesProvider:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        clients.append(client)
        return OpenAIResponsesProvider(
            OpenAICompatConfig(base_url="https://api.openai.com/v1", api_key="sk-test"),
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
    factory: Callable[[Handler], OpenAIResponsesProvider],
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


def test_request_shape_and_input_conversion() -> None:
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
            api="openai-responses",
            provider="custom",
            model="gpt-6.1-sol",
            content=[ToolCall(id="call-1", name="read", arguments={"path": "a.txt"})],
        ),
        ToolResultMessage(
            timestamp=3, tool_call_id="call-1", tool_name="read", content=[TextContent(text="body")]
        ),
    )
    payload = build_responses_request(
        make_model(),
        ctx,
        StreamOptions(api_key="k", max_tokens=500, reasoning_effort="high"),
        OpenAICompatConfig(base_url="https://api.openai.com/v1"),
    )

    assert payload["stream"] is True
    assert payload["model"] == "gpt-6.1-sol"
    assert payload["max_output_tokens"] == 500
    assert payload["reasoning"] == {"effort": "high"}
    items = payload["input"]
    assert items[0] == {"role": "system", "content": "be terse"}
    assert items[1] == {"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    assert items[2]["content"][0]["type"] == "function_call"
    assert items[2]["content"][0]["call_id"] == "call-1"
    assert items[3] == {"type": "function_call_output", "call_id": "call-1", "output": "body"}
    assert payload["tools"][0] == {
        "type": "function",
        "name": "read",
        "description": "read a file",
        "parameters": {"type": "object"},
    }


def test_convert_responses_input_handles_image() -> None:
    from braid_ai import ImageContent

    items = convert_responses_input(
        [UserMessage(timestamp=0, content=[ImageContent(data="AAA", mime_type="image/png")])]
    )
    assert items == [
        {
            "role": "user",
            "content": [{"type": "input_image", "image_url": "data:image/png;base64,AAA"}],
        }
    ]


# ----------------------------------------------------------------- 响应消费


async def test_text_stream_maps_to_unified_events(provider_factory: object) -> None:
    body = frames(
        created(),
        event(
            "response.output_item.added",
            item={"type": "message", "role": "assistant", "id": "msg-1", "content": []},
        ),
        event("response.output_text.delta", item_id="msg-1", delta="Hello "),
        event("response.output_text.delta", item_id="msg-1", delta="world"),
        event("response.output_text.done", item_id="msg-1", text="Hello world"),
        completed(),
    )
    captured: list[httpx.Request] = []
    events, message = await run(provider_factory, body, captured=captured)  # type: ignore[arg-type]

    assert captured[0].url.path == "/v1/responses"
    assert captured[0].headers["authorization"] == "Bearer sk-test"
    assert types(events) == ["start", "text_start", "text_delta", "text_delta", "text_end", "done"]
    assert isinstance(events[0], StartEvent)
    assert isinstance(events[1], TextStartEvent)
    assert isinstance(events[2], TextDeltaEvent) and events[2].delta == "Hello "
    assert isinstance(events[4], TextEndEvent) and events[4].content == "Hello world"
    assert isinstance(events[-1], DoneEvent) and events[-1].reason == "stop"
    assert text_of(message) == "Hello world"
    assert message.usage.input == 8  # 10 - 2 cached
    assert message.usage.output == 4
    assert message.usage.cache_read == 2
    assert message.usage.reasoning == 1


async def test_reasoning_precedes_text(provider_factory: object) -> None:
    body = frames(
        created(),
        event(
            "response.output_item.added", item={"type": "reasoning", "id": "rs-1", "summary": []}
        ),
        event("response.reasoning_summary_text.delta", item_id="rs-1", delta="think"),
        event(
            "response.output_item.added",
            item={"type": "message", "role": "assistant", "id": "msg-1", "content": []},
        ),
        event("response.output_text.delta", item_id="msg-1", delta="answer"),
        completed(),
    )
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events)[:4] == ["start", "thinking_start", "thinking_delta", "text_start"]
    assert [type(block).__name__ for block in message.content] == ["ThinkingContent", "TextContent"]
    assert isinstance(message.content[0], ThinkingContent)
    assert message.content[0].thinking == "think"


async def test_tool_call_maps_to_tool_use(provider_factory: object) -> None:
    body = frames(
        created(),
        event(
            "response.output_item.added",
            item={
                "type": "function_call",
                "id": "fc-1",
                "call_id": "call-7",
                "name": "read",
                "arguments": "",
            },
        ),
        event("response.function_call_arguments.delta", item_id="fc-1", delta='{"path":'),
        event("response.function_call_arguments.delta", item_id="fc-1", delta='"x.txt"}'),
        event(
            "response.output_item.done",
            item={
                "type": "function_call",
                "id": "fc-1",
                "call_id": "call-7",
                "name": "read",
                "arguments": '{"path":"x.txt"}',
            },
        ),
        completed(output=[{"type": "function_call", "call_id": "call-7"}]),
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
    end = events[-2]
    assert isinstance(end, ToolCallEndEvent)
    assert end.tool_call.id == "call-7"
    assert end.tool_call.name == "read"
    assert end.tool_call.arguments == {"path": "x.txt"}
    assert isinstance(events[-1], DoneEvent) and events[-1].reason == "toolUse"
    assert isinstance(message.content[0], ToolCall)


async def test_http_error_becomes_error_event(provider_factory: object) -> None:
    events, message = await run(provider_factory, b"", status=500)  # type: ignore[arg-type]

    assert types(events) == ["error"]
    assert isinstance(events[0], ErrorEvent)
    assert message.stop_reason == "error"
    assert "500" in (message.error_message or "")


async def test_failed_response_becomes_error_event(provider_factory: object) -> None:
    body = frames(
        created(),
        event("response.failed", response={"id": "resp-1", "error": {"message": "quota"}}),
    )
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events) == ["start", "error"]
    assert message.stop_reason == "error"
    assert "quota" in (message.error_message or "")


async def test_missing_completed_is_an_error(provider_factory: object) -> None:
    body = frames(created(), event("response.output_text.delta", item_id="msg-1", delta="partial"))
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events)[-1] == "error"
    assert "response.completed" in (message.error_message or "")


# --------------------------------------------------------------- 输出截断语义


def incomplete(
    *,
    reason: object = "max_output_tokens",
    output_tokens: int = 1000,
    input_tokens: int = 12,
) -> dict[str, object]:
    return event(
        "response.incomplete",
        response={
            "id": "resp-1",
            "status": "incomplete",
            "incomplete_details": {"reason": reason},
            "output": [],
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        },
    )


async def test_output_limit_incomplete_becomes_length(provider_factory: object) -> None:
    """被 ``max_output_tokens`` 截断是可恢复的终止，不是网络错误。

    会话层只对 ``stop_reason == "length"`` 走续跑路径；把它当错误抛出会让一次
    正常的"输出太长"变成一次失败重试。
    """
    body = frames(
        created(),
        event("response.output_text.delta", item_id="msg-1", delta="一半的回"),
        incomplete(),
    )
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events) == ["start", "text_start", "text_delta", "text_end", "done"]
    done = events[-1]
    assert isinstance(done, DoneEvent)
    assert done.reason == "length"
    assert message.stop_reason == "length"
    assert message.raw_stop_reason == "incomplete"
    assert text_of(message) == "一半的回"
    # 截断的那次响应同样带着用量：它照样花钱，统计不能少这一笔。
    assert message.usage.output == 1000


async def test_incomplete_from_a_completed_status_frame_is_honoured(
    provider_factory: object,
) -> None:
    """有的端点把截断塞进 ``response.completed`` 帧，靠 ``status`` 表达。"""
    body = frames(
        created(),
        event(
            "response.completed",
            response={
                "id": "resp-1",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [],
            },
        ),
    )
    _events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert message.stop_reason == "length"


async def test_incomplete_for_another_reason_stays_an_error(provider_factory: object) -> None:
    """``content_filter`` 之类的截断不可恢复：报出来，不要伪装成"续跑就行"。"""
    body = frames(created(), incomplete(reason="content_filter"))
    events, message = await run(provider_factory, body)  # type: ignore[arg-type]

    assert types(events) == ["start", "error"]
    assert message.stop_reason == "error"
    assert "content_filter" in (message.error_message or "")
