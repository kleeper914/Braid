"""护栏与完成证据：进程边界上的可观察行为（faux，离线）。

三组断言：

1. **回合上限**：``--max-turns 2`` 下脚本要求第 3 次调用时进程退出码 1，stderr 写明
   上限，JSON 流里有 ``loop_guard_triggered(guard="max_turns")``。没有这道闸门，
   这个脚本会一直请求下去——测试只能靠超时失败。
2. **重复调用**：同一个 ``bash`` 调用连发三次，第 3 次在 JSON 流里得到
   ``isError: true`` 的工具结果与 ``guard="repeated_tool_call"``，run 之后正常收尾
   （退出码 0，因为脚本最后给了一段文本）。
3. **未验证标记**：写文件后声称测试通过，stderr 出现 ``Unverified:`` 一行，JSON 流里
   有 ``completion_evidence``，且追问消息真的进了转录（``message_end`` 的 user 消息）。

另外钉住参数面：``--max-turns`` 只接受正整数，帮助文本里有它。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REPEAT_LOOP = ROOT / "fixtures" / "scripts" / "repeat_loop.json"
REPEAT_THREE = ROOT / "fixtures" / "scripts" / "repeat_three.json"
UNVERIFIED = ROOT / "fixtures" / "scripts" / "unverified_write.json"


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=60.0,
    )


def records(result: subprocess.CompletedProcess[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def of_type(items: list[dict[str, object]], kind: str) -> list[dict[str, object]]:
    return [item for item in items if item["type"] == kind]


# ------------------------------------------------------------------ 回合上限


def test_turn_limit_ends_the_process_with_a_readable_error() -> None:
    result = run_cli(
        "--mode",
        "json",
        "一直跑",
        "--model",
        "faux/faux-1",
        "--script",
        str(REPEAT_LOOP),
        "--no-session",
        "--no-context-files",
        "--max-turns",
        "2",
    )

    assert result.returncode == 0, "json 模式的退出码只反映进程是否跑完"
    items = records(result)
    guards = of_type(items, "loop_guard_triggered")
    assert len(guards) == 1
    assert guards[0]["guard"] == "max_turns"
    assert guards[0]["limit"] == 2
    assert guards[0]["used"] == 2

    # 只有两次工具执行：第 3 个回合刚开就被拦下，没有发出请求。
    executions = of_type(items, "tool_execution_end")
    assert len(executions) == 2
    types = [str(item["type"]) for item in items]
    guard_index = types.index("loop_guard_triggered")
    assert types[guard_index - 1] == "turn_start"
    assert types[guard_index + 1] == "message_start"

    final = of_type(items, "agent_end")[-1]
    last_message = final["messages"][-1]  # type: ignore[index]
    assert last_message["stopReason"] == "error"
    assert "Turn limit reached" in str(last_message["errorMessage"])


def test_turn_limit_in_text_mode_exits_with_one() -> None:
    result = run_cli(
        "-p",
        "一直跑",
        "--model",
        "faux/faux-1",
        "--script",
        str(REPEAT_LOOP),
        "--no-session",
        "--no-context-files",
        "--max-turns",
        "1",
    )

    assert result.returncode == 1
    assert result.stdout == ""
    assert "Turn limit reached" in result.stderr


def test_guard_failure_is_written_into_the_session_file(workdir: Path) -> None:
    """预算记录在转录里：恢复会话时看得到"为什么停"，不是一次没有解释的结束。"""
    result = run_cli(
        "-p",
        "一直跑",
        "--model",
        "faux/faux-1",
        "--script",
        str(REPEAT_LOOP),
        "--session-dir",
        str(workdir),
        "--no-context-files",
        "--max-turns",
        "1",
    )
    assert result.returncode == 1

    files = sorted(workdir.glob("*.jsonl"))
    assert len(files) == 1, "一次进程应当只写一个会话文件"
    entries = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    last = entries[-1]
    assert last["type"] == "message"
    assert last["message"]["role"] == "assistant"
    assert last["message"]["stopReason"] == "error"
    assert "Turn limit reached" in last["message"]["errorMessage"]


# ------------------------------------------------------------------ 重复调用


def test_third_identical_call_is_blocked_in_the_event_stream() -> None:
    result = run_cli(
        "--mode",
        "json",
        "重复",
        "--model",
        "faux/faux-1",
        "--script",
        str(REPEAT_THREE),
        "--no-session",
        "--no-context-files",
    )
    assert result.returncode == 0, result.stderr

    items = records(result)
    guards = of_type(items, "loop_guard_triggered")
    assert len(guards) == 1
    assert guards[0]["guard"] == "repeated_tool_call"
    assert guards[0]["toolName"] == "bash"
    assert guards[0]["repeats"] == 3

    ends = of_type(items, "tool_execution_end")
    assert [event["isError"] for event in ends] == [False, False, True]
    blocked = ends[-1]["result"]
    assert "Previous attempts:" in str(blocked)  # type: ignore[index]

    final = of_type(items, "agent_end")[-1]
    last_message = final["messages"][-1]  # type: ignore[index]
    assert last_message["stopReason"] == "stop"
    assert "别的办法" in str(last_message["content"])


# -------------------------------------------------------------- 未验证标记


def test_unverified_write_is_marked_on_stderr_and_in_the_stream(workdir: Path) -> None:
    result = run_cli(
        "--mode",
        "json",
        "改一下",
        "--model",
        "faux/faux-1",
        "--script",
        str(UNVERIFIED),
        "--cwd",
        str(workdir),
        "--no-session",
        "--no-context-files",
    )
    assert result.returncode == 0, result.stderr

    items = records(result)
    evidence = of_type(items, "completion_evidence")
    assert len(evidence) == 1
    assert evidence[0]["modifiedPaths"] == ["notes.txt"]
    assert evidence[0]["verificationCommands"] == []
    assert evidence[0]["unverified"] is True
    assert evidence[0]["reminderSent"] is True

    # 追问以 user 消息的形式进了转录，模型在第三次请求里看到了它。
    user_messages = [
        item["message"]
        for item in of_type(items, "message_end")
        if isinstance(item["message"], dict) and item["message"]["role"] == "user"
    ]
    assert any(
        "[braid] You changed 1 file(s)" in str(message["content"]) for message in user_messages
    )
    assert (workdir / "notes.txt").read_text(encoding="utf-8") == "hello\n"


def test_unverified_marker_goes_to_stderr_in_text_mode(workdir: Path) -> None:
    result = run_cli(
        "-p",
        "改一下",
        "--model",
        "faux/faux-1",
        "--script",
        str(UNVERIFIED),
        "--cwd",
        str(workdir),
        "--no-session",
        "--no-context-files",
    )

    assert result.returncode == 0, result.stderr
    assert "确认：这次没有运行任何验证命令。" in result.stdout
    assert "Unverified: 1 file(s) changed (notes.txt)" in result.stderr


# -------------------------------------------------------------------- 参数面


@pytest.mark.parametrize("value", ["abc", "0", "-5", "1.5"])
def test_max_turns_must_be_a_positive_integer(value: str) -> None:
    result = run_cli(
        "-p",
        "hi",
        "--model",
        "faux/faux-1",
        "--script",
        str(REPEAT_THREE),
        "--no-session",
        "--max-turns",
        value,
    )
    assert result.returncode == 1, value
    assert result.stdout == ""
    assert "argument --max-turns: expected a positive integer" in result.stderr


def test_max_turns_without_a_value_is_a_cli_error() -> None:
    result = run_cli("-p", "hi", "--model", "faux/faux-1", "--max-turns")
    assert result.returncode == 1
    assert "argument --max-turns: expected one argument" in result.stderr


def test_help_lists_the_turn_limit_flag() -> None:
    result = run_cli("--help")
    assert result.returncode == 0
    assert "--max-turns N" in result.stdout
