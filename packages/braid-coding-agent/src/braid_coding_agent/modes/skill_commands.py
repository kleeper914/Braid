"""技能与斜杠命令之间的桥：把技能注册成 ``/<技能名>``，并给出补全候选。

注册表只有一份，三种用途共用：

- 解析：:func:`skill_specs` 的结果并进 ``parse_slash_command`` 的扩展表；
- 补全：:func:`skill_completions` 让 ``/`` 后的列表出现技能名与说明；
- 展示：``/skills`` 用同一份文档快照，用户看到的清单与可调用的入口一致。

**内建命令优先**。技能名与内建命令或扩展命令同名时，不作为斜杠入口暴露：遮住
``/help``、``/quit`` 这类出口会让用户失去自救手段。冲突不静默，由调用方报一条
诊断（:func:`conflicting_skill_names`），``skill`` 工具仍按名字加载该技能。

``user-invocable: false`` 的技能不进这张表，与 ``disable-model-invocation`` 互为
反向开关：前者挡住用户侧入口，后者挡住模型侧入口。
"""

from __future__ import annotations

from collections.abc import Collection

from braid_coding_agent.modes.repl_commands import (
    BUILTIN_COMMAND_NAMES,
    CommandSpec,
    CompletionCandidate,
)
from braid_coding_agent.skills.loader import SkillDocument, SkillsLoader

__all__ = [
    "conflicting_skill_names",
    "skill_completions",
    "skill_specs",
    "slash_usage",
    "user_invocable_skills",
]


def slash_usage(doc: SkillDocument) -> str:
    """命令用法行：``/名字`` 后面跟 frontmatter 给的参数提示。"""
    return f"/{doc.name}" + (f" {doc.argument_hint}" if doc.argument_hint else "")


def user_invocable_skills(
    loader: SkillsLoader | None,
    reserved: Collection[str] = BUILTIN_COMMAND_NAMES,
) -> tuple[SkillDocument, ...]:
    """用户能直接在 ``/`` 后调用的技能，按名字排序。"""
    if loader is None:
        return ()
    return tuple(doc for doc in loader.documents if doc.user_invocable and doc.name not in reserved)


def conflicting_skill_names(
    loader: SkillsLoader | None,
    reserved: Collection[str] = BUILTIN_COMMAND_NAMES,
) -> tuple[str, ...]:
    """用户可调用、但名字已被命令占用的技能。调用方据此报一条诊断。"""
    if loader is None:
        return ()
    return tuple(
        doc.name for doc in loader.documents if doc.user_invocable and doc.name in reserved
    )


def skill_specs(
    loader: SkillsLoader | None,
    reserved: Collection[str] = BUILTIN_COMMAND_NAMES,
) -> dict[str, CommandSpec]:
    """技能的命令表：名字 → 元信息，直接喂给 ``parse_slash_command`` 的扩展表。"""
    return {
        doc.name: CommandSpec(
            name=doc.name,
            usage=slash_usage(doc),
            summary=doc.description,
            takes_args=True,
        )
        for doc in user_invocable_skills(loader, reserved)
    }


def skill_completions(
    loader: SkillsLoader | None,
    reserved: Collection[str] = BUILTIN_COMMAND_NAMES,
) -> tuple[CompletionCandidate, ...]:
    """补全候选：插入文本是 ``/名字``，说明用 description，用法行带参数提示。"""
    return tuple(
        CompletionCandidate(insert=f"/{doc.name}", summary=doc.description, hint=slash_usage(doc))
        for doc in user_invocable_skills(loader, reserved)
    )
