"""stock_snapshot 产片源（T18-D2）：切片形状 / PIT 约束 / 失败语义。"""

import asyncio
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.iterate.case_sourcers import (
    STOCK_CASE_WATCHLIST,
    SourceContext,
    stock_snapshot,
)

_CAPTURED_AT = datetime(2026, 12, 4, 16, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _quote(name: str) -> dict[str, object]:
    return {"股票简称": name, "最新价": 1500.0, "涨跌幅": 1.2}


_FLOW = {"r0_in": 100.0, "r0_out": 50.0, "netamount": 50.0}
_FORECAST = {"摘要": "机构预测净利增长", "业绩预测详表_详细指标预测": []}
_PERFORMANCE = {"report_type": "formal", "items": [{"ann_date": "2026-10-30"}]}


def _news(time: str = "2026-12-04 14:50:00") -> dict[str, object]:
    return {
        "items": [
            {
                "title": "公司发布公告",
                "brief": "公告摘要",
                "url": "https://example.test/news/1",
                "time": time,
            }
        ]
    }


def _routes(
    *, skip: dict[str, set[str]] | None = None, mutate: dict[str, dict[str, object]] | None = None
) -> dict[str, object]:
    """构造 3 只观察池个股的完整端点响应；skip 指定某股某字段返回 None。"""
    skip = skip or {}
    mutate = mutate or {}
    routes: dict[str, object] = {}
    for symbol, name in STOCK_CASE_WATCHLIST:
        payloads = {
            "quote": _quote(name),
            "flow": _FLOW,
            "forecast": _FORECAST,
            "performance-report": _PERFORMANCE,
            "news/search": _news(),
        }
        for field, value in mutate.get(symbol, {}).items():
            payloads[field] = value
        for field in skip.get(symbol, set()):
            payloads[field] = None
        for field, payload in payloads.items():
            routes[f"/internal/{field}/{symbol}"] = payload
    return routes


def _run(routes: dict[str, object], params: dict[str, object] | None = None):
    from aistock_agent.iterate import case_sourcers

    async def _get(path: str) -> Any:
        return routes.get(path)

    fake = SimpleNamespace(get=_get)
    ctx = SourceContext(agent_id="stock", params=params or {}, data_dir=None)
    original_client = case_sourcers.NodeApiClient
    original_now = case_sourcers.shanghai_now
    case_sourcers.NodeApiClient = lambda: fake  # type: ignore[assignment]
    case_sourcers.shanghai_now = lambda: _CAPTURED_AT  # type: ignore[assignment]
    try:
        return asyncio.run(stock_snapshot(ctx))
    finally:
        case_sourcers.NodeApiClient = original_client  # type: ignore[assignment]
        case_sourcers.shanghai_now = original_now  # type: ignore[assignment]


def test_builds_one_candidate_per_watchlist_symbol() -> None:
    candidates = _run(_routes())
    assert [c.meta["stock_row"]["ts_code"] for c in candidates] == [  # type: ignore[index]
        "600519",
        "300750",
        "601318",
    ]
    first = candidates[0]
    assert first.event_time == _CAPTURED_AT
    assert first.event_title == "贵州茅台(600519) 个股分析"
    snapshot = first.meta["window_extra"]["stock_snapshot"]  # type: ignore[index]
    assert set(snapshot) == {
        "symbol",
        "name",
        "captured_at",
        "quote",
        "capital_flow",
        "profit_forecast",
        "performance_report",
    }
    assert snapshot["symbol"] == "600519"
    assert snapshot["captured_at"] == _CAPTURED_AT.isoformat()
    assert snapshot["capital_flow"] == _FLOW
    # meta.trade_date 供 replay_runner._report_date_from_case 还原报告日
    assert first.meta["trade_date"] == "2026-12-04"  # type: ignore[index]


def test_news_records_carry_symbol_and_pit_time() -> None:
    candidates = _run(_routes())
    records = candidates[0].telegraph_records
    assert records == [
        {
            "time": "2026-12-04T14:50:00+08:00",
            "title": "公司发布公告",
            "content": "公告摘要",
            "url": "https://example.test/news/1",
            "symbol": "600519",
        }
    ]


def test_news_after_captured_at_or_undated_is_dropped() -> None:
    routes = _routes()
    routes["/internal/news/search/600519"] = {
        "items": [
            {"title": "未来新闻", "brief": "x", "time": "2026-12-04 17:00:00"},
            {"title": "无时间新闻", "brief": "y"},
        ]
    }
    candidates = _run(routes)
    assert candidates[0].telegraph_records == []


def test_missing_field_skips_only_that_symbol() -> None:
    candidates = _run(_routes(skip={"300750": {"flow"}}))
    assert [c.meta["stock_row"]["ts_code"] for c in candidates] == ["600519", "601318"]  # type: ignore[index]


def test_symbol_mismatch_payload_rejected() -> None:
    routes = _routes(mutate={"600519": {"quote": {"股票简称": "平安银行", "股票代码": "000001"}}})
    candidates = _run(routes)
    assert [c.meta["stock_row"]["ts_code"] for c in candidates] == ["300750", "601318"]  # type: ignore[index]


def test_all_symbols_failed_raises() -> None:
    routes = _routes(skip={symbol: {"quote"} for symbol, _ in STOCK_CASE_WATCHLIST})
    with pytest.raises(RuntimeError, match="拒绝空产片"):
        _run(routes)


def test_historical_date_rejected() -> None:
    with pytest.raises(RuntimeError, match="拒绝历史回补"):
        _run(_routes(), params={"date": "2026-12-03"})


def test_today_date_accepted() -> None:
    assert len(_run(_routes(), params={"date": "2026-12-04"})) == 3


def test_explicit_symbols_override_watchlist() -> None:
    routes = {"/internal/quote/000001": _quote("平安银行")}
    routes["/internal/flow/000001"] = _FLOW
    routes["/internal/forecast/000001"] = _FORECAST
    routes["/internal/performance-report/000001"] = _PERFORMANCE
    routes["/internal/news/search/000001"] = _news()
    candidates = _run(routes, params={"symbols": ["000001"]})
    assert len(candidates) == 1
    assert candidates[0].event_title == "平安银行(000001) 个股分析"


def test_invalid_explicit_symbol_rejected() -> None:
    with pytest.raises(RuntimeError, match="symbol 非法"):
        _run(_routes(), params={"symbols": ["60051"]})


def test_missing_news_does_not_block_candidate() -> None:
    candidates = _run(_routes(skip={"600519": {"news/search"}}))
    assert len(candidates) == 3
    assert candidates[0].telegraph_records == []
