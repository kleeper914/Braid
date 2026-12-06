"""``/memory`` 在行式 REPL 里真正执行增删改查。"""

from __future__ import annotations

import io
from pathlib import Path

from braid_agent import Agent
from braid_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
)
from braid_coding_agent.memory import (
    MemoryAccess,
    MemoryContext,
    MemoryOptions,
    build_memory_store,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.modes.repl_commands import parse_slash_command
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000


class ScriptedInput:
    async def read_line(self, prompt: str) -> str | None:
        del prompt
        return None

    def close(self) -> None:
        pass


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


def build_repl(tmp_path: Path) -> tuple[Repl, io.StringIO, MemoryContext]:
    clock = FakeClock(now=T0, monotonic=0)
    selected = model()
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(selected,))
    faux.set_responses([faux_message("回答") for _ in range(4)])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.in_memory(str(tmp_path / "workspace"), clock=clock)
    builder = PromptBuilder(
        cwd=str(tmp_path / "workspace"),
        tools=[],
        tool_snippets={},
        tool_guidelines={},
        clock=clock,
    )
    project = tmp_path / "workspace"
    store = build_memory_store(
        options=MemoryOptions(
            enabled=True,
            agent_dir=tmp_path / "agent",
            project_root=project,
            project_dir=project / ".braid" / "memory",
        ),
        session_id=manager.get_session_id(),
        session_dir=tmp_path / "agent" / "memory" / "sessions" / manager.get_session_id(),
        access=MemoryAccess(scopes=("user", "project", "session"), writable=True),
        clock=clock,
    )
    memory = MemoryContext(store)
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
        memory=memory,
    )
    out = io.StringIO()
    renderer = StreamRenderer(out, style=RenderStyle(width=100, color=False), live=False)
    repl = Repl(
        session=session,
        build_session=lambda target: session,
        models=models,
        input=ScriptedInput(),
        output=out,
        renderer=renderer,
        options=ReplOptions(width=100, color=False, banner=False),
        clock=clock,
    )
    return repl, out, memory


async def run(repl: Repl, text: str) -> None:
    await repl._handle_command(parse_slash_command(text))


async def test_memory_command_executes_crud(tmp_path: Path) -> None:
    repl, out, memory = build_repl(tmp_path)

    await run(repl, "/memory")
    assert "可用范围" in out.getvalue()

    await run(repl, "/memory add project preference 用户偏好中文 --tags 语言 --importance 0.9")
    entries = memory.store.list_entries("project")
    assert len(entries) == 1
    item = entries[0]
    assert item.content == "用户偏好中文"
    assert item.tags == ("语言",)

    await run(repl, "/memory list project")
    assert item.id in out.getvalue()

    await run(repl, f"/memory show {item.id}")
    assert "用户偏好中文" in out.getvalue()

    await run(repl, "/memory search 中文")
    assert item.id in out.getvalue()

    await run(repl, f"/memory edit {item.id} 用户偏好简体中文")
    assert memory.store.get(item.id).content == "用户偏好简体中文"

    await run(repl, "/memory scope")
    assert "记忆范围" in out.getvalue()

    await run(repl, "/memory reload")
    assert "已重新加载 1 条记忆" in out.getvalue()

    await run(repl, f"/memory delete {item.id} --yes")
    assert memory.store.list_entries("project") == []


async def test_memory_command_without_store_explains(tmp_path: Path) -> None:
    repl, out, _ = build_repl(tmp_path)
    repl._session._memory = None  # pyright: ignore[reportPrivateUsage]

    await run(repl, "/memory")

    assert "没有装配 Core Memory" in out.getvalue()


async def test_context_command_shows_memory_usage(tmp_path: Path) -> None:
    repl, out, memory = build_repl(tmp_path)
    memory.store.add(
        content="项目使用 Ruff 检查代码",
        kind="fact",
        scope="project",
        importance=0.9,
    )
    await repl._session.prompt("Ruff 怎么用")
    out.seek(0)
    out.truncate(0)

    await run(repl, "/context")

    text = out.getvalue()
    assert "记忆：用户 0 · 项目 1 · 会话 0" in text
    assert "注入：1 条" in text
    assert "记忆" in text
