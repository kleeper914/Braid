"""Anthropic Messages Provider：把 ``/v1/messages`` 的 SSE 归一化成统一事件协议。

与前两个适配器的差别不在"事件多不多"，而在三处协议习惯：

1. **系统提示词是顶层参数**（``system``），不是 ``messages`` 里的一条。工具声明也是
   扁平数组，参数用 ``input_schema`` 而不是 ``parameters``。
2. **工具结果是一条 user 消息里的 ``tool_result`` 块**，通过 ``tool_use_id`` 关联；
   一个回合的多条结果可以放进同一条消息。连续同角色消息在这里合并成一条，不依赖
   服务端的合并规则。
3. **思考块必须原样回传**（``thinking`` + ``signature``，或整块 ``redacted_thinking``）。
   带着工具调用的多轮对话里少一个签名，下一轮就是 400。

``stop_reason`` 的取值与 OpenAI 不同：``end_turn``/``stop_sequence`` → ``stop``，
``max_tokens`` → ``length``，``tool_use`` → ``toolUse``；``refusal`` 与 ``pause_turn``
不是"说完了"，一律报错，因为重试也不会有结果。

提示词缓存靠显式断点（``cache_control``）。断点位置由 :data:`~braid_ai.types.CacheAnchor`
描述，一次请求最多四个；这里最多放三个（工具、系统、最后一条消息），正好覆盖
"前缀稳定、末尾每次后移"的增量缓存形态。协议不认断点的端点不需要这个能力，
OpenAI 兼容端点是服务端自动命中的，那条路不经过这里。
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import cast

import httpx

from braid_ai.cancel import CancelToken, RequestAborted, iter_until_cancelled
from braid_ai.event_stream import AssistantMessageEventStream
from braid_ai.providers.openai_compat import (
    DEFAULT_TIMEOUT,
    MissingApiKeyError,
    ProviderError,
    apply_cost,
    as_int,
    cancelled,
    format_http_error,
)
from braid_ai.sse import iter_sse_payloads
from braid_ai.streaming_json import ToolCallArgumentsStream
from braid_ai.transcript import (
    collapse_system_messages,
    get_current_system_message,
    get_current_tools,
)
from braid_ai.types import (
    AssistantMessage,
    CacheAnchor,
    DoneEvent,
    ErrorEvent,
    ImageContent,
    JsonValue,
    Message,
    Model,
    SimpleStreamOptions,
    StartEvent,
    StopReason,
    StreamOptions,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingContent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    Tool,
    ToolCall,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultMessage,
    TranscriptContext,
    Usage,
    UserMessage,
)
from braid_ai.utils.clock import Clock, SystemClock
from braid_ai.utils.json import json_text
from braid_ai.wire import system_message_text

#: 请求头里的协议版本。``2023-06-01`` 之后的变更都是可选字段，跟着官方示例走即可。
ANTHROPIC_VERSION = "2023-06-01"

#: 默认端点根。自建网关直接在 ``base_url`` 里给全路径。
DEFAULT_BASE_URL = "https://api.anthropic.com"

#: 模型目录没给输出上限时的兜底。协议要求这个字段必填，不能省略。
DEFAULT_MAX_TOKENS = 4096

#: 思考档位到 ``budget_tokens`` 的换算。协议要求至少 1024，且必须小于 ``max_tokens``。
_THINKING_BUDGETS: Mapping[str, int] = {
    "minimal": 1024,
    "low": 2048,
    "medium": 4096,
    "high": 8192,
    "xhigh": 16384,
    "max": 32768,
}

#: 思考预算的下限，来自协议约束。
MIN_THINKING_BUDGET = 1024

#: 结束原因映射。``pause_turn`` 是服务端主动暂停（长任务），需要把半截结果回传再请一次，
#: 这个回合模型并没有说完，按错误报出来。
_STOP_REASON_MAP: Mapping[str, tuple[StopReason, str | None]] = {
    "end_turn": ("stop", None),
    "stop_sequence": ("stop", None),
    "max_tokens": ("length", None),
    "tool_use": ("toolUse", None),
    "refusal": ("error", "Anthropic stop_reason: refusal"),
    "pause_turn": ("error", "Anthropic stop_reason: pause_turn"),
}

#: ``tool_choice`` 的字符串形态。``required`` 是 OpenAI 的说法，Anthropic 叫 ``any``。
_TOOL_CHOICE_BY_NAME: Mapping[str, str] = {
    "auto": "auto",
    "none": "none",
    "required": "any",
    "any": "any",
}

#: 空内容占位：协议要求 ``tool_result.content`` 不能为空。
_NO_TOOL_OUTPUT = "(no tool output)"
_IMAGE_PLACEHOLDER = "(see attached image)"

#: 工具参数缺省 schema。与 OpenAI 那条路一致：空对象 schema 比 ``{}`` 更容易被接受。
_EMPTY_INPUT_SCHEMA: Mapping[str, JsonValue] = {"type": "object", "properties": {}}


@dataclass(slots=True)
class AnthropicConfig:
    """一个 Anthropic Messages 端点的连接信息。

    ``base_url`` 是端点根（默认官方地址），请求路径按 :func:`_messages_endpoint`
    拼成 ``/v1/messages``；已经是完整 URL 时原样使用。

    ``cache_breakpoints`` 是默认断点，``StreamOptions.cache_breakpoints`` 给了值时
    以调用方为准（``()`` 表示这次请求不要断点）。
    """

    base_url: str = DEFAULT_BASE_URL
    api_key: str | None = None
    #: 额外请求头。已经带 ``x-api-key`` 或 ``Authorization`` 时不再补密钥。
    headers: dict[str, str] = field(default_factory=dict[str, str])
    version: str = ANTHROPIC_VERSION
    #: 默认缓存断点。空表示不发 ``cache_control``。
    cache_breakpoints: tuple[CacheAnchor, ...] = ()


@dataclass(slots=True)
class _OpenBlock:
    """一个正在接收增量的内容块。

    ``index`` 是 Anthropic 给的内容块序号（与 ``content_index`` 一一对应，但分开存，
    协议序号属于线上形状，内容位置属于消息形状）。
    """

    index: int
    content_index: int
    block: TextContent | ThinkingContent | ToolCall
    arguments: ToolCallArgumentsStream | None = None


class AnthropicProvider:
    """对 ``/v1/messages`` 流式端点的适配器。

    典型用法::

        provider = AnthropicProvider(AnthropicConfig(api_key="sk-ant-..."))
        stream = provider.stream(model, context)
        async for event in stream:
            ...
        message = await stream.result()

    与前两个适配器共享的事件流、用量折算与错误形状来自
    :mod:`braid_ai.providers.openai_compat`；请求构造与 SSE 消费全部重写，因为两套协议
    的字段没有一个同名。
    """

    def __init__(
        self,
        config: AnthropicConfig,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
        provider_id: str = "anthropic",
        env_keys: Sequence[str] = ("ANTHROPIC_API_KEY",),
        models: Sequence[Model] = (),
    ) -> None:
        self._config = config
        self._client = client
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._id = provider_id
        self._env_keys = tuple(env_keys)
        self._models = tuple(models)
        self._background: set[asyncio.Task[None]] = set()

    @property
    def config(self) -> AnthropicConfig:
        return self._config

    @property
    def id(self) -> str:
        """Provider 协议的注册键（:class:`braid_ai.models.Provider`）。"""
        return self._id

    @property
    def env_keys(self) -> tuple[str, ...]:
        """该端点声明认识的凭证环境变量。"""
        return self._env_keys

    def get_models(self) -> tuple[Model, ...]:
        return self._models

    # ------------------------------------------------------------------ 流式入口

    def stream(
        self,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        """开始一次流式响应，立刻返回事件流。返回之后的失败编码成 ``error`` 事件。"""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError(
                "AnthropicProvider.stream() 必须在事件循环内调用（asyncio.run 或 pytest-asyncio）"
            ) from exc

        stream = AssistantMessageEventStream(self._clock)
        task = loop.create_task(self._run(stream, model, context, options))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        stream.close_with(task)
        return stream

    def stream_simple(
        self,
        model: Model,
        context: TranscriptContext,
        options: SimpleStreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        """简单入口：凭证缺失在返回流之前同步抛。"""
        self._resolve_api_key(model, options)
        requested = options.reasoning if options is not None else None
        effort = requested if requested not in (None, "off") and model.reasoning else None
        base = options if options is not None else SimpleStreamOptions()
        return self.stream(model, context, replace(base, reasoning_effort=effort))

    # ---------------------------------------------------------------------- 生产

    async def _run(
        self,
        stream: AssistantMessageEventStream,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None,
    ) -> None:
        output = AssistantMessage(
            timestamp=self._clock.now_ms(),
            api=model.api,
            provider=model.provider,
            model=model.id,
        )
        try:
            await self._pump(stream, output, model, context, options)
        except RequestAborted:
            output.stop_reason = "aborted"
            output.error_message = "Request was aborted"
            stream.push(ErrorEvent(reason="aborted", error=output))
            stream.end(output)
        except Exception as exc:
            output.stop_reason = "error"
            output.error_message = str(exc) or type(exc).__name__
            stream.push(ErrorEvent(reason="error", error=output))
            stream.end(output)
        finally:
            if not stream.closed:
                stream.end()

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
            raise RequestAborted

        api_key = self._resolve_api_key(model, options)
        payload = build_anthropic_request(model, context, options, self._config)
        headers = self._headers(api_key, options)
        url = _messages_endpoint(model, self._config)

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
                # start 放在拿到 2xx 之后、读第一个字节之前：此时请求已经成立。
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
        open_blocks: dict[int, _OpenBlock] = {}
        raw_usage: dict[str, JsonValue] = {}
        stopped = False

        # 显式关闭：``break``（读到 ``message_stop``）与异常退出都不会自动收尾这个
        # 生成器，它内部的读取任务留在后台，稍后的异常会变成一条没人取的警告。
        payloads = iter_until_cancelled(iter_sse_payloads(chunks), signal)
        try:
            async for payload in payloads:
                if cancelled(signal):
                    raise RequestAborted
                frame = _decode_frame(payload)
                frame_type = frame.get("type")

                if frame_type == "message_start":
                    message = frame.get("message")
                    if isinstance(message, dict):
                        _apply_message_head(output, message)
                        usage = message.get("usage")
                        if isinstance(usage, dict):
                            raw_usage.update(usage)
                            output.usage = _parse_usage(raw_usage, model)
                    continue

                if frame_type == "content_block_start":
                    self._start_block(stream, output, frame, open_blocks)
                    continue

                if frame_type == "content_block_delta":
                    self._apply_delta(stream, output, frame, open_blocks)
                    continue

                if frame_type == "content_block_stop":
                    self._close_block(stream, output, frame, open_blocks)
                    continue

                if frame_type == "message_delta":
                    delta = frame.get("delta")
                    if isinstance(delta, dict):
                        reason = delta.get("stop_reason")
                        if isinstance(reason, str) and reason:
                            output.raw_stop_reason = reason
                            stop_reason, error_message = _map_stop_reason(reason)
                            output.stop_reason = stop_reason
                            if error_message is not None:
                                output.error_message = error_message
                    usage = frame.get("usage")
                    if isinstance(usage, dict):
                        raw_usage.update(usage)
                        output.usage = _parse_usage(raw_usage, model)
                    continue

                if frame_type == "message_stop":
                    stopped = True
                    break

                # ``ping`` 与未来新增的心跳类事件：不产生内容，跳过。
        finally:
            await payloads.aclose()

        if cancelled(signal):
            raise RequestAborted
        if open_blocks:
            # 块没收到 content_block_stop 就结束了：参数可能只有半截，不能交给工具执行。
            raise ProviderError(
                f"Stream ended inside content block {min(open_blocks)} without content_block_stop"
            )
        if not stopped:
            raise ProviderError("Stream ended without message_stop")
        if output.stop_reason == "error":
            raise ProviderError(output.error_message or "Provider returned an error stop reason")
        if output.stop_reason not in ("stop", "length", "toolUse"):
            raise ProviderError(f"Unexpected stop reason: {output.stop_reason}")

        stream.push(DoneEvent(reason=output.stop_reason, message=output))
        stream.end(output)

    # ---------------------------------------------------------------------- 块

    def _start_block(
        self,
        stream: AssistantMessageEventStream,
        output: AssistantMessage,
        frame: Mapping[str, JsonValue],
        open_blocks: dict[int, _OpenBlock],
    ) -> None:
        index = _as_index(frame.get("index"))
        raw = frame.get("content_block")
        if index is None or not isinstance(raw, dict):
            return
        block_type = raw.get("type")
        content_index = len(output.content)

        if block_type == "text":
            text = raw.get("text")
            block: TextContent | ThinkingContent | ToolCall = TextContent(
                text=text if isinstance(text, str) else ""
            )
            output.content.append(block)
            open_blocks[index] = _OpenBlock(index, content_index, block)
            stream.push(TextStartEvent(content_index=content_index, partial=copy.deepcopy(output)))
            return

        if block_type == "thinking":
            thinking = raw.get("thinking")
            signature = raw.get("signature")
            thought = ThinkingContent(
                thinking=thinking if isinstance(thinking, str) else "",
                thinking_signature=signature if isinstance(signature, str) else None,
            )
            output.content.append(thought)
            open_blocks[index] = _OpenBlock(index, content_index, thought)
            stream.push(
                ThinkingStartEvent(content_index=content_index, partial=copy.deepcopy(output))
            )
            return

        if block_type == "redacted_thinking":
            data = raw.get("data")
            redacted = ThinkingContent(
                thinking="",
                thinking_signature=data if isinstance(data, str) else None,
                redacted=True,
            )
            output.content.append(redacted)
            open_blocks[index] = _OpenBlock(index, content_index, redacted)
            stream.push(
                ThinkingStartEvent(content_index=content_index, partial=copy.deepcopy(output))
            )
            return

        if block_type == "tool_use":
            call_id = raw.get("id")
            name = raw.get("name")
            call = ToolCall(
                id=call_id if isinstance(call_id, str) else "",
                name=name if isinstance(name, str) else "",
            )
            output.content.append(call)
            open_blocks[index] = _OpenBlock(index, content_index, call, ToolCallArgumentsStream())
            stream.push(
                ToolCallStartEvent(content_index=content_index, partial=copy.deepcopy(output))
            )
            return

        # 服务端工具（``server_tool_use`` / ``web_search_tool_result`` 之类）不建模：
        # 这些内容需要厂商自己的执行器，交给通用 Provider 只会产生一个执行不了的调用。

    def _apply_delta(
        self,
        stream: AssistantMessageEventStream,
        output: AssistantMessage,
        frame: Mapping[str, JsonValue],
        open_blocks: dict[int, _OpenBlock],
    ) -> None:
        index = _as_index(frame.get("index"))
        delta = frame.get("delta")
        if index is None or not isinstance(delta, dict):
            return
        entry = open_blocks.get(index)
        if entry is None:  # 没收到 start 的增量：协议违约，忽略，让最终消息兜底
            return
        delta_type = delta.get("type")

        if delta_type == "text_delta" and isinstance(entry.block, TextContent):
            text = delta.get("text")
            if isinstance(text, str) and text:
                entry.block.text += text
                stream.push(
                    TextDeltaEvent(
                        content_index=entry.content_index,
                        delta=text,
                        partial=copy.deepcopy(output),
                    )
                )
            return

        if delta_type == "thinking_delta" and isinstance(entry.block, ThinkingContent):
            thought = delta.get("thinking")
            if isinstance(thought, str) and thought:
                entry.block.thinking += thought
                stream.push(
                    ThinkingDeltaEvent(
                        content_index=entry.content_index,
                        delta=thought,
                        partial=copy.deepcopy(output),
                    )
                )
            return

        if delta_type == "signature_delta" and isinstance(entry.block, ThinkingContent):
            signature = delta.get("signature")
            if isinstance(signature, str):
                # 签名是重放数据，单独到达，没有对应的事件类型。
                entry.block.thinking_signature = signature
            return

        if delta_type == "input_json_delta" and isinstance(entry.block, ToolCall):
            partial_json = delta.get("partial_json")
            if isinstance(partial_json, str) and partial_json and entry.arguments is not None:
                entry.block.arguments = entry.arguments.append(partial_json)
                stream.push(
                    ToolCallDeltaEvent(
                        content_index=entry.content_index,
                        delta=partial_json,
                        partial=copy.deepcopy(output),
                    )
                )
            return

        # ``citations_delta`` 与未来新增的增量类型：不建模，跳过。

    def _close_block(
        self,
        stream: AssistantMessageEventStream,
        output: AssistantMessage,
        frame: Mapping[str, JsonValue],
        open_blocks: dict[int, _OpenBlock],
    ) -> None:
        index = _as_index(frame.get("index"))
        if index is None:
            return
        entry = open_blocks.pop(index, None)
        if entry is None:
            return

        match entry.block:
            case TextContent():
                stream.push(
                    TextEndEvent(
                        content_index=entry.content_index,
                        content=entry.block.text,
                        partial=copy.deepcopy(output),
                    )
                )
            case ThinkingContent():
                stream.push(
                    ThinkingEndEvent(
                        content_index=entry.content_index,
                        content=entry.block.thinking,
                        partial=copy.deepcopy(output),
                    )
                )
            case ToolCall():
                if entry.arguments is not None:
                    arguments, error = entry.arguments.finish()
                    entry.block.arguments = arguments
                    entry.block.arguments_error = error
                stream.push(
                    ToolCallEndEvent(
                        content_index=entry.content_index,
                        tool_call=copy.deepcopy(entry.block),
                        partial=copy.deepcopy(output),
                    )
                )

    # ---------------------------------------------------------------------- 内部

    def _resolve_api_key(self, model: Model, options: StreamOptions | None) -> str:
        """凭证优先级：调用参数 > Provider 配置 > 已带的凭证头（占位）。"""
        if options is not None and options.api_key:
            return options.api_key
        if self._config.api_key:
            return self._config.api_key
        header_sets = [self._config.headers, options.headers if options is not None else None]
        if any(_has_credential(headers) for headers in header_sets):
            return "unused"
        raise MissingApiKeyError(
            f"没有可用的 API Key（provider={model.provider or 'unknown'}）。"
            "三种设置方式：AnthropicConfig(api_key=...)、StreamOptions(api_key=...)，"
            "或在 headers 里直接给 x-api-key。"
        )

    def _headers(self, api_key: str, options: StreamOptions | None) -> dict[str, str]:
        headers = {
            "content-type": "application/json",
            "accept": "text/event-stream",
            "anthropic-version": self._config.version,
        }
        headers.update(self._config.headers)
        if api_key != "unused" and not _has_credential(headers):
            headers["x-api-key"] = api_key
        if options is not None and options.headers:
            headers.update(options.headers)
        return headers


# ------------------------------------------------------------------ 请求构造


def build_anthropic_request(
    model: Model,
    context: TranscriptContext,
    options: StreamOptions | None,
    config: AnthropicConfig,
) -> dict[str, JsonValue]:
    """把转录与选项翻译成 ``/v1/messages`` 的请求体。

    纯函数，便于不起 HTTP 直接断言请求形状：字段名写错的后果是服务端静默按默认值
    回答，只靠端到端测试很难发现。
    """
    messages = collapse_system_messages(context).messages
    max_tokens = (
        options.max_tokens if options is not None and options.max_tokens else model.max_tokens
    )
    if not max_tokens:
        max_tokens = DEFAULT_MAX_TOKENS

    payload: dict[str, JsonValue] = {
        "model": model.id,
        "max_tokens": max_tokens,
        "stream": True,
    }

    system_text = _system_text(messages)
    if system_text:
        payload["system"] = [{"type": "text", "text": system_text}]

    converted = convert_anthropic_messages(messages)
    if converted:
        payload["messages"] = cast("list[JsonValue]", converted)
    tools = get_current_tools(messages)
    if tools:
        payload["tools"] = cast("list[JsonValue]", convert_anthropic_tools(tools))

    if options is not None:
        if options.tool_choice is not None:
            payload["tool_choice"] = _convert_tool_choice(options.tool_choice)
        budget = (
            _thinking_budget(options.reasoning_effort, max_tokens)
            if options.reasoning_effort and model.reasoning
            else None
        )
        if budget is not None:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        elif options.temperature is not None:
            # 开启思考时协议只接受默认温度：两个字段设在一起会被端点以 400 拒绝。
            payload["temperature"] = options.temperature

    _apply_cache_breakpoints(payload, _anchors(options, config))
    return payload


def _anchors(options: StreamOptions | None, config: AnthropicConfig) -> tuple[CacheAnchor, ...]:
    """这次请求用哪些断点：调用方给了就按调用方，没给就用 Provider 默认。"""
    if options is not None and options.cache_breakpoints is not None:
        return options.cache_breakpoints
    return config.cache_breakpoints


# 断点的标记值。每次新建一个字典，避免多个请求共享同一个可变对象。
def _ephemeral() -> dict[str, JsonValue]:
    return {"type": "ephemeral"}


def _apply_cache_breakpoints(
    payload: dict[str, JsonValue], anchors: tuple[CacheAnchor, ...]
) -> None:
    """按声明的位置放 ``cache_control``。

    位置就是"请求前缀的截断点"：断点之前的全部内容（含工具声明与系统提示词）一起被
    缓存，下一次请求读到同一个前缀就能命中。``messages`` 断点放在最后一条消息的最后
    一个内容块上，于是每轮往后挪一格，形成"上一轮命中、这一轮写入"的增量缓存。
    """
    if "tools" in anchors:
        tools = payload.get("tools")
        if isinstance(tools, list) and tools:
            last = tools[-1]
            if isinstance(last, dict):
                last["cache_control"] = _ephemeral()
    if "system" in anchors:
        system = payload.get("system")
        if isinstance(system, list) and system:
            last_block = system[-1]
            if isinstance(last_block, dict):
                last_block["cache_control"] = _ephemeral()
    if "messages" in anchors:
        messages = payload.get("messages")
        if isinstance(messages, list) and messages:
            last_message = messages[-1]
            if isinstance(last_message, dict):
                content = last_message.get("content")
                if isinstance(content, list) and content:
                    last_block = content[-1]
                    if isinstance(last_block, dict):
                        last_block["cache_control"] = _ephemeral()


def convert_anthropic_messages(messages: Sequence[Message]) -> list[dict[str, JsonValue]]:
    """四种角色 → ``messages`` 数组，连续同角色合并成一条。

    系统消息不出现在这里（它是顶层 ``system`` 参数）。合并是必要的：一个回合的多条
    工具结果本来应当是同一条 user 消息里的多个 ``tool_result`` 块，分成多条虽然服务端
    会合并，但合并规则属于服务端行为，显式做掉才能保证前缀稳定。
    """
    result: list[dict[str, JsonValue]] = []
    for message in messages:
        converted = _convert_message(message)
        if converted is None:
            continue
        if result:
            previous = result[-1]
            if previous.get("role") == converted.get("role"):
                target = previous.get("content")
                blocks = converted.get("content")
                if isinstance(target, list) and isinstance(blocks, list):
                    target.extend(blocks)
                    continue
        result.append(converted)
    return result


def convert_anthropic_tools(tools: Sequence[Tool]) -> list[dict[str, JsonValue]]:
    """工具声明 → ``tools`` 数组。参数用 ``input_schema``，没有 ``function`` 包裹层。"""
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "input_schema": dict(tool.parameters) if tool.parameters else dict(_EMPTY_INPUT_SCHEMA),
        }
        for tool in tools
    ]


def _convert_message(message: Message) -> dict[str, JsonValue] | None:
    match message:
        case SystemMessage():
            # 系统提示词走顶层参数，重放已经由 ``_system_text`` 做完。
            return None
        case UserMessage():
            return _convert_user(message)
        case AssistantMessage():
            return _convert_assistant(message)
        case ToolResultMessage():
            return _convert_tool_result(message)


def _convert_user(message: UserMessage) -> dict[str, JsonValue] | None:
    if isinstance(message.content, str):
        if not message.content:
            return None
        return {"role": "user", "content": [{"type": "text", "text": message.content}]}
    parts: list[JsonValue] = []
    for block in message.content:
        if isinstance(block, TextContent):
            if block.text:
                parts.append({"type": "text", "text": block.text})
        else:
            parts.append(_image_block(block))
    return None if not parts else {"role": "user", "content": parts}


def _convert_assistant(message: AssistantMessage) -> dict[str, JsonValue] | None:
    parts: list[JsonValue] = []
    for block in message.content:
        if isinstance(block, TextContent):
            if block.text:
                parts.append({"type": "text", "text": block.text})
            continue
        if isinstance(block, ThinkingContent):
            if block.redacted:
                parts.append({"type": "redacted_thinking", "data": block.thinking_signature or ""})
            elif block.thinking:
                thinking: dict[str, JsonValue] = {"type": "thinking", "thinking": block.thinking}
                if block.thinking_signature:
                    thinking["signature"] = block.thinking_signature
                parts.append(thinking)
            continue
        parts.append(
            {
                "type": "tool_use",
                "id": block.id,
                "name": block.name,
                "input": dict(block.arguments),
            }
        )
    return None if not parts else {"role": "assistant", "content": parts}


def _convert_tool_result(message: ToolResultMessage) -> dict[str, JsonValue]:
    parts: list[JsonValue] = []
    texts = [block.text for block in message.content if isinstance(block, TextContent)]
    text = "\n".join(texts)
    if not text.strip():
        has_image = any(isinstance(block, ImageContent) for block in message.content)
        text = _IMAGE_PLACEHOLDER if has_image else _NO_TOOL_OUTPUT
    parts.append({"type": "text", "text": text})
    for block in message.content:
        if isinstance(block, ImageContent):
            parts.append(_image_block(block))
    result: dict[str, JsonValue] = {
        "type": "tool_result",
        "tool_use_id": message.tool_call_id,
        "content": parts,
    }
    if message.is_error:
        result["is_error"] = True
    return {"role": "user", "content": [result]}


def _image_block(block: ImageContent) -> dict[str, JsonValue]:
    return {
        "type": "image",
        "source": {"type": "base64", "media_type": block.mime_type, "data": block.data},
    }


def _convert_tool_choice(value: JsonValue) -> JsonValue:
    """``tool_choice`` 归一化。

    支持的写法：``"auto"``/``"none"``/``"required"``（OpenAI 说法）、
    ``{"type": "tool", "name": ...}`` 与 ``{"type": "function", "name"/"function": ...}``。
    认不出来的值直接报错，不猜一个默认行为——静默变成 ``auto`` 会让"这次必须调用工具"
    的约束失效。
    """
    if isinstance(value, str):
        mapped = _TOOL_CHOICE_BY_NAME.get(value)
        if mapped is None:
            raise ProviderError(f"Unsupported tool_choice for Anthropic: {value}")
        return {"type": mapped}
    if isinstance(value, dict):
        kind = value.get("type")
        if kind == "tool":
            name = value.get("name")
            if isinstance(name, str) and name:
                return {"type": "tool", "name": name}
        if kind == "function":
            name = value.get("name")
            if not isinstance(name, str) or not name:
                function = value.get("function")
                name = function.get("name") if isinstance(function, dict) else None
            if isinstance(name, str) and name:
                return {"type": "tool", "name": name}
    raise ProviderError(f"Unsupported tool_choice for Anthropic: {json_text(value)}")


def _thinking_budget(effort: str, max_tokens: int) -> int | None:
    """思考档位 → ``budget_tokens``；装不下就返回 ``None``。

    协议要求 ``MIN_THINKING_BUDGET <= budget_tokens < max_tokens``。上限被调用方压到
    1024 以下时无法同时满足两条，这里选择不开启思考：那个场景下输出预算本身才是
    约束，思考会挤掉答案。
    """
    budget = _THINKING_BUDGETS.get(effort)
    if budget is None:
        return None
    budget = min(budget, max_tokens - 1)
    return budget if budget >= MIN_THINKING_BUDGET else None


def _system_text(messages: Sequence[Message]) -> str:
    """重放后的提示词全文。空转录或没有系统消息时返回空串。"""
    head = get_current_system_message(messages)
    return "" if head is None else system_message_text(head)


# ------------------------------------------------------------------ 响应解析


def _decode_frame(payload: str) -> dict[str, JsonValue]:
    """解析一帧 JSON。坏帧跳过（传输噪声），``error`` 帧直接失败。

    Anthropic 的错误帧是 ``{"type": "error", "error": {"type": ..., "message": ...}}``，
    必须让用户与模型看见具体原因：``overloaded_error`` 值得重试，``invalid_request_error``
    重试一万次也一样。
    """
    try:
        decoded: object = json.loads(payload)
    except ValueError:
        return {}
    if not isinstance(decoded, dict):
        return {}
    frame = cast("dict[str, JsonValue]", decoded)
    if frame.get("type") == "error":
        raise ProviderError(_error_text(frame))
    return frame


def _error_text(frame: Mapping[str, JsonValue]) -> str:
    error = frame.get("error")
    if isinstance(error, dict):
        kind = error.get("type")
        message = error.get("message")
        label = kind if isinstance(kind, str) and kind else "error"
        detail = message if isinstance(message, str) and message else json_text(error)
        return f"Anthropic {label}: {detail}"
    return f"Anthropic error frame: {json_text(frame)}"


def _apply_message_head(output: AssistantMessage, message: Mapping[str, JsonValue]) -> None:
    response_id = message.get("id")
    if isinstance(response_id, str) and response_id:
        output.response_id = response_id
    response_model = message.get("model")
    if isinstance(response_model, str) and response_model and response_model != output.model:
        output.response_model = response_model
    stop_reason = message.get("stop_reason")
    if isinstance(stop_reason, str) and stop_reason:
        output.raw_stop_reason = stop_reason


def _map_stop_reason(reason: str) -> tuple[StopReason, str | None]:
    mapped = _STOP_REASON_MAP.get(reason)
    if mapped is not None:
        return mapped
    # 未知取值不猜：厂商新增的拒绝原因被当成正常结束，比报错危险得多。
    return "error", f"Anthropic stop_reason: {reason}"


def _parse_usage(raw: Mapping[str, JsonValue], model: Model) -> Usage:
    """Anthropic 的用量字段归一化。

    与 OpenAI 的口径差别：``input_tokens`` **不含**缓存部分，缓存读与缓存写各自单独
    一栏。所以 ``input`` 不做减法，四个分量直接相加就是总量。
    """
    input_tokens = as_int(raw.get("input_tokens"))
    output_tokens = as_int(raw.get("output_tokens"))
    cache_read = as_int(raw.get("cache_read_input_tokens"))
    cache_write = as_int(raw.get("cache_creation_input_tokens"))
    creation = raw.get("cache_creation")
    cache_write_1h = (
        as_int(creation.get("ephemeral_1h_input_tokens")) if isinstance(creation, dict) else None
    )
    usage = Usage(
        input=input_tokens,
        output=output_tokens,
        cache_read=cache_read,
        cache_write=cache_write,
        total_tokens=input_tokens + output_tokens + cache_read + cache_write,
        cache_write_1h=cache_write_1h,
    )
    apply_cost(model, usage)
    return usage


def _messages_endpoint(model: Model, config: AnthropicConfig) -> str:
    base = (model.base_url or config.base_url).rstrip("/")
    if not base:
        raise ProviderError("base_url 为空：请配置 AnthropicConfig.base_url 或 Model.base_url")
    if base.endswith("/messages"):
        return base
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def _as_index(value: JsonValue) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _has_credential(headers: Mapping[str, str] | None) -> bool:
    if not headers:
        return False
    return any(
        key.lower() in ("x-api-key", "authorization") and value.strip()
        for key, value in headers.items()
    )


__all__ = [
    "ANTHROPIC_VERSION",
    "DEFAULT_BASE_URL",
    "DEFAULT_MAX_TOKENS",
    "MIN_THINKING_BUDGET",
    "AnthropicConfig",
    "AnthropicProvider",
    "build_anthropic_request",
    "convert_anthropic_messages",
    "convert_anthropic_tools",
]
