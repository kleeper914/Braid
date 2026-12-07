"""提案审批与正式记忆写入。

审批只记录决定，不直接改正式记忆；执行阶段才通过 ``MemoryRepository`` 写入。
每个变更单独记录结果，写入失败时提案停在 ``failed``，已成功的变更不会被重复写入，
重试从失败项继续。
"""

from __future__ import annotations

from braid_durable.clock import Clock
from braid_durable.errors import (
    DurableError,
    DurableStateError,
    ProposalConflictError,
)
from braid_durable.models import (
    ApprovalRecord,
    ChangeResult,
    ConsolidationProposal,
    MemoryCandidate,
    MemoryDraft,
    MemoryRecord,
    MemoryUpdate,
    ProposalExecution,
    ProposedChange,
    ProvenanceAction,
    ProvenanceRecord,
    new_id,
)
from braid_durable.protocol import MemoryRepository
from braid_durable.provenance import build_provenance, extracted_record
from braid_durable.repositories import (
    CandidateRepository,
    ProposalRepository,
    ProvenanceRepository,
)

__all__ = ["ApprovalService"]


class ApprovalService:
    """审批、拒绝与执行提案。"""

    def __init__(
        self,
        *,
        proposals: ProposalRepository,
        candidates: CandidateRepository,
        provenance: ProvenanceRepository,
        repository: MemoryRepository,
        clock: Clock,
    ) -> None:
        self._proposals = proposals
        self._candidates = candidates
        self._provenance = provenance
        self._repository = repository
        self._clock = clock

    async def approve(
        self,
        proposal_id: str,
        *,
        reviewer: str = "",
        note: str = "",
    ) -> ProposalExecution:
        proposal = self._proposals.get(proposal_id)
        if proposal.status == "rejected":
            raise DurableStateError(f"提案 {proposal_id} 已被拒绝，不能执行")
        if proposal.status == "applied":
            return self._execution(proposal)
        if proposal.status == "pending":
            if proposal.has_conflicts:
                raise ProposalConflictError(
                    f"提案 {proposal_id} 包含冲突变更，不能自动写入；请拒绝该提案后手动处理冲突"
                )
            self._assert_candidates_executable(proposal)
            now = max(self._clock.now_ms(), proposal.created_at)
            approval = ApprovalRecord(
                id=new_id("apr"),
                proposal_id=proposal.id,
                decision="approved",
                reviewer=reviewer,
                note=note,
                created_at=now,
            )
            provenance = [
                self._provenance_record(
                    candidate_id,
                    action="approved",
                    proposal=proposal,
                    approval_id=approval.id,
                    detail=f"reviewer={reviewer}",
                )
                for candidate_id in proposal.candidate_ids
            ]
            self._proposals.record_approval(approval, provenance)
            proposal = self._proposals.get(proposal.id)
        elif proposal.status in ("approved", "failed"):
            approval = self._proposals.approval_for(proposal.id)
            if approval is None:
                raise DurableStateError(f"提案 {proposal.id} 没有审批记录，状态不一致")
        else:
            raise DurableStateError(f"提案 {proposal.id} 的状态 {proposal.status} 不能批准")
        return await self._apply(proposal)

    def reject(
        self,
        proposal_id: str,
        *,
        reviewer: str = "",
        reason: str,
    ) -> ConsolidationProposal:
        proposal = self._proposals.get(proposal_id)
        if proposal.status == "rejected":
            return proposal
        if proposal.status in ("approved", "applied", "failed"):
            raise DurableStateError(
                f"提案 {proposal_id} 已经批准或执行，不能再拒绝；失败提案可以保留等待重试"
            )
        now = max(self._clock.now_ms(), proposal.created_at)
        approval = ApprovalRecord(
            id=new_id("apr"),
            proposal_id=proposal.id,
            decision="rejected",
            reviewer=reviewer,
            note=reason,
            created_at=now,
        )
        provenance = [
            self._provenance_record(
                candidate_id,
                action="rejected",
                proposal=proposal,
                approval_id=approval.id,
                detail=f"reviewer={reviewer} reason={reason}",
            )
            for candidate_id in proposal.candidate_ids
        ]
        self._proposals.record_approval(approval, provenance)
        for candidate_id in proposal.candidate_ids:
            candidate = self._candidates.get(candidate_id)
            if candidate.status in ("pending", "approved"):
                self._candidates.clear_proposal(
                    candidate_id,
                    proposal_id=proposal.id,
                    updated_at=now,
                )
        return self._proposals.get(proposal.id)

    def execution(self, proposal_id: str) -> ProposalExecution:
        """读取提案当前的逐项执行结果。"""
        return self._execution(self._proposals.get(proposal_id))

    def _assert_candidates_executable(self, proposal: ConsolidationProposal) -> None:
        for candidate_id in proposal.candidate_ids:
            candidate = self._candidates.get(candidate_id)
            if candidate.status == "rejected":
                raise DurableStateError(
                    f"候选 {candidate_id} 已被拒绝，提案 {proposal.id} 不能执行"
                )
            if candidate.status == "applied":
                raise DurableStateError(
                    f"候选 {candidate_id} 已经写入正式记忆，提案 {proposal.id} 不能重复执行"
                )

    async def _apply(self, proposal: ConsolidationProposal) -> ProposalExecution:
        if proposal.has_conflicts:
            raise ProposalConflictError(f"提案 {proposal.id} 包含冲突变更，不能自动写入")
        existing = {result.change_index: result for result in self._proposals.results(proposal.id)}
        for change in proposal.changes:
            current = existing.get(change.index)
            if current is not None and current.status == "applied":
                continue
            try:
                memory = await self._apply_change(proposal, change)
            except DurableError as exc:
                self._record_failure(proposal, change, str(exc))
                for remaining in proposal.changes[change.index + 1 :]:
                    self._record_skipped(proposal, remaining, "前序变更失败，本次未执行")
                return self._execution(self._proposals.get(proposal.id))
            self._record_success(proposal, change, memory)
        self._proposals.set_status(
            proposal.id,
            "applied",
            reviewed_at=max(self._clock.now_ms(), proposal.created_at),
        )
        return self._execution(self._proposals.get(proposal.id))

    async def _apply_change(
        self, proposal: ConsolidationProposal, change: ProposedChange
    ) -> MemoryRecord | None:
        candidate = self._candidates.get(change.candidate_id)
        if change.operation == "noop":
            if change.target_memory_id is None:
                raise DurableStateError("无操作变更缺少目标记忆")
            return await self._repository.get_memory(change.target_memory_id)
        if change.operation == "add":
            return await self._apply_add(proposal, change, candidate)
        if change.operation in ("update", "merge", "supersede"):
            return await self._apply_update(proposal, change)
        raise DurableStateError(f"变更 {change.index} 的操作 {change.operation} 不能执行")

    async def _apply_add(
        self,
        proposal: ConsolidationProposal,
        change: ProposedChange,
        candidate: MemoryCandidate,
    ) -> MemoryRecord:
        marker = f"durable:{proposal.id}:{change.index}"
        memories = await self._repository.list_memories(proposal.scope)
        recovered = next((memory for memory in memories if marker in memory.source_detail), None)
        if recovered is not None:
            return recovered
        after = change.after
        if after is None:
            raise DurableStateError("新增变更缺少修改后状态")
        source_detail = _with_marker(marker, candidate.source_detail)
        return await self._repository.add_memory(
            MemoryDraft(
                content=after.content,
                kind=after.kind,
                scope=proposal.scope,
                tags=after.tags,
                importance=after.importance,
                confidence=after.confidence,
                source_kind=candidate.source_kind,
                source_detail=source_detail,
            )
        )

    async def _apply_update(
        self, proposal: ConsolidationProposal, change: ProposedChange
    ) -> MemoryRecord:
        if change.target_memory_id is None or change.after is None:
            raise DurableStateError("修改类变更缺少目标记忆或修改后状态")
        if change.expected_updated_at is None:
            raise DurableStateError("修改类变更缺少版本标记")
        current = await self._repository.get_memory(change.target_memory_id)
        if current is None:
            raise DurableStateError(f"目标记忆 {change.target_memory_id} 已经不存在")
        after = change.after
        if (
            current.content == after.content
            and current.kind == after.kind
            and current.tags == after.tags
            and current.importance == after.importance
            and current.confidence == after.confidence
        ):
            return current
        if current.updated_at != change.expected_updated_at:
            raise DurableStateError(
                f"目标记忆 {current.id} 已被其他操作修改"
                f"（版本 {current.updated_at}，提案基于 {change.expected_updated_at}）"
            )
        return await self._repository.update_memory(
            current.id,
            MemoryUpdate(
                content=after.content,
                kind=after.kind,
                tags=after.tags,
                importance=after.importance,
                confidence=after.confidence,
                expected_updated_at=change.expected_updated_at,
            ),
        )

    def _record_success(
        self,
        proposal: ConsolidationProposal,
        change: ProposedChange,
        memory: MemoryRecord | None,
    ) -> None:
        now = max(self._clock.now_ms(), proposal.created_at)
        memory_id = None if memory is None else memory.id
        if memory_id is None:
            raise DurableStateError(f"变更 {change.index} 没有返回正式记忆")
        self._proposals.record_change_result(
            ChangeResult(
                proposal_id=proposal.id,
                change_index=change.index,
                status="applied",
                memory_id=memory_id,
                applied_at=now,
            ),
            [
                self._provenance_record(
                    change.candidate_id,
                    action="applied",
                    proposal=proposal,
                    memory_id=memory_id,
                    detail=f"operation={change.operation}",
                )
            ],
        )
        self._candidates.update(
            change.candidate_id,
            status="applied",
            updated_at=now,
            applied_memory_id=memory_id,
            expected_statuses=("pending", "approved", "failed"),
        )

    def _record_failure(
        self,
        proposal: ConsolidationProposal,
        change: ProposedChange,
        error: str,
    ) -> None:
        now = max(self._clock.now_ms(), proposal.created_at)
        self._proposals.record_change_result(
            ChangeResult(
                proposal_id=proposal.id,
                change_index=change.index,
                status="failed",
                error=error,
                applied_at=now,
            ),
            [
                self._provenance_record(
                    change.candidate_id,
                    action="failed",
                    proposal=proposal,
                    detail=f"operation={change.operation} error={error}",
                )
            ],
        )
        self._candidates.update(
            change.candidate_id,
            status="failed",
            updated_at=now,
            expected_statuses=("pending", "approved", "failed"),
        )
        self._proposals.set_status(proposal.id, "failed")

    def _record_skipped(
        self,
        proposal: ConsolidationProposal,
        change: ProposedChange,
        reason: str,
    ) -> None:
        now = max(self._clock.now_ms(), proposal.created_at)
        self._proposals.record_change_result(
            ChangeResult(
                proposal_id=proposal.id,
                change_index=change.index,
                status="skipped",
                error=reason,
                applied_at=now,
            ),
            [
                self._provenance_record(
                    change.candidate_id,
                    action="skipped",
                    proposal=proposal,
                    detail=f"operation={change.operation} reason={reason}",
                )
            ],
        )

    def _execution(self, proposal: ConsolidationProposal) -> ProposalExecution:
        stored = {result.change_index: result for result in self._proposals.results(proposal.id)}
        results = tuple(
            stored.get(
                change.index,
                ChangeResult(
                    proposal_id=proposal.id,
                    change_index=change.index,
                    status="pending",
                ),
            )
            for change in proposal.changes
        )
        applied = sum(1 for result in results if result.status == "applied")
        failed = sum(1 for result in results if result.status == "failed")
        skipped = sum(1 for result in results if result.status == "skipped")
        return ProposalExecution(
            proposal=proposal,
            results=results,
            applied_count=applied,
            failed_count=failed,
            skipped_count=skipped,
        )

    def _provenance_record(
        self,
        candidate_id: str,
        *,
        action: ProvenanceAction,
        proposal: ConsolidationProposal,
        approval_id: str | None = None,
        memory_id: str | None = None,
        detail: str,
    ) -> ProvenanceRecord:
        source = self._provenance.for_candidate(candidate_id)
        first = extracted_record(source)
        candidate = self._candidates.get(candidate_id)
        return build_provenance(
            action=action,
            candidate=candidate,
            extracted=first,
            now=self._clock.now_ms(),
            memory_id=memory_id,
            proposal_id=proposal.id,
            approval_id=approval_id,
            detail=detail,
        )


def _with_marker(marker: str, source_detail: str) -> str:
    remaining = 500 - len(marker) - 1
    if remaining <= 0:
        return marker[:500]
    suffix = source_detail[:remaining].strip()
    return marker if not suffix else f"{marker} {suffix}"
