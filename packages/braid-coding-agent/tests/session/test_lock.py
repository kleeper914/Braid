"""会话文件锁：同一文件的第二个写入者在打开阶段就失败。

这里全部是进程内用例，覆盖锁本身与 ``SessionManager`` 的接线；"两个真实进程
抢同一个文件"在 ``tests/cli/test_session_lock.py``。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

import pytest

from braid_ai.types import UserMessage
from braid_coding_agent.session import SessionFileLock, SessionLockedError, SessionManager


def seed_session(tmp: str) -> Path:
    """造一个已经有对话的会话文件，然后放手（模拟"上一个进程写完退出了"）。"""
    manager = SessionManager.create("/proj", os.path.join(tmp, "sessions"))
    manager.append_message(UserMessage(timestamp=1_760_000_000_000, content="上一轮"))
    path = manager.get_session_file()
    assert path is not None
    manager.release_lock()
    return Path(path)


# ------------------------------------------------------------------ 锁本体


def test_lock_file_records_the_holder_pid_and_is_private() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        lock = SessionFileLock(os.path.join(tmp, "s.jsonl"))
        lock.acquire()
        try:
            assert lock.held
            assert lock.lock_path.endswith("s.jsonl.lock")
            record = json.loads(Path(lock.lock_path).read_text(encoding="utf-8"))
            assert record["pid"] == os.getpid()
            # 锁文件只有自己能读：它记录的是占用者，不是共享配置。
            assert Path(lock.lock_path).stat().st_mode & 0o777 == 0o600
        finally:
            lock.release()


def test_second_holder_in_the_same_process_is_rejected() -> None:
    """``flock`` 认的是打开文件描述，同进程的第二个描述符同样被拒。"""
    with tempfile.TemporaryDirectory() as tmp:
        first = SessionFileLock(os.path.join(tmp, "s.jsonl"))
        first.acquire()
        try:
            second = SessionFileLock(os.path.join(tmp, "s.jsonl"))
            with pytest.raises(SessionLockedError) as excinfo:
                second.acquire()
            assert excinfo.value.holder_pid == os.getpid()
            assert "同一个会话文件同一时刻只能有一个写入者" in str(excinfo.value)
            assert second.held is False
        finally:
            first.release()


def test_release_hands_the_lock_over_and_keeps_the_file() -> None:
    """释放只解锁，不删文件：删掉会让后来者锁住另一个 inode。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "s.jsonl")
        first = SessionFileLock(path)
        first.acquire()
        first.release()
        assert first.held is False
        assert Path(first.lock_path).exists()

        second = SessionFileLock(path)
        second.acquire()
        try:
            assert second.held
        finally:
            second.release()


def test_acquire_and_release_are_idempotent() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        lock = SessionFileLock(os.path.join(tmp, "s.jsonl"))
        lock.acquire()
        lock.acquire()
        assert lock.held
        lock.release()
        lock.release()
        assert lock.held is False


# --------------------------------------------------------------- 与管理器接线


def test_opening_a_session_that_is_already_open_is_refused() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = seed_session(tmp)
        holder = SessionManager.open(str(path))
        try:
            with pytest.raises(SessionLockedError):
                SessionManager.open(str(path))
        finally:
            holder.release_lock()
        # 交出去之后同一个文件可以再打开。
        resumed = SessionManager.open(str(path))
        assert resumed.get_entry_count() == 1


def test_lock_is_released_on_demand_and_reported() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = seed_session(tmp)
        manager = SessionManager.open(str(path))
        assert manager.is_locked is True
        manager.release_lock()
        assert manager.is_locked is False


def test_create_locks_only_when_the_file_is_about_to_be_written() -> None:
    """懒落盘：一句话都没说的会话不该留下锁文件，会话文件也不存在。"""
    with tempfile.TemporaryDirectory() as tmp:
        session_dir = os.path.join(tmp, "sessions")
        manager = SessionManager.create("/proj", session_dir)
        assert manager.is_locked is False
        assert list(Path(session_dir).glob("*.lock")) == []

        manager.append_message(UserMessage(timestamp=1_760_000_000_000, content="第一句"))
        assert manager.is_locked is True
        assert len(list(Path(session_dir).glob("*.lock"))) == 1


def test_in_memory_sessions_never_lock() -> None:
    manager = SessionManager.in_memory("/proj")
    manager.append_message(UserMessage(timestamp=1_760_000_000_000, content="hi"))
    assert manager.is_locked is False


def test_open_of_a_missing_path_claims_it_before_writing() -> None:
    """两个进程同时"创建"同一个路径时，第二个要在 open 阶段就失败。"""
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "brand-new.jsonl")
        first = SessionManager.open(path)
        assert first.is_locked is True
        with pytest.raises(SessionLockedError):
            SessionManager.open(path)
        first.release_lock()
        # 文件本身仍然是懒创建的：只开不写不会留下空会话。
        assert not Path(path).exists()
