"""MORNING-T1 Task 2：确定性歧义识别与 Stage。

不触网、不调 LLM、不读 DB；时间一律用固定 ``as_of``。
"""

from datetime import datetime

import pytest

from aistock_agent.agents.workers.morning_t1 import (
    MorningAmbiguityStage,
    MorningT1State,
    select_ambiguities,
)
from aistock_agent.research.contracts.evidence import EvidenceItem, EvidenceLedger
from aistock_agent.research.kernel import StageContext

REPORT_DATE = "2026-12-01"
AS_OF = datetime.fromisoformat("2026-12-01T08:30:00+08:00")


def _item(event_id: str, source: str, *, conflicts: list[str] | None = None) -> EvidenceItem:
    return EvidenceItem(
        evidence_id=f"evt:{event_id}",
        source=source,
        source_type="event",
        event_time=AS_OF,
        published_at=AS_OF,
        fetched_at=AS_OF,
        as_of=AS_OF,
        evidence_kind="direct",
        supports_hypothesis_refs=[f"event:{event_id}"],
        data_quality="high",
        time_confidence="high",
        conflicts_with=list(conflicts or []),
        tool="event_store",
        response_digest="digest",
        snapshot_id=f"morning:{REPORT_DATE}",
    )


def _record(event_id: str, title: str, impact_score: int) -> dict[str, object]:
    return {"event_id": event_id, "title": title, "impact_score": impact_score}


def test_single_source_high_impact_is_ambiguous() -> None:
    ambiguities = select_ambiguities(
        [_item("e1", "provider_a")],
        [_record("e1", "美联储维持利率", 5)],
    )

    assert len(ambiguities) == 1
    ambiguity = ambiguities[0]
    assert ambiguity.event_id == "event:e1"
    assert ambiguity.reason == "insufficient_sources"
    assert ambiguity.impact_score == 5
    assert ambiguity.query == "美联储维持利率 最新进展"


def test_two_independent_sources_not_ambiguous() -> None:
    ambiguities = select_ambiguities(
        [_item("e1", "provider_a"), _item("e1", "provider_b")],
        [_record("e1", "美联储维持利率", 5)],
    )

    assert ambiguities == []


def test_below_threshold_not_ambiguous() -> None:
    ambiguities = select_ambiguities(
        [_item("e1", "provider_a")],
        [_record("e1", "低影响事件", 3)],
    )

    assert ambiguities == []


def test_selection_capped_and_ordered() -> None:
    impacts = {"e1": 4, "e2": 5, "e3": 4, "e4": 6, "e5": 5, "e6": 4, "e7": 4}
    items = [_item(event_id, "provider_a") for event_id in impacts]
    records = [_record(event_id, f"事件{event_id}", score) for event_id, score in impacts.items()]

    ambiguities = select_ambiguities(items, records)

    assert [item.event_id for item in ambiguities] == [
        "event:e4",
        "event:e2",
        "event:e5",
        "event:e1",
        "event:e3",
    ]


def test_conflicting_item_uses_conflict_reason() -> None:
    ambiguities = select_ambiguities(
        [
            _item("e1", "provider_a", conflicts=["evt:e9"]),
            _item("e1", "provider_b"),
        ],
        [_record("e1", "存在冲突的事件", 5)],
    )

    assert len(ambiguities) == 1
    assert ambiguities[0].reason == "conflicting_sources"


@pytest.mark.asyncio
async def test_ambiguity_stage_reads_ledger_and_records() -> None:
    state = MorningT1State(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        event_records=[_record("e1", "美联储维持利率", 5)],
        evidence=EvidenceLedger(
            run_id=f"morning:{REPORT_DATE}",
            snapshot_id=f"morning:{REPORT_DATE}",
            as_of=AS_OF,
            items=[_item("e1", "provider_a")],
        ),
    )
    context = StageContext(
        run_id=f"morning:{REPORT_DATE}",
        profile="briefing_morning",
        as_of=AS_OF,
        data_cutoff=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        metadata={"state": state},
    )

    result = await MorningAmbiguityStage().run(context)

    assert result is context
    assert [item.event_id for item in state.ambiguities] == ["event:e1"]
