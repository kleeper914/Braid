"""子代理定义：内置三份，其余从全局目录与项目目录的 Markdown 文件读取。

文件形状是 YAML frontmatter + 正文：

```
---
name: explore
description: 只读探索
tools: [read, grep, find, ls]
permissionMode: read-only
maxTurns: 16
---

你是一名只读探索子代理。……
```

frontmatter 用 :mod:`yaml` 解析，正文原样作为 ``system_prompt``。技能定义目前同时
接受 YAML 与 TOML 两种 frontmatter，子代理定义沿用同一条兼容规则：``---`` 按 YAML
解析，``+++`` 按 TOML 解析。字段名以 YAML 的 camelCase 为准，TOML 里的 snake_case
作为旧写法继续接受。

覆盖顺序：内置 → 全局 ``~/.braid/agents/`` → 项目 ``.braid/agents/``。
后加载的同名定义整体替换先加载的。

读取采用容错策略：不支持的字段与非法取值会被忽略并记入诊断，文件仍然生效；
名字缺失时使用文件名，描述缺失时使用正文首行。只有缺少 frontmatter、frontmatter
无法解析、正文为空这类无法构成一份可用定义的文件才会被跳过。启动流程不会因为
某一份定义文件而中止，诊断经 ``/agents`` 与启动提示展示。
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, cast

import yaml

from braid_ai.types import JsonValue
from braid_coding_agent.config import PROJECT_CONFIG_DIR
from braid_coding_agent.permissions.model import (
    LEGACY_PERMISSION_MODES,
    PERMISSION_MODES,
    PermissionMode,
    PermissionRestriction,
)
from braid_coding_agent.subagents.settings import (
    DEFAULT_MAX_TURNS,
    IsolationMode,
    MemoryScope,
    SubagentSpec,
)

AGENTS_DIR_NAME = "agents"
YAML_DELIMITER = "---"
TOML_DELIMITER = "+++"
_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")

type DiagnosticKind = Literal["ignored", "skipped"]


@dataclass(slots=True, frozen=True)
class DefinitionDiagnostic:
    """发现阶段的一条非致命问题：被忽略的字段、被回退的取值、被跳过的文件。"""

    kind: DiagnosticKind
    message: str
    path: str

    def wire(self) -> dict[str, JsonValue]:
        return {"kind": self.kind, "message": self.message, "path": self.path}


@dataclass(slots=True, frozen=True)
class DefinitionScan:
    """一次目录扫描的结果：可用的定义与全部诊断。"""

    specs: tuple[SubagentSpec, ...]
    diagnostics: tuple[DefinitionDiagnostic, ...]


#: 规范字段名（YAML 写法）与旧 TOML 写法的别名。
_FIELD_ALIASES: dict[str, str] = {
    "tools": "tools",
    "disallowedTools": "disallowedTools",
    "disallowed_tools": "disallowedTools",
    "permissionMode": "permissionMode",
    "permission_mode": "permissionMode",
    "maxTurns": "maxTurns",
    "max_turns": "maxTurns",
    "mcpServers": "mcpServers",
    "mcp_servers": "mcpServers",
}
_ALLOWED_KEYS = frozenset(
    {
        "name",
        "description",
        "model",
        "skills",
        "memory",
        "isolation",
        "hooks",
        *_FIELD_ALIASES,
    }
)
_MEMORY_SCOPES: tuple[MemoryScope, ...] = ("none", "user", "project", "session")
_ISOLATION_MODES: tuple[IsolationMode, ...] = ("inherit", "none", "worktree")

#: ``/agents create`` 生成的定义模板。``hooks`` 在 ``format`` 里要写成双花括号。
AGENT_TEMPLATE = """\
---
name: {name}
description: 一句话说明什么时候该派这个子代理
# tools: [read, grep, find, ls]   # 省略时继承父会话的全部工具；[] 表示不给任何工具
# disallowedTools: [bash]         # 从继承结果或白名单里排除的工具
# model: provider/model-id        # 省略时用主会话的模型
# permissionMode: inherit         # inherit | default | auto | full
#                                 # 旧名 read-only | plan | accept-edits | full
# maxTurns: 20
# skills: []                      # 预加载正文的技能名
# mcpServers: []                  # 指定 MCP Server（当前只保留接口）
# memory: none                    # none | user | project | session（当前只保留接口）
# isolation: inherit              # inherit | none | worktree
# hooks: {{}}                     # 专属生命周期 Hook（当前只保留接口）
---

在这里写这个子代理的系统提示词。它看不到父会话的转录，所以要把职责边界、
需要遵守的约束和最终回答的形状写清楚。
"""


class DefinitionError(Exception):
    """一份代理定义无法构成可用定义。目录扫描把它记成 ``skipped`` 诊断并跳过。"""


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
        permission_mode="default",
        restriction="read-only",
        permission_label="read-only",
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
        restriction="normal",
        permission_label="full",
        max_turns=24,
        source="builtin",
    ),
    SubagentSpec(
        name="background",
        description="后台会话：承接当前会话的完整上下文，在后台继续完成一项独立任务",
        system_prompt=(
            "你是从主会话分离出来的后台代理。你拥有主会话此前的完整转录，"
            "现在要独立完成用户指定的后续任务。\n"
            "不要向用户提问，也不要假设用户会立刻回答；遇到不确定的地方选择最保守的"
            "可验证做法，并在最终回答里说明你的假设。\n"
            "完成后用一段简短的中文回答写清做了什么、改了哪些文件、跑了什么验证、"
            "还有哪些未完成事项。"
        ),
        tools=None,
        permission_mode=None,
        max_turns=32,
        isolation="none",
        source="builtin",
    ),
)


def builtin_specs() -> tuple[SubagentSpec, ...]:
    return BUILTIN_SPECS


def is_valid_agent_name(name: str) -> bool:
    return _NAME_PATTERN.fullmatch(name) is not None


def agent_template(name: str) -> str:
    """生成一份可编辑的定义模板。调用方先校验名字。"""
    return AGENT_TEMPLATE.format(name=name)


def definition_by_name(specs: Sequence[SubagentSpec], name: str) -> SubagentSpec | None:
    for spec in specs:
        if spec.name == name:
            return spec
    return None


def parse_definition(
    text: str,
    *,
    where: str,
    known_tools: Sequence[str],
    diagnostics: list[DefinitionDiagnostic] | None = None,
) -> SubagentSpec:
    """解析一份定义；不支持的字段与取值被忽略并写入 ``diagnostics``。

    只有无法构成一份可用定义的问题才会抛出 :class:`DefinitionError`：frontmatter
    缺失或无法解析、名字无法确定、description 缺失、正文为空。
    """
    reported = diagnostics if diagnostics is not None else []
    frontmatter, body, error = _extract_frontmatter(text)
    if error is not None:
        raise DefinitionError(f"{where}: {error}")
    if frontmatter is None:
        raise DefinitionError(f"{where}: 缺少 frontmatter，文件第一行应为 --- 或 +++")

    raw = _normalize_keys(frontmatter, where=where, diagnostics=reported)
    unknown = sorted((key for key in raw if key not in _ALLOWED_KEYS), key=str)
    for key in unknown:
        del raw[key]
    if unknown:
        _report(reported, where, f"忽略不支持的字段 {', '.join(str(key) for key in unknown)}")

    name = _name(raw, where, reported)
    system_prompt = body.strip()
    if not system_prompt:
        raise DefinitionError(
            f"{where}: 系统提示词不能为空（frontmatter 之后的正文就是系统提示词）"
        )
    description = _description(raw, system_prompt, where, reported)

    tools = _optional_tools(raw, "tools", where, known_tools, reported)
    disallowed = _optional_tools(raw, "disallowedTools", where, known_tools, reported) or ()
    if tools is not None:
        conflict = sorted(set(tools) & set(disallowed))
        if conflict:
            _report(
                reported,
                where,
                f"tools 与 disallowedTools 同时声明了 {', '.join(conflict)}，已从 tools 移除",
            )
            tools = tuple(item for item in tools if item not in conflict)

    permission_mode, restriction, permission_label = _permission_mode(raw, where, reported)
    model = _model(raw, where, reported)
    max_turns = _max_turns(raw, where, reported)
    skills = _string_list(raw, "skills", where, reported)
    mcp_servers = _string_list(raw, "mcpServers", where, reported)
    memory = _memory(raw, where, reported)
    isolation = _isolation(raw, where, reported)
    hooks = _hooks(raw, where, reported)

    return SubagentSpec(
        name=name,
        description=description,
        system_prompt=system_prompt,
        tools=tools,
        disallowed_tools=disallowed,
        permission_mode=permission_mode,
        restriction=restriction,
        permission_label=permission_label,
        model=model,
        max_turns=max_turns,
        skills=skills,
        mcp_servers=mcp_servers,
        memory=memory,
        isolation=isolation,
        hooks=hooks,
        source=where,
    )


def _extract_frontmatter(
    text: str,
) -> tuple[Mapping[str, JsonValue] | None, str, str | None]:
    """返回 ``(frontmatter, body, error)``。无 frontmatter 时 frontmatter 为 ``None``。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized.startswith("\ufeff"):
        normalized = normalized[1:]
    lines = normalized.split("\n")
    if not lines or lines[0].strip() not in (YAML_DELIMITER, TOML_DELIMITER):
        return None, normalized, None
    delimiter = lines[0].strip()
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == delimiter), None)
    if end is None:
        return None, normalized, f"frontmatter 缺少结束的 {delimiter}"
    raw = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1 :])
    try:
        loaded: object = yaml.safe_load(raw) if delimiter == YAML_DELIMITER else tomllib.loads(raw)
    except (yaml.YAMLError, tomllib.TOMLDecodeError) as exc:
        return None, body, f"frontmatter 解析失败：{exc}"
    if loaded is None:
        return cast("Mapping[str, JsonValue]", {}), body, None
    if not isinstance(loaded, dict):
        return None, body, "frontmatter 必须是一个映射"
    return cast("Mapping[str, JsonValue]", loaded), body, None


def _report(
    diagnostics: list[DefinitionDiagnostic],
    path: str,
    message: str,
    *,
    kind: DiagnosticKind = "ignored",
) -> None:
    diagnostics.append(DefinitionDiagnostic(kind=kind, message=message, path=path))


def _detail(exc: DefinitionError, where: str) -> str:
    prefix = f"{where}: "
    text = str(exc)
    detail = text[len(prefix) :] if text.startswith(prefix) else text
    return " ".join(detail.split())


def _normalize_keys(
    raw: Mapping[str, JsonValue], *, where: str, diagnostics: list[DefinitionDiagnostic]
) -> dict[str, JsonValue]:
    """把旧 TOML 字段名折成规范字段名；非字符串的键转成字符串后当作未知字段。"""
    normalized: dict[str, JsonValue] = {}
    for key, value in cast("Mapping[object, JsonValue]", raw).items():
        canonical = _FIELD_ALIASES.get(key, key) if isinstance(key, str) else str(key)
        if canonical in normalized:
            _report(diagnostics, where, f"字段 {canonical} 重复声明，保留第一次的值")
            continue
        normalized[canonical] = value
    return normalized


def _name(raw: Mapping[str, JsonValue], where: str, diagnostics: list[DefinitionDiagnostic]) -> str:
    """名字缺失或不合法时退回文件名；文件名也不能用才算这份定义不可用。"""
    value = raw.get("name")
    if isinstance(value, str) and _NAME_PATTERN.fullmatch(value.strip()):
        return value.strip()
    stem = Path(where).stem
    if _NAME_PATTERN.fullmatch(stem):
        _report(diagnostics, where, f"name 缺失或不合法，按文件名使用 {stem!r}")
        return stem
    raise DefinitionError(f"{where}: name 缺失或不合法，文件名也无法作为名字")


def _description(
    raw: Mapping[str, JsonValue], body: str, where: str, diagnostics: list[DefinitionDiagnostic]
) -> str:
    """description 缺失或写坏时退回正文第一行，这份定义仍然可以被派发。"""
    value = raw.get("description")
    if isinstance(value, str) and value.strip():
        return value.strip()
    line = next((line.strip() for line in body.splitlines() if line.strip()), "")
    fallback = line.lstrip("#").strip()[:120] or f"{Path(where).stem} 子代理"
    _report(diagnostics, where, f"description 缺失或不合法，暂用 {fallback!r}")
    return fallback


def _optional_tools(
    raw: Mapping[str, JsonValue],
    key: str,
    where: str,
    known_tools: Sequence[str],
    diagnostics: list[DefinitionDiagnostic],
) -> tuple[str, ...] | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, list):
        _report(diagnostics, where, f"{key} 必须是字符串数组，已忽略该字段")
        return None
    tools: list[str] = []
    dropped: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in known_tools:
            dropped.append(repr(item))
            continue
        if item not in tools:
            tools.append(item)
    if dropped:
        _report(diagnostics, where, f"{key} 里的 {', '.join(dropped)} 不是可用工具，已忽略")
    return tuple(tools)


def _string_list(
    raw: Mapping[str, JsonValue],
    key: str,
    where: str,
    diagnostics: list[DefinitionDiagnostic],
) -> tuple[str, ...]:
    value = raw.get(key)
    if value is None:
        return ()
    if not isinstance(value, list):
        _report(diagnostics, where, f"{key} 必须是字符串数组，已忽略该字段")
        return ()
    items: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            _report(diagnostics, where, f"{key} 里的 {item!r} 不是非空字符串，已忽略")
            continue
        if item not in items:
            items.append(item)
    return tuple(items)


def _permission_mode(
    raw: Mapping[str, JsonValue], where: str, diagnostics: list[DefinitionDiagnostic]
) -> tuple[PermissionMode | None, PermissionRestriction | None, str | None]:
    value = raw.get("permissionMode")
    if value is None:
        return None, None, None
    if isinstance(value, str) and value == "inherit":
        return None, None, None
    if isinstance(value, str) and value in PERMISSION_MODES:
        return value, None, value
    if isinstance(value, str) and value in LEGACY_PERMISSION_MODES:
        mode, restriction = LEGACY_PERMISSION_MODES[value]
        return mode, restriction, value
    _report(
        diagnostics,
        where,
        f"permissionMode 只支持 inherit, {', '.join(PERMISSION_MODES)}, "
        f"{', '.join(LEGACY_PERMISSION_MODES)}，"
        f"收到 {value!r}，已按 inherit 处理",
    )
    return None, None, None


def _model(
    raw: Mapping[str, JsonValue], where: str, diagnostics: list[DefinitionDiagnostic]
) -> str | None:
    value = raw.get("model")
    if value is None:
        return None
    if isinstance(value, str):
        provider_id, _, model_id = value.partition("/")
        if provider_id.strip() and model_id.strip():
            return value
    _report(diagnostics, where, f"model 要写成 provider/模型 id，收到 {value!r}，已忽略")
    return None


def _max_turns(
    raw: Mapping[str, JsonValue], where: str, diagnostics: list[DefinitionDiagnostic]
) -> int:
    value = raw.get("maxTurns")
    if value is None:
        return DEFAULT_MAX_TURNS
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    _report(
        diagnostics,
        where,
        f"maxTurns 必须是正整数，收到 {value!r}，已按 {DEFAULT_MAX_TURNS} 处理",
    )
    return DEFAULT_MAX_TURNS


def _memory(
    raw: Mapping[str, JsonValue], where: str, diagnostics: list[DefinitionDiagnostic]
) -> MemoryScope:
    value = raw.get("memory", "none")
    if isinstance(value, str) and value in _MEMORY_SCOPES:
        return value
    _report(
        diagnostics,
        where,
        f"memory 只支持 {', '.join(_MEMORY_SCOPES)}，收到 {value!r}，已按 none 处理",
    )
    return "none"


def _isolation(
    raw: Mapping[str, JsonValue], where: str, diagnostics: list[DefinitionDiagnostic]
) -> IsolationMode:
    value = raw.get("isolation", "inherit")
    if isinstance(value, str) and value in _ISOLATION_MODES:
        return value
    _report(
        diagnostics,
        where,
        f"isolation 只支持 {', '.join(_ISOLATION_MODES)}，收到 {value!r}，已按 inherit 处理",
    )
    return "inherit"


def _hooks(
    raw: Mapping[str, JsonValue], where: str, diagnostics: list[DefinitionDiagnostic]
) -> dict[str, JsonValue]:
    value = raw.get("hooks")
    if value is None:
        return {}
    if not isinstance(value, dict):
        _report(diagnostics, where, "hooks 必须是一个映射，已忽略该字段")
        return {}
    hooks: dict[str, JsonValue] = {}
    for key, item in cast("dict[object, JsonValue]", value).items():
        if not isinstance(key, str) or not key.strip():
            _report(diagnostics, where, f"hooks 的键必须是字符串，已忽略 {key!r}")
            continue
        if isinstance(item, str):
            if not item.strip():
                _report(diagnostics, where, f"hooks.{key} 的字符串不能为空，已忽略该条目")
                continue
        elif isinstance(item, list):
            if not all(isinstance(entry, str) and entry.strip() for entry in item):
                _report(diagnostics, where, f"hooks.{key} 只能包含非空字符串，已忽略该条目")
                continue
        else:
            _report(diagnostics, where, f"hooks.{key} 必须是字符串或字符串数组，已忽略该条目")
            continue
        hooks[key] = item
    return hooks


def load_definitions(*, agent_dir: Path, cwd: str, known_tools: Sequence[str]) -> DefinitionScan:
    """读三个来源，返回按名称去重后的定义与全部诊断。

    顺序是内置、全局新增、项目新增。单份文件的问题不会中止扫描：无法解析的文件
    记一条 ``skipped`` 诊断后跳过，其余内容照常加载。
    """
    specs: dict[str, SubagentSpec] = {spec.name: spec for spec in BUILTIN_SPECS}
    diagnostics: list[DefinitionDiagnostic] = []
    for directory in (
        agent_dir / AGENTS_DIR_NAME,
        Path(cwd) / PROJECT_CONFIG_DIR / AGENTS_DIR_NAME,
    ):
        if not directory.exists():
            continue
        if not directory.is_dir():
            _report(
                diagnostics,
                str(directory),
                "子代理目录应当是一个目录，已跳过",
                kind="skipped",
            )
            continue
        for path in sorted(directory.glob("*.md")):
            try:
                text = path.read_text(encoding="utf-8")
                spec = parse_definition(
                    text,
                    where=str(path),
                    known_tools=known_tools,
                    diagnostics=diagnostics,
                )
            except DefinitionError as exc:
                _report(
                    diagnostics,
                    str(path),
                    _detail(exc, str(path)),
                    kind="skipped",
                )
                continue
            except (OSError, UnicodeDecodeError) as exc:
                _report(
                    diagnostics,
                    str(path),
                    f"无法读取文件：{exc}",
                    kind="skipped",
                )
                continue
            specs[spec.name] = replace(spec, source=str(path))
    return DefinitionScan(tuple(specs.values()), tuple(diagnostics))


__all__ = [
    "AGENTS_DIR_NAME",
    "AGENT_TEMPLATE",
    "BUILTIN_SPECS",
    "TOML_DELIMITER",
    "YAML_DELIMITER",
    "DefinitionDiagnostic",
    "DefinitionError",
    "DefinitionScan",
    "DiagnosticKind",
    "agent_template",
    "builtin_specs",
    "definition_by_name",
    "is_valid_agent_name",
    "load_definitions",
    "parse_definition",
]
