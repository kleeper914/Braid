"""``/init``：扫描仓库、发一次独立模型请求、生成可审阅的 ``AGENTS.md`` 草稿。

扫描得到的**事实**（构建文件、验证命令、已有规则）由代码读出来；模型只负责把它们
写成 readable 的项目约定。验证命令章节由代码生成，模型写错一个字母也不会让草稿
带上一条仓库里跑不通的命令。

已有 ``AGENTS.md`` 时只把新章节追加到原文之后，返回的字符串严格以原文开头：
整篇重写会让团队手写的内容在一次 ``/init`` 里消失。生成过程走
:class:`~braid_ai.types.TranscriptContext` 里的一条独立对话，主会话转录里没有任何
提示词或草稿；结果以 ``custom`` 条目落盘，恢复会话时仍能查到这次生成。
"""

from __future__ import annotations

import difflib
import json
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from braid_agent.types import StreamFn
from braid_ai.cancel import CancelToken
from braid_ai.types import (
    AssistantMessage,
    Model,
    SimpleStreamOptions,
    SystemMessage,
    TextContent,
    TranscriptContext,
    Usage,
    UserMessage,
)
from braid_ai.utils.clock import Clock, SystemClock
from braid_ai.wire import content_text

#: 独立请求的硬性超时。/init 不是主循环，卡住时不能让整个 REPL 等下去。
INIT_TIMEOUT_SECONDS = 120.0
#: 草稿的输出上限。一份 AGENTS.md 通常几十行，给太多只是多花钱。
INIT_MAX_TOKENS = 1200

INIT_SYSTEM_PROMPT = (
    "You write concise AGENTS.md instructions for a coding agent. "
    "Use only the material supplied by the user. Never invent commands, files, or tools. "
    "Prefer short bullet points over prose. Do not wrap the answer in a code fence. "
    "The agent will run the verification commands listed in the material; include them verbatim."
)

_TARGET_PATTERN = re.compile(r"^([A-Za-z0-9_.-]+):")
_VERIFICATION_KEYWORDS = ("pytest", "ruff", "pyright", "mypy", "black", "test", "lint", "check")
_TARGET_KEYWORDS = ("verify", "test", "lint", "check")
_TOOL_COMMANDS = {
    "pytest": "uv run pytest -q",
    "ruff": "uv run ruff check .",
    "pyright": "uv run pyright",
    "mypy": "uv run mypy .",
    "black": "uv run black --check .",
}
_SKIP_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".scratch",
        ".workbuddy",
        "dist",
        "build",
        "site-packages",
    }
)
_CONFIG_NAMES: tuple[str, ...] = (
    "Makefile",
    "makefile",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "pytest.ini",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "requirements.txt",
    "uv.lock",
    ".pre-commit-config.yaml",
    "tsconfig.json",
)
_RULE_NAMES: tuple[str, ...] = ("AGENTS.md", "CLAUDE.md", "CONTRIBUTING.md", "README.md")


class InitError(RuntimeError):
    """/init 的材料或模型响应不可用。REPL 把它显示成一行错误，不写盘。"""


@dataclass(slots=True, frozen=True)
class RepoFacts:
    """扫描结果：目录形状、构建文件、已识别命令与已有规则原文。"""

    cwd: str
    top_level: tuple[str, ...]
    config_files: tuple[str, ...]
    verification_commands: tuple[str, ...]
    config_excerpts: tuple[tuple[str, str], ...]
    existing_rules: tuple[tuple[str, str], ...]


@dataclass(slots=True, frozen=True)
class InitDraft:
    """一次独立模型请求的文本与用量。用量给用户看，避免"悄悄花了一次钱"。"""

    text: str
    usage: Usage


def scan_repository(cwd: str | Path) -> RepoFacts:
    """只读扫描仓库根目录，收集 ``/init`` 需要的材料。"""
    root = Path(cwd).expanduser().resolve()
    entries = sorted(root.iterdir(), key=lambda item: item.name) if root.is_dir() else ()
    top_level = tuple(
        f"{item.name}/" if item.is_dir() else item.name
        for item in entries
        if item.name not in _SKIP_NAMES
    )[:60]
    present = tuple(name for name in _CONFIG_NAMES if (root / name).is_file())

    excerpts: list[tuple[str, str]] = []
    commands: list[str] = []

    def add(command: str) -> None:
        if command and command not in commands:
            commands.append(command)

    for name in present:
        text = _read_text(root / name)
        if name in ("Makefile", "makefile"):
            excerpts.append((name, "\n".join(text.splitlines()[:80])))
            for line in text.splitlines():
                if line.startswith("\t"):
                    command = line.strip()
                    if any(word in command for word in _VERIFICATION_KEYWORDS):
                        add(command)
                    continue
                target = _TARGET_PATTERN.match(line)
                if target and any(word in target.group(1) for word in _TARGET_KEYWORDS):
                    add(f"make {target.group(1)}")
        elif name == "pyproject.toml":
            parsed = tomllib.loads(text)
            tool = _object_mapping(parsed.get("tool"))
            keys = sorted(tool) if tool is not None else []
            excerpts.append((name, "tool tables: " + ", ".join(keys)))
            for key in keys:
                command = _TOOL_COMMANDS.get(key)
                if command is not None:
                    add(command)
        elif name == "package.json":
            parsed = _object_mapping(json.loads(text))
            if parsed is None:
                raise InitError(f"{name} 顶层必须是对象")
            names = sorted(_object_mapping(parsed.get("scripts")) or {})
            excerpts.append((name, "scripts: " + ", ".join(names)))
            for script in names:
                if any(word in script for word in _VERIFICATION_KEYWORDS):
                    add(f"npm run {script}")
        else:
            excerpts.append((name, "\n".join(text.splitlines()[:40])))

    rules = tuple(
        (name, _read_text(root / name, max_lines=80 if name == "README.md" else 200))
        for name in _RULE_NAMES
        if (root / name).is_file()
    )
    return RepoFacts(
        cwd=str(root),
        top_level=top_level,
        config_files=present,
        verification_commands=tuple(commands),
        config_excerpts=tuple(excerpts),
        existing_rules=rules,
    )


def build_init_instruction(facts: RepoFacts, existing: str) -> str:
    """把扫描事实与已有规则拼成独立请求的用户消息。"""
    lines = [
        "You are writing project instructions for a coding agent in this repository.",
        "Use only facts present below. Never invent commands, paths, or tooling.",
        "",
        f"Working directory: {facts.cwd}",
        "Top-level entries: " + (", ".join(facts.top_level) or "(empty)"),
        "Build and config files: " + (", ".join(facts.config_files) or "(none)"),
        "Recognized verification commands:",
        *(f"- {command}" for command in facts.verification_commands),
        "",
        "=== build file excerpts ===",
    ]
    for name, excerpt in facts.config_excerpts:
        lines.extend([f"--- {name} ---", excerpt, ""])
    lines.append("=== existing rule files ===")
    for name, excerpt in facts.existing_rules:
        lines.extend([f"--- {name} ---", excerpt, ""])
    lines.extend(["=== current AGENTS.md ===", existing or "(no AGENTS.md yet)", "", "Task:"])
    if existing:
        lines.append(
            "Output only the NEW bullet points or short sections to append to the existing "
            "AGENTS.md. Do not repeat existing content, do not rewrite the file, and do not "
            "include a top-level title. Plain Markdown only."
        )
    else:
        lines.append(
            "Output a complete, concise AGENTS.md draft in Markdown: a title, repository "
            "layout, coding conventions, and a verification section with the commands above "
            "written verbatim. Keep it under 80 lines. Plain Markdown only."
        )
    return "\n".join(lines)


def compose_draft(facts: RepoFacts, model_text: str, existing: str) -> str:
    """合成待写入的全文。已有规则时原文逐字保留，只追加新章节。"""
    body = model_text.strip()
    commands = _commands_section(facts, existing)
    if not existing:
        parts = [part for part in (body, commands) if part]
        return "\n\n".join(parts).rstrip() + "\n" if parts else ""
    if not body and not commands:
        return existing
    additions = "\n\n".join(part for part in (body, commands) if part)
    separator = "" if existing.endswith("\n") else "\n"
    return existing + separator + "\n## /init 补充\n\n" + additions.rstrip() + "\n"


def _commands_section(facts: RepoFacts, existing: str) -> str:
    missing = [command for command in facts.verification_commands if command not in existing]
    if not missing:
        return ""
    lines = ["## 验证命令", "", "以下命令来自仓库里的构建文件："]
    lines.extend(f"- `{command}`" for command in missing)
    return "\n".join(lines)


def diff_lines(path: str | Path, before: str, after: str) -> list[str]:
    """待写入内容的 unified diff，一行一条，供 REPL 逐行渲染。"""
    name = Path(path).name
    return list(
        difflib.unified_diff(
            before.splitlines(),
            after.splitlines(),
            fromfile=f"a/{name}",
            tofile=f"b/{name}",
            lineterm="",
        )
    )


async def request_rules_draft(
    *,
    model: Model,
    stream_fn: StreamFn,
    instruction: str,
    signal: CancelToken | None = None,
    clock: Clock | None = None,
) -> InitDraft:
    """发一次与主会话转录无关的模型请求，返回草稿文本与用量。"""
    resolved_clock: Clock = clock if clock is not None else SystemClock()
    now = resolved_clock.now_ms()
    context = TranscriptContext(
        messages=[
            SystemMessage(timestamp=now, content=INIT_SYSTEM_PROMPT),
            UserMessage(timestamp=now, content=[TextContent(text=instruction)]),
        ]
    )
    # 一次性请求：不留下缓存断点，否则要按缓存写的价格多付一次。
    options = SimpleStreamOptions(signal=signal, max_tokens=INIT_MAX_TOKENS, cache_breakpoints=())
    response: AssistantMessage = await stream_fn(model, context, options).result()
    if response.stop_reason == "error":
        raise InitError(f"规则草稿请求失败：{response.error_message or '未知错误'}")
    if response.stop_reason in ("length", "aborted"):
        raise InitError(f"规则草稿不完整（stop_reason={response.stop_reason}），已放弃写入")
    text = content_text(response.content).strip()
    if not text:
        raise InitError("规则草稿是空文本，已放弃写入")
    return InitDraft(text=text, usage=response.usage)


def _object_mapping(value: object) -> dict[str, object] | None:
    """把 TOML / JSON 解析出来的表收窄成键为字符串的映射。"""
    if not isinstance(value, dict):
        return None
    return cast(dict[str, object], value)


def _read_text(path: Path, *, max_lines: int = 200) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise InitError(f"无法读取 {path}：{exc}") from exc
    return "\n".join(text.splitlines()[:max_lines])


__all__ = [
    "INIT_MAX_TOKENS",
    "INIT_SYSTEM_PROMPT",
    "INIT_TIMEOUT_SECONDS",
    "InitDraft",
    "InitError",
    "RepoFacts",
    "build_init_instruction",
    "compose_draft",
    "diff_lines",
    "request_rules_draft",
    "scan_repository",
]
