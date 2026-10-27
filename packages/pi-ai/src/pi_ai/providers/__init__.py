"""Provider 适配器。

每个适配器只做一件事：把某个线上协议的流，转换成 :mod:`pi_ai.event_stream` 的
统一事件协议。它不负责选择模型、解析凭证、重试——那是 ``Models``（S04）的事。

本包目前有两个适配器：:mod:`pi_ai.providers.faux`（S02，脚本化）与
:mod:`pi_ai.providers.openai_compat`（S03，真实 SSE）。两者共用同一条事件协议，
所以"换 Provider 行为就变"的 bug 会在测试里暴露，而不是在上线后。
"""

from __future__ import annotations

__all__: list[str] = []
