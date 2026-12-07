"""可重复的检索评估指标。

评估只依赖固定的 Memory 集合、Query 与相关性标注，不调用外部模型服务。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

from braid_durable.models import MemoryScope
from braid_durable.retrieval import MemoryRetriever, RetrievalFilters, RetrievalQuery

__all__ = [
    "EvaluationCase",
    "EvaluationReport",
    "mrr",
    "ndcg_at_k",
    "precision_at_k",
    "recall_at_k",
    "run_evaluation",
]


@dataclass(slots=True, frozen=True)
class EvaluationCase:
    """一条评估查询与相关性标注。"""

    name: str
    query: str
    relevant_ids: tuple[str, ...]
    filters: RetrievalFilters = field(default_factory=RetrievalFilters)
    forbidden_ids: tuple[str, ...] = ()


@dataclass(slots=True, frozen=True)
class CaseResult:
    name: str
    ranked_ids: tuple[str, ...]
    relevant_ids: tuple[str, ...]
    forbidden_found: tuple[str, ...]


@dataclass(slots=True, frozen=True)
class EvaluationReport:
    k: int
    cases: tuple[CaseResult, ...]
    recall: float
    precision: float
    mrr: float
    ndcg: float


def recall_at_k(ranked: Sequence[str], relevant: Sequence[str], k: int) -> float:
    if not relevant:
        return 0.0
    found = len(set(ranked[:k]) & set(relevant))
    return found / len(set(relevant))


def precision_at_k(ranked: Sequence[str], relevant: Sequence[str], k: int) -> float:
    if k <= 0:
        return 0.0
    found = len(set(ranked[:k]) & set(relevant))
    return found / min(k, max(1, len(ranked)))


def mrr(ranked: Sequence[str], relevant: Sequence[str]) -> float:
    relevant_set = set(relevant)
    for index, memory_id in enumerate(ranked, start=1):
        if memory_id in relevant_set:
            return 1.0 / index
    return 0.0


def ndcg_at_k(ranked: Sequence[str], relevant: Sequence[str], k: int) -> float:
    relevant_set = set(relevant)
    if not relevant_set:
        return 0.0
    dcg = 0.0
    for index, memory_id in enumerate(ranked[:k], start=1):
        if memory_id in relevant_set:
            dcg += 1.0 / math.log2(index + 1)
    ideal = sum(1.0 / math.log2(index + 1) for index in range(1, min(k, len(relevant_set)) + 1))
    return 0.0 if ideal == 0 else dcg / ideal


async def run_evaluation(
    retriever: MemoryRetriever,
    cases: Sequence[EvaluationCase],
    *,
    scopes: Sequence[MemoryScope],
    k: int = 5,
) -> EvaluationReport:
    """执行固定用例并汇总指标。"""
    if not cases:
        raise ValueError("至少需要一条评估用例")
    if k <= 0:
        raise ValueError("k 必须大于 0")
    results: list[CaseResult] = []
    for case in cases:
        filters = case.filters
        if not filters.scopes:
            filters = RetrievalFilters(
                scopes=tuple(scopes),
                kinds=filters.kinds,
                tags=filters.tags,
                states=filters.states,
                min_importance=filters.min_importance,
                min_confidence=filters.min_confidence,
                valid_at=filters.valid_at,
            )
        result = await retriever.search(
            RetrievalQuery(
                text=case.query,
                filters=filters,
                limit=k,
                candidate_limit=max(k, 40),
            )
        )
        ranked = tuple(hit.memory.id for hit in result.hits)
        forbidden = tuple(memory_id for memory_id in case.forbidden_ids if memory_id in ranked)
        results.append(
            CaseResult(
                name=case.name,
                ranked_ids=ranked,
                relevant_ids=case.relevant_ids,
                forbidden_found=forbidden,
            )
        )
    total = len(results)
    return EvaluationReport(
        k=k,
        cases=tuple(results),
        recall=sum(recall_at_k(item.ranked_ids, item.relevant_ids, k) for item in results) / total,
        precision=sum(precision_at_k(item.ranked_ids, item.relevant_ids, k) for item in results)
        / total,
        mrr=sum(mrr(item.ranked_ids, item.relevant_ids) for item in results) / total,
        ndcg=sum(ndcg_at_k(item.ranked_ids, item.relevant_ids, k) for item in results) / total,
    )
