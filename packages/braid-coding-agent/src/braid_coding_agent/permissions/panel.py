"""``/permission-rules`` 面板的状态与操作。

面板只管理三张可编辑列表：``allow``、``ask``、``deny``。内置的凭证拒绝与破坏性
命令拒绝不在列表里，也不能从这里删除。REPL 用逐行命令驱动这个状态机，TUI 用
方向键与单键驱动同一套操作。
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from braid_coding_agent.permissions.engine import PermissionEngine
from braid_coding_agent.permissions.model import (
    PERMISSION_ACTIONS,
    PermissionAction,
    RuleScope,
    ScopedRule,
)
from braid_coding_agent.permissions.rules import (
    PermissionRuleError,
    parse_rule,
    rule_text,
)
from braid_coding_agent.permissions.store import PermissionStore, PermissionStoreError

_EFFECT_ORDER: tuple[PermissionAction, ...] = ("allow", "ask", "deny")
_SCOPE_LABELS: dict[RuleScope, str] = {
    "builtin": "内置",
    "global": "全局",
    "project": "项目",
    "session": "会话",
}


class PermissionRulesError(ValueError):
    """面板命令不可用。"""


@dataclass(slots=True, frozen=True)
class RuleRow:
    """面板里的一行。"""

    rule: ScopedRule
    editable: bool

    @property
    def text(self) -> str:
        return self.rule.text or rule_text(
            self.rule.table,
            self.rule.pattern,
            tool=self.rule.tool,
            param=self.rule.param,
        )

    def line(self) -> str:
        suffix = "" if self.editable else "（只读）"
        return f"{self.rule.effect:<5} {self.text}  [{_SCOPE_LABELS[self.rule.scope]}]{suffix}"


@dataclass(slots=True, frozen=True)
class PermissionRulesView:
    """一帧可直接交给渲染层的内容。"""

    title: str
    lines: tuple[str, ...]
    selected: int = -1
    hint: str = ""
    message: str = ""


class PermissionRulesPanel:
    """权限规则面板的状态机。"""

    def __init__(self, engine: PermissionEngine, store: PermissionStore | None = None) -> None:
        self._engine = engine
        self._store = store if store is not None else engine.store
        self._cursor = 0
        self._message = ""
        self._scope: RuleScope = (
            "project" if self._store is not None and engine.settings.project_trusted else "session"
        )
        self._effect: PermissionAction = "allow"

    @property
    def scope(self) -> RuleScope:
        return self._scope

    @property
    def effect(self) -> PermissionAction:
        return self._effect

    def rows(self) -> tuple[RuleRow, ...]:
        rules = sorted(
            (rule for rule in self._engine.rules if rule.scope != "builtin"),
            key=lambda rule: (
                _EFFECT_ORDER.index(rule.effect),
                rule.text or rule_text(rule.table, rule.pattern, tool=rule.tool, param=rule.param),
            ),
        )
        return tuple(RuleRow(rule, self._editable(rule)) for rule in rules)

    def view(self, capacity: int) -> PermissionRulesView:
        rows = self.rows()
        header = (
            f"作用域 {_SCOPE_LABELS[self._scope]} · 新规则类别 {self._effect} · "
            f"可编辑 {sum(1 for row in rows if row.editable)} 条"
        )
        if not rows:
            return PermissionRulesView(
                title="权限规则",
                lines=(header, "还没有运行时规则。", "输入 allow/ask/deny 加规则文本即可添加。"),
                hint=self._hint(),
                message=self._message,
            )
        size = max(3, capacity)
        index = min(self._cursor, len(rows) - 1)
        start = 0 if len(rows) <= size else max(0, min(index - size // 2, len(rows) - size))
        window = rows[start : start + size]
        return PermissionRulesView(
            title="权限规则",
            lines=(header, *(row.line() for row in window)),
            selected=1 + index - start,
            hint=self._hint(),
            message=self._message,
        )

    def move(self, delta: int) -> None:
        rows = self.rows()
        if not rows:
            self._cursor = 0
            return
        self._cursor = (self._cursor + delta) % len(rows)

    def selected(self) -> RuleRow | None:
        rows = self.rows()
        if not rows:
            return None
        return rows[min(self._cursor, len(rows) - 1)]

    def set_effect(self, effect: PermissionAction) -> None:
        if effect not in PERMISSION_ACTIONS:
            raise PermissionRulesError(f"未知类别 {effect}；可用：allow、ask、deny")
        self._effect = effect
        self._message = f"新规则将加入 {effect}"

    def set_scope(self, scope: RuleScope) -> None:
        if scope not in ("session", "project", "global"):
            raise PermissionRulesError(f"未知作用域 {scope}；可用：session、project、global")
        if scope == "project" and (
            self._store is None or not self._engine.settings.project_trusted
        ):
            raise PermissionRulesError("项目配置尚未信任；先运行 /permission trust")
        if scope != "session" and self._store is None:
            raise PermissionRulesError("本次运行没有规则存储，只能写会话规则")
        self._scope = scope
        self._message = f"新规则写入{_SCOPE_LABELS[scope]}规则"

    def cycle_scope(self) -> None:
        """按会话 → 项目 → 全局循环；项目未信任时跳过项目。"""
        trusted = self._store is not None and self._engine.settings.project_trusted
        order: tuple[RuleScope, ...] = (
            ("session", "project", "global") if trusted else ("session", "global")
        )
        self.set_scope(order[(order.index(self._scope) + 1) % len(order)])

    def add(
        self,
        text: str,
        *,
        effect: PermissionAction | None = None,
        scope: RuleScope | None = None,
        force: bool = False,
    ) -> str:
        target_effect = effect or self._effect
        target_scope = scope or self._scope
        try:
            parsed = parse_rule(text)
            rule = parsed.to_scoped(
                target_effect,
                target_scope,
                self._source_for(target_scope),
            )
        except PermissionRuleError as exc:
            raise PermissionRulesError(str(exc)) from exc
        if target_scope == "session":
            self._engine.add_rule(rule)
            self._message = f"已添加会话规则：{rule.text or text} = {target_effect}"
            return self._message
        if self._store is None:
            raise PermissionRulesError("本次运行没有规则存储，不能写入文件")
        try:
            self._store.append_rule(rule, replace=force)
        except PermissionStoreError as exc:
            raise PermissionRulesError(str(exc)) from exc
        self._engine.add_base_rule(rule)
        self._message = (
            f"已写入{_SCOPE_LABELS[target_scope]}规则：{rule.text or text} = {target_effect}"
        )
        return self._message

    def remove(self, *, row: RuleRow | None = None, effect: PermissionAction | None = None) -> str:
        target = row or self.selected()
        if target is None:
            raise PermissionRulesError("没有选中的规则")
        if effect is not None and target.rule.effect != effect:
            raise PermissionRulesError(f"选中的规则在 {target.rule.effect} 里，不在 {effect} 里")
        if not target.editable:
            raise PermissionRulesError("这条规则来自 settings.json 或内置规则，请直接编辑文件")
        rule = target.rule
        if rule.scope == "session":
            self._engine.remove_rule(rule)
        else:
            if self._store is None:
                raise PermissionRulesError("本次运行没有规则存储")
            try:
                removed = self._store.remove_rule(rule)
            except PermissionStoreError as exc:
                raise PermissionRulesError(str(exc)) from exc
            if not removed:
                raise PermissionRulesError("运行时文件里没有这条规则")
            self._engine.remove_base_rule(rule)
        self._message = f"已删除：{target.text}"
        self._clamp_cursor()
        return self._message

    def move_selected(self, effect: PermissionAction) -> str:
        target = self.selected()
        if target is None:
            raise PermissionRulesError("没有选中的规则")
        if not target.editable:
            raise PermissionRulesError("这条规则不能在这里改类别")
        if target.rule.effect == effect:
            self._message = f"{target.text} 已经在 {effect}"
            return self._message
        rule = replace(target.rule, effect=effect)
        if rule.scope == "session":
            self._engine.remove_rule(target.rule)
            self._engine.add_rule(rule)
        else:
            if self._store is None:
                raise PermissionRulesError("本次运行没有规则存储")
            try:
                self._store.move_rule(rule, effect)
            except PermissionStoreError as exc:
                raise PermissionRulesError(str(exc)) from exc
            self._engine.remove_base_rule(target.rule)
            self._engine.add_base_rule(rule)
        self._message = f"已移动：{target.text} → {effect}"
        return self._message

    def command(self, text: str) -> str:
        """执行一行面板命令。返回反馈文本；``quit`` 返回空串由调用方处理。"""
        tokens = text.strip().split(maxsplit=1)
        if not tokens:
            return ""
        verb = tokens[0].lower()
        rest = tokens[1].strip() if len(tokens) > 1 else ""
        if verb in ("q", "quit", "exit"):
            return ""
        if verb in PERMISSION_ACTIONS:
            if not rest:
                raise PermissionRulesError(f"用法：{verb} <规则>")
            return self.add(rest, effect=verb)
        if verb == "remove":
            if not rest:
                return self.remove()
            effect, rule_text_value = _split_remove(rest)
            match = self._find(rule_text_value, effect)
            if match is None:
                raise PermissionRulesError(f"没有找到规则：{rule_text_value}")
            return self.remove(row=match)
        if verb == "move":
            if not rest:
                raise PermissionRulesError("用法：move <allow|ask|deny>")
            return self.move_selected(rest.lower())  # type: ignore[arg-type]
        if verb == "scope":
            self.set_scope(rest.lower())  # type: ignore[arg-type]
            return self._message
        if verb == "effect":
            self.set_effect(rest.lower())  # type: ignore[arg-type]
            return self._message
        if verb == "list":
            return self._message or "已刷新"
        raise PermissionRulesError(
            f"未知面板命令 {verb}；可用：allow、ask、deny、remove、move、scope、effect、list、quit"
        )

    def set_message(self, text: str) -> None:
        self._message = text

    def _find(self, text: str, effect: PermissionAction | None) -> RuleRow | None:
        normalized = text.strip()
        for row in self.rows():
            if effect is not None and row.rule.effect != effect:
                continue
            if row.text == normalized or row.rule.pattern == normalized:
                return row
        return None

    def _editable(self, rule: ScopedRule) -> bool:
        if rule.scope == "session":
            return True
        if rule.scope == "builtin":
            return False
        return rule.source.endswith("permissions.json")

    def _source_for(self, scope: RuleScope) -> str:
        if scope == "session":
            return "session"
        if self._store is None:
            return ""
        return str(self._store.project_path if scope == "project" else self._store.global_path)

    def _clamp_cursor(self) -> None:
        total = len(self.rows())
        self._cursor = max(0, min(self._cursor, total - 1))

    def _hint(self) -> str:
        return (
            "↑↓ 选择 · d 删除 · m 移到当前类别 · 1/2/3 选类别 · s 切作用域 · "
            "输入 allow/ask/deny <规则> 添加 · Esc 关闭"
            if self._scope != "session"
            else (
                "↑↓ 选择 · d 删除 · m 移到当前类别 · 1/2/3 选类别 · "
                "s 切作用域 · 输入规则添加 · Esc 关闭"
            )
        )


def _split_remove(text: str) -> tuple[PermissionAction | None, str]:
    tokens = text.split(maxsplit=1)
    if tokens and tokens[0].lower() in PERMISSION_ACTIONS and len(tokens) > 1:
        return tokens[0].lower(), tokens[1].strip()  # type: ignore[return-value]
    return None, text


__all__ = [
    "PermissionRulesError",
    "PermissionRulesPanel",
    "PermissionRulesView",
    "RuleRow",
]
