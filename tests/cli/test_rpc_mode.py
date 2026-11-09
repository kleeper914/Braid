"""RPC：进程级端到端（faux 离线，真管道）。

进程内测试（``packages/braid-coding-agent/tests/modes/test_rpc.py``）覆盖命令分发与
记录形状；这里只验四件只有**真进程 + 真管道**才能观察到的事：

1. **framing**：一行一条 JSON，stdout 上没有任何别的东西（没有 header、没有日志、
   没有 traceback），大消息与含换行的提示经过 JSON 转义后原样回来；
2. **响应早于 run**：``prompt`` 的响应在 ``agent_start`` 之前到达，所以客户端能在
   同一个连接上继续发 ``abort``；
3. **abort 生效**：慢流中途取消，转录里留下 ``aborted``，``agent_settled.aborted``
   为真，退出码仍是 0；
4. **慢消费者不丢事件**：消费方停读一阵，管道的 64KB 缓冲写满、子进程被反压挂住，
   恢复读取后事件仍然一条不少（这是 stdout 反压唯一能真验的地方）。

关掉 stdin 就是"结束进程"：所有用例都用它收尾，并断言退出码 0。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from _rpc_process import HELLO, ROOT, SLOW, RpcProcess, assistant_messages, text_of, types


def start(*args: str) -> RpcProcess:
    return RpcProcess(
        "--model",
        "faux/faux-1",
        "--script",
        str(HELLO),
        "--no-session",
        *args,
    )


# ------------------------------------------------------------------ framing


def test_get_state_then_shutdown_exits_cleanly() -> None:
    rpc = start()
    try:
        rpc.send({"id": "1", "type": "get_state"})
        response = rpc.read()
    finally:
        code = rpc.close()

    assert code == 0
    assert response["id"] == "1"
    assert response["command"] == "get_state"
    assert response["success"] is True
    assert response["data"]["model"]["id"] == "faux-1"
    assert response["data"]["messageCount"] == 1
    assert rpc.stderr == []


def test_prompt_response_arrives_before_the_events_it_started() -> None:
    rpc = start()
    try:
        rpc.send({"id": "p", "type": "prompt", "message": "你好"})
        settled = rpc.read_until(lambda record: record.get("type") == "agent_settled")
    finally:
        code = rpc.close()

    assert code == 0
    order = types(rpc.records)
    assert order[0] == "response"
    assert order.index("response") < order.index("agent_start")
    assert order[-1] == "agent_settled"
    # 没有会话头：那是单发进程的契约。
    assert "session" not in order
    assert settled["aborted"] is False
    assert text_of(assistant_messages(rpc.records)[-1]) == "你好！我是 Braid 的 faux 模型。"
    assert rpc.records[0]["data"] == {"disposition": "started"}


def test_bad_json_and_unknown_commands_do_not_kill_the_process() -> None:
    rpc = start()
    try:
        rpc.send_raw("随便一段文字\n")
        rpc.send({"id": "u", "type": "teleport"})
        rpc.send({"id": "ok", "type": "get_state"})
        first = rpc.read()
        second = rpc.read()
        third = rpc.read()
    finally:
        code = rpc.close()

    assert code == 0
    assert first["command"] == "parse" and first["success"] is False
    assert second["error"] == "Unknown command: teleport"
    assert third["id"] == "ok" and third["success"] is True


def test_multiline_and_quoted_prompt_round_trips() -> None:
    """换行、引号、反斜杠都必须在单行 JSON 里转义，回来后逐字相等。"""
    message = '第一行\n第二行 "引号" \\反斜杠\\ 和制表符\t。'
    rpc = start()
    try:
        rpc.send({"id": "p", "type": "prompt", "message": message})
        user = rpc.read_until(
            lambda record: (
                record.get("type") == "message_end" and record["message"]["role"] == "user"
            )
        )
        rpc.read_until(lambda record: record.get("type") == "agent_settled")
    finally:
        code = rpc.close()

    assert code == 0
    assert text_of(user["message"]) == message


# ------------------------------------------------------------------ 控制


def test_abort_during_a_slow_stream_reports_aborted() -> None:
    rpc = RpcProcess("--model", "faux/faux-1", "--script", str(SLOW), "--no-session")
    try:
        rpc.send({"id": "p", "type": "prompt", "message": "说一段长话"})
        rpc.read_until(
            lambda record: (
                record.get("type") == "message_update"
                and record["assistantMessageEvent"]["type"] == "text_delta"
            )
        )
        rpc.send({"id": "a", "type": "abort"})
        # abort 的响应在 run 收尾之后才发（它要等到空闲），所以先看到 settled。
        aborted = rpc.read_until(lambda record: record.get("id") == "a")
    finally:
        code = rpc.close()

    assert code == 0
    assert aborted["success"] is True
    settled = next(r for r in rpc.records if r.get("type") == "agent_settled")
    assert settled["aborted"] is True
    assert assistant_messages(rpc.records)[-1]["stopReason"] == "aborted"


def test_new_session_resets_the_transcript() -> None:
    rpc = start()
    try:
        rpc.send({"id": "before", "type": "get_state"})
        before = rpc.read_until(lambda record: record.get("id") == "before")
        rpc.send({"id": "p", "type": "prompt", "message": "第一问"})
        rpc.read_until(lambda record: record.get("type") == "agent_settled")
        rpc.send({"id": "n", "type": "new_session"})
        created = rpc.read_until(lambda record: record.get("id") == "n")
        rpc.send({"id": "s", "type": "get_state"})
        state = rpc.read_until(lambda record: record.get("id") == "s")
    finally:
        code = rpc.close()

    assert code == 0
    assert created["data"] == {"cancelled": False}
    assert before["data"]["messageCount"] == 1
    assert state["data"]["messageCount"] == 1
    assert state["data"]["sessionId"] != before["data"]["sessionId"]


def test_rejects_print_mode_and_positional_prompts() -> None:
    base = [
        sys.executable,
        "-m",
        "braid_coding_agent.cli",
        "--mode",
        "rpc",
        "--model",
        "faux/faux-1",
        "--script",
        str(HELLO),
        "--no-session",
    ]
    with_prompt = subprocess.run(
        [*base, "你好"], capture_output=True, text=True, cwd=str(ROOT), timeout=60
    )
    assert with_prompt.returncode == 1
    assert with_prompt.stdout == ""
    assert "不接受位置参数" in with_prompt.stderr

    with_print = subprocess.run(
        [*base, "-p", "你好"], capture_output=True, text=True, cwd=str(ROOT), timeout=60
    )
    assert with_print.returncode == 1
    assert with_print.stdout == ""
    assert "互斥" in with_print.stderr


# ------------------------------------------------------------------ 反压


def test_slow_consumer_loses_no_events() -> None:
    """消费方停读 0.2 秒，管道写满、子进程被挂住；恢复后事件必须一条不少。

    文本取 4000 字：chunk_size=4 是 4 个 token ≈ 16 字符（P-07），编码后远超
    管道 64KB 缓冲，所以停读期间子进程一定写不动。
    """
    long_text = "长" * 4000
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp, "long.json")
        script.write_text(
            json.dumps(
                {
                    "provider": {"seed": 0, "chunk_size": [4, 4]},
                    "script": [{"text": long_text, "stop_reason": "stop"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        rpc = RpcProcess("--model", "faux/faux-1", "--script", str(script), "--no-session")
        try:
            rpc.send({"id": "p", "type": "prompt", "message": "写长文"})
            # 先读几条（含 prompt 响应），然后故意停读：子进程会在 64KB 处阻塞。
            for _ in range(5):
                rpc.read()
            time.sleep(0.2)
            deltas: list[str] = []
            while True:
                record = rpc.read()
                if record.get("type") == "message_update":
                    event = record["assistantMessageEvent"]
                    if event["type"] == "text_delta":
                        deltas.append(event["delta"])
                if record.get("type") == "agent_settled":
                    break
        finally:
            code = rpc.close()

    assert code == 0
    assert "".join(deltas) == long_text
    # 4000 字 / 16 = 250 块。块数对得上说明反压期间既没丢事件也没重复投递。
    assert {len(delta) for delta in deltas} == {16}
    assert len(deltas) == 250
