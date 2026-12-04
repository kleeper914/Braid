"""模型边界层的协议类型。

内容块、``Usage``、四种 LLM 角色消息（system / user / assistant / toolResult），以及
系统消息里声明的工具。Provider、事件流、会话文件都建立在这几个类型之上。

三组"边界形状"也在这个模块：

- ``Model`` / ``ModelCost``：Provider 的入参之一，不是会话状态；
- ``TranscriptContext`` / ``StreamOptions``：一次请求的上下文与选项；
- ``AssistantMessageEvent`` 及其 12 个事件类：流式响应的线上协议。

三条约定：

1. **内部 snake_case，wire camelCase**。类型模块只描述内存形状，不出现任何
   camelCase 字面量；两个方向的映射集中在 :mod:`braid_ai.wire`。
2. **``None`` 表示"不存在"**。写回 wire 时省略该键，而不是写 ``null``。
   唯一的例外是 ``SystemMessage.sections`` 的值：``null`` 在那里表示"删除这一节"，
   与"没提到这一节"是两种不同语义（见 ``sections`` 的注释）。
3. **未知字段进 ``extra``**，写回时合并，显式字段优先。会话恢复必须能读入
   更新版本写出的字段而不丢数据——丢掉一个字段，就等于悄悄改了模型的上下文。

``type``/``role`` 这类判别量用 ``ClassVar`` 而不是字段：它们是"这个类是什么"，
不是"这个对象现在是什么"。这样既构造不出 ``type="image"`` 的 ``TextContent``，
也不会让判别量混进 ``__eq__`` 比较。

``default_factory`` 一律写成 ``dict[str, JsonValue]`` / ``list[T]`` 而不是裸的
``dict`` / ``list``：pyright strict 会把裸构造器推断成 ``dict[Unknown, Unknown]``
并报 partially unknown。两种写法运行时等价，只影响类型检查。

时间戳统一是**毫秒整数**（``timestamp``、``duration_ms``）。会话 entry 的
ISO 8601 字符串是另一套时间表示，不在这里。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar, Literal

from braid_ai.cancel import CancelToken

# --------------------------------------------------------------------------- JSON

# JSON 值。只出现在边界上：内容块参数、工具 schema、details、extra。
# 业务代码不应该把 Any 带出去；这里用递归别名而不是 Any，
# 是为了让"这个字段只能是 JSON"在类型检查期就能表达。
type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None

# ------------------------------------------------------------------- 枚举 / 字面量

# ``deferred`` 属于延迟结果机制，这里保留字面值只是为了能读入/写回会话文件，
# 不实现回取逻辑。
type StopReason = Literal["pending", "stop", "length", "toolUse", "error", "aborted", "deferred"]

# 模型支持的思考级别。``off`` 是"关掉思考"，其余是强度档位。
type ModelThinkingLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]

#: 用户在 ``/effort`` 与启动参数里的选择。``auto`` 跟随模型自己的默认档位。
type EffortSelection = ModelThinkingLevel | Literal["auto"]

# ------------------------------------------------------------------------ 内容块


@dataclass(slots=True)
class TextContent:
    """文本块。``text_signature`` 是 Provider 私有元数据，原样透传、不解释。"""

    text: str = ""
    text_signature: str | None = None

    type: ClassVar[Literal["text"]] = "text"


@dataclass(slots=True)
class ThinkingContent:
    """思考块。

    ``thinking_signature`` 是 Provider 的重放数据（Anthropic 的 signature、
    Google 的 thoughtSignature），必须原样回传，否则多轮对话会 400。
    ``redacted`` 为真时表示被安全策略遮蔽：可见文本是占位符，真正的加密载荷
    在 ``thinking_signature`` 里。
    """

    thinking: str = ""
    thinking_signature: str | None = None
    redacted: bool = False

    type: ClassVar[Literal["thinking"]] = "thinking"


@dataclass(slots=True)
class ImageContent:
    """图片块。``data`` 是 base64 原文，不带 ``data:`` 前缀。"""

    data: str = ""
    mime_type: str = ""

    type: ClassVar[Literal["image"]] = "image"


@dataclass(slots=True)
class ToolCall:
    """工具调用块。

    ``arguments`` 是模型给出的 JSON 对象。参数不是合法 JSON 对象时，``arguments``
    为 ``{}``，问题记在 ``arguments_error`` 里——这样 Agent Loop 的参数校验会
    以"参数不合法"失败，而不是在解析层抛异常打断整个回合。

    ``thoughtSignature``（Google 思考上下文签名）与 ``namespace``（OpenAI
    Responses 动态工具命名空间）不做建模，读入时进 ``extra``。
    """

    id: str = ""
    name: str = ""
    arguments: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    arguments_error: str | None = None
    #: 未建模字段（``thoughtSignature``、``namespace`` 及未来新增字段）。
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    type: ClassVar[Literal["toolCall"]] = "toolCall"


#: 四种内容块的联合。用于"只关心是不是内容块"的位置（如 ``content_text``）。
type ContentBlock = TextContent | ImageContent | ThinkingContent | ToolCall

# ------------------------------------------------------------------------- Usage


@dataclass(slots=True)
class Cost:
    """按模型目录价格推算的费用（美元）。``total_from_provider`` 为真表示
    ``total`` 是 Provider 自报的账单金额，而不是估算。"""

    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0
    total: float = 0.0
    total_from_provider: bool | None = None


@dataclass(slots=True)
class Usage:
    """一次模型调用的用量。

    ``reasoning`` 是 ``output`` 的**子集**，已经包含在 ``output`` 里，不要再加一次。
    ``cache_write_1h`` 是 ``cache_write`` 中用 1 小时保留策略写入的部分，只有
    Anthropic 会分开报。
    """

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    total_tokens: int = 0
    cost: Cost = field(default_factory=Cost)
    cache_write_1h: int | None = None
    reasoning: int | None = None


# -------------------------------------------------------------------------- 工具


@dataclass(slots=True)
class ToolReference:
    """只按名字引用一个工具（``toolsRemoved`` 用）。"""

    name: str = ""
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


@dataclass(slots=True)
class Tool:
    """模型可见的工具声明：名字、描述、JSON Schema 参数。

    ``parameters`` 是原始 JSON Schema（``dict``），不是 pydantic 模型——MCP 和
    各家 Provider 都直接吃 dict，中间再转一层只会丢信息。
    """

    name: str = ""
    description: str = ""
    parameters: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    #: 未建模字段（如 ``constrainedSampling``）。
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


# -------------------------------------------------------------------------- 模型


@dataclass(slots=True)
class ModelCost:
    """模型目录里的单价（美元 / 百万 token）。

    与 :class:`Cost` 是两个东西：``Cost`` 是**一次调用**的账单（带 ``total`` 与
    ``total_from_provider``），``ModelCost`` 是**价目表**（只有四个单价）。
    合用一个类会让"这次花了多少钱"和"这个模型多少钱"混为一谈。
    """

    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0


#: 模型支持的输入模态，按需扩展；目前只有文本与图片会影响请求构造。
type ModelInput = Literal["text", "image"]


@dataclass(slots=True, kw_only=True)
class Model:
    """模型目录项：能力、价格、上下文窗口。

    这是**纯数据**，不持有 HTTP 客户端、凭证或重试策略。传输细节
    属于 Provider，认证属于 ``AuthResolver``，三者分开才能单独测试与替换。

    ``api`` 决定用哪个适配器（``openai-completions``/``anthropic-messages``/``faux``…），
    ``provider`` 决定向谁取凭证；两者合起来唯一标识一个模型，所以 ``Model`` 不能被
    "当前选中的模型"这类会话状态复用——历史消息里记录的永远是产生它的那个模型。
    """

    id: str
    name: str
    api: str
    provider: str
    base_url: str = ""
    reasoning: bool = False
    #: 可接受的输入模态。不支持 ``image`` 的模型收到图片时应当返回错误，而不是静默丢弃。
    input: list[ModelInput] = field(default_factory=lambda: ["text"])
    cost: ModelCost = field(default_factory=ModelCost)
    context_window: int = 0
    max_tokens: int = 0
    #: 这个模型真实接受的思考档位，空表示"按 ``reasoning`` 推断"，只记录哪几档可用。
    #: 声明之后 ``xhigh``/``max`` 才可能出现在钳制结果里，``minimal``/``medium``
    #: 也会被如实排除。
    thinking_levels: tuple[ModelThinkingLevel, ...] = ()
    #: 模型自己的默认思考档位。``auto`` 选择与没有用户配置时都以它为基准。
    default_effort: ModelThinkingLevel | None = None


# -------------------------------------------------------------------------- 消息


@dataclass(slots=True, kw_only=True)
class SystemMessage:
    """系统消息：既是提示词，也是工具装载点。

    首条系统消息是系统提示词本体；之后出现的系统消息是**补丁**：

    - ``content`` 追加指令；
    - ``sections`` 按名字替换或删除提示词分节；
    - ``tools_added`` / ``tools_removed`` 改变工具集合。

    把整条转录里的系统消息按顺序重放，就得到"此刻的提示词和工具集"。这是
    不需要单独维护提示词状态的原因，也是恢复/分支/压缩之后仍然自洽的原因。
    """

    timestamp: int
    #: 文本指令。首条消息上是基础提示词，之后是追加指令。
    #: 允许 ``str`` 或 ``TextContent`` 数组两种形态，读入时**保持原形态**。
    content: str | list[TextContent] = ""
    #: 有序分节：值 ``None`` 表示"删除这一节"，与"没提到这一节"不同。
    #: 节名避免用整数样式的字符串——JS 对象会把它们重排到前面。
    sections: dict[str, str | None] | None = None
    #: 从这一刻起可用的工具（完整声明）。
    tools_added: list[Tool] | None = None
    #: 从这一刻起失效的工具（按名字引用）。
    tools_removed: list[ToolReference] | None = None
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    role: ClassVar[Literal["system"]] = "system"


@dataclass(slots=True, kw_only=True)
class UserMessage:
    """用户消息。``content`` 同样是 ``str`` 或内容块数组，两种形态都合法。"""

    timestamp: int
    content: str | list[TextContent | ImageContent] = ""
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    role: ClassVar[Literal["user"]] = "user"


@dataclass(slots=True, kw_only=True)
class AssistantMessage:
    """助手消息：一次模型响应的完整结果。

    ``stop_reason="pending"`` 只出现在流式过程中的部分消息上；写入会话的助手消息
    一定有终态。``api``/``provider``/``model`` 记录的是
    **产生这条消息的那个模型**，所以切换模型后历史消息仍然如实反映当时情况。
    """

    timestamp: int
    content: list[TextContent | ThinkingContent | ToolCall] = field(
        default_factory=list[TextContent | ThinkingContent | ToolCall]
    )
    api: str = ""
    provider: str = ""
    model: str = ""
    usage: Usage = field(default_factory=Usage)
    stop_reason: StopReason = "pending"
    #: Provider 自报的实际模型名，可能等于 ``model``，也可能是路由后的具体版本。
    response_model: str | None = None
    response_id: str | None = None
    #: Provider 原生的思考强度档位；与 ``thinking_level`` 不是一回事。
    provider_thinking_level: str | None = None
    thinking_level: ModelThinkingLevel | None = None
    error_message: str | None = None
    raw_stop_reason: str | None = None
    #: Provider 是否显式结束了本轮。仅用于排查，不影响控制流。
    end_turn: bool | None = None
    #: 从 ``timestamp`` 到响应结束的毫秒数，用单调时钟测量。
    duration_ms: int | None = None
    #: 未建模字段：``deferred``、``diagnostics`` 及未来新增字段。
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    role: ClassVar[Literal["assistant"]] = "assistant"


@dataclass(slots=True, kw_only=True)
class ToolResultMessage:
    """工具结果消息：独立消息，通过 ``tool_call_id`` 与助手消息里的调用关联。

    这是"工具结果即消息"的具体形态。它必须是消息而不是日志，否则恢复会话后
    模型看到的上下文会缺一段，也无法解释"这个文件为什么被改过"。

    ``details`` 放结构化信息（截断情况、diff、退出码），只给 UI 和后续工具看；
    模型能看到的只有 ``content``。两者的分工是核心设计约束。
    """

    tool_call_id: str
    tool_name: str
    timestamp: int
    content: list[TextContent | ImageContent] = field(
        default_factory=list[TextContent | ImageContent]
    )
    #: 结构化细节（截断、diff、退出码）。JSON ``null`` 与"没有 details"在这里等价：
    #: 写回时省略该键。
    details: JsonValue = None
    usage: Usage | None = None
    is_error: bool = False
    duration_ms: int | None = None
    #: 未建模字段：``nestedCalls``（codemode 嵌套调用记录）及未来新增字段。
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    role: ClassVar[Literal["toolResult"]] = "toolResult"


#: 能直接进 LLM 请求的四种角色。应用自定义角色（``bashExecution``/``custom``…）
#: 属于 ``AgentMessage``，在 braid_agent 里用 Protocol 表达，不在这里。
#: 这是"转录"与"模型输入"之间唯一的一道闸门：进不来，就去不了 Provider。
type Message = SystemMessage | UserMessage | AssistantMessage | ToolResultMessage

# ------------------------------------------------------------------ 请求上下文

#: 提示词缓存断点的位置。一个断点缓存"从请求开头到它所在位置"的全部内容，
#: 所以三处按 ``tools`` → ``system`` → ``messages`` 的顺序是同一个前缀的三个截断点。
#:
#: - ``tools``：最后一个工具声明之后；
#: - ``system``：系统提示词之后；
#: - ``messages``：最后一条消息的最后一个内容块之后（每次请求都往后挪一格）。
#:
#: 只有需要显式标记的协议会用它（Anthropic 的 ``cache_control``）。OpenAI 兼容端点
#: 由服务端自动命中前缀，这个字段被忽略。
type CacheAnchor = Literal["tools", "system", "messages"]

#: 全部断点位置，按请求里的先后排列。配置校验与文档都用这一份，不另抄一遍。
CACHE_ANCHORS: tuple[CacheAnchor, ...] = ("tools", "system", "messages")


@dataclass(slots=True)
class TranscriptContext:
    """Provider 收到的请求上下文，**只有消息**。

    提示词与工具声明都不在这里：它们是转录里系统消息的一部分
    （``SystemMessage.sections`` / ``tools_added``）。这不是省略，而是设计——把
    "模型能看到的工具"存进请求参数，压缩、分支、恢复之后就没人知道当时声明了什么。
    Python 没有类型品牌可用，靠调用方在 ``Models.stream`` 里完成归一化，
    保证"未归一化的裸 context 进不了 Provider"。
    """

    messages: list[Message] = field(default_factory=list[Message])


@dataclass(slots=True, kw_only=True)
class StreamOptions:
    """一次流式请求的可选项：控制流一条，请求参数若干。

    字段按"是否影响控制流"分成两组，这个区分不是洁癖：

    - ``signal`` 是**唯一影响控制流**的选项。取消必须能在流内部被观察到（每读到一个
      SSE 帧检查一次），否则"取消后不再产生事件"这条契约无从实现。
    - 其余字段（``api_key``/``headers``/``temperature``/``max_tokens``/``tool_choice``/
      ``reasoning_effort``）只进请求体或请求头，不参与任何分支判断。把它们和 ``signal``
      混在一起读，是"重试逻辑误判取消"这类 bug 的来源。

    ``None`` 一律表示"没设置"，而不是"设成空值"：Provider 构造请求时省略该键，
    让服务端的默认值生效。想显式关闭某个能力，请用 Provider 的配置项，不要用 ``None``。
    """

    signal: CancelToken | None = None
    #: 显式凭证。优先级：这里 > Provider 配置 > 环境变量。
    api_key: str | None = None
    #: 额外请求头，覆盖 Provider 配置里的同名项。
    headers: dict[str, str] | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    #: 原样透传：``"auto"``/``"none"``/``"required"`` 或 ``{"type": "function", ...}``。
    tool_choice: JsonValue = None
    #: OpenAI 风格的思考强度（``minimal``…``max``）。不支持的模型上 Provider 应忽略。
    reasoning_effort: str | None = None
    #: 提示词缓存断点。``None`` 表示"用 Provider 配置的默认值"，``()`` 表示显式不要
    #: 断点。标记位置见 :data:`CacheAnchor`；协议不需要显式标记时这个字段没有作用。
    cache_breakpoints: tuple[CacheAnchor, ...] | None = None


@dataclass(slots=True, kw_only=True)
class SimpleStreamOptions(StreamOptions):
    """面向调用方的"简单"选项：只表达"我要多强的思考"，不表达厂商私有参数。

    ``Models.stream_simple`` 用它，Provider 负责把 ``reasoning`` 翻译成自己的
    字段（OpenAI 兼容端点是 ``reasoning_effort``）。这样上层不需要知道 "qwen 用
    ``enable_thinking``、zai 用 ``thinking.type``" 这类矩阵。
    """

    #: 期望的思考级别。``None``/``"off"`` 都表示不开启；``"off"`` 是显式声明。
    reasoning: ModelThinkingLevel | None = None


# -------------------------------------------------------------------- 事件协议


@dataclass(slots=True, kw_only=True)
class StartEvent:
    """响应开始。``partial`` 是空内容 + ``stop_reason="pending"`` 的消息。"""

    partial: AssistantMessage

    type: ClassVar[Literal["start"]] = "start"


@dataclass(slots=True, kw_only=True)
class TextStartEvent:
    """一个文本块开始。此刻 ``partial`` 里该块存在但为空。"""

    content_index: int
    partial: AssistantMessage

    type: ClassVar[Literal["text_start"]] = "text_start"


@dataclass(slots=True, kw_only=True)
class TextDeltaEvent:
    """文本增量。``delta`` 只含新增字符，消费方自行累积。"""

    content_index: int
    delta: str
    partial: AssistantMessage

    type: ClassVar[Literal["text_delta"]] = "text_delta"


@dataclass(slots=True, kw_only=True)
class TextEndEvent:
    """文本块结束。``content`` 是权威全文，用来校正增量累积的偏差。"""

    content_index: int
    content: str
    partial: AssistantMessage

    type: ClassVar[Literal["text_end"]] = "text_end"


@dataclass(slots=True, kw_only=True)
class ThinkingStartEvent:
    content_index: int
    partial: AssistantMessage

    type: ClassVar[Literal["thinking_start"]] = "thinking_start"


@dataclass(slots=True, kw_only=True)
class ThinkingDeltaEvent:
    content_index: int
    delta: str
    partial: AssistantMessage

    type: ClassVar[Literal["thinking_delta"]] = "thinking_delta"


@dataclass(slots=True, kw_only=True)
class ThinkingEndEvent:
    content_index: int
    content: str
    partial: AssistantMessage

    type: ClassVar[Literal["thinking_end"]] = "thinking_end"


@dataclass(slots=True, kw_only=True)
class ToolCallStartEvent:
    """工具调用开始。

    此处 ``partial`` 里的 ``arguments`` 可能是 ``{}``，也可能是已解析出的前缀——取决于
    Provider。**不要在这条事件上执行工具**，只有 :class:`ToolCallEndEvent` 的参数可信。
    """

    content_index: int
    partial: AssistantMessage

    type: ClassVar[Literal["toolcall_start"]] = "toolcall_start"


@dataclass(slots=True, kw_only=True)
class ToolCallDeltaEvent:
    """工具参数增量：一段 JSON 文本，拼接起来才是完整参数。"""

    content_index: int
    delta: str
    partial: AssistantMessage

    type: ClassVar[Literal["toolcall_delta"]] = "toolcall_delta"


@dataclass(slots=True, kw_only=True)
class ToolCallEndEvent:
    """工具调用结束。``tool_call`` 携带完整、已解析的参数对象。"""

    content_index: int
    tool_call: ToolCall
    partial: AssistantMessage

    type: ClassVar[Literal["toolcall_end"]] = "toolcall_end"


@dataclass(slots=True, kw_only=True)
class DoneEvent:
    """成功终止：``message`` 是最终消息，也就是要写进转录的那一条。

    ``done`` 与"迭代器关闭"是两件事：``done`` 携带结果，关闭只表示没有更多事件。
    只监听关闭的消费方拿不到最终消息，也就没法把助手消息落盘。
    """

    reason: Literal["stop", "length", "toolUse", "deferred"]
    message: AssistantMessage

    type: ClassVar[Literal["done"]] = "done"


@dataclass(slots=True, kw_only=True)
class ErrorEvent:
    """失败终止：``error`` 本身就是最终助手消息，``stop_reason`` 为 error/aborted。

    失败不是异常，而是**一条消息**：它是转录的一部分，恢复后模型知道上一次尝试失败了。
    这也是"Provider 失败必须编码进流"的具体形态。
    """

    reason: Literal["aborted", "error"]
    error: AssistantMessage

    type: ClassVar[Literal["error"]] = "error"


#: 事件协议。顺序契约：``start`` →（每个内容块 ``*_start``/``*_delta``/``*_end``）→
#: ``done`` 或 ``error``。``*_delta``/``done`` 绝不出现在 ``start`` 之前。
#:
#: ``partial`` 是"截至目前的完整消息**副本**"。每次 emit 前深拷贝，订阅者改坏一份
#: 不会污染其他事件与转录。
type AssistantMessageEvent = (
    StartEvent
    | TextStartEvent
    | TextDeltaEvent
    | TextEndEvent
    | ThinkingStartEvent
    | ThinkingDeltaEvent
    | ThinkingEndEvent
    | ToolCallStartEvent
    | ToolCallDeltaEvent
    | ToolCallEndEvent
    | DoneEvent
    | ErrorEvent
)

__all__ = [
    "CACHE_ANCHORS",
    "AssistantMessage",
    "AssistantMessageEvent",
    "CacheAnchor",
    "ContentBlock",
    "Cost",
    "DoneEvent",
    "ErrorEvent",
    "ImageContent",
    "JsonValue",
    "Message",
    "Model",
    "ModelCost",
    "ModelInput",
    "ModelThinkingLevel",
    "SimpleStreamOptions",
    "StartEvent",
    "StopReason",
    "StreamOptions",
    "SystemMessage",
    "TextContent",
    "TextDeltaEvent",
    "TextEndEvent",
    "TextStartEvent",
    "ThinkingContent",
    "ThinkingDeltaEvent",
    "ThinkingEndEvent",
    "ThinkingStartEvent",
    "Tool",
    "ToolCall",
    "ToolCallDeltaEvent",
    "ToolCallEndEvent",
    "ToolCallStartEvent",
    "ToolReference",
    "ToolResultMessage",
    "TranscriptContext",
    "Usage",
    "UserMessage",
]
