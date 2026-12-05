"""权限领域模型：规则、请求、判定与运行模式。

这一层不读文件、不弹窗、不做 I/O。规则从配置或运行时命令来，判定函数只读
:class:`PermissionContext`，结果是一份 :class:`PermissionDecision`。把类型集中
在这里，:mod:`braid_coding_agent.permissions.engine` 才能只保留运行时协调。

## 规则胜负

所有命中的规则按固定顺序合并：``deny > ask > allow``。更具体的 allow 不能覆盖
更宽泛的 deny 或 ask，跨配置来源也一样。``default`` 只在没有别的规则命中时
提供兜底动作。

## 权限模式与限制

``default`` / ``auto`` / ``full`` 是审批与执行边界：``default`` 在沙箱内自动执行，
越界操作询问用户；``auto`` 保持同一沙箱，把询问交给 Reviewer；``full`` 移除沙箱，
不再用常规审批限制本地访问。

``read-only`` 与 ``plan`` 是独立的限制层，由规划模式与只读子代理使用。它们与审批
模式正交：无论当前是 ``default`` 还是 ``auto``，限制层都能拒绝写操作与命令。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue

type PermissionAction = Literal["allow", "ask", "deny"]
type PermissionMode = Literal["default", "auto", "full"]
type PermissionRestriction = Literal["normal", "read-only", "plan"]
type RiskLevel = Literal["low", "medium", "high", "critical"]
type AuthorizationLevel = Literal["high", "medium", "low", "unknown"]
type ApprovalScope = Literal["once", "session", "project", "deny"]
type RuleTable = Literal["tools", "bash", "paths", "domains"]
type RuleScope = Literal["builtin", "global", "project", "session"]

PERMISSION_ACTIONS: tuple[PermissionAction, ...] = ("allow", "ask", "deny")
PERMISSION_MODES: tuple[PermissionMode, ...] = ("default", "auto", "full")
PERMISSION_RESTRICTIONS: tuple[PermissionRestriction, ...] = ("normal", "read-only", "plan")
PERMISSION_RISK_LEVELS: tuple[RiskLevel, ...] = ("low", "medium", "high", "critical")
PERMISSION_AUTHORIZATION_LEVELS: tuple[AuthorizationLevel, ...] = (
    "high",
    "medium",
    "low",
    "unknown",
)
APPROVAL_SCOPES: tuple[ApprovalScope, ...] = ("once", "session", "project", "deny")
RULE_TABLES: tuple[RuleTable, ...] = ("tools", "bash", "paths", "domains")
RULE_SCOPES: tuple[RuleScope, ...] = ("builtin", "global", "project", "session")

#: 旧配置里的模式名到新模型的映射。``read-only`` 与 ``plan`` 降为限制层，
#: ``accept-edits`` 与 ``full`` 只保留审批语义。
LEGACY_PERMISSION_MODES: Mapping[str, tuple[PermissionMode, PermissionRestriction]] = (
    MappingProxyType(
        {
            "read-only": ("default", "read-only"),
            "plan": ("default", "plan"),
            "accept-edits": ("default", "normal"),
            "full": ("full", "normal"),
        }
    )
)

#: 只读工具：read-only 与 plan 模式只放行这几类。``lsp`` 归在这里——它启动语言服务器
#: 进程、读文件、算诊断，但不写工作区，规划模式正需要它来判断"这么改会不会错"。
READ_ONLY_TOOLS = frozenset({"read", "grep", "find", "ls", "lsp"})
#: 文件写入工具：``default`` 与 ``auto`` 在沙箱内自动放行兜底询问，read-only 与
#: plan 限制拒绝。``format`` 会重写文件，按写工具处理；路径规则（``**/.env``
#: 之类）因此对它同样生效。
WRITE_TOOLS = frozenset({"write", "edit", "format"})
#: 命令执行工具：所有模式都按命令规则判定。``verify`` 跑的是项目配置的检查命令，
#: 与 ``bash`` 同一类：它会执行外部程序、可能写缓存目录，plan 模式不该跑它。
SHELL_TOOLS = frozenset({"bash", "verify"})
#: 不改动工作区的计划工具，plan 模式放行。``submit_plan`` 提交实施计划并等用户批准，
#: 它只写会话树（``plan_mode`` 条目），从不碰工作区。
PLAN_TOOLS = frozenset({"update_plan", "question", "submit_plan"})
#: 网络工具：不碰工作区，但会把数据送出去。默认走 ``default``（ask），
#: 域名规则可以按主机收紧或放宽。
NETWORK_TOOLS = frozenset({"webfetch", "websearch"})
#: plan 模式允许写入的计划文件。
PLAN_FILE_NAMES = frozenset({"plan.md", "PLAN.md"})

DEFAULT_APPROVAL_TIMEOUT_SECONDS = 60.0

#: 内置命令规则。这里只保留删除、提权一类破坏性动作；git、包管理器等常用命令
#: 由初始化生成的 ``permissions.json`` 提供，用户可以删改。
BUILTIN_BASH_RULES: Mapping[str, PermissionAction] = MappingProxyType(
    {
        "rm -rf *": "deny",
        "rm -fr *": "deny",
        "sudo": "deny",
        "sudo *": "deny",
        "chmod 777 *": "deny",
    }
)

#: 内置凭证规则。``.env.example`` 与 ``.env.sample`` 不在拒绝范围内；通配
#: ``.env.*`` 会把示例文件一起拒绝，而 Claude Code 的规则里 allow 不能覆盖 deny。
BUILTIN_PATH_RULES: Mapping[str, PermissionAction] = MappingProxyType(
    {
        "**/.env": "deny",
        "**/.env.local": "deny",
        "**/.env.development": "deny",
        "**/.env.production": "deny",
        "**/.env.staging": "deny",
        "**/.env.test": "deny",
        "**/id_rsa*": "deny",
        "**/id_ed25519*": "deny",
        "**/*.pem": "deny",
        "**/*.key": "deny",
        "**/.npmrc": "deny",
        "**/.pypirc": "deny",
        "**/credentials.json": "deny",
        "~/.ssh/**": "deny",
        "~/.aws/**": "deny",
        "~/.config/gcloud/**": "deny",
    }
)


@dataclass(slots=True, frozen=True)
class ScopedRule:
    """一条带来源的规则。``scope`` 用于展示、信任过滤与持久化，不参与胜负。

    ``tool`` 把路径与参数规则限制到某个工具；为空表示适用于同类全部工具。
    ``param`` 非空时，``pattern`` 匹配该工具参数的值而不是工具名。``text`` 是
    用户看到的 Claude Code 风格规则原文，持久化与面板按它去重。
    """

    table: RuleTable
    pattern: str
    effect: PermissionAction
    scope: RuleScope
    source: str = ""
    tool: str | None = None
    param: str | None = None
    text: str = ""


#: 判定结果里携带的规则引用。字段与 :class:`ScopedRule` 相同，单独命名是为了让
#: "规则定义"与"命中记录"在类型上分开。
type RuleRef = ScopedRule


@dataclass(slots=True, frozen=True)
class RuleSet:
    """一组不可变规则。运行时替换整个对象，避免半更新。"""

    rules: tuple[ScopedRule, ...] = ()

    def by_table(self, table: RuleTable) -> tuple[ScopedRule, ...]:
        return tuple(rule for rule in self.rules if rule.table == table)

    def __len__(self) -> int:
        return len(self.rules)

    def __iter__(self) -> Iterator[ScopedRule]:
        return iter(self.rules)


@dataclass(slots=True, frozen=True)
class RiskAssessment:
    """一次调用的静态风险判断。``reasons`` 是给用户看的依据，不做文学润色。"""

    level: RiskLevel
    reasons: tuple[str, ...] = ()

    def to_json(self) -> dict[str, JsonValue]:
        return {"level": self.level, "reasons": list(self.reasons)}


@dataclass(slots=True, frozen=True)
class ReviewOutcome:
    """Reviewer 的结论。风险与授权等级保留原始判断，``decision`` 是策略折算后的结果。"""

    risk: RiskLevel
    authorization: AuthorizationLevel
    decision: PermissionAction
    reason: str
    reasons: tuple[str, ...] = ()

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "risk": self.risk,
            "authorization": self.authorization,
            "decision": self.decision,
            "reason": self.reason,
            "reasons": list(self.reasons),
        }


@dataclass(slots=True, frozen=True)
class PermissionSandboxSummary:
    """审批提示里展示的边界。字段与 ``SandboxInfo`` 保持一致，避免两个包互相导入。"""

    mode: str
    backend: str
    filesystem: str
    network: str
    proxy: str | None = None
    note: str | None = None

    def to_json(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "mode": self.mode,
            "backend": self.backend,
            "filesystem": self.filesystem,
            "network": self.network,
        }
        if self.proxy is not None:
            payload["proxy"] = self.proxy
        if self.note is not None:
            payload["note"] = self.note
        return payload


@dataclass(slots=True, frozen=True)
class ReviewerSettings:
    """Reviewer 的运行参数。``model`` 为空时沿用主会话模型。"""

    enabled: bool = True
    model: str | None = None
    thinking_level: str = "minimal"
    timeout_seconds: float = 45.0
    context_messages: int = 16
    max_context_chars: int = 16000
    max_evidence_files: int = 4
    max_evidence_bytes: int = 32768

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "enabled": self.enabled,
            "model": self.model,
            "thinking_level": self.thinking_level,
            "timeout_seconds": self.timeout_seconds,
            "context_messages": self.context_messages,
            "max_context_chars": self.max_context_chars,
            "max_evidence_files": self.max_evidence_files,
            "max_evidence_bytes": self.max_evidence_bytes,
        }


@dataclass(slots=True, frozen=True)
class PermissionSettings:
    """一份合并完成的权限配置。

    ``rules`` 是带来源的完整规则列表，判定以它为准；四张映射保留为内部兼容
    视图，供 ``replace_permission`` 与 MCP 默认策略合并使用。``rules`` 为空时，
    判定会从这四张映射现编译一份，来源记为 ``global``。
    """

    default: PermissionAction = "ask"
    mode: PermissionMode = "default"
    #: 与审批模式正交的只读限制。规划模式与只读子代理使用它。
    restriction: PermissionRestriction = "normal"
    approval_timeout_seconds: float = DEFAULT_APPROVAL_TIMEOUT_SECONDS
    tools: Mapping[str, PermissionAction] = field(default_factory=dict[str, PermissionAction])
    bash: Mapping[str, PermissionAction] = field(default_factory=dict[str, PermissionAction])
    paths: Mapping[str, PermissionAction] = field(default_factory=dict[str, PermissionAction])
    #: 网络工具的目标域名规则（``*.example.com`` / ``example.com``）。
    domains: Mapping[str, PermissionAction] = field(default_factory=dict[str, PermissionAction])
    #: 带来源的规则。为空表示从上面四张映射现编译。
    rules: tuple[ScopedRule, ...] = ()
    #: 当前项目配置是否已信任。未信任时只加载项目来源的 deny 规则。
    project_trusted: bool = False
    #: auto 模式使用的独立审核器配置。
    reviewer: ReviewerSettings = field(default_factory=ReviewerSettings)


@dataclass(slots=True, frozen=True)
class PermissionRequest:
    """一次工具调用里与权限有关的部分。路径已经按 cwd 归一化成 posix 绝对路径。"""

    tool_name: str
    tool_call_id: str
    args: Mapping[str, JsonValue]
    cwd: str
    paths: tuple[str, ...]
    command: str | None
    external: bool
    fingerprint: str
    #: 网络工具的目标主机；其余工具为 ``None``。
    host: str | None = None
    #: ``bash`` 命令按 shell 运算符切出的段；其余工具为空。
    segments: tuple[str, ...] = ()
    #: 命令包含动态求值（命令替换、反引号、heredoc、``eval``、``bash -c`` 等）。
    dynamic: bool = False
    #: 词法路径对应的真实路径；用于识别符号链接指向。
    real_paths: tuple[str, ...] = ()
    #: 模型显式请求越过沙箱执行。
    escalation: bool = False
    #: 模型给出的升级理由，原样进入审批提示。
    justification: str = ""


@dataclass(slots=True, frozen=True)
class RuleProposal:
    """批准提示里"写入项目规则"将要保存的规则。"""

    table: RuleTable
    pattern: str
    text: str = ""

    def describe(self) -> str:
        return self.text or f'{self.table} "{self.pattern}"'


@dataclass(slots=True, frozen=True)
class PermissionDecision:
    """一次判定的最终结论。``reason`` 会作为工具结果文本回到模型上下文。"""

    action: PermissionAction
    reason: str
    rule: str
    tool_name: str
    tool_call_id: str
    fingerprint: str
    scope: ApprovalScope | None = None
    #: 命中规则所在的层级；模式级拒绝与兜底也有来源。
    origin: RuleScope | None = None
    #: 所有命中的规则，按动作强度从高到低排列，供展示与审计使用。
    matched: tuple[RuleRef, ...] = ()
    #: 静态风险判断与 Reviewer 结论。只有需要审批的调用才可能带 Reviewer 结论。
    risk: RiskAssessment | None = None
    review: ReviewOutcome | None = None


@dataclass(slots=True, frozen=True)
class PermissionPrompt:
    """交给交互通道的一次批准请求。"""

    request: PermissionRequest
    reason: str
    rule: str
    mode: PermissionMode
    #: 这次请求可用的作用域。默认三档；引擎在可持久化时追加 ``project``。
    options: tuple[ApprovalScope, ...] = ("once", "session", "deny")
    #: 选择 ``project`` 时会写入的规则；不可持久化时为 ``None``。
    proposal: RuleProposal | None = None
    #: 一行操作描述，例如“执行命令：git push”。
    work: str = ""
    #: 静态风险等级与依据。
    risk: RiskAssessment = field(default_factory=lambda: RiskAssessment(level="low"))
    #: 当前生效的执行边界。
    sandbox: PermissionSandboxSummary | None = None
    #: 模型请求越过沙箱时的理由。
    justification: str = ""


@dataclass(slots=True, frozen=True)
class ApprovalAnswer:
    """用户或 RPC 客户端的选择。``note`` 用于把拒绝原因带回模型。"""

    scope: ApprovalScope
    note: str = ""
    review: ReviewOutcome | None = None


#: 批准通道由运行模式提供：REPL 读一行输入，RPC 配对一次请求与响应。
type ApprovalHandler = Callable[[PermissionPrompt, CancelToken | None], Awaitable[ApprovalAnswer]]

#: auto 模式的审核通道。返回 ``once`` 或 ``deny``，不允许写入持久授权。
type ReviewHandler = Callable[[PermissionPrompt, CancelToken | None], Awaitable[ApprovalAnswer]]

#: 审批提示里展示的当前执行边界。
type SandboxSummaryProvider = Callable[[], PermissionSandboxSummary | None]


@dataclass(slots=True, frozen=True)
class PermissionContext:
    """一次判定需要的全部输入。判定函数只读它。"""

    request: PermissionRequest
    mode: PermissionMode
    workspace: str
    restriction: PermissionRestriction = "normal"
    default: PermissionAction = "ask"
    project_trusted: bool = False
    session_id: str = ""
    agent_depth: int = 0
    now_ms: int = 0


__all__ = [
    "APPROVAL_SCOPES",
    "BUILTIN_BASH_RULES",
    "BUILTIN_PATH_RULES",
    "DEFAULT_APPROVAL_TIMEOUT_SECONDS",
    "LEGACY_PERMISSION_MODES",
    "NETWORK_TOOLS",
    "PERMISSION_ACTIONS",
    "PERMISSION_AUTHORIZATION_LEVELS",
    "PERMISSION_MODES",
    "PERMISSION_RESTRICTIONS",
    "PERMISSION_RISK_LEVELS",
    "PLAN_FILE_NAMES",
    "PLAN_TOOLS",
    "READ_ONLY_TOOLS",
    "RULE_SCOPES",
    "RULE_TABLES",
    "SHELL_TOOLS",
    "WRITE_TOOLS",
    "ApprovalAnswer",
    "ApprovalHandler",
    "ApprovalScope",
    "AuthorizationLevel",
    "PermissionAction",
    "PermissionContext",
    "PermissionDecision",
    "PermissionMode",
    "PermissionPrompt",
    "PermissionRequest",
    "PermissionRestriction",
    "PermissionSandboxSummary",
    "PermissionSettings",
    "ReviewHandler",
    "ReviewOutcome",
    "ReviewerSettings",
    "RiskAssessment",
    "RiskLevel",
    "RuleProposal",
    "RuleRef",
    "RuleScope",
    "RuleSet",
    "RuleTable",
    "SandboxSummaryProvider",
    "ScopedRule",
]
