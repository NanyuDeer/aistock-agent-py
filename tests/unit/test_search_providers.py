"""非 Tavily 搜索引擎 Provider 测试 — mock httpx.Client（只测 Doubao/AnySearch）。

这些 provider 走 httpx，不依赖 TavilyClient，因此与 tavily 无关。
"""

from datetime import datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

from aistock_agent.tools.data.search_providers import AnySearchProvider, DoubaoProvider

_SHANGHAI = ZoneInfo("Asia/Shanghai")


def test_doubao_provider_parses_global_documents():
    with patch("aistock_agent.tools.data.search_providers.httpx.Client") as m:
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "ResponseMetadata": {"RequestId": "x"},
            "Result": {
                "Documents": [
                    {
                        "Title": "豆包头条",
                        "Url": "https://doubao.example/a",
                        "Snippet": [{"Type": "text", "Text": "一段摘要文本"}],
                    },
                ]
            },
        }
        m.return_value.__enter__.return_value.post.return_value = resp
        prov = DoubaoProvider()
        r = prov.search("q", topic="news", max_results=5, api_key="k")
    assert r.hits[0].title == "豆包头条"
    assert r.hits[0].content == "一段摘要文本"
    assert r.hits[0].url == "https://doubao.example/a"
    assert r.provider == "doubao"


def test_anysearch_provider_parses_results():
    with patch("aistock_agent.tools.data.search_providers.httpx.Client") as m:
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "results": [
                {"title": "A股头条", "snippet": "一段结构化摘要", "url": "http://as.example/a"},
            ]
        }
        m.return_value.__enter__.return_value.post.return_value = resp
        prov = AnySearchProvider()
        r = prov.search("q", topic="news", max_results=5, api_key="k")
    assert r.hits[0].title == "A股头条"
    assert r.hits[0].content == "一段结构化摘要"
    assert r.hits[0].url == "http://as.example/a"
    assert r.provider == "anysearch"


def test_anysearch_provider_parses_real_api_double_wrapped():
    """真实 AnySearch API 返回 {code,message,data:{results:[...]}} 双层结构。

    旧实现只取顶层 results，把 data 字典当 list 遍历其键名（"results" 字符串）
    导致 hits 恒空 → 搜索链路静默空结果。回归测试锁定真实结构解析。
    """
    with patch("aistock_agent.tools.data.search_providers.httpx.Client") as m:
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "code": 0,
            "message": "success",
            "request_id": "req-1",
            "data": {
                "results": [
                    {
                        "title": "澜起科技A股收跌17.6%",
                        "snippet": "港股盘中一度跌超20%，一天蒸发五百多",
                        "url": "https://xueqiu.com/S/SH688008",
                    },
                ]
            },
        }
        m.return_value.__enter__.return_value.post.return_value = resp
        prov = AnySearchProvider()
        r = prov.search("q", topic="news", max_results=5, api_key="k")
    assert len(r.hits) == 1
    assert r.hits[0].title == "澜起科技A股收跌17.6%"
    assert r.hits[0].content == "港股盘中一度跌超20%，一天蒸发五百多"
    assert r.hits[0].url == "https://xueqiu.com/S/SH688008"
    assert r.provider == "anysearch"


# ============================================================================
# 发布时间（PIT）：AnySearch 在 content 末尾附 ``date: ...`` 元数据
# ============================================================================


def test_anysearch_provider_parses_absolute_publish_date():
    """``date: Oct 12, 2026`` → 上海当日上界 23:59:59。

    为什么取当日上界：元数据只到天，严格 PIT 必须按该粒度上界判定，
    否则等于假装「当天 00:00 就拿得到」，收盘后发布的稿件会被误放行。
    """
    with patch("aistock_agent.tools.data.search_providers.httpx.Client") as m:
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "code": 0,
            "data": {
                "results": [
                    {
                        "title": "算力硬件股调整",
                        "snippet": "算力硬件股调整，金安国纪等跌停",
                        "content": "算力硬件股调整，金安国纪等跌停…… date: Oct 12, 2026",
                        "url": "https://m.21jingji.com/article/20261012/herald/x.html",
                    },
                ]
            },
        }
        m.return_value.__enter__.return_value.post.return_value = resp
        r = AnySearchProvider().search("q", topic="news", max_results=5, api_key="k")

    # 正文仍用 snippet（省 token），发布时间从完整 content 解析
    assert r.hits[0].content == "算力硬件股调整，金安国纪等跌停"
    assert r.hits[0].published_at == datetime(2026, 10, 12, 23, 59, 59, tzinfo=_SHANGHAI)


def test_parse_anysearch_relative_publish_date():
    """``date: 5 days ago`` → now-5d（相对时间按调用时刻换算）。"""
    from aistock_agent.tools.data.search_providers import _parse_anysearch_published_at

    now = datetime(2026, 12, 1, 12, 0, tzinfo=_SHANGHAI)
    got = _parse_anysearch_published_at("正文 date: 5 days ago", now=now)
    assert got == datetime(2026, 11, 26, 12, 0, tzinfo=_SHANGHAI)


def test_anysearch_without_date_metadata_returns_none():
    """没有 date 元数据 → published_at=None（由严格 PIT 账本剔除，不猜正文日期）。"""
    with patch("aistock_agent.tools.data.search_providers.httpx.Client") as m:
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "data": {
                "results": [
                    {
                        "title": "无日期",
                        "snippet": "一段摘要",
                        "content": "一段摘要",
                        "url": "http://x",
                    }
                ]
            }
        }
        m.return_value.__enter__.return_value.post.return_value = resp
        r = AnySearchProvider().search("q", topic="news", max_results=5, api_key="k")

    assert r.hits[0].published_at is None


def test_anysearch_declares_publish_time_capability():
    """能力声明：研究循环的 PIT 路由据此不再跳过 anysearch。"""
    assert AnySearchProvider.supports_publish_time is True
