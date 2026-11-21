"""真实端点实测：护栏真的会叫停，完成证据真的会追问。

```bash
uv run --env-file .env pytest tests/cli/test_loop_guard_live.py -m network -q -s
```

**请求预算：4 次（2 个进程，进程上限 5）。**

1. **回合上限**（1 次请求）：``--max-turns 1`` + "用 bash 跑 echo" 的提示。第一次请求照常
   发出、工具照常执行，第二次请求在发出之前被护栏拦下。进程退出码 1，stderr 写明
   "Turn limit reached"。离线用例只能证明 faux 脚本会被拦，这里证明真实模型的一次
   工具往返之后确实停得住。
2. **完成证据**（3 次请求）：要求模型真的写一个临时文件并只用一句话回答。请求序列是
   "写文件 → 回答（触发追问）→ 追问后的回答"。JSON 流里出现 ``completion_evidence``，
   ``modifiedPaths`` 含临时文件、``reminderSent`` 为真。

两次都跑真实 DeepSeek：护栏与追问的价值在于"真实模型会这么干"，faux 只是把这种行为
固定成可复现的脚本。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"

#: 进程数硬上限。超过它直接断言失败，宁可测试红也不要继续花钱。
#: 计数单位是子进程，不是模型请求：一个进程内部可能有多回合往返。
MAX_PROCS = 5

runs = {"n": 0}


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    runs["n"] += 1
    assert runs["n"] <= MAX_PROCS, f"实测进程数超过上限 {MAX_PROCS}，已中止"
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=300.0,
    )


def records(result: subprocess.CompletedProcess[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def of_type(items: list[dict[str, object]], kind: str) -> list[dict[str, object]]:
    return [item for item in items if item["type"] == kind]


def test_turn_limit_stops_a_real_tool_round_trip(workdir: Path) -> None:
    """真实模型走完一次工具往返之后，第二回合在发出请求之前被叫停。"""
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    result = run_cli(
        "-p",
        "用 bash 运行 `echo braid-guard`，然后只回答它的输出内容。",
        "--model",
        MODEL,
        "--cwd",
        str(workdir),
        "--no-session",
        "--no-context-files",
        "--max-turns",
        "1",
    )

    assert result.returncode == 1, result.stdout
    assert "Turn limit reached" in result.stderr, result.stderr
    print(f"\n[live] turn limit procs={runs['n']} stderr={result.stderr.strip()}")


def test_completion_evidence_follows_a_real_write(workdir: Path) -> None:
    """真实模型写文件后不验证，会话追问一次；第二次回答之后结算为"未验证"。"""
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    (workdir / "notes.txt").write_text("old\n", encoding="utf-8")

    result = run_cli(
        "--mode",
        "json",
        "用 write 工具把 notes.txt 的内容改成 hello（必须真的写这个文件），"
        "然后用一句话说明你改了什么。不要运行任何 shell 命令。",
        "--model",
        MODEL,
        "--cwd",
        str(workdir),
        "--no-session",
        "--no-context-files",
    )
    assert result.returncode == 0, result.stderr
    assert (workdir / "notes.txt").read_text(encoding="utf-8").strip() == "hello"

    items = records(result)
    evidence = of_type(items, "completion_evidence")
    assert len(evidence) == 1, "写文件之后必须有完成证据事件"
    assert evidence[0]["modifiedPaths"] == ["notes.txt"]
    assert evidence[0]["reminderSent"] is True, "没有验证命令时必须追问过一次"
    assert evidence[0]["unverified"] is True

    reminder = [
        item["message"]
        for item in of_type(items, "message_end")
        if isinstance(item["message"], dict)
        and item["message"]["role"] == "user"
        and "[braid] You changed" in str(item["message"]["content"])
    ]
    assert len(reminder) == 1, "追问只发一次，且以用户消息的形式进转录"

    replies = [
        item["message"]
        for item in of_type(items, "message_end")
        if isinstance(item["message"], dict) and item["message"]["role"] == "assistant"
    ]
    # 三次请求：工具调用 → 第一次回答（触发追问）→ 追问后的回答。
    assert len(replies) == 3, f"追问只该多花一次请求，实际得到 {len(replies)} 条助手消息"

    print(
        f"\n[live] completion evidence procs={runs['n']} "
        f"modified={evidence[0]['modifiedPaths']} "
        f"reply={str(replies[-1]['content'])[:120]}"
    )
