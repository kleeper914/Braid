"""slash 命令的解析表。

把"认出是哪条命令"抽成纯函数：它需要被单独测试，而副作用需要会话对象，
两者耦合在一起就只能靠终端手工验证。

## 契约

- 只有以 ``/`` 开头的输入才是命令；其余是普通提问（返回 ``None``）。
- 命令名大小写不敏感，别名归一成规范名（``/q`` → ``quit``）。
- 参数是第一个空格之后的**原文**（保留内部空格），首尾空白去掉。
- 不接受参数的命令带了参数 → :class:`CommandError`，而不是静默忽略：
  用户打了 ``/quit now`` 说明他以为有别的用法，静默退出更糟。
- 未知命令 → :class:`CommandError`，由 REPL 打印后继续循环（不退出）。

命令不进入模型上下文：解析发生在 :meth:`Repl._handle_command`，
它不发 ``session.prompt``。唯一可能产生消息的是命令自己明确调用的动作
（``/compact`` 会写一条压缩条目），那条消息属于会话操作的结果。

## 可用命令与预留接口

命令表里每条命令带一个 ``status``：``ready`` 表示 REPL 已经实现它的动作，
``reserved`` 表示只保留指令入口。预留接口照样可以解析、补全、带参数，执行时
统一输出 ``note`` 里的依赖说明；它们对应的能力需要改 agent 执行层，或者落在
尚未实现的切片里，本次改动不进入那一层。``/help`` 按这两组分别列出。

## 扩展命令

``parse_slash_command`` 接受一张额外的命令表（``extra``）：扩展注册的命令由 REPL
在每次解析时传进来。合并规则是"内置优先"——扩展不能遮蔽 ``/help`` 这类内建命令，
冲突由 REPL 报出来（见 :meth:`Repl._extension_specs`）。放在解析参数里而不是让
解析器持有扩展运行时：这个函数是纯的，可以被单元测试直接喂字符串。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

__all__ = [
    "ALIASES",
    "BUILTIN_COMMAND_NAMES",
    "SPECS",
    "CommandError",
    "CommandSpec",
    "CompletionCandidate",
    "SlashCommand",
    "parse_slash_command",
    "reserved_spec",
]


class CommandError(Exception):
    """命令不可用（未知、空名、多余参数）。REPL 打印它，不退出。"""


@dataclass(slots=True, frozen=True)
class CommandSpec:
    """一条命令的元信息：规范名、用法、说明、参数、实现状态与依赖说明。"""

    name: str
    usage: str
    summary: str
    takes_args: bool = False
    status: Literal["ready", "reserved"] = "ready"
    note: str = ""


@dataclass(slots=True, frozen=True)
class CompletionCandidate:
    """一条补全候选：接受后写进输入行的文本、列表里显示的用法与一句话说明。

    技能与内建命令共用这个形状：两者的差别只在注册表，补全列表因此只有一份。
    ``hint`` 是带参数占位的用法，``summary`` 是弹出列表右侧的说明。
    """

    insert: str
    summary: str = ""
    hint: str = ""


#: 命令表。``/help`` 按 ready / reserved 分组，组内顺序即这里的顺序。
SPECS: tuple[CommandSpec, ...] = (
    CommandSpec("help", "/help", "列出可用命令与预留接口"),
    CommandSpec("model", "/model [provider/id]", "查看模型目录或切换模型", True),
    CommandSpec("models", "/models", "查看模型目录、当前选中项与可用性"),
    CommandSpec(
        "mcp",
        "/mcp [show|tools|schema|history|enable|disable|reconnect|refresh|reload]",
        "查看 MCP 状态、工具 Schema 与调用历史，管理连接",
        True,
    ),
    CommandSpec("status", "/status", "查看会话状态、上下文占用、用量与费用"),
    CommandSpec("context", "/context", "查看上下文占用、规则文件与自动压缩阈值"),
    CommandSpec("monitor", "/monitor [specs|tasks]", "查看启动检查点、性能指标与后台任务"),
    CommandSpec(
        "statusline",
        "/statusline [字段,...|reset]",
        "查看或修改底部状态栏显示的字段",
        True,
    ),
    CommandSpec("init", "/init", "扫描仓库并生成 AGENTS.md 草稿"),
    CommandSpec("compact", "/compact [要求]", "压缩当前上下文，可给摘要侧重点", True),
    CommandSpec("resume", "/resume [序号|会话文件]", "续接一份会话，并显示它的记录", True),
    CommandSpec("clear", "/clear", "开始一个新会话（旧会话已落盘）"),
    CommandSpec("quit", "/quit", "退出 REPL"),
    CommandSpec("branch", "/branch [序号]", "从当前会话的某条消息开新会话", True),
    CommandSpec("export", "/export [路径]", "导出当前对话为 Markdown", True),
    CommandSpec("effort", "/effort [auto|级别]", "选择或直接设置思考强度", True),
    CommandSpec("undo", "/undo", "恢复最近一次用户回合之前的文件状态"),
    CommandSpec("redo", "/redo", "重新应用被撤销的那一回合的改动"),
    CommandSpec(
        "diff",
        "/diff [--git]",
        "查看本次会话产生的文件改动（--git 看原始 git diff）",
        True,
    ),
    CommandSpec("commit", "/commit [提交消息]", "查看改动、确认后提交当前仓库", True),
    CommandSpec(
        "worktree",
        "/worktree [list|add <路径> <分支>|remove <路径>]",
        "查看、添加、删除 Git 工作树",
        True,
    ),
    CommandSpec("git", "/git <branch|log> [参数]", "查看分支与最近提交", True),
    CommandSpec("hooks", "/hooks", "查看 hook 配置与已装载扩展"),
    CommandSpec(
        "rewind",
        "/rewind [序号] [--conversation|--files|--all]",
        "回退会话（可选连同文件）到某一轮提问之前",
        True,
    ),
    CommandSpec(
        "memory",
        "/memory [子命令]",
        "管理项目记忆",
        True,
        "reserved",
        "项目记忆功能尚未实现，当前只保留管理入口",
    ),
    CommandSpec(
        "btw",
        "/btw <问题>",
        "临时询问，不写入会话历史",
        True,
        "reserved",
        "side question 需要一次不进入主会话转录的独立模型请求，涉及 agent 执行层",
    ),
    CommandSpec(
        "plan",
        "/plan [目标|show|approve|off]",
        "进入规划模式（只读探索并产出计划）；show 看计划，approve 批准，off 退出",
        True,
    ),
    CommandSpec(
        "review",
        "/review [范围]",
        "发起代码审查",
        True,
        "reserved",
        "代码审查需要一份专用代理定义；可用 /agents 查看现有子代理",
    ),
    CommandSpec(
        "agents",
        "/agents [list|reload|create <名字>|<任务号>|switch <会话文件>]",
        "查看、创建、重载子代理定义与任务结果，或切换到子会话",
        True,
    ),
    CommandSpec(
        "tasks",
        "/tasks [list|show <任务号>|cancel <任务号>|send <任务号> <消息>|clear]",
        "查看与管理子代理任务：取消、追加消息、清理已结束记录",
        True,
    ),
    CommandSpec(
        "background",
        "/background <任务描述>",
        "把当前会话分离成后台 Agent，继续完成一项独立任务",
        True,
    ),
    CommandSpec("skills", "/skills [关键词]", "列出已发现的技能、来源与调用方式", True),
    CommandSpec("skill", "/skill <name>", "显式加载一个技能的正文到上下文", True),
    CommandSpec(
        "plugin",
        "/plugin [子命令]",
        "管理插件",
        True,
        "reserved",
        "插件安装与启停尚未实现；当前版本通过 --extension 装载 Python 扩展",
    ),
    CommandSpec(
        "permission",
        "/permission [子命令]",
        "查看或管理权限模式、规则与本会话批准；/permissions 是别名",
        True,
    ),
    CommandSpec(
        "permission-mode",
        "/permission-mode [default|auto|full] [--project|--global]",
        "切换权限模式：请求批准、自动审核或完全访问",
        True,
    ),
    CommandSpec(
        "permission-rules",
        "/permission-rules [allow|ask|deny <规则>|remove <规则>]",
        "进入权限规则面板，调节 allow / ask / deny 三类规则",
        True,
    ),
    CommandSpec("sandbox", "/sandbox", "查看沙箱模式、后端、网络策略与最近的拒绝记录"),
)

_SPEC_BY_NAME: dict[str, CommandSpec] = {spec.name: spec for spec in SPECS}


def reserved_spec(name: str) -> CommandSpec | None:
    """预留接口的元信息；可用命令与扩展命令返回 ``None``。"""
    spec = _SPEC_BY_NAME.get(name)
    return spec if spec is not None and spec.status == "reserved" else None


#: 别名 → 规范名。只保留敲一两次键就能打到的那几个。
ALIASES: dict[str, str] = {
    "?": "help",
    "h": "help",
    "q": "quit",
    "exit": "quit",
    "new": "clear",
    "ctx": "context",
    "permissions": "permission",
}

#: 内建命令名与别名。技能名不能占用这些名字：``/help`` 这类入口被遮住就没法自救。
BUILTIN_COMMAND_NAMES: frozenset[str] = frozenset(_SPEC_BY_NAME) | frozenset(ALIASES)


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

    :param extra: 扩展注册的命令。键是命令名，不含前导 ``/``。内建命令优先：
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
