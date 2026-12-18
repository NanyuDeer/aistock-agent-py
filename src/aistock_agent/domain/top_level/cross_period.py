"""节点 15：跨期溯源（确定性，无 IO 的纯分类 + 可选历史读取适配）。

回答「今天的主因在过去 N 个交易日的溯源序列里意味着什么」：

- ``label``：``trend``（持续趋势）/ ``temporary``（暂时现象）/ ``unclear``（样本不足或当前主因缺失）；
- ``transition``：``continuing``（延续）/ ``new``（新出现）/ ``fading``（消退）/ ``unknown``；
- 缺口（``missing_dates``）与缺失数量显式披露，不静默丢掉缺失日；**不输出概率数字**。

确定性规则（``classify_cross_period``，已由单测锁定）：

1. 只取 ``history`` 中 ``date < current.date`` 的记录，按 ``date`` 升序排序后取最近
   ``window`` 条；``dates`` 为窗口内实际提供的日期（升序）；
2. 「有效历史样本」= ``attribution_status`` 为 ``confirmed`` / ``hypothesis`` 且
   ``primary_category`` 非空。不满足的日期记入 ``missing_dates``；缺失数（含窗口内未
   提供的日期）达到窗口一半（``missing * 2 >= window``）或有效样本数 < 2 → ``unclear`` / ``unknown``；
3. 当前 ``primary_category`` 为空 → ``unclear`` / ``unknown``（不猜测主因）；
4. 同主因类别（等于当前类别）在窗口出现 ≥3 次：
   - 方向一致（当前方向未知时不构成矛盾；历史已方向均为空视为一致）→ ``trend`` / ``continuing``；
   - 方向反复 → ``temporary`` / ``fading``；
5. 同类别不足 3 次：
   - 历史上另一个主因类别出现 ≥3 次（旧驱动曾主导）→ ``temporary`` / ``fading``；
   - 当前类别出现 0 次 → ``temporary`` / ``new``；
   - 出现 1 次或 2 次且方向反复（仅 2 次时）→ ``temporary`` / ``fading``；
   - 其余（1~2 次且方向一致）→ ``temporary`` / ``new``（未达持续门槛，按新出现处理）。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Direction = Literal["up", "down", "flat", "unknown"]
Transition = Literal["new", "continuing", "fading", "unknown"]
CrossPeriodLabel = Literal["trend", "temporary", "unclear"]

_VALID_STATUSES = frozenset({"confirmed", "hypothesis"})
_KNOWN_DIRECTIONS = frozenset({"up", "down", "flat"})
_REQUIRED_SAME_HITS = 3
_DIRECTION_MAP: dict[str, Direction] = {
    "bullish": "up",
    "bearish": "down",
    "neutral": "flat",
}


class CrossPeriodPoint(BaseModel):
    """单个交易日的跨期溯源观测（确定性投影，不读系统时间）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    date: str = Field(min_length=1)
    primary_category: str | None = None
    attribution_status: str | None = None
    direction: Direction | None = None
    magnitude: float | None = None


class CrossPeriodResult(BaseModel):
    """跨期溯源分类结果（label/transition + 窗口披露 + 中文理由）。"""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: CrossPeriodLabel
    transition: Transition
    window: int
    dates: list[str] = Field(default_factory=list)
    missing_dates: list[str] = Field(default_factory=list)
    reason: str = ""


def _clean(value: str | None) -> str:
    return (value or "").strip()


def _is_valid_point(point: CrossPeriodPoint) -> bool:
    return (
        point.attribution_status in _VALID_STATUSES
        and bool(_clean(point.primary_category))
    )


def classify_cross_period(
    current: CrossPeriodPoint,
    history: Sequence[CrossPeriodPoint],
    *,
    window: int = 5,
) -> CrossPeriodResult:
    """按 docstring 规则把当前主因与近 ``window`` 日历史序列比对（纯确定性）。"""
    effective_window = max(1, int(window))
    ordered = sorted(
        (point for point in history if point.date < current.date),
        key=lambda item: (item.date, _clean(item.primary_category), item.attribution_status or ""),
    )
    sample = ordered[-effective_window:]
    dates = [point.date for point in sample]
    valid = [point for point in sample if _is_valid_point(point)]
    valid_dates = {point.date for point in valid}
    missing_dates = [point.date for point in sample if point.date not in valid_dates]
    missing_count = (effective_window - len(sample)) + len(missing_dates)

    def _result(
        label: CrossPeriodLabel,
        transition: Transition,
        reason: str,
    ) -> CrossPeriodResult:
        return CrossPeriodResult(
            label=label,
            transition=transition,
            window=effective_window,
            dates=dates,
            missing_dates=missing_dates,
            reason=reason,
        )

    if len(valid) < 2 or missing_count * 2 >= effective_window:
        return _result(
            "unclear",
            "unknown",
            f"历史样本不足：窗口 {effective_window} 日内仅有 {len(valid)} 日有效归因，"
            f"缺失 {missing_count} 日，无法判断跨期趋势",
        )

    current_category = _clean(current.primary_category)
    if not current_category:
        return _result(
            "unclear",
            "unknown",
            "当前主因类别缺失，无法与历史窗口比对跨期趋势",
        )

    same = [p for p in valid if _clean(p.primary_category) == current_category]
    current_direction = (
        current.direction if current.direction in _KNOWN_DIRECTIONS else None
    )
    same_dirs = {p.direction for p in same if p.direction in _KNOWN_DIRECTIONS}
    consistent = current_direction is None or same_dirs <= {current_direction}

    if len(same) >= _REQUIRED_SAME_HITS:
        if consistent:
            return _result(
                "trend",
                "continuing",
                f"近 {effective_window} 个交易日有 {len(same)} 日同一主因类别"
                f"（{current_category}），方向一致，判定为持续趋势",
            )
        return _result(
            "temporary",
            "fading",
            f"近 {effective_window} 个交易日有 {len(same)} 日同一主因类别"
            f"（{current_category}），但方向反复，不能确认趋势，按暂时现象处理",
        )

    other_counts: dict[str, int] = {}
    for point in valid:
        category = _clean(point.primary_category)
        if category and category != current_category:
            other_counts[category] = other_counts.get(category, 0) + 1
    dominant_category: str | None = None
    dominant_count = 0
    if other_counts:
        dominant_category, dominant_count = sorted(
            other_counts.items(), key=lambda item: (-item[1], item[0])
        )[0]

    if dominant_category is not None and dominant_count >= _REQUIRED_SAME_HITS:
        return _result(
            "temporary",
            "fading",
            f"历史上主导主因类别（{dominant_category}）近 {effective_window} 日出现 "
            f"{dominant_count} 次，当前主因类别（{current_category}）未延续，"
            "按暂时现象处理且旧驱动正在消退",
        )
    if not same:
        return _result(
            "temporary",
            "new",
            f"当前主因类别（{current_category}）近 {effective_window} 个交易日未出现，"
            "按新出现现象处理",
        )
    if len(same) == 2 and not consistent:
        return _result(
            "temporary",
            "fading",
            f"当前主因类别（{current_category}）仅出现 {len(same)} 次且方向反复，"
            "按暂时现象处理",
        )
    return _result(
        "temporary",
        "new",
        f"当前主因类别（{current_category}）近 {effective_window} 个交易日仅出现 "
        f"{len(same)} 次，未达 3 次持续门槛，按暂时新出现处理",
    )


def _direction_from_pct(pct: float | None) -> Direction:
    if pct is None:
        return "unknown"
    if pct > 0:
        return "up"
    if pct < 0:
        return "down"
    return "flat"


def cross_period_point_for_trace(
    trace: object,
    snapshot: object,
    *,
    trade_date: str,
) -> CrossPeriodPoint:
    """把当日的 trace + 冻结快照投影为 ``CrossPeriodPoint``（确定性）。

    主因类别与历史摘要共用 ``_extract_driver_for_trace`` 口径（同一词表可比）；
    方向/幅度取上证涨跌幅（缺失保持 unknown/None，不伪造 0）。
    归因状态为 insufficient/not_applicable 时不输出主因类别（不编造主因）。
    """
    from aistock_agent.domain.attribution.attribution_chain import index_pct_from_snapshot
    from aistock_agent.domain.prediction.prediction_service import _extract_driver_for_trace

    dump_snapshot = getattr(snapshot, "model_dump", None)
    if callable(dump_snapshot):
        snapshot_dict = dump_snapshot(mode="json")
    else:  # pragma: no cover - 防御非 Pydantic 替身
        snapshot_dict = {}
    dump_trace = getattr(trace, "model_dump", None)
    if callable(dump_trace):
        trace_dict = dump_trace(mode="json")
    else:  # pragma: no cover - 防御非 Pydantic 替身
        trace_dict = {}
    pct = index_pct_from_snapshot(snapshot_dict if isinstance(snapshot_dict, dict) else {})
    status_value = getattr(trace, "attribution_status", None)
    if not isinstance(status_value, str):
        status_value = trace_dict.get("attribution_status") if isinstance(trace_dict, dict) else None
    status = status_value if isinstance(status_value, str) else None
    primary_category: str | None = None
    if status in _VALID_STATUSES:
        # 与历史摘要 driver 词表一致；失败时保守返回 None（不编造主因）
        try:
            driver = _extract_driver_for_trace(trace)
        except Exception:  # pragma: no cover - 防御历史提取异常
            driver = None
        primary_category = driver if isinstance(driver, str) and driver.strip() else None
    return CrossPeriodPoint(
        date=trade_date[:10],
        primary_category=primary_category,
        attribution_status=status,
        direction=_direction_from_pct(pct),
        magnitude=pct,
    )


async def gather_cross_period_for_review(
    *,
    current: CrossPeriodPoint,
    end_date: str,
    window: int = 5,
) -> CrossPeriodResult:
    """best-effort 读取历史溯源序列并分类（调用方负责超时/异常降级）。

    历史点的主因类别直接使用 ``DailyTraceSummary.driver_type``（与
    ``cross_period_point_for_trace`` 同一 ``_extract_driver_for_trace`` 口径）；
    读取缺失的日期合并进 ``missing_dates`` 显式披露。
    """
    from aistock_agent.domain.attribution.historical_trace_summary import (
        load_trace_history,
    )

    history = await load_trace_history(end_date=end_date, window=window)
    points = [
        CrossPeriodPoint(
            date=day.date,
            primary_category=day.driver_type,
            attribution_status=day.attribution_status,
            direction=_DIRECTION_MAP.get(day.direction or "", "unknown"),
            magnitude=day.magnitude,
        )
        for day in history.days
    ]
    result = classify_cross_period(current, points, window=window)
    merged_missing = sorted(set(result.missing_dates) | set(history.missing_dates))
    if merged_missing != result.missing_dates:
        result = result.model_copy(update={"missing_dates": merged_missing})
    return result


__all__ = [
    "CrossPeriodPoint",
    "CrossPeriodResult",
    "classify_cross_period",
    "cross_period_point_for_trace",
    "gather_cross_period_for_review",
]
