"""HTML 转文本：把网页正文变成模型可读的 Markdown 片段。

解析用标准库 ``html.parser``。这一层不做「语义理解」，只做四件事：

1. 丢掉 ``script`` / ``style`` / ``noscript`` / ``template`` / 注释——它们不承载正文，
   留着只会污染上下文；
2. 把块级元素变成换行，``<li>`` 变成 ``- ``，``<pre>`` 内部保留原始换行；
3. 解出 ``<title>`` 作为标题；
4. 收敛空白：连续空行压成一个空行，行尾空格去掉。

## 为什么不用第三方 HTML 库

这台机器的包索引不可达，装不了新依赖；``html.parser`` 是标准库里的**真正的**
HTML 解析器，按事件回调喂数据，我们没有用字符串截取去猜标签边界。缺的是 DOM 树，
而「取正文文本」不需要树。
"""

from __future__ import annotations

import re
from html.parser import HTMLParser

#: 整块丢掉的标签。
SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "svg", "iframe"})
#: 结束时要换两行的块级标签。
BLOCK_TAGS = frozenset(
    {
        "p",
        "div",
        "section",
        "article",
        "header",
        "footer",
        "main",
        "aside",
        "blockquote",
        "table",
        "tr",
        "figure",
        "figcaption",
        "form",
        "dl",
        "dt",
        "dd",
    }
)
#: 需要加标题前缀的标签。
HEADING_TAGS = {"h1": "# ", "h2": "## ", "h3": "### ", "h4": "#### ", "h5": "##### "}
#: 行内标签：本身不加标记，靠它们的内容。
INLINE_TAGS = frozenset(
    {"a", "b", "strong", "em", "i", "code", "span", "small", "mark", "sub", "sup", "u"}
)

_BLANK_LINES = re.compile(r"\n{3,}")
_SPACES = re.compile(r"[ \t\f\v\u00a0]+")
_EDGE_BLANKS = re.compile(r"\n[ \t]+")


class _HtmlTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0
        self._pre_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._pending_prefix: str | None = None

    # ----------------------------------------------------------- 标签

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag in SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "title":
            self._in_title = True
            return
        if tag == "pre":
            self._pre_depth += 1
            self._parts.append("\n\n")
            return
        if tag in HEADING_TAGS:
            self._parts.append("\n\n")
            self._pending_prefix = HEADING_TAGS[tag]
            return
        if tag == "li":
            self._parts.append("\n- ")
            return
        if tag in ("br",):
            self._parts.append("\n")
            return
        if tag in ("hr",):
            self._parts.append("\n\n---\n\n")
            return
        if tag in ("td", "th"):
            self._parts.append(" | ")
            return
        if tag in BLOCK_TAGS:
            self._parts.append("\n\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag == "title":
            self._in_title = False
            return
        if tag == "pre":
            self._pre_depth = max(0, self._pre_depth - 1)
            self._parts.append("\n\n")
            return
        if tag in HEADING_TAGS or tag in BLOCK_TAGS:
            self._parts.append("\n\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._in_title:
            self._title_parts.append(data)
            return
        if not data:
            return
        text = data if self._pre_depth else _SPACES.sub(" ", data)
        if not text.strip() and not self._pre_depth:
            if text and self._parts and not self._parts[-1].endswith(("\n", " ")):
                self._parts.append(" ")
            return
        if self._pending_prefix is not None:
            self._parts.append(self._pending_prefix)
            self._pending_prefix = None
        self._parts.append(text)

    # ----------------------------------------------------------- 产物

    @property
    def title(self) -> str | None:
        text = " ".join("".join(self._title_parts).split())
        return text or None

    def text(self) -> str:
        return _BLANK_LINES.sub("\n\n", _EDGE_BLANKS.sub("\n", "".join(self._parts))).strip()


def html_to_text(html: str) -> tuple[str | None, str]:
    """返回 ``(标题, 正文)``。``soup`` 里的 HTML 片段同样适用。"""
    parser = _HtmlTextExtractor()
    parser.feed(html)
    parser.close()
    return parser.title, parser.text()


def truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """按字符数截断，返回 ``(文本, 是否截断)``。"""
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars].rstrip(), True


__all__ = ["BLOCK_TAGS", "INLINE_TAGS", "SKIP_TAGS", "html_to_text", "truncate_text"]
