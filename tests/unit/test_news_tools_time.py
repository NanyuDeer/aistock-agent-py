"""财联社时间归一 + 结构化新闻项测试（A2 限制 3 修复）。

背景：初版只能解析我们自己格式化出来的 `- [time]` 文本，上游一旦换成 epoch
（api 侧确有 10 位秒 / 毫秒两种写法）就全部解析失败被丢弃。现在时间在**源头**
归一（``normalize_news_time``），研究层走结构化通道取 ``published_at``。
"""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.tools.news_tools import news_items, normalize_news_time

_SH = ZoneInfo("Asia/Shanghai")


def test_normalize_news_time_epoch_seconds_and_millis():
    """epoch：10 位按秒、13 位按毫秒，结果一致。"""
    expected = datetime(2026, 7, 16, 9, 30, tzinfo=_SH)
    seconds = int(expected.timestamp())

    assert normalize_news_time(seconds) == expected
    assert normalize_news_time(str(seconds)) == expected          # 字符串形态
    assert normalize_news_time(seconds * 1000) == expected        # 毫秒


def test_normalize_news_time_common_string_formats():
    """ISO / 空格分隔 / 斜杠分隔 都要能解析。"""
    expected = datetime(2026, 7, 16, 9, 30, tzinfo=_SH)

    assert normalize_news_time("2026-07-16T09:30:00+08:00") == expected
    assert normalize_news_time("2026-07-16 09:30:00") == expected
    assert normalize_news_time("2026-07-16 09:30") == expected
    assert normalize_news_time("2026/07/16 09:30:00") == expected


def test_normalize_news_time_date_only_is_end_of_day():
    """只到「天」→ 当日 23:59:59（PIT 保守口径，不假装 00:00 就有）。"""
    assert normalize_news_time("2026-07-16") == datetime(2026, 7, 16, 23, 59, 59, tzinfo=_SH)


@pytest.mark.parametrize("value", [None, "", "07-16 09:30", "不是时间", 0, -1])
def test_normalize_news_time_unknown_returns_none(value):
    """缺年份/非法/空值一律 None：无法判定就不入账（不猜年份）。"""
    assert normalize_news_time(value) is None


def test_news_items_exposes_published_at_and_keeps_raw_time():
    """结构化项带 published_at（研究层直接入账），同时保留上游原始时间串供展示。"""
    data = {
        "items": [
            {"title": "央行降准", "brief": "降准 0.5 个百分点", "time": "2026-07-16 09:30:00"},
            {"title": "无时间快讯", "brief": "内容", "time": ""},
        ]
    }

    items = news_items(data)

    assert items[0]["published_at"] == "2026-07-16T09:30:00+08:00"
    assert items[0]["raw_time"] == "2026-07-16 09:30:00"
    assert items[1]["published_at"] is None
    assert items[1]["title"] == "无时间快讯"


@pytest.mark.asyncio
async def test_structured_cls_news_uses_node_api(monkeypatch):
    """结构化入口直接返回 results（与 Tavily 同形），研究层无需解析文本。"""
    from aistock_agent.tools import news_tools

    async def fake_get(_self: object, path: str) -> dict[str, object]:
        assert path == "/internal/news/latest?limit=5"
        return {"items": [{"title": "t", "brief": "b", "time": 1752635400}]}

    # 必须 patch 类方法：patch 单例实例属性会在 teardown 留下同名实例属性，
    # 永久遮蔽类方法（历史污染事故，见 test_historical_phenomena 的注释）
    monkeypatch.setattr(type(news_tools.node_api), "get", fake_get)

    out = await news_tools.latest_news(5)

    assert out["results"][0]["title"] == "t"          # type: ignore[index]
    assert out["results"][0]["published_at"]          # type: ignore[index]
