"""会话层的工具结果清理：请求前的替换、只清一次、与压缩的先后关系。

决策逻辑在 :mod:`...compaction.tool_results` 里已单独测过，这里只看接线：
- 清理发生在请求之前，且投影里看到的是替换文本；
- 工具调用与结果的配对靠 ``tool_call_id`` 与角色保留下来；
- 树上多出来的是 ``context_edit`` 条目，原始条目一个都不动；
- 同一批结果不会被重复清理，事件也只发一次；
- 顶部开关关掉时什么都不做。
"""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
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
)
from braid_ai.types import TextContent, ToolResultMessage, UserMessage
from braid_coding_agent.compaction import CompactionSettings, ToolResultCleanupSettings
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.modes.json_mode import session_event_to_wire
from braid_coding_agent.session import (
    AgentSession,
    CompactionEntry,
    ContextEditEntry,
    PromptBuilder,
    SessionManager,
    SessionMessageEntry,
    ToolResultCleanupEvent,
)

T0 = 1_760_000_000_000
#: 4000 字符 ≈ 1000 token（chars/4 口径）。
BIG = 4000


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def _build(
    session_dir: Path,
    *,
    window: int = 2_000,
    settings: CompactionSettings | None = None,
) -> AgentSession:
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
        context_window=window,
        max_tokens=4_096,
    )
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(model,))
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(faux)
    manager = SessionManager.create("/proj", str(session_dir), clock=clock)
    builder = PromptBuilder(
        cwd="/proj", tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    agent = Agent(stream_fn=models.stream, model=model, clock=clock, convert_to_llm=convert_to_llm)
    return AgentSession(
        agent=agent,
        session=manager,
        models=models,
        prompt_builder=builder,
        clock=clock,
        compaction_settings=settings
        or CompactionSettings(
            reserve_tokens=100,
            keep_recent_tokens=100,
            tool_results=ToolResultCleanupSettings(keep_recent=1, min_chars=1_000),
        ),
    )


def _append_tool_result(session: AgentSession, index: int, *, chars: int = BIG) -> str:
    return session.session.append_message(
        ToolResultMessage(
            tool_call_id=f"c{index}",
            tool_name="bash",
            timestamp=T0 + index,
            content=[TextContent(text=f"输出 {index}：" + "x" * chars)],
        )
    )


def _append_user(session: AgentSession, text: str) -> str:
    return session.session.append_message(
        UserMessage(content=[TextContent(text=text)], timestamp=T0)
    )


async def test_old_tool_results_are_replaced_before_the_request(workdir: Path) -> None:
    session = _build(workdir)
    _append_user(session, "跑一遍测试")
    first = _append_tool_result(session, 0)
    second = _append_tool_result(session, 1)

    messages = await session._canonical_request_messages()

    texts = [
        block.text
        for message in messages
        if isinstance(message, ToolResultMessage)
        for block in message.content
        if isinstance(block, TextContent)
    ]
    assert len(texts) == 2
    assert texts[0].startswith("[工具结果已清理：bash")
    assert "输出 0" in texts[0]
    assert texts[1].startswith("输出 1：")

    edits = [entry for entry in session.session.get_branch() if isinstance(entry, ContextEditEntry)]
    assert [edit.target_id for edit in edits] == [first]
    assert second not in [edit.target_id for edit in edits]


async def test_cleanup_keeps_the_original_entry_and_the_pairing(workdir: Path) -> None:
    session = _build(workdir)
    _append_user(session, "跑一遍测试")
    entry_id = _append_tool_result(session, 0)
    _append_tool_result(session, 1)

    messages = await session._canonical_request_messages()

    replaced = next(message for message in messages if isinstance(message, ToolResultMessage))
    # 配对靠 tool_call_id 与角色：替换只改内容，这两样必须原样保留。
    assert replaced.tool_call_id == "c0"
    assert replaced.role == "toolResult"
    # 原始条目一个都不动：会话文件仍能还原清理之前的完整记录。
    stored = next(entry for entry in session.session.get_branch() if entry.id == entry_id)
    assert isinstance(stored, SessionMessageEntry)
    assert isinstance(stored.message, ToolResultMessage)
    assert isinstance(stored.message.content[0], TextContent)
    assert stored.message.content[0].text.startswith("输出 0：")


async def test_cleanup_runs_before_threshold_compaction(workdir: Path) -> None:
    # 触发线 = 窗口 2000 - 预留 100 = 1900 token；两条 4000 字符的结果约 2000 token。
    # 清理之后回到 1000 token 出头，因此这一次请求不该产生压缩条目。
    session = _build(workdir)
    _append_user(session, "跑一遍测试")
    _append_tool_result(session, 0)
    _append_tool_result(session, 1)

    await session._canonical_request_messages()

    branch = session.session.get_branch()
    assert any(isinstance(entry, ContextEditEntry) for entry in branch)
    assert not any(isinstance(entry, CompactionEntry) for entry in branch)


async def test_a_second_request_does_not_clean_the_same_results_again(workdir: Path) -> None:
    session = _build(workdir)
    _append_user(session, "跑一遍测试")
    _append_tool_result(session, 0)
    _append_tool_result(session, 1)
    events: list[object] = []
    session.subscribe(events.append)

    await session._canonical_request_messages()
    await session._canonical_request_messages()

    edits = [entry for entry in session.session.get_branch() if isinstance(entry, ContextEditEntry)]
    assert len(edits) == 1
    assert [type(event) for event in events].count(ToolResultCleanupEvent) == 1


async def test_cleanup_event_reports_the_character_budget(workdir: Path) -> None:
    session = _build(workdir)
    _append_user(session, "跑一遍测试")
    _append_tool_result(session, 0)
    _append_tool_result(session, 1)
    events: list[object] = []
    session.subscribe(events.append)

    await session._canonical_request_messages()

    (event,) = [event for event in events if isinstance(event, ToolResultCleanupEvent)]
    assert event.cleared == 1
    assert event.chars_before > event.chars_after
    assert event.context_window == 2_000
    assert event.tokens > 0
    assert session_event_to_wire(event) == {
        "type": "tool_result_cleanup",
        "cleared": 1,
        "charsBefore": event.chars_before,
        "charsAfter": event.chars_after,
        "tokens": event.tokens,
        "contextWindow": 2_000,
    }


async def test_compaction_being_disabled_disables_cleanup(workdir: Path) -> None:
    session = _build(
        workdir,
        settings=CompactionSettings(
            enabled=False,
            reserve_tokens=100,
            keep_recent_tokens=100,
            tool_results=ToolResultCleanupSettings(keep_recent=1, min_chars=1_000),
        ),
    )
    _append_user(session, "跑一遍测试")
    _append_tool_result(session, 0)
    _append_tool_result(session, 1)

    messages = await session._canonical_request_messages()

    texts = [
        block.text
        for message in messages
        if isinstance(message, ToolResultMessage)
        for block in message.content
        if isinstance(block, TextContent)
    ]
    assert texts[0].startswith("输出 0：")
    assert not any(isinstance(entry, ContextEditEntry) for entry in session.session.get_branch())


async def test_small_and_failed_results_survive(workdir: Path) -> None:
    session = _build(workdir)
    _append_user(session, "跑一遍测试")
    _append_tool_result(session, 0, chars=10)
    session.session.append_message(
        ToolResultMessage(
            tool_call_id="c1",
            tool_name="bash",
            timestamp=T0 + 1,
            content=[TextContent(text="x" * BIG)],
            is_error=True,
        )
    )
    _append_tool_result(session, 2)

    messages = await session._canonical_request_messages()

    texts = [
        block.text
        for message in messages
        if isinstance(message, ToolResultMessage)
        for block in message.content
        if isinstance(block, TextContent)
    ]
    assert texts[0].startswith("输出 0：")
    assert texts[1] == "x" * BIG
    assert texts[2].startswith("输出 2：")


async def test_assistant_messages_are_not_cleanup_targets(workdir: Path) -> None:
    # 助手消息里的文本与工具调用属于对话本身，替换它等于改模型说过的话。
    session = _build(workdir)
    _append_user(session, "跑一遍测试")
    session.session.append_message(
        AssistantMessage(
            content=[TextContent(text="y" * BIG)],
            api="faux",
            provider="faux",
            model="faux-1",
            timestamp=T0,
        )
    )
    _append_tool_result(session, 0)
    _append_tool_result(session, 1)

    messages = await session._canonical_request_messages()

    assistants = [message for message in messages if isinstance(message, AssistantMessage)]
    assert assistants
    assert assistants[0].content == [TextContent(text="y" * BIG)]
