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
