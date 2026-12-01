"""MCP 工具目录：Eager 与 Lazy 两种注册策略共用的唯一事实源。

发现结果先进入目录，注册只是目录的一个视图。这样 ``tools/list_changed`` 之后
搜索、加载、权限判定与提示词目录都从同一份数据派生，不会出现"搜索能搜到、
调用却报未注册"的错位。

``loading`` 在目录里已经解析成最终值：单工具设置优先于服务器设置，服务器设置
优先于全局设置。注册逻辑不再重复这套优先级。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

from braid_mcp import McpTool

type LoadingMode = Literal["lazy", "eager"]


def estimate_tokens(text: str) -> int:
    """粗略 Token 估算：四个字符一个 Token。只用于预算裁剪，不用于计费。"""
    return max(1, math.ceil(len(text) / 4))


@dataclass(slots=True, frozen=True)
class ToolEntry:
    """目录里的一项。``provider_name`` 是模型看到的工具名。"""

    server: str
    tool: McpTool
    provider_name: str
    loading: LoadingMode
    permission: str | None = None


class ToolCatalog:
    """全部服务器发现出来的工具，按服务器分组保存。"""

    def __init__(self) -> None:
        self._by_server: dict[str, list[ToolEntry]] = {}
        self._by_name: dict[str, ToolEntry] = {}

    @property
    def entries(self) -> list[ToolEntry]:
        return [entry for entries in self._by_server.values() for entry in entries]

    def replace_server(self, server: str, entries: list[ToolEntry]) -> None:
        for entry in self._by_server.get(server, []):
            self._by_name.pop(entry.provider_name, None)
        self._by_server[server] = list(entries)
        for entry in entries:
            self._by_name[entry.provider_name] = entry

    def remove_server(self, server: str) -> None:
        for entry in self._by_server.pop(server, []):
            self._by_name.pop(entry.provider_name, None)

    def get(self, provider_name: str) -> ToolEntry | None:
        return self._by_name.get(provider_name)

    def by_server(self, server: str) -> list[ToolEntry]:
        return list(self._by_server.get(server, []))

    def lazy(self) -> list[ToolEntry]:
        return [entry for entry in self.entries if entry.loading == "lazy"]

    def search(self, query: str, *, server: str | None = None, limit: int = 10) -> list[ToolEntry]:
        """按名字与描述打分。空查询返回前 ``limit`` 项。"""
        candidates = self.by_server(server) if server is not None else self.entries
        text = query.strip().lower()
        if not text:
            return candidates[:limit]
        tokens = [token for token in text.split() if token]
        scored: list[tuple[int, int, ToolEntry]] = []
        for index, entry in enumerate(candidates):
            haystack = " ".join(
                (
                    entry.provider_name,
                    entry.tool.name,
                    entry.server,
                    entry.tool.description or "",
                )
            ).lower()
            score = _score(text, tokens, haystack, entry)
            if score:
                scored.append((score, -index, entry))
        scored.sort(reverse=True)
        return [entry for _, _, entry in scored[:limit]]


def _score(text: str, tokens: list[str], haystack: str, entry: ToolEntry) -> int:
    raw = entry.tool.name.lower()
    provider = entry.provider_name.lower()
    if text in (raw, provider):
        return 100
    if raw.startswith(text) or provider.startswith(text):
        return 70
    if text in raw or text in provider:
        return 50
    hits = sum(1 for token in tokens if token in haystack)
    if hits == len(tokens):
        return 30 + hits
    return 10 + hits if hits else 0


__all__ = ["LoadingMode", "ToolCatalog", "ToolEntry", "estimate_tokens"]
