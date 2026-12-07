"""自动提取、自动整合与可持久化任务队列。

调度与业务逻辑分开：这里只负责事件去重、任务入队、认领、执行、重试、取消与恢复；
提取和整合复用 :class:`ExtractionService` 与 :class:`ConsolidationService`。默认策略
只生成 Candidate 与 Proposal，自动写入必须由策略显式限定范围、类别与操作。
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Sequence

from braid_durable.access import MemoryAccessService
from braid_durable.approval import ApprovalService
from braid_durable.clock import Clock
from braid_durable.consolidation import ConsolidationService
from braid_durable.errors import (
    DurableError,
    DurableNotFoundError,
    DurableStateError,
    DurableValidationError,
)
from braid_durable.extraction import ExtractionService
from braid_durable.governance import (
    AgentIdentity,
    AuditEvent,
    AutomationEvent,
    AutomationJob,
    AutomationJobKind,
    AutomationPolicy,
    AutomationStatus,
    AutomationTrigger,
    CuratorReport,
    MemoryPermission,
)
from braid_durable.governance_repository import (
    AuditRepository,
    AutomationEventRepository,
    AutomationJobRepository,
    PolicyRepository,
)
from braid_durable.models import (
    ConsolidationProposal,
    Conversation,
    MemoryCandidate,
    MemoryScope,
    new_id,
)

__all__ = ["AutomationService"]

_JOB_PERMISSIONS: dict[AutomationJobKind, MemoryPermission] = {
    "extraction": "contribute",
    "consolidation": "propose",
    "curator": "propose",
    "maintenance": "read",
}


class AutomationService:
    """自动化任务的统一执行入口。"""

    def __init__(
        self,
        *,
        policies: PolicyRepository,
        events: AutomationEventRepository,
        jobs: AutomationJobRepository,
        audit: AuditRepository,
        access: MemoryAccessService,
        extraction: ExtractionService | None,
        consolidation: ConsolidationService,
        approval: ApprovalService,
        clock: Clock,
        default_policy: AutomationPolicy,
        project_id: str,
        scopes: tuple[MemoryScope, ...],
        namespace_for: Callable[[MemoryScope], str],
        conversation_loader: Callable[[str], Conversation | None] | None = None,
        candidate_lister: Callable[[MemoryScope], tuple[MemoryCandidate, ...]] | None = None,
        curator_runner: (
            Callable[[AgentIdentity, str, MemoryScope | None], Awaitable[CuratorReport]] | None
        ) = None,
        maintenance_runner: Callable[[AgentIdentity, MemoryScope | None], Awaitable[object]]
        | None = None,
        contribution_sync: (
            Callable[[ConsolidationProposal, dict[str, str] | None], None] | None
        ) = None,
    ) -> None:
        self._policies = policies
        self._events = events
        self._jobs = jobs
        self._audit = audit
        self._access = access
        self._extraction = extraction
        self._consolidation = consolidation
        self._approval = approval
        self._clock = clock
        self._default_policy = default_policy
        self._project_id = project_id
        self._scopes = scopes
        self._namespace_for = namespace_for
        self._conversation_loader = conversation_loader
        self._candidate_lister = candidate_lister
        self._curator_runner = curator_runner
        self._maintenance_runner = maintenance_runner
        self._contribution_sync = contribution_sync
        self._pending: dict[str, Conversation] = {}

    # ---------------------------------------------------------------- 策略

    def policy(self) -> AutomationPolicy:
        loaded = self._policies.load()
        return self._default_policy if loaded is None else loaded[0]

    def policy_actor(self) -> str:
        loaded = self._policies.load()
        return "default" if loaded is None else loaded[2]

    def save_policy(self, actor: AgentIdentity, policy: AutomationPolicy) -> AutomationPolicy:
        self._access.require(actor, "manage", scope="user", action="save-policy")
        current = self.policy()
        payload = policy.to_payload()
        payload["version"] = max(current.version + 1, policy.version)
        stored = AutomationPolicy.from_payload(payload)
        now = self._clock.now_ms()
        self._policies.save(stored, actor_id=actor.id, now_ms=now)
        self._audit.record(
            AuditEvent(
                id=new_id("audit"),
                actor_id=actor.id,
                actor_kind=actor.kind,
                action="save-policy",
                target_type="automation-policy",
                target_id=str(stored.version),
                scope="user",
                permission="manage",
                outcome="updated",
                detail=f"enabled={stored.enabled} auto_apply={stored.auto_apply}",
                created_at=now,
                namespace="user",
            )
        )
        return stored

    def pause(self, actor: AgentIdentity) -> AutomationPolicy:
        return self.save_policy(actor, self._with_enabled(self.policy(), False))

    def resume(self, actor: AgentIdentity) -> AutomationPolicy:
        return self.save_policy(actor, self._with_enabled(self.policy(), True))

    # ---------------------------------------------------------------- 事件

    def enqueue_extraction(
        self,
        actor: AgentIdentity,
        *,
        conversation: Conversation,
        scope: MemoryScope,
        trigger: AutomationTrigger,
        force: bool = False,
        origin: str = "agent",
    ) -> AutomationJob | None:
        if scope not in self._scopes:
            raise DurableValidationError(f"当前 Manager 不能访问 {scope} 范围")
        policy = self.policy()
        if not force:
            if not policy.enabled or not policy.extraction_enabled:
                return None
            if not policy.trigger_enabled(trigger):
                return None
            if not policy.scope_allowed(scope):
                return None
            if (
                len(conversation.turns) < policy.min_turns
                or conversation.total_chars < policy.min_chars
            ):
                return None
        self._require_automation_actor(
            actor,
            "contribute",
            scope=scope,
            action="automation-extract",
        )
        event_key = (
            f"extract:{self._namespace_for(scope)}:"
            f"{conversation.conversation_id}:{conversation.digest()}"
        )
        existing = self._jobs.find_by_event("extraction", event_key)
        if existing is not None:
            if existing.status in ("queued", "failed"):
                self._pending[existing.event_key] = conversation
            return existing
        event = self._record_event(
            actor,
            kind="extraction",
            event_key=event_key,
            scope=scope,
            origin=origin,
            detail=f"trigger={trigger}",
        )
        job = self._create_job(
            kind="extraction",
            event=event,
            trigger=trigger,
            actor=actor,
            scope=scope,
            source_ref=conversation.conversation_id,
            source_digest=conversation.digest(),
            policy=policy,
            parent_job_id=None,
            depth=0,
        )
        self._pending[job.event_key] = conversation
        return job

    def enqueue_consolidation(
        self,
        actor: AgentIdentity,
        *,
        scope: MemoryScope,
        trigger: AutomationTrigger,
        candidate_ids: Sequence[str] | None = None,
        force: bool = False,
        parent_job_id: str | None = None,
        depth: int = 0,
        origin: str = "agent",
    ) -> AutomationJob | None:
        if scope not in self._scopes:
            raise DurableValidationError(f"当前 Manager 不能访问 {scope} 范围")
        policy = self.policy()
        if not force:
            if not policy.enabled or not policy.consolidation_enabled:
                return None
            if origin not in ("automation", "curator") and not policy.trigger_enabled(trigger):
                return None
            if not policy.scope_allowed(scope):
                return None
            if origin in ("automation", "curator") and depth >= policy.max_chain_depth:
                return None
        self._require_automation_actor(
            actor,
            "propose",
            scope=scope,
            action="automation-consolidate",
        )
        ids = () if candidate_ids is None else tuple(sorted(set(candidate_ids)))
        if not ids and self._candidate_lister is not None:
            eligible = tuple(
                candidate.id
                for candidate in self._candidate_lister(scope)
                if policy.kind_allowed(candidate.kind)
            )[: policy.max_candidates]
            if eligible:
                ids = tuple(sorted(set(eligible)))
            else:
                return None
        source_ref = ",".join(ids) if ids else "all"
        digest_source = source_ref if ids else f"all:{','.join(ids)}"
        digest = hashlib.sha256(digest_source.encode()).hexdigest()
        event_key = f"consolidate:{self._namespace_for(scope)}:{digest}"
        existing = self._jobs.find_by_event("consolidation", event_key)
        if existing is not None:
            return existing
        event = self._record_event(
            actor,
            kind="consolidation",
            event_key=event_key,
            scope=scope,
            origin=origin,
            detail=f"trigger={trigger}",
            parent_job_id=parent_job_id,
            depth=depth,
        )
        return self._create_job(
            kind="consolidation",
            event=event,
            trigger=trigger,
            actor=actor,
            scope=scope,
            source_ref=source_ref,
            source_digest=digest,
            policy=policy,
            parent_job_id=parent_job_id,
            depth=depth,
        )

    # ---------------------------------------------------------------- 执行

    async def run_extraction_now(
        self,
        actor: AgentIdentity,
        *,
        conversation: Conversation,
        scope: MemoryScope,
        trigger: AutomationTrigger,
        force: bool = False,
        origin: str = "agent",
    ) -> AutomationJob | None:
        job = self.enqueue_extraction(
            actor,
            conversation=conversation,
            scope=scope,
            trigger=trigger,
            force=force,
            origin=origin,
        )
        if job is None:
            return None
        if job.status in ("succeeded", "partially_succeeded"):
            return job
        return await self._run_job(job, actor)

    async def run_consolidation_now(
        self,
        actor: AgentIdentity,
        *,
        scope: MemoryScope,
        trigger: AutomationTrigger,
        candidate_ids: Sequence[str] | None = None,
        force: bool = False,
    ) -> AutomationJob | None:
        job = self.enqueue_consolidation(
            actor,
            scope=scope,
            trigger=trigger,
            candidate_ids=candidate_ids,
            force=force,
        )
        if job is None:
            return None
        if job.status in ("succeeded", "partially_succeeded"):
            return job
        return await self._run_job(job, actor)

    async def run_once(
        self,
        *,
        actor: AgentIdentity | None = None,
        limit: int | None = None,
    ) -> tuple[AutomationJob, ...]:
        policy = self.policy()
        if not policy.enabled:
            return ()
        runner = actor if actor is not None else AgentIdentity.user()
        namespaces = self._job_namespaces()
        self.recover_stale(namespaces=namespaces)
        running = len(self._jobs.list(namespaces=namespaces, status="running", limit=1_000))
        slots = max(0, policy.max_concurrent_jobs - running)
        if slots == 0:
            return ()
        requested = (
            policy.max_jobs_per_run if limit is None else min(limit, policy.max_jobs_per_run)
        )
        claimable = self._jobs.claimable(
            namespaces=namespaces,
            limit=min(slots, requested),
        )
        completed: list[AutomationJob] = []
        for job in claimable:
            if self._should_stop(job):
                continue
            try:
                completed.append(await self._run_job(job, runner))
            except DurableStateError:
                # 另一个执行者先完成了条件认领，跳过这一条，继续处理后续任务。
                continue
        return tuple(completed)

    def recover_stale(
        self, *, namespaces: Sequence[str] | None = None
    ) -> tuple[AutomationJob, ...]:
        """把心跳超时的运行中任务标记为失败；尝试次数未用尽时可以再次认领。"""
        policy = self.policy()
        now = self._clock.now_ms()
        timeout_ms = int(policy.timeout_seconds * 1000)
        recovered: list[AutomationJob] = []
        selected = self._job_namespaces() if namespaces is None else tuple(namespaces)
        for job in self._jobs.list(namespaces=selected, status="running", limit=1_000):
            heartbeat = job.heartbeat_at if job.heartbeat_at is not None else job.started_at
            if heartbeat is None or now - heartbeat <= timeout_ms:
                continue
            recovered.append(
                self._jobs.complete(
                    job.id,
                    status="failed",
                    now_ms=now,
                    result_summary="",
                    error="任务心跳超时，已标记为失败",
                )
            )
        return tuple(recovered)

    def cancel(self, actor: AgentIdentity, job_id: str) -> AutomationJob:
        job = self._jobs.get(job_id)
        if job.namespace not in self._job_namespaces():
            raise DurableNotFoundError(f"没有找到自动化任务 {job_id!r}")
        self._access.require(actor, "manage", scope=job.scope, action="cancel-job")
        now = self._clock.now_ms()
        cancelled = self._jobs.request_cancel(job_id, now_ms=now)
        self._audit.record(
            AuditEvent(
                id=new_id("audit"),
                actor_id=actor.id,
                actor_kind=actor.kind,
                action="cancel-job",
                target_type="automation-job",
                target_id=job_id,
                scope=job.scope,
                permission="manage",
                outcome="cancelled",
                detail="",
                created_at=now,
                namespace=job.namespace,
            )
        )
        return cancelled

    def enqueue_curator(
        self,
        actor: AgentIdentity,
        *,
        scope: MemoryScope,
        trigger: AutomationTrigger = "scheduler",
        force: bool = False,
        parent_job_id: str | None = None,
        depth: int = 0,
        origin: str = "system",
    ) -> AutomationJob | None:
        """把一次 Curator 检查放入持久化任务队列。

        定时模式按 ``curator_min_interval_seconds`` 划分去重窗口，同一窗口内重复触发
        只保留一个任务。手动触发使用独立时间键，允许用户显式重复执行。
        """
        if scope not in self._scopes:
            raise DurableValidationError(f"当前 Manager 不能访问 {scope} 范围")
        policy = self.policy()
        if not force:
            if not policy.enabled or not policy.curator_enabled:
                return None
            if not policy.scope_allowed(scope):
                return None
            if origin not in ("automation", "curator") and not policy.trigger_enabled(trigger):
                return None
            if origin in ("automation", "curator") and depth >= policy.max_chain_depth:
                return None
        self._require_automation_actor(
            actor,
            "propose",
            scope=scope,
            action="automation-curator",
        )
        now = self._clock.now_ms()
        interval_ms = policy.curator_min_interval_seconds * 1000
        bucket = str(now // interval_ms) if trigger != "manual" and interval_ms > 0 else str(now)
        event_key = f"curator:{self._namespace_for(scope)}:{bucket}"
        existing = self._jobs.find_by_event("curator", event_key)
        if existing is not None:
            return existing
        event = self._record_event(
            actor,
            kind="curator",
            event_key=event_key,
            scope=scope,
            origin=origin,
            detail=f"trigger={trigger}",
            parent_job_id=parent_job_id,
            depth=depth,
        )
        return self._create_job(
            kind="curator",
            event=event,
            trigger=trigger,
            actor=actor,
            scope=scope,
            source_ref=f"curator:{scope}",
            source_digest=event_key,
            policy=policy,
            parent_job_id=parent_job_id,
            depth=depth,
        )

    def enqueue_maintenance(
        self,
        actor: AgentIdentity,
        *,
        scope: MemoryScope,
        trigger: AutomationTrigger = "scheduler",
        force: bool = False,
        parent_job_id: str | None = None,
        depth: int = 0,
        origin: str = "system",
    ) -> AutomationJob | None:
        """把一次生命周期维护检查放入持久化任务队列。"""
        if scope not in self._scopes:
            raise DurableValidationError(f"当前 Manager 不能访问 {scope} 范围")
        policy = self.policy()
        if not force:
            if not policy.enabled:
                return None
            if origin not in ("automation", "curator") and not policy.trigger_enabled(trigger):
                return None
            if not policy.scope_allowed(scope):
                return None
            if origin in ("automation", "curator") and depth >= policy.max_chain_depth:
                return None
        self._require_automation_actor(
            actor,
            "read",
            scope=scope,
            action="automation-maintenance",
        )
        now = self._clock.now_ms()
        interval_ms = policy.cooldown_seconds * 1000
        bucket = str(now // interval_ms) if trigger != "manual" and interval_ms > 0 else str(now)
        event_key = f"maintenance:{self._namespace_for(scope)}:{bucket}"
        existing = self._jobs.find_by_event("maintenance", event_key)
        if existing is not None:
            return existing
        event = self._record_event(
            actor,
            kind="maintenance",
            event_key=event_key,
            scope=scope,
            origin=origin,
            detail=f"trigger={trigger}",
            parent_job_id=parent_job_id,
            depth=depth,
        )
        return self._create_job(
            kind="maintenance",
            event=event,
            trigger=trigger,
            actor=actor,
            scope=scope,
            source_ref=f"maintenance:{scope}",
            source_digest=event_key,
            policy=policy,
            parent_job_id=parent_job_id,
            depth=depth,
        )

    def history(
        self,
        *,
        status: str | None = None,
        kind: AutomationJobKind | None = None,
        limit: int = 100,
    ) -> tuple[AutomationJob, ...]:
        return self._jobs.list(
            namespaces=self._job_namespaces(),
            status=status,  # pyright: ignore[reportArgumentType]
            kind=kind,
            limit=limit,
        )

    def status(self) -> AutomationStatus:
        namespaces = self._job_namespaces()
        metrics = self._jobs.metrics(namespaces)
        return AutomationStatus(
            policy=self.policy(),
            jobs_by_status=metrics.jobs_by_status,
            jobs_by_kind=metrics.jobs_by_kind,
            total_attempts=metrics.total_attempts,
            retried_jobs=metrics.retried_jobs,
            average_duration_ms=metrics.average_duration_ms,
            last_finished_at=metrics.last_finished_at,
            recent_jobs=self._jobs.list(namespaces=namespaces, limit=10),
        )

    # ---------------------------------------------------------------- 内部

    async def _run_job(self, job: AutomationJob, actor: AgentIdentity) -> AutomationJob:
        self._access.require(
            actor,
            _JOB_PERMISSIONS[job.kind],
            scope=job.scope,
            action="automation-run",
        )
        now = self._clock.now_ms()
        claimed = self._jobs.claim(job.id, now_ms=now, namespace=job.namespace)
        policy = self.policy()
        if claimed.cancel_requested:
            return self._jobs.complete(
                claimed.id,
                status="cancelled",
                now_ms=now,
                result_summary="",
            )
        try:
            async with asyncio.timeout(policy.timeout_seconds):
                match claimed.kind:
                    case "extraction":
                        result = await self._run_extraction(claimed, policy)
                    case "consolidation":
                        result = await self._run_consolidation(claimed, policy)
                    case "curator":
                        result = await self._run_curator(claimed, policy)
                    case "maintenance":
                        result = await self._run_maintenance(claimed, policy)
            latest = self._jobs.get(claimed.id)
            if latest.cancel_requested and result.status != "cancelled":
                return self._jobs.complete(
                    claimed.id,
                    status="cancelled",
                    now_ms=self._clock.now_ms(),
                    result_summary=result.result_summary,
                    candidate_ids=result.candidate_ids,
                    proposal_ids=result.proposal_ids,
                    candidate_count=result.candidate_count,
                    proposal_count=result.proposal_count,
                    applied_count=result.applied_count,
                    warning_count=result.warning_count,
                )
            return result
        except TimeoutError:
            latest = self._jobs.get(claimed.id)
            if latest.cancel_requested:
                return self._jobs.complete(
                    claimed.id,
                    status="cancelled",
                    now_ms=self._clock.now_ms(),
                    result_summary="",
                )
            return self._jobs.complete(
                claimed.id,
                status="failed",
                now_ms=self._clock.now_ms(),
                result_summary="",
                error=f"任务超过 {policy.timeout_seconds:g} 秒未完成，已终止",
            )
        except DurableError as exc:
            return self._jobs.complete(
                claimed.id,
                status="failed",
                now_ms=self._clock.now_ms(),
                result_summary="",
                error=str(exc),
            )
        except Exception as exc:
            self._jobs.complete(
                claimed.id,
                status="failed",
                now_ms=self._clock.now_ms(),
                result_summary="",
                error=f"{type(exc).__name__}: {exc}",
            )
            raise

    async def _run_extraction(
        self,
        job: AutomationJob,
        policy: AutomationPolicy,
    ) -> AutomationJob:
        if self._extraction is None:
            return self._jobs.complete(
                job.id,
                status="failed",
                now_ms=self._clock.now_ms(),
                result_summary="",
                error="当前 Manager 没有配置 MemoryExtractor",
            )
        conversation = self._pending.get(job.event_key)
        if conversation is None and self._conversation_loader is not None:
            conversation = self._conversation_loader(job.source_ref)
        if conversation is None:
            return self._jobs.complete(
                job.id,
                status="failed",
                now_ms=self._clock.now_ms(),
                result_summary="",
                error=f"提取来源不可用：{job.source_ref}",
            )
        outcome = await self._extraction.run(
            conversation,
            scope=job.scope,
            namespace=self._namespace_for(job.scope),
        )
        eligible = tuple(
            candidate for candidate in outcome.candidates if policy.kind_allowed(candidate.kind)
        )
        skipped = len(outcome.candidates) - len(eligible)
        warnings = len(outcome.warnings) + (1 if skipped else 0)
        if policy.consolidation_enabled and job.depth + 1 < policy.max_chain_depth and eligible:
            actor = AgentIdentity.curator("curator-automation", scopes=(job.scope,))
            self.enqueue_consolidation(
                actor,
                scope=job.scope,
                trigger="maintenance",
                candidate_ids=tuple(candidate.id for candidate in eligible),
                parent_job_id=job.id,
                depth=job.depth + 1,
                origin="automation",
            )
        if policy.curator_enabled and job.depth + 1 < policy.max_chain_depth and eligible:
            curator = AgentIdentity.curator("curator-automation", scopes=(job.scope,))
            self.enqueue_curator(
                curator,
                scope=job.scope,
                trigger=job.trigger,
                parent_job_id=job.id,
                depth=job.depth + 1,
                origin="automation",
            )
        status = "partially_succeeded" if warnings else "succeeded"
        self._pending.pop(job.event_key, None)
        return self._jobs.complete(
            job.id,
            status=status,
            now_ms=self._clock.now_ms(),
            result_summary=f"提取 {outcome.extraction.id}，候选 {len(outcome.candidates)} 条",
            candidate_ids=tuple(candidate.id for candidate in outcome.candidates),
            candidate_count=len(outcome.candidates),
            warning_count=warnings,
        )

    async def _run_consolidation(
        self,
        job: AutomationJob,
        policy: AutomationPolicy,
    ) -> AutomationJob:
        candidate_ids = None
        if job.source_ref != "all":
            candidate_ids = tuple(item for item in job.source_ref.split(",") if item)
        outcome = await self._consolidation.run(
            namespace=self._namespace_for(job.scope),
            scope=job.scope,
            candidate_ids=candidate_ids,
        )
        proposal = outcome.proposal
        applied = 0
        if self._auto_apply_allowed(policy, proposal):
            execution = await self._approval.approve(
                proposal.id,
                reviewer=f"automation:{job.id}",
            )
            applied = sum(1 for result in execution.results if result.status == "applied")
            applied_ids: dict[str, str] = {}
            for result in execution.results:
                if result.memory_id is None:
                    continue
                change = proposal.changes[result.change_index]
                applied_ids[change.candidate_id] = result.memory_id
            if self._contribution_sync is not None:
                self._contribution_sync(execution.proposal, applied_ids)
        return self._jobs.complete(
            job.id,
            status="partially_succeeded" if outcome.warnings else "succeeded",
            now_ms=self._clock.now_ms(),
            result_summary=(
                f"提案 {proposal.id}，变更 {len(proposal.changes)} 项，应用 {applied} 项"
            ),
            proposal_ids=(proposal.id,),
            proposal_count=1,
            applied_count=applied,
            warning_count=len(outcome.warnings),
        )

    async def _run_curator(
        self,
        job: AutomationJob,
        policy: AutomationPolicy,
    ) -> AutomationJob:
        if self._curator_runner is None:
            raise DurableStateError("当前 Manager 没有配置 Curator")
        if not policy.curator_enabled or not policy.scope_allowed(job.scope):
            raise DurableStateError("当前策略不允许执行该 Curator 任务")
        actor = AgentIdentity.curator("curator-automation", scopes=(job.scope,))
        mode = _curator_mode(job.trigger)
        report = await self._curator_runner(actor, mode, job.scope)
        return self._jobs.complete(
            job.id,
            status="succeeded" if report.status == "succeeded" else "failed",
            now_ms=self._clock.now_ms(),
            result_summary=f"Curator 检查 {report.scanned} 条，发现 {len(report.findings)} 项",
            applied_count=report.applied_count,
            error=report.error,
        )

    async def _run_maintenance(
        self,
        job: AutomationJob,
        policy: AutomationPolicy,
    ) -> AutomationJob:
        if self._maintenance_runner is None:
            raise DurableStateError("当前 Manager 没有配置维护任务")
        actor = AgentIdentity.curator("curator-automation", scopes=(job.scope,))
        await self._maintenance_runner(actor, job.scope)
        return self._jobs.complete(
            job.id,
            status="succeeded",
            now_ms=self._clock.now_ms(),
            result_summary="维护检查完成",
        )

    def _auto_apply_allowed(
        self,
        policy: AutomationPolicy,
        proposal: ConsolidationProposal,
    ) -> bool:
        if not policy.auto_apply or proposal.has_conflicts:
            return False
        for change in proposal.changes:
            if change.operation == "conflict":
                return False
            kind = "fact" if change.after is None else change.after.kind
            if not policy.auto_apply_allowed(
                scope=proposal.scope,
                kind=kind,
                operation=change.operation,
            ):
                return False
        return True

    def _record_event(
        self,
        actor: AgentIdentity,
        *,
        kind: str,
        event_key: str,
        scope: MemoryScope,
        origin: str,
        detail: str,
        parent_job_id: str | None = None,
        depth: int = 0,
    ) -> AutomationEvent:
        now = self._clock.now_ms()
        root_id = new_id("evt")
        causation_id: str | None = None
        if parent_job_id is not None:
            parent = self._jobs.get(parent_job_id)
            if parent.namespace != self._namespace_for(scope):
                raise DurableValidationError("父任务不属于当前命名空间")
            root_id = parent.root_id
            causation_id = parent.id
        event = AutomationEvent(
            id=new_id("evt"),
            event_key=event_key,
            kind=kind,
            origin=origin,  # pyright: ignore[reportArgumentType]
            actor_id=actor.id,
            scope=scope,
            root_id=root_id,
            causation_id=causation_id,
            depth=depth,
            created_at=now,
            namespace=self._namespace_for(scope),
            detail=detail,
        )
        return self._events.create(event)

    def _job_namespaces(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self._namespace_for(scope) for scope in self._scopes))

    def _require_automation_actor(
        self,
        actor: AgentIdentity,
        permission: MemoryPermission,
        *,
        scope: MemoryScope,
        action: str,
    ) -> None:
        """后台任务只接受身份基线允许的主体。

        共享授权是短期的跨 Agent 访问凭据，不进入持久化任务。撤销授权之后，
        历史任务不能继续凭授权 id 执行新的自动操作。
        """
        if actor.kind not in ("user", "main", "curator"):
            raise DurableValidationError("自动化任务只接受用户、主 Agent 或 Curator")
        self._access.require(
            actor,
            permission,
            scope=scope,
            action=action,
        )

    def _create_job(
        self,
        *,
        kind: AutomationJobKind,
        event: AutomationEvent,
        trigger: AutomationTrigger,
        actor: AgentIdentity,
        scope: MemoryScope,
        source_ref: str,
        source_digest: str,
        policy: AutomationPolicy,
        parent_job_id: str | None,
        depth: int,
    ) -> AutomationJob:
        now = self._clock.now_ms()
        job = AutomationJob(
            id=new_id("job"),
            kind=kind,
            status="queued",
            trigger=trigger,
            actor_id=actor.id,
            scope=scope,
            namespace=self._namespace_for(scope),
            event_key=event.event_key,
            source_ref=source_ref,
            source_digest=source_digest,
            policy_version=policy.version,
            parent_job_id=parent_job_id,
            root_id=event.root_id,
            depth=depth,
            attempts=0,
            max_attempts=policy.max_attempts,
            created_at=now,
        )
        stored, _ = self._jobs.create(job)
        return stored

    def _should_stop(self, job: AutomationJob) -> bool:
        if job.cancel_requested:
            self._jobs.complete(
                job.id,
                status="cancelled",
                now_ms=self._clock.now_ms(),
                result_summary="",
            )
            return True
        return False

    @staticmethod
    def _with_enabled(policy: AutomationPolicy, enabled: bool) -> AutomationPolicy:
        payload = policy.to_payload()
        payload["enabled"] = enabled
        return AutomationPolicy.from_payload(payload)


def _curator_mode(trigger: AutomationTrigger) -> str:
    if trigger == "maintenance":
        return "maintenance"
    if trigger == "scheduler":
        return "scheduled"
    if trigger == "manual":
        return "manual"
    return "event"
