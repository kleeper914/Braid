"""LSP 接入：语言服务器的配置、连接、路由与 ``lsp`` 工具。

分四层，每层只依赖下一层：

- :mod:`.settings` —— 配置文件里 ``[lsp.<name>]`` 的形状与路由规则（纯数据）；
- :mod:`.protocol` —— ``Content-Length`` 分帧与四类失败（纯函数 + 异常）；
- :mod:`.client` —— 一台服务器的进程、握手、文档同步与诊断等待；
- :mod:`.manager` —— 按扩展名路由、按根复用、失败后重启；
- :mod:`.tool` —— 模型看到的那个工具，负责格式化与错误措辞。

导入包本身零 I/O：不探测可执行文件、不 spawn 进程。服务器在第一次调用 ``lsp`` 工具
时才启动，因此"配置了但这次没用到"不会付出任何启动成本。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.lsp.client import LspClient
    from braid_coding_agent.lsp.manager import LspManager
    from braid_coding_agent.lsp.model import Diagnostic, Location, Severity, Symbol
    from braid_coding_agent.lsp.protocol import (
        LspError,
        LspProtocolError,
        LspResponseError,
        LspServerGone,
        LspTimeout,
    )
    from braid_coding_agent.lsp.settings import (
        DEFAULT_LSP_TIMEOUT_SECONDS,
        LspServerSettings,
        LspSettings,
        merge_extensions,
        normalize_extension,
    )
    from braid_coding_agent.lsp.tool import (
        LSP_ACTION_NAMES,
        LSP_PARAMETERS,
        PROMPT_GUIDELINES,
        PROMPT_SNIPPET,
        create_lsp_tool,
    )

#: 导出名 → 定义它的模块。只读配置时不会加载语言服务器客户端。
_LAZY_EXPORTS: dict[str, str] = {
    "LspClient": "braid_coding_agent.lsp.client",
    "LspManager": "braid_coding_agent.lsp.manager",
    "Diagnostic": "braid_coding_agent.lsp.model",
    "Location": "braid_coding_agent.lsp.model",
    "Severity": "braid_coding_agent.lsp.model",
    "Symbol": "braid_coding_agent.lsp.model",
    "LspError": "braid_coding_agent.lsp.protocol",
    "LspProtocolError": "braid_coding_agent.lsp.protocol",
    "LspResponseError": "braid_coding_agent.lsp.protocol",
    "LspServerGone": "braid_coding_agent.lsp.protocol",
    "LspTimeout": "braid_coding_agent.lsp.protocol",
    "DEFAULT_LSP_TIMEOUT_SECONDS": "braid_coding_agent.lsp.settings",
    "LspServerSettings": "braid_coding_agent.lsp.settings",
    "LspSettings": "braid_coding_agent.lsp.settings",
    "merge_extensions": "braid_coding_agent.lsp.settings",
    "normalize_extension": "braid_coding_agent.lsp.settings",
    "LSP_ACTION_NAMES": "braid_coding_agent.lsp.tool",
    "LSP_PARAMETERS": "braid_coding_agent.lsp.tool",
    "PROMPT_GUIDELINES": "braid_coding_agent.lsp.tool",
    "PROMPT_SNIPPET": "braid_coding_agent.lsp.tool",
    "create_lsp_tool": "braid_coding_agent.lsp.tool",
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
    "DEFAULT_LSP_TIMEOUT_SECONDS",
    "LSP_ACTION_NAMES",
    "LSP_PARAMETERS",
    "PROMPT_GUIDELINES",
    "PROMPT_SNIPPET",
    "Diagnostic",
    "Location",
    "LspClient",
    "LspError",
    "LspManager",
    "LspProtocolError",
    "LspResponseError",
    "LspServerGone",
    "LspServerSettings",
    "LspSettings",
    "LspTimeout",
    "Severity",
    "Symbol",
    "create_lsp_tool",
    "merge_extensions",
    "normalize_extension",
]
