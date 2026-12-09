"""新闻证据 PIT 接线收口（S13/F2）—— 时间三分离与来源状态。

覆盖任务书五条验收：

1. 财联社合法盘中新闻能够进入快照（telegraph / latest 两条直采路径）；
2. 盘后首次公开的新闻被排除；
3. 缺发布时间的新闻被排除；
4. 截止后抓取的事件库记录被排除（真实 ``scrape_at`` > 快照时刻）；
5. 事件库非空但无合格证据时，来源状态准确（降级直采 + 状态不谎报 available）;
6. 搜索时间精度不足时正确降级（日粒度哨兵 / provider 语义）；
7. full 与 quick 两条真实调用路径一致。

时间三分离（本批的口径）：

- ``published_at``：市场首次公开时间——只有它决定「行情启动前是否已知」；
- ``captured_at``：系统获得该证据的时间（事件库用真实 ``scrape_at``），只决定
  「有没有进本次冻结快照」；
- ``slot.captured_at``（快照截止）：冻结时刻，晚于它拿到的证据不得进入本次快照。
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.domain.attribution.market_trace_snapshot import (
    _normalize_search_facts,
    build_market_trace_snapshot,
    build_quick_snapshot,
    node_api,
)
from aistock_agent.schemas.market_trace import SourceRecord
from tests.unit.test_market_trace_snapshot import (
    COMPLETE_CLOSE,
    GLOBAL_FACT,
    _quick_payload,
)

TRADE_DATE = "2026-07-19"


def _cls_item(title: str, *, time: str | None = None, timestamp: int | None = None) -> dict:
    item: dict[str, object] = {
        "title": title,
        "brief": f"{title} 正文",
        "url": f"https://www.cls.cn/detail/{abs(hash(title)) % 10000}",
    }
    if time is not None:
        item["time"] = time
    if timestamp is not None:
        item["timestamp"] = timestamp
    return item


def _service_patches(mocker, *, close_data: dict, telegraph: object, latest: object, searches=()):
    """打桩 Node 与检索；telegraph/latest 传入对象则直接返回，传异常则抛出。"""

    async def fake_get(path: str, **_kwargs):
        if "/internal/news/telegraph" in path:
            if isinstance(telegraph, Exception):
                raise telegraph
            return telegraph
        if "/internal/news/latest" in path:
            if isinstance(latest, Exception):
                raise latest
            return latest
        if "/internal/market/close-snapshot" in path:
            return close_data
        return None

    mocker.patch.object(node_api, "get", AsyncMock(side_effect=fake_get))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[GLOBAL_FACT]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.extract_morning_forecast",
        AsyncMock(return_value=None),
    )
    mocker.patch(
        "aistock_agent.domain.event.event_store.load_event_scrape",
        new=AsyncMock(return_value=[]),
    )
    fixed = list(searches) or [{"results": []}, {"results": []}]
    calls = {"n": 0}

    def fake_search(*_args, **_kwargs):
        index = calls["n"]
        calls["n"] += 1
        # 定向搜索可能再调一次：用空结果兜底（避免 StopIteration 卡住线程池）
        return fixed[index] if index < len(fixed) else {"results": []}

    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        side_effect=fake_search,
    )


# ---------------- 1) 财联社盘中新闻进入快照 ----------------

def test_cls_telegraph_item_enters_snapshot_with_published_at() -> None:
    """telegraph 条目带 timestamp（unix 秒）→ published_at 落库且可进快照。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import _normalize_news_facts

    sources: dict[str, SourceRecord] = {}
    item = _cls_item("央行降准", time="2025-07-19 08:00:00", timestamp=1752892800)
    status = _normalize_news_facts(
        {"items": [item]},
        sources,
        [],
        captured_at=datetime(2026, 7, 19, 7, 30, tzinfo=UTC),
        source_kind="telegraph",
    )
    assert status.state == "available"
    record = sources["NEWS_001"]
    # timestamp 是 unix 秒：published_at 按它换算（优先于 time 字符串）
    assert record.published_at == datetime.fromtimestamp(
        1752892800, ZoneInfo("Asia/Shanghai")
    )


def test_cls_latest_item_uses_time_field() -> None:
    """latest 条目只有 time（YYYY-MM-DD HH:mm:ss，上海时区）→ 同样映射。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import _normalize_news_facts

    sources: dict[str, SourceRecord] = {}
    _normalize_news_facts(
        {"items": [{"title": "快讯", "content": "正文", "time": "2026-07-19 10:15:00"}]},
        sources,
        [],
        captured_at=datetime(2026, 7, 19, 7, 30, tzinfo=UTC),
        source_kind="latest",
    )
    assert sources["NEWS_001"].published_at == datetime.fromisoformat(
        "2026-07-19T10:15:00+08:00"
    )


@pytest.mark.asyncio
async def test_full_build_keeps_intraday_cls_news(mocker) -> None:
    """full 路径：盘中财联社新闻进快照并参与归因（收盘前公开）。"""
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph={
            "date": TRADE_DATE,
            "items": [_cls_item("央行降准", time="2026-07-19 10:00:00")],
            "total": 1,
            "degraded": False,
        },
        latest={},
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    assert snapshot.sources["NEWS_001"].published_at == datetime.fromisoformat(
        "2026-07-19T10:00:00+08:00"
    )
    assert "NEWS_001" not in snapshot.time_excluded_sources
    assert snapshot.collection_status["cls_news"].state == "available"


@pytest.mark.asyncio
async def test_quick_build_keeps_intraday_cls_news(mocker) -> None:
    """quick 路径与 full 同口径（同一条财联社新闻同样进快照）。"""
    mocker.patch.object(node_api, "get_quick_snapshot", AsyncMock(return_value=_quick_payload()))

    async def fake_get(path: str, **_kwargs):
        if "/internal/news/telegraph" in path:
            return {
                "date": "2026-07-30",
                "items": [_cls_item("盘中快讯", time="2026-07-30 10:30:00")],
                "total": 1,
                "degraded": False,
            }
        return None

    mocker.patch.object(node_api, "get", AsyncMock(side_effect=fake_get))
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.collect_global_market_facts",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.extract_morning_forecast",
        AsyncMock(return_value=None),
    )
    mocker.patch(
        "aistock_agent.domain.event.event_store.load_event_scrape",
        new=AsyncMock(return_value=[]),
    )
    mocker.patch(
        "aistock_agent.domain.attribution.market_trace_snapshot.TavilyService.search",
        side_effect=lambda *_a, **_k: {"results": []},
    )

    snapshot = await build_quick_snapshot("2026-07-30")

    assert snapshot.sources["NEWS_001"].published_at == datetime.fromisoformat(
        "2026-07-30T10:30:00+08:00"
    )
    assert "NEWS_001" not in snapshot.time_excluded_sources


# ---------------- 2) 盘后新闻被排除 ----------------

@pytest.mark.asyncio
async def test_after_close_cls_news_is_excluded(mocker) -> None:
    """20:00 才公开的新闻不能解释当日盘中行情 → 排除并写明原因。"""
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph={
            "date": TRADE_DATE,
            "items": [_cls_item("盘后发布会", time="2026-07-19 20:00:00")],
            "total": 1,
            "degraded": False,
        },
        latest={},
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    assert "NEWS_001" not in snapshot.sources
    assert "NEWS_001" in snapshot.time_excluded_sources
    assert any("首次公开时间晚于行情启动" in note for note in snapshot.time_exclusion_notes)
    # 唯一一条被排除 → 来源状态不得继续报 available
    assert snapshot.collection_status["cls_news"].state == "degraded"
    assert snapshot.collection_status["cls_news"].reason == "all_items_excluded_by_time"


# ---------------- 3) 缺发布时间的新闻被排除 ----------------

def test_cls_item_without_time_is_skipped_at_normalization() -> None:
    """财联社条目没有 time/timestamp/ctime → 归一化阶段就跳过（连来源都不建）。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import _normalize_news_facts

    sources: dict[str, SourceRecord] = {}
    status = _normalize_news_facts(
        {"items": [{"title": "无时间快讯", "brief": "正文"}]},
        sources,
        [],
        captured_at=datetime(2026, 7, 19, 7, 30, tzinfo=UTC),
        source_kind="telegraph",
    )
    assert sources == {}
    # 条目在、但没有任何可用时间 → 不算 empty，而是「不可用于因果」并写明缺时间
    assert status.state == "invalid_for_causality"
    assert status.reason == "items_missing_publish_time"


def test_cls_item_with_date_only_time_has_no_published_at() -> None:
    """日粒度的财联社时间（只有日期）不进 published_at → 严格归因里被排除。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import _normalize_news_facts

    sources: dict[str, SourceRecord] = {}
    _normalize_news_facts(
        {"items": [{"title": "只有日期", "brief": "正文", "time": "2026-07-19"}]},
        sources,
        [],
        captured_at=datetime(2026, 7, 19, 7, 30, tzinfo=UTC),
        source_kind="telegraph",
    )
    assert sources["NEWS_001"].published_at is None


# ---------------- 4) 截止后抓取的事件库记录被排除 ----------------

@pytest.mark.asyncio
async def test_event_scraped_after_snapshot_cutoff_is_excluded(mocker) -> None:
    """真实 scrape_at 晚于快照时刻 → 该记录没进本次冻结快照，排除并说明原因。"""
    late_scraped = [
        {
            "event_id": "2026-07-19-0123456789abcdef",
            "title": "未来才被抓到的事件",
            "summary": "scrape_at 在快照之后",
            "url": "https://www.cls.cn/detail/1",
            "impact_score": 5,
            "direction": "positive",
            "involved_keywords": [],
            "source": "cls",
            "source_level": "C",
            "content_hash": "hash",
            # 2099 年才被抓到：晚于任何真实快照时刻
            "scrape_at": "2099-01-01 09:00:00",
            "score_date": "2026-07-19",
            "payload": {"ctime": "2026-07-19 09:30:00"},
        }
    ]
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph={"date": TRADE_DATE, "items": [], "total": 0, "degraded": False},
        latest={},
    )
    mocker.patch(
        "aistock_agent.domain.event.event_store.load_event_scrape",
        new=AsyncMock(return_value=late_scraped),
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    assert "EVENT_2026-07-19-01234567" not in snapshot.sources
    assert "EVENT_2026-07-19-01234567" in snapshot.time_excluded_sources
    assert any("抓取时间晚于快照" in note for note in snapshot.time_exclusion_notes)


# ---------------- 5) 事件库非空但无合格证据 → 降级直采 + 状态准确 ----------------

@pytest.mark.asyncio
async def test_event_store_all_excluded_falls_back_to_direct_and_reports_status(mocker) -> None:
    """事件库非空、但严格准入后一条不剩 → 用直采补齐，且来源状态如实反映直采。"""
    no_time_events = [
        {
            "event_id": "2026-07-19-0123456789abcdef",
            "title": "缺发布时间的事件",
            "summary": "payload 没有任何时间字段",
            "url": "https://www.cls.cn/detail/1",
            "impact_score": 5,
            "direction": "positive",
            "involved_keywords": [],
            "source": "cls",
            "source_level": "C",
            "content_hash": "hash",
            "scrape_at": "2026-07-19 07:00:00",
            "score_date": "2026-07-19",
            "payload": {"symbol": ""},
        }
    ]
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph={
            "date": TRADE_DATE,
            "items": [_cls_item("直采盘中快讯", time="2026-07-19 11:00:00")],
            "total": 1,
            "degraded": False,
        },
        latest={},
    )
    mocker.patch(
        "aistock_agent.domain.event.event_store.load_event_scrape",
        new=AsyncMock(return_value=no_time_events),
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    # 事件库证据排除、直采证据保留
    assert "EVENT_2026-07-19-01234567" in snapshot.time_excluded_sources
    assert snapshot.sources["NEWS_001"].title == "直采盘中快讯"
    assert snapshot.sources["NEWS_001"].published_at is not None
    # 状态反映实际使用的直采链路，而不是事件库
    assert snapshot.collection_status["cls_news"].provider == "cls"
    assert snapshot.collection_status["cls_news"].state == "available"


@pytest.mark.asyncio
async def test_event_store_all_excluded_and_direct_unavailable_reports_degraded(mocker) -> None:
    """事件库全被排除且直采也不可用 → cls_news 必须 degraded，不能报 available。"""
    no_time_events = [
        {
            "event_id": "2026-07-19-0123456789abcdef",
            "title": "缺发布时间的事件",
            "summary": "payload 没有任何时间字段",
            "url": "https://www.cls.cn/detail/1",
            "impact_score": 5,
            "direction": "positive",
            "involved_keywords": [],
            "source": "cls",
            "source_level": "C",
            "content_hash": "hash",
            "scrape_at": "2026-07-19 07:00:00",
            "score_date": "2026-07-19",
            "payload": {"symbol": ""},
        }
    ]
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph=RuntimeError("telegraph down"),
        latest=RuntimeError("latest down"),
    )
    mocker.patch(
        "aistock_agent.domain.event.event_store.load_event_scrape",
        new=AsyncMock(return_value=no_time_events),
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    status = snapshot.collection_status["cls_news"]
    assert status.state == "degraded"
    assert status.reason == "event_store_all_excluded_and_direct_unavailable"
    assert any("直采也不可用" in note for note in snapshot.time_exclusion_notes)


# ---------------- 6) 搜索时间精度不足 → 降级 ----------------

def _search_status(
    items: list[dict],
    *,
    provider: str = "anysearch",
    captured_at: datetime | None = None,
) -> dict[str, SourceRecord]:
    sources: dict[str, SourceRecord] = {}
    _normalize_search_facts(
        {"results": items, "provider": provider},
        {"results": []},
        sources,
        [],
        captured_at=captured_at or datetime(2026, 7, 19, 7, 30, tzinfo=UTC),
        trade_date=datetime(2026, 7, 19, tzinfo=UTC),
    )
    return sources


def test_search_published_at_is_not_admitted_until_precision_available() -> None:
    """检索结果照旧入 sources（保留检索能力），但 published_at 一律为空。

    共享服务只给一个 published_at，不区分「页面绝对时间 / 日期补 23:59:59 /
    相对时间换算」，因此本轮收紧：任何检索结果都不进严格归因。
    """
    sources = _search_status(
        [
            {
                "title": "具体时刻",
                "content": "正文",
                "url": "https://example.com/a",
                "published_at": "2026-07-19T10:20:00+08:00",
            }
        ]
    )
    # 检索能力保留：证据照样在
    assert "SEARCH_001" in sources
    assert sources["SEARCH_001"].source_id == "SEARCH_001"
    # 但发布时间不可证 → 不进严格归因
    assert sources["SEARCH_001"].published_at is None


def test_anysearch_day_precision_sentinel_is_rejected() -> None:
    """共享服务把「只知道到天」补成 23:59:59——那是日粒度哨兵，不是发布时刻。"""
    sources = _search_status(
        [
            {
                "title": "只有日期",
                "content": "正文",
                "url": "https://example.com/b",
                "published_at": "2026-07-19T23:59:59+08:00",
            }
        ],
        # 把捕获时刻放到当日 23:59:59 之后，确保测的是精度闸门而不是未来数据防呆
        captured_at=datetime(2026, 7, 19, 16, 30, tzinfo=UTC),
    )
    assert sources["SEARCH_001"].published_at is None


def test_tavily_published_at_is_rejected_by_provider_semantics() -> None:
    """tavily 的发布时间是「发布/最后更新的最佳估计」→ 不当首次公开时间。"""
    sources = _search_status(
        [
            {
                "title": "tavily 结果",
                "content": "正文",
                "url": "https://example.com/c",
                "published_at": "2026-07-19T10:20:00+08:00",
            }
        ],
        provider="tavily",
    )
    assert sources["SEARCH_001"].published_at is None


def test_legacy_published_date_key_is_ignored() -> None:
    """旧键 published_date 不再读取：既不进 published_at，也不当 occurred_at。"""
    sources = _search_status(
        [
            {
                "title": "旧键结果",
                "content": "正文",
                "url": "https://example.com/d",
                "published_date": "2026-07-19T09:00:00+08:00",
            }
        ],
        provider="anysearch",
    )
    assert sources["SEARCH_001"].published_at is None
    # 没有新键 → occurred_at 兜底为捕获时刻（不是旧键的时间）
    assert sources["SEARCH_001"].occurred_at == datetime(2026, 7, 19, 7, 30, tzinfo=UTC)


def test_targeted_search_uses_same_strict_rule() -> None:
    from aistock_agent.domain.attribution.market_trace_snapshot import (
        _normalize_targeted_search_facts,
    )

    sources: dict[str, SourceRecord] = {}
    _normalize_targeted_search_facts(
        [
            (
                "2026-07-19 存储芯片 板块 下跌 原因",
                {
                    "results": [
                        {
                            "title": "具体时刻",
                            "content": "正文",
                            "url": "https://example.com/e",
                            "published_at": "2026-07-19T13:05:00+08:00",
                        },
                        {
                            "title": "日粒度哨兵",
                            "content": "正文",
                            "url": "https://example.com/f",
                            "published_at": "2026-07-19T23:59:59+08:00",
                        },
                    ],
                    "provider": "anysearch",
                },
            )
        ],
        sources,
        datetime(2026, 7, 19, 7, 30, tzinfo=UTC),
        datetime(2026, 7, 19, tzinfo=UTC),
    )
    # 两条都保留（检索能力不降），但都不进严格归因（精度不可证）
    assert set(sources) == {"SEARCH_S01", "SEARCH_S02"}
    assert sources["SEARCH_S01"].published_at is None
    assert sources["SEARCH_S02"].published_at is None


# ---------------- 状态与缺口一致性 ----------------

@pytest.mark.asyncio
async def test_degraded_status_adds_missing_field(mocker) -> None:
    """来源被降级时同时计入 missing_fields：状态与缺口不能互相矛盾。"""
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph={
            "date": TRADE_DATE,
            "items": [_cls_item("盘后发布会", time="2026-07-19 20:00:00")],
            "total": 1,
            "degraded": False,
        },
        latest={},
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    assert snapshot.collection_status["cls_news"].state == "degraded"
    assert "cls_news" in snapshot.missing_fields


@pytest.mark.asyncio
async def test_successful_fallback_clears_cls_news_missing(mocker) -> None:
    """事件库阶段写了 cls_news 缺失、直采补齐后必须撤掉，否则快照自相矛盾。"""
    no_url_events = [
        {
            "event_id": "2026-07-19-0123456789abcdef",
            "title": "无 URL 事件",
            "summary": "缺 URL 且缺时间",
            "url": "",
            "impact_score": 5,
            "direction": "positive",
            "involved_keywords": [],
            "source": "cls",
            "source_level": "C",
            "content_hash": "hash",
            "scrape_at": "2026-07-19 07:00:00",
            "score_date": "2026-07-19",
            "payload": {"symbol": ""},
        }
    ]
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph={
            "date": TRADE_DATE,
            "items": [_cls_item("直采盘中快讯", time="2026-07-19 11:00:00")],
            "total": 1,
            "degraded": False,
        },
        latest={},
    )
    mocker.patch(
        "aistock_agent.domain.event.event_store.load_event_scrape",
        new=AsyncMock(return_value=no_url_events),
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    assert snapshot.collection_status["cls_news"].state == "available"
    assert "cls_news" not in snapshot.missing_fields


# ---------------- 检索证据：保留能力、记录准入原因（2026-12-09 收口） ----------------

@pytest.mark.asyncio
async def test_search_evidence_kept_but_excluded_with_reason(mocker) -> None:
    """检索结果保留在快照里，但不进严格归因，且原因可审计。"""
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph={"date": TRADE_DATE, "items": [], "total": 0, "degraded": False},
        latest={},
        searches=[
            {
                "results": [
                    {
                        "title": "检索到的政策新闻",
                        "content": "正文",
                        "url": "https://example.com/policy",
                        # 即便是「具体时刻」也不认：精度不可证
                        "published_at": "2026-07-19T10:20:00+08:00",
                    }
                ],
                "provider": "anysearch",
                "outcome": "ok",
            }
        ],
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    # 检索能力保留：结果仍被解析出来（随后按时间准入排除）
    assert "SEARCH_001" in snapshot.time_excluded_sources
    assert "SEARCH_001" not in snapshot.sources
    # 原因可审计：汇总 note + 来源状态
    assert any(
        "published_at_precision_unverified" in note for note in snapshot.time_exclusion_notes
    )
    status = snapshot.collection_status["tavily_domestic_policy"]
    assert status.state == "degraded"
    assert status.reason == "published_at_precision_unverified"
    assert "tavily_domestic_policy" in snapshot.missing_fields


def test_search_adapter_returns_none_for_every_provider() -> None:
    """适配器对任何 provider 都不给发布时刻（含任何「具体时刻」的输入）。"""
    from aistock_agent.domain.attribution.market_trace_snapshot import _search_published_at

    item = {"published_at": "2026-07-19T10:20:00+08:00"}
    for provider in ("anysearch", "tavily", "doubao"):
        assert _search_published_at(item, provider) is None


# ---------------- cls_news 缺口：只有真正拿到合格证据才清除 ----------------

def _event_without_time() -> dict:
    return {
        "event_id": "2026-07-19-0123456789abcdef",
        "title": "缺发布时间的事件",
        "summary": "payload 没有任何时间字段",
        "url": "https://www.cls.cn/detail/1",
        "impact_score": 5,
        "direction": "positive",
        "involved_keywords": [],
        "source": "cls",
        "source_level": "C",
        "content_hash": "hash",
        "scrape_at": "2026-07-19 07:00:00",
        "score_date": "2026-07-19",
        "payload": {"symbol": ""},
    }


@pytest.mark.asyncio
async def test_fallback_empty_response_keeps_cls_news_gap(mocker) -> None:
    """事件库全被排除、直采返回空列表 → cls_news 缺口必须保留。"""
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph={"date": TRADE_DATE, "items": [], "total": 0, "degraded": False},
        latest={},
    )
    mocker.patch(
        "aistock_agent.domain.event.event_store.load_event_scrape",
        new=AsyncMock(return_value=[_event_without_time()]),
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    assert "cls_news" in snapshot.missing_fields
    assert snapshot.collection_status["cls_news"].state == "empty"


@pytest.mark.asyncio
async def test_fallback_all_excluded_keeps_cls_news_gap(mocker) -> None:
    """事件库全被排除、直采新闻也全被时间准入排除 → cls_news 缺口必须保留。"""
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph={
            "date": TRADE_DATE,
            # 盘后才公开：进 sources 但被时间准入排除
            "items": [_cls_item("盘后发布会", time="2026-07-19 20:00:00")],
            "total": 1,
            "degraded": False,
        },
        latest={},
    )
    mocker.patch(
        "aistock_agent.domain.event.event_store.load_event_scrape",
        new=AsyncMock(return_value=[_event_without_time()]),
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    assert not [sid for sid in snapshot.sources if sid.startswith("NEWS_")]
    assert "cls_news" in snapshot.missing_fields
    assert snapshot.collection_status["cls_news"].state == "degraded"


@pytest.mark.asyncio
async def test_fallback_direct_failure_keeps_cls_news_gap(mocker) -> None:
    """事件库全被排除、直采抛异常 → cls_news 缺口必须保留。"""
    _service_patches(
        mocker,
        close_data=copy.deepcopy(COMPLETE_CLOSE),
        telegraph=RuntimeError("telegraph down"),
        latest=RuntimeError("latest down"),
    )
    mocker.patch(
        "aistock_agent.domain.event.event_store.load_event_scrape",
        new=AsyncMock(return_value=[_event_without_time()]),
    )

    snapshot = await build_market_trace_snapshot(TRADE_DATE)

    assert "cls_news" in snapshot.missing_fields
    assert snapshot.collection_status["cls_news"].state == "degraded"
