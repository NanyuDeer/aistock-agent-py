"""外力 F（spec §3.3/§3.4）：资金 z 定方向，体温定验证；负向不要求验证。"""

import pytest

from aistock_agent.domain.rhythm.rhythm_force import (
    derive_force,
    score_from_z,
    thermal_validated,
)

# 20 日均 -83 亿、std 448 亿的近似序列（12-01 实测口径）
HISTORY = [-38, -490, 8, 1077, 482, -83, -200, 150, -320, 60,
           -410, 90, -150, 220, -70, -260, 310, -120, 40, -90]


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
