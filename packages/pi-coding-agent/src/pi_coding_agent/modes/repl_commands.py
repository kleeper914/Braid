"""slash 命令的解析表（S16）。

对应上游 ``pi/packages/coding-agent/src/modes/interactive/interactive-mode.ts`` 的
``setupEditorSubmitHandler``：那里是一串 ``if (text === "/xxx")`` 的字符串比较，
命令与副作用写在同一处。Python 侧把"认出是哪条命令"抽成纯函数，理由是它需要被
单独测试（PLAN S16 的测试清单第一条就是"命令解析单元测试（参数、别名、错误）"），
而副作用需要会话对象，两者耦合在一起就只能靠终端手工验证。

## 契约

- 只有以 ``/`` 开头的输入才是命令；其余是普通提问（返回 ``None``）。
- 命令名大小写不敏感，别名归一成规范名（``/q`` → ``quit``）。
- 参数是第一个空格之后的**原文**（保留内部空格），首尾空白去掉。
- 不接受参数的命令带了参数 → :class:`CommandError`，而不是静默忽略：
  用户打了 ``/quit now`` 说明他以为有别的用法，静默退出更糟。
- 未知命令 → :class:`CommandError`，由 REPL 打印后继续循环（不退出）。

命令不进入模型上下文（PLAN S16 契约）：解析发生在 :meth:`Repl._handle_command`，
它不发 ``session.prompt``。唯一可能产生消息的是命令自己明确调用的动作
（``/compact`` 会写一条压缩条目），那是会话操作的结果，不是"用户发了一句话"。

## 扩展命令（S18）

``parse_slash_command`` 接受一张额外的命令表（``extra``）：扩展注册的命令由 REPL
在每次解析时传进来。合并规则是"内置优先"——扩展不能遮蔽 ``/help`` 这类内建命令，
冲突由 REPL 报出来（见 :meth:`Repl._extension_specs`）。放在解析参数里而不是让
解析器持有扩展运行时：这个函数是纯的，可以被单元测试直接喂字符串。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

__all__ = [
    "ALIASES",
    "SPECS",
    "CommandError",
    "CommandSpec",
    "SlashCommand",
    "parse_slash_command",
]


class CommandError(Exception):
    """命令不可用（未知、空名、多余参数）。REPL 打印它，不退出。"""


@dataclass(slots=True, frozen=True)
class CommandSpec:
    """一条命令的元信息：规范名、用法、一句话说明、是否接受参数。"""

    name: str
    usage: str
    summary: str
    takes_args: bool = False


#: 命令表。顺序即 ``/help`` 的输出顺序。
SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("help", "/help", "列出可用命令"),
    CommandSpec("model", "/model [provider/id]", "查看模型目录或切换模型", True),
    CommandSpec("mcp", "/mcp", "查看 MCP 服务器的连接状态与工具数量"),
    CommandSpec("status", "/status", "查看会话状态、上下文占用、用量与费用"),
    CommandSpec("context", "/context", "只查看上下文占用与自动压缩阈值"),
    CommandSpec("compact", "/compact [要求]", "压缩当前上下文，可给摘要侧重点", True),
    CommandSpec("resume", "/resume [会话文件]", "查看当前会话文件，或切换到另一个会话", True),
    CommandSpec("clear", "/clear", "开始一个新会话（旧会话已落盘）"),
    CommandSpec("quit", "/quit", "退出 REPL"),
)

_SPEC_BY_NAME: dict[str, CommandSpec] = {spec.name: spec for spec in SPECS}

#: 别名 → 规范名。上游有大量同义入口（``/new`` 与 ``/clear`` 等价），这里只保留
#: 敲一两次键就能打到的那几个。
ALIASES: dict[str, str] = {
    "?": "help",
    "h": "help",
    "q": "quit",
    "exit": "quit",
    "new": "clear",
    "models": "model",
    "ctx": "context",
}


@dataclass(slots=True, frozen=True)
class SlashCommand:
    """解析结果：规范名 + 参数原文。"""

    name: str
    args: str = ""
    raw: str = ""

    @property
    def spec(self) -> CommandSpec:
        """对应的命令元信息（``name`` 一定是规范名）。"""
        return _SPEC_BY_NAME[self.name]


def parse_slash_command(
    text: str, extra: Mapping[str, CommandSpec] | None = None
) -> SlashCommand | None:
    """把一行输入解析成命令；不是命令时返回 ``None``。

    :param extra: 扩展注册的命令（S18）。键是命令名，不含前导 ``/``。内建命令优先：
      同名项被忽略，调用方负责报冲突。
    :raises CommandError: 以 ``/`` 开头但不是合法命令（空名、未知、多余参数）。
    """
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    body = stripped[1:]
    if not body.strip():
        raise CommandError("空命令：`/` 后面要跟命令名，输入 /help 查看")
    head, _, rest = body.partition(" ")
    name = ALIASES.get(head.lower(), head.lower())
    spec = _SPEC_BY_NAME.get(name)
    if spec is None and extra is not None:
        spec = extra.get(name)
    if spec is None:
        raise CommandError(f"未知命令：/{head}（输入 /help 查看可用命令）")
    args = rest.strip()
    if args and not spec.takes_args:
        raise CommandError(f"{spec.usage} 不接受参数，收到：{args}")
    return SlashCommand(name=name, args=args, raw=stripped)
