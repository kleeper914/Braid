"""``Git`` 运行器：argv 直传、环境隔离、超时与取消。

这一层是检查点唯一的对外进程边界。它错一次，上面的快照、撤销、diff 全部会以
"看起来成功"的方式出错，所以每条失败路径都要有独立用例。
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from braid_ai.cancel import CancelToken
from braid_coding_agent.checkpoint.git import (
    SHADOW_CONFIG,
    Git,
    GitError,
    GitTimeout,
    GitUnavailableError,
)
from braid_coding_agent.tools.operations import OperationAborted


def run_sync(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(
        args, cwd=str(cwd) if cwd is not None else None, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def shadow(tmp_path: Path) -> tuple[Git, Path, Path]:
    """一个影子仓库与它的工作树。工作树里还有一个独立的项目仓库。"""
    work = tmp_path / "work"
    work.mkdir()
    run_sync("git", "init", "-q", ".", cwd=work)
    (work / "a.txt").write_text("alpha\n", encoding="utf-8")
    shadow_dir = tmp_path / "snapshots"
    git = Git(cwd=str(work), git_dir=str(shadow_dir), work_tree=str(work))
    return git, work, shadow_dir


async def test_init_creates_the_repo_and_leaves_the_project_repo_alone(
    shadow: tuple[Git, Path, Path],
) -> None:
    git, work, shadow_dir = shadow
    await git.init()
    assert (shadow_dir / "HEAD").is_file()
    assert await git.out("rev-parse", "--absolute-git-dir") == str(shadow_dir)

    # 工作树里那个项目仓库没有被初始化动作碰到。
    assert not (work / ".git" / "index").exists()
    assert run_sync("git", "status", "--porcelain", cwd=work) == "?? a.txt"


async def test_commands_run_against_the_given_git_dir(shadow: tuple[Git, Path, Path]) -> None:
    git, _work, shadow_dir = shadow
    await git.init()
    await git.out("add", "--", "a.txt")
    tree = await git.out("write-tree")
    files = await git.out("ls-tree", "-r", "--name-only", tree)
    assert files.splitlines() == ["a.txt"]
    # 影子仓库的索引存在自己的目录里，没有落到工作树的 .git。
    assert (shadow_dir / "index").is_file()


async def test_non_zero_exit_raises_with_command_and_stderr(
    shadow: tuple[Git, Path, Path],
) -> None:
    git, _, _ = shadow
    await git.init()
    with pytest.raises(GitError) as excinfo:
        await git.out("rev-parse", "HEAD")
    message = str(excinfo.value)
    assert "rev-parse HEAD" in message
    assert "HEAD" in message


async def test_missing_executable_is_reported_as_unavailable(tmp_path: Path) -> None:
    git = Git(cwd=str(tmp_path), executable="/nonexistent/git")
    with pytest.raises(GitUnavailableError) as excinfo:
        await git.run("--version")
    assert "/nonexistent/git" in str(excinfo.value)


async def test_timeout_kills_the_child(tmp_path: Path) -> None:
    git = Git(cwd=str(tmp_path), timeout=0.2)
    with pytest.raises(GitTimeout) as excinfo:
        await git.run("-c", "alias.slow=!sleep 5", "slow")
    assert "超时" in str(excinfo.value)


async def test_cancellation_stops_the_child(tmp_path: Path) -> None:
    git = Git(cwd=str(tmp_path), timeout=30.0)
    token = CancelToken()
    task = asyncio.create_task(git.run("-c", "alias.slow=!sleep 5", "slow", signal=token))
    await asyncio.sleep(0.2)
    token.cancel("test")
    with pytest.raises(OperationAborted):
        await task


async def test_stdin_is_passed_verbatim(shadow: tuple[Git, Path, Path]) -> None:
    git, _, _ = shadow
    await git.init()
    payload = "第一行\nsecond line\n".encode()
    blob = await git.out("hash-object", "-w", "--stdin", stdin=payload)
    assert len(blob) == 40
    back = await git.run("cat-file", "blob", blob)
    assert back.content == payload


async def test_repeated_content_produces_a_single_object(shadow: tuple[Git, Path, Path]) -> None:
    git, _, shadow_dir = shadow
    await git.init()
    first = await git.out("hash-object", "-w", "--stdin", stdin=b"same\n")
    second = await git.out("hash-object", "-w", "--stdin", stdin=b"same\n")
    assert first == second
    objects = [path for path in (shadow_dir / "objects").glob("??/*") if path.is_file()]
    assert len(objects) == 1


async def test_shadow_config_wins_over_the_user_global_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """全局把 ``core.autocrlf`` 设成 true，影子仓库仍然按 false 工作。

    否则一次撤销会把 LF 文件写回 CRLF，整篇文件的 diff 都变脏。
    """
    global_config = tmp_path / "gitconfig"
    global_config.write_text("[core]\n\tautocrlf = true\n", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    work = tmp_path / "work"
    work.mkdir()
    git = Git(
        cwd=str(work),
        git_dir=str(tmp_path / "snapshots"),
        work_tree=str(work),
        config=SHADOW_CONFIG,
    )
    await git.init()
    assert await git.out("config", "--get", "core.autocrlf") == "false"

    (work / "win.txt").write_bytes(b"a\r\nb\r\n")
    await git.out("add", "--", "win.txt")
    tree = await git.out("write-tree")
    await git.out("read-tree", tree)
    await git.out("checkout-index", "-f", "--", "win.txt")
    assert (work / "win.txt").read_bytes() == b"a\r\nb\r\n"
