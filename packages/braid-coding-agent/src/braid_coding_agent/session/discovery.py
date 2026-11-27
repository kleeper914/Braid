"""会话发现：把会话目录读成一份可以续接的清单。

会话文件是追加式 JSONL，续接需要三样东西：**哪个文件、什么时候动过、里面在聊什么**。
后两样只有读内容才知道，所以这里读整份文件，而不是只看文件名或 mtime：

- 文件名里的时间戳是会话创建时间，不是最后一次活动时间；
- mtime 会被备份、``git checkout``、复制工具改写；
- 显示名（``session_info``）与首条用户消息可能落在文件任意位置，压缩之后尤其如此。

排序用**最后一条条目的时间戳**，它是会话自己的事实。代价与文件总字节数成正比，
因此 :func:`list_sessions` 先读完全部再截断，并如实报告总数。

坏文件不静默丢弃：解析失败进 :class:`SkippedSession`，由调用方打印。一条损坏的
会话不该让整个列表报错，也不该被悄悄藏起来——用户会以为那份会话丢了。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from braid_ai.types import JsonValue, UserMessage
from braid_ai.wire import content_text
from braid_coding_agent.session.entries import (
    SessionFormatError,
    SessionHeader,
    SessionInfoEntry,
    SessionMessageEntry,
    entry_from_wire,
    ms_from_iso,
)

#: 清单里标题最多保留多少个字符。再长就没有区分度，只是把行撑爆。
TITLE_LIMIT: Final[int] = 60
#: 默认返回多少条。
DEFAULT_LIST_LIMIT: Final[int] = 20
#: 会话文件后缀。会话目录里还有快照子目录与锁文件，只认这个后缀。
SESSION_SUFFIX: Final[str] = ".jsonl"


@dataclass(frozen=True, slots=True)
class SessionSummary:
    """一份会话文件的摘要。字段全部来自文件内容，没有一个来自文件名。"""

    path: str
    session_id: str
    cwd: str
    created_at: str
    updated_at: str
    name: str | None
    parent_session: str | None
    first_user_message: str | None
    messages: int
    version: int | None

    def title(self) -> str:
        """给人看的名字：显示名 → 首条用户消息 → 会话 id。"""
        if self.name:
            return self.name
        if self.first_user_message:
            return self.first_user_message
        return self.session_id

    def describe(self) -> str:
        """一行摘要：最后活动时间（本地）· 标题 · 消息数。"""
        return f"{_local_minute(self.updated_at)} · {self.title()} · {self.messages} 条消息"


@dataclass(frozen=True, slots=True)
class SkippedSession:
    """读不出来的会话文件与原因。"""

    path: str
    reason: str

    def describe(self) -> str:
        return f"{self.path}：{self.reason}"


@dataclass(frozen=True, slots=True)
class SessionListing:
    """一次目录扫描的结果。``sessions`` 已按最后活动时间倒序并截断。"""

    sessions: tuple[SessionSummary, ...]
    skipped: tuple[SkippedSession, ...]
    #: 目录里的会话文件总数（含读取失败的），用来告诉用户"还有多少没显示"。
    total: int


def list_sessions(session_dir: str, *, limit: int = DEFAULT_LIST_LIMIT) -> SessionListing:
    """列出 ``session_dir`` 下的会话，最近活动的在前。

    :param limit: 最多返回多少条（排序之后截断）。
    :raises ValueError: ``limit`` 不为正。
    """
    if limit <= 0:
        raise ValueError(f"limit 必须为正整数，收到 {limit}")
    if not os.path.isdir(session_dir):
        return SessionListing(sessions=(), skipped=(), total=0)

    summaries: list[SessionSummary] = []
    skipped: list[SkippedSession] = []
    for name in sorted(os.listdir(session_dir)):
        if not name.endswith(SESSION_SUFFIX):
            continue
        path = os.path.join(session_dir, name)
        try:
            summaries.append(read_session_summary(path))
        except (SessionFormatError, OSError, UnicodeDecodeError) as error:
            skipped.append(SkippedSession(path=path, reason=str(error)))

    summaries.sort(key=lambda item: ms_from_iso(item.updated_at), reverse=True)
    return SessionListing(
        sessions=tuple(summaries[:limit]),
        skipped=tuple(skipped),
        total=len(summaries) + len(skipped),
    )


def read_session_summary(path: str) -> SessionSummary:
    """读一份会话文件，得到摘要。

    最后一行不完整（写入中途崩溃）时忽略它；中间出现坏行则整份文件判为损坏——
    已经写了换行说明不是截断，是真实损坏，继续读下去只会得到一份错的摘要。

    :raises SessionFormatError: 不是会话文件，或内容损坏。
    :raises OSError: 文件读不出来。
    """
    text = Path(path).read_text(encoding="utf-8")
    raw_entries = _read_entries(text, path)
    header_entry = entry_from_wire(raw_entries[0])
    if not isinstance(header_entry, SessionHeader):
        raise SessionFormatError(f"{path} 不是会话文件：首条记录不是 session 头")

    updated_at = header_entry.timestamp
    name: str | None = None
    first_user_message: str | None = None
    messages = 0
    for raw in raw_entries[1:]:
        entry = entry_from_wire(raw)
        if ms_from_iso(entry.timestamp) > ms_from_iso(updated_at):
            updated_at = entry.timestamp
        if isinstance(entry, SessionInfoEntry):
            # 空名字是显式清除，与 Manager.get_session_name 保持同一条规则。
            name = entry.name.strip() if entry.name and entry.name.strip() else None
            continue
        if isinstance(entry, SessionMessageEntry):
            messages += 1
            if first_user_message is None and isinstance(entry.message, UserMessage):
                first_user_message = _clip(content_text(entry.message.content))
    return SessionSummary(
        path=os.path.abspath(path),
        session_id=header_entry.id,
        cwd=header_entry.cwd,
        created_at=header_entry.timestamp,
        updated_at=updated_at,
        name=name,
        parent_session=header_entry.parent_session,
        first_user_message=first_user_message,
        messages=messages,
        version=header_entry.version,
    )


def _read_entries(text: str, path: str) -> list[dict[str, JsonValue]]:
    """逐行解析成 raw 条目，只容忍末行的截断。"""
    lines = text.split("\n")
    entries: list[dict[str, JsonValue]] = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            parsed: JsonValue = json.loads(line)
        except json.JSONDecodeError:
            if index == len(lines) - 1:
                break
            raise SessionFormatError(f"{path} 第 {index + 1} 行不是合法 JSON") from None
        if not isinstance(parsed, dict):
            raise SessionFormatError(f"{path} 第 {index + 1} 行不是 JSON 对象")
        entries.append(parsed)
    if not entries:
        raise SessionFormatError(f"{path} 是空文件")
    return entries


def _clip(text: str) -> str:
    """压成一行并截断。标题要能放进一行终端，换行会把列表排版打散。"""
    flat = " ".join(text.split())
    if len(flat) <= TITLE_LIMIT:
        return flat
    return flat[: TITLE_LIMIT - 1] + "…"


def _local_minute(timestamp: str) -> str:
    """ISO 时间戳 → 本地时区的 ``月-日 时:分``。"""
    return datetime.fromisoformat(timestamp).astimezone().strftime("%m-%d %H:%M")


__all__ = [
    "DEFAULT_LIST_LIMIT",
    "SESSION_SUFFIX",
    "TITLE_LIMIT",
    "SessionListing",
    "SessionSummary",
    "SkippedSession",
    "list_sessions",
    "read_session_summary",
]
