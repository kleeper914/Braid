"""用户级 ``~/.braid/settings.json``：最小的自定义供应商入口。

与 ``config.toml`` 的分工：config.toml 是完整的模型目录，字段多、校验严；settings.json
只回答"连哪里、用什么 Key、跑哪个模型"。它放在全局配置根 ``~/.braid`` 下，与全局
``AGENTS.md`` / ``skills/`` 同级——凭证只出现在用户主目录，不提供会被提交进仓库的项目级
同名文件。

支持两种写法，二选一：

```json
{"base_url": "https://gw.example/v1", "apikey": "sk-...", "model": "flash-1"}
```

```json
{"providers": {"gw": {"base_url": "https://gw.example/v1", "apikey": "sk-...",
                      "api": "openai-responses", "models": ["flash-1"]}},
 "default_model": "gw/flash-1"}
```

本模块只做 JSON 解析、形状校验与归一化；把字段并进模型目录的动作在 ``config.py``，
那里复用 TOML 的同一套草稿与合并逻辑。抛 :class:`SettingsError`（``ValueError`` 子类），
由调用方包成 :class:`~braid_coding_agent.config.ConfigError` 并带上文件路径。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from braid_ai.types import CACHE_ANCHORS, CacheAnchor, JsonValue

#: 文件名。位置是 ``agent_dir / SETTINGS_FILE_NAME``（默认 ``~/.braid/settings.json``）。
SETTINGS_FILE_NAME = "settings.json"
#: 扁平写法使用的 provider id。
CUSTOM_PROVIDER_ID = "custom"
#: 自定义端点没有给出窗口/输出上限时的保守值：宁可早压缩，也不按 1M 窗口算账。
DEFAULT_CONTEXT_WINDOW = 128_000
DEFAULT_MAX_TOKENS = 16_384

#: 三种协议。``anthropic-messages`` 打 ``/v1/messages``，缓存断点与思考预算的字段都不一样。
SUPPORTED_APIS = ("openai-completions", "openai-responses", "anthropic-messages")
MAX_TOKENS_FIELDS = ("max_tokens", "max_completion_tokens")
_MCP_KEYS = frozenset(
    {"loading", "tool_token_budget", "connect_timeout_s", "call_timeout_s", "cache"}
)

_TOP_LEVEL_KEYS = frozenset(
    {
        "$schema",
        "base_url",
        "apikey",
        "env_key",
        "api",
        "model",
        "models",
        "context_window",
        "max_tokens",
        "max_tokens_field",
        "cache_breakpoints",
        "providers",
        "default_model",
        "default_thinking",
        "mcp",
    }
)
_PROVIDER_KEYS = frozenset(
    {
        "base_url",
        "apikey",
        "env_key",
        "api",
        "models",
        "context_window",
        "max_tokens",
        "max_tokens_field",
        "cache_breakpoints",
    }
)
_FLAT_KEYS = _PROVIDER_KEYS - {"models"} | {"model"}


class SettingsError(ValueError):
    """settings.json 不能读懂。消息带字段路径，不带密钥值。"""


@dataclass(slots=True, frozen=True)
class SettingsProvider:
    """一个从 settings.json 归一化出来的供应商。"""

    id: str
    base_url: str
    api_key: str | None
    env_key: str | None
    api: str
    max_tokens_field: str
    context_window: int
    max_tokens: int
    models: tuple[str, ...]
    #: 没写时为 ``None``，表示"用配置层的默认断点"；空数组表示明确不要断点。
    cache_breakpoints: tuple[CacheAnchor, ...] | None = None


@dataclass(slots=True, frozen=True)
class SettingsFile:
    """一份 settings.json 的内容。"""

    path: Path
    providers: tuple[SettingsProvider, ...]
    default_model: str | None = None
    default_thinking: str | None = None
    mcp: McpSettings = field(default_factory=lambda: McpSettings())


@dataclass(slots=True, frozen=True)
class McpSettings:
    """``settings.json`` 的 ``mcp`` 节：全局加载方式与预算。

    服务器定义放在 ``mcp.json``；这里只放"所有服务器共用"的默认值，避免同一份
    配置在两个人手里表现出不同的工具可见性。
    """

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


def settings_path(agent_dir: Path) -> Path:
    """``~/.braid`` → ``~/.braid/settings.json``。"""
    return agent_dir / SETTINGS_FILE_NAME


def read_settings(agent_dir: Path) -> SettingsFile | None:
    """读取并校验 settings.json；文件不存在返回 ``None``（正常情况）。"""
    path = settings_path(agent_dir)
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise SettingsError(f"{path}: 无法读取 settings.json：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise SettingsError(f"{path}: settings.json 不是 UTF-8：{exc}") from exc
    try:
        parsed: JsonValue = json.loads(raw)
    except ValueError as exc:
        raise SettingsError(f"{path}: 不是合法的 JSON：{exc}") from exc
    if not isinstance(parsed, dict):
        raise SettingsError(f"{path}: 顶层必须是 JSON 对象")

    unknown = sorted(set(parsed) - _TOP_LEVEL_KEYS)
    if unknown:
        raise SettingsError(
            f"{path}: 未知的 settings.json 字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_TOP_LEVEL_KEYS))}）"
        )

    has_flat = bool(_FLAT_KEYS & set(parsed)) or "model" in parsed
    if has_flat and "providers" in parsed:
        raise SettingsError(f"{path}: 扁平写法与 providers 二选一，不能同时出现")

    if has_flat:
        provider = _parse_provider(dict(parsed), f"{path}: settings", CUSTOM_PROVIDER_ID, flat=True)
        providers = (provider,)
    elif "providers" in parsed:
        raw_providers = parsed["providers"]
        if not isinstance(raw_providers, dict) or not raw_providers:
            raise SettingsError(f"{path}: providers 必须是非空的 JSON 对象")
        parsed_providers: list[SettingsProvider] = []
        for provider_id, raw_entry in raw_providers.items():
            if not isinstance(raw_entry, dict):
                raise SettingsError(f"{path}: providers.{provider_id} 必须是 JSON 对象")
            parsed_providers.append(
                _parse_provider(raw_entry, f"{path}: providers.{provider_id}", provider_id)
            )
        providers = tuple(parsed_providers)
    else:
        providers = ()

    default_model = None
    if "default_model" in parsed:
        default_model = _text(parsed["default_model"], f"{path}: default_model")
        if "/" not in default_model:
            raise SettingsError(f"{path}: default_model 要写成 provider/id，收到 {default_model!r}")
    default_thinking = None
    if "default_thinking" in parsed:
        default_thinking = _text(parsed["default_thinking"], f"{path}: default_thinking")
    mcp = _parse_mcp_settings(parsed.get("mcp"), where=f"{path}: mcp")
    return SettingsFile(
        path=path,
        providers=providers,
        default_model=default_model,
        default_thinking=default_thinking,
        mcp=mcp,
    )


def _parse_mcp_settings(value: JsonValue | None, *, where: str) -> McpSettings:
    if value is None:
        return McpSettings()
    if not isinstance(value, dict):
        raise SettingsError(f"{where}: 必须是 JSON 对象")
    unknown = sorted(set(value) - _MCP_KEYS)
    if unknown:
        raise SettingsError(
            f"{where}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_MCP_KEYS))}）"
        )
    loading = value.get("loading", "lazy")
    if loading not in ("lazy", "eager"):
        raise SettingsError(f'{where}.loading: 只能是 "lazy" 或 "eager"')
    budget = value.get("tool_token_budget", 4_000)
    if isinstance(budget, bool) or not isinstance(budget, int) or budget < 0:
        raise SettingsError(f"{where}.tool_token_budget: 必须是非负整数")
    connect_timeout = value.get("connect_timeout_s", 15.0)
    if (
        isinstance(connect_timeout, bool)
        or not isinstance(connect_timeout, int | float)
        or connect_timeout <= 0
    ):
        raise SettingsError(f"{where}.connect_timeout_s: 必须是正数（秒）")
    call_timeout = value.get("call_timeout_s", 60.0)
    if (
        isinstance(call_timeout, bool)
        or not isinstance(call_timeout, int | float)
        or call_timeout <= 0
    ):
        raise SettingsError(f"{where}.call_timeout_s: 必须是正数（秒）")
    cache = value.get("cache", True)
    if not isinstance(cache, bool):
        raise SettingsError(f"{where}.cache: 必须是 true 或 false")
    return McpSettings(
        loading=loading,
        tool_token_budget=budget,
        connect_timeout_s=float(connect_timeout),
        call_timeout_s=float(call_timeout),
        cache=cache,
    )


def _parse_provider(
    raw: dict[str, JsonValue], where: str, provider_id: str, *, flat: bool = False
) -> SettingsProvider:
    if not provider_id or provider_id == "faux":
        raise SettingsError(f"{where}: provider 名不能为空，也不能是 faux")
    unknown = sorted(set(raw) - (_FLAT_KEYS if flat else _PROVIDER_KEYS))
    if flat:
        unknown = sorted(set(unknown) - {"$schema", "default_model", "default_thinking", "mcp"})
    if unknown:
        raise SettingsError(
            f"{where}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_PROVIDER_KEYS))}）"
        )

    base_url = _text(raw.get("base_url"), f"{where}.base_url", required=True)
    api_key = None
    if "apikey" in raw:
        api_key = _text(raw["apikey"], f"{where}.apikey")
    env_key = None
    if "env_key" in raw:
        env_key = _text(raw["env_key"], f"{where}.env_key")
    if not api_key and not env_key:
        raise SettingsError(f"{where}: 至少要给 apikey 或 env_key 中的一个（远端端点不要留空）")

    api = "openai-completions"
    if "api" in raw:
        api = _text(raw["api"], f"{where}.api")
        if api not in SUPPORTED_APIS:
            raise SettingsError(f"{where}.api: 只支持 {', '.join(SUPPORTED_APIS)}，收到 {api!r}")
    max_tokens_field = "max_tokens"
    if "max_tokens_field" in raw:
        max_tokens_field = _text(raw["max_tokens_field"], f"{where}.max_tokens_field")
        if max_tokens_field not in MAX_TOKENS_FIELDS:
            raise SettingsError(f"{where}.max_tokens_field: 只能是 {', '.join(MAX_TOKENS_FIELDS)}")
    context_window = DEFAULT_CONTEXT_WINDOW
    if "context_window" in raw:
        context_window = _positive_int(raw["context_window"], f"{where}.context_window")
    max_tokens = DEFAULT_MAX_TOKENS
    if "max_tokens" in raw:
        max_tokens = _positive_int(raw["max_tokens"], f"{where}.max_tokens")
    cache_breakpoints = None
    if "cache_breakpoints" in raw:
        cache_breakpoints = _cache_breakpoints(
            raw["cache_breakpoints"], f"{where}.cache_breakpoints"
        )

    if flat:
        if "model" in raw and "models" in raw:
            raise SettingsError(f"{where}: model 与 models 二选一，不能同时出现")
        if "model" in raw:
            model_ids = (_text(raw["model"], f"{where}.model"),)
        else:
            model_ids = _model_list(raw.get("models"), f"{where}.models")
    else:
        model_ids = _model_list(raw.get("models"), f"{where}.models")

    return SettingsProvider(
        id=provider_id,
        base_url=base_url,
        api_key=api_key,
        env_key=env_key,
        api=api,
        max_tokens_field=max_tokens_field,
        context_window=context_window,
        max_tokens=max_tokens,
        models=model_ids,
        cache_breakpoints=cache_breakpoints,
    )


def _cache_breakpoints(value: JsonValue, where: str) -> tuple[CacheAnchor, ...]:
    """断点清单。空数组是"这次不要断点"，与"没写这一项"是两种意思。"""
    if not isinstance(value, list):
        raise SettingsError(f'{where}: 必须是数组，例如 ["tools", "system"]')
    anchors: list[CacheAnchor] = []
    for item in value:
        if not isinstance(item, str) or item not in CACHE_ANCHORS:
            raise SettingsError(f"{where}: 只支持 {'、'.join(CACHE_ANCHORS)}，收到 {item!r}")
        anchor: CacheAnchor = item
        if anchor in anchors:
            raise SettingsError(f"{where}: {anchor} 重复了")
        anchors.append(anchor)
    return tuple(anchors)


def _model_list(value: JsonValue | None, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise SettingsError(f"{where}: 必填，且要是非空的模型名数组")
    return tuple(_text(item, f"{where}[{index}]") for index, item in enumerate(value))


def _text(value: JsonValue | None, where: str, *, required: bool = False) -> str:
    if not isinstance(value, str) or not value.strip():
        if required:
            raise SettingsError(f"{where}: 必填（非空字符串）")
        raise SettingsError(f"{where}: 必须是非空字符串")
    return value.strip()


def _positive_int(value: JsonValue, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise SettingsError(f"{where}: 必须是正整数，收到 {value!r}")
    return value


__all__ = [
    "CUSTOM_PROVIDER_ID",
    "DEFAULT_CONTEXT_WINDOW",
    "DEFAULT_MAX_TOKENS",
    "SETTINGS_FILE_NAME",
    "SUPPORTED_APIS",
    "McpSettings",
    "SettingsError",
    "SettingsFile",
    "SettingsProvider",
    "read_settings",
    "settings_path",
]
