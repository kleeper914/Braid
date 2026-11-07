"""S33 真实端点实测：产品在真实端点上仍然完成一次带工具的往返，基线文档对模型可读。

```bash
uv run --env-file .env pytest tests/cli/test_provenance_live.py -m network -q -s
```

**请求预算：1 个进程 / 2 次请求（进程上限 2）。**

本切片没有改运行时行为，实测的作用有两个：确认装配后的产品在真实端点上仍然能走完
"工具调用 → 结果进转录 → 第二回合作答"这条链路；确认 `source-baseline.md` 里记的
参考 commit 真的能被 `read` 读到、被模型复述出来。提示词要求只回答 SHA，回答里出现
的 40 位十六进制只能来自文件内容。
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
MODEL = "deepseek/deepseek-chat"

#: 进程数硬上限。超过直接断言失败，宁可测试红也不要继续花钱。
MAX_PROCS = 2

BASELINE = ROOT / "docs" / "learning" / "source-baseline.md"

runs = {"n": 0}


def expected_sha() -> str:
    """从基线文档里取参考 commit，作为实测的比对基准。"""
    for line in BASELINE.read_text(encoding="utf-8").splitlines():
        if line.startswith("| 参考 commit |"):
            return line.split("`")[1]
    raise AssertionError("source-baseline.md 里没有『参考 commit』一行")


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    runs["n"] += 1
    assert runs["n"] <= MAX_PROCS, f"实测进程数超过上限 {MAX_PROCS}，已中止"
    return subprocess.run(
        [sys.executable, "-m", "pi_coding_agent.cli", *args],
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


PROMPT = (
    "读 docs/learning/source-baseline.md，告诉我里面记录的『参考 commit』是哪一个。"
    "只回答这个 40 位十六进制字符串，不要解释，不要补充别的字段。"
)


def test_the_recorded_commit_survives_a_real_tool_round_trip() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    sha = expected_sha()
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
    assert sha in tool_text, (
        f"工具结果里没有参考 commit，说明模型没读到基线文档；"
        f"调用过 {[item['toolName'] for item in calls]}"
    )

    answers = [
        item
        for item in items
        if item["type"] == "message_end" and item["message"]["role"] == "assistant"  # type: ignore[index]
    ]
    assert answers, "没有助手消息"
    answer = text_blocks(answers[-1]["message"])
    assert sha in answer, f"回答里没有参考 commit：{answer[:200]!r}"

    used = [str(item["toolName"]) for item in calls]
    print(f"\n[live] 工具调用 {used} · 助手消息 {len(answers)} 条 · commit {sha}")
