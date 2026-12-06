"""``/memory`` 的高级命令：提取、候选、整合、审批与来源查询。

这个模块只在确认 ``braid_durable`` 可导入后加载。它把 REPL 与 TUI 共用的命令
解析、业务调用和文本格式集中在这里，界面只提供 :class:`DurablePresenter`。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from braid_ai.types import AssistantMessage, ToolResultMessage, UserMessage
from braid_ai.wire import content_text
from braid_coding_agent.memory.durable_adapter import build_durable_manager
from braid_coding_agent.memory.durable_support import DURABLE_ACTIONS
from braid_coding_agent.memory.presentation import KIND_LABELS, SCOPE_LABELS
from braid_coding_agent.session.entries import SessionMessageEntry, ms_from_iso
from braid_durable import (
    CANDIDATE_STATUSES,
    MEMORY_SCOPES,
    PROPOSAL_STATUSES,
    CandidateStatus,
    ConsolidationOutcome,
    ConsolidationProposal,
    Conversation,
    ConversationTurn,
    DurableError,
    DurableMemoryManager,
    DurableStats,
    DurableValidationError,
    ExtractionOutcome,
    ExtractionRecord,
    MemoryCandidate,
    MemoryHistory,
    MemoryScope,
    ProposalExecution,
    ProposalStatus,
    ProposedChange,
    ProvenanceRecord,
)

if TYPE_CHECKING:
    from braid_ai.models import Models
    from braid_ai.utils.clock import Clock
    from braid_coding_agent.session.agent_session import AgentSession

__all__ = [
    "DURABLE_ACTIONS",
    "DurableCommandService",
    "DurablePresenter",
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
        if last <= 0:
            raise DurableValidationError("提取轮数必须大于 0")
        turns: list[ConversationTurn] = []
        for entry in self._session.session.build_context_entries():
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
            conversation_id=self._session.session.get_session_id(),
            turns=tuple(selected),
            metadata=(("session", self._session.session.get_session_id()),),
        )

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

    def stats(self, scope: MemoryScope | None = None) -> DurableStats:
        return self.manager.stats(scope=scope)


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
            presenter.section(f"记忆 {history.memory_id} 的来源：")
            _present_provenance(history.provenance, presenter)
            for ref in history.changes:
                presenter.notice(f"提案 {ref.proposal_id} · {ref.proposal_status}")
                _present_change(ref.change, presenter)
        case "stats":
            scope = parse_scope(args)
            _present_stats(service.stats(scope), presenter)
        case _:
            raise DurableValidationError(f"未知的高级记忆命令：{action}")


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


def _present_stats(stats: DurableStats, presenter: DurablePresenter) -> None:
    presenter.section("Durable 记忆统计：")
    presenter.write_line(f"提取记录：{stats.extractions}")
    candidates = " · ".join(f"{status} {count}" for status, count in stats.candidates_by_status)
    proposals = " · ".join(f"{status} {count}" for status, count in stats.proposals_by_status)
    presenter.write_line(f"候选：{candidates}")
    presenter.write_line(f"提案：{proposals}")
    presenter.write_line(f"待处理冲突：{stats.conflicts} · 来源记录：{stats.provenance_records}")


def _time(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1_000).strftime("%Y-%m-%d %H:%M:%S")
