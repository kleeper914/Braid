"""pi-mcp：MCP 客户端（S19）。

对应上游 ``pi/packages/mcp``。分层与上游一致：

- :mod:`pi_mcp.protocol` —— JSON-RPC 2.0 消息、判别、错误码与异常；
- :mod:`pi_mcp.types` —— MCP 协议数据形状（握手、工具、结果）；
- :mod:`pi_mcp.content` —— 工具结果到模型内容块的映射（``to_llm_content``）；
- :mod:`pi_mcp.transports` —— 传输层（stdio 内建，其他传输实现同一协议）；
- :mod:`pi_mcp.client` —— 客户端：握手、请求配对、分页、超时与取消。

本包只依赖 ``pi-ai``（内容块类型与取消令牌），不依赖 ``pi-agent`` 与
``pi-coding-agent``——MCP 工具接入 Agent 循环的适配层属于使用方。
"""

from __future__ import annotations

from pi_mcp.client import (
    DEFAULT_REQUEST_TIMEOUT_MS,
    McpClient,
    McpClientOptions,
    McpRequestOptions,
    RequestContext,
)
from pi_mcp.content import LlmContent, to_llm_content
from pi_mcp.protocol import (
    JSON_RPC_ERROR_CODES,
    JsonRpcErrorObject,
    JsonRpcId,
    JsonRpcMessage,
    JsonRpcNotification,
    JsonRpcRequest,
    JsonRpcResponse,
    McpAbortError,
    McpConnectionClosedError,
    McpError,
    McpTimeoutError,
    message_to_wire,
    parse_json_rpc_message,
)
from pi_mcp.transports.base import (
    DEFAULT_MAX_MESSAGE_BYTES,
    McpTransport,
    SendOptions,
    TransportEvents,
)
from pi_mcp.transports.stdio import StdioTransport, StdioTransportOptions
from pi_mcp.types import (
    LATEST_PROTOCOL_VERSION,
    SUPPORTED_PROTOCOL_VERSIONS,
    AudioBlock,
    BlobResourceContents,
    CallToolResult,
    ClientCapabilities,
    ContentBlock,
    EmbeddedResourceBlock,
    ImageBlock,
    Implementation,
    InitializeResult,
    McpTool,
    ResourceLinkBlock,
    Root,
    ServerCapabilities,
    TextBlock,
    TextResourceContents,
    ToolAnnotations,
)

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_MAX_MESSAGE_BYTES",
    "DEFAULT_REQUEST_TIMEOUT_MS",
    "JSON_RPC_ERROR_CODES",
    "LATEST_PROTOCOL_VERSION",
    "SUPPORTED_PROTOCOL_VERSIONS",
    "AudioBlock",
    "BlobResourceContents",
    "CallToolResult",
    "ClientCapabilities",
    "ContentBlock",
    "EmbeddedResourceBlock",
    "ImageBlock",
    "Implementation",
    "InitializeResult",
    "JsonRpcErrorObject",
    "JsonRpcId",
    "JsonRpcMessage",
    "JsonRpcNotification",
    "JsonRpcRequest",
    "JsonRpcResponse",
    "LlmContent",
    "McpAbortError",
    "McpClient",
    "McpClientOptions",
    "McpConnectionClosedError",
    "McpError",
    "McpRequestOptions",
    "McpTimeoutError",
    "McpTool",
    "McpTransport",
    "RequestContext",
    "ResourceLinkBlock",
    "Root",
    "SendOptions",
    "ServerCapabilities",
    "StdioTransport",
    "StdioTransportOptions",
    "TextBlock",
    "TextResourceContents",
    "ToolAnnotations",
    "TransportEvents",
    "message_to_wire",
    "parse_json_rpc_message",
    "to_llm_content",
]
