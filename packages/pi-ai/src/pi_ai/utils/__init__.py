"""工具子模块：时钟、ID、文本与 JSON 的边界工具。

这里放"必须可注入的外部输入"，而不是随手可用的 helper。一条判断标准：如果一段逻辑
的正确性依赖"现在几点""这次生成的 id 是什么"，它就应该从这里取，而不是直接调用
``time``/``uuid``——否则 golden 测试会随机失败（PLAN §3.6）。
"""

from __future__ import annotations

__all__: list[str] = []
