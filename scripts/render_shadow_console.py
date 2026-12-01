"""CLI：扫描 RunArchive 并重生成「统一报告对比评测台」。

生产用法（服务器首次回填 / 手动刷新；日常无需手动跑——写入归档后会自动刷新）：

    python scripts/render_shadow_console.py

自定义目录：

    python scripts/render_shadow_console.py --runs-dir <runs根> --out <输出html>
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from aistock_agent.common.shadow_console import refresh_shadow_console


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="扫描 RunArchive 生成统一报告对比评测台（内部评测页，不是用户报告）"
    )
    parser.add_argument(
        "--runs-dir",
        type=Path,
        default=None,
        help="RunArchive 根目录（默认 <repo>/docs/agent-outputs/runs）",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="输出 HTML 路径（默认 <repo>/docs/统一报告对比评测台.html）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        out = refresh_shadow_console(runs_dir=args.runs_dir, out_path=args.out)
    except OSError as exc:
        print(f"[render-shadow-console] 生成失败：{exc}", file=sys.stderr)
        return 1
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
