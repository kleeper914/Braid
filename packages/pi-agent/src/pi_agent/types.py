"""Agent 内核的类型：转录、一次 run 的配置、回合事件。

对应上游 `pi/packages/agent/src/types.ts`。这个模块只描述"循环与外界之间的契约"，
不含任何控制流；控制流在同目录的 :mod:`pi_agent.loop`。

四组类型，职责严格分开：

- :class:`AgentMessage` —— **转录里的一条消息**。只看 ``role``，比 LLM 能理解的四种
  角色更宽：应用可以塞自定义角色（上游用声明合并扩展，Python 用 Protocol 结构化匹配），
  由 ``convert_to_llm`` 决定哪些进模型、怎么转换。
- :class:`AgentContext` —— 一次 run 的输入快照：此刻的转录（S06 起还有可执行工具）。
- :class:`AgentLoopConfig` —— run 期间的可替换配置：模型、两个上下文钩子、凭证钩子、
  流式选项、时钟。循环本身不读环境变量、不建 HTTP 客户端。
- :class:`AgentEvent` —— 循环对外发出的全部事件。UI、JSON 模式、RPC、测试都消费同一套，
  所以顺序是契约（PLAN §1.3 不变量 3）。

两处刻意与上游不同，原因写在 ``docs/learning/007-minimal-agent-loop.md``：

1. **``AgentLoopConfig`` 不继承流式选项**。上游让 config 直接展开进
   ``SimpleStreamOptions``；Python 用显式的 ``stream_options`` 字段，避免"把整个配置
   对象当请求参数传出去"这种隐式耦合。
2. **没有全局默认 ``stream_fn``**。上游有一个 ``setDefaultStreamFn``，Python 侧把
   ``stream_fn`` 作为必填参数，省掉一处进程级可变状态。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import ClassVar, Literal, Protocol

from pi_ai.cancel import CancelToken
from pi_ai.event_stream import AssistantMessageEventStream
from pi_ai.types import (
    AssistantMessage,
    AssistantMessageEvent,
    Message,
    Model,
    SimpleStreamOptions,
    ToolResultMessage,
    TranscriptContext,
)
from pi_ai.utils.clock import Clock, SystemClock

# ---------------------------------------------------------------------- 转录


#: 转录里的一条消息：只要求有 ``role``。
#:
#: 四种 LLM 角色消息（system/user/assistant/toolResult）与未来的自定义角色都满足它；
#: 循环本身从不读 ``content``，只有 ``convert_to_llm`` 需要知道细节。这条边界让
#: "模型看到什么"成为一个可替换的投影，而不是循环里的一堆 ``isinstance``。
#: 应用自定义消息的结构化要求：只要有一个 ``role: str`` 字段。
#:
#: 字段类型必须写成 ``str`` 而不是 ``Literal[...]``：Protocol 的可变属性是不变的，
#: 声明得比实现更宽或更窄都会被类型检查拒绝。要表达"这条消息是通知"，靠 ``role`` 的值，
#: 不靠注解收窄。
class CustomAgentMessage(Protocol):
    """非 LLM 角色消息（通知、UI 状态、工具执行记录…）的形状。"""

    role: str


#: 转录里的一条消息：四种 LLM 角色消息，或应用自定义的消息。
#:
#: 循环只读 ``role``，从不读 ``content``；"模型看到什么"完全由 ``convert_to_llm``
#: 决定。这条边界是自定义消息能安全穿过循环的原因——它要么被转换，要么被过滤，
#: 不可能悄悄混进 Provider 请求。
type AgentMessage = Message | CustomAgentMessage


# ---------------------------------------------------------------------- 回调

#: 把转录投影成 LLM 能理解的消息。同步或异步均可。
#:
#: 契约（与上游一致）：**不允许抛异常**。过滤 UI 专用消息、把自定义角色降级成 user，
#: 都应当在这里完成；抛异常属于编程错误，会让低层循环中断（Python 侧的收尾见
#: :func:`pi_agent.loop.agent_loop`）。
type ConvertToLlm = Callable[[list[AgentMessage]], Awaitable[list[Message]] | list[Message]]

#: 在 ``convert_to_llm`` **之前**对转录做一次整体变换（裁剪、注入外部上下文）。
#:
#: 工作在 ``AgentMessage`` 层而不是 ``Message`` 层：压缩、上下文注入要能看见自定义
#: 消息，也要能把它们替换成模型能读的形式。每次请求前只调用一次。
type TransformContext = Callable[
    [list[AgentMessage], CancelToken | None],
    Awaitable[list[AgentMessage]] | list[AgentMessage],
]

#: 每次请求前按 provider 解析凭证（长任务里的短期 Token 会在中途过期）。
type GetApiKey = Callable[[str], Awaitable[str | None] | str | None]

#: 事件接收器。同步/异步均可：流式包装传进来的就是 ``EventStream.push``。
type AgentEventSink = Callable[["AgentEvent"], Awaitable[None] | None]

#: 发起一次流式响应的函数。``Models.stream`` 直接满足这个形状。
#:
#: 契约：**不得抛异常**，必须返回事件流；请求失败要编码成流内的 ``error`` 事件
#: （PLAN §1.3 不变量 2）。底层实现是同步返回流，因此这里不声明 ``Awaitable``。
type StreamFn = Callable[
    [Model, TranscriptContext, SimpleStreamOptions | None],
    AssistantMessageEventStream,
]


# ---------------------------------------------------------------------- 上下文


@dataclass(slots=True)
class AgentContext:
    """一次 run 的上下文快照。

    ``messages`` 是**进入本次 run 时**的转录。循环会往里追加用户消息、partial 助手消息、
    工具结果，所以 :func:`agent_loop` 会先复制一份：调用方交出来的列表不会被改写，
    但消息对象本身共享（值语义相同）。
    """

    messages: list[AgentMessage] = field(default_factory=list[AgentMessage])


@dataclass(slots=True, kw_only=True)
class AgentLoopConfig:
    """一次 run 的配置。

    ``model`` 只决定请求发给哪个模型；``stream_options`` 管温度、最大输出、思考强度这类
    请求参数；``get_api_key`` 在每次请求前解析凭证（解析不到就交给 ``Models`` 的解析链）。

    其余钩子（``finish_turn``、``prepare_request``、``before_tool_call``…）随 S06–S08
    逐个加入。现在留空是因为还没有第二个调用点——先加参数再去找用途，只会得到一堆
    永远不触发的分支。
    """

    model: Model
    #: 转录 → LLM 消息。必填：它是"模型看到什么"的唯一入口，不该有隐式默认。
    convert_to_llm: ConvertToLlm
    #: 转录 → 转录。在 ``convert_to_llm`` 之前调用，每次请求一次。
    transform_context: TransformContext | None = None
    #: 按 provider 解析凭证。返回 ``None`` 表示"这一级没有"，由 ``Models`` 的解析链兜底。
    get_api_key: GetApiKey | None = None
    #: 请求参数。``signal`` 与 ``api_key`` 会被循环覆盖成运行时值。
    stream_options: SimpleStreamOptions = field(default_factory=SimpleStreamOptions)
    #: 循环自己需要的时间来源：目前只有失败消息的时间戳用它。测试注入 ``FakeClock``。
    clock: Clock = field(default_factory=SystemClock)


# ---------------------------------------------------------------------- 事件

# 事件里的消息一律是**快照**（``copy.deepcopy``）：订阅者把事件里的消息改坏，不会影响
# 转录，也不会影响别的订阅者（PLAN §8 的 "partial 别名污染"）。唯一的例外是
# ``agent_end.messages``——它是本次 run 的产出，顶层列表已复制，消息本体就是
# ``stream.result()`` 返回的那一份。


@dataclass(slots=True, kw_only=True)
class AgentStartEvent:
    """一次 run 开始。永远是第一个事件。"""

    type: ClassVar[Literal["agent_start"]] = "agent_start"


@dataclass(slots=True, kw_only=True)
class AgentEndEvent:
    """一次 run 结束。永远是最后一个事件。

    ``messages`` 是本次 run **产生的**消息（不含 ``context`` 里带进来的历史），
    顶层列表已复制。
    """

    messages: list[AgentMessage]

    type: ClassVar[Literal["agent_end"]] = "agent_end"


@dataclass(slots=True, kw_only=True)
class TurnStartEvent:
    """一个回合开始。回合 = 一次模型请求 + 它引发的工具执行。"""

    type: ClassVar[Literal["turn_start"]] = "turn_start"


@dataclass(slots=True, kw_only=True)
class TurnEndEvent:
    """一个回合结束：助手消息已有终态，本回合的工具结果消息也都发完了。

    ``message`` 是助手消息本体。S05 还没有工具，``tool_results`` 恒为空——字段保留是
    因为它是事件协议的一部分（S13 的 JSON 模式直接按这个形状输出），删掉会让下游在
    S06 改一次格式。
    """

    message: AssistantMessage
    tool_results: list[ToolResultMessage] = field(default_factory=list[ToolResultMessage])

    type: ClassVar[Literal["turn_end"]] = "turn_end"


@dataclass(slots=True, kw_only=True)
class MessageStartEvent:
    """一条消息进入转录。用户消息与工具结果只有 start/end，没有中间态。"""

    message: AgentMessage

    type: ClassVar[Literal["message_start"]] = "message_start"


@dataclass(slots=True, kw_only=True)
class MessageUpdateEvent:
    """助手消息的流式增量。**只**用于助手消息。

    ``message`` 是截至目前的完整消息快照，``assistant_message_event`` 是 Provider 层的
    原始事件（带 ``contentIndex``、``delta`` 或 ``partial``）。UI 想要"只追加新字符"
    就读后者，想要"重画整条"就读前者。
    """

    message: AgentMessage
    assistant_message_event: AssistantMessageEvent

    type: ClassVar[Literal["message_update"]] = "message_update"


@dataclass(slots=True, kw_only=True)
class MessageEndEvent:
    """一条消息完成，值就是进转录的那一条。"""

    message: AgentMessage

    type: ClassVar[Literal["message_end"]] = "message_end"


#: 循环对外发出的全部事件。S06 起追加 ``tool_execution_*``。
type AgentEvent = (
    AgentStartEvent
    | AgentEndEvent
    | TurnStartEvent
    | TurnEndEvent
    | MessageStartEvent
    | MessageUpdateEvent
    | MessageEndEvent
)

__all__ = [
    "AgentContext",
    "AgentEndEvent",
    "AgentEvent",
    "AgentEventSink",
    "AgentLoopConfig",
    "AgentMessage",
    "AgentStartEvent",
    "ConvertToLlm",
    "GetApiKey",
    "MessageEndEvent",
    "MessageStartEvent",
    "MessageUpdateEvent",
    "StreamFn",
    "TransformContext",
    "TurnEndEvent",
    "TurnStartEvent",
]
