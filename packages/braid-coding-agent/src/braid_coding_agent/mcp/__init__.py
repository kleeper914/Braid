"""MCP 接入产品装配：配置文件、连接状态机与工具适配。

- :mod:`.config` —— 读 ``~/.braid/mcp.json`` 与 ``<cwd>/.braid/mcp.json``；
- :mod:`.runtime` —— ``McpServerConnection``（连接与重连）与 ``McpRuntime``
  （扩展：注册工具、会话释放时关连接、``/mcp`` 的状态来源）。

协议客户端在 ``braid_mcp``，适配只在这里发生：``braid_mcp`` 不认识 ``AgentTool``，
``braid_agent`` 不认识 MCP。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.mcp.config import (
        DEFAULT_TIMEOUT_SECONDS,
        GLOBAL_CONFIG_NAME,
        PROJECT_CONFIG_DIR,
        TRANSPORT_NAMES,
        LoadedMcpConfig,
        McpOAuthConfig,
        McpServerConfig,
        McpTransportKind,
        load_mcp_config,
        parse_mcp_document,
    )
    from braid_coding_agent.mcp.runtime import (
        HELPER_TOOL_NAMES,
        MAX_TOOL_DESCRIPTION_CHARS,
        MAX_TOOL_NAME_LENGTH,
        MCP_EXTENSION_NAME,
        MCP_PROMPT_SECTION,
        TOOL_NAME_PREFIX,
        McpRuntime,
        McpServerConnection,
        McpServerState,
        McpServerStatus,
        mcp_tool_name,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "DEFAULT_TIMEOUT_SECONDS": "braid_coding_agent.mcp.config",
    "GLOBAL_CONFIG_NAME": "braid_coding_agent.mcp.config",
    "PROJECT_CONFIG_DIR": "braid_coding_agent.mcp.config",
    "TRANSPORT_NAMES": "braid_coding_agent.mcp.config",
    "LoadedMcpConfig": "braid_coding_agent.mcp.config",
    "McpOAuthConfig": "braid_coding_agent.mcp.config",
    "McpServerConfig": "braid_coding_agent.mcp.config",
    "McpTransportKind": "braid_coding_agent.mcp.config",
    "load_mcp_config": "braid_coding_agent.mcp.config",
    "parse_mcp_document": "braid_coding_agent.mcp.config",
    "HELPER_TOOL_NAMES": "braid_coding_agent.mcp.runtime",
    "MAX_TOOL_DESCRIPTION_CHARS": "braid_coding_agent.mcp.runtime",
    "MAX_TOOL_NAME_LENGTH": "braid_coding_agent.mcp.runtime",
    "MCP_EXTENSION_NAME": "braid_coding_agent.mcp.runtime",
    "MCP_PROMPT_SECTION": "braid_coding_agent.mcp.runtime",
    "TOOL_NAME_PREFIX": "braid_coding_agent.mcp.runtime",
    "McpRuntime": "braid_coding_agent.mcp.runtime",
    "McpServerConnection": "braid_coding_agent.mcp.runtime",
    "McpServerState": "braid_coding_agent.mcp.runtime",
    "McpServerStatus": "braid_coding_agent.mcp.runtime",
    "mcp_tool_name": "braid_coding_agent.mcp.runtime",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "GLOBAL_CONFIG_NAME",
    "HELPER_TOOL_NAMES",
    "MAX_TOOL_DESCRIPTION_CHARS",
    "MAX_TOOL_NAME_LENGTH",
    "MCP_EXTENSION_NAME",
    "MCP_PROMPT_SECTION",
    "PROJECT_CONFIG_DIR",
    "TOOL_NAME_PREFIX",
    "TRANSPORT_NAMES",
    "LoadedMcpConfig",
    "McpOAuthConfig",
    "McpRuntime",
    "McpServerConfig",
    "McpServerConnection",
    "McpServerState",
    "McpServerStatus",
    "McpTransportKind",
    "load_mcp_config",
    "mcp_tool_name",
    "parse_mcp_document",
]
