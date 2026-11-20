"""导出器接口：OpenTelemetry 风格，默认关闭。

:class:`SpanExporter` 的方法名与参数形状对齐 OTel SDK 的 ``SpanExporter``，
调用方可以在应用启动时注入自己的 OTel exporter；Braid 自身只提供 noop、
内存与 JSONL 三种，不引入额外依赖。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol, runtime_checkable

from braid_coding_agent.observability.spans import SpanTree


@runtime_checkable
class SpanExporter(Protocol):
    """把一次运行的 span 树送出去。实现方自行决定批量、重试与目的地。"""

    def export(self, tree: SpanTree) -> None: ...
    def shutdown(self) -> None: ...


class NoopSpanExporter:
    """默认导出器：什么都不做。观测默认不外发。"""

    @property
    def exported(self) -> tuple[SpanTree, ...]:
        return ()

    def export(self, tree: SpanTree) -> None:
        del tree

    def shutdown(self) -> None:
        return None


class InMemorySpanExporter:
    """收集导出内容，供测试与 ``/status`` 读取。"""

    def __init__(self) -> None:
        self._exported: list[SpanTree] = []

    @property
    def exported(self) -> tuple[SpanTree, ...]:
        return tuple(self._exported)

    def export(self, tree: SpanTree) -> None:
        self._exported.append(tree)

    def shutdown(self) -> None:
        return None


class JsonFileSpanExporter:
    """把每棵树写成一行 JSON。给离线分析与 CI 归档用。"""

    def __init__(self, path: Path) -> None:
        self._path = path

    @property
    def exported(self) -> tuple[SpanTree, ...]:
        return ()

    def export(self, tree: SpanTree) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(
                json.dumps(tree.to_wire(), ensure_ascii=False, separators=(",", ":")) + "\n"
            )

    def shutdown(self) -> None:
        return None
