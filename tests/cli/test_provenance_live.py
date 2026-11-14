"""真实端点实测：产品在真实端点上完成一次带工具的往返。

```bash
uv run --env-file .env pytest tests/cli/test_provenance_live.py -m network -q -s
```

**请求预算：1 个进程 / 2 次请求（进程上限 2）。**

确认装配后的产品在真实端点上能走完「工具调用 → 结果进转录 → 第二回合作答」这条链路：
提示词要求模型读取 `README.md` 并只回答标题行，回答里的内容只能来自工具结果。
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

#: 进程数硬上限。超过直接断言失败，宁可测试红也不要继续花钱。
MAX_PROCS = 2

README = ROOT / "README.md"

runs = {"n": 0}


def expected_title() -> str:
    """从 README 取标题行，作为实测的比对基准。"""
    first = README.read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith("# "), "README.md 首行不是一级标题"
    return first[2:].strip()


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


def text_blocks(value: object) -> str:
    """把工具结果或消息内容里的文本块拼起来。"""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return "".join(text_blocks(item) for item in value.values())
    if isinstance(value, list):
        return "".join(text_blocks(item) for item in value)
    return ""


PROMPT = "读 README.md，告诉我第一行的标题是什么。只回答标题本身，不要解释，不要补充别的字段。"


def test_the_readme_title_survives_a_real_tool_round_trip() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    title = expected_title()
    result = run_cli(
        "--mode",
        "json",
        PROMPT,
        "--model",
        MODEL,
        "--cwd",
        str(ROOT),
        "--no-context-files",
    )
    assert result.returncode == 0, result.stderr

    items = records(result)
    calls = [item for item in items if item["type"] == "tool_execution_end"]
    assert calls, f"模型没有调用任何工具；stderr={result.stderr}"
    tool_text = "".join(text_blocks(item["result"]) for item in calls)
    assert title in tool_text, (
        f"工具结果里没有 README 标题，说明模型没读到文件；"
        f"调用过 {[item['toolName'] for item in calls]}"
    )

    answers = [
        item
        for item in items
        if item["type"] == "message_end" and item["message"]["role"] == "assistant"  # type: ignore[index]
    ]
    assert answers, "没有助手消息"
    answer = text_blocks(answers[-1]["message"])
    assert title in answer, f"回答里没有 README 标题：{answer[:200]!r}"

    used = [str(item["toolName"]) for item in calls]
    print(f"\n[live] 工具调用 {used} · 助手消息 {len(answers)} 条 · 标题 {title}")
