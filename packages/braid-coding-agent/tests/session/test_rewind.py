"""会话回退：清单、对话回退与可选的整树文件恢复。

用 faux provider 跑真实的 ``AgentSession``（真会话文件、真检查点、真 git 子进程），
只有模型是假的。回退最怕"看起来退了、其实有一样没退"，所以断言都落在三处事实上：
Agent 的内存转录、会话树上的条目、磁盘上的文件。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from braid_agent import Agent, AgentTool, AgentToolResult
from braid_ai import (
    EnvAuthResolver,
    FakeClock,
    FauxProvider,
    Model,
    ModelCost,
    Models,
    faux_message,
    faux_tool_call,
)
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent, UserMessage
from braid_ai.wire import content_text
from braid_coding_agent.checkpoint import CheckpointSettings, CheckpointStore
from braid_coding_agent.messages import BRANCH_SUMMARY_PREFIX, convert_to_llm
from braid_coding_agent.session.agent_session import AgentSession, PromptBuilder
from braid_coding_agent.session.entries import BranchSummaryEntry, SessionMessageEntry
from braid_coding_agent.session.manager import SessionManager
from braid_coding_agent.session.plan import PlanStep, PlanStore
from braid_coding_agent.session.rewind import (
    RewindError,
    apply_rewind,
    build_targets,
    file_preview,
)

T0 = 1_760_000_000_000


def model(model_id: str = "faux-1") -> Model:
    return Model(
        id=model_id,
        name=model_id,
        api="faux",
        provider="faux",
        base_url="http://localhost:0",
        reasoning=False,
        input=["text"],
        cost=ModelCost(),
        context_window=128_000,
        max_tokens=4096,
    )


def touch_tool(workdir: str) -> AgentTool:
    """一个会改文件的工具。检查点在回合结束时抓整棵树，所以不必是内建工具。"""

    async def execute(
        tool_call_id: str, args: dict[str, JsonValue], signal: CancelToken | None, on_update: object
    ) -> AgentToolResult:
        del tool_call_id, signal, on_update
        path = os.path.join(workdir, str(args["path"]))
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(str(args["text"]))
        return AgentToolResult(content=[TextContent(text=f"wrote {args['path']}")])

    return AgentTool(
        name="touch",
        label="Touch",
        description="写一个文件",
        parameters={
            "type": "object",
            "properties": {"path": {"type": "string"}, "text": {"type": "string"}},
            "required": ["path", "text"],
            "additionalProperties": False,
        },
        execute=execute,
    )


class Harness:
    """一个接了 faux provider 的会话，检查点与计划仓库可选。"""

    def __init__(self, root: str, *, checkpoints: bool, plan: bool = False) -> None:
        # 工作区与会话目录分开：会话目录落在工作区里会被自己的快照拍进去，
        # 回退清单里就会多出会话文件本身。
        self.workdir = os.path.join(root, "work")
        os.makedirs(self.workdir, exist_ok=True)
        self.clock = FakeClock(now=T0, monotonic=0)
        self.faux = FauxProvider(chunk_size=(4, 4), clock=self.clock, models=(model(),))
        self.models = Models(auth=EnvAuthResolver({}))
        self.models.set_provider(self.faux)
        self.session_dir = os.path.join(root, "sessions")
        self.manager = SessionManager.create(self.workdir, self.session_dir, clock=self.clock)
        self.tools: list[AgentTool] = [touch_tool(self.workdir)]
        builder = PromptBuilder(
            cwd=self.workdir,
            tools=self.tools,
            tool_snippets={tool.name: tool.description for tool in self.tools},
            tool_guidelines={},
            clock=self.clock,
        )
        self.checkpoints = (
            CheckpointStore(
                cwd=self.workdir,
                session_dir=self.session_dir,
                session_id=self.manager.get_session_id(),
                clock=self.clock,
                settings=CheckpointSettings(),
            )
            if checkpoints
            else None
        )
        self.plan = PlanStore(session=self.manager) if plan else None
        agent = Agent(
            stream_fn=self.models.stream,
            model=self.models.get_model("faux", "faux-1"),
            clock=self.clock,
            convert_to_llm=convert_to_llm,
        )
        agent.state.tools = list(self.tools)
        self.session = AgentSession(
            agent=agent,
            session=self.manager,
            models=self.models,
            prompt_builder=builder,
            clock=self.clock,
            checkpoints=self.checkpoints,
            plan=self.plan,
        )

    def respond_text(self, *texts: str) -> None:
        self.faux.set_responses([faux_message([TextContent(text=text)]) for text in texts])

    def respond_with_tool(self, payload: dict[str, JsonValue], then: str) -> None:
        self.faux.set_responses(
            [
                faux_message(
                    [faux_tool_call("touch", payload, id="call_1")], stop_reason="toolUse"
                ),
                faux_message([TextContent(text=then)]),
            ]
        )

    def roles(self) -> list[str]:
        return [message.role for message in self.session.agent.state.messages]

    def branch_messages(self) -> list[SessionMessageEntry]:
        return [
            entry for entry in self.manager.get_branch() if isinstance(entry, SessionMessageEntry)
        ]


async def two_turns(harness: Harness) -> None:
    harness.respond_text("第一轮回答。")
    await harness.session.prompt("第一问")
    harness.respond_text("第二轮回答。")
    await harness.session.prompt("第二问")


async def test_targets_follow_user_turns(tmp_path: Path) -> None:
    harness = Harness(str(tmp_path), checkpoints=False)
    await two_turns(harness)

    targets = await build_targets(harness.session)
    assert [target.index for target in targets] == [1, 2]
    assert [target.preview for target in targets] == ["第一问", "第二问"]
    # 回退到第二轮之前只放弃第二轮的两条消息；回到最开始则放弃全部四条。
    assert targets[1].dropped_messages == 2
    assert targets[0].dropped_messages == 4
    # 第一条提问的父条目是开场那条系统消息：回退保住提示词，只丢对话。
    assert targets[0].parent_id is not None
    assert targets[1].parent_id is not None
    assert targets[1].can_restore_files is False
    assert "无文件快照" in targets[1].describe()


async def test_menu_label_puts_the_consequence_before_the_preview(tmp_path: Path) -> None:
    """选择框里的一行：序号、时间、后果、摘要。摘要放最后，窄终端先截断它。"""
    harness = Harness(str(tmp_path), checkpoints=False)
    await two_turns(harness)

    label = (await build_targets(harness.session))[1].menu_label()
    assert label.startswith("2. ")
    assert "之后 2 条" in label
    assert "无快照" in label
    assert label.endswith("第二问")


async def test_no_targets_for_a_session_without_user_turns(tmp_path: Path) -> None:
    harness = Harness(str(tmp_path), checkpoints=False)
    harness.respond_text("不该被用到的回答。")
    assert await build_targets(harness.session) == []


async def test_conversation_rewind_shrinks_transcript_and_appends_summary(tmp_path: Path) -> None:
    harness = Harness(str(tmp_path), checkpoints=False)
    await two_turns(harness)
    assert harness.roles() == ["system", "user", "assistant", "user", "assistant"]

    target = await build_targets(harness.session)
    outcome = await apply_rewind(harness.session, target[1], mode="conversation")
    assert "放弃 2 条消息" in outcome.summary()
    assert harness.roles() == ["system", "user", "assistant", "branchSummary"]

    # 树上仍留着开场提示与第一轮，被放弃的两条也还在文件里。
    assert len(harness.branch_messages()) == 3
    summary = harness.manager.get_branch()[-1]
    assert isinstance(summary, BranchSummaryEntry)
    assert "第二问" in summary.summary
    assert "工作区文件保持回退前的状态" in summary.summary

    # 回退之后还能继续对话：新的用户消息接在摘要后面。
    harness.respond_text("第三轮回答。")
    await harness.session.prompt("换个说法")
    assert harness.roles()[-1] == "assistant"
    follow_up = harness.branch_messages()[-2]
    assert isinstance(follow_up.message, UserMessage)
    assert follow_up.parent_id == summary.id


async def test_rewind_restores_files_when_asked(tmp_path: Path) -> None:
    harness = Harness(str(tmp_path), checkpoints=True)
    made = Path(harness.workdir, "made.txt")
    harness.respond_with_tool({"path": "made.txt", "text": "第一轮写的\n"}, "写好了。")
    await harness.session.prompt("写一个文件")
    assert made.exists()

    target = (await build_targets(harness.session))[0]
    assert target.can_restore_files is True
    assert target.sequence == 1
    preview = await file_preview(harness.session, target)
    assert {change.path for change in preview} == {"made.txt"}
    # 状态描述恢复动作：这棵树里没有 made.txt，恢复会把它删掉。
    assert preview[0].status == "deleted"

    outcome = await apply_rewind(harness.session, target, mode="all")
    assert not made.exists()
    assert "文件改动 1 个" in outcome.summary()
    # 撤销栈跟着回退：这一回合已经不在了，不能再被 /undo 撤一次。
    assert harness.checkpoints is not None
    assert harness.checkpoints.status().undoable == 0


async def test_files_only_rewind_keeps_the_conversation(tmp_path: Path) -> None:
    harness = Harness(str(tmp_path), checkpoints=True)
    made = Path(harness.workdir, "made.txt")
    harness.respond_with_tool({"path": "made.txt", "text": "内容\n"}, "写好了。")
    await harness.session.prompt("写一个文件")
    before = list(harness.roles())

    targets = await build_targets(harness.session)
    outcome = await apply_rewind(harness.session, targets[0], mode="files")
    assert harness.roles() == before
    assert not made.exists()
    assert "工作区恢复到" in outcome.summary()


async def test_rewind_refuses_files_without_a_snapshot(tmp_path: Path) -> None:
    harness = Harness(str(tmp_path), checkpoints=False)
    await two_turns(harness)
    with pytest.raises(RewindError) as excinfo:
        await apply_rewind(harness.session, (await build_targets(harness.session))[0], mode="all")
    assert "没有文件快照" in str(excinfo.value)
    # 拒绝之后什么都没动。
    assert len(harness.session.agent.state.messages) == 5


async def test_rewind_refreshes_the_plan_from_the_tree(tmp_path: Path) -> None:
    """回退丢掉了计划条目，界面读到的计划必须跟着消失。"""
    harness = Harness(str(tmp_path), checkpoints=False, plan=True)
    harness.respond_text("先列个计划。")
    await harness.session.prompt("列计划")
    assert harness.plan is not None
    harness.plan.update((PlanStep(step="第一步", status="pending"),))
    assert harness.plan.state.total == 1

    await apply_rewind(
        harness.session, (await build_targets(harness.session))[-1], mode="conversation"
    )
    assert harness.plan.state.total == 0


def test_branch_summary_of_a_rewind_is_read_as_a_user_message(tmp_path: Path) -> None:
    """摘要注入模型上下文时是一条带边界的 user 消息，不会与用户的话混在一起。"""
    manager = SessionManager.in_memory(str(tmp_path))
    manager.append_message(UserMessage(timestamp=1, content="q1"))
    assert manager.rewind(None, "回退了") is not None
    context = manager.build_context().messages
    assert context[0].role == "branchSummary"
    conversation = convert_to_llm([context[0]])
    assert conversation[0].role == "user"
    assert BRANCH_SUMMARY_PREFIX in content_text(conversation[0].content)


async def test_rewind_after_a_restart_still_sees_the_targets(tmp_path: Path) -> None:
    """跨进程：新会话对象从文件重建分支，清单与文件快照都要还在。"""
    harness = Harness(str(tmp_path), checkpoints=True)
    harness.respond_with_tool({"path": "made.txt", "text": "内容\n"}, "写好了。")
    await harness.session.prompt("写一个文件")
    session_file = harness.manager.get_session_file()
    assert session_file is not None
    harness.manager.release_lock()
    await harness.session.dispose()

    reopened = SessionManager.open(session_file)
    store = CheckpointStore(
        cwd=harness.workdir,
        session_dir=harness.session_dir,
        session_id=reopened.get_session_id(),
        clock=harness.clock,
        settings=CheckpointSettings(),
    )
    agent = Agent(
        stream_fn=harness.models.stream,
        model=harness.models.get_model("faux", "faux-1"),
        clock=harness.clock,
        convert_to_llm=convert_to_llm,
    )
    session = AgentSession(
        agent=agent,
        session=reopened,
        models=harness.models,
        prompt_builder=PromptBuilder(
            cwd=harness.workdir,
            tools=[],
            tool_snippets={},
            tool_guidelines={},
            clock=harness.clock,
        ),
        clock=harness.clock,
        checkpoints=store,
    )
    targets = await build_targets(session)
    assert len(targets) == 1
    assert targets[0].can_restore_files is True
    reopened.release_lock()
