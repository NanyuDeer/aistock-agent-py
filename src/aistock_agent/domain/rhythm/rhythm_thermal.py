"""市场体温（spec §3.6）——纯函数、无 IO，节奏专用，不参与阶段判定。

体温 = 0.50×宽度分 + 0.25×跌停分 + 0.25×量价分，实际可达范围 [8.8, 90.0]
（最低 0+10+25、最高 100+90+70 加权），下游不要按 0/100 设极端档。

**刻意不含资金**（资金是外力，属 rhythm_force 的轴），也**不含涨停/连板**
（那属于打板温度 sentiment_temp）。三条轴互不重叠，避免重复计权。

**不参与阶段判定**：本模块不进 detect_stage，不影响 cycle_phase / level / score。
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

THRESHOLD_VERSION = "c1-20261201"
W_BREADTH, W_LIMIT_DOWN, W_VOLUME_PRICE = 0.50, 0.25, 0.25
BAND_COLD, BAND_HOT = 40.0, 60.0
VOL_UP, VOL_DOWN = 1.2, 0.8

# 阈值表（spec §5.1：所有阈值集中模块顶部，禁止散落在函数体）
_LIMIT_DOWN_SEGMENTS: list[tuple[int, float]] = [
    (41, 10.0), (21, 20.0), (11, 40.0), (6, 60.0), (1, 75.0), (0, 90.0),
]
VP_VOL_UP_RISE, VP_VOL_UP_FALL = 70.0, 25.0      # 放量涨 / 放量跌
VP_VOL_DOWN_FALL, VP_VOL_DOWN_RISE = 50.0, 45.0  # 缩量跌（抛压衰竭）/ 缩量涨（缺量）
VP_NEUTRAL = 50.0

# 与打板温度（冰点/低迷/常温/活跃/亢奋）严格分离，类型层锁死词表
Band = Literal["偏冷", "适中", "偏热"]


class ThermalFacts(BaseModel):
    """体温结果。缺失写 None 并记入 missing，不伪造中性值。

    ``parts`` 仅供展示，加权用的是未舍入的宽度值（``parts["breadth"]`` 已进位，
    用它反算分数会有 ≤0.1 的漂移）。
    """

    score: float | None = None
    band: Band | None = None
    parts: dict[str, float] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)
    threshold_version: str = THRESHOLD_VERSION


def _limit_down_score(count: int) -> float:
    """跌停家数 → 0-100：越少越热。边界为下界闭区间（18 落 11-20 档 = 40）。"""
    for lower, score in _LIMIT_DOWN_SEGMENTS:
        if count >= lower:
            return score
    return _LIMIT_DOWN_SEGMENTS[-1][1]


def _volume_price_score(amount_ratio: float, index_pct: float) -> float:
    """量价配合：量能本身无方向，与涨跌的组合才有方向。

    缩量下跌记 50（抛压衰竭，不是坏事），放量下跌才记 25 —— 12-01 即缩量下跌，
    计入负分会把「抛压衰竭」误判成「资金出逃」。
    """
    if amount_ratio >= VOL_UP and index_pct > 0:
        return VP_VOL_UP_RISE
    if amount_ratio >= VOL_UP and index_pct < 0:
        return VP_VOL_UP_FALL
    if amount_ratio <= VOL_DOWN and index_pct < 0:
        return VP_VOL_DOWN_FALL
    if amount_ratio <= VOL_DOWN and index_pct > 0:
        return VP_VOL_DOWN_RISE
    return VP_NEUTRAL


def band_of(score: float) -> Band:
    """三档：<40 偏冷 / 40-60 适中 / >60 偏热（边界归适中）。"""
    if score < BAND_COLD:
        return "偏冷"
    if score > BAND_HOT:
        return "偏热"
    return "适中"


def round1(value: float) -> float:
    """四舍五入到 1 位小数（half-up）。内置 round 是银行家舍入，36.25 会变 36.2。

    输入恒为非负（三项分均 ≥0），不处理负数。
    """
    return int(value * 10 + 0.5) / 10


def derive_thermal(
    *,
    breadth_ratio: float | None,
    limit_down: int | None,
    amount_ratio: float | None,
    index_pct: float | None,
    threshold_version: str = THRESHOLD_VERSION,
) -> ThermalFacts:
    """由四项盘中数据合成体温。

    宽度或跌停缺失 → 整体 None（两项都是 25%+ 的实质分项，不能用中性值顶替）；
    量能或指数涨跌缺失 → 量价项 50（该分项本就是配合项，缺量能不等于缺结论）。
    """
    missing: list[str] = []
    if breadth_ratio is None:
        missing.append("breadth_ratio")
    if limit_down is None:
        missing.append("limit_down")
    if breadth_ratio is None or limit_down is None:
        return ThermalFacts(missing=missing, threshold_version=threshold_version)

    limit_part = _limit_down_score(limit_down)

    if amount_ratio is None or index_pct is None:
        if amount_ratio is None:
            missing.append("amount_ratio")
        if index_pct is None:
            missing.append("index_pct")
        vp_part = VP_NEUTRAL
    else:
        vp_part = _volume_price_score(amount_ratio, index_pct)

    # 宽度分只在展示时进位；加权用未舍入值，避免中间双重舍入把最终分抬 0.05。
    # clamp 是防御性护栏（合法输入本就在 0-1，越界才触发，不改变合法输入结果），
    # 与 rhythm_intraday 对越界视为缺失的口径不同。
    breadth_raw = max(0.0, min(1.0, breadth_ratio)) * 100
    parts = {
        "breadth": round1(breadth_raw),
        "limit_down": limit_part,
        "volume_price": vp_part,
    }
    score = round1(
        W_BREADTH * breadth_raw
        + W_LIMIT_DOWN * limit_part
        + W_VOLUME_PRICE * vp_part
    )
    return ThermalFacts(
        score=score,
        band=band_of(score),
        parts=parts,
        missing=missing,
        threshold_version=threshold_version,
    )
