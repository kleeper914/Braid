"""``/memory`` 的高级命令：提取、候选、整合、审批与来源查询。

这个模块只在确认 ``braid_durable`` 可导入后加载。它把 REPL 与 TUI 共用的命令
解析、业务调用和文本格式集中在这里，界面只提供 :class:`DurablePresenter`。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from braid_ai.types import AssistantMessage, ToolResultMessage, UserMessage
from braid_ai.wire import content_text
from braid_coding_agent.memory.durable_adapter import build_durable_manager
from braid_coding_agent.memory.durable_support import DURABLE_ACTIONS
from braid_coding_agent.memory.presentation import KIND_LABELS, SCOPE_LABELS
from braid_coding_agent.session.entries import SessionMessageEntry, ms_from_iso
from braid_durable import (
    AGENT_KINDS,
    AUTOMATION_JOB_KINDS,
    AUTOMATION_JOB_STATUSES,
    CANDIDATE_STATUSES,
    MEMORY_KINDS,
    MEMORY_PERMISSIONS,
    MEMORY_SCOPES,
    PROPOSAL_STATUSES,
    AutomationJob,
    AutomationPolicy,
    AutomationStatus,
    CandidateStatus,
    ConsolidationOutcome,
    ConsolidationProposal,
    ContributionRecord,
    Conversation,
    ConversationTurn,
    CuratorReport,
    DurableError,
    DurableMemoryManager,
    DurableStats,
    DurableValidationError,
    EffectiveLifecycleState,
    ExtractionOutcome,
    ExtractionRecord,
    IndexRepairReport,
    IndexStatus,
    LifecycleMaintenanceReport,
    LifecycleRecord,
    MemoryCandidate,
    MemoryGrant,
    MemoryHistory,
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    ProposalExecution,
    ProposalStatus,
    ProposedChange,
    ProvenanceRecord,
    QualityMetrics,
    RetrievalFilters,
    RetrievalHit,
    RetrievalResult,
)

if TYPE_CHECKING:
    from braid_ai.models import Models
    from braid_ai.utils.clock import Clock
    from braid_coding_agent.session.agent_session import AgentSession

__all__ = [
    "DURABLE_ACTIONS",
    "DurableCommandService",
    "DurablePresenter",
    "build_conversation",
    "run_durable_command",
]

_MAX_TURN_CHARS = 4_000
_DEFAULT_LAST_TURNS = 80


class DurablePresenter(Protocol):
    """命令输出接口。REPL 与 TUI 各自实现。"""

    def section(self, title: str) -> None: ...

    def notice(self, text: str) -> None: ...

    def write_line(self, text: str, style: str | None = None) -> None: ...

    def error(self, text: str) -> None: ...

    def markdown(self, text: str) -> None: ...


class DurableCommandService:
    """按当前会话装配 Durable Manager，并暴露命令需要的动作。"""

    def __init__(
        self,
        *,
        session: AgentSession,
        models: Models,
        clock: Clock | None = None,
    ) -> None:
        self._session = session
        self._models = models
        self._clock = clock
        self._manager: DurableMemoryManager | None = None

    @property
    def manager(self) -> DurableMemoryManager:
        if self._manager is None:
            context = self._session.memory
            if context is None:
                raise DurableError("本次运行没有装配 Core Memory")
            self._manager = build_durable_manager(
                context=context,
                models=self._models,
                model=self._session.model,
                clock=self._clock,
            )
        return self._manager

    async def extract(self, scope: MemoryScope, last: int) -> ExtractionOutcome:
        return await self.manager.extract(self.conversation(last), scope=scope)

    def conversation(self, last: int) -> Conversation:
        """把当前活动分支里的标准消息转成 Durable 的会话输入。"""
        return build_conversation(self._session, last)

    def list_extractions(self, scope: MemoryScope | None = None) -> tuple[ExtractionRecord, ...]:
        return self.manager.list_extractions(scope=scope)

    def get_extraction(self, extraction_id: str) -> ExtractionRecord:
        return self.manager.get_extraction(extraction_id)

    def extraction_candidates(self, extraction_id: str) -> tuple[MemoryCandidate, ...]:
        return self.manager.extraction_candidates(extraction_id)

    def list_candidates(
        self,
        *,
        status: CandidateStatus | None = None,
        scope: MemoryScope | None = None,
        limit: int = 100,
    ) -> tuple[MemoryCandidate, ...]:
        return self.manager.list_candidates(status=status, scope=scope, limit=limit)

    def get_candidate(self, candidate_id: str) -> MemoryCandidate:
        return self.manager.get_candidate(candidate_id)

    def candidate_history(self, candidate_id: str) -> tuple[ProvenanceRecord, ...]:
        return self.manager.candidate_history(candidate_id)

    def approve_candidate(self, candidate_id: str) -> MemoryCandidate:
        return self.manager.approve_candidate(candidate_id)

    def reject_candidate(self, candidate_id: str, reason: str) -> MemoryCandidate:
        return self.manager.reject_candidate(candidate_id, reason=reason)

    async def consolidate(
        self, scope: MemoryScope, candidate_ids: Sequence[str] | None
    ) -> ConsolidationOutcome:
        return await self.manager.consolidate(scope=scope, candidate_ids=candidate_ids)

    def list_proposals(
        self,
        *,
        status: ProposalStatus | None = None,
        scope: MemoryScope | None = None,
        limit: int = 100,
    ) -> tuple[ConsolidationProposal, ...]:
        return self.manager.list_proposals(status=status, scope=scope, limit=limit)

    def get_proposal(self, proposal_id: str) -> ConsolidationProposal:
        return self.manager.get_proposal(proposal_id)

    def proposal_execution(self, proposal_id: str) -> ProposalExecution:
        return self.manager.proposal_execution(proposal_id)

    async def approve_proposal(self, proposal_id: str) -> ProposalExecution:
        return await self.manager.approve_proposal(proposal_id)

    def reject_proposal(self, proposal_id: str, reason: str) -> ConsolidationProposal:
        return self.manager.reject_proposal(proposal_id, reason=reason)

    def list_conflicts(self, scope: MemoryScope | None = None) -> tuple[ConsolidationProposal, ...]:
        return self.manager.list_conflicts(scope=scope)

    async def memory_history(self, memory_id: str) -> MemoryHistory:
        return await self.manager.memory_history(memory_id)

    async def search(
        self,
        query: str,
        *,
        scopes: Sequence[MemoryScope] = (),
        kinds: Sequence[MemoryKind] = (),
        tags: Sequence[str] = (),
        limit: int | None = None,
        rerank: bool = False,
        include_archived: bool = False,
        include_expired: bool = False,
        include_superseded: bool = False,
    ) -> RetrievalResult:
        states: list[EffectiveLifecycleState] = ["active"]
        if include_archived:
            states.append("archived")
        if include_expired:
            states.append("expired")
        if include_superseded:
            states.append("superseded")
        filters = RetrievalFilters(
            scopes=tuple(scopes),
            kinds=tuple(kinds),
            tags=tuple(tags),
            states=tuple(states),
        )
        return await self.manager.retrieve(
            text=query,
            filters=filters,
            limit=limit,
            rerank=rerank,
        )

    async def get_memory(self, memory_id: str) -> MemoryRecord:
        return await self.manager.get_memory(memory_id)

    async def update(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        kind: MemoryKind | None = None,
        tags: Sequence[str] | None = None,
        importance: float | None = None,
        confidence: float | None = None,
        reason: str = "用户手动修改",
    ) -> MemoryRecord:
        return await self.manager.update_memory(
            memory_id,
            content=content,
            kind=kind,
            tags=tags,
            importance=importance,
            confidence=confidence,
            reason=reason,
            actor="user",
        )

    async def archive(self, memory_id: str, reason: str) -> LifecycleRecord:
        return await self.manager.archive(memory_id, reason=reason, actor="user")

    async def restore(self, memory_id: str, reason: str = "") -> LifecycleRecord:
        return await self.manager.restore(memory_id, reason=reason, actor="user")

    async def purge(self, memory_id: str, reason: str) -> None:
        await self.manager.purge(memory_id, reason=reason, actor="user")

    async def rebuild_index(self) -> tuple[tuple[MemoryScope, IndexRepairReport], ...]:
        return await self.manager.rebuild_index()

    async def index_status(self) -> tuple[IndexStatus, ...]:
        return await self.manager.index_status()

    async def maintenance(self, *, apply: bool) -> LifecycleMaintenanceReport:
        return await self.manager.maintenance(apply=apply)

    def stats(self, scope: MemoryScope | None = None) -> DurableStats:
        return self.manager.stats(scope=scope)

    def automation_status(self) -> AutomationStatus:
        return self.manager.automation_status()

    async def automation_run(self, limit: int | None = None) -> tuple[AutomationJob, ...]:
        return await self.manager.automation_run(limit=limit)

    def automation_pause(self) -> AutomationPolicy:
        return self.manager.automation_pause()

    def automation_resume(self) -> AutomationPolicy:
        return self.manager.automation_resume()

    def automation_history(
        self,
        *,
        status: str | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> tuple[AutomationJob, ...]:
        return self.manager.automation_history(status=status, kind=kind, limit=limit)

    def automation_cancel(self, job_id: str) -> AutomationJob:
        return self.manager.automation_cancel(job_id)

    def automation_policy(self) -> AutomationPolicy:
        return self.manager.automation_policy()

    def save_automation_policy(self, policy: AutomationPolicy) -> AutomationPolicy:
        return self.manager.save_automation_policy(policy)

    async def curator_run(
        self,
        *,
        scope: MemoryScope | None,
        apply: bool,
        mode: str,
    ) -> CuratorReport:
        return await self.manager.run_curator(
            mode=mode,  # pyright: ignore[reportArgumentType]
            scope=scope,
            apply=apply,
        )

    def curator_status(self) -> CuratorReport | None:
        return self.manager.curator_latest()

    def curator_report(self, run_id: str) -> CuratorReport:
        return self.manager.curator_report(run_id)

    def curator_history(self, limit: int = 20) -> tuple[CuratorReport, ...]:
        return self.manager.curator_history(limit=limit)

    def schedule_curator(self, scope: MemoryScope) -> AutomationJob | None:
        return self.manager.schedule_curator(scope=scope, trigger="manual")

    def sharing_list(
        self,
        *,
        grantee_id: str | None = None,
        include_revoked: bool = False,
    ) -> tuple[MemoryGrant, ...]:
        return self.manager.list_grants(
            grantee_id=grantee_id,
            include_revoked=include_revoked,
        )

    def sharing_grant(
        self,
        *,
        grantee_id: str,
        grantee_kind: str,
        scope: MemoryScope,
        permissions: tuple[str, ...],
        memory_ids: tuple[str, ...] = (),
        expires_at: int | None = None,
    ) -> MemoryGrant:
        return self.manager.grant(
            grantee_id=grantee_id,
            grantee_kind=grantee_kind,
            scope=scope,
            permissions=permissions,  # pyright: ignore[reportArgumentType]
            memory_ids=memory_ids,
            expires_at=expires_at,
        )

    def sharing_revoke(self, grant_id: str, reason: str) -> MemoryGrant:
        return self.manager.revoke_grant(grant_id, reason=reason)

    def sharing_status(
        self,
    ) -> tuple[tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]]:
        return self.manager.sharing_status()

    def list_contributions(
        self,
        *,
        agent_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> tuple[ContributionRecord, ...]:
        return self.manager.list_contributions(
            agent_id=agent_id,
            status=status,
            limit=limit,
        )

    def get_contribution(self, contribution_id: str) -> ContributionRecord:
        return self.manager.get_contribution(contribution_id)

    async def quality_metrics(self) -> QualityMetrics:
        return await self.manager.quality_metrics()


async def run_durable_command(
    service: DurableCommandService,
    action: str,
    args: str,
    presenter: DurablePresenter,
) -> None:
    """执行一条高级记忆命令，把可预期的 Durable 错误转成界面提示。"""
    try:
        await _dispatch(service, action, args.strip(), presenter)
    except DurableError as exc:
        presenter.error(str(exc))


async def _dispatch(
    service: DurableCommandService,
    action: str,
    args: str,
    presenter: DurablePresenter,
) -> None:
    match action:
        case "extract":
            scope, last = parse_extract_args(args)
            outcome = await service.extract(scope, last)
            _present_extraction(outcome, presenter)
        case "extractions":
            scope = parse_scope(args)
            records = service.list_extractions(scope)
            presenter.section(f"提取记录（{len(records)} 条）：")
            if not records:
                presenter.notice("没有提取记录")
            for record in records:
                presenter.write_line(
                    f"{record.id} [{SCOPE_LABELS[record.scope]}] "
                    f"{record.candidate_count} 条候选 · {_time(record.created_at)}"
                )
        case "extraction":
            extraction = service.get_extraction(parse_id(args, "ext-"))
            candidates = service.extraction_candidates(extraction.id)
            presenter.section(f"提取 {extraction.id}：")
            presenter.write_line(
                f"范围：{SCOPE_LABELS[extraction.scope]} · 会话：{extraction.conversation_id}"
            )
            presenter.write_line(
                f"提取器：{extraction.extractor} · 来源可用："
                f"{'是' if extraction.source_available else '否'}"
            )
            presenter.write_line(f"候选：{len(candidates)} 条")
            for candidate in candidates:
                presenter.write_line(_candidate_line(candidate))
            for warning in extraction.warnings:
                presenter.notice(f"警告：{warning}")
        case "candidates":
            status, scope, limit = parse_candidate_list_args(args)
            candidates = service.list_candidates(status=status, scope=scope, limit=limit)
            presenter.section(f"候选记忆（{len(candidates)} 条）：")
            if not candidates:
                presenter.notice("没有候选记忆")
            for candidate in candidates:
                presenter.write_line(_candidate_line(candidate))
        case "candidate":
            candidate = service.get_candidate(parse_id(args, "cand-"))
            history = service.candidate_history(candidate.id)
            presenter.section(f"候选 {candidate.id}：")
            for line in _candidate_detail(candidate):
                presenter.write_line(line)
            _present_provenance(history, presenter)
        case "approve":
            target = parse_id(args, "")
            if target.startswith("cand-"):
                candidate = service.approve_candidate(target)
                presenter.notice(f"已批准候选 {candidate.id}，下一步可执行 /memory consolidate")
                return
            if target.startswith("prop-"):
                execution = await service.approve_proposal(target)
                _present_execution(execution, presenter)
                return
            raise DurableValidationError("用法：/memory approve <cand-id|prop-id>")
        case "reject":
            target, reason = parse_reject_args(args)
            if target.startswith("cand-"):
                candidate = service.reject_candidate(target, reason)
                presenter.notice(f"已拒绝候选 {candidate.id}")
                return
            if target.startswith("prop-"):
                proposal = service.reject_proposal(target, reason)
                presenter.notice(f"已拒绝提案 {proposal.id}")
                return
            raise DurableValidationError("用法：/memory reject <cand-id|prop-id> <原因>")
        case "consolidate":
            scope, candidate_ids = parse_consolidate_args(args)
            outcome = await service.consolidate(scope, candidate_ids)
            _present_proposal(outcome.proposal, presenter)
            for warning in outcome.warnings:
                presenter.notice(f"警告：{warning}")
        case "proposals":
            status, scope, limit = parse_proposal_list_args(args)
            proposals = service.list_proposals(status=status, scope=scope, limit=limit)
            presenter.section(f"整合提案（{len(proposals)} 条）：")
            if not proposals:
                presenter.notice("没有整合提案")
            for proposal in proposals:
                presenter.write_line(_proposal_line(proposal))
        case "proposal":
            proposal_id = parse_id(args, "prop-")
            proposal = service.get_proposal(proposal_id)
            execution = service.proposal_execution(proposal_id)
            _present_proposal(proposal, presenter)
            _present_execution(execution, presenter)
        case "conflicts":
            scope = parse_scope(args)
            conflicts = service.list_conflicts(scope)
            presenter.section(f"冲突提案（{len(conflicts)} 条）：")
            if not conflicts:
                presenter.notice("没有待处理的冲突提案")
            for proposal in conflicts:
                presenter.write_line(_proposal_line(proposal))
        case "history":
            target = parse_id(args, "")
            if target.startswith("cand-"):
                candidate = service.get_candidate(target)
                presenter.section(f"候选 {candidate.id} 的来源：")
                _present_provenance(service.candidate_history(candidate.id), presenter)
                return
            if target.startswith("prop-"):
                proposal = service.get_proposal(target)
                _present_proposal(proposal, presenter)
                _present_execution(service.proposal_execution(proposal.id), presenter)
                return
            history = await service.memory_history(target)
            _present_memory_history(history, presenter)
        case "search":
            parsed = parse_search_args(args)
            result = await service.search(
                parsed.query,
                scopes=parsed.scopes,
                kinds=parsed.kinds,
                tags=parsed.tags,
                limit=parsed.limit,
                rerank=parsed.rerank,
                include_archived=parsed.include_archived,
                include_expired=parsed.include_expired,
                include_superseded=parsed.include_superseded,
            )
            _present_retrieval(result, parsed.query, presenter)
        case "archive":
            memory_id, reason = parse_lifecycle_args(args, "用户手动归档")
            lifecycle = await service.archive(memory_id, reason)
            presenter.notice(f"已归档记忆 {memory_id}（状态 {lifecycle.state}）")
        case "restore":
            memory_id, reason = parse_lifecycle_args(args, "用户手动恢复")
            lifecycle = await service.restore(memory_id, reason)
            presenter.notice(f"已恢复记忆 {memory_id}（状态 {lifecycle.state}）")
        case "rebuild-index":
            if args:
                raise DurableValidationError("用法：/memory rebuild-index")
            reports = await service.rebuild_index()
            _present_rebuild(reports, presenter)
        case "maintenance":
            apply = parse_maintenance_args(args)
            report = await service.maintenance(apply=apply)
            _present_maintenance(report, apply, presenter)
        case "stats":
            scope = parse_scope(args)
            _present_stats(service.stats(scope), presenter)
        case "quality":
            _require_no_args(args, "/memory quality")
            _present_quality(await service.quality_metrics(), presenter)
        case "automation":
            await _dispatch_automation(service, args, presenter)
        case "curator":
            await _dispatch_curator(service, args, presenter)
        case "policy":
            _dispatch_policy(service, args, presenter)
        case "sharing":
            _dispatch_sharing(service, args, presenter)
        case "contributions":
            _dispatch_contributions(service, args, presenter)
        case _:
            raise DurableValidationError(f"未知的高级记忆命令：{action}")


async def _dispatch_automation(
    service: DurableCommandService,
    args: str,
    presenter: DurablePresenter,
) -> None:
    tokens = args.split()
    if not tokens:
        raise DurableValidationError(
            "用法：/memory automation status|run|pause|resume|history|cancel"
        )
    command, rest = tokens[0], tokens[1:]
    match command:
        case "status":
            _require_no_args(rest, "/memory automation status")
            _present_automation_status(service.automation_status(), presenter)
        case "run":
            limit = _parse_limit(rest, "/memory automation run [--limit N]")
            jobs = await service.automation_run(limit)
            presenter.section(f"自动化执行（{len(jobs)} 个任务）：")
            if not jobs:
                presenter.notice("没有可执行的任务")
            for job in jobs:
                presenter.write_line(_automation_job_line(job))
        case "pause":
            _require_no_args(rest, "/memory automation pause")
            policy = service.automation_pause()
            presenter.notice(f"自动化已暂停（策略版本 {policy.version}）")
        case "resume":
            _require_no_args(rest, "/memory automation resume")
            policy = service.automation_resume()
            presenter.notice(f"自动化已恢复（策略版本 {policy.version}）")
        case "history":
            status: str | None = None
            kind: str | None = None
            limit = 100
            index = 0
            while index < len(rest):
                token = rest[index]
                if token in ("--status", "--kind", "--limit") and index + 1 < len(rest):
                    value = rest[index + 1]
                    if token == "--status":
                        if value not in AUTOMATION_JOB_STATUSES:
                            raise DurableValidationError(f"未知的任务状态：{value}")
                        status = value
                    elif token == "--kind":
                        if value not in AUTOMATION_JOB_KINDS:
                            raise DurableValidationError(f"未知的任务类型：{value}")
                        kind = value
                    else:
                        limit = _positive_int(value, "--limit")
                    index += 2
                    continue
                raise DurableValidationError(
                    "用法：/memory automation history [--status S] [--kind K] [--limit N]"
                )
            jobs = service.automation_history(status=status, kind=kind, limit=limit)
            presenter.section(f"自动化任务（{len(jobs)} 条）：")
            if not jobs:
                presenter.notice("没有自动化任务")
            for job in jobs:
                presenter.write_line(_automation_job_line(job))
        case "cancel":
            if len(rest) != 1 or not rest[0].startswith("job-"):
                raise DurableValidationError("用法：/memory automation cancel <job-id>")
            job = service.automation_cancel(rest[0])
            presenter.notice(f"任务 {job.id} 状态：{job.status}")
        case _:
            raise DurableValidationError(f"未知的 automation 子命令：{command}")


async def _dispatch_curator(
    service: DurableCommandService,
    args: str,
    presenter: DurablePresenter,
) -> None:
    tokens = args.split()
    if not tokens:
        raise DurableValidationError("用法：/memory curator run|status|report|history|schedule")
    command, rest = tokens[0], tokens[1:]
    match command:
        case "run":
            scope: MemoryScope | None = None
            apply = False
            mode = "manual"
            index = 0
            while index < len(rest):
                token = rest[index]
                if token in MEMORY_SCOPES:
                    scope = _scope(token)
                    index += 1
                    continue
                if token == "--apply":
                    apply = True
                    index += 1
                    continue
                if token == "--mode" and index + 1 < len(rest):
                    mode = rest[index + 1]
                    if mode not in ("manual", "event", "scheduled", "maintenance"):
                        raise DurableValidationError(f"未知的 Curator 模式：{mode}")
                    index += 2
                    continue
                raise DurableValidationError(
                    "用法：/memory curator run [范围] [--apply] [--mode M]"
                )
            report = await service.curator_run(scope=scope, apply=apply, mode=mode)
            _present_curator_report(report, presenter)
        case "status":
            _require_no_args(rest, "/memory curator status")
            report = service.curator_status()
            if report is None:
                presenter.notice("还没有 Curator 运行记录")
                return
            _present_curator_report(report, presenter)
        case "report":
            if len(rest) != 1 or not rest[0].startswith("cur-"):
                raise DurableValidationError("用法：/memory curator report <cur-id>")
            _present_curator_report(service.curator_report(rest[0]), presenter)
        case "history":
            limit = _parse_limit(rest, "/memory curator history [--limit N]")
            reports = service.curator_history(limit=limit or 20)
            presenter.section(f"Curator 运行记录（{len(reports)} 条）：")
            if not reports:
                presenter.notice("没有 Curator 运行记录")
            for report in reports:
                presenter.write_line(
                    f"{report.id} {report.mode} {report.status} "
                    f"扫描 {report.scanned} 发现 {len(report.findings)} "
                    f"自动处理 {report.applied_count} · {_time(report.started_at)}"
                )
        case "schedule":
            scope = None if not rest else _scope(rest[0])
            if len(rest) > 1:
                raise DurableValidationError("用法：/memory curator schedule [范围]")
            if scope is None:
                raise DurableValidationError("排队 Curator 任务需要指定范围")
            job = service.schedule_curator(scope)
            if job is None:
                presenter.notice("自动化策略没有允许该 Curator 任务")
                return
            presenter.notice(f"已排队 Curator 任务 {job.id}，可用 /memory automation run 执行")
        case _:
            raise DurableValidationError(f"未知的 curator 子命令：{command}")


def _dispatch_policy(
    service: DurableCommandService,
    args: str,
    presenter: DurablePresenter,
) -> None:
    tokens = args.split()
    if not tokens:
        raise DurableValidationError("用法：/memory policy show|list|validate")
    command, rest = tokens[0], tokens[1:]
    policy = service.automation_policy()
    match command:
        case "show" | "list":
            _require_no_args(rest, f"/memory policy {command}")
            _present_policy(policy, presenter, detailed=command == "list")
        case "validate":
            _require_no_args(rest, "/memory policy validate")
            AutomationPolicy.from_payload(policy.to_payload())
            presenter.notice(f"策略有效（版本 {policy.version}）")
        case _:
            raise DurableValidationError(f"未知的 policy 子命令：{command}")


def _dispatch_sharing(
    service: DurableCommandService,
    args: str,
    presenter: DurablePresenter,
) -> None:
    tokens = args.split()
    if not tokens:
        raise DurableValidationError("用法：/memory sharing list|grant|revoke|status")
    command, rest = tokens[0], tokens[1:]
    match command:
        case "list":
            grantee_id: str | None = None
            include_revoked = False
            index = 0
            while index < len(rest):
                token = rest[index]
                if token == "--all":
                    include_revoked = True
                    index += 1
                    continue
                if token == "--grantee" and index + 1 < len(rest):
                    grantee_id = rest[index + 1]
                    index += 2
                    continue
                raise DurableValidationError("用法：/memory sharing list [--grantee ID] [--all]")
            grants = service.sharing_list(
                grantee_id=grantee_id,
                include_revoked=include_revoked,
            )
            presenter.section(f"共享授权（{len(grants)} 条）：")
            if not grants:
                presenter.notice("没有共享授权")
            for grant in grants:
                presenter.write_line(_grant_line(grant))
        case "grant":
            if len(rest) < 4:
                raise DurableValidationError(
                    "用法：/memory sharing grant <kind> <agent-id> <scope> <权限,...> "
                    "[--memory id,...] [--expires-ms N]"
                )
            grantee_kind, grantee_id, scope_text, permission_text = rest[:4]
            if grantee_kind not in AGENT_KINDS:
                raise DurableValidationError(f"未知的 Agent 类型：{grantee_kind}")
            scope = _scope(scope_text)
            permissions = tuple(item.strip() for item in permission_text.split(",") if item.strip())
            if not permissions:
                raise DurableValidationError("至少需要一项权限")
            for permission in permissions:
                if permission not in MEMORY_PERMISSIONS:
                    raise DurableValidationError(f"未知的记忆权限：{permission}")
            memory_ids: tuple[str, ...] = ()
            expires_at: int | None = None
            index = 4
            while index < len(rest):
                token = rest[index]
                if token == "--memory" and index + 1 < len(rest):
                    memory_ids = tuple(
                        item.strip() for item in rest[index + 1].split(",") if item.strip()
                    )
                    index += 2
                    continue
                if token == "--expires-ms" and index + 1 < len(rest):
                    expires_at = _positive_int(rest[index + 1], "--expires-ms")
                    index += 2
                    continue
                raise DurableValidationError(f"未知的授权参数：{token}")
            grant = service.sharing_grant(
                grantee_id=grantee_id,
                grantee_kind=grantee_kind,
                scope=scope,
                permissions=permissions,
                memory_ids=memory_ids,
                expires_at=expires_at,
            )
            presenter.notice(f"已创建共享授权 {grant.id}")
            presenter.write_line(_grant_line(grant))
        case "revoke":
            if len(rest) < 2:
                raise DurableValidationError("用法：/memory sharing revoke <grant-id> <原因>")
            grant = service.sharing_revoke(rest[0], " ".join(rest[1:]))
            presenter.notice(f"已撤销共享授权 {grant.id}")
        case "status":
            _require_no_args(rest, "/memory sharing status")
            by_kind, by_permission = service.sharing_status()
            presenter.section("共享授权状态：")
            presenter.write_line(
                "对象：" + ("、".join(f"{kind}={count}" for kind, count in by_kind) or "无")
            )
            presenter.write_line(
                "权限：" + ("、".join(f"{name}={count}" for name, count in by_permission) or "无")
            )
        case _:
            raise DurableValidationError(f"未知的 sharing 子命令：{command}")


def _dispatch_contributions(
    service: DurableCommandService,
    args: str,
    presenter: DurablePresenter,
) -> None:
    tokens = args.split()
    if tokens and tokens[0] == "show":
        if len(tokens) != 2 or not tokens[1].startswith("contrib-"):
            raise DurableValidationError("用法：/memory contributions show <contrib-id>")
        _present_contribution(service.get_contribution(tokens[1]), presenter)
        return
    agent_id: str | None = None
    status: str | None = None
    limit = 100
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in ("--agent", "--status", "--limit") and index + 1 < len(tokens):
            value = tokens[index + 1]
            if token == "--agent":
                agent_id = value
            elif token == "--status":
                if value not in ("pending", "proposed", "adopted", "rejected", "failed"):
                    raise DurableValidationError(f"未知的贡献状态：{value}")
                status = value
            else:
                limit = _positive_int(value, "--limit")
            index += 2
            continue
        raise DurableValidationError(
            "用法：/memory contributions [--agent ID] [--status S] [--limit N]"
        )
    records = service.list_contributions(agent_id=agent_id, status=status, limit=limit)
    presenter.section(f"Agent 贡献（{len(records)} 条）：")
    if not records:
        presenter.notice("没有 Agent 贡献")
    for record in records:
        presenter.write_line(
            f"{record.id} {record.agent_id}({record.agent_kind}) "
            f"[{SCOPE_LABELS[record.scope]}] {record.status} "
            f"candidate={record.candidate_id} proposal={record.proposal_id or '-'}"
        )


def _require_no_args(tokens: Sequence[str], usage: str) -> None:
    if tokens:
        raise DurableValidationError(f"用法：{usage}")


def _positive_int(value: str, name: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise DurableValidationError(f"{name} 必须是整数") from exc
    if number <= 0:
        raise DurableValidationError(f"{name} 必须大于 0")
    return number


def _parse_limit(tokens: Sequence[str], usage: str) -> int | None:
    if not tokens:
        return None
    if len(tokens) == 2 and tokens[0] == "--limit":
        return _positive_int(tokens[1], "--limit")
    raise DurableValidationError(f"用法：{usage}")


def _present_automation_status(status: AutomationStatus, presenter: DurablePresenter) -> None:
    policy = status.policy
    presenter.section("记忆自动化：")
    presenter.write_line(
        f"策略版本 {policy.version} · 自动化{'开启' if policy.enabled else '关闭'} · "
        f"自动写入{'开启' if policy.auto_apply else '关闭'}"
    )
    presenter.write_line(
        f"提取{'开启' if policy.extraction_enabled else '关闭'} · "
        f"整合{'开启' if policy.consolidation_enabled else '关闭'} · "
        f"Curator{'开启' if policy.curator_enabled else '关闭'}"
    )
    presenter.write_line(
        "触发：" + "、".join(policy.event_triggers) + " · 范围：" + "、".join(policy.allowed_scopes)
    )
    presenter.write_line(
        "任务状态：" + "、".join(f"{name}={count}" for name, count in status.jobs_by_status)
    )
    presenter.write_line(
        f"尝试 {status.total_attempts} 次 · 重试 {status.retried_jobs} 个 · "
        f"平均耗时 {status.average_duration_ms} ms"
    )
    if status.recent_jobs:
        presenter.write_line("最近任务：")
        for job in status.recent_jobs:
            presenter.write_line("  " + _automation_job_line(job))


def _automation_job_line(job: AutomationJob) -> str:
    summary = job.result_summary or job.error
    return (
        f"{job.id} {job.kind} {job.status} {job.trigger} "
        f"attempts={job.attempts}/{job.max_attempts} "
        f"[{SCOPE_LABELS[job.scope]}] {summary[:100]}"
    )


def _present_curator_report(report: CuratorReport, presenter: DurablePresenter) -> None:
    presenter.section(f"Curator {report.id}：")
    presenter.write_line(
        f"模式 {report.mode} · 状态 {report.status} · 扫描 {report.scanned} 条 · "
        f"发现 {len(report.findings)} 项 · 自动处理 {report.applied_count} 项"
    )
    if report.error:
        presenter.notice(f"错误：{report.error}")
    if not report.findings:
        presenter.notice("没有发现问题")
        return
    for finding in report.findings:
        targets = ",".join((*finding.memory_ids, *finding.candidate_ids, *finding.proposal_ids))
        applied = " · 已自动处理" if finding.auto_applied else ""
        presenter.write_line(
            f"{finding.category} [{finding.severity}] {targets or '-'} "
            f"{finding.description} → {finding.recommendation}{applied}"
        )


def _present_policy(
    policy: AutomationPolicy, presenter: DurablePresenter, *, detailed: bool
) -> None:
    presenter.section(f"自动化策略（版本 {policy.version}）：")
    payload = policy.to_payload()
    keys = (
        list(payload)
        if detailed
        else [
            "enabled",
            "extraction_enabled",
            "consolidation_enabled",
            "curator_enabled",
            "event_triggers",
            "allowed_scopes",
            "auto_apply",
            "auto_apply_scopes",
            "auto_apply_kinds",
            "auto_apply_operations",
            "max_concurrent_jobs",
            "max_attempts",
            "timeout_seconds",
            "max_chain_depth",
            "curator_auto_archive",
            "curator_auto_reject_low_quality",
        ]
    )
    for key in keys:
        presenter.write_line(f"{key} = {payload[key]}")


def _grant_line(grant: MemoryGrant) -> str:
    now = int(datetime.now().timestamp() * 1_000)
    if grant.revoked_at is not None:
        state = "已撤销"
    elif grant.expires_at is not None and grant.expires_at <= now:
        state = "已过期"
    else:
        state = "有效"
    memory_ids = ",".join(grant.memory_ids) or "*"
    expires = "" if grant.expires_at is None else f" expires={_time(grant.expires_at)}"
    return (
        f"{grant.id} {grant.grantee_id}({grant.grantee_kind}) "
        f"[{SCOPE_LABELS[grant.scope]}] {','.join(grant.permissions)} "
        f"memory={memory_ids} {state}{expires} source={grant.source}"
    )


def _present_contribution(record: ContributionRecord, presenter: DurablePresenter) -> None:
    presenter.section(f"Agent 贡献 {record.id}：")
    presenter.write_line(
        f"提交者 {record.agent_id}（{record.agent_kind}） · "
        f"父 Agent {record.parent_agent_id or '-'} · 会话 {record.session_id or '-'}"
    )
    presenter.write_line(
        f"范围 {SCOPE_LABELS[record.scope]} · 状态 {record.status} · 任务 {record.task_ref or '-'}"
    )
    presenter.write_line(
        f"候选 {record.candidate_id} · 提案 {record.proposal_id or '-'} · "
        f"正式记忆 {record.adopted_memory_id or '-'} · 授权 {record.authorization_id or '-'}"
    )


def build_conversation(session: AgentSession, last: int) -> Conversation:
    """把会话活动分支里的标准消息转成 Durable 的会话输入。"""
    if last <= 0:
        raise DurableValidationError("提取轮数必须大于 0")
    turns: list[ConversationTurn] = []
    for entry in session.session.build_context_entries():
        if not isinstance(entry, SessionMessageEntry):
            continue
        message = entry.message
        if not isinstance(message, (UserMessage, AssistantMessage, ToolResultMessage)):
            continue
        text = content_text(message.content).strip()
        if not text:
            continue
        if len(text) > _MAX_TURN_CHARS:
            text = f"{text[:_MAX_TURN_CHARS]}\n（已截断）"
        turns.append(
            ConversationTurn(
                turn_id=entry.id,
                role="tool" if isinstance(message, ToolResultMessage) else message.role,
                content=text,
                timestamp=ms_from_iso(entry.timestamp),
            )
        )
    selected = turns[-last:]
    if not selected:
        raise DurableValidationError("当前会话没有可提取的对话")
    return Conversation(
        conversation_id=session.session.get_session_id(),
        turns=tuple(selected),
        metadata=(("session", session.session.get_session_id()),),
    )


def parse_extract_args(text: str) -> tuple[MemoryScope, int]:
    """解析 ``[范围] [--last N]``。"""
    tokens = text.split()
    scope: MemoryScope = "project"
    index = 0
    if tokens and not tokens[0].startswith("--"):
        scope = _scope(tokens[0])
        index = 1
    last = _DEFAULT_LAST_TURNS
    while index < len(tokens):
        token = tokens[index]
        if token != "--last" or index + 1 >= len(tokens):
            raise DurableValidationError("用法：/memory extract [范围] [--last N]")
        try:
            last = int(tokens[index + 1])
        except ValueError as exc:
            raise DurableValidationError("--last 必须是整数") from exc
        index += 2
    if last <= 0:
        raise DurableValidationError("--last 必须大于 0")
    return scope, last


def parse_candidate_list_args(
    text: str,
) -> tuple[CandidateStatus | None, MemoryScope | None, int]:
    """解析 ``[范围] [状态] [--limit N]``。"""
    tokens = text.split()
    scope: MemoryScope | None = None
    status: CandidateStatus | None = None
    limit = 100
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--limit":
            if index + 1 >= len(tokens):
                raise DurableValidationError("--limit 缺少数值")
            try:
                limit = int(tokens[index + 1])
            except ValueError as exc:
                raise DurableValidationError("--limit 必须是整数") from exc
            index += 2
            continue
        if token in MEMORY_SCOPES and scope is None:
            scope = _scope(token)
        elif token in CANDIDATE_STATUSES and status is None:
            status = token
        else:
            raise DurableValidationError("用法：/memory candidates [范围] [状态] [--limit N]")
        index += 1
    return status, scope, max(1, limit)


def parse_proposal_list_args(
    text: str,
) -> tuple[ProposalStatus | None, MemoryScope | None, int]:
    """解析 ``[范围] [状态] [--limit N]``。"""
    tokens = text.split()
    scope: MemoryScope | None = None
    status: ProposalStatus | None = None
    limit = 100
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--limit":
            if index + 1 >= len(tokens):
                raise DurableValidationError("--limit 缺少数值")
            try:
                limit = int(tokens[index + 1])
            except ValueError as exc:
                raise DurableValidationError("--limit 必须是整数") from exc
            index += 2
            continue
        if token in MEMORY_SCOPES and scope is None:
            scope = _scope(token)
        elif token in PROPOSAL_STATUSES and status is None:
            status = token
        else:
            raise DurableValidationError("用法：/memory proposals [范围] [状态] [--limit N]")
        index += 1
    return status, scope, max(1, limit)


def parse_consolidate_args(text: str) -> tuple[MemoryScope, tuple[str, ...] | None]:
    """解析 ``[范围] [候选 id ...]``。"""
    tokens = text.split()
    scope: MemoryScope = "project"
    if tokens and tokens[0] in MEMORY_SCOPES:
        scope = _scope(tokens[0])
        tokens = tokens[1:]
    if not tokens:
        return scope, None
    for token in tokens:
        if not token.startswith("cand-"):
            raise DurableValidationError("整合候选必须使用 cand- 开头的 id")
    return scope, tuple(tokens)


@dataclass(slots=True, frozen=True)
class SearchArgs:
    """``/memory search`` 的解析结果。"""

    query: str
    scopes: tuple[MemoryScope, ...] = ()
    kinds: tuple[MemoryKind, ...] = ()
    tags: tuple[str, ...] = ()
    limit: int | None = None
    rerank: bool = False
    include_archived: bool = False
    include_expired: bool = False
    include_superseded: bool = False


def parse_search_args(text: str) -> SearchArgs:
    """解析 ``<查询> [--scope S] [--kind K] [--tag T] [--limit N]``。"""
    tokens = text.split()
    query_parts: list[str] = []
    index = 0
    while index < len(tokens) and not tokens[index].startswith("--"):
        query_parts.append(tokens[index])
        index += 1
    query = " ".join(query_parts).strip()
    if not query:
        raise DurableValidationError("用法：/memory search <查询> [--scope S] [--kind K]")
    scopes: list[MemoryScope] = []
    kinds: list[MemoryKind] = []
    tags: list[str] = []
    limit: int | None = None
    rerank = False
    include_archived = False
    include_expired = False
    include_superseded = False
    while index < len(tokens):
        token = tokens[index]
        if token in ("--rerank", "--include-archived", "--include-expired", "--include-superseded"):
            if token == "--rerank":
                rerank = True
            elif token == "--include-archived":
                include_archived = True
            elif token == "--include-expired":
                include_expired = True
            else:
                include_superseded = True
            index += 1
            continue
        if index + 1 >= len(tokens):
            raise DurableValidationError(f"{token} 缺少取值")
        value = tokens[index + 1]
        if token == "--scope":
            scope = _scope(value)
            if scope not in scopes:
                scopes.append(scope)
        elif token == "--kind":
            if value not in MEMORY_KINDS:
                raise DurableValidationError(f"未知的记忆类别：{value}")
            if value not in kinds:
                kinds.append(value)
        elif token == "--tag":
            for tag in value.split(","):
                normalized = tag.strip()
                if normalized and normalized not in tags:
                    tags.append(normalized)
        elif token == "--limit":
            try:
                limit = int(value)
            except ValueError as exc:
                raise DurableValidationError("--limit 必须是整数") from exc
            if not 1 <= limit <= 200:
                raise DurableValidationError("--limit 必须在 1 到 200 之间")
        else:
            raise DurableValidationError(f"未知的检索参数：{token}")
        index += 2
    return SearchArgs(
        query=query,
        scopes=tuple(scopes),
        kinds=tuple(kinds),
        tags=tuple(tags),
        limit=limit,
        rerank=rerank,
        include_archived=include_archived,
        include_expired=include_expired,
        include_superseded=include_superseded,
    )


def parse_lifecycle_args(text: str, default_reason: str) -> tuple[str, str]:
    """解析 ``<id> [原因]``。"""
    memory_id, _, reason = text.partition(" ")
    memory_id = memory_id.strip()
    if not memory_id:
        raise DurableValidationError("缺少记忆 id")
    return memory_id, reason.strip() or default_reason


def parse_maintenance_args(text: str) -> bool:
    """``--apply`` 执行归档，空参数只做检查。"""
    value = text.strip()
    if not value:
        return False
    if value == "--apply":
        return True
    raise DurableValidationError("用法：/memory maintenance [--apply]")


def parse_reject_args(text: str) -> tuple[str, str]:
    """解析 ``<id> <原因>``。"""
    target, _, reason = text.partition(" ")
    target = target.strip()
    reason = reason.strip()
    if not target or not reason:
        raise DurableValidationError("用法：/memory reject <cand-id|prop-id> <原因>")
    return target, reason


def parse_scope(text: str) -> MemoryScope | None:
    value = text.strip()
    return None if not value else _scope(value)


def parse_id(text: str, prefix: str) -> str:
    value = text.strip()
    if not value:
        raise DurableValidationError("缺少 id")
    if prefix and not value.startswith(prefix):
        raise DurableValidationError(f"id 必须以 {prefix} 开头")
    return value


def _scope(value: str) -> MemoryScope:
    if value not in MEMORY_SCOPES:
        raise DurableValidationError(f"未知的记忆范围：{value}")
    return value


def _candidate_line(candidate: MemoryCandidate) -> str:
    first_line = candidate.content.splitlines()[0] if candidate.content else ""
    return (
        f"{candidate.id} [{SCOPE_LABELS[candidate.scope]}/"
        f"{KIND_LABELS[candidate.kind]}] {candidate.status} {first_line[:90]}"
    )


def _candidate_detail(candidate: MemoryCandidate) -> list[str]:
    lines = [
        f"状态：{candidate.status}",
        f"范围：{SCOPE_LABELS[candidate.scope]}（{candidate.scope}）",
        f"类别：{KIND_LABELS[candidate.kind]}（{candidate.kind}）",
        f"来源：{candidate.source_kind} · {candidate.source_detail or '无说明'}",
        f"重要性：{candidate.importance:.2f} · 置信度：{candidate.confidence:.2f}",
        f"标签：{', '.join(candidate.tags) if candidate.tags else '无'}",
        f"提取：{candidate.extraction_id} · 提案：{candidate.proposal_id or '无'}",
        f"写入记忆：{candidate.applied_memory_id or '尚未写入'}",
    ]
    if candidate.review_note:
        lines.append(f"审核说明：{candidate.review_note}")
    if candidate.rejection_reason:
        lines.append(f"拒绝原因：{candidate.rejection_reason}")
    lines.append("内容：")
    lines.extend(f"  {line}" for line in candidate.content.splitlines())
    lines.append("证据：")
    if not candidate.evidence:
        lines.append("  无")
    for item in candidate.evidence:
        role = f" role={item.role}" if item.role else ""
        lines.append(f"  [{item.turn_id}{role}] {item.quote}")
    return lines


def _proposal_line(proposal: ConsolidationProposal) -> str:
    conflict = " · 含冲突" if proposal.has_conflicts else ""
    return (
        f"{proposal.id} [{SCOPE_LABELS[proposal.scope]}] {proposal.status} · "
        f"{len(proposal.changes)} 项变更{conflict}"
    )


def _present_extraction(outcome: ExtractionOutcome, presenter: DurablePresenter) -> None:
    presenter.section("记忆提取：")
    presenter.notice(
        f"提取 {outcome.extraction.id} · 新建 {outcome.created_count} 条"
        f" · 复用 {outcome.reused_count} 条"
    )
    if not outcome.candidates:
        presenter.notice("没有提取到符合条件的候选记忆")
    for candidate in outcome.candidates:
        presenter.write_line(_candidate_line(candidate))
    for warning in outcome.warnings:
        presenter.notice(f"警告：{warning}")


def _present_proposal(proposal: ConsolidationProposal, presenter: DurablePresenter) -> None:
    presenter.section(f"整合提案 {proposal.id}：")
    presenter.notice(f"状态：{proposal.status} · 范围：{SCOPE_LABELS[proposal.scope]}")
    presenter.notice(f"候选：{', '.join(proposal.candidate_ids)}")
    if proposal.target_memory_ids:
        presenter.notice(f"目标记忆：{', '.join(proposal.target_memory_ids)}")
    if proposal.conflict_summary:
        presenter.notice(f"冲突：{proposal.conflict_summary}")
    for change in proposal.changes:
        _present_change(change, presenter)


def _present_change(change: ProposedChange, presenter: DurablePresenter) -> None:
    target = f" -> {change.target_memory_id}" if change.target_memory_id else ""
    presenter.notice(f"#{change.index} {change.operation}{target} · {change.reason}")
    for line in change.diff:
        presenter.write_line(f"  {line}")


def _present_execution(execution: ProposalExecution, presenter: DurablePresenter) -> None:
    presenter.notice(
        f"执行结果：成功 {execution.applied_count} · 失败 {execution.failed_count}"
        f" · 跳过 {execution.skipped_count} · 提案 {execution.proposal.status}"
    )
    for result in execution.results:
        suffix = ""
        if result.memory_id:
            suffix = f" -> {result.memory_id}"
        if result.error:
            suffix = f"：{result.error}"
        presenter.write_line(f"  #{result.change_index} {result.status}{suffix}")
    if execution.proposal.status == "failed":
        presenter.notice("提案保持失败状态；修正冲突后可再次执行 /memory approve <提案 id>")


def _present_provenance(records: Sequence[ProvenanceRecord], presenter: DurablePresenter) -> None:
    presenter.notice(f"来源记录：{len(records)} 条")
    if not records:
        presenter.notice("没有来源记录")
        return
    for record in records:
        source = record.source_id or "无"
        locator = f" · {record.source_locator}" if record.source_locator else ""
        memory = f" · memory={record.memory_id}" if record.memory_id else ""
        presenter.write_line(
            f"  {record.action} · {_time(record.created_at)} · source={source}{locator}{memory}"
        )
        if record.evidence_quote:
            presenter.write_line(f"    证据：{record.evidence_quote}")


def _present_memory_history(history: MemoryHistory, presenter: DurablePresenter) -> None:
    presenter.section(f"记忆 {history.memory_id} 的历史：")
    lifecycle = history.lifecycle
    if lifecycle is not None:
        presenter.notice(
            f"状态：{lifecycle.state} · 有效期："
            f"{'无' if lifecycle.valid_until is None else _time(lifecycle.valid_until)}"
            f" · 访问 {lifecycle.access_count} 次"
        )
        if lifecycle.superseded_by:
            presenter.notice(f"替代记忆：{lifecycle.superseded_by}")
    presenter.notice(f"版本：{len(history.versions)} 条")
    for version in history.versions:
        presenter.notice(
            f"v{version.version} {version.operation} · {_time(version.recorded_at)}"
            f" · {version.actor or '未知'} · {version.reason or '无说明'}"
        )
        for line in version.diff():
            presenter.write_line(f"  {line}")
    presenter.section("来源记录：")
    _present_provenance(history.provenance, presenter)
    if history.changes:
        presenter.section("提案变更：")
    for ref in history.changes:
        presenter.notice(f"提案 {ref.proposal_id} · {ref.proposal_status}")
        _present_change(ref.change, presenter)


def _present_retrieval(result: RetrievalResult, query: str, presenter: DurablePresenter) -> None:
    presenter.section(f"记忆检索（{len(result.hits)} 条）：")
    if not result.hits:
        presenter.notice(f"没有匹配 {query!r} 的有效记忆")
    for hit in result.hits:
        channels = "+".join(hit.channels)
        presenter.write_line(
            f"{hit.score:.4f} [{channels}] {hit.memory.id} "
            f"[{SCOPE_LABELS[hit.memory.scope]}/{KIND_LABELS[hit.memory.kind]}] "
            f"state={hit.effective_state} importance={hit.memory.importance:.2f} "
            f"confidence={hit.memory.confidence:.2f}"
        )
        presenter.write_line(f"  {_first_line(hit)}")
    for diagnostic in result.diagnostics:
        presenter.notice(f"降级 {diagnostic.channel}：{diagnostic.message}")
    if result.index_status is not None:
        status = result.index_status
        presenter.notice(
            f"索引：已索引 {status.indexed} · 缺失 {status.missing}"
            f" · 陈旧 {status.stale} · 孤儿 {status.orphaned}"
            + (f" · {status.embedding_profile}" if status.embedding_profile else "")
            + (" · 需要修复" if status.dirty else "")
        )


def _first_line(hit: RetrievalHit) -> str:
    for line in hit.memory.content.splitlines():
        if line.strip():
            return line.strip()[:120]
    return ""


def _present_rebuild(
    reports: Sequence[tuple[MemoryScope, IndexRepairReport]], presenter: DurablePresenter
) -> None:
    presenter.section("检索索引重建：")
    if not reports:
        presenter.notice("当前没有可重建的范围")
    for scope, report in reports:
        presenter.write_line(
            f"{SCOPE_LABELS[scope]}：索引 {report.indexed} 条 · 新增 {report.missing_indexed}"
            f" · 重建 {report.stale_reindexed} · 清理孤儿 {report.orphaned_removed}"
            f" · 清理不兼容向量 {report.incompatible_removed}"
            f" · 向量 {report.embedded} · 跳过 {report.embedding_skipped}"
        )
        if report.embedding_error:
            presenter.notice(f"{SCOPE_LABELS[scope]} 的 Embedding 不可用：{report.embedding_error}")


def _present_maintenance(
    report: LifecycleMaintenanceReport, apply: bool, presenter: DurablePresenter
) -> None:
    presenter.section("记忆生命周期维护：")
    presenter.notice(
        f"扫描 {report.scanned} 条 · 过期 {len(report.expired)} 条"
        f" · 可归档 {len(report.archive_candidates)} 条"
        f" · 已归档 {len(report.archived)} 条"
    )
    if report.expired:
        presenter.write_line(f"过期：{', '.join(report.expired)}")
    if report.archive_candidates:
        presenter.write_line(f"可归档：{', '.join(report.archive_candidates)}")
    if report.archived:
        presenter.write_line(f"本次归档：{', '.join(report.archived)}")
    presenter.notice(
        f"索引：缺失 {report.index_missing} · 陈旧 {report.index_stale}"
        f" · 孤儿 {report.index_orphaned}"
    )
    if not apply:
        presenter.notice("当前为检查模式；加上 --apply 才会执行归档")


def _present_stats(stats: DurableStats, presenter: DurablePresenter) -> None:
    presenter.section("Durable 记忆统计：")
    presenter.write_line(f"提取记录：{stats.extractions}")
    candidates = " · ".join(f"{status} {count}" for status, count in stats.candidates_by_status)
    proposals = " · ".join(f"{status} {count}" for status, count in stats.proposals_by_status)
    presenter.write_line(f"候选：{candidates}")
    presenter.write_line(f"提案：{proposals}")
    presenter.write_line(f"待处理冲突：{stats.conflicts} · 来源记录：{stats.provenance_records}")
    lifecycle = " · ".join(f"{state} {count}" for state, count in stats.lifecycle_by_state)
    presenter.write_line(f"生命周期：{lifecycle}")
    presenter.write_line(
        f"版本记录：{stats.versions} · 已索引 {stats.indexed_memories}"
        f" · 陈旧索引 {stats.stale_index_entries}"
    )
    if stats.embedding_profile:
        presenter.write_line(f"Embedding：{stats.embedding_profile}")


def _present_quality(metrics: QualityMetrics, presenter: DurablePresenter) -> None:
    presenter.section("记忆质量指标：")
    presenter.write_line(
        f"候选：总数 {metrics.candidate_total} · 待处理 {metrics.candidate_pending} · "
        f"已应用 {metrics.candidate_applied} · 已拒绝 {metrics.candidate_rejected} · "
        f"拒绝率 {metrics.candidate_rejection_rate:.1%}"
    )
    applied_rate = (
        0.0 if metrics.proposal_total == 0 else metrics.proposal_applied / metrics.proposal_total
    )
    presenter.write_line(
        f"提案：总数 {metrics.proposal_total} · 待处理 {metrics.proposal_pending} · "
        f"已应用 {metrics.proposal_applied} · 已拒绝 {metrics.proposal_rejected} · "
        f"应用率 {applied_rate:.1%}"
    )
    presenter.write_line(
        f"重复正式记忆：{metrics.duplicate_memories} · 冲突提案：{metrics.conflict_total}"
    )
    presenter.write_line(
        f"Agent 贡献：总数 {metrics.contribution_total} · 采纳 {metrics.contribution_adopted} · "
        f"拒绝 {metrics.contribution_rejected} · "
        f"采纳率 {metrics.contribution_adoption_rate:.1%}"
    )
    presenter.write_line(f"共享授权：有效 {metrics.grant_active} · 已撤销 {metrics.grant_revoked}")
    presenter.write_line(f"检索记录：{metrics.retrieval_events} · 审计记录：{metrics.audit_events}")


def _time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1_000).strftime("%Y-%m-%d %H:%M:%S")
