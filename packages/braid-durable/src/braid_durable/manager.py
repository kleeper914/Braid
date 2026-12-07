"""Durable 记忆管理的公共门面。

Manager 把提取、候选、整合、审批与来源查询组织成一组明确动作。它不实现 SQL、
不直接读写正式记忆，也不持有模型客户端；这些职责分别落在仓库、服务与注入的
``MemoryRepository`` / ``MemoryExtractor``。
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence

from braid_durable.access import MemoryAccessService
from braid_durable.approval import ApprovalService
from braid_durable.automation import AutomationService
from braid_durable.clock import Clock, SystemClock
from braid_durable.collaboration import ContributionService, GrantService
from braid_durable.config import DecayConfig, LifecycleConfig, RetrievalConfig
from braid_durable.consolidation import ConsolidationService
from braid_durable.curator import CuratorService
from braid_durable.errors import (
    DurableNotFoundError,
    DurableStateError,
    DurableValidationError,
)
from braid_durable.extraction import ExtractionService
from braid_durable.governance import (
    AgentIdentity,
    AuditEvent,
    AutomationJob,
    AutomationPolicy,
    AutomationStatus,
    AutomationTrigger,
    ContributionOutcome,
    ContributionRecord,
    CuratorMode,
    CuratorReport,
    MemoryGrant,
    MemoryPermission,
    QualityMetrics,
    SharedMemoryHit,
)
from braid_durable.governance_repository import (
    AuditRepository,
    AutomationEventRepository,
    AutomationJobRepository,
    ContributionRepository,
    CuratorRepository,
    GrantRepository,
    PolicyRepository,
    RetrievalUsageRepository,
    quality_metrics,
)
from braid_durable.index import (
    EmbeddingProvider,
    IndexRepairReport,
    IndexStatus,
    LocalHashEmbeddingProvider,
    MemoryIndex,
)
from braid_durable.lifecycle import (
    LifecycleMaintenanceReport,
    LifecycleRecord,
    LifecycleRepository,
    LifecycleService,
    MemoryVersion,
    VersionRepository,
    decayed_importance,
)
from braid_durable.models import (
    CANDIDATE_STATUSES,
    MEMORY_SCOPES,
    PROPOSAL_STATUSES,
    CandidateStatus,
    ConsolidationOutcome,
    ConsolidationProposal,
    Conversation,
    DurableStats,
    Evidence,
    ExtractionOutcome,
    ExtractionRecord,
    MemoryCandidate,
    MemoryHistory,
    MemoryKind,
    MemoryRecord,
    MemoryScope,
    ProposalChangeRef,
    ProposalExecution,
    ProposalStatus,
    ProvenanceRecord,
    content_digest,
    new_id,
)
from braid_durable.protocol import MemoryExtractor, MemoryRepository
from braid_durable.provenance import build_provenance, extracted_record
from braid_durable.repositories import (
    CandidateRepository,
    ExtractionRepository,
    ProposalRepository,
    ProvenanceRepository,
    StatsRepository,
)
from braid_durable.retrieval import (
    LexicalOverlapReranker,
    MemoryRetriever,
    Reranker,
    RetrievalFilters,
    RetrievalQuery,
    RetrievalResult,
)
from braid_durable.storage import DurableDatabase

__all__ = ["DurableMemoryManager"]


class DurableMemoryManager:
    """长期记忆管理的公共入口。"""

    def __init__(
        self,
        *,
        database: DurableDatabase,
        repository: MemoryRepository,
        extractor: MemoryExtractor | None = None,
        project_id: str,
        session_id: str | None = None,
        scopes: Sequence[MemoryScope] = ("user", "project"),
        clock: Clock | None = None,
        min_confidence: float = 0.55,
        max_candidates: int = 20,
        max_conversation_chars: int = 48_000,
        retrieval_config: RetrievalConfig | None = None,
        decay_config: DecayConfig | None = None,
        lifecycle_config: LifecycleConfig | None = None,
        embedding_provider: EmbeddingProvider | None = None,
        reranker: Reranker | None = None,
        writable: bool = True,
        identity: AgentIdentity | None = None,
        automation_policy: AutomationPolicy | None = None,
        conversation_loader: Callable[[str], Conversation | None] | None = None,
    ) -> None:
        if not project_id.strip():
            raise DurableValidationError("project_id 不能为空")
        if len(project_id) > 128:
            raise DurableValidationError("project_id 过长")
        if not scopes:
            raise DurableValidationError("至少需要一个记忆范围")
        if len(set(scopes)) != len(scopes):
            raise DurableValidationError("记忆范围不能重复")
        for scope in scopes:
            if scope not in MEMORY_SCOPES:
                raise DurableValidationError(f"未知的记忆范围: {scope!r}")
        if "session" in scopes and session_id is None:
            raise DurableValidationError("启用 session 范围时必须提供 session_id")
        if not 0.0 <= min_confidence <= 1.0:
            raise DurableValidationError("min_confidence 必须在 0 到 1 之间")
        if max_candidates <= 0:
            raise DurableValidationError("max_candidates 必须大于 0")
        if max_conversation_chars <= 0:
            raise DurableValidationError("max_conversation_chars 必须大于 0")
        self._database = database
        self._repository = repository
        self._extractor = extractor
        self._project_id = project_id
        self._session_id = session_id
        self._scopes = tuple(scopes)
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._retrieval_config = (
            retrieval_config if retrieval_config is not None else RetrievalConfig()
        )
        self._decay_config = decay_config if decay_config is not None else DecayConfig()
        self._lifecycle_config = (
            lifecycle_config if lifecycle_config is not None else LifecycleConfig()
        )
        self._writable = writable
        if identity is None:
            identity = _default_identity(
                project_id=project_id,
                session_id=session_id,
                scopes=self._scopes,
                writable=writable,
            )
        if tuple(identity.scopes) != tuple(self._scopes):
            raise DurableValidationError("Agent 身份范围必须与 Manager 范围一致")
        self._identity = identity
        self._default_automation_policy = (
            automation_policy if automation_policy is not None else AutomationPolicy()
        )
        self._conversation_loader = conversation_loader
        database.initialize()
        self._extractions = ExtractionRepository(database)
        self._candidates = CandidateRepository(database)
        self._proposals = ProposalRepository(database)
        self._provenance = ProvenanceRepository(database)
        self._stats = StatsRepository(database)
        self._lifecycle = LifecycleRepository(database)
        self._versions = VersionRepository(database)
        self._policies = PolicyRepository(database)
        self._automation_events = AutomationEventRepository(database)
        self._automation_jobs = AutomationJobRepository(database)
        self._grants_repo = GrantRepository(database)
        self._contribution_repo = ContributionRepository(database)
        self._audit_repo = AuditRepository(database)
        self._curator_repo = CuratorRepository(database)
        self._retrieval_usage = RetrievalUsageRepository(database)
        self._access = MemoryAccessService(
            grants=self._grants_repo,
            audit=self._audit_repo,
            clock=self._clock,
            namespace_for=self._namespace,
        )
        self._embedding = embedding_provider
        if (
            self._embedding is None
            and self._retrieval_config.embedding.enabled
            and "semantic" in self._retrieval_config.channels
            and self._retrieval_config.embedding.provider == "local-hash"
        ):
            self._embedding = LocalHashEmbeddingProvider(
                dimension=self._retrieval_config.embedding.dimension,
                model=self._retrieval_config.embedding.model,
            )
        self._reranker = reranker
        if self._reranker is None and self._retrieval_config.rerank_enabled:
            self._reranker = LexicalOverlapReranker()
        self._index = MemoryIndex(
            database,
            embedding=self._embedding,
            clock=self._clock,
            batch_size=self._retrieval_config.embedding.batch_size,
        )
        self._retriever = MemoryRetriever(
            repository=repository,
            lifecycle=self._lifecycle,
            index=self._index,
            config=self._retrieval_config,
            decay=self._decay_config,
            clock=self._clock,
            scopes=self._scopes,
            namespace_for=self._namespace,
            embedding=self._embedding,
            reranker=self._reranker,
        )
        self._extraction_service = (
            None
            if extractor is None
            else ExtractionService(
                extractions=self._extractions,
                candidates=self._candidates,
                repository=repository,
                extractor=extractor,
                clock=self._clock,
                min_confidence=min_confidence,
                max_candidates=max_candidates,
                max_conversation_chars=max_conversation_chars,
            )
        )
        self._consolidation_service = ConsolidationService(
            candidates=self._candidates,
            proposals=self._proposals,
            provenance=self._provenance,
            repository=repository,
            clock=self._clock,
        )
        self._approval_service = ApprovalService(
            proposals=self._proposals,
            candidates=self._candidates,
            provenance=self._provenance,
            repository=repository,
            clock=self._clock,
        )
        self._lifecycle_service = LifecycleService(
            repository=repository,
            lifecycle=self._lifecycle,
            versions=self._versions,
            provenance=self._provenance,
            candidates=self._candidates,
            proposals=self._proposals,
            index=self._index,
            clock=self._clock,
            config=self._lifecycle_config,
            scopes=self._scopes,
            namespace_for=self._namespace,
            writable=writable,
        )
        self._grant_service = GrantService(
            grants=self._grants_repo,
            access=self._access,
            audit=self._audit_repo,
            clock=self._clock,
            scopes=self._scopes,
            namespace_for=self._namespace,
        )
        self._contribution_service = ContributionService(
            contributions=self._contribution_repo,
            extractions=self._extractions,
            candidates=self._candidates,
            consolidation=self._consolidation_service,
            grants=self._grants_repo,
            access=self._access,
            audit=self._audit_repo,
            clock=self._clock,
            scopes=self._scopes,
            namespace_for=self._namespace,
        )
        self._curator_service = CuratorService(
            repository=repository,
            lifecycle=self._lifecycle,
            lifecycle_service=self._lifecycle_service,
            index=self._index,
            candidates=self._candidates,
            proposals=self._proposals,
            provenance=self._provenance,
            curator=self._curator_repo,
            audit=self._audit_repo,
            access=self._access,
            clock=self._clock,
            policy_provider=self._automation_policy_value,
            scopes=self._scopes,
            namespace_for=self._namespace,
            run_namespace=self._governance_namespace(),
            decay_config=self._decay_config,
            lifecycle_config=self._lifecycle_config,
            contribution_sync=self._sync_candidate_rejection,
        )
        self._automation_service = AutomationService(
            policies=self._policies,
            events=self._automation_events,
            jobs=self._automation_jobs,
            audit=self._audit_repo,
            access=self._access,
            extraction=self._extraction_service,
            consolidation=self._consolidation_service,
            approval=self._approval_service,
            clock=self._clock,
            default_policy=self._default_automation_policy,
            project_id=project_id,
            scopes=self._scopes,
            namespace_for=self._namespace,
            conversation_loader=conversation_loader,
            candidate_lister=self._automation_candidates,
            curator_runner=self._run_curator_job,
            maintenance_runner=self._run_maintenance_job,
            contribution_sync=self._sync_contribution_proposal,
        )

    @property
    def scopes(self) -> tuple[MemoryScope, ...]:
        return self._scopes

    @property
    def database(self) -> DurableDatabase:
        return self._database

    @property
    def retriever(self) -> MemoryRetriever:
        return self._retriever

    @property
    def identity(self) -> AgentIdentity:
        """当前 Manager 的默认访问主体。"""
        return self._identity

    @property
    def access(self) -> MemoryAccessService:
        return self._access

    @property
    def grants(self) -> GrantService:
        return self._grant_service

    @property
    def contributions(self) -> ContributionService:
        return self._contribution_service

    @property
    def automation(self) -> AutomationService:
        return self._automation_service

    @property
    def curator(self) -> CuratorService:
        return self._curator_service

    async def extract(
        self,
        conversation: Conversation,
        *,
        scope: MemoryScope = "project",
    ) -> ExtractionOutcome:
        """从标准化会话提取候选并持久化。"""
        if self._extractor is None or self._extraction_service is None:
            raise DurableStateError("当前 Manager 没有配置 MemoryExtractor，不能执行提取")
        self._access.require(
            self._identity,
            "contribute",
            scope=scope,
            action="extract",
        )
        return await self._extraction_service.run(
            conversation,
            scope=scope,
            namespace=self._namespace(scope),
        )

    def list_extractions(
        self,
        *,
        scope: MemoryScope | None = None,
        limit: int = 100,
    ) -> tuple[ExtractionRecord, ...]:
        records: list[ExtractionRecord] = []
        for current in self._selected_scopes(scope):
            records.extend(
                self._extractions.list(
                    namespace=self._namespace(current),
                    scope=current,
                    limit=limit,
                )
            )
        records.sort(key=lambda item: (-item.created_at, item.id))
        return tuple(records[: max(0, limit)])

    def get_extraction(self, extraction_id: str) -> ExtractionRecord:
        record = self._extractions.get(extraction_id)
        self._authorize_namespace(record.namespace, record.scope)
        return record

    def extraction_candidates(self, extraction_id: str) -> tuple[MemoryCandidate, ...]:
        """一次提取产生的候选，包含被后续提取复用的候选。"""
        record = self.get_extraction(extraction_id)
        return self._extractions.candidates_for(record.id)

    def list_candidates(
        self,
        *,
        status: CandidateStatus | None = None,
        scope: MemoryScope | None = None,
        limit: int = 100,
    ) -> tuple[MemoryCandidate, ...]:
        """列出候选。范围省略时合并全部分配给当前项目的范围。"""
        if status is not None and status not in CANDIDATE_STATUSES:
            raise DurableValidationError(f"未知的候选状态: {status!r}")
        candidates: list[MemoryCandidate] = []
        for current in self._selected_scopes(scope):
            candidates.extend(
                self._candidates.list(
                    namespace=self._namespace(current),
                    scope=current,
                    status=status,
                    limit=limit,
                )
            )
        candidates.sort(key=lambda item: (-item.created_at, item.id))
        return tuple(candidates[: max(0, limit)])

    def get_candidate(self, candidate_id: str) -> MemoryCandidate:
        candidate = self._candidates.get(candidate_id)
        self._authorize_namespace(candidate.namespace, candidate.scope)
        return candidate

    def candidate_history(self, candidate_id: str) -> tuple[ProvenanceRecord, ...]:
        """候选的来源链。"""
        candidate = self.get_candidate(candidate_id)
        return self._provenance.for_candidate(candidate_id, namespace=candidate.namespace)

    def approve_candidate(
        self,
        candidate_id: str,
        *,
        reviewer: str = "",
        note: str = "",
        actor: AgentIdentity | None = None,
    ) -> MemoryCandidate:
        """把候选标记为已批准。批准本身不写入正式记忆。"""
        candidate = self.get_candidate(candidate_id)
        selected = actor if actor is not None else AgentIdentity.user()
        self._access.require(
            selected,
            "approve",
            scope=candidate.scope,
            memory_id=None,
            action="approve-candidate",
        )
        if candidate.status == "approved":
            return candidate
        if candidate.status != "pending":
            raise DurableStateError(f"候选 {candidate_id} 的状态是 {candidate.status}，不能批准")
        now = max(self._clock.now_ms(), candidate.created_at)
        source = extracted_record(self._provenance.for_candidate(candidate_id))
        provenance = build_provenance(
            action="candidate_approved",
            candidate=candidate,
            extracted=source,
            now=now,
            detail=f"reviewer={reviewer}",
        )
        return self._candidates.update(
            candidate_id,
            status="approved",
            updated_at=now,
            review_note=note or None,
            provenance=[provenance],
            expected_statuses=("pending",),
        )

    def reject_candidate(
        self,
        candidate_id: str,
        *,
        reason: str,
        reviewer: str = "",
        actor: AgentIdentity | None = None,
    ) -> MemoryCandidate:
        """拒绝候选。已拒绝的候选重复拒绝是幂等的。"""
        if not reason.strip():
            raise DurableValidationError("拒绝候选必须给出原因")
        candidate = self.get_candidate(candidate_id)
        selected = actor if actor is not None else AgentIdentity.user()
        self._access.require(
            selected,
            "approve",
            scope=candidate.scope,
            memory_id=None,
            action="reject-candidate",
        )
        if candidate.status == "rejected":
            self._contribution_service.mark_candidate_rejected(
                candidate_id,
                namespace=candidate.namespace,
            )
            return candidate
        if candidate.status == "applied":
            raise DurableStateError(f"候选 {candidate_id} 已写入正式记忆，不能拒绝")
        now = max(self._clock.now_ms(), candidate.created_at)
        source = extracted_record(self._provenance.for_candidate(candidate_id))
        provenance = build_provenance(
            action="candidate_rejected",
            candidate=candidate,
            extracted=source,
            now=now,
            detail=f"reviewer={reviewer} reason={reason}",
        )
        rejected = self._candidates.update(
            candidate_id,
            status="rejected",
            updated_at=now,
            review_note=f"reviewer={reviewer}" if reviewer else None,
            rejection_reason=reason,
            provenance=[provenance],
            expected_statuses=("pending", "approved", "failed"),
        )
        self._contribution_service.mark_candidate_rejected(
            candidate_id,
            namespace=candidate.namespace,
        )
        return rejected

    async def consolidate(
        self,
        *,
        scope: MemoryScope = "project",
        candidate_ids: Sequence[str] | None = None,
        actor: AgentIdentity | None = None,
    ) -> ConsolidationOutcome:
        """把候选与正式记忆比较，生成待审批提案。"""
        selected = actor if actor is not None else self._identity
        self._access.require(
            selected,
            "propose",
            scope=scope,
            action="consolidate",
        )
        return await self._consolidation_service.run(
            namespace=self._namespace(scope),
            scope=scope,
            candidate_ids=candidate_ids,
        )

    def list_proposals(
        self,
        *,
        status: ProposalStatus | None = None,
        scope: MemoryScope | None = None,
        limit: int = 100,
    ) -> tuple[ConsolidationProposal, ...]:
        if status is not None and status not in PROPOSAL_STATUSES:
            raise DurableValidationError(f"未知的提案状态: {status!r}")
        proposals: list[ConsolidationProposal] = []
        for current in self._selected_scopes(scope):
            proposals.extend(
                self._proposals.list(
                    namespace=self._namespace(current),
                    scope=current,
                    status=status,
                    limit=limit,
                )
            )
        proposals.sort(key=lambda item: (-item.created_at, item.id))
        return tuple(proposals[: max(0, limit)])

    def get_proposal(self, proposal_id: str) -> ConsolidationProposal:
        proposal = self._proposals.get(proposal_id)
        self._authorize_namespace(proposal.namespace, proposal.scope)
        return proposal

    def proposal_execution(self, proposal_id: str) -> ProposalExecution:
        """读取提案的逐项执行结果。"""
        self.get_proposal(proposal_id)
        return self._approval_service.execution(proposal_id)

    def list_conflicts(
        self, *, scope: MemoryScope | None = None
    ) -> tuple[ConsolidationProposal, ...]:
        conflicts: list[ConsolidationProposal] = []
        for current in self._selected_scopes(scope):
            conflicts.extend(
                self._proposals.conflicts(
                    namespace=self._namespace(current),
                    scope=current,
                )
            )
        conflicts.sort(key=lambda item: (-item.created_at, item.id))
        return tuple(conflicts)

    async def approve_proposal(
        self,
        proposal_id: str,
        *,
        reviewer: str = "",
        note: str = "",
        actor: AgentIdentity | None = None,
    ) -> ProposalExecution:
        """批准并执行提案。重复批准不会重复写入。"""
        proposal = self.get_proposal(proposal_id)
        selected = actor if actor is not None else AgentIdentity.user()
        self._access.require(
            selected,
            "approve",
            scope=proposal.scope,
            action="approve-proposal",
        )
        execution = await self._approval_service.approve(
            proposal_id,
            reviewer=reviewer,
            note=note,
        )
        applied_ids: dict[str, str] = {}
        for result in execution.results:
            if result.memory_id is None:
                continue
            applied_ids[proposal.changes[result.change_index].candidate_id] = result.memory_id
        self._contribution_service.sync_proposal(
            execution.proposal,
            applied_memory_ids=applied_ids,
        )
        return execution

    def reject_proposal(
        self,
        proposal_id: str,
        *,
        reason: str,
        reviewer: str = "",
        actor: AgentIdentity | None = None,
    ) -> ConsolidationProposal:
        """拒绝提案。已拒绝的提案重复拒绝是幂等的。"""
        if not reason.strip():
            raise DurableValidationError("拒绝提案必须给出原因")
        proposal = self.get_proposal(proposal_id)
        selected = actor if actor is not None else AgentIdentity.user()
        self._access.require(
            selected,
            "approve",
            scope=proposal.scope,
            action="reject-proposal",
        )
        proposal = self._approval_service.reject(
            proposal_id,
            reviewer=reviewer,
            reason=reason,
        )
        self._contribution_service.sync_proposal(proposal)
        return proposal

    async def memory_history(self, memory_id: str) -> MemoryHistory:
        """一条正式记忆的来源链与历史变更。"""
        memory = await self._repository.get_memory(memory_id)
        allowed_namespaces = {self._namespace(scope) for scope in self._scopes}
        namespace: str | None = None
        if memory is not None:
            if memory.scope not in self._scopes:
                raise DurableNotFoundError("记忆不属于当前项目的可访问范围")
            namespace = self._namespace(memory.scope)
            self._authorize_namespace(namespace, memory.scope)
            allowed_namespaces = {namespace}
        raw_provenance = tuple(
            record
            for record in self._provenance.for_memory(memory_id, namespace=namespace)
            if record.namespace in allowed_namespaces
        )
        proposals = {
            proposal.id: proposal
            for proposal in self._proposals.proposals_for_memory(memory_id)
            if proposal.namespace in allowed_namespaces
        }
        for record in raw_provenance:
            if record.proposal_id is not None:
                proposal = self._proposals.get(record.proposal_id)
                if proposal.namespace in allowed_namespaces:
                    proposals.setdefault(proposal.id, proposal)
        for proposal in proposals.values():
            self._authorize_namespace(proposal.namespace, proposal.scope)
        collected = list(raw_provenance)
        for proposal in proposals.values():
            for candidate_id in proposal.candidate_ids:
                collected.extend(
                    self._provenance.for_candidate(
                        candidate_id,
                        namespace=proposal.namespace,
                    )
                )
        by_id: dict[str, ProvenanceRecord] = {}
        for record in collected:
            by_id.setdefault(record.id, record)
        provenance = list(by_id.values())
        provenance.sort(key=lambda record: (record.created_at, record.id))
        if memory is None and not proposals and not provenance:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r} 的历史")
        versions: tuple[MemoryVersion, ...] = ()
        lifecycle: LifecycleRecord | None = None
        if memory is not None:
            versions = self._versions.list(memory_id, self._namespace(memory.scope))
            lifecycle = self._lifecycle.get(memory_id, self._namespace(memory.scope))
        refs: list[ProposalChangeRef] = []
        seen: set[tuple[str, int]] = set()
        for proposal in proposals.values():
            produced = {
                result.change_index
                for result in self._proposals.results(proposal.id)
                if result.memory_id == memory_id
            }
            for change in proposal.changes:
                key = (proposal.id, change.index)
                if key in seen:
                    continue
                if change.target_memory_id == memory_id or change.index in produced:
                    seen.add(key)
                    refs.append(
                        ProposalChangeRef(
                            proposal_id=proposal.id,
                            proposal_status=proposal.status,
                            change=change,
                        )
                    )
        refs.sort(key=lambda item: (item.change.index, item.proposal_id))
        return MemoryHistory(
            memory_id=memory_id,
            provenance=tuple(provenance),
            changes=tuple(refs),
            versions=versions,
            lifecycle=lifecycle,
        )

    def stats(self, *, scope: MemoryScope | None = None) -> DurableStats:
        """Durable 状态计数。"""
        extractions = 0
        candidate_counts: dict[CandidateStatus, int] = {status: 0 for status in CANDIDATE_STATUSES}
        proposal_counts: dict[ProposalStatus, int] = {status: 0 for status in PROPOSAL_STATUSES}
        conflicts = 0
        provenance_records = 0
        lifecycle_counts: dict[str, int] = {}
        versions = 0
        indexed = 0
        stale = 0
        profile = ""
        for current in self._selected_scopes(scope):
            namespace = self._namespace(current)
            extractions += self._stats.extractions(namespace=namespace)
            for status, count in self._candidates.counts(namespace=namespace):
                candidate_counts[status] += count
            for status, count in self._proposals.counts(namespace=namespace):
                proposal_counts[status] += count
            conflicts += len(self._proposals.conflicts(namespace=namespace, scope=current))
            provenance_records += self._provenance.count(namespace=namespace)
            for state, count in self._lifecycle.counts(namespace):
                lifecycle_counts[state] = lifecycle_counts.get(state, 0) + count
            versions += self._versions.count(namespace)
            summary = self._index.summary(namespace)
            indexed += summary.indexed
            stale += summary.stale
            profile = summary.embedding_profile or profile
        return DurableStats(
            extractions=extractions,
            candidates_by_status=tuple(candidate_counts.items()),
            proposals_by_status=tuple(proposal_counts.items()),
            conflicts=conflicts,
            provenance_records=provenance_records,
            lifecycle_by_state=tuple(
                (state, lifecycle_counts.get(state, 0))
                for state in ("active", "archived", "superseded", "deleted")
            ),
            versions=versions,
            indexed_memories=indexed,
            stale_index_entries=stale,
            embedding_profile=profile,
        )

    async def retrieve(
        self,
        query: RetrievalQuery | None = None,
        *,
        text: str = "",
        memory_id: str | None = None,
        filters: RetrievalFilters | None = None,
        limit: int | None = None,
        rerank: bool = False,
    ) -> RetrievalResult:
        """统一检索入口。"""
        request = query
        if request is None:
            request = RetrievalQuery(
                text=text,
                memory_id=memory_id,
                filters=filters if filters is not None else RetrievalFilters(),
                limit=limit if limit is not None else self._retrieval_config.top_k,
                candidate_limit=max(
                    limit if limit is not None else self._retrieval_config.top_k,
                    self._retrieval_config.candidate_k,
                ),
                rerank=rerank,
            )
        return await self._retriever.search(request)

    async def search(
        self,
        text: str,
        *,
        scopes: Sequence[MemoryScope] | None = None,
        kinds: Sequence[MemoryKind] | None = None,
        tags: Sequence[str] | None = None,
        limit: int | None = None,
        rerank: bool = False,
        include_archived: bool = False,
        include_expired: bool = False,
        include_superseded: bool = False,
    ) -> RetrievalResult:
        """按文本检索，带常用的过滤参数。"""
        states: list[str] = ["active"]
        if include_archived:
            states.append("archived")
        if include_expired:
            states.append("expired")
        if include_superseded:
            states.append("superseded")
        filters = RetrievalFilters(
            scopes=tuple(scopes or ()),
            kinds=tuple(kinds or ()),
            tags=tuple(tags or ()),
            states=tuple(states),  # type: ignore[arg-type]
        )
        return await self.retrieve(
            text=text,
            filters=filters,
            limit=limit,
            rerank=rerank,
        )

    async def list_active(
        self,
        *,
        scope: MemoryScope | None = None,
        limit: int = 100,
        min_importance: float = 0.0,
    ) -> tuple[MemoryRecord, ...]:
        """列出当前有效记忆，按衰减重要性与更新时间排序。"""
        now = self._clock.now_ms()
        selected: list[tuple[MemoryRecord, LifecycleRecord]] = []
        for current in self._selected_scopes(scope):
            namespace = self._namespace(current)
            for record in await self._repository.list_memories(current):
                if record.importance < min_importance:
                    continue
                lifecycle = self._lifecycle.get(record.id, namespace)
                if lifecycle is None:
                    lifecycle = LifecycleRecord(
                        memory_id=record.id,
                        namespace=namespace,
                        scope=record.scope,
                        state="active",
                        created_at=record.created_at,
                        updated_at=record.updated_at,
                    )
                if lifecycle.effective_state(now) != "active":
                    continue
                selected.append((record, lifecycle))
        selected.sort(
            key=lambda item: (
                -decayed_importance(item[0], item[1], now_ms=now, config=self._decay_config),
                -item[0].updated_at,
                item[0].id,
            )
        )
        return tuple(record for record, _ in selected[: max(0, limit)])

    async def get_memory(self, memory_id: str) -> MemoryRecord:
        record = await self._repository.get_memory(memory_id)
        if record is None:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        self._authorize_namespace(self._namespace(record.scope), record.scope)
        return record

    async def get_lifecycle(self, memory_id: str) -> LifecycleRecord:
        record = await self.get_memory(memory_id)
        namespace = self._namespace(record.scope)
        lifecycle = self._lifecycle.get(memory_id, namespace)
        if lifecycle is None:
            lifecycle = self._lifecycle.ensure(
                memory_id,
                namespace=namespace,
                scope=record.scope,
                now_ms=self._clock.now_ms(),
            )
        return lifecycle

    async def update_memory(
        self,
        memory_id: str,
        *,
        content: str | None = None,
        kind: MemoryKind | None = None,
        tags: Sequence[str] | None = None,
        importance: float | None = None,
        confidence: float | None = None,
        reason: str = "",
        actor: str = "durable",
    ) -> MemoryRecord:
        return await self._lifecycle_service.update(
            memory_id,
            content=content,
            kind=kind,
            tags=tags,
            importance=importance,
            confidence=confidence,
            reason=reason,
            actor=actor,
        )

    async def supersede_memory(
        self,
        memory_id: str,
        *,
        content: str,
        reason: str,
        kind: MemoryKind | None = None,
        tags: Sequence[str] | None = None,
        importance: float | None = None,
        confidence: float | None = None,
        actor: str = "durable",
    ) -> tuple[MemoryRecord, MemoryRecord]:
        return await self._lifecycle_service.supersede(
            memory_id,
            content=content,
            kind=kind,
            tags=tags,
            importance=importance,
            confidence=confidence,
            reason=reason,
            actor=actor,
        )

    async def archive(
        self, memory_id: str, *, reason: str, actor: str = "durable"
    ) -> LifecycleRecord:
        return await self._lifecycle_service.archive(memory_id, reason=reason, actor=actor)

    async def restore(
        self, memory_id: str, *, reason: str = "", actor: str = "durable"
    ) -> LifecycleRecord:
        return await self._lifecycle_service.restore(memory_id, reason=reason, actor=actor)

    async def set_validity(
        self,
        memory_id: str,
        *,
        valid_until: int | None,
        reason: str = "",
        actor: str = "durable",
    ) -> LifecycleRecord:
        return await self._lifecycle_service.set_validity(
            memory_id,
            valid_until=valid_until,
            reason=reason,
            actor=actor,
        )

    async def soft_delete(
        self, memory_id: str, *, reason: str, actor: str = "durable"
    ) -> LifecycleRecord:
        return await self._lifecycle_service.soft_delete(memory_id, reason=reason, actor=actor)

    async def purge(self, memory_id: str, *, reason: str, actor: str = "durable") -> None:
        await self._lifecycle_service.purge(memory_id, reason=reason, actor=actor)

    async def memory_versions(self, memory_id: str) -> tuple[MemoryVersion, ...]:
        record = await self.get_memory(memory_id)
        return self._versions.list(memory_id, self._namespace(record.scope))

    async def rebuild_index(
        self, *, scope: MemoryScope | None = None
    ) -> tuple[tuple[MemoryScope, IndexRepairReport], ...]:
        reports: list[tuple[MemoryScope, IndexRepairReport]] = []
        for current in self._selected_scopes(scope):
            namespace = self._namespace(current)
            records = await self._repository.list_memories(current)
            reports.append((current, await self._index.rebuild(namespace, records)))
        return tuple(reports)

    async def index_status(self, *, scope: MemoryScope | None = None) -> tuple[IndexStatus, ...]:
        statuses: list[IndexStatus] = []
        for current in self._selected_scopes(scope):
            namespace = self._namespace(current)
            records = await self._repository.list_memories(current)
            statuses.append(self._index.status(namespace, records))
        return tuple(statuses)

    async def maintenance(
        self,
        *,
        scope: MemoryScope | None = None,
        apply: bool = False,
    ) -> LifecycleMaintenanceReport:
        records: list[MemoryRecord] = []
        for current in self._selected_scopes(scope):
            records.extend(await self._repository.list_memories(current))
        return await self._lifecycle_service.maintenance(
            records,
            namespace_for=self._namespace,
            apply=apply,
        )

    # ------------------------------------------------------------ 多 Agent 协作

    def grant(
        self,
        *,
        grantee_id: str,
        grantee_kind: str,
        scope: MemoryScope,
        permissions: Sequence[MemoryPermission],
        owner_id: str | None = None,
        memory_ids: Sequence[str] = (),
        expires_at: int | None = None,
        source: str = "manual",
        actor: AgentIdentity | None = None,
    ) -> MemoryGrant:
        """签发共享授权。默认由用户身份执行，必须拥有 manage 权限。"""
        selected = actor if actor is not None else AgentIdentity.user()
        return self._grant_service.grant(
            selected,
            grantee_id=grantee_id,
            grantee_kind=grantee_kind,
            owner_id=self._owner_id(scope) if owner_id is None else owner_id,
            scope=scope,
            permissions=permissions,
            memory_ids=memory_ids,
            expires_at=expires_at,
            source=source,
        )

    def revoke_grant(
        self,
        grant_id: str,
        *,
        reason: str,
        actor: AgentIdentity | None = None,
    ) -> MemoryGrant:
        selected = actor if actor is not None else AgentIdentity.user()
        return self._grant_service.revoke(selected, grant_id, reason=reason)

    def list_grants(
        self,
        *,
        grantee_id: str | None = None,
        include_revoked: bool = False,
        limit: int = 200,
        actor: AgentIdentity | None = None,
    ) -> tuple[MemoryGrant, ...]:
        selected = actor if actor is not None else AgentIdentity.user()
        return self._grant_service.list(
            selected,
            grantee_id=grantee_id,
            include_revoked=include_revoked,
            limit=limit,
        )

    def sharing_status(
        self, *, actor: AgentIdentity | None = None
    ) -> tuple[tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]]:
        selected = actor if actor is not None else AgentIdentity.user()
        return self._grant_service.status(selected)

    def contribute(
        self,
        *,
        identity: AgentIdentity,
        content: str,
        kind: MemoryKind,
        scope: MemoryScope,
        evidence: Sequence[Evidence],
        tags: Sequence[str] = (),
        importance: float = 0.6,
        confidence: float = 0.6,
        task_ref: str = "",
        authorization_id: str | None = None,
    ) -> ContributionOutcome:
        return self._contribution_service.contribute(
            identity,
            content=content,
            kind=kind,
            scope=scope,
            evidence=evidence,
            tags=tags,
            importance=importance,
            confidence=confidence,
            task_ref=task_ref,
            authorization_id=authorization_id,
        )

    async def propose_contribution(
        self,
        contribution_id: str,
        *,
        identity: AgentIdentity,
    ) -> ConsolidationProposal:
        return await self._contribution_service.propose(identity, contribution_id)

    def list_contributions(
        self,
        *,
        agent_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
        actor: AgentIdentity | None = None,
    ) -> tuple[ContributionRecord, ...]:
        selected = actor if actor is not None else AgentIdentity.user()
        return self._contribution_service.list(
            selected,
            agent_id=agent_id,
            status=status,
            limit=limit,
        )

    def get_contribution(
        self,
        contribution_id: str,
        *,
        actor: AgentIdentity | None = None,
    ) -> ContributionRecord:
        selected = actor if actor is not None else AgentIdentity.user()
        return self._contribution_service.get(selected, contribution_id)

    async def shared_get(self, identity: AgentIdentity, memory_id: str) -> MemoryRecord:
        """按授权读取一条正式记忆。"""
        record = await self._repository.get_memory(memory_id)
        if record is None:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        if record.scope not in self._scopes:
            raise DurableNotFoundError(f"没有找到记忆 {memory_id!r}")
        grant = self._access.require(
            identity,
            "read",
            scope=record.scope,
            memory_id=memory_id,
            action="shared-read",
        )
        lifecycle = self._lifecycle.get(memory_id, self._namespace(record.scope))
        if lifecycle is not None and lifecycle.effective_state(self._clock.now_ms()) != "active":
            raise DurableNotFoundError(f"没有找到有效记忆 {memory_id!r}")
        if grant is not None:
            now = self._clock.now_ms()
            self._audit_repo.record(
                AuditEvent(
                    id=new_id("audit"),
                    actor_id=identity.id,
                    actor_kind=identity.kind,
                    action="shared-read",
                    target_type="memory",
                    target_id=memory_id,
                    scope=record.scope,
                    permission="read",
                    outcome="granted",
                    detail=f"grant={grant.id}",
                    created_at=now,
                    namespace=self._namespace(record.scope),
                )
            )
        return record

    async def shared_search(
        self,
        identity: AgentIdentity,
        text: str,
        *,
        scopes: Sequence[MemoryScope] = (),
        kinds: Sequence[MemoryKind] = (),
        limit: int | None = None,
    ) -> tuple[SharedMemoryHit, ...]:
        """按授权范围检索共享记忆。撤销授权之后不会继续返回结果。"""
        visible = set(self._access.visible_scopes(identity)) & set(self._scopes)
        requested = set(scopes) if scopes else visible
        allowed_scopes = tuple(sorted(visible & requested))
        if not allowed_scopes:
            return ()
        started = self._clock.now_ms()
        result = await self.retrieve(
            text=text,
            filters=RetrievalFilters(
                scopes=allowed_scopes,
                kinds=tuple(kinds),
            ),
            limit=limit,
        )
        hits: list[SharedMemoryHit] = []
        for hit in result.hits:
            if not self._access.allows(
                identity,
                "search",
                scope=hit.memory.scope,
                memory_id=hit.memory.id,
            ):
                continue
            grant = self._matching_grant_id(identity, hit.memory.scope, hit.memory.id)
            hits.append(
                SharedMemoryHit(
                    memory=hit.memory,
                    grant_id=grant,
                    owner_id=self._owner_id(hit.memory.scope),
                    permission="search",
                    score=hit.score,
                )
            )
        self._retrieval_usage.record(
            usage_id=new_id("usage"),
            agent_id=identity.id,
            namespace=self._governance_namespace(),
            scope=",".join(allowed_scopes),
            query_digest=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            hits=len(hits),
            latency_ms=max(0, self._clock.now_ms() - started),
            created_at=self._clock.now_ms(),
        )
        return tuple(hits)

    # ------------------------------------------------------------ 自动化与治理

    def automation_status(self) -> AutomationStatus:
        return self._automation_service.status()

    def automation_history(
        self,
        *,
        status: str | None = None,
        kind: str | None = None,
        limit: int = 100,
    ) -> tuple[AutomationJob, ...]:
        return self._automation_service.history(
            status=status,
            kind=kind,  # pyright: ignore[reportArgumentType]
            limit=limit,
        )

    async def automation_run(
        self,
        *,
        limit: int | None = None,
        actor: AgentIdentity | None = None,
    ) -> tuple[AutomationJob, ...]:
        selected = actor if actor is not None else AgentIdentity.user()
        return await self._automation_service.run_once(actor=selected, limit=limit)

    async def automation_extract(
        self,
        *,
        conversation: Conversation,
        scope: MemoryScope,
        trigger: AutomationTrigger = "manual",
        actor: AgentIdentity | None = None,
        force: bool = True,
    ) -> AutomationJob | None:
        selected = actor if actor is not None else AgentIdentity.user()
        return await self._automation_service.run_extraction_now(
            selected,
            conversation=conversation,
            scope=scope,
            trigger=trigger,
            force=force,
        )

    async def automation_consolidate(
        self,
        *,
        scope: MemoryScope,
        candidate_ids: Sequence[str] | None = None,
        trigger: AutomationTrigger = "manual",
        actor: AgentIdentity | None = None,
        force: bool = True,
    ) -> AutomationJob | None:
        selected = actor if actor is not None else AgentIdentity.user()
        return await self._automation_service.run_consolidation_now(
            selected,
            scope=scope,
            trigger=trigger,
            candidate_ids=candidate_ids,
            force=force,
        )

    def schedule_curator(
        self,
        *,
        scope: MemoryScope,
        trigger: AutomationTrigger = "scheduler",
        actor: AgentIdentity | None = None,
        force: bool = False,
        origin: str = "system",
    ) -> AutomationJob | None:
        """把 Curator 检查排入持久化任务队列，由 ``automation_run`` 或外部调度器执行。"""
        selected = actor if actor is not None else AgentIdentity.user()
        return self._automation_service.enqueue_curator(
            selected,
            scope=scope,
            trigger=trigger,
            force=force,
            origin=origin,
        )

    def schedule_maintenance(
        self,
        *,
        scope: MemoryScope,
        trigger: AutomationTrigger = "scheduler",
        actor: AgentIdentity | None = None,
        force: bool = False,
        origin: str = "system",
    ) -> AutomationJob | None:
        """把生命周期维护检查排入持久化任务队列。"""
        selected = actor if actor is not None else AgentIdentity.user()
        return self._automation_service.enqueue_maintenance(
            selected,
            scope=scope,
            trigger=trigger,
            force=force,
            origin=origin,
        )

    def automation_pause(self, *, actor: AgentIdentity | None = None) -> AutomationPolicy:
        selected = actor if actor is not None else AgentIdentity.user()
        return self._automation_service.pause(selected)

    def automation_resume(self, *, actor: AgentIdentity | None = None) -> AutomationPolicy:
        selected = actor if actor is not None else AgentIdentity.user()
        return self._automation_service.resume(selected)

    def automation_cancel(
        self, job_id: str, *, actor: AgentIdentity | None = None
    ) -> AutomationJob:
        selected = actor if actor is not None else AgentIdentity.user()
        return self._automation_service.cancel(selected, job_id)

    def automation_policy(self) -> AutomationPolicy:
        return self._automation_service.policy()

    def save_automation_policy(
        self,
        policy: AutomationPolicy,
        *,
        actor: AgentIdentity | None = None,
    ) -> AutomationPolicy:
        selected = actor if actor is not None else AgentIdentity.user()
        return self._automation_service.save_policy(selected, policy)

    async def run_curator(
        self,
        *,
        mode: CuratorMode = "manual",
        scope: MemoryScope | None = None,
        apply: bool = False,
        actor: AgentIdentity | None = None,
    ) -> CuratorReport:
        selected = (
            actor
            if actor is not None
            else AgentIdentity.curator(f"curator-{self._project_id}", scopes=self._scopes)
        )
        return await self._curator_service.run(selected, mode=mode, scope=scope, apply=apply)

    def curator_latest(self) -> CuratorReport | None:
        return self._curator_service.latest()

    def curator_report(self, run_id: str) -> CuratorReport:
        return self._curator_service.report(run_id)

    def curator_history(self, *, limit: int = 20) -> tuple[CuratorReport, ...]:
        return self._curator_service.history(limit=limit)

    def curator_counts(self) -> tuple[tuple[str, int], ...]:
        return self._curator_service.finding_counts()

    def audit_events(self, *, limit: int = 100) -> tuple[AuditEvent, ...]:
        return self._audit_repo.list(
            namespaces=self._metric_namespaces(),
            limit=limit,
        )

    async def quality_metrics(self) -> QualityMetrics:
        stats = self.stats()
        candidate_counts = dict(stats.candidates_by_status)
        proposal_counts = dict(stats.proposals_by_status)
        duplicates = 0
        for current in self._scopes:
            seen: set[str] = set()
            for record in await self._repository.list_memories(current):
                digest = content_digest(record.content)
                if digest in seen:
                    duplicates += 1
                else:
                    seen.add(digest)
        namespaces = self._governance_namespaces()
        metric_namespaces = self._metric_namespaces()
        contribution_total, contribution_adopted, contribution_rejected = (
            self._contribution_repo.counts(namespaces)
        )
        grant_active, grant_revoked = self._grants_repo.counts(namespaces)
        return quality_metrics(
            candidate_total=sum(candidate_counts.values()),
            candidate_pending=candidate_counts.get("pending", 0),
            candidate_applied=candidate_counts.get("applied", 0),
            candidate_rejected=candidate_counts.get("rejected", 0),
            proposal_total=sum(proposal_counts.values()),
            proposal_pending=proposal_counts.get("pending", 0),
            proposal_applied=proposal_counts.get("applied", 0),
            proposal_rejected=proposal_counts.get("rejected", 0),
            conflict_total=stats.conflicts,
            duplicate_memories=duplicates,
            contribution_total=contribution_total,
            contribution_adopted=contribution_adopted,
            contribution_rejected=contribution_rejected,
            grant_active=grant_active,
            grant_revoked=grant_revoked,
            retrieval_events=self._retrieval_usage.count(metric_namespaces),
            audit_events=self._audit_repo.count(metric_namespaces),
        )

    async def _run_curator_job(
        self,
        actor: AgentIdentity,
        mode: str,
        scope: MemoryScope | None,
    ) -> CuratorReport:
        return await self._curator_service.run(
            actor,
            mode=mode,  # pyright: ignore[reportArgumentType]
            scope=scope,
            apply=True,
        )

    async def _run_maintenance_job(
        self,
        actor: AgentIdentity,
        scope: MemoryScope | None,
    ) -> object:
        records: list[MemoryRecord] = []
        for current in self._selected_scopes(scope):
            self._access.require(actor, "read", scope=current, action="maintenance")
            records.extend(await self._repository.list_memories(current))
        return await self._lifecycle_service.maintenance(
            records,
            namespace_for=self._namespace,
            apply=False,
        )

    def _sync_contribution_proposal(
        self,
        proposal: ConsolidationProposal,
        applied_memory_ids: dict[str, str] | None,
    ) -> None:
        self._contribution_service.sync_proposal(
            proposal,
            applied_memory_ids=applied_memory_ids,
        )

    def _sync_candidate_rejection(self, candidate_id: str, namespace: str) -> None:
        self._contribution_service.mark_candidate_rejected(
            candidate_id,
            namespace=namespace,
        )

    def _automation_policy_value(self) -> AutomationPolicy:
        return self._automation_service.policy()

    def _automation_candidates(self, scope: MemoryScope) -> tuple[MemoryCandidate, ...]:
        return self._candidates.list(
            namespace=self._namespace(scope),
            scope=scope,
            status="pending",
            limit=1_000,
        )

    def _matching_grant_id(
        self,
        identity: AgentIdentity,
        scope: MemoryScope,
        memory_id: str,
    ) -> str | None:
        for grant in self._access.active_grants(identity):
            if grant.allows(
                "search",
                scope=scope,
                memory_id=memory_id,
                now_ms=self._clock.now_ms(),
            ):
                return grant.id
        return None

    def _owner_id(self, scope: MemoryScope) -> str:
        if scope == "user":
            return "user"
        if scope == "project":
            return f"project-{self._project_id}"
        if self._session_id is None:
            raise DurableValidationError("session 范围需要 session_id")
        return f"session-{self._session_id}"

    def _selected_scopes(self, scope: MemoryScope | None) -> tuple[MemoryScope, ...]:
        if scope is None:
            return self._scopes
        if scope not in self._scopes:
            raise DurableValidationError(f"当前 Manager 不能访问 {scope} 范围")
        return (scope,)

    def _namespace(self, scope: MemoryScope) -> str:
        if scope not in self._scopes:
            raise DurableValidationError(f"当前 Manager 不能访问 {scope} 范围")
        if scope == "user":
            return "user"
        if scope == "project":
            return f"project:{self._project_id}"
        if self._session_id is None:
            raise DurableValidationError("session 范围需要 session_id")
        return f"session:{self._session_id}"

    def _governance_namespace(self) -> str:
        return f"project:{self._project_id}"

    def _governance_namespaces(self) -> tuple[str, ...]:
        return tuple(self._namespace(scope) for scope in self._scopes)

    def _metric_namespaces(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self._governance_namespaces(), self._governance_namespace())))

    def _authorize_namespace(self, namespace: str, scope: MemoryScope) -> None:
        if scope not in self._scopes or namespace != self._namespace(scope):
            raise DurableNotFoundError("记录不属于当前项目的可访问范围")


def _default_identity(
    *,
    project_id: str,
    session_id: str | None,
    scopes: tuple[MemoryScope, ...],
    writable: bool,
) -> AgentIdentity:
    """未显式提供身份时，按 Manager 的读写能力生成一个稳定身份。"""
    suffix = hashlib.sha256(f"{project_id}:{session_id or ''}".encode()).hexdigest()[:12]
    if writable:
        return AgentIdentity.main_agent(
            f"main-{suffix}",
            scopes=scopes,
            session_id=session_id,
        )
    parent = hashlib.sha256(project_id.encode("utf-8")).hexdigest()[:12]
    return AgentIdentity.subagent(
        f"subagent-{suffix}",
        parent_id=f"main-{parent}",
        session_id=session_id,
        scopes=scopes,
    )
