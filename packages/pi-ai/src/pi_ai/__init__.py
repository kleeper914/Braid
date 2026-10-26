"""pi_ai：Pi 的模型边界层。

只认识消息、事件流和 Provider，不知道 Agent、会话、工具的存在。
契约：不得导入 pi_agent / pi_coding_agent（PLAN §3.2）。

S01 只导出协议类型与 wire 映射；事件流在 S02、Provider 在 S03。
"""

from __future__ import annotations

from typing import Final

from pi_ai.types import (
    AssistantMessage,
    ContentBlock,
    Cost,
    ImageContent,
    JsonValue,
    Message,
    ModelThinkingLevel,
    StopReason,
    SystemMessage,
    TextContent,
    ThinkingContent,
    Tool,
    ToolCall,
    ToolReference,
    ToolResultMessage,
    Usage,
    UserMessage,
)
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
    "ContentBlock",
    "Cost",
    "ImageContent",
    "JsonValue",
    "Message",
    "ModelThinkingLevel",
    "StopReason",
    "SystemMessage",
    "TextContent",
    "ThinkingContent",
    "Tool",
    "ToolCall",
    "ToolReference",
    "ToolResultMessage",
    "Usage",
    "UserMessage",
    "WireError",
    "__version__",
    "content_text",
    "message_from_wire",
    "message_to_wire",
    "system_message_text",
]
