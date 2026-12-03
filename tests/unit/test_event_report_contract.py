"""EVENT-D1-01：event 的 1 档-A 契约（ReportArtifact）与血缘字段单测。

覆盖：
- 统一外层字段齐全（§5.6）；
- 状态三态（ok / partial / insufficient）；
- 分段正文携带五段（理解/传导/历史/研判/反证）；
- 不伪造 evidence_ids、不伪造父（§5.7 规则 3/9）；
- 落库血缘字段只写副本（§5.7 规则 16）。
"""

from __future__ import annotations

from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from aistock_agent.projection.event import (
    build_event_report_artifact,
    event_gate_structured,
    event_lineage_fields,
)
from aistock_agent.research.contracts import ReportArtifact

_REPORT_DATE = date(2026, 12, 2)
_RUN_STARTED_AT = datetime(2026, 12, 2, 10, 0, tzinfo=ZoneInfo("Asia/Shanghai"))


def _full_reports() -> dict[str, object]:
    return {
        "event_understanding": {
            "summary": "某部委发布储能补贴细则",
            "title": "储能补贴落地",
            "coreIndustry": "储能",
            "coreChanges": [
                {"variable": "补贴比例", "before": "0", "after": "10%"},
            ],
            "is_stock_only": False,
            "transmission_needed": True,
        },
        "event_transmission": {
            "eventId": "evt_abc",
            "mechanism": "补贴提升带动装机需求",
            "coreIndustry": {"name": "储能", "impact": "利好", "reason": "需求"},
            "chain": [
                {
                    "industry": "电池",
                    "relation": "中游",
                    "direction": "up",
                    "impactStrength": 0.8,
                    "reason": "出货量提升",
                }
            ],
            "industryGraphEvidence": [{"status": "up", "coreIndustry": "储能"}],
        },
        "event_history": [
            {
                "year": "2019",
                "title": "类似补贴",
                "sentiment": "up",
                "industryChange": "电池上涨",
            }
        ],
        "event_investment": {
            "id": "evt_abc",
            "conclusion": "储能链条景气上行",
            "keyPoints": ["装机需求提升"],
            "opportunities": ["电池龙头"],
            "risks": ["补贴退坡"],
        },
        "event_podcast_brief": "这是一段满足长度的播报摘要。",
        "event_transmission_counter": {
            "counter_points": ["补贴可能退坡"],
            "counter_note": "需持续观察",
            "transmission_confidence": "low",
        },
    }


def _build(
    reports: dict[str, object],
    *,
    event_id: str = "evt_abc",
    run_started_at: datetime = _RUN_STARTED_AT,
) -> ReportArtifact:
    return build_event_report_artifact(
        reports,
        event_meta={"eventId": event_id, "title": "储能补贴落地"},
        report_date=_REPORT_DATE,
        run_started_at=run_started_at,
        run_id=f"event:2026-12-02:{event_id}",
    )


def test_full_artifact_has_outer_fields_and_identity() -> None:
    artifact = _build(_full_reports())

    assert artifact.artifact_id == "report_event:evt_abc"
    assert artifact.judgment_id == "event:evt_abc"
    assert artifact.profile == "event"
    assert artifact.report_date == _REPORT_DATE
    assert artifact.as_of == _RUN_STARTED_AT
    assert artifact.data_cutoff == _RUN_STARTED_AT
    assert artifact.run_id == "event:2026-12-02:evt_abc"
    assert artifact.schema_version == "1.0"
    assert artifact.render_targets == ["app", "web"]
    assert artifact.status == "ok"
    assert artifact.confidence == "low"  # 取反证的 transmission_confidence


def test_sections_cover_five_stages() -> None:
    artifact = _build(_full_reports())

    headings = [section.heading for section in artifact.sections]
    assert headings == ["事件理解", "传导路径", "历史复盘", "投资研判", "传导反证"]
    transmission = next(s for s in artifact.sections if s.heading == "传导路径")
    assert "电池" in transmission.body


def test_evidence_ids_not_fabricated() -> None:
    """1 档不建账本：evidence_ids 必须为空，不得用图谱条目冒充证据 ID。"""
    artifact = _build(_full_reports())

    assert artifact.evidence_ids == []
    assert all(section.evidence_ids == [] for section in artifact.sections)


def test_no_fake_parent() -> None:
    """event 无强制父：parent_status=ok + 空父列表 + relation=None（不伪造 parent_missing）。"""
    artifact = _build(_full_reports())

    assert artifact.parent_judgment_ids == []
    assert artifact.parent_status == "ok"
    assert artifact.relation is None


def test_status_partial_when_transmission_missing() -> None:
    reports = _full_reports()
    reports["event_transmission"] = None

    assert _build(reports).status == "partial"


def test_status_insufficient_when_understanding_missing() -> None:
    reports = _full_reports()
    reports["event_understanding"] = None

    artifact = _build(reports)
    assert artifact.status == "insufficient"
    assert artifact.sections, "即使理解缺失也要保留可得的段落"


def test_contract_rejects_unknown_field() -> None:
    payload = _build(_full_reports()).model_dump(mode="json")
    payload["unknown_field"] = 1

    with pytest.raises(ValidationError):
        ReportArtifact.model_validate(payload)


def test_lineage_fields_for_persisted_copy() -> None:
    fields = event_lineage_fields("evt_abc")

    assert fields["judgment_id"] == "event:evt_abc"
    assert fields["artifact_id"] == "report_event:evt_abc"
    assert fields["judgment_profile"] == "event"
    assert fields["parent_judgment_ids"] == []
    assert fields["parent_status"] == "ok"
    assert fields["relation"] is None


def test_provenance_time_boundaries_are_caller_supplied() -> None:
    """§5.6 provenance：as_of/data_cutoff 必须由调用方显式传入，不默认取系统时间。"""
    early = datetime(2026, 1, 5, 8, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    late = datetime(2026, 12, 31, 18, 0, tzinfo=ZoneInfo("Asia/Shanghai"))

    first = _build(_full_reports(), run_started_at=early)
    second = _build(_full_reports(), run_started_at=late)

    assert first.as_of == early and first.data_cutoff == early
    assert second.as_of == late and second.data_cutoff == late
    # run_id 确定性：同一事件同日重跑覆盖同一 ID（§5.7 规则 1）
    assert first.run_id == second.run_id == "event:2026-12-02:evt_abc"


# ── 门控口径：attribution 评分器优先读 structured["sectors"] ──
def test_gate_structured_sectors_follow_transmission_chain() -> None:
    """板块维必须来自 worker 自己的传导链（确定性），不能靠 LLM 从播报摘要抽。"""
    reports = _full_reports()
    reports["event_transmission"]["chain"].append(
        {
            "industry": "电池",
            "relation": "中游",
            "direction": "up",
            "impactStrength": 0.5,
            "reason": "重复项应去重",
        }
    )
    artifact = _build(reports)

    structured = event_gate_structured(reports, artifact)

    assert structured["sectors"] == ["储能", "电池"], "核心行业优先且去重"
    assert structured["confidence"] == artifact.confidence
    assert structured["status"] == artifact.status
    assert structured["judgment_id"] == "event:evt_abc"


def test_gate_structured_report_text_contains_full_report() -> None:
    """报出完整正文，供平台按 ReportArtifact 口径评分（默认评分器目前只读 final_response）。"""
    reports = _full_reports()
    artifact = _build(reports)

    structured = event_gate_structured(reports, artifact)

    text = structured["report_text"]
    assert isinstance(text, str)
    for heading in ("事件理解", "传导路径", "历史复盘", "投资研判"):
        assert f"### {heading}" in text, "评测台按 markdown 渲染，段落必须是标题"
    assert text.startswith("## "), "二级标题 = 报告标题"
    assert "\n- " in text, "分段条目要渲染成列表"
    assert len(text) > len(artifact.summary), "报告正文必须比播报摘要更长"


def test_gate_structured_empty_when_no_transmission() -> None:
    """传导缺失时不得凭空造板块（宁可空，也不伪造）。"""
    reports = _full_reports()
    reports["event_transmission"] = None
    artifact = _build(reports)

    structured = event_gate_structured(reports, artifact)

    assert structured["sectors"] == []
    assert structured["status"] == "partial"


