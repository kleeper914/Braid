"""计划：多步骤任务的步骤表，存成会话树上的 **custom 条目**。

## 为什么不进模型上下文

计划是**给人和给下一次会话**的东西，不是「模型必须逐字读到的上下文」。写进上下文会
带来两个后果：每改一次状态就多一条消息（一个五步任务至少五条），压缩时又要为它挑
切点。存成 ``custom`` 条目之后，投影对它返回零条消息（``session_entry_to_context_messages``），
它的可见面只有两处：``update_plan`` 的工具结果（模型看到的那份摘要）与
``PlanUpdateEvent``（界面看到的那份状态）。

## 为什么能活过压缩

``build_context_entries`` 会把压缩点之前的条目从**上下文**里摘掉，但
:meth:`SessionManager.get_branch` 走的是 ``parent_id`` 链，压缩条目照样挂在链上。
因此「上次计划是什么」不依赖上下文，只依赖树上最后一条 ``customType == "plan"``。
进程重启、``/resume``、压缩之后，``/plan`` 都能立刻答出同一份表。

## 为什么按"最新一条"而不是"合并所有条目"

计划是**覆盖式**的：每一步的当前状态只在最新那条里成立。合并历史条目需要一套
"哪条覆盖哪条"的规则，而这套规则除了让恢复逻辑变复杂之外没有收益——旧计划本来
就该被忘掉。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

from braid_ai.types import JsonValue
from braid_coding_agent.session.entries import CustomEntry
from braid_coding_agent.session.manager import SessionManager

logger = logging.getLogger(__name__)

__all__ = [
    "PLAN_CUSTOM_TYPE",
    "PLAN_STEP_STATUSES",
    "PlanState",
    "PlanStep",
    "PlanStepStatus",
    "PlanStore",
    "plan_from_data",
    "plan_to_wire",
]

#: 会话条目里的类型标记。扩展也写 ``custom`` 条目，靠它区分命名空间。
PLAN_CUSTOM_TYPE = "plan"

type PlanStepStatus = Literal["pending", "in_progress", "completed"]

#: 三档状态。顺序即界面上"没做 → 在做 → 做完"的阅读顺序。
PLAN_STEP_STATUSES: tuple[PlanStepStatus, ...] = ("pending", "in_progress", "completed")

_MARKERS: dict[PlanStepStatus, str] = {
    "pending": "[ ]",
    "in_progress": "[>]",
    "completed": "[x]",
}


@dataclass(slots=True, frozen=True)
class PlanStep:
    """一步：一句可执行的描述 + 当前状态。"""

    step: str
    status: PlanStepStatus

    def to_wire(self) -> dict[str, JsonValue]:
        return {"step": self.step, "status": self.status}


@dataclass(slots=True, frozen=True)
class PlanState:
    """某个时刻的完整计划。

    ``revision`` 是树上第几条计划条目（从 1 开始，0 表示从来没有过计划）。它有两个
    用途：界面判断"这次更新和上次是不是同一版"，以及``/plan`` 能说出"改过几次"。
    """

    steps: tuple[PlanStep, ...] = ()
    revision: int = 0
    updated_at: str | None = None

    @property
    def total(self) -> int:
        return len(self.steps)

    @property
    def completed(self) -> int:
        return sum(1 for step in self.steps if step.status == "completed")

    @property
    def current(self) -> PlanStep | None:
        """第一个 ``in_progress`` 的步骤。多个并行步骤时取最靠前的那个。"""
        return next((step for step in self.steps if step.status == "in_progress"), None)

    @property
    def is_empty(self) -> bool:
        return not self.steps

    def progress_text(self) -> str:
        """一行进度，给状态栏用。空计划说"无计划"，不显示 ``0/0``。"""
        if self.is_empty:
            return "无计划"
        current = self.current
        if current is not None:
            return f"{self.completed}/{self.total} · 正在做：{current.step}"
        return f"{self.completed}/{self.total} 完成"

    def lines(self) -> list[str]:
        """逐行渲染：``[x] 1. 读认证模块``。序号从 1 开始，与模型给的顺序一致。"""
        return [
            f"{_MARKERS[step.status]} {index}. {step.step}"
            for index, step in enumerate(self.steps, start=1)
        ]


def plan_to_wire(state: PlanState) -> dict[str, JsonValue]:
    """计划 → wire。``completed``/``total`` 冗余给出：客户端不必自己数。"""
    return {
        "steps": [step.to_wire() for step in state.steps],
        "revision": state.revision,
        "total": state.total,
        "completed": state.completed,
        "updatedAt": state.updated_at,
    }


def plan_from_data(data: JsonValue, *, revision: int) -> PlanState:
    """``custom`` 条目的 ``data`` → 计划状态。形状不对抛 :class:`ValueError`。

    ``updatedAt`` 由调用方从条目时间戳补齐，这里只解析步骤：条目时间戳属于条目，
    不属于 payload，两处都存会在手工改过文件之后互相矛盾。
    """
    if not isinstance(data, dict):
        raise ValueError("计划条目必须是对象")
    raw_steps = data.get("steps")
    if not isinstance(raw_steps, list):
        raise ValueError("计划条目缺少 steps 数组")
    steps: list[PlanStep] = []
    for index, raw in enumerate(raw_steps):
        if not isinstance(raw, dict):
            raise ValueError(f"计划条目第 {index + 1} 步必须是对象")
        text = raw.get("step")
        status = raw.get("status")
        if not isinstance(text, str) or not text.strip():
            raise ValueError(f"计划条目第 {index + 1} 步缺少 step 文本")
        if status not in PLAN_STEP_STATUSES:
            raise ValueError(f"非法的计划步骤状态: {status!r}")
        steps.append(PlanStep(step=text.strip(), status=status))
    return PlanState(steps=tuple(steps), revision=revision)


def _normalize(steps: tuple[PlanStep, ...]) -> tuple[PlanStep, ...]:
    """去空白并校验。空文本与未知状态都在这里挡住，不写进会话文件。"""
    normalized: list[PlanStep] = []
    for index, step in enumerate(steps, start=1):
        text = step.step.strip()
        if not text:
            raise ValueError(f"计划第 {index} 步的文本不能为空")
        if step.status not in PLAN_STEP_STATUSES:
            raise ValueError(f"非法的计划步骤状态: {step.status!r}")
        normalized.append(PlanStep(step=text, status=step.status))
    return tuple(normalized)


class PlanStore:
    """一个会话的计划状态。

    与权限引擎同构：**每个会话一份**，``/clear`` 与 RPC 的 ``new_session`` 换掉会话
    时连计划一起换掉（新会话树上本来就没有旧的 ``plan`` 条目）。

    构造即恢复：读当前分支上最后一条合法 ``plan`` 条目。恢复失败时**退回更早那条**
    而不是让会话起不来——一条写坏的条目属于历史数据，不该阻止用户继续用这个会话。
    """

    def __init__(self, *, session: SessionManager) -> None:
        self._session = session
        self._state = PlanState()
        self._load()

    @property
    def state(self) -> PlanState:
        return self._state

    def reload(self) -> PlanState:
        """从当前分支重算计划（``/rewind`` 之后）。返回重算后的状态。"""
        self._load()
        return self._state

    def update(self, steps: tuple[PlanStep, ...]) -> bool:
        """写入一份新计划，返回是否真的变了。

        内容与当前一致时不写条目：模型常在每个回合重复提交同一份表，为它追加一条
        一模一样的条目既浪费磁盘，也会让 ``revision`` 失去"计划改过几次"的含义。
        """
        normalized = _normalize(steps)
        if normalized == self._state.steps:
            return False
        payload: JsonValue = {"steps": [step.to_wire() for step in normalized]}
        self._session.append_custom(PLAN_CUSTOM_TYPE, payload)
        self._load()
        return True

    def summary(self) -> str:
        """给 ``update_plan`` 工具结果用的文本。

        工具结果是模型**唯一**能看到计划的地方，所以每一条状态都要写完整：只回
        "已更新" 等于让模型凭记忆复述步骤，它会在下一步里记错序号。
        """
        state = self._state
        if state.is_empty:
            if state.revision == 0:
                return "还没有计划。多步骤任务请先调用 update_plan 列出步骤。"
            return "计划已清空（0 步）。"
        header = f"计划（{state.completed}/{state.total} 完成，第 {state.revision} 版）："
        return "\n".join([header, *state.lines()])

    # ---------------------------------------------------------------- 内部

    def _load(self) -> None:
        """从当前分支重算状态。最新一条合法条目胜出。"""
        revision = 0
        state = PlanState()
        for entry in self._session.get_branch():
            if not isinstance(entry, CustomEntry) or entry.custom_type != PLAN_CUSTOM_TYPE:
                continue
            candidate_revision = revision + 1
            try:
                parsed = plan_from_data(entry.data, revision=candidate_revision)
            except ValueError as exc:
                # 不静默：坏了要留痕，但也不能让一条历史数据把会话卡死。
                logger.warning("忽略无法解析的计划条目 %s：%s", entry.id, exc)
                continue
            revision = candidate_revision
            state = PlanState(
                steps=parsed.steps,
                revision=candidate_revision,
                updated_at=entry.timestamp,
            )
        self._state = state
