"""外力 F（spec §3.3/§3.4）——纯函数、无 IO。

F ∈ {-2,-1,0,+1,+2}＝外部资金对市场的推力方向与强度：
- 方向由主力净额的 20 日 z 值决定（结构性负偏，绝对阈值不可用）；
- 正向必须由市场体温验证（涨要有传导），负向不验证（跌是重力）；
- 本模块**不参与档位判定**（spec §2 非目标）：影子期只落库。
"""

from __future__ import annotations

from math import isfinite, sqrt
from numbers import Real
from typing import Literal, get_args

from pydantic import BaseModel, Field

from aistock_agent.domain.rhythm.rhythm_thermal import Band

THRESHOLD_VERSION = "c1-20261201"
MIN_HISTORY = 20
Z_WEAK, Z_STRONG = 0.8, 2.0
THERMAL_RISE = 3.0
# 与 rhythm_thermal.BAND_HOT 同值但语义不同：BAND_HOT 是「分档边界」（60 属适中），
# 这里是「升温门槛」（60 算已升温）。同一数字，两个用途，别合并。
THERMAL_HOT = 60.0
FLOAT_EPS = 1e-9  # 体温差比较容差：64.1-61.1 在浮点下是 2.999999999999993

Attribution = Literal["全面撤退", "权重拖累", "护盘式反弹", "真金进场", "多空僵持"]
Direction = Literal["inflow", "outflow", "neutral"]


class ForceFacts(BaseModel):
    """外力结果。score=None 表示资金数据不可用（不得当成 0）。

    `evidence` 只放原始观测值（资金净额、z、体温），`z` 仅保留 4 位用于展示；
    判定用的是未舍入的 z。evidence 键集随缺失路径变化（0 / 1 / 4 个键），
    读取请用 `.get()`。
    """

    score: int | None = None
    direction: Direction | None = None
    attribution: Attribution | None = None
    thermal_validated: bool | None = None
    z: float | None = None
    evidence: dict[str, float | None] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)
    threshold_version: str = THRESHOLD_VERSION


def zscore(current: float, history: list[float]) -> float | None:
    """最近 20 个交易日窗口的 z 值（总体标准差）。

    ``history`` **不含当日**（Node 侧 ``history_yuan`` 已按 ``slice(-21, -1)`` 取前 20 日），
    当日值由 ``current`` 传入；先取 ``history[-20:]`` 再过滤，窗口内任一缺失即判样本不足
    （不向前补）；std=0 或 current 非有限 → None。
    """
    if not isfinite(current):
        return None
    window = history[-MIN_HISTORY:]
    values = [
        float(v)
        for v in window
        if isinstance(v, Real) and not isinstance(v, bool) and isfinite(float(v))
    ]
    if len(values) < MIN_HISTORY:
        return None
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    sd = sqrt(var)
    if sd <= 0:
        return None
    return (current - mean) / sd


def thermal_validated(
    thermal_now: float | None, thermal_prev: float | None
) -> bool | None:
    """体温是否在升温。无前值退绝对值（≥60 算升温），体温缺失返回 None。

    Δ 用 ``FLOAT_EPS`` 容差：体温是一位小数，64.1-61.1 的浮点差是
    2.999999999999993，不加容差会把 +2 误判成 0。
    """
    if thermal_now is None:
        return None
    if thermal_prev is None:
        return thermal_now >= THERMAL_HOT
    return (thermal_now - thermal_prev) >= THERMAL_RISE - FLOAT_EPS


def _attribution(
    z: float | None, thermal_band: Band | None, validated: bool | None
) -> Attribution | None:
    """归因：负向看体温档（冷=全面撤退），正向看验证结果（未验证=护盘）。

    band 未知或 validated 未知时不归因（返回 None）：不知道冷暖/有没有传导，
    就不编「权重拖累」或「护盘式反弹」（spec §4：体温不可得时不做归因）。
    """
    if z is None:
        return None
    if z <= -Z_WEAK:
        if thermal_band is None:
            return None
        return "全面撤退" if thermal_band == "偏冷" else "权重拖累"
    if z >= Z_WEAK:
        if validated is None:
            return None
        return "真金进场" if validated else "护盘式反弹"
    return "多空僵持"


def score_from_z(
    z: float, validated: bool | None, thermal_now: float | None
) -> int:
    """z + 体温验证 → F。独立成函数是为了能对 ±0.8 / ±2.0 恰好取等做边界测试。

    负向不要求验证；正向要求验证；+2 额外要求 z≥2 且体温≥60。
    """
    if z <= -Z_STRONG:
        return -2
    if z <= -Z_WEAK:
        return -1
    if z >= Z_WEAK and validated:
        # thermal_now is not None 是 mypy 的类型收窄（validated=True 语义上已蕴含），删掉会 operator 报错
        if z >= Z_STRONG and thermal_now is not None and thermal_now >= THERMAL_HOT:
            return 2
        return 1
    return 0


def derive_force(
    *,
    main_force_net_yi: float | None,
    main_force_history_yi: list[float],
    thermal_now: float | None,
    thermal_prev: float | None,
    thermal_band: Band | None = None,
    threshold_version: str = THRESHOLD_VERSION,
) -> ForceFacts:
    """由资金 z + 体温验证合成 F。"""
    band: Band | None = thermal_band if thermal_band in get_args(Band) else None
    missing: list[str] = []
    if thermal_band is not None and band is None:
        missing.append("thermal_band")
    if main_force_net_yi is None or not isfinite(main_force_net_yi):
        return ForceFacts(missing=["main_force"], threshold_version=threshold_version)

    z = zscore(main_force_net_yi, main_force_history_yi)
    if z is None:
        return ForceFacts(
            missing=["main_force_history"],
            evidence={"main_force_net_yi": main_force_net_yi},
            threshold_version=threshold_version,
        )

    validated = thermal_validated(thermal_now, thermal_prev)
    if thermal_now is not None and thermal_prev is None:
        missing.append("thermal_prev")
    if validated is None:
        missing.append("thermal")

    score = score_from_z(z, validated, thermal_now)
    direction: Direction = (
        "inflow" if score > 0 else ("outflow" if score < 0 else "neutral")
    )
    z_display = round(z, 4)
    return ForceFacts(
        score=score,
        direction=direction,
        attribution=_attribution(z, band, validated),
        thermal_validated=validated,
        z=z_display,
        evidence={
            "main_force_net_yi": main_force_net_yi,
            "z": z_display,
            "thermal_now": thermal_now,
            "thermal_prev": thermal_prev,
        },
        missing=missing,
        threshold_version=threshold_version,
    )
