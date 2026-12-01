"""MORNING-T1 Task 1：证据账本确定性映射与 Stage。

全程不触网、不调 LLM、不读 DB；时间一律用固定 ``as_of``。
"""

from datetime import datetime

import pytest

from aistock_agent.agents.workers.morning_t1 import (
    MorningEvidenceStage,
    MorningT1State,
    build_evidence_items,
    build_fact_items,
)
from aistock_agent.research.kernel import StageContext

REPORT_DATE = "2026-12-01"
AS_OF = datetime.fromisoformat("2026-12-01T08:30:00+08:00")


def test_event_record_maps_to_evidence_item() -> None:
    items = build_evidence_items(
        [
            {
                "event_id": "e1",
                "title": "美联储维持利率",
                "summary": "隔夜美股走弱",
                "url": "https://a",
                "impact_score": 5,
                "published_at": "2026-12-01T07:30:00+08:00",
            }
        ],
        report_date=REPORT_DATE,
        as_of=AS_OF,
    )

    assert len(items) == 1
    item = items[0]
    assert item.evidence_id == "evt:e1"
    assert item.time_confidence == "high"
    assert item.supports_hypothesis_refs == ["event:e1"]
    assert item.published_at == datetime.fromisoformat("2026-12-01T07:30:00+08:00")
    assert item.source == "event_store"
    assert item.data_quality == "high"


def test_missing_published_at_marks_low_time_confidence() -> None:
    items = build_evidence_items(
        [{"event_id": "e1", "title": "无时间事件", "summary": "摘要", "impact_score": 3}],
        report_date=REPORT_DATE,
        as_of=AS_OF,
    )

    assert len(items) == 1
    item = items[0]
    assert item.time_confidence == "low"
    assert item.published_at == AS_OF
    assert item.event_time == AS_OF
    assert item.data_quality == "medium"


def test_overnight_text_added_as_snapshot_item() -> None:
    items = build_evidence_items(
        [],
        report_date=REPORT_DATE,
        as_of=AS_OF,
        overnight_text="隔夜美股走弱",
    )

    assert len(items) == 1
    item = items[0]
    assert item.evidence_id == f"overnight:{REPORT_DATE}"
    assert item.source == "get_global_markets"
    assert item.source_type == "market_snapshot"
    assert item.evidence_kind == "indirect"
    assert item.time_confidence == "medium"
    assert item.supports_hypothesis_refs == []


def test_duplicate_event_ids_are_deduped() -> None:
    items = build_evidence_items(
        [
            {"event_id": "e1", "title": "第一条", "impact_score": 5},
            {"event_id": "e1", "title": "第二条", "impact_score": 5},
        ],
        report_date=REPORT_DATE,
        as_of=AS_OF,
    )

    assert [item.evidence_id for item in items] == ["evt:e1"]


def test_future_dated_event_is_dropped() -> None:
    """严格 PIT：晚于 as_of 的事件记录不能以高时间置信度进入账本。"""
    items = build_evidence_items(
        [
            {
                "event_id": "future",
                "title": "未来事件",
                "impact_score": 5,
                "published_at": "2026-12-01T09:00:00+08:00",
            }
        ],
        report_date=REPORT_DATE,
        as_of=AS_OF,
    )

    assert items == []


def test_record_without_title_is_skipped() -> None:
    items = build_evidence_items(
        [
            {"event_id": "e1"},
            {"event_id": "e2", "title": "   "},
            {"event_id": "e3", "title": "有效事件"},
        ],
        report_date=REPORT_DATE,
        as_of=AS_OF,
    )

    assert [item.evidence_id for item in items] == ["evt:e3"]


@pytest.mark.asyncio
async def test_evidence_stage_populates_ledger() -> None:
    state = MorningT1State(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        event_records=[{"event_id": "e1", "title": "有效事件", "impact_score": 5}],
    )
    context = StageContext(
        run_id=f"morning:{REPORT_DATE}",
        profile="briefing_morning",
        as_of=AS_OF,
        data_cutoff=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        metadata={"state": state},
    )

    result = await MorningEvidenceStage().run(context)

    assert result is context
    assert state.evidence is not None
    assert state.evidence.run_id == f"morning:{REPORT_DATE}"
    assert [item.evidence_id for item in state.evidence.items] == ["evt:e1"]


# ── L3 FACT 账本 → 证据条目（确定性映射，严格 PIT）─────────────


def _fact_record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "fact_id": "FACT_1",
        "provider": "search:tavily_finance_search",
        "quality": "high",
        "content": "央行宣布降准0.5个百分点",
        "occurred_at": "2026-11-30T10:00:00+08:00",
        "captured_at": "2026-11-30T10:05:00+08:00",
    }
    record.update(overrides)
    return record


def test_fact_record_maps_to_evidence_item() -> None:
    items = build_fact_items(
        [_fact_record()],
        report_date=REPORT_DATE,
        as_of=AS_OF,
    )

    assert len(items) == 1
    item = items[0]
    assert item.evidence_id == "fact:FACT_1"
    assert item.source == "search:tavily_finance_search"
    assert item.source_type == "fact"
    assert item.evidence_kind == "direct"
    occurred_at = datetime.fromisoformat("2026-11-30T10:00:00+08:00")
    assert item.event_time == occurred_at
    assert item.published_at == occurred_at
    assert item.fetched_at == datetime.fromisoformat("2026-11-30T10:05:00+08:00")
    assert item.as_of == AS_OF
    assert item.data_quality == "high"
    assert item.time_confidence == "high"
    assert item.supports_hypothesis_refs == []
    assert item.tool == "fact_ledger"
    assert item.tool_params == {"fact_id": "FACT_1", "title": "央行宣布降准0.5个百分点"}
    assert item.snapshot_id == f"morning:{REPORT_DATE}"


def test_future_fact_is_dropped() -> None:
    """严格 PIT：occurred_at 晚于 as_of 的事实不入账。"""
    items = build_fact_items(
        [_fact_record(occurred_at="2026-12-01T09:00:00+08:00")],
        report_date=REPORT_DATE,
        as_of=AS_OF,
    )

    assert items == []


def test_fact_without_id_is_skipped() -> None:
    records: list[dict[str, object]] = [
        _fact_record(fact_id=""),
        _fact_record(fact_id="   "),
        {key: value for key, value in _fact_record().items() if key != "fact_id"},
        _fact_record(fact_id="FACT_2"),
    ]

    items = build_fact_items(records, report_date=REPORT_DATE, as_of=AS_OF)

    assert [item.evidence_id for item in items] == ["fact:FACT_2"]


def test_duplicate_fact_ids_are_deduped() -> None:
    items = build_fact_items(
        [
            _fact_record(content="第一条"),
            _fact_record(content="第二条"),
        ],
        report_date=REPORT_DATE,
        as_of=AS_OF,
    )

    assert [item.evidence_id for item in items] == ["fact:FACT_1"]
    assert items[0].tool_params["title"] == "第一条"
