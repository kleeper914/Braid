"""SessionManager：追加式会话树的持久化、分支与恢复。

核心模型：

- 文件是 **JSONL**：第一行 session 头，之后每行一个条目；条目靠 ``id``/``parentId``
  连成树。文件本身就是事实来源，内存里只多维护一个"当前叶子"指针。
- **追加只写一行**：新条目是当前叶子的孩子；文件已存在时 append，未创建时
  （还没有 user/assistant 消息）连文件都不落盘——只加了模型/思考级别就关掉的
  会话不会留下垃圾文件。
- **崩溃安全**：写坏的最后半行在加载时被忽略并补换行修复；已终止的坏行抛
  :class:`SessionFormatError`——静默跳过等于悄悄丢历史。
- **分支**：:meth:`SessionManager.move_to` 把叶子拨回早前条目，下次追加自然长出新
  分支；旧分支原样保留。:meth:`SessionManager.fork` / :meth:`SessionManager.clone`
  把一条路径复制成新文件（返回新对象，原会话不动）。
- **跨进程独占**：一个会话文件同一时刻只允许一个写入者。锁在
  :meth:`SessionManager.open` 读文件之前、以及第一次真正落盘之前取得，
  ``release_lock()`` 或进程退出时释放；第二个持有者拿到
  :class:`~braid_coding_agent.session.lock.SessionLockedError` 而不是写坏文件。
- **上下文是投影**：发给模型的消息由 :mod:`braid_coding_agent.session.projection`
  从树上现算，压缩/编辑都不改原始条目。

可注入项：时钟（:class:`braid_ai.Clock`，条目时间戳）、条目 id 工厂、会话 id 工厂。
测试用 ``FakeClock`` 和计数器工厂得到完全确定的时间戳与 id。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from io import TextIOWrapper
from pathlib import Path
from typing import Final

from braid_ai.transcript import get_current_system_message
from braid_ai.types import (
    AssistantMessage,
    JsonValue,
    SystemMessage,
    TextContent,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from braid_ai.utils.clock import Clock, SystemClock
from braid_coding_agent.session import projection
from braid_coding_agent.session.entries import (
    CURRENT_SESSION_VERSION,
    BranchSummaryEntry,
    BranchSummaryMessage,
    CompactionEntry,
    CompactionSummaryMessage,
    ContextEditEntry,
    ContextReplacement,
    CustomEntry,
    CustomMessageEntry,
    FileEntry,
    LabelEntry,
    ModelChangeEntry,
    ProjectedMessage,
    SessionEntry,
    SessionFormatError,
    SessionHeader,
    SessionInfoEntry,
    SessionMessageEntry,
    StorableMessage,
    TextImageContent,
    ThinkingLevelChangeEntry,
    UnknownEntry,
    UsageEntry,
    entry_from_wire,
    entry_to_wire,
    iso_from_ms,
    ms_from_iso,
)
from braid_coding_agent.session.lock import SessionFileLock
from braid_coding_agent.session.projection import (
    UNSET,
    LeafArg,
    SessionContext,
    SessionProjection,
)

_SESSION_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$"
)

#: 8 位短 id 的重试上限；碰撞 100 次后退回完整 uuid。
_ID_ATTEMPTS: Final[int] = 100


def assert_valid_session_id(session_id: str) -> None:
    """会话 id 用于文件名，只能包含字母、数字与 ``-_.``，且以字母数字开头结尾。"""
    if not _SESSION_ID_PATTERN.fullmatch(session_id):
        raise ValueError(
            f"非法会话 id: {session_id!r}；只允许字母、数字、'-'、'_'、'.'，且以字母或数字开头结尾"
        )


def default_session_dir(cwd: str, agent_dir: str | None = None) -> str:
    """按 cwd 编码出默认会话目录：``<agent_dir>/sessions/--<safe-path>--``。

    去掉前导分隔符，把 ``/``、``\\``、``:`` 都换成 ``-``。
    目录不存在时顺带创建。
    """
    resolved_cwd = os.path.abspath(cwd)
    base = agent_dir if agent_dir is not None else str(Path.home() / ".braid")
    safe_path = "--" + re.sub(r"[/\\:]", "-", resolved_cwd.lstrip("/\\")) + "--"
    session_dir = os.path.join(os.path.abspath(base), "sessions", safe_path)
    os.makedirs(session_dir, exist_ok=True)
    return session_dir


def _unique_id(existing: set[str], factory: Callable[[], str]) -> str:
    for _ in range(_ID_ATTEMPTS):
        candidate = factory()
        if candidate not in existing:
            return candidate
    return uuid.uuid4().hex


def _is_valid_header(data: Mapping[str, JsonValue]) -> bool:
    return isinstance(data.get("id"), str) and data.get("type") == "session"


def load_entries_from_file(path: str) -> list[dict[str, JsonValue]]:
    """读入 JSONL 会话文件，返回 raw 条目列表（头在首位）。

    崩溃语义：

    - **最后一行 JSON 不完整**（写入中途崩溃，行没有换行符结尾）→ 忽略，并补一个
      换行符修复文件，让下次追加从新行开始；
    - **已终止的坏行**（有换行符结尾却不是合法 JSON 对象）→ 抛
      :class:`SessionFormatError`：能写完整一行说明不是截断，是真实损坏；
    - 首个条目不是合法 session 头 → 返回空列表，由调用方决定报错还是初始化。
    """
    resolved = os.path.abspath(path)
    if not os.path.exists(resolved):
        return []
    with open(resolved, encoding="utf-8") as handle:
        content = handle.read()

    entries: list[dict[str, JsonValue]] = []
    lines = content.split("\n")
    ends_with_newline = content.endswith("\n")
    last_index = len(lines) - 1
    needs_repair = False
    for line_number, line in enumerate(lines):
        is_tail = line_number == last_index and not ends_with_newline
        if not line.strip():
            continue
        try:
            parsed: JsonValue = json.loads(line)
        except json.JSONDecodeError:
            if is_tail:
                # 写入中途崩溃留下的半行：忽略内容，稍后补换行修复。
                needs_repair = True
                continue
            raise SessionFormatError(f"{resolved} 第 {line_number + 1} 行不是合法 JSON") from None
        if is_tail and not isinstance(parsed, dict):
            needs_repair = True
            continue
        if not isinstance(parsed, dict):
            raise SessionFormatError(f"{resolved} 第 {line_number + 1} 行不是 JSON 对象")
        entries.append(parsed)

    if entries and not _is_valid_header(entries[0]):
        return []
    if needs_repair:
        with open(resolved, "a", encoding="utf-8", newline="\n") as handle:
            handle.write("\n")
    return entries


# --------------------------------------------------------------------- 迁移


def migrate_session_entries(entries: list[dict[str, JsonValue]]) -> bool:
    """把 raw 条目迁到当前版本（原地修改）。返回是否发生了迁移。

    - v1 → v2：给每个条目分配 id/parentId，串成链；compaction 的
      ``firstKeptEntryIndex`` 换算成 ``firstKeptEntryId``；
    - v2 → v3：message 里的 ``hookMessage`` 角色更名为 ``custom``。
    """
    header = next((entry for entry in entries if entry.get("type") == "session"), None)
    raw_version = header.get("version") if header is not None else None
    version = (
        raw_version if isinstance(raw_version, int) and not isinstance(raw_version, bool) else 1
    )
    if version >= CURRENT_SESSION_VERSION:
        return False
    if version < 2:
        _migrate_v1_to_v2(entries)
    if version < 3:
        _migrate_v2_to_v3(entries)
    return True


def _migrate_v1_to_v2(entries: list[dict[str, JsonValue]]) -> None:
    ids: set[str] = set()
    prev_id: str | None = None
    for entry in entries:
        if entry.get("type") == "session":
            entry["version"] = 2
            continue
        entry_id = _unique_id(ids, lambda: uuid.uuid4().hex[:8])
        entry["id"] = entry_id
        entry["parentId"] = prev_id
        prev_id = entry_id
        if entry.get("type") == "compaction":
            index = entry.get("firstKeptEntryIndex")
            if isinstance(index, int) and not isinstance(index, bool):
                target = entries[index] if 0 <= index < len(entries) else None
                if target is not None and target.get("type") != "session":
                    target_id = target.get("id")
                    if isinstance(target_id, str):
                        entry["firstKeptEntryId"] = target_id
                entry.pop("firstKeptEntryIndex", None)


def _migrate_v2_to_v3(entries: list[dict[str, JsonValue]]) -> None:
    for entry in entries:
        if entry.get("type") == "session":
            entry["version"] = 3
            continue
        if entry.get("type") == "message":
            message = entry.get("message")
            if isinstance(message, dict) and message.get("role") == "hookMessage":
                message["role"] = "custom"


# ------------------------------------------------------------------ 树节点


def _empty_children() -> list[SessionTreeNode]:
    """default_factory 的自引用写法：类体内 ``list[SessionTreeNode]`` 会在运行时
    触发 NameError，而裸 ``list`` 在 strict 模式下推断为 list[Unknown]。"""
    return []


@dataclass(slots=True)
class SessionTreeNode:
    """getTree() 的节点：条目 + 孩子 + 解析后的 label（防御性副本）。"""

    entry: SessionEntry
    children: list[SessionTreeNode] = field(default_factory=_empty_children)
    label: str | None = None
    label_timestamp: str | None = None


# --------------------------------------------------------------- SessionManager


class SessionManager:
    """追加式会话树。用 :meth:`create` / :meth:`open` / :meth:`in_memory` 构造。

    会话条目有 id/parentId，构成一棵树；"当前叶子"指针标记当前位置，追加在叶子
    之后长出孩子。分支 = 把叶子拨回早前条目；历史条目永远不被修改或删除。
    """

    def __init__(
        self,
        *,
        cwd: str,
        session_dir: str,
        persist: bool,
        session_file: str | None = None,
        preloaded_entries: Sequence[FileEntry | dict[str, JsonValue]] | None = None,
        session_id: str | None = None,
        parent_session: str | None = None,
        clock: Clock | None = None,
        entry_id_factory: Callable[[], str] | None = None,
        session_id_factory: Callable[[], str] | None = None,
        fsync: bool = True,
        lock: SessionFileLock | None = None,
    ) -> None:
        """内部构造器：外部代码请用 :meth:`create` / :meth:`open` / :meth:`in_memory`。

        ``lock`` 是 :meth:`open` 已经取到的锁（它必须早于读文件），其余路径不传。
        """
        self._cwd = os.path.abspath(cwd)
        self._session_dir = os.path.abspath(session_dir)
        self._persist = persist
        self._fsync = fsync
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._entry_id_factory: Callable[[], str] = entry_id_factory or (
            lambda: uuid.uuid4().hex[:8]
        )
        self._session_id_factory: Callable[[], str] = session_id_factory or (
            lambda: str(uuid.uuid4())
        )
        self._file_entries: list[FileEntry] = []
        self._by_id: dict[str, SessionEntry] = {}
        self._labels: dict[str, str] = {}
        self._label_timestamps: dict[str, str] = {}
        self._leaf_id: str | None = None
        self._flushed = False
        self._session_file: str | None = None
        self._lock: SessionFileLock | None = lock

        if persist and self._session_dir:
            os.makedirs(self._session_dir, exist_ok=True)

        if session_file is not None:
            self._set_session_file(session_file, self._raw_entries(preloaded_entries))
        elif preloaded_entries is not None:
            raw = self._raw_entries(preloaded_entries)
            if raw is None:  # 不可达：preloaded_entries 非 None 时 _raw_entries 不会返回 None
                raise SessionFormatError("内部错误：preloaded entries 归一化失败")
            self._load_raw_entries(raw, session_id=session_id, parent_session=parent_session)
        else:
            self._new_session(session_id=session_id, parent_session=parent_session)

    # ------------------------------------------------------------- 构造入口

    @classmethod
    def create(
        cls,
        cwd: str,
        session_dir: str | None = None,
        *,
        session_id: str | None = None,
        parent_session: str | None = None,
        clock: Clock | None = None,
        entry_id_factory: Callable[[], str] | None = None,
        session_id_factory: Callable[[], str] | None = None,
        fsync: bool = True,
    ) -> SessionManager:
        """新建一个持久化会话。``session_dir`` 省略时用按 cwd 编码的默认目录。"""
        return cls(
            cwd=cwd,
            session_dir=session_dir if session_dir is not None else default_session_dir(cwd),
            persist=True,
            session_id=session_id,
            parent_session=parent_session,
            clock=clock,
            entry_id_factory=entry_id_factory,
            session_id_factory=session_id_factory,
            fsync=fsync,
        )

    @classmethod
    def open(
        cls,
        path: str,
        session_dir: str | None = None,
        *,
        cwd_override: str | None = None,
        clock: Clock | None = None,
        entry_id_factory: Callable[[], str] | None = None,
        session_id_factory: Callable[[], str] | None = None,
        fsync: bool = True,
    ) -> SessionManager:
        """打开一个会话文件（不存在则之后写到这个路径）。cwd 取头里的值。

        锁在读文件**之前**取：读到一半被另一个进程追加的话，"当前叶子"从打开那一刻
        就是错的，而错在内存里的树比错在磁盘上的文件更难发现。同一个会话文件只能有
        一个持有者，第二个调用拿到
        :class:`~braid_coding_agent.session.lock.SessionLockedError`。
        """
        resolved = os.path.abspath(path)
        # 锁文件要与会话文件同目录，所以目录得先存在。构造器里对 session_dir 也做
        # 同一件事，取锁提前到读文件之前，这一步就得跟着提前。
        os.makedirs(os.path.dirname(resolved), exist_ok=True)
        lock = SessionFileLock(resolved)
        lock.acquire()
        try:
            raw: list[dict[str, JsonValue]] | None = None
            header_cwd: str | None = None
            if os.path.exists(resolved):
                raw = load_entries_from_file(resolved)
                first = raw[0] if raw else None
                if first is not None and first.get("type") == "session":
                    candidate = first.get("cwd")
                    if isinstance(candidate, str) and candidate:
                        header_cwd = candidate
            cwd = cwd_override or header_cwd or os.getcwd()
            dir_path = session_dir if session_dir is not None else os.path.dirname(resolved)
            return cls(
                cwd=cwd,
                session_dir=dir_path,
                persist=True,
                session_file=resolved,
                preloaded_entries=raw,
                lock=lock,
                clock=clock,
                entry_id_factory=entry_id_factory,
                session_id_factory=session_id_factory,
                fsync=fsync,
            )
        except BaseException:
            # 构造失败时锁要还回去，否则这个进程会一直占着一条它没能打开的会话。
            lock.release()
            raise

    @classmethod
    def in_memory(
        cls,
        cwd: str | None = None,
        *,
        session_id: str | None = None,
        parent_session: str | None = None,
        entries: Sequence[FileEntry | dict[str, JsonValue]] | None = None,
        clock: Clock | None = None,
        entry_id_factory: Callable[[], str] | None = None,
        session_id_factory: Callable[[], str] | None = None,
    ) -> SessionManager:
        """内存会话：不落盘。``entries`` 可以是别的会话导出的条目（typed 或 raw dict）。"""
        return cls(
            cwd=cwd if cwd is not None else os.getcwd(),
            session_dir="",
            persist=False,
            session_id=session_id,
            parent_session=parent_session,
            preloaded_entries=entries,
            clock=clock,
            entry_id_factory=entry_id_factory,
            session_id_factory=session_id_factory,
        )

    @classmethod
    def _adopt(
        cls,
        *,
        cwd: str,
        session_dir: str,
        persist: bool,
        session_file: str | None,
        file_entries: list[FileEntry],
        session_id: str,
        clock: Clock,
        entry_id_factory: Callable[[], str],
        fsync: bool,
    ) -> SessionManager:
        """用现成的条目列表直接组装一个管理器（fork/clone 内部用）。"""
        manager = cls(
            cwd=cwd,
            session_dir=session_dir,
            persist=persist,
            clock=clock,
            entry_id_factory=entry_id_factory,
            fsync=fsync,
        )
        manager._session_id = session_id
        manager._session_file = session_file
        manager._file_entries = file_entries
        manager._build_index()
        return manager

    # ----------------------------------------------------------- 内部装载

    @staticmethod
    def _raw_entries(
        entries: Sequence[FileEntry | dict[str, JsonValue]] | None,
    ) -> list[dict[str, JsonValue]] | None:
        """typed 条目转回 wire dict，dict 原样保留；``None`` 原样返回。"""
        if entries is None:
            return None
        raw: list[dict[str, JsonValue]] = []
        for item in entries:
            if isinstance(item, dict):
                raw.append(dict(item))
            else:
                raw.append(entry_to_wire(item))
        return raw

    def _set_session_file(
        self, session_file: str, preloaded: list[dict[str, JsonValue]] | None
    ) -> None:
        self._session_file = os.path.abspath(session_file)
        if os.path.exists(self._session_file):
            # 锁必须在读文件之前就在手：``open()`` 已经在调用本方法之前取好并传进来，
            # 直接构造的情况在这里补取。读到一半被另一个进程追加的话，"当前叶子"
            # 从打开那一刻就是错的，而错在内存里的树比错在磁盘上的文件更难发现。
            self._ensure_lock()
            raw = preloaded if preloaded is not None else load_entries_from_file(self._session_file)
            if not raw:
                # 空文件：初始化成合法会话。非空但读不出头：不是会话文件，拒绝修改。
                if os.path.getsize(self._session_file) > 0:
                    raise SessionFormatError(f"不是有效的会话文件: {self._session_file}")
                self._new_session()
                self._session_file = os.path.abspath(session_file)
                self._rewrite_file()
                self._flushed = True
                return
            self._load_raw_entries(raw)
            self._flushed = True
        else:
            self._new_session()
            self._session_file = os.path.abspath(session_file)
            # 这个路径将要由本进程创建：现在占住它，第二个进程在 open 阶段就会失败，
            # 而不是等到第一次追加撞上 O_EXCL。
            self._ensure_lock()

    def _load_raw_entries(
        self,
        raw_entries: list[dict[str, JsonValue]],
        *,
        session_id: str | None = None,
        parent_session: str | None = None,
    ) -> None:
        header_raw = next((entry for entry in raw_entries if entry.get("type") == "session"), None)
        if header_raw is not None:
            migrated = migrate_session_entries(raw_entries)
            self._file_entries = [entry_from_wire(item) for item in raw_entries]
            header = next(entry for entry in self._file_entries if isinstance(entry, SessionHeader))
            self._session_id = header.id
            if migrated and self._persist and self._session_file is not None:
                self._rewrite_file()
        else:
            # 没有头的条目（如外部导入）：先造头，再原样接上。
            self._new_session(session_id=session_id, parent_session=parent_session)
            self._file_entries.extend(entry_from_wire(item) for item in raw_entries)
        self._build_index()

    def _new_session(
        self, *, session_id: str | None = None, parent_session: str | None = None
    ) -> None:
        if session_id is not None:
            assert_valid_session_id(session_id)
        self._session_id = session_id or self._session_id_factory()
        timestamp = iso_from_ms(self._clock.now_ms())
        self._file_entries = [
            SessionHeader(
                id=self._session_id,
                timestamp=timestamp,
                cwd=self._cwd,
                version=CURRENT_SESSION_VERSION,
                parent_session=parent_session,
            )
        ]
        self._by_id.clear()
        self._labels.clear()
        self._label_timestamps.clear()
        self._leaf_id = None
        self._flushed = False
        if self._persist:
            file_timestamp = re.sub(r"[:.]", "-", timestamp)
            self._session_file = os.path.join(
                self._session_dir, f"{file_timestamp}_{self._session_id}.jsonl"
            )

    def _build_index(self) -> None:
        self._by_id.clear()
        self._labels.clear()
        self._label_timestamps.clear()
        self._leaf_id = None
        for entry in self._file_entries:
            if isinstance(entry, SessionHeader):
                continue
            self._by_id[entry.id] = entry
            self._leaf_id = entry.id
            if isinstance(entry, LabelEntry):
                if entry.label:
                    self._labels[entry.target_id] = entry.label
                    self._label_timestamps[entry.target_id] = entry.timestamp
                else:
                    self._labels.pop(entry.target_id, None)
                    self._label_timestamps.pop(entry.target_id, None)

    # ------------------------------------------------------------- 持久化

    def _ensure_lock(self) -> None:
        """取会话文件的独占锁。已持有或不需要落盘时什么都不做。

        ``open()`` 在读文件之前就把锁取好了（它必须早于读，见 :meth:`open`），这里
        补的是另外两个写入口：第一次真正落盘之前（:meth:`_persist_entry`）与整份
        重写之前（:meth:`_rewrite_file`）。首次落盘才取锁让"建了会话但一句话没说"
        的进程不留下锁文件——那种会话连会话文件本身都还没创建。

        :raises SessionLockedError: 另一个写入者正持有这个会话文件。
        """
        if not self._persist or self._session_file is None or self._lock is not None:
            return
        lock = SessionFileLock(self._session_file)
        lock.acquire()
        self._lock = lock

    def release_lock(self) -> None:
        """释放会话文件锁（幂等）。进程退出时内核也会释放。"""
        lock = self._lock
        if lock is None:
            return
        self._lock = None
        lock.release()

    @property
    def is_locked(self) -> bool:
        """是否持有该会话文件的独占锁。"""
        return self._lock is not None

    def _has_conversation(self) -> bool:
        """只有出现过 user/assistant 消息才值得落盘：纯设置条目留在内存。"""
        return any(
            isinstance(entry, SessionMessageEntry)
            and isinstance(entry.message, (UserMessage, AssistantMessage))
            for entry in self._file_entries
        )

    def _persist_entry(self, entry: SessionEntry) -> None:
        if not self._persist or self._session_file is None:
            return
        if not self._flushed:
            if not self._has_conversation():
                return
            self.flush()
        else:
            with open(self._session_file, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(_dumps(entry) + "\n")
                _flush_and_sync(handle, self._fsync)

    def flush(self) -> None:
        """显式把当前会话树落盘，即使还没有 user/assistant 消息。

        ``/init`` 这类命令只产生 ``custom`` 条目。首次落盘默认要等一次真实对话，
        否则用户生成草稿后直接退出，恢复会话时看不到这次生成的结果。
        """
        if not self._persist or self._session_file is None or self._flushed:
            return
        # 首次落盘：先占住文件，再独占创建（O_EXCL 撞车只会发生在没抢到锁的时候）。
        self._ensure_lock()
        descriptor = os.open(self._session_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            for item in self._file_entries:
                handle.write(_dumps(item) + "\n")
            _flush_and_sync(handle, self._fsync)
        self._flushed = True

    def _rewrite_file(self) -> None:
        if not self._persist or self._session_file is None:
            return
        # 整份重写是最危险的一类写：没锁住就写，会把另一个进程刚追加的行抹掉。
        self._ensure_lock()
        with open(self._session_file, "w", encoding="utf-8", newline="\n") as handle:
            for item in self._file_entries:
                handle.write(_dumps(item) + "\n")
            _flush_and_sync(handle, self._fsync)

    # --------------------------------------------------------------- 追加

    def _next_entry_id(self) -> str:
        return _unique_id(set(self._by_id), self._entry_id_factory)

    def _append_entry(self, entry: SessionEntry) -> None:
        self._file_entries.append(entry)
        self._by_id[entry.id] = entry
        self._leaf_id = entry.id
        self._persist_entry(entry)

    def _now_iso(self) -> str:
        return iso_from_ms(self._clock.now_ms())

    def append_message(self, message: StorableMessage) -> str:
        """追加一条对话消息（当前叶子的孩子），返回条目 id。

        ``branchSummary``/``compactionSummary`` 是投影产物，只能通过对应的
        append 方法作为独立条目写入（在运行时强制）。
        """
        if isinstance(message, (BranchSummaryMessage, CompactionSummaryMessage)):
            raise ValueError(
                "branchSummary/compactionSummary 是投影产物，"
                "请用 append_branch_summary / append_compaction 写入"
            )
        entry = SessionMessageEntry(
            id=self._next_entry_id(),
            parent_id=self._leaf_id,
            timestamp=self._now_iso(),
            message=message,
        )
        self._append_entry(entry)
        return entry.id

    def append_model_change(self, provider: str, model_id: str) -> str:
        entry = ModelChangeEntry(
            id=self._next_entry_id(),
            parent_id=self._leaf_id,
            timestamp=self._now_iso(),
            provider=provider,
            model_id=model_id,
        )
        self._append_entry(entry)
        return entry.id

    def append_thinking_level_change(self, thinking_level: str) -> str:
        entry = ThinkingLevelChangeEntry(
            id=self._next_entry_id(),
            parent_id=self._leaf_id,
            timestamp=self._now_iso(),
            thinking_level=thinking_level,
        )
        self._append_entry(entry)
        return entry.id

    def append_usage(
        self,
        kind: str,
        provider: str,
        model: str,
        usage: Usage,
        note: str | None = None,
    ) -> str:
        entry = UsageEntry(
            id=self._next_entry_id(),
            parent_id=self._leaf_id,
            timestamp=self._now_iso(),
            kind=kind,
            provider=provider,
            model=model,
            usage=usage,
            note=note,
        )
        self._append_entry(entry)
        return entry.id

    def append_compaction(
        self,
        *,
        summary: str,
        tokens_before: int,
        first_kept_entry_id: str | None = None,
        system_message: SystemMessage | None = None,
        usage: Usage | None = None,
        details: JsonValue | None = None,
        from_hook: bool = False,
    ) -> str:
        """追加压缩条目，返回条目 id。

        ``system_message`` 省略时从当前投影计算检查点。``first_kept_entry_id``
        为 ``None`` 表示"一条都不保留"，条目存自己的 id。
        ``from_hook`` 标记"摘要由扩展提供"：恢复与导出时能看出这条摘要不是
        模型生成的。
        """
        timestamp = self._now_iso()
        entry_id = self._next_entry_id()
        if system_message is None:
            system_message = _current_system_message(self.build_projection().messages)
        entry = CompactionEntry(
            id=entry_id,
            parent_id=self._leaf_id,
            timestamp=timestamp,
            summary=summary,
            first_kept_entry_id=first_kept_entry_id
            if first_kept_entry_id is not None
            else entry_id,
            tokens_before=tokens_before,
            details=details,
            usage=usage,
            from_hook=True if from_hook else None,
            system_message=replace(system_message, timestamp=ms_from_iso(timestamp))
            if system_message is not None
            else None,
        )
        self._append_entry(entry)
        return entry.id

    def append_custom(self, custom_type: str, data: JsonValue | None = None) -> str:
        entry = CustomEntry(
            id=self._next_entry_id(),
            parent_id=self._leaf_id,
            timestamp=self._now_iso(),
            custom_type=custom_type,
            data=data,
        )
        self._append_entry(entry)
        return entry.id

    def append_custom_message(
        self,
        custom_type: str,
        content: TextImageContent,
        display: bool,
        details: JsonValue | None = None,
    ) -> str:
        entry = CustomMessageEntry(
            id=self._next_entry_id(),
            parent_id=self._leaf_id,
            timestamp=self._now_iso(),
            custom_type=custom_type,
            content=content,
            display=display,
            details=details,
        )
        self._append_entry(entry)
        return entry.id

    def append_session_info(self, name: str) -> str:
        sanitized = re.sub(r"[\r\n]+", " ", name).strip()
        entry = SessionInfoEntry(
            id=self._next_entry_id(),
            parent_id=self._leaf_id,
            timestamp=self._now_iso(),
            name=sanitized,
        )
        self._append_entry(entry)
        return entry.id

    def append_context_edit(self, target_id: str, replacement: ContextReplacement | None) -> str:
        """对活动分支上的早前条目做追加式编辑；原始条目不动，只改此后模型看到的样子。"""
        target = self._by_id.get(target_id)
        if target is None:
            raise ValueError(f"条目 {target_id} 不存在")
        if not any(entry.id == target_id for entry in self.get_branch()):
            raise ValueError(f"条目 {target_id} 不在活动分支上")
        editable = isinstance(target, CustomMessageEntry) or (
            isinstance(target, SessionMessageEntry)
            and isinstance(target.message, (UserMessage, AssistantMessage, ToolResultMessage))
        )
        if not editable:
            raise ValueError(f"条目 {target_id} 不产生可编辑的模型内容")
        normalized = replacement
        if (
            replacement is not None
            and isinstance(target, SessionMessageEntry)
            and isinstance(target.message, (AssistantMessage, ToolResultMessage))
            and isinstance(replacement.content, str)
        ):
            # assistant/toolResult 的内容必须是块数组：字符串替换归一成一个 text 块。
            normalized = ContextReplacement(content=[TextContent(text=replacement.content)])
        entry = ContextEditEntry(
            id=self._next_entry_id(),
            parent_id=self._leaf_id,
            timestamp=self._now_iso(),
            target_id=target_id,
            replacement=normalized,
        )
        self._append_entry(entry)
        return entry.id

    def append_label(self, target_id: str, label: str | None) -> str:
        """给条目设书签；``label=None`` 清除。"""
        if target_id not in self._by_id:
            raise ValueError(f"条目 {target_id} 不存在")
        entry = LabelEntry(
            id=self._next_entry_id(),
            parent_id=self._leaf_id,
            timestamp=self._now_iso(),
            target_id=target_id,
            label=label,
        )
        self._append_entry(entry)
        if label:
            self._labels[target_id] = label
            self._label_timestamps[target_id] = entry.timestamp
        else:
            self._labels.pop(target_id, None)
            self._label_timestamps.pop(target_id, None)
        return entry.id

    def append_branch_summary(
        self,
        branch_from_id: str | None,
        summary: str,
        *,
        details: JsonValue | None = None,
        usage: Usage | None = None,
    ) -> str:
        """从 ``branch_from_id`` 开新分支并写入被放弃路径的摘要。``None`` 表示开新根。"""
        if branch_from_id is not None and branch_from_id not in self._by_id:
            raise ValueError(f"条目 {branch_from_id} 不存在")
        from_id = self._leaf_id if self._leaf_id is not None else "root"
        self._leaf_id = branch_from_id
        entry = BranchSummaryEntry(
            id=self._next_entry_id(),
            parent_id=branch_from_id,
            timestamp=self._now_iso(),
            from_id=from_id,
            summary=summary,
            details=details,
            usage=usage,
        )
        self._append_entry(entry)
        return entry.id

    # ----------------------------------------------------------- 树遍历

    @property
    def leaf_id(self) -> str | None:
        """当前叶子。``None`` 表示"任何条目之前"。"""
        return self._leaf_id

    def move_to(self, entry_id: str | None) -> None:
        """把叶子指针拨到指定条目（``None`` 拨回根之前）。历史条目原样保留。"""
        if entry_id is not None and entry_id not in self._by_id:
            raise ValueError(f"条目 {entry_id} 不存在")
        self._leaf_id = entry_id

    def rewind(self, entry_id: str | None, summary: str) -> str:
        """把活动分支拨回 ``entry_id``，并把被放弃路径的摘要写成新条目。

        ``entry_id`` 为 ``None`` 表示回到会话开始（第一条消息之前）。返回新条目的 id。

        与 :meth:`fork` 的分工：``fork`` 把路径复制到**新文件**，原会话不动，适合
        "我想从这儿另起一条线"；``rewind`` 在**同一棵树上**从早前的位置重新长分支，
        被放弃的条目原样留在文件里，适合"这段不成立，回去重说"。

        记录摘要而不是只挪指针：叶子指针在内存里，进程重启后由文件顺序恢复，光挪指针
        等于什么都没发生。摘要条目是树上真实的一行，重启后路径自然从它继续。

        :raises ValueError: 目标条目不存在，或不在活动分支上。
        """
        if entry_id is not None:
            if entry_id not in self._by_id:
                raise ValueError(f"条目 {entry_id} 不存在")
            if not any(entry.id == entry_id for entry in self.get_branch()):
                raise ValueError(f"条目 {entry_id} 不在活动分支上，不能作为回退目标")
        return self.append_branch_summary(entry_id, summary)

    def get_leaf_entry(self) -> SessionEntry | None:
        return self._by_id.get(self._leaf_id) if self._leaf_id is not None else None

    def get_entry(self, entry_id: str) -> SessionEntry | None:
        return self._by_id.get(entry_id)

    def get_children(self, parent_id: str) -> list[SessionEntry]:
        return [entry for entry in self._by_id.values() if entry.parent_id == parent_id]

    def get_label(self, entry_id: str) -> str | None:
        return self._labels.get(entry_id)

    def get_branch(self, from_id: str | None = None) -> list[SessionEntry]:
        """从指定条目（默认当前叶子）回溯到根，根→叶顺序。"""
        start = from_id if from_id is not None else self._leaf_id
        path: list[SessionEntry] = []
        current = self._by_id.get(start) if start is not None else None
        while current is not None:
            path.append(current)
            current = self._by_id.get(current.parent_id) if current.parent_id is not None else None
        path.reverse()
        return path

    def get_entries(self) -> list[SessionEntry]:
        """全部树条目（不含头），文件顺序的浅拷贝。会话是追加式的：改内容请走条目级 API。"""
        return [entry for entry in self._file_entries if not isinstance(entry, SessionHeader)]

    def get_header(self) -> SessionHeader | None:
        return next(
            (entry for entry in self._file_entries if isinstance(entry, SessionHeader)), None
        )

    def get_entry_count(self) -> int:
        return len(self._by_id)

    def get_session_name(self) -> str | None:
        """最新的 session_info 名字；空名字视为显式清除。"""
        for entry in reversed(self._file_entries):
            if isinstance(entry, SessionInfoEntry):
                if entry.name and entry.name.strip():
                    return entry.name.strip()
                return None
        return None

    def get_tree(self) -> list[SessionTreeNode]:
        """整棵树（可含多个根：孤儿条目也是根）。孩子按时间戳升序。"""
        nodes: dict[str, SessionTreeNode] = {}
        roots: list[SessionTreeNode] = []
        entries = self.get_entries()
        for entry in entries:
            nodes[entry.id] = SessionTreeNode(
                entry=entry,
                label=self._labels.get(entry.id),
                label_timestamp=self._label_timestamps.get(entry.id),
            )
        for entry in entries:
            node = nodes[entry.id]
            if entry.parent_id is None or entry.parent_id == entry.id:
                roots.append(node)
                continue
            parent = nodes.get(entry.parent_id)
            if parent is not None:
                parent.children.append(node)
            else:
                roots.append(node)
        stack = list(roots)
        while stack:
            node = stack.pop()
            node.children.sort(key=lambda child: ms_from_iso(child.entry.timestamp))
            stack.extend(node.children)
        return roots

    # ------------------------------------------------------------- 投影

    def build_context_entries(self, leaf_id: LeafArg = UNSET) -> list[SessionEntry]:
        """压缩感知的活动条目列表。``leaf_id`` 缺省用当前叶子，``None`` 是空路径。"""
        resolved = self._leaf_id if leaf_id is UNSET else leaf_id
        return projection.build_context_entries(self.get_entries(), resolved, self._by_id)

    def build_projection(self, leaf_id: LeafArg = UNSET) -> SessionProjection:
        """带出处的模型上下文。"""
        resolved = self._leaf_id if leaf_id is UNSET else leaf_id
        return projection.build_session_projection(self.get_entries(), resolved, self._by_id)

    def build_context(self, leaf_id: LeafArg = UNSET) -> SessionContext:
        """发给 LLM 的最终上下文：消息 + 思考级别 + 当前模型。"""
        resolved = self._leaf_id if leaf_id is UNSET else leaf_id
        return projection.build_session_context(self.get_entries(), resolved, self._by_id)

    # ------------------------------------------------------------- 分支

    def fork(self, entry_id: str) -> SessionManager:
        """从指定条目分叉：新会话文件只含根到该条目的路径，``parentSession`` 指回原文件。

        返回新对象，当前会话不动。路径上的 label 条目被摘出重挂到链尾，避免孤儿。
        """
        branch = self.get_branch(entry_id)
        if not branch:
            raise ValueError(f"条目 {entry_id} 不存在")
        return self._branched_session(branch)

    def clone(self) -> SessionManager:
        """复制当前活动分支成新会话。"""
        if self._leaf_id is None:
            raise ValueError("当前没有活动分支（叶子为空），无法 clone")
        return self.fork(self._leaf_id)

    def _branched_session(self, branch: list[SessionEntry]) -> SessionManager:
        path_without_labels: list[SessionEntry] = []
        replacement_by_label_id: dict[str, str] = {}
        pending_label_ids: list[str] = []
        path_parent_id: str | None = None
        for entry in branch:
            if isinstance(entry, LabelEntry):
                pending_label_ids.append(entry.id)
                continue
            for label_id in pending_label_ids:
                replacement_by_label_id[label_id] = entry.id
            pending_label_ids.clear()
            if isinstance(entry, CompactionEntry):
                first_kept = entry.first_kept_entry_id
                if first_kept != entry.id:
                    first_kept = replacement_by_label_id.get(first_kept, first_kept)
                entry = replace(entry, parent_id=path_parent_id, first_kept_entry_id=first_kept)
            else:
                entry = _reparented(entry, path_parent_id)
            path_without_labels.append(entry)
            path_parent_id = entry.id

        path_entry_ids = {entry.id for entry in path_without_labels}
        labels_to_write = [
            (target_id, label, self._label_timestamps[target_id])
            for target_id, label in self._labels.items()
            if target_id in path_entry_ids
        ]

        new_session_id = self._session_id_factory()
        timestamp = self._now_iso()
        header = SessionHeader(
            id=new_session_id,
            timestamp=timestamp,
            cwd=self._cwd,
            version=CURRENT_SESSION_VERSION,
            parent_session=self._session_file if self._persist else None,
        )

        label_entries: list[LabelEntry] = []
        parent = path_without_labels[-1].id if path_without_labels else None
        existing_ids = set(path_entry_ids)
        for target_id, label, label_timestamp in labels_to_write:
            label_entry = LabelEntry(
                id=_unique_id(existing_ids, self._entry_id_factory),
                parent_id=parent,
                timestamp=label_timestamp,
                target_id=target_id,
                label=label,
            )
            existing_ids.add(label_entry.id)
            label_entries.append(label_entry)
            parent = label_entry.id

        file_entries: list[FileEntry] = [header, *path_without_labels, *label_entries]

        if self._persist:
            file_timestamp = re.sub(r"[:.]", "-", timestamp)
            new_file = os.path.join(self._session_dir, f"{file_timestamp}_{new_session_id}.jsonl")
            branched = SessionManager._adopt(
                cwd=self._cwd,
                session_dir=self._session_dir,
                persist=True,
                session_file=new_file,
                file_entries=file_entries,
                session_id=new_session_id,
                clock=self._clock,
                entry_id_factory=self._entry_id_factory,
                fsync=self._fsync,
            )
            # 与 _persist_entry 同一条规则：有对话立刻写，纯设置条目等出现对话再写。
            if branched._has_conversation():
                branched._rewrite_file()
                branched._flushed = True
            return branched
        return SessionManager._adopt(
            cwd=self._cwd,
            session_dir="",
            persist=False,
            session_file=None,
            file_entries=file_entries,
            session_id=new_session_id,
            clock=self._clock,
            entry_id_factory=self._entry_id_factory,
            fsync=self._fsync,
        )

    # ------------------------------------------------------------- 元信息

    def is_persisted(self) -> bool:
        return self._persist

    def get_cwd(self) -> str:
        return self._cwd

    def get_session_dir(self) -> str:
        return self._session_dir

    def get_session_id(self) -> str:
        return self._session_id

    def get_session_file(self) -> str | None:
        return self._session_file


# ------------------------------------------------------------------- 辅助


def _dumps(entry: FileEntry) -> str:
    """条目 → 单行 JSON。紧凑分隔符与非 ASCII 直出，与 JS ``JSON.stringify`` 同形。"""
    return json.dumps(entry_to_wire(entry), ensure_ascii=False, separators=(",", ":"))


def _flush_and_sync(handle: TextIOWrapper, fsync: bool) -> None:
    """写完就刷；``fsync=True`` 时连元数据一起推到磁盘（崩溃后文件仍然成立）。"""
    handle.flush()
    if fsync:
        os.fsync(handle.fileno())


def _reparented(entry: SessionEntry, parent_id: str | None) -> SessionEntry:
    """复制条目并改写 parent_id。union 上的 dataclasses.replace 需要逐类型收窄。"""
    match entry:
        case SessionMessageEntry():
            return replace(entry, parent_id=parent_id)
        case ThinkingLevelChangeEntry():
            return replace(entry, parent_id=parent_id)
        case ModelChangeEntry():
            return replace(entry, parent_id=parent_id)
        case UsageEntry():
            return replace(entry, parent_id=parent_id)
        case BranchSummaryEntry():
            return replace(entry, parent_id=parent_id)
        case CustomEntry():
            return replace(entry, parent_id=parent_id)
        case CustomMessageEntry():
            return replace(entry, parent_id=parent_id)
        case ContextEditEntry():
            return replace(entry, parent_id=parent_id)
        case LabelEntry():
            return replace(entry, parent_id=parent_id)
        case SessionInfoEntry():
            return replace(entry, parent_id=parent_id)
        case UnknownEntry():
            return replace(entry, parent_id=parent_id)
        case CompactionEntry():
            raise SessionFormatError("compaction 条目应在上层单独处理")


def _current_system_message(messages: Sequence[ProjectedMessage]) -> SystemMessage | None:
    """从投影消息里重放出当前系统消息（压缩检查点）。"""
    llm_messages = [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]
    return get_current_system_message(llm_messages)


__all__ = [
    "CURRENT_SESSION_VERSION",
    "SessionManager",
    "SessionTreeNode",
    "assert_valid_session_id",
    "default_session_dir",
    "load_entries_from_file",
    "migrate_session_entries",
]
