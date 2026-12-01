"""MCP 启动缓存：先登记工具元信息，再在后台连接服务器。"""

from __future__ import annotations

import sys
from pathlib import Path

from braid_coding_agent.extensions import ExtensionRunner
from braid_coding_agent.mcp import McpRuntime, McpServerConfig
from braid_coding_agent.mcp.cache import CatalogCache
from braid_coding_agent.mcp.config import McpPermissionConfig
from braid_coding_agent.mcp.tools import HELPER_TOOL_NAMES
from braid_coding_agent.mcp.trust import server_fingerprint
from braid_coding_agent.settings import McpSettings
from braid_mcp import McpTool

FIXTURE = Path(__file__).resolve().parents[4] / "fixtures" / "mcp" / "fake_server.py"


def config(
    name: str = "fake",
    *,
    permissions: McpPermissionConfig | None = None,
) -> McpServerConfig:
    return McpServerConfig(
        name=name,
        command=sys.executable,
        args=(str(FIXTURE),),
        timeout_s=5.0,
        permissions=permissions,
    )


def save_cache(workdir: Path, server: McpServerConfig, tools: list[McpTool]) -> None:
    CatalogCache(workdir).save(
        server.name,
        server_fingerprint(server),
        tools=tools,
        resources=[],
        resource_templates=[],
        prompts=[],
    )


def test_hydrate_cache_exposes_tools_without_starting_server(tmp_path: Path) -> None:
    server = config()
    save_cache(
        tmp_path,
        server,
        [McpTool(name="echo", description="回显", input_schema={"type": "object"})],
    )
    runtime = McpRuntime(
        (server,),
        cwd=str(tmp_path),
        agent_dir=tmp_path,
        settings=McpSettings(loading="eager"),
    )

    hydrated = runtime.hydrate_cache()

    assert hydrated == 1
    status = runtime.statuses()[0]
    assert status.state == "disconnected"
    assert status.cached is True
    assert status.tool_count == 1
    names = runtime.tool_names()
    assert names[0] == "mcp__fake__echo"
    assert set(HELPER_TOOL_NAMES).issubset(names)
    assert runtime.catalog.get("mcp__fake__echo") is not None


async def test_hydrated_catalog_registers_eager_tools_before_connect(tmp_path: Path) -> None:
    server = config()
    save_cache(
        tmp_path,
        server,
        [McpTool(name="echo", description="回显", input_schema={"type": "object"})],
    )
    runtime = McpRuntime(
        (server,),
        cwd=str(tmp_path),
        agent_dir=tmp_path,
        settings=McpSettings(loading="eager"),
    )
    runtime.hydrate_cache()
    runner = ExtensionRunner()

    await runner.load(runtime)

    names = {tool.name for tool in runner.tools()}
    assert "mcp__fake__echo" in names
    assert "mcp_search_tools" in names


def test_cache_fingerprint_mismatch_is_ignored(tmp_path: Path) -> None:
    server = config()
    stale = McpServerConfig(
        name="fake",
        command=sys.executable,
        args=(str(FIXTURE), "--changed"),
        timeout_s=5.0,
    )
    save_cache(
        tmp_path,
        server,
        [McpTool(name="echo", input_schema={"type": "object"})],
    )
    runtime = McpRuntime(
        (stale,),
        cwd=str(tmp_path),
        agent_dir=tmp_path,
    )

    assert runtime.hydrate_cache() == 0
    assert runtime.statuses()[0].cached is False
    assert runtime.catalog.entries == []
    assert "mcp__fake__echo" not in runtime.tool_names()


def test_uncached_server_permission_patterns_are_available_before_connect(
    tmp_path: Path,
) -> None:
    server = config(
        permissions=McpPermissionConfig(allow=("read_*",), deny=("delete_*",)),
    )
    runtime = McpRuntime((server,), cwd=str(tmp_path), agent_dir=tmp_path)

    assert runtime.permission_rules() == {
        "mcp__fake__read_*": "allow",
        "mcp__fake__delete_*": "deny",
    }


async def test_connect_server_only_starts_named_server(tmp_path: Path) -> None:
    good = config("good")
    bad = McpServerConfig(name="bad", command="/definitely/missing", timeout_s=1.0)
    runtime = McpRuntime((good, bad), cwd=str(tmp_path), agent_dir=tmp_path)

    try:
        status = await runtime.connect_server("good")
        assert status.state == "ready"
        states = {item.name: item.state for item in runtime.statuses()}
        assert states == {"good": "ready", "bad": "disconnected"}
    finally:
        await runtime.close()
