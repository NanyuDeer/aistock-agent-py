"""外力 F（spec §3.3/§3.4）：资金 z 定方向，体温定验证；负向不要求验证。"""

import pytest

from aistock_agent.domain.rhythm.rhythm_force import (
    derive_force,
    score_from_z,
    thermal_validated,
    zscore,
)

# 合成序列：20 项，均值 -83 亿、总体标准差 448 亿（对齐 12-01 实测口径）
# 10 项 +365、10 项 -531 → sum=-1660 → mean=-83；偏差 ±448 → std=448
HISTORY = [365.0] * 10 + [-531.0] * 10


def test_1201_replay_is_minus_one():
    facts = derive_force(
        main_force_net_yi=-557.0,
        main_force_history_yi=HISTORY,
        thermal_now=36.3,
        thermal_prev=None,
        thermal_band="偏冷",
    )
    assert facts.score == -1
    assert facts.attribution == "全面撤退"
    assert facts.thermal_validated is False
    assert facts.direction == "outflow"
    assert abs(facts.z - (-1.058)) < 0.01


def test_negative_does_not_need_thermal_validation():
    """负向只由 z 决定：体温明明在升温也照样给 -1。"""
    facts = derive_force(
        main_force_net_yi=-557.0,
        main_force_history_yi=HISTORY,
        thermal_now=70.0,
        thermal_prev=30.0,
        thermal_band="偏热",
    )
    assert facts.score == -1
    assert facts.attribution == "权重拖累"


def test_positive_requires_thermal_rise():
    """资金进但体温不升 → F=0「护盘式反弹」。"""
    flat = derive_force(
        main_force_net_yi=600.0,
        main_force_history_yi=HISTORY,
        thermal_now=38.0,
        thermal_prev=37.0,
        thermal_band="偏冷",
    )
    assert flat.score == 0
    assert flat.attribution == "护盘式反弹"
    assert flat.direction == "neutral"


def test_positive_two_needs_hot_thermal():
    """z≥2 且体温≥60 → +2；体温不足 60 只给 +1。"""
    hot = derive_force(
        main_force_net_yi=1200.0,
        main_force_history_yi=HISTORY,
        thermal_now=73.8,
        thermal_prev=60.0,
        thermal_band="偏热",
    )
    assert hot.score == 2
    assert hot.attribution == "真金进场"

    warm = derive_force(
        main_force_net_yi=1200.0,
        main_force_history_yi=HISTORY,
        thermal_now=52.5,
        thermal_prev=48.0,
        thermal_band="适中",
    )
    assert warm.score == 1


def test_missing_main_force_yields_none_not_zero():
    facts = derive_force(
        main_force_net_yi=None,
        main_force_history_yi=HISTORY,
        thermal_now=36.3,
        thermal_prev=None,
    )
    assert facts.score is None
    assert facts.attribution is None
    assert "main_force" in facts.missing


def test_short_history_blocks_z():
    """样本不足 20 日 → z 不可得 → F=None（不拿 8 天均值凑）。"""
    facts = derive_force(
        main_force_net_yi=-557.0,
        main_force_history_yi=[-38, -490, 8],
        thermal_now=36.3,
        thermal_prev=None,
    )
    assert facts.score is None
    assert "main_force_history" in facts.missing


def test_missing_thermal_blocks_positive_only():
    facts = derive_force(
        main_force_net_yi=1200.0,
        main_force_history_yi=HISTORY,
        thermal_now=None,
        thermal_prev=None,
    )
    assert facts.score == 0
    assert facts.thermal_validated is None


def test_positive_with_unknown_thermal_has_no_attribution():
    """体温完全缺失：正向 F=0 但不编「护盘」结论（spec §4：不归因）。"""
    facts = derive_force(
        main_force_net_yi=1200.0,
        main_force_history_yi=HISTORY,
        thermal_now=None,
        thermal_prev=None,
    )
    assert facts.score == 0
    assert facts.attribution is None
    assert facts.direction == "neutral"
    assert "thermal" in facts.missing


@pytest.mark.parametrize(
    ("z", "validated", "thermal", "expected"),
    [
        (-2.0001, False, 10.0, -2),
        (-2.0, False, 10.0, -2),
        (-0.8001, False, 10.0, -1),
        (-0.8, False, 10.0, -1),
        (-0.7999, False, 10.0, 0),
        (0.0, True, 80.0, 0),
        (0.7999, True, 80.0, 0),
        (0.8, True, 80.0, 1),
        (1.9999, True, 80.0, 1),
        (2.0, True, 60.0, 2),
        (2.0, True, 59.9, 1),
        (2.0, False, 60.0, 0),
        (0.8, False, 80.0, 0),
        (0.8, None, 80.0, 0),
    ],
)
def test_score_from_z_boundaries(z, validated, thermal, expected):
    """±0.8 / ±2.0 恰好取等必须落在「更严」的一侧；+2 需体温≥60 且已验证。"""
    assert score_from_z(z, validated, thermal) == expected


@pytest.mark.parametrize(
    ("now", "prev", "expected"),
    [
        (60.0, None, True),
        (59.9, None, False),
        (40.0, 37.0, True),
        (40.0, 37.1, False),
        (36.3, 36.3, False),
        (None, 30.0, None),
    ],
)
def test_thermal_validated_boundaries(now, prev, expected):
    """Δ=+3 恰好算升温；无前值时 60 恰好算偏热；体温缺失返回 None。"""
    assert thermal_validated(now, prev) == expected


def test_happy_path_has_no_missing_and_inflow():
    """完整且强证据的输入：无 missing、direction=inflow、z 有值、evidence 键齐全。"""
    facts = derive_force(
        main_force_net_yi=1200.0,
        main_force_history_yi=HISTORY,
        thermal_now=73.8,
        thermal_prev=60.0,
        thermal_band="偏热",
    )
    assert facts.score == 2
    assert facts.direction == "inflow"
    assert facts.missing == []
    assert facts.z is not None
    assert facts.evidence["main_force_net_yi"] == 1200.0
    assert facts.evidence["thermal_now"] == 73.8


def test_thermal_validated_float_boundary():
    """64.1-61.1 在浮点下是 2.999999999999993，必须仍判为升温。"""
    assert thermal_validated(64.1, 61.1) is True


def test_missing_thermal_prev_recorded():
    facts = derive_force(
        main_force_net_yi=-557.0, main_force_history_yi=HISTORY,
        thermal_now=36.3, thermal_prev=None, thermal_band="偏冷",
    )
    assert "thermal_prev" in facts.missing


def test_thermal_missing_negative_still_fires():
    """体温缺失：负向仍按 z 给，但归因不编（None）。"""
    facts = derive_force(
        main_force_net_yi=-557.0, main_force_history_yi=HISTORY,
        thermal_now=None, thermal_prev=None, thermal_band=None,
    )
    assert facts.score == -1
    assert facts.attribution is None


def test_std_zero_blocks_z():
    facts = derive_force(
        main_force_net_yi=-100.0, main_force_history_yi=[-100.0] * 20,
        thermal_now=50.0, thermal_prev=50.0,
    )
    assert facts.score is None
    assert "main_force_history" in facts.missing


def test_nan_main_force_is_missing_not_zero():
    facts = derive_force(
        main_force_net_yi=float("nan"), main_force_history_yi=HISTORY,
        thermal_now=50.0, thermal_prev=50.0,
    )
    assert facts.score is None
    assert "main_force" in facts.missing


def test_attribution_positive_driven_by_validation_not_band():
    """F=+1 但体温未升温 → 护盘式反弹；升温 → 真金进场（即使 band 偏冷）。"""
    cold_flat = derive_force(
        main_force_net_yi=600.0, main_force_history_yi=HISTORY,
        thermal_now=38.0, thermal_prev=37.0, thermal_band="偏冷",
    )
    assert cold_flat.score == 0 and cold_flat.attribution == "护盘式反弹"

    cold_rising = derive_force(
        main_force_net_yi=600.0, main_force_history_yi=HISTORY,
        thermal_now=38.0, thermal_prev=34.0, thermal_band="偏冷",
    )
    assert cold_rising.score == 1 and cold_rising.attribution == "真金进场"


def test_unknown_band_is_not_treated_as_warm():
    """传「活跃」必须按 band=None 处理，不能静默当「不冷」。"""
    facts = derive_force(
        main_force_net_yi=-557.0, main_force_history_yi=HISTORY,
        thermal_now=70.0, thermal_prev=30.0, thermal_band="活跃",
    )
    assert facts.score == -1
    assert facts.attribution is None
    assert "thermal_band" in facts.missing


def test_zscore_current_is_separate_from_history():
    """当日值走 current，不进 history：current 恰好等于历史均值时 z 必须为 0。"""
    assert zscore(-83.0, HISTORY) == 0.0


def test_zscore_uses_only_last_20():
    """上游给 30 天时，只有最后 20 天参与统计（前 10 天塞极端值不影响 z）。"""
    dirty = [10000.0] * 10 + HISTORY
    assert zscore(-557.0, dirty) == zscore(-557.0, HISTORY)


def test_attribution_positive_with_warm_band_but_no_validation():
    """(z 强正, band 适中, 未升温) 必须是护盘式反弹，不能因为 band 不冷就给真金进场。"""
    facts = derive_force(
        main_force_net_yi=600.0, main_force_history_yi=HISTORY,
        thermal_now=52.5, thermal_prev=52.0, thermal_band="适中",
    )
    assert facts.score == 0
    assert facts.attribution == "护盘式反弹"
