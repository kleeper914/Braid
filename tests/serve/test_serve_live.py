"""HTTP 服务：真实端点实测（DeepSeek ``deepseek-flash``）。

会花真钱，默认被 ``-m "not network"`` 排除。运行方式::

    uv run --env-file .env pytest tests/serve/test_serve_live.py -m network -q -s

**请求预算：2 次**（一次异步发送、一次 ``wait=true`` 的阻塞发送）。两次都要求一句
话回答，``--max-tokens 200``，不给工具（``--tools ""``），因此单次花费有上界，
也不会因为模型自己决定调工具而多出请求。

离线用例已经覆盖协议形状、SSE 补发、401、会话持久化与 abort；这里要证明三件只有
真实端点才能证明的事：

1. **服务端的 HTTP 路径能把真实模型跑完**：SDK 收到 ``agent_settled``，助手文本非空；
2. **用量真的回传到客户端**：``state.usage.output`` 与 ``state.context.tokens`` 大于 0；
3. **会话文件在服务停止后仍可读**：同一个文件能被 ``SessionManager`` 打开。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from _serve_process import ServeProcess

from braid_coding_agent.sdk import BraidClient
from braid_coding_agent.session import SessionManager

pytestmark = pytest.mark.network

API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"

#: 本文件最多几次模型调用。写死在这里，改动测试时立刻能看出是否超支。
REQUEST_BUDGET = 2

TOKEN = "live-token"


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


def start(session_dir: Path) -> ServeProcess:
    return ServeProcess(
        "--port",
        "0",
        "--model",
        MODEL,
        "--max-tokens",
        "200",
        # 不给工具：实测只验 HTTP 路径与会话行为，工具往返会让请求次数随模型变化。
        "--tools",
        "",
        "--no-mcp",
        "--no-context-files",
        "--session-dir",
        str(session_dir),
        token=TOKEN,
    )


def test_live_turn_and_usage_over_http(tmp_path: Path) -> None:
    require_key()
    with start(tmp_path) as server, BraidClient(server.url, token=TOKEN) as client:
        session = client.create_session(name="live")
        result = client.run(session.id, "用一句话说明你收到了这条消息。")
        assert result.settled is True
        assert result.aborted is False
        assert result.text.strip(), "真实端点返回了空文本"

        state = client.state(session.id)
        assert state["usage"]["output"] > 0, state["usage"]
        assert state["context"]["tokens"] > 0, state["context"]
        print(
            f"\n[live] request 1/2 text={result.text.strip()[:60]!r} "
            f"usage={state['usage']} tokens={state['context']['tokens']}"
        )

        # 第二次请求走 wait=true：服务端等 agent_settled 才返回。
        waited = client.send_message(session.id, "再用一句话确认一次。", wait=True)
        assert waited["disposition"] == "completed"
        message = waited["message"]
        assert isinstance(message, dict)
        assert message["role"] == "assistant"
        assert client.state(session.id)["messageCount"] == 5
        path = client.get_session(session.id).path
        print(f"[live] request 2/2 disposition=completed messageCount=5 file={path}")

    # 服务停止后会话文件仍然可读：SessionManager 是唯一的读取方。
    assert path is not None
    manager = SessionManager.open(path)
    try:
        roles = [
            entry.message.role  # type: ignore[union-attr]
            for entry in manager.get_entries()
            if entry.type == "message"
        ]
        assert roles.count("assistant") == 2
    finally:
        manager.release_lock()
