"""压缩与分支摘要共用的工具（对应上游 ``compaction/utils.ts``）。

三块内容，全是**纯函数**：

1. **文件操作跟踪**：从工具调用里收集 read/write/edit 过哪些路径。摘要末尾
   附上这两张清单，模型接续工作时才知道"哪些文件的状态是已知的"。
   跟踪是**累积的**：本次压缩继承上一次压缩的清单（``details`` 里的
   ``readFiles``/``modifiedFiles``），再把新摘要区间里的操作并进去。
2. **会话序列化**：把对话压成带 ``[User]:`` / ``[Assistant]:`` 前缀的纯文本，
   外面包一层 ``<conversation>`` 标签送给摘要请求。目的是让摘要模型把它当
   **材料**读，当对话**续写**——序列化后的文本没有对话轮次结构，模型没法
   接着编。
3. **摘要系统提示词**：与主对话完全无关的一句话人设，禁止续写。

两个刻意的省略（与上游一致）：thinking 块不进摘要输入——它常常不在模型的
真实上下文里（签名对不上就会被 Provider 丢弃），放进去只会让摘要请求比被
摘要的上下文还大；工具结果截到 2000 字符——``read``/``bash`` 的输出是上下文
膨胀的主力，但摘要只需要"发生了什么"，不需要完整输出。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Final

from pi_ai.types import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from pi_ai.wire import content_text
from pi_coding_agent.session.entries import ProjectedMessage

__all__ = [
    "SUMMARIZATION_SYSTEM_PROMPT",
    "TOOL_RESULT_MAX_CHARS",
    "FileOperations",
    "compute_file_lists",
    "create_file_ops",
    "extract_file_ops_from_message",
    "format_file_operations",
    "serialize_conversation",
    "truncate_for_summary",
]

#: 摘要请求的系统提示词。逐字对齐上游 ``SUMMARIZATION_SYSTEM_PROMPT``。
SUMMARIZATION_SYSTEM_PROMPT: Final[str] = (
    "You are a context summarization assistant. Your task is to read a conversation "
    "between a user and an AI assistant, then produce a structured summary following "
    "the exact format specified.\n\n"
    "Do NOT continue the conversation. Do NOT respond to any questions in the "
    "conversation. ONLY output the structured summary."
)

#: 序列化时单个工具结果保留的最大字符数。
TOOL_RESULT_MAX_CHARS: Final[int] = 2000


# ------------------------------------------------------------------ 文件操作跟踪


@dataclass(slots=True)
class FileOperations:
    """一次压缩覆盖区间内的文件操作集合。

    ``written``（write 工具）与 ``edited``（edit 工具）分开记，最后合并成
    "修改过"；``read`` 减去修改过的才是"只读过"。排序在 :func:`compute_file_lists`
    统一做，集合本身只负责去重。
    """

    read: set[str] = field(default_factory=set[str])
    written: set[str] = field(default_factory=set[str])
    edited: set[str] = field(default_factory=set[str])


def create_file_ops() -> FileOperations:
    """空的操作集合。上游 ``createFileOps`` 的直译，给扩展 API 留的入口。"""
    return FileOperations()


def extract_file_ops_from_message(message: ProjectedMessage, file_ops: FileOperations) -> None:
    """从一条消息里收集文件操作。只认助手消息里的 read/write/edit 工具调用。

    其他工具、其他角色直接跳过：路径参数名对不上的工具（比如 grep 的
    ``pattern``）记进来只会污染清单。工具结果里的嵌套调用（codemode 记录）
    属于"保留但未建模"字段，不参与收集。
    """
    if not isinstance(message, AssistantMessage):
        return
    for block in message.content:
        if not isinstance(block, ToolCall):
            continue
        path = block.arguments.get("path")
        if not isinstance(path, str):
            continue
        if block.name == "read":
            file_ops.read.add(path)
        elif block.name == "write":
            file_ops.written.add(path)
        elif block.name == "edit":
            file_ops.edited.add(path)


def compute_file_lists(file_ops: FileOperations) -> tuple[list[str], list[str]]:
    """归并出 ``(只读过的文件, 修改过的文件)``，各自排序。

    一个文件先被 read 后被 edit，应归入"修改过"——读的状态已经被改动覆盖，
    摘要说它"只读过"会误导接续的模型。
    """
    modified = file_ops.edited | file_ops.written
    read_only = sorted(path for path in file_ops.read if path not in modified)
    return read_only, sorted(modified)


def format_file_operations(read_files: list[str], modified_files: list[str]) -> str:
    """把两张清单格式化成摘要末尾的 XML 段。两张都空时返回空串（不加空标签）。"""
    sections: list[str] = []
    if read_files:
        sections.append("<read-files>\n" + "\n".join(read_files) + "\n</read-files>")
    if modified_files:
        sections.append("<modified-files>\n" + "\n".join(modified_files) + "\n</modified-files>")
    if not sections:
        return ""
    return "\n\n" + "\n\n".join(sections)


# ------------------------------------------------------------------ 会话序列化


def truncate_for_summary(text: str, max_chars: int) -> str:
    """截断到 ``max_chars`` 并注明截掉了多少。保留开头：工具输出的开头通常是
    命令回显与首屏结果，尾部才是截断提示该出现的地方。"""
    if len(text) <= max_chars:
        return text
    truncated = len(text) - max_chars
    return f"{text[:max_chars]}\n\n[... {truncated} more characters truncated]"


def _json(value: object) -> str:
    """与上游 ``JSON.stringify`` 同形的紧凑 JSON（不转义非 ASCII）。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def serialize_conversation(messages: list[Message]) -> str:
    """把 LLM 消息序列化成带角色前缀的纯文本。

    入参必须先过 :func:`pi_coding_agent.messages.convert_to_llm`：这里只认四种
    LLM 角色，custom/摘要等自定义角色的展开规则不在本函数。前缀写法与上游
    逐字一致，黄金测试以它为准。
    """
    parts: list[str] = []
    for message in messages:
        match message:
            case UserMessage():
                text = content_text(message.content, "")
                if text:
                    parts.append(f"[User]: {text}")
            case AssistantMessage():
                tool_calls: list[str] = []
                for block in message.content:
                    if isinstance(block, ToolCall):
                        args_text = ", ".join(
                            f"{key}={_json(item)}" for key, item in block.arguments.items()
                        )
                        tool_calls.append(f"{block.name}({args_text})")
                if any(isinstance(block, TextContent) for block in message.content):
                    parts.append(f"[Assistant]: {content_text(message.content)}")
                if tool_calls:
                    parts.append("[Assistant tool calls]: " + "; ".join(tool_calls))
            case ToolResultMessage():
                text = content_text(message.content, "")
                if text:
                    parts.append(
                        f"[Tool result]: {truncate_for_summary(text, TOOL_RESULT_MAX_CHARS)}"
                    )
            case _:
                continue
    return "\n\n".join(parts)
