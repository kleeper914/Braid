"""OpenAI Responses Provider：把 ``/responses`` 的 SSE 归一化成统一事件协议。

与 :mod:`braid_ai.providers.openai_compat` 的分工：那边吃 ``choices[0].delta``，这边吃
``response.output_item.*`` / ``response.output_text.delta`` / ``response.completed``。
两者对外吐同一套 12 种事件，所以会话层、转录与界面都不需要知道端点说的是哪套协议。

请求侧一个容易踩的差别：Responses 用 ``input`` 而不是 ``messages``，工具调用用
``call_id`` 而不是 ``id``，工具结果是一条 ``function_call_output`` 项而不是
``role="tool"`` 的消息。输出预算字段是 ``max_output_tokens``。这些都是请求形状，
拼错了服务端不会报"字段不存在"，只会把它忽略掉然后按默认值回答。

完成信号取 ``response.completed``（对应 completion 侧的 ``finish_reason``），
``[DONE]`` 只当传输结束。缺了它一律当错误——半截回答比一条错误更危险。

``response.incomplete`` 不是错误的一种：它说的是"停下来了，但没说完"。
``incomplete_details.reason`` 为 ``max_output_tokens`` 时映射成 ``length``，
交给会话层决定续跑；其余取值（内容过滤、拒答）仍然报错，因为重试也不会有结果。
"""

from __future__ import annotations

import copy
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import cast

import httpx

from braid_ai.cancel import CancelToken, iter_until_cancelled
from braid_ai.event_stream import AssistantMessageEventStream
from braid_ai.providers.openai_compat import (
    DEFAULT_TIMEOUT,
    Aborted,
    OpenAICompatConfig,
    OpenAICompatProvider,
    ProviderError,
    ToolCallState,
    ToolCallStreams,
    apply_cost,
    as_int,
    cancelled,
    decode_chunk,
    format_http_error,
)
from braid_ai.sse import iter_sse_payloads
from braid_ai.streaming_json import ToolCallArgumentsStream
from braid_ai.transcript import collapse_system_messages, get_current_tools
from braid_ai.types import (
    AssistantMessage,
    DoneEvent,
    ImageContent,
    JsonValue,
    Message,
    Model,
    StartEvent,
    StreamOptions,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    TextStartEvent,
    ThinkingContent,
    ThinkingDeltaEvent,
    ThinkingStartEvent,
    Tool,
    ToolCall,
    ToolCallDeltaEvent,
    ToolCallStartEvent,
    ToolResultMessage,
    TranscriptContext,
    Usage,
    UserMessage,
)
from braid_ai.utils.json import json_text
from braid_ai.wire import system_message_text

#: Responses 的工具输出没有单独的字段，用这一段代替空内容。
_NO_TOOL_OUTPUT = "(no tool output)"
_IMAGE_PLACEHOLDER = "(see attached image)"


class OpenAIResponsesProvider(OpenAICompatProvider):
    """``POST /responses`` 的适配器。

    继承 :class:`OpenAICompatProvider` 只复用与协议无关的部分：流容器、后台任务、
    凭证解析、请求头与内容块收尾。请求构造和 SSE 消费全部重写——两套协议的字段
    没有一行是共用的，硬抽公共层反而会把差异藏起来。
    """

    async def _pump(
        self,
        stream: AssistantMessageEventStream,
        output: AssistantMessage,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None,
    ) -> None:
        signal = options.signal if options is not None else None
        if cancelled(signal):
            raise Aborted
        api_key = self._resolve_api_key(model, options)
        payload = build_responses_request(model, context, options, self._config)
        headers = self._headers(api_key, options)
        url = _responses_endpoint(model, self._config)
        client = (
            self._client if self._client is not None else httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)
        )
        owns_client = self._client is None
        try:
            async with client.stream("POST", url, json=payload, headers=headers) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise ProviderError(
                        format_http_error(response.status_code, body), status=response.status_code
                    )
                stream.push(StartEvent(partial=copy.deepcopy(output)))
                await self._consume(stream, output, model, response.aiter_bytes(), signal)
        finally:
            if owns_client:
                await client.aclose()

    async def _consume(
        self,
        stream: AssistantMessageEventStream,
        output: AssistantMessage,
        model: Model,
        chunks: AsyncIterator[bytes],
        signal: CancelToken | None,
    ) -> None:
        blocks = output.content
        text_index: int | None = None
        thinking_index: int | None = None
        text_block: TextContent | None = None
        thinking_block: ThinkingContent | None = None
        tool_calls = ToolCallStreams()
        by_item_id: dict[str, ToolCallState] = {}
        completed = False
        hit_output_limit = False

        # 显式关闭：异常退出不会自动收尾这个生成器，它内部的读取任务留在后台。
        payloads = iter_until_cancelled(iter_sse_payloads(chunks), signal)
        try:
            async for payload in payloads:
                if cancelled(signal):
                    raise Aborted
                frame = decode_chunk(payload)
                event_type = frame.get("type")
                if not isinstance(event_type, str):
                    continue

                if event_type == "response.created" or event_type == "response.in_progress":
                    response = frame.get("response")
                    if isinstance(response, dict):
                        response_id = response.get("id")
                        if isinstance(response_id, str) and response_id:
                            output.response_id = response_id
                        response_model = response.get("model")
                        if isinstance(response_model, str) and response_model:
                            output.response_model = response_model
                    continue

                if event_type == "response.output_item.added":
                    item = frame.get("item")
                    if isinstance(item, dict):
                        item_type = item.get("type")
                        if item_type == "function_call":
                            created = _open_tool_call(item, by_item_id)
                            created.content_index = len(blocks)
                            blocks.append(created.block)
                            tool_calls.register(created, index=None, call_id=created.block.id)
                            stream.push(
                                ToolCallStartEvent(
                                    content_index=created.content_index,
                                    partial=copy.deepcopy(output),
                                )
                            )
                        elif item_type == "reasoning" and thinking_block is None:
                            thinking_index = len(blocks)
                            thinking_block = ThinkingContent(thinking_signature="responses")
                            blocks.append(thinking_block)
                            stream.push(
                                ThinkingStartEvent(
                                    content_index=thinking_index, partial=copy.deepcopy(output)
                                )
                            )
                    continue

                if event_type == "response.reasoning_summary_text.delta":
                    delta = frame.get("delta")
                    if isinstance(delta, str) and delta:
                        if thinking_block is None:
                            thinking_index = len(blocks)
                            thinking_block = ThinkingContent(thinking_signature="responses")
                            blocks.append(thinking_block)
                            stream.push(
                                ThinkingStartEvent(
                                    content_index=thinking_index, partial=copy.deepcopy(output)
                                )
                            )
                        thinking_block.thinking += delta
                        stream.push(
                            ThinkingDeltaEvent(
                                content_index=cast("int", thinking_index),
                                delta=delta,
                                partial=copy.deepcopy(output),
                            )
                        )
                    continue

                if event_type == "response.output_text.delta":
                    delta = frame.get("delta")
                    if isinstance(delta, str) and delta:
                        if text_block is None:
                            text_index = len(blocks)
                            text_block = TextContent()
                            blocks.append(text_block)
                            stream.push(
                                TextStartEvent(
                                    content_index=text_index, partial=copy.deepcopy(output)
                                )
                            )
                        text_block.text += delta
                        stream.push(
                            TextDeltaEvent(
                                content_index=cast("int", text_index),
                                delta=delta,
                                partial=copy.deepcopy(output),
                            )
                        )
                    continue

                if event_type == "response.output_text.done":
                    text = frame.get("text")
                    if isinstance(text, str) and text_block is not None:
                        text_block.text = text
                    continue

                if event_type == "response.function_call_arguments.delta":
                    item_id = frame.get("item_id")
                    delta = frame.get("delta")
                    state = by_item_id.get(item_id) if isinstance(item_id, str) else None
                    if state is not None and isinstance(delta, str):
                        state.block.arguments = state.arguments.append(delta)
                        stream.push(
                            ToolCallDeltaEvent(
                                content_index=state.content_index,
                                delta=delta,
                                partial=copy.deepcopy(output),
                            )
                        )
                    continue

                if event_type == "response.output_item.done":
                    item = frame.get("item")
                    if isinstance(item, dict) and item.get("type") == "function_call":
                        item_id = item.get("id")
                        state = by_item_id.get(item_id) if isinstance(item_id, str) else None
                        if state is not None:
                            raw_arguments = item.get("arguments")
                            if isinstance(raw_arguments, str) and not state.arguments.text:
                                # 有的端点不发逐字 delta，只在 item.done 里给完整参数。
                                state.arguments.append(raw_arguments)
                    continue

                if event_type == "response.completed" or event_type == "response.incomplete":
                    response = frame.get("response")
                    if not isinstance(response, dict):
                        continue
                    response_id = response.get("id")
                    if isinstance(response_id, str) and response_id:
                        output.response_id = response_id
                    raw_usage = response.get("usage")
                    if isinstance(raw_usage, dict):
                        output.usage = _parse_responses_usage(raw_usage, model)
                    status = response.get("status")
                    if status == "incomplete" or event_type == "response.incomplete":
                        # 截断不等于失败。``max_output_tokens`` 是"输出预算用完了"，
                        # 会话层按 ``length`` 决定要不要让模型接着说完。
                        truncated_reason = _incomplete_reason(response)
                        if truncated_reason != "max_output_tokens":
                            raise ProviderError(f"Responses API incomplete: {truncated_reason}")
                        completed = True
                        hit_output_limit = True
                    elif status == "completed":
                        completed = True
                    else:
                        raise ProviderError(f"Responses API status: {status}")
                    continue

                if event_type in ("response.failed", "response.error", "error"):
                    raise ProviderError(_error_message(frame))
        finally:
            await payloads.aclose()

        self._finish_blocks(stream, output, tool_calls)
        if cancelled(signal):
            raise Aborted
        if not completed:
            raise ProviderError("Stream ended without response.completed")
        reason = (
            "length"
            if hit_output_limit
            else "toolUse"
            if any(isinstance(block, ToolCall) for block in output.content)
            else "stop"
        )
        output.raw_stop_reason = "incomplete" if hit_output_limit else "completed"
        output.stop_reason = reason
        stream.push(DoneEvent(reason=reason, message=output))
        stream.end(output)


def _open_tool_call(
    item: Mapping[str, JsonValue], by_item_id: dict[str, ToolCallState]
) -> ToolCallState:
    """建一条工具调用的状态。块由调用方追加，顺序即 content_index。"""
    call_id = item.get("call_id")
    if not isinstance(call_id, str) or not call_id:
        item_id = item.get("id")
        call_id = item_id if isinstance(item_id, str) else ""
    name = item.get("name")
    state = ToolCallState(
        content_index=0,
        block=ToolCall(id=call_id, name=name if isinstance(name, str) else ""),
        arguments=ToolCallArgumentsStream(),
    )
    item_id = item.get("id")
    if isinstance(item_id, str) and item_id:
        by_item_id[item_id] = state
    return state


def _incomplete_reason(response: Mapping[str, JsonValue]) -> str:
    """``incomplete`` 的原因。缺字段时返回一句能读的兜底，而不是空串。"""
    details = response.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    return reason if isinstance(reason, str) and reason else "unknown reason"


def _error_message(frame: Mapping[str, JsonValue]) -> str:
    response = frame.get("response")
    error = frame.get("error")
    if isinstance(response, dict) and isinstance(response.get("error"), dict):
        error = response["error"]
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str) and message:
            return message
    return f"Responses API {frame.get('type')}"


def _parse_responses_usage(raw: Mapping[str, JsonValue], model: Model) -> Usage:
    input_tokens = as_int(raw.get("input_tokens"))
    output_tokens = as_int(raw.get("output_tokens"))
    details = raw.get("input_tokens_details")
    cache_read = as_int(details.get("cached_tokens")) if isinstance(details, dict) else 0
    out_details = raw.get("output_tokens_details")
    reasoning = (
        as_int(out_details.get("reasoning_tokens")) if isinstance(out_details, dict) else None
    )
    usage = Usage(
        input=max(0, input_tokens - cache_read),
        output=output_tokens,
        cache_read=cache_read,
        cache_write=0,
        total_tokens=input_tokens + output_tokens,
        reasoning=reasoning,
    )
    apply_cost(model, usage)
    return usage


def _responses_endpoint(model: Model, config: OpenAICompatConfig) -> str:
    base = (model.base_url or config.base_url).rstrip("/")
    if not base:
        raise ProviderError("base_url 为空：请配置 OpenAICompatConfig.base_url 或 Model.base_url")
    if base.endswith("/responses"):
        return base
    return f"{base}/responses"


# ------------------------------------------------------------------ 请求构造


def build_responses_request(
    model: Model,
    context: TranscriptContext,
    options: StreamOptions | None,
    config: OpenAICompatConfig,
) -> dict[str, JsonValue]:
    """把转录与选项翻译成 ``/responses`` 的请求体。

    独立成纯函数，便于不起 HTTP 直接断言请求形状——字段拼错的后果是服务端静默
    按默认值回答，只靠端到端测试很难发现。
    """
    messages = collapse_system_messages(context).messages
    payload: dict[str, JsonValue] = {
        "model": model.id,
        "input": cast("list[JsonValue]", convert_responses_input(messages)),
        "stream": True,
    }
    max_tokens = (
        options.max_tokens if options is not None and options.max_tokens else model.max_tokens
    )
    if max_tokens:
        payload["max_output_tokens"] = max_tokens
    if options is not None:
        if options.temperature is not None:
            payload["temperature"] = options.temperature
        if options.reasoning_effort and model.reasoning:
            payload["reasoning"] = {"effort": options.reasoning_effort}
    tools = get_current_tools(messages)
    if tools:
        payload["tools"] = cast("list[JsonValue]", convert_responses_tools(tools))
    return payload


def convert_responses_input(messages: Sequence[Message]) -> list[dict[str, JsonValue]]:
    """四种消息 → Responses 的 ``input`` 数组。"""
    items: list[dict[str, JsonValue]] = []
    for message in messages:
        match message:
            case SystemMessage():
                text = system_message_text(message)
                if text:
                    items.append({"role": "system", "content": text})
            case UserMessage():
                converted = _convert_responses_user(message)
                if converted is not None:
                    items.append(converted)
            case AssistantMessage():
                converted = _convert_responses_assistant(message)
                if converted is not None:
                    items.append(converted)
            case ToolResultMessage():
                items.append(_convert_responses_tool_result(message))
    return items


def convert_responses_tools(tools: Sequence[Tool]) -> list[dict[str, JsonValue]]:
    """工具声明 → Responses 的扁平 function 项（没有 ``function`` 包裹层）。"""
    return [
        {
            "type": "function",
            "name": tool.name,
            "description": tool.description,
            "parameters": dict(tool.parameters)
            if tool.parameters
            else {"type": "object", "properties": {}},
        }
        for tool in tools
    ]


def _convert_responses_user(message: UserMessage) -> dict[str, JsonValue] | None:
    if isinstance(message.content, str):
        return {"role": "user", "content": [{"type": "input_text", "text": message.content}]}
    parts: list[JsonValue] = []
    for block in message.content:
        if isinstance(block, TextContent):
            if block.text:
                parts.append({"type": "input_text", "text": block.text})
        else:
            parts.append(
                {"type": "input_image", "image_url": f"data:{block.mime_type};base64,{block.data}"}
            )
    return None if not parts else {"role": "user", "content": parts}


def _convert_responses_assistant(message: AssistantMessage) -> dict[str, JsonValue] | None:
    parts: list[JsonValue] = []
    text = "".join(
        block.text
        for block in message.content
        if isinstance(block, TextContent) and block.text.strip()
    )
    if text:
        parts.append({"type": "output_text", "text": text})
    for block in message.content:
        if isinstance(block, ToolCall):
            parts.append(
                {
                    "type": "function_call",
                    "call_id": block.id,
                    "name": block.name,
                    "arguments": json_text(block.arguments),
                }
            )
    return None if not parts else {"role": "assistant", "content": parts}


def _convert_responses_tool_result(message: ToolResultMessage) -> dict[str, JsonValue]:
    text = "\n".join(block.text for block in message.content if isinstance(block, TextContent))
    if not text.strip():
        has_image = any(isinstance(block, ImageContent) for block in message.content)
        text = _IMAGE_PLACEHOLDER if has_image else _NO_TOOL_OUTPUT
    return {"type": "function_call_output", "call_id": message.tool_call_id, "output": text}


__all__ = [
    "OpenAIResponsesProvider",
    "build_responses_request",
    "convert_responses_input",
    "convert_responses_tools",
]
