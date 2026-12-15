"""市场四态判定 + 状态上限 + 指标破局条件（任务 5 · 节奏大师改造）。

边界：
- 只吃节奏链路当时已完成的行情（指数日 K 收盘 / 最高 / 最低 / 成交额），不读取
  世界模型研判、Review 文本、M4 快照；
- 首版阈值照任务原文硬编码并记录版本（`ms-v1-20261215`），放宽阈值只用于回测对照，
  不得在默认路径生效；
- 证据不足（完整波动分位窗口不足等）→ `status="pending"` / `state=None`，不把
  `transition` 或 `range` 当兜底状态；
- 破局条件为确定性指标信号（方向 + 观察对象 + 可核验阈值 + 证据日）；日期缺失
  `expected_at=None` 由前端显示「待定」；没有合格信号时返回 `gap` 文案，保留正常报告。
"""
from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from aistock_agent.schemas.rhythm_master import (
    BreakSignal,
    MarketState,
    MarketStateEvidence,
)

# 四态 → 档位上限（0–4 档；原文 1.00 / 0.60 / 0.30 / 0.30 映射到阶梯序号）
STATE_CAP_INDEX: dict[MarketState, int] = {
    "trend_up": 4,
    "range": 2,
    "trend_down": 1,
    "transition": 1,
}
STATE_CAP: dict[MarketState, float] = {
    "trend_up": 1.00,
    "range": 0.60,
    "trend_down": 0.30,
    "transition": 0.30,
}
STATE_LABEL: dict[MarketState, str] = {
    "trend_up": "上升趋势",
    "range": "横盘整理",
    "trend_down": "下降趋势",
    "transition": "转换中",
}

# 首版阈值（任务原文），待回测校准；版本随每张卡落库。
MARKET_STATE_THRESHOLD_VERSION = "ms-v1-20261215"
TRANSITION_VOL_PERCENTILE = 0.8
TRANSITION_MA_ALIGNMENT = 0.3
TREND_MA_ALIGNMENT = 0.5
TREND_ANCHOR = 0.5
VOL_WINDOW = 20           # 20 个日收益率（需 21 根收盘）
VOL_PERCENTILE_WINDOW = 120  # 近 120 个交易日滚动波动率（完整窗口）
MIN_BARS_FOR_STATE = VOL_WINDOW + VOL_PERCENTILE_WINDOW  # 140 根完成 K 线

# 均线粘合/排列：单位百分点；正 = 短期均线在 20 日线上方
MA_SHORT_WINDOW = 5
MA_MID_WINDOW = 10
MA_LONG_WINDOW = 20

# 破局条件生成：与 rhythm_engine.build_technical_branches 同源口径（近 20 日高低点 + ma20 ±3%）
SIGNAL_LOOKBACK = 20
SUPPORT_MA_FACTOR = 0.97
PRESSURE_MA_FACTOR = 1.03
VOLUME_BREAK_RATIO = 1.2


@dataclass(frozen=True)
class MarketStateThresholds:
    """四态阈值配置（默认原文阈值；放宽版只用于回测对照）。"""

    transition_vol_percentile: float = TRANSITION_VOL_PERCENTILE
    transition_ma_alignment: float = TRANSITION_MA_ALIGNMENT
    trend_ma_alignment: float = TREND_MA_ALIGNMENT
    trend_anchor: float = TREND_ANCHOR
    version: str = MARKET_STATE_THRESHOLD_VERSION


DEFAULT_THRESHOLDS = MarketStateThresholds()
# 回测对照用：放宽 transition 判定（不进入默认路径）
RELAXED_CALIBRATION_THRESHOLDS = MarketStateThresholds(
    transition_vol_percentile=0.75,
    transition_ma_alignment=0.5,
    version="ms-relaxed-20261215",
)


def _clean_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    out = float(value)
    if math.isnan(out) or math.isinf(out):
        return None
    return out


def ma_alignment(closes: Sequence[float]) -> float | None:
    """均线排列（百分点）：`((MA5 + MA10)/2 - MA20) / MA20 * 100`。

    不足 20 根完成 K 线 → None（不伪造 0）。
    """
    if len(closes) < MA_LONG_WINDOW:
        return None
    ma5 = sum(closes[-MA_SHORT_WINDOW:]) / MA_SHORT_WINDOW
    ma10 = sum(closes[-MA_MID_WINDOW:]) / MA_MID_WINDOW
    ma20 = sum(closes[-MA_LONG_WINDOW:]) / MA_LONG_WINDOW
    if ma20 == 0:
        return None
    return (((ma5 + ma10) / 2) - ma20) / ma20 * 100.0


def realized_volatility(closes: Sequence[float], window: int = VOL_WINDOW) -> float | None:
    """最近 `window` 个日收益率的总体标准差（百分比，不年化）。需 window+1 根收盘。"""
    if len(closes) < window + 1:
        return None
    rets: list[float] = []
    start = len(closes) - window
    for idx in range(start, len(closes)):
        prev = closes[idx - 1]
        if prev == 0:
            return None
        rets.append(closes[idx] / prev - 1.0)
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var) * 100.0


def volatility_percentile(
    closes: Sequence[float],
    *,
    window: int = VOL_WINDOW,
    percentile_window: int = VOL_PERCENTILE_WINDOW,
) -> float | None:
    """当前滚动波动率在近 `percentile_window` 个交易日（含当日）中的分位（0–1）。

    完整约定窗口：需 `window + percentile_window` 根完成 K 线（20+120=140）；
    历史不足 → None（证据不足，由调用方标 pending，不用短样本蒙混过关）。
    """
    if len(closes) < window + percentile_window:
        return None
    sample: list[float] = []
    # 最近 percentile_window 个交易日的滚动波动率，末日为当日
    for end in range(len(closes) - percentile_window, len(closes)):
        vol = realized_volatility(closes[: end + 1], window=window)
        if vol is None:
            return None
        sample.append(vol)
    current = sample[-1]
    count_le = sum(1 for v in sample if v <= current)
    return count_le / len(sample)


def classify_market_state(
    *,
    trend_anchor: float | None,
    volatility_percentile: float | None,
    ma_alignment: float | None,
    thresholds: MarketStateThresholds = DEFAULT_THRESHOLDS,
) -> MarketState | None:
    """四态判定（硬编码顺序：transition → trend_up → trend_down → range）。

    任一特征缺失 → None（证据不足，标待判；不把 range/transition 当兜底）。
    """
    if trend_anchor is None or volatility_percentile is None or ma_alignment is None:
        return None
    if (
        volatility_percentile > thresholds.transition_vol_percentile
        and abs(ma_alignment) < thresholds.transition_ma_alignment
    ):
        return "transition"
    if (
        ma_alignment > thresholds.trend_ma_alignment
        and trend_anchor > thresholds.trend_anchor
    ):
        return "trend_up"
    if (
        ma_alignment < -thresholds.trend_ma_alignment
        and trend_anchor < -thresholds.trend_anchor
    ):
        return "trend_down"
    return "range"


def assess_market_state(
    closes: Sequence[float],
    amounts_yi: Sequence[float],
    *,
    evidence_date: str | None = None,
    thresholds: MarketStateThresholds = DEFAULT_THRESHOLDS,
) -> MarketStateEvidence:
    """计算三特征并判定四态，产出可落库证据（缺啥记啥，不臆造）。"""
    from aistock_agent.domain.rhythm.rhythm_engine import trend_anchor

    clean_closes = [c for c in (_clean_float(x) for x in closes) if c is not None]
    clean_amounts = [a for a in (_clean_float(x) for x in amounts_yi) if a is not None]
    missing: list[str] = []

    ta = trend_anchor(clean_closes, clean_amounts) if len(clean_closes) >= 21 else None
    if ta is None:
        missing.append("趋势锚数据不足（需至少 21 根完成 K 线）")
    ma = ma_alignment(clean_closes)
    if ma is None:
        missing.append("均线排列数据不足（需至少 20 根完成 K 线）")
    rv = realized_volatility(clean_closes)
    vp = volatility_percentile(clean_closes)
    if rv is None or vp is None:
        missing.append(
            f"波动率分位历史不足（需完整 {MIN_BARS_FOR_STATE} 个交易日收盘数据）"
        )

    state = classify_market_state(
        trend_anchor=ta,
        volatility_percentile=vp,
        ma_alignment=ma,
        thresholds=thresholds,
    )
    status: Literal["ok", "pending"] = "ok" if state is not None else "pending"
    if status == "pending" and not missing:
        missing.append("四态判定特征不足，市场状态暂时待判")

    return MarketStateEvidence(
        status=status,
        state=state,
        threshold_version=thresholds.version,
        trend_anchor=round(ta, 4) if ta is not None else None,
        ma_alignment=round(ma, 4) if ma is not None else None,
        realized_volatility=round(rv, 4) if rv is not None else None,
        volatility_percentile=round(vp, 6) if vp is not None else None,
        evidence_date=evidence_date,
        missing=missing,
    )


def apply_state_cap(
    raw_index: int,
    state: MarketState | None,
    *,
    cap_index: int | None = None,
) -> tuple[int, int | None, bool]:
    """统一出口上限：final = min(raw, cap)（默认 STATE_CAP_INDEX[state]，可复用上游上限）。

    返回 `(final_index, state_cap_index, capped_by_state)`；state=None 时不加上限。
    """
    if state is None and cap_index is None:
        return raw_index, None, False
    if cap_index is None:
        assert state is not None
        resolved_cap = STATE_CAP_INDEX[state]
    else:
        resolved_cap = max(0, min(4, int(cap_index)))
    final_index = min(raw_index, resolved_cap)
    return final_index, resolved_cap, final_index < raw_index


def build_inherited_cap_note(
    *,
    raw_index: int,
    final_index: int,
    raw_text: str,
    final_text: str,
    cap_text: str,
) -> str | None:
    """待判但沿用上游上限时的压档说明。"""
    if final_index >= raw_index:
        return None
    return f"原有判断可到「{raw_text}」，沿用上游上限「{cap_text}」"


def finalize_market_state(
    state: MarketState | None,
    evidence: MarketStateEvidence,
    signals: list[BreakSignal],
    gap: str | None,
    cap_index: int | None = None,
) -> tuple[MarketState | None, MarketStateEvidence, int | None, list[BreakSignal], str | None]:
    """横盘/转换无合格信号 → 按待判降级（保留正常报告，缺口留痕，不套新上限）。"""
    if state in ("range", "transition") and not signals:
        gap_text = gap or "横盘/转换暂无合格破局条件（缺口）"
        missing = list(evidence.missing)
        if gap_text not in missing:
            missing.append(gap_text)
        downgraded = evidence.model_copy(update={
            "status": "pending",
            "state": None,
            "missing": missing,
        })
        # 保留上游已发布上限：待判只改显示状态，继承限制仍有效（事件/下一时槽继续封顶）
        return None, downgraded, cap_index, [], gap_text
    return state, evidence, cap_index, signals, gap


def build_cap_note(
    *,
    raw_index: int,
    final_index: int,
    state: MarketState,
    raw_text: str,
    final_text: str,
) -> str | None:
    """压档说明（后端确定性文案，面向用户，不含工程字段名）。"""
    if final_index >= raw_index:
        return None
    return (
        f"原有判断可到「{raw_text}」，当前{STATE_LABEL[state]}"
        f"最高「{final_text}」"
    )


def build_indicator_break_signals(
    *,
    state: MarketState | None,
    closes: Sequence[float],
    highs: Sequence[float | None],
    lows: Sequence[float | None],
    amounts_yi: Sequence[float],
    evidence_date: str,
    max_signals: int = 3,
) -> tuple[list[BreakSignal], str | None]:
    """由冻结行情确定性生成 1–3 条指标破局信号。

    - 仅 range / transition 产出；
    - 阈值复用技术分支同源口径（近 20 日高低点 + MA20±3%）；
    - 成交额可用时，上破条件附加「成交额 ≥ 20 日均额×1.2」；
    - 行情不足 / 无合格信号 → 返回空列表 + 缺口文案（保留正常报告）。
    """
    if state not in ("range", "transition"):
        return [], None
    if len(closes) < SIGNAL_LOOKBACK:
        return [], "行情数据不足，暂时生成不了破局条件（缺口）"

    ma20 = sum(closes[-SIGNAL_LOOKBACK:]) / SIGNAL_LOOKBACK
    recent_highs = [float(h) for h in highs[-SIGNAL_LOOKBACK:] if h is not None]
    recent_lows = [float(v) for v in lows[-SIGNAL_LOOKBACK:] if v is not None]
    if not recent_highs or not recent_lows:
        return [], "当日高低点缺失，暂时生成不了破局条件（缺口）"

    support = max(min(recent_lows), ma20 * SUPPORT_MA_FACTOR)
    pressure = min(max(recent_highs), ma20 * PRESSURE_MA_FACTOR)
    if not (support > 0 and pressure > 0 and pressure > support):
        return [], "支撑压力位无效，暂时生成不了破局条件（缺口）"

    avg20: float | None = None
    if len(amounts_yi) >= SIGNAL_LOOKBACK:
        recent_amounts = [a for a in amounts_yi[-SIGNAL_LOOKBACK:] if a > 0]
        if len(recent_amounts) >= SIGNAL_LOOKBACK:
            avg_amount = sum(recent_amounts) / len(recent_amounts)
            if avg_amount > 0:
                avg20 = avg_amount * VOLUME_BREAK_RATIO

    if state == "transition":
        up_watch = "向上确认：上证指数收复短期压力位"
        down_watch = "向下确认：上证指数失守短期支撑位"
    else:
        up_watch = "上证指数收盘站上短期压力位"
        down_watch = "上证指数收盘跌破短期支撑位"

    up_threshold = f"收盘 ≥ {pressure:.2f} 点"
    if avg20 is not None:
        up_threshold += f"，且成交额 ≥ {avg20:.0f} 亿"
    down_threshold = f"收盘 ≤ {support:.2f} 点"

    basis_close = float(closes[-1])
    signals: list[BreakSignal] = []
    # 排除基准收盘已经命中的条件：收盘已站上压力位 → 向上突破不再是「待触发」；
    # 收盘已跌破支撑位 → 向下破位不再是「待触发」。
    if basis_close < pressure:
        signals.append(BreakSignal(
            direction="up",
            watch=up_watch,
            threshold=up_threshold,
            source="indicator",
            expected_at=None,
            evidence_date=evidence_date,
        ))
    if basis_close > support:
        signals.append(BreakSignal(
            direction="down",
            watch=down_watch,
            threshold=down_threshold,
            source="indicator",
            expected_at=None,
            evidence_date=evidence_date,
        ))
    if not signals:
        return [], "基准收盘已触及关键位，暂无可核验的待触发条件（缺口）"
    return signals[: max(0, min(max_signals, 3))], None


__all__ = [
    "DEFAULT_THRESHOLDS",
    "MARKET_STATE_THRESHOLD_VERSION",
    "MIN_BARS_FOR_STATE",
    "RELAXED_CALIBRATION_THRESHOLDS",
    "STATE_CAP",
    "STATE_CAP_INDEX",
    "STATE_LABEL",
    "MarketStateThresholds",
    "apply_state_cap",
    "assess_market_state",
    "build_cap_note",
    "build_indicator_break_signals",
    "build_inherited_cap_note",
    "classify_market_state",
    "finalize_market_state",
    "ma_alignment",
    "realized_volatility",
    "volatility_percentile",
]
