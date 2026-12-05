"""审批提示的共享排版。

REPL、TUI 与 RPC 展示同一份请求时字段必须一致，否则用户在不同入口看到的
风险信息会不同。这里只做纯文本整理，不读文件、不访问会话。
"""

from __future__ import annotations

import json

from braid_ai.types import JsonValue
from braid_coding_agent.permissions.model import (
    NETWORK_TOOLS,
    READ_ONLY_TOOLS,
    WRITE_TOOLS,
    PermissionPrompt,
    PermissionRequest,
    PermissionSandboxSummary,
)

_ARG_LIMIT = 4000


def request_work(request: PermissionRequest) -> str:
    """一行说明这次调用要做什么。"""
    if request.command is not None:
        verb = "越过沙箱执行命令" if request.escalation else "执行命令"
        return f"{verb}：{_first_line(request.command)}"
    if request.tool_name in WRITE_TOOLS:
        return f"修改文件：{request.paths[0] if request.paths else '（未提供路径）'}"
    if request.tool_name in READ_ONLY_TOOLS:
        target = request.paths[0] if request.paths else "（未提供路径）"
        return f"读取或搜索：{target}"
    if request.tool_name in NETWORK_TOOLS:
        return f"访问网络：{request.host or '（未提供主机）'}"
    if request.tool_name.startswith("mcp__"):
        return f"调用 MCP 工具：{request.tool_name}"
    return f"调用工具：{request.tool_name}"


def request_arguments(request: PermissionRequest) -> str:
    """把工具参数整理成可读 JSON。命令与路径已经单独展示，这里保留完整参数供核对。"""
    rendered = json.dumps(dict(request.args), ensure_ascii=False, indent=2, sort_keys=True)
    if len(rendered) <= _ARG_LIMIT:
        return rendered
    return rendered[:_ARG_LIMIT] + "\n…（参数过长，已截断）"


def prompt_lines(prompt: PermissionPrompt) -> tuple[str, ...]:
    """审批浮层与 REPL 共用的正文行。选项标签由各自的界面追加。"""
    request = prompt.request
    lines: list[str] = [f"工作：{prompt.work or request_work(request)}"]
    lines.append(f"工具：{request.tool_name}")
    if request.command is not None:
        lines.append(f"命令：{request.command}")
    else:
        lines.append("参数：")
        lines.extend(f"  {line}" for line in request_arguments(request).splitlines())
    lines.append(f"执行目录：{request.cwd}")
    if request.paths:
        lines.append(f"访问路径：{', '.join(request.paths)}")
    if request.real_paths:
        real = [path for path in request.real_paths if path not in request.paths]
        if real:
            lines.append(f"真实路径：{', '.join(real)}")
    if request.host is not None:
        lines.append(f"目标主机：{request.host}")
    if prompt.sandbox is not None:
        lines.append(f"执行边界：{_sandbox_text(prompt.sandbox)}")
    risk = prompt.risk
    reason_text = "；".join(risk.reasons) if risk.reasons else "无额外风险信号"
    lines.append(f"风险等级：{risk.level} — {reason_text}")
    if prompt.justification:
        lines.append(f"申请理由：{prompt.justification}")
    lines.append(f"命中规则：{prompt.rule}")
    if prompt.proposal is not None and "project" in prompt.options:
        lines.append(f"写入项目规则：{prompt.proposal.describe()} = allow")
    return tuple(lines)


def risk_wire(prompt: PermissionPrompt) -> dict[str, JsonValue]:
    """RPC 与 HTTP 的审批事件共用的风险字段。"""
    return {
        "level": prompt.risk.level,
        "reasons": list(prompt.risk.reasons),
    }


def request_wire(request: PermissionRequest) -> dict[str, JsonValue]:
    """一次审批请求里与定位风险有关的字段。"""
    return {
        "tool": request.tool_name,
        "toolCallId": request.tool_call_id,
        "args": dict(request.args),
        "cwd": request.cwd,
        "paths": list(request.paths),
        "realPaths": list(request.real_paths),
        "command": request.command,
        "host": request.host,
        "external": request.external,
        "dynamic": request.dynamic,
        "escalation": request.escalation,
        "justification": request.justification,
    }


def _sandbox_text(summary: PermissionSandboxSummary) -> str:
    return (
        f"{summary.mode} · {summary.backend} · "
        f"文件系统 {summary.filesystem} · 网络 {summary.network}"
    )


def _first_line(text: str) -> str:
    line = text.strip().splitlines()[0] if text.strip() else ""
    return line if len(line) <= 240 else line[:240] + "…"


__all__ = [
    "prompt_lines",
    "request_arguments",
    "request_wire",
    "request_work",
    "risk_wire",
]
