from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from braid_agent import Agent
from braid_ai import EnvAuthResolver, FakeClock, FauxProvider, Model, Models
from braid_coding_agent.mcp import McpRuntime
from braid_coding_agent.memory import MemoryContext
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.tui import Tui, TuiOptions
from braid_coding_agent.permissions.engine import PermissionEngine
from braid_coding_agent.render.theme import LIGHT_THEME
from braid_coding_agent.session import AgentSession, PlanStore, PromptBuilder, SessionManager
from braid_coding_agent.skills.loader import SkillsLoader
from braid_coding_agent.startup.monitor import StartupMonitor
from braid_coding_agent.startup.scheduler import BackgroundScheduler

T0 = 1_760_000_000_000
CWD = "/virtual/workspace"


def build_tui(
    output: Any,
    *,
    pipe: Any = None,
    rows: int = 12,
    columns: int = 80,
    model_catalog: Sequence[Model] | None = None,
    chunk_delay_ms: float = 0,
    skills: SkillsLoader | None = None,
    mcp: McpRuntime | None = None,
    monitor: StartupMonitor | None = None,
    scheduler: BackgroundScheduler | None = None,
    permission_engine: PermissionEngine | None = None,
    memory: MemoryContext | None = None,
) -> Tui:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(
        chunk_size=(4, 4), clock=clock, models=model_catalog, chunk_delay_ms=chunk_delay_ms
    )
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    selected = models.get_model("faux", "faux-1")
    assert selected is not None
    manager = SessionManager.in_memory(CWD, clock=clock)
    builder = PromptBuilder(cwd=CWD, tools=[], tool_snippets={}, tool_guidelines={}, clock=clock)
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
        skills_loader=skills,
        plan=PlanStore(session=manager),
        permission_engine=permission_engine,
        memory=memory,
    )
    tui = Tui(
        session=session,
        build_session=lambda target: session,
        models=models,
        keys=pipe,
        output=output,
        options=TuiOptions(theme=LIGHT_THEME, color=False),
        clock=clock,
        mcp=mcp,
        monitor=monitor,
        scheduler=scheduler,
    )
    tui._faux = faux
    return tui


class SizedOutput:
    """DummyOutput 的可变尺寸替身，仅供无头 resize 断言。"""

    def __init__(self, rows: int, columns: int) -> None:
        self.rows = rows
        self.columns = columns

    def get_size(self) -> tuple[int, int]:
        return (self.columns, self.rows)
