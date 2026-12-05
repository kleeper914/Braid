"""规划模式：会话级的只读工作方式，以及它产出的实施计划。

## 与 ``plan`` 限制、``update_plan`` 的分工

三样东西名字里都有 plan，管的是不同的事：

- **规划模式**（本模块）决定"这一段会话怎么工作"：只读探索、产出计划、等用户批准。
  它持有状态、写会话树、控制只读限制，是 ``/plan`` 背后的对象。
- **``plan`` 限制**（``permissions/model.py``）是工具层的硬边界：拒绝写入，只放行
  计划文件。规划模式进入时切换限制，退出时恢复进入前的限制。
- **``update_plan``** 记录执行阶段的步骤表与进度，与规划模式无关：批准之后照样用。

## 状态为什么写在会话树上

规划模式必须活过压缩、``/resume`` 与进程重启：用户批准之前，模型不能因为上下文被
摘要过一次就以为自己在正常模式。``custom`` 条目是现成的持久层（与 ``plan`` 条目同一
机制），投影对它返回零条消息，所以它只影响"会话是什么模式"，不占模型上下文。

## 谁有权批准

只有交互方给出的答案能改变状态：REPL / TUI 在回合结束时用 ``question`` 通道问一次
三选一，用户选"批准并开始执行"才调用 :meth:`PlanMode.approve`；RPC 与 HTTP 通过
``plan`` 命令的 ``approve`` 动作表达同一个意思。模型的文字输出、模型的自我判断、
以及"计划里写了批准"都不构成批准。权限模式的恢复也不等于授权：批准回到的是进入
规划模式之前的那个模式，原有规则一条都没有放宽。

审批为什么不在 ``submit_plan`` 工具里等答案：批准会切权限模式，而系统提示词里的规划
段落按回合计算。在一次 run 中间换模式，后面的请求会带着"当前只读"的提示词去调用已经
放开的权限。放在回合边界之后，提示词与权限在每一轮开始时看到的是同一个事实。
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from braid_agent.tools import AgentTool
from braid_ai.types import JsonValue
from braid_coding_agent.permissions.model import PermissionRestriction
from braid_coding_agent.session.entries import CustomEntry
from braid_coding_agent.session.manager import SessionManager

if TYPE_CHECKING:
    # 只为类型标注导入：运行期只调用引擎上的 ``settings`` 与 ``set_restriction``，
    # 不 import 具体类，避免 session 包与 permissions 包互相拖进对方的初始化。
    from braid_coding_agent.permissions.engine import PermissionEngine

logger = logging.getLogger(__name__)

__all__ = [
    "APPROVED_PLAN_HEADER",
    "PLAN_APPROVAL_OPTIONS",
    "PLAN_MODE_CUSTOM_TYPE",
    "PLAN_MODE_INSTRUCTION",
    "PlanMode",
    "PlanModeReason",
    "PlanModeState",
    "plan_command_intent",
    "plan_mode_from_data",
]

#: 会话条目里的类型标记，与 ``plan``（步骤表）分开命名空间。
PLAN_MODE_CUSTOM_TYPE = "plan_mode"

#: 审批选项的固定标签。三档含义必须稳定：工具按标签判定结论，改文案等于改协议。
PLAN_APPROVAL_APPROVE = "批准并开始执行"
PLAN_APPROVAL_REVISE = "继续修改计划"
PLAN_APPROVAL_EXIT = "退出规划模式"
PLAN_APPROVAL_OPTIONS: tuple[str, ...] = (
    PLAN_APPROVAL_APPROVE,
    PLAN_APPROVAL_REVISE,
    PLAN_APPROVAL_EXIT,
)

#: 状态变化的来源。界面据此决定提示什么，不靠字符串比较。
type PlanModeReason = Literal["entered", "submitted", "approved", "revised", "left"]

#: 进入规划模式时追加到系统提示词末尾的指引。硬约束由权限引擎执行，这段文字负责
#: 让模型理解意图与产出形状。
PLAN_MODE_INSTRUCTION = """当前处于规划模式（Plan Mode），只读。

在规划模式下，你的任务是读代码、理解需求、产出一份可执行的实施计划，不做任何修改。
写入类工具、修改性命令以及无法确认副作用的工具都会被权限层拒绝，换工具或重试都绕不过去。

按三个阶段工作：

1. 探索。用 read / grep / find / ls / lsp 读项目结构、关键实现与测试，可以运行只读命令
   （例如 git status、git diff、git log、ls）。能从代码里查到的事实自己查，不要问用户。
2. 澄清。只有当你无法从项目里得到答案、而答案会改变实现方案时，才用 question 工具提一个
   具体问题（2-4 个选项）。不要为了凑流程提问。
3. 出计划。把完整计划写成 Markdown，作为 submit_plan 的 plan 参数提交。计划必须包含：
   目标与预期行为、实现方案、涉及的模块与接口变化、实施步骤与依赖关系、边界条件与异常
   处理、测试与验收标准、重要假设与风险。步骤要具体到另一个 Agent 能照着做。

规则：

- 每次修改计划都重新调用 submit_plan 提交完整文本，不要在回答里贴一份计划就算提交。
- 提交之后停下来等用户决定，不要开始实施。
- 用户要求直接执行时，说明当前处于规划模式，并请对方先批准计划。
- 用户批准后模式会自动退出，批准结论与完整计划会出现在 submit_plan 的工具结果里。
- 用户没有批准之前，"计划已完成"不成立，也不允许出现任何文件改动。
"""

#: 已批准计划在系统提示词里的标题行。审批结论只出现在工具结果里，这条保证
#: 压缩、恢复之后执行阶段仍拿得到完整计划。
APPROVED_PLAN_HEADER = "用户已批准下列实施计划，按它执行；偏离计划之前先说明原因。"


@dataclass(slots=True, frozen=True)
class PlanModeState:
    """某个时刻的规划模式状态。

    ``revision`` 是计划文档提交过几版（0 表示还没有提交过）。``restore_mode`` 记着
    进入规划模式之前的只读限制：退出时恢复的就是它。
    """

    active: bool = False
    goal: str = ""
    plan: str = ""
    revision: int = 0
    approved: bool = False
    restore_mode: PermissionRestriction = "normal"
    updated_at: str | None = None

    @property
    def has_plan(self) -> bool:
        return bool(self.plan.strip())

    def to_wire(self) -> dict[str, JsonValue]:
        """→ wire。``hasPlan`` 冗余给出：客户端不必自己判空白。"""
        return {
            "active": self.active,
            "goal": self.goal,
            "plan": self.plan,
            "revision": self.revision,
            "approved": self.approved,
            "restoreMode": self.restore_mode,
            "updatedAt": self.updated_at,
        }


def plan_mode_from_data(data: JsonValue) -> PlanModeState:
    """``custom`` 条目的 ``data`` → 状态。形状不对抛 :class:`ValueError`。

    校验只做"能不能安全地当状态用"这一层：历史条目写坏时由调用方跳过它，
    不让一条历史数据把会话卡在无法启动的状态。
    """
    if not isinstance(data, dict):
        raise ValueError("规划模式条目必须是对象")
    active = data.get("active")
    approved = data.get("approved")
    revision = data.get("revision")
    restore = data.get("restoreMode", "normal")
    plan = data.get("plan", "")
    goal = data.get("goal", "")
    if not isinstance(active, bool) or not isinstance(approved, bool):
        raise ValueError("规划模式条目缺少 active/approved 布尔字段")
    if not isinstance(revision, int) or revision < 0:
        raise ValueError(f"非法的规划模式版本号: {revision!r}")
    if not isinstance(plan, str) or not isinstance(goal, str):
        raise ValueError("规划模式条目的 plan/goal 必须是字符串")
    if restore in ("accept-edits", "full", "plan"):
        restore = "normal"
    if restore not in ("normal", "read-only"):
        raise ValueError(f"非法的恢复只读限制: {restore!r}")
    return PlanModeState(
        active=active,
        goal=goal,
        plan=plan,
        revision=revision,
        approved=approved,
        restore_mode=restore,
    )


type PlanModeNotifier = Callable[[PlanModeState, PlanModeReason], Awaitable[None]]


def plan_command_intent(text: str) -> Literal["approve", "off"] | None:
    """审批提示里输入的斜杠命令 → 结论。

    审批提示读的是自由文本，用户在等待审批时敲 ``/plan approve`` 或 ``/plan off``
    是很自然的动作。把这两条命令认出来，比把它当成"修改意见"回给模型合理。
    """
    body = text.strip()
    if not body.startswith("/"):
        return None
    head, _, rest = body[1:].partition(" ")
    if head.lower() != "plan":
        return None
    action = rest.strip().lower()
    if action in ("approve", "ok"):
        return "approve"
    if action in ("off", "exit", "quit"):
        return "off"
    return None


class PlanMode:
    """一个会话的规划模式：状态、持久化、权限模式切换与界面通知。

    与 :class:`~braid_coding_agent.permissions.engine.PermissionEngine`、``PlanStore``
    同构：每个会话一份，``/clear`` 与 RPC ``new_session`` 换会话时一起换掉。

    构造即恢复：读当前分支上最后一条合法 ``plan_mode`` 条目，据此把权限引擎切到
    ``plan``（会话确实处于规划模式时）。没有权限引擎时无法保证只读，恢复出的
    "规划模式"会被就地取消并留一条 warning——只读承诺不能靠提示词兑现。
    """

    def __init__(
        self,
        *,
        session: SessionManager,
        engine: PermissionEngine | None = None,
    ) -> None:
        self._session = session
        self._engine = engine
        self._notify: PlanModeNotifier | None = None
        self._tool: AgentTool | None = None
        self._state = PlanModeState()
        self._load()
        self._restore_engine()

    # ---------------------------------------------------------------- 只读

    @property
    def state(self) -> PlanModeState:
        return self._state

    @property
    def tool(self) -> AgentTool | None:
        """``submit_plan`` 工具。装配层在构造完成后接进来；没接就没有提交入口。"""
        return self._tool

    @property
    def active(self) -> bool:
        return self._state.active

    def attach_tool(self, tool: AgentTool) -> None:
        self._tool = tool

    def bind_notify(self, notify: PlanModeNotifier) -> None:
        """绑定会话的事件分发。装配顺序上会话晚于本对象出现，所以是后绑定。"""
        self._notify = notify

    # -------------------------------------------------------------- 状态变化

    async def enter(self, goal: str = "") -> PlanModeState:
        """进入规划模式。已在规划模式时只更新目标。

        :raises RuntimeError: 本次运行没有权限引擎。没有它，规划模式的只读承诺只剩
            提示词，模型照样能改文件。
        """
        engine = self._require_engine()
        text = goal.strip()
        if self._state.active:
            if text and text != self._state.goal:
                self._state = replace(self._state, goal=text)
                self._persist()
                await self._emit("entered")
            return self._state
        restore = engine.settings.restriction
        engine.set_restriction("plan")
        self._state = PlanModeState(
            active=True,
            goal=text,
            restore_mode=restore,
            updated_at=self._state.updated_at,
        )
        self._persist()
        await self._emit("entered")
        return self._state

    async def submit(self, plan: str) -> PlanModeState:
        """记下一版完整计划，等待批准。

        :raises RuntimeError: 当前不在规划模式。批准之后工具还留在可执行集合里，
            这时再提交只会让人误以为又进入了规划。
        :raises ValueError: 计划文本为空。
        """
        text = plan.strip()
        if not self._state.active:
            raise RuntimeError("当前不在规划模式，不能提交计划")
        if not text:
            raise ValueError("计划内容不能为空")
        self._state = replace(
            self._state,
            plan=text,
            revision=self._state.revision + 1,
            approved=False,
        )
        self._persist()
        await self._emit("submitted")
        return self._state

    async def approve(self) -> PlanModeState:
        """用户批准：退出规划模式，恢复进入前的权限模式。

        先落盘再切模式：落盘失败时权限仍停在 ``plan``（安全的方向），不会出现
        "状态说已退出、引擎还只读"或反过来的半截状态。

        :raises RuntimeError: 没有可批准的计划。
        """
        if not self._state.has_plan:
            raise RuntimeError("还没有可批准的计划")
        engine = self._require_engine()
        self._state = replace(self._state, active=False, approved=True)
        self._persist()
        engine.set_restriction(self._state.restore_mode)
        await self._emit("approved")
        return self._state

    async def revise(self) -> PlanModeState:
        """用户要求继续修改：保持规划模式，只通知界面。"""
        await self._emit("revised")
        return self._state

    async def leave(self) -> PlanModeState:
        """退出规划模式。计划文档留在树上，``approved`` 归零。

        与 :meth:`approve` 同序：先落盘，再切回进入前的权限模式。
        """
        restore = self._state.restore_mode if self._state.active else None
        self._state = replace(self._state, active=False, approved=False)
        self._persist()
        if restore is not None and self._engine is not None:
            self._engine.set_restriction(restore)
        await self._emit("left")
        return self._state

    def reload(self) -> PlanModeState:
        """从当前分支重算状态（``/rewind`` 之后），并让权限引擎对齐。

        回退可能把"进入规划模式"那条条目整个丢掉，也可能把"批准"丢掉。两种情况都要
        让引擎跟着走：状态说退出、引擎还停在只读，模型会莫名其妙地被拒绝；状态说
        规划中、引擎已经放开，只读承诺就只剩提示词了。
        """
        was_active = self._state.active
        restore_mode = self._state.restore_mode
        self._load()
        if self._state.active:
            self._restore_engine()
        elif was_active:
            engine = self._engine
            if engine is not None and engine.settings.restriction == "plan":
                engine.set_restriction(restore_mode)
        return self._state

    def prompt_section(self) -> str:
        """当前要追加到系统提示词末尾的文本。空串表示不加。

        规划中给指引与当前草稿；已批准给完整计划。两者都由状态算出，所以压缩之后
        重新算一次就回到正确的样子，不依赖任何一条消息活下来。
        """
        state = self._state
        if state.active:
            parts = [PLAN_MODE_INSTRUCTION.rstrip()]
            if state.goal:
                parts.append(f"本次规划的目标：{state.goal}")
            if state.has_plan:
                parts.append(f"当前计划草稿（第 {state.revision} 版，尚未批准）：\n{state.plan}")
            return "\n\n".join(parts)
        if state.approved and state.has_plan:
            return (
                f"{APPROVED_PLAN_HEADER}\n\n"
                f'<approved_plan revision="{state.revision}">\n{state.plan}\n</approved_plan>'
            )
        return ""

    # ---------------------------------------------------------------- 内部

    def _require_engine(self) -> PermissionEngine:
        engine = self._engine
        if engine is None:
            raise RuntimeError(
                "规划模式需要权限引擎：本次运行没有装配 PermissionEngine，无法保证只读。"
            )
        return engine

    def _restore_engine(self) -> None:
        """构造时把权限引擎对齐到恢复出来的状态。"""
        if not self._state.active:
            return
        engine = self._engine
        if engine is None:
            logger.warning("会话处于规划模式但没有权限引擎，已就地退出规划模式")
            self._state = replace(self._state, active=False, approved=False)
            self._persist()
            return
        engine.set_restriction("plan")

    async def _emit(self, reason: PlanModeReason) -> None:
        notify = self._notify
        if notify is not None:
            await notify(self._state, reason)

    def _persist(self) -> None:
        payload: JsonValue = {
            "active": self._state.active,
            "goal": self._state.goal,
            "plan": self._state.plan,
            "revision": self._state.revision,
            "approved": self._state.approved,
            "restoreMode": self._state.restore_mode,
        }
        entry_id = self._session.append_custom(PLAN_MODE_CUSTOM_TYPE, payload)
        entry = self._session.get_entry(entry_id)
        if entry is not None:
            self._state = replace(self._state, updated_at=entry.timestamp)

    def _load(self) -> None:
        """从当前分支重算状态：最后一条合法条目胜出。"""
        state = PlanModeState()
        for entry in self._session.get_branch():
            if not isinstance(entry, CustomEntry) or entry.custom_type != PLAN_MODE_CUSTOM_TYPE:
                continue
            try:
                parsed = plan_mode_from_data(entry.data)
            except ValueError as exc:
                logger.warning("忽略无法解析的规划模式条目 %s：%s", entry.id, exc)
                continue
            state = replace(parsed, updated_at=entry.timestamp)
        self._state = state
