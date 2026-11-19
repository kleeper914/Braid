"""SessionHub：序号、缓冲、订阅、批准与提问。

这些行为只在多客户端场景下才暴露：一个客户端断了要从缓冲补发，一个客户端不读了
不能拖住会话，批准请求要在事件流里出现并且能被另一个请求回答。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import pytest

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
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.permissions.engine import PermissionPrompt, PermissionRequest
from braid_coding_agent.questions import QuestionOption, QuestionRequest
from braid_coding_agent.server.errors import ApiError
from braid_coding_agent.server.hub import (
    BUFFER_SIZE,
    SUBSCRIBER_QUEUE_SIZE,
    SessionHub,
    Subscription,
)
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000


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
        context_window=128_000,
        max_tokens=4_096,
    )


def build_hub(
    *, buffer_size: int = BUFFER_SIZE, question_timeout: float = 300.0
) -> tuple[SessionHub, FauxProvider]:
    """一个接在 faux 上的会话外壳。请求由测试通过 ``faux.set_responses`` 排定。"""
    clock = FakeClock(now=T0, monotonic=0)
    catalog = (_model(),)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=catalog)
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.in_memory("/proj", clock=clock)
    builder = PromptBuilder(
        cwd="/proj", tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    agent = Agent(
        stream_fn=models.stream,
        model=catalog[0],
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
    )
    hub = SessionHub(session, buffer_size=buffer_size, question_timeout=question_timeout)
    hub.start()
    return hub, faux


@pytest.fixture()
async def hub() -> AsyncIterator[tuple[SessionHub, FauxProvider]]:
    built = build_hub()
    yield built
    await built[0].close()


async def _drain(subscription: Subscription, hub: SessionHub) -> list[dict[str, object]]:
    """把订阅队列里现成的事件全部取出（不等待）。"""
    frames, closed = hub.subscription_frames(subscription, keepalive=0.01)
    assert not closed
    return [_decode(frame.data) for frame in frames]


def _decode(payload: str) -> dict[str, object]:
    parsed = json.loads(payload)
    assert isinstance(parsed, dict)
    return parsed


async def test_publish_assigns_sequence_numbers_and_bounds_the_buffer() -> None:
    hub, _ = build_hub(buffer_size=3)
    try:
        for index in range(5):
            hub.publish({"type": "custom", "index": index})
        assert hub.seq == 5
        assert hub.buffered == (3, 5)
    finally:
        await hub.close()


async def test_subscribe_replays_only_events_after_since() -> None:
    hub, _ = build_hub()
    try:
        hub.publish({"type": "a"})
        hub.publish({"type": "b"})
        subscription = hub.subscribe(1)
        replayed = await _drain(subscription, hub)
        assert [event["type"] for event in replayed] == ["b"]
        hub.publish({"type": "c"})
        lived = await _drain(subscription, hub)
        assert [event["type"] for event in lived] == ["c"]
    finally:
        await hub.close()


async def test_subscribe_rejects_a_position_outside_the_buffer() -> None:
    hub, _ = build_hub(buffer_size=2)
    try:
        for _ in range(4):
            hub.publish({"type": "x"})
        with pytest.raises(ValueError):
            hub.subscribe(1)
    finally:
        await hub.close()


async def test_slow_subscriber_is_dropped_instead_of_blocking_the_session() -> None:
    hub, _ = build_hub()
    try:
        subscription = hub.subscribe()
        for index in range(SUBSCRIBER_QUEUE_SIZE + 5):
            hub.publish({"type": "x", "index": index})
        # 队列满了之后订阅者被摘掉，服务端不会再为它保留任何东西。
        _, closed = hub.subscription_frames(subscription)
        assert closed is True
    finally:
        await hub.close()


async def test_close_notifies_subscribers() -> None:
    hub, _ = build_hub()
    subscription = hub.subscribe()
    await hub.close()
    _, closed = hub.subscription_frames(subscription, keepalive=0.01)
    assert closed is True


async def test_prompt_wait_returns_the_final_message(hub: tuple[SessionHub, FauxProvider]) -> None:
    shell, faux = hub
    faux.set_responses([faux_message("你好")])
    result = await shell.prompt("在吗", wait=True)
    assert result["disposition"] == "completed"
    message = result["message"]
    assert isinstance(message, dict)
    assert message["role"] == "assistant"


async def test_prompt_while_busy_returns_conflict(
    hub: tuple[SessionHub, FauxProvider],
) -> None:
    shell, faux = hub
    faux.set_responses([faux_message("慢"), faux_message("慢")])
    task = asyncio.create_task(shell.prompt("第一句"))
    await asyncio.sleep(0)
    with pytest.raises(ApiError) as excinfo:
        await shell.prompt("第二句")
    assert excinfo.value.status == 409
    await task
    await shell.abort()


async def test_permission_request_flows_through_events_and_pending(
    hub: tuple[SessionHub, FauxProvider],
) -> None:
    shell, _ = hub
    request = PermissionRequest(
        tool_name="bash",
        tool_call_id="call-1",
        args={"command": "rm -rf build"},
        cwd="/proj",
        paths=(),
        command="rm -rf build",
        external=False,
        fingerprint="bash:rm -rf build",
    )
    prompt = PermissionPrompt(request=request, reason="需要批准", rule="bash.*", mode="ask")
    subscription = shell.subscribe()
    task = asyncio.create_task(shell.request_approval(prompt, None))
    await asyncio.sleep(0)
    events = await _drain(subscription, shell)
    assert events[0]["type"] == "permission_request"
    request_id = str(events[0]["requestId"])
    assert shell.pending_permissions() == [{"requestId": request_id, "tool": "bash"}]
    shell.answer_permission(request_id, "session")
    answer = await task
    assert answer.scope == "session"
    resolved = await _drain(subscription, shell)
    assert resolved[-1]["type"] == "permission_response"
    assert resolved[-1]["scope"] == "session"


async def test_question_request_cancel_semantics(
    hub: tuple[SessionHub, FauxProvider],
) -> None:
    shell, _ = hub
    request = QuestionRequest(
        question="选哪个？",
        options=(QuestionOption(label="A", description="第一个"),),
        header="选择",
    )
    task = asyncio.create_task(shell.request_question(request, None))
    await asyncio.sleep(0)
    pending = shell.pending_questions()
    assert len(pending) == 1
    request_id = str(pending[0]["requestId"])
    shell.answer_question(request_id, (), "")
    answer = await task
    assert answer.cancelled is True


async def test_answer_unknown_request_is_not_found(hub: tuple[SessionHub, FauxProvider]) -> None:
    shell, _ = hub
    with pytest.raises(ApiError) as excinfo:
        shell.answer_permission("permission-99", "once")
    assert excinfo.value.status == 404


async def test_question_times_out_and_marks_the_event() -> None:
    """客户端走掉时，提问不能把 run 永远挂住。"""
    hub, _ = build_hub(question_timeout=0.01)
    try:
        subscription = hub.subscribe()
        answer = await hub.request_question(QuestionRequest(question="在吗"), None)
        assert answer.cancelled is True
        events = await _drain(subscription, hub)
        assert events[-1]["type"] == "question_response"
        assert events[-1]["timeout"] is True
        assert hub.pending_questions() == []
    finally:
        await hub.close()


async def test_keepalive_returns_no_frames_when_idle() -> None:
    hub, _ = build_hub()
    try:
        subscription = hub.subscribe()
        frames, closed = hub.subscription_frames(subscription, keepalive=0.01)
        assert frames == []
        assert closed is False
    finally:
        await hub.close()
