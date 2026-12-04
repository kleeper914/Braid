"""从供应商端点拉取模型清单并缓存。

协议形状沿用 OpenAI 兼容端点的 ``GET {base_url}/models``：

```json
{"data": [{"id": "deepseek-flash", "name": "DeepSeek-V4.1-Flash",
           "context_window": 1048576, "max_output_tokens": 393216,
           "input_modalities": ["text", "image"],
           "effort": {"supported_levels": ["low", "high", "max"]}}]}
```

``id`` 是唯一必填字段。上下文长度、输出上限、输入模态、思考档位都是**可选**的：
DeepSeek 全都给，OpenAI 只给 id 与 ``created``。缺什么就按下面的顺序补：

1. 端点自己声明的值；
2. provider 配置里的 ``discover_context_window`` / ``discover_max_tokens``；
3. 都没有 → 这条模型跳过，摘要里写明原因。

第三档是刻意的：一个猜出来的上下文长度会让压缩阈值算错、输出预算算错，而"这条模型没被
采纳"只是少了一个选项。用一套固定默认值去补齐，在有图形界面引导时还成立，对着一条
``text-embedding-3-small`` 就是灾难。

## 缓存

拉到的清单写进 ``<agent dir>/models-cache.json``，下次启动直接读缓存，不联网。缓存是
派生数据：读不出来、版本不对、字段坏了都当作"没有缓存"，下一次 ``--refresh-models``
会覆盖它。启动路径上不能因为一份缓存挂掉。

## 合并顺序

目录里写着的模型永远优先。同一个 ``provider/id`` 已经存在时，端点那份被丢掉——用户显式
写下的数值是他对端点的判断，不该被一次刷新改回去。新 id 追加在该 provider 名下的末尾，
并登记进 :attr:`~braid_coding_agent.config.AgentConfig.discovered`，``/models`` 据此标出
"这条是刷出来的"。
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

from braid_ai import Model, ModelCost
from braid_ai.models import EXTENDED_THINKING_LEVELS
from braid_ai.types import JsonValue, ModelInput, ModelThinkingLevel
from braid_coding_agent.config import MODEL_API, AgentConfig, ProviderEntry, known_thinking_profile
from braid_coding_agent.credentials import Credentials

#: 缓存文件（相对 agent dir）。
CACHE_FILE_NAME = "models-cache.json"
#: 缓存格式版本。读不懂的版本按"没有缓存"处理。
CACHE_VERSION = 1
#: ``GET /models`` 的超时。这是元数据请求，不需要流式那套宽超时。
REQUEST_TIMEOUT_SECONDS = 10.0
#: 错误响应体写进摘要前的截断长度。
_MAX_ERROR_BODY_CHARS = 200

_INPUT_MODALITY_BY_NAME: Mapping[str, ModelInput] = {"text": "text", "image": "image"}
_THINKING_LEVEL_BY_NAME: Mapping[str, ModelThinkingLevel] = {
    level: level for level in EXTENDED_THINKING_LEVELS
}


@dataclass(slots=True, frozen=True)
class ProviderRefresh:
    """一家端点的刷新结果。"""

    provider_id: str
    #: 这次真正被采纳的模型（已经排除目录里已有的 id）。
    added: tuple[Model, ...] = ()
    #: 跳过或失败的说明，逐条一行，给人看。
    notes: tuple[str, ...] = ()
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


@dataclass(slots=True, frozen=True)
class RefreshReport:
    """一次 ``--refresh-models`` 的汇总。"""

    providers: tuple[ProviderRefresh, ...]
    cache_path: str

    @property
    def added_count(self) -> int:
        return sum(len(item.added) for item in self.providers)

    def lines(self) -> list[str]:
        """给 stderr 的几行摘要。顺序与 provider 顺序一致。"""
        lines = [f"模型目录已刷新：新增 {self.added_count} 个模型（缓存 {self.cache_path}）"]
        for item in self.providers:
            if item.error is not None:
                lines.append(f"  {item.provider_id}：失败 {item.error}")
                continue
            added = "、".join(model.id for model in item.added)
            suffix = f"（{added}）" if added else ""
            lines.append(f"  {item.provider_id}：新增 {len(item.added)} 个{suffix}")
            lines.extend(f"    {note}" for note in item.notes)
        return lines


# ------------------------------------------------------------------- 缓存


def merge_cached(config: AgentConfig, *, agent_dir: Path) -> AgentConfig:
    """把缓存里刷出来的模型并进目录。缓存不存在或读不懂时原样返回。"""
    cached = _read_cache(agent_dir / CACHE_FILE_NAME)
    if not cached:
        return config
    return _merge(config, cached)


def _read_cache(path: Path) -> dict[str, tuple[Model, ...]]:
    if not path.is_file():
        return {}
    try:
        payload: JsonValue = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != CACHE_VERSION:
        return {}
    raw_providers = payload.get("providers")
    if not isinstance(raw_providers, dict):
        return {}
    cached: dict[str, tuple[Model, ...]] = {}
    for provider_id, raw in raw_providers.items():
        models = _read_cached_models(provider_id, raw)
        if models:
            cached[provider_id] = tuple(models)
    return cached


def _read_cached_models(provider_id: str, raw: JsonValue) -> list[Model]:
    """读一家 provider 的缓存条目。坏掉的单条跳过，不影响其余。"""
    if not isinstance(raw, dict):
        return []
    raw_models = raw.get("models")
    if not isinstance(raw_models, list):
        return []
    models: list[Model] = []
    for item in raw_models:
        model = _read_cached_model(provider_id, item)
        if model is not None:
            models.append(model)
    return models


def _read_cached_model(provider_id: str, raw: JsonValue) -> Model | None:
    if not isinstance(raw, dict):
        return None
    model_id = _text(raw.get("id"))
    context_window = _int(raw.get("context_window"))
    max_tokens = _int(raw.get("max_tokens"))
    if model_id is None or context_window is None or max_tokens is None:
        return None
    levels = _levels(raw.get("thinking_levels"))
    reasoning = raw.get("reasoning") is True
    profile = None if raw.get("reasoning") is False else known_thinking_profile(model_id)
    if profile is not None:
        levels = _merge_profile_off(levels, profile[0]) if levels else profile[0]
        reasoning = True
    raw_default = raw.get("default_effort")
    default_effort = (
        _THINKING_LEVEL_BY_NAME.get(raw_default) if isinstance(raw_default, str) else None
    )
    if default_effort is None and profile is not None:
        default_effort = profile[1]
    return Model(
        id=model_id,
        name=_text(raw.get("name")) or model_id,
        api=MODEL_API,
        provider=provider_id,
        base_url="",
        reasoning=reasoning,
        input=_modalities(raw.get("input")) or ["text"],
        cost=ModelCost(),
        context_window=context_window,
        max_tokens=max_tokens,
        thinking_levels=levels,
        default_effort=default_effort if default_effort in levels else None,
    )


def _write_cache(path: Path, models: Mapping[str, Sequence[Model]], *, fetched_at: int) -> None:
    providers: dict[str, JsonValue] = {}
    for provider_id, entries in models.items():
        providers[provider_id] = {
            "models": [
                {
                    "id": model.id,
                    "name": model.name,
                    "context_window": model.context_window,
                    "max_tokens": model.max_tokens,
                    "input": list(model.input),
                    "reasoning": model.reasoning,
                    "thinking_levels": list(model.thinking_levels),
                    "default_effort": model.default_effort,
                }
                for model in entries
            ]
        }
    payload: JsonValue = {
        "version": CACHE_VERSION,
        "fetched_at": fetched_at,
        "providers": providers,
    }
    if not path.parent.is_dir():
        path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ----------------------------------------------------------------- 刷新


async def refresh_catalog(
    config: AgentConfig,
    *,
    agent_dir: Path,
    credentials: Credentials,
    client: httpx.AsyncClient | None = None,
) -> tuple[AgentConfig, RefreshReport]:
    """拉取每个 ``discover`` 端点的模型清单，写缓存并返回合并后的目录。

    只处理 ``discover = true`` 的 provider；凭证走 :class:`Credentials` 的同一条链
    （环境变量 → 系统钥匙串 → 配置静态值），取不到就跳过并写明原因。端点错误不影响
    其余 provider，也不中断进程——这是元数据，不是用户正在等的回答。
    """
    cache_path = agent_dir / CACHE_FILE_NAME
    cached = _read_cache(cache_path)
    fetched_at = int(time.time())
    results: list[ProviderRefresh] = []
    updates: dict[str, tuple[Model, ...]] = dict(cached)

    async with _client_scope(client) as http:
        for entry in config.providers:
            if not entry.discover:
                continue
            result, models = await _refresh_provider(http, entry, credentials=credentials)
            results.append(result)
            if models is not None:
                updates[entry.id] = tuple(models)

    _write_cache(cache_path, updates, fetched_at=fetched_at)
    merged = _merge(config, updates)
    return merged, RefreshReport(providers=tuple(results), cache_path=str(cache_path))


@contextlib.asynccontextmanager
async def _client_scope(client: httpx.AsyncClient | None) -> AsyncGenerator[httpx.AsyncClient]:
    """注入了客户端就用调用方的，没注入才自己建一个。"""
    if client is not None:
        yield client
        return
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as owned:
        yield owned


async def _refresh_provider(
    client: httpx.AsyncClient, entry: ProviderEntry, *, credentials: Credentials
) -> tuple[ProviderRefresh, list[Model] | None]:
    """拉一家端点。返回 ``(结果, 端点给的模型清单或 None)``。

    ``None`` 表示"这次没拿到可用清单"，缓存里原有的条目保持不动。
    """
    status = credentials.status(entry.id)
    if not status.available:
        return ProviderRefresh(entry.id, notes=(f"跳过：{status.detail}",)), None
    api_key = credentials.secret(entry.id)

    url = f"{entry.base_url.rstrip('/')}/models"
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        response = await client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        return ProviderRefresh(entry.id, error=f"{type(exc).__name__}: {exc}"), None
    if response.status_code >= 400:
        body = " ".join(response.text.split())[:_MAX_ERROR_BODY_CHARS]
        return ProviderRefresh(entry.id, error=f"HTTP {response.status_code}：{body}"), None
    try:
        payload: JsonValue = response.json()
    except ValueError as exc:
        return ProviderRefresh(entry.id, error=f"响应不是 JSON：{exc}"), None

    models, notes = parse_models_payload(payload, entry=entry)
    added = tuple(model for model in models if entry.find(model.id) is None)
    return ProviderRefresh(entry.id, added=added, notes=tuple(notes)), models


def parse_models_payload(
    payload: JsonValue, *, entry: ProviderEntry
) -> tuple[list[Model], list[str]]:
    """把 ``GET /models`` 的响应解析成模型条目与跳过说明。

    :param entry: 用来补齐端点没给的上下文长度与输出上限，也用来填 ``provider``。
    """
    if not isinstance(payload, dict):
        raise ValueError("响应必须是对象")
    raw_models = payload.get("data")
    if not isinstance(raw_models, list):
        raise ValueError("响应里没有 data 数组")

    models: list[Model] = []
    notes: list[str] = []
    for index, raw in enumerate(raw_models):
        if not isinstance(raw, dict):
            notes.append(f"跳过第 {index} 条：不是对象")
            continue
        model_id = _text(raw.get("id"))
        if model_id is None:
            notes.append(f"跳过第 {index} 条：没有 id")
            continue
        context_window = _int(raw.get("context_window")) or entry.discover_context_window
        max_tokens = (
            _int(raw.get("max_output_tokens"))
            or _int(raw.get("max_tokens"))
            or entry.discover_max_tokens
        )
        if context_window is None or max_tokens is None:
            notes.append(f"跳过 {model_id}：端点没有声明上下文长度或输出上限")
            continue
        models.append(_build_model(entry, raw, model_id, context_window, max_tokens))
    return models, notes


def _build_model(
    entry: ProviderEntry,
    raw: Mapping[str, JsonValue],
    model_id: str,
    context_window: int,
    max_tokens: int,
) -> Model:
    levels = _levels_from_effort(raw.get("effort"))
    profile = None if raw.get("reasoning") is False else known_thinking_profile(model_id)
    if profile is not None:
        levels = _merge_profile_off(levels, profile[0]) if levels else profile[0]
    return Model(
        id=model_id,
        name=_text(raw.get("name")) or model_id,
        api=MODEL_API,
        provider=entry.id,
        base_url="",
        # 端点声明了档位就说明它会思考；没有声明时先查已知模型 ID，
        # 仍然查不到才按"不思考"处理，宁可少发一个参数。
        reasoning=bool(levels) or raw.get("reasoning") is True,
        input=_modalities(raw.get("input_modalities")) or ["text"],
        cost=ModelCost(),
        context_window=context_window,
        max_tokens=max_tokens,
        thinking_levels=levels,
        default_effort=(
            profile[1] if profile is not None else _effort_default(raw.get("effort"), levels)
        ),
    )


def _merge(config: AgentConfig, cached: Mapping[str, Sequence[Model]]) -> AgentConfig:
    """目录优先，缓存里多出来的 id 追加到对应 provider 末尾。"""
    discovered: set[str] = set(config.discovered)
    providers: list[ProviderEntry] = []
    for entry in config.providers:
        extra = tuple(model for model in cached.get(entry.id, ()) if entry.find(model.id) is None)
        if not extra:
            providers.append(entry)
            continue
        providers.append(replace(entry, models=entry.models + extra))
        discovered.update(f"{entry.id}/{model.id}" for model in extra)
    return replace(config, providers=tuple(providers), discovered=frozenset(discovered))


# ------------------------------------------------------------------ 取值


def _text(value: JsonValue) -> str | None:
    return value if isinstance(value, str) and value else None


def _int(value: JsonValue) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _modalities(value: JsonValue) -> list[ModelInput]:
    if not isinstance(value, list):
        return []
    modalities: list[ModelInput] = []
    for item in value:
        modality = _INPUT_MODALITY_BY_NAME.get(item) if isinstance(item, str) else None
        if modality is not None and modality not in modalities:
            modalities.append(modality)
    return modalities


def _levels(value: JsonValue) -> tuple[ModelThinkingLevel, ...]:
    if not isinstance(value, list):
        return ()
    levels: list[ModelThinkingLevel] = []
    for item in value:
        level = _THINKING_LEVEL_BY_NAME.get(item) if isinstance(item, str) else None
        if level is not None and level not in levels:
            levels.append(level)
    return tuple(levels)


def _levels_from_effort(value: JsonValue) -> tuple[ModelThinkingLevel, ...]:
    """``effort.supported_levels`` → 本仓库的档位。

    端点写了什么就保留什么；能否关闭思考由本地档案补充，未知模型不凭空添加 ``off``。
    """
    if not isinstance(value, dict):
        return ()
    supported = _levels(value.get("supported_levels"))
    if not supported:
        return ()
    return supported


def _merge_profile_off(
    levels: Sequence[ModelThinkingLevel],
    profile_levels: Sequence[ModelThinkingLevel],
) -> tuple[ModelThinkingLevel, ...]:
    """端点档位优先；本地档案确认可关闭思考时补上 ``off``。"""
    if "off" in profile_levels and "off" not in levels:
        return ("off", *levels)
    return tuple(levels)


def _effort_default(
    value: JsonValue, levels: Sequence[ModelThinkingLevel]
) -> ModelThinkingLevel | None:
    """``effort.default`` → 模型默认档位；不在支持列表里就不采纳。"""
    if not isinstance(value, dict):
        return None
    raw = value.get("default")
    level = _THINKING_LEVEL_BY_NAME.get(raw) if isinstance(raw, str) else None
    if level is None or level not in levels:
        return None
    return level


__all__ = [
    "CACHE_FILE_NAME",
    "CACHE_VERSION",
    "REQUEST_TIMEOUT_SECONDS",
    "ProviderRefresh",
    "RefreshReport",
    "merge_cached",
    "parse_models_payload",
    "refresh_catalog",
]
