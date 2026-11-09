"""braid-mcp：MCP 客户端。

本包只依赖 ``braid-ai``（内容块类型与取消令牌），不依赖 ``braid-agent`` 与
``braid-coding-agent``——MCP 工具接入 Agent 循环的适配层属于使用方。
"""

from __future__ import annotations

from braid_mcp.client import (
    DEFAULT_REQUEST_TIMEOUT_MS,
    McpClient,
    McpClientOptions,
    McpRequestOptions,
    RequestContext,
)
from braid_mcp.content import LlmContent, to_llm_content
from braid_mcp.protocol import (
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
from braid_mcp.transports.base import (
    DEFAULT_MAX_MESSAGE_BYTES,
    McpTransport,
    SendOptions,
    TransportEvents,
)
from braid_mcp.transports.stdio import StdioTransport, StdioTransportOptions
from braid_mcp.types import (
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
