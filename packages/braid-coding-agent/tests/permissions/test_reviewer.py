"""``auto`` 模式的独立审核器：证据、固定决策表与失败关闭。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from braid_ai.models import Models
from braid_ai.providers.faux import FauxProvider, faux_message, faux_text, faux_thinking
from braid_coding_agent.permissions.engine import build_request
from braid_coding_agent.permissions.model import (
    PermissionPrompt,
    ReviewerSettings,
)
from braid_coding_agent.permissions.presentation import request_work
from braid_coding_agent.permissions.reviewer import ReviewerAgent
from braid_coding_agent.permissions.risk import assess_request


def make_reviewer(
    workspace: Path,
    responses: list[Any],
    *,
    messages: list[Any] | None = None,
    settings: ReviewerSettings | None = None,
) -> ReviewerAgent:
    faux = FauxProvider(chunk_size=(8, 8))
    faux.set_responses(responses)
    models = Models()
    models.set_provider(faux)
    reviewer = ReviewerAgent(
        settings=settings or ReviewerSettings(),
        models=models,
        model=faux.get_model(),
        cwd=str(workspace),
    )
    reviewer.bind_messages(lambda: list(messages or []))
    return reviewer


def prompt_for(workspace: Path, tool: str, args: dict[str, Any]) -> PermissionPrompt:
    request = build_request(tool, "call_1", args, str(workspace))
    return PermissionPrompt(
        request=request,
        reason="命中规则（ask）",
        rule="Bash",
        mode="auto",
        work=request_work(request),
        risk=assess_request(request),
    )


def outcome(
    *,
    risk: str = "low",
    authorization: str = "high",
    decision: str = "allow",
    reason: str = "范围明确",
) -> str:
    return json.dumps(
        {
            "risk": risk,
            "authorization": authorization,
            "decision": decision,
            "reason": reason,
            "reasons": ["证据一"],
        }
    )


async def test_low_risk_is_approved_for_one_call(tmp_path: Path) -> None:
    reviewer = make_reviewer(tmp_path, [faux_message(outcome())])

    answer = await reviewer.review(prompt_for(tmp_path, "bash", {"command": "git status"}), None)

    assert answer.scope == "once"
    assert answer.review is not None
    assert answer.review.risk == "low"
    assert answer.review.decision == "allow"


async def test_high_risk_without_authorization_is_denied() -> None:
    workspace = Path("/repo")
    reviewer = make_reviewer(
        workspace,
        [faux_message(outcome(risk="high", authorization="low", decision="allow"))],
    )

    answer = await reviewer.review(
        prompt_for(workspace, "bash", {"command": "git push origin main"}), None
    )

    assert answer.scope == "deny"
    assert answer.review is not None
    assert answer.review.decision == "deny"


async def test_critical_risk_is_denied_even_with_high_authorization() -> None:
    workspace = Path("/repo")
    reviewer = make_reviewer(
        workspace,
        [faux_message(outcome(risk="critical", authorization="high", decision="allow"))],
    )

    answer = await reviewer.review(prompt_for(workspace, "bash", {"command": "rm -rf /"}), None)

    assert answer.scope == "deny"
    assert answer.review is not None
    assert answer.review.decision == "deny"


async def test_static_critical_risk_cannot_be_downgraded_by_the_reviewer() -> None:
    workspace = Path("/repo")
    reviewer = make_reviewer(
        workspace,
        [faux_message(outcome(risk="low", authorization="high", decision="allow"))],
    )

    answer = await reviewer.review(prompt_for(workspace, "bash", {"command": "rm -rf /"}), None)

    assert answer.scope == "deny"
    assert answer.review is not None
    assert answer.review.risk == "critical"
    assert answer.review.decision == "deny"


async def test_invalid_json_fails_closed() -> None:
    workspace = Path("/repo")
    reviewer = make_reviewer(workspace, [faux_message("我觉得可以批准")])

    answer = await reviewer.review(
        prompt_for(workspace, "webfetch", {"url": "https://example.com"}), None
    )

    assert answer.scope == "deny"
    assert "Reviewer 调用失败" in answer.note


async def test_payload_contains_visible_transcript_and_workspace_evidence(
    tmp_path: Path,
) -> None:
    (tmp_path / "notes.txt").write_text("工作区证据正文", encoding="utf-8")
    captured: list[str] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del options, state, model
        captured.append(context.messages[-1].content)
        return faux_message(outcome())

    reviewer = make_reviewer(
        tmp_path,
        [capture],
        messages=[faux_message([faux_thinking("不应出现的隐藏推理"), faux_text("已展示的结论")])],
    )

    await reviewer.review(prompt_for(tmp_path, "read", {"path": "notes.txt"}), None)

    assert captured
    payload = captured[0]
    assert "已展示的结论" in payload
    assert "不应出现的隐藏推理" not in payload
    assert "工作区证据正文" in payload
    assert "执行目录：" in payload


async def test_disabled_reviewer_denies() -> None:
    workspace = Path("/repo")
    reviewer = make_reviewer(
        workspace,
        [],
        settings=ReviewerSettings(enabled=False),
    )

    answer = await reviewer.review(
        prompt_for(workspace, "webfetch", {"url": "https://example.com"}), None
    )

    assert answer.scope == "deny"
    assert "禁用" in answer.note


async def test_reviewer_uses_the_bound_current_model(tmp_path: Path) -> None:
    faux = FauxProvider(chunk_size=(8, 8))
    seen: list[str] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del context, options, state
        seen.append(model.id)
        return faux_message(outcome())

    faux.set_responses([capture])
    models = Models()
    models.set_provider(faux)
    first = faux.get_model()
    second = replace(first, id="faux-2", name="Faux 2")
    reviewer = ReviewerAgent(
        settings=ReviewerSettings(),
        models=models,
        model=first,
        cwd=str(tmp_path),
    )
    reviewer.bind_messages(lambda: [])
    reviewer.bind_model(lambda: second)

    await reviewer.review(prompt_for(tmp_path, "read", {"path": "notes.txt"}), None)

    assert seen == ["faux-2"]


async def test_evidence_only_reads_the_configured_byte_budget(tmp_path: Path) -> None:
    (tmp_path / "large.txt").write_text("A" * 10000, encoding="utf-8")
    captured: list[str] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del options, state, model
        captured.append(context.messages[-1].content)
        return faux_message(outcome())

    reviewer = make_reviewer(
        tmp_path,
        [capture],
        settings=ReviewerSettings(max_evidence_bytes=32),
    )

    await reviewer.review(prompt_for(tmp_path, "read", {"path": "large.txt"}), None)

    assert captured
    assert "A" * 32 in captured[0]
    assert "A" * 33 not in captured[0]
