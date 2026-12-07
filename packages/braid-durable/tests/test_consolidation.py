"""整合：新增、合并、取代、冲突与提案持久化。"""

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

from braid_durable import (
    CandidateDraft,
    DurableMemoryManager,
    DurableValidationError,
    ProposalConflictError,
)
from braid_durable.repositories import CandidateRepository


def setup(
    tmp_path: Path,
    *drafts: CandidateDraft,
    existing: tuple[tuple[str, str], ...] = (),
) -> tuple[DurableMemoryManager, InMemoryRepository]:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    for content, kind in existing:
        repository.seed(content=content, kind=kind)
    durable = manager(
        tmp_path / "durable" / "memory.db",
        repository,
        FixedExtractor(response(*drafts)),
    )
    return durable, repository


async def test_consolidation_builds_reviewable_proposal_without_writing(tmp_path: Path) -> None:
    durable, repository = setup(
        tmp_path,
        candidate("团队每周五进行代码评审"),
        existing=(),
    )
    outcome = await durable.extract(conversation("我们团队每周五进行代码评审"), scope="project")

    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))

    change = proposal.proposal.changes[0]
    assert change.operation == "add"
    assert change.after is not None
    assert change.after.content == "团队每周五进行代码评审"
    assert proposal.proposal.status == "pending"
    assert proposal.proposal.id in {item.id for item in durable.list_proposals()}
    assert repository.memories == {}


async def test_exact_duplicate_becomes_noop_and_applies_without_new_memory(
    tmp_path: Path,
) -> None:
    durable, repository = setup(
        tmp_path,
        candidate("项目使用 uv 管理依赖", kind="decision"),
        existing=(("项目使用 uv 管理依赖", "decision"),),
    )
    outcome = await durable.extract(conversation("项目使用 uv 管理依赖"), scope="project")
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))

    assert proposal.proposal.changes[0].operation == "noop"
    execution = await durable.approve_proposal(proposal.proposal.id)

    assert execution.proposal.status == "applied"
    assert execution.applied_count == 1
    assert len(repository.memories) == 1
    assert repository.add_calls == []
    stored = durable.get_candidate(outcome.candidates[0].id)
    assert stored.status == "applied"
    assert stored.applied_memory_id in repository.memories


async def test_high_overlap_merge_preserves_both_parts(tmp_path: Path) -> None:
    durable, repository = setup(
        tmp_path,
        candidate("项目统一使用 uv workspace 管理依赖并校验锁文件", kind="decision"),
        existing=(("项目统一使用 uv workspace 管理依赖并提交锁文件", "decision"),),
    )
    outcome = await durable.extract(
        conversation("项目统一使用 uv workspace 管理依赖并校验锁文件"),
        scope="project",
    )
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))

    change = proposal.proposal.changes[0]
    assert change.operation == "merge"
    assert change.before is not None
    assert change.after is not None
    assert "项目统一使用 uv workspace 管理依赖并提交锁文件" in change.after.content
    assert "锁文件" in change.after.content

    await durable.approve_proposal(proposal.proposal.id)

    updated = repository.memories[change.target_memory_id or ""]
    assert "锁文件" in updated.content


async def test_supersede_marker_replaces_existing_content(tmp_path: Path) -> None:
    durable, repository = setup(
        tmp_path,
        candidate("项目改用 uv workspace 管理依赖", kind="decision"),
        existing=(("项目使用 uv 管理依赖", "decision"),),
    )
    outcome = await durable.extract(conversation("项目改用 uv workspace 管理依赖"), scope="project")
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))

    change = proposal.proposal.changes[0]
    assert change.operation == "supersede"
    await durable.approve_proposal(proposal.proposal.id)

    updated = repository.memories[change.target_memory_id or ""]
    assert updated.content == "项目改用 uv workspace 管理依赖"


async def test_polarity_conflict_cannot_be_approved(tmp_path: Path) -> None:
    durable, repository = setup(
        tmp_path,
        candidate("项目禁止使用 Ruff 检查代码"),
        existing=(("项目允许使用 Ruff 检查代码", "fact"),),
    )
    outcome = await durable.extract(conversation("项目禁止使用 Ruff 检查代码"), scope="project")
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))

    assert proposal.proposal.has_conflicts is True
    assert "否定语义" in proposal.proposal.conflict_summary
    assert durable.list_conflicts() == (proposal.proposal,)

    with pytest.raises(ProposalConflictError):
        await durable.approve_proposal(proposal.proposal.id)
    assert repository.update_calls == []

    rejected = durable.reject_proposal(proposal.proposal.id, reason="人工确认保留旧规则")
    assert rejected.status == "rejected"
    candidate_record = durable.get_candidate(outcome.candidates[0].id)
    assert candidate_record.status == "pending"
    assert candidate_record.proposal_id is None


async def test_partial_failure_is_recorded_and_retry_does_not_duplicate(
    tmp_path: Path,
) -> None:
    durable, repository = setup(
        tmp_path,
        candidate("第一条独立记忆"),
        candidate("第二条独立记忆"),
    )
    outcome = await durable.extract(conversation("第一条独立记忆；第二条独立记忆"), scope="project")
    first = next(item for item in outcome.candidates if item.content == "第一条独立记忆")
    second = next(item for item in outcome.candidates if item.content == "第二条独立记忆")
    proposal = await durable.consolidate(candidate_ids=(first.id, second.id))
    repository.fail_add_contains = "第二条"

    failed = await durable.approve_proposal(proposal.proposal.id)

    assert failed.proposal.status == "failed"
    assert [result.status for result in failed.results] == ["applied", "failed"]
    assert len(repository.memories) == 1
    assert durable.get_candidate(first.id).status == "applied"
    assert durable.get_candidate(second.id).status == "failed"

    repository.fail_add_contains = None
    retried = await durable.approve_proposal(proposal.proposal.id)

    assert retried.proposal.status == "applied"
    assert [result.status for result in retried.results] == ["applied", "applied"]
    assert len(repository.memories) == 2
    assert len(repository.add_calls) == 2


async def test_scope_mismatch_candidate_cannot_be_consolidated(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    durable = manager(
        tmp_path / "durable" / "memory.db",
        repository,
        FixedExtractor(response(candidate("用户偏好中文", kind="preference", scope="user"))),
    )
    user = await durable.extract(conversation("用户偏好中文"), scope="user")

    with pytest.raises(DurableValidationError, match="不属于当前项目"):
        await durable.consolidate(
            scope="project",
            candidate_ids=(user.candidates[0].id,),
        )


async def test_releasing_a_rejected_proposal_keeps_newer_ownership(tmp_path: Path) -> None:
    durable, _ = setup(tmp_path, candidate("团队每周五进行代码评审"))
    outcome = await durable.extract(conversation("我们团队每周五进行代码评审"), scope="project")
    candidate_id = outcome.candidates[0].id
    first = await durable.consolidate(candidate_ids=(candidate_id,))
    durable.reject_proposal(first.proposal.id, reason="需要重新整理")
    second = await durable.consolidate(candidate_ids=(candidate_id,))

    candidates = CandidateRepository(durable.database)
    released = candidates.clear_proposal(
        candidate_id,
        proposal_id=first.proposal.id,
        updated_at=second.proposal.created_at,
    )

    assert released is False
    assert candidates.get(candidate_id).proposal_id == second.proposal.id
