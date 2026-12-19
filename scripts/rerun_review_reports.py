"""任务 7 收尾：服务器端历史 review 报告重跑脚本（补齐五问字段）。

对指定历史交易日，用 ``docs/agent-outputs/review`` 下的归档 facts 快照重跑
``run_review(..., persist=True)``，把新五问字段（含节点 14 ``judgment_verification``、
节点 11 ``stop_check`` 等）写回生产 review 行。写入前逐日完整备份原行到
``out_dir/backup-<date>.json``，供回滚；重跑后回读校验五问（V1–V19/TB-1/2/4/5）。

环境变量必须在 import ``aistock_agent`` 之前加载（``settings`` 在 import 时读取 env）：
本模块不顶层 import ``aistock_agent``，并在 ``main`` 与默认依赖真正触发导入前调用
``load_env_files()`` 加载项目 ``.env`` 与 ``.env.production``（``override=False``），
确保服务器 ``.env.production`` 中的 ``METHOD_CARD_DRIVE_ENABLED``、
``PREDICTION_FORESIGHT_ENABLED=true``、``REVIEW_SHADOW_FULL_CHAIN=true`` 等开关生效。

用法::

    cd /home/aistock/aistock-agent-py
    # 先 dry-run 看计划（只加载快照，不触网不写库）
    .venv/bin/python scripts/rerun_review_reports.py
    # 确认后执行重跑（会备份并覆盖生产 review 行）
    .venv/bin/python scripts/rerun_review_reports.py --execute
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import traceback
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from aistock_agent.agents.workers.review import ReviewRunResult
    from aistock_agent.schemas.market_trace import MarketTraceSnapshot

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATES = "2026-12-14,2026-12-15,2026-12-16,2026-12-17,2026-12-18"
DEFAULT_FACTS_DIR = ROOT / "docs" / "agent-outputs" / "review"
DEFAULT_OUT_DIR = (
    ROOT / "docs" / "agent-outputs" / "reruns" / "2026-12-19" / "rerun-five-questions"
)
#: 单日失败后的最大重试次数（不含首次；用户既定规则：最多重试 2 次）。
RETRY_LIMIT = 2


# ============================================================================
# 环境加载（必须在 import aistock_agent 之前）
# ============================================================================


def load_env_files() -> None:
    """加载项目 .env 与 .env.production（均不覆盖已有环境变量）。"""
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env", override=False)
    load_dotenv(ROOT / ".env.production", override=False)


if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.replay_review_full_chain import check_five_questions, load_snapshot  # noqa: E402

# ============================================================================
# 类型与纯辅助
# ============================================================================

SnapshotKind = Literal["quick", "full"]


class ReportFetcher(Protocol):
    """按日期读取服务器 review 报告（返回完整行 dict 或 None）。"""

    async def __call__(self, date_str: str) -> Mapping[str, object] | None: ...


class ReviewRunner(Protocol):
    """按日期 + 归档快照重跑 review（生产默认走 run_review persist=True）。"""

    async def __call__(
        self,
        *,
        report_date: str,
        snapshot_kind: SnapshotKind,
        snapshot: MarketTraceSnapshot,
    ) -> ReviewRunResult: ...


def parse_dates(raw: str) -> list[str]:
    """解析逗号分隔日期，校验 ISO 格式并按升序去重返回。"""
    parsed: set[str] = set()
    for item in raw.split(","):
        text = item.strip()
        if not text:
            continue
        try:
            parsed.add(date.fromisoformat(text).isoformat())
        except ValueError as exc:
            raise ValueError(f"非法日期：{text!r}") from exc
    if not parsed:
        raise ValueError("--dates 不能为空")
    return sorted(parsed)


def snapshot_kind_for(snapshot: object) -> SnapshotKind:
    """snapshot_id 含 quick 判 quick，其余默认 full。"""
    snapshot_id = str(getattr(snapshot, "snapshot_id", "") or "")
    return "quick" if "quick" in snapshot_id else "full"


def load_rerun_snapshot(date_str: str, *, facts_dir: Path) -> object:
    """优先选该日全量归档快照（``trace-YYYYMMDD-*``），找不到再回退 ``load_snapshot``。

    为什么不能直接用 ``load_snapshot``：它按 ``phenomenon_status=detected`` 优先排序，
    无显著现象的交易日会选中 quick 快照；而 ``run_review(snapshot_kind="quick",
    persist=True)`` 看到已有 full 报告会直接返回 skipped（不重写五问）。生产重跑既要
    覆盖原有 full 行，就必须优先用 full 快照。
    """
    compact = date_str.replace("-", "")
    candidates = sorted(
        (facts_dir.glob(f"trace-{compact}-*facts.json")),
        key=lambda item: item.name,
        reverse=True,
    )
    for path in candidates:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            snapshot = _validate_snapshot(raw)
        except Exception:  # noqa: BLE001 - 单份坏文件跳过，继续找
            continue
        if str(getattr(snapshot, "trade_date", "")) == date_str:
            return snapshot
    return load_snapshot(date_str, facts_dir=facts_dir)


def _validate_snapshot(raw: object) -> object:
    """按 ``MarketTraceSnapshot`` 校验归档 JSON（惰性 import 避免顶层导入 settings）。"""
    from aistock_agent.schemas.market_trace import MarketTraceSnapshot

    return MarketTraceSnapshot.model_validate(raw)


def report_content_mapping(report: object) -> Mapping[str, object] | None:
    """从未知形状的报告行里取 content mapping（兼容 JSON 字符串）。"""
    if not isinstance(report, Mapping):
        return None
    content = report.get("content")
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except (TypeError, ValueError):
            return None
    return content if isinstance(content, Mapping) else None


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


# ============================================================================
# 默认依赖（真实服务器）：Node API 读取 + run_review 写库 + HTTP 连接池
# ============================================================================


async def _default_fetcher(date_str: str) -> Mapping[str, object] | None:
    load_env_files()
    from aistock_agent.tools.data.data_client import node_api

    return await node_api.get_analysis_report_quiet("review", date_str)


async def _default_runner(
    *,
    report_date: str,
    snapshot_kind: SnapshotKind,
    snapshot: MarketTraceSnapshot,
) -> ReviewRunResult:
    load_env_files()
    from aistock_agent.agents.workers.review import run_review

    return await run_review(
        report_date=report_date,
        snapshot_kind=snapshot_kind,
        trace_id=f"rerun-five-questions:{report_date}",
        snapshot_override=snapshot,
        persist=True,
    )


async def _default_init_pool() -> None:
    """初始化 HTTP 与 Redis 连接池。

    persist=True 写库前 ``run_review`` 会调用 ``set_cached_review``，它依赖
    ``RedisPool`` 单例；只初始化 HttpClientPool 会让缓存写入抛
    ``RedisPool not initialized`` → run_review 返回 degraded（2026-12-19 实测）。
    """
    load_env_files()
    from aistock_agent.common.http_client import HttpClientPool
    from aistock_agent.config import settings
    from aistock_agent.memory.cache.redis_pool import RedisPool

    await HttpClientPool.init(timeout=settings.http_timeout_seconds)
    try:
        await RedisPool.init(settings.redis_url, settings.redis_max_connections)
    except Exception:
        await HttpClientPool.close()
        raise


async def _default_close_pool() -> None:
    from aistock_agent.common.http_client import HttpClientPool
    from aistock_agent.memory.cache.redis_pool import RedisPool

    try:
        await RedisPool.close()
    finally:
        await HttpClientPool.close()


# ============================================================================
# dry-run 计划
# ============================================================================


def build_dry_run_plan(dates: Sequence[str], *, facts_dir: Path) -> tuple[list[dict[str, object]], bool]:
    """仅加载归档快照生成计划（不触网、不落盘）；返回 (plan, 全部可用)。"""
    plan: list[dict[str, object]] = []
    all_ok = True
    for date_str in sorted(dates):
        entry: dict[str, object] = {"date": date_str}
        try:
            snapshot = load_rerun_snapshot(date_str, facts_dir=facts_dir)
            entry.update(
                {
                    "status": "ready",
                    "snapshot_id": snapshot.snapshot_id,
                    "snapshot_kind": snapshot_kind_for(snapshot),
                    "trade_date": snapshot.trade_date,
                    "phenomenon_status": snapshot.phenomenon_discovery.status,
                }
            )
        except Exception as exc:  # noqa: BLE001 - 计划阶段汇总所有失败，不中途退出
            all_ok = False
            entry.update({"status": "failed", "error": f"{type(exc).__name__}: {exc}"})
        plan.append(entry)
    return plan, all_ok


# ============================================================================
# execute：逐日备份 → 重跑 → 回读校验 → 摘要
# ============================================================================


async def _process_date(
    date_str: str,
    *,
    facts_dir: Path,
    out_dir: Path,
    fetcher: ReportFetcher,
    runner: ReviewRunner,
    retry_limit: int,
) -> dict[str, object]:
    """处理单个交易日；任何失败都记录到当日摘要并返回，不向上抛。"""
    started = time.monotonic()
    summary: dict[str, object] = {
        "date": date_str,
        "status": "failed",
        "attempts": 0,
        "errors": [],
        "snapshot_id": None,
        "snapshot_kind": None,
        "backup_path": None,
        "five_questions_check": None,
        "judgment_verification_present": False,
        "stop_check_present": False,
    }
    errors: list[str] = []
    summary["errors"] = errors

    def _finish() -> dict[str, object]:
        summary["duration_seconds"] = round(time.monotonic() - started, 3)
        _write_json(out_dir / f"summary-{date_str}.json", summary)
        return summary

    # 1) 加载该日归档快照（优先 full，避免 quick 遇到已有 full 报告被 skip）
    try:
        snapshot = load_rerun_snapshot(date_str, facts_dir=facts_dir)
    except Exception as exc:  # noqa: BLE001 - 单日失败记录后继续后一日
        errors.append(f"load_snapshot: {type(exc).__name__}: {exc}")
        return _finish()
    kind = snapshot_kind_for(snapshot)
    summary["snapshot_id"] = snapshot.snapshot_id
    summary["snapshot_kind"] = kind

    # 2) 写入前先完整备份原行（备份失败则不覆盖生产，避免无法回滚）
    try:
        current_report = await fetcher(date_str)
    except Exception as exc:  # noqa: BLE001 - 无备份不写库
        errors.append(f"backup_fetch: {type(exc).__name__}: {exc}")
        return _finish()
    if current_report is not None:
        backup_path = out_dir / f"backup-{date_str}.json"
        # 备份文件已存在说明之前已保存原始行：保留最初备份，不覆盖回滚凭证
        if not backup_path.exists():
            _write_json(backup_path, current_report)
        summary["backup_path"] = str(backup_path)

    # 3) 最多尝试 1 + retry_limit 次；成功后回读校验五问
    for attempt in range(1, retry_limit + 2):
        summary["attempts"] = attempt
        try:
            result = await runner(
                report_date=date_str,
                snapshot_kind=kind,
                snapshot=snapshot,
            )
        except Exception as exc:  # noqa: BLE001 - 单次尝试失败可重试
            errors.append(f"attempt {attempt} runner: {type(exc).__name__}: {exc}")
            continue
        status = getattr(result, "status", None)
        if status != "ok":
            errors.append(f"attempt {attempt} run_review status={status!r} != 'ok'")
            continue
        try:
            saved_report = await fetcher(date_str)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"attempt {attempt} reread_fetch: {type(exc).__name__}: {exc}")
            continue
        content = report_content_mapping(saved_report)
        five_questions = content.get("five_questions") if content is not None else None
        if not isinstance(five_questions, Mapping):
            errors.append(
                f"attempt {attempt} saved report missing content.five_questions"
            )
            continue
        checks = check_five_questions(dict(five_questions), expect_date=date_str)
        summary["five_questions_check"] = checks
        if not checks.get("ok"):
            errors.append(
                f"attempt {attempt} five_questions check failed: {checks.get('failures')}"
            )
            continue
        summary["judgment_verification_present"] = (
            five_questions.get("judgment_verification") is not None
        )
        summary["stop_check_present"] = five_questions.get("stop_check") is not None
        summary["status"] = "ok"
        break

    return _finish()


async def execute_reruns(
    dates: Sequence[str],
    *,
    facts_dir: Path,
    out_dir: Path,
    fetcher: ReportFetcher,
    runner: ReviewRunner,
    init_pool: Callable[[], Awaitable[None]] | None = None,
    close_pool: Callable[[], Awaitable[None]] | None = None,
    retry_limit: int = RETRY_LIMIT,
) -> dict[str, object]:
    """按日期升序执行重跑；任何一日失败不阻断后续日期，最终汇总 ok=False。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    pool_init = init_pool or _default_init_pool
    pool_close = close_pool or _default_close_pool
    ordered = sorted(dates)
    results: list[dict[str, object]] = []
    await pool_init()
    try:
        for date_str in ordered:
            results.append(
                await _process_date(
                    date_str,
                    facts_dir=facts_dir,
                    out_dir=out_dir,
                    fetcher=fetcher,
                    runner=runner,
                    retry_limit=retry_limit,
                )
            )
    finally:
        await pool_close()

    failed_dates = [
        str(result.get("date"))
        for result in results
        if result.get("status") != "ok"
    ]
    summary: dict[str, object] = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "dates": ordered,
        "facts_dir": str(facts_dir),
        "out_dir": str(out_dir),
        "retry_limit": retry_limit,
        "ok": not failed_dates,
        "failed_dates": failed_dates,
        "results": results,
    }
    _write_json(out_dir / "summary.json", summary)
    return summary


# ============================================================================
# CLI
# ============================================================================


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="任务 7 收尾：历史 review 报告重跑并补齐五问字段（先备份再写库）"
    )
    parser.add_argument("--dates", default=DEFAULT_DATES)
    parser.add_argument("--facts-dir", type=Path, default=DEFAULT_FACTS_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument(
        "--execute",
        action="store_true",
        help="执行重跑并写生产（不加时为 dry-run：只加载快照、打印计划，不写库）",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    fetcher: ReportFetcher | None = None,
    runner: ReviewRunner | None = None,
    configure: bool = True,
) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    try:
        dates = parse_dates(str(args.dates))
        facts_dir = Path(args.facts_dir)
        out_dir = Path(args.out_dir)
        if configure:
            load_env_files()
        if not args.execute:
            plan, all_ok = build_dry_run_plan(dates, facts_dir=facts_dir)
            print(
                json.dumps(
                    {
                        "mode": "dry-run",
                        "dates": dates,
                        "facts_dir": str(facts_dir),
                        "out_dir": str(out_dir),
                        "plan": plan,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0 if all_ok else 1
        summary = asyncio.run(
            execute_reruns(
                dates,
                facts_dir=facts_dir,
                out_dir=out_dir,
                fetcher=fetcher or _default_fetcher,
                runner=runner or _default_runner,
            )
        )
        raw_results = summary.get("results")
        results_payload: list[dict[str, object]] = []
        if isinstance(raw_results, list):
            for result in raw_results:
                if isinstance(result, Mapping):
                    results_payload.append(
                        {
                            "date": result.get("date"),
                            "status": result.get("status"),
                            "attempts": result.get("attempts"),
                            "errors": result.get("errors"),
                        }
                    )
        print(
            json.dumps(
                {
                    "mode": "execute",
                    "ok": summary.get("ok"),
                    "failed_dates": summary.get("failed_dates"),
                    "out_dir": str(out_dir),
                    "results": results_payload,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if summary.get("ok") else 1
    except Exception:  # noqa: BLE001 - 脚本顶层：打印根因并以非零退出
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
