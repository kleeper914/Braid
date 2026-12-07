"""Durable 记忆管理的失败类型。

错误按层分开：输入校验、状态流转、存储、模型提取、正式记忆仓库。调用方可以按
类型决定是提示用户修正输入、重试，还是保留当前状态等待人工处理。
"""

from __future__ import annotations

__all__ = [
    "DurableError",
    "DurableNotFoundError",
    "DurableStateError",
    "DurableStorageError",
    "DurableValidationError",
    "ExtractionError",
    "IndexSyncError",
    "MemoryAccessDeniedError",
    "ProposalConflictError",
    "ProposalExecutionError",
    "RepositoryConflictError",
    "RepositoryError",
    "RepositoryNotFoundError",
    "RepositoryPermissionError",
    "RetrievalProviderError",
]


class DurableError(Exception):
    """Durable 记忆管理失败的基类。"""


class DurableValidationError(DurableError, ValueError):
    """输入字段、枚举值或组合关系不合法。"""


class DurableNotFoundError(DurableError, LookupError):
    """按 id 找不到候选、提案、提取记录或来源记录。"""


class DurableStateError(DurableError):
    """当前状态不允许执行这个操作，例如拒绝已应用的提案。"""


class DurableStorageError(DurableError, OSError):
    """SQLite 初始化、读写或 Schema 版本检查失败。"""


class ExtractionError(DurableError):
    """模型输出不可解析、为空，或提取请求本身不可执行。"""


class IndexSyncError(DurableStateError):
    """正式记忆已写入，但派生索引同步失败。检索会按正式数据重新校验并修复。"""


class RetrievalProviderError(DurableError):
    """Embedding 或 Reranker Provider 不可用。"""


class MemoryAccessDeniedError(DurableError, PermissionError):
    """调用者身份没有完成这次记忆操作所需的权限。"""


class RepositoryError(DurableError):
    """正式记忆仓库操作失败。"""


class RepositoryNotFoundError(RepositoryError, LookupError):
    """正式记忆不存在。"""


class RepositoryConflictError(RepositoryError):
    """正式记忆在读取之后被其他操作修改。"""


class RepositoryPermissionError(RepositoryError):
    """当前会话没有写入这个范围的权限。"""


class ProposalConflictError(DurableStateError):
    """提案包含冲突变更，不能自动写入正式记忆。"""


class ProposalExecutionError(DurableStateError):
    """提案执行失败，调用方可以查看逐项结果后重试。"""
