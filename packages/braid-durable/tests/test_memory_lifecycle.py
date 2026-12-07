"""生命周期：归档、恢复、有效期、版本、维护与永久删除。"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest
from support import FixedExtractor, InMemoryRepository, StepClock, manager

from braid_durable import (
    DurableMemoryManager,
    DurableStateError,
    MemoryDraft,
    RetrievalFilters,
)

DAY = 86_400_000


def build(
    tmp_path: Path, *, now: int = 1_760_000_000_000
) -> tuple[DurableMemoryManager, InMemoryRepository, StepClock]:
    clock = StepClock(now)
    repository = InMemoryRepository(clock)
    durable = manager(tmp_path / "durable" / "memory.db", repository, FixedExtractor())
    return durable, repository, clock


async def test_archive_and_restore(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    item = repository.seed(content="需要归档的记忆")

    archived = await durable.archive(item.id, reason="项目结束")
    assert archived.state == "archived"
    assert item.id not in {hit.memory.id for hit in (await durable.search("归档")).hits}

    restored = await durable.restore(item.id, reason="项目恢复")
    assert restored.state == "active"
    assert item.id in {hit.memory.id for hit in (await durable.search("归档")).hits}


async def test_validity_is_independent_from_importance(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    item = repository.seed(content="有效期记忆", importance=0.9)

    await durable.set_validity(item.id, valid_until=1)
    lifecycle = await durable.get_lifecycle(item.id)
    assert lifecycle.effective_state(1_760_000_000_001) == "expired"
    assert lifecycle.state == "active"
    assert item.importance == 0.9

    await durable.set_validity(item.id, valid_until=1_800_000_000_000)
    lifecycle = await durable.get_lifecycle(item.id)
    assert lifecycle.effective_state(1_760_000_000_001) == "active"


async def test_soft_delete_hides_but_keeps_formal_memory(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    item = repository.seed(content="逻辑删除记忆")

    await durable.soft_delete(item.id, reason="暂时隐藏")

    assert item.id in repository.memories
    assert item.id not in {hit.memory.id for hit in (await durable.search("逻辑删除")).hits}
    historical = await durable.retrieve(
        text="逻辑删除",
        filters=RetrievalFilters(states=("deleted",)),
    )
    assert item.id in {hit.memory.id for hit in historical.hits}


async def test_purge_removes_formal_and_derived_data(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    item = repository.seed(content="永久删除目标")
    await durable.update_memory(item.id, content="永久删除目标更新", reason="测试")

    await durable.purge(item.id, reason="用户要求删除")

    assert item.id not in repository.memories
    assert (await durable.search("永久删除目标")).hits == ()
    path = tmp_path / "durable" / "memory.db"
    with sqlite3.connect(path) as connection:
        for table in ("memory_lifecycle", "memory_versions", "memory_fts", "memory_embeddings"):
            count = connection.execute(
                f"SELECT COUNT(*) FROM {table} WHERE memory_id = ?", (item.id,)
            ).fetchone()
            assert count == (0,)
        tombstone = connection.execute(
            "SELECT COUNT(*) FROM memory_tombstones WHERE memory_id = ?", (item.id,)
        ).fetchone()
        assert tombstone == (1,)


async def test_purge_scrubs_candidate_and_provenance_content(tmp_path: Path) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    from support import candidate, conversation, response

    durable = manager(
        tmp_path / "durable" / "memory.db",
        repository,
        FixedExtractor(response(candidate("敏感记忆内容"))),
    )
    outcome = await durable.extract(conversation("敏感记忆内容"), scope="project")
    proposal = await durable.consolidate(candidate_ids=(outcome.candidates[0].id,))
    execution = await durable.approve_proposal(proposal.proposal.id)
    memory_id = execution.results[0].memory_id
    assert memory_id is not None

    await durable.purge(memory_id, reason="删除敏感内容")

    candidate_record = durable.get_candidate(outcome.candidates[0].id)
    assert candidate_record.content == "[内容已删除]"
    assert candidate_record.evidence == ()
    history = durable.proposal_execution(proposal.proposal.id)
    assert history.results[0].memory_id == memory_id
    with sqlite3.connect(tmp_path / "durable" / "memory.db") as connection:
        quotes = connection.execute(
            "SELECT evidence_quote FROM provenance WHERE memory_id = ?", (memory_id,)
        ).fetchall()
        details = connection.execute(
            "SELECT detail FROM provenance WHERE memory_id = ?", (memory_id,)
        ).fetchall()
    assert all(quote == ("",) for quote in quotes)
    assert all(detail == ("[内容已删除]",) for detail in details)


async def test_rebuild_index_repairs_missing_entries(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    item = repository.seed(content="索引重建目标")
    await durable.search("索引重建目标")

    with sqlite3.connect(tmp_path / "durable" / "memory.db") as connection:
        connection.execute("DELETE FROM memory_fts WHERE memory_id = ?", (item.id,))
        connection.commit()

    status = await durable.index_status()
    project_status = next(item for item in status if item.namespace == "project:project-a")
    assert project_status.missing == 1
    reports = await durable.rebuild_index()
    project_report = next(report for scope, report in reports if scope == "project")
    assert project_report.missing_indexed == 1
    assert item.id in {hit.memory.id for hit in (await durable.search("索引重建目标")).hits}


async def test_external_update_and_delete_do_not_return_stale_content(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    item = repository.seed(content="legacy_script")
    await durable.search("legacy_script")

    repository.memories[item.id] = replace(
        item,
        content="modern_pipeline",
        updated_at=item.updated_at + 1,
    )
    old = await durable.search("legacy_script")
    assert item.id not in {hit.memory.id for hit in old.hits}
    new = await durable.search("modern_pipeline")
    assert item.id in {hit.memory.id for hit in new.hits}

    repository.memories.pop(item.id)
    gone = await durable.search("modern_pipeline")
    assert item.id not in {hit.memory.id for hit in gone.hits}


async def test_maintenance_archives_old_low_value_memory(tmp_path: Path) -> None:
    durable, repository, clock = build(tmp_path)
    item = repository.seed(content="长期未使用低价值记忆", importance=0.1)
    clock.advance(200 * DAY)

    report = await durable.maintenance(apply=False)
    assert item.id in report.archive_candidates
    assert report.archived == ()

    applied = await durable.maintenance(apply=True)
    assert item.id in applied.archived
    lifecycle = await durable.get_lifecycle(item.id)
    assert lifecycle.state == "archived"


async def test_versions_track_each_update_and_show_diff(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    item = repository.seed(content="第一版内容")

    await durable.update_memory(item.id, content="第二版内容", reason="第一次修改")
    await durable.update_memory(item.id, content="第三版内容", reason="第二次修改")

    versions = await durable.memory_versions(item.id)
    assert [version.version for version in versions] == [1, 2]
    assert [version.operation for version in versions] == ["update", "update"]
    assert versions[0].before is not None
    assert versions[0].before.content == "第一版内容"
    assert versions[1].before is not None
    assert versions[1].before.content == "第二版内容"
    assert versions[1].after is not None
    assert versions[1].after.content == "第三版内容"
    assert any("第三版内容" in line for line in versions[1].diff())


async def test_restore_soft_deleted_memory(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    item = repository.seed(content="可恢复的逻辑删除")
    await durable.soft_delete(item.id, reason="暂时隐藏")

    restored = await durable.restore(item.id, reason="重新启用")

    assert restored.state == "active"
    assert item.id in {hit.memory.id for hit in (await durable.search("逻辑删除")).hits}


async def test_superseded_memory_cannot_be_archived_or_restored(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    old = repository.seed(content="旧版本事实")
    await durable.supersede_memory(
        old.id,
        content="新版本事实",
        reason="事实更新",
    )

    with pytest.raises(DurableStateError):
        await durable.archive(old.id, reason="尝试归档")
    with pytest.raises(DurableStateError):
        await durable.restore(old.id)


async def test_supersede_preserves_user_source_at_full_confidence(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    old = await repository.add_memory(
        MemoryDraft(
            content="用户确认的旧事实",
            kind="fact",
            scope="project",
            confidence=1.0,
            source_kind="user",
        )
    )

    _, replacement = await durable.supersede_memory(
        old.id,
        content="用户确认的新事实",
        reason="事实更新",
    )

    assert replacement.source_kind == "user"
    assert replacement.confidence == 1.0


async def test_repeated_purge_is_idempotent(tmp_path: Path) -> None:
    durable, repository, _ = build(tmp_path)
    item = repository.seed(content="重复删除目标")

    await durable.purge(item.id, reason="第一次删除")
    await durable.purge(item.id, reason="再次删除")

    assert item.id not in repository.memories
    assert (await durable.search("重复删除目标")).hits == ()
