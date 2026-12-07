"""Durable 记忆管理的全部数据模型。

这些模型分成四组：

- 正式记忆的边界快照：``MemoryRecord``、``MemoryDraft``、``MemoryUpdate``；
- 候选与来源：``MemoryCandidate``、``Evidence``、``ProvenanceRecord``；
- 整合与审批：``ProposedChange``、``ConsolidationProposal``、``ApprovalRecord``；
- 服务返回结果：``ExtractionOutcome``、``ConsolidationOutcome``、``ProposalExecution``。

``MemoryRecord`` 是 Core Memory 的传输对象，不拥有正式存储。Durable 的 SQLite 只保存
候选、提案、审批、来源与执行结果；正式记忆始终由 Core Memory Repository 写入。
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from braid_durable.errors import DurableValidationError

if TYPE_CHECKING:
    from braid_durable.lifecycle import LifecycleRecord, MemoryVersion

__all__ = [
    "CANDIDATE_STATUSES",
    "CHANGE_OPERATIONS",
    "MEMORY_KINDS",
    "MEMORY_SCOPES",
    "PROPOSAL_STATUSES",
    "ApprovalRecord",
    "CandidateDraft",
    "CandidateStatus",
    "ChangeOperation",
    "ChangeResult",
    "ConflictInfo",
    "ConsolidationOutcome",
    "ConsolidationProposal",
    "Conversation",
    "ConversationTurn",
    "DurableStats",
    "Evidence",
    "ExtractionOutcome",
    "ExtractionRecord",
    "ExtractionRequest",
    "ExtractionResponse",
    "MemoryCandidate",
    "MemoryDraft",
    "MemoryHistory",
    "MemoryKind",
    "MemoryRecord",
    "MemoryScope",
    "MemorySnapshot",
    "MemoryUpdate",
    "ProposalChangeRef",
    "ProposalExecution",
    "ProposalStatus",
    "ProposedChange",
    "ProvenanceAction",
    "ProvenanceRecord",
    "content_digest",
    "new_id",
]

type MemoryKind = Literal["preference", "fact", "decision", "lesson", "workflow"]
type MemoryScope = Literal["user", "project", "session"]
type CandidateStatus = Literal["pending", "approved", "rejected", "applied", "failed"]
type ProposalStatus = Literal["pending", "approved", "rejected", "applied", "failed"]
type ChangeOperation = Literal["add", "update", "merge", "supersede", "noop", "conflict"]
type ChangeResultStatus = Literal["pending", "applied", "failed", "skipped"]
type ApprovalDecision = Literal["approved", "rejected"]
type ProvenanceAction = Literal[
    "extracted",
    "candidate_approved",
    "candidate_rejected",
    "proposed",
    "approved",
    "rejected",
    "applied",
    "failed",
    "skipped",
    "updated",
    "superseded",
    "archived",
    "restored",
    "deleted",
]
type SourceType = Literal["conversation", "manual", "document", "system"]

MEMORY_KINDS: tuple[MemoryKind, ...] = (
    "preference",
    "fact",
    "decision",
    "lesson",
    "workflow",
)
MEMORY_SCOPES: tuple[MemoryScope, ...] = ("user", "project", "session")
CANDIDATE_STATUSES: tuple[CandidateStatus, ...] = (
    "pending",
    "approved",
    "rejected",
    "applied",
    "failed",
)
PROPOSAL_STATUSES: tuple[ProposalStatus, ...] = (
    "pending",
    "approved",
    "rejected",
    "applied",
    "failed",
)
CHANGE_OPERATIONS: tuple[ChangeOperation, ...] = (
    "add",
    "update",
    "merge",
    "supersede",
    "noop",
    "conflict",
)

MAX_CONTENT_CHARS = 8_000
MAX_EVIDENCE_QUOTE_CHARS = 500
MAX_SOURCE_DETAIL_CHARS = 500
MAX_TAGS = 16
MAX_TAG_CHARS = 64
MAX_REASON_CHARS = 1_000
MAX_DIFF_LINES = 400

_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.:-]{2,127}$")
_CONTROL_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def new_id(prefix: str) -> str:
    """生成带类型前缀的 id。"""
    import uuid

    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def content_digest(content: str) -> str:
    """候选去重使用的稳定摘要：折叠空白并忽略大小写。"""
    normalized = " ".join(content.split()).casefold()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _require_text(name: str, value: str, *, limit: int, allow_empty: bool = False) -> str:
    normalized = value.strip()
    if not normalized and not allow_empty:
        raise DurableValidationError(f"{name}不能为空")
    if len(normalized) > limit:
        raise DurableValidationError(f"{name}不能超过 {limit} 字符")
    if _CONTROL_PATTERN.search(normalized):
        raise DurableValidationError(f"{name}包含控制字符")
    return normalized


def _check_unit_interval(name: str, value: float) -> None:
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise DurableValidationError(f"{name}必须在 0 到 1 之间")


def _check_choice[T: str](name: str, value: str, choices: tuple[T, ...]) -> None:
    if value not in choices:
        raise DurableValidationError(f"未知的{name}: {value!r}")


def _normalize_tags(tags: tuple[str, ...]) -> tuple[str, ...]:
    normalized: list[str] = []
    for raw in tags:
        tag = raw.strip().casefold()
        if not tag:
            continue
        if len(tag) > MAX_TAG_CHARS:
            raise DurableValidationError(f"单个标签不能超过 {MAX_TAG_CHARS} 字符")
        if _CONTROL_PATTERN.search(tag):
            raise DurableValidationError("标签包含控制字符")
        if tag not in normalized:
            normalized.append(tag)
    if len(normalized) > MAX_TAGS:
        raise DurableValidationError(f"标签不能超过 {MAX_TAGS} 个")
    return tuple(normalized)


@dataclass(slots=True, frozen=True)
class Evidence:
    """候选记忆的一段来源证据。

    ``turn_id`` 指向标准化 Conversation 里的一轮；``quote`` 只保存能定位的短片段，
    不保存整段会话。
    """

    turn_id: str
    quote: str
    role: Literal["user", "assistant", "system", "tool"] | None = None
    source_id: str | None = None

    def __post_init__(self) -> None:
        if not self.turn_id.strip():
            raise DurableValidationError("证据的轮次 id 不能为空")
        if len(self.turn_id) > 128:
            raise DurableValidationError("证据的轮次 id 过长")
        _require_text("证据片段", self.quote, limit=MAX_EVIDENCE_QUOTE_CHARS)
        if self.role is not None and self.role not in ("user", "assistant", "system", "tool"):
            raise DurableValidationError(f"未知的证据角色: {self.role!r}")
        if self.source_id is not None:
            _require_text("证据来源 id", self.source_id, limit=128)

    def to_payload(self) -> dict[str, object]:
        return {
            "turn_id": self.turn_id,
            "quote": self.quote,
            "role": self.role,
            "source_id": self.source_id,
        }

    @classmethod
    def from_payload(cls, payload: object) -> Evidence:
        if not isinstance(payload, dict):
            raise DurableValidationError("证据必须是对象")
        data = cast(dict[str, object], payload)
        return cls(
            turn_id=_payload_str(data, "turn_id"),
            quote=_payload_str(data, "quote"),
            role=_payload_role(data),
            source_id=_payload_optional_str(data, "source_id"),
        )


@dataclass(slots=True, frozen=True)
class ConversationTurn:
    """标准化会话里的一轮。"""

    turn_id: str
    role: Literal["user", "assistant", "system", "tool"]
    content: str
    timestamp: int | None = None

    def __post_init__(self) -> None:
        if not self.turn_id.strip():
            raise DurableValidationError("会话轮次 id 不能为空")
        if len(self.turn_id) > 128:
            raise DurableValidationError("会话轮次 id 过长")
        if self.role not in ("user", "assistant", "system", "tool"):
            raise DurableValidationError(f"未知的会话角色: {self.role!r}")
        _require_text("会话轮次内容", self.content, limit=20_000)
        if self.timestamp is not None and self.timestamp < 0:
            raise DurableValidationError("会话轮次时间戳不能为负")


@dataclass(slots=True, frozen=True)
class Conversation:
    """与具体 Agent Session 无关的会话输入。

    ``source_available`` 表示调用方是否仍然保留原始会话。Durable 不复制整段会话，
    只保存来源 id、轮次 id 与短证据；来源不可访问时，来源记录会明确标记。
    """

    conversation_id: str
    turns: tuple[ConversationTurn, ...]
    source_available: bool = True
    metadata: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        _require_text("会话 id", self.conversation_id, limit=128)
        if not self.turns:
            raise DurableValidationError("会话至少需要一轮")
        if len(self.turns) > 2_000:
            raise DurableValidationError("单个会话不能超过 2000 轮")
        ids = [turn.turn_id for turn in self.turns]
        if len(set(ids)) != len(ids):
            raise DurableValidationError("会话轮次 id 不能重复")
        for key, value in self.metadata:
            _require_text("会话元数据键", key, limit=64)
            _require_text("会话元数据值", value, limit=500, allow_empty=True)

    @property
    def total_chars(self) -> int:
        return sum(len(turn.content) for turn in self.turns)

    def digest(self) -> str:
        """会话内容的稳定摘要，用于同源重复提取的幂等判断。"""
        payload = {
            "conversation_id": self.conversation_id,
            "turns": [
                {
                    "turn_id": turn.turn_id,
                    "role": turn.role,
                    "content": turn.content,
                }
                for turn in self.turns
            ],
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(slots=True, frozen=True)
class MemoryRecord:
    """Core Memory 的正式记忆传输对象。

    字段与 Core Memory 的 ``MemoryEntry`` 一一对应；``updated_at`` 同时充当乐观并发
    检查的版本标记。
    """

    id: str
    content: str
    kind: MemoryKind
    scope: MemoryScope
    tags: tuple[str, ...]
    importance: float
    confidence: float
    source_kind: Literal["user", "agent"]
    source_detail: str
    session_id: str | None
    created_at: int
    updated_at: int

    def __post_init__(self) -> None:
        if not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的记忆 id: {self.id!r}")
        object.__setattr__(
            self, "content", _require_text("记忆内容", self.content, limit=MAX_CONTENT_CHARS)
        )
        _check_choice("记忆类别", self.kind, MEMORY_KINDS)
        _check_choice("记忆范围", self.scope, MEMORY_SCOPES)
        _check_unit_interval("重要性", self.importance)
        _check_unit_interval("置信度", self.confidence)
        if self.source_kind not in ("user", "agent"):
            raise DurableValidationError(f"未知的记忆来源: {self.source_kind!r}")
        object.__setattr__(
            self,
            "source_detail",
            _require_text(
                "来源说明", self.source_detail, limit=MAX_SOURCE_DETAIL_CHARS, allow_empty=True
            ),
        )
        if self.created_at < 0 or self.updated_at < 0:
            raise DurableValidationError("时间戳不能为负")
        if self.updated_at < self.created_at:
            raise DurableValidationError("更新时间不能早于创建时间")
        object.__setattr__(self, "tags", _normalize_tags(self.tags))

    def snapshot(self) -> MemorySnapshot:
        return MemorySnapshot(
            content=self.content,
            kind=self.kind,
            tags=self.tags,
            importance=self.importance,
            confidence=self.confidence,
            updated_at=self.updated_at,
        )


@dataclass(slots=True, frozen=True)
class MemoryDraft:
    """新增正式记忆的输入。"""

    content: str
    kind: MemoryKind
    scope: MemoryScope
    tags: tuple[str, ...] = ()
    importance: float = 0.6
    confidence: float = 1.0
    source_kind: Literal["user", "agent"] = "user"
    source_detail: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "content", _require_text("记忆内容", self.content, limit=MAX_CONTENT_CHARS)
        )
        _check_choice("记忆类别", self.kind, MEMORY_KINDS)
        _check_choice("记忆范围", self.scope, MEMORY_SCOPES)
        _check_unit_interval("重要性", self.importance)
        _check_unit_interval("置信度", self.confidence)
        if self.source_kind not in ("user", "agent"):
            raise DurableValidationError(f"未知的记忆来源: {self.source_kind!r}")
        if self.source_kind == "agent" and self.confidence >= 1.0:
            raise DurableValidationError("Agent 推断的记忆置信度必须低于 1")
        object.__setattr__(
            self,
            "source_detail",
            _require_text(
                "来源说明", self.source_detail, limit=MAX_SOURCE_DETAIL_CHARS, allow_empty=True
            ),
        )
        object.__setattr__(self, "tags", _normalize_tags(self.tags))


@dataclass(slots=True, frozen=True)
class MemoryUpdate:
    """更新正式记忆的完整目标状态。"""

    content: str
    kind: MemoryKind
    tags: tuple[str, ...]
    importance: float
    confidence: float
    expected_updated_at: int

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "content", _require_text("记忆内容", self.content, limit=MAX_CONTENT_CHARS)
        )
        _check_choice("记忆类别", self.kind, MEMORY_KINDS)
        _check_unit_interval("重要性", self.importance)
        _check_unit_interval("置信度", self.confidence)
        if self.expected_updated_at < 0:
            raise DurableValidationError("版本标记不能为负")
        object.__setattr__(self, "tags", _normalize_tags(self.tags))


@dataclass(slots=True, frozen=True)
class MemorySnapshot:
    """提案里的修改前与修改后状态。"""

    content: str
    kind: MemoryKind
    tags: tuple[str, ...]
    importance: float
    confidence: float
    updated_at: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "content", _require_text("记忆内容", self.content, limit=MAX_CONTENT_CHARS)
        )
        _check_choice("记忆类别", self.kind, MEMORY_KINDS)
        _check_unit_interval("重要性", self.importance)
        _check_unit_interval("置信度", self.confidence)
        if self.updated_at is not None and self.updated_at < 0:
            raise DurableValidationError("版本标记不能为负")
        object.__setattr__(self, "tags", _normalize_tags(self.tags))

    def to_payload(self) -> dict[str, object]:
        return {
            "content": self.content,
            "kind": self.kind,
            "tags": list(self.tags),
            "importance": self.importance,
            "confidence": self.confidence,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_payload(cls, payload: object) -> MemorySnapshot:
        if not isinstance(payload, dict):
            raise DurableValidationError("记忆快照必须是对象")
        data = cast(dict[str, object], payload)
        return cls(
            content=_payload_str(data, "content"),
            kind=_payload_kind(data),
            tags=_payload_tags(data),
            importance=_payload_float(data, "importance"),
            confidence=_payload_float(data, "confidence"),
            updated_at=_payload_optional_int(data, "updated_at"),
        )


@dataclass(slots=True, frozen=True)
class CandidateDraft:
    """Extractor 返回的未经验证候选。"""

    content: str
    kind: MemoryKind
    scope: MemoryScope
    tags: tuple[str, ...] = ()
    importance: float = 0.6
    confidence: float = 0.6
    source_kind: Literal["user", "agent"] = "agent"
    source_detail: str = ""
    evidence: tuple[Evidence, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "content", _require_text("候选内容", self.content, limit=MAX_CONTENT_CHARS)
        )
        _check_choice("记忆类别", self.kind, MEMORY_KINDS)
        _check_choice("记忆范围", self.scope, MEMORY_SCOPES)
        _check_unit_interval("重要性", self.importance)
        _check_unit_interval("置信度", self.confidence)
        if self.source_kind not in ("user", "agent"):
            raise DurableValidationError(f"未知的候选来源: {self.source_kind!r}")
        object.__setattr__(
            self,
            "source_detail",
            _require_text(
                "来源说明", self.source_detail, limit=MAX_SOURCE_DETAIL_CHARS, allow_empty=True
            ),
        )
        object.__setattr__(self, "tags", _normalize_tags(self.tags))


@dataclass(slots=True, frozen=True)
class ExtractionRequest:
    """一次提取请求。"""

    conversation: Conversation
    scope: MemoryScope
    existing_memories: tuple[MemoryRecord, ...] = ()
    max_candidates: int = 20
    max_chars: int = 48_000

    def __post_init__(self) -> None:
        _check_choice("记忆范围", self.scope, MEMORY_SCOPES)
        if self.max_candidates <= 0:
            raise DurableValidationError("最大候选数必须大于 0")
        if self.max_chars <= 0:
            raise DurableValidationError("最大输入字符数必须大于 0")


@dataclass(slots=True, frozen=True)
class ExtractionResponse:
    """Extractor 的原始输出。候选仍需经过服务层验证。"""

    candidates: tuple[CandidateDraft, ...]
    warnings: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class ExtractionRecord:
    """一次持久化的提取记录。只保存来源摘要与警告，不保存整段会话。"""

    id: str
    conversation_id: str
    scope: MemoryScope
    namespace: str
    source_digest: str
    extractor: str
    source_available: bool
    created_at: int
    candidate_count: int
    warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.id.startswith("ext-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的提取 id: {self.id!r}")
        _require_text("会话 id", self.conversation_id, limit=128)
        _check_choice("记忆范围", self.scope, MEMORY_SCOPES)
        _require_text("命名空间", self.namespace, limit=200)
        _require_text("来源摘要", self.source_digest, limit=128)
        _require_text("提取器名称", self.extractor, limit=200)
        if self.created_at < 0:
            raise DurableValidationError("时间戳不能为负")
        if self.candidate_count < 0:
            raise DurableValidationError("候选数量不能为负")


@dataclass(slots=True, frozen=True)
class MemoryCandidate:
    """尚未进入正式记忆的候选。"""

    id: str
    content: str
    kind: MemoryKind
    scope: MemoryScope
    namespace: str
    tags: tuple[str, ...]
    importance: float
    confidence: float
    source_kind: Literal["user", "agent"]
    source_detail: str
    evidence: tuple[Evidence, ...]
    extraction_id: str
    status: CandidateStatus
    created_at: int
    updated_at: int
    review_note: str = ""
    rejection_reason: str = ""
    applied_memory_id: str | None = None
    proposal_id: str | None = None

    def __post_init__(self) -> None:
        if not self.id.startswith("cand-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的候选 id: {self.id!r}")
        object.__setattr__(
            self, "content", _require_text("候选内容", self.content, limit=MAX_CONTENT_CHARS)
        )
        _check_choice("记忆类别", self.kind, MEMORY_KINDS)
        _check_choice("记忆范围", self.scope, MEMORY_SCOPES)
        _require_text("命名空间", self.namespace, limit=200)
        _check_unit_interval("重要性", self.importance)
        _check_unit_interval("置信度", self.confidence)
        if self.source_kind not in ("user", "agent"):
            raise DurableValidationError(f"未知的候选来源: {self.source_kind!r}")
        if self.source_kind == "agent" and self.confidence >= 1.0:
            raise DurableValidationError("Agent 推断的候选置信度必须低于 1")
        object.__setattr__(
            self,
            "source_detail",
            _require_text(
                "来源说明", self.source_detail, limit=MAX_SOURCE_DETAIL_CHARS, allow_empty=True
            ),
        )
        if not self.extraction_id.startswith("ext-") or not _ID_PATTERN.fullmatch(
            self.extraction_id
        ):
            raise DurableValidationError(f"非法的提取 id: {self.extraction_id!r}")
        _check_choice("候选状态", self.status, CANDIDATE_STATUSES)
        if self.created_at < 0 or self.updated_at < 0:
            raise DurableValidationError("时间戳不能为负")
        if self.updated_at < self.created_at:
            raise DurableValidationError("更新时间不能早于创建时间")
        object.__setattr__(self, "tags", _normalize_tags(self.tags))
        object.__setattr__(
            self,
            "review_note",
            _require_text("审核说明", self.review_note, limit=MAX_REASON_CHARS, allow_empty=True),
        )
        object.__setattr__(
            self,
            "rejection_reason",
            _require_text(
                "拒绝原因", self.rejection_reason, limit=MAX_REASON_CHARS, allow_empty=True
            ),
        )

    @property
    def content_hash(self) -> str:
        return content_digest(self.content)


@dataclass(slots=True, frozen=True)
class ConflictInfo:
    """无法自动判断的冲突。"""

    kind: Literal["polarity", "numeric", "kind", "ambiguous", "batch"]
    description: str
    memory_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.kind not in ("polarity", "numeric", "kind", "ambiguous", "batch"):
            raise DurableValidationError(f"未知的冲突类型: {self.kind!r}")
        _require_text("冲突说明", self.description, limit=MAX_REASON_CHARS)
        for memory_id in self.memory_ids:
            if not _ID_PATTERN.fullmatch(memory_id):
                raise DurableValidationError(f"非法的记忆 id: {memory_id!r}")

    def to_payload(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "description": self.description,
            "memory_ids": list(self.memory_ids),
        }

    @classmethod
    def from_payload(cls, payload: object) -> ConflictInfo:
        if not isinstance(payload, dict):
            raise DurableValidationError("冲突信息必须是对象")
        data = cast(dict[str, object], payload)
        return cls(
            kind=_payload_conflict_kind(data),
            description=_payload_str(data, "description"),
            memory_ids=_payload_str_list(data, "memory_ids"),
        )


@dataclass(slots=True, frozen=True)
class ProposedChange:
    """提案里的一项变更。"""

    index: int
    operation: ChangeOperation
    candidate_id: str
    target_memory_id: str | None
    before: MemorySnapshot | None
    after: MemorySnapshot | None
    reason: str
    evidence: tuple[Evidence, ...]
    confidence: float
    expected_updated_at: int | None
    conflict: ConflictInfo | None
    diff: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.index < 0:
            raise DurableValidationError("变更序号不能为负")
        _check_choice("变更操作", self.operation, CHANGE_OPERATIONS)
        if not _ID_PATTERN.fullmatch(self.candidate_id):
            raise DurableValidationError(f"非法的候选 id: {self.candidate_id!r}")
        if self.target_memory_id is not None and not _ID_PATTERN.fullmatch(self.target_memory_id):
            raise DurableValidationError(f"非法的记忆 id: {self.target_memory_id!r}")
        _check_unit_interval("置信度", self.confidence)
        _require_text("变更原因", self.reason, limit=MAX_REASON_CHARS)
        if len(self.diff) > MAX_DIFF_LINES:
            raise DurableValidationError(f"Diff 不能超过 {MAX_DIFF_LINES} 行")
        for line in self.diff:
            if _CONTROL_PATTERN.search(line):
                raise DurableValidationError("Diff 包含控制字符")
        if self.operation == "add":
            if self.target_memory_id is not None or self.before is not None:
                raise DurableValidationError("新增变更不能带目标记忆或修改前状态")
            if self.after is None or self.conflict is not None:
                raise DurableValidationError("新增变更必须带修改后状态")
        elif self.operation in ("update", "merge", "supersede"):
            if self.target_memory_id is None or self.before is None or self.after is None:
                raise DurableValidationError("修改类变更必须带目标记忆与修改前后状态")
            if self.expected_updated_at is None or self.conflict is not None:
                raise DurableValidationError("修改类变更必须带版本标记")
        elif self.operation == "noop":
            if self.target_memory_id is None or self.before is None:
                raise DurableValidationError("无操作变更必须带目标记忆")
            if self.expected_updated_at is not None or self.conflict is not None:
                raise DurableValidationError("无操作变更不能带版本标记或冲突")
        else:
            if self.target_memory_id is None or self.before is None or self.after is None:
                raise DurableValidationError("冲突变更必须带目标记忆与修改前后状态")
            if self.conflict is None:
                raise DurableValidationError("冲突变更必须带冲突信息")

    def to_payload(self) -> dict[str, object]:
        return {
            "index": self.index,
            "operation": self.operation,
            "candidate_id": self.candidate_id,
            "target_memory_id": self.target_memory_id,
            "before": None if self.before is None else self.before.to_payload(),
            "after": None if self.after is None else self.after.to_payload(),
            "reason": self.reason,
            "evidence": [item.to_payload() for item in self.evidence],
            "confidence": self.confidence,
            "expected_updated_at": self.expected_updated_at,
            "conflict": None if self.conflict is None else self.conflict.to_payload(),
            "diff": list(self.diff),
        }

    @classmethod
    def from_payload(cls, payload: object) -> ProposedChange:
        if not isinstance(payload, dict):
            raise DurableValidationError("变更必须是对象")
        data = cast(dict[str, object], payload)
        before = data.get("before")
        after = data.get("after")
        conflict = data.get("conflict")
        return cls(
            index=_payload_int(data, "index"),
            operation=_payload_operation(data),
            candidate_id=_payload_str(data, "candidate_id"),
            target_memory_id=_payload_optional_str(data, "target_memory_id"),
            before=None if before is None else MemorySnapshot.from_payload(before),
            after=None if after is None else MemorySnapshot.from_payload(after),
            reason=_payload_str(data, "reason"),
            evidence=tuple(
                Evidence.from_payload(item) for item in _payload_object_list(data, "evidence")
            ),
            confidence=_payload_float(data, "confidence"),
            expected_updated_at=_payload_optional_int(data, "expected_updated_at"),
            conflict=None if conflict is None else ConflictInfo.from_payload(conflict),
            diff=_payload_str_list(data, "diff"),
        )


@dataclass(slots=True, frozen=True)
class ConsolidationProposal:
    """一次整合产生的可审查提案。"""

    id: str
    status: ProposalStatus
    scope: MemoryScope
    namespace: str
    candidate_ids: tuple[str, ...]
    target_memory_ids: tuple[str, ...]
    changes: tuple[ProposedChange, ...]
    conflict_summary: str
    created_at: int
    reviewed_at: int | None = None
    approval_id: str | None = None
    note: str = ""

    def __post_init__(self) -> None:
        if not self.id.startswith("prop-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的提案 id: {self.id!r}")
        _check_choice("提案状态", self.status, PROPOSAL_STATUSES)
        _check_choice("记忆范围", self.scope, MEMORY_SCOPES)
        _require_text("命名空间", self.namespace, limit=200)
        if not self.candidate_ids:
            raise DurableValidationError("提案至少需要一个候选")
        if len(set(self.candidate_ids)) != len(self.candidate_ids):
            raise DurableValidationError("提案里的候选 id 不能重复")
        for candidate_id in self.candidate_ids:
            if not _ID_PATTERN.fullmatch(candidate_id):
                raise DurableValidationError(f"非法的候选 id: {candidate_id!r}")
        if len(set(self.target_memory_ids)) != len(self.target_memory_ids):
            raise DurableValidationError("提案里的目标记忆 id 不能重复")
        for memory_id in self.target_memory_ids:
            if not _ID_PATTERN.fullmatch(memory_id):
                raise DurableValidationError(f"非法的记忆 id: {memory_id!r}")
        if not self.changes:
            raise DurableValidationError("提案至少需要一项变更")
        expected = tuple(range(len(self.changes)))
        if tuple(change.index for change in self.changes) != expected:
            raise DurableValidationError("变更序号必须从 0 连续排列")
        if tuple(change.candidate_id for change in self.changes) != self.candidate_ids:
            raise DurableValidationError("提案候选与变更顺序不一致")
        expected_targets = tuple(
            dict.fromkeys(
                change.target_memory_id
                for change in self.changes
                if change.target_memory_id is not None
            )
        )
        if expected_targets != self.target_memory_ids:
            raise DurableValidationError("提案目标记忆与变更内容不一致")
        if self.created_at < 0:
            raise DurableValidationError("时间戳不能为负")
        if self.reviewed_at is not None and self.reviewed_at < self.created_at:
            raise DurableValidationError("审核时间不能早于创建时间")
        object.__setattr__(
            self,
            "conflict_summary",
            _require_text(
                "冲突摘要", self.conflict_summary, limit=MAX_REASON_CHARS, allow_empty=True
            ),
        )
        object.__setattr__(
            self,
            "note",
            _require_text("审核说明", self.note, limit=MAX_REASON_CHARS, allow_empty=True),
        )

    @property
    def has_conflicts(self) -> bool:
        return any(change.operation == "conflict" for change in self.changes)


@dataclass(slots=True, frozen=True)
class ApprovalRecord:
    """一次提案审批。一个提案只有一条审批记录。"""

    id: str
    proposal_id: str
    decision: ApprovalDecision
    reviewer: str
    note: str
    created_at: int

    def __post_init__(self) -> None:
        if not self.id.startswith("apr-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的审批 id: {self.id!r}")
        if not self.proposal_id.startswith("prop-"):
            raise DurableValidationError(f"非法的提案 id: {self.proposal_id!r}")
        if self.decision not in ("approved", "rejected"):
            raise DurableValidationError(f"未知的审批决定: {self.decision!r}")
        _require_text("审批人", self.reviewer, limit=200, allow_empty=True)
        object.__setattr__(
            self,
            "note",
            _require_text("审批说明", self.note, limit=MAX_REASON_CHARS, allow_empty=True),
        )
        if self.created_at < 0:
            raise DurableValidationError("时间戳不能为负")


@dataclass(slots=True, frozen=True)
class ChangeResult:
    """提案里一项变更的执行结果。"""

    proposal_id: str
    change_index: int
    status: ChangeResultStatus
    memory_id: str | None = None
    error: str = ""
    applied_at: int | None = None

    def __post_init__(self) -> None:
        if not self.proposal_id.startswith("prop-"):
            raise DurableValidationError(f"非法的提案 id: {self.proposal_id!r}")
        if self.change_index < 0:
            raise DurableValidationError("变更序号不能为负")
        if self.status not in ("pending", "applied", "failed", "skipped"):
            raise DurableValidationError(f"未知的变更结果状态: {self.status!r}")
        if self.memory_id is not None and not _ID_PATTERN.fullmatch(self.memory_id):
            raise DurableValidationError(f"非法的记忆 id: {self.memory_id!r}")
        if self.applied_at is not None and self.applied_at < 0:
            raise DurableValidationError("时间戳不能为负")


@dataclass(slots=True, frozen=True)
class ProvenanceRecord:
    """一条来源记录。"""

    id: str
    action: ProvenanceAction
    source_type: SourceType
    created_at: int
    memory_id: str | None = None
    candidate_id: str | None = None
    extraction_id: str | None = None
    proposal_id: str | None = None
    approval_id: str | None = None
    source_id: str | None = None
    source_locator: str | None = None
    evidence_quote: str = ""
    detail: str = ""
    source_available: bool = False
    namespace: str = ""

    def __post_init__(self) -> None:
        if not self.id.startswith("prov-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的来源记录 id: {self.id!r}")
        if self.action not in (
            "extracted",
            "candidate_approved",
            "candidate_rejected",
            "proposed",
            "approved",
            "rejected",
            "applied",
            "failed",
            "skipped",
            "updated",
            "superseded",
            "archived",
            "restored",
            "deleted",
        ):
            raise DurableValidationError(f"未知的来源动作: {self.action!r}")
        if self.source_type not in ("conversation", "manual", "document", "system"):
            raise DurableValidationError(f"未知的来源类型: {self.source_type!r}")
        if self.created_at < 0:
            raise DurableValidationError("时间戳不能为负")
        object.__setattr__(
            self,
            "evidence_quote",
            _require_text(
                "证据片段", self.evidence_quote, limit=MAX_EVIDENCE_QUOTE_CHARS, allow_empty=True
            ),
        )
        object.__setattr__(
            self,
            "detail",
            _require_text("来源说明", self.detail, limit=MAX_REASON_CHARS, allow_empty=True),
        )
        object.__setattr__(
            self,
            "namespace",
            _require_text("命名空间", self.namespace, limit=200, allow_empty=True),
        )


@dataclass(slots=True, frozen=True)
class ExtractionOutcome:
    """一次提取的结果。"""

    extraction: ExtractionRecord
    candidates: tuple[MemoryCandidate, ...]
    warnings: tuple[str, ...]
    reused: bool
    created_count: int
    reused_count: int


@dataclass(slots=True, frozen=True)
class ConsolidationOutcome:
    """一次整合的结果。"""

    proposal: ConsolidationProposal
    created: bool
    warnings: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class ProposalExecution:
    """一次提案执行的结果。"""

    proposal: ConsolidationProposal
    results: tuple[ChangeResult, ...]
    applied_count: int
    failed_count: int
    skipped_count: int


@dataclass(slots=True, frozen=True)
class ProposalChangeRef:
    """一条正式记忆关联到的历史变更。"""

    proposal_id: str
    proposal_status: ProposalStatus
    change: ProposedChange


@dataclass(slots=True, frozen=True)
class MemoryHistory:
    """一条正式记忆的来源记录与历史变更。"""

    memory_id: str
    provenance: tuple[ProvenanceRecord, ...]
    changes: tuple[ProposalChangeRef, ...]
    versions: tuple[MemoryVersion, ...] = ()
    lifecycle: LifecycleRecord | None = None


@dataclass(slots=True, frozen=True)
class DurableStats:
    """Durable 状态计数。"""

    extractions: int
    candidates_by_status: tuple[tuple[CandidateStatus, int], ...]
    proposals_by_status: tuple[tuple[ProposalStatus, int], ...]
    conflicts: int
    provenance_records: int
    lifecycle_by_state: tuple[tuple[str, int], ...] = ()
    versions: int = 0
    indexed_memories: int = 0
    stale_index_entries: int = 0
    embedding_profile: str = ""


def _payload_str(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str):
        raise DurableValidationError(f"{key} 必须是字符串")
    return value


def _payload_optional_str(payload: dict[str, object], key: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise DurableValidationError(f"{key} 必须是字符串或 null")
    return value


def _payload_int(payload: dict[str, object], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise DurableValidationError(f"{key} 必须是整数")
    return value


def _payload_optional_int(payload: dict[str, object], key: str) -> int | None:
    value = payload.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise DurableValidationError(f"{key} 必须是整数或 null")
    return value


def _payload_float(payload: dict[str, object], key: str) -> float:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DurableValidationError(f"{key} 必须是数字")
    return float(value)


def _payload_tags(payload: dict[str, object]) -> tuple[str, ...]:
    return _payload_str_list(payload, "tags")


def _payload_str_list(payload: dict[str, object], key: str) -> tuple[str, ...]:
    value = payload.get(key)
    if value is None:
        return ()
    if not isinstance(value, list):
        raise DurableValidationError(f"{key} 必须是字符串数组")
    items: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str):
            raise DurableValidationError(f"{key} 必须是字符串数组")
        items.append(item)
    return tuple(items)


def _payload_object_list(payload: dict[str, object], key: str) -> tuple[object, ...]:
    value = payload.get(key)
    if value is None:
        return ()
    if not isinstance(value, list):
        raise DurableValidationError(f"{key} 必须是数组")
    return tuple(cast(list[object], value))


def _payload_role(
    payload: dict[str, object],
) -> Literal["user", "assistant", "system", "tool"] | None:
    value = payload.get("role")
    if value is None:
        return None
    if value not in ("user", "assistant", "system", "tool"):
        raise DurableValidationError(f"未知的证据角色: {value!r}")
    return value


def _payload_kind(payload: dict[str, object]) -> MemoryKind:
    value = _payload_str(payload, "kind")
    if value not in MEMORY_KINDS:
        raise DurableValidationError(f"未知的记忆类别: {value!r}")
    return value


def _payload_operation(payload: dict[str, object]) -> ChangeOperation:
    value = _payload_str(payload, "operation")
    if value not in CHANGE_OPERATIONS:
        raise DurableValidationError(f"未知的变更操作: {value!r}")
    return value


def _payload_conflict_kind(
    payload: dict[str, object],
) -> Literal["polarity", "numeric", "kind", "ambiguous", "batch"]:
    value = _payload_str(payload, "kind")
    if value not in ("polarity", "numeric", "kind", "ambiguous", "batch"):
        raise DurableValidationError(f"未知的冲突类型: {value!r}")
    return value
