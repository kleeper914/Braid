"""完成证据：这一轮 run 改了什么、有没有跑过验证。

存在的理由是一条产品规则：**"测试通过"必须是跑出来的，不是写出来的**。模型很容易在
没有执行任何命令的情况下写出"全部测试通过"，而用户从事件流里分不出这句话是观察还是
声明。会话层因此记录两件事，并在 run 收尾时检查它们是否配套：

- **改动**：``write`` / ``edit`` 成功返回，说明文件真的动了；
- **验证**：``bash`` 执行了一条看起来是"跑检查"的命令（测试、构建、类型检查、lint）。

两者都在工具事件里，不需要模型自报。``ToolExecutionStartEvent`` 带参数（路径、命令），
``ToolExecutionEndEvent`` 带成败，按 ``tool_call_id`` 配对即可——一条失败的命令不算
改动，也不该被当成"没验证"。

## 什么算验证命令

判定只做**保守匹配**：宁可漏判（多问模型一次），也不要把 ``grep pytest README.md``
当成跑过测试。规则是"可执行文件在命令位置上、且属于已知的验证工具"：

- ``pytest`` / ``mypy`` / ``ruff`` / ``tsc`` 这类工具直接出现在命令位置；
- ``python -m pytest``：解释器加 ``-m`` 加已知模块；
- ``npm test`` / ``make verify`` / ``go test`` / ``cargo clippy`` 这类"管理器 + 子命令"；
- 上面任意一种被包在 ``uv run``、``poetry run``、``sudo``、``env``、``bash -c`` 里。

命令行按 ``&&``、``||``、``;``、``|`` 与换行切成段，任一段命中即算验证。这条规则的
代价是：自定义脚本（``./scripts/check.sh``）不会被识别，模型会收到一次提醒，然后在
提醒里说明它跑的是什么。

``verify`` 工具是另一条路：它在配置里声明了"哪些命令算验证"，只要被调用过就算跑过
检查，与那条命令自己的退出码无关——报告失败同样是一次验证，模型已经拿到了结论。
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field

from braid_ai.types import JsonValue

#: 直接以验证工具身份出现的可执行文件名。
_VERIFICATION_TOOLS: frozenset[str] = frozenset(
    {
        "pytest",
        "py.test",
        "tox",
        "nox",
        "mypy",
        "pyright",
        "ruff",
        "tsc",
        "eslint",
        "biome",
        "jest",
        "vitest",
        "phpunit",
        "rspec",
        "bats",
        "ctest",
        "gotestsum",
        "swift",
        "mix",
        "phpstan",
        "golangci-lint",
        "staticcheck",
        "hadolint",
        "shellcheck",
    }
)

#: ``python -m <模块>`` 里算验证的模块名。
_VERIFICATION_MODULES: frozenset[str] = frozenset(
    {"pytest", "unittest", "mypy", "ruff", "pyright", "tox", "nox", "compileall"}
)

#: "管理器 + 子命令"里的子命令。``run`` 后面还要再看一层。
_MANAGER_COMMANDS: dict[str, frozenset[str]] = {
    "npm": frozenset({"test", "t"}),
    "pnpm": frozenset({"test", "t"}),
    "yarn": frozenset({"test", "t"}),
    "bun": frozenset({"test", "t"}),
    "make": frozenset({"test", "check", "verify", "lint"}),
    "just": frozenset({"test", "check", "verify", "lint", "ci"}),
    "go": frozenset({"test", "vet"}),
    "cargo": frozenset({"test", "check", "clippy"}),
    "dotnet": frozenset({"test", "build"}),
    "mvn": frozenset({"test", "verify"}),
    "gradle": frozenset({"test", "check"}),
    "gradlew": frozenset({"test", "check"}),
    "rake": frozenset({"test", "spec"}),
    "swift": frozenset({"test"}),
    "zig": frozenset({"build"}),
}

#: ``npm run <脚本>`` / ``pnpm run <脚本>`` 里算验证的脚本名。
_RUN_SCRIPTS: frozenset[str] = frozenset(
    {"test", "tests", "lint", "build", "check", "typecheck", "verify", "ci"}
)

#: 包一层再执行别的命令的前缀。判断时先剥掉，再看剩下的第一个程序。
_WRAPPERS: frozenset[str] = frozenset(
    {
        "uv",
        "poetry",
        "pipenv",
        "hatch",
        "pdm",
        "bundle",
        "npx",
        "pnpx",
        "sudo",
        "env",
        "time",
        "exec",
        "command",
        "nohup",
        "nice",
        "stdbuf",
    }
)

#: 解释器名。``python -m pytest`` 走模块规则。
_PYTHONS: frozenset[str] = frozenset({"python", "python3", "py"})

#: shell 名。``bash -c "..."`` 递归看括号里的那条命令。
_SHELLS: frozenset[str] = frozenset({"bash", "sh", "zsh", "dash"})

_SEGMENT_SPLIT = re.compile(r"&&|\|\||[;|\n]")


def is_verification_command(command: str) -> bool:
    """这条 shell 命令是不是在跑检查。

    :param command: ``bash`` 工具收到的原始命令。空串、纯注释、纯赋值都返回 ``False``。
    """
    return any(_segment_verifies(segment) for segment in _SEGMENT_SPLIT.split(command))


def _segment_verifies(segment: str) -> bool:
    tokens = _tokenize(segment)
    return _tokens_verify(tokens)


def _tokenize(text: str) -> list[str]:
    """按 shell 规则切词。引号不配对时退回空白切分——诊断一条命令不该抛异常。"""
    stripped = text.strip()
    if not stripped or stripped.startswith("#"):
        return []
    try:
        return shlex.split(stripped, comments=True)
    except ValueError:
        return stripped.split()


def _tokens_verify(tokens: list[str]) -> bool:
    significant = _strip_prefix(tokens)
    if not significant:
        return False
    program = _basename(significant[0])
    rest = significant[1:]

    if program in _SHELLS:
        # ``bash -c "uv run pytest"``：只递归那一个字符串参数，不做完整的 shell 解析。
        return any(" " in argument and _segment_verifies(argument) for argument in rest)
    if program in _WRAPPERS:
        # ``uv run --env-file .env pytest``：在剩余参数里找第一个**已知程序**，
        # 而不是猜哪个参数是选项值。
        index = _first_known_program(rest)
        return index is not None and _tokens_verify(rest[index:])
    if program in _VERIFICATION_TOOLS:
        return True
    if program in _PYTHONS:
        return _python_invokes_verification(rest)
    if program in _MANAGER_COMMANDS:
        return _manager_invokes_verification(program, rest)
    return False


def _strip_prefix(tokens: list[str]) -> list[str]:
    """去掉 ``KEY=VALUE`` 环境赋值与 ``timeout 30`` 这类前置修饰。"""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if "=" in token and not token.startswith("-") and "/" not in token.split("=", 1)[0]:
            index += 1
            continue
        if token == "timeout" and index + 1 < len(tokens):
            index += 2
            continue
        break
    return tokens[index:]


def _first_known_program(tokens: list[str]) -> int | None:
    """剩余参数里第一个"看起来是程序"的位置。用于穿透 ``uv run`` 这类包装。"""
    for index, token in enumerate(tokens):
        if token.startswith("-"):
            continue
        name = _basename(token)
        if (
            name in _VERIFICATION_TOOLS
            or name in _PYTHONS
            or name in _MANAGER_COMMANDS
            or name in _WRAPPERS
            or name in _SHELLS
        ):
            return index
    return None


def _python_invokes_verification(rest: list[str]) -> bool:
    for index, token in enumerate(rest):
        if token == "-m" and index + 1 < len(rest):
            return _basename(rest[index + 1]) in _VERIFICATION_MODULES
    # ``python -m`` 之外的写法（``python manage.py test``）不在保守匹配范围内。
    return False


def _manager_invokes_verification(program: str, rest: list[str]) -> bool:
    subcommands = _MANAGER_COMMANDS[program]
    arguments = [token for token in rest if not token.startswith("-")]
    if not arguments:
        return False
    first = arguments[0]
    if first in subcommands:
        return True
    if first == "run" and len(arguments) > 1:
        return arguments[1] in _RUN_SCRIPTS
    return False


def _basename(token: str) -> str:
    """``/usr/bin/pytest`` → ``pytest``；``pytest.exe`` → ``pytest``。"""
    name = token.replace("\\", "/").rsplit("/", 1)[-1]
    return name[:-4] if name.endswith(".exe") else name


# ------------------------------------------------------------------ 本轮证据


@dataclass(slots=True)
class RunEvidence:
    """一次逻辑 run 的改动与验证记录。

    "逻辑 run"指 ``AgentSession.prompt()`` 到 ``agent_settled`` 之间的全过程，包含
    自动重试、续跑与压缩恢复：那些都是同一件事的组成部分，不该各自重新记一遍。

    ``pending`` 按 ``tool_call_id`` 暂存调用参数。``tool_execution_end`` 只带结果与
    成败，不看参数就没法知道这次 ``write`` 写的是哪个文件。
    """

    modified_paths: list[str] = field(default_factory=list[str])
    verification_commands: list[str] = field(default_factory=list[str])
    reminder_sent: bool = False
    pending: dict[str, tuple[str, dict[str, JsonValue]]] = field(
        default_factory=dict[str, tuple[str, dict[str, JsonValue]]]
    )

    def reset(self) -> None:
        self.modified_paths.clear()
        self.verification_commands.clear()
        self.pending.clear()
        self.reminder_sent = False

    def note_start(self, tool_call_id: str, tool_name: str, args: dict[str, JsonValue]) -> None:
        self.pending[tool_call_id] = (tool_name, args)

    def note_end(self, tool_call_id: str, tool_name: str, *, is_error: bool) -> None:
        """一次调用结束。失败的不算改动、也不算验证——它什么都没做成。"""
        recorded = self.pending.pop(tool_call_id, None)
        args = recorded[1] if recorded is not None and recorded[0] == tool_name else {}
        if tool_name == "verify":
            # 验证工具本身就是一次检查：它报告失败也说明"检查跑过了、结论是红的"。
            # 与 bash 的规则不同——一条失败的 bash 命令可能只是普通命令出错，
            # 而 verify 的输出永远是检查结果。
            self.verification_commands.append("verify")
            return
        if is_error:
            return
        if tool_name in ("write", "edit"):
            path = args.get("path")
            if isinstance(path, str) and path and path not in self.modified_paths:
                self.modified_paths.append(path)
            return
        if tool_name == "bash":
            command = args.get("command")
            if isinstance(command, str) and is_verification_command(command):
                self.verification_commands.append(command.strip())

    @property
    def needs_verification(self) -> bool:
        """改了文件却没有跑过任何验证。"""
        return bool(self.modified_paths) and not self.verification_commands


__all__ = ["RunEvidence", "is_verification_command"]
