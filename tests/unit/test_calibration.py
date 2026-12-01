"""calibration —— 校准集方向判定偏差防护（A-1）"""

from aistock_agent.iterate.calibration import CALIBRATION_SET


def test_calibration_set_has_ten_items() -> None:
    """校准集必须 10 条（裁决书 A 论题规格）。"""
    assert len(CALIBRATION_SET) == 10


def test_calibration_rules_cover_all_directions() -> None:
    """校准集三种方向标签齐全。"""
    directions = {item["direction"] for item in CALIBRATION_SET}
    assert directions == {"bullish", "bearish", "neutral"}
