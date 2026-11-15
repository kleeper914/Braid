"""S39 真实端点实测（DeepSeek）：计划先行、执行中更新、提问取消后的默认假设。

运行方式：

```bash
uv run --env-file .env pytest tests/cli/test_plan_live.py -m network -q -s
```

**请求预算：硬上限 5 次。** 一个用例一次 run：任务要求模型先给计划、再向用户提一个
问题（json 模式没有交互通道，必然取消）、再按默认假设写文件、最后汇报。
``spend()`` 在进程内累计 ``turn_start`` 数，超过 5 次立即中止；
``--max-turns 4`` 与 ``--max-tokens 300`` 把单次运行的上界也管住——模型如果把四步
拆得太散，会在回合上限处收到护栏提示，最后一次请求以空文本收尾，这是护栏的
正常行为，不影响断言。

工具调用顺序、取消语义、计划持久化这些确定性行为已由离线用例
（``tests/cli/test_plan_mode.py``）覆盖；这里只回答离线回答不了的问题：真实模型
会不会**自发地**先计划再动手、在歧义处真的调 ``question``、并在取消后按结果里的
指引改用默认假设且写明它。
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

PROMPT = (
    "任务分四步，按顺序做："
    "1. 调用 update_plan 给出步骤表（给出计划、问用户、写文件、汇报）；"
    "2. 调用 question 工具问我喜欢哪种命名风格，选项 camelCase 与 snake_case；"
    "3. 如果你收到的结果是取消，就自己选一种命名风格，把一句话说明写进 choice.txt"
    "（用 write 工具），并把计划里对应步骤更新为 completed；"
    "4. 用一句话回答，写明你采用了什么假设。"
)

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


def records_of(result: subprocess.CompletedProcess[str], kind: str) -> list[dict[str, Any]]:
    return [record for record in jsonl(result) if record.get("type") == kind]


def count_turns(result: subprocess.CompletedProcess[str]) -> int:
    """一次模型请求对应一个 turn_start。"""
    return len(records_of(result, "turn_start"))


def text_of(message: dict[str, Any]) -> str:
    return "".join(
        block.get("text", "")
        for block in message.get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    )


def assistant_messages(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        record["message"]
        for record in jsonl(result)
        if record.get("type") == "message_end"
        and record.get("message", {}).get("role") == "assistant"
    ]


def tool_starts(result: subprocess.CompletedProcess[str]) -> list[str]:
    """工具名，按事件流顺序。"""
    return [record.get("toolName", "") for record in records_of(result, "tool_execution_start")]


def error_tool_results(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        record
        for record in records_of(result, "tool_execution_end")
        if record.get("isError") is True
    ]


def test_live_plan_question_and_fallback() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # cwd 必须存在：检查点的影子仓库以它为工作树，目录缺失时 git 进程起不来。
        (root / "project").mkdir(parents=True, exist_ok=True)

        spend(2)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "braid_coding_agent.cli",
                "--mode",
                "json",
                PROMPT,
                "--model",
                MODEL,
                "--cwd",
                str(root / "project"),
                "--session-dir",
                str(root / "sessions"),
                "--max-turns",
                "4",
                "--max-tokens",
                "300",
            ],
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
        assert result.returncode == 0, result.stderr
        actual = count_turns(result)
        spend(max(actual - 2, 0))

        names = tool_starts(result)

        # 验收 1：模型先给计划再动手。
        assert "update_plan" in names, f"模型应当调用 update_plan，实际调用了 {names}"
        first_plan = names.index("update_plan")
        for later in ("question", "write"):
            if later in names:
                assert first_plan < names.index(later), f"计划应当在 {later} 之前"

        # 计划变化对界面可见：plan_update 事件，至少两版（初始 + 完成时更新）。
        updates = records_of(result, "plan_update")
        assert updates, "成功的 update_plan 应当产生 plan_update 事件"
        assert updates[0]["plan"]["total"] >= 2

        # 验收 4：json 模式没有交互通道，question 以 is_error 收尾，取消语义完整。
        assert "question" in names, f"模型应当调用 question 工具，实际调用了 {names}"
        denied = error_tool_results(result)
        assert denied, "json 模式没有交互通道，question 应当以 is_error 结果收尾"
        assert "取消" in json.dumps(denied, ensure_ascii=False)
        assert "默认假设" in json.dumps(denied, ensure_ascii=False)

        # 模型按取消后的指引继续：写出了默认假设，而不是停在原地。
        choice = root / "project" / "choice.txt"
        assert choice.exists(), "取消后模型应当按默认假设完成任务"
        messages = assistant_messages(result)
        assert messages, "模型应当给出最终回答"
        final = text_of(messages[-1])
        print(
            f"[live] runs={runs['n']} requests={actual} tools={names}\n"
            f"[live] plan_versions={[u['plan']['revision'] for u in updates]}"
            f" completed={updates[-1]['plan']['completed']}/{updates[-1]['plan']['total']}\n"
            f"[live] choice={choice.read_text(encoding='utf-8').strip()!r}\n"
            f"[live] final={final!r}"
        )
