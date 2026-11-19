"""会话注册表：一个进程里活着的会话、磁盘上的会话文件、以及两者之间的打开。

## 两类会话，一个 id 空间

``list`` 读磁盘，``open`` 把磁盘上的会话变成活着的 :class:`SessionHub`。一个会话
文件同时只能被一个进程持有（``SessionManager`` 在打开时取跨进程锁），所以"打开
失败"是一个需要如实告诉客户端的错误：另一个 braid 进程正在写它。

## 为什么列表要读整份文件

标题、消息数、最后活动时间都不在会话头里，它们是后续条目。只读第一行会让列表
少掉一半字段，而"读全部 JSONL"没有别的正确做法——自己按行切再挑字段，等于再写
一个会话文件解析器。文件规模是单个对话的量级，读一次可以接受；按
``(路径, mtime, size)`` 缓存之后，重复调用不再重复解析。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass, field

from braid_ai.types import AssistantMessage, JsonValue, UserMessage
from braid_ai.utils.clock import Clock, SystemClock
from braid_coding_agent.assembly import Channels, SessionAssembler
from braid_coding_agent.session import SessionLockedError, SessionManager
from braid_coding_agent.session.entries import SessionMessageEntry
from braid_coding_agent.session.manager import load_entries_from_file

from .errors import ApiError, bad_request, conflict, not_found
from .hub import SessionHub

__all__ = ["SessionRegistry", "SessionSummary"]


@dataclass(slots=True, frozen=True)
class SessionSummary:
    """会话列表里的一项。字段取自会话头与后续条目。"""

    id: str
    name: str | None
    cwd: str
    created_at: str
    updated_at: str
    message_count: int
    parent_session: str | None
    live: bool
    path: str | None

    def to_wire(self) -> dict[str, JsonValue]:
        return {
            "id": self.id,
            "name": self.name,
            "cwd": self.cwd,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
            "messageCount": self.message_count,
            "parentSession": self.parent_session,
            "live": self.live,
            "path": self.path,
        }


@dataclass(slots=True)
class _FileFacts:
    """一份会话文件的解析结果，按 ``(path, mtime, size)`` 缓存。"""

    mtime_ns: int
    size: int
    summary: SessionSummary


@dataclass(slots=True)
class SessionRegistry:
    """会话的创建、打开、列举、删除。

    :param assembler: 装配器。每个会话都从它构造，与 CLI 共用同一套工具与权限。
    :param session_dir: 会话目录。``None`` 表示只保留内存会话（``--no-session``）。
    :param cwd: 工作目录。所有会话共用它——服务端的一个进程对应一个工作区。
    """

    assembler: SessionAssembler
    cwd: str
    session_dir: str | None
    clock: Clock = field(default_factory=SystemClock)
    _live: dict[str, SessionHub] = field(default_factory=dict[str, SessionHub])
    _files: dict[str, _FileFacts] = field(default_factory=dict[str, _FileFacts])
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # ------------------------------------------------------------------ 创建

    async def create(self, *, name: str | None = None, parent: str | None = None) -> SessionHub:
        """新建一个空会话。

        ``parent`` 是会话 id，而会话头里的 ``parentSession`` 记的是文件路径
        （``Manager.fork`` 也这么写）。这里先把 id 换成路径，客户端下次读到的
        ``parentSession`` 才能直接打开。
        """
        parent_path = self.path_of(parent) if parent is not None else None
        if self.session_dir is None:
            manager = SessionManager.in_memory(
                self.cwd, parent_session=parent_path, clock=self.clock
            )
        else:
            manager = SessionManager.create(
                self.cwd, self.session_dir, parent_session=parent_path, clock=self.clock
            )
        hub = self._build(manager)
        if name:
            manager.append_session_info(name)
        return hub

    async def open(self, session_id: str) -> SessionHub:
        """打开（或返回已经打开的）会话。

        :raises ApiError: 404 会话不存在；409 另一个进程正持有这个会话文件。
        """
        existing = self._live.get(session_id)
        if existing is not None:
            return existing
        async with self._lock:
            existing = self._live.get(session_id)
            if existing is not None:
                return existing
            path = self.path_of(session_id)
            try:
                manager = SessionManager.open(path, clock=self.clock)
            except SessionLockedError as exc:
                raise conflict(str(exc), sessionId=session_id) from exc
            except (OSError, ValueError) as exc:
                raise ApiError(500, "session_unreadable", f"无法打开会话 {path}: {exc}") from exc
            return self._build(manager)

    def _build(self, manager: SessionManager) -> SessionHub:
        """把会话树装成 AgentSession 并登记。

        每个会话一份批准通道：HTTP 服务端要在事件流里标明"这是哪个会话的请求"，
        共用一个通道会让请求失去归属。
        """
        channels = Channels()
        session = self.assembler.build(manager, compaction=True, channels=channels)
        hub = SessionHub(session)
        channels.approval = hub.request_approval
        channels.question = hub.request_question
        hub.start()
        self._live[hub.session_id] = hub
        return hub

    async def fork(self, session_id: str, entry_id: str | None = None) -> SessionHub:
        """从指定条目（默认当前叶子）分叉出一个新会话。"""
        hub = await self.open(session_id)
        manager = hub.session.session
        target = entry_id if entry_id is not None else manager.leaf_id
        if target is None:
            raise bad_request("当前会话还没有任何条目，无法分叉")
        try:
            forked = manager.fork(target)
        except ValueError as exc:
            raise not_found(str(exc)) from exc
        return self._build(forked)

    # ------------------------------------------------------------------ 查询

    def live_ids(self) -> list[str]:
        """当前活着的会话 id。``/health`` 用它报数量。"""
        return list(self._live)

    def path_of(self, session_id: str) -> str:
        """会话 id → 文件路径。找不到就是 404，不猜默认文件名。"""
        if self.session_dir is None:
            raise not_found(f"会话 {session_id} 不存在（服务端没有启用会话目录）")
        self._refresh_files()
        for facts in self._files.values():
            if facts.summary.id == session_id and facts.summary.path is not None:
                return facts.summary.path
        raise not_found(f"会话 {session_id} 不存在")

    def summary_of(self, session_id: str) -> SessionSummary:
        """一个会话的列表信息。活着的会话优先，其次读磁盘。"""
        hub = self._live.get(session_id)
        if hub is not None:
            return self._summary_for_live(hub)
        if self.session_dir is None:
            raise not_found(f"会话 {session_id} 不存在")
        self._refresh_files()
        for facts in self._files.values():
            if facts.summary.id == session_id:
                return facts.summary
        raise not_found(f"会话 {session_id} 不存在")

    def list(self, *, limit: int = 50) -> list[SessionSummary]:
        """磁盘与内存会话合并，按最后活动时间倒序。"""
        merged: dict[str, SessionSummary] = {}
        if self.session_dir is not None:
            self._refresh_files()
            for facts in self._files.values():
                merged[facts.summary.id] = facts.summary
        for session_id, hub in self._live.items():
            merged[session_id] = self._summary_for_live(hub)
        ordered = sorted(merged.values(), key=lambda item: item.updated_at, reverse=True)
        return ordered[: max(1, limit)]

    def _summary_for_live(self, hub: SessionHub) -> SessionSummary:
        """活着的会话：状态直接问对象，不必再读文件。

        ``messageCount`` 只数用户与助手消息，与磁盘摘要口径一致：系统提示词不是
        "对话里说了几句"。
        """
        manager = hub.session.session
        header = manager.get_header()
        entries = manager.get_entries()
        messages = [
            entry
            for entry in entries
            if isinstance(entry, SessionMessageEntry)
            and isinstance(entry.message, (UserMessage, AssistantMessage))
        ]
        return SessionSummary(
            id=manager.get_session_id(),
            name=manager.get_session_name(),
            cwd=manager.get_cwd(),
            created_at=header.timestamp if header is not None else "",
            updated_at=entries[-1].timestamp if entries else (header.timestamp if header else ""),
            message_count=len(messages),
            parent_session=header.parent_session if header is not None else None,
            live=True,
            path=manager.get_session_file(),
        )

    def _refresh_files(self) -> None:
        """扫描会话目录，按 mtime/size 复用已解析的结果。"""
        directory = self.session_dir
        if directory is None or not os.path.isdir(directory):
            return
        seen: set[str] = set()
        for name in os.listdir(directory):
            if not name.endswith(".jsonl"):
                continue
            path = os.path.join(directory, name)
            seen.add(path)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            cached = self._files.get(path)
            unchanged = (
                cached is not None
                and cached.mtime_ns == stat.st_mtime_ns
                and cached.size == stat.st_size
            )
            if unchanged:
                continue
            summary = _read_summary(path)
            if summary is None:
                self._files.pop(path, None)
                continue
            self._files[path] = _FileFacts(
                mtime_ns=stat.st_mtime_ns, size=stat.st_size, summary=summary
            )
        for path in list(self._files):
            if path not in seen:
                del self._files[path]

    # ------------------------------------------------------------------ 删除

    async def delete(self, session_id: str) -> None:
        """删除一个会话：先释放（或取得）文件锁，再删会话文件与快照目录。

        没有活着的会话时也要走一次 ``open``：这样"另一个进程正写着它"会变成
        一条 409，而不是把一个正在被追加的文件从磁盘上抽走。
        """
        hub = self._live.get(session_id)
        path: str
        if hub is not None:
            if hub.is_busy:
                raise conflict("会话正在运行，先 abort 再删除", sessionId=session_id)
            path = hub.session.session.get_session_file() or ""
            await hub.close()
            del self._live[session_id]
        else:
            path = self.path_of(session_id)
            try:
                manager = SessionManager.open(path, clock=self.clock)
            except SessionLockedError as exc:
                raise conflict(str(exc), sessionId=session_id) from exc
            manager.release_lock()
        if path:
            _remove_file(path)
            _remove_file(f"{path}.lock")
            snapshots = os.path.join(os.path.dirname(path), session_id, "snapshots")
            shutil.rmtree(snapshots, ignore_errors=True)
        self._files.pop(path, None)

    # ------------------------------------------------------------------ 收尾

    async def close(self) -> None:
        """关闭全部活着的会话。逐个释放，一个失败不挡后面。"""
        hubs = list(self._live.values())
        self._live.clear()
        for hub in hubs:
            await hub.close()


def _read_summary(path: str) -> SessionSummary | None:
    """读一份会话文件，算出列表需要的字段。坏文件跳过，不让一个坏文件挡住列表。"""
    try:
        entries = load_entries_from_file(path)
    except (OSError, ValueError):
        return None
    if not entries:
        return None
    header = entries[0]
    session_id = header.get("id")
    cwd = header.get("cwd")
    created = header.get("timestamp")
    if not isinstance(session_id, str) or not isinstance(cwd, str):
        return None
    name: str | None = None
    message_count = 0
    updated = created if isinstance(created, str) else ""
    parent = header.get("parentSession")
    for entry in entries[1:]:
        timestamp = entry.get("timestamp")
        if isinstance(timestamp, str):
            updated = timestamp
        kind = entry.get("type")
        if kind == "message":
            message = entry.get("message")
            role = message.get("role") if isinstance(message, Mapping) else None
            if role in ("user", "assistant"):
                message_count += 1
        elif kind == "session_info":
            raw_name = entry.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else None
    return SessionSummary(
        id=session_id,
        name=name,
        cwd=cwd,
        created_at=created if isinstance(created, str) else "",
        updated_at=updated,
        message_count=message_count,
        parent_session=parent if isinstance(parent, str) else None,
        live=False,
        path=path,
    )


def _remove_file(path: str) -> None:
    """删一个文件。不存在就当作已经删掉了。"""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
