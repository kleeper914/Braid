"""AgentSession：把 Agent、会话树、提示词与模型选择组装成一个会话对象。

对应上游 ``pi/packages/coding-agent/src/core/agent-session.ts``（4458 行）的**编排骨架**。
那个文件是产品迭代的沉积：扩展运行时、缓存预热、分支摘要、重试、压缩、bash 执行、
HTML 导出全在里面。Python 侧只保留"一个会话对象必须回答的问题"，其余按切片后置。

## 它到底管什么

```text
        prompt/steer/follow_up/abort          事件
用户 ──────────────────────────────► AgentSession ──────────────► 订阅者
                                            │
                    ┌───────────────────────┼──────────────────────┐
                    ▼                       ▼                      ▼
              PromptBuilder           SessionRecorder          Models
        （提示词分节 + 工具声明）    （message_end → JSONL）   （模型目录）
```

四件事，每件都只有一个入口：

1. **转录的起点**：空会话写入一条系统消息基线；已有历史的会话从投影重建转录。
   不重建的话，"恢复"就等于把模型的记忆清空后重新问一遍。
2. **落盘时机**：用户消息在**进入 Agent 之前**写盘，助手消息与工具结果在
   ``message_end`` 写盘。前者保证进程在长请求里崩溃时用户的话还在；后者保证
   一条消息只有终态才进历史（流式 partial 不进）。
3. **选择的可重放性**：换模型、换思考级别都写成 session entry。恢复时从头重放，
   所以"昨天用的哪个模型"不依赖任何内存状态。
4. **会话级事件**：``agent_settled`` 只在整次 run（含 ``agent_end`` 的订阅者）结束后发；
   ``queue_update``、``model_changed``、``thinking_level_changed`` 描述的是会话状态，
   不是 Agent 的状态。

## 三个容易写错的地方

**① ``AgentSession`` 里不能再实现一遍循环。**
它只做编排：准备消息、写盘、转发事件。任何"再判断一次要不要继续"的代码都属于
:mod:`pi_agent.loop`，写在这里会让两处状态机慢慢分叉。

**② 落盘只挂在 ``message_end`` 上，别处都不写。**
循环在第一次请求前就把待发消息（补丁、用户消息）走完 ``message_end``，所以"用户消息
先落盘"不需要编排层另写一条路径；自己再预写一遍，反而要造一套去重机制来防止重复。
:class:`SessionRecorder` 只有一个 ``record`` 入口，写的就是事件里那份消息副本。

**③ ``agent_end`` 之后还有活。**
订阅者可能正在写盘、重试可能要再发一次请求、压缩可能正在摘要。``agent_settled``
放在 ``finally`` 里，且在所有 Agent 事件处理完之后，才是"这段工作真的结束了"。

## 与上游的差异

- 构造参数是 ``agent`` / ``session`` / ``models`` / ``prompt_builder``，没有上游的
  ``settingsManager`` / ``resourceLoader`` / ``extensionRunner``：配置中心与资源装载
  都不在本切片。模型目录由 :class:`pi_ai.models.Models` 承担（它就是上游
  ``ModelRuntime`` 的核心）。
- 重试与溢出恢复（S14）：``retry_policy`` 显式传入才启用（上游默认经 settings 开启），
  ``overflow_recovery`` 钩子替代上游内建的自动压缩——真正的压缩在 S15 落地，由钩子
  的实现方接入。``bash`` 与扩展绑定分别属于 S16、S18。
- 提示词差分在 ``prompt()`` 开头算，而不是上游的 ``before_agent_start`` 钩子：
  本切片没有扩展机制，钩子只会有零个订阅者。
- 工具声明的差异**不在这里算**：:func:`pi_agent.loop.declare_tool_changes` 在每次
  请求前按"可执行集合 vs 转录里的声明"自己算，重复一遍会让同一回合出现两条工具补丁。
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import ClassVar, Literal, cast

from pi_agent.agent import Agent, default_convert_to_llm
from pi_agent.tools import AgentTool, tool_declarations
from pi_agent.types import (
    AgentEndEvent,
    AgentEvent,
    AgentMessage,
    MessageEndEvent,
    MessageStartEvent,
)
from pi_ai.cancel import CancelToken
from pi_ai.models import Models, clamp_thinking_level
from pi_ai.overflow import is_context_overflow, is_recoverable_length
from pi_ai.retry import (
    RetryBackoffCancelled,
    RetryPolicy,
    RetrySleepFn,
    backoff_sleep,
    is_retryable_assistant_error,
    retry_delay_ms,
)
from pi_ai.transcript import get_current_system_message
from pi_ai.types import (
    AssistantMessage,
    Cost,
    ImageContent,
    Model,
    ModelThinkingLevel,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from pi_ai.utils.clock import Clock, SystemClock
from pi_ai.wire import content_text
from pi_coding_agent.prompt.context_files import ContextFile
from pi_coding_agent.prompt.system_prompt import (
    build_system_prompt_sections,
    diff_system_prompt_sections,
)
from pi_coding_agent.session.entries import (
    CompactionEntry,
    CustomMessage,
    ProjectedMessage,
    SessionMessageEntry,
    StorableMessage,
    ms_from_iso,
)
from pi_coding_agent.session.manager import SessionManager
from pi_coding_agent.session.projection import ModelRef

logger = logging.getLogger(__name__)

#: 一次输入被接收的方式。``queued`` 表示已排队，等回合边界注入。
type QueuedDisposition = Literal["queued"]

#: 思考级别的全部合法取值，用于把会话文件里的字符串收窄成类型。
_THINKING_LEVELS: frozenset[str] = frozenset(
    {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
)


# ------------------------------------------------------------------ 用量统计


@dataclass(slots=True)
class SessionUsage:
    """整段会话的累计用量。只统计**助手消息**自报的数字。

    工具结果里也可能带 ``usage``（工具内部调了模型），那部分不计入主对话：
    两笔账混在一起，UI 上"这次对话花了多少"就没有意义了。
    """

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    total_tokens: int = 0
    cost: Cost = field(default_factory=Cost)

    def add(self, usage: Usage) -> None:
        """累加一条助手消息的用量。"""
        self.input += usage.input
        self.output += usage.output
        self.cache_read += usage.cache_read
        self.cache_write += usage.cache_write
        self.total_tokens += usage.total_tokens
        self.cost = Cost(
            input=self.cost.input + usage.cost.input,
            output=self.cost.output + usage.cost.output,
            cache_read=self.cost.cache_read + usage.cost.cache_read,
            cache_write=self.cost.cache_write + usage.cost.cache_write,
            total=self.cost.total + usage.cost.total,
        )


# -------------------------------------------------------------------- 落盘


class SessionRecorder:
    """把 ``message_end`` 到达的消息写进会话，并累计用量。

    只有一个入口。落盘挂在 ``message_end`` 上而不是挂在"调用方手里的对象"上，有两个
    理由，都是 :mod:`pi_agent.loop` 已经保证的性质：

    - **用户消息天然先于请求落盘。** 循环在发第一次请求之前，就把全部待发消息
      （提示词补丁、用户消息）以 ``message_start``/``message_end`` 走完一遍
      （``run_agent_loop`` 的开头）。所以进程死在长请求中途时，用户的话已经在文件里了。
    - **文件顺序等于转录顺序。** 补丁消息、工具补丁、用户消息按同一顺序进转录、
      进事件流、进文件，不存在"预写盘的消息插到别人前面"的排序问题。

    循环发事件时会 ``deepcopy`` 一份消息（订阅者改坏事件里的消息不能影响转录），所以
    这里写盘的是事件的副本；``SessionManager`` 存的是值，副本与原件等价。
    """

    def __init__(self, session: SessionManager) -> None:
        self._session = session
        self.usage = SessionUsage()

    def record(self, message: AgentMessage) -> str | None:
        """``message_end`` 入口：能存储的消息写一条并返回条目 id，其余跳过。

        返回的条目 id 供重试/溢出恢复建立"消息对象 → 会话条目"的映射：
        省略一次失败尝试时，要按条目写 ``context_edit``。
        """
        storable = _storable(message)
        if storable is None:
            # 扩展自定义角色（S18）没有对应的存储形态：它们要么先被折成 custom，
            # 要么本来就不该进历史。跳过比猜一个落盘形状安全。
            return None
        entry_id = self._session.append_message(storable)
        if isinstance(storable, AssistantMessage):
            self.usage.add(storable.usage)
        return entry_id


def _storable(message: AgentMessage) -> StorableMessage | None:
    """转录消息里哪些能直接进 ``message`` 条目。"""
    if isinstance(
        message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage, CustomMessage)
    ):
        return message
    return None


# ------------------------------------------------------------------ 提示词


@dataclass(slots=True)
class PromptBuilder:
    """把"当前应该发给模型的提示词"算成分节，并给出转录增量。

    提示词是**可重放的数据**，不是对象上的一个字符串（S11 的核心）：分节存在系统消息里，
    变化时只发一条按名字替换的补丁。这个类负责两件事：

    - :meth:`baseline`：空会话的第一条系统消息（全部分节 + 工具声明）；
    - :meth:`patch_for`：已有转录时，算出"模型手上那版"到"这次要发的那版"的差。

    工具声明只在 ``baseline`` 里出现。之后的增删由
    :func:`pi_agent.loop.declare_tool_changes` 在请求前按可执行集合算——两处都算会让
    同一回合出现两条工具补丁，第二条把第一条覆盖成空。
    """

    cwd: str
    tools: Sequence[AgentTool]
    tool_snippets: Mapping[str, str]
    tool_guidelines: Mapping[str, Sequence[str]]
    context_files: Sequence[ContextFile] = ()
    custom_prompt: str | None = None
    append_system_prompt: str = ""
    clock: Clock = field(default_factory=SystemClock)

    def tool_list(self) -> list[AgentTool]:
        """当前可执行工具，顺序即声明顺序。给 ``agent.state.tools`` 用。"""
        return list(self.tools)

    def sections(self) -> dict[str, str]:
        """按固定顺序渲染全部分节（已带标签）。"""
        return build_system_prompt_sections(
            cwd=self.cwd,
            selected_tools=[tool.name for tool in self.tools],
            tool_snippets=self.tool_snippets,
            tool_guidelines=self.tool_guidelines,
            context_files=self.context_files,
            custom_prompt=self.custom_prompt,
            append_system_prompt=self.append_system_prompt,
        )

    def baseline(self) -> SystemMessage:
        """空会话的第一条系统消息：全部分节 + 全部工具声明。"""
        sections: dict[str, str | None] = {name: text for name, text in self.sections().items()}
        return SystemMessage(
            timestamp=self.clock.now_ms(),
            content="",
            sections=sections,
            tools_added=tool_declarations(self.tools) or None,
        )

    def patch_for(self, messages: Sequence[AgentMessage]) -> SystemMessage | None:
        """算出要追加的系统消息补丁；没有变化时返回 ``None``。

        ``previous`` 从**转录重放**得到，不是"上一轮我们算出来的那版"：中间可能经过
        压缩、分支、另一条写入路径，只有转录是事实（S11 契约）。
        """
        previous = _current_sections(messages)
        patch = diff_system_prompt_sections(previous, self.sections())
        if patch is None:
            return None
        return SystemMessage(timestamp=self.clock.now_ms(), content="", sections=patch)


def _current_sections(messages: Sequence[AgentMessage]) -> dict[str, str | None]:
    """重放转录得到的当前分节；没有任何系统消息时是空表。

    用 :func:`pi_agent.agent.default_convert_to_llm` 过滤而不是自己写一份：分节只存在于
    系统消息里，两种过滤对它等价，而共用同一个函数能保证"重放用的转录"和"发请求用的
    转录"是同一份。
    """
    message = get_current_system_message(default_convert_to_llm(list(messages)))
    return dict(message.sections or {}) if message is not None else {}


# -------------------------------------------------------------------- 事件


@dataclass(slots=True, kw_only=True)
class AgentSettledEvent:
    """整次 run 真正结束：``agent_end`` 的订阅者已经跑完，重试/压缩等后续工作也没了。

    与 ``agent_end`` 的区别是这一片最容易被误解的地方：``agent_end`` 是**循环**的
    最后一个事件，``agent_settled`` 是**会话**的最后一个事件。中间可能还有一次重试、
    一次压缩、一批队列消息（S14/S15 会真正用上这段间隙）。
    """

    aborted: bool = False

    type: ClassVar[Literal["agent_settled"]] = "agent_settled"


@dataclass(slots=True, kw_only=True)
class QueueUpdateEvent:
    """待注入消息变了。``steering`` 与 ``follow_up`` 是文本快照，不是消息对象。"""

    steering: list[str] = field(default_factory=list[str])
    follow_up: list[str] = field(default_factory=list[str])

    type: ClassVar[Literal["queue_update"]] = "queue_update"


@dataclass(slots=True, kw_only=True)
class ModelChangedEvent:
    """当前模型变了。``previous`` 为 ``None`` 表示之前没有选中任何模型。"""

    model: Model
    previous: Model | None = None

    type: ClassVar[Literal["model_changed"]] = "model_changed"


@dataclass(slots=True, kw_only=True)
class ThinkingLevelChangedEvent:
    """当前思考级别变了。``level`` 是**钳制之后**的实际值。"""

    level: ModelThinkingLevel
    previous: ModelThinkingLevel

    type: ClassVar[Literal["thinking_level_changed"]] = "thinking_level_changed"


@dataclass(slots=True, kw_only=True)
class AutoRetryStartEvent:
    """一次自动重试已排定：第 ``attempt`` 次（1 起），退避 ``delay_ms`` 后重发。

    ``error_message`` 是触发重试的那次错误文本。事件发出时失败尝试还**没有**
    从模型投影里省略；退避结束、下一次请求发出前才省略。
    """

    attempt: int
    max_attempts: int
    delay_ms: int
    error_message: str

    type: ClassVar[Literal["auto_retry_start"]] = "auto_retry_start"


@dataclass(slots=True, kw_only=True)
class AutoRetryEndEvent:
    """重试序列结束，恰好发一次。

    ``success=True``：某次重试拿到了正常响应，``final_error`` 为空；
    ``success=False``：预算耗尽、取消或不可恢复，``final_error`` 带最后一次的
    错误文本（取消时是 "Retry cancelled"）。``attempt`` 是最后一次重试的序号。
    """

    success: bool
    attempt: int
    final_error: str | None = None

    type: ClassVar[Literal["auto_retry_end"]] = "auto_retry_end"


@dataclass(slots=True, kw_only=True)
class AgentEndWithRetryEvent(AgentEndEvent):
    """``agent_end`` 加上会话层的重试预告。

    ``will_retry=True`` 表示低层 run 刚结束，但紧接着有一次自动重试——这与
    ``agent_settled`` 的区别是 JSON 协议文档里最容易读错的地方（上游
    ``docs/json.md``）：``agent_end`` 关闭的是**低层 run**，重试、溢出恢复、
    压缩这些会话级后续工作之后才结束。
    """

    will_retry: bool = False


@dataclass(slots=True)
class OverflowRecoveryRequest:
    """交给溢出恢复钩子的全部信息。

    S14 的钩子是"压缩"的占位：S15 的真实压缩实现会接住这个请求，产出一条
    压缩条目并返回 ``True``。钩子返回 ``True`` 表示模型上下文已经变小，
    可以原样重试；返回 ``False`` 或抛异常都视为恢复失败。
    """

    message: AssistantMessage
    #: ``error_overflow``：显式报错；``silent_overflow``：成功响应但用量超窗；
    #: ``truncated_length``：``length`` 停止且输出低于期望。
    kind: Literal["error_overflow", "silent_overflow", "truncated_length"]
    #: ``True`` 表示恢复后要续跑被打断的回合；``False`` 表示只是为下一次
    #: 请求压缩（成功响应上的静默溢出无法从尾部续跑）。
    will_retry: bool


#: 溢出恢复钩子：检测到溢出时调用一次，返回是否压缩成功。
type OverflowRecoveryHook = Callable[[OverflowRecoveryRequest], Awaitable[bool] | bool]


#: 会话对外发出的事件：Agent 事件原样转发，外加会话级事件与重试事件。
type SessionEvent = (
    AgentEvent
    | AgentEndWithRetryEvent
    | AgentSettledEvent
    | AutoRetryStartEvent
    | AutoRetryEndEvent
    | QueueUpdateEvent
    | ModelChangedEvent
    | ThinkingLevelChangedEvent
)

#: 会话订阅者。同步/异步均可，按注册顺序逐个 ``await``。
type SessionListener = Callable[[SessionEvent], Awaitable[None] | None]


# ------------------------------------------------------------------ 会话对象


class AgentSession:
    """一个可持久化、可恢复、可切换模型的会话。

    构造即完成三件事：恢复或写入转录起点、把可执行工具装到 Agent 上、订阅 Agent 事件。
    之后所有写入都通过 Agent 的 ``prompt`` / ``steer`` / ``follow_up`` 发生，本对象不
    另开一条通往模型的路径。

    :param agent: 已经接好 ``stream_fn`` 与 ``convert_to_llm`` 的 Agent。
        ``stream_fn`` 通常就是 ``Models.stream``。
    :param session: 会话树。空会话会被写入一条系统消息基线。
    :param models: 模型目录，``set_model`` 用它把 ``provider/model`` 解析成对象；
        恢复会话时也用它找回当时记录的模型。
    :param prompt_builder: 提示词分节与工具声明的来源。
    :param clock: 用户消息与系统补丁的时间戳来源。
    :param retry_policy: 自动重试策略。``None``（缺省）表示关闭：失败的助手消息
        原样结束本次 run，不重试。传入策略后，可重试的瞬时错误（限流、过载、
        网络中断）按指数退避自动重发。
    :param overflow_recovery: 溢出恢复钩子。``None`` 表示检测到溢出也不恢复。
        S15 的压缩实现接入后，它会成为这个钩子的标准实现。
    :param retry_sleep: 退避睡眠实现，测试注入假时钟用；缺省用可取消的真实睡眠。
    """

    def __init__(
        self,
        *,
        agent: Agent,
        session: SessionManager,
        models: Models,
        prompt_builder: PromptBuilder,
        clock: Clock | None = None,
        retry_policy: RetryPolicy | None = None,
        overflow_recovery: OverflowRecoveryHook | None = None,
        retry_sleep: RetrySleepFn | None = None,
    ) -> None:
        self._agent = agent
        self._session = session
        self._models = models
        self._prompt = prompt_builder
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._recorder = SessionRecorder(session)
        self._listeners: list[SessionListener] = []
        self._steering_texts: list[str] = []
        self._follow_up_texts: list[str] = []
        self._abort_requested = False
        self._disposed = False

        # ---- 重试与溢出恢复（S14）-------------------------------------
        # 策略显式传入才启用：库的默认行为必须可预测，真实退避（2s/4s/8s）
        # 出现在不知情的调用方里就是事故。
        self._retry_policy = retry_policy
        self._overflow_recovery = overflow_recovery
        self._retry_sleep = retry_sleep
        self._retry_attempt = 0
        self._retry_token: CancelToken | None = None
        # 失败响应：下一次请求要重发它。设置它的只有自动重试与溢出恢复；
        # 上下文里已经没有这条消息（被投影省略了），所以下一次请求按"续跑"路由。
        self._failed_response: AssistantMessage | None = None
        self._overflow_recovery_attempted = False
        self._last_assistant_message: AssistantMessage | None = None
        # 消息对象 → 会话条目 id。键是 id()：record 时的对象、转录里的对象、
        # 会话条目里的对象是同一个引用，对象活着期间 id 不会变。
        self._entry_ids: dict[int, str] = {}

        self._restore_or_initialize()
        self._unsubscribe = agent.subscribe(self._on_agent_event)

    # -------------------------------------------------------------- 只读状态

    @property
    def agent(self) -> Agent:
        """底层 Agent。改它的状态等于改会话状态，本对象不做仲裁。"""
        return self._agent

    @property
    def session(self) -> SessionManager:
        """会话树。测试与 UI 需要它来读条目、算投影。"""
        return self._session

    @property
    def model(self) -> Model:
        """当前模型。"""
        return self._agent.state.model

    @property
    def thinking_level(self) -> ModelThinkingLevel:
        """当前思考级别（已钳制到模型支持的档位）。"""
        return self._agent.state.thinking_level

    @property
    def usage(self) -> SessionUsage:
        """本次会话进程内累计的用量。恢复的历史不计入——那些数字在会话文件里。"""
        return self._recorder.usage

    @property
    def is_streaming(self) -> bool:
        """是否有一次 run 正在进行（含 ``agent_end`` 的订阅者）。"""
        return self._agent.state.is_streaming

    @property
    def is_disposed(self) -> bool:
        """是否已经释放。"""
        return self._disposed

    @property
    def retry_attempt(self) -> int:
        """当前重试序号（0 表示不在重试序列里）。"""
        return self._retry_attempt

    @property
    def is_retrying(self) -> bool:
        """是否正处于退避等待。"""
        return self._retry_token is not None

    def get_steering_messages(self) -> list[str]:
        """待注入的 steering 文本，按入队顺序。"""
        return list(self._steering_texts)

    def get_follow_up_messages(self) -> list[str]:
        """待注入的 follow-up 文本，按入队顺序。"""
        return list(self._follow_up_texts)

    # ---------------------------------------------------------------- 订阅

    def subscribe(self, listener: SessionListener) -> Callable[[], None]:
        """注册会话订阅者，返回取消订阅的函数。

        监听器抛异常会让当前 run 进入失败处理（与 :class:`pi_agent.Agent` 的规则一致）：
        它发生在事件分发的中途，循环已经无法假装一切正常。错误隔离是扩展机制的事
        （S18），不是编排层能兜住的。
        """
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    # ---------------------------------------------------------------- 输入

    async def prompt(self, text: str, images: Sequence[ImageContent] | None = None) -> None:
        """发起一次 run，等到整次 run（含 ``agent_settled``）结束才返回。

        顺序是契约：

        1. 提示词补丁（有变化才算）插在用户消息前面——模型要先知道新规则；
        2. 两条消息一起交给 ``agent.prompt``，循环在第一次请求之前就把它们走完
           ``message_end``，所以请求发出时会话文件里已经有用户消息与补丁；
        3. 助手消息与工具结果在各自的 ``message_end`` 落盘。

        :raises RuntimeError: 会话已释放，或已有一次 run 在进行。要插话请用
            :meth:`steer` / :meth:`follow_up`。
        """
        self._require_active()
        if self._agent.state.is_streaming:
            raise RuntimeError(
                "AgentSession is already processing a prompt. "
                "Use steer() or follow_up() to queue messages, or wait for idle."
            )

        prompts: list[AgentMessage] = []
        patch = self._prompt.patch_for(self._agent.state.messages)
        if patch is not None:
            prompts.append(patch)
        prompts.append(self._user_message(text, images))

        await self._run(prompts)

    async def steer(self, text: str) -> QueuedDisposition:
        """排队一条消息：当前回合与工具执行完之后、下一次请求之前注入。"""
        self._require_active()
        self._agent.steer(self._user_message(text, None))
        self._steering_texts.append(text)
        await self._emit_queue_update()
        return "queued"

    async def follow_up(self, text: str) -> QueuedDisposition:
        """排队一条消息：Agent 本来要停下来时才注入。"""
        self._require_active()
        self._agent.follow_up(self._user_message(text, None))
        self._follow_up_texts.append(text)
        await self._emit_queue_update()
        return "queued"

    # ---------------------------------------------------------------- 控制

    async def abort(self) -> None:
        """取消当前 run 并等到空闲。取消是数据：转录里会留下一条 ``aborted`` 消息。

        退避等待中的重试也会被取消：退避醒来后发 ``auto_retry_end(success=False)``
        并放弃这次重试，run 随之收尾。
        """
        self._abort_requested = True
        self.abort_retry()
        self._agent.abort()
        await self._agent.wait_for_idle()

    def abort_retry(self) -> None:
        """取消正在进行的退避等待。空闲或不在重试时什么都不做。"""
        if self._retry_token is not None:
            self._retry_token.cancel("Aborted by user")

    async def wait_for_idle(self) -> None:
        """等到当前 run 与它的 ``agent_end`` 订阅者全部完成。"""
        await self._agent.wait_for_idle()

    # ------------------------------------------------------------ 模型选择

    async def set_model(self, provider: str, model_id: str) -> None:
        """切换模型，并把选择写成 session entry。

        历史助手消息保留自己的 ``provider``/``model``——它们记录的是"谁回答了那一轮"，
        改不了也不该改。切换只影响下一次请求。

        :raises ValueError: ``provider/model`` 不在模型目录里。
        """
        self._require_active()
        model = self._models.get_model(provider, model_id)
        if model is None:
            raise ValueError(f"未知模型: {provider}/{model_id}")
        previous = self._agent.state.model
        if previous.provider == model.provider and previous.id == model.id:
            return

        self._agent.state.model = model
        self._session.append_model_change(provider, model_id)
        await self._dispatch(ModelChangedEvent(model=model, previous=previous))
        # 新模型可能不支持当前档位：钳制并记账，否则恢复时会读回一个发不出去的级别。
        await self._apply_thinking_level(self._agent.state.thinking_level)

    async def set_thinking_level(self, level: ModelThinkingLevel) -> None:
        """设置思考级别，钳制到模型支持的最近档位，变化时写 session entry。"""
        self._require_active()
        await self._apply_thinking_level(level)

    async def _apply_thinking_level(self, level: ModelThinkingLevel) -> None:
        model = self._agent.state.model
        effective = clamp_thinking_level(model, level)
        previous = self._agent.state.thinking_level
        if effective == previous:
            return
        self._agent.state.thinking_level = effective
        self._session.append_thinking_level_change(effective)
        await self._dispatch(ThinkingLevelChangedEvent(level=effective, previous=previous))

    # ---------------------------------------------------------------- 释放

    async def dispose(self) -> None:
        """取消运行、取消退避、取消订阅、丢掉监听器。可重复调用。"""
        if self._disposed:
            return
        self._disposed = True
        self._abort_requested = True
        self.abort_retry()
        self._agent.abort()
        await self._agent.wait_for_idle()
        self._unsubscribe()
        self._listeners.clear()
        self._steering_texts.clear()
        self._follow_up_texts.clear()

    # -------------------------------------------------------------- 内部

    def _restore_or_initialize(self) -> None:
        """空会话写基线；有历史的会话从投影重建转录。"""
        context = self._session.build_context()
        if context.messages:
            # 投影即事实：压缩、编辑、分支的结果都已经体现在这些消息里，
            # 再"重跑一遍"只会把已经发生过的事重做一次。
            self._agent.state.messages = _as_agent_messages(context.messages)
            self._restore_selection(context.model, context.thinking_level)
        else:
            baseline = self._prompt.baseline()
            self._session.append_message(baseline)
            self._agent.state.messages = [baseline]
        self._agent.state.tools = self._prompt.tool_list()

    def _restore_selection(self, model_ref: ModelRef | None, thinking_level: str) -> None:
        """从会话记录恢复模型与思考级别。解析不了模型时保留调用方给的那个。"""
        if model_ref is not None:
            model = self._models.get_model(model_ref.provider, model_ref.model_id)
            if model is None:
                logger.warning(
                    "会话记录的模型 %s/%s 不在模型目录里，继续使用当前模型",
                    model_ref.provider,
                    model_ref.model_id,
                )
            else:
                self._agent.state.model = model
        self._agent.state.thinking_level = clamp_thinking_level(
            self._agent.state.model, _as_thinking_level(thinking_level)
        )

    def _user_message(self, text: str, images: Sequence[ImageContent] | None) -> UserMessage:
        content: list[TextContent | ImageContent] = [TextContent(text=text)]
        if images:
            content.extend(images)
        return UserMessage(timestamp=self._clock.now_ms(), content=content)

    async def _run(self, prompts: Sequence[AgentMessage]) -> None:
        """一次 run 的边界：``agent_settled`` 一定发出，即使循环抛了异常。

        ``agent.prompt`` 返回后进入**会话级收尾循环**：上一次 run 的最后一个助手
        消息可能触发自动重试或溢出恢复（两者都要求"再跑一次"），每次续跑后重新
        判断，直到没有后续工作或用户取消。这就是 ``agent_end`` 与 ``agent_settled``
        之间那段时间的真正用途（S14 的重试、S15 的压缩都从这里接管）。
        """
        self._abort_requested = False
        try:
            await self._agent.prompt(list(prompts))
            while not self._abort_requested:
                if await self._handle_post_agent_run():
                    if self._abort_requested:
                        break
                    await self._agent.continue_()
                    continue
                break
        finally:
            if self._abort_requested:
                await self._finish_cancelled_retry()
            self._failed_response = None
            await self._dispatch(AgentSettledEvent(aborted=self._abort_requested))

    async def _on_agent_event(self, event: AgentEvent, signal: CancelToken | None) -> None:
        """Agent 事件 → 落盘 → 重试记账 → 转发。

        顺序是"先改状态，再通知"（与 :class:`pi_agent.Agent` 同一条规则）：
        订阅者收到 ``message_end`` 时，会话文件里已经有这条消息了。重试成功的
        收尾事件（``auto_retry_end``）在 ``message_end`` **之后**发：对订阅者来说，
        "这条消息进了转录"先于"重试序列结束"。
        """
        del signal  # 会话层不消费取消令牌：取消由 Agent 处理，状态由事件反映。
        retry_end: AutoRetryEndEvent | None = None
        if isinstance(event, MessageEndEvent):
            entry_id = self._recorder.record(event.message)
            if entry_id is not None:
                self._entry_ids[id(event.message)] = entry_id
            if isinstance(event.message, AssistantMessage):
                self._last_assistant_message = event.message
                if event.message.stop_reason not in ("error", "length"):
                    # 成功（或至少不是错误/截断）的响应清掉溢出恢复标记：
                    # 上一次恢复已经完成使命，下一次溢出应该重新获得一次机会。
                    self._overflow_recovery_attempted = False
                if event.message.stop_reason != "error" and self._retry_attempt > 0:
                    # 重试计数在成功响应落盘时立刻清零：一个回合里可能有多条助手
                    # 消息（工具往返），不能让上一次失败的计数累计到下一次。
                    retry_end = AutoRetryEndEvent(success=True, attempt=self._retry_attempt)
                    self._retry_attempt = 0
        elif isinstance(event, MessageStartEvent) and event.message.role == "user":
            # 新的用户输入开始：上次遗留的溢出恢复标记作废。
            self._overflow_recovery_attempted = False
            await self._deliver_queued_text(event.message)
        if isinstance(event, AgentEndEvent):
            await self._dispatch(
                AgentEndWithRetryEvent(
                    messages=list(event.messages),
                    will_retry=self._will_retry_after_agent_end(event),
                )
            )
        else:
            await self._dispatch(event)
        if retry_end is not None:
            await self._dispatch(retry_end)

    async def _deliver_queued_text(self, message: AgentMessage) -> None:
        """一条用户消息真的进入转录时，把它从待注入清单里摘掉并广播。"""
        text = content_text(getattr(message, "content", ""))
        for texts in (self._steering_texts, self._follow_up_texts):
            if text in texts:
                texts.remove(text)
                await self._emit_queue_update()
                return

    async def _emit_queue_update(self) -> None:
        await self._dispatch(
            QueueUpdateEvent(
                steering=list(self._steering_texts), follow_up=list(self._follow_up_texts)
            )
        )

    async def _dispatch(self, event: SessionEvent) -> None:
        for listener in list(self._listeners):
            result = listener(event)
            if inspect.isawaitable(result):
                await result

    # ------------------------------------------------- 重试与溢出恢复（S14）

    def _will_retry_after_agent_end(self, event: AgentEndEvent) -> bool:
        """``agent_end`` 之后是否会立刻自动重试。给 JSON/RPC 的 ``willRetry`` 用。

        预算已用尽（``_retry_attempt >= max_retries``）或策略未启用时为否——
        订阅方看到 ``will_retry=True`` 就知道**不要**把这个 run 的错误当终态展示。
        """
        if self._abort_requested:
            return False
        policy = self._retry_policy
        if policy is None or not policy.enabled or self._retry_attempt >= policy.max_retries:
            return False
        for message in reversed(event.messages):
            if isinstance(message, AssistantMessage):
                return self._is_retryable_error(message)
        return False

    async def _handle_post_agent_run(self) -> bool:
        """一次低层 run 结束后判断会话级后续工作，返回是否要 ``continue_()``。

        优先级与上游一致：取消 > 自动重试 > 溢出恢复 > 队列消息。前两级优先，
        因为它们都要求"转录回到失败前的状态再跑一次"，而队列消息只会追加。
        """
        message = self._last_assistant_message
        self._last_assistant_message = None
        if self._abort_requested:
            await self._finish_cancelled_retry()
            return False
        if message is None:
            return self._agent.has_queued_messages()

        if self._is_retryable_error(message) and await self._prepare_retry(message):
            if self._abort_requested:
                await self._finish_cancelled_retry()
            self._failed_response = message
            return not self._abort_requested
        if self._abort_requested:
            await self._finish_cancelled_retry()
            return False

        if message.stop_reason == "error" and self._retry_attempt > 0:
            # 重试过但最终失败：报出终态。attempt 保留到这一刻才清零，
            # 订阅方才能知道"第几次重试之后放弃的"。
            await self._dispatch(
                AutoRetryEndEvent(
                    success=False,
                    attempt=self._retry_attempt,
                    final_error=message.error_message,
                )
            )
            self._retry_attempt = 0

        if await self._check_overflow_recovery(message):
            return not self._abort_requested

        # agent_end 订阅者可能刚排了新消息（S18 之前只可能是队列兜底）。
        return not self._abort_requested and self._agent.has_queued_messages()

    async def _prepare_retry(self, message: AssistantMessage) -> bool:
        """为一次自动重试做三件事，返回是否真的要重试。

        1. 记账并检查预算（初始调用不算重试，``max_retries=0`` 等于关闭）；
        2. 发 ``auto_retry_start``，把失败尝试从模型投影里省略——原始历史保留，
           模型看不到这次失败，下一次请求从失败前的尾部续跑；
        3. 退避等待（可取消）。等待期间被取消就发 ``auto_retry_end(success=False)``
           并放弃，取消的责任在 :meth:`abort_retry`。
        """
        policy = self._retry_policy
        if policy is None or not policy.enabled:
            return False

        self._retry_attempt += 1
        if self._retry_attempt > policy.max_retries:
            # 保留已完成的重试计数，让外层能报出最终失败；这里只是不再加码。
            self._retry_attempt -= 1
            return False

        delay_ms = retry_delay_ms(policy, self._retry_attempt)
        await self._dispatch(
            AutoRetryStartEvent(
                attempt=self._retry_attempt,
                max_attempts=policy.max_retries,
                delay_ms=delay_ms,
                error_message=message.error_message or "Unknown error",
            )
        )

        # 先省略再等待：等待期间用户看到的转录已经是"失败前"的状态。
        self._omit_recovery_attempt(message)

        token = CancelToken()
        self._retry_token = token
        try:
            sleep = self._retry_sleep if self._retry_sleep is not None else backoff_sleep
            await sleep(delay_ms, token)
        except RetryBackoffCancelled:
            await self._finish_cancelled_retry()
            return False
        finally:
            self._retry_token = None
        return True

    async def _finish_cancelled_retry(self) -> None:
        """把被取消的重试序列收尾。没有进行中的重试时什么都不做。"""
        if self._retry_attempt == 0:
            return
        attempt = self._retry_attempt
        self._retry_attempt = 0
        await self._dispatch(
            AutoRetryEndEvent(success=False, attempt=attempt, final_error="Retry cancelled")
        )

    def _is_retryable_error(self, message: AssistantMessage) -> bool:
        """错误是否值得自动重试。溢出不算：重试只会原样再撞一次。"""
        model = self._model_for_message(message)
        window = model.context_window if model is not None else self.model.context_window
        if is_context_overflow(message, window):
            return False
        return is_retryable_assistant_error(message)

    def _model_for_message(self, message: AssistantMessage) -> Model | None:
        """按消息自报的 provider/model 在目录里找回产生它的模型；找不到返回 ``None``。"""
        return self._models.get_model(message.provider, message.model)

    async def _check_overflow_recovery(self, message: AssistantMessage) -> bool:
        """溢出恢复：识别溢出 → 调一次恢复钩子 → 成功且可续跑时安排重试。

        与上游 ``_checkCompaction`` 的对应关系：上游直接内建压缩（S15），这里把
        "执行压缩"抽成钩子，检测与编排逻辑保持同构。恢复只尝试一次：
        ``_overflow_recovery_attempted`` 在成功响应或新用户输入时复位。
        """
        hook = self._overflow_recovery
        if hook is None:
            return False
        message_model = self._model_for_message(message)
        if message_model is None or message_model.context_window <= 0:
            # 产生这条消息的模型不在目录里：无法判定窗口，恢复无从谈起。
            return False
        if self._predates_latest_compaction(message):
            # 比最近一次压缩更早的消息是压缩前的旧账：它的 usage 反映的是旧
            # （更大）上下文，拿它触发恢复会让压缩紧接着压缩再来一次。
            return False

        context_window = message_model.context_window
        overflow = is_context_overflow(message, context_window)
        truncated = is_recoverable_length(message, message_model.max_tokens)
        if not (overflow or truncated):
            return False

        will_retry = message.stop_reason != "stop"
        kind: Literal["error_overflow", "silent_overflow", "truncated_length"]
        if message.stop_reason == "error":
            kind = "error_overflow"
        elif message.stop_reason == "length":
            kind = "truncated_length"
        else:
            kind = "silent_overflow"
        request = OverflowRecoveryRequest(message=message, kind=kind, will_retry=will_retry)

        if not will_retry:
            # 成功响应上的静默溢出：压缩只为下一次请求服务。agent.continue_()
            # 无法从一条"已经说完"的助手消息续跑，所以这里永不重试。
            await self._run_overflow_hook(hook, request)
            return self._agent.has_queued_messages()

        if self._overflow_recovery_attempted:
            # 一次压缩没能救回来：放弃，原始错误保留为本次 run 的终态。
            return False

        self._overflow_recovery_attempted = True
        self._omit_recovery_attempt(message)
        compacted = await self._run_overflow_hook(hook, request)
        if compacted:
            self._failed_response = message
            return True
        return False

    async def _run_overflow_hook(
        self, hook: OverflowRecoveryHook, request: OverflowRecoveryRequest
    ) -> bool:
        result = hook(request)
        if inspect.isawaitable(result):
            result = await result
        return bool(result)

    def _predates_latest_compaction(self, message: AssistantMessage) -> bool:
        """消息是否比当前分支上最近一次压缩更早。会话时间戳是 ISO 字符串（S09）。"""
        latest: CompactionEntry | None = None
        for entry in self._session.get_branch():
            if isinstance(entry, CompactionEntry):
                latest = entry
        if latest is None:
            return False
        return message.timestamp <= ms_from_iso(latest.timestamp)

    def _omit_recovery_attempt(self, message: AssistantMessage) -> None:
        """把一次失败尝试（连同它引出的工具结果）从模型投影里省略。

        "省略"是条目级的：原始历史不动，追加 ``context_edit(target, null)``，
        投影重建时跳过这些条目。这样进程崩溃后恢复会话，失败尝试仍然不会
        进入模型上下文——省略是**持久的**，靠内存里删消息做不到这一点。
        """
        tool_call_ids = {block.id for block in message.content if isinstance(block, ToolCall)}
        entry_id = self._entry_id_for(message)
        messages = self._agent.state.messages
        start = -1
        for index, candidate in enumerate(messages):
            if candidate is message or (
                entry_id is not None and self._entry_ids.get(id(candidate)) == entry_id
            ):
                start = index
                break
        tool_results: list[AgentMessage] = []
        if start >= 0:
            for candidate in messages[start + 1 :]:
                if candidate.role == "assistant":
                    break
                if (
                    candidate.role == "toolResult"
                    and cast(ToolResultMessage, candidate).tool_call_id in tool_call_ids
                ):
                    tool_results.append(candidate)

        targets: list[AgentMessage] = [message, *tool_results]
        for target in targets:
            has_entry = self._entry_id_for(target) is not None
            if not has_entry and any(candidate is target for candidate in messages):
                raise RuntimeError(
                    "Cannot persist recovery omission: a projected message has no source entry"
                )
        for target in targets:
            target_id = self._entry_id_for(target)
            if target_id is None:
                continue
            self._session.append_context_edit(target_id, None)
        self._refresh_finalized_context()

    def _entry_id_for(self, message: AgentMessage) -> str | None:
        """消息对象 → 会话条目 id。

        先查本进程记录的映射；恢复的历史消息（没经过本进程的 ``message_end``）
        退回按对象身份扫描分支。会话条目存的就是事件里那个对象，身份比较可靠。
        """
        entry_id = self._entry_ids.get(id(message))
        if entry_id is not None:
            return entry_id
        for entry in reversed(self._session.get_branch()):
            if isinstance(entry, SessionMessageEntry) and entry.message is message:
                self._entry_ids[id(message)] = entry.id
                return entry.id
        return None

    def _refresh_finalized_context(self) -> None:
        """用会话投影覆盖 Agent 的转录。投影即事实：省略与压缩都体现在里面。"""
        context = self._session.build_context()
        self._agent.state.messages = _as_agent_messages(context.messages)

    def _require_active(self) -> None:
        if self._disposed:
            raise RuntimeError("AgentSession has been disposed")


def _as_thinking_level(value: str) -> ModelThinkingLevel:
    """会话文件里存的是字符串；不认识的值退回 ``off``（与上游钳制规则一致）。"""
    return value if value in _THINKING_LEVELS else "off"  # type: ignore[return-value]


def _as_agent_messages(messages: Sequence[ProjectedMessage]) -> list[AgentMessage]:
    """投影消息 → 转录消息。

    ``branchSummary`` / ``compactionSummary`` 两种消息的 ``role`` 是 ``ClassVar``，
    结构上不满足 ``CustomAgentMessage`` 对可变属性的要求（原因见
    :mod:`pi_agent.types` 的注解）。循环只读 ``role``，``convert_to_llm`` 按具体类型
    分派，所以这里收窄成 ``AgentMessage`` 是安全的——真正不安全的做法是把它们丢掉，
    那样摘要就永远进不了模型上下文。
    """
    return [cast(AgentMessage, message) for message in messages]


__all__ = [
    "AgentEndWithRetryEvent",
    "AgentSession",
    "AgentSettledEvent",
    "AutoRetryEndEvent",
    "AutoRetryStartEvent",
    "ModelChangedEvent",
    "OverflowRecoveryHook",
    "OverflowRecoveryRequest",
    "PromptBuilder",
    "QueueUpdateEvent",
    "QueuedDisposition",
    "SessionEvent",
    "SessionListener",
    "SessionRecorder",
    "SessionUsage",
    "ThinkingLevelChangedEvent",
]
