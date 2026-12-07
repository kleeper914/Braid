"""上下文明细：把一次请求的提示词与消息拆成互不重叠的分项。

``ContextStatus.tokens`` 回答"占了多少"，这里回答"占在哪里"。分项全部来自
会话投影里模型真正能看到的内容：系统提示词按分节拆开，工具声明按 ``mcp__``
前缀与 ``task`` 工具归到各自的来源，压缩摘要单独成项。分项估算与总量之间的
差额记在 ``residual_tokens``：服务端的 prompt 模板、消息封包等开销在客户端
看不到，解释成"服务端未归因"比硬塞进某一项更诚实。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from math import ceil
from typing import Final

from braid_ai.types import SystemMessage, Tool
from braid_ai.wire import content_text
from braid_coding_agent.compaction.tokens import estimate_tokens
from braid_coding_agent.session.entries import (
    BranchSummaryMessage,
    CompactionSummaryMessage,
)

__all__ = [
    "ContextBreakdown",
    "ContextPart",
    "build_context_breakdown",
]

_PART_LABELS: Final[dict[str, str]] = {
    "system": "系统提示词",
    "project": "项目规则",
    "memory": "记忆",
    "tools": "工具声明",
    "skills": "技能清单",
    "mcp": "MCP 工具",
    "subagents": "子代理",
    "summary": "压缩摘要",
    "conversation": "对话消息",
}

_PART_ORDER: Final[tuple[str, ...]] = (
    "system",
    "project",
    "memory",
    "tools",
    "skills",
    "mcp",
    "subagents",
    "summary",
    "conversation",
)

_MCP_TOOL_PREFIX: Final[str] = "mcp__"
_TASK_TOOL_NAME: Final[str] = "task"
_TOOL_LINE = re.compile(r"^- (?P<name>[A-Za-z0-9_.-]+): ")


@dataclass(slots=True, frozen=True)
class ContextPart:
    """一个分项：键名、显示标签、token 估算与一句出处说明。"""

    key: str
    label: str
    tokens: int
    detail: str = ""


@dataclass(slots=True, frozen=True)
class ContextBreakdown:
    """一次上下文明细。

    ``parts`` 只包含当前确实存在的来源；``estimated_tokens`` 是分项之和，
    ``total_tokens`` 是 :meth:`AgentSession.context_status` 的同一个总量。
    ``context_window`` 是当前模型的窗口大小，用来把分项换算成百分比。
    """

    parts: tuple[ContextPart, ...]
    total_tokens: int
    estimated_tokens: int
    residual_tokens: int
    context_window: int = 0

    def part(self, key: str) -> ContextPart | None:
        """按分项键名取一项；不存在时返回 ``None``。"""
        for part in self.parts:
            if part.key == key:
                return part
        return None

    def percent_of_window(self, tokens: int) -> float:
        """一段 token 占模型上下文窗口的百分比；窗口未知时返回 ``0.0``。"""
        return tokens / self.context_window * 100.0 if self.context_window > 0 else 0.0


def build_context_breakdown(
    *,
    system: SystemMessage | None,
    messages: Sequence[object],
    total_tokens: int,
    context_window: int = 0,
    subagent_names: Sequence[str] = (),
    skill_names: Sequence[str] = (),
    mcp_servers: Sequence[str] = (),
    memory_count: int = 0,
) -> ContextBreakdown:
    """把提示词与投影消息拆成互不重叠的分项。

    :param system: 重放后的当前系统消息；``None`` 表示这次请求还没有提示词。
    :param messages: 会话投影里的全部消息，包含系统消息与压缩摘要。
    :param total_tokens: 服务端用量或字符估算得到的总量；``0`` 时改用分项之和。
    :param context_window: 当前模型的上下文窗口大小，用来计算分项占比。
    :param subagent_names: 已注册子代理名，写在 ``subagents`` 的说明里。
    :param skill_names: 已发现技能名，写在 ``skills`` 的说明里。
    :param mcp_servers: 已连接的 MCP 服务器名，写在 ``mcp`` 的说明里。
    :param memory_count: 当前注入的记忆条数，写在 ``memory`` 的说明里。
    """
    buckets: dict[str, int] = {}
    details: dict[str, str] = {}

    if system is not None:
        sections = {
            name: text for name, text in (system.sections or {}).items() if text is not None
        }
        base_names = [
            name
            for name in sections
            if name not in ("tools", "project_context", "skills", "memory")
        ]
        base_chars = len(content_text(system.content)) + sum(
            len(sections[name]) for name in base_names
        )
        base_tokens = _chars_to_tokens(base_chars)
        if base_tokens:
            buckets["system"] = base_tokens
            details["system"] = "、".join(base_names)

        project = sections.get("project_context")
        if project:
            buckets["project"] = _chars_to_tokens(len(project))
            details["project"] = f"{len(project)} 个字符"

        memory = sections.get("memory")
        if memory:
            buckets["memory"] = _chars_to_tokens(len(memory))
            details["memory"] = (
                f"{memory_count} 条记忆" if memory_count else f"{len(memory)} 个字符"
            )

        skills_section = sections.get("skills")
        skill_tokens = _chars_to_tokens(len(skills_section)) if skills_section else 0
        if skill_tokens:
            buckets["skills"] = skill_tokens
            details["skills"] = _name_detail(skill_names, "个技能")

        tools_section = sections.get("tools")
        section_chars = {"tools": 0, "mcp": 0, "subagents": 0}
        listed: dict[str, list[str]] = {"tools": [], "mcp": [], "subagents": []}
        if tools_section:
            for line in tools_section.splitlines(keepends=True):
                name = _listed_tool_name(line)
                key = _tool_bucket(name) if name is not None else "tools"
                section_chars[key] += len(line)
                if name is not None:
                    listed[key].append(name)
        tool_tokens = _chars_to_tokens(section_chars["tools"])
        plain_tools: list[str] = []
        mcp_tools: list[Tool] = []
        subagent_tools: list[Tool] = []
        for tool in system.tools_added or ():
            match _tool_bucket(tool.name):
                case "mcp":
                    mcp_tools.append(tool)
                case "subagents":
                    subagent_tools.append(tool)
                case _:
                    plain_tools.append(tool.name)
                    tool_tokens += _tool_tokens(tool)
        tool_names = [*listed["tools"], *plain_tools]
        if tool_tokens or tool_names:
            buckets["tools"] = tool_tokens
            details["tools"] = _name_detail(tool_names, "个工具")

        mcp_tokens = _chars_to_tokens(section_chars["mcp"]) + sum(
            _tool_tokens(tool) for tool in mcp_tools
        )
        server_names = {server for server in mcp_servers if server} | {
            name for name in (_mcp_server_name(tool.name) for tool in mcp_tools) if name is not None
        }
        server_names |= {
            name
            for name in (_mcp_server_name(tool_name) for tool_name in listed["mcp"])
            if name is not None
        }
        if mcp_tokens:
            buckets["mcp"] = mcp_tokens
            tool_count = len(mcp_tools) or len(listed["mcp"])
            details["mcp"] = _server_detail(server_names, tool_count)

        subagent_tokens = _chars_to_tokens(section_chars["subagents"]) + sum(
            _tool_tokens(tool) for tool in subagent_tools
        )
        if subagent_tokens:
            buckets["subagents"] = subagent_tokens
            details["subagents"] = _subagent_detail(subagent_names, bool(subagent_tools))

    summary_tokens = 0
    summary_kinds: list[str] = []
    conversation_tokens = 0
    conversation_count = 0
    for message in messages:
        if isinstance(message, SystemMessage):
            continue
        if isinstance(message, CompactionSummaryMessage):
            summary_tokens += estimate_tokens(message)
            summary_kinds.append("压缩摘要")
            continue
        if isinstance(message, BranchSummaryMessage):
            summary_tokens += estimate_tokens(message)
            summary_kinds.append("分支摘要")
            continue
        conversation_tokens += estimate_tokens(message)
        conversation_count += 1

    if summary_tokens:
        buckets["summary"] = summary_tokens
        details["summary"] = "、".join(dict.fromkeys(summary_kinds))
    if conversation_tokens or conversation_count:
        buckets["conversation"] = conversation_tokens
        details["conversation"] = f"{conversation_count} 条消息"

    parts = tuple(
        ContextPart(
            key=key,
            label=_PART_LABELS[key],
            tokens=buckets[key],
            detail=details.get(key, ""),
        )
        for key in _PART_ORDER
        if key in buckets
    )
    estimated = sum(part.tokens for part in parts)
    total = total_tokens if total_tokens > 0 else estimated
    return ContextBreakdown(
        parts=parts,
        total_tokens=total,
        estimated_tokens=estimated,
        residual_tokens=total - estimated,
        context_window=context_window,
    )


def _chars_to_tokens(chars: int) -> int:
    """字符数按 4 字符一个 token 向上取整，与压缩模块的口径一致。"""
    return ceil(chars / 4) if chars > 0 else 0


def _tool_tokens(tool: Tool) -> int:
    """一条工具声明的估算体积：名字、描述与参数 JSON 都算进去。"""
    return estimate_tokens(SystemMessage(timestamp=0, content="", tools_added=[tool]))


def _listed_tool_name(line: str) -> str | None:
    """工具清单里 ``- name: 介绍`` 一行的工具名；其他行返回 ``None``。"""
    matched = _TOOL_LINE.match(line)
    return matched.group("name") if matched is not None else None


def _tool_bucket(name: str) -> str:
    """工具名归到哪个分项：MCP、子代理或普通工具。"""
    if name.startswith(_MCP_TOOL_PREFIX):
        return "mcp"
    if name == _TASK_TOOL_NAME:
        return "subagents"
    return "tools"


def _mcp_server_name(tool_name: str) -> str | None:
    """``mcp__<server>__<tool>`` 里的服务器名；形状不符时返回 ``None``。"""
    parts = tool_name.split("__")
    if len(parts) < 3 or parts[0] != "mcp":
        return None
    return parts[1] or None


def _name_detail(names: Sequence[str], suffix: str) -> str:
    unique = [name for name in dict.fromkeys(names) if name]
    if not unique:
        return ""
    shown = "、".join(unique[:4])
    if len(unique) > 4:
        shown += f" 等 {len(unique)} {suffix}"
    return shown


def _server_detail(names: set[str], tool_count: int) -> str:
    unique = sorted(name for name in names if name)
    shown = "、".join(unique) if unique else "工具声明"
    if tool_count:
        return f"{shown} · {tool_count} 个工具"
    return shown


def _subagent_detail(names: Sequence[str], has_tool: bool) -> str:
    unique = [name for name in dict.fromkeys(names) if name]
    shown = "、".join(unique[:6])
    if len(unique) > 6:
        shown += f" 等 {len(unique)} 个"
    if shown and has_tool:
        return f"{shown} · task 工具声明"
    if shown:
        return shown
    return "task 工具声明"
