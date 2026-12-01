"""最小 Markdown 渲染器（common/markdown_lite）。"""

from __future__ import annotations

from aistock_agent.common.markdown_lite import render_markdown


def test_headings_respect_offset_and_cap() -> None:
    out = render_markdown("# 一级\n\n###### 六级", heading_offset=2)
    assert "<h3>一级</h3>" in out
    assert "<h6>六级</h6>" in out


def test_nested_list_renders_tree() -> None:
    out = render_markdown("- 父\n  - 子\n- 兄弟")
    assert out.count("<ul>") == 2
    assert "<li>父<ul><li>子</li></ul></li>" in out
    assert "<li>兄弟</li>" in out


def test_inline_bold_and_code_are_escaped_then_formatted() -> None:
    out = render_markdown("**加粗** 与 `a<b>` 与 <script>alert(1)</script>")
    assert "<strong>加粗</strong>" in out
    assert "<code>a&lt;b&gt;</code>" in out
    assert "&lt;script&gt;" in out
    assert "<script>" not in out


def test_hr_and_html_comment_handling() -> None:
    out = render_markdown("上文\n\n---\n\n<!--SECTOR_LIST_START-->\n下文")
    assert "<hr>" in out
    assert "SECTOR_LIST" not in out
    assert "<p>下文</p>" in out


def test_fenced_code_block_keeps_content_and_escapes() -> None:
    out = render_markdown("```\nif a < b:\n    print('x')\n```")
    assert '<pre class="code"><code>' in out
    assert "if a &lt; b:" in out
    assert "print('x')" in out


def test_unclosed_fence_still_renders() -> None:
    out = render_markdown("```\n未闭合代码")
    assert '<pre class="code"><code>未闭合代码</code></pre>' in out


def test_table_renders_header_and_rows() -> None:
    out = render_markdown(
        "| 层 | 干什么 |\n| --- | --- |\n| 计量 | token 数 |\n| 归因 | feature |"
    )
    assert "<table><thead><tr><th>层</th><th>干什么</th></tr></thead>" in out
    assert "<td>计量</td><td>token 数</td>" in out
    assert "<td>归因</td><td>feature</td>" in out


def test_blockquote_renders() -> None:
    out = render_markdown("> 引用一行\n> 引用两行")
    assert "<blockquote><p>引用一行 引用两行</p></blockquote>" in out


def test_empty_and_non_string_input() -> None:
    assert "（无 markdown）" in render_markdown("")
    assert "（无 markdown）" in render_markdown(None)
    assert "（无 markdown）" in render_markdown({"a": 1})
