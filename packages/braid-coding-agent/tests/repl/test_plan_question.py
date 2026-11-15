"""REPL 的计划与提问用户面：``/plan``、状态行进度、计划渲染、交互问答。

进程内跑：faux provider + 脚本化输入。``request_question`` 直接调用以固定解析规则；
工具 → REPL 的整条链路用一次真实 prompt 走通。
"""

from __future__ import annotations

import asyncio
import io
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from braid_agent import Agent, AgentTool
from braid_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
    faux_tool_call,
)
from braid_ai.cancel import CancelToken
from braid_ai.types import AssistantMessage, TextContent, ToolResultMessage
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.questions import QuestionAnswer, QuestionOption, QuestionRequest
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.session.plan import PlanStep, PlanStore
from braid_coding_agent.tools.plan import create_update_plan_tool
from braid_coding_agent.tools.question import create_question_tool

T0 = 1_760_000_000_000


@dataclass(slots=True)
class ScriptedInput:
    """按顺序吐出预置行，吐完就是 EOF。"""

    lines: list[str]
    prompts: list[str] = field(default_factory=list[str])

    async def read_line(self, prompt: str) -> str | None:
        self.prompts.append(prompt)
        await asyncio.sleep(0)
        return self.lines.pop(0) if self.lines else None

    def close(self) -> None:
        return None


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
        max_tokens=4096,
    )


#: REPL 的提问通道。CLI 在 REPL 构造完成之后绑定真实现；测试里由夹具绑定。
_QUESTION_CHANNEL: dict[str, object] = {}


async def _dispatch_question(
    request: QuestionRequest, signal: CancelToken | None
) -> QuestionAnswer:
    handler = _QUESTION_CHANNEL.get("repl")
    if handler is None:
        return QuestionAnswer(cancelled=True)
    return await handler(request, signal)  # type: ignore[operator]


def _tools(store: PlanStore) -> list[AgentTool]:
    return [create_update_plan_tool(store), create_question_tool(_dispatch_question)]


def _session_for(
    manager: SessionManager,
    models: Models,
    clock: FakeClock,
    *,
    with_tools: bool = True,
) -> tuple[AgentSession, PlanStore]:
    """一个会话与其计划 store。**同一个实例**必须同时交给工具与会话，两者才不脱节。"""
    store = PlanStore(session=manager)
    tools = _tools(store) if with_tools else []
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
        plan=store if with_tools else None,
    )
    return session, store


@dataclass(slots=True)
class Harness:
    clock: FakeClock
    faux: FauxProvider
    models: Models
    manager: SessionManager
    session: AgentSession
    store: PlanStore

    @classmethod
    def build(cls, workdir: Path) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(_model(),))
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        manager = SessionManager.in_memory(str(workdir), clock=clock)
        session, store = _session_for(manager, models, clock)
        return cls(
            clock=clock, faux=faux, models=models, manager=manager, session=session, store=store
        )

    def respond(self, *replies: AssistantMessage) -> None:
        self.faux.set_responses(list(replies))

    def build_repl(self, lines: Sequence[str]) -> tuple[Repl, ScriptedInput, io.StringIO]:
        """全部输入走脚本化 stdin：``run(None)`` 后循环逐行消费，斜杠命令照样解析。"""
        scripted = ScriptedInput(list(lines))
        out = io.StringIO()
        repl = Repl(
            session=self.session,
            build_session=lambda target: _session_for(target, self.models, self.clock)[0],
            models=self.models,
            input=scripted,
            output=out,
            renderer=StreamRenderer(out, style=RenderStyle(width=80, color=False), live=False),
            options=ReplOptions(width=80, color=False, banner=False),
            clock=self.clock,
        )
        _QUESTION_CHANNEL["repl"] = repl.request_question
        return repl, scripted, out


async def run_repl(repl: Repl) -> None:
    await repl.run(None)


def _plan_call(steps: list[dict[str, str]], call_id: str) -> AssistantMessage:
    return faux_message(
        [faux_tool_call("update_plan", {"steps": steps}, id=call_id)], stop_reason="toolUse"
    )


def _question_call(question: str, options: list[dict[str, str]], call_id: str) -> AssistantMessage:
    return faux_message(
        [faux_tool_call("question", {"question": question, "options": options}, id=call_id)],
        stop_reason="toolUse",
    )


def tool_result_texts(manager: SessionManager) -> list[str]:
    texts: list[str] = []
    for entry in manager.get_entries():
        message = getattr(entry, "message", None)
        if not isinstance(message, ToolResultMessage):
            continue
        texts.extend(block.text for block in message.content if isinstance(block, TextContent))
    return texts


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)
    _QUESTION_CHANNEL.clear()


# ------------------------------------------------------------------ /plan


async def test_plan_command_with_no_plan(workdir: Path) -> None:
    harness = Harness.build(workdir)
    lines = ["/plan", "/quit"]
    repl, _, out = harness.build_repl(lines)

    await run_repl(repl)

    assert "还没有计划" in out.getvalue()


async def test_plan_command_shows_every_step(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.store.update(
        [
            PlanStep(step="读认证模块", status="completed"),
            PlanStep(step="补测试", status="in_progress"),
        ]
    )
    lines = ["/plan", "/quit"]
    repl, _, out = harness.build_repl(lines)

    await run_repl(repl)

    text = out.getvalue()
    assert "计划" in text
    assert "1/2 完成" in text
    assert "[x] 1. 读认证模块" in text
    assert "[>] 2. 补测试" in text


async def test_plan_command_without_the_tool(workdir: Path) -> None:
    """没装配 update_plan 时明说，而不是显示一个永远为空的计划。"""
    harness = Harness.build(workdir)
    lines = ["/plan", "/quit"]
    repl, _, out = harness.build_repl(lines)
    repl._session, _ = _session_for(
        harness.manager, harness.models, harness.clock, with_tools=False
    )

    await run_repl(repl)

    assert "没有装配 update_plan" in out.getvalue()


# ------------------------------------------------------------------ 渲染与状态行


async def test_plan_update_event_is_rendered(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond(
        _plan_call(
            [
                {"step": "读认证模块", "status": "completed"},
                {"step": "补测试", "status": "in_progress"},
            ],
            call_id="call_1",
        ),
        faux_message("开始"),
    )
    repl, _, out = harness.build_repl(["为认证模块补测试", "/quit"])

    await run_repl(repl)

    text = out.getvalue()
    assert "计划（第 1 版 · 1/2 完成 · 正在做：补测试）" in text
    assert "[x] 1. 读认证模块" in text


async def test_identical_plan_update_is_not_rendered_twice(workdir: Path) -> None:
    harness = Harness.build(workdir)
    steps: list[dict[str, str]] = [{"step": "读代码", "status": "in_progress"}]
    harness.respond(
        _plan_call(steps, call_id="call_1"),
        _plan_call(steps, call_id="call_2"),
        faux_message("完成"),
    )
    lines = ["继续任务", "/quit"]
    repl, _, out = harness.build_repl(lines)

    await run_repl(repl)

    assert out.getvalue().count("计划（第 1 版") == 1


async def test_status_line_carries_plan_progress(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.store.update(
        [
            PlanStep(step="读认证模块", status="completed"),
            PlanStep(step="补测试", status="in_progress"),
        ]
    )
    repl, _, _ = harness.build_repl([])

    assert "计划 1/2 · 正在做：补测试" in repl._status_line_text()


# ------------------------------------------------------------------ 提问


async def test_question_flow_through_repl(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond(
        _question_call("用哪个数据库？", [{"label": "MySQL"}, {"label": "SQLite"}], "call_1"),
        faux_message("按你的选择继续"),
    )
    lines = ["初始化数据库", "2", "/quit"]
    repl, _, out = harness.build_repl(lines)

    await run_repl(repl)

    text = out.getvalue()
    assert "用哪个数据库？" in text
    assert "2. SQLite" in text
    assert any(
        "用户选择：SQLite" in text_entry for text_entry in tool_result_texts(harness.manager)
    )


async def test_question_cancel_lets_the_model_continue(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond(
        _question_call("用哪个数据库？", [{"label": "MySQL"}, {"label": "SQLite"}], "call_1"),
        faux_message("已按默认假设 MySQL 继续"),
    )
    lines = ["初始化数据库", "", "/quit"]
    repl, _, out = harness.build_repl(lines)

    await run_repl(repl)

    assert "✗ question" in out.getvalue()  # is_error 摘要
    joined = "\n".join(tool_result_texts(harness.manager))
    assert "取消" in joined and "默认假设" in joined


async def test_request_question_parses_multi_select_and_custom(workdir: Path) -> None:
    harness = Harness.build(workdir)
    request = QuestionRequest(
        question="补哪几种测试？",
        options=(
            QuestionOption(label="单元测试", description="快"),
            QuestionOption(label="集成测试"),
        ),
        multiple=True,
    )

    repl, scripted, _ = harness.build_repl([])
    scripted.lines = ["1, 2"]
    first = await repl.request_question(request, None)
    assert first.selected == ("单元测试", "集成测试")

    scripted.lines = ["用 Postgres"]
    second = await repl.request_question(request, None)
    assert second.custom == "用 Postgres"

    scripted.lines = ["n"]
    third = await repl.request_question(request, None)
    assert third.cancelled is True

    scripted.lines = ["999"]
    fourth = await repl.request_question(request, None)
    assert fourth.custom == "999"


async def test_request_question_single_select_takes_first(workdir: Path) -> None:
    harness = Harness.build(workdir)
    request = QuestionRequest(
        question="用哪个？",
        options=(QuestionOption(label="A"), QuestionOption(label="B")),
        multiple=False,
    )
    repl, scripted, _ = harness.build_repl([])
    scripted.lines = ["2, 1"]

    answer = await repl.request_question(request, None)

    assert answer.selected == ("B",)
