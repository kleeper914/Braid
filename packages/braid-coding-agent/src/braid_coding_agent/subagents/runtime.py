"""子代理运行时：装配、执行、隔离、取消与结果回传。

一次 ``task`` 调用走两种形状：

- **同步**：在工具调用里等子代理跑完，``AgentToolResult`` 直接带摘要、关键路径、
  独立用量与会话文件路径。父会话只多一条工具结果。
- **后台**：先建 Git 工作树、登记任务、立刻返回任务号；子代理在独立工作树里跑，
  收尾时由父会话的 ``agent_end`` 订阅者等齐全部后台任务，把结果以 ``follow_up``
  注入父会话。会话层 ``_handle_post_agent_run()`` 看到队列里有消息就会续跑一次，
  主代理因此能在同一次 ``prompt()`` 里汇总 diff，而不是等用户再敲一句话。

等齐的点选在 ``agent_end`` 而不是"每个任务完成就注入"：后者会让同一批结果分几次
进入转录，模型看到的顺序取决于网络快慢，测试也无法复现。
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from braid_agent.tools import AgentTool, AgentToolResult, ToolUpdateSink
from braid_agent.types import ToolExecutionStartEvent
from braid_ai.cancel import CancelToken
from braid_ai.types import AssistantMessage, EffortSelection, JsonValue, TextContent
from braid_ai.utils.clock import Clock, SystemClock
from braid_coding_agent.checkpoint import GitError, GitWorkspaceError
from braid_coding_agent.memory import MemorySessionRef
from braid_coding_agent.permissions.model import PermissionMode, PermissionRestriction
from braid_coding_agent.session.agent_session import (
    AgentEndWithRetryEvent,
    AgentSession,
    SessionEvent,
)
from braid_coding_agent.session.manager import SessionManager
from braid_coding_agent.subagents.contract import (
    TASK_DESCRIPTION,
    TASK_PARAMETERS,
    TASK_TOOL_NAME,
)
from braid_coding_agent.subagents.definitions import (
    DefinitionDiagnostic,
    DefinitionScan,
    definition_by_name,
    load_definitions,
)
from braid_coding_agent.subagents.registry import (
    SubagentLimitError,
    SubagentRegistry,
    SubagentTask,
)
from braid_coding_agent.subagents.settings import SubagentSettings, SubagentSpec
from braid_coding_agent.subagents.worktree import (
    WorktreeHandle,
    collect_diff,
    create_worktree,
)
from braid_coding_agent.tools.args import optional_bool_arg, string_arg

#: 摘要与结果文本的上限。子代理的完整回答留在它自己的会话文件里。
SUMMARY_LIMIT = 4000


@dataclass(slots=True, frozen=True)
class SpawnRequest:
    """交给会话装配闭包的一次派生请求。

    ``permission_mode`` 是派生的那一刻父会话**正在使用**的权限模式。装配层按它
    与子代理定义里的模式取更严的一个：父会话在运行中进了规划模式或改成只读时，
    子代理不能还按启动配置里的宽松模式跑。
    """

    task_id: str
    spec: SubagentSpec
    cwd: str
    depth: int
    session_dir: str
    parent_session_file: str | None
    permission_mode: PermissionMode | None = None
    permission_restriction: PermissionRestriction | None = None
    #: 派生时父会话正在使用的思考强度选择。``auto`` 由子代理模型重新解析。
    effort: EffortSelection = "auto"
    #: 后台会话分离时传入已经克隆好的会话树；``None`` 表示新建一份空会话。
    fork: SessionManager | None = None
    #: 父会话的记忆位置与授权范围。子代理只拿定义允许的那个范围。
    memory_parent: MemorySessionRef | None = None


type SpawnFactory = Callable[[SpawnRequest], AgentSession]


@dataclass(slots=True)
class SubagentOwner:
    """持有 ``task`` 工具的那一个会话。``session`` 在装配完成后填入。"""

    runtime: SubagentRuntime
    depth: int
    session: AgentSession | None = None


def _error_result(text: str, *, details: JsonValue = None) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text=text)], details=details, is_error=True)


def _final_text(child: AgentSession | None) -> str:
    """子代理最后一条助手消息的文本。父会话只需要这一段结论。"""
    if child is None:
        return ""
    for message in reversed(child.agent.state.messages):
        if not isinstance(message, AssistantMessage):
            continue
        parts = [block.text for block in message.content if isinstance(block, TextContent)]
        if parts:
            return "\n".join(parts)[:SUMMARY_LIMIT]
    return ""


def _collect_paths(event: SessionEvent, paths: list[str]) -> None:
    """从工具调用参数里收集关键文件路径；结果文本与文件清单都靠它。"""
    if isinstance(event, ToolExecutionStartEvent):
        candidate = event.args.get("path")
        if isinstance(candidate, str) and candidate.strip():
            paths.append(candidate.strip())


class SubagentRuntime:
    """进程级运行时。一个进程一份，多个父会话各自通过 :meth:`bind` 接进来。"""

    def __init__(
        self,
        *,
        settings: SubagentSettings,
        specs: Sequence[SubagentSpec],
        spawn: SpawnFactory,
        worktree_root: str,
        parent_cwd: str,
        session_root: str | None = None,
        agent_dir: str | None = None,
        known_tools: Sequence[str] = (),
        definition_diagnostics: Sequence[DefinitionDiagnostic] = (),
        clock: Clock | None = None,
    ) -> None:
        self._settings = settings
        self._specs = tuple(specs)
        self._spawn = spawn
        self._worktree_root = os.path.abspath(worktree_root)
        self._parent_cwd = os.path.abspath(parent_cwd)
        self._session_root = os.path.abspath(
            session_root
            if session_root is not None
            else os.path.join(os.path.dirname(self._worktree_root), "subagents")
        )
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._agent_dir = None if agent_dir is None else os.path.abspath(agent_dir)
        self._known_tools = tuple(known_tools)
        self._diagnostics = tuple(definition_diagnostics)
        self._registry = SubagentRegistry(
            max_background=settings.max_background,
            max_concurrent=settings.max_concurrent,
        )
        self._notified: set[str] = set()
        #: 运行中的子会话。``/tasks send`` 通过这些引用把消息投给子代理。
        self._children: dict[str, AgentSession] = {}

    # ---------------------------------------------------------------- 只读

    @property
    def registry(self) -> SubagentRegistry:
        return self._registry

    @property
    def settings(self) -> SubagentSettings:
        return self._settings

    def specs(self) -> tuple[SubagentSpec, ...]:
        return self._specs

    def lookup(self, name: str) -> SubagentSpec | None:
        return definition_by_name(self._specs, name)

    def agents_wire(self) -> list[dict[str, JsonValue]]:
        return [spec.wire() for spec in self._specs]

    @property
    def definition_diagnostics(self) -> tuple[DefinitionDiagnostic, ...]:
        return self._diagnostics

    def diagnostics_wire(self) -> list[dict[str, JsonValue]]:
        return [issue.wire() for issue in self._diagnostics]

    def settings_wire(self) -> dict[str, JsonValue]:
        return self._settings.wire()

    def tasks_wire(self) -> list[dict[str, JsonValue]]:
        return [task.wire() for task in self._registry.tasks()]

    def reload(self) -> DefinitionScan:
        """重新扫描定义目录。运行中的任务不受影响，后续派生使用新定义。"""
        if self._agent_dir is None:
            raise RuntimeError("这次运行没有记录配置目录，无法重新扫描子代理定义")
        scan = load_definitions(
            agent_dir=Path(self._agent_dir),
            cwd=self._parent_cwd,
            known_tools=self._known_tools,
        )
        self._specs = scan.specs
        self._diagnostics = scan.diagnostics
        return scan

    async def send(self, task_id: str, text: str) -> str:
        """给运行中的子代理追加一条消息。父代理与子代理之间的唯一通信入口。"""
        task = self._registry.get(task_id)
        if task is None:
            return f"没有任务 {task_id}"
        if task.status != "running":
            return f"任务 {task_id} 状态是 {task.status}，不能再发送消息"
        child = self._children.get(task_id)
        if child is None:
            return f"任务 {task_id} 没有可写的子会话（同步任务只能在当前回合内完成）"
        if not text.strip():
            return "消息不能为空"
        await child.follow_up(text)
        return f"消息已排队给任务 {task_id}，子代理下一次停下时会读到"

    def cancel(self, task_id: str) -> str:
        """取消一个运行中的后台任务；同步任务没有独立句柄，不能从这里停。"""
        task = self._registry.get(task_id)
        if task is None:
            return f"没有任务 {task_id}"
        if task.status != "running":
            return f"任务 {task_id} 状态是 {task.status}，不需要取消"
        handle = self._registry.handle(task_id)
        if handle is None:
            return f"任务 {task_id} 是同步任务，取消请直接中断当前回合"
        handle.cancel()
        self._registry.finish(
            task_id,
            status="cancelled",
            error="用户通过 /tasks cancel 取消",
            finished_ms=self._clock.monotonic_ms(),
        )
        return f"已取消任务 {task_id}"

    def clear_finished(self) -> tuple[str, ...]:
        removed = self._registry.clear_finished()
        for task_id in removed:
            self._notified.discard(task_id)
        return removed

    # ------------------------------------------------------------ 装配接线

    def new_owner(self, depth: int) -> SubagentOwner:
        return SubagentOwner(runtime=self, depth=depth)

    def bind(self, owner: SubagentOwner) -> None:
        """只把第 0 层会话接成后台结果的汇合点。会话 ``dispose`` 时会清掉监听器。

        子会话不订阅：它的 ``agent_end`` 若也去 ``wait_all()``，就会等到正在跑它的
        那个后台任务自己，形成自等待。所有后台结果统一在顶层父会话的
        ``agent_end`` 汇合，嵌套派生出来的任务也一样。
        """
        if owner.depth > 0:
            return
        session = owner.session
        if session is None:
            raise RuntimeError("子代理运行时绑定的会话还没有构造完成")

        async def listener(event: SessionEvent) -> None:
            await self._on_parent_event(owner, event)

        session.subscribe(listener)

    def make_task_tool(self, owner: SubagentOwner) -> AgentTool:
        """造 ``task`` 工具。``owner`` 是持有它的那一个会话，不是全局当前会话。"""
        names = "; ".join(f"{spec.name}: {spec.description}" for spec in self._specs)
        description = TASK_DESCRIPTION.format(agents=names)

        async def execute(
            tool_call_id: str,
            args: dict[str, JsonValue],
            signal: CancelToken | None,
            on_update: ToolUpdateSink,
        ) -> AgentToolResult:
            del tool_call_id, on_update
            return await self.execute(
                agent=string_arg(args, "agent"),
                prompt=string_arg(args, "prompt"),
                background=optional_bool_arg(args, "run_in_background") or False,
                owner=owner,
                signal=signal,
            )

        return AgentTool(
            name=TASK_TOOL_NAME,
            label=TASK_TOOL_NAME,
            description=description,
            parameters=TASK_PARAMETERS,
            execute=execute,
            # 子代理自己有整轮预算（``timeout_seconds``）。循环的硬停止点晚于它，
            # 只在子会话没有按自己的预算收尾时兜底——一条跑不完的子任务不该拖住父会话。
            default_timeout_s=self._settings.timeout_seconds,
            max_timeout_s=self._settings.timeout_seconds,
        )

    # ---------------------------------------------------------------- 执行

    async def execute(
        self,
        *,
        agent: str,
        prompt: str,
        background: bool,
        owner: SubagentOwner,
        signal: CancelToken | None = None,
    ) -> AgentToolResult:
        """校验 → 登记 → 同步执行或派出后台任务。所有可预期失败都变成 is_error。"""
        if owner.depth >= self._settings.max_depth:
            return _error_result(
                f"子代理嵌套深度已达上限 {self._settings.max_depth}：当前在第 "
                f"{owner.depth} 层。子代理不能再派生子代理。"
            )
        spec = self.lookup(agent)
        if spec is None:
            names = ", ".join(item.name for item in self._specs)
            return _error_result(f"未知子代理 {agent!r}；可用：{names}。用 /agents 查看定义。")
        if not prompt.strip():
            return _error_result("prompt 不能为空：子代理看不到父会话，任务必须自包含")
        if signal is not None and signal.cancelled:
            return _error_result(
                f"Operation aborted（{signal.reason or '运行已取消'}）：不再启动新的子代理"
            )

        parent = owner.session
        parent_file = parent.session.get_session_file() if parent is not None else None
        parent_engine = parent.permission_engine if parent is not None else None
        parent_mode = parent_engine.settings.mode if parent_engine is not None else None
        parent_restriction = (
            parent_engine.settings.restriction if parent_engine is not None else None
        )
        parent_effort: EffortSelection = parent.effort if parent is not None else "auto"
        parent_memory = parent.memory_ref() if parent is not None else None
        try:
            task = self._registry.create(
                agent=agent,
                prompt=prompt,
                background=background,
                depth=owner.depth + 1,
                cwd=self._parent_cwd,
                started_ms=self._clock.monotonic_ms(),
            )
        except SubagentLimitError as exc:
            # 超限立刻失败，不排队：模型要知道"上限是多少"才能改写计划，排队只会让
            # 它以为调用还在跑。
            return _error_result(f"本次没有启动子代理。{exc}")
        except Exception as exc:
            return _error_result(f"无法登记子代理任务：{type(exc).__name__}: {exc}")

        if background:
            handle: WorktreeHandle | None = None
            if spec.isolation == "none":
                task.cwd = self._parent_cwd
                location = f"共享工作目录 {self._parent_cwd}"
            else:
                try:
                    handle = await create_worktree(
                        cwd=self._parent_cwd, root=self._worktree_root, task_id=task.id
                    )
                except (GitError, GitWorkspaceError, OSError) as exc:
                    message = f"{type(exc).__name__}: {exc}"
                    self._registry.finish(
                        task.id,
                        status="failed",
                        error=message,
                        finished_ms=self._clock.monotonic_ms(),
                    )
                    return _error_result(
                        f"后台子代理 {task.id} 启动失败：{message}。"
                        "后台任务要求当前目录是至少有一次提交的 Git 仓库；"
                        "可以改用同步任务、把 isolation 设为 none，或在别处初始化仓库。",
                        details=task.wire(),
                    )
                task.cwd = handle.path
                task.worktree = handle.path
                task.branch = handle.branch
                location = f"工作树 {handle.path}"
            runner = asyncio.create_task(
                self._background(
                    task,
                    spec,
                    prompt,
                    handle,
                    parent_file,
                    parent_mode,
                    parent_restriction,
                    parent_effort,
                    parent_memory,
                )
            )
            self._registry.attach(task.id, runner)
            return AgentToolResult(
                content=[
                    TextContent(
                        text=(
                            f"后台子代理 {task.id}（{agent}）已启动，{location}。"
                            "结果会在本次运行结束时以一条通知回到主会话；"
                            "用 /tasks 查看状态，/agents 查看定义。"
                        )
                    )
                ],
                details=task.wire(),
            )

        await self._execute_task(
            task,
            spec,
            prompt,
            signal,
            None,
            parent_file,
            parent_mode,
            parent_restriction,
            parent_effort,
            memory_parent=parent_memory,
        )
        if task.status != "completed":
            return _error_result(task.result_text(), details=task.wire())
        return AgentToolResult(content=[TextContent(text=task.result_text())], details=task.wire())

    async def start_detached(
        self,
        *,
        session: AgentSession,
        prompt: str,
        spec_name: str = "background",
        notify: Callable[[SubagentTask], Awaitable[None]] | None = None,
    ) -> SubagentTask:
        """把当前会话克隆成一份后台 Agent，并立刻返回任务记录。

        克隆发生在会话管理层：新会话文件包含当前活动分支的全部条目，头里的
        ``parentSession`` 指回原文件。子代理看到的是同一段对话，后续写入只落在新文件。
        工作目录与父会话共享；后台任务的交付物是摘要与子会话文件。

        ``notify`` 在任务收尾后调用一次，用来把结果送回原会话。分离任务的句柄不参与
        ``wait_all``：它不属于任何一次回合的收尾，父会话结束一回合时不该等它。
        """
        spec = self.lookup(spec_name)
        if spec is None:
            raise ValueError(f"没有名为 {spec_name!r} 的子代理定义")
        if not prompt.strip():
            raise ValueError("后台会话需要一个非空任务")
        clone = session.session.clone()
        parent_file = session.session.get_session_file()
        parent_engine = session.permission_engine
        parent_mode = parent_engine.settings.mode if parent_engine is not None else None
        parent_restriction = (
            parent_engine.settings.restriction if parent_engine is not None else None
        )
        parent_effort = session.effort
        parent_memory = session.memory_ref()
        task = self._registry.create(
            agent=spec.name,
            prompt=prompt,
            background=True,
            depth=1,
            cwd=self._parent_cwd,
            started_ms=self._clock.monotonic_ms(),
        )
        runner = asyncio.create_task(
            self._run_detached(
                task,
                spec,
                prompt,
                clone,
                parent_file,
                parent_mode,
                parent_restriction,
                parent_effort,
                notify,
                parent_memory,
            )
        )
        self._registry.attach(task.id, runner, detached=True)
        return task

    async def _run_detached(
        self,
        task: SubagentTask,
        spec: SubagentSpec,
        prompt: str,
        clone: SessionManager,
        parent_file: str | None,
        parent_mode: PermissionMode | None,
        parent_restriction: PermissionRestriction | None,
        parent_effort: EffortSelection,
        notify: Callable[[SubagentTask], Awaitable[None]] | None,
        parent_memory: MemorySessionRef | None,
    ) -> None:
        await self._execute_task(
            task,
            spec,
            prompt,
            None,
            None,
            parent_file,
            parent_mode,
            parent_restriction,
            parent_effort,
            fork=clone,
            memory_parent=parent_memory,
        )
        # 结果已经直接交给原会话，``agent_end`` 汇合时不能再注入一次。
        self._notified.add(task.id)
        if notify is not None:
            await notify(task)

    async def _background(
        self,
        task: SubagentTask,
        spec: SubagentSpec,
        prompt: str,
        handle: WorktreeHandle | None,
        parent_file: str | None,
        parent_mode: PermissionMode | None,
        parent_restriction: PermissionRestriction | None,
        parent_effort: EffortSelection,
        parent_memory: MemorySessionRef | None,
    ) -> None:
        await self._execute_task(
            task,
            spec,
            prompt,
            None,
            handle,
            parent_file,
            parent_mode,
            parent_restriction,
            parent_effort,
            memory_parent=parent_memory,
        )

    async def _execute_task(
        self,
        task: SubagentTask,
        spec: SubagentSpec,
        prompt: str,
        signal: CancelToken | None,
        handle: WorktreeHandle | None,
        parent_file: str | None,
        parent_mode: PermissionMode | None,
        parent_restriction: PermissionRestriction | None,
        parent_effort: EffortSelection,
        *,
        fork: SessionManager | None = None,
        memory_parent: MemorySessionRef | None = None,
    ) -> None:
        """跑一个子代理并把结果写进登记记录。异常一律变成 failed 状态。"""
        child: AgentSession | None = None
        watcher: asyncio.Task[None] | None = None
        paths: list[str] = []
        unsubscribe: Callable[[], None] | None = None
        try:
            child = self._spawn(
                SpawnRequest(
                    task_id=task.id,
                    spec=spec,
                    cwd=task.cwd,
                    depth=task.depth,
                    session_dir=os.path.join(self._session_root, task.id),
                    parent_session_file=parent_file,
                    permission_mode=parent_mode,
                    permission_restriction=parent_restriction,
                    effort=parent_effort,
                    fork=fork,
                    memory_parent=memory_parent,
                )
            )
            task.session_file = child.session.get_session_file()
            self._children[task.id] = child
            unsubscribe = child.subscribe(lambda event: _collect_paths(event, paths))
            if signal is not None:
                watcher = asyncio.create_task(self._watch_cancel(child, signal))
            await asyncio.wait_for(child.prompt(prompt), timeout=self._settings.timeout_seconds)
            usage = {
                "input": child.usage.input,
                "output": child.usage.output,
                "totalTokens": child.usage.total_tokens,
            }
            files = tuple(dict.fromkeys(paths))
            diff = ""
            if handle is not None:
                diff, work_files = await collect_diff(handle)
                files = tuple(dict.fromkeys([*files, *work_files]))
            self._registry.finish(
                task.id,
                status="completed",
                summary=_final_text(child),
                files=files,
                diff=diff,
                usage=usage,
                cost_usd=child.usage.cost.total,
                finished_ms=self._clock.monotonic_ms(),
            )
        except asyncio.CancelledError:
            if task.status == "running":
                self._registry.finish(
                    task.id,
                    status="cancelled",
                    error="父会话收尾，子代理被取消",
                    summary=_final_text(child),
                    finished_ms=self._clock.monotonic_ms(),
                )
            else:
                task.summary = _final_text(child) or task.summary
            raise
        except Exception as exc:
            self._registry.finish(
                task.id,
                status="failed",
                error=f"{type(exc).__name__}: {exc}",
                summary=_final_text(child),
                finished_ms=self._clock.monotonic_ms(),
            )
        finally:
            self._children.pop(task.id, None)
            if unsubscribe is not None:
                unsubscribe()
            if watcher is not None:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            if child is not None:
                await child.dispose()

    @staticmethod
    async def _watch_cancel(child: AgentSession, signal: CancelToken) -> None:
        """父 run 被取消时把取消传给子会话，让它写下 ``aborted`` 消息。"""
        while not signal.cancelled:
            await asyncio.sleep(0.05)
        await child.abort()

    # -------------------------------------------------------- 结果回传与收尾

    async def _on_parent_event(self, owner: SubagentOwner, event: SessionEvent) -> None:
        """``agent_end`` 是后台结果与父会话的唯一汇合点。"""
        if not isinstance(event, AgentEndWithRetryEvent) or event.will_retry:
            return
        await self._registry.wait_all()
        session = owner.session
        if session is None or session.is_disposed:
            return
        for task in self._registry.tasks():
            if not task.background or task.id in self._notified:
                continue
            if task.status not in ("completed", "failed", "cancelled"):
                continue
            self._notified.add(task.id)
            await session.follow_up(
                f"[后台子代理结果 · {task.id} · {task.agent}]\n{task.result_text()}\n"
                "请把上面的摘要与 diff 汇总进你的回答；不要重复派生同一个任务。"
            )

    async def wait_background(self) -> None:
        """进程退出前等齐后台任务，避免子会话写到一半被截断。"""
        await self._registry.wait_all()

    def cancel_background(self) -> None:
        self._registry.cancel_all()


__all__ = [
    "SpawnFactory",
    "SpawnRequest",
    "SubagentOwner",
    "SubagentRuntime",
]
