"""上下文明细：把当前提示词与对话拆成互不重叠的分项。

这一层只吃消息与工具声明，不读终端、不发起请求；分项之和与总量之间的差额
单独列出，用户能看出哪些数字来自服务端 usage、哪些来自字符估算。
"""

from __future__ import annotations

from math import ceil

from braid_ai.types import (
    SystemMessage,
    TextContent,
    Tool,
    ToolResultMessage,
    UserMessage,
)
from braid_coding_agent.session.context_breakdown import build_context_breakdown
from braid_coding_agent.session.entries import CompactionSummaryMessage


def _tool(name: str, description: str = "执行一个操作") -> Tool:
    return Tool(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {}},
    )


def test_breakdown_splits_each_context_source() -> None:
    system = SystemMessage(
        timestamp=0,
        content="",
        sections={
            "preamble": "P" * 40,
            "rules": "R" * 40,
            "tools": "T" * 40,
            "project_context": "J" * 80,
            "memory": "M" * 80,
            "skills": "S" * 60,
            "cwd": "C" * 8,
        },
        tools_added=[
            _tool("read"),
            _tool("task"),
            _tool("mcp__github__search"),
        ],
    )
    messages = [
        UserMessage(timestamp=0, content="U" * 40),
        ToolResultMessage(
            tool_call_id="c1",
            tool_name="read",
            timestamp=0,
            content=[TextContent(text="O" * 80)],
        ),
    ]

    breakdown = build_context_breakdown(
        system=system,
        messages=messages,
        total_tokens=1000,
        subagent_names=("reviewer",),
        skill_names=("pdf",),
        memory_count=2,
    )

    assert [part.key for part in breakdown.parts] == [
        "system",
        "project",
        "memory",
        "tools",
        "skills",
        "mcp",
        "subagents",
        "conversation",
    ]
    system_part = breakdown.part("system")
    project = breakdown.part("project")
    memory = breakdown.part("memory")
    tools = breakdown.part("tools")
    skills = breakdown.part("skills")
    mcp = breakdown.part("mcp")
    subagents = breakdown.part("subagents")
    conversation = breakdown.part("conversation")
    assert system_part is not None and system_part.tokens == 22
    assert project is not None and project.tokens == 20
    assert memory is not None and memory.tokens == 20
    assert memory.detail == "2 条记忆"
    assert tools is not None and tools.tokens >= 10
    assert skills is not None and skills.tokens == 15
    assert mcp is not None and mcp.tokens > 0
    assert "github" in mcp.detail
    assert subagents is not None and subagents.tokens > 0
    assert "reviewer" in subagents.detail
    assert conversation is not None and conversation.tokens == 30
    assert "2 条" in conversation.detail
    assert sum(part.tokens for part in breakdown.parts) + breakdown.residual_tokens == 1000


def test_breakdown_omits_sources_that_do_not_exist() -> None:
    system = SystemMessage(
        timestamp=0,
        content="",
        sections={
            "preamble": "P" * 40,
            "rules": "R" * 40,
            "cwd": "C" * 8,
        },
    )

    breakdown = build_context_breakdown(system=system, messages=(), total_tokens=0)

    assert [part.key for part in breakdown.parts] == ["system"]
    assert breakdown.part("project") is None
    assert breakdown.part("tools") is None
    assert breakdown.part("skills") is None
    assert breakdown.part("mcp") is None
    assert breakdown.part("subagents") is None
    assert breakdown.part("conversation") is None
    assert breakdown.total_tokens == breakdown.estimated_tokens
    assert breakdown.residual_tokens == 0


def test_breakdown_attributes_tool_list_lines_to_their_sources() -> None:
    plain = "- read: 读取文件\n"
    task = "- task: 派生子代理\n"
    mcp = "- mcp__github__search: 搜索仓库\n"
    footer = "In addition to the tools above."
    system = SystemMessage(
        timestamp=0,
        content="",
        sections={"tools": f"{plain}{task}{mcp}\n{footer}"},
    )

    breakdown = build_context_breakdown(system=system, messages=(), total_tokens=0)

    tools = breakdown.part("tools")
    subagents = breakdown.part("subagents")
    mcp_part = breakdown.part("mcp")
    assert tools is not None and tools.tokens == ceil(len(f"{plain}\n{footer}") / 4)
    assert subagents is not None and subagents.tokens == ceil(len(task) / 4)
    assert mcp_part is not None and mcp_part.tokens == ceil(len(mcp) / 4)
    assert "github" in mcp_part.detail


def test_breakdown_separates_compaction_summaries() -> None:
    messages = [CompactionSummaryMessage(summary="S" * 80, tokens_before=500, timestamp=0)]

    breakdown = build_context_breakdown(system=None, messages=messages, total_tokens=0)

    assert [part.key for part in breakdown.parts] == ["summary"]
    summary = breakdown.part("summary")
    assert summary is not None and summary.tokens == 20
    assert breakdown.part("conversation") is None


def test_breakdown_residual_can_be_negative_when_estimates_exceed_usage() -> None:
    system = SystemMessage(
        timestamp=0, content="", sections={"preamble": "P" * 400, "cwd": "C" * 8}
    )

    breakdown = build_context_breakdown(system=system, messages=(), total_tokens=50)

    assert breakdown.estimated_tokens > breakdown.total_tokens
    assert breakdown.residual_tokens < 0
    assert sum(part.tokens for part in breakdown.parts) + breakdown.residual_tokens == 50


def test_breakdown_reports_share_of_context_window() -> None:
    system = SystemMessage(timestamp=0, content="", sections={"preamble": "P" * 40, "cwd": "C" * 8})

    breakdown = build_context_breakdown(
        system=system, messages=(), total_tokens=100, context_window=1000
    )

    assert breakdown.context_window == 1000
    system_part = breakdown.part("system")
    assert system_part is not None
    assert breakdown.percent_of_window(system_part.tokens) == system_part.tokens / 10.0


def test_breakdown_percent_is_zero_when_window_unknown() -> None:
    breakdown = build_context_breakdown(system=None, messages=(), total_tokens=0)

    assert breakdown.context_window == 0
    assert breakdown.percent_of_window(123) == 0.0
