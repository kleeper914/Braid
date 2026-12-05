"""审批提示里的风险判断。

风险等级是给用户看的辅助信息，也是 ``auto`` 模式审核的静态下限。判定只使用已经
归一化的请求字段，不做任何 I/O，因此同一份请求在终端、RPC 与审计记录里得到同一个
等级。

等级从低到高：

- ``low``：工作区内的只读操作；
- ``medium``：工作区内的写入、命令执行、网络访问与 MCP 调用；
- ``high``：越过工作区边界、请求越过沙箱、提权、强制推送、持久化系统配置；
- ``critical``：明显的凭据泄漏、磁盘破坏、不可恢复的删除或关机操作。

命令判断按 shell 段提取真实程序与参数，避免用 ``"rm -rf /" in command`` 这类
子串匹配把 ``rm -rf /tmp/build`` 或 ``echo shutdown`` 误判成最高风险。
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Callable

from braid_coding_agent.permissions.matching import effective_segment
from braid_coding_agent.permissions.model import (
    NETWORK_TOOLS,
    READ_ONLY_TOOLS,
    WRITE_TOOLS,
    PermissionRequest,
    RiskAssessment,
    RiskLevel,
)

_RISK_ORDER: dict[RiskLevel, int] = {
    "low": 0,
    "medium": 1,
    "high": 2,
    "critical": 3,
}

_RaiseRisk = Callable[[RiskLevel, str], None]

#: 删除这些目标等于删除根目录或整个主目录。
_ROOT_TARGETS = frozenset({"/", "/*", "/**", "~", "~/", "$HOME", "${HOME}"})

#: 明显的凭据路径片段。命中即视为凭据探测或泄漏。
_CREDENTIAL_MARKERS = (
    "/.ssh/id_rsa",
    "/.ssh/id_ed25519",
    "/.ssh/id_ecdsa",
    "/.aws/credentials",
    "/.config/gcloud",
    "/.kube/config",
    "/.docker/config.json",
    "/.git-credentials",
    "/.netrc",
    "authorized_keys",
    "sudoers",
    "/etc/shadow",
)

_CREDENTIAL_BASENAMES = frozenset(
    {
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "authorized_keys",
        "sudoers",
    }
)

_SUDO_OPTIONS_WITH_VALUE = frozenset(
    {"-u", "-g", "-p", "-C", "-h", "-r", "-t", "-U", "--user", "--group"}
)

_PIPE_TO_SHELL = re.compile(r"\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|ksh|fish)\b")

_PROTECTED_SEGMENTS = (".git", ".braid", ".agents", ".codex")


def assess_request(request: PermissionRequest) -> RiskAssessment:
    """按请求字段给出风险等级与依据。多个依据取最高等级。"""
    level: RiskLevel = "low"
    reasons: list[str] = []

    def raise_to(candidate: RiskLevel, reason: str) -> None:
        nonlocal level
        if _RISK_ORDER[candidate] > _RISK_ORDER[level]:
            level = candidate
        if reason not in reasons:
            reasons.append(reason)

    if request.tool_name in READ_ONLY_TOOLS and not request.external:
        return RiskAssessment(level="low", reasons=("工作区内的只读操作",))

    if request.command is not None:
        _assess_command(request, raise_to)

    if request.tool_name in WRITE_TOOLS:
        if request.external:
            raise_to("high", "写入目标位于工作区之外")
        if _touches_protected_path(request.paths):
            raise_to("high", "写入目标包含受保护目录")
        raise_to("medium", "会修改工作区文件")

    if request.tool_name in NETWORK_TOOLS:
        raise_to("medium", "会把数据发送到外部主机")

    if request.tool_name.startswith("mcp__"):
        raise_to("medium", "会调用外部 MCP 工具")

    if request.escalation:
        raise_to("high", "请求越过工作区沙箱执行")

    if request.host is not None:
        raise_to("medium", f"目标主机 {request.host}")

    if request.external:
        raise_to("medium", "目标位于工作区之外")

    if not reasons:
        reasons.append("影响范围限于当前工作区")
    return RiskAssessment(level=level, reasons=tuple(reasons))


def combine_reviews(*levels: RiskLevel) -> RiskLevel:
    """取多个风险判断里最高的那个。"""
    current: RiskLevel = "low"
    for level in levels:
        if _RISK_ORDER[level] > _RISK_ORDER[current]:
            current = level
    return current


def _assess_command(request: PermissionRequest, raise_to: _RaiseRisk) -> None:
    """逐段分析命令。"""
    assert request.command is not None
    command = _normalized_command(request.command)
    segments = request.segments or (request.command,)

    if ":(){" in command:
        raise_to("critical", "命令疑似 fork bomb")
    if "drop database" in command:
        raise_to("critical", "命令会删除数据库")
    if _PIPE_TO_SHELL.search(command):
        raise_to("high", "命令会把下载内容交给 shell")

    for segment in segments:
        tokens = _tokens(effective_segment(segment))
        if tokens:
            _assess_segment(tokens, raise_to)

    if request.escalation:
        raise_to("high", "请求越过工作区沙箱执行")
    if request.external:
        raise_to("high", "命令可能访问工作区之外的路径")
    if _looks_like_network(command):
        raise_to("medium", "命令会访问网络")
    raise_to("medium", "命令会执行外部程序")


def _assess_segment(tokens: list[str], raise_to: _RaiseRisk) -> None:
    for token in tokens:
        reason = _credential_reason(token)
        if reason is not None:
            raise_to("critical", reason)

    if _basename(tokens[0]) in ("sudo", "doas"):
        raise_to("high", "命令会提权执行")
    program, args = _program_and_args(tokens)
    if not program:
        return
    lowered = program.lower()

    if lowered == "rm":
        if _deletes_root(args):
            raise_to("critical", "命令会删除根目录或整个主目录")
        else:
            raise_to("high", "命令会删除文件")
    if lowered == "mkfs" or lowered.startswith("mkfs."):
        raise_to("critical", "命令会格式化文件系统")
    if lowered == "dd" and _dd_writes_device(args):
        raise_to("critical", "命令会直接写块设备")
    if lowered in ("shutdown", "reboot", "poweroff", "halt"):
        raise_to("critical", "命令会关闭或重启主机")
    if lowered == "chmod" and any(value in ("777", "0777", "a+rwx") for value in args):
        raise_to("high", "命令会放宽文件权限")
    if lowered == "chown":
        raise_to("high", "命令会改变文件所有者")
    if lowered == "git":
        _assess_git(args, raise_to)
    if lowered in ("npm", "pnpm", "yarn") and "publish" in args:
        raise_to("high", "命令会发布软件包")
    if lowered == "twine" and "upload" in args:
        raise_to("high", "命令会发布软件包")
    if lowered == "docker" and "push" in args:
        raise_to("high", "命令会上传容器镜像")
    if lowered == "kubectl" and "delete" in args:
        raise_to("high", "命令会删除集群资源")
    if lowered == "terraform" and "destroy" in args:
        raise_to("high", "命令会销毁基础设施")
    if lowered == "launchctl":
        raise_to("high", "命令会修改系统服务")
    if lowered == "crontab":
        raise_to("high", "命令会修改定时任务")
    if lowered == "eval":
        raise_to("high", "命令会动态求值")
    if lowered in ("shred", "wipefs"):
        raise_to("high", "命令会不可恢复地擦除数据")
    if lowered == "find" and any(
        value in ("-delete", "-exec", "-execdir", "-ok", "-okdir") for value in args
    ):
        raise_to("high", "命令会删除文件或执行子命令")
    if lowered == "truncate" and len(args) >= 2 and args[0].lower() == "table":
        raise_to("high", "命令会清空数据表")


def _assess_git(args: list[str], raise_to: _RaiseRisk) -> None:
    subcommand = _git_subcommand(args)
    if subcommand == "push":
        raise_to("high", "命令会改写远端仓库")
    if subcommand == "reset" and "--hard" in args:
        raise_to("high", "命令会丢弃本地改动")
    if subcommand == "clean" and any(
        value in ("-fd", "-fdx", "-f", "-x", "--force") for value in args
    ):
        raise_to("high", "命令会删除未跟踪文件")
    if subcommand in ("filter-branch", "filter-repo"):
        raise_to("high", "命令会改写仓库历史")


def _program_and_args(tokens: list[str]) -> tuple[str, list[str]]:
    """跳过 ``sudo`` / ``doas`` 及其带值选项，返回真实程序与参数。"""
    index = 0
    while index < len(tokens) and _basename(tokens[index]) in ("sudo", "doas"):
        index += 1
        while index < len(tokens) and tokens[index].startswith("-"):
            option = tokens[index]
            index += 1
            if option in _SUDO_OPTIONS_WITH_VALUE and index < len(tokens):
                index += 1
    if index >= len(tokens):
        return "", []
    return _basename(tokens[index]), tokens[index + 1 :]


def _git_subcommand(args: list[str]) -> str | None:
    index = 0
    while index < len(args):
        value = args[index]
        if value in ("-C", "-c", "--git-dir", "--work-tree"):
            index += 2
            continue
        if value.startswith("-"):
            index += 1
            continue
        return value.lower()
    return None


def _deletes_root(args: list[str]) -> bool:
    for value in args:
        if value.startswith("-") and value != "--":
            continue
        if _normalized_target(value) in _ROOT_TARGETS:
            return True
    return False


def _dd_writes_device(args: list[str]) -> bool:
    return any(
        value.lower().startswith("of=/dev/") or value.lower().startswith("of=/private/dev/")
        for value in args
    )


def _credential_reason(token: str) -> str | None:
    lowered = token.lower()
    if any(marker in lowered for marker in _CREDENTIAL_MARKERS):
        return "命令会访问凭据或敏感认证文件"
    if _basename(lowered) in _CREDENTIAL_BASENAMES:
        return "命令会访问凭据或敏感认证文件"
    return None


def _basename(value: str) -> str:
    return posixpath.basename(value.rstrip("/")) or value


def _normalized_target(value: str) -> str:
    cleaned = value.strip().strip("'\"")
    return cleaned.rstrip("/") or "/"


def _tokens(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:
        return segment.split()


def _normalized_command(command: str) -> str:
    return " ".join(command.lower().split())


def _looks_like_network(command: str) -> bool:
    markers = ("http://", "https://", "ftp://", "ssh ", "scp ", "rsync ", "curl ", "wget ")
    return any(marker in command for marker in markers)


def _touches_protected_path(paths: tuple[str, ...]) -> bool:
    for path in paths:
        parts = path.replace("\\", "/").split("/")
        if any(segment in _PROTECTED_SEGMENTS for segment in parts):
            return True
    return False


__all__ = ["assess_request", "combine_reviews"]
