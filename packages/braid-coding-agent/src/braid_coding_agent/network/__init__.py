"""网络工具：``webfetch`` 与 ``websearch``。

四个模块分工：

| 模块 | 职责 |
|---|---|
| :mod:`.settings` | ``[web]`` 配置的默认值与 provider 表 |
| :mod:`.urls` | 目标校验（协议、凭证、私网），重定向每跳复用 |
| :mod:`.html_text` | HTML → 文本（标准库 ``html.parser``），标题提取与截断 |
| :mod:`.cache` | 抓取结果的 TTL + LRU 缓存 |
| :mod:`.fetch` | ``webfetch`` 工具 |
| :mod:`.search` | ``websearch`` 工具与三个 provider |

本模块不导入子模块：``network`` 会被 ``tools`` 与 ``permissions`` 引用，导入子模块
会把「配置常量」和「工具实例化」绑在一起，形成不必要的初始化顺序依赖。
"""

from __future__ import annotations

__all__: list[str] = []
