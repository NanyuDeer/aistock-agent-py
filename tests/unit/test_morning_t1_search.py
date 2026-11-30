"""MORNING-T1 Task 3：1 轮定向补搜 Stage。

全程不触网、不调 LLM：searcher 由测试注入；时间口径固定为 ``AS_OF``。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime

import pytest

from aistock_agent.agents.workers.morning_t1 import (
    Ambiguity,
    MorningT1State,
    MorningTargetedSearchStage,
)
from aistock_agent.research.contracts.evidence import EvidenceItem, EvidenceLedger
from aistock_agent.research.kernel import StageContext

REPORT_DATE = "2026-12-01"
AS_OF = datetime.fromisoformat("2026-12-01T08:30:00+08:00")
SEARCHED_AT = datetime.fromisoformat("2026-12-01T08:35:00+08:00")

Searcher = Callable[[str], Awaitable[list[dict[str, object]]]]


def _ambiguity(event_id: str, *, title: str = "美联储维持利率") -> Ambiguity:
    return Ambiguity(
        event_id=f"event:{event_id}",
        title=title,
        reason="insufficient_sources",
        impact_score=5,
        query=f"{title} 最新进展",
    )


def _event_item(event_id: str) -> EvidenceItem:
    return EvidenceItem(
        evidence_id=f"evt:{event_id}",
        source="provider_a",
        source_type="event",
        event_time=AS_OF,
        published_at=AS_OF,
        fetched_at=AS_OF,
        as_of=AS_OF,
        evidence_kind="direct",
        supports_hypothesis_refs=[f"event:{event_id}"],
        data_quality="high",
        time_confidence="high",
        tool="event_store",
        response_digest="digest",
        snapshot_id=f"morning:{REPORT_DATE}",
    )


def _state(ambiguities: list[Ambiguity], event_ids: list[str]) -> MorningT1State:
    return MorningT1State(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        event_records=[],
        evidence=EvidenceLedger(
            run_id=f"morning:{REPORT_DATE}",
            snapshot_id=f"morning:{REPORT_DATE}",
            as_of=AS_OF,
            items=[_event_item(event_id) for event_id in event_ids],
        ),
        ambiguities=ambiguities,
    )


def _context(state: MorningT1State, searcher: Searcher) -> StageContext:
    return StageContext(
        run_id=f"morning:{REPORT_DATE}",
        profile="briefing_morning",
        as_of=AS_OF,
        data_cutoff=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        metadata={"state": state, "searcher": searcher, "now": lambda: SEARCHED_AT},
    )


def test_stage_disabled_without_ambiguities() -> None:
    async def searcher(query: str) -> list[dict[str, object]]:
        return []

    state = _state([], ["e1"])

    assert MorningTargetedSearchStage().enabled(_context(state, searcher)) is False


@pytest.mark.asyncio
async def test_search_only_targets_ambiguous_events() -> None:
    queries: list[str] = []

    async def searcher(query: str) -> list[dict[str, object]]:
        queries.append(query)
        return []

    state = _state(
        [_ambiguity("e1"), _ambiguity("e2", title="另一事件")],
        ["e1", "e2"],
    )

    await MorningTargetedSearchStage(max_searches=1).run(_context(state, searcher))

    assert queries == ["美联储维持利率 最新进展"]


@pytest.mark.asyncio
async def test_search_appends_evidence_with_event_ref() -> None:
    async def searcher(query: str) -> list[dict[str, object]]:
        return [
            {
                "title": "美联储会议纪要公布",
                "url": "https://x/1",
                "summary": "偏鹰",
                "published_at": "2026-12-01T07:40:00+08:00",
            }
        ]

    state = _state([_ambiguity("e1")], ["e1"])

    await MorningTargetedSearchStage().run(_context(state, searcher))

    assert state.evidence is not None
    items = state.evidence.items
    assert len(items) == 2
    search_item = items[-1]
    assert search_item.evidence_id == "search:event:e1:1"
    assert search_item.supports_hypothesis_refs == ["event:e1"]
    assert search_item.source == "search:tavily"
    assert search_item.source_type == "search"
    assert search_item.tool == "tavily_finance_search"
    assert search_item.time_confidence == "high"
    assert search_item.fetched_at == SEARCHED_AT
    assert search_item.tool_params["title"] == "美联储会议纪要公布"


@pytest.mark.asyncio
async def test_search_failure_is_recorded_not_raised() -> None:
    async def searcher(query: str) -> list[dict[str, object]]:
        raise RuntimeError("network down")

    state = _state([_ambiguity("e1")], ["e1"])

    # 不抛异常即视为通过（定向补搜是加分项，不是产出前提）
    await MorningTargetedSearchStage().run(_context(state, searcher))

    assert state.evidence is not None
    assert [item.evidence_id for item in state.evidence.items] == ["evt:e1"]


@pytest.mark.asyncio
async def test_search_drops_future_and_undated_results() -> None:
    async def searcher(query: str) -> list[dict[str, object]]:
        return [
            {
                "title": "未来事件",
                "url": "https://x/future",
                "published_at": "2026-12-01T09:00:00+08:00",
            },
            {"title": "无时间事件", "url": "https://x/undated"},
            {
                "title": "有效事件",
                "url": "https://x/valid",
                "published_at": "2026-12-01T07:00:00+08:00",
            },
        ]

    state = _state([_ambiguity("e1")], ["e1"])

    await MorningTargetedSearchStage().run(_context(state, searcher))

    assert state.evidence is not None
    ids = [item.evidence_id for item in state.evidence.items]
    # 只有第 3 条（idx=3）入账：无发布时间与晚于 as_of 的结果都被丢弃
    assert ids == ["evt:e1", "search:event:e1:3"]


@pytest.mark.asyncio
async def test_search_caps_results_and_skips_duplicate_url_or_title() -> None:
    async def searcher(query: str) -> list[dict[str, object]]:
        return [
            {
                "title": "相同标题",
                "url": "https://x/1",
                "published_at": "2026-12-01T07:00:00+08:00",
            },
            {
                "title": "另一个",
                "url": "https://x/1",  # URL 重复
                "published_at": "2026-12-01T07:01:00+08:00",
            },
            {
                "title": "相同标题",  # 标题重复
                "url": "https://x/2",
                "published_at": "2026-12-01T07:02:00+08:00",
            },
            {
                "title": "候选a",
                "url": "https://x/a",
                "published_at": "2026-12-01T07:03:00+08:00",
            },
            {
                "title": "候选b",
                "url": "https://x/b",
                "published_at": "2026-12-01T07:04:00+08:00",
            },
            {
                "title": "候选c",
                "url": "https://x/c",
                "published_at": "2026-12-01T07:05:00+08:00",
            },
        ]

    state = _state([_ambiguity("e1")], ["e1"])

    await MorningTargetedSearchStage().run(_context(state, searcher))

    assert state.evidence is not None
    search_items = [
        item for item in state.evidence.items if item.evidence_id.startswith("search:")
    ]
    # 每事件最多 3 条，且 URL/title 重复被跳过
    assert [item.tool_params["title"] for item in search_items] == [
        "相同标题",
        "候选a",
        "候选b",
    ]
