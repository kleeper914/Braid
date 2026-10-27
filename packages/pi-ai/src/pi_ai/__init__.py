"""pi_ai：Pi 的模型边界层。

只认识消息、事件流和 Provider，不知道 Agent、会话、工具的存在。
契约：不得导入 pi_agent / pi_coding_agent（PLAN §3.2）。

S01 提供协议类型与 wire 映射；S02 加上事件流与 Faux Provider；S03 加上真实
OpenAI 兼容端点（SSE 解析、流式工具参数、请求/响应映射）；S04 加上模型注册表、
凭证解析链与 Stream Facade。
"""

from __future__ import annotations

from typing import Final

from pi_ai.auth import (
    AuthResolver,
    ChainedAuthResolver,
    ConfigFileAuthResolver,
    EnvAuthResolver,
    HasEnvKeys,
)
from pi_ai.cancel import CancelToken
from pi_ai.event_stream import (
    AssistantMessageEventStream,
    EventStream,
    StreamEndedWithoutResult,
)
from pi_ai.models import (
    EXTENDED_THINKING_LEVELS,
    Models,
    ModelsError,
    ModelsErrorCode,
    Provider,
    clamp_thinking_level,
    get_supported_thinking_levels,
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
from pi_ai.providers.openai_compat import (
    MissingApiKeyError,
    OpenAICompatConfig,
    OpenAICompatProvider,
    ProviderError,
    build_chat_completions_request,
    convert_messages,
    convert_tools,
)
from pi_ai.sse import SseDecoder, iter_sse_payloads
from pi_ai.streaming_json import StreamingJsonParser, ToolCallArgumentsStream
from pi_ai.transcript import (
    collapse_system_messages,
    get_current_system_message,
    get_current_system_text,
    get_current_tools,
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
    SimpleStreamOptions,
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
from pi_ai.utils.json import json_text, parse_tool_call_arguments, repair_json
from pi_ai.validation import ToolArgumentsError, validate_tool_arguments
from pi_ai.wire import (
    WireError,
    content_text,
    message_from_wire,
    message_to_wire,
    system_message_text,
)

__version__: Final[str] = "0.1.0"

__all__ = [
    "EXTENDED_THINKING_LEVELS",
    "AssistantMessage",
    "AssistantMessageEvent",
    "AssistantMessageEventStream",
    "AuthResolver",
    "CancelToken",
    "ChainedAuthResolver",
    "Clock",
    "ConfigFileAuthResolver",
    "ContentBlock",
    "Cost",
    "DoneEvent",
    "EnvAuthResolver",
    "ErrorEvent",
    "EventStream",
    "FakeClock",
    "FauxProvider",
    "FauxProviderState",
    "FauxResponse",
    "FauxResponseFactory",
    "HasEnvKeys",
    "ImageContent",
    "JsonValue",
    "Message",
    "MissingApiKeyError",
    "Model",
    "ModelCost",
    "ModelInput",
    "ModelThinkingLevel",
    "Models",
    "ModelsError",
    "ModelsErrorCode",
    "OpenAICompatConfig",
    "OpenAICompatProvider",
    "Provider",
    "ProviderError",
    "SimpleStreamOptions",
    "SseDecoder",
    "StartEvent",
    "StopReason",
    "StreamEndedWithoutResult",
    "StreamOptions",
    "StreamingJsonParser",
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
    "ToolArgumentsError",
    "ToolCall",
    "ToolCallArgumentsStream",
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
    "build_chat_completions_request",
    "clamp_thinking_level",
    "collapse_system_messages",
    "content_text",
    "convert_messages",
    "convert_tools",
    "faux_message",
    "faux_text",
    "faux_thinking",
    "faux_tool_call",
    "get_current_system_message",
    "get_current_system_text",
    "get_current_tools",
    "get_supported_thinking_levels",
    "iter_sse_payloads",
    "json_text",
    "message_from_wire",
    "message_to_wire",
    "parse_tool_call_arguments",
    "repair_json",
    "system_message_text",
    "validate_tool_arguments",
]
