"""Tool Registry 测试 — 工具注册中心

验证 registry 三种使用模式：
- get_tools("category") 按 category 返回工具集
- get_tools() 不传参数返回全部工具（去重）
- 直接 import 具体工具名
- register(expose=False) 控制 /skills 接口暴露

注意：自动注册机制下工具顺序由模块导入顺序决定，
测试使用集合断言（set）而非列表断言，避免顺序依赖。
"""

import pytest

from aistock_agent.tools.registry import (
    CAPABILITIES,
    get_all_tools,
    get_exposed_skills,
    get_tool_capabilities,
    get_tools,
    register,
)


def test_get_tools_by_category_morning():
    """get_tools('morning') 返回晨报工具集"""
    tools = get_tools("morning")
    tool_names = {t.name for t in tools}
    assert "tavily_finance_search" in tool_names
    assert "get_global_markets" in tool_names
    assert "get_cls_news" in tool_names


def test_get_tools_by_category_stock():
    """get_tools('stock') 返回个股分析工具集"""
    tools = get_tools("stock")
    tool_names = {t.name for t in tools}
    assert "get_quote" in tool_names
    assert "get_capital_flow" in tool_names
    assert "get_profit_forecast" in tool_names
    assert "search_cls_news" in tool_names


def test_get_tools_by_category_sector():
    """get_tools('sector') 返回板块分析工具集"""
    tools = get_tools("sector")
    tool_names = {t.name for t in tools}
    assert "get_leader_stocks" in tool_names
    assert "get_capital_flow" in tool_names


def test_get_tools_by_category_event():
    """get_tools('event') 返回事件传导链分析工具集

    event agent 工具集：search_cls_news, get_news_fulltext, get_quote, tavily_finance_search
    """
    tools = get_tools("event")
    tool_names = {t.name for t in tools}
    assert "search_cls_news" in tool_names
    assert "get_news_fulltext" in tool_names
    assert "get_quote" in tool_names
    assert "tavily_finance_search" in tool_names


def test_get_tools_unknown_category_returns_empty():
    """get_tools 传未知 category 返回空列表"""
    tools = get_tools("nonexistent")
    assert tools == []


def test_get_tools_no_category_returns_all():
    """get_tools() 不传参数返回全部工具（去重）"""
    tools = get_tools()
    tool_names = [t.name for t in tools]
    # get_capital_flow 在 stock 和 sector 都注册了，去重后只出现一次
    assert tool_names.count("get_capital_flow") == 1
    assert len(tools) >= 7  # 至少7个唯一工具


def test_get_all_tools_deduplicated():
    """get_all_tools 返回去重后的全部工具"""
    tools = get_all_tools()
    tool_names = [t.name for t in tools]
    # 确认没有重复
    assert len(tool_names) == len(set(tool_names))


def test_get_tools_iterate_category_empty():
    """get_tools('iterate') 返回空列表（迭代 agent 无工具）"""
    tools = get_tools("iterate")
    assert tools == []


def test_get_exposed_skills_deduplicated():
    """get_exposed_skills 返回按注册顺序去重的工具"""
    exposed = get_exposed_skills()
    names = [t.name for t in exposed]
    assert len(names) == len(set(names))


def test_get_exposed_skills_excludes_non_exposed():
    """register(expose=False) 的工具不出现在 get_exposed_skills 中"""
    from langchain_core.tools import tool as tool_decorator

    @tool_decorator
    def _internal_tool_for_test() -> str:
        """内部测试工具，不应暴露给 /skills"""
        return "internal"

    # 注册到一个临时 category，不暴露；补合法能力标签，避免污染全量断言
    register(
        "__test_internal",
        _internal_tool_for_test,
        capabilities=["quote"],
        expose=False,
    )

    exposed_names = {t.name for t in get_exposed_skills()}
    assert "_internal_tool_for_test" not in exposed_names

    # 但 get_tools 能拿到
    tools = get_tools("__test_internal")
    assert len(tools) == 1


def test_get_tools_returns_same_object_references():
    """get_tools 返回的工具对象与直接 import 的是同一引用

    registry 必须复用工具模块中的同一对象，而非副本。
    """
    from aistock_agent.tools.market_tools import get_global_markets
    from aistock_agent.tools.news_tools import get_cls_news, get_news_fulltext, search_cls_news
    from aistock_agent.tools.search_tools import tavily_finance_search
    from aistock_agent.tools.stock_tools import get_capital_flow, get_profit_forecast, get_quote

    morning_tools = get_tools("morning")
    morning_refs = {id(t) for t in morning_tools}
    assert id(tavily_finance_search) in morning_refs
    assert id(get_global_markets) in morning_refs
    assert id(get_cls_news) in morning_refs

    stock_tools = get_tools("stock")
    stock_refs = {id(t) for t in stock_tools}
    assert id(get_quote) in stock_refs
    assert id(get_capital_flow) in stock_refs
    assert id(get_profit_forecast) in stock_refs
    assert id(search_cls_news) in stock_refs

    sector_tools = get_tools("sector")
    sector_refs = {id(t) for t in sector_tools}
    from aistock_agent.tools.sector_tools import get_leader_stocks
    assert id(get_leader_stocks) in sector_refs
    assert id(get_capital_flow) in sector_refs

    event_tools = get_tools("event")
    event_refs = {id(t) for t in event_tools}
    assert id(search_cls_news) in event_refs
    assert id(get_news_fulltext) in event_refs
    assert id(get_quote) in event_refs
    assert id(tavily_finance_search) in event_refs


# ---------------------------------------------------------------------------
# C11 阶段 1：能力标签元数据
# ---------------------------------------------------------------------------


def test_tool_capabilities_spot_check():
    """抽查关键工具的能力标签登记"""
    assert get_tool_capabilities("get_quote") == ("quote",)
    assert get_tool_capabilities("search_cls_news") == ("news",)
    assert get_tool_capabilities("predict_sector_trend") == ("indicator",)
    assert get_tool_capabilities("get_concepts") == ("relation",)
    assert get_tool_capabilities("get_performance_report") == ("fundamental",)
    assert get_tool_capabilities("get_alert_history") == ("monitor",)


def test_all_tools_have_valid_capabilities():
    """全量断言：每个工具都有非空能力标签，且都在受控词表内

    该测试放在本文件新增用例的最前面，先于注册测试专用工具的用例执行，
    避免临时工具未打标签污染全量结果。
    """
    tools = get_all_tools()
    assert tools
    for tool in tools:
        caps = get_tool_capabilities(tool)
        assert caps, f"{tool.name} 缺少能力标签"
        assert set(caps) <= CAPABILITIES, f"{tool.name} 含有非法标签: {caps}"


def test_register_without_capabilities_backward_compatible():
    """不传 capabilities 时，旧调用零破坏，能力标签为空元组"""
    from langchain_core.tools import tool as tool_decorator

    @tool_decorator
    def _legacy_tool_for_test() -> str:
        """旧调用兼容测试工具"""
        return "legacy"

    register("__test_legacy", _legacy_tool_for_test)

    assert _legacy_tool_for_test in get_tools("__test_legacy")
    assert get_tool_capabilities(_legacy_tool_for_test) == ()


def test_register_invalid_capability_raises():
    """非法能力标签必须抛 ValueError"""
    from langchain_core.tools import tool as tool_decorator

    @tool_decorator
    def _bad_capability_tool() -> str:
        """非法标签测试工具"""
        return "bad"

    with pytest.raises(ValueError):
        register("__test_bad", _bad_capability_tool, capabilities=["unknown"])


def test_capability_drift_raises():
    """同一工具第二次声明不同能力集合必须抛 ValueError；不传则保持原登记"""
    from langchain_core.tools import tool as tool_decorator

    @tool_decorator
    def _drift_tool_for_test() -> str:
        """能力漂移测试工具"""
        return "drift"

    register("__test_drift_a", _drift_tool_for_test, capabilities=["quote"])

    with pytest.raises(ValueError):
        register("__test_drift_b", _drift_tool_for_test, capabilities=["news"])

    # 第二次不传 capabilities → 不抛错且标签保持首次登记
    register("__test_drift_c", _drift_tool_for_test)
    assert get_tool_capabilities(_drift_tool_for_test) == ("quote",)


# ---------------------------------------------------------------------------
# C11 阶段 2：按能力维度筛选 get_tools
# ---------------------------------------------------------------------------


def test_get_tools_filter_by_capabilities_news():
    """get_tools(capabilities=['news']) 恰好返回全部 news 能力工具"""
    tools = get_tools(capabilities=["news"])
    assert {t.name for t in tools} == {
        "get_cls_news",
        "search_cls_news",
        "get_news_fulltext",
        "tavily_finance_search",
    }


def test_get_tools_filter_preserves_category_set():
    """morning 声明 news+quote 后，筛选结果与旧 category 全集逐字相等"""
    filtered = get_tools("morning", capabilities=["news", "quote"])
    assert {t.name for t in filtered} == {t.name for t in get_tools("morning")}
    assert len(filtered) == 3


def test_get_tools_empty_capabilities_returns_empty():
    """显式声明零能力 → 取不到任何工具（fail-closed）"""
    assert get_tools("morning", capabilities=[]) == []
    assert get_tools(capabilities=[]) == []


def test_get_tools_invalid_capability_raises():
    """声明非法能力标签必须抛 ValueError，且消息包含非法值"""
    with pytest.raises(ValueError, match="unknown"):
        get_tools(capabilities=["unknown"])


def test_get_tools_unknown_category_with_capabilities_returns_empty():
    """未知 category 即使声明合法能力也返回空列表"""
    assert get_tools("nonexistent", capabilities=["news"]) == []
