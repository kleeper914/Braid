"""语言服务器的配置形状：谁能启动、处理哪些扩展名、等多久。

一个 ``[lsp.<name>]`` 表描述一台服务器。字段的取舍：

- ``command`` 是 **argv 数组**，不是一段 shell 命令。语言服务器由我们自己 spawn，
  经过 shell 只会多一层引号解析与一条多余的进程；写错一个空格就变成"服务器起不来"。
- ``extensions`` 决定路由。一台服务器声明自己认识的扩展名，文件按扩展名找第一台
  匹配的服务器；没有声明扩展名的服务器永远收不到文件。
- ``language_id`` 是 LSP 的 ``languageId`` 字段，由配置文件写死而不是从扩展名猜。
  猜错时服务器的行为是"静默不分析"，比启动失败更难排查。
- ``root_markers`` 用来定工作区根。语言服务器按根目录找项目配置（``pyproject.toml``、
  ``go.mod``、``tsconfig.json``），根定错会让它按错误的解释器与依赖分析代码。
  从文件所在目录向上找第一个含标记的目录，找不到就用会话的工作目录。
- ``timeout_seconds`` 是一次请求的等待上限。语言服务器首次分析一个大项目可以花掉
  十几秒，默认 15 秒；超时之后客户端会被关掉并在下一次调用时重启，不留一个半死的进程。

``enabled = false`` 的服务器条目保留在配置里但不启动，``command`` 可以省略——这是
"临时关掉一台服务器"的写法，不用删掉整段配置。
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from braid_ai.types import JsonValue

#: 一次 LSP 请求的默认等待上限（秒）。
DEFAULT_LSP_TIMEOUT_SECONDS = 15.0
#: 关闭服务器时等它自己退出的上限（秒）。超时就杀进程组。
SHUTDOWN_TIMEOUT_SECONDS = 2.0


@dataclass(slots=True, frozen=True)
class LspServerSettings:
    """一台语言服务器的启动方式与路由规则。

    ``name`` 是配置里的表名，用于日志、错误消息与客户端缓存键。
    """

    name: str
    command: tuple[str, ...]
    extensions: tuple[str, ...]
    language_id: str
    root_markers: tuple[str, ...] = ()
    initialization_options: Mapping[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    env: Mapping[str, str] = field(default_factory=dict[str, str])
    timeout_seconds: float = DEFAULT_LSP_TIMEOUT_SECONDS
    enabled: bool = True

    def handles(self, path: str) -> bool:
        """这台服务器是否处理这个文件（只看扩展名，小写比较）。"""
        return os.path.splitext(path)[1].lower() in self.extensions


@dataclass(slots=True, frozen=True)
class LspSettings:
    """全部语言服务器，顺序即路由优先级。"""

    servers: tuple[LspServerSettings, ...] = ()

    @property
    def enabled_servers(self) -> tuple[LspServerSettings, ...]:
        return tuple(server for server in self.servers if server.enabled)

    @property
    def has_servers(self) -> bool:
        """是否有可用的服务器。没有时 CLI 不装配 ``lsp`` 工具。"""
        return bool(self.enabled_servers)

    def server_for(self, path: str) -> LspServerSettings | None:
        """按扩展名找第一台匹配的服务器。"""
        for server in self.servers:
            if server.enabled and server.handles(path):
                return server
        return None

    def extensions(self) -> tuple[str, ...]:
        """全部已启用服务器声明的扩展名，按配置顺序去重。错误消息里用它提示可用值。"""
        seen: dict[str, None] = {}
        for server in self.enabled_servers:
            for extension in server.extensions:
                seen.setdefault(extension, None)
        return tuple(seen)

    def describe(self) -> str:
        """一行摘要，给 `/status` 与错误消息用。"""
        if not self.enabled_servers:
            return "未配置语言服务器"
        parts = [
            f"{server.name}[{', '.join(server.extensions)}]" for server in self.enabled_servers
        ]
        return " ".join(parts)


def normalize_extension(value: str) -> str:
    """扩展名归一化：补前导点、转小写。``"PY"`` 与 ``".py"`` 都收。"""
    text = value.strip().lower()
    if not text:
        return text
    return text if text.startswith(".") else f".{text}"


def merge_extensions(values: Sequence[str]) -> tuple[str, ...]:
    """一组扩展名：逐个归一化、去掉重复，保持书写顺序。"""
    ordered: dict[str, None] = {}
    for value in values:
        ordered.setdefault(normalize_extension(value), None)
    return tuple(ordered)


__all__ = [
    "DEFAULT_LSP_TIMEOUT_SECONDS",
    "SHUTDOWN_TIMEOUT_SECONDS",
    "LspServerSettings",
    "LspSettings",
    "merge_extensions",
    "normalize_extension",
]
