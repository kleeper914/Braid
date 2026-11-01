"""Agent 内核的类型：转录、一次 run 的配置、回合事件。

对应上游 `pi/packages/agent/src/types.ts`。这个模块只描述"循环与外界之间的契约"，
不含任何控制流；控制流在同目录的 :mod:`pi_agent.loop`。

五组类型，职责严格分开：

- :class:`AgentMessage` —— **转录里的一条消息**。只看 ``role``，比 LLM 能理解的四种
  角色更宽：应用可以塞自定义角色（上游用声明合并扩展，Python 用 Protocol 结构化匹配），
  由 ``convert_to_llm`` 决定哪些进模型、怎么转换。
- :class:`AgentContext` —— 一次 run 的输入快照：此刻的转录（S06 起还有可执行工具）。
- :class:`BeforeToolCallContext` / :class:`AfterToolCallContext` —— 工具执行前后两个
  钩子的输入；它们的返回值 :class:`BeforeToolCallResult` / :class:`AfterToolCallResult`
  表达"拦不拦"与"结果改成什么样"。钩子只动单次调用，不动回合边界。
- :class:`AgentLoopConfig` —— run 期间的可替换配置：模型、两个上下文钩子、凭证钩子、
  流式选项、时钟、工具批次的执行方式与两个工具钩子、回合完成的决策与两条队列的
  轮询点。循环本身不读环境变量、不建 HTTP 客户端。
- :class:`AgentEvent` —— 循环对外发出的全部事件。UI、JSON 模式、RPC、测试都消费同一套，
  所以顺序是契约（PLAN §1.3 不变量 3）。S06 起包含工具执行的三类事件，S07 起并发执行
  让"结束事件顺序"与"结果消息顺序"分离，S08 起队列消息在回合边界注入，因此同一个
  ``turn_start`` 之后可能出现两条用户消息。

S08 另加两组类型：:class:`AgentTurnContext` / :class:`TurnAction` 描述"回合完成后要不要
再请求一次"的决策；:class:`AgentState` 是有状态封装对外的状态面。

S05 留下的两处刻意差异，原因写在 ``docs/learning/007-minimal-agent-loop.md``：

1. **``AgentLoopConfig`` 不继承流式选项**。上游让 config 直接展开进
   ``SimpleStreamOptions``；Python 用显式的 ``stream_options`` 字段，避免"把整个配置
   对象当请求参数传出去"这种隐式耦合。
2. **没有全局默认 ``stream_fn``**。上游有一个 ``setDefaultStreamFn``，Python 侧把
   ``stream_fn`` 作为必填参数，省掉一处进程级可变状态。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import ClassVar, Literal, Protocol

from pi_agent.tools import AgentTool, AgentToolResult, ToolExecutionMode
from pi_ai.cancel import CancelToken
from pi_ai.event_stream import AssistantMessageEventStream
from pi_ai.types import (
    AssistantMessage,
    AssistantMessageEvent,
    ImageContent,
    JsonValue,
    Message,
    Model,
    ModelThinkingLevel,
    SimpleStreamOptions,
    TextContent,
    ToolCall,
    ToolResultMessage,
    TranscriptContext,
    Usage,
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

#: 队列轮询钩子：取出下一批要注入的消息，没有时返回 ``[]``。
#:
#: 契约：不得抛异常。它是循环在回合边界上的一次普通读取，不该成为失败来源；
#: 取空了就返回空列表，循环据此决定"继续还是停下"。
type MessagePoller = Callable[[], Awaitable[list[AgentMessage]] | list[AgentMessage]]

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

    ``tools`` 是**可执行**的工具集合，与转录里声明的工具集是两件事：转录中的系统消息
    声明"模型可以调用什么"，``tools`` 决定"我们真的能执行什么"。两者的差异要显式告知
    模型（S11 的 ``declareToolChanges``），否则模型会调用一个不存在的工具，或者看不到
    一个明明可以用的工具。
    """

    messages: list[AgentMessage] = field(default_factory=list[AgentMessage])
    tools: list[AgentTool] = field(default_factory=list[AgentTool])


# ------------------------------------------------------------------------ 钩子

# 钩子是**工具执行前后**的两个观察点，与 S08 的 steering/follow-up 不是一回事：
# 后者改的是"下一回合带哪些消息"，钩子改的是"这一次调用做不做、结果长什么样"。
#
# 两个钩子都在**参数已校验之后**运行。这个顺序是刻意的：拦截一条参数不合法的调用
# 没有意义——它本来就不会执行；而权限检查需要看到真实参数（决定放行与否的正是"要动
# 哪个文件"），所以必须先修补、先校验。


@dataclass(slots=True, kw_only=True)
class BeforeToolCallContext:
    """``before_tool_call`` 能看到的全部信息。

    ``assistant_message`` 是发起这批调用的那条助手消息。它让钩子能回答"这个调用是模型
    在什么语境下发起的"（例如消息里同时有 ``rm -rf`` 与一个读文件调用时，只拦前者）。
    """

    assistant_message: AssistantMessage
    #: 助手消息里的**原始**调用块：``arguments`` 是模型写的那份原文，未经修补。
    tool_call: ToolCall
    #: 已修补、已校验的参数。钩子读这份，不要读 ``tool_call.arguments``。
    args: dict[str, JsonValue]
    #: 此刻的上下文快照。钩子可以读，不应改动（改了也不会生效）。
    context: AgentContext


@dataclass(slots=True)
class BeforeToolCallResult:
    """``before_tool_call`` 的返回值。全部默认值表示"放行"。

    ``block`` 的含义是"不要执行，但**仍然产出这条调用的结果**"——结果是一条
    ``is_error=True`` 的消息，内容是 ``reason``。这样模型能看到"我被拦了、为什么"，
    而不是看到一个悬空的调用。
    """

    block: bool = False
    #: 拦截原因，进工具结果内容。省略时用 ``Tool execution was blocked``。
    reason: str | None = None
    #: 建议整批到此为止。与其他结果一样：只有整批都为 ``True`` 才生效。
    terminate: bool = False


#: 执行前钩子。同步或异步均可；返回 ``None`` 等价于放行。
type BeforeToolCall = Callable[
    [BeforeToolCallContext, CancelToken | None],
    Awaitable[BeforeToolCallResult | None] | BeforeToolCallResult | None,
]


@dataclass(slots=True, kw_only=True)
class AfterToolCallContext:
    """``after_tool_call`` 能看到的全部信息，包含**覆盖之前**的原始结果。"""

    assistant_message: AssistantMessage
    tool_call: ToolCall
    args: dict[str, JsonValue]
    #: 工具刚刚交回的结果。钩子应把它当只读输入。
    result: AgentToolResult
    #: 此刻对"这次调用算不算失败"的判定。
    is_error: bool
    context: AgentContext


@dataclass(slots=True)
class AfterToolCallResult:
    """``after_tool_call`` 的部分覆盖。**字段级替换，不做深合并。**

    ``None`` 表示"这个字段不动"。Python 只有一个空值，所以"把 ``details`` 清成空"
    没有独立的表达方式（PARITY P-26）：想清空 ``content`` 传空列表，想确认没有
    ``structured_content`` 就同时覆盖 ``content``。

    ``structured_content`` 有一条额外规则：覆盖了 ``content`` 却没给
    ``structured_content`` 时，原来的结构化结果会被**丢弃**。两者是同一份结果的两种
    形态，``content`` 换了而 ``structured_content`` 不换，等于交给调用方一份自相矛盾的
    数据。
    """

    content: list[TextContent | ImageContent] | None = None
    details: JsonValue = None
    structured_content: JsonValue = None
    is_error: bool | None = None
    usage: Usage | None = None
    terminate: bool | None = None


#: 执行后钩子。同步或异步均可；返回 ``None`` 等价于不改。
type AfterToolCall = Callable[
    [AfterToolCallContext, CancelToken | None],
    Awaitable[AfterToolCallResult | None] | AfterToolCallResult | None,
]


# ------------------------------------------------------------------ 回合完成


@dataclass(slots=True, kw_only=True)
class AgentTurnContext:
    """一个回合完成时的快照，交给 ``finish_turn`` 决定这个回合之后做什么。

    ``context`` 与 ``new_messages`` 是循环**正在使用的**那两个列表（不是副本）：
    钩子可以通过返回的决策影响下一回合，但不应该在钩子里改这两个列表，否则循环的
    ``agent_end`` 会带着一份钩子改过的历史。要做上下文改写，用 ``transform_context``。
    """

    #: 本回合的助手消息（已终态）。
    message: AssistantMessage
    #: 本回合产生的工具结果消息，源顺序。
    tool_results: list[ToolResultMessage]
    #: 本回合结束时的循环上下文。
    context: AgentContext
    #: 本次 run 到目前为止产出的消息（``agent_end.messages`` 的来源）。
    new_messages: list[AgentMessage]


#: ``finish_turn`` 的决策：``end`` 立刻结束本次 run，``continue`` 保证再请求一次。
#:
#: ``None`` 表示"不改调度"——工具结果、steering、follow-up 该不该引出下一回合，
#: 仍按原本的规则判断。
type TurnAction = Literal["end", "continue"]

#: 回合完成钩子。在 ``turn_end`` 之前调用，正常回合、``error``、``aborted`` 都会调用。
#:
#: ``end`` 是**硬出口**：发完 ``turn_end`` 就发 ``agent_end``，不去轮询 steering 与
#: follow-up，队列里的消息留到下一次 run。``continue`` 是软出口：如果工具结果、
#: steering 或 follow-up 已经能引出下一回合，它不产生额外请求；否则循环用当前上下文
#: 再请求一次（这就是"模型没说话但需要它再说一次"的场景）。
type FinishTurn = Callable[
    [AgentTurnContext, CancelToken | None],
    Awaitable[TurnAction | None] | TurnAction | None,
]


#: 三个护栏的默认值。写成常量是因为产品装配（CLI）也要用同一个数字：
#: 两处各写一个 200，改一处就会出现"库说 200、命令行说 100"。
DEFAULT_MAX_TURNS = 200
DEFAULT_MAX_REQUESTS_PER_RUN = 200
DEFAULT_MAX_REPEATED_TOOL_CALLS = 3


@dataclass(slots=True, kw_only=True)
class AgentLoopConfig:
    """一次 run 的配置。

    ``model`` 只决定请求发给哪个模型；``stream_options`` 管温度、最大输出、思考强度这类
    请求参数；``get_api_key`` 在每次请求前解析凭证（解析不到就交给 ``Models`` 的解析链）。

    工具批次相关的三项（``tool_execution``、``before_tool_call``、``after_tool_call``）
    只影响"这一批调用怎么跑、结果能不能改"，不改变事件协议。回合边界相关的四项
    （``finish_turn``、``get_steering_messages``、``get_follow_up_messages`` 以及
    :class:`AgentTurnContext`）决定"这个回合之后还跑不跑、带哪些消息再跑"。

    三个护栏（``max_turns``、``max_requests_per_run``、``max_repeated_tool_calls``）
    给"这一轮 run 会不会自己停下来"一个上界。它们是配置而不是常量，因为上界取决于
    调用方的付费意愿：批处理希望它小，交互式希望它大。``None`` 表示不设上界。

    ``prepare_request`` / ``prepare_next_turn`` 两个上游钩子没有建模：它们服务于
    "在一轮 run 中间换模型、换上下文"（S12 的会话恢复与 S15 的压缩），本切片没有
    调用方，加进来只是一份没人验证的签名。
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
    #: 循环自己需要的时间来源：失败消息与工具结果的 ``timestamp``、工具耗时都查它。
    clock: Clock = field(default_factory=SystemClock)
    #: 工具批次默认执行方式。上游默认 ``"parallel"``，这里与之对齐。
    tool_execution: ToolExecutionMode = "parallel"
    #: 执行前钩子（权限、审计、改写参数）。返回 ``block`` 时不执行，但仍产出结果。
    before_tool_call: BeforeToolCall | None = None
    #: 执行后钩子（结果改写、补用量）。字段级替换，未提供的字段保留原值。
    after_tool_call: AfterToolCall | None = None
    #: 回合完成钩子。``end`` 立刻收尾，``continue`` 保证再请求一次。
    finish_turn: FinishTurn | None = None
    #: 每个回合结束、下一次请求之前轮询一次。启动时也会先轮询一次（用户可能在
    #: ``prompt`` 之前就排了指令）。
    get_steering_messages: MessagePoller | None = None
    #: 只在"本来要停下来"时轮询：没有工具调用、没有 steering 之后才问。
    get_follow_up_messages: MessagePoller | None = None
    #: 单次 run 的回合上限：每个回合是一次模型请求加它引发的工具执行。
    #: 达到上限时不再请求，run 以一条写明上限的错误消息收尾。
    max_turns: int | None = DEFAULT_MAX_TURNS
    #: 单次 run 的模型请求预算。与 ``max_turns`` 分开计数：回合上限约束的是"来回几次"，
    #: 请求预算约束的是"花几次钱"，将来某个回合内出现多次请求（例如循环内的重试）时
    #: 两者会分叉。重试、续跑与压缩摘要是**别的入口**发起的请求，不计入这个预算。
    max_requests_per_run: int | None = DEFAULT_MAX_REQUESTS_PER_RUN
    #: 同一 run 内连续相同 ``tool_name + arguments`` 的允许次数。第 N 次在预检阶段
    #: 直接返回错误结果，并附上前 N-1 次的摘要；用户 steering 到达时重新计数。
    max_repeated_tool_calls: int = DEFAULT_MAX_REPEATED_TOOL_CALLS

    def __post_init__(self) -> None:
        validate_loop_limits(
            max_turns=self.max_turns,
            max_requests_per_run=self.max_requests_per_run,
            max_repeated_tool_calls=self.max_repeated_tool_calls,
        )


def validate_loop_limits(
    *,
    max_turns: int | None,
    max_requests_per_run: int | None,
    max_repeated_tool_calls: int,
) -> None:
    """校验三个护栏参数。``Agent`` 与 :class:`AgentLoopConfig` 共用这一份。

    ``Agent`` 在构造时就把它们交给配置对象，所以这里也校验一次：参数写错时应当
    在构造对象的地方失败，而不是等到第一次 ``prompt``。
    """
    for name, value in (
        ("max_turns", max_turns),
        ("max_requests_per_run", max_requests_per_run),
    ):
        if value is not None and value < 1:
            raise ValueError(f"{name} 必须是正整数或 None，收到 {value}")
    if max_repeated_tool_calls < 2:
        raise ValueError(f"max_repeated_tool_calls 必须 >= 2，收到 {max_repeated_tool_calls}")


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

    ``message`` 是助手消息本体。``tool_results`` 是本回合产生的工具结果消息，顺序与助手
    消息里的调用顺序一致；没有工具调用时为空。这批消息此时已经进过转录（先 ``message_start``
    / ``message_end``，再 ``turn_end``），所以订阅者拿到 ``turn_end`` 时上下文是全的。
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


@dataclass(slots=True, kw_only=True)
class ToolExecutionStartEvent:
    """一次工具调用开始预检。

    ``args`` 是**模型给出的原文**，修补与校验都可能失败，这时订阅者更需要看到"模型到底说了
    什么"。想看执行用的参数，看工具结果消息的 ``details``。

    预检是串行的，所以这个事件严格按助手消息里的调用顺序发出——即使执行阶段并发，
    "模型要求了哪几件事、按什么顺序"仍然是一条确定的线。
    """

    tool_call_id: str
    tool_name: str
    args: dict[str, JsonValue]

    type: ClassVar[Literal["tool_execution_start"]] = "tool_execution_start"


@dataclass(slots=True, kw_only=True)
class ToolExecutionUpdateEvent:
    """工具中途上报的进度。内容由工具决定（"已读 3 个文件"这类），转录不记录。

    一条规则：``partial_result`` 只是**给 UI 看的进度**，最终结果在 ``tool_execution_end``
    里。UI 必须用后者覆盖它，否则长任务结束时会停在最后一次进度上。
    """

    tool_call_id: str
    tool_name: str
    args: dict[str, JsonValue]
    partial_result: AgentToolResult

    type: ClassVar[Literal["tool_execution_update"]] = "tool_execution_update"


@dataclass(slots=True, kw_only=True)
class ToolExecutionEndEvent:
    """一次工具调用结束：结果、错误标记、耗时。

    并发执行时它按**完成顺序**发：先跑完的先发，与调用在助手消息里的顺序无关。订阅者
    因此不能用它来重建调用顺序，要看后续的工具结果消息。

    它一定先于对应的 ``message_start`` / ``message_end``（工具结果消息）。顺序反了的话，
    订阅者会先看到"结果消息进入转录"，后看到"产生这条结果的执行结束"。
    """

    tool_call_id: str
    tool_name: str
    result: AgentToolResult
    is_error: bool
    #: ``execute`` 本身耗掉的毫秒数（单调时钟）。未执行时为 ``None``。
    duration_ms: int | None = None

    type: ClassVar[Literal["tool_execution_end"]] = "tool_execution_end"


#: 护栏种类。三个值对应三道不同的闸门，订阅者据此决定要不要提示用户。
type LoopGuard = Literal["max_turns", "request_budget", "repeated_tool_call"]


@dataclass(slots=True, kw_only=True)
class LoopGuardTriggeredEvent:
    """一道护栏拦下了这一步。

    它不是错误事件：``max_turns`` / ``request_budget`` 之后紧跟一条 ``error`` 助手消息
    （run 到此结束），``repeated_tool_call`` 之后紧跟那条被拦住调用的 ``is_error``
    工具结果（run 继续）。三种情形的共同点是"循环本可以继续，但代价不值得"，
    所以用同一个事件把它们暴露出来，UI 与 RPC 只需要认一次。

    ``message`` 是给人读的一句话，也是写进失败助手消息的 ``error_message``；
    其余字段是可选的诊断数字，缺省表示该种类用不上。
    """

    guard: LoopGuard
    message: str
    #: 触发的上限（回合数、请求数、允许的重复次数）。
    limit: int | None = None
    #: 触发时的实际用量。
    used: int | None = None
    #: 被拦下的工具名，只有 ``repeated_tool_call`` 会填。
    tool_name: str | None = None
    #: 这是第几次相同的调用，只有 ``repeated_tool_call`` 会填。
    repeats: int | None = None

    type: ClassVar[Literal["loop_guard_triggered"]] = "loop_guard_triggered"


#: 循环对外发出的全部事件。
#:
#: 顺序契约：``agent_start`` → 每个回合 ``turn_start`` → 消息/工具事件 → ``turn_end`` →
#: 下一个 ``turn_start`` 或 ``agent_end``。工具批次内部有两种可观察的顺序，别混淆：
#:
#: - **预检**串行：``tool_execution_start`` 按助手消息里的调用顺序；
#: - **执行**可并发：``tool_execution_end`` 按完成顺序；随后工具结果消息按源顺序。
#:
#: 也就是"结束事件的顺序"与"消息的顺序"可以不一致，这是契约的一部分，不是竞态。
#:
#: ``loop_guard_triggered`` 插在它解释的那一步之前：``repeated_tool_call`` 出现在该次
#: 调用的 ``tool_execution_start`` 之后、``tool_execution_end`` 之前；另外两种出现在
#: 本该发出的那次请求之前，紧随其后的是失败助手消息与 ``agent_end``。
type AgentEvent = (
    AgentStartEvent
    | AgentEndEvent
    | TurnStartEvent
    | TurnEndEvent
    | MessageStartEvent
    | MessageUpdateEvent
    | MessageEndEvent
    | ToolExecutionStartEvent
    | ToolExecutionUpdateEvent
    | ToolExecutionEndEvent
    | LoopGuardTriggeredEvent
)


# ---------------------------------------------------------------------- 状态


class AgentState:
    """一次会话在内存里的全部状态。

    两个字段有赋值语义：给 :attr:`messages` / :attr:`tools` 赋一个新列表时**复制顶层
    列表**。原因是调用方常常交出一个"临时拼出来的"列表然后继续用同一个变量（或把它
    再传给别的对象），共享引用会让 Agent 的历史在别处被悄悄追加。

    其余四个字段（:attr:`is_streaming`、:attr:`streaming_message`、
    :attr:`pending_tool_calls`、:attr:`error_message`）是**运行时状态**，由
    :class:`pi_agent.agent.Agent` 维护，订阅者只读。Python 不强制这一点：它们写成普通
    属性而不是只读 property，是因为 Agent 需要在十几个分支里更新它们，包一层 setter
    只会多一层转发。改它们不会让循环出错，但会让 UI 与真实状态不一致。

    ``pending_tool_calls`` 每次变化都换成新的 ``frozenset``：订阅者手里那份是稳定快照，
    不会在自己处理事件的间隙被改掉。
    """

    __slots__ = (
        "_messages",
        "_tools",
        "error_message",
        "is_streaming",
        "model",
        "pending_tool_calls",
        "streaming_message",
        "thinking_level",
    )

    def __init__(
        self,
        *,
        model: Model,
        thinking_level: ModelThinkingLevel = "off",
        tools: Sequence[AgentTool] = (),
        messages: Sequence[AgentMessage] = (),
    ) -> None:
        self.model = model
        self.thinking_level: ModelThinkingLevel = thinking_level
        self._tools: list[AgentTool] = list(tools)
        self._messages: list[AgentMessage] = list(messages)
        #: 一次 run 是否在进行中。它覆盖到 ``agent_end`` 的订阅者全部完成，不只是循环结束。
        self.is_streaming = False
        #: 当前流式助手消息的最近一次快照；不在流式响应中时为 ``None``。
        self.streaming_message: AgentMessage | None = None
        #: 正在执行的工具调用 id。
        self.pending_tool_calls: frozenset[str] = frozenset()
        #: 最近一次失败或取消的助手消息带来的错误文本。
        self.error_message: str | None = None

    @property
    def messages(self) -> list[AgentMessage]:
        """转录。直接改这个列表就是改历史（循环读的也是它）。"""
        return self._messages

    @messages.setter
    def messages(self, value: Sequence[AgentMessage]) -> None:
        self._messages = list(value)

    @property
    def tools(self) -> list[AgentTool]:
        """当前**可执行**的工具集。"""
        return self._tools

    @tools.setter
    def tools(self, value: Sequence[AgentTool]) -> None:
        self._tools = list(value)

    def __repr__(self) -> str:
        return (
            f"AgentState(model={self.model.provider}/{self.model.id}, "
            f"messages={len(self._messages)}, tools={len(self._tools)}, "
            f"is_streaming={self.is_streaming})"
        )


__all__ = [
    "DEFAULT_MAX_REPEATED_TOOL_CALLS",
    "DEFAULT_MAX_REQUESTS_PER_RUN",
    "DEFAULT_MAX_TURNS",
    "AfterToolCall",
    "AfterToolCallContext",
    "AfterToolCallResult",
    "AgentContext",
    "AgentEndEvent",
    "AgentEvent",
    "AgentEventSink",
    "AgentLoopConfig",
    "AgentMessage",
    "AgentStartEvent",
    "AgentState",
    "AgentTurnContext",
    "BeforeToolCall",
    "BeforeToolCallContext",
    "BeforeToolCallResult",
    "ConvertToLlm",
    "FinishTurn",
    "GetApiKey",
    "LoopGuard",
    "LoopGuardTriggeredEvent",
    "MessageEndEvent",
    "MessagePoller",
    "MessageStartEvent",
    "MessageUpdateEvent",
    "StreamFn",
    "ToolExecutionEndEvent",
    "ToolExecutionMode",
    "ToolExecutionStartEvent",
    "ToolExecutionUpdateEvent",
    "TransformContext",
    "TurnAction",
    "TurnEndEvent",
    "TurnStartEvent",
    "validate_loop_limits",
]
