"""Core Memory 与 braid-durable 之间的适配器。

正式记忆仍然只由 :class:`~braid_coding_agent.memory.store.MemoryStore` 管理。
这个模块只做三件事：把 ``MemoryEntry`` 转成 Durable 的传输对象、把 Durable 的
写入请求转回 Core Memory 的公开方法、把异常翻译成 Durable 的仓库错误。
"""

from __future__ import annotations

import hashlib
from typing import Literal, cast

from braid_ai.models import Models, ModelsError
from braid_ai.types import (
    Model,
    SimpleStreamOptions,
    SystemMessage,
    TextContent,
    TranscriptContext,
    UserMessage,
)
from braid_ai.utils.clock import Clock, SystemClock
from braid_ai.wire import content_text
from braid_coding_agent.memory.context import MemoryContext
from braid_coding_agent.memory.model import (
    MemoryConflictError,
    MemoryEntry,
    MemoryError,
    MemoryNotFoundError,
    MemoryPermissionError,
    MemoryScope,
    MemoryStorageError,
    MemoryValidationError,
)
from braid_coding_agent.memory.store import MemoryStore
from braid_durable import (
    AutomationPolicy,
    DurableDatabase,
    DurableError,
    DurableMemoryConfig,
    DurableMemoryManager,
    DurableValidationError,
    ExtractionError,
    LLMMemoryExtractor,
    MemoryDraft,
    MemoryRecord,
    MemoryUpdate,
    RepositoryConflictError,
    RepositoryError,
    RepositoryNotFoundError,
    RepositoryPermissionError,
)
from braid_durable.models import MemoryScope as DurableMemoryScope

__all__ = ["BraidChatModel", "CoreMemoryRepository", "build_durable_manager"]


class CoreMemoryRepository:
    """把 Core Memory 的 ``MemoryStore`` 包装成 Durable 的正式记忆仓库。"""

    def __init__(self, store: MemoryStore) -> None:
        self._store = store

    async def list_memories(self, scope: MemoryScope) -> tuple[MemoryRecord, ...]:
        try:
            return tuple(to_record(entry) for entry in self._store.list_entries(scope))
        except MemoryError as exc:
            raise _translate(exc) from exc

    async def get_memory(self, memory_id: str) -> MemoryRecord | None:
        try:
            return to_record(self._store.get(memory_id))
        except MemoryNotFoundError:
            return None
        except MemoryError as exc:
            raise _translate(exc) from exc

    async def add_memory(self, draft: MemoryDraft) -> MemoryRecord:
        try:
            entry = self._store.add(
                content=draft.content,
                kind=draft.kind,
                scope=draft.scope,
                tags=draft.tags,
                importance=draft.importance,
                confidence=draft.confidence,
                source_kind=draft.source_kind,
                source_detail=draft.source_detail,
            )
        except MemoryError as exc:
            raise _translate(exc) from exc
        return to_record(entry)

    async def update_memory(self, memory_id: str, update: MemoryUpdate) -> MemoryRecord:
        try:
            entry = self._store.update(
                memory_id,
                content=update.content,
                kind=update.kind,
                tags=update.tags,
                importance=update.importance,
                confidence=update.confidence,
                expected_updated_at=update.expected_updated_at,
            )
        except MemoryError as exc:
            raise _translate(exc) from exc
        return to_record(entry)

    async def delete_memory(self, memory_id: str) -> MemoryRecord:
        try:
            return to_record(self._store.delete(memory_id))
        except MemoryError as exc:
            raise _translate(exc) from exc


class BraidChatModel:
    """用 Braid 的模型层执行一次独立补全。"""

    def __init__(
        self,
        models: Models,
        model: Model,
        *,
        clock: Clock | None = None,
        max_tokens: int = 2_000,
    ) -> None:
        self._models = models
        self._model = model
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._max_tokens = max_tokens

    @property
    def name(self) -> str:
        return f"{self._model.provider}/{self._model.id}"

    async def complete(
        self,
        *,
        system: str,
        user: str,
        max_tokens: int | None = None,
    ) -> str:
        now = self._clock.now_ms()
        context = TranscriptContext(
            messages=[
                SystemMessage(timestamp=now, content=system),
                UserMessage(timestamp=now, content=[TextContent(text=user)]),
            ]
        )
        options = SimpleStreamOptions(
            max_tokens=max_tokens if max_tokens is not None else self._max_tokens,
            cache_breakpoints=(),
            reasoning="off",
        )
        try:
            stream = self._models.stream_simple(self._model, context, options)
        except ModelsError as exc:
            raise ExtractionError(f"提取模型不可用：{exc}") from exc
        response = await stream.result()
        if response.stop_reason == "error":
            raise ExtractionError(f"提取请求失败：{response.error_message or '未知错误'}")
        if response.stop_reason in ("length", "aborted"):
            raise ExtractionError(
                f"提取响应不完整（stop_reason={response.stop_reason}），已放弃保存"
            )
        text = content_text(response.content).strip()
        if not text:
            raise ExtractionError("提取请求返回了空文本")
        return text


def build_durable_manager(
    *,
    context: MemoryContext,
    models: Models | None = None,
    model: Model | None = None,
    clock: Clock | None = None,
    enable_extraction: bool = True,
) -> DurableMemoryManager:
    """按当前会话装配 Durable Manager。"""
    database_path = context.durable_database
    project_root = context.project_root
    if database_path is None or project_root is None:
        raise DurableError("当前会话没有 Durable 存储位置")
    extractor = None
    if enable_extraction:
        if models is None or model is None:
            raise DurableError("启用提取时必须提供模型")
        extractor = LLMMemoryExtractor(BraidChatModel(models, model, clock=clock))
    project_id = hashlib.sha256(str(project_root).encode("utf-8")).hexdigest()[:16]
    scopes = cast(
        "tuple[DurableMemoryScope, ...]",
        tuple(_durable_scope(scope) for scope in context.store.access.scopes),
    )
    config = cast("DurableMemoryConfig | None", context.durable_config)
    return DurableMemoryManager(
        database=DurableDatabase(database_path),
        repository=CoreMemoryRepository(context.store),
        extractor=extractor,
        project_id=project_id,
        session_id=context.store.session_id,
        scopes=scopes,
        clock=clock,
        retrieval_config=None if config is None else config.retrieval,
        decay_config=None if config is None else config.decay,
        lifecycle_config=None if config is None else config.lifecycle,
        writable=context.store.access.writable,
        identity=context.durable_identity(),
        automation_policy=cast(
            "AutomationPolicy | None",
            context.automation_policy(),
        ),
    )


def to_record(entry: MemoryEntry) -> MemoryRecord:
    """Core Memory 的正式记忆转成 Durable 的传输对象。"""
    return MemoryRecord(
        id=entry.id,
        content=entry.content,
        kind=entry.kind,
        scope=_durable_scope(entry.scope),
        tags=entry.tags,
        importance=entry.importance,
        confidence=entry.confidence,
        source_kind=entry.source.kind,
        source_detail=entry.source.detail,
        session_id=entry.source.session_id,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


def _durable_scope(scope: MemoryScope) -> Literal["user", "project", "session"]:
    if scope == "user":
        return "user"
    if scope == "project":
        return "project"
    if scope == "session":
        return "session"
    raise DurableValidationError("Durable 不能使用 none 范围")


def _translate(error: MemoryError) -> RepositoryError:
    if isinstance(error, MemoryConflictError):
        return RepositoryConflictError(str(error))
    if isinstance(error, MemoryPermissionError):
        return RepositoryPermissionError(str(error))
    if isinstance(error, MemoryNotFoundError):
        return RepositoryNotFoundError(str(error))
    if isinstance(error, (MemoryStorageError, MemoryValidationError)):
        return RepositoryError(str(error))
    return RepositoryError(str(error))
