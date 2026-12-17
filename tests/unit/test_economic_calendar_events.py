"""任务 2 · economic_events 纯函数单测（TE-4 挂事件 / TE-5 本周要闻）。

覆盖：
- ``economic_event_from_row`` 的解析与脏行丢弃、day 精度强制清空 event_time；
- ``attach_upcoming_events``：命中关键词挂 expected_at、不命中不动、
  source 非 indicator 不动、已有 expected_at 不动、窗口外不挂、低重要性不挂；
- ``upcoming_this_week``：只取 >=4、窗口 7 天、排序与条数上限；
- ``get_economic_calendar`` 的 URL 拼装与降级语义。
"""

from __future__ import annotations

from datetime import date as date_cls
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from aistock_agent.domain.rhythm.economic_events import (
    EconomicEvent,
    attach_upcoming_events,
    economic_event_from_row,
    economic_events_from_rows,
    upcoming_this_week,
)
from aistock_agent.schemas.rhythm_master import BreakSignal
from aistock_agent.tools.data.data_client import NodeApiClient

TODAY = date_cls(2027, 1, 10)


def _row(**kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "event_key": "US_CPI",
        "title_raw": "CPI（12月）",
        "country": "US",
        "importance": 5,
        "event_date": "2027-01-13",
        "time_precision": "day",
        "event_time": None,
        "timezone": "America/New_York",
        "source": "jpm_2027",
    }
    base.update(kw)
    return base


def _event(**kw: object) -> EconomicEvent:
    base: dict[str, object] = {
        "event_key": "US_CPI",
        "title": "CPI（12月）",
        "country": "US",
        "importance": 5,
        "event_date": date_cls(2027, 1, 13),
    }
    base.update(kw)
    return EconomicEvent(**base)  # type: ignore[arg-type]


def _signal(**kw: object) -> BreakSignal:
    base: dict[str, object] = {
        "direction": "up",
        "watch": "上证指数收盘站上短期压力位",
        "threshold": "收盘 ≥ 3400.00 点",
        "source": "indicator",
        "expected_at": None,
        "evidence_date": "2027-01-10",
    }
    base.update(kw)
    return BreakSignal(**base)  # type: ignore[arg-type]


# ============ 行解析 ============


def test_economic_event_from_row_parses_all_fields() -> None:
    e = economic_event_from_row(_row())
    assert e is not None
    assert e.event_key == "US_CPI"
    assert e.title == "CPI（12月）"
    assert e.country == "US"
    assert e.importance == 5
    assert e.event_date == date_cls(2027, 1, 13)
    assert e.time_precision == "day"
    assert e.event_time is None


def test_economic_event_from_row_rejects_bad_date() -> None:
    assert economic_event_from_row(_row(event_date="")) is None
    assert economic_event_from_row(_row(event_date="not-a-date")) is None
    assert economic_event_from_row({}) is None


def test_day_precision_drops_event_time() -> None:
    """day 精度不允许带时刻：脏数据混进 time 时按 day 处理并清空。"""
    e = economic_event_from_row(_row(time_precision="day", event_time="21:30"))
    assert e is not None
    assert e.time_precision == "day"
    assert e.event_time is None


def test_exact_precision_keeps_event_time() -> None:
    e = economic_event_from_row(_row(time_precision="exact", event_time="21:30"))
    assert e is not None
    assert e.time_precision == "exact"
    assert e.event_time == "21:30"


def test_economic_events_from_rows_skips_unparseable() -> None:
    rows = [_row(), _row(event_date="bad"), _row(event_key="US_FOMC", title_raw="FOMC 会议")]
    events = economic_events_from_rows(rows)
    assert len(events) == 2
    assert [e.event_key for e in events] == ["US_CPI", "US_FOMC"]


# ============ TE-4 挂未来事件 ============


def test_te4_three_signals_matched_one_each() -> None:
    """TE-4：3 个测试 break_signal 各自正确匹配到对应事件。"""
    signals = [
        _signal(watch="美联储降息节奏明朗后，上证指数收盘站上短期压力位"),
        _signal(watch="CPI 通胀数据公布后，上证指数收盘站上短期压力位"),
        _signal(watch="非农就业数据公布后，上证指数收盘站上短期压力位"),
    ]
    events = [
        _event(event_key="US_FOMC", title="FOMC 会议", event_date=date_cls(2027, 1, 20)),
        _event(event_key="US_CPI", title="CPI（12月）", event_date=date_cls(2027, 1, 13)),
        _event(event_key="US_NFP", title="非农就业（12月）", event_date=date_cls(2027, 1, 12)),
    ]
    out = attach_upcoming_events(break_signals=signals, upcoming=events, as_of=TODAY)
    assert [s.expected_at for s in out] == [
        date_cls(2027, 1, 20),
        date_cls(2027, 1, 13),
        date_cls(2027, 1, 12),
    ]
    assert out[0].expected_at == date_cls(2027, 1, 20)


def test_attach_hits_keyword_and_sets_expected_at() -> None:
    sig = _signal(watch="美联储降息落地，上证指数收盘站上短期压力位")
    ev = _event(event_key="US_FOMC", title="FOMC 会议", event_date=date_cls(2027, 1, 20))
    out = attach_upcoming_events(break_signals=[sig], upcoming=[ev], as_of=TODAY)
    assert len(out) == 1
    assert out[0].expected_at == date_cls(2027, 1, 20)
    assert "FOMC 会议" in out[0].threshold
    assert out[0].source == "indicator"


def test_attach_no_keyword_leaves_signal_untouched() -> None:
    sig = _signal()
    ev = _event(event_key="US_FOMC", title="FOMC 会议", event_date=date_cls(2027, 1, 20))
    out = attach_upcoming_events(break_signals=[sig], upcoming=[ev], as_of=TODAY)
    assert out[0].expected_at is None
    assert out[0].threshold == sig.threshold


def test_attach_skips_non_indicator_source() -> None:
    sig = _signal(source="calendar", watch="降息预期升温，收盘站上短期压力位")
    ev = _event(event_key="US_FOMC", title="FOMC 会议", event_date=date_cls(2027, 1, 20))
    out = attach_upcoming_events(break_signals=[sig], upcoming=[ev], as_of=TODAY)
    assert out[0].expected_at is None


def test_attach_keeps_existing_expected_at() -> None:
    sig = _signal(watch="降息预期升温", expected_at=date_cls(2027, 1, 15))
    ev = _event(event_key="US_FOMC", title="FOMC 会议", event_date=date_cls(2027, 1, 20))
    out = attach_upcoming_events(break_signals=[sig], upcoming=[ev], as_of=TODAY)
    assert out[0].expected_at == date_cls(2027, 1, 15)
    assert out[0].threshold == sig.threshold


def test_attach_ignores_event_outside_window() -> None:
    sig = _signal(watch="降息预期升温")
    ev = _event(event_key="US_FOMC", title="FOMC 会议", event_date=date_cls(2027, 3, 1))
    out = attach_upcoming_events(break_signals=[sig], upcoming=[ev], as_of=TODAY)
    assert out[0].expected_at is None


def test_attach_ignores_low_importance() -> None:
    sig = _signal(watch="降息预期升温")
    ev = _event(
        event_key="US_FOMC", title="FOMC 会议", importance=3, event_date=date_cls(2027, 1, 20)
    )
    out = attach_upcoming_events(break_signals=[sig], upcoming=[ev], as_of=TODAY)
    assert out[0].expected_at is None


def test_attach_picks_earliest_when_multiple_match() -> None:
    sig = _signal(watch="CPI 通胀数据公布后，上证指数收盘站上短期压力位")
    ev1 = _event(event_key="US_CPI", title="CPI（1月）", event_date=date_cls(2027, 1, 14))
    ev2 = _event(event_key="US_CPI", title="CPI（12月）", event_date=date_cls(2027, 1, 13))
    out = attach_upcoming_events(break_signals=[sig], upcoming=[ev2, ev1], as_of=TODAY)
    assert out[0].expected_at == date_cls(2027, 1, 13)


def test_attach_empty_inputs() -> None:
    assert attach_upcoming_events(break_signals=[], upcoming=[_event()], as_of=TODAY) == []
    sig = _signal()
    assert attach_upcoming_events(break_signals=[sig], upcoming=[], as_of=TODAY) == [sig]


def test_attach_does_not_mutate_input() -> None:
    sig = _signal(watch="降息预期升温")
    ev = _event(event_key="US_FOMC", title="FOMC 会议", event_date=date_cls(2027, 1, 20))
    out = attach_upcoming_events(break_signals=[sig], upcoming=[ev], as_of=TODAY)
    assert sig.expected_at is None  # 原对象不被改写
    assert out[0] is not sig


def test_attach_within_days_boundary_inclusive() -> None:
    sig = _signal(watch="降息预期升温")
    on_edge = _event(
        event_key="US_FOMC", title="FOMC 会议", event_date=TODAY + timedelta(days=14)
    )
    after = _event(
        event_key="US_FOMC", title="FOMC 会议", event_date=TODAY + timedelta(days=15)
    )
    hit = attach_upcoming_events(break_signals=[sig], upcoming=[on_edge], as_of=TODAY)
    miss = attach_upcoming_events(break_signals=[sig], upcoming=[after], as_of=TODAY)
    assert hit[0].expected_at is not None
    assert miss[0].expected_at is None


# ============ TE-5 本周重要事件 ============


def test_upcoming_this_week_filters_importance() -> None:
    events = [
        _event(event_key="US_CPI", title="CPI", importance=5, event_date=date_cls(2027, 1, 13)),
        _event(event_key="US_PPI", title="PPI", importance=3, event_date=date_cls(2027, 1, 14)),
        _event(event_key="US_FOMC", title="FOMC 会议", importance=5, event_date=date_cls(2027, 1, 12)),
    ]
    out = upcoming_this_week(TODAY, events)
    assert len(out) == 2
    # 同为 5 重要性 → 日期升序：1-12 在 1-13 前
    assert [e.event_date for e in out] == [date_cls(2027, 1, 12), date_cls(2027, 1, 13)]


def test_upcoming_this_week_sorts_by_importance_first() -> None:
    events = [
        _event(event_key="US_CPI", title="CPI", importance=4, event_date=date_cls(2027, 1, 12)),
        _event(event_key="US_FOMC", title="FOMC 会议", importance=5, event_date=date_cls(2027, 1, 15)),
    ]
    out = upcoming_this_week(TODAY, events)
    assert [e.event_key for e in out] == ["US_FOMC", "US_CPI"]


def test_upcoming_this_week_caps_at_limit() -> None:
    events = [
        _event(event_key=f"US_K{i}", title=f"事件{i}", importance=5,
               event_date=date_cls(2027, 1, 10 + i))
        for i in range(1, 8)
    ]
    out = upcoming_this_week(TODAY, events)
    assert len(out) == 5


def test_upcoming_this_week_window_excludes_far_future() -> None:
    events = [_event(event_key="US_CPI", title="CPI", event_date=date_cls(2027, 2, 1))]
    assert upcoming_this_week(TODAY, events) == []


def test_upcoming_this_week_empty() -> None:
    assert upcoming_this_week(TODAY, []) == []


# ============ node_api.get_economic_calendar ============


@pytest.fixture
def client() -> NodeApiClient:
    return NodeApiClient()


@pytest.mark.asyncio
async def test_get_economic_calendar_builds_url(client: NodeApiClient) -> None:
    client._request = AsyncMock(return_value={"events": [{"event_key": "US_CPI"}]})  # type: ignore[method-assign]
    events = await client.get_economic_calendar("2027-01-01", "2027-01-31")
    assert events == [{"event_key": "US_CPI"}]
    client._request.assert_called_once_with(  # type: ignore[attr-defined]
        "/internal/calendar/economic?dateFrom=2027-01-01&dateTo=2027-01-31"
    )


@pytest.mark.asyncio
async def test_get_economic_calendar_appends_importance_min(client: NodeApiClient) -> None:
    client._request = AsyncMock(return_value={"events": []})  # type: ignore[method-assign]
    await client.get_economic_calendar("2027-01-01", "2027-01-31", importance_min=4)
    client._request.assert_called_once_with(  # type: ignore[attr-defined]
        "/internal/calendar/economic?dateFrom=2027-01-01&dateTo=2027-01-31&importanceMin=4"
    )


@pytest.mark.asyncio
async def test_get_economic_calendar_degrades_to_none(client: NodeApiClient) -> None:
    client._request = AsyncMock(return_value=None)  # type: ignore[method-assign]
    assert await client.get_economic_calendar("2027-01-01", "2027-01-31") is None
    client._request = AsyncMock(return_value={"events": "not-a-list"})  # type: ignore[method-assign]
    assert await client.get_economic_calendar("2027-01-01", "2027-01-31") is None
