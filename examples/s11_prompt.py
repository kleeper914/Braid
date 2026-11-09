"""把系统提示词拆成分节，再演示工具装载的变化怎么"告知"模型。

    uv run python examples/s11_prompt.py
    uv run python examples/s11_prompt.py --cwd /path/to/project --tools read,bash

不联网、不需要 API Key。演示的内容：

1. **分节**：``preamble`` / ``tools`` / ``rules`` / ``project_context`` / ``cwd``
   各自长什么样，标签加在哪里；
2. **上下文文件**：从 ``cwd`` 沿父目录链找 ``AGENTS.md``/``CLAUDE.md``，越近越靠后；
3. **分节差分**：``cwd`` 变了只发一条 "``{cwd: 新文本}``" 的补丁，不是整段重发；
4. **工具装载**：把可执行集合从 ``[read, bash]`` 换成 ``[read, edit]``，
   差异变成一条带 ``toolsAdded``/``toolsRemoved`` 的系统消息；重放转录后得到的
   工具集恰好等于新的可执行集合。

第 4 步是要点：模型能调用什么由**转录里的系统消息**声明，所以"换工具"必须
写成消息，而不是改一下请求参数。
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile

from braid_agent.tools import tool_declaration
from braid_ai import SystemMessage, get_current_tools, get_tool_state_changes, message_to_wire
from braid_ai.transcript import get_current_system_text
from braid_ai.types import Tool
from braid_coding_agent.prompt import (
    ContextFile,
    build_system_prompt_sections,
    diff_system_prompt_sections,
    load_project_context_files,
)
from braid_coding_agent.tools import (
    ENCODING_TOOL_NAMES,
    PROMPT_GUIDELINES,
    PROMPT_SNIPPETS,
    ToolOutputStore,
    create_encoding_tools,
)

#: 本演示只用工具声明，不执行 ``bash``；输出目录取一个固定路径，一个文件都不会产生。
OUTPUT_STORE = ToolOutputStore(os.path.join(tempfile.gettempdir(), "braid-s11-declarations"))

SECTION_ORDER_NOTE = {
    "preamble": "开场白：唯一不带标签的节",
    "tools": "工具清单：只列有一行介绍的工具",
    "rules": "规则：工具贡献的条目 + 两条固定条目，去重保序",
    "docs": "自身文档的位置（本演示不传路径，因此不出现）",
    "addendum": "用户追加的文本",
    "project_context": "项目说明文件，按 全局 → 外层 → cwd 排列",
    "skills": "技能清单（本演示没有技能，因此不出现）",
    "cwd": "工作目录，反斜杠统一成 /",
}


def show_sections(cwd: str, tools: list[str]) -> tuple[dict[str, str], list[ContextFile]]:
    context_files = load_project_context_files(cwd)
    sections = build_system_prompt_sections(
        cwd=cwd,
        selected_tools=tools,
        tool_snippets=PROMPT_SNIPPETS,
        tool_guidelines=PROMPT_GUIDELINES,
        context_files=context_files,
        append_system_prompt="回答末尾不要加客套话。",
    )

    print(f"\n== 1. 分节（cwd={cwd}，tools={','.join(tools)}）")
    print(f"   找到 {len(context_files)} 份上下文文件")
    for item in context_files:
        print(f"     - {item.path}（{len(item.content)} 字符）")
    for name, text in sections.items():
        print(f"\n   [{name}] {SECTION_ORDER_NOTE.get(name, '')}")
        for line in text.splitlines():
            print(f"     | {line}")
    return sections, context_files


def show_diff(
    sections: dict[str, str], other_cwd: str, tools: list[str], context_files: list[ContextFile]
) -> None:
    current = build_system_prompt_sections(
        cwd=other_cwd,
        selected_tools=tools,
        tool_snippets=PROMPT_SNIPPETS,
        tool_guidelines=PROMPT_GUIDELINES,
        context_files=context_files,
        append_system_prompt="回答末尾不要加客套话。",
    )
    patch = diff_system_prompt_sections(sections, current)

    print(f"\n== 2. 分节差分（cwd 从 {sections['cwd'].splitlines()[1]} 变成 {other_cwd}）")
    if patch is None:
        print("   没有差异，不需要发系统消息")
        return
    for name, text in patch.items():
        if text is None:
            print(f"   {name}: 删除")
        else:
            first = text.splitlines()[0]
            print(f"   {name}: {first} …")
    print("   只有这一节进补丁，其余分节不需要重发。")


def show_loadout(tools_before: list[str], tools_after: list[str]) -> None:
    """把可执行集合的变化变成一条系统消息，再重放验证它确实生效。"""
    print("\n== 3. 工具装载：可执行集合变了，怎么告诉模型")
    print(f"   之前可执行：{tools_before}")
    print(f"   之后可执行：{tools_after}")

    def declarations(names: list[str]) -> list[Tool]:
        # 这里只用声明（名字/描述/schema），执行函数与本次演示无关。
        by_name = {
            tool.name: tool for tool in create_encoding_tools(".", output_store=OUTPUT_STORE)
        }
        return [tool_declaration(by_name[name]) for name in names]

    transcript: list[object] = [
        SystemMessage(timestamp=0, content="你是编码助手。", tools_added=declarations(tools_before))
    ]
    changes = get_tool_state_changes(declarations(tools_before), declarations(tools_after))
    print(f"   toolsAdded  : {[tool.name for tool in changes.tools_added]}")
    print(f"   toolsRemoved: {[item.name for item in changes.tools_removed]}")

    patch = SystemMessage(
        timestamp=1,
        content="",
        tools_added=changes.tools_added or None,
        tools_removed=changes.tools_removed or None,
    )
    print("   写进转录的系统消息：")
    print("     " + json.dumps(message_to_wire(patch), ensure_ascii=False))

    transcript.append(patch)
    replayed = [tool.name for tool in get_current_tools(transcript)]  # type: ignore[arg-type]
    print(f"   重放后的工具集：{replayed}")
    assert replayed == tools_after, replayed

    # 工具声明与提示词正文是两条线：``tools`` 节负责"这里的工具是干什么的"，
    # 系统消息的 ``toolsAdded`` 负责"现在能调用哪些"。请求体的 ``tools`` 数组
    # 取自后者（见 openai_compat 的 build_*_request）。
    prompt = get_current_system_text(transcript)  # type: ignore[arg-type]
    print(f"   提示词正文 {len(prompt)} 字符；工具声明独立于正文，共 {len(replayed)} 个")


def main() -> int:
    parser = argparse.ArgumentParser(description="系统提示词与工具装载演示")
    parser.add_argument("--cwd", default=".", help="工作目录（默认当前目录）")
    parser.add_argument(
        "--tools",
        default=",".join(ENCODING_TOOL_NAMES),
        help="逗号分隔的工具名（默认全部七个编码工具）",
    )
    args = parser.parse_args()

    tools = [name.strip() for name in args.tools.split(",") if name.strip()]
    unknown = [name for name in tools if name not in PROMPT_SNIPPETS]
    if unknown:
        parser.error(f"未知工具：{', '.join(unknown)}")

    cwd = os.path.abspath(args.cwd)
    sections, context_files = show_sections(cwd, tools)
    show_diff(sections, f"{cwd}/sub", tools, context_files)
    show_loadout(["read", "bash"], ["read", "edit"])
    print("\n完成。以上全部为离线执行，没有网络请求。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
