"""结构化日志：统一字段 + JSON/text 两种格式 + stderr 通道 + 红action 过滤。

日志走 stderr，stdout 保持协议通道干净。JSON 格式每行一个对象，带 session_id /
run_id / turn_id / tool_call_id / model / duration_ms 六个统一字段（缺省为 null）。
"""

from __future__ import annotations

import io
import json

from braid_agent.types import AgentStartEvent
from braid_coding_agent.observability.logging_setup import ObservabilityLogger
from braid_coding_agent.observability.redaction import Redactor
from braid_coding_agent.observability.settings import ObservabilitySettings


def make_logger(fmt: str) -> tuple[ObservabilityLogger, io.StringIO]:
    stream = io.StringIO()
    settings = ObservabilitySettings(enabled=True, log_format=fmt, log_level="DEBUG")
    return ObservabilityLogger(
        settings, stream=stream, redactor=Redactor(secrets=["sk-hidden-777"])
    ), stream


def test_json_log_has_unified_fields() -> None:
    logger, stream = make_logger("json")
    logger.emit("run_start", AgentStartEvent(), message="开始运行", session_id="s-1", run_id="r-1")
    record = json.loads(stream.getvalue().strip())
    for field in ("session_id", "run_id", "turn_id", "tool_call_id", "model", "duration_ms"):
        assert field in record
    assert record["event"] == "run_start"
    assert record["session_id"] == "s-1"


def test_text_log_is_human_readable() -> None:
    logger, stream = make_logger("text")
    logger.emit("run_start", AgentStartEvent(), message="开始运行", session_id="s-1", run_id="r-1")
    assert "run_start" in stream.getvalue()
    assert "session_id=s-1" in stream.getvalue()


def test_secret_is_redacted_in_log_output() -> None:
    logger, stream = make_logger("json")
    logger.emit(
        "note", AgentStartEvent(), message="使用 sk-hidden-777 调用", session_id="s", run_id="r"
    )
    assert "sk-hidden-777" not in stream.getvalue()
    assert "[REDACTED]" in stream.getvalue()


def test_level_filter_suppresses_debug() -> None:
    stream = io.StringIO()
    settings = ObservabilitySettings(enabled=True, log_format="json", log_level="WARNING")
    logger = ObservabilityLogger(settings, stream=stream, redactor=Redactor())
    logger.debug("quiet", AgentStartEvent(), message="debug msg", session_id="s", run_id="r")
    logger.warning("loud", AgentStartEvent(), message="warning msg", session_id="s", run_id="r")
    assert stream.getvalue().count("\n") == 1
