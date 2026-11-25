"""工具完整输出的落盘目录与保留策略。

``bash`` 超过展示上限时把原始字节写进文件，路径进工具结果。这些文件必须有一个
确定的归属与生命周期，否则长会话每跑一条大命令就留下一个孤儿。

三条规则：

1. **按会话归属**。落盘文件放在 ``<会话目录>/<会话 id>/outputs/``；内存会话用
   ``<系统临时目录>/braid-session-outputs/<会话 id>/outputs/``，进程结束时整体删除。
2. **按数量收敛**。同一会话只保留最近 :data:`DEFAULT_KEPT_OUTPUT_FILES` 个文件，
   新建时删掉最旧的。恢复会话时先按修改时间接管目录里已有的文件，否则数量上限
   会在每次重启后重新计算。
3. **按时间清扫**。会话开始前扫一遍同级会话目录，删除超过
   :data:`DEFAULT_OUTPUT_RETENTION_DAYS` 天的输出，并顺手移除空掉的会话目录。

``keep=True`` 同时关掉后两条：不裁剪、不清扫、不删除。它是留给"这份输出我要留着
排查问题"的出口。
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Final, Protocol

#: 一个会话最多保留多少个完整输出文件。超出时删最旧的。
DEFAULT_KEPT_OUTPUT_FILES: Final[int] = 20

#: 会话结束后输出文件还能留多久（天）。
DEFAULT_OUTPUT_RETENTION_DAYS: Final[float] = 7.0

_OUTPUT_DIR_NAME: Final[str] = "outputs"
_TEMP_ROOT_NAME: Final[str] = "braid-session-outputs"
_SECONDS_PER_DAY: Final[float] = 86_400.0


class SessionLike(Protocol):
    """本模块需要的会话能力。只取三个只读方法，避免让工具层依赖会话实现。"""

    def is_persisted(self) -> bool: ...

    def get_session_dir(self) -> str: ...

    def get_session_id(self) -> str: ...


class ToolOutputStore:
    """一个会话的输出文件目录。只在事件循环线程里用。

    :param directory: 文件落在这里；第一次写文件时才创建。
    :param keep_recent: 最多保留多少个文件，必须为正数。
    :param keep: 为真时永不删除任何文件。
    :param ephemeral: 为真时 :meth:`release` 删除整个目录（内存会话）。
    """

    __slots__ = (
        "_directory",
        "_ephemeral",
        "_keep",
        "_keep_recent",
        "_open",
        "_paths",
        "_prepared",
    )

    def __init__(
        self,
        directory: str,
        *,
        keep_recent: int = DEFAULT_KEPT_OUTPUT_FILES,
        keep: bool = False,
        ephemeral: bool = False,
    ) -> None:
        if keep_recent < 1:
            raise ValueError(f"keep_recent 必须是正整数，收到 {keep_recent}")
        self._directory = os.path.abspath(directory)
        self._keep_recent = keep_recent
        self._keep = keep
        self._ephemeral = ephemeral
        self._paths: list[str] = []
        self._open: set[str] = set()
        self._prepared = False

    @classmethod
    def for_session(
        cls,
        session: SessionLike,
        *,
        keep: bool = False,
        keep_recent: int = DEFAULT_KEPT_OUTPUT_FILES,
        retention_days: float = DEFAULT_OUTPUT_RETENTION_DAYS,
        now: float | None = None,
        memory_root: str | None = None,
    ) -> ToolOutputStore:
        """按会话的落盘方式决定目录，并清掉同级会话里过期的输出。

        :param memory_root: 内存会话的临时根；``None`` 表示系统临时目录下的
            ``braid-session-outputs``。测试用它把产物圈在自己的目录里。
        """
        parent = _session_parent_dir(session, memory_root)
        ephemeral = not session.is_persisted()
        if not keep:
            sweep_expired_outputs(parent, max_age_days=retention_days, now=now)
        return cls(
            os.path.join(parent, session.get_session_id(), _OUTPUT_DIR_NAME),
            keep_recent=keep_recent,
            keep=keep,
            ephemeral=ephemeral,
        )

    @property
    def directory(self) -> str:
        return self._directory

    def open_output_file(self, prefix: str, suffix: str = ".log") -> tuple[str, int]:
        """新建一个输出文件，返回 ``(绝对路径, 文件描述符)``。

        描述符交给调用方写，写完要调 :meth:`close_output_file` 登记。
        """
        self._prepare()
        descriptor, path = tempfile.mkstemp(prefix=f"{prefix}-", suffix=suffix, dir=self._directory)
        self._paths.append(path)
        self._open.add(path)
        self.prune()
        return path, descriptor

    def close_output_file(self, path: str) -> None:
        """登记"这个文件已经写完"。正在写的文件不会被裁剪策略删掉。"""
        self._open.discard(path)

    def write_output(self, data: bytes, *, prefix: str, suffix: str = ".log") -> str:
        """一次写完一段内容，返回路径。

        与 :meth:`open_output_file` 的区别只在于调用方不需要自己管描述符：截断后
        写全文、二进制资源落盘这两条路径都是"拿到完整的字节，写完就算"，开一个
        描述符再手工关掉只会多一处漏关的机会。
        """
        path, descriptor = self.open_output_file(prefix, suffix)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        self.close_output_file(path)
        return path

    def prune(self) -> list[str]:
        """按数量上限删掉最旧的文件，返回被删的路径。"""
        if self._keep:
            return []
        removed: list[str] = []
        for path in list(self._paths):
            if len(self._paths) <= self._keep_recent:
                break
            if path in self._open:
                continue
            self._paths.remove(path)
            _unlink(path)
            removed.append(path)
        return removed

    def release(self) -> None:
        """会话结束。内存会话删掉整个目录，落盘会话把文件留给保留期。"""
        if self._keep or not self._ephemeral:
            return
        if os.path.isdir(self._directory):
            shutil.rmtree(self._directory)
            _remove_if_empty(os.path.dirname(self._directory))

    def files(self) -> list[str]:
        """当前目录里的文件，按修改时间从旧到新。"""
        return list(self._paths)

    def _prepare(self) -> None:
        """建目录，并把目录里已有的文件按修改时间接管进来（恢复会话时）。"""
        if self._prepared:
            return
        os.makedirs(self._directory, mode=0o700, exist_ok=True)
        existing = [
            entry.path
            for entry in os.scandir(self._directory)
            if entry.is_file(follow_symlinks=False)
        ]
        existing.sort(key=os.path.getmtime)
        self._paths = existing
        self._prepared = True


def sweep_expired_outputs(
    parent: str,
    *,
    max_age_days: float = DEFAULT_OUTPUT_RETENTION_DAYS,
    now: float | None = None,
) -> list[str]:
    """删除 ``parent`` 下各会话里超过保留期的输出目录，返回被删的路径。

    ``parent`` 是装会话目录的那一层：落盘会话的 ``--<cwd>--`` 目录，或内存会话的
    临时根。判据是输出目录自己的修改时间——文件只在创建时写一次。
    """
    if not os.path.isdir(parent):
        return []
    cutoff = (time.time() if now is None else now) - max_age_days * _SECONDS_PER_DAY
    removed: list[str] = []
    for session_dir in _subdirectories(parent):
        outputs = os.path.join(session_dir, _OUTPUT_DIR_NAME)
        if not os.path.isdir(outputs):
            continue
        if os.path.getmtime(outputs) >= cutoff:
            continue
        shutil.rmtree(outputs)
        removed.append(outputs)
        _remove_if_empty(session_dir)
    return removed


def _session_parent_dir(session: SessionLike, memory_root: str | None) -> str:
    """装会话目录的那一层，与 :func:`sweep_expired_outputs` 的 ``parent`` 同义。"""
    if session.is_persisted():
        return session.get_session_dir()
    root = memory_root if memory_root is not None else tempfile.gettempdir()
    return os.path.join(root, _TEMP_ROOT_NAME)


def _subdirectories(parent: str) -> list[str]:
    return [entry.path for entry in os.scandir(parent) if entry.is_dir(follow_symlinks=False)]


def _unlink(path: str) -> None:
    """删文件。``missing_ok`` 说明的是意图：这个文件可能已经被另一个进程删掉。"""
    Path(path).unlink(missing_ok=True)


def _remove_if_empty(path: str) -> None:
    if os.path.isdir(path) and not os.listdir(path):
        os.rmdir(path)


__all__ = [
    "DEFAULT_KEPT_OUTPUT_FILES",
    "DEFAULT_OUTPUT_RETENTION_DAYS",
    "SessionLike",
    "ToolOutputStore",
    "sweep_expired_outputs",
]
