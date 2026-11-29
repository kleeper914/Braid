"""工具结果清理：在整段摘要之外，提供一层代价最低的上下文控制。

长会话里最占体积的往往不是对话，而是很早以前那些工具输出：`bash` 打印的整份测试
日志、`grep` 返回的几百行匹配、`read` 读出的一整个文件。它们在当时有用，过了几轮
之后基本只有"做过这件事"的价值。整段摘要的代价是一次模型调用，还会把附近的对话
细节一起抹平；这一层只动工具结果，不动任何对话。

## 取舍

- **按条替换，不删除**。目标条目追加一条 ``context_edit``，把内容换成一行摘要，
  ``tool_call_id`` 与角色都保留——工具调用与结果的配对关系是协议的硬约束。
- **保留最近若干条原文**。模型当前正在处理的东西几乎一定在最近几条结果里，
  更早的才替换。条数由 ``keep_recent`` 决定，每条的单次收益不足以抵消"重新执行
  一次工具"的代价时不替换（``min_chars``）。
- **失败结果豁免**。错误输出通常不长，而且正是模型接下来要修的对象。
- **触发看比例，不看绝对体积**。窗口 8k 的模型和 200k 的模型对"大"的定义不同，
  ``trigger_ratio`` 是投影体积占窗口的比例。
- **只清一次**。已经清过的条目不再作为目标：重复替换不会更省空间，只会让树上多出
  一串没有信息量的编辑条目。

## 位置

本模块只做决策（纯函数，输入投影与体积，输出计划），写条目与发事件在
:mod:`braid_coding_agent.session.agent_session`——压缩系统的分层约定是"包不持有会话对象"。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from braid_ai.types import ImageContent, TextContent, ToolResultMessage
from braid_coding_agent.session.entries import ContextEditEntry, SessionEntry, SessionMessageEntry
from braid_coding_agent.session.projection import SessionProjection

__all__ = [
    "DEFAULT_TOOL_RESULT_CLEANUP",
    "OPENING_CHARS",
    "CleanupTarget",
    "ToolResultCleanupPlan",
    "ToolResultCleanupSettings",
    "plan_tool_result_cleanup",
]

#: 替换文本里保留的"开头"长度。够模型认出这是什么，又不至于把一行写成一段。
OPENING_CHARS: Final[int] = 100


@dataclass(slots=True)
class ToolResultCleanupSettings:
    """工具结果清理的设置。

    :param enabled: 关掉后完全不检查，也不写条目。
    :param keep_recent: 最近多少条工具结果保留原文。0 表示只要触发就全清。
    :param min_chars: 单条结果的字符数下限；低于它的结果不清理。
    :param trigger_ratio: 投影体积超过窗口的这个比例时开始清理。
    """

    enabled: bool = True
    keep_recent: int = 8
    min_chars: int = 1_000
    trigger_ratio: float = 0.6

    def __post_init__(self) -> None:
        if self.keep_recent < 0:
            raise ValueError(f"keep_recent 不能为负，收到 {self.keep_recent}")
        if self.min_chars < 0:
            raise ValueError(f"min_chars 不能为负，收到 {self.min_chars}")
        if not 0 < self.trigger_ratio <= 1:
            raise ValueError(f"trigger_ratio 必须落在 (0, 1]，收到 {self.trigger_ratio}")


#: 默认清理设置：窗口占用超过 60% 时，保留最近 8 条、单条 1000 字符以上的结果。
DEFAULT_TOOL_RESULT_CLEANUP: Final[ToolResultCleanupSettings] = ToolResultCleanupSettings()


@dataclass(slots=True, frozen=True)
class CleanupTarget:
    """一个待清理的工具结果：换成什么、原来多大。"""

    entry_id: str
    tool_name: str
    chars: int
    replacement: str


@dataclass(slots=True, frozen=True)
class ToolResultCleanupPlan:
    """一次清理的完整账目。``targets`` 为空表示这一轮什么都不用做。"""

    targets: tuple[CleanupTarget, ...] = ()
    #: 被清理条目的原文字符数合计。
    chars_before: int = 0
    #: 替换文本的字符数合计。
    chars_after: int = 0


_EMPTY_PLAN: Final[ToolResultCleanupPlan] = ToolResultCleanupPlan()


def _content_chars(message: ToolResultMessage) -> int:
    """一条结果占多少字符。图片按 base64 长度算，它才是真正吃上下文的部分。"""
    total = 0
    for block in message.content:
        if isinstance(block, TextContent):
            total += len(block.text)
        else:
            total += len(block.data)
    return total


def _opening_line(message: ToolResultMessage) -> str:
    """第一条非空文本行的折叠版本；没有文本时返回空串。"""
    for block in message.content:
        if not isinstance(block, TextContent):
            continue
        for line in block.text.splitlines():
            collapsed = " ".join(line.split())
            if collapsed:
                return collapsed[:OPENING_CHARS]
    return ""


def _replacement_text(message: ToolResultMessage, chars: int) -> str:
    """替换文本：工具名、原体积、开头一行。全部压成一行。"""
    images = sum(1 for block in message.content if isinstance(block, ImageContent))
    parts = [f"[工具结果已清理：{message.tool_name}，原文 {chars} 字符"]
    if images:
        parts.append(f"，图片 {images} 张")
    parts.append("。")
    opening = _opening_line(message)
    if opening:
        parts.append(f"开头：{opening}。")
    parts.append("需要时重新执行该工具，或读取它落盘的完整输出。]")
    return "".join(parts)


def plan_tool_result_cleanup(
    projection: SessionProjection,
    branch: Sequence[SessionEntry],
    *,
    tokens: int,
    context_window: int,
    settings: ToolResultCleanupSettings,
) -> ToolResultCleanupPlan:
    """算出这一轮该清理哪些工具结果。

    :param projection: 当前请求的投影（``messages`` 已应用既有编辑）。
    :param branch: 活动分支的原始条目，用来确认哪些条目已经被编辑过。
    :param tokens: 投影的当前体积估算。
    :param context_window: 当前模型的上下文窗口；0 表示未声明，此时不清理。
    :param settings: 清理设置。
    """
    if not settings.enabled or context_window <= 0:
        return _EMPTY_PLAN
    if tokens < context_window * settings.trigger_ratio:
        return _EMPTY_PLAN

    edited = {entry.target_id for entry in branch if isinstance(entry, ContextEditEntry)}
    candidates = [
        item.source_entry
        for item in projection.entries
        if isinstance(item.source_entry, SessionMessageEntry)
        and isinstance(item.source_entry.message, ToolResultMessage)
        # 被省略的条目在投影里没有消息，它们已经不在上下文里了。
        and bool(item.messages)
        and item.source_entry.id not in edited
    ]

    keep_from = max(len(candidates) - settings.keep_recent, 0)
    targets: list[CleanupTarget] = []
    for entry in candidates[:keep_from]:
        message = entry.message
        assert isinstance(message, ToolResultMessage)  # 上面的筛选条件保证了这一点
        if message.is_error:
            continue
        chars = _content_chars(message)
        if chars < settings.min_chars:
            continue
        targets.append(
            CleanupTarget(
                entry_id=entry.id,
                tool_name=message.tool_name,
                chars=chars,
                replacement=_replacement_text(message, chars),
            )
        )

    if not targets:
        return _EMPTY_PLAN
    return ToolResultCleanupPlan(
        targets=tuple(targets),
        chars_before=sum(target.chars for target in targets),
        chars_after=sum(len(target.replacement) for target in targets),
    )
