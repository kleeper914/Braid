"""端到端（离线）：一次含工具调用的运行如何变成审计 + span + usage + 日志。

覆盖 roadmap S46 四条验收场景：faux provider 跑一次 read 工具往返，断言：

1. 观测事件流产生完整 span 树；
2. 权限拒绝带规则与路径；
3. 日志里搜不到 API Key；
4. 会话文件里的 usage 汇总与观测汇总一致。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path

from braid_agent import Agent, AgentTool, AgentToolResult
from braid_ai import (
    AssistantMessage,
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    JsonValue,
    Model,
    ModelCost,
    Models,
    TextContent,
    faux_message,
    faux_tool_call,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.observability.collector import ObservabilityCollector
from braid_coding_agent.observability.exporter import InMemorySpanExporter
from braid_coding_agent.observability.redaction import Redactor
from braid_coding_agent.observability.settings import ObservabilitySettings
from braid_coding_agent.permissions.engine import PermissionEngine, PermissionSettings
from braid_coding_agent.session import AgentSession, PromptBuilder, SessionManager

T0 = 1_760_000_000_000
SECRET = "sk-live-abcdefghijklmnopqrst"


def make_model() -> Model:
    return Model(
        id="faux-1",
        name="faux-1",
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(input=0.27, output=1.1),
        context_window=128_000,
        max_tokens=4096,
    )


class Harness:
    def __init__(self, root: Path, *, deny: bool = False) -> None:
        clock = FakeClock(now=T0, monotonic=0)
        faux = FauxProvider(chunk_size=(4, 4), clock=clock, models=(make_model(),))
        models = Models(auth=EnvAuthResolver({}))
        models.set_provider(faux)
        manager = SessionManager.create("/proj", str(root / "sessions"), clock=clock)

        async def execute(
            tool_call_id: str, args: dict[str, JsonValue], signal: object, on_update: object
        ) -> AgentToolResult:
            del tool_call_id, signal, on_update
            return AgentToolResult(content=[TextContent(text=f"{args['path']}: 第一行")])

        tool = AgentTool(
            name="read",
            label="Read",
            description="读取文本文件",
            parameters={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            execute=execute,
        )
        builder = PromptBuilder(
            cwd="/proj",
            tools=[tool],
            tool_snippets={"read": "读取文本文件"},
            tool_guidelines={"read": ("先确认路径存在",)},
            clock=clock,
        )
        agent = Agent(
            stream_fn=models.stream,
            model=make_model(),
            clock=clock,
            convert_to_llm=convert_to_llm,
        )
        self.exporter = InMemorySpanExporter()
        settings = ObservabilitySettings(enabled=True, log_format="json", log_level="DEBUG")
        self.collector = ObservabilityCollector(
            settings=settings,
            clock=clock,
            redactor=Redactor(secrets=[SECRET]),
            exporter=self.exporter,
            session=manager,
        )
        self.engine = PermissionEngine(
            settings=PermissionSettings(mode="full", paths={"**/.env": "deny"} if deny else {}),
            cwd="/proj",
        )
        self.session = AgentSession(
            agent=agent,
            session=manager,
            models=models,
            prompt_builder=builder,
            clock=clock,
            permission_engine=self.engine,
            observability=self.collector,
        )
        self.faux = faux
        self.manager = manager

    def respond(self, *responses: AssistantMessage) -> None:
        self.faux.set_responses(list(responses))

    def tool_response(self, path: str = "notes.txt") -> AssistantMessage:
        return faux_message(
            [faux_tool_call("read", {"path": path}, id="call_1")], stop_reason="toolUse"
        )

    def final_response(self) -> AssistantMessage:
        return faux_message(f"读到内容，凭证是 {SECRET}", stop_reason="stop")


def test_full_run_produces_spans_audit_usage_and_redacted_logs() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        h = Harness(Path(tmp))
        h.respond(h.tool_response(), h.final_response())
        asyncio.run(h.session.prompt("读一下 notes.txt"))

        assert len(h.exporter.exported) == 1
        tree = h.exporter.exported[0]
        assert tree.root.kind == "run"
        assert any(span.kind == "tool" for span in tree.spans)
        assert any(span.kind == "model" for span in tree.spans)

        assert SECRET not in h.collector.logs_text()

        summary = h.collector.usage_summary()
        session_file = h.manager.get_session_file()
        assert session_file is not None
        entries = [
            json.loads(line) for line in Path(session_file).read_text(encoding="utf-8").splitlines()
        ]
        # 验收场景 4：会话文件里的 assistant usage 之和 == 观测汇总。
        session_total = sum(
            entry["message"]["usage"]["totalTokens"]
            for entry in entries
            if entry.get("type") == "message"
            and entry.get("message", {}).get("role") == "assistant"
        )
        assert summary["totalTokens"] == session_total
        assert session_total > 0
        # 会话树末条仍是助手消息；汇总写进同目录的旁路审计文件。
        assert entries[-1]["type"] == "message"
        sidecar = (
            Path(h.manager.get_session_dir())
            / "observability"
            / f"{h.manager.get_session_id()}.audit"
        )
        summaries = [json.loads(line) for line in sidecar.read_text(encoding="utf-8").splitlines()]
        assert len(summaries) == 1
        assert summaries[0]["type"] == "run_summary"
        assert summaries[0]["usage"]["totalTokens"] == session_total


def test_permission_denial_is_audited_with_rule_and_path() -> None:
    """权限钩子把判定交给收集器后，审计记录带规则、路径与拒绝原因。

    这里直接驱动"钩子 → 收集器"这一段契约（真实引擎判定 + 真实请求构造），
    避免 faux 脚本的路径差异干扰对审计内容本身的断言。
    """
    from braid_coding_agent.permissions.engine import build_request

    with tempfile.TemporaryDirectory() as tmp:
        h = Harness(Path(tmp), deny=True)
        h.collector.begin_run(session_id=h.manager.get_session_id(), model="faux/faux-1")
        decision = asyncio.run(h.engine.authorize("read", "call_1", {"path": ".env"}))
        assert decision.action == "deny"
        request = build_request("read", "call_1", {"path": ".env"}, "/proj")
        h.collector.record_permission(decision, request)

        errors = h.collector.audit.recent_errors()
        assert any(record.rule == "Read(**/.env)" for record in errors)
        assert any("/proj/.env" in record.paths for record in errors)
        assert any("权限拒绝" in record.reason for record in errors)
