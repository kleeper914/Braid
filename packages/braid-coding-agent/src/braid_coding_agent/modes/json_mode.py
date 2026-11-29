"""JSON 模式的事件序列化：``SessionEvent`` → wire dict。

JSON 与 RPC 共用同一套事件形状，
这里只做形状转换，不碰 I/O：写不写 stdout、什么时候 flush，是
:mod:`braid_coding_agent.modes.print_mode` 的事。

## 为什么只有 ``message_update`` 被改写

SDK 事件为**进程内**消费者保留了两个体积随流增长的字段：

- ``message_update.message``：截至目前的完整消息快照；
- 每个 provider 事件的 ``partial``：同样的累积快照。

进程内 UI 直接持有引用，读快照零成本；可 stdout 一旦原样转发，每个 delta
都要携带一份越来越大的消息，流的体积随轮数平方增长。协议因此在边界上裁掉
这两处，只保留体积恒定的部分：

- 顶层 ``usage``：最新累计用量，字段数固定；
- delta 事件本体（``contentIndex``/``delta``/``content``）：增量；
- ``toolcall_start`` 特判：它没有 delta 内容可看，从 ``partial`` 里把
  ``id`` 与 ``toolName`` 摘到顶层，消费方才能在流里关联工具生命周期。

消费方按契约重建：缓冲 ``delta`` 做活显示，用 ``text_end``/``thinking_end``/
``toolcall_end`` 的权威内容覆盖，最终以 ``message_end.message`` 为准。
"""

from __future__ import annotations

from typing import Any

from braid_agent.tools import AgentToolResult
from braid_agent.types import (
    AgentEndEvent,
    AgentStartEvent,
    LoopGuardTriggeredEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from braid_ai.types import (
    AssistantMessage,
    DoneEvent,
    ErrorEvent,
    Model,
    StartEvent,
    SystemMessage,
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
)
from braid_ai.wire import content_to_wire, message_to_wire, usage_to_wire
from braid_coding_agent.compaction.summarize import CompactionResult
from braid_coding_agent.session.agent_session import (
    AgentEndWithRetryEvent,
    AgentSettledEvent,
    AutoRetryEndEvent,
    AutoRetryStartEvent,
    CompactionEndEvent,
    CompactionStartEvent,
    CompletionEvidenceEvent,
    ContextWarningEvent,
    ExtensionErrorEvent,
    ModelChangedEvent,
    PlanModeEvent,
    PlanUpdateEvent,
    QueueUpdateEvent,
    SessionEvent,
    SessionManager,
    SummarizationRetryAttemptStartEvent,
    SummarizationRetryFinishedEvent,
    SummarizationRetryScheduledEvent,
    ThinkingLevelChangedEvent,
    ToolResultCleanupEvent,
)
from braid_coding_agent.session.entries import agent_message_to_wire
from braid_coding_agent.session.plan import plan_to_wire
from braid_coding_agent.session.status import usage_wire

__all__ = [
    "compaction_result_to_wire",
    "model_to_wire",
    "session_event_to_wire",
    "session_header_to_wire",
    "transcript_message_to_wire",
]


def model_to_wire(model: Model) -> dict[str, Any]:
    """模型目录项 → wire。字段名与模型对象的 JSON 序列化结果一致。

    RPC 的 ``get_state``、``set_model`` 与 HTTP 的 ``/models``、``/state`` 共用
    这一个形状：客户端只需要认识一种模型描述。
    """
    return {
        "id": model.id,
        "name": model.name,
        "api": model.api,
        "provider": model.provider,
        "baseUrl": model.base_url,
        "reasoning": model.reasoning,
        "input": list(model.input),
        "cost": {
            "input": model.cost.input,
            "output": model.cost.output,
            "cacheRead": model.cost.cache_read,
            "cacheWrite": model.cost.cache_write,
        },
        "contextWindow": model.context_window,
        "maxTokens": model.max_tokens,
        "thinkingLevels": list(model.thinking_levels),
    }


def session_header_to_wire(manager: SessionManager) -> dict[str, Any] | None:
    """JSON 模式的第一行：会话头；没有头（旧文件缺失、异常装配）时一行都不发。

    头字段的形状与会话文件第一行完全一致（``getHeader()`` 取的就是内存里
    ``fileEntries`` 的第一条），消费方可以用同一个解析器读两种流。内存会话
    （``--no-session``）同样有头，头只是不落盘。
    """
    header = manager.get_header()
    if header is None:
        return None
    wire: dict[str, Any] = {
        "type": "session",
        "id": header.id,
        "timestamp": header.timestamp,
        "cwd": header.cwd,
    }
    if header.version is not None:
        wire["version"] = header.version
    if header.parent_session is not None:
        wire["parentSession"] = header.parent_session
    wire.update(header.extra)
    return wire


def session_event_to_wire(event: SessionEvent) -> dict[str, Any]:
    """一条会话事件 → 一个 wire dict（调用方负责 ``json.dumps`` 与换行）。

    :raises ValueError: ``message_update`` 的消息不是助手消息、assistant 事件缺
        ``partial``，或 ``toolcall_start`` 对应的内容块不是工具调用。序列化层
        遇到结构不合法的事件就地失败，不输出形状错的一行。
    """
    match event:
        case AgentStartEvent():
            return {"type": "agent_start"}
        case AgentEndWithRetryEvent():
            # 会话层发出的 agent_end 总是带 willRetry：低层 run 结束不等于会话
            # 空闲，紧随其后可能有一次自动重试。
            return {
                "type": "agent_end",
                "messages": [transcript_message_to_wire(m) for m in event.messages],
                "willRetry": event.will_retry,
            }
        case AgentEndEvent():
            # 直连 Agent（不经会话）的事件没有重试语义，不带 willRetry。
            return {
                "type": "agent_end",
                "messages": [transcript_message_to_wire(m) for m in event.messages],
            }
        case AutoRetryStartEvent():
            return {
                "type": "auto_retry_start",
                "attempt": event.attempt,
                "maxAttempts": event.max_attempts,
                "delayMs": event.delay_ms,
                "errorMessage": event.error_message,
            }
        case AutoRetryEndEvent():
            wire: dict[str, Any] = {
                "type": "auto_retry_end",
                "success": event.success,
                "attempt": event.attempt,
            }
            if event.final_error is not None:
                wire["finalError"] = event.final_error
            return wire
        case CompactionStartEvent():
            return {"type": "compaction_start", "reason": event.reason}
        case CompactionEndEvent():
            wire = {
                "type": "compaction_end",
                "reason": event.reason,
                "aborted": event.aborted,
                "willRetry": event.will_retry,
            }
            if event.result is not None:
                wire["result"] = compaction_result_to_wire(event.result)
            if event.error_message is not None:
                wire["errorMessage"] = event.error_message
            return wire
        case SummarizationRetryScheduledEvent():
            return {
                "type": "summarization_retry_scheduled",
                "attempt": event.attempt,
                "maxAttempts": event.max_attempts,
                "delayMs": event.delay_ms,
                "errorMessage": event.error_message,
            }
        case SummarizationRetryAttemptStartEvent():
            wire = {
                "type": "summarization_retry_attempt_start",
                "source": event.source,
            }
            if event.reason is not None:
                wire["reason"] = event.reason
            return wire
        case SummarizationRetryFinishedEvent():
            return {"type": "summarization_retry_finished"}
        case AgentSettledEvent():
            settled: dict[str, Any] = {"type": "agent_settled", "aborted": event.aborted}
            if event.usage is not None:
                settled["usage"] = usage_wire(event.usage)
            return settled
        case ContextWarningEvent():
            return {
                "type": "context_warning",
                "contextWindow": event.context_window,
                "tokens": event.tokens,
                "threshold": event.threshold,
                "remainingTokens": event.remaining_tokens,
                "remainingPercent": round(event.remaining_percent, 2),
            }
        case ToolResultCleanupEvent():
            return {
                "type": "tool_result_cleanup",
                "cleared": event.cleared,
                "charsBefore": event.chars_before,
                "charsAfter": event.chars_after,
                "tokens": event.tokens,
                "contextWindow": event.context_window,
            }
        case TurnStartEvent():
            return {"type": "turn_start"}
        case TurnEndEvent():
            return {
                "type": "turn_end",
                "message": transcript_message_to_wire(event.message),
                "toolResults": [transcript_message_to_wire(r) for r in event.tool_results],
            }
        case MessageStartEvent():
            return {"type": "message_start", "message": transcript_message_to_wire(event.message)}
        case MessageEndEvent():
            return {"type": "message_end", "message": transcript_message_to_wire(event.message)}
        case MessageUpdateEvent():
            if not isinstance(event.message, AssistantMessage):
                raise ValueError("message_update message is not an assistant message")
            return {
                "type": "message_update",
                "usage": usage_to_wire(event.message.usage),
                "assistantMessageEvent": _assistant_event_to_wire(event),
            }
        case ToolExecutionStartEvent():
            return {
                "type": "tool_execution_start",
                "toolCallId": event.tool_call_id,
                "toolName": event.tool_name,
                "args": event.args,
            }
        case ToolExecutionUpdateEvent():
            return {
                "type": "tool_execution_update",
                "toolCallId": event.tool_call_id,
                "toolName": event.tool_name,
                "args": event.args,
                "partialResult": _tool_result_to_wire(event.partial_result),
            }
        case ToolExecutionEndEvent():
            wire: dict[str, Any] = {
                "type": "tool_execution_end",
                "toolCallId": event.tool_call_id,
                "toolName": event.tool_name,
                "result": _tool_result_to_wire(event.result),
                "isError": event.is_error,
            }
            if event.duration_ms is not None:
                wire["durationMs"] = event.duration_ms
            return wire
        case QueueUpdateEvent():
            return {
                "type": "queue_update",
                "steering": list(event.steering),
                "followUp": list(event.follow_up),
            }
        case PlanUpdateEvent():
            return {"type": "plan_update", "plan": plan_to_wire(event.state)}
        case PlanModeEvent():
            # ``reason`` 与完整状态一起给出：客户端既要画模式指示，也要在审批之前
            # 把计划正文渲染出来（``state.plan``）。
            return {
                "type": "plan_mode",
                "reason": event.reason,
                "planMode": event.state.to_wire(),
            }
        case ExtensionErrorEvent():
            # 错误被隔离了，但订阅方要能看见：一条静默的失败等于没有这条规则。
            return {
                "type": "extension_error",
                "extension": event.extension,
                "event": event.event,
                "error": event.error,
            }
        case ModelChangedEvent():
            return {
                "type": "model_changed",
                "model": f"{event.model.provider}/{event.model.id}",
                "previous": (
                    f"{event.previous.provider}/{event.previous.id}"
                    if event.previous is not None
                    else None
                ),
            }
        case ThinkingLevelChangedEvent():
            return {"type": "thinking_level_changed", "level": event.level}
        case LoopGuardTriggeredEvent():
            # 护栏事件的字段可选：``max_turns`` 没有工具名，``repeated_tool_call``
            # 没有上限（上限是配置里的重复次数，已在 repeats 里体现）。空字段省略，
            # 消费方按"缺省即不适用"读。
            wire = {"type": "loop_guard_triggered", "guard": event.guard, "message": event.message}
            if event.limit is not None:
                wire["limit"] = event.limit
            if event.used is not None:
                wire["used"] = event.used
            if event.tool_name is not None:
                wire["toolName"] = event.tool_name
            if event.repeats is not None:
                wire["repeats"] = event.repeats
            return wire
        case CompletionEvidenceEvent():
            return {
                "type": "completion_evidence",
                "modifiedPaths": list(event.modified_paths),
                "verificationCommands": list(event.verification_commands),
                "reminderSent": event.reminder_sent,
                "unverified": event.unverified,
            }
    raise ValueError(f"未知的会话事件类型: {type(event).__name__}")


def transcript_message_to_wire(message: object) -> Any:
    """转录消息 → wire。四种 LLM 角色交给 ``braid_ai.wire``，custom 走存储层映射。

    RPC 的 ``get_messages`` 用同一个入口：一条消息在事件流、RPC 响应与会话文件里
    必须是同一种形状，否则客户端要写三套解析器。
    """
    if isinstance(message, (UserMessage, AssistantMessage, ToolResultMessage, SystemMessage)):
        return message_to_wire(message)
    return agent_message_to_wire(message)  # type: ignore[arg-type]


def _assistant_event_to_wire(event: MessageUpdateEvent) -> dict[str, Any]:
    """provider 事件 → wire：剥 ``partial``；``toolcall_start`` 摘出 ``id``/``toolName``。"""
    if not isinstance(event.message, AssistantMessage):
        raise ValueError("message_update message is not an assistant message")
    inner = event.assistant_message_event
    match inner:
        case StartEvent():
            return {"type": "start"}
        case TextStartEvent():
            return {"type": "text_start", "contentIndex": inner.content_index}
        case TextDeltaEvent():
            return {"type": "text_delta", "contentIndex": inner.content_index, "delta": inner.delta}
        case TextEndEvent():
            return {
                "type": "text_end",
                "contentIndex": inner.content_index,
                "content": inner.content,
            }
        case ThinkingStartEvent():
            return {"type": "thinking_start", "contentIndex": inner.content_index}
        case ThinkingDeltaEvent():
            return {
                "type": "thinking_delta",
                "contentIndex": inner.content_index,
                "delta": inner.delta,
            }
        case ThinkingEndEvent():
            return {
                "type": "thinking_end",
                "contentIndex": inner.content_index,
                "content": inner.content,
            }
        case ToolCallStartEvent():
            tool_call = inner.partial.content[inner.content_index]
            if not isinstance(tool_call, ToolCall):
                raise ValueError(
                    f"toolcall_start content at index {inner.content_index} is not a tool call"
                )
            return {
                "type": "toolcall_start",
                "contentIndex": inner.content_index,
                "id": tool_call.id,
                "toolName": tool_call.name,
            }
        case ToolCallDeltaEvent():
            return {
                "type": "toolcall_delta",
                "contentIndex": inner.content_index,
                "delta": inner.delta,
            }
        case ToolCallEndEvent():
            return {
                "type": "toolcall_end",
                "contentIndex": inner.content_index,
                "toolCall": _tool_call_to_wire(inner.tool_call),
            }
        case DoneEvent():
            return {
                "type": "done",
                "reason": inner.reason,
                "message": transcript_message_to_wire(inner.message),
            }
        case ErrorEvent():
            return {
                "type": "error",
                "reason": inner.reason,
                "error": transcript_message_to_wire(inner.error),
            }
    raise ValueError(f"未知的 assistant 事件类型: {type(inner).__name__}")


def _tool_call_to_wire(tool_call: ToolCall) -> dict[str, Any]:
    """单个 ToolCall 块 → wire，与它在助手消息里的序列化形状一致。

    ``braid_ai.wire`` 只暴露"整条消息"的序列化，没有单块入口；借一条只含该块的
    助手消息走同一条路径，保证 JSON 模式与会话文件对同一调用的编码永远一致。
    """
    wire = message_to_wire(AssistantMessage(timestamp=0, content=[tool_call], stop_reason="stop"))
    blocks = wire["content"]
    assert isinstance(blocks, list) and len(blocks) == 1
    block = blocks[0]
    assert isinstance(block, dict)
    return block


def compaction_result_to_wire(result: CompactionResult) -> dict[str, Any]:
    """``CompactionResult`` → wire（``compaction_end.result``）。"""
    wire: dict[str, Any] = {
        "summary": result.summary,
        "firstKeptEntryId": result.first_kept_entry_id,
        "tokensBefore": result.tokens_before,
    }
    if result.estimated_tokens_after is not None:
        wire["estimatedTokensAfter"] = result.estimated_tokens_after
    if result.usage is not None:
        wire["usage"] = usage_to_wire(result.usage)
    if result.details is not None:
        wire["details"] = result.details
    return wire


def _tool_result_to_wire(result: AgentToolResult) -> dict[str, Any]:
    """``AgentToolResult`` → wire：模型可见内容 + 给 UI 的细节。

    ``isError`` 在事件顶层（``tool_execution_end.isError``），不重复放进 result。
    """
    wire: dict[str, Any] = {
        "content": content_to_wire(result.content),
        "details": result.details if result.details is not None else {},
    }
    if result.structured_content is not None:
        wire["structuredContent"] = result.structured_content
    if result.usage is not None:
        wire["usage"] = usage_to_wire(result.usage)
    return wire
