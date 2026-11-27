"""检查点：把"模型改了什么"变成可撤销的数据。

## 为什么是影子仓库

撤销要回答两个问题：**改动前是什么样**、**改了什么**。前者是内容，后者是差异。
用一棵自己的 git 树同时解决两者：树的每个节点都是内容哈希，同一份内容只存一次；
两棵树之间的差异由 ``git diff`` 直接给出，不需要自己实现 unified diff。

影子仓库的位置是 ``<session_dir>/<session_id>/snapshots``，``GIT_DIR`` 指向它，
``GIT_WORK_TREE`` 指向工作目录。它**不碰用户自己的** ``.git``：那里的索引、
HEAD、暂存区都不该因为"我想撤销一次编辑"而改变。

## 三个层次，各管一件事

| 层 | 时机 | 记什么 | 谁用 |
|---|---|---|---|
| 基线树 | 会话第一次使用时 | 工作区全部文件的内容树 | ``/diff`` 的起点 |
| 回合树 | 每次用户回合开始与结束 | 这一回合前后的两棵树 | ``/undo``、``/redo`` |
| 文件前像 | 每次 ``write`` / ``edit`` 之前 | 目标文件的内容 blob | 被 ``.gitignore`` 排除的文件 |

第三层不是冗余。``git`` 不跟踪被忽略的文件，而模型完全可能改一个 ``.env.local``：
没有文件前像，撤销会漏掉它。反过来，只有文件前像也不行——``bash`` 可以改任意文件，
根本不会经过工具钩子。

## 回合与撤销栈

一个"回合"是一次 ``prompt`` 到 ``agent_settled`` 的全过程，包含自动重试、溢出恢复
与后续追问。撤销恢复的是**这一回合开始之前**的状态，因此用户看到的粒度是
"我刚才让你做的那件事"，而不是"某一个工具调用"。

撤销栈只压入**真的改了文件**的回合：问一句话不会让 ``/undo`` 空转一次。
新回合产生改动时清空重做栈——文件已经被改成别的样子，把旧状态再"重做"上去
只是在覆盖用户后来的劳动。

## 日志与恢复

回合日志是 ``snapshots/turns.log``，只追加。进程在任何一步被杀掉，日志都能
告诉我们"有一回合开了没合"，下次打开时把它标成 broken：撤销仍然可用（它只需要
``before_tree``），重做不可用（没有可信的结束状态）。压缩、恢复会话、换进程
都不影响这条链——日志与仓库都在磁盘上。

## 失败的方向

- ``write`` / ``edit`` 之前拿不到前像：**拒绝执行**。一次改不动的编辑，好过一次
  撤不回的编辑。
- ``bash`` 之后拿不到结束树：命令已经跑完，副作用已经发生，把它翻成错误只会让
  模型以为命令失败。记录错误、继续，并在 ``/status`` 里说出来。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_ai.utils.clock import Clock, SystemClock
from braid_coding_agent.checkpoint.git import SHADOW_CONFIG, Git, GitError
from braid_coding_agent.session.entries import iso_from_ms

logger = logging.getLogger(__name__)

#: 影子仓库目录名（相对会话目录）。
SNAPSHOTS_DIR: Final[str] = "snapshots"
#: 回合日志文件名（在影子仓库目录里）。故意不用 ``.jsonl`` 后缀：会话目录下按
#: ``*.jsonl`` 扫描的工具会把任何同名文件当成一份会话。
LOG_NAME: Final[str] = "turns.log"
#: 日志格式版本。结构变化时递增，旧日志按读得懂的部分读入。
LOG_VERSION: Final[int] = 1
#: 单个文件进入快照的上限。超过它的文件只记一条跳过说明。
DEFAULT_MAX_FILE_BYTES: Final[int] = 2 * 1024 * 1024
#: ``git checkout-index`` 单批路径数量。避免一次 argv 超过 ARG_MAX。
_CHECKOUT_BATCH: Final[int] = 200

type TurnStatus = Literal["open", "closed", "broken"]
type ChangeStatus = Literal["added", "modified", "deleted"]
type ChangeSource = Literal["tree", "file"]
type SkipReason = Literal["symlink", "hardlink", "too_large", "unreadable"]

#: 会被检查点记录的工具。
FILE_TOOLS: Final[frozenset[str]] = frozenset({"write", "edit"})
SHELL_TOOLS: Final[frozenset[str]] = frozenset({"bash"})


class CheckpointError(RuntimeError):
    """检查点不可用或不一致。调用方要么拒绝这次工具调用，要么关掉检查点。"""


@dataclass(slots=True, frozen=True)
class CheckpointSettings:
    """``[checkpoint]`` 表。"""

    enabled: bool = True
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES
    #: 追加到 ``snapshots/info/exclude`` 的模式，语义同 ``.gitignore``。
    exclude: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class FileChange:
    """一个文件在一次回合里的变化。``before`` / ``after`` 是 blob 哈希，``None`` 表示不存在。"""

    path: str
    status: ChangeStatus
    before: str | None
    after: str | None
    source: ChangeSource = "tree"

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "path": self.path,
            "status": self.status,
            "before": self.before,
            "after": self.after,
            "source": self.source,
        }

    @classmethod
    def from_json(cls, raw: JsonValue) -> FileChange:
        if not isinstance(raw, dict):
            raise CheckpointError("检查点日志里的 changes 条目不是对象")
        path = raw.get("path")
        status = raw.get("status")
        if not isinstance(path, str) or status not in ("added", "modified", "deleted"):
            raise CheckpointError(f"检查点日志里的 changes 条目不完整：{raw!r}")
        before = raw.get("before")
        after = raw.get("after")
        source = raw.get("source")
        return cls(
            path=path,
            status=status,
            before=before if isinstance(before, str) else None,
            after=after if isinstance(after, str) else None,
            source="file" if source == "file" else "tree",
        )


@dataclass(slots=True, frozen=True)
class SkippedFile:
    """没有进入快照的文件与原因。用户在 ``/status`` 里看到它。"""

    path: str
    reason: SkipReason

    def to_json(self) -> dict[str, JsonValue]:
        return {"path": self.path, "reason": self.reason}

    def describe(self) -> str:
        labels = {
            "symlink": "符号链接",
            "hardlink": "硬链接",
            "too_large": "超过大小上限",
            "unreadable": "当前用户读不到",
        }
        return f"{self.path}（{labels[self.reason]}）"


@dataclass(slots=True, frozen=True)
class CheckpointTurn:
    """一个用户回合的文件状态。``before_tree`` 是撤销的目标。"""

    id: str
    sequence: int
    started_at: str
    before_tree: str
    after_tree: str | None = None
    status: TurnStatus = "open"
    finished_at: str | None = None
    changes: tuple[FileChange, ...] = ()
    #: 发起这一回合的用户消息条目 id。会话层在用户消息落盘之后绑定，回退靠它
    #: 把"树上的一句话"与"那一刻的工作区"对起来。
    message_entry_id: str | None = None

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(change.path for change in self.changes)

    def summary(self) -> str:
        """一行给人的说明：``第 2 回合 · 3 个文件 · 10:41``。"""
        return f"第 {self.sequence} 回合 · {len(self.changes)} 个文件 · {self.started_at[11:19]}"


@dataclass(slots=True, frozen=True)
class UndoResult:
    """撤销/重做的结果。``applied=False`` 时 ``message`` 说明为什么。"""

    applied: bool
    message: str
    turn: CheckpointTurn | None = None
    changes: tuple[FileChange, ...] = ()
    undo_depth: int = 0
    redo_depth: int = 0


@dataclass(slots=True, frozen=True)
class SessionDiff:
    """会话基线到当前工作区的差异。"""

    baseline_tree: str
    current_tree: str
    changes: tuple[FileChange, ...]
    patch: str
    truncated: bool = False


@dataclass(slots=True, frozen=True)
class CheckpointStatus:
    """``/status`` 与会话状态查询用的只读快照。"""

    enabled: bool
    repo: str | None
    baseline_tree: str | None
    turns: int
    undoable: int
    redoable: int
    broken: int
    skipped: tuple[SkippedFile, ...]
    last_error: str | None

    def summary(self) -> str:
        if not self.enabled:
            return "检查点未启用"
        undone = f"{self.undoable} 可撤销" if self.undoable else "无可撤销回合"
        redo = f"，{self.redoable} 可重做" if self.redoable else ""
        return f"{self.turns} 个回合 · {undone}{redo}"


@dataclass(slots=True)
class _Draft:
    """日志里一个回合的累积状态。写入前都在这里攒着。"""

    id: str
    sequence: int
    started_at: str
    before_tree: str
    after_tree: str | None = None
    status: TurnStatus = "open"
    finished_at: str | None = None
    changes: dict[str, FileChange] = field(default_factory=dict[str, FileChange])
    #: 这一回合里 ``write`` / ``edit`` 前记下的文件前像：路径 → blob 哈希。
    #: ``None`` 表示调用前这个文件不存在。
    files: dict[str, str | None] = field(default_factory=dict[str, str | None])
    shells: int = 0
    #: 发起这一回合的用户消息条目 id。第一个用户消息落盘时绑定，之后不再改。
    message_entry_id: str | None = None

    def turn(self) -> CheckpointTurn:
        ordered = tuple(self.changes[path] for path in sorted(self.changes))
        return CheckpointTurn(
            id=self.id,
            sequence=self.sequence,
            started_at=self.started_at,
            before_tree=self.before_tree,
            after_tree=self.after_tree,
            status=self.status,
            finished_at=self.finished_at,
            changes=ordered,
            message_entry_id=self.message_entry_id,
        )


class CheckpointStore:
    """一个会话的影子仓库、回合日志与撤销栈。

    构造是纯内存操作；第一次 ``await`` 时才建仓库、读日志、抓基线
    （:meth:`ensure_ready`）。这样组合根可以同步装配它，而所有 I/O 都发生在
    事件循环里。

    :param cwd: 工作目录，也是影子仓库的 ``GIT_WORK_TREE``。
    :param session_dir: 会话目录（``<...>/sessions/--<cwd编码>--``）。
    :param session_id: 会话 id，用作快照子目录名。
    :param git: 可替换的 git 运行器，测试用它指向一个不存在的可执行文件。
    """

    def __init__(
        self,
        *,
        cwd: str,
        session_dir: str,
        session_id: str,
        clock: Clock | None = None,
        settings: CheckpointSettings | None = None,
        git: Git | None = None,
    ) -> None:
        self._cwd = os.path.abspath(cwd)
        self._session_root = os.path.abspath(session_dir)
        self._root = os.path.join(self._session_root, session_id)
        self._repo = os.path.join(self._root, SNAPSHOTS_DIR)
        self._log = os.path.join(self._repo, LOG_NAME)
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._settings = settings if settings is not None else CheckpointSettings()
        self._git = (
            git
            if git is not None
            else Git(
                cwd=self._cwd,
                git_dir=self._repo,
                work_tree=self._cwd,
                config=SHADOW_CONFIG,
            )
        )
        self._ready = False
        self._lock = asyncio.Lock()
        self._turns: list[CheckpointTurn] = []
        self._undo: list[CheckpointTurn] = []
        self._redo: list[CheckpointTurn] = []
        self._draft: _Draft | None = None
        self._pending_shell: dict[str, str] = {}
        self._baseline: str | None = None
        self._skipped: tuple[SkippedFile, ...] = ()
        self._last_error: str | None = None
        self._sequence = 0

    # ------------------------------------------------------------- 只读状态

    @property
    def repo_path(self) -> str:
        """影子仓库目录（``GIT_DIR``）。"""
        return self._repo

    @property
    def log_path(self) -> str:
        """回合日志路径。"""
        return self._log

    @property
    def settings(self) -> CheckpointSettings:
        return self._settings

    @property
    def turns(self) -> tuple[CheckpointTurn, ...]:
        """有、且改动过文件的回合，按时间顺序。没有改动的回合不进这里。"""
        return tuple(turn for turn in self._turns if turn.changes)

    def status(self) -> CheckpointStatus:
        """内存里的只读快照。没初始化过时计数为 0。"""
        changed = self.turns
        return CheckpointStatus(
            enabled=True,
            repo=self._repo if self._ready else None,
            baseline_tree=self._baseline,
            turns=len(changed),
            undoable=len(self._undo),
            redoable=len(self._redo),
            broken=sum(1 for turn in self._turns if turn.status == "broken"),
            skipped=self._skipped,
            last_error=self._last_error,
        )

    # --------------------------------------------------------------- 初始化

    async def ensure_ready(self) -> None:
        """建仓库、读日志、补基线。可重复调用；并发调用只真正执行一次。"""
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            await self._initialize()
            self._ready = True

    async def _initialize(self) -> None:
        os.makedirs(self._root, exist_ok=True)
        self._load_log()
        await self._git.init(exclude=self._exclude_patterns())
        if self._baseline is None:
            self._baseline = await self._capture()
            self._append({"type": "baseline", "tree": self._baseline})
        self._close_open_drafts()

    def _excluded_prefixes(self) -> tuple[str, ...]:
        """工作区里不该进快照的两处：影子仓库自己与会话目录。

        两处都可能落在工作区内部（``--session-dir ./.sessions``，或 ``BRAID_AGENT_DIR``
        指向项目内）。影子仓库不排除，下一次抓取会把上一次的对象库再抓一遍，体积与耗时
        按平方增长；会话目录不排除，``/rewind`` 的整树恢复会把用户自己的会话文件当成
        "目标快照之后新增的文件"删掉——回退一次就丢掉一份会话。

        落在工作区外的路径返回空：``relpath`` 以 ``..`` 开头，不是候选。
        """
        prefixes: list[str] = []
        for path in (self._repo, self._session_root):
            relative = os.path.relpath(path, self._cwd)
            if relative.startswith("..") or os.path.isabs(relative) or relative in (".", ""):
                continue
            prefixes.append(relative.replace(os.sep, "/").rstrip("/") + "/")
        return tuple(prefixes)

    def _exclude_patterns(self) -> tuple[str, ...]:
        """写进 ``info/exclude`` 的模式：用户配置的，加上 :meth:`_excluded_prefixes`。"""
        patterns = list(self._settings.exclude)
        for prefix in self._excluded_prefixes():
            patterns.insert(0, "/" + prefix)
        return tuple(patterns)

    def _load_log(self) -> None:
        """读回回合日志。最后一行截断可以容忍，中间坏行不行。"""
        path = Path(self._log)
        if not path.exists():
            self._append(
                {
                    "type": "checkpoint",
                    "version": LOG_VERSION,
                    "cwd": self._cwd,
                    "createdAt": self._now(),
                }
            )
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        drafts: dict[str, _Draft] = {}
        order: list[str] = []
        cuts: list[int] = []
        for index, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                parsed: JsonValue = json.loads(line)
            except json.JSONDecodeError:
                if index == len(lines) - 1:
                    break  # 写入中途崩溃留下的半行
                raise CheckpointError(f"{self._log} 第 {index + 1} 行不是合法 JSON") from None
            if not isinstance(parsed, dict):
                raise CheckpointError(f"{self._log} 第 {index + 1} 行不是 JSON 对象")
            record: dict[str, JsonValue] = parsed
            kind = record.get("type")
            if kind in ("checkpoint", "shell"):
                continue
            if kind == "baseline":
                tree = record.get("tree")
                if isinstance(tree, str):
                    self._baseline = tree
                continue
            if kind == "turn":
                draft = self._draft_from_json(record)
                drafts[draft.id] = draft
                order.append(draft.id)
                self._sequence = max(self._sequence, draft.sequence)
                continue
            if kind == "turn_end":
                self._apply_turn_end(drafts, record)
                continue
            if kind == "turn_bind":
                self._apply_turn_bind(drafts, record)
                continue
            if kind == "rewind":
                cut = record.get("toSequence")
                if isinstance(cut, int) and not isinstance(cut, bool):
                    cuts.append(cut)
                continue
            if kind == "file":
                self._apply_file(drafts, record)
                continue
            if kind in ("undo", "redo", "clear_redo"):
                continue  # 撤销栈在回合都读完之后统一重放
            raise CheckpointError(f"{self._log} 含未知记录类型 {kind!r}")

        turns = [drafts[key].turn() for key in order]
        for cut in cuts:
            # 回退记录按出现顺序生效：后写的回退只可能落在更晚的回合上，
            # 逐条过滤让"先退到第 3 回合、后退到第 5 回合"两条记录同时成立。
            turns = [turn for turn in turns if turn.sequence < cut]
        self._turns = turns
        for turn in turns:
            if turn.status != "open" and turn.changes:
                self._undo.append(turn)
        self._replay_undo_records(lines, drafts, {turn.id for turn in turns})

    def _draft_from_json(self, record: dict[str, JsonValue]) -> _Draft:
        turn_id = record.get("id")
        sequence = record.get("sequence")
        started = record.get("startedAt")
        before = record.get("beforeTree")
        if (
            not isinstance(turn_id, str)
            or not isinstance(sequence, int)
            or not isinstance(started, str)
            or not isinstance(before, str)
        ):
            raise CheckpointError(f"检查点日志里的 turn 条目不完整：{record!r}")
        return _Draft(id=turn_id, sequence=sequence, started_at=started, before_tree=before)

    def _apply_turn_end(self, drafts: dict[str, _Draft], record: dict[str, JsonValue]) -> None:
        turn_id = record.get("id")
        draft = drafts.get(turn_id) if isinstance(turn_id, str) else None
        if draft is None:
            raise CheckpointError(f"检查点日志里的 turn_end 找不到对应回合：{turn_id!r}")
        after = record.get("afterTree")
        draft.after_tree = after if isinstance(after, str) else None
        finished = record.get("finishedAt")
        draft.finished_at = finished if isinstance(finished, str) else None
        status = record.get("status")
        draft.status = "broken" if status == "broken" else "closed"
        raw_changes = record.get("changes")
        if isinstance(raw_changes, list):
            for item in raw_changes:
                change = FileChange.from_json(item)
                draft.changes[change.path] = change

    def _apply_file(self, drafts: dict[str, _Draft], record: dict[str, JsonValue]) -> None:
        turn_id = record.get("turn")
        draft = drafts.get(turn_id) if isinstance(turn_id, str) else None
        if draft is None:
            raise CheckpointError(f"检查点日志里的 file 记录找不到对应回合：{turn_id!r}")
        path = record.get("path")
        if isinstance(path, str):
            before = record.get("before")
            draft.files.setdefault(path, before if isinstance(before, str) else None)

    def _apply_turn_bind(self, drafts: dict[str, _Draft], record: dict[str, JsonValue]) -> None:
        turn_id = record.get("id")
        draft = drafts.get(turn_id) if isinstance(turn_id, str) else None
        if draft is None:
            raise CheckpointError(f"检查点日志里的 turn_bind 找不到对应回合：{turn_id!r}")
        entry_id = record.get("messageEntryId")
        if isinstance(entry_id, str):
            draft.message_entry_id = entry_id

    def _replay_undo_records(
        self, lines: Sequence[str], drafts: dict[str, _Draft], surviving: set[str]
    ) -> None:
        """按日志顺序重放撤销/重做，恢复两个栈的形状。

        ``surviving`` 是被回退丢弃之后仍成立的回合 id。日志是只追加的：被回退掉的回合
        的撤销记录还躺在文件里，重放时跳过它们；仍在的回合顺序对不上才算真实损坏。
        """
        for line in lines:
            if not line.strip():
                continue
            try:
                parsed: JsonValue = json.loads(line)
            except json.JSONDecodeError:
                break
            if not isinstance(parsed, dict):
                continue
            record: dict[str, JsonValue] = parsed
            kind = record.get("type")
            if kind == "clear_redo":
                self._redo.clear()
                continue
            if kind not in ("undo", "redo"):
                continue
            turn_id = record.get("turn")
            if not isinstance(turn_id, str) or turn_id not in drafts:
                continue
            if turn_id not in surviving:
                continue
            turn = drafts[turn_id].turn()
            if kind == "undo":
                if not self._undo or self._undo[-1].id != turn.id:
                    raise CheckpointError(f"{self._log} 的撤销记录与回合顺序不一致：{turn.id}")
                self._undo.pop()
                self._redo.append(turn)
            else:
                if not self._redo or self._redo[-1].id != turn.id:
                    raise CheckpointError(f"{self._log} 的重做记录与回合顺序不一致：{turn.id}")
                self._redo.pop()
                self._undo.append(turn)

    def _close_open_drafts(self) -> None:
        """把上次进程留下的"开了没合"的回合标成 broken。

        撤销只需要 ``before_tree``，所以它照样可用；重做需要一个可信的结束状态，
        而那个状态从来没有被记录过。
        """
        for index, turn in enumerate(self._turns):
            if turn.status != "open":
                continue
            broken = CheckpointTurn(
                id=turn.id,
                sequence=turn.sequence,
                started_at=turn.started_at,
                before_tree=turn.before_tree,
                after_tree=None,
                status="broken",
                finished_at=None,
                changes=turn.changes,
                message_entry_id=turn.message_entry_id,
            )
            self._turns[index] = broken
            # 中断的回合没有改动清单，但它的起点的可信的：撤销就是"回到那一刻"。
            # 没有可信的结束状态，所以它只能被撤销，不能被重做。
            self._undo.append(broken)
            self._append(
                {
                    "type": "turn_end",
                    "id": turn.id,
                    "afterTree": None,
                    "status": "broken",
                    "finishedAt": None,
                    "changes": [change.to_json() for change in broken.changes],
                }
            )

    # ------------------------------------------------------------- 回合边界

    async def begin_turn(self) -> CheckpointTurn:
        """记下回合起点。已有一个打开的回合时直接失败——嵌套回合没有定义好的语义。"""
        await self.ensure_ready()
        async with self._lock:
            if self._draft is not None:
                raise CheckpointError(f"回合 {self._draft.id} 还没结束，不能开启新回合")
            before = await self._capture()
            self._sequence += 1
            draft = _Draft(
                id=f"t{self._sequence}",
                sequence=self._sequence,
                started_at=self._now(),
                before_tree=before,
            )
            self._draft = draft
            self._pending_shell.clear()
            self._append(
                {
                    "type": "turn",
                    "id": draft.id,
                    "sequence": draft.sequence,
                    "startedAt": draft.started_at,
                    "beforeTree": draft.before_tree,
                }
            )
            return draft.turn()

    async def end_turn(self) -> CheckpointTurn | None:
        """合上回合，算出改动。没有改动就不进撤销栈。"""
        if self._draft is None:
            return None
        await self.ensure_ready()
        async with self._lock:
            draft = self._draft
            self._draft = None
            self._pending_shell.clear()
            try:
                after = await self._capture()
                changes = await self._collect_changes(draft, after)
                status: TurnStatus = "closed"
            except (CheckpointError, GitError, OSError) as error:
                # 命令已经执行完，副作用已经发生。把这里翻成异常只会让调用方以为
                # 工具失败；记下来，交给 /status 说明。
                logger.warning("检查点：回合 %s 结束快照失败：%s", draft.id, error)
                self._last_error = str(error)
                after = None
                changes = self._changes_from_records(draft)
                status = "broken"
            draft.after_tree = after
            draft.finished_at = self._now()
            draft.status = status
            for change in changes:
                draft.changes[change.path] = change
            turn = draft.turn()
            self._append(
                {
                    "type": "turn_end",
                    "id": turn.id,
                    "afterTree": turn.after_tree,
                    "status": turn.status,
                    "finishedAt": turn.finished_at,
                    "changes": [change.to_json() for change in turn.changes],
                }
            )
            self._turns.append(turn)
            if turn.changes:
                self._undo.append(turn)
                if self._redo:
                    self._redo.clear()
                    self._append({"type": "clear_redo"})
            return turn

    # --------------------------------------------------------- 工具前像记录

    async def bind_message(self, entry_id: str) -> None:
        """把当前打开的回合与发起它的用户消息条目绑定。

        只在第一个用户消息上生效：一次回合里后续还可能有 steering 追加的用户消息，
        回退要回到的是"这个回合从哪一句开始的"。
        """
        async with self._lock:
            draft = self._draft
            if draft is None or draft.message_entry_id is not None:
                return
            draft.message_entry_id = entry_id
            self._append({"type": "turn_bind", "id": draft.id, "messageEntryId": entry_id})

    def turn_for_message(self, entry_id: str) -> CheckpointTurn | None:
        """发起这个用户消息条目的回合。没有绑定过（或回合被回退丢弃）时返回 ``None``。"""
        for turn in self._turns:
            if turn.message_entry_id == entry_id:
                return turn
        return None

    async def record_file(self, path: str, signal: CancelToken | None = None) -> None:
        """在 ``write`` / ``edit`` 之前记下目标文件的内容。

        工作目录之外的文件也能记：树装不下它，但"路径 → 内容"这一层与前像无关，
        用绝对路径同样能写回。这样权限引擎批准过的跨目录编辑不会因为检查点被拒。

        :raises CheckpointError: 文件存在但读不出来。调用方据此拒绝这次工具调用。
        """
        if self._draft is None:
            return
        await self.ensure_ready()
        async with self._lock:
            draft = self._draft
            assert draft is not None
            relative, absolute = self._classify(path)
            recorded = relative if relative is not None else absolute.replace(os.sep, "/")
            if recorded in draft.files:
                return  # 同一回合里第二次改同一个文件：第一次的前像才是撤销目标
            if os.path.islink(absolute):
                # 链接不进快照：``git`` 记的是链接目标，写回时会把链接变成普通文件。
                self._skipped = (*self._skipped, SkippedFile(path=recorded, reason="symlink"))
                return
            try:
                data = await asyncio.to_thread(_read_bytes, absolute)
            except FileNotFoundError:
                before = None
            except OSError as error:
                raise CheckpointError(
                    f"检查点无法读取 {recorded}：{error}；这次改动没有被记录，因此不能撤销"
                ) from error
            else:
                if len(data) > self._settings.max_file_bytes:
                    self._skipped = (*self._skipped, SkippedFile(path=recorded, reason="too_large"))
                    return
                before = await self._hash_object(data, signal)
            draft.files[recorded] = before
            self._append({"type": "file", "turn": draft.id, "path": recorded, "before": before})

    # ------------------------------------------------------------ 工具钩子

    async def before_tool(
        self,
        tool_call_id: str,
        tool_name: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None = None,
    ) -> None:
        """工具执行前：``write`` / ``edit`` 记文件前像，``bash`` 记工作区状态。"""
        if self._draft is None:
            return
        if tool_name in FILE_TOOLS:
            path = args.get("path")
            if isinstance(path, str) and path.strip():
                await self.record_file(path, signal)
            return
        if tool_name not in SHELL_TOOLS:
            return
        await self.ensure_ready()
        async with self._lock:
            try:
                self._pending_shell[tool_call_id] = await self._capture()
            except (GitError, OSError) as error:
                # 命令还没跑，前像丢了只影响"这条命令改了什么"的归属；
                # 回合级的前像仍然在，撤销本身不受影响。
                logger.warning("检查点：bash 前快照失败：%s", error)
                self._last_error = str(error)

    async def after_tool(
        self,
        tool_call_id: str,
        tool_name: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None = None,
    ) -> None:
        """工具执行后：把 ``bash`` 造成的改动记进当前回合。"""
        del args, signal
        if tool_name not in SHELL_TOOLS:
            return
        before = self._pending_shell.pop(tool_call_id, None)
        if before is None or self._draft is None:
            return
        await self.ensure_ready()
        async with self._lock:
            draft = self._draft
            assert draft is not None
            try:
                after = await self._capture()
                changes = await self._diff_trees(before, after)
            except (GitError, OSError) as error:
                logger.warning("检查点：bash 后快照失败：%s", error)
                self._last_error = str(error)
                return
            draft.shells += 1
            for change in changes:
                draft.changes.setdefault(change.path, change)
            self._append(
                {
                    "type": "shell",
                    "turn": draft.id,
                    "toolCallId": tool_call_id,
                    "beforeTree": before,
                    "afterTree": after,
                    "changes": [change.to_json() for change in changes],
                }
            )

    # --------------------------------------------------------------- 撤销

    async def undo(self) -> UndoResult:
        """恢复最近一次有改动的回合之前的文件状态。"""
        await self.ensure_ready()
        async with self._lock:
            if not self._undo:
                return UndoResult(
                    applied=False,
                    message="没有可撤销的回合：本次会话还没有改过文件",
                    undo_depth=0,
                    redo_depth=len(self._redo),
                )
            turn = self._undo.pop()
            changes = await self._restore(turn.before_tree, turn)
            self._redo.append(turn)
            self._append({"type": "undo", "turn": turn.id, "at": self._now()})
            return UndoResult(
                applied=True,
                message=f"已撤销{turn.summary()}",
                turn=turn,
                changes=changes,
                undo_depth=len(self._undo),
                redo_depth=len(self._redo),
            )

    async def redo(self) -> UndoResult:
        """重新应用最近一次被撤销的回合。"""
        await self.ensure_ready()
        async with self._lock:
            if not self._redo:
                return UndoResult(
                    applied=False,
                    message="没有可重做的回合：撤销之后还没有新的改动",
                    undo_depth=len(self._undo),
                    redo_depth=0,
                )
            turn = self._redo.pop()
            if turn.after_tree is None:
                self._undo.append(turn)
                return UndoResult(
                    applied=False,
                    message=(
                        f"第 {turn.sequence} 回合结束时进程中断，没有记录结束状态，无法重做；"
                        "文件保持现状"
                    ),
                    turn=turn,
                    undo_depth=len(self._undo),
                    redo_depth=len(self._redo),
                )
            changes = await self._restore(turn.after_tree, turn, reverse=True)
            self._undo.append(turn)
            self._append({"type": "redo", "turn": turn.id, "at": self._now()})
            return UndoResult(
                applied=True,
                message=f"已重做{turn.summary()}",
                turn=turn,
                changes=changes,
                undo_depth=len(self._undo),
                redo_depth=len(self._redo),
            )

    # ---------------------------------------------------------------- 差异

    async def diff(self, *, max_lines: int = 0) -> SessionDiff:
        """会话基线 → 当前工作区的差异。``max_lines`` 为 0 表示不截断。"""
        await self.ensure_ready()
        async with self._lock:
            assert self._baseline is not None
            current = await self._capture()
            changes = await self._diff_trees(self._baseline, current)
            patch = ""
            if changes:
                patch = await self._git.out("diff", "--no-color", self._baseline, current, "--")
            lines = patch.splitlines()
            truncated = bool(max_lines) and len(lines) > max_lines
            if truncated:
                patch = "\n".join(lines[:max_lines])
            return SessionDiff(
                baseline_tree=self._baseline,
                current_tree=current,
                changes=changes,
                patch=patch,
                truncated=truncated,
            )

    async def capture(self) -> str:
        """抓一次工作区快照，返回树哈希。"""
        await self.ensure_ready()
        async with self._lock:
            return await self._capture()

    async def changes_to(self, tree: str) -> tuple[FileChange, ...]:
        """当前工作区 → ``tree`` 的文件改动。回退前的确认清单用它。

        方向是"恢复到那棵树会做什么"：``added`` 表示这个文件会被创建，``deleted``
        表示会被删除，``modified`` 表示会被改写。用户看到的清单应当是动作，而不是
        "这些文件在树里是什么状态"。
        """
        await self.ensure_ready()
        async with self._lock:
            current = await self._capture()
            if current == tree:
                return ()
            return await self._diff_trees(current, tree)

    async def restore_to(self, tree: str) -> tuple[FileChange, ...]:
        """把整个工作区恢复成 ``tree``，返回被改动的文件。

        与 :meth:`undo` 的差别是范围：``undo`` 只碰那一个回合改过的路径，``restore_to``
        做整树恢复，会删掉这棵树之后新增的文件。那是"回到过去"的语义，因此调用方必须
        先把 :meth:`changes_to` 的结果给用户看过。
        """
        await self.ensure_ready()
        async with self._lock:
            return await self._restore_tree(tree)

    async def truncate_from(self, sequence: int) -> None:
        """丢弃 ``sequence`` 及之后的回合，并把这次截断写进日志。

        回退之后这些回合的起点与终点都不再是工作区的事实。留着它们，下一次
        ``/undo`` 会把用户刚退回去的改动又"撤销"一遍，方向正好相反。

        :raises CheckpointError: 当前还开着一个回合（运行中不能截断历史）。
        """
        if self._draft is not None:
            raise CheckpointError(f"回合 {self._draft.id} 还没结束，不能截断回合记录")
        async with self._lock:
            self._turns = [turn for turn in self._turns if turn.sequence < sequence]
            self._undo = [turn for turn in self._undo if turn.sequence < sequence]
            self._redo.clear()
            self._append({"type": "rewind", "toSequence": sequence, "at": self._now()})

    async def list_tree(self, tree: str) -> tuple[str, ...]:
        """一棵树里的全部路径（相对工作目录，posix 写法）。"""
        raw = await self._git.run("ls-tree", "-r", "-z", "--name-only", tree)
        if not raw.ok:
            raise CheckpointError(
                f"读取快照树失败（{tree}）：{raw.error_text.strip() or raw.text.strip()}"
            )
        return tuple(os.fsdecode(chunk) for chunk in raw.content.split(b"\0") if chunk)

    # ------------------------------------------------------------- 内部实现

    def _now(self) -> str:
        return iso_from_ms(self._clock.now_ms())

    def _append(self, record: dict[str, JsonValue]) -> None:
        """追加一行日志并落盘。检查点日志丢了就等于撤销历史丢了。"""
        os.makedirs(self._repo, exist_ok=True)
        with open(self._log, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

    def _classify(self, path: str) -> tuple[str | None, str]:
        """工具给的路径 → (相对工作目录的 posix 路径, 绝对路径)。

        相对路径返回 ``None`` 表示它落在工作目录之外：树装不下它。
        """
        absolute = os.path.abspath(path if os.path.isabs(path) else os.path.join(self._cwd, path))
        relative = os.path.relpath(absolute, self._cwd)
        if relative == ".." or relative.startswith(".." + os.sep):
            return None, absolute
        return relative.replace(os.sep, "/"), absolute

    async def _capture(self) -> str:
        """把工作区写进树，返回树哈希。

        三步：列出候选（跟随 ``.gitignore`` 与本仓库的 ``info/exclude``）→ 过滤掉
        符号链接、硬链接、超大文件与被排除的目录 → 分两条命令更新索引（删除消失的、
        加入留下的）。

        被排除的目录（影子仓库自己、会话目录）里的路径要从索引里摘掉，而不只是跳过：
        ``info/exclude`` 只管未跟踪的文件，上一版实现抓进去的路径仍然留在索引里，
        只跳过不删除的话它们照样会出现在树上。
        """
        candidates = await self._list_candidates()
        prefixes = self._excluded_prefixes()
        excluded = [
            path for path in candidates if any(path.startswith(prefix) for prefix in prefixes)
        ]
        if excluded:
            await self._remove_from_index(excluded)
            excluded_set = set(excluded)
            candidates = [path for path in candidates if path not in excluded_set]
        keep: list[str] = []
        stale: list[str] = []
        skipped: list[SkippedFile] = []
        for relative in candidates:
            absolute = os.path.join(self._cwd, relative)
            try:
                info = os.lstat(absolute)
            except FileNotFoundError:
                stale.append(relative)
                continue
            if stat.S_ISLNK(info.st_mode):
                skipped.append(SkippedFile(path=relative, reason="symlink"))
                stale.append(relative)
                continue
            if info.st_nlink > 1:
                skipped.append(SkippedFile(path=relative, reason="hardlink"))
                stale.append(relative)
                continue
            if info.st_size > self._settings.max_file_bytes:
                skipped.append(SkippedFile(path=relative, reason="too_large"))
                stale.append(relative)
                continue
            # 读不到的文件直接跳过：``git add`` 是整批失败，一个 0600 的别人的文件
            # 会让整次快照失败，进而让每个回合的起点都抓不到。
            if not os.access(absolute, os.R_OK):
                skipped.append(SkippedFile(path=relative, reason="unreadable"))
                stale.append(relative)
                continue
            keep.append(relative)
        self._skipped = tuple(skipped)
        if stale:
            await self._remove_from_index(stale)
        if keep:
            await self._stage(keep)
        tree = await self._git.out("write-tree")
        return tree

    async def _list_candidates(self) -> list[str]:
        raw = await self._git.run("ls-files", "-z", "--cached", "--others", "--exclude-standard")
        if not raw.ok:
            raise CheckpointError(
                f"检查点无法列出工作区文件：{raw.error_text.strip() or raw.text.strip()}"
            )
        return [os.fsdecode(chunk) for chunk in raw.content.split(b"\0") if chunk]

    async def _remove_from_index(self, paths: Sequence[str]) -> None:
        stdin = b"".join(os.fsencode(path) + b"\0" for path in paths)
        await self._git.out(
            "rm",
            "--cached",
            "--ignore-unmatch",
            "-q",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            stdin=stdin,
        )

    async def _stage(self, paths: Sequence[str]) -> None:
        stdin = b"".join(os.fsencode(path) + b"\0" for path in paths)
        await self._git.out("add", "--pathspec-from-file=-", "--pathspec-file-nul", stdin=stdin)

    async def _hash_object(self, data: bytes, signal: CancelToken | None) -> str:
        return await self._git.out("hash-object", "-w", "--stdin", stdin=data, signal=signal)

    async def _read_blob(self, blob: str) -> bytes:
        result = await self._git.run("cat-file", "blob", blob)
        if not result.ok:
            raise CheckpointError(
                f"读取快照内容失败（{blob}）：{result.error_text.strip() or result.text.strip()}"
            )
        return result.content

    async def _diff_trees(self, before: str, after: str) -> tuple[FileChange, ...]:
        """两棵树之间的文件级差异。顺序按路径排序，输出稳定。"""
        if before == after:
            return ()
        raw = await self._git.run("diff", "--name-status", "-z", before, after, "--")
        if not raw.ok:
            raise CheckpointError(f"比较快照失败：{raw.error_text.strip() or raw.text.strip()}")
        fields = [os.fsdecode(chunk) for chunk in raw.content.split(b"\0") if chunk]
        changes: dict[str, FileChange] = {}
        index = 0
        while index + 1 < len(fields):
            code = fields[index]
            path = fields[index + 1]
            index += 2
            if code.startswith("D"):
                status: ChangeStatus = "deleted"
            elif code.startswith("A"):
                status = "added"
            else:
                status = "modified"
            changes[path] = FileChange(
                path=path,
                status=status,
                before=await self._blob_at(before, path),
                after=await self._blob_at(after, path),
            )
        return tuple(changes[path] for path in sorted(changes))

    async def _blob_at(self, tree: str, path: str) -> str | None:
        raw = await self._git.run("ls-tree", "-z", tree, "--", path)
        if not raw.ok:
            raise CheckpointError(
                f"读取快照条目失败（{tree}:{path}）：{raw.error_text.strip() or raw.text.strip()}"
            )
        text = raw.content.decode("utf-8", errors="replace")
        if not text.strip():
            return None
        # 形状：``<mode> <type> <hash>\t<path>\0``
        head, _, _ = text.partition("\t")
        parts = head.split()
        return parts[2] if len(parts) >= 3 else None

    async def _collect_changes(self, draft: _Draft, after: str) -> tuple[FileChange, ...]:
        """回合改动 = 树差异 + 树看不见的被忽略文件。"""
        tree_changes = await self._diff_trees(draft.before_tree, after)
        covered = {change.path for change in tree_changes}
        merged: dict[str, FileChange] = {change.path: change for change in tree_changes}
        for path, before in sorted(draft.files.items()):
            if path in covered:
                continue
            after_blob = await self._hash_path(path)
            if before == after_blob:
                continue
            status: ChangeStatus = (
                "added" if before is None else "deleted" if after_blob is None else "modified"
            )
            merged[path] = FileChange(
                path=path,
                status=status,
                before=before,
                after=after_blob,
                source="file",
            )
        return tuple(merged[path] for path in sorted(merged))

    def _changes_from_records(self, draft: _Draft) -> tuple[FileChange, ...]:
        """快照失败时的退路：用已经记下的命令与文件记录拼出改动清单。"""
        merged = dict(draft.changes)
        for path, before in sorted(draft.files.items()):
            merged.setdefault(
                path,
                FileChange(
                    path=path,
                    status="modified",
                    before=before,
                    after=None,
                    source="file",
                ),
            )
        return tuple(merged[path] for path in sorted(merged))

    async def _hash_path(self, path: str) -> str | None:
        absolute = os.path.join(self._cwd, path)
        try:
            data = await asyncio.to_thread(_read_bytes, absolute)
        except FileNotFoundError:
            return None
        return await self._hash_object(data, None)

    async def _restore(
        self,
        target: str,
        turn: CheckpointTurn,
        *,
        reverse: bool = False,
    ) -> tuple[FileChange, ...]:
        """把这一回合改动过的文件恢复成 ``target`` 那棵树里的样子。

        只碰 ``turn.changes`` 里的路径，不做整树覆盖。整树覆盖会把"这一回合之后
        别的进程新建的文件"也删掉——两个会话同时改一个仓库时，一次撤销会顺手抹掉
        另一个会话的成果。撤销属于"改回去"，不属于"回到过去"。

        例外是**没有改动清单的中断回合**：进程死在半路，我们只知道起点树。那时
        按整棵树恢复（:meth:`_restore_tree`），否则撤销什么都不会发生。
        """
        if not turn.changes:
            return await self._restore_tree(target)
        restored: list[FileChange] = []
        tree_changes = [change for change in turn.changes if change.source == "tree"]
        if tree_changes:
            await self._git.out("read-tree", target)
            writes: list[str] = []
            for change in tree_changes:
                blob = change.after if reverse else change.before
                absolute = os.path.join(self._cwd, change.path)
                if blob is None:
                    if os.path.lexists(absolute):
                        await asyncio.to_thread(_remove_file, absolute)
                else:
                    writes.append(change.path)
                restored.append(change)
            for start in range(0, len(writes), _CHECKOUT_BATCH):
                batch = writes[start : start + _CHECKOUT_BATCH]
                await self._git.out("checkout-index", "-f", "--", *batch)
        await self._restore_file_records(turn, reverse=reverse)
        return tuple(restored) + tuple(change for change in turn.changes if change.source == "file")

    async def _restore_tree(self, target: str) -> tuple[FileChange, ...]:
        """整树恢复：唯一给"没有改动清单"的中断回合用的路径。"""
        current = await self._capture()
        if current == target:
            return ()
        changes = await self._diff_trees(current, target)
        # 这一轮抓取里被跳过的路径（符号链接、硬链接、超大文件）绝不能被"恢复"
        # 顺手删掉：它们不在树里，不代表它们不该存在。
        protected = {item.path for item in self._skipped}
        removals = [
            change.path
            for change in changes
            if change.status == "deleted" and change.path not in protected
        ]
        for path in removals:
            absolute = os.path.join(self._cwd, path)
            if os.path.lexists(absolute):
                await asyncio.to_thread(_remove_file, absolute)
        await self._git.out("read-tree", target)
        writes = [
            change.path
            for change in changes
            if change.status != "deleted" and change.path not in protected
        ]
        for start in range(0, len(writes), _CHECKOUT_BATCH):
            batch = writes[start : start + _CHECKOUT_BATCH]
            await self._git.out("checkout-index", "-f", "--", *batch)
        return changes

    async def _restore_file_records(self, turn: CheckpointTurn, *, reverse: bool) -> None:
        """被 ``.gitignore`` 排除的文件不在树里，只能按前像逐个写回。"""
        for change in turn.changes:
            if change.source != "file":
                continue
            blob = change.after if reverse else change.before
            absolute = os.path.join(self._cwd, change.path)
            if blob is None:
                if os.path.lexists(absolute):
                    await asyncio.to_thread(_remove_file, absolute)
                continue
            data = await self._read_blob(blob)
            parent = os.path.dirname(absolute)
            if parent:
                os.makedirs(parent, exist_ok=True)
            await asyncio.to_thread(_write_bytes, absolute, data)


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _write_bytes(path: str, data: bytes) -> None:
    with open(path, "wb") as handle:
        handle.write(data)


def _remove_file(path: str) -> None:
    os.remove(path)


__all__ = [
    "DEFAULT_MAX_FILE_BYTES",
    "FILE_TOOLS",
    "LOG_NAME",
    "LOG_VERSION",
    "SHELL_TOOLS",
    "SNAPSHOTS_DIR",
    "ChangeSource",
    "ChangeStatus",
    "CheckpointError",
    "CheckpointSettings",
    "CheckpointStatus",
    "CheckpointStore",
    "CheckpointTurn",
    "FileChange",
    "SessionDiff",
    "SkipReason",
    "SkippedFile",
    "TurnStatus",
    "UndoResult",
]
