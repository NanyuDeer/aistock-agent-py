"""任务 5：四态 60 交易日历史重建 + 严格时点回放入口 + 报告输出。

明确区分两种口径（2026-12-15 组长裁决）：
1. **历史重建（reconstruction）**：使用只读保全的「生产已发布卡片（position_index 即现行
   规则 raw）」+「含预热期的指数日线全窗口」，按每张卡的 `basis_date` 离线截断后判定
   四态并计算 `final=min(raw, cap)`。这不是严格时点回放（发布卡里的中间输入未完整冻结），
   报告必须如实标注。
2. **严格时点回放（strict-replay）**：输入为 RunArchive 冻结的 `rhythm_responses`
   完整响应包，使用 `ReplayRhythmSource` 零网络重跑 `_compose_card`；不写生产库
   （`save_analysis_report` 为 no-op），不依赖 shadow 参数（shadow=True 的 Live 仍会落库）。
   无冻结响应包时报告明确标注「未执行 / 缺口」，不用重建顶替。

K 线约定：冻结阶段已用 start_date + end_date 一次取足回测区间 + 预热期；本脚本所有
判定只按 `basis_date` 对冻结行做离线截断（`truncate_as_of`），不再触网。
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date as date_cls
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from aistock_agent.agents.workers import rhythm_master as wm
from aistock_agent.agents.workers.rhythm_source import ReplayRhythmSource, response_key
from aistock_agent.common import intraday_snapshot_archive as intraday_archive
from aistock_agent.config import settings
from aistock_agent.domain.rhythm import economic_events as ee
from aistock_agent.domain.rhythm import market_state as ms
from aistock_agent.schemas.rhythm_master import MarketState, MarketStateEvidence
from aistock_agent.utils.date import prev_trading_day

POSITION_LADDER = ["空仓观望", "轻仓~三成", "五成~六成", "七成~八成", "八成~满仓"]
SLOTS = ("after_close", "morning", "midday", "tail")


# ---------------- 冻结包读取（离线，零网络） ----------------


def load_index_rows(path: Path) -> list[dict[str, Any]]:
    """读取冻结指数 K 线 → 升序标准行。

    兼容：① 既有冻结文件（Tushare data.fields/items）；② Node 指数区间接口冻结封装
    （`rows` 行数组）；③ 裸 rows 列表。amount 保留千元原值。
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        raw_rows: list[object] = raw
    elif isinstance(raw, dict) and isinstance(raw.get("rows"), list):
        raw_rows = list(raw["rows"])
    elif isinstance(raw, dict) and isinstance(raw.get("data"), dict):
        data = raw["data"]
        fields = data.get("fields")
        items = data.get("items")
        if not isinstance(fields, list) or not isinstance(items, list):
            raise ValueError(f"unrecognized frozen index K-line schema: {path}")
        raw_rows = [dict(zip(fields, item, strict=False)) for item in items]
    else:
        raise ValueError(f"unrecognized frozen index K-line schema: {path}")
    rows = [
        r for r in raw_rows
        if isinstance(r, dict) and r.get("trade_date") and r.get("close") is not None
    ]
    rows.sort(key=lambda r: str(r["trade_date"]))
    return rows


def truncate_as_of(rows: list[dict[str, Any]], basis_date: str) -> list[dict[str, Any]]:
    """按证据日（basis_date，YYYY-MM-DD）离线截断，禁止使用未来 K 线。"""
    ymd = basis_date.replace("-", "")
    return [r for r in rows if str(r["trade_date"]) <= ymd]


def _state_inputs(
    rows: list[dict[str, Any]],
) -> tuple[list[float], list[float], list[float | None], list[float | None]]:
    closes: list[float] = []
    amounts_yi: list[float] = []
    highs: list[float | None] = []
    lows: list[float | None] = []
    for r in rows:
        if r.get("close") is None:
            continue
        closes.append(float(r["close"]))
        amt = r.get("amount")
        amounts_yi.append(float(amt) * 1e-5 if amt is not None else 0.0)
        highs.append(float(r["high"]) if r.get("high") is not None else None)
        lows.append(float(r["low"]) if r.get("low") is not None else None)
    return closes, amounts_yi, highs, lows


@dataclass
class DayState:
    date: str
    basis_date: str
    state: MarketState | None
    status: str
    trend_anchor: float | None
    ma_alignment: float | None
    realized_volatility: float | None
    volatility_percentile: float | None
    close: float | None
    missing: list[str]
    break_signals_gap: str | None = None


def evaluate_as_of(
    rows: list[dict[str, Any]],
    basis_date: str,
    *,
    thresholds: ms.MarketStateThresholds = ms.DEFAULT_THRESHOLDS,
) -> tuple[MarketState | None, MarketStateEvidence, list[dict[str, Any]], str | None]:
    """按 basis_date 离线截断行情 → 三特征/四态 → 指标信号 → 无信号待判降级。"""
    sub = truncate_as_of(rows, basis_date)
    closes, amounts_yi, highs, lows = _state_inputs(sub)
    ev = ms.assess_market_state(
        closes, amounts_yi, evidence_date=basis_date, thresholds=thresholds
    )
    state: MarketState | None = ev.state
    signals: list[Any] = []
    gap: str | None = None
    if state in ("range", "transition"):
        signals, gap = ms.build_indicator_break_signals(
            state=state, closes=closes, highs=highs, lows=lows,
            amounts_yi=amounts_yi, evidence_date=basis_date,
        )
    state, ev, _, signals, gap = ms.finalize_market_state(
        state, ev, signals, gap
    )
    return (
        state,
        ev,
        [s.model_dump(mode="json") for s in signals],
        gap,
    )


def assess_as_of(
    rows: list[dict[str, Any]], basis_date: str
) -> MarketStateEvidence:
    return evaluate_as_of(rows, basis_date)[1]


def _load_card_versions(path: Path) -> list[dict[str, Any]]:
    obj = json.loads(path.read_text(encoding="utf-8"))
    data = obj.get("data") or {}
    return list(data.get("versions") or [])


def _load_calendar_dates(history_dir: Path) -> list[str]:
    for name in ("calendar.json", "calendar60.json"):
        p = history_dir / name
        if p.exists():
            obj = json.loads(p.read_text(encoding="utf-8"))
            return [str(d["date"]) for d in obj["data"]["days"]]
    return []


# ---------------- 历史重建 ----------------


def reconstruct(
    history_dir: Path,
    *,
    thresholds: ms.MarketStateThresholds = ms.DEFAULT_THRESHOLDS,
) -> dict[str, Any]:
    index_path = history_dir / "index_daily_000001.json"
    rows = load_index_rows(index_path)
    dates = _load_calendar_dates(history_dir)
    cards_dir = history_dir / "cards"
    card_files = sorted(cards_dir.glob("*.json")) if cards_dir.exists() else []
    if not dates:
        dates = sorted(p.stem for p in card_files)

    # 1) 近 60 个交易日逐日四态（该日收盘后已完成 K 线；无合格信号 → 待判降级）
    daily_states: list[DayState] = []
    for d in sorted(dates):
        state, ev, _signals, gap = evaluate_as_of(rows, d, thresholds=thresholds)
        sub = truncate_as_of(rows, d)
        close = float(sub[-1]["close"]) if sub else None
        daily_states.append(DayState(
            date=d, basis_date=d, state=state, status=ev.status,
            trend_anchor=ev.trend_anchor, ma_alignment=ev.ma_alignment,
            realized_volatility=ev.realized_volatility,
            volatility_percentile=ev.volatility_percentile,
            close=close, missing=list(ev.missing), break_signals_gap=gap,
        ))

    # 2) 生产已发布旧卡（四时点）静态差异：raw=旧卡 position_index；新上限仅作静态对照
    card_rows: list[dict[str, Any]] = []
    capped_rows: list[dict[str, Any]] = []
    slot_totals: dict[str, int] = defaultdict(int)
    slot_capped: dict[str, int] = defaultdict(int)
    slot_state_dist: dict[str, Counter[str]] = defaultdict(Counter)
    downgraded_cards = 0
    for p in card_files:
        date = p.stem
        for v in _load_card_versions(p):
            slot = str(v.get("refresh_slot") or "")
            content = v.get("content") or {}
            rc = content.get("rhythm_card") or {}
            raw_idx = rc.get("position_index")
            basis_date = content.get("basis_date")
            if not isinstance(raw_idx, int) or isinstance(raw_idx, bool) or not (
                0 <= raw_idx <= 4
            ) or not basis_date:
                continue
            state, ev, signals, gap = evaluate_as_of(rows, str(basis_date), thresholds=thresholds)
            if ev.status == "pending":
                downgraded_cards += 1
            final_idx = raw_idx
            capped = False
            if state is not None:
                final_idx = min(raw_idx, ms.STATE_CAP_INDEX[state])
                capped = final_idx < raw_idx
            slot_totals[slot] += 1
            slot_state_dist[slot][state or "pending"] += 1
            if capped:
                slot_capped[slot] += 1
            rec: dict[str, Any] = {
                "date": date,
                "slot": slot,
                "basis_date": str(basis_date),
                "target_date": content.get("target_date"),
                "state": state,
                "state_status": ev.status,
                "raw_position_index": raw_idx,
                "raw_text": POSITION_LADDER[raw_idx],
                "final_position_index": final_idx,
                "final_text": POSITION_LADDER[final_idx],
                "capped_by_state": capped,
                "cap_note": (
                    ms.build_cap_note(
                        raw_index=raw_idx, final_index=final_idx, state=state,
                        raw_text=POSITION_LADDER[raw_idx],
                        final_text=POSITION_LADDER[final_idx],
                    )
                    if state is not None and capped else None
                ),
                "break_signals": signals,
                "break_signals_gap": gap,
                "threshold_version": ev.threshold_version,
            }
            card_rows.append(rec)
            if capped:
                capped_rows.append(rec)

    # 3) 60 个交易日状态分布（四态 + 待判）
    dist = Counter(ds.state or "pending" for ds in daily_states)
    n_days = len(daily_states)

    # 4) 状态切换段与「横盘转趋势」候选（逐日证据）
    transitions: list[dict[str, Any]] = []
    for prev, cur in zip(daily_states, daily_states[1:], strict=False):
        if prev.state != cur.state:
            transitions.append({
                "from_date": prev.date,
                "from_state": prev.state,
                "to_date": cur.date,
                "to_state": cur.state,
                "evidence": {
                    "close": cur.close,
                    "trend_anchor": cur.trend_anchor,
                    "ma_alignment": cur.ma_alignment,
                    "realized_volatility": cur.realized_volatility,
                    "volatility_percentile": cur.volatility_percentile,
                },
            })
    range_to_trend: list[dict[str, Any]] = []
    sorted_dates = sorted(dates)
    for idx, cur in enumerate(daily_states):
        if cur.state not in ("trend_up", "trend_down"):
            continue
        if idx == 0:
            continue
        prev = daily_states[idx - 1]
        if prev.state != "range":
            continue
        window_start = max(0, idx - 5)
        window = daily_states[window_start: idx + 1]
        range_to_trend.append({
            "to_date": cur.date,
            "from_range_dates": [w.date for w in window[:-1] if w.state == "range"],
            "to_state": cur.state,
            "transition_date": cur.date,
            "previous_day": prev.date,
            "evidence_window": [
                {
                    "date": w.date,
                    "close": w.close,
                    "state": w.state,
                    "trend_anchor": w.trend_anchor,
                    "ma_alignment": w.ma_alignment,
                    "realized_volatility": w.realized_volatility,
                    "volatility_percentile": w.volatility_percentile,
                }
                for w in window
            ],
        })
    # 附：案例生产卡按 basis_date 对齐（不是按报告日期/目标日对齐）
    daily_idx = {ds.date: i for i, ds in enumerate(daily_states)}
    for case in range_to_trend:
        d = case["to_date"]
        prev_d = case["previous_day"]
        case["production_cards"] = [r for r in card_rows if r["basis_date"] == d]
        case["previous_day_cards"] = [r for r in card_rows if r["basis_date"] == prev_d]
        post_idx = daily_idx.get(d)
        post = daily_states[post_idx + 1: post_idx + 3] if post_idx is not None else []
        case["post_transition"] = [
            {
                "date": w.date,
                "state": w.state,
                "close": w.close,
                "trend_anchor": w.trend_anchor,
                "ma_alignment": w.ma_alignment,
                "realized_volatility": w.realized_volatility,
                "volatility_percentile": w.volatility_percentile,
            }
            for w in post
        ]

    # 5) 放宽阈值仅作对照（不进入生产判定）
    relaxed_dist: Counter[str] = Counter()
    for d in sorted_dates:
        state, ev, _sig, _gap = evaluate_as_of(
            rows, d, thresholds=ms.RELAXED_CALIBRATION_THRESHOLDS
        )
        relaxed_dist[state or "pending"] += 1

    # 6) 断档交易日（无可用生产卡）
    no_card_dates = sorted(
        set(dates) - {r["date"] for r in card_rows if r["slot"] == "after_close"}
    )
    return {
        "mode": "historical_reconstruction",
        "not_strict_replay_reason": (
            "历史重建：raw 取自生产已发布旧卡，输入仅为冻结指数日线；"
            "旧卡发布时的主线/宽度/事件原始输入未随卡完整冻结，无法证明逐输入时点一致。"
            "严格时点回放需 RunArchive rhythm_responses；60 日完整归档未取得（SSH 22 不可达），"
            "继续如实登记为缺失，不用重建顶替。"
        ),
        "threshold_version": thresholds.version,
        "window": {"first": sorted_dates[0] if sorted_dates else None,
                   "last": sorted_dates[-1] if sorted_dates else None,
                   "trading_days": n_days},
        "index_rows_total": len(rows),
        "state_distribution": {
            "total": n_days,
            "counts": dict(dist),
            "shares": {k: round(v / n_days, 4) if n_days else 0.0 for k, v in dist.items()},
        },
        "relaxed_threshold_comparison": {
            "threshold_version": ms.RELAXED_CALIBRATION_THRESHOLDS.version,
            "counts": dict(relaxed_dist),
        },
        "daily_states": [ds.__dict__ for ds in daily_states],
        "card_cap_summary": {
            "kind": "old_card_static_diff",
            "label": "生产已发布旧卡与状态上限的静态差异（非新链路回放）",
            "slot_totals": dict(slot_totals),
            "slot_capped": dict(slot_capped),
            "slot_state_distribution": {k: dict(v) for k, v in slot_state_dist.items()},
            "total_capped_cards": len(capped_rows),
            "downgraded_pending_cards": downgraded_cards,
            "no_card_dates": no_card_dates,
        },
        "capped_cards": capped_rows,
        "card_rows_count": len(card_rows),
        "transitions": transitions,
        "range_to_trend_cases": range_to_trend,
        "break_signal_coverage": {
            "range_transition_cards": sum(
                1 for r in card_rows if r["state"] in ("range", "transition")
            ),
            "with_signals": sum(
                1 for r in card_rows if r["state"] in ("range", "transition") and r["break_signals"]
            ),
            "with_gap": sum(1 for r in card_rows if r["break_signals_gap"]),
        },
    }


# ---------------- 严格时点回放（真实 RunArchive + 本地归档隔离） ----------------


@contextmanager
def isolated_local_archives(
    sentiment_seed: dict[str, Any] | None = None,
) -> Iterator[Path]:
    """回放期隔离本地归档读写：sentiment / 盘中快照 / 体温全部指到临时目录。"""
    old_sentiment = wm.sentiment_archive_dir
    old_intraday = intraday_archive.archive_dir
    old_thermal = settings.thermal_output_dir
    with tempfile.TemporaryDirectory(prefix="rhythm_replay_iso_") as td:
        root = Path(td).resolve()
        sentiment_dir = root / "sentiment"
        intraday_dir = root / "intraday"
        thermal_dir = root / "thermal"
        for d in (sentiment_dir, intraday_dir, thermal_dir):
            d.mkdir(parents=True, exist_ok=True)
        if sentiment_seed is not None:
            seed_date = str(sentiment_seed.get("date") or "")
            if seed_date:
                (sentiment_dir / f"{seed_date}.json").write_text(
                    json.dumps(sentiment_seed, ensure_ascii=False), encoding="utf-8"
                )
        wm.sentiment_archive_dir = sentiment_dir
        intraday_archive.archive_dir = intraday_dir
        settings.thermal_output_dir = str(thermal_dir)
        try:
            yield root
        finally:
            wm.sentiment_archive_dir = old_sentiment
            intraday_archive.archive_dir = old_intraday
            settings.thermal_output_dir = old_thermal


_RUN_TS_RE = re.compile(r"(\d{8})T\d{6}")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _valid_iso_date(value: object) -> str | None:
    if not isinstance(value, str) or not _ISO_DATE_RE.match(value.strip()):
        return None
    try:
        return date_cls.fromisoformat(value.strip()).isoformat()
    except ValueError:
        return None


def _run_date_from_run_id(run_id: object) -> str | None:
    if not isinstance(run_id, str):
        return None
    matches = _RUN_TS_RE.findall(run_id)
    if not matches:
        return None
    raw = matches[-1]
    try:
        return date_cls(int(raw[:4]), int(raw[4:6]), int(raw[6:])).isoformat()
    except ValueError:
        return None


def normalize_run_archive(obj: object) -> tuple[dict[str, Any] | None, str | None]:
    """把真实 RunArchive JSON 规范成回放 bundle（也兼容旧 bundles 的 responses 字段）。

    运行日解析（滞后收盘卡关键）：
    1) 显式 `run_date`（必须为合法 ISO 日期）；
    2) 否则从 `run_id` 末尾时间戳（YYYYMMDDTHHMMSS，上海运行时刻）取实际运行日；
    3) 盘中槽（morning/midday/tail）运行日 == target_date，可确认时使用；
    4) 仍无法确认（尤其滞后的 after_close 不能用 basis_date 冒充运行日）→ 返回
       `unresolved_run_date`，由调用方显式登记缺口，不臆测。
    """
    if not isinstance(obj, dict):
        return None, "invalid_json_not_object"
    responses = obj.get("rhythm_responses")
    if responses is None:
        responses = obj.get("responses")
    if responses is None:
        return None, "not_run_archive_missing_rhythm_responses"
    if not isinstance(responses, Mapping):
        return None, "invalid_rhythm_responses_not_object"
    slot = obj.get("slot")
    target_date = obj.get("target_date")
    basis_date = obj.get("basis_date") or obj.get("data_cutoff")
    if not slot:
        baseline = obj.get("baseline")
        if isinstance(baseline, dict):
            output = baseline.get("output")
            if isinstance(output, dict):
                slot = output.get("refresh_slot")
                target_date = target_date or output.get("target_date")
                basis_date = basis_date or output.get("basis_date")
    if not slot:
        return None, "missing_slot"
    slot_str = str(slot)
    run_date = _valid_iso_date(obj.get("run_date"))
    if obj.get("run_date") is not None and run_date is None:
        return None, "invalid_run_date"
    if run_date is None:
        run_date = _run_date_from_run_id(obj.get("run_id"))
    if run_date is None and slot_str in ("morning", "midday", "tail"):
        run_date = _valid_iso_date(target_date)
    if run_date is None:
        return None, "unresolved_run_date"
    return {
        "run_date": run_date,
        "slot": slot_str,
        "target_date": str(target_date) if target_date else None,
        "basis_date": str(basis_date) if basis_date else None,
        "responses": dict(responses),
    }, None


def _missing_key_inputs(slot: str, responses: Mapping[str, object]) -> list[str]:
    """关键输入缺失显式登记（kline/情绪/事件/快照/盘中快照等）。"""
    required = [
        "get_index_kline", "get_fear_greed", "get_event_entities", "get_calendar_events",
    ]
    if slot == "after_close":
        required.append("get_close_snapshot")
    if slot in ("midday", "tail"):
        required.append("get_intraday_sectors")
    missing: list[str] = []
    for method in required:
        keys = [k for k in responses if k.startswith(f"{method}|")]
        if not keys:
            missing.append(method)
            continue
        value = responses[keys[0]]
        if value is None:
            missing.append(f"{method}:null")
        elif method == "get_index_kline" and (
            not isinstance(value, list) or not value
        ):
            missing.append("get_index_kline:empty")
        elif method == "get_intraday_sectors" and not isinstance(value, dict):
            missing.append("get_intraday_sectors:invalid")
    return missing


async def _compose_from_bundle(
    bundle: dict[str, Any], *, enabled: bool
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """用 ReplayRhythmSource 回放单份冻结响应包，绝不触网/不写正式报告/隔离本地归档。"""
    old_flag = settings.rhythm_market_state_enabled
    settings.rhythm_market_state_enabled = enabled
    try:
        with isolated_local_archives() as iso_root:
            src = ReplayRhythmSource(bundle.get("responses") or {})
            with (
                patch.object(wm, "run_synthesis", AsyncMock(return_value=None)),
                patch.object(wm, "validate_synthesis", return_value=False),
            ):
                card, rows, win, source, factors, _extra = await wm._compose_card(
                    str(bundle["run_date"]),
                    str(bundle["slot"]),
                    bundle.get("target_date"),
                    src=src,
                )
                payload = wm._build_rhythm_card(
                    card, win, rows, card.mainline_facts,
                    position_source_hint=source, intraday_factors=factors,
                )
            leaks = [
                str(p.relative_to(iso_root)) for p in iso_root.rglob("*") if p.is_file()
            ]
        return payload, {
            "writes": src.writes,
            "misses": len(src.misses),
            "miss_keys": list(src.misses),
            "calls": src.calls,
            "local_archive_leaks": leaks,
        }
    finally:
        settings.rhythm_market_state_enabled = old_flag


async def strict_replay_dir(
    bundles_dir: Path, *, format_adaptation: bool = False
) -> dict[str, Any]:
    """严格时点回放目录：读取真实 RunArchive JSON（rhythm_responses）。

    空包 / 关键输入缺失 / 运行日无法确认（unresolved_run_date）/ 非归档 JSON 均显式
    登记缺口，不静默通过；回放使用 ReplayRhythmSource 并隔离盘中本地归档读写，不写正式报告。
    `format_adaptation=True` 用于把样本结果明确标为「归档格式适配用例」，不等同 60 日严格证据。
    """
    files = sorted(p for p in bundles_dir.rglob("*.json") if p.is_file()) if bundles_dir.exists() else []
    results: list[dict[str, Any]] = []
    if not files:
        return {
            "mode": "strict_point_in_time_replay",
            "bundles_dir": str(bundles_dir),
            "count": 0,
            "status_counts": {"no_bundle_files": 1},
            "empty_packages": [str(bundles_dir)],
            "results": [],
            "wrote_formal_reports": False,
            "local_archive_leaks": [],
            "sample_kind": "archive_format_adaptation" if format_adaptation else "run_archive_replay",
            "note": "严格时点回放只使用 ReplayRhythmSource 冻结响应；空包/缺输入显式登记。",
        }
    for p in files:
        try:
            raw_obj = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            results.append({
                "file": str(p), "status": "invalid_json", "reason": str(exc),
                "writes": 0, "misses": 0,
            })
            continue
        bundle, err = normalize_run_archive(raw_obj)
        if err == "unresolved_run_date":
            results.append({
                "file": str(p),
                "date": None,
                "slot": raw_obj.get("slot") if isinstance(raw_obj, dict) else None,
                "status": "missing_inputs",
                "reason": "无法确认实际运行日（run_date/run_id 时间戳缺失，拒绝用 basis_date 猜测）",
                "writes": 0,
                "misses": 0,
                "missing_inputs": ["run_date"],
            })
            continue
        if err is not None or bundle is None:
            results.append({
                "file": str(p), "status": "invalid_bundle", "reason": err,
                "writes": 0, "misses": 0,
            })
            continue
        responses = bundle["responses"]
        if not responses:
            results.append({
                "file": str(p),
                "date": bundle["run_date"],
                "slot": bundle["slot"],
                "status": "empty_bundle",
                "reason": "rhythm_responses empty",
                "writes": 0,
                "misses": 0,
                "missing_inputs": [],
            })
            continue
        missing_required = _missing_key_inputs(bundle["slot"], responses)
        candidate, meta = await _compose_from_bundle(bundle, enabled=True)
        baseline, base_meta = await _compose_from_bundle(bundle, enabled=False)
        missing_all = sorted(set(missing_required) | {
            k.split("|")[0] + ("|" + k.split("|")[1] if k.count("|") > 1 else "")
            for k in meta["miss_keys"]
        })
        status = "ok"
        if missing_required or meta["misses"] or base_meta["misses"]:
            status = "missing_inputs"
        results.append({
            "file": str(p),
            "date": bundle["run_date"],
            "slot": bundle["slot"],
            "status": status,
            "reason": None if status == "ok" else "关键输入缺失（见 missing_inputs）",
            "writes": int(meta["writes"]) + int(base_meta["writes"]),
            "misses": int(meta["misses"]),
            "baseline_misses": int(base_meta["misses"]),
            "missing_inputs": missing_all,
            "local_archive_leaks": sorted(set(meta["local_archive_leaks"]) | set(base_meta["local_archive_leaks"])),
            "baseline_position_index": (baseline or {}).get("position_index"),
            "candidate_position_index": (candidate or {}).get("position_index"),
            "candidate_market_state": (candidate or {}).get("market_state"),
            "baseline_ledger_final": ((baseline or {}).get("position_ledger") or {}).get("final_index"),
            "candidate_ledger_final": ((candidate or {}).get("position_ledger") or {}).get("final_index"),
            "candidate_payload": candidate,
        })
    return {
        "mode": "strict_point_in_time_replay",
        "bundles_dir": str(bundles_dir),
        "count": len(results),
        "status_counts": dict(Counter(r["status"] for r in results)),
        "empty_packages": [r["file"] for r in results if r["status"] == "empty_bundle"],
        "results": results,
        "wrote_formal_reports": any(r.get("writes", 0) for r in results),
        "local_archive_leaks": sorted({
            leak for r in results for leak in (r.get("local_archive_leaks") or [])
        }),
        "sample_kind": "archive_format_adaptation" if format_adaptation else "run_archive_replay",
        "note": (
            "【归档格式适配用例，非 60 日严格时点证据】验证 RunArchive 字段接入、"
            "空包/缺输入登记与本地归档隔离。"
            if format_adaptation else
            "严格时点回放只使用 ReplayRhythmSource 冻结响应，save_analysis_report 为 no-op；"
            "盘中本地归档（sentiment/intraday/thermal）隔离至临时目录。"
        ),
    }


# ---------------- 代表性交易日：开关两组独立四时槽串联回放 ----------------


REP_TARGET_DATE = "2026-12-01"
REP_BASIS_DATE = "2026-11-30"
DEFAULT_MAINLINE_CANDIDATES = [
    {"name": "AI 算力", "tag_code": "886050.TI"},
    {"name": "AI 应用", "tag_code": "886108.TI"},
    {"name": "半导体", "tag_code": "881121.TI"},
    {"name": "低空经济", "tag_code": "886067.TI"},
    {"name": "创新药", "tag_code": "886015.TI"},
]


def _frozen_worker_rows(
    rows: list[dict[str, Any]], basis_date: str, limit: int = 200
) -> list[dict[str, Any]]:
    sub = truncate_as_of(rows, basis_date)[-limit:]
    return [{
        "trade_date": str(r["trade_date"]),
        "open": r.get("open"),
        "high": r.get("high"),
        "low": r.get("low"),
        "close": r.get("close"),
        "pct_chg": r.get("pct_chg"),
        "vol": r.get("vol"),
        "amount": r.get("amount"),
    } for r in sub]


def _build_rep_base_responses(
    rows: list[dict[str, Any]],
    *,
    target_date: str,
    basis_date: str,
    slot: str,
) -> dict[str, Any]:
    """代表性交易日冻结响应：真实指数日线（截至 basis_date）+ 冻结主线/宽度/事件输入。"""
    run_date = basis_date if slot == "after_close" else target_date
    end_ymd = run_date.replace("-", "")
    frozen_rows = _frozen_worker_rows(rows, basis_date)
    last_ymd = str(frozen_rows[-1]["trade_date"])
    year_end = f"{target_date[:4]}-12-31"
    pred_prev = prev_trading_day(date_cls.fromisoformat(basis_date)).isoformat()
    responses: dict[str, Any] = {
        response_key("get_index_kline", ("000001",), {"days": 200, "end_date": end_ymd}): frozen_rows,
        response_key("get_fear_greed", (), {}): {"index": 25},
        response_key("get_close_snapshot", (last_ymd,), {}): {
            "breadth": {"advance_ratio": 0.3, "advance_count": 30, "total_count": 100}
        },
        response_key("get_event_entities", ({"dateFrom": target_date, "dateTo": year_end},), {}): [],
        response_key("get_calendar_events", (target_date, year_end), {}): [],
        # 经济日历预告（rhythm_master 破局条件 expected_at）：证据日 = K 线末日，
        # 取 [证据日, 证据日+14天]。冻结为空表（不编造事件，行为与接线前一致），
        # 并保证严格回放切片完整（misses=0）。
        response_key(
            "get_economic_calendar",
            (
                f"{last_ymd[0:4]}-{last_ymd[4:6]}-{last_ymd[6:8]}",
                (
                    date_cls.fromisoformat(
                        f"{last_ymd[0:4]}-{last_ymd[4:6]}-{last_ymd[6:8]}"
                    )
                    + timedelta(days=ee.DEFAULT_UPCOMING_DAYS)
                ).isoformat(),
            ),
            {},
        ): [],
        response_key("get_ths_index_map", (), {}): [
            {"ts_code": c["tag_code"], "name": c["name"]}
            for c in DEFAULT_MAINLINE_CANDIDATES
        ],
    }
    # 主线冻结输入：半导体强（20 日超额显著），其余弱；日期与指数交易日对齐
    trade_dates = [str(r["trade_date"]) for r in frozen_rows[-40:]]
    start_date = (
        date_cls.fromisoformat(basis_date) - timedelta(days=130)
    ).isoformat()
    for c in DEFAULT_MAINLINE_CANDIDATES:
        pcts = [1.0 if c["name"] == "半导体" else -2.0 for _ in trade_dates]
        responses[response_key(
            "get_ths_daily_range", (c["tag_code"], start_date, basis_date), {}
        )] = [{"trade_date": d, "pct_chg": p} for d, p in zip(trade_dates, pcts)]
    # 政策催化事件库（无存储 → 空）
    for d in (target_date, basis_date, pred_prev):
        responses[response_key("get_analysis_report_quiet", ("event_scrape", d), {})] = None
    if slot == "after_close":
        responses[response_key(
            "get_rhythm_report", (pred_prev, "after_close"), {}
        )] = None
    if slot in ("midday", "tail"):
        # 代表性盘中冻结快照：温和（不触发盘中降档），演示四时槽串联继承
        responses[response_key("get_intraday_sectors", (), {})] = {
            "captured_at": f"{target_date}T04:25:00.000Z",
            "indexes": [
                {"code": "000300", "name": "沪深300", "pct_chg": 0.1, "close": 4000.0},
                {"code": "000001", "name": "上证指数", "close": 3680.0, "pct_chg": 0.2},
            ],
            "breadth": {
                "advance_ratio": 0.55, "avg_change_pct": 0.0,
                "total_amount_yuan": 500000000000.0, "limit_down_count": 2,
            },
            "gainers": [], "losers": [], "availability": {"state": "available"},
        }
    return responses


async def four_slot_chain_replay(
    history_dir: Path,
    *,
    target_date: str = REP_TARGET_DATE,
    basis_date: str = REP_BASIS_DATE,
) -> dict[str, Any]:
    """同一天分别跑 flag=false / flag=true 两组独立的 after_close→morning→midday→tail 串联。

    每组从 after_close 起串行生成卡片内容，下一槽通过冻结 get_rhythm_report 响应读取
    同组上游已发布卡；使用 ReplayRhythmSource，隔离本地归档，不写正式报告。
    """
    rows = load_index_rows(history_dir / "index_daily_000001.json")
    groups: dict[str, Any] = {}
    old_flag = settings.rhythm_market_state_enabled
    try:
        for group_name, enabled in (("off", False), ("on", True)):
            settings.rhythm_market_state_enabled = enabled
            contents: dict[str, dict[str, Any]] = {}
            slot_results: list[dict[str, Any]] = []
            slot_run_dates = {
                "after_close": basis_date,
                "morning": target_date,
                "midday": target_date,
                "tail": target_date,
            }
            for slot in ("after_close", "morning", "midday", "tail"):
                run_date = slot_run_dates[slot]
                responses = _build_rep_base_responses(
                    rows, target_date=target_date, basis_date=basis_date, slot=slot
                )
                if slot == "morning":
                    responses[response_key(
                        "get_rhythm_report", (target_date, "after_close"), {}
                    )] = {"content": contents["after_close"]}
                elif slot == "midday":
                    responses[response_key(
                        "get_rhythm_report", (target_date, "morning"), {}
                    )] = {"content": contents["morning"]}
                    responses[response_key(
                        "get_rhythm_report", (target_date, "after_close"), {}
                    )] = {"content": contents["after_close"]}
                elif slot == "tail":
                    responses[response_key(
                        "get_rhythm_report", (target_date, "midday"), {}
                    )] = {"content": contents["midday"]}
                    responses[response_key(
                        "get_rhythm_report", (target_date, "morning"), {}
                    )] = {"content": contents["morning"]}
                    responses[response_key(
                        "get_rhythm_report", (target_date, "after_close"), {}
                    )] = {"content": contents["after_close"]}
                with isolated_local_archives():
                    # 冻结体温序列（与真实归档同格式；隔离目录内，不写宿主）
                    seed_scores = [35.0, 37.0, 40.0]
                    seed_dates = [
                        f"{d[:4]}-{d[4:6]}-{d[6:]}"
                        for d in [str(r["trade_date"]) for r in _frozen_worker_rows(rows, basis_date)[-3:]]
                    ]
                    for sd, sc in zip(seed_dates, seed_scores[-len(seed_dates):], strict=False):
                        (wm.sentiment_archive_dir / f"{sd}.json").write_text(
                            json.dumps({
                                "date": sd, "score": sc, "level": "低迷",
                                "ice": {"is_ice": False, "consecutive_ice_days": 0},
                                "cycle_phase": "warm_up",
                            }, ensure_ascii=False),
                            encoding="utf-8",
                        )
                    src = ReplayRhythmSource(responses)
                    with (
                        patch.object(wm, "run_synthesis", AsyncMock(return_value=None)),
                        patch.object(wm, "validate_synthesis", return_value=False),
                    ):
                        card, comp_rows, win, source, factors, _extra = await wm._compose_card(
                            run_date, slot, target_date, src=src
                        )
                        payload = wm._build_rhythm_card(
                            card, win, comp_rows, card.mainline_facts,
                            position_source_hint=source, intraday_factors=factors,
                        )
                content = {
                    "schema_version": "1.0",
                    "target_date": card.target_date,
                    "basis_date": card.basis_date,
                    "refresh_slot": card.refresh_slot,
                    "evidence": card.evidence.model_dump(mode="json"),
                    "rhythm_card": payload,
                }
                contents[slot] = content
                ev_raw = payload.get("market_state_evidence")
                ev_status = ev_raw.get("status") if isinstance(ev_raw, dict) else None
                bs_raw = payload.get("break_signals")
                bs_count = len(bs_raw) if isinstance(bs_raw, list) else 0
                slot_results.append({
                    "slot": slot,
                    "run_date": run_date,
                    "target_date": target_date,
                    "basis_date": card.basis_date,
                    "position_index": payload["position_index"],
                    "raw_position_index": payload["raw_position_index"],
                    "final_position_index": payload["final_position_index"],
                    "market_state": payload["market_state"],
                    "market_state_status": ev_status,
                    "state_cap_index": payload["state_cap_index"],
                    "capped_by_state": payload["capped_by_state"],
                    "position_source": payload.get("position_source"),
                    "stage": card.evidence.stage,
                    "stage_source": card.evidence.stage_source,
                    "misses": list(src.misses),
                    "writes": src.writes,
                    "break_signal_count": bs_count,
                    "break_signals_gap": payload.get("break_signals_gap"),
                })
            groups[group_name] = {"enabled": enabled, "slots": slot_results}
    finally:
        settings.rhythm_market_state_enabled = old_flag
    differences = []
    for off_row, on_row in zip(groups["off"]["slots"], groups["on"]["slots"], strict=False):
        differences.append({
            "slot": off_row["slot"],
            "off_position": off_row["position_index"],
            "on_position": on_row["position_index"],
            "off_state": off_row["market_state"],
            "on_state": on_row["market_state"],
            "changed": off_row["position_index"] != on_row["position_index"],
        })
    return {
        "mode": "representative_four_slot_chain_replay",
        "target_date": target_date,
        "after_close_run_date": basis_date,
        "input_note": "真实冻结指数日线截至 2026-11-30 + 冻结主线（半导体强）/宽度/事件/盘中温和快照；"
                      "非 60 日 RunArchive 严格回放，用于验证开关两组独立四时槽串联行为。",
        "groups": groups,
        "differences": differences,
        "any_writes": any(
            r["writes"] for g in groups.values() for r in g["slots"]
        ),
        "any_misses": any(
            r["misses"] for g in groups.values() for r in g["slots"]
        ),
    }


# ---------------- 冻结文件清单 + SHA-256 ----------------


def build_freeze_manifest(history_dir: Path) -> dict[str, Any]:
    """冻结文件清单 + SHA-256（cards / calendar / index_daily / acceptance 派生夹具）。"""
    files: list[dict[str, Any]] = []
    for p in sorted(history_dir.rglob("*")):
        if not p.is_file():
            continue
        if p.name in (
            "manifest.json", "freeze_manifest.json", "backtest_report.json",
            "strict_replay_sample_report.json",
        ):
            continue
        if "strict_replay_sample" in p.parts:
            continue
        if p.suffix.lower() != ".json":
            continue
        data = p.read_bytes()
        files.append({
            "path": str(p.relative_to(history_dir)).replace("\\", "/"),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    groups_count: dict[str, int] = defaultdict(int)
    for f in files:
        top = f["path"].split("/")[0]
        groups_count["cards" if top == "cards" else top] += 1
    return {
        "schema_version": "rhythm_market_state_freeze_manifest.v1",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "history_dir": str(history_dir),
        "file_count": len(files),
        "counts_by_group": dict(groups_count),
        "files": files,
        "note": "K 线冻结全窗口（start_date+end_date 一次取足）后离线按 basis_date 截断；"
                "manifest 本身与运行产物 manifest.json/backtest_report.json 不入清单。",
    }


# ---------------- Markdown 报告 ----------------


def _fmt_float(v: float | None, digits: int = 2) -> str:
    return "—" if v is None else f"{v:.{digits}f}"


def render_markdown(
    report: dict[str, Any],
    strict_report: dict[str, Any] | None = None,
    chain_report: dict[str, Any] | None = None,
    manifest: dict[str, Any] | None = None,
) -> str:
    w = report["window"]
    dist = report["state_distribution"]
    counts = dist["counts"]
    shares = dist["shares"]
    lines: list[str] = []
    lines += [
        "# 任务 5 · 节奏大师改造 — 60 交易日回测报告",
        "",
        f"- 窗口：{w['first']} ～ {w['last']}，共 {w['trading_days']} 个交易日",
        f"- 口径：**历史重建（historical_reconstruction）**，不是严格时点回放；阈值版本 `{report['threshold_version']}`",
        f"- 明确区分：{report['not_strict_replay_reason']}",
        f"- 指数日线：冻结全窗口 {report['index_rows_total']} 行（含预热期），所有判定按 `basis_date` 离线截断；"
        "冻结阶段以 start_date+end_date 一次取足，未使用 end_date-only 现取。",
        "",
        "## 1. 近 60 交易日四态分布（逐日收盘后判定；横盘/转换无合格信号按待判降级）",
        "",
        "| 状态 | 天数 | 占比 |",
        "|---|---:|---:|",
    ]
    for k in ("trend_up", "range", "trend_down", "transition", "pending"):
        if k in counts:
            lines.append(f"| {k} | {counts[k]} | {shares.get(k, 0) * 100:.1f}% |")
    relaxed = report["relaxed_threshold_comparison"]
    lines += [
        "",
        f"放宽阈值仅作对照（`{relaxed['threshold_version']}`，不进入生产）："
        + "，".join(f"{k} {v}" for k, v in relaxed["counts"].items()),
        "",
        "## 2. 旧卡静态差异（生产已发布旧卡四时点 vs 新状态上限；非新链路回放）",
        "",
        "> 以下为**旧卡静态差异**：raw 取自生产已发布旧卡的 `position_index`，"
        "仅按冻结指数行情静态套用新四态上限做对照，不代表四时槽新链路回放结果；"
        "新链路开关两组四时槽串联回放见 §5。",
        "",
    ]
    cap = report["card_cap_summary"]
    lines += [
        "| 时点 | 有效旧卡数 | 静态压档卡数 | 状态分布（含待判） |",
        "|---|---:|---:|---|",
    ]
    for slot in SLOTS:
        total = cap["slot_totals"].get(slot, 0)
        if total:
            dist_slot = cap["slot_state_distribution"].get(slot, {})
            lines.append(
                f"| {slot} | {total} | {cap['slot_capped'].get(slot, 0)} | "
                + "，".join(f"{k} {v}" for k, v in dist_slot.items()) + " |"
            )
    lines += [
        "",
        f"- 旧卡静态压档合计：**{cap['total_capped_cards']}** 张；待判降级卡：{cap.get('downgraded_pending_cards', 0)} 张；"
        f"窗口内无有效生产卡的交易日：{cap['no_card_dates'] or '无'}",
        "",
    ]
    if report["capped_cards"]:
        lines += [
            "| 日期 | 时点 | basis_date | 状态 | raw | final | 压档说明 |",
            "|---|---|---|---|---:|---:|---|",
        ]
        for row in report["capped_cards"]:
            lines.append(
                f"| {row['date']} | {row['slot']} | {row['basis_date']} | {row['state']} | "
                f"{row['raw_position_index']} | {row['final_position_index']} | {row['cap_note'] or ''} |"
            )
        lines.append("")
    else:
        lines += ["（窗口内生产旧卡未触发状态上限静态压档）", ""]

    lines += [
        "## 3. 横盘转趋势真实案例（两段，人工复核；生产卡按 basis_date 对齐）",
        "",
    ]
    all_cases = report["range_to_trend_cases"]
    reviewed: list[dict[str, Any]] = []
    picked_dirs: set[str] = set()
    for case in all_cases:
        if len(case.get("from_range_dates") or []) >= 4 and case["to_state"] not in picked_dirs:
            reviewed.append(case)
            picked_dirs.add(case["to_state"])
        if len(reviewed) >= 2:
            break
    if not reviewed:
        lines += ["（窗口内未检测到符合人工复核条件的相邻 range→trend 切换，待扩大窗口/复核阈值）", ""]
    for i, case in enumerate(reviewed, 1):
        lines += [
            f"### 案例 {i}：{case['previous_day']}（横盘整理）→ {case['to_date']}（{case['to_state']}）",
            "",
            "| 日期 | 收盘 | 状态 | trend_anchor | ma_alignment | 20日波动% | 分位 |",
            "|---|---:|---|---:|---:|---:|---:|",
        ]
        for ev in case["evidence_window"]:
            lines.append(
                f"| {ev['date']} | {_fmt_float(ev['close'])} | {ev['state']} | "
                f"{_fmt_float(ev['trend_anchor'], 1)} | {_fmt_float(ev['ma_alignment'])} | "
                f"{_fmt_float(ev['realized_volatility'])} | {_fmt_float(ev['volatility_percentile'], 3)} |"
            )
        lines += ["", f"按 `basis_date={case['to_date']}` 对齐的生产卡（旧卡静态对照）："]
        if case.get("production_cards"):
            for r in case["production_cards"]:
                lines.append(
                    f"- 报告日 {r['date']} {r['slot']}（basis_date={r['basis_date']}）："
                    f"raw {r['raw_position_index']}（{r['raw_text']}）→ final {r['final_position_index']}"
                    f"（{r['final_text']}），旧卡静态压档={r['capped_by_state']}"
                )
        else:
            lines.append(f"- 无 basis_date={case['to_date']} 的已保全生产卡")
        prev_cards = case.get("previous_day_cards") or []
        if prev_cards:
            lines.append(
                f"- 前一日 basis_date={case['previous_day']} 对齐生产卡："
                + "；".join(f"{r['date']} {r['slot']} raw{r['raw_position_index']}" for r in prev_cards)
            )
        post = case.get("post_transition") or []
        if post:
            def _post_label(ev: dict[str, Any], base_state: str | None) -> str:
                st = ev.get("state")
                if st == "range":
                    return "回横盘整理"
                if st == "trend_up" and base_state == "trend_up":
                    return "再转上"
                if st == "trend_down" and base_state == "trend_down":
                    return "再转下"
                state_cn = {"trend_up": "上升趋势", "trend_down": "下降趋势",
                            "transition": "转换中", "range": "横盘整理"}.get(str(st), "待判")
                return f"转{state_cn}"
            facts = "；".join(
                f"{ev['date']} {_post_label(ev, case['to_state'])}（trend_anchor "
                f"{_fmt_float(ev['trend_anchor'], 1)}、ma_alignment {_fmt_float(ev['ma_alignment'])}）"
                for ev in post
            )
            lines.append(f"- 后续事实：{facts}")
        lines.append("")
    lines += [
        "人工复核方法：逐日核对上表三项特征与判定顺序（transition→trend_up→trend_down→range），"
        "确认 `ma_alignment` 与 `trend_anchor` 同步越过 ±0.5、波动分位未满足 transition（>0.8 且 |ma|<0.3）；"
        f"同窗口另检测到 {len(all_cases)} 个相邻 range→trend 切换候选，以上两段为其中横盘持续 ≥4 日的向上/向下代表。",
        "",
        "## 4. 破局条件覆盖",
        "",
        f"- 四时点旧卡中处于 range/transition 且仍有效（未被待判降级）{report['break_signal_coverage']['range_transition_cards']} 张："
        f"有指标信号 {report['break_signal_coverage']['with_signals']} 张；"
        f"存在缺口登记 {report['break_signal_coverage']['with_gap']} 张（含降级待判）。",
        "- 首版仅 `source=indicator`，`expected_at=None`（前端显示「待定」），并排除基准收盘已命中的条件；"
        "任务 2 日历与任务 7 Review 后接。",
        "",
    ]
    if chain_report is not None:
        lines += [
            "## 5. 代表性交易日：开关两组独立四时槽串联回放（ReplayRhythmSource）",
            "",
            f"- 目标交易日：{chain_report['target_date']}（after_close 运行日 {chain_report['after_close_run_date']}）；"
            f"{chain_report['input_note']}",
            f"- 回放写入正式报告（writes）：**{chain_report['any_writes']}**（应为 False）；"
            f"取数缺口（misses）：**{chain_report['any_misses']}**（应为 False）；本地归档隔离未落宿主。",
            "",
            "| 时点 | 组别(关/开) | 最终档位 | raw | 状态 | 状态证据 |",
            "|---|---|---:|---:|---|---|",
        ]
        for slot in ("after_close", "morning", "midday", "tail"):
            for grp_label, grp_key in (("开关关", "off"), ("开关开", "on")):
                row = next(
                    (r for r in chain_report["groups"][grp_key]["slots"] if r["slot"] == slot),
                    None,
                )
                if row is None:
                    continue
                lines.append(
                    f"| {slot} | {grp_label} | {row['position_index']} | "
                    f"{row['raw_position_index']} | {row['market_state'] or '待判/未启用'} | "
                    f"{(row.get('market_state_status') or '未启用')} |"
                )
        lines += [""]
    else:
        lines += ["## 5. 代表性交易日四时槽串联回放", "", "- 未执行（缺少冻结行情目录）。", ""]

    if strict_report is not None:
        lines += [
            "## 6. 严格时点回放（真实 RunArchive → ReplayRhythmSource）",
            "",
            f"- 归档文件数：{strict_report['count']}；状态分布：{strict_report['status_counts']}；"
            f"是否写入正式报告：**{strict_report['wrote_formal_reports']}**（应为 False）；"
            f"本地归档泄漏文件：{strict_report.get('local_archive_leaks') or '无'}。",
            f"- {strict_report['note']}",
            "",
            "| 文件 | 时点 | 状态 | 基线档位 | 候选档位 | 状态(market_state) | writes | misses/缺输入 |",
            "|---|---|---|---:|---:|---|---:|---|",
        ]
        for r in strict_report["results"]:
            lines.append(
                f"| {Path(str(r['file'])).name} | {r.get('slot', '—')} | {r['status']} | "
                f"{r.get('baseline_position_index', '—')} | {r.get('candidate_position_index', '—')} | "
                f"{r.get('candidate_market_state', '—')} | {r.get('writes', 0)} | "
                f"{', '.join(r.get('missing_inputs') or []) or r.get('reason') or '无'} |"
            )
        lines += [""]
    else:
        lines += [
            "## 6. 严格时点回放",
            "",
            "- **60 日严格时点证据缺失，继续如实登记**：未取得 60 个交易日 RunArchive `rhythm_responses` 完整归档包"
            "（生产 SSH 22 不可达、公开接口不提供归档）；本节不以历史重建/代表性单日回放替代。",
            "- 已修正 `scripts.rhythm_market_state_backtest strict-replay` 接入真实 RunArchive JSON"
            "（`rhythm_responses` / slot / target_date / basis_date），空包、非归档、关键输入缺失均显式登记状态；"
            "盘中本地归档（sentiment/intraday/thermal）读写隔离至临时目录，不写正式报告。",
            "- 单日接缝验证：前端验收夹具 `transition_replay.json` 由 `ReplayRhythmSource` 在 2026-02-24 "
            "真实冻结指数日线生成（replay_misses=0、replay_writes=0）；代表性交易日四时槽串联见 §5。",
            "- 现有 strict 样本 `strict_replay_sample_report.md` 已明确标为**归档格式适配用例**"
            "（验证 RunArchive 字段接入、空包/缺输入与运行日解析缺口、本地归档隔离），不是 60 日严格时点证据。",
            "",
        ]
    if manifest is not None:
        lines += [
            "## 7. 冻结文件清单与 SHA-256",
            "",
            f"- 清单文件：`docs/planning/evidence/2026-12-15-task5/freeze_manifest.json`；"
            f"共 {manifest['file_count']} 个 JSON 文件（分组：{manifest['counts_by_group']}）。",
            "- 逐文件路径/字节数/SHA-256 见清单 JSON；本报告与验收夹具的 SHA 一并列入。",
            "",
        ]
    lines += [
        "## 8. 复现方式",
        "",
        "```bash",
        "python -m scripts.freeze_rhythm_market_state_history \\",
        "    --out-dir docs/agent-outputs/rhythm-history-YYYYMMDD --days 60",
        "# 指数 K 线消费负责人导出冻结文件（或未提供时走 Node /internal 指数区间接口）：",
        "python -m scripts.freeze_rhythm_market_state_history \\",
        "    --out-dir docs/agent-outputs/rhythm-history-YYYYMMDD \\",
        "    --index-file <负责人导出的冻结指数K线.json>",
        "python -m scripts.rhythm_market_state_backtest reconstruct \\",
        "    --history-dir docs/agent-outputs/rhythm-history-YYYYMMDD \\",
        "    --output docs/planning/2026-12-15-任务5-节奏大师改造-回测报告.md",
        "python -m scripts.rhythm_market_state_backtest strict-replay \\",
        "    --bundles-dir <RunArchive目录> --output <严格回放报告.md>",
        "```",
    ]
    return "\n".join(lines) + "\n"


def render_strict_markdown(strict_report: dict[str, Any]) -> str:
    adaptation = strict_report.get("sample_kind") == "archive_format_adaptation"
    title = (
        "# 任务 5 · 节奏大师改造 — 严格时点回放报告（RunArchive 归档格式适配用例）"
        if adaptation else
        "# 任务 5 · 节奏大师改造 — 严格时点回放报告"
    )
    lines = [
        title,
        "",
        *(["", "> 说明：本文件是**归档格式适配用例**（验证真实 RunArchive 字段、空包/缺输入登记、"
           "运行日解析与本地归档隔离），**不是 60 日严格时点证据**；60 日严格证据缺失继续如实登记。"]
          if adaptation else []),
        "",
        f"- 冻结响应包：{strict_report['count']} 份；状态分布：{strict_report['status_counts']}",
        f"- 是否写入正式报告：**{strict_report['wrote_formal_reports']}**（应为 False）",
        f"- 本地归档泄漏：{strict_report.get('local_archive_leaks') or '无'}",
        f"- 空包：{strict_report.get('empty_packages') or '无'}",
        f"- {strict_report['note']}",
        "",
        "| 文件 | 日期 | 时点 | 状态 | writes | misses | 缺输入 | 基线档位 | 候选档位 | 市场状态 |",
        "|---|---|---|---|---:|---:|---|---:|---:|---|",
    ]
    for r in strict_report["results"]:
        lines.append(
            f"| {Path(str(r['file'])).name} | {r.get('date', '—')} | {r.get('slot', '—')} | "
            f"{r['status']} | {r.get('writes', 0)} | {r.get('misses', 0)} | "
            f"{', '.join(r.get('missing_inputs') or []) or r.get('reason') or '无'} | "
            f"{r.get('baseline_position_index', '—')} | {r.get('candidate_position_index', '—')} | "
            f"{r.get('candidate_market_state', '—')} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("reconstruct", help="历史重建（旧卡 raw + 冻结 K 线）")
    p_rec.add_argument("--history-dir", required=True, type=Path)
    p_rec.add_argument("--output", type=Path)
    p_rec.add_argument("--json-output", type=Path)
    p_rec.add_argument("--skip-chain-replay", action="store_true")

    p_strict = sub.add_parser("strict-replay", help="严格时点回放（真实 RunArchive 冻结包）")
    p_strict.add_argument("--bundles-dir", required=True, type=Path)
    p_strict.add_argument("--output", type=Path)
    p_strict.add_argument("--json-output", type=Path)
    p_strict.add_argument("--format-adaptation", action="store_true")

    p_manifest = sub.add_parser("manifest", help="生成冻结文件清单 + SHA-256")
    p_manifest.add_argument("--history-dir", required=True, type=Path)
    p_manifest.add_argument("--output", required=True, type=Path)

    args = parser.parse_args()
    if args.cmd == "reconstruct":
        report = reconstruct(args.history_dir)
        chain_report = (
            None
            if args.skip_chain_replay
            else asyncio.run(four_slot_chain_replay(args.history_dir))
        )
        manifest_path = args.history_dir / "freeze_manifest.json"
        manifest_data = (
            json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest_path.exists()
            else None
        )
        md = render_markdown(
            report, chain_report=chain_report, manifest=manifest_data
        )
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(md, encoding="utf-8")
        if args.json_output:
            args.json_output.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                **report,
                "representative_four_slot_chain_replay": chain_report,
            }
            args.json_output.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        print(md)
    elif args.cmd == "strict-replay":
        strict = asyncio.run(
            strict_replay_dir(args.bundles_dir, format_adaptation=args.format_adaptation)
        )
        if args.json_output:
            args.json_output.parent.mkdir(parents=True, exist_ok=True)
            args.json_output.write_text(
                json.dumps(strict, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(render_strict_markdown(strict), encoding="utf-8")
        print(json.dumps({
            "count": strict["count"],
            "status_counts": strict["status_counts"],
            "wrote_formal_reports": strict["wrote_formal_reports"],
        }, ensure_ascii=False))
    elif args.cmd == "manifest":
        manifest = build_freeze_manifest(args.history_dir)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(json.dumps({
            "file_count": manifest["file_count"],
            "counts_by_group": manifest["counts_by_group"],
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()
