"""pi_ai：Pi 的模型边界层。

只认识消息、事件流和 Provider，不知道 Agent、会话、工具的存在。
契约：不得导入 pi_agent / pi_coding_agent（PLAN §3.2）。

S01 提供协议类型与 wire 映射；S02 加上事件流与 Faux Provider；Provider 适配器在 S03。
"""

from __future__ import annotations

from typing import Final

from pi_ai.cancel import CancelToken
from pi_ai.event_stream import (
    AssistantMessageEventStream,
    EventStream,
    StreamEndedWithoutResult,
)
from pi_ai.providers.faux import (
    FauxProvider,
    FauxProviderState,
    FauxResponse,
    FauxResponseFactory,
    faux_message,
    faux_text,
    faux_thinking,
    faux_tool_call,
)
from pi_ai.types import (
    AssistantMessage,
    AssistantMessageEvent,
    ContentBlock,
    Cost,
    DoneEvent,
    ErrorEvent,
    ImageContent,
    JsonValue,
    Message,
    Model,
    ModelCost,
    ModelInput,
    ModelThinkingLevel,
    StartEvent,
    StopReason,
    StreamOptions,
    SystemMessage,
    TextContent,
    TextDeltaEvent,
    TextEndEvent,
    TextStartEvent,
    ThinkingContent,
    ThinkingDeltaEvent,
    ThinkingEndEvent,
    ThinkingStartEvent,
    Tool,
    ToolCall,
    ToolCallDeltaEvent,
    ToolCallEndEvent,
    ToolCallStartEvent,
    ToolReference,
    ToolResultMessage,
    TranscriptContext,
    Usage,
    UserMessage,
)
from pi_ai.utils.clock import Clock, FakeClock, SystemClock
from pi_ai.wire import (
    WireError,
    content_text,
    message_from_wire,
    message_to_wire,
    system_message_text,
)

__version__: Final[str] = "0.1.0"

__all__ = [
    "AssistantMessage",
    "AssistantMessageEvent",
    "AssistantMessageEventStream",
    "CancelToken",
    "Clock",
    "ContentBlock",
    "Cost",
    "DoneEvent",
    "ErrorEvent",
    "EventStream",
    "FakeClock",
    "FauxProvider",
    "FauxProviderState",
    "FauxResponse",
    "FauxResponseFactory",
    "ImageContent",
    "JsonValue",
    "Message",
    "Model",
    "ModelCost",
    "ModelInput",
    "ModelThinkingLevel",
    "StartEvent",
    "StopReason",
    "StreamEndedWithoutResult",
    "StreamOptions",
    "SystemClock",
    "SystemMessage",
    "TextContent",
    "TextDeltaEvent",
    "TextEndEvent",
    "TextStartEvent",
    "ThinkingContent",
    "ThinkingDeltaEvent",
    "ThinkingEndEvent",
    "ThinkingStartEvent",
    "Tool",
    "ToolCall",
    "ToolCallDeltaEvent",
    "ToolCallEndEvent",
    "ToolCallStartEvent",
    "ToolReference",
    "ToolResultMessage",
    "TranscriptContext",
    "Usage",
    "UserMessage",
    "WireError",
    "__version__",
    "content_text",
    "faux_message",
    "faux_text",
    "faux_thinking",
    "faux_tool_call",
    "message_from_wire",
    "message_to_wire",
    "system_message_text",
]
