"""``braid mcp`` 子命令：添加、查看、删除与参数校验。"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from braid_coding_agent.commands import CommandError
from braid_coding_agent.commands.mcp import run
from braid_coding_agent.mcp.cache import CatalogCache
from braid_coding_agent.mcp.config_store import read_document
from braid_mcp import McpTool


async def invoke(argv: list[str], workdir: Path) -> str:
    out = io.StringIO()
    await run(argv, agent_dir=workdir / "home", cwd=str(workdir), out=out)
    return out.getvalue()


async def test_add_stdio_server_writes_the_entry(workdir: Path) -> None:
    text = await invoke(
        [
            "add",
            "filesystem",
            "--command",
            "npx",
            "--arg",
            "-y",
            "--arg",
            "@modelcontextprotocol/server-filesystem",
            "--env",
            "ROOT=.",
            "--trusted",
        ],
        workdir,
    )

    assert "已添加" in text
    document = read_document(workdir / "home" / "mcp.json")
    entry = document["mcpServers"]["filesystem"]
    assert entry["type"] == "stdio"
    assert entry["command"] == "npx"
    assert entry["args"] == ["-y", "@modelcontextprotocol/server-filesystem"]
    assert entry["env"] == {"ROOT": "."}
    assert entry["trusted"] is True


async def test_trailing_command_is_shorthand_for_command_and_args(workdir: Path) -> None:
    await invoke(
        ["add", "fs", "--", "npx", "-y", "server"],
        workdir,
    )
    entry = read_document(workdir / "home" / "mcp.json")["mcpServers"]["fs"]
    assert entry["command"] == "npx"
    assert entry["args"] == ["-y", "server"]


async def test_add_remote_server_supports_headers_oauth_and_project_scope(
    workdir: Path,
) -> None:
    await invoke(
        [
            "add",
            "tracker",
            "--url",
            "https://mcp.example.com/mcp",
            "--header",
            "X-Tenant: acme",
            "--oauth",
            "--oauth-scope",
            "issues.read",
            "--scope",
            "project",
            "--loading",
            "eager",
            "--allow",
            "get_*",
            "--deny",
            "delete_*",
            "--eager-tool",
            "get_issue",
            "--disable-tool",
            "merge_pull_request",
        ],
        workdir,
    )

    document = read_document(workdir / ".braid" / "mcp.json")
    entry = document["mcpServers"]["tracker"]
    assert entry["type"] == "http"
    assert entry["url"] == "https://mcp.example.com/mcp"
    assert entry["headers"] == {"X-Tenant": "acme"}
    assert entry["oauth"] == {"scopes": ["issues.read"]}
    assert entry["loading"] == "eager"
    assert entry["permissions"] == {"allow": ["get_*"], "deny": ["delete_*"]}
    assert entry["tools"] == {
        "get_issue": {"eager": True},
        "merge_pull_request": {"enabled": False},
    }


async def test_duplicate_requires_force(workdir: Path) -> None:
    await invoke(["add", "a", "--command", "one"], workdir)
    with pytest.raises(CommandError, match="--force"):
        await invoke(["add", "a", "--command", "two"], workdir)

    await invoke(["add", "a", "--command", "two", "--force"], workdir)
    entry = read_document(workdir / "home" / "mcp.json")["mcpServers"]["a"]
    assert entry["command"] == "two"


async def test_command_and_url_are_mutually_exclusive(workdir: Path) -> None:
    with pytest.raises(CommandError, match="只能给一个"):
        await invoke(
            [
                "add",
                "bad",
                "--command",
                "npx",
                "--url",
                "https://example.com/mcp",
            ],
            workdir,
        )


async def test_ws_requires_ws_scheme(workdir: Path) -> None:
    with pytest.raises(CommandError, match="ws"):
        await invoke(
            ["add", "bad", "--transport", "ws", "--url", "https://example.com/mcp"],
            workdir,
        )


async def test_list_get_and_remove(workdir: Path) -> None:
    await invoke(["add", "filesystem", "--command", "npx"], workdir)
    cache = CatalogCache(workdir / "home")
    from braid_coding_agent.mcp.config import load_mcp_config
    from braid_coding_agent.mcp.trust import server_fingerprint

    loaded = load_mcp_config(workdir / "home", str(workdir))
    cache.save(
        "filesystem",
        server_fingerprint(loaded.servers["filesystem"]),
        tools=[McpTool(name="read_file", description="读取文件", input_schema={})],
        resources=[],
        resource_templates=[],
        prompts=[],
    )

    listing = await invoke(["list"], workdir)
    assert "filesystem" in listing
    assert "stdio" in listing
    assert "read_file" in listing

    detail = await invoke(["get", "filesystem"], workdir)
    assert "read_file" in detail
    assert "npx" in detail

    removed = await invoke(["remove", "filesystem"], workdir)
    assert "已删除" in removed
    assert read_document(workdir / "home" / "mcp.json")["mcpServers"] == {}
    assert cache.load() == {}


async def test_get_unknown_server_is_an_error(workdir: Path) -> None:
    with pytest.raises(CommandError, match="未知 MCP 服务器"):
        await invoke(["get", "missing"], workdir)


async def test_login_rejects_a_stdio_server(workdir: Path) -> None:
    await invoke(["add", "fs", "--command", "npx"], workdir)
    with pytest.raises(CommandError, match="不需要 OAuth"):
        await invoke(["login", "fs"], workdir)


async def test_logout_reports_missing_token(workdir: Path) -> None:
    text = await invoke(["logout", "fs"], workdir)
    assert "没有保存过令牌" in text
