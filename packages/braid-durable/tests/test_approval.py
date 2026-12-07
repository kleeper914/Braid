"""审批、来源链与命名空间隔离。"""

from __future__ import annotations

from pathlib import Path

import pytest
from support import (
    FixedExtractor,
    InMemoryRepository,
    StepClock,
    candidate,
    conversation,
    manager,
    response,
)

from braid_durable import DurableMemoryManager, DurableNotFoundError, DurableStateError


def build(
    tmp_path: Path,
    *,
    project_id: str = "project-a",
) -> tuple[DurableMemoryManager, InMemoryRepository, FixedExtractor]:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    extractor = FixedExtractor(response(candidate("团队每周五进行代码评审")))
    return (
        manager(
            tmp_path / "durable" / "memory.db",
            repository,
            extractor,
            project_id=project_id,
        ),
        repository,
        extractor,
    )


async def test_approved_add_has_complete_provenance_chain(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    outcome = await durable.extract(conversation("我们团队每周五进行代码评审"), scope="project")
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))

    before = durable.proposal_execution(proposal.proposal.id)
    assert [result.status for result in before.results] == ["pending"]
    assert repository.memories == {}

    execution = await durable.approve_proposal(proposal.proposal.id, reviewer="tester")
    memory_id = execution.results[0].memory_id
    assert memory_id is not None

    history = await durable.memory_history(memory_id)
    actions = [record.action for record in history.provenance]
    assert actions == ["extracted", "proposed", "approved", "applied"]
    assert history.changes[0].proposal_id == proposal.proposal.id
    assert history.changes[0].proposal_status == "applied"
    assert history.changes[0].change.operation == "add"
    assert all(
        record.source_id == "conv-1" for record in history.provenance if record.action != "applied"
    )
    assert history.provenance[-1].memory_id == memory_id


async def test_approval_is_idempotent_and_does_not_duplicate_memory(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    outcome = await durable.extract(conversation("我们团队每周五进行代码评审"), scope="project")
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))

    first = await durable.approve_proposal(proposal.proposal.id)
    second = await durable.approve_proposal(proposal.proposal.id)

    assert first.proposal.status == "applied"
    assert second.proposal.status == "applied"
    assert len(repository.memories) == 1
    assert len(repository.add_calls) == 1
    assert second.results == first.results


async def test_rejected_candidate_cannot_enter_a_proposal(tmp_path: Path) -> None:
    durable, _, _ = build(tmp_path)
    outcome = await durable.extract(conversation("我们团队每周五进行代码评审"), scope="project")
    candidate_id = outcome.candidates[0].id
    durable.reject_candidate(candidate_id, reason="临时安排，不是长期规则")

    with pytest.raises(DurableStateError, match="不能整合"):
        await durable.consolidate(candidate_ids=(candidate_id,))


async def test_rejected_proposal_is_not_executed(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    outcome = await durable.extract(conversation("我们团队每周五进行代码评审"), scope="project")
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))
    durable.reject_proposal(proposal.proposal.id, reason="信息仍不稳定")

    with pytest.raises(DurableStateError, match="已被拒绝"):
        await durable.approve_proposal(proposal.proposal.id)
    assert repository.memories == {}


async def test_candidate_and_proposal_are_hidden_from_another_project(tmp_path: Path) -> None:
    first, _, _ = build(tmp_path, project_id="project-a")
    outcome = await first.extract(conversation("我们团队每周五进行代码评审"), scope="project")
    proposal = await first.consolidate(candidate_ids=(outcome.candidates[0].id,))

    other, _, _ = build(tmp_path, project_id="project-b")

    with pytest.raises(DurableNotFoundError):
        other.get_candidate(outcome.candidates[0].id)
    with pytest.raises(DurableNotFoundError):
        other.get_proposal(proposal.proposal.id)
    assert other.list_candidates() == ()
    assert other.list_proposals() == ()
    assert other.stats().provenance_records == 0


async def test_memory_history_does_not_expose_another_project(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    database = tmp_path / "durable" / "memory.db"
    first = manager(
        database,
        repository,
        FixedExtractor(response(candidate("团队每周五进行代码评审"))),
        project_id="project-a",
    )
    outcome = await first.extract(conversation("我们团队每周五进行代码评审"), scope="project")
    proposal = await first.consolidate(candidate_ids=(outcome.candidates[0].id,))
    execution = await first.approve_proposal(proposal.proposal.id)
    memory_id = execution.results[0].memory_id
    assert memory_id is not None

    other = manager(database, repository, FixedExtractor(), project_id="project-b")
    history = await other.memory_history(memory_id)

    assert history.provenance == ()
    assert history.changes == ()


async def test_concurrent_updates_do_not_silently_overwrite(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    database = tmp_path / "durable" / "memory.db"
    record = repository.seed(content="项目使用 uv 管理依赖")
    first = manager(
        database,
        repository,
        FixedExtractor(response(candidate("项目使用 uv 管理依赖并锁定版本"))),
    )
    second = manager(
        database,
        repository,
        FixedExtractor(response(candidate("项目使用 uv 管理依赖并固定版本号"))),
    )
    first_outcome = await first.extract(
        conversation("项目使用 uv 管理依赖并锁定版本"),
        scope="project",
    )
    second_outcome = await second.extract(
        conversation("项目使用 uv 管理依赖并固定版本号"),
        scope="project",
    )
    first_proposal = await first.consolidate(
        candidate_ids=(first_outcome.candidates[0].id,),
    )
    second_proposal = await second.consolidate(
        candidate_ids=(second_outcome.candidates[0].id,),
    )
    assert first_proposal.proposal.changes[0].target_memory_id == record.id
    assert second_proposal.proposal.changes[0].target_memory_id == record.id

    await first.approve_proposal(first_proposal.proposal.id)
    execution = await second.approve_proposal(second_proposal.proposal.id)

    assert execution.results[0].status == "failed"
    assert "已被其他操作修改" in execution.results[0].error
    current = repository.memories[record.id]
    assert current.content == "项目使用 uv 管理依赖并锁定版本"
