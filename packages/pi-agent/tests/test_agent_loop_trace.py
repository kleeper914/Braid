"""trace fixture 回放：把一次 run 的全部 agent 事件逐字段比对 golden。

fixture 布局按 PLAN §6.3（一个场景一个目录）::

    fixtures/traces/s05_text/
      input.json     模型、时钟、初始上下文、prompt、faux 脚本
      events.jsonl   期望事件，一行一条
      final.json     结束时的转录与最终文本
      meta.json      来源、日期、上游版本

这里**不做归一化**：时钟由 ``clock_ms`` 固定，faux 分块固定成 16 字符，S05 也没有
工具调用 id 这类随机量。整条流因此可以逐字段相等地比对——比"归一化后差不多"强得多，
因为归一化本身会掩盖真实差异（PLAN §6.3 给出的归一化规则是给真实 Provider 录制用的）。

``message_update`` 只投影 ``assistantMessageEvent``：每个 delta 都带上累计快照会让
golden 变成 O(n²) 体积，而快照的正确性已由 ``test_event_messages_are_snapshots`` 固定。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import cast

import pytest

from pi_agent import (
    AgentContext,
    AgentEndEvent,
    AgentEvent,
    AgentLoopConfig,
    AgentMessage,
    AgentStartEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
    agent_loop,
)
from pi_ai import (
    AssistantMessage,
    AssistantMessageEvent,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Message,
    Models,
    SystemMessage,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    UserMessage,
    faux_message,
    message_to_wire,
)
from pi_ai.types import StopReason

TRACE = Path(__file__).resolve().parents[3] / "fixtures" / "traces" / "s05_text"


# ------------------------------------------------------------------- fixture 装载


@dataclass(slots=True)
class Trace:
    clock: FakeClock
    provider: FauxProvider
    context: AgentContext
    prompts: list[AgentMessage]


def load_trace(directory: Path) -> Trace:
    spec = json.loads((directory / "input.json").read_text(encoding="utf-8"))
    clock = FakeClock(now=int(spec["clock_ms"]), monotonic=0)
    provider = FauxProvider(
        seed=int(spec["provider"]["seed"]),
        chunk_size=tuple(spec["provider"]["chunk_size"]),
        clock=clock,
    )
    provider.set_responses([_response(step) for step in spec["script"]])
    stamp = clock.now_ms()
    return Trace(
        clock=clock,
        provider=provider,
        context=AgentContext(messages=[_message(item, stamp) for item in spec["context"]]),
        prompts=[_message(item, stamp) for item in spec["prompts"]],
    )


def _message(spec: dict[str, str], timestamp: int) -> Message:
    match spec["role"]:
        case "system":
            return SystemMessage(timestamp=timestamp, content=spec["content"])
        case "user":
            return UserMessage(timestamp=timestamp, content=spec["content"])
    raise AssertionError(f"input.json 里不支持的消息角色: {spec['role']}")


def _response(spec: dict[str, JsonValue]) -> AssistantMessage:
    return faux_message(
        str(spec.get("text", "")),
        stop_reason=cast("StopReason", spec.get("stop_reason", "stop")),
        error_message=cast("str | None", spec.get("error_message")),
    )


# ----------------------------------------------------------------------- 投影


def project_event(event: AgentEvent) -> dict[str, JsonValue]:
    """事件 → 可比较的 JSON。字段名用 wire 的 camelCase，与 S13 的 JSON 模式保持同一形状。"""
    match event:
        case AgentStartEvent() | TurnStartEvent():
            return {"type": event.type}
        case MessageStartEvent() | MessageEndEvent():
            return {"type": event.type, "message": message_to_wire(_as_message(event.message))}
        case MessageUpdateEvent():
            return {
                "type": event.type,
                "assistantMessageEvent": project_assistant_event(event.assistant_message_event),
            }
        case TurnEndEvent():
            return {
                "type": event.type,
                "message": message_to_wire(event.message),
                "toolResults": [message_to_wire(item) for item in event.tool_results],
            }
        case AgentEndEvent():
            return {
                "type": event.type,
                "messages": [message_to_wire(_as_message(item)) for item in event.messages],
            }


def project_assistant_event(event: AssistantMessageEvent) -> dict[str, JsonValue]:
    """助手事件 → JSON，去掉 ``partial``（累计快照不重复进 golden）。

    S05 只会出现文本事件；thinking 与工具调用事件在 S06 的 trace 里补全。
    """
    match event:
        case TextStartEvent() | ThinkingStartEvent() | ToolCallStartEvent():
            return {"type": event.type, "contentIndex": event.content_index}
        case TextDeltaEvent() | ThinkingDeltaEvent() | ToolCallDeltaEvent():
            return {
                "type": event.type,
                "contentIndex": event.content_index,
                "delta": event.delta,
            }
        case TextEndEvent() | ThinkingEndEvent():
            return {
                "type": event.type,
                "contentIndex": event.content_index,
                "content": event.content,
            }
        case ToolCallEndEvent():
            raise AssertionError("S05 不产生工具调用终态；S06 的 trace 再补这一段投影")
    raise AssertionError(f"未覆盖的助手事件: {event.type}")


def _as_message(message: AgentMessage) -> Message:
    assert isinstance(message, (SystemMessage, UserMessage, AssistantMessage))
    return message


# ------------------------------------------------------------------------ 测试


async def test_trace_matches_golden() -> None:
    trace = load_trace(TRACE)
    models = Models(auth=EnvAuthResolver({}))
    models.set_provider(trace.provider)
    config = AgentLoopConfig(
        model=trace.provider.get_model(),
        convert_to_llm=_to_llm,
        clock=trace.clock,
    )

    events: list[AgentEvent] = []
    stream = agent_loop(trace.prompts, trace.context, config, stream_fn=models.stream)
    async with asyncio.timeout(5):
        async for event in stream:
            events.append(event)
    result = await stream.result()

    actual = [project_event(event) for event in events]
    golden = TRACE / "events.jsonl"
    if not golden.exists():
        dump = "\n".join(json.dumps(item, ensure_ascii=False) for item in actual)
        pytest.fail(f"缺少 {golden}；本次运行的实际事件：\n{dump}")

    expected = [
        json.loads(line) for line in golden.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert actual == expected

    final = json.loads((TRACE / "final.json").read_text(encoding="utf-8"))
    assert [message_to_wire(_as_message(item)) for item in result] == final["messages"]
    answer = result[-1]
    assert isinstance(answer, AssistantMessage)
    assert answer.stop_reason == final["stop_reason"]
    assert answer.content[0].text == final["text"]  # type: ignore[union-attr]


def _to_llm(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage))
    ]
