"""多 Agent 共享授权、共享检索与贡献流程。"""

from __future__ import annotations

from pathlib import Path

import pytest
from support import FixedExtractor, InMemoryRepository, StepClock, conversation, manager

from braid_durable import (
    AgentIdentity,
    DurableMemoryManager,
    DurableNotFoundError,
    DurableValidationError,
    Evidence,
    MemoryAccessDeniedError,
)


def build(tmp_path: Path) -> tuple[InMemoryRepository, DurableMemoryManager]:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    extractor = FixedExtractor()
    return repository, manager(tmp_path / "memory.db", repository, extractor)


def subagent() -> AgentIdentity:
    return AgentIdentity.subagent(
        "sub-1",
        parent_id="main-1",
        session_id="session-a",
    )


async def test_grant_allows_shared_read_and_search_until_revoked(tmp_path: Path) -> None:
    repository, memory_manager = build(tmp_path)
    record = repository.seed(content="项目使用 Python 与 uv 管理依赖", tags=("python",))
    grant = memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read", "search"),
        memory_ids=(record.id,),
    )

    loaded = await memory_manager.shared_get(subagent(), record.id)
    assert loaded.id == record.id
    audit = memory_manager.audit_events()
    assert any(
        event.action == "shared-read"
        and event.outcome == "granted"
        and event.target_id == record.id
        for event in audit
    )
    hits = await memory_manager.shared_search(subagent(), "Python 依赖")
    assert [hit.memory.id for hit in hits] == [record.id]
    assert hits[0].grant_id == grant.id

    memory_manager.revoke_grant(grant.id, reason="任务结束")
    with pytest.raises(MemoryAccessDeniedError):
        await memory_manager.shared_get(subagent(), record.id)
    assert await memory_manager.shared_search(subagent(), "Python 依赖") == ()


async def test_shared_get_rejects_inactive_memory(tmp_path: Path) -> None:
    repository, memory_manager = build(tmp_path)
    record = repository.seed(content="已经不再有效的项目事实")
    memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read",),
        memory_ids=(record.id,),
    )
    await memory_manager.archive(record.id, reason="测试归档")

    with pytest.raises(DurableNotFoundError, match="有效记忆"):
        await memory_manager.shared_get(subagent(), record.id)


def test_read_only_grant_cannot_contribute(tmp_path: Path) -> None:
    repository, memory_manager = build(tmp_path)
    repository.seed(content="项目使用 Python")
    memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read",),
    )

    with pytest.raises(MemoryAccessDeniedError):
        memory_manager.contribute(
            identity=subagent(),
            content="项目依赖需要锁定版本",
            kind="fact",
            scope="project",
            evidence=(Evidence(turn_id="turn-1", quote="项目依赖需要锁定版本"),),
        )


async def test_contribution_enters_candidate_and_proposal_then_is_adopted(
    tmp_path: Path,
) -> None:
    repository, memory_manager = build(tmp_path)
    repository.seed(content="项目使用 Python")
    grant = memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read", "contribute", "propose"),
    )

    outcome = memory_manager.contribute(
        identity=subagent(),
        content="项目使用 uv 管理依赖并锁定版本",
        kind="fact",
        scope="project",
        evidence=(Evidence(turn_id="turn-1", quote="项目使用 uv 管理依赖并锁定版本"),),
        task_ref="task-1",
        authorization_id=grant.id,
    )
    assert outcome.candidate.status == "pending"
    assert outcome.contribution.status == "pending"
    assert outcome.contribution.authorization_id == grant.id

    proposal = await memory_manager.propose_contribution(
        outcome.contribution.id,
        identity=subagent(),
    )
    assert proposal.status == "pending"
    assert proposal.changes[0].operation == "add"
    assert memory_manager.get_contribution(outcome.contribution.id).status == "proposed"

    execution = await memory_manager.approve_proposal(proposal.id)
    assert execution.applied_count == 1
    contribution = memory_manager.get_contribution(outcome.contribution.id)
    assert contribution.status == "adopted"
    assert contribution.adopted_memory_id is not None
    stored = next(
        item for item in repository.memories.values() if item.id == contribution.adopted_memory_id
    )
    assert stored.content == "项目使用 uv 管理依赖并锁定版本"


async def test_main_agent_cannot_approve_a_proposal_without_permission(
    tmp_path: Path,
) -> None:
    repository, memory_manager = build(tmp_path)
    repository.seed(content="项目使用 Python")
    memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read", "contribute", "propose"),
    )
    outcome = memory_manager.contribute(
        identity=subagent(),
        content="项目使用 uv 管理依赖并锁定版本",
        kind="fact",
        scope="project",
        evidence=(Evidence(turn_id="turn-1", quote="项目使用 uv 管理依赖并锁定版本"),),
    )
    proposal = await memory_manager.propose_contribution(
        outcome.contribution.id,
        identity=subagent(),
    )
    main = AgentIdentity.main_agent("main-1", scopes=("project",))

    with pytest.raises(MemoryAccessDeniedError):
        await memory_manager.approve_proposal(proposal.id, actor=main)


def test_rejecting_candidate_marks_contribution_rejected(tmp_path: Path) -> None:
    _, memory_manager = build(tmp_path)
    memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("contribute",),
    )
    outcome = memory_manager.contribute(
        identity=subagent(),
        content="不再需要的项目事实",
        kind="fact",
        scope="project",
        evidence=(Evidence(turn_id="turn-1", quote="不再需要的项目事实"),),
    )

    memory_manager.reject_candidate(outcome.candidate.id, reason="证据不足")

    record = memory_manager.get_contribution(outcome.contribution.id)
    assert record.status == "rejected"


def test_contribution_requires_explicit_scope_authorization(tmp_path: Path) -> None:
    _, memory_manager = build(tmp_path)
    other = AgentIdentity.other("other-1", authorization="external")
    with pytest.raises(MemoryAccessDeniedError):
        memory_manager.contribute(
            identity=other,
            content="外部 Agent 提交的项目事实",
            kind="fact",
            scope="project",
            evidence=(Evidence(turn_id="turn-1", quote="外部 Agent 提交的项目事实"),),
        )


def test_grants_and_contributions_cannot_escape_manager_scopes(tmp_path: Path) -> None:
    narrow = manager(
        tmp_path / "narrow.db",
        InMemoryRepository(StepClock()),
        FixedExtractor(),
        scopes=("project",),
    )

    with pytest.raises(DurableValidationError, match="不能访问 user"):
        narrow.grant(
            grantee_id="sub-1",
            grantee_kind="subagent",
            scope="user",
            permissions=("read",),
        )
    with pytest.raises(DurableValidationError, match="不能访问 user"):
        narrow.contribute(
            identity=AgentIdentity.user(),
            content="不应写入用户范围",
            kind="fact",
            scope="user",
            evidence=(Evidence(turn_id="turn-1", quote="不应写入用户范围"),),
        )


def test_contribution_rejects_sensitive_content(tmp_path: Path) -> None:
    _, memory_manager = build(tmp_path)
    memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("contribute",),
    )

    with pytest.raises(DurableValidationError, match="敏感信息"):
        memory_manager.contribute(
            identity=subagent(),
            content="访问令牌 api_key=sk-1234567890abcdefghij",
            kind="fact",
            scope="project",
            evidence=(Evidence(turn_id="turn-1", quote="api_key=sk-1234567890abcdefghij"),),
        )
    assert memory_manager.list_candidates() == ()
    assert memory_manager.list_contributions() == ()


async def test_subagent_has_no_memory_access_without_grant(tmp_path: Path) -> None:
    repository, memory_manager = build(tmp_path)
    record = repository.seed(content="项目使用 Python")
    with pytest.raises(MemoryAccessDeniedError):
        await memory_manager.shared_get(subagent(), record.id)
    assert await memory_manager.shared_search(subagent(), "Python") == ()


def test_agent_cannot_list_another_agents_contributions(tmp_path: Path) -> None:
    repository, memory_manager = build(tmp_path)
    repository.seed(content="项目使用 Python")
    memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read", "contribute"),
    )
    memory_manager.contribute(
        identity=subagent(),
        content="项目使用 uv 管理依赖",
        kind="fact",
        scope="project",
        evidence=(Evidence(turn_id="turn-1", quote="项目使用 uv 管理依赖"),),
    )
    other = AgentIdentity.other("other-1", authorization="external")
    with pytest.raises(DurableValidationError, match="自己的记忆贡献"):
        memory_manager.list_contributions(actor=other, agent_id="sub-1")


def test_subagent_cannot_enqueue_background_automation(tmp_path: Path) -> None:
    _, memory_manager = build(tmp_path)
    memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read", "contribute", "propose"),
    )
    with pytest.raises(DurableValidationError, match="自动化任务只接受"):
        memory_manager.automation.enqueue_extraction(
            subagent(),
            conversation=conversation("项目使用 uv 管理依赖"),
            scope="project",
            trigger="manual",
            force=True,
        )


async def test_same_agent_id_with_different_kind_isolated_from_grants_and_contributions(
    tmp_path: Path,
) -> None:
    repository, memory_manager = build(tmp_path)
    repository.seed(content="项目使用 Python")
    memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read", "contribute", "propose"),
    )
    outcome = memory_manager.contribute(
        identity=subagent(),
        content="项目使用 uv 管理依赖",
        kind="fact",
        scope="project",
        evidence=(Evidence(turn_id="turn-1", quote="项目使用 uv 管理依赖"),),
    )
    other = AgentIdentity.other("sub-1", authorization="external")
    other_grant = memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="other",
        scope="project",
        permissions=("read", "propose"),
    )

    grants = memory_manager.list_grants(actor=other)
    assert [grant.id for grant in grants] == [other_grant.id]
    assert memory_manager.list_contributions(actor=other) == ()
    with pytest.raises(DurableNotFoundError):
        memory_manager.get_contribution(outcome.contribution.id, actor=other)
    with pytest.raises(DurableValidationError, match="只能为自己提交的贡献生成提案"):
        await memory_manager.propose_contribution(
            outcome.contribution.id,
            identity=other,
        )


async def test_project_grants_and_contributions_do_not_cross_namespaces(
    tmp_path: Path,
) -> None:
    clock = StepClock()
    database = tmp_path / "memory.db"
    repository_a = InMemoryRepository(clock)
    repository_b = InMemoryRepository(clock)
    first = manager(database, repository_a, FixedExtractor(), project_id="project-a")
    second = manager(database, repository_b, FixedExtractor(), project_id="project-b")
    repository_a.seed(content="项目 A 使用 uv 管理依赖")
    record_b = repository_b.seed(content="项目 B 使用 Ruff 检查格式")
    first.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("read", "search", "contribute"),
    )
    grant = first.list_grants()[0]
    with pytest.raises(DurableNotFoundError):
        second.revoke_grant(grant.id, reason="错误项目")
    outcome = first.contribute(
        identity=subagent(),
        content="项目 A 使用 uv 管理依赖并锁定版本",
        kind="fact",
        scope="project",
        evidence=(Evidence(turn_id="turn-1", quote="项目 A 使用 uv 管理依赖并锁定版本"),),
    )

    assert second.list_grants() == ()
    with pytest.raises(MemoryAccessDeniedError):
        await second.shared_get(subagent(), record_b.id)
    assert await second.shared_search(subagent(), "项目 B") == ()
    assert second.list_contributions() == ()
    with pytest.raises(DurableNotFoundError):
        second.get_contribution(outcome.contribution.id)
    assert all(event.namespace != "project:project-b" for event in first.audit_events())
    assert second.audit_events()[0].outcome == "denied"
