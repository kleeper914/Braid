"""沙箱策略：一次运行允许「写到哪里」与「连到哪里」。

策略与执行机制分开。:class:`SandboxSettings` 只描述意图——运行模式、网络策略、
可写与可读的额外目录；**怎么实现**由后端决定（macOS 的 ``sandbox-exec``、
Linux 的 ``bubblewrap``，或者只靠出口代理的 ``network-only``）。分开的理由和
权限引擎一致：同一份策略要能在两个平台上都说得清，而两者的实现语言毫无相似之处。

## 三个层次

```text
mode = "off"            不干预：bash 与今天一样以当前用户权限运行
mode = "network-only"   只做出口过滤：代理进程按域名放行，靠代理环境变量生效
mode = "workspace-write" 内核沙箱：写限于工作区与临时目录，网络只留代理端口
mode = "read-only"       内核沙箱：连工作区都不可写
```

``network-only`` 是给「内核沙箱在这台机器上不可用」准备的中间档。它拦得住遵守
``HTTP_PROXY`` 的程序（curl、git、npm、pip、requests），拦不住直接开 socket 的程序。
这句话必须写进文档与工具结果：把协作式过滤说成安全边界，比不做过滤更危险。

## 网络策略的默认值

``network = "proxy"``，允许列表的起点是**模型 API 域名**（从 provider 的 ``base_url``
取主机名，由 :meth:`SandboxSettings.network_policy` 注入）。理由是失败关闭的另一半：
沙箱开启时，``bash`` 里的 ``curl`` 默认什么都不通，除非用户明确把域名加进
``allow_domains``。``network = "deny"`` 连代理端口都不需要，直接全断。
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from braid_coding_agent.netsafe import normalize_host

type SandboxMode = Literal["off", "network-only", "workspace-write", "read-only"]
type NetworkMode = Literal["deny", "proxy", "allow"]
type ReadScope = Literal["all", "workspace"]
type BackendName = Literal["auto", "seatbelt", "bubblewrap"]
type FilesystemScope = Literal["workspace-write", "read-only", "unconfined"]

SANDBOX_MODES: tuple[SandboxMode, ...] = ("off", "network-only", "workspace-write", "read-only")
NETWORK_MODES: tuple[NetworkMode, ...] = ("deny", "proxy", "allow")
READ_SCOPES: tuple[ReadScope, ...] = ("all", "workspace")
BACKEND_NAMES: tuple[BackendName, ...] = ("auto", "seatbelt", "bubblewrap")

#: 需要内核沙箱的模式。``off`` 与 ``network-only`` 不需要任何外部程序。
KERNEL_MODES: frozenset[SandboxMode] = frozenset({"workspace-write", "read-only"})

#: 内核沙箱之外仍然可写的位置：``/dev/null`` 与临时目录。临时目录由调用方按
#: ``TMPDIR`` 注入，这里只放无条件成立的几条。
DEV_WRITE_PATHS: tuple[str, ...] = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty")

#: 全盘可读时仍然拒绝的凭据路径。写与网络是主要边界，凭据泄漏是另一条独立的
#: 风险：``cat ~/.ssh/id_ed25519`` 不需要写权限，也不能送进模型上下文。
PROTECTED_READ_PATHS: tuple[str, ...] = (
    "~/.ssh",
    "~/.aws",
    "~/.config/gcloud",
    "~/.gnupg",
    "~/.git-credentials",
    "~/.netrc",
    "~/.docker/config.json",
    "~/.kube/config",
)


@dataclass(slots=True, frozen=True)
class SandboxSettings:
    """一份合并完成的沙箱配置。字段与 ``sandbox`` 对象一一对应。

    ``allow_domains`` / ``deny_domains`` 用 ``fnmatch`` 风格的域名模式：``*`` 匹配
    全部，``*.example.com`` 同时覆盖 ``example.com`` 本身与它的子域。``deny_domains``
    先判，所以「放行一家公司的整个域、只拒绝其中一个子域」写得出来。

    ``readable_paths`` 与 ``read`` 只在 ``read = "workspace"`` 时有意义：默认
    ``read = "all"`` 跟随 Codex 的选择——**读不是这条边界**，写与网络才是。把读也
    收窄会让 ``git``、``ssh``、语言运行时读不到自己的配置，而攻击面几乎没有变化。
    """

    mode: SandboxMode = "off"
    backend: BackendName = "auto"
    network: NetworkMode = "proxy"
    read: ReadScope = "all"
    allow_domains: tuple[str, ...] = ()
    deny_domains: tuple[str, ...] = ()
    writable_paths: tuple[str, ...] = ()
    readable_paths: tuple[str, ...] = ()
    #: 全盘可读时仍然拒绝读取的路径。默认覆盖常见凭据目录与文件。
    deny_read_paths: tuple[str, ...] = PROTECTED_READ_PATHS
    #: 后端可执行文件的显式路径。空表示按平台在 PATH 上找（``sandbox-exec`` / ``bwrap``）。
    #: 有的机器把 bwrap 装在 PATH 之外，有的发行版只提供打包版路径。
    executable: str | None = None

    @property
    def enabled(self) -> bool:
        return self.mode != "off"

    @property
    def needs_kernel_backend(self) -> bool:
        """是否必须探测到一个可用的内核沙箱后端。"""
        return self.mode in KERNEL_MODES

    @property
    def filesystem_scope(self) -> FilesystemScope:
        if self.mode == "workspace-write":
            return "workspace-write"
        if self.mode == "read-only":
            return "read-only"
        return "unconfined"

    def network_policy(self, model_hosts: Iterable[str] = ()) -> NetworkPolicy:
        """把模型 API 域名并进允许列表，得到代理要用的判定对象。

        模型域名永远在列表里：沙箱开着的时候，``bash`` 里跑一个调用模型端点的小脚本
        是很常见的用法（例如本仓库的实测脚本），让用户为了它手写一遍域名不合理。
        想彻底关掉过滤就把 ``network`` 设成 ``allow``。
        """
        merged: list[str] = []
        for host in (*model_hosts, *self.allow_domains):
            normalized = normalize_host(host)
            if normalized and normalized not in merged:
                merged.append(normalized)
        return NetworkPolicy(mode=self.network, allow=tuple(merged), deny=self.deny_domains)


@dataclass(slots=True, frozen=True)
class NetworkPolicy:
    """出口代理的判定表。``check`` 返回 ``None`` 表示放行，否则是拒绝原因。"""

    mode: NetworkMode = "proxy"
    allow: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    def check(self, host: str, port: int) -> str | None:
        """判定一次出站连接。``port`` 只用于拒绝消息，不参与匹配。"""
        normalized = normalize_host(host)
        if not normalized:
            return "目标主机为空"
        for pattern in self.deny:
            if host_matches(pattern, normalized):
                return f"命中拒绝列表 {pattern}（{normalized}:{port}）"
        if self.mode == "deny":
            return f"网络策略为 deny（{normalized}:{port}）"
        if self.mode == "allow":
            return None
        if not self.allow:
            return f"允许列表为空，拒绝 {normalized}:{port}（失败关闭）"
        for pattern in self.allow:
            if host_matches(pattern, normalized):
                return None
        return f"{normalized}:{port} 不在允许列表（共 {len(self.allow)} 条）"

    def to_json(self) -> dict[str, object]:
        return {"mode": self.mode, "allow": list(self.allow), "deny": list(self.deny)}


def split_host_port(authority: str, *, default_port: int) -> tuple[str, int]:
    """把 ``host:port`` / ``host`` / ``[::1]:port`` 拆开。非法端口回落默认值。"""
    text = authority.strip()
    if text.startswith("["):
        closing = text.find("]")
        if closing == -1:
            return text, default_port
        host = text[1:closing]
        tail = text[closing + 1 :]
        port_text = tail[1:] if tail.startswith(":") else ""
        return host, _as_port(port_text, default_port)
    if text.count(":") == 1:
        host, _, port_text = text.partition(":")
        return host, _as_port(port_text, default_port)
    # 没有端口，或者裸 IPv6（多个冒号）：原样当主机名。
    return text, default_port


def _as_port(text: str, default: int) -> int:
    if not text:
        return default
    try:
        port = int(text)
    except ValueError:
        return default
    return port if 0 < port < 65536 else default


def host_matches(pattern: str, host: str) -> bool:
    """域名模式匹配。``*`` 全通，``*.`` 前缀同时覆盖裸域。

    为什么 ``*.example.com`` 也匹配 ``example.com``：用户写下这条规则时想的是
    「这家公司自己的站」，让他再补一条裸域规则只会制造一次「明明加了还是被拒」。
    """
    rule = normalize_host(pattern)
    if not rule:
        return False
    if rule == "*":
        return True
    if rule.startswith("*."):
        base = rule[2:]
        return bool(base) and (host == base or host.endswith("." + base))
    if rule.startswith("."):
        base = rule[1:]
        return bool(base) and (host == base or host.endswith("." + base))
    return host == rule


def dedupe_domains(values: Sequence[str]) -> tuple[str, ...]:
    """归一化并去重，保持书写顺序。配置合并与命令行追加都会用到。"""
    seen: list[str] = []
    for value in values:
        normalized = normalize_host(value)
        if normalized and normalized not in seen:
            seen.append(normalized)
    return tuple(seen)


__all__ = [
    "BACKEND_NAMES",
    "DEV_WRITE_PATHS",
    "KERNEL_MODES",
    "NETWORK_MODES",
    "PROTECTED_READ_PATHS",
    "READ_SCOPES",
    "SANDBOX_MODES",
    "BackendName",
    "FilesystemScope",
    "NetworkMode",
    "NetworkPolicy",
    "ReadScope",
    "SandboxMode",
    "SandboxSettings",
    "dedupe_domains",
    "host_matches",
    "normalize_host",
    "split_host_port",
]
