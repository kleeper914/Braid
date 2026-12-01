"""会话状态快照的数据结构与 wire 转换。

取数在 ``AgentSession.context_status()`` 完成：只有会话对象同时持有模型目录、
会话树、压缩设置、工具表与待注入队列。这里只定义只读结果与序列化形状，
避免状态模块反过来依赖会话对象。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from braid_ai.types import AssistantMessage, JsonValue, Usage
from braid_coding_agent.session.entries import (
    BranchSummaryEntry,
    CompactionEntry,
    SessionEntry,
    SessionMessageEntry,
    UsageEntry,
)
from braid_coding_agent.session.plan import PlanState, plan_to_wire

if TYPE_CHECKING:
    from braid_coding_agent.session.plan_mode import PlanModeState

__all__ = [
    "CONTEXT_WARNING_RATIO",
    "ContextStatus",
    "SessionTotals",
    "context_wire",
    "cost_wire",
    "plan_mode_wire",
    "plan_wire",
    "status_wire_parts",
    "tools_wire",
    "usage_wire",
]

#: 距离自动压缩触发线的剩余空间低于这个比例时发一次提示事件。
CONTEXT_WARNING_RATIO: Final[float] = 0.2


@dataclass(slots=True, frozen=True)
class SessionTotals:
    """整段会话的累计用量与费用（美元）。

    与 ``SessionUsage`` 的口径不同：``SessionUsage`` 只累计本进程经过
    ``message_end`` 的消息，这里遍历会话树的全部条目，恢复进来的历史也计入。
    """

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    total_tokens: int = 0
    cost_input: float = 0.0
    cost_output: float = 0.0
    cost_cache_read: float = 0.0
    cost_cache_write: float = 0.0
    cost_total: float = 0.0

    @property
    def cache_hit_rate(self) -> float:
        """缓存读在全部输入 token 里的占比。分母只含输入侧三类。

        口径与 :attr:`SessionUsage.cache_hit_rate` 相同：缓存命中的意义是"这段前缀
        不用按输入价再付一次"，输出 token 与它无关。
        """
        prompt = self.input + self.cache_read + self.cache_write
        return self.cache_read / prompt if prompt else 0.0

    @classmethod
    def from_entries(cls, entries: Sequence[SessionEntry]) -> SessionTotals:
        """汇总会话树里全部计费条目。

        助手消息、压缩摘要、分支摘要与 ``usage`` 条目（缓存预热）都带用量；
        工具结果里内联的 ``usage`` 属于工具内部调用，不计入主对话。
        ``total_tokens`` 为 0 时按四个分量相加补齐，与压缩模块的算法一致。
        """
        input_tokens = output_tokens = cache_read = cache_write = total = 0
        cost_input = cost_output = cost_cache_read = cost_cache_write = cost_total = 0.0
        for entry in entries:
            usage = _usage_of(entry)
            if usage is None:
                continue
            input_tokens += usage.input
            output_tokens += usage.output
            cache_read += usage.cache_read
            cache_write += usage.cache_write
            total += usage.total_tokens or (
                usage.input + usage.output + usage.cache_read + usage.cache_write
            )
            cost_input += usage.cost.input
            cost_output += usage.cost.output
            cost_cache_read += usage.cost.cache_read
            cost_cache_write += usage.cost.cache_write
            cost_total += usage.cost.total
        return cls(
            input=input_tokens,
            output=output_tokens,
            cache_read=cache_read,
            cache_write=cache_write,
            total_tokens=total,
            cost_input=cost_input,
            cost_output=cost_output,
            cost_cache_read=cost_cache_read,
            cost_cache_write=cost_cache_write,
            cost_total=cost_total,
        )


def _usage_of(entry: SessionEntry) -> Usage | None:
    """一条会话条目是否携带要计入主对话的用量。"""
    if isinstance(entry, SessionMessageEntry) and isinstance(entry.message, AssistantMessage):
        return entry.message.usage
    if isinstance(entry, (CompactionEntry, BranchSummaryEntry, UsageEntry)):
        return entry.usage
    return None


@dataclass(slots=True, frozen=True)
class ContextStatus:
    """一次状态查询的只读结果。

    ``reserve_tokens`` / ``threshold`` / ``remaining_tokens`` 在自动压缩关闭时都是
    ``None``：不显示一条不存在的触发线。``remaining_tokens`` 可以为负，表示上下文
    已经越过触发线，下一次请求前会触发压缩。
    """

    model: str
    context_window: int
    tokens: int
    usage_tokens: int
    trailing_tokens: int
    percent: float
    auto_compaction_enabled: bool
    reserve_tokens: int | None
    threshold: int | None
    remaining_tokens: int | None
    near_limit: bool
    totals: SessionTotals
    tool_names: tuple[str, ...]
    queue_length: int
    #: 当前计划。这次运行没装配 ``update_plan`` 时为 ``None``；有计划但还没提交过
    #: 步骤时是空的 :class:`PlanState`（``total == 0``）。
    plan: PlanState | None = None
    #: 规划模式状态。没装配规划模式时为 ``None``；装配了但从未进入过时是
    #: ``active=False`` 的默认状态——两种情况的区别是"这个入口支不支持规划模式"。
    plan_mode: PlanModeState | None = None

    @property
    def tool_count(self) -> int:
        """当前可执行工具的数量。"""
        return len(self.tool_names)


def usage_wire(totals: SessionTotals) -> dict[str, JsonValue]:
    """累计用量 → wire。字段名与 ``message_end.message.usage`` 的计数键一致。

    ``cacheHitRate`` 是派生值（0–1），客户端不必自己按公式算一遍；口径见
    :attr:`SessionTotals.cache_hit_rate`。
    """
    return {
        "input": totals.input,
        "output": totals.output,
        "cacheRead": totals.cache_read,
        "cacheWrite": totals.cache_write,
        "cacheHitRate": round(totals.cache_hit_rate, 4),
        "totalTokens": totals.total_tokens,
    }


def cost_wire(totals: SessionTotals) -> dict[str, JsonValue]:
    """累计费用 → wire。"""
    return {
        "input": totals.cost_input,
        "output": totals.cost_output,
        "cacheRead": totals.cost_cache_read,
        "cacheWrite": totals.cost_cache_write,
        "total": totals.cost_total,
    }


def context_wire(status: ContextStatus) -> dict[str, JsonValue]:
    """上下文与压缩状态 → wire。"""
    return {
        "model": status.model,
        "contextWindow": status.context_window,
        "usageTokens": status.usage_tokens,
        "trailingTokens": status.trailing_tokens,
        "tokens": status.tokens,
        "percent": round(status.percent, 2),
        "autoCompactionEnabled": status.auto_compaction_enabled,
        "reserveTokens": status.reserve_tokens,
        "threshold": status.threshold,
        "remainingTokens": status.remaining_tokens,
        "nearLimit": status.near_limit,
    }


def tools_wire(status: ContextStatus) -> dict[str, JsonValue]:
    """可执行工具与待注入队列 → wire。"""
    return {
        "count": status.tool_count,
        "names": list(status.tool_names),
        "queueLength": status.queue_length,
    }


def plan_wire(status: ContextStatus) -> dict[str, JsonValue] | None:
    """当前计划 → wire。没装配、没提交过步骤时都是 ``None``。

    客户端不必区分"这个版本没有计划功能"与"有功能但还没用"：两种情况下
    ``/plan`` 的界面都是"还没有计划"。
    """
    if status.plan is None or status.plan.is_empty:
        return None
    return plan_to_wire(status.plan)


def status_wire_parts(status: ContextStatus) -> dict[str, JsonValue]:
    """RPC ``get_state`` 的四个新增字段。既有字段由调用方自己写。"""
    return {
        "usage": usage_wire(status.totals),
        "context": context_wire(status),
        "cost": cost_wire(status.totals),
        "tools": tools_wire(status),
    }


def plan_mode_wire(status: ContextStatus) -> dict[str, JsonValue] | None:
    """规划模式 → wire。没装配时为 ``None``。

    装配了但从未进入过时仍然给出 ``active=false`` 的对象：客户端据此画出"可以 /plan"
    的入口，空 ``None`` 只能说明这个入口不支持规划模式。
    """
    if status.plan_mode is None:
        return None
    return status.plan_mode.to_wire()
