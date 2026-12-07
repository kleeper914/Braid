"""Durable 测试使用的真实内存仓库与固定提取器。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from braid_durable import (
    AgentIdentity,
    AutomationPolicy,
    CandidateDraft,
    Conversation,
    ConversationTurn,
    DurableDatabase,
    DurableMemoryManager,
    Evidence,
    ExtractionRequest,
    ExtractionResponse,
    MemoryDraft,
    MemoryRecord,
    MemoryScope,
    MemoryUpdate,
    RepositoryConflictError,
    RepositoryError,
    RepositoryNotFoundError,
    RetrievalConfig,
)
from braid_durable.index import EmbeddingProvider
from braid_durable.retrieval import Reranker

T0 = 1_760_000_000_000


class StepClock:
    """每次读取都前进一毫秒，保证状态变更的时间戳单调。"""

    def __init__(self, now: int = T0) -> None:
        self._now = now

    def now_ms(self) -> int:
        self._now += 1
        return self._now

    def advance(self, milliseconds: int) -> None:
        if milliseconds < 0:
            raise ValueError("时间不能倒退")
        self._now += milliseconds


class InMemoryRepository:
    """遵守 Durable 仓库协议的真实内存实现，不复制正式存储。"""

    def __init__(self, clock: StepClock) -> None:
        self.clock = clock
        self.memories: dict[str, MemoryRecord] = {}
        self.add_calls: list[MemoryDraft] = []
        self.update_calls: list[tuple[str, MemoryUpdate]] = []
        self.fail_add_contains: str | None = None
        self._next_id = 1

    async def list_memories(self, scope: MemoryScope) -> tuple[MemoryRecord, ...]:
        items = [item for item in self.memories.values() if item.scope == scope]
        return tuple(sorted(items, key=lambda item: (item.created_at, item.id)))

    async def get_memory(self, memory_id: str) -> MemoryRecord | None:
        return self.memories.get(memory_id)

    async def add_memory(self, draft: MemoryDraft) -> MemoryRecord:
        if self.fail_add_contains is not None and self.fail_add_contains in draft.content:
            raise RepositoryError("测试仓库拒绝写入")
        now = self.clock.now_ms()
        memory_id = f"mem-{self._next_id:06d}"
        self._next_id += 1
        record = MemoryRecord(
            id=memory_id,
            content=draft.content,
            kind=draft.kind,
            scope=draft.scope,
            tags=draft.tags,
            importance=draft.importance,
            confidence=draft.confidence,
            source_kind=draft.source_kind,
            source_detail=draft.source_detail,
            session_id=None,
            created_at=now,
            updated_at=now,
        )
        self.memories[memory_id] = record
        self.add_calls.append(draft)
        return record

    async def update_memory(self, memory_id: str, update: MemoryUpdate) -> MemoryRecord:
        current = self.memories.get(memory_id)
        if current is None:
            raise RepositoryNotFoundError(f"没有找到记忆 {memory_id}")
        if current.updated_at != update.expected_updated_at:
            raise RepositoryConflictError(f"记忆 {memory_id} 已被其他操作修改")
        updated = replace(
            current,
            content=update.content,
            kind=update.kind,
            tags=update.tags,
            importance=update.importance,
            confidence=update.confidence,
            updated_at=self.clock.now_ms(),
        )
        self.memories[memory_id] = updated
        self.update_calls.append((memory_id, update))
        return updated

    async def delete_memory(self, memory_id: str) -> MemoryRecord:
        current = self.memories.pop(memory_id, None)
        if current is None:
            raise RepositoryNotFoundError(f"没有找到记忆 {memory_id}")
        return current

    def seed(
        self,
        *,
        content: str,
        kind: str = "fact",
        scope: MemoryScope = "project",
        tags: tuple[str, ...] = (),
        importance: float = 0.6,
    ) -> MemoryRecord:
        now = self.clock.now_ms()
        memory_id = f"mem-{self._next_id:06d}"
        self._next_id += 1
        record = MemoryRecord(
            id=memory_id,
            content=content,
            kind=kind,  # pyright: ignore[reportArgumentType]
            scope=scope,
            tags=tags,
            importance=importance,
            confidence=0.8,
            source_kind="user",
            source_detail="测试预置",
            session_id=None,
            created_at=now,
            updated_at=now,
        )
        self.memories[memory_id] = record
        return record


class FixedExtractor:
    """按固定顺序返回预设候选，记录每次请求。"""

    name = "fixed"

    def __init__(self, *responses: ExtractionResponse) -> None:
        self.responses = list(responses)
        self.requests: list[ExtractionRequest] = []

    async def extract(self, request: ExtractionRequest) -> ExtractionResponse:
        self.requests.append(request)
        if not self.responses:
            return ExtractionResponse(candidates=())
        return self.responses.pop(0)


def conversation(
    content: str,
    *,
    conversation_id: str = "conv-1",
    turn_id: str = "turn-1",
    role: str = "user",
    source_available: bool = True,
) -> Conversation:
    return Conversation(
        conversation_id=conversation_id,
        turns=(
            ConversationTurn(
                turn_id=turn_id,
                role=role,  # pyright: ignore[reportArgumentType]
                content=content,
                timestamp=T0,
            ),
        ),
        source_available=source_available,
    )


def candidate(
    content: str,
    *,
    quote: str | None = None,
    kind: str = "fact",
    scope: MemoryScope = "project",
    confidence: float = 0.9,
    source_kind: str = "user",
    tags: tuple[str, ...] = (),
) -> CandidateDraft:
    return CandidateDraft(
        content=content,
        kind=kind,  # pyright: ignore[reportArgumentType]
        scope=scope,
        tags=tags,
        importance=0.8,
        confidence=confidence,
        source_kind=source_kind,  # pyright: ignore[reportArgumentType]
        source_detail="测试会话",
        evidence=(Evidence(turn_id="turn-1", quote=quote or content),),
    )


def response(*drafts: CandidateDraft) -> ExtractionResponse:
    return ExtractionResponse(candidates=tuple(drafts))


def manager(
    database: Path,
    repository: InMemoryRepository,
    extractor: FixedExtractor,
    *,
    project_id: str = "project-a",
    session_id: str = "session-a",
    scopes: tuple[MemoryScope, ...] = ("user", "project"),
    embedding_provider: EmbeddingProvider | None = None,
    reranker: Reranker | None = None,
    retrieval_config: RetrievalConfig | None = None,
    automation_policy: AutomationPolicy | None = None,
    identity: AgentIdentity | None = None,
    conversation_loader: Callable[[str], Conversation | None] | None = None,
) -> DurableMemoryManager:
    return DurableMemoryManager(
        database=DurableDatabase(database),
        repository=repository,
        extractor=extractor,
        project_id=project_id,
        session_id=session_id,
        scopes=scopes,
        clock=repository.clock,
        embedding_provider=embedding_provider,
        reranker=reranker,
        retrieval_config=retrieval_config,
        automation_policy=automation_policy,
        identity=identity,
        conversation_loader=conversation_loader,
    )
