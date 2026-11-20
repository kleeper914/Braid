"""Span 树：一次包含工具调用的运行要产生完整的父子结构。

覆盖 roadmap S46 验收场景 1。这里直接喂会话事件给收集器，验证事件如何变成 span；
与真实 AgentSession 的接线在 test_observability.py 里验证。
"""

from __future__ import annotations

from braid_agent.tools import AgentToolResult
from braid_agent.types import (
    AgentEndEvent,
    AgentStartEvent,
    MessageEndEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from braid_ai.types import AssistantMessage, TextContent, ToolCall
from braid_coding_agent.observability.spans import SpanTreeBuilder


def test_tool_call_run_builds_run_turn_model_and_tool_spans() -> None:
    builder = SpanTreeBuilder(session_id="s-1", run_id="r-1")
    builder.on_event(AgentStartEvent())
    builder.on_event(TurnStartEvent())
    builder.on_event(
        ToolExecutionStartEvent(tool_call_id="call_1", tool_name="read", args={"path": "notes.txt"})
    )
    builder.on_event(
        ToolExecutionEndEvent(
            tool_call_id="call_1",
            tool_name="read",
            result=AgentToolResult(content=[TextContent(text="ok")]),
            is_error=False,
            duration_ms=12,
        )
    )
    builder.on_event(
        MessageEndEvent(
            message=AssistantMessage(
                timestamp=0,
                content=[ToolCall(id="call_1", name="read", arguments={"path": "notes.txt"})],
                stop_reason="toolUse",
                api="faux",
                provider="faux",
                model="faux-1",
            )
        )
    )
    builder.on_event(
        TurnEndEvent(
            message=AssistantMessage(
                timestamp=0, stop_reason="stop", api="faux", provider="faux", model="faux-1"
            )
        )
    )
    builder.on_event(AgentEndEvent(messages=[]))

    tree = builder.finish()
    assert tree.trace_id and tree.trace_id == tree.root.trace_id
    assert tree.root.kind == "run"
    assert tree.root.duration_ms is not None
    kinds = [span.kind for span in tree.spans]
    assert "turn" in kinds and "tool" in kinds and "model" in kinds
    tool = next(span for span in tree.spans if span.kind == "tool")
    assert tool.tool_call_id == "call_1"
    assert tool.duration_ms == 12
    assert tool.parent_span_id == tree.root.span_id or any(
        span.span_id == tool.parent_span_id and span.kind == "turn" for span in tree.spans
    )


def test_every_span_has_a_parent_that_exists_or_is_root() -> None:
    builder = SpanTreeBuilder(session_id="s-2", run_id="r-2")
    builder.on_event(AgentStartEvent())
    builder.on_event(TurnStartEvent())
    builder.on_event(AgentEndEvent(messages=[]))
    tree = builder.finish()
    ids = {span.span_id for span in tree.spans}
    for span in tree.spans:
        if span.parent_span_id is not None:
            assert span.parent_span_id in ids
