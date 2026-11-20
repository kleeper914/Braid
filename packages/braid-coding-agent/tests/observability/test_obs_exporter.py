"""导出器接口：OpenTelemetry 风格的 exporter 接口，默认关闭。

默认 NoopSpanExporter 不产生任何副作用；测试用 InMemorySpanExporter 收集 span 树；
JsonFileSpanExporter 把 span 落成 JSONL，供离线分析。
"""

from __future__ import annotations

import json

from braid_coding_agent.observability.exporter import (
    InMemorySpanExporter,
    JsonFileSpanExporter,
    NoopSpanExporter,
)
from braid_coding_agent.observability.spans import SpanTree


def tree() -> SpanTree:
    return SpanTree(session_id="s", run_id="r", trace_id="t")


def test_noop_exporter_does_nothing() -> None:
    exporter = NoopSpanExporter()
    exporter.export(tree())
    assert exporter.exported == ()


def test_in_memory_exporter_collects_traces() -> None:
    exporter = InMemorySpanExporter()
    t = tree()
    exporter.export(t)
    assert exporter.exported == (t,)


def test_json_file_exporter_writes_jsonl(tmp_path: object) -> None:
    from pathlib import Path

    path = Path(str(tmp_path)) / "traces.jsonl"
    exporter = JsonFileSpanExporter(path)
    exporter.export(tree())
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["traceId"] == "t"
