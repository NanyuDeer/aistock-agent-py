"""把任意 Markdown 文件渲染成自包含 HTML（内部查看用，无第三方依赖）。

用法：

    python scripts/render_markdown.py docs/planning/xxx.md            # 输出同名 .html
    python scripts/render_markdown.py docs/planning/xxx.md --out /tmp/x.html

浏览器直接打开/经静态服务访问 .md 时，多数服务器按 text/markdown 原样返回，
中文还可能因缺 charset 乱码。本工具把 .md 落成带样式、声明 UTF-8 的 HTML，
供工作台等入口链接。
"""

from __future__ import annotations

import argparse
import html
import sys
from pathlib import Path

from aistock_agent.common.markdown_lite import render_markdown

_CSS = """
:root{--bg:#f5f7fb;--card:#fff;--ink:#1f2937;--muted:#6b7280;--line:#e5e7eb}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:15px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:920px;margin:0 auto;padding:28px 20px 60px}
.doc{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:26px 30px}
.doc h1,.doc h2,.doc h3,.doc h4,.doc h5,.doc h6{margin:20px 0 8px;line-height:1.4}
.doc h1{font-size:26px;padding-bottom:8px;border-bottom:2px solid var(--line)}
.doc h2{font-size:21px;padding-bottom:6px;border-bottom:1px solid var(--line)}
.doc h3{font-size:17px}.doc h4{font-size:15.5px}
.doc p{margin:9px 0}
.doc ul{margin:6px 0 10px;padding-left:24px}.doc ul ul{margin:4px 0}
.doc li{margin:3px 0}.doc li::marker{color:#9ca3af}
.doc strong{color:#0f172a}
.doc code{padding:1px 5px;background:#f3f4f6;border-radius:4px;
  font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:13px}
.doc pre.code{padding:12px 14px;background:#f6f8fa;border:1px solid var(--line);border-radius:8px;
  overflow:auto;margin:10px 0}
.doc pre.code code{padding:0;background:none;font-size:12.5px;line-height:1.55}
.doc blockquote{margin:10px 0;padding:4px 14px;border-left:3px solid var(--line);color:var(--muted)}
.doc hr{margin:16px 0;border:0;border-top:1px solid var(--line)}
.doc table{border-collapse:collapse;width:100%;font-size:13.5px;margin:10px 0}
.doc th,.doc td{border:1px solid var(--line);padding:6px 10px;text-align:left;vertical-align:top}
.doc th{background:#f9fafb}
"""


def _page_title(markdown: str, fallback: str) -> str:
    """取首个一级标题作页面标题；没有则用文件名。"""
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            return stripped[2:].strip() or fallback
    return fallback


def render_markdown_file(src: Path, out: Path | None = None, title: str | None = None) -> Path:
    """读取 ``src`` 的 markdown，写出自包含 HTML，返回输出路径。"""
    text = src.read_text(encoding="utf-8")
    out_path = out if out is not None else src.with_suffix(".html")
    page_title = title or _page_title(text, src.stem)
    body = render_markdown(text)
    page = (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n'
        "<head>\n"
        '<meta charset="UTF-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1.0">\n'
        f"<title>{html.escape(page_title)}</title>\n"
        f"<style>{_CSS}</style>\n"
        "</head>\n"
        "<body>\n"
        f'<div class="wrap"><article class="doc">{body}</article></div>\n'
        "</body>\n"
        "</html>\n"
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(page, encoding="utf-8")
    return out_path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把 Markdown 文件渲染成自包含 HTML")
    parser.add_argument("src", type=Path, help="源 .md 文件")
    parser.add_argument("--out", type=Path, default=None, help="输出 HTML（默认同名 .html）")
    parser.add_argument("--title", default=None, help="页面标题（默认取首个一级标题）")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not args.src.is_file():
        print(f"[render-markdown] 源文件不存在：{args.src}", file=sys.stderr)
        return 1
    out = render_markdown_file(args.src, out=args.out, title=args.title)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
