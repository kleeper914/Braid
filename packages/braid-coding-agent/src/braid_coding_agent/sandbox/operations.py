"""``SandboxOperations``：在 ``ShellOperations`` 这一层套上技术边界。

选这一层有两个原因：

1. 工具只认 :class:`~braid_coding_agent.tools.operations.ShellOperations`。包装它，
   ``bash`` 的实现一行都不用改，换会话、换 ``cwd``、换 shell 都是同一个对象。
2. 边界属于「执行」而不是「策略」。权限引擎回答「要不要问用户」，这里回答
   「放行了之后，最多能做到什么」。两句话写在两个地方，调试时不会互相甩锅。

```text
PermissionEngine.authorize  →  ask / allow / deny
        ↓ allow
SandboxOperations.exec      →  sandbox-exec -p <profile> bash -c <cmd>
        ↓                             或 bwrap ... -- bash -c <cmd>
LocalShellOperations.exec   →  子进程，输出流回 bash 工具
```

## ``network-only`` 为什么存在

内核沙箱要求系统提供一个能用的后端。macOS 27 上 ``sandbox-exec`` 已经会出现
``sandbox_apply: Operation not permitted``（App Sandbox 与虚拟化环境都会触发），
Linux 上也可能没有 ``bwrap``。此时把整个 ``bash`` 关掉太粗暴，把它当无事发生又太
不诚实。``network-only`` 是第三条路：文件不受限，出口仍然按域名过滤，并且
:class:`SandboxInfo` 会明说 ``filesystem = "unconfined"``。

## 结果里为什么要带 ``sandbox`` 字段

模型看不到进程边界。``curl`` 被代理拒绝时，它拿到的只有 ``exit code 1``。把
模式、后端、网络策略与被拒绝的主机写进工具结果，模型下一回合就能自己改方案
（换域名、请用户加白名单、改用只读信息），而不是反复重试同一条命令。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue
from braid_coding_agent.sandbox.backend import SandboxBackend, detect_backend
from braid_coding_agent.sandbox.bubblewrap import bubblewrap_argv
from braid_coding_agent.sandbox.policy import (
    FilesystemScope,
    NetworkMode,
    NetworkPolicy,
    SandboxMode,
    SandboxSettings,
)
from braid_coding_agent.sandbox.proxy import EgressProxy, NetworkDenial
from braid_coding_agent.sandbox.seatbelt import seatbelt_profile
from braid_coding_agent.tools.operations import LocalShellOperations, ShellOperations

#: 代理相关环境变量。大小写两套都写：curl 读小写优先，很多 Python 库读大写。
_PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


@dataclass(slots=True, frozen=True)
class SandboxInfo:
    """一次运行实际生效的边界。写进 ``bash`` 结果、``/sandbox`` 与提示词之外的地方。"""

    mode: SandboxMode
    backend: str
    filesystem: FilesystemScope
    network: NetworkMode
    proxy: str | None = None
    note: str | None = None

    def to_json(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "mode": self.mode,
            "backend": self.backend,
            "filesystem": self.filesystem,
            "network": self.network,
        }
        if self.proxy is not None:
            payload["proxy"] = self.proxy
        if self.note is not None:
            payload["note"] = self.note
        return payload

    def summary(self) -> str:
        """一行给终端看的话：``workspace-write · seatbelt · 网络 proxy``。"""
        parts = [self.mode, self.backend, f"网络 {self.network}"]
        if self.proxy is not None:
            parts.append(self.proxy)
        return " · ".join(parts)


class SandboxOperations:
    """把命令送进沙箱执行。构造后先 ``await start()``，用完 ``await close()``。"""

    def __init__(
        self,
        settings: SandboxSettings,
        *,
        workspace: str,
        backend: SandboxBackend | None = None,
        proxy: EgressProxy | None = None,
        shell: str = "bash",
        local: ShellOperations | None = None,
        model_hosts: Sequence[str] = (),
        platform: str | None = None,
    ) -> None:
        self._settings = settings
        self._workspace = os.path.abspath(workspace)
        self._backend = backend
        self._proxy = proxy
        self._shell = shell
        self._base_local: ShellOperations = (
            local if local is not None else LocalShellOperations(shell=shell)
        )
        self._local = self._base_local
        self._model_hosts = tuple(model_hosts)
        self._platform = platform
        self._started = False

    # ---------------------------------------------------------------- 生命周期

    async def start(self) -> None:
        """起代理、探测后端并拼好 argv 前缀。可重复调用。"""
        if self._started:
            return
        if self._settings.mode != "off" and self._proxy is not None:
            await self._proxy.start()
        if self._backend is not None and self._settings.enabled:
            self._local = LocalShellOperations(
                shell=self._shell,
                prefix=self.command_prefix(),
            )
        self._started = True

    async def close(self) -> None:
        if self._proxy is not None:
            await self._proxy.close()
        self._started = False

    # ------------------------------------------------------------------ 判定面

    @property
    def settings(self) -> SandboxSettings:
        return self._settings

    @property
    def workspace(self) -> str:
        return self._workspace

    @property
    def policy(self) -> NetworkPolicy | None:
        """出口代理正在用的判定表。``None`` 表示本次运行没有出口过滤。"""
        if self._settings.mode == "off":
            return None
        return self._proxy.policy if self._proxy is not None else None

    @property
    def info(self) -> SandboxInfo:
        active_proxy = None if self._settings.mode == "off" else self._proxy
        return SandboxInfo(
            mode=self._settings.mode,
            backend=(
                self._backend.name
                if self._backend is not None and self._settings.enabled
                else "none"
            ),
            filesystem=self._settings.filesystem_scope,
            network="allow" if self._settings.mode == "off" else self._settings.network,
            proxy=(active_proxy.url if active_proxy is not None and active_proxy.port else None),
            note=self._note(),
        )

    def take_denials(self) -> tuple[NetworkDenial, ...]:
        """取走上次执行以来被代理拒绝的出站连接。"""
        if self._settings.mode == "off" or self._proxy is None:
            return ()
        return self._proxy.take_denials()

    def apply_permission(self, mode: str, restriction: str) -> None:
        """按审批模式与只读限制调整执行边界。

        ``full`` 关闭内核沙箱；``read-only`` 限制把沙箱切到只读；``plan`` 与其余
        情况使用可写工作区。从 ``full`` 启动的会话没有预建后端，这里按需探测。
        需要内核边界而后端不可用时直接抛错，调用方会保持原模式；没有后端却报告
        ``read-only`` 会让状态栏与实际执行能力互相矛盾。
        """
        target: str
        if restriction == "read-only":
            target = "read-only"
        elif restriction == "plan":
            target = "workspace-write"
        elif mode == "full":
            target = "off"
        elif self._settings.mode == "read-only":
            target = "read-only"
        else:
            target = "workspace-write"

        if target == "off":
            self._settings = replace(self._settings, mode=target)
            self._local = self._base_local
            return

        if self._backend is None:
            self._backend = detect_backend(
                self._settings.backend,
                platform=self._platform,
                executable=self._settings.executable,
            )
        if self._proxy is None and self._settings.network in ("proxy", "deny"):
            self._proxy = EgressProxy(self._settings.network_policy(self._model_hosts))
        self._settings = replace(self._settings, mode=target)
        self._local = LocalShellOperations(
            shell=self._shell,
            prefix=self.command_prefix(),
        )
        self._started = False

    def derive(self, mode: str, restriction: str) -> SandboxOperations:
        """按另一个会话的审批模式与限制造一份独立边界。

        子代理需要自己的执行边界：父会话切到 ``full`` 时，已经运行的子代理不能
        跟着失去沙箱。后端与代理可以共享；代理不存在而策略要求代理时改成
        ``deny``，把网络失败关闭，避免为每个短命子代理再开一个监听端口。
        """
        if restriction == "read-only":
            target = "read-only"
        elif restriction == "plan":
            target = "workspace-write"
        elif mode == "full":
            target = "off"
        elif self._settings.mode == "read-only":
            target = "read-only"
        else:
            target = "workspace-write"

        settings = replace(self._settings, mode=target)
        if target == "off":
            return SandboxOperations(
                settings,
                workspace=self._workspace,
                backend=None,
                proxy=None,
                shell=self._shell,
                model_hosts=self._model_hosts,
                platform=self._platform,
            )
        backend = self._backend
        if backend is None:
            backend = detect_backend(
                settings.backend,
                platform=self._platform,
                executable=settings.executable,
            )
        if self._proxy is None and settings.network == "proxy":
            settings = replace(settings, network="deny")
        return SandboxOperations(
            settings,
            workspace=self._workspace,
            backend=backend,
            proxy=self._proxy,
            shell=self._shell,
            model_hosts=self._model_hosts,
            platform=self._platform,
        )

    # ------------------------------------------------------------------- 执行

    async def exec(
        self,
        command: str,
        cwd: str,
        *,
        on_data: Callable[[bytes], None],
        timeout: float | None,
        signal: CancelToken | None,
        env: Mapping[str, str] | None,
        escalated: bool = False,
    ) -> int:
        """与 :meth:`ShellOperations.exec` 同形，额外注入代理与标记环境变量。"""
        if not self._started:
            await self.start()
        runner = self._base_local if escalated else self._local
        return await runner.exec(
            command,
            cwd,
            on_data=on_data,
            timeout=timeout,
            signal=signal,
            env=self._child_env(env, escalated=escalated),
        )

    # ------------------------------------------------------------------- 内部

    def _child_env(self, env: Mapping[str, str] | None, *, escalated: bool) -> Mapping[str, str]:
        """在调用方给的环境上补代理变量与 ``BRAID_SANDBOX``。

        不设 ``NO_PROXY``：绕过代理的例外会让「按域名放行」出现一条静默的旁路，
        而且回环地址本来就不该是出站目标。需要访问本机服务时把主机加进允许列表。
        """
        merged: dict[str, str] = dict(os.environ if env is None else env)
        if escalated or self._settings.mode == "off":
            merged["BRAID_SANDBOX"] = "off"
            return merged
        merged["BRAID_SANDBOX"] = self._settings.mode
        if self._proxy is not None and self._proxy.port:
            for key in _PROXY_ENV_KEYS:
                merged[key] = self._proxy.url
        return merged

    def command_prefix(self) -> tuple[str, ...]:
        """本次运行加在 ``bash`` 之前的 argv。没有内核后端时是空元组。

        公开它有两个用处：``start()`` 用它构造执行器；排查"沙箱到底有没有生效"时，
        把这段 argv 打出来比读 profile 快得多（``/sandbox`` 与测试都用它）。
        """
        if self._backend is None or not self._settings.enabled:
            return ()
        if self._backend.name == "seatbelt":
            profile = seatbelt_profile(
                workspace=self._workspace,
                read_scope=self._settings.read,
                writable=self._settings.mode == "workspace-write",
                writable_paths=self._writable_roots(),
                readable_paths=self._settings.readable_paths,
                deny_read_paths=self._settings.deny_read_paths,
                proxy_port=self._proxy.port if self._proxy is not None else None,
                # 有代理时"全断"由代理返回 403 完成：内核只放行代理端口，出口仍然为零，
                # 但模型能拿到"为什么被拒"。没有代理时，deny 退回内核级断网，allow 显式
                # 放开网络，proxy 保持关闭（代理缺失不能变成全放行）。
                deny_network=self._settings.network == "deny" and self._proxy is None,
                allow_network=self._settings.network == "allow",
            )
            return (self._backend.executable, "-p", profile)

        return tuple(
            bubblewrap_argv(
                workspace=self._workspace,
                chdir=self._workspace,
                read_scope=self._settings.read,
                writable=self._settings.mode == "workspace-write",
                writable_paths=self._writable_roots(),
                readable_paths=self._settings.readable_paths,
                deny_read_paths=self._settings.deny_read_paths,
                unshare_net=self._settings.network == "deny",
            )
        )

    def _writable_roots(self) -> tuple[str, ...]:
        """工作区之外还允许写的目录：配置里声明的 + 临时目录。

        临时目录必须带上：``mktemp``、编译器的中间文件、``pip`` 的构建目录都在那里，
        少一条会让大量正常命令以「Permission denied」失败。
        """
        roots = [*self._settings.writable_paths]
        for name in ("TMPDIR", "TMP", "TEMP"):
            value = os.environ.get(name)
            if value:
                roots.append(value)
        return tuple(roots)

    def _note(self) -> str | None:
        if self._settings.mode == "off":
            return "没有沙箱：命令以当前用户权限运行"
        if self._settings.mode == "network-only":
            return "仅出口过滤：文件系统不受限，代理只拦得住遵守 HTTP(S)_PROXY 的程序"
        if (
            self._backend is not None
            and self._backend.name == "bubblewrap"
            and self._settings.network == "proxy"
        ):
            return (
                "Linux 上内核沙箱无法只放行代理端口，域名过滤依赖代理环境变量；"
                '需要硬边界请把 network 设成 "deny"'
            )
        return None


async def build_sandbox_operations(
    settings: SandboxSettings,
    *,
    workspace: str,
    model_hosts: Sequence[str] = (),
    shell: str = "bash",
    platform: str | None = None,
    lazy: bool = False,
) -> SandboxOperations | None:
    """按配置装配沙箱。``mode = "off"`` 返回 ``None``（保持今天的行为）。

    :raises SandboxUnavailableError: 配置要求内核沙箱但后端不可用。调用方必须让
        进程停下——静默退回无沙箱执行是最糟的一种「成功」。
    """
    if not settings.enabled:
        if not lazy:
            return None
        operations = SandboxOperations(
            settings,
            workspace=workspace,
            backend=None,
            proxy=None,
            shell=shell,
            model_hosts=model_hosts,
            platform=platform,
        )
        return operations
    backend = (
        detect_backend(settings.backend, platform=platform, executable=settings.executable)
        if settings.needs_kernel_backend
        else None
    )
    proxy: EgressProxy | None = None
    if settings.network in ("proxy", "deny"):
        proxy = EgressProxy(settings.network_policy(model_hosts))
    operations = SandboxOperations(
        settings,
        workspace=workspace,
        backend=backend,
        proxy=proxy,
        shell=shell,
        model_hosts=model_hosts,
        platform=platform,
    )
    await operations.start()
    return operations


__all__ = ["SandboxInfo", "SandboxOperations", "build_sandbox_operations"]
