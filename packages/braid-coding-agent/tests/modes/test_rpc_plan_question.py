"""RPC 的计划与提问协议：``plan_update``、``question_request``、``question_response``。

进程内契约测试（真进程端到端在 ``tests/cli/test_rpc_plan_question.py``）。
全部离线：faux 脚本 + 内存会话 + 真实的 ``update_plan`` / ``question`` 工具。

与权限（``permission_request`` / ``permission_response``）同构的三条规则在这里固定：

1. ``requestId`` 关联一次提问，命令 ``id`` 关联一条客户端命令，两者分开；
2. 客户端离线、运行取消、会话切换时，挂起的提问全部按取消收尾——工具收到
   ``is_error`` 结果，模型改用默认假设，run 才能结束；
3. 服务端收到回答后写出 ``question_response`` 作为审计确认。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from braid_agent import Agent, AgentTool
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
    faux_tool_call,
)
from braid_ai.types import TextContent, ToolResultMessage
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.json_mode import session_event_to_wire
from braid_coding_agent.modes.rpc import RpcServer
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.questions import QuestionAnswer, QuestionHandler, QuestionRequest
from braid_coding_agent.session import AgentSession, PlanUpdateEvent, PromptBuilder, SessionManager
from braid_coding_agent.session.plan import PlanStore
from braid_coding_agent.session.plan_mode import PlanMode
from braid_coding_agent.tools.plan import create_update_plan_tool
from braid_coding_agent.tools.question import create_question_tool
from braid_coding_agent.tools.submit_plan import create_submit_plan_tool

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


@dataclass(slots=True)
class Harness:
    clock: FakeClock
    faux: FauxProvider
    models: Models
    manager: SessionManager
    session: AgentSession
    store: PlanStore
    plan_mode: PlanMode
    engine: PermissionEngine

    @classmethod
    def build(cls) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(model(),))
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        manager = SessionManager.in_memory("/proj", clock=clock)
        store = PlanStore(session=manager)
        engine = PermissionEngine(
            settings=PermissionSettings(mode="full", default="allow"), cwd="/proj"
        )
        plan_mode = PlanMode(session=manager, engine=engine)
        plan_mode.attach_tool(create_submit_plan_tool(plan_mode))
        tools: list[AgentTool] = [create_update_plan_tool(store), create_question_tool(_ask)]
        builder = PromptBuilder(
            cwd="/proj", tools=tools, tool_snippets={}, tool_guidelines={}, clock=clock
        )
        agent = Agent(
            stream_fn=models.stream,
            model=models.get_model("faux", "faux-1"),
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        agent.state.tools = tools
        session = AgentSession(
            agent=agent,
            session=manager,
            models=models,
            prompt_builder=builder,
            clock=clock,
            plan=store,
            plan_mode=plan_mode,
            permission_engine=engine,
        )
        return cls(
            clock=clock,
            faux=faux,
            models=models,
            manager=manager,
            session=session,
            store=store,
            plan_mode=plan_mode,
            engine=engine,
        )

    def respond(self, *replies: AssistantMessage) -> None:
        self.faux.set_responses(list(replies))


#: RPC 服务器的提问通道，由夹具在每个用例开始时绑定到具体的服务器实例。
_QUESTION_SERVER: dict[str, object] = {}


async def _ask(request: QuestionRequest, signal: object) -> QuestionAnswer:
    handler = _QUESTION_SERVER.get("rpc")
    if handler is None:
        return QuestionAnswer(cancelled=True)
    return await handler(request, signal)  # type: ignore[arg-type]


class Pipe:
    """把命令喂给服务器并收集它写出的每一条记录。"""

    def __init__(self, server: RpcServer) -> None:
        self.server = server
        self.records: list[dict[str, Any]] = []
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Pipe:
        self._task = asyncio.create_task(self.server.run(self._chunks(), self._write))
        _QUESTION_SERVER["rpc"] = self.server.request_question
        return self

    async def __aexit__(self, *_exc: object) -> None:
        _QUESTION_SERVER.pop("rpc", None)
        await self.close()

    async def _chunks(self) -> AsyncIterator[bytes]:
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def _write(self, record: dict[str, Any]) -> None:
        self.records.append(record)

    def send(self, command: dict[str, Any]) -> None:
        self._queue.put_nowait(json.dumps(command, ensure_ascii=False).encode() + b"\n")

    async def close(self) -> None:
        if self._task is None:
            return
        task, self._task = self._task, None
        self._queue.put_nowait(None)
        await asyncio.wait_for(task, timeout=10)

    async def wait_for(
        self, predicate: Callable[[dict[str, Any]], bool], *, timeout: float = 10.0
    ) -> dict[str, Any]:
        async def poll() -> dict[str, Any]:
            while True:
                for record in self.records:
                    if predicate(record):
                        return record
                await asyncio.sleep(0)

        return await asyncio.wait_for(poll(), timeout=timeout)

    def records_of(self, kind: str) -> list[dict[str, Any]]:
        return [record for record in self.records if record.get("type") == kind]

    async def settled(self, *, nth: int = 1, timeout: float = 10.0) -> dict[str, Any]:
        async def poll() -> dict[str, Any]:
            while True:
                settled = [
                    record for record in self.records if record.get("type") == "agent_settled"
                ]
                if len(settled) >= nth:
                    return settled[nth - 1]
                await asyncio.sleep(0)

        return await asyncio.wait_for(poll(), timeout=timeout)


def _plan_call(steps: list[dict[str, str]], call_id: str = "call_1") -> AssistantMessage:
    return faux_message(
        [faux_tool_call("update_plan", {"steps": steps}, id=call_id)], stop_reason="toolUse"
    )


def _question_call(
    question: str, options: list[dict[str, str]], call_id: str = "call_1"
) -> AssistantMessage:
    return faux_message(
        [faux_tool_call("question", {"question": question, "options": options}, id=call_id)],
        stop_reason="toolUse",
    )


def tool_results(manager: SessionManager) -> list[str]:
    texts: list[str] = []
    for entry in manager.get_entries():
        message = getattr(entry, "message", None)
        if not isinstance(message, ToolResultMessage):
            continue
        texts.extend(block.text for block in message.content if isinstance(block, TextContent))
    return texts


# ------------------------------------------------------------------ plan_update


async def test_plan_update_reaches_the_client() -> None:
    harness = Harness.build()
    harness.respond(
        _plan_call(
            [
                {"step": "读认证模块", "status": "completed"},
                {"step": "补测试", "status": "in_progress"},
            ]
        ),
        faux_message("开始"),
    )
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p", "type": "prompt", "message": "补测试"})
        await pipe.settled()

        updates = pipe.records_of("plan_update")
        assert len(updates) == 1
        plan = updates[0]["plan"]
        assert plan["revision"] == 1
        assert plan["total"] == 2
        assert plan["completed"] == 1
        assert plan["steps"][1]["status"] == "in_progress"
        # 事件顺序：先看到工具结束，再看到计划变化。
        order = [record.get("type") for record in pipe.records]
        assert order.index("tool_execution_end") < order.index("plan_update")


async def test_get_state_includes_the_plan() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "s1", "type": "get_state"})
        before = await pipe.wait_for(lambda r: r.get("id") == "s1")
        assert "plan" not in before["data"]

        harness.respond(
            _plan_call([{"step": "读代码", "status": "in_progress"}]), faux_message("好")
        )
        pipe.send({"id": "p", "type": "prompt", "message": "开始"})
        await pipe.settled()

        pipe.send({"id": "s2", "type": "get_state"})
        after = await pipe.wait_for(lambda r: r.get("id") == "s2")
        assert after["data"]["plan"]["steps"] == [{"step": "读代码", "status": "in_progress"}]


# ------------------------------------------------------------------ question


async def test_question_round_trip() -> None:
    harness = Harness.build()
    harness.respond(
        _question_call("用哪个数据库？", [{"label": "MySQL"}, {"label": "SQLite"}]),
        faux_message("继续"),
    )
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p", "type": "prompt", "message": "初始化数据库"})
        request = await pipe.wait_for(lambda r: r.get("type") == "question_request")
        request_id = request["requestId"]
        assert request["question"] == "用哪个数据库？"
        assert [option["label"] for option in request["options"]] == ["MySQL", "SQLite"]
        assert request["multiple"] is False

        pipe.send(
            {
                "id": "q1",
                "type": "question_response",
                "requestId": request_id,
                "selected": ["SQLite"],
            }
        )
        await pipe.settled()

        response = await pipe.wait_for(lambda r: r.get("id") == "q1")
        assert response["success"] is True
        audit = pipe.records_of("question_response")
        assert audit[0]["requestId"] == request_id
        assert audit[0]["selected"] == ["SQLite"]
        assert audit[0]["cancelled"] is False
        assert any("用户选择：SQLite" in text for text in tool_results(harness.manager))


async def test_question_cancel_is_an_error_result() -> None:
    harness = Harness.build()
    harness.respond(
        _question_call("用哪个数据库？", [{"label": "MySQL"}]),
        faux_message("已按默认假设继续"),
    )
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p", "type": "prompt", "message": "初始化数据库"})
        request = await pipe.wait_for(lambda r: r.get("type") == "question_request")

        # 没有 selected 也没有 custom：按取消处理。
        pipe.send({"id": "q1", "type": "question_response", "requestId": request["requestId"]})
        await pipe.settled()

        audit = pipe.records_of("question_response")
        assert audit[0]["cancelled"] is True
        texts = tool_results(harness.manager)
        assert any("取消" in text and "默认假设" in text for text in texts)


async def test_abort_denies_pending_questions() -> None:
    """运行被取消时，挂起的提问立刻收成取消答案，run 才能落盘结束。"""
    harness = Harness.build()
    harness.respond(
        _question_call("用哪个数据库？", [{"label": "MySQL"}]),
        faux_message("取消后的回答"),
    )
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p", "type": "prompt", "message": "初始化数据库"})
        await pipe.wait_for(lambda r: r.get("type") == "question_request")
        pipe.send({"id": "a", "type": "abort"})
        settled = await pipe.settled()

        assert settled["aborted"] is True
        texts = tool_results(harness.manager)
        assert any("取消" in text for text in texts)


async def test_unknown_request_id_is_an_error() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send(
            {"id": "q1", "type": "question_response", "requestId": "question-99", "selected": ["x"]}
        )
        response = await pipe.wait_for(lambda r: r.get("id") == "q1")
        assert response["success"] is False
        assert "Unknown or settled" in response["error"]


# ------------------------------------------------------------------ json wire


def test_plan_update_wire_shape() -> None:
    from braid_coding_agent.session.plan import PlanState, PlanStep

    event = PlanUpdateEvent(
        state=PlanState(steps=(PlanStep(step="读代码", status="in_progress"),), revision=2)
    )

    wire = session_event_to_wire(event)

    assert wire["type"] == "plan_update"
    assert wire["plan"]["revision"] == 2
    assert wire["plan"]["steps"] == [{"step": "读代码", "status": "in_progress"}]


def test_question_handler_type_is_importable() -> None:
    """REPL 与 RPC 都实现 :data:`QuestionHandler`；类型必须从公开入口可导入。"""
    handler: QuestionHandler = _ask
    assert handler is not None


# ------------------------------------------------------------------ plan 命令


async def test_plan_command_enters_and_reports_state() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p1", "type": "plan", "action": "enter", "goal": "加 MCP"})
        response = await pipe.wait_for(lambda r: r.get("id") == "p1")

        assert response["success"] is True
        assert response["data"]["planMode"]["active"] is True
        assert response["data"]["planMode"]["goal"] == "加 MCP"
        assert harness.engine.settings.restriction == "plan"
        events = pipe.records_of("plan_mode")
        assert events and events[0]["reason"] == "entered"

        pipe.send({"id": "s1", "type": "get_state"})
        state = await pipe.wait_for(lambda r: r.get("id") == "s1")
        assert state["data"]["planMode"]["active"] is True


async def test_plan_command_approve_reports_a_missing_plan() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p1", "type": "plan", "action": "enter"})
        await pipe.wait_for(lambda r: r.get("id") == "p1")

        pipe.send({"id": "p2", "type": "plan", "action": "approve"})
        response = await pipe.wait_for(lambda r: r.get("id") == "p2")

        assert response["success"] is False
        assert "没有可批准" in response["error"]
        assert harness.engine.settings.restriction == "plan"


async def test_plan_command_leave_restores_the_mode() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "p1", "type": "plan", "action": "enter", "goal": "加 MCP"})
        await pipe.wait_for(lambda r: r.get("id") == "p1")

        pipe.send({"id": "p2", "type": "plan", "action": "leave"})
        response = await pipe.wait_for(lambda r: r.get("id") == "p2")

        assert response["success"] is True
        assert response["data"]["planMode"]["active"] is False
        assert harness.engine.settings.mode == "full"


async def test_submit_plan_reaches_the_client_and_can_be_approved() -> None:
    harness = Harness.build()
    async with Pipe(RpcServer(session=harness.session)) as pipe:
        pipe.send({"id": "e", "type": "plan", "action": "enter", "goal": "加 MCP"})
        await pipe.wait_for(lambda r: r.get("id") == "e")

        harness.respond(
            faux_message(
                [faux_tool_call("submit_plan", {"plan": "# 计划\n\n1. 读 mcp 模块"}, id="submit")],
                stop_reason="toolUse",
            ),
            faux_message("计划已提交。"),
        )
        pipe.send({"id": "p", "type": "prompt", "message": "给个方案"})
        await pipe.settled()

        submitted = [r for r in pipe.records_of("plan_mode") if r["reason"] == "submitted"]
        assert submitted
        assert submitted[0]["planMode"]["plan"].startswith("# 计划")

        pipe.send({"id": "a", "type": "plan", "action": "approve"})
        approved = await pipe.wait_for(lambda r: r.get("id") == "a")
        assert approved["success"] is True
        assert approved["data"]["planMode"]["approved"] is True
        assert harness.engine.settings.mode == "full"


def test_plan_mode_event_wire_shape() -> None:
    from braid_coding_agent.session.agent_session import PlanModeEvent
    from braid_coding_agent.session.plan_mode import PlanModeState

    event = PlanModeEvent(
        state=PlanModeState(active=True, goal="加 MCP", plan="# 计划", revision=1),
        reason="submitted",
    )

    wire = session_event_to_wire(event)

    assert wire["type"] == "plan_mode"
    assert wire["reason"] == "submitted"
    assert wire["planMode"]["revision"] == 1
    assert wire["planMode"]["plan"] == "# 计划"
