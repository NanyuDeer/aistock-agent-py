"""tools/policy.py — C11 阶段 3：agent × 工具「精确授权」的硬门禁（policy gate）

设计依据：``docs/archive/2026-11/specs/2026-11-29-c11-tool-capability-tags-spec.md`` §9。

为什么是「精确工具名」而不是「能力类」授权：
    能力标签（C11 阶段 2）只做候选池。若按能力类授权，未来新增一个同样带 ``quote``
    标签的工具就会**自动**获得所有行情类 agent 的授权，等于悄悄扩大权限面，违反
    「默认拒绝」。故把「谁可以调什么工具」一次性写死成精确工具名白名单。

为什么默认拒绝（fail-closed）：
    无上下文、agent 未声明、工具未列出 —— 三种情况都拒绝。宁可让一个忘加白名单
    的工具失效（可观测：``tool_policy_denied`` warning + 固定拒绝文本），也不要
    让一个未授权的工具在被遗忘的情况下继续执行。

为什么需要「函数名 → 工具名」归一：
    ``safe_tool_call`` 包装的是 **Python 函数**，看到的是 ``func.__name__``；而
    ``@tool("xxx")`` 允许把工具名改成与函数名不同的字符串（如
    ``hot_burst_tools.py`` 的 ``get_hot_burst_report_history`` 重命名为
    ``get_hot_burst_history``）。不对齐就会拿函数名去查工具名白名单 → 永远查不到
    → 已授权组合被误拒。别名表是显式的，未来新增重命名工具必须同步补。

flag 关闭（``settings.tool_policy_gate_enabled`` 默认 False）时本模块零行为变化。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

import structlog

from aistock_agent.config import settings

logger = structlog.get_logger()

#: 固定拒绝文本（稳定不变，前端/测试可据此断言；ReAct 收到文本后继续，不中断图）
TOOL_POLICY_DENIED = "工具调用被拒绝：当前 agent 未被授权调用该工具（C11 权限门禁）"

#: agent → 允许调用的精确工具名集合（未列出即拒绝）
AGENT_TOOL_POLICY: dict[str, frozenset[str]] = {
    "morning_agent": frozenset(
        {"get_cls_news", "get_global_markets", "tavily_finance_search"}
    ),
    "midday_agent": frozenset(
        {"get_cls_news", "get_global_markets", "tavily_finance_search"}
    ),
    "stock_analyst": frozenset(
        {
            "get_quote",
            "get_capital_flow",
            "get_profit_forecast",
            "search_cls_news",
            "get_performance_report",
        }
    ),
    "event_analyst": frozenset(
        {
            "search_cls_news",
            "get_news_fulltext",
            "get_quote",
            "tavily_finance_search",
            "match_industry_by_keywords",
            "get_industry_chain",
        }
    ),
    "sector_analyst": frozenset(
        {
            "get_capital_flow",
            "get_leader_stocks",
            "get_wind_leaders",
            "predict_sector_trend",
        }
    ),
    "alert_news": frozenset({"search_cls_news", "tavily_finance_search"}),
    "alert_risk": frozenset({"get_quote", "get_capital_flow"}),
    "alert_graph": frozenset({"get_concepts", "get_graph_by_concept"}),
    "wind_leader_agent": frozenset({"get_wind_leaders"}),
    "trend_score_agent": frozenset(
        {"get_trend_score", "get_trend_score_detail", "get_trend_top_stocks"}
    ),
    "review_agent": frozenset(
        {"tavily_finance_search", "search_cls_news", "get_cls_news", "read_source"}
    ),
    "prediction_foresight": frozenset(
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
        }
    ),
    "general_agent": frozenset(
        {
            "get_quote",
            "get_performance_report",
            "get_latest_performance_reports",
            "tavily_finance_search",
        }
    ),
    "hot_burst_agent": frozenset({"get_hot_burst_history"}),
    "chat_skill_executor": frozenset(
        {
            "get_quote",
            "get_capital_flow",
            "search_cls_news",
            "get_leader_stocks",
            "get_global_markets",
            "tavily_finance_search",
            "match_industry_by_keywords",
        }
    ),
}

#: Python 函数名 → 工具名别名（仅登记「@tool(name) 重命名」造成的差异）
_FUNCTION_TO_TOOL_NAME: dict[str, str] = {
    "get_hot_burst_report_history": "get_hot_burst_history",
}

#: 当前执行中的 agent（由 ``tool_policy_scope`` 设置；默认 None → 拒绝）
_current_agent: ContextVar[str | None] = ContextVar(
    "aistock_tool_policy_agent", default=None
)


def resolve_tool_name(name: str) -> str:
    """把 Python 函数名归一为工具名（无别名时原样返回）。"""
    return _FUNCTION_TO_TOOL_NAME.get(name, name)


@contextmanager
def tool_policy_scope(agent: str) -> Iterator[None]:
    """在 ``with`` 块内把当前 agent 声明为 ``agent``，退出后复位。

    未在 :data:`AGENT_TOOL_POLICY` 声明的 agent 只打 warning、不抛异常 ——
    漏配白名单会让该 agent 的工具全部被拒（fail-closed），但不该因此让
    整个 graph 崩溃（warning 供可观测定位）。
    """
    token = _current_agent.set(agent)
    if settings.tool_policy_gate_enabled and agent not in AGENT_TOOL_POLICY:
        logger.warning("tool_policy_unknown_agent_scope", agent=agent)
    try:
        yield
    finally:
        _current_agent.reset(token)


def enforce_tool_policy(func_name: str) -> str | None:
    """执行前授权检查。

    Args:
        func_name: 工具被 ``safe_tool_call`` 包装时的 Python 函数名；动态工具
            传入自身的工具名（如 ``"read_source"``）。

    Returns:
        ``None`` 表示放行；否则返回固定拒绝文本 :data:`TOOL_POLICY_DENIED`。
        flag 关闭时恒返回 ``None``（零回归）。
    """
    if not settings.tool_policy_gate_enabled:
        return None

    agent = _current_agent.get()
    tool_name = resolve_tool_name(func_name)
    allowed = AGENT_TOOL_POLICY.get(agent) if agent else None
    if allowed is None or tool_name not in allowed:
        logger.warning("tool_policy_denied", agent=agent, tool=tool_name)
        return TOOL_POLICY_DENIED
    return None
