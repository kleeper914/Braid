"""高级检索：通道、融合、Scope 与生命周期过滤。"""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

from support import FixedExtractor, InMemoryRepository, StepClock, manager

from braid_durable import (
    EmbeddingConfig,
    EmbeddingIdentity,
    RetrievalConfig,
    RetrievalFilters,
    RetrievalHit,
    RetrievalQuery,
    fit_hits,
)


def build(tmp_path: Path) -> tuple[object, InMemoryRepository]:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    durable = manager(tmp_path / "durable" / "memory.db", repository, FixedExtractor())
    return durable, repository


def test_disabled_embedding_removes_semantic_channel() -> None:
    config = RetrievalConfig(
        mode="hybrid",
        embedding=EmbeddingConfig(enabled=False),
    )
    assert config.channels == ("exact", "keyword", "fulltext")


async def test_exact_keyword_and_fulltext_channels(tmp_path: Path) -> None:
    durable, repository = build(tmp_path)
    exact = repository.seed(content="项目使用 uv 管理依赖", tags=("构建",))
    keyword = repository.seed(content="团队每周五评审", tags=("评审",))
    fulltext = repository.seed(content="发布流程需要更新 changelog")

    by_id = await durable.retrieve(memory_id=exact.id)
    assert [hit.memory.id for hit in by_id.hits] == [exact.id]
    assert by_id.hits[0].channels == ("exact",)

    by_tag = await durable.search("评审")
    assert keyword.id in [hit.memory.id for hit in by_tag.hits]

    by_text = await durable.search("changelog")
    assert fulltext.id in [hit.memory.id for hit in by_text.hits]


async def test_hybrid_deduplicates_and_uses_current_content(tmp_path: Path) -> None:
    durable, repository = build(tmp_path)
    item = repository.seed(
        content="项目使用 uv 管理依赖并提交锁文件",
        tags=("uv",),
    )

    result = await durable.search("uv 锁文件")

    ids = [hit.memory.id for hit in result.hits]
    assert ids == [item.id]
    assert set(result.hits[0].channels) >= {"keyword", "fulltext", "semantic"}


async def test_scope_filter_intersects_with_authorization(tmp_path: Path) -> None:
    durable, repository = build(tmp_path)
    project = repository.seed(content="项目记忆", scope="project")
    user = repository.seed(content="用户记忆", scope="user")
    repository.seed(content="会话记忆", scope="session")

    result = await durable.retrieve(
        text="记忆",
        filters=RetrievalFilters(scopes=("session", "user")),
    )

    ids = {hit.memory.id for hit in result.hits}
    assert user.id in ids
    assert project.id not in ids


async def test_archived_and_expired_memories_are_hidden(tmp_path: Path) -> None:
    durable, repository = build(tmp_path)
    archived = repository.seed(content="归档检索目标", importance=0.9)
    expired = repository.seed(content="过期检索目标", importance=0.9)
    active = repository.seed(content="有效检索目标", importance=0.9)

    await durable.archive(archived.id, reason="不再使用")
    await durable.set_validity(expired.id, valid_until=1)

    result = await durable.search("检索目标")

    ids = {hit.memory.id for hit in result.hits}
    assert active.id in ids
    assert archived.id not in ids
    assert expired.id not in ids

    historical = await durable.retrieve(
        text="检索目标",
        filters=RetrievalFilters(states=("active", "archived", "expired")),
    )
    historical_ids = {hit.memory.id for hit in historical.hits}
    assert archived.id in historical_ids
    assert expired.id in historical_ids


async def test_supersede_hides_old_and_keeps_both_records(tmp_path: Path) -> None:
    durable, repository = build(tmp_path)
    old = repository.seed(content="项目使用 pip 管理依赖", importance=0.9)

    _, replacement = await durable.supersede_memory(
        old.id,
        content="项目改用 uv 管理依赖",
        reason="工具链更新",
    )

    result = await durable.search("管理依赖")
    ids = {hit.memory.id for hit in result.hits}
    assert replacement.id in ids
    assert old.id not in ids
    lifecycle = await durable.get_lifecycle(old.id)
    assert lifecycle.state == "superseded"
    assert lifecycle.superseded_by == replacement.id


async def test_update_reindexes_and_keeps_version_history(tmp_path: Path) -> None:
    durable, repository = build(tmp_path)
    item = repository.seed(content="旧流程使用脚本发布", importance=0.9)

    updated = await durable.update_memory(
        item.id,
        content="新流程使用流水线发布",
        reason="流程调整",
    )

    old_hits = await durable.search("脚本")
    assert item.id not in {hit.memory.id for hit in old_hits.hits}
    new_hits = await durable.search("流水线")
    assert updated.id in {hit.memory.id for hit in new_hits.hits}
    versions = await durable.memory_versions(item.id)
    assert [version.operation for version in versions] == ["update"]
    assert versions[0].before is not None
    assert "脚本" in versions[0].before.content
    assert "流水线" in versions[0].after.content  # type: ignore[union-attr]


async def test_embedding_provider_failure_degrades_to_lexical(tmp_path: Path) -> None:
    class BrokenEmbedding:
        identity = EmbeddingIdentity(provider="broken", model="v1", dimension=8)

        async def embed_documents(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
            raise RuntimeError("provider offline")

        async def embed_query(self, text: str) -> tuple[float, ...]:
            raise RuntimeError("provider offline")

    clock = StepClock()
    repository = InMemoryRepository(clock)
    durable = manager(
        tmp_path / "durable" / "memory.db",
        repository,
        FixedExtractor(),
        embedding_provider=BrokenEmbedding(),
    )
    item = repository.seed(content="离线时仍可全文检索", tags=("离线",))

    result = await durable.search("离线")

    assert item.id in {hit.memory.id for hit in result.hits}
    assert any(diagnostic.channel == "semantic" for diagnostic in result.diagnostics)


async def test_custom_embedding_provider_is_used(tmp_path: Path) -> None:
    class TinyEmbedding:
        identity = EmbeddingIdentity(provider="tiny", model="v1", dimension=4)

        async def embed_documents(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
            return tuple(self._embed(text) for text in texts)

        async def embed_query(self, text: str) -> tuple[float, ...]:
            return self._embed(text)

        def _embed(self, text: str) -> tuple[float, ...]:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            values = tuple(float(value) for value in digest[:4])
            norm = sum(value * value for value in values) ** 0.5 or 1.0
            return tuple(value / norm for value in values)

    clock = StepClock()
    repository = InMemoryRepository(clock)
    durable = manager(
        tmp_path / "durable" / "memory.db",
        repository,
        FixedExtractor(),
        embedding_provider=TinyEmbedding(),
    )
    item = repository.seed(content="自定义向量提供者可用")

    result = await durable.retrieve(RetrievalQuery(text="自定义向量", limit=3, candidate_limit=10))

    assert result.hits
    assert result.hits[0].memory.id == item.id
    assert result.hits[0].semantic_score > 0


async def test_metadata_filters_limit_results(tmp_path: Path) -> None:
    durable, repository = build(tmp_path)
    repository.seed(
        content="构建流程记录",
        kind="workflow",
        tags=("构建", "uv"),
        importance=0.9,
    )
    repository.seed(
        content="构建偏好记录",
        kind="preference",
        tags=("构建",),
        importance=0.3,
    )

    result = await durable.retrieve(
        text="构建",
        filters=RetrievalFilters(
            kinds=("workflow",),
            tags=("uv",),
            min_importance=0.5,
        ),
    )

    assert [hit.memory.kind for hit in result.hits] == ["workflow"]
    assert result.hits[0].memory.tags == ("构建", "uv")


async def test_reranker_can_reorder_and_failure_keeps_initial_order(tmp_path: Path) -> None:
    class ReverseReranker:
        name = "reverse"

        async def rerank(
            self, query: str, hits: tuple[RetrievalHit, ...], *, limit: int
        ) -> tuple[tuple[str, float], ...]:
            del query
            return tuple(
                (hit.memory.id, float(limit - index))
                for index, hit in enumerate(reversed(hits[:limit]))
            )

    class BrokenReranker:
        name = "broken"

        async def rerank(
            self, query: str, hits: tuple[RetrievalHit, ...], *, limit: int
        ) -> tuple[tuple[str, float], ...]:
            del query, hits, limit
            raise RuntimeError("reranker offline")

    clock = StepClock()
    repository = InMemoryRepository(clock)
    first = repository.seed(content="alpha pipeline", importance=0.9)
    second = repository.seed(content="alpha pipeline notes", importance=0.8)
    reordering = manager(
        tmp_path / "durable" / "reverse.db",
        repository,
        FixedExtractor(),
        reranker=ReverseReranker(),
    )

    result = await reordering.search("alpha", rerank=True)

    assert [hit.memory.id for hit in result.hits] == [second.id, first.id]
    assert result.hits[0].rerank_score is not None

    broken = manager(
        tmp_path / "durable" / "broken.db",
        repository,
        FixedExtractor(),
        reranker=BrokenReranker(),
    )
    fallback = await broken.search("alpha", rerank=True)

    assert {hit.memory.id for hit in fallback.hits} == {first.id, second.id}
    assert any(item.channel == "rerank" for item in fallback.diagnostics)


def test_fit_hits_keeps_complete_memories_in_rank_order() -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    short = repository.seed(content="短记忆")
    long = repository.seed(content="长记忆" * 200)
    third = repository.seed(content="第三条")
    hits = tuple(
        RetrievalHit(
            memory=record,
            score=1.0 - index / 10,
            channels=("keyword",),
            matched_terms=(),
            lexical_score=1.0,
            semantic_score=0.0,
            rerank_score=None,
            decayed_importance=record.importance,
            effective_state="active",
            lifecycle=_lifecycle(record),
            ranks=(("keyword", index + 1),),
        )
        for index, record in enumerate((short, long, third))
    )

    selected, used, truncated = fit_hits(hits, max_tokens=20)

    assert [hit.memory.id for hit in selected] == [short.id]
    assert used <= 20
    assert truncated is True
    assert long.content not in {hit.memory.content for hit in selected}


async def test_embedding_dimension_change_is_detected(tmp_path: Path) -> None:
    class ChangingEmbedding:
        def __init__(self, dimension: int, *, document_dimension: int | None = None) -> None:
            self.identity = EmbeddingIdentity(provider="changing", model="v1", dimension=dimension)
            self._dimension = dimension
            self._document_dimension = (
                dimension if document_dimension is None else document_dimension
            )

        async def embed_documents(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
            return tuple(self._embed(text, self._document_dimension) for text in texts)

        async def embed_query(self, text: str) -> tuple[float, ...]:
            return self._embed(text, self._dimension)

        def _embed(self, text: str, dimension: int) -> tuple[float, ...]:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            values = [float(value) for value in digest[:dimension]]
            norm = sum(value * value for value in values) ** 0.5 or 1.0
            return tuple(value / norm for value in values)

    clock = StepClock()
    repository = InMemoryRepository(clock)
    path = tmp_path / "durable" / "memory.db"
    first = manager(
        path,
        repository,
        FixedExtractor(),
        embedding_provider=ChangingEmbedding(4),
    )
    item = repository.seed(content="维度变化检测目标")
    await first.search("维度变化")

    second = manager(
        path,
        repository,
        FixedExtractor(),
        embedding_provider=ChangingEmbedding(8, document_dimension=4),
    )
    result = await second.search("维度变化")

    assert item.id in {hit.memory.id for hit in result.hits}
    assert any(item.channel == "semantic" for item in result.diagnostics)


async def test_embedding_model_change_removes_incompatible_vectors(tmp_path: Path) -> None:
    class ModelEmbedding:
        def __init__(self, model: str) -> None:
            self.identity = EmbeddingIdentity(provider="changing", model=model, dimension=4)

        async def embed_documents(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
            return tuple(self._embed(text) for text in texts)

        async def embed_query(self, text: str) -> tuple[float, ...]:
            return self._embed(text)

        def _embed(self, text: str) -> tuple[float, ...]:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            values = tuple(float(value) for value in digest[:4])
            norm = sum(value * value for value in values) ** 0.5 or 1.0
            return tuple(value / norm for value in values)

    clock = StepClock()
    repository = InMemoryRepository(clock)
    path = tmp_path / "durable" / "memory.db"
    first = manager(
        path,
        repository,
        FixedExtractor(),
        embedding_provider=ModelEmbedding("v1"),
    )
    item = repository.seed(content="模型变化后重建向量")
    await first.search("模型变化")

    second = manager(
        path,
        repository,
        FixedExtractor(),
        embedding_provider=ModelEmbedding("v2"),
    )
    result = await second.search("模型变化")

    assert item.id in {hit.memory.id for hit in result.hits}
    assert result.hits[0].semantic_score > 0
    with sqlite3.connect(path) as connection:
        models = connection.execute("SELECT DISTINCT model FROM memory_embeddings").fetchall()
    assert models == [("v2",)]


async def test_corrupt_vector_is_reembedded(tmp_path: Path) -> None:
    durable, repository = build(tmp_path)
    item = repository.seed(content="损坏向量需要重建")
    await durable.search("损坏向量")
    path = tmp_path / "durable" / "memory.db"
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE memory_embeddings SET vector = ?", (b"broken",))

    result = await durable.search("损坏向量")

    hit = next(hit for hit in result.hits if hit.memory.id == item.id)
    assert hit.semantic_score > 0
    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "SELECT dimension, length(vector) FROM memory_embeddings WHERE memory_id = ?",
            (item.id,),
        ).fetchone()
    assert row is not None
    assert row[1] == 4 * row[0]


async def test_embedding_batch_size_comes_from_config(tmp_path: Path) -> None:
    class CountingEmbedding:
        identity = EmbeddingIdentity(provider="counting", model="v1", dimension=4)

        def __init__(self) -> None:
            self.batches: list[int] = []

        async def embed_documents(self, texts: tuple[str, ...]) -> tuple[tuple[float, ...], ...]:
            self.batches.append(len(texts))
            return tuple((1.0, 0.0, 0.0, 0.0) for _ in texts)

        async def embed_query(self, text: str) -> tuple[float, ...]:
            del text
            return (1.0, 0.0, 0.0, 0.0)

    clock = StepClock()
    repository = InMemoryRepository(clock)
    provider = CountingEmbedding()
    durable = manager(
        tmp_path / "durable" / "memory.db",
        repository,
        FixedExtractor(),
        embedding_provider=provider,
        retrieval_config=RetrievalConfig(
            mode="semantic",
            top_k=5,
            candidate_k=10,
            embedding=EmbeddingConfig(dimension=4, batch_size=2),
        ),
    )
    for index in range(5):
        repository.seed(content=f"批量向量记忆 {index}")

    await durable.search("批量向量")

    assert provider.batches == [2, 2, 1]


async def test_rebuild_index_does_not_change_formal_memories(tmp_path: Path) -> None:
    durable, repository = build(tmp_path)
    item = repository.seed(content="索引重建不修改正式记忆", importance=0.7)
    before = dict(repository.memories)

    await durable.rebuild_index()

    assert repository.memories == before
    assert repository.memories[item.id] == item


def _lifecycle(record: object) -> object:
    from braid_durable import LifecycleRecord

    return LifecycleRecord(
        memory_id=record.id,  # type: ignore[attr-defined]
        namespace="project:project-a",
        scope=record.scope,  # type: ignore[attr-defined]
        state="active",
        created_at=record.created_at,  # type: ignore[attr-defined]
        updated_at=record.updated_at,  # type: ignore[attr-defined]
    )
