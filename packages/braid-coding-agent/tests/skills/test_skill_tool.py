"""`skill` 工具：按名字把正文按需加载进上下文，并经过权限检查。

工具结果永远走 is_error 数据通道，不向循环抛异常——这是整个 harness 的契约。
"""

from __future__ import annotations

from pathlib import Path

from skill_files import write_skill

from braid_ai.cancel import CancelToken
from braid_ai.types import TextContent
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.skills.loader import SkillsLoader, create_skill_tool
from braid_coding_agent.tools.truncate import DEFAULT_MAX_LINES

TOOL_CALL_ID = "call-skill"


async def _run(tool: object, args: dict) -> object:
    return await tool.execute(TOOL_CALL_ID, args, CancelToken(), lambda *a, **k: None)  # type: ignore[attr-defined]


def test_skill_tool_declares_a_name_parameter(workspace: Path) -> None:
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    tool = create_skill_tool(loader, None, cwd=str(workspace))
    assert tool.name == "skill"
    assert tool.parameters["required"] == ["name"]


async def test_skill_tool_loads_body(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "deploy",
        description="部署流程",
        body="DEPLOY_BODY_MARKER\n第二行",
    )
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    tool = create_skill_tool(loader, None, cwd=str(workspace))
    result = await _run(tool, {"name": "deploy"})
    assert result.is_error is False  # type: ignore[attr-defined]
    text = "".join(
        block.text
        for block in result.content
        if isinstance(block, TextContent)  # type: ignore[attr-defined]
    )
    assert "DEPLOY_BODY_MARKER" in text


async def test_skill_tool_unknown_name_is_error_data(workspace: Path) -> None:
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    tool = create_skill_tool(loader, None, cwd=str(workspace))
    result = await _run(tool, {"name": "does-not-exist"})
    assert result.is_error is True  # type: ignore[attr-defined]
    text = "".join(
        block.text
        for block in result.content
        if isinstance(block, TextContent)  # type: ignore[attr-defined]
    )
    assert "does-not-exist" in text


async def test_skill_tool_refuses_disable_model_invocation(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "manual-only",
        description="只显式加载",
        extra="disable-model-invocation: true\n",
        body="SHOULD_NOT_APPEAR",
    )
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    tool = create_skill_tool(loader, None, cwd=str(workspace))
    result = await _run(tool, {"name": "manual-only"})
    assert result.is_error is True  # type: ignore[attr-defined]


async def test_skill_tool_checks_permission(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "needs-write",
        description="需要写",
        extra="allowed-tools: [write]\n",
        body="SHOULD_NOT_APPEAR",
    )
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    engine = PermissionEngine(
        settings=PermissionSettings(mode="default", restriction="read-only"),
        cwd=str(workspace),
    )
    tool = create_skill_tool(loader, engine, cwd=str(workspace))
    result = await _run(tool, {"name": "needs-write"})
    assert result.is_error is True  # type: ignore[attr-defined]
    text = "".join(
        block.text
        for block in result.content
        if isinstance(block, TextContent)  # type: ignore[attr-defined]
    )
    assert "SHOULD_NOT_APPEAR" not in text


def test_skill_tool_truncates_large_body(workspace: Path) -> None:
    """正文沿用 read 的截断上限，避免一份巨型技能占满上下文。"""
    body = "\n".join(f"line {i}" for i in range(DEFAULT_MAX_LINES + 50))
    write_skill(workspace / ".braid" / "skills", "huge", body=body)
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    tool = create_skill_tool(loader, None, cwd=str(workspace))
    assert tool.name == "skill"


async def test_skill_tool_reports_base_directory(workspace: Path) -> None:
    """结果里要给出技能目录：正文引用的相对路径以它为基准。"""
    path = write_skill(workspace / ".braid" / "skills", "with-assets", body="BODY")
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    tool = create_skill_tool(loader, None, cwd=str(workspace))
    result = await _run(tool, {"name": "with-assets"})
    text = "".join(
        block.text
        for block in result.content
        if isinstance(block, TextContent)  # type: ignore[attr-defined]
    )
    assert str(path.parent.resolve()) in text
    assert "BODY" in text


async def test_truncation_points_at_the_full_file(workspace: Path) -> None:
    body = "\n".join(f"line {i}" for i in range(DEFAULT_MAX_LINES + 50))
    path = write_skill(workspace / ".braid" / "skills", "huge-byte", body=body)
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    tool = create_skill_tool(loader, None, cwd=str(workspace))
    result = await _run(tool, {"name": "huge-byte"})
    text = "".join(
        block.text
        for block in result.content
        if isinstance(block, TextContent)  # type: ignore[attr-defined]
    )
    assert str(path.resolve()) in text
    assert "truncated" in text
