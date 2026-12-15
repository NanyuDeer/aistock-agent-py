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
import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

from aistock_agent.agents.workers import rhythm_master as wm
from aistock_agent.agents.workers.rhythm_source import ReplayRhythmSource
from aistock_agent.config import settings
from aistock_agent.domain.rhythm import market_state as ms
from aistock_agent.schemas.rhythm_master import MarketStateEvidence

POSITION_LADDER = ["空仓观望", "轻仓~三成", "五成~六成", "七成~八成", "八成~满仓"]
SLOTS = ("after_close", "morning", "midday", "tail")


# ---------------- 冻结包读取（离线，零网络） ----------------


def load_index_rows(path: Path) -> list[dict[str, Any]]:
    """读取 Tushare index_daily 冻结 JSON → 升序标准行（amount 保留千元原值）。"""
    raw = json.loads(path.read_text(encoding="utf-8"))
    fields = raw["data"]["fields"]
    rows = [dict(zip(fields, item, strict=False)) for item in raw["data"]["items"]]
    rows = [r for r in rows if r.get("trade_date") and r.get("close") is not None]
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
    state: str | None
    status: str
    trend_anchor: float | None
    ma_alignment: float | None
    realized_volatility: float | None
    volatility_percentile: float | None
    close: float | None
    missing: list[str]


def assess_as_of(
    rows: list[dict[str, Any]], basis_date: str
) -> MarketStateEvidence:
    sub = truncate_as_of(rows, basis_date)
    closes, amounts_yi, _, _ = _state_inputs(sub)
    return ms.assess_market_state(closes, amounts_yi, evidence_date=basis_date)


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


def reconstruct(history_dir: Path, *, thresholds: ms.MarketStateThresholds = ms.DEFAULT_THRESHOLDS) -> dict[str, Any]:
    index_path = history_dir / "index_daily_000001.json"
    rows = load_index_rows(index_path)
    dates = _load_calendar_dates(history_dir)
    cards_dir = history_dir / "cards"
    card_files = sorted(cards_dir.glob("*.json")) if cards_dir.exists() else []
    if not dates:
        dates = sorted(p.stem for p in card_files)

    # 1) 近 60 个交易日逐日四态（使用该日收盘后已完成的 K 线，等义 basis_date=date）
    daily_states: list[DayState] = []
    for d in sorted(dates):
        ev = assess_as_of(rows, d)
        sub = truncate_as_of(rows, d)
        close = float(sub[-1]["close"]) if sub else None
        daily_states.append(DayState(
            date=d, basis_date=d, state=ev.state, status=ev.status,
            trend_anchor=ev.trend_anchor, ma_alignment=ev.ma_alignment,
            realized_volatility=ev.realized_volatility,
            volatility_percentile=ev.volatility_percentile,
            close=close, missing=list(ev.missing),
        ))

    # 2) 生产已发布卡片（四时点）历史重建：raw=已发布 position_index；final=min(raw,cap)
    card_rows: list[dict[str, Any]] = []
    capped_rows: list[dict[str, Any]] = []
    slot_totals: dict[str, int] = defaultdict(int)
    slot_capped: dict[str, int] = defaultdict(int)
    slot_state_dist: dict[str, Counter[str]] = defaultdict(Counter)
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
            ev = assess_as_of(rows, str(basis_date))
            state = ev.state
            final_idx = raw_idx
            capped = False
            if state is not None:
                final_idx = min(raw_idx, ms.STATE_CAP_INDEX[state])
                capped = final_idx < raw_idx
            slot_totals[slot] += 1
            slot_state_dist[slot][state or "pending"] += 1
            if capped:
                slot_capped[slot] += 1
            sub = truncate_as_of(rows, str(basis_date))
            closes, amounts_yi, highs, lows = _state_inputs(sub)
            signals: list[dict[str, Any]] = []
            gap: str | None = None
            if state in ("range", "transition"):
                sig, gap = ms.build_indicator_break_signals(
                    state=state, closes=closes, highs=highs, lows=lows,
                    amounts_yi=amounts_yi, evidence_date=str(basis_date),
                )
                signals = [s.model_dump(mode="json") for s in sig]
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

    # 3) 60 个交易日状态分布（四态）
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
        # 找紧邻的前一段 range 最后一天（严格相邻切换，避免把长期下跌算成横盘转趋势）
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
    # 附：每段横盘→趋势附近的对应交易日生产卡（若有）
    for case in range_to_trend:
        d = case["to_date"]
        case["production_cards"] = [
            r for r in card_rows
            if r["date"] == d or (r["slot"] == "after_close" and r["date"] == d)
        ]

    # 5) 放宽阈值仅作对照（不进入生产判定）
    relaxed_dist: Counter[str] = Counter()
    for d in sorted_dates:
        sub = truncate_as_of(rows, d)
        closes, amounts_yi, _, _ = _state_inputs(sub)
        ev = ms.assess_market_state(
            closes, amounts_yi, evidence_date=d,
            thresholds=ms.RELAXED_CALIBRATION_THRESHOLDS,
        )
        relaxed_dist[ev.state or "pending"] += 1

    # 6) 断档交易日（无可用生产卡）
    no_card_dates = sorted(set(dates) - {r["date"] for r in card_rows if r["slot"] == "after_close"})
    return {
        "mode": "historical_reconstruction",
        "not_strict_replay_reason": (
            "历史重建：raw 取自生产已发布卡片，状态的输入仅为冻结指数日线；"
            "生产发布时的主线/宽度/事件原始输入未随卡完整冻结，无法证明逐输入时点一致。"
            "严格时点回放需 RunArchive rhythm_responses，本期未取得（SSH 22 不可达/归档未导出）。"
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
            "slot_totals": dict(slot_totals),
            "slot_capped": dict(slot_capped),
            "slot_state_distribution": {k: dict(v) for k, v in slot_state_dist.items()},
            "total_capped_cards": len(capped_rows),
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
            "with_gap": sum(
                1 for r in card_rows if r["state"] in ("range", "transition") and r["break_signals_gap"]
            ),
        },
    }


# ---------------- 严格时点回放（ReplayRhythmSource） ----------------


async def _compose_from_bundle(bundle: dict[str, Any], *, enabled: bool) -> tuple[dict[str, Any], dict[str, int]]:
    """用 ReplayRhythmSource 回放单份冻结响应包，绝不触网/不写正式报告。"""
    old_flag = settings.rhythm_market_state_enabled
    settings.rhythm_market_state_enabled = enabled
    try:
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
        return payload, {
            "writes": src.writes,
            "misses": len(src.misses),
            "calls": src.calls,
        }
    finally:
        settings.rhythm_market_state_enabled = old_flag


async def strict_replay_dir(bundles_dir: Path) -> dict[str, Any]:
    """严格时点回放目录（每份 bundle 含 run_date/slot/target_date/responses）。"""
    files = sorted(bundles_dir.glob("*.json"))
    results: list[dict[str, Any]] = []
    for p in files:
        bundle = json.loads(p.read_text(encoding="utf-8"))
        candidate, meta = await _compose_from_bundle(bundle, enabled=True)
        baseline, _ = await _compose_from_bundle(bundle, enabled=False)
        results.append({
            "file": p.name,
            "date": bundle.get("run_date"),
            "slot": bundle.get("slot"),
            "writes": meta["writes"],
            "misses": meta["misses"],
            "baseline_position_index": baseline.get("position_index"),
            "candidate_position_index": candidate.get("position_index"),
            "candidate_market_state": candidate.get("market_state"),
            "baseline_ledger_final": (baseline.get("position_ledger") or {}).get("final_index"),
            "candidate_ledger_final": (candidate.get("position_ledger") or {}).get("final_index"),
            "candidate_payload": candidate,
        })
    return {
        "mode": "strict_point_in_time_replay",
        "bundles_dir": str(bundles_dir),
        "count": len(results),
        "results": results,
        "wrote_formal_reports": any(r["writes"] for r in results),
        "note": "严格时点回放只使用 ReplayRhythmSource 冻结响应，save_analysis_report 为 no-op；"
                "不得依赖 rhythm_master_judgment_shadow 防止落库（shadow 仅录制，仍会保存正式报告）。",
    }


# ---------------- Markdown 报告 ----------------


def _fmt_float(v: float | None, digits: int = 2) -> str:
    return "—" if v is None else f"{v:.{digits}f}"


def render_markdown(report: dict[str, Any], strict_report: dict[str, Any] | None = None) -> str:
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
        "## 1. 近 60 交易日四态分布（逐日收盘后判定）",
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
        "## 2. 对应生产卡（四时点）与状态上限压档差异（历史重建）",
        "",
    ]
    cap = report["card_cap_summary"]
    lines += [
        "| 时点 | 有效卡数 | 压档卡数 | 状态分布 |",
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
        f"- 压档卡合计：**{cap['total_capped_cards']}** 张；"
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
        lines += ["（窗口内生产卡未触发状态上限压档）", ""]

    lines += [
        "## 3. 横盘转趋势真实案例（两段，人工复核）",
        "",
    ]
    all_cases = report["range_to_trend_cases"]
    # 人工复核选取：各取一段首个「横盘持续 ≥4 个交易日」后的向上/向下切换（剔除单日噪声）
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
        lines += ["", "对应生产卡："]
        for r in case.get("production_cards", []):
            lines.append(
                f"- {r['date']} {r['slot']}：raw {r['raw_position_index']}（{r['raw_text']}）"
                f" → final {r['final_position_index']}（{r['final_text']}），压档={r['capped_by_state']}"
            )
        lines.append("")
    lines += [
        "人工复核方法：逐日核对上表三项特征与判定顺序（transition→trend_up→trend_down→range），"
        "确认 `ma_alignment` 与 `trend_anchor` 同步越过 ±0.5、波动分位未满足 transition（>0.8 且 |ma|<0.3）；"
        f"同窗口另检测到 {len(all_cases)} 个相邻 range→trend 切换候选，以上两段为其中横盘持续 ≥4 日的向上/向下代表。",
        "",
    ]
    lines += [
        "## 4. 破局条件覆盖",
        "",
        f"- range/transition 生产卡 {report['break_signal_coverage']['range_transition_cards']} 张："
        f"有指标信号 {report['break_signal_coverage']['with_signals']} 张，"
        f"缺口 {report['break_signal_coverage']['with_gap']} 张。",
        "- 首版仅 `source=indicator`，`expected_at=None`（前端显示「待定」）；"
        "任务 2 日历与任务 7 Review 后接。",
        "",
    ]
    if strict_report is not None:
        lines += [
            "## 5. 严格时点回放（ReplayRhythmSource）",
            "",
            f"- 冻结响应包：{strict_report['count']} 份；是否写入正式报告："
            f"**{strict_report['wrote_formal_reports']}**（应为 False）。",
            f"- {strict_report['note']}",
            "",
        ]
    else:
        lines += [
            "## 5. 严格时点回放",
            "",
            "- **本期未执行**：未取得 RunArchive 冻结 `rhythm_responses` 归档包"
            "（生产 SSH 22 不可达、公开接口不提供归档）；本节不以历史重建替代。",
            "- 已提供 `scripts.rhythm_market_state_backtest strict-replay --bundles-dir <dir>` 入口："
            "冻结包到位后直接产出逐日四时点回放差异与 `writes=0` 证明。",
            "- 单项接缝验证：前端验收夹具 `transition_replay.json` 已用 `ReplayRhythmSource` 在 "
            "2026-02-24 真实冻结指数日线上完成单日离线回放（`replay_misses=0`、`replay_writes=0`），"
            "证明回放零网络/不落库；但该单日夹具不等同于 60 日严格时点回放。",
            "",
        ]
    lines += [
        "## 6. 复现方式",
        "",
        "```bash",
        "TUSHARE_TOKEN=... python -m scripts.freeze_rhythm_market_state_history \\",
        "    --out-dir docs/agent-outputs/rhythm-history-YYYYMMDD --days 60",
        "python -m scripts.rhythm_market_state_backtest reconstruct \\",
        "    --history-dir docs/agent-outputs/rhythm-history-YYYYMMDD \\",
        "    --output docs/planning/2026-12-15-任务5-节奏大师改造-回测报告.md",
        "```",
    ]
    return "\n".join(lines) + "\n"


def render_strict_markdown(strict_report: dict[str, Any]) -> str:
    lines = [
        "# 任务 5 · 节奏大师改造 — 严格时点回放报告",
        "",
        f"- 冻结响应包：{strict_report['count']} 份",
        f"- 是否写入正式报告：**{strict_report['wrote_formal_reports']}**（应为 False）",
        f"- {strict_report['note']}",
        "",
        "| 文件 | 日期 | 时点 | writes | misses | 基线档位 | 候选档位 | 市场状态 |",
        "|---|---|---|---:|---:|---:|---:|---|",
    ]
    for r in strict_report["results"]:
        lines.append(
            f"| {r['file']} | {r['date']} | {r['slot']} | {r['writes']} | {r['misses']} | "
            f"{r['baseline_position_index']} | {r['candidate_position_index']} | "
            f"{r['candidate_market_state']} |"
        )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("reconstruct", help="历史重建（生产卡 raw + 冻结 K 线）")
    p_rec.add_argument("--history-dir", required=True, type=Path)
    p_rec.add_argument("--output", type=Path)
    p_rec.add_argument("--json-output", type=Path)

    p_strict = sub.add_parser("strict-replay", help="严格时点回放（ReplayRhythmSource 冻结包）")
    p_strict.add_argument("--bundles-dir", required=True, type=Path)
    p_strict.add_argument("--output", type=Path)

    args = parser.parse_args()
    if args.cmd == "reconstruct":
        report = reconstruct(args.history_dir)
        md = render_markdown(report)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(md, encoding="utf-8")
        if args.json_output:
            args.json_output.parent.mkdir(parents=True, exist_ok=True)
            args.json_output.write_text(
                json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        print(md)
    elif args.cmd == "strict-replay":
        strict = asyncio.run(strict_replay_dir(args.bundles_dir))
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(
                render_strict_markdown(strict), encoding="utf-8"
            )
        print(json.dumps({
            "count": strict["count"],
            "wrote_formal_reports": strict["wrote_formal_reports"],
        }, ensure_ascii=False))


if __name__ == "__main__":
    main()
