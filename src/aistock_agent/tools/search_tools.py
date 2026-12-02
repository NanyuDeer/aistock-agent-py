"""搜索工具 — Tavily 全网财经搜索

从 market_tools.py 迁移而来，market_tools 回归纯 yfinance 行情职责。
实际 API 调用委托给 services/tavily.py 的 TavilyService。
"""

import asyncio
from typing import Any, cast

from langchain_core.tools import tool

from aistock_agent.tools.base import safe_tool_call
from aistock_agent.tools.data.tavily import TavilyService


async def search_finance_news(
    query: str,
    *,
    end_date: str | None = None,
    filter_by_published_date: bool = False,
    max_results: int = 5,
    scope: str | None = None,
) -> dict[str, object]:
    """结构化财经新闻检索（工具层能力，``@tool`` 只是它的 LLM 外壳）。

    为什么不直接在工具里做：研究层（review 按需搜索）需要**结构化的
    published_at** 做严格 PIT 判定（published_at > as_of 不得入账），也需要
    把 as-of 上界下推到请求层；而交给 LLM 的工具只能返回字符串。故把能力下沉
    到这里，``tavily_finance_search`` 与 review 研究阶段共用同一份实现。

    Args:
        query: 搜索关键词
        end_date: as-of 上界（YYYY-MM-DD），下推给 provider 做服务端截断
        filter_by_published_date: 是否连「无发布时间」的结果一起丢弃（严格 PIT）
        max_results: 最大结果数
        scope: 检索范围（``domestic`` 国内 → anysearch 优先；``global`` 海外 →
            Tavily 优先）；None 保持配置链序。

    Returns:
        TavilyService.search 的返回 dict（results 每条含 published_at）
    """
    # failover 链是同步阻塞（最多 SEARCH_BUDGET_SECONDS），必须 to_thread 防阻塞事件循环。
    # 只在明确要求 as-of 窗口时才追加参数：其它调用方的请求形态保持逐字不变。
    extra: dict[str, Any] = {}
    if end_date is not None or filter_by_published_date:
        extra["end_date"] = end_date
        extra["filter_by_published_date"] = filter_by_published_date
    if scope is not None:
        extra["scope"] = scope
    return await asyncio.to_thread(
        TavilyService.search,
        query=query,
        topic="news",
        max_results=max_results,
        **extra,
    )


@tool
@safe_tool_call
async def tavily_finance_search(query: str, scope: str = "auto") -> str:
    """全网财经新闻搜索（多源自动路由：anysearch / doubao / Tavily）

    按内容类型选源能拿到更全的结果：
    - 国内政策/产业/板块/公告/A 股公司 → scope="domestic"（anysearch 优先，中文财经源更全）
    - 海外市场/美联储/汇率/大宗商品/地缘 → scope="global"（Tavily 优先，国际资讯更全）
    - 不确定或国内外混合 → scope="auto"（保持配置链序）

    Args:
        query: 搜索关键词，如"美联储利率决议"、"中国PMI数据"
        scope: 检索范围，"domestic" / "global" / "auto"
    """
    try:
        result = await search_finance_news(query, scope=None if scope == "auto" else scope)

        if not result.get("results"):
            return f"未找到关于「{query}」的相关新闻"

        lines = []
        # TavilyService.search 返回 dict[str, object]，cast 声明 results 为列表
        results = cast(list[dict[str, object]], result["results"])
        for item in results:
            title = item.get("title", "无标题")
            content = str(item.get("content", ""))[:200]
            url = item.get("url", "")
            published = item.get("published_at")
            # 发布时间进文本（A2）：模型与审计都能看出「这条是什么时候的」，
            # 不必再从标题/正文猜。
            stamp = f"[{published}] " if published else ""
            lines.append(f"- {stamp}{title}\n  {content}...\n  来源: {url}")
        return "\n".join(lines)
    except Exception as e:
        return f"Tavily 搜索失败: {e}"


# ── 自注册到 Tool Registry ──────────────────────────────────────────
from aistock_agent.tools.registry import register  # noqa: E402

register("morning", tavily_finance_search, capabilities=["news"])
register("event", tavily_finance_search)
register("alert_news", tavily_finance_search)
# advisor agent 复用
register("advisor", tavily_finance_search)
