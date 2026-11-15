"""S38 真实端点实测（DeepSeek）：模型改文件之后，``/undo`` 真的能还原。

运行方式：

```bash
uv run --env-file .env pytest tests/cli/test_checkpoints_live.py -m network -q -s
```

**请求预算：4 次，硬上限 5 次。** 预留 2 次（一次工具调用、一次回答），进程结束后
按事件流里的 ``turn_start`` 补齐；``--max-turns 3`` 与 ``--max-tokens 300`` 管住
单次运行的上界。撤销不花请求：它在第二个进程里用 faux 模型执行，只跑 ``/undo``。

这条用例一次覆盖两条记录路径，因为它们在同一个回合里：

1. ``edit`` 改 ``notes.txt``：走"工具执行前的文件前像"；
2. ``bash`` 创建 ``generated.txt``：完全不经过工具钩子，只能靠"回合前后的工作区快照"。

真实模型会不会照做、做完之后撤销能不能把两者都还原，是离线断言回答不了的。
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
HELLO_SCRIPT = ROOT / "fixtures" / "scripts" / "hello.json"
MAX_REQUESTS = 5
PROMPT = (
    "notes.txt 的内容是两行：第一行 line one，第二行 line two，不用先读。"
    "在**同一条消息**里同时发起两个调用：edit 把 line one 改成 EDITED，"
    "bash 执行 `echo generated > generated.txt`。不要直接回答。"
)
#: 单次 run 的回合上限。整个进程可能有两次 run（改了文件却没验证时，会话层会追问一次），
#: 所以 2 × 2 = 4 次请求是这条用例的预算上界。
MAX_TURNS = 2

requests_made = {"n": 0}


def spend(count: int) -> None:
    requests_made["n"] += count
    assert requests_made["n"] <= MAX_REQUESTS, f"实测请求数超过上限 {MAX_REQUESTS}，已中止"


def repo(path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    for command in (
        ("git", "init", "-q", "-b", "main", "."),
        ("git", "config", "user.email", "t@example.com"),
        ("git", "config", "user.name", "t"),
    ):
        subprocess.run(command, cwd=str(path), check=True, capture_output=True)
    for name, body in files.items():
        (path / name).write_text(body, encoding="utf-8")
    subprocess.run(("git", "add", "-A"), cwd=str(path), check=True, capture_output=True)
    subprocess.run(("git", "commit", "-qm", "init"), cwd=str(path), check=True, capture_output=True)
    return path


def env_for(root: Path, *, with_key: bool) -> dict[str, str]:
    base = {**os.environ, "HOME": str(root / "home"), "NO_COLOR": "1"}
    if not with_key:
        base.pop(API_KEY_ENV, None)
    return base


def live_run(root: Path, work: Path, sessions: Path) -> list[dict[str, Any]]:
    """一次真实端点运行，返回 JSON 事件流。"""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--mode",
            "json",
            "--model",
            MODEL,
            "--cwd",
            str(work),
            "--session-dir",
            str(sessions),
            "--no-context-files",
            "--max-turns",
            str(MAX_TURNS),
            "--max-tokens",
            "300",
            PROMPT,
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env_for(root, with_key=True),
        timeout=300.0,
    )
    assert result.returncode == 0, result.stderr
    return [
        json.loads(line)
        for line in result.stdout.splitlines()
        if line.strip() and line.startswith("{")
    ]


def turns_of(records: list[dict[str, Any]]) -> int:
    return sum(1 for record in records if record.get("type") == "turn_start")


def tools_used(records: list[dict[str, Any]]) -> list[str]:
    return [
        str(record.get("toolName"))
        for record in records
        if record.get("type") == "tool_execution_start"
    ]


def assistant_texts(records: list[dict[str, Any]]) -> list[str]:
    texts: list[str] = []
    for record in records:
        if record.get("type") != "message_end":
            continue
        message = record.get("message") or {}
        if message.get("role") != "assistant":
            continue
        texts.append(
            "".join(
                block.get("text", "")
                for block in message.get("content", [])
                if block.get("type") == "text"
            )
        )
    return texts


def errors_of(records: list[dict[str, Any]]) -> list[str]:
    """模型层的失败原因。请求失败时正文是空的，只有 ``errorMessage`` 说得清。"""
    messages: list[str] = []
    for record in records:
        if record.get("type") != "message_end":
            continue
        message = record.get("message") or {}
        if message.get("role") != "assistant":
            continue
        error = message.get("errorMessage")
        if isinstance(error, str) and error:
            messages.append(error)
    return messages


def session_file(sessions: Path) -> Path:
    files = list(sessions.glob("*.jsonl"))
    assert len(files) == 1, files
    return files[0]


def undo_without_a_model(root: Path, work: Path, saved: Path) -> subprocess.CompletedProcess[str]:
    """第二个进程：恢复会话并执行 ``/undo``。faux 模型，零真实请求。"""
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--repl",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO_SCRIPT),
            "--cwd",
            str(work),
            "--session",
            str(saved),
            "--no-context-files",
        ],
        input="/undo\n/quit\n",
        capture_output=True,
        text=True,
        cwd=str(ROOT),
        env=env_for(root, with_key=False),
        timeout=120.0,
    )


def test_live_edit_and_shell_changes_are_undone() -> None:
    if not os.environ.get(API_KEY_ENV):
        pytest.skip(f"没有 {API_KEY_ENV}：用 uv run --env-file .env ... -m network 运行")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        original = "line one\nline two\n"
        work = repo(root / "repo", {"notes.txt": original})
        sessions = root / "sessions"

        spend(2)
        records = live_run(root, work, sessions)
        turns = turns_of(records)
        if turns > 2:
            spend(turns - 2)
        used = tools_used(records)
        assert "edit" in used, (used, errors_of(records), assistant_texts(records))
        assert "bash" in used, (used, errors_of(records), assistant_texts(records))
        assert (work / "notes.txt").read_text(encoding="utf-8") != original
        assert (work / "generated.txt").exists()

        undo = undo_without_a_model(root, work, session_file(sessions))
        assert undo.returncode == 0, undo.stderr
        assert "已撤销第 1 回合" in undo.stdout, undo.stdout[-800:]
        assert (work / "notes.txt").read_text(encoding="utf-8") == original
        assert not (work / "generated.txt").exists()
        print(
            f"[live] turns={turns} total={requests_made['n']} tools={used} "
            f"final={assistant_texts(records)[-1]!r}"
        )
        print(f"[live] undo tail={undo.stdout.splitlines()[-6:]}")
