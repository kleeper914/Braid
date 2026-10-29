"""渲染层：会话事件 → 终端输出（S16）。

当前只有一个模块：:mod:`.stream`（流式文本、思考折叠、工具状态行）。之所以单独
成包而不是塞进 ``modes/``，是因为它不含任何 I/O 决策之外的语义——不读时钟、
不持有会话、不发请求，可以被单元测试直接喂事件序列。将来的 TUI（S20）要复用的
也正是这一层对"什么该显示"的判断，而不是 ``modes.repl`` 的输入循环。
"""

from __future__ import annotations

from .stream import RenderStyle, StreamRenderer, display_width, summarize_args, wrap_text

__all__ = ["RenderStyle", "StreamRenderer", "display_width", "summarize_args", "wrap_text"]
