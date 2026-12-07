"""高级检索与生命周期的配置对象。

配置对象只描述行为，不读取文件，也不依赖具体 Harness。调用方可以从 JSON、
环境变量或 Braid 的 settings.json 构造这些对象。所有字段在构造时校验。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from braid_durable.errors import DurableValidationError
from braid_durable.models import MEMORY_KINDS, MemoryKind

__all__ = [
    "DecayConfig",
    "DurableMemoryConfig",
    "EmbeddingConfig",
    "HybridConfig",
    "LifecycleConfig",
    "RetrievalConfig",
    "RetrievalMode",
]

type RetrievalMode = Literal["exact", "keyword", "fulltext", "semantic", "hybrid"]

RETRIEVAL_MODES: tuple[RetrievalMode, ...] = (
    "exact",
    "keyword",
    "fulltext",
    "semantic",
    "hybrid",
)


def _unit(name: str, value: float) -> float:
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise DurableValidationError(f"{name}必须在 0 到 1 之间")
    return value


def _positive(name: str, value: float) -> float:
    if not math.isfinite(value) or value <= 0:
        raise DurableValidationError(f"{name}必须大于 0")
    return value


@dataclass(slots=True, frozen=True)
class EmbeddingConfig:
    """语义检索使用的 Embedding 设置。

    ``provider = "none"`` 关闭语义检索。具体 Provider 由调用方注入；这里只记录
    期望的标识与维度，用于识别索引兼容性。
    """

    enabled: bool = True
    provider: str = "local-hash"
    model: str = "local-hash-v1"
    dimension: int = 256
    min_score: float = 0.05
    batch_size: int = 64

    def __post_init__(self) -> None:
        if not self.provider.strip():
            raise DurableValidationError("Embedding Provider 不能为空")
        if not self.model.strip():
            raise DurableValidationError("Embedding 模型不能为空")
        if not 1 <= self.dimension <= 4096:
            raise DurableValidationError("Embedding 维度必须在 1 到 4096 之间")
        _unit("语义检索最低分数", self.min_score)
        if not 1 <= self.batch_size <= 2048:
            raise DurableValidationError("Embedding 批量大小必须在 1 到 2048 之间")


@dataclass(slots=True, frozen=True)
class HybridConfig:
    """混合检索的融合参数。

    使用 Reciprocal Rank Fusion（RRF）融合不同通道。RRF 只依赖名次，不比较不同
    通道的原始分数，因此全文与语义分数不需要处在同一量纲。
    """

    rrf_k: int = 60
    keyword_weight: float = 0.8
    fulltext_weight: float = 1.0
    semantic_weight: float = 1.0
    importance_weight: float = 0.15
    confidence_weight: float = 0.05
    min_score: float = 0.0

    def __post_init__(self) -> None:
        if self.rrf_k <= 0:
            raise DurableValidationError("RRF k 必须大于 0")
        for name, value in (
            ("关键词权重", self.keyword_weight),
            ("全文权重", self.fulltext_weight),
            ("语义权重", self.semantic_weight),
            ("重要性权重", self.importance_weight),
            ("置信度权重", self.confidence_weight),
        ):
            if not math.isfinite(value) or value < 0:
                raise DurableValidationError(f"{name}不能为负")
        _unit("混合检索最低分数", self.min_score)


@dataclass(slots=True, frozen=True)
class RetrievalConfig:
    """检索入口的完整配置。"""

    mode: RetrievalMode = "hybrid"
    top_k: int = 8
    candidate_k: int = 40
    rerank_enabled: bool = False
    rerank_candidates: int = 20
    context_token_budget: int = 1_500
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    hybrid: HybridConfig = field(default_factory=HybridConfig)

    def __post_init__(self) -> None:
        if self.mode not in RETRIEVAL_MODES:
            raise DurableValidationError(f"未知的检索模式: {self.mode!r}")
        if not 1 <= self.top_k <= 200:
            raise DurableValidationError("top_k 必须在 1 到 200 之间")
        if not 1 <= self.candidate_k <= 1_000:
            raise DurableValidationError("candidate_k 必须在 1 到 1000 之间")
        if self.candidate_k < self.top_k:
            raise DurableValidationError("candidate_k 不能小于 top_k")
        if not 1 <= self.rerank_candidates <= 1_000:
            raise DurableValidationError("rerank_candidates 必须在 1 到 1000 之间")
        if self.context_token_budget <= 0:
            raise DurableValidationError("上下文 Token 预算必须大于 0")

    @property
    def channels(self) -> tuple[str, ...]:
        semantic = self.embedding.enabled and self.embedding.provider.casefold() != "none"
        if self.mode == "exact":
            return ("exact",)
        if self.mode == "keyword":
            return ("exact", "keyword")
        if self.mode == "fulltext":
            return ("exact", "keyword", "fulltext")
        if self.mode == "semantic":
            return ("exact", "semantic") if semantic else ("exact",)
        return (
            ("exact", "keyword", "fulltext", "semantic")
            if semantic
            else ("exact", "keyword", "fulltext")
        )


@dataclass(slots=True, frozen=True)
class DecayConfig:
    """重要性衰减设置。

    衰减只影响排序，不修改正式记忆的 ``importance``，也不影响 ``confidence``。
    """

    enabled: bool = True
    half_life_days: float = 90.0
    category_half_life_days: tuple[tuple[MemoryKind, float], ...] = ()
    floor: float = 0.2
    access_boost: float = 0.05
    max_access_count: int = 20

    def __post_init__(self) -> None:
        _positive("默认半衰期", self.half_life_days)
        _unit("衰减下限", self.floor)
        _unit("访问次数加成", self.access_boost)
        if self.max_access_count <= 0:
            raise DurableValidationError("最大访问次数必须大于 0")
        seen: set[str] = set()
        for kind, days in self.category_half_life_days:
            if kind not in MEMORY_KINDS:
                raise DurableValidationError(f"未知的记忆类别: {kind!r}")
            if kind in seen:
                raise DurableValidationError(f"类别 {kind} 的半衰期重复")
            seen.add(kind)
            _positive(f"类别 {kind} 的半衰期", days)

    def half_life_for(self, kind: MemoryKind) -> float:
        for current, days in self.category_half_life_days:
            if current == kind:
                return days
        return self.half_life_days


@dataclass(slots=True, frozen=True)
class LifecycleConfig:
    """有效期与归档策略。"""

    default_valid_days: int | None = None
    archive_after_days: int = 180
    archive_importance_threshold: float = 0.25

    def __post_init__(self) -> None:
        if self.default_valid_days is not None and self.default_valid_days <= 0:
            raise DurableValidationError("默认有效期必须大于 0 天")
        if self.archive_after_days <= 0:
            raise DurableValidationError("归档观察期必须大于 0 天")
        _unit("归档重要性阈值", self.archive_importance_threshold)


@dataclass(slots=True, frozen=True)
class DurableMemoryConfig:
    """Durable 高级能力的完整配置。"""

    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    decay: DecayConfig = field(default_factory=DecayConfig)
    lifecycle: LifecycleConfig = field(default_factory=LifecycleConfig)
