"""会话回退：把对话与工作区一起退到某一轮提问之前。

一次回退要三样东西同时成立：

1. **对话**：活动分支从目标位置重新开始（:meth:`SessionManager.rewind` 追加一条
   branch_summary 条目，被放弃的路径原样留在文件里）；
2. **转录**：Agent 的内存转录按新路径重算（:meth:`AgentSession.rewind_conversation`）；
3. **工作区**（可选）：恢复成那一轮开始前的文件快照（:meth:`CheckpointStore.restore_to`）。

顺序是"先文件、后对话"。文件恢复要读快照、跑 git，失败机会比追加一行 JSONL 大得多；
它失败时对话还没动，用户继续原来的路径就行。反过来做会留下"对话退了、文件没退"的
半截状态，而模型看到的历史与磁盘上的文件一旦对不上，后面每一轮都在错的前提上干活。

## 为什么回退单位是"用户提问"而不是任意条目

回退到一条工具结果或一条助手消息之后，模型看到的历史会停在一个不完整的动作中间，
下一次请求很容易接着"半句话"往下编。用户提问是这个会话里天然的边界：那句话之前
的历史是完整的，后面是这一轮的全部后果。

## 文件那一半为什么可以不要

不是每次都开着检查点（``--no-checkpoint``、没有 git、内存会话）。这时回退只动对话，
摘要里会写明"工作区文件保持原状"，模型不会以为文件也跟着退了。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from braid_ai.types import UserMessage
from braid_ai.wire import content_text
from braid_coding_agent.checkpoint import FileChange
from braid_coding_agent.session.agent_session import AgentSession
from braid_coding_agent.session.entries import SessionMessageEntry

#: 回退清单里预览文本的长度上限。一行里要放下序号、时间、摘要与快照状态。
PREVIEW_LIMIT: Final[int] = 40

#: 回退范围。``conversation`` 只动对话，``files`` 只动文件，``all`` 两者都动。
type RewindMode = Literal["conversation", "files", "all"]

#: 命令行写法 → 回退范围。``--all`` 是显式的"两个都动"，与"没给范围"不同。
MODE_FLAGS: Final[dict[str, RewindMode]] = {
    "--conversation": "conversation",
    "-c": "conversation",
    "--files": "files",
    "-f": "files",
    "--all": "all",
    "-a": "all",
}


class RewindError(RuntimeError):
    """回退没做成。``message`` 直接给用户看。"""


@dataclass(frozen=True, slots=True)
class RewindTarget:
    """一个可回退的位置：某一轮用户提问之前。"""

    #: 1 起的序号，与清单里显示的一致。
    index: int
    #: 这一轮提问的消息条目 id。
    entry_id: str
    #: 回退之后的新叶子（这条提问的父条目；``None`` 表示回到会话开始）。
    parent_id: str | None
    preview: str
    timestamp: str
    #: 这条提问及其之后的消息条数，回退会放弃它们。
    dropped_messages: int
    #: 这一轮开始前的文件快照。``None`` 表示拿不到（没开检查点，或这一轮没绑定）。
    file_tree: str | None
    #: 对应的检查点回合序号，用来截断撤销栈。
    sequence: int | None

    @property
    def can_restore_files(self) -> bool:
        return self.file_tree is not None

    def describe(self) -> str:
        """清单里的一行：序号、时间、提问摘要、放弃的消息数、文件快照是否可用。"""
        snapshot = "文件快照可用" if self.can_restore_files else "无文件快照"
        return (
            f"{self._stamp()} · {self.preview} · 之后 {self.dropped_messages} 条消息 · {snapshot}"
        )

    def menu_label(self) -> str:
        """选择框里的一行：序号、时间、代价、提问摘要。

        摘要放在末尾：终端宽度不够时截断的是它，序号与"放弃多少条消息"必须留住。
        """
        snapshot = "快照可用" if self.can_restore_files else "无快照"
        return f"{self._stamp()} · 之后 {self.dropped_messages} 条 · {snapshot} · {self.preview}"

    def _stamp(self) -> str:
        return f"{self.index}. {_local_minute(self.timestamp)}"


@dataclass(frozen=True, slots=True)
class RewindOutcome:
    """一次回退的结果。"""

    target: RewindTarget
    mode: RewindMode
    files: tuple[FileChange, ...]

    def summary(self) -> str:
        """一行结果：放弃了多少消息，文件动了几个。"""
        if self.mode == "files":
            head = f"已把工作区恢复到第 {self.target.index} 轮提问之前的快照"
        else:
            head = f"已回退到第 {self.target.index} 轮提问之前"
        parts = [f"放弃 {self.target.dropped_messages} 条消息"] if self.mode != "files" else []
        if self.mode != "conversation":
            parts.append(f"文件改动 {len(self.files)} 个{change_breakdown(self.files)}")
        return f"{head}：{'；'.join(parts) if parts else '未改动任何东西'}"


async def build_targets(session: AgentSession) -> list[RewindTarget]:
    """列出当前分支上的回退位置，按时间顺序，序号从 1 开始。

    检查点先读一遍日志（``ensure_ready``）：恢复会话之后刚构造的
    :class:`CheckpointStore` 还没有回合表，不读盘就找不到"这一轮从哪儿开始"。
    """
    checkpoints = session.checkpoints
    if checkpoints is not None:
        await checkpoints.ensure_ready()
    branch = session.session.get_branch()
    targets: list[RewindTarget] = []
    index = 0
    for position, entry in enumerate(branch):
        if not isinstance(entry, SessionMessageEntry) or not isinstance(entry.message, UserMessage):
            continue
        index += 1
        turn = checkpoints.turn_for_message(entry.id) if checkpoints is not None else None
        targets.append(
            RewindTarget(
                index=index,
                entry_id=entry.id,
                parent_id=entry.parent_id,
                preview=_preview(entry.message),
                timestamp=entry.timestamp,
                dropped_messages=sum(
                    1 for item in branch[position:] if isinstance(item, SessionMessageEntry)
                ),
                file_tree=turn.before_tree if turn is not None else None,
                sequence=turn.sequence if turn is not None else None,
            )
        )
    return targets


async def file_preview(session: AgentSession, target: RewindTarget) -> tuple[FileChange, ...]:
    """把这一个位置的文件改动算出来，供确认清单显示。没有快照时返回空。"""
    checkpoints = session.checkpoints
    if checkpoints is None or target.file_tree is None:
        return ()
    return await checkpoints.changes_to(target.file_tree)


async def apply_rewind(
    session: AgentSession, target: RewindTarget, *, mode: RewindMode
) -> RewindOutcome:
    """执行一次回退。

    :raises RewindError: 会话正在运行，或要求恢复文件但这一轮没有快照。
    """
    if session.is_streaming or session.is_compacting:
        raise RewindError("会话正在处理这一轮，等它结束再回退")
    if mode in ("files", "all") and target.file_tree is None:
        raise RewindError(
            f"第 {target.index} 轮没有文件快照（会话没开检查点，或这一轮没走到快照），只能回退对话"
        )

    files: tuple[FileChange, ...] = ()
    if mode in ("files", "all"):
        checkpoints = session.checkpoints
        if checkpoints is None:
            raise RewindError("本次会话没有启用检查点，无法恢复文件")
        assert target.file_tree is not None
        files = await checkpoints.restore_to(target.file_tree)
        if target.sequence is not None:
            await checkpoints.truncate_from(target.sequence)

    if mode in ("conversation", "all"):
        session.rewind_conversation(target.parent_id, summary=_summary_text(target, mode, files))
    return RewindOutcome(target=target, mode=mode, files=files)


def parse_mode_flags(flags: Sequence[str]) -> RewindMode | None:
    """把命令行的范围参数翻成 :data:`RewindMode`。空列表返回 ``None``（让调用方去问）。

    :raises ValueError: 出现不认识的参数，或同时给了两个方向相反的参数。
    """
    if not flags:
        return None
    modes: set[RewindMode] = set()
    for flag in flags:
        mode = MODE_FLAGS.get(flag)
        if mode is None:
            raise ValueError(f"不认识的参数：{flag}；可用 --conversation、--files、--all")
        modes.add(mode)
    if len(modes) > 1:
        raise ValueError("回退范围只能选一个：--conversation、--files、--all")
    return modes.pop()


def _summary_text(target: RewindTarget, mode: RewindMode, files: Sequence[FileChange]) -> str:
    """写进 branch_summary 的那段话。模型会把它读成"一条被放弃的分支"。"""
    text = (
        f"用户把会话回退到了第 {target.index} 轮提问之前，"
        f"放弃了那一句「{target.preview}」及其之后的 {target.dropped_messages} 条消息。"
        "被放弃的内容不再属于当前上下文。"
    )
    if mode == "conversation":
        return text + "工作区文件保持回退前的状态，没有恢复。"
    return text + f"工作区文件已恢复到那一轮开始前的快照，共 {len(files)} 个文件有改动。"


def _preview(message: UserMessage) -> str:
    flat = " ".join(content_text(message.content).split())
    if len(flat) <= PREVIEW_LIMIT:
        return flat
    return flat[: PREVIEW_LIMIT - 1] + "…"


def change_breakdown(files: Sequence[FileChange]) -> str:
    """``（新增 1 · 删除 2 · 改写 3）``，没有的那一档不出现。"""
    counts = {"added": 0, "deleted": 0, "modified": 0}
    for change in files:
        counts[change.status] += 1
    labels = {"added": "新增", "deleted": "删除", "modified": "改写"}
    parts = [f"{labels[status]} {counts[status]}" for status in ("added", "deleted", "modified")]
    kept = [part for part in parts if not part.endswith(" 0")]
    return f"（{' · '.join(kept)}）" if kept else ""


def _local_minute(timestamp: str) -> str:
    return datetime.fromisoformat(timestamp).astimezone().strftime("%H:%M:%S")


__all__ = [
    "MODE_FLAGS",
    "PREVIEW_LIMIT",
    "RewindError",
    "RewindMode",
    "RewindOutcome",
    "RewindTarget",
    "apply_rewind",
    "build_targets",
    "change_breakdown",
    "file_preview",
    "parse_mode_flags",
]
