"""任务 5 · 节奏大师四态 / 状态上限 / 破局条件 单测（TA-1～TA-4 + 接线）。

覆盖：
- 四态判定四态稳定输出、边界与证据不足待判（TA-1）；
- final = min(raw, STATE_CAP_INDEX[state]) 属性测试（TA-2）；
- raw/final 双输出契约与终态≤状态上限（TA-3）；
- range/transition 破局条件 1–3 条 / 缺口 / 文案校验（TA-4）；
- 统一出口接线：收盘压档后午间再降、盘前事件修正、四时槽串联、旧报告兼容、
  线上事件分支被状态上限压制时显示「维持」。
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import date as date_cls
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from aistock_agent.agents.workers import rhythm_master as wm
from aistock_agent.domain.rhythm import market_state as ms
from aistock_agent.domain.rhythm import rhythm_engine as engine
from aistock_agent.schemas.rhythm_master import (
    BreakSignal,
    LedgerItem,
    MarketStateEvidence,
    PositionLedger,
    RhythmEvidence,
)

TARGET = "2026-12-15"
BASIS_DATE = "2026-12-14"

# 合成完成行情序列（覆盖四态）
UP = [3000.0 + 5 * i for i in range(200)]
DOWN = [4000.0 - 5 * i for i in range(200)]
RANGE = [float(3000 + (i % 7)) for i in range(200)]
# 均线粘合 + 末端高波动 → transition（原文阈值）
TRANSITION = [3000 + (i % 20) * 0.2 for i in range(180)] + [
    3000 + (i % 2) * 30 for i in range(20)
]


# ============ TA-1 四态判定 ============


@pytest.mark.parametrize(
    ("trend_anchor", "vp", "ma", "expected"),
    [
        (1.0, 0.9, 0.1, "transition"),
        (1.5, 0.5, 0.8, "trend_up"),
        (-1.5, 0.5, -0.8, "trend_down"),
        (0.0, 0.5, 0.2, "range"),
        # 边界：严格不等号
        (1.5, 0.8, 0.8, "trend_up"),       # vp 不大于 0.8 → 不进 transition
        (1.5, 0.9, 0.3, "range"),          # |ma| 不小于 0.3；且未过 trend_up(>0.5)
        (0.5, 0.5, 0.6, "range"),          # trend_anchor 不大于 0.5
        (-0.5, 0.5, -0.6, "range"),
    ],
)
def test_classify_market_state_stable(
    trend_anchor: float,
    vp: float,
    ma: float,
    expected: str,
) -> None:
    got = ms.classify_market_state(
        trend_anchor=trend_anchor,
        volatility_percentile=vp,
        ma_alignment=ma,
    )
    assert got == expected


@pytest.mark.parametrize("missing", ["trend_anchor", "volatility_percentile", "ma_alignment"])
def test_classify_missing_feature_is_pending(missing: str) -> None:
    kwargs: dict[str, float | None] = {
        "trend_anchor": 1.0,
        "volatility_percentile": 0.5,
        "ma_alignment": 0.8,
    }
    kwargs[missing] = None
    assert ms.classify_market_state(**kwargs) is None  # type: ignore[arg-type]


def test_assess_four_states_and_threshold_version() -> None:
    up = ms.assess_market_state(UP, [100.0] * len(UP), evidence_date=BASIS_DATE)
    down = ms.assess_market_state(DOWN, [100.0] * len(DOWN), evidence_date=BASIS_DATE)
    rng = ms.assess_market_state(RANGE, [100.0] * len(RANGE), evidence_date=BASIS_DATE)
    trans = ms.assess_market_state(
        TRANSITION, [100.0] * len(TRANSITION), evidence_date=BASIS_DATE
    )
    assert up.state == "trend_up" and up.status == "ok"
    assert down.state == "trend_down" and down.status == "ok"
    assert rng.state == "range" and rng.status == "ok"
    assert trans.state == "transition" and trans.status == "ok"
    for ev in (up, down, rng, trans):
        assert ev.threshold_version == "ms-v1-20261215"
        assert ev.evidence_date == BASIS_DATE
        assert ev.missing == []


def test_assess_insufficient_window_is_pending_not_range() -> None:
    """完整波动分位窗口不足（<140 根）→ 待判，绝不把 range 当兜底。"""
    ev = ms.assess_market_state(UP[:100], [100.0] * 100, evidence_date=BASIS_DATE)
    assert ev.status == "pending"
    assert ev.state is None
    assert ev.volatility_percentile is None
    assert any("140" in m for m in ev.missing)


def test_volatility_percentile_uses_full_window() -> None:
    assert ms.volatility_percentile(RANGE[:139]) is None
    p = ms.volatility_percentile(RANGE[:140])
    assert p is not None and 0.0 <= p <= 1.0


def test_relaxed_thresholds_are_comparison_only() -> None:
    kwargs = {"trend_anchor": 1.0, "volatility_percentile": 0.783, "ma_alignment": -0.35}
    assert ms.classify_market_state(**kwargs) == "range"
    assert (
        ms.classify_market_state(**kwargs, thresholds=ms.RELAXED_CALIBRATION_THRESHOLDS)
        == "transition"
    )
    assert ms.DEFAULT_THRESHOLDS.version == "ms-v1-20261215"


# ============ TA-2 / TA-3 属性测试与契约 ============


@pytest.mark.parametrize("state", list(ms.STATE_CAP_INDEX.keys()))
@pytest.mark.parametrize("raw", list(range(engine.LADDER_MIN, engine.LADDER_MAX + 1)))
def test_final_never_exceeds_state_cap(state: str, raw: int) -> None:
    final, cap_index, capped = ms.apply_state_cap(raw, state)  # type: ignore[arg-type]
    assert 0 <= final <= 4
    assert final <= ms.STATE_CAP_INDEX[state]  # type: ignore[index]
    assert final <= raw
    assert cap_index == ms.STATE_CAP_INDEX[state]  # type: ignore[index]
    assert capped == (final < raw)


@pytest.mark.parametrize(
    ("closes", "state", "expected_cap"),
    [
        (UP, "trend_up", 4),
        (UP, "range", 2),
        (UP, "trend_down", 1),
        (UP, "transition", 1),
    ],
)
def test_derive_position_index_with_state_cap_nests(
    closes: list[float], state: str, expected_cap: int
) -> None:
    raw_idx, raw_ledger = engine.derive_position_index(
        index_closes=closes,
        mainline={"state": "established", "name": "主线", "strength": "strong"},
        event_d=None,
        event_result=None,
    )
    final_idx, ledger = engine.derive_position_index(
        index_closes=closes,
        mainline={"state": "established", "name": "主线", "strength": "strong"},
        event_d=None,
        event_result=None,
        market_state=state,  # type: ignore[arg-type]
    )
    assert final_idx == min(raw_idx, expected_cap)
    assert ledger.raw_index == raw_idx
    assert ledger.final_index == final_idx
    assert ledger.state_cap_index == expected_cap
    assert ledger.capped_by_state == (final_idx < raw_idx)
    assert final_idx <= expected_cap
    # 默认 None 时与旧行为逐字段一致
    assert raw_ledger.raw_index is None
    assert raw_ledger.final_index == raw_idx


def test_evidence_contract_rejects_final_above_cap() -> None:
    with pytest.raises(ValidationError):
        RhythmEvidence(
            market_state="range",
            raw_position_index=3,
            final_position_index=3,
            state_cap_index=2,
            break_signals=[
                BreakSignal(
                    direction="up", watch="站上压力位", threshold="收盘 ≥ 3100 点",
                    source="indicator", evidence_date=BASIS_DATE,
                )
            ],
        )


# ============ TA-4 破局条件 ============


def _rows_from(closes: list[float]) -> tuple[list[float], list[float | None], list[float | None], list[float]]:
    highs = [c + 5 for c in closes]
    lows = [c - 5 for c in closes]
    amounts = [100.0] * len(closes)
    return closes, highs, lows, amounts


@pytest.mark.parametrize("state", ["range", "transition"])
def test_break_signals_indicator_1_to_3(state: str) -> None:
    closes, highs, lows, amounts = _rows_from(RANGE)
    signals, gap = ms.build_indicator_break_signals(
        state=state,  # type: ignore[arg-type]
        closes=closes, highs=highs, lows=lows, amounts_yi=amounts,
        evidence_date=BASIS_DATE,
    )
    assert gap is None
    assert 1 <= len(signals) <= 3
    assert {s.direction for s in signals} == {"up", "down"}
    for s in signals:
        assert s.source == "indicator"
        assert s.expected_at is None  # 日期为空 → 前端显示「待定」
        assert s.evidence_date == BASIS_DATE
        assert any(ch.isdigit() for ch in s.threshold)


def test_break_signals_missing_high_low_records_gap() -> None:
    closes, _, _, amounts = _rows_from(RANGE)
    signals, gap = ms.build_indicator_break_signals(
        state="range",
        closes=closes, highs=[None] * len(closes), lows=[None] * len(closes),
        amounts_yi=amounts, evidence_date=BASIS_DATE,
    )
    assert signals == []
    assert gap and "缺口" in gap


def test_break_signal_copy_validation_rejects_empty_phrases() -> None:
    with pytest.raises(ValidationError):
        BreakSignal(
            direction="up", watch="关注政策变化", threshold="降息 25bp",
            source="calendar", evidence_date=BASIS_DATE,
        )
    with pytest.raises(ValidationError):
        BreakSignal(
            direction="up", watch="美联储议息", threshold="明显宽松",
            source="calendar", evidence_date=BASIS_DATE,
        )
    with pytest.raises(ValidationError):
        BreakSignal(
            direction="up", watch="美联储议息", threshold="降息 25bp",
            source="calendar", evidence_date="",
        )


def test_evidence_contract_range_requires_signals_or_gap() -> None:
    with pytest.raises(ValidationError):
        RhythmEvidence(market_state="range")
    ok = RhythmEvidence(
        market_state="range",
        break_signals_gap="行情数据不足，暂时生成不了破局条件（缺口）",
    )
    assert ok.break_signals == []
    with pytest.raises(ValidationError):
        RhythmEvidence(
            market_state="range",
            break_signals=[
                BreakSignal(
                    direction="up", watch=f"条件 {i} 站上压力位",
                    threshold=f"收盘 ≥ {3000 + i} 点", source="indicator",
                    evidence_date=BASIS_DATE,
                )
                for i in range(4)
            ],
        )


# ============ 统一出口接线测试 ============

def _kline_rows(n: int = 160, last: str = "20261214") -> list[dict[str, object]]:
    """温和上行 K 线（足以满足 140 根状态窗口；多头排列但可由状态上限压档）。"""
    end = date_cls.fromisoformat(f"{last[:4]}-{last[4:6]}-{last[6:]}")
    rows: list[dict[str, object]] = []
    for i in range(n):
        day = end - timedelta(days=n - 1 - i)
        close = 3000.0 + i * 2.0
        rows.append({
            "trade_date": day.strftime("%Y%m%d"),
            "open": close - 1.0,
            "high": close + 5.0,
            "low": close - 5.0,
            "close": close,
            "pct_chg": 0.06,
            "amount": 120_000.0,  # 千元 → 12 亿
        })
    return rows


def _items() -> list[LedgerItem]:
    return [
        LedgerItem(key="trend", value_text="收盘 3000.00 点，20 日均线 2990.00 点",
                   judgement="震荡", effect="按两成打底", status="neutral"),
        LedgerItem(key="mainline", value_text="无主线数据", judgement="数据不可用",
                   effect="不影响仓位", status="missing"),
        LedgerItem(key="event", value_text="无事件", judgement="数据缺失",
                   effect="不影响仓位", status="missing"),
        LedgerItem(key="breadth", value_text="上涨占比 50%", judgement="中性",
                   effect="只影响把握程度，不改仓位", status="neutral"),
    ]


def _ledger(index: int, **updates: Any) -> PositionLedger:
    return PositionLedger(
        items=_items(),
        base_index=min(index, 2),
        adjust=max(0, index - 2),
        final_index=index,
        gate_hit=False,
        mainline_breakdown=False,
        insufficient=False,
        gate_blocked=False,
        mainline_state="unavailable",
        watch_points=[],
        ledger_version="1.0",
        **updates,
    )


def _report(
    index: int | None,
    ledger: PositionLedger | None = None,
    *,
    slot: str = "after_close",
    stage: str = "ebb",
    stage_reason: str = "收盘基准：退潮",
) -> dict[str, object]:
    rhythm_card: dict[str, object] = {
        "position_band": {
            "text": (
                "建议仓位：" + engine.POSITION_LADDER[index]
                if index is not None and engine.LADDER_MIN <= index <= engine.LADDER_MAX
                else ""
            ),
        },
        "position_index": index,
    }
    if ledger is not None:
        rhythm_card["position_ledger"] = ledger.model_dump()
    return {"content": {
        "target_date": TARGET,
        "basis_date": BASIS_DATE,
        "refresh_slot": slot,
        "evidence": {"stage": stage, "stage_reason": stage_reason},
        "rhythm_card": rhythm_card,
    }}


def _as_report(rhythm_card: dict[str, object], card: Any, *, slot: str) -> dict[str, object]:
    return {"content": {
        "target_date": card.target_date,
        "basis_date": card.basis_date,
        "refresh_slot": slot,
        "evidence": card.evidence.model_dump(),
        "rhythm_card": rhythm_card,
    }}


def _win(events: list[dict[str, object]] | None = None) -> Any:
    events = events or []
    return type("W", (), {
        "events": events,
        "display_events": events,
        "high_events": [e for e in events if e.get("importance") == "high"],
        "source_missing": False,
        "calendar_uncovered": False,
    })()


async def _compose(
    slot: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    reports: dict[str, object | None] | None = None,
    events: list[dict[str, object]] | None = None,
    run_date: str = TARGET,
    strong_mainline: bool = False,
    snapshot: dict[str, object] | None = None,
    rows: list[dict[str, object]] | None = None,
):
    monkeypatch.setattr(wm.settings, "rhythm_market_state_enabled", True)
    rows = rows or _kline_rows()
    win_stub = _win(events)
    patches = [
        patch.object(wm.node_api, "get_index_kline", AsyncMock(return_value=rows)),
        patch.object(wm.node_api, "get_fear_greed", AsyncMock(return_value={"index": 40})),
        patch.object(
            wm.node_api, "get_close_snapshot",
            AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 50}}),
        ),
        patch.object(wm.node_api, "get_rhythm_report",
                     AsyncMock(side_effect=lambda d, s: (reports or {}).get(s))),
        patch.object(wm, "load_event_timeline", AsyncMock(return_value=win_stub)),
        patch.object(wm, "_load_intraday_snapshot", AsyncMock(return_value=snapshot)),
        patch.object(wm, "run_synthesis", AsyncMock(return_value=None)),
        patch.object(wm, "validate_synthesis", return_value=False),
        patch.object(wm.thermal_archive, "persist_thermal", lambda *a, **k: None),
        patch.object(wm.thermal_archive, "load_previous_score", return_value=None),
    ]
    if strong_mainline:
        candidates = [
            {"name": "AI 算力", "tag_code": "886050.TI", "aliases": []},
            {"name": "AI 应用", "tag_code": "886108.TI", "aliases": []},
            {"name": "半导体", "tag_code": "881121.TI", "aliases": []},
        ]
        patches += [
            patch.object(wm, "load_mainline_candidates", return_value=(True, candidates)),
            patch.object(wm.node_api, "get_ths_index_map", AsyncMock(return_value=[
                {"ts_code": c["tag_code"], "name": c["name"]} for c in candidates
            ])),
            patch.object(wm.node_api, "get_ths_daily_range", AsyncMock(return_value=[
                {"trade_date": "20261214", "pct_chg": 1.0} for _ in range(30)
            ])),
            patch.object(wm, "judge_mainline", return_value={
                "state": "established", "name": "AI 算力", "strength": "strong",
                "excess": 2.0, "data_date": BASIS_DATE, "attention": "",
                "breakdown": False, "nav": None,
            }),
        ]
    else:
        patches.append(patch.object(wm, "load_mainline_candidates", return_value=(False, [])))
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        card, composed_rows, composed_win, source, factors, _extra = await wm._compose_card(
            run_date, slot
        )
    rhythm_card = wm._build_rhythm_card(
        card, composed_win, composed_rows, card.mainline_facts,
        position_source_hint=source, intraday_factors=factors,
    )
    return card, rhythm_card


def _force_state(
    monkeypatch: pytest.MonkeyPatch,
    state: str,
    *,
    signals: list[BreakSignal] | None = None,
    gap: str | None = None,
) -> None:
    """把四态固定为指定状态（隔离判定函数，专测统一出口/串联逻辑）。"""
    ev = MarketStateEvidence(
        status="ok", state=state,  # type: ignore[arg-type]
        threshold_version="ms-v1-20261215", evidence_date=BASIS_DATE,
    )
    monkeypatch.setattr(wm.ms, "assess_market_state", lambda *a, **k: ev)
    if state in ("range", "transition") and signals is None and gap is None:
        closes, highs, lows, amounts = _rows_from(RANGE)
        signals, gap = ms.build_indicator_break_signals(
            state=state,  # type: ignore[arg-type]
            closes=closes, highs=highs, lows=lows, amounts_yi=amounts,
            evidence_date=BASIS_DATE,
        )
    monkeypatch.setattr(
        wm.ms, "build_indicator_break_signals", lambda *a, **k: (signals or [], gap)
    )


def _snapshot(close: float = 3250.0, pct: float = -1.2, ratio: float = 0.30) -> dict[str, object]:
    return {
        "captured_at": "2026-12-15T04:25:00.000Z",
        "indexes": [
            {"code": "000300", "name": "沪深300", "pct_chg": 0.1, "close": 4000.0},
            {"code": "000001", "name": "上证指数", "close": close, "pct_chg": pct},
        ],
        "breadth": {"advance_ratio": ratio, "avg_change_pct": 0.0},
        "gainers": [],
        "losers": [],
        "availability": {"state": "available"},
    }


@pytest.mark.asyncio
async def test_after_close_cap_then_midday_lower(monkeypatch: pytest.MonkeyPatch) -> None:
    """收盘压档（raw 4 → final 2）后午间再降（2 → 1），账本/文案/日历字段都用 final。"""
    _force_state(monkeypatch, "range")
    ac_card, ac_payload = await _compose(
        "after_close", monkeypatch, run_date=BASIS_DATE, strong_mainline=True,
    )
    assert ac_payload["position_index"] == 2
    assert ac_payload["position_band"]["text"] == "建议仓位：" + engine.POSITION_LADDER[2]
    assert ac_payload["raw_position_index"] == 4
    assert ac_payload["final_position_index"] == 2
    assert ac_payload["state_cap_index"] == 2
    assert ac_payload["capped_by_state"] is True
    assert ac_payload["cap_note"] and "横盘整理" in ac_payload["cap_note"]
    assert ac_payload["position_ledger"]["raw_index"] == 4
    assert ac_payload["position_ledger"]["final_index"] == 2
    assert any(i["key"] == "market_state" for i in ac_payload["position_ledger"]["items"])
    assert len(ac_payload["break_signals"]) in (1, 2, 3)
    assert ac_payload["market_state"] == "range"

    reports = {"after_close": _as_report(ac_payload, ac_card, slot="after_close")}
    snap = _snapshot()
    midday_card, midday_payload = await _compose(
        "midday", monkeypatch, reports=reports, snapshot=snap,
    )
    assert midday_payload["position_index"] == 1
    assert midday_payload["raw_position_index"] == 1
    assert midday_payload["final_position_index"] == 1
    assert midday_payload["capped_by_state"] is False
    assert midday_payload["position_source"] == "intraday_adjusted"
    assert midday_payload["position_band"]["text"] == "建议仓位：" + engine.POSITION_LADDER[1]
    assert midday_payload["position_ledger"]["final_index"] == 1


@pytest.mark.asyncio
async def test_morning_event_plus_one_is_recapped_by_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """盘前事件修正 +1 只能在状态上限内生效：被上限截住时 final 不破上限并留痕。"""
    _force_state(monkeypatch, "range")
    basis = _report(2, _ledger(2))
    event = {"date": TARGET, "title": "隔夜利好", "importance": "high", "result": "超预期"}
    card, payload = await _compose(
        "morning", monkeypatch, reports={"after_close": basis}, events=[event],
    )
    # 现行规则 raw=3（事件 +1），统一出口按横盘上限 2 截回
    assert payload["raw_position_index"] == 3
    assert payload["final_position_index"] == 2
    assert payload["position_index"] == 2
    assert payload["capped_by_state"] is True
    assert payload["position_ledger"]["final_index"] == 2
    assert payload["position_ledger"]["raw_index"] == 3
    # 事件幂等/账本事件行仍保留（不是把事件吞掉）
    assert payload["position_ledger"]["items"][2]["judgement"] == "事件支持加仓"


@pytest.mark.asyncio
async def test_morning_event_revocation_preserved_under_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    """事件撤销逻辑不被四态改写：approaching → 盘前撤销临近 +1 再按结果记账。"""
    _force_state(monkeypatch, "trend_down")
    # 基准卡：event_off_index=2（step2 档位）、final=2、临近 +1 已计入
    basis_ledger = _ledger(2, event_applied_kind="approaching", event_off_index=2)
    basis = _report(2, basis_ledger)
    event = {"date": TARGET, "title": "议息", "importance": "high", "result": "不及预期"}
    card, payload = await _compose(
        "morning", monkeypatch, reports={"after_close": basis}, events=[event],
    )
    # 撤销临近 +1 后按结果 -1：2 -1 = 1 raw；下降态上限 1 不额外压 → final 1
    assert payload["raw_position_index"] == 1
    assert payload["final_position_index"] == 1
    assert payload["position_ledger"]["event_applied_kind"] == "result"
    assert any("撤销" in i["effect"] or "净" in i["effect"] for i in payload["position_ledger"]["items"] if i["key"] == "event")


@pytest.mark.asyncio
async def test_four_slot_chain_cap_invariant(monkeypatch: pytest.MonkeyPatch) -> None:
    """四时槽串联：after_close→morning→midday→tail，各槽 final≤上限、午间/尾盘只降不升。"""
    _force_state(monkeypatch, "range")
    ac_card, ac = await _compose(
        "after_close", monkeypatch, run_date=BASIS_DATE, strong_mainline=True,
    )
    assert (ac["raw_position_index"], ac["final_position_index"]) == (4, 2)

    reports: dict[str, object | None] = {"after_close": _as_report(ac, ac_card, slot="after_close")}
    m_card, m = await _compose("morning", monkeypatch, reports=reports)
    reports["morning"] = _as_report(m, m_card, slot="morning")
    assert m["final_position_index"] <= 2
    assert m["position_index"] == m["final_position_index"]

    snap = _snapshot()
    mid_card, mid = await _compose("midday", monkeypatch, reports=reports, snapshot=snap)
    reports["midday"] = _as_report(mid, mid_card, slot="midday")
    assert mid["position_index"] <= m["position_index"]
    assert mid["final_position_index"] <= 2

    tail_card, tail = await _compose("tail", monkeypatch, reports=reports, snapshot=snap)
    assert tail["position_index"] <= mid["position_index"]
    assert tail["final_position_index"] <= 2
    assert tail["position_index"] == tail["final_position_index"]


@pytest.mark.asyncio
async def test_old_report_without_new_fields_is_compatible(monkeypatch: pytest.MonkeyPatch) -> None:
    """旧上游卡（无 raw/state/新账本字段）继承不报错，统一出口补 raw/final。"""
    _force_state(monkeypatch, "range")
    old_basis = _report(3, _ledger(3))
    assert "market_state" not in old_basis["content"]["rhythm_card"]  # type: ignore[index]
    card, payload = await _compose(
        "morning", monkeypatch, reports={"after_close": old_basis},
    )
    assert payload["raw_position_index"] == 3
    assert payload["final_position_index"] == 2
    assert payload["position_index"] == 2
    assert payload["capped_by_state"] is True
    assert payload["position_ledger"]["raw_index"] == 3
    assert payload["position_ledger"]["final_index"] == 2


@pytest.mark.asyncio
async def test_event_branch_uses_final_and_shows_hold_when_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """线上事件分支用最终档位；上限压住实际升档时 change 显示「维持」。"""
    _force_state(monkeypatch, "range")
    # after_close raw 3 → final 2，带一个临近 high 事件生成事件分支
    event = {"date": "2026-12-16", "title": "议息", "importance": "high"}
    rows = _kline_rows(last="20261214")
    card, payload = await _compose(
        "after_close", monkeypatch, run_date=BASIS_DATE,
        strong_mainline=True, events=[event], rows=rows,
    )
    # run_date=BASIS_DATE 时 rows 末日=run_date，event 距 target_date? target=run_date+1
    assert payload["final_position_index"] == 2
    branches = payload["branches"]
    assert branches
    bullish = next(b for b in branches if b["conclusion"]["direction"] == "bullish")
    act = bullish["position_action"]
    assert act["from_index"] == 2
    assert act["to_index"] <= 2
    # 横盘上限已是 2 档，超预期分支无法实际加档 → 维持（不得承诺 +2 档）
    assert act["change"] == "维持"
    assert act["band"]["text"] == engine.POSITION_LADDER[2]


@pytest.mark.asyncio
async def test_feature_flag_off_keeps_legacy_logic(monkeypatch: pytest.MonkeyPatch) -> None:
    """验收前生产默认：flag 关闭不判定四态、不压档、不改变旧输出。"""
    monkeypatch.setattr(wm.settings, "rhythm_market_state_enabled", False)
    rows = _kline_rows()
    win_stub = _win()
    with ExitStack() as stack:
        stack.enter_context(patch.object(wm.node_api, "get_index_kline",
                                         AsyncMock(return_value=rows)))
        stack.enter_context(patch.object(wm.node_api, "get_fear_greed",
                                         AsyncMock(return_value={"index": 40})))
        stack.enter_context(patch.object(
            wm.node_api, "get_close_snapshot",
            AsyncMock(return_value={"breadth": {"total_count": 100, "advance_count": 50}}),
        ))
        stack.enter_context(patch.object(wm.node_api, "get_rhythm_report",
                                         AsyncMock(return_value=None)))
        stack.enter_context(patch.object(wm, "load_mainline_candidates",
                                         return_value=(False, [])))
        stack.enter_context(patch.object(wm, "load_event_timeline",
                                         AsyncMock(return_value=win_stub)))
        stack.enter_context(patch.object(wm, "_load_intraday_snapshot",
                                         AsyncMock(return_value=None)))
        stack.enter_context(patch.object(wm, "run_synthesis", AsyncMock(return_value=None)))
        stack.enter_context(patch.object(wm, "validate_synthesis", return_value=False))
        card, composed_rows, composed_win, source, factors, _extra = await wm._compose_card(
            BASIS_DATE, "after_close"
        )
    payload = wm._build_rhythm_card(
        card, composed_win, composed_rows, card.mainline_facts,
        position_source_hint=source, intraday_factors=factors,
    )
    assert payload["market_state"] is None
    assert payload["raw_position_index"] is None
    assert payload["break_signals"] == []
    assert payload["capped_by_state"] is False
    ledger = payload["position_ledger"]
    assert ledger["raw_index"] is None
    assert ledger["final_index"] == payload["position_index"]


# ============ 状态继承修正：复用上游已发布状态/证据/上限 ============


def _published_report(
    index: int,
    *,
    state: str | None = "range",
    cap_index: int | None = 2,
    evidence_date: str = "2026-12-10",
    signals: list[BreakSignal] | None = None,
    gap: str | None = None,
    ledger: PositionLedger | None = None,
    slot: str = "after_close",
) -> dict[str, object]:
    """构造带任务5发布字段的上游卡（模拟真实落库 rhythm_card / evidence）。"""
    ev = MarketStateEvidence(
        status="ok" if state is not None else "pending",
        state=state,  # type: ignore[arg-type]
        threshold_version="ms-v1-20261215",
        evidence_date=evidence_date,
    )
    sig = signals or []
    if state in ("range", "transition") and signals is None and gap is None:
        sig = [BreakSignal(
            direction="down", watch="上证指数收盘跌破短期支撑位",
            threshold="收盘 ≤ 3500.00 点", source="indicator", evidence_date=evidence_date,
        )]
    payload_ledger = _ledger(index)
    if ledger is not None:
        payload_ledger = ledger
    rc: dict[str, object] = {
        "position_band": {"text": "建议仓位：" + engine.POSITION_LADDER[index]},
        "position_index": index,
        "position_ledger": payload_ledger.model_dump(),
        "market_state": state,
        "market_state_evidence": ev.model_dump(mode="json"),
        "raw_position_index": index,
        "final_position_index": index,
        "state_cap_index": cap_index,
        "capped_by_state": False,
        "break_signals": [s.model_dump(mode="json") for s in sig],
        "break_signals_gap": gap,
    }
    return {"content": {
        "target_date": TARGET,
        "basis_date": BASIS_DATE,
        "refresh_slot": slot,
        "evidence": {"stage": "ebb", "stage_reason": "收盘基准：退潮"},
        "rhythm_card": rc,
    }}


@pytest.mark.asyncio
async def test_normal_inheritance_reuses_published_state_evidence_and_signals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正常继承复用上游状态/证据/上限/信号；本槽本地行情即便变化也不重判。"""
    _force_state(monkeypatch, "range")
    # 上游发布：range / 证据日 2026-12-10 / 特定信号
    upstream_sig = [BreakSignal(
        direction="up", watch="上证指数收盘站上短期压力位",
        threshold="收盘 ≥ 3600.00 点", source="indicator", evidence_date="2026-12-10",
    )]
    basis = _published_report(
        2, state="range", cap_index=2, evidence_date="2026-12-10", signals=upstream_sig,
    )
    # 覆盖本地行情判定：本槽不得再调用本地 assess（否则属未复用）
    monkeypatch.setattr(
        wm.ms, "assess_market_state",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("inherited slot must not reassess")),
    )
    card, payload = await _compose(
        "morning", monkeypatch, reports={"after_close": basis},
    )
    assert payload["market_state"] == "range"
    assert payload["market_state_evidence"]["evidence_date"] == "2026-12-10"
    assert payload["state_cap_index"] == 2
    assert payload["break_signals"] == [s.model_dump(mode="json") for s in upstream_sig]
    assert payload["raw_position_index"] == 2
    assert payload["final_position_index"] == 2


@pytest.mark.asyncio
async def test_inherited_cap_index_is_reused_from_upstream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """继承上限取上游已发布 state_cap_index（而非本地映射重算）。"""
    _force_state(monkeypatch, "range")
    sig = [BreakSignal(
        direction="down", watch="上证指数收盘跌破短期支撑位",
        threshold="收盘 ≤ 3500.00 点", source="indicator", evidence_date="2026-12-10",
    )]
    # state=range 常规上限 2，这里上游发布 cap=1，验证确实复用上游上限
    basis = _published_report(
        2, state="range", cap_index=1, signals=sig,
    )
    card, payload = await _compose("morning", monkeypatch, reports={"after_close": basis})
    assert payload["state_cap_index"] == 1
    assert payload["raw_position_index"] == 2
    assert payload["final_position_index"] == 1
    assert payload["capped_by_state"] is True


@pytest.mark.asyncio
async def test_basis_lagged_reuses_previous_published_market_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """滞后（当日 K 线未到位）沿用上一交易日已发布状态/证据/上限，不拿旧 K 线重判。"""
    _force_state(monkeypatch, "range")
    prev_ev_sig = [BreakSignal(
        direction="down", watch="上证指数收盘跌破短期支撑位",
        threshold="收盘 ≤ 3400.00 点", source="indicator", evidence_date="2026-12-10",
    )]
    prev = _published_report(
        1, state="trend_down", cap_index=1, evidence_date="2026-12-10", signals=[],
    )
    # 上一张可能是旧形态无信号（trend 态允许为空）；上游证据日保持
    rows = _kline_rows(last="20261211")  # run_date=2026-12-15 → basis_lagged
    card, payload = await _compose(
        "after_close", monkeypatch, run_date=TARGET, reports={"after_close": prev}, rows=rows,
    )
    assert card.basis_date == "2026-12-11"
    assert payload["market_state"] == "trend_down"
    assert payload["market_state_evidence"]["evidence_date"] == "2026-12-10"
    assert payload["raw_position_index"] == 1
    assert payload["final_position_index"] == 1
    assert payload["state_cap_index"] == 1
    assert payload["break_signals"] == []
    _ = prev_ev_sig


@pytest.mark.asyncio
async def test_old_upstream_card_falls_back_to_local_completed_market_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """旧上游卡无状态字段 → 回退用本槽完成行情判定；继承 final 作为 raw 再封顶。"""
    sig = [BreakSignal(
        direction="down", watch="上证指数收盘跌破短期支撑位",
        threshold="收盘 ≤ 3500.00 点", source="indicator", evidence_date=BASIS_DATE,
    )]
    _force_state(monkeypatch, "range", signals=sig)
    old_basis = _report(3, _ledger(3))  # 旧卡：无新字段
    card, payload = await _compose("morning", monkeypatch, reports={"after_close": old_basis})
    assert payload["market_state"] == "range"
    assert payload["raw_position_index"] == 3
    assert payload["final_position_index"] == 2
    assert payload["capped_by_state"] is True


@pytest.mark.asyncio
async def test_missing_basis_falls_back_to_local_market_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """缺基准卡 → 本地完成行情重算档位与四态，统一出口封顶。"""
    sig = [BreakSignal(
        direction="down", watch="上证指数收盘跌破短期支撑位",
        threshold="收盘 ≤ 3500.00 点", source="indicator", evidence_date=BASIS_DATE,
    )]
    _force_state(monkeypatch, "range", signals=sig)
    card, payload = await _compose(
        "morning", monkeypatch, reports={"after_close": None}, strong_mainline=True,
        rows=_kline_rows(),
    )
    # 本地重算 raw=4（多头+强主线），range 上限 2 → final 2
    assert payload["raw_position_index"] == 4
    assert payload["final_position_index"] == 2
    assert payload["market_state"] == "range"


@pytest.mark.asyncio
async def test_this_slot_market_change_does_not_override_inherited_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """本槽行情与上游不同（这里本地行是上行趋势）仍沿用上游发布状态。"""
    sig = [BreakSignal(
        direction="up", watch="上证指数收盘站上短期压力位",
        threshold="收盘 ≥ 3600.00 点", source="indicator", evidence_date="2026-12-10",
    )]
    basis = _published_report(2, state="range", cap_index=2, signals=sig)
    # 本地行情会判成 trend_up（若误重判将不封顶）；这里禁止本地判定被调用
    monkeypatch.setattr(
        wm.ms, "assess_market_state",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("must reuse upstream state")),
    )
    card, payload = await _compose(
        "morning", monkeypatch, reports={"after_close": basis}, rows=_kline_rows(),
    )
    assert payload["market_state"] == "range"
    assert payload["state_cap_index"] == 2
    assert payload["final_position_index"] <= 2


@pytest.mark.asyncio
async def test_range_without_qualified_signals_downgrades_to_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """横盘/转换无合格信号 → 按待判降级，保留正常报告、不套新上限且记缺口。"""
    _force_state(monkeypatch, "range", signals=[], gap="基准收盘已触及关键位，暂无可核验的待触发条件（缺口）")
    card, payload = await _compose(
        "after_close", monkeypatch, run_date=BASIS_DATE, strong_mainline=True,
    )
    assert payload["market_state"] is None
    assert payload["market_state_evidence"]["status"] == "pending"
    assert payload["break_signals"] == []
    assert payload["break_signals_gap"]
    assert payload["raw_position_index"] == 4
    assert payload["final_position_index"] == 4  # 不加新上限
    assert payload["capped_by_state"] is False
    assert any("缺口" in m for m in payload["data_missing"])
    assert payload["position_ledger"]["market_state"] is None
    assert payload["position_ledger"]["state_cap_index"] is None


@pytest.mark.asyncio
async def test_inherited_range_without_signals_downgrades_but_keeps_inherited_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """继承上游 range 但无合格信号 → 待判降级；上游已压好的 final 限制继续保留。"""
    _force_state(monkeypatch, "range")
    # 上游发布 range、cap=2、final=2，但信号异常为空、无 gap
    basis = _published_report(2, state="range", cap_index=2, signals=[], gap=None)
    card, payload = await _compose("morning", monkeypatch, reports={"after_close": basis})
    assert payload["market_state"] is None
    assert payload["market_state_evidence"]["status"] == "pending"
    assert payload["raw_position_index"] == 2
    assert payload["final_position_index"] == 2  # 继承限制保留，不因待判抬升
    assert payload["break_signals_gap"]
    # 待判但保留上游上限：state_cap_index=2，账本显示待判并注明沿用上游上限
    assert payload["state_cap_index"] == 2
    assert payload["capped_by_state"] is False
    ms_item = next(
        i for i in payload["position_ledger"]["items"] if i["key"] == "market_state"
    )
    assert "待判" in ms_item["value_text"]
    assert "沿用上游上限" in ms_item["value_text"]


# ============ 破局条件排除已命中 + 账本文案按 cap 档位 ============


def test_break_signals_exclude_up_already_hit_at_basis_close() -> None:
    # 前 19 日 3000，末日跳到 3300：收盘已站上压力位（ma20*1.03≈3105），向上条件已命中
    closes = [3000.0] * 19 + [3300.0]
    highs = [3005.0] * 19 + [3310.0]
    lows = [2995.0] * 19 + [3295.0]
    amounts = [100.0] * 20
    signals, gap = ms.build_indicator_break_signals(
        state="range", closes=closes, highs=highs, lows=lows,
        amounts_yi=amounts, evidence_date=BASIS_DATE,
    )
    assert gap is None
    assert [s.direction for s in signals] == ["down"]


def test_break_signals_exclude_down_already_hit_at_basis_close() -> None:
    # 前 19 日 3000，末日跌到 2700：收盘已跌破支撑位（ma20*0.97≈2895），向下条件已命中
    closes = [3000.0] * 19 + [2700.0]
    highs = [3005.0] * 19 + [2705.0]
    lows = [2995.0] * 19 + [2695.0]
    amounts = [100.0] * 20
    signals, gap = ms.build_indicator_break_signals(
        state="range", closes=closes, highs=highs, lows=lows,
        amounts_yi=amounts, evidence_date=BASIS_DATE,
    )
    assert gap is None
    assert [s.direction for s in signals] == ["up"]


def test_break_signals_none_left_returns_gap() -> None:
    # 构造压力位<=收盘<=支撑位（用不合理但可复现的数据触发）→ 两边都已命中 → 缺口
    closes = [3000.0] * 19 + [3000.0]
    # 全部 high=low=close：pressure=support=3000，close 既不 <pressure 也不 >support
    signals, gap = ms.build_indicator_break_signals(
        state="range", closes=closes, highs=[3000.0] * 20, lows=[3000.0] * 20,
        amounts_yi=[100.0] * 20, evidence_date=BASIS_DATE,
    )
    assert signals == []
    assert gap


def test_ledger_cap_text_uses_cap_band_not_final_band() -> None:
    """账本上限文案按 cap 档位生成（如 range cap=2 写五成~六成，即使 final=1 档）。"""
    ledger = _ledger(1)
    updated = engine.apply_state_cap_to_ledger(ledger, raw_index=1, state="range")
    item = next(i for i in updated.items if i.key == "market_state")
    assert engine.POSITION_LADDER[2] in item.value_text
    assert engine.POSITION_LADDER[1] not in item.value_text


def test_zero_upgrade_branch_action_is_hold_maintain() -> None:
    """实际升档为零（状态上限/闸门/边界）→ 结构化方向 hold + 文案「维持」。"""
    action = engine.position_band_to_action(
        {"text": "x"}, "bullish", from_index=2, cap_index=2,
    )
    assert action["to_index"] == 2
    assert action["direction"] == "hold"
    assert action["change"] == "维持"
    gate = engine.position_band_to_action(
        {"text": "x"}, "bullish", from_index=1, gate_blocked=True,
    )
    # 旧硬闸门（开关关闭/无四态上限）保持旧说明与原方向
    assert gate["direction"] == "add"
    assert gate["change"] == "闸门未解除，暂不加"
    assert gate["blocked_by_gate"] is True


@pytest.mark.asyncio
async def test_pending_downgrade_keeps_inherited_cap_for_event_and_next_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """上游 range/final=2/cap=2 + 信号缺失 + 盘前事件超预期：
    本槽待判记缺口、raw=3、final=2；事件分支与下一时槽仍受 2 档限制。
    """
    _force_state(monkeypatch, "range")
    basis = _published_report(2, state="range", cap_index=2, signals=[], gap=None)
    event = {
        "date": TARGET, "title": "隔夜利好", "importance": "high", "result": "超预期",
    }
    card, payload = await _compose(
        "morning", monkeypatch, reports={"after_close": basis}, events=[event],
    )
    assert payload["market_state"] is None
    assert payload["market_state_evidence"]["status"] == "pending"
    assert payload["break_signals"] == []
    assert payload["break_signals_gap"]
    assert any("缺口" in m for m in payload["data_missing"])
    assert payload["raw_position_index"] == 3
    assert payload["final_position_index"] == 2
    assert payload["position_index"] == 2
    assert payload["state_cap_index"] == 2
    assert payload["capped_by_state"] is True
    assert payload["cap_note"] and "沿用上游上限" in payload["cap_note"]
    assert payload["position_band"]["text"] == "建议仓位：" + engine.POSITION_LADDER[2]
    # 事件分支仍受 2 档上限：超预期（bullish）从 final 2 起算，实际升档 0 → hold/维持
    branches = payload["branches"]
    bullish = next(b for b in branches if b["conclusion"]["direction"] == "bullish")
    act = bullish["position_action"]
    assert act["from_index"] == 2
    assert act["to_index"] == 2
    assert act["direction"] == "hold"
    assert act["change"] == "维持"
    assert all(
        (b["position_action"]["to_index"] or 0) <= 2 for b in branches
    )
    # 下一时槽（midday）继承本槽已发布 pending+cap=2，仍受 2 档限制
    next_report = _as_report(payload, card, slot="morning")
    snap = _snapshot()
    midday_card, midday_payload = await _compose(
        "midday", monkeypatch, reports={"morning": next_report}, snapshot=snap,
    )
    assert midday_payload["market_state"] is None
    assert midday_payload["market_state_evidence"]["status"] == "pending"
    assert midday_payload["final_position_index"] <= 2
    assert midday_payload["position_index"] <= 2
    assert midday_payload["state_cap_index"] == 2
    assert midday_payload["raw_position_index"] <= 2
    assert midday_payload["position_band"]["text"] != "建议仓位：" + engine.POSITION_LADDER[3]


@pytest.mark.asyncio
async def test_flag_off_gate_branch_legacy_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """开关关闭：旧硬闸门命中分支保持旧说明「闸门未解除，暂不加」与原方向。"""
    from aistock_agent.schemas.rhythm_master import PositionBand

    monkeypatch.setattr(wm.settings, "rhythm_market_state_enabled", False)
    card = wm.MasterRhythmCard(
        basis_date="2026-09-16", target_date="2026-09-17", refresh_slot="after_close",
        evidence=RhythmEvidence(
            stage="ebb",
            position=PositionBand(
                text=engine.POSITION_LADDER[0], action="hold", direction="neutral", index=0,
            ),
            position_ledger=_ledger(0),
        ),
    )
    # 用 worker 的分支构造路径：旧硬闸门命中 + 开关关闭（cap_index=None）
    branches = engine.build_event_branch(
        {"date": "2026-09-18", "title": "议息", "importance": "high"},
        "2026-09-17",
        from_index=0,
        gate_blocked=True,
        cap_index=None,
    )
    assert branches
    bulls = [b for b in branches if b["conclusion"]["direction"] == "bullish"]
    assert bulls and bulls[0]["position_action"]["direction"] == "add"
    assert bulls[0]["position_action"]["change"] == "闸门未解除，暂不加"
    assert bulls[0]["position_action"]["blocked_by_gate"] is True
    assert card.evidence.position.index == 0
