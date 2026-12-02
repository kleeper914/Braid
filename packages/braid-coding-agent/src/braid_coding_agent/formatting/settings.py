"""格式化命令的配置与 ``format`` 工具。

## 为什么是一个工具，而不是"保存后自动格式化"的钩子

钩子会在模型看不到的地方改文件：``write`` 写进 100 个字符的缩进，钩子把它重排成
80，模型下一回合读到的内容与它自己写的不一样，diff 也解释不清。工具则是可审计的：
模型说"我要格式化这个文件"，权限引擎按 ``format`` 这个名字与路径判定，结果里写明
跑了哪条命令、文件有没有被改动。

## 命令是 argv 数组，必须含 ``{path}``

```json
{
  "format": {
    "commands": {
      ".py": ["ruff", "format", "{path}"],
      ".ts": ["npx", "prettier", "--write", "{path}"]
    }
  }
}
```

要求 ``{path}`` 是刻意的：没有占位符的命令（``prettier --write`` 不带文件）会去格式化
stdin 或者整个仓库，两种都不是"格式化我刚写的这个文件"。配置读取时就拒绝这种写法，
比在第一次调用时格式化半个仓库便宜得多。

同一个扩展名只配一条命令。需要串两条（先 ``isort`` 再 ``black``）时，把它写成项目脚本
（``./scripts/fmt.sh``）由 ``format.commands`` 调用，不要在工具里引入"步骤数组"——
那等于在配置里重写一遍 shell。
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, field

#: 单次格式化的默认超时（秒）。
DEFAULT_FORMAT_TIMEOUT_SECONDS = 30.0
#: 命令里代表目标文件的占位符。
PATH_PLACEHOLDER = "{path}"


@dataclass(slots=True, frozen=True)
class FormatSettings:
    """扩展名 → 格式化命令。键是归一化后的扩展名（带前导点、小写）。"""

    enabled: bool = True
    timeout_seconds: float = DEFAULT_FORMAT_TIMEOUT_SECONDS
    commands: Mapping[str, tuple[str, ...]] = field(default_factory=dict[str, tuple[str, ...]])

    @property
    def has_commands(self) -> bool:
        """有配置时才给会话装 ``format`` 工具。"""
        return self.enabled and bool(self.commands)

    def command_for(self, path: str) -> tuple[str, ...] | None:
        return self.commands.get(os.path.splitext(path)[1].lower())

    def extensions(self) -> tuple[str, ...]:
        return tuple(self.commands)

    def describe(self) -> str:
        if not self.commands:
            return "未配置格式化命令"
        pairs = (f"{extension}={shlex.join(argv)}" for extension, argv in self.commands.items())
        return " ".join(pairs)


def build_argv(template: tuple[str, ...], path: str) -> list[str]:
    """把 ``{path}`` 换成绝对路径。配置读取时已保证占位符存在。"""
    return [token.replace(PATH_PLACEHOLDER, path) for token in template]


def build_shell_command(template: tuple[str, ...], path: str) -> str:
    """交给 shell 执行的完整命令。argv 用 ``shlex.join`` 引号化，路径里有空格也安全。"""
    return shlex.join(build_argv(template, path))


__all__ = [
    "DEFAULT_FORMAT_TIMEOUT_SECONDS",
    "PATH_PLACEHOLDER",
    "FormatSettings",
    "build_argv",
    "build_shell_command",
]
