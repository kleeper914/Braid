"""会话层与计划的接线：``update_plan`` 成功才发事件，失败与重复都静默。

事件只做一件事：把"计划变成什么样"告诉界面。谁写计划（工具 + store）、谁恢复计划
（``/plan`` 与 ``context_status``）分别在 ``tests/tools/test_plan_tools.py`` 与
``tests/session/test_plan_store.py`` 里固定。

全部离线：faux 脚本 + 真实 ``update_plan`` 工具 + 真实会话树。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import pytest

from braid_agent import Agent, AgentTool
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Model,
    ModelCost,
    Models,
    faux_message,
    faux_tool_call,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import (
    AgentSession,
    PlanUpdateEvent,
    PromptBuilder,
    SessionEvent,
    SessionManager,
)
from braid_coding_agent.session.plan import PlanState, PlanStep, PlanStore
from braid_coding_agent.tools.plan import create_update_plan_tool

T0 = 1_760_000_000_000
WINDOW = 128_000


@pytest.fixture()
def workdir() -> Iterator[Path]:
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
        input=["text"],
        cost=ModelCost(),
        context_window=WINDOW,
        max_tokens=4096,
    )


@dataclass(slots=True)
class Harness:
    clock: FakeClock
    faux: FauxProvider
    manager: SessionManager
    session: AgentSession
    store: PlanStore

    @classmethod
    def build(
        cls, *, plan: PlanStore | None = None, manager: SessionManager | None = None
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        selected_model = _model()
        faux = FauxProvider(chunk_size=(8, 8), clock=clock, models=(selected_model,))
        registry = Models(auth=EnvAuthResolver({}))
        registry.set_provider(faux)
        if manager is None:
            manager = SessionManager.in_memory("/proj", clock=clock)
        store = plan if plan is not None else PlanStore(session=manager)
        tools: list[AgentTool] = [create_update_plan_tool(store)]
        builder = PromptBuilder(
            cwd="/proj", tools=tools, tool_snippets={}, tool_guidelines={}, clock=clock
        )
        agent = Agent(
            stream_fn=registry.stream,
            model=selected_model,
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        session = AgentSession(
            agent=agent,
            session=manager,
            models=registry,
            prompt_builder=builder,
            clock=clock,
            plan=store,
        )
        return cls(clock=clock, faux=faux, manager=manager, session=session, store=store)

    def respond(self, *replies: AssistantMessage) -> None:
        self.faux.set_responses(list(replies))

    def collect(self) -> list[SessionEvent]:
        events: list[SessionEvent] = []

        def listen(event: SessionEvent) -> None:
            events.append(event)

        self.session.subscribe(listen)
        return events


def _plan_call(steps: Sequence[dict[str, JsonValue]], call_id: str = "call_1") -> AssistantMessage:
    return faux_message(
        [faux_tool_call("update_plan", {"steps": list(steps)}, id=call_id)],
        stop_reason="toolUse",
    )


def _assistant(text: str = "好的") -> AssistantMessage:
    return faux_message(text)


def plan_events(events: Sequence[SessionEvent]) -> list[PlanUpdateEvent]:
    return [event for event in events if isinstance(event, PlanUpdateEvent)]


# ------------------------------------------------------------------ 事件


async def test_successful_update_dispatches_one_event() -> None:
    harness = Harness.build()
    harness.respond(
        _plan_call(
            [
                {"step": "读认证模块", "status": "completed"},
                {"step": "补测试", "status": "in_progress"},
            ]
        ),
        _assistant("开始干活"),
    )
    events = harness.collect()

    await harness.session.prompt("为认证模块补测试")

    updates = plan_events(events)
    assert len(updates) == 1
    state = updates[0].state
    assert state.revision == 1
    assert state.completed == 1
    assert state.total == 2
    assert state.current is not None and state.current.step == "补测试"


async def test_repeated_identical_update_dispatches_nothing() -> None:
    """模型每回合重复同一份表是常态：去重发生在事件层，界面不会刷屏。"""
    harness = Harness.build()
    steps: list[dict[str, JsonValue]] = [{"step": "读代码", "status": "in_progress"}]
    harness.respond(
        _plan_call(steps, call_id="call_1"),
        _plan_call(steps, call_id="call_2"),
        _assistant("完成"),
    )
    events = harness.collect()

    await harness.session.prompt("继续任务")

    assert len(plan_events(events)) == 1


async def test_changed_update_dispatches_again() -> None:
    harness = Harness.build()
    harness.respond(
        _plan_call([{"step": "读代码", "status": "in_progress"}], call_id="call_1"),
        _plan_call([{"step": "读代码", "status": "completed"}], call_id="call_2"),
        _assistant("完成"),
    )
    events = harness.collect()

    await harness.session.prompt("继续任务")

    updates = plan_events(events)
    assert [update.state.revision for update in updates] == [1, 2]


async def test_failed_update_dispatches_nothing() -> None:
    """非法状态在 schema 层就被挡下：没有计划写入，也就没有事件。"""
    harness = Harness.build()
    harness.respond(
        _plan_call([{"step": "读代码", "status": "done"}], call_id="call_1"),
        _assistant("改一下"),
    )
    events = harness.collect()

    await harness.session.prompt("继续任务")

    assert plan_events(events) == []
    assert harness.store.state.is_empty


async def test_unknown_tool_dispatches_nothing() -> None:
    """脚本硬点了一个不存在的工具：is_error 结果不触发任何计划事件。"""
    harness = Harness.build()
    harness.respond(
        faux_message(
            [faux_tool_call("update_plan", {"steps": []}, id="call_1")], stop_reason="toolUse"
        ),
        _assistant("好"),
    )
    events = harness.collect()

    # 临时换成不认识的工具名，模拟"会话里没装 update_plan"的装配。
    harness.faux.set_responses(
        [
            faux_message(
                [faux_tool_call("nonexistent_tool", {}, id="call_1")], stop_reason="toolUse"
            ),
            _assistant("好"),
        ]
    )
    await harness.session.prompt("开始")

    assert plan_events(events) == []


# ------------------------------------------------------------------ 状态快照


async def test_context_status_carries_the_plan() -> None:
    harness = Harness.build()
    # 装配了 store 但还没提交步骤：plan 是空状态，不是 None。
    empty = harness.session.context_status().plan
    assert empty is not None and empty.is_empty

    harness.respond(_plan_call([{"step": "读代码", "status": "in_progress"}]), _assistant("好"))
    await harness.session.prompt("开始")

    status = harness.session.context_status()
    assert status.plan is not None
    assert status.plan.progress_text() == "0/1 · 正在做：读代码"


async def test_plan_survives_a_fresh_store_over_the_same_manager() -> None:
    """``/resume`` 重建 store：计划从树上回来，而不是从进程内存里。"""
    harness = Harness.build()
    harness.respond(_plan_call([{"step": "写测试", "status": "in_progress"}]), _assistant("好"))
    await harness.session.prompt("开始")

    restored = PlanStore(session=harness.manager)
    assert restored.state.steps == (PlanStep(step="写测试", status="in_progress"),)


async def test_restored_revision_suppresses_duplicate_events() -> None:
    """恢复会话后提交同一份计划：revision 对得上，不再发一次"新计划"事件。"""
    harness = Harness.build()
    harness.respond(_plan_call([{"step": "写测试", "status": "in_progress"}]), _assistant("好"))
    await harness.session.prompt("开始")

    manager = harness.manager
    restored_store = PlanStore(session=manager)
    second = Harness.build(plan=restored_store, manager=manager)
    second.respond(
        _plan_call([{"step": "写测试", "status": "in_progress"}], call_id="call_9"),
        faux_message("继续"),
    )
    events = second.collect()
    await second.session.prompt("继续")

    assert plan_events(events) == []
    assert restored_store.state.revision == 1


def test_plan_state_progress_edges() -> None:
    """progress_text 的三个分支：无计划、进行中、全部完成。"""
    assert PlanState().progress_text() == "无计划"
    all_done = PlanState(
        steps=(
            PlanStep(step="a", status="completed"),
            PlanStep(step="b", status="completed"),
        ),
        revision=1,
    )
    assert all_done.progress_text() == "2/2 完成"
    assert all_done.current is None
