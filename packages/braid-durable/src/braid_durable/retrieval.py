"""统一检索入口：精确、关键词、全文、语义、混合与重排。

所有通道都只返回定位结果，最终正文从 ``MemoryRepository`` 读取。Scope 过滤、
生命周期状态与元数据过滤在融合之前执行；请求范围只能与授权范围取交集。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

from braid_durable.clock import Clock
from braid_durable.config import DecayConfig, RetrievalConfig
from braid_durable.errors import (
    DurableError,
    DurableStorageError,
    DurableValidationError,
)
from braid_durable.index import EmbeddingProvider, IndexStatus, MemoryIndex, tokenize
from braid_durable.lifecycle import (
    EffectiveLifecycleState,
    LifecycleRecord,
    LifecycleRepository,
    decayed_importance,
)
from braid_durable.models import (
    MEMORY_KINDS,
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    content_digest,
)
from braid_durable.protocol import MemoryRepository

__all__ = [
    "LexicalOverlapReranker",
    "MemoryRetriever",
    "Reranker",
    "RetrievalDiagnostic",
    "RetrievalFilters",
    "RetrievalHit",
    "RetrievalQuery",
    "RetrievalResult",
    "estimate_tokens",
    "fit_hits",
]

type RetrievalChannel = Literal["exact", "keyword", "fulltext", "semantic"]


@dataclass(slots=True, frozen=True)
class RetrievalFilters:
    """检索过滤条件。``states`` 为空时按默认有效状态过滤。"""

    scopes: tuple[MemoryScope, ...] = ()
    kinds: tuple[MemoryKind, ...] = ()
    tags: tuple[str, ...] = ()
    states: tuple[EffectiveLifecycleState, ...] = ()
    min_importance: float = 0.0
    min_confidence: float = 0.0
    valid_at: int | None = None

    def __post_init__(self) -> None:
        for scope in self.scopes:
            if scope not in ("user", "project", "session"):
                raise DurableValidationError(f"未知的记忆范围: {scope!r}")
        for kind in self.kinds:
            if kind not in MEMORY_KINDS:
                raise DurableValidationError(f"未知的记忆类别: {kind!r}")
        for state in self.states:
            if state not in ("active", "archived", "superseded", "expired", "deleted"):
                raise DurableValidationError(f"未知的生命周期状态: {state!r}")
        for name, value in (
            ("最低重要性", self.min_importance),
            ("最低置信度", self.min_confidence),
        ):
            if not math.isfinite(value) or not 0.0 <= value <= 1.0:
                raise DurableValidationError(f"{name}必须在 0 到 1 之间")
        if self.valid_at is not None and self.valid_at < 0:
            raise DurableValidationError("有效时间不能为负")
        object.__setattr__(self, "tags", tuple(dict.fromkeys(tag.casefold() for tag in self.tags)))

    def allowed_states(self) -> tuple[EffectiveLifecycleState, ...]:
        if self.states:
            return self.states
        return ("active",)


@dataclass(slots=True, frozen=True)
class RetrievalQuery:
    """一次检索请求。"""

    text: str = ""
    memory_id: str | None = None
    exact_content: str | None = None
    filters: RetrievalFilters = field(default_factory=RetrievalFilters)
    limit: int = 8
    candidate_limit: int = 40
    rerank: bool = False

    def __post_init__(self) -> None:
        if not self.text.strip() and self.memory_id is None and self.exact_content is None:
            raise DurableValidationError("检索至少需要查询文本、记忆 id 或精确内容")
        if not 1 <= self.limit <= 200:
            raise DurableValidationError("检索数量必须在 1 到 200 之间")
        if not 1 <= self.candidate_limit <= 1_000:
            raise DurableValidationError("候选数量必须在 1 到 1000 之间")
        if self.candidate_limit < self.limit:
            raise DurableValidationError("候选数量不能小于返回数量")


@dataclass(slots=True, frozen=True)
class RetrievalDiagnostic:
    """一条检索降级或索引修复说明。"""

    channel: str
    message: str


@dataclass(slots=True, frozen=True)
class RetrievalHit:
    """一条检索命中。正文来自当前正式记忆。"""

    memory: MemoryRecord
    score: float
    channels: tuple[RetrievalChannel, ...]
    matched_terms: tuple[str, ...]
    lexical_score: float
    semantic_score: float
    rerank_score: float | None
    decayed_importance: float
    effective_state: EffectiveLifecycleState
    lifecycle: LifecycleRecord
    ranks: tuple[tuple[RetrievalChannel, int], ...]


@dataclass(slots=True, frozen=True)
class RetrievalResult:
    """一次检索的完整结果。"""

    hits: tuple[RetrievalHit, ...]
    diagnostics: tuple[RetrievalDiagnostic, ...]
    index_status: IndexStatus | None


class Reranker(Protocol):
    """可选的候选重排 Provider。"""

    @property
    def name(self) -> str: ...

    async def rerank(
        self,
        query: str,
        hits: Sequence[RetrievalHit],
        *,
        limit: int,
    ) -> tuple[tuple[str, float], ...]: ...


class LexicalOverlapReranker:
    """基于词项覆盖率的本地重排器，不依赖外部服务。"""

    name = "lexical-overlap"

    async def rerank(
        self,
        query: str,
        hits: Sequence[RetrievalHit],
        *,
        limit: int,
    ) -> tuple[tuple[str, float], ...]:
        terms = set(tokenize(query))
        if not terms:
            return ()
        phrase = query.strip().casefold()
        scored: list[tuple[str, float]] = []
        for hit in hits:
            content = hit.memory.content.casefold()
            overlap = len(terms & set(tokenize(content))) / len(terms)
            bonus = 0.2 if phrase and phrase in content else 0.0
            scored.append((hit.memory.id, round(min(1.0, overlap + bonus), 6)))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return tuple(scored[:limit])


def estimate_tokens(text: str) -> int:
    """粗略估算 Token 数：中文按字，其他字符按四个一组。"""
    cjk = sum(1 for char in text if "\u4e00" <= char <= "\u9fff")
    other = len(text) - cjk
    return max(1, cjk + (other + 3) // 4)


def fit_hits(
    hits: Sequence[RetrievalHit],
    *,
    max_tokens: int,
    token_counter: Callable[[str], int] = estimate_tokens,
    reserve_tokens: int = 0,
) -> tuple[tuple[RetrievalHit, ...], int, bool]:
    """按顺序选择能放进预算的完整记忆，不截断单条正文。"""
    if max_tokens <= 0:
        return (), reserve_tokens, bool(hits)
    selected: list[RetrievalHit] = []
    used = reserve_tokens
    truncated = False
    for hit in hits:
        cost = token_counter(hit.memory.content) + 12
        if used + cost > max_tokens:
            truncated = True
            continue
        selected.append(hit)
        used += cost
    return tuple(selected), used, truncated


class MemoryRetriever:
    """把多个检索通道组合成一个稳定入口。"""

    def __init__(
        self,
        *,
        repository: MemoryRepository,
        lifecycle: LifecycleRepository,
        index: MemoryIndex,
        config: RetrievalConfig,
        decay: DecayConfig,
        clock: Clock,
        scopes: Sequence[MemoryScope],
        namespace_for: Callable[[MemoryScope], str],
        embedding: EmbeddingProvider | None,
        reranker: Reranker | None,
    ) -> None:
        self._repository = repository
        self._lifecycle = lifecycle
        self._index = index
        self._config = config
        self._decay = decay
        self._clock = clock
        self._scopes = tuple(scopes)
        self._namespace_for = namespace_for
        self._embedding = embedding
        self._reranker = reranker

    async def search(self, query: RetrievalQuery) -> RetrievalResult:
        now = self._clock.now_ms()
        diagnostics: list[RetrievalDiagnostic] = []
        scopes = self._effective_scopes(query.filters.scopes)
        if not scopes:
            return RetrievalResult(
                hits=(),
                diagnostics=(
                    RetrievalDiagnostic(
                        channel="scope",
                        message="请求范围与授权范围没有交集，未执行检索",
                    ),
                ),
                index_status=None,
            )
        records, lifecycles = await self._load(scopes, query.filters, now)
        records_by_id = {record.id: record for record in records}
        content_hashes = {record.id: content_digest(record.content) for record in records}
        for scope in scopes:
            namespace = self._namespace_for(scope)
            scoped = [record for record in records if record.scope == scope]
            try:
                report = await self._index.reconcile(namespace, scoped)
            except DurableError as exc:
                diagnostics.append(RetrievalDiagnostic(channel="index", message=str(exc)))
                try:
                    self._index.mark_dirty(str(exc))
                except DurableError as mark_exc:
                    diagnostics.append(
                        RetrievalDiagnostic(
                            channel="index",
                            message=f"无法记录索引失败状态：{mark_exc}",
                        )
                    )
            else:
                if report.embedding_error:
                    diagnostics.append(
                        RetrievalDiagnostic(
                            channel="semantic",
                            message=f"Embedding 索引不可用：{report.embedding_error}",
                        )
                    )
        channel_scores: dict[RetrievalChannel, list[tuple[str, float, tuple[str, ...]]]] = {}
        channels = self._config.channels
        if "exact" in channels:
            channel_scores["exact"] = self._exact(records, query)
        if "keyword" in channels and query.text.strip():
            channel_scores["keyword"] = self._keyword(records, query.text)
        if "fulltext" in channels and query.text.strip():
            fulltext = self._fulltext(
                scopes,
                query.text,
                query.candidate_limit,
                content_hashes,
                diagnostics,
            )
            channel_scores["fulltext"] = [
                (memory_id, score, ())
                for memory_id, score in fulltext
                if memory_id in records_by_id
            ]
        if "semantic" in channels and query.text.strip():
            semantic = await self._semantic(
                scopes,
                query.text,
                query.candidate_limit,
                content_hashes,
                diagnostics,
            )
            channel_scores["semantic"] = [
                (memory_id, score, ())
                for memory_id, score in semantic
                if memory_id in records_by_id
            ]
        hits = self._merge(
            channel_scores,
            records_by_id,
            lifecycles,
            now,
            diagnostics,
        )
        if (query.rerank or self._config.rerank_enabled) and self._reranker is not None:
            hits = await self._rerank(query.text, hits, diagnostics)
        limit = min(query.limit, self._config.top_k)
        selected = tuple(hits[:limit])
        if selected:
            self._record_access(selected, now, diagnostics)
        return RetrievalResult(
            hits=selected,
            diagnostics=tuple(diagnostics),
            index_status=(
                self._index.status_for_records(records, self._namespace_for) if records else None
            ),
        )

    def _effective_scopes(self, requested: Sequence[MemoryScope]) -> tuple[MemoryScope, ...]:
        if not requested:
            return self._scopes
        allowed = set(self._scopes)
        return tuple(scope for scope in requested if scope in allowed)

    async def _load(
        self,
        scopes: Sequence[MemoryScope],
        filters: RetrievalFilters,
        now: int,
    ) -> tuple[list[MemoryRecord], dict[str, LifecycleRecord]]:
        records: list[MemoryRecord] = []
        lifecycles: dict[str, LifecycleRecord] = {}
        allowed_states = filters.allowed_states()
        valid_at = now if filters.valid_at is None else filters.valid_at
        for scope in scopes:
            namespace = self._namespace_for(scope)
            for record in await self._repository.list_memories(scope):
                if filters.kinds and record.kind not in filters.kinds:
                    continue
                if filters.tags and not all(tag in record.tags for tag in filters.tags):
                    continue
                if record.importance < filters.min_importance:
                    continue
                if record.confidence < filters.min_confidence:
                    continue
                lifecycle = self._lifecycle.get(record.id, namespace)
                if lifecycle is None:
                    if self._lifecycle.tombstone_exists(record.id, namespace):
                        continue
                    lifecycle = _default_lifecycle(record, namespace)
                state = lifecycle.effective_state(valid_at)
                if state not in allowed_states:
                    continue
                records.append(record)
                lifecycles[record.id] = lifecycle
        return records, lifecycles

    def _exact(
        self, records: Sequence[MemoryRecord], query: RetrievalQuery
    ) -> list[tuple[str, float, tuple[str, ...]]]:
        hits: list[tuple[str, float, tuple[str, ...]]] = []
        if query.memory_id is not None:
            for record in records:
                if record.id == query.memory_id:
                    hits.append((record.id, 1.0, ()))
        if query.exact_content is not None:
            wanted = " ".join(query.exact_content.split()).casefold()
            for record in records:
                normalized = " ".join(record.content.split()).casefold()
                if normalized == wanted and all(item[0] != record.id for item in hits):
                    hits.append((record.id, 1.0, ()))
        return hits

    def _keyword(
        self, records: Sequence[MemoryRecord], query: str
    ) -> list[tuple[str, float, tuple[str, ...]]]:
        terms = tokenize(query)
        if not terms:
            return []
        phrase = query.strip().casefold()
        hits: list[tuple[str, float, tuple[str, ...]]] = []
        for record in records:
            tags = set(record.tags)
            matched: list[str] = []
            score = 0.0
            if phrase and phrase in tags:
                score += 6.0
                matched.append(phrase)
            for term in terms:
                if term in tags:
                    score += 4.0
                    matched.append(term)
                elif term in record.kind:
                    score += 1.5
                    matched.append(term)
                elif term in record.source_detail.casefold():
                    score += 0.5
                    matched.append(term)
            if score > 0:
                hits.append((record.id, score, tuple(dict.fromkeys(matched))))
        hits.sort(key=lambda item: (-item[1], item[0]))
        return hits

    def _fulltext(
        self,
        scopes: Sequence[MemoryScope],
        text: str,
        limit: int,
        content_hashes: dict[str, str],
        diagnostics: list[RetrievalDiagnostic],
    ) -> list[tuple[str, float]]:
        results: list[tuple[str, float]] = []
        for scope in scopes:
            namespace = self._namespace_for(scope)
            try:
                results.extend(
                    self._index.search_fulltext(
                        namespace,
                        text,
                        limit=limit,
                        current_hashes=content_hashes,
                    )
                )
            except DurableError as exc:
                diagnostics.append(RetrievalDiagnostic(channel="fulltext", message=str(exc)))
        results.sort(key=lambda item: (-item[1], item[0]))
        return results[:limit]

    async def _semantic(
        self,
        scopes: Sequence[MemoryScope],
        text: str,
        limit: int,
        content_hashes: dict[str, str],
        diagnostics: list[RetrievalDiagnostic],
    ) -> list[tuple[str, float]]:
        if self._embedding is None:
            diagnostics.append(
                RetrievalDiagnostic(
                    channel="semantic",
                    message="未配置 Embedding Provider，语义检索已跳过",
                )
            )
            return []
        try:
            vector = await self._embedding.embed_query(text)
        except Exception as exc:
            diagnostics.append(
                RetrievalDiagnostic(
                    channel="semantic",
                    message=f"Embedding Provider 不可用：{exc}",
                )
            )
            return []
        results: list[tuple[str, float]] = []
        for scope in scopes:
            namespace = self._namespace_for(scope)
            try:
                results.extend(
                    self._index.search_vector(
                        namespace,
                        vector,
                        limit=limit,
                        current_hashes=content_hashes,
                    )
                )
            except DurableError as exc:
                diagnostics.append(RetrievalDiagnostic(channel="semantic", message=str(exc)))
        minimum = self._config.embedding.min_score
        results = [item for item in results if item[1] >= minimum]
        results.sort(key=lambda item: (-item[1], item[0]))
        return results[:limit]

    def _merge(
        self,
        channel_scores: dict[RetrievalChannel, list[tuple[str, float, tuple[str, ...]]]],
        records: dict[str, MemoryRecord],
        lifecycles: dict[str, LifecycleRecord],
        now: int,
        diagnostics: list[RetrievalDiagnostic],
    ) -> list[RetrievalHit]:
        channel_ranks: dict[str, dict[RetrievalChannel, int]] = {}
        channel_raw: dict[str, dict[RetrievalChannel, float]] = {}
        channel_terms: dict[str, set[str]] = {}
        for channel, items in channel_scores.items():
            for rank, (memory_id, score, terms) in enumerate(items, start=1):
                if memory_id not in records:
                    continue
                channel_ranks.setdefault(memory_id, {})[channel] = rank
                channel_raw.setdefault(memory_id, {})[channel] = score
                channel_terms.setdefault(memory_id, set()).update(terms)
        hits: list[RetrievalHit] = []
        hybrid = self._config.mode == "hybrid"
        for memory_id, ranks in channel_ranks.items():
            record = records[memory_id]
            lifecycle = lifecycles[memory_id]
            decayed = decayed_importance(record, lifecycle, now_ms=now, config=self._decay)
            if hybrid:
                score = 0.0
                weights = {
                    "exact": 1.0,
                    "keyword": self._config.hybrid.keyword_weight,
                    "fulltext": self._config.hybrid.fulltext_weight,
                    "semantic": self._config.hybrid.semantic_weight,
                }
                for channel, rank in ranks.items():
                    score += weights[channel] / (self._config.hybrid.rrf_k + rank)
                score *= 1.0 + (
                    self._config.hybrid.importance_weight * decayed
                    + self._config.hybrid.confidence_weight * record.confidence
                )
            else:
                raw = channel_raw[memory_id]
                exact = raw.get("exact")
                if exact is not None:
                    score = 1.0
                else:
                    maximum = max(raw.values()) if raw else 0.0
                    score = 0.0 if maximum <= 0 else max(raw.values()) / maximum
            if score < self._config.hybrid.min_score:
                continue
            semantic = channel_raw[memory_id].get("semantic", 0.0)
            lexical = max(
                channel_raw[memory_id].get("keyword", 0.0),
                channel_raw[memory_id].get("fulltext", 0.0),
            )
            hits.append(
                RetrievalHit(
                    memory=record,
                    score=round(score, 6),
                    channels=tuple(ranks),
                    matched_terms=tuple(sorted(channel_terms[memory_id])),
                    lexical_score=round(lexical, 6),
                    semantic_score=round(semantic, 6),
                    rerank_score=None,
                    decayed_importance=decayed,
                    effective_state=lifecycle.effective_state(now),
                    lifecycle=lifecycle,
                    ranks=tuple(ranks.items()),
                )
            )
        hits.sort(
            key=lambda hit: (
                -hit.score,
                -hit.decayed_importance,
                -hit.memory.updated_at,
                hit.memory.id,
            )
        )
        if not hits and diagnostics:
            return []
        return hits

    async def _rerank(
        self,
        query: str,
        hits: list[RetrievalHit],
        diagnostics: list[RetrievalDiagnostic],
    ) -> list[RetrievalHit]:
        if self._reranker is None or not hits:
            return hits
        limit = min(self._config.rerank_candidates, len(hits))
        candidates = hits[:limit]
        try:
            scores = await self._reranker.rerank(query, candidates, limit=limit)
        except Exception as exc:
            diagnostics.append(
                RetrievalDiagnostic(
                    channel="rerank",
                    message=f"Reranker 不可用，保留初步排序：{exc}",
                )
            )
            return hits
        by_id = {memory_id: score for memory_id, score in scores}
        reranked = [
            RetrievalHit(
                memory=hit.memory,
                score=hit.score,
                channels=hit.channels,
                matched_terms=hit.matched_terms,
                lexical_score=hit.lexical_score,
                semantic_score=hit.semantic_score,
                rerank_score=by_id.get(hit.memory.id),
                decayed_importance=hit.decayed_importance,
                effective_state=hit.effective_state,
                lifecycle=hit.lifecycle,
                ranks=hit.ranks,
            )
            for hit in hits
        ]
        reranked.sort(
            key=lambda hit: (
                -(hit.rerank_score if hit.rerank_score is not None else -1.0),
                -hit.score,
                hit.memory.id,
            )
        )
        return reranked

    def _record_access(
        self,
        hits: Sequence[RetrievalHit],
        now: int,
        diagnostics: list[RetrievalDiagnostic],
    ) -> None:
        scopes: set[MemoryScope] = {hit.memory.scope for hit in hits}
        for scope in scopes:
            namespace = self._namespace_for(scope)
            ids = [hit.memory.id for hit in hits if hit.memory.scope == scope]
            try:
                for memory_id in ids:
                    self._lifecycle.ensure(
                        memory_id,
                        namespace=namespace,
                        scope=scope,
                        now_ms=now,
                    )
                self._lifecycle.record_access(ids, namespace=namespace, now_ms=now)
            except DurableStorageError as exc:
                diagnostics.append(RetrievalDiagnostic(channel="stats", message=str(exc)))


def _default_lifecycle(record: MemoryRecord, namespace: str) -> LifecycleRecord:
    return LifecycleRecord(
        memory_id=record.id,
        namespace=namespace,
        scope=record.scope,
        state="active",
        created_at=record.created_at,
        updated_at=record.updated_at,
    )
