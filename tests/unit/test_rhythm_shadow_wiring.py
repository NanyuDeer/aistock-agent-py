"""影子接线（spec §2 非目标）：体温/F 落库与上卡，但 position_index 必须不变。"""

from pathlib import Path

from aistock_agent.agents.workers import rhythm_master as wm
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


def test_string_typed_breadth_degrades_instead_of_raising():
    """Node 吐字符串时体温降级为 None（missing 点名该项），不准让 str 进算术拖垮整卡。

    `cast` 只会骗过 mypy：字符串会一路进到 derive_thermal 的比较与乘加里抛 TypeError，
    整张 midday 卡降级成兜底文案——比「体温缺失」严重得多。
    """
    facts = wm._derive_thermal_from_breadth(
        {"advance_ratio": "0.275", "limit_down_count": 18},
        amount_ratio=1.0,
        index_pct=-0.5,
        threshold_version="t",
    )
    assert facts.score is None
    assert facts.band is None
    assert "breadth_ratio" in facts.missing

    # 跌停项同理：字符串 → 缺失，不是 0（0 家跌停会被当成 90 分的极端偏热）
    facts = wm._derive_thermal_from_breadth(
        {"advance_ratio": 0.275, "limit_down_count": "18"},
        amount_ratio=1.0,
        index_pct=-0.5,
        threshold_version="t",
    )
    assert facts.score is None
    assert "limit_down" in facts.missing

    # 正常数值仍照常出分（守卫不是把整条链路关掉）
    ok = wm._derive_thermal_from_breadth(
        {"advance_ratio": 0.275, "limit_down_count": 18},
        amount_ratio=1.0,
        index_pct=-0.5,
        threshold_version="t",
    )
    assert ok.score == 36.3 and ok.band == "偏冷"
    assert wm._num_or_none(True) is None  # bool 不是数
    assert wm._num_or_none(None) is None
    assert wm._num_or_none("123") is None

