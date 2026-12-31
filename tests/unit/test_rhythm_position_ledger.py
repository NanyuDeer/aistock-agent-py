"""T8 变奏观察点 + 溯源文案（因果输出 spec §5 / §6）。

守门要点：
- 阻塞项判定必须用 `gate_blocked`（≠ `gate_hit`）：主线破位 / K 线不足时
  `gate_hit=False`，但档位同样被压到 0，用错会出现「0 档却说没有阻塞项」。
- 账本为唯一真相源：本文件所有输入都经 `derive_position_index` 产出，
  不手搓 PositionLedger，保证与真实生产路径同源。
"""
from __future__ import annotations

import pytest

from aistock_agent.domain.market.mainline_engine import (
    EXCESS_WEAK,
    GAP_EXCESS,
    MIN_CANDIDATES,
    RET_WINDOW,
    rank_candidates,
)
from aistock_agent.domain.rhythm.rhythm_engine import (
    build_technical_branches,
    derive_position_index,
)
from aistock_agent.domain.rhythm.rhythm_position_ledger import (
    build_watch_points,
    render_causality,
)
from aistock_agent.schemas.rhythm_master import CandidateOutlook, PositionLedger

# 均线多头（base=3，无闸门）
BULL = [3000.0 + i * 5 for i in range(25)]
# 震荡（base=2，非多头且不满足闸门）
OSC = [float(3000 + (i % 7)) for i in range(30)]
# 均线空头（close<ma20 且 ma5<ma10<ma20 → 硬闸门）
BEAR = [3400.0 - i * 5 for i in range(25)]

STRONG = {"state": "established", "name": "AI 算力", "strength": "strong",
          "excess": 4.4, "breakdown": False}
WEAK = {"state": "established", "name": "AI 算力", "strength": "weak",
        "excess": 1.0, "breakdown": False}
NONE = {"state": "none", "name": None, "strength": None, "excess": 0.8}
UNAVAILABLE = {"state": "unavailable", "name": None, "strength": None}


def _ledger(closes, mainline=None, event_d=None, event_result=None) -> PositionLedger:
    _, ledger = derive_position_index(
        index_closes=closes, mainline=mainline,
        event_d=event_d, event_result=event_result,
    )
    return ledger


def _points(ledger, *, mainline_facts=None, event_d=None, closes=None, candidates=None):
    return build_watch_points(
        ledger,
        mainline_facts=mainline_facts,
        event_d=event_d,
        closes=closes or [],
        candidates=candidates,
    )


def _by_key(points) -> dict:
    return {p.key: p for p in points}


# ============ 1. 双闸门：两条观察点都不得声称「单独满足即可升档」 ============


def test_two_gates_make_all_watch_points_not_sufficient_alone() -> None:
    ledger = _ledger(BEAR, NONE)
    assert ledger.gate_hit is True
    assert ledger.mainline_state == "none"
    points = _points(ledger, mainline_facts=NONE, event_d=None, closes=BEAR)
    assert len(points) == 2
    assert {p.key for p in points} == {"gate", "mainline"}
    assert all(p.sufficient_alone is False for p in points)
    causality = render_causality(ledger)
    assert "同时" in causality.lead
    assert len(causality.lines) == 2


# ============ 2. 仅指数闸门：gate 项单独满足即可升档 ============


def test_single_gate_watch_point_is_sufficient_alone() -> None:
    ledger = _ledger(BEAR, STRONG)
    assert ledger.gate_hit is True
    assert ledger.mainline_state == "established"
    points = _points(ledger, mainline_facts=STRONG, event_d=None, closes=BEAR)
    assert [p.key for p in points] == ["gate"]
    assert points[0].sufficient_alone is True
    assert "差" in points[0].current_text
    # 文案口径：判定是「收盘低于 20 日线 且 均线空头排列」同时成立才否决，
    # 解除时任一项满足即可；且解除后最终仓位仍要看其他条件。
    assert points[0].condition.startswith("收盘不低于 ")
    assert "或均线不再呈空头排列" in points[0].condition
    assert "满足任一项即可解除指数否决" in points[0].condition
    assert "最终仓位仍要看其他条件" in points[0].condition
    assert "，且 5 日均线回到 10 日均线上方" not in points[0].condition


# ============ 2b. 指数否决解除的边界：只在「收盘低于 20 日线 且 空头排列」同时成立时否决 ============

# 收盘仍低于 20 日均线（3460 < 3470.8），但反弹使 5 日均线回到 10 日均线上方
# （3443.2 > 3441.6）→ 空头排列已解除 → 指数否决不成立
BEAR_ALIGN_BROKEN_BELOW_MA20 = [3600 - 8 * i for i in range(24)] + [3436.0, 3448.0, 3456.0, 3460.0]


def test_gate_released_when_close_below_ma20_but_bear_alignment_broken() -> None:
    closes = BEAR_ALIGN_BROKEN_BELOW_MA20
    assert closes[-1] < sum(closes[-20:]) / 20          # 收盘仍低于 20 日均线
    assert not (sum(closes[-5:]) / 5 < sum(closes[-10:]) / 10 < sum(closes[-20:]) / 20)
    ledger = _ledger(closes, STRONG)
    assert ledger.gate_hit is False
    assert ledger.gate_blocked is False
    assert ledger.final_index == 3
    assert ledger.items[0].effect != "一票否决：直接压到空仓"
    assert _points(ledger, mainline_facts=STRONG, event_d=None, closes=closes) == []


def test_gate_released_but_other_conditions_still_cap_position() -> None:
    """指数否决解除后仍受其他条件压制：无主线仍空仓；事件当天未落档封顶轻仓。"""
    closes = BEAR_ALIGN_BROKEN_BELOW_MA20
    ledger_none = _ledger(closes, NONE)
    assert ledger_none.gate_hit is False and ledger_none.gate_blocked is False
    assert ledger_none.final_index == 0
    points = _points(ledger_none, mainline_facts=NONE, event_d=None, closes=closes)
    assert [p.key for p in points] == ["mainline"]
    assert points[0].sufficient_alone is True

    idx_event, ledger_event = derive_position_index(
        index_closes=closes, mainline=STRONG, event_d=0, event_result=None,
    )
    assert idx_event == 1
    assert "封顶" in render_causality(ledger_event).lines[0]


# ============ 2c. 三个等号边界：严格不等号均不触发指数否决 ============

# 收盘 == 20 日均线（3500），且 5/10/20 日均线仍为空头排列（3200 < 3400 < 3500）
EQUAL_CLOSE_AT_MA20 = [3700.0] * 5 + [3600.0] * 15 + [3125.0] * 4 + [3500.0]
# 5 日均线 == 10 日均线（3380 < 20 日均线 3440），收盘 3300 < 20 日均线
EQUAL_MA5_AT_MA10 = [3500.0] * 15 + [
    3400.0, 3390.0, 3380.0, 3370.0, 3360.0,
    3400.0, 3400.0, 3400.0, 3400.0, 3300.0,
]
# 10 日均线 == 20 日均线（3410），5 日均线 3360 < 3410，收盘 3320 < 20 日均线
EQUAL_MA10_AT_MA20 = [3600.0] * 5 + [3410.0] * 10 + [
    3500.0, 3480.0, 3460.0, 3440.0, 3420.0,
    3400.0, 3380.0, 3360.0, 3340.0, 3320.0,
]


def _ma(closes: list[float], n: int) -> float:
    return sum(closes[-n:]) / n


@pytest.mark.parametrize(
    ("name", "closes"),
    [
        ("收盘等于20日均线", EQUAL_CLOSE_AT_MA20),
        ("5日均线等于10日均线", EQUAL_MA5_AT_MA10),
        ("10日均线等于20日均线", EQUAL_MA10_AT_MA20),
    ],
)
def test_gate_released_on_each_equality_boundary(name: str, closes: list[float]) -> None:
    """gate_hit 用严格不等号：三个等号边界任一处取等号都不再触发指数否决。"""
    ma5, ma10, ma20 = _ma(closes, 5), _ma(closes, 10), _ma(closes, 20)
    if name == "收盘等于20日均线":
        assert closes[-1] == ma20 and ma5 < ma10 < ma20
    elif name == "5日均线等于10日均线":
        assert ma5 == ma10 < ma20 and closes[-1] < ma20
    else:
        assert ma10 == ma20 and ma5 < ma10 and closes[-1] < ma20

    idx, ledger = derive_position_index(
        index_closes=closes, mainline=STRONG, event_d=None, event_result=None,
    )
    assert idx == 3
    assert ledger.gate_hit is False
    assert ledger.gate_blocked is False
    assert ledger.final_index == 3
    assert _points(ledger, mainline_facts=STRONG, event_d=None, closes=closes) == []

    branches = build_technical_branches(
        closes=closes, highs=closes, lows=closes,
        amounts=[1.0] * len(closes), from_index=idx, gate_blocked=False,
    )
    assert branches
    assert all(b["position_action"]["blocked_by_gate"] is False for b in branches)
    flat = next(b for b in branches if b["condition"]["label"] == "平量")
    assert flat["position_action"]["to_index"] == idx


# ============ 3. 主线破位：gate_hit=False 仍须产出 gate 观察点 ============


def test_mainline_breakdown_still_produces_gate_watch_point() -> None:
    ml = {"state": "established", "name": "AI 算力", "strength": "strong",
          "excess": 1.8, "breakdown": True}
    ledger = _ledger(BULL, ml)
    assert ledger.gate_hit is False  # 指数本身没破位
    assert ledger.mainline_breakdown is True
    assert ledger.gate_blocked is True
    points = _points(ledger, mainline_facts=ml, event_d=None, closes=BULL)
    gate = _by_key(points)["gate"]
    assert gate.condition == "主线板块止跌回升，重回 20 日线上方"
    assert "AI 算力" in gate.current_text
    assert gate.sufficient_alone is True


# ============ 4. K 线不足：数据不足不猜条件 ============


def test_insufficient_bars_does_not_produce_gate_watch_point() -> None:
    short = [3000.0] * 10
    ledger = _ledger(short, STRONG)
    assert ledger.insufficient is True
    assert ledger.gate_blocked is True
    points = _points(ledger, mainline_facts=STRONG, event_d=None, closes=short)
    assert "gate" not in {p.key for p in points}


# ============ 5. 主线候选不可用：不伪造 condition、不带候选 ============


def test_mainline_unavailable_watch_point_has_no_condition_or_candidates() -> None:
    ledger = _ledger(OSC, UNAVAILABLE)
    assert ledger.mainline_state == "unavailable"
    points = _points(
        ledger, mainline_facts=UNAVAILABLE, event_d=None, closes=OSC,
        candidates=[CandidateOutlook(name="半导体", excess=1.2)],
    )
    ml = _by_key(points)["mainline"]
    assert ml.condition == "板块数据不足"
    assert ml.candidates is None


# ============ 6. 候选排名：降序 + 不足 limit 不补位 ============


def _cand(name: str, daily: float, bars: int = 25) -> dict:
    return {"name": name, "pct_chgs": [daily] * bars}


INDEX = [0.1] * 25


def test_rank_candidates_descending_and_no_padding() -> None:
    ranked = rank_candidates(
        [_cand("弱", 0.2), _cand("强", 1.0), _cand("中", 0.5)], INDEX
    )
    assert [c.name for c in ranked] == ["强", "中", "弱"]
    assert all(isinstance(c, CandidateOutlook) for c in ranked)
    assert ranked[0].excess > ranked[1].excess > ranked[2].excess


def test_rank_candidates_returns_two_when_only_two_scorable() -> None:
    ranked = rank_candidates([_cand("A", 1.0), _cand("B", 0.5)], INDEX)
    assert len(ranked) == 2
    assert [c.name for c in ranked] == ["A", "B"]


def test_rank_candidates_empty_and_unscorable_return_empty() -> None:
    assert rank_candidates([], INDEX) == []
    # 序列短于 window+1 → 算不出超额（不得用 0 伪装）
    assert rank_candidates([_cand("A", 1.0, bars=5)], INDEX) == []
    assert rank_candidates([_cand("A", 1.0)], []) == []


def _expected_excess_clause() -> str:
    """超额子句：EXCESS_WEAK<=0 时省掉超额门槛（否则写出「0.0 个百分点以上」空条件）。

    天数必须取 RET_WINDOW：曾硬编码「近 5 天」而实算 20 天，卡面口径与判定口径打架。
    """
    if EXCESS_WEAK > 0:
        return f"近 {RET_WINDOW} 天超额 {EXCESS_WEAK:.1f} 个百分点以上，且领先第二名 {GAP_EXCESS:.1f} 个百分点以上"
    return f"近 {RET_WINDOW} 天超额领先第二名 {GAP_EXCESS:.1f} 个百分点以上"


def _expected_mainline_condition() -> str:
    return f"某个板块{_expected_excess_clause()}"


def test_mainline_watch_point_carries_top3_candidates() -> None:
    ledger = _ledger(OSC, NONE)
    cands = [CandidateOutlook(name=n, excess=e)
             for n, e in [("半导体", 0.8), ("算力", 0.3), ("CPO", 0.1), ("PCB", -0.2)]]
    ml = _by_key(_points(ledger, mainline_facts=NONE, event_d=None, closes=OSC,
                         candidates=cands))["mainline"]
    assert [c.name for c in ml.candidates] == ["半导体", "算力", "CPO"]
    assert ml.condition == _expected_mainline_condition()
    # 超额已过门槛，真正卡住的是间距（0.8 − 0.3 = 0.5 < 2.0）
    assert ml.current_text == f"领先第二名 0.50 个百分点（需要 {GAP_EXCESS:.1f} 个百分点以上）"


def test_mainline_condition_has_no_empty_threshold() -> None:
    """EXCESS_WEAK=0.0 时「0.0 个百分点以上」是空门槛（任何正超额都过），文案不得出现。"""
    ledger = _ledger(OSC, NONE)
    ml = _by_key(_points(ledger, mainline_facts=NONE, event_d=None, closes=OSC))["mainline"]
    assert "超额 0.0 个百分点" not in ml.condition
    assert f"近 {RET_WINDOW} 天超额领先第二名 {GAP_EXCESS:.1f} 个百分点以上" in ml.condition


def test_mainline_current_text_gap_when_excess_far_above_threshold() -> None:
    """实测回归（W6 接线样例）：最高 +24.2pct 远超 0.0 → 卡的是间距，不得写「差 -24.20」。

    本例候选仅 2 个（< MIN_CANDIDATES）且间距已达标 → 真实成因是有效候选数不足。
    """
    ledger = _ledger(OSC, NONE)
    cands = [CandidateOutlook(name="半导体", excess=24.2),
             CandidateOutlook(name="算力", excess=11.53)]
    ml = _by_key(_points(ledger, mainline_facts=NONE, event_d=None, closes=OSC,
                         candidates=cands))["mainline"]
    assert "差 -" not in ml.current_text
    assert ml.current_text == f"只有 2 个候选板块，至少要 {MIN_CANDIDATES} 个"
    assert ml.candidates and [c.excess for c in ml.candidates] == [24.2, 11.53]


def test_mainline_current_text_gap_when_enough_candidates() -> None:
    """候选数达标（≥3）但间距不足 → 指向间距，且差值取正。"""
    ledger = _ledger(OSC, NONE)
    cands = [CandidateOutlook(name="半导体", excess=24.2),
             CandidateOutlook(name="算力", excess=23.0),
             CandidateOutlook(name="CPO", excess=20.0)]
    ml = _by_key(_points(ledger, mainline_facts=NONE, event_d=None, closes=OSC,
                         candidates=cands))["mainline"]
    assert "差 -" not in ml.current_text
    assert ml.current_text == f"领先第二名 1.20 个百分点（需要 {GAP_EXCESS:.1f} 个百分点以上）"


def test_mainline_current_text_gap_insufficient() -> None:
    """间距不足 → 指向间距，且差值取正（达标值 − 当前值）。"""
    ledger = _ledger(OSC, NONE)
    cands = [CandidateOutlook(name="半导体", excess=1.0),
             CandidateOutlook(name="算力", excess=0.5)]
    ml = _by_key(_points(ledger, mainline_facts=NONE, event_d=None, closes=OSC,
                         candidates=cands))["mainline"]
    assert ml.current_text == f"领先第二名 0.50 个百分点（需要 {GAP_EXCESS:.1f} 个百分点以上）"


def test_mainline_current_text_excess_below_threshold() -> None:
    """超额未达门槛 → 指向超额缺口，且「还差」必为正（不得出现负数差）。"""
    ledger = _ledger(OSC, NONE)
    cands = [CandidateOutlook(name="半导体", excess=-1.5),
             CandidateOutlook(name="算力", excess=-2.0)]
    ml = _by_key(_points(ledger, mainline_facts=NONE, event_d=None, closes=OSC,
                         candidates=cands))["mainline"]
    assert "差 -" not in ml.current_text
    assert ml.current_text == f"最高 -1.5 个百分点（还差 {EXCESS_WEAK + 1.5:.1f} 个百分点）"


def test_mainline_current_text_single_candidate() -> None:
    """单候选算不出间距（判据另收窄为 strong）→ 指向候选数，不硬算间距。"""
    ledger = _ledger(OSC, NONE)
    ml = _by_key(_points(ledger, mainline_facts=NONE, event_d=None, closes=OSC,
                         candidates=[CandidateOutlook(name="半导体", excess=6.0)]))["mainline"]
    assert ml.current_text == f"只有 1 个候选板块，至少要 {MIN_CANDIDATES} 个"


def test_mainline_watch_point_without_candidates_says_data_missing() -> None:
    ledger = _ledger(OSC, NONE)
    ml = _by_key(_points(ledger, mainline_facts=NONE, event_d=None, closes=OSC))["mainline"]
    assert ml.current_text == "板块数据不足"
    assert ml.candidates is None


# ============ 7. 全部已满足 → 无观察点 ============


def test_no_watch_points_when_everything_satisfied() -> None:
    ledger = _ledger(BULL, STRONG, event_d=1)
    assert ledger.final_index == 4
    assert ledger.gate_blocked is False
    points = _points(ledger, mainline_facts=STRONG, event_d=1, closes=BULL)
    assert points == []


# ============ 8. 排序：sufficient_alone 优先，其次 gate > mainline > event ============


def test_sort_degrades_to_fixed_order_when_base_is_low() -> None:
    # 震荡 + 主线候选不可用 + 事件在窗口外。
    # 2026-11-13 fail-safe 后 unavailable 的 base 被封顶到 1，`base+adjust>1` 不成立 →
    # 事件项不再是 sufficient_alone，排序退化为固定顺序（gate → mainline → event）；
    # 主线项作为唯一 blocking，仍标记为可单独满足。
    ledger = _ledger(OSC, UNAVAILABLE, event_d=5)
    assert ledger.base_index == 1 and ledger.adjust == 0
    assert ledger.gate_blocked is False
    points = _points(ledger, mainline_facts=UNAVAILABLE, event_d=5, closes=OSC)
    assert [p.key for p in points] == ["mainline", "event"]
    # 轻仓状态下任何单项都不能声称「单独满足即可升档」
    assert all(p.sufficient_alone is False for p in points)


def test_sort_ties_follow_gate_mainline_event_order() -> None:
    ledger = _ledger(BEAR, NONE, event_d=5)
    points = _points(ledger, mainline_facts=NONE, event_d=5, closes=BEAR)
    assert [p.key for p in points] == ["gate", "mainline", "event"]
    assert all(p.sufficient_alone is False for p in points)


# ============ 9. 溯源文案：2 / 1 / 0 条 ============


def test_causality_two_blocking_items() -> None:
    text = render_causality(_ledger(BEAR, NONE))
    assert text.lead == "两个条件同时卡着，只解决一个也还不能加仓"
    assert len(text.lines) == 2
    assert "跌破 20 日均线" in text.lines[0] and "均线空头排列" in text.lines[0]
    assert text.lines[1] == f"没有板块{_expected_excess_clause()}，主线未成立"


def test_causality_single_blocking_item() -> None:
    text = render_causality(_ledger(BEAR, STRONG))
    assert text.lead == "目前只卡在这一条"
    assert len(text.lines) == 1
    assert "跌破 20 日均线" in text.lines[0]


def test_causality_no_blocking_item_gives_positive_lead() -> None:
    text = render_causality(_ledger(OSC, STRONG))
    assert text.lines == []
    assert text.lead == "均线震荡，主线成立·强，最后仓位定在七成~八成"


def test_causality_mainline_breakdown_line() -> None:
    ml = {"state": "established", "name": "AI 算力", "strength": "strong", "breakdown": True}
    text = render_causality(_ledger(BULL, ml))
    assert text.lines == ["主线板块破位"]
    assert text.lead == "目前只卡在这一条"


# ============ 10. event_d=None 不产出事件观察点 ============


def test_event_watch_point_absent_when_event_d_is_none() -> None:
    ledger = _ledger(OSC, WEAK)
    points = _points(ledger, mainline_facts=WEAK, event_d=None, closes=OSC)
    assert "event" not in {p.key for p in points}


def test_event_watch_point_produced_outside_window() -> None:
    ledger = _ledger(OSC, WEAK, event_d=5)
    ev = _by_key(_points(ledger, mainline_facts=WEAK, event_d=5, closes=OSC))["event"]
    assert ev.current_text == "距事件还有 5 个交易日"
    assert ev.condition == "3 天内有重要数据或事件，同时主线转强"


def test_event_watch_point_produced_in_window_with_weak_mainline() -> None:
    ledger = _ledger(OSC, WEAK, event_d=1)
    ev = _by_key(_points(ledger, mainline_facts=WEAK, event_d=1, closes=OSC))["event"]
    assert ev.current_text == "距事件还有 1 个交易日"


# ============ 11. 结构化距离 gap（spec §5.1） ============


def test_gate_watch_point_gap():
    """gate：close 跌破 ma20 时给出「还差多少点」，方向 up。"""
    from aistock_agent.domain.rhythm.rhythm_position_ledger import _gate_watch_point
    from aistock_agent.schemas.rhythm_master import PositionLedger

    ledger = PositionLedger(items=[], gate_blocked=True, gate_hit=True)
    wp = _gate_watch_point(
        ledger, closes=[3702.14] * 19 + [3689.91], mainline_facts=None, alone=False,
    )
    assert wp is not None and wp.gap is not None
    assert wp.gap.key == "gate"
    assert wp.gap.unit == "点" and wp.gap.direction == "up"
    assert wp.gap.current == pytest.approx(3689.91, abs=0.01)
    assert wp.gap.target == pytest.approx(3701.53, abs=0.01)
    assert wp.gap.gap == pytest.approx(11.62, abs=0.02)


def test_gate_watch_point_no_gap_when_above_ma20():
    """close 已站上 ma20 时不产出 gap（这条约束已满足，无距离可言）。"""
    from aistock_agent.domain.rhythm.rhythm_position_ledger import _gate_watch_point
    from aistock_agent.schemas.rhythm_master import PositionLedger

    ledger = PositionLedger(items=[], gate_blocked=True, gate_hit=True)
    wp = _gate_watch_point(
        ledger, closes=[3600.0] * 19 + [3800.0], mainline_facts=None, alone=False,
    )
    assert wp is not None and wp.gap is None


def test_mainline_watch_point_gap():
    """mainline：current=第一名超额，target=第二名超额+GAP_EXCESS，方向 up。"""
    from aistock_agent.domain.rhythm.rhythm_position_ledger import _mainline_watch_point
    from aistock_agent.schemas.rhythm_master import CandidateOutlook, PositionLedger

    ledger = PositionLedger(items=[], mainline_state="none")
    cands = [
        CandidateOutlook(name="AI 应用", excess=0.3),
        CandidateOutlook(name="低空经济", excess=-1.13),
    ]
    wp = _mainline_watch_point(ledger, candidates=cands, alone=False)
    assert wp is not None and wp.gap is not None
    assert wp.gap.key == "mainline"
    assert wp.gap.unit == "pct" and wp.gap.direction == "up"
    assert wp.gap.current == pytest.approx(0.3, abs=0.01)
    assert wp.gap.target == pytest.approx(0.87, abs=0.01)   # -1.13 + 2.0
    assert wp.gap.gap == pytest.approx(0.57, abs=0.01)


def test_mainline_watch_point_no_gap_for_single_candidate():
    """只有一个候选时算不出间距 → gap=None（继续用 current_text 说「候选不够」）。"""
    from aistock_agent.domain.rhythm.rhythm_position_ledger import _mainline_watch_point
    from aistock_agent.schemas.rhythm_master import CandidateOutlook, PositionLedger

    ledger = PositionLedger(items=[], mainline_state="none")
    wp = _mainline_watch_point(
        ledger, candidates=[CandidateOutlook(name="AI 应用", excess=0.3)], alone=False,
    )
    assert wp is not None and wp.gap is None


def test_event_watch_point_gap():
    """event：target=EVENT_WATCH_D(3)，direction down；窗口内 d<=3 时为 0。"""
    from aistock_agent.domain.rhythm.rhythm_position_ledger import _event_watch_point
    from aistock_agent.schemas.rhythm_master import PositionLedger

    wp = _event_watch_point(PositionLedger(items=[]), mainline_facts=None, event_d=5, alone=False)
    assert wp is not None and wp.gap is not None
    assert wp.gap.key == "event"
    assert wp.gap.unit == "交易日" and wp.gap.direction == "down"
    assert wp.gap.current == pytest.approx(5.0)
    assert wp.gap.target == pytest.approx(3.0)
    assert wp.gap.gap == pytest.approx(2.0)

    inside = _event_watch_point(PositionLedger(items=[]), mainline_facts=None, event_d=2, alone=False)
    assert inside is not None and inside.gap is not None
    assert inside.gap.gap == pytest.approx(0.0)   # 天数已进窗口，卡点是主线没转强


def test_excess_clause_days_match_ret_window():
    """文案里的天数必须与 judge_mainline 实际窗口一致，防再次写成 5 天。"""
    from aistock_agent.domain.market.mainline_engine import RET_WINDOW
    from aistock_agent.domain.rhythm.rhythm_position_ledger import _excess_clause

    text = _excess_clause()
    assert f"近 {RET_WINDOW} 天" in text
    assert "近 5 天" not in text
