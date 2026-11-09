"""扩展机制：注册点、钩子与错误隔离。

三个子模块，边界只有一条：

```text
api.py     —— 扩展作者看到的东西：ExtensionAPI、事件与结果类型、错误类型
runner.py  —— 装载、卸载、按顺序分发、把异常收成 extension_error
```

会话层（:class:`braid_coding_agent.session.AgentSession`）是唯一把两者接到内核上的地方：
它把 ``before_tool_call`` / ``after_tool_call`` / ``context`` 三个钩子挂到
:class:`braid_agent.Agent` 上，把 ``before_agent_start`` 接到提示词分节，把
``session_before_compact`` 接到压缩流程。扩展因此不需要知道内核长什么样。
"""

from __future__ import annotations

from braid_agent.types import AfterToolCallResult, BeforeToolCallResult
from braid_coding_agent.extensions.api import (
    AppendEntryAction,
    BeforeAgentStartEvent,
    BeforeAgentStartPatch,
    BeforeAgentStartResult,
    CommandHandler,
    ContextEvent,
    ContextResult,
    Extension,
    ExtensionAPI,
    ExtensionError,
    ExtensionErrorListener,
    ExtensionEventName,
    ExtensionHandler,
    ExtensionRuntime,
    InlineExtension,
    RegisteredCommand,
    SessionBeforeCompactEvent,
    SessionBeforeCompactResult,
    SessionShutdownEvent,
    ToolCallEvent,
    ToolResultEvent,
)
from braid_coding_agent.extensions.runner import (
    ExtensionLoadError,
    ExtensionRunner,
    LoadedExtension,
    render_prompt_sections,
)

__all__ = [
    "AfterToolCallResult",
    "AppendEntryAction",
    "BeforeAgentStartEvent",
    "BeforeAgentStartPatch",
    "BeforeAgentStartResult",
    "BeforeToolCallResult",
    "CommandHandler",
    "ContextEvent",
    "ContextResult",
    "Extension",
    "ExtensionAPI",
    "ExtensionError",
    "ExtensionErrorListener",
    "ExtensionEventName",
    "ExtensionHandler",
    "ExtensionLoadError",
    "ExtensionRunner",
    "ExtensionRuntime",
    "InlineExtension",
    "LoadedExtension",
    "RegisteredCommand",
    "SessionBeforeCompactEvent",
    "SessionBeforeCompactResult",
    "SessionShutdownEvent",
    "ToolCallEvent",
    "ToolResultEvent",
    "render_prompt_sections",
]
