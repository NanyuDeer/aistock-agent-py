"""把 review shadow RunArchive 渲染成自包含的双栏 HTML 评测页。

P1-6b：读取 ``<runs_dir>/<report_date>/review/*.json``（P1-6a 落盘的 baseline +
candidate 归档），取最新一份生成单文件 HTML，供离线/内网查看。页面固定标注
「内部评测页，不是用户报告」，不接 App、不写 DB、不含任何 secret。

报告 markdown 由本文件内的最小渲染器转成结构化 HTML（标题/列表/加粗/行内码/
分隔线），刻意不引入 markdown 依赖：报告 markdown 由
``review.render_market_trace_markdown`` 生成，构造成分固定且窄；脚本要在服务器
venv 里随时能跑，不为一个只读页面新增第三方包与锁文件变更。

用法：
    python scripts/render_review_shadow.py --date 2026-11-30
"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent

_BADGE_CLASS = {
    "valid": "badge-valid",
    "invalid": "badge-invalid",
    "insufficient": "badge-insufficient",
}
_UNKNOWN_BADGE = "badge-unknown"

_CSS = """
:root {
  --bg: #f6f7f9;
  --panel: #ffffff;
  --border: #e5e7eb;
  --muted: #6b7280;
  --text: #111827;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC",
    "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  font-size: 14px;
  line-height: 1.6;
}
.notice {
  position: sticky;
  top: 0;
  z-index: 10;
  padding: 10px 20px;
  background: #fff3cd;
  border-bottom: 1px solid #f0d58c;
  color: #7a4b00;
  font-weight: 700;
  letter-spacing: 0.02em;
}
header {
  padding: 18px 20px 14px;
  background: var(--panel);
  border-bottom: 1px solid var(--border);
}
h1 {
  margin: 0 0 12px;
  font-size: 20px;
  line-height: 1.4;
}
.meta {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 6px 24px;
  font-size: 13px;
  color: #374151;
}
.meta b { color: var(--text); }
.badge {
  display: inline-block;
  padding: 2px 10px;
  border-radius: 999px;
  color: #fff;
  font-size: 12px;
  font-weight: 700;
  vertical-align: middle;
}
.badge-valid { background: #15803d; }
.badge-invalid { background: #b91c1c; }
.badge-insufficient { background: #6b7280; }
.badge-unknown { background: #d97706; }
.columns {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 16px;
  padding: 16px 20px;
}
.col {
  display: flex;
  flex-direction: column;
  min-width: 0;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 10px;
  overflow: hidden;
}
.col h2 {
  margin: 0;
  padding: 12px 16px;
  background: #fafbfc;
  border-bottom: 1px solid var(--border);
  font-size: 15px;
}
.col-sub {
  padding: 8px 16px;
  border-bottom: 1px solid var(--border);
  color: var(--muted);
  font-size: 12px;
}
.md {
  padding: 14px 18px 18px;
  font-size: 13px;
}
.md h3, .md h4, .md h5, .md h6 {
  margin: 16px 0 8px;
  line-height: 1.45;
}
.md h3 {
  font-size: 16px;
  padding-bottom: 6px;
  border-bottom: 1px solid var(--border);
}
.md h4 { font-size: 14.5px; }
.md h5 { font-size: 13.5px; color: #1f2937; }
.md h6 { font-size: 13px; color: #374151; }
.md p { margin: 8px 0; }
.md ul { margin: 6px 0 10px; padding-left: 22px; }
.md ul ul { margin: 4px 0 4px; }
.md li { margin: 3px 0; }
.md li::marker { color: #9ca3af; }
.md strong { color: #0f172a; }
.md code {
  padding: 1px 5px;
  background: #f3f4f6;
  border-radius: 4px;
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 12px;
}
.md hr {
  margin: 14px 0;
  border: 0;
  border-top: 1px solid var(--border);
}
.empty {
  margin: 0;
  padding: 16px;
  color: var(--muted);
}
section.panel {
  margin: 0 20px 16px;
  padding: 14px 16px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 10px;
}
section.panel h2 {
  margin: 0 0 10px;
  font-size: 15px;
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12.5px;
}
th, td {
  padding: 6px 8px;
  border-bottom: 1px solid #eef0f3;
  text-align: left;
  vertical-align: top;
  word-break: break-word;
}
table.kv th { width: 160px; white-space: nowrap; }
footer {
  padding: 4px 20px 24px;
  color: var(--muted);
  font-size: 12px;
}
@media (max-width: 900px) {
  .columns { grid-template-columns: 1fr; }
}
"""


def _dict(value: object) -> dict[str, object]:
    """只接受 dict，其余（None/str/list）视为空映射，避免缺字段导致页面崩溃。"""
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _text(value: object) -> str:
    """把归档值转成展示文本；null 统一显示为「—」，布尔显示 true/false。"""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


def _esc(value: object) -> str:
    """HTML 转义（含引号），所有归档字段都必须经此输出。"""
    return html.escape(_text(value), quote=True)


def _kv_text(value: object) -> str:
    items = _dict(value)
    if not items:
        return "—"
    return ", ".join(f"{key}={_text(items[key])}" for key in items)


def _token_text(value: object) -> str:
    tokens = _dict(value)
    if not tokens:
        return "—"
    parts = [
        f"{key}={_text(tokens[key])}"
        for key in ("prompt", "completion", "total")
        if key in tokens
    ]
    return ", ".join(parts) if parts else _kv_text(tokens)


def _status_badge(status: object) -> str:
    text = status if isinstance(status, str) and status else "unknown"
    css = _BADGE_CLASS.get(text, _UNKNOWN_BADGE)
    return (
        f'<span class="badge {css}" data-status="{html.escape(text, quote=True)}">'
        f"{html.escape(text)}</span>"
    )


_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET_RE = re.compile(r"^(\s*)[-*]\s+(.*)$")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_CODE_RE = re.compile(r"`([^`]+)`")
_HR = frozenset({"-", "*", "_", "---", "***", "___"})


@dataclass
class _ListNode:
    """一条列表项；``children`` 是下一层列表（缩进 2 空格 = 一层）。"""

    text: str
    children: list[_ListNode] = field(default_factory=list)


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


def _render_markdown(markdown: object) -> str:
    """报告 markdown → 结构化 HTML（标题/列表/加粗/行内码/分隔线/段落）。

    覆盖范围刻意等于 ``review.render_market_trace_markdown`` 的实际输出：
    ``#/##/###`` 标题、``-`` 列表（含 2 空格缩进子项）、``**加粗**``、HTML 注释
    （``<!--SECTOR_LIST_*-->`` 属内部标记，必须丢弃）。表格/引用/代码块不在该
    输出里，遇到时按普通段落处理（转义后显示），不会静默丢内容。
    """
    text = markdown if isinstance(markdown, str) else ""
    if not text.strip():
        return '<p class="empty">（无 markdown）</p>'

    blocks: list[str] = []
    paragraph: list[str] = []
    list_lines: list[str] = []

    def flush_paragraph() -> None:
        if paragraph:
            blocks.append(f"<p>{_inline(' '.join(paragraph))}</p>")
            paragraph.clear()

    def flush_list() -> None:
        if list_lines:
            blocks.append(_render_list(_parse_list(list_lines)))
            list_lines.clear()

    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            flush_paragraph()
            flush_list()
            continue
        # 内部标记（板块列表边界）不是报告内容
        if stripped.startswith("<!--"):
            continue
        if stripped in _HR:
            flush_paragraph()
            flush_list()
            blocks.append("<hr>")
            continue
        heading = _HEADING_RE.match(stripped)
        if heading:
            flush_paragraph()
            flush_list()
            # 页面已有 h1/h2（页头 + 栏标题），报告标题降两级避免大纲打架
            level = min(len(heading.group(1)) + 2, 6)
            blocks.append(f"<h{level}>{_inline(heading.group(2).strip())}</h{level}>")
            continue
        if _BULLET_RE.match(line):
            flush_paragraph()
            list_lines.append(line)
            continue
        flush_list()
        paragraph.append(stripped)

    flush_paragraph()
    flush_list()
    return "\n".join(blocks)


def _markdown_block(markdown: object) -> str:
    return f'<div class="md">{_render_markdown(markdown)}</div>'


def _candidate_block(candidate: dict[str, object]) -> str:
    """candidate 无 markdown 时显式显示 status/error，不伪装成正常报告。"""
    markdown = candidate.get("markdown")
    if isinstance(markdown, str) and markdown.strip():
        return _markdown_block(markdown)
    detail = f"status={_text(candidate.get('status'))}"
    error = candidate.get("error_type")
    if error is not None and error != "":
        detail += f"，error={_text(error)}"
    return f'<p class="empty">candidate 无 markdown（{html.escape(detail)}）</p>'


def _comparison_rows(comparison: dict[str, object]) -> str:
    labels = (
        ("primary_cause_same", "主因一致"),
        ("status_same", "归因状态一致"),
        ("confidence_delta", "置信度差"),
        ("comparable", "可比"),
        ("candidate_evidence_count", "候选证据数"),
    )
    return "".join(
        f"<tr><th>{label}</th><td>{_esc(comparison.get(key))}</td></tr>"
        for key, label in labels
    )


def _evidence_rows(value: object) -> str:
    rows = value if isinstance(value, list) else []
    if not rows:
        return '<tr><td colspan="5" class="empty">无证据</td></tr>'
    cells: list[str] = []
    for item in rows:
        row = _dict(item)
        tds = "".join(
            f"<td>{_esc(row.get(key))}</td>"
            for key in ("source_id", "title", "captured_at", "quality", "used_in")
        )
        cells.append(f"<tr>{tds}</tr>")
    return "".join(cells)


def _render_html(data: dict[str, object]) -> str:
    report_date = _text(data.get("report_date"))
    baseline = _dict(data.get("baseline"))
    candidate = _dict(data.get("candidate"))
    token = _dict(data.get("token"))
    comparison = _dict(data.get("comparison"))
    generated_at = datetime.now().astimezone().isoformat(timespec="seconds")

    # 兼容 token.shadow（现行归档）与 token.candidate（spec 早期命名）。
    candidate_token = token.get("shadow") if "shadow" in token else token.get("candidate")
    candidate_badge = _status_badge(candidate.get("status"))

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(report_date)} 复盘溯源 Shadow 对比</title>
<style>{_CSS}</style>
</head>
<body>
<div class="notice">内部评测页，不是用户报告</div>
<header>
  <h1>{_esc(report_date)} 收盘溯源 · Shadow 对比</h1>
  <div class="meta">
    <div><b>run_id</b> {_esc(data.get("run_id"))}</div>
    <div><b>snapshot_id</b> {_esc(data.get("snapshot_id"))}</div>
    <div><b>flags</b> {_esc(_kv_text(data.get("flags")))}</div>
    <div><b>baseline tokens</b> {_esc(_token_text(token.get("baseline")))}</div>
    <div><b>candidate tokens</b> {_esc(_token_text(candidate_token))}</div>
    <div><b>timings</b> {_esc(_kv_text(data.get("timings")))}</div>
    <div><b>candidate status</b> {candidate_badge}</div>
  </div>
</header>
<main class="columns">
  <section class="col">
    <h2>Baseline（用户实际看到）</h2>
    <div class="col-sub">variant: {_esc(baseline.get("variant"))}</div>
    {_markdown_block(baseline.get("markdown"))}
  </section>
  <section class="col">
    <h2>Candidate（影子研究完整报告）</h2>
    <div class="col-sub">variant: {_esc(candidate.get("variant"))} · status: {candidate_badge}</div>
    {_candidate_block(candidate)}
  </section>
</main>
<section class="panel">
  <h2>差异对比</h2>
  <table class="kv">{_comparison_rows(comparison)}</table>
</section>
<section class="panel">
  <h2>证据账本</h2>
  <table>
    <thead>
      <tr>
        <th>source_id</th>
        <th>title</th>
        <th>captured_at</th>
        <th>quality</th>
        <th>used_in</th>
      </tr>
    </thead>
    <tbody>{_evidence_rows(data.get("evidence_ledger"))}</tbody>
  </table>
</section>
<footer>generated_at {html.escape(generated_at)} · 数据来源：RunArchive（docs/agent-outputs/runs）</footer>
</body>
</html>
"""


def render_review_shadow(*, report_date: str, runs_dir: Path, out_dir: Path) -> Path:
    """渲染并写出 ``out_dir/<report_date>/review.html``，返回输出路径。

    Args:
        report_date: 报告日期 ``YYYY-MM-DD``，同时作为归档分层与输出目录。
        runs_dir: RunArchive 根目录（其下有 ``<date>/review/*.json``）。
        out_dir: HTML 输出根目录。

    Raises:
        FileNotFoundError: 该日期没有任何 review shadow 归档。
        ValueError: 最新归档不是 JSON 对象。
    """
    review_dir = runs_dir / report_date / "review"
    archives = sorted(review_dir.glob("*.json"))
    if not archives:
        raise FileNotFoundError(
            f"未找到 review shadow 归档：{review_dir}"
            "（需先以 REVIEW_RESEARCH_SHADOW=true 且 REVIEW_SHADOW_FULL_REPORT=true 跑一次 review）"
        )
    # 同日可能多次重跑：mtime 最新者优先；同一 mtime 用文件名保证确定性。
    latest = max(archives, key=lambda path: (path.stat().st_mtime, path.name))
    raw: object = json.loads(latest.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"review shadow 归档不是 JSON 对象：{latest}")

    out_path = out_dir / report_date / "review.html"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(_render_html(_dict(raw)), encoding="utf-8")
    return out_path


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="渲染 review shadow 双栏对比页（内部评测页，不是用户报告）"
    )
    parser.add_argument("--date", required=True, help="报告日期 YYYY-MM-DD")
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=None,
        help="RunArchive 根目录（默认 <repo>/docs/agent-outputs/runs）",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="HTML 输出根目录（默认 <repo>/docs/agent-outputs/shadow）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    runs_dir: Path = (
        args.runs_dir
        if args.runs_dir is not None
        else _REPO_ROOT / "docs/agent-outputs/runs"
    )
    out_dir: Path = (
        args.out_dir
        if args.out_dir is not None
        else _REPO_ROOT / "docs/agent-outputs/shadow"
    )
    try:
        out_path = render_review_shadow(
            report_date=args.date, runs_dir=runs_dir, out_dir=out_dir
        )
    except FileNotFoundError as exc:
        print(f"[render-review-shadow] {exc}", file=sys.stderr)
        return 1
    print(out_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
