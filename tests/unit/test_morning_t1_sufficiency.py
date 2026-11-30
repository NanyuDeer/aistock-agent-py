"""MORNING-T1 Task 4：轻量充分性判断与 Stage。

不触网、不调 LLM；时间一律固定为 ``AS_OF``。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from aistock_agent.agents.workers.morning_t1 import (
    Ambiguity,
    MorningSufficiencyLiteStage,
    MorningT1State,
    evaluate_sufficiency,
)
from aistock_agent.research.contracts.evidence import (
    EvidenceItem,
    EvidenceLedger,
    QualityLevel,
)
from aistock_agent.research.kernel import StageContext

REPORT_DATE = "2026-12-01"
AS_OF = datetime.fromisoformat("2026-12-01T08:30:00+08:00")


def _ambiguity(event_id: str) -> Ambiguity:
    return Ambiguity(
        event_id=f"event:{event_id}",
        title=f"事件{event_id}",
        reason="insufficient_sources",
        impact_score=5,
        query=f"事件{event_id} 最新进展",
    )


def _item(
    event_id: str,
    source: str,
    *,
    time_confidence: QualityLevel = "high",
) -> EvidenceItem:
    return EvidenceItem(
        evidence_id=f"evt:{event_id}:{source}:{time_confidence}",
        source=source,
        source_type="event",
        event_time=AS_OF,
        published_at=AS_OF,
        fetched_at=AS_OF,
        as_of=AS_OF,
        evidence_kind="direct",
        supports_hypothesis_refs=[f"event:{event_id}"],
        data_quality="high",
        time_confidence=time_confidence,
        tool="event_store",
        response_digest="digest",
        snapshot_id=f"morning:{REPORT_DATE}",
    )


def test_one_timestamped_source_is_sufficient() -> None:
    results = evaluate_sufficiency([_item("e1", "provider_a")], [_ambiguity("e1")])

    assert len(results) == 1
    result = results[0]
    assert result.event_id == "event:e1"
    assert result.status == "sufficient"
    assert result.source_count == 1
    assert result.reasons == ()


def test_zero_sources_is_insufficient_with_reason() -> None:
    results = evaluate_sufficiency([], [_ambiguity("e1")])

    assert len(results) == 1
    result = results[0]
    assert result.status == "insufficient"
    assert result.source_count == 0
    assert result.reasons == ("无独立来源",)


def test_untimed_source_does_not_count() -> None:
    results = evaluate_sufficiency(
        [_item("e1", "provider_a", time_confidence="low")],
        [_ambiguity("e1")],
    )

    assert len(results) == 1
    result = results[0]
    assert result.status == "insufficient"
    assert result.source_count == 0
    assert result.reasons == ("无独立来源", "来源缺少可验证时间")


def test_result_order_follows_ambiguities() -> None:
    results = evaluate_sufficiency(
        [_item("e1", "provider_a")],
        [_ambiguity("e2"), _ambiguity("e1")],
    )

    assert [result.event_id for result in results] == ["event:e2", "event:e1"]
    assert [result.status for result in results] == ["insufficient", "sufficient"]


@pytest.mark.asyncio
async def test_sufficiency_stage_populates_state() -> None:
    state = MorningT1State(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        event_records=[],
        evidence=EvidenceLedger(
            run_id=f"morning:{REPORT_DATE}",
            snapshot_id=f"morning:{REPORT_DATE}",
            as_of=AS_OF,
            items=[_item("e1", "provider_a")],
        ),
        ambiguities=[_ambiguity("e1")],
    )
    context = StageContext(
        run_id=f"morning:{REPORT_DATE}",
        profile="briefing_morning",
        as_of=AS_OF,
        data_cutoff=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        metadata={"state": state},
    )

    result = await MorningSufficiencyLiteStage().run(context)

    assert result is context
    assert [item.status for item in state.sufficiency] == ["sufficient"]
