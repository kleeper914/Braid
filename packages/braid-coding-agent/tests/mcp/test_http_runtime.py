"""HTTP 传输接进运行时之后的契约：注册、调用、工具表变化、鉴权失败。

传输本身的线格式由 ``packages/braid-mcp/tests/test_http_transport.py`` 覆盖。这里
只回答产品层的问题：远程服务器的工具能不能被模型看到、``list_changed`` 之后注册表
跟不跟得上、没授权时错误文本有没有告诉用户下一步做什么。
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path

from http_server import McpHttpServer

from braid_agent import Agent, AgentTool, AgentToolResult
from braid_ai import FakeClock, FauxProvider, Model, ModelCost, Models
from braid_coding_agent.extensions import ExtensionRunner
from braid_coding_agent.mcp import McpOAuthConfig, McpRuntime, McpServerConfig
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager
from braid_coding_agent.settings import McpSettings
from braid_mcp import (
    AuthorizationServerMetadata,
    ClientRegistration,
    StoredAuthorization,
    TokenSet,
    token_store,
)

T0 = 1_760_000_000_000
FAUX_MODEL = Model(
    id="faux-1",
    name="Faux",
    api="openai-completions",
    provider="faux",
    base_url="http://localhost",
    reasoning=False,
    input=["text"],
    cost=ModelCost(),
    context_window=128_000,
    max_tokens=4_096,
)


def http_config(server: McpHttpServer, **overrides: object) -> McpServerConfig:
    values: dict[str, object] = {
        "name": "remote",
        "transport": "http",
        "url": server.url,
        "timeout_s": 5.0,
    }
    values.update(overrides)
    return McpServerConfig(**values)  # type: ignore[arg-type]


async def start_runtime(
    workdir: Path, config: McpServerConfig
) -> tuple[McpRuntime, ExtensionRunner]:
    runtime = McpRuntime(
        [config], cwd=str(workdir), agent_dir=workdir, settings=McpSettings(loading="eager")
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


async def call(tool: AgentTool, arguments: dict[str, object]) -> AgentToolResult:
    async def ignore_update(result: AgentToolResult) -> None:
        del result

    return await tool.execute("call_1", arguments, None, ignore_update)  # type: ignore[arg-type]


async def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


def build_session(workdir: Path, runner: ExtensionRunner) -> AgentSession:
    """一个接在 faux 上的会话，工具集来自扩展容器——与 CLI 的装配同形。"""
    clock = FakeClock(now=T0, monotonic=0)
    faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(FAUX_MODEL,))
    models = Models(auth=None)
    models.set_provider(faux)
    agent = Agent(
        stream_fn=models.stream,
        model=FAUX_MODEL,
        clock=clock,
        convert_to_llm=convert_to_llm,
    )
    builder = PromptBuilder(
        cwd=str(workdir), tools=[], tool_snippets={}, tool_guidelines={}, clock=clock
    )
    return AgentSession(
        agent=agent,
        session=SessionManager.in_memory(str(workdir), clock=clock),
        models=models,
        prompt_builder=builder,
        clock=clock,
        extensions=runner,
    )


async def test_remote_tools_are_registered_and_callable(workdir: Path) -> None:
    with McpHttpServer() as server:
        runtime, runner = await start_runtime(workdir, http_config(server))
        try:
            assert [tool.name for tool in runner.tools()] == runtime.tool_names()
            assert runtime.statuses()[0].transport == "http"
            result = await call(tool_by_name(runner, "mcp__remote__add"), {"a": 20, "b": 22})
            assert result.is_error is False
            text = result.content[0].text  # type: ignore[union-attr]
            assert '<untrusted-content source="mcp:remote/add">' in text
            assert "\n42\n" in text
            assert result.details == {"server": "remote", "tool": "add"}
        finally:
            await runtime.close()


async def test_list_changed_refreshes_registered_tools(workdir: Path) -> None:
    with McpHttpServer() as server:
        runtime, runner = await start_runtime(workdir, http_config(server))
        try:
            assert await wait_until(server.listen_opened.is_set)
            server.add_tool(
                {
                    "name": "later",
                    "description": "后加的工具",
                    "inputSchema": {"type": "object", "properties": {}},
                }
            )
            server.push({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            assert await wait_until(lambda: "mcp__remote__later" in runtime.tool_names())
            assert "mcp__remote__later" in [tool.name for tool in runner.tools()]
        finally:
            await runtime.close()


async def test_expired_session_reconnects_and_retries(workdir: Path) -> None:
    """远端回收会话是正常运维动作：调用应当重连一次后成功，而不是失败。"""
    with McpHttpServer() as server:
        runtime, runner = await start_runtime(workdir, http_config(server))
        try:
            tool = tool_by_name(runner, "mcp__remote__add")
            first = await call(tool, {"a": 1, "b": 2})
            assert first.is_error is False

            server.drop_sessions()
            second = await call(tool, {"a": 3, "b": 4})
            assert second.is_error is False
            text = second.content[0].text  # type: ignore[union-attr]
            assert "\n7\n" in text
            assert len(server.calls("initialize")) == 2
        finally:
            await runtime.close()


async def test_oauth_token_from_the_store_is_used(workdir: Path) -> None:
    """``braid mcp login`` 写下的令牌会被连接直接使用（Authorization: Bearer）。"""
    with McpHttpServer(require_auth="good-token") as server:
        store = token_store(workdir)
        store.save(
            "remote",
            StoredAuthorization(
                metadata=AuthorizationServerMetadata(
                    issuer="https://as.example.com",
                    authorization_endpoint="https://as.example.com/authorize",
                    token_endpoint="https://as.example.com/token",
                ),
                client=ClientRegistration(client_id="client-1"),
                tokens=TokenSet(access_token="good-token"),
                resource=server.url,
            ),
        )
        runtime, runner = await start_runtime(workdir, http_config(server, oauth=McpOAuthConfig()))
        try:
            assert runtime.statuses()[0].state == "ready"
            result = await call(tool_by_name(runner, "mcp__remote__add"), {"a": 2, "b": 3})
            assert result.is_error is False
            assert "\n5\n" in result.content[0].text  # type: ignore[union-attr]
        finally:
            await runtime.close()


async def test_missing_oauth_token_explains_the_next_step(workdir: Path) -> None:
    with McpHttpServer(require_auth="good-token") as server:
        config = http_config(server, oauth=McpOAuthConfig())
        runtime = McpRuntime(
            [config], cwd=str(workdir), agent_dir=workdir, settings=McpSettings(loading="eager")
        )
        await runtime.connect()
        try:
            status = runtime.statuses()[0]
            assert status.state == "needs_auth"
            assert status.error is not None
            assert "401" in status.error
            assert "braid mcp login" in status.error
        finally:
            await runtime.close()


async def test_session_declares_remote_tools(workdir: Path) -> None:
    with McpHttpServer() as server:
        runtime, runner = await start_runtime(workdir, http_config(server))
        session = build_session(workdir, runner)
        try:
            declared = [tool.name for tool in session.agent.state.tools]
            assert "mcp__remote__add" in declared
            baseline = session.agent.state.messages[0]
            names = [tool.name for tool in baseline.tools_added or []]  # type: ignore[attr-defined]
            assert "mcp__remote__add" in names
        finally:
            await session.dispose()
            await runtime.close()
