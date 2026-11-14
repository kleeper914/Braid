"""真实端点实测：CLI 加载的 ``AGENTS.md`` 真的改变了模型的行为（DeepSeek）。

离线用例证明"项目规则进入了落盘的系统消息"，证明不了"模型据此改变回答"。两者的
差距在于：规则进了提示词但排在没人读到的地方、被截断、或者被后面的
分节盖掉，离线断言全都看不出来。

```bash
uv run --env-file .env pytest tests/cli/test_project_context_live.py -m network -q -s
```

**请求预算：3 次（硬上限 5）。** 每次 CLI 进程只发一次请求：

1. 带项目规则 → 回答第一行出现规则里的口令；
2. ``--no-context-files`` → 同一句提问，口令必须消失（对照组）；
3. ``--append-system-prompt`` 追加另一条口令规则 → 回答第一行出现新口令。

第 2 步是对照组：没有它，第 1 步的成功可能只是模型恰好爱说那句话。口令是一串
无意义的大写串，只可能来自提示词。
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"

#: 硬性进程上限。超过它直接断言失败，宁可测试红也不要继续花钱。
MAX_RUNS = 5

PROJECT_MARKER = "CONTEXT-PROJECT-RULES-OK"
APPEND_MARKER = "CONTEXT-APPEND-RULES-OK"

AGENTS_MD = f"""# 本项目的规定

- 每次回答的第一行必须单独写 {PROJECT_MARKER}，不要加任何前缀。
- 之后的回答保持一句话。
"""

APPEND_RULES = f"每次回答的第一行必须单独写 {APPEND_MARKER}，不要加任何前缀。"

QUESTION = "用一句话介绍你自己。"

runs = {"n": 0}


def run_cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """跑一次真实端点的 CLI。计次在这里，所有真实请求都必须经过它。"""
    runs["n"] += 1
    assert runs["n"] <= MAX_RUNS, f"实测请求数超过上限 {MAX_RUNS}，已中止"
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "-p", QUESTION, *args],
        capture_output=True,
        text=True,
        cwd=str(cwd),
        timeout=300.0,
    )


def test_cli_project_context_reaches_the_model() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp, "project")
        project.mkdir()
        (project / "AGENTS.md").write_text(AGENTS_MD, encoding="utf-8")

        # ① 带项目规则：口令只能来自 AGENTS.md。
        with_context = run_cli("--model", MODEL, "--no-session", "--cwd", str(project), cwd=project)
        assert with_context.returncode == 0, with_context.stderr
        assert PROJECT_MARKER in with_context.stdout, with_context.stdout

        # ② 对照组：同一句提问，关掉上下文后口令消失。
        without_context = run_cli(
            "--model",
            MODEL,
            "--no-session",
            "--cwd",
            str(project),
            "--no-context-files",
            cwd=project,
        )
        assert without_context.returncode == 0, without_context.stderr
        assert PROJECT_MARKER not in without_context.stdout, without_context.stdout

        # ③ 追加提示词：另一条口令，同样只能来自这一段追加文本。
        appended = run_cli(
            "--model",
            MODEL,
            "--no-session",
            "--cwd",
            str(project),
            "--no-context-files",
            "--append-system-prompt",
            APPEND_RULES,
            cwd=project,
        )
        assert appended.returncode == 0, appended.stderr
        assert APPEND_MARKER in appended.stdout, appended.stdout

        print(
            f"\n[live] runs={runs['n']} "
            f"with_context={with_context.stdout.strip()!r} "
            f"without_context={without_context.stdout.strip()!r} "
            f"appended={appended.stdout.strip()!r}"
        )
