"""子代理的运行参数与一份代理定义。

四个运行参数都由 ``agents`` 配置节给出，含义是边界而不是偏好：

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
from braid_coding_agent.permissions.model import (
    LEGACY_PERMISSION_MODES,
    PERMISSION_MODES,
    PERMISSION_RESTRICTIONS,
    PermissionMode,
    PermissionRestriction,
)

DEFAULT_MAX_DEPTH: Final[int] = 1
MAX_ALLOWED_DEPTH: Final[int] = 2
DEFAULT_MAX_BACKGROUND: Final[int] = 2
DEFAULT_MAX_CONCURRENT: Final[int] = 8
DEFAULT_TIMEOUT_SECONDS: Final[float] = 300.0
DEFAULT_MAX_TURNS: Final[int] = 20

type TaskStatus = Literal["running", "completed", "failed", "cancelled"]
type MemoryScope = Literal["none", "user", "project", "session"]
type IsolationMode = Literal["inherit", "none", "worktree"]

#: 审批模式的宽松程度。子代理的模式永远不能超过派生它的那个会话。
_PERMISSION_RANK: Final[dict[PermissionMode, int]] = {
    "default": 0,
    "auto": 1,
    "full": 2,
}

#: 只读限制的严格程度。数字越大，限制越强。
_RESTRICTION_RANK: Final[dict[PermissionRestriction, int]] = {
    "normal": 0,
    "plan": 1,
    "read-only": 2,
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
    #: ``None`` 表示继承父会话当前的只读限制。
    restriction: PermissionRestriction | None = None
    #: 定义文件里写的原始标签，供界面与 wire 展示。
    permission_label: str | None = None
    model: str | None = None
    max_turns: int = DEFAULT_MAX_TURNS
    #: 预加载正文的 Skills。名字在装配期解析，找不到就直接失败。
    skills: tuple[str, ...] = ()
    #: 指定 MCP Server。当前版本只保留接口，不改变子代理可见的工具。
    mcp_servers: tuple[str, ...] = ()
    #: 子代理可读取的记忆范围；``none`` 表示不装配记忆。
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
            "permissionMode": self.permission_label or self.permission_mode or "inherit",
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


def clamp_permission(
    parent_mode: PermissionMode,
    parent_restriction: PermissionRestriction,
    requested_mode: PermissionMode | None,
    requested_restriction: PermissionRestriction | None,
) -> tuple[PermissionMode, PermissionRestriction]:
    """取两者里更严的审批模式与限制，堵住子代理越权。"""
    mode = parent_mode
    if (
        requested_mode is not None
        and _PERMISSION_RANK[requested_mode] < _PERMISSION_RANK[parent_mode]
    ):
        mode = requested_mode
    restriction = parent_restriction
    if (
        requested_restriction is not None
        and _RESTRICTION_RANK[requested_restriction] > _RESTRICTION_RANK[parent_restriction]
    ):
        restriction = requested_restriction
    return mode, restriction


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
    """解析新的审批模式；旧名只用于迁移定义文件里的写法。"""
    for mode in PERMISSION_MODES:
        if mode == value:
            return mode
    legacy = LEGACY_PERMISSION_MODES.get(value)
    if legacy is not None:
        return legacy[0]
    available = (*PERMISSION_MODES, *tuple(LEGACY_PERMISSION_MODES))
    raise ValueError(f"{where}: 只支持 {', '.join(available)}，收到 {value!r}")


def as_permission_restriction(value: str, *, where: str) -> PermissionRestriction | None:
    """把技能或定义里的权限名折算成限制层；新审批模式没有额外限制。"""
    for restriction in PERMISSION_RESTRICTIONS:
        if restriction == value:
            return restriction
    for mode in PERMISSION_MODES:
        if mode == value:
            return None
    legacy = LEGACY_PERMISSION_MODES.get(value)
    if legacy is not None:
        return legacy[1]
    raise ValueError(f"{where}: 只支持 {', '.join(PERMISSION_RESTRICTIONS)}，收到 {value!r}")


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
    "as_permission_restriction",
    "clamp_permission",
    "resolve_tools",
]
