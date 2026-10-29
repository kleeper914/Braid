"""S19 测试：StdioTransport（真实子进程 + fixture 服务端）。

覆盖 PLAN S19 契约的进程侧：一行一个 JSON 的 framing、stderr 截留、进程崩溃
时等待中请求收到错误、坏行容错、close 的退让链（stdin → SIGTERM → SIGKILL，
含孙进程的进程组清理）。
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from pathlib import Path

import pytest

from pi_mcp import (
    McpClient,
    McpClientOptions,
    McpConnectionClosedError,
    StdioTransport,
    StdioTransportOptions,
)

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "mcp"
FAKE_SERVER = FIXTURES / "fake_server.py"
STUBBORN_SERVER = FIXTURES / "stubborn_server.py"
GARBAGE_SERVER = FIXTURES / "garbage_server.py"


def make_transport(fixture: Path, **overrides: object) -> StdioTransport:
    options = StdioTransportOptions(command=sys.executable, args=[str(fixture)])
    for key, value in overrides.items():
        setattr(options, key, value)
    return StdioTransport(options)


class TestStdioRoundtrip:
    async def test_connect_list_call_and_close(self) -> None:
        stderr_chunks: list[str] = []
        transport = make_transport(FAKE_SERVER, on_stderr=stderr_chunks.append)
        client = McpClient(McpClientOptions(name="stdio-test", version="1.0.0"))
        result = await client.connect(transport)
        assert result.server_info is not None
        assert result.server_info.name == "fake-mcp-server"
        tools = await client.list_tools()
        assert [tool.name for tool in tools] == ["echo", "add", "fail_tool", "hang"]
        call = await client.call_tool("echo", {"text": "hello"})
        assert call.content[0].text == "hello"  # type: ignore[union-attr]
        assert isinstance(transport.pid, int)
        # stderr 截留：服务端启动横幅可见（不截留的话这里只能看到超时）。
        await asyncio.sleep(0.05)
        assert "fake mcp server ready" in "".join(stderr_chunks)
        assert "fake mcp server ready" in transport.stderr
        await client.close()
        assert client.connection_state == "closed"
        # close 后 pid 归 None：进程已经退出。
        await asyncio.sleep(0)
        assert transport.pid is None

    async def test_tool_error_result_is_not_an_exception(self) -> None:
        transport = make_transport(FAKE_SERVER)
        client = McpClient(McpClientOptions(name="stdio-test", version="1.0.0"))
        await client.connect(transport)
        result = await client.call_tool("fail_tool")
        assert result.is_error is True
        assert "工具内部失败" in result.content[0].text  # type: ignore[union-attr]
        await client.close()

    async def test_unknown_method_yields_json_rpc_error(self) -> None:
        transport = make_transport(FAKE_SERVER)
        client = McpClient(McpClientOptions(name="stdio-test", version="1.0.0"))
        await client.connect(transport)
        from pi_mcp import McpError

        with pytest.raises(McpError, match="not found"):
            await client.request("resources/list")
        await client.close()

    async def test_close_twice_is_safe(self) -> None:
        transport = make_transport(FAKE_SERVER)
        client = McpClient(McpClientOptions(name="stdio-test", version="1.0.0"))
        await client.connect(transport)
        await client.close()
        await transport.close()  # 幂等：第二次是无操作。
        assert client.connection_state == "closed"


class TestStdioFailures:
    async def test_process_crash_rejects_pending(self) -> None:
        # FAKE_MCP_EXIT_ON_CALL=hang：服务端在收到 hang 调用时直接退出。
        transport = make_transport(FAKE_SERVER, env={"FAKE_MCP_EXIT_ON_CALL": "hang"})
        client = McpClient(McpClientOptions(name="stdio-test", version="1.0.0"))
        await client.connect(transport)
        pending = asyncio.ensure_future(client.call_tool("hang"))
        with pytest.raises(McpConnectionClosedError):
            await pending
        assert client.connection_state == "closed"
        await client.close()

    async def test_command_must_exist(self) -> None:
        transport = StdioTransportOptions(command="/no/such/binary")
        client = McpClient(McpClientOptions(name="stdio-test", version="1.0.0"))
        with pytest.raises(FileNotFoundError):
            await client.connect(StdioTransport(transport))
        assert client.connection_state == "closed"

    async def test_garbage_line_reported_connection_survives(self) -> None:
        transport = make_transport(GARBAGE_SERVER)
        client = McpClient(McpClientOptions(name="stdio-test", version="1.0.0"))
        errors: list[Exception] = []
        client.on_error(errors.append)
        await client.connect(transport)
        assert any("invalid JSON" in str(error) for error in errors)
        # 坏行没有杀死连接：后续请求照常。
        await client.ping()
        await client.close()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX 进程组语义")
    async def test_stubborn_server_killed_with_grandchild(self) -> None:
        transport = make_transport(STUBBORN_SERVER, close_timeout_ms=100)
        client = McpClient(McpClientOptions(name="stdio-test", version="1.0.0"))
        await client.connect(transport)
        # 从 stderr 里拿到孙进程 pid（fixture 打印 "grandchild <pid>"）。
        grandchild: int | None = None
        for _ in range(100):
            if "grandchild " in transport.stderr:
                grandchild = int(transport.stderr.split("grandchild ")[1].split()[0])
                break
            await asyncio.sleep(0.02)
        assert grandchild is not None

        started_at = asyncio.get_running_loop().time()
        await client.close()
        elapsed = asyncio.get_running_loop().time() - started_at
        # 退让链总时长受 close_timeout_ms 约束，不能无限等。
        assert elapsed < 5.0
        # 孙进程也被清掉了：SIGKILL 落在整个进程组上。
        alive = True
        for _ in range(50):
            try:
                os.kill(grandchild, 0)
                await asyncio.sleep(0.02)
            except ProcessLookupError:
                alive = False
                break
        assert not alive, "无视关闭的孙进程没有被进程组清理带走"

    async def test_request_after_transport_dead_fails_fast(self) -> None:
        transport = make_transport(FAKE_SERVER)
        client = McpClient(McpClientOptions(name="stdio-test", version="1.0.0"))
        await client.connect(transport)
        await client.close()
        with pytest.raises(McpConnectionClosedError):
            await client.ping()
        # 直接对已死的传输 send 也要干净地失败。
        transport2 = make_transport(FAKE_SERVER)
        await transport2.start()
        await transport2.close()
        with pytest.raises(McpConnectionClosedError):
            await transport2.send({"jsonrpc": "2.0", "method": "ping"})


def test_signal_constants_available() -> None:
    # Windows 之外的平台上进程组信号可用；这条固定依赖，防手滑改成 raise 空操作。
    assert signal.SIGKILL is not None or sys.platform == "win32"
