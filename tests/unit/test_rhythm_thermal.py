"""市场体温（spec §3.6）：宽度 50% + 跌停 25% + 量价 25%，三档分离词表。"""

from aistock_agent.domain.rhythm.rhythm_thermal import derive_thermal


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
