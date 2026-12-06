"""可替换边界的协议。

三个协议把 Durable 与外部世界隔开：

- ``MemoryRepository``：正式记忆的唯一入口，由 Core Memory 适配器实现；
- ``ChatModel``：一次文本补全，由 Braid 的模型层适配器实现；
- ``MemoryExtractor``：把标准化会话变成未验证候选，由 LLM 或自定义规则实现。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from braid_durable.models import (
    ExtractionRequest,
    ExtractionResponse,
    MemoryDraft,
    MemoryRecord,
    MemoryScope,
    MemoryUpdate,
)

__all__ = ["ChatModel", "MemoryExtractor", "MemoryRepository"]


class MemoryRepository(Protocol):
    """正式记忆仓库的公共接口。

    实现可以访问本地文件、远程服务或数据库。Durable 不关心存储细节，只要求：
    读取按范围隔离，写入返回最终记录，更新在版本不匹配时抛
    :class:`~braid_durable.errors.RepositoryConflictError`。
    """

    async def list_memories(self, scope: MemoryScope) -> Sequence[MemoryRecord]: ...

    async def get_memory(self, memory_id: str) -> MemoryRecord | None: ...

    async def add_memory(self, draft: MemoryDraft) -> MemoryRecord: ...

    async def update_memory(self, memory_id: str, update: MemoryUpdate) -> MemoryRecord: ...

    async def delete_memory(self, memory_id: str) -> MemoryRecord: ...


class ChatModel(Protocol):
    """一次独立文本补全。模型选择、凭证与重试由实现负责。"""

    @property
    def name(self) -> str: ...

    async def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int | None = None,
    ) -> str: ...


class MemoryExtractor(Protocol):
    """把标准化会话提取成未验证候选。"""

    @property
    def name(self) -> str: ...

    async def extract(self, request: ExtractionRequest) -> ExtractionResponse: ...
