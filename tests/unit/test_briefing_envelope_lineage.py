"""P1.1：BriefingEnvelope 补齐 artifact_id / judgment_id / parent_status。"""

from datetime import date, datetime

import pytest

from aistock_agent.research.contracts.briefing import BriefingEnvelope, MiddayBody


def _envelope(**overrides: object) -> BriefingEnvelope:
    base: dict[str, object] = {
        "briefing_id": "briefing_midday:2026-12-01",
        "trading_date": date(2026, 12, 1),
        "profile": "briefing_midday",
        "as_of": datetime.fromisoformat("2026-12-01T12:05:00+08:00"),
        "data_cutoff": datetime.fromisoformat("2026-12-01T12:05:00+08:00"),
        "run_id": "midday:2026-12-01",
        "parent_judgment_ids": ["morning:2026-12-01"],
        "parent_status": "ok",
        "relation": "carry_forward",
        "headline": "盘面震荡",
        "summary": "盘面震荡",
        "body": MiddayBody(),
        "schema_version": "briefing.v1",
    }
    base.update(overrides)
    return BriefingEnvelope(**base)  # type: ignore[arg-type]


def test_briefing_envelope_carries_artifact_and_judgment_ids() -> None:
    envelope = _envelope(
        artifact_id="briefing_midday:2026-12-01",
        judgment_id="midday:2026-12-01",
    )

    assert envelope.artifact_id == "briefing_midday:2026-12-01"
    assert envelope.judgment_id == "midday:2026-12-01"
    assert envelope.lineage.judgment_id == "midday:2026-12-01"
    assert envelope.lineage.parent_status == "ok"


def test_lineage_falls_back_to_briefing_id_when_judgment_missing() -> None:
    envelope = _envelope()

    assert envelope.judgment_id is None
    assert envelope.lineage.judgment_id == "briefing_midday:2026-12-01"


def test_parent_missing_allows_midday_without_parent_ids() -> None:
    envelope = _envelope(
        parent_judgment_ids=[],
        parent_status="parent_missing",
        relation=None,
    )

    assert envelope.parent_status == "parent_missing"
    assert envelope.lineage.parent_status == "parent_missing"


def test_midday_without_parents_and_without_missing_status_rejected() -> None:
    with pytest.raises(ValueError, match="parent_judgment_ids"):
        _envelope(parent_judgment_ids=[], parent_status=None, relation=None)
