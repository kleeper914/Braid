"""``lsp`` / ``verify`` / ``format`` 三个工程能力工具在系统提示词里的四段文字。

## 为什么单独放在这个文件里

``braid_coding_agent.tools`` 是提示词表的唯一汇总点（见包文档），它需要这三组文字。
但那三个工具的实现分散在各自的包里，而它们的实现模块要 import ``tools.args`` /
``tools.path_utils`` / ``tools.truncate``——一旦汇总点反过来 import 实现模块，
两边就会在"谁先初始化"上互相等待：先 import ``lsp.tool`` 时，``tools.__init__``
还没跑完，汇总点去读 ``lsp.tool`` 的属性只能读到半截模块。

把这些字符串放进一个不 import 任何东西的模块，两个方向都能安全 import：

- ``tools.__init__`` 直接读这里，不必碰实现模块；
- 实现模块从这里取自己的那两段，公开的 ``PROMPT_SNIPPET`` / ``PROMPT_GUIDELINES``
  仍然是它自己模块上的名字（测试与调用方按那个路径取）。

文字本身仍然属于对应工具：改 ``lsp`` 的措辞只改这里的一处。
"""

from __future__ import annotations

LSP_SNIPPET = "Query the language server: diagnostics, definition, references, symbols"

LSP_GUIDELINES: tuple[str, ...] = (
    "After editing a file, call lsp with action=diagnostics on it and fix the errors it "
    "reports before telling the user the change is done; do not claim code type-checks "
    "without asking the language server or running the project's type checker",
)

VERIFY_SNIPPET = "Run the project's configured lint / typecheck / test commands"

VERIFY_GUIDELINES: tuple[str, ...] = (
    "Before your final answer, run verify and report its result. If it fails, fix the "
    "errors and run it again; never describe a check as passing without a verify or bash "
    "run in this session",
)

FORMAT_SNIPPET = "Format a file with the project's configured formatter"

FORMAT_GUIDELINES: tuple[str, ...] = (
    "After editing a file that the project formats, run format on it; do not hand-format "
    "code the project's formatter would rewrite",
)

__all__ = [
    "FORMAT_GUIDELINES",
    "FORMAT_SNIPPET",
    "LSP_GUIDELINES",
    "LSP_SNIPPET",
    "VERIFY_GUIDELINES",
    "VERIFY_SNIPPET",
]
