"""全文索引与向量索引。

索引只保存定位信息与内容摘要。检索命中后必须回到 ``MemoryRepository`` 读取当前
正式内容，因此索引里的陈旧正文不会直接返回给调用方。索引行按命名空间隔离。
"""

from __future__ import annotations

import hashlib
import math
import re
import struct
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from braid_durable.clock import Clock
from braid_durable.errors import DurableStorageError, RetrievalProviderError
from braid_durable.models import MemoryRecord, MemoryScope, content_digest
from braid_durable.storage import DurableDatabase

__all__ = [
    "EmbeddingIdentity",
    "EmbeddingProvider",
    "IndexRepairReport",
    "IndexStatus",
    "LocalHashEmbeddingProvider",
    "MemoryIndex",
    "fts_query",
    "tokenize",
]

_TERM_PATTERN = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_STOP_WORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "for",
        "how",
        "is",
        "of",
        "the",
        "this",
        "to",
        "what",
        "with",
    }
)
_FTS_VERSION = 1
_VECTOR_VERSION = 1


def tokenize(text: str) -> tuple[str, ...]:
    """拆成英文词与中文二元组，供全文查询和本地 Embedding 共用。"""
    terms: list[str] = []
    for match in _TERM_PATTERN.finditer(text.casefold()):
        token = match.group(0)
        if token.isascii():
            if len(token) > 1 and token not in _STOP_WORDS:
                terms.append(token)
            continue
        if len(token) == 1:
            terms.append(token)
            continue
        terms.extend(token[index : index + 2] for index in range(len(token) - 1))
        if len(token) >= 4:
            terms.append(token)
    return tuple(dict.fromkeys(terms))


def _search_text(text: str) -> str:
    """把正文和中文展开词一起写入全文索引。"""
    terms = tokenize(text)
    return f"{text}\n{' '.join(terms)}"


def fts_query(text: str) -> str:
    terms = tokenize(text)
    if not terms:
        return ""
    quoted: list[str] = []
    for term in terms:
        escaped = term.replace('"', '""')
        quoted.append(f'"{escaped}"')
    return " OR ".join(quoted)


@dataclass(slots=True, frozen=True)
class EmbeddingIdentity:
    """Embedding Provider 与模型的身份。"""

    provider: str
    model: str
    dimension: int

    def __post_init__(self) -> None:
        if not self.provider.strip():
            raise DurableStorageError("Embedding Provider 名称不能为空")
        if not self.model.strip():
            raise DurableStorageError("Embedding 模型名称不能为空")
        if not 1 <= self.dimension <= 4096:
            raise DurableStorageError("Embedding 维度必须在 1 到 4096 之间")

    def fingerprint(self) -> str:
        payload = f"{self.provider}\x00{self.model}\x00{self.dimension}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


class EmbeddingProvider(Protocol):
    """可替换的 Embedding Provider。"""

    @property
    def identity(self) -> EmbeddingIdentity: ...

    async def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]: ...

    async def embed_query(self, text: str) -> tuple[float, ...]: ...


class LocalHashEmbeddingProvider:
    """确定性的本地特征哈希 Embedding。

    它把词项哈希到固定维度，使用带符号计数并做 L2 归一化。这个 Provider 不调用
    外部服务，适合离线使用和确定性测试；它不是神经语义模型，语义能力来自词项
    重叠。需要更强语义能力时可以注入其他 Provider。
    """

    def __init__(self, *, dimension: int = 256, model: str = "local-hash-v1") -> None:
        self._identity = EmbeddingIdentity(
            provider="local-hash",
            model=model,
            dimension=dimension,
        )

    @property
    def identity(self) -> EmbeddingIdentity:
        return self._identity

    async def embed_documents(self, texts: Sequence[str]) -> tuple[tuple[float, ...], ...]:
        return tuple(self._embed(text) for text in texts)

    async def embed_query(self, text: str) -> tuple[float, ...]:
        return self._embed(text)

    def _embed(self, text: str) -> tuple[float, ...]:
        vector = [0.0] * self._identity.dimension
        counts: dict[str, int] = {}
        for term in tokenize(text):
            counts[term] = counts.get(term, 0) + 1
        for term, count in counts.items():
            digest = hashlib.blake2b(term.encode("utf-8"), digest_size=8).digest()
            value = int.from_bytes(digest, "big")
            index = value % self._identity.dimension
            sign = 1.0 if value & 1 else -1.0
            vector[index] += sign * (1.0 + math.log(count))
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0.0:
            return tuple(vector)
        return tuple(round(value / norm, 8) for value in vector)


@dataclass(slots=True, frozen=True)
class IndexStatus:
    """一个命名空间的索引一致性状态。"""

    namespace: str
    indexed: int
    missing: int
    stale: int
    orphaned: int
    fts_version: int
    vector_version: int
    embedding_profile: str
    dirty: bool


@dataclass(slots=True, frozen=True)
class IndexRepairReport:
    """一次索引校准的结果。"""

    indexed: int
    missing_indexed: int
    stale_reindexed: int
    orphaned_removed: int
    incompatible_removed: int
    embedded: int
    embedding_skipped: int
    embedding_error: str


class MemoryIndex:
    """SQLite 全文索引与本地向量索引。"""

    def __init__(
        self,
        database: DurableDatabase,
        *,
        embedding: EmbeddingProvider | None,
        clock: Clock,
        batch_size: int = 64,
    ) -> None:
        if batch_size <= 0:
            raise DurableStorageError("Embedding 批量大小必须大于 0")
        self._db = database
        self._embedding = embedding
        self._clock = clock
        self._batch_size = batch_size

    @property
    def embedding_identity(self) -> EmbeddingIdentity | None:
        return None if self._embedding is None else self._embedding.identity

    async def upsert(self, record: MemoryRecord, *, namespace: str) -> None:
        self._write_fts(record, namespace)
        if self._embedding is None:
            return
        try:
            vectors = await self._embedding.embed_documents((record.content,))
            vector = _checked_vector(vectors[0], self._embedding.identity.dimension)
        except Exception as exc:
            self._set_meta("embedding_status", f"unavailable: {exc}")
            return
        self._set_meta("embedding_status", "ok")
        self._write_vector(record, namespace, vector, self._embedding.identity)

    async def remove(self, memory_id: str, *, namespace: str) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                "DELETE FROM memory_fts WHERE memory_id = ? AND namespace = ?",
                (memory_id, namespace),
            )
            connection.execute(
                "DELETE FROM memory_embeddings WHERE memory_id = ? AND namespace = ?",
                (memory_id, namespace),
            )

    async def reconcile(
        self,
        namespace: str,
        records: Sequence[MemoryRecord],
    ) -> IndexRepairReport:
        """按正式记忆校准索引。

        缺失或内容摘要不一致的全文行会重建；没有 Provider 时保留已有向量但不会
        使用它们。孤儿行会被删除。Embedding 失败只记录状态，不影响全文索引。
        """
        identity = self.embedding_identity
        with self._db.connect() as connection:
            fts_rows = connection.execute(
                "SELECT memory_id, content_hash FROM memory_fts WHERE namespace = ?",
                (namespace,),
            ).fetchall()
            vector_rows = (
                {}
                if identity is None
                else {
                    row["memory_id"]: row
                    for row in connection.execute(
                        """
                        SELECT memory_id, content_hash, provider, model, dimension, vector
                        FROM memory_embeddings WHERE namespace = ?
                        """,
                        (namespace,),
                    ).fetchall()
                }
            )
        fts_by_id = {row["memory_id"]: row["content_hash"] for row in fts_rows}
        current_ids = {record.id for record in records}
        incompatible = {
            memory_id
            for memory_id, row in vector_rows.items()
            if identity is not None
            and (
                row["provider"] != identity.provider
                or row["model"] != identity.model
                or int(row["dimension"]) != identity.dimension
                or len(row["vector"]) != 4 * int(row["dimension"])
            )
        }
        orphaned = set(fts_by_id) - current_ids
        if vector_rows:
            orphaned |= set(vector_rows) - current_ids
        stale_vectors = incompatible - orphaned
        if orphaned or stale_vectors:
            with self._db.connect(immediate=True) as connection:
                for memory_id in orphaned:
                    connection.execute(
                        "DELETE FROM memory_fts WHERE memory_id = ? AND namespace = ?",
                        (memory_id, namespace),
                    )
                    connection.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id = ? AND namespace = ?",
                        (memory_id, namespace),
                    )
                for memory_id in stale_vectors:
                    connection.execute(
                        "DELETE FROM memory_embeddings WHERE memory_id = ? AND namespace = ?",
                        (memory_id, namespace),
                    )
        missing_indexed = 0
        stale_reindexed = 0
        embedded = 0
        embedding_skipped = 0
        embedding_error = ""
        pending_embedding: list[MemoryRecord] = []
        for record in records:
            digest = content_digest(record.content)
            indexed = fts_by_id.get(record.id)
            if indexed is None:
                self._write_fts(record, namespace)
                missing_indexed += 1
            elif indexed != digest:
                self._write_fts(record, namespace)
                stale_reindexed += 1
            if identity is None:
                continue
            row = vector_rows.get(record.id)
            if row is None:
                pending_embedding.append(record)
                continue
            compatible = (
                row["provider"] == identity.provider
                and row["model"] == identity.model
                and int(row["dimension"]) == identity.dimension
                and len(row["vector"]) == 4 * identity.dimension
            )
            if not compatible or row["content_hash"] != digest:
                pending_embedding.append(record)
                continue
            embedding_skipped += 1
        if identity is not None and pending_embedding:
            try:
                vectors: list[tuple[float, ...]] = []
                for start in range(0, len(pending_embedding), self._batch_size):
                    batch = pending_embedding[start : start + self._batch_size]
                    vectors.extend(
                        await self._embedding.embed_documents(  # type: ignore[union-attr]
                            tuple(record.content for record in batch)
                        )
                    )
                if len(vectors) != len(pending_embedding):
                    raise RetrievalProviderError("Embedding Provider 返回的向量数量不匹配")
                checked = [_checked_vector(vector, identity.dimension) for vector in vectors]
            except Exception as exc:
                embedding_error = str(exc)
                self._set_meta("embedding_status", f"unavailable: {embedding_error}")
            else:
                for record, vector in zip(pending_embedding, checked, strict=True):
                    self._write_vector(record, namespace, vector, identity)
                    embedded += 1
                self._set_meta("embedding_status", "ok")
        self._set_meta("fts_version", str(_FTS_VERSION))
        self._set_meta("vector_version", str(_VECTOR_VERSION))
        self._set_meta(
            "embedding_profile",
            "" if identity is None else identity.fingerprint(),
        )
        self._set_meta("dirty", "0")
        self._set_meta("last_reconcile_at", str(self._clock.now_ms()))
        return IndexRepairReport(
            indexed=len(records),
            missing_indexed=missing_indexed,
            stale_reindexed=stale_reindexed,
            orphaned_removed=len(orphaned),
            incompatible_removed=len(stale_vectors),
            embedded=embedded,
            embedding_skipped=embedding_skipped,
            embedding_error=embedding_error,
        )

    async def rebuild(self, namespace: str, records: Sequence[MemoryRecord]) -> IndexRepairReport:
        with self._db.connect(immediate=True) as connection:
            connection.execute("DELETE FROM memory_fts WHERE namespace = ?", (namespace,))
            connection.execute("DELETE FROM memory_embeddings WHERE namespace = ?", (namespace,))
        return await self.reconcile(namespace, records)

    def search_fulltext(
        self,
        namespace: str,
        query: str,
        *,
        limit: int,
        current_hashes: Mapping[str, str] | None = None,
    ) -> tuple[tuple[str, float], ...]:
        expression = fts_query(query)
        if not expression:
            return ()
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT memory_id, content_hash, bm25(memory_fts) AS rank
                FROM memory_fts
                WHERE namespace = ? AND memory_fts MATCH ?
                ORDER BY rank
                LIMIT ?
                """,
                (namespace, expression, limit),
            ).fetchall()
        return tuple(
            (row["memory_id"], -float(row["rank"]))
            for row in rows
            if current_hashes is None or current_hashes.get(row["memory_id"]) == row["content_hash"]
        )

    def search_vector(
        self,
        namespace: str,
        query_vector: Sequence[float],
        *,
        limit: int,
        current_hashes: Mapping[str, str] | None = None,
    ) -> tuple[tuple[str, float], ...]:
        identity = self.embedding_identity
        if identity is None:
            return ()
        query = _checked_vector(query_vector, identity.dimension)
        with self._db.connect() as connection:
            rows = connection.execute(
                """
                SELECT memory_id, content_hash, vector, dimension FROM memory_embeddings
                WHERE namespace = ? AND provider = ? AND model = ? AND dimension = ?
                """,
                (namespace, identity.provider, identity.model, identity.dimension),
            ).fetchall()
        scored: list[tuple[str, float]] = []
        for row in rows:
            if (
                current_hashes is not None
                and current_hashes.get(row["memory_id"]) != row["content_hash"]
            ):
                continue
            vector = _unpack_vector(row["vector"], int(row["dimension"]))
            score = sum(left * right for left, right in zip(query, vector, strict=True))
            scored.append((row["memory_id"], round(max(0.0, score), 6)))
        scored.sort(key=lambda item: (-item[1], item[0]))
        return tuple(scored[:limit])

    def status(self, namespace: str, records: Sequence[MemoryRecord]) -> IndexStatus:
        identity = self.embedding_identity
        with self._db.connect() as connection:
            fts_rows = connection.execute(
                "SELECT memory_id, content_hash FROM memory_fts WHERE namespace = ?",
                (namespace,),
            ).fetchall()
            vector_rows = connection.execute(
                "SELECT memory_id, content_hash, provider, model, dimension, vector "
                "FROM memory_embeddings WHERE namespace = ?",
                (namespace,),
            ).fetchall()
        fts_by_id = {row["memory_id"]: row["content_hash"] for row in fts_rows}
        vector_by_id = {row["memory_id"]: row for row in vector_rows}
        current_ids = {record.id for record in records}
        missing = 0
        stale = 0
        for record in records:
            digest = content_digest(record.content)
            if record.id not in fts_by_id:
                missing += 1
                continue
            if fts_by_id[record.id] != digest:
                stale += 1
            if identity is not None:
                row = vector_by_id.get(record.id)
                if (
                    row is None
                    or row["content_hash"] != digest
                    or row["provider"] != identity.provider
                    or row["model"] != identity.model
                    or int(row["dimension"]) != identity.dimension
                    or len(row["vector"]) != 4 * identity.dimension
                ):
                    stale += 1
        orphaned = len((set(fts_by_id) | set(vector_by_id)) - current_ids)
        return IndexStatus(
            namespace=namespace,
            indexed=len(current_ids),
            missing=missing,
            stale=stale,
            orphaned=orphaned,
            fts_version=self._meta_int("fts_version"),
            vector_version=self._meta_int("vector_version"),
            embedding_profile=self._meta("embedding_profile"),
            dirty=self._meta("dirty") == "1",
        )

    def summary(self, namespace: str) -> IndexStatus:
        """不读取正式记忆的索引计数，供同步统计使用。"""
        with self._db.connect() as connection:
            fts = connection.execute(
                "SELECT COUNT(*) AS total FROM memory_fts WHERE namespace = ?",
                (namespace,),
            ).fetchone()
            connection.execute(
                "SELECT COUNT(*) AS total FROM memory_embeddings WHERE namespace = ?",
                (namespace,),
            ).fetchone()
        return IndexStatus(
            namespace=namespace,
            indexed=0 if fts is None else int(fts["total"]),
            missing=0,
            stale=0,
            orphaned=0,
            fts_version=self._meta_int("fts_version"),
            vector_version=self._meta_int("vector_version"),
            embedding_profile=self._meta("embedding_profile"),
            dirty=self._meta("dirty") == "1",
        )

    def status_for_records(
        self,
        records: Sequence[MemoryRecord],
        namespace_for: Callable[[MemoryScope], str],
    ) -> IndexStatus:
        grouped: dict[str, list[MemoryRecord]] = {}
        for record in records:
            grouped.setdefault(namespace_for(record.scope), []).append(record)
        statuses = [self.status(namespace, items) for namespace, items in grouped.items()]
        return IndexStatus(
            namespace="*",
            indexed=sum(item.indexed for item in statuses),
            missing=sum(item.missing for item in statuses),
            stale=sum(item.stale for item in statuses),
            orphaned=sum(item.orphaned for item in statuses),
            fts_version=max((item.fts_version for item in statuses), default=0),
            vector_version=max((item.vector_version for item in statuses), default=0),
            embedding_profile=(self._meta("embedding_profile") if statuses else ""),
            dirty=any(item.dirty for item in statuses),
        )

    def mark_dirty(self, message: str) -> None:
        self._set_meta("dirty", "1")
        self._set_meta("last_error", message)

    def _write_fts(self, record: MemoryRecord, namespace: str) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                "DELETE FROM memory_fts WHERE memory_id = ? AND namespace = ?",
                (record.id, namespace),
            )
            connection.execute(
                """
                INSERT INTO memory_fts (
                    memory_id, namespace, content_hash, search_text, tags, kind
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    record.id,
                    namespace,
                    content_digest(record.content),
                    _search_text(record.content),
                    " ".join(record.tags),
                    record.kind,
                ),
            )

    def _write_vector(
        self,
        record: MemoryRecord,
        namespace: str,
        vector: tuple[float, ...],
        identity: EmbeddingIdentity,
    ) -> None:
        blob = struct.pack(f"<{identity.dimension}f", *vector)
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_embeddings (
                    memory_id, namespace, provider, model, dimension,
                    content_hash, vector, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(memory_id, namespace, provider, model) DO UPDATE SET
                    dimension = excluded.dimension,
                    content_hash = excluded.content_hash,
                    vector = excluded.vector,
                    updated_at = excluded.updated_at
                """,
                (
                    record.id,
                    namespace,
                    identity.provider,
                    identity.model,
                    identity.dimension,
                    content_digest(record.content),
                    blob,
                    self._clock.now_ms(),
                ),
            )

    def _meta(self, name: str) -> str:
        with self._db.connect() as connection:
            row = connection.execute(
                "SELECT value FROM memory_index_meta WHERE name = ?", (name,)
            ).fetchone()
        return "" if row is None else str(row["value"])

    def _meta_int(self, name: str) -> int:
        value = self._meta(name)
        return 0 if not value else int(value)

    def _set_meta(self, name: str, value: str) -> None:
        with self._db.connect(immediate=True) as connection:
            connection.execute(
                """
                INSERT INTO memory_index_meta (name, value) VALUES (?, ?)
                ON CONFLICT(name) DO UPDATE SET value = excluded.value
                """,
                (name, value),
            )


def _checked_vector(vector: Sequence[float], dimension: int) -> tuple[float, ...]:
    if len(vector) != dimension:
        raise RetrievalProviderError(f"Embedding 维度不匹配：期望 {dimension}，实际 {len(vector)}")
    values = tuple(float(value) for value in vector)
    if any(not math.isfinite(value) for value in values):
        raise RetrievalProviderError("Embedding 包含非有限数值")
    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0.0:
        return values
    return tuple(value / norm for value in values)


def _unpack_vector(blob: bytes, dimension: int) -> tuple[float, ...]:
    expected = 4 * dimension
    if len(blob) != expected:
        raise DurableStorageError(f"向量长度与维度不匹配：维度 {dimension}，字节数 {len(blob)}")
    return struct.unpack(f"<{dimension}f", blob)
