"""Memory Curator：长期记忆质量检查与受控维护。

Curator 只做检查与建议。自动归档和自动拒绝低质量候选必须由策略显式开启；
Curator 不能修改策略，也不能获得审批或授权管理权限。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from itertools import pairwise

from braid_durable.access import MemoryAccessService
from braid_durable.clock import Clock
from braid_durable.config import DecayConfig, LifecycleConfig
from braid_durable.errors import (
    DurableError,
    DurableStateError,
    DurableValidationError,
    MemoryAccessDeniedError,
)
from braid_durable.governance import (
    AgentIdentity,
    AuditEvent,
    AutomationPolicy,
    CuratorFinding,
    CuratorMode,
    CuratorReport,
    CuratorStatus,
)
from braid_durable.governance_repository import AuditRepository, CuratorRepository
from braid_durable.index import MemoryIndex
from braid_durable.lifecycle import (
    LifecycleRepository,
    LifecycleService,
    decayed_importance,
)
from braid_durable.models import (
    MemoryRecord,
    MemoryScope,
    content_digest,
    new_id,
)
from braid_durable.protocol import MemoryRepository
from braid_durable.provenance import build_provenance, extracted_record
from braid_durable.repositories import CandidateRepository, ProposalRepository, ProvenanceRepository

__all__ = ["CuratorService"]


class CuratorService:
    """按统一治理逻辑执行检查、建议与有限的自动维护。"""

    def __init__(
        self,
        *,
        repository: MemoryRepository,
        lifecycle: LifecycleRepository,
        lifecycle_service: LifecycleService,
        index: MemoryIndex,
        candidates: CandidateRepository,
        proposals: ProposalRepository,
        provenance: ProvenanceRepository,
        curator: CuratorRepository,
        audit: AuditRepository,
        access: MemoryAccessService,
        clock: Clock,
        policy_provider: Callable[[], AutomationPolicy],
        scopes: tuple[MemoryScope, ...],
        namespace_for: Callable[[MemoryScope], str],
        run_namespace: str,
        decay_config: DecayConfig,
        lifecycle_config: LifecycleConfig,
        contribution_sync: Callable[[str, str], None] | None = None,
    ) -> None:
        self._repository = repository
        self._lifecycle = lifecycle
        self._lifecycle_service = lifecycle_service
        self._index = index
        self._candidates = candidates
        self._proposals = proposals
        self._provenance = provenance
        self._curator = curator
        self._audit = audit
        self._access = access
        self._clock = clock
        self._policy_provider = policy_provider
        self._scopes = scopes
        self._namespace_for = namespace_for
        self._run_namespace = run_namespace
        self._decay_config = decay_config
        self._lifecycle_config = lifecycle_config
        self._contribution_sync = contribution_sync

    async def run(
        self,
        actor: AgentIdentity,
        *,
        mode: CuratorMode,
        scope: MemoryScope | None = None,
        apply: bool = False,
    ) -> CuratorReport:
        if actor.kind not in ("curator", "user"):
            raise MemoryAccessDeniedError("只有 Curator 或用户能执行记忆质量检查")
        if mode not in ("manual", "event", "scheduled", "maintenance"):
            raise DurableValidationError(f"未知的 Curator 模式: {mode!r}")
        policy = self._policy_provider()
        if not policy.curator_enabled:
            raise DurableStateError("自动化策略已关闭 Curator")
        selected = self._selected_scopes(scope, policy)
        for current in selected:
            self._access.require(actor, "read", scope=current, action="curator-run")
            if apply:
                self._access.require(actor, "propose", scope=current, action="curator-apply")
        run_id = new_id("cur")
        started = self._clock.now_ms()
        self._curator.create_run(
            run_id=run_id,
            mode=mode,
            scope=scope,
            namespace=self._run_namespace,
            started_at=started,
        )
        findings: list[CuratorFinding] = []
        scanned = 0
        applied_count = 0
        try:
            for current in selected:
                records = list(await self._repository.list_memories(current))
                scanned += len(records)
                findings.extend(await self._inspect_scope(current, records, run_id, policy))
            findings = findings[: policy.curator_max_findings]
            if apply:
                findings, applied_count = await self._apply_findings(actor, findings, policy)
        except DurableError as exc:
            return self._persist_report(
                actor,
                run_id=run_id,
                mode=mode,
                scope=scope,
                started=started,
                scanned=scanned,
                findings=findings,
                applied_count=applied_count,
                status="failed",
                error=str(exc),
            )
        except Exception as exc:
            self._persist_report(
                actor,
                run_id=run_id,
                mode=mode,
                scope=scope,
                started=started,
                scanned=scanned,
                findings=findings,
                applied_count=applied_count,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
            )
            raise
        return self._persist_report(
            actor,
            run_id=run_id,
            mode=mode,
            scope=scope,
            started=started,
            scanned=scanned,
            findings=findings,
            applied_count=applied_count,
            status="succeeded",
            error="",
        )

    def _persist_report(
        self,
        actor: AgentIdentity,
        *,
        run_id: str,
        mode: CuratorMode,
        scope: MemoryScope | None,
        started: int,
        scanned: int,
        findings: Sequence[CuratorFinding],
        applied_count: int,
        status: CuratorStatus,
        error: str,
    ) -> CuratorReport:
        report = CuratorReport(
            id=run_id,
            mode=mode,
            status=status,
            scope=scope,
            namespace=self._run_namespace,
            started_at=started,
            finished_at=self._clock.now_ms(),
            scanned=scanned,
            findings=tuple(findings),
            applied_count=applied_count,
            error=error,
        )
        self._curator.complete_run(report)
        self._audit.record(
            AuditEvent(
                id=new_id("audit"),
                actor_id=actor.id,
                actor_kind=actor.kind,
                action="curator-run",
                target_type="curator-run",
                target_id=run_id,
                scope="" if scope is None else scope,
                permission="read",
                outcome=report.status,
                detail=f"scanned={scanned} findings={len(findings)} applied={applied_count}",
                created_at=self._clock.now_ms(),
                namespace=self._run_namespace,
            )
        )
        return report

    def latest(self) -> CuratorReport | None:
        return self._curator.latest(namespace=self._run_namespace)

    def report(self, run_id: str) -> CuratorReport:
        return self._curator.get(run_id, namespace=self._run_namespace)

    def history(self, *, limit: int = 20) -> tuple[CuratorReport, ...]:
        return self._curator.list(namespace=self._run_namespace, limit=limit)

    def finding_counts(self) -> tuple[tuple[str, int], ...]:
        return self._curator.counts(namespace=self._run_namespace)

    async def _inspect_scope(
        self,
        scope: MemoryScope,
        records: list[MemoryRecord],
        run_id: str,
        policy: AutomationPolicy,
    ) -> list[CuratorFinding]:
        now = self._clock.now_ms()
        namespace = self._namespace_for(scope)
        lifecycles = self._lifecycle.get_many([record.id for record in records], namespace)
        findings: list[CuratorFinding] = []

        by_digest: dict[str, list[MemoryRecord]] = {}
        for record in records:
            by_digest.setdefault(content_digest(record.content), []).append(record)
        for group in by_digest.values():
            if len(group) < 2:
                continue
            findings.append(
                self._finding(
                    run_id,
                    category="duplicate",
                    severity="high",
                    scope=scope,
                    memory_ids=tuple(record.id for record in group),
                    description="存在内容完全相同的正式记忆",
                    recommendation="保留一条并归档其余重复记忆",
                )
            )

        for index, left in enumerate(records):
            for right in records[index + 1 :]:
                if content_digest(left.content) == content_digest(right.content):
                    continue
                if _jaccard(_tokens(left.content), _tokens(right.content)) >= 0.9:
                    findings.append(
                        self._finding(
                            run_id,
                            category="near_duplicate",
                            severity="warning",
                            scope=scope,
                            memory_ids=(left.id, right.id),
                            description="两条记忆高度相似",
                            recommendation="检查是否可以合并",
                        )
                    )

        for record in records:
            lifecycle = lifecycles.get(record.id)
            state = "active" if lifecycle is None else lifecycle.effective_state(now)
            if state == "expired":
                findings.append(
                    self._finding(
                        run_id,
                        category="expired",
                        severity="warning",
                        scope=scope,
                        memory_ids=(record.id,),
                        description="记忆已经超过有效期",
                        recommendation="确认是否归档或更新有效期",
                    )
                )
            if state == "active" and lifecycle is not None:
                importance = decayed_importance(
                    record,
                    lifecycle,
                    now_ms=now,
                    config=self._decay_config,
                )
                age_ms = now - record.updated_at
                if (
                    importance < self._lifecycle_config.archive_importance_threshold
                    and age_ms > self._lifecycle_config.archive_after_days * 86_400_000
                ):
                    findings.append(
                        self._finding(
                            run_id,
                            category="archive_candidate",
                            severity="info",
                            scope=scope,
                            memory_ids=(record.id,),
                            description="记忆重要性衰减到较低水平",
                            recommendation="确认是否归档",
                        )
                    )
            if record.confidence < 0.4:
                findings.append(
                    self._finding(
                        run_id,
                        category="low_confidence",
                        severity="warning",
                        scope=scope,
                        memory_ids=(record.id,),
                        description=f"记忆置信度为 {record.confidence:.2f}",
                        recommendation="补充来源或重新确认",
                    )
                )
            provenance = self._provenance.for_memory(record.id, namespace=namespace)
            if not provenance:
                findings.append(
                    self._finding(
                        run_id,
                        category="missing_provenance",
                        severity="warning",
                        scope=scope,
                        memory_ids=(record.id,),
                        description="记忆没有来源记录",
                        recommendation="补充来源或确认是否保留",
                    )
                )
            elif not any(item.source_available for item in provenance):
                findings.append(
                    self._finding(
                        run_id,
                        category="unavailable_provenance",
                        severity="warning",
                        scope=scope,
                        memory_ids=(record.id,),
                        description="记忆的来源已经不可用",
                        recommendation="重新确认事实或补充来源",
                    )
                )

        status = self._index.status(namespace, records)
        if status.missing or status.stale or status.orphaned or status.dirty:
            findings.append(
                self._finding(
                    run_id,
                    category="index_issue",
                    severity="warning",
                    scope=scope,
                    memory_ids=(),
                    description=(
                        f"索引不一致：缺失 {status.missing}，过期 {status.stale}，"
                        f"孤立 {status.orphaned}"
                    ),
                    recommendation="执行 /memory rebuild-index",
                )
            )

        for proposal in self._proposals.conflicts(namespace=namespace, scope=scope):
            findings.append(
                self._finding(
                    run_id,
                    category="conflict",
                    severity="high",
                    scope=scope,
                    memory_ids=proposal.target_memory_ids,
                    proposal_ids=(proposal.id,),
                    description=proposal.conflict_summary or "存在未解决的记忆冲突",
                    recommendation="人工审阅冲突提案",
                )
            )

        for candidate in self._candidates.list(
            namespace=namespace,
            scope=scope,
            status="pending",
            limit=200,
        ):
            if candidate.confidence < 0.4 or len(candidate.content) < 20:
                findings.append(
                    self._finding(
                        run_id,
                        category="low_quality_candidate",
                        severity="info",
                        scope=scope,
                        candidate_ids=(candidate.id,),
                        description="候选置信度低或内容过短",
                        recommendation="审阅后拒绝或补充证据",
                    )
                )
        return findings

    async def _apply_findings(
        self,
        actor: AgentIdentity,
        findings: list[CuratorFinding],
        policy: AutomationPolicy,
    ) -> tuple[list[CuratorFinding], int]:
        now = self._clock.now_ms()
        applied: list[CuratorFinding] = []
        count = 0
        for finding in findings:
            if finding.category == "archive_candidate" and policy.curator_auto_archive:
                for memory_id in finding.memory_ids:
                    await self._lifecycle_service.archive(
                        memory_id,
                        reason="curator: 重要性衰减",
                        actor=actor.id,
                    )
                    count += 1
                applied.append(_replace_finding(finding, auto_applied=True, created_at=now))
                continue
            if (
                finding.category == "low_quality_candidate"
                and policy.curator_auto_reject_low_quality
            ):
                for candidate_id in finding.candidate_ids:
                    candidate = self._candidates.get(candidate_id)
                    if candidate.namespace != self._namespace_for(finding.scope):
                        raise DurableValidationError("候选不属于当前项目的命名空间")
                    source = extracted_record(self._provenance.for_candidate(candidate_id))
                    self._candidates.update(
                        candidate_id,
                        status="rejected",
                        updated_at=now,
                        rejection_reason="curator: 低质量候选",
                        provenance=(
                            build_provenance(
                                action="candidate_rejected",
                                candidate=candidate,
                                extracted=source,
                                now=now,
                                detail="curator: 低质量候选",
                            ),
                        ),
                        expected_statuses=("pending",),
                    )
                    if self._contribution_sync is not None:
                        self._contribution_sync(
                            candidate_id,
                            self._namespace_for(finding.scope),
                        )
                    count += 1
                applied.append(_replace_finding(finding, auto_applied=True, created_at=now))
                continue
            applied.append(finding)
        return applied, count

    def _finding(
        self,
        run_id: str,
        *,
        category: str,
        severity: str,
        scope: MemoryScope,
        memory_ids: Sequence[str] = (),
        candidate_ids: Sequence[str] = (),
        proposal_ids: Sequence[str] = (),
        description: str,
        recommendation: str,
    ) -> CuratorFinding:
        return CuratorFinding(
            id=new_id("find"),
            run_id=run_id,
            category=category,  # pyright: ignore[reportArgumentType]
            severity=severity,  # pyright: ignore[reportArgumentType]
            scope=scope,
            memory_ids=tuple(memory_ids),
            candidate_ids=tuple(candidate_ids),
            proposal_ids=tuple(proposal_ids),
            description=description,
            recommendation=recommendation,
            auto_applied=False,
            created_at=self._clock.now_ms(),
        )

    def _selected_scopes(
        self,
        scope: MemoryScope | None,
        policy: AutomationPolicy,
    ) -> tuple[MemoryScope, ...]:
        allowed: tuple[MemoryScope, ...] = tuple(
            current for current in self._scopes if current in policy.allowed_scopes
        )
        if scope is None:
            return allowed
        if scope not in allowed:
            raise DurableValidationError(f"当前 Manager 不能访问 {scope} 范围")
        return (scope,)


def _replace_finding(
    finding: CuratorFinding,
    *,
    auto_applied: bool,
    created_at: int,
) -> CuratorFinding:
    return CuratorFinding(
        id=finding.id,
        run_id=finding.run_id,
        category=finding.category,
        severity=finding.severity,
        scope=finding.scope,
        memory_ids=finding.memory_ids,
        candidate_ids=finding.candidate_ids,
        proposal_ids=finding.proposal_ids,
        description=finding.description,
        recommendation=finding.recommendation,
        auto_applied=auto_applied,
        created_at=created_at,
    )


def _tokens(text: str) -> set[str]:
    folded = text.casefold()
    words = set(re.findall(r"[a-z0-9_]+", folded))
    cjk = [char for char in folded if "\u4e00" <= char <= "\u9fff"]
    words.update(left + right for left, right in pairwise(cjk))
    return words


def _jaccard(left: set[str], right: set[str]) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    return len(left & right) / len(union)
