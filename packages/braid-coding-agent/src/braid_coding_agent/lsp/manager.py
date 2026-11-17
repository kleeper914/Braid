"""语言服务器的路由与复用：一个文件该交给谁、服务器什么时候启动、失败后怎么办。

路由只看扩展名：按配置顺序取第一台 ``enabled`` 且声明了这个扩展名的服务器。多台服务器
抢同一个扩展名时先声明的赢——"只想用 ruff 的服务器"靠 ``enabled = false`` 表达，
不靠调整顺序碰运气。

工作区根按 ``root_markers`` 从文件所在目录向上找。找到的根决定服务器的项目配置与
解释器：根定在仓库根，``pyproject.toml`` 里的 ``[tool.pyright]`` 与虚拟环境才会生效。
没有任何标记时用会话的工作目录。``workspace/symbol`` 没有具体文件，按工作目录找根。

客户端按 ``(服务器名, 根)`` 缓存并复用。同一个根上的十次诊断调用共享一个进程——
每次调用重启服务器会让每次等待都变成冷启动。操作失败时（超时、进程退出、协议错乱）
**丢弃**那个客户端：卡在分析里的进程留着重用只会让后续调用连着超时，下一次调用
重新 spawn，状态从 ``didOpen`` 重来。

文件内容由本层读取（线程池里读，不阻塞事件循环），读完之后先 ``sync`` 再查询。
理由：语言服务器的所有 ``textDocument/*`` 请求都假设文件"已经打开"，没打开的文件
在部分服务器上会返回空结果；而磁盘上的内容可能刚被 ``edit`` 改过，服务器手上的
版本已经过期。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Coroutine, Sequence
from typing import TypeVar

from braid_ai.cancel import CancelToken
from braid_coding_agent.lsp.client import LspClient
from braid_coding_agent.lsp.model import Diagnostic, Location, Symbol
from braid_coding_agent.lsp.protocol import (
    LspProtocolError,
    LspServerGone,
    LspTimeout,
)
from braid_coding_agent.lsp.settings import LspServerSettings, LspSettings

T = TypeVar("T")

#: 需要重启客户端的失败：超时（可能卡在分析里）、进程没了、对面说的不是 LSP。
_RESTART_ERRORS = (LspTimeout, LspServerGone, LspProtocolError)


class LspManager:
    """一次进程运行内的全部语言服务器。惰性启动，按根复用。"""

    def __init__(self, settings: LspSettings, *, cwd: str) -> None:
        self._settings = settings
        self._cwd = cwd
        self._clients: dict[tuple[str, str], LspClient] = {}

    @property
    def settings(self) -> LspSettings:
        return self._settings

    @property
    def cwd(self) -> str:
        """会话工作目录：没有 ``root_markers`` 命中时用它当工作区根。"""
        return self._cwd

    def server_for(self, path: str) -> LspServerSettings | None:
        return self._settings.server_for(path)

    def describe(self) -> str:
        """给错误消息与 ``/status`` 用的一行摘要。"""
        return self._settings.describe()

    # -------------------------------------------------------------------- 查询

    async def diagnostics(
        self, path: str, *, signal: CancelToken | None = None
    ) -> tuple[Diagnostic, ...]:
        client = await self._client_for_path(path)
        text = await _read_text(path)
        return await self._guard(client, client.diagnostics(path, text, signal=signal))

    async def definition(
        self, path: str, line: int, column: int, *, signal: CancelToken | None = None
    ) -> list[Location]:
        client = await self._client_for_path(path)
        text = await _read_text(path)
        await self._guard(client, client.sync(path, text))
        return await self._guard(client, client.definition(path, line, column, signal=signal))

    async def references(
        self, path: str, line: int, column: int, *, signal: CancelToken | None = None
    ) -> list[Location]:
        client = await self._client_for_path(path)
        text = await _read_text(path)
        await self._guard(client, client.sync(path, text))
        return await self._guard(client, client.references(path, line, column, signal=signal))

    async def document_symbols(
        self, path: str, *, signal: CancelToken | None = None
    ) -> list[Symbol]:
        client = await self._client_for_path(path)
        text = await _read_text(path)
        await self._guard(client, client.sync(path, text))
        return await self._guard(client, client.document_symbols(path, signal=signal))

    async def workspace_symbols(
        self, query: str, *, signal: CancelToken | None = None
    ) -> list[Symbol]:
        """工作区符号搜索。没有具体文件可依，用第一台启用的服务器与工作目录的根。"""
        servers = self._settings.enabled_servers
        if not servers:
            raise LspServerGone(f"没有启用的语言服务器（{self._settings.describe()}）")
        server = servers[0]
        root = _find_root(
            os.path.join(self._cwd, f"workspace{server.extensions[0]}"),
            server.root_markers,
            fallback=self._cwd,
        )
        client = await self._client_for(server, root)
        return await self._guard(client, client.workspace_symbols(query, signal=signal))

    # ---------------------------------------------------------------- 生命周期

    async def close(self) -> None:
        """关闭全部客户端。进程退出前调用。"""
        clients = list(self._clients.values())
        self._clients.clear()
        for client in clients:
            await client.close()

    # ------------------------------------------------------------------ 内部

    async def _client_for_path(self, path: str) -> LspClient:
        server = self._settings.server_for(path)
        if server is None:
            raise LspServerGone(
                f"没有语言服务器处理 {os.path.splitext(path)[1] or '无扩展名文件'}"
                f"（已配置：{self._settings.describe()}）"
            )
        root = _find_root(path, server.root_markers, fallback=self._cwd)
        return await self._client_for(server, root)

    async def _client_for(self, server: LspServerSettings, root: str) -> LspClient:
        key = (server.name, root)
        client = self._clients.get(key)
        if client is not None and not client.alive:
            await client.close()
            self._clients.pop(key, None)
            client = None
        if client is None:
            client = LspClient(server, root=root)
            await client.start()
            self._clients[key] = client
        return client

    async def _guard(self, client: LspClient, awaitable: Coroutine[object, object, T]) -> T:
        """执行一个客户端操作；可恢复的失败丢掉客户端后原样抛出。"""
        try:
            return await awaitable
        except _RESTART_ERRORS:
            for key, cached in list(self._clients.items()):
                if cached is client:
                    self._clients.pop(key, None)
            await client.close()
            raise


async def _read_text(path: str) -> str:
    return await asyncio.to_thread(_read_file, path)


def _read_file(path: str) -> str:
    with open(path, encoding="utf-8", errors="replace") as handle:
        return handle.read()


def _find_root(path: str, markers: Sequence[str], *, fallback: str) -> str:
    """从文件所在目录向上找第一个含标记文件的目录。找不到用 ``fallback``。"""
    if not markers:
        return fallback
    current = os.path.dirname(os.path.abspath(path)) or fallback
    while True:
        if any(os.path.exists(os.path.join(current, marker)) for marker in markers):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return fallback
        current = parent


__all__ = ["LspManager"]
