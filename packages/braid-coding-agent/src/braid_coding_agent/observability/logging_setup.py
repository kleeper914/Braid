"""结构化日志：统一字段、text/JSON 两种格式、stderr 单一出口。

每条记录带六个字段：``session_id`` / ``run_id`` / ``turn_id`` / ``tool_call_id`` /
``model`` / ``duration_ms``。缺失的字段写 null，消费方不需要判断"这个字段在不在"。
所有文本先过 :class:`~braid_coding_agent.observability.redaction.Redactor`。
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from typing import TextIO

from braid_ai.types import JsonValue
from braid_coding_agent.observability.redaction import Redactor
from braid_coding_agent.observability.settings import LOG_LEVELS, ObservabilitySettings

UNIFIED_FIELDS: tuple[str, ...] = (
    "session_id",
    "run_id",
    "turn_id",
    "tool_call_id",
    "model",
    "duration_ms",
)

_LEVEL_ORDER: dict[str, int] = {level: index for index, level in enumerate(LOG_LEVELS)}


def normalize_level(raw: str) -> str:
    """把大小写混写的级别名收敛到白名单；未知值就地失败。"""
    upper = raw.upper()
    if upper not in _LEVEL_ORDER:
        raise ValueError(f"未知的日志级别 {raw!r}，可用: {', '.join(LOG_LEVELS)}")
    return upper


class ObservabilityLogger:
    """轻量日志器。不走 stdlib logging 的全局配置，避免影响其他库。"""

    def __init__(
        self,
        settings: ObservabilitySettings,
        *,
        stream: TextIO | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        self._settings = settings
        self._stream = stream if stream is not None else sys.stderr
        self._redactor = redactor if redactor is not None else Redactor()
        self._level = _LEVEL_ORDER[normalize_level(settings.log_level)]

    @property
    def stream(self) -> TextIO:
        return self._stream

    def logs_text(self) -> str:
        """测试与 ``/status`` 用的快照接口。真实 stream 不会被改。"""
        getvalue = getattr(self._stream, "getvalue", None)
        if callable(getvalue):
            result = getvalue()
            return result if isinstance(result, str) else ""
        return ""

    def _enabled(self, level: str) -> bool:
        return _LEVEL_ORDER[level] >= self._level

    def _record(
        self,
        level: str,
        event: str,
        source: object,
        message: str,
        fields: Mapping[str, JsonValue | None],
    ) -> None:
        if not self._settings.enabled or not self._enabled(level):
            return
        unified: dict[str, JsonValue | None] = {field: None for field in UNIFIED_FIELDS}
        for key, value in fields.items():
            if key in unified:
                unified[key] = value
        payload: dict[str, JsonValue] = {
            "timestampMs": int(getattr(source, "timestamp_ms", 0) or 0),
            "level": level,
            "event": event,
            "message": self._redactor.redact_text(message),
        }
        for key, value in unified.items():
            payload[key] = self._redactor.redact_value(value) if value is not None else None  # type: ignore[assignment]
        if self._settings.log_format == "json":
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        else:
            suffix = " ".join(
                f"{key}={value}" for key, value in unified.items() if value is not None
            )
            line = f"[{level}] {event} {payload['message']}" + (f" ({suffix})" if suffix else "")
        self._stream.write(line + "\n")

    def debug(
        self,
        event: str,
        source: object,
        *,
        message: str = "",
        **fields: JsonValue | None,
    ) -> None:
        self._record("DEBUG", event, source, message, fields)

    def emit(
        self,
        event: str,
        source: object,
        *,
        message: str = "",
        level: str = "INFO",
        **fields: JsonValue | None,
    ) -> None:
        self._record(level, event, source, message, fields)

    def info(
        self,
        event: str,
        source: object,
        *,
        message: str = "",
        **fields: JsonValue | None,
    ) -> None:
        self._record("INFO", event, source, message, fields)

    def warning(
        self,
        event: str,
        source: object,
        *,
        message: str = "",
        **fields: JsonValue | None,
    ) -> None:
        self._record("WARNING", event, source, message, fields)

    def error(
        self,
        event: str,
        source: object,
        *,
        message: str = "",
        **fields: JsonValue | None,
    ) -> None:
        self._record("ERROR", event, source, message, fields)
