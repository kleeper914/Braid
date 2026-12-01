"""modes：进程级运行模式。

REPL 的两个模块**不**在这里再导出：``braid_coding_agent.modes.repl`` 依赖
``prompt_toolkit``，而 ``PrintModeOptions`` 这类轻量入口（例如别处的库调用）
不该为了 import 一个数据类就把终端库拖进来。需要 REPL 的调用方显式
``from braid_coding_agent.modes.repl import Repl``。

RPC 没有这层顾虑：它只用标准库与 ``braid_ai``/本包的会话类型，所以 ``RpcServer``
在这里导出，方便把服务嵌进别人的进程。
"""

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.modes.json_mode import (
        compaction_result_to_wire,
        model_to_wire,
        session_event_to_wire,
        session_header_to_wire,
        transcript_message_to_wire,
    )
    from braid_coding_agent.modes.print_mode import PrintModeOptions, run_print_mode
    from braid_coding_agent.modes.rpc import NewSessionFn, RpcServer, Stdout, iter_json_lines

_LAZY_EXPORTS: dict[str, str] = {
    "compaction_result_to_wire": "braid_coding_agent.modes.json_mode",
    "model_to_wire": "braid_coding_agent.modes.json_mode",
    "session_event_to_wire": "braid_coding_agent.modes.json_mode",
    "session_header_to_wire": "braid_coding_agent.modes.json_mode",
    "transcript_message_to_wire": "braid_coding_agent.modes.json_mode",
    "PrintModeOptions": "braid_coding_agent.modes.print_mode",
    "run_print_mode": "braid_coding_agent.modes.print_mode",
    "NewSessionFn": "braid_coding_agent.modes.rpc",
    "RpcServer": "braid_coding_agent.modes.rpc",
    "Stdout": "braid_coding_agent.modes.rpc",
    "iter_json_lines": "braid_coding_agent.modes.rpc",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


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
