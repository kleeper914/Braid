"""提示词组装：分节构建、上下文文件发现、分节差分。

这一层只做**文本**：把工具、规则、项目说明拼成有条目的分节，并算出差量。
它不碰转录、不碰请求参数——"把分节写进一条系统消息"是 Agent Loop 的事
（``braid_agent.loop.declare_tool_changes`` 管工具那一半，``PromptBuilder``
管分节那一半）。
"""

from __future__ import annotations

from braid_coding_agent.prompt.context_files import (
    CONTEXT_FILE_CANDIDATES,
    DEFAULT_MAX_TOTAL_CHARS,
    ContextFile,
    InstructionFileError,
    apply_budget,
    load_context_file_from_dir,
    load_instruction_files,
    load_project_context_files,
    strip_bom,
)
from braid_coding_agent.prompt.project_context import ContextSnapshot, ProjectContext
from braid_coding_agent.prompt.system_prompt import (
    DEFAULT_PREAMBLE,
    DEFAULT_SELECTED_TOOLS,
    PromptDocs,
    Skill,
    build_system_prompt,
    build_system_prompt_sections,
    diff_system_prompt_sections,
    format_skills_for_prompt,
    validate_section_names,
)

__all__ = [
    "CONTEXT_FILE_CANDIDATES",
    "DEFAULT_MAX_TOTAL_CHARS",
    "DEFAULT_PREAMBLE",
    "DEFAULT_SELECTED_TOOLS",
    "ContextFile",
    "ContextSnapshot",
    "InstructionFileError",
    "ProjectContext",
    "PromptDocs",
    "Skill",
    "apply_budget",
    "build_system_prompt",
    "build_system_prompt_sections",
    "diff_system_prompt_sections",
    "format_skills_for_prompt",
    "load_context_file_from_dir",
    "load_instruction_files",
    "load_project_context_files",
    "strip_bom",
    "validate_section_names",
]
