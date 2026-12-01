"""``/monitor`` 的文本报告：任务表、策略表与未知子命令。"""

from __future__ import annotations

from braid_coding_agent.startup.monitor import StartupMonitor
from braid_coding_agent.startup.report import format_monitor_report, format_tasks
from braid_coding_agent.startup.scheduler import ScheduledTask, TaskPriority


def test_tasks_report_lists_state_duration_and_error() -> None:
    tasks = (
        ScheduledTask(
            name="mcp.github",
            priority=TaskPriority.EAGER,
            policy="eager",
            state="succeeded",
            duration_ms=12.5,
        ),
        ScheduledTask(
            name="mcp.db",
            priority=TaskPriority.EAGER,
            policy="eager",
            state="failed",
            attempts=2,
            duration_ms=3500.0,
            error="连接超时",
        ),
    )

    text = format_tasks(tasks)

    assert "mcp.github" in text
    assert "完成" in text
    assert "mcp.db" in text
    assert "尝试 2 次" in text
    assert "连接超时" in text


def test_specs_report_marks_unimplemented_interfaces() -> None:
    text = format_monitor_report(None, None, "specs")

    assert "code_index" in text
    assert "接口预留" in text
    assert "plugin.runtime" in text


def test_unknown_subcommand_keeps_the_full_report() -> None:
    monitor = StartupMonitor()
    monitor.begin()
    monitor.mark("args_parsed")

    text = format_monitor_report(monitor, None, "bogus")

    assert "args_parsed" in text
    assert "未知子命令" in text
