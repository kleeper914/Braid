"""Durable 记忆管理的公共门面。

Manager 把提取、候选、整合、审批与来源查询组织成一组明确动作。它不实现 SQL、
不直接读写正式记忆，也不持有模型客户端；这些职责分别落在仓库、服务与注入的
``MemoryRepository`` / ``MemoryExtractor``。
"""

from __future__ import annotations

from collections.abc import Sequence

from braid_durable.approval import ApprovalService
from braid_durable.clock import Clock, SystemClock
from braid_durable.consolidation import ConsolidationService
from braid_durable.errors import (
    DurableNotFoundError,
    DurableStateError,
    DurableValidationError,
)
from braid_durable.extraction import ExtractionService
from braid_durable.models import (
    CANDIDATE_STATUSES,
    MEMORY_SCOPES,
    PROPOSAL_STATUSES,
    CandidateStatus,
    ConsolidationOutcome,
    ConsolidationProposal,
    Conversation,
    DurableStats,
    ExtractionOutcome,
    ExtractionRecord,
    MemoryCandidate,
    MemoryHistory,
    MemoryScope,
    ProposalChangeRef,
    ProposalExecution,
    ProposalStatus,
    ProvenanceRecord,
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
from braid_durable.storage import DurableDatabase

__all__ = ["DurableMemoryManager"]


class DurableMemoryManager:
    """长期记忆管理的公共入口。"""

    def __init__(
        self,
        *,
        database: DurableDatabase,
        repository: MemoryRepository,
        extractor: MemoryExtractor,
        project_id: str,
        session_id: str | None = None,
        scopes: Sequence[MemoryScope] = ("user", "project"),
        clock: Clock | None = None,
        min_confidence: float = 0.55,
        max_candidates: int = 20,
        max_conversation_chars: int = 48_000,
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
        database.initialize()
        self._extractions = ExtractionRepository(database)
        self._candidates = CandidateRepository(database)
        self._proposals = ProposalRepository(database)
        self._provenance = ProvenanceRepository(database)
        self._stats = StatsRepository(database)
        self._extraction_service = ExtractionService(
            extractions=self._extractions,
            candidates=self._candidates,
            repository=repository,
            extractor=extractor,
            clock=self._clock,
            min_confidence=min_confidence,
            max_candidates=max_candidates,
            max_conversation_chars=max_conversation_chars,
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

    @property
    def scopes(self) -> tuple[MemoryScope, ...]:
        return self._scopes

    @property
    def database(self) -> DurableDatabase:
        return self._database

    async def extract(
        self,
        conversation: Conversation,
        *,
        scope: MemoryScope = "project",
    ) -> ExtractionOutcome:
        """从标准化会话提取候选并持久化。"""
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
    ) -> MemoryCandidate:
        """把候选标记为已批准。批准本身不写入正式记忆。"""
        candidate = self.get_candidate(candidate_id)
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
    ) -> MemoryCandidate:
        """拒绝候选。已拒绝的候选重复拒绝是幂等的。"""
        if not reason.strip():
            raise DurableValidationError("拒绝候选必须给出原因")
        candidate = self.get_candidate(candidate_id)
        if candidate.status == "rejected":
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
        return self._candidates.update(
            candidate_id,
            status="rejected",
            updated_at=now,
            review_note=f"reviewer={reviewer}" if reviewer else None,
            rejection_reason=reason,
            provenance=[provenance],
            expected_statuses=("pending", "approved", "failed"),
        )

    async def consolidate(
        self,
        *,
        scope: MemoryScope = "project",
        candidate_ids: Sequence[str] | None = None,
    ) -> ConsolidationOutcome:
        """把候选与正式记忆比较，生成待审批提案。"""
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
    ) -> ProposalExecution:
        """批准并执行提案。重复批准不会重复写入。"""
        self.get_proposal(proposal_id)
        return await self._approval_service.approve(
            proposal_id,
            reviewer=reviewer,
            note=note,
        )

    def reject_proposal(
        self,
        proposal_id: str,
        *,
        reason: str,
        reviewer: str = "",
    ) -> ConsolidationProposal:
        """拒绝提案。已拒绝的提案重复拒绝是幂等的。"""
        if not reason.strip():
            raise DurableValidationError("拒绝提案必须给出原因")
        self.get_proposal(proposal_id)
        return self._approval_service.reject(
            proposal_id,
            reviewer=reviewer,
            reason=reason,
        )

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
        )

    def stats(self, *, scope: MemoryScope | None = None) -> DurableStats:
        """Durable 状态计数。"""
        extractions = 0
        candidate_counts: dict[CandidateStatus, int] = {status: 0 for status in CANDIDATE_STATUSES}
        proposal_counts: dict[ProposalStatus, int] = {status: 0 for status in PROPOSAL_STATUSES}
        conflicts = 0
        provenance_records = 0
        for current in self._selected_scopes(scope):
            namespace = self._namespace(current)
            extractions += self._stats.extractions(namespace=namespace)
            for status, count in self._candidates.counts(namespace=namespace):
                candidate_counts[status] += count
            for status, count in self._proposals.counts(namespace=namespace):
                proposal_counts[status] += count
            conflicts += len(self._proposals.conflicts(namespace=namespace, scope=current))
            provenance_records += self._provenance.count(namespace=namespace)
        return DurableStats(
            extractions=extractions,
            candidates_by_status=tuple(candidate_counts.items()),
            proposals_by_status=tuple(proposal_counts.items()),
            conflicts=conflicts,
            provenance_records=provenance_records,
        )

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

    def _authorize_namespace(self, namespace: str, scope: MemoryScope) -> None:
        if scope not in self._scopes or namespace != self._namespace(scope):
            raise DurableNotFoundError("记录不属于当前项目的可访问范围")
