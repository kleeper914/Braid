"""``--continue``：续接当前目录最近活动的会话。

两层：参数层的互斥判定（不建会话、不连端点就报错），以及进程级的续接——第二个进程
必须接在同一个文件上，而不是另开一份。进程级用例用 faux，模型是假的，会话文件是真的。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from braid_ai import FakeClock
from braid_ai.types import AssistantMessage, TextContent, Usage, UserMessage
from braid_coding_agent.cli import CliError, parse_args, run_cli
from braid_coding_agent.session.manager import SessionManager

ROOT = Path(__file__).resolve().parents[2]
HELLO = ROOT / "fixtures" / "scripts" / "hello.json"


def test_parse_continue_flag() -> None:
    assert parse_args(["-c"]).continue_session is True
    assert parse_args(["--continue"]).continue_session is True
    assert parse_args([]).continue_session is False
    # -c 不吞下一个参数：后面的位置参数仍然是提示。
    args = parse_args(["-c", "接着聊"])
    assert args.messages == ["接着聊"]


async def test_continue_rejects_session_and_no_session() -> None:
    with pytest.raises(CliError, match="互斥"):
        await run_cli(["-p", "hello", "--continue", "--session", "/nope.jsonl"])
    with pytest.raises(CliError, match="互斥"):
        await run_cli(["-p", "hello", "--continue", "--no-session"])


async def test_serve_rejects_continue() -> None:
    with pytest.raises(CliError, match="按需打开"):
        await run_cli(
            [
                "serve",
                "--model",
                "faux/faux-1",
                "--script",
                str(HELLO),
                "--no-mcp",
                "--no-context-files",
                "--continue",
            ]
        )


async def test_continue_without_any_session_explains_the_directory(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions"
    with pytest.raises(CliError) as excinfo:
        await run_cli(
            [
                "-p",
                "hello",
                "--continue",
                "--session-dir",
                str(session_dir),
                "--cwd",
                str(tmp_path),
                "--model",
                "faux/faux-1",
                "--script",
                str(HELLO),
                "--no-mcp",
                "--no-context-files",
            ]
        )
    message = str(excinfo.value)
    assert "--continue 没有可续接的会话" in message
    # 报错要带上目录，否则用户不知道该去哪儿找。
    assert str(session_dir.resolve()) in message


def run_cli_process(*args: str, run_in: Path = ROOT) -> subprocess.CompletedProcess[str]:
    """跑一个真实的 CLI 进程。``run_in`` 是进程的工作目录（要能 import 到包），
    会话所在的目录由 ``--cwd`` 指定。"""
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "braid_coding_agent.cli",
            "--model",
            "faux/faux-1",
            "--script",
            str(HELLO),
            "--no-mcp",
            "--no-context-files",
            *args,
        ],
        capture_output=True,
        text=True,
        cwd=str(run_in),
        timeout=120.0,
    )


def session_files(session_dir: Path) -> list[Path]:
    return sorted(session_dir.glob("*.jsonl"))


def test_continue_appends_to_the_same_session_file(tmp_path: Path) -> None:
    session_dir = tmp_path / "sessions"
    work = tmp_path / "work"
    work.mkdir()

    first = run_cli_process(
        "-p",
        "第一问",
        "--session-dir",
        str(session_dir),
        "--cwd",
        str(work),
    )
    assert first.returncode == 0, first.stderr
    files = session_files(session_dir)
    assert len(files) == 1

    second = run_cli_process(
        "--continue",
        "-p",
        "第二问",
        "--session-dir",
        str(session_dir),
        "--cwd",
        str(work),
    )
    assert second.returncode == 0, second.stderr
    # 续接，不是新开：目录里仍然只有一份会话文件。
    assert session_files(session_dir) == files
    assert "续接会话" in second.stderr

    entries = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
    questions = [
        "".join(block["text"] for block in entry["message"]["content"] if block["type"] == "text")
        for entry in entries
        if entry.get("type") == "message" and entry["message"]["role"] == "user"
    ]
    assert questions == ["第一问", "第二问"]


def test_continue_picks_the_most_recent_session(tmp_path: Path) -> None:
    """两份会话都在时，续接的是最后活动的那一份。

    这两份会话手工造：``--script`` 的 faux 模式用固定时钟，进程自己建的会话时间戳
    全都一样，排序就退化成比会话 id 了。
    """
    session_dir = tmp_path / "sessions"
    work = tmp_path / "work"
    work.mkdir()
    older = make_session(session_dir, work, 1_760_000_000_000, "旧的会话", "older")
    newer = make_session(session_dir, work, 1_760_000_060_000, "新的会话", "newer")

    third = run_cli_process(
        "--continue",
        "-p",
        "续在最新那份",
        "--session-dir",
        str(session_dir),
        "--cwd",
        str(work),
    )
    assert third.returncode == 0, third.stderr
    assert str(newer) in third.stderr
    # 续接的那份接上了新的一轮，旧的没被动过。
    assert "续在最新那份" in newer.read_text(encoding="utf-8")
    assert "续在最新那份" not in older.read_text(encoding="utf-8")
    assert session_files(session_dir) == [older, newer]


def make_session(
    session_dir: Path, work: Path, now_ms: int, question: str, session_id: str
) -> Path:
    """手工造一份会话文件，时间戳可控。"""
    manager = SessionManager.create(
        str(work), str(session_dir), clock=FakeClock(now=now_ms), session_id=session_id
    )
    manager.append_message(UserMessage(timestamp=now_ms, content=question))
    manager.append_message(
        AssistantMessage(
            timestamp=now_ms + 1,
            content=[TextContent(text="旧回答")],
            api="faux",
            provider="faux",
            model="faux-1",
            usage=Usage(input=1, output=1, total_tokens=2),
            stop_reason="stop",
        )
    )
    path = manager.get_session_file()
    assert path is not None
    manager.release_lock()
    return Path(path)
