"""真实端点实测：默认输出预算不再截断长回答，``--max-tokens`` 仍能压低它。

```bash
uv run --env-file .env pytest tests/cli/test_max_tokens_live.py -m network -q -s
```

**请求预算：2 次（硬上限 3）。**

1. 不给 ``--max-tokens``：要求写 600 字说明，断言回答的 ``usage.output`` 超过 200、
   ``stopReason`` 是 ``stop``。写死 200 token 的版本在这条上只能给出 200 与 ``length``。
2. ``--max-tokens 120``：同一条提示，断言 text 模式打出截断告警、退出码 1。
   两次的差别只有一个参数，所以它证明这个参数真的进了请求体。

离线用例（``tests/cli/test_max_tokens.py``）只能证明参数走到了 Provider 选项，证明
不了真实端点是否照它执行；这里补的就是那一段。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"

#: 硬性进程上限。超过它直接断言失败，宁可测试红也不要继续花钱。
MAX_RUNS = 3

#: 600 字中文约 400–600 token，稳稳超过旧的 200 token 上限。
QUESTION = "写一段介绍会话树（session tree）的中文说明，不少于 600 字，不要使用任何工具。"

runs = {"n": 0}


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    runs["n"] += 1
    assert runs["n"] <= MAX_RUNS, f"实测请求数超过上限 {MAX_RUNS}，已中止"
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=300.0,
    )


def assistant_records(result: subprocess.CompletedProcess[str]) -> list[dict[str, object]]:
    records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    return [
        record
        for record in records
        if record["type"] == "message_end" and record["message"]["role"] == "assistant"  # type: ignore[index]
    ]


def text_of(record: dict[str, object]) -> str:
    blocks = record["message"]["content"]  # type: ignore[index]
    return "".join(str(block["text"]) for block in blocks if block["type"] == "text")  # type: ignore[index]


def test_default_budget_allows_a_long_answer() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    result = run_cli(
        "--mode", "json", QUESTION, "--model", MODEL, "--no-session", "--no-context-files"
    )
    assert result.returncode == 0, result.stderr

    final = assistant_records(result)[-1]
    usage = final["message"]["usage"]  # type: ignore[index]
    output_tokens = int(usage["output"])  # type: ignore[index]
    assert final["message"]["stopReason"] == "stop"  # type: ignore[index]
    assert output_tokens > 200, f"输出只有 {output_tokens} token，旧的 200 上限还没去掉"
    assert len(text_of(final)) >= 300, text_of(final)

    print(f"\n[live] 默认预算 runs={runs['n']} output_tokens={output_tokens}")


def test_explicit_budget_truncates_the_answer() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    result = run_cli(
        "-p",
        QUESTION,
        "--model",
        MODEL,
        "--no-session",
        "--no-context-files",
        "--max-tokens",
        "120",
    )
    assert result.returncode == 1, result.stdout
    assert "Response was truncated" in result.stderr, result.stderr
    assert result.stdout.strip(), "截断前已经产出的文本仍要写进 stdout"

    print(f"\n[live] --max-tokens 120 runs={runs['n']} chars={len(result.stdout)}")
