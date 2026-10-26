"""模型边界层的协议类型。

对应上游 `pi/packages/ai/src/types.ts` 的消息子集：内容块、``Usage``、
四种 LLM 角色消息（system / user / assistant / toolResult），以及系统消息里
声明的工具。Provider、事件流、会话文件都建立在这几个类型之上。

三条约定（PLAN.md S01「契约」一节）：

1. **内部 snake_case，wire camelCase**。类型模块只描述内存形状，不出现任何
   camelCase 字面量；两个方向的映射集中在 :mod:`pi_ai.wire`。
2. **``None`` 表示"不存在"**。写回 wire 时省略该键，而不是写 ``null``。
   唯一的例外是 ``SystemMessage.sections`` 的值：``null`` 在那里表示"删除这一节"，
   与"没提到这一节"是两种不同语义（见 ``sections`` 的注释）。
3. **未知字段进 ``extra``**，写回时合并，显式字段优先。会话恢复必须能读入
   更新版本 Pi 写出的字段而不丢数据——丢掉一个字段，就等于悄悄改了模型的上下文。

``type``/``role`` 这类判别量用 ``ClassVar`` 而不是字段：它们是"这个类是什么"，
不是"这个对象现在是什么"。这样既构造不出 ``type="image"`` 的 ``TextContent``，
也不会让判别量混进 ``__eq__`` 比较。

``default_factory`` 一律写成 ``dict[str, JsonValue]`` / ``list[T]`` 而不是裸的
``dict`` / ``list``：pyright strict 会把裸构造器推断成 ``dict[Unknown, Unknown]``
并报 partially unknown。两种写法运行时等价，只影响类型检查。

时间戳统一是**毫秒整数**（``timestamp``、``duration_ms``）。会话 entry 的
ISO 8601 字符串是另一套时间表示，属于 S09，不在这里。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar, Literal

# --------------------------------------------------------------------------- JSON

# JSON 值。只出现在边界上：内容块参数、工具 schema、details、extra。
# 业务代码不应该把 Any 带出去（PLAN §3.5）；这里用递归别名而不是 Any，
# 是为了让"这个字段只能是 JSON"在类型检查期就能表达。
type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None

# ------------------------------------------------------------------- 枚举 / 字面量

# 上游 StopReason 有 7 个值。``deferred`` 属于延迟结果机制（PLAN §2.6 明确不移植），
# 这里保留字面值只是为了能读入/写回 1.4.0 的会话文件，不实现回取逻辑。
type StopReason = Literal["pending", "stop", "length", "toolUse", "error", "aborted", "deferred"]

# 模型支持的思考级别。``off`` 是"关掉思考"，其余是强度档位。
# 上游 THINKING_LEVELS 少一个 ``off``，两者差这一项，不要混用。
type ModelThinkingLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]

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
    以"参数不合法"失败，而不是在解析层抛异常打断整个回合（S03/S06）。

    ``thoughtSignature``（Google 思考上下文签名）与 ``namespace``（OpenAI
    Responses 动态工具命名空间）按 PLAN §2.6 不做建模，读入时进 ``extra``。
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
    各家 Provider 都直接吃 dict，中间再转一层只会丢信息（PLAN §3.3）。
    """

    name: str = ""
    description: str = ""
    parameters: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    #: 未建模字段（如 ``constrainedSampling``）。
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])


# -------------------------------------------------------------------------- 消息


@dataclass(slots=True, kw_only=True)
class SystemMessage:
    """系统消息：既是提示词，也是工具装载点。

    首条系统消息是系统提示词本体；之后出现的系统消息是**补丁**：

    - ``content`` 追加指令；
    - ``sections`` 按名字替换或删除提示词分节；
    - ``tools_added`` / ``tools_removed`` 改变工具集合。

    把整条转录里的系统消息按顺序重放，就得到"此刻的提示词和工具集"。这是
    Pi 不需要单独维护提示词状态的原因，也是恢复/分支/压缩之后仍然自洽的原因。
    """

    timestamp: int
    #: 文本指令。首条消息上是基础提示词，之后是追加指令。
    #: 允许 ``str`` 或 ``TextContent`` 数组两种形态，读入时**保持原形态**。
    content: str | list[TextContent] = ""
    #: 有序分节：值 ``None`` 表示"删除这一节"，与"没提到这一节"不同。
    #: 节名避免用整数样式的字符串——JS 对象会把它们重排到前面（PARITY.md）。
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
    一定有终态（S02 负责保证这一点）。``api``/``provider``/``model`` 记录的是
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
    #: Provider 原生的思考强度档位；与 Pi 的 ``thinking_level`` 不是一回事。
    provider_thinking_level: str | None = None
    thinking_level: ModelThinkingLevel | None = None
    error_message: str | None = None
    raw_stop_reason: str | None = None
    #: Provider 是否显式结束了本轮。仅用于排查，不影响控制流。
    end_turn: bool | None = None
    #: 从 ``timestamp`` 到响应结束的毫秒数，用单调时钟测量。
    duration_ms: int | None = None
    #: 未建模字段：``deferred``（PLAN §2.6 不移植）、``diagnostics`` 及未来新增字段。
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    role: ClassVar[Literal["assistant"]] = "assistant"


@dataclass(slots=True, kw_only=True)
class ToolResultMessage:
    """工具结果消息：独立消息，通过 ``tool_call_id`` 与助手消息里的调用关联。

    这是"工具结果即消息"的具体形态。它必须是消息而不是日志，否则恢复会话后
    模型看到的上下文会缺一段，也无法解释"这个文件为什么被改过"。

    ``details`` 放结构化信息（截断情况、diff、退出码），只给 UI 和后续工具看；
    模型能看到的只有 ``content``。两者的分工是 S10 的核心设计约束。
    """

    tool_call_id: str
    tool_name: str
    timestamp: int
    content: list[TextContent | ImageContent] = field(
        default_factory=list[TextContent | ImageContent]
    )
    #: 结构化细节（截断、diff、退出码）。JSON ``null`` 与"没有 details"在这里等价：
    #: 写回时省略该键，见 PARITY.md P-01。
    details: JsonValue = None
    usage: Usage | None = None
    is_error: bool = False
    duration_ms: int | None = None
    #: 未建模字段：``nestedCalls``（codemode 嵌套调用记录）及未来新增字段。
    extra: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    role: ClassVar[Literal["toolResult"]] = "toolResult"


#: 能直接进 LLM 请求的四种角色。应用自定义角色（``bashExecution``/``custom``…）
#: 属于 ``AgentMessage``，在 pi_agent（S05）里用 Protocol 表达，不在这里。
#: 这是"转录"与"模型输入"之间唯一的一道闸门：进不来，就去不了 Provider。
type Message = SystemMessage | UserMessage | AssistantMessage | ToolResultMessage

__all__ = [
    "AssistantMessage",
    "ContentBlock",
    "Cost",
    "ImageContent",
    "JsonValue",
    "Message",
    "ModelThinkingLevel",
    "StopReason",
    "SystemMessage",
    "TextContent",
    "ThinkingContent",
    "Tool",
    "ToolCall",
    "ToolReference",
    "ToolResultMessage",
    "Usage",
    "UserMessage",
]
