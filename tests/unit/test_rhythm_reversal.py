"""反转确认判定 + 试探仓状态机（2026-11-30 spec §4 / §5.3）。

样本全部来自生产真实数据（index_daily 上证，amount 单位千元换算亿元）。
"""

from aistock_agent.domain.rhythm.rhythm_reversal import detect_reversal_confirmation

# 真实收盘序列（2026-10-30 ~ 2026-11-30，升序，22 个），末位为 11-30
# 全部来自生产 index_daily
REAL_CLOSES = [
    3599.02, 3638.03, 3608.10, 3686.17, 3689.91, 3649.18, 3660.79, 3663.72,
    3680.64, 3655.83, 3634.35, 3602.57, 3584.58, 3587.83, 3577.62, 3533.79,
    3538.95, 3548.37, 3476.47, 3476.88, 3606.49, 3674.49,
]
# 成交额（亿元，与 REAL_CLOSES 等长）。索引 12 起（11-17 之后）为生产真实值；
# 索引 0-11（10-30 ~ 11-16）为占位值，**不参与任何断言**——断言只用 amounts[-6:-1]
# 与 amounts[-1]，即最近 6 位。
REAL_AMOUNTS = [
    7000.0, 6800.0, 6900.0, 7100.0, 7050.0, 6600.0, 6720.0, 6800.0,
    6850.0, 6700.0, 6650.0, 6800.0, 6905.15, 6502.32, 6369.09, 7025.74,
    7385.00, 7718.61, 6527.09, 6133.33, 9297.77, 10948.20,
]


def test_confirmed_on_2026_11_27():
    """11-27：+3.73%、成交 9298 亿（1.34 倍）、宽度 97%，三条全过。"""
    facts = detect_reversal_confirmation(
        REAL_CLOSES[:21], REAL_AMOUNTS[:21], 0.97,
    )
    assert facts.confirmed is True
    assert facts.conditions == {"price": True, "volume": True, "breadth": True}
    assert facts.amount_ratio is not None and 1.33 <= facts.amount_ratio <= 1.35
    assert facts.reclaimed_days_ago == 1


def test_confirmed_on_2026_11_30():
    """11-30：+1.89%、成交 10948 亿（1.48 倍），最近破位日是 11-26（2 日前）。

    核算：11-30 的 ma20 = mean(11-02~11-27) = 3605.01，
    11-26 的 ma20 = mean(10-30~11-26) = 3604.64，3476.88 < 3604.64 → days_ago=2。
    """
    facts = detect_reversal_confirmation(REAL_CLOSES, REAL_AMOUNTS, 0.80)
    assert facts.confirmed is True
    assert facts.reclaimed_days_ago == 2
    assert facts.amount_ratio is not None and 1.45 <= facts.amount_ratio <= 1.50


def test_not_confirmed_on_2026_11_26():
    """11-26：收盘仍在 ma20 下方，价格条件不过。"""
    facts = detect_reversal_confirmation(
        REAL_CLOSES[:20], REAL_AMOUNTS[:20], 0.32,
    )
    assert facts.confirmed is False
    assert facts.conditions["price"] is False


def test_not_confirmed_without_breadth():
    """宽度缺失不得当成满足（spec §4.2 数据不可用条款）。"""
    facts = detect_reversal_confirmation(REAL_CLOSES, REAL_AMOUNTS, None)
    assert facts.confirmed is False
    assert "breadth_ratio" in facts.missing


def test_not_confirmed_without_amounts():
    """成交额缺失不得当成满足。"""
    facts = detect_reversal_confirmation(REAL_CLOSES, [None] * len(REAL_CLOSES), 0.97)
    assert facts.confirmed is False
    assert "amount" in facts.missing


def test_reclaim_window_blocks_stale_crossover():
    """连续 4 日站在 ma20 上方 → 不算「刚收复」，价格条件不过。"""
    closes = [3000.0] * 16 + [3100.0] * 4
    amounts = [1000.0] * 10 + [2000.0] * 10
    facts = detect_reversal_confirmation(closes, amounts, 0.9)
    assert facts.conditions["price"] is False
    assert facts.confirmed is False
