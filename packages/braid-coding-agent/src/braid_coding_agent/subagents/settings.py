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

from dataclasses import dataclass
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
    tools: tuple[str, ...]
    permission_mode: PermissionMode
    model: str | None = None
    max_turns: int = DEFAULT_MAX_TURNS
    source: str = "builtin"

    def wire(self) -> dict[str, JsonValue]:
        wire: dict[str, JsonValue] = {
            "name": self.name,
            "description": self.description,
            "tools": list(self.tools),
            "permissionMode": self.permission_mode,
            "maxTurns": self.max_turns,
            "source": self.source,
        }
        if self.model is not None:
            wire["model"] = self.model
        return wire


def clamp_permission_mode(parent: PermissionMode, requested: PermissionMode) -> PermissionMode:
    """取两者里更严的那个，堵住"父会话只读、子代理可写"这类越权。"""
    if _PERMISSION_RANK[parent] < _PERMISSION_RANK[requested]:
        return parent
    return requested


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
    "SubagentSettings",
    "SubagentSpec",
    "TaskStatus",
    "as_permission_mode",
    "clamp_permission_mode",
]
