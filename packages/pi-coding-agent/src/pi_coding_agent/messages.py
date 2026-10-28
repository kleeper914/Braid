"""编码层的转录投影：把非 LLM 角色的消息折成模型能读的 user 消息。

对应上游 ``pi/packages/coding-agent/src/core/messages.ts`` 的 ``convertToLlm``（全文 196 行
的实质部分）。这一层存在的理由，是 :mod:`pi_agent.types` 把"转录"与"模型输入"分开：

- 转录里的 ``AgentMessage`` 允许自定义角色（``custom`` / ``branchSummary`` /
  ``compactionSummary``），它们带着扩展自己的语义；
- 模型只认四种角色（system / user / assistant / toolResult）；
- 两者之间的唯一通道是 ``convert_to_llm``。

## 三类自定义消息各自怎么折

- ``custom`` → 原样的 user 消息，内容与时间戳都保留。它是"参与上下文但不是对话"的
  消息，扩展注入的正是模型要读的话。
- ``branchSummary`` → 带 ``<summary>`` 包裹的 user 消息。模型要知道"上面那段是被
  放弃的分支"，否则会把摘要当成用户说过的话。
- ``compactionSummary`` → 带 ``<summary>`` 包裹的 user 消息。同上，但要换引导语：
  读的人（模型）正在看被替换掉的历史。

包裹文本不是装饰。摘要本身是模型生成的普通句子，不加边界它就和真实的用户发言混在
一起：模型无法判断"这段是历史概括"还是"用户刚说的要求"，压缩之后往往会去执行摘要里
提到的旧任务。

## 为什么要复制一层，而不是就地改 role

``SessionManager`` 里的条目是**事实**，投影是**视图**。把 ``custom`` 就地改成 user 会写
回会话文件，下次恢复时那条消息的来历就消失了（它再也回不到 ``custom``）。
:func:`convert_to_llm` 每次都新建消息，原始对象不动。

## 与上游的差异

``bashExecution``（``!`` 命令的产物）没有建模：它属于 S16 的 REPL，当前没有生产者。
未知角色直接丢弃——这是唯一安全的选择，因为转录里可能出现未来版本写入的角色，
而"猜一个转换方式"会让模型读到一段语义错误的上下文（与 :mod:`pi_agent.agent` 的
``default_convert_to_llm`` 同一策略）。
"""

from __future__ import annotations

from collections.abc import Sequence

from pi_agent.types import AgentMessage
from pi_ai.types import (
    AssistantMessage,
    ImageContent,
    Message,
    SystemMessage,
    TextContent,
    ToolResultMessage,
    UserMessage,
)
from pi_coding_agent.session.entries import (
    BranchSummaryMessage,
    CompactionSummaryMessage,
    CustomMessage,
    ProjectedMessage,
    TextImageContent,
)

#: 压缩摘要的引导语。上游逐字如此，改一个字都会让模型对"这是历史"的判断变弱。
COMPACTION_SUMMARY_PREFIX = (
    "The conversation history before this point was compacted into the following summary:\n\n"
    "<summary>\n"
)
COMPACTION_SUMMARY_SUFFIX = "\n</summary>"

#: 分支摘要的引导语。与压缩摘要分开写，因为它们描述的是两件事：
#: 一段历史被概括了，与一条分支被放弃了。
BRANCH_SUMMARY_PREFIX = (
    "The following is a summary of a branch that this conversation came back from:\n\n<summary>\n"
)
BRANCH_SUMMARY_SUFFIX = "</summary>"

#: 有明确转换规则的七种消息。顺序即类型判断顺序，子类关系不存在，顺序不影响语义。
_PROJECTED_TYPES = (
    SystemMessage,
    UserMessage,
    AssistantMessage,
    ToolResultMessage,
    CustomMessage,
    BranchSummaryMessage,
    CompactionSummaryMessage,
)


def convert_to_llm(messages: Sequence[AgentMessage]) -> list[Message]:
    """转录 → 模型输入。未知角色被丢弃，四种 LLM 角色原样通过。

    这是 :class:`pi_agent.types.ConvertToLlm` 的编码层实现，交给
    ``Agent(convert_to_llm=...)`` 使用。纯函数：不读时间、不改入参。
    """
    converted: list[Message] = []
    for message in messages:
        projected = _as_projected(message)
        if projected is None:
            continue
        match projected:
            case CustomMessage():
                converted.append(_to_user(projected.content, projected.timestamp))
            case BranchSummaryMessage():
                converted.append(
                    _text_to_user(
                        f"{BRANCH_SUMMARY_PREFIX}{projected.summary}{BRANCH_SUMMARY_SUFFIX}",
                        projected.timestamp,
                    )
                )
            case CompactionSummaryMessage():
                converted.append(
                    _text_to_user(
                        f"{COMPACTION_SUMMARY_PREFIX}{projected.summary}{COMPACTION_SUMMARY_SUFFIX}",
                        projected.timestamp,
                    )
                )
            case _:
                converted.append(projected)
    return converted


def _as_projected(message: AgentMessage) -> ProjectedMessage | None:
    """窄化到"有明确规则"的七种消息；其余（未来的自定义角色）返回 ``None``。

    ``AgentMessage`` 是 ``Message | CustomAgentMessage`` 的联合，后者是结构化协议，
    直接 ``isinstance`` 无法把类型收窄到具体类。先过一道具体类型判断，``match`` 才能
    逐类分派而不需要 ``cast``。
    """
    if isinstance(message, _PROJECTED_TYPES):
        return message
    return None


def _to_user(content: TextImageContent, timestamp: int) -> UserMessage:
    """``custom`` 消息的内容与时间戳原样搬进 user 消息。

    字符串形态归一成单块数组：模型请求里 user 内容的两种形态等价，但统一成数组之后
    下游（图片处理、上下文估算）只需要处理一种形状。
    """
    if isinstance(content, str):
        return UserMessage(timestamp=timestamp, content=[TextContent(text=content)])
    blocks: list[TextContent | ImageContent] = list(content)
    return UserMessage(timestamp=timestamp, content=blocks)


def _text_to_user(text: str, timestamp: int) -> UserMessage:
    return UserMessage(timestamp=timestamp, content=[TextContent(text=text)])


__all__ = [
    "BRANCH_SUMMARY_PREFIX",
    "BRANCH_SUMMARY_SUFFIX",
    "COMPACTION_SUMMARY_PREFIX",
    "COMPACTION_SUMMARY_SUFFIX",
    "convert_to_llm",
]
