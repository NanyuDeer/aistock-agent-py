"""L3 前瞻捕捉（§4.3/§4.8 → §5.7 迁出）：6 query 硬上限 + 12 次软上限 + 日期解析 + 负缓存。"""
from unittest.mock import AsyncMock

import pytest

from aistock_agent.domain.event import forward_event_sources as src
from aistock_agent.memory.cache.search_cache import SearchCache


@pytest.fixture
def cache() -> SearchCache:
    return SearchCache()


@pytest.fixture(autouse=True)
def _clean_l3_daily_count() -> None:
    """用例间就地清空软上限计数：换引用（`= {...}`）会击穿随机排序下的状态隔离。"""
    src._l3_daily_count.clear()
    yield
    src._l3_daily_count.clear()


@pytest.fixture
def mock_tavily(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    def fake_search(query, **kwargs):
        if "财经日历" in query:
            return {"results": [{"title": "下周财经日历：9月2日发布8月PMI", "content": "9月2日 9:30 发布 8月官方制造业PMI", "url": "https://x.example/1"}], "provider": "anysearch", "outcome": "ok"}
        return {"results": [], "provider": "anysearch", "outcome": "empty"}
    m = AsyncMock(side_effect=lambda q, **kw: fake_search(q, **kw))
    monkeypatch.setattr(src, "_run_search", m)
    return m


@pytest.mark.asyncio
async def test_collect_l3_forward_parses_date_and_upserts(mock_tavily: AsyncMock, cache: SearchCache, monkeypatch: pytest.MonkeyPatch) -> None:
    posted: list[dict] = []
    # 必须 patch 类方法：实例属性还原会在 node_api 单例上留下遮蔽类属性的实例属性（污染回放隔离）
    monkeypatch.setattr(type(src.node_api), "post_calendar_event", AsyncMock(side_effect=lambda b: posted.append(b) or {"id": 1, "upserted": True}))
    events = await src.collect_l3_forward("2026-08-28", cache)
    assert len(events) >= 1
    assert events[0]["source"] == "L3"
    assert posted and posted[0]["source"] == "L3"


@pytest.mark.asyncio
async def test_hard_limit_six_queries(cache: SearchCache, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(src, "_run_search", AsyncMock(side_effect=lambda q: calls.append(q) or {"results": [], "provider": "anysearch", "outcome": "empty"}))
    monkeypatch.setattr(type(src.node_api), "post_calendar_event", AsyncMock(return_value={"id": 1, "upserted": True}))
    await src.collect_l3_forward("2026-08-28", cache)
    assert len(src.L3_FORWARD_QUERIES) == 6
    assert len(calls) == 6  # 硬上限 6 条/日


@pytest.mark.asyncio
async def test_soft_limit_twelve_per_day(cache: SearchCache, monkeypatch: pytest.MonkeyPatch) -> None:
    """软上限 12 次/日（provider failover 重试不计入）：同日重复调用累计超 12 跳过后续。"""
    monkeypatch.setattr(src, "_run_search", AsyncMock(return_value={"results": [], "provider": "anysearch", "outcome": "empty"}))
    monkeypatch.setattr(type(src.node_api), "post_calendar_event", AsyncMock(return_value={"id": 1, "upserted": True}))
    src._l3_daily_count["2026-08-28"] = 12  # 就地填充（不清引用）；残留由 autouse fixture 清理
    # 同日已用满 12 → 直接跳过
    events = await src.collect_l3_forward("2026-08-28", cache)
    assert events == []


@pytest.mark.asyncio
async def test_cache_skip_second_call_same_day(cache: SearchCache, monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[str] = []
    monkeypatch.setattr(src, "_run_search", AsyncMock(side_effect=lambda q: called.append(q) or {"results": [], "provider": "anysearch", "outcome": "empty"}))
    monkeypatch.setattr(type(src.node_api), "post_calendar_event", AsyncMock(return_value={"id": 1, "upserted": True}))
    await src.collect_l3_forward("2026-08-28", cache)
    n1 = len(called)
    await src.collect_l3_forward("2026-08-28", cache)
    assert len(called) == n1  # 当日去重（成功记录）


@pytest.mark.asyncio
async def test_invalid_calendar_dates_dropped(cache: SearchCache, monkeypatch: pytest.MonkeyPatch) -> None:
    """日历合法性：13月45日/2月30日等非法日期 → hit 不入 events，无 post_calendar_event 调用。"""
    def fake_search(query, **kwargs):
        if "财经日历" in query:
            return {"results": [
                {"title": "下周财经日历", "content": "2026年13月45日 发布", "url": "https://x.example/1"},
                {"title": "下月数据", "content": "2月30日 9:30 发布", "url": "https://x.example/2"},
            ], "provider": "anysearch", "outcome": "ok"}
        return {"results": [], "provider": "anysearch", "outcome": "empty"}
    monkeypatch.setattr(src, "_run_search", AsyncMock(side_effect=lambda q, **kw: fake_search(q, **kw)))
    post = AsyncMock(return_value={"id": 1, "upserted": True})
    monkeypatch.setattr(type(src.node_api), "post_calendar_event", post)
    events = await src.collect_l3_forward("2026-08-28", cache)
    assert events == []
    post.assert_not_awaited()
