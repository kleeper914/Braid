"""Seatbelt profile 生成：写权限落在哪、网络留不留口子。

这些断言看的是**生成的文本**，不是运行结果：``sandbox-exec`` 在某些环境里无法应用
profile（虚拟化与 App Sandbox 都会禁止嵌套），能验证的最强一层是「profile 里写了
什么规则」。真正执行成功与否由 :mod:`braid_coding_agent.sandbox.backend` 的探测决定，
探测失败时根本不会走到这里。
"""

from __future__ import annotations

import re
from pathlib import Path

from braid_coding_agent.sandbox.seatbelt import seatbelt_profile

_WRITE_SUBPATH = re.compile(r'\(allow file-write\* \(subpath "([^"]+)"\)\)')


def _write_roots(profile: str) -> list[str]:
    return _WRITE_SUBPATH.findall(profile)


def test_profile_denies_by_default() -> None:
    profile = seatbelt_profile(workspace="/tmp/ws")
    assert profile.startswith("(version 1)")
    assert "(deny default)" in profile
    # 起一个进程要的最小集合：没有它们，bash 连自己的动态库都加载不了。
    assert "(allow process-exec)" in profile
    assert "(allow process-fork)" in profile


def test_workspace_is_writable_and_home_is_not() -> None:
    profile = seatbelt_profile(workspace="/tmp/ws", writable_paths=["/tmp/build"])
    roots = _write_roots(profile)
    assert "/tmp/ws" in roots
    assert "/tmp/build" in roots
    # 家目录本身与 ~/.ssh 都不在任何写规则里。临时目录可能落在 /Users 下（TMPDIR
    # 指向项目内的临时根），所以这里只钉住"根目录与家目录本身没被整块放行"。
    home = str(Path.home())
    assert "/" not in roots
    assert home not in roots
    assert f"{home}/.ssh" not in roots


def test_read_only_mode_has_no_writable_subpaths() -> None:
    profile = seatbelt_profile(workspace="/tmp/ws", writable=False)
    assert _write_roots(profile) == []
    # 只留 /dev/null 这类字符设备：命令往 /dev/null 丢日志不该被拒绝。
    assert '(literal "/dev/null")' in profile


def test_deny_read_paths_blocks_reads_and_writes() -> None:
    profile = seatbelt_profile(
        workspace="/tmp/ws",
        deny_read_paths=["/Users/example/.ssh"],
    )
    assert '(deny file-read* (subpath "/Users/example/.ssh"))' in profile
    assert '(deny file-write* (subpath "/Users/example/.ssh"))' in profile


def test_deny_network_closes_every_outbound_rule() -> None:
    profile = seatbelt_profile(workspace="/tmp/ws", deny_network=True)
    assert "(deny network*)" in profile
    assert "network-outbound" not in profile


def test_proxy_mode_only_opens_the_local_proxy_port() -> None:
    profile = seatbelt_profile(workspace="/tmp/ws", proxy_port=54321)
    assert "network-outbound" in profile
    assert '(allow network-outbound (remote ip "localhost:54321"))' in profile
    # sandbox-exec 只接受 * 或 localhost 作为 remote ip 的 host。写入数字地址会让
    # 整份 profile 编译失败，连不访问网络的命令也起不来。
    assert "127.0.0.1:" not in profile
    assert profile.count("network-outbound") == 1
    # 不能出现无条件的出站放行：那等于把边界交还给应用层。
    assert "(allow network-outbound)\n" not in profile


def test_network_allow_mode_allows_network() -> None:
    profile = seatbelt_profile(workspace="/tmp/ws", allow_network=True)
    assert "(allow network*)" in profile
    assert "(deny network*)" not in profile


def test_network_without_a_proxy_or_allow_marker_stays_closed() -> None:
    profile = seatbelt_profile(workspace="/tmp/ws")
    assert "network-outbound" not in profile
    assert "(allow network*)" not in profile
    assert "(deny network*)" not in profile


def test_read_scope_all_is_a_single_rule() -> None:
    profile = seatbelt_profile(workspace="/tmp/ws", read_scope="all")
    assert "(allow file-read*)\n" in profile


def test_read_scope_workspace_enumerates_readable_roots() -> None:
    profile = seatbelt_profile(
        workspace="/tmp/ws", read_scope="workspace", readable_paths=["/tmp/shared"]
    )
    assert "(allow file-read*)\n" not in profile
    assert '(allow file-read* (subpath "/tmp/ws"))' in profile
    assert '(allow file-read* (subpath "/tmp/shared"))' in profile
    assert '(allow file-read* (subpath "/usr"))' in profile


def test_workspace_directory_cannot_be_unlinked() -> None:
    profile = seatbelt_profile(workspace="/tmp/ws")
    assert '(deny file-write-unlink (require-all (literal "/tmp/ws") (vnode-type DIRECTORY)))' in (
        profile
    )


def test_paths_are_escaped_for_sbpl_strings() -> None:
    profile = seatbelt_profile(workspace='/tmp/we"ird\\path')
    assert '(subpath "/tmp/we\\"ird\\\\path")' in profile
