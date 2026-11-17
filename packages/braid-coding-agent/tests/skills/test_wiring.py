"""接线测试：技能清单进提示词、文件变化打补丁、/skills 与 /skill 的用户可见行为。"""

from __future__ import annotations

import asyncio
import io
import sys
from pathlib import Path

from braid_agent import Agent
from braid_agent.tools import AgentTool
from braid_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
)
from braid_ai.transcript import get_current_system_message
from braid_ai.types import TextContent
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.prompt import format_skills_for_prompt
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.skills.loader import SkillsLoader

sys.path.insert(0, str(Path(__file__).resolve().parent))
from skill_files import write_skill

T0 = 1_760_000_000_000


class _Input:
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    async def read_line(self, prompt: str) -> str | None:
        del prompt
        await asyncio.sleep(0)
        return self.lines.pop(0) if self.lines else None

    def close(self) -> None:
        pass


def _model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=True,
        thinking_levels=("off",),
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def _stub_read_tool() -> AgentTool:
    async def execute(tool_call_id: str, args: object, signal: object, on_update: object) -> object:
        del tool_call_id, args, signal, on_update
        raise AssertionError("stub tool should never execute")

    return AgentTool(
        name="read",
        label="read",
        description="Read file contents",
        parameters={"type": "object", "properties": {}},
        execute=execute,  # type: ignore[arg-type]
    )


def _build(
    workspace: Path, responses: list[str], lines: list[str] | None = None, *, color: bool = False
) -> tuple[Repl, io.StringIO, SkillsLoader]:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(_model(),))
    faux.set_responses([faux_message([TextContent(text=t)]) for t in responses])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.create(str(workspace), str(workspace / "sessions"), clock=clock)
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    builder = PromptBuilder(
        cwd=str(workspace),
        tools=[_stub_read_tool()],
        tool_snippets={"read": "Read file contents"},
        tool_guidelines={},
        skills=loader.prompt_skills(),
        clock=clock,
    )
    selected = models.get_model("faux", "faux-1")
    assert selected is not None
    agent = Agent(
        stream_fn=models.stream,
        model=selected,
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        skills_loader=loader,
    )
    out = io.StringIO()
    renderer = StreamRenderer(out, style=RenderStyle(width=100, color=color), live=False)
    repl = Repl(
        session=session,
        build_session=lambda target: session,
        models=models,
        input=_Input(lines if lines is not None else ["/quit"]),
        output=out,
        renderer=renderer,
        options=ReplOptions(width=100, color=False, banner=False),
        clock=clock,
    )
    return repl, out, loader


def _system_sections(repl: Repl) -> dict[str, str | None]:
    messages = list(repl.session.session.build_projection().messages)
    system = get_current_system_message(convert_to_llm(messages))
    assert system is not None
    return dict(system.sections or {})


def test_format_skills_lists_prompt_visible_skill(workspace: Path) -> None:
    write_skill(workspace / ".braid" / "skills", "pdf", description="处理 PDF 文件")
    _, _, loader = _build(workspace, [])
    prompt = format_skills_for_prompt(loader.prompt_skills(), "read")
    assert "<name>pdf</name>" in prompt
    assert "处理 PDF 文件" in prompt


async def test_skills_section_changes_after_file_edit(workspace: Path) -> None:
    """技能清单按哈希刷新：编辑 SKILL.md 后，下一回合的提示词分节换成新版本。"""
    loader = SkillsLoader(cwd=workspace, agent_dir=workspace / "agent")
    # 直接驱动 PromptBuilder 的刷新路径：等价于 AgentSession._refresh_skills。
    write_skill(workspace / ".braid" / "skills", "evolving", description="旧版本")
    assert loader.refresh() is True
    builder = PromptBuilder(
        cwd=str(workspace),
        tools=[_stub_read_tool()],
        tool_snippets={"read": "Read file contents"},
        tool_guidelines={},
        skills=loader.prompt_skills(),
    )
    before = builder.sections()
    assert "旧版本" in before["skills"]

    write_skill(workspace / ".braid" / "skills", "evolving", description="新版本")
    assert loader.refresh() is True
    refreshed = builder.__class__(
        cwd=builder.cwd,
        tools=builder.tools,
        tool_snippets=builder.tool_snippets,
        tool_guidelines=builder.tool_guidelines,
        skills=loader.prompt_skills(),
    )
    after = refreshed.sections()
    assert "新版本" in after["skills"]
    assert "旧版本" not in after["skills"]


async def test_slash_skills_lists_project_skill(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "deploy",
        description="部署到生产",
        extra="disable-model-invocation: true\n",
    )
    repl, out, _ = _build(workspace, [], lines=["/skills", "/quit"])
    assert await repl.run() == 0
    text = out.getvalue()
    assert "deploy" in text
    assert "仅显式" in text
    assert "部署到生产" in text


async def test_slash_skills_renders_with_color_enabled(workspace: Path) -> None:
    """真实 TTY 下 color=True 会走 _paint 的角色查表；角色名必须都在调色板里。

    纯文本测试（color=False）会让 _paint 提前返回，掩盖未知的 write_line 角色。
    """
    write_skill(
        workspace / ".braid" / "skills",
        "deploy",
        description="部署到生产",
        extra="allowed-tools: [read]\n",
    )
    repl, out, _ = _build(workspace, [], lines=["/skills", "/quit"], color=True)
    assert await repl.run() == 0
    text = out.getvalue()
    assert "deploy" in text
    assert "\x1b[" in text  # 确认真走了上色路径


async def test_slash_skill_loads_body_into_context(workspace: Path) -> None:
    write_skill(
        workspace / ".braid" / "skills",
        "manual",
        description="只显式加载",
        extra="disable-model-invocation: true\n",
        body="MANUAL_BODY_MARKER",
    )
    repl, out, _ = _build(workspace, [], lines=["/skill manual", "/quit"])
    assert await repl.run() == 0
    assert "已加载技能" in out.getvalue()
    custom = [
        m
        for m in repl.session.session.build_projection().messages
        if getattr(m, "role", None) == "custom" and getattr(m, "custom_type", None) == "skill"
    ]
    assert len(custom) == 1
    assert "MANUAL_BODY_MARKER" in str(custom[0].content)
