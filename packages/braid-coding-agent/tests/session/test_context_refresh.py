"""运行中规则刷新：改了磁盘上的规则文件，下一回合就出现 ``project_context`` 补丁。

S22 把 ``AGENTS.md`` 接进了首条系统消息，但装配期固定的 ``context_files`` 让运行中
的改动要重启进程才生效。这里把"两次 prompt 之间改文件"做成进程内回归：
断言补丁只带一个分节，且未变化时不再多写一条系统消息。
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_agent import Agent
from braid_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    SystemMessage,
    TextContent,
    faux_message,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.prompt.project_context import ProjectContext
from braid_coding_agent.session import (
    AgentSession,
    PromptBuilder,
    SessionManager,
    SessionMessageEntry,
)

T0 = 1_760_000_000_000


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def build(
    project: Path, *, instructions: tuple[str, ...] = ()
) -> tuple[AgentSession, SessionManager]:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(model(),))
    faux.set_responses(
        [faux_message([TextContent(text="回答一")]), faux_message([TextContent(text="回答二")])]
    )
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.create(str(project), str(project / "sessions"), clock=clock)
    project_context = ProjectContext(cwd=str(project), instructions=instructions, clock=clock)
    builder = PromptBuilder(
        cwd=str(project),
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        context_files=project_context.files,
        clock=clock,
    )
    agent = Agent(
        stream_fn=models.stream,
        model=faux.get_model("faux-1"),
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        project_context=project_context,
    )
    return session, manager


def system_sections(manager: SessionManager) -> list[dict[str, str | None]]:
    return [
        dict(entry.message.sections or {})
        for entry in manager.get_entries()
        if isinstance(entry, SessionMessageEntry) and isinstance(entry.message, SystemMessage)
    ]


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


async def prompt(session: AgentSession, text: str) -> None:
    async with asyncio.timeout(10):
        await session.prompt(text)


async def test_editing_agents_md_patches_only_project_context(workdir: Path) -> None:
    rules = write(workdir / "AGENTS.md", "旧规则：口令 AAA")
    session, manager = build(workdir)

    await prompt(session, "第一问")
    assert "旧规则：口令 AAA" in system_sections(manager)[0]["project_context"]

    rules.write_text("新规则：口令 BBB", encoding="utf-8")
    await prompt(session, "第二问")

    sections = system_sections(manager)
    assert len(sections) == 2
    assert list(sections[1]) == ["project_context"]
    assert "新规则：口令 BBB" in sections[1]["project_context"]
    assert "旧规则" not in sections[1]["project_context"]


async def test_unchanged_rules_do_not_add_another_system_message(workdir: Path) -> None:
    write(workdir / "AGENTS.md", "一直不变的规则")
    session, manager = build(workdir)

    await prompt(session, "第一问")
    await prompt(session, "第二问")

    assert len(system_sections(manager)) == 1


async def test_editing_an_instruction_file_also_patches_the_context(workdir: Path) -> None:
    write(workdir / "AGENTS.md", "项目规则")
    extra = write(workdir / "extra.md", "旧额外指令")
    session, manager = build(workdir, instructions=("extra.md",))

    await prompt(session, "第一问")
    assert "旧额外指令" in system_sections(manager)[0]["project_context"]

    extra.write_text("新额外指令", encoding="utf-8")
    await prompt(session, "第二问")

    sections = system_sections(manager)
    assert len(sections) == 2
    assert list(sections[1]) == ["project_context"]
    assert "新额外指令" in sections[1]["project_context"]


def test_session_exposes_the_context_for_the_ui(workdir: Path) -> None:
    write(workdir / "AGENTS.md", "项目规则")
    session, _ = build(workdir)

    assert session.project_context is not None
    assert "AGENTS.md" in "\n".join(session.project_context.status_lines())
