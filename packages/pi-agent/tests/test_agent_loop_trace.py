"""trace fixture 回放：把一次 run 的全部 agent 事件逐字段比对 golden。

fixture 布局按 PLAN §6.3（一个场景一个目录）::

    fixtures/traces/<scenario>/
      input.json     模型、时钟、初始上下文、prompt、工具、faux 脚本
      events.jsonl   期望事件，一行一条
      final.json     结束时的转录与最终文本
      meta.json      来源、日期、上游版本

S05 的场景是纯文本，S06 的场景带一次工具调用。同一个回放器跑两个场景，是因为
"事件是不是按契约发生"与"有没有工具"无关——差异只在投影里多三个事件和工具调用块。

这里**不做归一化**：时钟由 ``clock_ms`` 固定，faux 分块固定成 16 字符，工具调用 id 与
工具耗时都写在 ``input.json`` 里。整条流因此可以逐字段相等地比对——比"归一化后差不多"
强得多，因为归一化本身会掩盖真实差异（PLAN §6.3 给出的归一化规则是给真实 Provider
录制用的）。

``message_update`` 只投影 ``assistantMessageEvent``：每个 delta 都带上累计快照会让
golden 变成 O(n²) 体积，而快照的正确性已由 ``test_event_messages_are_snapshots`` 与
``test_tool_events_are_snapshots`` 固定。
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass, replace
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
    AgentTool,
    AgentToolResult,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
    agent_loop,
    tool_declarations,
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
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    ToolCall,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolResultMessage,
    UserMessage,
    faux_message,
    message_to_wire,
)
from pi_ai.types import StopReason

TRACE_ROOT = Path(__file__).resolve().parents[3] / "fixtures" / "traces"

#: 回放的场景。新增场景只要加目录并在这里登记，回放器不需要改。
SCENARIOS = ["s05_text", "s06_tool_loop"]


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
    tools = [_tool(item, clock) for item in spec.get("tools", [])]
    context = [_message(item, stamp) for item in spec["context"]]
    # ``declare_tools`` 让 fixture 自带"首条系统消息声明了这些工具"这句事实。少了它，
    # 循环会在 run 开头补一条工具补丁消息，golden 里就会凭空多出两个事件。
    if tools and isinstance(context[0], SystemMessage) and spec["context"][0].get("declare_tools"):
        context[0] = replace(context[0], tools_added=tool_declarations(tools))
    return Trace(
        clock=clock,
        provider=provider,
        context=AgentContext(messages=context, tools=tools),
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
    blocks: list[TextContent | ToolCall] = []
    text = spec.get("text")
    if isinstance(text, str) and text:
        blocks.append(TextContent(text=text))
    for raw in cast("list[dict[str, JsonValue]]", spec.get("tool_calls") or []):
        blocks.append(
            ToolCall(
                id=str(raw["id"]),
                name=str(raw["name"]),
                arguments=cast("dict[str, JsonValue]", raw.get("arguments") or {}),
            )
        )
    return faux_message(
        blocks,
        stop_reason=cast("StopReason", spec.get("stop_reason", "stop")),
        error_message=cast("str | None", spec.get("error_message")),
    )


def _tool(spec: dict[str, JsonValue], clock: FakeClock) -> AgentTool:
    """按 fixture 造一个脚本化工具：固定结果、固定耗时、可选抛错。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
    ) -> AgentToolResult:
        clock.monotonic += int(spec.get("duration_ms", 0))  # type: ignore[arg-type]
        error = spec.get("error")
        if isinstance(error, str):
            raise RuntimeError(error)
        return _tool_result(spec.get("result"))

    return AgentTool(
        name=str(spec["name"]),
        label=str(spec.get("label", spec["name"])),
        description=str(spec.get("description", "")),
        parameters=cast("dict[str, JsonValue]", spec.get("parameters") or {}),
        execute=execute,  # type: ignore[arg-type]
    )


def _tool_result(spec: JsonValue) -> AgentToolResult:
    data = spec if isinstance(spec, dict) else {}
    blocks = cast("list[dict[str, JsonValue]]", data.get("content") or [])
    return AgentToolResult(
        content=[TextContent(text=str(block["text"])) for block in blocks],
        details=data.get("details"),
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
        case ToolExecutionStartEvent():
            return {
                "type": event.type,
                "toolCallId": event.tool_call_id,
                "toolName": event.tool_name,
                "args": event.args,
            }
        case ToolExecutionUpdateEvent():
            return {
                "type": event.type,
                "toolCallId": event.tool_call_id,
                "toolName": event.tool_name,
                "partialResult": project_tool_result(event.partial_result),
            }
        case ToolExecutionEndEvent():
            return {
                "type": event.type,
                "toolCallId": event.tool_call_id,
                "toolName": event.tool_name,
                "result": project_tool_result(event.result),
                "isError": event.is_error,
                "durationMs": event.duration_ms,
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


def project_tool_result(result: AgentToolResult) -> dict[str, JsonValue]:
    """工具结果 → JSON。只投影文本块：S06 的 fixture 里没有图片工具。"""
    return {
        "content": [{"type": "text", "text": block.text} for block in result.content],
        "details": result.details,
        "isError": result.is_error,
    }


def project_assistant_event(event: AssistantMessageEvent) -> dict[str, JsonValue]:
    """助手事件 → JSON，去掉 ``partial``（累计快照不重复进 golden）。"""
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
            return {
                "type": event.type,
                "contentIndex": event.content_index,
                "toolCall": {
                    "id": event.tool_call.id,
                    "name": event.tool_call.name,
                    "arguments": event.tool_call.arguments,
                },
            }
    raise AssertionError(f"未覆盖的助手事件: {event.type}")


def _as_message(message: AgentMessage) -> Message:
    assert isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    return message


# ------------------------------------------------------------------------ 测试


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_trace_matches_golden(scenario: str) -> None:
    directory = TRACE_ROOT / scenario
    trace = load_trace(directory)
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
    golden = directory / "events.jsonl"
    final_path = directory / "final.json"
    if _updating():
        _write_golden(golden, final_path, actual, result)
    if not golden.exists():
        dump = "\n".join(json.dumps(item, ensure_ascii=False) for item in actual)
        pytest.fail(f"缺少 {golden}；本次运行的实际事件：\n{dump}")

    expected = [
        json.loads(line) for line in golden.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert actual == expected

    final = json.loads(final_path.read_text(encoding="utf-8"))
    assert [message_to_wire(_as_message(item)) for item in result] == final["messages"]
    answer = result[-1]
    assert isinstance(answer, AssistantMessage)
    assert answer.stop_reason == final["stop_reason"]
    assert answer.content[0].text == final["text"]  # type: ignore[union-attr]


def _updating() -> bool:
    """``PPI_UPDATE_TRACE=1`` 时重录 golden。

    录制与比对分开是刻意的：默认路径只读，避免"跑一次测试就把期望值改成实际值"。
    重录之后必须逐行 review diff，那才是这个 fixture 的价值所在。
    """
    return os.environ.get("PPI_UPDATE_TRACE") == "1"


def _write_golden(
    golden: Path,
    final_path: Path,
    events: list[dict[str, JsonValue]],
    result: list[AgentMessage],
) -> None:
    golden.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in events) + "\n",
        encoding="utf-8",
    )
    answer = result[-1]
    assert isinstance(answer, AssistantMessage)
    payload: dict[str, JsonValue] = {
        "stop_reason": answer.stop_reason,
        "text": "".join(block.text for block in answer.content if isinstance(block, TextContent)),
        "thinking_level": answer.thinking_level,
        "usage": {
            "input": answer.usage.input,
            "output": answer.usage.output,
            "total_tokens": answer.usage.total_tokens,
        },
        "messages": [message_to_wire(_as_message(item)) for item in result],  # type: ignore[misc]
    }
    final_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _to_llm(messages: list[object]) -> list[Message]:
    return [
        message
        for message in messages
        if isinstance(message, (SystemMessage, UserMessage, AssistantMessage, ToolResultMessage))
    ]
