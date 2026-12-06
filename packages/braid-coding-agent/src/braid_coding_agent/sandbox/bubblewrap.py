"""Linux bubblewrap：用命名空间拼出「只读系统 + 可写工作区 + 无网络」的执行环境。

``bwrap`` 是最贴近内核原语的沙箱工具：它不生成策略文本，只做一串命名空间操作。
这里构造的 argv 与 Codex CLI 的做法一致：

```text
bwrap --unshare-user --unshare-pid --unshare-uts --unshare-ipc --unshare-cgroup-try
      --die-with-parent --new-session
      --ro-bind / / --dev /dev --proc /proc --tmpfs /tmp
      --bind <workspace> <workspace> --bind <extra> <extra>
      --chdir <cwd> -- <command...>
```

``--ro-bind / /`` 先挂一份只读根，再用 ``--bind`` 把工作区挂回可写——这是「除工作区
外全只读」的最短写法。``--die-with-parent`` 保证父进程被取消时沙箱里不会留下孤儿。

## Linux 上网络只能全断或全通

要在「新的网络命名空间」里访问宿主机上的出口代理，需要 veth 配对与 CAP_NET_ADMIN；
``bwrap`` 没有提供这条路径。所以：

- ``network = "deny"``：``--unshare-net``，内核层面彻底断网（**强边界**）。
- ``network = "proxy"``：共享宿主机网络命名空间，域名过滤由代理的 ``HTTP_PROXY``
  环境变量完成（**协作式**）。这一差别会写进 ``bash`` 的 ``sandbox`` 字段，用户不会
  把「能绕过」误当成「不能绕过」。需要强边界就把 ``network`` 设成 ``deny``。
"""

from __future__ import annotations

import os
from collections.abc import Sequence

from braid_coding_agent.sandbox.policy import ReadScope
from braid_coding_agent.sandbox.seatbelt import SYSTEM_READ_PATHS

#: 除去后面要重新挂载的目录，其余全部只读绑定。
_BASE_FLAGS: tuple[str, ...] = (
    "--unshare-user",
    "--unshare-pid",
    "--unshare-uts",
    "--unshare-ipc",
    "--unshare-cgroup-try",
    "--die-with-parent",
    "--new-session",
)


def bubblewrap_argv(
    *,
    workspace: str,
    chdir: str,
    read_scope: ReadScope = "all",
    writable: bool = True,
    writable_paths: Sequence[str] = (),
    readable_paths: Sequence[str] = (),
    deny_read_paths: Sequence[str] = (),
    unshare_net: bool = False,
) -> list[str]:
    """构造 ``bwrap`` 的完整 argv，以 ``--`` 结尾（后面接真正要跑的命令）。"""
    argv: list[str] = ["bwrap", *_BASE_FLAGS]
    if unshare_net:
        argv.append("--unshare-net")

    if read_scope == "all":
        argv.extend(["--ro-bind", "/", "/"])
    else:
        for path in _existing((*SYSTEM_READ_PATHS, workspace, *readable_paths)):
            argv.extend(["--ro-bind", path, path])

    # /dev 与 /proc 必须是新挂载：只读根里的它们不可用（没有 pty、没有 /proc/self）。
    argv.extend(["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"])

    bind_flag = "--bind" if writable else "--ro-bind"
    # 工作区无条件绑定：它是 ``--chdir`` 的目标，不绑就等于让 bwrap 在启动时失败。
    argv.extend([bind_flag, workspace, workspace])
    for path in _existing(writable_paths if writable else ()):
        if os.path.abspath(path) != workspace:
            argv.extend([bind_flag, path, path])

    for path in _existing(deny_read_paths):
        if os.path.isdir(path):
            argv.extend(["--tmpfs", path])
        else:
            argv.extend(["--ro-bind", "/dev/null", path])

    argv.extend(["--chdir", chdir, "--"])
    return argv


def _existing(paths: Sequence[str]) -> tuple[str, ...]:
    """只绑定真实存在的目录；不存在的可写目录由调用方保证已创建。"""
    seen: list[str] = []
    for raw in paths:
        if not raw:
            continue
        absolute = os.path.abspath(os.path.expanduser(raw))
        if absolute in seen or not os.path.exists(absolute):
            continue
        seen.append(absolute)
    return tuple(seen)


__all__ = ["bubblewrap_argv"]
