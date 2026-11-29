"""逐 worker 新旧工具集严格相等 — C11 阶段 2

能力筛选是新增维度：worker 同时声明 category 与 capabilities，取交集。
本文件用「旧 category 全集字面量」作为对照，断言逐 worker 的新旧集合严格相等，
防止能力标签漏打或错打导致某个 worker 悄悄少拿工具。

注意：断言必须是集合相等（不是子集）。测试进程里其他测试会向 registry 注册
临时 category，但不影响这里断言的真实 category 集合。
"""

import pytest

from aistock_agent.agents.workers import (
    alert,
    event,
    midday,
    morning,
    sector,
    stock,
    trend_score,
    wind_leader,
)
from aistock_agent.tools.registry import CAPABILITIES, get_tools

# (worker 名, category, 声明能力, 旧 category 全集)
WORKER_TOOL_CASES: list[tuple[str, str, tuple[str, ...], set[str]]] = [
    (
        "morning",
        "morning",
        morning.TOOL_CAPABILITIES,
        {"get_cls_news", "get_global_markets", "tavily_finance_search"},
    ),
    (
        "midday",
        "morning",
        midday.TOOL_CAPABILITIES,
        {"get_cls_news", "get_global_markets", "tavily_finance_search"},
    ),
    (
        "stock",
        "stock",
        stock.TOOL_CAPABILITIES,
        {
            "get_quote",
            "get_capital_flow",
            "get_profit_forecast",
            "search_cls_news",
            "get_performance_report",
        },
    ),
    (
        "event",
        "event",
        event.TOOL_CAPABILITIES,
        {
            "search_cls_news",
            "get_news_fulltext",
            "get_quote",
            "tavily_finance_search",
            "match_industry_by_keywords",
            "get_industry_chain",
        },
    ),
    (
        "sector",
        "sector",
        sector.TOOL_CAPABILITIES,
        {
            "get_capital_flow",
            "get_leader_stocks",
            "get_wind_leaders",
            "predict_sector_trend",
        },
    ),
    (
        "wind_leader",
        "wind_leader",
        wind_leader.TOOL_CAPABILITIES,
        {"get_wind_leaders"},
    ),
    (
        "trend_score",
        "trend_score",
        trend_score.TOOL_CAPABILITIES,
        {"get_trend_score", "get_trend_score_detail", "get_trend_top_stocks"},
    ),
    (
        "alert.news",
        "alert_news",
        alert.NEWS_TOOL_CAPABILITIES,
        {"search_cls_news", "tavily_finance_search"},
    ),
    (
        "alert.risk",
        "alert_risk",
        alert.RISK_TOOL_CAPABILITIES,
        {"get_quote", "get_capital_flow"},
    ),
    (
        "alert.graph",
        "alert_graph",
        alert.GRAPH_TOOL_CAPABILITIES,
        {"get_concepts", "get_graph_by_concept"},
    ),
]

# 非 worker 常量，但需验证 category 标签完整：显式能力声明对照旧全集
CATEGORY_COVERAGE_CASES: list[tuple[str, tuple[str, ...], set[str]]] = [
    (
        "general",
        ("indicator", "relation", "fundamental", "monitor"),
        {
            "get_hot_burst",
            "get_hot_burst_history",
            "get_concepts",
            "get_graph_by_concept",
            "get_performance_report",
            "get_latest_performance_reports",
            "get_trend_score",
            "get_trend_top_stocks",
            "get_stock_monitor",
            "get_alert_history",
        },
    ),
    (
        "advisor",
        ("indicator", "news", "quote", "fundamental"),
        {
            "get_hot_burst",
            "get_hot_burst_history",
            "get_cls_news",
            "search_cls_news",
            "read_historical_market_traces",
            "get_leader_stocks",
            "tavily_finance_search",
            "get_global_markets",
            "get_quote",
            "get_capital_flow",
            "get_profit_forecast",
        },
    ),
]


@pytest.mark.parametrize(
    ("worker", "category", "declared", "expected_old_set"),
    WORKER_TOOL_CASES,
    ids=[case[0] for case in WORKER_TOOL_CASES],
)
def test_worker_capabilities_match_old_category_set(
    worker: str,
    category: str,
    declared: tuple[str, ...],
    expected_old_set: set[str],
) -> None:
    """worker 声明能力后筛出的工具集，必须与旧 category 全集严格相等"""
    # 声明非空且全部合法，否则「能力筛选」等价于关闭
    assert declared, f"{worker} 必须声明非空能力"
    assert set(declared) <= CAPABILITIES, f"{worker} 声明了非法能力: {declared}"

    actual = {t.name for t in get_tools(category, capabilities=declared)}
    assert actual == expected_old_set, (
        f"{worker} 能力筛选结果与旧集不一致: "
        f"缺少 {expected_old_set - actual}，多出 {actual - expected_old_set}"
    )


@pytest.mark.parametrize(
    ("category", "declared", "expected_old_set"),
    CATEGORY_COVERAGE_CASES,
    ids=[case[0] for case in CATEGORY_COVERAGE_CASES],
)
def test_category_capabilities_cover_full_set(
    category: str,
    declared: tuple[str, ...],
    expected_old_set: set[str],
) -> None:
    """按显式能力筛选必须覆盖该 category 全集（验证标签无遗漏）"""
    actual = {t.name for t in get_tools(category, capabilities=declared)}
    assert actual == expected_old_set, (
        f"{category} 能力覆盖不全: 缺少 {expected_old_set - actual}，多出 {actual - expected_old_set}"
    )
