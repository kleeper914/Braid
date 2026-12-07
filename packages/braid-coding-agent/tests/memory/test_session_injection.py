"""会话层：记忆进入系统提示词，删除后下一次提问不再出现。"""

from __future__ import annotations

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
from braid_ai.transcript import get_current_system_message
from braid_coding_agent.memory import (
    MemoryAccess,
    MemoryContext,
    MemoryOptions,
    build_memory_store,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000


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


def build_session(tmp_path: Path) -> tuple[AgentSession, MemoryContext]:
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
    return session, memory


def current_sections(session: AgentSession) -> dict[str, str | None]:
    message = get_current_system_message(convert_to_llm(session.agent.state.messages))
    assert message is not None
    return dict(message.sections or {})


async def test_memory_is_injected_and_removed_after_delete(tmp_path: Path) -> None:
    session, memory = build_session(tmp_path)
    item = memory.store.add(
        content="项目测试命令是 uv run pytest",
        kind="workflow",
        scope="project",
        tags=("测试",),
        importance=0.9,
    )

    await session.prompt("测试怎么运行")
    sections = current_sections(session)
    assert "memory" in sections
    assert item.id in (sections["memory"] or "")
    assert "uv run pytest" in (sections["memory"] or "")

    memory.store.delete(item.id)
    await session.prompt("继续")
    sections = current_sections(session)
    assert "memory" not in sections


async def test_missing_memory_does_not_break_prompt(tmp_path: Path) -> None:
    session, _ = build_session(tmp_path)
    await session.prompt("没有记忆也要能回答")
    assert current_sections(session).get("memory") is None
