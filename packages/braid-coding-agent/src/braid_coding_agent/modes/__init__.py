"""modes：进程级运行模式。

REPL 的两个模块**不**在这里再导出：``braid_coding_agent.modes.repl`` 依赖
``prompt_toolkit``，而 ``PrintModeOptions`` 这类轻量入口（例如别处的库调用）
不该为了 import 一个数据类就把终端库拖进来。需要 REPL 的调用方显式
``from braid_coding_agent.modes.repl import Repl``。

RPC 没有这层顾虑：它只用标准库与 ``braid_ai``/本包的会话类型，所以 ``RpcServer``
在这里导出，方便把服务嵌进别人的进程。
"""

from braid_coding_agent.modes.json_mode import (
    compaction_result_to_wire,
    model_to_wire,
    session_event_to_wire,
    session_header_to_wire,
    transcript_message_to_wire,
)
from braid_coding_agent.modes.print_mode import PrintModeOptions, run_print_mode
from braid_coding_agent.modes.rpc import NewSessionFn, RpcServer, Stdout, iter_json_lines

__all__ = [
    "NewSessionFn",
    "PrintModeOptions",
    "RpcServer",
    "Stdout",
    "compaction_result_to_wire",
    "iter_json_lines",
    "model_to_wire",
    "run_print_mode",
    "session_event_to_wire",
    "session_header_to_wire",
    "transcript_message_to_wire",
]
