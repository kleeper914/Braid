"""工具执行前的权限运行时：规则集合、批准通道、会话记忆与最近判定。

判定本身在 :mod:`braid_coding_agent.permissions.evaluate`，本模块只负责：

- 把配置与运行时规则合成一份不可变的 ``RuleSet``；
- 在工具执行前调用纯判定；
- 需要询问时等待批准通道，把 ``once`` / ``session`` / ``project`` / ``deny``
  折成允许或拒绝；
- 把最近的判定留给 ``/permission`` 展示。

## 批准的作用域

``once`` 只对本次调用有效；``session`` 把请求的 ``fingerprint`` 记在内存里，
同一会话内同类操作不再询问；``project`` 把一条精确的 allow 规则写进
``.braid/permissions.json``，跨会话有效。子代理没有批准通道，``ask``
一律按拒绝处理。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable, Mapping
from dataclasses import replace
from urllib.parse import urlsplit

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_coding_agent.permissions.evaluate import compile_ruleset, evaluate, evaluate_rules
from braid_coding_agent.permissions.matching import (
    ShellCommand,
    command_fingerprint,
    is_external,
    real_path_variants,
    split_shell_command,
)
from braid_coding_agent.permissions.model import (
    APPROVAL_SCOPES,
    BUILTIN_BASH_RULES,
    BUILTIN_PATH_RULES,
    DEFAULT_APPROVAL_TIMEOUT_SECONDS,
    NETWORK_TOOLS,
    PERMISSION_ACTIONS,
    PERMISSION_MODES,
    PERMISSION_RESTRICTIONS,
    PLAN_FILE_NAMES,
    PLAN_TOOLS,
    READ_ONLY_TOOLS,
    RULE_SCOPES,
    RULE_TABLES,
    SHELL_TOOLS,
    WRITE_TOOLS,
    ApprovalAnswer,
    ApprovalHandler,
    ApprovalScope,
    PermissionAction,
    PermissionContext,
    PermissionDecision,
    PermissionMode,
    PermissionPrompt,
    PermissionRequest,
    PermissionRestriction,
    PermissionSandboxSummary,
    PermissionSettings,
    ReviewerSettings,
    ReviewHandler,
    ReviewOutcome,
    RiskAssessment,
    RuleProposal,
    RuleScope,
    RuleSet,
    SandboxSummaryProvider,
    ScopedRule,
)
from braid_coding_agent.permissions.presentation import request_work
from braid_coding_agent.permissions.risk import assess_request
from braid_coding_agent.permissions.rules import display_tool
from braid_coding_agent.permissions.store import PermissionStore, PermissionStoreError
from braid_coding_agent.tools.path_utils import relative_posix, resolve_to_cwd, to_posix

_RECENT_LIMIT = 50


def build_request(
    tool_name: str,
    tool_call_id: str,
    args: Mapping[str, JsonValue],
    cwd: str,
) -> PermissionRequest:
    """从已校验的工具参数里取出路径、命令与目标主机。

    路径同时保留词法形式与真实形式；``bash`` 命令预先分段并标记动态求值。真实
    路径只参与权限判定，工具本身仍使用词法路径。
    """
    root = to_posix(resolve_to_cwd(".", cwd))
    real_root = to_posix(os.path.realpath(root))

    paths: list[str] = []
    raw_path = args.get("path")
    if isinstance(raw_path, str) and raw_path.strip():
        paths.append(to_posix(resolve_to_cwd(raw_path, cwd)))
    real_paths: list[str] = []
    for path in paths:
        for variant in real_path_variants(path):
            if variant not in real_paths:
                real_paths.append(variant)
    resolved_paths = [to_posix(os.path.realpath(path)) for path in paths]

    raw_command = args.get("command") if tool_name in SHELL_TOOLS else None
    command = raw_command.strip() if isinstance(raw_command, str) and raw_command.strip() else None
    shell = split_shell_command(command) if command is not None else None
    host = _target_host(tool_name, args)
    escalation = args.get("sandbox_permissions") == "require_escalated"
    justification = args.get("justification")
    if not isinstance(justification, str):
        justification = ""
    external = any(is_external(path, root) for path in paths) or any(
        is_external(path, real_root) for path in resolved_paths
    )
    return PermissionRequest(
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        args=args,
        cwd=root,
        paths=tuple(paths),
        command=command,
        external=external,
        host=host,
        fingerprint=_fingerprint(tool_name, command, tuple(paths), host, shell, escalation),
        segments=shell.segments if shell is not None else (),
        dynamic=shell.dynamic if shell is not None else False,
        real_paths=tuple(real_paths),
        escalation=escalation,
        justification=justification.strip(),
    )


def proposal_for(request: PermissionRequest) -> RuleProposal | None:
    """批准提示里"写入项目规则"的候选。

    复合命令与动态命令没有可保存的单条规则：命令规则按段匹配，整条命令的规则
    不会命中任何一段。这类调用只提供一次、本会话与拒绝。
    """
    if request.escalation:
        return None
    if request.command is not None:
        if len(request.segments) > 1 or request.dynamic:
            return None
        command = " ".join(request.command.split())
        return RuleProposal("bash", command, f"Bash({command})")
    if request.host is not None:
        return RuleProposal(
            "domains",
            request.host,
            f"{display_tool(request.tool_name)}(domain:{request.host})",
        )
    if request.paths:
        path = request.paths[0]
        relative = relative_posix(path, request.cwd)
        pattern = path if relative in (".", "") else relative
        return RuleProposal(
            "paths",
            pattern,
            f"{display_tool(request.tool_name)}({pattern})",
        )
    if request.tool_name:
        return RuleProposal("tools", request.tool_name, request.tool_name)
    return None


def _target_host(tool_name: str, args: Mapping[str, JsonValue]) -> str | None:
    """网络工具的目标主机。``websearch`` 没有 URL，主机留空、按工具名记指纹。"""
    if tool_name not in NETWORK_TOOLS:
        return None
    raw_url = args.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return None
    return urlsplit(raw_url.strip()).hostname


def _fingerprint(
    tool_name: str,
    command: str | None,
    paths: tuple[str, ...],
    host: str | None,
    shell: ShellCommand | None,
    escalation: bool,
) -> str:
    """同类操作的键：命令按段数分组，文件工具按目标路径，网络工具按主机。"""
    prefix = "escalated:" if escalation else ""
    if command is not None:
        return prefix + command_fingerprint(
            command,
            shell.segments if shell is not None else (),
            shell.dynamic if shell is not None else False,
        )
    if host is not None:
        return f"{prefix}{tool_name}:{host}"
    if paths:
        return f"{prefix}{tool_name}:{paths[0]}"
    return f"{prefix}{tool_name}"


def _approval_reason(answer: ApprovalAnswer, base: str) -> str:
    review = answer.review
    if review is not None:
        return (
            f"权限允许：Reviewer 批准（风险 {review.risk}，授权 {review.authorization}）；"
            f"{review.reason}；{base}"
        )
    return f"权限允许：用户批准（{answer.scope}）；{base}"


class PermissionEngine:
    """一个会话的权限状态：规则、批准通道、会话内批准记忆与最近决策。"""

    def __init__(
        self,
        *,
        settings: PermissionSettings,
        cwd: str,
        approval: ApprovalHandler | None = None,
        store: PermissionStore | None = None,
        session_id: str = "",
    ) -> None:
        self._settings = settings
        self._cwd = cwd
        self._approval = approval
        self._store = store
        self._session_id = session_id
        self._review: ReviewHandler | None = None
        self._sandbox_summary: SandboxSummaryProvider | None = None
        self._mode_listener: Callable[[PermissionMode, PermissionRestriction], None] | None = None
        self._approved: set[str] = set()
        self._recent: list[PermissionDecision] = []
        self._approval_lock = asyncio.Lock()

        compiled = compile_ruleset(settings)
        self._base_rules: list[ScopedRule] = [
            rule for rule in compiled.rules if rule.scope != "builtin"
        ]
        self._session_rules: list[ScopedRule] = []
        self._ruleset = self._compile()

    @property
    def settings(self) -> PermissionSettings:
        return self._settings

    @property
    def store(self) -> PermissionStore | None:
        return self._store

    @property
    def rules(self) -> tuple[ScopedRule, ...]:
        return self._ruleset.rules

    @property
    def recent(self) -> tuple[PermissionDecision, ...]:
        return tuple(self._recent)

    @property
    def approved_fingerprints(self) -> frozenset[str]:
        return frozenset(self._approved)

    @property
    def rule_count(self) -> int:
        return len(self._ruleset)

    def set_approval_handler(self, handler: ApprovalHandler | None) -> None:
        self._approval = handler

    def set_review_handler(self, handler: ReviewHandler | None) -> None:
        """绑定 auto 模式的 Reviewer。没有绑定时 ``auto`` 按失败关闭处理。"""
        self._review = handler

    def bind_sandbox_summary(self, provider: SandboxSummaryProvider | None) -> None:
        """让审批提示能展示当前生效的沙箱边界。"""
        self._sandbox_summary = provider

    def sandbox_summary(self) -> PermissionSandboxSummary | None:
        """当前生效的执行边界；没有绑定沙箱时返回 ``None``。"""
        return self._sandbox_summary() if self._sandbox_summary is not None else None

    def bind_mode_listener(
        self, listener: Callable[[PermissionMode, PermissionRestriction], None] | None
    ) -> None:
        """模式或限制变化时同步调整执行边界。"""
        self._mode_listener = listener

    def clear_approvals(self) -> None:
        self._approved.clear()

    def set_mode(self, mode: PermissionMode) -> PermissionMode:
        """原地切换运行模式，返回切换前的模式。"""
        if mode not in PERMISSION_MODES:
            raise ValueError(f"未知权限模式：{mode}")
        previous = self._settings.mode
        if self._mode_listener is not None:
            self._mode_listener(mode, self._settings.restriction)
        self._settings = replace(self._settings, mode=mode)
        return previous

    def set_restriction(self, restriction: PermissionRestriction) -> PermissionRestriction:
        """原地切换只读限制，返回切换前的限制。"""
        if restriction not in PERMISSION_RESTRICTIONS:
            raise ValueError(f"未知只读限制：{restriction}")
        previous = self._settings.restriction
        if self._mode_listener is not None:
            self._mode_listener(self._settings.mode, restriction)
        self._settings = replace(self._settings, restriction=restriction)
        return previous

    def add_rule(self, rule: ScopedRule) -> None:
        """添加一条规则。``session`` 只改内存，其余来源改内存中的基础规则。"""
        if rule.scope == "session":
            self._session_rules = [
                item
                for item in self._session_rules
                if (item.table, item.pattern, item.effect, item.scope, item.tool, item.param)
                != (rule.table, rule.pattern, rule.effect, rule.scope, rule.tool, rule.param)
            ]
            self._session_rules.append(rule)
        else:
            self.add_base_rule(rule)
        self._ruleset = self._compile()

    def remove_rule(self, rule: ScopedRule) -> bool:
        """删除一条规则。内置规则不能删除，返回 ``False``。"""
        if rule.scope == "builtin":
            return False
        if rule.scope == "session":
            before = len(self._session_rules)
            self._session_rules = [
                item
                for item in self._session_rules
                if (item.table, item.pattern, item.effect, item.scope, item.tool, item.param)
                != (rule.table, rule.pattern, rule.effect, rule.scope, rule.tool, rule.param)
            ]
            self._ruleset = self._compile()
            return len(self._session_rules) != before
        return self.remove_base_rule(rule)

    def add_base_rule(self, rule: ScopedRule) -> None:
        """把项目或全局来源的规则加入内存，供本次会话立即生效。"""
        self._base_rules = [
            item
            for item in self._base_rules
            if (item.table, item.pattern, item.effect, item.scope, item.tool, item.param)
            != (rule.table, rule.pattern, rule.effect, rule.scope, rule.tool, rule.param)
        ]
        self._base_rules.append(rule)
        self._ruleset = self._compile()

    def remove_base_rule(self, rule: ScopedRule) -> bool:
        before = len(self._base_rules)
        self._base_rules = [
            item
            for item in self._base_rules
            if (item.table, item.pattern, item.effect, item.scope, item.tool, item.param)
            != (rule.table, rule.pattern, rule.effect, rule.scope, rule.tool, rule.param)
        ]
        self._ruleset = self._compile()
        return len(self._base_rules) != before

    def reset_session_rules(self) -> int:
        count = len(self._session_rules)
        self._session_rules = []
        self._ruleset = self._compile()
        return count

    def reset_base_rules(self, scope: RuleScope, *, source: str | None = None) -> int:
        """清空某个来源的内存规则，返回删除的条数。

        ``source`` 给出时只删除该文件来源的规则；``/permission reset`` 用它区分
        运行时文件与手写 ``settings.json``，避免把下次启动还会加载的规则一起清掉。
        """
        before = len(self._base_rules)
        self._base_rules = [
            rule
            for rule in self._base_rules
            if rule.scope != scope or (source is not None and rule.source != source)
        ]
        self._ruleset = self._compile()
        return before - len(self._base_rules)

    def set_project_trusted(self, trusted: bool) -> None:
        """更新本次会话的项目信任状态，影响后续批准提示是否提供 ``project``。"""
        self._settings = replace(self._settings, project_trusted=trusted)

    async def authorize(
        self,
        tool_name: str,
        tool_call_id: str,
        args: Mapping[str, JsonValue],
        signal: CancelToken | None = None,
    ) -> PermissionDecision:
        """判定一次调用；需要询问时等待批准通道，超时或通道缺失按拒绝处理。"""
        request = build_request(tool_name, tool_call_id, args, self._cwd)
        context = PermissionContext(
            request=request,
            mode=self._settings.mode,
            workspace=self._cwd,
            restriction=self._settings.restriction,
            default=self._settings.default,
            project_trusted=self._settings.project_trusted,
            session_id=self._session_id,
        )
        risk = assess_request(request)
        verdict = replace(evaluate(self._ruleset, context), risk=risk)
        if verdict.action != "ask":
            self._record(verdict)
            return verdict
        if request.fingerprint in self._approved:
            decision = self._session_allow(verdict, request)
            self._record(decision)
            return decision
        if signal is not None and signal.cancelled:
            decision = self._cancel(verdict, signal)
            self._record(decision)
            return decision

        async with self._approval_lock:
            if request.fingerprint in self._approved:
                decision = self._session_allow(verdict, request)
                self._record(decision)
                return decision
            answer = await self._ask(request, verdict, signal)
            decision = self._from_answer(request, verdict, answer)
            if answer.scope == "session":
                self._approved.add(request.fingerprint)
            self._record(decision)
            return decision

    def _compile(self) -> RuleSet:
        current = replace(self._settings, rules=tuple((*self._base_rules, *self._session_rules)))
        return compile_ruleset(current)

    def _approval_options(self, proposal: RuleProposal | None) -> tuple[ApprovalScope, ...]:
        if self._store is not None and self._settings.project_trusted and proposal is not None:
            return ("once", "session", "project", "deny")
        return ("once", "session", "deny")

    async def _ask(
        self,
        request: PermissionRequest,
        verdict: PermissionDecision,
        signal: CancelToken | None,
    ) -> ApprovalAnswer:
        proposal = proposal_for(request)
        sandbox = self.sandbox_summary()
        prompt = PermissionPrompt(
            request=request,
            reason=verdict.reason,
            rule=verdict.rule,
            mode=self._settings.mode,
            options=self._approval_options(proposal),
            proposal=proposal,
            work=request_work(request),
            risk=verdict.risk or RiskAssessment(level="medium"),
            sandbox=sandbox,
            justification=request.justification,
        )
        reviewer = self._settings.mode == "auto"
        handler = self._review if reviewer else self._approval
        if handler is None:
            note = "auto 模式没有可用的 Reviewer" if reviewer else "当前运行模式没有批准通道"
            return ApprovalAnswer(scope="deny", note=note)
        try:
            timeout = (
                self._settings.reviewer.timeout_seconds
                if reviewer
                else self._settings.approval_timeout_seconds
            )
            answer = await asyncio.wait_for(
                handler(prompt, signal),
                timeout=timeout,
            )
        except TimeoutError:
            note = "等待 Reviewer 审核超时" if reviewer else "等待批准超时"
            return ApprovalAnswer(scope="deny", note=note)
        if reviewer:
            # Reviewer 只能给单次授权；会话级、项目级授权必须由用户亲自给出。
            if answer.scope in ("session", "project"):
                return replace(answer, scope="once")
            if answer.scope not in ("once", "deny"):
                return ApprovalAnswer(
                    scope="deny",
                    note=f"Reviewer 返回了不可用的授权范围：{answer.scope}",
                    review=answer.review,
                )
        return answer

    def _from_answer(
        self,
        request: PermissionRequest,
        verdict: PermissionDecision,
        answer: ApprovalAnswer,
    ) -> PermissionDecision:
        if answer.scope == "project":
            return self._persist_project(request, verdict)
        if answer.scope in ("once", "session"):
            return replace(
                verdict,
                action="allow",
                scope=answer.scope,
                reason=_approval_reason(answer, verdict.reason),
                rule=f"approval:{verdict.rule}",
                review=answer.review,
            )
        note = answer.note or "用户拒绝这次调用"
        return replace(
            verdict,
            action="deny",
            scope=answer.scope,
            reason=(f"权限拒绝：{note}；{verdict.reason}。请改用只读工具，或请用户放宽规则。"),
            rule=f"approval:{verdict.rule}",
            review=answer.review,
        )

    def _persist_project(
        self, request: PermissionRequest, verdict: PermissionDecision
    ) -> PermissionDecision:
        proposal = proposal_for(request)
        if self._store is None:
            return self._refuse(verdict, "当前会话没有规则存储，不能写入项目规则", scope="deny")
        if not self._settings.project_trusted:
            return self._refuse(
                verdict,
                "项目配置尚未信任；先运行 /permission trust 再写入项目规则",
                scope="deny",
            )
        if proposal is None:
            return self._refuse(verdict, "这次调用没有可保存的规则", scope="deny")
        rule = ScopedRule(
            proposal.table,
            proposal.pattern,
            "allow",
            "project",
            str(self._store.project_path),
            text=proposal.text,
        )
        try:
            self._store.append_rule(rule)
        except PermissionStoreError as exc:
            return self._refuse(verdict, f"写入项目规则失败：{exc}", scope="deny")
        self.add_base_rule(rule)
        return replace(
            verdict,
            action="allow",
            scope="project",
            reason=(f"权限允许：用户批准并写入项目规则 {proposal.describe()}；{verdict.reason}"),
            rule=f"project:{proposal.table}:{proposal.pattern}",
        )

    @staticmethod
    def _refuse(
        verdict: PermissionDecision, note: str, *, scope: ApprovalScope
    ) -> PermissionDecision:
        return replace(
            verdict,
            action="deny",
            scope=scope,
            reason=f"权限拒绝：{note}；{verdict.reason}。",
            rule=f"approval:{verdict.rule}",
        )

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

    @staticmethod
    def _cancel(verdict: PermissionDecision, signal: CancelToken) -> PermissionDecision:
        return replace(
            verdict,
            action="deny",
            reason=f"权限拒绝：运行已取消（{signal.reason}）；{verdict.reason}",
            rule="cancel",
        )

    def _record(self, decision: PermissionDecision) -> None:
        self._recent.append(decision)
        if len(self._recent) > _RECENT_LIMIT:
            del self._recent[:-_RECENT_LIMIT]


__all__ = [
    "APPROVAL_SCOPES",
    "BUILTIN_BASH_RULES",
    "BUILTIN_PATH_RULES",
    "DEFAULT_APPROVAL_TIMEOUT_SECONDS",
    "NETWORK_TOOLS",
    "PERMISSION_ACTIONS",
    "PERMISSION_MODES",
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
    "PermissionAction",
    "PermissionContext",
    "PermissionDecision",
    "PermissionEngine",
    "PermissionMode",
    "PermissionPrompt",
    "PermissionRequest",
    "PermissionRestriction",
    "PermissionSandboxSummary",
    "PermissionSettings",
    "ReviewOutcome",
    "ReviewerSettings",
    "RiskAssessment",
    "RuleProposal",
    "RuleScope",
    "RuleSet",
    "ScopedRule",
    "build_request",
    "evaluate_rules",
    "proposal_for",
]
