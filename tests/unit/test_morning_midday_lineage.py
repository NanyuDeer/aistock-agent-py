"""LINEAGE-01 Task 4：morning / midday 写入父判断血缘。"""

from aistock_agent.agents.workers.morning_briefing import build_morning_envelope
from aistock_agent.projection.midday import build_midday_judgment


def test_morning_envelope_lineage() -> None:
    envelope = build_morning_envelope(
        report={"display_report": {"summary": "隔夜外盘上涨"}},
        report_date="2026-11-30",
        parent_judgment_ids=["review:2026-11-27", "prediction:2026-11-27:market"],
        relation="carry_forward",
    )
    assert envelope.briefing_id == "briefing_morning:2026-11-30"
    assert envelope.parent_judgment_ids == [
        "review:2026-11-27",
        "prediction:2026-11-27:market",
    ]
    assert envelope.relation == "carry_forward"
    # §5.7：judgment_id 是 morning:<date>，briefing_id 只是 artifact id
    assert envelope.artifact_id == "briefing_morning:2026-11-30"
    assert envelope.judgment_id == "morning:2026-11-30"
    assert envelope.lineage.judgment_id == "morning:2026-11-30"


def test_midday_lineage() -> None:
    judgment = build_midday_judgment(
        raw={"market_view": "bullish", "primary_cause": "科技领涨"},
        report_date="2026-11-30",
        summary="盘中科技领涨",
        opportunities=[],
        risks=[],
        parent_judgment_ids=["morning:2026-11-30"],
        parent_status="ok",
        relation="carry_forward",
    )
    payload = judgment.to_dict()
    assert payload["lineage"]["judgment_id"] == "midday:2026-11-30"
    assert payload["lineage"]["parent_judgment_ids"] == ["morning:2026-11-30"]
    assert payload["lineage"]["parent_status"] == "ok"
    assert payload["lineage"]["relation"] == "carry_forward"
