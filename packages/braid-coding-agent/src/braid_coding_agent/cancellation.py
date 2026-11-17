"""取消在工具侧的出口：一个异常加一个检查函数。

放在独立模块里，是为了让**不依赖文件系统工具**的模块（例如网络工具）也能用同一
个取消语义，而不必导入 ``tools`` 包——那个包会反过来导入它们，形成循环。

``OperationAborted`` 是工具取消的唯一出口。工具自己吞掉取消会让循环以为「做完了」，
于是带着一份不完整的结果继续下一回合。
"""

from __future__ import annotations

from braid_ai.cancel import CancelToken


class OperationAborted(RuntimeError):
    """操作因取消而终止。"""


def ensure_not_cancelled(signal: CancelToken | None) -> None:
    """在 I/O 前后检查取消标志。工具不必在每个 ``await`` 上都检查，但每个阶段之间必须。"""
    if signal is not None and signal.cancelled:
        raise OperationAborted("Operation aborted")


__all__ = ["OperationAborted", "ensure_not_cancelled"]
