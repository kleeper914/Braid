"""``/permission`` 的参数解析与执行。

解析是纯函数，执行只依赖 :class:`~braid_coding_agent.permissions.engine.PermissionEngine`
与 :class:`~braid_coding_agent.permissions.store.PermissionStore`。REPL 与 TUI 各自把
返回的行渲染成自己的样式，命令语义只有这一份实现。

## 语法

```text
/permission
/permission show [tools|bash|paths|domains|all]
/permission mode [default|auto|full] [--project|--global]
/permission allow|ask|deny <表> <模式> [--project|--global] [--force]
/permission remove <表> <模式> [--project|--global]
/permission reset [session|project|global] [--yes]
/permission trust [--revoke]
```

模式里可以有空格，写法是 ``/permission allow bash "git status*"``。没有加引号时，
剩余 token 会用空格拼回一个模式，减少输入负担。
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from braid_coding_agent.permissions.engine import PermissionEngine
from braid_coding_agent.permissions.model import (
    PERMISSION_MODES,
    RULE_SCOPES,
    RULE_TABLES,
    PermissionAction,
    PermissionMode,
    RuleScope,
    RuleTable,
    ScopedRule,
)
from braid_coding_agent.permissions.policy import (
    mode_display,
    mode_label,
    restriction_label,
)
from braid_coding_agent.permissions.rules import rule_text
from braid_coding_agent.permissions.store import PermissionStore, PermissionStoreError
from braid_coding_agent.sandbox.backend import SandboxUnavailableError

type CommandVerb = Literal[
    "status", "show", "mode", "allow", "ask", "deny", "remove", "reset", "trust"
]

_VERBS: tuple[CommandVerb, ...] = (
    "status",
    "show",
    "mode",
    "allow",
    "ask",
    "deny",
    "remove",
    "reset",
    "trust",
)
_SCOPE_LABELS: dict[RuleScope, str] = {
    "builtin": "内置",
    "global": "全局",
    "project": "项目",
    "session": "会话",
}


class PermissionCommandError(ValueError):
    """命令参数不可用。REPL 打印它，不退出。"""


@dataclass(slots=True, frozen=True)
class PermissionCommand:
    """解析后的命令。"""

    verb: CommandVerb
    table: RuleTable | None = None
    pattern: str | None = None
    mode: PermissionMode | None = None
    scope: RuleScope | None = None
    target: str | None = None
    force: bool = False
    yes: bool = False
    revoke: bool = False


@dataclass(slots=True, frozen=True)
class PermissionCommandResult:
    """命令输出。``lines`` 是 ``(role, text)``，role 取 notice / error / plain / dim。"""

    lines: tuple[tuple[str, str], ...]
    changed: bool = False


def parse_permission_command(args: str) -> PermissionCommand:
    """把 ``/permission`` 后面的原文解析成命令。"""
    try:
        tokens = shlex.split(args)
    except ValueError as exc:
        raise PermissionCommandError(f"参数引号不匹配：{exc}") from exc
    if not tokens:
        return PermissionCommand("status")

    verb = tokens[0].lower()
    if verb not in _VERBS:
        raise PermissionCommandError(
            f"未知子命令 {verb}；可用：show、mode、allow、ask、deny、remove、reset、trust"
        )
    cast_verb = verb

    scope: RuleScope | None = None
    force = False
    yes = False
    revoke = False
    positional: list[str] = []
    for token in tokens[1:]:
        if token == "--project":
            if scope == "global":
                raise PermissionCommandError("--project 与 --global 只能选一个")
            scope = "project"
        elif token == "--global":
            if scope == "project":
                raise PermissionCommandError("--project 与 --global 只能选一个")
            scope = "global"
        elif token == "--force":
            force = True
        elif token == "--yes":
            yes = True
        elif token == "--revoke":
            revoke = True
        elif token.startswith("--"):
            raise PermissionCommandError(f"未知参数 {token}")
        else:
            positional.append(token)

    match cast_verb:
        case "status":
            _require_no_positional(positional, "/permission")
            _reject_file_flags(scope, "status")
            return PermissionCommand("status", force=force, yes=yes, revoke=revoke)
        case "show":
            if len(positional) > 1:
                raise PermissionCommandError(
                    "用法：/permission show [tools|bash|paths|domains|all]"
                )
            target = positional[0].lower() if positional else "all"
            if target != "all" and target not in RULE_TABLES:
                raise PermissionCommandError(
                    f"未知规则表 {target}；可用：{', '.join((*RULE_TABLES, 'all'))}"
                )
            _reject_file_flags(scope, "show")
            return PermissionCommand("show", target=target, force=force, yes=yes, revoke=revoke)
        case "mode":
            if len(positional) > 1:
                raise PermissionCommandError(
                    "用法：/permission mode [default|auto|full] [--project|--global]"
                )
            mode: PermissionMode | None = None
            if positional:
                name = positional[0]
                if name not in PERMISSION_MODES:
                    raise PermissionCommandError(
                        f"未知模式 {name}；可用：{', '.join(PERMISSION_MODES)}"
                    )
                mode = name
            return PermissionCommand(
                "mode", mode=mode, scope=scope, force=force, yes=yes, revoke=revoke
            )
        case "allow" | "ask" | "deny":
            table, pattern = _table_and_pattern(positional, cast_verb)
            return PermissionCommand(
                cast_verb,
                table=table,
                pattern=pattern,
                scope=scope or "session",
                force=force,
                yes=yes,
                revoke=revoke,
            )
        case "remove":
            table, pattern = _table_and_pattern(positional, cast_verb)
            return PermissionCommand(
                "remove",
                table=table,
                pattern=pattern,
                scope=scope,
                force=force,
                yes=yes,
                revoke=revoke,
            )
        case "reset":
            if len(positional) > 1:
                raise PermissionCommandError(
                    "用法：/permission reset [session|project|global] [--yes]"
                )
            target = positional[0].lower() if positional else "session"
            if target not in RULE_SCOPES or target == "builtin":
                raise PermissionCommandError(
                    f"未知重置范围 {target}；可用：session、project、global"
                )
            return PermissionCommand(
                "reset",
                target=target,
                force=force,
                yes=yes,
                revoke=revoke,
            )
        case "trust":
            _require_no_positional(positional, "/permission trust")
            _reject_file_flags(scope, "trust")
            return PermissionCommand("trust", force=force, yes=yes, revoke=revoke)
    raise PermissionCommandError(f"未知子命令 {verb}")


def execute_permission_command(
    command: PermissionCommand,
    engine: PermissionEngine,
    store: PermissionStore | None = None,
) -> PermissionCommandResult:
    """执行命令。所有失败都折成 error 行，不抛给 REPL。"""
    target_store = store if store is not None else engine.store
    match command.verb:
        case "status":
            return _status(engine)
        case "show":
            return _show(engine, command.target or "all")
        case "mode":
            return _mode(engine, command, target_store)
        case "allow" | "ask" | "deny":
            return _add_rule(engine, command, target_store)
        case "remove":
            return _remove_rule(engine, command, target_store)
        case "reset":
            return _reset(engine, command, target_store)
        case "trust":
            return _trust(engine, command, target_store)


def _status(engine: PermissionEngine) -> PermissionCommandResult:
    settings = engine.settings
    counts = _scope_counts(engine)
    trusted = "已信任" if settings.project_trusted else "未信任（只采用 deny 规则）"
    lines: list[tuple[str, str]] = [
        (
            "notice",
            f"权限模式 {mode_display(settings.mode, settings.restriction)} · "
            f"限制 {restriction_label(settings.restriction)} · "
            f"默认动作 {settings.default}",
        ),
        ("plain", "可用模式："),
    ]
    for mode in PERMISSION_MODES:
        marker = "→" if mode == settings.mode else " "
        lines.append(("plain", f"  {marker} {mode:<8} {mode_label(mode)}"))
    lines.append(
        (
            "plain",
            f"规则：{engine.rule_count} 条（内置 {counts['builtin']} / "
            f"全局 {counts['global']} / 项目 {counts['project']} / "
            f"会话 {counts['session']}）",
        )
    )
    store = engine.store
    if store is None:
        lines.append(("dim", "规则文件：本次运行没有规则存储"))
    else:
        lines.append(
            (
                "plain",
                f"规则文件：全局 {store.global_path} · 项目 {store.project_path} · "
                f"信任记录 {store.trust_path}",
            )
        )
    lines.append(("plain", f"项目配置：{trusted}"))
    approved = sorted(engine.approved_fingerprints)
    lines.append(
        (
            "plain",
            f"本会话已批准 {len(approved)} 类操作 · "
            f"批准等待上限 {settings.approval_timeout_seconds:g} 秒",
        )
    )
    for fingerprint in approved:
        lines.append(("plain", f"  · {fingerprint}"))
    reviewer = settings.reviewer
    reviewer_state = "启用" if reviewer.enabled else "停用"
    reviewer_model = reviewer.model or "沿用主会话模型"
    lines.append(
        (
            "plain",
            f"Reviewer（auto 模式）：{reviewer_state} · 模型 {reviewer_model} · "
            f"思考强度 {reviewer.thinking_level} · 超时 {reviewer.timeout_seconds:g} 秒 · "
            f"上下文 {reviewer.context_messages} 条 / {reviewer.max_context_chars} 字符 · "
            f"证据 {reviewer.max_evidence_files} 个文件 / {reviewer.max_evidence_bytes} 字节",
        )
    )
    sandbox = engine.sandbox_summary()
    if sandbox is None or sandbox.mode == "off":
        lines.append(("dim", "沙箱边界：未装配，命令按当前用户权限运行"))
    else:
        boundary = (
            f"沙箱边界：{sandbox.mode} · {sandbox.backend} · "
            f"文件系统 {sandbox.filesystem} · 网络 {sandbox.network}"
        )
        if sandbox.proxy is not None:
            boundary += f" · 代理 {sandbox.proxy}"
        lines.append(("plain", boundary))
        if sandbox.note is not None:
            lines.append(("plain", f"沙箱注意：{sandbox.note}"))
    lines.append(("notice", "规则明细："))
    lines.extend(_rule_lines(engine, engine.rules))
    recent = engine.recent
    if not recent:
        lines.append(("dim", "最近没有权限判定"))
    else:
        lines.append(("notice", f"最近判定（{len(recent)} 条）："))
        for decision in recent:
            detail = f"  {decision.action} {decision.tool_name} · {decision.rule}"
            if decision.risk is not None:
                detail += f" · 风险 {decision.risk.level}"
            if decision.scope is not None:
                detail += f" · 授权 {decision.scope}"
            lines.append(("plain", detail))
            if decision.reason:
                lines.append(("dim", f"    理由：{decision.reason}"))
    lines.append(
        (
            "dim",
            "管理：/permission-mode 切换模式 · /permission show [表] 只看规则 · "
            "/permission-rules 打开规则面板",
        )
    )
    return PermissionCommandResult(tuple(lines))


def _show(engine: PermissionEngine, target: str) -> PermissionCommandResult:
    rules = engine.rules
    if target != "all":
        rules = tuple(rule for rule in rules if rule.table == target)
    if not rules:
        return PermissionCommandResult((("dim", "没有匹配的规则"),))
    return PermissionCommandResult(tuple(_rule_lines(engine, rules)))


def _rule_lines(engine: PermissionEngine, rules: tuple[ScopedRule, ...]) -> list[tuple[str, str]]:
    """按来源分组展示规则。空分组不占行。"""
    lines: list[tuple[str, str]] = []
    for scope in RULE_SCOPES:
        subset = [rule for rule in rules if rule.scope == scope]
        if not subset:
            continue
        header = f"[{_SCOPE_LABELS[scope]}] {len(subset)} 条"
        if scope == "project" and not engine.settings.project_trusted:
            header += "（项目未信任，只显示 deny 规则）"
        lines.append(("notice", header))
        for rule in subset:
            source = f"  ← {rule.source}" if rule.source and scope != "builtin" else ""
            display = rule.text or f'{rule.table} "{rule.pattern}"'
            lines.append(
                (
                    "plain",
                    f"  {display}  {rule.effect}{source}",
                )
            )
    return lines


def _mode(
    engine: PermissionEngine, command: PermissionCommand, store: PermissionStore | None
) -> PermissionCommandResult:
    if command.mode is None:
        lines: list[tuple[str, str]] = [("notice", "可用模式：")]
        for mode in PERMISSION_MODES:
            marker = "→" if mode == engine.settings.mode else " "
            lines.append(("plain", f" {marker} {mode:<12} {mode_label(mode)}"))
        lines.append(
            (
                "notice",
                f"当前：{mode_display(engine.settings.mode, engine.settings.restriction)}"
                f"（{restriction_label(engine.settings.restriction)}）",
            )
        )
        return PermissionCommandResult(tuple(lines))

    mode = command.mode
    scope = command.scope
    if scope is None:
        try:
            previous = engine.set_mode(mode)
        except SandboxUnavailableError as exc:
            return PermissionCommandResult((("error", f"无法切换模式：{exc.message()}"),))
        return PermissionCommandResult(
            (
                (
                    "notice",
                    f"权限模式已切换：{previous} → {mode}（仅本次会话；"
                    "加 --project 或 --global 写入规则文件）",
                ),
            ),
            changed=True,
        )

    if store is None:
        return PermissionCommandResult((("error", "本次运行没有规则存储，不能写入模式"),))
    if scope == "project" and not engine.settings.project_trusted and not command.force:
        return PermissionCommandResult(
            (("error", "项目配置尚未信任；先运行 /permission trust 或加 --force"),)
        )
    try:
        previous = engine.set_mode(mode)
    except SandboxUnavailableError as exc:
        return PermissionCommandResult((("error", f"无法切换模式：{exc.message()}"),))
    try:
        store.write_mode(mode, scope=scope)
    except PermissionStoreError as exc:
        engine.set_mode(previous)
        return PermissionCommandResult((("error", f"写入模式失败：{exc}"),))
    return PermissionCommandResult(
        (
            (
                "notice",
                f"权限模式已切换并写入{_SCOPE_LABELS[scope]}规则文件：{previous} → {mode}",
            ),
        ),
        changed=True,
    )


def _add_rule(
    engine: PermissionEngine, command: PermissionCommand, store: PermissionStore | None
) -> PermissionCommandResult:
    table = command.table
    pattern = command.pattern
    if table is None or pattern is None:
        return PermissionCommandResult((("error", "缺少规则表或模式"),))
    effect = cast(PermissionAction, command.verb)
    scope = command.scope or "session"
    rule = ScopedRule(
        table,
        pattern,
        effect,
        scope,
        str(store.project_path)
        if scope == "project" and store is not None
        else (str(store.global_path) if scope == "global" and store is not None else "session"),
        text=rule_text(table, pattern),
    )

    if scope == "session":
        deny = _exact_deny(engine, table, pattern)
        if effect == "allow" and deny is not None:
            if deny.scope == "builtin":
                note = f"同一模式已被内置 deny 规则拒绝（{deny.text}）；这条 allow 不会生效。"
            else:
                note = (
                    f"同一模式已有 deny（来源 {_SCOPE_LABELS[deny.scope]}）；"
                    "这条 allow 不会生效。先移除那条 deny。"
                )
            return PermissionCommandResult((("error", note),))
        engine.add_rule(rule)
        return PermissionCommandResult(
            (("notice", f'已添加会话规则：{table} "{pattern}" = {effect}'),),
            changed=True,
        )

    if store is None:
        return PermissionCommandResult((("error", "本次运行没有规则存储，不能写入文件"),))
    if scope == "project" and not engine.settings.project_trusted and not command.force:
        return PermissionCommandResult(
            (("error", "项目配置尚未信任；先运行 /permission trust 或加 --force"),)
        )
    try:
        store.append_rule(rule, replace=command.force)
    except PermissionStoreError as exc:
        return PermissionCommandResult((("error", f"写入规则失败：{exc}"),))
    engine.add_base_rule(rule)
    lines: list[tuple[str, str]] = [
        (
            "notice",
            f'已写入{_SCOPE_LABELS[scope]}规则：{table} "{pattern}" = {effect}',
        )
    ]
    if scope == "project" and not engine.settings.project_trusted:
        lines.append(("dim", "项目未信任；这条规则只在本次会话生效，下次启动会被忽略。"))
    return PermissionCommandResult(tuple(lines), changed=True)


def _remove_rule(
    engine: PermissionEngine, command: PermissionCommand, store: PermissionStore | None
) -> PermissionCommandResult:
    table = command.table
    pattern = command.pattern
    if table is None or pattern is None:
        return PermissionCommandResult((("error", "缺少规则表或模式"),))
    matches = [rule for rule in engine.rules if (rule.table, rule.pattern) == (table, pattern)]
    if not matches:
        return PermissionCommandResult((("error", f'没有找到规则：{table} "{pattern}"'),))
    if command.scope is not None:
        matches = [rule for rule in matches if rule.scope == command.scope]
        if not matches:
            return PermissionCommandResult(
                (("error", f"{_SCOPE_LABELS[command.scope]}里没有这条规则"),)
            )
    else:
        session_matches = [rule for rule in matches if rule.scope == "session"]
        if session_matches:
            matches = session_matches
    if any(rule.scope == "builtin" for rule in matches):
        return PermissionCommandResult(
            (
                (
                    "error",
                    f'内置规则 {table} "{pattern}" 由代码固定，不能在运行时删除。',
                ),
            )
        )
    rule = matches[0]
    if rule.scope == "session":
        if not engine.remove_rule(rule):
            return PermissionCommandResult((("error", "删除会话规则失败"),))
        return PermissionCommandResult(
            (("notice", f'已删除会话规则：{table} "{pattern}"'),), changed=True
        )

    if store is None:
        return PermissionCommandResult((("error", "本次运行没有规则存储，不能删除文件里的规则"),))
    if rule.source != str(_path_for(store, rule.scope)):
        return PermissionCommandResult(
            (
                (
                    "error",
                    f"这条规则来自 {rule.source}，请直接编辑该配置文件；"
                    "运行时命令只删除 permissions.json 里的规则。",
                ),
            )
        )
    if not store.remove_rule(rule):
        return PermissionCommandResult((("error", "规则文件里没有这条规则"),))
    engine.remove_base_rule(rule)
    return PermissionCommandResult(
        (
            (
                "notice",
                f'已删除{_SCOPE_LABELS[rule.scope]}规则：{table} "{pattern}"',
            ),
        ),
        changed=True,
    )


def _reset(
    engine: PermissionEngine, command: PermissionCommand, store: PermissionStore | None
) -> PermissionCommandResult:
    target = command.target or "session"
    if target == "session":
        rules = engine.reset_session_rules()
        approvals = len(engine.approved_fingerprints)
        engine.clear_approvals()
        return PermissionCommandResult(
            (
                (
                    "notice",
                    f"已清空本会话批准 {approvals} 类操作与 {rules} 条会话规则",
                ),
            ),
            changed=True,
        )
    if target not in ("project", "global"):
        return PermissionCommandResult((("error", f"未知重置范围 {target}"),))
    scope = cast(RuleScope, target)
    if not command.yes:
        return PermissionCommandResult(
            (
                (
                    "notice",
                    f"将清空{_SCOPE_LABELS[scope]}规则文件与内存规则。确认请加 --yes。",
                ),
            )
        )
    if store is None:
        return PermissionCommandResult((("error", "本次运行没有规则存储，不能清空文件"),))
    try:
        count = store.reset(scope=scope)
    except PermissionStoreError as exc:
        return PermissionCommandResult((("error", f"清空规则失败：{exc}"),))
    engine.reset_base_rules(scope, source=str(_path_for(store, scope)))
    return PermissionCommandResult(
        (("notice", f"已清空{_SCOPE_LABELS[scope]}运行时规则 {count} 条"),), changed=True
    )


def _trust(
    engine: PermissionEngine, command: PermissionCommand, store: PermissionStore | None
) -> PermissionCommandResult:
    if store is None:
        return PermissionCommandResult((("error", "本次运行没有规则存储，不能记录项目信任"),))
    if command.revoke:
        removed = store.revoke_project()
        engine.set_project_trusted(False)
        if not removed:
            return PermissionCommandResult((("notice", "这个项目本来就不在信任表里"),))
        return PermissionCommandResult(
            (("notice", "已撤销项目信任；项目配置的 allow / ask 规则下次启动不再生效"),),
            changed=True,
        )
    try:
        record = store.remember_project()
    except PermissionStoreError as exc:
        return PermissionCommandResult((("error", f"写入项目信任失败：{exc}"),))
    engine.set_project_trusted(True)
    return PermissionCommandResult(
        (
            (
                "notice",
                f"已信任项目 {store.cwd}（指纹 {record.fingerprint[:12]}）。"
                "项目配置的 allow / ask 规则将在下次启动时生效；"
                "本次会话仍按已加载的规则判定。",
            ),
        ),
        changed=True,
    )


def _scope_counts(engine: PermissionEngine) -> dict[RuleScope, int]:
    counts: dict[RuleScope, int] = {scope: 0 for scope in RULE_SCOPES}
    for rule in engine.rules:
        counts[rule.scope] += 1
    return counts


def _exact_deny(engine: PermissionEngine, table: RuleTable, pattern: str) -> ScopedRule | None:
    for rule in engine.rules:
        if rule.table == table and rule.pattern == pattern and rule.effect == "deny":
            return rule
    return None


def _path_for(store: PermissionStore, scope: RuleScope) -> Path:
    return store.global_path if scope == "global" else store.project_path


def _table_and_pattern(positional: list[str], verb: CommandVerb) -> tuple[RuleTable, str]:
    if len(positional) < 2:
        raise PermissionCommandError(f"用法：/permission {verb} <tools|bash|paths|domains> <模式>")
    table = positional[0].lower()
    if table not in RULE_TABLES:
        raise PermissionCommandError(f"未知规则表 {table}；可用：{', '.join(RULE_TABLES)}")
    pattern = " ".join(positional[1:]).strip()
    if not pattern:
        raise PermissionCommandError("规则的模式不能为空")
    return table, pattern


def _require_no_positional(positional: list[str], usage: str) -> None:
    if positional:
        raise PermissionCommandError(f"{usage} 不接受参数，收到：{' '.join(positional)}")


def _reject_file_flags(scope: RuleScope | None, verb: str) -> None:
    if scope is not None:
        raise PermissionCommandError(f"/permission {verb} 不接受 --project 或 --global")


__all__ = [
    "PermissionCommand",
    "PermissionCommandError",
    "PermissionCommandResult",
    "execute_permission_command",
    "parse_permission_command",
]
