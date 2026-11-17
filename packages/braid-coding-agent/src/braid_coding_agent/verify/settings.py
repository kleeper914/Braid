"""验证命令的配置形状：按什么顺序跑、各自超时多久、失败几次就停。

``[[verify.commands]]`` 是一个有序数组，顺序就是执行顺序。典型的一份配置把
"最便宜、最快给出信号的检查"放前面：lint → 类型 → 测试。``fail_fast = false``
（默认）会把全部命令跑完再汇总，因为模型一次拿到三类错误比修一轮问一轮更省请求；
把最慢的测试放前面时，``fail_fast = true`` 更合适。

``max_consecutive_failures`` 是**连续**失败的上限：一次验证通过就把计数清零。
它保护的是"改一版跑一次、跑了三次还是红的"这种循环——三次之后工具拒绝再跑，
模型必须停下把剩余错误报给用户。

命令是**一段字符串**，交给 shell 执行。这与 ``bash`` 工具一致：验证命令天然需要
管道与 ``&&``（``uv run pytest -q 2>&1 | tail -40``），拆成 argv 会让常见写法写不出来。
代价是配置里的字符串等价于一条 shell 命令，谁改配置谁就拥有这段执行权——配置本来
就是这个级别的东西，``[lsp.*].command`` 里的 argv 也是同一个信任边界。
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: 单条验证命令的默认超时（秒）。整套测试在中等项目上常在五分钟上下。
DEFAULT_VERIFY_TIMEOUT_SECONDS = 600.0
#: 连续失败多少次后停止。路线图给的是 3。
DEFAULT_MAX_CONSECUTIVE_FAILURES = 3


@dataclass(slots=True, frozen=True)
class VerifyCommand:
    """一条验证命令。``name`` 用于汇总行，``timeout_seconds`` 覆盖全局值。"""

    name: str
    command: str
    timeout_seconds: float | None = None


@dataclass(slots=True, frozen=True)
class VerifySettings:
    """验证闭环的全部配置。"""

    enabled: bool = True
    timeout_seconds: float = DEFAULT_VERIFY_TIMEOUT_SECONDS
    fail_fast: bool = False
    max_consecutive_failures: int = DEFAULT_MAX_CONSECUTIVE_FAILURES
    commands: tuple[VerifyCommand, ...] = field(default_factory=tuple[VerifyCommand, ...])

    @property
    def has_commands(self) -> bool:
        """有可用命令时才给会话装 ``verify`` 工具。"""
        return self.enabled and bool(self.commands)

    def timeout_for(self, command: VerifyCommand) -> float:
        return self.timeout_seconds if command.timeout_seconds is None else command.timeout_seconds

    def names(self) -> tuple[str, ...]:
        return tuple(command.name for command in self.commands)


__all__ = [
    "DEFAULT_MAX_CONSECUTIVE_FAILURES",
    "DEFAULT_VERIFY_TIMEOUT_SECONDS",
    "VerifyCommand",
    "VerifySettings",
]
