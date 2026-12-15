"""用实际生产详情 JSON + 冻结行情构造任务 5 前端验收详情（FA-1～FA-7 覆盖）。

产出目录（默认 docs/agent-outputs/rhythm-history-20261215/acceptance）：
- `range_capped.json`：2026-11-30 生产卡，横盘整理 3→2 档压档（FA-1/2/3/4/5/6 待定）
- `range_uncapped.json`：2026-11-27 生产卡，横盘整理 2→2 未压档（FA-3 反向）
- `trend_up.json`：2026-12-11 生产卡，上升趋势满档未压档（四态覆盖）
- `trend_down.json`：2026-11-25 生产卡，下降趋势空仓（四态覆盖）
- `transition_replay.json`：用 ReplayRhythmSource 在 2026-02-24 真实冻结指数日线回放
  生成的「转换中」实际详情 JSON（60 日窗口内原文阈值无 transition，故取历史真实行情日）
- `calendar_date_fixture.json`：在 range_capped 基础上模拟任务 2 日历字段（expected_at 有日期）
  仅用于 FA-6 日期+日历图标展示验证；真实后端首版 indicator 信号均 expected_at=None
- `old_report.json`：2026-09-17 原始生产详情 JSON（无新字段，旧报告兼容）

注意：生产卡只读保全在 docs/agent-outputs/.../cards；本脚本只读它们，不写任何生产存储。
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
from datetime import date
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch

from aistock_agent.agents.workers import rhythm_master as wm
from aistock_agent.agents.workers.rhythm_source import ReplayRhythmSource, response_key
from aistock_agent.common import thermal_archive
from aistock_agent.config import settings
from aistock_agent.domain.rhythm import market_state as ms
from aistock_agent.domain.rhythm import rhythm_engine as engine
from aistock_agent.domain.rhythm.rhythm_position_ledger import render_causality
from aistock_agent.schemas.rhythm_master import PositionLedger
from aistock_agent.utils.date import add_trading_days, prev_trading_day

POSITION_LADDER = ["空仓观望", "轻仓~三成", "五成~六成", "七成~八成", "八成~满仓"]


def _load_rows(history_dir: Path) -> list[dict[str, Any]]:
    raw = json.loads((history_dir / "index_daily_000001.json").read_text(encoding="utf-8"))
    fields = raw["data"]["fields"]
    rows = [dict(zip(fields, it, strict=False)) for it in raw["data"]["items"]]
    rows = [r for r in rows if r.get("trade_date") and r.get("close") is not None]
    rows.sort(key=lambda r: str(r["trade_date"]))
    return rows


def _truncate(rows: list[dict[str, Any]], basis_date: str) -> list[dict[str, Any]]:
    ymd = basis_date.replace("-", "")
    return [r for r in rows if str(r["trade_date"]) <= ymd]


def _state_inputs(
    rows: list[dict[str, Any]],
) -> tuple[list[float], list[float], list[float | None], list[float | None]]:
    closes: list[float] = []
    amounts: list[float] = []
    highs: list[float | None] = []
    lows: list[float | None] = []
    for r in rows:
        closes.append(float(r["close"]))
        amounts.append(float(r["amount"]) * 1e-5 if r.get("amount") is not None else 0.0)
        highs.append(float(r["high"]) if r.get("high") is not None else None)
        lows.append(float(r["low"]) if r.get("low") is not None else None)
    return closes, amounts, highs, lows


def _apply_new_fields_to_version(
    version: dict[str, Any], rows: list[dict[str, Any]]
) -> dict[str, Any]:
    content = copy.deepcopy(version.get("content") or {})
    rc = content.get("rhythm_card") or {}
    raw_idx = rc.get("position_index")
    basis_date = str(content.get("basis_date") or "")
    if not isinstance(raw_idx, int) or not basis_date:
        return version
    sub = _truncate(rows, basis_date)
    closes, amounts, highs, lows = _state_inputs(sub)
    ev = ms.assess_market_state(closes, amounts, evidence_date=basis_date)
    state = ev.state
    cap_index = ms.STATE_CAP_INDEX[state] if state is not None else None
    sig: list[Any] = []
    gap: str | None = None
    if state in ("range", "transition"):
        sig, gap = ms.build_indicator_break_signals(
            state=state, closes=closes, highs=highs, lows=lows,
            amounts_yi=amounts, evidence_date=basis_date,
        )
    state, ev, _, sig, gap = ms.finalize_market_state(
        state, ev, sig, gap, cap_index=cap_index
    )
    cap_index = ms.STATE_CAP_INDEX[state] if state is not None else None
    final_idx = min(raw_idx, cap_index) if cap_index is not None else raw_idx
    capped = final_idx < raw_idx
    cap_note = (
        ms.build_cap_note(
            raw_index=raw_idx, final_index=final_idx, state=state,
            raw_text=POSITION_LADDER[raw_idx], final_text=POSITION_LADDER[final_idx],
        )
        if state is not None and capped
        else None
    )
    signals: list[dict[str, Any]] = [s.model_dump(mode="json") for s in sig]

    ledger_payload = rc.get("position_ledger")
    new_ledger_payload = ledger_payload
    causality = content.get("evidence") and rc.get("causality_text")
    if isinstance(ledger_payload, dict):
        try:
            ledger = PositionLedger.model_validate(ledger_payload)
            if state is not None:
                ledger = engine.apply_state_cap_to_ledger(
                    ledger, raw_index=raw_idx, state=state
                )
            else:
                ledger = ledger.model_copy(update={
                    "items": [i for i in ledger.items if i.key != "market_state"],
                    "raw_index": raw_idx,
                    "final_index": raw_idx,
                    "state_cap_index": None,
                    "market_state": None,
                    "capped_by_state": False,
                })
            new_ledger_payload = ledger.model_dump(mode="json")
            if causality:
                rc["causality_text"] = render_causality(ledger).model_dump(mode="json")
        except Exception:  # noqa: BLE001
            new_ledger_payload = ledger_payload

    # evidence 新字段（与 worker 同源）
    evidence = content.get("evidence") or {}
    evidence["market_state"] = state
    evidence["market_state_evidence"] = ev.model_dump(mode="json")
    evidence["break_signals"] = signals
    evidence["break_signals_gap"] = gap
    evidence["raw_position_index"] = raw_idx
    evidence["final_position_index"] = final_idx
    evidence["state_cap_index"] = cap_index
    evidence["capped_by_state"] = capped
    evidence["cap_note"] = cap_note
    pos = evidence.get("position")
    if isinstance(pos, dict):
        pos["index"] = final_idx
        pos["text"] = POSITION_LADDER[final_idx]
    content["evidence"] = evidence

    # rhythm_card 新字段（与 _build_rhythm_card 输出一致）
    rc["position_index"] = final_idx
    band = rc.get("position_band")
    if not isinstance(band, dict):
        band = {}
        rc["position_band"] = band
    band["text"] = "建议仓位：" + POSITION_LADDER[final_idx]
    rc["position_ledger"] = new_ledger_payload
    rc["market_state"] = state
    rc["market_state_evidence"] = ev.model_dump(mode="json")
    rc["raw_position_index"] = raw_idx
    rc["raw_position_text"] = POSITION_LADDER[raw_idx]
    rc["final_position_index"] = final_idx
    rc["final_position_text"] = POSITION_LADDER[final_idx]
    rc["state_cap_index"] = cap_index
    rc["capped_by_state"] = capped
    rc["cap_note"] = cap_note
    rc["break_signals"] = signals
    rc["break_signals_gap"] = gap
    # 线上事件分支也使用 final：重建 branches 的 from_index/to_index（若存在）
    branches = rc.get("branches") or []
    for br in branches:
        act = br.get("position_action") if isinstance(br, dict) else None
        if isinstance(act, dict) and act.get("from_index") is not None:
            direction = str(act.get("direction") or "hold")
            delta = 2 if direction == "add" else (-1 if direction == "reduce" else 0)
            upper = cap_index if cap_index is not None else 4
            to_idx = max(0, min(upper, final_idx + delta))
            act["from_index"] = final_idx
            act["to_index"] = to_idx
            step = to_idx - final_idx
            if step == 0:
                act["direction"] = "hold"
                act["change"] = "维持"
            else:
                act["change"] = f"+{step} 档" if step > 0 else f"{step} 档"
            act["band"] = {"text": POSITION_LADDER[to_idx]}
    content["rhythm_card"] = rc
    new_version = copy.deepcopy(version)
    new_version["content"] = content
    return new_version


def build_production_fixture(
    history_dir: Path, date_str: str, out_name: str, *, slot: str = "after_close"
) -> dict[str, Any]:
    rows = _load_rows(history_dir)
    src: dict[str, Any] = json.loads(
        (history_dir / "cards" / f"{date_str}.json").read_text(encoding="utf-8")
    )
    out: dict[str, Any] = copy.deepcopy(src)
    for version in out["data"]["versions"]:
        if version.get("refresh_slot") == slot or slot == "*":
            updated = _apply_new_fields_to_version(version, rows)
            version.clear()
            version.update(updated)
    out["_fixture"] = {
        "source": f"production detail JSON {date_str} + frozen Tushare index_daily",
        "mode": "historical_reconstruction",
    }
    return out


def _row_shape(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "trade_date": str(r["trade_date"]),
        "open": r.get("open"),
        "high": r.get("high"),
        "low": r.get("low"),
        "close": r.get("close"),
        "pct_chg": r.get("pct_chg"),
        "vol": r.get("vol"),
        "amount": r.get("amount"),
    }


async def build_transition_fixture(history_dir: Path) -> dict[str, Any]:
    """真实 2026-02-24 冻结行情日（原文阈值 transition）→ ReplayRhythmSource 离线回放。"""
    rows = _load_rows(history_dir)
    run_date = "2026-02-24"
    run_dt = date.fromisoformat(run_date)
    sub = _truncate(rows, run_date)[-200:]
    worker_rows = [_row_shape(r) for r in sub]
    last_ymd = str(sub[-1]["trade_date"])
    target_date = add_trading_days(run_dt, 1).isoformat()
    prev_date = prev_trading_day(run_dt).isoformat()
    year_end = f"{target_date[:4]}-12-31"
    responses: dict[str, Any] = {
        response_key("get_index_kline", ("000001",), {"days": 200, "end_date": run_date.replace("-", "")}): worker_rows,
        response_key("get_fear_greed", (), {}): {"index": 40},
        response_key("get_close_snapshot", (last_ymd,), {}): {
            "breadth": {"total_count": 100, "advance_count": 50}
        },
        response_key("get_event_entities", ({"dateFrom": target_date, "dateTo": year_end},), {}): [],
        response_key("get_calendar_events", (target_date, year_end), {}): [],
        response_key("get_rhythm_report", (prev_date, "after_close"), {}): None,
    }
    # 政策催化可能读 analysis_reports?event_scrape/日期；按需补空响应避免 miss 干扰
    for d in (target_date, prev_date):
        responses[response_key(
            "get_analysis_report_quiet", ("event_scrape", d), {}
        )] = None
    src = ReplayRhythmSource(responses)
    old_flag = settings.rhythm_market_state_enabled
    settings.rhythm_market_state_enabled = True
    try:
        with (
            patch.object(wm, "load_mainline_candidates", return_value=(False, [])),
            patch.object(wm, "run_synthesis", AsyncMock(return_value=None)),
            patch.object(wm, "validate_synthesis", return_value=False),
            patch.object(wm, "sentiment_archive_dir", Path("__no_sentiment_archive__")),
            patch.object(thermal_archive, "persist_thermal", lambda *a, **k: None),
            patch.object(thermal_archive, "load_previous_score", return_value=None),
        ):
            card, comp_rows, win, source, factors, extra = await wm._compose_card(
                run_date, "after_close", None, src=src
            )
            payload = wm._build_rhythm_card(
                card, win, comp_rows, card.mainline_facts,
                position_source_hint=source, intraday_factors=factors,
                position_kind=cast("str | None", extra.get("position_kind")),
                reversal_facts=cast("Any", extra.get("reversal")),
                policy_catalyst=cast("Any", extra.get("policy_catalyst")),
                intraday_signal=cast("dict[str, Any] | None", extra.get("intraday_signal")),
                thermal_facts=cast("Any", extra.get("thermal_facts")),
                force_facts=cast("Any", extra.get("force_facts")),
                thermal_limit_down=cast("int | None", extra.get("thermal_limit_down")),
            )
    finally:
        settings.rhythm_market_state_enabled = old_flag
    content = {
        "schema_version": "1.0",
        "target_date": card.target_date,
        "basis_date": card.basis_date,
        "refresh_slot": card.refresh_slot,
        "evidence": card.evidence.model_dump(mode="json"),
        "synthesis": None,
        "synthesis_available": False,
        "rhythm_card": payload,
    }
    return {
        "code": 0,
        "data": {
            "date": card.target_date,
            "versions": [{
                "refresh_slot": "after_close",
                "created_at": f"{run_date}T09:30:00.000Z",
                "content": content,
            }],
        },
        "_fixture": {
            "source": "ReplayRhythmSource strict offline replay on real frozen rows (2026-02-24 transition)",
            "mode": "strict_point_in_time_replay_fixture",
            "replay_misses": len(src.misses),
            "replay_writes": src.writes,
            "replay_calls": src.calls,
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-dir", required=True, type=Path)
    parser.add_argument("--out-dir", required=True, type=Path)
    args = parser.parse_args()
    out = args.out_dir
    out.mkdir(parents=True, exist_ok=True)

    fixtures = {
        "range_capped.json": build_production_fixture(args.history_dir, "2026-11-30", "range_capped.json"),
        "range_uncapped.json": build_production_fixture(args.history_dir, "2026-11-27", "range_uncapped.json"),
        "trend_up.json": build_production_fixture(args.history_dir, "2026-12-11", "trend_up.json"),
        "trend_down.json": build_production_fixture(args.history_dir, "2026-11-25", "trend_down.json"),
        "transition_replay.json": asyncio.run(build_transition_fixture(args.history_dir)),
    }
    # 旧报告：原样生产 JSON（无新字段）
    old_path = args.history_dir / "cards" / "2026-09-17.json"
    old_payload: dict[str, Any] = json.loads(old_path.read_text(encoding="utf-8"))
    fixtures["old_report.json"] = old_payload

    # FA-6 已知日期：模拟任务 2 日历字段（首版 indicator 均为空日期）
    calendar_fixture = copy.deepcopy(fixtures["range_capped.json"])
    v = next(v for v in calendar_fixture["data"]["versions"] if v["refresh_slot"] == "after_close")
    rc = v["content"]["rhythm_card"]
    if rc.get("break_signals"):
        rc["break_signals"][0] = {
            "direction": "down",
            "watch": "美联储议息",
            "threshold": "降息 25bp",
            "source": "calendar",
            "expected_at": "2026-12-18",
            "evidence_date": rc["break_signals"][0].get("evidence_date", "2026-11-30"),
        }
    calendar_fixture["_fixture"] = {
        "source": "range_capped + simulated task2 calendar expected_at for FA-6 date display",
        "mode": "ui_compat_fixture",
    }
    fixtures["calendar_date_fixture.json"] = calendar_fixture

    for name, payload in fixtures.items():
        (out / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "out_dir": str(out),
        "files": {name: len(json.dumps(payload, ensure_ascii=False)) for name, payload in fixtures.items()},
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
