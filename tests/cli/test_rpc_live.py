"""RPC：真实端点实测（DeepSeek ``deepseek-flash``）。

会花真钱，默认被 ``-m "not network"`` 排除。运行方式::

    uv run --env-file .env pytest tests/cli/test_rpc_live.py -m network -q -s

**请求预算：3 次**（两次提问 + 一次被取消的提问）。提问都要求一句话回答，加上
``--max-tokens 200``，每次请求的花费有上界。

离线测试已经覆盖了协议形状、拒绝路径与反压；这里要证明三件只有真实端点才能
证明的事：

1. **长驻进程能连续对话**：第二个 ``prompt`` 的 ``usage.input`` 明显大于第一个，
   说明同一个 RPC 会话把历史带进了下一次请求；
2. **abort 在真实流上生效**：慢回答中途取消，转录里留下 ``stop_reason=aborted``，
   ``agent_settled.aborted`` 为真——这是"响应早于 run"契约的实际用途；
3. **换会话真的换了树**：``new_session`` 之后 ``messageCount`` 回到 1、
   ``sessionId`` 变了，而进程没重启。
"""

from __future__ import annotations

import os

import pytest
from _rpc_process import RpcProcess, assistant_messages, text_of

pytestmark = pytest.mark.network

API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"

#: 一次回答最多几次模型调用。写死在这里，测试写错就立刻失败，不至于烧钱。
REQUEST_BUDGET = 3

#: 真实端点的单条记录等待上限：一句话回答通常几秒内结束。
RECORD_TIMEOUT = 180.0


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


def start() -> RpcProcess:
    return RpcProcess(
        "--model",
        MODEL,
        "--no-session",
        # 实测要的是协议行为，不需要长回答：把每次请求的输出预算压到 200 token。
        "--max-tokens",
        "200",
        # 不给工具：实测只想验证协议与会话行为，工具往返会让请求次数随模型心情变化
        # （第 4 次实测就自己调了一次 read）。工具链路另有 live 用例覆盖。
        "--tools",
        "",
        "--cwd",
        os.getcwd(),
        timeout=RECORD_TIMEOUT,
    )


def wait_settled(rpc: RpcProcess, *, nth: int = 1) -> dict[str, object]:
    settled = [record for record in rpc.records if record.get("type") == "agent_settled"]
    while len(settled) < nth:
        record = rpc.read()
        if record.get("type") == "agent_settled":
            settled.append(record)
    return settled[nth - 1]


def test_rpc_session_over_a_real_endpoint() -> None:
    require_key()
    rpc = start()
    try:
        # ---- 0 次请求：状态查询给出真实模型与初始消息数
        rpc.send({"id": "s0", "type": "get_state"})
        state0 = rpc.read_until(lambda record: record.get("id") == "s0")
        assert state0["data"]["model"]["provider"] == "deepseek"
        assert state0["data"]["model"]["id"] == "deepseek-flash"
        assert state0["data"]["messageCount"] == 1
        assert state0["data"]["isStreaming"] is False

        # ---- 第 1 次请求
        rpc.send(
            {
                "id": "p1",
                "type": "prompt",
                "message": "用一句话回答：你现在通过哪种协议和客户端通信？",
            }
        )
        assert wait_settled(rpc)["aborted"] is False
        first = assistant_messages(rpc.records)[-1]
        answer1 = text_of(first)
        assert answer1.strip()
        assert first["provider"] == "deepseek"
        assert first["stopReason"] == "stop"
        usage1 = first["usage"]["input"]
        assert usage1 > 0

        # ---- 0 次请求：转录形状（system 打头，user 紧随，assistant 收尾）
        rpc.send({"id": "m", "type": "get_messages"})
        messages = rpc.read_until(lambda record: record.get("id") == "m")["data"]["messages"]
        assert [message["role"] for message in messages] == ["system", "user", "assistant"]
        assert text_of(messages[-1]) == answer1

        # ---- 0 次请求：思考级别按模型目录声明的档位钳制（deepseek-flash 只收 low/high/max）
        rpc.send({"id": "t", "type": "set_thinking_level", "level": "xhigh"})
        assert rpc.read_until(lambda record: record.get("id") == "t")["success"] is True
        rpc.send({"id": "s1", "type": "get_state"})
        assert (
            rpc.read_until(lambda record: record.get("id") == "s1")["data"]["thinkingLevel"]
            == "max"
        )

        # ---- 第 2 次请求：同一个进程里历史被带进上下文
        rpc.send({"id": "p2", "type": "prompt", "message": "把你上一句回答原样复述一遍。"})
        assert wait_settled(rpc, nth=2)["aborted"] is False
        second = assistant_messages(rpc.records)[-1]
        usage2 = second["usage"]["input"]
        assert usage2 > usage1, f"第二次请求没有带上历史：input {usage1} → {usage2}"
        assert text_of(second).strip()

        # ---- 第 3 次请求：慢回答中途取消
        rpc.send({"id": "p3", "type": "prompt", "message": "写一段大约三百字的产品说明。"})
        rpc.read_until(
            lambda record: (
                record.get("type") == "message_update"
                and record["assistantMessageEvent"]["type"] == "text_delta"
            )
        )
        rpc.send({"id": "a", "type": "abort"})
        assert rpc.read_until(lambda record: record.get("id") == "a")["success"] is True
        settled3 = wait_settled(rpc, nth=3)
        aborted = assistant_messages(rpc.records)[-1]
        assert settled3["aborted"] is True
        assert aborted["stopReason"] == "aborted"

        # ---- 0 次请求：换会话，进程不重启
        rpc.send({"id": "n", "type": "new_session"})
        assert rpc.read_until(lambda record: record.get("id") == "n")["data"] == {
            "cancelled": False
        }
        rpc.send({"id": "s2", "type": "get_state"})
        fresh = rpc.read_until(lambda record: record.get("id") == "s2")["data"]
        assert fresh["messageCount"] == 1
        assert fresh["sessionId"] != state0["data"]["sessionId"]
    finally:
        code = rpc.close()

    assert code == 0
    # 预算校验：三次提问各一次请求，取消的那次也只算一次。
    assert len(assistant_messages(rpc.records)) <= REQUEST_BUDGET
    assert rpc.stderr == []

    # 实测证据（-s 才看得到）：数字比断言更能说明"到底发了什么"。
    print(f"\n[live] 模型 {MODEL}，请求数 {len(assistant_messages(rpc.records))}/{REQUEST_BUDGET}")
    print(f"[live] usage.input：{usage1} -> {usage2}（第二次带上历史）")
    print(f"[live] 回答 1：{answer1!r}")
    print(f"[live] 回答 2：{text_of(second)!r}")
    print(f"[live] 取消的那次：{aborted['stopReason']}，已收到 {len(text_of(aborted))} 字")
    print(f"[live] 事件总数 {len(rpc.records)}，最后一条 {rpc.records[-1]['type']}")
    print(f"[live] sessionId：{state0['data']['sessionId']} -> {fresh['sessionId']}")
