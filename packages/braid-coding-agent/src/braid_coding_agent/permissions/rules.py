"""Claude Code 风格的权限规则解析。

规则写成 ``Tool`` 或 ``Tool(specifier)``。工具名、命令、路径、域名与参数各自有
独立的匹配函数，解析层只负责把一行文本变成 :class:`ParsedRule`，不读配置、不
判定动作。

## 工具名

内置工具使用小写名称（``bash``、``read``、``write``），规则里可以写 Claude Code
的展示名（``Bash``、``Read``、``Write``）。MCP 工具保持 ``mcp__server__tool``
的形式，允许在任意位置写 ``*``。

## 匹配粒度

- ``Bash`` 与 ``Bash(*)`` 匹配全部命令；``Bash(git status *)`` 按命令前缀匹配，
  ``*`` 可以跨过空格。
- ``Read``、``Write``、``Edit``、``Grep``、``Glob``、``LS`` 的括号里是路径。
  ``./`` 相对项目根目录，``~/`` 相对用户目录，``//`` 是绝对路径。
- ``WebFetch(domain:example.com)`` 与 ``WebSearch(domain:...)`` 按主机匹配。
- ``Bash(run_in_background:true)`` 这类顶层参数规则只匹配一个参数。

解析失败就地抛出 :class:`PermissionRuleError`，不猜测用户的意思。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from braid_coding_agent.tools.path_utils import to_posix

if TYPE_CHECKING:
    from braid_coding_agent.permissions.model import (
        PermissionAction,
        RuleScope,
        RuleTable,
        ScopedRule,
    )

type RuleKind = Literal["tool", "bash", "path", "domain", "param"]

_NAME = re.compile(r"^[A-Za-z0-9_.*?-]+$")
_PARAM = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*):(.+)$")

#: 规则里的展示名 → 工具名。
TOOL_ALIASES: dict[str, str] = {
    "bash": "bash",
    "read": "read",
    "write": "write",
    "edit": "edit",
    "grep": "grep",
    "glob": "find",
    "ls": "ls",
    "webfetch": "webfetch",
    "websearch": "websearch",
    "task": "task",
    "agent": "task",
    "skill": "skill",
    "question": "question",
}

#: 工具名 → 规则里的展示名。反向表只用于生成规则文本。
DISPLAY_NAMES: dict[str, str] = {
    "bash": "Bash",
    "read": "Read",
    "write": "Write",
    "edit": "Edit",
    "grep": "Grep",
    "find": "Glob",
    "ls": "LS",
    "webfetch": "WebFetch",
    "websearch": "WebSearch",
    "task": "Task",
    "skill": "Skill",
    "question": "Question",
}

#: 括号里是路径的工具。
PATH_TOOLS: frozenset[str] = frozenset({"read", "write", "edit", "grep", "find", "ls"})
#: 括号里可以使用 ``domain:`` 的工具。
DOMAIN_TOOLS: frozenset[str] = frozenset({"webfetch", "websearch"})
#: 允许参数规则的工具与参数名。工具的主要内容字段（Bash 的 ``command``、Read 的
#: ``path``）不在这里：用参数规则匹配主字段会被复合命令或多路径绕过。
PARAM_KEYS: dict[str, frozenset[str]] = {
    "bash": frozenset({"run_in_background", "timeout"}),
    "task": frozenset({"agent", "subagent_type", "model", "description", "run_in_background"}),
    "skill": frozenset({"name"}),
    "question": frozenset({"multiple"}),
}


class PermissionRuleError(ValueError):
    """规则文本不是可识别的形式。"""


@dataclass(slots=True, frozen=True)
class ParsedRule:
    """一行规则解析后的稳定形式。"""

    text: str
    kind: RuleKind
    tool: str
    specifier: str | None = None
    param: str | None = None

    def to_scoped(
        self,
        effect: PermissionAction,
        scope: RuleScope,
        source: str = "",
    ) -> ScopedRule:
        if self.kind == "param" and effect == "allow":
            raise PermissionRuleError(f"参数规则 {self.text!r} 只能用于 ask 或 deny")
        from braid_coding_agent.permissions.model import ScopedRule

        table = cast(
            "RuleTable",
            {
                "tool": "tools",
                "param": "tools",
                "bash": "bash",
                "path": "paths",
                "domain": "domains",
            }[self.kind],
        )
        pattern = self.specifier if self.specifier is not None else self.tool
        return ScopedRule(
            table=table,
            pattern=pattern,
            effect=effect,
            scope=scope,
            source=source,
            tool=self.tool if self.kind in ("path", "domain", "param") else None,
            param=self.param,
            text=self.text,
        )


def display_tool(name: str) -> str:
    """工具名对应的规则展示名。未知工具原样返回。"""
    return DISPLAY_NAMES.get(name, name)


def normalize_tool(name: str) -> str:
    """把规则里的工具名归一到本项目的工具名。"""
    lowered = name.strip().lower()
    if not lowered:
        raise PermissionRuleError("规则缺少工具名")
    return TOOL_ALIASES.get(lowered, lowered)


def parse_rule(text: str) -> ParsedRule:
    """把一行规则解析成 :class:`ParsedRule`。"""
    stripped = text.strip()
    if not stripped:
        raise PermissionRuleError("规则不能为空")

    open_index = stripped.find("(")
    if open_index < 0:
        tool = _parse_tool_name(stripped, original=text)
        return ParsedRule(text=stripped, kind="tool", tool=tool)

    if not stripped.endswith(")"):
        raise PermissionRuleError(f"规则 {text!r} 的括号没有闭合")
    name = stripped[:open_index].strip()
    specifier = stripped[open_index + 1 : -1].strip()
    tool = _parse_tool_name(name, original=text)
    if not specifier:
        raise PermissionRuleError(f"规则 {text!r} 的括号里没有内容；要匹配全部请只写工具名")

    if tool == "bash":
        param = _parse_param(tool, specifier)
        if param is not None:
            return ParsedRule(
                text=stripped,
                kind="param",
                tool=tool,
                specifier=param[1],
                param=param[0],
            )
        return ParsedRule(text=stripped, kind="bash", tool=tool, specifier=specifier)

    if tool in PATH_TOOLS:
        return ParsedRule(
            text=stripped,
            kind="path",
            tool=tool,
            specifier=normalize_path_pattern(specifier),
        )

    if tool in DOMAIN_TOOLS and specifier.startswith("domain:"):
        host = specifier.removeprefix("domain:").strip()
        if not host:
            raise PermissionRuleError(f"规则 {text!r} 的 domain 不能为空")
        return ParsedRule(text=stripped, kind="domain", tool=tool, specifier=host)

    param = _parse_param(tool, specifier)
    if param is not None:
        return ParsedRule(
            text=stripped,
            kind="param",
            tool=tool,
            specifier=param[1],
            param=param[0],
        )

    if tool in DOMAIN_TOOLS:
        raise PermissionRuleError(
            f"规则 {text!r} 的域名要写成 domain:example.com 或 domain:*.example.com"
        )
    raise PermissionRuleError(f"规则 {text!r} 的参数形式不受支持")


def rule_text(
    table: str,
    pattern: str,
    *,
    tool: str | None = None,
    param: str | None = None,
) -> str:
    """从内部字段生成 Claude Code 风格的规则文本。"""
    if table == "tools":
        if param is not None:
            return f"{display_tool(tool or pattern)}({param}:{pattern})"
        return pattern
    if table == "bash":
        return "Bash" if pattern == "*" else f"Bash({pattern})"
    if table == "paths":
        return f"{display_tool(tool or 'read')}({pattern})"
    if table == "domains":
        return f"{display_tool(tool or 'webfetch')}(domain:{pattern})"
    raise ValueError(f"未知规则表：{table}")


def normalize_path_pattern(value: str) -> str:
    """把 Claude Code 的路径写法换成 :func:`match_path` 使用的形式。"""
    pattern = value.strip()
    if not pattern:
        raise PermissionRuleError("路径规则不能为空")
    if pattern.startswith("//"):
        return pattern[1:]
    if pattern.startswith("~"):
        return to_posix(os.path.expanduser(pattern))
    if pattern.startswith("./"):
        return pattern[2:]
    return pattern


def _parse_tool_name(name: str, *, original: str) -> str:
    stripped = name.strip()
    if not stripped or not _NAME.fullmatch(stripped):
        raise PermissionRuleError(f"规则 {original!r} 的工具名不合法")
    return normalize_tool(stripped)


def _parse_param(tool: str, specifier: str) -> tuple[str, str] | None:
    allowed = PARAM_KEYS.get(tool)
    if not allowed:
        return None
    matched = _PARAM.fullmatch(specifier)
    if matched is None or matched.group(1) not in allowed:
        return None
    return matched.group(1), matched.group(2).strip()


__all__ = [
    "DISPLAY_NAMES",
    "DOMAIN_TOOLS",
    "PARAM_KEYS",
    "PATH_TOOLS",
    "TOOL_ALIASES",
    "ParsedRule",
    "PermissionRuleError",
    "RuleKind",
    "display_tool",
    "normalize_path_pattern",
    "normalize_tool",
    "parse_rule",
    "rule_text",
]
