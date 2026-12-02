"""MORNING-T1 Task 5：单写者 Stage + 信封构建 / 校验。

不触网、不调真 LLM：writer 由测试注入；证据账本用固定条目。
"""

from __future__ import annotations

from datetime import datetime

import pytest

from aistock_agent.agents.workers.morning_t1 import (
    Ambiguity,
    MorningT1State,
    MorningWriterStage,
    SufficiencyResult,
    build_morning_t1_envelope,
    build_writer_payload,
    parse_writer_json,
)
from aistock_agent.research.contracts.briefing import MorningBody
from aistock_agent.research.contracts.evidence import EvidenceItem, EvidenceLedger
from aistock_agent.research.kernel import StageContext
from aistock_agent.utils.date import prev_trading_day

REPORT_DATE = "2026-12-01"
AS_OF = datetime.fromisoformat("2026-12-01T08:30:00+08:00")
PUBLISHED_AT = datetime.fromisoformat("2026-12-01T07:00:00+08:00")


def _ambiguity(event_id: str = "e1") -> Ambiguity:
    return Ambiguity(
        event_id=f"event:{event_id}",
        title="美联储维持利率",
        reason="insufficient_sources",
        impact_score=5,
        query="美联储维持利率 最新进展",
    )


def _item(event_id: str = "e1") -> EvidenceItem:
    return EvidenceItem(
        evidence_id=f"evt:{event_id}",
        source="provider_a",
        source_type="event",
        event_time=PUBLISHED_AT,
        published_at=PUBLISHED_AT,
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


def _state(
    *,
    sufficiency: list[SufficiencyResult] | None = None,
    parent_judgment_ids: list[str] | None = None,
    parent_status: str | None = None,
    relation: str | None = None,
) -> MorningT1State:
    return MorningT1State(
        report_date=REPORT_DATE,
        as_of=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        parent_judgment_ids=list(parent_judgment_ids or []),
        parent_status=parent_status,  # type: ignore[arg-type]
        relation=relation,  # type: ignore[arg-type]
        event_records=[
            {
                "event_id": "e1",
                "title": "美联储维持利率",
                "impact_score": 5,
                "published_at": PUBLISHED_AT.isoformat(),
            }
        ],
        evidence=EvidenceLedger(
            run_id=f"morning:{REPORT_DATE}",
            snapshot_id=f"morning:{REPORT_DATE}",
            as_of=AS_OF,
            items=[_item()],
        ),
        ambiguities=[_ambiguity()],
        sufficiency=sufficiency or [
            SufficiencyResult(
                event_id="event:e1",
                status="sufficient",
                source_count=1,
                reasons=(),
            )
        ],
    )


def _payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "headline": "今日关注美联储",
        "summary": "隔夜美股走弱",
        "today_baseline": "盘前偏弱",
        "scenarios": [
            {
                "scenario_id": "s1",
                "label": "低开震荡",
                "trigger_conditions": ["开盘跌超1%"],
                "expected_path": "冲高回落",
                "invalidator": "放量反弹",
                "evidence_ids": ["evt:e1"],
            }
        ],
        "invalidators": ["放量反弹"],
        "key_event_ids": ["evt:e1"],
        "overnight_changes": ["美股走弱"],
        "style_sector_hypotheses": ["防御板块"],
        "risk_flags": ["外盘风险"],
    }
    payload.update(overrides)
    return payload


def test_writer_builds_envelope_with_evidence_binding() -> None:
    prev = prev_trading_day(datetime.fromisoformat(REPORT_DATE).date()).isoformat()
    state = _state(
        parent_judgment_ids=[f"review:{prev}", f"prediction:{prev}:market"],
        parent_status="ok",
        relation="carry_forward",
    )

    envelope = build_morning_t1_envelope(_payload(), state=state)

    assert envelope.briefing_id == f"briefing_morning:{REPORT_DATE}"
    assert envelope.profile == "briefing_morning"
    assert envelope.as_of == AS_OF
    assert envelope.data_cutoff == AS_OF
    assert envelope.parent_status == "ok"
    assert envelope.relation == "carry_forward"
    assert envelope.parent_judgment_ids == [
        f"review:{prev}",
        f"prediction:{prev}:market",
    ]
    assert envelope.headline == "今日关注美联储"
    assert envelope.summary == "隔夜美股走弱"
    assert envelope.evidence_ids == ["evt:e1"]
    assert isinstance(envelope.body, MorningBody)
    assert envelope.body.today_baseline == "盘前偏弱"
    assert envelope.body.overnight_changes == ["美股走弱"]
    assert envelope.body.style_sector_hypotheses == ["防御板块"]
    assert envelope.body.scenarios[0].evidence_ids == ["evt:e1"]


def test_writer_rejects_unknown_evidence_id() -> None:
    state = _state()
    payload = _payload(
        scenarios=[
            {
                "scenario_id": "s1",
                "label": "低开震荡",
                "trigger_conditions": ["开盘跌超1%"],
                "expected_path": "冲高回落",
                "invalidator": "放量反弹",
                "evidence_ids": ["evt:missing"],
            }
        ]
    )

    with pytest.raises(ValueError, match="unknown evidence"):
        build_morning_t1_envelope(payload, state=state)


def test_writer_rejects_empty_invalidator() -> None:
    state = _state()
    payload = _payload(
        scenarios=[
            {
                "scenario_id": "s1",
                "label": "低开震荡",
                "trigger_conditions": ["开盘跌超1%"],
                "expected_path": "冲高回落",
                "invalidator": "   ",
                "evidence_ids": ["evt:e1"],
            }
        ]
    )

    with pytest.raises(ValueError, match="invalidator"):
        build_morning_t1_envelope(payload, state=state)


def test_builder_adds_computed_insufficient_evidence() -> None:
    state = _state(
        sufficiency=[
            SufficiencyResult(
                event_id="event:e1",
                status="insufficient",
                source_count=0,
                reasons=("无独立来源", "来源缺少可验证时间"),
            )
        ]
    )
    payload = _payload(insufficient_evidence=["模型自报一条"])

    envelope = build_morning_t1_envelope(payload, state=state)

    assert isinstance(envelope.body, MorningBody)
    assert envelope.body.insufficient_evidence == [
        "模型自报一条",
        "event:e1 证据不足：无独立来源；来源缺少可验证时间",
    ]


def test_writer_payload_contains_evidence_registry() -> None:
    payload = build_writer_payload(_state())

    assert payload["report_date"] == REPORT_DATE
    evidence = payload["evidence"]
    assert isinstance(evidence, list)
    entry = evidence[0]
    assert isinstance(entry, dict)
    assert entry["evidence_id"] == "evt:e1"
    assert entry["title"] == "美联储维持利率"
    assert entry["source"] == "provider_a"
    assert entry["published_at"] == PUBLISHED_AT.isoformat()
    assert entry["quality"] == "high"


def _no_signal_payload() -> dict[str, object]:
    return _payload(
        scenarios=[
            {
                "scenario_id": "morning_no_signal",
                "label": "无有效情景",
                "trigger_conditions": ["盘前数据不足"],
                "expected_path": "不交易",
                "invalidator": "出现新事件",
                "evidence_ids": [],
            }
        ]
    )


def test_no_signal_scenario_allows_empty_evidence_ids_when_ledger_empty() -> None:
    state = _state()
    state.evidence = EvidenceLedger(
        run_id=f"morning:{REPORT_DATE}",
        snapshot_id=f"morning:{REPORT_DATE}",
        as_of=AS_OF,
        items=[],
    )

    envelope = build_morning_t1_envelope(_no_signal_payload(), state=state)

    assert isinstance(envelope.body, MorningBody)
    assert envelope.body.scenarios[0].evidence_ids == []


def test_no_signal_scenario_cannot_bypass_binding_when_ledger_has_evidence() -> None:
    """账本有证据时，固定 scenario_id 不能成为跳过证据引用的后门。"""
    with pytest.raises(ValueError, match="cite at least one evidence"):
        build_morning_t1_envelope(_no_signal_payload(), state=_state())


def test_builder_rejects_no_scenarios() -> None:
    state = _state()

    with pytest.raises(ValueError, match="no scenarios"):
        build_morning_t1_envelope(_payload(scenarios=[]), state=state)


@pytest.mark.asyncio
async def test_writer_stage_calls_injected_writer_and_sets_envelope() -> None:
    state = _state()
    calls: list[dict[str, object]] = []

    async def writer(payload: dict[str, object]) -> dict[str, object]:
        calls.append(payload)
        return _payload()

    context = StageContext(
        run_id=f"morning:{REPORT_DATE}",
        profile="briefing_morning",
        as_of=AS_OF,
        data_cutoff=AS_OF,
        snapshot_id=f"morning:{REPORT_DATE}",
        metadata={"state": state, "writer": writer},
    )

    result = await MorningWriterStage().run(context)

    assert result is context
    assert len(calls) == 1
    assert state.writer_payload is not None
    assert state.envelope is not None
    assert state.envelope.profile == "briefing_morning"


def test_parse_writer_json_tolerates_code_fence_and_whitespace() -> None:
    text = '  ```json\n{"headline": "今日关注美联储", "scenarios": []}\n```  '

    payload = parse_writer_json(text)

    assert payload == {"headline": "今日关注美联储", "scenarios": []}


def test_parse_writer_json_rejects_non_object() -> None:
    with pytest.raises(ValueError, match="JSON object"):
        parse_writer_json("```json\n[1, 2, 3]\n```")


def test_writer_does_not_fabricate_parents_when_state_empty() -> None:
    """父判断只能由调用方注入；state 为空时不得凭空写 review/prediction。"""
    envelope = build_morning_t1_envelope(_payload(), state=_state())

    assert envelope.parent_judgment_ids == []
    assert envelope.parent_status is None
    assert envelope.relation is None
