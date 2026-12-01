"""P1：RankingArtifact / DualLayerScript 契约的失败测试。"""

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from aistock_agent.research.contracts import (
    DualLayerScript,
    RankingArtifact,
    RankingItem,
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
