"""操作系统沙箱与网络边界。

| 模块 | 职责 |
|---|---|
| :mod:`.policy` | 运行模式、网络策略、域名匹配；纯数据与纯函数 |
| :mod:`.backend` | 后端探测（``sandbox-exec`` / ``bwrap``）与不可用时的修复建议 |
| :mod:`.seatbelt` | macOS SBPL profile 生成 |
| :mod:`.bubblewrap` | Linux ``bwrap`` argv 生成 |
| :mod:`.proxy` | 本地出口代理：按域名放行、拒绝记录 |
| :mod:`.operations` | :class:`SandboxOperations`：把上面几件装进 ``ShellOperations`` |

对外只导出装配入口与两个数据类型。CLI 需要的是「给一份配置，还我一个能跑命令的
对象」；其余细节（profile 文本、argv 顺序）属于实现，测试直接进子模块取。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.sandbox.backend import (
        SandboxBackend,
        SandboxUnavailableError,
        detect_backend,
    )
    from braid_coding_agent.sandbox.operations import (
        SandboxInfo,
        SandboxOperations,
        build_sandbox_operations,
    )
    from braid_coding_agent.sandbox.policy import (
        NETWORK_MODES,
        SANDBOX_MODES,
        NetworkMode,
        NetworkPolicy,
        SandboxMode,
        SandboxSettings,
        dedupe_domains,
    )
    from braid_coding_agent.sandbox.proxy import EgressProxy, NetworkDenial

_LAZY_EXPORTS: dict[str, str] = {
    "SandboxBackend": "braid_coding_agent.sandbox.backend",
    "SandboxUnavailableError": "braid_coding_agent.sandbox.backend",
    "detect_backend": "braid_coding_agent.sandbox.backend",
    "SandboxInfo": "braid_coding_agent.sandbox.operations",
    "SandboxOperations": "braid_coding_agent.sandbox.operations",
    "build_sandbox_operations": "braid_coding_agent.sandbox.operations",
    "NETWORK_MODES": "braid_coding_agent.sandbox.policy",
    "SANDBOX_MODES": "braid_coding_agent.sandbox.policy",
    "NetworkMode": "braid_coding_agent.sandbox.policy",
    "NetworkPolicy": "braid_coding_agent.sandbox.policy",
    "SandboxMode": "braid_coding_agent.sandbox.policy",
    "SandboxSettings": "braid_coding_agent.sandbox.policy",
    "dedupe_domains": "braid_coding_agent.sandbox.policy",
    "EgressProxy": "braid_coding_agent.sandbox.proxy",
    "NetworkDenial": "braid_coding_agent.sandbox.proxy",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "NETWORK_MODES",
    "SANDBOX_MODES",
    "EgressProxy",
    "NetworkDenial",
    "NetworkMode",
    "NetworkPolicy",
    "SandboxBackend",
    "SandboxInfo",
    "SandboxMode",
    "SandboxOperations",
    "SandboxSettings",
    "SandboxUnavailableError",
    "build_sandbox_operations",
    "dedupe_domains",
    "detect_backend",
]
