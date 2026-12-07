"""自动化、协作与治理的数据模型。

这些对象描述“谁在什么授权下，对哪些记忆执行什么操作”。它们不保存正式记忆正文；
正式内容仍然由 ``MemoryRepository`` 提供。自动化任务、共享授权、贡献记录与审计
记录都属于管理数据。
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal, cast

from braid_durable.errors import DurableValidationError
from braid_durable.models import (
    CHANGE_OPERATIONS,
    MEMORY_KINDS,
    MEMORY_SCOPES,
    ChangeOperation,
    MemoryKind,
    MemoryScope,
)

__all__ = [
    "AGENT_KINDS",
    "AUTOMATION_JOB_KINDS",
    "AUTOMATION_JOB_STATUSES",
    "AUTOMATION_ORIGINS",
    "AUTOMATION_TRIGGERS",
    "CURATOR_CATEGORIES",
    "MEMORY_PERMISSIONS",
    "AgentIdentity",
    "AgentKind",
    "AuditEvent",
    "AutomationEvent",
    "AutomationJob",
    "AutomationJobKind",
    "AutomationJobStatus",
    "AutomationMetrics",
    "AutomationOrigin",
    "AutomationPolicy",
    "AutomationStatus",
    "AutomationTrigger",
    "ContributionOutcome",
    "ContributionRecord",
    "ContributionStatus",
    "CuratorCategory",
    "CuratorFinding",
    "CuratorMode",
    "CuratorReport",
    "CuratorStatus",
    "MemoryGrant",
    "MemoryPermission",
    "QualityMetrics",
    "SharedMemoryHit",
]

type AgentKind = Literal["user", "main", "subagent", "other", "curator"]
type MemoryPermission = Literal["read", "search", "contribute", "propose", "approve", "manage"]
type AutomationTrigger = Literal[
    "manual",
    "agent_end",
    "compaction_end",
    "session_shutdown",
    "scheduler",
    "maintenance",
    "curator",
    "contribution",
    "api",
]
type AutomationJobKind = Literal["extraction", "consolidation", "curator", "maintenance"]
type AutomationJobStatus = Literal[
    "queued",
    "running",
    "succeeded",
    "partially_succeeded",
    "failed",
    "cancelled",
]
type AutomationOrigin = Literal["user", "agent", "automation", "curator", "system"]
type ContributionStatus = Literal["pending", "proposed", "adopted", "rejected", "failed"]
type CuratorMode = Literal["manual", "event", "scheduled", "maintenance"]
type CuratorStatus = Literal["running", "succeeded", "failed"]
type CuratorCategory = Literal[
    "duplicate",
    "near_duplicate",
    "expired",
    "archive_candidate",
    "conflict",
    "low_quality_candidate",
    "missing_provenance",
    "unavailable_provenance",
    "index_issue",
    "low_confidence",
]

AGENT_KINDS: tuple[AgentKind, ...] = ("user", "main", "subagent", "other", "curator")
MEMORY_PERMISSIONS: tuple[MemoryPermission, ...] = (
    "read",
    "search",
    "contribute",
    "propose",
    "approve",
    "manage",
)
AUTOMATION_TRIGGERS: tuple[AutomationTrigger, ...] = (
    "manual",
    "agent_end",
    "compaction_end",
    "session_shutdown",
    "scheduler",
    "maintenance",
    "curator",
    "contribution",
    "api",
)
AUTOMATION_JOB_KINDS: tuple[AutomationJobKind, ...] = (
    "extraction",
    "consolidation",
    "curator",
    "maintenance",
)
AUTOMATION_JOB_STATUSES: tuple[AutomationJobStatus, ...] = (
    "queued",
    "running",
    "succeeded",
    "partially_succeeded",
    "failed",
    "cancelled",
)
AUTOMATION_ORIGINS: tuple[AutomationOrigin, ...] = (
    "user",
    "agent",
    "automation",
    "curator",
    "system",
)
CURATOR_CATEGORIES: tuple[CuratorCategory, ...] = (
    "duplicate",
    "near_duplicate",
    "expired",
    "archive_candidate",
    "conflict",
    "low_quality_candidate",
    "missing_provenance",
    "unavailable_provenance",
    "index_issue",
    "low_confidence",
)

_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.:-]{2,127}$")
_CONTROL_PATTERN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def _text(name: str, value: str, *, limit: int, allow_empty: bool = False) -> str:
    normalized = value.strip()
    if not normalized and not allow_empty:
        raise DurableValidationError(f"{name}不能为空")
    if len(normalized) > limit:
        raise DurableValidationError(f"{name}不能超过 {limit} 字符")
    if _CONTROL_PATTERN.search(normalized):
        raise DurableValidationError(f"{name}包含控制字符")
    return normalized


def _choice[T: str](name: str, value: str, choices: tuple[T, ...]) -> None:
    if value not in choices:
        raise DurableValidationError(f"未知的{name}: {value!r}")


def _unique[T](name: str, values: tuple[T, ...]) -> None:
    if len(set(values)) != len(values):
        raise DurableValidationError(f"{name}不能重复")


@dataclass(slots=True, frozen=True)
class AgentIdentity:
    """一次记忆访问的发起主体。

    ``subagent`` 与 ``other`` 的基线权限只允许只读；写入与审批必须来自显式授权。
    ``curator`` 不允许拥有审批与授权管理权限。
    """

    id: str
    kind: AgentKind
    scopes: tuple[MemoryScope, ...] = ()
    permissions: tuple[MemoryPermission, ...] = ()
    parent_id: str | None = None
    session_id: str | None = None
    authorization: str = ""

    def __post_init__(self) -> None:
        if not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的 Agent id: {self.id!r}")
        _choice("Agent 类型", self.kind, AGENT_KINDS)
        _unique("Agent 范围", self.scopes)
        _unique("Agent 权限", self.permissions)
        for scope in self.scopes:
            _choice("记忆范围", scope, MEMORY_SCOPES)
        for permission in self.permissions:
            _choice("记忆权限", permission, MEMORY_PERMISSIONS)
        if self.parent_id is not None and not _ID_PATTERN.fullmatch(self.parent_id):
            raise DurableValidationError(f"非法的父 Agent id: {self.parent_id!r}")
        if self.session_id is not None:
            _text("会话 id", self.session_id, limit=128)
        object.__setattr__(
            self,
            "authorization",
            _text("授权来源", self.authorization, limit=200, allow_empty=True),
        )
        if self.kind in ("subagent", "other"):
            disallowed = set(self.permissions) - {"read", "search"}
            if disallowed:
                raise DurableValidationError(
                    "subagent 与 other 的基线权限只能是 read 与 search；"
                    "写入与审批必须通过显式共享授权"
                )
        if self.kind == "curator" and set(self.permissions) & {"approve", "manage"}:
            raise DurableValidationError("Curator 不能拥有审批或授权管理权限")

    @classmethod
    def user(cls, agent_id: str = "user") -> AgentIdentity:
        return cls(
            id=agent_id,
            kind="user",
            scopes=MEMORY_SCOPES,
            permissions=MEMORY_PERMISSIONS,
            authorization="owner",
        )

    @classmethod
    def main_agent(
        cls,
        agent_id: str,
        *,
        scopes: tuple[MemoryScope, ...],
        session_id: str | None = None,
    ) -> AgentIdentity:
        return cls(
            id=agent_id,
            kind="main",
            scopes=scopes,
            permissions=("read", "search", "contribute", "propose"),
            session_id=session_id,
            authorization="session",
        )

    @classmethod
    def subagent(
        cls,
        agent_id: str,
        *,
        parent_id: str,
        session_id: str | None,
        scopes: tuple[MemoryScope, ...] = (),
    ) -> AgentIdentity:
        return cls(
            id=agent_id,
            kind="subagent",
            scopes=scopes,
            permissions=("read", "search") if scopes else (),
            parent_id=parent_id,
            session_id=session_id,
            authorization="subagent-definition",
        )

    @classmethod
    def other(cls, agent_id: str, *, authorization: str) -> AgentIdentity:
        return cls(
            id=agent_id,
            kind="other",
            authorization=authorization,
        )

    @classmethod
    def curator(cls, agent_id: str, *, scopes: tuple[MemoryScope, ...]) -> AgentIdentity:
        return cls(
            id=agent_id,
            kind="curator",
            scopes=scopes,
            permissions=("read", "search", "contribute", "propose"),
            authorization="curator-policy",
        )


@dataclass(slots=True, frozen=True)
class MemoryGrant:
    """一条显式共享授权。

    ``memory_ids`` 为空表示授权覆盖整个 Scope；非空时只允许访问列出的记忆引用。
    """

    id: str
    grantee_id: str
    grantee_kind: AgentKind
    owner_id: str
    scope: MemoryScope
    namespace: str
    permissions: tuple[MemoryPermission, ...]
    memory_ids: tuple[str, ...]
    issued_by: str
    issued_at: int
    expires_at: int | None = None
    revoked_at: int | None = None
    revoke_reason: str = ""
    source: str = "manual"

    def __post_init__(self) -> None:
        if not self.id.startswith("grant-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的授权 id: {self.id!r}")
        if not _ID_PATTERN.fullmatch(self.grantee_id):
            raise DurableValidationError(f"非法的被授权 Agent id: {self.grantee_id!r}")
        _choice("被授权 Agent 类型", self.grantee_kind, AGENT_KINDS)
        if self.grantee_kind == "user":
            raise DurableValidationError("用户不需要共享授权")
        if not _ID_PATTERN.fullmatch(self.owner_id):
            raise DurableValidationError(f"非法的记忆所有者 id: {self.owner_id!r}")
        _choice("记忆范围", self.scope, MEMORY_SCOPES)
        object.__setattr__(
            self,
            "namespace",
            _text("授权命名空间", self.namespace, limit=200),
        )
        _unique("授权权限", self.permissions)
        if not self.permissions:
            raise DurableValidationError("授权至少需要一项权限")
        for permission in self.permissions:
            _choice("记忆权限", permission, MEMORY_PERMISSIONS)
        if "manage" in self.permissions:
            raise DurableValidationError("共享授权不能包含 manage 权限")
        if self.grantee_kind == "curator" and set(self.permissions) & {"approve", "manage"}:
            raise DurableValidationError("Curator 不能通过共享授权获得审批或授权管理权限")
        _unique("授权记忆", self.memory_ids)
        for memory_id in self.memory_ids:
            if not _ID_PATTERN.fullmatch(memory_id):
                raise DurableValidationError(f"非法的记忆 id: {memory_id!r}")
        if not _ID_PATTERN.fullmatch(self.issued_by):
            raise DurableValidationError(f"非法的授权发起者 id: {self.issued_by!r}")
        if self.issued_at < 0:
            raise DurableValidationError("授权时间不能为负")
        if self.expires_at is not None and self.expires_at <= self.issued_at:
            raise DurableValidationError("授权有效期必须晚于授权时间")
        if self.revoked_at is not None and self.revoked_at < self.issued_at:
            raise DurableValidationError("撤销时间不能早于授权时间")
        object.__setattr__(
            self,
            "revoke_reason",
            _text("撤销原因", self.revoke_reason, limit=1_000, allow_empty=True),
        )
        object.__setattr__(
            self,
            "source",
            _text("授权来源", self.source, limit=200),
        )

    def active_at(self, now_ms: int) -> bool:
        if self.revoked_at is not None:
            return False
        return self.expires_at is None or self.expires_at > now_ms

    def allows(
        self,
        permission: MemoryPermission,
        *,
        scope: MemoryScope,
        memory_id: str | None,
        now_ms: int,
    ) -> bool:
        if not self.active_at(now_ms):
            return False
        if permission not in self.permissions:
            return False
        if scope != self.scope:
            return False
        if not self.memory_ids:
            return True
        return memory_id is not None and memory_id in self.memory_ids


@dataclass(slots=True, frozen=True)
class SharedMemoryHit:
    """共享检索或读取返回的一条记忆。"""

    memory: object
    grant_id: str | None
    owner_id: str
    permission: MemoryPermission
    score: float = 0.0


@dataclass(slots=True, frozen=True)
class ContributionRecord:
    """一个 Agent 提交的记忆贡献。正文由关联候选保存。"""

    id: str
    agent_id: str
    agent_kind: AgentKind
    parent_agent_id: str | None
    session_id: str | None
    scope: MemoryScope
    namespace: str
    task_ref: str
    authorization_id: str | None
    status: ContributionStatus
    candidate_id: str
    proposal_id: str | None
    adopted_memory_id: str | None
    created_at: int
    updated_at: int

    def __post_init__(self) -> None:
        if not self.id.startswith("contrib-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的贡献 id: {self.id!r}")
        if not _ID_PATTERN.fullmatch(self.agent_id):
            raise DurableValidationError(f"非法的 Agent id: {self.agent_id!r}")
        _choice("Agent 类型", self.agent_kind, AGENT_KINDS)
        if self.parent_agent_id is not None and not _ID_PATTERN.fullmatch(self.parent_agent_id):
            raise DurableValidationError(f"非法的父 Agent id: {self.parent_agent_id!r}")
        if self.session_id is not None:
            _text("会话 id", self.session_id, limit=128)
        _choice("记忆范围", self.scope, MEMORY_SCOPES)
        object.__setattr__(
            self,
            "namespace",
            _text("贡献命名空间", self.namespace, limit=200),
        )
        object.__setattr__(
            self,
            "task_ref",
            _text("任务引用", self.task_ref, limit=500, allow_empty=True),
        )
        if self.authorization_id is not None and not _ID_PATTERN.fullmatch(self.authorization_id):
            raise DurableValidationError(f"非法的授权 id: {self.authorization_id!r}")
        if self.status not in ("pending", "proposed", "adopted", "rejected", "failed"):
            raise DurableValidationError(f"未知的贡献状态: {self.status!r}")
        if not _ID_PATTERN.fullmatch(self.candidate_id):
            raise DurableValidationError(f"非法的候选 id: {self.candidate_id!r}")
        if self.proposal_id is not None and not _ID_PATTERN.fullmatch(self.proposal_id):
            raise DurableValidationError(f"非法的提案 id: {self.proposal_id!r}")
        if self.adopted_memory_id is not None and not _ID_PATTERN.fullmatch(self.adopted_memory_id):
            raise DurableValidationError(f"非法的记忆 id: {self.adopted_memory_id!r}")
        if self.created_at < 0 or self.updated_at < self.created_at:
            raise DurableValidationError("贡献时间不合法")


@dataclass(slots=True, frozen=True)
class ContributionOutcome:
    """一次贡献提交的结果。"""

    contribution: ContributionRecord
    candidate: object
    proposal: object | None = None
    reused: bool = False


@dataclass(slots=True, frozen=True)
class AuditEvent:
    """一条不含正文的审计记录。"""

    id: str
    actor_id: str
    actor_kind: AgentKind
    action: str
    target_type: str
    target_id: str
    scope: str
    permission: str
    outcome: str
    detail: str
    created_at: int
    namespace: str = ""
    correlation_id: str | None = None

    def __post_init__(self) -> None:
        if not self.id.startswith("audit-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的审计 id: {self.id!r}")
        if not _ID_PATTERN.fullmatch(self.actor_id):
            raise DurableValidationError(f"非法的审计主体 id: {self.actor_id!r}")
        _choice("审计主体类型", self.actor_kind, AGENT_KINDS)
        object.__setattr__(self, "action", _text("审计动作", self.action, limit=80))
        object.__setattr__(self, "target_type", _text("审计目标类型", self.target_type, limit=80))
        object.__setattr__(
            self, "target_id", _text("审计目标 id", self.target_id, limit=200, allow_empty=True)
        )
        object.__setattr__(self, "scope", _text("审计范围", self.scope, limit=80, allow_empty=True))
        object.__setattr__(
            self, "permission", _text("审计权限", self.permission, limit=80, allow_empty=True)
        )
        object.__setattr__(self, "outcome", _text("审计结果", self.outcome, limit=80))
        object.__setattr__(
            self, "detail", _text("审计说明", self.detail, limit=1_000, allow_empty=True)
        )
        if self.created_at < 0:
            raise DurableValidationError("审计时间不能为负")
        object.__setattr__(
            self,
            "namespace",
            _text("审计命名空间", self.namespace, limit=200, allow_empty=True),
        )
        if self.correlation_id is not None:
            _text("审计关联 id", self.correlation_id, limit=128)


@dataclass(slots=True, frozen=True)
class AutomationPolicy:
    """自动化与 Curator 的统一策略。

    默认关闭自动化。启用后默认只生成候选与提案，不自动写入正式记忆。
    """

    enabled: bool = False
    extraction_enabled: bool = True
    consolidation_enabled: bool = True
    curator_enabled: bool = True
    event_triggers: tuple[AutomationTrigger, ...] = (
        "manual",
        "agent_end",
        "compaction_end",
    )
    allowed_scopes: tuple[MemoryScope, ...] = ("project", "session")
    allowed_kinds: tuple[MemoryKind, ...] = MEMORY_KINDS
    auto_apply: bool = False
    auto_apply_scopes: tuple[MemoryScope, ...] = ()
    auto_apply_kinds: tuple[MemoryKind, ...] = ()
    auto_apply_operations: tuple[ChangeOperation, ...] = ()
    require_approval: tuple[str, ...] = (
        "user_scope",
        "preference",
        "conflict",
        "delete",
        "sharing",
        "approval",
    )
    min_turns: int = 4
    min_chars: int = 200
    cooldown_seconds: int = 300
    max_concurrent_jobs: int = 1
    max_attempts: int = 3
    timeout_seconds: float = 120.0
    max_candidates: int = 20
    max_jobs_per_run: int = 10
    max_chain_depth: int = 2
    curator_auto_archive: bool = False
    curator_auto_reject_low_quality: bool = False
    curator_max_findings: int = 200
    curator_min_interval_seconds: int = 3_600
    version: int = 1

    def __post_init__(self) -> None:
        _unique("自动化触发事件", self.event_triggers)
        _unique("自动化范围", self.allowed_scopes)
        _unique("自动化类别", self.allowed_kinds)
        _unique("自动应用范围", self.auto_apply_scopes)
        _unique("自动应用类别", self.auto_apply_kinds)
        _unique("自动应用操作", self.auto_apply_operations)
        _unique("审批要求", self.require_approval)
        for trigger in self.event_triggers:
            _choice("自动化触发事件", trigger, AUTOMATION_TRIGGERS)
        for scope in (*self.allowed_scopes, *self.auto_apply_scopes):
            _choice("记忆范围", scope, MEMORY_SCOPES)
        for kind in (*self.allowed_kinds, *self.auto_apply_kinds):
            _choice("记忆类别", kind, MEMORY_KINDS)
        for operation in self.auto_apply_operations:
            _choice("变更操作", operation, CHANGE_OPERATIONS)
        for value in (
            self.min_turns,
            self.min_chars,
            self.cooldown_seconds,
            self.max_concurrent_jobs,
            self.max_attempts,
            self.max_candidates,
            self.max_jobs_per_run,
            self.max_chain_depth,
            self.curator_max_findings,
            self.curator_min_interval_seconds,
            self.version,
        ):
            if value < 0:
                raise DurableValidationError("自动化策略的计数不能为负")
        if self.min_turns <= 0:
            raise DurableValidationError("最少轮次必须大于 0")
        if self.min_chars <= 0:
            raise DurableValidationError("最少字符数必须大于 0")
        if self.max_concurrent_jobs <= 0:
            raise DurableValidationError("并发任务数必须大于 0")
        if self.max_attempts <= 0:
            raise DurableValidationError("最大尝试次数必须大于 0")
        if self.max_candidates <= 0:
            raise DurableValidationError("最大候选数必须大于 0")
        if self.max_jobs_per_run <= 0:
            raise DurableValidationError("单次任务数必须大于 0")
        if self.max_chain_depth <= 0:
            raise DurableValidationError("自动化链深度必须大于 0")
        if self.curator_max_findings <= 0:
            raise DurableValidationError("Curator 最大发现数必须大于 0")
        if self.curator_min_interval_seconds < 0:
            raise DurableValidationError("Curator 最小间隔不能为负")
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise DurableValidationError("任务超时时间必须大于 0")
        if self.auto_apply and not (
            self.auto_apply_scopes and self.auto_apply_kinds and self.auto_apply_operations
        ):
            raise DurableValidationError("启用自动应用时必须同时限定范围、类别与操作")

    def trigger_enabled(self, trigger: AutomationTrigger) -> bool:
        return trigger in self.event_triggers

    def scope_allowed(self, scope: MemoryScope) -> bool:
        return scope in self.allowed_scopes

    def kind_allowed(self, kind: MemoryKind) -> bool:
        return kind in self.allowed_kinds

    def auto_apply_allowed(
        self,
        *,
        scope: MemoryScope,
        kind: MemoryKind,
        operation: ChangeOperation,
    ) -> bool:
        if not self.enabled or not self.auto_apply:
            return False
        if scope not in self.auto_apply_scopes or kind not in self.auto_apply_kinds:
            return False
        if operation not in self.auto_apply_operations:
            return False
        if scope == "user" and "user_scope" in self.require_approval:
            return False
        if kind == "preference" and "preference" in self.require_approval:
            return False
        return operation != "conflict" or "conflict" not in self.require_approval

    def to_payload(self) -> dict[str, object]:
        return {
            "enabled": self.enabled,
            "extraction_enabled": self.extraction_enabled,
            "consolidation_enabled": self.consolidation_enabled,
            "curator_enabled": self.curator_enabled,
            "event_triggers": list(self.event_triggers),
            "allowed_scopes": list(self.allowed_scopes),
            "allowed_kinds": list(self.allowed_kinds),
            "auto_apply": self.auto_apply,
            "auto_apply_scopes": list(self.auto_apply_scopes),
            "auto_apply_kinds": list(self.auto_apply_kinds),
            "auto_apply_operations": list(self.auto_apply_operations),
            "require_approval": list(self.require_approval),
            "min_turns": self.min_turns,
            "min_chars": self.min_chars,
            "cooldown_seconds": self.cooldown_seconds,
            "max_concurrent_jobs": self.max_concurrent_jobs,
            "max_attempts": self.max_attempts,
            "timeout_seconds": self.timeout_seconds,
            "max_candidates": self.max_candidates,
            "max_jobs_per_run": self.max_jobs_per_run,
            "max_chain_depth": self.max_chain_depth,
            "curator_auto_archive": self.curator_auto_archive,
            "curator_auto_reject_low_quality": self.curator_auto_reject_low_quality,
            "curator_max_findings": self.curator_max_findings,
            "curator_min_interval_seconds": self.curator_min_interval_seconds,
            "version": self.version,
        }

    @classmethod
    def from_payload(cls, payload: object) -> AutomationPolicy:
        if not isinstance(payload, dict):
            raise DurableValidationError("自动化策略必须是对象")
        data = cast(dict[str, object], payload)
        return cls(
            enabled=_payload_bool(data, "enabled"),
            extraction_enabled=_payload_bool(data, "extraction_enabled"),
            consolidation_enabled=_payload_bool(data, "consolidation_enabled"),
            curator_enabled=_payload_bool(data, "curator_enabled"),
            event_triggers=cast(
                "tuple[AutomationTrigger, ...]", _payload_str_list(data, "event_triggers")
            ),
            allowed_scopes=cast(
                "tuple[MemoryScope, ...]", _payload_str_list(data, "allowed_scopes")
            ),
            allowed_kinds=cast("tuple[MemoryKind, ...]", _payload_str_list(data, "allowed_kinds")),
            auto_apply=_payload_bool(data, "auto_apply"),
            auto_apply_scopes=cast(
                "tuple[MemoryScope, ...]", _payload_str_list(data, "auto_apply_scopes")
            ),
            auto_apply_kinds=cast(
                "tuple[MemoryKind, ...]", _payload_str_list(data, "auto_apply_kinds")
            ),
            auto_apply_operations=cast(
                "tuple[ChangeOperation, ...]", _payload_str_list(data, "auto_apply_operations")
            ),
            require_approval=_payload_str_list(data, "require_approval"),
            min_turns=_payload_int(data, "min_turns"),
            min_chars=_payload_int(data, "min_chars"),
            cooldown_seconds=_payload_int(data, "cooldown_seconds"),
            max_concurrent_jobs=_payload_int(data, "max_concurrent_jobs"),
            max_attempts=_payload_int(data, "max_attempts"),
            timeout_seconds=_payload_float(data, "timeout_seconds"),
            max_candidates=_payload_int(data, "max_candidates"),
            max_jobs_per_run=_payload_int(data, "max_jobs_per_run"),
            max_chain_depth=_payload_int(data, "max_chain_depth"),
            curator_auto_archive=_payload_bool(data, "curator_auto_archive"),
            curator_auto_reject_low_quality=_payload_bool(data, "curator_auto_reject_low_quality"),
            curator_max_findings=_payload_int(data, "curator_max_findings"),
            curator_min_interval_seconds=_payload_int(data, "curator_min_interval_seconds"),
            version=_payload_int(data, "version"),
        )


@dataclass(slots=True, frozen=True)
class AutomationEvent:
    """自动化事件的幂等记录与因果链。"""

    id: str
    event_key: str
    kind: str
    origin: AutomationOrigin
    actor_id: str
    scope: MemoryScope
    root_id: str
    causation_id: str | None
    depth: int
    created_at: int
    namespace: str = ""
    detail: str = ""

    def __post_init__(self) -> None:
        if not self.id.startswith("evt-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的事件 id: {self.id!r}")
        object.__setattr__(self, "event_key", _text("事件键", self.event_key, limit=300))
        object.__setattr__(self, "kind", _text("事件类型", self.kind, limit=80))
        _choice("事件来源", self.origin, AUTOMATION_ORIGINS)
        if not _ID_PATTERN.fullmatch(self.actor_id):
            raise DurableValidationError(f"非法的事件主体 id: {self.actor_id!r}")
        _choice("记忆范围", self.scope, MEMORY_SCOPES)
        object.__setattr__(self, "root_id", _text("根事件 id", self.root_id, limit=128))
        if self.causation_id is not None:
            _text("因果事件 id", self.causation_id, limit=128)
        if self.depth < 0:
            raise DurableValidationError("事件深度不能为负")
        if self.created_at < 0:
            raise DurableValidationError("事件时间不能为负")
        object.__setattr__(
            self, "detail", _text("事件说明", self.detail, limit=1_000, allow_empty=True)
        )
        object.__setattr__(
            self,
            "namespace",
            _text("事件命名空间", self.namespace, limit=200, allow_empty=True),
        )


@dataclass(slots=True, frozen=True)
class AutomationJob:
    """一次可持久化的自动化任务。"""

    id: str
    kind: AutomationJobKind
    status: AutomationJobStatus
    trigger: AutomationTrigger
    actor_id: str
    scope: MemoryScope
    namespace: str
    event_key: str
    source_ref: str
    source_digest: str
    policy_version: int
    parent_job_id: str | None
    root_id: str
    depth: int
    attempts: int
    max_attempts: int
    created_at: int
    started_at: int | None = None
    finished_at: int | None = None
    heartbeat_at: int | None = None
    error: str = ""
    result_summary: str = ""
    candidate_ids: tuple[str, ...] = ()
    proposal_ids: tuple[str, ...] = ()
    candidate_count: int = 0
    proposal_count: int = 0
    applied_count: int = 0
    warning_count: int = 0
    cancel_requested: bool = False

    def __post_init__(self) -> None:
        if not self.id.startswith("job-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的任务 id: {self.id!r}")
        _choice("任务类型", self.kind, AUTOMATION_JOB_KINDS)
        _choice("任务状态", self.status, AUTOMATION_JOB_STATUSES)
        _choice("任务触发来源", self.trigger, AUTOMATION_TRIGGERS)
        if not _ID_PATTERN.fullmatch(self.actor_id):
            raise DurableValidationError(f"非法的任务主体 id: {self.actor_id!r}")
        _choice("记忆范围", self.scope, MEMORY_SCOPES)
        object.__setattr__(
            self,
            "namespace",
            _text("任务命名空间", self.namespace, limit=200, allow_empty=True),
        )
        object.__setattr__(self, "event_key", _text("任务事件键", self.event_key, limit=300))
        object.__setattr__(self, "source_ref", _text("任务来源引用", self.source_ref, limit=1_000))
        object.__setattr__(
            self, "source_digest", _text("任务来源摘要", self.source_digest, limit=128)
        )
        if self.policy_version < 0:
            raise DurableValidationError("策略版本不能为负")
        if self.parent_job_id is not None and not _ID_PATTERN.fullmatch(self.parent_job_id):
            raise DurableValidationError(f"非法的父任务 id: {self.parent_job_id!r}")
        object.__setattr__(self, "root_id", _text("任务根 id", self.root_id, limit=128))
        for name, value in (
            ("任务深度", self.depth),
            ("尝试次数", self.attempts),
            ("最大尝试次数", self.max_attempts),
            ("候选数量", self.candidate_count),
            ("提案数量", self.proposal_count),
            ("应用数量", self.applied_count),
            ("警告数量", self.warning_count),
        ):
            if value < 0:
                raise DurableValidationError(f"{name}不能为负")
        if self.created_at < 0:
            raise DurableValidationError("任务创建时间不能为负")
        for value in (self.started_at, self.finished_at, self.heartbeat_at):
            if value is not None and value < 0:
                raise DurableValidationError("任务时间不能为负")
        object.__setattr__(
            self, "error", _text("任务错误", self.error, limit=2_000, allow_empty=True)
        )
        object.__setattr__(
            self,
            "result_summary",
            _text("任务结果", self.result_summary, limit=2_000, allow_empty=True),
        )


@dataclass(slots=True, frozen=True)
class CuratorFinding:
    """Curator 的一次可追踪发现。"""

    id: str
    run_id: str
    category: CuratorCategory
    severity: Literal["info", "warning", "high"]
    scope: MemoryScope
    memory_ids: tuple[str, ...]
    candidate_ids: tuple[str, ...]
    proposal_ids: tuple[str, ...]
    description: str
    recommendation: str
    auto_applied: bool
    created_at: int

    def __post_init__(self) -> None:
        if not self.id.startswith("find-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的发现 id: {self.id!r}")
        if not self.run_id.startswith("cur-") or not _ID_PATTERN.fullmatch(self.run_id):
            raise DurableValidationError(f"非法的 Curator 运行 id: {self.run_id!r}")
        _choice("Curator 类别", self.category, CURATOR_CATEGORIES)
        if self.severity not in ("info", "warning", "high"):
            raise DurableValidationError(f"未知的严重程度: {self.severity!r}")
        _choice("记忆范围", self.scope, MEMORY_SCOPES)
        object.__setattr__(self, "description", _text("发现说明", self.description, limit=1_000))
        object.__setattr__(
            self, "recommendation", _text("处理建议", self.recommendation, limit=1_000)
        )
        if self.created_at < 0:
            raise DurableValidationError("发现时间不能为负")


@dataclass(slots=True, frozen=True)
class CuratorReport:
    """一次 Curator 运行的完整结果。"""

    id: str
    mode: CuratorMode
    status: CuratorStatus
    scope: MemoryScope | None
    namespace: str
    started_at: int
    finished_at: int | None
    scanned: int
    findings: tuple[CuratorFinding, ...]
    applied_count: int
    error: str = ""

    def __post_init__(self) -> None:
        if not self.id.startswith("cur-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的 Curator 运行 id: {self.id!r}")
        if self.mode not in ("manual", "event", "scheduled", "maintenance"):
            raise DurableValidationError(f"未知的 Curator 模式: {self.mode!r}")
        if self.status not in ("running", "succeeded", "failed"):
            raise DurableValidationError(f"未知的 Curator 状态: {self.status!r}")
        if self.scope is not None:
            _choice("记忆范围", self.scope, MEMORY_SCOPES)
        object.__setattr__(
            self,
            "namespace",
            _text("Curator 命名空间", self.namespace, limit=200),
        )
        if self.started_at < 0 or (self.finished_at is not None and self.finished_at < 0):
            raise DurableValidationError("Curator 时间不能为负")
        if self.scanned < 0 or self.applied_count < 0:
            raise DurableValidationError("Curator 计数不能为负")
        object.__setattr__(
            self, "error", _text("Curator 错误", self.error, limit=2_000, allow_empty=True)
        )


@dataclass(slots=True, frozen=True)
class AutomationMetrics:
    """自动化任务的聚合统计。"""

    jobs_by_status: tuple[tuple[AutomationJobStatus, int], ...]
    jobs_by_kind: tuple[tuple[AutomationJobKind, int], ...]
    total_attempts: int
    retried_jobs: int
    average_duration_ms: int
    last_finished_at: int | None


@dataclass(slots=True, frozen=True)
class AutomationStatus:
    """自动化当前的策略、队列与执行统计。"""

    policy: AutomationPolicy
    jobs_by_status: tuple[tuple[AutomationJobStatus, int], ...]
    jobs_by_kind: tuple[tuple[AutomationJobKind, int], ...]
    total_attempts: int
    retried_jobs: int
    average_duration_ms: int
    last_finished_at: int | None
    recent_jobs: tuple[AutomationJob, ...] = ()

    @property
    def metrics(self) -> AutomationMetrics:
        return AutomationMetrics(
            jobs_by_status=self.jobs_by_status,
            jobs_by_kind=self.jobs_by_kind,
            total_attempts=self.total_attempts,
            retried_jobs=self.retried_jobs,
            average_duration_ms=self.average_duration_ms,
            last_finished_at=self.last_finished_at,
        )


@dataclass(slots=True, frozen=True)
class QualityMetrics:
    """记忆质量与协作质量的聚合统计。"""

    candidate_total: int
    candidate_pending: int
    candidate_applied: int
    candidate_rejected: int
    proposal_total: int
    proposal_pending: int
    proposal_applied: int
    proposal_rejected: int
    conflict_total: int
    duplicate_memories: int
    contribution_total: int
    contribution_adopted: int
    contribution_rejected: int
    grant_active: int
    grant_revoked: int
    retrieval_events: int
    audit_events: int

    @property
    def contribution_adoption_rate(self) -> float:
        return (
            0.0
            if self.contribution_total == 0
            else (self.contribution_adopted / self.contribution_total)
        )

    @property
    def candidate_rejection_rate(self) -> float:
        return (
            0.0 if self.candidate_total == 0 else (self.candidate_rejected / self.candidate_total)
        )


def _payload_bool(payload: dict[str, object], key: str) -> bool:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise DurableValidationError(f"{key} 必须是布尔值")
    return value


def _payload_int(payload: dict[str, object], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise DurableValidationError(f"{key} 必须是整数")
    return value


def _payload_float(payload: dict[str, object], key: str) -> float:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DurableValidationError(f"{key} 必须是数字")
    return float(value)


def _payload_str_list(payload: dict[str, object], key: str) -> tuple[str, ...]:
    value = payload.get(key)
    if not isinstance(value, list):
        raise DurableValidationError(f"{key} 必须是字符串数组")
    items: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str):
            raise DurableValidationError(f"{key} 必须是字符串数组")
        items.append(item)
    return tuple(items)
