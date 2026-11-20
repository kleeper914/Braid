"""可观测性配置形状。

``enabled`` 控制 span/审计采集；``log_level`` 与 ``log_format`` 控制结构化日志；
``otel_enabled`` 是 OpenTelemetry 导出开关，默认关闭——观测不能悄悄把数据发到外部。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

type LogFormat = Literal["text", "json"]
type LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]

LOG_LEVELS: tuple[str, ...] = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
LOG_FORMATS: tuple[str, ...] = ("text", "json")


@dataclass(frozen=True, slots=True)
class ObservabilitySettings:
    """一份合并完成的可观测性配置。"""

    enabled: bool = True
    log_level: str = "WARNING"
    log_format: LogFormat = "text"
    #: OpenTelemetry 风格的导出器开关。默认关闭，开启时需要调用方提供 exporter。
    otel_enabled: bool = False
    #: 可选：把每次运行的 span 树写成 JSONL。空表示不落盘。
    export_jsonl: str = ""
