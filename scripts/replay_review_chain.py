"""任务 7 历史回放脚本：≥10 个交易日确定性五问投影 + 传导深度分布报告 + 链路节点证据。

用途：
- 读取归档的 review 影子 run archive（``<runs-dir>/<date>/review/*.json``）与归档
  ``MarketTraceSnapshot``（``<facts-dir>/trace*-<YYYYMMDD>*facts.json``）；
- 对每个交易日做**确定性**投影：``trace_to_judgment`` / ``build_five_questions_payload``
  （不调 LLM、不烧 token、不写生产 DB/缓存/归档）；
- 重新用 ``JudgmentEnvelope.model_validate`` 验证 V1–V19，并校验 TB-1/TB-2/TB-4/TB-5；
- 统计 ``transmission_depth.depth``（fact/mechanism/flow）分布，输出 Markdown 报告、
  机器可读 JSON、15 节点链路证据 JSON 与一份信息最完整的真实五问 payload 样本。

默认行为：任何校验失败、有效样本 < 10 个交易日、或深度分布全 fact / 全 flow → 非零退出。

用法::

    python scripts/replay_review_chain.py \
        --runs-dir /home/aistock/aistock-agent-py/docs/agent-outputs/runs \
        --facts-dir /home/aistock/aistock-agent-py/docs/agent-outputs/review

本地用只读下载到临时目录的数据时：把 ``--runs-dir`` / ``--facts-dir`` 指向该目录即可。
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from aistock_agent.domain.top_level.cross_period import (
    CrossPeriodPoint,
    classify_cross_period,
    cross_period_point_for_trace,
)
from aistock_agent.domain.top_level.review_adapter import build_five_questions_payload
from aistock_agent.schemas.market_trace import (
    MarketTraceResult,
    MarketTraceSnapshot,
    SourceRecord,
)
from aistock_agent.schemas.top_level_contract import (
    JudgmentEnvelope,
    contains_precise_pricing_percentage,
    has_flow_keyword,
)

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_RUNS_DIR = ROOT / "docs" / "agent-outputs" / "runs"
DEFAULT_FACTS_DIR = ROOT / "docs" / "agent-outputs" / "review"
DEFAULT_DOCS_DIR = ROOT.parent / "docs" / "world-model"
DEFAULT_MD_OUT = DEFAULT_DOCS_DIR / "2026-12-19-任务7-历史研判深度分布报告.md"
DEFAULT_NODE_EVIDENCE_OUT = DEFAULT_DOCS_DIR / "2026-12-19-任务7-链路节点证据.json"
DEFAULT_SAMPLE_OUT = DEFAULT_DOCS_DIR / "2026-12-19-five-questions-sample.json"

MIN_SAMPLES = 10
WINDOW = 5
MAX_SAMPLE_BYTES = 200_000

EXPECTED_QUESTIONS: tuple[tuple[str, str], ...] = (
    ("world_change", "世界在变什么"),
    ("transmission", "怎么影响经济-产业-公司"),
    ("expectation", "市场形成了什么预期"),
    ("pricing", "价格里反映多少"),
    ("regime_break", "什么会打破平衡"),
)
_DEPTH_TEXT: dict[str, str] = {
    "fact": "仅事实（链不足 3 环）",
    "mechanism": "仅机制（未验证到资金层）",
    "flow": "已到资金层",
}
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

NODE_NAMES: tuple[tuple[str, str], ...] = (
    ("01", "预读快照"),
    ("02", "现象发现"),
    ("03", "竞争假设"),
    ("04", "追问检索"),
    ("05", "证据账本"),
    ("06", "充分性补证"),
    ("07", "反证"),
    ("08", "局部回改"),
    ("09", "协作"),
    ("10", "单写者裁决"),
    ("11", "风险 / 停止"),
    ("12", "投影"),
    ("13", "预见"),
    ("14", "验证"),
    ("15", "跨期溯源"),
)


# ============================================================================
# 数据读取与配对
# ============================================================================


@dataclass(frozen=True)
class SelectedArchive:
    """某日期选中的一份 review 影子 run archive（baseline 为主研判）。"""

    path: Path
    report_date: str
    run_id: str
    baseline_trace_dict: dict[str, object]
    baseline_trace: MarketTraceResult
    candidate_status: str | None
    candidate_trace_dict: dict[str, object] | None
    candidate_trace: MarketTraceResult | None
    ledger_rows: list[dict[str, object]]
    revision_count: int
    score: tuple[int, int, int, str]


@dataclass(frozen=True)
class SnapshotMatch:
    path: Path
    snapshot: MarketTraceSnapshot
    parse_errors: tuple[str, ...] = ()


@dataclass
class SampleResult:
    date: str
    summary: dict[str, object]
    payload: dict[str, object]


@dataclass
class ReplayOutcome:
    runs_dir: Path
    facts_dir: Path
    candidate_dates: list[str]
    processed_dates: list[str]
    samples: list[SampleResult]
    skipped: list[dict[str, object]]
    failed: list[dict[str, object]]
    distribution: dict[str, int]
    candidate_distribution: dict[str, int]
    cross_period_labels: dict[str, int]
    violations: list[str]
    sample: SampleResult | None = None
    sample_trimmed: bool = False
    extra: dict[str, object] = field(default_factory=dict)

    @property
    def sample_count(self) -> int:
        return len(self.samples)


def _load_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def _as_dict(value: object) -> dict[str, object]:
    return value if isinstance(value, dict) else {}


def discover_run_dates(runs_dir: Path) -> dict[str, list[Path]]:
    """枚举 ``<runs_dir>/<YYYY-MM-DD>/review/*.json``（按日期分组）。"""
    result: dict[str, list[Path]] = {}
    if not runs_dir.is_dir():
        return result
    for child in sorted(runs_dir.iterdir(), key=lambda item: item.name):
        if not child.is_dir() or not _DATE_RE.match(child.name):
            continue
        review_dir = child / "review"
        if not review_dir.is_dir():
            continue
        paths = sorted(p for p in review_dir.glob("*.json") if p.is_file())
        if paths:
            result[child.name] = paths
    return result


def _parse_trace(trace_dict: object) -> MarketTraceResult | None:
    if not isinstance(trace_dict, dict):
        return None
    try:
        return MarketTraceResult.model_validate(trace_dict)
    except ValidationError:
        return None


def select_run_archive(paths: Sequence[Path]) -> SelectedArchive | None:
    """从同日多份 archive 中选信息最完整且 baseline trace 可解析的一份。

    选择顺序（确定性）：baseline trace 可解析优先 → 影子 candidate 非 skipped/valid 优先 →
    证据账本行数多优先 → ``run_id`` 字典序大者优先。不依赖文件 mtime。
    """
    best: SelectedArchive | None = None
    for path in paths:
        try:
            payload = _load_json(path)
        except (OSError, ValueError):
            continue
        data = _as_dict(payload)
        baseline = _as_dict(data.get("baseline"))
        # 兼容两种归档结构：新 ShadowComparisonEnvelope（baseline.content.trace）
        # 与早期归档（baseline.trace 直接在 baseline 下、evidence_ledger 在顶层）。
        raw_baseline_content = baseline.get("content")
        baseline_content = (
            _as_dict(raw_baseline_content)
            if isinstance(raw_baseline_content, dict)
            else baseline
        )
        trace_dict = baseline_content.get("trace")
        trace = _parse_trace(trace_dict)
        if trace is None or not isinstance(trace_dict, dict):
            continue
        candidate = _as_dict(data.get("candidate"))
        raw_candidate_content = candidate.get("content")
        candidate_content = (
            _as_dict(raw_candidate_content)
            if isinstance(raw_candidate_content, dict)
            else candidate
        )
        candidate_status_raw = candidate.get("status")
        candidate_status = (
            str(candidate_status_raw) if isinstance(candidate_status_raw, str) else None
        )
        candidate_trace_dict = candidate_content.get("trace")
        candidate_trace = _parse_trace(candidate_trace_dict)
        raw_ledger = candidate_content.get("evidence_ledger")
        if not isinstance(raw_ledger, list):
            raw_ledger = data.get("evidence_ledger")
        ledger_rows = (
            [row for row in raw_ledger if isinstance(row, dict)]
            if isinstance(raw_ledger, list)
            else []
        )
        raw_revisions = candidate_content.get("revision_events")
        if not isinstance(raw_revisions, list):
            raw_revisions = data.get("revision_events")
        revision_count = len(raw_revisions) if isinstance(raw_revisions, list) else 0
        run_id = str(data.get("run_id") or path.stem)
        report_date = str(data.get("report_date") or "")
        score = (
            1 if candidate_status == "valid" else 0,
            len(ledger_rows),
            1 if candidate_trace is not None else 0,
            run_id,
        )
        selected = SelectedArchive(
            path=path,
            report_date=report_date,
            run_id=run_id,
            baseline_trace_dict=dict(trace_dict),
            baseline_trace=trace,
            candidate_status=candidate_status,
            candidate_trace_dict=(
                dict(candidate_trace_dict) if isinstance(candidate_trace_dict, dict) else None
            ),
            candidate_trace=candidate_trace,
            ledger_rows=ledger_rows,
            revision_count=revision_count,
            score=score,
        )
        if best is None or selected.score > best.score:
            best = selected
    return best


def find_facts_snapshot(facts_dir: Path, date_str: str) -> SnapshotMatch | None:
    """按日期找对应的 ``MarketTraceSnapshot`` facts 归档（必须同日）。

    优先选择 ``phenomenon_discovery.status == detected`` 且 ``captured_at`` 最新的一份；
    解析失败/日期不一致的候选会记录原因后跳过，绝不拿别的日期顶替。
    """
    compact = date_str.replace("-", "")
    candidates: set[Path] = set()
    if facts_dir.is_dir():
        for pattern in (
            f"trace*-{compact}*facts.json",
            f"*{compact}*facts.json",
        ):
            candidates.update(p for p in facts_dir.glob(pattern) if p.is_file())
    ordered = sorted(candidates, key=lambda item: item.name, reverse=True)
    best: tuple[tuple[int, float, str], SnapshotMatch] | None = None
    parse_errors: list[str] = []
    for path in ordered:
        try:
            raw = _load_json(path)
            snapshot = MarketTraceSnapshot.model_validate(raw)
        except (OSError, ValueError, ValidationError) as exc:
            parse_errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
            continue
        if snapshot.trade_date != date_str:
            parse_errors.append(
                f"{path.name}: trade_date {snapshot.trade_date} 与 run 日期 {date_str} 不一致"
            )
            continue
        detected = 1 if snapshot.phenomenon_discovery.status == "detected" else 0
        captured = snapshot.captured_at.timestamp()
        rank = (detected, captured, path.name)
        if best is None or rank > best[0]:
            best = (rank, SnapshotMatch(path=path, snapshot=snapshot))
    if best is None:
        return None
    match = best[1]
    if parse_errors:
        return SnapshotMatch(
            path=match.path, snapshot=match.snapshot, parse_errors=tuple(parse_errors)
        )
    return match


def build_ledger_sources(rows: Sequence[Mapping[str, object]]) -> dict[str, SourceRecord]:
    """把 run archive 的 ``evidence_ledger`` 行还原成最小 SourceRecord（用于候选对比）。

    归档行只有 source_id/title/url/captured_at/quality；这里如实填 ``provider="search:archive"``、
    ``kind="event_evidence"``、``content=title``、``occurred_at=None``，不编造正文与业务时间。
    还原失败的行跳过，不影响主流程。
    """
    sources: dict[str, SourceRecord] = {}
    for row in rows:
        source_id = str(row.get("source_id") or "").strip()
        if not source_id:
            continue
        captured_at = row.get("captured_at")
        if not isinstance(captured_at, str):
            continue
        quality = row.get("quality")
        quality_value: Literal["high", "medium", "low"] | None = None
        if quality == "high":
            quality_value = "high"
        elif quality == "medium":
            quality_value = "medium"
        elif quality == "low":
            quality_value = "low"
        title = str(row.get("title") or source_id)
        url = row.get("url")
        try:
            captured_dt = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
            sources[source_id] = SourceRecord(
                source_id=source_id,
                kind="event_evidence",
                provider="search:archive",
                title=title,
                content=title,
                url=url if isinstance(url, str) else None,
                occurred_at=None,
                captured_at=captured_dt,
                source_level="reporting",
                quality=quality_value,
            )
        except (ValidationError, ValueError):
            continue
    return sources


# ============================================================================
# 五问校验（TB-1 / TB-2 / TB-4 / TB-5 / V1–V19）
# ============================================================================


def validate_five_questions(payload: Mapping[str, object], expect_date: str) -> dict[str, object]:
    """校验五问 payload 的 TB-1/2/4/5 与 V1–V19，返回检查结果与失败原因列表。"""
    failures: list[str] = []
    tb1 = True
    tb2 = True
    tb4 = True
    tb5 = True
    v1_v19 = True

    if payload.get("schema_version") != "five_questions.v1":
        v1_v19 = False
        failures.append(
            f"schema_version 期望 five_questions.v1，实际 {payload.get('schema_version')!r}"
        )
    if payload.get("date") != expect_date:
        v1_v19 = False
        failures.append(f"payload.date={payload.get('date')!r} 与交易日期 {expect_date} 不一致")

    judgment_raw = payload.get("judgment")
    judgment: JudgmentEnvelope | None = None
    try:
        judgment = JudgmentEnvelope.model_validate(judgment_raw)
    except (ValidationError, ValueError) as exc:
        v1_v19 = False
        failures.append(f"V1–V19 校验失败：{type(exc).__name__}: {exc}")

    raw_view = payload.get("questions_view")
    view = raw_view if isinstance(raw_view, list) else []
    keys = [str(_as_dict(item).get("key") or "") for item in view]
    expected_keys = [key for key, _ in EXPECTED_QUESTIONS]
    if keys != expected_keys:
        tb1 = False
        failures.append(f"TB-1：questions_view 固定五问顺序不符，实际 {keys}")
    by_key: dict[str, dict[str, object]] = {}
    for item in view:
        item_dict = _as_dict(item)
        by_key[str(item_dict.get("key") or "")] = item_dict

    for key, _title in EXPECTED_QUESTIONS:
        item = by_key.get(key)
        if item is None:
            tb1 = False
            failures.append(f"TB-1：缺少问题 {key}")
            continue
        status = item.get("status")
        if not isinstance(status, str) or not status:
            tb1 = False
            failures.append(f"TB-1：问题 {key} 缺少 status")
            continue
        raw_missing = item.get("missing")
        missing = raw_missing if isinstance(raw_missing, list) else []
        if status == "insufficient" and not [m for m in missing if str(m).strip()]:
            tb1 = False
            failures.append(f"TB-1：问题 {key} status=insufficient 但 missing 为空")
        if judgment is not None:
            try:
                judgment_status = getattr(judgment.questions[key], "status", None)
            except Exception:  # pragma: no cover - 防御异常结构
                judgment_status = None
            if judgment_status is not None and judgment_status != status:
                tb1 = False
                failures.append(
                    f"TB-1：问题 {key} view.status={status} 与 judgment.status={judgment_status} 不一致"
                )

    expectation = by_key.get("expectation", {})
    exp_status = expectation.get("status")
    exp_missing_raw = expectation.get("missing")
    exp_missing = exp_missing_raw if isinstance(exp_missing_raw, list) else []
    if exp_status != "insufficient":
        tb2 = False
        failures.append(f"TB-2：Q3 expectation 必须为 insufficient，实际 {exp_status!r}")
    if "official_release_proof_unavailable" not in [str(m) for m in exp_missing]:
        tb2 = False
        failures.append("TB-2：Q3 missing 缺少机器码 official_release_proof_unavailable")

    transmission = by_key.get("transmission", {})
    depth_raw = transmission.get("transmission_depth")
    depth = _as_dict(depth_raw)
    depth_value = depth.get("depth")
    if depth_value not in {"fact", "mechanism", "flow"}:
        tb4 = False
        failures.append(f"TB-4：Q2 transmission_depth.depth 非法：{depth_value!r}")
    chain_raw = depth.get("chain")
    chain = [str(item).strip() for item in chain_raw if str(item).strip()] if isinstance(chain_raw, list) else []
    if depth_value == "flow" and len(chain) < 3:
        tb4 = False
        failures.append(f"TB-4：Q2 depth=flow 但链环数 {len(chain)} < 3")

    pricing = by_key.get("pricing", {})
    pricing_raw = pricing.get("pricing")
    pricing_dict = _as_dict(pricing_raw)
    for field_name in ("priced_in", "not_priced_in", "repricing_trigger"):
        value = pricing_dict.get(field_name)
        if not isinstance(value, str) or not value.strip():
            tb5 = False
            failures.append(f"TB-5：Q4 pricing.{field_name} 为空")
            continue
        if contains_precise_pricing_percentage(value):
            tb5 = False
            failures.append(f"TB-5：Q4 pricing.{field_name} 含精确百分比表述：{value[:60]}")

    raw_conflicts = payload.get("conflicts")
    if not isinstance(raw_conflicts, list):
        tb5 = False
        failures.append("TB-5/契约：conflicts 必须为数组")

    ok = not failures
    return {
        "ok": ok,
        "tb1": tb1,
        "tb2": tb2,
        "tb4": tb4,
        "tb5": tb5,
        "v1_v19": v1_v19,
        "failures": failures,
    }


def _project_summary(
    payload: Mapping[str, object],
    *,
    date_str: str,
    trace: MarketTraceResult,
    validation: Mapping[str, object],
) -> dict[str, object]:
    view_raw = payload.get("questions_view")
    by_key: dict[str, dict[str, object]] = {}
    if isinstance(view_raw, list):
        for item in view_raw:
            item_dict = _as_dict(item)
            by_key[str(item_dict.get("key") or "")] = item_dict
    depth_raw = _as_dict(_as_dict(by_key.get("transmission")).get("transmission_depth"))
    chain_raw = depth_raw.get("chain")
    chain = (
        [str(item).strip() for item in chain_raw if str(item).strip()]
        if isinstance(chain_raw, list)
        else []
    )
    depth = str(depth_raw.get("depth") or "fact")
    self_assessed = bool(depth_raw.get("self_assessed", False))
    keyword_hit = has_flow_keyword(" ".join(chain))
    cross_raw = payload.get("cross_period")
    cross = _as_dict(cross_raw) if isinstance(cross_raw, dict) else None
    conflicts_raw = payload.get("conflicts")
    sources_raw = payload.get("sources")
    claims_raw = payload.get("claims")
    return {
        "date": date_str,
        "attribution_status": trace.attribution_status,
        "candidate_count": len(trace.candidates),
        "chain_length": len(chain),
        "chain": chain,
        "keyword_hit": keyword_hit,
        "self_assessed": self_assessed,
        "depth": depth,
        "conflicts": len(conflicts_raw) if isinstance(conflicts_raw, list) else 0,
        "sources": len(sources_raw) if isinstance(sources_raw, list) else 0,
        "claims": len(claims_raw) if isinstance(claims_raw, list) else 0,
        "cross_period_label": (
            str(cross.get("label")) if isinstance(cross, dict) and cross.get("label") else None
        ),
        "cross_period_transition": (
            str(cross.get("transition"))
            if isinstance(cross, dict) and cross.get("transition")
            else None
        ),
        "validation": dict(validation),
    }


def _candidate_summary(
    selected: SelectedArchive,
    snapshot: MarketTraceSnapshot,
    date_str: str,
) -> dict[str, object]:
    """对归档影子 candidate 做对比统计（无效/缺失时如实写 null）。"""
    base: dict[str, object] = {
        "candidate_status": selected.candidate_status,
        "candidate_depth": None,
        "candidate_chain_length": None,
        "candidate_self_assessed": None,
        "candidate_ok": False,
        "candidate_failures": [],
        "candidate_revision_count": selected.revision_count,
        "ledger_entries": len(selected.ledger_rows),
    }
    candidate = selected.candidate_trace
    if candidate is None:
        return base
    extra_sources = build_ledger_sources(selected.ledger_rows)
    ledger_summary: dict[str, object] | None = (
        {"entries": selected.ledger_rows} if selected.ledger_rows else None
    )
    try:
        payload = build_five_questions_payload(
            candidate,
            snapshot,
            extra_sources=extra_sources or None,
            ledger=ledger_summary,
            report_date=date_str,
        )
        validation = validate_five_questions(payload, date_str)
        view_raw = payload.get("questions_view")
        by_key: dict[str, dict[str, object]] = {}
        if isinstance(view_raw, list):
            for item in view_raw:
                item_dict = _as_dict(item)
                by_key[str(item_dict.get("key") or "")] = item_dict
        depth_raw = _as_dict(_as_dict(by_key.get("transmission")).get("transmission_depth"))
        chain_raw = depth_raw.get("chain")
        chain = (
            [str(item).strip() for item in chain_raw if str(item).strip()]
            if isinstance(chain_raw, list)
            else []
        )
        raw_failures = validation.get("failures")
        base.update(
            {
                "candidate_depth": str(depth_raw.get("depth") or "fact"),
                "candidate_chain_length": len(chain),
                "candidate_self_assessed": bool(depth_raw.get("self_assessed", False)),
                "candidate_ok": bool(validation.get("ok")),
                "candidate_failures": (
                    list(raw_failures) if isinstance(raw_failures, list) else []
                ),
            }
        )
    except Exception as exc:  # noqa: BLE001 - 候选对比失败不阻断 baseline 统计
        base["candidate_failures"] = [f"{type(exc).__name__}: {exc}"]
    return base


# ============================================================================
# 主回放逻辑
# ============================================================================


def _resolve_points(
    prepared: Sequence[tuple[str, SelectedArchive, SnapshotMatch]],
) -> dict[str, CrossPeriodPoint]:
    points: dict[str, CrossPeriodPoint] = {}
    for date_str, selected, match in prepared:
        try:
            points[date_str] = cross_period_point_for_trace(
                selected.baseline_trace,
                match.snapshot,
                trade_date=date_str,
            )
        except Exception:  # noqa: BLE001 - 跨期点是加性统计，失败保持缺失
            continue
    return points


def _cross_period_for(
    date_str: str,
    points: Mapping[str, CrossPeriodPoint],
) -> dict[str, object] | None:
    current = points.get(date_str)
    if current is None:
        return None
    try:
        result = classify_cross_period(
            current,
            [point for point in points.values() if point.date != date_str],
            window=WINDOW,
        )
    except Exception:  # noqa: BLE001
        return None
    return result.model_dump(mode="json")


def run_replay(
    *,
    runs_dir: Path,
    facts_dir: Path,
    limit: int = 12,
    min_samples: int = MIN_SAMPLES,
    require_distribution_mix: bool = True,
) -> ReplayOutcome:
    """对历史日期做确定性回放并汇总分布/校验结果（纯本地，无网络/LLM）。"""
    discovered = discover_run_dates(runs_dir)
    all_dates = sorted(discovered)
    candidate_dates = all_dates[-limit:] if limit and limit > 0 else list(all_dates)

    skipped: list[dict[str, object]] = []
    failed: list[dict[str, object]] = []
    prepared: list[tuple[str, SelectedArchive, SnapshotMatch]] = []
    processed_dates: list[str] = []

    for date_str in candidate_dates:
        selected = select_run_archive(discovered[date_str])
        if selected is None:
            skipped.append(
                {
                    "date": date_str,
                    "reason": "run archive 不可解析或缺少可验证的 baseline.content.trace",
                    "files": [str(path) for path in discovered[date_str]],
                }
            )
            continue
        if selected.report_date and selected.report_date != date_str:
            skipped.append(
                {
                    "date": date_str,
                    "reason": (
                        f"run archive report_date={selected.report_date} 与目录日期不一致"
                    ),
                    "file": str(selected.path),
                }
            )
            continue
        match = find_facts_snapshot(facts_dir, date_str)
        if match is None:
            skipped.append(
                {
                    "date": date_str,
                    "reason": (
                        f"缺少与 run 同日的 facts 快照或解析失败（查找 {facts_dir} 下 "
                        f"trace*-{date_str.replace('-', '')}*facts.json）"
                    ),
                    "file": str(selected.path),
                }
            )
            continue
        prepared.append((date_str, selected, match))

    points = _resolve_points(prepared)

    samples: list[SampleResult] = []
    for date_str, selected, match in prepared:
        processed_dates.append(date_str)
        snapshot = match.snapshot
        trace = selected.baseline_trace
        cross_period = _cross_period_for(date_str, points)
        ledger_summary: dict[str, object] | None = (
            {"entries": selected.ledger_rows} if selected.ledger_rows else None
        )
        lineage = getattr(trace, "lineage", None)
        parent_ids = (
            [str(item) for item in (getattr(lineage, "parent_judgment_ids", []) or [])]
            if lineage is not None
            else []
        )
        try:
            payload = build_five_questions_payload(
                trace,
                snapshot,
                ledger=ledger_summary,
                parent_judgment_ids=parent_ids,
                cross_period=cross_period,
                report_date=date_str,
            )
        except Exception as exc:  # noqa: BLE001 - 单日投影失败记录为 failed，不中止其余日期
            failed.append(
                {
                    "date": date_str,
                    "reason": f"五问投影失败：{type(exc).__name__}: {exc}",
                    "run_file": str(selected.path),
                    "facts_file": str(match.path),
                }
            )
            continue

        validation = validate_five_questions(payload, date_str)
        summary = _project_summary(
            payload, date_str=date_str, trace=trace, validation=validation
        )
        candidate = _candidate_summary(selected, snapshot, date_str)
        summary.update(candidate)
        summary["run_file"] = str(selected.path)
        summary["run_id"] = selected.run_id
        summary["facts_file"] = str(match.path)
        summary["snapshot_id"] = snapshot.snapshot_id
        summary["phenomenon_status"] = snapshot.phenomenon_discovery.status
        summary["cross_period"] = cross_period
        summary["ledger_entries"] = len(selected.ledger_rows)
        summary["candidate_revision_count"] = selected.revision_count
        samples.append(SampleResult(date=date_str, summary=summary, payload=payload))

    distribution: dict[str, int] = {"fact": 0, "mechanism": 0, "flow": 0}
    candidate_distribution: dict[str, int] = {"fact": 0, "mechanism": 0, "flow": 0}
    cross_labels: Counter[str] = Counter()
    for sample in samples:
        depth = str(sample.summary.get("depth") or "fact")
        distribution[depth] = distribution.get(depth, 0) + 1
        candidate_depth = sample.summary.get("candidate_depth")
        if isinstance(candidate_depth, str) and candidate_depth:
            candidate_distribution[candidate_depth] = (
                candidate_distribution.get(candidate_depth, 0) + 1
            )
        label = sample.summary.get("cross_period_label")
        if isinstance(label, str) and label:
            cross_labels[label] += 1

    violations: list[str] = []
    for sample in samples:
        failures = _as_dict(sample.summary.get("validation")).get("failures")
        if isinstance(failures, list):
            for failure in failures:
                violations.append(f"{sample.date}: {failure}")
    for entry in failed:
        violations.append(f"{entry.get('date')}: {entry.get('reason')}")

    if len(samples) < min_samples:
        violations.append(
            f"有效样本数 {len(samples)} < 要求的最小样本数 {min_samples}（跳过 {len(skipped)} 个日期）"
        )
    if require_distribution_mix and samples:
        if distribution.get("fact", 0) == len(samples):
            violations.append(
                f"深度分布异常：全部 {len(samples)} 个样本均为 fact（无 mechanism/flow），TB-6 未通过"
            )
        if distribution.get("flow", 0) == len(samples):
            violations.append(
                f"深度分布异常：全部 {len(samples)} 个样本均为 flow（无 fact/mechanism），TB-6 未通过"
            )

    sample_best = _select_sample(samples)
    sample_trimmed = False
    if sample_best is not None:
        payload_text = json.dumps(sample_best.payload, ensure_ascii=False, indent=2)
        if len(payload_text.encode("utf-8")) > MAX_SAMPLE_BYTES:
            sample_best.payload, sample_trimmed = _trim_payload(sample_best.payload)

    return ReplayOutcome(
        runs_dir=runs_dir,
        facts_dir=facts_dir,
        candidate_dates=candidate_dates,
        processed_dates=processed_dates,
        samples=samples,
        skipped=skipped,
        failed=failed,
        distribution=distribution,
        candidate_distribution=candidate_distribution,
        cross_period_labels=dict(sorted(cross_labels.items())),
        violations=violations,
        sample=sample_best,
        sample_trimmed=sample_trimmed,
    )


def _int_field(summary: Mapping[str, object], key: str) -> int:
    value = summary.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _select_sample(samples: Sequence[SampleResult]) -> SampleResult | None:
    """选信息最完整（claims+sources+conflicts+链环数最多，其次体积最大）的样本。"""
    best: tuple[tuple[int, int, str], SampleResult] | None = None
    for sample in samples:
        summary = sample.summary
        score = (
            _int_field(summary, "claims")
            + _int_field(summary, "sources")
            + _int_field(summary, "conflicts")
            + _int_field(summary, "chain_length"),
            len(json.dumps(sample.payload, ensure_ascii=False)),
            sample.date,
        )
        if best is None or score > best[0]:
            best = (score, sample)
    return best[1] if best is not None else None


def _truncate_strings(value: object, limit: int = 280) -> object:
    if isinstance(value, str):
        return value if len(value) <= limit else value[: limit - 1] + "…"
    if isinstance(value, list):
        return [_truncate_strings(item, limit) for item in value]
    if isinstance(value, dict):
        return {key: _truncate_strings(item, limit) for key, item in value.items()}
    return value


def _trim_payload(
    payload: Mapping[str, object],
) -> tuple[dict[str, object], bool]:
    """超过 200KB 时裁剪长文本字段（保持 §1 顶层结构与五问/三句/链形状完整）。"""
    trimmed = copy.deepcopy(dict(payload))
    size = len(json.dumps(trimmed, ensure_ascii=False).encode("utf-8"))
    limit = 280
    while size > MAX_SAMPLE_BYTES and limit > 60:
        trimmed = _as_dict(_truncate_strings(trimmed, limit))
        size = len(json.dumps(trimmed, ensure_ascii=False).encode("utf-8"))
        limit = int(limit * 0.7)
    changed = json.dumps(trimmed, ensure_ascii=False) != json.dumps(
        dict(payload), ensure_ascii=False
    )
    return trimmed, changed


# ============================================================================
# 报告与节点证据输出
# ============================================================================


def _rel(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def _ratio_text(count: int, total: int) -> str:
    if total <= 0:
        return "0.0%"
    return f"{count / total * 100:.1f}%"


def build_markdown_report(outcome: ReplayOutcome, *, generated_at: str) -> str:
    total = outcome.sample_count
    lines: list[str] = []
    lines.append("# 任务 7 · 历史研判深度分布报告（确定性回放）")
    lines.append("")
    lines.append(f"- 生成时间：{generated_at}")
    lines.append(f"- run archive 目录：`{outcome.runs_dir}`")
    lines.append(f"- facts 快照目录：`{outcome.facts_dir}`")
    lines.append(f"- 候选日期数：{len(outcome.candidate_dates)}；有效样本数：{total}")
    lines.append(f"- 跳过日期数：{len(outcome.skipped)}；投影失败日期数：{len(outcome.failed)}")
    lines.append("- 回放方式：确定性投影（`trace_to_judgment` / `build_five_questions_payload`），"
                 "不调用 LLM、不烧 token、不写生产 DB/缓存/归档")
    lines.append("")

    lines.append("## 一、传导深度分布汇总（TB-6）")
    lines.append("")
    lines.append("| 深度 | 含义 | 数量 | 占比 |")
    lines.append("|---|---|---:|---:|")
    for depth in ("fact", "mechanism", "flow"):
        count = outcome.distribution.get(depth, 0)
        lines.append(
            f"| {depth} | {_DEPTH_TEXT[depth]} | {count} | {_ratio_text(count, total)} |"
        )
    lines.append("")
    if total:
        all_fact = outcome.distribution.get("fact", 0) == total
        all_flow = outcome.distribution.get("flow", 0) == total
        if all_fact:
            conclusion = "异常（全 fact）"
        elif all_flow:
            conclusion = "异常（全 flow）"
        else:
            flow_count = outcome.distribution.get("flow", 0)
            # 非全 fact / 非全 flow 只是机械通过，不等于分布合理：如实写清偏斜与验证缺口。
            conclusion = "非全 fact / 非全 flow（机械通过）；分布是否合理需人工复核"
            if flow_count == 0:
                conclusion += "；flow=0 因历史 baseline 无模型自评字段"
            conclusion += "；需真实 LLM 日验证（`scripts/replay_review_full_chain.py`）"
        lines.append(f"- 分布结论：{conclusion}。")
    lines.append(
        "- 说明：历史 baseline trace 来自影子归档，绝大多数没有模型自评字段 "
        "`transmission_assessment`，故 `self_assessed` 默认为 `false`；`mechanism` 来自"
        "链节点文本达 3 环以上，`flow` 需同时满足模型自评 true + flow 关键词 + 链 ≥3 环，"
        "在无自评的历史基线上按规则不会升级为 flow。"
    )
    if total and (outcome.distribution.get("fact", 0) == 0 or outcome.distribution.get("flow", 0) == 0):
        lines.append("- 分布异常/偏斜根因（不改数据、如实披露）：")
        if outcome.distribution.get("flow", 0) == 0:
            lines.append(
                "  - flow=0：flow 需要模型自评 `self_assessed=true` + 命中资金面关键词 + 链 ≥3 环；"
                "历史 baseline trace 均无 `transmission_assessment` 自评字段，按四级规则"
                "（冲突不得升级）最高只能判 `mechanism`。真实 LLM 新 prompt 是否自评到资金层"
                "需 Task 6 运行 `scripts/replay_review_full_chain.py` 实测。"
            )
        if outcome.distribution.get("fact", 0) == 0:
            lines.append(
                "  - fact=0：fact 要求有效传导链环数 <3；本批历史归档主因/候选链节点文本均达 3 环以上，"
                "因此按规则落在 `mechanism`。"
            )
    lines.append(
        f"- 影子候选深度分布（仅统计归档中 candidate trace 可解析的日期）："
        f"fact={outcome.candidate_distribution.get('fact', 0)}，"
        f"mechanism={outcome.candidate_distribution.get('mechanism', 0)}，"
        f"flow={outcome.candidate_distribution.get('flow', 0)}。"
    )
    lines.append(
        f"- 跨期溯源标签分布（节点 15）：{outcome.cross_period_labels or '无（跨期计算不可用）'}。"
    )
    lines.append("")

    lines.append("## 二、逐日明细")
    lines.append("")
    lines.append(
        "| 日期 | 来源 archive | 主因状态 | 候选数 | 链环数 | 关键词命中 | 模型自评 | 最终深度 | "
        "跨期标签 | 冲突数 | 来源数 | 影子候选深度 | TB 校验 |"
    )
    lines.append("|---|---|---|---:|---:|---|---|---|---:|---:|---|---|")
    for sample in outcome.samples:
        s = sample.summary
        validation = _as_dict(s.get("validation"))
        tb_text = "通过" if validation.get("ok") else "失败"
        lines.append(
            "| {date} | {archive} | {status} | {cands} | {chain} | {kw} | {self} | {depth} | "
            "{cross} | {conflicts} | {sources} | {cdepth} | {tb} |".format(
                date=sample.date,
                archive=Path(str(s.get("run_file") or "")).name,
                status=s.get("attribution_status"),
                cands=s.get("candidate_count"),
                chain=s.get("chain_length"),
                kw="是" if s.get("keyword_hit") else "否",
                self="是" if s.get("self_assessed") else "否",
                depth=s.get("depth"),
                cross=s.get("cross_period_label") or "-",
                conflicts=s.get("conflicts"),
                sources=s.get("sources"),
                cdepth=s.get("candidate_depth") or f"未产出({s.get('candidate_status') or 'none'})",
                tb=tb_text,
            )
        )
    lines.append("")

    lines.append("## 三、TB-1 / TB-2 / TB-4 / TB-5 与 V1–V19 校验")
    lines.append("")
    if not outcome.samples:
        lines.append("- 无有效样本。")
    else:
        for label, key in (
            ("TB-1 五问全 status、insufficient 带 missing", "tb1"),
            ("TB-2 Q3=insufficient 且 missing 含 official_release_proof_unavailable", "tb2"),
            ("TB-4 flow 链 ≥3 环", "tb4"),
            ("TB-5 Q4 三句非空且无精确百分比", "tb5"),
            ("V1–V19 JudgmentEnvelope 重新校验", "v1_v19"),
        ):
            passed = sum(
                1
                for sample in outcome.samples
                if bool(_as_dict(sample.summary.get("validation")).get(key))
            )
            lines.append(f"- {label}：{passed}/{total} 通过")
    lines.append("- TB-3 传导深度四级规则（四种组合）由单测覆盖："
                 "`tests/unit/test_task7_contract.py`；本脚本记录每日 `self_assessed` / 链环数 / 关键词命中。")
    lines.append("")

    lines.append("## 四、失败 / 跳过原因")
    lines.append("")
    if outcome.skipped:
        lines.append("### 跳过")
        lines.append("")
        for entry in outcome.skipped:
            lines.append(f"- {entry.get('date')}：{entry.get('reason')}")
        lines.append("")
    if outcome.failed:
        lines.append("### 投影失败")
        lines.append("")
        for entry in outcome.failed:
            lines.append(f"- {entry.get('date')}：{entry.get('reason')}")
        lines.append("")
    if not outcome.skipped and not outcome.failed:
        lines.append("- 无跳过、无投影失败。")
        lines.append("")
    if outcome.violations:
        lines.append("### 违规项（--fail-on-violation 时将非零退出）")
        lines.append("")
        for violation in outcome.violations:
            lines.append(f"- {violation}")
        lines.append("")

    lines.append("## 五、证据路径")
    lines.append("")
    lines.append(f"- run archive：`{outcome.runs_dir}/<date>/review/*.json`")
    lines.append(f"- facts 快照：`{outcome.facts_dir}/trace*-<YYYYMMDD>*facts.json`")
    for sample in outcome.samples:
        s = sample.summary
        lines.append(
            f"- {sample.date}：run=`{_rel(Path(str(s.get('run_file'))))}`，"
            f"facts=`{_rel(Path(str(s.get('facts_file'))))}`，snapshot_id=`{s.get('snapshot_id')}`"
        )
    lines.append("")

    lines.append("## 六、诚实说明")
    lines.append("")
    lines.append(
        "- 本报告所有数字来自上述归档文件的真实确定性回放，未修改/伪造任何数据；"
        "缺失 facts 或解析失败的日期跳过并已在上文列出。"
    )
    lines.append(
        "- 历史基线 trace 无模型自评字段 `transmission_assessment`，`self_assessed` 默认 False；"
        "真实 LLM 新 prompt 产出的五问字段（自评/flow 升级/反证/补证/协作/单写者）需在服务器"
        "运行 `scripts/replay_review_full_chain.py` 后见验收记录（Task 6）。"
    )
    if outcome.sample_trimmed:
        lines.append(
            "- 预览样本 payload 超过 200KB，已裁剪长文本字段但保持 §1 契约结构完整。"
        )
    lines.append("")
    return "\n".join(lines) + "\n"


def build_node_evidence(
    outcome: ReplayOutcome, *, generated_at: str, tests_dir: str = "tests"
) -> dict[str, object]:
    """构造节点 01–15 的结构化证据清单（诚实标注 verified/partial/not_verified）。"""
    total = outcome.sample_count
    dates = [sample.date for sample in outcome.samples]
    ledger_dates = [
        sample.date
        for sample in outcome.samples
        if _int_field(sample.summary, "ledger_entries") > 0
    ]
    ledger_total = sum(_int_field(sample.summary, "ledger_entries") for sample in outcome.samples)
    revision_total = sum(
        _int_field(sample.summary, "candidate_revision_count") for sample in outcome.samples
    )
    detected = sum(
        1 for sample in outcome.samples if sample.summary.get("phenomenon_status") == "detected"
    )
    candidate_total = sum(_int_field(sample.summary, "candidate_count") for sample in outcome.samples)
    conflict_total = sum(_int_field(sample.summary, "conflicts") for sample in outcome.samples)
    cross_dates = [
        sample.date
        for sample in outcome.samples
        if sample.summary.get("cross_period_label") is not None
    ]
    facts_evidence = (
        f"{_rel(outcome.facts_dir)}/trace*-<YYYYMMDD>*facts.json（已校验 {total} 份，"
        f"日期 {dates[0] + '~' + dates[-1] if dates else '-'}）"
    )
    runs_evidence = f"{_rel(outcome.runs_dir)}/<date>/review/*.json（已解析 {total} 份 baseline）"
    script_path = "scripts/replay_review_chain.py"
    nodes: list[dict[str, object]] = []

    def add(
        node_id: str,
        name: str,
        status: str,
        evidence: list[str],
        notes: str,
    ) -> None:
        nodes.append(
            {
                "id": node_id,
                "name": name,
                "status": status,
                "evidence": evidence,
                "notes": notes,
            }
        )

    add(
        "01",
        "预读快照",
        "verified" if total else "not_verified",
        [facts_evidence, script_path],
        f"脚本从归档加载并 MarketTraceSnapshot.model_validate 校验 {total} 份冻结快照，"
        "trade_date 必须与 run 日期一致；缺失/不匹配的日期跳过并记录。",
    )
    add(
        "02",
        "现象发现",
        "verified" if total else "not_verified",
        [facts_evidence, "tests/unit/test_review_adapter.py"],
        f"{detected}/{total} 个快照 phenomenon_discovery.status=detected；"
        "脚本以快照 discovery + trace 候选确定性投影 Q1（不重算、不编造）。",
    )
    add(
        "03",
        "竞争假设",
        "verified" if total else "not_verified",
        [runs_evidence, "tests/unit/test_review_adapter.py"],
        f"baseline trace 候选投影为 claims 与竞争假设冲突：共 {candidate_total} 个候选、"
        f"{conflict_total} 条冲突（确定性回放，非 LLM 生成）。",
    )
    add(
        "04",
        "追问检索",
        "partial",
        [
            "tests/unit/test_review_on_demand_search.py",
            "tests/unit/test_review_gap_search.py",
            "scripts/replay_review_full_chain.py",
        ],
        "检索链依赖真实 LLM 与搜索工具；确定性回放不调 LLM/搜索，真实 LLM 影子全链"
        "验证待 Task 6 在服务器执行 scripts/replay_review_full_chain.py。",
    )
    ledger_status = "verified" if ledger_dates else "partial"
    add(
        "05",
        "证据账本",
        ledger_status,
        [runs_evidence, "tests/unit/test_review_five_questions_content.py"],
        f"{len(ledger_dates)}/{total} 个日期的归档影子 candidate 含 evidence_ledger"
        f"（共 {ledger_total} 条），脚本解析并写入 payload.evidence_ledger 摘要；"
        "历史影子模式下 research 账本只进 candidate，baseline 主链无账本（如实体现）。",
    )
    add(
        "06",
        "充分性补证",
        "partial",
        [
            "tests/unit/test_review_chain_gaps.py",
            "scripts/replay_review_full_chain.py",
        ],
        "影子充分性补证已接入并有单测；真实 LLM 补证轮次（gap_rounds/sufficiency_passed）"
        "待 Task 6 服务器实测。",
    )
    add(
        "07",
        "反证",
        "partial",
        [
            "src/aistock_agent/research/refutation/review.py",
            "tests/unit/test_review_chain_gaps.py",
            "scripts/replay_review_full_chain.py",
        ],
        "独立反证适配器与接线由单测覆盖；历史归档无 refutation 字段，"
        "真实 LLM 反证结果待 Task 6 服务器实测。",
    )
    add(
        "08",
        "局部回改",
        "partial",
        [
            "tests/unit/test_review_chain_gaps.py",
            "tests/unit/test_review_local_revision.py",
        ],
        f"局部回改扩容（insufficient 候选在新证据下可回改）单测覆盖；历史归档 "
        f"candidate revision_events 合计 {revision_total} 条；真实 LLM 回改待 Task 6。",
    )
    add(
        "09",
        "协作",
        "partial",
        [
            "tests/unit/test_review_chain_gaps.py",
            "tests/unit/test_review_collaboration.py",
            "scripts/replay_review_full_chain.py",
        ],
        "协作 LLM 计量与接线由单测覆盖；主链开关 REVIEW_COLLABORATION_ENABLED 默认关，"
        "真实 LLM 协作/单写者收敛待 Task 6 影子全链实测。",
    )
    add(
        "10",
        "单写者裁决",
        "partial",
        [
            "tests/unit/test_review_judgment_writer.py",
            "tests/unit/test_review_chain_gaps.py",
        ],
        "单写者裁决与 audit writer_applied 留痕由单测覆盖；历史归档 candidate 无 "
        "writer_applied 字段，真实 LLM 单写者待 Task 6。",
    )
    add(
        "11",
        "风险 / 停止",
        "partial",
        [
            "tests/unit/test_review_five_questions_content.py",
            "tests/unit/test_review_chain_gaps.py",
        ],
        "确定性 stop_check 已接入五问 payload（字段存在性由回放样本校验）；"
        "方法卡开启后的真实 stop_check/风险降级留痕待 Task 6 服务器实测。",
    )
    add(
        "12",
        "投影",
        "verified" if total else "not_verified",
        [
            "tests/unit/test_review_adapter.py",
            "tests/unit/test_review_five_questions_content.py",
            script_path,
        ],
        f"{total} 个历史日期五问 payload（questions_view/claims/sources/conflicts/cross_period）"
        "确定性投影成功并通过 V1–V19 + TB-1/2/4/5；卡片/通知投影有单测，真实 LLM 端到端待 Task 6。",
    )
    add(
        "13",
        "预见",
        "not_verified",
        [],
        "预见（PREDICTION_FORESIGHT_ENABLED）本次回放未执行、未验证；不夸大，保持原状态。",
    )
    add(
        "14",
        "验证",
        "partial",
        [
            "src/aistock_agent/domain/top_level/judgment_verification.py",
            "tests/unit/test_review_chain_gaps.py",
        ],
        "verify_five_questions 四 verdict + 缺观测由单测覆盖；真实次日观测验证未在本次回放执行。",
    )
    add(
        "15",
        "跨期溯源",
        "verified" if cross_dates else "partial",
        [
            "src/aistock_agent/domain/top_level/cross_period.py",
            "tests/unit/test_review_chain_gaps.py",
            script_path,
        ],
        f"对 {len(cross_dates)}/{total} 个日期用历史序列实际计算 classify_cross_period，"
        f"标签分布：{outcome.cross_period_labels or '无'}；窗口 {WINDOW} 日，"
        "缺失日期按规则计入 missing_dates/unclear。",
    )

    counts = Counter(str(node["status"]) for node in nodes)
    return {
        "schema_version": "review-chain-node-evidence.v1",
        "generated_at": generated_at,
        "date_range": [dates[0], dates[-1]] if dates else [],
        "sample_count": total,
        "summary": {
            "verified": counts.get("verified", 0),
            "partial": counts.get("partial", 0),
            "not_verified": counts.get("not_verified", 0),
        },
        "nodes": nodes,
        "pending_task6": [
            "在服务器（合并本分支后）运行 scripts/replay_review_full_chain.py --date 2026-12-10",
            "核对真实 LLM 全链产物：five_questions/refutation/gap_rounds/stop_check/writer_applied",
            "确认 review 历史行零改动，证据写入 docs/world-model/2026-12-19-任务7-验收记录.md",
        ],
    }


def _report_json(outcome: ReplayOutcome, *, generated_at: str) -> dict[str, object]:
    total = outcome.sample_count
    return {
        "schema_version": "review-depth-replay-report.v1",
        "generated_at": generated_at,
        "runs_dir": str(outcome.runs_dir),
        "facts_dir": str(outcome.facts_dir),
        "candidate_dates": outcome.candidate_dates,
        "processed_dates": outcome.processed_dates,
        "sample_count": total,
        "distribution": outcome.distribution,
        "distribution_ratio": {
            depth: round(count / total, 4) if total else 0.0
            for depth, count in outcome.distribution.items()
        },
        "candidate_distribution": outcome.candidate_distribution,
        "cross_period_labels": outcome.cross_period_labels,
        "samples": [sample.summary for sample in outcome.samples],
        "skipped": outcome.skipped,
        "failed": outcome.failed,
        "violations": outcome.violations,
        "sample_date": outcome.sample.date if outcome.sample is not None else None,
        "sample_trimmed": outcome.sample_trimmed,
    }


def _write_json(path: Path, data: Mapping[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_outputs(
    outcome: ReplayOutcome,
    *,
    md_out: Path,
    node_evidence_out: Path,
    sample_out: Path,
    json_out: Path | None = None,
    generated_at: str | None = None,
) -> dict[str, object]:
    """落盘报告/节点证据/样本（可选 JSON 报告），返回写出的路径与样本信息。"""
    stamp = generated_at or datetime.now(UTC).isoformat(timespec="seconds")
    md_out.parent.mkdir(parents=True, exist_ok=True)
    md_out.write_text(build_markdown_report(outcome, generated_at=stamp), encoding="utf-8")
    node_evidence = build_node_evidence(outcome, generated_at=stamp)
    _write_json(node_evidence_out, node_evidence)
    written: dict[str, object] = {
        "md_out": str(md_out),
        "node_evidence_out": str(node_evidence_out),
        "sample_out": str(sample_out),
        "sample_date": outcome.sample.date if outcome.sample is not None else None,
        "sample_trimmed": outcome.sample_trimmed,
    }
    if outcome.sample is not None:
        sample_out.parent.mkdir(parents=True, exist_ok=True)
        sample_text = json.dumps(outcome.sample.payload, ensure_ascii=False, indent=2)
        if len(sample_text.encode("utf-8")) > MAX_SAMPLE_BYTES:
            sample_text = json.dumps(
                outcome.sample.payload, ensure_ascii=False, separators=(",", ":")
            )
        sample_out.write_text(sample_text + "\n", encoding="utf-8")
    if json_out is not None:
        _write_json(json_out, _report_json(outcome, generated_at=stamp))
        written["json_out"] = str(json_out)
    return written


# ============================================================================
# CLI
# ============================================================================


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="任务 7：历史交易日 review 五问确定性回放 + 深度分布报告"
    )
    parser.add_argument("--runs-dir", type=Path, default=DEFAULT_RUNS_DIR)
    parser.add_argument("--facts-dir", type=Path, default=DEFAULT_FACTS_DIR)
    parser.add_argument(
        "--limit",
        type=int,
        default=12,
        help="最多处理多少个候选日期（按日期升序取最近 N 个；<=0 表示全部）",
    )
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--md-out", type=Path, default=DEFAULT_MD_OUT)
    parser.add_argument("--node-evidence-out", type=Path, default=DEFAULT_NODE_EVIDENCE_OUT)
    parser.add_argument("--sample-out", type=Path, default=DEFAULT_SAMPLE_OUT)
    parser.add_argument(
        "--min-samples",
        type=int,
        default=MIN_SAMPLES,
        help="要求的最小有效样本数（默认 10）",
    )
    parser.add_argument(
        "--fail-on-violation",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="任一校验失败/样本不足/深度分布全 fact 或全 flow 时非零退出（默认开启）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    outcome = run_replay(
        runs_dir=Path(args.runs_dir),
        facts_dir=Path(args.facts_dir),
        limit=int(args.limit),
        min_samples=int(args.min_samples),
    )
    written = write_outputs(
        outcome,
        md_out=Path(args.md_out),
        node_evidence_out=Path(args.node_evidence_out),
        sample_out=Path(args.sample_out),
        json_out=Path(args.json_out) if args.json_out else None,
    )
    print(
        json.dumps(
            {
                "sample_count": outcome.sample_count,
                "dates": [sample.date for sample in outcome.samples],
                "distribution": outcome.distribution,
                "candidate_distribution": outcome.candidate_distribution,
                "skipped": len(outcome.skipped),
                "failed": len(outcome.failed),
                "violations": outcome.violations,
                **written,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if outcome.violations and bool(args.fail_on_violation):
        print("回放校验失败（--fail-on-violation）：", file=sys.stderr)
        for violation in outcome.violations:
            print(f"  - {violation}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
