"""``/monitor`` 的文本报告：任务表、策略表、宽度约束与未知子命令。"""

from __future__ import annotations

import pytest

from braid_coding_agent.render.stream import display_width
from braid_coding_agent.startup.monitor import StartupMonitor
from braid_coding_agent.startup.report import format_monitor_report, format_tasks
from braid_coding_agent.startup.scheduler import (
    BackgroundScheduler,
    ScheduledTask,
    TaskPriority,
)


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


@pytest.mark.parametrize("width", [40, 60, 80, 120])
async def test_report_fits_requested_width(width: int) -> None:
    monitor = StartupMonitor()
    monitor.begin(phase="background")
    monitor.mark("process_start")
    monitor.mark("args_parsed")
    monitor.mark(
        "config_loaded",
        detail="3 层配置：全局、项目、显式；来源包含工作目录环境变量覆盖",
    )
    monitor.mark("security_ready")
    monitor.mark("skills_metadata_ready", detail="12 个技能")
    monitor.mark("session_created")
    monitor.mark("tui_first_render")
    monitor.mark("background_started")
    monitor.mark("background_ready")
    monitor.metric("ttfp_ms", 215.8)
    monitor.metric("ttfu_ms", 842.0)
    monitor.metric("ttfm_ms", 3842.1)
    monitor.metric("import_ms", 145.2)
    monitor.metric("config_load_ms", 0.9)
    monitor.metric("mcp_cache_hit_rate", 1.0)
    monitor.metric("skill_cache_hit_rate", 0.0)
    monitor.metric("cache_hit_rate", 0.33)
    monitor.metric("first_render_memory_mb", 64.7)
    monitor.metric("background_cpu_ms", 227.4)
    monitor.metric("background_cpu_percent", 2.34)
    monitor.metric("mcp_startup_ms", 3626.1)
    monitor.increment("mcp_servers_total")
    monitor.increment("mcp_servers_cached")
    monitor.increment("skill_cache_miss", 2)
    scheduler = BackgroundScheduler(monitor=monitor)
    await scheduler.start()
    try:
        scheduler.submit(
            "mcp.very-long-server-name-with-details",
            lambda: None,
            priority=TaskPriority.EAGER,
        )
        scheduler.submit(
            "subagents.metadata",
            lambda: None,
            priority=TaskPriority.EAGER,
        )
        await scheduler.wait_idle()
        text = format_monitor_report(monitor, scheduler, width=width)
    finally:
        await scheduler.shutdown()

    for line in text.splitlines():
        assert display_width(line) <= width, (width, line)


def test_narrow_report_moves_long_details_to_a_continuation_line() -> None:
    monitor = StartupMonitor()
    monitor.begin()
    monitor.mark("config_loaded", detail="3 层配置：全局、项目、显式；来源包含工作目录环境变量覆盖")

    text = format_monitor_report(monitor, None, width=40)
    lines = text.splitlines()

    assert any(line.strip().startswith("config_loaded") for line in lines)
    assert any("3 层配置" in line for line in lines)
    assert all(display_width(line) <= 40 for line in lines)


def test_task_report_keeps_long_name_error_and_retry_at_narrow_width() -> None:
    tasks = (
        ScheduledTask(
            name="mcp.very-long-server-name-with-details",
            priority=TaskPriority.EAGER,
            policy="eager",
            state="failed",
            attempts=2,
            duration_ms=3500.0,
            cpu_ms=180.5,
            error="连接超时：远端在握手阶段没有返回任何内容",
        ),
    )

    text = format_tasks(tasks, width=40)
    lines = text.splitlines()

    assert any("mcp.very-long-server-name-with-details" in line for line in lines)
    assert "尝试 2 次" in text
    assert "连接超时" in text
    assert all(not line.lstrip().startswith("：") for line in lines)
    assert all(display_width(line) <= 40 for line in lines)


def test_specs_report_is_readable_at_narrow_width() -> None:
    text = format_monitor_report(None, None, "specs", width=40)
    lines = text.splitlines()

    assert "初始化策略" in text
    assert "plugin.runtime" in text
    assert "接口预留" in text
    assert all(display_width(line) <= 40 for line in lines)
