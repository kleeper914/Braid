"""能力发现、延迟加载与提示词目录。

这些用例跑真实子进程 ``fixtures/mcp/fake_server.py``：``FAKE_MCP_FULL=1`` 时它
声明 resources 与 prompts，默认模式只有 tools。被测的是运行时把三种能力接成
模型可见接口的完整链路，包含二进制资源落盘与延迟加载后的工具注册。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from braid_agent import AgentTool, AgentToolResult
from braid_ai import TextContent
from braid_ai.cancel import CancelToken
from braid_coding_agent.extensions import (
    BeforeAgentStartEvent,
    ExtensionRunner,
)
from braid_coding_agent.mcp import McpRuntime, McpServerConfig
from braid_coding_agent.mcp.config import McpToolConfig
from braid_coding_agent.settings import McpSettings

FIXTURE = Path(__file__).resolve().parents[4] / "fixtures" / "mcp" / "fake_server.py"


def server_config(workdir: Path, **env: str) -> McpServerConfig:
    return McpServerConfig(
        name="fake",
        command=sys.executable,
        args=(str(FIXTURE),),
        env=dict(env),
        timeout_s=5.0,
    )


async def start_runtime(
    workdir: Path,
    config: McpServerConfig | None = None,
    *,
    settings: McpSettings | None = None,
) -> tuple[McpRuntime, ExtensionRunner]:
    runtime = McpRuntime(
        (config or server_config(workdir),),
        cwd=str(workdir),
        agent_dir=workdir,
        settings=settings or McpSettings(loading="eager"),
    )
    await runtime.connect()
    runner = ExtensionRunner()
    await runner.load(runtime)
    return runtime, runner


def tool_by_name(runner: ExtensionRunner, name: str) -> AgentTool:
    for tool in runner.tools():
        if tool.name == name:
            return tool
    raise AssertionError(f"没有注册 {name}，实际有 {[tool.name for tool in runner.tools()]}")


async def ignore_update(result: AgentToolResult) -> None:
    del result


async def call(
    tool: AgentTool, arguments: dict[str, object], signal: CancelToken | None = None
) -> AgentToolResult:
    return await tool.execute("call_1", arguments, signal, ignore_update)  # type: ignore[arg-type]


def text_of(result: AgentToolResult) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


def saved_path(text: str) -> Path:
    marker = "saved to "
    index = text.index(marker)
    start = index + len(marker)
    end = start
    while end < len(text) and text[end] not in "\n] ":
        end += 1
    return Path(text[start:end])


async def test_full_server_discovers_resources_templates_and_prompts(
    workdir: Path,
) -> None:
    runtime, _ = await start_runtime(workdir, server_config(workdir, FAKE_MCP_FULL="1"))
    try:
        status = runtime.statuses()[0]
        assert status.state == "ready"
        assert status.resource_count == 2
        assert status.prompt_count == 1
        connection = runtime.connection("fake")
        assert [template.uri_template for template in connection.resource_templates] == [
            "file:///demo/{name}.txt"
        ]
        assert [prompt.name for prompt in connection.prompts] == ["review"]
    finally:
        await runtime.close()


async def test_resource_and_prompt_helpers(workdir: Path) -> None:
    runtime, runner = await start_runtime(workdir, server_config(workdir, FAKE_MCP_FULL="1"))
    try:
        listing = await call(tool_by_name(runner, "mcp_list_resources"), {})
        listing_text = text_of(listing)
        assert "file:///demo/readme.txt" in listing_text
        assert "file:///demo/blob.bin" in listing_text
        assert "file:///demo/{name}.txt" in listing_text

        text_result = await call(
            tool_by_name(runner, "mcp_read_resource"),
            {"server": "fake", "uri": "file:///demo/readme.txt"},
        )
        text_body = text_of(text_result)
        assert "资源正文：file:///demo/readme.txt" in text_body
        assert '<untrusted-content source="mcp:fake/file:///demo/readme.txt">' in text_body

        binary_result = await call(
            tool_by_name(runner, "mcp_read_resource"),
            {"server": "fake", "uri": "file:///demo/blob.bin"},
        )
        binary_text = text_of(binary_result)
        assert "saved to" in binary_text
        blob = saved_path(binary_text)
        assert blob.read_bytes() == bytes(range(64))

        prompts = await call(tool_by_name(runner, "mcp_list_prompts"), {})
        assert "review" in text_of(prompts)
        assert "target*" in text_of(prompts)

        prompt = await call(
            tool_by_name(runner, "mcp_get_prompt"),
            {"server": "fake", "name": "review", "arguments": {"target": "src/app.py"}},
        )
        prompt_text = text_of(prompt)
        assert "[user]" in prompt_text
        assert "请评审：src/app.py" in prompt_text
    finally:
        await runtime.close()


async def test_lazy_tools_are_hidden_until_loaded(workdir: Path) -> None:
    runtime, runner = await start_runtime(workdir, settings=McpSettings(loading="lazy"))
    try:
        names = {tool.name for tool in runner.tools()}
        assert "mcp__fake__echo" not in names
        assert "mcp_search_tools" in names
        assert "mcp_load_tool" in names
        assert runtime.loaded_tools == frozenset()

        search = await call(tool_by_name(runner, "mcp_search_tools"), {"query": "echo"})
        search_text = text_of(search)
        assert "mcp__fake__echo [lazy]" in search_text

        loaded = await call(tool_by_name(runner, "mcp_load_tool"), {"name": "mcp__fake__echo"})
        payload = json.loads(text_of(loaded))
        assert payload["inputSchema"]["required"] == ["text"]
        assert "mcp__fake__echo" in {tool.name for tool in runner.tools()}
        assert runtime.loaded_tools == frozenset({"mcp__fake__echo"})

        result = await call(tool_by_name(runner, "mcp__fake__echo"), {"text": "延迟加载"})
        assert "延迟加载" in text_of(result)
    finally:
        await runtime.close()


async def test_unknown_tool_load_is_an_error_result(workdir: Path) -> None:
    runtime, runner = await start_runtime(workdir, settings=McpSettings(loading="lazy"))
    try:
        result = await call(tool_by_name(runner, "mcp_load_tool"), {"name": "mcp__fake__missing"})
        assert result.is_error is True
        assert "未知 MCP 工具" in text_of(result)
    finally:
        await runtime.close()


async def test_per_tool_eager_and_disabled(workdir: Path) -> None:
    config = server_config(workdir)
    config.tool_settings = {
        "echo": McpToolConfig(eager=True),
        "add": McpToolConfig(enabled=False),
    }
    runtime, runner = await start_runtime(workdir, config, settings=McpSettings(loading="lazy"))
    try:
        names = {tool.name for tool in runner.tools()}
        assert "mcp__fake__echo" in names
        assert "mcp__fake__add" not in names
        assert runtime.catalog.get("mcp__fake__add") is None
        assert "mcp__fake__add" not in {entry.provider_name for entry in runtime.catalog.entries}
    finally:
        await runtime.close()


async def test_prompt_section_lists_lazy_tools_and_instructions(workdir: Path) -> None:
    runtime, runner = await start_runtime(
        workdir, settings=McpSettings(loading="lazy", tool_token_budget=10_000)
    )
    try:
        result = await runner.emit_before_agent_start(BeforeAgentStartEvent())
        section = result.sections["mcp"]
        assert section.startswith("<mcp>")
        assert "这是一个测试服务端。" in section
        assert "mcp__fake__echo: 原样回显文本" in section
        assert "mcp_search_tools" in section
    finally:
        await runtime.close()


async def test_prompt_section_respects_token_budget(workdir: Path) -> None:
    runtime, runner = await start_runtime(
        workdir, settings=McpSettings(loading="lazy", tool_token_budget=3)
    )
    try:
        result = await runner.emit_before_agent_start(BeforeAgentStartEvent())
        section = result.sections["mcp"]
        assert "mcp__fake__echo" not in section
        assert "另有 4 个工具，用 mcp_search_tools 搜索" in section
    finally:
        await runtime.close()


async def test_cache_is_written_after_discovery(workdir: Path) -> None:
    runtime, _ = await start_runtime(workdir, server_config(workdir, FAKE_MCP_FULL="1"))
    try:
        cached = runtime.cached_server("fake")
        assert cached is not None
        assert cached.tool_names == ["echo", "add", "fail_tool", "hang"]
        assert cached.prompt_names == ["review"]
        payload = json.loads((workdir / "mcp_cache.json").read_text(encoding="utf-8"))
        assert payload["version"] == 1
        assert "fake" in payload["servers"]
    finally:
        await runtime.close()


async def test_disable_stays_disabled_until_enable(workdir: Path) -> None:
    runtime, runner = await start_runtime(workdir)
    try:
        await runtime.disable("fake")
        status = runtime.statuses()[0]
        assert status.state == "disabled"
        assert "mcp__fake__echo" not in {tool.name for tool in runner.tools()}

        await runtime.connect()
        assert runtime.statuses()[0].state == "disabled"

        await runtime.enable("fake")
        assert runtime.statuses()[0].state == "ready"
        assert "mcp__fake__echo" in {tool.name for tool in runner.tools()}
    finally:
        await runtime.close()
