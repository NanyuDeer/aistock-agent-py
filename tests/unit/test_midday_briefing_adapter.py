"""MIDDAY-01：午报 → BriefingEnvelope 确定性适配器（先失败测试）。

覆盖：
- display_report / midday_judgment / 「午后前瞻」段 → MiddayBody 字段映射；
- headline 首行截断与缺失 fallback；
- 父判断来自 midday_judgment.lineage；缺失时标 parent_missing 且不猜 relation；
- 无 display_report 的降级输入仍返回合法信封（显式 fallback，不抛异常）。
"""

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.agents.workers.midday_briefing import build_midday_envelope
from aistock_agent.research.contracts.briefing import BriefingEnvelope, MiddayBody

REPORT_DATE = "2026-12-01"
SH = ZoneInfo("Asia/Shanghai")
_D2_FIXTURES = Path(__file__).parents[1] / "fixtures" / "d2" / "midday"


def _report(**display_overrides: object) -> dict[str, object]:
    display: dict[str, object] = {
        "summary": "上午指数分化，午后关注量能。\n第二行不进标题。",
        "sections": [
            {"title": "上午盘面", "content": "指数涨跌互现"},
            {"title": "午后前瞻", "opportunities": ["半导体", "光伏"]},
        ],
        "details": "沪深主要指数上午涨跌互现，" + ("数据" * 40),
        "stocks": [],
        "risks": ["量能不足"],
    }
    display.update(display_overrides)
    return {
        "display_report": display,
        "podcast_brief": "午间播报示意。",
        "schema_version": "2.1",
        "midday_judgment": {
            "confidence": "medium",
            "extra": {"key_drivers": ["政策催化", "北向流入"]},
            "lineage": {
                "judgment_id": f"midday:{REPORT_DATE}",
                "parent_judgment_ids": [f"morning:{REPORT_DATE}"],
                "parent_status": "ok",
                "relation": "carry_forward",
            },
        },
    }


def test_build_midday_envelope_maps_body_from_report() -> None:
    envelope = build_midday_envelope(report=_report(), report_date=REPORT_DATE)

    assert isinstance(envelope, BriefingEnvelope)
    assert isinstance(envelope.body, MiddayBody)
    assert envelope.briefing_id == f"briefing_midday:{REPORT_DATE}"
    assert envelope.trading_date == date(2026, 12, 1)
    assert envelope.profile == "briefing_midday"
    assert envelope.run_id == f"midday:{REPORT_DATE}"
    assert envelope.as_of == datetime(2026, 12, 1, 12, 5, tzinfo=SH)
    assert envelope.data_cutoff == envelope.as_of
    assert envelope.headline == "上午指数分化，午后关注量能。"
    assert envelope.summary.startswith("上午指数分化")
    assert envelope.evidence_ids == []
    assert envelope.risk_flags == ["量能不足"]
    assert envelope.artifact_id == f"briefing_midday:{REPORT_DATE}"
    assert envelope.judgment_id == f"midday:{REPORT_DATE}"
    assert envelope.parent_judgment_ids == [f"morning:{REPORT_DATE}"]
    assert envelope.parent_status == "ok"
    assert envelope.relation == "carry_forward"
    assert envelope.body.new_drivers == ["政策催化", "北向流入"]
    assert envelope.body.afternoon_opportunities == ["半导体", "光伏"]
    assert envelope.body.afternoon_risks == ["量能不足"]
    assert envelope.schema_version == "briefing.v1"


def test_headline_clips_to_80_chars() -> None:
    envelope = build_midday_envelope(
        report=_report(summary="一" * 200), report_date=REPORT_DATE
    )

    assert envelope.headline == "一" * 80


def test_parent_relation_uses_relation_selector_intent() -> None:
    """父存在时 relation 由 select_relation(intent=carry_forward) 推导，不抄上游自报值。"""
    report = _report()
    report["midday_judgment"]["lineage"]["relation"] = "reverse"  # type: ignore[index]

    envelope = build_midday_envelope(report=report, report_date=REPORT_DATE)

    assert envelope.parent_judgment_ids == [f"morning:{REPORT_DATE}"]
    assert envelope.parent_status == "ok"
    assert envelope.relation == "carry_forward"


def test_parent_missing_uses_status_not_marker_id() -> None:
    report = _report()
    report.pop("midday_judgment")

    envelope = build_midday_envelope(report=report, report_date=REPORT_DATE)

    # §5.7 规则 9：父 ID 列表保持空，用 parent_status 表达缺失
    assert envelope.parent_judgment_ids == []
    assert envelope.parent_status == "parent_missing"
    assert envelope.relation is None


def test_missing_display_returns_legal_envelope() -> None:
    envelope = build_midday_envelope(report={}, report_date=REPORT_DATE)

    assert envelope.headline == "盘中数据不足"
    assert envelope.summary == ""
    assert envelope.body.afternoon_opportunities == []
    assert envelope.body.afternoon_risks == []
    assert envelope.body.new_drivers == []
    assert envelope.risk_flags == []


@pytest.mark.parametrize(
    "path", sorted(_D2_FIXTURES.glob("case_*.json")), ids=lambda p: p.stem
)
def test_d2_fixture_matches_adapter(path: Path) -> None:
    """冻结案例与适配器口径一致（D2 案例不是死文件）。"""
    case = json.loads(path.read_text(encoding="utf-8"))
    inputs = case["inputs"]
    expected = case["expected"]
    if inputs.get("degraded"):
        assert expected["candidate_status"] == "insufficient"
        return

    envelope = build_midday_envelope(
        report=inputs["report"], report_date=inputs["report_date"]
    )
    assert envelope.headline == expected["headline"]
    assert envelope.parent_judgment_ids == expected["parent_judgment_ids"]
    assert envelope.parent_status == expected["parent_status"]
    assert envelope.relation == expected["relation"]
