"""会话文件在服务重启后仍然可用。

HTTP 服务与 CLI 共用 ``SessionManager`` 与会话目录：会话文件、锁、条目格式都是同
一份。这条性质只有跨进程才能验：起一个服务写会话，停掉，再起一个服务把它打开。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from _serve_process import HELLO, ServeProcess

from braid_coding_agent.sdk import BraidApiError, BraidClient


def _serve(session_dir: Path, *, no_session: bool = False) -> ServeProcess:
    args = [
        "--port",
        "0",
        "--model",
        "faux/faux-1",
        "--script",
        str(HELLO),
        "--no-mcp",
        "--no-context-files",
        "--session-dir",
        str(session_dir),
    ]
    if no_session:
        args.append("--no-session")
    return ServeProcess(*args)


@pytest.fixture()
def session_dir(tmp_path: Path) -> Iterator[Path]:
    directory = tmp_path / "sessions"
    directory.mkdir()
    yield directory


def test_session_survives_a_restart(session_dir: Path) -> None:
    with _serve(session_dir) as first, BraidClient(first.url, token="test-token") as client:
        session = client.create_session(name="跨重启")
        client.run(session.id, "你好")
        path = client.get_session(session.id).path
        assert path is not None
        assert os.path.exists(path)

    # 进程退出后锁被释放，另一个进程能打开同一个会话。
    with _serve(session_dir) as second, BraidClient(second.url, token="test-token") as client:
        listed = client.list_sessions()
        assert [item.id for item in listed] == [session.id]
        assert listed[0].live is False
        assert listed[0].name == "跨重启"
        assert listed[0].message_count == 2

        resumed = client.get_session(session.id)
        assert resumed.live is True
        messages = client.messages(session.id)
        assert [message["role"] for message in messages] == ["system", "user", "assistant"]
        assert "faux 模型" in client.run(session.id, "再说一次").text


def test_delete_removes_the_session_file(session_dir: Path) -> None:
    with _serve(session_dir) as server, BraidClient(server.url, token="test-token") as client:
        session = client.create_session()
        client.run(session.id, "你好")
        path = client.get_session(session.id).path
        assert path is not None and os.path.exists(path)
        client.delete_session(session.id)
        assert not os.path.exists(path)
        assert client.list_sessions() == []


def test_no_session_writes_nothing(session_dir: Path) -> None:
    with (
        _serve(session_dir, no_session=True) as server,
        BraidClient(server.url, token="test-token") as client,
    ):
        session = client.create_session()
        client.run(session.id, "你好")
        assert "sessionFile" not in client.state(session.id)
    assert list(session_dir.iterdir()) == []


def test_create_with_parent_and_fork(session_dir: Path) -> None:
    with _serve(session_dir) as server, BraidClient(server.url, token="test-token") as client:
        parent = client.create_session(name="父")
        client.run(parent.id, "你好")
        assert parent.path is not None

        child = client.create_session(name="子", parent=parent.id)
        # 头里记的是父会话的文件路径，客户端据此能直接打开父会话。
        assert child.parent_session == parent.path

        forked = client.fork_session(parent.id)
        assert forked.id != parent.id
        assert forked.parent_session == parent.path
        assert forked.message_count == client.get_session(parent.id).message_count


def test_two_servers_cannot_open_the_same_session(session_dir: Path) -> None:
    with (
        _serve(session_dir) as first,
        _serve(session_dir) as second,
        BraidClient(first.url, token="test-token") as client,
        BraidClient(second.url, token="test-token") as other,
    ):
        session = client.create_session()
        client.run(session.id, "你好")
        # 第二个进程拿到的是同一个文件锁的冲突，而不是"会话不存在"。
        with pytest.raises(BraidApiError) as excinfo:
            other.get_session(session.id)
        assert excinfo.value.status == 409
        assert excinfo.value.code == "conflict"
