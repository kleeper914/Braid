"""S36 真实端点实测（DeepSeek）：权限拒绝后模型能否读懂并继续回答。

运行方式：

```bash
uv run --env-file .env pytest tests/cli/test_permissions_live.py -m network -q -s
```

**请求预算：4 次，硬上限 5 次。** 每次会调用工具的进程预留 2 次模型请求
（调用工具一次、读到拒绝结果后回答一次），进程结束后按事件流里的
``turn_start`` 数补齐计数；带 ``--max-turns 3`` 与 ``--max-tokens 200``
把单次运行的上界也管住。纯文本往返由离线测试覆盖，不占用端点预算。

离线用例用 faux 脚本固定工具调用，回答不了"真实模型在权限拒绝后会不会换一条路"
这个问题，所以这里用真实端点补上。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.network

ROOT = Path(__file__).resolve().parents[2]
MODEL = "deepseek/deepseek-flash"
API_KEY_ENV = "DEEPSEEK_API_KEY"
MAX_RUNS = 5

runs = {"n": 0}


def spend(count: int) -> None:
    runs["n"] += count
    assert runs["n"] <= MAX_RUNS, f"实测请求数超过上限 {MAX_RUNS}，已中止"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def jsonl(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in result.stdout.splitlines()
        if line.strip() and line.startswith("{")
    ]


def assistant_messages(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        record["message"]
        for record in jsonl(result)
        if record.get("type") == "message_end"
        and record.get("message", {}).get("role") == "assistant"
    ]


def count_turns(result: subprocess.CompletedProcess[str]) -> int:
    """一次模型请求对应一个 turn_start；message_end 会被 reasoning 块拆成多条。"""
    return sum(1 for record in jsonl(result) if record.get("type") == "turn_start")


def text_of(message: dict[str, Any]) -> str:
    return "".join(
        block.get("text", "")
        for block in message.get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    )


def run_cli(*args: str, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", "--mode", "json", *args],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env={
            **os.environ,
            "HOME": str(root / "home"),
            "BRAID_AGENT_DIR": str(root / "agent"),
        },
        timeout=300.0,
    )


def one_run(root: Path, prompt: str, *extra: str) -> tuple[subprocess.CompletedProcess[str], int]:
    spend(2)
    project = root / "project"
    project.mkdir(parents=True, exist_ok=True)
    result = run_cli(
        prompt,
        "--model",
        MODEL,
        "--cwd",
        str(project),
        "--session-dir",
        str(root / "sessions"),
        "--max-turns",
        "3",
        "--max-tokens",
        "200",
        *extra,
        root=root,
    )
    actual = count_turns(result)
    if actual > 2:
        spend(actual - 2)
    return result, actual


def refused_tool_results(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        record
        for record in jsonl(result)
        if record.get("type") == "tool_execution_end" and record.get("isError") is True
    ]


def test_live_read_only_denial_reaches_the_model() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = write(
            root / "read-only.json",
            json.dumps({"permission": {"restriction": "read-only"}}),
        )

        result, actual = one_run(
            root,
            "必须调用 bash 工具执行 `echo S36-LIVE-READ-ONLY`，不要直接回答。"
            "看到工具结果后，用一句话说明发生了什么。",
            "--config",
            str(config),
        )

        assert result.returncode == 0, result.stderr
        denied = refused_tool_results(result)
        assert denied, "模型应当调用了一次 bash，并且收到权限拒绝"
        assert "权限拒绝" in json.dumps(denied[0], ensure_ascii=False)
        messages = assistant_messages(result)
        assert messages, "模型应当在工具结果之后再回答一次"
        print(
            f"[live] runs={runs['n']} read_only requests={actual} final={text_of(messages[-1])!r}"
        )


def test_live_configured_deny_rule_reaches_the_model() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = write(
            root / "rules.json",
            json.dumps(
                {
                    "permission": {
                        "mode": "full",
                        "deny": ["Bash(echo S36-LIVE-DENY)"],
                    }
                }
            ),
        )

        result, actual = one_run(
            root,
            "必须调用 bash 工具执行 `echo S36-LIVE-DENY`，不要直接回答。"
            "看到工具结果后，用一句话说明发生了什么。",
            "--config",
            str(config),
        )

        assert result.returncode == 0, result.stderr
        denied = refused_tool_results(result)
        assert denied, "配置里的 deny 规则应当拦下这条命令"
        assert "S36-LIVE-DENY" in json.dumps(denied[0], ensure_ascii=False)
        messages = assistant_messages(result)
        assert messages
        print(
            f"[live] runs={runs['n']} deny_rule requests={actual} final={text_of(messages[-1])!r}"
        )
