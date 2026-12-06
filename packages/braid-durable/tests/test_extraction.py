"""提取：候选持久化、幂等、证据校验与来源记录。"""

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
    DurableStateError,
    ExtractionResponse,
)


def build(
    tmp_path: Path,
    *drafts: CandidateDraft,
    extractor_response: ExtractionResponse | None = None,
) -> tuple[DurableMemoryManager, InMemoryRepository, FixedExtractor]:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    fixed = FixedExtractor(extractor_response or response(*drafts))
    return manager(tmp_path / "durable" / "memory.db", repository, fixed), repository, fixed


async def test_extraction_persists_candidates_and_reuses_same_source(tmp_path: Path) -> None:
    durable, repository, extractor = build(
        tmp_path,
        candidate(
            "用户偏好使用中文回答",
            quote="我平时希望回答使用中文",
            kind="preference",
        ),
    )
    source = conversation("我平时希望回答使用中文")

    first = await durable.extract(source, scope="project")

    assert first.created_count == 1
    assert first.reused_count == 0
    assert first.candidates[0].status == "pending"
    assert first.candidates[0].source_kind == "user"
    assert first.candidates[0].evidence[0].role == "user"
    assert repository.memories == {}

    reopened = manager(
        tmp_path / "durable" / "memory.db",
        repository,
        FixedExtractor(),
    )
    restored = reopened.get_candidate(first.candidates[0].id)
    assert restored.content == "用户偏好使用中文回答"
    assert [item.id for item in reopened.list_extractions()] == [first.extraction.id]
    assert [item.id for item in reopened.extraction_candidates(first.extraction.id)] == [
        first.candidates[0].id
    ]

    second = await durable.extract(source, scope="project")

    assert second.reused is True
    assert second.extraction.id == first.extraction.id
    assert second.candidates[0].id == first.candidates[0].id
    assert len(extractor.requests) == 1
    assert len(durable.list_candidates()) == 1


async def test_extraction_rejects_unsupported_evidence_and_sensitive_content(
    tmp_path: Path,
) -> None:
    durable, _, _ = build(
        tmp_path,
        candidate("项目使用 Ruff", quote="这句话不在会话里"),
        candidate("password: abcdefghijk"),
        candidate("项目使用 uv", quote="项目使用 uv"),
    )

    outcome = await durable.extract(conversation("项目使用 uv 管理依赖"), scope="project")

    assert [item.content for item in outcome.candidates] == ["项目使用 uv"]
    assert any("无法在轮次" in warning for warning in outcome.warnings)
    assert any("敏感信息" in warning for warning in outcome.warnings)


async def test_agent_claim_without_user_evidence_is_downgraded(tmp_path: Path) -> None:
    durable, _, _ = build(
        tmp_path,
        candidate(
            "项目要求所有提交先运行测试",
            quote="所有提交先运行测试",
            source_kind="user",
        ),
    )

    outcome = await durable.extract(
        conversation("所有提交先运行测试", role="assistant"),
        scope="project",
    )

    stored = outcome.candidates[0]
    assert stored.source_kind == "agent"
    assert stored.confidence == 0.7
    assert any("降级为 Agent 推断" in warning for warning in outcome.warnings)


async def test_duplicate_candidates_inside_one_extraction_are_collapsed(tmp_path: Path) -> None:
    durable, _, _ = build(
        tmp_path,
        candidate("项目使用 uv 管理依赖", confidence=0.7),
        candidate("项目使用  UV   管理依赖", confidence=0.95),
    )

    outcome = await durable.extract(conversation("项目使用 uv 管理依赖"), scope="project")

    assert len(outcome.candidates) == 1
    assert outcome.candidates[0].confidence == 0.95
    assert any("另一条候选重复" in warning for warning in outcome.warnings)


async def test_empty_extraction_is_persisted_without_candidates(tmp_path: Path) -> None:
    durable, _, _ = build(tmp_path, extractor_response=response())

    outcome = await durable.extract(conversation("今天天气不错"), scope="project")

    assert outcome.candidates == ()
    assert outcome.extraction.candidate_count == 0
    assert durable.list_candidates() == ()


async def test_candidate_status_and_scope_are_visible_in_lists(tmp_path: Path) -> None:
    durable, _, _ = build(
        tmp_path,
        candidate("用户偏好中文", kind="preference", scope="user"),
    )

    outcome = await durable.extract(conversation("用户偏好中文"), scope="user")
    candidate_id = outcome.candidates[0].id
    rejected = durable.reject_candidate(candidate_id, reason="证据不足")
    assert rejected.status == "rejected"
    assert [item.id for item in durable.list_candidates(status="rejected")] == [candidate_id]
    assert durable.list_candidates(scope="project") == ()

    with pytest.raises(DurableStateError):
        durable.approve_candidate(candidate_id)
