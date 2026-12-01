"""Skills：把重复工作流写成一份带 frontmatter 的 Markdown，模型按需读取正文。

三层分工：

- :mod:`.loader` 负责发现（项目 / 全局 / Claude 兼容三类目录）、解析 frontmatter、
  同名冲突裁决与文件变化刷新；
- 渲染复用 :func:`braid_coding_agent.prompt.format_skills_for_prompt`：清单（名字、
  说明、路径）进系统提示词的 ``skills`` 分节，**正文不进提示词**；
- :func:`create_skill_tool` 提供按名字加载正文的可取消工具，加载时经权限引擎检查。

这里刻意不在 ``__init__`` 里做发现：加载要读磁盘，是装配期动作，且需要 ``cwd``
与 ``agent_dir`` 两个参数。导入包本身应当零 I/O。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from braid_coding_agent.skills.loader import (
        CLAUDE_SKILLS_DIRNAME,
        PROJECT_SKILLS_DIRNAME,
        USER_SKILLS_DIRNAME,
        SkillAccess,
        SkillDiagnostic,
        SkillDocument,
        SkillsLoader,
        check_skill_access,
        create_skill_tool,
        parse_skill_document,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "CLAUDE_SKILLS_DIRNAME": "braid_coding_agent.skills.loader",
    "PROJECT_SKILLS_DIRNAME": "braid_coding_agent.skills.loader",
    "USER_SKILLS_DIRNAME": "braid_coding_agent.skills.loader",
    "SkillAccess": "braid_coding_agent.skills.loader",
    "SkillDiagnostic": "braid_coding_agent.skills.loader",
    "SkillDocument": "braid_coding_agent.skills.loader",
    "SkillsLoader": "braid_coding_agent.skills.loader",
    "check_skill_access": "braid_coding_agent.skills.loader",
    "create_skill_tool": "braid_coding_agent.skills.loader",
    "parse_skill_document": "braid_coding_agent.skills.loader",
}


def __getattr__(name: str) -> object:
    """按需导入导出名。"""
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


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
