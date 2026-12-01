"""EVENING-ENVELOPE-01：evening brief + review → BriefingEnvelope(EveningBody)。

只做确定性字段映射：不调 LLM、不新增事实；父/ID 由调用方传入（来自
``attach_evening_lineage``），adapter 内不得再次解析父。缺失字段用空串/空列表
表达，并由 ``evening_body_missing_fields`` 显式列出，禁止编造。
"""

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.agents.workers.evening_briefing import (
    build_evening_envelope,
    evening_body_missing_fields,
)
from aistock_agent.research.contracts.briefing import BriefingEnvelope, EveningBody

REPORT_DATE = "2026-12-01"
SH = ZoneInfo("Asia/Shanghai")


def _evidence(report_id: str = "31") -> list[dict[str, object]]:
    return [
        {
            "report_type": "review",
            "id": report_id,
            "data_source": "review_agent",
            "created_at": f"{REPORT_DATE}T18:30:00+08:00",
        }
    ]


def _brief(*, first_conclusion: str = "高位题材兑现叠加放量净流出，情绪退潮主导普跌。") -> dict[str, object]:
    """模拟 build_brief("evening") 的三条投影。"""
    return {
        "schema_version": "brief.v1",
        "brief_type": "evening",
        "as_of": f"{REPORT_DATE}T00:00:00+08:00",
        "items": [
            {
                "title": "归因结论",
                "conclusion": first_conclusion,
                "evidence": _evidence(),
                "as_of": f"{REPORT_DATE}T18:30:00+08:00",
                "confidence": "unknown",
                "uncertainty": "upstream confidence unavailable",
            },
            {
                "title": "市场快照",
                "conclusion": "今日银行涨1.20%，半导体跌3.10%",
                "evidence": _evidence(),
                "as_of": f"{REPORT_DATE}T18:30:00+08:00",
                "confidence": "unknown",
                "uncertainty": "upstream confidence unavailable",
            },
            {
                "title": "收盘复盘",
                "conclusion": "缩量调整，情绪退潮",
                "evidence": _evidence(),
                "as_of": f"{REPORT_DATE}T18:30:00+08:00",
                "confidence": "unknown",
                "uncertainty": "upstream confidence unavailable",
            },
        ],
        "degraded": False,
        "missing_sources": [],
    }


def _review_report(*, trace: dict[str, object] | None = None) -> dict[str, object]:
    content: dict[str, object] = {
        "judgment_id": f"review:{REPORT_DATE}",
        "display_report": {"summary": "缩量调整，情绪退潮"},
        "market_trace": {
            "trace": trace
            if trace is not None
            else {
                "attribution_status": "confirmed",
                "attribution_summary": "高位题材兑现叠加放量净流出，情绪退潮主导普跌。",
                "primary_chain_id": "c1",
                "unresolved_questions": ["板块轮动是否独立于风格分化仍待验证"],
                "observation_items": ["验证成长板块是否止跌", "复核成交额与风格的联动"],
                "prediction_validation": {
                    "status": "hit",
                    "sector_hits": [
                        {
                            "sector": "半导体",
                            "morning_direction": "bullish",
                            "actual_direction": "bearish",
                            "result": "miss",
                            "deviation_note": "早盘冲高回落",
                        }
                    ],
                    "event_hits": [
                        {
                            "event_title": "美联储降息预期升温",
                            "morning_direction": "bullish",
                            "actual_impact": "券商冲高回落",
                            "result": "partial",
                            "note": "仅上午兑现",
                        }
                    ],
                    "overall_note": "方向部分兑现",
                },
            },
            "snapshot": {"a_share": {"sectors": {}}},
        },
    }
    return {
        "id": 31,
        "report_type": "review",
        "report_date": REPORT_DATE,
        "status": "completed",
        "data_source": "review_agent",
        "created_at": f"{REPORT_DATE}T18:30:00+08:00",
        "content": content,
    }


def _build(**overrides: object) -> BriefingEnvelope:
    kwargs: dict[str, object] = {
        "brief": _brief(),
        "review_report": _review_report(),
        "report_date": REPORT_DATE,
        "parent_judgment_ids": [f"review:{REPORT_DATE}"],
        "parent_status": "ok",
        "relation": "explain",
    }
    kwargs.update(overrides)
    return build_evening_envelope(**kwargs)  # type: ignore[arg-type]


def test_envelope_outer_fields_map_from_brief() -> None:
    envelope = _build()

    assert isinstance(envelope, BriefingEnvelope)
    assert isinstance(envelope.body, EveningBody)
    assert envelope.briefing_id == f"briefing_evening:{REPORT_DATE}"
    assert envelope.artifact_id == f"briefing_evening:{REPORT_DATE}"
    assert envelope.judgment_id == f"evening:{REPORT_DATE}"
    assert envelope.trading_date == date(2026, 12, 1)
    assert envelope.profile == "briefing_evening"
    assert envelope.as_of == datetime(2026, 12, 1, 18, 30, tzinfo=SH)
    assert envelope.data_cutoff == datetime(2026, 12, 1, 15, 30, tzinfo=SH)
    assert envelope.run_id == f"evening:{REPORT_DATE}"
    assert envelope.parent_judgment_ids == [f"review:{REPORT_DATE}"]
    assert envelope.parent_status == "ok"
    assert envelope.relation == "explain"
    assert envelope.headline == "高位题材兑现叠加放量净流出，情绪退潮主导普跌。"
    assert envelope.summary == "高位题材兑现叠加放量净流出，情绪退潮主导普跌。"
    assert envelope.evidence_ids == ["31"]
    assert envelope.risk_flags == []
    assert envelope.render_targets == ["app", "web", "podcast"]
    assert envelope.schema_version == "briefing.v1"


def test_body_maps_review_trace_fields() -> None:
    body = _build().body

    assert isinstance(body, EveningBody)
    assert body.closing_attribution_ref == "高位题材兑现叠加放量净流出，情绪退潮主导普跌。"
    assert body.market_trace_judgment_id == f"review:{REPORT_DATE}"
    assert body.prediction_scorecard == [
        "预判对账：hit",
        "板块 半导体：早报 bullish → 实际 bearish，miss（早盘冲高回落）",
        "事件 美联储降息预期升温：实际 券商冲高回落，partial（仅上午兑现）",
        "方向部分兑现",
    ]
    assert body.errors_and_unresolved == ["板块轮动是否独立于风格分化仍待验证"]
    assert body.next_day_verification == ["验证成长板块是否止跌", "复核成交额与风格的联动"]
    assert evening_body_missing_fields(body) == []


def test_headline_clips_to_80_chars() -> None:
    envelope = _build(brief=_brief(first_conclusion="一" * 200))

    assert envelope.headline == "一" * 80


def test_missing_review_content_degrades_without_fabrication() -> None:
    """父缺失 + review 内容全空 → 空串/空列表，并列出全部缺失字段。"""
    envelope = _build(
        review_report={"id": 31, "content": {}},
        parent_judgment_ids=[],
        parent_status="parent_missing",
        relation=None,
    )

    assert envelope.body.closing_attribution_ref == ""
    assert envelope.body.market_trace_judgment_id == ""
    assert envelope.body.prediction_scorecard == []
    assert envelope.body.errors_and_unresolved == []
    assert envelope.body.next_day_verification == []
    assert envelope.parent_judgment_ids == []
    assert envelope.parent_status == "parent_missing"
    assert envelope.relation is None
    assert evening_body_missing_fields(envelope.body) == [
        "closing_attribution_ref",
        "market_trace_judgment_id",
        "prediction_scorecard",
        "errors_and_unresolved",
        "next_day_verification",
    ]


def test_raw_json_attribution_summary_falls_back_to_chain_id() -> None:
    trace = {
        "attribution_summary": '{"trace": {"candidates": []}}',
        "primary_chain_id": "c9",
        "unresolved_questions": [],
        "observation_items": [],
    }
    envelope = _build(review_report=_review_report(trace=trace))

    assert envelope.body.closing_attribution_ref == "c9"


def test_attribution_fields_all_missing_stay_empty() -> None:
    trace = {"attribution_summary": None, "primary_chain_id": None}
    envelope = _build(review_report=_review_report(trace=trace))

    assert envelope.body.closing_attribution_ref == ""


def test_adapter_does_not_resolve_parents(monkeypatch: pytest.MonkeyPatch) -> None:
    """父/ID 由调用方传入；adapter 内再次解析父属于违规。"""
    from aistock_agent.research import lineage

    async def _boom(*args: object, **kwargs: object) -> None:
        raise AssertionError("adapter 不得解析父判断")

    monkeypatch.setattr(lineage, "resolve_persisted_parents", _boom)

    envelope = _build()

    assert envelope.parent_judgment_ids == [f"review:{REPORT_DATE}"]


def test_missing_brief_items_falls_back_explicitly() -> None:
    envelope = _build(brief={"schema_version": "brief.v1", "items": []})

    assert envelope.headline == "晚报数据不足"
    assert envelope.summary == ""
    assert envelope.evidence_ids == []
