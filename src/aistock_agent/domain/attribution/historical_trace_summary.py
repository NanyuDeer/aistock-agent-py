"""A3 跨期溯源：过去 N 个交易日「大盘溯源摘要」聚合（供给预见 agent 读历史）。

## 定位（北极星 §2.5 / §3.7）

预见 agent 需要回答「今天这个现象在过去 N 天的溯源序列里意味着什么」——是新的驱动、
持续中的驱动，还是正在消退。它不该被预塞一段历史文本（会挤占上下文、也无法按需），
而是通过工具 ``read_historical_market_traces`` **按需读取**本模块产出的结构化摘要。

## 数据来源（不臆造，只读归档）

- 每日一条：``node_api.list_analysis_reports("review", date)`` → 首份 completed 报告
  的 ``content.market_trace.trace``（取数口径见 ``attribution_feedback._report_with_trace``）；
- ``driver_type``：复用 ``prediction_service._extract_driver_for_trace``（与本模块
  ``_driver_type_for_date`` 完全同一口径，含「无主因 → 保守档」的回落规则）；
- ``driver_summary``：``trace.attribution_summary``（review 产出的一句话主因结论）
  → 缺失回退 ``content.display_report.summary``（同一归档内，不额外取数）；
- ``magnitude`` / ``direction``：当日上证涨跌幅，复用 ``attribution_chain.
  index_pct_from_snapshot``；缺数据保持 ``None``（**不伪造 0**，0 会被下游误读成「平盘」）。

「趋势 vs 暂时」的**判断不在这里做**——这里只给事实序列，判断交给 LLM（spec 决策 3）。

## 两个口径（已按业界主流 + 北极星定，改前先看论证）

1. **direction 只取涨跌符号，不设幅值带**：A 股「平盘」= 涨跌幅 0.00%（交易所/行情惯例）；
   业界把「涨的门槛」列为必须固定并显式的可变口径（涨跌家数统计的标准坑）。趋势/震荡识别
   里的阈值（ADX 20/25/40、ATR 倍数）是**惯例而非市场规律**，属判断层参数——放进取数层
   等于把模型参数伪装成事实，违反北极星 §3.7「不许用固定字段框死它的判断」。
2. **as-of 锚点 = 决策日（非交易日回退最近交易日），缺口显式披露**：PIT 纪律要求「只用
   决策时点已可得的数据 + 缺失可见」。故只读 ≤ 决策日的归档（无未来函数），当日尚未归档
   时进 ``missing_dates`` 而不是静默跳过或拿相邻日顶替——静默跳过会把「5 天里有 2 天缺」
   的缺口序列看成连续 3 天走势，模型会把缺口误读成趋势。

## 降级

单日缺失（无报告 / 未完成 / 无 trace）→ 记入 ``missing_dates``；读取异常 → 记 warning 后
继续其余日期（整体不可用则空列表）。均不抛错：历史读不到只降低「长远眼光」的成色，
不该阻断预见 agent。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

import structlog

from aistock_agent.domain.attribution.attribution_feedback import (
    _report_with_trace,
    _TraceView,
    window_dates,
)
from aistock_agent.tools.data.data_client import node_api

logger = structlog.get_logger()

TraceDirection = Literal["bullish", "bearish", "neutral"]


@dataclass(frozen=True)
class DailyTraceSummary:
    """单日大盘溯源摘要（只承载归档里已有的事实，不做推断）。"""

    date: str
    attribution_status: str | None
    driver_type: str | None
    driver_summary: str
    direction: TraceDirection | None
    magnitude: float | None
    confidence: str | None


def _direction_from_pct(pct: float | None) -> TraceDirection | None:
    """涨跌幅符号 → 方向（**事实标签**，不是判断）；缺数据 → None（不臆造 neutral）。

    为什么不设「忽略不计」的幅值带（如 |pct|<0.5% 记 neutral）：
    - A 股口径里「平盘」= 收盘价与昨收完全相同，即涨跌幅 0.00%（交易所/行情惯例）；
      「涨的门槛」（>0 还是 >1%）是业界公认可变口径，一旦引入就必须固定并显式说明，
      否则同一序列换个门槛就得出另一种结论（涨跌家数统计的标准坑）。
    - 主流趋势/震荡识别（ADX 20/25/40、ATR 倍数）里的阈值是**惯例而非市场规律**，
      且属"判断层参数"（ATR 只量化幅度、不指示方向）；把这类参数放进取数层，
      等于把模型参数伪装成事实，违反北极星 §3.7「不许用固定字段框死它的判断」。
    - 本层已给 ``magnitude``，判断方（LLM）可自行按当日波动幅度加权——它能在
      上下文里看到"跌 0.1%"与"跌 2.6%"的区别，无需我们替它决定边界。
    """
    if pct is None:
        return None
    if pct > 0:
        return "bullish"
    if pct < 0:
        return "bearish"
    return "neutral"


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _daily_summary(date_str: str, report: dict[str, object]) -> DailyTraceSummary:
    """单份归档报告 → 摘要（trace 缺失的调用方已过滤）。"""
    from aistock_agent.domain.attribution.attribution_chain import (
        index_pct_from_snapshot,  # noqa: PLC0415 —— 该模块经 agents 层回到 tools 包，
        # 顶层导入会与 tools/__init__ 形成循环；且与 driver 提取一样只在调用时需要
    )
    from aistock_agent.domain.prediction.prediction_service import (
        _extract_driver_for_trace,  # noqa: PLC0415 —— 与 driver 回读同一口径，函数内导入防环
    )

    content = report.get("content")
    content = content if isinstance(content, dict) else {}
    market_trace = content.get("market_trace")
    market_trace = market_trace if isinstance(market_trace, dict) else {}
    trace = market_trace.get("trace")
    trace = trace if isinstance(trace, dict) else {}
    snapshot = market_trace.get("snapshot")
    snapshot = snapshot if isinstance(snapshot, dict) else {}

    display = content.get("display_report")
    display_summary = _text(display.get("summary")) if isinstance(display, dict) else ""
    summary = _text(trace.get("attribution_summary")) or display_summary

    magnitude = index_pct_from_snapshot(snapshot)
    status = trace.get("attribution_status")
    confidence = trace.get("confidence")
    return DailyTraceSummary(
        date=date_str,
        attribution_status=status if isinstance(status, str) else None,
        driver_type=_extract_driver_for_trace(_TraceView(trace)),
        driver_summary=summary,
        direction=_direction_from_pct(magnitude),
        magnitude=magnitude,
        confidence=confidence if isinstance(confidence, str) else None,
    )


@dataclass(frozen=True)
class TraceHistory:
    """窗口读取结果（含缺口披露）。

    ``missing_dates`` 必须一路传到 LLM 可见的文本里：PIT 纪律要求「缺失可见」——
    静默跳过会让 5 天窗口里实际只剩 3 天的序列看起来像连续的 3 天走势，
    模型会把「缺口」误读成「趋势」（回测里对应"静默 ffill / 静默丢行"的经典失真）。
    """

    requested: int
    days: list[DailyTraceSummary]
    missing_dates: list[str]


async def load_trace_history(*, end_date: str, window: int) -> TraceHistory:
    """读过去 ``window`` 个交易日的溯源摘要，``days`` 按日期**升序**（oldest → newest）。

    升序是刻意的：摘要用途是「读序列看趋势」，与 ``window_dates`` 的降序窗口口径
    相反，故在此翻转；调用方拿到的第一项即窗口内最早的一天。

    as-of 纪律（PIT）：``end_date`` 是**决策日**，只读日期 ≤ 决策日的归档——不存在
    未来函数；非交易日由 ``window_dates`` 回退到最近交易日。当日归档尚未产出时，
    该日进 ``missing_dates``（如实披露，不静默丢、不用相邻日顶替）。

    单日读取失败/无归档 → 记入 ``missing_dates`` 并继续，不中断其余日期。
    """
    dates = window_dates(end_date, window)
    if not dates:
        return TraceHistory(requested=max(window, 0), days=[], missing_dates=[])
    days: list[DailyTraceSummary] = []
    missing_dates: list[str] = []
    for date_str in reversed(dates):  # window_dates 降序 → 翻转为时间正序
        try:
            reports = await node_api.list_analysis_reports("review", date_str)
        except Exception:  # noqa: BLE001 —— 历史读失败只降级，不阻断预见 agent
            logger.warning("historical_trace_read_failed", date=date_str, exc_info=True)
            missing_dates.append(date_str)
            continue
        # 摘要按「同一份报告」组装：summary / magnitude 必须与 driver 同源同日，
        # 不跨报告拼装（报告可能重复归档，取数顺序由 _report_with_trace 统一裁决）。
        report = _report_with_trace(reports)
        if report is None:
            missing_dates.append(date_str)
            continue
        days.append(_daily_summary(date_str, report))
    if missing_dates:
        logger.info(
            "historical_trace_partial",
            requested=len(dates),
            available=len(days),
            missing=missing_dates,
        )
    return TraceHistory(requested=len(dates), days=days, missing_dates=missing_dates)
