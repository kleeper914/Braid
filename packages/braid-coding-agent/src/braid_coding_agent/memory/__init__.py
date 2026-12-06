"""Core Memory：跨会话保存用户、项目与会话范围的可复用信息。

这一层只负责记忆本身：数据模型、文件存储、检索、注入文本与权限范围。会话层在
每次提问前把当前任务相关的记忆装进 ``memory`` 系统提示词分节；REPL 与 TUI 通过
同一个存储对象执行增删改查。
"""

from __future__ import annotations

from braid_coding_agent.memory.access import resolve_memory_access
from braid_coding_agent.memory.context import (
    MemoryContext,
    MemoryInjection,
    MemoryStatus,
    build_session_memory,
)
from braid_coding_agent.memory.model import (
    MEMORY_KINDS,
    MEMORY_SCOPES,
    STORED_MEMORY_SCOPES,
    MemoryAccess,
    MemoryConflictError,
    MemoryDiagnostic,
    MemoryEntry,
    MemoryError,
    MemoryFormatError,
    MemoryKind,
    MemoryNotFoundError,
    MemoryPermissionError,
    MemoryScope,
    MemorySearchHit,
    MemorySource,
    MemorySourceKind,
    MemoryStorageError,
    MemoryValidationError,
)
from braid_coding_agent.memory.paths import (
    PROJECT_MARKERS,
    MemoryOptions,
    MemorySessionRef,
    resolve_project_root,
)
from braid_coding_agent.memory.store import (
    MemoryReloadReport,
    MemoryScopeStatus,
    MemoryStore,
    build_memory_store,
)

__all__ = [
    "MEMORY_KINDS",
    "MEMORY_SCOPES",
    "PROJECT_MARKERS",
    "STORED_MEMORY_SCOPES",
    "MemoryAccess",
    "MemoryConflictError",
    "MemoryContext",
    "MemoryDiagnostic",
    "MemoryEntry",
    "MemoryError",
    "MemoryFormatError",
    "MemoryInjection",
    "MemoryKind",
    "MemoryNotFoundError",
    "MemoryOptions",
    "MemoryPermissionError",
    "MemoryReloadReport",
    "MemoryScope",
    "MemoryScopeStatus",
    "MemorySearchHit",
    "MemorySessionRef",
    "MemorySource",
    "MemorySourceKind",
    "MemoryStatus",
    "MemoryStorageError",
    "MemoryStore",
    "MemoryValidationError",
    "build_memory_store",
    "build_session_memory",
    "resolve_memory_access",
    "resolve_project_root",
]
