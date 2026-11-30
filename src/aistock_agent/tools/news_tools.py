"""新闻工具 — 通过 Node.js /internal/* API + Tavily 获取财经新闻

时间口径（A2 时间边界）：上游 ``time`` / ``ctime`` 字段形态不统一（api 侧既有
10 位 epoch 秒、也有毫秒写法，也可能是 ``YYYY-MM-DD HH:MM:SS``），故统一在
:func:`normalize_news_time` 归一，由 :func:`news_items` 产出带 ``published_at``
的结构化结果，供研究层做严格 PIT 判定——下游不再解析格式化文本猜时间。
"""

import re
from datetime import datetime, time
from zoneinfo import ZoneInfo

from langchain_core.tools import tool

from aistock_agent.tools.base import safe_tool_call
from aistock_agent.tools.data.data_client import node_api

_SHANGHAI = ZoneInfo("Asia/Shanghai")
# 纯日期：YYYY-MM-DD / YYYY-M-D（斜杠已在调用处归一成连字符）
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{1,2}-\d{1,2}$")


def normalize_news_time(value: object) -> datetime | None:
    """把上游时间字段归一成带时区的 ``datetime``，无法判定返回 None。

    支持：epoch（数字 / 纯数字字符串，<1e11 视为秒，否则毫秒）、ISO 8601（含 Z）、
    ``YYYY-MM-DD HH:MM[:SS]``（斜杠分隔亦可）、纯日期。

    纯日期 → 当日 **23:59:59**：只知道到「天」时按当日结束取 knowledge time
    （宁可判晚不判早，与前视偏差防护口径一致）。

    缺年份的写法（如 ``07-17 09:30``）返回 None——无法判定就不入账，由上层
    按严格 PIT 丢弃并计入 ``excluded_undated``，不猜年份。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return _from_epoch(float(value))
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.isdigit():
        return _from_epoch(float(text))
    # 纯日期要**先于** ISO 分支判断：fromisoformat("2026-07-16") 会成功并给出
    # 当日 00:00，而 PIT 口径要求按当日结束（精度不足取上界）。
    normalized = text.replace("/", "-").replace("T", " ")
    if _DATE_ONLY_RE.match(normalized):
        try:
            date_only = datetime.strptime(normalized, "%Y-%m-%d")
        except ValueError:
            return None
        return datetime.combine(date_only.date(), time(23, 59, 59), tzinfo=_SHANGHAI)
    try:
        parsed_iso = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed_iso = None
    if parsed_iso is not None:
        return parsed_iso if parsed_iso.tzinfo else parsed_iso.replace(tzinfo=_SHANGHAI)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(normalized, fmt)
        except ValueError:
            continue
        if fmt == "%Y-%m-%d":
            return datetime.combine(parsed.date(), time(23, 59, 59), tzinfo=_SHANGHAI)
        return parsed.replace(tzinfo=_SHANGHAI)
    return None


def _from_epoch(value: float) -> datetime | None:
    if value <= 0:
        return None
    seconds = value / 1000 if value > 1e11 else value  # >1e11 视为毫秒
    try:
        return datetime.fromtimestamp(seconds, tz=_SHANGHAI)
    except (OverflowError, OSError, ValueError):
        return None


def news_items(data: dict[str, object]) -> list[dict[str, object]]:
    """把 node 侧新闻返回归一成 ``{title, content, url, published_at, raw_time}``。

    与 Tavily 的结构化返回同形（``results`` 的每一项），研究层只用一套
    ``_items_from_structured`` 即可处理所有检索源。
    """
    raw = data.get("items", data.get("news", []))
    if not isinstance(raw, list):
        return []
    items: list[dict[str, object]] = []
    for entry in raw[:10]:
        if not isinstance(entry, dict):
            continue
        published = normalize_news_time(
            entry.get("time") or entry.get("ctime") or entry.get("publish_time")
        )
        items.append(
            {
                "title": str(entry.get("title") or "无标题"),
                "content": str(entry.get("brief", entry.get("content", ""))),
                "url": entry.get("url") or None,
                "published_at": published.isoformat() if published else None,
                # 文本格式化沿用上游原样时间，不改既有展示
                "raw_time": str(entry.get("time", entry.get("ctime", ""))),
            }
        )
    return items


async def search_stock_news(symbol: str) -> dict[str, object]:
    """个股新闻的结构化检索（带 published_at），供严格 PIT 入账。"""
    data = await node_api.get(f"/internal/news/search/{symbol}")
    return {"results": news_items(data or {})}


async def latest_news(limit: int = 10) -> dict[str, object]:
    """最新快讯的结构化检索（带 published_at），供严格 PIT 入账。"""
    data = await node_api.get(f"/internal/news/latest?limit={limit}")
    return {"results": news_items(data or {})}


@tool
@safe_tool_call
async def search_cls_news(symbol: str) -> str:
    """搜索财联社个股相关新闻

    Args:
        symbol: 6位股票代码，如 600519
    """
    data = await node_api.get(f"/internal/news/search/{symbol}")
    if not data:
        return f"未找到股票 {symbol} 的相关新闻"
    return _format_news_list(data)


@tool
@safe_tool_call
async def get_news_fulltext(news_id: str) -> str:
    """获取财联社新闻全文

    Args:
        news_id: 新闻ID
    """
    data = await node_api.get(f"/internal/news/fulltext/{news_id}")
    if not data:
        return f"未找到新闻 {news_id} 的全文"
    title = data.get("title", "无标题")
    content = data.get("content", "")
    return f"【{title}】\n{content}"


@tool
@safe_tool_call
async def get_cls_news(limit: int = 10) -> str:
    """获取财联社最新快讯（晨报用）

    Args:
        limit: 返回条数，默认10
    """
    data = await node_api.get(f"/internal/news/latest?limit={limit}")
    if not data:
        return "暂无财联社快讯"
    return _format_news_list(data)


def _format_news_list(data: dict[str, object]) -> str:
    """格式化新闻列表（展示层；入账走结构化通道 ``news_items``）。"""
    items = news_items(data)
    if not items:
        return "暂无相关新闻"
    lines: list[str] = []
    for item in items:
        brief = str(item["content"])[:100]
        lines.append(f"- [{item['raw_time']}] {item['title']}\n  {brief}...")
    return "\n".join(lines)


# ── 自注册到 Tool Registry ──────────────────────────────────────────
from aistock_agent.tools.registry import register  # noqa: E402

register("morning", get_cls_news, capabilities=["news"])
register("stock", search_cls_news, capabilities=["news"])
register("event", search_cls_news)
register("event", get_news_fulltext, capabilities=["news"])
register("alert", search_cls_news)
register("alert_news", search_cls_news)
# advisor agent 复用
register("advisor", get_cls_news)
register("advisor", search_cls_news)
