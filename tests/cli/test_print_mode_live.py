"""S31 真实端点实测：text 模式的多条提示是否都落到 stdout。

```bash
uv run --env-file .env pytest tests/cli/test_print_mode_live.py -m network -q -s
```

**请求预算：2 次（硬上限 5）。**

两次提问各要一个词的回答（2 次请求）。修复前 ``-p "A" "B"`` 只输出最后一条，
第一条回答在真实账单上付过钱却不出现；这条用例把它固定住。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
MODEL = "deepseek/deepseek-flash"
API_KEY_ENV = "DEEPSEEK_API_KEY"

#: 硬性请求上限。超过它直接断言失败，宁可测试红也不要继续花钱。
MAX_REQUESTS = 5
requests = {"n": 0}


def reserve(count: int) -> None:
    requests["n"] += count
    assert requests["n"] <= MAX_REQUESTS, f"实测请求数超过上限 {MAX_REQUESTS}，已中止"


@pytest.mark.skipif(not os.environ.get(API_KEY_ENV), reason=f"没有 {API_KEY_ENV}")
def test_live_text_mode_prints_every_prompt_answer() -> None:
    reserve(2)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pi_coding_agent.cli",
            "-p",
            "只回复这一个词：苹果",
            "只回复这一个词：香蕉",
            "--model",
            MODEL,
            "--no-session",
            "--no-context-files",
            "--thinking",
            "off",
            "--max-tokens",
            "64",
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        timeout=300.0,
    )
    assert result.returncode == 0, result.stderr
    answers = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    assert len(answers) == 2, result.stdout
    assert "苹果" in answers[0]
    assert "香蕉" in answers[1]

    print(f"\n[live] requests={requests['n']} answers={answers}")
