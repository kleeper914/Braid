"""``submit_plan``：提交计划、写进会话树、把"等批准"作为工具结果交回模型。

审批交互（问用户、切模式）在 REPL / TUI 的回合边界发生，这里只固定工具层的契约：
它不改权限模式，也不替用户做决定。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_ai import FakeClock
from braid_ai.cancel import CancelToken
from braid_ai.types import TextContent
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.session import SessionManager
from braid_coding_agent.session.plan_mode import PlanMode
from braid_coding_agent.tools.submit_plan import create_submit_plan_tool

T0 = 1_760_000_000_000


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def make_mode(root: Path) -> tuple[PlanMode, PermissionEngine]:
    manager = SessionManager.in_memory(str(root), clock=FakeClock(now=T0))
    engine = PermissionEngine(
        settings=PermissionSettings(mode="full", default="allow"), cwd=str(root)
    )
    return PlanMode(session=manager, engine=engine), engine


async def call(tool: object, args: dict[str, object]) -> object:
    execute = tool.execute
    return await execute("call_1", args, None, lambda update: None)


def text_of(result: object) -> str:
    content = result.content
    return "\n".join(block.text for block in content if isinstance(block, TextContent))


async def test_submit_stores_the_plan_and_waits(workdir: Path) -> None:
    plan_mode, engine = make_mode(workdir)
    await plan_mode.enter("加 MCP 支持")
    tool = create_submit_plan_tool(plan_mode)

    result = await call(tool, {"plan": "# 计划\n\n1. 读 mcp 模块"})

    assert getattr(result, "is_error", False) is False
    text = text_of(result)
    assert "等待用户批准" in text
    assert "不要开始实施" in text
    assert plan_mode.state.revision == 1
    assert plan_mode.state.plan.startswith("# 计划")
    # 工具本身不改模式：批准是用户的动作。
    assert engine.settings.restriction == "plan"
    assert plan_mode.state.active is True


async def test_submit_emits_a_plan_mode_event(workdir: Path) -> None:
    plan_mode, _ = make_mode(workdir)
    await plan_mode.enter("加 MCP 支持")
    seen: list[str] = []

    async def notify(state: object, reason: str) -> None:
        del state
        seen.append(reason)

    plan_mode.bind_notify(notify)  # type: ignore[arg-type]
    tool = create_submit_plan_tool(plan_mode)

    await call(tool, {"plan": "# 计划"})

    assert seen == ["submitted"]


async def test_submit_requires_plan_mode(workdir: Path) -> None:
    plan_mode, _ = make_mode(workdir)
    tool = create_submit_plan_tool(plan_mode)

    with pytest.raises(RuntimeError, match="不在规划模式"):
        await call(tool, {"plan": "# 计划"})


async def test_submit_rejects_blank_text(workdir: Path) -> None:
    plan_mode, _ = make_mode(workdir)
    await plan_mode.enter("加 MCP 支持")
    tool = create_submit_plan_tool(plan_mode)

    with pytest.raises(ValueError, match="不能为空"):
        await call(tool, {"plan": "  \n"})


async def test_resubmitting_bumps_the_revision(workdir: Path) -> None:
    plan_mode, _ = make_mode(workdir)
    await plan_mode.enter("加 MCP 支持")
    tool = create_submit_plan_tool(plan_mode)

    await call(tool, {"plan": "# 第一版"})
    result = await call(tool, {"plan": "# 第二版"})

    assert plan_mode.state.revision == 2
    assert "第 2 版" in text_of(result)


async def test_cancelled_run_does_not_record_a_plan(workdir: Path) -> None:
    """打断之后不再落一版新计划：否则用户会以为提交成功。"""
    plan_mode, _ = make_mode(workdir)
    await plan_mode.enter("加 MCP 支持")
    tool = create_submit_plan_tool(plan_mode)
    execute = tool.execute

    token = CancelToken()
    token.cancel("用户取消")
    result = await execute("call_1", {"plan": "# 计划"}, token, lambda update: None)

    assert getattr(result, "is_error", False) is True
    assert plan_mode.state.revision == 0
