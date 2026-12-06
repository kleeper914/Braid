"""会话装配：CLI 与 HTTP 服务共用的唯一入口。

一次进程的所有装配选择（模型目录、工具白名单、权限、沙箱、检查点、提示词、扩展、
MCP、子代理）都收敛到 :class:`AssemblyOptions`，由 :class:`SessionAssembler` 变成
一个个 ``AgentSession``。CLI 的四种通道与 ``braid serve`` 都走这一条路径：任何一处
自己再装一遍工具或提示词，两边行为就会慢慢分叉，而这种分叉只会在用户换入口之后
才暴露出来。

## 为什么装配是一个对象而不是一个函数

需要被复用的不只是"造第一个会话"，还有三件后续动作：

- REPL 的 ``/clear``、RPC 的 ``new_session`` 换一棵会话树但沿用同一套装配；
- 子代理派生：同一套工具与权限，换一个会话文件与工作目录；
- HTTP 服务的每个会话：同一个进程里同时活着多个 ``AgentSession``。

``SessionAssembler`` 因此持有装配参数，只把"用哪棵树"留给调用方。

## 批准与提问通道为什么要单独一层

权限引擎与 ``question`` 工具在构造时就拿到回调，而回调的实现方（REPL、RPC 服务端、
HTTP 服务端）总是晚于装配出现。:class:`Channels` 是这个环的断点：装配时传进去的
是"分派器"，实现方在构造完成之后绑定真实现。没有绑定实现时按失败关闭处理——
需要批准的工具被拒绝，提问按取消收尾。

## 子会话

``build(..., spec=...)`` 装一个子代理会话：工具集由定义的白名单决定，权限模式不
高于父会话，不装扩展、不装检查点、不压缩。这些差异全部写在这里，子代理运行时只
负责会话文件、工作树与后台任务。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from braid_agent import Agent
from braid_agent.types import DEFAULT_MAX_TURNS
from braid_ai import Models, RetryPolicy, SimpleStreamOptions, resolve_effort
from braid_ai.cancel import CancelToken
from braid_ai.types import EffortSelection, Model, ModelThinkingLevel
from braid_ai.utils.clock import Clock
from braid_coding_agent.checkpoint import CheckpointStore
from braid_coding_agent.extensions import ExtensionRunner
from braid_coding_agent.formatting import create_format_tool
from braid_coding_agent.lsp import LspManager, create_lsp_tool
from braid_coding_agent.memory import (
    MemoryContext,
    MemoryOptions,
    MemorySessionRef,
    build_session_memory,
)
from braid_coding_agent.messages import convert_to_llm
from braid_coding_agent.observability.collector import ObservabilityCollector
from braid_coding_agent.observability.exporter import SpanExporter
from braid_coding_agent.observability.redaction import Redactor
from braid_coding_agent.observability.settings import ObservabilitySettings
from braid_coding_agent.permissions.engine import (
    ApprovalAnswer,
    ApprovalHandler,
    PermissionEngine,
    PermissionMode,
    PermissionPrompt,
    PermissionSettings,
)
from braid_coding_agent.permissions.model import (
    PermissionRestriction,
    PermissionSandboxSummary,
)
from braid_coding_agent.permissions.reviewer import ReviewerAgent
from braid_coding_agent.permissions.store import PermissionStore
from braid_coding_agent.prompt import ProjectContext
from braid_coding_agent.prompt.context_files import ContextFile
from braid_coding_agent.questions import QuestionAnswer, QuestionHandler, QuestionRequest
from braid_coding_agent.sandbox.operations import SandboxOperations
from braid_coding_agent.session import AgentSession, PlanStore, PromptBuilder, SessionManager
from braid_coding_agent.session.plan_mode import PlanMode
from braid_coding_agent.skills.loader import SkillsLoader, create_skill_tool
from braid_coding_agent.subagents.definitions import DefinitionDiagnostic
from braid_coding_agent.subagents.runtime import SpawnRequest, SubagentRuntime
from braid_coding_agent.subagents.settings import (
    SubagentSpec,
    clamp_permission,
    resolve_tools,
)
from braid_coding_agent.tools import (
    PROMPT_GUIDELINES,
    PROMPT_SNIPPETS,
    ToolOutputStore,
    create_encoding_tools,
    create_network_tools,
    create_question_tool,
    create_update_plan_tool,
)
from braid_coding_agent.tools.operations import LocalShellOperations, ShellOperations
from braid_coding_agent.tools.submit_plan import create_submit_plan_tool
from braid_coding_agent.verify import VerifyRunner, create_verify_tool

if TYPE_CHECKING:
    # 配置层在导入期会反向拉进会话包（config → compaction.prepare），运行期再导入
    # 会撞上"模块只执行了一半"。注解延迟求值，这里只借类型与沙箱实现。
    from braid_coding_agent.config import AgentConfig
    from braid_coding_agent.credentials import Credentials

__all__ = ["AssemblyOptions", "Channels", "SessionAssembler"]

#: 通过 ``SandboxOperations`` 启动子进程的工具。子代理没有这类工具时，权限规则已经
#: 覆盖全部副作用，不需要再为它复制一份内核执行边界。
_SANDBOX_TOOLS = frozenset({"bash", "verify", "format"})


class Channels:
    """批准与提问的分派点。

    装配出来的每个会话都只认这个对象；实现方（终端、RPC 服务端、HTTP 服务端）在
    自己构造完成之后给 :attr:`approval` / :attr:`question` 赋值。没赋值时按失败
    关闭处理：``print`` 与 ``json`` 两种非交互入口就是这种状态。
    """

    def __init__(
        self,
        *,
        approval: ApprovalHandler | None = None,
        question: QuestionHandler | None = None,
    ) -> None:
        self.approval = approval
        self.question = question

    async def request_approval(
        self, prompt: PermissionPrompt, signal: CancelToken | None
    ) -> ApprovalAnswer:
        """转给已绑定的批准实现。没有实现时拒绝，理由写进工具结果。"""
        handler = self.approval
        if handler is None:
            return ApprovalAnswer(scope="deny", note="当前运行模式没有批准通道")
        return await handler(prompt, signal)

    async def request_question(
        self, request: QuestionRequest, signal: CancelToken | None
    ) -> QuestionAnswer:
        """转给已绑定的提问实现。没有实现时按取消收尾。"""
        handler = self.question
        if handler is None:
            return QuestionAnswer(cancelled=True)
        return await handler(request, signal)


@dataclass(slots=True)
class AssemblyOptions:
    """一次进程的全部装配参数。构造一次，之后所有会话共用。"""

    cwd: str
    agent_dir: str
    config: AgentConfig
    models: Models
    model: Model
    #: 启动时的思考强度选择；``auto`` 由每个会话按自己的模型解析。
    effort: EffortSelection
    clock: Clock
    retry_policy: RetryPolicy
    permission: PermissionSettings
    sandbox: SandboxOperations | None
    checkpointing: bool
    project_context: ProjectContext | None
    context_files: Sequence[ContextFile]
    skills: SkillsLoader
    extensions: ExtensionRunner | None
    lsp: LspManager
    tools: tuple[str, ...]
    keep_tool_output: bool
    max_tokens: int | None
    max_turns: int | None
    append_prompt: str
    credentials: Credentials
    subagents: Sequence[SubagentSpec]
    #: 定义文件里允许出现的工具名（内建 + 本次运行接上的 MCP 工具）。
    known_tools: tuple[str, ...]
    channels: Channels
    #: 进程级可观测性设置。每个会话在 build() 里用它造一份独立收集器。
    observability: ObservabilitySettings = field(default_factory=ObservabilitySettings)
    span_exporter: SpanExporter | None = None
    secret_values: tuple[str, ...] = ()
    #: 定义扫描阶段被忽略或被跳过的内容，用来在启动提示与 ``/agents`` 里展示。
    definition_diagnostics: tuple[DefinitionDiagnostic, ...] = ()
    #: 子代理按自己的权限建立出来的执行边界。进程退出时与主沙箱一起关闭。
    sandbox_sessions: list[SandboxOperations] = field(default_factory=list[SandboxOperations])
    #: Core Memory 的进程级参数。``None`` 表示本次运行不加载记忆。
    memory: MemoryOptions | None = None


def _resolve_effort(
    config: AgentConfig, model: Model, selection: EffortSelection
) -> ModelThinkingLevel:
    """``auto`` 先取配置里更低的优先级，最后才落到模型自己的默认档位。"""
    if selection == "auto":
        configured = config.configured_effort(f"{model.provider}/{model.id}")
        if configured is not None:
            return resolve_effort(model, configured)
    return resolve_effort(model, selection)


class SessionAssembler:
    """按 :class:`AssemblyOptions` 造会话。

    子代理运行时在构造时一并建立：它的 ``spawn`` 指回 :meth:`build`，与主会话共享
    同一套工具、权限与时钟。把它放在外面手工创建，容易出现"运行时晚于第一次装配"
    的初始化顺序问题。
    """

    def __init__(self, options: AssemblyOptions) -> None:
        self.options = options
        self.subagents = SubagentRuntime(
            settings=options.config.subagents,
            specs=options.subagents,
            spawn=self._spawn_child,
            session_root=f"{options.agent_dir}/subagents",
            worktree_root=f"{options.agent_dir}/worktrees",
            parent_cwd=options.cwd,
            agent_dir=options.agent_dir,
            known_tools=options.known_tools,
            definition_diagnostics=options.definition_diagnostics,
            clock=options.clock,
        )

    # ------------------------------------------------------------------ 会话

    def build(
        self,
        target: SessionManager,
        *,
        compaction: bool = False,
        spec: SubagentSpec | None = None,
        effort: EffortSelection | None = None,
        child_cwd: str | None = None,
        depth: int = 0,
        channels: Channels | None = None,
        parent_mode: PermissionMode | None = None,
        parent_restriction: PermissionRestriction | None = None,
        memory_parent: MemorySessionRef | None = None,
    ) -> AgentSession:
        """按装配参数为新会话造一个 Agent。

        :param compaction: 是否允许自动压缩。长驻入口（REPL、RPC、HTTP）传真，
            一次性单发不启用。
        :param spec: 子代理定义。给出时按定义装一个独立上下文的会话。
        :param effort: 这次会话的思考强度选择；``None`` 表示使用进程启动值。
        :param child_cwd: 子会话的工作目录；``None`` 表示与主会话相同。
        :param depth: 子代理嵌套深度，到达上限的会话不再拿到 ``task`` 工具。
        :param channels: 批准与提问通道。服务端为每个会话绑一个，默认用进程级那个。
        :param parent_mode: 派生这个会话的父会话**当前**的权限模式。子代理按它与
            定义里的模式取更严的一个——父会话在运行时进了规划模式或改成只读时，
            子代理不能还按启动配置的宽松模式跑。
        :param parent_restriction: 父会话当前的只读限制，与 ``parent_mode`` 一起钳制。
        :param memory_parent: 父会话的记忆位置与授权范围。子代理按定义范围与它取交集。
        """
        options = self.options
        selected_effort = options.effort if effort is None else effort
        session_cwd = child_cwd if child_cwd is not None else options.cwd
        owner = self.subagents.new_owner(depth=depth)
        allowed = options.tools if spec is None else resolve_tools(spec, options.tools)
        bound = channels if channels is not None else options.channels

        # 子代理的权限模式不能比派生它的会话更宽，否则只读主会话能借子代理写文件。
        # 比较的基准是父会话**当前**的模式（``parent_mode``），不是启动配置里的那份：
        # ``/plan`` 与 ``/permission mode`` 都能在运行中改模式，只看配置会让子代理绕过它。
        base_mode = parent_mode if parent_mode is not None else options.permission.mode
        base_restriction = (
            parent_restriction if parent_restriction is not None else options.permission.restriction
        )
        if spec is not None:
            child_mode, child_restriction = clamp_permission(
                base_mode,
                base_restriction,
                spec.permission_mode,
                spec.restriction,
            )
        else:
            child_mode = options.permission.mode
            child_restriction = options.permission.restriction
        session_sandbox = options.sandbox
        needs_sandbox = child_restriction != "read-only" and any(
            tool in _SANDBOX_TOOLS for tool in allowed
        )
        if spec is not None and options.sandbox is not None and needs_sandbox:
            session_sandbox = options.sandbox.derive(child_mode, child_restriction)
            options.sandbox_sessions.append(session_sandbox)

        store = ToolOutputStore.for_session(target, keep=options.keep_tool_output)
        tools = [
            tool
            for tool in create_encoding_tools(
                session_cwd, output_store=store, sandbox=session_sandbox
            )
            if tool.name in allowed
        ]
        if options.config.web.enabled:
            # 网络工具不碰工作区，父子会话用同一份配置与同一套域名规则。
            tools.extend(
                tool for tool in create_network_tools(options.config.web) if tool.name in allowed
            )
        # 计划与提问工具只属于主会话：子代理的工具集由定义里的白名单决定。
        plan_store = (
            PlanStore(session=target) if spec is None and "update_plan" in allowed else None
        )
        if plan_store is not None:
            tools.append(create_update_plan_tool(plan_store))
        if spec is None and "question" in allowed:
            tools.append(create_question_tool(bound.request_question))

        permission_store = (
            PermissionStore(agent_dir=Path(options.agent_dir), cwd=session_cwd)
            if spec is None
            else None
        )
        permission_engine = PermissionEngine(
            settings=replace(
                options.permission,
                mode=child_mode,
                restriction=child_restriction,
            ),
            cwd=session_cwd,
            # 子代理没有交互批准通道：ask 一律按拒绝处理（失败关闭）。
            approval=bound.request_approval if spec is None else None,
            # 子代理不能写项目规则：它的规则集合是父会话的只读副本。
            store=permission_store,
            session_id=target.get_session_id(),
        )
        if session_sandbox is not None:
            sandbox = session_sandbox
            permission_engine.bind_sandbox_summary(lambda: _sandbox_summary(sandbox))
            if spec is None:
                permission_engine.bind_mode_listener(
                    lambda mode, restriction: sandbox.apply_permission(mode, restriction)
                )
        reviewer: ReviewerAgent | None = None
        if spec is None and options.permission.reviewer.enabled:
            reviewer = ReviewerAgent(
                settings=options.permission.reviewer,
                models=options.models,
                model=self._model_for_spec(None),
                cwd=session_cwd,
            )
            permission_engine.set_review_handler(reviewer.review)
        # 规划模式只属于主会话：子代理是被派出去做一件具体事的一次性会话，没有"等用户
        # 批准计划"的对象；它的只读保证由父会话的模式钳制给出，不需要再进规划模式。
        plan_mode = PlanMode(session=target, engine=permission_engine) if spec is None else None
        if plan_mode is not None:
            plan_mode.attach_tool(create_submit_plan_tool(plan_mode))
        # 技能工具只属于主会话：清单在提示词里，正文由模型按名字按需加载。
        if spec is None and "skill" in allowed and options.skills.documents:
            tools.append(create_skill_tool(options.skills, permission_engine, cwd=session_cwd))
        # 工程能力三件套：语言服务器、验证与格式化。三者都只在配置齐备时出现——
        # 一个没有服务器可用的 ``lsp`` 工具只会让模型反复尝试同一件做不成的事。
        shell: ShellOperations = (
            session_sandbox if session_sandbox is not None else LocalShellOperations()
        )
        if "lsp" in allowed and options.config.lsp.has_servers:
            tools.append(create_lsp_tool(options.lsp, cwd=session_cwd))
        if "format" in allowed and options.config.format.has_commands:
            tools.append(create_format_tool(options.config.format, cwd=session_cwd, shell=shell))
        verify_runner = (
            VerifyRunner(options.config.verify, cwd=session_cwd, shell=shell)
            if "verify" in allowed and options.config.verify.has_commands
            else None
        )
        if verify_runner is not None:
            tools.append(create_verify_tool(verify_runner))
        # 主会话遵守工具白名单；子会话由嵌套深度决定是否还能派生。
        # 到达上限的会话连工具声明都没有，模型不会白试一次。
        if depth < options.config.subagents.max_depth and "task" in allowed:
            tools.append(self.subagents.make_task_tool(owner))

        # 子代理不装检查点：它的文件改动由独立会话与工作树隔离，撤销是父会话
        # 的能力，diff 是后台任务的交付物；再开一个影子仓库没有收益。
        checkpoints = (
            CheckpointStore(
                cwd=session_cwd,
                session_dir=target.get_session_dir(),
                session_id=target.get_session_id(),
                clock=options.clock,
                settings=options.config.checkpoint,
            )
            if spec is None and options.checkpointing and target.is_persisted()
            else None
        )
        # 提示词只列真的创建出来的工具。白名单里的名字决定了顺序，
        # 但"配置了 lsp 却没有服务器"这类情况不该在提示词里留下一个空工具。
        created = [name for name in allowed if any(tool.name == name for tool in tools)]
        custom_prompt = spec.system_prompt if spec is not None else None
        if spec is not None and spec.skills:
            custom_prompt = self._with_preloaded_skills(
                custom_prompt or "", spec=spec, options=options
            )
        builder = PromptBuilder(
            cwd=session_cwd,
            tools=tools,
            tool_snippets={
                name: PROMPT_SNIPPETS[name] for name in created if name in PROMPT_SNIPPETS
            },
            tool_guidelines={
                name: PROMPT_GUIDELINES[name] for name in created if name in PROMPT_GUIDELINES
            },
            context_files=options.context_files,
            skills=options.skills.prompt_skills() if spec is None else (),
            custom_prompt=custom_prompt,
            append_system_prompt=options.append_prompt,
            clock=options.clock,
        )
        child_model = self._model_for_spec(spec)
        agent = Agent(
            stream_fn=options.models.stream,
            model=child_model,
            thinking_level=_resolve_effort(options.config, child_model, selected_effort),
            clock=options.clock,
            convert_to_llm=convert_to_llm,
            # None 表示不设上限：Provider 用模型目录的 max_tokens 填请求体。
            stream_options=SimpleStreamOptions(max_tokens=options.max_tokens),
            max_turns=(
                spec.max_turns
                if spec is not None
                else (options.max_turns if options.max_turns is not None else DEFAULT_MAX_TURNS)
            ),
        )
        # 观测：进程级配置 + 会话级收集器。子代理也有自己的 trace，但共享导出器。
        exporter = options.span_exporter
        observability = (
            ObservabilityCollector(
                settings=options.observability,
                clock=options.clock,
                redactor=Redactor(options.secret_values),
                exporter=exporter,
                session=target,
            )
            if options.observability.enabled
            else None
        )
        session = AgentSession(
            agent=agent,
            session=target,
            models=options.models,
            prompt_builder=builder,
            clock=options.clock,
            # 子代理是有界的一次性任务，靠 max_turns 与 timeout 收口，不压缩。
            # 子代理同样可以压缩：它有自己的上下文窗口与用量账单，长任务撞到窗口时
            # 应当按同一套阈值处理，而不是靠 maxTurns 或超时被动中断。
            compaction_settings=(
                options.config.compaction if compaction or spec is not None else None
            ),
            # 扩展与 MCP 工具不继承：子代理的工具白名单是唯一的边界。
            extensions=options.extensions if spec is None else None,
            tool_outputs=store,
            effort=selected_effort,
            retry_policy=options.retry_policy,
            config=options.config,
            credentials=options.credentials,
            project_context=options.project_context if spec is None else None,
            skills_loader=options.skills if spec is None else None,
            permission_engine=permission_engine,
            plan_mode=plan_mode,
            sandbox=session_sandbox,
            checkpoints=checkpoints,
            plan=plan_store,
            verify=None if verify_runner is None else verify_runner.budget,
            observability=observability,
            memory=self._build_memory(
                target,
                spec=spec,
                parent=memory_parent,
            ),
        )
        owner.session = session
        if reviewer is not None:
            reviewer.bind_messages(lambda: session.agent.state.messages)
            reviewer.bind_model(lambda: session.model)
        self.subagents.bind(owner)
        return session

    def new_session(self, current: AgentSession, parent: str | None = None) -> AgentSession:
        """换一棵空树，沿用当前会话的 cwd 与落盘策略。

        REPL 的 ``/clear``、RPC 的 ``new_session`` 与 HTTP 的会话创建都走这里，
        差别只在是否把父会话写进头。
        """
        manager = current.session
        clock = self.options.clock
        if manager.is_persisted():
            target = SessionManager.create(
                manager.get_cwd(),
                manager.get_session_dir(),
                parent_session=parent,
                clock=clock,
            )
        else:
            target = SessionManager.in_memory(manager.get_cwd(), clock=clock)
        return self.build(target, compaction=True)

    # ---------------------------------------------------------------- 子代理

    def _spawn_child(self, request: SpawnRequest) -> AgentSession:
        """子代理运行时的装配入口：一份独立会话文件 + 一次同样的 build。"""
        manager = (
            request.fork
            if request.fork is not None
            else SessionManager.create(
                request.cwd,
                request.session_dir,
                parent_session=request.parent_session_file,
                clock=self.options.clock,
            )
        )
        return self.build(
            manager,
            spec=request.spec,
            effort=request.effort,
            child_cwd=request.cwd,
            depth=request.depth,
            parent_mode=request.permission_mode,
            parent_restriction=request.permission_restriction,
            memory_parent=request.memory_parent,
        )

    def _build_memory(
        self,
        target: SessionManager,
        *,
        spec: SubagentSpec | None,
        parent: MemorySessionRef | None,
    ) -> MemoryContext | None:
        """按会话类型建立记忆上下文。

        主会话可以读写三个范围；子代理只拿定义里的那一个范围，并且只读。子代理请求
        的范围还要与父会话已有的授权范围取交集，避免通过派生绕过父会话的限制。
        """
        options = self.options.memory
        if options is None:
            return None
        session_id = target.get_session_id()
        if target.is_persisted():
            session_dir = Path(target.get_session_dir()) / session_id / "memory"
        else:
            session_dir = options.agent_dir / "memory" / "sessions" / session_id
        return build_session_memory(
            options=options,
            session_id=session_id,
            session_dir=session_dir,
            requested=None if spec is None else spec.memory,
            parent=parent,
            clock=self.options.clock,
        )

    @staticmethod
    def _with_preloaded_skills(prompt: str, *, spec: SubagentSpec, options: AssemblyOptions) -> str:
        """把定义里 ``skills`` 指定的正文装进系统提示词。找不到名字就地失败。"""
        blocks: list[str] = []
        for name in spec.skills:
            document = options.skills.find(name)
            if document is None:
                raise ValueError(
                    f"子代理 {spec.name} 预加载的技能 {name!r} 不存在（用 /skills 查看可用技能）"
                )
            blocks.append(f'<skill name="{document.name}">\n{document.body}\n</skill>')
        return prompt + "\n\n" + "\n\n".join(blocks)

    def _model_for_spec(self, spec: SubagentSpec | None) -> Model:
        """子代理定义的模型；没定义时用主会话的模型。"""
        if spec is None or spec.model is None:
            return self.options.model
        provider_id, _, model_id = spec.model.partition("/")
        found = self.options.models.get_model(provider_id, model_id)
        if found is None:
            raise ValueError(f"子代理 {spec.name} 指定的模型 {spec.model} 不在模型目录里")
        return found


def _sandbox_summary(sandbox: SandboxOperations) -> PermissionSandboxSummary:
    """把运行中的沙箱信息转成审批层使用的类型。"""
    info = sandbox.info
    return PermissionSandboxSummary(
        mode=info.mode,
        backend=info.backend,
        filesystem=info.filesystem,
        network=str(info.network),
        proxy=info.proxy,
        note=info.note,
    )
