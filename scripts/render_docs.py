"""把工作台「开发者先读」的 Markdown 渲染成可读 HTML。

用法（在仓库根目录）：
    uv run --with markdown python scripts/render_docs.py

说明：只读 docs/ 下的源 MD，写同名 HTML；不改任何生产代码。
Markdown 源是唯一事实源，改 MD 后必须重跑本脚本。
"""

from __future__ import annotations

import re
from pathlib import Path

import markdown

ROOT = Path(__file__).resolve().parents[1]

JOBS: tuple[tuple[str, str, str], ...] = (
    (
        "docs/architecture/2026-11-30-team-integration-spec.md",
        "docs/architecture/2026-11-30-team-integration-spec.html",
        "../项目工作台.html",
    ),
    (
        "docs/architecture/worker-integration-entry.md",
        "docs/architecture/worker-integration-entry.html",
        "../项目工作台.html",
    ),
    (
        "docs/architecture/integration-status.md",
        "docs/architecture/integration-status.html",
        "../项目工作台.html",
    ),
    (
        "docs/brain-v4/north-star.md",
        "docs/brain-v4/north-star.html",
        "../项目工作台.html",
    ),
    (
        "docs/architecture/README.md",
        "docs/architecture/README.html",
        "../项目工作台.html",
    ),
    (
        "docs/architecture/audit/2026-11-30-architecture-audit.md",
        "docs/architecture/audit/2026-11-30-architecture-audit.html",
        "../../项目工作台.html",
    ),
)

CSS = """
:root{--bg:#f5f7fb;--card:#fff;--ink:#1f2937;--muted:#6b7280;--line:#e5e7eb;--brand:#4d7cfe}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.wrap{max-width:1040px;margin:0 auto;padding:20px}
.nav{display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:12px;font-size:13px;color:var(--muted)}
.nav a{color:var(--brand);text-decoration:none}
.doc{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:26px 32px}
.doc h1,.doc h2,.doc h3,.doc h4{line-height:1.4;margin:20px 0 8px}
.doc h1{font-size:26px;border-bottom:2px solid var(--line);padding-bottom:8px}
.doc h2{font-size:21px;border-bottom:1px solid var(--line);padding-bottom:6px}
.doc h3{font-size:17px}
.doc p{margin:9px 0}
.doc ul,.doc ol{padding-left:26px}
.doc li{margin:4px 0}
.doc code{background:#f3f4f6;padding:1px 5px;border-radius:4px;font-family:Consolas,monospace;font-size:13px}
.doc pre{background:#f6f8fa;border:1px solid var(--line);border-radius:8px;padding:12px 14px;overflow:auto}
.doc pre code{background:none;padding:0}
.doc blockquote{margin:10px 0;padding:6px 14px;border-left:3px solid var(--brand);background:#f8faff;color:var(--muted)}
.doc table{border-collapse:collapse;width:100%;font-size:13.5px;margin:12px 0}
.doc th,.doc td{border:1px solid var(--line);padding:6px 9px;text-align:left;vertical-align:top}
.doc th{background:#f9fafb}
.doc a{color:var(--brand)}
"""

TPL = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title><style>{css}</style></head><body><div class="wrap">
<div class="nav"><a href="{back}">← 项目工作台</a><span>源文件：{source}</span></div>
<article class="doc">{body}</article></div></body></html>
"""

LINK_MAP = {
    "./integration-status.md": "./integration-status.html",
    "integration-status.md": "integration-status.html",
    "./team-integration-spec.md": "./2026-11-30-team-integration-spec.html",
    "team-integration-spec.md": "2026-11-30-team-integration-spec.html",
    "./worker-integration-entry.md": "./worker-integration-entry.html",
    "worker-integration-entry.md": "worker-integration-entry.html",
    "2026-11-30-team-integration-spec.md": "2026-11-30-team-integration-spec.html",
    "north-star.md": "north-star.html",
    "2026-11-30-architecture-audit.md": "2026-11-30-architecture-audit.html",
}


def _title(body: str, fallback: str) -> str:
    match = re.search(r"<h1>(.*?)</h1>", body, re.DOTALL)
    return re.sub(r"<[^>]+>", "", match.group(1)).strip() if match else fallback


def render(src_rel: str, out_rel: str, back: str) -> None:
    src = ROOT / src_rel
    body = markdown.Markdown(
        extensions=["tables", "fenced_code", "sane_lists"]
    ).convert(src.read_text(encoding="utf-8"))
    for old, new in LINK_MAP.items():
        body = body.replace(f'href="{old}"', f'href="{new}"')
    out = ROOT / out_rel
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(
        TPL.format(
            title=_title(body, src.stem),
            css=CSS,
            back=back,
            source=src_rel,
            body=body,
        ),
        encoding="utf-8",
    )
    print(out_rel)


def main() -> int:
    for src_rel, out_rel, back in JOBS:
        render(src_rel, out_rel, back)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
