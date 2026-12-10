"""手动触发 iterate A 链路（只写报告，不发邮件、不发广播）。

用法（服务器仓库根目录，使用服务器 venv）：
    .venv/bin/python scripts/trigger_iterate.py --date 2026-12-10 [--force]

退出码：
    0 = ok / already_exists
    1 = failed
    2 = in_progress
    3 = not_ready（当天 full 快照还没就绪）

stdout 固定输出 run_iterate_report 的 JSON 结果。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from aistock_agent.domain.jobs import run_iterate_report  # noqa: E402
from aistock_agent.utils.date import shanghai_today  # noqa: E402

_EXIT_CODES = {
    "ok": 0,
    "already_exists": 0,
    "failed": 1,
    "in_progress": 2,
    "not_ready": 3,
}


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="手动触发 iterate A 链路（只写报告）")
    parser.add_argument(
        "--date",
        default=None,
        help="报告日期 YYYY-MM-DD；缺省为上海今天",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="已有可追溯报告时强制重跑",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    report_date = args.date or shanghai_today().isoformat()
    result = asyncio.run(run_iterate_report(report_date, force=args.force))
    print(json.dumps(result, ensure_ascii=False))
    return _EXIT_CODES.get(str(result.get("status")), 1)


if __name__ == "__main__":
    raise SystemExit(main())
