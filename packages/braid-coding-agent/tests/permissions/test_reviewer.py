"""``auto`` 模式的独立审核器：证据、固定决策表与失败关闭。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from braid_ai.models import Models
from braid_ai.providers.faux import (
    FauxProvider,
    faux_message,
    faux_text,
    faux_thinking,
    faux_tool_call,
)
from braid_ai.transcript import get_current_tools
from braid_ai.types import SystemMessage, TextContent, ToolResultMessage
from braid_coding_agent.permissions.engine import PermissionEngine, build_request
from braid_coding_agent.permissions.model import (
    PermissionPrompt,
    PermissionSettings,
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

    assert answer.scope == "once", answer.note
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
    assert "审批原因：命中规则（ask）" in payload
    assert "命中规则：Bash" in payload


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


async def test_reviewer_clamps_thinking_to_the_lowest_supported_level(tmp_path: Path) -> None:
    faux = FauxProvider(chunk_size=(8, 8))
    seen: list[str | None] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del context, state, model
        seen.append(None if options is None else options.reasoning)
        return faux_message(outcome())

    faux.set_responses([capture])
    models = Models()
    models.set_provider(faux)
    model = replace(
        faux.get_model(),
        reasoning=True,
        thinking_levels=("off", "high"),
        default_effort="high",
    )
    reviewer = ReviewerAgent(
        settings=ReviewerSettings(thinking_level="minimal"),
        models=models,
        model=model,
        cwd=str(tmp_path),
    )
    reviewer.bind_messages(lambda: [])

    await reviewer.review(prompt_for(tmp_path, "read", {"path": "notes.txt"}), None)

    assert seen == ["off"]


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


def result_text(message: ToolResultMessage) -> str:
    block = message.content[0]
    assert isinstance(block, TextContent)
    return block.text


async def test_reviewer_reads_extra_evidence_through_the_read_tool(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("print('hello')\n", encoding="utf-8")
    contexts: list[list[Any]] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del options, state, model
        contexts.append(list(context.messages))
        if len(contexts) == 1:
            return faux_message(
                [faux_tool_call("read_evidence", {"path": "src/app.py"}, id="read_1")],
                stop_reason="toolUse",
            )
        return faux_message(outcome(risk="medium", authorization="high"))

    reviewer = make_reviewer(tmp_path, [capture, capture])
    answer = await reviewer.review(
        prompt_for(tmp_path, "bash", {"command": "python src/app.py"}), None
    )

    assert answer.scope == "once", answer.note
    assert len(contexts) == 2
    system = contexts[0][0]
    assert isinstance(system, SystemMessage)
    assert isinstance(system.content, str)
    assert "数据外泄" in system.content
    assert "凭据探测" in system.content
    assert "长期削弱安全设置" in system.content
    assert "破坏性动作" in system.content
    assert system.tools_added is not None
    assert [tool.name for tool in system.tools_added] == ["read_evidence"]
    result = contexts[1][-1]
    assert isinstance(result, ToolResultMessage)
    assert "print('hello')" in result_text(result)


async def test_read_tool_refuses_paths_outside_the_workspace(tmp_path: Path) -> None:
    contexts: list[list[Any]] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del options, state, model
        contexts.append(list(context.messages))
        if len(contexts) == 1:
            return faux_message(
                [faux_tool_call("read_evidence", {"path": "/etc/hosts"}, id="read_1")],
                stop_reason="toolUse",
            )
        return faux_message(outcome())

    reviewer = make_reviewer(tmp_path, [capture, capture])
    answer = await reviewer.review(
        prompt_for(tmp_path, "bash", {"command": "cat /etc/hosts"}), None
    )

    assert answer.scope == "once", answer.note
    result = contexts[1][-1]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert "工作区之外" in result_text(result)


async def test_read_tool_refuses_credential_paths(tmp_path: Path) -> None:
    (tmp_path / ".env.local").write_text("SECRET=1\n", encoding="utf-8")
    contexts: list[list[Any]] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del options, state, model
        contexts.append(list(context.messages))
        if len(contexts) == 1:
            return faux_message(
                [faux_tool_call("read_evidence", {"path": ".env.local"}, id="read_1")],
                stop_reason="toolUse",
            )
        return faux_message(outcome())

    reviewer = make_reviewer(tmp_path, [capture, capture])
    answer = await reviewer.review(
        prompt_for(tmp_path, "bash", {"command": "cat .env.local"}), None
    )

    assert answer.scope == "once", answer.note
    result = contexts[1][-1]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert "敏感" in result_text(result) or "凭据" in result_text(result)


async def test_read_tool_refuses_repository_internals(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[remote]\n", encoding="utf-8")
    contexts: list[list[Any]] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del options, state, model
        contexts.append(list(context.messages))
        if len(contexts) == 1:
            return faux_message(
                [faux_tool_call("read_evidence", {"path": ".git/config"}, id="read_1")],
                stop_reason="toolUse",
            )
        return faux_message(outcome())

    reviewer = make_reviewer(tmp_path, [capture, capture])
    answer = await reviewer.review(
        prompt_for(tmp_path, "bash", {"command": "cat .git/config"}), None
    )

    assert answer.scope == "once", answer.note
    result = contexts[1][-1]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert "敏感" in result_text(result) or "凭据" in result_text(result)


async def test_read_tool_refuses_uppercase_credential_paths(tmp_path: Path) -> None:
    (tmp_path / ".SSH").mkdir()
    (tmp_path / ".SSH" / "id_rsa").write_text("secret\n", encoding="utf-8")
    contexts: list[list[Any]] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del options, state, model
        contexts.append(list(context.messages))
        if len(contexts) == 1:
            return faux_message(
                [faux_tool_call("read_evidence", {"path": ".SSH/id_rsa"}, id="read_1")],
                stop_reason="toolUse",
            )
        return faux_message(outcome())

    reviewer = make_reviewer(tmp_path, [capture, capture])
    answer = await reviewer.review(prompt_for(tmp_path, "bash", {"command": "cat notes.txt"}), None)

    assert answer.scope == "once", answer.note
    result = contexts[1][-1]
    assert isinstance(result, ToolResultMessage)
    assert result.is_error is True
    assert "敏感" in result_text(result) or "凭据" in result_text(result)


async def test_read_tool_honors_the_evidence_file_budget(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("A", encoding="utf-8")
    (tmp_path / "b.txt").write_text("B", encoding="utf-8")
    contexts: list[list[Any]] = []

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        del options, state, model
        contexts.append(list(context.messages))
        if len(contexts) == 1:
            return faux_message(
                [
                    faux_tool_call("read_evidence", {"path": "a.txt"}, id="read_1"),
                    faux_tool_call("read_evidence", {"path": "b.txt"}, id="read_2"),
                ],
                stop_reason="toolUse",
            )
        return faux_message(outcome())

    reviewer = make_reviewer(
        tmp_path,
        [capture, capture],
        settings=ReviewerSettings(max_evidence_files=1),
    )
    answer = await reviewer.review(
        prompt_for(tmp_path, "bash", {"command": "cat a.txt b.txt"}), None
    )

    assert answer.scope == "once", answer.note
    results = [message for message in contexts[1] if isinstance(message, ToolResultMessage)]
    assert len(results) == 2
    assert "A" in result_text(results[0])
    assert results[1].is_error is True
    assert "次数已用完" in result_text(results[1])


async def test_evidence_rounds_are_capped_and_a_final_decision_is_requested(
    tmp_path: Path,
) -> None:
    (tmp_path / "notes.txt").write_text("记录", encoding="utf-8")
    calls = 0

    def capture(context: Any, options: Any, state: Any, model: Any) -> Any:
        nonlocal calls
        del options, state, model
        calls += 1
        if calls == 4:
            assert get_current_tools(context.messages) == []
        if calls <= 3:
            return faux_message(
                [faux_tool_call("read_evidence", {"path": "notes.txt"}, id=f"read_{calls}")],
                stop_reason="toolUse",
            )
        return faux_message(outcome())

    reviewer = make_reviewer(tmp_path, [capture, capture, capture, capture])
    answer = await reviewer.review(prompt_for(tmp_path, "bash", {"command": "cat notes.txt"}), None)

    assert answer.scope == "once"
    assert calls == 4


async def test_static_high_risk_cannot_be_downgraded_to_medium() -> None:
    workspace = Path("/repo")
    reviewer = make_reviewer(
        workspace,
        [faux_message(outcome(risk="medium", authorization="low", decision="allow"))],
    )

    answer = await reviewer.review(
        prompt_for(workspace, "bash", {"command": "git push origin main"}), None
    )

    assert answer.scope == "deny"
    assert answer.review is not None
    assert answer.review.risk == "high"
    assert answer.review.decision == "deny"


async def test_auto_mode_engine_uses_the_reviewer(tmp_path: Path) -> None:
    reviewer = make_reviewer(
        tmp_path,
        [faux_message(outcome(risk="medium", authorization="high"))],
    )
    engine = PermissionEngine(
        settings=PermissionSettings(mode="auto"),
        cwd=str(tmp_path),
    )
    engine.set_review_handler(reviewer.review)

    decision = await engine.authorize("webfetch", "call_1", {"url": "https://example.com"})

    assert decision.action == "allow"
    assert decision.scope == "once"
    assert decision.review is not None
    assert decision.review.decision == "allow"
