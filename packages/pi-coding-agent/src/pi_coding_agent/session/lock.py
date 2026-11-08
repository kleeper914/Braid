"""会话文件的跨进程独占锁（S30）。

上游 ``session-manager.ts`` 没有任何锁原语：两个 ``pi --session <同一个文件>``
进程各自把文件读进内存、各自维护"当前叶子"、各自追加，父链就交错成两棵树，
恢复出来的上下文顺序不可预测。这里给会话文件加一把**非阻塞独占锁**，第二个
持有者在打开阶段就失败，而不是等到写坏文件之后。

## 锁的形状

- 锁文件与目标文件同目录，名字是 ``<会话文件>.lock``；
- POSIX 用 ``fcntl.flock(LOCK_EX | LOCK_NB)``，Windows 用 ``msvcrt.locking(LK_NBLCK)``；
- 拿不到就抛 :class:`SessionLockedError`，消息里带占用者的 pid；
- 锁的生命周期是 :class:`~pi_coding_agent.session.manager.SessionManager` 的生命周期，
  ``release_lock()`` 或进程退出时释放。

## 为什么锁文件不删

``flock`` 锁在**打开文件描述**上，不在路径上。删掉锁文件会让后来者创建一个新的
inode 并锁住它，而第一个进程仍然锁着旧 inode——两边都以为自己独占，这正是锁要
防的事。所以 ``release()`` 只解锁并关闭描述符，锁文件留在磁盘上；它只有几十字节，
内容只是给排错用的 pid，不承载任何状态。

不用「``O_EXCL`` 创建 + 进程退出时删除」那一套的理由是崩溃残留：进程被
``SIGKILL`` 之后没人删文件，下一个进程会因为一个死进程的残留文件永久打不开会话。
``flock`` 由内核在描述符关闭时释放，崩溃不留后遗症。

## 描述符为什么包一层 ``FileIO``

裸 ``os.open`` 返回的整数描述符在对象被回收时不会关闭，锁会一直挂到进程结束；
包成 :class:`io.FileIO` 之后，"管理器对象没了"就等于"描述符关了"等于"锁放了"。
显式 ``release_lock()`` 仍是确定性路径，垃圾回收只是不给悬着的锁留活口。
"""

from __future__ import annotations

import errno
import json
import os
import sys
import time
from io import FileIO
from typing import Final

from pi_ai.types import JsonValue

if sys.platform == "win32":  # pragma: no cover - 开发与 CI 都在 POSIX 上
    import msvcrt
else:
    import fcntl

__all__ = ["LOCK_SUFFIX", "SessionFileLock", "SessionLockedError"]

#: 锁文件的扩展名。与目标文件同目录，便于人工定位。
LOCK_SUFFIX: Final[str] = ".lock"

#: 锁文件里记录占用者信息的长度上限。超出的内容一律忽略。
_HOLDER_READ_LIMIT: Final[int] = 512


class SessionLockedError(RuntimeError):
    """会话文件已被另一个写入者占用。

    :param path: 会话文件路径。
    :param lock_path: 锁文件路径。
    :param holder_pid: 锁文件里记录的占用者 pid；读不出来时为 ``None``。
    """

    def __init__(self, path: str, lock_path: str, holder_pid: int | None) -> None:
        self.path = path
        self.lock_path = lock_path
        self.holder_pid = holder_pid
        who = f"进程 {holder_pid}" if holder_pid is not None else "另一个进程"
        super().__init__(
            f"会话文件已被{who}占用：{path}\n"
            f"锁文件：{lock_path}\n"
            "同一个会话文件同一时刻只能有一个写入者。请先结束占用它的进程，"
            "或者用 --session 指定别的会话文件。"
        )


def _try_lock(descriptor: int) -> bool:
    """尝试取独占锁。已被占用返回 ``False``，其余错误照常抛出。"""
    if sys.platform == "win32":  # pragma: no cover
        os.lseek(descriptor, 0, os.SEEK_SET)
        try:
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EDEADLK):
                return False
            raise
        return True
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(descriptor: int) -> None:
    """释放独占锁。未持有时是空操作。"""
    if sys.platform == "win32":  # pragma: no cover
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        return
    fcntl.flock(descriptor, fcntl.LOCK_UN)


def _read_holder(handle: FileIO) -> int | None:
    """从锁文件里读占用者 pid。文件坏了或没有记录时返回 ``None``。"""
    handle.seek(0)
    raw = handle.read(_HOLDER_READ_LIMIT)
    if not raw:
        return None
    try:
        parsed: JsonValue = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    pid = parsed.get("pid")
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


def _write_holder(handle: FileIO) -> None:
    """把本进程的 pid 写进锁文件，让下一个撞锁的进程能说出"是谁占着"。"""
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    payload = json.dumps({"pid": os.getpid(), "acquiredAt": stamp}, ensure_ascii=False)
    handle.seek(0)
    handle.truncate(0)
    handle.write(payload.encode("utf-8"))


class SessionFileLock:
    """``<会话文件>.lock`` 上的一把非阻塞独占锁。"""

    def __init__(self, session_file: str) -> None:
        self._session_file = os.path.abspath(session_file)
        self._lock_path = self._session_file + LOCK_SUFFIX
        self._handle: FileIO | None = None

    @property
    def session_file(self) -> str:
        return self._session_file

    @property
    def lock_path(self) -> str:
        """锁文件路径。测试与排错用。"""
        return self._lock_path

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self) -> None:
        """取锁。已被占用时抛 :class:`SessionLockedError`（不等待、不重试）。

        :raises SessionLockedError: 另一个进程或本进程的另一个管理器正持有锁。
        """
        if self._handle is not None:
            return
        descriptor = os.open(self._lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        handle = FileIO(descriptor, "r+", closefd=True)
        if not _try_lock(handle.fileno()):
            holder = _read_holder(handle)
            handle.close()
            raise SessionLockedError(self._session_file, self._lock_path, holder)
        self._handle = handle
        _write_holder(handle)

    def release(self) -> None:
        """释放锁（幂等）。锁文件留在磁盘上，理由见模块文档。"""
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        _unlock(handle.fileno())
        handle.close()
