"""modes：进程级运行模式（S13 起）。

上游 ``coding-agent/src/modes/`` 下有 interactive / rpc / print-mode / json-event
四块；Python 侧按切片渐进：S13 交付 print 与 JSON 事件序列化，S16 补上交互式
REPL（``repl`` + ``repl_commands``），RPC（S17）后置。

REPL 的两个模块**不**在这里再导出：``pi_coding_agent.modes.repl`` 依赖
``prompt_toolkit``，而 ``PrintModeOptions`` 这类轻量入口（例如别处的库调用）
不该为了 import 一个数据类就把终端库拖进来。需要 REPL 的调用方显式
``from pi_coding_agent.modes.repl import Repl``。
"""

from pi_coding_agent.modes.json_mode import session_event_to_wire, session_header_to_wire
from pi_coding_agent.modes.print_mode import PrintModeOptions, run_print_mode

__all__ = [
    "PrintModeOptions",
    "run_print_mode",
    "session_event_to_wire",
    "session_header_to_wire",
]
