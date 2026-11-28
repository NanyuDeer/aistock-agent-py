"""阶段1 路径收口：包内 data 一律走 utils/paths.py，不再靠 __file__ 层级推。

背景：迁移把文件挪了层级，``Path(__file__).parent.parent / "data"`` 会指错地方。
包内静态数据（src/aistock_agent/data/*.json）统一用 ``package_data_dir()``；
仓库产物目录仍用 ``project_root()``。

用法：
    uv run python scripts/migrate_stage1_paths.py            # dry-run
    uv run python scripts/migrate_stage1_paths.py --apply
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PKG = REPO / "src" / "aistock_agent"

# 目标文件 -> 替换后是否还需要 `from pathlib import Path`
TARGETS = [
    "tools/data/entity_recall.py",
    "tools/data/sector_aliases_store.py",
    "tools/data/sector_resolver.py",
    "services/causal_graph.py",
    "services/forward_events.py",
    "services/insight_candidate.py",
    "services/mainline_engine.py",
    "services/sector_scope.py",
]

# A. Path(__file__)[.resolve()].parent[.parent] / "data" [ / "x.json" ]
RE_PARENT_DATA = re.compile(
    r'Path\(__file__\)(?:\.resolve\(\))?\.parent(?:\.parent)?\s*/\s*"data"'
)
# B. project_root() / "src" / "aistock_agent" / "data"
RE_LONG = re.compile(r'project_root\(\)\s*/\s*"src"\s*/\s*"aistock_agent"\s*/\s*"data"')

IMPORT_LINE = "from aistock_agent.utils.paths import package_data_dir"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    total = 0
    for rel in TARGETS:
        p = PKG / rel
        if not p.exists():
            print(f"[SKIP 不存在] {rel}")
            continue
        text = p.read_text(encoding="utf-8")
        orig = text

        text, n1 = RE_PARENT_DATA.subn("package_data_dir()", text)
        text, n2 = RE_LONG.subn("package_data_dir()", text)
        n = n1 + n2
        if n == 0:
            print(f"[无匹配] {rel}")
            continue

        # ---- import 调整 ----
        needs_pkg_data = "package_data_dir()" in text
        if needs_pkg_data and IMPORT_LINE not in text:
            # 插到最后一个 aistock_agent import 之后；没有则插在 __future__ 之后
            lines = text.split("\n")
            idx = None
            for i, ln in enumerate(lines):
                if ln.startswith("from aistock_agent.") or ln.startswith("import aistock_agent"):
                    idx = i
            if idx is None:
                for i, ln in enumerate(lines):
                    if ln.startswith("from __future__"):
                        idx = i
            if idx is None:
                raise SystemExit(f"{rel}: 找不到 import 插入点")
            lines.insert(idx + 1, IMPORT_LINE)
            text = "\n".join(lines)

        # project_root 若不再使用则移除其 import
        if "project_root" not in re.sub(r"from aistock_agent\.utils\.paths import[^\n]*", "", text):
            text = re.sub(
                r"^from aistock_agent\.utils\.paths import project_root[ \t]*\r?\n",
                "",
                text,
                flags=re.MULTILINE,
            )

        # Path 若不再使用则移除 `from pathlib import Path`
        body = re.sub(r"^from pathlib import Path[ \t]*\r?\n", "", text, flags=re.MULTILINE)
        if not re.search(r"\bPath\b", body):
            text = body

        print(f"[{n} 处] {rel}")
        if args.apply:
            p.write_text(text, encoding="utf-8")
        total += n

    print(f"\n合计 {total} 处")
    if not args.apply:
        print("(dry-run，加 --apply 执行)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
