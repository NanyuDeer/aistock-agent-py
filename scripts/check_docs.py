"""文档一致性检查：工作台链接、渲染 HTML 新鲜度、文档地图引用、执行 spec 位置。

用法（仓库根目录）：
    python scripts/check_docs.py

失败返回非 0，可接 CI / pre-commit。只读检查，不改文件。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# 工作台先读文档：MD 是事实源，HTML 必须不早于 MD
FIRST_READ = (
    ("docs/brain-v4/north-star.md", "docs/brain-v4/north-star.html"),
    (
        "docs/architecture/2026-11-30-team-integration-spec.md",
        "docs/architecture/2026-11-30-team-integration-spec.html",
    ),
    (
        "docs/architecture/worker-integration-entry.md",
        "docs/architecture/worker-integration-entry.html",
    ),
    (
        "docs/architecture/integration-status.md",
        "docs/architecture/integration-status.html",
    ),
    (
        "docs/architecture/audit/2026-11-30-architecture-audit.md",
        "docs/architecture/audit/2026-11-30-architecture-audit.html",
    ),
)

# 文档地图里的历史清理引用/占位符，允许不存在
HISTORICAL = {
    "docs/agent-outputs/morning/2026-07-06-briefing.md",
    "docs/dosc/",
    "docs/graphs/",
    "docs/superpowers/debates/",
    "docs/架构清单/L1..L5L6.json",
    "docs/archive/YYYY-MM/",
}


def _fail(errors: list[str], msg: str) -> None:
    errors.append(msg)


def check_workbench(errors: list[str]) -> None:
    path = ROOT / "docs/项目工作台.html"
    text = path.read_text(encoding="utf-8")
    for href in re.findall(r'href="([^"]+)"', text):
        if href.startswith(("http", "#")):
            continue
        target = (path.parent / href).resolve()
        if not target.exists():
            _fail(errors, f"工作台链接不存在：{href}")


def check_first_read(errors: list[str]) -> None:
    for md_rel, html_rel in FIRST_READ:
        md = ROOT / md_rel
        html = ROOT / html_rel
        if not md.exists():
            _fail(errors, f"先读 MD 不存在：{md_rel}")
            continue
        if not html.exists():
            _fail(errors, f"先读 HTML 不存在：{html_rel}（运行 scripts/render_docs.py）")
            continue
        if html.stat().st_mtime < md.stat().st_mtime:
            _fail(errors, f"渲染 HTML 已过期：{html_rel}（运行 scripts/render_docs.py）")


def check_map(errors: list[str]) -> None:
    text = (ROOT / "docs/00-文档地图.md").read_text(encoding="utf-8")
    for ref in sorted(set(re.findall(r"`(docs/[^`]+)`", text))):
        if ref in HISTORICAL or any(c in ref for c in ("*", "{", "}", "<", ">", "...")):
            continue
        if not (ROOT / ref).exists():
            _fail(errors, f"文档地图引用不存在：{ref}")


def check_execution_specs(errors: list[str]) -> None:
    repo_plans = ROOT / "docs/superpowers/plans"
    if repo_plans.exists():
        files = [p for p in repo_plans.rglob("*") if p.is_file()]
        if files:
            _fail(errors, "执行包仍在仓库：docs/superpowers/plans（应移到根目录 docs/superpowers）")


def main() -> int:
    errors: list[str] = []
    check_workbench(errors)
    check_first_read(errors)
    check_map(errors)
    check_execution_specs(errors)
    if errors:
        print("文档检查失败：")
        for item in errors:
            print(f" - {item}")
        return 1
    print("文档检查通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
