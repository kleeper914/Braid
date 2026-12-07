"""多 Agent 记忆访问判定。

权限判定发生在数据访问边界：调用者先给出自己的 :class:`AgentIdentity`，再由这里
结合身份基线与显式共享授权决定是否允许。授权每次都从 SQLite 读取，撤销之后不会
继续命中缓存。
"""

from __future__ import annotations

from collections.abc import Callable

from braid_durable.clock import Clock
from braid_durable.errors import DurableValidationError, MemoryAccessDeniedError
from braid_durable.governance import (
    AGENT_KINDS,
    MEMORY_PERMISSIONS,
    AgentIdentity,
    AuditEvent,
    MemoryGrant,
    MemoryPermission,
)
from braid_durable.governance_repository import AuditRepository, GrantRepository
from braid_durable.models import MEMORY_SCOPES, MemoryScope, new_id

__all__ = ["MemoryAccessService"]


class MemoryAccessService:
    """身份与共享授权的统一判定入口。"""

    def __init__(
        self,
        *,
        grants: GrantRepository,
        audit: AuditRepository,
        clock: Clock,
        namespace_for: Callable[[MemoryScope], str] | None = None,
    ) -> None:
        self._grants = grants
        self._audit = audit
        self._clock = clock
        self._namespace_for = namespace_for

    def require(
        self,
        identity: AgentIdentity,
        permission: MemoryPermission,
        *,
        scope: MemoryScope,
        memory_id: str | None = None,
        action: str = "access",
        target_type: str = "memory",
    ) -> MemoryGrant | None:
        """校验权限，返回实际生效的共享授权；身份基线允许时返回 ``None``。"""
        self._validate(identity, permission, scope)
        now = self._clock.now_ms()
        if self._baseline_allows(identity, permission, scope):
            return None
        grant = self._matching_grant(
            identity,
            permission,
            scope=scope,
            memory_id=memory_id,
            now_ms=now,
        )
        if grant is not None:
            return grant
        self._audit.record(
            AuditEvent(
                id=new_id("audit"),
                actor_id=identity.id,
                actor_kind=identity.kind,
                action=action,
                target_type=target_type,
                target_id=memory_id or "",
                scope=scope,
                permission=permission,
                outcome="denied",
                detail="身份基线与共享授权都不允许该操作",
                created_at=now,
                namespace=self._namespace(scope),
            )
        )
        raise MemoryAccessDeniedError(
            f"Agent {identity.id} 没有在 {scope} 范围执行 {permission} 的权限"
        )

    def allows(
        self,
        identity: AgentIdentity,
        permission: MemoryPermission,
        *,
        scope: MemoryScope,
        memory_id: str | None = None,
    ) -> bool:
        """不抛异常的权限判断。"""
        self._validate(identity, permission, scope)
        if self._baseline_allows(identity, permission, scope):
            return True
        return (
            self._matching_grant(
                identity,
                permission,
                scope=scope,
                memory_id=memory_id,
                now_ms=self._clock.now_ms(),
            )
            is not None
        )

    def visible_scopes(self, identity: AgentIdentity) -> tuple[MemoryScope, ...]:
        """身份基线范围加上当前有效授权覆盖的范围。"""
        now = self._clock.now_ms()
        scopes: list[MemoryScope] = list(identity.scopes)
        for grant in self._grants.active_for(identity.id, now_ms=now):
            if grant.grantee_kind != identity.kind:
                continue
            if grant.namespace != self._namespace(grant.scope):
                continue
            if grant.scope not in scopes:
                scopes.append(grant.scope)
        return tuple(scopes)

    def active_grants(self, identity: AgentIdentity) -> tuple[MemoryGrant, ...]:
        return tuple(
            grant
            for grant in self._grants.active_for(identity.id, now_ms=self._clock.now_ms())
            if grant.grantee_kind == identity.kind
            and grant.namespace == self._namespace(grant.scope)
        )

    def _baseline_allows(
        self,
        identity: AgentIdentity,
        permission: MemoryPermission,
        scope: MemoryScope,
    ) -> bool:
        if identity.kind == "curator" and permission in ("approve", "manage"):
            return False
        return permission in identity.permissions and scope in identity.scopes

    def _matching_grant(
        self,
        identity: AgentIdentity,
        permission: MemoryPermission,
        *,
        scope: MemoryScope,
        memory_id: str | None,
        now_ms: int,
    ) -> MemoryGrant | None:
        if identity.kind == "curator" and permission in ("approve", "manage"):
            return None
        for grant in self._grants.active_for(identity.id, now_ms=now_ms):
            if grant.grantee_kind != identity.kind:
                continue
            if grant.namespace != self._namespace(scope):
                continue
            if grant.allows(
                permission,
                scope=scope,
                memory_id=memory_id,
                now_ms=now_ms,
            ):
                return grant
        return None

    @staticmethod
    def _validate(
        identity: AgentIdentity,
        permission: MemoryPermission,
        scope: MemoryScope,
    ) -> None:
        if identity.kind not in AGENT_KINDS:
            raise DurableValidationError(f"未知的 Agent 类型: {identity.kind!r}")
        if permission not in MEMORY_PERMISSIONS:
            raise DurableValidationError(f"未知的记忆权限: {permission!r}")
        if scope not in MEMORY_SCOPES:
            raise DurableValidationError(f"未知的记忆范围: {scope!r}")

    def _namespace(self, scope: MemoryScope) -> str:
        if self._namespace_for is None:
            return scope
        return self._namespace_for(scope)
