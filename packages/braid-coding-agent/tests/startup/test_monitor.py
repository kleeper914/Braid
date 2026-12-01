"""启动监控：检查点顺序、派生指标与文本报告。"""

from __future__ import annotations

import json

import pytest

from braid_coding_agent.startup.monitor import StartupMonitor


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_checkpoints_record_elapsed_from_run_start() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    clock.advance(0.012)
    monitor.mark("args_parsed")
    clock.advance(0.100)
    monitor.mark("config_loaded", detail="2 层配置")

    snapshot = monitor.snapshot()

    assert [item.name for item in snapshot.checkpoints] == [
        "process_start",
        "args_parsed",
        "config_loaded",
    ]
    assert snapshot.checkpoints[1].elapsed_ms == pytest.approx(12.0)
    assert snapshot.checkpoints[2].elapsed_ms == pytest.approx(112.0)
    assert snapshot.checkpoints[2].detail == "2 层配置"


def test_duplicate_marks_keep_first_startup_checkpoint() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    clock.advance(0.010)
    monitor.mark("session_created")
    clock.advance(0.090)
    monitor.mark("session_created")

    snapshot = monitor.snapshot()

    assert [item.elapsed_ms for item in snapshot.checkpoints if item.name == "session_created"] == [
        pytest.approx(10.0)
    ]


def test_derived_metrics_use_first_render_first_turn_and_background_ready() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    for name, offset in (
        ("security_ready", 0.040),
        ("session_created", 0.050),
        ("tui_first_render", 0.160),
        ("first_turn_start", 0.400),
        ("background_ready", 0.900),
    ):
        clock.now = 100.0 + offset
        monitor.mark(name)

    snapshot = monitor.snapshot()

    assert snapshot.metrics["ttfp_ms"] == pytest.approx(160.0)
    assert snapshot.metrics["ttfu_ms"] == pytest.approx(400.0)
    assert snapshot.metrics["ttfm_ms"] == pytest.approx(900.0)


def test_metrics_and_counters_are_independent_from_checkpoints() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    monitor.metric("cache_hit_rate", 0.75)
    monitor.increment("cache_hit")
    monitor.increment("cache_hit")
    monitor.increment("cache_miss")

    snapshot = monitor.snapshot()

    assert snapshot.metrics["cache_hit_rate"] == 0.75
    assert snapshot.counters == {"cache_hit": 2, "cache_miss": 1}


def test_json_wire_is_serializable() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    monitor.mark("args_parsed")
    monitor.metric("import_ms", 12.5)

    payload = monitor.snapshot().wire()
    encoded = json.dumps(payload, ensure_ascii=False)

    assert '"args_parsed"' in encoded
    assert payload["metrics"]["import_ms"] == 12.5


def test_text_report_lists_checkpoints_and_metrics() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    clock.advance(0.160)
    monitor.mark("tui_first_render")
    monitor.metric("import_ms", 118.0)

    report = monitor.format_report()

    assert "tui_first_render" in report
    assert "160" in report
    assert "import_ms" in report


def test_first_render_records_peak_memory() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    clock.advance(0.160)
    monitor.mark("tui_first_render")

    snapshot = monitor.snapshot()

    assert snapshot.metrics["first_render_memory_mb"] > 0


def test_background_cpu_percent_uses_time_since_background_started() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    clock.now = 100.1
    monitor.mark("background_started")
    monitor.metric("background_cpu_ms", 50.0)
    clock.now = 100.3

    snapshot = monitor.snapshot()

    assert snapshot.metrics["background_cpu_percent"] == pytest.approx(25.0)


def test_mcp_startup_is_the_slowest_server() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    monitor.metric("task.mcp.github.duration_ms", 12.5)
    monitor.metric("task.mcp.database.duration_ms", 120.0)

    snapshot = monitor.snapshot()

    assert snapshot.metrics["mcp_startup_ms"] == pytest.approx(120.0)


def test_cache_hit_rate_combines_mcp_and_skill_counters() -> None:
    clock = FakeClock()
    monitor = StartupMonitor(clock=clock, process_start=100.0)
    monitor.begin()
    monitor.increment("mcp_servers_total", 2)
    monitor.increment("mcp_servers_cached", 1)
    monitor.increment("skill_cache_hit", 3)
    monitor.increment("skill_cache_miss", 1)

    snapshot = monitor.snapshot()

    assert snapshot.metrics["cache_hit_rate"] == pytest.approx(4 / 6)
