"""会话生命周期驱动的记忆自动化。

运行时只负责在合适的事件之后把会话交给 Durable 的任务队列，并把失败记录下来。
它不阻塞主对话，也不直接写入正式记忆。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from braid_ai.models import Models
from braid_ai.utils.clock import Clock
from braid_coding_agent.memory.context import MemoryContext
from braid_coding_agent.memory.durable_adapter import build_durable_manager
from braid_coding_agent.memory.durable_commands import build_conversation
from braid_durable import (
    AutomationTrigger,
    Conversation,
    DurableError,
    DurableMemoryManager,
    MemoryScope,
)

if TYPE_CHECKING:
    from braid_coding_agent.session.agent_session import AgentSession

__all__ = ["MemoryAutomationRuntime"]

_DEFAULT_LAST_TURNS = 80


class MemoryAutomationRuntime:
    """按会话事件调度提取与整合任务。"""

    def __init__(
        self,
        *,
        context: MemoryContext,
        session: AgentSession,
        models: Models,
        clock: Clock,
    ) -> None:
        self._context = context
        self._session = session
        self._models = models
        self._clock = clock
        self._manager: DurableMemoryManager | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._errors: list[str] = []
        self._last_scheduled_at = 0
        self._closed = False

    @property
    def manager(self) -> DurableMemoryManager:
        if self._manager is None:
            self._manager = build_durable_manager(
                context=self._context,
                models=self._models,
                model=self._session.model,
                clock=self._clock,
                enable_extraction=True,
            )
        return self._manager

    @property
    def last_error(self) -> str | None:
        return self._errors[-1] if self._errors else None

    @property
    def pending(self) -> int:
        return len(self._tasks)

    def schedule(self, trigger: AutomationTrigger) -> None:
        """按策略与冷却时间决定是否启动一次后台任务。"""
        if self._closed or not self._context.store.access.writable:
            return
        try:
            policy = self.manager.automation.policy()
        except DurableError as exc:
            self._record_error(exc)
            return
        if not policy.enabled or not policy.extraction_enabled:
            return
        if trigger not in policy.event_triggers:
            return
        now = self._clock.now_ms()
        if now - self._last_scheduled_at < policy.cooldown_seconds * 1000:
            return
        try:
            conversation = build_conversation(self._session, _DEFAULT_LAST_TURNS)
        except DurableError:
            return
        if (
            len(conversation.turns) < policy.min_turns
            or conversation.total_chars < policy.min_chars
        ):
            return
        scope = self._extraction_scope(policy.allowed_scopes)
        if scope is None:
            return
        self._last_scheduled_at = now
        task = asyncio.create_task(self._run(conversation, scope, trigger))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def run_pending(self) -> None:
        """等待当前已排队的后台任务结束。测试与关闭流程使用。"""
        while self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)

    async def shutdown(self) -> None:
        self._closed = True
        await self.run_pending()

    async def _run(
        self,
        conversation: Conversation,
        scope: MemoryScope,
        trigger: AutomationTrigger,
    ) -> None:
        try:
            job = await self.manager.automation.run_extraction_now(
                self._context.durable_identity(),
                conversation=conversation,
                scope=scope,
                trigger=trigger,
                origin="agent",
            )
            if job is not None and job.status == "failed":
                self._errors.append(job.error or "自动提取失败")
            await self.manager.automation_run(actor=self._context.durable_identity())
        except Exception as exc:
            self._record_error(exc)

    def _extraction_scope(self, allowed: tuple[MemoryScope, ...]) -> MemoryScope | None:
        scopes = self._context.store.access.scopes
        for candidate in ("project", "session", "user"):
            if candidate in allowed and candidate in scopes:
                return candidate
        return None

    def _record_error(self, exc: Exception) -> None:
        self._errors.append(f"{type(exc).__name__}: {exc}")
        if len(self._errors) > 20:
            del self._errors[:-20]
