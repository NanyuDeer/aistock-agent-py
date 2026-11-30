"""反转确认判定（2026-11-30 spec §4）——确定性纯函数，无 IO。

三条判据同时满足才算确认：

===========  =========================================================  ==========
代号          条件                                                       阈值来源
===========  =========================================================  ==========
R1 价格        ``close > ma20`` 且最近 3 个交易日内至少一日 ``close < ma20``  语义：刚收复
R2 量能        ``amount >= 1.3 × mean(amount[-6:-1])``                  真实样本反推
R3 宽度        ``breadth_ratio >= 0.75``                                11-27 实测 0.97
===========  =========================================================  ==========

**缺失即不满足**：任何一条输入为 None，对应条件为 False 并记入 ``missing``，
不得用宽松默认放行（spec §4.2）。
"""
from __future__ import annotations

from aistock_agent.config import settings
from aistock_agent.schemas.rhythm_master import ProbeState, ReversalFacts

# 「刚收复」的容忍窗口：最近 N 个交易日内曾收在 ma20 下方
RECLAIM_WINDOW = 3
# 判定所需最少 K 线（ma20）
MIN_BARS = 20
# 成交额均值窗口（不含当日）
AMOUNT_WINDOW = 5


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def detect_reversal_confirmation(
    index_closes: list[float],
    amounts: list[float | None],
    breadth_ratio: float | None,
    *,
    version: str | None = None,
) -> ReversalFacts:
    """判定当日是否构成「放量收复 ma20」的反转确认。

    Args:
        index_closes: 指数收盘序列，升序，**末位为当日**（至少 20 根）。
        amounts: 成交额序列，与 ``index_closes`` 等长，允许 None（缺失即不满足 R2）。
        breadth_ratio: 全市场上涨占比 0-1，None 表示不可用。
        version: 阈值版本号，缺省取 ``settings.rhythm_reversal_threshold_version``。

    Returns:
        ``ReversalFacts``。所有输入不可用时仍返回完整模型（``confirmed=False``），
        保证「数据不可用」也是一个可统计样本。
    """
    version = version or settings.rhythm_reversal_threshold_version
    conditions = {"price": False, "volume": False, "breadth": False}
    missing: list[str] = []

    close = index_closes[-1] if index_closes else None
    ma20: float | None = None
    reclaimed_days_ago: int | None = None
    ma20_gap_pct: float | None = None
    day_pct: float | None = None

    if len(index_closes) >= 2 and index_closes[-2] > 0:
        day_pct = (index_closes[-1] / index_closes[-2] - 1.0) * 100.0

    if len(index_closes) < MIN_BARS:
        missing.append("index_closes")
    else:
        close = index_closes[-1]
        ma20 = _mean(index_closes[-MIN_BARS:])
        if ma20 and ma20 > 0:
            ma20_gap_pct = (close - ma20) / ma20 * 100.0
        # R1：当日站上 ma20，且最近 RECLAIM_WINDOW 日内至少一日收在 ma20 下方
        if ma20 is not None and close > ma20:
            for days_ago in range(1, RECLAIM_WINDOW + 1):
                end = len(index_closes) - days_ago
                if end < MIN_BARS:
                    break
                past_ma20 = _mean(index_closes[end - MIN_BARS:end])
                if past_ma20 is not None and index_closes[end - 1] < past_ma20:
                    reclaimed_days_ago = days_ago
                    break
        conditions["price"] = bool(
            ma20 is not None and close > ma20 and reclaimed_days_ago
        )

    # R2：成交额放大（近 5 日均，不含当日）
    amount_ratio: float | None = None
    if len(amounts) < AMOUNT_WINDOW + 1:
        missing.append("amount")
    else:
        today = amounts[-1]
        prior = amounts[-AMOUNT_WINDOW - 1:-1]
        if today is None or any(a is None for a in prior):
            missing.append("amount")
        else:
            base = _mean([float(a) for a in prior])  # type: ignore[arg-type]
            if base and base > 0:
                amount_ratio = float(today) / base
                conditions["volume"] = (
                    amount_ratio >= settings.rhythm_reversal_amount_ratio
                )

    # R3：宽度
    if breadth_ratio is None:
        missing.append("breadth_ratio")
    else:
        conditions["breadth"] = (
            breadth_ratio >= settings.rhythm_reversal_breadth_ratio
        )

    return ReversalFacts(
        confirmed=all(conditions.values()),
        close=close,
        ma20=round(ma20, 2) if ma20 is not None else None,
        ma20_gap_pct=round(ma20_gap_pct, 2) if ma20_gap_pct is not None else None,
        day_pct=round(day_pct, 2) if day_pct is not None else None,
        amount_ratio=round(amount_ratio, 2) if amount_ratio is not None else None,
        breadth_ratio=breadth_ratio,
        reclaimed_days_ago=reclaimed_days_ago,
        conditions=conditions,
        missing=missing,
        threshold_version=version,
    )


def settle_probe(
    prev: ProbeState,
    facts: ReversalFacts,
    close: float | None,
    ma20: float | None,
    *,
    gate_blocked: bool,
    target_date: str,
) -> ProbeState:
    """结算当日试探仓状态（spec §5.3 六步状态机）。

    **必须在定档之前调用**：档位只读本函数返回值，不得直接用 ``prev``，
    否则会出现「当晚 break_days 已到 2、状态已 exited，档位却仍按 active 给档」。

    Args:
        prev: 上一交易日的 probe 状态（无前卡用 ``ProbeState()``）。
        facts: 当日反转确认结果。
        close: 当日收盘；None 表示 K 线不可用。
        ma20: 当日 ma20；None 表示 K 线不足 20 根。
        gate_blocked: 硬闸门是否命中。**只影响新建**，不影响维持与退出——
            已持仓必须能在破位期正常累计 break_days 并退出，否则永远退不出去。
        target_date: 当日 YYYY-MM-DD，用于 entered_date / last_check_date。

    Returns:
        新 ``ProbeState``。均线不可用时已持仓原样返回（不因缺数据退出），
        未持仓不新建。
    """
    if close is None or ma20 is None:
        if prev.state == "active":
            return prev.model_copy(update={"last_check_date": target_date})
        return prev

    broke = close <= ma20

    if prev.state in ("none", "exited"):
        if facts.confirmed and not gate_blocked:
            return ProbeState(
                state="active",
                entered_date=target_date,
                break_days=0,
                last_check_date=target_date,
            )
        if prev.state == "none":
            return prev.model_copy(update={"last_check_date": target_date})
        return prev

    # state == "active"
    if not broke:
        return ProbeState(
            state="active",
            entered_date=prev.entered_date,
            break_days=0,
            last_check_date=target_date,
        )
    next_break = prev.break_days + 1
    if next_break >= 2:
        return ProbeState(
            state="exited",
            entered_date=prev.entered_date,
            break_days=0,
            last_check_date=target_date,
        )
    return ProbeState(
        state="active",
        entered_date=prev.entered_date,
        break_days=next_break,
        last_check_date=target_date,
    )
