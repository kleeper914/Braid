"""真实端点实测：真实模型跑一条大输出命令，完整输出落到会话目录。

```bash
uv run --env-file .env pytest tests/cli/test_tool_outputs_live.py -m network -q -s
```

**请求预算：2 个进程 / 最多 3 次请求（进程上限 3）。**

1. **落盘位置与完整性**：真实 DeepSeek 执行一条输出两万行的命令。工具结果里必须有
   ``full_output_path``，文件在 ``<会话目录>/<会话 id>/outputs/`` 下，内容是完整的
   两万行。这一条证明"真实模型会用 bash、真实输出会触发落盘、路径真的可读"。
2. **同一会话的第二次命令**：在同一个会话里再跑一条大输出命令。第二份文件与第一份
   在同一个目录里，说明目录跟着会话走，不跟进程走。

模型可能改写命令（加管道、用 tail），那样输出不会超限，落盘也不会发生。提示词因此
明确写了"原样执行、不要加管道"；实测若被改写，这条用例必须红——它检验的正是
"真实任务里大输出会不会被接住"。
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

#: 进程数硬上限。超过直接断言失败，宁可测试红也不要继续花钱。
MAX_PROCS = 3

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


def bash_output_paths(items: list[dict[str, object]]) -> list[Path]:
    """每次 ``bash`` 结束时 ``details`` 里给出的完整输出路径。"""
    paths: list[Path] = []
    for item in of_type(items, "tool_execution_end"):
        if item["toolName"] != "bash":
            continue
        result = item["result"]
        assert isinstance(result, dict)
        details = result["details"]
        assert isinstance(details, dict)
        value = details.get("full_output_path")
        if isinstance(value, str):
            paths.append(Path(value))
    return paths


def session_id_of(items: list[dict[str, object]]) -> str:
    return str(of_type(items, "session")[0]["id"])


PROMPT = (
    "用 bash 工具原样运行这条命令：seq 1 20000\n"
    "要求：不要加管道、不要重定向、不要用 head/tail/wc，我需要这条命令的完整输出。"
    "运行完只回答它的最后一行是什么，不要解释。"
)


def test_a_real_model_spills_a_large_command_output(workdir: Path) -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    sessions = workdir / "sessions"
    result = run_cli(
        "--mode",
        "json",
        PROMPT,
        "--model",
        MODEL,
        "--cwd",
        str(workdir),
        "--session-dir",
        str(sessions),
        "--no-context-files",
    )
    assert result.returncode == 0, result.stderr

    items = records(result)
    session_id = session_id_of(items)
    paths = bash_output_paths(items)
    assert len(paths) == 1, f"应当恰好有一次大输出落盘，实际 {paths}；stderr={result.stderr}"

    path = paths[0]
    assert path.is_absolute()
    assert path.parent == sessions / session_id / "outputs"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 20_000

    requests = len(of_type(items, "message_end"))
    print(f"\n[live] 落盘 {path.name} · 会话 {session_id} · message_end={requests}")
    print(f"[live] 模型回答：{[_last_text(items)]}")


def test_a_second_command_reuses_the_same_output_directory(workdir: Path) -> None:
    """目录跟着会话走：同一会话的两次大输出在同一个 ``outputs`` 下。"""
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")

    sessions = workdir / "sessions"
    head = run_cli(
        "--mode",
        "json",
        PROMPT,
        "--model",
        MODEL,
        "--cwd",
        str(workdir),
        "--session-dir",
        str(sessions),
        "--no-context-files",
    )
    assert head.returncode == 0, head.stderr
    head_items = records(head)
    session_id = session_id_of(head_items)
    session_file = next(sessions.glob(f"*_{session_id}.jsonl"))

    tail = run_cli(
        "--mode",
        "json",
        "再原样运行一次同一条命令：seq 1 20000。不要加管道，运行完只回答最后一行。",
        "--model",
        MODEL,
        "--cwd",
        str(workdir),
        "--session",
        str(session_file),
        "--no-context-files",
    )
    assert tail.returncode == 0, tail.stderr

    directories = {path.parent for path in bash_output_paths(records(tail))}
    assert directories == {sessions / session_id / "outputs"}
    print(f"\n[live] 复用目录 {directories.pop()}")


def _last_text(items: list[dict[str, object]]) -> str:
    for item in reversed(items):
        if item["type"] != "message_end":
            continue
        message = item["message"]
        if isinstance(message, dict) and message["role"] == "assistant":
            return str(message["content"])[:120]
    return "(没有助手消息)"
