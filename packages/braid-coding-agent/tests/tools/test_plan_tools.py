"""``update_plan`` 工具：把步骤表落进会话树，并把摘要交回模型。

工具的职责边界只有两条：**校验模型给的形状**、**把 store 的摘要原样交回**。
"写哪、怎么恢复"属于 :mod:`braid_coding_agent.session.plan`；"变化怎么通知界面"
属于会话层。这里同时固定这两条边界，避免将来把持久化细节塞进工具。
"""

from __future__ import annotations

import tempfile
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from braid_agent.tools import AgentTool, AgentToolResult
from braid_ai import FakeClock, JsonValue
from braid_coding_agent.session import CustomEntry, SessionManager
from braid_coding_agent.session.plan import PlanStore
from braid_coding_agent.tools.plan import (
    PROMPT_GUIDELINES,
    PROMPT_SNIPPET,
    UPDATE_PLAN_PARAMETERS,
    create_update_plan_tool,
)

T0 = 1_760_000_000_000
Call = Callable[..., Awaitable[AgentToolResult]]


@pytest.fixture()
def store() -> Iterator[tuple[PlanStore, SessionManager]]:
    with tempfile.TemporaryDirectory() as tmp:
        manager = SessionManager.in_memory(tmp, clock=FakeClock(now=T0))
        yield PlanStore(session=manager), manager


def text_of(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if hasattr(block, "text"))


def details_of(result: AgentToolResult) -> dict[str, Any]:
    assert isinstance(result.details, dict)
    return result.details


async def invoke(tool: AgentTool, steps: JsonValue) -> AgentToolResult:
    return await tool.execute("call_1", {"steps": steps}, None, _ignore)


async def _ignore(_result: AgentToolResult) -> None:
    return None


# ------------------------------------------------------------------ 声明


def test_tool_declaration_shape(store: tuple[PlanStore, SessionManager]) -> None:
    tool = create_update_plan_tool(store[0])

    assert tool.name == "update_plan"
    assert tool.parameters is UPDATE_PLAN_PARAMETERS
    schema = tool.parameters
    assert schema["required"] == ["steps"]
    step_schema = schema["properties"]["steps"]["items"]  # type: ignore[index]
    assert step_schema["required"] == ["step", "status"]
    assert step_schema["properties"]["status"]["enum"] == ["pending", "in_progress", "completed"]


def test_prompt_text_is_contributed_by_the_tool() -> None:
    """提示词里的工具清单与规则由工具自己提供，提示词模块只排序去重。"""
    assert PROMPT_SNIPPET
    joined = " ".join(PROMPT_GUIDELINES)
    assert "update_plan" in joined
    assert "in_progress" in joined


# ------------------------------------------------------------------ 执行


async def test_writes_steps_and_returns_summary(store: tuple[PlanStore, SessionManager]) -> None:
    plan_store, manager = store
    tool = create_update_plan_tool(plan_store)

    result = await invoke(
        tool,
        [
            {"step": "读认证模块", "status": "completed"},
            {"step": "补测试", "status": "in_progress"},
        ],
    )

    assert result.is_error is False
    text = text_of(result)
    assert "1/2" in text
    assert "[x] 1. 读认证模块" in text
    assert "[>] 2. 补测试" in text
    entries = [
        entry
        for entry in manager.get_branch()
        if isinstance(entry, CustomEntry) and entry.custom_type == "plan"
    ]
    assert len(entries) == 1


async def test_details_carry_the_wire_shape(store: tuple[PlanStore, SessionManager]) -> None:
    plan_store, _ = store
    tool = create_update_plan_tool(plan_store)

    result = await invoke(tool, [{"step": "读代码", "status": "pending"}])

    plan = details_of(result)["plan"]
    assert isinstance(plan, dict)
    assert plan["revision"] == 1
    assert plan["steps"] == [{"step": "读代码", "status": "pending"}]
    assert details_of(result)["changed"] is True


async def test_repeat_submission_reports_unchanged(store: tuple[PlanStore, SessionManager]) -> None:
    plan_store, manager = store
    tool = create_update_plan_tool(plan_store)
    steps: JsonValue = [{"step": "读代码", "status": "pending"}]

    await invoke(tool, steps)
    result = await invoke(tool, steps)

    assert details_of(result)["changed"] is False
    plan_entries = [
        entry
        for entry in manager.get_branch()
        if isinstance(entry, CustomEntry) and entry.custom_type == "plan"
    ]
    assert len(plan_entries) == 1
    # 摘要照旧给出完整计划：模型每次都要看到当前状态，不能只说"没变化"。
    assert "[ ] 1. 读代码" in text_of(result)


async def test_empty_steps_clear_the_plan(store: tuple[PlanStore, SessionManager]) -> None:
    plan_store, _ = store
    tool = create_update_plan_tool(plan_store)
    await invoke(tool, [{"step": "读代码", "status": "completed"}])

    result = await invoke(tool, [])

    assert result.is_error is False
    assert "已清空" in text_of(result)


async def test_blank_step_text_fails_loudly(store: tuple[PlanStore, SessionManager]) -> None:
    """工具内部就地失败：循环会把它翻成 is_error 结果，模型看到的是可改的错误。"""
    plan_store, _ = store
    tool = create_update_plan_tool(plan_store)

    with pytest.raises(ValueError, match="不能为空"):
        await invoke(tool, [{"step": "   ", "status": "pending"}])


async def test_unknown_status_fails_loudly(store: tuple[PlanStore, SessionManager]) -> None:
    plan_store, _ = store
    tool = create_update_plan_tool(plan_store)

    with pytest.raises(ValueError, match="非法的计划步骤状态"):
        await invoke(tool, [{"step": "读代码", "status": "done"}])


async def test_missing_status_key_raises_key_error(store: tuple[PlanStore, SessionManager]) -> None:
    """缺字段意味着 schema 层被绕过；就地失败，不猜一个默认值。"""
    plan_store, _ = store
    tool = create_update_plan_tool(plan_store)

    with pytest.raises(KeyError):
        await invoke(tool, [{"step": "读代码"}])
