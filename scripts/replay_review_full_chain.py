"""任务 7 服务器端真实 LLM 影子全链回放（1 个历史交易日）。

在服务器（合并本分支后）对一个历史日期的归档 ``MarketTraceSnapshot`` 跑真实 LLM 的
完整 review 影子全链：主 prompt 新五问字段 + 影子研究/充分性补证/独立反证/局部回改/
协作/单写者/stop_check/投影。回放模式 ``persist=False``：**不写生产 review 行、不写缓存、
不写生产归档**，产物只落 ``--out-dir``（默认
``docs/agent-outputs/reruns/2026-12-19/<date>/``）。

环境变量必须在 import ``aistock_agent`` 之前设置（``settings`` 在 import 时读取 env）：
- 影子全链：``REVIEW_SHADOW_FULL_CHAIN=true``、``REVIEW_RESEARCH_SHADOW=true``、
  ``REVIEW_SHADOW_FULL_REPORT=true``；
- 主链开关保持关闭：``REVIEW_ON_DEMAND_SEARCH=false``、
  ``REVIEW_SUFFICIENCY_GATE_ENABLED=false``、``REVIEW_V4_ENHANCEMENT=false``、
  ``REVIEW_LOCAL_REVISION=false``、``REVIEW_COLLABORATION_ENABLED=false``；
- ``PREDICTION_FORESIGHT_ENABLED`` 不改。

用法::

    cd /home/aistock/aistock-agent-py
    .venv/bin/python scripts/replay_review_full_chain.py --date 2026-12-10
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import traceback
from collections.abc import Callable, Coroutine, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from aistock_agent.agents.workers.review import ReviewRunResult
    from aistock_agent.schemas.market_trace import MarketTraceSnapshot

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_DATE = "2026-12-10"
DEFAULT_FACTS_DIR = ROOT / "docs" / "agent-outputs" / "review"
DEFAULT_OUT_ROOT = ROOT / "docs" / "agent-outputs" / "reruns" / "2026-12-19"

#: 本进程内强制设置的开关（保证真实 LLM 影子全链跑通且用户可见主链不变）。
FORCED_ENV: dict[str, str] = {
    "REVIEW_SHADOW_FULL_CHAIN": "true",
    "REVIEW_RESEARCH_SHADOW": "true",
    "REVIEW_SHADOW_FULL_REPORT": "true",
    "REVIEW_ON_DEMAND_SEARCH": "false",
    "REVIEW_SUFFICIENCY_GATE_ENABLED": "false",
    "REVIEW_V4_ENHANCEMENT": "false",
    "REVIEW_LOCAL_REVISION": "false",
    "REVIEW_COLLABORATION_ENABLED": "false",
}

SETTINGS_ATTRS: tuple[tuple[str, str], ...] = (
    ("REVIEW_SHADOW_FULL_CHAIN", "review_shadow_full_chain"),
    ("REVIEW_RESEARCH_SHADOW", "review_research_shadow"),
    ("REVIEW_SHADOW_FULL_REPORT", "review_shadow_full_report"),
    ("REVIEW_ON_DEMAND_SEARCH", "review_on_demand_search"),
    ("REVIEW_SUFFICIENCY_GATE_ENABLED", "review_sufficiency_gate_enabled"),
    ("REVIEW_V4_ENHANCEMENT", "review_v4_enhancement"),
    ("REVIEW_LOCAL_REVISION", "review_local_revision"),
    ("REVIEW_COLLABORATION_ENABLED", "review_collaboration_enabled"),
    ("PREDICTION_FORESIGHT_ENABLED", "prediction_foresight_enabled"),
)


# ============================================================================
# 环境加载（必须在 import aistock_agent 之前）
# ============================================================================


def load_env_files() -> None:
    """按项目脚本惯例加载 .env 与 .env.production（不覆盖已有环境变量）。"""
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
    load_dotenv(ROOT / ".env.production", override=False)


def configure_environment() -> dict[str, str]:
    """加载 .env 后强制本进程影子全链开关；返回实际写入的 env。"""
    load_env_files()
    for key, value in FORCED_ENV.items():
        os.environ[key] = value
    return dict(FORCED_ENV)


def print_effective_settings() -> dict[str, bool]:
    """打印 settings 中相关开关的实际生效值（验证 env 在 import 前生效）。"""
    from aistock_agent.config import settings

    effective: dict[str, bool] = {}
    for env_key, attr in SETTINGS_ATTRS:
        value = bool(getattr(settings, attr, False))
        effective[env_key] = value
    print(json.dumps({"effective_settings": effective}, ensure_ascii=False))
    return effective


# ============================================================================
# 快照加载与五问检查（纯函数，可单测）
# ============================================================================


def load_snapshot(
    date_str: str,
    *,
    facts_file: Path | None = None,
    facts_dir: Path = DEFAULT_FACTS_DIR,
) -> MarketTraceSnapshot:
    """加载指定历史日的归档快照；只在同日的 facts 文件中选最合适的一份。

    选择优先级：``phenomenon_discovery.status == detected`` → ``captured_at`` 更新 →
    文件名。解析失败/日期不一致的候选记录后继续找；找不到抛出明确异常。
    """
    from pydantic import ValidationError

    from aistock_agent.schemas.market_trace import MarketTraceSnapshot

    if facts_file is not None:
        raw = json.loads(Path(facts_file).read_text(encoding="utf-8"))
        try:
            snapshot = MarketTraceSnapshot.model_validate(raw)
        except ValidationError as exc:
            raise ValueError(f"facts 文件解析失败 {facts_file}: {exc}") from exc
        if snapshot.trade_date != date_str:
            raise ValueError(
                f"facts 文件 {facts_file} trade_date={snapshot.trade_date} 与 --date {date_str} 不一致"
            )
        return snapshot

    compact = date_str.replace("-", "")
    candidates: set[Path] = set()
    if facts_dir.is_dir():
        for pattern in (f"trace*-{compact}*facts.json", f"*{compact}*facts.json"):
            candidates.update(p for p in facts_dir.glob(pattern) if p.is_file())
    ordered = sorted(candidates, key=lambda item: item.name, reverse=True)
    errors: list[str] = []
    best: tuple[tuple[int, float, str], MarketTraceSnapshot] | None = None
    for path in ordered:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            snapshot = MarketTraceSnapshot.model_validate(raw)
        except (OSError, ValueError, ValidationError) as exc:
            errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
            continue
        if snapshot.trade_date != date_str:
            errors.append(f"{path.name}: trade_date={snapshot.trade_date} != {date_str}")
            continue
        detected = 1 if snapshot.phenomenon_discovery.status == "detected" else 0
        rank = (detected, snapshot.captured_at.timestamp(), path.name)
        if best is None or rank > best[0]:
            best = (rank, snapshot)
    if best is None:
        detail = "；".join(errors) if errors else "目录下无匹配 facts 文件"
        raise FileNotFoundError(
            f"未找到 {date_str} 的可用 facts 快照（目录 {facts_dir}）：{detail}"
        )
    return best[1]


def check_five_questions(payload: object, *, expect_date: str) -> dict[str, object]:
    """校验五问 payload（TB-1/2/4/5 + V1–V19）并返回关键检查摘要。"""
    from pydantic import ValidationError

    from aistock_agent.schemas.top_level_contract import (
        JudgmentEnvelope,
        contains_precise_pricing_percentage,
    )

    failures: list[str] = []
    q_status: dict[str, str | None] = {}
    depth_payload: dict[str, object] = {}
    q3_missing_has_code = False
    q4_non_empty = False
    q4_no_precise_pct = False

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "failures": ["five_questions 缺失或不是 JSON object"],
            "q_status": q_status,
            "transmission_depth": depth_payload,
            "q3_missing_has_code": False,
            "q4_statements_non_empty": False,
            "q4_no_precise_percentage": False,
            "v1_v19": False,
        }

    if payload.get("schema_version") != "five_questions.v1":
        failures.append(f"schema_version={payload.get('schema_version')!r} != five_questions.v1")
    if payload.get("date") != expect_date:
        failures.append(f"payload.date={payload.get('date')!r} != {expect_date}")

    v1_v19 = True
    try:
        JudgmentEnvelope.model_validate(payload.get("judgment"))
    except (ValidationError, ValueError) as exc:
        v1_v19 = False
        failures.append(f"V1–V19 校验失败：{type(exc).__name__}: {exc}")

    raw_view = payload.get("questions_view")
    view = raw_view if isinstance(raw_view, list) else []
    by_key: dict[str, dict[str, object]] = {}
    for item in view:
        if isinstance(item, dict):
            by_key[str(item.get("key") or "")] = item
    expected = ["world_change", "transmission", "expectation", "pricing", "regime_break"]
    if list(by_key.keys()) != expected:
        failures.append(f"五问顺序/集合不符：{list(by_key.keys())}")

    for key in expected:
        item = by_key.get(key) or {}
        status = item.get("status")
        q_status[key] = str(status) if isinstance(status, str) else None
        if not isinstance(status, str) or not status:
            failures.append(f"TB-1：问题 {key} 缺少 status")
            continue
        missing = item.get("missing")
        if status == "insufficient" and not (
            isinstance(missing, list) and [m for m in missing if str(m).strip()]
        ):
            failures.append(f"TB-1：问题 {key} insufficient 但 missing 为空")

    expectation = by_key.get("expectation") or {}
    exp_missing = expectation.get("missing")
    q3_missing_has_code = (
        expectation.get("status") == "insufficient"
        and isinstance(exp_missing, list)
        and "official_release_proof_unavailable" in [str(m) for m in exp_missing]
    )
    if not q3_missing_has_code:
        failures.append(
            "TB-2：Q3 必须 insufficient 且 missing 含 official_release_proof_unavailable"
        )

    transmission = by_key.get("transmission") or {}
    raw_depth = transmission.get("transmission_depth")
    depth_payload = dict(raw_depth) if isinstance(raw_depth, dict) else {}
    depth_value = depth_payload.get("depth")
    raw_chain = depth_payload.get("chain")
    chain = (
        [str(item).strip() for item in raw_chain if str(item).strip()]
        if isinstance(raw_chain, list)
        else []
    )
    if depth_value not in {"fact", "mechanism", "flow"}:
        failures.append(f"TB-4：Q2 depth 非法：{depth_value!r}")
    if depth_value == "flow" and len(chain) < 3:
        failures.append(f"TB-4：Q2 flow 链环数 {len(chain)} < 3")

    pricing = by_key.get("pricing") or {}
    raw_pricing = pricing.get("pricing")
    pricing_dict = raw_pricing if isinstance(raw_pricing, dict) else {}
    values = [
        pricing_dict.get("priced_in"),
        pricing_dict.get("not_priced_in"),
        pricing_dict.get("repricing_trigger"),
    ]
    q4_non_empty = all(isinstance(value, str) and bool(value.strip()) for value in values)
    if not q4_non_empty:
        failures.append("TB-5：Q4 三句 pricing 存在空值")
    q4_no_precise_pct = not any(
        isinstance(value, str) and contains_precise_pricing_percentage(value)
        for value in values
    )
    if not q4_no_precise_pct:
        failures.append("TB-5/V19：Q4 pricing 含精确百分比表述")

    return {
        "ok": not failures,
        "failures": failures,
        "q_status": q_status,
        "transmission_depth": depth_payload,
        "q3_missing_has_code": q3_missing_has_code,
        "q4_statements_non_empty": q4_non_empty,
        "q4_no_precise_percentage": q4_no_precise_pct,
        "v1_v19": v1_v19,
    }


def assert_five_questions(payload: object, *, expect_date: str) -> dict[str, object]:
    """检查五问；任一失败抛 AssertionError（供脚本与单测显式断言）。"""
    result = check_five_questions(payload, expect_date=expect_date)
    if not result.get("ok"):
        failures = result.get("failures")
        detail = "；".join(str(item) for item in failures) if isinstance(failures, list) else ""
        raise AssertionError(f"五问校验失败：{detail}")
    return result


# ============================================================================
# 产物落盘与摘要
# ============================================================================


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def build_summary(
    *,
    date_str: str,
    result: ReviewRunResult,
    checks: Mapping[str, object],
    duration_seconds: float,
) -> dict[str, object]:
    """构造可写入验收记录的 summary（含五问关键检查与影子全链审计）。"""
    shadow_audit = result.shadow_audit if isinstance(result.shadow_audit, dict) else None
    audit = shadow_audit or {}
    refutation_present = result.refutation is not None
    return {
        "date": date_str,
        "status": result.status,
        "duration_seconds": round(duration_seconds, 3),
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "tokens": result.tokens,
        "ledger_entries": result.ledger_entries,
        "five_questions_check": dict(checks),
        "q_status": checks.get("q_status"),
        "transmission_depth": checks.get("transmission_depth"),
        "q3_missing_has_official_code": checks.get("q3_missing_has_code"),
        "q4_statements_non_empty": checks.get("q4_statements_non_empty"),
        "q4_no_precise_percentage": checks.get("q4_no_precise_percentage"),
        "candidate_valid": audit.get("shadow_status") == "valid",
        "shadow_status": audit.get("shadow_status"),
        "gap_rounds": audit.get("gap_rounds"),
        "sufficiency_passed": audit.get("sufficiency_passed"),
        "stop_check": audit.get("stop_check"),
        "stop_check_passed": audit.get("stop_check_passed"),
        "writer_applied": audit.get("writer_applied"),
        "revision_events": audit.get("revision_events"),
        "refutation_overall": audit.get("refutation_overall"),
        "refutation_present": refutation_present,
        "collaboration": audit.get("collaboration"),
        "shadow_audit": shadow_audit,
        "note": "回放模式 persist=False：未写生产 review 行/缓存/生产归档；产物仅落 out-dir",
    }


def write_replay_outputs(
    out_dir: Path,
    *,
    date_str: str,
    result: ReviewRunResult,
    checks: Mapping[str, object],
    duration_seconds: float,
) -> dict[str, object]:
    """把回放产物写入 out-dir（不触碰生产 DB/缓存/归档）。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "baseline_markdown.md").write_text(result.markdown, encoding="utf-8")
    _write_json(out_dir / "snapshot.json", result.snapshot)
    _write_json(out_dir / "trace.json", result.trace)
    _write_json(out_dir / "five_questions.json", result.five_questions)
    _write_json(out_dir / "shadow_audit.json", result.shadow_audit)
    if result.refutation is not None:
        _write_json(out_dir / "refutation.json", result.refutation)
    summary = build_summary(
        date_str=date_str,
        result=result,
        checks=checks,
        duration_seconds=duration_seconds,
    )
    _write_json(out_dir / "summary.json", summary)
    return summary


# ============================================================================
# 默认执行器（真实 LLM）与 CLI
# ============================================================================


async def run_replay_with_review(
    date_str: str,
    snapshot: MarketTraceSnapshot,
) -> ReviewRunResult:
    """调用 ``run_review(snapshot_override=..., persist=False)`` 跑完整影子全链。

    回放模式 persist=False 仍会在 ``_compute_cross_period`` 里通过 ``node_api`` 只读
    历史归档；独立脚本没有 FastAPI lifespan，必须先初始化 ``HttpClientPool``，
    否则日志会持续出现 ``node_api_unexpected_error HttpClientPool not initialized``。
    """
    from aistock_agent.agents.workers.review import run_review
    from aistock_agent.common.http_client import HttpClientPool
    from aistock_agent.config import settings

    snapshot_kind: Literal["quick", "full"] = (
        "quick" if "quick" in snapshot.snapshot_id else "full"
    )
    await HttpClientPool.init(timeout=settings.http_timeout_seconds)
    try:
        return await run_review(
            report_date=date_str,
            snapshot_kind=snapshot_kind,
            trace_id=f"replay-full-chain:{date_str}",
            snapshot_override=snapshot,
            persist=False,
        )
    finally:
        await HttpClientPool.close()


Runner = Callable[
    [str, "MarketTraceSnapshot"],
    Coroutine[object, object, "ReviewRunResult"],
]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="任务 7：服务器端 1 个历史日真实 LLM 影子全链回放（不写生产）"
    )
    parser.add_argument("--date", default=DEFAULT_DATE)
    parser.add_argument("--facts-file", type=Path, default=None)
    parser.add_argument("--facts-dir", type=Path, default=DEFAULT_FACTS_DIR)
    parser.add_argument("--out-dir", type=Path, default=None)
    parser.add_argument(
        "--print-payload",
        action="store_true",
        help="额外在 stdout 打印完整 summary JSON（默认已打印精简摘要）",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    runner: Runner | None = None,
    configure: bool = True,
) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    date_str = str(args.date)
    out_dir = Path(args.out_dir) if args.out_dir else DEFAULT_OUT_ROOT / date_str
    try:
        if configure:
            configure_environment()
        snapshot = load_snapshot(
            date_str,
            facts_file=Path(args.facts_file) if args.facts_file else None,
            facts_dir=Path(args.facts_dir),
        )
        print(
            json.dumps(
                {
                    "date": date_str,
                    "snapshot_id": snapshot.snapshot_id,
                    "phenomenon_status": snapshot.phenomenon_discovery.status,
                    "out_dir": str(out_dir),
                },
                ensure_ascii=False,
            )
        )
        if configure:
            print_effective_settings()
        active_runner: Runner = runner if runner is not None else run_replay_with_review
        started = time.monotonic()
        result: ReviewRunResult = asyncio.run(active_runner(date_str, snapshot))
        duration = time.monotonic() - started
        checks = check_five_questions(result.five_questions, expect_date=date_str)
        summary = write_replay_outputs(
            out_dir,
            date_str=date_str,
            result=result,
            checks=checks,
            duration_seconds=duration,
        )
        print(
            json.dumps(
                {
                    "status": result.status,
                    "out_dir": str(out_dir),
                    "five_questions_ok": bool(checks.get("ok")),
                    "failures": checks.get("failures"),
                    "candidate_valid": summary.get("candidate_valid"),
                    "gap_rounds": summary.get("gap_rounds"),
                    "writer_applied": summary.get("writer_applied"),
                    "refutation_overall": summary.get("refutation_overall"),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if args.print_payload:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        if result.status != "ok":
            print(f"回放失败：status={result.status}", file=sys.stderr)
            return 1
        if not checks.get("ok"):
            print("五问校验失败：", file=sys.stderr)
            failures = checks.get("failures")
            if isinstance(failures, list):
                for failure in failures:
                    print(f"  - {failure}", file=sys.stderr)
            return 1
        return 0
    except Exception:  # noqa: BLE001 - 脚本顶层：打印根因并以非零退出
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
