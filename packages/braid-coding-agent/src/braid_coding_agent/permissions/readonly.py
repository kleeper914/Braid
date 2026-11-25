"""只读命令的结构判定：``plan`` 模式能不能执行这条命令。

## 为什么按 argv 判而不是查关键词

"命令里没有 rm 就是安全的"这类判断会被两条路绕开：``git commit`` 里没有危险词，
``python -c "open('f','w')"`` 里也没有。反过来，``grep -r "rm -rf" docs`` 里有关键词，
却完全无害。判定必须落在**每个命令段的程序名与参数**上：程序在只读白名单里，
参数不触发写入或执行，才算确认安全。

## 默认拒绝

白名单之外的程序、白名单之内但带未知危险参数的命令、包含重定向或动态求值的命令，
一律返回拒绝理由。这里的目标是"能确认才放行"，不是"看起来不像危险操作就放行"：
漏掉一种写法的代价是规划模式被绕开，多拒绝一条命令的代价只是模型换用 ``read``。

## 边界

这套判定守着工具层，沙箱守着进程层。它能挡住 ``rm``、``git commit``、
``sed -i``、``find -delete``、重定向与命令替换；它挡不住刻意混淆（变量拼接、
编码后的命令、脚本文件内部的行为），这类行为需要沙箱给出最终边界。
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from types import MappingProxyType

from braid_coding_agent.permissions.model import (
    BUILTIN_PATH_RULES,
    PermissionRequest,
)

__all__ = [
    "READ_ONLY_PROGRAMS",
    "ReadOnlyProgram",
    "read_only_command_problem",
]

#: 重定向与后台运算符。出现在段内说明这条命令会写文件或另起进程。
_REDIRECT = re.compile(r"[<>]")

#: 凭证文件的后缀模式。取自内置路径规则里以 ``**/`` 开头的 deny 条目：路径规则管
#: ``read`` / ``write`` 的 ``path`` 参数，命令里的路径参数由这里补上。
_SECRET_PATTERNS: tuple[str, ...] = tuple(
    pattern[3:]
    for pattern, action in BUILTIN_PATH_RULES.items()
    if action == "deny" and pattern.startswith("**/")
)


@dataclass(slots=True, frozen=True)
class ReadOnlyProgram:
    """一个允许的只读程序：可选子命令白名单与必须拒绝的参数。

    ``subcommands`` 为空表示这个程序没有子命令的概念；非空时第一个非选项参数必须
    落在表里（``git`` 用它区分 ``status`` 与 ``commit``）。
    """

    subcommands: frozenset[str] = frozenset()
    denied_flags: frozenset[str] = frozenset()


#: 只读白名单。新增条目要能回答"它的哪个参数会写文件或执行程序"，答不上来就不加。
READ_ONLY_PROGRAMS: Mapping[str, ReadOnlyProgram] = MappingProxyType(
    {
        "ls": ReadOnlyProgram(),
        "pwd": ReadOnlyProgram(),
        "cat": ReadOnlyProgram(),
        "head": ReadOnlyProgram(),
        "tail": ReadOnlyProgram(denied_flags=frozenset({"-f", "-F", "--follow", "--retry"})),
        "wc": ReadOnlyProgram(),
        "stat": ReadOnlyProgram(),
        "file": ReadOnlyProgram(denied_flags=frozenset({"-C", "-c", "--compile"})),
        "du": ReadOnlyProgram(),
        "df": ReadOnlyProgram(),
        "tree": ReadOnlyProgram(denied_flags=frozenset({"-o", "--output"})),
        "basename": ReadOnlyProgram(),
        "dirname": ReadOnlyProgram(),
        "realpath": ReadOnlyProgram(),
        "echo": ReadOnlyProgram(),
        "uname": ReadOnlyProgram(),
        "whoami": ReadOnlyProgram(),
        "grep": ReadOnlyProgram(),
        "diff": ReadOnlyProgram(),
        "sort": ReadOnlyProgram(denied_flags=frozenset({"-o", "--output"})),
        "jq": ReadOnlyProgram(),
        "rg": ReadOnlyProgram(denied_flags=frozenset({"--pre", "--pre-glob"})),
        "find": ReadOnlyProgram(
            denied_flags=frozenset(
                {
                    "-delete",
                    "-exec",
                    "-execdir",
                    "-ok",
                    "-okdir",
                    "-fprint",
                    "-fprint0",
                    "-fprintf",
                    "-fls",
                }
            )
        ),
        "git": ReadOnlyProgram(
            subcommands=frozenset(
                {
                    "status",
                    "diff",
                    "log",
                    "show",
                    "rev-parse",
                    "ls-files",
                    "ls-tree",
                    "cat-file",
                    "blame",
                    "describe",
                    "shortlog",
                    "merge-base",
                    "name-rev",
                    "whatchanged",
                }
            ),
            # ``git diff`` 会调用外部 diff 驱动与 textconv 过滤器，两者都能执行命令。
            denied_flags=frozenset({"--output", "-o", "--ext-diff", "--textconv"}),
        ),
    }
)

#: ``git`` 的子命令之前允许出现的全局选项。``-c`` 能改配置（含 pager），不在其中。
_GIT_GLOBAL_FLAGS = frozenset({"--no-pager", "--version", "-P"})


def read_only_command_problem(request: PermissionRequest) -> str | None:
    """确认一条命令只读；无法确认时返回拒绝理由。

    :return: ``None`` 表示每个命令段都落在只读白名单内且参数安全。
    """
    if request.command is None:
        return "这次调用没有命令文本"
    if request.dynamic:
        return "命令包含动态求值（命令替换、heredoc 或脚本包装器），无法确认副作用"
    if not request.segments:
        return "无法把命令拆成可判定的段"
    for segment in request.segments:
        problem = _segment_problem(segment)
        if problem is not None:
            return problem
    return None


def _segment_problem(segment: str) -> str | None:
    try:
        raw = shlex.split(segment, posix=True)
    except ValueError:
        return f"无法解析命令段：{segment}"
    tokens = _drop_safe_redirects(raw)
    if not tokens:
        return f"命令段为空：{segment}"
    if any(_REDIRECT.search(token) for token in tokens):
        return f"命令包含重定向，会写文件：{segment}"
    program = posixpath.basename(tokens[0])
    rule = READ_ONLY_PROGRAMS.get(program)
    if rule is None:
        return f"{program} 不在只读命令白名单里"
    rest = tokens[1:]
    if rule.subcommands:
        head, tail = _split_subcommand(rest)
        if head is None:
            # 只有全局选项（``git --version`` / ``git --no-pager``）：不碰仓库。
            return None
        if head not in rule.subcommands:
            return f"git 的 {head} 子命令不在只读白名单里"
        rest = tail
    for token in rest:
        if token.startswith("-"):
            if any(token == flag or token.startswith(flag + "=") for flag in rule.denied_flags):
                return f"{program} 的 {token} 会写文件或执行外部程序"
            continue
        if _looks_like_secret(token):
            return f"命令要读取凭证文件 {token}"
    return None


def _drop_safe_redirects(tokens: list[str]) -> list[str]:
    """去掉不碰工作区的重定向：文件描述符复制与 ``/dev/null``。

    分段的切分器把 ``2>&1`` 拆成 ``2`` ``>&`` ``1``，把 ``2>/dev/null`` 拆成
    ``2`` ``>`` ``/dev/null``。这两类只改变输出去处，是模型最常写的形式；
    ``> out.txt``、``&> out.txt`` 仍然留在列表里，由上面的重定向检查拒绝。
    """
    kept: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        digit = token.isdigit()
        if digit and index + 2 < len(tokens):
            operator, target = tokens[index + 1], tokens[index + 2]
            if operator == ">&" and (target.isdigit() or target == "-"):
                index += 3
                continue
            if operator in (">", ">>") and target == "/dev/null":
                index += 3
                continue
        if not digit and index + 1 < len(tokens):
            operator, target = token, tokens[index + 1]
            if operator == ">&" and (target.isdigit() or target == "-"):
                index += 2
                continue
        kept.append(token)
        index += 1
    return kept


def _split_subcommand(tokens: list[str]) -> tuple[str | None, list[str]]:
    """跳过 ``git`` 的全局选项，返回 ``(子命令, 其余参数)``。"""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "-C":
            index += 2
            continue
        if token in _GIT_GLOBAL_FLAGS:
            index += 1
            continue
        return token, tokens[index + 1 :]
    return None, []


def _looks_like_secret(token: str) -> bool:
    """参数看起来是不是凭证文件。比较文件名，路径前缀不参与。"""
    name = posixpath.basename(token)
    return any(fnmatchcase(name, pattern) for pattern in _SECRET_PATTERNS)
