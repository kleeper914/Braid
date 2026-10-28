"""Faux Provider：脚本化的模型。

存在的理由不是"测试方便"，而是**把 Provider 的不可控部分换成可控部分**：

- 真实 Provider 的流式分块、延迟、错误时机都不可复现，golden 只能断言"大概包含"；
- Agent Loop、工具闭环、压缩、重试这些上层机制的测试必须依赖**精确**的响应内容与
  **精确**的失败时机（比如"在第一个 delta 之后取消"）。

上游 `packages/ai/src/providers/faux.ts` 因此不是 mock 库，而是一个完整的 Provider：
它走与真实 Provider 相同的 `AssistantMessageEventStream` 协议、相同的 partial 累积
规则、相同的错误编码方式。这样"换了 Provider 行为就变"的 bug 才会在测试里暴露。

三个刻意保留的上游行为：

1. **分块边界随机**。生产代码默认每块 3–5 token（约 12–20 字符），因为真实 Provider
   的分块也不按语义切。用 ``chunk_size=(n, n)`` 固定下来，golden 才可复现。
2. **没有脚本时返回 error 消息**，而不是抛异常。脚本耗尽是一种"上游失败"，失败必须
   编码进流（PLAN S02 契约最后一条）。
3. **改写 api/provider/model**。脚本里写的是"我期望的响应"，不是"哪个模型产生的"；
   最终消息必须如实记录产生它的模型。
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import itertools
import json
import random
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Final

from pi_ai.cancel import CancelToken
from pi_ai.event_stream import AssistantMessageEventStream
from pi_ai.types import (
    AssistantMessage,
    ContentBlock,
    DoneEvent,
    ErrorEvent,
    ImageContent,
    JsonValue,
    Message,
    Model,
    ModelCost,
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
    ToolReference,
    ToolResultMessage,
    TranscriptContext,
    Usage,
    UserMessage,
)
from pi_ai.utils.clock import Clock, SystemClock
from pi_ai.wire import system_message_text

DEFAULT_API: Final[str] = "faux"
DEFAULT_PROVIDER: Final[str] = "faux"
DEFAULT_MODEL_ID: Final[str] = "faux-1"
DEFAULT_MODEL_NAME: Final[str] = "Faux Model"
DEFAULT_BASE_URL: Final[str] = "http://localhost:0"
DEFAULT_MIN_TOKEN_SIZE: Final[int] = 3
DEFAULT_MAX_TOKEN_SIZE: Final[int] = 5

#: ``faux_message()`` 未指定时间戳时的占位值。Provider 克隆脚本响应时用注入的时钟补齐
#: （上游是 ``cloned.timestamp ?? Date.now()``）。0 在这里表示"未指定"，不是一个真实时刻。
_UNSET_TIMESTAMP: Final[int] = 0

#: 自动生成工具调用 id 的序号。上游用"时间戳 + 随机数"，这里用进程内递增——
#: 需要稳定 id 的测试应当显式传入 ``id``，自动 id 只保证同一次运行内不重复。
_TOOL_CALL_SEQ = itertools.count(1)


@dataclass(slots=True)
class FauxProviderState:
    """Provider 的调用计数，供测试断言"这一轮到底调了几次模型"。"""

    call_count: int = 0


#: 动态响应工厂：可以让脚本响应依赖当前上下文、调用序号或模型能力。
#: 返回消息或消息的 awaitable 都支持（上游允许 async 工厂）。
type FauxResponseFactory = Callable[
    [TranscriptContext, StreamOptions | None, FauxProviderState, Model],
    AssistantMessage | Awaitable[AssistantMessage],
]

#: 一条脚本响应：预置消息，或工厂。
type FauxResponse = AssistantMessage | FauxResponseFactory


# ------------------------------------------------------------------ 脚本构造器


#: 助手的三种内容块。图片不能出现在助手消息里（S01 契约），所以这里单独收窄。
type AssistantBlock = TextContent | ThinkingContent | ToolCall


def faux_text(text: str) -> TextContent:
    """构造文本块。"""
    return TextContent(text=text)


def faux_thinking(thinking: str) -> ThinkingContent:
    """构造思考块。

    注意块顺序由 ``faux_message([...])`` 的列表决定：``[thinking, text]`` 与
    ``[text, thinking]`` 会流式产出不同的 ``content_index`` 序列。
    """
    return ThinkingContent(thinking=thinking)


def faux_tool_call(
    name: str,
    arguments: dict[str, JsonValue] | None = None,
    *,
    id: str | None = None,
) -> ToolCall:
    """构造工具调用块。

    ``id`` 必须显式给才能写进 golden；不给时用进程内递增序号（``tool:1``…），
    只保证不重复。
    """
    return ToolCall(
        id=id if id is not None else f"tool:{next(_TOOL_CALL_SEQ)}",
        name=name,
        arguments=dict(arguments or {}),
    )


def faux_message(
    content: str | AssistantBlock | Sequence[AssistantBlock],
    *,
    stop_reason: StopReason = "stop",
    error_message: str | None = None,
    response_id: str | None = None,
    timestamp: int | None = None,
) -> AssistantMessage:
    """构造一条脚本助手消息。

    ``stop_reason`` 决定这条响应怎么终止：``stop``/``length``/``toolUse`` 走 ``done``，
    ``error``/``aborted`` 走 ``error``。``pending`` 是非法终态——流到结尾才发现没有
    终态时，会以 "Faux response ended without a stop reason" 失败（与上游一致）。

    ``timestamp=None`` 表示"由 Provider 用注入时钟补齐"；显式给值可以让 golden 里
    出现固定的历史时间戳。
    """
    blocks = _normalize_content(content)
    return AssistantMessage(
        timestamp=_UNSET_TIMESTAMP if timestamp is None else timestamp,
        content=blocks,
        api=DEFAULT_API,
        provider=DEFAULT_PROVIDER,
        model=DEFAULT_MODEL_ID,
        stop_reason=stop_reason,
        error_message=error_message,
        response_id=response_id,
    )


def _normalize_content(
    content: str | AssistantBlock | Sequence[AssistantBlock],
) -> list[AssistantBlock]:
    if isinstance(content, str):
        return [TextContent(text=content)]
    if isinstance(content, (TextContent, ThinkingContent, ToolCall)):
        return [content]
    return list(content)


# ---------------------------------------------------------------------- Provider


class FauxProvider:
    """按脚本产出响应流的 Provider。

    典型用法::

        faux = FauxProvider(chunk_size=(3, 3))
        faux.set_responses([faux_message("hello")])
        model = faux.get_model()
        stream = faux.stream(model, TranscriptContext(messages=[...]))
        async for event in stream:
            ...
        assert (await stream.result()).content[0].text == "hello"   # type: ignore[union-attr]

    所有流式工作都在后台任务里跑：``stream()`` 立刻返回，生产者边产生边缓冲，
    消费者慢也不会丢事件（上游用 ``queueMicrotask`` 达到同样效果）。
    """

    def __init__(
        self,
        *,
        seed: int = 0,
        chunk_size: tuple[int, int] = (DEFAULT_MIN_TOKEN_SIZE, DEFAULT_MAX_TOKEN_SIZE),
        chunk_delay_ms: float = 0,
        models: Sequence[Model] | None = None,
        clock: Clock | None = None,
        api: str = DEFAULT_API,
        provider: str = DEFAULT_PROVIDER,
    ) -> None:
        low, high = chunk_size
        self._min_token_size = max(1, min(low, high))
        self._max_token_size = max(self._min_token_size, high)
        # 每块之间的停顿（秒）。上游没有这个参数——Python 侧加它是为了 S13 的
        # SIGINT 测试：需要一个**确定慢**的流才能可靠地"在流中途"发信号。
        # 默认 0 等价于上游的 ``await Promise.resolve()``（只让出事件循环）。
        self._chunk_delay = max(0.0, chunk_delay_ms) / 1000
        self._rng = random.Random(seed)
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._api = api
        self._provider = provider
        self._models: tuple[Model, ...] = tuple(models) if models else (self._default_model(),)
        self._responses: list[FauxResponse] = []
        # 后台任务必须有人持有引用，否则可能被 GC；任务结束即移除，不会泄漏。
        self._background: set[asyncio.Task[None]] = set()
        self.state = FauxProviderState()

    # -------------------------------------------------------------- 目录与脚本

    @property
    def api(self) -> str:
        return self._api

    @property
    def provider(self) -> str:
        return self._provider

    @property
    def id(self) -> str:
        """Provider 协议的注册键（与 :attr:`provider` 同值）。

        两个名字并存：``provider`` 是 S02 就有的属性，``id`` 是 S04 的
        :class:`pi_ai.models.Provider` 协议要求（与上游 ``Provider.id`` 对齐）。
        """
        return self._provider

    @property
    def env_keys(self) -> tuple[str, ...]:
        """faux 不需要凭证（keyless），声明为空（S04 的解析规则：空 = 免凭证）。"""
        return ()

    def get_models(self) -> tuple[Model, ...]:
        """当前模型目录。满足 :class:`pi_ai.models.Provider` 协议。"""
        return self._models

    @property
    def models(self) -> tuple[Model, ...]:
        return self._models

    def get_model(self, model_id: str | None = None) -> Model:
        """按 id 取模型；不给 id 时返回第一个（上游 ``getModel()`` 的语义）。

        :raises LookupError: id 不存在。
        """
        if model_id is None:
            return self._models[0]
        for model in self._models:
            if model.id == model_id:
                return model
        known = ", ".join(model.id for model in self._models)
        raise LookupError(f"未知 faux 模型: {model_id}（可用: {known}）")

    def set_responses(self, responses: Sequence[FauxResponse]) -> None:
        """替换待用脚本。未消费的旧脚本被丢弃。"""
        self._responses = list(responses)

    def append_responses(self, responses: Sequence[FauxResponse]) -> None:
        """在队列尾部追加脚本。"""
        self._responses.extend(responses)

    @property
    def pending_response_count(self) -> int:
        return len(self._responses)

    # ------------------------------------------------------------------ 流式入口

    def stream(
        self,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        """开始一次流式响应。立刻返回事件流，生产在后台任务里进行。

        :raises RuntimeError: 不在事件循环内调用。上游的 ``queueMicrotask`` 由 JS 运行时
            隐式提供，Python 必须有一个正在运行的 loop 才能启动生产者。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError(
                "FauxProvider.stream() 必须在事件循环内调用（asyncio.run 或 pytest-asyncio）"
            ) from exc

        stream = AssistantMessageEventStream(self._clock)
        step = self._responses.pop(0) if self._responses else None
        self.state.call_count += 1
        task = loop.create_task(self._run(stream, step, model, context, options))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return stream

    def stream_simple(
        self,
        model: Model,
        context: TranscriptContext,
        options: SimpleStreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        """与 :meth:`stream` 相同。上游 faux 的两个入口共用一条实现。

        ``SimpleStreamOptions`` 比 ``StreamOptions`` 多一个 ``reasoning``；faux 不模拟
        思考强度对响应的影响，所以直接复用 :meth:`stream`。
        """
        return self.stream(model, context, options)

    # -------------------------------------------------------------------- 生产侧

    async def _run(
        self,
        stream: AssistantMessageEventStream,
        step: FauxResponse | None,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None,
    ) -> None:
        try:
            if step is None:
                message = self._with_usage(
                    self._error_message("No more faux responses queued", model), context
                )
                stream.push(ErrorEvent(reason="error", error=message))
                stream.end(message)
                return

            message = await self._resolve(step, model, context, options)
            await self._stream_with_deltas(
                stream, message, options.signal if options is not None else None
            )
        except Exception as exc:
            # 只捕获 Exception：CancelledError 是 BaseException，让它继续传播（取消不该被
            # 伪装成"上游失败"）；下面的 finally 负责把等待中的消费者叫醒。
            message = self._with_usage(self._error_message(str(exc), model), context)
            stream.push(ErrorEvent(reason="error", error=message))
            stream.end(message)
        finally:
            if not stream.closed:
                stream.end()

    async def _resolve(
        self,
        step: FauxResponse,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None,
    ) -> AssistantMessage:
        """把脚本步骤解析成消息：调用工厂、深拷贝、改写模型信息、估算用量。"""
        if isinstance(step, AssistantMessage):
            resolved = step
        else:
            produced = step(context, options, self.state, model)
            resolved = await produced if inspect.isawaitable(produced) else produced
        # 必须深拷贝：脚本里的消息可能被复用，而流的计时会**原地**写 duration_ms。
        # 不拷贝的话第二次回放会带着上一次的耗时。
        cloned = copy.deepcopy(resolved)
        cloned.api = self._api
        cloned.provider = self._provider
        cloned.model = model.id
        if cloned.timestamp == _UNSET_TIMESTAMP:
            cloned.timestamp = self._clock.now_ms()
        return self._with_usage(cloned, context)

    async def _stream_with_deltas(
        self,
        stream: AssistantMessageEventStream,
        message: AssistantMessage,
        signal: CancelToken | None,
    ) -> None:
        partial = replace(message, content=[], stop_reason="pending")
        if _cancelled(signal):
            self._abort(stream, partial)
            return
        stream.push(StartEvent(partial=copy.deepcopy(partial)))

        for index, block in enumerate(message.content):
            if _cancelled(signal):
                self._abort(stream, partial)
                return

            if isinstance(block, ThinkingContent):
                current = ThinkingContent()
                partial.content.append(current)
                stream.push(ThinkingStartEvent(content_index=index, partial=copy.deepcopy(partial)))
                for chunk in self._chunks(block.thinking):
                    await asyncio.sleep(self._chunk_delay)
                    if _cancelled(signal):
                        self._abort(stream, partial)
                        return
                    current.thinking += chunk
                    stream.push(
                        ThinkingDeltaEvent(
                            content_index=index, delta=chunk, partial=copy.deepcopy(partial)
                        )
                    )
                stream.push(
                    ThinkingEndEvent(
                        content_index=index,
                        content=block.thinking,
                        partial=copy.deepcopy(partial),
                    )
                )
                continue

            if isinstance(block, TextContent):
                text_block = TextContent()
                partial.content.append(text_block)
                stream.push(TextStartEvent(content_index=index, partial=copy.deepcopy(partial)))
                for chunk in self._chunks(block.text):
                    await asyncio.sleep(self._chunk_delay)
                    if _cancelled(signal):
                        self._abort(stream, partial)
                        return
                    text_block.text += chunk
                    stream.push(
                        TextDeltaEvent(
                            content_index=index, delta=chunk, partial=copy.deepcopy(partial)
                        )
                    )
                stream.push(
                    TextEndEvent(
                        content_index=index, content=block.text, partial=copy.deepcopy(partial)
                    )
                )
                continue

            call = ToolCall(id=block.id, name=block.name, arguments={})
            partial.content.append(call)
            stream.push(ToolCallStartEvent(content_index=index, partial=copy.deepcopy(partial)))
            # 参数增量是 JSON 文本，但 S02 还没有 streaming JSON 解析器（S03 才做），
            # 所以 partial 里的 arguments 在整个增量期间保持 {}；完整参数在 *_end 事件给出。
            for chunk in self._chunks(_json_text(block.arguments)):
                await asyncio.sleep(self._chunk_delay)
                if _cancelled(signal):
                    self._abort(stream, partial)
                    return
                stream.push(
                    ToolCallDeltaEvent(
                        content_index=index, delta=chunk, partial=copy.deepcopy(partial)
                    )
                )
            call.arguments = dict(block.arguments)
            stream.push(
                ToolCallEndEvent(
                    content_index=index, tool_call=block, partial=copy.deepcopy(partial)
                )
            )

        stop_reason = message.stop_reason
        if stop_reason == "pending":
            raise ValueError("Faux response ended without a stop reason")
        if stop_reason == "aborted":
            stream.push(ErrorEvent(reason="aborted", error=message))
            stream.end(message)
            return
        if stop_reason == "error":
            stream.push(ErrorEvent(reason="error", error=message))
            stream.end(message)
            return
        stream.push(DoneEvent(reason=stop_reason, message=message))
        stream.end(message)

    # ---------------------------------------------------------------------- 内部

    def _abort(self, stream: AssistantMessageEventStream, partial: AssistantMessage) -> None:
        """以 aborted 终止：保留已经流出的部分内容，没有 ``done``，也没有 ``*_end``。"""
        aborted = replace(
            partial,
            stop_reason="aborted",
            error_message="Request was aborted",
            timestamp=self._clock.now_ms(),
        )
        stream.push(ErrorEvent(reason="aborted", error=aborted))
        stream.end(aborted)

    def _error_message(self, text: str, model: Model) -> AssistantMessage:
        return AssistantMessage(
            timestamp=self._clock.now_ms(),
            api=self._api,
            provider=self._provider,
            model=model.id,
            stop_reason="error",
            error_message=text,
        )

    def _chunks(self, text: str) -> list[str]:
        """按随机 token 尺寸切块。空串返回 ``[""]``——与上游一致：空文本块也会发一个空 delta。"""
        chunks: list[str] = []
        index = 0
        while index < len(text):
            token_size = self._rng.randint(self._min_token_size, self._max_token_size)
            char_size = max(1, token_size * 4)
            chunks.append(text[index : index + char_size])
            index += char_size
        return chunks or [""]

    def _with_usage(
        self, message: AssistantMessage, context: TranscriptContext
    ) -> AssistantMessage:
        """按字符数估算用量：prompt 4 字符/token，输出同理。

        这不是精度问题，而是**确定性**问题：用量必须与内容一一对应，才能让 S14/S15
        用 faux 构造"接近上下文上限"的场景。真实 Provider 的 usage 由服务端返回，
        faux 只能估算，于是干脆明说这是估算（价格全部为 0）。

        与上游的差异：不做 prompt cache 模拟（``cache_read``/``cache_write`` 恒为 0），
        因为那需要 ``session_id`` + 缓存保留策略，属于 S14 的可选能力。
        """
        prompt_parts = [f"{item.role}:{_message_to_text(item)}" for item in context.messages]
        prompt_length = _joined_length(prompt_parts)
        output_tokens = (len(_assistant_content_to_text(message.content)) + 3) // 4
        input_tokens = (prompt_length + 3) // 4
        usage = Usage(
            input=input_tokens,
            output=output_tokens,
            total_tokens=input_tokens + output_tokens,
        )
        return replace(message, usage=usage)

    def _default_model(self) -> Model:
        return Model(
            id=DEFAULT_MODEL_ID,
            name=DEFAULT_MODEL_NAME,
            api=self._api,
            provider=self._provider,
            base_url=DEFAULT_BASE_URL,
            reasoning=False,
            input=["text", "image"],
            cost=ModelCost(),
            context_window=128000,
            max_tokens=16384,
        )


def _cancelled(signal: CancelToken | None) -> bool:
    return signal is not None and signal.cancelled


def _joined_length(parts: Sequence[str]) -> int:
    """与上游一致：消息之间用空行（2 字符）连接后的总长度。"""
    if not parts:
        return 0
    return sum(len(part) for part in parts) + 2 * (len(parts) - 1)


def _json_text(value: object) -> str:
    """等价于 JS 的 ``JSON.stringify``：紧凑分隔符、不转义非 ASCII。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _content_to_text(content: str | Sequence[ContentBlock]) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for block in content:
        if isinstance(block, TextContent):
            parts.append(block.text)
        elif isinstance(block, ImageContent):
            # 图片没有文本可算，用"模态 + 数据长度"近似它在 prompt 里的体积。
            parts.append(f"[image:{block.mime_type}:{len(block.data)}]")
    return "\n".join(parts)


def _assistant_content_to_text(content: Sequence[ContentBlock]) -> str:
    parts: list[str] = []
    for block in content:
        if isinstance(block, TextContent):
            parts.append(block.text)
        elif isinstance(block, ThinkingContent):
            parts.append(block.thinking)
        elif isinstance(block, ToolCall):
            parts.append(f"{block.name}:{_json_text(block.arguments)}")
    return "\n".join(parts)


def _tool_json(tool: ToolReference | Tool) -> str:
    """工具声明的紧凑 JSON，仅用于 token 估算。"""
    match tool:
        case ToolReference():
            return _json_text({"name": tool.name})
        case Tool():
            return _json_text(
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                }
            )


def _message_to_text(message: Message) -> str:
    """把一条消息压平成文本，只用于估算 prompt 体积（不影响请求内容）。"""
    match message:
        case SystemMessage():
            parts = [system_message_text(message)]
            parts.extend(f"tool-:{_tool_json(tool)}" for tool in message.tools_removed or [])
            parts.extend(f"tool+:{_tool_json(tool)}" for tool in message.tools_added or [])
            return "\n".join(part for part in parts if part)
        case UserMessage():
            return _content_to_text(message.content)
        case AssistantMessage():
            return _assistant_content_to_text(message.content)
        case ToolResultMessage():
            return "\n".join(
                [message.tool_name, *(_content_to_text([block]) for block in message.content)]
            )


__all__ = [
    "FauxProvider",
    "FauxProviderState",
    "FauxResponse",
    "FauxResponseFactory",
    "faux_message",
    "faux_text",
    "faux_thinking",
    "faux_tool_call",
]
