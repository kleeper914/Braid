"""会话结束后由策略驱动自动提取任务。"""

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
from braid_coding_agent.memory import (
    MemoryAccess,
    MemoryContext,
    MemoryOptions,
    build_memory_store,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.settings import MemoryAutomationSettings, MemorySettings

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


def build_session(
    tmp_path: Path,
    *,
    enabled: bool,
) -> tuple[AgentSession, MemoryContext]:
    clock = FakeClock(now=T0, monotonic=0)
    selected = model()
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(selected,))
    faux.set_responses([faux_message("回答")])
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
    settings = MemorySettings(
        automation=MemoryAutomationSettings(
            enabled=enabled,
            event_triggers=("agent_end",),
            min_turns=1,
            min_chars=1,
            cooldown_seconds=0,
            max_attempts=1,
        )
    )
    store = build_memory_store(
        options=MemoryOptions(
            enabled=True,
            agent_dir=tmp_path / "agent",
            project_root=project,
            project_dir=project / ".braid" / "memory",
            settings=settings,
        ),
        session_id=manager.get_session_id(),
        session_dir=tmp_path / "agent" / "memory" / "sessions" / manager.get_session_id(),
        access=MemoryAccess(scopes=("user", "project", "session"), writable=True),
        clock=clock,
    )
    memory = MemoryContext(
        store,
        durable_database=tmp_path / "agent" / "durable" / "memory.db",
        project_root=project,
        memory_settings=settings,
    )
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


async def test_agent_end_schedules_extraction_when_policy_enabled(tmp_path: Path) -> None:
    session, _ = build_session(tmp_path, enabled=True)
    await session.prompt("项目使用 uv 管理依赖")

    runtime = session._memory_automation  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    await runtime.run_pending()

    jobs = runtime.manager.automation_history()
    assert len(jobs) == 1
    assert jobs[0].kind == "extraction"
    assert jobs[0].trigger == "agent_end"
    assert jobs[0].status == "failed"
    assert runtime.last_error is not None


async def test_agent_end_does_not_schedule_when_policy_disabled(tmp_path: Path) -> None:
    session, _ = build_session(tmp_path, enabled=False)
    await session.prompt("项目使用 uv 管理依赖")

    runtime = session._memory_automation  # pyright: ignore[reportPrivateUsage]
    assert runtime is not None
    await runtime.run_pending()
    assert runtime.manager.automation_history() == ()
