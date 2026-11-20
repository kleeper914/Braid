"""Span 树：把会话事件流折成一棵可导出的树。

四个 kind 对应四种代价：

- ``run``：一次用户输入到 ``agent_settled`` 的整段；
- ``turn``：一次模型请求加它引发的工具批次；
- ``model``：一次模型请求，带 usage、模型名与耗时；
- ``tool``：一次工具执行，带 tool_call_id、耗时与成败。

事件顺序沿用 ``braid_agent.types`` 的契约；收集器是只读订阅者，不改内核状态。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal

from braid_ai.types import AssistantMessage, JsonValue, Usage

type SpanKind = Literal["run", "turn", "model", "tool"]
type SpanStatus = Literal["ok", "error", "unset"]


def new_id() -> str:
    return uuid.uuid4().hex[:16]


def usage_to_wire(usage: Usage) -> dict[str, JsonValue]:
    """用量汇总的 wire 形状，与会话文件里的 message.usage 用同一套键。"""
    return {
        "input": usage.input,
        "output": usage.output,
        "cacheRead": usage.cache_read,
        "cacheWrite": usage.cache_write,
        "totalTokens": usage.total_tokens,
        "costTotal": usage.cost.total,
    }


@dataclass(slots=True)
class Span:
    """一个时间区间。字段对齐 OpenTelemetry 的 span 语义，但不依赖其 SDK。"""

    name: str
    kind: SpanKind
    trace_id: str
    span_id: str = field(default_factory=new_id)
    parent_span_id: str | None = None
    start_ms: int = 0
    duration_ms: int | None = None
    status: SpanStatus = "unset"
    tool_call_id: str | None = None
    model: str | None = None
    usage: Usage | None = None
    attributes: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])

    def to_wire(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "spanId": self.span_id,
            "parentSpanId": self.parent_span_id,
            "traceId": self.trace_id,
            "name": self.name,
            "kind": self.kind,
            "startMs": self.start_ms,
            "durationMs": self.duration_ms,
            "status": self.status,
            "attributes": self.attributes,
        }
        if self.tool_call_id is not None:
            payload["toolCallId"] = self.tool_call_id
        if self.model is not None:
            payload["model"] = self.model
        if self.usage is not None:
            payload["usage"] = usage_to_wire(self.usage)
        return payload


@dataclass(slots=True)
class SpanTree:
    """一次 run 的完整轨迹。``root`` 也在 ``spans`` 里。"""

    session_id: str
    run_id: str
    trace_id: str
    spans: list[Span] = field(default_factory=list[Span])
    root: Span | None = None

    def to_wire(self) -> dict[str, JsonValue]:
        return {
            "sessionId": self.session_id,
            "runId": self.run_id,
            "traceId": self.trace_id,
            "spans": [span.to_wire() for span in self.spans],
        }


class SpanTreeBuilder:
    """把 ``SessionEvent`` 转成 span。用事件上的 ``type`` 分派，避免反向依赖会话层。"""

    def __init__(
        self,
        session_id: str,
        run_id: str,
        *,
        trace_id: str | None = None,
        clock_ms: int = 0,
    ) -> None:
        self._session_id = session_id
        self._run_id = run_id
        self._trace_id = trace_id or new_id()
        self._clock_ms = clock_ms
        self._spans: list[Span] = []
        self._root: Span | None = None
        self._stack: list[Span] = []
        self._tools: dict[str, Span] = {}
        self._model_spans: dict[int, Span] = {}
        self._turn_models: dict[str, Span] = {}
        self._current_turn: Span | None = None
        self._model_index: int = 0

    @property
    def trace_id(self) -> str:
        return self._trace_id

    def _add(self, span: Span) -> Span:
        self._spans.append(span)
        return span

    def _top(self) -> Span | None:
        return self._stack[-1] if self._stack else self._root

    def on_event(self, event: object) -> None:
        kind: str = getattr(event, "type", "")
        if kind == "agent_start":
            if self._root is None:
                self._root = self._add(
                    Span(
                        name="agent.run",
                        kind="run",
                        trace_id=self._trace_id,
                        parent_span_id=None,
                        start_ms=self._clock_ms,
                        status="unset",
                    )
                )
                self._stack.append(self._root)
            return
        if kind == "turn_start":
            turn = self._add(
                Span(
                    name="agent.turn",
                    kind="turn",
                    trace_id=self._trace_id,
                    parent_span_id=self._root.span_id if self._root else None,
                    start_ms=self._clock_ms,
                )
            )
            self._current_turn = turn
            self._stack.append(turn)
            return
        if kind == "tool_execution_start":
            tool_call_id = str(getattr(event, "tool_call_id", ""))
            parent = self._top()
            span = self._add(
                Span(
                    name=f"tool.{getattr(event, 'tool_name', 'unknown')}",
                    kind="tool",
                    trace_id=self._trace_id,
                    parent_span_id=parent.span_id if parent is not None else None,
                    start_ms=self._clock_ms,
                    tool_call_id=tool_call_id,
                )
            )
            self._tools[tool_call_id] = span
            return
        if kind == "tool_execution_end":
            tool_call_id = str(getattr(event, "tool_call_id", ""))
            span = self._tools.get(tool_call_id)
            if span is not None:
                span.duration_ms = int(getattr(event, "duration_ms", 0) or 0)
                span.status = "error" if getattr(event, "is_error", False) else "ok"
            return
        if kind == "message_end":
            message = getattr(event, "message", None)
            if isinstance(message, AssistantMessage):
                model_name = (
                    f"{message.provider}/{message.model}" if message.model else message.provider
                )
                span = self._add(
                    Span(
                        name="model.request",
                        kind="model",
                        trace_id=self._trace_id,
                        parent_span_id=self._current_turn.span_id if self._current_turn else None,
                        start_ms=self._clock_ms,
                        model=model_name,
                        usage=message.usage,
                        duration_ms=message.duration_ms,
                        status="error" if message.stop_reason == "error" else "ok",
                    )
                )
                self._model_spans[self._model_index] = span
                self._model_index += 1
            return
        if kind == "turn_end":
            if self._stack and self._stack[-1].kind == "turn":
                self._stack.pop()
            self._current_turn = None
            return
        if kind in ("agent_end", "agent_settled"):
            while len(self._stack) > 1:
                self._stack.pop()
            if self._root is not None:
                self._root.duration_ms = max(self._clock_ms - self._root.start_ms, 0)
                self._root.status = (
                    "error"
                    if kind == "agent_end" and getattr(event, "messages", []) and self._any_error()
                    else "ok"
                )
            return

    def _any_error(self) -> bool:
        return any(span.status == "error" for span in self._spans)

    def finish(self) -> SpanTree:
        """收口：未关闭的 span 按当前时钟补一个长度，确保树里没有半截数据。"""
        for span in self._spans:
            if span.duration_ms is None:
                span.duration_ms = max(self._clock_ms - span.start_ms, 0)
        if self._root is not None and self._root.duration_ms is None:
            self._root.duration_ms = max(self._clock_ms - self._root.start_ms, 0)
        return SpanTree(
            session_id=self._session_id,
            run_id=self._run_id,
            trace_id=self._trace_id,
            spans=list(self._spans),
            root=self._root,
        )
