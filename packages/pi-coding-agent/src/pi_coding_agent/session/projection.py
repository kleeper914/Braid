"""会话投影：从树上的当前路径算出"模型此刻看到什么"。

对应上游 ``session-manager.ts`` 的 ``buildContextEntries`` / ``buildSessionProjection``
/ ``buildSessionContext``（476-583 行）。三个函数层层叠加：

1. :func:`build_session_path` —— 从叶子回溯到根，得到活动条目序列；
2. :func:`build_context_entries` —— 路径上有压缩条目时，用最新的那个替换它之前的
   区间：压缩条目本身 + ``first_kept_entry_id`` 起的保留区间（去掉系统消息，它们
   已折进检查点）+ 压缩之后的条目；
3. :func:`build_session_projection` —— 对选出的条目应用 context_edit（只改模型
   可见内容，不动原始条目），并从**完整路径**读出 model/thinking_level 设置。

关键不变量：**上下文是投影，不是存储**。换叶子、切分支、压缩，原始条目一个都不动；
模型看到什么由"当前叶子 + 最新压缩 + 最新编辑"三个纯函数决定。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import Final, Literal

from pi_ai.types import AssistantMessage, SystemMessage, TextContent, ToolResultMessage, UserMessage
from pi_coding_agent.session.entries import (
    CompactionEntry,
    ContextEditEntry,
    CustomMessage,
    ModelChangeEntry,
    ProjectedMessage,
    SessionEntry,
    SessionMessageEntry,
    TextImageContent,
    ThinkingLevelChangeEntry,
    session_entry_to_context_messages,
)


class _Unset(Enum):
    """叶子参数的"未指定"哨兵：与显式 ``None``（空路径）区分。"""

    TOKEN = auto()


UNSET: Final = _Unset.TOKEN
#: ``UNSET`` 用最后一个条目；``None`` 是显式的空路径（resetLeaf 之后）；字符串按 id 找，
#: 找不到退回最后一个条目（上游同款宽容语义）。
type LeafArg = str | Literal[_Unset.TOKEN] | None


@dataclass(slots=True, frozen=True)
class ModelRef:
    """当前模型：provider 与模型 id。"""

    provider: str
    model_id: str


@dataclass(slots=True)
class ProjectedSessionEntry:
    """投影后的一个条目：来源条目 + 它贡献的模型可见消息。"""

    source_entry: SessionEntry
    messages: list[ProjectedMessage]


@dataclass(slots=True)
class SessionProjection:
    """带出处的模型上下文：UI 和调试需要知道每条消息来自哪个条目。"""

    entries: list[ProjectedSessionEntry]
    messages: list[ProjectedMessage]
    thinking_level: str
    model: ModelRef | None


@dataclass(slots=True)
class SessionContext:
    """发给 LLM 的最终上下文。"""

    messages: list[ProjectedMessage]
    thinking_level: str
    model: ModelRef | None


def build_entry_index(entries: Sequence[SessionEntry]) -> dict[str, SessionEntry]:
    """id → 条目。重复 id 后者覆盖（与上游 Map.set 一致）。"""
    return {entry.id: entry for entry in entries}


def build_session_path(
    entries: Sequence[SessionEntry],
    leaf_id: LeafArg = UNSET,
    by_id: Mapping[str, SessionEntry] | None = None,
) -> list[SessionEntry]:
    """从叶子回溯到根，返回根→叶顺序的路径。"""
    index = by_id if by_id is not None else build_entry_index(entries)
    if leaf_id is UNSET:
        leaf: SessionEntry | None = entries[-1] if entries else None
    elif leaf_id is None:
        return []
    else:
        leaf = index.get(leaf_id)
        if leaf is None:
            leaf = entries[-1] if entries else None
    if leaf is None:
        return []
    path: list[SessionEntry] = []
    current: SessionEntry | None = leaf
    while current is not None:
        path.append(current)
        parent_id = current.parent_id
        current = index.get(parent_id) if parent_id is not None else None
    path.reverse()
    return path


def get_session_context_settings(path: Sequence[SessionEntry]) -> tuple[str, ModelRef | None]:
    """从完整路径读设置：thinking_level 默认 ``off``；model_change 与助手消息后者胜。"""
    thinking_level = "off"
    model: ModelRef | None = None
    for entry in path:
        match entry:
            case ThinkingLevelChangeEntry():
                thinking_level = entry.thinking_level
            case ModelChangeEntry():
                model = ModelRef(provider=entry.provider, model_id=entry.model_id)
            case SessionMessageEntry():
                message = entry.message
                if isinstance(message, AssistantMessage):
                    model = ModelRef(provider=message.provider, model_id=message.model)
            case _:
                pass
    return thinking_level, model


def build_context_entries(
    entries: Sequence[SessionEntry],
    leaf_id: LeafArg = UNSET,
    by_id: Mapping[str, SessionEntry] | None = None,
) -> list[SessionEntry]:
    """压缩感知的活动条目列表：最新 compaction 替换它之前的被摘要区间。"""
    path = build_session_path(entries, leaf_id, by_id)
    compaction: CompactionEntry | None = None
    for entry in path:
        if isinstance(entry, CompactionEntry):
            compaction = entry
    if compaction is None:
        return path

    compaction_index = next(index for index, entry in enumerate(path) if entry.id == compaction.id)
    context_entries: list[SessionEntry] = [compaction]
    found_first_kept = False
    for entry in path[:compaction_index]:
        if entry.id == compaction.first_kept_entry_id:
            found_first_kept = True
        # 保留区间里的系统消息不再重放：它们的提示词已经折进压缩检查点。
        if found_first_kept and not (
            isinstance(entry, SessionMessageEntry) and isinstance(entry.message, SystemMessage)
        ):
            context_entries.append(entry)
    context_entries.extend(path[compaction_index + 1 :])
    return context_entries


def project_context_entry(
    entry: SessionEntry, edit: ContextEditEntry | None
) -> list[ProjectedMessage]:
    """单条目投影 + 可选的 context_edit 应用。省略型编辑返回空列表。"""
    messages = session_entry_to_context_messages(entry)
    if edit is None:
        return messages
    if edit.replacement is None:
        return []
    content = edit.replacement.content
    return [_replace_content(message, content) for message in messages]


def _replace_content(message: ProjectedMessage, content: TextImageContent) -> ProjectedMessage:
    """把替换内容装进消息。assistant/toolResult 的内容必须是块数组：字符串归一成 text 块。"""
    match message:
        case AssistantMessage():
            if isinstance(content, str):
                return replace(message, content=[TextContent(text=content)])
            # 上游同样允许用任意块数组替换助手内容（ContextEditableContent 联合）；
            # 这里的 cast 只覆盖"数组块类型"的静态差异，运行时块原样保留。
            return replace(message, content=content)  # type: ignore[arg-type]
        case ToolResultMessage():
            if isinstance(content, str):
                return replace(message, content=[TextContent(text=content)])
            return replace(message, content=content)
        case UserMessage() | CustomMessage():
            return replace(message, content=content)
        case _:
            # system/branchSummary/compactionSummary 不在可编辑名单里，原样保留。
            return message


def build_session_projection(
    entries: Sequence[SessionEntry],
    leaf_id: LeafArg = UNSET,
    by_id: Mapping[str, SessionEntry] | None = None,
) -> SessionProjection:
    """带出处的模型上下文：最新编辑对同一目标生效，编辑只在活动条目里找。"""
    path = build_session_path(entries, leaf_id, by_id)
    thinking_level, model = get_session_context_settings(path)
    context_entries = build_context_entries(entries, leaf_id, by_id)
    edits: dict[str, ContextEditEntry] = {}
    for entry in context_entries:
        if isinstance(entry, ContextEditEntry):
            edits[entry.target_id] = entry

    projected: list[ProjectedSessionEntry] = []
    for index, source_entry in enumerate(context_entries):
        if isinstance(source_entry, CompactionEntry) and index > 0:
            # buildContextEntries 可能保留更早的压缩条目（它的原始位置落在最新保留
            # 区间里）；只有下标 0 的最新压缩才贡献检查点与摘要，更早的只占树位。
            messages: list[ProjectedMessage] = []
        else:
            messages = project_context_entry(source_entry, edits.get(source_entry.id))
        projected.append(ProjectedSessionEntry(source_entry=source_entry, messages=messages))
    return SessionProjection(
        entries=projected,
        messages=[message for item in projected for message in item.messages],
        thinking_level=thinking_level,
        model=model,
    )


def build_session_context(
    entries: Sequence[SessionEntry],
    leaf_id: LeafArg = UNSET,
    by_id: Mapping[str, SessionEntry] | None = None,
) -> SessionContext:
    """最终模型上下文（不带出处）。"""
    projection = build_session_projection(entries, leaf_id, by_id)
    return SessionContext(
        messages=projection.messages,
        thinking_level=projection.thinking_level,
        model=projection.model,
    )


__all__ = [
    "UNSET",
    "ModelRef",
    "ProjectedSessionEntry",
    "SessionContext",
    "SessionProjection",
    "build_context_entries",
    "build_entry_index",
    "build_session_context",
    "build_session_path",
    "build_session_projection",
    "get_session_context_settings",
    "project_context_entry",
    "session_entry_to_context_messages",
]
