from datetime import date, datetime

import pytest
from pydantic import ValidationError

from aistock_agent.research.contracts.briefing import (
    BriefingEnvelope,
    MorningBody,
    Scenario,
)
from aistock_agent.schemas.lineage import JudgmentLineage, make_judgment_id
from aistock_agent.schemas.market_trace import MarketTraceResult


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


def _market_trace(lineage: JudgmentLineage | None = None) -> MarketTraceResult:
    return MarketTraceResult(
        schema_version="1.1",
        attribution_status="confirmed",
        candidates=[],
        primary_chain_id=None,
        alternative_chain_id=None,
        confidence="high",
        unresolved_questions=[],
        lineage=lineage,
    )


def test_market_trace_result_serializes_lineage() -> None:
    lineage = JudgmentLineage(
        judgment_id="review:2026-11-30",
        profile="review",
        trade_date="2026-11-30",
        parent_judgment_ids=["briefing_morning:2026-11-30"],
        relation="verify",
        confidence="high",
    )
    trace = _market_trace(lineage)
    payload = trace.model_dump(mode="json")
    assert payload["lineage"]["judgment_id"] == "review:2026-11-30"
    assert payload["lineage"]["parent_judgment_ids"] == ["briefing_morning:2026-11-30"]
    assert payload["lineage"]["relation"] == "verify"

    # 旧缓存没有 lineage 字段 → 反序列化后默认 None
    payload.pop("lineage")
    assert MarketTraceResult.model_validate(payload).lineage is None


def test_briefing_envelope_lineage_property() -> None:
    envelope = BriefingEnvelope(
        briefing_id="briefing_morning:2026-11-30",
        trading_date=date(2026, 11, 30),
        profile="briefing_morning",
        as_of=datetime(2026, 11, 30, 8, 0),
        data_cutoff=datetime(2026, 11, 30, 7, 30),
        run_id="run-1",
        parent_judgment_ids=["review:2026-11-27"],
        relation="carry_forward",
        headline="早报",
        summary="隔夜外盘上涨",
        body=MorningBody(
            today_baseline="震荡",
            scenarios=[
                Scenario(
                    scenario_id="s1",
                    label="基准",
                    trigger_conditions=["放量"],
                    expected_path="上行",
                    invalidator="跌破前低",
                )
            ],
            invalidators=["跌破前低"],
        ),
        schema_version="1.0",
    )
    lineage = envelope.lineage
    assert lineage.judgment_id == "briefing_morning:2026-11-30"
    assert lineage.profile == "briefing_morning"
    assert lineage.trade_date == "2026-11-30"
    assert lineage.parent_judgment_ids == ["review:2026-11-27"]
    assert lineage.relation == "carry_forward"
    assert lineage.confidence is None
