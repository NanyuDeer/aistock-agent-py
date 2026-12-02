"""P1：RankingArtifact / DualLayerScript / ReportArtifact 契约的失败测试。"""

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from aistock_agent.research.contracts import (
    AttributionArtifact,
    DualLayerScript,
    RankingArtifact,
    RankingItem,
    ReportArtifact,
    ReportSection,
)

AS_OF = datetime(2026, 12, 1, 15, 30, tzinfo=UTC)
CUTOFF = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def _item() -> RankingItem:
    return RankingItem(
        rank=1,
        name="示例龙头",
        symbol="600000.SH",
        score=88.0,
        change=6.2,
        reason="板块涨幅第一",
        source="ths_mrpm",
        as_of=AS_OF,
    )


def test_ranking_artifact_valid() -> None:
    a = RankingArtifact(
        artifact_id="ranking_wind_leader:2026-12-01",
        profile="wind_leader",
        report_date=date(2026, 12, 1),
        as_of=AS_OF,
        data_cutoff=CUTOFF,
        run_id="run-1",
        status="ok",
        confidence="medium",
        method="volume_rank",
        match_source="constituent_rank",
        items=[_item()],
    )
    assert a.schema_version
    assert a.judgment_id is None
    assert a.parent_status == "ok"


def test_ranking_requires_items() -> None:
    with pytest.raises(ValidationError):
        RankingArtifact(
            artifact_id="ranking:1",
            profile="wind_leader",
            report_date=date(2026, 12, 1),
            as_of=AS_OF,
            data_cutoff=CUTOFF,
            run_id="run-1",
            status="ok",
            confidence="medium",
            method="m",
            match_source="fallback",
            items=[],
        )


def test_ranking_rejects_unknown_field() -> None:
    with pytest.raises(ValidationError):
        RankingArtifact(
            artifact_id="ranking:1",
            profile="wind_leader",
            report_date=date(2026, 12, 1),
            as_of=AS_OF,
            data_cutoff=CUTOFF,
            run_id="run-1",
            status="ok",
            confidence="medium",
            method="m",
            match_source="fallback",
            items=[_item()],
            unknown=True,
        )


def test_dual_layer_valid() -> None:
    d = DualLayerScript(
        artifact_id="DualLayerScript:2026-12-01:post",
        profile="broadcast",
        report_date=date(2026, 12, 1),
        as_of=AS_OF,
        data_cutoff=CUTOFF,
        run_id="run-1",
        status="partial",
        confidence="low",
        display_report="盘面复盘",
        podcast_brief="播报稿",
        parent_judgment_ids=["evening:2026-12-01"],
        parent_status="parent_missing",
    )
    assert d.audio_path is None
    assert d.parent_status == "parent_missing"


def test_dual_layer_requires_text() -> None:
    with pytest.raises(ValidationError):
        DualLayerScript(
            artifact_id="DualLayerScript:1",
            profile="broadcast",
            report_date=date(2026, 12, 1),
            as_of=AS_OF,
            data_cutoff=CUTOFF,
            run_id="run-1",
            status="ok",
            confidence="medium",
            display_report="",
            podcast_brief="",
        )


def _report_artifact(**overrides: object) -> ReportArtifact:
    payload: dict[str, object] = {
        "artifact_id": "report_event:evt-1",
        "profile": "event",
        "report_date": date(2026, 12, 1),
        "as_of": AS_OF,
        "data_cutoff": CUTOFF,
        "run_id": "run-1",
        "status": "ok",
        "confidence": "medium",
        "judgment_id": "event:evt-1",
        "title": "政策事件解读",
        "summary": "事件影响与传导路径",
        "sections": [
            ReportSection(heading="传导", body="上游→中游→下游", evidence_ids=["ev-1"])
        ],
    }
    payload.update(overrides)
    return ReportArtifact(**payload)


def test_report_artifact_valid() -> None:
    artifact = _report_artifact()
    assert artifact.judgment_id == "event:evt-1"
    assert artifact.sections[0].heading == "传导"
    assert artifact.sections[0].evidence_ids == ["ev-1"]
    assert artifact.parent_status == "ok"


def test_report_artifact_requires_outer_fields() -> None:
    with pytest.raises(ValidationError):
        ReportArtifact(title="t", summary="s", sections=[])  # type: ignore[call-arg]


def test_report_artifact_requires_title_summary_and_section_text() -> None:
    with pytest.raises(ValidationError):
        _report_artifact(title="")
    with pytest.raises(ValidationError):
        _report_artifact(summary="")
    with pytest.raises(ValidationError):
        _report_artifact(sections=[ReportSection(heading="", body="b")])
    with pytest.raises(ValidationError):
        _report_artifact(sections=[ReportSection(heading="h", body="")])


def test_report_artifact_rejects_unknown_field() -> None:
    with pytest.raises(ValidationError):
        _report_artifact(unknown=True)


def _attribution_artifact(**overrides: object) -> AttributionArtifact:
    payload: dict[str, object] = {
        "artifact_id": "report_sector_trace:2026-12-01:半导体",
        "profile": "sector_trace",
        "report_date": date(2026, 12, 1),
        "as_of": AS_OF,
        "data_cutoff": CUTOFF,
        "run_id": "run-1",
        "status": "ok",
        "confidence": "medium",
        "judgment_id": "sector_trace:2026-12-01:半导体",
        "target": "半导体",
        "primary_cause": "存储涨价叠加政策监管预期",
        "evidence_quotes": ["存储芯片涨价 | https://example.com/a"],
        "source_level": "event_evidence",
    }
    payload.update(overrides)
    return AttributionArtifact(**payload)


def test_attribution_artifact_valid() -> None:
    artifact = _attribution_artifact()
    assert artifact.judgment_id == "sector_trace:2026-12-01:半导体"
    assert artifact.evidence_quotes
    assert artifact.source_level == "event_evidence"


def test_attribution_artifact_requires_target_and_cause() -> None:
    with pytest.raises(ValidationError):
        _attribution_artifact(target="")
    with pytest.raises(ValidationError):
        _attribution_artifact(primary_cause="")
    with pytest.raises(ValidationError):
        _attribution_artifact(source_level="")


def test_attribution_artifact_rejects_unknown_field() -> None:
    with pytest.raises(ValidationError):
        _attribution_artifact(unknown=True)
