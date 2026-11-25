"""完整输出的归属目录、数量上限与保留期。

三条策略各有一组断言，全部看文件系统状态而不是返回文本：

1. **归属**：落盘会话在 ``<会话目录>/<会话 id>/outputs/``，内存会话在临时根下；
2. **数量**：超过 ``keep_recent`` 时删最旧的，正在写的文件不删；
3. **保留期**：会话开始时清掉同级会话里过期的输出目录，空掉的会话目录一起移除。

``bash`` 与仓库的接线在 ``test_bash.py``；这里只测仓库本身。
"""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from braid_coding_agent.session.manager import SessionManager
from braid_coding_agent.tools.output_store import (
    DEFAULT_OUTPUT_RETENTION_DAYS,
    ToolOutputStore,
    sweep_expired_outputs,
)

SECONDS_PER_DAY = 86_400.0


@pytest.fixture()
def root() -> Iterator[Path]:
    """临时根。用 ``tempfile`` 而不是 ``tmp_path``：后者的固定父目录在受限沙箱里建不出来。"""
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


@pytest.fixture()
def session_dir(root: Path) -> Path:
    return root / "sessions" / "--work--"


@pytest.fixture()
def memory_root(root: Path) -> str:
    """内存会话的输出根；所有用例都把它指向自己的临时目录。"""
    return str(root / "temp")


def _write(store: ToolOutputStore, size: int = 8) -> str:
    """向仓库要一个文件并写满，模拟一次超限命令。"""
    path, descriptor = store.open_output_file("braid-bash")
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(b"x" * size)
    store.close_output_file(path)
    return path


# ------------------------------------------------------------------ 归属目录


def test_persisted_session_writes_beside_its_session_file(session_dir: Path) -> None:
    manager = SessionManager.create(str(session_dir.parent), str(session_dir))
    store = ToolOutputStore.for_session(manager)

    path = _write(store)

    expected = os.path.join(str(session_dir), manager.get_session_id(), "outputs")
    assert store.directory == expected
    assert Path(path).parent == Path(expected)
    assert Path(path).is_absolute()


def test_memory_session_writes_under_the_temp_root(session_dir: Path, memory_root: str) -> None:
    manager = SessionManager.in_memory(session_dir.as_posix())

    store = ToolOutputStore.for_session(manager, memory_root=memory_root)

    assert store.directory == os.path.join(
        memory_root, "braid-session-outputs", manager.get_session_id(), "outputs"
    )


def test_nothing_is_created_before_the_first_oversized_command(session_dir: Path) -> None:
    """小命令不落盘，也就不该留下空目录。"""
    manager = SessionManager.create(str(session_dir.parent), str(session_dir))
    store = ToolOutputStore.for_session(manager)

    assert not os.path.exists(store.directory)
    assert store.files() == []


# ------------------------------------------------------------------ 数量上限


def test_oldest_files_are_dropped_beyond_the_limit(session_dir: Path) -> None:
    manager = SessionManager.create(str(session_dir.parent), str(session_dir))
    store = ToolOutputStore.for_session(manager, keep_recent=3)

    paths = [_write(store) for _ in range(5)]

    remaining = sorted(store.files())
    assert remaining == sorted(paths[2:])
    assert not Path(paths[0]).exists()
    assert not Path(paths[1]).exists()
    assert all(Path(path).exists() for path in paths[2:])


def test_a_file_still_being_written_survives_pruning(session_dir: Path) -> None:
    """并行工具调用时另一个累积器还在写：删掉它会让 ``read_full_output`` 直接失败。"""
    manager = SessionManager.create(str(session_dir.parent), str(session_dir))
    store = ToolOutputStore.for_session(manager, keep_recent=2)
    older = [_write(store) for _ in range(2)]

    open_path, descriptor = store.open_output_file("braid-bash")
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(b"still writing")

    # 上限是 2，所以最旧的那个先走；正在写的那个留着。
    assert not Path(older[0]).exists()
    assert Path(older[1]).exists()
    assert Path(open_path).exists()

    store.close_output_file(open_path)
    _write(store)

    assert not Path(older[1]).exists()
    assert Path(open_path).exists()


def test_resuming_a_session_reclaims_the_files_already_there(session_dir: Path) -> None:
    """新进程里的仓库实例必须把目录里已有的文件算进上限，否则重启等于清空计数。"""
    first = ToolOutputStore.for_session(
        SessionManager.create(str(session_dir.parent), str(session_dir))
    )
    before = [_write(first) for _ in range(3)]

    resumed = ToolOutputStore(first.directory, keep_recent=3)
    after = _write(resumed)

    assert len(resumed.files()) == 3
    assert not Path(before[0]).exists()
    assert Path(after).exists()
    assert sum(1 for entry in os.scandir(resumed.directory) if entry.is_file()) == 3


# ------------------------------------------------------------------ 保留期


def test_expired_output_directories_are_swept(session_dir: Path) -> None:
    stale = session_dir / "old-session" / "outputs"
    fresh = session_dir / "new-session" / "outputs"
    stale.mkdir(parents=True)
    fresh.mkdir(parents=True)
    (stale / "braid-bash-1.log").write_text("old", encoding="utf-8")
    (fresh / "braid-bash-2.log").write_text("new", encoding="utf-8")
    old = time.time() - (DEFAULT_OUTPUT_RETENTION_DAYS + 1) * SECONDS_PER_DAY
    os.utime(stale, (old, old))

    removed = sweep_expired_outputs(str(session_dir))

    assert removed == [str(stale)]
    assert not stale.exists()
    assert not (session_dir / "old-session").exists(), "空掉的会话目录要一起移除"
    assert fresh.exists()


def test_sweeping_an_empty_or_missing_root_is_a_no_op(session_dir: Path) -> None:
    assert sweep_expired_outputs(str(session_dir)) == []
    assert sweep_expired_outputs(str(session_dir / "missing")) == []


def test_session_start_sweeps_before_writing(session_dir: Path) -> None:
    """清扫挂在"取仓库"这一步：用户不必手动跑清理命令。"""
    stale = session_dir / "old-session" / "outputs"
    stale.mkdir(parents=True)
    old = time.time() - 30 * SECONDS_PER_DAY
    os.utime(stale, (old, old))

    manager = SessionManager.create(str(session_dir.parent), str(session_dir))
    ToolOutputStore.for_session(manager)

    assert not stale.exists()


# ------------------------------------------------------------------ 释放


def test_memory_session_deletes_its_outputs_on_release(session_dir: Path, memory_root: str) -> None:
    store = ToolOutputStore.for_session(
        SessionManager.in_memory(session_dir.as_posix()), memory_root=memory_root
    )
    path = _write(store)

    store.release()

    assert not Path(path).exists()
    assert not os.path.exists(store.directory)
    assert not os.path.exists(os.path.dirname(store.directory)), "会话目录也要收掉"


def test_persisted_session_keeps_its_outputs_after_release(session_dir: Path) -> None:
    """会话恢复后工具结果里的路径仍然有效，所以落盘会话不在这里删文件。"""
    store = ToolOutputStore.for_session(
        SessionManager.create(str(session_dir.parent), str(session_dir))
    )
    path = _write(store)

    store.release()

    assert Path(path).exists()


def test_keep_disables_pruning_sweeping_and_release(session_dir: Path, memory_root: str) -> None:
    old = time.time() - 30 * SECONDS_PER_DAY
    memory_parent = Path(memory_root) / "braid-session-outputs"
    memory_parent.mkdir(parents=True)
    stale = memory_parent / "old-session" / "outputs"
    stale.mkdir(parents=True)
    os.utime(stale, (old, old))

    store = ToolOutputStore.for_session(
        SessionManager.in_memory(session_dir.as_posix()),
        keep=True,
        keep_recent=1,
        memory_root=memory_root,
    )
    paths = [_write(store) for _ in range(3)]

    assert len(paths) == 3
    assert all(Path(path).exists() for path in paths)
    assert stale.exists(), "keep 时连清扫都不做"

    store.release()
    assert all(Path(path).exists() for path in paths)


def test_keep_recent_must_be_positive(session_dir: Path) -> None:
    with pytest.raises(ValueError, match="keep_recent"):
        ToolOutputStore(str(session_dir / "outputs"), keep_recent=0)


def test_write_output_writes_once_and_counts_towards_the_limit(root: Path) -> None:
    """一次写完的接口同样受数量上限约束：截断全文不能变成不受管的孤儿文件。"""
    store = ToolOutputStore(str(root / "outputs"), keep_recent=2)

    first = store.write_output(b"a" * 4, prefix="mcp-echo")
    second = store.write_output(b"b" * 4, prefix="mcp-echo")
    third = store.write_output(b"c" * 4, prefix="mcp-echo", suffix=".bin")

    assert Path(third).read_bytes() == b"c" * 4
    assert Path(third).suffix == ".bin"
    assert not Path(first).exists(), "超过数量上限时删最旧的那个"
    assert Path(second).exists() and Path(third).exists()
    assert store.files() == [second, third]
