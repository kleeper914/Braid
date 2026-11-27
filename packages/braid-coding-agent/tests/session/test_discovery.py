"""会话发现：从会话目录读出可以续接的清单。

用真实的 :class:`SessionManager` 写文件，再用 :func:`list_sessions` 读回来：摘要里
每一个字段都必须来自文件内容，读错一处（名字、首条提问、最后活动时间）就会让用户
在续接列表里认错会话。
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_ai.types import AssistantMessage, TextContent, Usage, UserMessage
from braid_ai.utils.clock import FakeClock
from braid_coding_agent.session.discovery import (
    SessionSummary,
    list_sessions,
    read_session_summary,
)
from braid_coding_agent.session.entries import SessionFormatError
from braid_coding_agent.session.manager import SessionManager

MS_0 = 1_767_225_600_000  # 2026-01-01T00:00:00.000Z


@pytest.fixture()
def session_dir() -> Iterator[str]:
    with tempfile.TemporaryDirectory() as tmp:
        yield tmp


def new_session(directory: str, *, now_ms: int = MS_0, cwd: str = "/proj") -> SessionManager:
    return SessionManager.create(
        cwd, directory, clock=FakeClock(now=now_ms, monotonic=0), session_id=f"s{now_ms}"
    )


def say(manager: SessionManager, question: str, answer: str) -> None:
    manager.append_message(UserMessage(timestamp=1, content=question))
    manager.append_message(
        AssistantMessage(
            timestamp=2,
            content=[TextContent(text=answer)],
            api="openai-completions",
            provider="deepseek",
            model="deepseek-chat",
            usage=Usage(input=1, output=1, total_tokens=2),
            stop_reason="stop",
        )
    )


def test_empty_directory_lists_nothing(session_dir: str) -> None:
    listing = list_sessions(session_dir)
    assert listing.sessions == ()
    assert listing.skipped == ()
    assert listing.total == 0


def test_missing_directory_lists_nothing(tmp_path: Path) -> None:
    listing = list_sessions(str(tmp_path / "nope"))
    assert listing.sessions == ()
    assert listing.total == 0


def test_summary_reads_header_name_and_first_user_message(session_dir: str) -> None:
    manager = new_session(session_dir)
    say(manager, "帮我改一下构建脚本", "好")
    manager.append_session_info("构建脚本整理")
    path = manager.get_session_file()
    assert path is not None
    manager.release_lock()

    summary = read_session_summary(path)
    assert summary.session_id == f"s{MS_0}"
    assert summary.cwd == "/proj"
    assert summary.name == "构建脚本整理"
    assert summary.first_user_message == "帮我改一下构建脚本"
    assert summary.messages == 2
    assert summary.version == 3
    # 名字优先于首条提问：用户起了名字就是在告诉别人"这份会话叫什么"。
    assert summary.title() == "构建脚本整理"


def test_title_falls_back_to_first_message_then_id(session_dir: str) -> None:
    named = new_session(session_dir, now_ms=MS_0)
    say(named, "第一个问题", "回答")
    named.release_lock()
    plain = read_session_summary(named.get_session_file() or "")
    assert plain.title() == "第一个问题"

    silent = new_session(session_dir, now_ms=MS_0 + 1000)
    silent.append_model_change("deepseek", "deepseek-chat")
    silent.flush()
    path = silent.get_session_file()
    assert path is not None
    silent.release_lock()
    empty = read_session_summary(path)
    assert empty.first_user_message is None
    assert empty.title() == empty.session_id


def test_listing_sorts_by_last_activity_not_by_creation(session_dir: str) -> None:
    older = new_session(session_dir, now_ms=MS_0)
    say(older, "先建的会话", "回答")
    older.release_lock()

    newer = new_session(session_dir, now_ms=MS_0 + 60_000)
    say(newer, "后建的会话", "回答")
    newer.release_lock()

    # 先建的会话最后又追加了一条：它才是最近活动的那一份。
    resumed = SessionManager.open(older.get_session_file() or "")
    say(resumed, "继续聊", "好")
    resumed.release_lock()

    listing = list_sessions(session_dir)
    assert [item.title() for item in listing.sessions] == ["先建的会话", "后建的会话"]
    assert listing.total == 2


def test_limit_truncates_after_sorting_and_reports_total(session_dir: str) -> None:
    for index in range(3):
        manager = new_session(session_dir, now_ms=MS_0 + index * 1000)
        say(manager, f"第 {index} 个会话", "回答")
        manager.release_lock()

    listing = list_sessions(session_dir, limit=2)
    assert [item.title() for item in listing.sessions] == ["第 2 个会话", "第 1 个会话"]
    assert listing.total == 3


def test_limit_must_be_positive(session_dir: str) -> None:
    with pytest.raises(ValueError):
        list_sessions(session_dir, limit=0)


def test_truncated_tail_is_tolerated(session_dir: str) -> None:
    manager = new_session(session_dir)
    say(manager, "写完就崩", "回答")
    path = manager.get_session_file()
    assert path is not None
    manager.release_lock()
    with open(path, "a", encoding="utf-8") as handle:
        handle.write('{"type":"message","id":"half')

    summary = read_session_summary(path)
    assert summary.first_user_message == "写完就崩"


def test_corrupt_middle_line_marks_the_file_skipped(session_dir: str) -> None:
    good = new_session(session_dir, now_ms=MS_0)
    say(good, "完好的会话", "回答")
    good.release_lock()

    broken = new_session(session_dir, now_ms=MS_0 + 1000)
    say(broken, "坏掉的会话", "回答")
    broken_path = broken.get_session_file()
    assert broken_path is not None
    broken.release_lock()
    lines = Path(broken_path).read_text(encoding="utf-8").splitlines()
    lines.insert(1, "这不是 JSON")
    Path(broken_path).write_text("\n".join(lines) + "\n", encoding="utf-8")

    listing = list_sessions(session_dir)
    assert [item.title() for item in listing.sessions] == ["完好的会话"]
    assert len(listing.skipped) == 1
    assert "不是合法 JSON" in listing.skipped[0].reason
    assert listing.total == 2


def test_non_session_files_are_reported_not_hidden(session_dir: str) -> None:
    Path(session_dir, "notes.jsonl").write_text('{"type":"custom","id":"x"}\n', encoding="utf-8")
    Path(session_dir, "readme.md").write_text("不是会话\n", encoding="utf-8")

    listing = list_sessions(session_dir)
    assert listing.sessions == ()
    # .md 不是会话文件，连候选都不是；.jsonl 里没有会话头则要报出来。
    assert [Path(item.path).name for item in listing.skipped] == ["notes.jsonl"]
    assert listing.total == 1


def test_summary_of_a_file_without_header_raises(session_dir: str) -> None:
    path = os.path.join(session_dir, "raw.jsonl")
    Path(path).write_text(json.dumps({"type": "message", "id": "a"}) + "\n", encoding="utf-8")
    with pytest.raises(SessionFormatError):
        read_session_summary(path)


def test_empty_file_is_an_error(session_dir: str) -> None:
    path = os.path.join(session_dir, "empty.jsonl")
    Path(path).write_text("", encoding="utf-8")
    with pytest.raises(SessionFormatError):
        read_session_summary(path)


def test_long_first_message_is_clipped_to_one_line(session_dir: str) -> None:
    manager = new_session(session_dir)
    say(manager, "第一行\n" + "很长的描述" * 30, "回答")
    path = manager.get_session_file()
    assert path is not None
    manager.release_lock()

    summary: SessionSummary = read_session_summary(path)
    assert summary.first_user_message is not None
    assert "\n" not in summary.first_user_message
    assert summary.first_user_message.endswith("…")
    assert len(summary.first_user_message) <= 60
