import pytest
from pydantic import ValidationError

from aistock_agent.schemas.lineage import JudgmentLineage, make_judgment_id


def test_make_judgment_id_is_deterministic() -> None:
    assert make_judgment_id("review", "2026-11-30") == "review:2026-11-30"
    assert make_judgment_id("prediction", "2026-11-30", "market") == "prediction:2026-11-30:market"


def test_lineage_roundtrip() -> None:
    lineage = JudgmentLineage(
        judgment_id="review:2026-11-30",
        profile="review",
        trade_date="2026-11-30",
        parent_judgment_ids=["briefing_morning:2026-11-30", "midday:2026-11-30"],
        relation="verify",
        confidence="high",
    )
    payload = lineage.model_dump(mode="json")
    assert payload["parent_judgment_ids"] == [
        "briefing_morning:2026-11-30",
        "midday:2026-11-30",
    ]
    assert JudgmentLineage.model_validate(payload) == lineage


def test_lineage_rejects_unknown_relation() -> None:
    with pytest.raises(ValidationError):
        JudgmentLineage(
            judgment_id="x",
            profile="review",
            trade_date="2026-11-30",
            relation="not-a-relation",
        )
