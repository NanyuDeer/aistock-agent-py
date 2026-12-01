"""市场体温（spec §3.6）：宽度 50% + 跌停 25% + 量价 25%，三档分离词表。"""

import pytest

from aistock_agent.domain.rhythm.rhythm_thermal import (
    _limit_down_score,
    _volume_price_score,
    derive_thermal,
)


def test_1201_replay_is_cold():
    """12-01 实测：宽度 27.5%、跌停 18、V=1.15 且指数 -0.58% → 36.3 偏冷。"""
    facts = derive_thermal(
        breadth_ratio=0.275, limit_down=18, amount_ratio=1.15, index_pct=-0.58
    )
    assert facts.score == 36.3
    assert facts.band == "偏冷"
    assert facts.parts == {"breadth": 27.5, "limit_down": 40.0, "volume_price": 50.0}


def test_band_boundaries_are_inclusive_at_40_and_60():
    """边界归入「适中」：40 / 60 都不算偏冷或偏热。"""
    from aistock_agent.domain.rhythm.rhythm_thermal import band_of

    assert band_of(39.9) == "偏冷"
    assert band_of(40.0) == "适中"
    assert band_of(60.0) == "适中"
    assert band_of(60.1) == "偏热"


def test_round1_is_half_up_not_bankers():
    """36.25 必须落 36.3：Python 内置 round 是银行家舍入，会给出 36.2。"""
    from aistock_agent.domain.rhythm.rhythm_thermal import round1

    assert round1(36.25) == 36.3
    assert round1(36.24) == 36.2


def test_volume_price_quadrants():
    """放量涨 70 / 放量跌 25 / 缩量跌 50 / 缩量涨 45 / 其余 50。"""
    def vp(v: float, pct: float) -> float:
        return derive_thermal(
            breadth_ratio=0.5, limit_down=0, amount_ratio=v, index_pct=pct
        ).parts["volume_price"]

    assert vp(1.3, 1.0) == 70.0
    assert vp(1.3, -1.0) == 25.0
    assert vp(0.7, -1.0) == 50.0
    assert vp(0.7, 1.0) == 45.0
    assert vp(1.0, 0.0) == 50.0


def test_missing_breadth_makes_thermal_none():
    """宽度缺失 → 体温 None（宽度是主项，不能用中性值顶替）。"""
    facts = derive_thermal(
        breadth_ratio=None, limit_down=18, amount_ratio=1.15, index_pct=-0.58
    )
    assert facts.score is None
    assert facts.band is None
    assert "breadth_ratio" in facts.missing


def test_missing_limit_down_makes_thermal_none():
    """跌停缺失 → 体温 None（25% 权重的分项不能用 50 顶替，见 spec §3.5）。"""
    facts = derive_thermal(
        breadth_ratio=0.275, limit_down=None, amount_ratio=1.15, index_pct=-0.58
    )
    assert facts.score is None
    assert facts.band is None
    assert "limit_down" in facts.missing


def test_missing_amount_ratio_only_degrades_volume_part():
    """量能缺失 → 量价项取 50，体温仍可算。"""
    facts = derive_thermal(
        breadth_ratio=0.275, limit_down=18, amount_ratio=None, index_pct=-0.58
    )
    assert facts.parts["volume_price"] == 50.0
    assert facts.score is not None
    assert "amount_ratio" in facts.missing


@pytest.mark.parametrize(
    ("count", "expected"),
    [(0, 90.0), (1, 75.0), (5, 75.0), (6, 60.0), (10, 60.0),
     (11, 40.0), (20, 40.0), (21, 20.0), (40, 20.0), (41, 10.0)],
)
def test_limit_down_band_boundaries(count, expected):
    """六档下界闭区间：18 落 11-20 档、20 与 21 分属两档。"""
    assert _limit_down_score(count) == expected


@pytest.mark.parametrize(
    ("v", "pct", "expected"),
    [(1.2, 1.0, 70.0), (1.19, 1.0, 50.0), (1.2, -1.0, 25.0), (1.2, 0.0, 50.0),
     (0.8, -1.0, 50.0), (0.81, -1.0, 50.0), (0.8, 1.0, 45.0), (1.3, 0.0, 50.0)],
)
def test_volume_price_thresholds_are_inclusive(v, pct, expected):
    """V=1.2 / 0.8 是闭区间；指数持平(0)不计方向，落中性 50。"""
    assert _volume_price_score(v, pct) == expected


def test_happy_path_has_no_missing():
    """完整输入不应留下任何 missing（防止 missing 被误填）。"""
    facts = derive_thermal(
        breadth_ratio=0.275, limit_down=18, amount_ratio=1.15, index_pct=-0.58
    )
    assert facts.missing == []


def test_missing_index_pct_only_degrades_volume_part():
    """指数涨跌缺失（生产可能发生）→ 量价项 50，体温仍可算。"""
    facts = derive_thermal(
        breadth_ratio=0.275, limit_down=18, amount_ratio=1.15, index_pct=None
    )
    assert facts.parts["volume_price"] == 50.0
    assert facts.score is not None
    assert "index_pct" in facts.missing


def test_two_primary_inputs_missing_both_recorded():
    """宽度与跌停同时缺 → 两个缺项都要留痕（14fdcfc 的「先收集再返回」需要回归保护）。"""
    facts = derive_thermal(
        breadth_ratio=None, limit_down=None, amount_ratio=1.15, index_pct=-0.58
    )
    assert facts.score is None
    assert facts.missing == ["breadth_ratio", "limit_down"]


def test_two_optional_inputs_missing_both_recorded():
    """量能与指数同时缺 → 两项都记 missing，体温仍可算。"""
    facts = derive_thermal(
        breadth_ratio=0.275, limit_down=18, amount_ratio=None, index_pct=None
    )
    assert facts.score is not None
    assert facts.missing == ["amount_ratio", "index_pct"]


def test_breadth_clamp_upper_snapshot():
    """越界宽度被 clamp 到 100（展示护栏）：1.5 → 90.0 偏热。"""
    facts = derive_thermal(
        breadth_ratio=1.5, limit_down=0, amount_ratio=1.3, index_pct=1.0
    )
    assert facts.score == 90.0
    assert facts.band == "偏热"


def test_breadth_clamp_lower_snapshot():
    """越界宽度被 clamp 到 0：-0.2 → 40.0 适中。

    这条刻意把「越界 → 钳位 → 落中性档」钉在测试里。若将来改成
    「越界视为缺失」，本用例应随之改为断言 score is None。
    """
    facts = derive_thermal(
        breadth_ratio=-0.2, limit_down=0, amount_ratio=1.3, index_pct=1.0
    )
    assert facts.score == 40.0
    assert facts.band == "适中"
