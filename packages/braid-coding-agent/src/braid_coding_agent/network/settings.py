"""网络工具的配置与默认值。

```json
{
  "web": {
    "enabled": true,
    "search_provider": "bing",
    "search_max_results": 5,
    "search_endpoint": "",
    "fetch_max_chars": 20000,
    "cache_ttl_seconds": 300,
    "cache_max_entries": 32,
    "timeout_seconds": 20,
    "allow_private_hosts": false
  }
}
```

## 为什么 ``allow_private_hosts`` 默认关闭

``webfetch`` 拒绝回环与私有网段，挡的是「网页内容诱导模型去读云元数据服务或局域网
管理口」这一类 SSRF。它同时挡掉了「抓本机文档站」这种正当用法，所以留一个开关；
打开它意味着你确认这台机器上跑着的东西可以被任意网页内容指使去访问。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type SearchProvider = Literal["bing", "tavily", "brave"]

#: 支持的搜索来源。``bing`` 走 RSS 输出，不需要 Key。
SEARCH_PROVIDERS: tuple[SearchProvider, ...] = ("bing", "tavily", "brave")

#: 各 provider 需要的环境变量。``bing`` 不需要。
SEARCH_PROVIDER_KEY_ENV: dict[SearchProvider, str | None] = {
    "bing": None,
    "tavily": "TAVILY_API_KEY",
    "brave": "BRAVE_API_KEY",
}

#: 各 provider 的默认端点。
SEARCH_PROVIDER_ENDPOINTS: dict[SearchProvider, str] = {
    "bing": "https://www.bing.com/search",
    "tavily": "https://api.tavily.com/search",
    "brave": "https://api.search.brave.com/res/v1/web/search",
}

DEFAULT_SEARCH_PROVIDER: SearchProvider = "bing"
DEFAULT_SEARCH_MAX_RESULTS = 5
DEFAULT_FETCH_MAX_CHARS = 20_000
DEFAULT_CACHE_TTL_SECONDS = 300
DEFAULT_CACHE_MAX_ENTRIES = 32
DEFAULT_TIMEOUT_SECONDS = 20.0
#: 搜索结果条数的硬上限。给到 20 已经能覆盖一次调研，再多就是让模型读链接清单。
MAX_SEARCH_RESULTS = 20
#: 抓取内容长度的硬上限（字符）。
MAX_FETCH_CHARS = 200_000
#: 工具描述里报给模型的默认 UA。有些站点按 UA 返回不同的页面。
DEFAULT_USER_AGENT = "braid/0.1 (+https://github.com/; agent harness)"


@dataclass(slots=True, frozen=True)
class WebSettings:
    """``web`` 一节合并后的结果。"""

    enabled: bool = True
    search_provider: SearchProvider = DEFAULT_SEARCH_PROVIDER
    search_max_results: int = DEFAULT_SEARCH_MAX_RESULTS
    #: 覆盖 provider 的默认端点。空串表示用默认值。
    search_endpoint: str | None = None
    fetch_max_chars: int = DEFAULT_FETCH_MAX_CHARS
    cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS
    cache_max_entries: int = DEFAULT_CACHE_MAX_ENTRIES
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    allow_private_hosts: bool = False
    user_agent: str = DEFAULT_USER_AGENT

    def endpoint_for(self, provider: SearchProvider) -> str:
        """该 provider 实际使用的地址。"""
        return self.search_endpoint or SEARCH_PROVIDER_ENDPOINTS[provider]

    def api_key_env_for(self, provider: SearchProvider) -> str | None:
        return SEARCH_PROVIDER_KEY_ENV[provider]


__all__ = [
    "DEFAULT_CACHE_MAX_ENTRIES",
    "DEFAULT_CACHE_TTL_SECONDS",
    "DEFAULT_FETCH_MAX_CHARS",
    "DEFAULT_SEARCH_MAX_RESULTS",
    "DEFAULT_SEARCH_PROVIDER",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_USER_AGENT",
    "MAX_FETCH_CHARS",
    "MAX_SEARCH_RESULTS",
    "SEARCH_PROVIDERS",
    "SEARCH_PROVIDER_ENDPOINTS",
    "SEARCH_PROVIDER_KEY_ENV",
    "SearchProvider",
    "WebSettings",
]
