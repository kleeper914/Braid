"""自动提取、自动整合、任务状态与循环防护。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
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
    AgentIdentity,
    AutomationPolicy,
    Conversation,
    DurableMemoryManager,
    ExtractionError,
    ExtractionRequest,
    ExtractionResponse,
    MemoryAccessDeniedError,
)


def enabled_policy(**overrides: object) -> AutomationPolicy:
    values: dict[str, object] = {
        "enabled": True,
        "event_triggers": ("manual", "agent_end"),
        "allowed_scopes": ("project", "session"),
        "min_turns": 1,
        "min_chars": 1,
        "max_chain_depth": 3,
    }
    values.update(overrides)
    return AutomationPolicy(**values)  # pyright: ignore[reportArgumentType]


def build(
    tmp_path: Path,
    *,
    policy: AutomationPolicy,
    conversation_loader: Callable[[str], Conversation | None] | None = None,
    extractor: FixedExtractor | None = None,
) -> tuple[StepClock, InMemoryRepository, FixedExtractor, DurableMemoryManager]:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    selected_extractor = (
        FixedExtractor(
            response(
                candidate(
                    "项目使用 uv 管理依赖",
                    quote="项目使用 uv 管理依赖",
                )
            )
        )
        if extractor is None
        else extractor
    )
    memory_manager = manager(
        tmp_path / "memory.db",
        repository,
        selected_extractor,
        automation_policy=policy,
        conversation_loader=conversation_loader,
    )
    return clock, repository, selected_extractor, memory_manager


class BlockingExtractor(FixedExtractor):
    """在测试控制下暂停提取，用来验证运行中的任务可以取消。"""

    def __init__(self) -> None:
        super().__init__(response(candidate("项目使用 uv 管理依赖", quote="项目使用 uv 管理依赖")))
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def extract(self, request: ExtractionRequest) -> ExtractionResponse:
        self.started.set()
        await self.release.wait()
        return await super().extract(request)


class FailOnceExtractor(FixedExtractor):
    """第一次提取失败，第二次返回固定候选。"""

    def __init__(self) -> None:
        super().__init__(response(candidate("项目使用 uv 管理依赖", quote="项目使用 uv 管理依赖")))
        self.failures = 1

    async def extract(self, request: ExtractionRequest) -> ExtractionResponse:
        if self.failures:
            self.failures -= 1
            self.requests.append(request)
            raise ExtractionError("提取 Provider 暂时不可用")
        return await super().extract(request)


async def test_disabled_policy_does_not_enqueue(tmp_path: Path) -> None:
    _, _, _, memory_manager = build(tmp_path, policy=AutomationPolicy())
    job = memory_manager.automation.enqueue_extraction(
        AgentIdentity.user(),
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
        trigger="manual",
    )
    assert job is None
    assert memory_manager.automation_status().policy.enabled is False


async def test_extraction_creates_candidate_without_formal_write(tmp_path: Path) -> None:
    _, repository, _, memory_manager = build(tmp_path, policy=enabled_policy())
    job = await memory_manager.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    assert job is not None
    assert job.status == "succeeded"
    assert job.candidate_count == 1
    assert repository.memories == {}
    assert len(memory_manager.list_candidates()) == 1
    queued = memory_manager.automation_history()
    assert any(item.kind == "consolidation" and item.status == "queued" for item in queued)


async def test_extraction_enqueues_curator_for_eligible_candidates(tmp_path: Path) -> None:
    _, _, _, memory_manager = build(tmp_path, policy=enabled_policy())
    job = await memory_manager.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    assert job is not None

    jobs = memory_manager.automation_history()
    consolidations = [item for item in jobs if item.kind == "consolidation"]
    curators = [item for item in jobs if item.kind == "curator"]
    assert len(consolidations) == 1
    assert len(curators) == 1
    assert consolidations[0].parent_job_id == job.id
    assert curators[0].parent_job_id == job.id
    assert consolidations[0].root_id == job.root_id
    assert curators[0].root_id == job.root_id
    assert consolidations[0].depth == 1
    assert curators[0].depth == 1
    assert curators[0].scope == "project"
    event = memory_manager.automation._events.find(  # pyright: ignore[reportPrivateUsage]
        curators[0].event_key
    )
    assert event is not None
    assert event.causation_id == job.id


async def test_duplicate_event_reuses_existing_job(tmp_path: Path) -> None:
    _, _, extractor, memory_manager = build(tmp_path, policy=enabled_policy())
    first = await memory_manager.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    second = await memory_manager.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    assert first is not None and second is not None
    assert first.id == second.id
    assert len(extractor.requests) == 1
    assert len(memory_manager.list_extractions()) == 1


async def test_consolidation_generates_pending_proposal(tmp_path: Path) -> None:
    _, repository, _, memory_manager = build(tmp_path, policy=enabled_policy())
    await memory_manager.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    completed = await memory_manager.automation_run()
    assert len(completed) == 1
    proposals = memory_manager.list_proposals()
    assert len(proposals) == 1
    assert proposals[0].status == "pending"
    assert repository.memories == {}


async def test_explicit_auto_apply_writes_limited_scope_and_operation(
    tmp_path: Path,
) -> None:
    policy = enabled_policy(
        auto_apply=True,
        auto_apply_scopes=("project",),
        auto_apply_kinds=("fact",),
        auto_apply_operations=("add",),
    )
    _, repository, _, memory_manager = build(tmp_path, policy=policy)
    await memory_manager.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    completed = await memory_manager.automation_run()
    assert len(repository.memories) == 1
    proposal = memory_manager.list_proposals()[0]
    assert proposal.status == "applied"
    assert completed[0].applied_count == 1


async def test_pause_stops_automatic_work_and_resume_restores_it(
    tmp_path: Path,
) -> None:
    _, _, _, memory_manager = build(tmp_path, policy=enabled_policy())
    memory_manager.automation_pause()
    assert memory_manager.automation_policy().enabled is False
    assert await memory_manager.automation_run() == ()
    job = memory_manager.automation.enqueue_extraction(
        AgentIdentity.user(),
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
        trigger="manual",
    )
    assert job is None
    memory_manager.automation_resume()
    assert memory_manager.automation_policy().enabled is True


async def test_cancel_prevents_execution(tmp_path: Path) -> None:
    _, _, _, memory_manager = build(tmp_path, policy=enabled_policy())
    job = memory_manager.automation.enqueue_extraction(
        AgentIdentity.user(),
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
        trigger="manual",
    )
    assert job is not None
    cancelled = memory_manager.automation_cancel(job.id)
    assert cancelled.status == "cancelled"
    assert await memory_manager.automation_run() == ()


async def test_failed_job_is_retried_when_source_becomes_available(
    tmp_path: Path,
) -> None:
    available: dict[str, object] = {"conversation": None}

    def loader(_: str) -> Conversation | None:
        value = available["conversation"]
        return value if isinstance(value, Conversation) else None

    _, _, _, memory_manager = build(
        tmp_path,
        policy=enabled_policy(),
        conversation_loader=loader,
    )
    job = memory_manager.automation.enqueue_extraction(
        AgentIdentity.user(),
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
        trigger="manual",
    )
    assert job is not None
    memory_manager.automation._pending.clear()  # pyright: ignore[reportPrivateUsage]
    first = await memory_manager.automation_run()
    assert first[0].status == "failed"
    assert first[0].attempts == 1

    available["conversation"] = conversation("项目使用 uv 管理依赖")
    second = await memory_manager.automation_run()
    assert second[0].status == "succeeded"
    assert second[0].attempts == 2


async def test_transient_extraction_failure_keeps_source_for_retry(tmp_path: Path) -> None:
    extractor = FailOnceExtractor()
    _, _, _, memory_manager = build(
        tmp_path,
        policy=enabled_policy(),
        extractor=extractor,
    )
    first = await memory_manager.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    assert first is not None
    assert first.status == "failed"
    assert first.attempts == 1

    second = await memory_manager.automation_run()
    assert len(second) == 1
    assert second[0].status == "succeeded"
    assert second[0].attempts == 2
    assert len(extractor.requests) == 2


async def test_reenqueue_restores_source_for_existing_failed_job(tmp_path: Path) -> None:
    database = tmp_path / "memory.db"
    clock = StepClock()
    repository = InMemoryRepository(clock)
    failing = manager(
        database,
        repository,
        FailOnceExtractor(),
        automation_policy=enabled_policy(),
    )
    first = await failing.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    assert first is not None and first.status == "failed"

    retrying = manager(
        database,
        repository,
        FixedExtractor(response(candidate("项目使用 uv 管理依赖", quote="项目使用 uv 管理依赖"))),
        automation_policy=enabled_policy(),
    )
    second = await retrying.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    assert second is not None
    assert second.id == first.id
    assert second.status == "succeeded"
    assert second.attempts == 2


async def test_stale_running_job_is_marked_failed(tmp_path: Path) -> None:
    clock, _, _, memory_manager = build(tmp_path, policy=enabled_policy())
    job = memory_manager.automation.enqueue_extraction(
        AgentIdentity.user(),
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
        trigger="manual",
    )
    assert job is not None
    memory_manager.automation._jobs.claim(  # pyright: ignore[reportPrivateUsage]
        job.id,
        now_ms=clock.now_ms(),
    )
    clock.advance(200_000)
    recovered = memory_manager.automation.recover_stale()
    assert len(recovered) == 1
    assert recovered[0].status == "failed"
    assert "心跳超时" in recovered[0].error


async def test_automation_chain_depth_stops_loop(tmp_path: Path) -> None:
    _, _, _, memory_manager = build(
        tmp_path,
        policy=enabled_policy(max_chain_depth=1),
    )
    curator = AgentIdentity.curator("cur-1", scopes=("project",))
    job = memory_manager.automation.enqueue_consolidation(
        curator,
        scope="project",
        trigger="maintenance",
        origin="automation",
        depth=1,
    )
    assert job is None


async def test_allowed_kinds_keep_disallowed_candidates_out_of_automation(
    tmp_path: Path,
) -> None:
    policy = enabled_policy(allowed_kinds=("decision",))
    _, _, _, memory_manager = build(tmp_path, policy=policy)
    job = await memory_manager.automation_extract(
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    assert job is not None
    assert job.status == "partially_succeeded"
    assert len(memory_manager.list_candidates(status="pending")) == 1
    assert await memory_manager.automation_run() == ()


async def test_same_candidate_set_is_deduplicated_regardless_of_order(
    tmp_path: Path,
) -> None:
    policy = enabled_policy(consolidation_enabled=False)
    _, _, extractor, memory_manager = build(tmp_path, policy=policy)
    extractor.draft = candidate("项目使用 uv 管理依赖", quote="项目使用 uv 管理依赖")
    outcome = await memory_manager.extract(
        conversation("项目使用 uv 管理依赖"),
        scope="project",
    )
    candidate_id = outcome.candidates[0].id
    first = memory_manager.automation.enqueue_consolidation(
        AgentIdentity.user(),
        scope="project",
        trigger="manual",
        candidate_ids=(candidate_id,),
        force=True,
    )
    second = memory_manager.automation.enqueue_consolidation(
        AgentIdentity.user(),
        scope="project",
        trigger="manual",
        candidate_ids=(candidate_id,),
        force=True,
    )
    assert first is not None and second is not None
    assert first.id == second.id


async def test_all_candidate_consolidation_key_changes_with_new_candidates(
    tmp_path: Path,
) -> None:
    policy = enabled_policy(consolidation_enabled=False)
    _, _, extractor, memory_manager = build(tmp_path, policy=policy)
    await memory_manager.extract(conversation("项目使用 uv 管理依赖"), scope="project")
    first = memory_manager.automation.enqueue_consolidation(
        AgentIdentity.user(),
        scope="project",
        trigger="manual",
        force=True,
    )
    extractor.responses.append(
        response(candidate("项目使用 Ruff 检查格式", quote="项目使用 Ruff 检查格式"))
    )
    await memory_manager.extract(conversation("项目使用 Ruff 检查格式"), scope="project")
    second = memory_manager.automation.enqueue_consolidation(
        AgentIdentity.user(),
        scope="project",
        trigger="manual",
        force=True,
    )
    assert first is not None and second is not None
    assert first.id != second.id


async def test_running_job_is_marked_cancelled_after_cancel_request(tmp_path: Path) -> None:
    extractor = BlockingExtractor()
    _, _, _, memory_manager = build(
        tmp_path,
        policy=enabled_policy(),
        extractor=extractor,
    )
    job = memory_manager.automation.enqueue_extraction(
        AgentIdentity.user(),
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
        trigger="manual",
    )
    assert job is not None
    running = asyncio.create_task(memory_manager.automation_run())
    await extractor.started.wait()
    memory_manager.automation_cancel(job.id)
    extractor.release.set()
    completed = await running
    assert len(completed) == 1
    assert completed[0].status == "cancelled"


async def test_scheduled_curator_job_runs_through_persistent_queue(tmp_path: Path) -> None:
    policy = enabled_policy(event_triggers=("manual", "scheduler"))
    _, repository, _, memory_manager = build(tmp_path, policy=policy)
    repository.seed(content="项目使用 uv 管理依赖")
    job = memory_manager.schedule_curator(scope="project", trigger="manual")
    assert job is not None
    assert job.kind == "curator"
    completed = await memory_manager.automation_run()
    assert len(completed) == 1
    assert completed[0].status == "succeeded"
    report = memory_manager.curator_latest()
    assert report is not None
    assert report.mode == "manual"


async def test_event_curator_jobs_deduplicate_within_interval(tmp_path: Path) -> None:
    clock, _, _, memory_manager = build(tmp_path, policy=enabled_policy())
    first = memory_manager.schedule_curator(scope="project", trigger="agent_end")
    second = memory_manager.schedule_curator(scope="project", trigger="agent_end")
    assert first is not None and second is not None
    assert first.id == second.id

    clock.advance(3_600_000)
    third = memory_manager.schedule_curator(scope="project", trigger="agent_end")
    assert third is not None
    assert third.id != first.id


async def test_scheduled_maintenance_job_runs_through_persistent_queue(
    tmp_path: Path,
) -> None:
    policy = enabled_policy(event_triggers=("manual", "scheduler"))
    _, repository, _, memory_manager = build(tmp_path, policy=policy)
    repository.seed(content="项目使用 uv 管理依赖")
    job = memory_manager.schedule_maintenance(scope="project", trigger="scheduler")
    assert job is not None
    assert job.kind == "maintenance"

    completed = await memory_manager.automation_run()
    assert len(completed) == 1
    assert completed[0].status == "succeeded"


async def test_automatic_consolidation_respects_allowed_kinds(tmp_path: Path) -> None:
    policy = enabled_policy(allowed_kinds=("decision",))
    _, _, _, memory_manager = build(tmp_path, policy=policy)
    await memory_manager.extract(conversation("项目使用 uv 管理依赖"), scope="project")

    job = memory_manager.automation.enqueue_consolidation(
        AgentIdentity.user(),
        scope="project",
        trigger="manual",
        force=True,
    )
    assert job is None


async def test_automation_jobs_are_isolated_between_project_namespaces(
    tmp_path: Path,
) -> None:
    clock = StepClock()
    repository = InMemoryRepository(clock)
    database = tmp_path / "memory.db"
    first = manager(
        database,
        repository,
        FixedExtractor(response(candidate("项目使用 uv 管理依赖"))),
        project_id="project-a",
        automation_policy=enabled_policy(),
    )
    second = manager(
        database,
        repository,
        FixedExtractor(response(candidate("项目使用 Ruff 检查格式"))),
        project_id="project-b",
        automation_policy=enabled_policy(),
    )
    job = first.automation.enqueue_extraction(
        AgentIdentity.user(),
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
        trigger="manual",
    )
    assert job is not None
    assert second.automation_history() == ()
    assert dict(second.automation_status().jobs_by_status)["queued"] == 0
    assert await second.automation_run() == ()
    assert first.automation_history()[0].status == "queued"

    completed = await first.automation_run()
    assert len(completed) == 1
    assert completed[0].status == "succeeded"


async def test_subagent_cannot_run_automation_jobs(tmp_path: Path) -> None:
    _, _, _, memory_manager = build(tmp_path, policy=enabled_policy())
    job = memory_manager.automation.enqueue_extraction(
        AgentIdentity.user(),
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
        trigger="manual",
    )
    assert job is not None
    subagent = AgentIdentity.subagent(
        "sub-1",
        parent_id="main-1",
        session_id=None,
        scopes=("project",),
    )

    with pytest.raises(MemoryAccessDeniedError):
        await memory_manager.automation_run(actor=subagent)
    assert memory_manager.automation_history()[0].status == "queued"


async def test_job_timeout_marks_failed(tmp_path: Path) -> None:
    extractor = BlockingExtractor()
    _, _, _, memory_manager = build(
        tmp_path,
        policy=enabled_policy(timeout_seconds=0.05),
        extractor=extractor,
    )
    job = memory_manager.automation.enqueue_extraction(
        AgentIdentity.user(),
        conversation=conversation("项目使用 uv 管理依赖"),
        scope="project",
        trigger="manual",
    )
    assert job is not None

    completed = await memory_manager.automation_run()
    assert len(completed) == 1
    assert completed[0].status == "failed"
    assert "超过" in completed[0].error
