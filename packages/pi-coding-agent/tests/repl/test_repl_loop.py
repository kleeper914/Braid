"""S16 REPL 主循环：命令分发、会话切换、Ctrl+C、退出清理。

全部在进程内跑：``Repl`` 依赖的是 ``SessionFactory`` 与 ``ReplInput`` 两个契约，
所以可以用 faux provider + 脚本化输入把整条链路走完，不需要终端也不需要网络。
进程边界上还有一份 ``tests/cli/test_repl.py``（真正的 subprocess）。
"""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from pi_agent import Agent, AgentTool, AgentToolResult
from pi_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
    faux_tool_call,
)
from pi_ai.cancel import CancelToken
from pi_ai.types import AssistantMessage, JsonValue, TextContent
from pi_coding_agent.compaction.prepare import DEFAULT_COMPACTION_SETTINGS
from pi_coding_agent.messages import convert_to_llm
from pi_coding_agent.modes.repl import STATUS_TICK_SECONDS, Repl, ReplOptions
from pi_coding_agent.render import RenderStyle, StreamRenderer
from pi_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from pi_coding_agent.session.entries import ModelChangeEntry, SessionMessageEntry

T0 = 1_760_000_000_000
READ_SCHEMA: dict[str, JsonValue] = {
    "type": "object",
    "properties": {"path": {"type": "string"}},
    "required": ["path"],
    "additionalProperties": False,
}


@dataclass(slots=True)
class ScriptedInput:
    """``ReplInput`` 的测试实现：按顺序吐出预置行，吐完就是 EOF。"""

    lines: list[str]
    closed: bool = False
    prompts: list[str] = field(default_factory=list[str])

    async def read_line(self, prompt: str) -> str | None:
        self.prompts.append(prompt)
        await asyncio.sleep(0)  # 让出控制权：模拟"人在敲字"的空闲窗口
        return self.lines.pop(0) if self.lines else None

    def close(self) -> None:
        self.closed = True


def model(model_id: str) -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def read_tool(
    gate: asyncio.Event | None = None,
    started: asyncio.Event | None = None,
) -> AgentTool:
    """一个 ``read`` 假工具。

    给了 ``gate`` 就"一直跑着"直到测试放行或取消令牌被立起来。取消是**协作式**的
    （``CancelToken`` 只有 ``cancelled`` 属性，没有 awaitable），所以这里必须自己
    轮询——真实工具（``bash``）也是这么做的。一个不理取消的工具会让 abort 永远等下去。
    """

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: CancelToken | None, on_update: object
    ) -> AgentToolResult:
        del tool_call_id, on_update
        if started is not None:
            started.set()
        if gate is not None:
            while not gate.is_set():
                if signal is not None and signal.cancelled:
                    return AgentToolResult(
                        content=[TextContent(text="Operation aborted")], is_error=True
                    )
                await asyncio.sleep(0.002)
        return AgentToolResult(content=[TextContent(text=f"{args['path']}: 第一行")])

    return AgentTool(
        name="read",
        label="Read",
        description="读取一个文本文件",
        parameters=READ_SCHEMA,
        execute=execute,
    )


@dataclass(slots=True)
class Harness:
    """一个接在 Faux Provider 上的 REPL，输出收到 StringIO 里。"""

    clock: FakeClock
    faux: FauxProvider
    models: Models
    manager: SessionManager
    session: AgentSession
    builder: PromptBuilder
    tools: list[AgentTool]

    @classmethod
    def build(
        cls,
        workdir: Path,
        *,
        tools: Sequence[AgentTool] = (),
        persisted: bool = True,
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(
            chunk_size=(4, 4), clock=clock, models=(model("faux-1"), model("faux-2"))
        )
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        tool_list = list(tools)
        builder = PromptBuilder(
            cwd=str(workdir),
            tools=tool_list,
            tool_snippets={tool.name: tool.description for tool in tool_list},
            tool_guidelines={},
            clock=clock,
        )
        manager = (
            SessionManager.create(str(workdir), str(workdir / "sessions"), clock=clock)
            if persisted
            else SessionManager.in_memory(str(workdir), clock=clock)
        )
        harness = cls(
            clock=clock,
            faux=faux,
            models=models,
            manager=manager,
            session=cls._session_for(manager, models, builder, clock, tool_list),
            builder=builder,
            tools=tool_list,
        )
        return harness

    @staticmethod
    def _session_for(
        manager: SessionManager,
        models: Models,
        builder: PromptBuilder,
        clock: FakeClock,
        tools: Sequence[AgentTool],
    ) -> AgentSession:
        agent = Agent(
            stream_fn=models.stream,
            model=models.get_model("faux", "faux-1"),
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        agent.state.tools = list(tools)
        return AgentSession(
            agent=agent,
            session=manager,
            models=models,
            prompt_builder=builder,
            clock=clock,
            compaction_settings=DEFAULT_COMPACTION_SETTINGS,
        )

    def new_session(self, target: SessionManager) -> AgentSession:
        return self._session_for(target, self.models, self.builder, self.clock, self.tools)

    def respond_text(self, *texts: str) -> None:
        self.faux.set_responses([faux_message([TextContent(text=text)]) for text in texts])

    def respond_with_tool(self, path: str, then: str) -> None:
        self.faux.set_responses(
            [
                faux_message(
                    [faux_tool_call("read", {"path": path}, id="call_1")], stop_reason="toolUse"
                ),
                faux_message([TextContent(text=then)]),
            ]
        )

    def build_repl(
        self,
        lines: Sequence[str],
        *,
        width: int = 80,
        renderer: StreamRenderer | None = None,
    ) -> tuple[Repl, ScriptedInput, io.StringIO]:
        scripted = ScriptedInput(list(lines))
        out = io.StringIO()
        repl = Repl(
            session=self.session,
            build_session=self.new_session,
            models=self.models,
            input=scripted,
            output=out,
            renderer=renderer,
            options=ReplOptions(width=width, color=False, banner=True),
            clock=self.clock,
        )
        return repl, scripted, out

    def session_lines(self) -> list[dict[str, Any]]:
        path = self.manager.get_session_file()
        assert path is not None
        text = Path(path).read_text(encoding="utf-8")
        return [json.loads(line) for line in text.splitlines() if line.strip()]


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


# --------------------------------------------------------------------- 基本


async def test_one_turn_then_quit(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond_text("第一句回答。")
    repl, scripted, out = harness.build_repl(["你好", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "pi-py 0.1.0 · faux/faux-1" in output
    assert "第一句回答。" in output
    assert "再见" in output
    assert scripted.closed is True
    # 退出时释放会话：之后再 prompt 会报错（S12 的契约由 REPL 负责调用）。
    assert repl.session.is_disposed is True


async def test_eof_exits_without_command(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond_text("回答。")
    repl, _, _ = harness.build_repl(["你好"])
    assert await repl.run() == 0
    assert repl.session.is_disposed is True


async def test_initial_message_is_sent_before_reading_input(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond_text("启动时的回答。")
    repl, scripted, out = harness.build_repl([])
    assert await repl.run("启动问题") == 0
    assert "启动时的回答。" in out.getvalue()
    # 启动提示发完之后才进入输入循环：只读一次（立刻 EOF），没有多余的提问。
    assert len(scripted.prompts) == 1


# --------------------------------------------------------------------- 命令


async def test_help_lists_every_command_and_never_reaches_the_model(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.faux.set_responses([])  # 任何一次模型请求都会变成 "No more faux responses"
    repl, _, out = harness.build_repl(["/help", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    for name in ("/help", "/model", "/compact", "/resume", "/clear", "/quit"):
        assert name in output
    assert "No more faux responses" not in output


async def test_unknown_command_reports_and_continues(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond_text("还在。")
    repl, _, out = harness.build_repl(["/nope", "还在吗", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "未知命令：/nope" in output
    # 命令报错之后循环继续：下一句提问真的跑了。
    assert "还在。" in output


async def test_model_command_switches_and_records_the_choice(workdir: Path) -> None:
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/model faux/faux-2", "/quit"])

    assert await repl.run() == 0
    assert repl.session.model.id == "faux-2"
    assert "模型切换为 faux/faux-2" in out.getvalue()
    assert any(isinstance(entry, ModelChangeEntry) for entry in harness.manager.get_entries())


async def test_model_command_lists_catalog_and_reports_unknown(workdir: Path) -> None:
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/model", "/model nope", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "* faux/faux-1" in output
    assert "faux/faux-2" in output
    assert "未知模型：nope" in output


async def test_compact_on_a_small_session_reports_the_error(workdir: Path) -> None:
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/compact", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "手动压缩中" in output
    assert "Nothing to compact" in output
    # 失败信息只出现一次：命令侧与事件侧不能各打一遍。
    assert output.count("Nothing to compact") == 1


async def test_clear_starts_a_fresh_session(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond_text("旧会话的回答。")
    old_file = harness.manager.get_session_file()
    repl, _, out = harness.build_repl(["第一问", "/clear", "/quit"])

    assert await repl.run() == 0
    new_file = repl.session.session.get_session_file()
    assert new_file is not None
    assert new_file != old_file
    assert "旧会话的回答。" in out.getvalue()
    # 新会话只有系统基线：转录没有继承旧对话。
    assert [message.role for message in repl.session.agent.state.messages] == ["system"]


async def test_resume_switches_to_an_existing_file(workdir: Path) -> None:
    # 先造一个带历史的会话文件（另一个进程写出来的那种）。
    other = Harness.build(workdir)
    other.respond_text("被恢复会话里的一句历史。")
    await other.session.prompt("旧对话")
    target = other.manager.get_session_file()
    assert target is not None
    # 这份文件代表"另一个进程写完就退出了"：锁随进程消失，这里显式交接（S30）。
    other.manager.release_lock()

    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl([f"/resume {target}", "/quit"])

    assert await repl.run() == 0
    assert repl.session.session.get_session_file() == target
    texts = [
        block.text
        for message in repl.session.agent.state.messages
        if isinstance(message, AssistantMessage)
        for block in message.content
        if isinstance(block, TextContent)
    ]
    assert "被恢复会话里的一句历史。" in texts
    assert "会话：" in out.getvalue()


async def test_resume_reports_a_locked_session_file(workdir: Path) -> None:
    """另一个进程正占着这份会话时，``/resume`` 拒绝切换并说明原因（S30）。"""
    other = Harness.build(workdir)
    other.respond_text("旧对话的回答。")
    await other.session.prompt("旧对话")
    target = other.manager.get_session_file()
    assert target is not None
    assert other.manager.is_locked is True

    harness = Harness.build(workdir)
    original = harness.manager.get_session_file()
    repl, _, out = harness.build_repl([f"/resume {target}", "/quit"])

    assert await repl.run() == 0
    assert "同一个会话文件同一时刻只能有一个写入者" in out.getvalue()
    # 拒绝之后仍在原来的会话里，没有一半切过去的状态。
    assert repl.session.session.get_session_file() == original


async def test_resume_rejects_missing_file(workdir: Path) -> None:
    harness = Harness.build(workdir)
    original = harness.manager.get_session_file()
    repl, _, out = harness.build_repl(["/resume /nope/never.jsonl", "/quit"])

    assert await repl.run() == 0
    assert "会话文件不存在" in out.getvalue()
    assert repl.session.session.get_session_file() == original


# ------------------------------------------------------------------- Ctrl+C


async def test_interrupt_during_a_run_cancels_it_and_keeps_the_repl_alive(workdir: Path) -> None:
    """运行中 Ctrl+C = 取消这次 run；REPL 继续接受下一行输入。"""
    gate = asyncio.Event()
    started = asyncio.Event()
    harness = Harness.build(workdir, tools=[read_tool(gate=gate, started=started)])
    harness.respond_with_tool("notes.txt", "不该出现的回答")
    repl, _, out = harness.build_repl(["跑个慢工具", "/quit"])

    task = asyncio.create_task(repl.run())
    async with asyncio.timeout(10):
        await started.wait()
        repl.interrupt()
        assert await task == 0

    output = out.getvalue()
    assert "[错误] 已取消" in output
    assert "不该出现的回答" not in output
    assert "再见" in output  # /quit 那一行仍然被处理了：REPL 没有退出
    assert repl.interrupt_router.aborts == 1
    assert repl.interrupt_router.exits == 0


async def test_interrupt_while_idle_requests_exit(workdir: Path) -> None:
    harness = Harness.build(workdir)
    repl, _, _ = harness.build_repl([])

    # 空闲时按下 Ctrl+C：没有 run 可取消，退出请求被置位；run() 读到 EOF 后收尾。
    repl.interrupt()
    assert repl.interrupt_router.on_key("c-c") == "exit"
    assert await repl.run() == 0
    assert repl.session.is_disposed is True


# ------------------------------------------------------------------ 会话落盘


async def test_turn_is_persisted_and_rendered_text_matches_transcript(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond_text("落盘的这句话要在屏幕上出现。")
    repl, _, out = harness.build_repl(["记一下", "/quit"])

    assert await repl.run() == 0
    entries = harness.manager.get_entries()
    texts = [
        entry.message.content[0].text  # type: ignore[union-attr]
        for entry in entries
        if isinstance(entry, SessionMessageEntry) and isinstance(entry.message, AssistantMessage)
    ]
    assert "落盘的这句话要在屏幕上出现。" in texts
    assert out.getvalue().count("落盘的这句话要在屏幕上出现。") == 1


async def test_prompt_error_is_a_line_not_a_traceback(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.faux.set_responses([])  # 没有脚本响应 → error 消息
    repl, _, out = harness.build_repl(["第一次", "第二次", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "No more faux responses" in output
    assert "Traceback" not in output
    # 出错之后循环还在：第二问也被处理了。
    assert output.count("No more faux responses") >= 2


# ------------------------------------------------------------- S31 状态行节拍


async def test_status_ticker_animates_while_a_tool_runs(workdir: Path) -> None:
    """交互终端里工具跑着的时候，状态行的 spinner 要真的在动。

    渲染器自己不读时钟，节拍由 REPL 起任务推动。工具卡在 gate 上不动、屏幕上的
    帧号仍然在变，就证明那份接线存在——一条跑了半分钟的命令看起来才不会像卡死。
    """
    started = asyncio.Event()
    gate = asyncio.Event()
    harness = Harness.build(workdir, tools=[read_tool(gate=gate, started=started)], persisted=False)
    harness.respond_with_tool("notes.txt", "读完了。")
    out = io.StringIO()
    renderer = StreamRenderer(out, style=RenderStyle(width=80, color=False), live=True)
    repl, _, _ = harness.build_repl(["读一下", "/quit"], renderer=renderer)

    run = asyncio.create_task(repl.run())
    await asyncio.wait_for(started.wait(), timeout=5)
    await asyncio.sleep(STATUS_TICK_SECONDS * 4)
    gate.set()
    assert await asyncio.wait_for(run, timeout=5) == 0

    output = out.getvalue()
    assert output.count("个工具运行中：read notes.txt") >= 2
    # 帧号推进过：至少出现过第二个字形（第一帧固定是 ⠋）。
    assert any(frame in output for frame in ("⠙", "⠹", "⠸", "⠼"))
