"""异步 SDK 对着真服务跑一轮。

同步与异步客户端共享同一套 wire 约定，但 I/O 形状不同：``run`` 走 ``async for``，
事件流要显式 ``aclose``。这里验的是"两个客户端给出的结果一致"。
"""

from __future__ import annotations

import pytest
from _serve_process import ServeProcess

from braid_coding_agent.sdk import AsyncBraidClient


async def test_async_client_runs_a_turn(server: ServeProcess) -> None:
    async with AsyncBraidClient(server.url, token="test-token") as client:
        session = await client.create_session(name="异步")
        seen: list[str] = []
        result = await client.run(session.id, "你好", on_event=lambda e: seen.append(e.type))
        assert result.settled is True
        assert result.text == "你好！我是 Braid 的 faux 模型。"
        # ready 是传输层的第一帧，不交给 on_event。
        assert seen[0] == "agent_start"
        assert seen[-1] == "agent_settled"

        state = await client.state(session.id)
        assert state["sessionId"] == session.id
        assert (await client.list_sessions())[0].id == session.id
        catalog = {f"{item['provider']}/{item['id']}" for item in await client.models()}
        assert "faux/faux-1" in catalog


async def test_async_events_stream_can_be_closed(server: ServeProcess) -> None:
    async with AsyncBraidClient(server.url, token="test-token") as client:
        session = await client.create_session()
        stream = await client.events(session.id)
        try:
            events = stream.__aiter__()
            ready = await events.__anext__()
            assert ready.type == "ready"
        finally:
            await stream.aclose()


async def test_async_client_reports_api_errors(server: ServeProcess) -> None:
    from braid_coding_agent.sdk import BraidApiError

    async with AsyncBraidClient(server.url, token="test-token") as client:
        with pytest.raises(BraidApiError) as excinfo:
            await client.get_session("nope")
        assert excinfo.value.status == 404
        assert excinfo.value.code == "not_found"
