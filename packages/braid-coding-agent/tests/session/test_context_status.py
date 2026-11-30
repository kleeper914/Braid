"""会话状态：累计用量、上下文估算、压缩阈值、提示事件与 wire 形状。

全部离线：Faux Provider + FakeClock + 真实会话树。``context_status()`` 的数据源
分散在模型目录、会话投影、压缩设置、工具表与待注入队列五处，这一层用最小的
会话对象把它们同时固定住；进程级行为由 ``tests/cli/test_session_status.py`` 覆盖。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from braid_agent import Agent, AgentTool, AgentToolResult
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Model,
    ModelCost,
    Models,
    TextContent,
    ToolResultMessage,
    Usage,
    UserMessage,
    faux_message,
)
from braid_ai.types import Cost
from braid_coding_agent.compaction import CompactionSettings
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.json_mode import session_event_to_wire
from braid_coding_agent.session import (
    AgentSession,
    AgentSettledEvent,
    CompactionEntry,
    ContextWarningEvent,
    PromptBuilder,
    SessionManager,
    SessionMessageEntry,
    SessionTotals,
    UsageEntry,
    iso_from_ms,
    status_wire_parts,
)
from braid_coding_agent.session.status import CONTEXT_WARNING_RATIO, usage_wire

T0 = 1_760_000_000_000
WINDOW = 128_000
RESERVE = 16_384
THRESHOLD = WINDOW - RESERVE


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


def _tool(name: str = "read") -> AgentTool:
    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        del tool_call_id, args, signal, on_update
        return AgentToolResult(content=[TextContent(text="ok")])

    return AgentTool(
        name=name,
        label=name,
        description=f"执行 {name}",
        parameters={"type": "object", "properties": {}},
        execute=execute,
    )


@dataclass(slots=True)
class Harness:
    clock: FakeClock
    faux: FauxProvider
    manager: SessionManager
    session: AgentSession

    @classmethod
    def build(
        cls,
        *,
        compaction: CompactionSettings | None = None,
        tools: Sequence[AgentTool] = (),
        in_memory: bool = True,
        session_dir: Path | None = None,
        manager: SessionManager | None = None,
    ) -> Harness:
        clock = FakeClock(now=T0, monotonic=0)
        selected_model = _model()
        faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(selected_model,))
        registry = Models(auth=EnvAuthResolver({}))
        registry.set_provider(faux)
        if manager is None:
            manager = (
                SessionManager.in_memory("/proj", clock=clock)
                if in_memory
                else SessionManager.create("/proj", str(session_dir), clock=clock)
            )
        builder = PromptBuilder(
            cwd="/proj", tools=list(tools), tool_snippets={}, tool_guidelines={}, clock=clock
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
            compaction_settings=compaction,
        )
        return cls(clock=clock, faux=faux, manager=manager, session=session)

    def respond(self, *replies: AssistantMessage) -> None:
        self.faux.set_responses(list(replies))


def _assistant(*, usage: Usage, text: str = "回答") -> AssistantMessage:
    return AssistantMessage(
        timestamp=T0,
        content=[TextContent(text=text)],
        api="faux",
        provider="faux",
        model="faux-1",
        stop_reason="stop",
        usage=usage,
    )


def _assistants(manager: SessionManager) -> list[AssistantMessage]:
    return [
        entry.message
        for entry in manager.get_entries()
        if isinstance(entry, SessionMessageEntry) and isinstance(entry.message, AssistantMessage)
    ]


# ------------------------------------------------------------------ 累计用量


def test_totals_count_every_billed_entry_but_not_tool_results() -> None:
    """四类计费条目都进总量，工具结果里的内联 usage 属于工具内部调用。"""
    stamp = iso_from_ms(T0)
    entries = [
        SessionMessageEntry(
            id="e1",
            parent_id=None,
            timestamp=stamp,
            message=_assistant(
                usage=Usage(input=100, output=20, total_tokens=120, cost=Cost(total=0.5))
            ),
        ),
        UsageEntry(
            id="e2",
            parent_id="e1",
            timestamp=stamp,
            kind="cache_warm",
            provider="faux",
            model="faux-1",
            usage=Usage(input=30, total_tokens=30, cost=Cost(total=0.25)),
        ),
        CompactionEntry(
            id="e3",
            parent_id="e2",
            timestamp=stamp,
            summary="摘要",
            first_kept_entry_id="e3",
            tokens_before=500,
            usage=Usage(input=10, output=5, total_tokens=15, cost=Cost(total=0.1)),
        ),
        SessionMessageEntry(
            id="e4",
            parent_id="e3",
            timestamp=stamp,
            message=ToolResultMessage(
                tool_call_id="c1",
                tool_name="read",
                timestamp=T0,
                content=[TextContent(text="结果")],
                usage=Usage(input=999, total_tokens=999),
            ),
        ),
    ]
    totals = SessionTotals.from_entries(entries)
    assert totals.input == 140
    assert totals.output == 25
    assert totals.total_tokens == 165
    assert totals.cost_total == pytest.approx(0.85)


def test_totals_fall_back_to_components_when_total_tokens_is_zero() -> None:
    totals = SessionTotals.from_entries(
        [
            SessionMessageEntry(
                id="e1",
                parent_id=None,
                timestamp=iso_from_ms(T0),
                message=_assistant(usage=Usage(input=7, output=3, cache_read=2, cache_write=1)),
            )
        ]
    )
    assert totals.total_tokens == 13


def test_cache_hit_rate_counts_only_the_input_side() -> None:
    """命中率的分母是输入侧三类 token：输出再多也不该让缓存看起来更差。"""
    totals = SessionTotals.from_entries(
        [
            SessionMessageEntry(
                id="e1",
                parent_id=None,
                timestamp=iso_from_ms(T0),
                message=_assistant(
                    usage=Usage(input=30, output=1000, cache_read=60, cache_write=10)
                ),
            )
        ]
    )

    assert totals.cache_hit_rate == pytest.approx(0.6)
    assert usage_wire(totals)["cacheHitRate"] == 0.6


def test_cache_hit_rate_is_zero_without_any_input_tokens() -> None:
    assert SessionTotals().cache_hit_rate == 0.0
    assert usage_wire(SessionTotals())["cacheHitRate"] == 0.0


def test_cache_hit_rate_counts_cache_writes_as_input() -> None:
    """写入缓存的那部分也是"这次按输入价付过的 token"，第一轮写入时命中率就是 0。"""
    totals = SessionTotals(cache_write=100)
    assert totals.cache_hit_rate == 0.0

    mixed = SessionTotals(input=50, cache_read=50)
    assert mixed.cache_hit_rate == pytest.approx(0.5)


# ------------------------------------------------------------------ 状态快照


async def test_two_prompts_accumulate_usage_and_estimate_context() -> None:
    harness = Harness.build(compaction=CompactionSettings())
    harness.respond(faux_message("答一"), faux_message("答二"))
    await harness.session.prompt("问一")
    await harness.session.prompt("问二")

    status = harness.session.context_status()
    assistants = _assistants(harness.manager)
    assert len(assistants) == 2
    assert status.model == "faux/faux-1"
    assert status.totals.input == sum(item.usage.input for item in assistants)
    assert status.totals.output == sum(item.usage.output for item in assistants)
    assert status.totals.total_tokens == sum(item.usage.total_tokens for item in assistants)
    assert status.tokens == status.usage_tokens + status.trailing_tokens
    assert status.usage_tokens > 0
    assert status.percent == pytest.approx(status.tokens / WINDOW * 100)
    assert status.context_window == WINDOW
    assert status.auto_compaction_enabled is True
    assert status.reserve_tokens == RESERVE
    assert status.threshold == THRESHOLD
    assert status.remaining_tokens == THRESHOLD - status.tokens
    assert status.near_limit is False
    assert status.tool_names == ()
    assert status.queue_length == 0


async def test_context_breakdown_uses_the_same_total_as_context_status() -> None:
    harness = Harness.build(compaction=CompactionSettings())
    harness.respond(faux_message("答一"))
    await harness.session.prompt("问一")

    status = harness.session.context_status()
    breakdown = harness.session.context_breakdown()

    assert breakdown.total_tokens == status.tokens
    assert breakdown.part("system") is not None
    assert breakdown.part("conversation") is not None
    assert sum(part.tokens for part in breakdown.parts) + breakdown.residual_tokens == (
        breakdown.total_tokens
    )


async def test_60k_context_reports_the_threshold_and_the_remaining_space() -> None:
    """验收 2：构造 60k token 上下文，读出触发线与剩余空间。"""
    harness = Harness.build(compaction=CompactionSettings())
    harness.manager.append_message(UserMessage(timestamp=T0, content="上下文 " * 1000))
    harness.manager.append_message(
        _assistant(usage=Usage(input=60_000, output=0, total_tokens=60_000))
    )

    status = harness.session.context_status()
    assert status.tokens == 60_000
    assert status.usage_tokens == 60_000
    assert status.trailing_tokens == 0
    assert status.threshold == THRESHOLD
    assert status.remaining_tokens == THRESHOLD - 60_000
    assert status.percent == pytest.approx(60_000 / WINDOW * 100)
    assert status.near_limit is False


def test_disabled_compaction_has_no_threshold_or_remaining_space() -> None:
    harness = Harness.build()
    status = harness.session.context_status()
    assert status.auto_compaction_enabled is False
    assert status.reserve_tokens is None
    assert status.threshold is None
    assert status.remaining_tokens is None
    assert status.near_limit is False


def test_status_exposes_the_executable_tool_names() -> None:
    harness = Harness.build(compaction=CompactionSettings(), tools=[_tool("read"), _tool("write")])
    status = harness.session.context_status()
    assert status.tool_names == ("read", "write")
    assert status.tool_count == 2


def test_near_limit_is_the_share_of_the_threshold_not_the_window() -> None:
    """剩余空间占触发线不足 20% 时告警；等于 20% 的边界也要算进去。"""
    harness = Harness.build(compaction=CompactionSettings())
    remaining = int(THRESHOLD * CONTEXT_WARNING_RATIO)
    harness.manager.append_message(
        _assistant(usage=Usage(input=THRESHOLD - remaining, total_tokens=THRESHOLD - remaining))
    )
    assert harness.session.context_status().near_limit is True

    harness.manager.append_message(
        _assistant(
            usage=Usage(input=THRESHOLD - remaining - 1, total_tokens=THRESHOLD - remaining - 1)
        )
    )
    assert harness.session.context_status().near_limit is False


async def test_restored_history_stays_in_the_totals(workdir: Path) -> None:
    """累计用量来自会话树，恢复出来的历史不会凭空消失。"""
    first = Harness.build(
        compaction=CompactionSettings(), in_memory=False, session_dir=workdir / "sessions"
    )
    first.respond(faux_message("第一轮的答"))
    await first.session.prompt("第一轮")
    before = first.session.context_status().totals
    path = first.manager.get_session_file()
    assert path is not None
    # 交接：同一个会话文件同一时刻只能有一个写入者。
    first.manager.release_lock()

    restored = Harness.build(compaction=CompactionSettings(), manager=SessionManager.open(path))
    after = restored.session.context_status().totals
    assert after.input == before.input
    assert after.output == before.output


# ------------------------------------------------------------------ 事件与 wire


async def test_agent_settled_carries_the_cumulative_usage() -> None:
    harness = Harness.build()
    harness.respond(faux_message("答一"), faux_message("答二"))
    events: list[object] = []
    harness.session.subscribe(events.append)
    await harness.session.prompt("问一")
    await harness.session.prompt("问二")

    seen = [event for event in events if isinstance(event, AgentSettledEvent)]
    assert len(seen) == 2
    assistants = _assistants(harness.manager)
    assert seen[0].usage is not None
    assert seen[1].usage is not None
    assert seen[0].usage.input < seen[1].usage.input
    assert seen[1].usage.input == sum(item.usage.input for item in assistants)
    assert usage_wire(seen[1].usage)["totalTokens"] == sum(
        item.usage.total_tokens for item in assistants
    )


async def test_context_warning_fires_once_until_the_state_resets() -> None:
    """边沿触发：连续两次接近只发一条；剩余空间恢复后还能再发一条。"""
    harness = Harness.build(compaction=CompactionSettings())
    events: list[object] = []
    harness.session.subscribe(events.append)
    near = replace(
        harness.session.context_status(),
        tokens=THRESHOLD - 1000,
        remaining_tokens=1000,
        near_limit=True,
    )
    await harness.session._dispatch_context_warning(near)
    await harness.session._dispatch_context_warning(near)
    seen = [event for event in events if isinstance(event, ContextWarningEvent)]
    assert len(seen) == 1
    assert seen[0].threshold == THRESHOLD
    assert seen[0].remaining_tokens == 1000
    assert seen[0].remaining_percent == pytest.approx(1000 / THRESHOLD * 100)

    recovered = replace(near, tokens=1000, remaining_tokens=THRESHOLD - 1000, near_limit=False)
    await harness.session._dispatch_context_warning(recovered)
    await harness.session._dispatch_context_warning(near)
    seen = [event for event in events if isinstance(event, ContextWarningEvent)]
    assert len(seen) == 2


def test_status_wire_parts_have_stable_types() -> None:
    """验收 3 的库层部分：四个字段的键与值类型固定，客户端可写死解析器。"""
    harness = Harness.build(compaction=CompactionSettings(), tools=[_tool("read")])
    parts = status_wire_parts(harness.session.context_status())
    assert set(parts) == {"usage", "context", "cost", "tools"}

    usage = parts["usage"]
    assert isinstance(usage, dict)
    assert set(usage) == {
        "input",
        "output",
        "cacheRead",
        "cacheWrite",
        "cacheHitRate",
        "totalTokens",
    }
    assert all(
        isinstance(usage[key], int)
        for key in ("input", "output", "cacheRead", "cacheWrite", "totalTokens")
    )
    # 派生值：0–1 的比例，客户端不必自己按公式算一遍。
    assert isinstance(usage["cacheHitRate"], float)

    context = parts["context"]
    assert isinstance(context, dict)
    assert set(context) == {
        "model",
        "contextWindow",
        "usageTokens",
        "trailingTokens",
        "tokens",
        "percent",
        "autoCompactionEnabled",
        "reserveTokens",
        "threshold",
        "remainingTokens",
        "nearLimit",
    }
    assert isinstance(context["model"], str)
    assert isinstance(context["contextWindow"], int)
    assert isinstance(context["percent"], float)
    assert isinstance(context["autoCompactionEnabled"], bool)
    assert isinstance(context["nearLimit"], bool)
    assert isinstance(context["threshold"], int)

    cost = parts["cost"]
    assert isinstance(cost, dict)
    assert set(cost) == {"input", "output", "cacheRead", "cacheWrite", "total"}
    assert all(isinstance(value, float) for value in cost.values())

    tools = parts["tools"]
    assert isinstance(tools, dict)
    assert set(tools) == {"count", "names", "queueLength"}
    assert tools == {"count": 1, "names": ["read"], "queueLength": 0}


def test_status_wire_parts_use_none_for_a_disabled_threshold() -> None:
    parts = status_wire_parts(Harness.build().session.context_status())
    context = parts["context"]
    assert isinstance(context, dict)
    assert context["reserveTokens"] is None
    assert context["threshold"] is None
    assert context["remainingTokens"] is None


def test_agent_settled_wire_carries_the_usage_snapshot() -> None:
    wire = session_event_to_wire(
        AgentSettledEvent(
            aborted=False, usage=SessionTotals(input=120, output=30, total_tokens=150)
        )
    )
    assert wire == {
        "type": "agent_settled",
        "aborted": False,
        "usage": {
            "input": 120,
            "output": 30,
            "cacheRead": 0,
            "cacheWrite": 0,
            "cacheHitRate": 0.0,
            "totalTokens": 150,
        },
    }


def test_context_warning_wire_shape() -> None:
    wire = session_event_to_wire(
        ContextWarningEvent(
            context_window=128000,
            tokens=100000,
            threshold=111616,
            remaining_tokens=11616,
            remaining_percent=10.406,
        )
    )
    assert wire == {
        "type": "context_warning",
        "contextWindow": 128000,
        "tokens": 100000,
        "threshold": 111616,
        "remainingTokens": 11616,
        "remainingPercent": 10.41,
    }
