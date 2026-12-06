"""macOS Seatbelt profile：用 ``sandbox-exec -p <profile>`` 把 bash 关进笼子。

profile 是 SBPL（Sandbox Profile Language），一份 ``(deny default)`` 开头的白名单。
这里生成三组规则：

1. **基础**：进程创建、信号、``/dev/null``、sysctl 读、目录服务查询、pty。少一条
   都会让最普通的 ``ls`` 或 ``python3`` 起不来，而症状是「命令莫名失败」，很难查。
2. **文件**：默认全盘可读（``file-read*``），写只放工作区、临时目录与用户额外
   声明的目录，``read-only`` 模式连工作区都不放。
3. **网络**：``deny default`` 已经断掉网络；代理模式额外只放行 ``localhost:<port>``。

## 为什么默认全盘可读

读不是这条边界要守的东西。把读也收窄，``git`` 读不到 ``~/.gitconfig``、语言运行时读不到
自己的标准库缓存、``ssh`` 读不到 known_hosts，用户看到的是「沙箱一开，什么都跑不动」。
真正的边界是**写**（改坏用户的数据）与**网络**（把数据发出去）。凭证的读由权限引擎的
路径规则负责（``**/.env`` 与 ``~/.ssh/**`` 默认 deny），两者分工明确。

## 关于 ``sandbox-exec`` 已弃用

Apple 从 macOS 10.15 起标记 ``sandbox-exec`` 为 deprecated，但仍随系统提供；Codex CLI
在 macOS 上用的就是它。本模块不依赖任何私有 API：只生成 profile 文本，由系统自带的
``sandbox-exec`` 执行。探测失败时由 :mod:`braid_coding_agent.sandbox.backend` 报出原因，
不会退回无沙箱执行。
"""

from __future__ import annotations

import os
from collections.abc import Sequence

from braid_coding_agent.sandbox.policy import ReadScope

#: ``read = "workspace"`` 时可读的系统目录。只放运行一条命令必需的那些。
SYSTEM_READ_PATHS: tuple[str, ...] = (
    "/bin",
    "/sbin",
    "/usr",
    "/System",
    "/Library",
    "/opt",
    "/etc",
    "/private/etc",
    "/private/var/db",
    "/private/var/select",
    "/dev",
    "/Applications",
)

#: 基础策略：进程、信号、设备、sysctl、目录服务、pty。
#: 取值参考 Chrome 的 macOS 沙箱策略与 Codex CLI 的 ``seatbelt_base_policy.sbpl``。
_BASE_LINES: tuple[str, ...] = (
    "(version 1)",
    "; braid: 默认拒绝，下面逐条放开",
    "(deny default)",
    "(allow process-exec)",
    "(allow process-fork)",
    "(allow signal (target same-sandbox))",
    "(allow process-info* (target same-sandbox))",
    '(allow file-write-data (require-all (path "/dev/null") (vnode-type CHARACTER-DEVICE)))',
    "(allow sysctl-read",
    '  (sysctl-name "hw.activecpu")',
    '  (sysctl-name "hw.machine")',
    '  (sysctl-name "hw.memsize")',
    '  (sysctl-name "hw.ncpu")',
    '  (sysctl-name "hw.logicalcpu")',
    '  (sysctl-name "hw.logicalcpu_max")',
    '  (sysctl-name "hw.physicalcpu")',
    '  (sysctl-name "hw.physicalcpu_max")',
    '  (sysctl-name "hw.pagesize")',
    '  (sysctl-name "hw.cachelinesize")',
    '  (sysctl-name "hw.l1dcachesize")',
    '  (sysctl-name "hw.l2cachesize")',
    '  (sysctl-name "hw.l3cachesize")',
    '  (sysctl-name "hw.cputype")',
    '  (sysctl-name "hw.cpusubtype")',
    '  (sysctl-name "hw.tbfrequency")',
    '  (sysctl-name-prefix "hw.optional.arm.")',
    '  (sysctl-name "hw.packages")',
    '  (sysctl-name "machdep.cpu.brand_string")',
    '  (sysctl-name "kern.argmax")',
    '  (sysctl-name "kern.hostname")',
    '  (sysctl-name "kern.maxfilesperproc")',
    '  (sysctl-name "kern.maxproc")',
    '  (sysctl-name "kern.osproductversion")',
    '  (sysctl-name "kern.osrelease")',
    '  (sysctl-name "kern.ostype")',
    '  (sysctl-name "kern.osversion")',
    '  (sysctl-name "kern.usrstack64")',
    '  (sysctl-name "kern.version")',
    '  (sysctl-name "kern.sysv.semmns")',
    '  (sysctl-name "vm.loadavg")',
    '  (sysctl-name-prefix "hw.perflevel")',
    '  (sysctl-name-prefix "kern.proc.pid.")',
    ")",
    '(allow sysctl-write (sysctl-name "kern.grade_cputype"))',
    '(allow iokit-open (iokit-registry-entry-class "RootDomainUserClient"))',
    "; 查用户名与主目录：ls -l 与 python 的 expanduser 都要它",
    '(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo"))',
    "(allow ipc-posix-sem)",
    "; openpty：交互式命令与部分运行时需要 pty",
    "(allow pseudo-tty)",
    '(allow file-read* file-write* file-ioctl (literal "/dev/ptmx"))',
    "(allow file-read* file-write*",
    '  (require-all (regex #"^/dev/ttys[0-9]+") (extension "com.apple.sandbox.pty")))',
    '(allow file-ioctl (regex #"^/dev/ttys[0-9]+"))',
)

#: 代理模式下需要额外放行的目录服务：TLS 证书校验与网络配置查询。
_NETWORK_SERVICE_LINES: tuple[str, ...] = (
    "; 代理模式下仍要能做 TLS 校验与读网络配置（DNS 由代理进程负责，不在这里）",
    "(allow mach-lookup",
    '  (global-name "com.apple.bsd.dirhelper")',
    '  (global-name "com.apple.system.opendirectoryd.membership")',
    '  (global-name "com.apple.SecurityServer")',
    '  (global-name "com.apple.ocspd")',
    '  (global-name "com.apple.trustd.agent")',
    '  (global-name "com.apple.networkd")',
    '  (global-name "com.apple.SystemConfiguration.DNSConfiguration")',
    '  (global-name "com.apple.SystemConfiguration.configd")',
    ")",
    '(allow sysctl-read (sysctl-name-regex #"^net.routetable"))',
)


def seatbelt_profile(
    *,
    workspace: str,
    read_scope: ReadScope = "all",
    writable: bool = True,
    writable_paths: Sequence[str] = (),
    readable_paths: Sequence[str] = (),
    deny_read_paths: Sequence[str] = (),
    proxy_port: int | None = None,
    deny_network: bool = False,
    allow_network: bool = False,
) -> str:
    """拼出一份完整 profile。

    :param workspace: 工作目录。``writable`` 为真时它是唯一必然可写的路径。
    :param read_scope: ``"all"`` 全盘可读；``"workspace"`` 只读系统目录、工作区与临时目录。
    :param writable: ``read-only`` 模式传 ``False``。
    :param writable_paths: 工作区之外额外可写的目录（配置里的 ``writable_paths``）。
    :param readable_paths: ``read_scope="workspace"`` 时额外可读的目录。
    :param deny_read_paths: 即使全盘可读也要拒绝的凭据路径。
    :param proxy_port: 代理端口。给了就只放行到 ``localhost:<port>`` 的出站连接。
    :param deny_network: 显式断网（``network = "deny"``）。``deny default`` 已经断了，
        这条只是一个可读的标记。
    :param allow_network: 显式放开网络（``network = "allow"``）。没有代理端口也没有
        这个标记时保持 ``deny default``，避免代理缺失被误当成全放行。
    """
    lines: list[str] = list(_BASE_LINES)

    lines.append("; 文件读")
    if read_scope == "all":
        lines.append("(allow file-read*)")
    else:
        for path in _unique_paths((*SYSTEM_READ_PATHS, workspace, *readable_paths, *_tmp_paths())):
            lines.append(f"(allow file-read* (subpath {_quote(path)}))")
    if deny_read_paths:
        lines.append("; 凭据与敏感目录：读写都拒绝")
        protected = tuple(
            os.path.abspath(os.path.expanduser(path)) for path in deny_read_paths if path
        )
        for path in _unique_paths(protected):
            lines.append(f"(deny file-read* (subpath {_quote(path)}))")
            lines.append(f"(deny file-write* (subpath {_quote(path)}))")

    if writable:
        roots = _unique_paths((workspace, *writable_paths, *_tmp_paths()))
        lines.append("; 文件写：只给工作区、临时目录与显式声明的目录")
        for path in roots:
            lines.append(f"(allow file-write* (subpath {_quote(path)}))")
        lines.append("; /dev 下的几个字符设备：命令往 /dev/null 写日志是常态")
        lines.append(
            '(allow file-write* (literal "/dev/null") (literal "/dev/stdout") '
            '(literal "/dev/stderr") (literal "/dev/tty"))'
        )
        lines.append("; 工作区目录本身不允许被 unlink / 改名：rm -rf . 不该抹掉绑定根")
        lines.append(
            f"(deny file-write-unlink (require-all (literal {_quote(workspace)}) "
            "(vnode-type DIRECTORY)))"
        )
    else:
        lines.append("; read-only：除 /dev/null 外没有任何写权限")
        lines.append(
            '(allow file-write* (literal "/dev/null") (literal "/dev/stdout") '
            '(literal "/dev/stderr"))'
        )

    if deny_network:
        lines.append("; 网络：全断（deny default 已覆盖，这里写明意图）")
        lines.append("(deny network*)")
    elif proxy_port is not None:
        lines.extend(_NETWORK_SERVICE_LINES)
        lines.append("; 网络：只允许连本机代理端口，其余出站一律拒绝")
        # sandbox-exec 的 remote ip 只接受 * 或 localhost 作为 host。数字地址会让
        # 整份 profile 编译失败，连不访问网络的命令也无法启动。
        lines.append(f'(allow network-outbound (remote ip "localhost:{proxy_port}"))')
    elif allow_network:
        lines.append('; 网络：只做文件边界（network = "allow"）')
        lines.append("(allow network*)")

    return "\n".join(lines) + "\n"


def _tmp_paths() -> tuple[str, ...]:
    """临时目录。带上 realpath：``/tmp`` 在 macOS 上是 ``/private/tmp`` 的符号链接，
    只写前者会让 ``mktemp`` 创建的文件被拒绝写入。"""
    candidates = ["/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp"]
    for name in ("TMPDIR", "TMP", "TEMP"):
        value = os.environ.get(name)
        if value:
            candidates.append(value.rstrip("/") or "/")
    candidates.append("/private/var/folders")
    return _unique_paths(candidates)


def _unique_paths(paths: Sequence[str]) -> tuple[str, ...]:
    """归一成绝对路径，并把符号链接目标一并带上；顺序保持，重复去掉。"""
    seen: list[str] = []
    for raw in paths:
        if not raw:
            continue
        absolute = os.path.abspath(os.path.expanduser(raw))
        for item in (absolute, os.path.realpath(absolute)):
            cleaned = item.rstrip("/") or "/"
            if cleaned not in seen:
                seen.append(cleaned)
    return tuple(seen)


def _quote(path: str) -> str:
    """SBPL 字符串字面量：转义反斜杠与双引号。"""
    return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'


__all__ = ["SYSTEM_READ_PATHS", "seatbelt_profile"]
