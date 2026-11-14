"""bubblewrap argv 生成：工作区可写、系统只读、网络按策略。

Linux 上真正执行需要 ``bwrap`` 与用户命名空间，测试环境通常给不出来；argv 的形状
是能验证的最强一层，而它恰好是最容易写错的部分（``--ro-bind / /`` 之后再 ``--bind``
工作区，顺序颠倒就变成"全盘可写"）。
"""

from __future__ import annotations

from pathlib import Path

from braid_coding_agent.sandbox.bubblewrap import bubblewrap_argv


def _pairs(argv: list[str], flag: str) -> list[tuple[str, str]]:
    """取出 ``--flag SRC DST`` 三元组里的 (SRC, DST)。"""
    pairs: list[tuple[str, str]] = []
    for index, item in enumerate(argv):
        if item == flag and index + 2 < len(argv):
            pairs.append((argv[index + 1], argv[index + 2]))
    return pairs


def test_root_is_read_only_and_workspace_is_bound_back() -> None:
    argv = bubblewrap_argv(workspace="/repo", chdir="/repo")
    assert argv[0] == "bwrap"
    assert ("/", "/") in _pairs(argv, "--ro-bind")
    assert ("/repo", "/repo") in _pairs(argv, "--bind")
    # ``--ro-bind / /`` 必须在 ``--bind /repo`` 之前：反过来工作区会被只读覆盖。
    assert argv.index("--ro-bind") < argv.index("--bind")


def test_dev_and_proc_are_fresh_mounts() -> None:
    argv = bubblewrap_argv(workspace="/repo", chdir="/repo")
    # ``--dev`` / ``--proc`` 只接一个参数（挂载点），与 ``--bind SRC DST`` 不同形。
    assert argv[argv.index("--dev") + 1] == "/dev"
    assert argv[argv.index("--proc") + 1] == "/proc"
    assert argv[argv.index("--tmpfs") + 1] == "/tmp"


def test_read_only_mode_binds_workspace_read_only() -> None:
    argv = bubblewrap_argv(workspace="/repo", chdir="/repo", writable=False)
    assert ("/repo", "/repo") in _pairs(argv, "--ro-bind")
    assert _pairs(argv, "--bind") == []


def test_network_deny_unshares_the_netns() -> None:
    argv = bubblewrap_argv(workspace="/repo", chdir="/repo", unshare_net=True)
    assert "--unshare-net" in argv


def test_proxy_mode_keeps_the_host_network_namespace() -> None:
    # bwrap 没有把代理端口接进新 netns 的手段；共享 netns 是唯一的"能连上代理"选择，
    # 代价写进 SandboxInfo.note，由 CLI 与 /sandbox 告知用户。
    argv = bubblewrap_argv(workspace="/repo", chdir="/repo", unshare_net=False)
    assert "--unshare-net" not in argv


def test_extra_writable_paths_are_bound_when_they_exist(workspace: Path) -> None:
    extra = workspace / "build"
    extra.mkdir()
    argv = bubblewrap_argv(
        workspace=str(workspace), chdir=str(workspace), writable_paths=[str(extra)]
    )
    assert (str(extra), str(extra)) in _pairs(argv, "--bind")


def test_missing_extra_paths_are_skipped(workspace: Path) -> None:
    missing = workspace / "not-there"
    argv = bubblewrap_argv(
        workspace=str(workspace), chdir=str(workspace), writable_paths=[str(missing)]
    )
    assert str(missing) not in argv


def test_argv_ends_with_separator_and_chdir() -> None:
    argv = bubblewrap_argv(workspace="/repo", chdir="/repo/src")
    # 结尾必须是 ``--``：调用方直接在后面接 ``bash -c <command>``。
    assert argv[-3:] == ["--chdir", "/repo/src", "--"]
    assert argv.count("--") == 1


def test_process_isolation_flags_are_present() -> None:
    argv = bubblewrap_argv(workspace="/repo", chdir="/repo")
    for flag in ("--unshare-user", "--unshare-pid", "--die-with-parent", "--new-session"):
        assert flag in argv
