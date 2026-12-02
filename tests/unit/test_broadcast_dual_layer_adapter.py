"""BROADCAST-EVENING-01：晚报播报 → DualLayerScript 确定性适配器（先失败测试）。

覆盖：
- dialogue / brief.v1 / audio_path → DualLayerScript 字段映射；
- brief 缺失或 degraded → ``insufficient``；音频应有却缺失 → ``partial``；
- 父判断只在 brief 工件显式携带 ``evening:<date>`` 时引用，否则 ``parent_missing``；
- 空对话仍返回合法契约（显式 fallback，不抛异常）。
"""

import json
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from aistock_agent.agents.workers.broadcast_dual_layer import build_evening_dual_layer
from aistock_agent.research.contracts.dual_layer import DualLayerScript

REPORT_DATE = "2026-12-01"
SH = ZoneInfo("Asia/Shanghai")
_D2_FIXTURES = Path(__file__).parents[1] / "fixtures" / "d2" / "broadcast_evening"


def _evidence() -> dict[str, str]:
    return {
        "report_type": "review",
        "id": "42",
        "data_source": "review_agent",
        "created_at": "2026-12-01T16:00:00+08:00",
    }


def _item(title: str) -> dict[str, object]:
    return {
        "title": title,
        "conclusion": f"{title} 结论",
        "evidence": [_evidence()],
        "as_of": "2026-12-01T16:00:00+08:00",
        "confidence": "medium",
        "uncertainty": "数据源有限",
    }


def _brief(**overrides: object) -> dict[str, object]:
    brief: dict[str, object] = {
        "schema_version": "brief.v1",
        "brief_type": "evening",
        "as_of": "2026-12-01T18:00:00+08:00",
        "items": [_item("归因结论"), _item("市场快照"), _item("收盘复盘")],
        "degraded": False,
        "missing_sources": [],
    }
    brief.update(overrides)
    return brief


def _brief_report(content: dict[str, object] | None) -> dict[str, object]:
    return {"id": 7, "content": content} if content is not None else {"id": 7, "content": None}


def _dialogue() -> list[dict[str, str]]:
    return [
        {"role": "host", "content": "今日指数分化。"},
        {"role": "analyst", "content": "主因是量能不足。"},
    ]


def test_build_maps_dialogue_and_valid_brief() -> None:
    artifact = build_evening_dual_layer(
        dialogue_text="主持人：今日指数分化。\n分析师：主因是量能不足。",
        dialogue=_dialogue(),
        brief_report=_brief_report(_brief()),
        audio_path="audio/2026-12-01.mp3",
        report_date=REPORT_DATE,
        run_id="broadcast:2026-12-01:evening:deadbeef",
        audio_expected=True,
    )

    assert isinstance(artifact, DualLayerScript)
    assert artifact.artifact_id == f"DualLayerScript:{REPORT_DATE}:post"
    assert artifact.profile == "broadcast_evening"
    assert artifact.report_date == date(2026, 12, 1)
    assert artifact.as_of == datetime(2026, 12, 1, 18, 0, tzinfo=SH)
    assert artifact.data_cutoff == artifact.as_of
    assert artifact.run_id == "broadcast:2026-12-01:evening:deadbeef"
    assert artifact.status == "ok"
    assert artifact.confidence == "medium"
    assert artifact.audio_path == "audio/2026-12-01.mp3"
    assert "主持人：今日指数分化。" in artifact.display_report
    assert "分析师：主因是量能不足。" in artifact.display_report
    assert artifact.podcast_brief.startswith("主持人：今日指数分化。")
    assert artifact.parent_judgment_ids == []
    assert artifact.parent_status == "parent_missing"
    assert artifact.relation is None
    assert artifact.evidence_ids == []
    assert artifact.render_targets == ["app", "audio"]
    assert artifact.schema_version == "dual_layer.v1"


def test_missing_brief_marks_insufficient() -> None:
    artifact = build_evening_dual_layer(
        dialogue_text="主持人：今日播报。",
        dialogue=_dialogue(),
        brief_report=_brief_report(None),
        audio_path=None,
        report_date=REPORT_DATE,
        run_id="broadcast:2026-12-01:evening:deadbeef",
        audio_expected=True,
    )

    assert artifact.status == "insufficient"
    assert artifact.confidence == "low"
    assert artifact.as_of == datetime(2026, 12, 1, 18, 30, tzinfo=SH)


def test_degraded_brief_marks_insufficient() -> None:
    artifact = build_evening_dual_layer(
        dialogue_text="主持人：今日播报。",
        dialogue=_dialogue(),
        brief_report=_brief_report(
            _brief(items=[], degraded=True, missing_sources=["review.attribution"])
        ),
        audio_path="audio/a.mp3",
        report_date=REPORT_DATE,
        run_id="run-1",
        audio_expected=True,
    )

    assert artifact.status == "insufficient"


def test_audio_expected_but_missing_marks_partial() -> None:
    artifact = build_evening_dual_layer(
        dialogue_text="主持人：今日播报。",
        dialogue=_dialogue(),
        brief_report=_brief_report(_brief()),
        audio_path=None,
        report_date=REPORT_DATE,
        run_id="run-1",
        audio_expected=True,
    )

    assert artifact.status == "partial"
    assert artifact.audio_path is None


def test_parent_ok_when_brief_carries_evening_judgment_id() -> None:
    artifact = build_evening_dual_layer(
        dialogue_text="主持人：今日播报。",
        dialogue=_dialogue(),
        brief_report=_brief_report(_brief(judgment_id=f"evening:{REPORT_DATE}")),
        audio_path="audio/a.mp3",
        report_date=REPORT_DATE,
        run_id="run-1",
        audio_expected=True,
    )

    assert artifact.parent_judgment_ids == [f"evening:{REPORT_DATE}"]
    assert artifact.parent_status == "ok"
    # 播报是投影：父存在时 relation 由 select_relation(intent=explain) 推导
    assert artifact.relation == "explain"


def test_empty_dialogue_returns_legal_artifact() -> None:
    artifact = build_evening_dual_layer(
        dialogue_text="",
        dialogue=[],
        brief_report=_brief_report(_brief()),
        audio_path=None,
        report_date=REPORT_DATE,
        run_id="run-1",
        audio_expected=False,
    )

    assert artifact.display_report
    assert artifact.podcast_brief
    assert artifact.status == "ok"


@pytest.mark.parametrize(
    "path", sorted(_D2_FIXTURES.glob("case_*.json")), ids=lambda p: p.stem
)
def test_d2_fixture_matches_adapter(path: Path) -> None:
    """冻结案例与适配器口径一致（D2 案例不是死文件）。"""
    case = json.loads(path.read_text(encoding="utf-8"))
    inputs = case["inputs"]
    expected = case["expected"]
    artifact = build_evening_dual_layer(
        dialogue_text=inputs["dialogue_text"],
        dialogue=inputs["dialogue"],
        brief_report=inputs["brief_report"],
        audio_path=inputs["audio_path"],
        report_date=inputs["report_date"],
        run_id=f"broadcast:{inputs['report_date']}:evening:fixture",
        audio_expected=inputs["audio_expected"],
    )
    assert artifact.status == expected["status"]
    assert artifact.parent_status == expected["parent_status"]
    joined = artifact.display_report + artifact.podcast_brief
    assert all(keyword in joined for keyword in expected["keywords"])
