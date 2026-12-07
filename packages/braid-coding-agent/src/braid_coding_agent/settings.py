"""``settings.json`` 的公共字段与 MCP 配置。

配置文件由 :mod:`braid_coding_agent.config` 统一读取；本模块只定义配置对象里
跨模块共享的 MCP 设置，避免 ``config``、``cli`` 与 ``mcp`` 之间互相导入。
服务器定义仍放在独立的 ``mcp.json``，这里只保存所有服务器共用的加载方式与预算。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal, cast

from braid_ai.types import JsonValue

#: 文件名。位置是 ``agent_dir / SETTINGS_FILE_NAME``（默认 ``~/.braid/settings.json``）。
SETTINGS_FILE_NAME = "settings.json"

_MCP_KEYS = frozenset(
    {"loading", "tool_token_budget", "connect_timeout_s", "call_timeout_s", "cache"}
)


class SettingsError(ValueError):
    """``settings.json`` 的字段不合法。消息带字段路径，不带密钥值。"""


@dataclass(slots=True, frozen=True)
class McpSettings:
    """``settings.json`` 的 ``mcp`` 节：全局加载方式与预算。"""

    #: 默认把工具延迟加载。``eager`` 只适合工具很少且每次都要用的服务器。
    loading: Literal["lazy", "eager"] = "lazy"
    #: 延迟加载目录在系统提示词里的近似 Token 上限。0 表示不放目录。
    tool_token_budget: int = 4_000
    #: 建立连接与握手的上限。
    connect_timeout_s: float = 15.0
    #: 单次工具调用的默认上限；服务器条目里的 ``timeout`` 优先。
    call_timeout_s: float = 60.0
    #: 是否把发现结果写进 ``mcp_cache.json``，供 ``braid mcp get`` 与诊断使用。
    cache: bool = True


@dataclass(slots=True, frozen=True)
class MemoryEmbeddingSettings:
    """语义检索使用的 Embedding 设置。"""

    enabled: bool = True
    provider: str = "local-hash"
    model: str = "local-hash-v1"
    dimension: int = 256
    min_score: float = 0.05
    batch_size: int = 64


@dataclass(slots=True, frozen=True)
class MemoryHybridSettings:
    """混合检索的融合参数。"""

    rrf_k: int = 60
    keyword_weight: float = 0.8
    fulltext_weight: float = 1.0
    semantic_weight: float = 1.0
    importance_weight: float = 0.15
    confidence_weight: float = 0.05
    min_score: float = 0.0


@dataclass(slots=True, frozen=True)
class MemoryRetrievalSettings:
    """检索入口配置。"""

    mode: Literal["exact", "keyword", "fulltext", "semantic", "hybrid"] = "hybrid"
    top_k: int = 8
    candidate_k: int = 40
    rerank_enabled: bool = False
    rerank_candidates: int = 20
    context_token_budget: int = 1_500
    embedding: MemoryEmbeddingSettings = field(default_factory=MemoryEmbeddingSettings)
    hybrid: MemoryHybridSettings = field(default_factory=MemoryHybridSettings)


@dataclass(slots=True, frozen=True)
class MemoryDecaySettings:
    """重要性衰减配置。衰减只影响排序。"""

    enabled: bool = True
    half_life_days: float = 90.0
    category_half_life_days: tuple[tuple[str, float], ...] = ()
    floor: float = 0.2
    access_boost: float = 0.05
    max_access_count: int = 20


@dataclass(slots=True, frozen=True)
class MemoryLifecycleSettings:
    """有效期与归档策略。"""

    default_valid_days: int | None = None
    archive_after_days: int = 180
    archive_importance_threshold: float = 0.25


@dataclass(slots=True, frozen=True)
class MemorySettings:
    """``settings.json`` 的 ``memory`` 节。"""

    enabled: bool = True
    max_injected_chars: int = 6_000
    baseline_limit: int = 8
    retrieval_limit: int = 8
    baseline_importance: float = 0.75
    retrieval: MemoryRetrievalSettings = field(default_factory=MemoryRetrievalSettings)
    decay: MemoryDecaySettings = field(default_factory=MemoryDecaySettings)
    lifecycle: MemoryLifecycleSettings = field(default_factory=MemoryLifecycleSettings)

    def to_durable_config(self) -> object:
        """构造 Durable 配置对象。只有启用 Durable 能力时才导入该包。"""
        from braid_durable import (
            DecayConfig,
            DurableMemoryConfig,
            EmbeddingConfig,
            HybridConfig,
            LifecycleConfig,
            RetrievalConfig,
        )
        from braid_durable.models import MemoryKind

        categories = cast(
            "tuple[tuple[MemoryKind, float], ...]",
            self.decay.category_half_life_days,
        )
        return DurableMemoryConfig(
            retrieval=RetrievalConfig(
                mode=self.retrieval.mode,
                top_k=self.retrieval.top_k,
                candidate_k=self.retrieval.candidate_k,
                rerank_enabled=self.retrieval.rerank_enabled,
                rerank_candidates=self.retrieval.rerank_candidates,
                context_token_budget=self.retrieval.context_token_budget,
                embedding=EmbeddingConfig(
                    enabled=self.retrieval.embedding.enabled,
                    provider=self.retrieval.embedding.provider,
                    model=self.retrieval.embedding.model,
                    dimension=self.retrieval.embedding.dimension,
                    min_score=self.retrieval.embedding.min_score,
                    batch_size=self.retrieval.embedding.batch_size,
                ),
                hybrid=HybridConfig(
                    rrf_k=self.retrieval.hybrid.rrf_k,
                    keyword_weight=self.retrieval.hybrid.keyword_weight,
                    fulltext_weight=self.retrieval.hybrid.fulltext_weight,
                    semantic_weight=self.retrieval.hybrid.semantic_weight,
                    importance_weight=self.retrieval.hybrid.importance_weight,
                    confidence_weight=self.retrieval.hybrid.confidence_weight,
                    min_score=self.retrieval.hybrid.min_score,
                ),
            ),
            decay=DecayConfig(
                enabled=self.decay.enabled,
                half_life_days=self.decay.half_life_days,
                category_half_life_days=categories,
                floor=self.decay.floor,
                access_boost=self.decay.access_boost,
                max_access_count=self.decay.max_access_count,
            ),
            lifecycle=LifecycleConfig(
                default_valid_days=self.lifecycle.default_valid_days,
                archive_after_days=self.lifecycle.archive_after_days,
                archive_importance_threshold=self.lifecycle.archive_importance_threshold,
            ),
        )


_MEMORY_KEYS = frozenset(
    {
        "enabled",
        "max_injected_chars",
        "baseline_limit",
        "retrieval_limit",
        "baseline_importance",
        "retrieval",
        "decay",
        "lifecycle",
    }
)
_MEMORY_RETRIEVAL_KEYS = frozenset(
    {
        "mode",
        "top_k",
        "candidate_k",
        "rerank_enabled",
        "rerank_candidates",
        "context_token_budget",
        "embedding",
        "hybrid",
    }
)
_MEMORY_EMBEDDING_KEYS = frozenset(
    {"enabled", "provider", "model", "dimension", "min_score", "batch_size"}
)
_MEMORY_HYBRID_KEYS = frozenset(
    {
        "rrf_k",
        "keyword_weight",
        "fulltext_weight",
        "semantic_weight",
        "importance_weight",
        "confidence_weight",
        "min_score",
    }
)
_MEMORY_DECAY_KEYS = frozenset(
    {
        "enabled",
        "half_life_days",
        "category_half_life_days",
        "floor",
        "access_boost",
        "max_access_count",
    }
)
_MEMORY_LIFECYCLE_KEYS = frozenset(
    {"default_valid_days", "archive_after_days", "archive_importance_threshold"}
)
_RETRIEVAL_MODES = frozenset({"exact", "keyword", "fulltext", "semantic", "hybrid"})


def _object(value: JsonValue, *, where: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise SettingsError(f"{where}: 必须是 JSON 对象")
    return dict(value)


def _unknown(value: dict[str, JsonValue], allowed: frozenset[str], *, where: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise SettingsError(
            f"{where}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(allowed))}）"
        )


def _bool(value: JsonValue, *, where: str) -> bool:
    if not isinstance(value, bool):
        raise SettingsError(f"{where}: 必须是 true 或 false")
    return value


def _int(value: JsonValue, *, where: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SettingsError(f"{where}: 必须是整数")
    if not minimum <= value <= maximum:
        raise SettingsError(f"{where}: 必须在 {minimum} 到 {maximum} 之间")
    return value


def _float(value: JsonValue, *, where: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise SettingsError(f"{where}: 必须是数字")
    number = float(value)
    if not math.isfinite(number) or not minimum <= number <= maximum:
        raise SettingsError(f"{where}: 必须在 {minimum} 到 {maximum} 之间")
    return number


def _text(value: JsonValue, *, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{where}: 必须是非空字符串")
    return value.strip()


def _parse_embedding(
    value: JsonValue, *, where: str, base: MemoryEmbeddingSettings
) -> MemoryEmbeddingSettings:
    raw = _object(value, where=where)
    _unknown(raw, _MEMORY_EMBEDDING_KEYS, where=where)
    return MemoryEmbeddingSettings(
        enabled=_bool(raw.get("enabled", base.enabled), where=f"{where}.enabled"),
        provider=_text(raw.get("provider", base.provider), where=f"{where}.provider"),
        model=_text(raw.get("model", base.model), where=f"{where}.model"),
        dimension=_int(
            raw.get("dimension", base.dimension),
            where=f"{where}.dimension",
            minimum=1,
            maximum=4096,
        ),
        min_score=_float(
            raw.get("min_score", base.min_score),
            where=f"{where}.min_score",
            minimum=0.0,
            maximum=1.0,
        ),
        batch_size=_int(
            raw.get("batch_size", base.batch_size),
            where=f"{where}.batch_size",
            minimum=1,
            maximum=2048,
        ),
    )


def _parse_hybrid(
    value: JsonValue, *, where: str, base: MemoryHybridSettings
) -> MemoryHybridSettings:
    raw = _object(value, where=where)
    _unknown(raw, _MEMORY_HYBRID_KEYS, where=where)
    return MemoryHybridSettings(
        rrf_k=_int(
            raw.get("rrf_k", base.rrf_k),
            where=f"{where}.rrf_k",
            minimum=1,
            maximum=10_000,
        ),
        keyword_weight=_float(
            raw.get("keyword_weight", base.keyword_weight),
            where=f"{where}.keyword_weight",
            minimum=0.0,
            maximum=1_000.0,
        ),
        fulltext_weight=_float(
            raw.get("fulltext_weight", base.fulltext_weight),
            where=f"{where}.fulltext_weight",
            minimum=0.0,
            maximum=1_000.0,
        ),
        semantic_weight=_float(
            raw.get("semantic_weight", base.semantic_weight),
            where=f"{where}.semantic_weight",
            minimum=0.0,
            maximum=1_000.0,
        ),
        importance_weight=_float(
            raw.get("importance_weight", base.importance_weight),
            where=f"{where}.importance_weight",
            minimum=0.0,
            maximum=1_000.0,
        ),
        confidence_weight=_float(
            raw.get("confidence_weight", base.confidence_weight),
            where=f"{where}.confidence_weight",
            minimum=0.0,
            maximum=1_000.0,
        ),
        min_score=_float(
            raw.get("min_score", base.min_score),
            where=f"{where}.min_score",
            minimum=0.0,
            maximum=1.0,
        ),
    )


def _parse_retrieval(
    value: JsonValue, *, where: str, base: MemoryRetrievalSettings
) -> MemoryRetrievalSettings:
    raw = _object(value, where=where)
    _unknown(raw, _MEMORY_RETRIEVAL_KEYS, where=where)
    mode = raw.get("mode", base.mode)
    if mode not in _RETRIEVAL_MODES:
        raise SettingsError(f"{where}.mode: 只能是 {', '.join(sorted(_RETRIEVAL_MODES))}")
    embedding = base.embedding
    if "embedding" in raw:
        embedding = _parse_embedding(raw["embedding"], where=f"{where}.embedding", base=embedding)
    hybrid = base.hybrid
    if "hybrid" in raw:
        hybrid = _parse_hybrid(raw["hybrid"], where=f"{where}.hybrid", base=hybrid)
    top_k = _int(
        raw.get("top_k", base.top_k),
        where=f"{where}.top_k",
        minimum=1,
        maximum=200,
    )
    candidate_k = _int(
        raw.get("candidate_k", base.candidate_k),
        where=f"{where}.candidate_k",
        minimum=1,
        maximum=1_000,
    )
    if candidate_k < top_k:
        raise SettingsError(f"{where}.candidate_k: 不能小于 top_k")
    return MemoryRetrievalSettings(
        mode=cast("Literal['exact', 'keyword', 'fulltext', 'semantic', 'hybrid']", mode),
        top_k=top_k,
        candidate_k=candidate_k,
        rerank_enabled=_bool(
            raw.get("rerank_enabled", base.rerank_enabled),
            where=f"{where}.rerank_enabled",
        ),
        rerank_candidates=_int(
            raw.get("rerank_candidates", base.rerank_candidates),
            where=f"{where}.rerank_candidates",
            minimum=1,
            maximum=1_000,
        ),
        context_token_budget=_int(
            raw.get("context_token_budget", base.context_token_budget),
            where=f"{where}.context_token_budget",
            minimum=1,
            maximum=1_000_000,
        ),
        embedding=embedding,
        hybrid=hybrid,
    )


def _parse_decay(value: JsonValue, *, where: str, base: MemoryDecaySettings) -> MemoryDecaySettings:
    raw = _object(value, where=where)
    _unknown(raw, _MEMORY_DECAY_KEYS, where=where)
    categories = base.category_half_life_days
    if "category_half_life_days" in raw:
        mapping = _object(raw["category_half_life_days"], where=f"{where}.category_half_life_days")
        from braid_coding_agent.memory.model import MEMORY_KINDS

        parsed: list[tuple[str, float]] = []
        for kind, days in mapping.items():
            if kind not in MEMORY_KINDS:
                raise SettingsError(f"{where}.category_half_life_days: 未知的记忆类别 {kind!r}")
            parsed.append(
                (
                    kind,
                    _float(
                        days,
                        where=f"{where}.category_half_life_days.{kind}",
                        minimum=0.001,
                        maximum=100_000.0,
                    ),
                )
            )
        categories = tuple(parsed)
    return MemoryDecaySettings(
        enabled=_bool(raw.get("enabled", base.enabled), where=f"{where}.enabled"),
        half_life_days=_float(
            raw.get("half_life_days", base.half_life_days),
            where=f"{where}.half_life_days",
            minimum=0.001,
            maximum=100_000.0,
        ),
        category_half_life_days=categories,
        floor=_float(
            raw.get("floor", base.floor),
            where=f"{where}.floor",
            minimum=0.0,
            maximum=1.0,
        ),
        access_boost=_float(
            raw.get("access_boost", base.access_boost),
            where=f"{where}.access_boost",
            minimum=0.0,
            maximum=1.0,
        ),
        max_access_count=_int(
            raw.get("max_access_count", base.max_access_count),
            where=f"{where}.max_access_count",
            minimum=1,
            maximum=1_000_000,
        ),
    )


def _parse_lifecycle(
    value: JsonValue, *, where: str, base: MemoryLifecycleSettings
) -> MemoryLifecycleSettings:
    raw = _object(value, where=where)
    _unknown(raw, _MEMORY_LIFECYCLE_KEYS, where=where)
    valid_days = raw.get("default_valid_days", base.default_valid_days)
    if valid_days is not None:
        valid_days = _int(
            valid_days,
            where=f"{where}.default_valid_days",
            minimum=1,
            maximum=100_000,
        )
    return MemoryLifecycleSettings(
        default_valid_days=valid_days,
        archive_after_days=_int(
            raw.get("archive_after_days", base.archive_after_days),
            where=f"{where}.archive_after_days",
            minimum=1,
            maximum=100_000,
        ),
        archive_importance_threshold=_float(
            raw.get("archive_importance_threshold", base.archive_importance_threshold),
            where=f"{where}.archive_importance_threshold",
            minimum=0.0,
            maximum=1.0,
        ),
    )


def parse_memory_settings(
    value: JsonValue | None, *, where: str, base: MemorySettings | None = None
) -> MemorySettings:
    """解析 ``memory`` 节，缺省字段沿用 ``base`` 里的值。"""
    if value is None:
        return base if base is not None else MemorySettings()
    raw = _object(value, where=where)
    _unknown(raw, _MEMORY_KEYS, where=where)
    current = base if base is not None else MemorySettings()
    retrieval = current.retrieval
    if "retrieval" in raw:
        retrieval = _parse_retrieval(raw["retrieval"], where=f"{where}.retrieval", base=retrieval)
    decay = current.decay
    if "decay" in raw:
        decay = _parse_decay(raw["decay"], where=f"{where}.decay", base=decay)
    lifecycle = current.lifecycle
    if "lifecycle" in raw:
        lifecycle = _parse_lifecycle(raw["lifecycle"], where=f"{where}.lifecycle", base=lifecycle)
    return MemorySettings(
        enabled=_bool(raw.get("enabled", current.enabled), where=f"{where}.enabled"),
        max_injected_chars=_int(
            raw.get("max_injected_chars", current.max_injected_chars),
            where=f"{where}.max_injected_chars",
            minimum=0,
            maximum=1_000_000,
        ),
        baseline_limit=_int(
            raw.get("baseline_limit", current.baseline_limit),
            where=f"{where}.baseline_limit",
            minimum=0,
            maximum=200,
        ),
        retrieval_limit=_int(
            raw.get("retrieval_limit", current.retrieval_limit),
            where=f"{where}.retrieval_limit",
            minimum=0,
            maximum=200,
        ),
        baseline_importance=_float(
            raw.get("baseline_importance", current.baseline_importance),
            where=f"{where}.baseline_importance",
            minimum=0.0,
            maximum=1.0,
        ),
        retrieval=retrieval,
        decay=decay,
        lifecycle=lifecycle,
    )


def parse_mcp_settings(
    value: JsonValue | None, *, where: str, base: McpSettings | None = None
) -> McpSettings:
    """解析 ``mcp`` 节，缺省字段沿用 ``base`` 里的值。"""
    if value is None:
        return base if base is not None else McpSettings()
    if not isinstance(value, dict):
        raise SettingsError(f"{where}: 必须是 JSON 对象")
    current = base if base is not None else McpSettings()
    unknown = sorted(set(value) - _MCP_KEYS)
    if unknown:
        raise SettingsError(
            f"{where}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_MCP_KEYS))}）"
        )
    loading = value.get("loading", current.loading)
    if loading not in ("lazy", "eager"):
        raise SettingsError(f'{where}.loading: 只能是 "lazy" 或 "eager"')
    budget = value.get("tool_token_budget", current.tool_token_budget)
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
        raise SettingsError(f"{where}.tool_token_budget: 必须是非负整数")
    connect_timeout = value.get("connect_timeout_s", current.connect_timeout_s)
    if (
        isinstance(connect_timeout, bool)
        or not isinstance(connect_timeout, int | float)
        or connect_timeout <= 0
    ):
        raise SettingsError(f"{where}.connect_timeout_s: 必须是正数（秒）")
    call_timeout = value.get("call_timeout_s", current.call_timeout_s)
    if (
        isinstance(call_timeout, bool)
        or not isinstance(call_timeout, int | float)
        or call_timeout <= 0
    ):
        raise SettingsError(f"{where}.call_timeout_s: 必须是正数（秒）")
    cache = value.get("cache", current.cache)
    if not isinstance(cache, bool):
        raise SettingsError(f"{where}.cache: 必须是 true 或 false")
    return McpSettings(
        loading=loading,
        tool_token_budget=budget,
        connect_timeout_s=float(connect_timeout),
        call_timeout_s=float(call_timeout),
        cache=cache,
    )


__all__ = [
    "SETTINGS_FILE_NAME",
    "McpSettings",
    "MemoryDecaySettings",
    "MemoryEmbeddingSettings",
    "MemoryHybridSettings",
    "MemoryLifecycleSettings",
    "MemoryRetrievalSettings",
    "MemorySettings",
    "SettingsError",
    "parse_mcp_settings",
    "parse_memory_settings",
]
