"""Provider 适配器。

每个适配器只做一件事：把某个线上协议的流，转换成 :mod:`pi_ai.event_stream` 的
统一事件协议。它不负责选择模型、解析凭证、重试——那是 ``Models``（S04）的事。

本包目前只有 :mod:`pi_ai.providers.faux`（S02）；``openai_compat`` 在 S03 加入。
"""

from __future__ import annotations

__all__: list[str] = []
