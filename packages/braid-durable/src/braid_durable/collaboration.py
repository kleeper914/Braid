"""共享授权与 Agent 记忆贡献。

贡献只生成受控的 Candidate，正式写入仍然经过 Consolidation、Proposal 与 Approval。
共享授权不允许包含 ``manage``，撤销之后后续访问立即被拒绝。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from braid_durable.access import MemoryAccessService
from braid_durable.clock import Clock
from braid_durable.consolidation import ConsolidationService
from braid_durable.errors import (
    DurableNotFoundError,
    DurableStateError,
    DurableValidationError,
)
from braid_durable.extraction import is_sensitive_text
from braid_durable.governance import (
    AgentIdentity,
    AuditEvent,
    ContributionOutcome,
    ContributionRecord,
    MemoryGrant,
    MemoryPermission,
)
from braid_durable.governance_repository import (
    AuditRepository,
    ContributionRepository,
    GrantRepository,
)
from braid_durable.models import (
    MEMORY_KINDS,
    CandidateDraft,
    ConsolidationProposal,
    Evidence,
    ExtractionRecord,
    MemoryCandidate,
    MemoryKind,
    MemoryScope,
    ProvenanceRecord,
    content_digest,
    new_id,
)
from braid_durable.repositories import CandidateRepository, ExtractionRepository

__all__ = ["ContributionService", "GrantService"]


class GrantService:
    """共享授权的签发、撤销与查询。"""

    def __init__(
        self,
        *,
        grants: GrantRepository,
        access: MemoryAccessService,
        audit: AuditRepository,
        clock: Clock,
        scopes: tuple[MemoryScope, ...],
        namespace_for: Callable[[MemoryScope], str],
    ) -> None:
        self._grants = grants
        self._access = access
        self._audit = audit
        self._clock = clock
        self._scopes = scopes
        self._namespace_for = namespace_for

    def grant(
        self,
        issuer: AgentIdentity,
        *,
        grantee_id: str,
        grantee_kind: str,
        owner_id: str,
        scope: MemoryScope,
        permissions: Sequence[MemoryPermission],
        memory_ids: Sequence[str] = (),
        expires_at: int | None = None,
        source: str = "manual",
    ) -> MemoryGrant:
        if scope not in self._scopes:
            raise DurableValidationError(f"当前 Manager 不能访问 {scope} 范围")
        self._access.require(issuer, "manage", scope=scope, action="grant")
        if grantee_id == issuer.id:
            raise DurableValidationError("授权发起者不能把权限授予自己")
        now = self._clock.now_ms()
        namespace = self._namespace_for(scope)
        grant = MemoryGrant(
            id=new_id("grant"),
            grantee_id=grantee_id,
            grantee_kind=grantee_kind,  # pyright: ignore[reportArgumentType]
            owner_id=owner_id,
            scope=scope,
            namespace=namespace,
            permissions=tuple(permissions),
            memory_ids=tuple(memory_ids),
            issued_by=issuer.id,
            issued_at=now,
            expires_at=expires_at,
            source=source,
        )
        stored = self._grants.create(grant)
        self._audit.record(
            AuditEvent(
                id=new_id("audit"),
                actor_id=issuer.id,
                actor_kind=issuer.kind,
                action="grant",
                target_type="agent",
                target_id=grantee_id,
                scope=scope,
                permission="manage",
                outcome="granted",
                detail=f"grant={stored.id} permissions={','.join(stored.permissions)}",
                created_at=now,
                namespace=namespace,
            )
        )
        return stored

    def revoke(
        self,
        actor: AgentIdentity,
        grant_id: str,
        *,
        reason: str,
    ) -> MemoryGrant:
        grant = self._grants.get(grant_id)
        if grant.namespace not in self._allowed_namespaces():
            raise DurableNotFoundError(f"没有找到共享授权 {grant_id!r}")
        self._access.require(actor, "manage", scope=grant.scope, action="revoke-grant")
        if not reason.strip():
            raise DurableValidationError("撤销共享授权必须给出原因")
        now = self._clock.now_ms()
        revoked = self._grants.revoke(grant_id, now_ms=now, reason=reason)
        self._audit.record(
            AuditEvent(
                id=new_id("audit"),
                actor_id=actor.id,
                actor_kind=actor.kind,
                action="revoke-grant",
                target_type="grant",
                target_id=grant_id,
                scope=grant.scope,
                permission="manage",
                outcome="revoked",
                detail=reason,
                created_at=now,
                namespace=grant.namespace,
            )
        )
        return revoked

    def list(
        self,
        actor: AgentIdentity,
        *,
        grantee_id: str | None = None,
        include_revoked: bool = False,
        limit: int = 200,
    ) -> tuple[MemoryGrant, ...]:
        can_manage = actor.kind == "user" or any(
            self._access.allows(actor, "manage", scope=scope)
            for scope in self._access.visible_scopes(actor)
        )
        if not can_manage:
            if grantee_id is not None and grantee_id != actor.id:
                raise DurableValidationError("只能查询自己的共享授权")
            grantee_id = actor.id
        return self._grants.list(
            grantee_id=grantee_id,
            grantee_kind=None if can_manage else actor.kind,
            include_revoked=include_revoked,
            namespaces=self._allowed_namespaces(),
            limit=limit,
        )

    def status(
        self, actor: AgentIdentity
    ) -> tuple[tuple[tuple[str, int], ...], tuple[tuple[str, int], ...]]:
        """返回 ``(授权对象计数, 权限计数)``。只统计当前身份可见的授权。"""
        grants = self.list(actor, include_revoked=True)
        by_kind: dict[str, int] = {}
        by_permission: dict[str, int] = {}
        for grant in grants:
            by_kind[grant.grantee_kind] = by_kind.get(grant.grantee_kind, 0) + 1
            for permission in grant.permissions:
                by_permission[permission] = by_permission.get(permission, 0) + 1
        return tuple(sorted(by_kind.items())), tuple(sorted(by_permission.items()))

    def _allowed_namespaces(self) -> tuple[str, ...]:
        return tuple(self._namespace_for(scope) for scope in self._scopes)


class ContributionService:
    """Agent 贡献进入 Candidate 与 Proposal 的受控通道。"""

    def __init__(
        self,
        *,
        contributions: ContributionRepository,
        extractions: ExtractionRepository,
        candidates: CandidateRepository,
        consolidation: ConsolidationService,
        grants: GrantRepository,
        access: MemoryAccessService,
        audit: AuditRepository,
        clock: Clock,
        scopes: tuple[MemoryScope, ...],
        namespace_for: Callable[[MemoryScope], str],
    ) -> None:
        self._contributions = contributions
        self._extractions = extractions
        self._candidates = candidates
        self._consolidation = consolidation
        self._grants = grants
        self._access = access
        self._audit = audit
        self._clock = clock
        self._scopes = scopes
        self._namespace_for = namespace_for

    def contribute(
        self,
        identity: AgentIdentity,
        *,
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
        if kind not in MEMORY_KINDS:
            raise DurableValidationError(f"未知的记忆类别: {kind!r}")
        if scope not in self._scopes:
            raise DurableValidationError(f"当前 Manager 不能访问 {scope} 范围")
        if not evidence:
            raise DurableValidationError("Agent 贡献必须附带至少一条来源证据")
        if is_sensitive_text(content) or any(is_sensitive_text(item.quote) for item in evidence):
            raise DurableValidationError("Agent 贡献可能包含敏感信息，已拒绝保存")
        grant = self._access.require(
            identity,
            "contribute",
            scope=scope,
            action="contribute",
        )
        if authorization_id is not None:
            self._require_authorization(
                identity,
                authorization_id,
                scope=scope,
                permission="contribute",
            )
            if grant is None or grant.id != authorization_id:
                grant = self._grants.get(authorization_id)
        draft = CandidateDraft(
            content=content,
            kind=kind,
            scope=scope,
            tags=tuple(tags),
            importance=importance,
            confidence=confidence,
            source_kind="agent",
            source_detail=f"agent={identity.id} kind={identity.kind}",
            evidence=tuple(evidence),
        )
        now = self._clock.now_ms()
        contribution_id = new_id("contrib")
        extraction_id = new_id("ext")
        candidate_id = new_id("cand")
        namespace = self._namespace_for(scope)
        extraction = ExtractionRecord(
            id=extraction_id,
            conversation_id=contribution_id,
            scope=scope,
            namespace=namespace,
            source_digest=content_digest(draft.content),
            extractor="agent-contribution",
            source_available=True,
            created_at=now,
            candidate_count=1,
        )
        candidate = MemoryCandidate(
            id=candidate_id,
            content=draft.content,
            kind=draft.kind,
            scope=draft.scope,
            namespace=namespace,
            tags=draft.tags,
            importance=draft.importance,
            confidence=draft.confidence,
            source_kind="agent",
            source_detail=draft.source_detail,
            evidence=draft.evidence,
            extraction_id=extraction_id,
            status="pending",
            created_at=now,
            updated_at=now,
        )
        provenance = ProvenanceRecord(
            id=new_id("prov"),
            action="extracted",
            source_type="system",
            created_at=now,
            candidate_id=candidate_id,
            extraction_id=extraction_id,
            source_id=f"agent:{identity.id}",
            source_locator=task_ref or None,
            evidence_quote=evidence[0].quote,
            detail=f"agent={identity.id} kind={identity.kind}",
            source_available=True,
            namespace=namespace,
        )
        record = ContributionRecord(
            id=contribution_id,
            agent_id=identity.id,
            agent_kind=identity.kind,
            parent_agent_id=identity.parent_id,
            session_id=identity.session_id,
            scope=scope,
            namespace=namespace,
            task_ref=task_ref,
            authorization_id=None if grant is None else grant.id,
            status="pending",
            candidate_id=candidate_id,
            proposal_id=None,
            adopted_memory_id=None,
            created_at=now,
            updated_at=now,
        )
        _, stored, created_count, _ = self._extractions.create_with_candidates(
            extraction,
            (candidate,),
            (provenance,),
        )
        if not stored:
            raise DurableStateError("贡献没有产生候选")
        stored_candidate = stored[0]
        if created_count == 0:
            record = ContributionRecord(
                id=record.id,
                agent_id=record.agent_id,
                agent_kind=record.agent_kind,
                parent_agent_id=record.parent_agent_id,
                session_id=record.session_id,
                scope=record.scope,
                namespace=record.namespace,
                task_ref=record.task_ref,
                authorization_id=record.authorization_id,
                status="pending",
                candidate_id=stored_candidate.id,
                proposal_id=None,
                adopted_memory_id=None,
                created_at=now,
                updated_at=now,
            )
        self._contributions.create(record)
        self._audit.record(
            AuditEvent(
                id=new_id("audit"),
                actor_id=identity.id,
                actor_kind=identity.kind,
                action="contribute",
                target_type="candidate",
                target_id=stored_candidate.id,
                scope=scope,
                permission="contribute",
                outcome="accepted",
                detail=f"contribution={record.id} reused={created_count == 0}",
                created_at=now,
                namespace=namespace,
            )
        )
        return ContributionOutcome(
            contribution=record,
            candidate=stored_candidate,
            reused=created_count == 0,
        )

    async def propose(
        self,
        identity: AgentIdentity,
        contribution_id: str,
    ) -> ConsolidationProposal:
        record = self._contributions.get(contribution_id)
        if record.scope not in self._scopes:
            raise DurableNotFoundError(f"没有找到记忆贡献 {contribution_id!r}")
        if record.agent_id != identity.id or record.agent_kind != identity.kind:
            raise DurableValidationError("只能为自己提交的贡献生成提案")
        namespace = self._namespace_for(record.scope)
        if record.namespace != namespace:
            raise DurableValidationError("贡献不属于当前项目的命名空间")
        self._access.require(
            identity,
            "propose",
            scope=record.scope,
            action="propose-contribution",
        )
        if record.status not in ("pending", "proposed"):
            raise DurableStateError(
                f"贡献 {contribution_id} 的状态是 {record.status}，不能生成提案"
            )
        candidate = self._candidates.get(record.candidate_id)
        if candidate.namespace != namespace:
            raise DurableValidationError("候选不属于当前项目的命名空间")
        if candidate.status not in ("pending", "approved"):
            raise DurableStateError(
                f"候选 {candidate.id} 的状态是 {candidate.status}，不能生成提案"
            )
        outcome = await self._consolidation.run(
            namespace=namespace,
            scope=record.scope,
            candidate_ids=(candidate.id,),
        )
        now = self._clock.now_ms()
        self._contributions.update(
            contribution_id,
            status="proposed",
            proposal_id=outcome.proposal.id,
            updated_at=now,
        )
        return outcome.proposal

    def list(
        self,
        actor: AgentIdentity,
        *,
        agent_id: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> tuple[ContributionRecord, ...]:
        if actor.kind != "user":
            if agent_id is not None and agent_id != actor.id:
                raise DurableValidationError("只能查询自己的记忆贡献")
            agent_id = actor.id
        return self._contributions.list(
            agent_id=agent_id,
            agent_kind=None if actor.kind == "user" else actor.kind,
            status=status,  # pyright: ignore[reportArgumentType]
            namespaces=self._allowed_namespaces(),
            limit=limit,
        )

    def get(self, actor: AgentIdentity, contribution_id: str) -> ContributionRecord:
        record = self._contributions.get(contribution_id)
        if record.namespace not in self._allowed_namespaces():
            raise DurableNotFoundError(f"没有找到记忆贡献 {contribution_id!r}")
        if actor.kind != "user" and (
            record.agent_id != actor.id or record.agent_kind != actor.kind
        ):
            raise DurableNotFoundError(f"没有找到记忆贡献 {contribution_id!r}")
        return record

    def mark_candidate_rejected(self, candidate_id: str, *, namespace: str) -> None:
        """候选被拒绝后，把对应贡献同步为最终状态。"""
        now = self._clock.now_ms()
        for record in self._contributions.for_candidate(candidate_id, namespace=namespace):
            if record.status in ("pending", "proposed"):
                self._contributions.update(
                    record.id,
                    status="rejected",
                    updated_at=now,
                )

    def sync_proposal(
        self,
        proposal: ConsolidationProposal,
        *,
        applied_memory_ids: dict[str, str] | None = None,
    ) -> None:
        """提案状态变化后同步贡献的采纳结果。"""
        if proposal.status not in ("applied", "rejected", "failed"):
            return
        now = self._clock.now_ms()
        for record in self._contributions.for_proposal(
            proposal.id,
            namespace=proposal.namespace,
        ):
            if proposal.status == "applied":
                memory_id = (
                    None
                    if applied_memory_ids is None
                    else applied_memory_ids.get(record.candidate_id)
                )
                self._contributions.update(
                    record.id,
                    status="adopted" if memory_id is not None else "failed",
                    adopted_memory_id=memory_id,
                    updated_at=now,
                )
            elif proposal.status == "rejected":
                self._contributions.update(
                    record.id,
                    status="rejected",
                    updated_at=now,
                )
            else:
                self._contributions.update(
                    record.id,
                    status="failed",
                    updated_at=now,
                )

    def _require_authorization(
        self,
        identity: AgentIdentity,
        authorization_id: str,
        *,
        scope: MemoryScope,
        permission: MemoryPermission,
    ) -> None:
        grant = self._grants.get(authorization_id)
        if grant.grantee_id != identity.id:
            raise DurableValidationError("授权 id 不属于当前 Agent")
        if grant.grantee_kind != identity.kind:
            raise DurableValidationError("授权 id 不属于当前 Agent 类型")
        if not grant.allows(
            permission,
            scope=scope,
            memory_id=None,
            now_ms=self._clock.now_ms(),
        ):
            raise DurableValidationError("授权 id 不允许当前操作")
        if grant.namespace != self._namespace_for(scope):
            raise DurableValidationError("授权 id 不属于当前项目范围")

    def _allowed_namespaces(self) -> tuple[str, ...]:
        return tuple(self._namespace_for(scope) for scope in self._scopes)
