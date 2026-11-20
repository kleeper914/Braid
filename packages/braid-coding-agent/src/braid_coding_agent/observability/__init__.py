"""可观测性与审计：把一次运行回答成"看到了什么、调用了什么、谁批准了什么、花了多少"。

四个子模块各自独立，组合点在外层：

- :mod:`settings` 是配置形状，默认关闭 OpenTelemetry 导出；
- :mod:`redaction` 过滤日志与审计里的凭证，是安全边界；
- :mod:`spans` 把会话事件折成 span 树；
- :mod:`audit` 记录权限决策；
- :mod:`exporter` 定义导出接口，默认 noop；
- :mod:`logging_setup` 把统一字段写进 stderr 的 text/JSON 日志；
- :mod:`collector` 把上面几块接到 ``AgentSession``。

输出只走 stderr：stdout 由 print / json / rpc 通道占着，日志混进去会破坏协议。
"""

from braid_coding_agent.observability.audit import AuditLog, AuditRecord, permission_audit
from braid_coding_agent.observability.collector import ObservabilityCollector, ObservabilityStatus
from braid_coding_agent.observability.exporter import (
    InMemorySpanExporter,
    JsonFileSpanExporter,
    NoopSpanExporter,
    SpanExporter,
)
from braid_coding_agent.observability.logging_setup import ObservabilityLogger, normalize_level
from braid_coding_agent.observability.redaction import Redactor, redact_mapping
from braid_coding_agent.observability.settings import (
    LOG_FORMATS,
    LOG_LEVELS,
    ObservabilitySettings,
)
from braid_coding_agent.observability.spans import Span, SpanTree, SpanTreeBuilder

__all__ = [
    "LOG_FORMATS",
    "LOG_LEVELS",
    "AuditLog",
    "AuditRecord",
    "InMemorySpanExporter",
    "JsonFileSpanExporter",
    "NoopSpanExporter",
    "ObservabilityCollector",
    "ObservabilityLogger",
    "ObservabilitySettings",
    "ObservabilityStatus",
    "Redactor",
    "Span",
    "SpanExporter",
    "SpanTree",
    "SpanTreeBuilder",
    "normalize_level",
    "permission_audit",
    "redact_mapping",
]
