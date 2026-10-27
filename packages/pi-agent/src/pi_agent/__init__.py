"""pi_agent：Pi 的 Agent 内核。

回合状态机、工具执行、有状态 Agent。不知道会话文件、编码工具、系统提示词的存在。
契约：不得导入 pi_coding_agent（PLAN §3.2）。

S05 提供最小 Agent Loop：给定一段 prompt，完成一次完整的流式助手回合
（``agent_start → turn_start → 消息 → 助手流 → turn_end → agent_end``），
失败与取消都以消息形式收尾，不抛穿到调用方。
"""

from __future__ import annotations

from typing import Final

from pi_agent.loop import (
    AgentEventStream,
    agent_loop,
    agent_loop_continue,
    run_agent_loop,
    run_agent_loop_continue,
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
    "ConvertToLlm",
    "GetApiKey",
    "MessageEndEvent",
    "MessageStartEvent",
    "MessageUpdateEvent",
    "StreamFn",
    "TransformContext",
    "TurnEndEvent",
    "TurnStartEvent",
    "__version__",
    "agent_loop",
    "agent_loop_continue",
    "run_agent_loop",
    "run_agent_loop_continue",
]
