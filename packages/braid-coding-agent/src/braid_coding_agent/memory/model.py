"""记忆的数据模型、取值范围与失败类型。

一条记忆是一个不可变对象。文件里的字段与对象字段一一对应，读取时逐项校验；
校验失败的文件会被存储层跳过并记录诊断，不让一条损坏的记忆拖住整个会话。

``scope = "none"`` 只表示"禁止访问记忆"，不会出现在任何一条记忆上。用户明确
提供的信息记为 ``source.kind = "user"``；Agent 推断出来的信息记为 ``agent``，
并且置信度必须低于 1，避免把未经确认的推断写成确定事实。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "MEMORY_KINDS",
    "MEMORY_SCOPES",
    "STORED_MEMORY_SCOPES",
    "MemoryAccess",
    "MemoryConflictError",
    "MemoryDiagnostic",
    "MemoryEntry",
    "MemoryError",
    "MemoryFormatError",
    "MemoryKind",
    "MemoryNotFoundError",
    "MemoryPermissionError",
    "MemoryScope",
    "MemorySearchHit",
    "MemorySource",
    "MemorySourceKind",
    "MemoryStorageError",
    "MemoryValidationError",
]

type MemoryKind = Literal["preference", "fact", "decision", "lesson", "workflow"]
type MemoryScope = Literal["none", "user", "project", "session"]
type MemorySourceKind = Literal["user", "agent"]

MEMORY_KINDS: tuple[MemoryKind, ...] = (
    "preference",
    "fact",
    "decision",
    "lesson",
    "workflow",
)
SOURCE_KINDS: tuple[MemorySourceKind, ...] = ("user", "agent")
STORED_MEMORY_SCOPES: tuple[MemoryScope, ...] = ("user", "project", "session")
MEMORY_SCOPES: tuple[MemoryScope, ...] = ("none", *STORED_MEMORY_SCOPES)

MEMORY_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{5,63}$")
MAX_CONTENT_CHARS = 8_000
MAX_TAGS = 16
MAX_TAG_CHARS = 64
MAX_SOURCE_DETAIL_CHARS = 500


class MemoryError(Exception):
    """记忆操作失败的基类。"""


class MemoryValidationError(MemoryError, ValueError):
    """字段不合法：内容为空、类别未知、数值越界等。"""


class MemoryFormatError(MemoryError):
    """记忆文件的 frontmatter 或正文不符合格式。"""


class MemoryNotFoundError(MemoryError, LookupError):
    """按 id 或唯一前缀找不到记忆。"""


class MemoryPermissionError(MemoryError):
    """当前会话没有访问该范围或写入记忆的权限。"""


class MemoryStorageError(MemoryError, OSError):
    """读写记忆目录失败。"""


class MemoryConflictError(MemoryError):
    """记忆在读取之后被其他操作修改，条件更新没有执行。"""


@dataclass(slots=True, frozen=True)
class MemorySource:
    """记忆的来源：用户直接提供，或 Agent 推断。

    ``session_id`` 记录写入发生在哪个会话，便于未来追溯；``detail`` 只放简短说明，
    不保存整段对话。
    """

    kind: MemorySourceKind
    session_id: str | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        if self.kind not in SOURCE_KINDS:
            raise MemoryValidationError(f"未知的记忆来源: {self.kind!r}")
        if self.session_id is not None:
            if not self.session_id.strip():
                raise MemoryValidationError("来源会话 id 不能为空")
            if len(self.session_id) > 128:
                raise MemoryValidationError("来源会话 id 过长")
        if len(self.detail) > MAX_SOURCE_DETAIL_CHARS:
            raise MemoryValidationError(f"来源说明不能超过 {MAX_SOURCE_DETAIL_CHARS} 字符")
        if _has_control_chars(self.detail):
            raise MemoryValidationError("来源说明包含控制字符")


@dataclass(slots=True, frozen=True)
class MemoryEntry:
    """一条记忆。``created_at`` / ``updated_at`` 是毫秒时间戳。"""

    id: str
    content: str
    kind: MemoryKind
    scope: MemoryScope
    source: MemorySource
    created_at: int
    updated_at: int
    importance: float
    confidence: float
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        normalized_content = self.content.strip()
        if not normalized_content:
            raise MemoryValidationError("记忆内容不能为空")
        if len(normalized_content) > MAX_CONTENT_CHARS:
            raise MemoryValidationError(f"记忆内容不能超过 {MAX_CONTENT_CHARS} 字符")
        if _has_control_chars(normalized_content):
            raise MemoryValidationError("记忆内容包含控制字符")
        if not MEMORY_ID_PATTERN.fullmatch(self.id):
            raise MemoryValidationError(f"非法的记忆 id: {self.id!r}")
        if self.kind not in MEMORY_KINDS:
            raise MemoryValidationError(f"未知的记忆类别: {self.kind!r}")
        if self.scope not in STORED_MEMORY_SCOPES:
            raise MemoryValidationError(f"记忆不能使用范围 {self.scope!r}")
        if self.created_at < 0 or self.updated_at < 0:
            raise MemoryValidationError("时间戳不能为负")
        if self.updated_at < self.created_at:
            raise MemoryValidationError("更新时间不能早于创建时间")
        _check_unit_interval("重要性", self.importance)
        _check_unit_interval("置信度", self.confidence)
        if self.source.kind == "agent" and self.confidence >= 1.0:
            raise MemoryValidationError("Agent 推断的记忆置信度必须低于 1")
        tags = _normalize_tags(self.tags)
        object.__setattr__(self, "content", normalized_content)
        object.__setattr__(self, "tags", tags)

    @property
    def first_line(self) -> str:
        """正文第一行，用于列表与检索结果。"""
        for line in self.content.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
        return ""


@dataclass(slots=True, frozen=True)
class MemorySearchHit:
    """一次检索命中的记忆与排序分数。"""

    entry: MemoryEntry
    score: float
    matched_terms: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class MemoryDiagnostic:
    """一个被跳过或无法读取的记忆文件。只含路径与原因，不含正文。"""

    path: str
    message: str


@dataclass(slots=True, frozen=True)
class MemoryAccess:
    """一次会话被授权的记忆范围与写入能力。"""

    scopes: tuple[MemoryScope, ...]
    writable: bool = False

    def __post_init__(self) -> None:
        invalid = [scope for scope in self.scopes if scope not in STORED_MEMORY_SCOPES]
        if invalid:
            raise MemoryValidationError(f"非法的记忆范围: {', '.join(invalid)}")
        if len(set(self.scopes)) != len(self.scopes):
            raise MemoryValidationError("记忆范围不能重复")

    def allows(self, scope: MemoryScope) -> bool:
        return scope in self.scopes


def _normalize_tags(tags: tuple[str, ...]) -> tuple[str, ...]:
    normalized: list[str] = []
    for raw in tags:
        tag = raw.strip().casefold()
        if not tag:
            continue
        if len(tag) > MAX_TAG_CHARS:
            raise MemoryValidationError(f"单个标签不能超过 {MAX_TAG_CHARS} 字符")
        if _has_control_chars(tag):
            raise MemoryValidationError("标签包含控制字符")
        if tag not in normalized:
            normalized.append(tag)
    if len(normalized) > MAX_TAGS:
        raise MemoryValidationError(f"标签不能超过 {MAX_TAGS} 个")
    return tuple(normalized)


def _check_unit_interval(name: str, value: float) -> None:
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise MemoryValidationError(f"{name}必须在 0 到 1 之间")


def _has_control_chars(text: str) -> bool:
    return any(ord(character) < 32 and character not in "\n\t" for character in text)
