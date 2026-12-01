"""最小 Markdown → HTML 渲染器（无第三方依赖）。

供两处复用：
- ``scripts/render_review_shadow.py``：review 影子双栏页的正文渲染；
- ``common/shadow_console.py``：统一评测台的 markdown 对比内容渲染；
- ``scripts/render_markdown.py``：把任意 .md 渲染成自包含 HTML 文档页。

覆盖范围等于项目内报告与内部文档实际用到的子集：标题、段落、无序列表
（2 空格缩进）、加粗、行内码、分隔线、围栏代码块、引用、管道表格。
所有文本先 HTML 转义再套标签；HTML 注释（内部标记）直接丢弃。
刻意不引入 markdown 依赖：服务器 venv 要能随时跑，不为只读页面新增依赖。
"""

from __future__ import annotations

import html
import re

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET_RE = re.compile(r"^(\s*)[-*]\s+(.*)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_CODE_RE = re.compile(r"`([^`]+)`")
_HR = frozenset({"-", "*", "_", "---", "***", "___"})
_FENCE_RE = re.compile(r"^\s*```")
# 表格分隔行：| --- | :---: | ---: |
_TABLE_DELIM_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")


class _ListNode:
    """一条列表项；``children`` 是下一层列表（缩进 2 空格 = 一层）。"""

    __slots__ = ("text", "children")

    def __init__(self, text: str) -> None:
        self.text = text
        self.children: list[_ListNode] = []


def _inline(text: str) -> str:
    """行内格式：先整体转义，再套加粗/行内码（只用转义后的安全文本）。"""
    escaped = html.escape(text, quote=True)
    escaped = _BOLD_RE.sub(r"<strong>\1</strong>", escaped)
    return _CODE_RE.sub(r"<code>\1</code>", escaped)


def _parse_list(lines: list[str]) -> list[_ListNode]:
    """把连续的 ``-`` 行按缩进组装成列表树（最多嵌套到实际出现过的层数）。"""
    roots: list[_ListNode] = []
    stack: list[tuple[int, _ListNode]] = []
    for line in lines:
        match = _BULLET_RE.match(line)
        if match is None:
            continue
        level = len(match.group(1)) // 2
        node = _ListNode(text=match.group(2).strip())
        while stack and stack[-1][0] >= level:
            stack.pop()
        if stack:
            stack[-1][1].children.append(node)
        else:
            roots.append(node)
        stack.append((level, node))
    return roots


def _render_list(nodes: list[_ListNode]) -> str:
    items: list[str] = []
    for node in nodes:
        body = _inline(node.text)
        if node.children:
            body += _render_list(node.children)
        items.append(f"<li>{body}</li>")
    return "<ul>" + "".join(items) + "</ul>"


def _split_row(row: str) -> list[str]:
    """按 ``|`` 拆分表格行，去掉首尾空段（不做转义管道支持）。"""
    cells = row.strip()
    if cells.startswith("|"):
        cells = cells[1:]
    if cells.endswith("|"):
        cells = cells[:-1]
    return [cell.strip() for cell in cells.split("|")]


def _render_table(header: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{_inline(cell)}</th>" for cell in header)
    body = "".join(
        "<tr>" + "".join(f"<td>{_inline(cell)}</td>" for cell in row) + "</tr>"
        for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _render_code(lines: list[str]) -> str:
    return '<pre class="code"><code>' + html.escape("\n".join(lines), quote=False) + "</code></pre>"


def render_markdown(markdown: object, *, heading_offset: int = 0) -> str:
    """Markdown → 结构化 HTML。

    Args:
        markdown: 原始 markdown；非字符串按空内容处理。
        heading_offset: 标题层级偏移。页面已有 h1/h2 时传 2 避免大纲打架；
            独立文档页传 0。结果封顶到 h6。
    """
    text = markdown if isinstance(markdown, str) else ""
    if not text.strip():
        return '<p class="empty">（无 markdown）</p>'

    lines = text.splitlines()
    blocks: list[str] = []
    paragraph: list[str] = []
    list_lines: list[str] = []
    fence: list[str] | None = None

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append(f"<p>{_inline(' '.join(paragraph))}</p>")
            paragraph.clear()

    def flush_list() -> None:
        if list_lines:
            blocks.append(_render_list(_parse_list(list_lines)))
            list_lines.clear()

    index = 0
    while index < len(lines):
        raw = lines[index].rstrip()
        stripped = raw.strip()

        if fence is not None:
            if _FENCE_RE.match(raw):
                blocks.append(_render_code(fence))
                fence = None
            else:
                fence.append(raw)
            index += 1
            continue

        if _FENCE_RE.match(raw):
            flush_paragraph()
            flush_list()
            fence = []
            index += 1
            continue

        if not stripped:
            flush_paragraph()
            flush_list()
            index += 1
            continue

        # 内部标记（板块列表边界等）不是展示内容
        if stripped.startswith("<!--"):
            index += 1
            continue

        if stripped in _HR:
            flush_paragraph()
            flush_list()
            blocks.append("<hr>")
            index += 1
            continue

        heading = _HEADING_RE.match(stripped)
        if heading:
            flush_paragraph()
            flush_list()
            level = min(len(heading.group(1)) + heading_offset, 6)
            blocks.append(f"<h{level}>{_inline(heading.group(2).strip())}</h{level}>")
            index += 1
            continue

        if "|" in stripped and index + 1 < len(lines) and _TABLE_DELIM_RE.match(lines[index + 1]):
            flush_paragraph()
            flush_list()
            header = _split_row(stripped)
            rows: list[list[str]] = []
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                rows.append(_split_row(lines[index].strip()))
                index += 1
            blocks.append(_render_table(header, rows))
            continue

        if stripped.startswith(">"):
            flush_paragraph()
            flush_list()
            quote_lines: list[str] = []
            while index < len(lines) and lines[index].strip().startswith(">"):
                quote_lines.append(lines[index].strip()[1:].strip())
                index += 1
            blocks.append(f"<blockquote><p>{_inline(' '.join(quote_lines))}</p></blockquote>")
            continue

        if _BULLET_RE.match(raw):
            flush_paragraph()
            list_lines.append(raw)
            index += 1
            continue

        flush_list()
        paragraph.append(stripped)
        index += 1

    if fence is not None:
        # 未闭合的围栏按代码块收尾，不丢内容
        blocks.append(_render_code(fence))

    flush_paragraph()
    flush_list()
    return "\n".join(blocks)
