"""纯判定：把规则集合与一次请求折成 allow / ask / deny。

这一层不读文件、不等待批准、不改会话状态。:class:`~braid_coding_agent.permissions.engine.PermissionEngine`
负责批准与记忆，判定错在哪里可以直接用本模块的测试定位。

## 两个层次

**维度内按具体度**：工具、命令、路径、域名各是一组。同一组里取具体度最高的一条，
具体度相同再按 deny > ask > allow。

**维度之间按严重程度**：一组明确说 deny，另一组说 allow，结果是 deny。具体度只
解决同一组内部的冲突，不能让一条更具体的 allow 把另一组的 deny 盖掉。这条规则
堵住两类绕过：``tools: bash = deny`` 被某条命令 allow 放行，以及复合命令里一段
allow、另一段 deny 被 allow 的具体度压住。

``default`` 兜底只在没有任何显式维度命中时生效。模式只改这一条兜底的动作：
``full`` 把兜底 ``ask`` 变成 ``allow``，``accept-edits`` 只对写工具这样做。显式
规则的 ask / deny 不受模式影响。
"""

from __future__ import annotations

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
    PermissionAction,
    PermissionContext,
    PermissionDecision,
    PermissionRequest,
    PermissionSettings,
    RuleRef,
    RuleScope,
    RuleSet,
    ScopedRule,
)
from braid_coding_agent.permissions.policy import mode_block_reason, mode_default

_ACTION_STRENGTH: Mapping[PermissionAction, int] = {"deny": 2, "ask": 1, "allow": 0}


@dataclass(slots=True, frozen=True)
class RuleHit:
    """一条命中记录。``rule`` 为空表示模式、外部目录或动态命令的兜底标记。"""

    action: PermissionAction
    specificity: int
    label: str
    rule: ScopedRule | None = None


def compile_ruleset(settings: PermissionSettings) -> RuleSet:
    """把配置折成规则集合。``settings.rules`` 非空时以它为准，否则从四张表现编译。"""
    builtin: list[ScopedRule] = [
        ScopedRule("bash", pattern, action, "builtin", "builtin")
        for pattern, action in BUILTIN_BASH_RULES.items()
    ]
    builtin.extend(
        ScopedRule("paths", pattern, action, "builtin", "builtin")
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
        default=settings.default,
        project_trusted=settings.project_trusted,
    )
    return evaluate(compile_ruleset(settings), context)


def evaluate(ruleset: RuleSet, context: PermissionContext) -> PermissionDecision:
    """按模式硬限制、维度内具体度、维度间严重程度给出结论。"""
    request = context.request
    mode = context.mode

    if mode in ("read-only", "plan"):
        blocked = mode_block_reason(mode, request)
        if blocked is not None:
            label = f"mode:{mode}"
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

    winners, matched_hits = collect_hits(ruleset, request, default=context.default)
    winner = max(
        winners,
        key=lambda hit: (_ACTION_STRENGTH[hit.action], hit.specificity),
    )
    action = winner.action
    label = winner.label
    if winner.rule is None and winner.label in ("bash:*", "default:*"):
        relaxed = mode_default(mode, request.tool_name, action)
        if relaxed != action:
            action = relaxed
            label = f"mode:{mode}/{winner.label}"
    matched = _matched_rules(matched_hits)
    origin: RuleScope | None = winner.rule.scope if winner.rule is not None else None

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
    default: PermissionAction,
) -> tuple[list[RuleHit], list[RuleHit]]:
    """收集每个维度的胜出项与全部命中规则。

    返回 ``(维度胜出项, 全部命中规则)``。前者用于给出最终结论，后者用于展示与审计。
    """
    matched: list[RuleHit] = []
    seen: set[tuple[str, str, str, str]] = set()

    def add(rule: ScopedRule) -> RuleHit:
        key = (rule.table, rule.pattern, rule.effect, rule.scope)
        hit = RuleHit(
            action=rule.effect,
            specificity=_specificity(rule.pattern),
            label=f"{rule.table}:{rule.pattern}",
            rule=rule,
        )
        if key not in seen:
            seen.add(key)
            matched.append(hit)
        return hit

    dimensions: list[RuleHit] = []

    tool_hits = [
        add(rule)
        for rule in ruleset.by_table("tools")
        if match_tool(request.tool_name, rule.pattern)
    ]
    if tool_hits:
        dimensions.append(_specificity_winner(tool_hits))

    if request.command is not None:
        bash_hits = _bash_hits(ruleset, request, default, add)
        if bash_hits:
            dimensions.append(_bash_winner(bash_hits))

    path_hits: list[RuleHit] = []
    for path in _path_variants(request):
        for rule in ruleset.by_table("paths"):
            if match_path(rule.pattern, path, request.cwd):
                path_hits.append(add(rule))
    if path_hits:
        dimensions.append(_specificity_winner(path_hits))

    if request.host is not None:
        domain_hits = [
            add(rule)
            for rule in ruleset.by_table("domains")
            if match_domain(rule.pattern, request.host)
        ]
        if domain_hits:
            dimensions.append(_specificity_winner(domain_hits))

    if request.external:
        dimensions.append(
            RuleHit(
                action="ask",
                specificity=0,
                label="external_directory:工作目录之外的路径",
            )
        )

    if dimensions:
        return dimensions, matched
    return [RuleHit(action=default, specificity=-1, label="default:*")], matched


def _bash_hits(
    ruleset: RuleSet,
    request: PermissionRequest,
    default: PermissionAction,
    add: Callable[[ScopedRule], RuleHit],
) -> list[RuleHit]:
    """每个命令段先取段内胜出项，再交给调用方按严重程度合并。"""
    bash_default: PermissionAction = "deny" if default == "deny" else "ask"
    winners: list[RuleHit] = []
    for segment in request.segments:
        segment_hits: list[RuleHit] = []
        for rule in ruleset.by_table("bash"):
            variants = (
                allow_variants(segment) if rule.effect == "allow" else segment_variants(segment)
            )
            if any(_bash_match(variant, rule.pattern) for variant in variants):
                segment_hits.append(add(rule))
        segment_hits.append(RuleHit(action=bash_default, specificity=0, label="bash:*"))
        winners.append(_specificity_winner(segment_hits))
    if request.dynamic:
        winners.append(
            RuleHit(
                action="ask",
                specificity=0,
                label="dynamic_command:命令包含动态求值",
            )
        )
    return winners


def _specificity_winner(hits: list[RuleHit]) -> RuleHit:
    """维度内：具体度最高，具体度相同取最严。"""
    best = max(hit.specificity for hit in hits)
    return max(
        (hit for hit in hits if hit.specificity == best),
        key=lambda hit: _ACTION_STRENGTH[hit.action],
    )


def _bash_winner(hits: list[RuleHit]) -> RuleHit:
    """命令维度内：段与段之间按严重程度合并，严重程度相同取具体度高的。

    一段 deny 必须让整条命令 deny，哪怕另一段命中了一条更具体的 allow。
    """
    return max(
        hits,
        key=lambda hit: (_ACTION_STRENGTH[hit.action], hit.specificity),
    )


def _rules_from_tables(settings: PermissionSettings) -> Iterator[ScopedRule]:
    for pattern, action in settings.tools.items():
        yield ScopedRule("tools", pattern, action, "global", "settings")
    for pattern, action in settings.bash.items():
        yield ScopedRule("bash", pattern, action, "global", "settings")
    for pattern, action in settings.paths.items():
        yield ScopedRule("paths", pattern, action, "global", "settings")
    for pattern, action in settings.domains.items():
        yield ScopedRule("domains", pattern, action, "global", "settings")


def _specificity(pattern: str) -> int:
    return sum(1 for char in pattern if char not in "*?")


def _bash_match(segment: str, pattern: str) -> bool:
    return fnmatchcase(segment, pattern)


def _path_variants(request: PermissionRequest) -> tuple[str, ...]:
    values: list[str] = []
    for path in (*request.paths, *request.real_paths):
        if path not in values:
            values.append(path)
    return tuple(values)


def _matched_rules(hits: list[RuleHit]) -> tuple[RuleRef, ...]:
    ordered = sorted(hits, key=lambda hit: hit.specificity, reverse=True)
    rules: list[RuleRef] = []
    seen: set[tuple[str, str, str, str]] = set()
    for hit in ordered:
        if hit.rule is None:
            continue
        key = (hit.rule.table, hit.rule.pattern, hit.rule.effect, hit.rule.scope)
        if key in seen:
            continue
        seen.add(key)
        rules.append(hit.rule)
    return tuple(rules)


__all__ = ["RuleHit", "collect_hits", "compile_ruleset", "evaluate", "evaluate_rules"]
