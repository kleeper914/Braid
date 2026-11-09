"""完整输出的落盘位置、数量上限与保留期：进程边界上的可观察行为（faux，离线）。

五组断言：

1. **落盘位置**：``bash`` 的完整输出落在 ``<会话目录>/<会话 id>/outputs/``，
   路径是绝对路径、权限 0600、内容是完整的两万行。
2. **数量上限**：恢复同一会话时，目录里已有的文件被算进上限；新建第 26 个之后
   只剩 20 个，被删的是最旧的。
3. **保留期清扫**：``--session-dir`` 下超过 7 天的会话输出目录在进程启动时消失，
   空掉的会话目录一起移除。
4. **``--keep-tool-output``**：同一个过期目录原样保留。
5. **内存会话**：``--no-session`` 的进程退出后，输出目录整个不存在——
   与"进程退出后目录为空"的验收条款对应。

清扫与上限都在进程边界上验证：库层用例在 ``packages/braid-coding-agent/tests/tools/
test_output_store.py``，这里只证明产品装配把它们接上了。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LARGE_OUTPUT = ROOT / "fixtures" / "scripts" / "large_output.json"
KEPT_FILES = 20
SECONDS_PER_DAY = 86_400.0


@pytest.fixture()
def workdir() -> Iterator[Path]:
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


@pytest.fixture()
def sessions(workdir: Path) -> Path:
    return workdir / "sessions"


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "braid_coding_agent.cli", *args],
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120.0,
    )


def run_big_output(workdir: Path, sessions: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return run_cli(
        "--mode",
        "json",
        "跑一条输出很长的命令，然后只回答一句",
        "--model",
        "faux/faux-1",
        "--script",
        str(LARGE_OUTPUT),
        "--cwd",
        str(workdir),
        "--session-dir",
        str(sessions),
        "--no-context-files",
        *extra,
    )


def records(result: subprocess.CompletedProcess[str]) -> list[dict[str, object]]:
    return [json.loads(line) for line in result.stdout.splitlines() if line.strip()]


def of_type(items: list[dict[str, object]], kind: str) -> list[dict[str, object]]:
    return [item for item in items if item["type"] == kind]


def session_id_of(items: list[dict[str, object]]) -> str:
    header = of_type(items, "session")[0]
    return str(header["id"])


def full_output_path_of(items: list[dict[str, object]]) -> Path:
    ends = of_type(items, "tool_execution_end")
    assert len(ends) == 1, f"应当只有一次工具执行，实际 {len(ends)}"
    result = ends[0]["result"]
    assert isinstance(result, dict)
    details = result["details"]
    assert isinstance(details, dict)
    return Path(str(details["full_output_path"]))


def session_file_of(sessions: Path, session_id: str) -> Path:
    matches = sorted(sessions.glob(f"*_{session_id}.jsonl"))
    assert len(matches) == 1, f"会话文件应当唯一，实际 {matches}"
    return matches[0]


# ------------------------------------------------------------------ 落盘位置


def test_full_output_lands_in_the_session_output_directory(workdir: Path, sessions: Path) -> None:
    result = run_big_output(workdir, sessions)
    assert result.returncode == 0, result.stderr

    items = records(result)
    path = full_output_path_of(items)

    assert path.is_absolute()
    assert path.parent == sessions / session_id_of(items) / "outputs"
    assert path.exists(), "工具结果给了路径，文件就必须真的在"
    assert len(path.read_text(encoding="utf-8").splitlines()) == 20_000
    assert (path.stat().st_mode & 0o777) == 0o600, "输出可能含隐私数据，只给本人读写"


def test_truncated_reply_still_points_at_the_file(workdir: Path, sessions: Path) -> None:
    """模型看到的是尾部摘要加路径，不是两万行。"""
    result = run_big_output(workdir, sessions)
    items = records(result)
    path = full_output_path_of(items)

    ends = of_type(items, "tool_execution_end")
    assert str(path) in str(ends[0]["result"])


# ------------------------------------------------------------------ 数量上限


def test_resuming_a_session_prunes_the_output_directory(workdir: Path, sessions: Path) -> None:
    first = run_big_output(workdir, sessions)
    assert first.returncode == 0, first.stderr
    first_items = records(first)
    session_id = session_id_of(first_items)
    session_file = session_file_of(sessions, session_id)
    outputs = sessions / session_id / "outputs"

    dummies = []
    for index in range(KEPT_FILES + 3):
        dummy = outputs / f"braid-bash-old-{index:02d}.log"
        dummy.write_text("x", encoding="utf-8")
        dummies.append(dummy)

    second = run_cli(
        "--mode",
        "json",
        "再跑一条输出很长的命令",
        "--model",
        "faux/faux-1",
        "--script",
        str(LARGE_OUTPUT),
        "--cwd",
        str(workdir),
        "--session",
        str(session_file),
        "--no-context-files",
    )
    assert second.returncode == 0, second.stderr

    remaining = sorted(entry.name for entry in os.scandir(outputs) if entry.is_file())
    assert len(remaining) == KEPT_FILES, f"上限是 {KEPT_FILES}，实际 {len(remaining)}"
    # 最旧的那批先走；第二次运行新写的那份必须在。
    assert not dummies[0].exists()
    assert full_output_path_of(records(second)).exists()


# ------------------------------------------------------------------ 保留期


def test_expired_session_outputs_are_swept_on_startup(workdir: Path, sessions: Path) -> None:
    stale = sessions / "old-session" / "outputs"
    stale.mkdir(parents=True)
    (stale / "braid-bash-1.log").write_text("old", encoding="utf-8")
    old = time.time() - 30 * SECONDS_PER_DAY
    os.utime(stale, (old, old))

    result = run_big_output(workdir, sessions)
    assert result.returncode == 0, result.stderr

    assert not stale.exists()
    assert not (sessions / "old-session").exists(), "空掉的会话目录要一起移除"


def test_keep_tool_output_preserves_expired_directories(workdir: Path, sessions: Path) -> None:
    stale = sessions / "old-session" / "outputs"
    stale.mkdir(parents=True)
    (stale / "braid-bash-1.log").write_text("old", encoding="utf-8")
    old = time.time() - 30 * SECONDS_PER_DAY
    os.utime(stale, (old, old))

    result = run_big_output(workdir, sessions, "--keep-tool-output")
    assert result.returncode == 0, result.stderr

    assert (stale / "braid-bash-1.log").read_text(encoding="utf-8") == "old"


# ------------------------------------------------------------------ 内存会话


def test_memory_session_removes_its_outputs_when_the_process_exits(workdir: Path) -> None:
    result = run_cli(
        "--mode",
        "json",
        "跑一条输出很长的命令",
        "--model",
        "faux/faux-1",
        "--script",
        str(LARGE_OUTPUT),
        "--cwd",
        str(workdir),
        "--no-session",
        "--no-context-files",
    )
    assert result.returncode == 0, result.stderr

    path = full_output_path_of(records(result))
    # 进程活着的时候文件在；进程退出后整个会话目录都收掉了。
    assert not path.exists()
    assert not path.parent.exists()
    assert not path.parent.parent.exists()


# ------------------------------------------------------------------ 参数面


def test_help_lists_the_retention_flag() -> None:
    result = run_cli("--help")
    assert "--keep-tool-output" in result.stdout
