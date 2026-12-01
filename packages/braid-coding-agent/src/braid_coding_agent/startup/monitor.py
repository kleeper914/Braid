"""启动检查点与性能指标。

启动耗时靠猜没有意义。每个初始化节点在发生时写一条检查点，``/monitor`` 直接读
这一份记录；派生指标（TTFP、TTFU、TTFM）只在快照生成时计算，避免各调用方用
不同口径各算一遍。

进程起点取本模块第一次导入的时刻。它比解释器真正的进程创建时刻晚几毫秒，换来
的是不需要平台相关的 ``psutil``；测量口径在文档里写明。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from braid_ai.types import JsonValue

__all__ = [
    "PROCESS_START",
    "Checkpoint",
    "StartupMonitor",
    "StartupSnapshot",
    "default_monitor",
]


#: 进程内第一次导入本模块的时刻，作为全部检查点的基准。
PROCESS_START: Final[float] = time.perf_counter()

#: 首次可交互时间取这些检查点里最早出现的一个。
_FIRST_RENDER_NAMES: Final[tuple[str, ...]] = (
    "tui_first_render",
    "repl_ready",
    "print_ready",
)


def resident_memory_mb() -> float:
    """当前进程的峰值常驻内存。``ru_maxrss`` 在 macOS 上是字节，在 Linux 上是 KiB。"""
    import resource
    import sys

    peak = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    return peak / (1024.0 * 1024.0) if sys.platform == "darwin" else peak / 1024.0


@dataclass(slots=True, frozen=True)
class Checkpoint:
    """一个初始化节点：名字、相对进程起点的耗时与可选说明。"""

    name: str
    elapsed_ms: float
    detail: str | None = None

    def wire(self) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "name": self.name,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }
        if self.detail is not None:
            payload["detail"] = self.detail
        return payload


@dataclass(slots=True, frozen=True)
class StartupSnapshot:
    """一次读取的完整启动状态。不可变，交给界面或协议序列化。"""

    checkpoints: tuple[Checkpoint, ...]
    metrics: Mapping[str, float]
    counters: Mapping[str, int]
    phase: str

    def elapsed_ms(self, name: str) -> float | None:
        """按名字取一个检查点；没有记录时返回 ``None``。"""
        for item in self.checkpoints:
            if item.name == name:
                return item.elapsed_ms
        return None

    def wire(self) -> dict[str, JsonValue]:
        return {
            "phase": self.phase,
            "checkpoints": [item.wire() for item in self.checkpoints],
            "metrics": {name: round(value, 3) for name, value in self.metrics.items()},
            "counters": dict(self.counters),
        }


class StartupMonitor:
    """启动过程的唯一记录点。

    :param clock: 单调时钟，测试可以注入假时钟。
    :param process_start: 进程起点；缺省用本模块导入时刻。
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.perf_counter,
        process_start: float | None = None,
    ) -> None:
        self._clock = clock
        self._process_start = PROCESS_START if process_start is None else process_start
        self._checkpoints: list[Checkpoint] = []
        self._seen: set[str] = set()
        self._metrics: dict[str, float] = {}
        self._counters: dict[str, int] = {}
        self._phase = "bootstrap"

    def begin(self, *, phase: str = "bootstrap") -> None:
        """开始一次新的启动记录。进程起点保持不变，测试可反复调用。"""
        self._checkpoints = []
        self._seen = set()
        self._metrics = {}
        self._counters = {}
        self._phase = phase
        self.mark("process_start")

    def mark(self, name: str, *, detail: str | None = None) -> None:
        """记录一个检查点。同名检查点保留第一次出现的耗时。"""
        if name in self._seen:
            return
        self._seen.add(name)
        elapsed = max((self._clock() - self._process_start) * 1000.0, 0.0)
        self._checkpoints.append(Checkpoint(name=name, elapsed_ms=elapsed, detail=detail))
        if name in _FIRST_RENDER_NAMES:
            self._metrics.setdefault("first_render_memory_mb", resident_memory_mb())

    def metric(self, name: str, value: float) -> None:
        """覆盖写入一条数值指标。"""
        self._metrics[name] = float(value)

    def increment(self, name: str, amount: int = 1) -> None:
        """累加一条计数指标。"""
        self._counters[name] = self._counters.get(name, 0) + amount

    def metric_value(self, name: str, default: float = 0.0) -> float:
        """读取一条指标的当前值，没有记录时返回默认值。"""
        return self._metrics.get(name, default)

    def set_phase(self, phase: str) -> None:
        """记录当前阶段名，``/monitor`` 用它说明启动走到了哪一步。"""
        self._phase = phase

    @property
    def phase(self) -> str:
        return self._phase

    def snapshot(self) -> StartupSnapshot:
        """生成不可变快照，并补齐可派生的指标。"""
        metrics = dict(self._metrics)
        first_render = self._first_checkpoint(_FIRST_RENDER_NAMES)
        if first_render is not None:
            metrics.setdefault("ttfp_ms", first_render.elapsed_ms)
        first_turn = self._first_checkpoint(("first_turn_start",))
        if first_turn is not None:
            metrics.setdefault("ttfu_ms", first_turn.elapsed_ms)
        background_ready = self._first_checkpoint(("background_ready",))
        if background_ready is not None:
            metrics.setdefault("ttfm_ms", background_ready.elapsed_ms)
        background_started = self._first_checkpoint(("background_started",))
        cpu_ms = metrics.get("background_cpu_ms")
        if background_started is not None and cpu_ms is not None:
            wall_ms = max(
                (self._clock() - self._process_start) * 1000.0 - background_started.elapsed_ms,
                0.001,
            )
            metrics.setdefault("background_cpu_percent", cpu_ms / wall_ms * 100.0)
        mcp_durations = [
            value
            for name, value in metrics.items()
            if name.startswith("task.mcp.") and name.endswith(".duration_ms")
        ]
        if mcp_durations:
            metrics.setdefault("mcp_startup_ms", max(mcp_durations))
        cache_hits = self._counters.get("mcp_servers_cached", 0) + self._counters.get(
            "skill_cache_hit", 0
        )
        cache_total = (
            self._counters.get("mcp_servers_total", 0)
            + self._counters.get("skill_cache_hit", 0)
            + self._counters.get("skill_cache_miss", 0)
        )
        if cache_total:
            metrics.setdefault("cache_hit_rate", cache_hits / cache_total)
        return StartupSnapshot(
            checkpoints=tuple(self._checkpoints),
            metrics=metrics,
            counters=dict(self._counters),
            phase=self._phase,
        )

    def format_report(self) -> str:
        """``/monitor`` 的文本形式。检查点与指标各一段，不混在一起。"""
        snapshot = self.snapshot()
        lines = [f"启动阶段：{snapshot.phase}", "", "检查点："]
        width = max((len(item.name) for item in snapshot.checkpoints), default=12)
        for item in snapshot.checkpoints:
            detail = f"  {item.detail}" if item.detail else ""
            lines.append(f"  [BOOT] {item.name:<{width}}  {item.elapsed_ms:8.1f} ms{detail}")
        lines.extend(["", "指标："])
        labels = {
            "ttfp_ms": "首次可交互",
            "ttfu_ms": "首次可处理任务",
            "ttfm_ms": "完整功能就绪",
            "import_ms": "模块导入",
            "config_load_ms": "配置读取",
            "mcp_startup_ms": "最慢 MCP 服务器",
            "mcp_cache_hit_rate": "MCP 目录缓存命中率",
            "skill_cache_hit_rate": "技能元信息缓存命中率",
            "cache_hit_rate": "缓存整体命中率",
            "first_render_memory_mb": "首次渲染内存",
            "background_cpu_ms": "后台 CPU 时间",
            "background_cpu_percent": "后台 CPU 占用",
        }
        for name, value in snapshot.metrics.items():
            label = labels.get(name)
            text = f"  {name:<24} {value:10.2f}"
            if label is not None:
                text += f"  {label}"
            lines.append(text)
        if snapshot.counters:
            lines.extend(["", "计数："])
            for name, value in sorted(snapshot.counters.items()):
                lines.append(f"  {name:<24} {value}")
        return "\n".join(lines)

    def _first_checkpoint(self, names: tuple[str, ...]) -> Checkpoint | None:
        found = {item.name: item for item in self._checkpoints if item.name in names}
        for name in names:
            item = found.get(name)
            if item is not None:
                return item
        return None


_DEFAULT_MONITOR = StartupMonitor()


def default_monitor() -> StartupMonitor:
    """进程级监控器。CLI 每次运行会 ``begin``，测试可以直接造独立实例。"""
    return _DEFAULT_MONITOR
