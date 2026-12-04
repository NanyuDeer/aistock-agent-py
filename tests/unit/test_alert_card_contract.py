from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError

from aistock_agent.research.contracts import AlertCard

AS_OF = datetime(2026, 12, 3, 2, 30, tzinfo=UTC)


def _card(**changes: object) -> AlertCard:
    payload: dict[str, object] = {
        "artifact_id": "alert-card:evt-1",
        "profile": "alert",
        "report_date": date(2026, 12, 3),
        "as_of": AS_OF,
        "data_cutoff": AS_OF - timedelta(minutes=1),
        "run_id": "run-1",
        "status": "ok",
        "confidence": "medium",
        "judgment_status": "confirmed",
        "event_id": "evt-1",
        "primary_cause": "公司公告披露订单增长",
        "evidence_ids": ["ev-1"],
        "evidence_quotes": ["新签订单同比增长"],
        "render_targets": ["card", "notification"],
    }
    payload.update(changes)
    return AlertCard.model_validate(payload)


def test_alert_card_rejects_an_unknown_field() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        _card(unknown=True)


def test_alert_card_round_trips_as_an_artifact() -> None:
    card = _card(parent_judgment_ids=["event:evt-1"], relation="explain")

    assert card.status == "ok"
    assert card.judgment_status == "confirmed"
    assert AlertCard.model_validate_json(card.model_dump_json()) == card


def test_provisional_insight_can_report_insufficient_evidence() -> None:
    card = _card(
        profile="insight",
        status="insufficient",
        judgment_status="provisional",
        primary_cause=None,
        evidence_ids=[],
        evidence_quotes=[],
    )

    assert card.event_id == "evt-1"
    assert card.primary_cause is None


def test_provisional_interactive_alert_can_lack_an_event_id() -> None:
    card = _card(status="partial", judgment_status="provisional", event_id=None)

    assert card.event_id is None
    assert card.primary_cause


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"event_id": None}, "confirmed cards require"),
        ({"primary_cause": None}, "confirmed cards require"),
        ({"evidence_ids": []}, "requires evidence IDs and quotes"),
        ({"evidence_quotes": []}, "requires evidence IDs and quotes"),
        ({"status": "insufficient"}, "cannot assert a primary_cause"),
        ({"data_cutoff": AS_OF + timedelta(seconds=1)}, "cannot be after as_of"),
        ({"data_cutoff": AS_OF.replace(tzinfo=None)}, "explicit time zones"),
        ({"parent_judgment_ids": ["parent_missing"]}, "not a parent judgment ID"),
        ({"parent_judgment_ids": ["event:evt-1"]}, "must be provided together"),
        ({"relation": "explain"}, "must be provided together"),
        ({"parent_status": "parent_missing"}, "requires a degraded card"),
    ],
)
def test_alert_card_rejects_inconsistent_payloads(changes: dict[str, object], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _card(**changes)
