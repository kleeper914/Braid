"""AgentSession：把 Agent、会话树、提示词与模型选择组装成一个会话对象。

## 三个容易写错的地方

**① ``AgentSession`` 里不能再实现一遍循环。**
它只做编排：准备消息、写盘、转发事件。任何"再判断一次要不要继续"的代码都属于
:mod:`braid_agent.loop`，写在这里会让两处状态机慢慢分叉。

**② 落盘只挂在 ``message_end`` 上，别处都不写。**
循环在第一次请求前就把待发消息（补丁、用户消息）走完 ``message_end``，所以"用户消息
先落盘"不需要编排层另写一条路径；自己再预写一遍，反而要造一套去重机制来防止重复。
:class:`SessionRecorder` 只有一个 ``record`` 入口，写的就是事件里那份消息副本。

**③ ``agent_end`` 之后还有活。**
订阅者可能正在写盘、重试可能要再发一次请求、压缩可能正在摘要。``agent_settled``
放在 ``finally`` 里，且在所有 Agent 事件处理完之后，才是"这段工作真的结束了"。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, ClassVar, Literal, cast

from braid_agent.agent import Agent, default_convert_to_llm
from braid_agent.tools import AgentTool, tool_declarations
from braid_agent.types import (
    AfterToolCallContext,
    AfterToolCallResult,
    AgentEndEvent,
    AgentEvent,
    AgentMessage,
    BeforeToolCallContext,
    BeforeToolCallResult,
    MessageEndEvent,
    MessageStartEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
)
from braid_ai.cancel import CancelToken
from braid_ai.models import Models, resolve_effort
from braid_ai.overflow import is_context_overflow, is_recoverable_length
from braid_ai.retry import (
    RetryBackoffCancelled,
    RetryCallbacks,
    RetryPolicy,
    RetrySleepFn,
    backoff_sleep,
    is_retryable_assistant_error,
    retry_delay_ms,
)
from braid_ai.transcript import get_current_system_message
from braid_ai.types import (
    AssistantMessage,
    Cost,
    EffortSelection,
    ImageContent,
    Message,
    Model,
    ModelThinkingLevel,
    SystemMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from braid_ai.utils.clock import Clock, SystemClock
from braid_ai.wire import content_text
from braid_coding_agent.checkpoint import CheckpointStore
from braid_coding_agent.compaction.prepare import (
    DEFAULT_COMPACTION_SETTINGS,
    CompactionPreparation,
    CompactionSettings,
    estimate_projected_context_tokens,
    prepare_compaction,
)
from braid_coding_agent.compaction.summarize import (
    CompactionResult,
    SummarizationError,
)
from braid_coding_agent.compaction.summarize import (
    compact as generate_compaction,
)
from braid_coding_agent.compaction.tokens import (
    calculate_context_tokens,
    estimate_context_tokens,
    estimate_tokens,
    should_compact,
)
from braid_coding_agent.compaction.tool_results import plan_tool_result_cleanup
from braid_coding_agent.extensions import (
    BeforeAgentStartEvent,
    ExtensionError,
    ExtensionRunner,
    SessionBeforeCompactEvent,
    SessionShutdownEvent,
    render_prompt_sections,
)
from braid_coding_agent.memory import (
    MemoryContext,
    MemoryInjection,
    MemorySessionRef,
    MemoryStatus,
)
from braid_coding_agent.observability.collector import ObservabilityCollector
from braid_coding_agent.permissions.engine import PermissionEngine
from braid_coding_agent.permissions.engine import build_request as build_permission_request
from braid_coding_agent.prompt.context_files import ContextFile
from braid_coding_agent.prompt.project_context import ProjectContext
from braid_coding_agent.prompt.system_prompt import (
    Skill,
    build_system_prompt_sections,
    diff_system_prompt_sections,
)
from braid_coding_agent.session.context_breakdown import (
    ContextBreakdown,
    build_context_breakdown,
)
from braid_coding_agent.session.entries import (
    CompactionEntry,
    ContextEditEntry,
    ContextReplacement,
    CustomMessage,
    ProjectedMessage,
    SessionMessageEntry,
    StorableMessage,
    ThinkingLevelChangeEntry,
    ms_from_iso,
)
from braid_coding_agent.session.evidence import RunEvidence
from braid_coding_agent.session.manager import SessionManager
from braid_coding_agent.session.plan import PlanState, PlanStore
from braid_coding_agent.session.plan_mode import (
    PlanMode,
    PlanModeReason,
    PlanModeState,
)
from braid_coding_agent.session.projection import ModelRef, SessionProjection
from braid_coding_agent.session.status import (
    CONTEXT_WARNING_RATIO,
    ContextStatus,
    SessionTotals,
)
from braid_coding_agent.skills.loader import SkillDocument, SkillsLoader, check_skill_access
from braid_coding_agent.tools.output_store import ToolOutputStore
from braid_coding_agent.verify.runner import VerifyBudget

if TYPE_CHECKING:
    # 配置层在导入期会反向拉进本包（config → compaction.prepare → session 包），
    # 运行期再导入就会撞上"模块只执行了一半"。注解延迟求值，这里只借类型。
    from braid_coding_agent.config import AgentConfig
    from braid_coding_agent.credentials import Credentials
    from braid_coding_agent.memory.automation_runtime import MemoryAutomationRuntime
    from braid_coding_agent.sandbox.operations import SandboxOperations
    from braid_durable import AutomationTrigger

logger = logging.getLogger(__name__)

#: 一次输入被接收的方式。``queued`` 表示已排队，等回合边界注入。
type QueuedDisposition = Literal["queued"]

#: 会话文件里的思考强度字符串，用于把记录收窄成类型。
_EFFORT_BY_NAME: Mapping[str, EffortSelection] = {
    "auto": "auto",
    "off": "off",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}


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

    @property
    def cache_hit_rate(self) -> float:
        """缓存读在全部输入 token 里的占比。

        分母是"要付输入价的部分"：新读的输入、从缓存读的、写进缓存的。三者是一份
        请求前缀的三种归宿，命中率才有意义；把输出算进来会让长回答的会话看起来缓存
        更差。
        """
        prompt = self.input + self.cache_read + self.cache_write
        return self.cache_read / prompt if prompt else 0.0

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
    理由，都是 :mod:`braid_agent.loop` 已经保证的性质：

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
            # 扩展自定义角色没有对应的存储形态：它们要么先被折成 custom，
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

    提示词是**可重放的数据**，不是对象上的一个字符串：分节存在系统消息里，
    变化时只发一条按名字替换的补丁。这个类负责两件事：

    - :meth:`baseline`：空会话的第一条系统消息（全部分节 + 工具声明）；
    - :meth:`patch_for`：已有转录时，算出"模型手上那版"到"这次要发的那版"的差。

    工具声明只在 ``baseline`` 里出现。之后的增删由
    :func:`braid_agent.loop.declare_tool_changes` 在请求前按可执行集合算——两处都算会让
    同一回合出现两条工具补丁，第二条把第一条覆盖成空。
    """

    cwd: str
    tools: Sequence[AgentTool]
    tool_snippets: Mapping[str, str]
    tool_guidelines: Mapping[str, Sequence[str]]
    context_files: Sequence[ContextFile] = ()
    skills: Sequence[Skill] = ()
    #: 会话在运行时维护的额外分节。记忆分节在每次提问前按当前任务重算。
    extra_sections: Mapping[str, str] = field(default_factory=dict[str, str])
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
            tool_snippets=self.snippets(),
            tool_guidelines=self.tool_guidelines,
            context_files=self.context_files,
            skills=self.skills,
            custom_prompt=self.custom_prompt,
            append_system_prompt=self.append_system_prompt,
            sections=self.extra_sections,
        )

    def snippets(self) -> dict[str, str]:
        """工具名 → 一句话介绍。没登记介绍的工具用描述首行兜底。

        兜底是为扩展注册的工具准备的：它们的声明里有 ``description``，但没人
        会给它们写 ``tool_snippets``。没有兜底时，模型看得到工具声明却看不到提示词里
        的工具清单，两处对不上。
        """
        snippets = dict(self.tool_snippets)
        for tool in self.tools:
            if tool.name in snippets:
                continue
            description = tool.description.strip()
            first_line = description.splitlines()[0] if description else ""
            if first_line:
                snippets[tool.name] = first_line
        return snippets

    def baseline(self) -> SystemMessage:
        """空会话的第一条系统消息：全部分节 + 全部工具声明。"""
        sections: dict[str, str | None] = {name: text for name, text in self.sections().items()}
        return SystemMessage(
            timestamp=self.clock.now_ms(),
            content="",
            sections=sections,
            tools_added=tool_declarations(self.tools) or None,
        )

    def patch_for(
        self,
        messages: Sequence[AgentMessage],
        sections: Mapping[str, str] | None = None,
    ) -> SystemMessage | None:
        """算出要追加的系统消息补丁；没有变化时返回 ``None``。

        ``previous`` 从**转录重放**得到，不是"上一轮我们算出来的那版"：中间可能经过
        压缩、分支、另一条写入路径，只有转录是事实。

        :param sections: 本次要发的分节。``None`` 表示用 :meth:`sections` 自己算；
            扩展改过提示词时由调用方传入合并后的结果。
        """
        previous = _current_sections(messages)
        current = self.sections() if sections is None else dict(sections)
        patch = diff_system_prompt_sections(previous, current)
        if patch is None:
            return None
        return SystemMessage(timestamp=self.clock.now_ms(), content="", sections=patch)


def _current_sections(messages: Sequence[AgentMessage]) -> dict[str, str | None]:
    """重放转录得到的当前分节；没有任何系统消息时是空表。

    用 :func:`braid_agent.agent.default_convert_to_llm` 过滤而不是自己写一份：分节只存在于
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
    一次压缩、一批队列消息。
    """

    aborted: bool = False
    #: 整段会话的累计用量快照。放在收尾事件里，客户端不必自己累加 message_end。
    usage: SessionTotals | None = None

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
    ``agent_settled`` 的区别最容易读错：``agent_end`` 关闭的是**低层 run**，
    重试、溢出恢复、压缩这些会话级后续工作之后才结束。
    """

    will_retry: bool = False


@dataclass(slots=True)
class OverflowRecoveryRequest:
    """交给溢出恢复钩子的全部信息。

    钩子接住这个请求，产出一条压缩条目并返回 ``True``；返回 ``True`` 表示模型上下文
    已经变小、可以原样重试，返回 ``False`` 或抛异常都视为恢复失败。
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

#: 压缩的触发原因。
type CompactionReason = Literal["manual", "threshold", "overflow"]


@dataclass(slots=True, kw_only=True)
class CompactionStartEvent:
    """压缩开始。``reason`` 说明是谁触发的。"""

    reason: CompactionReason

    type: ClassVar[Literal["compaction_start"]] = "compaction_start"


@dataclass(slots=True, kw_only=True)
class CompactionEndEvent:
    """压缩结束。

    成功时 ``result`` 带完整的 :class:`CompactionResult`；取消时 ``aborted=True``
    且 ``result`` 为空；失败时 ``error_message`` 说明原因。``will_retry=True``
    表示压缩之后会自动续跑被打断的回合（溢出恢复路径）。
    """

    reason: CompactionReason
    result: CompactionResult | None = None
    aborted: bool = False
    will_retry: bool = False
    error_message: str | None = None

    type: ClassVar[Literal["compaction_end"]] = "compaction_end"


@dataclass(slots=True, kw_only=True)
class ToolResultCleanupEvent:
    """更早的大块工具结果被替换成一行摘要。

    ``chars_before`` 与 ``chars_after`` 是这一轮被替换条目的原文字符数合计与替换文本
    的字符数合计；``tokens`` 与 ``context_window`` 是触发时的上下文占用与窗口，界面
    据此说明"为什么现在清理"。它只在真的写了条目时发出。
    """

    cleared: int
    chars_before: int
    chars_after: int
    tokens: int
    context_window: int

    type: ClassVar[Literal["tool_result_cleanup"]] = "tool_result_cleanup"


@dataclass(slots=True, kw_only=True)
class SummarizationRetryScheduledEvent:
    """摘要请求将被重试（瞬时错误 + 退避中）。"""

    attempt: int
    max_attempts: int
    delay_ms: int
    error_message: str

    type: ClassVar[Literal["summarization_retry_scheduled"]] = "summarization_retry_scheduled"


@dataclass(slots=True, kw_only=True)
class SummarizationRetryAttemptStartEvent:
    """一次摘要重试请求真正发出。"""

    source: Literal["compaction"] = "compaction"
    reason: CompactionReason | None = None

    type: ClassVar[Literal["summarization_retry_attempt_start"]] = (
        "summarization_retry_attempt_start"
    )


@dataclass(slots=True, kw_only=True)
class SummarizationRetryFinishedEvent:
    """摘要重试序列收尾（成功、耗尽或取消都恰好发一次）。"""

    type: ClassVar[Literal["summarization_retry_finished"]] = "summarization_retry_finished"


@dataclass(slots=True, kw_only=True)
class ExtensionErrorEvent:
    """一个扩展在某个钩子上失败了，失败已被隔离。

    它不是错误路径的替代品：主流程继续，事件只是让 UI / RPC 客户端知道"你以为生效
    的那条规则可能没生效"。``extension`` 是扩展名，``event`` 是钩子名。
    """

    extension: str
    event: str
    error: str

    type: ClassVar[Literal["extension_error"]] = "extension_error"


class CompactionCancelledByExtension(SummarizationError):
    """扩展取消了这次压缩。

    它不是失败：与用户取消走同一条收尾路径（``CompactionEndEvent(aborted=True)``），
    区别只在谁按的停止键。会话层据此决定事件字段，调用方据此决定要不要重试。
    """


@dataclass(slots=True, kw_only=True)
class CompletionEvidenceEvent:
    """一次逻辑 run 的完成证据。只在**这次 run 改过文件**时发出。

    ``unverified`` 为真表示"改了文件、但一条验证命令都没跑"。它不是错误：改动可能
    本来就是文档或配置，验证也确实可能无从跑起。它的用途是让用户与上层知道
    "这一次的结论没有执行证据"，模型自己在最终回答里应当写明。

    ``reminder_sent`` 说明会话是否已经为此追问过模型一次。追问只发生一次：模型第二次
    仍然没有跑检查时，会话不再循环追问——那样会把"提醒"变成另一条无限循环。
    """

    #: 本次 run 成功写入/编辑过的路径，按第一次出现的顺序。
    modified_paths: list[str]
    #: 本次 run 执行过的验证命令原文，按执行顺序。
    verification_commands: list[str]
    #: 是否已经因为"有改动、没验证"追问过模型。
    reminder_sent: bool
    #: 有改动、却没有验证命令。
    unverified: bool

    type: ClassVar[Literal["completion_evidence"]] = "completion_evidence"


@dataclass(slots=True, kw_only=True)
class ContextWarningEvent:
    """上下文接近自动压缩触发线。

    ``remaining_percent`` 的分母是触发线本身，不是整个上下文窗口：用户要知道的是
    "离下一次压缩还剩多少可用空间"。这条事件只播报事实，不改变压缩策略；
    阈值、预留与触发时机全部由 :class:`~braid_coding_agent.compaction.prepare.CompactionSettings`
    决定。
    """

    context_window: int
    tokens: int
    threshold: int
    remaining_tokens: int
    remaining_percent: float

    type: ClassVar[Literal["context_warning"]] = "context_warning"


@dataclass(slots=True, kw_only=True)
class PlanUpdateEvent:
    """计划真的变了：版本号前进了一步。

    只在 ``update_plan`` 工具**成功执行**且内容与上一版不同时发出。重复提交同一份
    表、被参数校验或权限拒绝的调用都不发事件——界面不该为一个没有发生的变化重画。
    计划本身存树上的 ``custom`` 条目（见 :mod:`.plan`），事件里带的是**派生状态**，
    客户端重放会话文件也能算出同样的表。
    """

    state: PlanState

    type: ClassVar[Literal["plan_update"]] = "plan_update"


@dataclass(slots=True, kw_only=True)
class PlanModeEvent:
    """规划模式状态变了：进入、提交计划、批准、要求修改或退出。

    ``state`` 带上完整状态（含计划全文），因为界面要在审批之前把计划显示出来：
    审批提示只说"以上计划是否批准"，计划正文由这条事件负责呈现与留档。
    """

    state: PlanModeState
    reason: PlanModeReason

    type: ClassVar[Literal["plan_mode"]] = "plan_mode"


#: 会话对外发出的事件：Agent 事件原样转发，外加会话级事件、重试事件与压缩事件。
type SessionEvent = (
    AgentEvent
    | AgentEndWithRetryEvent
    | AgentSettledEvent
    | AutoRetryStartEvent
    | AutoRetryEndEvent
    | CompactionEndEvent
    | CompactionStartEvent
    | CompletionEvidenceEvent
    | ContextWarningEvent
    | ExtensionErrorEvent
    | PlanModeEvent
    | PlanUpdateEvent
    | QueueUpdateEvent
    | ModelChangedEvent
    | SummarizationRetryAttemptStartEvent
    | SummarizationRetryFinishedEvent
    | SummarizationRetryScheduledEvent
    | ThinkingLevelChangedEvent
    | ToolResultCleanupEvent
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
    :param overflow_recovery: 溢出恢复钩子。``None`` 且未提供 ``compaction_settings``
        时，检测到溢出也不恢复。``compaction_settings`` 提供后，内建压缩成为标准
        恢复实现；显式钩子仍优先。
    :param compaction_settings: 压缩设置。提供后启用三件事：请求前/run 后的
        阈值检查（自动压缩）、溢出时的内建压缩恢复、请求上下文改由会话投影
        提供。``None``（缺省）表示整个压缩系统不参与本会话。
    :param effort: 启动时的思考强度选择。``auto`` 按配置与模型默认档位自动解析；
        会话里有 ``thinking_level_change`` 记录时以记录为准。``None``（缺省）
        表示使用 ``auto``。
    :param extensions: 扩展运行时。提供后启用四件事：扩展注册的工具进入可执行集合、
        ``before_agent_start`` 改提示词、``context`` 改对话、工具执行前后两个钩子
        （阻断/改写）、``session_before_compact`` 取消或接管压缩。``None``（缺省）
        表示本会话不认识扩展机制。
    :param retry_sleep: 退避睡眠实现，测试注入假时钟用；缺省用可取消的真实睡眠。
    :param tool_outputs: ``bash`` 完整输出的落盘目录。内存会话在 :meth:`dispose` 时
        整体删除，落盘会话把文件留给保留期（见 :mod:`braid_coding_agent.tools.output_store`）。
    :param config: 启动时构造一次的配置对象。界面按它列出模型目录、默认模型与来源。
    :param credentials: 凭证状况。界面按它标出"这个模型现在不可用，原因是什么"。
    :param project_context: 可刷新的规则文件快照。
    :param permission_engine: 工具执行前的权限判定。``None`` 表示不启用权限引擎。
        它与扩展钩子装在同一个 ``before_tool_call`` 上，权限先判、扩展后判。
    :param plan_mode: 规划模式状态。给出了才有 ``/plan`` 的能力：进入时把权限引擎切到
        ``plan``，退出时切回进入前的模式。``None`` 表示这次运行不支持规划模式。
    :param checkpoints: 文件检查点。给了就启用三件事：``write`` / ``edit`` 执行前
        记下目标文件内容，``bash`` 前后记工作区状态，每次 run 的边界开合一个回合。
        它排在权限判定之后、扩展之前：被拒绝的调用不该产生任何快照。
    :param verify: ``verify`` 工具的连续失败预算。每次用户回合开始时清零——
        "连续三次验证失败就停"是同一个任务的约束，换个新任务不该带着旧账。
    :param observability: 观测收集器。``None`` 表示本会话不采集 span、审计与用量汇总。
        收集器订阅会话事件，并在工具钩子之后接收权限判定；它不参与任何决策。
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
        compaction_settings: CompactionSettings | None = None,
        extensions: ExtensionRunner | None = None,
        retry_sleep: RetrySleepFn | None = None,
        tool_outputs: ToolOutputStore | None = None,
        effort: EffortSelection | None = None,
        config: AgentConfig | None = None,
        credentials: Credentials | None = None,
        project_context: ProjectContext | None = None,
        skills_loader: SkillsLoader | None = None,
        permission_engine: PermissionEngine | None = None,
        plan_mode: PlanMode | None = None,
        sandbox: SandboxOperations | None = None,
        checkpoints: CheckpointStore | None = None,
        plan: PlanStore | None = None,
        verify: VerifyBudget | None = None,
        observability: ObservabilityCollector | None = None,
        memory: MemoryContext | None = None,
    ) -> None:
        self._agent = agent
        self._session = session
        self._models = models
        #: 启动时构造一次的配置与凭证。界面按它们显示"模型从哪来、哪些现在不能用"。
        #: ``None`` 表示库调用方自己拼的会话，没有配置层参与。
        self._config = config
        self._credentials = credentials
        #: 可刷新的规则文件来源。每次 prompt 之前重读磁盘，变化时更新两份 builder。
        self._project_context = project_context
        #: 可刷新的技能来源。与规则文件同样按哈希比较，变化时更新 skills 分节。
        self._skills_loader = skills_loader
        #: 调用方给的提示词来源。``_prompt`` 是"算上扩展工具之后"的那份：
        #: 工具集与上下文文件都会随会话变化，其余分节文本不动。
        self._base_prompt = prompt_builder
        self._prompt = prompt_builder
        #: 调用方给的 ``--append-system-prompt``。规划模式的指引按当前状态拼在它后面：
        #: 每轮从这份原文重算，退出规划模式后能回到一字不差的原样。
        self._user_append = prompt_builder.append_system_prompt
        self._extensions = extensions
        #: 权限判定属于会话状态：换会话要连"本会话已批准"一起换掉。
        self._permission_engine = permission_engine
        #: 命令执行的技术边界。进程级共享（代理端口只该有一个），界面通过 ``/sandbox`` 读它。
        self._sandbox = sandbox
        #: 文件检查点。与会话同生命周期：``/clear`` 换会话也换快照目录。
        self._checkpoints = checkpoints
        #: 计划状态。``None`` 表示这次运行没有 ``update_plan`` 工具，也就没有事件。
        self._plan = plan
        #: 规划模式。``None`` 表示这次运行不支持 ``/plan``（没有权限引擎或没有交互入口）。
        self._plan_mode = plan_mode
        #: 验证工具的连续失败预算。``None`` 表示本次运行没有 ``verify`` 工具。
        self._verify = verify
        #: 观测收集器。``None`` 表示本会话不采集任何可观测性数据。
        self._observability = observability
        #: Core Memory。``None`` 表示本次会话没有装配记忆；提问流程按原样工作。
        self._memory = memory
        self._memory_injection: MemoryInjection | None = None
        #: 会话事件驱动的记忆自动化。只在主会话且策略启用时创建。
        self._memory_automation: MemoryAutomationRuntime | None = None
        #: 已经通知过界面的计划版本。构造时取当前版本：``/resume`` 恢复出的旧计划
        #: 不该再发一次"新计划"事件。
        self._plan_notified_revision = plan.state.revision if plan is not None else 0
        self._tool_outputs = tool_outputs
        #: 启动时的选择。会话记录为 ``auto`` 时，这一层继续参与解析。
        self._startup_effort: EffortSelection = effort if effort is not None else "auto"
        #: 用户在 ``/effort`` 里的选择。``auto`` 在每次切换模型后重新解析，
        #: 实际发给模型的档位存在 ``Agent.state.thinking_level``。
        self._effort: EffortSelection = self._startup_effort
        #: 这个选择是否来自 ``/effort`` 或会话记录。启动参数与配置只影响本次进程，
        #: 不写进会话，避免它们在下一次恢复时压过更新的配置。
        self._effort_recorded = False
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._recorder = SessionRecorder(session)
        self._listeners: list[SessionListener] = []
        #: 正在跑 ``_run`` 的任务。``dispose`` 要等它把收尾（检查点回合、完成证据、
        #: ``agent_settled``）全部做完，否则收尾会在监听器被清空之后才发生。
        self._run_task: asyncio.Task[None] | None = None
        self._steering_texts: list[str] = []
        self._follow_up_texts: list[str] = []
        self._abort_requested = False
        self._disposed = False

        # ---- 重试与溢出恢复 --------------------------------------------
        # 策略显式传入才启用：库的默认行为必须可预测，真实退避（2s/4s/8s）
        # 出现在不知情的调用方里就是事故。
        self._retry_policy = retry_policy
        self._overflow_recovery = overflow_recovery
        self._retry_sleep = retry_sleep
        self._retry_attempt = 0
        self._retry_token: CancelToken | None = None
        # ---- 压缩 ------------------------------------------------------
        # 设置提供后，请求上下文改由会话投影提供（见 _install_request_projection），
        # 这是"压缩是树上的投影"能对请求生效的前提。
        self._compaction_settings = compaction_settings
        self._compaction_token: CancelToken | None = None
        # 失败响应：下一次请求要重发它。设置它的只有自动重试与溢出恢复；
        # 上下文里已经没有这条消息（被投影省略了），所以下一次请求按"续跑"路由。
        self._failed_response: AssistantMessage | None = None
        self._overflow_recovery_attempted = False
        self._last_assistant_message: AssistantMessage | None = None
        # 消息对象 → 会话条目 id。键是 id()：record 时的对象、转录里的对象、
        # 会话条目里的对象是同一个引用，对象活着期间 id 不会变。
        self._entry_ids: dict[int, str] = {}
        # ---- 完成证据 --------------------------------------------------
        # 与 run 同生命周期：prompt() 开头清零，agent_settled 之前结算。
        self._evidence = RunEvidence()
        self._completion_evidence: CompletionEvidenceEvent | None = None
        # ---- 上下文提示 ------------------------------------------------
        # 只在"从不告警变成告警"时发一次；压缩之后剩余空间恢复，状态跟着复位。
        self._context_warned = False

        self._refresh_tools()
        self._restore_or_initialize()
        if plan_mode is not None:
            # 状态变化由规划模式自己发起（工具里也在改），会话负责把它变成事件。
            plan_mode.bind_notify(self._on_plan_mode_change)
        if compaction_settings is not None:
            self._install_request_projection()
        self._unsubscribe_extension_errors: Callable[[], None] = lambda: None
        if extensions is not None or permission_engine is not None or checkpoints is not None:
            self._install_tool_hooks()
        if extensions is not None:
            extensions.bind_append_entry(self._session.append_custom)
            self._install_extension_context()
            self._unsubscribe_extension_errors = extensions.on_error(self._on_extension_error)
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
    def extensions(self) -> ExtensionRunner | None:
        """扩展运行时。``None`` 表示本会话不认识扩展机制。

        REPL 用它列出扩展注册的命令；测试用它断言加载/卸载的结果。
        """
        return self._extensions

    @property
    def permission_engine(self) -> PermissionEngine | None:
        """当前会话的权限引擎。``None`` 表示这次运行没有装配权限判定。"""
        return self._permission_engine

    @property
    def sandbox(self) -> SandboxOperations | None:
        """命令执行的沙箱。``None`` 表示 ``mode = "off"``，命令以当前用户权限运行。"""
        return self._sandbox

    @property
    def checkpoints(self) -> CheckpointStore | None:
        """文件检查点。``None`` 表示这次运行不记录文件快照，``/undo`` 不可用。"""
        return self._checkpoints

    @property
    def plan(self) -> PlanStore | None:
        """当前会话的计划。``None`` 表示这次运行没有装配 ``update_plan``。"""
        return self._plan

    @property
    def plan_mode(self) -> PlanMode | None:
        """规划模式。``None`` 表示这次运行不支持 ``/plan``。"""
        return self._plan_mode

    @property
    def verify_budget(self) -> VerifyBudget | None:
        """``verify`` 工具的连续失败预算。``None`` 表示本次运行没有 ``verify``。

        ``/status`` 与测试按它读"这一轮已经连续失败几次"。
        """
        return self._verify

    @property
    def observability(self) -> ObservabilityCollector | None:
        """本次运行的观测收集器。``None`` 表示未启用。``/status`` 从这里读 trace id。"""
        return self._observability

    @property
    def memory(self) -> MemoryContext | None:
        """本次会话的记忆上下文。``None`` 表示未装配或已被禁止访问。"""
        return self._memory

    def memory_status(self) -> MemoryStatus | None:
        """记忆范围、条数与最近一次注入的占用。"""
        return None if self._memory is None else self._memory.status()

    def memory_ref(self) -> MemorySessionRef | None:
        """交给子代理的记忆位置与父会话授权范围。"""
        context = self._memory
        if context is None:
            return None
        return MemorySessionRef(
            session_id=self._session.get_session_id(),
            session_dir=context.store.session_dir,
            scopes=context.store.access.scopes,
            agent_id=context.agent_id,
        )

    def _memory_automation_runtime(self) -> MemoryAutomationRuntime | None:
        """按需创建自动化运行时。子会话与只读会话不参与自动提取。"""
        context = self._memory
        if context is None or not context.store.access.writable:
            return None
        if context.agent_kind != "main":
            return None
        if self._memory_automation is not None:
            return self._memory_automation
        from braid_coding_agent.memory.durable_support import durable_available

        if not durable_available():
            return None
        from braid_coding_agent.memory.automation_runtime import MemoryAutomationRuntime

        self._memory_automation = MemoryAutomationRuntime(
            context=context,
            session=self,
            models=self._models,
            clock=self._clock,
        )
        return self._memory_automation

    def _schedule_memory_automation(self, trigger: AutomationTrigger) -> None:
        runtime = self._memory_automation_runtime()
        if runtime is not None:
            runtime.schedule(trigger)

    def _maybe_schedule_memory_automation(self, event: SessionEvent) -> None:
        if isinstance(event, AgentSettledEvent) and not event.aborted:
            self._schedule_memory_automation("agent_end")
        elif isinstance(event, CompactionEndEvent) and not event.aborted and not event.will_retry:
            self._schedule_memory_automation("compaction_end")

    @property
    def model(self) -> Model:
        """当前模型。"""
        return self._agent.state.model

    @property
    def config(self) -> AgentConfig | None:
        """启动时构造的配置对象。``None`` 表示库调用方没有装配配置层。

        ``/models`` 与 ``braid models`` 读同一份对象：运行中不重读文件，界面显示的
        就是装配时用的那份，不会出现"列表里的数字和实际请求按的数字不同"。
        """
        return self._config

    @property
    def credentials(self) -> Credentials | None:
        """凭证状况来源。``None`` 表示这个会话不知道自己用的是哪个 Key。"""
        return self._credentials

    @property
    def project_context(self) -> ProjectContext | None:
        """规则文件的可刷新状态。``/context`` 按它列出文件、字符数与变化时间。

        ``None`` 表示库调用方自己拼的会话，没有配置层与规则文件发现。
        """
        return self._project_context

    @property
    def skills_loader(self) -> SkillsLoader | None:
        """可刷新的技能来源。``/skills`` 用它列清单，``/skill`` 用它按名字加载正文。"""
        return self._skills_loader

    @property
    def thinking_level(self) -> ModelThinkingLevel:
        """当前思考级别（已钳制到模型支持的档位）。"""
        return self._agent.state.thinking_level

    @property
    def effort(self) -> EffortSelection:
        """用户在 ``/effort`` 里的选择；``auto`` 表示按配置与模型默认档位自动解析。"""
        return self._effort

    @property
    def usage(self) -> SessionUsage:
        """本次会话进程内累计的用量。恢复的历史不计入——那些数字在会话文件里。"""
        return self._recorder.usage

    @property
    def completion_evidence(self) -> CompletionEvidenceEvent | None:
        """上一次逻辑 run 的完成证据；那次 run 没改文件时为 ``None``。

        文本模式用它决定要不要在 stderr 写一句"未验证"：stdout 是产物通道，
        结论的可信度属于诊断信息。
        """
        return self._completion_evidence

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

    @property
    def is_compacting(self) -> bool:
        """是否有一次压缩正在进行（手动或自动）。

        RPC 的 ``get_state`` 与 ``prompt`` 预检都要读它：压缩期间提交提示会被拒绝，
        客户端得先知道"现在是不是压着"。
        """
        return self._compaction_token is not None

    @property
    def compaction_settings(self) -> CompactionSettings | None:
        """压缩设置。``None`` 表示整个压缩系统不参与本会话（自动压缩因此为关）。"""
        return self._compaction_settings

    def context_status(self) -> ContextStatus:
        """一份只读的会话状态快照。

        数字全部来自会话自己持有的事实：模型窗口取当前选中的模型；上下文体积取
        **会话投影**，压缩与 ``context_edit`` 已经体现在里面；累计用量遍历会话树的
        全部条目。刻意不读 :attr:`usage`：那份只覆盖本进程，恢复出来的历史会凭空
        消失。

        ``near_limit`` 的判据是"剩余空间占触发线不足 20%"：它回答的是"离下一次
        压缩还有多少空间"。
        """
        model = self.model
        window = model.context_window or 0
        settings = self._compaction_settings
        enabled = settings is not None and settings.enabled
        reserve = settings.reserve_tokens if enabled and settings is not None else None
        threshold = max(window - reserve, 0) if reserve is not None and window > 0 else None

        projection = self._session.build_projection()
        estimate = estimate_projected_context_tokens(projection, self._session.get_branch())
        percent = estimate.tokens / window * 100.0 if window > 0 else 0.0
        remaining = threshold - estimate.tokens if threshold is not None else None
        near_limit = (
            threshold is not None
            and threshold > 0
            and remaining is not None
            and remaining <= threshold * CONTEXT_WARNING_RATIO
        )
        return ContextStatus(
            model=f"{model.provider}/{model.id}",
            context_window=window,
            tokens=estimate.tokens,
            usage_tokens=estimate.usage_tokens,
            trailing_tokens=estimate.trailing_tokens,
            percent=percent,
            auto_compaction_enabled=enabled,
            reserve_tokens=reserve,
            threshold=threshold,
            remaining_tokens=remaining,
            near_limit=near_limit,
            totals=SessionTotals.from_entries(self._session.get_entries()),
            tool_names=tuple(tool.name for tool in self._effective_tools()),
            queue_length=len(self._steering_texts) + len(self._follow_up_texts),
            plan=self._plan.state if self._plan is not None else None,
            plan_mode=self._plan_mode.state if self._plan_mode is not None else None,
        )

    def context_breakdown(
        self,
        *,
        subagent_names: Sequence[str] = (),
        mcp_servers: Sequence[str] = (),
    ) -> ContextBreakdown:
        """当前请求的上下文来源明细。

        总量与 :meth:`context_status` 是同一个数字：有服务端 usage 时它来自服务端，
        分项来自字符估算，两者之间的差额单独列出。子代理的完整提示词属于另一个
        会话，这里只计主会话里的 ``task`` 工具声明；名字只作为说明传进来。
        """
        projection = self._session.build_projection()
        system = get_current_system_message(cast("Sequence[Message]", projection.messages))
        loader = self._skills_loader
        skill_names = tuple(doc.name for doc in loader.documents) if loader is not None else ()
        status = self.context_status()
        return build_context_breakdown(
            system=system,
            messages=projection.messages,
            total_tokens=status.tokens,
            context_window=status.context_window,
            subagent_names=subagent_names,
            skill_names=skill_names,
            mcp_servers=mcp_servers,
            memory_count=(
                len(self._memory_injection.entries) if self._memory_injection is not None else 0
            ),
        )

    def get_steering_messages(self) -> list[str]:
        """待注入的 steering 文本，按入队顺序。"""
        return list(self._steering_texts)

    def get_follow_up_messages(self) -> list[str]:
        """待注入的 follow-up 文本，按入队顺序。"""
        return list(self._follow_up_texts)

    # ---------------------------------------------------------------- 订阅

    def subscribe(self, listener: SessionListener) -> Callable[[], None]:
        """注册会话订阅者，返回取消订阅的函数。

        监听器抛异常会让当前 run 进入失败处理（与 :class:`braid_agent.Agent` 的规则一致）：
        它发生在事件分发的中途，循环已经无法假装一切正常。错误隔离是扩展机制的事，
        不是编排层能兜住的。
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

        1. 扩展的工具集合更新一次（可能被加载或卸载过）；
        2. ``before_agent_start`` 让扩展改提示词分节、追加消息；
        3. 提示词补丁（有变化才算）插在用户消息前面——模型要先知道新规则；
        4. 这些消息一起交给 ``agent.prompt``，循环在第一次请求之前就把它们走完
           ``message_end``，所以请求发出时会话文件里已经有用户消息与补丁；
        5. 助手消息与工具结果在各自的 ``message_end`` 落盘。

        :raises RuntimeError: 会话已释放，已有一次 run 在进行（要插话请用
            :meth:`steer` / :meth:`follow_up`），或压缩正在进行。
        :raises ValueError: 文本为空。空文本不产生一条空用户消息——那会让模型收到
            一个没有内容的请求；要"只有技能正文"的一轮，走 :meth:`invoke_skill`。
        """
        if not text.strip() and not images:
            raise ValueError("prompt 需要非空文本")
        await self._start_run(text, images)

    async def _start_run(
        self,
        text: str,
        images: Sequence[ImageContent] | None,
        *,
        leading: Sequence[AgentMessage] = (),
    ) -> None:
        """一次 run 的公共前置：前置检查、计数重置、观测边界与消息准备。

        :param leading: 排在扩展消息之后、用户消息之前的消息。技能调用把正文放在
            这里，于是同一个请求里"系统提示词补丁 → 技能正文 → 用户参数"顺序成立。
        """
        self._require_active()
        if self._compaction_token is not None:
            raise RuntimeError(
                "Cannot submit a prompt while compaction is in progress. "
                "Wait for compaction to finish and retry."
            )
        if self._agent.state.is_streaming:
            raise RuntimeError(
                "AgentSession is already processing a prompt. "
                "Use steer() or follow_up() to queue messages, or wait for idle."
            )

        # 发送前的阈值检查：上一条助手消息可能已经
        # 把上下文顶过线（尤其它以 aborted 收尾时，run 后检查会跳过它）。
        # 忽略返回值：这里的压缩只服务于即将发出的请求，不续跑任何东西。
        if self._compaction_settings is not None:
            last_assistant = self._find_last_assistant_message()
            if last_assistant is not None:
                await self._check_compaction(last_assistant, skip_aborted_check=False)

        # 新的一次用户回合：验证失败预算重新给满。放在这里而不是 run 收尾，
        # 是因为一次 run 内部的自动重试与压缩续跑都属于同一个任务。
        if self._verify is not None:
            self._verify.begin_turn()

        # 规划模式的提示词段落按当前状态重算：进入、批准、退出都在这里生效，
        # 变化会以一条系统消息补丁出现在用户消息之前。
        self._apply_plan_section()

        # 观测边界：一次用户输入 = 一条 trace。放在准备消息之后、进入循环之前，
        # 这样 span 树里第一个事件就是 agent_start。
        if self._observability is not None:
            current = self.model
            self._observability.begin_run(
                session_id=self._session.get_session_id(),
                model=f"{current.provider}/{current.id}",
            )
        await self._run(await self._prepare_prompts(text, images, leading=leading))

    async def enter_plan_mode(self, goal: str = "") -> PlanModeState:
        """进入规划模式：切只读、装规划指引、暴露 ``submit_plan``。

        模式一直生效到用户批准或主动退出，不随回合结束恢复。状态写在会话树上，
        所以压缩与 ``/resume`` 之后仍然有效。

        :raises RuntimeError: 本次运行没有装配规划模式、没有权限引擎，或正有一次
            run 在进行。运行中换模式会让这一次 run 的提示词与权限判定不一致。
        """
        self._require_active()
        self._require_idle_for_mode_change()
        mode = self._plan_mode
        if mode is None:
            raise RuntimeError("本次运行没有装配规划模式，无法进入 /plan")
        state = await mode.enter(goal)
        # 工具与提示词都在下一次请求前重算；这里先刷新一次，让状态查询立刻一致。
        self._apply_plan_section()
        self._refresh_tools()
        return state

    async def approve_plan(self) -> PlanModeState:
        """批准当前计划：退出规划模式，恢复进入前的权限模式。

        :raises RuntimeError: 没有规划模式、还没有可批准的计划，或正有一次 run 在进行。
        """
        self._require_active()
        self._require_idle_for_mode_change()
        mode = self._plan_mode
        if mode is None:
            raise RuntimeError("本次运行没有装配规划模式，无法批准计划")
        state = await mode.approve()
        self._apply_plan_section()
        self._refresh_tools()
        return state

    async def leave_plan_mode(self) -> PlanModeState:
        """退出规划模式（不执行计划）。没在规划模式时同样把状态归零。"""
        self._require_active()
        self._require_idle_for_mode_change()
        mode = self._plan_mode
        if mode is None:
            raise RuntimeError("本次运行没有装配规划模式")
        state = await mode.leave()
        self._apply_plan_section()
        self._refresh_tools()
        return state

    def _require_idle_for_mode_change(self) -> None:
        """模式切换只在两次 run 之间进行。

        运行中切模式会让"这一轮的提示词"与"这一刻的权限判定"对不上：提示词还说只读，
        权限已经放开了。审批因此被安排在回合边界（REPL / TUI / RPC 都在 run 结束后
        才发这条命令）。
        """
        if self._agent.state.is_streaming:
            raise RuntimeError("会话正在运行，不能在回合中途切换规划模式")

    async def steer(
        self, text: str, images: Sequence[ImageContent] | None = None
    ) -> QueuedDisposition:
        """排队一条消息：当前回合与工具执行完之后、下一次请求之前注入。"""
        self._require_active()
        self._agent.steer(self._user_message(text, images))
        self._steering_texts.append(text)
        await self._emit_queue_update()
        return "queued"

    def load_skill(self, name: str) -> SkillDocument:
        """把一份技能的正文作为 custom 消息注入转录与会话，供下一回合的模型读取。

        与 ``skill`` 工具的区别在触发方：工具由模型主动调用，这里由用户用 ``/skill``
        显式加载——因此 ``disable-model-invocation`` 的技能也能进来。权限检查与工具
        共用 :func:`check_skill_access`，用户显式加载同样不能越过权限规则。

        只准备上下文，不发起 run：用户接着说自己要做什么。要"加载即执行"用
        :meth:`invoke_skill`，``/<技能名>`` 走的是那条路径。
        """
        doc = self._require_user_skill(name)
        # CustomMessage.role 是 ClassVar，结构上不满足 AgentMessage 的可变属性要求；
        # 循环只读 role，convert_to_llm 按类型分派，收窄是安全的（见 extensions/runner.py）。
        agent_message = cast("AgentMessage", self._skill_message(doc))
        self._agent.state.messages.append(agent_message)
        self._recorder.record(agent_message)
        return doc

    async def invoke_skill(self, name: str, args: str = "") -> SkillDocument:
        """用户以 ``/<技能名>`` 调用技能：正文进转录，并立刻跑一次 run。

        正文排在用户参数之前，因此同一个请求里模型先读到流程、再读到这次调用的具体
        要求。没有参数时这一轮的指令就是正文本身——这正是斜杠命令与 ``/skill``
        的差别：``/skill`` 只准备上下文，``/<技能名>`` 是一条命令。

        :raises RuntimeError: 会话已释放、已有一次 run 在进行，或没有装配 Skills。
        :raises ValueError: 技能不存在，或被 ``user-invocable: false`` 排除在用户侧之外。
        :raises PermissionError: 技能声明的工具或权限不满足当前模式。
        """
        doc = self._require_user_skill(name)
        # 收窄理由见 load_skill：CustomMessage 的 role 是 ClassVar。
        message = cast("AgentMessage", self._skill_message(doc))
        await self._start_run(args, None, leading=[message])
        return doc

    def _require_user_skill(self, name: str) -> SkillDocument:
        """解析用户侧可调用的技能：存在、允许用户调用、权限预检通过。"""
        loader = self._skills_loader
        if loader is None:
            raise RuntimeError("本次运行没有装配 Skills，无法加载技能")
        doc = loader.find(name)
        if doc is None:
            raise ValueError(f"没有名为 {name!r} 的技能（用 /skills 查看可用技能）")
        if not doc.user_invocable:
            raise ValueError(f"技能 {name!r} 标记了 user-invocable: false，只能由模型加载")
        access = check_skill_access(doc, self._permission_engine, cwd=str(self._prompt.cwd))
        if not access.allowed:
            raise PermissionError(access.reason)
        return doc

    def _skill_message(self, doc: SkillDocument) -> CustomMessage:
        """技能正文的消息形状：外层标签给出名字，正文原样。"""
        return CustomMessage(
            custom_type="skill",
            timestamp=self._clock.now_ms(),
            content=(f'<skill name="{doc.name}">\n{doc.body}\n</skill>'),
            display=True,
            details={"path": doc.file_path},
        )

    async def follow_up(
        self, text: str, images: Sequence[ImageContent] | None = None
    ) -> QueuedDisposition:
        """排队一条消息：Agent 本来要停下来时才注入。"""
        self._require_active()
        self._agent.follow_up(self._user_message(text, images))
        self._follow_up_texts.append(text)
        await self._emit_queue_update()
        return "queued"

    # ---------------------------------------------------------------- 控制

    async def abort(self) -> None:
        """取消当前 run 并等到空闲。取消是数据：转录里会留下一条 ``aborted`` 消息。

        退避等待中的重试也会被取消：退避醒来后发 ``auto_retry_end(success=False)``
        并放弃这次重试，run 随之收尾。进行中的压缩同样被取消：
        摘要请求响应取消后，本次压缩不写任何条目。
        """
        self._abort_requested = True
        self.abort_retry()
        self.abort_compaction()
        self._agent.abort()
        await self._agent.wait_for_idle()

    def abort_retry(self) -> None:
        """取消正在进行的退避等待。空闲或不在重试时什么都不做。"""
        if self._retry_token is not None:
            self._retry_token.cancel("Aborted by user")

    def abort_compaction(self) -> None:
        """取消正在进行的压缩（手动或自动）。空闲时什么都不做。"""
        if self._compaction_token is not None:
            self._compaction_token.cancel("Aborted by user")

    async def wait_for_idle(self) -> None:
        """等到当前 run 与它的 ``agent_end`` 订阅者全部完成。"""
        await self._agent.wait_for_idle()

    # ------------------------------------------------------------ 会话回退

    def rewind_conversation(self, target_entry_id: str | None, *, summary: str) -> str:
        """把对话拨回 ``target_entry_id`` 之后，返回新的叶子条目 id。

        ``target_entry_id`` 为 ``None`` 表示回到会话开始。做法是在树上追加一条
        branch_summary 条目（``parent_id`` 指向目标，``from_id`` 记下被放弃的叶子），
        再把 Agent 的转录按新路径重算一遍。

        三样进程内状态必须一起清掉：条目 id 映射（指向已放弃的消息）、上一条助手消息
        （自动重试与压缩拿它当判断依据）、计划与规划模式的状态（它们从树上算出来，
        树上那几条已经被放弃了）。漏掉任何一样，下一次请求都会带着一个不存在的过去。

        :raises RuntimeError: 会话已释放，或正在跑一次 run。
        :raises ValueError: 目标条目不在活动分支上。
        """
        self._require_active()
        self._require_idle_for_mode_change()
        entry_id = self._session.rewind(target_entry_id, summary)
        self._entry_ids.clear()
        self._last_assistant_message = None
        self._overflow_recovery_attempted = False
        if self._plan is not None:
            self._plan.reload()
        if self._plan_mode is not None:
            self._plan_mode.reload()
            self._apply_plan_section()
            self._refresh_tools()
        self._restore_effort()
        self._refresh_finalized_context()
        return entry_id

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
        # ``auto`` 按新模型的配置与默认档位重新解析，模型切换本身不写思考条目：
        # 恢复会话时会按记录下来的模型重新算一次。用户选了具体档位时则要记账，
        # 否则换到不支持的模型后，下一次恢复会把这次选择丢掉。
        await self._apply_effort(
            self._effort, record=self._effort_recorded and self._effort != "auto"
        )

    async def set_thinking_level(self, level: ModelThinkingLevel) -> None:
        """兼容入口：把具体档位当作一次 ``/effort`` 选择。"""
        await self.set_effort(level)

    async def set_effort(self, selection: EffortSelection) -> None:
        """设置思考强度选择，并写成 session entry。

        用户选择与模型实际能执行的档位分开保存：选了 ``high`` 但当前模型只能
        ``off`` 时，会话仍记住 ``high``，换到支持它的模型后继续使用。
        """
        self._require_active()
        self._effort = selection
        self._effort_recorded = True
        await self._apply_effort(selection, record=True)

    async def _apply_effort(self, selection: EffortSelection, *, record: bool) -> None:
        model = self._agent.state.model
        effective = self._resolve_effort(model, selection)
        previous = self._agent.state.thinking_level
        if effective == previous:
            if record:
                self._session.append_thinking_level_change(selection)
            return
        self._agent.state.thinking_level = effective
        if record:
            self._session.append_thinking_level_change(selection)
        await self._dispatch(ThinkingLevelChangedEvent(level=effective, previous=previous))

    def _resolve_effort(self, model: Model, selection: EffortSelection) -> ModelThinkingLevel:
        """``auto`` 先取配置里更低的优先级，最后才落到模型自己的默认档位。"""
        if selection == "auto":
            if self._startup_effort != "auto":
                return resolve_effort(model, self._startup_effort)
            if self._config is not None:
                configured = self._config.configured_effort(f"{model.provider}/{model.id}")
                if configured is not None:
                    return resolve_effort(model, configured)
        return resolve_effort(model, selection)

    # ---------------------------------------------------------------- 压缩

    async def compact(self, custom_instructions: str | None = None) -> CompactionResult:
        """手动压缩（``/compact`` 的库入口），返回压缩结果。

        与自动压缩共用同一套准备与摘要流程，但不受 ``enabled`` 约束：用户
        明确要求时"配置里关了自动压缩"不构成拒绝理由。先取消当前 run
        压缩结束后转录已重建，下一次请求从压缩后的
        投影出发。手动压缩永不自动续跑。

        :param custom_instructions: 可选的摘要侧重点，追加到摘要提示词。
        :raises SummarizationError: 没有可压缩的内容（会话太小或已压缩），
            或摘要请求失败。失败时不写任何条目。
        :raises RuntimeError: 会话已释放，或已有压缩正在进行。
        """
        self._require_active()
        if self._compaction_token is not None:
            raise RuntimeError("Cannot compact while another compaction is in progress")
        await self.abort()

        settings = self._compaction_settings or DEFAULT_COMPACTION_SETTINGS
        token = CancelToken()
        self._compaction_token = token
        await self._dispatch(CompactionStartEvent(reason="manual"))
        try:
            branch = self._session.get_branch()
            preparation = prepare_compaction(branch, settings)
            if preparation is None:
                last = branch[-1] if branch else None
                if isinstance(last, CompactionEntry):
                    raise SummarizationError("Already compacted")
                raise SummarizationError("Nothing to compact (session too small)")
            # 扩展先发言：它可以取消这次压缩，也可以直接给出摘要（跳过模型调用）。
            from_extension = False
            result = await self._request_extension_compaction(
                preparation, custom_instructions, "manual", False
            )
            if result is not None:
                from_extension = True
            else:
                result = await generate_compaction(
                    preparation,
                    self.model,
                    stream_fn=self._agent.stream_fn,
                    custom_instructions=custom_instructions,
                    signal=token,
                    thinking_level=self._agent.state.thinking_level,
                    retry=self._retry_policy,
                    callbacks=self._summarization_callbacks("manual"),
                    clock=self._clock,
                    sleep_fn=self._retry_sleep,
                )
            if token.cancelled:
                raise SummarizationError("Compaction cancelled")
            self._persist_compaction(result, from_extension=from_extension)
            await self._dispatch(
                CompactionEndEvent(reason="manual", result=result, aborted=False, will_retry=False)
            )
            return result
        except Exception as exc:
            aborted = token.cancelled or isinstance(exc, CompactionCancelledByExtension)
            await self._dispatch(
                CompactionEndEvent(
                    reason="manual",
                    result=None,
                    aborted=aborted,
                    will_retry=False,
                    error_message=None if aborted else f"Compaction failed: {exc}",
                )
            )
            raise
        finally:
            if self._compaction_token is token:
                self._compaction_token = None

    # ---------------------------------------------------------------- 释放

    async def dispose(self) -> None:
        """取消运行、取消退避、取消压缩、取消订阅、通知扩展、丢掉监听器。可重复调用。

        最后释放会话文件的跨进程锁：此前的 ``wait_for_idle`` 保证不会再有
        条目要写，锁交出去之后别的进程才能打开同一个会话。
        """
        if self._disposed:
            return
        self._disposed = True
        self._abort_requested = True
        self.abort_retry()
        self.abort_compaction()
        self._agent.abort()
        await self._agent.wait_for_idle()
        # ``wait_for_idle`` 只等到**内核** run 结束。会话层的收尾（检查点回合、完成
        # 证据、``agent_settled``）在它之后，可能还在等一次磁盘 I/O。不等这一步就
        # 清监听器，客户端会永远收不到 settle 事件。
        task = self._run_task
        if task is not None and task is not asyncio.current_task():
            await asyncio.gather(task, return_exceptions=True)
        if self._memory_automation is not None:
            self._schedule_memory_automation("session_shutdown")
            await self._memory_automation.shutdown()
        if self._extensions is not None:
            # 扩展在这里关掉自己开的资源。放在退订之前：处理器里可能还会读会话状态。
            await self._extensions.emit(SessionShutdownEvent(reason="quit"))
        self._unsubscribe_extension_errors()
        self._unsubscribe()
        self._listeners.clear()
        self._steering_texts.clear()
        self._follow_up_texts.clear()
        if self._tool_outputs is not None:
            # 放在最后：dispose 之前可能还有一次 bash 在收尾（已完成 wait_for_idle）。
            self._tool_outputs.release()
        self._session.release_lock()

    # -------------------------------------------------------------- 内部

    def _restore_or_initialize(self) -> None:
        """空会话写基线；有历史的会话从投影重建转录。"""
        context = self._session.build_context()
        if context.messages:
            # 投影即事实：压缩、编辑、分支的结果都已经体现在这些消息里，
            # 再"重跑一遍"只会把已经发生过的事重做一次。
            self._agent.state.messages = _as_agent_messages(context.messages)
            self._restore_selection(context.model)
        else:
            baseline = self._prompt.baseline()
            self._session.append_message(baseline)
            self._agent.state.messages = [baseline]
            self._agent.state.thinking_level = self._resolve_effort(
                self._agent.state.model, self._effort
            )
        self._agent.state.tools = self._prompt.tool_list()

    def _restore_selection(self, model_ref: ModelRef | None) -> None:
        """从会话记录恢复模型与思考强度。解析不了模型时保留调用方给的那个。"""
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
        self._restore_effort()

    def _restore_effort(self) -> None:
        """按活动分支恢复 ``/effort`` 选择；没有记录时回到启动选择。"""
        recorded: str | None = None
        for entry in self._session.get_branch():
            if isinstance(entry, ThinkingLevelChangeEntry):
                recorded = entry.thinking_level
        if recorded is None:
            self._effort = self._startup_effort
            self._effort_recorded = False
        else:
            self._effort = _as_effort(recorded)
            self._effort_recorded = True
        self._agent.state.thinking_level = self._resolve_effort(
            self._agent.state.model, self._effort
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
        之间那段时间的真正用途。

        完成证据也在这个边界上结算：``prompt`` 开头清零，``agent_settled``
        之前把"改了什么、验证没有"作为一条事件发出去。放在 ``finally`` 里，是因为
        被取消的 run 同样需要交代——半成品改动没有验证，正是最该说出来的情形。
        """
        self._abort_requested = False
        self._evidence.reset()
        self._completion_evidence = None
        self._run_task = asyncio.current_task()
        # 检查点的回合边界包住整次 run：自动重试、溢出恢复与后续追问都属于
        # "用户的一次要求"，撤销的粒度就是它。
        if self._checkpoints is not None:
            await self._checkpoints.begin_turn()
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
            if self._checkpoints is not None:
                await self._checkpoints.end_turn()
            if self._abort_requested:
                await self._finish_cancelled_retry()
            self._failed_response = None
            await self._dispatch_completion_evidence()
            status = self.context_status()
            await self._dispatch_context_warning(status)
            await self._dispatch(
                AgentSettledEvent(aborted=self._abort_requested, usage=status.totals)
            )
            if self._observability is not None:
                self._observability.finish_run(totals=status.totals, session=self._session)
            self._run_task = None

    async def _on_agent_event(self, event: AgentEvent, signal: CancelToken | None) -> None:
        """Agent 事件 → 落盘 → 重试记账 → 转发。

        顺序是"先改状态，再通知"（与 :class:`braid_agent.Agent` 同一条规则）：
        订阅者收到 ``message_end`` 时，会话文件里已经有这条消息了。重试成功的
        收尾事件（``auto_retry_end``）在 ``message_end`` **之后**发：对订阅者来说，
        "这条消息进了转录"先于"重试序列结束"。
        """
        del signal  # 会话层不消费取消令牌：取消由 Agent 处理，状态由事件反映。
        retry_end: AutoRetryEndEvent | None = None
        plan_tool_end: ToolExecutionEndEvent | None = None
        if isinstance(event, ToolExecutionStartEvent):
            self._evidence.note_start(event.tool_call_id, event.tool_name, event.args)
        elif isinstance(event, ToolExecutionEndEvent):
            self._evidence.note_end(event.tool_call_id, event.tool_name, is_error=event.is_error)
            # 计划事件排到转发之后：订阅者先看到"工具执行完了"，再看到"计划变成了什么"。
            plan_tool_end = event
        elif isinstance(event, MessageEndEvent):
            entry_id = self._recorder.record(event.message)
            if entry_id is not None:
                self._entry_ids[id(event.message)] = entry_id
                if isinstance(event.message, UserMessage) and self._checkpoints is not None:
                    # 把这一回合与发起它的用户消息绑起来：``/rewind`` 要按"树上的一句话"
                    # 找到那一刻的工作区快照，光有时间戳对不准同一毫秒里的两次事件。
                    await self._checkpoints.bind_message(entry_id)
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
            # 扩展先看：它们属于这次 run。
            if self._extensions is not None:
                await self._extensions.emit(event)
            await self._dispatch(
                AgentEndWithRetryEvent(
                    messages=list(event.messages),
                    will_retry=self._will_retry_after_agent_end(event),
                )
            )
        else:
            await self._dispatch(event)
        if plan_tool_end is not None:
            await self._maybe_notify_plan(plan_tool_end)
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

    async def _maybe_notify_plan(self, event: ToolExecutionEndEvent) -> None:
        """``update_plan`` 成功且内容真的变了时，发一条 ``plan_update``。

        事件在 ``tool_execution_end`` **之后**发出：订阅者先看到"工具执行完了"，
        再看到"计划变成了什么"，两次渲染不会把同一次变化画成两份。版本号去重让
        "模型每个回合都重复同一份表"退化成一次事件；版本号在构造时取当前值，
        ``/resume`` 恢复出的旧计划因此不再发一次"新计划"。
        """
        plan = self._plan
        if plan is None or event.tool_name != "update_plan" or event.is_error:
            return
        state = plan.state
        if state.revision == self._plan_notified_revision:
            return
        self._plan_notified_revision = state.revision
        await self._dispatch(PlanUpdateEvent(state=state))

    async def _dispatch(self, event: SessionEvent) -> None:
        # 观测先记：它是只读的，排在 UI 之前不会让界面看到"记了日志"这件事，
        # 同时保证订阅者抛错时事件已经进了 span 树与用量账本。
        if self._observability is not None:
            self._observability.on_event(event)
        for listener in list(self._listeners):
            result = listener(event)
            if inspect.isawaitable(result):
                await result
        self._maybe_schedule_memory_automation(event)

    # ------------------------------------------------- 重试与溢出恢复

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

        优先级：取消 > 自动重试 > 溢出恢复 > 队列消息。前两级优先，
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

        if await self._check_overflow_or_compaction(message):
            return not self._abort_requested

        if await self._remind_unverified_completion(message):
            return not self._abort_requested

        # agent_end 订阅者可能刚排了新消息。
        return not self._abort_requested and self._agent.has_queued_messages()

    # ------------------------------------------- 完成证据与验证提醒

    async def _remind_unverified_completion(self, message: AssistantMessage) -> bool:
        """改了文件却没跑验证时，追问模型一次，返回是否排进了消息。

        追问排在**压缩之后**：上下文刚被压缩过就再塞一条长提醒，等于把压缩省下来的
        空间又填回去。排在重试之后则是因为失败重试有自己的收尾，不该被提醒打断。

        只追问一次（``reminder_sent``），且只在模型真的给出了回答时追问：run 以
        ``error``/``aborted``/``length`` 收尾时，缺的是成功的回合本身，不缺验证。
        """
        if not self._should_remind_verification(message):
            return False
        self._evidence.reminder_sent = True
        await self.follow_up(self._verification_reminder_text())
        return True

    def _should_remind_verification(self, message: AssistantMessage) -> bool:
        if self._abort_requested or self._evidence.reminder_sent:
            return False
        if message.stop_reason not in ("stop", "toolUse"):
            return False
        if not self._evidence.needs_verification:
            return False
        # 没有 bash 就无从验证：追问只会让模型编一条命令，或者直接说"我做不到"。
        return any(tool.name == "bash" for tool in self._agent.state.tools)

    def _verification_reminder_text(self) -> str:
        """追问正文。写成用户口吻，因为它就是以用户消息的形式进转录的。

        明确给出三条出路（跑验证、改口说未验证、解释为什么不需要），否则模型容易
        把"提醒"读成"再试一次"，然后在没有新信息的情况下重复上一轮。
        """
        modified = self._evidence.modified_paths
        listed = ", ".join(modified[:5]) + ("…" if len(modified) > 5 else "")
        return (
            f"[braid] You changed {len(modified)} file(s) in this run ({listed}) but ran no "
            "verification command. Before answering, do one of these: run the project's "
            "check (for example `uv run pytest -q`, `npm test`, `make verify`), or state "
            "explicitly that the change is unverified and why you could not check it. "
            "Do not claim tests passed without running them."
        )

    async def _dispatch_completion_evidence(self) -> None:
        """结算本次 run 的完成证据。没改文件就什么都不发——那是最常见的情形。"""
        if not self._evidence.modified_paths:
            self._completion_evidence = None
            return
        event = CompletionEvidenceEvent(
            modified_paths=list(self._evidence.modified_paths),
            verification_commands=list(self._evidence.verification_commands),
            reminder_sent=self._evidence.reminder_sent,
            unverified=self._evidence.needs_verification,
        )
        self._completion_evidence = event
        await self._dispatch(event)

    async def _dispatch_context_warning(self, status: ContextStatus) -> None:
        """上下文接近触发线时发一次提示。

        状态边沿触发：连续两次 run 都接近时只在第一次发；压缩之后剩余空间恢复，
        ``_context_warned`` 复位，再接近时还能再发一次。它不修改压缩设置，也不
        触发压缩本身，只让 REPL、JSON 与 RPC 的订阅者看见同一个事实。
        """
        if (
            status.near_limit
            and not self._context_warned
            and status.threshold is not None
            and status.remaining_tokens is not None
        ):
            await self._dispatch(
                ContextWarningEvent(
                    context_window=status.context_window,
                    tokens=status.tokens,
                    threshold=status.threshold,
                    remaining_tokens=status.remaining_tokens,
                    remaining_percent=status.remaining_tokens / status.threshold * 100.0,
                )
            )
        self._context_warned = status.near_limit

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

    def _is_output_truncation(self, message: AssistantMessage, message_model: Model) -> bool:
        """这条 ``length`` 停是否属于"本可以更长"的截断。

        调用方显式给了输出预算（``--max-tokens``）时不算：停在那个数字上正是它要的
        结果，压缩改不了调用方定下的上限，重试只会再截一次。没有显式预算时按模型
        目录值判断——低于目录上限却停在 ``length``，说明截断来自端点或上下文挤压，
        值得一次有界的压缩续跑。
        """
        if self._agent.stream_options.max_tokens is not None:
            return False
        return is_recoverable_length(message, message_model.max_tokens)

    # ------------------------------------------------------- 压缩与溢出

    async def _check_overflow_or_compaction(self, message: AssistantMessage) -> bool:
        """run 结束后的溢出/阈值路由。

        显式钩子优先；未提供钩子且启用了压缩时，走内建的
        ``_check_compaction``：溢出识别 →
        一次压缩恢复预算 → 阈值兜底，全部落在同一个函数里。
        """
        if self._overflow_recovery is not None:
            return await self._check_overflow_recovery(message)
        if self._compaction_settings is not None:
            return await self._check_compaction(message)
        return False

    def _find_last_assistant_message(self) -> AssistantMessage | None:
        """转录里最后一条助手消息。发送前的阈值检查从它出发。"""
        for message in reversed(self._agent.state.messages):
            if isinstance(message, AssistantMessage):
                return message
        return None

    def _latest_compaction_entry(self) -> CompactionEntry | None:
        """当前分支上最近一次压缩条目。"""
        latest: CompactionEntry | None = None
        for entry in self._session.get_branch():
            if isinstance(entry, CompactionEntry):
                latest = entry
        return latest

    def _summarization_callbacks(self, reason: CompactionReason) -> RetryCallbacks:
        """摘要重试的三段回调 → 会话事件。``reason`` 在事件里跟着走，
        订阅方才知道这次重试属于哪次压缩。"""

        async def on_scheduled(
            attempt: int, max_attempts: int, delay_ms: int, error_message: str
        ) -> None:
            await self._dispatch(
                SummarizationRetryScheduledEvent(
                    attempt=attempt,
                    max_attempts=max_attempts,
                    delay_ms=delay_ms,
                    error_message=error_message,
                )
            )

        async def on_attempt_start() -> None:
            await self._dispatch(
                SummarizationRetryAttemptStartEvent(source="compaction", reason=reason)
            )

        async def on_finished(success: bool, attempt: int, final_error: str | None) -> None:
            del success, attempt, final_error  # 细节留在日志里。
            logger.debug("摘要重试结束: reason=%s", reason)
            await self._dispatch(SummarizationRetryFinishedEvent())

        return RetryCallbacks(
            on_retry_scheduled=on_scheduled,
            on_retry_attempt_start=on_attempt_start,
            on_retry_finished=on_finished,
        )

    async def _check_compaction(
        self, message: AssistantMessage, skip_aborted_check: bool = True
    ) -> bool:
        """一次 run 结束后的压缩检查。

        三个自动触发情形按顺序判断：

        1. **溢出 + 可续跑**：省略失败尝试 → 压缩 → 重试一次（预算由
           ``_overflow_recovery_attempted`` 把守）；
        2. **溢出 + 已完成**：只压缩，不续跑（``continue_`` 无法从一条说完的
           助手消息续起）；
        3. **阈值**：usage 或估算越过 ``window - reserve`` → 压缩，不续跑。

        返回是否要 ``continue_()``。只有情形 1 会返回 ``True``。
        """
        settings = self._compaction_settings
        if settings is None or not settings.enabled:
            return False
        if skip_aborted_check and message.stop_reason == "aborted":
            return False

        # 产生这条消息的模型决定窗口：换了更大窗口的模型之后，旧模型报的
        # 溢出不该触发新模型的压缩。
        message_model = self._model_for_message(message)
        same_model = message_model is not None
        context_window = (message_model or self.model).context_window or 0
        if self._predates_latest_compaction(message):
            # 压缩前的旧 usage 反映的是旧（更大）上下文，不能拿它再触发一次。
            return False

        projection = self._session.build_projection()
        branch = self._session.get_branch()
        entry_id = self._entry_id_for(message)
        assistant_is_projected = entry_id is None or any(
            item.source_entry.id == entry_id and any(m.role == "assistant" for m in item.messages)
            for item in projection.entries
        )
        assistant_index = -1
        if entry_id is not None:
            assistant_index = next(
                (i for i, entry in enumerate(branch) if entry.id == entry_id), -1
            )
        entries_after = branch[assistant_index + 1 :] if assistant_index >= 0 else []
        has_post_assistant_edit = any(
            isinstance(entry, ContextEditEntry) for entry in entries_after
        )
        latest_edit_for_assistant = next(
            (
                entry
                for entry in reversed(entries_after)
                if isinstance(entry, ContextEditEntry) and entry.target_id == entry_id
            ),
            None,
        )
        # 显式溢出错误可以被恢复保留：没有编辑
        # 或最后一条编辑是"替换"时都算保留；被压缩吞掉或被"省略型"编辑盖住
        # 则说明它描述的输入已不在投影里。
        retained_for_explicit_recovery = entry_id is None or (
            not any(isinstance(entry, CompactionEntry) for entry in entries_after)
            and (
                latest_edit_for_assistant is None
                or latest_edit_for_assistant.replacement is not None
            )
        )
        usage_matches_projection = assistant_is_projected and not has_post_assistant_edit

        explicit_overflow = message.stop_reason == "error" and is_context_overflow(message)
        context_overflow = same_model and (
            (explicit_overflow and retained_for_explicit_recovery)
            or (usage_matches_projection and is_context_overflow(message, context_window))
        )
        recoverable_length = (
            message_model is not None
            and assistant_is_projected
            and self._is_output_truncation(message, message_model)
        )

        if context_overflow or recoverable_length:
            will_retry = message.stop_reason != "stop"
            if not will_retry:
                # 情形 2：响应已完成，压缩只为下一次请求服务。
                return await self._run_auto_compaction("overflow", False)
            if self._overflow_recovery_attempted:
                # 一次压缩没能救回来：报出终态，保留原始错误。
                error_message = (
                    "Context overflow recovery failed after one compact-and-retry attempt. "
                    "Try reducing context or switching to a larger-context model."
                    if context_overflow
                    else "Truncated response recovery failed after one compact-and-retry attempt."
                )
                await self._dispatch(
                    CompactionEndEvent(
                        reason="overflow",
                        result=None,
                        aborted=False,
                        will_retry=False,
                        error_message=error_message,
                    )
                )
                return False
            self._overflow_recovery_attempted = True
            self._omit_recovery_attempt(message)
            retried = await self._run_auto_compaction("overflow", will_retry)
            if retried:
                self._failed_response = message
            return retried

        # 情形 3：阈值，永不续跑。
        # 错误消息与全零 usage 不可信，退回估算；估算的 usage 来源若比最近一次
        # 压缩还旧（保留区里的历史消息），同样不触发。
        has_context_edits = any(
            isinstance(item.source_entry, ContextEditEntry) for item in projection.entries
        )
        direct_tokens = calculate_context_tokens(message.usage)
        if has_context_edits:
            context_tokens = estimate_projected_context_tokens(projection, branch).tokens
        elif message.stop_reason == "error" or direct_tokens == 0:
            estimate = estimate_context_tokens(list(self._agent.state.messages))
            if estimate.last_usage_index is not None:
                usage_message = self._agent.state.messages[estimate.last_usage_index]
                latest = self._latest_compaction_entry()
                if (
                    latest is not None
                    and isinstance(usage_message, AssistantMessage)
                    and usage_message.timestamp <= ms_from_iso(latest.timestamp)
                ):
                    return False
            context_tokens = estimate.tokens
        else:
            context_tokens = direct_tokens
        if should_compact(context_tokens, context_window, settings):
            return await self._run_auto_compaction("threshold", False)
        return False

    async def _run_auto_compaction(self, reason: CompactionReason, will_retry: bool) -> bool:
        """执行一次自动压缩：准备 → 摘要 → 落盘 → 重建投影 → 发事件。

        返回是否要 ``continue_()``：``will_retry=True`` 的溢出恢复路径返回真；
        其余情形只在"压缩期间排进了新消息"时继续一次，把队列送达。
        任何失败（含取消）都不写条目，会话保持原样。
        """
        settings = self._compaction_settings
        if settings is None:
            return False
        preparation = prepare_compaction(self._session.get_branch(), settings)
        if preparation is None:
            return False

        token = CancelToken()
        self._compaction_token = token
        started = False
        try:
            await self._dispatch(CompactionStartEvent(reason=reason))
            started = True
            # 扩展先发言：取消或自带摘要都跳过模型调用（与手动压缩同一套顺序）。
            from_extension = False
            result = await self._request_extension_compaction(preparation, None, reason, will_retry)
            if result is not None:
                from_extension = True
            else:
                result = await generate_compaction(
                    preparation,
                    self.model,
                    stream_fn=self._agent.stream_fn,
                    signal=token,
                    thinking_level=self._agent.state.thinking_level,
                    retry=self._retry_policy,
                    callbacks=self._summarization_callbacks(reason),
                    clock=self._clock,
                    sleep_fn=self._retry_sleep,
                )
            if token.cancelled:
                raise SummarizationError("Compaction cancelled")
            self._persist_compaction(result, from_extension=from_extension)
            await self._dispatch(
                CompactionEndEvent(
                    reason=reason, result=result, aborted=False, will_retry=will_retry
                )
            )
            if will_retry:
                return True
            # 压缩完成时可能已有 steering/follow-up 在等：继续一次把队列送达。
            return self._agent.has_queued_messages()
        except Exception as exc:
            aborted = token.cancelled or isinstance(exc, CompactionCancelledByExtension)
            if started:
                prefix = (
                    "Context overflow recovery failed"
                    if reason == "overflow"
                    else "Auto-compaction failed"
                )
                await self._dispatch(
                    CompactionEndEvent(
                        reason=reason,
                        result=None,
                        aborted=aborted,
                        will_retry=False,
                        error_message=None if aborted else f"{prefix}: {exc}",
                    )
                )
            return False
        finally:
            if self._compaction_token is token:
                self._compaction_token = None

    def _persist_compaction(
        self, result: CompactionResult, *, from_extension: bool = False
    ) -> None:
        """把压缩结果写成条目并重建转录投影。摘要成功之后才允许失败——
        这里的任何异常都属于"磁盘/格式坏了"这一类，向上传播是正确行为。"""
        self._session.append_compaction(
            summary=result.summary,
            tokens_before=result.tokens_before,
            first_kept_entry_id=result.first_kept_entry_id,
            usage=result.usage,
            details=result.details,
            # 扩展提供的摘要在会话文件里留痕：恢复时能看出它不是模型生成的。
            from_hook=from_extension,
        )
        self._refresh_finalized_context()
        projection = self._session.build_projection()
        result.estimated_tokens_after = sum(
            estimate_tokens(message) for message in projection.messages
        )
        if result.usage is not None:
            # 摘要是一次真实的模型调用：计入会话总账。
            self._recorder.usage.add(result.usage)

    def _install_request_projection(self) -> None:
        """把"请求上下文 = 会话投影"装进 Agent（包装调用方已有的变换）。

        装上之后，**每次请求**的上下文都从会话树重建：压缩、省略、分支
        的结果即时生效，长 run 中途的多次请求之间也不会漂移。调用方传入的
        ``transform_context`` 收到的是投影，其产出仍作为最终请求上下文——
        包装而不是替换。
        """
        previous = self._agent.transform_context

        async def transform(
            messages: list[AgentMessage], signal: CancelToken | None
        ) -> list[AgentMessage]:
            del messages  # 循环的快照不再可信：投影是唯一事实来源。
            canonical = await self._canonical_request_messages()
            if previous is not None:
                result = previous(canonical, signal)
                if inspect.isawaitable(result):
                    result = await result
                return result
            return canonical

        self._agent.transform_context = transform

    async def _canonical_request_messages(self) -> list[AgentMessage]:
        """当前请求应看到的消息：会话投影，必要时先清理工具结果再压缩。"""
        assert self._compaction_settings is not None
        projection = self._session.build_projection()
        model = self.model
        if model.context_window > 0:
            tokens = estimate_projected_context_tokens(
                projection, self._session.get_branch()
            ).tokens
            # 清理由轻到重的顺序：先按条替换（不动对话），仍然超标才摘要整段。
            if await self._clean_tool_results(projection, tokens, model.context_window):
                projection = self._session.build_projection()
                tokens = estimate_projected_context_tokens(
                    projection, self._session.get_branch()
                ).tokens
            if should_compact(tokens, model.context_window, self._compaction_settings):
                await self._run_auto_compaction("threshold", False)
                projection = self._session.build_projection()
        return _as_agent_messages(projection.messages)

    async def _clean_tool_results(
        self, projection: SessionProjection, tokens: int, context_window: int
    ) -> bool:
        """把更早的大块工具结果换成一行摘要；返回是否写了条目。

        只在请求之前做：上下文体积只在请求时有代价，别处清理只是无谓的信息丢失。
        计划由 :func:`~braid_coding_agent.compaction.tool_results.plan_tool_result_cleanup`
        给出，这里只落成 ``context_edit`` 条目并发事件——原始条目一个都不动，
        会话文件因此仍能还原清理之前的完整记录。
        """
        settings = self._compaction_settings
        if settings is None or not settings.enabled:
            return False
        plan = plan_tool_result_cleanup(
            projection,
            self._session.get_branch(),
            tokens=tokens,
            context_window=context_window,
            settings=settings.tool_results,
        )
        if not plan.targets:
            return False
        for target in plan.targets:
            self._session.append_context_edit(
                target.entry_id, ContextReplacement(content=target.replacement)
            )
        await self._dispatch(
            ToolResultCleanupEvent(
                cleared=len(plan.targets),
                chars_before=plan.chars_before,
                chars_after=plan.chars_after,
                tokens=tokens,
                context_window=context_window,
            )
        )
        return True

    # --------------------------------------------------------- 规划模式

    def _apply_plan_section(self) -> None:
        """把规划模式的提示词段落按当前状态重算一次。

        每次都从用户给的原文（``self._user_append``）重算，而不是在上一版上追加：
        进入、修改、批准、退出都走同一条路径，不会因为顺序不同留下残留。
        提示词分节是转录里可重放的数据，变化在下一次 ``patch_for`` 时变成一条补丁；
        压缩之后重新算一次就回到正确内容，不依赖任何一条消息活下来。
        """
        section = self._plan_mode.prompt_section() if self._plan_mode is not None else ""
        combined = "\n\n".join(part for part in (self._user_append.strip(), section) if part)
        if self._base_prompt.append_system_prompt == combined:
            return
        self._base_prompt = replace(self._base_prompt, append_system_prompt=combined)
        self._prompt = replace(self._prompt, append_system_prompt=combined)

    async def _on_plan_mode_change(self, state: PlanModeState, reason: PlanModeReason) -> None:
        """规划模式变化 → 会话事件。界面据此重画模式指示与计划正文。"""
        await self._dispatch(PlanModeEvent(state=state, reason=reason))

    # --------------------------------------------------------- 扩展

    def _refresh_tools(self) -> None:
        """把扩展注册的工具与当前的规划工具并进可执行集合。

        只在 ``prompt()`` 开始时调用，不在事件里调用：工具集变化必须发生在**两次请求
        之间**。若在执行途中改，本回合已发出的调用可能指向一个刚被卸载的工具，
        而模型手里的声明还是旧的。

        工具声明差异不在这里发消息——:func:`braid_agent.loop.declare_tool_changes` 会在
        下一次请求前按"可执行 vs 已声明"自己算，两处都算会得到两条互相覆盖的补丁。
        """
        tools = self._effective_tools()
        if list(self._prompt.tools) == tools and list(self._agent.state.tools) == tools:
            return
        # 用 ``replace`` 造新对象而不是改 ``_base_prompt``：那份对象是调用方传进来的，
        # 会话不应该在别人的对象上留下自己的工具集。
        self._prompt = replace(self._base_prompt, tools=tools)
        self._agent.state.tools = tools

    def _effective_tools(self) -> list[AgentTool]:
        """可以执行的工具：内置的全留，扩展的追加在后面（同名以内置为准）。

        ``submit_plan`` 只在规划模式生效期间可执行：它是规划模式的协议，不是用户可以
        从 ``--tools`` 里挑选的能力，所以不占白名单里的位置。
        """
        tools = list(self._base_prompt.tools)
        mode = self._plan_mode
        if mode is not None and mode.tool is not None and mode.active:
            tools.append(mode.tool)
        if self._extensions is not None:
            known = {tool.name for tool in tools}
            tools.extend(tool for tool in self._extensions.tools() if tool.name not in known)
        return tools

    def _install_tool_hooks(self) -> None:
        """把工具钩子接到权限引擎、检查点与扩展运行时上。

        直接**替换** ``Agent`` 上的钩子：会话是这两个钩子的所有者。构造 ``Agent``
        时传进来的钩子会被覆盖——想让两段逻辑共存，把它写成扩展。

        顺序是权限先判、检查点再记、``before_tool_call`` 扩展最后看：被拒绝的调用
        不该产生任何快照，也不该触发"记录每次工具调用"的扩展。检查点排在扩展之前，
        是因为扩展可能在钩子里改写参数——检查点记的是**即将被执行**的那份参数。
        """
        extensions = self._extensions
        engine = self._permission_engine
        checkpoints = self._checkpoints

        async def before(
            context: BeforeToolCallContext, signal: CancelToken | None
        ) -> BeforeToolCallResult | None:
            if engine is not None:
                decision = await engine.authorize(
                    context.tool_call.name,
                    context.tool_call.id,
                    context.args,
                    signal,
                )
                if self._observability is not None:
                    request = build_permission_request(
                        context.tool_call.name,
                        context.tool_call.id,
                        context.args,
                        str(self._prompt.cwd),
                    )
                    self._observability.record_permission(decision, request)
                if decision.action == "deny":
                    return BeforeToolCallResult(block=True, reason=decision.reason)
            if checkpoints is not None:
                # 快照失败会抛出去，循环把它折成 is_error 结果：一次改不动的编辑，
                # 好过一次撤不回的编辑。
                await checkpoints.before_tool(
                    context.tool_call.id, context.tool_call.name, context.args, signal
                )
            if extensions is not None:
                return await extensions.emit_before_tool_call(context)
            return None

        self._agent.before_tool_call = before

        if extensions is None and checkpoints is None:
            return
        runner = extensions

        async def after(
            context: AfterToolCallContext, signal: CancelToken | None
        ) -> AfterToolCallResult | None:
            """收尾：先让检查点记账，再交给扩展改写结果。"""
            if checkpoints is not None:
                await checkpoints.after_tool(
                    context.tool_call.id, context.tool_call.name, context.args, signal
                )
            if runner is None:
                return None
            return await runner.emit_after_tool_call(context)

        self._agent.after_tool_call = after

    def _install_extension_context(self) -> None:
        """把 ``context`` 钩子接到请求前变换上（**包装**调用方已有的变换）。

        包装而不是替换：压缩已经把 ``transform_context`` 换成了"从会话投影
        重建"，扩展看到的是投影之后的对话——这正是模型即将看到的那份。
        """
        extensions = self._extensions
        assert extensions is not None
        previous = self._agent.transform_context

        async def transform(
            messages: list[AgentMessage], signal: CancelToken | None
        ) -> list[AgentMessage]:
            if previous is None:
                current: list[AgentMessage] = messages
            else:
                result = previous(messages, signal)
                current = await result if inspect.isawaitable(result) else result
            return await extensions.emit_context(current)

        self._agent.transform_context = transform

    def _refresh_project_context(self) -> None:
        """规则文件变了就把新快照装进两份 builder，让分节差分算出补丁。

        先刷工具再刷上下文：``_refresh_tools`` 会用 ``replace(_base_prompt, tools=...)``
        重建 ``_prompt``，只改其中一份会在下一次工具变化时被覆盖回旧规则。
        """
        context = self._project_context
        if context is None or not context.refresh():
            return
        files = context.files
        self._base_prompt = replace(self._base_prompt, context_files=files)
        self._prompt = replace(self._prompt, context_files=files)

    def _refresh_skills(self) -> None:
        """技能文件变了就刷新清单，让分节差分写出 ``skills`` 补丁。

        正文不进提示词：这里只把 ``disable_model_invocation`` 之外的清单项交给
        ``PromptBuilder``，模型要读正文得另走 ``skill`` 工具。
        """
        loader = self._skills_loader
        if loader is None or not loader.refresh():
            return
        skills = loader.prompt_skills()
        self._base_prompt = replace(self._base_prompt, skills=skills)
        self._prompt = replace(self._prompt, skills=skills)

    async def _refresh_memory(self, text: str) -> None:
        """按本次输入重算记忆分节；没有匹配条目时把该分节删掉。"""
        context = self._memory
        if context is None:
            return
        injection = await context.render_async(text)
        self._memory_injection = injection
        sections = dict(self._base_prompt.extra_sections)
        if injection.section:
            sections["memory"] = injection.section
        else:
            sections.pop("memory", None)
        if sections == self._base_prompt.extra_sections:
            return
        self._base_prompt = replace(self._base_prompt, extra_sections=sections)
        self._prompt = replace(self._prompt, extra_sections=sections)

    async def _prepare_prompts(
        self,
        text: str,
        images: Sequence[ImageContent] | None,
        *,
        leading: Sequence[AgentMessage] = (),
    ) -> list[AgentMessage]:
        """一次 run 的待发消息：刷新工具 → 提示词补丁 → 扩展消息 → 前置消息 → 用户消息。

        顺序是契约：补丁必须先于用户消息（模型要先知道新规则），扩展追加的消息排在
        用户消息之前（它们是"这次 run 的背景"，不是"用户说的话"）。技能正文属于这次
        调用的指令，排在扩展消息之后、用户参数之前。
        """
        self._refresh_tools()
        self._refresh_project_context()
        self._refresh_skills()
        await self._refresh_memory(text)
        sections: Mapping[str, str] | None = None
        extra: Sequence[AgentMessage] = ()
        if self._extensions is not None and self._extensions.has_handlers("before_agent_start"):
            current = self._prompt.sections()
            result = await self._extensions.emit_before_agent_start(
                BeforeAgentStartEvent(
                    prompt=text,
                    system_prompt=render_prompt_sections(current),
                    sections=current,
                )
            )
            sections = result.sections
            extra = result.messages
        prompts: list[AgentMessage] = []
        patch = self._prompt.patch_for(self._agent.state.messages, sections)
        if patch is not None:
            prompts.append(patch)
        prompts.extend(extra)
        prompts.extend(leading)
        if text.strip() or images:
            prompts.append(self._user_message(text, images))
        return prompts

    async def _on_extension_error(self, error: ExtensionError) -> None:
        """扩展失败 → 会话事件。主流程继续，订阅方自行决定怎么呈现。"""
        await self._dispatch(
            ExtensionErrorEvent(extension=error.extension, event=error.event, error=error.error)
        )

    async def _request_extension_compaction(
        self,
        preparation: CompactionPreparation,
        custom_instructions: str | None,
        reason: CompactionReason,
        will_retry: bool,
    ) -> CompactionResult | None:
        """问一次扩展要不要接管这次压缩。

        返回 ``None`` 表示"照常摘要"，返回结果表示"用我给的摘要"，抛
        :class:`CompactionCancelledByExtension` 表示"这次不压了"。
        """
        extensions = self._extensions
        if extensions is None or not extensions.has_handlers("session_before_compact"):
            return None
        result = await extensions.emit_session_before_compact(
            SessionBeforeCompactEvent(
                preparation=preparation,
                branch_entries=self._session.get_branch(),
                custom_instructions=custom_instructions,
                reason=reason,
                will_retry=will_retry,
            )
        )
        if result is None:
            return None
        if result.cancel:
            raise CompactionCancelledByExtension("Compaction cancelled by extension")
        return result.compaction

    # ------------------------------------------------- 溢出恢复钩子路径

    async def _check_overflow_recovery(self, message: AssistantMessage) -> bool:
        """溢出恢复：识别溢出 → 调一次恢复钩子 → 成功且可续跑时安排重试。

        这是**扩展覆盖路径**：显式传入的钩子优先于内建压缩。
        恢复只尝试一次：``_overflow_recovery_attempted`` 在成功响应或新用户
        输入时复位。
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
        truncated = self._is_output_truncation(message, message_model)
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
        """消息是否比当前分支上最近一次压缩更早。会话时间戳是 ISO 字符串。"""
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


def _as_effort(value: str) -> EffortSelection:
    """会话文件里的思考强度选择；不认识的值就地失败。"""
    selection = _EFFORT_BY_NAME.get(value)
    if selection is None:
        raise ValueError(f"未知的思考强度：{value}")
    return selection


def _as_agent_messages(messages: Sequence[ProjectedMessage]) -> list[AgentMessage]:
    """投影消息 → 转录消息。

    ``branchSummary`` / ``compactionSummary`` 两种消息的 ``role`` 是 ``ClassVar``，
    结构上不满足 ``CustomAgentMessage`` 对可变属性的要求（原因见
    :mod:`braid_agent.types` 的注解）。循环只读 ``role``，``convert_to_llm`` 按具体类型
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
    "CompactionCancelledByExtension",
    "CompactionEndEvent",
    "CompactionReason",
    "CompactionStartEvent",
    "ContextWarningEvent",
    "ExtensionErrorEvent",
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
    "SummarizationRetryAttemptStartEvent",
    "SummarizationRetryFinishedEvent",
    "SummarizationRetryScheduledEvent",
    "ThinkingLevelChangedEvent",
]
