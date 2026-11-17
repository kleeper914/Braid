"""在工具执行之前把一次调用折成 allow / ask / deny。

判定分两层：:func:`evaluate_rules` 是纯函数，只读规则与运行模式；
:class:`PermissionEngine` 才负责交互批准、会话记忆与决策留痕。

## 规则的胜负顺序

所有命中规则按"具体度"排队，字面字符越多的规则越具体。取最具体的那一组，
组内按 deny > ask > allow 取最严，因此 ``rm -rf * = deny`` 能压住 ``* = ask``，
而用户写一条更具体的 ``rm -rf build = allow`` 又能覆盖内置拒绝。
``default`` 的具体度固定为 -1，只在没有别的规则命中时生效。

## 运行模式与规则是两件事

模式回答"这次运行允许哪一类动作"，规则回答"这一类动作具体要不要问"。
``read-only`` / ``plan`` 的模式级拒绝不可被规则覆盖；``accept-edits`` 把
``write`` / ``edit`` 的询问取消，但 deny 规则照样拦下 ``.env``；``full``
不发起任何交互询问，ask 直接按 allow 处理。

网络工具（``webfetch`` / ``websearch``）不碰工作区，因此在 ``read-only`` 与
``plan`` 里也放行；它们要不要问由 ``[permission.domains]`` 与 ``default`` 决定，
批准记忆按主机分组——批准一次 ``example.com`` 就覆盖它的所有页面。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from types import MappingProxyType
from typing import Literal
from urllib.parse import urlsplit

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_coding_agent.sandbox.policy import host_matches
from braid_coding_agent.tools.path_utils import relative_posix, resolve_to_cwd, to_posix

type PermissionAction = Literal["allow", "ask", "deny"]
type PermissionMode = Literal["read-only", "plan", "accept-edits", "full"]
type ApprovalScope = Literal["once", "session", "deny"]

PERMISSION_ACTIONS: tuple[PermissionAction, ...] = ("allow", "ask", "deny")
PERMISSION_MODES: tuple[PermissionMode, ...] = ("read-only", "plan", "accept-edits", "full")
APPROVAL_SCOPES: tuple[ApprovalScope, ...] = ("once", "session", "deny")

_ACTION_STRENGTH: Mapping[PermissionAction, int] = MappingProxyType(
    {"deny": 2, "ask": 1, "allow": 0}
)

#: 只读工具：read-only 与 plan 模式只放行这几类。``lsp`` 归在这里——它启动语言服务器
#: 进程、读文件、算诊断，但不写工作区，规划模式正需要它来判断"这么改会不会错"。
READ_ONLY_TOOLS = frozenset({"read", "grep", "find", "ls", "lsp"})
#: 文件写入工具：accept-edits 自动放行，read-only 与 plan 拒绝。``format`` 会重写文件，
#: 按写工具处理；路径规则（``**/.env`` 之类）因此对它同样生效。
WRITE_TOOLS = frozenset({"write", "edit", "format"})
#: 命令执行工具：所有模式都按命令规则判定。``verify`` 跑的是项目配置的检查命令，
#: 与 ``bash`` 同一类：它会执行外部程序、可能写缓存目录，plan 模式不该跑它。
SHELL_TOOLS = frozenset({"bash", "verify"})
#: 不改动工作区的计划工具，plan 模式放行（S39 注册）。
PLAN_TOOLS = frozenset({"update_plan", "question"})
#: 网络工具：不碰工作区，但会把数据送出去。默认走 ``default``（ask），
#: 域名规则可以按主机收紧或放宽。
NETWORK_TOOLS = frozenset({"webfetch", "websearch"})
#: plan 模式允许写入的计划文件。
PLAN_FILE_NAMES = frozenset({"plan.md", "PLAN.md"})

DEFAULT_APPROVAL_TIMEOUT_SECONDS = 60.0
_RECENT_LIMIT = 50

#: 内置命令规则。``*`` 兜底成 ask，具体规则覆盖它；用户配置逐键叠加在后面。
BUILTIN_BASH_RULES: Mapping[str, PermissionAction] = MappingProxyType(
    {
        "*": "ask",
        "git status*": "allow",
        "git diff*": "allow",
        "git log*": "allow",
        "git show*": "allow",
        "git branch*": "allow",
        "git rev-parse*": "allow",
        "ls*": "allow",
        "pwd*": "allow",
        "rm -rf *": "deny",
        "rm -fr *": "deny",
    }
)

#: 内置凭证规则。``.env.example`` 与 ``.env.sample`` 用更具体的 allow 放行。
BUILTIN_PATH_RULES: Mapping[str, PermissionAction] = MappingProxyType(
    {
        "**/.env": "deny",
        "**/.env.*": "deny",
        "**/.env.example": "allow",
        "**/.env.sample": "allow",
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
class PermissionSettings:
    """一份合并完成的权限配置。四张规则表按具体度参与判定，不按书写顺序。"""

    default: PermissionAction = "ask"
    mode: PermissionMode = "full"
    approval_timeout_seconds: float = DEFAULT_APPROVAL_TIMEOUT_SECONDS
    tools: Mapping[str, PermissionAction] = field(default_factory=dict[str, PermissionAction])
    bash: Mapping[str, PermissionAction] = field(default_factory=dict[str, PermissionAction])
    paths: Mapping[str, PermissionAction] = field(default_factory=dict[str, PermissionAction])
    #: 网络工具的目标域名规则（``*.example.com`` / ``example.com``）。
    domains: Mapping[str, PermissionAction] = field(default_factory=dict[str, PermissionAction])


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


@dataclass(slots=True, frozen=True)
class PermissionPrompt:
    """交给交互通道的一次批准请求。"""

    request: PermissionRequest
    reason: str
    rule: str
    mode: PermissionMode
    options: tuple[ApprovalScope, ...] = APPROVAL_SCOPES


@dataclass(slots=True, frozen=True)
class ApprovalAnswer:
    """用户或 RPC 客户端的选择。``note`` 用于把拒绝原因带回模型。"""

    scope: ApprovalScope
    note: str = ""


#: 批准通道由运行模式提供：REPL 读一行输入，RPC 配对一次请求与响应。
type ApprovalHandler = Callable[[PermissionPrompt, CancelToken | None], Awaitable[ApprovalAnswer]]


def build_request(
    tool_name: str,
    tool_call_id: str,
    args: Mapping[str, JsonValue],
    cwd: str,
) -> PermissionRequest:
    """从已校验的工具参数里取出路径、命令与目标主机，算出外部目录标记和会话记忆键。"""
    root = to_posix(resolve_to_cwd(".", cwd))
    paths: list[str] = []
    raw_path = args.get("path")
    if isinstance(raw_path, str) and raw_path.strip():
        paths.append(to_posix(resolve_to_cwd(raw_path, cwd)))
    raw_command = args.get("command") if tool_name in SHELL_TOOLS else None
    command = raw_command.strip() if isinstance(raw_command, str) and raw_command.strip() else None
    host = _target_host(tool_name, args)
    external = any(path != root and not path.startswith(root + "/") for path in paths)
    return PermissionRequest(
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        args=args,
        cwd=root,
        paths=tuple(paths),
        command=command,
        external=external,
        host=host,
        fingerprint=_fingerprint(tool_name, command, tuple(paths), host),
    )


def _target_host(tool_name: str, args: Mapping[str, JsonValue]) -> str | None:
    """网络工具的目标主机。``websearch`` 没有 URL，主机留空、按工具名记指纹。"""
    if tool_name not in NETWORK_TOOLS:
        return None
    raw_url = args.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    return urlsplit(raw_url.strip()).hostname


def _fingerprint(
    tool_name: str, command: str | None, paths: tuple[str, ...], host: str | None
) -> str:
    """同类操作的键：命令按前两个词分组，文件工具按目标路径，网络工具按主机。"""
    if command is not None:
        tokens = command.split()
        return f"bash:{' '.join(tokens[:2])}"
    if host is not None:
        # 按主机而不是按完整 URL：批准一次 example.com 就该覆盖它的所有页面。
        return f"{tool_name}:{host}"
    if paths:
        return f"{tool_name}:{paths[0]}"
    return tool_name


def _specificity(pattern: str) -> int:
    return sum(1 for char in pattern if char not in "*?")


def _path_matches(pattern: str, path: str, root: str) -> bool:
    """路径规则同时匹配相对写法与绝对写法；``**/`` 前缀允许零层目录。"""
    expanded = to_posix(os.path.expanduser(pattern))
    variants = [expanded]
    if expanded.startswith("**/"):
        variants.append(expanded[3:])
    candidates = (relative_posix(path, root), path)
    return any(fnmatchcase(candidate, variant) for variant in variants for candidate in candidates)


@dataclass(slots=True, frozen=True)
class _RuleHit:
    action: PermissionAction
    specificity: int
    source: str
    pattern: str


def _collect_hits(settings: PermissionSettings, request: PermissionRequest) -> list[_RuleHit]:
    hits: list[_RuleHit] = []
    for pattern, action in settings.tools.items():
        if fnmatchcase(request.tool_name, pattern):
            hits.append(_RuleHit(action, _specificity(pattern), "tools", pattern))
    if request.command is not None:
        for pattern, action in (*BUILTIN_BASH_RULES.items(), *settings.bash.items()):
            if fnmatchcase(request.command, pattern):
                hits.append(_RuleHit(action, _specificity(pattern), "bash", pattern))
    for path in request.paths:
        for pattern, action in (*BUILTIN_PATH_RULES.items(), *settings.paths.items()):
            if _path_matches(pattern, path, request.cwd):
                hits.append(_RuleHit(action, _specificity(pattern), "paths", pattern))
    if request.host is not None:
        for pattern, action in settings.domains.items():
            if host_matches(pattern, request.host):
                hits.append(_RuleHit(action, _specificity(pattern), "domains", pattern))
    if request.external:
        hits.append(_RuleHit("ask", 0, "external_directory", "工作目录之外的路径"))
    # read-only 与 plan 已经在模式层挡住了超出范围的动作；模式放行的工具在这里兜底
    # 放行，唯独网络工具仍按 ``default`` 判定——它们不写工作区，但会把数据发出去。
    if settings.mode in ("read-only", "plan") and request.tool_name not in NETWORK_TOOLS:
        fallback: PermissionAction = "allow"
    else:
        fallback = settings.default
    hits.append(_RuleHit(fallback, -1, "default", "*"))
    return hits


def _mode_allows_tool(mode: PermissionMode, request: PermissionRequest) -> bool:
    if request.tool_name in READ_ONLY_TOOLS or request.tool_name in NETWORK_TOOLS:
        return True
    if mode == "plan" and request.tool_name in PLAN_TOOLS:
        return True
    if mode == "plan" and request.tool_name in WRITE_TOOLS:
        return bool(request.paths) and all(
            path.rsplit("/", 1)[-1] in PLAN_FILE_NAMES for path in request.paths
        )
    return False


def _decision(
    request: PermissionRequest,
    action: PermissionAction,
    detail: str,
    rule: str,
    scope: ApprovalScope | None = None,
) -> PermissionDecision:
    if action == "deny":
        reason = f"权限拒绝：{detail}（规则 {rule}）。请改用只读工具，或请用户调整权限模式与规则。"
    elif action == "allow":
        reason = f"权限允许：{detail}（规则 {rule}）"
    else:
        reason = f"{detail}（规则 {rule}）"
    return PermissionDecision(
        action=action,
        reason=reason,
        rule=rule,
        scope=scope,
        tool_name=request.tool_name,
        tool_call_id=request.tool_call_id,
        fingerprint=request.fingerprint,
    )


def evaluate_rules(settings: PermissionSettings, request: PermissionRequest) -> PermissionDecision:
    """纯规则判定。``full`` 模式的"不询问"留在 :meth:`PermissionEngine.authorize`。"""
    if settings.mode in ("read-only", "plan") and not _mode_allows_tool(settings.mode, request):
        return _decision(
            request,
            "deny",
            f"{settings.mode} 模式拒绝调用 {request.tool_name}",
            f"mode:{settings.mode}",
        )

    hits = _collect_hits(settings, request)
    best = max(hit.specificity for hit in hits)
    winner = max(
        (hit for hit in hits if hit.specificity == best),
        key=lambda hit: _ACTION_STRENGTH[hit.action],
    )
    action = winner.action
    detail = f"命中 {winner.source} 规则 {winner.pattern!r}（{action}）"
    rule = f"{winner.source}:{winner.pattern}"
    if settings.mode == "accept-edits" and request.tool_name in WRITE_TOOLS and action != "deny":
        action = "allow"
        detail = f"accept-edits 模式自动允许 {request.tool_name}；{detail}"
        rule = f"mode:accept-edits/{rule}"
    return _decision(request, action, detail, rule)


class PermissionEngine:
    """一个会话的权限状态：规则、批准通道、会话内批准记忆与最近决策。

    ``/clear`` 与 RPC 的 ``new_session`` 会换掉整个 ``AgentSession``，
    因此也换掉引擎，本会话批准自然清空。
    """

    def __init__(
        self,
        *,
        settings: PermissionSettings,
        cwd: str,
        approval: ApprovalHandler | None = None,
    ) -> None:
        self._settings = settings
        self._cwd = cwd
        self._approval = approval
        self._approved: set[str] = set()
        self._recent: list[PermissionDecision] = []
        self._approval_lock = asyncio.Lock()

    @property
    def settings(self) -> PermissionSettings:
        return self._settings

    @property
    def recent(self) -> tuple[PermissionDecision, ...]:
        return tuple(self._recent)

    @property
    def approved_fingerprints(self) -> frozenset[str]:
        return frozenset(self._approved)

    @property
    def rule_count(self) -> int:
        return (
            len(BUILTIN_BASH_RULES)
            + len(BUILTIN_PATH_RULES)
            + len(self._settings.tools)
            + len(self._settings.bash)
            + len(self._settings.paths)
            + len(self._settings.domains)
        )

    def set_approval_handler(self, handler: ApprovalHandler | None) -> None:
        self._approval = handler

    def clear_approvals(self) -> None:
        self._approved.clear()

    def set_mode(self, mode: PermissionMode) -> PermissionMode:
        """原地切换运行模式，返回切换前的模式。

        工具钩子持有的是本对象引用，判定每次都读 ``self._settings``；因此原地替换
        设置就能让下一次 ``authorize`` 按新模式走，无需重建会话或钩子。调用方用
        返回值在 ``finally`` 里恢复，保证一次临时模式切换不会泄漏到后续回合。

        拒绝未知模式：模式拼错时立刻报错，而不是静默落到一个更宽松的默认值上。
        """
        if mode not in PERMISSION_MODES:
            raise ValueError(f"未知权限模式：{mode}")
        previous = self._settings.mode
        self._settings = replace(self._settings, mode=mode)
        return previous

    async def authorize(
        self,
        tool_name: str,
        tool_call_id: str,
        args: Mapping[str, JsonValue],
        signal: CancelToken | None = None,
    ) -> PermissionDecision:
        """判定一次调用；需要询问时等待批准通道，超时或通道缺失按拒绝处理。"""
        request = build_request(tool_name, tool_call_id, args, self._cwd)
        verdict = evaluate_rules(self._settings, request)
        if verdict.action == "ask" and self._settings.mode == "full":
            verdict = replace(
                verdict,
                action="allow",
                reason=f"权限允许：full 模式不发起询问；{verdict.reason}",
                rule=f"mode:full/{verdict.rule}",
            )
        if verdict.action != "ask":
            self._record(verdict)
            return verdict
        if request.fingerprint in self._approved:
            decision = self._session_allow(verdict, request)
            self._record(decision)
            return decision
        if signal is not None and signal.cancelled:
            decision = replace(
                verdict,
                action="deny",
                reason=f"权限拒绝：运行已取消（{signal.reason}）；{verdict.reason}",
                rule="cancel",
            )
            self._record(decision)
            return decision

        async with self._approval_lock:
            if request.fingerprint in self._approved:
                decision = self._session_allow(verdict, request)
                self._record(decision)
                return decision
            answer = await self._ask(request, verdict, signal)

        if answer.scope == "session":
            self._approved.add(request.fingerprint)
        if answer.scope in ("once", "session"):
            decision = replace(
                verdict,
                action="allow",
                scope=answer.scope,
                reason=f"权限允许：用户批准（{answer.scope}）；{verdict.reason}",
                rule=f"approval:{verdict.rule}",
            )
        else:
            note = answer.note or "用户拒绝这次调用"
            decision = replace(
                verdict,
                action="deny",
                scope=answer.scope,
                reason=(f"权限拒绝：{note}；{verdict.reason}。请改用只读工具，或请用户放宽规则。"),
                rule=f"approval:{verdict.rule}",
            )
        self._record(decision)
        return decision

    @staticmethod
    def _session_allow(
        verdict: PermissionDecision, request: PermissionRequest
    ) -> PermissionDecision:
        reason = f"权限允许：本会话已批准同类操作 {request.fingerprint}；{verdict.reason}"
        return replace(
            verdict,
            action="allow",
            scope="session",
            reason=reason,
            rule=f"session:{verdict.rule}",
        )

    async def _ask(
        self,
        request: PermissionRequest,
        verdict: PermissionDecision,
        signal: CancelToken | None,
    ) -> ApprovalAnswer:
        if self._approval is None:
            return ApprovalAnswer(scope="deny", note="当前运行模式没有批准通道")
        prompt = PermissionPrompt(
            request=request,
            reason=verdict.reason,
            rule=verdict.rule,
            mode=self._settings.mode,
        )
        try:
            return await asyncio.wait_for(
                self._approval(prompt, signal),
                timeout=self._settings.approval_timeout_seconds,
            )
        except TimeoutError:
            return ApprovalAnswer(scope="deny", note="等待批准超时")

    def _record(self, decision: PermissionDecision) -> None:
        self._recent.append(decision)
        if len(self._recent) > _RECENT_LIMIT:
            del self._recent[:-_RECENT_LIMIT]
