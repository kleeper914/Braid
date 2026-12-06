"""纯判定：把规则集合与一次请求折成 allow / ask / deny。

这一层不读文件、不等待批准、不改会话状态。:class:`~braid_coding_agent.permissions.engine.PermissionEngine`
负责批准与记忆，判定错在哪里可以直接用本模块的测试定位。

## 优先级

所有命中规则按 Claude Code 的固定顺序合并：``deny > ask > allow``。具体度高
的 allow 不能覆盖更宽泛的 deny，跨来源也一样。命令按 shell 运算符分段后逐段
匹配，任一段 deny 则整条 deny；任一段 ask 或动态求值则整条 ask；全部 allow
才 allow。没有规则命中时由运行模式决定兜底动作。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase

from braid_coding_agent.permissions.matching import (
    allow_variants,
    match_domain,
    match_path,
    match_tool,
    segment_variants,
)
from braid_coding_agent.permissions.model import (
    BUILTIN_BASH_RULES,
    BUILTIN_PATH_RULES,
    WRITE_TOOLS,
    PermissionAction,
    PermissionContext,
    PermissionDecision,
    PermissionMode,
    PermissionRequest,
    PermissionRestriction,
    PermissionSettings,
    RuleRef,
    RuleSet,
    ScopedRule,
)
from braid_coding_agent.permissions.policy import mode_block_reason, mode_default
from braid_coding_agent.permissions.rules import rule_text

_ACTION_STRENGTH: Mapping[PermissionAction, int] = {"deny": 2, "ask": 1, "allow": 0}


@dataclass(slots=True, frozen=True)
class RuleHit:
    """一条命中记录。``rule`` 为空表示兜底标记。"""

    action: PermissionAction
    label: str
    rule: ScopedRule | None = None


def compile_ruleset(settings: PermissionSettings) -> RuleSet:
    """把配置折成规则集合。``settings.rules`` 非空时以它为准，否则从兼容映射现编译。"""
    builtin: list[ScopedRule] = [
        ScopedRule(
            "bash",
            pattern,
            action,
            "builtin",
            "builtin",
            tool="bash",
            text=rule_text("bash", pattern),
        )
        for pattern, action in BUILTIN_BASH_RULES.items()
    ]
    builtin.extend(
        ScopedRule(
            "paths",
            pattern,
            action,
            "builtin",
            "builtin",
            text=rule_text("paths", pattern),
        )
        for pattern, action in BUILTIN_PATH_RULES.items()
    )

    configured = settings.rules or tuple(_rules_from_tables(settings))
    return RuleSet(tuple((*builtin, *configured)))


def evaluate_rules(settings: PermissionSettings, request: PermissionRequest) -> PermissionDecision:
    """兼容入口：从一份设置编译规则并判定。"""
    context = PermissionContext(
        request=request,
        mode=settings.mode,
        workspace=request.cwd,
        restriction=settings.restriction,
        default=settings.default,
        project_trusted=settings.project_trusted,
    )
    return evaluate(compile_ruleset(settings), context)


def evaluate(ruleset: RuleSet, context: PermissionContext) -> PermissionDecision:
    """按模式硬限制与 ``deny > ask > allow`` 给出结论。"""
    request = context.request
    mode = context.mode

    restriction = context.restriction
    if restriction != "normal":
        blocked = mode_block_reason(restriction, request)
        if blocked is not None:
            label = f"restriction:{restriction}"
            return PermissionDecision(
                action="deny",
                reason=(
                    f"权限拒绝：{blocked}（规则 {label}）。"
                    "请改用只读工具，或请用户调整权限模式与规则。"
                ),
                rule=label,
                tool_name=request.tool_name,
                tool_call_id=request.tool_call_id,
                fingerprint=request.fingerprint,
                origin=None,
                matched=(),
            )

    hits = collect_hits(
        ruleset,
        request,
        mode=mode,
        restriction=restriction,
        default=context.default,
    )
    action = _strictest(hits)
    winner = next(
        (hit for hit in hits if hit.action == action and hit.rule is not None),
        next((hit for hit in hits if hit.action == action), hits[0]),
    )
    label = winner.label
    matched = _matched_rules(hits)
    origin = winner.rule.scope if winner.rule is not None else None

    if action == "deny":
        reason = f"权限拒绝：命中 {label}（deny）。请改用只读工具，或请用户调整权限模式与规则。"
    elif action == "allow":
        reason = f"权限允许：命中 {label}（allow）"
    else:
        reason = f"命中 {label}（ask）"
    return PermissionDecision(
        action=action,
        reason=reason,
        rule=label,
        tool_name=request.tool_name,
        tool_call_id=request.tool_call_id,
        fingerprint=request.fingerprint,
        origin=origin,
        matched=matched,
    )


def collect_hits(
    ruleset: RuleSet,
    request: PermissionRequest,
    *,
    mode: PermissionMode,
    restriction: PermissionRestriction,
    default: PermissionAction,
) -> list[RuleHit]:
    """收集全部命中与兜底，交给 :func:`_strictest` 合并。"""
    hits: list[RuleHit] = []
    seen: set[tuple[str, str, str, str, str | None, str | None]] = set()

    def add(rule: ScopedRule) -> None:
        key = (
            rule.table,
            rule.pattern,
            rule.effect,
            rule.scope,
            rule.tool,
            rule.param,
        )
        if key in seen:
            return
        seen.add(key)
        action = _effective_effect(rule.effect, mode)
        hits.append(
            RuleHit(
                action=action,
                label=rule.text
                or rule_text(rule.table, rule.pattern, tool=rule.tool, param=rule.param),
                rule=rule,
            )
        )

    for rule in ruleset.by_table("tools"):
        if _tool_rule_matches(rule, request):
            add(rule)

    if request.command is not None:
        _collect_bash_hits(
            ruleset,
            request,
            mode=mode,
            restriction=restriction,
            default=default,
            hits=hits,
            add=add,
        )

    path_hits: list[ScopedRule] = []
    for path in _path_variants(request):
        for rule in ruleset.by_table("paths"):
            if not _path_rule_applies(rule, request):
                continue
            if match_path(rule.pattern, path, request.cwd):
                add(rule)
                path_hits.append(rule)

    if request.host is not None:
        for rule in ruleset.by_table("domains"):
            if not _tool_pattern_matches(rule.tool, request.tool_name):
                continue
            if match_domain(rule.pattern, request.host):
                add(rule)

    if (
        request.external
        and request.tool_name in WRITE_TOOLS
        and mode != "full"
        and not any(rule.effect == "allow" for rule in path_hits)
    ):
        hits.append(RuleHit(action="ask", label="external_directory:工作目录之外的路径"))

    if request.escalation and mode != "full":
        hits.append(RuleHit(action="ask", label="sandbox:require_escalated"))

    if not hits:
        action = mode_default(mode, restriction, request.tool_name, default)
        hits.append(RuleHit(action=action, label="default:*"))
    return hits


def _collect_bash_hits(
    ruleset: RuleSet,
    request: PermissionRequest,
    *,
    mode: PermissionMode,
    restriction: PermissionRestriction,
    default: PermissionAction,
    hits: list[RuleHit],
    add: Callable[[ScopedRule], None],
) -> None:
    """逐段匹配命令；没有命中的段按模式兜底。"""
    fallback = mode_default(
        mode,
        restriction,
        "bash",
        "deny" if default == "deny" else "ask",
    )
    for segment in request.segments:
        matched = False
        for rule in ruleset.by_table("bash"):
            variants = (
                allow_variants(segment) if rule.effect == "allow" else segment_variants(segment)
            )
            if any(_bash_match(variant, rule.pattern) for variant in variants):
                matched = True
                add(rule)
        if not matched:
            hits.append(RuleHit(action=fallback, label="bash:*"))
    if request.dynamic and mode != "full":
        hits.append(RuleHit(action="ask", label="dynamic_command:命令包含动态求值"))


def _strictest(hits: list[RuleHit]) -> PermissionAction:
    return max((hit.action for hit in hits), key=lambda action: _ACTION_STRENGTH[action])


def _effective_effect(action: PermissionAction, mode: PermissionMode) -> PermissionAction:
    """``full`` 不再依赖常规审批：显式 ``ask`` 规则按允许处理，``deny`` 保持拒绝。"""
    if mode == "full" and action == "ask":
        return "allow"
    return action


def _tool_rule_matches(rule: ScopedRule, request: PermissionRequest) -> bool:
    if rule.param is None:
        return match_tool(request.tool_name, rule.pattern)
    if rule.tool is not None and not _tool_pattern_matches(rule.tool, request.tool_name):
        return False
    value = request.args.get(rule.param)
    if value is None:
        return False
    rendered = _render_value(value)
    return fnmatchcase(rendered, rule.pattern)


def _path_rule_applies(rule: ScopedRule, request: PermissionRequest) -> bool:
    return _tool_pattern_matches(rule.tool, request.tool_name)


def _tool_pattern_matches(pattern: str | None, tool_name: str) -> bool:
    return pattern is None or match_tool(tool_name, pattern)


def _render_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def _rules_from_tables(settings: PermissionSettings) -> Iterator[ScopedRule]:
    for pattern, action in settings.tools.items():
        yield ScopedRule("tools", pattern, action, "global", "settings", text=pattern)
    for pattern, action in settings.bash.items():
        yield ScopedRule(
            "bash",
            pattern,
            action,
            "global",
            "settings",
            tool="bash",
            text=rule_text("bash", pattern),
        )
    for pattern, action in settings.paths.items():
        yield ScopedRule(
            "paths",
            pattern,
            action,
            "global",
            "settings",
            text=rule_text("paths", pattern),
        )
    for pattern, action in settings.domains.items():
        yield ScopedRule(
            "domains",
            pattern,
            action,
            "global",
            "settings",
            tool="webfetch",
            text=rule_text("domains", pattern, tool="webfetch"),
        )


def _bash_match(segment: str, pattern: str) -> bool:
    return fnmatchcase(segment, pattern)


def _path_variants(request: PermissionRequest) -> tuple[str, ...]:
    values: list[str] = []
    for path in (*request.paths, *request.real_paths):
        if path not in values:
            values.append(path)
    return tuple(values)


def _matched_rules(hits: list[RuleHit]) -> tuple[RuleRef, ...]:
    ordered = sorted(
        (hit for hit in hits if hit.rule is not None),
        key=lambda hit: _ACTION_STRENGTH[hit.action],
        reverse=True,
    )
    rules: list[RuleRef] = []
    seen: set[tuple[str, str, str, str, str | None, str | None]] = set()
    for hit in ordered:
        assert hit.rule is not None
        rule = hit.rule
        key = (rule.table, rule.pattern, rule.effect, rule.scope, rule.tool, rule.param)
        if key in seen:
            continue
        seen.add(key)
        rules.append(rule)
    return tuple(rules)


__all__ = ["RuleHit", "collect_hits", "compile_ruleset", "evaluate", "evaluate_rules"]
