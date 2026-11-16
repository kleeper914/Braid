"""S40 真实端点实测：一次同步 task 工具的完整闭环。

运行方式（默认离线，必须显式开启 network 并加载 .env）：

    uv run --env-file .env pytest tests/cli/test_subagents_live.py -m network -q -s

预算：主代理最多 2 个回合、子代理最多 3 个回合，硬上限 5 次模型请求；
测试末尾按会话文件里的助手消息真实计数，超过上限即失败。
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
API_KEY_ENV = "DEEPSEEK_API_KEY"
MODEL = "deepseek/deepseek-flash"
MAX_REQUESTS = 5
PROMPT = (
    "请只调用一次 task 工具，agent 填 explore，prompt 写"
    "「读取 notes.txt 并说明它有几行、内容是什么」。"
    "拿到 task 的结果后直接给出最终回答。不要自己调用 read，也不要再派生子代理。"
)


def require_key() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def records(result: subprocess.CompletedProcess[str]) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in result.stdout.splitlines()
        if line.strip() and line.startswith("{")
    ]


def assistant_count(path: Path) -> int:
    count = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip().startswith("{"):
            continue
        record = json.loads(line)
        message = record.get("message")
        if (
            record.get("type") == "message"
            and isinstance(message, dict)
            and message.get("role") == "assistant"
        ):
            count += 1
    return count


def test_live_sync_task_round_trip() -> None:
    require_key()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        project, home, sessions = root / "project", root / "home", root / "sessions"
        write(project / "notes.txt", "第一行\n第二行\n")
        # 用项目定义把子代理的回合数收进预算：真实模型只允许读一次就给结论。
        write(
            project / ".braid" / "agents" / "explore.md",
            """+++
name = "explore"
description = "只读探索子代理：读文件并给出结论"
tools = ["read", "ls"]
permission_mode = "read-only"
max_turns = 3
+++
你是只读探索子代理。用 read 读取需要的文件，然后直接用一段中文给出结论。
不要修改文件，不要调用其它工具，不要派生子代理。
""",
        )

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
                str(project),
                "--session-dir",
                str(sessions),
                "--tools",
                "task,read",
                "--max-turns",
                "2",
                "--max-tokens",
                "300",
                "--no-context-files",
                "--no-instructions",
                "--no-checkpoint",
            ],
            input=None,
            capture_output=True,
            text=True,
            cwd=str(ROOT),
            env={**os.environ, "HOME": str(home), "BRAID_AGENT_DIR": str(home / "agent")},
            timeout=300.0,
        )
        assert result.returncode == 0, result.stderr
        lines = records(result)

        task_starts = [
            item
            for item in lines
            if item.get("type") == "tool_execution_start" and item.get("toolName") == "task"
        ]
        task_ends = [
            item
            for item in lines
            if item.get("type") == "tool_execution_end" and item.get("toolName") == "task"
        ]
        assert task_starts, "真实模型应当调用 task 工具"
        assert len(task_ends) == 1
        end = task_ends[0]
        assert end["isError"] is False
        details = end["result"]["details"]
        assert details["agent"] == "explore"
        assert details["status"] == "completed"
        assert details["usage"]["totalTokens"] > 0
        assert "usage" not in end["result"]

        child = home / "agent" / "subagents" / "task-1"
        child_files = sorted(child.rglob("*.jsonl"))
        assert len(child_files) == 1, f"子代理应当有独立会话文件：{list(child.rglob('*'))}"
        parent_files = sorted(sessions.rglob("*.jsonl"))
        assert len(parent_files) == 1

        total = assistant_count(parent_files[0]) + assistant_count(child_files[0])
        assert total <= MAX_REQUESTS, f"实测模型请求 {total} 次，超过硬上限 {MAX_REQUESTS}"
        print(f"[live] 主代理 + 子代理共 {total} 次模型请求（上限 {MAX_REQUESTS}）")
        print(f"[live] 子代理用量 {details['usage']}")
        print(f"[live] 子会话文件 {child_files[0]}")
        print(f"[live] task 工具结果 {end['result']['content']}")

        finals = [
            item["message"]
            for item in lines
            if item.get("type") == "message_end"
            and item.get("message", {}).get("role") == "assistant"
            and item["message"].get("stopReason") == "stop"
        ]
        assert finals, "主代理应当给出最终回答"
