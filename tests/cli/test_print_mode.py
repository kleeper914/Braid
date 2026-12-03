"""CLI：print 与 JSON 模式的进程级端到端测试（faux 离线）。

全部用 subprocess 跑真实进程：CLI 的契约（stdout 纯净性、退出码、信号）只有
进程边界上才可观察，进程内调用测不到 "print 的缓冲" "SIGINT 的 130"。

覆盖以下契约：

1. ``-p`` 输出等于最终文本；退出码 0；
2. ``--mode json`` 第一行是 session header；事件类型序列与期望一致；无 ``partial``；
3. 工具往返的 JSON 事件（``toolcall_start`` 补 ``id``/``toolName``）；
4. 管道 stdin 内容前置到第一条提示；
5. SIGINT：慢 faux 流中途发信号，退出码 130，已产生的事件已落 stdout；
6. stdout/stderr 分离：错误路径 stdout 为空、stderr 有诊断；
7. ``--session-dir`` 落盘 + ``--session`` 恢复继续问。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"
SLOW = ROOT / "fixtures" / "scripts" / "slow.json"
TOOLS = ROOT / "fixtures" / "scripts" / "tool_roundtrip.json"
TWO_PROMPTS = ROOT / "fixtures" / "scripts" / "two_prompts.json"
TRUNCATED = ROOT / "fixtures" / "scripts" / "two_prompts_truncated.json"
TEXT_BLOCKS = ROOT / "fixtures" / "scripts" / "text_blocks.json"
ERROR_SCRIPT = ROOT / "fixtures" / "scripts" / "error.json"

BASE_ARGS = ["--model", "faux/faux-1", "--no-session"]


@pytest.fixture(autouse=True)
def isolated_agent_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """把全局配置目录指到临时位置，避免本机的子代理、MCP 与缓存配置混进断言。"""
    monkeypatch.setenv("BRAID_AGENT_DIR", str(tmp_path / "agent"))


def run_cli(
    *args: str, stdin: str | None = None, timeout: float = 60.0
) -> subprocess.CompletedProcess[str]:
    """跑一次 CLI 进程。cwd 固定在仓库根，避免相对路径漂移。"""
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        input=stdin,
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=timeout,
    )


def jsonl(result: subprocess.CompletedProcess[str]) -> list[dict[str, object]]:
    """stdout 逐行解析。任何一行解析失败都会在这里抛，说明流里混了非 JSON。"""
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def event_types(records: list[dict[str, object]]) -> list[str]:
    """事件类型序列；连续的 ``message_update:text_delta`` 折叠为一个（块数是
    provider 分块细节，协议只保证 delta-only 语义，不保证块数是稳定契约）。"""
    types: list[str] = []
    for record in records:
        if record["type"] == "message_update":
            inner = record["assistantMessageEvent"]  # type: ignore[index]
            token = f"message_update:{inner['type']}"  # type: ignore[index]
            if token.endswith("text_delta") and types and types[-1] == token:
                continue
            types.append(token)
        else:
            types.append(str(record["type"]))
    return types


# ------------------------------------------------------------------ 基础契约


def test_print_outputs_final_text_and_exit_zero() -> None:
    result = run_cli("-p", "hello", "--script", str(HELLO), *BASE_ARGS)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "你好！我是 Braid 的 faux 模型。\n"
    assert result.stderr == ""


def test_json_header_first_line_then_events() -> None:
    result = run_cli("--mode", "json", "hello", "--script", str(HELLO), *BASE_ARGS)
    assert result.returncode == 0, result.stderr
    records = jsonl(result)

    header, *events = records
    assert header["type"] == "session"
    assert header["version"] == 3
    assert "id" in header and "cwd" in header

    assert event_types(events) == [
        "agent_start",
        "turn_start",
        "message_start",
        "message_end",
        "message_start",
        "message_update:text_start",
        "message_update:text_delta",
        "message_update:text_end",
        "message_end",
        "turn_end",
        "agent_end",
        "agent_settled",
    ]


def test_json_stream_has_no_partial_and_reconstructs_by_deltas() -> None:
    """delta-only：无 ``partial``/累积消息字段；delta 拼接 + end 校正 == 最终文本。"""
    result = run_cli("--mode", "json", "hello", "--script", str(HELLO), *BASE_ARGS)
    records = jsonl(result)
    assert "partial" not in result.stdout
    for record in records:
        if record["type"] != "message_update":
            assert "message" not in record or record["type"] in (
                "message_start",
                "message_end",
                "turn_end",
            ), record

    updates = [
        record
        for record in records
        if record["type"] == "message_update"
        and record["assistantMessageEvent"]["type"] == "text_delta"  # type: ignore[index]
    ]
    joined = "".join(
        str(update["assistantMessageEvent"]["delta"])
        for update in updates  # type: ignore[index]
    )
    assert joined == "你好！我是 Braid 的 faux 模型。"

    assistant_end = next(
        record
        for record in records
        if record["type"] == "message_end" and record["message"]["role"] == "assistant"  # type: ignore[index]
    )
    assert assistant_end["message"]["stopReason"] == "stop"  # type: ignore[index]


def test_json_tool_roundtrip_events() -> None:
    """工具往返：toolcall_start 补 id/toolName；tool_execution_* 关联同一 toolCallId。"""
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "notes.txt").write_text("CLI 的进程契约", encoding="utf-8")
        result = run_cli(
            "--mode",
            "json",
            "读一下 notes.txt",
            "--script",
            str(TOOLS),
            "--cwd",
            tmp,
            "--no-session",
        )
    assert result.returncode == 0, result.stderr
    records = jsonl(result)
    assert "partial" not in result.stdout

    # toolcall_start：从 partial 摘出的 id / toolName 必须出现在顶层
    starts = [
        record
        for record in records
        if record["type"] == "message_update"
        and record["assistantMessageEvent"]["type"] == "toolcall_start"  # type: ignore[index]
    ]
    assert len(starts) == 1
    inner = starts[0]["assistantMessageEvent"]  # type: ignore[index]
    assert inner["id"] == "call_1"
    assert inner["toolName"] == "read"
    assert inner["contentIndex"] == 0

    # 工具执行生命周期按 toolCallId 关联
    exec_start = next(r for r in records if r["type"] == "tool_execution_start")
    exec_end = next(r for r in records if r["type"] == "tool_execution_end")
    assert exec_start["toolCallId"] == exec_end["toolCallId"] == "call_1"
    assert exec_start["toolName"] == "read"
    assert exec_start["args"] == {"path": "notes.txt"}
    assert exec_end["isError"] is False
    assert "content" in exec_end["result"]  # type: ignore[index]

    # turn_end 携带工具结果；两轮 assistant 消息后 settled
    turns = [r for r in records if r["type"] == "turn_end"]
    assert len(turns) == 2
    assert turns[0]["toolResults"][0]["role"] == "toolResult"  # type: ignore[index]
    assert turns[0]["toolResults"][0]["toolName"] == "read"  # type: ignore[index]
    settled = next(r for r in records if r["type"] == "agent_settled")
    assert settled["aborted"] is False


def test_stdin_pipe_prepends_to_first_prompt() -> None:
    result = run_cli("--mode", "json", "--script", str(HELLO), *BASE_ARGS, stdin="来自管道的问题\n")
    assert result.returncode == 0, result.stderr
    records = jsonl(result)
    user_start = next(
        r
        for r in records
        if r["type"] == "message_start" and r["message"]["role"] == "user"  # type: ignore[index]
    )
    text = user_start["message"]["content"][0]["text"]  # type: ignore[index]
    assert "来自管道的问题" in str(text)

    # stdin + 位置参数同时给：管道内容在前，位置参数在后
    result2 = run_cli(
        "--mode", "json", "hello", "--script", str(HELLO), *BASE_ARGS, stdin="管道在前\n"
    )
    assert result2.returncode == 0, result2.stderr
    records2 = jsonl(result2)
    user_start2 = next(
        r
        for r in records2
        if r["type"] == "message_start" and r["message"]["role"] == "user"  # type: ignore[index]
    )
    text2 = user_start2["message"]["content"][0]["text"]  # type: ignore[index]
    assert str(text2).index("管道在前") < str(text2).index("hello")


def test_at_file_content_joins_prompt() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        notes = Path(tmp, "ask.txt")
        notes.write_text("文件里的问题", encoding="utf-8")
        result = run_cli(
            "--mode", "json", f"@{notes}", "--script", str(HELLO), "--cwd", tmp, "--no-session"
        )
    assert result.returncode == 0, result.stderr
    records = jsonl(result)
    user_start = next(
        r
        for r in records
        if r["type"] == "message_start" and r["message"]["role"] == "user"  # type: ignore[index]
    )
    assert "文件里的问题" in str(user_start["message"]["content"][0]["text"])  # type: ignore[index]


# -------------------------------------------------------------------- 信号


def test_sigint_cancels_run_and_exits_130() -> None:
    """慢 faux 流中途发 SIGINT：退出码 130，stdout 里已有事件（含被中止前的增量）。

    用 JSON 模式测：``readline`` 等 header 落盘提供同步点，"信号落在流中"是
    确定的；text 模式没有 stdout 输出，只能靠猜时间，是另一个测试的重复覆盖。
    """
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--mode",
            "json",
            "hello",
            "--model",
            "faux/faux-1",
            "--script",
            str(SLOW),
            "--no-session",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=ROOT,
    )
    try:
        assert proc.stdout is not None
        first_line = proc.stdout.readline()
        header = json.loads(first_line)
        assert header["type"] == "session"

        proc.send_signal(signal.SIGINT)
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 130, f"exit={proc.returncode} stderr={stderr}"
        assert "partial" not in stdout

        records = [json.loads(line) for line in stdout.splitlines() if line.strip()]
        types = [str(r["type"]) for r in records]
        # 流被取消：至少有 header 之后的 agent_start/turn_start，且以 agent_settled 收尾
        assert "agent_start" in types
        assert types[-1] == "agent_settled"
        settled = records[-1]
        assert settled["aborted"] is True
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=10)


# ------------------------------------------------------------------ 失败路径


def test_error_script_exits_1_with_stderr() -> None:
    """stop_reason=error：text 模式 stdout 为空、诊断走 stderr、退出码 1。"""
    result = run_cli("-p", "hello", "--script", str(ERROR_SCRIPT), *BASE_ARGS)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "配额不足" in result.stderr


def test_missing_script_for_faux_is_a_cli_error() -> None:
    result = run_cli("-p", "hello", "--model", "faux/faux-1", "--no-session")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "--script" in result.stderr


def test_script_rejected_for_real_provider() -> None:
    result = run_cli(
        "-p",
        "hello",
        "--model",
        "deepseek/deepseek-flash",
        "--script",
        str(HELLO),
        "--no-session",
    )
    assert result.returncode == 1
    assert "--script 只对 faux" in result.stderr


def test_unknown_model_and_unknown_flag() -> None:
    unknown_model = run_cli(
        "-p", "hi", "--model", "faux/faux-9", "--script", str(HELLO), "--no-session"
    )
    assert unknown_model.returncode == 1
    assert "未知模型" in unknown_model.stderr

    unknown_flag = run_cli("-p", "hi", "--script", str(HELLO), *BASE_ARGS, "--nope")
    assert unknown_flag.returncode == 1
    assert "Unknown option" in unknown_flag.stderr


def test_help_and_version() -> None:
    helped = run_cli("--help")
    assert helped.returncode == 0
    assert "--mode" in helped.stdout
    version = run_cli("--version")
    assert version.returncode == 0
    assert version.stdout.startswith("braid ")


# -------------------------------------------------------------------- 会话


def test_session_dir_persist_then_resume() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        session_dir = Path(tmp, "sessions")
        first = run_cli(
            "-p",
            "第一问",
            "--model",
            "faux/faux-1",
            "--script",
            str(TWO_PROMPTS),
            "--cwd",
            tmp,
            "--session-dir",
            str(session_dir),
        )
        assert first.returncode == 0, first.stderr
        assert first.stdout == "第一条回答。\n"

        files = list(session_dir.glob("*.jsonl"))
        assert len(files) == 1, "会话应落盘为一个 JSONL 文件"
        lines = files[0].read_text(encoding="utf-8").splitlines()
        assert json.loads(lines[0])["type"] == "session"
        assert any("第一条回答。" in line for line in lines)

        # 恢复：--session 指向该文件再问。faux 脚本每个进程从头消费，
        # 所以恢复进程用单条响应脚本；"接上了历史"由文件内容验证。
        resumed = run_cli(
            "-p",
            "第二问",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
            "--cwd",
            tmp,
            "--session",
            str(files[0]),
        )
        assert resumed.returncode == 0, resumed.stderr
        assert resumed.stdout == "你好！我是 Braid 的 faux 模型。\n"

        # 恢复后的文件追加在同一棵树上（头只出现一次），两问两答都在
        lines_after = files[0].read_text(encoding="utf-8").splitlines()
        headers = [line for line in lines_after if json.loads(line)["type"] == "session"]
        assert len(headers) == 1
        assert any("第二问" in line for line in lines_after)
        assert any("你好！我是 Braid 的 faux 模型。" in line for line in lines_after)
        assert any("第一问" in line for line in lines_after)


def test_no_prompt_reports_usage_error() -> None:
    # 默认启动已经改成交互 REPL，只有显式指定单发模式才走"没有提示"这条路径。
    result = run_cli(
        "--mode", "text", "--model", "faux/faux-1", "--script", str(HELLO), "--no-session"
    )
    # 无提示且 stdin 为空（pytest 的子进程 stdin 未给内容时读到 EOF）
    assert result.returncode == 1
    assert "没有提供提示" in result.stderr


# ------------------------------------------------------- text 模式的多条提示


def test_text_mode_prints_every_prompt_answer() -> None:
    """``-p "A" "B"``：两轮回答都要出现，只留最后一条等于丢掉前面的工作。"""
    result = run_cli("-p", "第一问", "第二问", "--script", str(TWO_PROMPTS), *BASE_ARGS)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "第一条回答。\n第二条回答。\n"
    assert result.stderr == ""


def test_text_mode_keeps_the_first_failure_as_the_exit_code() -> None:
    """第一条撞上输出上限、第二条正常：两条都输出，进程整体仍算失败。"""
    result = run_cli("-p", "第一问", "第二问", "--script", str(TRUNCATED), *BASE_ARGS)
    assert result.returncode == 1
    assert result.stdout == "半句话就停了。\n第二条回答。\n"
    assert "truncated" in result.stderr


def test_text_mode_prints_each_text_block_on_its_own_line() -> None:
    """同一条消息里的两个文本块：各占一行，不能拼成一句。"""
    result = run_cli("-p", "hello", "--script", str(TEXT_BLOCKS), *BASE_ARGS)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "第一段：我先看目录结构。\n第二段：再看测试怎么跑。\n"


# ---------------------------------------------------------------- 管道断开


def _written_into_a_closed_pipe(*args: str) -> subprocess.CompletedProcess[bytes]:
    """把 CLI 的 stdout 接到一个没有读者的管道上：读端在启动前就关掉。"""
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    try:
        return subprocess.run(
            [sys.executable, "-m", "braid_coding_agent.cli", *args],
            stdout=write_fd,
            stderr=subprocess.PIPE,
            cwd=ROOT,
            timeout=60,
        )
    finally:
        os.close(write_fd)


def test_closed_pipe_exits_141_without_traceback() -> None:
    """读端关了就是没人在看：退出码 141，stderr 里没有 Python 的追踪。"""
    result = _written_into_a_closed_pipe("-p", "hello", "--script", str(HELLO), *BASE_ARGS)
    assert result.returncode == 141, result.stderr
    stderr = result.stderr.decode()
    assert "Traceback" not in stderr
    assert "BrokenPipeError" not in stderr
    assert "Exception ignored" not in stderr


def test_closed_pipe_in_json_mode_fails_before_the_model_runs() -> None:
    """JSON 的会话头是第一次写：它失败就没必要再发请求。"""
    result = _written_into_a_closed_pipe(
        "--mode", "json", "hello", "--script", str(HELLO), *BASE_ARGS
    )
    assert result.returncode == 141, result.stderr
    stderr = result.stderr.decode()
    assert "Traceback" not in stderr
    assert "BrokenPipeError" not in stderr
