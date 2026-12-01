"""``/monitor`` 的文本报告：检查点、派生指标、后台任务与初始化策略表。

报告按终端列宽排版。所有行先按显示宽度裁剪或折行，再交给界面输出；TUI 走
保留换行的纯文本通道，行式 REPL 直接逐行写出。中文、emoji 与全角字符都按
终端列数计算，不能用字符串长度代替。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final, Literal

from wcwidth import wcwidth

from braid_coding_agent.render.stream import display_width
from braid_coding_agent.startup.monitor import Checkpoint, StartupMonitor, StartupSnapshot
from braid_coding_agent.startup.phases import INIT_SPECS
from braid_coding_agent.startup.scheduler import BackgroundScheduler, ScheduledTask

__all__ = ["format_monitor_report", "format_tasks"]

_MIN_WIDTH: Final[int] = 16
_NO_LINE_START: Final[frozenset[str]] = frozenset("，。、；：！？）】》」』…,.;:!?)]}")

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


@dataclass(slots=True, frozen=True)
class _MetricSpec:
    key: str
    label: str
    kind: Literal["ms", "mb", "percent", "rate", "count"]


_METRIC_SPECS: Final[tuple[_MetricSpec, ...]] = (
    _MetricSpec("ttfp_ms", "TTFP 首次可交互", "ms"),
    _MetricSpec("ttfu_ms", "TTFU 首次处理任务", "ms"),
    _MetricSpec("ttfm_ms", "TTFM 完整功能就绪", "ms"),
    _MetricSpec("import_ms", "模块导入", "ms"),
    _MetricSpec("config_load_ms", "配置读取", "ms"),
    _MetricSpec("mcp_startup_ms", "最慢 MCP 服务器", "ms"),
    _MetricSpec("mcp_cache_hit_rate", "MCP 目录缓存命中", "rate"),
    _MetricSpec("skill_cache_hit_rate", "技能元信息缓存命中", "rate"),
    _MetricSpec("cache_hit_rate", "总体缓存命中", "rate"),
    _MetricSpec("first_render_memory_mb", "首次渲染内存", "mb"),
    _MetricSpec("background_cpu_ms", "后台 CPU 时间", "ms"),
    _MetricSpec("background_cpu_percent", "后台 CPU 占用", "percent"),
)

_METRIC_BY_KEY: Final[dict[str, _MetricSpec]] = {spec.key: spec for spec in _METRIC_SPECS}

_COUNTER_LABELS = {
    "tasks_submitted": "后台任务提交",
    "tasks_succeeded": "后台任务成功",
    "tasks_failed": "后台任务失败",
    "tasks_timed_out": "后台任务超时",
    "tasks_cancelled": "后台任务取消",
    "task_cpu_over_budget": "超出 CPU 预算的任务",
    "mcp_servers_total": "MCP 服务器总数",
    "mcp_servers_cached": "MCP 服务器缓存命中",
    "skill_cache_hit": "技能缓存命中",
    "skill_cache_miss": "技能缓存未命中",
}


def format_tasks(
    tasks: tuple[ScheduledTask, ...],
    *,
    width: int = 80,
    metrics: Mapping[str, float] | None = None,
) -> str:
    """后台任务表。没有任务时说明当前进程没有提交后台初始化。

    :param width: 目标终端列数，所有输出行不会超过这个宽度。
    :param metrics: 可选的启动指标；``task.<名称>.duration_ms`` 与
        ``task.<名称>.cpu_ms`` 会合并进对应任务行。
    """
    return "\n".join(_format_tasks(tasks, _normalize_width(width), _task_metrics(metrics)))


def format_monitor_report(
    monitor: StartupMonitor | None,
    scheduler: BackgroundScheduler | None,
    args: str = "",
    *,
    width: int = 80,
) -> str:
    """按子命令返回报告。

    :param args: 空字符串输出全部；``tasks`` 只看后台任务；``specs`` 看初始化策略表。
    :param width: 目标终端列数，TUI 传当前窗口宽度，行式 REPL 传渲染器宽度。
    """
    columns = _normalize_width(width)
    verb = args.strip().lower()
    if verb == "specs":
        return "\n".join(_format_specs(columns))

    tasks = scheduler.snapshot() if scheduler is not None else ()
    metrics: Mapping[str, float] = monitor.snapshot().metrics if monitor is not None else {}
    if verb == "tasks":
        return "\n".join(_format_tasks(tasks, columns, _task_metrics(metrics)))

    sections: list[list[str]] = []
    if monitor is None:
        sections.append(["启动监控", "  启动监控未启用"])
        task_metrics: dict[str, dict[str, float]] = {}
    else:
        snapshot = monitor.snapshot()
        sections.append(_format_header(snapshot, columns))
        sections.append(_format_checkpoints(snapshot.checkpoints, columns))
        known, task_metrics, unknown = _split_metrics(snapshot.metrics)
        sections.append(_format_metrics(known, unknown, columns))
        sections.append(_format_counters(snapshot.counters, columns))

    sections.append(_format_tasks(tasks, columns, task_metrics))
    if verb not in ("", "all"):
        notice = f"未知子命令 {verb!r}。可用 /monitor、/monitor tasks、/monitor specs。"
        sections.append(_wrap_lines(notice, columns))
    return "\n\n".join("\n".join(section) for section in sections)


def _normalize_width(width: int) -> int:
    return max(_MIN_WIDTH, width)


def _clip(text: str, width: int) -> str:
    """按显示宽度截断，超出部分用省略号表示。"""
    if width <= 0:
        return ""
    if display_width(text) <= width:
        return text
    if width == 1:
        return "…"
    kept: list[str] = []
    used = 0
    for char in text:
        char_width = max(wcwidth(char), 1)
        if used + char_width > width - 1:
            break
        kept.append(char)
        used += char_width
    return "".join(kept) + "…"


def _pad(text: str, width: int) -> str:
    shown = _clip(text, width)
    return shown + " " * max(0, width - display_width(shown))


def _right(text: str, width: int) -> str:
    shown = _clip(text, width)
    return " " * max(0, width - display_width(shown)) + shown


def _aligned_rows(
    rows: list[tuple[str, str]],
    width: int,
    *,
    indent: int = 2,
) -> list[str]:
    """把若干“名称 / 数值”行排成紧凑的两列。

    数值列按最长数值靠右排列，名称列只占用实际需要的宽度；终端再宽，信息也不会
    被拉到两端。
    """
    if not rows:
        return []
    available = max(1, width - indent)
    value_width = max(display_width(value) for _, value in rows)
    label_width = min(
        max(display_width(label) for label, _ in rows),
        max(1, available - value_width - 2),
    )
    return [
        " " * indent + _pad(label, label_width) + "  " + _right(value, value_width)
        for label, value in rows
    ]


def _append_wrapped(lines: list[str], text: str, width: int, indent: int) -> None:
    for line in _wrap_display(text, max(1, width - indent)):
        lines.append(" " * indent + line)


def _wrap_display(text: str, width: int) -> list[str]:
    """按显示宽度硬折行，保留原有空格。

    报告里的说明经常是“3 层配置：……”这类中文与数字混排文本，按空格断词会把
    单个数字单独留在一行。这里逐字符累计列宽，视觉上更稳定。
    """
    lines: list[str] = []
    for raw in text.split("\n"):
        current: list[str] = []
        used = 0
        for char in raw:
            char_width = max(wcwidth(char), 1)
            if current and used + char_width > width:
                if char in _NO_LINE_START and len(current) > 1:
                    tail = current.pop()
                    used -= max(wcwidth(tail), 1)
                    lines.append("".join(current).rstrip())
                    current = [tail]
                    used = max(wcwidth(tail), 1)
                else:
                    lines.append("".join(current).rstrip())
                    current = []
                    used = 0
            if current and used + char_width > width:
                lines.append("".join(current).rstrip())
                current = []
                used = 0
            current.append(char)
            used += char_width
        lines.append("".join(current).rstrip())
    return lines


def _wrap_lines(text: str, width: int) -> list[str]:
    lines: list[str] = []
    _append_wrapped(lines, text, width, 0)
    return lines


def _format_ms(value: float) -> str:
    return f"{value:,.1f} ms"


def _format_header(snapshot: StartupSnapshot, width: int) -> list[str]:
    rows = [("阶段", snapshot.phase)]
    elapsed = max((item.elapsed_ms for item in snapshot.checkpoints), default=None)
    if elapsed is not None:
        rows.append(("已用", _format_ms(elapsed)))
    return ["启动监控", *_aligned_rows(rows, width)]


def _format_checkpoints(checkpoints: tuple[Checkpoint, ...], width: int) -> list[str]:
    lines = ["检查点"]
    if not checkpoints:
        lines.append("  没有检查点")
        return lines

    times = [_format_ms(item.elapsed_ms) for item in checkpoints]
    time_width = max(display_width("耗时"), *(display_width(item) for item in times))
    name_width = min(
        max(display_width(item.name) for item in checkpoints),
        max(1, width - 2 - time_width - 3),
    )
    lines.append("  " + _pad("名称", name_width) + "  " + _right("耗时", time_width))
    for item, duration in zip(checkpoints, times, strict=True):
        row = "  " + _pad(item.name, name_width) + "  " + _right(duration, time_width)
        if not item.detail:
            lines.append(row)
            continue
        detail_width = width - display_width(row) - 2
        if detail_width > 0 and display_width(item.detail) <= detail_width:
            lines.append(row + "  " + item.detail)
            continue
        lines.append(row)
        _append_wrapped(lines, item.detail, width, 4)
    return lines


def _format_metric_value(spec: _MetricSpec, value: float) -> str:
    match spec.kind:
        case "ms":
            return _format_ms(value)
        case "mb":
            return f"{value:,.1f} MB"
        case "percent":
            return f"{value:.2f}%"
        case "rate":
            return f"{value * 100.0:.1f}%"
        case "count":
            return f"{int(value):,}"


def _split_metrics(
    metrics: Mapping[str, float],
) -> tuple[
    list[tuple[_MetricSpec, float]],
    dict[str, dict[str, float]],
    list[tuple[str, float]],
]:
    known: list[tuple[_MetricSpec, float]] = []
    unknown: list[tuple[str, float]] = []
    task_values: dict[str, dict[str, float]] = {}
    for key, value in metrics.items():
        spec = _METRIC_BY_KEY.get(key)
        if spec is not None:
            known.append((spec, value))
            continue
        task = _parse_task_metric(key)
        if task is not None:
            name, field = task
            task_values.setdefault(name, {})[field] = value
            continue
        unknown.append((key, value))

    order = {spec.key: index for index, spec in enumerate(_METRIC_SPECS)}
    known.sort(key=lambda item: order[item[0].key])
    unknown.sort(key=lambda item: item[0])
    return known, task_values, unknown


def _parse_task_metric(key: str) -> tuple[str, str] | None:
    if not key.startswith("task."):
        return None
    name, _, field = key[5:].rpartition(".")
    if not name or field not in ("duration_ms", "cpu_ms"):
        return None
    return name, field


def _task_metrics(metrics: Mapping[str, float] | None) -> dict[str, dict[str, float]]:
    if metrics is None:
        return {}
    _, task_values, _ = _split_metrics(metrics)
    return task_values


def _format_metrics(
    known: list[tuple[_MetricSpec, float]],
    unknown: list[tuple[str, float]],
    width: int,
) -> list[str]:
    lines = ["性能指标"]
    if not known and not unknown:
        lines.append("  没有指标")
        return lines
    rows = [(spec.label, _format_metric_value(spec, value)) for spec, value in known]
    rows.extend((key, f"{value:,.2f}") for key, value in unknown)
    lines.extend(_aligned_rows(rows, width))
    return lines


def _format_counters(counters: Mapping[str, int], width: int) -> list[str]:
    lines = ["计数"]
    if not counters:
        lines.append("  没有计数")
        return lines

    rows: list[tuple[str, str]] = []
    handled: set[str] = set()
    total = counters.get("mcp_servers_total")
    cached = counters.get("mcp_servers_cached")
    if total is not None or cached is not None:
        rows.append(("MCP 服务器", f"缓存 {cached or 0} / 共 {total or 0}"))
        handled.update(("mcp_servers_total", "mcp_servers_cached"))

    hit = counters.get("skill_cache_hit")
    miss = counters.get("skill_cache_miss")
    if hit is not None or miss is not None:
        rows.append(("技能缓存", f"命中 {hit or 0} · 未命中 {miss or 0}"))
        handled.update(("skill_cache_hit", "skill_cache_miss"))

    task_parts: list[str] = []
    if "tasks_submitted" in counters:
        task_parts.append(f"提交 {counters['tasks_submitted']}")
        handled.add("tasks_submitted")
    for key, label in (
        ("tasks_succeeded", "成功"),
        ("tasks_failed", "失败"),
        ("tasks_timed_out", "超时"),
        ("tasks_cancelled", "取消"),
    ):
        value = counters.get(key)
        if value:
            task_parts.append(f"{label} {value}")
        if value is not None:
            handled.add(key)
    if task_parts:
        rows.append(("后台任务", " · ".join(task_parts)))

    for key, value in sorted(counters.items()):
        if key in handled:
            continue
        rows.append((_COUNTER_LABELS.get(key, key), str(value)))
    lines.extend(_aligned_rows(rows, width))
    return lines


@dataclass(slots=True, frozen=True)
class _TaskRow:
    name: str
    state: str
    duration_ms: float
    cpu_ms: float | None = None
    attempts: int = 0
    error: str | None = None


def _format_tasks(
    tasks: tuple[ScheduledTask, ...],
    width: int,
    metrics: dict[str, dict[str, float]],
) -> list[str]:
    rows = _task_rows(tasks, metrics)
    lines = ["后台任务"]
    if not rows:
        lines.append("  没有提交任务")
        return lines
    if width < 56:
        for row in rows:
            name_lines = _wrap_display(row.name, max(1, width - 2))
            lines.append("  " + name_lines[0])
            for line in name_lines[1:]:
                lines.append("    " + line)
            label = _STATE_LABELS.get(row.state, row.state)
            parts = [label, _task_duration(row)]
            detail = _task_detail(row)
            if detail:
                parts.append(detail)
            _append_wrapped(lines, " · ".join(parts), width, 4)
        return lines

    state_width = max(
        display_width("状态"),
        *(display_width(_STATE_LABELS.get(row.state, row.state)) for row in rows),
    )
    duration_width = max(
        display_width("耗时"),
        *(display_width(_task_duration(row)) for row in rows),
    )
    max_name = max(display_width(row.name) for row in rows)
    name_width = min(max_name, max(1, width - 2 - state_width - duration_width - 4))
    lines.append(
        "  "
        + _pad("名称", name_width)
        + "  "
        + _pad("状态", state_width)
        + "  "
        + _right("耗时", duration_width)
    )
    for row in rows:
        label = _STATE_LABELS.get(row.state, row.state)
        record = (
            "  "
            + _pad(row.name, name_width)
            + "  "
            + _pad(label, state_width)
            + "  "
            + _right(_task_duration(row), duration_width)
        )
        detail = _task_detail(row)
        if not detail:
            lines.append(record)
            continue
        detail_width = width - display_width(record) - 2
        if detail_width > 0 and display_width(detail) <= detail_width:
            lines.append(record + "  " + detail)
            continue
        lines.append(record)
        _append_wrapped(lines, detail, width, 4)
    return lines


def _task_rows(
    tasks: tuple[ScheduledTask, ...],
    metrics: dict[str, dict[str, float]],
) -> list[_TaskRow]:
    rows: list[_TaskRow] = []
    seen: set[str] = set()
    for task in tasks:
        values = metrics.get(task.name, {})
        duration = values.get("duration_ms", task.duration_ms)
        cpu = values.get("cpu_ms", task.cpu_ms)
        rows.append(
            _TaskRow(
                name=task.name,
                state=task.state,
                duration_ms=duration,
                cpu_ms=cpu,
                attempts=task.attempts,
                error=task.error,
            )
        )
        seen.add(task.name)
    for name, values in metrics.items():
        if name in seen:
            continue
        rows.append(
            _TaskRow(
                name=name,
                state="unknown",
                duration_ms=values.get("duration_ms", 0.0),
                cpu_ms=values.get("cpu_ms"),
            )
        )
    return rows


def _task_duration(row: _TaskRow) -> str:
    if row.state in ("pending", "running") and row.duration_ms <= 0:
        return "—"
    return _format_ms(row.duration_ms)


def _task_detail(row: _TaskRow) -> str:
    parts: list[str] = []
    if row.cpu_ms is not None:
        parts.append(f"CPU {_format_ms(row.cpu_ms)}")
    if row.attempts > 1:
        parts.append(f"尝试 {row.attempts} 次")
    if row.error:
        parts.append(row.error.replace("\n", " "))
    return " · ".join(parts)


def _format_specs(width: int) -> list[str]:
    lines = ["初始化策略"]
    if width >= 72:
        name_width = min(
            max(display_width(spec.name) for spec in INIT_SPECS),
            max(1, width - 40),
        )
        for spec in INIT_SPECS:
            policy = _POLICY_LABELS.get(spec.policy, spec.policy)
            state = "已实现" if spec.implemented else "接口预留"
            prefix = (
                "  "
                + _pad(spec.name, name_width)
                + "  "
                + _pad(spec.phase, 10)
                + " "
                + _pad(policy, 4)
                + " "
                + _pad(state, 8)
                + "  "
            )
            description_width = width - display_width(prefix)
            if description_width >= display_width(spec.description):
                lines.append(prefix + spec.description)
                continue
            lines.append(prefix.rstrip())
            _append_wrapped(lines, spec.description, width, 6)
        return lines

    for spec in INIT_SPECS:
        policy = _POLICY_LABELS.get(spec.policy, spec.policy)
        state = "已实现" if spec.implemented else "接口预留"
        lines.append("  " + _clip(spec.name, width - 2))
        _append_wrapped(lines, f"阶段 {spec.phase}", width, 4)
        _append_wrapped(lines, f"策略 {policy} · {state}", width, 4)
        _append_wrapped(lines, spec.description, width, 4)
    return lines
