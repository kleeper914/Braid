"""Core Memory 与 Durable 的适配器：单一正式仓库与乐观并发。"""

from __future__ import annotations

from pathlib import Path

import pytest

from braid_coding_agent.memory import (
    MemoryAccess,
    MemoryContext,
    MemoryOptions,
    MemoryStore,
    build_memory_store,
)
from braid_coding_agent.memory.durable_adapter import CoreMemoryRepository, to_record
from braid_durable import (
    CandidateDraft,
    Conversation,
    ConversationTurn,
    DurableDatabase,
    DurableMemoryManager,
    Evidence,
    ExtractionRequest,
    ExtractionResponse,
    MemoryDraft,
    MemoryUpdate,
    RepositoryConflictError,
)

T0 = 1_760_000_000_000


class StepClock:
    def __init__(self, now: int = T0) -> None:
        self._now = now

    def now_ms(self) -> int:
        self._now += 1
        return self._now


class FixedExtractor:
    name = "fixed"

    def __init__(self, draft: CandidateDraft) -> None:
        self.draft = draft

    async def extract(self, request: ExtractionRequest) -> ExtractionResponse:
        del request
        return ExtractionResponse(candidates=(self.draft,))


def build_store(tmp_path: Path) -> tuple[MemoryStore, StepClock, Path]:
    project = tmp_path / "project"
    clock = StepClock()
    store = build_memory_store(
        options=MemoryOptions(
            enabled=True,
            agent_dir=tmp_path / "agent",
            project_root=project,
            project_dir=project / ".braid" / "memory",
        ),
        session_id="session-1",
        session_dir=tmp_path / "agent" / "sessions" / "session-1" / "memory",
        access=MemoryAccess(scopes=("user", "project", "session"), writable=True),
        clock=clock,
    )
    return store, clock, project


async def test_repository_maps_records_and_translates_conflicts(tmp_path: Path) -> None:
    store, clock, _ = build_store(tmp_path)
    repository = CoreMemoryRepository(store)

    added = await repository.add_memory(
        MemoryDraft(
            content="项目使用 uv 管理依赖",
            kind="decision",
            scope="project",
            tags=("构建",),
            importance=0.9,
        )
    )
    assert store.get(added.id).content == "项目使用 uv 管理依赖"
    assert to_record(store.get(added.id)) == added

    external = store.update(added.id, content="外部修改")
    with pytest.raises(RepositoryConflictError):
        await repository.update_memory(
            added.id,
            MemoryUpdate(
                content="Durable 修改",
                kind="decision",
                tags=("构建",),
                importance=0.9,
                confidence=1.0,
                expected_updated_at=added.updated_at,
            ),
        )

    assert external.content == "外部修改"
    assert await repository.get_memory("mem-000000") is None
    deleted = await repository.delete_memory(added.id)
    assert deleted.id == added.id
    assert store.list_entries("project") == []
    assert clock.now_ms() > T0


async def test_durable_approval_writes_only_through_core_store(tmp_path: Path) -> None:
    store, clock, _project = build_store(tmp_path)
    repository = CoreMemoryRepository(store)
    draft = CandidateDraft(
        content="团队每周五进行代码评审",
        kind="workflow",
        scope="project",
        importance=0.8,
        confidence=0.9,
        source_kind="user",
        evidence=(
            Evidence(
                turn_id="turn-1",
                quote="我们团队每周五进行代码评审",
            ),
        ),
    )
    durable = DurableMemoryManager(
        database=DurableDatabase(tmp_path / "agent" / "durable" / "memory.db"),
        repository=repository,
        extractor=FixedExtractor(draft),
        project_id="project-a",
        session_id=store.session_id,
        scopes=("user", "project", "session"),
        clock=clock,
    )
    conversation = Conversation(
        conversation_id="conv-1",
        turns=(
            ConversationTurn(
                turn_id="turn-1",
                role="user",
                content="我们团队每周五进行代码评审",
                timestamp=T0,
            ),
        ),
    )

    outcome = await durable.extract(conversation, scope="project")
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))
    assert store.list_entries("project") == []

    execution = await durable.approve_proposal(proposal.proposal.id)

    entries = store.list_entries("project")
    assert len(entries) == 1
    assert entries[0].id == execution.results[0].memory_id
    assert entries[0].content == "团队每周五进行代码评审"
    assert entries[0].source.detail.startswith(f"durable:{proposal.proposal.id}:0")
    assert durable.get_candidate(outcome.candidates[0].id).status == "applied"


def test_memory_context_exposes_durable_location(tmp_path: Path) -> None:
    store, _, project = build_store(tmp_path)
    context = MemoryContext(
        store,
        durable_database=tmp_path / "agent" / "durable" / "memory.db",
        project_root=project,
    )

    assert context.durable_database is not None
    assert context.project_root == project
