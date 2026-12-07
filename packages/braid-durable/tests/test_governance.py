"""治理模型与访问判定：身份、授权、策略和审计。"""

from __future__ import annotations

from pathlib import Path

import pytest
from support import StepClock

from braid_durable import (
    AgentIdentity,
    AuditRepository,
    AutomationPolicy,
    DurableDatabase,
    DurableValidationError,
    GrantRepository,
    MemoryAccessDeniedError,
    MemoryAccessService,
    MemoryGrant,
)


def test_subagent_and_curator_baseline_permissions_are_restricted() -> None:
    with pytest.raises(DurableValidationError, match="基线权限"):
        AgentIdentity(
            id="sub-1",
            kind="subagent",
            permissions=("read", "contribute"),
        )
    with pytest.raises(DurableValidationError, match="审批或授权管理"):
        AgentIdentity(
            id="cur-1",
            kind="curator",
            permissions=("read", "approve"),
        )
    subagent = AgentIdentity.subagent(
        "sub-1",
        parent_id="main-1",
        session_id=None,
    )
    assert subagent.permissions == ()


def test_grant_rejects_manage_and_user_grantee() -> None:
    now = 1_760_000_000_000
    with pytest.raises(DurableValidationError, match="manage"):
        MemoryGrant(
            id="grant-1",
            grantee_id="sub-1",
            grantee_kind="subagent",
            owner_id="user",
            scope="project",
            namespace="project",
            permissions=("read", "manage"),
            memory_ids=(),
            issued_by="user",
            issued_at=now,
        )
    with pytest.raises(DurableValidationError, match="用户不需要"):
        MemoryGrant(
            id="grant-1",
            grantee_id="user",
            grantee_kind="user",
            owner_id="user",
            scope="project",
            namespace="project",
            permissions=("read",),
            memory_ids=(),
            issued_by="user",
            issued_at=now,
        )
    with pytest.raises(DurableValidationError, match="Curator"):
        MemoryGrant(
            id="grant-1",
            grantee_id="cur-1",
            grantee_kind="curator",
            owner_id="user",
            scope="project",
            namespace="project",
            permissions=("read", "approve"),
            memory_ids=(),
            issued_by="user",
            issued_at=now,
        )


def test_access_requires_grant_and_revocation_takes_effect(
    tmp_path: Path,
) -> None:
    clock = StepClock()
    database = DurableDatabase(tmp_path / "memory.db")
    database.initialize()
    grants = GrantRepository(database)
    audit = AuditRepository(database)
    access = MemoryAccessService(grants=grants, audit=audit, clock=clock)
    subagent = AgentIdentity.subagent(
        "sub-1",
        parent_id="main-1",
        session_id=None,
    )

    with pytest.raises(MemoryAccessDeniedError):
        access.require(subagent, "read", scope="project", memory_id="mem-1")

    grant = MemoryGrant(
        id="grant-1",
        grantee_id="sub-1",
        grantee_kind="subagent",
        owner_id="user",
        scope="project",
        namespace="project",
        permissions=("read", "search"),
        memory_ids=("mem-1",),
        issued_by="user",
        issued_at=clock.now_ms(),
    )
    grants.create(grant)

    assert access.require(subagent, "read", scope="project", memory_id="mem-1") == grant
    assert not access.allows(subagent, "read", scope="project", memory_id="mem-2")
    assert access.visible_scopes(subagent) == ("project",)
    other = AgentIdentity.other("sub-1", authorization="外部主体")
    assert not access.allows(other, "read", scope="project", memory_id="mem-1")

    grants.revoke("grant-1", now_ms=clock.now_ms(), reason="测试撤销")
    with pytest.raises(MemoryAccessDeniedError):
        access.require(subagent, "read", scope="project", memory_id="mem-1")
    events = audit.list()
    assert events[0].outcome == "denied"
    assert "mem-1" in events[0].target_id
    assert "正文" not in events[0].detail


def test_automation_policy_defaults_and_auto_apply_boundaries() -> None:
    default = AutomationPolicy()
    assert default.enabled is False
    assert default.auto_apply is False
    assert not default.auto_apply_allowed(
        scope="project",
        kind="fact",
        operation="add",
    )

    with pytest.raises(DurableValidationError, match="同时限定"):
        AutomationPolicy(auto_apply=True)
    with pytest.raises(DurableValidationError, match="同时限定"):
        AutomationPolicy(
            auto_apply=True,
            auto_apply_scopes=("project",),
            auto_apply_kinds=("fact",),
        )

    policy = AutomationPolicy(
        enabled=True,
        auto_apply=True,
        auto_apply_scopes=("project",),
        auto_apply_kinds=("fact",),
        auto_apply_operations=("add",),
    )
    assert policy.auto_apply_allowed(scope="project", kind="fact", operation="add")
    assert not policy.auto_apply_allowed(scope="user", kind="fact", operation="add")
    assert not policy.auto_apply_allowed(
        scope="project",
        kind="preference",
        operation="add",
    )
    assert not policy.auto_apply_allowed(
        scope="project",
        kind="fact",
        operation="conflict",
    )
    assert not policy.auto_apply_allowed(
        scope="project",
        kind="fact",
        operation="update",
    )
