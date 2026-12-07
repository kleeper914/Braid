"""来源记录的构造。

候选的原始来源信息只在 ``extracted`` 记录里保存一次；后续审批、提案与写入记录
引用同一条候选，并复制必要的来源标识与证据定位。这样历史链完整，又不用反复保存
整段会话。
"""

from __future__ import annotations

from braid_durable.models import (
    MemoryCandidate,
    ProvenanceAction,
    ProvenanceRecord,
    new_id,
)

__all__ = ["build_provenance", "extracted_record"]


def extracted_record(records: tuple[ProvenanceRecord, ...]) -> ProvenanceRecord | None:
    """取候选最早的提取来源记录。"""
    return next((record for record in records if record.action == "extracted"), None)


def build_provenance(
    *,
    action: ProvenanceAction,
    candidate: MemoryCandidate,
    extracted: ProvenanceRecord | None,
    now: int,
    memory_id: str | None = None,
    proposal_id: str | None = None,
    approval_id: str | None = None,
    detail: str = "",
) -> ProvenanceRecord:
    """按候选与提取来源构造一条来源记录。"""
    return ProvenanceRecord(
        id=new_id("prov"),
        action=action,
        source_type="conversation" if extracted is not None else "system",
        created_at=now,
        memory_id=memory_id,
        candidate_id=candidate.id,
        extraction_id=candidate.extraction_id,
        proposal_id=proposal_id,
        approval_id=approval_id,
        source_id=None if extracted is None else extracted.source_id,
        source_locator=None if extracted is None else extracted.source_locator,
        evidence_quote="" if extracted is None else extracted.evidence_quote,
        detail=detail,
        source_available=False if extracted is None else extracted.source_available,
        namespace=candidate.namespace,
    )
