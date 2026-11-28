"""阶段3 目录迁移：state/ 并入 memory/state/（层4 记忆与知识归位）。

用法：
    uv run python scripts/migrate_stage3.py            # dry-run
    uv run python scripts/migrate_stage3.py --apply

整包搬迁，所以用前缀替换（不是逐模块映射）：
    aistock_agent.memory.state  ->  aistock_agent.memory.state
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
PKG = REPO / "src" / "aistock_agent"

SKIP_DIRS = {"__pycache__", ".mypy_cache", ".git", ".venv", "node_modules"}

# \b 保证 state 后不接 [A-Za-z0-9_]（不会误伤 aistock_agent.state_xxx）
RE_STATE = re.compile(r"aistock_agent\.state\b")

MEMORY_DOC = '''"""层4 记忆与知识 —— 短期状态 + 长期记忆 + 缓存。

本包统一承载「记住什么」的三种生命周期：
- state/      短期状态（会话内）：AgentState，LangGraph 运行时状态
- 本层根目录   长期记忆（跨 run）：checkpointer / session_store / preferences
- cache/      缓存：进程内缓存 / Redis 连接池 / 报告与搜索缓存

边界：不推理、不取数、不写结论。分层依据见总纲 §7.10.2。
"""'''


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    apply = args.apply

    src_dir, dst_dir = PKG / "state", PKG / "memory" / "state"
    if not src_dir.exists():
        print("[FAIL] src/aistock_agent/state 不存在", file=sys.stderr)
        return 1
    if dst_dir.exists():
        print("[FAIL] 目标已存在 src/aistock_agent/memory/state", file=sys.stderr)
        return 1

    print(f"[{'APPLY' if apply else 'DRY'}] git mv state -> memory/state")
    if apply:
        subprocess.run(["git", "mv", str(src_dir), str(dst_dir)], cwd=REPO, check=True)
        (PKG / "memory" / "__init__.py").write_text(MEMORY_DOC + "\n", encoding="utf-8")
        print("       + memory/__init__.py 更新（写明三类生命周期）")

    total = touched = 0
    for base in ("src", "tests", "scripts"):
        root = REPO / base
        if not root.exists():
            continue
        for p in root.rglob("*.py"):
            if any(part in SKIP_DIRS for part in p.parts):
                continue
            try:
                text = p.read_bytes().decode("utf-8")
            except UnicodeDecodeError:
                continue
            new, n = RE_STATE.subn("aistock_agent.memory.state", text)
            if n:
                total += n
                touched += 1
                if apply:
                    p.write_bytes(new.encode("utf-8"))

    print(f"改写 {total} 处，涉及 {touched} 个文件")
    if not apply:
        print("(dry-run，加 --apply 执行)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
