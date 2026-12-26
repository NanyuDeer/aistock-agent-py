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

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def load_env_files() -> None:
    """加载项目根 .env / .env.production（override=False，不覆盖已有环境变量）。

    脚本直接跑因拿不到 OPENAI_API_KEY 会报 Missing credentials；且 pydantic Settings
    在 import ``aistock_agent.config`` 时就读环境变量，所以必须在 import 之前调用。
    与 rerun_review_reports.py / replay_review_full_chain.py 同口径。
    """
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)
    load_dotenv(ROOT / ".env.production", override=False)


if __name__ == "__main__":
    # 仅 CLI 直跑时加载：被 import（如单测）时不污染进程环境变量——
    # 否则 .env.production 的配置（如 ITERATE_REPORT_MODE=manual）会泄漏给同进程其他用例
    load_env_files()

from aistock_agent.common.http_client import HttpClientPool  # noqa: E402
from aistock_agent.config import settings  # noqa: E402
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


async def _run(report_date: str, *, force: bool) -> dict[str, object]:
    """初始化独立 CLI 的 HTTP 连接池后跑 A 链路。

    脚本没有 FastAPI lifespan；不初始化 HttpClientPool 时 node_api 读写报告
    全部失败（2026-12-10 服务器实测会误报 failed，还白跑一次 LLM）。
    """
    await HttpClientPool.init(timeout=settings.http_timeout_seconds)
    try:
        return await run_iterate_report(report_date, force=force)
    finally:
        await HttpClientPool.close()


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    report_date = args.date or shanghai_today().isoformat()
    # structlog 的 PrintLogger 默认写 stdout，会把日志混进 JSON 结果；
    # 运行期间临时改道 stderr，保证 stdout 只有一行可解析的 JSON。
    original_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        result = asyncio.run(_run(report_date, force=args.force))
    finally:
        sys.stdout = original_stdout
    print(json.dumps(result, ensure_ascii=False))
    return _EXIT_CODES.get(str(result.get("status")), 1)


if __name__ == "__main__":
    raise SystemExit(main())
