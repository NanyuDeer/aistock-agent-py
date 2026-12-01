"""搜索结果发布时间（provenance）落地测试 —— A2 限制 1 修复。

背景（spec §7.3）：原实现只能从任意文本正则猜日期，因为 provider 契约 `_Hit`
不带 published_date。主流做法（Tavily 官方 API / HINDCAST / Hermes BackSearch）
是**在请求层带 as-of 上界 + 让结果自带发布时间**，而不是事后猜。

本文件锁定三件事：
1. Tavily 请求能带 `end_date` / `filter_by_published_date`（服务端时间窗口）；
2. 结果把 `published_date` 解析成 `published_at`（带时区），供账本精确判定；
3. 不传新参数的既有调用**完全不变**（其它 worker 零回归）。
"""

from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from aistock_agent.config import settings


@pytest.fixture
def tavily_key(monkeypatch):
    monkeypatch.setattr(settings, "tavily_api_key", "test-key")
    return "test-key"


@pytest.fixture(autouse=True)
def _clear_key_pool_cache():
    """模块级 _KEY_POOL_CACHE 跨测试共享，逐测试清空保证隔离。"""
    from aistock_agent.tools.data import tavily as tv_mod

    tv_mod._KEY_POOL_CACHE.clear()
    yield
    tv_mod._KEY_POOL_CACHE.clear()


def _mock_client(results: list[dict[str, object]]) -> MagicMock:
    mock_instance = MagicMock()
    mock_instance.search.return_value = {"results": results}
    return mock_instance


@pytest.mark.asyncio
async def test_tavily_forwards_time_window_and_parses_published_date(tavily_key):
    """带 end_date/filter 时：请求参数透传 + published_date 解析成带时区时间。"""
    from aistock_agent.tools.data.tavily import TavilyService

    mock_instance = _mock_client(
        [
            {
                "title": "央行降准",
                "content": "央行宣布降准 0.5 个百分点",
                "url": "https://example.com/1",
                "published_date": "2026-07-17T09:30:00Z",
            },
            {
                "title": "无日期转载",
                "content": "某转载页",
                "url": "https://example.com/2",
                "published_date": None,
            },
        ]
    )

    with patch("aistock_agent.tools.data.tavily.TavilyClient", return_value=mock_instance):
        result = await __import__("asyncio").to_thread(
            TavilyService.search,
            query="央行降准",
            topic="news",
            max_results=5,
            end_date="2026-07-17",
            filter_by_published_date=True,
        )

    mock_instance.search.assert_called_once_with(
        query="央行降准",
        topic="news",
        max_results=5,
        include_published_date=True,
        end_date="2026-07-17",
        filter_by_published_date=True,
        # Tavily API 硬约束：days 与 end_date 互斥（同时给 → 400
        # "When days is set, start_date or end_date cannot be set"）。
        # SDK 默认 days=3 且总会写进请求体，故 PIT 通道必须显式清空。
        days=None,
    )
    items = result["results"]  # type: ignore[index]
    # 服务层对外是 JSON 安全的 ISO 字符串（研究层解析回 datetime 做精确判定）
    assert datetime.fromisoformat(items[0]["published_at"]) == datetime(
        2026, 7, 17, 9, 30, tzinfo=UTC
    )
    assert items[1]["published_at"] is None


@pytest.mark.asyncio
async def test_tavily_default_call_has_no_time_params(tavily_key):
    """不传新参数时请求与改造前逐字一致（其它 worker 零回归）。"""
    from aistock_agent.tools.data.tavily import TavilyService

    mock_instance = _mock_client([{"title": "t", "content": "c", "url": "u"}])

    with patch("aistock_agent.tools.data.tavily.TavilyClient", return_value=mock_instance):
        import asyncio

        await asyncio.to_thread(TavilyService.search, query="q", topic="news", max_results=5)

    mock_instance.search.assert_called_once_with(query="q", topic="news", max_results=5)


def test_parse_published_date_handles_rfc2822_and_date_only():
    """Tavily 的 published_date 可能是 RFC 2822 或纯日期，都要能解析。"""
    from aistock_agent.tools.data.tavily import _parse_published_date

    rfc = _parse_published_date("Fri, 17 Jul 2026 09:30:00 GMT")
    assert rfc is not None and rfc.year == 2026 and rfc.month == 7 and rfc.day == 17

    day_only = _parse_published_date("2026-07-17")
    assert day_only == datetime(2026, 7, 17, tzinfo=UTC)

    assert _parse_published_date(None) is None
    assert _parse_published_date("不是日期") is None


@pytest.mark.asyncio
async def test_search_finance_news_passes_pit_params(tavily_key):
    """结构化检索入口把 as-of 窗口透传给服务层（供 review 研究阶段直接调用）。"""
    from aistock_agent.tools import search_tools

    captured: dict[str, object] = {}

    def fake_search(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"results": [{"title": "t", "content": "c", "url": "u", "published_at": None}]}

    with patch.object(search_tools.TavilyService, "search", staticmethod(fake_search)):
        out = await search_tools.search_finance_news(
            "央行降准",
            end_date="2026-07-17",
            filter_by_published_date=True,
        )

    assert captured["end_date"] == "2026-07-17"
    assert captured["filter_by_published_date"] is True
    assert out["results"][0]["published_at"] is None  # type: ignore[index]


@pytest.mark.asyncio
async def test_search_finance_news_passes_scope(tavily_key):
    """scope 透传到服务层（研究链按国内/海外选择 provider 顺序）。"""
    from aistock_agent.tools import search_tools

    captured: dict[str, object] = {}

    def fake_search(**kwargs: object) -> dict[str, object]:
        captured.update(kwargs)
        return {"results": []}

    with patch.object(search_tools.TavilyService, "search", staticmethod(fake_search)):
        await search_tools.search_finance_news("美联储利率", scope="global")

    assert captured["scope"] == "global"


@pytest.mark.asyncio
async def test_tool_scope_auto_maps_to_none(tavily_key):
    """工具参数 scope="auto" → 不指定范围（保持配置链序）。"""
    from aistock_agent.tools.search_tools import tavily_finance_search

    captured: dict[str, object] = {}

    async def fake_search(query: str, *, scope: str | None = None, **kwargs: object):
        captured["scope"] = scope
        return {"results": []}

    with patch("aistock_agent.tools.search_tools.search_finance_news", side_effect=fake_search):
        await tavily_finance_search.ainvoke({"query": "央行降准", "scope": "auto"})

    assert captured["scope"] is None


@pytest.mark.asyncio
async def test_tool_text_includes_published_date(tavily_key):
    """工具文本带上发布时间，模型与审计都能看到「这条是什么时候的」。"""
    from aistock_agent.tools.search_tools import tavily_finance_search

    mock_result = {
        "results": [
            {
                "title": "央行降准",
                "content": "降准 0.5 个百分点",
                "url": "https://example.com/1",
                "published_at": datetime(2026, 7, 17, 9, 30, tzinfo=UTC),
            }
        ]
    }

    with patch("aistock_agent.tools.search_tools.TavilyService.search", return_value=mock_result):
        text = await tavily_finance_search.ainvoke({"query": "央行降准"})

    assert "2026-07-17" in text
    assert "央行降准" in text


# ============================================================================
# 能力感知路由（A2 限制 2）：不具备发布时间能力的 provider 不参与带窗口的检索
# ============================================================================


class _FakeProvider:
    """最小 provider 桩：记录被调用情况。"""

    def __init__(self, name: str, *, supports: bool, hits: list[object] | None = None):
        self.name = name
        self.supports_publish_time = supports
        self.calls: list[str] = []
        self._hits = hits or []

    def search(self, query, *, topic, max_results, api_key, **kwargs):  # noqa: ARG002
        from aistock_agent.tools.data.search_service import SearchResult

        self.calls.append(query)
        return SearchResult(provider=self.name, hits=self._hits, outcome="ok")  # type: ignore[arg-type]


def test_search_query_skips_provider_without_publish_time_capability():
    """带 as-of 窗口时：无 PIT 能力的 provider 被跳过并留痕，不假装成功。"""
    from aistock_agent.common.key_pool import KeyPool
    from aistock_agent.tools.data.search_service import search_query

    no_pit = _FakeProvider("doubao", supports=False)
    pit = _FakeProvider("tavily", supports=True)
    keys = {"doubao": KeyPool(["b"]), "tavily": KeyPool(["a"])}

    result = search_query(
        "政策",
        providers=[no_pit, pit],  # type: ignore[list-item]
        keys=keys,
        end_date="2026-07-17",
        filter_by_published_date=True,
    )

    assert no_pit.calls == []  # 未被调用（不浪费一次调用换不可用证据）
    assert pit.calls == ["政策"]
    assert result.provider == "tavily"
    assert ("doubao", "skipped_no_publish_time_capability") in result.provider_errors


def test_search_query_without_window_keeps_original_order():
    """不带窗口时能力不参与筛选：仍按配置顺序走（零回归）。"""
    from aistock_agent.common.key_pool import KeyPool
    from aistock_agent.tools.data.search_service import search_query

    no_pit = _FakeProvider("doubao", supports=False)
    pit = _FakeProvider("tavily", supports=True)
    keys = {"doubao": KeyPool(["b"]), "tavily": KeyPool(["a"])}

    result = search_query("政策", providers=[no_pit, pit], keys=keys)  # type: ignore[list-item]

    assert no_pit.calls == ["政策"]
    assert pit.calls == []
    assert result.provider == "doubao"


@pytest.mark.asyncio
async def test_tavily_pit_falls_back_to_anysearch_with_publish_time(tavily_key, monkeypatch):
    """Tavily 失败时，PIT 检索必须落到 anysearch 并带回可入账的 published_at。

    2026-12-01：实测 anysearch 结果 content 末尾带 ``date: ...`` 元数据；provider
    解析后声明 PIT 能力——研究循环不再因 Tavily 单点故障而 0 检索。
    """
    import asyncio

    from aistock_agent.tools.data.tavily import TavilyService

    monkeypatch.setattr(settings, "anysearch_api_key", "as-key")
    monkeypatch.setattr(settings, "anysearch_api_keys", "")
    monkeypatch.setattr(settings, "search_enabled_providers", "tavily,anysearch")

    tavily_client = MagicMock()
    tavily_client.search.side_effect = RuntimeError("tavily down")
    with (
        patch("aistock_agent.tools.data.tavily.TavilyClient", return_value=tavily_client),
        patch("aistock_agent.tools.data.search_providers.httpx.Client") as as_client,
    ):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "data": {
                "results": [
                    {
                        "title": "央行降准",
                        "snippet": "央行宣布降准 0.5 个百分点",
                        "content": "央行宣布降准 0.5 个百分点 date: Nov 30, 2026",
                        "url": "https://example.com/1",
                    }
                ]
            }
        }
        as_client.return_value.__enter__.return_value.post.return_value = resp
        result = await asyncio.to_thread(
            TavilyService.search,
            query="央行降准",
            topic="news",
            max_results=5,
            end_date="2026-11-30",
            filter_by_published_date=True,
        )

    assert result["provider"] == "anysearch"
    items = result["results"]  # type: ignore[index]
    assert items[0]["published_at"] == "2026-11-30T23:59:59+08:00"
