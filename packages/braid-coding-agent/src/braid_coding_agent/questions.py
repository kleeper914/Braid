"""模型主动向用户提问的数据形状。

与 :mod:`braid_coding_agent.permissions.engine` 的 ``PermissionPrompt`` /
``ApprovalAnswer`` 同构，但两件事不能混：

- **权限**问的是"这个动作能不能做"，答案影响的是**这一次调用要不要执行**；
- **提问**问的是"你要哪一个"，答案会变成**工具结果**回到模型上下文。

所以提问有"选项""多选""补充文本"这些字段，权限只有三档范围。共用一套类型会让
两边都长出对方不需要的字段。

:data:`QuestionHandler` 是运行模式实现的契约：REPL 读一行输入，RPC 写一条
``question_request`` 并等配对的 ``question_response``。**取消用
:attr:`QuestionAnswer.cancelled` 表达，不用 ``None``**——RPC 客户端永远会给出一个
答案对象，两种通道返回同一种类型，工具侧才不需要写两套分支。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from braid_ai.cancel import CancelToken

__all__ = [
    "QuestionAnswer",
    "QuestionHandler",
    "QuestionOption",
    "QuestionRequest",
]


@dataclass(slots=True, frozen=True)
class QuestionOption:
    """一个候选答案。``description`` 说明这条选项的代价或前提。"""

    label: str
    description: str = ""


@dataclass(slots=True, frozen=True)
class QuestionRequest:
    """一次提问。``multiple`` 为真时答案可以是多个选项。"""

    question: str
    options: tuple[QuestionOption, ...] = ()
    multiple: bool = False
    #: 短标题。给 UI 的分组行用；空串表示只用 ``question``。
    header: str = ""


@dataclass(slots=True, frozen=True)
class QuestionAnswer:
    """用户的回答。

    ``selected`` 与 ``custom`` 可以同时存在（选了某个选项又补充了一句）；
    两者都空时按取消处理——"用户回答了空字符串"不是一种真实存在的输入。
    """

    selected: tuple[str, ...] = ()
    custom: str = ""
    cancelled: bool = False

    @property
    def is_empty(self) -> bool:
        return not self.selected and not self.custom.strip()


#: 提问通道。取消、超时与"当前模式没有通道"都必须返回一个
#: ``cancelled=True`` 的答案，不允许抛异常穿透到工具执行层。
type QuestionHandler = Callable[[QuestionRequest, CancelToken | None], Awaitable[QuestionAnswer]]
