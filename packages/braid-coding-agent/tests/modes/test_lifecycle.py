"""``modes/lifecycle``：终止信号与三种模式共用的收尾序列。

进程级证据在 ``tests/cli/test_signal_shutdown.py``（真进程、真信号）。这里只验
两件进程内能看清楚的事：

1. **收尾期间订阅还在**：``shutdown_session`` 先 ``dispose`` 再退订，客户端才能
   收到 ``message_end`` / ``agent_settled`` 这几条收尾事件——顺序反了它们就消失；
2. **收尾真的放手**：会话文件的锁在收尾结束时已经释放，``aborted`` 消息写进了
   会话文件。
"""

from __future__ import annotations

import asyncio
import os
import signal
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_agent import Agent
from braid_ai import FakeClock, FauxProvider, Models, faux_message
from braid_ai.types import Model, ModelCost
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.lifecycle import (
    TERMINATION_SIGNALS,
    TerminationHandler,
    exit_code_for,
    shutdown_session,
)
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def faux_model() -> Model:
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
        max_tokens=4_096,
    )


def build_session(session_dir: Path) -> tuple[AgentSession, FauxProvider]:
    """一个会慢慢吐字的持久化会话：留出"中途取消"的时间窗。"""
    clock = FakeClock(now=T0, monotonic=0)
    model = faux_model()
    faux = FauxProvider(chunk_size=(4, 4), chunk_delay_ms=20, clock=clock, models=(model,))
    models = Models()
    models.set_provider(faux)
    manager = SessionManager.create("/proj", str(session_dir), clock=clock)
    builder = PromptBuilder(
        cwd="/proj", tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    agent = Agent(stream_fn=models.stream, model=model, clock=clock, convert_to_llm=convert_to_llm)
    session = AgentSession(
        agent=agent, session=manager, models=models, prompt_builder=builder, clock=clock
    )
    return session, faux


# ------------------------------------------------------------------ 退出码


def test_exit_codes_follow_the_shell_convention() -> None:
    assert exit_code_for(signal.SIGTERM) == 143
    assert signal.SIGHUP in TERMINATION_SIGNALS
    assert exit_code_for(signal.SIGHUP) == 129
    assert signal.SIGTERM in TERMINATION_SIGNALS


# --------------------------------------------------------------- 信号处理器


async def test_handler_records_a_real_signal() -> None:
    """真信号投递到本进程：处理器在，进程活着，等待者被唤醒。"""
    handler = TerminationHandler()
    handler.install()
    if not handler.installed:
        pytest.skip("这个事件循环不接受信号处理器")

    try:
        os.kill(os.getpid(), signal.SIGTERM)
        signum = await asyncio.wait_for(handler.wait(), timeout=5)
    finally:
        handler.close()

    assert signum == signal.SIGTERM
    assert handler.exit_code == 143
    assert handler.signal_name == "SIGTERM"


async def test_handler_returns_immediately_when_the_signal_came_first() -> None:
    """信号先到、``wait()`` 后调用：不能挂住。"""
    handler = TerminationHandler()
    handler.install()
    if not handler.installed:
        pytest.skip("这个事件循环不接受信号处理器")

    try:
        os.kill(os.getpid(), signal.SIGHUP)
        await asyncio.sleep(0.05)
        assert handler.signum == signal.SIGHUP
        assert await asyncio.wait_for(handler.wait(), timeout=5) == signal.SIGHUP
    finally:
        handler.close()


# ------------------------------------------------------------------ 收尾序列


async def test_shutdown_keeps_the_subscription_until_the_session_settles(
    workdir: Path,
) -> None:
    """中途收尾时客户端仍然收到 ``agent_settled``。"""
    session, faux = build_session(workdir / "sessions")
    faux.set_responses([faux_message("这段回答足够长，长到中途取消时还没有说完。")])
    events: list[str] = []
    unsubscribe = session.subscribe(lambda event: events.append(event.type))

    run = asyncio.create_task(session.prompt("说一段长话"))
    while "message_update" not in events:
        await asyncio.sleep(0.01)

    await shutdown_session(session, unsubscribe=unsubscribe, drain=lambda: _drain(run))

    assert "agent_settled" in events
    assert events[-1] == "agent_settled"
    assert session.session.is_locked is False


async def test_shutdown_writes_the_aborted_message_before_releasing_the_file(
    workdir: Path,
) -> None:
    session, faux = build_session(workdir / "sessions")
    faux.set_responses([faux_message("这段回答足够长，长到中途取消时还没有说完。")])
    path = session.session.get_session_file()
    assert path is not None

    run = asyncio.create_task(session.prompt("说一段长话"))
    while not session.is_streaming:
        await asyncio.sleep(0.01)

    await shutdown_session(session, drain=lambda: _drain(run))

    reopened = SessionManager.open(path)
    try:
        last = reopened.get_branch()[-1]
        message = getattr(last, "message", None)
        assert getattr(message, "stop_reason", None) == "aborted"
    finally:
        reopened.release_lock()


async def _drain(task: asyncio.Task[None]) -> None:
    """等后台 run 收尾。``dispose`` 之后它应该已经或马上结束。"""
    await asyncio.wait_for(task, timeout=10)
