"""SQLite 初始化、连接与 Schema 版本管理。

数据库只保存 Durable 自己的状态。正式记忆不在这些表里，``proposals`` 中保存的
修改前后快照属于历史变更记录，不是第二份正式记忆库。

每个操作使用独立连接，写入使用 ``BEGIN IMMEDIATE``。这样多个进程或线程同时操作
同一个数据库时，状态流转由 SQLite 的写锁串行化，不依赖进程内锁。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from braid_durable.errors import DurableStorageError

__all__ = ["SCHEMA_VERSION", "DurableDatabase"]

SCHEMA_VERSION = 3

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS extractions (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    scope TEXT NOT NULL,
    namespace TEXT NOT NULL,
    source_digest TEXT NOT NULL,
    extractor TEXT NOT NULL,
    source_available INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    candidate_count INTEGER NOT NULL,
    warnings_json TEXT NOT NULL,
    UNIQUE (conversation_id, scope, namespace, source_digest)
);
CREATE INDEX IF NOT EXISTS idx_extractions_scope
    ON extractions(namespace, scope, created_at);

CREATE TABLE IF NOT EXISTS candidates (
    id TEXT PRIMARY KEY,
    extraction_id TEXT NOT NULL REFERENCES extractions(id),
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    kind TEXT NOT NULL,
    scope TEXT NOT NULL,
    namespace TEXT NOT NULL,
    tags_json TEXT NOT NULL,
    importance REAL NOT NULL,
    confidence REAL NOT NULL,
    source_kind TEXT NOT NULL,
    source_detail TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    review_note TEXT NOT NULL,
    rejection_reason TEXT NOT NULL,
    applied_memory_id TEXT,
    proposal_id TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_candidates_active_hash
    ON candidates(namespace, scope, content_hash)
    WHERE status IN ('pending', 'approved');
CREATE INDEX IF NOT EXISTS idx_candidates_scope_status
    ON candidates(namespace, scope, status, updated_at);
CREATE INDEX IF NOT EXISTS idx_candidates_extraction
    ON candidates(extraction_id);

CREATE TABLE IF NOT EXISTS proposals (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    scope TEXT NOT NULL,
    namespace TEXT NOT NULL,
    candidate_ids_json TEXT NOT NULL,
    target_memory_ids_json TEXT NOT NULL,
    changes_json TEXT NOT NULL,
    conflict_summary TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    reviewed_at INTEGER,
    approval_id TEXT,
    note TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_proposals_scope_status
    ON proposals(namespace, scope, status, created_at);

CREATE TABLE IF NOT EXISTS proposal_candidates (
    proposal_id TEXT NOT NULL REFERENCES proposals(id),
    candidate_id TEXT NOT NULL REFERENCES candidates(id),
    PRIMARY KEY (proposal_id, candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_proposal_candidates_candidate
    ON proposal_candidates(candidate_id);

CREATE TABLE IF NOT EXISTS proposal_targets (
    proposal_id TEXT NOT NULL REFERENCES proposals(id),
    memory_id TEXT NOT NULL,
    PRIMARY KEY (proposal_id, memory_id)
);
CREATE INDEX IF NOT EXISTS idx_proposal_targets_memory
    ON proposal_targets(memory_id);

CREATE TABLE IF NOT EXISTS approvals (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL UNIQUE REFERENCES proposals(id),
    decision TEXT NOT NULL,
    reviewer TEXT NOT NULL,
    note TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS change_results (
    proposal_id TEXT NOT NULL REFERENCES proposals(id),
    change_index INTEGER NOT NULL,
    status TEXT NOT NULL,
    memory_id TEXT,
    error TEXT NOT NULL,
    applied_at INTEGER,
    PRIMARY KEY (proposal_id, change_index)
);

CREATE TABLE IF NOT EXISTS provenance (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    source_type TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    memory_id TEXT,
    candidate_id TEXT,
    extraction_id TEXT,
    proposal_id TEXT,
    approval_id TEXT,
    source_id TEXT,
    source_locator TEXT,
    evidence_quote TEXT NOT NULL,
    detail TEXT NOT NULL,
    source_available INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_provenance_memory
    ON provenance(memory_id, created_at);
CREATE INDEX IF NOT EXISTS idx_provenance_candidate
    ON provenance(candidate_id, created_at);
"""

_MIGRATION_V2_STATEMENTS = """
CREATE TABLE IF NOT EXISTS extraction_candidates (
    extraction_id TEXT NOT NULL REFERENCES extractions(id),
    candidate_id TEXT NOT NULL REFERENCES candidates(id),
    reused INTEGER NOT NULL,
    PRIMARY KEY (extraction_id, candidate_id)
);
CREATE INDEX IF NOT EXISTS idx_extraction_candidates_candidate
    ON extraction_candidates(candidate_id);
INSERT OR IGNORE INTO extraction_candidates (extraction_id, candidate_id, reused)
    SELECT extraction_id, id, 0 FROM candidates;

CREATE INDEX IF NOT EXISTS idx_provenance_namespace
    ON provenance(namespace, created_at);
"""

_BACKFILL_PROVENANCE_NAMESPACE = """
UPDATE provenance
SET namespace = COALESCE(
    (SELECT namespace FROM candidates WHERE candidates.id = provenance.candidate_id),
    ''
)
WHERE namespace = '';
"""

_SCHEMA_V3 = """
CREATE TABLE IF NOT EXISTS memory_lifecycle (
    memory_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    scope TEXT NOT NULL,
    state TEXT NOT NULL,
    valid_until INTEGER,
    superseded_by TEXT,
    archived_at INTEGER,
    archive_reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    last_accessed_at INTEGER,
    access_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (memory_id, namespace)
);
CREATE INDEX IF NOT EXISTS idx_memory_lifecycle_namespace_state
    ON memory_lifecycle(namespace, state, updated_at);

CREATE TABLE IF NOT EXISTS memory_versions (
    id TEXT PRIMARY KEY,
    memory_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    scope TEXT NOT NULL,
    version INTEGER NOT NULL,
    operation TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    reason TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT '',
    recorded_at INTEGER NOT NULL,
    UNIQUE (memory_id, namespace, version)
);
CREATE INDEX IF NOT EXISTS idx_memory_versions_memory
    ON memory_versions(memory_id, namespace, version);

CREATE TABLE IF NOT EXISTS memory_tombstones (
    memory_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    scope TEXT NOT NULL,
    deleted_at INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (memory_id, namespace)
);

CREATE TABLE IF NOT EXISTS memory_embeddings (
    memory_id TEXT NOT NULL,
    namespace TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    dimension INTEGER NOT NULL,
    content_hash TEXT NOT NULL,
    vector BLOB NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (memory_id, namespace, provider, model)
);
CREATE INDEX IF NOT EXISTS idx_memory_embeddings_profile
    ON memory_embeddings(namespace, provider, model, dimension);

CREATE TABLE IF NOT EXISTS memory_index_meta (
    name TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
    memory_id UNINDEXED,
    namespace UNINDEXED,
    content_hash UNINDEXED,
    search_text,
    tags,
    kind,
    tokenize = 'unicode61'
);
"""


class DurableDatabase:
    """一个 Durable SQLite 数据库。"""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()

    @property
    def path(self) -> Path:
        return self._path

    def initialize(self) -> None:
        """创建目录与 Schema；数据库版本高于当前代码时拒绝打开。"""
        parent = self._path.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            os.chmod(parent, 0o700)
        except OSError as exc:
            raise DurableStorageError(f"无法创建 Durable 数据库目录 {parent}: {exc}") from exc
        try:
            connection = sqlite3.connect(self._path, timeout=5.0, isolation_level=None)
        except sqlite3.Error as exc:
            raise DurableStorageError(f"无法打开 Durable 数据库 {self._path}: {exc}") from exc
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            version = _user_version(connection)
            if version > SCHEMA_VERSION:
                raise DurableStorageError(
                    f"Durable 数据库版本 {version} 高于当前支持的 {SCHEMA_VERSION}，"
                    "请升级 braid-durable 后再打开"
                )
            if version < 1:
                _apply_script(connection, _SCHEMA_V1, version=1)
                version = 1
            if version < 2:
                statements = [_BACKFILL_PROVENANCE_NAMESPACE, _MIGRATION_V2_STATEMENTS]
                if not _has_column(connection, "provenance", "namespace"):
                    statements.insert(
                        0,
                        "ALTER TABLE provenance ADD COLUMN namespace TEXT NOT NULL DEFAULT '';",
                    )
                _apply_script(connection, "\n".join(statements), version=2)
                version = 2
            if version < 3:
                _apply_script(connection, _SCHEMA_V3, version=3)
        except sqlite3.Error as exc:
            raise DurableStorageError(f"初始化 Durable 数据库失败 {self._path}: {exc}") from exc
        finally:
            connection.close()
        self._harden_permissions()

    @contextmanager
    def connect(self, *, immediate: bool = False) -> Generator[sqlite3.Connection]:
        """打开一个连接。``immediate=True`` 时开启写事务。"""
        try:
            connection = sqlite3.connect(self._path, timeout=5.0, isolation_level=None)
        except sqlite3.Error as exc:
            raise DurableStorageError(f"无法打开 Durable 数据库 {self._path}: {exc}") from exc
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            if immediate:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            if immediate:
                connection.commit()
        except sqlite3.Error as exc:
            if immediate:
                connection.rollback()
            raise DurableStorageError(f"Durable 数据库操作失败 {self._path}: {exc}") from exc
        except BaseException:
            if immediate:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _harden_permissions(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            path = self._path.with_name(self._path.name + suffix)
            if path.exists():
                try:
                    os.chmod(path, 0o600)
                except OSError as exc:
                    raise DurableStorageError(f"无法设置数据库文件权限 {path}: {exc}") from exc


def _user_version(connection: sqlite3.Connection) -> int:
    row = connection.execute("PRAGMA user_version").fetchone()
    if row is None:
        return 0
    value = row[0]
    if not isinstance(value, int):
        raise DurableStorageError("PRAGMA user_version 返回了非整数值")
    return value


def _has_column(connection: sqlite3.Connection, table: str, column: str) -> bool:
    rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row[1] == column for row in rows)


def _apply_script(connection: sqlite3.Connection, script: str, *, version: int) -> None:
    """在一个事务里执行建表或迁移脚本，并写入版本号。

    脚本自身用 ``IF NOT EXISTS`` 与列检查保持幂等，事务保证中途失败时不会留下
    半升级的 Schema。
    """
    connection.executescript(
        f"BEGIN IMMEDIATE;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;"
    )
