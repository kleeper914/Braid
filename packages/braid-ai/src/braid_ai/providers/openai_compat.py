"""OpenAI-compatible Provider：把一家厂商的 SSE 归一化成统一事件协议。

适配器的职责只有一句话：**归一化，不做业务**。它不决定要不要调工具、不裁剪上下文、
不重试（重试在会话层做）。它要做的是把"厂商的 JSON"翻译成"转录里的消息 + 事件序列"，
并且保证翻译失败时**失败本身是一条消息**。

一次请求的完整形状：

```text
  TranscriptContext
        │  collapse_system_messages   ← 只保留开头一条 system（这类端点的限制）
        │  convert_messages           ← 四种角色 → role/content/tool_calls/tool_call_id
        │  get_current_tools          ← 转录里的工具声明 → tools[]
        ▼
  POST {base_url}/chat/completions   {model, messages, stream:true, stream_options:{include_usage}}
        │
        ▼
  SSE 帧 ──► SseDecoder ──► JSON chunk
                              │
              ┌───────────────┼────────────────┐
              ▼               ▼                ▼
        reasoning_content   content        tool_calls[index]
              │               │                │  arguments 是**增量 JSON 文本**
        thinking_*        text_*          toolcall_*（partial.arguments 是解析出来的前缀）
                              │                │
                              └───────┬────────┘
                                      ▼
                          finish_reason → stop_reason
                                      ▼
                                done | error
```

## 四条实现上的关键决定

**① 事件只在"块第一次出现"和"流结束"时发 start/end。**
文本块在整个流里只有一个：`text_start` 在第一个 content delta 时发，`text_end` 在流
结束后发。这样 `content_index` 就等价于"块在消息里的下标"，订阅者不需要额外的映射表。

**② 工具参数原文不进内容块。**
`ToolCall.arguments` 永远是"目前能解析出的对象"，原文存在
:class:`braid_ai.streaming_json.ToolCallArgumentsStream` 里。原文进了 `partial`，事件体积
会随参数长度平方增长，而且订阅者会看到两套互相矛盾的表示（文本 vs 对象）。

**③ `reasoning_content` 先于 `content` 处理。**
有些网关（LiteLLM 等）把思考和回答放在同一个 delta 里。块顺序就是 `content_index`
的顺序，所以必须先建思考块，否则消息里会出现"回答在思考之前"这种不可能的顺序。

**④ 完成判定以 `finish_reason` 为准，不以 `[DONE]` 为准。**
`[DONE]` 只是"别读了"的传输信号；`finish_reason` 才是"模型生成完了"的语义信号。
有的端点不发 `[DONE]` 却给了 `finish_reason`，此时按完成处理。反过来，
只有 `[DONE]` 没有 `finish_reason` 意味着响应被截断，必须是错误。
"""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal, cast

import httpx

from braid_ai.cancel import CancelToken, RequestAborted, iter_until_cancelled
from braid_ai.event_stream import AssistantMessageEventStream
from braid_ai.sse import iter_sse_payloads
from braid_ai.streaming_json import ToolCallArgumentsStream
from braid_ai.transcript import collapse_system_messages, get_current_tools
from braid_ai.types import (
    AssistantMessage,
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

#: 单次请求的默认超时。读超时给得很宽：推理模型可能在两个 token 之间停顿很久，
#: 而 httpx 的默认 5 秒是按普通 HTTP API 设计的。
_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)

#: 错误响应体写进消息前的截断长度。
_MAX_ERROR_BODY_CHARS = 4000

#: 工具参数缺省 schema。有些服务端拒绝 ``parameters: {}``，但接受一个空对象 schema。
_EMPTY_PARAMETERS: Mapping[str, JsonValue] = {"type": "object", "properties": {}}

#: 结束原因到 ``StopReason`` 的映射。``None`` 在 OpenAI 协议里表示"没有结束原因"。
_FINISH_REASON_MAP: Mapping[str, tuple[StopReason, str | None]] = {
    "stop": ("stop", None),
    "end": ("stop", None),
    "length": ("length", None),
    "function_call": ("toolUse", None),
    "tool_calls": ("toolUse", None),
    "content_filter": ("error", "Provider finish_reason: content_filter"),
    "network_error": ("error", "Provider finish_reason: network_error"),
}

#: 三种思考字段名，按优先级取第一个非空的。有的服务同名内容会重复出现两次。
_REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")


class MissingApiKeyError(RuntimeError):
    """没有任何可用凭证。

    ``stream()`` 把它变成 error 事件；``stream_simple()`` 直接抛出：
    简单入口在返回流之前就能判定"这次请求注定失败"，没必要给调用方一个必然报错的流。

    消息里**永远不含密钥**——只写 provider 名和三种设置方式。
    """


class ProviderError(RuntimeError):
    """Provider 侧的可预期失败：HTTP 非 2xx、错误帧、响应不完整。

    带 ``status`` 是为了让上层的错误分类拿到 HTTP 状态码，
    而不是去正则匹配消息文本。
    """

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class _Aborted(RequestAborted):
    """内部信号：观察到取消。

    取消是"用户不想再要这次响应了"这类可预期的终止，必须走"发 aborted 事件"的路径，
    不能用 ``asyncio.CancelledError``（那是 ``BaseException``，会跳过普通 ``except``）。
    继承 :class:`braid_ai.cancel.RequestAborted` 是为了让"等待期间取消"（
    ``iter_until_cancelled`` 抛出）与"检查点取消"落到同一个 ``except`` 分支上。
    """


@dataclass(slots=True)
class OpenAICompatConfig:
    """一个 OpenAI 兼容端点的连接信息。

    ``base_url`` 是**端点根**（例如 ``https://api.deepseek.com/v1``），请求路径固定追加
    ``/chat/completions``；如果传入的已经是完整 URL，则原样使用。``Model.base_url``
    非空时优先——模型目录里的地址才是那批模型的真实归属。
    """

    base_url: str
    api_key: str | None = None
    #: 额外请求头（``Authorization`` 可以放这里，此时不需要 ``api_key``）。
    headers: dict[str, str] = field(default_factory=dict[str, str])
    #: 是否发送 ``stream_options: {"include_usage": true}``。少数端点不认识这个字段。
    include_usage: bool = True
    #: 最大输出 token 的字段名。DeepSeek/Qwen/Moonshot/vLLM 用 ``max_tokens``；
    #: 只有 OpenAI 新模型要求 ``max_completion_tokens``。
    max_tokens_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"


@dataclass(slots=True)
class _ToolCallState:
    """一条工具调用的流式状态。与内容块分开存，保证原文不进 ``partial``。"""

    content_index: int
    block: ToolCall
    arguments: ToolCallArgumentsStream


class _ToolCallStreams:
    """按 ``index``/``id`` 索引正在累积的工具调用。

    两个索引都要：OpenAI 后续 delta 只带 ``index``，有的网关只回 ``id``，
    还有极少数两个都不带（只能靠"当前只有一个未完成调用"推断）。
    """

    __slots__ = ("_by_id", "_by_index", "_states")

    def __init__(self) -> None:
        self._by_index: dict[int, _ToolCallState] = {}
        self._by_id: dict[str, _ToolCallState] = {}
        self._states: list[_ToolCallState] = []

    def find(self, index: int | None, call_id: str) -> _ToolCallState | None:
        if index is not None:
            state = self._by_index.get(index)
            if state is not None:
                return state
        if call_id:
            state = self._by_id.get(call_id)
            if state is not None:
                return state
        if index is None and not call_id and len(self._states) == 1:
            # 两个定位信息都没有，且只有一个未完成调用：只可能是它。
            return self._states[0]
        return None

    def find_by_block(self, block: ToolCall) -> _ToolCallState | None:
        """收尾时按**对象身份**找状态。

        不能用 ``find(None, block.id)``：id 可能为空（有的网关不发），也可能两条调用
        复用同一个 id；而收尾阶段我们手里有块对象，身份比对是唯一无歧义的依据。
        """
        for state in self._states:
            if state.block is block:
                return state
        return None

    def register(self, state: _ToolCallState, index: int | None, call_id: str) -> None:
        if index is not None:
            self._by_index[index] = state
        if call_id:
            self._by_id[call_id] = state
        if state not in self._states:
            self._states.append(state)


class OpenAICompatProvider:
    """对 ``/chat/completions`` 流式端点的适配器。

    典型用法::

        provider = OpenAICompatProvider(OpenAICompatConfig(base_url="https://api.deepseek.com/v1"))
        stream = provider.stream(model, context, StreamOptions(api_key="..."))
        async for event in stream:
            ...
        message = await stream.result()

    ``client`` 用于注入（测试用 ``httpx.MockTransport``，生产可注入带代理/重试的客户端）。
    注入的客户端由调用方负责关闭；未注入时每次请求临时建一个，请求结束就关——见
    「已知限制」。
    """

    def __init__(
        self,
        config: OpenAICompatConfig,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Clock | None = None,
        provider_id: str = "openai-compat",
        env_keys: Sequence[str] = (),
        models: Sequence[Model] = (),
    ) -> None:
        self._config = config
        self._client = client
        self._clock: Clock = clock if clock is not None else SystemClock()
        # provider_id / env_keys / models 是注册进 Models 所需的身份与目录。
        # 默认值让不注册时的用法不变；注册时由调用方给全
        # （provider_id="deepseek"、env_keys=("DEEPSEEK_API_KEY",)…）。
        self._id = provider_id
        self._env_keys = tuple(env_keys)
        self._models = tuple(models)
        # 后台任务必须有人持有引用，否则可能被 GC；结束即移除。
        self._background: set[asyncio.Task[None]] = set()

    @property
    def config(self) -> OpenAICompatConfig:
        return self._config

    @property
    def id(self) -> str:
        """Provider 协议的注册键（:class:`braid_ai.models.Provider`）。"""
        return self._id

    @property
    def env_keys(self) -> tuple[str, ...]:
        """该端点声明认识的凭证环境变量，如 ``("DEEPSEEK_API_KEY",)``。"""
        return self._env_keys

    def get_models(self) -> tuple[Model, ...]:
        """注册时给的模型目录。适配器本身不发现模型（目录由调用方维护）。"""
        return self._models

    # ------------------------------------------------------------------ 流式入口

    def stream(
        self,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        """开始一次流式响应，立刻返回事件流。

        返回之后**任何**失败都编码成 ``error`` 事件，不抛异常。唯一的例外是
        "没有运行中的事件循环"——那时连生产者都建不起来。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError(
                "OpenAICompatProvider.stream() 必须在事件循环内调用"
                "（asyncio.run 或 pytest-asyncio）"
            ) from exc

        stream = AssistantMessageEventStream(self._clock)
        task = loop.create_task(self._run(stream, model, context, options))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        # 消费者提前退出时停掉请求，连接随之关闭（见 EventStream.aclose）。
        stream.close_with(task)
        return stream

    def stream_simple(
        self,
        model: Model,
        context: TranscriptContext,
        options: SimpleStreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        """简单入口：只表达"要不要思考、思考多强"。

        :raises MissingApiKeyError: 没有任何可用凭证（同步抛，见 :class:`MissingApiKeyError`）。
        """
        # 同步校验凭证：让"注定失败"在返回流之前就暴露。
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
            # 只捕 Exception：CancelledError 是 BaseException，属于"外部取消任务"，
            # 不该被当成普通错误编码进流。
            output.stop_reason = "error"
            output.error_message = str(exc) or type(exc).__name__
            stream.push(ErrorEvent(reason="error", error=output))
            stream.end(output)
        finally:
            # 生产者怎么死，都要把消费者叫醒；否则 async for 会永久挂起。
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
        if _cancelled(signal):
            raise _Aborted

        api_key = self._resolve_api_key(model, options)
        payload = build_chat_completions_request(model, context, options, self._config)
        headers = self._headers(api_key, options)
        url = _endpoint(model, self._config)

        client = (
            self._client
            if self._client is not None
            else httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT)
        )
        owns_client = self._client is None
        try:
            async with client.stream("POST", url, json=payload, headers=headers) as response:
                if response.status_code >= 400:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise ProviderError(
                        _format_http_error(response.status_code, body), status=response.status_code
                    )
                # start 在"拿到 2xx 响应头"之后、读第一个字节之前发：此时能确定请求成立。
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
        tool_calls = _ToolCallStreams()
        saw_finish_reason = False

        # 显式关闭：``break``（读到 ``[DONE]``）与异常退出都不会自动收尾这个生成器，
        # 它内部的读取任务留在后台，稍后的异常会变成一条没人取的警告。
        payloads = iter_until_cancelled(iter_sse_payloads(chunks), signal)
        try:
            async for payload in payloads:
                if _cancelled(signal):
                    raise _Aborted
                if payload.strip() == "[DONE]":
                    break
                chunk = _decode_chunk(payload)

                chunk_id = chunk.get("id")
                if isinstance(chunk_id, str) and chunk_id and output.response_id is None:
                    output.response_id = chunk_id
                chunk_model = chunk.get("model")
                if (
                    isinstance(chunk_model, str)
                    and chunk_model
                    and chunk_model != model.id
                    and output.response_model is None
                ):
                    output.response_model = chunk_model

                raw_usage = chunk.get("usage")
                if isinstance(raw_usage, dict):
                    output.usage = _parse_usage(raw_usage, model)

                choice = _first_choice(chunk)
                if choice is None:
                    continue
                # 少数服务（Moonshot 等）把 usage 放在 choice 里而不是 chunk 顶层。
                choice_usage = choice.get("usage")
                if not isinstance(raw_usage, dict) and isinstance(choice_usage, dict):
                    output.usage = _parse_usage(choice_usage, model)

                finish_reason = choice.get("finish_reason")
                if isinstance(finish_reason, str):
                    output.raw_stop_reason = finish_reason
                    stop_reason, error_message = _map_finish_reason(finish_reason)
                    output.stop_reason = stop_reason
                    if error_message is not None:
                        output.error_message = error_message
                    saw_finish_reason = True

                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    continue

                reasoning = _first_reasoning(delta)
                if reasoning is not None:
                    field_name, text = reasoning
                    if thinking_block is None:
                        # 下标在创建时定格：块的顺序就是 content_index 的顺序，之后再有
                        # 别的块插进来也不影响已发出的下标（交错的流里这是唯一的正确做法）。
                        thinking_index = len(blocks)
                        thinking_block = ThinkingContent(thinking_signature=field_name)
                        blocks.append(thinking_block)
                        stream.push(
                            ThinkingStartEvent(
                                content_index=thinking_index, partial=copy.deepcopy(output)
                            )
                        )
                    thinking_block.thinking += text
                    stream.push(
                        ThinkingDeltaEvent(
                            content_index=cast("int", thinking_index),
                            delta=text,
                            partial=copy.deepcopy(output),
                        )
                    )

                content = delta.get("content")
                if isinstance(content, str) and content:
                    if text_block is None:
                        text_index = len(blocks)
                        text_block = TextContent()
                        blocks.append(text_block)
                        stream.push(
                            TextStartEvent(content_index=text_index, partial=copy.deepcopy(output))
                        )
                    text_block.text += content
                    stream.push(
                        TextDeltaEvent(
                            content_index=cast("int", text_index),
                            delta=content,
                            partial=copy.deepcopy(output),
                        )
                    )

                raw_calls = delta.get("tool_calls")
                if isinstance(raw_calls, list):
                    self._consume_tool_calls(stream, output, raw_calls, tool_calls)
        finally:
            await payloads.aclose()

        self._finish_blocks(stream, output, tool_calls)

        if _cancelled(signal):
            raise _Aborted
        if output.stop_reason == "error":
            raise ProviderError(output.error_message or "Provider returned an error stop reason")
        if not saw_finish_reason:
            raise ProviderError("Stream ended without finish_reason")

        reason = output.stop_reason
        # 显式枚举而不是 ``in`` 元组：类型检查器靠它把 StopReason 收窄成 done 允许的取值，
        # 也让"哪些终止原因能走到 done"在代码里一眼可数。
        if reason == "stop" or reason == "length" or reason == "toolUse":
            stream.push(DoneEvent(reason=reason, message=output))
            stream.end(output)
        else:  # pragma: no cover - 上面的分支已经排除所有非 done 终止原因
            raise ProviderError(f"Unexpected stop reason: {reason}")

    def _consume_tool_calls(
        self,
        stream: AssistantMessageEventStream,
        output: AssistantMessage,
        raw_calls: list[JsonValue],
        tool_calls: _ToolCallStreams,
    ) -> None:
        blocks = output.content
        for raw in raw_calls:
            if not isinstance(raw, dict):
                continue
            index_value = raw.get("index")
            index = (
                index_value
                if isinstance(index_value, int) and not isinstance(index_value, bool)
                else None
            )
            id_value = raw.get("id")
            call_id = id_value if isinstance(id_value, str) else ""
            name = ""
            arguments_delta = ""
            function = raw.get("function")
            if isinstance(function, dict):
                name_value = function.get("name")
                name = name_value if isinstance(name_value, str) else ""
                arguments_value = function.get("arguments")
                arguments_delta = arguments_value if isinstance(arguments_value, str) else ""

            state = tool_calls.find(index, call_id)
            if state is None:
                block = ToolCall(id=call_id, name=name)
                state = _ToolCallState(
                    content_index=len(blocks), block=block, arguments=ToolCallArgumentsStream()
                )
                blocks.append(block)
                tool_calls.register(state, index, call_id)
                stream.push(
                    ToolCallStartEvent(
                        content_index=state.content_index, partial=copy.deepcopy(output)
                    )
                )
            else:
                # 后到的 delta 才补上 id/name/index 是常见的：都要能收编进已有块。
                if not state.block.id and call_id:
                    state.block.id = call_id
                if not state.block.name and name:
                    state.block.name = name
                tool_calls.register(state, index, call_id)

            if arguments_delta:
                state.block.arguments = state.arguments.append(arguments_delta)
                stream.push(
                    ToolCallDeltaEvent(
                        content_index=state.content_index,
                        delta=arguments_delta,
                        partial=copy.deepcopy(output),
                    )
                )

    def _finish_blocks(
        self,
        stream: AssistantMessageEventStream,
        output: AssistantMessage,
        tool_calls: _ToolCallStreams,
    ) -> None:
        """按内容块顺序补发 ``*_end``。

        必须在流结束后统一发，而不是"遇到下一个块就关上一个"：工具调用的参数可能
        交错到达（index 0 半截、index 1 开始、index 0 继续），提前收尾会锁死参数。
        """
        blocks = output.content
        for index, block in enumerate(blocks):
            match block:
                case TextContent():
                    stream.push(
                        TextEndEvent(
                            content_index=index, content=block.text, partial=copy.deepcopy(output)
                        )
                    )
                case ThinkingContent():
                    stream.push(
                        ThinkingEndEvent(
                            content_index=index,
                            content=block.thinking,
                            partial=copy.deepcopy(output),
                        )
                    )
                case ToolCall():
                    state = tool_calls.find_by_block(block)
                    if state is not None:
                        arguments, error = state.arguments.finish()
                        block.arguments = arguments
                        block.arguments_error = error
                    stream.push(
                        ToolCallEndEvent(
                            content_index=index,
                            tool_call=copy.deepcopy(block),
                            partial=copy.deepcopy(output),
                        )
                    )

    # ---------------------------------------------------------------------- 内部

    def _resolve_api_key(self, model: Model, options: StreamOptions | None) -> str:
        """凭证优先级：调用参数 > Provider 配置 > 已带 Authorization 头（占位）。"""
        if options is not None and options.api_key:
            return options.api_key
        if self._config.api_key:
            return self._config.api_key
        header_sets = [self._config.headers, options.headers if options is not None else None]
        if any(_has_authorization(headers) for headers in header_sets):
            return "unused"
        raise MissingApiKeyError(
            f"没有可用的 API Key（provider={model.provider or 'unknown'}）。"
            "三种设置方式：OpenAICompatConfig(api_key=...)、StreamOptions(api_key=...)，"
            "或在 headers 里直接给 Authorization。"
        )

    def _headers(self, api_key: str, options: StreamOptions | None) -> dict[str, str]:
        headers = {"content-type": "application/json", "accept": "text/event-stream"}
        headers.update(self._config.headers)
        if api_key != "unused" and not _has_authorization(headers):
            headers["authorization"] = f"Bearer {api_key}"
        if options is not None and options.headers:
            headers.update(options.headers)
        return headers


# ------------------------------------------------------------------ 请求构造


def build_chat_completions_request(
    model: Model,
    context: TranscriptContext,
    options: StreamOptions | None,
    config: OpenAICompatConfig,
) -> dict[str, JsonValue]:
    """把转录与选项翻译成 ``/chat/completions`` 的请求体。

    独立成纯函数的意义：请求形状是**最容易回归**的部分（字段名、可选字段是否省略），
    有了它就能不起 HTTP 直接断言。测试里的 golden 用的就是它。
    """
    messages = collapse_system_messages(context).messages
    payload: dict[str, JsonValue] = {
        "model": model.id,
        "messages": cast("list[JsonValue]", convert_messages(messages)),
        "stream": True,
    }
    if config.include_usage:
        payload["stream_options"] = {"include_usage": True}

    max_tokens = (
        options.max_tokens if options is not None and options.max_tokens else model.max_tokens
    )
    if max_tokens:
        payload[config.max_tokens_field] = max_tokens
    if options is not None:
        if options.temperature is not None:
            payload["temperature"] = options.temperature
        if options.reasoning_effort and model.reasoning:
            payload["reasoning_effort"] = options.reasoning_effort
        if options.tool_choice is not None:
            payload["tool_choice"] = options.tool_choice

    tools = get_current_tools(messages)
    if tools:
        payload["tools"] = cast("list[JsonValue]", convert_tools(tools))
    return payload


def convert_messages(messages: Sequence[Message]) -> list[dict[str, JsonValue]]:
    """四种角色 → OpenAI 的 ``messages`` 数组。

    逐条规则：

    - ``system`` → ``role="system"``，内容用 :func:`system_message_text` 渲染
      （``content`` + ``sections``）。空文本的补丁消息整条丢弃。
    - ``user`` → 字符串原样，内容块数组转 ``text``/``image_url``（图片用 data URL）。
    - ``assistant`` → 文本拼成**字符串**（不是内容块数组：非标准形状会让某些模型
      把 ``{"type":"text"}`` 结构照抄进输出）；``toolCall`` 转 ``tool_calls``；
      thinking 块不回传。空消息（无文本无工具调用）整条丢弃，
      否则服务端会以 "content or tool_calls required" 拒绝。
    - ``toolResult`` → ``role="tool"`` + ``tool_call_id``。图片内容不发送，
      但会换成占位文本，避免模型以为工具什么也没做。
    """
    params: list[dict[str, JsonValue]] = []
    for message in messages:
        match message:
            case SystemMessage():
                text = system_message_text(message)
                if text:
                    params.append({"role": "system", "content": text})
            case UserMessage():
                converted = _convert_user(message)
                if converted is not None:
                    params.append(converted)
            case AssistantMessage():
                converted = _convert_assistant(message)
                if converted is not None:
                    params.append(converted)
            case ToolResultMessage():
                params.append(_convert_tool_result(message))
    return params


def convert_tools(tools: Sequence[Tool]) -> list[dict[str, JsonValue]]:
    """工具声明 → ``tools`` 数组。

    不带 ``strict``：它是 OpenAI 的结构化输出开关，多数兼容端点不认识，传了会被拒。
    """
    return [
        {
            "type": "function",
            "function": {
                "name": tool.name,
                "description": tool.description,
                "parameters": dict(tool.parameters) if tool.parameters else dict(_EMPTY_PARAMETERS),
            },
        }
        for tool in tools
    ]


def _convert_user(message: UserMessage) -> dict[str, JsonValue] | None:
    if isinstance(message.content, str):
        return {"role": "user", "content": message.content}
    parts: list[JsonValue] = []
    for block in message.content:
        if isinstance(block, TextContent):
            if block.text:
                parts.append({"type": "text", "text": block.text})
        else:
            parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{block.mime_type};base64,{block.data}"},
                }
            )
    if not parts:
        # 全是空文本块的用户消息：发出去会被服务端拒，整条丢弃。
        return None
    return {"role": "user", "content": parts}


def _convert_assistant(message: AssistantMessage) -> dict[str, JsonValue] | None:
    text = "".join(
        block.text
        for block in message.content
        if isinstance(block, TextContent) and block.text.strip()
    )
    tool_calls = [block for block in message.content if isinstance(block, ToolCall)]
    if not text and not tool_calls:
        # 被取消的空助手消息：留着会让服务端报 "content or tool_calls required"。
        return None
    entry: dict[str, JsonValue] = {"role": "assistant", "content": text or None}
    if tool_calls:
        entry["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": json_text(call.arguments)},
            }
            for call in tool_calls
        ]
    return entry


def _convert_tool_result(message: ToolResultMessage) -> dict[str, JsonValue]:
    texts = [block.text for block in message.content if isinstance(block, TextContent)]
    text = "\n".join(texts)
    if not text.strip():
        has_image = any(isinstance(block, ImageContent) for block in message.content)
        text = "(see attached image)" if has_image else "(no tool output)"
    return {"role": "tool", "tool_call_id": message.tool_call_id, "content": text}


# ------------------------------------------------------------------ 响应解析


def _decode_chunk(payload: str) -> dict[str, JsonValue]:
    """解析一帧 JSON；坏帧返回空对象（跳过），带 ``error`` 的帧直接失败。

    坏帧跳过而错误帧失败，是两种不同的判断：前者是**传输层噪声**（代理插了一行
    非 JSON 的心跳），后者是**服务端明确说了"这次失败"**，必须让模型和用户看见。
    """
    try:
        decoded: object = json.loads(payload)
    except ValueError:
        return {}
    if not isinstance(decoded, dict):
        return {}
    chunk = cast("dict[str, JsonValue]", decoded)
    error = chunk.get("error")
    if error:
        raise ProviderError(f"Provider returned an error chunk: {json_text(error)}")
    return chunk


def _first_choice(chunk: Mapping[str, JsonValue]) -> Mapping[str, JsonValue] | None:
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    first = choices[0]
    return first if isinstance(first, dict) else None


def _first_reasoning(delta: Mapping[str, JsonValue]) -> tuple[str, str] | None:
    """取第一个非空的思考字段。有的服务会同时给 ``reasoning_content`` 和 ``reasoning``，
    取第一个避免同一段思考被记两遍。"""
    for field_name in _REASONING_FIELDS:
        value = delta.get(field_name)
        if isinstance(value, str) and value:
            return field_name, value
    return None


def _map_finish_reason(reason: str) -> tuple[StopReason, str | None]:
    mapped = _FINISH_REASON_MAP.get(reason)
    if mapped is not None:
        return mapped
    # 未知值不猜：宁可报错，也不要让"某厂商新增的拒绝原因"被当成正常结束。
    return "error", f"Provider finish_reason: {reason}"


def _parse_usage(raw: Mapping[str, JsonValue], model: Model) -> Usage:
    """把各家不一致的 usage 字段归一化。

    ``prompt_tokens`` **包含**缓存命中的 token，所以 ``input`` 要减掉缓存部分，
    否则输入成本会被重复计算。
    """
    prompt_tokens = _as_int(raw.get("prompt_tokens"))
    details = raw.get("prompt_tokens_details")
    cache_read = _first_int(
        details.get("cached_tokens") if isinstance(details, dict) else None,
        raw.get("prompt_cache_hit_tokens"),
        raw.get("cached_tokens"),
    )
    cache_write = _as_int(details.get("cache_write_tokens")) if isinstance(details, dict) else 0
    output_tokens = _as_int(raw.get("completion_tokens"))
    completion_details = raw.get("completion_tokens_details")
    reasoning = _first_int(
        completion_details.get("reasoning_tokens") if isinstance(completion_details, dict) else None
    )
    input_tokens = max(0, prompt_tokens - cache_read - cache_write)

    usage = Usage(
        input=input_tokens,
        output=output_tokens,
        cache_read=cache_read,
        cache_write=cache_write,
        total_tokens=input_tokens + output_tokens + cache_read + cache_write,
        reasoning=reasoning,
    )
    _apply_cost(model, usage)
    return usage


def _apply_cost(model: Model, usage: Usage) -> None:
    """按模型目录单价折算费用。只算四类 token，不含阶梯价与 1h 缓存。"""
    rates = model.cost
    usage.cost.input = rates.input / 1_000_000 * usage.input
    usage.cost.output = rates.output / 1_000_000 * usage.output
    usage.cost.cache_read = rates.cache_read / 1_000_000 * usage.cache_read
    usage.cost.cache_write = rates.cache_write / 1_000_000 * usage.cache_write
    usage.cost.total = (
        usage.cost.input + usage.cost.output + usage.cost.cache_read + usage.cost.cache_write
    )
    usage.cost.total_from_provider = False


# ---------------------------------------------------------------------- 工具函数


def _endpoint(model: Model, config: OpenAICompatConfig) -> str:
    base = (model.base_url or config.base_url).rstrip("/")
    if not base:
        raise ProviderError("base_url 为空：请配置 OpenAICompatConfig.base_url 或 Model.base_url")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def _format_http_error(status: int, body: str) -> str:
    """把 HTTP 错误写成 ``"<status>: <body>"``。

    保持这个形状是为了让"429 限流"和"401 认证失败"在日志里一眼可分；正文截断，
    避免一个返回 HTML 错误页的代理把 200KB 灌进转录。
    """
    text = body.strip()
    dropped = len(text) - _MAX_ERROR_BODY_CHARS
    if dropped > 0:
        text = f"{text[:_MAX_ERROR_BODY_CHARS]}... [truncated {dropped} chars]"
    return f"{status}: {text}" if text else f"{status}: (empty body)"


def _has_authorization(headers: Mapping[str, str] | None) -> bool:
    if not headers:
        return False
    return any(
        key.lower() in ("authorization", "cf-aig-authorization") and value.strip()
        for key, value in headers.items()
    )


def _cancelled(signal: CancelToken | None) -> bool:
    return signal is not None and signal.cancelled


def _as_int(value: JsonValue) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0
    return int(value)


def _first_int(*values: JsonValue) -> int:
    for value in values:
        if value is not None:
            return _as_int(value)
    return 0


# -------------------------------------------------------- 同包适配器共享的内部件
#
# Responses 适配器复用这一层的帧解析、取消判定、用量折算与工具参数流，避免把同一套
# 边界处理复制两份。用显式别名而不是在另一个模块里 import 下划线开头的名字：
# pyright strict 会把跨模块的私有引用判为错误，而这里的复用是有意为之。
DEFAULT_TIMEOUT = _DEFAULT_TIMEOUT
Aborted = _Aborted
apply_cost = _apply_cost
as_int = _as_int
cancelled = _cancelled
decode_chunk = _decode_chunk
format_http_error = _format_http_error
ToolCallState = _ToolCallState
ToolCallStreams = _ToolCallStreams


__all__ = [
    "DEFAULT_TIMEOUT",
    "Aborted",
    "MissingApiKeyError",
    "OpenAICompatConfig",
    "OpenAICompatProvider",
    "ProviderError",
    "ToolCallState",
    "ToolCallStreams",
    "apply_cost",
    "as_int",
    "build_chat_completions_request",
    "cancelled",
    "convert_messages",
    "convert_tools",
    "decode_chunk",
    "format_http_error",
]
