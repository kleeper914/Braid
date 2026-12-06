"""模型注册、凭证分发与 Stream Facade。

**``Models`` 收请求，把凭证解析好，交给拥有这个模型的 Provider。**

模型目录、传输、凭证是三件事：

- **模型目录**是数据：能力、价格、上下文窗口，会被序列化、被比较、被缓存；
- **Provider** 是传输：同一个 OpenAI 兼容适配器可以对接 DeepSeek、Qwen、vLLM，
  目录换一批 ``Model`` 就行，适配代码不动；
- **凭证**是策略：环境变量、配置文件、显式传参的优先级随时可能因部署形态
  调整，不该焊死在传输代码里。

揉在一起的后果很具体：换一个凭证来源要改 Provider；Provider 想被测试就得
先喂它一个真 Key；模型切换得在两个对象之间同步目录。分开之后，
:mod:`braid_ai.auth` 只认 ``id`` + ``env_keys``，本模块只做注册表与分发，
Provider 只管把归一化后的上下文变成事件流。

两次 ``stream`` 调用的形状差异：

- :meth:`Models.stream` —— **setup 失败编码进流**。同步返回外层流，provider 查找、
  凭证解析在后台任务里做；任何一步失败都变成一条 ``error`` 事件（失败是数据）。
  消费者拿到的是"永远合法的流"，适合 Agent Loop 这种把错误写进转录的场景。
- :meth:`Models.stream_simple` —— **可判定的失败同步抛**。凭证、能力校验在
  返回流之前完成，缺配置直接抛 :class:`ModelsError`。适合应用代码在发起请求前
  就发现"这次注定失败"，不用异步等一个必然报错的流。

错误分级：

- ``"provider"`` —— 找不到 provider、模型与上下文不匹配（能力校验失败）；
- ``"auth"`` —— 凭证解析失败；
- ``"stream"`` —— 分发后流内部失败（由 Provider 编码，本层不产生）。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from typing import Literal, Protocol

from braid_ai.auth import (
    AuthResolver,
    EnvAuthResolver,
    HasEnvKeys,
)
from braid_ai.event_stream import AssistantMessageEventStream
from braid_ai.types import (
    AssistantMessage,
    DoneEvent,
    EffortSelection,
    ErrorEvent,
    ImageContent,
    Model,
    ModelThinkingLevel,
    SimpleStreamOptions,
    StreamOptions,
    ToolResultMessage,
    TranscriptContext,
    UserMessage,
)
from braid_ai.utils.clock import Clock, SystemClock

# ------------------------------------------------------------------------ 错误

#: 错误分级。``stream`` 留给"分发之后"的流内失败，本模块不产生。
type ModelsErrorCode = Literal["provider", "auth", "stream"]


class ModelsError(RuntimeError):
    """``Models`` 层的可预期失败。

    ``code`` 让上层按类别决策，而不是正则匹配消息文本。消息里**永远不含密钥值**——
    只写 provider 名与设置方式。
    """

    def __init__(self, code: ModelsErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


# ------------------------------------------------------------------ 思考级别

#: 全部思考级别，按强度排序。钳制按这个顺序找"最近的支持级别"。
#: ``off`` 也是一档：显式关闭。
EXTENDED_THINKING_LEVELS: tuple[ModelThinkingLevel, ...] = (
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)

#: ``xhigh``/``max`` 之后需要模型目录显式声明才可用。
#: 没有声明 ``thinking_levels`` 的模型仍按这条规则：``reasoning=True`` 最高到 ``high``。
_EXPLICIT_ONLY_LEVELS: frozenset[str] = frozenset({"xhigh", "max"})


def get_supported_thinking_levels(model: Model) -> list[ModelThinkingLevel]:
    """模型支持的思考级别。

    三条规则，按顺序判定：

    1. ``reasoning=False`` 只支持 ``off``；
    2. 目录里写了 ``thinking_levels``，就严格按它走——那是端点自己声明的档位
       （DeepSeek 现在是 low/high/max，OpenAI 的 gpt-6 家族是 low…max），
       钳制不能越过它，否则请求会被端点以 400 拒绝；
    3. 没写就按旧规则：基础五档，``xhigh``/``max`` 需要显式声明。
    """
    if not model.reasoning:
        return ["off"]
    if model.thinking_levels:
        return list(model.thinking_levels)
    return [level for level in EXTENDED_THINKING_LEVELS if level not in _EXPLICIT_ONLY_LEVELS]


def clamp_thinking_level(model: Model, level: ModelThinkingLevel) -> ModelThinkingLevel:
    """把请求的级别钳制到模型支持的最近级别。

    钳制先向上找（``high`` → 支持 ``xhigh`` 的模型上直接升级），到顶再向下找
    （``xhigh`` → 不支持的模型上退到 ``high``）。方向不对称是刻意的：向上钳制
    往往能出更好的结果，宁可"更强"不要"更弱"。
    """
    available = get_supported_thinking_levels(model)
    if level in available:
        return level
    requested = EXTENDED_THINKING_LEVELS.index(level)
    for candidate in EXTENDED_THINKING_LEVELS[requested:]:
        if candidate in available:
            return candidate
    for candidate in reversed(EXTENDED_THINKING_LEVELS[:requested]):
        if candidate in available:
            return candidate
    return available[0]


def resolve_effort(
    model: Model,
    selection: EffortSelection,
    baseline: ModelThinkingLevel = "off",
) -> ModelThinkingLevel:
    """把用户选择解析成这一次请求真正发送的档位。

    ``auto`` 优先使用模型目录里的 ``default_effort``；模型没有声明默认值时沿用
    ``baseline``。不思考的模型无论选什么都是 ``off``，具体档位与模型默认值都要
    经过 :func:`clamp_thinking_level`，避免端点收到不支持的级别。
    """
    if not model.reasoning:
        return "off"
    if selection == "auto":
        requested = model.default_effort if model.default_effort is not None else baseline
    else:
        requested = selection
    return clamp_thinking_level(model, requested)


# ----------------------------------------------------------------- Provider


class Provider(HasEnvKeys, Protocol):
    """Provider 协议：注册进 :class:`Models` 的传输单元。

    只保留注册表需要的传输能力：

    - ``id``：注册表的键，``Model.provider`` 指向它；
    - ``env_keys``：该 Provider 声明的凭证环境变量，解析器按声明顺序取值；
    - :meth:`get_models`：当前已知的模型目录（静态目录直接返回，动态目录
      返回上次刷新的结果）；
    - :meth:`stream` / :meth:`stream_simple`：把归一化后的上下文变成事件流。

    ``get_models()`` 不抛：抛错的 Provider 视为没有模型（best-effort 读取，
    见 :meth:`Models.list_models`）。
    """

    def get_models(self) -> Sequence[Model]: ...

    def stream(
        self,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None = None,
    ) -> AssistantMessageEventStream: ...

    def stream_simple(
        self,
        model: Model,
        context: TranscriptContext,
        options: SimpleStreamOptions | None = None,
    ) -> AssistantMessageEventStream: ...


# ---------------------------------------------------------------------- Models


class Models:
    """运行时 provider 注册表 + 凭证分发。

    provider 表就存在这里，**没有独立的 ModelRegistry**：拆成两个对象就要维护
    两份 provider 表，fake provider 与模型切换都得同步两处。

    典型用法::

        models = Models()                       # 默认从环境变量解析凭证
        models.set_provider(faux)               # 注册（同 id 再注册 = 替换）
        model = models.get_model("faux", "faux-1")
        stream = models.stream_simple(model, context, SimpleStreamOptions())
        async for event in stream:
            ...

    :param auth: 凭证解析链。默认只查环境变量；要挂配置文件就传入
        ``ChainedAuthResolver([EnvAuthResolver(), ConfigFileAuthResolver(path)])``。
        显式参数（``StreamOptions.api_key``）永远优先于这里的结果。
    :param clock: 注入时钟（错误消息的时间戳、流计时）。
    """

    def __init__(
        self,
        *,
        auth: AuthResolver | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._providers: dict[str, Provider] = {}
        self._auth: AuthResolver = auth if auth is not None else EnvAuthResolver()
        self._clock: Clock = clock if clock is not None else SystemClock()
        # 后台转发任务必须有人持有引用，否则可能被 GC；结束即移除。
        self._background: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------ 注册表

    def set_provider(self, provider: Provider) -> None:
        """注册或替换一个 provider（按 ``provider.id`` 幂等替换）。

        同一 id 再次注册视为**替换**：模型切换、
        测试里换 fake provider 都靠这个语义，不需要先删再插。

        注册时校验该 provider 的模型目录内**没有重复 id**——``provider/model``
        是模型的唯一标识，目录里出现两个同 id 会让 ``get_model`` 的查找结果
        取决于列表顺序。尽早失败比静默取第一个好。目录读不出来时跳过校验：
        与 :meth:`list_models` 用同一条 best-effort 规则，否则一个目录暂时
        不可用的 provider 连注册都进不去。

        :raises ValueError: 同一 provider 的模型目录里有重复 id。
        """
        seen: set[str] = set()
        for model in _safe_models(provider):
            if model.id in seen:
                raise ValueError(f"Provider {provider.id} 的模型目录有重复 id: {model.id}")
            seen.add(model.id)
        self._providers[provider.id] = provider

    def get_provider(self, provider_id: str) -> Provider | None:
        """按 id 取 provider；不存在返回 ``None``。"""
        return self._providers.get(provider_id)

    def get_model(self, provider_id: str, model_id: str) -> Model | None:
        """按 ``provider/model`` 查模型；任一段不存在返回 ``None``。"""
        provider = self._providers.get(provider_id)
        if provider is None:
            return None
        for model in _safe_models(provider):
            if model.id == model_id:
                return model
        return None

    def list_models(self, provider_id: str | None = None) -> list[Model]:
        """列模型目录。给 ``provider_id`` 只列一家，不给列全部。

        best-effort：某个 provider 的 ``get_models()`` 抛异常时，
        它贡献零个模型，其余 provider 不受影响。注册表是运行时拼起来的，
        一个行为异常的 provider 不应该拖垮整个目录读取。
        """
        if provider_id is not None:
            provider = self._providers.get(provider_id)
            if provider is None:
                return []
            return list(_safe_models(provider))
        models: list[Model] = []
        for provider in self._providers.values():
            models.extend(_safe_models(provider))
        return models

    # ------------------------------------------------------------------ 分发

    def stream(
        self,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        """流式入口：setup 失败编码进流。

        同步返回外层流；provider 查找、凭证解析、能力校验、内层流的消费全部
        在后台任务里进行。任何一步失败都变成一条 ``error`` 事件（最终消息的
        ``stop_reason="error"``），**不抛异常**——除非调用时没有运行中的事件循环。

        :raises RuntimeError: 不在事件循环内调用（与 Provider 层的规则一致）。
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError(
                "Models.stream() 必须在事件循环内调用（asyncio.run 或 pytest-asyncio）"
            ) from exc

        stream = AssistantMessageEventStream(self._clock)
        task = loop.create_task(self._forward(stream, model, context, options))
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        # 外层流被关闭时停掉转发任务；转发任务的 finally 再把内层流关掉，
        # 这样"消费者走了"能一路传到 Provider 的 HTTP 连接。
        stream.close_with(task)
        return stream

    def stream_simple(
        self,
        model: Model,
        context: TranscriptContext,
        options: SimpleStreamOptions | None = None,
    ) -> AssistantMessageEventStream:
        """简单入口：可判定的失败在返回流之前同步抛。

        检查顺序（每一步都可能抛 :class:`ModelsError`）：

        1. provider 存在（``code="provider"``）；
        2. 上下文与模型能力匹配（``code="provider"``）；
        3. 凭证可解析（``code="auth"``，消息包含 provider 名与全部设置方式）。

        通过后把解析出的凭证与**钳制后的思考级别**写进传给 Provider 的选项
        （复制一份，不动调用方的对象），再把请求交给
        ``provider.stream_simple``——返回流之后的失败由 Provider 编码进流。

        :param options: ``reasoning`` 会经 :func:`clamp_thinking_level` 钳制到
            模型支持的最近级别（如 ``high`` → 不支持 reasoning 的模型上变 ``off``）。
        """
        provider = self._require_provider(model)
        _assert_input_supported(model, context)
        api_key = self._resolve_api_key(model, provider, options)
        base: SimpleStreamOptions = (
            SimpleStreamOptions(api_key=api_key)
            if options is None
            else replace(options, api_key=api_key)
        )
        merged = _apply_reasoning(model, base)
        assert isinstance(merged, SimpleStreamOptions)  # 收窄：base 一定是 simple 选项
        return provider.stream_simple(model, context, merged)

    # -------------------------------------------------------------------- 内部

    def _require_provider(self, model: Model) -> Provider:
        """查模型归属的 provider；未知 provider 是 ``"provider"`` 级错误。

        消息固定为 ``Unknown provider: ${model.provider}``，便于在"目录写错
        provider 字段"的场景里对照排查。
        """
        provider = self._providers.get(model.provider)
        if provider is None:
            raise ModelsError("provider", f"Unknown provider: {model.provider}")
        return provider

    def _resolve_api_key(
        self,
        model: Model,
        provider: Provider,
        options: StreamOptions | None,
    ) -> str | None:
        """凭证优先级：显式参数 > 解析链。

        ``env_keys`` 为空的 provider 视为 keyless（"本地免密服务"这种形态），
        解析不到凭证不算错误；声明了 ``env_keys`` 却解析不到，才是
        "Provider is not configured"——消息里列出该 provider 的全部环境变量名，
        缺什么一眼可见，但**不含任何密钥值**。
        """
        if options is not None and options.api_key:
            return options.api_key
        resolved = self._auth.resolve(provider)
        if resolved:
            return resolved
        if not provider.env_keys:
            return None
        env_names = ", ".join(provider.env_keys)
        raise ModelsError(
            "auth",
            f"Provider is not configured: {model.provider}。"
            f"三种设置方式：StreamOptions(api_key=...)，"
            f"环境变量（{env_names}），或在 AuthResolver 的配置文件里给 "
            f'"{model.provider}" 一项。',
        )

    async def _forward(
        self,
        stream: AssistantMessageEventStream,
        model: Model,
        context: TranscriptContext,
        options: StreamOptions | None,
    ) -> None:
        """``stream`` 的后台任务：做 setup、消费内层流、把结果交给外层流。

        内层流的终止事件（``done``/``error``）携带最终消息，转发完以它结束外层
        流——不依赖 ``inner.result()``：外层自己的 ``result()`` 语义由终止事件
        决定，两次写入是幂等的（``EventStream`` 已保证）。

        ``finally`` 里关闭内层流：外层被 ``aclose()`` 时这个任务会被取消，
        ``async for`` 随之中断，内层流不关的话生产者会继续跑完整个请求。
        """
        inner: AssistantMessageEventStream | None = None
        try:
            provider = self._require_provider(model)
            _assert_input_supported(model, context)
            api_key = self._resolve_api_key(model, provider, options)
            # 调用方没给 options 时也要把解析出的凭证送到 Provider：
            # "用了环境变量里的 Key"这条路径不能要求调用方先造一个空选项对象。
            if options is not None:
                merged: StreamOptions | None = _apply_reasoning(
                    model, replace(options, api_key=api_key)
                )
            elif api_key is not None:
                merged = StreamOptions(api_key=api_key)
            else:
                merged = None
            inner = provider.stream(model, context, merged)
            final: AssistantMessage | None = None
            async for event in inner:
                stream.push(event)
                if isinstance(event, DoneEvent):
                    final = event.message
                elif isinstance(event, ErrorEvent):
                    final = event.error
            stream.end(final)
        except Exception as exc:
            # setup 失败（未知 provider / 缺凭证 / 能力不匹配 / 内层流同步抛错）
            # 编码成 error 事件——这是本入口的契约。
            error = _setup_error_message(model, exc, self._clock)
            stream.push(ErrorEvent(reason="error", error=error))
            stream.end(error)
        finally:
            if inner is not None:
                await inner.aclose()


def _apply_reasoning(model: Model, options: StreamOptions) -> StreamOptions:
    """把 ``SimpleStreamOptions.reasoning`` 钳制后翻译成 Provider 认的请求参数。

    ``reasoning`` 是"我要多强的思考"，``reasoning_effort`` 是 Provider 的字段名。翻译
    发生在这一层（而不是 Provider 里），是因为两者之间的映射要查模型能力：不支持
    reasoning 的模型上 ``high`` 必须退成"不传"。

    ``stream`` 与 ``stream_simple`` 共用这一段：调用方把 ``SimpleStreamOptions`` 交给
    哪个入口，请求体都应当一样，差别只在失败时机。少了这一步，走
    ``stream`` 的调用方（Agent Loop）设置的思考级别会被悄悄丢掉。
    """
    if not isinstance(options, SimpleStreamOptions):
        return options
    requested = options.reasoning
    clamped = clamp_thinking_level(model, requested) if requested is not None else None
    effort = None if clamped in (None, "off") else clamped
    return replace(options, reasoning=clamped, reasoning_effort=effort)


def _safe_models(provider: Provider) -> Sequence[Model]:
    """best-effort 读取目录：抛错的 provider 视为没有模型。"""
    try:
        return provider.get_models()
    except Exception:
        return ()


def _assert_input_supported(model: Model, context: TranscriptContext) -> None:
    """能力校验：不支持图片的模型收到图片时报错，而不是静默丢弃。

    只查 user 与 toolResult 消息的 content——assistant 消息的 content 类型上
    就不允许出现图片，系统消息只有文本。
    """
    if "image" in model.input:
        return
    for message in context.messages:
        if isinstance(message, (UserMessage, ToolResultMessage)) and any(
            isinstance(block, ImageContent) for block in _content_blocks(message.content)
        ):
            raise ModelsError(
                "provider",
                f"Model {model.provider}/{model.id} does not accept image input",
            )


def _content_blocks(content: str | Sequence[object]) -> Sequence[object]:
    """消息 content 的块形态；``str`` 形态没有图片可查。"""
    if isinstance(content, str):
        return ()
    return content


def _setup_error_message(model: Model, error: Exception, clock: Clock) -> AssistantMessage:
    """把 setup 异常变成最终 error 消息。

    消息带零值 usage：它要作为最终消息进转录，消费方（UI、用量统计）不该
    再为"没发出去的请求"写一栏账。
    """
    return AssistantMessage(
        timestamp=clock.now_ms(),
        api=model.api,
        provider=model.provider,
        model=model.id,
        stop_reason="error",
        error_message=str(error),
    )


__all__ = [
    "EXTENDED_THINKING_LEVELS",
    "Models",
    "ModelsError",
    "ModelsErrorCode",
    "Provider",
    "clamp_thinking_level",
    "get_supported_thinking_levels",
    "resolve_effort",
]
