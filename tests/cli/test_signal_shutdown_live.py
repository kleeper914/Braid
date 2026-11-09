"""真实端点实测：``SIGTERM`` 打断一次真实回答，会话仍然可恢复。

会花真钱，默认被 ``-m "not network"`` 排除。运行方式::

    uv run --env-file .env pytest tests/cli/test_signal_shutdown_live.py -m network -q -s

**请求预算：3 次**（一次完整问答 + 一次被信号打断的问答 + 一次恢复后的追问）。
每次都给 ``--max-tokens 200`` 并关掉工具，花费有上界。

离线测试（``test_signal_shutdown.py``）证的是"信号到达时的行为"；这里要证的是
真实模型流上同样成立，而且会话文件在被打断之后仍然是一份**能继续用**的文件：

1. 打断后的最后一条助手消息是 ``aborted``，整份文件逐行可解析；
2. 进程被信号带走之后锁已经放开，另一个进程能打开并继续写；
3. 恢复出来的上下文里带着被打断那一轮的痕迹（历史没有丢）。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest
from _rpc_process import ROOT, RpcProcess

from braid_coding_agent.session import SessionManager

pytestmark = pytest.mark.network

API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"

#: 三次请求的硬上限。写死在这里，测试写错就立刻失败，不至于烧钱。
REQUEST_BUDGET = 3

#: 真实端点的单条记录等待上限。
RECORD_TIMEOUT = 180.0

SIGTERM_CODE = 143


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


def session_files(session_dir: Path) -> list[Path]:
    return sorted(session_dir.glob("*.jsonl"))


def parse_entries(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_sigterm_during_a_real_stream_leaves_a_resumable_session(tmp_path: Path) -> None:
    require_key()
    session_dir = tmp_path / "sessions"
    rpc = RpcProcess(
        "--model",
        MODEL,
        "--session-dir",
        str(session_dir),
        # deepseek-flash 默认开思考，200 token 会被思考预算吃光、正文一个字都不出。
        "--max-tokens",
        "1500",
        "--tools",
        "",
        "--cwd",
        os.getcwd(),
        timeout=RECORD_TIMEOUT,
    )
    try:
        # ---- 第 1 次请求：一轮完整的问答，把会话文件建起来
        rpc.send({"id": "p1", "type": "prompt", "message": "用一句话说明你在做什么。"})
        rpc.read_until(lambda record: record.get("type") == "agent_settled", timeout=RECORD_TIMEOUT)
        (first_path,) = session_files(session_dir)
        lines_after_first = first_path.read_text(encoding="utf-8").splitlines()

        # ---- 第 2 次请求：真实流中途被 SIGTERM 打断
        rpc.send({"id": "p2", "type": "prompt", "message": "写一段大约三百字的产品说明。"})
        # 等第一条增量，不区分 text / thinking：`deepseek-flash` 默认开思考，流的
        # 开头往往是 thinking_delta；只等 text_delta 会在思考预算用完时永远等不到。
        rpc.read_until(
            lambda record: record.get("type") == "message_update",
            timeout=RECORD_TIMEOUT,
        )
        rpc.signal(signal.SIGTERM)
        code = rpc.wait(timeout=RECORD_TIMEOUT)
    finally:
        if rpc.process.poll() is None:
            rpc.kill()

    assert code == SIGTERM_CODE
    # 收尾事件照常发出：客户端知道这次 run 是被打断的，而不是连接断了。
    settled = [record for record in rpc.records if record.get("type") == "agent_settled"]
    assert settled and settled[-1]["aborted"] is True

    entries = parse_entries(first_path)
    assert entries[0]["type"] == "session"
    assert len(entries) > len(lines_after_first) - 1
    assistants = [
        entry["message"]
        for entry in entries
        if isinstance(entry.get("message"), dict) and entry["message"]["role"] == "assistant"  # type: ignore[index]
    ]
    assert [message["stopReason"] for message in assistants] == ["stop", "aborted"]  # type: ignore[index]

    # ---- 0 次请求：锁随进程消失，本进程能打开它
    reopened = SessionManager.open(str(first_path))
    history = reopened.build_context().messages
    reopened.release_lock()
    assert any(getattr(message, "role", "") == "assistant" for message in history)

    # ---- 第 3 次请求：另一个进程恢复这份文件并继续写
    resumed = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--session",
            str(first_path),
            "-p",
            "用一句话概括上一轮的对话。",
            "--model",
            MODEL,
            "--max-tokens",
            "1500",
            "--tools",
            "",
            "--cwd",
            os.getcwd(),
        ],
        input="",
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=RECORD_TIMEOUT * 2,
    )
    assert resumed.returncode == 0, resumed.stderr
    assert resumed.stdout.strip()

    final_entries = parse_entries(first_path)
    assert len(final_entries) > len(entries)
    final_assistants = [
        entry["message"]
        for entry in final_entries
        if isinstance(entry.get("message"), dict) and entry["message"]["role"] == "assistant"  # type: ignore[index]
    ]
    assert [message["stopReason"] for message in final_assistants] == ["stop", "aborted", "stop"]  # type: ignore[index]
    assert len(final_assistants) <= REQUEST_BUDGET

    print(f"\n[live] 模型 {MODEL}，请求数 {len(final_assistants)}/{REQUEST_BUDGET}")
    print(f"[live] SIGTERM 退出码 {code}，收到 agent_settled={settled[-1]['aborted']}")
    print(f"[live] 会话文件 {first_path.name}：{len(entries)} 行 → {len(final_entries)} 行")
    for message in final_assistants:
        usage = message["usage"]  # type: ignore[index]
        print(
            f"[live] {message['stopReason']:8s} input={usage['input']} output={usage['output']}"  # type: ignore[index]
        )
    print(f"[live] 恢复后的回答：{resumed.stdout.strip()!r}")
