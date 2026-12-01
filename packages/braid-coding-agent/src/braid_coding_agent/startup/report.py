"""``/monitor`` 的文本报告：检查点、派生指标、后台任务与初始化策略表。"""

from __future__ import annotations

from braid_coding_agent.startup.monitor import StartupMonitor
from braid_coding_agent.startup.phases import INIT_SPECS
from braid_coding_agent.startup.scheduler import BackgroundScheduler, ScheduledTask

__all__ = ["format_monitor_report", "format_tasks"]

_STATE_LABELS = {
    "pending": "排队",
    "running": "运行",
    "succeeded": "完成",
    "failed": "失败",
    "cancelled": "取消",
    "timed_out": "超时",
}

_POLICY_LABELS = {
    "required": "必需",
    "eager": "预热",
    "lazy": "按需",
    "manual": "手动",
}


def format_tasks(tasks: tuple[ScheduledTask, ...]) -> str:
    """后台任务表。没有任务时说明当前进程没有提交后台初始化。"""
    if not tasks:
        return "后台任务：没有提交任务"
    lines = ["后台任务："]
    width = max(len(task.name) for task in tasks)
    for task in tasks:
        label = _STATE_LABELS.get(task.state, task.state)
        detail = f"  {task.duration_ms:.1f} ms"
        if task.attempts > 1:
            detail += f"  尝试 {task.attempts} 次"
        if task.error:
            detail += f"  {task.error}"
        lines.append(f"  {task.name:<{width}}  {label}{detail}")
    return "\n".join(lines)


def format_monitor_report(
    monitor: StartupMonitor | None,
    scheduler: BackgroundScheduler | None,
    args: str = "",
) -> str:
    """按子命令返回报告。

    :param args: 空字符串输出全部；``tasks`` 只看后台任务；``specs`` 看初始化策略表。
    """
    verb = args.strip().lower()
    if verb == "specs":
        return _format_specs()
    if verb == "tasks":
        return format_tasks(scheduler.snapshot() if scheduler is not None else ())
    parts: list[str] = []
    if monitor is None:
        parts.append("启动监控未启用")
    else:
        parts.append(monitor.format_report())
    parts.append(format_tasks(scheduler.snapshot() if scheduler is not None else ()))
    if verb not in ("", "all"):
        parts.append(f"未知子命令 {verb!r}：可用 /monitor、/monitor tasks、/monitor specs")
    return "\n\n".join(parts)


def _format_specs() -> str:
    lines = ["初始化策略：", ""]
    width = max(len(spec.name) for spec in INIT_SPECS)
    for spec in INIT_SPECS:
        policy = _POLICY_LABELS.get(spec.policy, spec.policy)
        state = "已实现" if spec.implemented else "接口预留"
        lines.append(
            f"  {spec.name:<{width}}  {spec.phase:<12} {policy:<4} {state}  {spec.description}"
        )
    return "\n".join(lines)
