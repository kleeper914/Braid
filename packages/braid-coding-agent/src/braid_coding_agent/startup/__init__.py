"""启动生命周期：阶段策略、检查点监控、后台调度与缓存。

这一层只依赖标准库，导入它不应拉起模型、工具、终端渲染或网络客户端。CLI 在
参数解析之后才导入真正的装配链路；启动监控与调度器必须先于装配可用，才能在
``/monitor`` 里如实记录每一段耗时。

导出名按需导入：``--version`` 与 ``--help`` 不需要调度器，聚合导入会把
``asyncio`` 与缓存模块一起拉起来。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.startup.monitor import (
        Checkpoint,
        StartupMonitor,
        StartupSnapshot,
        default_monitor,
    )
    from braid_coding_agent.startup.phases import (
        INIT_SPECS,
        InitPolicy,
        InitSpec,
        StartupPhase,
    )
    from braid_coding_agent.startup.scheduler import (
        BackgroundScheduler,
        ScheduledTask,
        SchedulerFullError,
        TaskPriority,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "Checkpoint": "braid_coding_agent.startup.monitor",
    "StartupMonitor": "braid_coding_agent.startup.monitor",
    "StartupSnapshot": "braid_coding_agent.startup.monitor",
    "default_monitor": "braid_coding_agent.startup.monitor",
    "INIT_SPECS": "braid_coding_agent.startup.phases",
    "InitPolicy": "braid_coding_agent.startup.phases",
    "InitSpec": "braid_coding_agent.startup.phases",
    "StartupPhase": "braid_coding_agent.startup.phases",
    "BackgroundScheduler": "braid_coding_agent.startup.scheduler",
    "ScheduledTask": "braid_coding_agent.startup.scheduler",
    "SchedulerFullError": "braid_coding_agent.startup.scheduler",
    "TaskPriority": "braid_coding_agent.startup.scheduler",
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
    "INIT_SPECS",
    "BackgroundScheduler",
    "Checkpoint",
    "InitPolicy",
    "InitSpec",
    "ScheduledTask",
    "SchedulerFullError",
    "StartupMonitor",
    "StartupPhase",
    "StartupSnapshot",
    "TaskPriority",
    "default_monitor",
]
