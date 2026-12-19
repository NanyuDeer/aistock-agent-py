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

from aistock_agent.common.m4_eval import check_public_leaks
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
    parser.add_argument(
        "--m4-archive-root",
        type=Path,
        default=None,
        help="M4 共享归档根（默认读 AISTOCK_M4_ARCHIVE_ROOT）",
    )
    parser.add_argument(
        "--formal-results-dir",
        type=Path,
        action="append",
        default=None,
        help="formal 打包成功结果目录，可多次指定（默认读 AISTOCK_M4_FORMAL_ROOT）",
    )
    parser.add_argument(
        "--m4-private-root",
        type=Path,
        default=None,
        help="M4 私有区根（默认读 AISTOCK_M4_PRIVATE_ROOT，或归档根同级 private/）；锁分前只从其中读取匿名 X/Y 对照",
    )
    parser.add_argument(
        "--leak-check-private-dir",
        type=Path,
        action="append",
        default=None,
        help="公开产物泄漏检查：传入私有目录（可多次），命中则返回 2",
    )
    parser.add_argument(
        "--workbench",
        type=Path,
        default=None,
        help="泄漏检查覆盖的工作台 HTML（可选）",
    )
    parser.add_argument(
        "--scoring-locked",
        action="store_true",
        help="评分已锁定（仍需 formal 独立交易日 >= 6 且组长确认揭盲后才发布具名对照）",
    )
    parser.add_argument(
        "--unblind-confirmed",
        action="store_true",
        help="组长已确认揭盲（需与 --scoring-locked 且满 6 个独立交易日同时满足）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        out = refresh_shadow_console(
            runs_dir=args.runs_dir,
            out_path=args.out,
            m4_archive_root=args.m4_archive_root,
            formal_results_dirs=args.formal_results_dir,
            m4_private_root=args.m4_private_root,
            scoring_locked=True if args.scoring_locked else None,
            unblind_confirmed=True if args.unblind_confirmed else None,
        )
    except OSError as exc:
        print(f"[render-shadow-console] 生成失败：{exc}", file=sys.stderr)
        return 1
    leaks: list[str] = []
    if args.leak_check_private_dir:
        leaks = check_public_leaks(
            html_path=out,
            runs_dir=args.runs_dir,
            workbench_path=args.workbench,
            private_dirs=args.leak_check_private_dir,
        )
    print(out)
    if leaks:
        print("公开产物泄漏检查命中：", file=sys.stderr)
        for hit in leaks:
            print(f"  - {hit}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
