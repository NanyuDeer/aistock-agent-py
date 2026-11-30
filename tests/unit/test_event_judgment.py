"""C13 阶段 3：event 附加 judgment（含传导反证透出）。"""

import json

import pytest

from aistock_agent.projection.event import build_event_judgment
from aistock_agent.projection.judgment import Judgment

_MOD = "aistock_agent.agents.workers.event"


def _reports(**overrides: object) -> dict[str, object]:
    reports: dict[str, object] = {
        "event_understanding": {"summary": "事件概述"},
        "event_investment": {
            "id": "evt_1",
            "conclusion": "银行板块受益，中期景气改善",
            "keyPoints": ["息差扩大", "政策支持"],
            "focusIndustries": [
                {"name": "银行", "direction": "positive", "reason": "直接受益"}
            ],
            "opportunities": ["银行股", "保险股"],
            "risks": ["经济下行风险"],
            "rating": "positive",
        },
        "event_transmission_counter": {
            "counter_points": ["传导可能被抵消", "估值已高"],
            "counter_note": "反证说明",
            "transmission_confidence": "low",
        },
    }
    reports.update(overrides)
    return reports


def _meta(
    *,
    source: str = "https://example.com/news",
    title: str = "降准落地",
    source_name: str = "cls",
) -> dict[str, object]:
    return {
        "eventId": "evt_1",
        "title": title,
        "source": source,
        "source_name": source_name,
    }


def test_build_event_judgment_core_fields() -> None:
    judgment = build_event_judgment(
        _reports(), event_meta=_meta(), report_date="2026-08-24"
    )

    assert judgment.kind == "event"
    assert judgment.card_title == "事件研判"
    assert judgment.notification_prefix == "事件"
    assert judgment.status == "ok"
    assert judgment.trade_date == "2026-08-24"
    assert judgment.primary_cause == "银行板块受益，中期景气改善"
    assert judgment.confidence == "low"

    assert [ref.title for ref in judgment.counter_evidence] == [
        "传导可能被抵消",
        "估值已高",
    ]
    assert [ref.source_id for ref in judgment.counter_evidence] == ["counter_0", "counter_1"]

    assert judgment.next_steps == ("息差扩大", "政策支持", "银行股", "保险股")

    assert len(judgment.sources) == 1
    assert judgment.sources[0].source_id == "event_source"
    assert judgment.sources[0].provider == "cls"
    assert judgment.sources[0].title == "降准落地"
    assert judgment.sources[0].url == "https://example.com/news"


def test_build_event_judgment_counter_missing_defaults_medium() -> None:
    reports = _reports()
    reports.pop("event_transmission_counter")

    judgment = build_event_judgment(
        reports, event_meta=_meta(source=""), report_date="2026-08-24"
    )

    assert judgment.confidence == "medium"
    assert judgment.counter_evidence == ()
    assert judgment.sources == ()
    assert judgment.extra["counter_points"] == []
    assert judgment.extra["counter_note"] == ""


def test_build_event_judgment_falls_back_to_understanding_summary() -> None:
    judgment = build_event_judgment(
        _reports(event_investment=None),
        event_meta=_meta(),
        report_date="2026-08-24",
    )
    assert judgment.primary_cause == "事件概述"
    assert judgment.next_steps == ()


def test_event_judgment_to_dict_json_serializable() -> None:
    judgment = build_event_judgment(
        _reports(), event_meta=_meta(), report_date="2026-08-24"
    )
    payload = judgment.to_dict()

    assert json.loads(json.dumps(payload, ensure_ascii=False)) == payload
    assert payload["schema_version"] == "1.0"
    assert payload["kind"] == "event"
    assert payload["trade_date"] == "2026-08-24"
    assert payload["status"] == "ok"
    assert payload["confidence"] == "low"
    assert payload["counter_evidence"][0] == {
        "source_id": "counter_0",
        "provider": "",
        "title": "传导可能被抵消",
        "url": None,
    }
    assert payload["sources"][0]["url"] == "https://example.com/news"
    assert payload["event_id"] == "evt_1"
    assert payload["transmission_confidence"] == "low"


def test_judgment_extra_cannot_override_reserved_keys() -> None:
    judgment = Judgment(
        kind="event",
        trade_date="2026-08-24",
        card_title="事件研判",
        notification_prefix="事件",
        status="ok",
        primary_cause="主因",
        counter_evidence=(),
        confidence="medium",
        next_steps=(),
        sources=(),
        extra={"kind": "hacked", "schema_version": "9.9", "custom": "x"},
    )
    payload = judgment.to_dict()
    assert payload["kind"] == "event"
    assert payload["schema_version"] == "1.0"
    assert payload["custom"] == "x"


@pytest.mark.asyncio
async def test_event_run_attaches_event_judgment(monkeypatch: pytest.MonkeyPatch) -> None:
    """run() 在 analysis_reports 上附加 event_judgment，不改动既有字段。"""
    from contextlib import ExitStack
    from unittest.mock import AsyncMock, patch

    from aistock_agent.agents.workers.event import run
    from aistock_agent.config import settings

    monkeypatch.setattr(settings, "event_v4_enhancement", False)

    state = {
        "messages": [{"role": "user", "content": "测试事件"}],
        "session_id": "test",
        "user_id": None,
        "favorites": [],
        "intent": "event",
        "symbol": None,
        "tag_code": None,
        "analysis_reports": {"event_source": "https://example.com"},
        "final_response": None,
    }
    investment = {
        "conclusion": "投资结论",
        "keyPoints": ["支撑"],
        "focusIndustries": [],
        "opportunities": [],
        "risks": [],
        "rating": "positive",
    }
    mocks: dict[str, object] = {
        "get_cached_event": AsyncMock(return_value=None),
        "_analyze_understanding": AsyncMock(return_value={"summary": "事件概述"}),
        "_analyze_transmission": AsyncMock(
            return_value={
                "mechanism": "机制",
                "variables": [],
                "coreIndustry": {"name": "银行", "impact": "", "reason": ""},
                "chain": [],
            }
        ),
        "_analyze_history": AsyncMock(return_value=[]),
        "_analyze_investment": AsyncMock(return_value=investment),
        "_generate_podcast": AsyncMock(return_value="A" * 160),
        "persist_event_report": AsyncMock(return_value=True),
        "set_cached_event": AsyncMock(return_value=True),
    }
    with ExitStack() as stack:
        for name, value in mocks.items():
            stack.enter_context(patch(f"{_MOD}.{name}", value))
        result = await run(state)  # type: ignore[arg-type]

    reports = result["analysis_reports"]
    assert isinstance(reports, dict)
    judgment = reports["event_judgment"]
    assert isinstance(judgment, dict)
    assert judgment["kind"] == "event"
    assert judgment["primary_cause"] == "投资结论"
    assert judgment["confidence"] == "medium"
    # 既有字段不变
    assert reports["event_podcast_brief"] == "A" * 160
    assert reports["event_generated"] is True
    assert "event_investment" in reports
