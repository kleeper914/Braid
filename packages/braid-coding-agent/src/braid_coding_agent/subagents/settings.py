"""子代理的运行参数与一份代理定义。

四个运行参数都由 ``[agents]`` 配置表给出，含义是边界而不是偏好：

- ``max_depth``：父会话为 0 层，一层子代理为 1 层。默认 1，最多允许调到 2。
  层数在**装配期**决定是否给子会话装 ``task`` 工具，执行期再判一次，
  两处都挡住才不会让模型通过提示词把无限嵌套套出来。
- ``max_background``：同时在跑的后台子代理数量。上限存在的理由是工作树与模型
  请求都要占资源，没有上限时一句"并行做十件事"就能把仓库切成十份。
- ``max_concurrent``：同时在跑的子代理总数，同步与后台一起算。``max_background``
  只约束后台那一类，而一次并行工具批次里的多个同步 ``task`` 调用同样会同时打出
  多个完整会话——那是最容易撞上端点速率限制的路径。
- ``timeout_seconds``：单个子代理的墙钟上限。超时后 ``abort()`` 会让它把
  ``aborted`` 消息写进自己的会话文件，父会话收到 ``is_error`` 结果继续跑。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final, Literal

from braid_ai.types import JsonValue
from braid_coding_agent.permissions.engine import PERMISSION_MODES, PermissionMode

DEFAULT_MAX_DEPTH: Final[int] = 1
MAX_ALLOWED_DEPTH: Final[int] = 2
DEFAULT_MAX_BACKGROUND: Final[int] = 2
DEFAULT_MAX_CONCURRENT: Final[int] = 8
DEFAULT_TIMEOUT_SECONDS: Final[float] = 300.0
DEFAULT_MAX_TURNS: Final[int] = 20

type TaskStatus = Literal["running", "completed", "failed", "cancelled"]
type MemoryScope = Literal["none", "user", "project", "session"]
type IsolationMode = Literal["inherit", "none", "worktree"]

#: 权限模式的宽松程度。子代理的模式永远不能超过派生它的那个会话。
_PERMISSION_RANK: Final[dict[PermissionMode, int]] = {
    "read-only": 0,
    "plan": 1,
    "accept-edits": 2,
    "full": 3,
}


@dataclass(slots=True, frozen=True)
class SubagentSettings:
    """一次进程启动时的子代理边界。"""

    max_depth: int = DEFAULT_MAX_DEPTH
    max_background: int = DEFAULT_MAX_BACKGROUND
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    def wire(self) -> dict[str, JsonValue]:
        return {
            "maxDepth": self.max_depth,
            "maxBackground": self.max_background,
            "maxConcurrent": self.max_concurrent,
            "timeoutSeconds": self.timeout_seconds,
        }


@dataclass(slots=True, frozen=True)
class SubagentSpec:
    """一份代理定义。``source`` 记录它来自内置、全局目录还是项目目录。"""

    name: str
    description: str
    system_prompt: str
    #: ``None`` 表示继承父会话的工具集合；空元组表示这个代理没有任何工具。
    tools: tuple[str, ...] | None = None
    #: 从继承结果或白名单里排除的工具。与 ``tools`` 同时声明同一个名字时从白名单移除。
    disallowed_tools: tuple[str, ...] = ()
    #: ``None`` 表示继承父会话当前的权限模式。
    permission_mode: PermissionMode | None = None
    model: str | None = None
    max_turns: int = DEFAULT_MAX_TURNS
    #: 预加载正文的 Skills。名字在装配期解析，找不到就直接失败。
    skills: tuple[str, ...] = ()
    #: 指定 MCP Server。当前版本只保留接口，不改变子代理可见的工具。
    mcp_servers: tuple[str, ...] = ()
    #: 持久记忆作用域。当前版本只保留接口。
    memory: MemoryScope = "none"
    #: ``inherit`` 跟随后台任务默认策略，``worktree`` 强制独立工作树，
    #: ``none`` 表示与父会话共享工作目录。
    isolation: IsolationMode = "inherit"
    #: 专属生命周期 Hook。当前版本只解析与展示，不执行。
    hooks: dict[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    source: str = "builtin"

    def wire(self) -> dict[str, JsonValue]:
        wire: dict[str, JsonValue] = {
            "name": self.name,
            "description": self.description,
            "tools": list(self.tools) if self.tools is not None else None,
            "disallowedTools": list(self.disallowed_tools),
            "permissionMode": self.permission_mode or "inherit",
            "maxTurns": self.max_turns,
            "skills": list(self.skills),
            "mcpServers": list(self.mcp_servers),
            "memory": self.memory,
            "isolation": self.isolation,
            "hooks": self.hooks,
            "source": self.source,
        }
        if self.model is not None:
            wire["model"] = self.model
        return wire


def clamp_permission_mode(
    parent: PermissionMode, requested: PermissionMode | None
) -> PermissionMode:
    """取两者里更严的那个，堵住"父会话只读、子代理可写"这类越权。"""
    if requested is None:
        return parent
    if _PERMISSION_RANK[parent] < _PERMISSION_RANK[requested]:
        return parent
    return requested


def resolve_tools(spec: SubagentSpec, inherited: tuple[str, ...]) -> tuple[str, ...]:
    """按定义算出子代理最终可用的工具名。

    ``tools`` 缺失时继承父会话的工具集合；``disallowedTools`` 永远从结果里扣除。
    解析顺序固定为"先取白名单或继承，再排除"，两者同时写了同一个名字时定义层
    会从 ``tools`` 移除该名字，因此这里不会遇到"既允许又禁止"的输入。
    """
    base = inherited if spec.tools is None else spec.tools
    banned = set(spec.disallowed_tools)
    return tuple(name for name in base if name not in banned)


def as_permission_mode(value: str, *, where: str) -> PermissionMode:
    for mode in PERMISSION_MODES:
        if mode == value:
            return mode
    raise ValueError(f"{where}: 只支持 {', '.join(PERMISSION_MODES)}，收到 {value!r}")


__all__ = [
    "DEFAULT_MAX_BACKGROUND",
    "DEFAULT_MAX_CONCURRENT",
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_MAX_TURNS",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_ALLOWED_DEPTH",
    "IsolationMode",
    "MemoryScope",
    "SubagentSettings",
    "SubagentSpec",
    "TaskStatus",
    "as_permission_mode",
    "clamp_permission_mode",
    "resolve_tools",
]
