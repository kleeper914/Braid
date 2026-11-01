"""pi_agent：Pi 的 Agent 内核。

回合状态机、工具执行、有状态 Agent。不知道会话文件、编码工具、系统提示词的存在。
契约：不得导入 pi_coding_agent（PLAN §3.2）。

S05 提供最小 Agent Loop：给定一段 prompt，完成一次完整的流式助手回合
（``agent_start → turn_start → 消息 → 助手流 → turn_end → agent_end``），
失败与取消都以消息形式收尾，不抛穿到调用方。

S06 加工具闭环：助手发出 ``toolCall``，循环校验参数、执行工具、把结果作为
``toolResult`` 消息送回模型，再跑一回合。工具失败一律变成 ``is_error=True`` 的结果。

S07 加并发与钩子：一批调用预检串行、执行并发，``tool_execution_end`` 按完成顺序、
结果消息按源顺序；``before_tool_call`` 可拦截，``after_tool_call`` 可字段级改写结果，
整批都可 ``terminate`` 时提前结束。

S08 加有状态封装与队列：``Agent`` 持有转录、可被订阅、能 ``steer`` / ``follow_up`` /
``abort`` / ``wait_for_idle`` / ``reset``；循环在回合边界注入 steering、在将要停下时注入
follow-up，``finish_turn`` 决定这一回合之后还跑不跑。

S24 加三道护栏：回合上限、请求预算、连续相同工具调用。它们不改变"怎么跑"，只保证
"一定会停"，并用 ``loop_guard_triggered`` 说明是哪一道闸门、卡在第几次。
"""

from __future__ import annotations

from typing import Final

from pi_agent.agent import Agent, Listener, default_convert_to_llm
from pi_agent.loop import (
    AgentEventStream,
    agent_loop,
    agent_loop_continue,
    run_agent_loop,
    run_agent_loop_continue,
    run_tool_call,
)
from pi_agent.queues import PendingMessageQueue, QueueMode
from pi_agent.tools import (
    AgentTool,
    AgentToolCallOutcome,
    AgentToolResult,
    PrepareArguments,
    ToolExecute,
    ToolExecutionMode,
    ToolUpdateSink,
    tool_declaration,
    tool_declarations,
)
from pi_agent.types import (
    AfterToolCall,
    AfterToolCallContext,
    AfterToolCallResult,
    AgentContext,
    AgentEndEvent,
    AgentEvent,
    AgentEventSink,
    AgentLoopConfig,
    AgentMessage,
    AgentStartEvent,
    AgentState,
    AgentTurnContext,
    BeforeToolCall,
    BeforeToolCallContext,
    BeforeToolCallResult,
    ConvertToLlm,
    FinishTurn,
    GetApiKey,
    LoopGuard,
    LoopGuardTriggeredEvent,
    MessageEndEvent,
    MessagePoller,
    MessageStartEvent,
    MessageUpdateEvent,
    StreamFn,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TransformContext,
    TurnAction,
    TurnEndEvent,
    TurnStartEvent,
)

__version__: Final[str] = "0.1.0"

__all__ = [
    "AfterToolCall",
    "AfterToolCallContext",
    "AfterToolCallResult",
    "Agent",
    "AgentContext",
    "AgentEndEvent",
    "AgentEvent",
    "AgentEventSink",
    "AgentEventStream",
    "AgentLoopConfig",
    "AgentMessage",
    "AgentStartEvent",
    "AgentState",
    "AgentTool",
    "AgentToolCallOutcome",
    "AgentToolResult",
    "AgentTurnContext",
    "BeforeToolCall",
    "BeforeToolCallContext",
    "BeforeToolCallResult",
    "ConvertToLlm",
    "FinishTurn",
    "GetApiKey",
    "Listener",
    "LoopGuard",
    "LoopGuardTriggeredEvent",
    "MessageEndEvent",
    "MessagePoller",
    "MessageStartEvent",
    "MessageUpdateEvent",
    "PendingMessageQueue",
    "PrepareArguments",
    "QueueMode",
    "StreamFn",
    "ToolExecute",
    "ToolExecutionEndEvent",
    "ToolExecutionMode",
    "ToolExecutionStartEvent",
    "ToolExecutionUpdateEvent",
    "ToolUpdateSink",
    "TransformContext",
    "TurnAction",
    "TurnEndEvent",
    "TurnStartEvent",
    "__version__",
    "agent_loop",
    "agent_loop_continue",
    "default_convert_to_llm",
    "run_agent_loop",
    "run_agent_loop_continue",
    "run_tool_call",
    "tool_declaration",
    "tool_declarations",
]
