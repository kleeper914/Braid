"""模型目录配置：内置目录、两份 TOML 与合并规则（S26）。

对应上游 ``pi/packages/coding-agent/src/core/model-config.ts``（读 ``models.json`` 的
校验与冻结）、``core/provider-composer.ts``（配置条目 → Provider）、
``core/model-registry.ts``（目录查询）。上游的目录文件是 ``~/.pi/agent/models.json``，
形状是 ``{"providers": {<id>: {...}}}``；这里用标准库 ``tomllib`` 读 TOML，位置是
``~/.pi/agent/config.toml`` 与 ``<cwd>/.pi/config.toml``。

```toml
[defaults]
model = "deepseek/deepseek-flash"
thinking = "high"

[retry]
enabled = true
max_retries = 3
base_delay_ms = 2000
max_agent_delay_ms = 60000

[providers.deepseek]
base_url = "https://api.deepseek.com/v1"
env_key = "DEEPSEEK_API_KEY"
max_tokens_field = "max_tokens"
discover = true

[[providers.deepseek.models]]
id = "deepseek-flash"
name = "DeepSeek V4.1 Flash"
context_window = 1048576
max_tokens = 393216
input = ["text", "image"]
reasoning = true
thinking_levels = ["off", "low", "high", "max"]
cost = { input = 0.15, output = 0.6, cache_read = 0.003 }
```

## 为什么不做"缺字段就用默认值"

``context_window`` 与 ``max_tokens`` 是必填项。上游给它们默认 128000 / 16384
（``model-config.ts:59-64``），那是因为它的界面会引导用户填；本仓库的这个文件是手写的，
默认值只会让一个 8K 输出的模型悄悄按 16K 发请求，或在压缩阈值上按 128K 算账。
这两件事一个花用户的钱，一个毁用户的上下文，宁可让进程在读配置时停下。

``name`` 缺省取 ``id``，``input`` 缺省 ``["text"]``，``reasoning`` 缺省假，
``cost`` 各项缺省 0，这些要么只影响显示，要么是"更保守"的方向。

## ``thinking_levels``：模型真实接受的档位

``reasoning = true`` 只说"这个模型会思考"，没说是哪几档。DeepSeek 现在只收
``low``/``high``/``max``，OpenAI 的 gpt-6 家族收 ``low``…``max``；把 ``medium`` 发给
DeepSeek 会被端点以 400 拒绝。``thinking_levels`` 让目录把这件事写清楚，
``clamp_thinking_level`` 只在声明的档位里挑。不写时按旧规则：``off`` 加上
``minimal``…``high``。

## ``discover``：让端点自己报清单

``discover = true`` 的 provider 会被 ``--refresh-models`` 访问 ``GET {base_url}/models``，
把端点列出的模型补进目录（细节见 :mod:`pi_coding_agent.discovery`）。端点只回 id 清单时，
``discover_context_window`` / ``discover_max_tokens`` 给出补齐用的两个数；两样都没有的
模型会被跳过，而不是猜一个数字。目录里写着的条目永远优先。

## `[retry]`：产品的自动重试设置

上游由 ``SettingsManager`` 提供 ``settings.retry``（默认开启、3 次、2 秒起、封顶 60 秒），
会话层每次 ``agent_end`` 都回读它（``agent-session.ts:1198-1210``）。本仓库没有设置管理器，
``[retry]`` 与模型目录共用同一份 TOML：``~/.pi/agent/config.toml`` 与 ``<cwd>/.pi/config.toml``
按字段覆盖，命令行 ``--no-retry`` / ``--max-retries`` 再压过配置文件。库层的
``AgentSession`` 仍保持 ``retry_policy=None``（不重试），只有产品装配把设置变成
:class:`~pi_ai.retry.RetryPolicy` 传进去。

``max_retries`` 与 ``base_delay_ms`` 允许 0（分别等于"一次都不重试"与"不退避"），
``max_agent_delay_ms`` 必须为正：它是指数退避的封顶值，0 会把所有等待抹掉。

## 合并规则

``~/.pi/agent/config.toml`` 先读，``<cwd>/.pi/config.toml`` 后读，后者按字段覆盖前者：

- provider 的 ``base_url`` / ``env_key`` / ``max_tokens_field``：后读的文件给了就替换；
- 模型按 ``id`` 对齐：同一个 ``id`` 只改它写出来的字段，新 ``id`` 追加到末尾；
- ``[defaults]`` 与 ``[retry]`` 逐字段覆盖。

按字段覆盖，不做整条替换（PARITY P-106）：模型条目有七个字段，
整条替换意味着"只想把 max_tokens 改小"要把它不记得的五个字段一并抄对。

## ``faux`` 是保留名

``faux`` 由 CLI 按 ``--script`` 现场注册，配置文件里不允许声明同名 provider。
一个测试用的假 Provider 被配置文件顶掉，症状是"脚本怎么不生效"，排查成本远超
"这个名字不能用"。

## 读取失败一律报错

文件不存在是正常情况；文件存在但读不出来、不是 TOML、字段类型不对、未知字段、
默认模型不在目录里，都在 :func:`load_model_catalog` 里抛 :class:`ConfigError`，
消息带文件路径与字段路径。模型目录是一份声明，写错一半就按写错的跑，比起不来更难查。
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pi_ai import Model, ModelCost, Models, OpenAICompatConfig, OpenAICompatProvider
from pi_ai.models import EXTENDED_THINKING_LEVELS
from pi_ai.types import JsonValue, ModelInput, ModelThinkingLevel
from pi_ai.utils.clock import Clock

#: 全局配置文件（相对 ``~/.pi/agent``）。
CONFIG_FILE_NAME = "config.toml"
#: 项目配置目录（相对工作目录）。
PROJECT_CONFIG_DIR = ".pi"
#: 本仓库只有 OpenAI 兼容适配器，目录里的模型因此都走这个 api。
MODEL_API = "openai-completions"
#: 内置目录的来源标签，出现在错误消息里。
BUILTIN_SOURCE = "内置目录"

type MaxTokensField = Literal["max_tokens", "max_completion_tokens"]

#: 最大输出 token 的请求字段名。OpenAI 的新推理模型只认后一个。
_MAX_TOKENS_FIELDS: tuple[MaxTokensField, ...] = ("max_tokens", "max_completion_tokens")
#: 模型可接受的输入模态。
_INPUT_MODALITIES: tuple[ModelInput, ...] = ("text", "image")
#: 单价的四个分项。
_COST_FIELDS = ("input", "output", "cache_read", "cache_write")

#: 字符串到字面量类型的查表。用 ``dict.get`` 查表，不用 ``in`` 加断言：
#: 返回值的类型直接就是目标字面量联合，不需要类型转换。
_INPUT_MODALITY_BY_NAME: Mapping[str, ModelInput] = {"text": "text", "image": "image"}
_MAX_TOKENS_FIELD_BY_NAME: Mapping[str, MaxTokensField] = {
    "max_tokens": "max_tokens",
    "max_completion_tokens": "max_completion_tokens",
}
_THINKING_LEVEL_BY_NAME: Mapping[str, ModelThinkingLevel] = {
    level: level for level in EXTENDED_THINKING_LEVELS
}

_PROVIDER_KEYS = frozenset(
    {
        "base_url",
        "env_key",
        "max_tokens_field",
        "models",
        "discover",
        "discover_context_window",
        "discover_max_tokens",
    }
)
_MODEL_KEYS = frozenset(
    {
        "id",
        "name",
        "context_window",
        "max_tokens",
        "input",
        "reasoning",
        "thinking_levels",
        "cost",
    }
)
_DEFAULT_KEYS = frozenset({"model", "thinking"})
_RETRY_KEYS = frozenset({"enabled", "max_retries", "base_delay_ms", "max_agent_delay_ms"})

#: 产品装配的重试默认值，逐项取自上游 ``SETTINGS_DEFAULTS.retry``。
DEFAULT_RETRY_ENABLED = True
DEFAULT_RETRY_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY_MS = 2_000
DEFAULT_RETRY_MAX_AGENT_DELAY_MS = 60_000


class ConfigError(Exception):
    """配置文件不可用。CLI 把它翻成 :class:`~pi_coding_agent.cli.CliError`。"""


# ------------------------------------------------------------------- 数据


@dataclass(slots=True, frozen=True)
class RetrySettings:
    """产品装配的自动重试设置。字段与 :class:`~pi_ai.retry.RetryPolicy` 一一对应。

    这里只描述"用户想要什么"，不含分类与退避逻辑；CLI 把它翻译成策略后交给会话层。
    """

    enabled: bool = DEFAULT_RETRY_ENABLED
    max_retries: int = DEFAULT_RETRY_MAX_RETRIES
    base_delay_ms: int = DEFAULT_RETRY_BASE_DELAY_MS
    max_agent_delay_ms: int = DEFAULT_RETRY_MAX_AGENT_DELAY_MS


@dataclass(slots=True, frozen=True)
class ProviderEntry:
    """一家端点的连接方式与它名下的模型。"""

    id: str
    base_url: str
    #: 凭证环境变量名。``None`` 表示免密端点（本地 vLLM、Ollama 之类）。
    env_key: str | None
    max_tokens_field: MaxTokensField
    models: tuple[Model, ...]
    #: 是否允许 ``--refresh-models`` 拉这个端点的 ``GET /models``。
    discover: bool = False
    #: 端点只回 id 清单时用这两个数补齐（端点自己给了元数据就不看它们）。
    discover_context_window: int | None = None
    discover_max_tokens: int | None = None

    def find(self, model_id: str) -> Model | None:
        for model in self.models:
            if model.id == model_id:
                return model
        return None


@dataclass(slots=True, frozen=True)
class ModelCatalog:
    """一次进程启动时读到的完整模型目录。"""

    providers: tuple[ProviderEntry, ...]
    default_model: str | None = None
    default_thinking: ModelThinkingLevel | None = None
    #: 真正读到的配置文件路径，按读取顺序。内置目录不计入。
    sources: tuple[str, ...] = ()
    #: 由端点刷新得来的 ``provider/id``，用来在 ``/models`` 里标出"这个模型不是手写的"。
    discovered: frozenset[str] = frozenset()
    #: 产品级自动重试设置。``merge_cached`` / ``refresh_catalog`` 用 ``replace`` 保留它。
    retry: RetrySettings = field(default_factory=RetrySettings)

    def provider_ids(self) -> list[str]:
        return [entry.id for entry in self.providers]

    def model_specs(self) -> list[str]:
        """``provider/id`` 清单，顺序即 ``/models`` 的显示顺序。"""
        return [f"{entry.id}/{model.id}" for entry in self.providers for model in entry.models]

    def find(self, provider_id: str, model_id: str) -> Model | None:
        for entry in self.providers:
            if entry.id == provider_id:
                return entry.find(model_id)
        return None

    def is_discovered(self, provider_id: str, model_id: str) -> bool:
        """这个模型是端点刷新带进来的，还是目录里写着的。"""
        return f"{provider_id}/{model_id}" in self.discovered


# ------------------------------------------------------------- 合并草稿


@dataclass(slots=True)
class _ModelDraft:
    """合并过程中的一个模型。``None`` 表示"这份文件没写这个字段"。

    ``source`` 记最后写它的那份文件，构建期的"必填项缺失"要指回人真正编辑过的地方。
    """

    id: str
    source: str
    name: str | None = None
    context_window: int | None = None
    max_tokens: int | None = None
    input: list[ModelInput] | None = None
    reasoning: bool | None = None
    thinking_levels: list[ModelThinkingLevel] | None = None
    cost: dict[str, float] = field(default_factory=dict[str, float])


@dataclass(slots=True)
class _ProviderDraft:
    """合并过程中的一家端点。必填项在构建期检查。"""

    source: str
    base_url: str | None = None
    env_key: str | None = None
    max_tokens_field: MaxTokensField = "max_tokens"
    discover: bool = False
    discover_context_window: int | None = None
    discover_max_tokens: int | None = None
    models: list[_ModelDraft] = field(default_factory=list[_ModelDraft])

    def find_model(self, model_id: str) -> _ModelDraft | None:
        for draft in self.models:
            if draft.id == model_id:
                return draft
        return None


@dataclass(slots=True)
class _Defaults:
    model: str | None = None
    thinking: ModelThinkingLevel | None = None


# ------------------------------------------------------------- 读取与合并


def load_model_catalog(*, agent_dir: Path, cwd: str) -> ModelCatalog:
    """读全局与项目配置，合并到内置目录上。

    :param agent_dir: 全局配置目录（通常是 ``~/.pi/agent``）。
    :param cwd: 工作目录，项目配置在它的 ``.pi/`` 下。
    :raises ConfigError: 文件读不出来、不是合法 TOML、字段非法或默认模型不存在。
    """
    providers = _builtin_providers()
    defaults = _Defaults()
    retry = RetrySettings()
    sources: list[str] = []
    for path in (
        agent_dir / CONFIG_FILE_NAME,
        Path(cwd) / PROJECT_CONFIG_DIR / CONFIG_FILE_NAME,
    ):
        document = _read_document(path)
        if document is None:
            continue
        _merge_document(document, path=path, providers=providers, defaults=defaults)
        retry = _merge_retry(document, path=path, retry=retry)
        sources.append(str(path))
    return _build_catalog(providers, defaults, sources, retry)


def _builtin_providers() -> dict[str, _ProviderDraft]:
    """内置目录。只放核对过官方文档的条目，数字后面注明出处。

    其余端点由配置文件添加（``docs/learning/030-configurable-model-catalog.md`` §2.2
    有新版 DeepSeek 与 Qwen 的完整写法）。内置条目可以被配置文件逐字段覆盖，
    所以"内置里没有"从来不构成限制。
    """
    return {
        # 数值来源：https://api-docs.deepseek.com/zh-cn/quick_start/pricing（2026-11-08 读取）。
        # 两个 id 是端点自己列的（``GET /v1/models``）；上下文 1M、最大输出 384K；
        # 思考档位 low/high/max（端点 metadata 的 ``effort.supported_levels``）。
        # 价格按每百万 token 的美元计，取自 models.dev 的 deepseek 条目。
        "deepseek": _ProviderDraft(
            source=BUILTIN_SOURCE,
            base_url="https://api.deepseek.com/v1",
            env_key="DEEPSEEK_API_KEY",
            max_tokens_field="max_tokens",
            # 这个端点会回上下文、输出上限、模态与档位，是发现能力最完整的一家。
            discover=True,
            models=[
                _ModelDraft(
                    id="deepseek-flash",
                    source=BUILTIN_SOURCE,
                    name="DeepSeek V4.1 Flash",
                    context_window=1_048_576,
                    max_tokens=393_216,
                    input=["text", "image"],
                    reasoning=True,
                    thinking_levels=["off", "low", "high", "max"],
                    cost={"input": 0.15, "output": 0.6, "cache_read": 0.003},
                ),
                _ModelDraft(
                    id="deepseek-v4-pro",
                    source=BUILTIN_SOURCE,
                    name="DeepSeek V4 Pro",
                    context_window=1_048_576,
                    max_tokens=393_216,
                    input=["text"],
                    reasoning=True,
                    thinking_levels=["off", "low", "high", "max"],
                    cost={"input": 0.66, "output": 1.98, "cache_read": 0.022},
                ),
            ],
        ),
        # 数值来源：models.dev 的 openai 条目（2026-11-08 读取），与
        # https://learn.chatgpt.com/api/docs/models 的模型页一致：上下文 1.05M、
        # 最大输出 128K、推理档位 low…max、输入含图片。``pdf`` 模态本仓库不建模，略过。
        #
        # ``max_tokens_field`` 用 ``max_completion_tokens``：这一代推理模型只认这个字段。
        # ``discover`` 保持关闭——这个端点的 ``/models`` 只回 id 清单，没有上下文与输出
        # 上限，靠它补进来的模型只能套用一组猜测出来的数字（见 docs/learning/031）。
        "openai": _ProviderDraft(
            source=BUILTIN_SOURCE,
            base_url="https://api.openai.com/v1",
            env_key="OPENAI_API_KEY",
            max_tokens_field="max_completion_tokens",
            models=[
                _ModelDraft(
                    id="gpt-6.1-sol",
                    source=BUILTIN_SOURCE,
                    name="GPT-6.1 Sol",
                    context_window=1_050_000,
                    max_tokens=128_000,
                    input=["text", "image"],
                    reasoning=True,
                    thinking_levels=["off", "low", "medium", "high", "xhigh", "max"],
                    cost={
                        "input": 2.0,
                        "output": 10.0,
                        "cache_read": 0.1,
                        "cache_write": 2.5,
                    },
                ),
                _ModelDraft(
                    id="gpt-6.1-terra",
                    source=BUILTIN_SOURCE,
                    name="GPT-6.1 Terra",
                    context_window=1_050_000,
                    max_tokens=128_000,
                    input=["text", "image"],
                    reasoning=True,
                    thinking_levels=["off", "low", "medium", "high", "xhigh", "max"],
                    cost={
                        "input": 1.0,
                        "output": 5.0,
                        "cache_read": 0.05,
                        "cache_write": 1.25,
                    },
                ),
                _ModelDraft(
                    id="gpt-6-astra",
                    source=BUILTIN_SOURCE,
                    name="GPT-6 Astra",
                    context_window=1_050_000,
                    max_tokens=128_000,
                    input=["text", "image"],
                    reasoning=True,
                    thinking_levels=["off", "low", "medium", "high", "xhigh", "max"],
                    cost={
                        "input": 10.0,
                        "output": 50.0,
                        "cache_read": 1.0,
                        "cache_write": 12.5,
                    },
                ),
                _ModelDraft(
                    id="gpt-6-sol",
                    source=BUILTIN_SOURCE,
                    name="GPT-6 Sol",
                    context_window=1_050_000,
                    max_tokens=128_000,
                    input=["text", "image"],
                    reasoning=True,
                    thinking_levels=["off", "low", "medium", "high", "xhigh", "max"],
                    cost={
                        "input": 2.0,
                        "output": 10.0,
                        "cache_read": 0.2,
                        "cache_write": 2.5,
                    },
                ),
                _ModelDraft(
                    id="gpt-6-luna",
                    source=BUILTIN_SOURCE,
                    name="GPT-6 Luna",
                    context_window=1_050_000,
                    max_tokens=128_000,
                    input=["text", "image"],
                    reasoning=True,
                    thinking_levels=["off", "low", "medium", "high", "xhigh", "max"],
                    cost={
                        "input": 0.1,
                        "output": 0.5,
                        "cache_read": 0.01,
                        "cache_write": 0.125,
                    },
                ),
            ],
        ),
    }


def _read_document(path: Path) -> dict[str, JsonValue] | None:
    """读一个 TOML 文件并规范成 JSON 形状的值树。文件不存在返回 ``None``。"""
    if not path.is_file():
        return None
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"{path}: 无法读取模型目录配置：{exc}") from exc
    try:
        # utf-8-sig：编辑器保存时可能带 BOM，tomllib 不认它。
        parsed: JsonValue = tomllib.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path}: 模型目录配置不是 UTF-8：{exc}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: 不是合法的 TOML：{exc}") from exc
    document = _normalize(parsed, where=str(path))
    if not isinstance(document, dict):
        raise ConfigError(f"{path}: 顶层必须是表")
    return document


def _normalize(value: JsonValue, *, where: str) -> JsonValue:
    """把值树收窄成纯 JSON 形状，顺手拒掉 TOML 独有的类型。

    tomllib 会给出 ``datetime`` / ``date`` / ``time``，它们在这份配置里没有任何含义，
    与其带到下游再判断，不如在这里报错。
    """
    if isinstance(value, dict):
        return {key: _normalize(item, where=f"{where}.{key}") for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize(item, where=f"{where}[{index}]") for index, item in enumerate(value)]
    if isinstance(value, str | bool | int | float) or value is None:
        return value
    raise ConfigError(f"{where}: 不支持 TOML 的日期时间类型")


def _merge_document(
    document: Mapping[str, JsonValue],
    *,
    path: Path,
    providers: dict[str, _ProviderDraft],
    defaults: _Defaults,
) -> None:
    unknown = sorted(set(document) - {"providers", "defaults", "retry"})
    if unknown:
        raise ConfigError(
            f"{path}: 未知的配置节 {', '.join(unknown)}（可用: providers, defaults, retry）"
        )

    raw_providers = document.get("providers", {})
    if not isinstance(raw_providers, dict):
        raise ConfigError(f"{path}: providers 必须是一个表")
    for provider_id, raw in raw_providers.items():
        _merge_provider(provider_id, raw, path=path, providers=providers)

    raw_defaults = document.get("defaults", {})
    if not isinstance(raw_defaults, dict):
        raise ConfigError(f"{path}: defaults 必须是一个表")
    _merge_defaults(raw_defaults, path=path, defaults=defaults)


def _merge_provider(
    provider_id: str, raw: JsonValue, *, path: Path, providers: dict[str, _ProviderDraft]
) -> None:
    where = f"{path}: providers.{provider_id}"
    if not provider_id:
        raise ConfigError(f"{path}: provider 名不能为空")
    if provider_id == "faux":
        raise ConfigError(
            f"{where}: faux 是测试专用 provider，由 --script 现场注册，不能在配置里声明"
        )
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: 必须是一个表")

    unknown = sorted(set(raw) - _PROVIDER_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_PROVIDER_KEYS))}）"
        )

    draft = providers.get(provider_id)
    if draft is None:
        draft = _ProviderDraft(source=str(path))
        providers[provider_id] = draft
    elif _PROVIDER_KEYS & set(raw):
        # 有字段被这份文件改写过，构建期的错误就该指到这里。
        draft.source = str(path)

    if "base_url" in raw:
        draft.base_url = _non_empty_text(raw["base_url"], where=f"{where}.base_url")
    if "env_key" in raw:
        draft.env_key = _non_empty_text(raw["env_key"], where=f"{where}.env_key")
    if "max_tokens_field" in raw:
        draft.max_tokens_field = _as_max_tokens_field(
            raw["max_tokens_field"], where=f"{where}.max_tokens_field"
        )
    if "discover" in raw:
        value = raw["discover"]
        if not isinstance(value, bool):
            raise ConfigError(f"{where}.discover: 必须是 true 或 false")
        draft.discover = value
    if "discover_context_window" in raw:
        draft.discover_context_window = _positive_int(
            raw["discover_context_window"], where=f"{where}.discover_context_window"
        )
    if "discover_max_tokens" in raw:
        draft.discover_max_tokens = _positive_int(
            raw["discover_max_tokens"], where=f"{where}.discover_max_tokens"
        )

    raw_models = raw.get("models")
    if raw_models is None:
        return
    if not isinstance(raw_models, list):
        raise ConfigError(f"{where}.models: 必须是模型表数组（[[providers.{provider_id}.models]]）")
    for index, raw_model in enumerate(raw_models):
        _merge_model(draft, raw_model, where=f"{where}.models[{index}]", source=path)


def _merge_model(draft: _ProviderDraft, raw: JsonValue, *, where: str, source: Path) -> None:
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: 必须是一个表")
    unknown = sorted(set(raw) - _MODEL_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_MODEL_KEYS))}）"
        )
    if "id" not in raw:
        raise ConfigError(f"{where}.id: 必填（发给端点的模型名）")
    model_id = _non_empty_text(raw["id"], where=f"{where}.id")

    model = draft.find_model(model_id)
    if model is None:
        model = _ModelDraft(id=model_id, source=str(source))
        draft.models.append(model)
    else:
        model.source = str(source)

    if "name" in raw:
        model.name = _non_empty_text(raw["name"], where=f"{where}.name")
    if "context_window" in raw:
        model.context_window = _positive_int(raw["context_window"], where=f"{where}.context_window")
    if "max_tokens" in raw:
        model.max_tokens = _positive_int(raw["max_tokens"], where=f"{where}.max_tokens")
    if "input" in raw:
        model.input = _as_modalities(raw["input"], where=f"{where}.input")
    if "reasoning" in raw:
        value = raw["reasoning"]
        if not isinstance(value, bool):
            raise ConfigError(f"{where}.reasoning: 必须是 true 或 false")
        model.reasoning = value
    if "thinking_levels" in raw:
        model.thinking_levels = _as_thinking_levels(
            raw["thinking_levels"], where=f"{where}.thinking_levels"
        )
    if "cost" in raw:
        model.cost.update(_as_cost(raw["cost"], where=f"{where}.cost"))


def _merge_defaults(raw: Mapping[str, JsonValue], *, path: Path, defaults: _Defaults) -> None:
    unknown = sorted(set(raw) - _DEFAULT_KEYS)
    if unknown:
        raise ConfigError(
            f"{path}: defaults 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_DEFAULT_KEYS))}）"
        )
    if "model" in raw:
        defaults.model = _non_empty_text(raw["model"], where=f"{path}: defaults.model")
    if "thinking" in raw:
        defaults.thinking = _as_thinking_level(raw["thinking"], where=f"{path}: defaults.thinking")


def _merge_retry(
    document: Mapping[str, JsonValue], *, path: Path, retry: RetrySettings
) -> RetrySettings:
    """``[retry]`` 逐字段覆盖。写错的字段在装配之前就报错，不留到第一次请求失败。"""
    raw = document.get("retry", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: retry 必须是一个表")
    unknown = sorted(set(raw) - _RETRY_KEYS)
    if unknown:
        raise ConfigError(
            f"{path}: retry 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_RETRY_KEYS))}）"
        )
    where = f"{path}: retry"
    enabled = retry.enabled
    max_retries = retry.max_retries
    base_delay_ms = retry.base_delay_ms
    max_agent_delay_ms = retry.max_agent_delay_ms
    if "enabled" in raw:
        value = raw["enabled"]
        if not isinstance(value, bool):
            raise ConfigError(f"{where}.enabled: 必须是 true 或 false")
        enabled = value
    if "max_retries" in raw:
        max_retries = _non_negative_int(raw["max_retries"], where=f"{where}.max_retries")
    if "base_delay_ms" in raw:
        base_delay_ms = _non_negative_int(raw["base_delay_ms"], where=f"{where}.base_delay_ms")
    if "max_agent_delay_ms" in raw:
        max_agent_delay_ms = _positive_int(
            raw["max_agent_delay_ms"], where=f"{where}.max_agent_delay_ms"
        )
    return RetrySettings(
        enabled=enabled,
        max_retries=max_retries,
        base_delay_ms=base_delay_ms,
        max_agent_delay_ms=max_agent_delay_ms,
    )


# ------------------------------------------------------------------ 值校验


def _non_empty_text(value: JsonValue, *, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: 必须是非空字符串")
    return value


def _positive_int(value: JsonValue, *, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: 必须是正整数")
    if value <= 0:
        raise ConfigError(f"{where}: 必须是正整数")
    return value


def _non_negative_int(value: JsonValue, *, where: str) -> int:
    """重试次数与初始延迟允许 0：分别等于"不重试"与"不退避"。"""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(f"{where}: 必须是非负整数")
    return value


def _as_modalities(value: JsonValue, *, where: str) -> list[ModelInput]:
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{where}: 必须是非空数组，取值 {'、'.join(_INPUT_MODALITIES)}")
    modalities: list[ModelInput] = []
    for item in value:
        modality = _INPUT_MODALITY_BY_NAME.get(item) if isinstance(item, str) else None
        if modality is None:
            raise ConfigError(f"{where}: 只支持 {'、'.join(_INPUT_MODALITIES)}，收到 {item!r}")
        modalities.append(modality)
    return modalities


def _as_max_tokens_field(value: JsonValue, *, where: str) -> MaxTokensField:
    field_name = _MAX_TOKENS_FIELD_BY_NAME.get(value) if isinstance(value, str) else None
    if field_name is None:
        raise ConfigError(f"{where}: 只支持 {'、'.join(_MAX_TOKENS_FIELDS)}，收到 {value!r}")
    return field_name


def _as_thinking_level(value: JsonValue, *, where: str) -> ModelThinkingLevel:
    level = _THINKING_LEVEL_BY_NAME.get(value) if isinstance(value, str) else None
    if level is None:
        raise ConfigError(f"{where}: 只支持 {'、'.join(EXTENDED_THINKING_LEVELS)}，收到 {value!r}")
    return level


def _as_thinking_levels(value: JsonValue, *, where: str) -> list[ModelThinkingLevel]:
    """一组思考档位。顺序按写进来的顺序保存——``/models`` 直接展示它。"""
    if not isinstance(value, list) or not value:
        raise ConfigError(f"{where}: 必须是非空数组，取值 {'、'.join(EXTENDED_THINKING_LEVELS)}")
    levels: list[ModelThinkingLevel] = []
    for item in value:
        level = _THINKING_LEVEL_BY_NAME.get(item) if isinstance(item, str) else None
        if level is None:
            raise ConfigError(
                f"{where}: 只支持 {'、'.join(EXTENDED_THINKING_LEVELS)}，收到 {item!r}"
            )
        if level in levels:
            raise ConfigError(f"{where}: 档位 {level} 重复了")
        levels.append(level)
    return levels


def _as_cost(value: JsonValue, *, where: str) -> dict[str, float]:
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: 必须是一个表")
    unknown = sorted(set(value) - set(_COST_FIELDS))
    if unknown:
        raise ConfigError(
            f"{where}: 未知字段 {', '.join(unknown)}（可用: {', '.join(_COST_FIELDS)}）"
        )
    cost: dict[str, float] = {}
    for key, item in value.items():
        if isinstance(item, bool) or not isinstance(item, int | float):
            raise ConfigError(f"{where}.{key}: 必须是非负数字（美元 / 百万 token）")
        if item < 0:
            raise ConfigError(f"{where}.{key}: 必须是非负数字（美元 / 百万 token）")
        cost[key] = float(item)
    return cost


# ------------------------------------------------------------------- 构建


def _build_catalog(
    providers: Mapping[str, _ProviderDraft],
    defaults: _Defaults,
    sources: Sequence[str],
    retry: RetrySettings,
) -> ModelCatalog:
    entries: list[ProviderEntry] = []
    for provider_id, draft in providers.items():
        where = f"{draft.source}: providers.{provider_id}"
        if draft.base_url is None:
            raise ConfigError(
                f"{where}.base_url: 必填（端点的根地址，例如 https://api.deepseek.com/v1）"
            )
        if not draft.models:
            raise ConfigError(f"{where}.models: 至少要声明一个模型")
        entries.append(
            ProviderEntry(
                id=provider_id,
                base_url=draft.base_url,
                env_key=draft.env_key,
                max_tokens_field=draft.max_tokens_field,
                models=tuple(_build_model(provider_id, model) for model in draft.models),
                discover=draft.discover,
                discover_context_window=draft.discover_context_window,
                discover_max_tokens=draft.discover_max_tokens,
            )
        )

    catalog = ModelCatalog(
        providers=tuple(entries),
        default_model=defaults.model,
        default_thinking=defaults.thinking,
        sources=tuple(sources),
        retry=retry,
    )
    _check_default_model(catalog)
    return catalog


def _build_model(provider_id: str, draft: _ModelDraft) -> Model:
    where = f"{draft.source}: providers.{provider_id}.models.{draft.id}"
    if draft.context_window is None:
        raise ConfigError(f"{where}.context_window: 必填（这个模型能读多少 token）")
    if draft.max_tokens is None:
        raise ConfigError(f"{where}.max_tokens: 必填（这个模型一次最多写多少 token）")
    reasoning = draft.reasoning if draft.reasoning is not None else False
    levels: tuple[ModelThinkingLevel, ...] = (
        tuple(draft.thinking_levels) if draft.thinking_levels is not None else ()
    )
    if levels and not reasoning:
        raise ConfigError(f"{where}.thinking_levels: reasoning=false 的模型没有思考档位")
    return Model(
        id=draft.id,
        name=draft.name if draft.name is not None else draft.id,
        api=MODEL_API,
        provider=provider_id,
        base_url="",
        reasoning=reasoning,
        input=list(draft.input) if draft.input is not None else ["text"],
        cost=ModelCost(
            input=draft.cost.get("input", 0.0),
            output=draft.cost.get("output", 0.0),
            cache_read=draft.cost.get("cache_read", 0.0),
            cache_write=draft.cost.get("cache_write", 0.0),
        ),
        context_window=draft.context_window,
        max_tokens=draft.max_tokens,
        thinking_levels=levels,
    )


def _check_default_model(catalog: ModelCatalog) -> None:
    """默认模型必须真的在目录里。写错一个字母不该等到第一次提问才发现。"""
    if catalog.default_model is None:
        return
    provider_id, _, model_id = catalog.default_model.partition("/")
    if not model_id:
        raise ConfigError(
            f"defaults.model 要写成 provider/id，收到 {catalog.default_model!r}"
            f"（可用: {', '.join(catalog.model_specs())}）"
        )
    if catalog.find(provider_id, model_id) is None:
        raise ConfigError(
            f"defaults.model 里的 {catalog.default_model} 不在模型目录里"
            f"（可用: {', '.join(catalog.model_specs())}）"
        )


# ------------------------------------------------------------------- 运行时


def create_models(catalog: ModelCatalog, *, clock: Clock) -> Models:
    """把目录变成运行时注册表：一家端点一个 :class:`OpenAICompatProvider`。

    ``faux`` 不在这里：它由 CLI 按 ``--script`` 注册，属于测试入口。
    """
    models = Models(clock=clock)
    for entry in catalog.providers:
        models.set_provider(
            OpenAICompatProvider(
                OpenAICompatConfig(
                    base_url=entry.base_url, max_tokens_field=entry.max_tokens_field
                ),
                provider_id=entry.id,
                env_keys=(entry.env_key,) if entry.env_key else (),
                models=entry.models,
                clock=clock,
            )
        )
    return models


__all__ = [
    "CONFIG_FILE_NAME",
    "DEFAULT_RETRY_BASE_DELAY_MS",
    "DEFAULT_RETRY_ENABLED",
    "DEFAULT_RETRY_MAX_AGENT_DELAY_MS",
    "DEFAULT_RETRY_MAX_RETRIES",
    "MODEL_API",
    "PROJECT_CONFIG_DIR",
    "ConfigError",
    "MaxTokensField",
    "ModelCatalog",
    "ProviderEntry",
    "RetrySettings",
    "create_models",
    "load_model_catalog",
]
