"""pi_agent：Pi 的 Agent 内核。

回合状态机、工具执行、有状态 Agent。不知道会话文件、编码工具、系统提示词的存在。
契约：不得导入 pi_coding_agent（PLAN §3.2）。

S05 提供最小 Agent Loop：给定一段 prompt，完成一次完整的流式助手回合
（``agent_start → turn_start → 消息 → 助手流 → turn_end → agent_end``），
失败与取消都以消息形式收尾，不抛穿到调用方。

S06 加工具闭环：助手发出 ``toolCall``，循环校验参数、顺序执行工具、把结果作为
``toolResult`` 消息送回模型，再跑一回合。工具失败一律变成 ``is_error=True`` 的结果。
"""

from __future__ import annotations

from typing import Final

from pi_agent.loop import (
    AgentEventStream,
    agent_loop,
    agent_loop_continue,
    run_agent_loop,
    run_agent_loop_continue,
    run_tool_call,
)
from pi_agent.tools import (
    AgentTool,
    AgentToolCallOutcome,
    AgentToolResult,
    PrepareArguments,
    ToolExecute,
    ToolUpdateSink,
)
from pi_agent.types import (
    AgentContext,
    AgentEndEvent,
    AgentEvent,
    AgentEventSink,
    AgentLoopConfig,
    AgentMessage,
    AgentStartEvent,
    ConvertToLlm,
    GetApiKey,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    StreamFn,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TransformContext,
    TurnEndEvent,
    TurnStartEvent,
)

__version__: Final[str] = "0.1.0"

__all__ = [
    "AgentContext",
    "AgentEndEvent",
    "AgentEvent",
    "AgentEventSink",
    "AgentEventStream",
    "AgentLoopConfig",
    "AgentMessage",
    "AgentStartEvent",
    "AgentTool",
    "AgentToolCallOutcome",
    "AgentToolResult",
    "ConvertToLlm",
    "GetApiKey",
    "MessageEndEvent",
    "MessageStartEvent",
    "MessageUpdateEvent",
    "PrepareArguments",
    "StreamFn",
    "ToolExecute",
    "ToolExecutionEndEvent",
    "ToolExecutionStartEvent",
    "ToolExecutionUpdateEvent",
    "ToolUpdateSink",
    "TransformContext",
    "TurnEndEvent",
    "TurnStartEvent",
    "__version__",
    "agent_loop",
    "agent_loop_continue",
    "run_agent_loop",
    "run_agent_loop_continue",
    "run_tool_call",
]
