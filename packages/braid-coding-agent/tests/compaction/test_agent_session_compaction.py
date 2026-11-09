"""契约测试：AgentSession 的自动阈值压缩、溢出恢复与手动压缩。

会话级断言："构造多轮消息，阈值调低：断言切点、
保留条数、summary 内容请求"；"压缩后 build_context：旧消息消失，summary 在
首位，保留消息顺序不变"；"手动压缩：自定义 instructions 进入摘要 prompt"；
"取消：无 entry 写入"。

全部离线：Faux Provider + FakeClock + 临时目录里的真实会话文件。摘要请求与
主对话共用同一个 Provider（会话的 stream_fn 就是 Models.stream），脚本里要
为摘要多排一条响应。
"""

from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from braid_agent import Agent
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
)
from braid_ai.types import SimpleStreamOptions, StreamOptions, TranscriptContext
from braid_coding_agent.compaction import CompactionSettings, SummarizationError
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.json_mode import session_event_to_wire
from braid_coding_agent.session import (
    AgentSession,
    CompactionEndEvent,
    CompactionEntry,
    CompactionStartEvent,
    PromptBuilder,
    SessionManager,
)

T0 = 1_760_000_000_000
CHUNK = (4, 4)
#: 手动压缩测试的轮次体积：160 字符 ≈ 40 token。预算 100 时切点落在第一轮
#: 的 assistant 上，摘要输入恰好是第一轮的 user 消息。
BIG_PROMPT = "q" * 160


@dataclass(slots=True)
class Request:
    """一次真实发生的模型请求：发给谁、看到了什么。"""

    model: str
    roles: list[str]
    messages: list[object]


@dataclass(slots=True)
class Harness:
    """一个带压缩设置的会话，外加请求与事件观察记录。"""

    clock: FakeClock
    faux: FauxProvider
    models: Models
    manager: SessionManager
    session: AgentSession
    requests: list[Request] = field(default_factory=list[Request])
    events: list[object] = field(default_factory=list[object])

    @classmethod
    def build(
        cls,
        session_dir: Path,
        *,
        compaction_settings: CompactionSettings | None = None,
        context_window: int = 128_000,
        stream_max_tokens: int | None = None,
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        model = Model(
            id="faux-1",
            name="faux-1",
            api="faux",
            provider="faux",
            base_url="http://localhost:0",
            reasoning=False,
            input=["text"],
            cost=ModelCost(),
            context_window=context_window,
            max_tokens=4_096,
        )
        faux = FauxProvider(chunk_size=CHUNK, clock=clock, models=(model,))
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        manager = SessionManager.create("/proj", str(session_dir), clock=clock)
        builder = PromptBuilder(
            cwd="/proj", tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
        )
        agent = Agent(
            stream_fn=models.stream,
            model=model,
            clock=clock,
            convert_to_llm=convert_to_llm,
            stream_options=SimpleStreamOptions(max_tokens=stream_max_tokens),
        )
        session = AgentSession(
            agent=agent,
            session=manager,
            models=models,
            prompt_builder=builder,
            clock=clock,
            compaction_settings=compaction_settings,
        )
        harness = cls(clock=clock, faux=faux, models=models, manager=manager, session=session)
        session.subscribe(harness._record_event)
        return harness

    def _record_event(self, event: object) -> None:
        self.events.append(event)

    def respond(self, *responses: object) -> None:
        """按顺序排脚本响应（消息或工厂）。到达时记录触发它的请求上下文。"""

        def scripted(response: object) -> Callable[..., object]:
            def factory(
                context: TranscriptContext,
                options: StreamOptions | None,
                state: object,
                model: Model,
            ) -> object:
                del state
                self.requests.append(
                    Request(
                        model=model.id,
                        roles=roles(context.messages),
                        messages=list(context.messages),
                    )
                )
                return response

            return factory

        self.faux.set_responses([scripted(response) for response in responses])

    def compaction_events(self) -> list[object]:
        return [
            event
            for event in self.events
            if isinstance(event, (CompactionStartEvent, CompactionEndEvent))
        ]

    def compaction_entries(self) -> list[CompactionEntry]:
        return [entry for entry in self.manager.get_entries() if isinstance(entry, CompactionEntry)]

    async def prompt(self, text: str) -> None:
        async with asyncio.timeout(10):
            await self.session.prompt(text)


def roles(messages: Sequence[object]) -> list[str]:
    return [message.role for message in messages]  # type: ignore[attr-defined]


def text_of(message: object) -> str:
    from braid_ai.types import TextContent

    content = getattr(message, "content", "")
    if isinstance(content, str):
        return content
    return "".join(
        block.text
        for block in content  # type: ignore[attr-defined]
        if isinstance(block, TextContent)
    )


@pytest.fixture()
def workdir() -> object:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


# ------------------------------------------------------------------ 阈值压缩


async def test_threshold_compaction_runs_after_a_run(workdir: Path) -> None:
    settings = CompactionSettings(reserve_tokens=1_000, keep_recent_tokens=200)
    harness = Harness.build(workdir / "s", compaction_settings=settings, context_window=3_000)
    harness.respond(
        faux_message("回答一"), faux_message("回答二"), faux_message("## Goal\n继续任务")
    )

    await harness.prompt("x" * 4_000)  # 第一轮：切点落在自己头上，摘要输入为空 → 不压缩。
    assert harness.compaction_entries() == []
    await harness.prompt("y" * 4_000)  # 第二轮：usage 越过 window - reserve → 阈值压缩。

    entries = harness.compaction_entries()
    assert len(entries) == 1
    entry = entries[0]
    # 切点在第二轮 user 前：第一轮被摘要，第二轮起保留。
    assert entry.first_kept_entry_id == harness.manager.get_branch()[3].id
    assert entry.tokens_before > 0
    assert entry.usage is not None
    assert entry.details == {"readFiles": [], "modifiedFiles": []}

    # 三次请求：第一轮主对话、摘要（第二轮请求前的阈值检查触发）、第二轮主对话。
    # 摘要是独立请求：系统提示词 + 单条用户消息。
    assert [request.roles for request in harness.requests] == [
        ["system", "user"],
        ["system", "user"],
        ["system", "user", "user"],
    ]
    summary_body = harness.requests[1].messages[1].content[0].text
    assert "[User]: " + "x" * 4_000 in summary_body

    # 压缩后模型上下文：检查点系统消息 + 摘要 + 保留区间。
    assert roles(harness.session.agent.state.messages) == [
        "system",
        "compactionSummary",
        "user",
        "assistant",
    ]

    starts = [e for e in harness.compaction_events() if isinstance(e, CompactionStartEvent)]
    ends = [e for e in harness.compaction_events() if isinstance(e, CompactionEndEvent)]
    assert [e.reason for e in starts] == ["threshold"]
    assert [(e.reason, e.aborted, e.will_retry) for e in ends] == [("threshold", False, False)]
    assert ends[0].result is not None
    assert ends[0].result.estimated_tokens_after is not None


async def test_threshold_check_fires_before_an_oversized_request(workdir: Path) -> None:
    """请求前的检查在超长请求发出之前就压缩：8000 字符的第二问还没发出去，
    第一轮就已经被摘要掉了。aborted 的收尾不影响这个时序。"""
    settings = CompactionSettings(reserve_tokens=1_000, keep_recent_tokens=200)
    harness = Harness.build(workdir / "s", compaction_settings=settings, context_window=3_000)
    harness.respond(
        faux_message("回答零"),
        faux_message("## Goal\n摘要"),
        faux_message("被取消的回答", stop_reason="aborted"),
        faux_message("第二轮回答"),
    )

    await harness.prompt("你好")
    await harness.prompt("x" * 8_000)  # 请求前的阈值检查先压缩，再发出请求；以 aborted 收尾。
    assert len(harness.compaction_entries()) == 1

    await harness.prompt("第二问")  # 投影已变小：不再触发第二次压缩。

    assert len(harness.compaction_entries()) == 1
    # 请求顺序：第一轮 → 摘要 → 超长请求（aborted）→ 第二问。
    assert [request.roles for request in harness.requests] == [
        ["system", "user"],
        ["system", "user"],
        ["system", "user", "user"],
        ["system", "user", "user", "assistant", "user"],
    ]


# ------------------------------------------------------------------ 手动压缩


async def test_manual_compact_passes_custom_instructions_and_rebuilds(workdir: Path) -> None:
    # 预算 80：切点落在第二轮 user（turn 起点），摘要输入是完整的第一轮。
    harness = Harness.build(
        workdir / "s", compaction_settings=CompactionSettings(keep_recent_tokens=80)
    )
    harness.respond(
        faux_message("回" * 160),
        faux_message("回" * 160),
        faux_message("## Goal\n手动摘要"),
    )
    await harness.prompt(BIG_PROMPT)
    await harness.prompt(BIG_PROMPT)

    result = await harness.session.compact("重点讲压缩")

    assert result.summary.startswith("## Goal\n手动摘要")
    assert result.estimated_tokens_after is not None
    assert len(harness.compaction_entries()) == 1

    # 摘要请求带 <conversation> 与自定义侧重点。
    summary_call = harness.requests[2]
    assert summary_call.roles == ["system", "user"]
    body = summary_call.messages[1].content[0].text
    assert "<conversation>" in body
    assert "[User]: " + BIG_PROMPT in body
    assert "Additional focus: 重点讲压缩" in body

    # 压缩后 build_context：旧消息消失，摘要在首位，保留消息顺序不变。
    context = harness.manager.build_context()
    assert roles(context.messages) == ["system", "compactionSummary", "user", "assistant"]
    assert text_of(context.messages[-1]) == "回" * 160

    starts = [e for e in harness.compaction_events() if isinstance(e, CompactionStartEvent)]
    ends = [e for e in harness.compaction_events() if isinstance(e, CompactionEndEvent)]
    assert [e.reason for e in starts] == ["manual"]
    assert ends[0].error_message is None and ends[0].aborted is False


async def test_manual_compact_twice_reports_already_compacted(workdir: Path) -> None:
    harness = Harness.build(
        workdir / "s", compaction_settings=CompactionSettings(keep_recent_tokens=80)
    )
    harness.respond(
        faux_message("回" * 160),
        faux_message("回" * 160),
        faux_message("摘要一次"),
    )
    await harness.prompt(BIG_PROMPT)
    await harness.prompt(BIG_PROMPT)
    await harness.session.compact()

    with pytest.raises(SummarizationError, match="Already compacted"):
        await harness.session.compact()
    assert len(harness.compaction_entries()) == 1
    ends = [e for e in harness.compaction_events() if isinstance(e, CompactionEndEvent)]
    assert ends[-1].error_message is not None and "Already compacted" in ends[-1].error_message


# ------------------------------------------------------------------ 溢出恢复


async def test_builtin_overflow_recovery_compacts_and_retries(workdir: Path) -> None:
    settings = CompactionSettings(keep_recent_tokens=30)
    harness = Harness.build(workdir / "s", compaction_settings=settings)
    harness.respond(
        faux_message("回答一"),
        faux_message("回答二"),
        faux_message(
            "", stop_reason="error", error_message="prompt is too long: 90000 tokens > 8192 maximum"
        ),
        faux_message("## Goal\n溢出恢复摘要"),
        faux_message("恢复后的回答"),
    )
    await harness.prompt("x" * 400)
    await harness.prompt("y" * 400)
    await harness.prompt("第三问")

    # 显式溢出错误 → 省略失败尝试 → 压缩 → 续跑成功。
    assert text_of(harness.session.agent.state.messages[-1]) == "恢复后的回答"
    assert len(harness.compaction_entries()) == 1
    # 五次请求：三轮主对话 + 摘要 + 续跑。续跑请求里失败尝试已离开投影，
    # 摘要已折成 user 形态垫在最前。
    assert [request.roles for request in harness.requests] == [
        ["system", "user"],
        ["system", "user", "assistant", "user"],
        ["system", "user", "assistant", "user", "assistant", "user"],
        ["system", "user"],
        ["system", "user", "user", "assistant", "user"],
    ]
    starts = [e for e in harness.compaction_events() if isinstance(e, CompactionStartEvent)]
    ends = [e for e in harness.compaction_events() if isinstance(e, CompactionEndEvent)]
    assert [e.reason for e in starts] == ["overflow"]
    assert [(e.reason, e.will_retry, e.aborted) for e in ends] == [("overflow", True, False)]


async def test_explicit_output_budget_skips_truncation_recovery(workdir: Path) -> None:
    """调用方定了输出预算：``length`` 停是预算命中，不压缩也不续跑。

    没有这条判定，每次压到预算的回答都会触发一次"压缩 + 重试"，重试仍然停在
    同一个预算上，用户拿到的是一句 "Truncated response recovery failed"。
    """
    harness = Harness.build(
        workdir / "s",
        compaction_settings=CompactionSettings(keep_recent_tokens=30),
        stream_max_tokens=128,
    )
    harness.respond(faux_message("被预算截断的回答", stop_reason="length"))

    await harness.prompt("x" * 400)

    assert len(harness.requests) == 1
    assert harness.compaction_events() == []


# ------------------------------------------------------------------ 取消与互斥


async def test_cancelled_manual_compaction_writes_no_entry(workdir: Path) -> None:
    harness = Harness.build(
        workdir / "s", compaction_settings=CompactionSettings(keep_recent_tokens=80)
    )
    harness.respond(faux_message("回" * 160), faux_message("回" * 160))
    await harness.prompt(BIG_PROMPT)
    await harness.prompt(BIG_PROMPT)

    def cancel_then_abort(
        context: TranscriptContext, options: StreamOptions | None, state: object, model: object
    ) -> AssistantMessage:
        del context, state, model
        if options is not None and options.signal is not None:
            options.signal.cancel("测试取消")
        return faux_message("", stop_reason="aborted")

    harness.faux.set_responses([cancel_then_abort])

    with pytest.raises(SummarizationError, match="Compaction cancelled"):
        await harness.session.compact()

    assert harness.compaction_entries() == []
    ends = [e for e in harness.compaction_events() if isinstance(e, CompactionEndEvent)]
    assert [(e.aborted, e.error_message) for e in ends] == [(True, None)]
    # 会话未被压缩：上下文保持原样。
    assert roles(harness.manager.build_context().messages) == [
        "system",
        "user",
        "assistant",
        "user",
        "assistant",
    ]


async def test_prompt_is_rejected_while_compaction_is_running(workdir: Path) -> None:
    harness = Harness.build(
        workdir / "s", compaction_settings=CompactionSettings(keep_recent_tokens=80)
    )
    harness.respond(faux_message("回" * 160), faux_message("回" * 160))
    await harness.prompt(BIG_PROMPT)
    await harness.prompt(BIG_PROMPT)

    started = asyncio.Event()
    gate = asyncio.Event()

    async def blocking_summary(
        context: TranscriptContext, options: StreamOptions | None, state: object, model: object
    ) -> AssistantMessage:
        del context, state, model
        started.set()
        await gate.wait()
        return faux_message("## Goal\n慢摘要")

    harness.faux.set_responses([blocking_summary])
    compact_task = asyncio.create_task(harness.session.compact())
    await asyncio.wait_for(started.wait(), timeout=5)

    with pytest.raises(RuntimeError, match="compaction is in progress"):
        await harness.prompt("插不进来")

    gate.set()
    result = await asyncio.wait_for(compact_task, timeout=5)
    assert result.summary.startswith("## Goal")
    assert len(harness.compaction_entries()) == 1


# ------------------------------------------------------------------ JSON 协议


async def test_compaction_events_serialize_to_the_documented_shapes(workdir: Path) -> None:
    harness = Harness.build(
        workdir / "s", compaction_settings=CompactionSettings(keep_recent_tokens=80)
    )
    harness.respond(
        faux_message("回" * 160),
        faux_message("回" * 160),
        faux_message("## Goal\nwire 摘要"),
    )
    await harness.prompt(BIG_PROMPT)
    await harness.prompt(BIG_PROMPT)
    await harness.session.compact()

    compaction_wires = [
        session_event_to_wire(event)
        for event in harness.events
        if isinstance(event, (CompactionStartEvent, CompactionEndEvent))
    ]
    assert compaction_wires[0] == {"type": "compaction_start", "reason": "manual"}
    end = compaction_wires[1]
    assert end["type"] == "compaction_end"
    assert end["reason"] == "manual"
    assert end["aborted"] is False and end["willRetry"] is False
    assert end["result"]["summary"].startswith("## Goal")
    assert end["result"]["firstKeptEntryId"]
    assert end["result"]["tokensBefore"] > 0
    assert "estimatedTokensAfter" in end["result"]
    assert end["result"]["details"] == {"readFiles": [], "modifiedFiles": []}
