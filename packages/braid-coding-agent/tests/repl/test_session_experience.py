"""会话体验两条命令的界面层：``/resume`` 的清单与 ``/rewind`` 的清单和确认。

进程内跑：REPL 只依赖 ``ReplInput`` 与 ``SessionFactory``，所以脚本化输入就能把
"列出清单 → 选序号 → 确认范围"整条交互走完。真正的文件恢复在
``tests/session/test_rewind.py`` 里用真 git 验证，这里只管界面把话说清楚了没有。
"""

from __future__ import annotations

import asyncio
import io
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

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
from braid_ai.types import AssistantMessage, TextContent, Usage, UserMessage
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.repl import Repl, ReplOptions
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000


@dataclass(slots=True)
class ScriptedInput:
    lines: list[str]
    prompts: list[str] = field(default_factory=list[str])

    async def read_line(self, prompt: str) -> str | None:
        self.prompts.append(prompt)
        await asyncio.sleep(0)
        return self.lines.pop(0) if self.lines else None

    def close(self) -> None:
        pass


def model(model_id: str = "faux-1") -> Model:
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


def exchange(manager: SessionManager, question: str, answer: str) -> None:
    manager.append_message(UserMessage(timestamp=1, content=question))
    manager.append_message(
        AssistantMessage(
            timestamp=2,
            content=[TextContent(text=answer)],
            api="faux",
            provider="faux",
            model="faux-1",
            usage=Usage(input=1, output=1, total_tokens=2),
            stop_reason="stop",
        )
    )


@dataclass(slots=True)
class Harness:
    workdir: Path
    clock: FakeClock
    faux: FauxProvider
    models: Models
    manager: SessionManager
    session: AgentSession
    builder: PromptBuilder

    @classmethod
    def build(cls, workdir: Path) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(model(),))
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        builder = PromptBuilder(
            cwd=str(workdir), tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
        )
        manager = SessionManager.create(str(workdir), str(workdir / "sessions"), clock=clock)
        return cls(
            workdir=workdir,
            clock=clock,
            faux=faux,
            models=models,
            manager=manager,
            session=cls._session_for(manager, models, builder, clock),
            builder=builder,
        )

    @staticmethod
    def _session_for(
        manager: SessionManager, models: Models, builder: PromptBuilder, clock: FakeClock
    ) -> AgentSession:
        agent = Agent(
            stream_fn=models.stream,
            model=models.get_model("faux", "faux-1"),
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        return AgentSession(
            agent=agent, session=manager, models=models, prompt_builder=builder, clock=clock
        )

    def new_session(self, target: SessionManager) -> AgentSession:
        return self._session_for(target, self.models, self.builder, self.clock)

    def respond(self, *texts: str) -> None:
        self.faux.set_responses([faux_message([TextContent(text=text)]) for text in texts])

    def build_repl(self, lines: Sequence[str]) -> tuple[Repl, ScriptedInput, io.StringIO]:
        scripted = ScriptedInput(list(lines))
        out = io.StringIO()
        repl = Repl(
            session=self.session,
            build_session=self.new_session,
            models=self.models,
            input=scripted,
            output=out,
            renderer=None,
            options=ReplOptions(width=80, color=False, banner=False),
            clock=self.clock,
        )
        return repl, scripted, out


def write_other_session(workdir: Path, offset: int, question: str) -> str:
    """在同一个会话目录里造一份别的会话，返回它的路径。"""
    clock = FakeClock(now=T0 + offset, monotonic=0)
    manager = SessionManager.create(str(workdir), str(workdir / "sessions"), clock=clock)
    exchange(manager, question, "旧回答")
    path = manager.get_session_file()
    assert path is not None
    manager.release_lock()
    return path


@pytest.fixture()
def workdir(tmp_path: Path) -> Path:
    return tmp_path


async def test_resume_without_argument_lists_sessions(workdir: Path) -> None:
    write_other_session(workdir, 1000, "早一点的会话")
    write_other_session(workdir, 2000, "近一点的会话")
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/resume", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "可续接的会话" in output
    assert "近一点的会话" in output
    assert "早一点的会话" in output
    assert "用 /resume <序号>" in output
    # 最近活动的排在前面：序号 1 就是后建的那份。
    assert output.index("近一点的会话") < output.index("早一点的会话")


async def test_resume_by_index_switches_session(workdir: Path) -> None:
    target = write_other_session(workdir, 1000, "要切过去的会话")
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/resume", "/resume 1", "/quit"])

    assert await repl.run() == 0
    assert "要切过去的会话" in out.getvalue()
    current = repl.session.session.get_session_file()
    assert current is not None
    assert Path(current).resolve() == Path(target).resolve()


async def test_resuming_prints_the_conversation_it_restored(workdir: Path) -> None:
    """切过去之后要把那份会话的问答重新画出来，否则屏幕上只剩一句"已切换"。"""
    write_other_session(workdir, 1000, "要切过去的会话")
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/resume", "/resume 1", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "会话记录" in output
    assert "braid> 要切过去的会话" in output
    assert "旧回答" in output


async def test_a_restored_startup_session_prints_its_history(workdir: Path) -> None:
    """``--session`` / ``-c`` 启动时同样要看见历史，而不只是"模型与工作目录"。"""
    target = write_other_session(workdir, 1000, "上一次的问题")
    harness = Harness.build(workdir)
    harness.session = harness.new_session(SessionManager.open(target))
    repl, _, out = harness.build_repl(["/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "braid> 上一次的问题" in output
    assert "旧回答" in output


async def test_a_fresh_session_prints_no_history_header(workdir: Path) -> None:
    """新会话没有历史，标题不能凭空出现。"""
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/quit"])

    assert await repl.run() == 0
    assert "会话记录" not in out.getvalue()


async def test_resume_by_index_without_a_listing_is_rejected(workdir: Path) -> None:
    write_other_session(workdir, 1000, "别的会话")
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/resume 1", "/quit"])

    assert await repl.run() == 0
    assert "先用 /resume 列出会话" in out.getvalue()


async def test_resume_index_out_of_range_is_rejected(workdir: Path) -> None:
    write_other_session(workdir, 1000, "别的会话")
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/resume", "/resume 9", "/quit"])

    assert await repl.run() == 0
    assert "序号要在 1 到 1 之间" in out.getvalue()


async def test_resume_of_the_current_session_is_a_no_op(workdir: Path) -> None:
    harness = Harness.build(workdir)
    exchange(harness.manager, "当前会话的问题", "当前会话的回答")
    repl, _, out = harness.build_repl(["/resume", "/resume 1", "/quit"])

    assert await repl.run() == 0
    assert "已经是当前会话" in out.getvalue()


async def test_rewind_lists_positions(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond("第一轮回答。", "第二轮回答。")
    repl, _, out = harness.build_repl(["第一问", "第二问", "/rewind", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "可回退的位置" in output
    assert "第一问" in output
    assert "第二问" in output
    assert "无文件快照" in output


async def test_rewind_asks_for_the_scope_and_rewinds_the_conversation(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond("第一轮回答。", "第二轮回答。")
    repl, _, out = harness.build_repl(["第一问", "第二问", "/rewind 1", "1", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "回退方式：[1] 只回退对话" in output
    assert "已回退到第 1 轮提问之前" in output
    # 第二轮的两条消息不在了，摘要留在树上。
    assert [message.role for message in repl.session.agent.state.messages] == [
        "system",
        "branchSummary",
    ]


async def test_rewind_with_explicit_scope_does_not_ask(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond("第一轮回答。", "第二轮回答。")
    repl, _, out = harness.build_repl(["第一问", "第二问", "/rewind 2 --conversation", "/quit"])

    assert await repl.run() == 0
    output = out.getvalue()
    assert "已回退到第 2 轮提问之前" in output
    assert "回退方式" not in output


async def test_rewind_cancelled_by_the_user_changes_nothing(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond("第一轮回答。", "第二轮回答。")
    repl, _, out = harness.build_repl(["第一问", "第二问", "/rewind 1", "q", "/quit"])

    assert await repl.run() == 0
    assert "已取消，什么都没改" in out.getvalue()
    assert len(repl.session.agent.state.messages) == 5


async def test_rewind_rejects_a_bad_index_or_flag(workdir: Path) -> None:
    harness = Harness.build(workdir)
    harness.respond("第一轮回答。")
    repl, _, out = harness.build_repl(
        ["第一问", "/rewind 5", "/rewind abc", "/rewind 1 --nope", "/quit"]
    )

    assert await repl.run() == 0
    output = out.getvalue()
    assert "序号要在 1 到 1 之间" in output
    assert "回退位置要给序号" in output
    assert "不认识的参数" in output


async def test_rewind_without_turns_explains_why(workdir: Path) -> None:
    harness = Harness.build(workdir)
    repl, _, out = harness.build_repl(["/rewind", "/quit"])

    assert await repl.run() == 0
    assert "还没有可回退的用户提问" in out.getvalue()
