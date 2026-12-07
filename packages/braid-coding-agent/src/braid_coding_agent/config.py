"""配置层级与模型目录：六层来源合成一份 :class:`AgentConfig`。

配置在进程启动时读一次，之后所有装配都读同一个对象（``AgentSession.config``）。
运行中不重读文件：一份中途被改过的配置会让两个回合的压缩阈值、重试次数与模型
互相矛盾，而用户看到的只是"回答突然变了"。

## 文件形状

全局配置是 ``~/.braid/settings.json``，项目配置是 ``<cwd>/.braid/settings.json``，
``--config`` 指向的额外文件也使用同一种 JSON 结构。下面是一份完整示例：

```json
{
  "config_version": 1,
  "default_model": "deepseek/deepseek-flash",
  "effortLevel": "auto",
  "instructions": ["CONTRIBUTING.md", "docs/guidelines.md", "packages/*/AGENTS.md"],
  "permission": {
    "default": "ask",
    "mode": "default",
    "approval_timeout_seconds": 60,
    "reviewer": {
      "enabled": true,
      "model": null,
      "thinking_level": "minimal"
    },
    "allow": ["Read", "Bash(git status *)"],
    "ask": ["Bash(git push *)"],
    "deny": ["Read(./.env)", "Bash(rm -rf *)"]
  },
  "sandbox": {
    "mode": "workspace-write",
    "backend": "auto",
    "network": "proxy",
    "read": "all",
    "allow_domains": ["api.deepseek.com"],
    "deny_domains": ["*.internal.example"],
    "writable_paths": ["/tmp/build"],
    "executable": "/opt/homebrew/bin/bwrap"
  },
  "retry": {
    "enabled": true,
    "max_retries": 3,
    "base_delay_ms": 2000,
    "max_agent_delay_ms": 60000
  },
  "compaction": {
    "enabled": true,
    "reserve_tokens": 16384,
    "keep_recent_tokens": 20000,
    "tool_results": {
      "enabled": true,
      "keep_recent": 8,
      "min_chars": 1000,
      "trigger_ratio": 0.6
    }
  },
  "agents": {
    "max_depth": 1,
    "max_background": 2,
    "max_concurrent": 8,
    "timeout_seconds": 300
  },
  "web": {
    "enabled": true,
    "search_provider": "bing",
    "search_max_results": 5,
    "search_endpoint": "",
    "fetch_max_chars": 20000,
    "cache_ttl_seconds": 300,
    "cache_max_entries": 32,
    "timeout_seconds": 20,
    "allow_private_hosts": false
  },
  "lsp": {
    "python": {
      "command": ["pyright-langserver", "--stdio"],
      "extensions": [".py", ".pyi"],
      "language_id": "python",
      "root_markers": ["pyproject.toml", "setup.cfg", ".git"],
      "timeout_seconds": 15,
      "env": {"PYTHONPATH": "src"},
      "initialization_options": {}
    }
  },
  "verify": {
    "enabled": true,
    "timeout_seconds": 600,
    "fail_fast": false,
    "max_consecutive_failures": 3,
    "commands": [
      {"name": "lint", "command": "uv run ruff check ."},
      {"name": "types", "command": "uv run pyright"},
      {"name": "tests", "command": "uv run pytest -q"}
    ]
  },
  "format": {
    "enabled": true,
    "timeout_seconds": 30,
    "commands": {
      ".py": ["ruff", "format", "{path}"]
    }
  },
  "providers": {
    "deepseek": {
      "base_url": "https://api.deepseek.com/v1",
      "env_key": "DEEPSEEK_API_KEY"
    },
    "ollama": {
      "base_url": "http://127.0.0.1:11434/v1",
      "api_key": "ollama"
    }
  },
  "models": {
    "deepseek/deepseek-flash": {
      "name": "DeepSeek V4.1 Flash",
      "context_window": 1048576,
      "max_tokens": 393216,
      "input": ["text", "image"],
      "reasoning": true,
      "thinking_levels": ["off", "low", "high", "max"],
      "cost_input": 0.15,
      "cost_output": 0.6,
      "cost_cache_read": 0.003
    }
  }
}
```

``providers.<id>`` 只描述"怎么连上"——地址、凭证、请求字段名、要不要刷新清单。
``models["<provider>/<id>"]`` 描述"这个模型有多能打"——上下文窗口、输出上限、
输入模态、思考档位、价格。两张表用 ``provider/id`` 这个键对齐，与 ``--model``
的写法、``/models`` 的显示、会话里记录的 ``model_change`` 是同一种标识。

模型单独成表而不是嵌在 provider 下面，是因为覆盖只发生在模型这一层：项目配置
想把某个模型的 ``max_tokens`` 调小，不必再抄一遍 ``base_url``；两层文件里同一个
模型只写各自关心的字段。

``permission`` 用 ``allow`` / ``ask`` / ``deny`` 三张字符串数组，写法与 Claude Code
的规则语法一致。全局配置与项目配置的规则按文本累加：全局写一条
``"~/.ssh/**"``，项目再写一条 ``"Bash(rm -rf *)"``，两条都生效。判定时按固定顺序
``deny > ask > allow`` 合并，更具体的 allow 不能覆盖更宽泛的 deny 或 ask，见
:mod:`braid_coding_agent.permissions.evaluate`。

运行时规则写在 ``~/.braid/permissions.json`` 与 ``<cwd>/.braid/permissions.json``；
项目信任记录在 ``~/.braid/permission_trust.json``。未信任项目的权限配置只保留 deny
规则，``mode``、``default`` 与 allow / ask 规则沿用全局设置。信任指纹只覆盖项目
``settings.json``：运行时写入 ``permissions.json`` 是用户的显式动作，不该让项目
退出信任。

``sandbox`` 是另一条轴：权限回答"要不要问用户"，沙箱回答"放行之后最多能做到什么"。
权限模式 ``default`` 与 ``auto`` 要求工作区沙箱，CLI 会把配置里的 ``sandbox.mode``
覆盖成 ``workspace-write``（只读限制收紧成 ``read-only``）；``full`` 才允许关闭沙箱。
沙箱要求系统提供可用的后端（macOS 的 ``sandbox-exec``、Linux 的 ``bwrap``），后端
探测失败会让进程退出码 1：静默退回无沙箱执行会让用户以为自己在笼子里。字段语义见
:mod:`braid_coding_agent.sandbox.policy`。

``lsp`` / ``verify`` / ``format`` 是三个**可选**的工程能力，各自缺省为空：

- 没有任何 ``lsp`` 条目就不装 ``lsp`` 工具，模型看不到一个没有服务器可用的工具；
- 没有 ``verify.commands`` 就不装 ``verify`` 工具；
- 没有 ``format.commands`` 就不装 ``format`` 工具。

这样"没配置"与"配置了但不启动"是两种可见状态，而不是让模型对着空工具反复尝试。
三段配置的形状分别在 :mod:`braid_coding_agent.lsp.settings`、
:mod:`braid_coding_agent.verify.settings` 与 :mod:`braid_coding_agent.formatting.settings`
里，本模块只负责读取与合并。

## 优先级

从低到高：

1. 内置默认值（``_builtin_providers`` / ``_builtin_models``，只放核对过官方文档的条目）
2. ``~/.braid/settings.json``（全局）
3. ``<cwd>/.braid/settings.json``（项目）
4. ``--config PATH``（可重复，按给出顺序后者覆盖前者）
5. 环境变量（``BRAID_MODEL``、``BRAID_THINKING``、``BRAID_RETRY_*``、``BRAID_COMPACTION_*``）
6. 命令行参数（``--model``、``--effort``、``--no-retry``、``--max-retries``、``--max-tokens``）

前四层在 :func:`load_config` 里完成合并，第 5 层同在这里应用，第 6 层由 CLI 在
装配时压上去——参数只在``run_cli`` 里可见，把它塞进配置对象只会让"这一次的意图"
变成"这台机器的偏好"。``/models`` 与 ``braid models`` 会把每一层的来源标出来。

环境变量优先于文件，是为了让"临时换一个模型跑一次"不必编辑配置；命令行优先于
环境变量，因为一条命令里的显式参数比 shell 里遗留的导出更接近此刻的意图。

``default_thinking`` 继续作为旧字段读取，``effortLevel`` 与模型条目的 ``effort``
优先于它；``--thinking`` 是 ``--effort`` 的兼容别名。

## 未知字段一律报错

``providers.deepseek`` 里写 ``base_urls``、``models["x/y"]`` 里写 ``max_token``，
都会在读取时抛 :class:`ConfigError`，消息带文件路径与字段路径。配置错误留在启动
阶段修，比留到第一次请求变成 400 便宜得多——尤其是那些"看起来生效了"的错字。

## 配置版本

``config_version`` 缺失按当前版本处理，高于当前版本的文件直接拒绝。``AgentConfig``
记录文件里读到的版本，状态由 ``braid doctor`` 与 ``braid config path`` 报告——启动
路径不往 stderr 写这类提示，RPC 与 JSON 通道的诊断输出因此保持干净。

模型条目把 ``context_window`` 与 ``max_tokens`` 定为必填。它们分别喂给压缩阈值
与请求体的输出预算：给个默认值意味着 8K 输出的模型按 16K 发请求，或者压缩按
128K 算账。前者花钱，后者毁上下文。

## 静态密钥只给本机端点

``api_key`` 允许写在配置里，但 ``base_url`` 的主机必须是 ``127.0.0.1``、
``localhost`` 或 ``::1``。远端端点的密钥应当走环境变量或系统钥匙串
（``braid auth login``）：一份带真 Key 的 ``settings.json`` 很容易被提交进仓库。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import MappingProxyType
from typing import Literal, cast
from urllib.parse import urlsplit

from braid_ai import (
    Model,
    ModelCost,
    Models,
)
from braid_ai.auth import AuthResolver, EnvAuthResolver
from braid_ai.models import EXTENDED_THINKING_LEVELS
from braid_ai.types import (
    CACHE_ANCHORS,
    CacheAnchor,
    EffortSelection,
    JsonValue,
    ModelInput,
    ModelThinkingLevel,
)
from braid_ai.utils.clock import Clock
from braid_coding_agent.checkpoint.settings import CheckpointSettings
from braid_coding_agent.compaction.prepare import CompactionSettings
from braid_coding_agent.compaction.tool_results import (
    DEFAULT_TOOL_RESULT_CLEANUP,
    ToolResultCleanupSettings,
)
from braid_coding_agent.config_files import (
    CONFIG_FILE_NAME,
    CURRENT_CONFIG_VERSION,
    PROJECT_CONFIG_DIR,
    ConfigFileError,
    document_version,
)
from braid_coding_agent.formatting.settings import (
    DEFAULT_FORMAT_TIMEOUT_SECONDS,
    PATH_PLACEHOLDER,
    FormatSettings,
)
from braid_coding_agent.lsp.settings import (
    DEFAULT_LSP_TIMEOUT_SECONDS,
    LspServerSettings,
    LspSettings,
    merge_extensions,
    normalize_extension,
)
from braid_coding_agent.network.settings import (
    MAX_FETCH_CHARS,
    MAX_SEARCH_RESULTS,
    SEARCH_PROVIDERS,
    WebSettings,
)
from braid_coding_agent.observability.settings import (
    LOG_FORMATS,
    LOG_LEVELS,
    LogFormat,
    ObservabilitySettings,
)
from braid_coding_agent.permissions.engine import (
    PERMISSION_ACTIONS,
    PERMISSION_MODES,
    PermissionAction,
    PermissionMode,
    PermissionRestriction,
    PermissionSettings,
)
from braid_coding_agent.permissions.model import (
    LEGACY_PERMISSION_MODES,
    PERMISSION_RESTRICTIONS,
    ReviewerSettings,
    RuleScope,
    ScopedRule,
)
from braid_coding_agent.permissions.rules import PermissionRuleError, parse_rule
from braid_coding_agent.permissions.store import (
    PermissionStore,
    PermissionStoreError,
    RuleFile,
    load_rule_file,
)
from braid_coding_agent.sandbox.policy import (
    BACKEND_NAMES,
    NETWORK_MODES,
    READ_SCOPES,
    SANDBOX_MODES,
    BackendName,
    NetworkMode,
    ReadScope,
    SandboxMode,
    SandboxSettings,
    dedupe_domains,
)
from braid_coding_agent.settings import (
    McpSettings,
    MemorySettings,
    SettingsError,
    parse_mcp_settings,
    parse_memory_settings,
)
from braid_coding_agent.statusline import DEFAULT_STATUS_FIELDS, STATUS_FIELD_KEYS
from braid_coding_agent.subagents.settings import MAX_ALLOWED_DEPTH, SubagentSettings
from braid_coding_agent.thinking_profiles import find_thinking_profile
from braid_coding_agent.verify.settings import (
    DEFAULT_MAX_CONSECUTIVE_FAILURES,
    DEFAULT_VERIFY_TIMEOUT_SECONDS,
    VerifyCommand,
    VerifySettings,
)

# 全局配置文件名与项目配置目录由 :mod:`braid_coding_agent.config_files` 定义，
# 它们与配置模板、版本迁移放在一起。
#: 兼容旧导入名；配置文件现在统一叫 ``settings.json``。
SETTINGS_FILE_NAME = CONFIG_FILE_NAME
#: 本仓库内置的三种协议适配器。``Model.api`` 决定运行时走哪一个。
MODEL_API = "openai-completions"
MODEL_API_RESPONSES = "openai-responses"
MODEL_API_ANTHROPIC = "anthropic-messages"
#: 默认缓存断点。只有需要显式标记的协议（Anthropic）读它，其余协议忽略。
#: 三个位置覆盖"工具 + 系统提示词 + 到本轮为止的对话"，是增量缓存的自然形态。
DEFAULT_CACHE_BREAKPOINTS: tuple[CacheAnchor, ...] = ("tools", "system", "messages")
#: 内置条目的来源标签，出现在错误消息与 ``/models`` 里。
BUILTIN_SOURCE = "内置默认值"
#: 本机端点的主机名。写静态 ``api_key`` 时只认这三个。
LOCAL_ENDPOINT_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

#: 产品装配的重试默认值。
DEFAULT_RETRY_ENABLED = True
DEFAULT_RETRY_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_DELAY_MS = 2_000
DEFAULT_RETRY_MAX_AGENT_DELAY_MS = 60_000

#: 简写供应商没有给出窗口与输出上限时的保守值。
DEFAULT_CUSTOM_CONTEXT_WINDOW = 128_000
DEFAULT_CUSTOM_MAX_TOKENS = 16_384

#: 环境变量：模型与思考级别的默认值。
ENV_MODEL = "BRAID_MODEL"
ENV_THINKING = "BRAID_THINKING"
#: 环境变量：自动重试。
ENV_RETRY_ENABLED = "BRAID_RETRY_ENABLED"
ENV_RETRY_MAX_RETRIES = "BRAID_RETRY_MAX_RETRIES"
ENV_RETRY_BASE_DELAY_MS = "BRAID_RETRY_BASE_DELAY_MS"
ENV_RETRY_MAX_AGENT_DELAY_MS = "BRAID_RETRY_MAX_AGENT_DELAY_MS"
#: 环境变量：自动压缩。
ENV_COMPACTION_ENABLED = "BRAID_COMPACTION_ENABLED"
ENV_COMPACTION_RESERVE_TOKENS = "BRAID_COMPACTION_RESERVE_TOKENS"
ENV_COMPACTION_KEEP_RECENT_TOKENS = "BRAID_COMPACTION_KEEP_RECENT_TOKENS"

#: 全部会被读取的环境变量，顺序即文档顺序。``braid auth status`` 与 ``/models`` 用它说明来源。
ENV_VARS: tuple[str, ...] = (
    ENV_MODEL,
    ENV_THINKING,
    ENV_RETRY_ENABLED,
    ENV_RETRY_MAX_RETRIES,
    ENV_RETRY_BASE_DELAY_MS,
    ENV_RETRY_MAX_AGENT_DELAY_MS,
    ENV_COMPACTION_ENABLED,
    ENV_COMPACTION_RESERVE_TOKENS,
    ENV_COMPACTION_KEEP_RECENT_TOKENS,
)

type MaxTokensField = Literal["max_tokens", "max_completion_tokens"]
type ModelApi = Literal["openai-completions", "openai-responses", "anthropic-messages"]

#: 字符串到协议字面量的查表。
_MODEL_API_BY_NAME: Mapping[str, ModelApi] = {
    MODEL_API: MODEL_API,
    MODEL_API_RESPONSES: MODEL_API_RESPONSES,
    MODEL_API_ANTHROPIC: MODEL_API_ANTHROPIC,
}

#: 缓存断点的合法位置，按"请求里出现的先后"排列。
_ANCHORS: tuple[CacheAnchor, ...] = CACHE_ANCHORS
_ANCHOR_BY_NAME: Mapping[str, CacheAnchor] = {anchor: anchor for anchor in _ANCHORS}

#: 最大输出 token 的请求字段名。OpenAI 的新推理模型只认后一个。
_MAX_TOKENS_FIELDS: tuple[MaxTokensField, ...] = ("max_tokens", "max_completion_tokens")
#: 模型可接受的输入模态。
_INPUT_MODALITIES: tuple[ModelInput, ...] = ("text", "image")
#: 单价的四个分项，写成 ``cost_<名字>``。
_COST_PARTS = ("input", "output", "cache_read", "cache_write")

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
_EFFORT_BY_NAME: Mapping[str, EffortSelection] = {
    **{level: level for level in EXTENDED_THINKING_LEVELS},
    "auto": "auto",
}
#: 用查表拿回字面量类型，省掉一次 cast。
_PERMISSION_ACTION_BY_NAME: Mapping[str, PermissionAction] = {
    action: action for action in PERMISSION_ACTIONS
}
_PERMISSION_MODE_BY_NAME: Mapping[str, PermissionMode] = {mode: mode for mode in PERMISSION_MODES}

_TOP_LEVEL_KEYS = frozenset(
    {
        "$schema",
        "config_version",
        "default_model",
        "default_thinking",
        "effortLevel",
        "instructions",
        "retry",
        "compaction",
        "statusline",
        "providers",
        "models",
        "permission",
        "sandbox",
        "checkpoint",
        "agents",
        "web",
        "lsp",
        "verify",
        "format",
        "observability",
        "mcp",
        "memory",
    }
)
_PROVIDER_KEYS = frozenset(
    {
        "base_url",
        "env_key",
        "api_key",
        "apikey",
        "api",
        "max_tokens_field",
        "discover",
        "discover_context_window",
        "discover_max_tokens",
        "cache_breakpoints",
    }
)
_MODEL_KEYS = frozenset(
    {
        "name",
        "context_window",
        "max_tokens",
        "input",
        "reasoning",
        "thinking_levels",
        "effort",
        "default_effort",
        *(f"cost_{part}" for part in _COST_PARTS),
    }
)
_RETRY_KEYS = frozenset({"enabled", "max_retries", "base_delay_ms", "max_agent_delay_ms"})
_COMPACTION_KEYS = frozenset({"enabled", "reserve_tokens", "keep_recent_tokens", "tool_results"})
_STATUSLINE_KEYS = frozenset({"fields"})
#: ``compaction.tool_results``：整段摘要之外那一层按条清理的开关与阈值。
_TOOL_RESULT_KEYS = frozenset({"enabled", "keep_recent", "min_chars", "trigger_ratio"})
_CHECKPOINT_KEYS = frozenset({"enabled", "max_file_bytes", "exclude"})
_AGENTS_KEYS = frozenset({"max_depth", "max_background", "max_concurrent", "timeout_seconds"})
_WEB_KEYS = frozenset(
    {
        "enabled",
        "search_provider",
        "search_max_results",
        "search_endpoint",
        "fetch_max_chars",
        "cache_ttl_seconds",
        "cache_max_entries",
        "timeout_seconds",
        "allow_private_hosts",
        "user_agent",
    }
)
_PERMISSION_KEYS = frozenset(
    {
        "default",
        "mode",
        "restriction",
        "approval_timeout_seconds",
        "allow",
        "ask",
        "deny",
        "reviewer",
    }
)
_REVIEWER_KEYS = frozenset(
    {
        "enabled",
        "model",
        "thinking_level",
        "timeout_seconds",
        "context_messages",
        "max_context_chars",
        "max_evidence_files",
        "max_evidence_bytes",
    }
)
#: ``lsp.<name>`` 的字段。``command`` 与 ``extensions`` 是数组，整体替换。
_LSP_KEYS = frozenset(
    {
        "command",
        "extensions",
        "language_id",
        "root_markers",
        "initialization_options",
        "env",
        "timeout_seconds",
        "enabled",
    }
)
_VERIFY_KEYS = frozenset(
    {"enabled", "timeout_seconds", "fail_fast", "max_consecutive_failures", "commands"}
)
_VERIFY_COMMAND_KEYS = frozenset({"name", "command", "timeout_seconds"})
_FORMAT_KEYS = frozenset({"enabled", "timeout_seconds", "commands"})
_OBSERVABILITY_KEYS = frozenset(
    {"enabled", "log_level", "log_format", "otel_enabled", "export_jsonl"}
)
#: ``sandbox`` 的字段。数组字段整体替换，标量逐字段覆盖。
_SANDBOX_KEYS = frozenset(
    {
        "mode",
        "backend",
        "network",
        "read",
        "allow_domains",
        "deny_domains",
        "writable_paths",
        "readable_paths",
        "deny_read_paths",
        "executable",
    }
)
_SANDBOX_MODE_BY_NAME: Mapping[str, SandboxMode] = {mode: mode for mode in SANDBOX_MODES}
_NETWORK_MODE_BY_NAME: Mapping[str, NetworkMode] = {mode: mode for mode in NETWORK_MODES}
_READ_SCOPE_BY_NAME: Mapping[str, ReadScope] = {scope: scope for scope in READ_SCOPES}
_BACKEND_BY_NAME: Mapping[str, BackendName] = {name: name for name in BACKEND_NAMES}


class ConfigError(Exception):
    """配置文件不可用。CLI 把它翻成 :class:`~braid_coding_agent.cli.CliError`。"""


# ------------------------------------------------------------------- 数据


@dataclass(slots=True, frozen=True)
class RetrySettings:
    """产品装配的自动重试设置。字段与 :class:`~braid_ai.retry.RetryPolicy` 一一对应。

    这里只描述"用户想要什么"，不含分类与退避逻辑；CLI 把它翻译成策略后交给会话层。
    """

    enabled: bool = DEFAULT_RETRY_ENABLED
    max_retries: int = DEFAULT_RETRY_MAX_RETRIES
    base_delay_ms: int = DEFAULT_RETRY_BASE_DELAY_MS
    max_agent_delay_ms: int = DEFAULT_RETRY_MAX_AGENT_DELAY_MS


@dataclass(slots=True, frozen=True)
class StatuslineSettings:
    """状态栏显示哪些字段、按什么顺序。项目配置里的 ``fields`` 整体替换全局值。"""

    fields: tuple[str, ...] = DEFAULT_STATUS_FIELDS


@dataclass(slots=True, frozen=True)
class ProviderEntry:
    """一家端点的连接方式与它名下的模型。"""

    id: str
    base_url: str
    #: 凭证环境变量名。``None`` 表示不读环境变量。
    env_key: str | None
    max_tokens_field: MaxTokensField
    models: tuple[Model, ...]
    #: 配置里写的静态密钥。只允许本机端点，见模块文档。
    api_key: str | None = None
    #: 静态密钥来自哪个文件。settings.json 的密钥允许用于远端端点。
    api_key_source: str | None = None
    #: 这个 provider 的模型走哪一套协议。
    api: ModelApi = MODEL_API
    #: 提示词缓存断点。只有 Anthropic 协议读它，其余协议忽略。
    cache_breakpoints: tuple[CacheAnchor, ...] = DEFAULT_CACHE_BREAKPOINTS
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

    @property
    def credential_names(self) -> tuple[str, ...]:
        """该 Provider 认的环境变量名，给 ``AuthResolver`` 用。"""
        return (self.env_key,) if self.env_key else ()


@dataclass(slots=True, frozen=True)
class AgentConfig:
    """一次进程启动时读到的完整配置：目录、重试、压缩与各层来源。

    ``providers`` 保持声明顺序：``/models`` 与 ``braid models`` 的显示顺序就是它，
    内置条目在前、配置文件追加在后。``default_model_source`` 记录"默认模型是哪个
    文件写的"，用来说明"为什么启动时用的是这个模型"。
    """

    providers: tuple[ProviderEntry, ...]
    default_model: str | None = None
    default_thinking: ModelThinkingLevel | None = None
    #: 配置文件里 ``effortLevel`` 或旧字段 ``default_thinking`` 给出的全局选择。
    effort: EffortSelection | None = None
    #: 环境变量 ``BRAID_THINKING`` 给出的选择。``auto`` 表示继续读取文件与模型默认档位。
    env_effort: EffortSelection | None = None
    #: 每个 ``provider/id`` 在配置里写的 effort。``auto`` 表示不覆盖全局选择。
    model_efforts: Mapping[str, EffortSelection] = field(default_factory=dict[str, EffortSelection])
    default_model_source: str = BUILTIN_SOURCE
    default_thinking_source: str = BUILTIN_SOURCE
    effort_source: str = BUILTIN_SOURCE
    #: 模型条目里 ``effort`` 来自哪份文件，用于解释选择来源。
    model_effort_sources: Mapping[str, str] = field(default_factory=dict[str, str])
    retry: RetrySettings = field(default_factory=RetrySettings)
    compaction: CompactionSettings = field(default_factory=CompactionSettings)
    statusline: StatuslineSettings = field(default_factory=StatuslineSettings)
    #: 真正读到的配置文件路径，按读取顺序。内置默认值不计入。
    sources: tuple[str, ...] = ()
    #: 由端点刷新得来的 ``provider/id``，用来在 ``/models`` 里标出"这个模型不是手写的"。
    discovered: frozenset[str] = frozenset()
    #: 生效的环境变量名，按 :data:`ENV_VARS` 的顺序。
    env_overrides: tuple[str, ...] = ()
    #: 额外指令文件：相对路径、绝对路径或 glob。排在自动发现的规则文件之后渲染。
    instructions: tuple[str, ...] = ()
    #: 权限判定与运行模式。三张规则表在读取时冻结，运行中不重读文件。
    permission: PermissionSettings = field(default_factory=PermissionSettings)
    #: 操作系统沙箱与网络边界。``mode = "off"``（默认）表示不做任何干预。
    sandbox: SandboxSettings = field(default_factory=SandboxSettings)
    #: 文件检查点：影子仓库快照、``/undo`` 与 ``/redo`` 的依据。
    checkpoint: CheckpointSettings = field(default_factory=CheckpointSettings)
    #: 子代理的嵌套深度、后台并发与单任务超时。
    subagents: SubagentSettings = field(default_factory=SubagentSettings)
    #: 网络工具：搜索来源、抓取上限、缓存与私网开关。
    web: WebSettings = field(default_factory=WebSettings)
    #: 语言服务器：按扩展名路由，懒启动。没有启用的服务器时不装配 ``lsp`` 工具。
    lsp: LspSettings = field(default_factory=LspSettings)
    #: 验证命令：顺序执行、汇总退出码。没有命令时不装配 ``verify`` 工具。
    verify: VerifySettings = field(default_factory=VerifySettings)
    #: 格式化命令：按扩展名分派。没有命令时不装配 ``format`` 工具。
    format: FormatSettings = field(default_factory=FormatSettings)
    #: 可观测性：结构化日志、span、权限审计。OTel 导出默认关闭。
    observability: ObservabilitySettings = field(default_factory=ObservabilitySettings)
    #: MCP 的全局加载方式、超时与缓存开关。服务器定义在 mcp.json。
    mcp: McpSettings = field(default_factory=McpSettings)
    #: 记忆注入、检索、衰减与生命周期。
    memory: MemorySettings = field(default_factory=MemorySettings)
    #: 读到的配置格式版本。``config_version`` 缺失的文件按当前版本处理。
    config_version: int = CURRENT_CONFIG_VERSION

    def provider_ids(self) -> list[str]:
        return [entry.id for entry in self.providers]

    def provider(self, provider_id: str) -> ProviderEntry | None:
        for entry in self.providers:
            if entry.id == provider_id:
                return entry
        return None

    def model_specs(self) -> list[str]:
        """``provider/id`` 清单，顺序即 ``/models`` 的显示顺序。"""
        return [f"{entry.id}/{model.id}" for entry in self.providers for model in entry.models]

    def models(self) -> list[Model]:
        """把各家的模型摊平成一个列表，顺序与 :meth:`model_specs` 一致。"""
        return [model for entry in self.providers for model in entry.models]

    def find(self, provider_id: str, model_id: str) -> Model | None:
        entry = self.provider(provider_id)
        return None if entry is None else entry.find(model_id)

    def is_discovered(self, provider_id: str, model_id: str) -> bool:
        """这个模型是端点刷新带进来的，还是目录里写着的。"""
        return f"{provider_id}/{model_id}" in self.discovered

    def model_effort_source(self, spec: str) -> str | None:
        """这个模型的 ``effort`` 来自哪份配置；没写时返回 ``None``。"""
        return self.model_effort_sources.get(spec)

    def configured_effort(self, spec: str) -> EffortSelection | None:
        """``auto`` 在配置层里继续向下取值。

        ``BRAID_THINKING`` 是环境变量层，压过文件里的模型条目与顶层
        ``effortLevel``；模型条目再压过顶层 ``effortLevel``。
        """
        if self.env_effort is not None and self.env_effort != "auto":
            return self.env_effort
        model_effort = self.model_efforts.get(spec)
        if model_effort is not None and model_effort != "auto":
            return model_effort
        if self.effort is not None and self.effort != "auto":
            return self.effort
        return None


# ------------------------------------------------------------- 合并草稿


@dataclass(slots=True)
class _ModelDraft:
    """合并过程中的一个模型。``None`` 表示"这份文件没写这个字段"。

    ``source`` 记最后写它的那份文件，构建期的"必填项缺失"要指回人真正编辑过的地方。
    """

    provider_id: str
    id: str
    source: str
    name: str | None = None
    context_window: int | None = None
    max_tokens: int | None = None
    input: list[ModelInput] | None = None
    reasoning: bool | None = None
    thinking_levels: list[ModelThinkingLevel] | None = None
    #: 内置模型自己的默认档位；配置文件不写 ``effort`` 时保留它。
    default_effort: ModelThinkingLevel | None = None
    #: 配置里的选择。具体档位在装配时优先，``auto`` 表示继续使用更低的优先级。
    effort: EffortSelection | None = None
    effort_source: str | None = None
    cost: dict[str, float] = field(default_factory=dict[str, float])


@dataclass(slots=True)
class _ProviderDraft:
    """合并过程中的一家端点。必填项在构建期检查。"""

    source: str
    base_url: str | None = None
    env_key: str | None = None
    api_key: str | None = None
    api_key_source: str | None = None
    #: 静态密钥是否允许用在远端端点。只有全局 ``~/.braid/settings.json`` 打开。
    allow_remote_key: bool = False
    api: ModelApi = MODEL_API
    cache_breakpoints: tuple[CacheAnchor, ...] = DEFAULT_CACHE_BREAKPOINTS
    max_tokens_field: MaxTokensField = "max_tokens"
    discover: bool = False
    discover_context_window: int | None = None
    discover_max_tokens: int | None = None


@dataclass(slots=True)
class _Defaults:
    model: str | None = None
    thinking: ModelThinkingLevel | None = None
    effort: EffortSelection | None = None
    env_effort: EffortSelection | None = None
    model_source: str = BUILTIN_SOURCE
    thinking_source: str = BUILTIN_SOURCE
    effort_source: str = BUILTIN_SOURCE


@dataclass(slots=True)
class _LspDraft:
    """合并过程中的一台语言服务器。``None`` 表示"这份文件没写这个字段"。"""

    name: str
    source: str
    command: tuple[str, ...] | None = None
    extensions: tuple[str, ...] | None = None
    language_id: str | None = None
    root_markers: tuple[str, ...] | None = None
    initialization_options: dict[str, JsonValue] | None = None
    env: dict[str, str] | None = None
    timeout_seconds: float | None = None
    enabled: bool | None = None


@dataclass(slots=True)
class _VerifyDraft:
    """``verify`` 的合并草稿。``commands`` 整体替换，不做逐条合并。"""

    enabled: bool = True
    timeout_seconds: float = DEFAULT_VERIFY_TIMEOUT_SECONDS
    fail_fast: bool = False
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES
    commands: tuple[VerifyCommand, ...] = ()


@dataclass(slots=True)
class _FormatDraft:
    """``format`` 的合并草稿。``commands`` 按扩展名逐键合并。"""

    enabled: bool = True
    timeout_seconds: float = DEFAULT_FORMAT_TIMEOUT_SECONDS
    commands: dict[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])


# ------------------------------------------------------------- 读取与合并


def load_config(
    *,
    agent_dir: Path,
    cwd: str,
    extra_files: Sequence[Path] = (),
    env: Mapping[str, str] | None = None,
    trust_project: bool = False,
) -> AgentConfig:
    """按"内置默认值 → 全局 → 全局运行时规则 → 项目 → 项目运行时规则 → ``--config``
    → 环境变量"的顺序合成配置。

    :param agent_dir: 全局配置目录（通常是 ``~/.braid``）。
    :param cwd: 工作目录，项目配置在它的 ``.braid/`` 下。
    :param extra_files: ``--config`` 给出的文件，按给出顺序读取，后者覆盖前者。
        这些文件是显式指定的，不存在时报错；全局与项目配置不存在属于正常情况。
    :param env: 环境变量表，缺省读 ``os.environ``。测试注入一个普通 dict 即可离线驱动。
    :param trust_project: 本次运行信任当前项目。未信任项目的权限配置只取 deny 规则，
        模式与默认动作沿用全局设置。
    :raises ConfigError: 文件读不出来、不是合法 JSON、字段非法或必填项缺失。
    """
    store = PermissionStore(agent_dir=agent_dir, cwd=cwd)
    project_trusted = trust_project or store.is_project_trusted()
    providers: dict[str, _ProviderDraft] = _builtin_providers()
    models: dict[tuple[str, str], _ModelDraft] = _builtin_models()
    defaults = _Defaults()
    retry = RetrySettings()
    compaction = CompactionSettings()
    statusline = StatuslineSettings()
    permission = PermissionSettings(project_trusted=project_trusted)
    sandbox = SandboxSettings()
    checkpoint = CheckpointSettings()
    subagents = SubagentSettings()
    web = WebSettings()
    lsp: dict[str, _LspDraft] = {}
    verify = _VerifyDraft()
    formatting = _FormatDraft()
    observability = ObservabilitySettings()
    instructions: list[str] = []
    sources: list[str] = []
    mcp_settings = McpSettings()
    memory_settings = MemorySettings()

    explicit = {str(path.expanduser()) for path in extra_files}
    global_config = agent_dir / CONFIG_FILE_NAME
    project_config = Path(cwd) / PROJECT_CONFIG_DIR / CONFIG_FILE_NAME
    for legacy in (
        agent_dir / "config.toml",
        Path(cwd) / PROJECT_CONFIG_DIR / "config.toml",
        agent_dir / "permissions.toml",
        Path(cwd) / PROJECT_CONFIG_DIR / "permissions.toml",
        Path(cwd) / PROJECT_CONFIG_DIR / "permissions.local.toml",
    ):
        if legacy.is_file():
            target = (
                "permissions.json" if legacy.name.startswith("permissions") else CONFIG_FILE_NAME
            )
            raise ConfigError(f"{legacy}: TOML 配置支持已移除；把内容改写为同目录的 {target}")
    layers: list[tuple[Path, RuleScope, bool, str]] = [
        (global_config, "global", True, "config"),
        (store.global_path, "global", True, "rules"),
        (project_config, "project", project_trusted, "config"),
        (store.project_path, "project", project_trusted, "rules"),
    ]
    layers.extend((path.expanduser(), "global", True, "config") for path in extra_files)

    for path, scope, trusted, kind in layers:
        if kind == "rules":
            try:
                rule_file = load_rule_file(path, scope=scope, source=str(path), trusted=trusted)
            except PermissionStoreError as exc:
                raise ConfigError(str(exc)) from exc
            if path.is_file():
                sources.append(str(path))
            permission = _merge_rule_file(permission, rule_file)
            continue
        document = _read_document(path, required=str(path) in explicit)
        if document is None:
            continue
        (
            retry,
            compaction,
            permission,
            sandbox,
            checkpoint,
            subagents,
            web,
            observability,
            statusline,
            mcp_settings,
            memory_settings,
        ) = _merge_document(
            document,
            where=str(path),
            providers=providers,
            models=models,
            defaults=defaults,
            retry=retry,
            compaction=compaction,
            permission=permission,
            sandbox=sandbox,
            checkpoint=checkpoint,
            subagents=subagents,
            web=web,
            statusline=statusline,
            lsp=lsp,
            verify=verify,
            formatting=formatting,
            instructions=instructions,
            observability=observability,
            mcp=mcp_settings,
            memory=memory_settings,
            permission_trusted=trusted,
            permission_scope=scope,
            permission_source=str(path),
            allow_remote_key=path == global_config,
        )
        sources.append(str(path))

    defaults, retry, compaction, applied = _apply_env(
        os.environ if env is None else env,
        defaults=defaults,
        retry=retry,
        compaction=compaction,
    )
    return _build_config(
        providers=providers,
        models=models,
        defaults=defaults,
        retry=retry,
        compaction=compaction,
        statusline=statusline,
        sources=tuple(sources),
        env_overrides=applied,
        instructions=tuple(instructions),
        permission=permission,
        sandbox=sandbox,
        checkpoint=checkpoint,
        subagents=subagents,
        web=web,
        lsp=lsp,
        verify=verify,
        formatting=formatting,
        observability=observability,
        mcp=mcp_settings,
        memory=memory_settings,
    )


def _builtin_providers() -> dict[str, _ProviderDraft]:
    """内置目录里的端点。只放核对过官方文档的条目，数字后面注明出处。

    其余端点由配置文件添加。内置条目可以被配置文件逐字段覆盖，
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
        ),
        # 数值来源：models.dev 的 openai 条目（2026-11-08 读取），与
        # https://learn.chatgpt.com/api/docs/models 的模型页一致：上下文 1.05M、
        # 最大输出 128K、推理档位 low…max、输入含图片。``pdf`` 模态本仓库不建模，略过。
        #
        # ``max_tokens_field`` 用 ``max_completion_tokens``：这一代推理模型只认这个字段。
        # ``discover`` 保持关闭——这个端点的 ``/models`` 只回 id 清单，没有上下文与输出
        # 上限，靠它补进来的模型只能套用一组猜测出来的数字。
        "openai": _ProviderDraft(
            source=BUILTIN_SOURCE,
            base_url="https://api.openai.com/v1",
            env_key="OPENAI_API_KEY",
            max_tokens_field="max_completion_tokens",
        ),
    }


def _builtin_models() -> dict[tuple[str, str], _ModelDraft]:
    """内置目录里的模型，键是 ``(provider id, 模型 id)``。"""
    thinking: list[ModelThinkingLevel] = ["off", "low", "high", "max"]
    return {
        ("deepseek", "deepseek-flash"): _ModelDraft(
            provider_id="deepseek",
            id="deepseek-flash",
            source=BUILTIN_SOURCE,
            name="DeepSeek V4.1 Flash",
            context_window=1_048_576,
            max_tokens=393_216,
            input=["text", "image"],
            reasoning=True,
            thinking_levels=thinking,
            default_effort="high",
            cost={"input": 0.15, "output": 0.6, "cache_read": 0.003},
        ),
        ("deepseek", "deepseek-v4-pro"): _ModelDraft(
            provider_id="deepseek",
            id="deepseek-v4-pro",
            source=BUILTIN_SOURCE,
            name="DeepSeek V4 Pro",
            context_window=1_048_576,
            max_tokens=393_216,
            input=["text"],
            reasoning=True,
            thinking_levels=thinking,
            default_effort="high",
            cost={"input": 0.66, "output": 1.98, "cache_read": 0.022},
        ),
        ("openai", "gpt-6.1-sol"): _ModelDraft(
            provider_id="openai",
            id="gpt-6.1-sol",
            source=BUILTIN_SOURCE,
            name="GPT-6.1 Sol",
            context_window=1_050_000,
            max_tokens=128_000,
            input=["text", "image"],
            reasoning=True,
            thinking_levels=["low", "medium", "high", "xhigh", "max"],
            default_effort="medium",
            cost={"input": 2.0, "output": 10.0, "cache_read": 0.1, "cache_write": 2.5},
        ),
        ("openai", "gpt-6.1-terra"): _ModelDraft(
            provider_id="openai",
            id="gpt-6.1-terra",
            source=BUILTIN_SOURCE,
            name="GPT-6.1 Terra",
            context_window=1_050_000,
            max_tokens=128_000,
            input=["text", "image"],
            reasoning=True,
            thinking_levels=["off", "low", "medium", "high", "xhigh", "max"],
            default_effort="medium",
            cost={"input": 1.0, "output": 5.0, "cache_read": 0.05, "cache_write": 1.25},
        ),
        ("openai", "gpt-6-astra"): _ModelDraft(
            provider_id="openai",
            id="gpt-6-astra",
            source=BUILTIN_SOURCE,
            name="GPT-6 Astra",
            context_window=1_050_000,
            max_tokens=128_000,
            input=["text", "image"],
            reasoning=True,
            thinking_levels=["low", "medium", "high", "xhigh", "max"],
            default_effort="high",
            cost={"input": 10.0, "output": 50.0, "cache_read": 1.0, "cache_write": 12.5},
        ),
        ("openai", "gpt-6-sol"): _ModelDraft(
            provider_id="openai",
            id="gpt-6-sol",
            source=BUILTIN_SOURCE,
            name="GPT-6 Sol",
            context_window=1_050_000,
            max_tokens=128_000,
            input=["text", "image"],
            reasoning=True,
            thinking_levels=["off", "low", "medium", "high", "xhigh", "max"],
            default_effort="medium",
            cost={"input": 2.0, "output": 10.0, "cache_read": 0.2, "cache_write": 2.5},
        ),
        ("openai", "gpt-6-luna"): _ModelDraft(
            provider_id="openai",
            id="gpt-6-luna",
            source=BUILTIN_SOURCE,
            name="GPT-6 Luna",
            context_window=1_050_000,
            max_tokens=128_000,
            input=["text", "image"],
            reasoning=True,
            thinking_levels=["off", "low", "medium", "high", "xhigh", "max"],
            default_effort="medium",
            cost={"input": 0.1, "output": 0.5, "cache_read": 0.01, "cache_write": 0.125},
        ),
    }


def known_thinking_profile(
    model_id: str,
) -> tuple[tuple[ModelThinkingLevel, ...], ModelThinkingLevel] | None:
    """按模型 ID 返回内置目录里已知的思考档位与默认档位。

    端点和配置文件都可以不写 ``thinking_levels``。模型 ID 能对上内置目录时，
    这里提供同一组能力，避免自定义端点因为少写一个能力字段就只剩 ``off``。
    显式声明仍然优先，调用方只在没有声明能力时使用这个结果。
    """
    profile = find_thinking_profile(model_id)
    if profile is None:
        return None
    return profile.levels, profile.default_effort


def _read_document(path: Path, *, required: bool) -> dict[str, JsonValue] | None:
    """读一份 JSON 配置，文件不存在时按 ``required`` 决定报错或跳过。"""
    if not path.is_file():
        if required:
            raise ConfigError(f"{path}: 配置文件不存在（--config 指向的路径必须可读）")
        return None
    if path.suffix == ".toml":
        raise ConfigError(f"{path}: TOML 配置支持已移除，请改用 {CONFIG_FILE_NAME}")
    try:
        text = path.read_bytes().decode("utf-8-sig")
    except OSError as exc:
        raise ConfigError(f"{path}: 无法读取配置文件：{exc}") from exc
    except UnicodeDecodeError as exc:
        raise ConfigError(f"{path}: 配置文件不是 UTF-8：{exc}") from exc
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f"{path}: 不是合法的 JSON：{exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"{path}: 顶层必须是 JSON 对象")
    document = cast("dict[str, JsonValue]", parsed)
    try:
        document_version(document, where=str(path))
    except ConfigFileError as exc:
        raise ConfigError(str(exc)) from exc
    return _normalize_settings(document, where=str(path))


_FLAT_PROVIDER_KEYS = frozenset(
    {
        "base_url",
        "apikey",
        "api_key",
        "env_key",
        "api",
        "max_tokens_field",
        "cache_breakpoints",
    }
)
_FLAT_MODEL_KEYS = frozenset(
    {
        "context_window",
        "max_tokens",
        "input",
        "reasoning",
        "thinking_levels",
        "effort",
        "default_effort",
    }
)


def _normalize_settings(document: dict[str, JsonValue], *, where: str) -> dict[str, JsonValue]:
    """把 settings.json 的简写展开成统一的 providers 与 models 结构。

    同时接受三种写法：顶层扁平供应商、``providers`` 里带 ``models`` 数组的简写、
    以及完整的 ``providers`` 加 ``models`` 两张表。展开结果只保留最后一种形状，
    后续合并逻辑因此只有一条路径。
    """
    normalized = dict(document)
    normalized.pop("$schema", None)

    flat_present = bool(_FLAT_PROVIDER_KEYS & set(normalized)) or "model" in normalized
    if flat_present and "providers" in normalized:
        raise ConfigError(f"{where}: 扁平写法与 providers 二选一，不能同时出现")

    raw_models = normalized.get("models", {})
    if not isinstance(raw_models, dict):
        raise ConfigError(f'{where}: models 必须是 JSON 对象，键写成 "provider/模型 id"')
    models: dict[str, JsonValue] = dict(raw_models)

    if flat_present:
        provider: dict[str, JsonValue] = {"base_url": normalized.pop("base_url", None)}
        if provider["base_url"] is None:
            raise ConfigError(f"{where}: base_url 必填")
        for key in ("apikey", "api_key", "env_key", "api", "max_tokens_field", "cache_breakpoints"):
            if key in normalized:
                provider["api_key" if key == "apikey" else key] = normalized.pop(key)
        if "api_key" not in provider and "env_key" not in provider:
            raise ConfigError(f"{where}: api_key 或 env_key 至少要有一个")
        model_id = normalized.pop("model", None)
        if not isinstance(model_id, str) or not model_id.strip():
            raise ConfigError(f"{where}: model 必须是模型 id")
        model: dict[str, JsonValue] = {
            key: normalized.pop(key) for key in _FLAT_MODEL_KEYS if key in normalized
        }
        model.setdefault("context_window", DEFAULT_CUSTOM_CONTEXT_WINDOW)
        model.setdefault("max_tokens", DEFAULT_CUSTOM_MAX_TOKENS)
        normalized["providers"] = {"custom": provider}
        models[f"custom/{model_id.strip()}"] = model

    raw_providers = normalized.get("providers")
    if raw_providers is not None:
        if not isinstance(raw_providers, dict):
            raise ConfigError(f"{where}: providers 必须是 JSON 对象")
        providers: dict[str, JsonValue] = {}
        for provider_id, raw_entry in raw_providers.items():
            if not isinstance(raw_entry, dict):
                raise ConfigError(f"{where}: providers.{provider_id} 必须是 JSON 对象")
            entry = dict(raw_entry)
            if "apikey" in entry:
                entry["api_key"] = entry.pop("apikey")
            if "models" in entry:
                model_ids = entry.pop("models")
                if not isinstance(model_ids, list) or not model_ids:
                    raise ConfigError(
                        f"{where}: providers.{provider_id}.models 必须是非空的模型 id 数组"
                    )
                context_window = entry.pop("context_window", DEFAULT_CUSTOM_CONTEXT_WINDOW)
                max_tokens = entry.pop("max_tokens", DEFAULT_CUSTOM_MAX_TOKENS)
                for index, model_id in enumerate(model_ids):
                    if not isinstance(model_id, str) or not model_id.strip():
                        raise ConfigError(
                            f"{where}: providers.{provider_id}.models[{index}] 必须是非空字符串"
                        )
                    model_defaults: dict[str, JsonValue] = {}
                    if context_window is not None:
                        model_defaults["context_window"] = context_window
                    if max_tokens is not None:
                        model_defaults["max_tokens"] = max_tokens
                    spec = f"{provider_id}/{model_id.strip()}"
                    explicit = models.get(spec)
                    if explicit is not None and not isinstance(explicit, dict):
                        raise ConfigError(f"{where}: models.{spec} 必须是 JSON 对象")
                    existing_model = cast("dict[str, JsonValue]", explicit or {})
                    models[spec] = {**model_defaults, **existing_model}
                if "api_key" not in entry and "env_key" not in entry:
                    raise ConfigError(
                        f"{where}: providers.{provider_id} 的 api_key 或 env_key 至少要有一个"
                    )
            providers[provider_id] = entry
        normalized["providers"] = providers

    normalized["models"] = models
    return normalized


def _merge_document(
    document: Mapping[str, JsonValue],
    *,
    where: str,
    providers: dict[str, _ProviderDraft],
    models: dict[tuple[str, str], _ModelDraft],
    defaults: _Defaults,
    retry: RetrySettings,
    compaction: CompactionSettings,
    statusline: StatuslineSettings,
    permission: PermissionSettings,
    sandbox: SandboxSettings,
    checkpoint: CheckpointSettings,
    subagents: SubagentSettings,
    web: WebSettings,
    lsp: dict[str, _LspDraft],
    verify: _VerifyDraft,
    formatting: _FormatDraft,
    instructions: list[str],
    observability: ObservabilitySettings,
    mcp: McpSettings,
    memory: MemorySettings,
    permission_trusted: bool = True,
    permission_scope: RuleScope = "global",
    permission_source: str = "",
    allow_remote_key: bool = False,
) -> tuple[
    RetrySettings,
    CompactionSettings,
    PermissionSettings,
    SandboxSettings,
    CheckpointSettings,
    SubagentSettings,
    WebSettings,
    ObservabilitySettings,
    StatuslineSettings,
    McpSettings,
    MemorySettings,
]:
    """把一份文件并进草稿，返回它带来的各项设置。"""
    unknown = sorted(set(document) - _TOP_LEVEL_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: 未知的配置项 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_TOP_LEVEL_KEYS))}）"
        )

    raw_providers = document.get("providers")
    if raw_providers is not None:
        if not isinstance(raw_providers, dict):
            raise ConfigError(f"{where}: providers 必须是 JSON 对象")
        for provider_id, raw in raw_providers.items():
            _merge_provider(
                provider_id,
                raw,
                where=where,
                providers=providers,
                allow_remote_key=allow_remote_key,
            )

    raw_models = document.get("models")
    if raw_models is not None:
        if not isinstance(raw_models, dict):
            raise ConfigError(
                f'{where}: models 必须是 JSON 对象，键写成 "provider/模型 id"'
                '（例如 "deepseek/deepseek-flash": {...}）'
            )
        for spec, raw in raw_models.items():
            _merge_model(spec, raw, where=where, models=models)

    if "default_model" in document:
        defaults.model = _non_empty_text(document["default_model"], where=f"{where}: default_model")
        defaults.model_source = where
    legacy_thinking: ModelThinkingLevel | None = None
    if "default_thinking" in document:
        legacy_thinking = _as_thinking_level(
            document["default_thinking"], where=f"{where}: default_thinking"
        )
        defaults.thinking = legacy_thinking
        defaults.thinking_source = where
    if "effortLevel" in document:
        defaults.effort = _as_effort(document["effortLevel"], where=f"{where}: effortLevel")
        defaults.effort_source = where
    elif legacy_thinking is not None:
        # 旧字段继续可用；同一份文件里 effortLevel 存在时它优先。
        defaults.effort = legacy_thinking
        defaults.effort_source = where

    if "instructions" in document:
        raw_instructions = document["instructions"]
        if not isinstance(raw_instructions, list):
            raise ConfigError(f"{where}: instructions 必须是字符串数组")
        parsed = [
            _non_empty_text(value, where=f"{where}: instructions[{index}]")
            for index, value in enumerate(raw_instructions)
        ]
        # 数组整体替换：拼两层清单会让"删掉一条规则"写不出来。
        instructions.clear()
        instructions.extend(parsed)

    _merge_lsp(document, where=where, lsp=lsp)
    _merge_verify(document, where=where, verify=verify)
    _merge_format(document, where=where, formatting=formatting)
    try:
        merged_mcp = parse_mcp_settings(document.get("mcp"), where=f"{where}: mcp", base=mcp)
        merged_memory = parse_memory_settings(
            document.get("memory"), where=f"{where}: memory", base=memory
        )
    except SettingsError as exc:
        raise ConfigError(str(exc)) from exc

    return (
        _merge_retry(document, where=where, retry=retry),
        _merge_compaction(document, where=where, compaction=compaction),
        _merge_permission(
            document,
            where=where,
            permission=permission,
            trusted=permission_trusted,
            scope=permission_scope,
            source=permission_source,
        ),
        _merge_sandbox(document, where=where, sandbox=sandbox),
        _merge_checkpoint(document, where=where, checkpoint=checkpoint),
        _merge_subagents(document, where=where, subagents=subagents),
        _merge_web(document, where=where, web=web),
        _merge_observability(document, where=where, settings=observability),
        _merge_statusline(document, where=where, settings=statusline),
        merged_mcp,
        merged_memory,
    )


def _merge_subagents(
    document: Mapping[str, JsonValue], *, where: str, subagents: SubagentSettings
) -> SubagentSettings:
    """``agents``：嵌套深度、后台并发与超时。逐字段覆盖，取值越界报错。"""
    raw = document.get("agents", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: agents 必须是 JSON 对象")
    unknown = sorted(set(raw) - _AGENTS_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: agents 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_AGENTS_KEYS))}）"
        )
    spot = f"{where}: agents"
    max_depth = subagents.max_depth
    max_background = subagents.max_background
    max_concurrent = subagents.max_concurrent
    timeout_seconds = subagents.timeout_seconds
    if "max_depth" in raw:
        value = raw["max_depth"]
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not 1 <= value <= MAX_ALLOWED_DEPTH
        ):
            raise ConfigError(
                f"{spot}.max_depth: 只能是 1 或 {MAX_ALLOWED_DEPTH}（禁止无限嵌套），收到 {value!r}"
            )
        max_depth = value
    if "max_background" in raw:
        max_background = _positive_int(raw["max_background"], where=f"{spot}.max_background")
    if "max_concurrent" in raw:
        max_concurrent = _positive_int(raw["max_concurrent"], where=f"{spot}.max_concurrent")
    if "timeout_seconds" in raw:
        timeout_seconds = _as_positive_float(
            raw["timeout_seconds"], where=f"{spot}.timeout_seconds"
        )
    return SubagentSettings(
        max_depth=max_depth,
        max_background=max_background,
        max_concurrent=max_concurrent,
        timeout_seconds=timeout_seconds,
    )


def _merge_statusline(
    document: Mapping[str, JsonValue], *, where: str, settings: StatuslineSettings
) -> StatuslineSettings:
    """``statusline``：字段清单整体替换，未知字段在启动阶段报错。"""
    raw = document.get("statusline")
    if raw is None:
        return settings
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: statusline 必须是 JSON 对象")
    unknown = sorted(set(raw) - _STATUSLINE_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: statusline 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_STATUSLINE_KEYS))}）"
        )
    fields = raw.get("fields")
    if fields is None:
        return settings
    if not isinstance(fields, list) or any(not isinstance(name, str) for name in fields):
        raise ConfigError(f"{where}: statusline.fields 必须是字符串数组")
    raw_names = cast("list[str]", fields)
    if any(not name for name in raw_names):
        raise ConfigError(f"{where}: statusline.fields 里的字段名不能为空")
    names = tuple(raw_names)
    if not names:
        raise ConfigError(f"{where}: statusline.fields 至少要有一个字段")
    unknown_fields = [name for name in names if name not in STATUS_FIELD_KEYS]
    if unknown_fields:
        raise ConfigError(
            f"{where}: 未知的状态栏字段 {', '.join(unknown_fields)}"
            f"（可用: {', '.join(sorted(STATUS_FIELD_KEYS))}）"
        )
    duplicates = [name for name in dict.fromkeys(names) if names.count(name) > 1]
    if duplicates:
        raise ConfigError(f"{where}: 状态栏字段不能重复：{', '.join(duplicates)}")
    return StatuslineSettings(fields=names)


def _merge_web(document: Mapping[str, JsonValue], *, where: str, web: WebSettings) -> WebSettings:
    """``web``：搜索来源、抓取上限、缓存与私网开关。逐字段覆盖。"""
    raw = document.get("web", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: web 必须是 JSON 对象")
    unknown = sorted(set(raw) - _WEB_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: web 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_WEB_KEYS))}）"
        )
    spot = f"{where}: web"
    enabled = web.enabled
    provider = web.search_provider
    max_results = web.search_max_results
    endpoint = web.search_endpoint
    fetch_max_chars = web.fetch_max_chars
    ttl = web.cache_ttl_seconds
    max_entries = web.cache_max_entries
    timeout = web.timeout_seconds
    allow_private = web.allow_private_hosts
    user_agent = web.user_agent

    if "enabled" in raw:
        enabled = _as_bool(raw["enabled"], where=f"{spot}.enabled")
    if "search_provider" in raw:
        value = raw["search_provider"]
        if not isinstance(value, str) or value not in SEARCH_PROVIDERS:
            raise ConfigError(
                f"{spot}.search_provider: 只支持 {', '.join(SEARCH_PROVIDERS)}，收到 {value!r}"
            )
        provider = value
    if "search_max_results" in raw:
        max_results = _positive_int(raw["search_max_results"], where=f"{spot}.search_max_results")
        if max_results > MAX_SEARCH_RESULTS:
            raise ConfigError(f"{spot}.search_max_results: 上限是 {MAX_SEARCH_RESULTS}")
    if "search_endpoint" in raw:
        value = raw["search_endpoint"]
        if not isinstance(value, str):
            raise ConfigError(f"{spot}.search_endpoint: 必须是字符串")
        endpoint = _non_empty_text(value, where=f"{spot}.search_endpoint")
    if "fetch_max_chars" in raw:
        fetch_max_chars = _positive_int(raw["fetch_max_chars"], where=f"{spot}.fetch_max_chars")
        if fetch_max_chars > MAX_FETCH_CHARS:
            raise ConfigError(f"{spot}.fetch_max_chars: 上限是 {MAX_FETCH_CHARS}")
    if "cache_ttl_seconds" in raw:
        ttl = _as_positive_float(raw["cache_ttl_seconds"], where=f"{spot}.cache_ttl_seconds")
    if "cache_max_entries" in raw:
        max_entries = _positive_int(raw["cache_max_entries"], where=f"{spot}.cache_max_entries")
    if "timeout_seconds" in raw:
        timeout = _as_positive_float(raw["timeout_seconds"], where=f"{spot}.timeout_seconds")
    if "allow_private_hosts" in raw:
        allow_private = _as_bool(raw["allow_private_hosts"], where=f"{spot}.allow_private_hosts")
    if "user_agent" in raw:
        user_agent = _non_empty_text(raw["user_agent"], where=f"{spot}.user_agent")

    return WebSettings(
        enabled=enabled,
        search_provider=provider,
        search_max_results=max_results,
        search_endpoint=endpoint,
        fetch_max_chars=fetch_max_chars,
        cache_ttl_seconds=ttl,
        cache_max_entries=max_entries,
        timeout_seconds=timeout,
        allow_private_hosts=allow_private,
        user_agent=user_agent,
    )


def _merge_lsp(document: Mapping[str, JsonValue], *, where: str, lsp: dict[str, _LspDraft]) -> None:
    """``lsp.<name>``：一台语言服务器一段。同名的后写覆盖前写的字段。

    数组字段（``command`` / ``extensions`` / ``root_markers``）整体替换；两张表
    （``env`` 与 ``initialization_options``）按键合并，这样加一个环境变量不必重抄全部。
    顺序即路由优先级，所以草稿用插入有序的 dict 存。
    """
    raw = document.get("lsp", {})
    if not isinstance(raw, dict):
        raise ConfigError(f'{where}: lsp 必须是 JSON 对象，键是服务器名（例如 "python"）')
    for name, value in raw.items():
        spot = f"{where}: lsp.{name}"
        if not name.strip():
            raise ConfigError(f"{where}: lsp 下的服务器名不能为空")
        if not isinstance(value, dict):
            raise ConfigError(f"{spot}: 必须是 JSON 对象")
        unknown = sorted(set(value) - _LSP_KEYS)
        if unknown:
            raise ConfigError(
                f"{spot}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_LSP_KEYS))}）"
            )
        draft = lsp.get(name)
        if draft is None:
            draft = _LspDraft(name=name, source=where)
            lsp[name] = draft
        else:
            draft.source = where
        if "command" in value:
            draft.command = _as_argv(value["command"], where=f"{spot}.command")
        if "extensions" in value:
            draft.extensions = merge_extensions(
                _as_string_list(value["extensions"], where=f"{spot}.extensions")
            )
        if "language_id" in value:
            draft.language_id = _non_empty_text(value["language_id"], where=f"{spot}.language_id")
        if "root_markers" in value:
            draft.root_markers = _as_string_list(
                value["root_markers"], where=f"{spot}.root_markers"
            )
        if "initialization_options" in value:
            options = _as_mapping(
                value["initialization_options"], where=f"{spot}.initialization_options"
            )
            draft.initialization_options = {**(draft.initialization_options or {}), **options}
        if "env" in value:
            env = _as_string_mapping(value["env"], where=f"{spot}.env")
            draft.env = {**(draft.env or {}), **env}
        if "timeout_seconds" in value:
            draft.timeout_seconds = _as_positive_float(
                value["timeout_seconds"], where=f"{spot}.timeout_seconds"
            )
        if "enabled" in value:
            draft.enabled = _as_bool(value["enabled"], where=f"{spot}.enabled")


def _merge_verify(document: Mapping[str, JsonValue], *, where: str, verify: _VerifyDraft) -> None:
    """``verify`` 与 ``verify.commands``。命令数组整体替换。"""
    raw = document.get("verify", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: verify 必须是 JSON 对象")
    unknown = sorted(set(raw) - _VERIFY_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: verify 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_VERIFY_KEYS))}）"
        )
    spot = f"{where}: verify"
    if "enabled" in raw:
        verify.enabled = _as_bool(raw["enabled"], where=f"{spot}.enabled")
    if "timeout_seconds" in raw:
        verify.timeout_seconds = _as_positive_float(
            raw["timeout_seconds"], where=f"{spot}.timeout_seconds"
        )
    if "fail_fast" in raw:
        verify.fail_fast = _as_bool(raw["fail_fast"], where=f"{spot}.fail_fast")
    if "max_consecutive_failures" in raw:
        verify.max_consecutive_failures = _positive_int(
            raw["max_consecutive_failures"], where=f"{spot}.max_consecutive_failures"
        )
    if "commands" in raw:
        items = raw["commands"]
        if not isinstance(items, list):
            raise ConfigError(
                f"{spot}.commands: 必须是数组，每条是对象（字段 name / command / timeout_seconds）"
            )
        commands: list[VerifyCommand] = []
        for index, item in enumerate(items, start=1):
            commands.append(
                _verify_command(item, where=f"{spot}.commands[{index - 1}]", position=index)
            )
        names = [command.name for command in commands]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            raise ConfigError(f"{spot}.commands: 命令名重复 {', '.join(duplicates)}")
        verify.commands = tuple(commands)


def _verify_command(value: JsonValue, *, where: str, position: int) -> VerifyCommand:
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: 必须是 JSON 对象")
    unknown = sorted(set(value) - _VERIFY_COMMAND_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: 未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_VERIFY_COMMAND_KEYS))}）"
        )
    command = _non_empty_text(value.get("command"), where=f"{where}.command")
    raw_name = value.get("name")
    # 没写名字时用序号：``step-2`` 比 "第二条命令" 更适合出现在一行摘要里。
    name = (
        f"step-{position}" if raw_name is None else _non_empty_text(raw_name, where=f"{where}.name")
    )
    timeout = (
        None
        if value.get("timeout_seconds") is None
        else _as_positive_float(value["timeout_seconds"], where=f"{where}.timeout_seconds")
    )
    return VerifyCommand(name=name, command=command, timeout_seconds=timeout)


def _merge_format(
    document: Mapping[str, JsonValue], *, where: str, formatting: _FormatDraft
) -> None:
    """``format`` 与 ``format.commands``。命令表按扩展名逐键合并。"""
    raw = document.get("format", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: format 必须是 JSON 对象")
    unknown = sorted(set(raw) - _FORMAT_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: format 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_FORMAT_KEYS))}）"
        )
    spot = f"{where}: format"
    if "enabled" in raw:
        formatting.enabled = _as_bool(raw["enabled"], where=f"{spot}.enabled")
    if "timeout_seconds" in raw:
        formatting.timeout_seconds = _as_positive_float(
            raw["timeout_seconds"], where=f"{spot}.timeout_seconds"
        )
    commands = raw.get("commands")
    if commands is None:
        return
    if not isinstance(commands, dict):
        raise ConfigError(f'{spot}.commands: 必须是 JSON 对象，键是扩展名（例如 ".py": [...]）')
    for extension, value in commands.items():
        key = normalize_extension(extension)
        if not key:
            raise ConfigError(f"{spot}.commands: 扩展名不能为空")
        argv = _as_argv(value, where=f'{spot}.commands."{extension}"')
        if not any(PATH_PLACEHOLDER in token for token in argv):
            raise ConfigError(
                f'{spot}.commands."{extension}": 命令必须包含 {PATH_PLACEHOLDER} 占位符'
                '（例如 ["ruff", "format", "{path}"]）'
            )
        formatting.commands[key] = argv


def _merge_observability(
    document: Mapping[str, JsonValue], *, where: str, settings: ObservabilitySettings
) -> ObservabilitySettings:
    """``observability``：开关、日志级别与格式、OTel 导出开关。逐字段覆盖。"""
    raw = document.get("observability", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: observability 必须是 JSON 对象")
    unknown = sorted(set(raw) - _OBSERVABILITY_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: observability 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_OBSERVABILITY_KEYS))}）"
        )
    spot = f"{where}: observability"
    enabled = settings.enabled
    log_level = settings.log_level
    log_format = settings.log_format
    otel_enabled = settings.otel_enabled
    export_jsonl = settings.export_jsonl
    if "enabled" in raw:
        enabled = _as_bool(raw["enabled"], where=f"{spot}.enabled")
    if "log_level" in raw:
        level = _non_empty_text(raw["log_level"], where=f"{spot}.log_level").upper()
        if level not in LOG_LEVELS:
            raise ConfigError(
                f"{spot}.log_level: 未知级别 {level}（可用: {', '.join(LOG_LEVELS)}）"
            )
        log_level = level
    if "log_format" in raw:
        fmt = _non_empty_text(raw["log_format"], where=f"{spot}.log_format").lower()
        if fmt not in LOG_FORMATS:
            raise ConfigError(
                f"{spot}.log_format: 未知格式 {fmt}（可用: {', '.join(LOG_FORMATS)}）"
            )
        log_format = cast("LogFormat", fmt)
    if "otel_enabled" in raw:
        otel_enabled = _as_bool(raw["otel_enabled"], where=f"{spot}.otel_enabled")
    if "export_jsonl" in raw:
        export_jsonl = _non_empty_text(raw["export_jsonl"], where=f"{spot}.export_jsonl")
    return ObservabilitySettings(
        enabled=enabled,
        log_level=log_level,
        log_format=log_format,
        otel_enabled=otel_enabled,
        export_jsonl=export_jsonl,
    )


def _merge_checkpoint(
    document: Mapping[str, JsonValue], *, where: str, checkpoint: CheckpointSettings
) -> CheckpointSettings:
    """``[checkpoint]``：一个开关、一个上限与一张排除表。数组整体替换。"""
    raw = document.get("checkpoint", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: checkpoint 必须是 JSON 对象")
    unknown = sorted(set(raw) - _CHECKPOINT_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: checkpoint 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_CHECKPOINT_KEYS))}）"
        )
    spot = f"{where}: checkpoint"
    enabled = checkpoint.enabled
    max_file_bytes = checkpoint.max_file_bytes
    exclude = checkpoint.exclude
    if "enabled" in raw:
        enabled = _as_bool(raw["enabled"], where=f"{spot}.enabled")
    if "max_file_bytes" in raw:
        max_file_bytes = _positive_int(raw["max_file_bytes"], where=f"{spot}.max_file_bytes")
    if "exclude" in raw:
        exclude = _as_string_list(raw["exclude"], where=f"{spot}.exclude")
    return CheckpointSettings(enabled=enabled, max_file_bytes=max_file_bytes, exclude=exclude)


def _merge_sandbox(
    document: Mapping[str, JsonValue], *, where: str, sandbox: SandboxSettings
) -> SandboxSettings:
    """``sandbox`` 的标量与四个数组。数组整体替换，标量逐字段覆盖。

    数组为什么整体替换：``allow_domains`` 想「删掉一条」时，拼接语义会让它删不掉；
    而域名的合并已经在 :meth:`SandboxSettings.network_policy` 里做（模型域名自动并入）。
    """
    raw = document.get("sandbox", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: sandbox 必须是 JSON 对象")
    unknown = sorted(set(raw) - _SANDBOX_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: sandbox 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_SANDBOX_KEYS))}）"
        )
    spot = f"{where}: sandbox"
    mode = sandbox.mode
    backend = sandbox.backend
    network = sandbox.network
    read = sandbox.read
    allow_domains = sandbox.allow_domains
    deny_domains = sandbox.deny_domains
    writable_paths = sandbox.writable_paths
    readable_paths = sandbox.readable_paths
    deny_read_paths = sandbox.deny_read_paths
    executable = sandbox.executable

    if "mode" in raw:
        mode = _as_sandbox_mode(raw["mode"], where=f"{spot}.mode")
    if "backend" in raw:
        backend = _as_backend_name(raw["backend"], where=f"{spot}.backend")
    if "network" in raw:
        network = _as_network_mode(raw["network"], where=f"{spot}.network")
    if "read" in raw:
        read = _as_read_scope(raw["read"], where=f"{spot}.read")
    if "allow_domains" in raw:
        allow_domains = _as_string_list(raw["allow_domains"], where=f"{spot}.allow_domains")
    if "deny_domains" in raw:
        deny_domains = _as_string_list(raw["deny_domains"], where=f"{spot}.deny_domains")
    if "writable_paths" in raw:
        writable_paths = _as_string_list(raw["writable_paths"], where=f"{spot}.writable_paths")
    if "readable_paths" in raw:
        readable_paths = _as_string_list(raw["readable_paths"], where=f"{spot}.readable_paths")
    if "deny_read_paths" in raw:
        deny_read_paths = _as_string_list(raw["deny_read_paths"], where=f"{spot}.deny_read_paths")
    if "executable" in raw:
        executable = _non_empty_text(raw["executable"], where=f"{spot}.executable")

    if mode == "network-only" and network == "allow":
        raise ConfigError(
            f'{spot}: mode = "network-only" 必须有网络策略，不能配 network = "allow"'
            '（那样沙箱什么都不做；要关闭沙箱请写 mode = "off"）'
        )
    return SandboxSettings(
        mode=mode,
        backend=backend,
        network=network,
        read=read,
        allow_domains=allow_domains,
        deny_domains=deny_domains,
        writable_paths=writable_paths,
        readable_paths=readable_paths,
        deny_read_paths=deny_read_paths,
        executable=executable,
    )


def _merge_permission(
    document: Mapping[str, JsonValue],
    *,
    where: str,
    permission: PermissionSettings,
    trusted: bool = True,
    scope: RuleScope = "global",
    source: str = "",
) -> PermissionSettings:
    """``permission`` 的标量与三张规则列表；规则按文本累加，不整体替换。

    ``trusted=False`` 时只接受 deny 规则，``default``、``mode`` 与超时沿用已有值：
    未信任的项目不能放宽权限。
    """
    raw = document.get("permission", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: permission 必须是 JSON 对象")
    unknown = sorted(set(raw) - _PERMISSION_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: permission 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_PERMISSION_KEYS))}）"
        )
    spot = f"{where}: permission"
    default = permission.default
    mode = permission.mode
    restriction = permission.restriction
    timeout = permission.approval_timeout_seconds
    reviewer = permission.reviewer
    if "default" in raw:
        parsed_default = _as_permission_action(raw["default"], where=f"{spot}.default")
        if trusted:
            default = parsed_default
    if "mode" in raw:
        parsed_mode, legacy_restriction = _as_permission_mode(raw["mode"], where=f"{spot}.mode")
        if trusted:
            mode = parsed_mode
            if legacy_restriction is not None:
                restriction = legacy_restriction
    if "restriction" in raw:
        parsed_restriction = _as_permission_restriction(
            raw["restriction"], where=f"{spot}.restriction"
        )
        if trusted:
            restriction = parsed_restriction
    if "approval_timeout_seconds" in raw:
        parsed_timeout = _as_positive_float(
            raw["approval_timeout_seconds"], where=f"{spot}.approval_timeout_seconds"
        )
        if trusted:
            timeout = parsed_timeout
    if "reviewer" in raw:
        parsed_reviewer = _parse_reviewer_settings(
            raw["reviewer"], where=f"{spot}.reviewer", base=reviewer
        )
        if trusted:
            reviewer = parsed_reviewer

    new_rules: list[ScopedRule] = []
    for effect in ("allow", "ask", "deny"):
        value = raw.get(effect)
        if value is None:
            continue
        if not isinstance(value, list):
            raise ConfigError(f"{spot}.{effect} 必须是字符串数组")
        for index, item in enumerate(cast("list[object]", value)):
            where = f"{spot}.{effect}[{index}]"
            if not isinstance(item, str):
                raise ConfigError(f"{where} 必须是字符串")
            try:
                parsed = parse_rule(item)
                rule = parsed.to_scoped(effect, scope, source)
            except PermissionRuleError as exc:
                raise ConfigError(f"{where}: {exc}") from exc
            if not trusted and effect != "deny":
                continue
            new_rules.append(rule)
    return PermissionSettings(
        default=default,
        mode=mode,
        restriction=restriction,
        approval_timeout_seconds=timeout,
        tools=permission.tools,
        bash=permission.bash,
        paths=permission.paths,
        domains=permission.domains,
        rules=_replace_rules(permission.rules, new_rules),
        project_trusted=permission.project_trusted,
        reviewer=reviewer,
    )


def _merge_rule_file(settings: PermissionSettings, rule_file: RuleFile) -> PermissionSettings:
    """把一份运行时规则文件并进设置。文件没有 ``mode`` 时保留已有模式。"""
    mode = rule_file.mode if rule_file.mode is not None else settings.mode
    restriction = (
        rule_file.restriction if rule_file.restriction is not None else settings.restriction
    )
    return replace(
        settings,
        mode=mode,
        restriction=restriction,
        rules=_replace_rules(settings.rules, rule_file.rules),
    )


def _replace_rules(
    existing: tuple[ScopedRule, ...], incoming: Sequence[ScopedRule]
) -> tuple[ScopedRule, ...]:
    """同一 ``(table, pattern, effect, scope, tool, param)`` 只保留最后一条。"""
    merged = list(existing)
    for rule in incoming:
        merged = [
            item
            for item in merged
            if (item.table, item.pattern, item.effect, item.scope, item.tool, item.param)
            != (rule.table, rule.pattern, rule.effect, rule.scope, rule.tool, rule.param)
        ]
        merged.append(rule)
    return tuple(merged)


def _merge_compaction(
    document: Mapping[str, JsonValue], *, where: str, compaction: CompactionSettings
) -> CompactionSettings:
    """``compaction`` 逐字段覆盖。"""
    raw = document.get("compaction", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: compaction 必须是 JSON 对象")
    unknown = sorted(set(raw) - _COMPACTION_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: compaction 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_COMPACTION_KEYS))}）"
        )
    pool = f"{where}: compaction"
    enabled = compaction.enabled
    reserve_tokens = compaction.reserve_tokens
    keep_recent_tokens = compaction.keep_recent_tokens
    tool_results = compaction.tool_results
    if "enabled" in raw:
        enabled = _as_bool(raw["enabled"], where=f"{pool}.enabled")
    if "reserve_tokens" in raw:
        reserve_tokens = _positive_int(raw["reserve_tokens"], where=f"{pool}.reserve_tokens")
    if "keep_recent_tokens" in raw:
        keep_recent_tokens = _positive_int(
            raw["keep_recent_tokens"], where=f"{pool}.keep_recent_tokens"
        )
    if "tool_results" in raw:
        tool_results = _merge_tool_result_cleanup(raw["tool_results"], where=f"{pool}.tool_results")
    return CompactionSettings(
        enabled=enabled,
        reserve_tokens=reserve_tokens,
        keep_recent_tokens=keep_recent_tokens,
        tool_results=tool_results,
    )


def _merge_tool_result_cleanup(raw: JsonValue, *, where: str) -> ToolResultCleanupSettings:
    """``compaction.tool_results`` 逐字段覆盖。"""
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: 必须是 JSON 对象")
    unknown = sorted(set(raw) - _TOOL_RESULT_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: 未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_TOOL_RESULT_KEYS))}）"
        )
    enabled = DEFAULT_TOOL_RESULT_CLEANUP.enabled
    keep_recent = DEFAULT_TOOL_RESULT_CLEANUP.keep_recent
    min_chars = DEFAULT_TOOL_RESULT_CLEANUP.min_chars
    trigger_ratio = DEFAULT_TOOL_RESULT_CLEANUP.trigger_ratio
    if "enabled" in raw:
        enabled = _as_bool(raw["enabled"], where=f"{where}.enabled")
    if "keep_recent" in raw:
        keep_recent = _non_negative_int(raw["keep_recent"], where=f"{where}.keep_recent")
    if "min_chars" in raw:
        min_chars = _non_negative_int(raw["min_chars"], where=f"{where}.min_chars")
    if "trigger_ratio" in raw:
        trigger_ratio = _as_ratio(raw["trigger_ratio"], where=f"{where}.trigger_ratio")
    return ToolResultCleanupSettings(
        enabled=enabled,
        keep_recent=keep_recent,
        min_chars=min_chars,
        trigger_ratio=trigger_ratio,
    )


def _merge_provider(
    provider_id: str,
    raw: JsonValue,
    *,
    where: str,
    providers: dict[str, _ProviderDraft],
    allow_remote_key: bool = False,
) -> None:
    spot = f"{where}: providers.{provider_id}"
    if not provider_id:
        raise ConfigError(f"{where}: provider 名不能为空")
    if provider_id == "faux":
        raise ConfigError(
            f"{spot}: faux 是测试专用 provider，由 --script 现场注册，不能在配置里声明"
        )
    if not isinstance(raw, dict):
        raise ConfigError(f"{spot}: 必须是 JSON 对象")

    unknown = sorted(set(raw) - _PROVIDER_KEYS)
    if unknown:
        hint = ""
        if "models" in unknown:
            hint = '；模型现在写在独立的 models["provider/模型 id"] 对象里'
        raise ConfigError(
            f"{spot}: 未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_PROVIDER_KEYS))}）{hint}"
        )

    draft = providers.get(provider_id)
    if draft is None:
        draft = _ProviderDraft(source=where)
        providers[provider_id] = draft
    elif _PROVIDER_KEYS & set(raw):
        # 有字段被这份文件改写过，构建期的错误就该指到这里。
        draft.source = where

    if "base_url" in raw:
        draft.base_url = _non_empty_text(raw["base_url"], where=f"{spot}.base_url")
    if "env_key" in raw:
        draft.env_key = _non_empty_text(raw["env_key"], where=f"{spot}.env_key")
    if "api_key" in raw:
        draft.api_key = _non_empty_text(raw["api_key"], where=f"{spot}.api_key")
        draft.api_key_source = where
        draft.allow_remote_key = allow_remote_key
    if "api" in raw:
        name = _non_empty_text(raw["api"], where=f"{spot}.api")
        api = _MODEL_API_BY_NAME.get(name)
        if api is None:
            raise ConfigError(f"{spot}.api: 只支持 {', '.join(_MODEL_API_BY_NAME)}，收到 {name!r}")
        draft.api = api
    if "max_tokens_field" in raw:
        draft.max_tokens_field = _as_max_tokens_field(
            raw["max_tokens_field"], where=f"{spot}.max_tokens_field"
        )
    if "cache_breakpoints" in raw:
        draft.cache_breakpoints = _as_cache_breakpoints(
            raw["cache_breakpoints"], where=f"{spot}.cache_breakpoints"
        )
    if "discover" in raw:
        draft.discover = _as_bool(raw["discover"], where=f"{spot}.discover")
    if "discover_context_window" in raw:
        draft.discover_context_window = _positive_int(
            raw["discover_context_window"], where=f"{spot}.discover_context_window"
        )
    if "discover_max_tokens" in raw:
        draft.discover_max_tokens = _positive_int(
            raw["discover_max_tokens"], where=f"{spot}.discover_max_tokens"
        )


def _merge_model(
    spec: str, raw: JsonValue, *, where: str, models: dict[tuple[str, str], _ModelDraft]
) -> None:
    provider_id, separator, model_id = spec.partition("/")
    if not separator or not provider_id or not model_id:
        raise ConfigError(
            f'{where}: 模型键要写成 "provider/模型 id"，收到 {spec!r}'
            '（例如 "deepseek/deepseek-flash": {...}）'
        )
    spot = f'{where}: models."{spec}"'
    if not isinstance(raw, dict):
        raise ConfigError(f"{spot}: 必须是 JSON 对象")
    unknown = sorted(set(raw) - _MODEL_KEYS)
    if unknown:
        raise ConfigError(
            f"{spot}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_MODEL_KEYS))}）"
        )

    key = (provider_id, model_id)
    draft = models.get(key)
    if draft is None:
        draft = _ModelDraft(provider_id=provider_id, id=model_id, source=where)
        models[key] = draft
    else:
        draft.source = where

    if "name" in raw:
        draft.name = _non_empty_text(raw["name"], where=f"{spot}.name")
    if "context_window" in raw:
        draft.context_window = _positive_int(raw["context_window"], where=f"{spot}.context_window")
    if "max_tokens" in raw:
        draft.max_tokens = _positive_int(raw["max_tokens"], where=f"{spot}.max_tokens")
    if "input" in raw:
        draft.input = _as_modalities(raw["input"], where=f"{spot}.input")
    if "reasoning" in raw:
        draft.reasoning = _as_bool(raw["reasoning"], where=f"{spot}.reasoning")
    if "thinking_levels" in raw:
        draft.thinking_levels = _as_thinking_levels(
            raw["thinking_levels"], where=f"{spot}.thinking_levels"
        )
    if "effort" in raw:
        draft.effort = _as_effort(raw["effort"], where=f"{spot}.effort")
        draft.effort_source = where
    if "default_effort" in raw:
        draft.default_effort = _as_thinking_level(
            raw["default_effort"], where=f"{spot}.default_effort"
        )
    for part in _COST_PARTS:
        field_name = f"cost_{part}"
        if field_name in raw:
            draft.cost[part] = _as_cost(raw[field_name], where=f"{spot}.{field_name}")


def _merge_retry(
    document: Mapping[str, JsonValue], *, where: str, retry: RetrySettings
) -> RetrySettings:
    """``retry`` 逐字段覆盖。写错的字段在装配之前就报错，不留到第一次请求失败。"""
    raw = document.get("retry", {})
    if not isinstance(raw, dict):
        raise ConfigError(f"{where}: retry 必须是 JSON 对象")
    unknown = sorted(set(raw) - _RETRY_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: retry 里的未知字段 {', '.join(unknown)}"
            f"（可用: {', '.join(sorted(_RETRY_KEYS))}）"
        )
    spot = f"{where}: retry"
    enabled = retry.enabled
    max_retries = retry.max_retries
    base_delay_ms = retry.base_delay_ms
    max_agent_delay_ms = retry.max_agent_delay_ms
    if "enabled" in raw:
        enabled = _as_bool(raw["enabled"], where=f"{spot}.enabled")
    if "max_retries" in raw:
        max_retries = _non_negative_int(raw["max_retries"], where=f"{spot}.max_retries")
    if "base_delay_ms" in raw:
        base_delay_ms = _non_negative_int(raw["base_delay_ms"], where=f"{spot}.base_delay_ms")
    if "max_agent_delay_ms" in raw:
        max_agent_delay_ms = _positive_int(
            raw["max_agent_delay_ms"], where=f"{spot}.max_agent_delay_ms"
        )
    return RetrySettings(
        enabled=enabled,
        max_retries=max_retries,
        base_delay_ms=base_delay_ms,
        max_agent_delay_ms=max_agent_delay_ms,
    )


# ----------------------------------------------------------------- 环境变量


def _apply_env(
    env: Mapping[str, str],
    *,
    defaults: _Defaults,
    retry: RetrySettings,
    compaction: CompactionSettings,
) -> tuple[_Defaults, RetrySettings, CompactionSettings, tuple[str, ...]]:
    """把环境变量压到文件之上。返回新值与生效的变量名。

    空字符串视为"没有设置"：``BRAID_MODEL=`` 这种写法在 shell 脚本里很常见，
    它表达的是"这次不覆盖"，而不是"默认模型叫空字符串"。
    """
    applied: list[str] = []

    raw_model = _env_text(env, ENV_MODEL)
    if raw_model is not None:
        defaults.model = raw_model
        defaults.model_source = f"环境变量 {ENV_MODEL}"
        applied.append(ENV_MODEL)

    raw_thinking = _env_text(env, ENV_THINKING)
    if raw_thinking is not None:
        selection = _as_effort(raw_thinking, where=f"环境变量 {ENV_THINKING}")
        defaults.env_effort = selection
        if selection != "auto":
            # ``default_thinking`` 只能存具体档位；``auto`` 继续读取文件里的值。
            defaults.thinking = selection
            defaults.thinking_source = f"环境变量 {ENV_THINKING}"
        applied.append(ENV_THINKING)

    raw_retry_enabled = _env_text(env, ENV_RETRY_ENABLED)
    if raw_retry_enabled is not None:
        retry = replace_retry(
            retry, enabled=_as_env_bool(raw_retry_enabled, where=f"环境变量 {ENV_RETRY_ENABLED}")
        )
        applied.append(ENV_RETRY_ENABLED)

    raw_max_retries = _env_text(env, ENV_RETRY_MAX_RETRIES)
    if raw_max_retries is not None:
        retry = replace_retry(
            retry,
            max_retries=_as_env_int(
                raw_max_retries, where=f"环境变量 {ENV_RETRY_MAX_RETRIES}", allow_zero=True
            ),
        )
        applied.append(ENV_RETRY_MAX_RETRIES)

    raw_base_delay = _env_text(env, ENV_RETRY_BASE_DELAY_MS)
    if raw_base_delay is not None:
        retry = replace_retry(
            retry,
            base_delay_ms=_as_env_int(
                raw_base_delay, where=f"环境变量 {ENV_RETRY_BASE_DELAY_MS}", allow_zero=True
            ),
        )
        applied.append(ENV_RETRY_BASE_DELAY_MS)

    raw_agent_delay = _env_text(env, ENV_RETRY_MAX_AGENT_DELAY_MS)
    if raw_agent_delay is not None:
        retry = replace_retry(
            retry,
            max_agent_delay_ms=_as_env_int(
                raw_agent_delay, where=f"环境变量 {ENV_RETRY_MAX_AGENT_DELAY_MS}", allow_zero=False
            ),
        )
        applied.append(ENV_RETRY_MAX_AGENT_DELAY_MS)

    raw_compaction_enabled = _env_text(env, ENV_COMPACTION_ENABLED)
    if raw_compaction_enabled is not None:
        compaction = replace_compaction(
            compaction,
            enabled=_as_env_bool(
                raw_compaction_enabled, where=f"环境变量 {ENV_COMPACTION_ENABLED}"
            ),
        )
        applied.append(ENV_COMPACTION_ENABLED)

    raw_reserve = _env_text(env, ENV_COMPACTION_RESERVE_TOKENS)
    if raw_reserve is not None:
        compaction = replace_compaction(
            compaction,
            reserve_tokens=_as_env_int(
                raw_reserve, where=f"环境变量 {ENV_COMPACTION_RESERVE_TOKENS}", allow_zero=False
            ),
        )
        applied.append(ENV_COMPACTION_RESERVE_TOKENS)

    raw_keep_recent = _env_text(env, ENV_COMPACTION_KEEP_RECENT_TOKENS)
    if raw_keep_recent is not None:
        compaction = replace_compaction(
            compaction,
            keep_recent_tokens=_as_env_int(
                raw_keep_recent,
                where=f"环境变量 {ENV_COMPACTION_KEEP_RECENT_TOKENS}",
                allow_zero=False,
            ),
        )
        applied.append(ENV_COMPACTION_KEEP_RECENT_TOKENS)

    return defaults, retry, compaction, tuple(applied)


def replace_retry(
    settings: RetrySettings,
    *,
    enabled: bool | None = None,
    max_retries: int | None = None,
    base_delay_ms: int | None = None,
    max_agent_delay_ms: int | None = None,
) -> RetrySettings:
    """按字段替换重试设置；``None`` 表示保留原值。"""
    return RetrySettings(
        enabled=settings.enabled if enabled is None else enabled,
        max_retries=settings.max_retries if max_retries is None else max_retries,
        base_delay_ms=settings.base_delay_ms if base_delay_ms is None else base_delay_ms,
        max_agent_delay_ms=(
            settings.max_agent_delay_ms if max_agent_delay_ms is None else max_agent_delay_ms
        ),
    )


def replace_compaction(
    settings: CompactionSettings,
    *,
    enabled: bool | None = None,
    reserve_tokens: int | None = None,
    keep_recent_tokens: int | None = None,
    tool_results: ToolResultCleanupSettings | None = None,
) -> CompactionSettings:
    """按字段替换压缩设置；``None`` 表示保留原值。"""
    return CompactionSettings(
        enabled=settings.enabled if enabled is None else enabled,
        reserve_tokens=settings.reserve_tokens if reserve_tokens is None else reserve_tokens,
        keep_recent_tokens=(
            settings.keep_recent_tokens if keep_recent_tokens is None else keep_recent_tokens
        ),
        tool_results=settings.tool_results if tool_results is None else tool_results,
    )


def replace_permission(
    settings: PermissionSettings,
    *,
    mode: PermissionMode | None = None,
    restriction: PermissionRestriction | None = None,
    project_trusted: bool | None = None,
) -> PermissionSettings:
    """按字段替换权限设置。``--permission-mode`` 只改模式，规则保持不动。"""
    return PermissionSettings(
        default=settings.default,
        mode=settings.mode if mode is None else mode,
        restriction=settings.restriction if restriction is None else restriction,
        approval_timeout_seconds=settings.approval_timeout_seconds,
        tools=settings.tools,
        bash=settings.bash,
        paths=settings.paths,
        domains=settings.domains,
        rules=settings.rules,
        project_trusted=(settings.project_trusted if project_trusted is None else project_trusted),
        reviewer=settings.reviewer,
    )


def merge_mcp_permissions(
    settings: PermissionSettings, rules: Mapping[str, PermissionAction]
) -> PermissionSettings:
    """把 MCP 服务器的调用策略并进权限设置。

    配置里已经写过的同名工具规则优先：服务器条目给的是默认值，用户为某个工具
    显式写下的 allow / ask / deny 覆盖它。没有现有规则时，先把四张规则表展开成
    带来源的规则，再加入 MCP 规则；否则 ``rules`` 一旦非空就会让兼容映射失效。
    """
    if not rules:
        return settings
    existing = settings.rules or tuple(_rules_from_tables(settings))
    taken = {(rule.table, rule.pattern, rule.scope) for rule in existing}
    incoming = [
        ScopedRule("tools", name, action, "global", "mcp", text=name)
        for name, action in rules.items()
        if ("tools", name, "global") not in taken
    ]
    tools = dict(settings.tools)
    for name, action in rules.items():
        tools.setdefault(name, action)
    return replace(
        settings,
        tools=MappingProxyType(tools),
        rules=_replace_rules(existing, incoming),
    )


def _rules_from_tables(settings: PermissionSettings) -> list[ScopedRule]:
    """把四张规则表展开成带来源的规则，来源记为 ``settings``。"""
    return [
        *(
            ScopedRule("tools", pattern, action, "global", "settings", text=pattern)
            for pattern, action in settings.tools.items()
        ),
        *(
            ScopedRule("bash", pattern, action, "global", "settings")
            for pattern, action in settings.bash.items()
        ),
        *(
            ScopedRule("paths", pattern, action, "global", "settings")
            for pattern, action in settings.paths.items()
        ),
        *(
            ScopedRule("domains", pattern, action, "global", "settings")
            for pattern, action in settings.domains.items()
        ),
    ]


def replace_sandbox(
    settings: SandboxSettings,
    *,
    mode: SandboxMode | None = None,
    allow_domains: Sequence[str] | None = None,
) -> SandboxSettings:
    """按字段替换沙箱设置。命令行只覆盖模式与额外放行的域名，其余读配置。"""
    merged_allow = settings.allow_domains
    if allow_domains is not None:
        merged_allow = (
            *settings.allow_domains,
            *(domain for domain in dedupe_domains(list(allow_domains))),
        )
    return SandboxSettings(
        mode=settings.mode if mode is None else mode,
        backend=settings.backend,
        network=settings.network,
        read=settings.read,
        allow_domains=merged_allow,
        deny_domains=settings.deny_domains,
        writable_paths=settings.writable_paths,
        readable_paths=settings.readable_paths,
        deny_read_paths=settings.deny_read_paths,
        executable=settings.executable,
    )


def _env_text(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None or not value.strip():
        return None
    return value.strip()


def _as_env_int(raw: str, *, where: str, allow_zero: bool) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{where}: 必须是整数，收到 {raw!r}") from exc
    if value < 0 or (value == 0 and not allow_zero):
        bound = "非负整数" if allow_zero else "正整数"
        raise ConfigError(f"{where}: 必须是{bound}，收到 {raw!r}")
    return value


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


def _as_bool(value: JsonValue, *, where: str) -> bool:
    """配置文件里的布尔字段。JSON 有真布尔类型，写成字符串一律报错。"""
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: 必须是 true 或 false，收到 {value!r}")
    return value


def _as_env_bool(raw: str, *, where: str) -> bool:
    """环境变量里的布尔字段。它只有字符串形态，所以另外认 1/0、yes/no、on/off。"""
    lowered = raw.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{where}: 只接受 true/false（或 1/0、yes/no、on/off），收到 {raw!r}")


def _as_ratio(value: JsonValue, *, where: str) -> float:
    """``(0, 1]`` 的比例。布尔值不算数字：``true`` 会被读成 1。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}: 必须是 0 到 1 之间的小数，收到 {value!r}")
    ratio = float(value)
    if not 0 < ratio <= 1:
        raise ConfigError(f"{where}: 必须大于 0 且不超过 1，收到 {value!r}")
    return ratio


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


def _as_cache_breakpoints(value: JsonValue, *, where: str) -> tuple[CacheAnchor, ...]:
    """缓存断点清单。空数组表示"这次不要断点"，比默认值少几个位置就用几个。"""
    if not isinstance(value, list):
        raise ConfigError(f'{where}: 必须是数组，例如 ["tools", "system"]')
    anchors: list[CacheAnchor] = []
    for item in value:
        anchor = _ANCHOR_BY_NAME.get(item) if isinstance(item, str) else None
        if anchor is None:
            raise ConfigError(f"{where}: 只支持 {'、'.join(_ANCHORS)}，收到 {item!r}")
        if anchor in anchors:
            raise ConfigError(f"{where}: {anchor} 重复了")
        anchors.append(anchor)
    return tuple(anchors)


def _as_thinking_level(value: JsonValue, *, where: str) -> ModelThinkingLevel:
    level = _THINKING_LEVEL_BY_NAME.get(value) if isinstance(value, str) else None
    if level is None:
        raise ConfigError(f"{where}: 只支持 {'、'.join(EXTENDED_THINKING_LEVELS)}，收到 {value!r}")
    return level


def _as_effort(value: JsonValue, *, where: str) -> EffortSelection:
    selection = _EFFORT_BY_NAME.get(value) if isinstance(value, str) else None
    if selection is None:
        available = ("auto", *EXTENDED_THINKING_LEVELS)
        raise ConfigError(f"{where}: 只支持 {'、'.join(available)}，收到 {value!r}")
    return selection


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


def _as_cost(value: JsonValue, *, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"{where}: 必须是非负数字（美元 / 百万 token）")
    if value < 0:
        raise ConfigError(f"{where}: 必须是非负数字（美元 / 百万 token）")
    return float(value)


def _as_permission_action(value: JsonValue, *, where: str) -> PermissionAction:
    if isinstance(value, str):
        action = _PERMISSION_ACTION_BY_NAME.get(value)
        if action is not None:
            return action
    raise ConfigError(f"{where}: 必须是 {', '.join(PERMISSION_ACTIONS)} 之一，收到 {value!r}")


def _as_permission_mode(
    value: JsonValue, *, where: str
) -> tuple[PermissionMode, PermissionRestriction | None]:
    """解析审批模式。旧模式名折成新模式与限制层的组合。"""
    if isinstance(value, str):
        mode = _PERMISSION_MODE_BY_NAME.get(value)
        if mode is not None:
            return mode, None
        legacy = LEGACY_PERMISSION_MODES.get(value)
        if legacy is not None:
            return legacy
    available = (*PERMISSION_MODES, *tuple(LEGACY_PERMISSION_MODES))
    raise ConfigError(f"{where}: 必须是 {', '.join(available)} 之一，收到 {value!r}")


def _as_permission_restriction(value: JsonValue, *, where: str) -> PermissionRestriction:
    if isinstance(value, str) and value in PERMISSION_RESTRICTIONS:
        return value
    raise ConfigError(f"{where}: 必须是 {', '.join(PERMISSION_RESTRICTIONS)} 之一，收到 {value!r}")


def _parse_reviewer_settings(
    value: JsonValue, *, where: str, base: ReviewerSettings
) -> ReviewerSettings:
    """``permission.reviewer``。未写的字段沿用上一层的值。"""
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: 必须是 JSON 对象")
    unknown = sorted(set(value) - _REVIEWER_KEYS)
    if unknown:
        raise ConfigError(
            f"{where}: 未知字段 {', '.join(unknown)}（可用: {', '.join(sorted(_REVIEWER_KEYS))}）"
        )
    enabled = base.enabled
    model = base.model
    thinking_level = base.thinking_level
    timeout_seconds = base.timeout_seconds
    context_messages = base.context_messages
    max_context_chars = base.max_context_chars
    max_evidence_files = base.max_evidence_files
    max_evidence_bytes = base.max_evidence_bytes
    if "enabled" in value:
        enabled = _as_bool(value["enabled"], where=f"{where}.enabled")
    if "model" in value:
        raw_model = value["model"]
        model = None if raw_model is None else _non_empty_text(raw_model, where=f"{where}.model")
    if "thinking_level" in value:
        thinking_level = _as_thinking_level(
            value["thinking_level"], where=f"{where}.thinking_level"
        )
    if "timeout_seconds" in value:
        timeout_seconds = _as_positive_float(
            value["timeout_seconds"], where=f"{where}.timeout_seconds"
        )
    if "context_messages" in value:
        context_messages = _positive_int(
            value["context_messages"], where=f"{where}.context_messages"
        )
    if "max_context_chars" in value:
        max_context_chars = _positive_int(
            value["max_context_chars"], where=f"{where}.max_context_chars"
        )
    if "max_evidence_files" in value:
        max_evidence_files = _positive_int(
            value["max_evidence_files"], where=f"{where}.max_evidence_files"
        )
    if "max_evidence_bytes" in value:
        max_evidence_bytes = _positive_int(
            value["max_evidence_bytes"], where=f"{where}.max_evidence_bytes"
        )
    return ReviewerSettings(
        enabled=enabled,
        model=model,
        thinking_level=thinking_level,
        timeout_seconds=timeout_seconds,
        context_messages=context_messages,
        max_context_chars=max_context_chars,
        max_evidence_files=max_evidence_files,
        max_evidence_bytes=max_evidence_bytes,
    )


def _as_sandbox_mode(value: JsonValue, *, where: str) -> SandboxMode:
    if isinstance(value, str):
        mode = _SANDBOX_MODE_BY_NAME.get(value)
        if mode is not None:
            return mode
    raise ConfigError(f"{where}: 必须是 {', '.join(SANDBOX_MODES)} 之一，收到 {value!r}")


def _as_network_mode(value: JsonValue, *, where: str) -> NetworkMode:
    if isinstance(value, str):
        mode = _NETWORK_MODE_BY_NAME.get(value)
        if mode is not None:
            return mode
    raise ConfigError(f"{where}: 必须是 {', '.join(NETWORK_MODES)} 之一，收到 {value!r}")


def _as_read_scope(value: JsonValue, *, where: str) -> ReadScope:
    if isinstance(value, str):
        scope = _READ_SCOPE_BY_NAME.get(value)
        if scope is not None:
            return scope
    raise ConfigError(f"{where}: 必须是 {', '.join(READ_SCOPES)} 之一，收到 {value!r}")


def _as_backend_name(value: JsonValue, *, where: str) -> BackendName:
    if isinstance(value, str):
        name = _BACKEND_BY_NAME.get(value)
        if name is not None:
            return name
    raise ConfigError(f"{where}: 必须是 {', '.join(BACKEND_NAMES)} 之一，收到 {value!r}")


def _as_string_list(value: JsonValue, *, where: str) -> tuple[str, ...]:
    """字符串数组字段。空数组合法（表示"没有额外项"），空字符串不合法。"""
    if not isinstance(value, list):
        raise ConfigError(f"{where}: 必须是字符串数组")
    items: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{where}[{index}]: 必须是非空字符串")
        items.append(item)
    return tuple(items)


def _as_positive_float(value: JsonValue, *, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        raise ConfigError(f"{where}: 必须是正数（秒），收到 {value!r}")
    return float(value)


def _as_argv(value: JsonValue, *, where: str) -> tuple[str, ...]:
    """argv 数组：非空、每项非空字符串。空字符串会被当成"少传了一个参数"。"""
    if not isinstance(value, list) or not value:
        raise ConfigError(
            f'{where}: 必须是非空字符串数组（例如 ["pyright-langserver", "--stdio"]）'
        )
    argv: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{where}[{index}]: 必须是非空字符串")
        argv.append(item)
    return tuple(argv)


def _as_mapping(value: JsonValue, *, where: str) -> dict[str, JsonValue]:
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: 必须是 JSON 对象")
    return dict(value)


def _as_string_mapping(value: JsonValue, *, where: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: 必须是 JSON 对象，值都是字符串")
    mapping: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(item, str):
            raise ConfigError(f"{where}.{key}: 必须是字符串，收到 {item!r}")
        mapping[key] = item
    return mapping


# ------------------------------------------------------------------- 构建


def _build_config(
    *,
    providers: Mapping[str, _ProviderDraft],
    models: Mapping[tuple[str, str], _ModelDraft],
    defaults: _Defaults,
    retry: RetrySettings,
    compaction: CompactionSettings,
    statusline: StatuslineSettings,
    sources: tuple[str, ...],
    env_overrides: tuple[str, ...],
    instructions: tuple[str, ...],
    permission: PermissionSettings,
    sandbox: SandboxSettings,
    checkpoint: CheckpointSettings,
    subagents: SubagentSettings,
    web: WebSettings,
    lsp: Mapping[str, _LspDraft],
    verify: _VerifyDraft,
    formatting: _FormatDraft,
    observability: ObservabilitySettings,
    mcp: McpSettings,
    memory: MemorySettings,
) -> AgentConfig:
    for (provider_id, model_id), draft in models.items():
        if provider_id not in providers:
            raise ConfigError(
                f'{draft.source}: models."{provider_id}/{model_id}" 的 provider '
                f"{provider_id} 没有声明（先写 providers.{provider_id}）"
            )

    entries: list[ProviderEntry] = []
    for provider_id, draft in providers.items():
        where = f"{draft.source}: providers.{provider_id}"
        if draft.base_url is None:
            raise ConfigError(
                f"{where}.base_url: 必填（端点的根地址，例如 https://api.deepseek.com/v1）"
            )
        if (
            draft.api_key is not None
            and not draft.allow_remote_key
            and not is_local_endpoint(draft.base_url)
        ):
            raise ConfigError(
                f"{where}.api_key: 静态密钥只允许用于本机端点"
                f"（{', '.join(sorted(LOCAL_ENDPOINT_HOSTS))}）；远端端点请改用 env_key，"
                f"运行 `braid auth login {provider_id}` 把密钥写进系统钥匙串，"
                f"或在全局 ~/.braid/settings.json 里声明 api_key"
            )
        provider_models = tuple(
            _build_model(provider_id, model_draft, draft.api)
            for (owner, _), model_draft in models.items()
            if owner == provider_id
        )
        if not provider_models:
            raise ConfigError(f'{where}: 至少要声明一个模型（models["{provider_id}/<模型 id>"]）')
        if draft.discover and draft.api == MODEL_API_ANTHROPIC:
            raise ConfigError(
                f"{where}.discover: 模型发现只接 OpenAI 的两种协议；"
                f'anthropic-messages 的模型请写在 models["{provider_id}/<模型 id>"] 里'
            )
        entries.append(
            ProviderEntry(
                id=provider_id,
                base_url=draft.base_url,
                env_key=draft.env_key,
                max_tokens_field=draft.max_tokens_field,
                models=provider_models,
                api_key=draft.api_key,
                api_key_source=draft.api_key_source,
                api=draft.api,
                cache_breakpoints=draft.cache_breakpoints,
                discover=draft.discover,
                discover_context_window=draft.discover_context_window,
                discover_max_tokens=draft.discover_max_tokens,
            )
        )

    efforts: dict[str, EffortSelection] = {
        f"{draft.provider_id}/{draft.id}": draft.effort
        for draft in models.values()
        if draft.effort is not None
    }
    model_efforts = MappingProxyType(efforts)
    model_effort_sources = MappingProxyType(
        {
            f"{draft.provider_id}/{draft.id}": draft.effort_source
            for draft in models.values()
            if draft.effort is not None and draft.effort_source is not None
        }
    )
    config = AgentConfig(
        providers=tuple(entries),
        default_model=defaults.model,
        default_thinking=defaults.thinking,
        effort=defaults.effort,
        env_effort=defaults.env_effort,
        model_efforts=model_efforts,
        default_model_source=defaults.model_source,
        default_thinking_source=defaults.thinking_source,
        effort_source=defaults.effort_source,
        model_effort_sources=model_effort_sources,
        retry=retry,
        compaction=compaction,
        statusline=statusline,
        sources=sources,
        env_overrides=env_overrides,
        instructions=instructions,
        permission=permission,
        sandbox=sandbox,
        checkpoint=checkpoint,
        subagents=subagents,
        web=web,
        lsp=_build_lsp(lsp),
        verify=VerifySettings(
            enabled=verify.enabled,
            timeout_seconds=verify.timeout_seconds,
            fail_fast=verify.fail_fast,
            max_consecutive_failures=verify.max_consecutive_failures,
            commands=verify.commands,
        ),
        format=FormatSettings(
            enabled=formatting.enabled,
            timeout_seconds=formatting.timeout_seconds,
            commands=dict(formatting.commands),
        ),
        observability=observability,
        mcp=mcp,
        memory=memory,
        config_version=CURRENT_CONFIG_VERSION,
    )
    _check_default_model(config)
    return config


def _build_lsp(lsp: Mapping[str, _LspDraft]) -> LspSettings:
    """把草稿折成设置。启用的服务器必须能启动，否则启动阶段就失败。"""
    servers: list[LspServerSettings] = []
    for draft in lsp.values():
        where = f"{draft.source}: lsp.{draft.name}"
        enabled = True if draft.enabled is None else draft.enabled
        if enabled:
            if draft.command is None:
                raise ConfigError(
                    f'{where}.command: 必填（argv 数组，例如 ["pyright-langserver", "--stdio"]）'
                )
            if not draft.extensions:
                raise ConfigError(f"{where}.extensions: 必填（这台服务器处理哪些扩展名）")
            if draft.language_id is None:
                raise ConfigError(f'{where}.language_id: 必填（例如 "python"）')
        servers.append(
            LspServerSettings(
                name=draft.name,
                command=draft.command or (),
                extensions=draft.extensions or (),
                language_id=draft.language_id or "",
                root_markers=draft.root_markers or (),
                initialization_options=MappingProxyType(dict(draft.initialization_options or {})),
                env=MappingProxyType(dict(draft.env or {})),
                timeout_seconds=(
                    DEFAULT_LSP_TIMEOUT_SECONDS
                    if draft.timeout_seconds is None
                    else draft.timeout_seconds
                ),
                enabled=enabled,
            )
        )
    return LspSettings(servers=tuple(servers))


def _build_model(provider_id: str, draft: _ModelDraft, api: ModelApi = MODEL_API) -> Model:
    where = f'{draft.source}: models."{provider_id}/{draft.id}"'
    if draft.context_window is None:
        raise ConfigError(f"{where}.context_window: 必填（这个模型能读多少 token）")
    if draft.max_tokens is None:
        raise ConfigError(f"{where}.max_tokens: 必填（这个模型一次最多写多少 token）")
    profile = known_thinking_profile(draft.id)
    if draft.reasoning is False:
        if draft.thinking_levels is not None:
            raise ConfigError(f"{where}.thinking_levels: reasoning=false 的模型没有思考档位")
        if draft.default_effort is not None:
            raise ConfigError(f"{where}.default_effort: reasoning=false 的模型没有默认思考档位")
        reasoning = False
        levels: tuple[ModelThinkingLevel, ...] = ()
    else:
        reasoning = (
            draft.reasoning is True
            or draft.thinking_levels is not None
            or draft.default_effort is not None
            or profile is not None
        )
        if draft.thinking_levels is not None:
            levels = tuple(draft.thinking_levels)
        elif profile is not None:
            levels = profile[0]
        else:
            levels = ()
    default_effort = draft.default_effort
    if default_effort is None and profile is not None and profile[1] in levels:
        default_effort = profile[1]
    if default_effort is not None and levels and default_effort not in levels:
        raise ConfigError(f"{where}.default_effort: 档位 {default_effort} 不在 thinking_levels 里")
    if (
        draft.effort is not None
        and draft.effort != "auto"
        and draft.effort != "off"
        and not reasoning
    ):
        raise ConfigError(f"{where}.effort: reasoning=false 的模型只能使用 auto 或 off")
    return Model(
        id=draft.id,
        name=draft.name if draft.name is not None else draft.id,
        api=api,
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
        default_effort=default_effort,
    )


def _check_default_model(config: AgentConfig) -> None:
    """默认模型必须真的在目录里。写错一个字母不该等到第一次提问才发现。"""
    if config.default_model is None:
        return
    provider_id, _, model_id = config.default_model.partition("/")
    if not model_id:
        raise ConfigError(
            f"default_model 要写成 provider/id，收到 {config.default_model!r}"
            f"（可用: {', '.join(config.model_specs())}）"
        )
    if config.find(provider_id, model_id) is None:
        raise ConfigError(
            f"default_model 里的 {config.default_model} 不在模型目录里"
            f"（可用: {', '.join(config.model_specs())}）"
        )


def is_local_endpoint(base_url: str) -> bool:
    """``base_url`` 是否指向本机。静态密钥的准入判据。"""
    host = urlsplit(base_url).hostname
    return host is not None and host in LOCAL_ENDPOINT_HOSTS


# ------------------------------------------------------------------- 运行时


def create_models(config: AgentConfig, *, clock: Clock, auth: AuthResolver | None = None) -> Models:
    """把目录变成运行时注册表：按 ``ProviderEntry.api`` 分派适配器。

    ``openai-completions`` 打 ``/chat/completions``，``openai-responses`` 打 ``/responses``，
    ``anthropic-messages`` 打 ``/v1/messages``；三者对外吐同一套事件，所以上层装配不需要
    知道端点说的是哪一种协议。``faux`` 不在这里：它由 CLI 按 ``--script`` 注册，属于测试
    入口。``auth`` 缺省只读环境变量；产品装配传入
    :class:`~braid_coding_agent.credentials.Credentials` 的解析链，钥匙串与配置里的静态值
    才会参与。
    """
    from braid_ai import (
        AnthropicConfig,
        AnthropicProvider,
        OpenAICompatConfig,
        OpenAICompatProvider,
        OpenAIResponsesProvider,
    )

    models = Models(auth=auth if auth is not None else EnvAuthResolver(), clock=clock)
    for entry in config.providers:
        provider: OpenAICompatProvider | OpenAIResponsesProvider | AnthropicProvider
        if entry.api == MODEL_API_ANTHROPIC:
            provider = AnthropicProvider(
                AnthropicConfig(base_url=entry.base_url, cache_breakpoints=entry.cache_breakpoints),
                provider_id=entry.id,
                env_keys=entry.credential_names or ("ANTHROPIC_API_KEY",),
                models=entry.models,
                clock=clock,
            )
        elif entry.api == MODEL_API_RESPONSES:
            provider = OpenAIResponsesProvider(
                OpenAICompatConfig(
                    base_url=entry.base_url, max_tokens_field=entry.max_tokens_field
                ),
                provider_id=entry.id,
                env_keys=entry.credential_names,
                models=entry.models,
                clock=clock,
            )
        else:
            provider = OpenAICompatProvider(
                OpenAICompatConfig(
                    base_url=entry.base_url, max_tokens_field=entry.max_tokens_field
                ),
                provider_id=entry.id,
                env_keys=entry.credential_names,
                models=entry.models,
                clock=clock,
            )
        models.set_provider(provider)
    return models


__all__ = [
    "BUILTIN_SOURCE",
    "CONFIG_FILE_NAME",
    "DEFAULT_CACHE_BREAKPOINTS",
    "DEFAULT_RETRY_BASE_DELAY_MS",
    "DEFAULT_RETRY_ENABLED",
    "DEFAULT_RETRY_MAX_AGENT_DELAY_MS",
    "DEFAULT_RETRY_MAX_RETRIES",
    "ENV_VARS",
    "LOCAL_ENDPOINT_HOSTS",
    "MODEL_API",
    "MODEL_API_ANTHROPIC",
    "MODEL_API_RESPONSES",
    "PROJECT_CONFIG_DIR",
    "SETTINGS_FILE_NAME",
    "AgentConfig",
    "ConfigError",
    "MaxTokensField",
    "ProviderEntry",
    "RetrySettings",
    "create_models",
    "is_local_endpoint",
    "known_thinking_profile",
    "load_config",
    "merge_mcp_permissions",
    "replace_compaction",
    "replace_permission",
    "replace_retry",
    "replace_sandbox",
]
