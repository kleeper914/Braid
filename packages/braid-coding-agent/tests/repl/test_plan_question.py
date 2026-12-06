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
from braid_ai.transcript import get_current_system_message, get_current_system_text
from braid_ai.types import AssistantMessage, TextContent, ToolResultMessage, UserMessage
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.questions import QuestionAnswer, QuestionOption, QuestionRequest
from braid_coding_agent.render import RenderStyle, StreamRenderer
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.session.plan import PlanStep, PlanStore
from braid_coding_agent.session.plan_mode import PlanMode
from braid_coding_agent.tools.plan import create_update_plan_tool
from braid_coding_agent.tools.question import create_question_tool
from braid_coding_agent.tools.submit_plan import create_submit_plan_tool
from braid_coding_agent.tools.write import create_write_tool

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
    with_permission: bool = False,
    extra_tools: Sequence[AgentTool] = (),
) -> tuple[AgentSession, PlanStore]:
    """一个会话与其计划 store。**同一个实例**必须同时交给工具与会话，两者才不脱节。

    ``with_permission`` 同时决定规划模式是否装配：没有权限引擎的规划模式只剩提示词，
    产品里不会出现，测试里也不该造出来。
    """
    store = PlanStore(session=manager)
    tools = [*(_tools(store) if with_tools else []), *extra_tools]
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
    engine = (
        PermissionEngine(settings=PermissionSettings(mode="full", default="allow"), cwd="/proj")
        if with_permission
        else None
    )
    plan_mode = None
    if engine is not None:
        plan_mode = PlanMode(session=manager, engine=engine)
        plan_mode.attach_tool(create_submit_plan_tool(plan_mode))
    session = AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        plan=store if with_tools else None,
        plan_mode=plan_mode,
        permission_engine=engine,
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


def _submit_call(plan: str, call_id: str) -> AssistantMessage:
    return faux_message(
        [faux_tool_call("submit_plan", {"plan": plan}, id=call_id)], stop_reason="toolUse"
    )


def _user_texts(manager: SessionManager) -> list[str]:
    texts: list[str] = []
    for entry in manager.get_entries():
        message = getattr(entry, "message", None)
        if not isinstance(message, UserMessage):
            continue
        texts.extend(block.text for block in message.content if isinstance(block, TextContent))
    return texts


def _system_text(session: AgentSession) -> str:
    return get_current_system_text(session.agent.state.messages)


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


async def test_plan_command_enters_plan_mode(workdir: Path) -> None:
    """``/plan`` 无参数进入规划模式：模式持久生效，权限引擎切到只读。"""
    harness = Harness.build(workdir)
    session, _ = _session_for(harness.manager, harness.models, harness.clock, with_permission=True)
    harness.session = session
    repl, _, out = harness.build_repl(["/plan", "/quit"])

    await run_repl(repl)

    text = out.getvalue()
    assert "已进入规划模式（只读）" in text
    assert "用 /plan off 退出" in text
    mode = session.plan_mode
    assert mode is not None and mode.state.active is True
    engine = session.permission_engine
    assert engine is not None and engine.settings.restriction == "plan"
    assert "规划模式（只读）" in repl._status_line_text()


async def test_plan_show_prints_the_plan_and_the_step_table(workdir: Path) -> None:
    harness = Harness.build(workdir)
    session, store = _session_for(
        harness.manager, harness.models, harness.clock, with_permission=True
    )
    harness.session = session
    mode = session.plan_mode
    assert mode is not None
    await mode.enter("加 MCP 支持")
    await mode.submit("# 实施计划\n\n1. 读 mcp 模块")
    store.update(
        [
            PlanStep(step="读认证模块", status="completed"),
            PlanStep(step="补测试", status="in_progress"),
        ]
    )
    repl, _, out = harness.build_repl(["/plan show", "/quit"])

    await run_repl(repl)

    text = out.getvalue()
    assert "状态：规划中（只读）· 目标 加 MCP 支持 · 第 1 版 · 等待批准" in text
    assert "1. 读 mcp 模块" in text
    assert "[x] 1. 读认证模块" in text


async def test_plan_command_without_plan_mode(workdir: Path) -> None:
    """没有规划模式时说清原因，而不是显示一个永远为空的计划。"""
    harness = Harness.build(workdir)

    repl, _, out = harness.build_repl(["/plan", "/quit"])

    await run_repl(repl)

    assert "没有装配规划模式" in out.getvalue()


async def test_plan_with_goal_sends_a_turn_and_asks_for_approval(workdir: Path) -> None:
    """``/plan <目标>``：只读探索 → 提交计划 → 回合边界问审批 → 批准后开始实施。"""
    harness = Harness.build(workdir)
    session, _ = _session_for(harness.manager, harness.models, harness.clock, with_permission=True)
    harness.session = session
    harness.respond(
        _submit_call("# 实施计划\n\n1. 读 mcp 模块\n2. 加客户端", call_id="call_submit"),
        faux_message("已按批准的计划完成第一步。"),
    )
    lines = ["/plan 加 MCP 支持", "1", "/quit"]
    repl, scripted, out = harness.build_repl(lines)

    await run_repl(repl)

    text = out.getvalue()
    assert "已进入规划模式（只读）：加 MCP 支持" in text
    assert "实施计划（第 1 版 · 加 MCP 支持）" in text
    assert "1. 读 mcp 模块" in text
    assert "以上计划是否批准？" in text
    assert "已批准第 1 版计划" in text
    mode = session.plan_mode
    assert mode is not None
    assert mode.state.active is False
    assert mode.state.approved is True
    engine = session.permission_engine
    assert engine is not None and engine.settings.mode == "full"
    # 审批之后的那一轮带着"开始实施"，并且系统提示词里是已批准计划。
    assert any("开始实施" in item for item in _user_texts(harness.manager))
    system = _system_text(session)
    assert "<approved_plan" in system
    assert "1. 读 mcp 模块" in system
    assert "只读" not in system
    del scripted


async def test_plan_revision_keeps_plan_mode_and_resubmits(workdir: Path) -> None:
    """选"继续修改"：模式不变，把修改意见作为新一轮输入发回模型。"""
    harness = Harness.build(workdir)
    session, _ = _session_for(harness.manager, harness.models, harness.clock, with_permission=True)
    harness.session = session
    harness.respond(
        _submit_call("# 第一版计划\n\n1. 读代码", call_id="call_submit"),
        faux_message("第一版计划已提交，等您审阅。"),
        _submit_call("# 第二版计划\n\n1. 读代码\n2. 加测试", call_id="call_submit2"),
        faux_message("第二版计划已提交，等您审阅。"),
    )
    lines = ["/plan 加 MCP 支持", "2", "补上测试步骤", "3", "/quit"]
    repl, _, out = harness.build_repl(lines)

    await run_repl(repl)

    text = out.getvalue()
    assert "第二版计划" in text
    users = _user_texts(harness.manager)
    assert any("计划需要修改：补上测试步骤" in item for item in users)
    mode = session.plan_mode
    assert mode is not None
    # 第二次审批选了退出：计划不执行，模式退出。
    assert mode.state.active is False
    assert mode.state.approved is False
    assert not any("开始实施" in item for item in users)


async def test_plan_exit_decision_leaves_without_executing(workdir: Path) -> None:
    harness = Harness.build(workdir)
    session, _ = _session_for(harness.manager, harness.models, harness.clock, with_permission=True)
    harness.session = session
    harness.respond(_submit_call("# 计划\n\n1. 读代码", call_id="call_submit"))
    repl, _, out = harness.build_repl(["/plan 加 MCP 支持", "3", "/quit"])

    await run_repl(repl)

    text = out.getvalue()
    assert "已退出规划模式" in text
    mode = session.plan_mode
    assert mode is not None
    assert mode.state.active is False
    assert mode.state.approved is False
    assert not any("开始实施" in item for item in _user_texts(harness.manager))


async def test_plan_approve_command_works_without_the_prompt(workdir: Path) -> None:
    """审批提示被跳过时，``/plan approve`` 仍是显式批准：不清空、不重问。"""
    harness = Harness.build(workdir)
    session, _ = _session_for(harness.manager, harness.models, harness.clock, with_permission=True)
    harness.session = session
    harness.respond(faux_message("开始实施。"))
    mode = session.plan_mode
    assert mode is not None
    await mode.enter("加 MCP 支持")
    await mode.submit("# 计划\n\n1. 读代码")
    harness.session = session
    repl, _, out = harness.build_repl(["/plan approve", "/quit"])

    await run_repl(repl)

    text = out.getvalue()
    assert "已批准第 1 版计划" in text
    assert "已批准第 1 版计划，只读限制恢复为 normal；开始实施。" in text
    assert mode.state.approved is True


async def test_slash_command_typed_at_the_approval_prompt_is_understood(
    workdir: Path,
) -> None:
    """审批提示读的是自由文本：在里面敲 ``/plan off`` 应当被当成退出，而非修改意见。"""
    harness = Harness.build(workdir)
    session, _ = _session_for(harness.manager, harness.models, harness.clock, with_permission=True)
    harness.session = session
    harness.respond(
        _submit_call("# 计划\n\n1. 读代码", call_id="call_submit"),
        faux_message("计划已提交。"),
    )
    repl, _, out = harness.build_repl(["/plan 加 MCP 支持", "/plan off", "/quit"])

    await run_repl(repl)

    assert "已退出规划模式" in out.getvalue()
    mode = session.plan_mode
    assert mode is not None
    assert mode.state.active is False
    assert not any("计划需要修改" in item for item in _user_texts(harness.manager))


async def test_plan_off_leaves_the_mode(workdir: Path) -> None:
    harness = Harness.build(workdir)
    session, _ = _session_for(harness.manager, harness.models, harness.clock, with_permission=True)
    harness.session = session
    repl, _, out = harness.build_repl(["/plan", "/plan off", "/quit"])

    await run_repl(repl)

    assert "已退出规划模式，只读限制恢复为 normal" in out.getvalue()
    mode = session.plan_mode
    assert mode is not None and mode.state.active is False


async def test_plan_mode_is_injected_into_every_turn(workdir: Path) -> None:
    """模式在多轮之间保持：每一轮请求的系统提示词都带规划指引，直到用户批准或退出。"""
    harness = Harness.build(workdir)
    session, _ = _session_for(harness.manager, harness.models, harness.clock, with_permission=True)
    harness.session = session
    seen: list[str] = []

    def capture(context: object, options: object, state: object, request_model: object) -> object:
        seen.append(get_current_system_text(context.messages))  # type: ignore[arg-type]
        return faux_message("继续规划")

    harness.faux.set_responses([capture, capture, capture])  # type: ignore[arg-type]
    repl, _, _ = harness.build_repl(["第一轮", "第二轮", "/quit"])
    mode = session.plan_mode
    assert mode is not None
    await mode.enter("加 MCP 支持")

    await run_repl(repl)

    assert len(seen) == 2
    for system_text in seen:
        assert "只读" in system_text
        assert "submit_plan" in system_text
    assert mode.state.active is True


async def test_submit_plan_tool_is_available_only_in_plan_mode(workdir: Path) -> None:
    """``submit_plan`` 是规划模式的协议工具：普通回合里它连声明都不该出现。"""
    harness = Harness.build(workdir)
    session, _ = _session_for(harness.manager, harness.models, harness.clock, with_permission=True)
    seen: list[list[str]] = []

    def capture(context: object, options: object, state: object, request_model: object) -> object:
        message = get_current_system_message(context.messages)  # type: ignore[attr-defined]
        declared = message.tools_added if message is not None else None
        seen.append([tool.name for tool in declared or []])
        return faux_message("好的")

    harness.faux.set_responses([capture, capture])  # type: ignore[arg-type]

    await session.prompt("普通回合")
    await session.enter_plan_mode("加 MCP 支持")
    await session.prompt("规划回合")

    assert "submit_plan" not in seen[0]
    assert "submit_plan" in seen[1]


async def test_plan_mode_blocks_writes_through_the_engine(workdir: Path) -> None:
    """规划模式下写工具在工具层被拒绝：不是靠提示词劝住模型。"""
    harness = Harness.build(workdir)
    session, _ = _session_for(
        harness.manager,
        harness.models,
        harness.clock,
        with_permission=True,
        extra_tools=[create_write_tool(str(workdir))],
    )
    harness.session = session
    harness.respond(
        faux_message(
            [faux_tool_call("write", {"path": "out.md", "content": "# x"}, id="call_write")],
            stop_reason="toolUse",
        ),
        faux_message("写不了，我继续读代码。"),
    )
    repl, _, out = harness.build_repl(["/plan 写一份报告", "/quit"])

    await run_repl(repl)

    assert "✗ write" in out.getvalue()
    assert not (workdir / "out.md").exists()
    joined = "\n".join(tool_result_texts(harness.manager))
    assert "plan 限制拒绝调用 write" in joined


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
