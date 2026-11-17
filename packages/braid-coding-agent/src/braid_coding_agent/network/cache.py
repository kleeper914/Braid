"""抓取结果的短期缓存：同一会话里重复读同一页不该再发一次请求。

缓存键是**规范化之后的 URL**。命中时工具会明确告诉模型「这是缓存内容」：一份被
缓存了五分钟的页面与刚抓下来的页面在内容上可能不同，模型需要知道这一点。

容量与时间是双上限：只留最近 ``max_entries`` 条（LRU），每条最多活 ``ttl`` 秒。
两个上限都必要——只限条数的话，一次长会话会不停返回陈旧内容；只限时间的话，
一个循环抓取的模型能在一分钟内把内存吃满。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class CachedPage:
    """一次抓取的结果快照。"""

    url: str
    status: int
    content_type: str
    title: str | None
    text: str
    byte_count: int
    truncated: bool
    fetched_at: float


class ResponseCache:
    """带 TTL 与容量上限的 LRU 缓存。"""

    def __init__(
        self,
        *,
        ttl_seconds: float,
        max_entries: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = ttl_seconds
        self._max_entries = max(1, max_entries)
        self._clock = clock
        self._entries: OrderedDict[str, CachedPage] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, url: str) -> CachedPage | None:
        """取一条缓存。过期条目在取出时就地删除。"""
        entry = self._entries.get(url)
        if entry is None:
            self.misses += 1
            return None
        if self._ttl <= 0 or self._clock() - entry.fetched_at > self._ttl:
            del self._entries[url]
            self.misses += 1
            return None
        self._entries.move_to_end(url)
        self.hits += 1
        return entry

    def put(self, page: CachedPage) -> None:
        self._entries[page.url] = page
        self._entries.move_to_end(page.url)
        while len(self._entries) > self._max_entries:
            self._entries.popitem(last=False)

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


__all__ = ["CachedPage", "ResponseCache"]
