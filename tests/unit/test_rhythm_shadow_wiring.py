"""影子接线（spec §2 非目标）：体温/F 落库与上卡，但 position_index 必须不变。"""

from pathlib import Path

from aistock_agent.domain.rhythm import rhythm_engine as engine


def test_shadow_fields_do_not_change_position_index():
    """derive_position_index 的入参里不允许出现体温/外力，档位与影子字段无关。"""
    closes = [3400 + i for i in range(70)]
    mainline = {"state": "established", "strength": "strong", "breakdown": False}
    idx, _ = engine.derive_position_index(
        index_closes=closes, mainline=mainline, event_d=None, event_result=None
    )
    assert "thermal" not in engine.derive_position_index.__code__.co_varnames
    assert "force" not in engine.derive_position_index.__code__.co_varnames
    # 连涨序列 → 多头 base=3，established+strong 主线 +1 → 4（引擎现状，不得因接线漂移）
    assert idx == 4


def test_card_carries_market_thermal_and_force_without_wiring():
    """卡里两个字段必须存在、带 wired_to_position=False。"""
    text = Path("src/aistock_agent/agents/workers/rhythm_master.py").read_text(
        encoding="utf-8"
    )
    assert '"market_thermal"' in text
    assert '"wired_to_position": False' in text


def test_main_force_is_converted_to_yi_at_the_boundary():
    """Node 给元、Python 要亿：接线处必须出现 /1e8（z 对量纲不变，不写断言就永远抓不到）。"""
    text = Path("src/aistock_agent/agents/workers/rhythm_master.py").read_text(
        encoding="utf-8"
    )
    assert "/ 1e8" in text
    assert "main_force_net_yi" in text
