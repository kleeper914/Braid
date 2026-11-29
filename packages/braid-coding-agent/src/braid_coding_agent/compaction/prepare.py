"""压缩的准备阶段：算出"从哪里切、摘要哪些、保留哪些"。

这是整个压缩系统里最讲究的部分——**切错位置的代价是模型
看到一段无法解释的上下文**：

- 切在 toolResult 后面：结果和它的工具调用分了家，Provider 直接拒绝请求；
- 切进一个 user 消息引领的区间中间（split turn）：那一轮工作还没做完就被
  摘掉了，必须额外生成一段"回合前缀摘要"垫在被保留的消息前面；
- 切点后面跟着一串被省略的失败尝试：它们虽然不可见，
  但作为"恢复痕迹"应该跟着被摘要区间一起划走。

所有判断都在**投影**（:func:`~braid_coding_agent.session.projection.build_session_projection`）
上做，不在原始条目上做：被 context_edit 省略的条目在投影里贡献零条消息，
切点与体积估算自然跳过它们——"模型看不到的东西不参与压缩决策"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final

from braid_ai.transcript import get_current_system_message
from braid_ai.types import AssistantMessage, SystemMessage, ToolResultMessage, UserMessage
from braid_coding_agent.compaction.tokens import (
    ContextUsageEstimate,
    estimate_context_tokens,
    estimate_tokens,
)
from braid_coding_agent.compaction.tool_results import ToolResultCleanupSettings
from braid_coding_agent.compaction.utils import (
    FileOperations,
    create_file_ops,
    extract_file_ops_from_message,
)
from braid_coding_agent.session.entries import (
    BranchSummaryMessage,
    CompactionEntry,
    CompactionSummaryMessage,
    ContextEditEntry,
    CustomMessage,
    ProjectedMessage,
    SessionEntry,
    SessionMessageEntry,
    session_entry_to_context_messages,
)
from braid_coding_agent.session.projection import (
    ProjectedSessionEntry,
    SessionProjection,
    build_session_projection,
)

__all__ = [
    "DEFAULT_COMPACTION_SETTINGS",
    "CompactionPreparation",
    "CompactionSettings",
    "CutPointResult",
    "estimate_projected_context_tokens",
    "extract_file_operations",
    "find_cut_point",
    "find_turn_start_index",
    "prepare_compaction",
]


@dataclass(slots=True)
class CompactionSettings:
    """压缩设置。

    ``enabled`` 关掉整个自动上下文处理：阈值检查、溢出恢复与工具结果清理。手动
    ``/compact`` 不受它约束——用户明确要求压缩时，"配置里关了自动压缩"不构成拒绝理由。
    """

    enabled: bool = True
    #: 给生成预留的空闲 token。触发线是 ``window - reserve_tokens``。
    reserve_tokens: int = 16_384
    #: 压缩时从尾部保留的最近 token 数。
    keep_recent_tokens: int = 20_000
    #: 工具结果清理：替换更早的大块结果，不动对话。见 :mod:`.tool_results`。
    tool_results: ToolResultCleanupSettings = field(default_factory=ToolResultCleanupSettings)


#: 默认压缩设置：
#: 保留 16384 token 的生成余量，压缩时从尾部保留最近 20000 token。
DEFAULT_COMPACTION_SETTINGS: Final[CompactionSettings] = CompactionSettings()


# ------------------------------------------------------------------ 角色判定


def _is_cut_point_message(message: ProjectedMessage) -> bool:
    """能否切在这条消息前面。toolResult 永远不行（必须跟着它的工具调用），
    system 也不行（提示词状态不是对话轮次）；其余角色都可以。"""
    return not isinstance(message, (SystemMessage, ToolResultMessage))


def _is_turn_start_message(message: ProjectedMessage) -> bool:
    """是否开启一个新回合：user、custom、两类摘要都可以；assistant 与
    toolResult 都是上一回合的延续。"""
    return isinstance(
        message, (UserMessage, CustomMessage, BranchSummaryMessage, CompactionSummaryMessage)
    )


def _is_turn_start_entry(item: ProjectedSessionEntry) -> bool:
    """一个投影条目是否开启回合。压缩条目本身不算：它代表"被概括的历史"，
    切在它前面等于把摘要也摘要一遍。"""
    if isinstance(item.source_entry, CompactionEntry):
        return False
    return any(_is_turn_start_message(message) for message in item.messages)


def find_turn_start_index(
    entries: list[ProjectedSessionEntry], entry_index: int, start_index: int
) -> int:
    """从 ``entry_index`` 往回找开启所在回合的条目；找不到返回 -1。"""
    for index in range(entry_index, start_index - 1, -1):
        if _is_turn_start_entry(entries[index]):
            return index
    return -1


@dataclass(slots=True)
class CutPointResult:
    """切点查找结果。

    ``first_kept_entry_index`` 是保留区间的第一条；``turn_start_index`` 只在
    split turn 时有效（被切断回合的起点）；``is_split_turn`` 表示切点落在了
    一个回合中间。
    """

    first_kept_entry_index: int
    turn_start_index: int
    is_split_turn: bool


def find_cut_point(
    entries: list[ProjectedSessionEntry],
    start_index: int,
    end_index: int,
    keep_recent_tokens: int,
) -> CutPointResult:
    """在投影条目的 ``[start_index, end_index)`` 区间里找保留边界。

    算法：从最新往回累计每条的消息体积，累计到 ``keep_recent_tokens`` 时停下，
    切在"该条目或其后最近的合法切点"上。三个细节都有真实场景撑着：

    - **默认切在第一个合法切点**（而不是区间开头）：累计完还没超预算说明整个
      区间都该保留，但"第一个切点"之前的头部（通常是系统消息）仍然会被摘要——
      实际上摘要输入过滤掉 system 后为空，:func:`prepare_compaction` 会因此
      判定"没什么可压缩"返回 ``None``；
    - **尾部全是被省略的失败尝试时前移一格**（recovery omission suffix）：
      省略掉的重试残留不该被划进保留区；
    - **切点前的一串零贡献条目（label、usage 等元数据）一并划入保留区**：
      它们不影响上下文，跟哪边都不产生语义差别，跟保留区走少动切点。
    """
    cut_points = [
        index
        for index in range(start_index, end_index)
        if not isinstance(entries[index].source_entry, CompactionEntry)
        and any(_is_cut_point_message(message) for message in entries[index].messages)
    ]
    if not cut_points:
        return CutPointResult(
            first_kept_entry_index=start_index, turn_start_index=-1, is_split_turn=False
        )

    accumulated = 0
    exceeded_budget = False
    cut_index = cut_points[0]
    for index in range(end_index - 1, start_index - 1, -1):
        message_tokens = sum(estimate_tokens(message) for message in entries[index].messages)
        if message_tokens == 0:
            continue
        accumulated += message_tokens
        if accumulated >= keep_recent_tokens:
            exceeded_budget = True
            # 该条目本身可能不是合法切点（比如尾部 toolResult 单独超预算）：
            # 取它或其后最近的切点，实在没有就取最后一个切点。
            cut_index = next(
                (candidate for candidate in cut_points if candidate >= index), cut_points[-1]
            )
            break

    # 恢复省略的尾缀整体前移：省略的失败尝试 + 它们的 omission 编辑一起划走。
    suffix = entries[cut_index + 1 : end_index]

    def _intrinsically_visible(item: ProjectedSessionEntry) -> bool:
        return not isinstance(item.source_entry, ContextEditEntry) and bool(
            session_entry_to_context_messages(item.source_entry)
        )

    def _omitted(item: ProjectedSessionEntry) -> bool:
        return _intrinsically_visible(item) and not item.messages

    omitted_ids = {item.source_entry.id for item in suffix if _omitted(item)}
    has_external_replacement = any(
        isinstance(item.source_entry, ContextEditEntry)
        and item.source_entry.replacement is not None
        and item.source_entry.target_id not in omitted_ids
        for item in suffix
    )
    is_recovery_omission_suffix = (
        exceeded_budget
        and not has_external_replacement
        and any(
            isinstance(item.source_entry, SessionMessageEntry)
            and isinstance(item.source_entry.message, AssistantMessage)
            and _omitted(item)
            for item in suffix
        )
        and all(
            not isinstance(item.source_entry, CompactionEntry)
            and (not _intrinsically_visible(item) or _omitted(item))
            for item in suffix
        )
    )
    if is_recovery_omission_suffix:
        cut_index += 1

    # 切点前的零贡献元数据条目归入保留区，切点保持贴着可见内容。
    while cut_index > start_index:
        previous = entries[cut_index - 1]
        if isinstance(previous.source_entry, CompactionEntry) or previous.messages:
            break
        cut_index -= 1

    starts_turn = _is_turn_start_entry(entries[cut_index])
    turn_start_index = -1 if starts_turn else find_turn_start_index(entries, cut_index, start_index)
    return CutPointResult(
        first_kept_entry_index=cut_index,
        turn_start_index=turn_start_index,
        is_split_turn=not starts_turn and turn_start_index != -1,
    )


# ------------------------------------------------------------------ 投影体积


def estimate_projected_context_tokens(
    projection: SessionProjection, branch_entries: list[SessionEntry]
) -> ContextUsageEstimate:
    """带投影校正的上下文体积估算。

    普通估算信任最后一条助手消息的 usage；但那之后的 context_edit / 压缩
    改变了上下文，旧 usage 描述的是"编辑前"的世界，继续信它会得出错误的
    触发判断（比如刚压缩完立刻又触发一次）。所以：usage 来源条目比最近一次
    失效性条目（context_edit/compaction）旧时，退回纯字符估算。
    """
    estimate = estimate_context_tokens(projection.messages)
    if estimate.last_usage_index is not None:
        projected_message_index = 0
        usage_entry_id: str | None = None
        for item in projection.entries:
            next_index = projected_message_index + len(item.messages)
            if estimate.last_usage_index < next_index:
                usage_entry_id = item.source_entry.id
                break
            projected_message_index = next_index

        usage_entry_index = -1
        if usage_entry_id is not None:
            for index, entry in enumerate(branch_entries):
                if entry.id == usage_entry_id:
                    usage_entry_index = index
                    break
        latest_invalidating = -1
        for index in range(len(branch_entries) - 1, -1, -1):
            if isinstance(branch_entries[index], (ContextEditEntry, CompactionEntry)):
                latest_invalidating = index
                break
        if usage_entry_index > latest_invalidating:
            return estimate

    current_system = get_current_system_message(projection.messages)  # type: ignore[arg-type]
    tokens = estimate_tokens(current_system) if current_system is not None else 0
    for message in projection.messages:
        if not isinstance(message, SystemMessage):
            tokens += estimate_tokens(message)
    return ContextUsageEstimate(
        tokens=tokens, usage_tokens=0, trailing_tokens=tokens, last_usage_index=None
    )


# ------------------------------------------------------------------ 准备结果


def _messages_for_compaction(item: ProjectedSessionEntry) -> list[ProjectedMessage]:
    """一个投影条目对摘要输入的贡献。压缩条目贡献零条（它的摘要已经在
    ``previous_summary`` 里），系统消息剔除（提示词状态不进摘要）。"""
    if isinstance(item.source_entry, CompactionEntry):
        return []
    return [message for message in item.messages if not isinstance(message, SystemMessage)]


def extract_file_operations(
    messages: list[ProjectedMessage], entries: list[SessionEntry], prev_compaction_index: int
) -> FileOperations:
    """收集摘要区间的文件操作：继承上一次压缩的清单，再并入本次区间的新操作。

    只有内建压缩（``from_hook`` 为假）才继承：扩展写的 ``details``
    是它自己的格式，乱读会把扩展数据当文件路径。
    """
    file_ops = create_file_ops()
    if 0 <= prev_compaction_index < len(entries):
        previous = entries[prev_compaction_index]
        if (
            isinstance(previous, CompactionEntry)
            and not previous.from_hook
            and isinstance(previous.details, dict)
        ):
            read_files = previous.details.get("readFiles")
            modified_files = previous.details.get("modifiedFiles")
            if isinstance(read_files, list):
                file_ops.read.update(path for path in read_files if isinstance(path, str))
            if isinstance(modified_files, list):
                file_ops.edited.update(path for path in modified_files if isinstance(path, str))
    for message in messages:
        extract_file_ops_from_message(message, file_ops)
    return file_ops


@dataclass(slots=True)
class CompactionPreparation:
    """一次压缩的全部输入：摘要什么、保留什么、从哪继续。

    这是压缩的**唯一**决策产物：纯数据、可序列化、可以被扩展检查或覆盖
    （``session_before_compact`` 钩子拿到的就是它）。
    """

    #: 保留区间的第一条条目 id。会话里找不到时退回"压缩条目的下一条"。
    first_kept_entry_id: str
    #: 要被摘要并离开上下文的消息。
    messages_to_summarize: list[ProjectedMessage]
    #: split turn 时，被切断回合的前缀消息（单独摘要后垫在保留消息前面）。
    turn_prefix_messages: list[ProjectedMessage]
    #: 切点是否落在一个回合中间。
    is_split_turn: bool
    #: 压缩前的上下文体积估算。
    tokens_before: int
    #: 上一次压缩的摘要。存在时走"增量更新"摘要提示词。
    previous_summary: str | None = None
    #: 区间内累积的文件操作。
    file_ops: FileOperations = field(default_factory=FileOperations)
    #: 本次压缩生效的设置（模型覆盖解析之后的最终值）。
    settings: CompactionSettings = field(default_factory=CompactionSettings)


def prepare_compaction(
    path_entries: list[SessionEntry], settings: CompactionSettings
) -> CompactionPreparation | None:
    """为当前分支准备一次压缩。没什么可压缩时返回 ``None``。

    返回 ``None`` 的三种情形（上层据此区分报错文案）：

    - 最后一条已经是压缩条目（"Already compacted"）；
    - 投影里没有任何切点（空会话 / 只有系统消息）；
    - 摘要输入与回合前缀都为空（"session too small"）。
    """
    if path_entries and isinstance(path_entries[-1], CompactionEntry):
        return None

    projection = build_session_projection(path_entries)
    projected = projection.entries
    source_entries = [item.source_entry for item in projected]
    # 最新压缩在投影里排第一；更早的压缩条目即使还留在保留区间里，投影贡献也是零。
    prev_compaction_index = next(
        (
            index
            for index, item in enumerate(projected)
            if isinstance(item.source_entry, CompactionEntry) and item.messages
        ),
        -1,
    )

    previous_summary: str | None = None
    boundary_start = 0
    if prev_compaction_index >= 0:
        source = projected[prev_compaction_index].source_entry
        assert isinstance(source, CompactionEntry)  # 上面的筛选条件保证了这一点
        previous_summary = source.summary
        # 投影已经替我们选好了上次压缩保留的尾部：摘要从它的下一条开始，
        # 上次幸存的消息会再次进入这次摘要——摘要因此是累积的。
        boundary_start = prev_compaction_index + 1
    boundary_end = len(projected)

    tokens_before = estimate_projected_context_tokens(projection, path_entries).tokens
    cut_point = find_cut_point(projected, boundary_start, boundary_end, settings.keep_recent_tokens)

    if cut_point.first_kept_entry_index >= len(projected):
        return None
    first_kept_entry = projected[cut_point.first_kept_entry_index].source_entry
    if not first_kept_entry.id:
        return None

    history_end = (
        cut_point.turn_start_index if cut_point.is_split_turn else cut_point.first_kept_entry_index
    )
    messages_to_summarize = [
        message
        for item in projected[boundary_start:history_end]
        for message in _messages_for_compaction(item)
    ]
    turn_prefix_messages = (
        [
            message
            for item in projected[cut_point.turn_start_index : cut_point.first_kept_entry_index]
            for message in _messages_for_compaction(item)
        ]
        if cut_point.is_split_turn
        else []
    )

    if not messages_to_summarize and not turn_prefix_messages:
        return None

    file_ops = extract_file_operations(messages_to_summarize, source_entries, prev_compaction_index)
    if cut_point.is_split_turn:
        for message in turn_prefix_messages:
            extract_file_ops_from_message(message, file_ops)

    return CompactionPreparation(
        first_kept_entry_id=first_kept_entry.id,
        messages_to_summarize=messages_to_summarize,
        turn_prefix_messages=turn_prefix_messages,
        is_split_turn=cut_point.is_split_turn,
        tokens_before=tokens_before,
        previous_summary=previous_summary,
        file_ops=file_ops,
        settings=settings,
    )
