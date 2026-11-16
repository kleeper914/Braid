"""子代理定义：内置两份，其余从全局目录与项目目录的 Markdown 文件读取。

文件形状是 TOML frontmatter + 正文：

```
+++
name = "explore"
description = "只读探索"
tools = ["read", "grep", "find", "ls"]
permission_mode = "read-only"
max_turns = 16
+++

你是一名只读探索子代理。……
```

frontmatter 用标准库 :mod:`tomllib` 解析，正文原样作为 ``system_prompt``。
选这个形状的理由是系统提示词往往是多行的：把它塞进 TOML 的多行字符串里，
用户每改一段就要和引号、缩进较劲；Markdown 正文天然适合写提示词。
一家产品用 YAML frontmatter，本项目其余配置都用 TOML，于是沿用 TOML。

覆盖顺序：内置 → 全局 ``~/.braid/agent/agents/`` → 项目 ``.braid/agents/``。
后加载的同名定义整体替换先加载的。任何一份文件写错都直接报错并指出路径：
静默跳过一个坏定义，用户只会看到"我配的代理怎么没生效"。
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

from braid_ai.types import JsonValue
from braid_coding_agent.config import PROJECT_CONFIG_DIR
from braid_coding_agent.permissions.engine import PERMISSION_MODES
from braid_coding_agent.subagents.settings import DEFAULT_MAX_TURNS, SubagentSpec

AGENTS_DIR_NAME = "agents"
FRONTMATTER = "+++"
_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")
_ALLOWED_KEYS = frozenset({"name", "description", "model", "tools", "permission_mode", "max_turns"})


class DefinitionError(Exception):
    """一份代理定义不可用。CLI 在启动期把它翻成 :class:`CliError`。"""


BUILTIN_SPECS: tuple[SubagentSpec, ...] = (
    SubagentSpec(
        name="explore",
        description="只读探索：定位代码、读文件、给出结论与关键路径，不改动文件",
        system_prompt=(
            "你是一名只读探索子代理。你的任务是读文件、搜索代码、定位实现，"
            "然后把结论、涉及的关键文件路径写成一段简短的中文回答。\n"
            "不要修改任何文件，不要运行会改动工作区的命令，不要派生子代理。\n"
            "父会话看不到你的对话过程，所以最终回答必须自包含：写清楚你查了什么、"
            "结论是什么、关键文件在哪里。"
        ),
        tools=("read", "grep", "find", "ls"),
        permission_mode="read-only",
        max_turns=16,
        source="builtin",
    ),
    SubagentSpec(
        name="general",
        description="通用执行：读写文件、运行命令，在独立会话里完成一个明确子任务",
        system_prompt=(
            "你是一名通用执行子代理。你在一个独立的会话里完成父代理交办的单个任务，"
            "可以使用声明给你的全部工具。\n"
            "动手前先看清任务边界，完成后用一段简短的中文回答写清改了哪些文件、"
            "跑了什么验证、还有什么没做。\n"
            "父会话看不到你的对话过程，最终回答必须自包含。不要派生子代理，"
            "除非系统明确给了你 task 工具。"
        ),
        tools=("read", "write", "edit", "bash", "grep", "find", "ls"),
        permission_mode="full",
        max_turns=24,
        source="builtin",
    ),
)


def builtin_specs() -> tuple[SubagentSpec, ...]:
    return BUILTIN_SPECS


def definition_by_name(specs: Sequence[SubagentSpec], name: str) -> SubagentSpec | None:
    for spec in specs:
        if spec.name == name:
            return spec
    return None


def parse_definition(text: str, *, where: str, known_tools: Sequence[str]) -> SubagentSpec:
    """解析一份定义。字段缺失、取值非法或正文为空都就地报错。"""
    lines = text.splitlines()
    if not lines or lines[0].strip() != FRONTMATTER:
        raise DefinitionError(f"{where}: 缺少 TOML frontmatter，文件第一行应为 +++")
    end = next(
        (index for index in range(1, len(lines)) if lines[index].strip() == FRONTMATTER),
        None,
    )
    if end is None:
        raise DefinitionError(f"{where}: TOML frontmatter 没有结束的 +++")

    try:
        raw = cast("dict[str, JsonValue]", tomllib.loads("\n".join(lines[1:end])))
    except tomllib.TOMLDecodeError as exc:
        raise DefinitionError(f"{where}: frontmatter 不是合法 TOML：{exc}") from exc

    unknown = sorted(set(raw) - _ALLOWED_KEYS)
    if unknown:
        raise DefinitionError(
            f"{where}: 未知的字段 {', '.join(unknown)}（可用: {', '.join(sorted(_ALLOWED_KEYS))}）"
        )

    name = _text(raw, "name", where)
    if not _NAME_PATTERN.fullmatch(name):
        raise DefinitionError(f"{where}: name 只能用小写字母、数字、下划线与连字符，收到 {name!r}")
    description = _text(raw, "description", where)
    system_prompt = "\n".join(lines[end + 1 :]).strip()
    if not system_prompt:
        raise DefinitionError(f"{where}: 系统提示词不能为空（+++ 之后的正文就是系统提示词）")

    tools = _tools(raw, where, known_tools)
    mode_value = _text(raw, "permission_mode", where)
    if mode_value not in PERMISSION_MODES:
        raise DefinitionError(
            f"{where}: permission_mode 只支持 {', '.join(PERMISSION_MODES)}，收到 {mode_value!r}"
        )
    mode = mode_value

    model: str | None = None
    raw_model = raw.get("model")
    if raw_model is not None:
        if not isinstance(raw_model, str) or "/" not in raw_model:
            raise DefinitionError(f"{where}: model 要写成 provider/模型 id，收到 {raw_model!r}")
        provider_id, _, model_id = raw_model.partition("/")
        if not provider_id.strip() or not model_id.strip():
            raise DefinitionError(f"{where}: model 要写成 provider/模型 id，收到 {raw_model!r}")
        model = raw_model

    max_turns = DEFAULT_MAX_TURNS
    raw_turns = raw.get("max_turns")
    if raw_turns is not None:
        if isinstance(raw_turns, bool) or not isinstance(raw_turns, int) or raw_turns <= 0:
            raise DefinitionError(f"{where}: max_turns 必须是正整数，收到 {raw_turns!r}")
        max_turns = raw_turns

    return SubagentSpec(
        name=name,
        description=description,
        system_prompt=system_prompt,
        tools=tools,
        permission_mode=mode,
        model=model,
        max_turns=max_turns,
        source=where,
    )


def _text(raw: dict[str, JsonValue], key: str, where: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise DefinitionError(f"{where}: {key} 必须是非空字符串")
    return value.strip()


def _tools(raw: dict[str, JsonValue], where: str, known_tools: Sequence[str]) -> tuple[str, ...]:
    value = raw.get("tools")
    if not isinstance(value, list) or not value:
        raise DefinitionError(f"{where}: tools 必须是非空数组")
    tools: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in known_tools:
            raise DefinitionError(
                f"{where}: tools 里的 {item!r} 不是可用工具（可用: {', '.join(known_tools)}）"
            )
        if item not in tools:
            tools.append(item)
    return tuple(tools)


def load_definitions(
    *, agent_dir: Path, cwd: str, known_tools: Sequence[str]
) -> tuple[SubagentSpec, ...]:
    """读三个来源，返回按名称去重后的定义。顺序：内置、全局新增、项目新增。"""
    specs: dict[str, SubagentSpec] = {spec.name: spec for spec in BUILTIN_SPECS}
    for directory in (
        agent_dir / AGENTS_DIR_NAME,
        Path(cwd) / PROJECT_CONFIG_DIR / AGENTS_DIR_NAME,
    ):
        if not directory.exists():
            continue
        if not directory.is_dir():
            raise DefinitionError(f"{directory}: 子代理目录应当是一个目录")
        for path in sorted(directory.glob("*.md")):
            spec = parse_definition(
                path.read_text(encoding="utf-8"), where=str(path), known_tools=known_tools
            )
            specs[spec.name] = replace(spec, source=str(path))
    return tuple(specs.values())


__all__ = [
    "AGENTS_DIR_NAME",
    "BUILTIN_SPECS",
    "DefinitionError",
    "builtin_specs",
    "definition_by_name",
    "load_definitions",
    "parse_definition",
]
