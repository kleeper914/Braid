"""SQLite：版本管理、文件权限与状态恢复。"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest
from support import (
    FixedExtractor,
    InMemoryRepository,
    StepClock,
    candidate,
    conversation,
    manager,
    response,
)

from braid_durable import (
    SCHEMA_VERSION,
    DurableDatabase,
    DurableStorageError,
)
from braid_durable.storage import _MIGRATION_V2_STATEMENTS, _SCHEMA_V1, _SCHEMA_V3


def test_database_initializes_with_current_schema_and_private_permissions(
    tmp_path: Path,
) -> None:
    path = tmp_path / "agent" / "durable" / "memory.db"
    DurableDatabase(path).initialize()

    assert path.is_file()
    assert os.stat(path).st_mode & 0o777 == 0o600
    with sqlite3.connect(path) as connection:
        version = connection.execute("PRAGMA user_version").fetchone()
    assert version == (SCHEMA_VERSION,)


def test_database_rejects_newer_schema(tmp_path: Path) -> None:
    path = tmp_path / "memory.db"
    DurableDatabase(path).initialize()
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")

    with pytest.raises(DurableStorageError, match="高于当前支持"):
        DurableDatabase(path).initialize()


def test_interrupted_v2_migration_is_completed_on_reopen(tmp_path: Path) -> None:
    path = tmp_path / "memory.db"
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.executescript(_SCHEMA_V1)
        connection.execute("PRAGMA user_version = 1")
        connection.execute("ALTER TABLE provenance ADD COLUMN namespace TEXT NOT NULL DEFAULT ''")
    finally:
        connection.close()

    DurableDatabase(path).initialize()

    with sqlite3.connect(path) as reopened:
        version = reopened.execute("PRAGMA user_version").fetchone()
        columns = {row[1] for row in reopened.execute("PRAGMA table_info(provenance)")}
        tables = {
            row[0]
            for row in reopened.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert version == (SCHEMA_VERSION,)
    assert "namespace" in columns
    assert "extraction_candidates" in tables


def test_v2_database_migrates_to_current_schema(tmp_path: Path) -> None:
    path = tmp_path / "memory.db"
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.executescript(_SCHEMA_V1)
        connection.execute("ALTER TABLE provenance ADD COLUMN namespace TEXT NOT NULL DEFAULT ''")
        connection.executescript(_MIGRATION_V2_STATEMENTS)
        connection.execute("PRAGMA user_version = 2")
    finally:
        connection.close()

    DurableDatabase(path).initialize()

    with sqlite3.connect(path) as reopened:
        version = reopened.execute("PRAGMA user_version").fetchone()
        tables = {
            row[0]
            for row in reopened.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert version == (SCHEMA_VERSION,)
    assert {
        "memory_lifecycle",
        "memory_versions",
        "memory_tombstones",
        "memory_embeddings",
        "memory_index_meta",
        "memory_fts",
    } <= tables


def test_v3_database_migrates_to_governance_schema(tmp_path: Path) -> None:
    path = tmp_path / "memory.db"
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.executescript(_SCHEMA_V1)
        connection.execute("ALTER TABLE provenance ADD COLUMN namespace TEXT NOT NULL DEFAULT ''")
        connection.executescript(_MIGRATION_V2_STATEMENTS)
        connection.executescript(_SCHEMA_V3)
        connection.execute("PRAGMA user_version = 3")
    finally:
        connection.close()

    DurableDatabase(path).initialize()

    with sqlite3.connect(path) as reopened:
        version = reopened.execute("PRAGMA user_version").fetchone()
        tables = {
            row[0]
            for row in reopened.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        job_columns = {
            row[1] for row in reopened.execute("PRAGMA table_info(memory_automation_jobs)")
        }
        governance_columns = {
            table: {row[1] for row in reopened.execute(f"PRAGMA table_info({table})")}
            for table in (
                "memory_grants",
                "memory_contributions",
                "memory_audit",
                "memory_retrieval_usage",
                "memory_curator_runs",
            )
        }
    assert version == (SCHEMA_VERSION,)
    assert {
        "memory_automation_policy",
        "memory_automation_events",
        "memory_automation_jobs",
        "memory_grants",
        "memory_contributions",
        "memory_audit",
        "memory_curator_runs",
        "memory_curator_findings",
        "memory_retrieval_usage",
    } <= tables
    assert "namespace" in job_columns
    assert all("namespace" in columns for columns in governance_columns.values())


async def test_candidate_and_proposal_state_survive_reopen(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    database = tmp_path / "durable" / "memory.db"
    first = manager(database, repository, FixedExtractor(response(candidate("项目使用 uv"))))
    outcome = await first.extract(conversation("项目使用 uv"), scope="project")
    proposal = await first.consolidate(candidate_ids=(outcome.candidates[0].id,))

    reopened = manager(database, repository, FixedExtractor())

    assert reopened.get_candidate(outcome.candidates[0].id).status == "pending"
    assert reopened.get_proposal(proposal.proposal.id).status == "pending"
    assert reopened.proposal_execution(proposal.proposal.id).results[0].status == "pending"
    assert reopened.stats().candidates_by_status == (
        ("pending", 1),
        ("approved", 0),
        ("rejected", 0),
        ("applied", 0),
        ("failed", 0),
    )


async def test_source_unavailable_is_recorded_without_copying_conversation(
    tmp_path: Path,
) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    durable = manager(
        tmp_path / "memory.db",
        repository,
        FixedExtractor(response(candidate("用户偏好中文"))),
    )

    outcome = await durable.extract(
        conversation("用户偏好中文", source_available=False),
        scope="project",
    )
    history = durable.candidate_history(outcome.candidates[0].id)

    assert outcome.extraction.source_available is False
    assert history[0].source_available is False
    assert history[0].evidence_quote == "用户偏好中文"
    assert "用户偏好中文" not in history[0].detail
