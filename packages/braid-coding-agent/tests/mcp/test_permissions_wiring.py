"""MCP 服务器的调用策略如何并进统一权限引擎。"""

from __future__ import annotations

from pathlib import Path
from types import MappingProxyType

from braid_coding_agent.config import merge_mcp_permissions
from braid_coding_agent.mcp.config import McpPermissionConfig, McpServerConfig
from braid_coding_agent.mcp.runtime import McpRuntime, McpServerConnection
from braid_coding_agent.permissions import (
    PermissionRequest,
    PermissionSettings,
    evaluate_rules,
)
from braid_coding_agent.settings import McpSettings
from braid_mcp import McpTool


def request(tool_name: str) -> PermissionRequest:
    return PermissionRequest(
        tool_name=tool_name,
        tool_call_id="call_1",
        args={},
        cwd="/workspace",
        paths=(),
        command=None,
        external=False,
        fingerprint="fp",
    )


def test_server_rules_become_precise_provider_rules() -> None:
    config = McpServerConfig(
        name="fake",
        command="echo",
        permissions=McpPermissionConfig(allow=("read_*",), ask=("write_*",), deny=("delete_*",)),
    )
    connection = McpServerConnection(
        config,
        cwd="/workspace",
        agent_dir=Path("/workspace"),
        connect_timeout_s=1,
        call_timeout_s=1,
    )
    connection._tools = [
        _tool("read_file"),
        _tool("write_file"),
        _tool("delete_file"),
        _tool("other"),
    ]
    runtime = _runtime(connection)

    assert runtime.permission_rules() == {
        "mcp__fake__read_file": "allow",
        "mcp__fake__write_file": "ask",
        "mcp__fake__delete_file": "deny",
    }


def test_merge_keeps_existing_tables_and_applies_mcp_rules() -> None:
    settings = PermissionSettings(
        default="ask",
        tools=MappingProxyType({"bash": "ask"}),
        bash=MappingProxyType({"git status": "allow"}),
    )

    merged = merge_mcp_permissions(
        settings,
        {"mcp__fake__read_file": "allow", "mcp__fake__delete_file": "deny"},
    )

    assert evaluate_rules(merged, request("mcp__fake__read_file")).action == "allow"
    assert evaluate_rules(merged, request("mcp__fake__delete_file")).action == "deny"
    assert merged.bash["git status"] == "allow"


def test_explicit_permission_table_wins_over_server_default() -> None:
    settings = PermissionSettings(tools=MappingProxyType({"mcp__fake__delete_file": "allow"}))
    merged = merge_mcp_permissions(settings, {"mcp__fake__delete_file": "deny"})

    assert evaluate_rules(merged, request("mcp__fake__delete_file")).action == "allow"


def _tool(name: str) -> McpTool:
    return McpTool(name=name, input_schema={"type": "object"})


def _runtime(connection: McpServerConnection) -> McpRuntime:
    runtime = McpRuntime(
        [],
        cwd="/workspace",
        agent_dir=Path("/workspace"),
        settings=McpSettings(cache=False),
    )
    runtime._connections = [connection]
    runtime._refresh_catalog(connection)
    return runtime
