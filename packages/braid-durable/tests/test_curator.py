"""Memory Curator：重复、过期、低质量候选与受控自动维护。"""

from __future__ import annotations

from pathlib import Path

import pytest
from support import (
    T0,
    FixedExtractor,
    InMemoryRepository,
    StepClock,
    candidate,
    conversation,
    manager,
    response,
)

from braid_durable import (
    AgentIdentity,
    AutomationPolicy,
    DurableValidationError,
    Evidence,
    MemoryAccessDeniedError,
)


def enabled_policy(**overrides: object) -> AutomationPolicy:
    values: dict[str, object] = {
        "enabled": True,
        "event_triggers": ("manual",),
        "allowed_scopes": ("project", "session"),
        "min_turns": 1,
        "min_chars": 1,
    }
    values.update(overrides)
    return AutomationPolicy(**values)  # pyright: ignore[reportArgumentType]


async def test_curator_finds_duplicates_expired_and_missing_provenance(
    tmp_path: Path,
) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    memory_manager = manager(
        tmp_path / "memory.db",
        repository,
        FixedExtractor(),
        automation_policy=enabled_policy(),
    )
    first = repository.seed(content="重复的项目事实")
    repository.seed(content="重复的项目事实")
    expired = repository.seed(content="已经过期的项目事实")
    await memory_manager.set_validity(expired.id, valid_until=T0)

    report = await memory_manager.run_curator(scope="project")
    categories = {finding.category for finding in report.findings}
    assert "duplicate" in categories
    assert "expired" in categories
    assert "missing_provenance" in categories
    assert "index_issue" in categories
    assert report.status == "succeeded"
    duplicate = next(finding for finding in report.findings if finding.category == "duplicate")
    assert first.id in duplicate.memory_ids
    assert memory_manager.curator_latest() is not None
    assert memory_manager.curator_report(report.id).id == report.id


async def test_curator_finds_unavailable_provenance(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    draft = candidate("来源已经不可用的项目事实", quote="来源已经不可用的项目事实")
    extractor = FixedExtractor(response(draft))
    memory_manager = manager(
        tmp_path / "memory.db",
        repository,
        extractor,
        automation_policy=enabled_policy(),
    )
    outcome = await memory_manager.extract(
        conversation("来源已经不可用的项目事实", source_available=False),
        scope="project",
    )
    proposal = await memory_manager.consolidate(
        candidate_ids=(outcome.candidates[0].id,),
    )
    await memory_manager.approve_proposal(proposal.proposal.id)

    report = await memory_manager.run_curator(scope="project")

    categories = {finding.category for finding in report.findings}
    assert "unavailable_provenance" in categories


async def test_curator_auto_rejects_low_quality_candidate_only_when_enabled(
    tmp_path: Path,
) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    extractor = FixedExtractor(response(candidate("短内容", quote="短内容")))
    memory_manager = manager(
        tmp_path / "memory.db",
        repository,
        extractor,
        automation_policy=enabled_policy(),
    )
    await memory_manager.extract(conversation("短内容"), scope="project")
    assert len(memory_manager.list_candidates(status="pending")) == 1

    policy = enabled_policy(curator_auto_reject_low_quality=True)
    memory_manager.save_automation_policy(policy)
    report = await memory_manager.run_curator(scope="project", apply=True)
    assert report.applied_count >= 1
    assert memory_manager.list_candidates(status="pending") == ()
    assert len(memory_manager.list_candidates(status="rejected")) == 1


async def test_curator_auto_reject_marks_contribution_rejected(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    memory_manager = manager(
        tmp_path / "memory.db",
        repository,
        FixedExtractor(),
        automation_policy=enabled_policy(curator_auto_reject_low_quality=True),
    )
    memory_manager.grant(
        grantee_id="sub-1",
        grantee_kind="subagent",
        scope="project",
        permissions=("contribute",),
    )
    outcome = memory_manager.contribute(
        identity=AgentIdentity.subagent(
            "sub-1",
            parent_id="main-1",
            session_id=None,
        ),
        content="短内容",
        kind="fact",
        scope="project",
        evidence=(Evidence(turn_id="turn-1", quote="短内容"),),
    )

    await memory_manager.run_curator(scope="project", apply=True)

    record = memory_manager.get_contribution(outcome.contribution.id)
    assert record.status == "rejected"


async def test_non_curator_identity_cannot_run_curator(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    memory_manager = manager(
        tmp_path / "memory.db",
        repository,
        FixedExtractor(),
        automation_policy=enabled_policy(),
    )
    main = AgentIdentity.main_agent(
        "main-1",
        scopes=("project",),
    )
    with pytest.raises(MemoryAccessDeniedError):
        await memory_manager.run_curator(scope="project", actor=main)


async def test_curator_only_scans_scopes_allowed_by_policy(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    policy = enabled_policy(allowed_scopes=("project",))
    memory_manager = manager(
        tmp_path / "memory.db",
        repository,
        FixedExtractor(),
        automation_policy=policy,
    )
    repository.seed(content="项目记忆", scope="project")
    repository.seed(content="用户记忆", scope="user")

    report = await memory_manager.run_curator()

    assert report.scanned == 1
    assert all(finding.scope == "project" for finding in report.findings)
    with pytest.raises(DurableValidationError, match="不能访问"):
        await memory_manager.run_curator(scope="user")


async def test_curator_auto_archives_low_value_memory_only_when_enabled(
    tmp_path: Path,
) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    memory_manager = manager(
        tmp_path / "memory.db",
        repository,
        FixedExtractor(),
        automation_policy=enabled_policy(),
    )
    stale = repository.seed(content="长期没有使用的项目记录", importance=0.2)
    active = repository.seed(content="仍然重要的项目记录", importance=0.9)
    clock.advance(181 * 86_400_000)

    report = await memory_manager.run_curator(scope="project", apply=True)
    assert report.applied_count == 0
    assert (await memory_manager.get_lifecycle(stale.id)).state == "active"

    memory_manager.save_automation_policy(enabled_policy(curator_auto_archive=True))
    report = await memory_manager.run_curator(scope="project", apply=True)

    assert report.applied_count == 1
    assert (await memory_manager.get_lifecycle(stale.id)).state == "archived"
    assert (await memory_manager.get_lifecycle(active.id)).state == "active"
