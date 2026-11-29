"""会话记录重放：把一串历史消息切成"当时用户在屏幕上看见的那些行"。

恢复一份旧会话、回退到某一轮之后，终端要从头把这段记录画出来。两个前端（全屏
TUI 与行式 REPL）画法不同，但**什么算一条记录**必须只有一份定义，否则同一份会话
在两种界面里会呈现出不同的内容。这个模块就是那份定义：输入是转录里的消息，输出是
一串与界面无关的条目。

切分规则与实时渲染保持一致：

- 用户发言 → 一条 ``user``；
- 助手消息里每个内容块各算一条：思考 → ``thinking``、正文 → ``answer``、
  工具调用 → ``tool``；
- 工具结果（独立的消息）→ 一条 ``result``，带成功或失败的档位；
- 压缩摘要与分支摘要 → ``notice``，它们是"这段历史被概括了"的标记；
- 系统消息与扩展注入的 ``custom`` 消息不出现：前者是内部状态，后者用户当时没看见。

一条助手消息里可以有多段正文，因此 ``answer`` 可能连续出现多条。这与实时渲染里
"每个文本块结束就是一行结束"的行为一致。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from braid_ai.types import (
    AssistantMessage,
    ImageContent,
    TextContent,
    ThinkingContent,
    ToolResultMessage,
    UserMessage,
)
from braid_ai.wire import content_text
from braid_coding_agent.session.entries import (
    BranchSummaryMessage,
    CompactionSummaryMessage,
)
from braid_coding_agent.tools.truncate import format_size

from .stream import summarize_args

__all__ = ["HistoryEntry", "HistoryKind", "history_entries"]

#: 记录条目的种类。``level`` 只对 ``result`` 与 ``notice`` 有意义。
type HistoryKind = Literal["user", "answer", "thinking", "tool", "result", "notice"]


@dataclass(slots=True, frozen=True)
class HistoryEntry:
    """一条历史记录。``text`` 是干净原文，样式由前端决定。"""

    kind: HistoryKind
    text: str
    #: ``ok`` / ``warn`` / ``err``；空串表示普通文本。
    level: str = ""


def history_entries(messages: Sequence[object]) -> list[HistoryEntry]:
    """把转录里的消息按顺序切成一串记录条目。未知角色直接跳过。"""
    entries: list[HistoryEntry] = []
    for message in messages:
        if isinstance(message, UserMessage):
            text = content_text(message.content)
            if text.strip():
                entries.append(HistoryEntry("user", text))
            continue
        if isinstance(message, AssistantMessage):
            entries.extend(_assistant_entries(message))
            continue
        if isinstance(message, ToolResultMessage):
            entries.append(
                HistoryEntry(
                    "result",
                    _result_text(message),
                    "err" if message.is_error else "ok",
                )
            )
            continue
        if isinstance(message, CompactionSummaryMessage):
            entries.append(HistoryEntry("notice", f"之前的对话已被压缩成摘要：\n{message.summary}"))
            continue
        if isinstance(message, BranchSummaryMessage):
            entries.append(
                HistoryEntry("notice", f"回退时放弃的那条分支概括如下：\n{message.summary}")
            )
            continue
    return entries


def _assistant_entries(message: AssistantMessage) -> list[HistoryEntry]:
    """一条助手消息 → 若干条记录，按内容块顺序。"""
    entries: list[HistoryEntry] = []
    for block in message.content:
        if isinstance(block, ThinkingContent):
            if block.redacted:
                continue
            if block.thinking.strip():
                entries.append(HistoryEntry("thinking", block.thinking))
            continue
        if isinstance(block, TextContent):
            if block.text.strip():
                entries.append(HistoryEntry("answer", block.text))
            continue
        # 助手消息的内容块只剩工具调用一种（文本与思考已在上面处理掉）。
        label = f"{block.name} {summarize_args(block.arguments)}".strip()
        entries.append(HistoryEntry("tool", label))
    if message.stop_reason == "error":
        entries.append(
            HistoryEntry("notice", f"请求失败：{message.error_message or '未知错误'}", "err")
        )
    elif message.stop_reason == "aborted":
        entries.append(HistoryEntry("notice", "这一轮被取消了", "warn"))
    return entries


def _result_text(message: ToolResultMessage) -> str:
    """工具结果那一行：耗时 · 体积 · 工具名。缺什么就省什么，不留空分隔符。"""
    metrics: list[str] = []
    if message.duration_ms is not None:
        metrics.append(f"{message.duration_ms}ms")
    size = _content_size(message.content)
    if size:
        metrics.append(size)
    metrics.append(message.tool_name)
    return " · ".join(metrics)


def _content_size(content: Sequence[TextContent | ImageContent]) -> str:
    """结果的可见体积，按字节算；只有图片时按张数报。"""
    text_bytes = 0
    images = 0
    for block in content:
        if isinstance(block, TextContent):
            text_bytes += len(block.text.encode("utf-8"))
        else:
            images += 1
    if images:
        return f"{format_size(text_bytes)}+{images}img"
    if text_bytes == 0:
        return ""
    return format_size(text_bytes)
