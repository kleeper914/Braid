"""多行文本组件（对应上游 ``components/text.ts``）。"""

from __future__ import annotations

from pi_tui.layout import TAB_WIDTH, pad_to_width, wrap_text

__all__ = ["Text"]


class Text:
    """显示多行文本：词法换行 + 内边距 + 补齐到视口宽。

    与上游 ``Text`` 一致的行为：

    - 空白文本渲染为空数组（不占行）；
    - ``padding_x`` 在窄终端自动收缩（内容与边距放不下时先保内容）；
    - 换行只做词法换行（CJK 字符间可断、拉丁词整词），补齐是调用方的职责；
    - 每行行尾补空格到 ``width``（上游 ``render`` 同款）。

    渲染缓存按 ``(text, width)`` 失效：流式场景反复 ``set_text`` 时，
    未变化的帧直接命中缓存，差分渲染不再付换行成本。
    """

    def __init__(
        self,
        text: str = "",
        *,
        padding_x: int = 1,
        padding_y: int = 1,
    ) -> None:
        self._text = text
        self._padding_x = padding_x
        self._padding_y = padding_y
        self._cache_key: tuple[str, int] | None = None
        self._cached_lines: list[str] = []

    def set_text(self, text: str) -> None:
        if text == self._text:
            return
        self._text = text
        self._cache_key = None

    @property
    def text(self) -> str:
        return self._text

    def set_padding_x(self, padding_x: int) -> None:
        self._padding_x = padding_x
        self.invalidate()

    def invalidate(self) -> None:
        self._cache_key = None

    def render(self, width: int) -> list[str]:
        key = (self._text, width)
        if self._cache_key == key:
            return self._cached_lines
        lines = self._render_uncached(width)
        self._cache_key = key
        self._cached_lines = lines
        return lines

    def _render_uncached(self, width: int) -> list[str]:
        if not self._text.strip():
            return []
        normalized = self._text.replace("\t", " " * TAB_WIDTH)
        # 边距自动收缩：内容至少留 1 列（上游同款公式）。
        padding_x = min(self._padding_x, max(0, (width - 1) // 2))
        content_width = max(1, width - padding_x * 2)
        wrapped = wrap_text(normalized, content_width)

        content_lines: list[str] = []
        for line in wrapped:
            with_margins = " " * padding_x + line + " " * padding_x
            content_lines.append(pad_to_width(with_margins, width))
        empty_line = " " * width
        top = [empty_line] * self._padding_y
        bottom = [empty_line] * self._padding_y
        return top + content_lines + bottom
