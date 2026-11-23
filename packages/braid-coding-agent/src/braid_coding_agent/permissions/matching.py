"""纯匹配函数：工具名、路径、主机与 shell 命令段。

## 为什么命令要分段

``fnmatchcase("git status && rm -rf ~", "git status*")`` 的结果是真：``*`` 跨过了
``&&`` 与后面的命令。把整条命令当一个字符串匹配，等于让一条 allow 规则放行它后面
追加的任何东西。这里按 shell 运算符切段，每一段单独判定；任一段 deny 则整条 deny，
任一段 ask 或动态求值则整条 ask，全部 allow 才 allow。

## 这套分析能做什么、不能做什么

它能挡住常见的复合命令、绝对路径程序名与包装器（``timeout``、``env``、``nice``）。
它挡不住刻意构造的混淆：变量拼接、编码后的命令、脚本文件内部的行为。权限规则是
提示层的边界，真正的执行边界是沙箱。这句话要写进用户文档。
"""

from __future__ import annotations

import os
import posixpath
import re
import shlex
from dataclasses import dataclass
from fnmatch import fnmatchcase

from braid_coding_agent.sandbox.policy import host_matches
from braid_coding_agent.tools.path_utils import relative_posix, to_posix

#: 环境变量赋值的前缀，例如 ``FOO=bar cmd``。
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
#: 会把后面的参数当成命令执行的包装器。
_WRAPPERS = frozenset({"env", "timeout", "nice", "nohup", "command", "builtin", "time"})
#: 自带命令求值能力的程序，命中即按动态命令处理。
_DYNAMIC_PROGRAMS = frozenset(
    {"eval", "exec", "source", ".", "xargs", "watch", "setsid", "ionice", "flock"}
)
#: 带 ``-c`` 参数执行脚本的 shell。
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})
#: 命令文本里出现这些片段就说明存在动态求值。
_DYNAMIC_MARKERS = ("$(", "`", "${", "$'", "<(", ">(", "<<")
#: ``find`` 的这些动作会执行命令或删除文件，不能只看程序名。
_FIND_ACTIONS = frozenset({"-exec", "-execdir", "-delete", "-ok", "-okdir"})
#: 分段的运算符。``<``、``>`` 属于重定向，留在段内。
_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "(", ")", ";;", "|&"})


@dataclass(slots=True, frozen=True)
class ShellCommand:
    """一条命令的分段结果。``error`` 非空表示无法安全分段。"""

    segments: tuple[str, ...]
    dynamic: bool
    error: str | None = None


def match_tool(name: str, pattern: str) -> bool:
    """工具名按 ``fnmatch`` 匹配，大小写敏感。"""
    return fnmatchcase(name, pattern)


def match_domain(pattern: str, host: str) -> bool:
    """主机规则：``*.example.com`` 匹配子域，``example.com`` 只匹配本身。"""
    return host_matches(pattern, host)


def match_path(pattern: str, path: str, root: str) -> bool:
    """路径规则同时匹配相对写法与绝对写法；``**/`` 前缀允许零层目录。"""
    expanded = to_posix(os.path.expanduser(pattern))
    variants = [expanded]
    if expanded.startswith("**/"):
        variants.append(expanded[3:])
    candidates = (relative_posix(path, root), path)
    return any(fnmatchcase(candidate, variant) for variant in variants for candidate in candidates)


def real_path_variants(path: str) -> tuple[str, ...]:
    """词法路径与真实路径。符号链接指向别处时，两份都要参与规则匹配。"""
    real = to_posix(os.path.realpath(path))
    if real == path:
        return (path,)
    return (path, real)


def is_external(path: str, root: str) -> bool:
    """路径是否在 ``root`` 之外。调用方负责传入已经归一化的路径。"""
    return path != root and not path.startswith(root + "/")


def split_shell_command(command: str) -> ShellCommand:
    """按 shell 运算符切分命令。无法分段时返回空段与 ``dynamic=True``。

    换行在分词前替换成分号：引号内的换行也会被切开。这会多产生几段，判定更保守，
    不会少检查一段。
    """
    normalized = command.replace("\r\n", "\n").replace("\n", " ; ")
    lexer = shlex.shlex(normalized, posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError as exc:
        return ShellCommand(segments=(), dynamic=True, error=str(exc))

    segments: list[str] = []
    current: list[str] = []
    for token in tokens:
        if token in _SEPARATORS or (token and set(token) <= set(";&|()")):
            _flush(current, segments)
            current = []
            continue
        current.append(token)
    _flush(current, segments)

    dynamic = _has_dynamic_marker(command) or any(_segment_is_dynamic(seg) for seg in segments)
    return ShellCommand(segments=tuple(segments), dynamic=dynamic)


def effective_segment(segment: str) -> str:
    """去掉前置环境变量赋值与包装器后的命令段。无法分词时原样返回。"""
    tokens = _tokens(segment)
    if not tokens:
        return segment.strip()
    start = _skip_prefix(tokens)
    if start >= len(tokens):
        return ""
    return " ".join(tokens[start:])


def segment_variants(segment: str) -> tuple[str, ...]:
    """用于 deny 匹配的变体：有效段 + 绝对路径程序的 basename 版本。"""
    effective = effective_segment(segment)
    if not effective:
        return ()
    tokens = effective.split()
    program = tokens[0]
    variants = [effective]
    if "/" in program:
        basename = posixpath.basename(program)
        if basename and basename != program:
            variants.append(" ".join((basename, *tokens[1:])))
    return tuple(variants)


def allow_variants(segment: str) -> tuple[str, ...]:
    """用于 allow 匹配的变体：只取有效段，绝对路径不做 basename 回退。"""
    effective = effective_segment(segment)
    return () if not effective else (effective,)


def command_fingerprint(command: str, segments: tuple[str, ...], dynamic: bool) -> str:
    """会话批准的分组键。

    单段命令取前两个词，与既有行为一致。复合命令或动态命令取完整命令：否则批准
    一次 ``git status`` 会连带放行 ``git status && echo hi``。
    """
    if dynamic or len(segments) > 1:
        return f"bash:{' '.join(command.split())}"
    tokens = command.split()
    return f"bash:{' '.join(tokens[:2])}"


def _flush(current: list[str], segments: list[str]) -> None:
    if not current:
        return
    segment = " ".join(current).strip()
    if segment:
        segments.append(segment)


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return []


def _skip_prefix(tokens: list[str]) -> int:
    """跳过赋值与包装器，返回第一个真正的程序 token 的下标。"""
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _ASSIGNMENT.match(token):
            index += 1
            continue
        if token not in _WRAPPERS:
            break
        index += 1
        if token == "env":
            while index < len(tokens) and (
                tokens[index].startswith("-") or _ASSIGNMENT.match(tokens[index])
            ):
                index += 1
        elif token in ("timeout", "nice", "time"):
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
            if token == "timeout" and index < len(tokens):
                index += 1
    return index


def _has_dynamic_marker(command: str) -> bool:
    return any(marker in command for marker in _DYNAMIC_MARKERS)


def _segment_is_dynamic(segment: str) -> bool:
    tokens = _tokens(segment)
    if not tokens:
        return False
    start = _skip_prefix(tokens)
    if start >= len(tokens):
        return False
    program = posixpath.basename(tokens[start])
    if program in _DYNAMIC_PROGRAMS:
        return True
    if program in _SHELLS and any(token == "-c" for token in tokens[start + 1 :]):
        return True
    if program == "env" and any(token == "-S" for token in tokens[start + 1 :]):
        return True
    return bool(program == "find" and any(token in _FIND_ACTIONS for token in tokens[start + 1 :]))


__all__ = [
    "ShellCommand",
    "allow_variants",
    "command_fingerprint",
    "effective_segment",
    "is_external",
    "match_domain",
    "match_path",
    "match_tool",
    "real_path_variants",
    "segment_variants",
    "split_shell_command",
]
