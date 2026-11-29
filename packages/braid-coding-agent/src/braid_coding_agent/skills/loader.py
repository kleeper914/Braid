"""技能发现与解析：从三类目录找出 ``SKILL.md``，解析 frontmatter，裁决同名冲突。

目录按优先级从低到高扫描，后加载的同名技能整体覆盖先加载的：

1. 全局 ``<agent_dir>/skills/<name>/SKILL.md``（默认 ``~/.braid/skills``）
2. Claude 兼容 ``<cwd>/.claude/skills/<name>/SKILL.md``
3. 项目 ``<cwd>/.braid/skills/<name>/SKILL.md``

全局用户级技能只有配置根下这一处，与全局 ``AGENTS.md``、``settings.json`` 同级；
它和项目的 ``.braid/skills`` 形状相同，只是作用域不同。

「项目技能优先」与上游把 user 放在最前、采用先发现者胜的顺序相反。这里选项目优先，
因为项目技能随仓库分发、可评审，全局技能只影响个人；同名时个人配置不该盖掉团队约定。
冲突不静默：每次覆盖都写一条 ``collision`` 诊断（含赢家与输家路径）。

frontmatter 同时接受 YAML（``---``，Agent Skills 标准）与 TOML（``+++``，本项目
子代理定义沿用的写法）。解析用标准库 :mod:`tomllib` 与 :mod:`yaml`：两者都是成熟
库，不为这点格式再写解析器。缺 description 或 frontmatter 语法错误的技能被丢弃，
并附一条诊断——一个坏技能不该让整次启动失败，但也不该无声无息地消失。

正文加载由 :func:`create_skill_tool` 承担；加载前 :func:`check_skill_access` 用权限
引擎的纯规则判定检查技能声明的工具与最低模式。声明了需求却没有权限引擎时拒绝加载
（失败关闭），否则「只读模式里加载一个需要写工具的技能」会绕过权限系统。
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

import yaml

from braid_agent.tools import AgentTool, AgentToolResult
from braid_ai.cancel import CancelToken
from braid_ai.types import JsonValue, TextContent
from braid_coding_agent.permissions.engine import (
    PERMISSION_MODES,
    PermissionEngine,
    PermissionMode,
    PermissionSettings,
    build_request,
    evaluate_rules,
)
from braid_coding_agent.prompt import Skill
from braid_coding_agent.subagents.settings import as_permission_mode, clamp_permission_mode
from braid_coding_agent.tools.args import string_arg
from braid_coding_agent.tools.truncate import DEFAULT_MAX_BYTES, DEFAULT_MAX_LINES, truncate_head

PROJECT_SKILLS_DIRNAME = ".braid/skills"
USER_SKILLS_DIRNAME = "skills"
CLAUDE_SKILLS_DIRNAME = ".claude/skills"
SKILL_FILENAME = "SKILL.md"

_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]*$")
_YAML_DELIMITER = "---"
_TOML_DELIMITER = "+++"

SkillSource = Literal["user", "claude", "project"]
DiagnosticKind = Literal["collision", "warning"]


@dataclass(slots=True, frozen=True)
class SkillDiagnostic:
    """发现过程中的一条非致命问题：冲突、坏 frontmatter、缺字段。"""

    kind: DiagnosticKind
    message: str
    path: str
    winner_path: str | None = None


@dataclass(slots=True, frozen=True)
class SkillDocument:
    """一份解析成功的技能：元数据给清单用，正文按需加载。

    ``user_invocable`` 与 ``disable_model_invocation`` 是两个方向的开关：前者关掉
    用户侧的 ``/名字`` 与 ``/skill``，后者关掉模型侧的 ``skill`` 工具。两个都关掉
    的技能没有入口，解析阶段直接丢弃并附诊断。
    """

    name: str
    description: str
    file_path: str
    base_dir: str
    source: SkillSource
    disable_model_invocation: bool
    allowed_tools: tuple[str, ...]
    permission: PermissionMode | None
    body: str
    user_invocable: bool = True
    argument_hint: str | None = None

    def to_prompt_skill(self) -> Skill:
        """折成系统提示词里的一条清单项。"""
        return Skill(
            name=self.name,
            description=self.description,
            file_path=self.file_path,
            disable_model_invocation=self.disable_model_invocation,
        )


@dataclass(slots=True, frozen=True)
class SkillAccess:
    """加载前的权限预检结论。``denied_tools`` 给模型可定位的原因。"""

    allowed: bool
    reason: str
    denied_tools: tuple[str, ...] = ()


def _extract_frontmatter(
    text: str,
) -> tuple[Mapping[str, JsonValue] | None, str, str | None]:
    """返回 ``(frontmatter, body, error)``。无 frontmatter 时 frontmatter 为 ``None``。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if not lines or lines[0].strip() not in (_YAML_DELIMITER, _TOML_DELIMITER):
        return None, normalized, None
    delimiter = lines[0].strip()
    end = next((index for index in range(1, len(lines)) if lines[index].strip() == delimiter), None)
    if end is None:
        return None, normalized, f"frontmatter 缺少结束的 {delimiter}"
    raw = "\n".join(lines[1:end])
    body = "\n".join(lines[end + 1 :]).strip()
    try:
        if delimiter == _TOML_DELIMITER:
            loaded: object = tomllib.loads(raw)
        else:
            loaded = yaml.safe_load(raw)
    except (tomllib.TOMLDecodeError, yaml.YAMLError) as exc:
        return None, body, f"frontmatter 解析失败：{exc}"
    if loaded is None:
        return cast("Mapping[str, JsonValue]", {}), body, None
    if not isinstance(loaded, dict):
        return None, body, "frontmatter 必须是一个映射"
    parsed = cast("dict[str, JsonValue]", loaded)
    return parsed, body, None


def parse_skill_document(
    text: str,
    *,
    source: SkillSource,
    path: str,
    known_tools: Sequence[str] | None = None,
) -> tuple[SkillDocument | None, tuple[SkillDiagnostic, ...]]:
    """解析一份 SKILL.md：坏文件返回 ``(None, 诊断)``，不抛异常到调用方。"""
    frontmatter, body, error = _extract_frontmatter(text)
    if error is not None:
        return None, (SkillDiagnostic("warning", error, path),)
    if frontmatter is None:
        return None, ()

    raw_description = frontmatter.get("description")
    if not isinstance(raw_description, str) or not raw_description.strip():
        return None, (SkillDiagnostic("warning", "缺少非空的 description", path),)
    description = raw_description.strip()

    raw_name = frontmatter.get("name")
    if raw_name is not None and not isinstance(raw_name, str):
        return None, (SkillDiagnostic("warning", "name 必须是字符串", path),)
    name = (raw_name or Path(path).parent.name).strip()
    if not _NAME_PATTERN.fullmatch(name):
        return None, (
            SkillDiagnostic(
                "warning", f"name 只能是小写字母、数字、下划线与连字符：{name!r}", path
            ),
        )

    raw_disabled = frontmatter.get("disable-model-invocation", False)
    if not isinstance(raw_disabled, bool):
        return None, (SkillDiagnostic("warning", "disable-model-invocation 必须是布尔值", path),)

    raw_user_invocable = frontmatter.get("user-invocable", True)
    if not isinstance(raw_user_invocable, bool):
        return None, (SkillDiagnostic("warning", "user-invocable 必须是布尔值", path),)
    if raw_disabled and not raw_user_invocable:
        return None, (
            SkillDiagnostic(
                "warning",
                "disable-model-invocation 与 user-invocable: false 同时生效，"
                "模型与用户都无法调用这份技能",
                path,
            ),
        )

    # ``argument-hint: [pr-number]`` 在 YAML 里是一个列表，作者的本意是显示方括号提示；
    # 两种写法都接受，列表按原样拼回 ``[a, b]``。
    raw_hint = frontmatter.get("argument-hint")
    argument_hint: str | None = None
    if isinstance(raw_hint, str):
        argument_hint = raw_hint.strip() or None
    elif isinstance(raw_hint, list):
        hint_items = [item for item in raw_hint if isinstance(item, str)]
        if len(hint_items) != len(raw_hint):
            return None, (
                SkillDiagnostic("warning", "argument-hint 必须是字符串或字符串数组", path),
            )
        cleaned = [item.strip() for item in hint_items if item.strip()]
        argument_hint = f"[{', '.join(cleaned)}]" if cleaned else None
    elif raw_hint is not None:
        return None, (SkillDiagnostic("warning", "argument-hint 必须是字符串或字符串数组", path),)

    raw_tools: JsonValue | None = frontmatter.get("allowed-tools")
    tool_names: list[str] = []
    if isinstance(raw_tools, str):
        tool_names = [item.strip() for item in raw_tools.split(",") if item.strip()]
    elif isinstance(raw_tools, list):
        if not all(isinstance(item, str) and item.strip() for item in raw_tools):
            return None, (SkillDiagnostic("warning", "allowed-tools 必须是工具名字符串数组", path),)
        tool_names = [item.strip() for item in raw_tools if isinstance(item, str)]
    elif raw_tools is not None:
        return None, (SkillDiagnostic("warning", "allowed-tools 必须是工具名字符串数组", path),)
    allowed_tools = tuple(dict.fromkeys(tool_names))
    if known_tools is not None:
        unknown = [tool for tool in allowed_tools if tool not in known_tools]
        if unknown:
            return None, (
                SkillDiagnostic("warning", f"声明了未知工具：{', '.join(unknown)}", path),
            )

    permission: PermissionMode | None = None
    raw_permission = frontmatter.get("permission")
    if raw_permission is not None:
        if not isinstance(raw_permission, str) or raw_permission not in PERMISSION_MODES:
            return None, (
                SkillDiagnostic(
                    "warning",
                    f"permission 只支持 {', '.join(PERMISSION_MODES)}",
                    path,
                ),
            )
        permission = as_permission_mode(raw_permission, where=path)

    doc = SkillDocument(
        name=name,
        description=description,
        file_path=str(Path(path).resolve()),
        base_dir=str(Path(path).parent.resolve()),
        source=source,
        disable_model_invocation=raw_disabled,
        allowed_tools=allowed_tools,
        permission=permission,
        body=body,
        user_invocable=raw_user_invocable,
        argument_hint=argument_hint,
    )
    return doc, ()


def _digest(entries: Sequence[SkillDocument]) -> str:
    """按路径、正文与影响清单的元数据算哈希。

    两个调用方向开关与参数提示都会改变用户看到的清单或补全，因此必须进哈希：
    只改 ``disable-model-invocation`` 而不改正文，清单内容同样变了。
    """
    payload = [
        [
            doc.file_path,
            doc.body,
            doc.description,
            doc.source,
            doc.name,
            doc.disable_model_invocation,
            doc.user_invocable,
            doc.argument_hint,
            list(doc.allowed_tools),
            doc.permission,
        ]
        for doc in sorted(entries, key=lambda item: item.file_path)
    ]
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class SkillsLoader:
    """一份可刷新的技能快照。构造时扫一次，每次 ``refresh`` 再扫并比较哈希。"""

    def __init__(
        self,
        *,
        cwd: str | Path,
        agent_dir: str | Path,
        known_tools: Sequence[str] | None = None,
    ) -> None:
        self._cwd = Path(cwd).expanduser().resolve()
        self._agent_dir = Path(agent_dir).expanduser().resolve()
        self._known_tools = None if known_tools is None else tuple(known_tools)
        raw = self._load()
        self._docs = raw[0]
        self._diagnostics = raw[1]
        self._digest = raw[2]

    def _load(self) -> tuple[tuple[SkillDocument, ...], tuple[SkillDiagnostic, ...], str]:
        # 全局用户级技能只在配置根下这一处（默认 ~/.braid/skills）。
        ordered: tuple[tuple[Path, SkillSource], ...] = (
            (self._agent_dir / USER_SKILLS_DIRNAME, "user"),
            (self._cwd / CLAUDE_SKILLS_DIRNAME, "claude"),
            (self._cwd / PROJECT_SKILLS_DIRNAME, "project"),
        )
        all_diagnostics: list[SkillDiagnostic] = []
        by_name: dict[str, SkillDocument] = {}
        collisions: list[SkillDiagnostic] = []
        for directory, source in ordered:
            for path, doc in _scan_dir_with_diagnostics(
                directory, source, self._known_tools, all_diagnostics
            ):
                if doc.name in by_name:
                    loser = by_name[doc.name]
                    collisions.append(
                        SkillDiagnostic(
                            "collision",
                            f"技能名 {doc.name!r} 冲突：{source} 覆盖 {loser.source}",
                            path=str(path),
                            winner_path=doc.file_path,
                        )
                    )
                by_name[doc.name] = doc
        documents = tuple(by_name[name] for name in sorted(by_name))
        return (
            documents,
            tuple([*all_diagnostics, *collisions]),
            _digest(documents),
        )

    def refresh(self) -> bool:
        """重读磁盘；快照变化时更新并返回 ``True``。"""
        documents, diagnostics, digest = self._load()
        if digest == self._digest:
            return False
        self._docs = documents
        self._diagnostics = diagnostics
        self._digest = digest
        return True

    @property
    def documents(self) -> tuple[SkillDocument, ...]:
        return self._docs

    @property
    def diagnostics(self) -> tuple[SkillDiagnostic, ...]:
        return self._diagnostics

    @property
    def digest(self) -> str:
        return self._digest

    def prompt_skills(self) -> tuple[Skill, ...]:
        """模型可见的清单项：``disable-model-invocation`` 的只在 ``documents`` 里。"""
        return tuple(
            doc.to_prompt_skill() for doc in self._docs if not doc.disable_model_invocation
        )

    def find(self, name: str) -> SkillDocument | None:
        for doc in self._docs:
            if doc.name == name:
                return doc
        return None


def _scan_dir_with_diagnostics(
    directory: Path,
    source: SkillSource,
    known_tools: Sequence[str] | None,
    diagnostics: list[SkillDiagnostic],
) -> list[tuple[Path, SkillDocument]]:
    found: list[tuple[Path, SkillDocument]] = []
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob(f"*/{SKILL_FILENAME}")):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        doc, issues = parse_skill_document(
            text, source=source, path=str(path), known_tools=known_tools
        )
        diagnostics.extend(issues)
        if doc is not None:
            found.append((path, doc))
    return found


def check_skill_access(
    doc: SkillDocument,
    engine: PermissionEngine | None,
    *,
    cwd: str,
) -> SkillAccess:
    """加载前的权限预检：用规则的纯判定，不发起交互批准。"""
    if not doc.allowed_tools and doc.permission is None:
        return SkillAccess(allowed=True, reason="技能未声明工具或权限要求")

    if engine is None:
        return SkillAccess(
            allowed=False,
            reason="技能声明了工具或权限要求，但本次运行没有装配权限引擎",
            denied_tools=doc.allowed_tools,
        )

    settings: PermissionSettings = engine.settings
    if (
        doc.permission is not None
        and clamp_permission_mode(settings.mode, doc.permission) != doc.permission
    ):
        return SkillAccess(
            allowed=False,
            reason=f"技能要求 {doc.permission} 模式，当前为 {settings.mode}",
            denied_tools=doc.allowed_tools,
        )

    denied: list[str] = []
    for tool in doc.allowed_tools:
        request = build_request(tool, f"skill:{doc.name}", {}, cwd)
        verdict = evaluate_rules(settings, request)
        if verdict.action == "deny":
            denied.append(tool)
    if denied:
        return SkillAccess(
            allowed=False,
            reason=f"技能声明的工具被当前规则拒绝：{', '.join(denied)}",
            denied_tools=tuple(denied),
        )
    return SkillAccess(allowed=True, reason="技能声明的工具与权限均已满足")


SKILL_PARAMETERS: dict[str, JsonValue] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "description": "Name of the skill whose full instructions to load",
        }
    },
    "required": ["name"],
    "additionalProperties": False,
}


def create_skill_tool(
    loader: SkillsLoader,
    engine: PermissionEngine | None,
    *,
    cwd: str,
) -> AgentTool:
    """按名字加载技能正文的工具。正文进上下文，元数据不重复渲染。"""

    async def execute(
        tool_call_id: str,
        args: dict[str, JsonValue],
        signal: CancelToken | None,
        on_update: object,
    ) -> AgentToolResult:
        del tool_call_id, on_update
        name = string_arg(args, "name")
        if signal is not None and signal.cancelled:
            return AgentToolResult(content=[TextContent(text="Operation aborted")], is_error=True)
        doc = loader.find(name)
        if doc is None:
            return AgentToolResult(
                content=[TextContent(text=f"Skill {name!r} not found. Use /skills to list them.")],
                details={"name": name},
                is_error=True,
            )
        if doc.disable_model_invocation:
            return AgentToolResult(
                content=[
                    TextContent(
                        text=(
                            f"Skill {name!r} is marked disable-model-invocation and can only be "
                            "loaded explicitly by the user with /skill."
                        )
                    )
                ],
                details={"name": name},
                is_error=True,
            )
        access = check_skill_access(doc, engine, cwd=cwd)
        if not access.allowed:
            return AgentToolResult(
                content=[TextContent(text=f"Skill {name!r} refused: {access.reason}")],
                details={"name": name, "denied_tools": list(access.denied_tools)},
                is_error=True,
            )
        truncation = truncate_head(
            doc.body, max_lines=DEFAULT_MAX_LINES, max_bytes=DEFAULT_MAX_BYTES
        )
        # 技能目录必须进结果正文：正文里的相对路径要以它为基准，details 只有界面看得到。
        header = (
            f"Skill: {doc.name}\n"
            f"Base directory: {doc.base_dir}\n"
            "Relative paths in this skill resolve against that directory; read the files a "
            "step tells you to read when you reach it.\n\n"
        )
        text = header + truncation.content
        if truncation.truncated:
            text += f"\n\n[Skill body truncated; read {doc.file_path} for the full text.]"
        return AgentToolResult(
            content=[TextContent(text=text)],
            details={
                "name": name,
                "path": doc.file_path,
                "base_dir": doc.base_dir,
                "allowed_tools": list(doc.allowed_tools),
            },
        )

    return AgentTool(
        name="skill",
        label="skill",
        description=(
            "Load the full instructions of a named skill into context, together with the "
            "skill's base directory so its bundled files can be read on demand. Use "
            "/skills to see which skills are available and when each applies."
        ),
        parameters=SKILL_PARAMETERS,
        execute=execute,
    )


__all__ = [
    "CLAUDE_SKILLS_DIRNAME",
    "PROJECT_SKILLS_DIRNAME",
    "USER_SKILLS_DIRNAME",
    "SkillAccess",
    "SkillDiagnostic",
    "SkillDocument",
    "SkillsLoader",
    "check_skill_access",
    "create_skill_tool",
    "parse_skill_document",
]
