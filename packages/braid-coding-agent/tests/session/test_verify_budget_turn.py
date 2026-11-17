"""验证预算的回合边界：新的一次用户提示重新给满额度。

预算挂在会话上而不是工具实例上，是因为"连续三次失败"约束的是一次任务。用户换一个
需求继续说，之前那三次失败不该继续压着它；同一回合内的自动重试与压缩续跑则都属于
同一个任务，不能重置。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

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
from braid_ai.types import TextContent
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.verify import VerifyBudget

T0 = 1_760_000_000_000


@pytest.fixture()
def workspace() -> Iterator[Path]:
    """每个测试一个临时目录。用 ``tempfile`` 与仓库其余测试一致。"""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def _model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        thinking_levels=("off",),
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def _stub_tool() -> AgentTool:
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


def build_session(workspace: Path, budget: VerifyBudget) -> AgentSession:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(_model(),))
    faux.set_responses([faux_message([TextContent(text="收到")])])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.in_memory(str(workspace), clock=clock)
    builder = PromptBuilder(
        cwd=str(workspace),
        tools=[_stub_tool()],
        tool_snippets={"read": "Read file contents"},
        tool_guidelines={},
        clock=clock,
    )
    selected = models.get_model("faux", "faux-1")
    assert selected is not None
    agent = Agent(
        stream_fn=models.stream, model=selected, clock=clock, convert_to_llm=convert_to_llm
    )
    return AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        verify=budget,
    )


async def test_a_new_prompt_resets_the_failure_streak(workspace: Path) -> None:
    budget = VerifyBudget(limit=3, consecutive_failures=3, last_summary="old summary")
    session = build_session(workspace, budget)
    try:
        assert session.verify_budget is budget
        assert budget.exhausted is True

        await session.prompt("换个思路再试")

        assert budget.consecutive_failures == 0
        assert budget.last_summary == ""
        assert budget.exhausted is False
    finally:
        await session.dispose()


async def test_a_session_without_verify_has_no_budget(workspace: Path) -> None:
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(_model(),))
    faux.set_responses([faux_message([TextContent(text="收到")])])
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.in_memory(str(workspace), clock=clock)
    builder = PromptBuilder(
        cwd=str(workspace),
        tools=[_stub_tool()],
        tool_snippets={"read": "Read file contents"},
        tool_guidelines={},
        clock=clock,
    )
    selected = models.get_model("faux", "faux-1")
    assert selected is not None
    agent = Agent(
        stream_fn=models.stream, model=selected, clock=clock, convert_to_llm=convert_to_llm
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
    )
    try:
        assert session.verify_budget is None
        await session.prompt("你好")
    finally:
        await session.dispose()
