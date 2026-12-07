"""正式记忆的生命周期、版本与重要性衰减。

生命周期状态保存在 Durable SQLite 中，正式内容仍然只由 ``MemoryRepository``
保存。状态、有效期与访问统计属于管理数据；版本记录保存修改前后快照，用于查看
历史，不参与检索。
"""

from __future__ import annotations

import difflib
import json
import math
import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Literal

from braid_durable.clock import Clock
from braid_durable.config import DecayConfig, LifecycleConfig
from braid_durable.errors import (
    DurableNotFoundError,
    DurableStateError,
    DurableStorageError,
    DurableValidationError,
    IndexSyncError,
    RepositoryError,
    RepositoryNotFoundError,
    RepositoryPermissionError,
)
from braid_durable.index import IndexStatus, MemoryIndex
from braid_durable.models import (
    MEMORY_KINDS,
    MEMORY_SCOPES,
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    MemorySnapshot,
    MemoryUpdate,
    ProvenanceAction,
    ProvenanceRecord,
    new_id,
)
from braid_durable.protocol import MemoryRepository
from braid_durable.repositories import (
    CandidateRepository,
    ProposalRepository,
    ProvenanceRepository,
)
from braid_durable.storage import DurableDatabase

__all__ = [
    "EFFECTIVE_LIFECYCLE_STATES",
    "LIFECYCLE_STATES",
    "EffectiveLifecycleState",
    "LifecycleMaintenanceReport",
    "LifecycleRecord",
    "LifecycleRepository",
    "LifecycleService",
    "LifecycleState",
    "MemoryVersion",
    "VersionRepository",
    "decayed_importance",
]

type LifecycleState = Literal["active", "archived", "superseded", "deleted"]
type EffectiveLifecycleState = Literal["active", "archived", "superseded", "expired", "deleted"]
type VersionOperation = Literal[
    "create",
    "update",
    "supersede",
    "archive",
    "restore",
    "soft_delete",
]

LIFECYCLE_STATES: tuple[LifecycleState, ...] = ("active", "archived", "superseded", "deleted")
EFFECTIVE_LIFECYCLE_STATES: tuple[EffectiveLifecycleState, ...] = (
    "active",
    "archived",
    "superseded",
    "expired",
    "deleted",
)

_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_.:-]{2,127}$")
_MAX_REASON = 1_000
_DAY_MS = 86_400_000


def _text(name: str, value: str, *, limit: int, allow_empty: bool = True) -> str:
    normalized = value.strip()
    if not normalized and not allow_empty:
        raise DurableValidationError(f"{name}不能为空")
    if len(normalized) > limit:
        raise DurableValidationError(f"{name}不能超过 {limit} 字符")
    return normalized


@dataclass(slots=True, frozen=True)
class LifecycleRecord:
    """一条正式记忆的管理状态。"""

    memory_id: str
    namespace: str
    scope: MemoryScope
    state: LifecycleState
    created_at: int
    updated_at: int
    valid_until: int | None = None
    superseded_by: str | None = None
    archived_at: int | None = None
    archive_reason: str = ""
    last_accessed_at: int | None = None
    access_count: int = 0

    def __post_init__(self) -> None:
        if not _ID_PATTERN.fullmatch(self.memory_id):
            raise DurableValidationError(f"非法的记忆 id: {self.memory_id!r}")
        _text("命名空间", self.namespace, limit=200, allow_empty=False)
        if self.scope not in MEMORY_SCOPES:
            raise DurableValidationError(f"未知的记忆范围: {self.scope!r}")
        if self.state not in LIFECYCLE_STATES:
            raise DurableValidationError(f"未知的生命周期状态: {self.state!r}")
        for name, value in (
            ("创建时间", self.created_at),
            ("更新时间", self.updated_at),
            ("有效期", self.valid_until),
            ("归档时间", self.archived_at),
            ("最后访问时间", self.last_accessed_at),
        ):
            if value is not None and value < 0:
                raise DurableValidationError(f"{name}不能为负")
        if self.updated_at < self.created_at:
            raise DurableValidationError("生命周期更新时间不能早于创建时间")
        if self.superseded_by is not None and not _ID_PATTERN.fullmatch(self.superseded_by):
            raise DurableValidationError(f"非法的替代记忆 id: {self.superseded_by!r}")
        if self.state == "superseded" and self.superseded_by is None:
            raise DurableValidationError("superseded 状态必须记录替代记忆")
        if self.access_count < 0:
            raise DurableValidationError("访问次数不能为负")
        object.__setattr__(
            self,
            "archive_reason",
            _text("归档原因", self.archive_reason, limit=_MAX_REASON),
        )

    def effective_state(self, now_ms: int) -> EffectiveLifecycleState:
        """结合有效期计算当前有效状态。"""
        if self.state == "deleted":
            return "deleted"
        if self.state == "superseded":
            return "superseded"
        if self.state == "archived":
            return "archived"
        if self.valid_until is not None and self.valid_until <= now_ms:
            return "expired"
        return "active"

    def is_retrievable(self, now_ms: int) -> bool:
        return self.effective_state(now_ms) == "active"


@dataclass(slots=True, frozen=True)
class MemoryVersion:
    """一次记忆变更的前后快照。"""

    id: str
    memory_id: str
    namespace: str
    scope: MemoryScope
    version: int
    operation: VersionOperation
    before: MemorySnapshot | None
    after: MemorySnapshot | None
    reason: str
    actor: str
    recorded_at: int

    def __post_init__(self) -> None:
        if not self.id.startswith("ver-") or not _ID_PATTERN.fullmatch(self.id):
            raise DurableValidationError(f"非法的版本 id: {self.id!r}")
        if not _ID_PATTERN.fullmatch(self.memory_id):
            raise DurableValidationError(f"非法的记忆 id: {self.memory_id!r}")
        _text("命名空间", self.namespace, limit=200, allow_empty=False)
        if self.scope not in MEMORY_SCOPES:
            raise DurableValidationError(f"未知的记忆范围: {self.scope!r}")
        if self.version <= 0:
            raise DurableValidationError("版本号必须大于 0")
        if self.operation not in (
            "create",
            "update",
            "supersede",
            "archive",
            "restore",
            "soft_delete",
        ):
            raise DurableValidationError(f"未知的版本操作: {self.operation!r}")
        if self.before is None and self.after is None:
            raise DurableValidationError("版本必须保存修改前或修改后状态")
        if self.recorded_at < 0:
            raise DurableValidationError("版本记录时间不能为负")
        object.__setattr__(self, "reason", _text("变更原因", self.reason, limit=_MAX_REASON))
        object.__setattr__(self, "actor", _text("变更来源", self.actor, limit=200))

    def diff(self) -> tuple[str, ...]:
        before = "" if self.before is None else self.before.content
        after = "" if self.after is None else self.after.content
        lines = difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile="before",
            tofile="after",
            lineterm="",
        )
        return tuple(lines)


@dataclass(slots=True, frozen=True)
class LifecycleMaintenanceReport:
    """一次显式维护的检查结果。"""

    scanned: int
    expired: tuple[str, ...]
    archive_candidates: tuple[str, ...]
    archived: tuple[str, ...]
    index_missing: int
    index_stale: int
    index_orphaned: int


def _load_snapshot(value: str | None) -> MemorySnapshot | None:
    if value is None:
        return None
    try:
        return MemorySnapshot.from_payload(json.loads(value))
    except (json.JSONDecodeError, DurableValidationError) as exc:
        raise DurableStorageError(f"版本快照已损坏: {exc}") from exc


def _dump_snapshot(snapshot: MemorySnapshot | None) -> str | None:
    if snapshot is None:
        return None
    return json.dumps(snapshot.to_payload(), ensure_ascii=False, sort_keys=True)


def _lifecycle_from_row(row: sqlite3.Row) -> LifecycleRecord:
    try:
        return LifecycleRecord(
            memory_id=row["memory_id"],
            namespace=row["namespace"],
            scope=row["scope"],
            state=row["state"],
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
            valid_until=None if row["valid_until"] is None else int(row["valid_until"]),
            superseded_by=row["superseded_by"],
            archived_at=None if row["archived_at"] is None else int(row["archived_at"]),
            archive_reason=row["archive_reason"],
            last_accessed_at=(
                None if row["last_accessed_at"] is None else int(row["last_accessed_at"])
            ),
            access_count=int(row["access_count"]),
        )
    except (ValueError, TypeError) as exc:
        raise DurableStorageError(f"生命周期记录 {row['memory_id']} 已损坏: {exc}") from exc


class LifecycleRepository:
    """生命周期与访问统计的持久化。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def get(self, memory_id: str, namespace: str) -> LifecycleRecord | None:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT * FROM memory_lifecycle WHERE memory_id = ? AND namespace = ?",
                (memory_id, namespace),
            ).fetchone()
        return None if row is None else _lifecycle_from_row(row)

    def get_many(self, memory_ids: Sequence[str], namespace: str) -> dict[str, LifecycleRecord]:
        if not memory_ids:
            return {}
        placeholders = ", ".join("?" for _ in memory_ids)
        with self._db.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM memory_lifecycle "
                f"WHERE namespace = ? AND memory_id IN ({placeholders})",
                (namespace, *memory_ids),
            ).fetchall()
        return {row["memory_id"]: _lifecycle_from_row(row) for row in rows}

    def ensure(
        self,
        memory_id: str,
        *,
        namespace: str,
        scope: MemoryScope,
        now_ms: int,
        valid_until: int | None = None,
    ) -> LifecycleRecord:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO memory_lifecycle (
                    memory_id, namespace, scope, state, valid_until, superseded_by,
                    archived_at, archive_reason, created_at, updated_at,
                    last_accessed_at, access_count
                ) VALUES (?, ?, ?, 'active', ?, NULL, NULL, '', ?, ?, NULL, 0)
                """,
                (memory_id, namespace, scope, valid_until, now_ms, now_ms),
            )
            row = connection.execute(
                "SELECT * FROM memory_lifecycle WHERE memory_id = ? AND namespace = ?",
                (memory_id, namespace),
            ).fetchone()
        if row is None:
            raise DurableStorageError(f"无法创建记忆 {memory_id} 的生命周期记录")
        return _lifecycle_from_row(row)

    def save(self, record: LifecycleRecord) -> LifecycleRecord:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_lifecycle (
                    memory_id, namespace, scope, state, valid_until, superseded_by,
                    archived_at, archive_reason, created_at, updated_at,
                    last_accessed_at, access_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(memory_id, namespace) DO UPDATE SET
                    scope = excluded.scope,
                    state = excluded.state,
                    valid_until = excluded.valid_until,
                    superseded_by = excluded.superseded_by,
                    archived_at = excluded.archived_at,
                    archive_reason = excluded.archive_reason,
                    updated_at = excluded.updated_at,
                    last_accessed_at = excluded.last_accessed_at,
                    access_count = excluded.access_count
                """,
                (
                    record.memory_id,
                    record.namespace,
                    record.scope,
                    record.state,
                    record.valid_until,
                    record.superseded_by,
                    record.archived_at,
                    record.archive_reason,
                    record.created_at,
                    record.updated_at,
                    record.last_accessed_at,
                    record.access_count,
                ),
            )
        return record

    def set_state(
        self,
        record: LifecycleRecord,
        *,
        state: LifecycleState,
        now_ms: int,
        superseded_by: str | None = None,
        archived_at: int | None = None,
        archive_reason: str = "",
    ) -> LifecycleRecord:
        updated = LifecycleRecord(
            memory_id=record.memory_id,
            namespace=record.namespace,
            scope=record.scope,
            state=state,
            created_at=record.created_at,
            updated_at=max(now_ms, record.updated_at + 1),
            valid_until=record.valid_until,
            superseded_by=superseded_by,
            archived_at=archived_at,
            archive_reason=archive_reason,
            last_accessed_at=record.last_accessed_at,
            access_count=record.access_count,
        )
        return self.save(updated)

    def set_validity(
        self, record: LifecycleRecord, *, valid_until: int | None, now_ms: int
    ) -> LifecycleRecord:
        updated = LifecycleRecord(
            memory_id=record.memory_id,
            namespace=record.namespace,
            scope=record.scope,
            state=record.state,
            created_at=record.created_at,
            updated_at=max(now_ms, record.updated_at + 1),
            valid_until=valid_until,
            superseded_by=record.superseded_by,
            archived_at=record.archived_at,
            archive_reason=record.archive_reason,
            last_accessed_at=record.last_accessed_at,
            access_count=record.access_count,
        )
        return self.save(updated)

    def record_access(self, memory_ids: Iterable[str], *, namespace: str, now_ms: int) -> None:
        ids = tuple(dict.fromkeys(memory_ids))
        if not ids:
            return
        with self._db.connect(immediate=True) as connection:
            connection.executemany(
                """
                UPDATE memory_lifecycle
                SET access_count = access_count + 1, last_accessed_at = ?
                WHERE memory_id = ? AND namespace = ?
                """,
                [(now_ms, memory_id, namespace) for memory_id in ids],
            )

    def delete(self, memory_id: str, namespace: str) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                "DELETE FROM memory_lifecycle WHERE memory_id = ? AND namespace = ?",
                (memory_id, namespace),
            )

    def tombstone(
        self,
        memory_id: str,
        *,
        namespace: str,
        scope: MemoryScope,
        deleted_at: int,
        reason: str,
    ) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_tombstones (
                    memory_id, namespace, scope, deleted_at, reason
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(memory_id, namespace) DO UPDATE SET
                    deleted_at = excluded.deleted_at,
                    reason = excluded.reason
                """,
                (memory_id, namespace, scope, deleted_at, reason),
            )

    def tombstone_exists(self, memory_id: str, namespace: str) -> bool:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT 1 FROM memory_tombstones WHERE memory_id = ? AND namespace = ?",
                (memory_id, namespace),
            ).fetchone()
        return row is not None

    def counts(self, namespace: str) -> tuple[tuple[str, int], ...]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT state, COUNT(*) AS count FROM memory_lifecycle
                WHERE namespace = ? GROUP BY state
                """,
                (namespace,),
            ).fetchall()
        found = {row["state"]: int(row["count"]) for row in rows}
        return tuple((state, found.get(state, 0)) for state in LIFECYCLE_STATES)


class VersionRepository:
    """版本快照的持久化。"""

    def __init__(self, database: DurableDatabase) -> None:
        self._db = database

    def next_version(self, memory_id: str, namespace: str) -> int:
        with self._db.connect() as connection:
            row = connection.execute(
                """
                SELECT MAX(version) AS version FROM memory_versions
                WHERE memory_id = ? AND namespace = ?
                """,
                (memory_id, namespace),
            ).fetchone()
        current = None if row is None else row["version"]
        return 1 if current is None else int(current) + 1

    def append(self, version: MemoryVersion) -> MemoryVersion:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_versions (
                    id, memory_id, namespace, scope, version, operation,
                    before_json, after_json, reason, actor, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    version.id,
                    version.memory_id,
                    version.namespace,
                    version.scope,
                    version.version,
                    version.operation,
                    _dump_snapshot(version.before),
                    _dump_snapshot(version.after),
                    version.reason,
                    version.actor,
                    version.recorded_at,
                ),
            )
        return version

    def list(self, memory_id: str, namespace: str) -> tuple[MemoryVersion, ...]:
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM memory_versions
                WHERE memory_id = ? AND namespace = ?
                ORDER BY version, recorded_at, id
                """,
                (memory_id, namespace),
            ).fetchall()
        versions: list[MemoryVersion] = []
        for row in rows:
            try:
                versions.append(
                    MemoryVersion(
                        id=row["id"],
                        memory_id=row["memory_id"],
                        namespace=row["namespace"],
                        scope=row["scope"],
                        version=int(row["version"]),
                        operation=row["operation"],
                        before=_load_snapshot(row["before_json"]),
                        after=_load_snapshot(row["after_json"]),
                        reason=row["reason"],
                        actor=row["actor"],
                        recorded_at=int(row["recorded_at"]),
                    )
                )
            except (ValueError, TypeError) as exc:
                raise DurableStorageError(f"版本记录 {row['id']} 已损坏: {exc}") from exc
        return tuple(versions)

    def count(self, namespace: str) -> int:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS count FROM memory_versions WHERE namespace = ?",
                (namespace,),
            ).fetchone()
        return 0 if row is None else int(row["count"])

    def purge(self, memory_id: str, namespace: str) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                "DELETE FROM memory_versions WHERE memory_id = ? AND namespace = ?",
                (memory_id, namespace),
            )


def decayed_importance(
    record: MemoryRecord,
    lifecycle: LifecycleRecord | None,
    *,
    now_ms: int,
    config: DecayConfig,
) -> float:
    """计算排序用的衰减重要性。

    时间从 ``updated_at`` 与 ``last_accessed_at`` 中较晚的一项开始计算。访问次数
    提供有限加成，最高不超过 ``access_boost``。结果不会修改正式记忆。
    """
    if not config.enabled:
        return record.importance
    last_signal = record.updated_at
    access_count = 0
    if lifecycle is not None:
        if lifecycle.last_accessed_at is not None:
            last_signal = max(last_signal, lifecycle.last_accessed_at)
        access_count = lifecycle.access_count
    age_days = max(0.0, (now_ms - last_signal) / _DAY_MS)
    half_life = config.half_life_for(record.kind)
    time_factor = math.pow(0.5, age_days / half_life)
    base = config.floor + (1.0 - config.floor) * time_factor
    usage = min(access_count, config.max_access_count) / config.max_access_count
    value = record.importance * base + config.access_boost * usage
    return round(min(1.0, max(0.0, value)), 6)


class LifecycleService:
    """更新、版本、有效期、归档、恢复与删除的业务规则。"""

    def __init__(
        self,
        *,
        repository: MemoryRepository,
        lifecycle: LifecycleRepository,
        versions: VersionRepository,
        provenance: ProvenanceRepository,
        candidates: CandidateRepository,
        proposals: ProposalRepository,
        index: MemoryIndex,
        clock: Clock,
        config: LifecycleConfig,
        scopes: Sequence[MemoryScope],
        namespace_for: Callable[[MemoryScope], str],
        writable: bool,
    ) -> None:
        self._repository = repository
        self._lifecycle = lifecycle
        self._versions = versions
        self._provenance = provenance
        self._candidates = candidates
        self._proposals = proposals
        self._index = index
        self._clock = clock
        self._config = config
        self._scopes = tuple(scopes)
        self._namespace_for = namespace_for
        self._writable = writable

    def _namespace(self, scope: MemoryScope) -> str:
        return self._namespace_for(scope)

    def _authorize(self, record: MemoryRecord) -> str:
        if record.scope not in self._scopes:
            raise DurableNotFoundError("记忆不属于当前可访问范围")
        namespace = self._namespace(record.scope)
        return namespace

    def _require_writable(self) -> None:
        if not self._writable:
            raise RepositoryPermissionError("当前会话只能读取记忆，不能修改生命周期")

    def _ensure(self, record: MemoryRecord, namespace: str) -> LifecycleRecord:
        now = self._clock.now_ms()
        return self._lifecycle.ensure(
            record.id,
            namespace=namespace,
            scope=record.scope,
            now_ms=now,
            valid_until=(
                None
                if self._config.default_valid_days is None
                else now + self._config.default_valid_days * _DAY_MS
            ),
        )

    def _record(
        self,
        action: ProvenanceAction,
        record: MemoryRecord,
        namespace: str,
        *,
        detail: str,
    ) -> None:
        self._provenance.insert(
            ProvenanceRecord(
                id=new_id("prov"),
                action=action,
                source_type="system",
                created_at=self._clock.now_ms(),
                memory_id=record.id,
                detail=detail,
                namespace=namespace,
            )
        )

    async def _sync(self, record: MemoryRecord, namespace: str) -> None:
        try:
            await self._index.upsert(record, namespace=namespace)
        except Exception as exc:
            self._index.mark_dirty(f"索引同步失败 {record.id}: {exc}")
            raise IndexSyncError(
                f"记忆 {record.id} 已写入，但检索索引同步失败：{exc}。"
                "可执行 /memory rebuild-index 重建。"
            ) from exc

    async def _remove_from_index(self, memory_id: str, namespace: str) -> None:
        try:
            await self._index.remove(memory_id, namespace=namespace)
        except Exception as exc:
            self._index.mark_dirty(f"索引移除失败 {memory_id}: {exc}")
            raise IndexSyncError(
                f"记忆 {memory_id} 的状态已改变，但索引移除失败：{exc}。"
                "可执行 /memory rebuild-index 修复。"
            ) from exc

    async def update(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        kind: MemoryKind | None = None,
        tags: Sequence[str] | None = None,
        importance: float | None = None,
        confidence: float | None = None,
        expected_updated_at: int | None = None,
        reason: str = "",
        actor: str = "durable",
    ) -> MemoryRecord:
        self._require_writable()
        current = await self._repository.get_memory(memory_id)
        if current is None:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        namespace = self._authorize(current)
        if kind is not None and kind not in MEMORY_KINDS:
            raise DurableValidationError(f"未知的记忆类别: {kind!r}")
        update = MemoryUpdate(
            content=current.content if content is None else content,
            kind=current.kind if kind is None else kind,
            tags=current.tags if tags is None else tuple(tags),
            importance=current.importance if importance is None else importance,
            confidence=current.confidence if confidence is None else confidence,
            expected_updated_at=(
                current.updated_at if expected_updated_at is None else expected_updated_at
            ),
        )
        try:
            updated = await self._repository.update_memory(memory_id, update)
        except RepositoryNotFoundError as exc:
            raise DurableNotFoundError(str(exc)) from exc
        except RepositoryError:
            raise
        if updated == current:
            self._ensure(updated, namespace)
            await self._sync(updated, namespace)
            return updated
        self._versions.append(
            MemoryVersion(
                id=new_id("ver"),
                memory_id=updated.id,
                namespace=namespace,
                scope=updated.scope,
                version=self._versions.next_version(updated.id, namespace),
                operation="update",
                before=current.snapshot(),
                after=updated.snapshot(),
                reason=reason,
                actor=actor,
                recorded_at=self._clock.now_ms(),
            )
        )
        self._ensure(updated, namespace)
        self._record("updated", updated, namespace, detail=reason or f"actor={actor}")
        await self._sync(updated, namespace)
        return updated

    async def supersede(
        self,
        memory_id: str,
        *,
        content: str,
        kind: MemoryKind | None = None,
        tags: Sequence[str] | None = None,
        importance: float | None = None,
        confidence: float | None = None,
        reason: str,
        actor: str = "durable",
    ) -> tuple[MemoryRecord, MemoryRecord]:
        """新增替代记忆，并把旧记忆标记为 superseded。"""
        self._require_writable()
        if not reason.strip():
            raise DurableValidationError("替代记忆必须给出原因")
        current = await self._repository.get_memory(memory_id)
        if current is None:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        namespace = self._authorize(current)
        from braid_durable.models import MemoryDraft

        draft = MemoryDraft(
            content=content,
            kind=current.kind if kind is None else kind,
            scope=current.scope,
            tags=current.tags if tags is None else tuple(tags),
            importance=current.importance if importance is None else importance,
            confidence=current.confidence if confidence is None else confidence,
            source_kind=current.source_kind,
            source_detail=f"supersedes:{current.id}",
        )
        replacement = await self._repository.add_memory(draft)
        replacement_namespace = self._namespace(replacement.scope)
        self._versions.append(
            MemoryVersion(
                id=new_id("ver"),
                memory_id=replacement.id,
                namespace=replacement_namespace,
                scope=replacement.scope,
                version=self._versions.next_version(replacement.id, replacement_namespace),
                operation="create",
                before=None,
                after=replacement.snapshot(),
                reason=reason,
                actor=actor,
                recorded_at=self._clock.now_ms(),
            )
        )
        lifecycle = self._ensure(current, namespace)
        lifecycle = self._lifecycle.set_state(
            lifecycle,
            state="superseded",
            now_ms=self._clock.now_ms(),
            superseded_by=replacement.id,
        )
        self._versions.append(
            MemoryVersion(
                id=new_id("ver"),
                memory_id=current.id,
                namespace=namespace,
                scope=current.scope,
                version=self._versions.next_version(current.id, namespace),
                operation="supersede",
                before=current.snapshot(),
                after=current.snapshot(),
                reason=reason,
                actor=actor,
                recorded_at=self._clock.now_ms(),
            )
        )
        self._record("superseded", current, namespace, detail=f"by={replacement.id} {reason}")
        self._record("updated", replacement, replacement_namespace, detail=reason)
        await self._sync(replacement, replacement_namespace)
        await self._remove_from_index(current.id, namespace)
        return current, replacement

    async def archive(
        self, memory_id: str, *, reason: str, actor: str = "durable"
    ) -> LifecycleRecord:
        self._require_writable()
        if not reason.strip():
            raise DurableValidationError("归档必须给出原因")
        current = await self._repository.get_memory(memory_id)
        if current is None:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        namespace = self._authorize(current)
        lifecycle = self._ensure(current, namespace)
        if lifecycle.state == "archived":
            return lifecycle
        if lifecycle.state in ("deleted", "superseded"):
            raise DurableStateError(f"{lifecycle.state} 状态的记忆不能归档")
        updated = self._lifecycle.set_state(
            lifecycle,
            state="archived",
            now_ms=self._clock.now_ms(),
            archived_at=self._clock.now_ms(),
            archive_reason=reason,
        )
        self._versions.append(
            MemoryVersion(
                id=new_id("ver"),
                memory_id=current.id,
                namespace=namespace,
                scope=current.scope,
                version=self._versions.next_version(current.id, namespace),
                operation="archive",
                before=current.snapshot(),
                after=current.snapshot(),
                reason=reason,
                actor=actor,
                recorded_at=self._clock.now_ms(),
            )
        )
        self._record("archived", current, namespace, detail=reason)
        await self._remove_from_index(current.id, namespace)
        return updated

    async def restore(
        self, memory_id: str, *, reason: str = "", actor: str = "durable"
    ) -> LifecycleRecord:
        self._require_writable()
        current = await self._repository.get_memory(memory_id)
        if current is None:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        namespace = self._authorize(current)
        lifecycle = self._ensure(current, namespace)
        if lifecycle.state == "active":
            return lifecycle
        if lifecycle.state == "superseded":
            raise DurableStateError("已被替代的记忆不能直接恢复，请恢复替代后的记忆")
        updated = self._lifecycle.set_state(
            lifecycle,
            state="active",
            now_ms=self._clock.now_ms(),
            superseded_by=None,
            archived_at=None,
            archive_reason="",
        )
        self._versions.append(
            MemoryVersion(
                id=new_id("ver"),
                memory_id=current.id,
                namespace=namespace,
                scope=current.scope,
                version=self._versions.next_version(current.id, namespace),
                operation="restore",
                before=current.snapshot(),
                after=current.snapshot(),
                reason=reason,
                actor=actor,
                recorded_at=self._clock.now_ms(),
            )
        )
        self._record("restored", current, namespace, detail=reason or f"actor={actor}")
        await self._sync(current, namespace)
        return updated

    async def set_validity(
        self,
        memory_id: str,
        *,
        valid_until: int | None,
        reason: str = "",
        actor: str = "durable",
    ) -> LifecycleRecord:
        self._require_writable()
        if valid_until is not None and valid_until < 0:
            raise DurableValidationError("有效期不能为负")
        current = await self._repository.get_memory(memory_id)
        if current is None:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        namespace = self._authorize(current)
        lifecycle = self._ensure(current, namespace)
        updated = self._lifecycle.set_validity(
            lifecycle, valid_until=valid_until, now_ms=self._clock.now_ms()
        )
        self._record(
            "updated",
            current,
            namespace,
            detail=f"valid_until={valid_until} {reason}".strip(),
        )
        return updated

    async def soft_delete(
        self, memory_id: str, *, reason: str, actor: str = "durable"
    ) -> LifecycleRecord:
        self._require_writable()
        if not reason.strip():
            raise DurableValidationError("逻辑删除必须给出原因")
        current = await self._repository.get_memory(memory_id)
        if current is None:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        namespace = self._authorize(current)
        lifecycle = self._ensure(current, namespace)
        if lifecycle.state == "deleted":
            return lifecycle
        updated = self._lifecycle.set_state(
            lifecycle,
            state="deleted",
            now_ms=self._clock.now_ms(),
            archived_at=self._clock.now_ms(),
            archive_reason=reason,
        )
        self._versions.append(
            MemoryVersion(
                id=new_id("ver"),
                memory_id=current.id,
                namespace=namespace,
                scope=current.scope,
                version=self._versions.next_version(current.id, namespace),
                operation="soft_delete",
                before=current.snapshot(),
                after=current.snapshot(),
                reason=reason,
                actor=actor,
                recorded_at=self._clock.now_ms(),
            )
        )
        self._record("deleted", current, namespace, detail=f"soft {reason}")
        await self._remove_from_index(current.id, namespace)
        return updated

    async def purge(
        self, memory_id: str, *, reason: str, actor: str = "durable"
    ) -> MemoryRecord | None:
        """永久删除正式记忆及其全部派生内容。"""
        self._require_writable()
        if not reason.strip():
            raise DurableValidationError("永久删除必须给出原因")
        current = await self._repository.get_memory(memory_id)
        namespace: str | None = None
        scope: MemoryScope | None = None
        if current is not None:
            namespace = self._authorize(current)
            scope = current.scope
            await self._repository.delete_memory(current.id)
        if namespace is None:
            for candidate_scope in self._scopes:
                candidate_namespace = self._namespace(candidate_scope)
                if self._lifecycle.get(
                    memory_id, candidate_namespace
                ) is not None or self._lifecycle.tombstone_exists(memory_id, candidate_namespace):
                    namespace = candidate_namespace
                    scope = candidate_scope
                    break
        if namespace is None or scope is None:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        self._lifecycle.delete(memory_id, namespace)
        self._lifecycle.tombstone(
            memory_id,
            namespace=namespace,
            scope=scope,
            deleted_at=self._clock.now_ms(),
            reason=reason,
        )
        self._versions.purge(memory_id, namespace)
        self._candidates.scrub_for_memory(memory_id, namespace)
        self._proposals.scrub_for_memory(memory_id, namespace)
        self._provenance.scrub_memory(memory_id, namespace)
        try:
            await self._index.remove(memory_id, namespace=namespace)
        except Exception as exc:
            self._index.mark_dirty(f"永久删除后索引清理失败 {memory_id}: {exc}")
            raise IndexSyncError(
                f"正式记忆 {memory_id} 已删除，但派生索引清理失败：{exc}。"
                "请再次执行删除或重建索引。"
            ) from exc
        return current if current is not None else None

    async def maintenance(
        self,
        records: Sequence[MemoryRecord],
        *,
        namespace_for: Callable[[MemoryScope], str],
        apply: bool,
    ) -> LifecycleMaintenanceReport:
        """检查过期与可归档记忆，并按需执行归档。"""
        now = self._clock.now_ms()
        expired: list[str] = []
        candidates: list[str] = []
        archived: list[str] = []
        for record in records:
            namespace = namespace_for(record.scope)
            lifecycle = self._ensure(record, namespace)
            effective = lifecycle.effective_state(now)
            if effective == "expired":
                expired.append(record.id)
                if (
                    lifecycle.valid_until is not None
                    and now - lifecycle.valid_until >= self._config.archive_after_days * _DAY_MS
                ):
                    candidates.append(record.id)
                continue
            if effective != "active":
                continue
            last_signal = record.updated_at
            if lifecycle.last_accessed_at is not None:
                last_signal = max(last_signal, lifecycle.last_accessed_at)
            idle_days = (now - last_signal) / _DAY_MS
            decayed = decayed_importance(
                record,
                lifecycle,
                now_ms=now,
                config=DecayConfig(
                    half_life_days=self._config.archive_after_days,
                    floor=0.0,
                    access_boost=0.0,
                ),
            )
            if (
                idle_days >= self._config.archive_after_days
                and record.importance < 0.5
                and decayed < self._config.archive_importance_threshold
            ):
                candidates.append(record.id)
        if apply:
            for memory_id in candidates:
                await self.archive(
                    memory_id,
                    reason="maintenance: 长期未使用且衰减后重要性低于阈值",
                    actor="maintenance",
                )
                archived.append(memory_id)
        index_status: IndexStatus = self._index.status_for_records(records, namespace_for)
        return LifecycleMaintenanceReport(
            scanned=len(records),
            expired=tuple(expired),
            archive_candidates=tuple(candidates),
            archived=tuple(archived),
            index_missing=index_status.missing,
            index_stale=index_status.stale,
            index_orphaned=index_status.orphaned,
        )
